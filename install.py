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

import json
import os
import re
import shutil
import sys
import time

NAME = "kakaotalk"
HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.abspath(__file__))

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


# --------------------------------------------------------------------------
# JSON hosts (Claude, Antigravity)
# --------------------------------------------------------------------------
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
        servers[NAME] = {"command": PY, "args": [SERVER]}
    _backup(path)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return "%s: %s" % (os.path.basename(path), "removed" if remove else "registered")


# --------------------------------------------------------------------------
# TOML host (Codex) — targeted block edit, no TOML library
# --------------------------------------------------------------------------
def _codex_block():
    return ('[mcp_servers.%s]\n'
            'command = "%s"\n'
            'args = ["%s"]\n' % (NAME, PY, SERVER))


_HEADER = re.compile(r'^\s*\[\[?[^\[\]]+\]\]?\s*(#.*)?$')
_OURS = re.compile(r'^\s*\[mcp_servers\.%s(\.[^\]]+)?\]\s*(#.*)?$' % re.escape(NAME))


def _codex_strip(text):
    """Remove the [mcp_servers.kakaotalk] table (and its sub-tables), line by
    line up to the next table header, so `args = [...]` values are kept out of
    the header match."""
    out, skip = [], False
    for line in text.splitlines(keepends=True):
        if _OURS.match(line):
            skip = True
            continue
        if skip and _HEADER.match(line):
            skip = False
        if not skip:
            out.append(line)
    return "".join(out)


def _codex_add(remove):
    if not os.path.isfile(CODEX):
        return "config.toml: not found (skipped)"
    with open(CODEX, encoding="utf-8") as f:
        text = f.read()
    had = ("[mcp_servers.%s]" % NAME) in text
    new = _codex_strip(text).rstrip() + "\n"
    if not remove:
        new = new + "\n" + _codex_block()
    if new == text:
        return "config.toml: no change"
    try:   # never write a config Codex could not parse
        import tomllib
        tomllib.loads(new)
    except ImportError:
        pass
    except Exception as e:
        return "config.toml: NOT changed (result would be invalid TOML: %s)" % e
    _backup(CODEX)
    with open(CODEX, "w", encoding="utf-8") as f:
        f.write(new)
    if remove:
        return "config.toml: %s" % ("removed" if had else "not present")
    return "config.toml: registered"


# --------------------------------------------------------------------------
# skill files
# --------------------------------------------------------------------------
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


# --------------------------------------------------------------------------
# scheduled capture (Windows Task Scheduler)
# --------------------------------------------------------------------------
TASK = "KakaoTalkSync"  # same name as kakao/task.py


def _sync_task(remove):
    import subprocess
    if remove:
        r = subprocess.run(["schtasks", "/delete", "/tn", TASK, "/f"],
                           capture_output=True, text=True)
        return "%s: %s" % (TASK, "removed" if r.returncode == 0 else "not present")
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.isfile(pyw):
        pyw = sys.executable
    cli = os.path.join(HERE, "sync_cli.py")
    log = os.path.join(_data_dir(), "sync.log")
    tr = '"%s" "%s" --quiet --log "%s"' % (pyw, cli, log)
    r = subprocess.run(["schtasks", "/create", "/tn", TASK, "/sc", "minute",
                        "/mo", "3", "/tr", tr, "/f"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return "%s: failed (%s)" % (TASK, (r.stderr or r.stdout).strip())
    return "%s: every 3 minutes while you are logged in; log %s" % (TASK, log)


def _refresh_task():
    """An existing task is re-made so it points at this folder and the
    current data folder; a task the user disabled stays disabled."""
    import subprocess
    r = subprocess.run(["schtasks", "/query", "/tn", TASK], capture_output=True)
    if r.returncode != 0:
        return None
    sys.path.insert(0, HERE)
    from kakao.task import scheduled_capture_on
    was_on = scheduled_capture_on()
    msg = _sync_task(False)
    if not was_on:
        subprocess.run(["schtasks", "/change", "/tn", TASK, "/disable"],
                       capture_output=True)
        msg += " (kept disabled)"
    return msg


def _data_dir():
    sys.path.insert(0, HERE)
    from kakao import paths
    return paths.data_dir()


# --------------------------------------------------------------------------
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
            present = ("[mcp_servers.%s]" % NAME) in txt
        lines.append("%-12s %s" % (label, "registered" if present else "-"))
    return "\n".join(lines)


def _settings_first_run():
    """First install, or update from an older version: write the default
    settings, and bring saved logs into the current format (older versions'
    files are imported, checked and set aside)."""
    data = _data_dir()
    from kakao.store import Accounts
    acc = Accounts(data)
    first = not acc.has_settings()
    acc.ensure_settings()
    stores = acc.all_stores()          # opening a store imports/converts it
    out = "data   : %s\nsettings: %s (%s)" % (
        data, "created" if first else "kept",
        "logs encrypted" if acc.settings()["encrypt_logs"] else "logs plain text")
    if stores:
        out += ", %d account store(s) ready" % len(stores)
    return out


def _doctor():
    """Check the install end to end and print a fix for each problem, so an
    AI assistant can diagnose without the user relaying error messages."""
    bad = 0

    def line(ok, what, fix=""):
        nonlocal bad
        bad += 0 if ok else 1
        print("%s %s%s" % ("OK  " if ok else "FAIL", what, "" if ok else "  -> " + fix))

    line(sys.version_info >= (3, 11), "Python %d.%d (3.11+ needed)" % sys.version_info[:2],
         "install Python 3.11 or newer and re-run with it")
    for mod in ("cryptography", "numpy", "mcp"):
        try:
            __import__(mod)
            line(True, "package %s" % mod)
        except ImportError:
            line(False, "package %s" % mod, "python -m pip install -r requirements.txt")
    # host registrations point at THIS folder?
    for label, path in (("Claude", CLAUDE), ("Antigravity", AGY)):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                ent = (json.load(f).get("mcpServers") or {}).get(NAME)
        except (OSError, ValueError):
            ent = None
        target = (ent or {}).get("args", [""])[0].replace("\\", "/")
        line(target.lower() == SERVER.lower(), "%s MCP registered to this folder" % label,
             "python install.py add, then fully restart %s" % label)
    if os.path.isfile(CODEX):
        with open(CODEX, encoding="utf-8") as f:
            txt = f.read()
        line(txt.count("[mcp_servers.%s]" % NAME) == 1 and SERVER in txt,
             "Codex MCP registered once, to this folder",
             "python install.py add, then restart Codex")
    for label, root in _skill_dirs():
        dest = os.path.join(root, NAME, "SKILL.md")
        if os.path.isdir(os.path.dirname(root)):
            same = os.path.isfile(dest) and open(dest, "rb").read() == open(SKILL_SRC, "rb").read()
            line(same, "%s skill up to date" % label, "python install.py add")
    # KakaoTalk and account
    sys.path.insert(0, HERE)
    try:
        from kakao import engine
        from kakao.store import Accounts
        pid = engine.find_kakao_pid()
        line(pid is not None, "KakaoTalk running", "start KakaoTalk and log in")
        ud = engine.find_user_dir()
        line(ud is not None, "KakaoTalk user folder found", "log in to KakaoTalk once")
        if ud:
            key = os.path.basename(os.path.normpath(ud))
            line(Accounts(_data_dir()).is_registered(key),
                 "logged-in account registered",
                 "only if it is the user's OWN account: after restart, call the "
                 "register_account tool")
    except Exception as e:
        line(False, "engine import", str(e))
    try:
        from kakao import paths
        acc = Accounts(_data_dir())
        st = acc.settings()
        print("INFO data folder: %s" % acc.base)
        print("INFO logs: %s; attachments: %s" % (
            "encrypted" if st["encrypt_logs"] else "plain text",
            {True: "saved (%s, up to %d MB)" % (", ".join(st["attachment_types"]),
                                                st["max_attachment_mb"]),
             False: "not saved",
             None: "not chosen yet (ask the user once, then the settings tool)"}
            [st["save_attachments"]]))
        left = paths.legacy_leftovers()
        line(not left, "no data left in the old folder",
             "restart the AI apps (an old server may still write to %s), then "
             "python install.py add" % left)
        try:
            stores = acc.all_stores()
            line(True, "saved logs open with this Windows user's key")
            bad_rows = 0
            for _k, store in stores:
                with store._db() as con:
                    bad_rows += con.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]
            if bad_rows:
                print("INFO %d unreadable old log line(s) kept aside (quarantine)" % bad_rows)
        except Exception as e:
            line(False, "saved logs open with this Windows user's key",
                 "%s -- if Windows was reinstalled or this is another PC, restore the "
                 "key with the restore_key tool and its recovery file" % e)
    except Exception as e:
        line(False, "settings", str(e))
    from kakao.task import scheduled_capture_on
    print("INFO scheduled capture (%s): %s" % (TASK, "on" if scheduled_capture_on() else
                                               "off (optional, only if the user asks: "
                                               "python install.py sync-on)"))
    print("INFO a room is readable after a message arrives in it or it is opened "
          "once since KakaoTalk started; the first read takes ~30-60 s.")
    print("%d problem(s)." % bad)
    return 1 if bad else 0


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        print(_status())
        return 0
    if cmd in ("sync-on", "sync-off"):
        print(_sync_task(cmd == "sync-off"))
        return 0
    if cmd == "doctor":
        return _doctor()
    if cmd not in ("add", "remove"):
        print(__doc__)
        return 2
    remove = cmd == "remove"
    print("python :", PY)
    print("server :", SERVER)
    print(_json_add(CLAUDE, remove))
    print(_codex_add(remove))
    print(_json_add(AGY, remove))
    print(_skill(remove))
    if not remove:
        print(_settings_first_run())
        t = _refresh_task()
        if t:
            print(t)
    print("Done. Restart open Claude / Codex / Antigravity sessions to apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
