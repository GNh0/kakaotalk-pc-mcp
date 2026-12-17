"""Non-LLM sync entrypoint for scheduled capture.

Runs the same work as the MCP `sync` tool: decrypt new messages for the
logged-in account's watchlist (or given rooms) and append them to that
account's own per-room logs. Does nothing if the logged-in account is not
registered.
Prints a one-line summary and exits. Exit code 0 on success, 2 if KakaoTalk
is not running (so a scheduler can treat it as a skip rather than an error).

Intended to be run periodically by Windows Task Scheduler / cron, e.g.
    python sync_cli.py
    python sync_cli.py --rooms "<room name>,<room_id>"
No LLM is involved; this is a plain process.
"""
from __future__ import annotations

import argparse
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kakao import engine
from kakao.store import Accounts

_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def _resolve_any(s, query):
    q = str(query).strip()
    for r in s.readable_rooms():
        if r["room_id"] == q:
            return r["room_id"], r["name"]
    cand = [(str(cid), s.room_name(cid)) for cid in s.rooms()]
    for rid, name in cand:
        if rid == q:
            return rid, name
    matches = [(rid, name) for rid, name in cand if q and q.lower() in name.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RuntimeError("ambiguous room '%s'" % query)
    raise RuntimeError("no room matches '%s'" % query)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Capture new KakaoTalk messages into logs.")
    ap.add_argument("--rooms", default="",
                    help="comma/space separated room_ids or names; empty = whole watchlist")
    ap.add_argument("--quiet", action="store_true", help="only print on error or new messages")
    ap.add_argument("--log", default="", help="also append output to this file (for scheduled runs)")
    args = ap.parse_args(argv)

    logfile = args.log

    def emit(line):
        print(line)
        if logfile:
            try:
                with open(logfile, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pid = engine.find_kakao_pid()
    if pid is None:
        emit("[%s] KakaoTalk not running; skipped." % stamp)
        return 2

    accounts = Accounts(_DATA)
    s = engine.KakaoSession(pid)
    if not accounts.is_registered(s.account):
        # someone else's (or a not-yet-registered) account: read nothing
        emit("[%s] logged-in account is not registered; skipped." % stamp)
        return 0
    store = accounts.store(s.account)
    s.readable_rooms()  # one memory pass warms the keys
    accounts.note(s.account, s.own_name())

    if args.rooms.strip():
        targets = []
        for q in [x for x in args.rooms.replace(",", " ").split() if x]:
            try:
                targets.append(_resolve_any(s, q))
            except Exception as e:
                emit("[%s] %s" % (stamp, e))
    else:
        # only rooms the user asked to record continuously
        targets = list(store.auto_rooms().items())

    if not targets:
        if not args.quiet:
            emit("[%s] no rooms set to record automatically; nothing to sync." % stamp)
        return 0

    total_new = 0
    parts = []
    for rid, name in targets:
        try:
            n = len(store.capture(rid, s.fetcher(rid)))
            total_new += n
            if n:
                parts.append("%s +%d" % (name, n))
        except Exception as e:
            parts.append("%s skip(%s)" % (name, e))

    if total_new or not args.quiet or any("skip(" in p for p in parts):
        detail = "; ".join(parts) if parts else "no new messages"
        emit("[%s] [%s] synced %d room(s), %d new -- %s"
             % (stamp, accounts.label(s.account), len(targets), total_new, detail))
    return 0


if __name__ == "__main__":
    sys.exit(main())
