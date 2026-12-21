import json
import os
import sqlite3
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from offline import START, user


def test_default_paths(env):
    assert env.paths.default_dir() == str(env.data)
    env.mp.delenv("KAKAOTALK_MCP_DATA")
    assert Path(env.paths.default_dir()) == env.home / "local/kakaotalk-pc-mcp"
    env.mp.delenv("LOCALAPPDATA")
    assert Path(env.paths.default_dir()) == env.home / "AppData/Local/kakaotalk-pc-mcp"


@pytest.mark.parametrize("copy", [False, True])
def test_migrate_once(env, copy):
    src = Path(env.paths.LEGACY)
    dest = env.root / "new/data"
    env.mp.setenv("KAKAOTALK_MCP_DATA", str(dest))
    src.mkdir()
    (src / "marker").write_bytes(b"old")
    assert env.paths.legacy_leftovers() == str(src)
    if copy:
        rename = os.rename

        def cross_drive(a, b):
            if b == str(dest):
                raise OSError("cross drive")
            return rename(a, b)

        env.mp.setattr(os, "rename", cross_drive)
    assert env.paths.data_dir() == str(dest)
    assert (dest / "marker").read_bytes() == b"old"
    assert not env.paths.legacy_leftovers()
    assert bool(list(env.root.glob("legacy.moved-*/marker"))) == copy
    src.mkdir()
    (src / "marker").write_bytes(b"late")
    assert env.paths.data_dir() == str(dest)
    assert (dest / "marker").read_bytes() == b"old"
    assert env.paths.legacy_leftovers() == str(src)


def action(install, where=None):
    path = where or str(Path(install.HERE) / "sync_cli.py")
    return ('<Actions><Exec><Command>"pythonw.exe"</Command><Arguments>"%s" --quiet'
            '</Arguments></Exec></Actions>' % path)


@pytest.mark.parametrize("rc,xml,on", [(0, b"<Task/>", True),
                                      (0, b"<Enabled> FALSE </Enabled>", False),
                                      (1, b"", False)])
def test_task_query(env, rc, xml, on):
    from kakao import task

    env.commands.return_value = subprocess.CompletedProcess([], rc, xml)
    assert task.scheduled_capture_on() is on
    assert env.commands.call_args.args[0] == ["schtasks", "/query", "/tn", "KakaoTalkSync", "/xml"]
    env.commands.side_effect = subprocess.TimeoutExpired("schtasks", 10)
    assert not task.scheduled_capture_on()
    assert task.task_state() is None


def test_task_korean_without_bom(env):
    from kakao import task

    xml = '<Task><Description>별빛</Description><Settings><Enabled>true</Enabled></Settings></Task>'
    env.commands.return_value = subprocess.CompletedProcess([], 0, xml.encode("utf-16le"))
    assert task.scheduled_capture_on()


def test_codex_keeps_user_comments(env):
    """Comments near the server block belong to the user and survive add and remove."""
    cfg = env.home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    text = ('model = "m"\n\n[mcp_servers.kakaotalk]\ncommand = "old"\nargs = ["old"]\n'
            '# notes about the next table\n[projects."C:/dev/[team]"]\ntrust_level = "trusted"\n')
    cfg.write_text(text, encoding="utf-8")
    assert env.install._codex_add(False).endswith("registered")
    assert env.install._codex_add(True).endswith("removed")
    final = cfg.read_text(encoding="utf-8")
    assert "# notes about the next table\n[projects" in final and "kakaotalk" not in final


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_task_korean_oem_codepage(env, enabled):
    """Piped schtasks output on Korean Windows is cp949 with a UTF-16 declaration."""
    from kakao import task

    xml = ('<?xml version="1.0" encoding="UTF-16"?>\n<Task><RegistrationInfo>'
           '<Author>PC\\별빛</Author></RegistrationInfo><Actions><Exec>'
           '<Command>C:\\Users\\별빛\\python.exe</Command></Exec></Actions>'
           '<Settings><Enabled>%s</Enabled></Settings></Task>' % enabled)
    env.commands.return_value = subprocess.CompletedProcess([], 0, xml.encode("cp949"))
    assert task.task_state() is (enabled == "true")


@pytest.mark.parametrize("failure", ["query", "change", "verify"])
def test_task_refresh_failure(env, failure):
    disabled = ("<Task><Settings><Enabled>false</Enabled></Settings>%s</Task>"
                % action(env.install)).encode()

    def run(args, **kwargs):
        if "/xml" in args:
            if failure == "query":
                return subprocess.CompletedProcess(args, 1, b"")
            enabled = failure == "verify" and env.commands.call_count > 1
            on = ("<Task>%s</Task>" % action(env.install)).encode()
            return subprocess.CompletedProcess(args, 0, on if enabled else disabled)
        return subprocess.CompletedProcess(args, int(failure == "change" and "/change" in args), "", "")

    env.commands.side_effect = run
    result = env.install._refresh_task()
    assert "failed" in result and "kept disabled" not in result
    # A refresh never re-makes, enables or disables the task.
    assert not any({"/create", "/disable", "/enable", "/delete"} & set(c.args[0])
                   for c in env.commands.call_args_list)
    if failure == "query":
        assert all("/query" in call.args[0] for call in env.commands.call_args_list)


@pytest.mark.parametrize("header", [
    '[projects."C:/dev/[team]"]',
    '[projects."a\u2028b"]',
    "  [ projects . 'a] # [b' ]  # keep",
    '[[ items . "x[y]" ]] # keep',
    '[[items]]',
])
def test_codex_neighbors(env, header):
    config = Path(env.install.CODEX)
    assert config.is_relative_to(env.home)
    config.parent.mkdir()
    keep = header + '\nvalue = "kept"\n'
    own = '[mcp_servers.kakaotalk]\nargs = ["old"]\n'
    config.write_text(own + keep, encoding="utf-8")
    assert "removed" in env.install._codex_add(True)
    assert tomllib.loads(config.read_text(encoding="utf-8")) == tomllib.loads(keep)


def test_codex_header_in_value(env):
    keep = 'note = """\n[mcp_servers.kakaotalk]\n"""\n'
    own = '[ mcp_servers . "kakaotalk" ] # server\nargs = [\n["x"]\n]\n'
    assert env.install._codex_strip(keep + own) == keep


@pytest.mark.parametrize("parent", ["[mcp_servers]\n", ""])
def test_codex_dotted_registration(env, capsys, parent):
    inst = env.install
    config = Path(inst.CODEX)
    assert config.is_relative_to(env.home)
    config.parent.mkdir()
    prefix = "" if parent else "mcp_servers."
    keep = '# [mcp_servers.kakaotalk]\n' + parent + prefix + 'other.command = "keep"\n'
    own = prefix + 'kakaotalk.command = "old"\n' + prefix + f'"kakaotalk".args = [\n"{inst.SERVER}"\n]\n'
    config.write_text((keep + own).rstrip(), encoding="utf-8")
    assert "removed" in inst._codex_add(True)
    assert tomllib.loads(config.read_text(encoding="utf-8")) == tomllib.loads(keep)
    assert "registered" not in inst._status()
    config.write_text(keep.split("\n", 1)[1] + own, encoding="utf-8")
    assert "registered" in inst._status()
    inst.main(["doctor"])
    assert "OK   Codex MCP" in capsys.readouterr().out
    assert "registered" in inst._codex_add(False)
    assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["kakaotalk"] == {
        "command": inst.PY, "args": [inst.SERVER]}


def test_codex_refuses_incomplete_removal(env):
    inst = env.install
    config = Path(inst.CODEX)
    assert config.is_relative_to(env.home)
    config.parent.mkdir()
    original = '[mcp_servers.kakaotalk]\ncommand = "old"'
    config.write_text(original, encoding="utf-8")
    env.mp.setattr(inst, "_codex_strip", lambda text: text)
    assert "NOT changed" in inst._codex_add(True)
    assert config.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("other", ["other = 1", "other = "])
def test_codex_refuses_unsafe_edit(env, other):
    config = Path(env.install.CODEX)
    assert config.is_relative_to(env.home)
    config.parent.mkdir()
    original = other + '\n[mcp_servers.kakaotalk]\ncommand = "old"\n'
    config.write_text(original, encoding="utf-8")
    env.mp.setattr(env.install, "_codex_strip", lambda text: "")
    assert "NOT changed" in env.install._codex_add(False)
    assert config.read_text(encoding="utf-8") == original


def test_install_hosts_and_doctor(env, capsys):
    inst = env.install
    user(env)
    for path in (inst.CLAUDE, inst.AGY):
        assert Path(path).is_relative_to(env.home)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text('{"mcpServers":{"other":{}}}', encoding="utf-8")
    config = Path(inst.CODEX)
    assert config.is_relative_to(env.home)
    config.parent.mkdir()
    config.write_text('[mcp_servers.kakaotalk]\nargs=["stale"]\n'
                      '[mcp_servers.kakaotalk.env]\nX="y"\n'
                      '[mcp_servers.other]\nargs=["keep"]\n', encoding="utf-8")
    (env.home / ".claude").mkdir()
    (env.home / ".agents/skills").mkdir(parents=True)
    skills = [Path(root) / "kakaotalk/SKILL.md" for _, root in inst._skill_dirs()]
    assert len(skills) == 3 and all(p.is_relative_to(env.home) for p in skills)
    assert inst.main(["add"]) == 0
    assert "settings: created" in capsys.readouterr().out
    assert inst.main(["add"]) == 0
    assert "settings: kept" in capsys.readouterr().out
    assert inst.main(["status"]) == 0
    assert capsys.readouterr().out.count("registered") == 3
    expected = {"other": {"args": ["keep"]},
                "kakaotalk": {"command": inst.PY, "args": [inst.SERVER], "env": {"X": "y"}}}
    assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"] == expected
    assert all(p.read_bytes() == Path(inst.SKILL_SRC).read_bytes() for p in skills)
    assert inst.main(["doctor"]) == 1
    assert "FAIL logged-in account registered" in capsys.readouterr().out
    env.acc.set_registered("orbit-a")
    assert inst.main(["doctor"]) == 0
    assert "0 problem(s)" in capsys.readouterr().out
    assert inst.main(["remove"]) == 0
    assert all(not p.exists() for p in skills)
    assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"] == {"other": expected["other"]}
    for path in (inst.CLAUDE, inst.AGY):
        assert json.loads(Path(path).read_bytes()) == {"mcpServers": {"other": {}}}
    assert list(config.parent.glob("config.toml.bak-*"))


def test_doctor_missing_deserialize(env, store, capsys):
    user(env)
    env.mp.setattr(sqlite3, "Connection", object)
    assert env.install.main(["doctor"]) == 1
    assert "FAIL sqlite3.Connection.deserialize" in capsys.readouterr().out


def test_doctor_empty_args(env, capsys):
    Path(env.install.CLAUDE).write_text('{"mcpServers":{"kakaotalk":{"args":[]}}}', encoding="utf-8")
    assert env.install.main(["doctor"]) == 1
    assert "FAIL Claude MCP" in capsys.readouterr().out


def test_doctor_no_migration(env, capsys):
    user(env)
    old = Path(env.paths.LEGACY)
    env.data.rename(old)
    (old / "marker").write_bytes(b"old")
    assert env.install.main(["doctor"]) == 1
    assert not env.data.exists() and (old / "marker").read_bytes() == b"old"
    assert str(old) in capsys.readouterr().out


def test_doctor_no_conversion(env, store, capsys):
    user(env)
    store.track("101")
    env.acc.set_settings(encrypt_logs=False)
    old = Path(store.base) / "watchlist.json"
    old.write_bytes(b"{}")

    def files():
        return {p: p.read_bytes() for p in env.data.rglob("*") if p.is_file()}

    before = files()
    code = env.install.main(["doctor"])
    assert files() == before
    out = capsys.readouterr().out
    assert code == 1 and "migration" in out and "conversion" in out


def test_doctor_skips_unregistered(env, store, capsys):
    user(env)
    env.acc.set_registered("orbit-b")
    env.acc.set_label("orbit-b", "Frost")
    other = env.acc.store("orbit-b")
    other.track("102", "Snow")
    env.acc.set_registered("orbit-b", False)
    env.acc.set_encryption(False)
    assert env.install.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "scheduled capture (KakaoTalkSync): unknown" in out
    assert "1 unregistered" in out and "pending conversion" not in out
    assert not any(s in out for s in ("Frost", "Snow", "orbit-b", Path(other.base).name))


def test_doctor_store_checks(env, store, capsys):
    user(env)
    with store._db() as reader:
        reader.execute("SELECT count(*) FROM rooms").fetchone()
        store.track("101")
        assert env.install.main(["doctor"]) == 0       # pending WAL is not a problem
        assert "INFO logs not verified now" in capsys.readouterr().out
    logs = Path(store.base) / "logs"
    logs.mkdir()
    (logs / "101.jsonl").write_bytes(b"broken")
    store.import_legacy()
    assert env.install.main(["doctor"]) == 0
    assert "1 unreadable" in capsys.readouterr().out
    key = Path(store.vault.key_path)
    key.rename(env.root / "old.key")
    assert env.install.main(["doctor"]) == 1
    assert "restore_key" in capsys.readouterr().out and not key.exists()


def test_doctor_leftover_backup(env, store, capsys):
    user(env)
    backup = Path(env.paths.LEGACY + ".moved-20240415100000")
    backup.mkdir()
    code = env.install.main(["doctor"])
    assert str(backup) in capsys.readouterr().out and code == 1
    assert backup.is_dir()


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8-sig", "utf-8"])
@pytest.mark.parametrize("enabled", [True, False])
def test_task_settings(env, encoding, enabled):
    xml = ('<Task xmlns="urn:example"><Triggers><TimeTrigger><Enabled>false</Enabled>'
           '</TimeTrigger></Triggers><Settings><Enabled>%s</Enabled></Settings>%s</Task>'
           % (str(enabled).lower(), action(env.install)))
    env.commands.return_value = subprocess.CompletedProcess([], 0, xml.encode(encoding))
    result = env.install._refresh_task()
    assert ("kept disabled" in result) is not enabled
    commands = [c.args[0] for c in env.commands.call_args_list]
    change = [c for c in commands if "/change" in c]
    assert len(change) == 1 and change[0][:5] == ["schtasks", "/change", "/tn", "KakaoTalkSync", "/tr"]
    assert not any({"/create", "/disable", "/enable"} & set(c) for c in commands)
    assert "/xml" in commands[-1]


def test_install_task_commands_and_disabled_refresh(env, capsys):
    env.commands.return_value = subprocess.CompletedProcess([], 0, b"<Task/>")
    assert env.install.main(["sync-on"]) == 0
    create = env.commands.call_args_list[0].args[0]
    assert create[:9] == ["schtasks", "/create", "/tn", "KakaoTalkSync",
                          "/sc", "minute", "/mo", "3", "/tr"]
    assert 'sync_cli.py" --quiet --log "' in create[9]
    assert str(env.data / "sync.log") in create[9]
    assert env.install.main(["sync-off"]) == 0
    assert env.commands.call_args.args[0] == ["schtasks", "/delete", "/tn", "KakaoTalkSync", "/f"]
    xml = ("<Task><Settings><Enabled>false</Enabled></Settings>%s</Task>"
           % action(env.install)).encode()
    env.commands.return_value = subprocess.CompletedProcess([], 0, xml)
    assert env.install.main(["add"]) == 0
    change = [c.args[0] for c in env.commands.call_args_list if "/change" in c.args[0]][-1]
    assert change[:5] == ["schtasks", "/change", "/tn", "KakaoTalkSync", "/tr"]
    assert 'sync_cli.py" --quiet --log "' in change[5]
    assert "kept disabled" in capsys.readouterr().out


def test_sync_cli(env, capsys):
    user(env)
    env.pid = None
    assert env.cli.main([]) == 2
    env.pid = -123
    assert env.cli.main([]) == 0
    assert "not registered" in capsys.readouterr().out and not env.scans
    env.server.register_account("Nova")
    env.server.track("101")
    env.server.track("102", auto=False)
    env.server.settings(save_attachments="on")
    old = Path(env.paths.LEGACY) / "sync.log"
    log = env.data / "sync.log"
    log.write_bytes(b"x" * (env.cli.LOG_MAX + 1))
    assert env.cli.main(["--log", str(old)]) == 0
    result = capsys.readouterr().out
    assert result == log.read_text(encoding="utf-8")
    assert "synced 1 room(s), 4 new, 1 file(s) -- room 1 +4" in result
    assert "Moon" not in result and "Nova" not in result
    assert log.with_suffix(".log.old").exists() and not old.exists()
    assert (env.data / "compact.stamp").exists()
    assert env.cli.main(["--quiet"]) == 0
    assert capsys.readouterr().out == ""
    assert env.cli.main(["--rooms", "Dock,Silent"]) == 0
    assert "room 1 +1; room 2 skip(not readable now" in capsys.readouterr().out


def test_watcher_out_help(env, capsys):
    with pytest.raises(SystemExit) as exit:
        env.watcher.main(["--help"])
    assert exit.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    for word in ("plaintext", "messages", "account", "room", "encrypt_logs"):
        assert word in help_text


def fixture_messages_are_new(env):
    """The fixture's messages are dated 2024: start watching just before them."""
    import time as real

    class Clock:
        def __getattr__(self, name):
            return getattr(real, name)

        @staticmethod
        def time():
            return START - 3600

    env.mp.setattr(env.store, "time", Clock())


def watch_cycles(env, capsys, count, interval=1, changes=(1,)):
    fixture_messages_are_new(env)
    chat = user(env)
    env.server.register_account("Nova")
    env.server.track("101")
    ticks = iter(range(1, count + 1))
    clock = SimpleNamespace(monotonic=lambda: clock.now * interval)

    def step(seconds):
        assert seconds == interval
        clock.now = next(ticks)
        if clock.now in changes:
            os.utime(chat / "chatLogs_101.edb-wal", (START + 180 + clock.now,) * 2)

    clock.sleep = step
    env.mp.setattr(env.watcher, "time", clock)
    with pytest.raises(StopIteration):
        env.watcher.main(["--interval", str(interval)])
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_watcher_partial_capture(env, store, capsys):
    store.capture("101", lambda *_: [dict(log_id=0, sent_at=START)])
    rows = [dict(log_id=i, sent_at=START + i) for i in range(1, 1002)]
    fetch = Mock(side_effect=[rows[:1000], OSError("busy"), rows[998:]])
    env.mp.setattr(env.engine.KakaoSession, "fetcher", lambda *_: fetch)
    events = watch_cycles(env, capsys, 2)
    assert store.log_count("101") == 1002
    assert [e["log_id"] for e in events if e["event"] == "message"] == list(range(1, 1002))
    assert [e["reason"] for e in events if e["event"] == "unreadable"] == ["busy"]


def test_watcher_sync_first(env, store, capsys):
    fixture_messages_are_new(env)
    chat = user(env)
    env.server.register_account("Nova")
    env.server.track("101")

    def run(*steps):
        ticks = iter(steps)
        env.mp.setattr(env.watcher, "time", SimpleNamespace(sleep=lambda _: next(ticks)()))
        with pytest.raises(StopIteration):
            env.watcher.main([])
        events = map(json.loads, capsys.readouterr().out.splitlines())
        return [e["log_id"] for e in events if e["event"] == "message"]

    def sync():
        os.utime(chat / "chatLogs_101.edb-wal", (START + 180,) * 2)
        assert env.server.sync()["synced"][0]["new"] == 4

    assert run(sync, lambda: None) == [1, 2, 3, 4]
    store.capture("101", lambda *_: [dict(log_id=5, sent_at=START + 120)])
    assert run(lambda: None) == [5]
    assert run(lambda: None) == []


def test_watcher_resume_after_output_error(env, store, capsys):
    emit = env.watcher._emit

    def interrupted(event, out_file):
        if event.get("log_id") == 3:
            raise OSError("output failed")
        emit(event, out_file)

    with env.mp.context() as mp:
        mp.setattr(env.watcher, "_emit", interrupted)
        with pytest.raises(OSError, match="output failed"):
            watch_cycles(env, capsys, 1)
    capsys.readouterr()
    with pytest.raises(StopIteration):
        env.watcher.main(["--interval", "1"])
    events = map(json.loads, capsys.readouterr().out.splitlines())
    assert [e["log_id"] for e in events if e["event"] == "message"] == [3, 4]


def test_watcher_backoff(env, capsys):
    attempts = []

    def capture(*args, **kwargs):
        now = env.watcher.time.now
        attempts.append(now)
        if now == 8:
            return []
        raise OSError("locked" if now == 4 else "busy")

    env.mp.setattr(env.store.Store, "capture", capture)
    events = watch_cycles(env, capsys, 10, changes=(1, 9))
    assert attempts == [1, 2, 4, 8, 9, 10]
    assert [e["reason"] for e in events if e["event"] == "unreadable"] == [
        "busy", "locked", "busy"]


@pytest.mark.parametrize("retry", [False, True])
def test_watcher_one_cycle(env, capsys, retry):
    env.server.settings(save_attachments="on")
    if retry:
        capture = env.store.Store.capture

        def fail_once(*args, **kwargs):
            if env.watcher.time.now == 1:
                raise OSError("busy")
            return capture(*args, **kwargs)

        env.mp.setattr(env.store.Store, "capture", fail_once)

    events = watch_cycles(env, capsys, 1 + retry, interval=0.2)
    assert events[0]["event"] == "watching" and events[0]["rooms"] == ["101"]
    if retry:
        assert events.pop(1)["event"] == "unreadable"
    assert [e["log_id"] for e in events[1:] if e["event"] == "message"] == [1, 2, 3, 4]
    assert all(e["account"] == "Nova" for e in events)
    assert env.acc.store("orbit-a").read_log("101")[2]["attachment"]["saved"]


def test_task_refresh_checks_the_command(env, capsys):
    """A change that left the old command in place is a failure, and doctor flags it."""
    user(env)
    stale = ("<Task><Settings><Enabled>true</Enabled></Settings>%s</Task>"
             % action(env.install, r"D:\old\sync_cli.py")).encode()
    env.commands.return_value = subprocess.CompletedProcess([], 0, stale)
    assert "update failed" in env.install._refresh_task()
    assert env.install.main(["add"]) == 1
    capsys.readouterr()
    env.install.main(["doctor"])
    assert "FAIL scheduled capture runs this folder's sync_cli.py" in capsys.readouterr().out
    good = ("<Task><Settings><Enabled>true</Enabled></Settings>%s</Task>"
            % action(env.install)).encode()
    env.commands.return_value = subprocess.CompletedProcess([], 0, good)
    env.install.main(["doctor"])
    assert "OK   scheduled capture runs this folder's sync_cli.py" in capsys.readouterr().out


def test_json_host_keeps_user_options(env):
    inst = env.install
    path = Path(inst.CLAUDE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"kakaotalk": {
        "command": "old", "args": ["old"], "env": {"KAKAOTALK_MCP_DATA": "D:/k"},
        "disabled": True}}}), encoding="utf-8")
    inst._json_add(inst.CLAUDE, False)
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["kakaotalk"] == {
        "command": inst.PY, "args": [inst.SERVER], "env": {"KAKAOTALK_MCP_DATA": "D:/k"},
        "disabled": True}


def test_codex_keeps_user_options(env):
    inst = env.install
    config = Path(inst.CODEX)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('[mcp_servers.kakaotalk]\ncommand = "old"\nargs = ["old"]\n'
                      'enabled = false\nenv = { KAKAOTALK_MCP_DATA = "D:\\\\k" }\n',
                      encoding="utf-8")
    assert inst._codex_add(False) == "config.toml: registered"
    import tomllib
    assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["kakaotalk"] == {
        "command": inst.PY, "args": [inst.SERVER], "enabled": False,
        "env": {"KAKAOTALK_MCP_DATA": "D:\\k"}}


def test_auto_room_reads_fresh_when_task_is_off(env):
    """Without the scheduled task nothing records auto rooms, so read_log captures."""
    user(env)
    env.server.register_account("Nova")
    out = env.server.track("101", auto=True)
    assert out["auto"] and out["auto_capture_running"] is False
    log = env.server.read_log("101")
    assert log["count"] == 4 and log["auto_capture_running"] is False


def test_settings_blank_room_is_global(env):
    user(env)
    env.server.register_account("Nova")
    with pytest.raises(RuntimeError):
        env.server.settings(save_attachments="default", room=" ")
    assert env.acc.settings()["save_attachments"] in (None, True, False)


def test_unregistered_during_sync_stops(env, capsys):
    user(env)
    env.server.register_account("Nova")
    env.server.track("101")
    env.server.track("102")
    real = env.acc.store("orbit-a").capture.__func__

    def capture(self, rid, fetch, *a, **k):
        env.acc.set_registered("orbit-a", False)        # revoked after the first room
        return real(self, rid, fetch, *a, **k)

    env.mp.setattr(env.store.Store, "capture", capture)
    env.cli.main([])
    assert "stopped: account unregistered" in capsys.readouterr().out
    env.acc.set_registered("orbit-a", True)
    assert env.acc.store("orbit-a").log_count("102") == 0


def test_session_caches_only_loaded_names(env):
    user(env)
    s = env.engine.KakaoSession(env.pid)
    real, loaded = s.key_for, []
    s.key_for = lambda *a, **k: real(*a, **k) if loaded else None
    assert s.names() == {} and s.rooms() == {}       # keys not in memory yet
    loaded.append(True)
    assert s.names() and s.rooms()                   # not stuck on the empty result
