import asyncio
import hashlib
import inspect
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

from offline import FILE, KEYS, PAGE, RESERVE, START, URL, chat_image, chat_rows, edb, offline, user
from snapshot import normalize, scenario, tool_list


def test_all_tools_against_snapshot():
    baseline = Path(__file__).with_name("baseline.json").read_text(encoding="utf-8")
    # The snapshot was recorded in KST. Dates in the scenario use local wall time.
    for delta in (0, 60, 120):
        baseline = baseline.replace(str(1713142800 + delta), str(START + delta))
    baseline = baseline.replace("1970-01-01 09:00:00", str(datetime.fromtimestamp(0)))
    expected = json.loads(baseline)
    with asyncio.Runner() as runner, offline() as env:
        tools = runner.run(tool_list(env.server))
        calls = scenario(env)
        assert {v["tool"] for v in calls.values()} == {t["name"] for t in tools["tools"]}
        # Python 3.13+ strips docstring indentation; compare descriptions without it.
        for listed in (tools["tools"], expected["tools/list"]["tools"]):
            for tool in listed:
                tool["description"] = inspect.cleandoc(tool["description"])
        if "resultType" in tools:
            assert tools == expected["tools/list"]
        else:
            # SDK 1 adds display titles absent in SDK 2.
            for tool in tools["tools"]:
                schema = tool["inputSchema"]
                schema.pop("title")
                for prop in schema["properties"].values():
                    prop.pop("title")
            assert tools["tools"] == expected["tools/list"]["tools"]
        assert normalize(calls, env.root) == expected["calls"]
        for step in ("live", "plain_copy", "copy"):
            path, = calls[step]["result"]["paths"]
            assert Path(path).read_bytes() == FILE
        export = Path(calls["export"]["result"]["file"])
        assert "별콩: [moon.txt]" in export.read_text(encoding="utf-8")
        assert (export.parent / "attachments/moon.txt").read_bytes() == FILE


def test_setup_once_while_pending(env):
    s = env.server
    user(env)
    unregistered = s.status()
    assert unregistered["setup_pending"] and "setup_question" not in unregistered
    first = s.register_account()
    assert first["setup_question"] == s._SETUP_Q
    for result in (s.track("101"), s.sync(), s.read_log("101")):
        assert "setup_question" not in result
    # A new conversation on the same server learns the question from status.
    again = s.status()
    assert again["setup_pending"] is True and again["setup_question"] == s._SETUP_Q
    assert "setup_question" not in s.read_log("101")
    s.settings(room="101", save_attachments="on")
    assert s.status()["setup_pending"] is True
    s.settings(save_attachments="off")
    answered = s.status()
    assert "setup_pending" not in answered and "setup_question" not in answered


def test_capture_note_reports_cause(env):
    user(env)
    s = env.server
    s.register_account()
    note = s.read_log("103")["note"]
    assert "not readable" in note and "opened" in note

    def denied(*args):
        raise PermissionError("Access denied")

    env.mp.setattr(env.store.Store, "capture", denied)
    note = s.read_log("101")["note"]
    assert "Access denied" in note and "open" not in note.lower()


def test_native_import(env):
    assert sys.modules["server"] is env.server


def test_default_profile_label(env):
    user(env)
    assert env.server.register_account()["account"] == "루미"
    assert env.acc.label("orbit-a") == "루미"


@pytest.mark.parametrize("tracked", [False, True])
def test_download_account_boundary(env, tracked):
    user(env)
    s = env.server
    s.register_account("Nova")
    if tracked:
        s.track("101")
        s.sync()
    user(env, "orbit-b")
    s.register_account("Nova")
    for label in ("Nova", "missing", "nov"):
        with pytest.raises(RuntimeError, match="No saved copy"):
            s.download_attachment("101", 3, account=label)
    assert not env.downloads
    assert s.download_attachment("101", 3, account="(2)")["source"] == "link"
    env.pid = None
    with pytest.raises(RuntimeError, match="No saved copy"):
        s.download_attachment("101", 3, account="Nova(2)")


def test_backup_key_failure(env):
    path = env.root / "backup.ktrk"
    with pytest.raises(ValueError, match="at least 8"):
        env.server.backup_key(str(path), "short")
    assert not path.exists()

    def fail(fd):
        assert not path.exists()
        raise OSError("disk full")

    before = set(env.root.iterdir())
    env.mp.setattr(env.vault.os, "fsync", fail)
    with pytest.raises(OSError, match="disk full"):
        env.server.backup_key(str(path))
    assert set(env.root.iterdir()) == before


def test_store_reuse_and_labels(env, store):
    from unittest.mock import Mock

    user(env)
    env.mp.setattr(env.acc, "_any_store", Mock(wraps=env.acc._any_store))
    env.mp.setattr(env.acc, "label", Mock(wraps=env.acc.label))
    for query in ("Lab", "101"):
        env.acc._any_store.reset_mock()
        env.acc.label.reset_mock()
        response = env.server.read_log(query)
        assert [m["account"] for m in response["messages"]] == [response["account"]] * 4
        env.acc._any_store.assert_called_once_with("orbit-a")
        env.acc.label.assert_called_once_with("orbit-a")


@pytest.mark.parametrize("hashes", [[], [hashlib.sha1(FILE).hexdigest()]])
def test_multi_photo_names(env, store, hashes):
    user(env)
    s = env.server._get_session()
    m = dict(log_id=6, sent_at=START, attachment={"kind": "images", "urls": [URL, URL], "sha1s": hashes})
    env.mp.setattr(s, "messages", lambda *a, **kw: [m])
    live = env.server.download_attachment("101", 6, str(env.root))["paths"]
    assert [Path(p).name for p in live] == ["2024-04-15_1000_사진_1.bin", "2024-04-15_1000_사진_2.bin"]
    store.track("101")
    store.set_room_attachments("101", True)
    store.capture("101", lambda *_: [m])
    assert not store.read_log("101")[0]["attachment"]["saved"]
    assert store.fetch_attachments("101", env.engine.fetch_to_file, limit=1)["saved"] == 2
    assert store.read_log("101")[0]["attachment"]["saved"]
    saved = env.server.download_attachment("101", 6, str(env.root))["paths"]
    assert [Path(p).name for p in saved] == ["2024-04-15_1000_사진.bin", "2024-04-15_1000_사진_2 (2).bin"]


def test_encrypted_pages_and_wal(env):
    base = chat_image(chat_rows(1))
    final = chat_image(chat_rows(600))
    db = env.root / "sample.edb"
    edb(db, "101", base)
    with env.engine.open_decrypted(str(db), KEYS["101"]) as con:
        assert con.execute("select count(*) from chatLogs").fetchone()[0] == 1
    edb(db, "101", base, final)
    with Path(str(db) + "-wal").open("ab") as wal:
        wal.write(b"partial frame")
    got = env.engine.decrypt_image(str(db), KEYS["101"])
    assert len(got) == len(final) > len(base)
    for i in range(0, len(final), PAGE):
        assert got[i:i + PAGE - RESERVE] == final[i:i + PAGE - RESERVE]
    with env.engine.open_decrypted(str(db), KEYS["101"]) as con:
        assert con.execute("select count(*) from chatLogs").fetchone()[0] == 600
        assert con.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert not list(env.root.glob("kktmp_*"))


def test_session_cache_and_paging(env):
    user(env)
    session = env.engine.KakaoSession()
    assert [r["room_id"] for r in session.readable_rooms()] == ["101", "102"]
    assert session.own_user_id() == 7 and session.own_name() == "루미"
    assert session.names() == {8: "별콩", 9: "Clover"}
    assert [m["log_id"] for m in session.fetcher("101")(START, 2, True)] == [2, 3]
    assert [m["log_id"] for m in session.messages("101", 2)] == [3, 4]
    assert len(env.scans) == 1
    with pytest.raises(RuntimeError, match="not readable"):
        session.messages("103")
    assert len(env.scans) == 2
    with pytest.raises(FileNotFoundError):
        session.messages("999")


def test_key_search_on_real_pages(env):
    """The real key finder matches each file to its own key among noise candidates."""
    scanner = object.__new__(env.real_scanner)
    noise = [hashlib.sha256(b"noise %d" % i).digest() for i in range(300)]
    scanner._cands = noise[:150] + [KEYS["102"], KEYS["101"]] + noise[150:]
    files = {}
    for name in ("101", "102", "103"):
        files[name] = str(env.root / f"chatLogs_{name}.edb")
        edb(Path(files[name]), name, chat_image(chat_rows(3)))
    files["short"] = str(env.root / "short.edb")
    Path(files["short"]).write_bytes(b"x" * 100)
    files["missing"] = str(env.root / "missing.edb")
    assert scanner.find_keys(files) == {"101": KEYS["101"], "102": KEYS["102"]}
    assert scanner.find_key(files["102"]) == KEYS["102"]


def test_parallel_first_calls_scan_once(env):
    """MCP 2.x runs tools in threads; simultaneous first calls must share one scan."""
    import threading
    import time
    user(env)
    session = env.engine.KakaoSession()
    scanner = env.engine.KeyScanner
    found = scanner.find_keys

    def slow(self, targets):
        time.sleep(0.2)
        return found(self, targets)

    env.mp.setattr(scanner, "find_keys", slow)
    results = []
    calls = [lambda: results.append(len(session.readable_rooms())),
             lambda: results.append(len(session.names())),
             lambda: results.append(len(session.messages("101", 2)))] * 2
    threads = [threading.Thread(target=c) for c in calls]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(env.scans) == 1 and len(env.lookups) == 1
    assert sorted(results) == [2, 2, 2, 2, 2, 2]


def test_unreadable_room_checked_once_per_snapshot(env):
    """A room without a key in memory must not cost a full key pass on every call."""
    user(env)
    session = env.engine.KakaoSession()
    session.own_name()                  # first lookup covers every file in one pass
    for _ in range(3):
        session.readable_rooms()
        session.messages("101", 1)
    assert len(env.scans) == 1 and len(env.lookups) == 1
    assert "103" in env.lookups[0] and "TalkUserDB" in env.lookups[0]
    with pytest.raises(RuntimeError, match="not readable"):
        session.messages("103")         # an explicit read still takes a new snapshot
    assert len(env.scans) == 2 and len(env.lookups) == 2


@pytest.mark.parametrize("code", [403, 404, 410])
def test_expired_link(env, code):
    user(env)
    env.server.register_account("Nova")

    def expired(*args):
        exc = OSError()
        exc.code = code
        raise exc

    env.mp.setattr(env.engine, "fetch_to_file", expired)
    with pytest.raises(RuntimeError, match=f"expired .*HTTP {code}"):
        env.server.download_attachment("101", 3)
