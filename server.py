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
_setup_sent = False
_NOT_REGISTERED = ("Account not registered. Ask the user if the logged-in account is theirs. "
                   "Call register_account only after they confirm.")
_STOPPED = "KakaoTalk is not running. Ask the user to start it and log in, then retry."


def _get_session(require_registered=True):
    """Return a cached KakaoSession, rebuilding if KakaoTalk restarted or the
    logged-in account changed (a different user folder became active).
    Refuses (by default) when the logged-in account is not registered."""
    global _session
    with _lock:
        pid = engine.find_kakao_pid()
        if pid is None:
            _session = None
            raise RuntimeError(_STOPPED)
        user_dir = engine.find_user_dir()
        if _session is None or _session.pid != pid or _session.user_dir != user_dir:
            _session = engine.KakaoSession(pid, user_dir=user_dir)
        s = _session
    registered = _ACC.is_registered(s.account)
    if require_registered and not registered:
        raise RuntimeError(_NOT_REGISTERED)
    # read the profile name only for registered accounts — nothing at all is
    # read from an unregistered account
    if registered and not s._own_name:
        _ACC.note(s.account, s.own_name())
    return s


def _store(s):
    return _ACC.store(s.account)


_SETUP_Q = ("Ask once: Save attachments with logs? Links expire (photos ~3 days). "
            "Recommend images and files up to 25 MB each, videos off to save space. "
            "Apply the answer via settings(save_attachments='on' or 'off'). "
            "Recovery for encrypted logs copied to another PC or Windows install? "
            "None (default; copies won't open), key file (any holder can read logs; "
            "store separately), or password-protected (safest; password passes through chat).")


def _with_setup(out):
    global _setup_sent
    with _lock:
        if _setup_sent:
            return out
        current = out.get("settings") or _ACC.settings()
        if current.get("save_attachments") is None:
            out["setup_question"] = _SETUP_Q
            _setup_sent = True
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
            raise RuntimeError("Ambiguous room '%s'. Choose an ID: %s" % (query, names))
    raise RuntimeError(
        "No readable match for '%s'. Check list_rooms or ask the user to open the room."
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
    """Check app, account, registration, scheduled capture and readable room count.
    setup_pending means the user hasn't answered yet."""
    current = _ACC.settings()
    pending = {"setup_pending": True} if current.get("save_attachments") is None else {}
    pid = engine.find_kakao_pid()
    if pid is None:
        return {"running": False, "message": _STOPPED, **pending}
    s = _get_session(require_registered=False)
    out = {
        "running": True,
        "pid": pid,
        "account": _ACC.label(s.account),
        "registered": _ACC.is_registered(s.account),
        **pending,
    }
    out["auto_capture_running"] = _auto_capture_on()
    if out["registered"]:
        out["readable_room_count"] = len(s.readable_rooms())
        out["note"] = "For missing rooms, ask the user to open them or wait for a message."
    else:
        out["note"] = _NOT_REGISTERED
        return out
    out["settings"] = current
    out["data_folder"] = _ACC.base
    return _with_setup(out)


@mcp.tool()
def register_account(label: str = "") -> dict:
    """Enable reading and logging only after the user confirms the logged-in account is theirs.
    Optional label overrides the profile nickname when known."""
    s = _get_session(require_registered=False)
    _ACC.note(s.account, s.own_name())
    _ACC.set_registered(s.account, True)
    if label.strip():
        _ACC.set_label(s.account, label.strip())
    return _with_setup({"account": _ACC.label(s.account), "registered": True})


@mcp.tool()
def unregister_account() -> dict:
    """Stop reading and logging the current account. Hide but keep its logs."""
    s = _get_session(require_registered=False)
    _ACC.set_registered(s.account, False)
    return {"account": _ACC.label(s.account), "registered": False}


@mcp.tool()
def label_account(label: str) -> dict:
    """Rename the current registered account with a nonblank label."""
    label = label.strip()
    if not label:
        raise RuntimeError("Provide a nonblank label.")
    s = _get_session()
    _ACC.set_label(s.account, label)
    return {"account": label}


@mcp.tool()
def list_rooms() -> list:
    """List readable rooms by last_active, newest first, with room_id and name."""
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
    """Read recent messages and media details oldest first. Use room ID or partial name; limit 1-300."""
    s = _get_session()
    rid = _resolve_room(s, room)
    msgs = _decorate(s.messages(rid, limit=max(1, min(int(limit), 300))), s.account)
    return {"room_id": rid, "name": s.room_name(rid), "account": _ACC.label(s.account),
            "count": len(msgs), "messages": msgs}


@mcp.tool()
def search_room(room: str, keyword: str = "", sender: str = "",
                limit: int = 50) -> dict:
    """Search the last 2,000 messages in room (ID or partial name) by keyword in text and/or sender
    in display name, ignoring case. Return latest hits (limit 1-300)."""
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
    """Poll after since (Unix seconds) in room (ID or partial name) or all readable rooms.
    Return up to 200 newest per room with activity. Report skipped rooms as failed, not empty."""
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
    """Save unencrypted media to save_dir (Downloads/kakao_media) by room ID or partial name
    and log_id from read_room/read_log. Return paths. Prefer offline copies (account filters only
    these), else check the current login's last 2,000 messages for a live link (200 MB/file)."""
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
        raise RuntimeError("No log_id %s in room %s's latest 2,000. Check the ID." % (log_id, rid))
    att = target.get("attachment")
    if not att:
        raise RuntimeError("No attachment on message %s. Check log_id." % log_id)
    urls = [att["url"]] if att.get("url") else [u for u in att.get("urls") or [] if u]
    if not urls:
        raise RuntimeError("No link (type=%s) or saved copy. Check log_id." % target.get("type"))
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
                raise RuntimeError("Link expired or unavailable (HTTP %s); no saved copy." % code)
            raise
        want = (att.get("sha1s") or [None] * len(urls))[i] if att.get("kind") == "images" \
            else att.get("sha1")
        if want and str(want).lower() != sha:
            os.remove(tmp)
            raise RuntimeError("Download checksum mismatch; retry.")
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
    raise RuntimeError("%s: use on/off%s." % (
        name, " or default" if allow_default else ""))


@mcp.tool()
def settings(encrypt_logs: str = "", save_attachments: str = "",
             attachment_types: str | list[str] = "", max_attachment_mb: int = 0,
             room: str = "", account: str = "") -> dict:
    """Show or change settings only on user request or answer. Omit to keep values.
    Flags accept on/off, yes/no, true/false or 1/0. encrypt_logs converts all logs and files
    (on: Windows user, default; off: readable DB, monthly JSONL and files).
    save_attachments controls copies and can fetch older media now. With saved room
    (ID or partial name, optional account), only this flag applies; 'default' inherits.
    Globally, attachment_types accepts image, file, video as an array or comma/space list.
    Positive max_attachment_mb skips larger files."""
    out = {}
    att = _flag(save_attachments, "save_attachments", allow_default=bool(room))
    if room.strip():
        hit = _one_tracked(room, account)
        if not hit:
            raise RuntimeError("No saved match for '%s'. Check list_tracked."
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
    """Show disk use by account, room and attachment type/year. Limit future copies via settings.
    Active logs stay; migration backups expire after 14 days."""
    out = {"data_folder": _ACC.base, "accounts": {}}
    for key in _ACC.registered():
        out["accounts"][_ACC.label(key)] = _ACC.store(key).usage()
    return out


@mcp.tool()
def backup_key(save_path: str, password: str = "") -> dict:
    """Write a recovery file only if the user chose one. Ask for save_path (file or folder)
    apart from logs. Without a password the file is the key. Use 8+ characters if set (in chat)."""
    _ACC.key_ready()
    path = save_path.strip()
    if not path:
        raise RuntimeError("Choose a file path or existing folder.")
    if os.path.isdir(path):
        path = os.path.join(path, "kakaotalk-pc-mcp-key-recovery.ktrk")
    path = _unique(path)
    with open(path, "wb") as f:
        f.write(_ACC.vault.export_recovery(password, _ACC.registered()))
    return {"file": path, "password": bool(password),
            "note": ("Keep both file and password for recovery." if password
                     else "This file unlocks the logs. Keep it safe and separate.")}


@mcp.tool()
def restore_key(path: str, password: str = "") -> dict:
    """Restore a missing log key from path after copying data back. Supply password if protected.
    Log in as a listed account for KTRK2 with accounts; no login for empty lists or KTRK1."""
    with open(path, "rb") as f:
        master, accounts = _ACC.vault.read_recovery(f.read(), password)
    if accounts:
        ud = engine.find_user_dir() if engine.find_kakao_pid() is not None else None
        if not ud:
            raise RuntimeError("Log in to KakaoTalk with your account listed in the file.")
        if os.path.basename(os.path.normpath(ud)) not in accounts:
            raise RuntimeError("Nothing restored. Log in with an account listed in this file.")
    _ACC.vault.restore(master)
    return {"restored": True, "accounts": [_ACC.label(k) for k in _ACC.registered()]}


@mcp.tool()
def export_log(room: str, save_dir: str = "", account: str = "") -> dict:
    """On request export saved room (ID or partial name, optional account) as unencrypted TXT
    and saved files to save_dir (Downloads/kakao_export/<room>)."""
    hit = _one_tracked(room, account)
    if not hit:
        raise RuntimeError("No saved match for '%s'. Check list_tracked before exporting." % room)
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
        raise RuntimeError("Ambiguous room '%s'. Choose an ID: %s" % (query, shown))
    raise RuntimeError("No match for '%s'. Check the room ID or name." % query)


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
    raise RuntimeError("Multiple matches for '%s'. Give account and/or room ID: %s" % (query, shown))


def _auto_capture_on():
    """Is the scheduled task that records auto rooms installed and enabled?"""
    from kakao.task import scheduled_capture_on
    return scheduled_capture_on()


@mcp.tool()
def track(room: str, auto: bool = True) -> dict:
    """Mark room (ID or partial name) for the current account, even if inactive.
    Use auto=True only when the user wants ongoing recording; False keeps the log on demand.
    If auto_capture_running is false and recording requested, ask first. Run python install.py sync-on
    in the project folder only with explicit consent."""
    s = _get_session()
    rid, name = _resolve_any(s, room)
    _store(s).track(rid, name, auto=auto)
    return _with_setup({"room_id": rid, "name": name, "account": _ACC.label(s.account),
                        "auto": bool(auto), "auto_capture_running": _auto_capture_on()})


@mcp.tool()
def untrack(room: str, account: str = "") -> dict:
    """Delist room (ID or partial name, optional account) without deleting its log."""
    hit = _one_tracked(room, account)
    if not hit:
        raise RuntimeError("No tracked match for '%s'. Check list_tracked." % room)
    key, rid, name = hit
    existed = _ACC.store(key).untrack(rid)
    return {"room_id": rid, "name": name, "account": _ACC.label(key),
            "removed": existed}


@mcp.tool()
def list_tracked() -> list:
    """List saved rooms by registered account with auto, attachment override, count and last_captured."""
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
    """Append new messages for the current registered account. Empty rooms means all tracked rooms;
    commas and whitespace split IDs or partial names. Use IDs for spaced names. Report skips."""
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
                "note": "No tracked rooms. Specify rooms to sync."}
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
    raise RuntimeError("Invalid time '%s'. Use YYYY-MM-DD [HH:MM[:SS]] or Unix seconds." % v)


@mcp.tool()
def read_log(room: str, limit: int = 50, account: str = "", keyword: str = "",
             sender: str = "", since: str = "", until: str = "") -> dict:
    """Read latest saved matches oldest first (limit 1-1,000). Use room ID or partial name.
    account (exact or partial label) requires a tracked match; omit to save a new room
    on demand under the current registered login (newly_saved). Only non-auto rooms try
    to refresh now with matching login. Report last_captured for freshness. Attachments:
    saved=true means a local copy; up to 100 pending messages checked per call.
    keyword and sender match text and name substrings ignoring case. Use local YYYY-MM-DD
    [HH:MM[:SS]] or Unix seconds for since (inclusive) and until (exclusive)."""
    hit = _one_tracked(room, account)
    newly, note = False, ""
    if not hit:
        if account:
            raise RuntimeError("No saved match for '%s' under '%s'. Check list_tracked."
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
            note = "Capture failed. Showing saved messages only. Resolve and retry: %s" % e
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
