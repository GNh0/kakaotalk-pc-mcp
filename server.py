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
from kakao.store import (FILE_TIME, KINDS, TIME_FORMAT, Accounts, _checksum, _display_key, _ext,
                         _nice_name, _unique, _urls, safe_name)
from kakao.task import scheduled_capture_on
from kakao.vault import _write_key

mcp = MCPServer("kakaotalk-local")

_ACC = Accounts(paths.data_dir())

_lock = threading.Lock()
_session = None
_setup_sent = False
_NOT_REGISTERED = ("Account not registered. Ask the user if the logged-in account is theirs. "
                   "Call register_account only after they confirm.")
_STOPPED = "KakaoTalk is not running. Ask the user to start it and log in, then retry."


def _get_session(require_registered=True):
    global _session
    with _lock:
        pid = engine.find_kakao_pid()
        if pid is None:
            _session = None
            raise RuntimeError(_STOPPED)
        s = _session = engine.current_session(pid, _session)
    registered = _ACC.check_session(s)
    if require_registered and not registered:
        raise RuntimeError(_NOT_REGISTERED)
    return s


_SETUP_Q = ("First-time settings are not chosen. Ask the user once, in one question: "
            "1) Save attachments with the logs? KakaoTalk's links expire (images in about "
            "3 days), so a saved copy is the only way to keep them. Recommend images and "
            "files up to 25 MB each and videos off (videos take the most space). Apply with "
            "settings(save_attachments='on' or 'off', plus attachment_types or "
            "max_attachment_mb for other limits). 2) A recovery file for the log key? None "
            "(default; enough unless they keep a copy of the data folder elsewhere), a key "
            "file (whoever holds it can open the logs; keep it apart from any copy of them) "
            "or a password-protected file (safest; the password passes through this chat). "
            "Make one with backup_key only if they pick it.")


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
        rooms = s.readable_rooms(refresh=refresh)   # a refresh also reloads titles
        hits = matches(query, ((r["room_id"], r["name"]) for r in rooms))
        if len(hits) == 1:
            return hits[0][0]
        if hits:
            names = _room_names(hits)
            raise RuntimeError("Ambiguous room '%s'. Choose an ID: %s" % (query, names))
    raise RuntimeError(
        "No readable match for '%s'. Check list_rooms or ask the user to open the room."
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
    """Check app, account, registration, scheduled capture and readable room count.
    setup_pending means the user hasn't answered yet; for a registered account status
    then always carries setup_question (other tools carry it once per server start)."""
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
    out["auto_capture_running"] = scheduled_capture_on()
    if out["registered"]:
        out["readable_room_count"] = len(s.readable_rooms())
        out["note"] = "For missing rooms, ask the user to open them or wait for a message."
    else:
        out["note"] = _NOT_REGISTERED
        return out
    out["settings"] = current
    out["data_folder"] = _ACC.base
    if pending:
        global _setup_sent
        with _lock:
            out["setup_question"] = _SETUP_Q
            _setup_sent = True
    return out


@mcp.tool()
def register_account(label: str = "") -> dict:
    """Enable reading and logging only after the user confirms the logged-in account is theirs.
    Optional label overrides the profile nickname when known."""
    s = _get_session(require_registered=False)
    _ACC.set_registered(s.account, True)
    _ACC.note(s.account, s.own_name())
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
    return {"account": _ACC.label(s.account)}


@mcp.tool()
def list_rooms() -> list:
    """List readable rooms by last_active, newest first, with room_id and name."""
    s = _get_session()
    return [{"room_id": r["room_id"], "name": r["name"], "last_active": _fmt_time(r["mtime"])}
            for r in s.readable_rooms()]


@mcp.tool()
def read_room(room: str, limit: int = 30) -> dict:
    """Read recent messages and media details oldest first. Use room ID or partial name; limit 1-300."""
    s = _get_session()
    rid = _resolve_room(s, room)
    msgs = s.messages(rid, limit=max(1, min(int(limit), 300)))
    return _response(rid, s.room_name(rid), s.account, msgs)


@mcp.tool()
def search_room(room: str, keyword: str = "", sender: str = "",
                limit: int = 50) -> dict:
    """Search the last 2,000 messages in room (ID or partial name) by keyword in text and/or sender
    in display name, ignoring case. Return latest hits (limit 1-300)."""
    s = _get_session()
    rid = _resolve_room(s, room)
    pool = s.messages(rid, limit=2000)
    match = _filter(keyword, sender)
    hits = [m for m in pool if match(m)] if match else pool
    return _response(rid, s.room_name(rid), s.account, hits[-max(1, min(int(limit), 300)):])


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
    """Save a message's image, video or file unencrypted under a readable name in save_dir
    (default Downloads/kakao_media). room is an ID or part of the name; log_id comes from
    read_room or read_log. Uses a saved copy when there is one (works after the link expired
    and with KakaoTalk closed). Otherwise downloads the message's live link, found among the
    logged-in account's latest 2,000 messages, while the link is valid, up to 200 MB per file.
    With account, only that account's saved copies are used, and the live link only when that
    account is the one logged in. Returns the saved paths."""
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
    try:
        s = _get_session()
    except RuntimeError as e:
        if account.strip():
            raise RuntimeError("No saved copy. %s" % e) from None
        raise
    if account.strip():
        selected = [key] if hit else _account_keys(account)
        if selected != [s.account]:
            raise RuntimeError("No saved copy; check the account and current login.")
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
    urls = _urls(att)
    if not urls:
        raise RuntimeError("No link (type=%s) or saved copy. Check log_id." % target.get("type"))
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
                raise RuntimeError("Link expired or unavailable (HTTP %s); no saved copy." % code)
            raise
        want = _checksum(att, i)
        if want and str(want).lower() != sha:
            os.remove(tmp)
            raise RuntimeError("Download checksum mismatch; retry.")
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
    raise RuntimeError("%s: use on/off%s." % (
        name, " or default" if allow_default else ""))


@mcp.tool()
def settings(encrypt_logs: str = "", save_attachments: str = "",
             attachment_types: str | list[str] = "", max_attachment_mb: int = 0,
             room: str = "", account: str = "") -> dict:
    """Show or change settings only on user request or answer. Omit to keep values.
    Flags: on/off, yes/no, true/false or 1/0. encrypt_logs converts registered accounts
    (on by default: this Windows user only; off: readable database, monthly JSONL and named
    attachments). Old-data backups stay as they are. Report files_kept, mirror_redirects,
    attachments_unconverted and other_accounts_unconverted.
    save_attachments turns attachment copies on or off and can fetch older media now. With room
    (a saved room's ID or part of its name, optional account) only save_attachments applies, to
    that room; 'default' follows the general setting.
    Globally, attachment_types accepts image, file, video as an array or comma/space list.
    Positive max_attachment_mb skips larger files."""
    out = {}
    room = room.strip()
    att = _flag(save_attachments, "save_attachments", allow_default=bool(room))
    if room:
        hit = _one_tracked(room, account)
        if not hit:
            raise RuntimeError("No saved match for '%s'. Check list_tracked."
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
    if enc is not None:
        out["rooms_converted"] = _ACC.set_encryption(enc, stores, out)
        out["attachments_unconverted"] = sum(st.unconverted for st in stores.values())
        for field in ("files_kept", "mirror_redirects"):
            paths = [p for st in stores.values() for p in getattr(st, field)]
            if paths:
                out[field] = paths
    if _ACC.settings().get("save_attachments") and change:
        # links expire: save what is still available right away
        saved = {}
        for key, label in _ACC.registered_labels():
            st = _ACC.store(key, stores)
            for rid, name in st.watchlist().items():
                r = _save_attachments(st, rid)
                if r:
                    title = _display_key(saved, f"{label} / {name}")
                    saved[title] = r
        out["attachments_saved_now"] = saved
    out["settings"] = _ACC.settings()
    return out


@mcp.tool()
def usage() -> dict:
    """Show disk use by account, room and attachment type/year. Limit future copies via settings.
    Only fully encrypted migration backups expire after 14 days."""
    accounts = {}
    for key, label in _ACC.registered_labels():
        accounts[label] = _ACC.store(key).usage()
        del accounts[label]["attachments_unconverted"]  # conversion diagnostic belongs to settings
    return {"data_folder": _ACC.base, "accounts": accounts}


@mcp.tool()
def backup_key(save_path: str, password: str = "") -> dict:
    """Write a recovery file for the log key, only when the user chose one. Ask where to keep it
    (save_path, a file or folder) away from any copy of the logs. Without password the file
    itself opens the logs; a password needs 8 or more characters and passes through this chat."""
    _ACC.key_ready()
    path = save_path.strip()
    if not path:
        raise RuntimeError("Choose a file path or existing folder.")
    if os.path.isdir(path):
        path = os.path.join(path, "kakaotalk-pc-mcp-key-recovery.ktrk")
    path = _unique(path)
    _write_key(path, _ACC.vault.export_recovery(password, _ACC.registered()))
    return {"file": path, "password": bool(password),
            "note": ("Keep both file and password for recovery." if password
                     else "This file unlocks the logs. Keep it safe and separate.")}


@mcp.tool()
def restore_key(path: str, password: str = "") -> dict:
    """Restore the log key from a recovery file made by backup_key, after the data folder was
    copied back (new Windows install or another PC). Pass password when the file has one. When
    the file lists accounts, one of them must be logged in to KakaoTalk; files without a list
    need no login. A key that opens the saved logs is never replaced; a key that cannot open
    them is replaced only by a recovery file that does."""
    with open(path, "rb") as f:
        master, accounts = _ACC.vault.read_recovery(f.read(), password)
    if accounts:
        ud = engine.find_user_dir() if engine.find_kakao_pid() is not None else None
        if not ud:
            raise RuntimeError("Log in to KakaoTalk with your account listed in the file.")
        if os.path.basename(os.path.normpath(ud)) not in accounts:
            raise RuntimeError("Nothing restored. Log in with an account listed in this file.")
    _ACC.restore_key(master)
    return {"restored": True, "accounts": [label for _, label in _ACC.registered_labels()]}


@mcp.tool()
def export_log(room: str, save_dir: str = "", account: str = "") -> dict:
    """When the user asks for a plain copy, write a saved room (ID or part of the name, optional
    account) as an unencrypted text file plus its saved attachments to save_dir (default
    Downloads/kakao_export/<room>)."""
    hit = _one_tracked(room, account)
    if not hit:
        raise RuntimeError("No saved match for '%s'. Check list_tracked before exporting." % room)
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
        raise RuntimeError("Ambiguous room '%s'. Choose an ID: %s" % (query, shown))
    raise RuntimeError("No match for '%s'. Check the room ID or name." % query)


def _account_keys(account):
    a = account.strip().lower()
    if not a:
        return _ACC.registered()
    labels = {k: label.lower() for k, label in _ACC.registered_labels()}
    return ([k for k in labels if labels[k] == a] or
            [k for k in labels if a in labels[k]])


def _one_tracked(query, account="", stores=None):
    stores = {} if stores is None else stores
    hits = matches(query, ((rid, name, k) for k in _account_keys(account)
                           for rid, name in _ACC.store(k, stores).watchlist().items()))
    if not hits:
        return None
    if len(hits) == 1:
        rid, name, key = hits[0]
        return rid, name, key, _ACC.store(key, stores)
    shown = "; ".join("%s / %s (%s)" % (_ACC.label(k), n, r) for r, n, k in hits[:8])
    raise RuntimeError("Multiple matches for '%s'. Give account and/or room ID: %s" % (query, shown))


@mcp.tool()
def track(room: str, auto: bool = True) -> dict:
    """Save a room (ID or part of the name, also one not readable now) for the logged-in account.
    auto=True records it from now on; use it only when the user wants that. auto=False keeps it
    captured on demand only. auto_capture_running is true only if confirmed enabled; when it is
    false nothing records the room in the background (read_log and sync still capture on call):
    tell the user and ask once whether to turn it on with python install.py sync-on in the
    project folder. Run it only with their yes."""
    s = _get_session()
    rid, name = _resolve_any(s, room)
    _ACC.store(s.account).track(rid, name, auto=auto)
    return _with_setup({"room_id": rid, "name": name, "account": _ACC.label(s.account),
                        "auto": bool(auto), "auto_capture_running": scheduled_capture_on()})


@mcp.tool()
def untrack(room: str, account: str = "") -> dict:
    """Delist room (ID or partial name, optional account) without deleting its log."""
    hit = _one_tracked(room, account)
    if not hit:
        raise RuntimeError("No tracked match for '%s'. Check list_tracked." % room)
    rid, name, key, st = hit
    existed = st.untrack(rid)
    return {"room_id": rid, "name": name, "account": _ACC.label(key),
            "removed": existed}


@mcp.tool()
def list_tracked() -> list:
    """List saved rooms by registered account with auto, attachment override, count and last_captured."""
    out = []
    for key, label in _ACC.registered_labels():
        st = _ACC.store(key)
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
    """Append new messages for the current registered account. Empty rooms means all tracked rooms;
    commas and whitespace split IDs or partial names. Use IDs for spaced names. Report skips."""
    s = _get_session()
    st = _ACC.store(s.account)
    s.readable_rooms()  # one memory pass to warm keys
    if rooms.strip():
        targets = [_resolve_any(s, q) for q in split_rooms(rooms)]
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
    out = {"account": _ACC.label(s.account), "synced": result}
    if st.mirror_redirects:
        out.update(files_kept=st.files_kept, mirror_redirects=st.mirror_redirects)
    return _with_setup(out)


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
    raise RuntimeError("Invalid time '%s'. Use YYYY-MM-DD [HH:MM[:SS]] or Unix seconds." % v)


@mcp.tool()
def read_log(room: str, limit: int = 50, account: str = "", keyword: str = "",
             sender: str = "", since: str = "", until: str = "") -> dict:
    """Read a room's saved log: the latest matching messages, oldest first (limit 1-1,000).
    room is an ID or part of the name. With account (its label, exact or partial) only rooms
    already saved for that account match. Without it, a room not saved yet is saved on demand
    for the logged-in registered account (newly_saved: true). New messages are captured now when
    the room's account is logged in, unless the room is auto and the scheduled task keeps it
    fresh. last_captured tells how fresh the log is. saved: true on an
    attachment means a local copy exists; up to 100 messages with pending attachments are
    fetched per call.
    keyword and sender match text and name substrings ignoring case. Use local YYYY-MM-DD
    [HH:MM[:SS]] or Unix seconds for since (inclusive) and until (exclusive)."""
    stores = {}
    hit = _one_tracked(room, account, stores)
    newly, note = False, ""
    if hit:
        rid, name, key, st = hit
    else:
        if account:
            raise RuntimeError("No saved match for '%s' under '%s'. Check list_tracked."
                               % (room, account))
        s = _get_session()                 # needs KakaoTalk + a registered account
        rid, name = _resolve_any(s, room)
        key = s.account
        st = _ACC.store(key, stores)
        st.track(rid, name, auto=False)
        newly = True
    running = scheduled_capture_on()
    if (not running or not st.is_auto(rid)) and engine.find_kakao_pid() is not None:
        try:
            s = _get_session()
            if s.account == key:           # capture only through the same account
                st.capture(rid, s.fetcher(rid))
        except Exception as e:             # e.g. not readable yet: return what is saved
            note = "Capture failed. Showing saved messages only. Resolve and retry: %s" % e
    saved = _save_attachments(st, rid, limit=100)
    match = _filter(keyword, sender)
    t0, t1 = _parse_when(since), _parse_when(until)
    msgs = st.read_log(rid, limit=max(1, min(int(limit), 1000)), match=match, since=t0, until=t1)
    out = _response(rid, name, key, msgs, last_captured=_fmt_time(st.last_sent_at(rid)))
    out["auto"] = st.is_auto(rid)
    out["auto_capture_running"] = running
    if newly:
        out["newly_saved"] = True
    if saved:
        out["attachments_saved_now"] = saved
    if note:
        out["note"] = note
    if st.mirror_redirects:
        out.update(files_kept=st.files_kept, mirror_redirects=st.mirror_redirects)
    return _with_setup(out)


if __name__ == "__main__":
    mcp.run()
