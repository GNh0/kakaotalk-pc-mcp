"""Watch registered accounts for room changes and emit new messages as NDJSON."""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kakao import engine, paths
from kakao.rooms import split_rooms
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
    if not ACC.check_session(session, refresh=True):
        return None, None
    store = ACC.store(session.account)
    explicit = set(split_rooms(args.rooms))
    if args.all:
        return store, None
    if explicit:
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
    return store, set(store.auto_rooms())


def _announce(session, store, rooms, out_file, event):
    pending = store.watch_pending(rooms) if store else {}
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
    _deliver(session, store, pending, out_file)


def _deliver(session, store, pending, out_file):
    if pending and not ACC.is_registered(session.account):
        return                        # unregistered meanwhile: emit nothing more
    for rid, rows in pending.items():
        if any(m and m.get("attachment") for _, m in rows):
            try:                      # links expire within days
                store.fetch_attachments(rid, engine.fetch_to_file)
            except Exception as e:
                _emit({"event": "attachment_error", "room_id": rid,
                       "reason": str(e)}, out_file)
        name = session.room_name(rid)
        label = ACC.label(session.account)
        last, damaged = None, 0
        try:
            for pos, m in rows:
                if m is None:
                    damaged += 1      # unreadable row: skip it, keep going
                else:
                    _emit(dict(m, account=label, event="message", room_id=rid, room=name),
                          out_file)
                last = pos
        finally:
            if last is not None:
                store.mark_delivered(rid, last)
            if damaged:
                _emit({"event": "damaged", "room_id": rid, "skipped": damaged}, out_file)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rooms", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--out", default="", help="Append messages, account and room names "
                    "as plaintext NDJSON even with encrypt_logs on.")
    args = ap.parse_args(argv)
    out_file = open(args.out, "a", encoding="utf-8") if args.out else None

    pid = engine.find_kakao_pid()
    if pid is None:
        _emit({"event": "error", "message": "KakaoTalk is not running."}, out_file)
        return 1

    failures = {}

    def setup(event):
        failures.clear()
        store, rooms = _setup(session, args)
        mtimes = _mtimes(session.chat_dir, rooms) if store else {}
        _announce(session, store, rooms, out_file, event)
        return store, rooms, mtimes

    session = engine.KakaoSession(pid)
    store, rooms, mtimes = setup("watching")

    while True:
        time.sleep(args.interval)
        npid = engine.find_kakao_pid()
        if npid is None:
            _emit({"event": "paused", "message": "KakaoTalk not running"}, out_file)
            while engine.find_kakao_pid() is None:
                time.sleep(args.interval)
            npid = engine.find_kakao_pid()
        prev = session.account
        session = engine.current_session(npid, session)
        if session.account != prev:
            store, rooms, mtimes = setup("account_changed")
            continue
        if (store is not None) != ACC.is_registered(session.account):
            store, rooms, mtimes = setup("registration_changed")
            continue
        if store is None:
            continue
        if not args.all and not args.rooms.strip():
            # follow track/untrack made while running (default watchlist mode)
            wl = set(store.auto_rooms())
            if wl != rooms:
                rooms = wl
                _announce(session, store, rooms, out_file, "watchlist_changed")

        cur = _mtimes(session.chat_dir, rooms)
        for rid in failures.keys() - cur.keys():
            del failures[rid]
        changed = [rid for rid, mt in cur.items() if mt > mtimes.get(rid, 0) + 0.0005]
        if changed and not ACC.is_registered(session.account):
            continue                  # unregistered meanwhile: the next pass re-runs setup
        for rid in changed:
            reason, delay, due = failures.get(rid, (None, 0, 0))
            if due and time.monotonic() < due:
                cur[rid] = mtimes.get(rid, 0)
                continue
            try:
                store.capture(rid, session.fetcher(rid))
            except Exception as e:
                cur[rid] = mtimes.get(rid, 0)
                delay = min(300, delay * 2 if delay else args.interval)
                failures[rid] = str(e), delay, time.monotonic() + delay
                if str(e) != reason:
                    _emit({"event": "unreadable", "room_id": rid,
                           "reason": str(e)}, out_file)
            else:
                failures.pop(rid, None)
        _deliver(session, store, store.watch_pending(rooms), out_file)
        mtimes = cur


if __name__ == "__main__":
    raise SystemExit(main())
