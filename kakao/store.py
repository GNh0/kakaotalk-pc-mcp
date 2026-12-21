"""One store per account. Times, counts and sizes stay visible.
Per-row formats keep interrupted encryption switches readable and resumable."""
from __future__ import annotations

import contextlib
import hashlib
import json
import msvcrt
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zlib
from pathlib import Path

from cryptography.exceptions import InvalidTag

from .vault import KeyMissing, Vault

DEFAULT_SETTINGS = {
    "encrypt_logs": True,
    "save_attachments": None,            # None = not asked yet
    "attachment_types": ["image", "file"],
    "max_attachment_mb": 25,
}
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
FILE_TIME = "%Y-%m-%d_%H%M"
KINDS = ("image", "video", "file")
LEGACY_KEEP_DAYS = 14
PLAIN, ENC = 0, 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS rooms(
    id INTEGER PRIMARY KEY, rkey TEXT UNIQUE NOT NULL,
    fmt INTEGER NOT NULL, info BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
    room INTEGER NOT NULL, mkey TEXT NOT NULL, sent_at INTEGER NOT NULL,
    has_att INTEGER NOT NULL, fmt INTEGER NOT NULL, body BLOB NOT NULL,
    UNIQUE(room, mkey));
CREATE INDEX IF NOT EXISTS messages_time ON messages(room, sent_at);
CREATE TABLE IF NOT EXISTS attachments(
    room INTEGER NOT NULL, mkey TEXT NOT NULL, n INTEGER NOT NULL,
    state TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0, kind TEXT NOT NULL DEFAULT '',
    year INTEGER NOT NULL DEFAULT 0, fmt INTEGER NOT NULL, info BLOB,
    file_fmt INTEGER, path TEXT, PRIMARY KEY(room, mkey, n));
CREATE TABLE IF NOT EXISTS quarantine(
    id INTEGER PRIMARY KEY, source TEXT, raw BLOB, at INTEGER);
"""



def _load_json(path, default):
    for attempt in range(5):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1)
        except ValueError as e:
            raise RuntimeError("%s is corrupt (%s); fix or delete it." % (path, e))


def _write_atomic(path, data: bytes):
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1)


def _save_json(path, obj):
    _write_atomic(path, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))


@contextlib.contextmanager
def _locked(lock_path):
    """Cross-process lock for the small registry files."""
    with open(lock_path, "a+") as f:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


_held = threading.local()


@contextlib.contextmanager
def _convert_lock(lock_path, wait=900):
    """One encryption switch at a time across processes; re-entrant in a thread.
    Yields False only with wait=0 when another process holds it."""
    held = getattr(_held, "paths", None)
    if held is None:
        held = _held.paths = set()
    if lock_path is not None:
        lock_path = os.path.normcase(os.path.abspath(lock_path))
    if lock_path is None or lock_path in held:
        yield True
        return
    with open(lock_path, "a+") as f:
        deadline = time.monotonic() + wait
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if not wait:
                    yield False
                    return
                if time.monotonic() > deadline:
                    raise TimeoutError("Another process is still converting the saved "
                                       "logs. Try again later.") from None
                time.sleep(0.2)
        held.add(lock_path)
        try:
            yield True
        finally:
            held.discard(lock_path)
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


_MONTH_FILE = re.compile(r"\d{4}-\d{2}")    # released versions named mirrors <YYYY-MM>.jsonl
_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *("COM%d" % i for i in range(1, 10)),
             *("LPT%d" % i for i in range(1, 10))}


def safe_name(name, limit=60):
    """A Windows-safe file name part."""
    s = _BAD.sub("_", str(name or "")).strip().rstrip(". ")
    if s.split(".")[0].upper() in _RESERVED:
        s = "_" + s
    return (s[:limit].rstrip(". ") or "_")


def _display_key(entries, name, *, ignore_case=False):
    key, n = name, 2
    while (key.lower() if ignore_case else key) in entries:
        key = f"{name} ({n})"
        n += 1
    return key


def _unique(path):
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(path):
        path = "%s (%d)%s" % (base, n, ext)
        n += 1
    return path


def _kind(att):
    k = att.get("kind")
    return "image" if k == "images" else k


def _urls(att):
    if att.get("url"):
        return [att["url"]]
    return [u for u in att.get("urls") or [] if u]


def _checksum(att, n):
    if att.get("kind") == "images":
        hashes = att.get("sha1s") or []
        return hashes[n] if n < len(hashes) else None
    return att.get("sha1")


def _expected(att, n):
    if att.get("kind") != "images":
        return _checksum(att, n), att.get("size")
    sizes = att.get("sizes") or []
    return _checksum(att, n), sizes[n] if n < len(sizes) else None


def _nice_name(meta, n, stamp=None):
    if meta.get("kind") == "file" and meta.get("name"):
        return safe_name(meta["name"], 120)
    # Live multi-photo downloads number even the first photo.
    suffix = "_%d" % (n + 1) if n is not None and (stamp or n) else ""
    label = {"image": "사진", "video": "동영상"}.get(_kind(meta), "첨부")
    return "%s_%s%s%s" % (stamp or _stamp(meta), label, suffix, meta.get("ext", ""))


def _stamp(meta):
    return time.strftime(FILE_TIME, time.localtime(int(meta.get("sent_at") or 0)))


def _ext(att, data_head):
    if att.get("kind") == "file" and att.get("name"):
        e = os.path.splitext(att["name"])[1]
        if e:
            return e.lower()
    h = data_head
    for sig, e in ((b"\x89PNG", ".png"), (b"\xff\xd8", ".jpg"), (b"GIF8", ".gif"),
                   (b"%PDF", ".pdf")):
        if h.startswith(sig):
            return e
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        return ".webp"
    if h[4:8] == b"ftyp":
        return ".mp4"
    return ".bin"



class Accounts:
    def __init__(self, base_dir):
        self.base = base_dir
        os.makedirs(base_dir, exist_ok=True)
        self.vault = Vault(os.path.join(base_dir, "key.dpapi"))
        self._set = os.path.join(base_dir, "settings.json")
        self._plain = os.path.join(base_dir, "accounts.json")
        self._sealed = os.path.join(base_dir, "accounts.enc")
        self._lock = os.path.join(base_dir, "accounts.lock")
        self._convert = os.path.join(base_dir, "convert.lock")

    def settings(self):
        out = dict(DEFAULT_SETTINGS)
        out.update({k: v for k, v in _load_json(self._set, {}).items() if k in out})
        return out

    def has_settings(self):
        return os.path.exists(self._set)

    def set_settings(self, **kw):
        with _locked(self._lock):
            cur = _load_json(self._set, {})
            cur.update({k: v for k, v in kw.items() if k in DEFAULT_SETTINGS})
            _save_json(self._set, cur)
            if "encrypt_logs" in kw:
                self._write_registry(self._read_registry())

    def ensure_settings(self):
        if not self.has_settings():
            self.set_settings(**self.settings())
        self.key_ready()

    def _legacy_lines(self):
        root = Path(self.base, "accounts")
        for folder in (Path(self.base, "logs"), *root.glob("*/logs")):
            for path in folder.glob("*.jsonl"):
                with path.open("rb") as f:
                    for line in f:
                        if line.lstrip().startswith(b"E1:"):
                            yield line.strip()

    def _opens_legacy(self, vault):
        for line in self._legacy_lines():
            with contextlib.suppress(InvalidTag, ValueError):
                vault.open_legacy_line(line.decode("ascii"))
                return True
        return False

    def key_ready(self):
        """Never generate a replacement key for existing chats."""
        saved = os.path.exists(self._sealed) or any(Path(self.base, "accounts").glob("*/store.db"))
        if self.vault.exists():
            vault = self.vault.load()
            # Do not bind a new registry or database to an unusable legacy key.
            if not saved and any(self._legacy_lines()) and not self._opens_legacy(vault):
                raise KeyMissing("Cannot open legacy logs. Restore the right key (restore_key).")
            return vault
        if saved or any(self._legacy_lines()):
            raise KeyMissing(
                "The encryption key is missing (%s), but saved chats exist. Restore "
                "the key from its recovery file (restore_key); a new key would not "
                "open them." % self.vault.key_path)
        return self.vault.create()

    def restore_key(self, master):
        with _locked(self._lock):
            checks = set()
            for db in (Path(self.base) / "accounts").glob("*/store.db"):
                with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro",
                                                       uri=True)) as con:
                    row = con.execute("SELECT v FROM meta WHERE k='check'").fetchone()
                    if not row:
                        raise KeyMissing("Cannot verify the key for %s." % db)
                    checks.add(row[0])
            registry = Path(self._sealed).read_bytes() if os.path.exists(self._sealed) else None
            legacy = None
            if not checks and registry is None and any(self._legacy_lines()):
                legacy = self._opens_legacy
            self.vault.restore(master, checks, registry, legacy)

    def _read_registry(self):
        # A concurrent mode switch writes the new file, then removes the old one.
        for _ in range(3):
            if os.path.exists(self._sealed):
                self.key_ready()
                try:
                    with open(self._sealed, "rb") as f:
                        blob = f.read()
                except FileNotFoundError:      # switched to plain meanwhile
                    continue
                try:
                    return json.loads(self.vault.open(blob, b"accounts"))
                except InvalidTag as e:
                    raise KeyMissing("Cannot open the account list. Check the recovery file "
                                     "and restore the right key (restore_key).") from e
            if os.path.exists(self._plain) or not os.path.exists(self._sealed):
                plain = _load_json(self._plain, None)
                if plain is not None or not os.path.exists(self._sealed):
                    return plain or {}
        return {}

    def _write_registry(self, acc):
        if self.settings()["encrypt_logs"]:
            self.key_ready()
            data = json.dumps(acc, ensure_ascii=False).encode("utf-8")
            _write_atomic(self._sealed, self.vault.seal(data, b"accounts"))
            if os.path.exists(self._plain):
                os.remove(self._plain)
        else:
            _save_json(self._plain, acc)
            if os.path.exists(self._sealed):
                os.remove(self._sealed)

    def _all(self):
        return {k: (v if isinstance(v, dict) else {})
                for k, v in self._read_registry().items()}

    def _update(self, key, **fields):
        with _locked(self._lock):
            acc = self._all()
            acc.setdefault(key, {}).update(fields)
            self._write_registry(acc)

    def note(self, key, name):
        if not key or not name:
            return
        acc = self._all()
        if key in acc and acc[key].get("name") != name:
            self._update(key, name=name)

    def is_registered(self, key):
        return bool(self._all().get(key, {}).get("registered"))

    def check_session(self, session, refresh=False):
        # Never read profiles of unregistered accounts.
        if not self.is_registered(session.account):
            return False
        if refresh or not session._own_name:
            self.note(session.account, session.own_name())
        return True

    def set_registered(self, key, on=True):
        self._update(key, registered=bool(on))

    def registered(self):
        return [k for k, e in self._all().items() if e.get("registered")]

    def registered_labels(self):
        acc = self._all()
        for key, label in self._labels(acc).items():
            if acc[key].get("registered"):
                yield key, label

    def label(self, key):
        if not key:
            return "(계정 미상)"
        acc = self._all()
        acc.setdefault(key, {})
        return self._labels(acc)[key]

    @staticmethod
    def _labels(acc):
        """Keep first-seen numbering even when a literal name looks like a suffix."""
        labels, counts, used = {}, {}, set()
        for key, entry in acc.items():
            base = (entry.get("label") or entry.get("name") or "").strip() or "계정-" + key[:6]
            n = counts[base] = counts.get(base, 0) + 1
            name = base if n == 1 else f"{base}({n})"
            labels[key] = _display_key(used, name, ignore_case=True)
            used.add(labels[key].lower())
        return labels

    def set_label(self, key, label):
        self._update(key, label=label)

    def _any_store(self, key):
        """Move legacy named folders to random names once."""
        self.key_ready()
        root = os.path.join(self.base, "accounts")
        with _locked(self._lock):
            acc = self._all()
            entry = acc.setdefault(key, {})
            d = entry.get("dir")
            if not d:
                d = entry["dir"] = os.urandom(8).hex()
                old = os.path.join(root, key)
                if os.path.isdir(old):
                    os.rename(old, os.path.join(root, d))
                self._write_registry(acc)
        folder = os.path.join(root, d)
        readable = self._readable_dir(self._labels(acc)[key], folder)
        return Store(folder, self.vault, self.settings, readable=readable,
                     convert_lock=self._convert)

    def _readable_dir(self, label, d):
        """Find by ID suffix so account renames keep the same folder."""
        root = os.path.join(self.base, "readable")
        suffix = "_" + os.path.basename(d)[:8]
        if os.path.isdir(root):
            for name in os.listdir(root):
                if name.endswith(suffix):
                    return os.path.join(root, name)
        return os.path.join(root, safe_name(label, 30) + suffix)

    def store(self, key, cache=None):
        if not self.is_registered(key):
            raise PermissionError(
                "KakaoTalk account '%s' is not registered; it is not read or logged."
                % self.label(key))
        if cache is None:
            return self._any_store(key)
        if key not in cache:
            cache[key] = self._any_store(key)
        return cache[key]

    def all_stores(self, report=None):
        root = Path(self.base, "accounts")
        stores = [(k, self.store(k)) for k, e in self._all().items()
                  if e.get("registered") and (e.get("dir") or (root / k).is_dir())]
        if report is not None and root.is_dir():
            other = {p for p in root.iterdir() if p.is_dir()} - {Path(st.base) for _, st in stores}
            if other:
                report["other_accounts_unconverted"] = len(other)
        return stores

    def inspect_stores(self):
        """Check existing stores without opening a Store or creating SQLite sidecars."""
        target = ENC if self.settings()["encrypt_logs"] else PLAIN
        pending, bad_rows = set(), 0
        root = Path(self.base, "accounts")
        other = {p for p in root.glob("*") if p.is_dir()}
        for key, entry in self._all().items():
            if not entry.get("registered"):
                continue
            folder = root / (entry.get("dir") or key)
            other.discard(folder)
            if not entry.get("dir") and not folder.is_dir():
                continue
            db = folder / "store.db"
            if not entry.get("dir") or any((folder / p).exists() for p in
                                           ("logs", "watchlist.json", "state.json")):
                pending.add("migration")
            if not db.is_file():
                pending.add("store setup")
                continue
            # Immutable reads ignore WAL, so don't certify an uncheckpointed store.
            wal = folder / "store.db-wal"
            if wal.exists() and wal.stat().st_size:
                pending.add("WAL")
                continue
            uri = db.absolute().as_uri() + "?mode=ro&immutable=1"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
                row = con.execute("SELECT v FROM meta WHERE k='check'").fetchone()
                if row != (self.vault.check_value(),):
                    raise KeyMissing("Saved chats do not match this key.")
                bad_rows += con.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]
                if con.execute("SELECT 1 FROM rooms WHERE fmt!=? UNION ALL "
                               "SELECT 1 FROM attachments WHERE state='saved' AND file_fmt!=?",
                               (target, target)).fetchone():
                    pending.add("conversion")
        return bad_rows, pending, len(other)

    def set_encryption(self, on, cache=None, report=None):
        # The lock keeps a concurrent opposite switch from finishing on a stale target.
        with _convert_lock(self._convert):
            self.set_settings(encrypt_logs=bool(on))
            stores = self.all_stores(report)
            if cache is not None:
                cache.update(stores)
            total = sum(st.converted for _, st in stores)
            if not on:
                for _, st in stores:
                    if not st.converted:
                        st._finish_plain()
            return total


class Store:
    def __init__(self, base_dir, vault, settings, readable=None, convert_lock=None):
        self.base = base_dir
        self._convert_lock = convert_lock
        self.vault = vault
        self._settings = settings
        self.readable = readable or os.path.join(base_dir, "readable")
        self.db_path = os.path.join(base_dir, "store.db")
        self.files = os.path.join(base_dir, "files")
        self.tmp = os.path.join(base_dir, "tmp")
        self.files_kept = []
        self.mirror_redirects = []
        for d in (base_dir, self.files, self.tmp):
            os.makedirs(d, exist_ok=True)
        self._init_db()
        self.import_legacy()
        self.unconverted = 0
        self.converted = self.converge(wait=0)   # resumes an interrupted switch

    def _connect(self):
        con = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        con.execute("PRAGMA busy_timeout=30000")
        return con

    @contextlib.contextmanager
    def _db(self, write=False):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield con
            con.execute("COMMIT")
        except BaseException:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()

    def _init_db(self):
        new = not os.path.exists(self.db_path)
        con = self._connect()
        try:
            if new:
                con.execute("PRAGMA auto_vacuum=INCREMENTAL")   # only settable now
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA journal_size_limit=33554432")
            con.executescript(_SCHEMA)
            row = con.execute("SELECT v FROM meta WHERE k='check'").fetchone()
            check = self.vault.check_value()
            if row is None:
                con.execute("INSERT OR IGNORE INTO meta VALUES('check', ?)", (check,))
            elif row[0] != check:
                raise KeyMissing("This account's saved chats were encrypted with a "
                                 "different key. Restore the right key (restore_key).")
            for blob, in con.execute("SELECT info FROM rooms WHERE fmt=0"):
                info = json.loads(blob)
                if info.get("mirrored") and "mirrors" not in info:
                    self._adopt_mirrors(info["room_id"])
        finally:
            con.close()

    def _target(self):
        return ENC if self._settings().get("encrypt_logs") else PLAIN

    def _pack(self, obj, fmt, aad):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        return self.vault.seal(zlib.compress(data, 6), aad) if fmt == ENC else data

    def _unpack(self, blob, fmt, aad):
        data = zlib.decompress(self.vault.open(blob, aad)) if fmt == ENC else bytes(blob)
        return json.loads(data.decode("utf-8"))

    def _rkey(self, room_id, fmt):
        return self.vault.token("room", room_id) if fmt == ENC else "r:%s" % room_id

    def _mkey(self, room_id, log_id, fmt):
        return self.vault.token("msg", room_id, log_id) if fmt == ENC else str(log_id)

    @staticmethod
    def _aad(kind, *parts):
        return ("%s|%s" % (kind, "|".join(str(p) for p in parts))).encode()

    def _room(self, con, room_id):
        for fmt in (ENC, PLAIN):
            r = con.execute("SELECT id, fmt, info FROM rooms WHERE rkey=?",
                            (self._rkey(room_id, fmt),)).fetchone()
            if r:
                return r[0], r[1], self._unpack(r[2], r[1], self._aad("room", r[0]))
        return None

    def _put_room(self, con, room_id, **fields):
        """Create or update a room row (caller holds a write transaction)."""
        cur = self._room(con, room_id)
        if cur is None:
            fmt = self._target()
            info = {"room_id": str(room_id), "name": str(room_id), "tracked": False,
                    "auto": False, "attachments": None, "last": 0, "mirrored": 0}
            info.update(fields)
            con.execute("INSERT INTO rooms(rkey, fmt, info) VALUES(?, ?, x'')",
                        (self._rkey(room_id, fmt), fmt))
            rid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        else:
            rid, fmt, info = cur
            info.update(fields)
        con.execute("UPDATE rooms SET info=? WHERE id=?",
                    (self._pack(info, fmt, self._aad("room", rid)), rid))
        return rid, fmt, info

    def _rooms(self, counts=False):
        with self._db() as con:
            out = {}
            if counts:
                totals = dict(con.execute("SELECT room, COUNT(*) FROM messages GROUP BY room"))
            for rid, fmt, blob in con.execute("SELECT id, fmt, info FROM rooms"):
                info = self._unpack(blob, fmt, self._aad("room", rid))
                if counts:
                    info["logged"] = totals.get(rid, 0)
                out[info["room_id"]] = info
            return out

    def watchlist(self, auto=False):
        return {k: v["name"] for k, v in self._rooms().items()
                if v.get("tracked") and (not auto or v.get("auto"))}

    def auto_rooms(self):
        return self.watchlist(auto=True)

    def is_auto(self, room_id):
        return bool((self.room_info(room_id) or {}).get("auto"))

    def room_info(self, room_id):
        with self._db() as con:
            room = self._room(con, str(room_id))
            return room[2] if room else None

    def track(self, room_id, name="", auto=True):
        with self._db(write=True) as con:
            old = self._room(con, room_id)
            self._put_room(con, room_id, name=name or str(room_id), tracked=True,
                           auto=bool(auto))
            if auto and old and not old[2].get("auto") and "delivered" in old[2]:
                # Messages saved while it was not automatic are not new to a watcher.
                self._start_at_tail(room_id, con)
        if old and name and old[2].get("name") != name and self._target() == PLAIN:
            self._rename_readable(room_id, name)

    def untrack(self, room_id):
        """Untracking keeps messages."""
        with self._db(write=True) as con:
            cur = self._room(con, room_id)
            if not cur or not cur[2].get("tracked"):
                return False
            self._put_room(con, room_id, tracked=False, auto=False)
            return True

    def set_room_attachments(self, room_id, value):
        """Per-room attachment saving: True, False or None (= the setting)."""
        with self._db(write=True) as con:
            self._put_room(con, room_id, attachments=value)

    def last_sent_at(self, room_id):
        info = self.room_info(room_id)
        return int(info.get("last", 0)) if info else 0

    def _write_batch(self, room_id, batch):
        """Insert messages not saved yet; returns the new ones."""
        if not batch:
            return []
        fresh = []
        with self._db(write=True) as con:
            rid, fmt, info = self._put_room(con, room_id)
            for m in batch:
                mkey = self._mkey(room_id, m["log_id"], fmt)
                body = self._pack(m, fmt, self._aad("msg", rid, mkey))
                cur = con.execute(
                    "INSERT OR IGNORE INTO messages(room, mkey, sent_at, has_att, fmt, body)"
                    " VALUES(?,?,?,?,?,?)",
                    (rid, mkey, int(m.get("sent_at") or 0), int(bool(m.get("attachment"))),
                     fmt, body))
                if cur.rowcount:
                    fresh.append(m)
            last = max([int(info.get("last") or 0)] +
                       [int(m.get("sent_at") or 0) for m in batch])
            if last > int(info.get("last") or 0):
                self._put_room(con, room_id, last=last)   # never moves backwards
        return fresh

    def capture(self, room_id, fetch, page=1000, *, committed=None):
        """Append each committed page so callers keep it even if the next fetch fails."""
        written = [] if committed is None else committed
        last = self.last_sent_at(room_id)
        if not last:
            written += self._write_batch(room_id, fetch(None, page, False))
        else:
            since = max(0, last - 2)
            while True:
                batch = fetch(since, page, True)
                written += self._write_batch(room_id, batch)
                if len(batch) < page:
                    break
                since = batch[-1]["sent_at"], batch[-1]["log_id"]
        self.mirror(room_id)
        return written

    def watch_pending(self, rooms):
        """Follow insertion order, including late messages and pages saved by other writers.
        A room seen for the first time starts at its current tail, not its archive; an empty
        one at that time, so its first capture (recent history) is not new either.
        A damaged row comes back as (pos, None) so the position still moves past it."""
        pending, fresh, passed = {}, [], {}
        with self._db() as con:
            for rid, fmt, blob in con.execute("SELECT id, fmt, info FROM rooms").fetchall():
                try:
                    info = self._unpack(blob, fmt, self._aad("room", rid))
                except Exception:
                    continue
                room = info["room_id"]
                if rooms is not None and room not in rooms:
                    continue
                if "delivered" not in info:
                    fresh.append(room)
                    continue
                since = int(info.get("since") or 0)
                for pos, key, fmt, body, sent in con.execute(
                        "SELECT rowid, mkey, fmt, body, sent_at FROM messages WHERE room=? "
                        "AND rowid>? ORDER BY rowid", (rid, info.get("delivered", 0))):
                    if sent < since:
                        passed[room] = pos    # sent before the watch began
                        continue
                    try:
                        msg = self._unpack(body, fmt, self._aad("msg", rid, key))
                    except Exception:
                        msg = None
                    pending.setdefault(room, []).append((pos, msg))
        for room in fresh:
            self._start_at_tail(room)
        for room, pos in passed.items():
            if room not in pending:
                self.mark_delivered(room, pos)
        return pending

    def _start_at_tail(self, room_id, con=None):
        if con is None:
            with self._db(write=True) as con:
                return self._start_at_tail(room_id, con)
        cur = self._room(con, room_id)
        if not cur:
            return
        last, = con.execute("SELECT MAX(rowid) FROM messages WHERE room=?", (cur[0],)).fetchone()
        if last is None:
            # Nothing saved yet: messages sent before now (with a minute for clock skew)
            # are the first capture's history, not new.
            self._put_room(con, room_id, delivered=0, since=int(time.time()) - 60)
            return
        self._put_room(con, room_id, delivered=max(int(cur[2].get("delivered") or 0), last))

    def mark_delivered(self, room, pos):
        """Never moves backwards, so an older watcher cannot replay delivered messages."""
        with self._db(write=True) as con:
            cur = self._room(con, room)
            if cur and int(cur[2].get("delivered") or 0) >= pos:
                return
            self._put_room(con, room, delivered=pos)

    def _iter_messages(self, con, rid, since, until):
        q = "SELECT mkey, fmt, body FROM messages WHERE room=?"
        args = [rid]
        if since is not None:
            q += " AND sent_at>=?"
            args.append(int(since))
        if until is not None:
            q += " AND sent_at<?"
            args.append(int(until))
        q += " ORDER BY sent_at DESC, rowid DESC"
        for mkey, fmt, body in con.execute(q, args):
            try:
                yield mkey, self._unpack(body, fmt, self._aad("msg", rid, mkey))
            except Exception:
                continue                     # damaged row: skip, never stop reading

    def read_log(self, room_id, limit=50, match=None, since=None, until=None):
        """Filter newest first in [since, until), return in chronological order."""
        limit = int(limit)
        with self._db() as con:
            room = self._room(con, room_id)
            if not room:
                return []
            rid = room[0]
            out = []
            for mkey, m in self._iter_messages(con, rid, since, until):
                if match is None or match(m):
                    m.pop("_mkey", None)
                    att = m.get("attachment")
                    if att:
                        n = len(_urls(att)) or 1
                        saved = con.execute(
                            "SELECT COUNT(*) FROM attachments WHERE room=? AND mkey=? "
                            "AND state='saved' AND n>=0 AND n<?", (rid, mkey, n))
                        att["saved"] = saved.fetchone()[0] == n
                    out.append(m)
                    if len(out) >= limit:
                        break
        out.reverse()
        return out

    def log_count(self, room_id):
        with self._db() as con:
            room = self._room(con, room_id)
            if not room:
                return 0
            return con.execute("SELECT COUNT(*) FROM messages WHERE room=?",
                               (room[0],)).fetchone()[0]

    def find_message(self, room_id, log_id):
        with self._db() as con:
            room = self._room(con, room_id)
            if not room:
                return None
            mkey = self._mkey(room_id, log_id, room[1])
            r = con.execute("SELECT fmt, body FROM messages WHERE room=? AND mkey=?",
                            (room[0], mkey)).fetchone()
            return self._unpack(r[1], r[0], self._aad("msg", room[0], mkey)) if r else None

    def _policy(self, info):
        """(types allowed, max bytes) for a room, or None when not saving."""
        s = self._settings()
        on = info.get("attachments")
        if on is None:
            on = s.get("save_attachments")
        if not on:
            return None
        return set(s.get("attachment_types") or []), int(s.get("max_attachment_mb") or 25) << 20

    def _room_dir(self, room_id, name):
        """The plain-mode folder of a room (found by its id suffix)."""
        os.makedirs(self.readable, exist_ok=True)
        suffix = "_%s" % room_id
        for d in os.listdir(self.readable):
            if d.endswith(suffix):
                return os.path.join(self.readable, d)
        path = os.path.join(self.readable, safe_name(name) + suffix)
        os.makedirs(path, exist_ok=True)
        return path

    def _rename_readable(self, room_id, name):
        try:
            cur = self._room_dir(room_id, name)
            want = os.path.join(self.readable, "%s_%s" % (safe_name(name), room_id))
            if os.path.normcase(cur) != os.path.normcase(want) and not os.path.exists(want):
                os.rename(cur, want)
        except OSError:
            pass                                 # cosmetic; retried on next rename

    def _att_path(self, fmt, rel, room_id, name):
        if fmt == ENC:
            return os.path.join(self.base, rel)
        return os.path.join(self._room_dir(room_id, name), rel)

    def fetch_attachments(self, room_id, get, limit=0):
        """Newest first, limited by message, not file. Verify size and SHA-1 before saving."""
        counts = {"saved": 0, "skipped": 0, "gone": 0, "failed": 0}
        with self._db() as con:
            room = self._room(con, room_id)
            if not room:
                return counts
            rid, _fmt, info = room
            policy = self._policy(info)
            if policy is None:
                return counts
            types, max_bytes = policy
            done = {(k, n): (s, t) for k, n, s, t in con.execute(
                "SELECT mkey, n, state, tries FROM attachments WHERE room=?", (rid,))}
            todo, pending = [], set()
            q = con.execute("SELECT mkey, fmt, body FROM messages WHERE room=? AND "
                            "has_att=1 ORDER BY sent_at DESC", (rid,))
            for mkey, fmt, body in q:
                try:
                    m = self._unpack(body, fmt, self._aad("msg", rid, mkey))
                except Exception:
                    continue
                att = m.get("attachment") or {}
                for n, url in enumerate(_urls(att)):
                    st = done.get((mkey, n))
                    if st and (st[0] in ("saved", "gone") or st[1] >= 3):
                        continue
                    if st and st[0] == "skipped":
                        _, size = _expected(att, n)
                        if _kind(att) not in types or int(size or 0) > max_bytes:
                            continue
                        # Streaming downloads can exceed the cap even without a declared size.
                        row = con.execute("SELECT fmt, info FROM attachments WHERE room=? "
                                          "AND mkey=? AND n=?", (rid, mkey, n)).fetchone()
                        meta = self._unpack(row[1], row[0], self._aad("att", rid, mkey, n))
                        reason = meta.get("reason", "")
                        cap = re.search(r"larger than (\d+) MB", reason)
                        if reason != "type off" and (not cap or int(cap[1]) >= max_bytes >> 20):
                            continue
                    todo.append((mkey, n, url, att, m))
                    if limit:
                        pending.add(mkey)
                if limit and len(pending) >= int(limit):
                    break
        for mkey, n, url, att, m in todo:
            kind = _kind(att)
            sha, size = _expected(att, n)
            year = time.localtime(int(m.get("sent_at") or 0)).tm_year
            meta = {"kind": kind, "name": att.get("name"), "sha1": sha,
                    "sent_at": m.get("sent_at"), "log_id": m.get("log_id")}
            if kind not in types:
                self._record(room_id, mkey, n, "skipped", meta, reason="type off")
                counts["skipped"] += 1
                continue
            if size and int(size) > max_bytes:
                self._record(room_id, mkey, n, "skipped", meta, size=int(size),
                             reason="larger than %d MB" % (max_bytes >> 20))
                counts["skipped"] += 1
                continue
            tmp = os.path.join(self.tmp, "%s.part" % os.urandom(8).hex())
            try:
                got_size, got_sha = get(url, tmp, max_bytes)
                if (sha and got_sha.lower() != str(sha).lower()) or \
                        (size and int(size) != got_size):
                    raise RuntimeError("download does not match KakaoTalk's checksum")
                with open(tmp, "rb") as f:
                    meta["ext"] = _ext(att, f.read(16))
                meta["sha1"] = got_sha
                self._record(room_id, mkey, n, "saved", meta, size=got_size,
                             year=year, src=tmp)
                counts["saved"] += 1
            except Exception as ex:
                code = getattr(ex, "code", None)
                gone = code in (403, 404, 410)
                too_big = isinstance(ex, ValueError)
                state = "gone" if gone else "skipped" if too_big else "failed"
                self._record(room_id, mkey, n, state, meta,
                             reason=("HTTP %s" % code) if code else str(ex)[:120])
                counts[state] += 1
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        return counts

    def _place(self, src, fmt, rid, info, meta, n):
        if fmt == ENC:
            name = os.urandom(16).hex()
            rel = os.path.join("files", name[:2], name)
            dest = os.path.join(self.base, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            self.vault.seal_file(src, dest, self._aad("file", rid, meta.get("log_id"), n))
        else:
            folder = os.path.join(self._room_dir(info["room_id"], info["name"]), "attachments")
            os.makedirs(folder, exist_ok=True)
            name = _nice_name(meta, n)
            if meta.get("kind") == "file" and meta.get("name"):
                name = "%s_%s" % (_stamp(meta), name)
            dest = _unique(os.path.join(folder, name))
            shutil.copyfile(src, dest)
            rel = os.path.join("attachments", os.path.basename(dest))
        return dest, rel

    def _record(self, room_id, mkey, n, state, meta, size=0, year=0, reason="",
                src=None):
        """Place files inside the write transaction so mode switches cannot race."""
        placed = None
        try:
            with self._db(write=True) as con:
                rid, fmt, info = self._room(con, room_id)
                mkey = self._mkey(room_id, meta["log_id"], fmt)
                prev = con.execute("SELECT tries, state FROM attachments WHERE room=? AND "
                                   "mkey=? AND n=?", (rid, mkey, n)).fetchone()
                if prev and prev[1] == "saved":
                    return  # another fetch won; the caller discards its own .part
                tries = (prev[0] if prev else 0) + (state == "failed")
                meta = dict(meta, reason=reason) if reason else meta
                path = file_fmt = None
                if src:
                    placed, path = self._place(src, fmt, rid, info, meta, n)
                    file_fmt = fmt
                con.execute(
                    "INSERT OR REPLACE INTO attachments(room, mkey, n, state, tries, size,"
                    " kind, year, fmt, info, file_fmt, path) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, mkey, n, state, tries, int(size or 0), meta.get("kind") or "",
                     int(year or 0), fmt, self._pack(meta, fmt, self._aad("att", rid, mkey, n)),
                     file_fmt, path))
        except BaseException:
            if placed and os.path.exists(placed):
                os.remove(placed)
            raise

    def export_attachment(self, room_id, message, dest_dir):
        """Export only verified saved copies."""
        out = []
        with self._db() as con:
            room = self._room(con, room_id)
            if not room:
                return out
            rid, fmt, info = room
            mkey = self._mkey(room_id, message.get("log_id"), fmt)
            rows = con.execute("SELECT n, fmt, info, file_fmt, path FROM attachments "
                               "WHERE room=? AND mkey=? AND state='saved' ORDER BY n",
                               (rid, mkey)).fetchall()
        os.makedirs(dest_dir, exist_ok=True)
        for n, ifmt, blob, file_fmt, rel in rows:
            meta = self._unpack(blob, ifmt, self._aad("att", rid, mkey, n))
            src = self._att_path(file_fmt, rel, room_id, info["name"])
            nice = _nice_name(meta, n)
            dest = _unique(os.path.join(dest_dir, nice))
            tmp = dest + "." + os.urandom(6).hex() + ".part"
            h = hashlib.sha1()
            try:
                with open(tmp, "wb") as fo:
                    class _Tee:
                        def write(self, b):
                            h.update(b)
                            fo.write(b)
                    if file_fmt == ENC:
                        self.vault.open_file(src, _Tee(), self._aad("file", rid, meta.get("log_id"), n))
                    else:
                        with open(src, "rb") as fi:
                            for chunk in iter(lambda: fi.read(1 << 20), b""):
                                _Tee().write(chunk)
                if meta.get("sha1") and h.hexdigest().lower() != str(meta["sha1"]).lower():
                    raise RuntimeError("Saved copy of %s is damaged (checksum mismatch)." % nice)
                os.replace(tmp, dest)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(tmp)
                raise
            out.append(dest)
        return out

    @staticmethod
    def _mirror_hash(f, record):
        if os.fstat(f.fileno()).st_size == record[1]:
            digest = hashlib.file_digest(f, "sha256")
            if digest.hexdigest() == record[2]:
                return digest

    def _retire(self, path, matches, replacement=None):
        """Verify the file we moved, never delete by its public name. Windows
        rename fails rather than overwriting a file saved in the meantime."""
        moved = os.path.join(os.path.dirname(path), os.urandom(12).hex() + ".tmp")
        if os.path.islink(path) or not os.path.isfile(path):
            return False
        try:
            os.rename(path, moved)
        except OSError:
            return False
        published = False
        try:
            if not os.path.islink(moved) and os.path.isfile(moved):
                with open(moved, "rb") as f:
                    owned = matches(f)
                if owned:
                    if replacement:
                        os.rename(replacement, path)
                        published = True
                    os.remove(moved)
                    return True
        except OSError:
            pass
        try:
            os.rename(moved, path)
        except OSError:
            self.files_kept.append(moved)
        return published

    def _write_month(self, folder, month, record, data, rebuild):
        base = os.path.join(folder, month + ".jsonl")
        path = os.path.join(folder, record[0]) if record else base
        if record and not os.path.islink(path) and (
                not rebuild or record[1:] == [len(data), hashlib.sha256(data).hexdigest()]):
            with contextlib.suppress(OSError):
                with open(path, "rb" if rebuild else "r+b") as f:
                    digest = self._mirror_hash(f, record)
                    if digest:
                        if rebuild:
                            return record  # this month finished before a later write failed
                        if record[1]:  # an adopted file may lack its final newline
                            f.seek(-1, os.SEEK_END)
                            if f.read(1) != b"\n":
                                data = b"\n" + data
                        f.seek(0, os.SEEK_END)
                        f.write(data)
                        digest.update(data)
                        return [record[0], record[1] + len(data), digest.hexdigest()]

        tmp = tempfile.NamedTemporaryFile(dir=folder, delete=False)
        try:
            with tmp:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
            if rebuild and record and self._retire(
                    path, lambda f: self._mirror_hash(f, record), tmp.name):
                return [record[0], len(data), hashlib.sha256(data).hexdigest()]
            dest = _unique(base)
            os.rename(tmp.name, dest)  # Windows: never replace a newly arrived file
            if dest != path and os.path.exists(path):
                if path not in self.files_kept:
                    self.files_kept.append(path)
                self.mirror_redirects.append(dest)
            return [os.path.basename(dest), len(data), hashlib.sha256(data).hexdigest()]
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp.name)
            raise

    @staticmethod
    def _mirror_months(rows):
        by_month = {}
        for _rowid, sent, body in rows:
            month = time.strftime("%Y-%m", time.localtime(int(sent)))
            by_month.setdefault(month, []).append(body)
        newline = os.linesep.encode()
        for month, lines in by_month.items():
            yield month, newline.join(lines) + newline

    def _adopt_mirrors(self, room_id):
        """Released stores recorded only the watermark. Never reconsider a rejected file."""
        with self._db(write=True) as con:
            rid, fmt, info = self._room(con, room_id)
            if fmt != PLAIN or not info.get("mirrored") or "mirrors" in info:
                return  # another opener got here first
            mirrors = {}
            bodies = {body for body, in con.execute(
                "SELECT body FROM messages WHERE room=? AND fmt=0", (rid,))}
            with contextlib.suppress(OSError):
                folder = Path(self._room_dir(room_id, info["name"]))
                for path in folder.glob("*.jsonl"):
                    with contextlib.suppress(OSError):
                        if (not _MONTH_FILE.fullmatch(path.stem) or path.is_symlink()
                                or not path.is_file()):
                            continue
                        with path.open("rb") as f:
                            digest = hashlib.sha256()
                            for line in f:
                                body = line.removesuffix(b"\n").removesuffix(b"\r")
                                if body and body not in bodies:
                                    break
                                digest.update(line)
                            else:
                                mirrors[path.stem] = [path.name, f.tell(), digest.hexdigest()]
            self._put_room(con, room_id, mirrors=mirrors)

    def mirror(self, room_id):
        """Mirror failures must not abort capture; retry from the watermark."""
        if self._target() != PLAIN:
            return 0
        try:
            with self._db(write=True) as con:
                room = self._room(con, room_id)
                if not room or room[1] != PLAIN:
                    return 0
                rid, _, info = room
                wm = int(info.get("mirrored") or 0)
                rows = con.execute("SELECT rowid, sent_at, body FROM messages WHERE room=?"
                                   " AND rowid>? AND fmt=0 ORDER BY sent_at, rowid",
                                   (rid, wm)).fetchall()
                if not rows:
                    return 0
                folder = self._room_dir(room_id, info["name"])
                mirrors = info.get("mirrors", {})
                for done, (month, data) in enumerate(self._mirror_months(rows)):
                    try:
                        mirrors[month] = self._write_month(
                            folder, month, mirrors.get(month), data, not wm)
                    except Exception:
                        # Commit ownership of completed months; rebuild rather than append twice.
                        if done:
                            self._put_room(con, room_id, mirrored=0, mirrors=mirrors)
                        return 0
                self._put_room(con, room_id, mirrored=max(r[0] for r in rows), mirrors=mirrors)
                return len(rows)
        except Exception:
            return 0

    @staticmethod
    def _pending_files(con, target):
        return con.execute("SELECT COUNT(*) FROM attachments WHERE state='saved' "
                           "AND file_fmt IS NOT ?", (target,)).fetchone()[0]

    def _finish_plain(self):
        for room_id in self._rooms():
            self.mirror(room_id)
        managed = set()
        with self._db() as con:
            for rid, blob in con.execute("SELECT id, info FROM rooms WHERE fmt=0"):
                info = json.loads(blob)
                folder = Path(self._room_dir(info["room_id"], info["name"]))
                managed.update(folder / rec[0] for rec in info.get("mirrors", {}).values())
                managed.update(folder / path for path, in con.execute(
                    "SELECT path FROM attachments WHERE room=? AND file_fmt=0", (rid,)))
        self.files_kept.extend(str(p) for p in Path(self.readable).rglob("*")
                               if p.is_file() and p not in managed and str(p) not in self.files_kept)

    def converge(self, wait=900):
        """Resume one transaction per room, then one file at a time. Opening a store
        does not wait for a switch running elsewhere: mixed rows stay readable."""
        with _convert_lock(self._convert_lock, wait) as got:
            return self._converge() if got else 0

    def _converge(self):
        target = self._target()
        changed = 0
        with self._db() as con:
            ids = [r[0] for r in con.execute("SELECT id FROM rooms WHERE fmt!=?", (target,))]
            pending_files = self._pending_files(con, target)
            if target == ENC:
                quarantine = con.execute("SELECT id, raw FROM quarantine").fetchall()
        for rid in ids:
            if self._convert_room(rid, target):
                changed += 1
        self.files_kept = []
        if target == ENC:
            if pending_files:
                self._convert_files(target)
            for qid, raw in quarantine:
                try:
                    self.vault.open(raw, b"quarantine")
                except (InvalidTag, ValueError):
                    with self._db(write=True) as con:
                        con.execute("UPDATE quarantine SET raw=? WHERE id=? AND raw=?",
                                    (self.vault.seal(raw, b"quarantine"), qid, raw))
                        con.execute("INSERT OR REPLACE INTO meta VALUES('scrub', '1')")
            self._scrub()                     # after every plain row was replaced
            self.files_kept.extend(str(p) for p in Path(self.base).glob("legacy-*/*")
                                   if p.is_file() and p.suffix != ".enc")
            if os.path.isdir(self.readable):
                rooms = self._rooms()
                for room_id, info in rooms.items():
                    if info.get("mirrors"):
                        self._remove_mirrors(room_id)
                for d in os.listdir(self.readable):
                    if "_" in d and d.rpartition("_")[2] in rooms:
                        folder = os.path.join(self.readable, d)
                        with contextlib.suppress(OSError):
                            os.rmdir(os.path.join(folder, "attachments"))
                        with contextlib.suppress(OSError):
                            os.rmdir(folder)
                with contextlib.suppress(OSError):
                    os.rmdir(self.readable)
                    os.rmdir(os.path.dirname(self.readable))
                kept = set(self.files_kept)
                self.files_kept.extend(os.path.join(root, f) for root, _, files in os.walk(self.readable)
                                       for f in files if os.path.join(root, f) not in kept)
        if target == PLAIN and (changed or pending_files):
            if pending_files:
                self._convert_files(target)
            self._finish_plain()
        self.unconverted = 0
        if pending_files:
            with self._db() as con:
                self.unconverted = self._pending_files(con, target)
        return changed

    def _remove_mirrors(self, room_id):
        with self._db(write=True) as con:
            _, fmt, info = self._room(con, room_id)
            if fmt != ENC:
                return
            folder = self._room_dir(room_id, info["name"])
            mirrors = info.get("mirrors", {})
            count = len(mirrors)
            for month, record in list(mirrors.items()):
                path = os.path.join(folder, record[0])
                if self._retire(path, lambda f: self._mirror_hash(f, record)):
                    del mirrors[month]
            if len(mirrors) != count:
                self._put_room(con, room_id, mirrors=mirrors)

    def _scrub(self):
        """Plain text replaced in place stays in free pages until the file is rebuilt,
        and in the main file until the rebuilt pages are checkpointed. Stage '1' needs
        VACUUM, '2' only a complete checkpoint; the flag goes once both are done."""
        con = self._connect()
        try:
            row = con.execute("SELECT v FROM meta WHERE k='scrub'").fetchone()
            if not row:
                return
            if row[0] == "1":
                con.execute("VACUUM")
                con.execute("UPDATE meta SET v='2' WHERE k='scrub'")
            con.execute("PRAGMA busy_timeout=2000")   # don't hold up the caller for a reader
            busy, _, _ = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if not busy:
                con.execute("DELETE FROM meta WHERE k='scrub'")
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass                              # busy or out of space: retried on the next open
        finally:
            con.close()

    def _convert_room(self, rid, target):
        with self._db(write=True) as con:
            if self._target() != target:
                return False                  # switched again meanwhile
            r = con.execute("SELECT fmt, info FROM rooms WHERE id=?", (rid,)).fetchone()
            if not r or r[0] == target:
                return False
            if target == ENC:                 # committed with the rows it covers
                con.execute("INSERT OR REPLACE INTO meta VALUES('scrub', '1')")
            info = self._unpack(r[1], r[0], self._aad("room", rid))
            room_id = info["room_id"]
            if target == PLAIN:
                info["mirrored"] = 0
            con.execute("UPDATE rooms SET rkey=?, fmt=?, info=? WHERE id=?",
                        (self._rkey(room_id, target), target,
                         self._pack(info, target, self._aad("room", rid)), rid))
            keymap = {}
            for rowid, mkey, fmt, body in con.execute(
                    "SELECT rowid, mkey, fmt, body FROM messages WHERE room=?", (rid,)).fetchall():
                try:
                    m = self._unpack(body, fmt, self._aad("msg", rid, mkey))
                except Exception:
                    if target == ENC:
                        body = self.vault.seal(body, b"quarantine")
                    con.execute("INSERT INTO quarantine(source, raw, at) VALUES(?,?,?)",
                                ("message %s/%s" % (rid, mkey), body, int(time.time())))
                    con.execute("DELETE FROM messages WHERE rowid=?", (rowid,))
                    continue
                new = self._mkey(room_id, m["log_id"], target)
                keymap[mkey] = new
                con.execute("UPDATE messages SET mkey=?, fmt=?, body=? WHERE rowid=?",
                            (new, target, self._pack(m, target, self._aad("msg", rid, new)),
                             rowid))
            for mkey, n, fmt, blob in con.execute(
                    "SELECT mkey, n, fmt, info FROM attachments WHERE room=?", (rid,)).fetchall():
                new = keymap.get(mkey, mkey)
                meta = self._unpack(blob, fmt, self._aad("att", rid, mkey, n))
                con.execute("UPDATE attachments SET mkey=?, fmt=?, info=? WHERE room=? AND "
                            "mkey=? AND n=?",
                            (new, target, self._pack(meta, target, self._aad("att", rid, new, n)),
                             rid, mkey, n))
        return True

    def _convert_files(self, target):
        with self._db() as con:
            rows = con.execute("SELECT room, mkey, n, file_fmt, path, fmt, info FROM "
                               "attachments WHERE state='saved' AND file_fmt!=?",
                               (target,)).fetchall()
        for rid, mkey, n, file_fmt, rel, ifmt, blob in rows:
            with self._db() as con:
                r = con.execute("SELECT fmt, info FROM rooms WHERE id=?", (rid,)).fetchone()
            info = self._unpack(r[1], r[0], self._aad("room", rid))
            room_id = info["room_id"]
            tmp = copy = os.path.join(self.tmp, "%s.conv" % os.urandom(8).hex())
            try:
                meta = self._unpack(blob, ifmt, self._aad("att", rid, mkey, n))
                src = self._att_path(file_fmt, rel, room_id, info["name"])
                before = os.stat(src)
                shutil.copyfile(src, tmp)
                with open(tmp, "rb") as f:
                    verified = hashlib.file_digest(f, "sha1" if target == ENC else "sha256")
                if target == ENC:
                    if verified.hexdigest() != meta.get("sha1"):
                        continue  # the user replaced the saved file
                else:
                    with tempfile.NamedTemporaryFile(dir=self.tmp, delete=False) as fo:
                        copy = fo.name
                        self.vault.open_file(tmp, fo, self._aad("file", rid, meta.get("log_id"), n))
                if self._record_move(rid, mkey, n, room_id, meta, copy, target):
                    def matches(f):
                        after = os.fstat(f.fileno())
                        return (before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns
                                and hashlib.file_digest(f, verified.name).digest() == verified.digest())

                    self._retire(src, matches)
                    if target == PLAIN and os.path.lexists(src):
                        self.files_kept.append(src)  # readable leftovers are listed by converge
            except (OSError, ValueError, InvalidTag, zlib.error):
                continue          # still pending; retry on reopening
            finally:
                for path in {tmp, copy}:
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(path)

    def _record_move(self, rid, mkey, n, room_id, meta, src, target):
        with self._db(write=True) as con:
            row = con.execute("SELECT file_fmt FROM attachments WHERE room=? AND mkey=? "
                              "AND n=?", (rid, mkey, n)).fetchone()
            if not row or row[0] == target:
                return False
            info = self._room(con, room_id)[2]
            _, rel = self._place(src, target, rid, info, meta, n)
            con.execute("UPDATE attachments SET file_fmt=?, path=? WHERE room=? AND "
                        "mkey=? AND n=?", (target, rel, rid, mkey, n))
        return True

    def usage(self):
        with self._db() as con:
            by_room = {}
            for rid, cnt in con.execute("SELECT room, COUNT(*) FROM messages GROUP BY room"):
                by_room[rid] = {"messages": cnt, "attachment_bytes": 0}
            for rid, b in con.execute("SELECT room, SUM(size) FROM attachments WHERE "
                                      "state='saved' GROUP BY room"):
                by_room.setdefault(rid, {"messages": 0})["attachment_bytes"] = b or 0
            kinds = {}
            for kind, year, cnt, b in con.execute(
                    "SELECT kind, year, COUNT(*), SUM(size) FROM attachments WHERE "
                    "state='saved' GROUP BY kind, year"):
                kinds.setdefault(kind or "?", {})[str(year)] = {"count": cnt, "bytes": b or 0}
            skipped = con.execute("SELECT COUNT(*) FROM attachments WHERE state='skipped'"
                                  ).fetchone()[0]
            pending = self._pending_files(con, self._target())
            rooms = {}
            count = 0
            for rid, fmt, blob in con.execute("SELECT id, fmt, info FROM rooms"):
                count += 1
                if rid in by_room:
                    info = self._unpack(blob, fmt, self._aad("room", rid))
                    name = info["name"]
                    rooms[_display_key(rooms, name)] = by_room[rid]

        def size_of(path):
            total = 0
            for root, _d, files in os.walk(path):
                for f in files:
                    try:
                        total += os.path.getsize(os.path.join(root, f))
                    except OSError:
                        pass
            return total

        db = sum(os.path.getsize(self.db_path + s) for s in ("", "-wal")
                 if os.path.exists(self.db_path + s))
        return {"database_bytes": db,
                "encrypted_files_bytes": size_of(self.files),
                "readable_bytes": size_of(self.readable),
                "attachments_by_kind_year": kinds,
                "attachments_skipped": skipped,
                "attachments_unconverted": pending,
                "rooms": rooms,
                "saved_rooms": count}

    def compact(self, pages=2000):
        con = self._connect()
        try:
            con.execute("PRAGMA incremental_vacuum(%d)" % int(pages))
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()

    def import_legacy(self, src_dir=None):
        """Verify each room before archiving legacy files. Quarantine unreadable lines."""
        src = src_dir or self.base
        logs = os.path.join(src, "logs")
        wl_path, st_path = os.path.join(src, "watchlist.json"), os.path.join(src, "state.json")
        self._drop_old_legacy()
        if not (os.path.isdir(logs) or os.path.exists(wl_path) or os.path.exists(st_path)):
            return 0
        wl = _load_json(wl_path, {"rooms": {}}).get("rooms", {})
        state = _load_json(st_path, {})
        imported = 0
        with self._db(write=True) as con:
            for room_id, v in wl.items():
                e = v if isinstance(v, dict) else {"name": v, "auto": True}
                self._put_room(con, room_id, name=e.get("name") or room_id, tracked=True,
                               auto=bool(e.get("auto")))
            for room_id, last in state.items():
                cur = self._room(con, room_id)
                if not cur or int(cur[2].get("last") or 0) < int(last):
                    self._put_room(con, room_id, last=int(last))
        moved = []
        for fn in sorted(os.listdir(logs)) if os.path.isdir(logs) else []:
            if not fn.endswith(".jsonl"):
                continue
            room_id = fn[:-6]
            msgs, bad = [], []
            decrypted = False
            with open(os.path.join(logs, fn), encoding="utf-8") as f:
                for ln in f:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        if ln.startswith("E1:"):
                            msgs.append(json.loads(self.vault.open_legacy_line(ln)))
                            decrypted = True
                        else:
                            msgs.append(json.loads(ln))
                    except Exception:
                        bad.append(ln)
            if not decrypted and any(ln.startswith("E1:") for ln in bad):
                raise KeyMissing("Cannot open legacy logs. Restore the right key (restore_key).")
            for i in range(0, len(msgs), 2000):
                imported += len(self._write_batch(room_id, msgs[i:i + 2000]))
            with self._db(write=True) as con:
                for ln in bad:
                    raw = ln.encode("utf-8")
                    if self._target() == ENC:
                        raw = self.vault.seal(raw, b"quarantine")
                    con.execute("INSERT INTO quarantine(source, raw, at) VALUES(?,?,?)",
                                ("legacy %s" % fn, raw, int(time.time())))
                room = self._room(con, room_id)
                want = {str(m.get("log_id")) for m in msgs}
                have = {k for (k,) in con.execute("SELECT mkey FROM messages WHERE room=?",
                                                  (room[0],))} if room else set()
                need = {self._mkey(room_id, lid, room[1]) for lid in want} if room else want
            if need - have:
                raise RuntimeError("Import check failed for %s; the old file was kept." % fn)
            moved.append(os.path.join(logs, fn))
        # keep the old files for a while — sealed when encrypting, so no plain
        # copy of the chats lingers
        dest = os.path.join(self.base, "legacy-%s" % time.strftime("%Y%m%d"))
        for path in moved + [p for p in (wl_path, st_path) if os.path.exists(p)]:
            os.makedirs(dest, exist_ok=True)
            if self._target() == ENC:
                with open(path, "rb") as f:
                    sealed = self.vault.seal(f.read(), b"legacy")
                _write_atomic(_unique(os.path.join(dest, os.path.basename(path) + ".enc")),
                              sealed)
                os.remove(path)
            else:
                os.replace(path, _unique(os.path.join(dest, os.path.basename(path))))
        try:
            os.rmdir(logs)
            os.remove(os.path.join(src, "store.lock"))   # older versions' lock file
        except OSError:
            pass
        for room_id in self._rooms():
            self.mirror(room_id)
        return imported

    def _drop_old_legacy(self):
        cutoff = time.time() - LEGACY_KEEP_DAYS * 86400
        for d in os.listdir(self.base):
            p = os.path.join(self.base, d)
            if not d.startswith("legacy-") or not os.path.isdir(p) or os.path.getmtime(p) >= cutoff:
                continue
            with contextlib.suppress(OSError, InvalidTag, ValueError):
                files = list(Path(p).iterdir())
                if all(f.suffix == ".enc" and not f.is_symlink() for f in files):
                    for f in files:
                        self.vault.open(f.read_bytes(), b"legacy")
                    for f in files:
                        f.unlink()
                    os.rmdir(p)
