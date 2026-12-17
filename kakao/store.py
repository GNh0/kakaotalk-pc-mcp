"""Persistent per-account, per-room message logs + watchlists.

On demand, the server decrypts only the *new* messages of designated rooms and
appends them to a per-room log file. Once captured, those messages stay
readable forever — even after the room's key leaves KakaoTalk's memory.

Only *registered* KakaoTalk accounts are read or logged, and every account has
its own folder, so logs of different accounts never mix (even for a room both
accounts are in). An account that logs in on this PC without being registered
is not read at all.

Layout (under a base dir, default <project>/data):
    accounts.json                    {account_key: {"name": profile nickname,
                                      "label": optional user label,
                                      "registered": bool}}
    accounts/<account_key>/
        watchlist.json               {"rooms": {room_id: name}}
        state.json                   {room_id: last_sent_at}
        logs/<room_id>.jsonl         one decrypted message per line
(account_key = the account's KakaoTalk user folder name)
"""
from __future__ import annotations

import contextlib
import json
import msvcrt
import os
import threading
import time


def _load(path, default):
    """Read a JSON file. Only a missing file means `default`; a transient
    sharing error is retried, and a corrupt file raises (never silently
    replaced by an empty default that would then be saved over it)."""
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


def _save(path, obj):
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1)


@contextlib.contextmanager
def _locked(lock_path):
    """Cross-process lock (the scheduled task, several MCP servers and the
    watcher may write at once). Waits up to ~10 s, then raises."""
    with open(lock_path, "a+") as f:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


class Accounts:
    """Registry of KakaoTalk accounts seen on this PC."""

    def __init__(self, base_dir):
        self.base = base_dir
        os.makedirs(base_dir, exist_ok=True)
        self._acc = os.path.join(base_dir, "accounts.json")
        self._lock = os.path.join(base_dir, "accounts.lock")

    def _all(self):
        acc = _load(self._acc, {})
        return {k: (v if isinstance(v, dict) else {}) for k, v in acc.items()}

    def note(self, key, name):
        """Remember an account's profile nickname (kept current on each run)."""
        if not key:
            return
        with _locked(self._lock):
            raw = _load(self._acc, {})
            if not name and key not in raw:
                return
            acc = self._all()
            entry = acc.setdefault(key, {})
            changed = not isinstance(raw.get(key), dict)
            if name and entry.get("name") != name:
                entry["name"] = name
                changed = True
            if changed:
                _save(self._acc, acc)

    def is_registered(self, key):
        return bool(self._all().get(key, {}).get("registered"))

    def set_registered(self, key, on=True):
        with _locked(self._lock):
            acc = self._all()
            acc.setdefault(key, {})["registered"] = bool(on)
            _save(self._acc, acc)

    def registered(self):
        return [k for k, e in self._all().items() if e.get("registered")]

    def label(self, key):
        """Display name: the user's own label if set, else the profile
        nickname. Accounts sharing a name get "(2)", "(3)" in the order they
        were first seen."""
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
        with _locked(self._lock):
            acc = self._all()
            acc.setdefault(key, {})["label"] = label
            _save(self._acc, acc)

    def store(self, key):
        """The account's own log store. Refuses unregistered accounts."""
        if not self.is_registered(key):
            raise PermissionError(
                "KakaoTalk account '%s' is not registered; it is not read or logged."
                % self.label(key))
        return Store(os.path.join(self.base, "accounts", key))

    def label_message(self, m, key):
        """Copy of a message tagged with its account's display name."""
        out = dict(m)
        out["account"] = self.label(key)
        return out


class Store:
    """One account's watchlist, capture state and per-room logs."""

    def __init__(self, base_dir):
        self.base = base_dir
        self.logs = os.path.join(base_dir, "logs")
        os.makedirs(self.logs, exist_ok=True)
        self._wl = os.path.join(base_dir, "watchlist.json")
        self._st = os.path.join(base_dir, "state.json")
        self._lock = os.path.join(base_dir, "store.lock")

    # -- watchlist ----------------------------------------------------------
    # Saved rooms: {room_id: {"name": str, "auto": bool}}. Every saved room
    # has a log that is filled on demand (read_log/sync). Only rooms with
    # auto=True are captured by the scheduled task and the watcher. (Older
    # files stored just the name; those rooms were tracked on purpose for
    # continuous capture, so they count as auto.)
    def _rooms(self):
        raw = _load(self._wl, {"rooms": {}}).get("rooms", {})
        return {rid: (v if isinstance(v, dict) else {"name": v, "auto": True})
                for rid, v in raw.items()}

    def watchlist(self):
        """All saved rooms: {room_id: name}."""
        return {rid: e.get("name", rid) for rid, e in self._rooms().items()}

    def auto_rooms(self):
        """Rooms the user asked to record continuously: {room_id: name}."""
        return {rid: e.get("name", rid) for rid, e in self._rooms().items()
                if e.get("auto")}

    def is_auto(self, room_id):
        return bool(self._rooms().get(str(room_id), {}).get("auto"))

    def track(self, room_id, name="", auto=True):
        with _locked(self._lock):
            rooms = self._rooms()
            rooms[str(room_id)] = {"name": name or str(room_id), "auto": bool(auto)}
            _save(self._wl, {"rooms": rooms})

    def untrack(self, room_id):
        with _locked(self._lock):
            rooms = self._rooms()
            existed = rooms.pop(str(room_id), None) is not None
            _save(self._wl, {"rooms": rooms})
        return existed

    # -- per-room state -----------------------------------------------------
    def _state(self):
        return _load(self._st, {})

    def last_sent_at(self, room_id):
        return int(self._state().get(str(room_id), 0))

    def _set_last(self, room_id, ts):
        st = self._state()
        st[str(room_id)] = int(ts)
        _save(self._st, st)

    # -- logs ---------------------------------------------------------------
    def _log_path(self, room_id):
        return os.path.join(self.logs, "%s.jsonl" % room_id)

    def _recent_log_ids(self, room_id, n=400):
        path = self._log_path(room_id)
        ids = set()
        if not os.path.exists(path):
            return ids
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()[-n:]
            for ln in lines:
                try:
                    ids.add(json.loads(ln).get("log_id"))
                except ValueError:
                    pass
        except OSError:
            pass
        return ids

    def _append(self, room_id, messages):
        """Append messages (oldest-first) whose log_id is not logged yet and
        advance the capture state. Caller holds the lock. Returns the new ones."""
        seen = self._recent_log_ids(room_id, n=max(400, len(messages) + 50))
        fresh = [m for m in messages if m.get("log_id") not in seen]
        if not fresh:
            return []
        with open(self._log_path(room_id), "a", encoding="utf-8") as f:
            for m in fresh:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
        last = max(m["sent_at"] for m in fresh)
        if last > self.last_sent_at(room_id):
            self._set_last(room_id, last)
        return fresh

    def capture(self, room_id, fetch, page=1000):
        """Capture everything newer than the last capture into the log.

        `fetch(since, limit, oldest_first)` returns messages oldest-first.
        The first capture of a room starts from its latest `page` messages;
        after that every message since the last capture is taken, oldest
        first, page by page, so a long gap loses nothing. Returns the
        messages newly written.
        """
        with _locked(self._lock):
            if not self.last_sent_at(room_id):
                return self._append(room_id, fetch(None, page, False))
            written = []
            while True:
                since = max(0, self.last_sent_at(room_id) - 2)
                batch = fetch(since, page, True)
                written += self._append(room_id, batch)
                if len(batch) < page:
                    break
                if max(0, self.last_sent_at(room_id) - 2) <= since:
                    break   # a full page inside the same 2 s window: stop, no loop
            return written

    def read_log(self, room_id, limit=50, match=None):
        """Last `limit` logged messages, optionally only those where
        match(message) is true."""
        path = self._log_path(room_id)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
        out = []
        for ln in (lines if match else lines[-int(limit):]):
            try:
                m = json.loads(ln)
            except ValueError:
                continue
            if match is None or match(m):
                out.append(m)
        return out[-int(limit):]

    def log_count(self, room_id):
        path = self._log_path(room_id)
        if not os.path.exists(path):
            return 0
        with open(path, encoding="utf-8") as f:
            return sum(1 for _ in f)
