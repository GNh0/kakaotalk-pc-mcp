"""KakaoTalk local MCP server (read-only).

A local stdio MCP server that reads the KakaoTalk for Windows chat database
directly. It locates the running KakaoTalk process, pulls per-room keys from
its memory, and decrypts chat logs on demand. Callers only ever receive
plaintext — rooms, sender names, message text and attachment URLs.

Requirements: KakaoTalk must be running and logged in on this PC with a
*registered* account (see register_account). A room is readable once it has
been active this session (a message arrived or it was opened), which loads its
key into memory. Each registered account has its own watchlist and logs.
"""
from __future__ import annotations

import datetime
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP

from kakao import engine, paths
from kakao.store import KINDS, Accounts, _ext, _unique, safe_name

mcp = FastMCP("kakaotalk-local")

_ACC = Accounts(paths.data_dir())

_lock = threading.Lock()
_session = None


def _get_session(require_registered=True):
    """Return a cached KakaoSession, rebuilding if KakaoTalk restarted or the
    logged-in account changed (a different user folder became active).
    Refuses (by default) when the logged-in account is not registered."""
    global _session
    with _lock:
        pid = engine.find_kakao_pid()
        if pid is None:
            _session = None
            raise RuntimeError(
                "KakaoTalk is not running. Start and log in to KakaoTalk, then retry.")
        user_dir = engine.find_user_dir()
        if _session is None or _session.pid != pid or _session.user_dir != user_dir:
            _session = engine.KakaoSession(pid, user_dir=user_dir)
        s = _session
    registered = _ACC.is_registered(s.account)
    if require_registered and not registered:
        raise RuntimeError(
            "The logged-in KakaoTalk account is not registered, so it is not read "
            "or logged. If it is your own account, call register_account().")
    # read the profile name only for registered accounts — nothing at all is
    # read from an unregistered account
    if registered and not s._own_name:
        _ACC.note(s.account, s.own_name())
    return s


def _store(s):
    return _ACC.store(s.account)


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
    """Add the one-time setup question while it is unanswered."""
    if _ACC.settings().get("save_attachments") is None:
        out["setup_question"] = _SETUP_Q
    return out


def _save_attachments(st, rid, limit=0):
    """Save copies of the room's new attachments if the user chose to."""
    try:
        r = st.fetch_attachments(rid, engine.fetch_to_file, limit=limit)
    except Exception as e:
        return {"error": str(e)}
    return r if any(r.values()) else None


def _fmt_time(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, TypeError):
        return str(ts)


def _resolve_room(s, query):
    """Map a room query (exact id, or a substring of the room name) to a room id.

    Only considers rooms that are readable right now. If nothing matches,
    re-reads KakaoTalk's memory once (a long-lived server would otherwise
    never see rooms that became active after its first scan).
    """
    q = str(query).strip()
    for refresh in (False, True):
        if refresh:
            s._rooms = None          # also reload room titles
        rooms = s.readable_rooms(refresh=refresh)
        for r in rooms:
            if r["room_id"] == q:
                return r["room_id"]
        matches = [r for r in rooms if q and q.lower() in r["name"].lower()]
        if len(matches) == 1:
            return matches[0]["room_id"]
        if len(matches) > 1:
            names = "; ".join("%s (%s)" % (m["name"], m["room_id"]) for m in matches[:8])
            raise RuntimeError("Ambiguous room '%s'. Matches: %s" % (query, names))
    raise RuntimeError(
        "No readable room matches '%s'. Use list_rooms to see what is readable now."
        % query)


def _decorate(messages, account_key):
    out = []
    for m in messages:
        m = _ACC.label_message(m, account_key)
        m["sent_at_str"] = _fmt_time(m.get("sent_at"))
        out.append(m)
    return out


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
    out["auto_capture_running"] = _auto_capture_on()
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
    out = []
    for r in s.readable_rooms():
        out.append({
            "room_id": r["room_id"],
            "name": r["name"],
            "last_active": _fmt_time(r["mtime"]),
        })
    return out


@mcp.tool()
def read_room(room: str, limit: int = 30) -> dict:
    """Read the most recent messages from a room.

    `room` may be the room_id or part of the room name (as shown by list_rooms).
    Returns messages oldest-to-newest with sender name, time, text, and any
    attachment metadata (image/video/file with a download url).
    """
    s = _get_session()
    rid = _resolve_room(s, room)
    msgs = _decorate(s.messages(rid, limit=max(1, min(int(limit), 300))), s.account)
    return {"room_id": rid, "name": s.room_name(rid), "account": _ACC.label(s.account),
            "count": len(msgs), "messages": msgs}


@mcp.tool()
def search_room(room: str, keyword: str = "", sender: str = "",
                limit: int = 50) -> dict:
    """Search a room's recent messages by keyword and/or sender name.

    `room` is a room_id or name substring. `keyword` matches message text
    (case-insensitive). `sender` matches the sender's display name.
    """
    s = _get_session()
    rid = _resolve_room(s, room)
    # pull a generous window then filter in-process
    pool = s.messages(rid, limit=2000)
    kw = keyword.strip().lower()
    sd = sender.strip().lower()
    hits = []
    for m in pool:
        if kw and kw not in (m.get("text") or "").lower():
            continue
        if sd and sd not in (m.get("author") or "").lower():
            continue
        hits.append(m)
    hits = _decorate(hits[-max(1, min(int(limit), 300)):], s.account)
    return {"room_id": rid, "name": s.room_name(rid), "account": _ACC.label(s.account),
            "count": len(hits), "messages": hits}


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
    skipped = []
    for t in targets:
        try:
            msgs = _decorate(s.messages(t["room_id"], limit=200, since=int(since)),
                             s.account)
        except Exception as e:
            # report it: a silent skip would look like "no new messages"
            skipped.append({"room_id": t["room_id"], "name": t["name"],
                            "reason": str(e)})
            continue
        if msgs:
            result.append({"room_id": t["room_id"], "name": t["name"],
                           "messages": msgs})
    out = {"since": since, "since_str": _fmt_time(since),
           "account": _ACC.label(s.account), "rooms": result}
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
        key, rid, _name = hit
        st = _ACC.store(key)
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
    urls = [att["url"]] if att.get("url") else [u for u in att.get("urls") or [] if u]
    if not urls:
        raise RuntimeError("Attachment has no link (type=%s)." % target.get("type"))
    os.makedirs(save_dir, exist_ok=True)
    paths = []
    stamp = datetime.datetime.fromtimestamp(int(target.get("sent_at") or 0)) \
        .strftime("%Y-%m-%d_%H%M")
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
        want = (att.get("sha1s") or [None] * len(urls))[i] if att.get("kind") == "images" \
            else att.get("sha1")
        if want and str(want).lower() != sha:
            os.remove(tmp)
            raise RuntimeError("The download does not match KakaoTalk's checksum; "
                               "try again.")
        if att.get("kind") == "file" and att.get("name"):
            nice = safe_name(att["name"], 120)
        else:
            with open(tmp, "rb") as f:
                ext = _ext(att, f.read(16))
            label = {"image": "사진", "images": "사진", "video": "동영상"}.get(
                att.get("kind"), "첨부")
            nice = "%s_%s%s%s" % (stamp, label, "_%d" % (i + 1) if len(urls) > 1 else "", ext)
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
        key, rid, name = hit
        st = _ACC.store(key)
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
    if enc is not None and enc != _ACC.settings()["encrypt_logs"]:
        out["rooms_converted"] = _ACC.set_encryption(enc)
    if _ACC.settings().get("save_attachments") and change:
        # links expire: save what is still available right away
        saved = {}
        for key in _ACC.registered():
            st = _ACC.store(key)
            for rid, name in st.watchlist().items():
                r = _save_attachments(st, rid)
                if r:
                    saved["%s / %s" % (_ACC.label(key), name)] = r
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
    key, rid, name = hit
    st = _ACC.store(key)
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
    """Resolve a room query to (room_id, name) across ALL known rooms, not just
    readable ones (so you can track/designate a room before it is active)."""
    q = str(query).strip()
    # readable first (also warms keys + names)
    for r in s.readable_rooms():
        if r["room_id"] == q:
            return r["room_id"], r["name"]
    # then every room known to chatListInfo
    cand = []
    for cid in s.rooms():
        cand.append((str(cid), s.room_name(cid)))
    for rid, name in cand:
        if rid == q:
            return rid, name
    matches = [(rid, name) for rid, name in cand if q and q.lower() in name.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        shown = "; ".join("%s (%s)" % (n, i) for i, n in matches[:8])
        raise RuntimeError("Ambiguous room '%s'. Matches: %s" % (query, shown))
    raise RuntimeError("No room matches '%s'." % query)


def _tracked_hits(query, account=""):
    """Watchlisted rooms matching `query` across registered accounts (no
    KakaoTalk needed). `account` narrows by account name. Returns
    [(account_key, room_id, name)]."""
    q = str(query).strip()
    a = account.strip().lower()
    keys = _ACC.registered()
    if a:
        # exact account name first ("name" must not also pick "name(2)")
        same = [k for k in keys if _ACC.label(k).lower() == a]
        keys = same or [k for k in keys if a in _ACC.label(k).lower()]
    exact, partial = [], []
    for key in keys:
        for rid, name in _ACC.store(key).watchlist().items():
            if q == rid:
                exact.append((key, rid, name))
            elif q and q.lower() in name.lower():
                partial.append((key, rid, name))
    return exact or partial


def _one_tracked(query, account=""):
    hits = _tracked_hits(query, account)
    if len(hits) == 1:
        return hits[0]
    if not hits:
        return None
    shown = "; ".join("%s / %s (%s)" % (_ACC.label(k), n, r) for k, r, n in hits[:8])
    raise RuntimeError("'%s' matches several tracked rooms; pass account= (and/or "
                       "a room_id). Matches: %s" % (query, shown))


def _auto_capture_on():
    """Is the scheduled task that records auto rooms installed and enabled?"""
    from kakao.task import scheduled_capture_on
    return scheduled_capture_on()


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
    _store(s).track(rid, name, auto=auto)
    return _with_setup({"room_id": rid, "name": name, "account": _ACC.label(s.account),
                        "auto": bool(auto), "auto_capture_running": _auto_capture_on()})


@mcp.tool()
def untrack(room: str, account: str = "") -> dict:
    """Remove a room from a registered account's watchlist (default: the
    account it is tracked under). Its existing log is kept."""
    hit = _one_tracked(room, account)
    if not hit:
        raise RuntimeError("'%s' is not in any registered account's watchlist." % room)
    key, rid, name = hit
    existed = _ACC.store(key).untrack(rid)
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
        for rid, name in st.watchlist().items():
            out.append({
                "account": _ACC.label(key),
                "room_id": rid,
                "name": name,
                "auto": st.is_auto(rid),
                "save_attachments": st.room_info(rid).get("attachments"),
                "logged": st.log_count(rid),
                "last_captured": _fmt_time(st.last_sent_at(rid)),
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
    st = _store(s)
    s.readable_rooms()  # one memory pass to warm keys
    if rooms.strip():
        targets = []
        for q in [x for x in rooms.replace(",", " ").split() if x]:
            targets.append(_resolve_any(s, q))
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
    """'' -> None; unix seconds, 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM' -> unix."""
    v = str(value).strip()
    if not v:
        return None
    if v.isdigit():
        return int(v)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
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
    hit = _one_tracked(room, account)
    newly, note = False, ""
    if not hit:
        if account:
            raise RuntimeError("'%s' is not saved for an account named '%s'."
                               % (room, account))
        s = _get_session()                 # needs KakaoTalk + a registered account
        rid, name = _resolve_any(s, room)
        _store(s).track(rid, name, auto=False)
        newly = True
        hit = (s.account, rid, name)
    key, rid, name = hit
    st = _ACC.store(key)
    if not st.is_auto(rid) and engine.find_kakao_pid() is not None:
        try:
            s = _get_session()
            if s.account == key:           # capture only through the same account
                st.capture(rid, s.fetcher(rid))
        except Exception as e:             # e.g. not readable yet: return what is saved
            note = ("Could not capture new messages now: %s Open the room once in "
                    "KakaoTalk (or wait for a message) and read again." % e)
    saved = _save_attachments(st, rid, limit=100)
    kw, sd = keyword.strip().lower(), sender.strip().lower()
    t0, t1 = _parse_when(since), _parse_when(until)
    match = None
    if kw or sd:
        def match(m):
            if kw and kw not in (m.get("text") or "").lower():
                return False
            if sd and sd not in (m.get("author") or "").lower():
                return False
            return True
    msgs = _decorate(st.read_log(rid, limit=max(1, min(int(limit), 1000)),
                                 match=match, since=t0, until=t1), key)
    out = {"room_id": rid, "name": name, "account": _ACC.label(key),
           "last_captured": _fmt_time(st.last_sent_at(rid)),
           "count": len(msgs), "messages": msgs}
    out["auto"] = st.is_auto(rid)
    if not out["auto"]:
        out["auto_capture_running"] = _auto_capture_on()
    if newly:
        out["newly_saved"] = True
    if saved:
        out["attachments_saved_now"] = saved
    if note:
        out["note"] = note
    return _with_setup(out)


if __name__ == "__main__":
    mcp.run()
