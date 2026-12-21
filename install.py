"""Register (or remove) the KakaoTalk local MCP server in the three hosts:

  Claude Code   ~/.claude.json                      (mcpServers)
  Codex         ~/.codex/config.toml                ([mcp_servers.<name>])
  Antigravity   ~/.gemini/config/mcp_config.json    (mcpServers)

and install the `kakaotalk` skill into each host's skills folder that exists:

  Claude Code   ~/.claude/skills/kakaotalk/SKILL.md
  Codex         ~/.agents/skills/kakaotalk/SKILL.md  (or ~/.codex/skills)
  Antigravity   ~/.gemini/config/skills/kakaotalk/SKILL.md

Usage:
    python install.py add        # add/update the server + skill in every host found
    python install.py remove     # remove them from every host
    python install.py status     # show where it is currently registered
    python install.py sync-on    # Windows scheduled task: capture tracked rooms every 3 min
    python install.py sync-off   # remove that task
    python install.py doctor     # check the whole install, print a fix per problem

Standalone: this touches only its own `kakaotalk` entries and backs up each
file it changes. Restart any open Claude / Codex / Antigravity session to pick
up the change.
"""
from __future__ import annotations

import glob
import io
import json
import os
import re
import shutil
import sys
import time

NAME = "kakaotalk"
HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from kakao import paths
from kakao.task import TASK, task_action, task_state

PY = sys.executable.replace("\\", "/")
SERVER = os.path.join(HERE, "server.py").replace("\\", "/")

CLAUDE = os.path.join(HOME, ".claude.json")
CODEX = os.path.join(os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex"),
                     "config.toml")
AGY = os.path.join(HOME, ".gemini", "config", "mcp_config.json")


def _backup(path):
    bak = "%s.bak-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
    shutil.copy2(path, bak)
    return bak


# JSON hosts (Claude, Antigravity)
def _json_add(path, remove):
    if not os.path.isfile(path):
        return "%s: not found (skipped)" % path
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    servers = data.get("mcpServers")
    if servers is None:
        servers = data["mcpServers"] = {}
    if remove:
        if NAME not in servers:
            return "%s: not present" % os.path.basename(path)
        servers.pop(NAME)
    else:
        entry = servers.get(NAME) if isinstance(servers.get(NAME), dict) else {}
        # Keep the user's env, disabled flag and other options; only the path changes.
        servers[NAME] = {**entry, "command": PY, "args": [SERVER]}
    _backup(path)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return "%s: %s" % (os.path.basename(path), "removed" if remove else "registered")


# TOML host (Codex)
def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[%s]" % ", ".join(_toml_value(x) for x in v)
    if isinstance(v, dict):
        return "{ %s }" % ", ".join("%s = %s" % (json.dumps(k), _toml_value(x))
                                    for k, x in v.items())
    raise ValueError("unsupported value %r" % (v,))


def _codex_block(extra=None):
    """Our table; extra keeps the user's other keys (env, enabled, ...)."""
    lines = ['[mcp_servers.%s]' % NAME, 'command = "%s"' % PY, 'args = ["%s"]' % SERVER]
    lines += ["%s = %s" % (k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k),
                           _toml_value(v))
              for k, v in (extra or {}).items() if k not in ("command", "args")]
    return "\n".join(lines) + "\n"


def _codex_strip(text):
    """Parse complete statements so headers inside values are never mistaken for tables."""
    import tomllib
    out, block, header = [], [], None
    for line in io.StringIO(text):
        block.append(line)
        try:
            item = tomllib.loads("".join(block))
        except tomllib.TOMLDecodeError:
            continue
        if block[0].lstrip().startswith("["):
            header = item
        if header is None:
            ours = NAME in item.get("mcp_servers", {})
        elif header == {"mcp_servers": {}}:
            ours = NAME in item
        else:
            ours = NAME in header.get("mcp_servers", {})
        # The block this program writes has no comments: a comment line is the user's.
        if not ours or (not item and "".join(block).strip().startswith("#")):
            out.extend(block)
        block.clear()
    out.extend(block)
    return "".join(out)


def _codex_present(text, verify=False):
    try:
        import tomllib
    except ImportError:
        header = "[mcp_servers.%s]" % NAME
        return (text.count(header) == 1 and SERVER in text) if verify else header in text
    try:
        servers = tomllib.loads(text).get("mcp_servers", {})
        if not verify:
            return isinstance(servers, dict) and NAME in servers
        target = servers[NAME]["args"][0]
        return target.replace("\\", "/").lower() == SERVER.lower()
    except (ValueError, TypeError, LookupError, AttributeError):
        return False


def _codex_add(remove):
    if not os.path.isfile(CODEX):
        return "config.toml: not found (skipped)"
    with open(CODEX, encoding="utf-8") as f:
        text = f.read()
    try:
        import tomllib
        before = tomllib.loads(text)
        old = before.setdefault("mcp_servers", {})
        if not isinstance(old, dict):
            return "config.toml: NOT changed (mcp_servers is not a table)"
        if remove and NAME not in old:
            return "config.toml: not present"
        new = _codex_strip(text).rstrip() + "\n"
        if not remove:
            mine = old.get(NAME)
            new += "\n" + _codex_block(mine if isinstance(mine, dict) else None)
        after = tomllib.loads(new)
    except (ImportError, ValueError) as e:
        return "config.toml: NOT changed (cannot verify TOML: %s)" % e
    updated = after.setdefault("mcp_servers", {})
    if not isinstance(updated, dict) or (NAME in updated) == remove:
        return "config.toml: NOT changed (cannot verify registration)"
    old.pop(NAME, None)
    updated.pop(NAME, None)
    if before != after:
        return "config.toml: NOT changed (unrelated settings would change)"
    if new == text:
        return "config.toml: no change"
    _backup(CODEX)
    with open(CODEX, "w", encoding="utf-8") as f:
        f.write(new)
    return "config.toml: " + ("removed" if remove else "registered")


# skill files
SKILL_SRC = os.path.join(HERE, "skill", NAME, "SKILL.md")


def _skill_dirs():
    """Skills folders of the hosts present on this PC."""
    out = [("Claude", os.path.join(HOME, ".claude", "skills"))]
    agents = os.path.join(HOME, ".agents", "skills")
    codex = os.path.join(os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex"),
                         "skills")
    out.append(("Codex", agents if os.path.isdir(agents) else codex))
    out.append(("Antigravity", os.path.join(HOME, ".gemini", "config", "skills")))
    return out


def _skill(remove):
    lines = []
    for label, root in _skill_dirs():
        host_home = os.path.dirname(root)
        if not os.path.isdir(host_home):
            lines.append("%s skill: host not found (skipped)" % label)
            continue
        dest_dir = os.path.join(root, NAME)
        dest = os.path.join(dest_dir, "SKILL.md")
        if remove:
            if os.path.isfile(dest):
                _backup(dest)
                os.remove(dest)
                try:
                    os.rmdir(dest_dir)
                except OSError:
                    pass
                lines.append("%s skill: removed" % label)
            else:
                lines.append("%s skill: not present" % label)
            continue
        os.makedirs(dest_dir, exist_ok=True)
        if os.path.isfile(dest):
            with open(dest, "rb") as a, open(SKILL_SRC, "rb") as b:
                if a.read() == b.read():
                    lines.append("%s skill: up to date" % label)
                    continue
            _backup(dest)
        shutil.copy2(SKILL_SRC, dest)
        lines.append("%s skill: installed (%s)" % (label, dest))
    return "\n".join(lines)


def _task_command():
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.isfile(pyw):
        pyw = sys.executable
    log = os.path.join(paths.data_dir(), "sync.log")
    return '"%s" "%s" --quiet --log "%s"' % (pyw, os.path.join(HERE, "sync_cli.py"), log), log


def _task_points_here():
    action = (task_action() or "").replace("\\", "/").lower()
    return os.path.join(HERE, "sync_cli.py").replace("\\", "/").lower() in action


def _sync_task(remove):
    import subprocess
    if remove:
        r = subprocess.run(["schtasks", "/delete", "/tn", TASK, "/f"],
                           capture_output=True, text=True)
        return "%s: %s" % (TASK, "removed" if r.returncode == 0 else "not present")
    tr, log = _task_command()
    r = subprocess.run(["schtasks", "/create", "/tn", TASK, "/sc", "minute",
                        "/mo", "3", "/tr", tr, "/f"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return "%s: failed (%s)" % (TASK, (r.stderr or r.stdout).strip())
    if task_state() is not True:
        return "%s: verification failed; check the task's enabled state" % TASK
    return "%s: every 3 minutes while you are logged in; log %s" % (TASK, log)


def _refresh_task():
    """Point an existing task at this folder and the current data folder.
    Only the action changes: the task is never re-made, so its enabled state,
    triggers and other settings the user chose stay as they are."""
    import subprocess
    enabled = task_state()
    if enabled is None:
        return "%s: not found or query failed; not changed" % TASK
    tr, log = _task_command()
    r = subprocess.run(["schtasks", "/change", "/tn", TASK, "/tr", tr],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        return "%s: update failed (%s); not changed" % (TASK, (r.stderr or r.stdout).strip())
    if not _task_points_here():
        return "%s: update failed (the task still runs another command)" % TASK
    if task_state() is not enabled:
        return "%s: verification failed; check the task's enabled state" % TASK
    return "%s: refreshed (%s); log %s" % (TASK, "enabled" if enabled else "kept disabled", log)


def _status():
    lines = []
    for label, path, kind in (("Claude", CLAUDE, "json"),
                              ("Antigravity", AGY, "json"),
                              ("Codex", CODEX, "toml")):
        if not os.path.isfile(path):
            lines.append("%-12s not found (%s)" % (label, path))
            continue
        with open(path, encoding="utf-8") as f:
            txt = f.read()
        if kind == "json":
            present = NAME in (json.loads(txt).get("mcpServers") or {})
        else:
            present = _codex_present(txt)
        lines.append("%-12s %s" % (label, "registered" if present else "-"))
    return "\n".join(lines)


def _settings_first_run():
    """Opening stores imports and verifies legacy logs before setting them aside."""
    data = paths.data_dir()
    from kakao.store import Accounts
    acc = Accounts(data)
    first = not acc.has_settings()
    acc.ensure_settings()
    stores = acc.all_stores()
    out = "data   : %s\nsettings: %s (%s)" % (
        data, "created" if first else "kept",
        "logs encrypted" if acc.settings()["encrypt_logs"] else "logs plain text")
    if stores:
        out += ", %d account store(s) ready" % len(stores)
    return out


def _doctor():
    """Print a fix for each installation problem."""
    bad = 0

    def line(ok, what, fix=""):
        nonlocal bad
        bad += 0 if ok else 1
        print("%s %s%s" % ("OK  " if ok else "FAIL", what, "" if ok else "  -> " + fix))

    line(sys.version_info >= (3, 11), "Python %d.%d (3.11+ needed)" % sys.version_info[:2],
         "install Python 3.11 or newer and re-run with it")
    try:
        from sqlite3 import Connection
        deserialize = callable(getattr(Connection, "deserialize", None))
    except ImportError:
        deserialize = False
    line(deserialize, "sqlite3.Connection.deserialize",
         "use Python 3.11+ built with SQLite deserialization support")
    for mod in ("cryptography", "numpy", "mcp"):
        try:
            __import__(mod)
            line(True, "package %s" % mod)
        except ImportError:
            line(False, "package %s" % mod, "python -m pip install -r requirements.txt")
    for label, path in (("Claude", CLAUDE), ("Antigravity", AGY)):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                ent = (json.load(f).get("mcpServers") or {}).get(NAME)
            target = ent["args"][0].replace("\\", "/")
        except (OSError, ValueError, TypeError, LookupError, AttributeError):
            target = ""
        line(target.lower() == SERVER.lower(), "%s MCP registered to this folder" % label,
             "python install.py add, then fully restart %s" % label)
    if os.path.isfile(CODEX):
        with open(CODEX, encoding="utf-8") as f:
            txt = f.read()
        line(_codex_present(txt, verify=True),
             "Codex MCP registered once, to this folder",
             "python install.py add, then restart Codex")
    for label, root in _skill_dirs():
        dest = os.path.join(root, NAME, "SKILL.md")
        if os.path.isdir(os.path.dirname(root)):
            same = os.path.isfile(dest) and open(dest, "rb").read() == open(SKILL_SRC, "rb").read()
            line(same, "%s skill up to date" % label, "python install.py add")
    left = paths.legacy_leftovers()
    if left:
        line(False, "old data folder: %s" % left, "exclude it before sharing; check migration")
    else:
        line(True, "no data left in the old folder")
    for backup in glob.glob(glob.escape(paths.LEGACY) + ".moved-*"):
        line(False, "old data backup: %s" % backup, "keep it private; exclude it before sharing")
    ud = None
    try:
        from kakao import engine
        pid = engine.find_kakao_pid()
        line(pid is not None, "KakaoTalk running", "start KakaoTalk and log in")
        ud = engine.find_user_dir()
        line(ud is not None, "KakaoTalk user folder found", "log in to KakaoTalk once")
    except Exception as e:
        line(False, "engine import", str(e))
    try:
        from kakao.store import Accounts
        data = paths.default_dir()
        print("INFO data folder: %s" % data)
        if not os.path.isdir(data):
            raise FileNotFoundError("data folder missing; run python install.py add")
        acc = Accounts(data)
        st = acc.settings()
        print("INFO logs: %s; attachments: %s" % (
            "encrypted" if st["encrypt_logs"] else "plain text",
            {True: "saved (%s, up to %d MB)" % (", ".join(st["attachment_types"]),
                                                st["max_attachment_mb"]),
             False: "not saved",
             None: "not chosen yet (ask the user once, then the settings tool)"}
            [st["save_attachments"]]))
        try:
            if ud:
                key = os.path.basename(os.path.normpath(ud))
                line(acc.is_registered(key), "logged-in account registered",
                     "only if it is the user's OWN account: after restart, call the "
                     "register_account tool")
            bad_rows, pending, skipped = acc.inspect_stores()
            if skipped:
                print("INFO %d unregistered account store(s) skipped" % skipped)
            if "WAL" in pending:
                # Not a problem: the next capture or tool call merges it into store.db.
                print("INFO logs not verified now: recent writes are still in store.db-wal; "
                      "run doctor again after the next capture")
                pending.remove("WAL")
            elif "store setup" not in pending:
                line(True, "registered accounts' saved logs open with this Windows user's key")
            if pending:
                line(False, "pending " + ", ".join(sorted(pending)), "python install.py add")
            if bad_rows:
                print("INFO %d unreadable old log line(s) kept aside (quarantine)" % bad_rows)
        except Exception as e:
            line(False, "saved logs open with this Windows user's key",
                 "%s -- if Windows was reinstalled or this is another PC, restore the "
                 "key with the restore_key tool and its recovery file" % e)
    except Exception as e:
        line(False, "settings", str(e))
    state = task_state()
    print("INFO scheduled capture (%s): %s" % (TASK, {
        True: "on", False: "off (optional, only if the user asks: python install.py sync-on)",
        None: "unknown (task absent or query failed)"}[state]))
    if state is not None:
        line(_task_points_here(), "scheduled capture runs this folder's sync_cli.py",
             "python install.py add")
    print("INFO a room is readable after a message arrives in it or it is opened "
          "once since KakaoTalk started; the first read takes about 10-60 s.")
    print("%d problem(s)." % bad)
    return 1 if bad else 0


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        print(_status())
        return 0
    if cmd in ("sync-on", "sync-off"):
        out = _sync_task(cmd == "sync-off")
        print(out)
        return 1 if "failed" in out else 0
    if cmd == "doctor":
        return _doctor()
    if cmd not in ("add", "remove"):
        print(__doc__)
        return 2
    remove = cmd == "remove"
    print("python :", PY)
    print("server :", SERVER)
    hosts = [_json_add(CLAUDE, remove), _codex_add(remove), _json_add(AGY, remove)]
    print("\n".join(hosts))
    print(_skill(remove))
    failed = any("NOT changed" in h for h in hosts)
    if not remove:
        print(_settings_first_run())
        task = _refresh_task()
        print(task)
        failed |= "update failed" in task or "verification failed" in task
    print("Done. Restart open Claude / Codex / Antigravity sessions to apply.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
