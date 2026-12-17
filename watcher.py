"""KakaoTalk real-time log updater.

Keeps the per-room logs up to date automatically: it watches the chat database
for incoming messages and appends the new (decrypted) ones to each tracked
room's log — the same logs `sync` writes and `read_log` reads. It also prints
each new message as one JSON line (NDJSON) for live viewing.

This only captures into logs; reading/summarizing is the caller's job.

New incoming messages land in chatLogs_<room>.edb-wal (the room need not be
open), which loads that room's key into KakaoTalk's memory; the watcher notices
the change, decrypts the new rows and appends them.

Usage:
    python watcher.py [--rooms id,id,...] [--all] [--interval 3] [--out FILE]

  --rooms     room ids/names to watch (default: the account's watchlist)
  --all       watch every readable room instead of the watchlist

Only registered accounts are read; each writes to its own logs. If another
account logs in, the watcher switches to that account's logs, or reads
nothing while an unregistered account is logged in.
  --interval  seconds between checks (default 3)
  --out       also append NDJSON to FILE
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kakao import engine, paths
from kakao.store import Accounts

ACC = Accounts(paths.data_dir())


def _emit(obj, out_file):
    line = json.dumps(obj, ensure_ascii=False)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    if out_file:
        out_file.write(line + "\n")
        out_file.flush()


def _mtimes(chat_dir, rooms):
    out = {}
    for pat, suf in (("chatLogs_*.edb-wal", ".edb-wal"), ("chatLogs_*.edb", ".edb")):
        for f in glob.glob(os.path.join(chat_dir, pat)):
            rid = os.path.basename(f)[len("chatLogs_"):-len(suf)]
            if rooms is not None and rid not in rooms:
                continue
            try:
                out[rid] = max(out.get(rid, 0), os.path.getmtime(f))
            except OSError:
                pass
    return out


def _setup(session, args):
    """(store, rooms) for the session's account, or (None, None) when the
    account is not registered (then nothing is read or logged)."""
    if not ACC.is_registered(session.account):
        return None, None
    ACC.note(session.account, session.own_name())
    store = ACC.store(session.account)
    explicit = set(x for x in args.rooms.replace(",", " ").split() if x)
    if args.all:
        return store, None  # every room; readable ones get captured
    if explicit:
        # resolve names/ids against readable + all rooms of this account
        session.readable_rooms()
        rooms = set()
        for q in explicit:
            if q in session.list_chatlog_files():
                rooms.add(q)
            else:
                for cid in session.rooms():
                    if q.lower() in session.room_name(cid).lower():
                        rooms.add(str(cid))
        return store, rooms
    return store, set(store.auto_rooms().keys())


def _announce(session, store, rooms, out_file, event):
    rec = {"event": event, "pid": session.pid,
           "account": ACC.label(session.account),
           "registered": store is not None}
    if store is None:
        rec["message"] = "Logged-in account is not registered; not reading it."
    else:
        rec["rooms"] = "all" if rooms is None else sorted(rooms)
        if rooms == set():
            rec["message"] = "No rooms are set to record automatically."
    _emit(rec, out_file)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rooms", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    out_file = open(args.out, "a", encoding="utf-8") if args.out else None

    pid = engine.find_kakao_pid()
    if pid is None:
        _emit({"event": "error", "message": "KakaoTalk is not running."}, out_file)
        return 1
    session = engine.KakaoSession(pid)
    store, rooms = _setup(session, args)
    mtimes = _mtimes(session.chat_dir, rooms) if store else {}
    _announce(session, store, rooms, out_file, "watching")

    while True:
        time.sleep(args.interval)
        npid = engine.find_kakao_pid()
        if npid is None:
            _emit({"event": "paused", "message": "KakaoTalk not running"}, out_file)
            while engine.find_kakao_pid() is None:
                time.sleep(args.interval)
            npid = engine.find_kakao_pid()
        user_dir = engine.find_user_dir()
        if npid != session.pid or user_dir != session.user_dir:
            prev = session.account
            session = engine.KakaoSession(npid, user_dir=user_dir)
            if session.account != prev:
                # another account logged in: switch to its own logs, or stop
                # reading entirely if it is not registered
                store, rooms = _setup(session, args)
                mtimes = _mtimes(session.chat_dir, rooms) if store else {}
                _announce(session, store, rooms, out_file, "account_changed")
                continue
        # registration may change while running (register/unregister_account)
        if (store is not None) != ACC.is_registered(session.account):
            store, rooms = _setup(session, args)
            mtimes = _mtimes(session.chat_dir, rooms) if store else {}
            _announce(session, store, rooms, out_file, "registration_changed")
            continue
        if store is None:
            continue
        if not args.all and not args.rooms.strip():
            # follow track/untrack made while running (default watchlist mode)
            wl = set(store.auto_rooms().keys())
            if wl != rooms:
                rooms = wl
                _announce(session, store, rooms, out_file, "watchlist_changed")

        cur = _mtimes(session.chat_dir, rooms)
        changed = [rid for rid, mt in cur.items() if mt > mtimes.get(rid, 0) + 0.0005]
        mtimes = cur
        for rid in changed:
            try:
                new = store.capture(rid, session.fetcher(rid))   # into the room's log
            except Exception as e:
                _emit({"event": "unreadable", "room_id": rid,
                       "reason": str(e)}, out_file)
                continue
            if not new:
                continue
            if any(m.get("attachment") for m in new):
                try:                      # links expire within days
                    store.fetch_attachments(rid, engine.fetch_to_file)
                except Exception as e:
                    _emit({"event": "attachment_error", "room_id": rid,
                           "reason": str(e)}, out_file)
            name = session.room_name(rid)
            for m in new:
                rec = ACC.label_message(m, session.account)
                rec["event"] = "message"
                rec["room_id"] = rid
                rec["room"] = name
                _emit(rec, out_file)


if __name__ == "__main__":
    raise SystemExit(main())
