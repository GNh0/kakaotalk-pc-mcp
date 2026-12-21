"""Scheduled capture for registered accounts; exit 2 when KakaoTalk is not running."""
from __future__ import annotations

import argparse
import datetime
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kakao import engine, paths
from kakao.rooms import any_matches, split_rooms
from kakao.store import Accounts, TIME_FORMAT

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
    matches = any_matches(s, query)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RuntimeError("ambiguous room '%s'" % query)
    raise RuntimeError("no room matches '%s'" % query)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Capture new KakaoTalk messages into logs.")
    ap.add_argument("--rooms", default="",
                    help="comma/space separated room_ids or names; empty = rooms set to "
                         "record automatically")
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

    stamp = datetime.datetime.now().strftime(TIME_FORMAT)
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
        for q in split_rooms(args.rooms):
            try:
                targets.append(_resolve_any(s, q))
            except Exception as e:
                emit("[%s] %s" % (stamp, e))
    else:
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
        if not accounts.is_registered(s.account):
            parts.append("stopped: account unregistered")
            break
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
    if total_new or not args.quiet or any("skip(" in p or "failed" in p or "stopped" in p
                                          for p in parts):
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
