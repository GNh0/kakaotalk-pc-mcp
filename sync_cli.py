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
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kakao import engine, paths
from kakao.store import Accounts

LOG_MAX = 1 << 20          # sync.log is rotated beyond this


def _log_path(requested, data):
    """The log file to append to. A task made by an older version still
    points into <program folder>/data; follow the data to its new place."""
    if not requested:
        return ""
    legacy = os.path.normcase(os.path.abspath(paths.LEGACY))
    if os.path.normcase(os.path.abspath(requested)).startswith(legacy + os.sep):
        return os.path.join(data, os.path.basename(requested))
    return requested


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

    data = paths.data_dir()
    logfile = _log_path(args.log, data)

    def emit(line):
        print(line)
        if logfile:
            try:
                if os.path.exists(logfile) and os.path.getsize(logfile) > LOG_MAX:
                    os.replace(logfile, logfile + ".old")
                with open(logfile, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pid = engine.find_kakao_pid()
    if pid is None:
        emit("[%s] KakaoTalk not running; skipped." % stamp)
        return 2

    accounts = Accounts(data)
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

    # with encryption on, the log names no rooms or accounts
    hide = bool(accounts.settings().get("encrypt_logs"))
    total_new = files = 0
    parts = []
    for i, (rid, name) in enumerate(targets, 1):
        label = "room %d" % i if hide else name
        try:
            n = len(store.capture(rid, s.fetcher(rid)))
            total_new += n
            if n:
                parts.append("%s +%d" % (label, n))
        except Exception as e:
            parts.append("%s skip(%s)" % (label, _reason(e, hide)))
        try:                    # links expire within days: keep copies now
            got = store.fetch_attachments(rid, engine.fetch_to_file)
            files += got["saved"]
            if got["failed"]:
                parts.append("%s files failed %d" % (label, got["failed"]))
        except Exception as e:
            parts.append("%s files skip(%s)" % (label, _reason(e, hide)))

    _compact_daily(store, data)
    if total_new or not args.quiet or any("skip(" in p or "failed" in p for p in parts):
        detail = "; ".join(parts) if parts else "no new messages"
        who = "" if hide else "[%s] " % accounts.label(s.account)
        emit("[%s] %ssynced %d room(s), %d new, %d file(s) -- %s"
             % (stamp, who, len(targets), total_new, files, detail))
    return 0


def _reason(e, hide):
    """Why a room was skipped; without room ids or names when encrypting."""
    text = str(e)
    if not hide:
        return text
    if "not readable" in text:
        return "not readable now: no message since KakaoTalk started"
    return type(e).__name__


def _compact_daily(store, data):
    """Give free database space back about once a day."""
    mark = os.path.join(data, "compact.stamp")
    try:
        if os.path.exists(mark) and time.time() - os.path.getmtime(mark) < 86400:
            return
        store.compact()
        with open(mark, "w") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(main())
