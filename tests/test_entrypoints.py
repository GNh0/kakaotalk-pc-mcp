import json
import os
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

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
                "kakaotalk": {"command": inst.PY, "args": [inst.SERVER]}}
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


def test_doctor_store_checks(env, store, capsys):
    user(env)
    with store._db() as reader:
        reader.execute("SELECT count(*) FROM rooms").fetchone()
        store.track("101")
        assert env.install.main(["doctor"]) == 1
        assert "WAL" in capsys.readouterr().out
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


def test_install_task_commands_and_disabled_refresh(env, capsys):
    env.commands.return_value = subprocess.CompletedProcess([], 0, b"<Enabled>false</Enabled>")
    assert env.install.main(["sync-on"]) == 0
    create = env.commands.call_args.args[0]
    assert create[:9] == ["schtasks", "/create", "/tn", "KakaoTalkSync",
                          "/sc", "minute", "/mo", "3", "/tr"]
    assert 'sync_cli.py" --quiet --log "' in create[9]
    assert str(env.data / "sync.log") in create[9]
    assert env.install.main(["sync-off"]) == 0
    assert env.commands.call_args.args[0] == ["schtasks", "/delete", "/tn", "KakaoTalkSync", "/f"]
    assert env.install.main(["add"]) == 0
    assert env.commands.call_args.args[0] == ["schtasks", "/change", "/tn", "KakaoTalkSync", "/disable"]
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


@pytest.mark.parametrize("retry", [False, True])
def test_watcher_one_cycle(env, capsys, retry):
    chat = user(env)
    env.server.register_account("Nova")
    env.server.track("101")
    env.server.settings(save_attachments="on")
    ticks = []
    if retry:
        capture = env.store.Store.capture

        def fail_once(*args):
            if len(ticks) == 1:
                raise OSError("busy")
            return capture(*args)

        env.mp.setattr(env.store.Store, "capture", fail_once)

    class Done(Exception):
        pass

    def step(seconds):
        if len(ticks) == 1 + retry:
            raise Done
        ticks.append(seconds)
        if len(ticks) == 1:
            os.utime(chat / "chatLogs_101.edb-wal", (START + 180,) * 2)

    env.mp.setattr(env.watcher, "time", SimpleNamespace(sleep=step))
    with pytest.raises(Done):
        env.watcher.main(["--interval", "0.2"])
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert ticks == [0.2] * (1 + retry)
    assert events[0]["event"] == "watching" and events[0]["rooms"] == ["101"]
    if retry:
        assert events.pop(1)["event"] == "unreadable"
    assert [e["log_id"] for e in events[1:] if e["event"] == "message"] == [1, 2, 3, 4]
    assert all(e["account"] == "Nova" for e in events)
    assert env.acc.store("orbit-a").read_log("101")[2]["attachment"]["saved"]
