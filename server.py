"""Read-only local KakaoTalk MCP server over stdio."""
from __future__ import annotations

import datetime
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

from kakao import engine, paths
from kakao.rooms import any_matches, matches, split_rooms
from kakao.store import (FILE_TIME, KINDS, TIME_FORMAT, Accounts, _checksum, _ext,
                         _nice_name, _unique, _urls, safe_name)
from kakao.task import scheduled_capture_on

mcp = MCPServer("kakaotalk-local")

_ACC = Accounts(paths.data_dir())

_lock = threading.Lock()
_session = None


def _get_session(require_registered=True):
    global _session
    with _lock:
        pid = engine.find_kakao_pid()
        if pid is None:
            _session = None
            raise RuntimeError(
                "KakaoTalk is not running. Start and log in to KakaoTalk, then retry.")
        s = _session = engine.current_session(pid, _session)
    registered = _ACC.check_session(s)
    if require_registered and not registered:
        raise RuntimeError(
            "The logged-in KakaoTalk account is not registered, so it is not read "
            "or logged. If it is your own account, call register_account().")
    return s


_SETUP_Q = ("First-time setting not chosen yet. Ask the user once whether to save "
            "attachments together with the chat logs: KakaoTalk's links expire "
            "(images within about 3 days), so a saved copy is the only way to keep "
            "them. Recommend images and files up to 25 MB each, videos off (videos "
            "take the most space). Then call settings(save_attachments='on' or "
            "'off'; attachment_types / max_attachment_mb if they want otherwise). "
            "In the same question, let them choose about a recovery file for the "
            "encryption key (saved logs are encrypted by default): none (default; "
            "fine unless they keep a copy of the data folder elsewhere, since a "
            "dead PC takes the logs with it anyway), a key file without password "
            "(simple; whoever has the file can open the logs, so keep it apart "
            "from any copy of them), or a password-protected file (safest; the "
            "password passes through this chat). Make one only if they pick it "
            "(backup_key).")


def _with_setup(out):
    if _ACC.settings().get("save_attachments") is None:
        out["setup_question"] = _SETUP_Q
    return out


def _save_attachments(st, rid, limit=0):
    try:
        r = st.fetch_attachments(rid, engine.fetch_to_file, limit=limit)
    except Exception as e:
        return {"error": str(e)}
    return r if any(r.values()) else None


def _fmt_time(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime(TIME_FORMAT)
    except (ValueError, OSError, TypeError):
        return str(ts)


def _resolve_room(s, query):
    # Retry once: a previously unreadable room may have become active.
    for refresh in (False, True):
        if refresh:
            s._rooms = None          # also reload room titles
        rooms = s.readable_rooms(refresh=refresh)
        hits = matches(query, ((r["room_id"], r["name"]) for r in rooms))
        if len(hits) == 1:
            return hits[0][0]
        if hits:
            names = _room_names(hits)
            raise RuntimeError("Ambiguous room '%s'. Matches: %s" % (query, names))
    raise RuntimeError(
        "No readable room matches '%s'. Use list_rooms to see what is readable now."
        % query)


def _room_names(hits):
    return "; ".join("%s (%s)" % (name, rid) for rid, name in hits[:8])


def _decorate(messages, label):
    return [dict(m, account=label, sent_at_str=_fmt_time(m.get("sent_at"))) for m in messages]


def _response(rid, name, key, messages, **fields):
    label = _ACC.label(key)
    return {"room_id": rid, "name": name, "account": label, **fields,
            "count": len(messages), "messages": _decorate(messages, label)}


def _filter(keyword, sender):
    kw, sd = keyword.strip().lower(), sender.strip().lower()
    if kw or sd:
        return lambda m: ((not kw or kw in (m.get("text") or "").lower()) and
                          (not sd or sd in (m.get("author") or "").lower()))


@mcp.tool()
def status() -> dict:
    """Report whether KakaoTalk is running, which account is logged in, whether
    it is registered, how many rooms are readable now, and whether scheduled
    automatic capture is on."""
    pid = engine.find_kakao_pid()
    if pid is None:
        return {"running": False,
                "message": "KakaoTalk is not running. Start and log in, then retry."}
    s = _get_session(require_registered=False)
    out = {
        "running": True,
        "pid": pid,
        "account": _ACC.label(s.account),
        "registered": _ACC.is_registered(s.account),
    }
    out["auto_capture_running"] = scheduled_capture_on()
    if out["registered"]:
        out["readable_room_count"] = len(s.readable_rooms())
        out["note"] = ("A room is readable once it has been active this session. "
                       "Rooms not listed have no key in memory yet.")
    else:
        out["note"] = ("This account is not registered, so nothing is read or "
                       "logged. Call register_account() only if it is your own.")
        return out
    out["settings"] = _ACC.settings()
    out["data_folder"] = _ACC.base
    return _with_setup(out)


@mcp.tool()
def register_account(label: str = "") -> dict:
    """Register the currently logged-in KakaoTalk account so it can be read and
    logged. Only register your own accounts. Each registered account keeps its
    own watchlist and logs. `label` optionally names it (default: its profile
    nickname)."""
    s = _get_session(require_registered=False)
    _ACC.note(s.account, s.own_name())
    _ACC.set_registered(s.account, True)
    if label.strip():
        _ACC.set_label(s.account, label.strip())
    return _with_setup({"account": _ACC.label(s.account), "registered": True})


@mcp.tool()
def unregister_account() -> dict:
    """Stop reading and logging the currently logged-in account. Its existing
    logs are kept on disk but no longer shown."""
    s = _get_session(require_registered=False)
    _ACC.set_registered(s.account, False)
    return {"account": _ACC.label(s.account), "registered": False}


@mcp.tool()
def label_account(label: str) -> dict:
    """Rename the currently logged-in (registered) account, e.g. "회사".
    By default an account shows as its profile nickname."""
    label = label.strip()
    if not label:
        raise RuntimeError("label is empty")
    s = _get_session()
    _ACC.set_label(s.account, label)
    return {"account": label}


@mcp.tool()
def list_rooms() -> list:
    """List the chat rooms that can be read right now (their keys are resident
    in KakaoTalk's memory), most recently active first.

    Returns room_id, name, and last_active time. Reading a room does NOT open
    it or mark it read.
    """
    s = _get_session()
    return [{"room_id": r["room_id"], "name": r["name"], "last_active": _fmt_time(r["mtime"])}
            for r in s.readable_rooms()]


@mcp.tool()
def read_room(room: str, limit: int = 30) -> dict:
    """Read the most recent messages from a room.

    `room` may be the room_id or part of the room name (as shown by list_rooms).
    Returns messages oldest-to-newest with sender name, time, text, and any
    attachment metadata (image/video/file with a download url).
    """
    s = _get_session()
    rid = _resolve_room(s, room)
    msgs = s.messages(rid, limit=max(1, min(int(limit), 300)))
    return _response(rid, s.room_name(rid), s.account, msgs)


@mcp.tool()
def search_room(room: str, keyword: str = "", sender: str = "",
                limit: int = 50) -> dict:
    """Search a room's recent messages by keyword and/or sender name.

    `room` is a room_id or name substring. `keyword` matches message text
    (case-insensitive). `sender` matches the sender's display name.
    """
    s = _get_session()
    rid = _resolve_room(s, room)
    pool = s.messages(rid, limit=2000)
    match = _filter(keyword, sender)
    hits = [m for m in pool if match(m)] if match else pool
    return _response(rid, s.room_name(rid), s.account, hits[-max(1, min(int(limit), 300)):])


@mcp.tool()
def new_messages(since: int, room: str = "") -> dict:
    """Return messages newer than the `since` unix timestamp.

    Without `room`, scans every readable room and returns only those with new
    messages — use this to poll for incoming chats. With `room`, limits to one.
    """
    s = _get_session()
    result = []
    if room:
        rid = _resolve_room(s, room)
        targets = [{"room_id": rid, "name": s.room_name(rid)}]
    else:
        targets = [{"room_id": r["room_id"], "name": r["name"]}
                   for r in s.readable_rooms()]
    label = _ACC.label(s.account)
    skipped = []
    for t in targets:
        try:
            msgs = _decorate(s.messages(t["room_id"], limit=200, since=int(since)),
                             label)
        except Exception as e:
            # report it: a silent skip would look like "no new messages"
            skipped.append({"room_id": t["room_id"], "name": t["name"],
                            "reason": str(e)})
            continue
        if msgs:
            result.append({"room_id": t["room_id"], "name": t["name"],
                           "messages": msgs})
    out = {"since": since, "since_str": _fmt_time(since),
           "account": label, "rooms": result}
    if skipped:
        out["skipped"] = skipped
    return out


@mcp.tool()
def download_attachment(room: str, log_id: int, save_dir: str = "",
                        account: str = "") -> dict:
    """Save a message's image/video/file into a folder under a readable name
    (files keep their original name). Uses the saved copy when there is one —
    that works after the link expired and with KakaoTalk closed. Otherwise
    downloads from KakaoTalk's link, which expires within days.
    `room` is a room_id or name, `log_id` comes from read_log/read_room.
    Default folder: Downloads/kakao_media."""
    save_dir = save_dir or os.path.join(os.path.expanduser("~"), "Downloads",
                                        "kakao_media")
    hit = _one_tracked(room, account)
    if hit:
        rid, _name, key, st = hit
        m = st.find_message(rid, log_id)
        if m:
            paths = st.export_attachment(rid, m, save_dir)
            if paths:
                return {"paths": paths, "source": "saved copy"}
    s = _get_session()
    rid = _resolve_room(s, room)
    target = None
    for m in s.messages(rid, limit=2000):
        if m.get("log_id") == int(log_id):
            target = m
            break
    if not target:
        raise RuntimeError("log_id %s not found in room %s" % (log_id, rid))
    att = target.get("attachment")
    if not att:
        raise RuntimeError("Message %s has no downloadable attachment." % log_id)
    urls = _urls(att)
    if not urls:
        raise RuntimeError("Attachment has no link (type=%s)." % target.get("type"))
    os.makedirs(save_dir, exist_ok=True)
    paths = []
    stamp = datetime.datetime.fromtimestamp(int(target.get("sent_at") or 0)) \
        .strftime(FILE_TIME)
    for i, url in enumerate(urls):
        tmp = os.path.join(save_dir, ".kakao-%s.part" % os.urandom(6).hex())
        try:
            size, sha = engine.fetch_to_file(url, tmp)
        except Exception as e:
            code = getattr(e, "code", None)
            if code in (403, 404, 410):
                raise RuntimeError("The link has expired (HTTP %s) and no copy was "
                                   "saved, so this attachment cannot be retrieved." % code)
            raise
        want = _checksum(att, i)
        if want and str(want).lower() != sha:
            os.remove(tmp)
            raise RuntimeError("The download does not match KakaoTalk's checksum; "
                               "try again.")
        meta = att
        if not (att.get("kind") == "file" and att.get("name")):
            with open(tmp, "rb") as f:
                meta = dict(att, ext=_ext(att, f.read(16)))
        nice = _nice_name(meta, i if len(urls) > 1 else None, stamp)
        dest = _unique(os.path.join(save_dir, nice))
        os.replace(tmp, dest)
        paths.append(dest)
    return {"paths": paths, "source": "link", "kind": att.get("kind")}


def _flag(value, name, allow_default=False):
    v = str(value).strip().lower()
    if not v:
        return None
    if v in ("on", "true", "yes", "1"):
        return True
    if v in ("off", "false", "no", "0"):
        return False
    if allow_default and v == "default":
        return "default"
    raise RuntimeError("%s must be 'on' or 'off'%s." % (
        name, " (or 'default')" if allow_default else ""))


@mcp.tool()
def settings(encrypt_logs: str = "", save_attachments: str = "",
             attachment_types: str | list[str] = "", max_attachment_mb: int = 0,
             room: str = "", account: str = "") -> dict:
    """Show or change how saved logs are kept (empty = leave as is). Change
    these only when the user asks or answers the one-time setup question.

    `encrypt_logs`: 'on' (default) keeps logs and saved attachments encrypted
    with a key only this Windows user can open; 'off' keeps a readable copy
    (monthly .jsonl files and attachments under their own names). Switching
    converts everything already saved.
    `save_attachments`: 'on' keeps copies of attachments when messages are
    logged (links expire within days); 'off' keeps only the messages. With
    `room` it applies to that saved room only ('default' = follow the
    general setting).
    `attachment_types`: comma list of image, file, video.
    `max_attachment_mb`: larger attachments are skipped (not deleted later).
    """
    out = {}
    att = _flag(save_attachments, "save_attachments", allow_default=bool(room))
    if room.strip():
        hit = _one_tracked(room, account)
        if not hit:
            raise RuntimeError("'%s' is not a saved room; read it with read_log first."
                               % room)
        rid, name, key, st = hit
        if att is not None:
            st.set_room_attachments(rid, None if att == "default" else att)
            r = _save_attachments(st, rid)
            if r:
                out["attachments_saved_now"] = r
        out["room"] = {"name": name, "account": _ACC.label(key),
                       "save_attachments": st.room_info(rid).get("attachments")}
        out["settings"] = _ACC.settings()
        return out
    enc = _flag(encrypt_logs, "encrypt_logs")
    change = {}
    if isinstance(attachment_types, (list, tuple)):
        attachment_types = ",".join(str(k) for k in attachment_types)
    if attachment_types.strip():
        kinds = [k.strip().lower() for k in attachment_types.replace(" ", ",").split(",")
                 if k.strip()]
        bad = [k for k in kinds if k not in KINDS]
        if bad:
            raise RuntimeError("Unknown attachment type %s; use %s." % (bad, ", ".join(KINDS)))
        change["attachment_types"] = kinds
    if int(max_attachment_mb or 0) > 0:
        change["max_attachment_mb"] = int(max_attachment_mb)
    if att is not None:
        change["save_attachments"] = att
    if change:
        _ACC.set_settings(**change)
    stores = {}
    if enc is not None and enc != _ACC.settings()["encrypt_logs"]:
        out["rooms_converted"] = _ACC.set_encryption(enc, stores)
    if _ACC.settings().get("save_attachments") and change:
        # links expire: save what is still available right away
        saved = {}
        for key in _ACC.registered():
            st = _ACC.store(key, stores)
            label = _ACC.label(key)
            for rid, name in st.watchlist().items():
                r = _save_attachments(st, rid)
                if r:
                    saved["%s / %s" % (label, name)] = r
        out["attachments_saved_now"] = saved
    out["settings"] = _ACC.settings()
    return out


@mcp.tool()
def usage() -> dict:
    """How much disk the saved logs and attachments use, per account and
    room, attachments by type and year. Nothing is ever deleted
    automatically; to save space, narrow attachment_types or
    max_attachment_mb, or turn attachments off for a room (settings)."""
    out = {"data_folder": _ACC.base, "accounts": {}}
    for key in _ACC.registered():
        out["accounts"][_ACC.label(key)] = _ACC.store(key).usage()
    return out


@mcp.tool()
def backup_key(save_path: str, password: str = "") -> dict:
    """Write a recovery file for the encryption key of the saved logs — only
    when the user chose to. It matters only if they keep a copy of the data
    folder elsewhere: after a Windows reinstall or on another PC, that copy
    opens only with this file. Without `password` the file itself is the
    key (whoever holds it can open the logs); with one (8+ characters, passes
    through this chat) it is wrapped. Ask where to keep it — not next to a
    copy of the logs. Restoring needs one of the accounts registered now to
    be logged in to KakaoTalk."""
    _ACC.key_ready()
    path = save_path.strip()
    if not path:
        raise RuntimeError("save_path is empty")
    if os.path.isdir(path):
        path = os.path.join(path, "kakaotalk-pc-mcp-key-recovery.ktrk")
    path = _unique(path)
    with open(path, "wb") as f:
        f.write(_ACC.vault.export_recovery(password, _ACC.registered()))
    return {"file": path, "password": bool(password),
            "note": ("Keep this file and its password; both are needed." if password
                     else "Whoever has this file can open the saved logs; keep it safe "
                          "and apart from any copy of them.")}


@mcp.tool()
def restore_key(path: str, password: str = "") -> dict:
    """Restore the encryption key from a recovery file made by backup_key
    (after a Windows reinstall or on another PC, with the data folder copied
    back). KakaoTalk must be running and logged in with one of the accounts
    the file was made for. Refuses if a key already exists, so it never
    replaces a working key."""
    with open(path, "rb") as f:
        master, accounts = _ACC.vault.read_recovery(f.read(), password)
    if accounts:
        ud = engine.find_user_dir() if engine.find_kakao_pid() is not None else None
        if not ud:
            raise RuntimeError("Start KakaoTalk and log in with your own account first; "
                               "the recovery file restores only for the accounts it was "
                               "made for.")
        if os.path.basename(os.path.normpath(ud)) not in accounts:
            raise RuntimeError("The logged-in KakaoTalk account is not one this recovery "
                               "file was made for; nothing was restored.")
    _ACC.vault.restore(master)
    return {"restored": True, "accounts": [_ACC.label(k) for k in _ACC.registered()]}


@mcp.tool()
def export_log(room: str, save_dir: str = "", account: str = "") -> dict:
    """Write a saved room's log as a readable plain-text file, plus its saved
    attachments, into a folder (default Downloads/kakao_export/<room>). Use
    when the user wants a plain copy; the export is not encrypted."""
    hit = _one_tracked(room, account)
    if not hit:
        raise RuntimeError("'%s' is not saved for any registered account; read it "
                           "with read_log first." % room)
    rid, name, key, st = hit
    safe = safe_name(name)
    folder = save_dir or os.path.join(os.path.expanduser("~"), "Downloads",
                                      "kakao_export", safe)
    os.makedirs(folder, exist_ok=True)
    msgs = st.read_log(rid, limit=10 ** 9)
    files = 0
    lines = []
    for m in msgs:
        text = m.get("text") or ""
        att = m.get("attachment")
        if att:
            got = st.export_attachment(rid, m, os.path.join(folder, "attachments"))
            files += len(got)
            label = ", ".join(os.path.basename(p) for p in got) or (
                att.get("name") or att.get("kind") or "attachment")
            text = (text + " " if text and m.get("type") not in (2, 3, 18, 27) else "") \
                + "[%s]" % label
        lines.append("[%s] %s: %s" % (_fmt_time(m.get("sent_at")), m.get("author"), text))
    path = _unique(os.path.join(folder, "%s.txt" % safe))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return {"file": path, "messages": len(msgs), "attachments": files,
            "account": _ACC.label(key)}


def _resolve_any(s, query):
    hits = any_matches(s, query)
    if len(hits) == 1:
        return hits[0]
    if hits:
        shown = _room_names(hits)
        raise RuntimeError("Ambiguous room '%s'. Matches: %s" % (query, shown))
    raise RuntimeError("No room matches '%s'." % query)


def _one_tracked(query, account="", stores=None):
    stores = {} if stores is None else stores
    keys = _ACC.registered()
    a = account.strip().lower()
    if a:
        # "name" must not also pick "name(2)".
        labels = {k: _ACC.label(k).lower() for k in keys}
        keys = ([k for k in labels if labels[k] == a] or
                [k for k in labels if a in labels[k]])
    hits = matches(query, ((rid, name, k) for k in keys
                           for rid, name in _ACC.store(k, stores).watchlist().items()))
    if not hits:
        return None
    if len(hits) == 1:
        rid, name, key = hits[0]
        return rid, name, key, _ACC.store(key, stores)
    shown = "; ".join("%s / %s (%s)" % (_ACC.label(k), n, r) for r, n, k in hits[:8])
    raise RuntimeError("'%s' matches several tracked rooms; pass account= (and/or "
                       "a room_id). Matches: %s" % (query, shown))


@mcp.tool()
def track(room: str, auto: bool = True) -> dict:
    """Save a room for the logged-in account. Use only when the user wants the
    room recorded from now on (in any wording): auto=True marks it for
    continuous capture by the scheduled task. auto=False keeps it as an on-demand room
    (captured only when read). If `auto_capture_running` is false, ask the
    user whether to turn automatic capture on (`python install.py sync-on`
    in the project folder) — never turn it on without being asked.
    `room` is a room_id or name."""
    s = _get_session()
    rid, name = _resolve_any(s, room)
    _ACC.store(s.account).track(rid, name, auto=auto)
    return _with_setup({"room_id": rid, "name": name, "account": _ACC.label(s.account),
                        "auto": bool(auto), "auto_capture_running": scheduled_capture_on()})


@mcp.tool()
def untrack(room: str, account: str = "") -> dict:
    """Remove a room from a registered account's watchlist (default: the
    account it is tracked under). Its existing log is kept."""
    hit = _one_tracked(room, account)
    if not hit:
        raise RuntimeError("'%s' is not in any registered account's watchlist." % room)
    rid, name, key, st = hit
    existed = st.untrack(rid)
    return {"room_id": rid, "name": name, "account": _ACC.label(key),
            "removed": existed}


@mcp.tool()
def list_tracked() -> list:
    """List saved rooms of every registered account: whether each is recorded
    automatically (`auto`) or only on demand, how many messages are logged and
    the last captured time. Works even if KakaoTalk is not running."""
    out = []
    for key in _ACC.registered():
        st = _ACC.store(key)
        label = _ACC.label(key)
        for rid, info in st._rooms(counts=True).items():
            if info.get("tracked"):
                out.append({
                    "account": label,
                    "room_id": rid,
                    "name": info["name"],
                    "auto": bool(info.get("auto")),
                    "save_attachments": info.get("attachments"),
                    "logged": info["logged"],
                    "last_captured": _fmt_time(int(info.get("last", 0))),
                })
    return out


@mcp.tool()
def sync(rooms: str = "") -> dict:
    """Capture new messages into the logged-in account's own logs.

    Decrypts only messages newer than the last capture and appends them.
    `rooms` is a comma-separated list of room_ids/names; empty = that
    account's whole watchlist. Rooms not readable right now (no key in memory)
    are skipped and reported. Unregistered accounts are never captured.
    """
    s = _get_session()
    st = _ACC.store(s.account)
    s.readable_rooms()  # one memory pass to warm keys
    if rooms.strip():
        targets = [_resolve_any(s, q) for q in split_rooms(rooms)]
    else:
        targets = list(st.watchlist().items())
    if not targets:
        return {"account": _ACC.label(s.account), "synced": [],
                "note": "watchlist empty; track a room or pass rooms="}
    result = []
    for rid, name in targets:
        try:
            n = len(st.capture(rid, s.fetcher(rid)))
            r = {"room_id": rid, "name": name, "new": n,
                 "total_logged": st.log_count(rid)}
            saved = _save_attachments(st, rid)
            if saved:
                r["attachments"] = saved
            result.append(r)
        except Exception as e:
            result.append({"room_id": rid, "name": name, "skipped": str(e)})
    return _with_setup({"account": _ACC.label(s.account), "synced": result})


def _parse_when(value):
    v = str(value).strip()
    if not v:
        return None
    if v.isdigit():
        return int(v)
    for fmt in (TIME_FORMAT, "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.datetime.strptime(v, fmt).timestamp())
        except ValueError:
            pass
    raise RuntimeError("Unrecognised time '%s'; use YYYY-MM-DD [HH:MM] or unix seconds." % v)


@mcp.tool()
def read_log(room: str, limit: int = 50, account: str = "", keyword: str = "",
             sender: str = "", since: str = "", until: str = "") -> dict:
    """Read a room's saved log, newest messages last.

    Reads the saved log of a registered account, so it works even when the
    room is not currently readable or KakaoTalk is closed — prefer it for
    tracked rooms. Optional filters: `keyword` (message text), `sender`
    (name), `since` / `until` ("YYYY-MM-DD", "YYYY-MM-DD HH:MM" or unix
    seconds; `until` is exclusive). If the room is tracked under several
    accounts, pass `account` (its name). `last_captured` tells how fresh the
    log is.

    Rooms are captured on demand: a room not saved yet is saved for the
    logged-in account (on demand only, not recorded automatically;
    `newly_saved: true`), and a room that is not auto-recorded gets its new
    messages captured now when KakaoTalk is running. Rooms the user asked to
    record continuously (`auto`) are kept fresh by the scheduled task.
    Attachments show `saved: true` when a copy is kept (get it with
    download_attachment).
    """
    stores = {}
    hit = _one_tracked(room, account, stores)
    newly, note = False, ""
    if hit:
        rid, name, key, st = hit
    else:
        if account:
            raise RuntimeError("'%s' is not saved for an account named '%s'."
                               % (room, account))
        s = _get_session()                 # needs KakaoTalk + a registered account
        rid, name = _resolve_any(s, room)
        key = s.account
        st = _ACC.store(key, stores)
        st.track(rid, name, auto=False)
        newly = True
    if not st.is_auto(rid) and engine.find_kakao_pid() is not None:
        try:
            s = _get_session()
            if s.account == key:           # capture only through the same account
                st.capture(rid, s.fetcher(rid))
        except Exception as e:             # e.g. not readable yet: return what is saved
            note = ("Could not capture new messages now: %s Open the room once in "
                    "KakaoTalk (or wait for a message) and read again." % e)
    saved = _save_attachments(st, rid, limit=100)
    match = _filter(keyword, sender)
    t0, t1 = _parse_when(since), _parse_when(until)
    msgs = st.read_log(rid, limit=max(1, min(int(limit), 1000)), match=match, since=t0, until=t1)
    out = _response(rid, name, key, msgs, last_captured=_fmt_time(st.last_sent_at(rid)))
    out["auto"] = st.is_auto(rid)
    if not out["auto"]:
        out["auto_capture_running"] = scheduled_capture_on()
    if newly:
        out["newly_saved"] = True
    if saved:
        out["attachments_saved_now"] = saved
    if note:
        out["note"] = note
    return _with_setup(out)


if __name__ == "__main__":
    mcp.run()
