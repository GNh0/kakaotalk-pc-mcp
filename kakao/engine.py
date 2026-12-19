"""KakaoTalk for Windows v26.x. Decrypted databases stay in memory, never on disk."""
from __future__ import annotations

import collections
import functools
import ctypes
import ctypes.wintypes as wintypes
import glob
import json
import os
import struct
import sqlite3
import threading
import time

import numpy as np
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PAGE = 4096
RESERVE = 80           # SQLCipher 4: 16-byte IV + 64-byte HMAC-SHA512
IV_LEN = 16
SCAN_ALIGN = 16        # key buffers are >=16-byte aligned (32B allocations)
ENTROPY_MIN = 26       # distinct bytes in a 32-byte window (real DEKs observed 28-32)

# SQLite header signature we expect after decrypting page 1, bytes 16..23:
#   page_size=4096 (10 00), write/read format (1|2), reserved=80 (50),
#   max/min/leaf payload fractions (40 20 20).
_HEADER_TAIL = b"\x50\x40\x20\x20"


# process / path discovery
_k32 = ctypes.windll.kernel32


def find_kakao_pid():
    """Return the PID of a running KakaoTalk.exe, or None."""
    import subprocess
    # CREATE_NO_WINDOW keeps tasklist from flashing a console window when the
    # caller itself has no console (e.g. pythonw under Task Scheduler).
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq KakaoTalk.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15,
            creationflags=no_window).stdout
    except Exception:
        return None
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if parts and parts[0].lower().startswith("kakaotalk.exe"):
            try:
                return int(parts[1])
            except (IndexError, ValueError):
                continue
    return None


def user_root():
    """%LOCALAPPDATA%\\Kakao\\KakaoTalk\\users"""
    la = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(la, "Kakao", "KakaoTalk", "users")


def find_user_dir():
    """Pick the active logged-in user directory (the one holding chat_data)."""
    root = user_root()
    best, best_mt = None, -1
    for name in os.listdir(root) if os.path.isdir(root) else []:
        d = os.path.join(root, name)
        cd = os.path.join(d, "chat_data")
        if os.path.isdir(cd):
            mt = os.path.getmtime(cd)
            if mt > best_mt:
                best, best_mt = d, mt
    return best


# process memory reader
class _MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD),
        ("PartitionId", wintypes.WORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
    ]


_k32.VirtualQueryEx.restype = ctypes.c_size_t
_k32.OpenProcess.restype = wintypes.HANDLE


def _read_private_rw(pid):
    """Yield (base, bytes) for committed private read/write regions of pid."""
    h = _k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFORMATION|VM_READ
    if not h:
        raise OSError("OpenProcess failed (err %d). Run as the KakaoTalk user."
                      % ctypes.get_last_error())
    try:
        addr = 0
        mbi = _MBI()
        while addr < 0x7FFFFFFFFFFF:
            if _k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                   ctypes.sizeof(mbi)) == 0:
                break
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize
            if (mbi.State == 0x1000 and mbi.Type == 0x20000
                    and (mbi.Protect & 0xFF) == 0x04        # PAGE_READWRITE
                    and not (mbi.Protect & 0x100)):          # not PAGE_GUARD
                buf = (ctypes.c_char * size)()
                got = ctypes.c_size_t(0)
                if _k32.ReadProcessMemory(h, ctypes.c_void_p(base), buf, size,
                                          ctypes.byref(got)) and got.value:
                    yield base, bytes(buf[:got.value])
            addr = base + size if size else addr + 0x1000
    finally:
        _k32.CloseHandle(h)


# key scanner
class KeyScanner:
    """Reads KakaoTalk memory once, then resolves per-file DEKs cheaply.

    A room's DEK is resident in memory only while KakaoTalk has that DB open,
    which happens when the room is active (a message was sent/received or it
    was opened). Keys that cannot be found are simply absent right now.
    """

    def __init__(self, pid):
        self.pid = pid
        cands = set()
        swv = np.lib.stride_tricks.sliding_window_view
        for _base, b in _read_private_rw(pid):
            if len(b) < 32:
                continue
            a = np.frombuffer(b, dtype=np.uint8)
            win = swv(a, 32)[::SCAN_ALIGN]          # (n,32) overlapping view
            s = np.sort(win, axis=1)
            distinct = (np.diff(s, axis=1) != 0).sum(axis=1) + 1
            for i in np.nonzero(distinct >= ENTROPY_MIN)[0]:
                off = int(i) * SCAN_ALIGN
                cands.add(b[off:off + 32])
        self._cands = list(cands)
        self._arr = (np.frombuffer(b"".join(self._cands), dtype=np.uint8)
                     .reshape(len(self._cands), 32)) if self._cands else np.empty((0, 32), np.uint8)

    def find_keys(self, targets):
        """targets: {room_id: edb_path}.  Returns {room_id: 32-byte key}.
        Each candidate decrypts every page-1 probe at once; a byte search for the
        fixed header bytes replaces per-candidate array work."""
        ids, ivs, cts = [], [], []
        for rid, path in targets.items():
            try:
                with open(path, "rb") as f:
                    pg = f.read(PAGE)
            except OSError:
                continue
            if len(pg) < PAGE:
                continue
            ids.append(rid)
            ivs.append(pg[PAGE - RESERVE:PAGE - RESERVE + IV_LEN])
            cts.append(pg[16:32])
        if not ids or not self._cands:
            return {}
        size = 16 * len(ids)
        ct = b"".join(cts)
        iv = int.from_bytes(b"".join(ivs), "little")
        found, remaining = {}, set(range(len(ids)))
        for c in self._cands:
            raw = Cipher(algorithms.AES(c), modes.ECB()).decryptor().update(ct)
            pt = (int.from_bytes(raw, "little") ^ iv).to_bytes(size, "little")
            pos = pt.find(_HEADER_TAIL)
            while pos != -1:
                i, off = divmod(pos, 16)
                head = pt[16 * i:16 * i + 4]
                if (off == 4 and i in remaining and head[:2] == b"\x10\x00"
                        and head[2] in (1, 2) and head[3] in (1, 2)):
                    found[ids[i]] = c
                    remaining.discard(i)
                    if not remaining:
                        return found
                pos = pt.find(_HEADER_TAIL, pos + 1)
        return found

    def find_key(self, edb_path):
        r = self.find_keys({"_": edb_path})
        return r.get("_")


# SQLCipher v2 page decryption (main + WAL), in memory
def _dec_page(key, pg, pgno):
    iv = pg[PAGE - RESERVE:PAGE - RESERVE + IV_LEN]
    start = 16 if pgno == 1 else 0
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    pt = d.update(pg[start:PAGE - RESERVE]) + d.finalize()
    head = b"SQLite format 3\x00" if pgno == 1 else b""
    return head + pt + pg[PAGE - RESERVE:PAGE]


def decrypt_image(edb_path, key):
    """Return a plaintext SQLite image (bytes) with the -wal applied."""
    with open(edb_path, "rb") as f:
        data = f.read()
    pages = {}
    for i in range(len(data) // PAGE):
        pages[i + 1] = _dec_page(key, data[i * PAGE:(i + 1) * PAGE], i + 1)
    wal = edb_path + "-wal"
    if os.path.exists(wal):
        with open(wal, "rb") as f:
            wd = f.read()
        if len(wd) >= 32:
            fp = 32
            while fp + 24 + PAGE <= len(wd):
                pgno = struct.unpack(">I", wd[fp:fp + 4])[0]
                pages[pgno] = _dec_page(key, wd[fp + 24:fp + 24 + PAGE], pgno)
                fp += 24 + PAGE
    if not pages:
        return b""
    out = bytearray()
    for i in range(1, max(pages) + 1):
        out += pages.get(i, b"\x00" * PAGE)
    return bytes(out)


import contextlib


@contextlib.contextmanager
def open_decrypted(edb_path, key):
    """Open the merged image without leaving a plaintext database on disk."""
    img = decrypt_image(edb_path, key)
    if img[18:20] == b"\x02\x02":  # deserialize cannot open WAL mode
        img = img[:18] + b"\x01\x01" + img[20:]
    with contextlib.closing(sqlite3.connect(":memory:")) as con:
        con.deserialize(img)
        del img
        con.execute("PRAGMA temp_store=MEMORY")
        con.row_factory = sqlite3.Row
        yield con


# text / name helpers
def to_text(v):
    if isinstance(v, str):
        return v
    if isinstance(v, (bytes, bytearray)):
        for enc in ("utf-8", "cp949", "euc-kr"):
            try:
                return v.decode(enc)
            except UnicodeDecodeError:
                continue
        return v.decode("utf-8", "replace")
    return "" if v is None else str(v)


def _locked(method):
    """MCP 2.x runs tools in worker threads: one scan and one cache fill at a time."""
    @functools.wraps(method)
    def run(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return run


def current_session(pid, previous):
    user_dir = find_user_dir()
    if previous and previous.pid == pid and previous.user_dir == user_dir:
        return previous
    return KakaoSession(pid, user_dir=user_dir)


class KakaoSession:
    """Keys stay valid until the process or logged-in account changes."""

    def __init__(self, pid=None, user_dir=None):
        self.pid = pid or find_kakao_pid()
        if not self.pid:
            raise RuntimeError("KakaoTalk is not running.")
        self.user_dir = user_dir or find_user_dir()
        if not self.user_dir:
            raise RuntimeError("Could not locate the KakaoTalk user directory.")
        self.chat_dir = os.path.join(self.user_dir, "chat_data")
        # opaque per-account key (the user folder name); labels live in the store
        self.account = os.path.basename(os.path.normpath(self.user_dir))
        self._keys = {}          # name -> key  (name: room id or db basename)
        self._tried = set()      # names already checked against the current snapshot
        self._scanner = None
        self._scan_at = 0.0      # when the memory snapshot was taken
        self._names = None       # userId -> display name
        self._rooms = None       # chatId -> {title, type, members, ...}
        self._own_id = None      # this account's own userId (derived)
        self._own_name = None    # this account's profile nickname
        self._lock = threading.RLock()

    @_locked
    def scanner(self, refresh=False):
        if self._scanner is None or refresh:
            self._scan_at = time.time()
            self._scanner = KeyScanner(self.pid)
            self._tried = set()
        return self._scanner

    def _unknown_room_active_since_scan(self, files):
        """New activity can make an unreadable room readable."""
        if self._scanner is None or time.time() - self._scan_at < 30:
            return False      # at most one automatic re-scan per 30 s
        for rid, path in files.items():
            if rid in self._keys:
                continue
            for p in (path, path + "-wal"):
                try:
                    if os.path.getmtime(p) > self._scan_at:
                        return True
                except OSError:
                    pass
        return False

    def _chatlog_path(self, rid):
        return os.path.join(self.chat_dir, "chatLogs_%s.edb" % rid)

    def _all_targets(self):
        targets = self.list_chatlog_files()
        for name, path in (("TalkUserDB", os.path.join(self.user_dir, "TalkUserDB.edb")),
                           ("chatListInfo", os.path.join(self.chat_dir, "chatListInfo.edb"))):
            if os.path.exists(path):
                targets[name] = path
        return targets

    @_locked
    def resolve_keys(self, names, refresh=False):
        """A snapshot never changes, so each name is checked against it once.
        A pass costs the same for one file or all of them, so every unchecked
        file goes in the same pass."""
        if any(n not in self._keys for n in names):
            scanner = self.scanner(refresh=refresh)
            if any(n not in self._keys and n not in self._tried for n in names):
                need = {n: p for n, p in {**self._all_targets(), **names}.items()
                        if n not in self._keys and n not in self._tried}
                self._keys.update(scanner.find_keys(need))
                self._tried.update(need)
        return {n: self._keys[n] for n in names if n in self._keys}

    def key_for(self, name, path, refresh=False):
        if name not in self._keys:
            self.resolve_keys({name: path}, refresh=refresh)
        return self._keys.get(name)

    @_locked
    def names(self):
        if self._names is not None:
            return self._names
        self._names = {}
        path = os.path.join(self.user_dir, "TalkUserDB.edb")
        key = self.key_for("TalkUserDB", path) if os.path.exists(path) else None
        if key:
            try:
                with open_decrypted(path, key) as con:
                    for r in con.execute(
                            "SELECT userId, nickName, friendNickName FROM talkUser"):
                        nm = (to_text(r["friendNickName"]).strip()
                              or to_text(r["nickName"]).strip())
                        if nm:
                            self._names[r["userId"]] = nm
            except Exception:
                pass
        return self._names

    @_locked
    def rooms(self):
        if self._rooms is not None:
            return self._rooms
        self._rooms = {}
        path = os.path.join(self.chat_dir, "chatListInfo.edb")
        key = self.key_for("chatListInfo", path) if os.path.exists(path) else None
        if not key:
            return self._rooms
        try:
            with open_decrypted(path, key) as con:
                members = {}
                for r in con.execute("SELECT chatId, userId FROM chatMembers"):
                    members.setdefault(r["chatId"], []).append(r["userId"])
                for r in con.execute(
                        "SELECT chatId, type, chatRoomTitle, useCustomChatRoomTitle, "
                        "directChatMemberId, lastUpdatedAt FROM chatRoomList"):
                    self._rooms[r["chatId"]] = {
                        "type": r["type"],
                        "title": to_text(r["chatRoomTitle"]).strip(),
                        "custom_title": bool(r["useCustomChatRoomTitle"]),
                        "direct_member": r["directChatMemberId"],
                        "last_updated": r["lastUpdatedAt"],
                        "members": members.get(r["chatId"], []),
                    }
        except Exception:
            pass
        return self._rooms

    @_locked
    def own_user_id(self):
        """The account is absent from friends. Infer it from 1:1 partners, then frequency."""
        if self._own_id is not None:
            return self._own_id
        self._own_id = 0
        rooms = self.rooms()
        if not rooms:
            self._own_id = None  # unknown yet; retry next call once rooms load
            return 0
        leftover = collections.Counter()
        allmem = collections.Counter()
        for info in rooms.values():
            mem = list(info.get("members", []))
            for m in mem:
                allmem[m] += 1
            dm = info.get("direct_member")
            if dm and len(mem) == 2 and dm in mem:
                for m in mem:
                    if m != dm:
                        leftover[m] += 1
        if leftover:
            self._own_id = leftover.most_common(1)[0][0]
        elif allmem:
            self._own_id = allmem.most_common(1)[0][0]
        return self._own_id

    @_locked
    def own_name(self):
        """Use Profile: our own talkUser nickname is empty."""
        if self._own_name:
            return self._own_name
        own = self.own_user_id()
        path = os.path.join(self.user_dir, "TalkUserDB.edb")
        key = self.key_for("TalkUserDB", path) if own and os.path.exists(path) else None
        if not key:
            return None
        try:
            with open_decrypted(path, key) as con:
                r = con.execute("SELECT nickname FROM Profile WHERE userId=?",
                                (own,)).fetchone()
                nm = to_text(r[0]).strip() if r else ""
        except Exception:
            nm = ""
        self._own_name = nm or None
        return self._own_name

    def room_name(self, rid):
        try:
            cid = int(rid)
        except (TypeError, ValueError):
            cid = rid
        info = self.rooms().get(cid)
        names = self.names()
        if not info:
            return str(rid)
        if info["title"]:
            return info["title"]
        if info["direct_member"]:
            return names.get(info["direct_member"], str(info["direct_member"]))
        mem = [names.get(u) for u in info["members"] if names.get(u)]
        if mem:
            label = ", ".join(mem[:4])
            return label + (" 외 %d명" % (len(mem) - 4) if len(mem) > 4 else "")
        return str(rid)

    def list_chatlog_files(self):
        out = {}
        for f in glob.glob(os.path.join(self.chat_dir, "chatLogs_*.edb")):
            rid = os.path.basename(f)[len("chatLogs_"):-len(".edb")]
            out[rid] = f
        return out

    @_locked
    def readable_rooms(self, refresh=False):
        """Refresh after activity in previously unreadable rooms."""
        files = self.list_chatlog_files()
        if not refresh and self._unknown_room_active_since_scan(files):
            refresh = True
            self._rooms = None     # new rooms may also have new titles
        targets = dict(files)
        tu = os.path.join(self.user_dir, "TalkUserDB.edb")
        cl = os.path.join(self.chat_dir, "chatListInfo.edb")
        if os.path.exists(tu):
            targets["TalkUserDB"] = tu
        if os.path.exists(cl):
            targets["chatListInfo"] = cl
        self.resolve_keys(targets, refresh=refresh)   # ONE pass for everything
        rooms = []
        for rid in files:
            if rid in self._keys:
                rooms.append({
                    "room_id": rid,
                    "name": self.room_name(rid),
                    "mtime": os.path.getmtime(files[rid]),
                })
        rooms.sort(key=lambda r: r["mtime"], reverse=True)
        return rooms

    def messages(self, rid, limit=30, since=None, oldest_first=False):
        """Always chronological; oldest_first pages forward instead of taking the tail."""
        path = self._chatlog_path(rid)
        if not os.path.exists(path):
            raise FileNotFoundError(
                "Room %s is not in the logged-in account's chat data "
                "(this account may not be a member of the room)." % rid)
        key = self.key_for(rid, path)
        if not key:                       # re-read memory once in case it just became active
            key = self.key_for(rid, path, refresh=True)
        if not key:
            raise RuntimeError(
                "Room %s is not readable right now: its key is not in memory. "
                "It becomes readable after a message arrives or the room is opened."
                % rid)
        names = self.names()
        q = ("SELECT logId, authorId, type, sendAt, message, attachement "
             "FROM chatLogs")
        args = []
        if isinstance(since, tuple):
            q += " WHERE (sendAt, logId) > (?, ?)"
            args.extend(since)
        elif since is not None:
            q += " WHERE sendAt > ?"
            args.append(int(since))
        q += " ORDER BY sendAt %s, logId %s LIMIT ?" % (
            ("ASC", "ASC") if oldest_first else ("DESC", "DESC"))
        args.append(int(limit))
        rows = []
        with open_decrypted(path, key) as con:
            for r in con.execute(q, args):
                rows.append(self._format_msg(r, names))
        if not oldest_first:
            rows.reverse()
        return rows

    def fetcher(self, rid):
        """fetch(since, limit, oldest_first) for Store.capture."""
        return lambda since, limit, oldest_first: self.messages(
            rid, limit=limit, since=since, oldest_first=oldest_first)

    def _format_msg(self, r, names):
        # No author IDs or phone numbers; log_id is needed for deduplication and downloads.
        aid = r["authorId"]
        own = self.own_user_id()
        if aid and own and aid == own:
            author = "나"
        else:
            author = names.get(aid, "(알 수 없음)")
        out = {
            "log_id": r["logId"],
            "author": author,
            "type": r["type"],
            "sent_at": r["sendAt"],
            "text": to_text(r["message"]),
        }
        att = to_text(r["attachement"])
        if att:
            info = self._attachment(r["type"], att)
            if info:
                out["attachment"] = info
        return out

    @staticmethod
    def _attachment(mtype, att):
        """Keep declared SHA-1 and size for download verification."""
        try:
            j = json.loads(att)
        except (ValueError, TypeError):
            return None

        def num(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        # photo(2), video(3), file(18), multi-photo(27)
        if mtype == 2:
            return {"kind": "image", "url": j.get("url"),
                    "thumb": j.get("thumbnailUrl"),
                    "w": j.get("w"), "h": j.get("h"), "size": num(j.get("s")),
                    "sha1": j.get("cs")}
        if mtype == 3:
            return {"kind": "video", "url": j.get("url"),
                    "w": j.get("w"), "h": j.get("h"), "size": num(j.get("s")),
                    "sha1": j.get("cs")}
        if mtype == 18:
            return {"kind": "file", "url": j.get("url"), "name": j.get("name"),
                    "size": num(j.get("size") or j.get("s")), "sha1": j.get("cs")}
        if mtype == 27:
            return {"kind": "images", "urls": j.get("imageUrls"),
                    "thumbs": j.get("thumbnailUrls"),
                    "sha1s": j.get("csl"), "sizes": [num(v) for v in j.get("sl") or []]}
        return None


def fetch_to_file(url, dest_path, max_bytes=200 << 20, timeout=30):
    """Return size and SHA-1; remove partial downloads even on size errors."""
    import hashlib
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    h, size = hashlib.sha1(), 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, \
                open(dest_path, "wb") as f:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("attachment larger than %d MB" % (max_bytes >> 20))
                h.update(chunk)
                f.write(chunk)
    except BaseException:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        raise
    return size, h.hexdigest()
