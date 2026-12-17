"""Saved chats: one SQLite database per registered account.

Only *registered* KakaoTalk accounts are read or saved, and every account has
its own folder and database, so accounts never mix (even for a room both are
in).

Layout (under the data folder, see paths.py):
    settings.json            plain; holds no chat data
    key.dpapi                encryption key (Windows-protected), see vault.py
    accounts.json | .enc     account registry (sealed when encrypting)
    accounts/<random>/store.db          rooms, messages, attachment records
    accounts/<random>/files/<xx>/<hex>  encrypted attachments (no names)
    readable/<account>_<id>/<room>_<room id>/   plain mode only:
        <YYYY-MM>.jsonl                 readable copy of the messages
        attachments/<date>_<name>       the attachments themselves

Encryption (settings "encrypt_logs", on by default) covers message bodies,
room names and ids, account names and attachment names and contents. Left in
clear: message times (for date ranges), counts and sizes. Every row carries
its own format flag, so a store switching modes stays readable throughout;
a room is always converted in one transaction, and an interrupted switch
resumes the next time the store is opened.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import msvcrt
import os
import re
import shutil
import sqlite3
import threading
import time
import zlib

from .vault import KeyMissing, Vault

DEFAULT_SETTINGS = {
    "encrypt_logs": True,
    "save_attachments": None,            # None = not asked yet
    "attachment_types": ["image", "file"],
    "max_attachment_mb": 25,
}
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


# -- small file helpers ------------------------------------------------------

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


_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *("COM%d" % i for i in range(1, 10)),
             *("LPT%d" % i for i in range(1, 10))}


def safe_name(name, limit=60):
    """A Windows-safe file name part."""
    s = _BAD.sub("_", str(name or "")).strip().rstrip(". ")
    if s.split(".")[0].upper() in _RESERVED:
        s = "_" + s
    return (s[:limit].rstrip(". ") or "_")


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


def _expected(att, n):
    """(sha1, size) KakaoTalk declared for attachment n, if any."""
    if att.get("kind") == "images":
        sha = (att.get("sha1s") or [None] * (n + 1))
        siz = (att.get("sizes") or [None] * (n + 1))
        return (sha[n] if n < len(sha) else None), (siz[n] if n < len(siz) else None)
    return att.get("sha1"), att.get("size")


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


# -- accounts ----------------------------------------------------------------

class Accounts:
    """Registry of KakaoTalk accounts seen on this PC, plus shared settings."""

    def __init__(self, base_dir):
        self.base = base_dir
        os.makedirs(base_dir, exist_ok=True)
        self.vault = Vault(os.path.join(base_dir, "key.dpapi"))
        self._set = os.path.join(base_dir, "settings.json")
        self._plain = os.path.join(base_dir, "accounts.json")
        self._sealed = os.path.join(base_dir, "accounts.enc")
        self._lock = os.path.join(base_dir, "accounts.lock")

    # -- settings -----------------------------------------------------------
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
        """First run: write the defaults and make the key (only if no data
        could need an older one)."""
        if not self.has_settings():
            self.set_settings(**self.settings())
        self.key_ready()

    # -- key ----------------------------------------------------------------
    def _has_encrypted_data(self):
        if os.path.exists(self._sealed):
            return True
        root = os.path.join(self.base, "accounts")
        return os.path.isdir(root) and any(
            os.path.exists(os.path.join(root, d, "store.db")) for d in os.listdir(root))

    def key_ready(self):
        """Load the key; create it only when nothing saved could need an
        older key (a fresh install). Raises KeyMissing otherwise."""
        if self.vault.exists():
            return self.vault.load()
        if self._has_encrypted_data():
            raise KeyMissing(
                "The encryption key is missing (%s), but saved chats exist. Restore "
                "the key from its recovery file (restore_key); a new key would not "
                "open them." % self.vault.key_path)
        return self.vault.create()

    # -- registry -----------------------------------------------------------
    def _read_registry(self):
        if os.path.exists(self._sealed):
            self.key_ready()
            with open(self._sealed, "rb") as f:
                return json.loads(self.vault.open(f.read(), b"accounts"))
        return _load_json(self._plain, {})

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
        """Remember an account's profile nickname (kept current)."""
        if not key or not name:
            return
        acc = self._all()
        if key in acc and acc[key].get("name") != name:
            self._update(key, name=name)

    def is_registered(self, key):
        return bool(self._all().get(key, {}).get("registered"))

    def set_registered(self, key, on=True):
        self._update(key, registered=bool(on))

    def registered(self):
        return [k for k, e in self._all().items() if e.get("registered")]

    def label(self, key):
        """Display name: the user's label, else the profile nickname; accounts
        sharing a name get "(2)", "(3)" in the order first seen."""
        if not key:
            return "(계정 미상)"
        acc = self._all()

        def base(k):
            e = acc.get(k, {})
            return e.get("label") or e.get("name") or "계정-%s" % k[:6]

        mine = base(key)
        same = [k for k in acc if base(k) == mine]
        if key in same and same.index(key) > 0:
            return "%s(%d)" % (mine, same.index(key) + 1)
        return mine

    def set_label(self, key, label):
        self._update(key, label=label)

    def _dir(self, key):
        """The account's folder: a random name kept in the registry. An
        older version's folder (named after the KakaoTalk user folder) is
        renamed once."""
        acc = self._all()
        d = acc.get(key, {}).get("dir")
        root = os.path.join(self.base, "accounts")
        if not d:
            d = os.urandom(8).hex()
            old = os.path.join(root, key)
            os.makedirs(root, exist_ok=True)
            if os.path.isdir(old):
                os.rename(old, os.path.join(root, d))
            self._update(key, dir=d)
        return os.path.join(root, d)

    def _readable_dir(self, key, d):
        """Plain-mode folder of an account: '<name>_<id>', found by its id so
        a renamed account keeps its folder."""
        root = os.path.join(self.base, "readable")
        suffix = "_" + os.path.basename(d)[:8]
        if os.path.isdir(root):
            for name in os.listdir(root):
                if name.endswith(suffix):
                    return os.path.join(root, name)
        return os.path.join(root, safe_name(self.label(key), 30) + suffix)

    def _any_store(self, key):
        self.key_ready()
        d = self._dir(key)
        return Store(d, self.vault, self.settings, readable=self._readable_dir(key, d))

    def store(self, key):
        """The account's own store. Refuses unregistered accounts."""
        if not self.is_registered(key):
            raise PermissionError(
                "KakaoTalk account '%s' is not registered; it is not read or logged."
                % self.label(key))
        return self._any_store(key)

    def all_stores(self):
        return [(k, self._any_store(k)) for k in self._all() if self._all()[k].get("dir")
                or os.path.isdir(os.path.join(self.base, "accounts", k))]

    def set_encryption(self, on):
        """Switch encryption; every account store converts (and resumes by
        itself if interrupted). Returns the rooms converted."""
        self.set_settings(encrypt_logs=bool(on))
        return sum(st.converted + st.converge() for _k, st in self.all_stores())

    def label_message(self, m, key):
        out = dict(m)
        out["account"] = self.label(key)
        return out


# -- one account's store -------------------------------------------------------

class Store:
    """One account's rooms, messages and attachments."""

    def __init__(self, base_dir, vault, settings, readable=None):
        self.base = base_dir
        self.vault = vault
        self._settings = settings
        self.readable = readable or os.path.join(base_dir, "readable")
        self.db_path = os.path.join(base_dir, "store.db")
        self.files = os.path.join(base_dir, "files")
        self.tmp = os.path.join(base_dir, "tmp")
        for d in (base_dir, self.files, self.tmp):
            os.makedirs(d, exist_ok=True)
        self._init_db()
        self.import_legacy()
        self.converted = self.converge()     # resumes an interrupted switch

    # -- database -----------------------------------------------------------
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
        finally:
            con.close()

    def _target(self):
        return ENC if self._settings().get("encrypt_logs") else PLAIN

    # -- packing ------------------------------------------------------------
    def _pack(self, obj, fmt, aad):
        """Plain rows stay JSON text; encrypted rows are compressed first
        (chat text shrinks to about a quarter)."""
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

    # -- rooms --------------------------------------------------------------
    def _room(self, con, room_id):
        """(id, fmt, info) of a room, or None."""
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

    def _rooms(self):
        with self._db() as con:
            out = {}
            for rid, fmt, blob in con.execute("SELECT id, fmt, info FROM rooms"):
                info = self._unpack(blob, fmt, self._aad("room", rid))
                out[info["room_id"]] = info
            return out

    def watchlist(self):
        """Saved rooms: {room_id: name}."""
        return {k: v["name"] for k, v in self._rooms().items() if v.get("tracked")}

    def auto_rooms(self):
        """Rooms the user asked to record continuously: {room_id: name}."""
        return {k: v["name"] for k, v in self._rooms().items()
                if v.get("tracked") and v.get("auto")}

    def is_auto(self, room_id):
        return bool(self._rooms().get(str(room_id), {}).get("auto"))

    def room_info(self, room_id):
        return self._rooms().get(str(room_id))

    def track(self, room_id, name="", auto=True):
        with self._db(write=True) as con:
            old = self._room(con, room_id)
            self._put_room(con, room_id, name=name or str(room_id), tracked=True,
                           auto=bool(auto))
        if old and name and old[2].get("name") != name and self._target() == PLAIN:
            self._rename_readable(room_id, name)

    def untrack(self, room_id):
        """Remove from the saved list; its messages are kept."""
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
        info = self._rooms().get(str(room_id))
        return int(info.get("last", 0)) if info else 0

    # -- capture ------------------------------------------------------------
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

    def capture(self, room_id, fetch, page=1000):
        """Save everything newer than the last capture.

        `fetch(since, limit, oldest_first)` returns messages oldest-first.
        The first capture of a room starts from its latest `page` messages;
        after that every message since the last capture is taken page by
        page, so a long gap loses nothing. Reading KakaoTalk happens outside
        any database transaction. Returns the messages newly saved."""
        last = self.last_sent_at(room_id)
        if not last:
            written = self._write_batch(room_id, fetch(None, page, False))
        else:
            written = []
            while True:
                since = max(0, self.last_sent_at(room_id) - 2)
                batch = fetch(since, page, True)
                written += self._write_batch(room_id, batch)
                if len(batch) < page or max(0, self.last_sent_at(room_id) - 2) <= since:
                    break
        if written:
            self.mirror(room_id)
        return written

    # -- reading ------------------------------------------------------------
    def _iter_messages(self, con, rid, since=None, until=None, newest_first=True):
        q = "SELECT mkey, fmt, body FROM messages WHERE room=?"
        args = [rid]
        if since is not None:
            q += " AND sent_at>=?"
            args.append(int(since))
        if until is not None:
            q += " AND sent_at<?"
            args.append(int(until))
        q += " ORDER BY sent_at %s, rowid %s" % (("DESC",) * 2 if newest_first else ("ASC",) * 2)
        for mkey, fmt, body in con.execute(q, args):
            try:
                yield mkey, self._unpack(body, fmt, self._aad("msg", rid, mkey))
            except Exception:
                continue                     # damaged row: skip, never stop reading

    def read_log(self, room_id, limit=50, match=None, since=None, until=None):
        """The newest `limit` saved messages (oldest first), optionally only
        those where match(message) is true and within [since, until)."""
        limit = int(limit)
        with self._db() as con:
            room = self._room(con, room_id)
            if not room:
                return []
            rid = room[0]
            out = []
            for mkey, m in self._iter_messages(con, rid, since, until):
                if match is None or match(m):
                    m["_mkey"] = mkey
                    out.append(m)
                    if len(out) >= limit:
                        break
            states = {(k, n): s for k, n, s in con.execute(
                "SELECT mkey, n, state FROM attachments WHERE room=?", (rid,))}
        out.reverse()
        for m in out:
            mkey = m.pop("_mkey")
            if m.get("attachment"):
                n = len(_urls(m["attachment"])) or 1
                m["attachment"]["saved"] = all(states.get((mkey, i)) == "saved"
                                               for i in range(n))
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

    # -- attachments --------------------------------------------------------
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
        """Save copies of logged attachments not saved yet (their links
        expire within days, so this runs right after each capture).

        `get(url, dest_path, max_bytes)` streams the download into dest_path
        and returns (size, sha1_hex); it raises on HTTP errors (with `.code`)
        and ValueError when larger than max_bytes. Each download is checked
        against the size and SHA-1 KakaoTalk declared for it. Newest first;
        `limit` caps how many messages one call handles."""
        counts = {"saved": 0, "skipped": 0, "gone": 0, "failed": 0}
        with self._db() as con:
            room = self._room(con, room_id)
            if not room:
                return counts
            rid, _fmt, info = room
            policy = self._policy(info)
            if policy is None:
                return counts
            done = {(k, n): (s, t) for k, n, s, t in con.execute(
                "SELECT mkey, n, state, tries FROM attachments WHERE room=?", (rid,))}
            todo = []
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
                    if st and (st[0] in ("saved", "gone", "skipped") or st[1] >= 3):
                        continue
                    todo.append((mkey, n, url, att, m))
                if limit and len({t[0] for t in todo}) >= int(limit):
                    break
        types, max_bytes = policy
        for mkey, n, url, att, m in todo:
            kind = _kind(att)
            sha, size = _expected(att, n)
            year = int(time.strftime("%Y", time.localtime(int(m.get("sent_at") or 0))))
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
                counts["gone" if gone else "skipped" if too_big else "failed"] += 1
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        return counts

    def _nice_name(self, meta, n):
        t = time.strftime("%Y-%m-%d_%H%M", time.localtime(int(meta.get("sent_at") or 0)))
        if meta.get("kind") == "file" and meta.get("name"):
            return "%s_%s" % (t, safe_name(meta["name"], 120))
        label = {"image": "사진", "video": "동영상"}.get(meta.get("kind"), "첨부")
        return "%s_%s%s%s" % (t, label, "_%d" % (n + 1) if n else "", meta.get("ext", ""))

    def _record(self, room_id, mkey, n, state, meta, size=0, year=0, reason="",
                src=None):
        """Write one attachment record; with `src`, also store the file.
        The file is placed inside the same write transaction, so a mode
        switch can never leave it in the wrong form."""
        placed = None
        try:
            with self._db(write=True) as con:
                rid, fmt, info = self._room(con, room_id)
                prev = con.execute("SELECT tries FROM attachments WHERE room=? AND "
                                   "mkey=? AND n=?", (rid, mkey, n)).fetchone()
                tries = (prev[0] if prev else 0) + (state == "failed")
                meta = dict(meta, reason=reason) if reason else meta
                path = file_fmt = None
                if src:
                    if fmt == ENC:
                        name = os.urandom(16).hex()
                        rel = os.path.join("files", name[:2], name)
                        dest = os.path.join(self.base, rel)
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        self.vault.seal_file(src, dest, self._aad("file", rid, meta.get("log_id"), n))
                    else:
                        folder = os.path.join(self._room_dir(room_id, info["name"]),
                                              "attachments")
                        os.makedirs(folder, exist_ok=True)
                        dest = _unique(os.path.join(folder, self._nice_name(meta, n)))
                        shutil.copyfile(src, dest)
                        rel = os.path.join("attachments", os.path.basename(dest))
                    placed, path, file_fmt = dest, rel, fmt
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
        """Copy a message's saved attachments (decrypted, checked against
        their SHA-1) into dest_dir under readable names. [] if none saved."""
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
            nice = (safe_name(meta["name"], 120) if meta.get("kind") == "file" and meta.get("name")
                    else self._nice_name(meta, n))
            dest = _unique(os.path.join(dest_dir, nice))
            tmp = dest + ".part"
            h = hashlib.sha1()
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
                os.remove(tmp)
                raise RuntimeError("Saved copy of %s is damaged (checksum mismatch)." % nice)
            os.replace(tmp, dest)
            out.append(dest)
        return out

    # -- plain-mode readable copy ---------------------------------------------
    def mirror(self, room_id):
        """Plain mode: append new messages to <room>/<YYYY-MM>.jsonl. Never
        fails a capture; a missed write is caught up next time."""
        if self._target() != PLAIN:
            return 0
        try:
            with self._db(write=True) as con:
                rid, fmt, info = self._room(con, room_id)
                if fmt != PLAIN:
                    return 0
                folder = self._room_dir(room_id, info["name"])
                wm = int(info.get("mirrored") or 0)
                rows = con.execute("SELECT rowid, sent_at, body FROM messages WHERE room=?"
                                   " AND rowid>? AND fmt=0 ORDER BY sent_at, rowid",
                                   (rid, wm)).fetchall()
                if not rows:
                    return 0
                by_month = {}
                for _rowid, sent, body in rows:
                    month = time.strftime("%Y-%m", time.localtime(int(sent)))
                    by_month.setdefault(month, []).append(bytes(body).decode("utf-8"))
                for month, lines in by_month.items():
                    with open(os.path.join(folder, month + ".jsonl"), "a",
                              encoding="utf-8") as f:
                        f.write("\n".join(lines) + "\n")
                self._put_room(con, room_id, mirrored=max(r[0] for r in rows))
                return len(rows)
        except Exception:
            return 0

    # -- encryption switch ------------------------------------------------------
    def converge(self):
        """Bring every room (and its attachment files) to the current
        setting. Each room's rows convert in one transaction; files follow
        one by one. Safe to interrupt and re-run. Returns rooms converted."""
        target = self._target()
        changed = 0
        with self._db() as con:
            ids = [r[0] for r in con.execute("SELECT id FROM rooms WHERE fmt!=?", (target,))]
            pending_files = con.execute(
                "SELECT COUNT(*) FROM attachments WHERE state='saved' AND file_fmt!=?",
                (target,)).fetchone()[0]
        for rid in ids:
            self._convert_room(rid, target)
            changed += 1
        if pending_files:
            self._convert_files(target)
        if target == ENC and os.path.isdir(self.readable):
            with self._db() as con:
                left = con.execute("SELECT COUNT(*) FROM attachments WHERE state='saved' "
                                   "AND file_fmt=0").fetchone()[0]
            if not left:
                shutil.rmtree(self.readable, ignore_errors=True)
                try:
                    os.rmdir(os.path.dirname(self.readable))    # 'readable' if empty
                except OSError:
                    pass
        if target == PLAIN and (changed or pending_files):
            for room_id in self._rooms():
                self.mirror(room_id)
        return changed

    def _convert_room(self, rid, target):
        with self._db(write=True) as con:
            r = con.execute("SELECT fmt, info FROM rooms WHERE id=?", (rid,)).fetchone()
            if not r or r[0] == target:
                return
            info = self._unpack(r[1], r[0], self._aad("room", rid))
            room_id = info["room_id"]
            if target == PLAIN:
                info["mirrored"] = 0
                folder = os.path.join(self.readable)
                if os.path.isdir(folder):
                    for d in os.listdir(folder):
                        if d.endswith("_%s" % room_id):
                            for fn in os.listdir(os.path.join(folder, d)):
                                if fn.endswith(".jsonl"):
                                    os.remove(os.path.join(folder, d, fn))
            con.execute("UPDATE rooms SET rkey=?, fmt=?, info=? WHERE id=?",
                        (self._rkey(room_id, target), target,
                         self._pack(info, target, self._aad("room", rid)), rid))
            keymap = {}
            for rowid, mkey, fmt, body in con.execute(
                    "SELECT rowid, mkey, fmt, body FROM messages WHERE room=?", (rid,)).fetchall():
                try:
                    m = self._unpack(body, fmt, self._aad("msg", rid, mkey))
                except Exception:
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

    def _convert_files(self, target):
        with self._db() as con:
            rows = con.execute("SELECT room, mkey, n, file_fmt, path, fmt, info FROM "
                               "attachments WHERE state='saved' AND file_fmt!=?",
                               (target,)).fetchall()
        for rid, mkey, n, file_fmt, rel, ifmt, blob in rows:
            with self._db() as con:
                r = con.execute("SELECT fmt, info FROM rooms WHERE id=?", (rid,)).fetchone()
            info = self._unpack(r[1], r[0], self._aad("room", rid))
            meta = self._unpack(blob, ifmt, self._aad("att", rid, mkey, n))
            room_id = info["room_id"]
            src = self._att_path(file_fmt, rel, room_id, info["name"])
            if not os.path.exists(src):
                continue
            tmp = os.path.join(self.tmp, "%s.conv" % os.urandom(8).hex())
            try:
                if target == ENC:
                    shutil.copyfile(src, tmp)
                else:
                    with open(tmp, "wb") as fo:
                        self.vault.open_file(src, fo, self._aad("file", rid, meta.get("log_id"), n))
                if self._record_move(rid, mkey, n, room_id, meta, tmp, target):
                    os.remove(src)
            except OSError:
                continue          # another process got there first; resumes next time
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)

    def _record_move(self, rid, mkey, n, room_id, meta, src, target):
        """Place converted file `src` and point the record at it."""
        with self._db(write=True) as con:
            row = con.execute("SELECT file_fmt FROM attachments WHERE room=? AND mkey=? "
                              "AND n=?", (rid, mkey, n)).fetchone()
            if not row or row[0] == target:
                return False
            info = self._room(con, room_id)[2]
            if target == ENC:
                name = os.urandom(16).hex()
                rel = os.path.join("files", name[:2], name)
                dest = os.path.join(self.base, rel)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                self.vault.seal_file(src, dest, self._aad("file", rid, meta.get("log_id"), n))
            else:
                folder = os.path.join(self._room_dir(room_id, info["name"]), "attachments")
                os.makedirs(folder, exist_ok=True)
                dest = _unique(os.path.join(folder, self._nice_name(meta, n)))
                shutil.copyfile(src, dest)
                rel = os.path.join("attachments", os.path.basename(dest))
            con.execute("UPDATE attachments SET file_fmt=?, path=? WHERE room=? AND "
                        "mkey=? AND n=?", (target, rel, rid, mkey, n))
        return True

    # -- usage ----------------------------------------------------------------
    def usage(self):
        """Disk use: database, attachments by kind and year, per room."""
        rooms = self._rooms()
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
            names = {}
            for rid, fmt, blob in con.execute("SELECT id, fmt, info FROM rooms"):
                names[rid] = self._unpack(blob, fmt, self._aad("room", rid))["name"]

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
                "rooms": {names.get(k, str(k)): v for k, v in by_room.items()},
                "saved_rooms": len(rooms)}

    def compact(self, pages=2000):
        """Give back free database pages a little at a time."""
        con = self._connect()
        try:
            con.execute("PRAGMA incremental_vacuum(%d)" % int(pages))
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()

    # -- older versions ---------------------------------------------------------
    def import_legacy(self, src_dir=None):
        """Import files written by older versions (logs/<room>.jsonl,
        watchlist.json, state.json) from this account folder or `src_dir`.
        Idempotent; lines that cannot be read go to `quarantine`; each room
        is verified before its file is moved to legacy-<date>/ (deleted after
        LEGACY_KEEP_DAYS). Returns messages imported."""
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
            with open(os.path.join(logs, fn), encoding="utf-8") as f:
                for ln in f:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        text = self.vault.open_legacy_line(ln) if ln.startswith("E1:") else ln
                        msgs.append(json.loads(text))
                    except Exception:
                        bad.append(ln)
            for i in range(0, len(msgs), 2000):
                imported += len(self._write_batch(room_id, msgs[i:i + 2000]))
            with self._db(write=True) as con:
                for ln in bad:
                    con.execute("INSERT INTO quarantine(source, raw, at) VALUES(?,?,?)",
                                ("legacy %s" % fn, ln.encode("utf-8"), int(time.time())))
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
            if d.startswith("legacy-") and os.path.isdir(p) and os.path.getmtime(p) < cutoff:
                shutil.rmtree(p, ignore_errors=True)
