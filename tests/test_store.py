import base64
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from offline import FILE, START, URL, user


def msg(i, ts=None):
    return dict(log_id=i, sent_at=ts or START + i, text=f"row {i}", author="Clover", type=1)


def source(rows):
    def fetch(since, limit, oldest_first):
        pool = [m for m in rows if since is None or m["sent_at"] > since]
        return pool[:limit] if oldest_first else pool[-limit:]
    return fetch


def test_capture_pages_overlap_and_dedupe(store):
    rows = [msg(i) for i in range(10)]
    fetch = source(rows)
    assert store.capture("101", fetch, page=5) == rows[-5:]
    rows.append(msg(10, START + 9))  # another message in the same second
    rows.extend(msg(i) for i in range(11, 45))
    assert store.capture("101", fetch, page=5) == rows[10:]
    assert store.read_log("101") == rows[5:]
    assert store.capture("101", fetch, page=5) == []
    assert store.last_sent_at("101") == START + 44
    assert store.read_log("101", since=START + 9, until=START + 11) == rows[9:11]


@pytest.mark.xfail(strict=True, reason="A full page at one timestamp stalls the two-second overlap cursor")
def test_capture_dense_second_cannot_block_newer_rows(store):
    rows = [msg(1)]
    store.capture("101", source(rows))
    rows.extend(msg(i, START + 2) for i in range(2, 1005))
    rows.append(msg(1005))
    for _ in range(2):
        store.capture("101", source(rows))
    assert store.log_count("101") == len(rows)


def test_concurrent_writers_and_reader_snapshot(store):
    ready = Barrier(2)
    rows = [msg(i) for i in range(40)]

    def capture():
        def fetch(since, limit, oldest_first):
            ready.wait(timeout=5)
            return rows
        return len(store.capture("101", fetch))

    with store._db() as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert reader.execute("SELECT count(*) FROM messages").fetchone() == (0,)
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(capture) for _ in range(2)]
            assert sorted(job.result(timeout=10) for job in jobs) == [0, 40]
        assert reader.execute("SELECT count(*) FROM messages").fetchone() == (0,)
    assert store.read_log("101") == rows
    store.compact(pages=4)
    with store._db() as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert store.read_log("101") == rows


def test_atomic_batch_rollback(store):
    store.track("101")
    with pytest.raises(KeyError, match="log_id"):
        store.capture("101", source([msg(1), {"sent_at": START + 2}]))
    assert store.log_count("101") == store.last_sent_at("101") == 0


def test_import_legacy_and_quarantine(env, store):
    src = env.root / "old"
    (src / "logs").mkdir(parents=True)
    (src / "watchlist.json").write_text(json.dumps({"rooms": {
        "101": "Lab", "102": {"name": "Dock", "auto": False}}}), encoding="utf-8")
    (src / "state.json").write_text(json.dumps({"101": START + 20}), encoding="utf-8")
    nonce = os.urandom(12)
    key, _ = store.vault.read_recovery(store.vault.export_recovery())
    ct = AESGCM(key).encrypt(nonce, json.dumps(msg(2)).encode(), None)
    lines = [json.dumps(msg(1)), "E1:" + base64.b64encode(nonce + ct).decode(),
             "broken", json.dumps(msg(1))]
    original = "\n".join(lines).encode()
    (src / "logs/101.jsonl").write_bytes(original)
    assert store.import_legacy(src) == 2
    assert store.import_legacy(src) == 0
    assert store.auto_rooms() == {"101": "Lab"}
    assert store.watchlist()["102"] == "Dock"
    assert store.last_sent_at("101") == START + 20
    assert store.read_log("101") == [msg(1), msg(2)]
    with store._db() as db:
        assert db.execute("SELECT raw FROM quarantine").fetchall() == [(b"broken",)]
    archive, = Path(store.base).glob("legacy-*/101.jsonl.enc")
    assert store.vault.open(archive.read_bytes(), b"legacy") == original


def test_resume_conversion_including_files(env, store):
    user(env)
    store.track("101", "Moon Lab")
    store.set_room_attachments("101", True)
    store.capture("101", env.engine.KakaoSession().fetcher("101"))
    assert store.fetch_attachments("101", env.engine.fetch_to_file)["saved"] == 1
    before = store.read_log("101")

    def interrupted(*args):
        raise InterruptedError("test interruption")

    with env.mp.context() as mp:
        mp.setattr(env.store.Store, "_convert_files", interrupted)
        with pytest.raises(InterruptedError):
            env.acc.set_encryption(False)
    with store._db() as db:
        assert db.execute("SELECT fmt,file_fmt FROM attachments").fetchone() == (0, 1)
    resumed = env.acc.store("orbit-a")
    assert resumed.converge() == 0
    assert resumed.read_log("101") == before
    folder = Path(resumed.readable)
    mirror, = folder.rglob("2024-04.jsonl")
    assert [json.loads(line)["log_id"] for line in mirror.read_text(encoding="utf-8").splitlines()] == [1, 2, 3, 4]
    file, = folder.rglob("*moon.txt")
    assert file.read_bytes() == FILE
    assert env.acc.set_encryption(True) == 1
    assert not folder.exists()
    assert store.read_log("101") == before
    out, = store.export_attachment("101", before[2], env.root / "export")
    assert Path(out).read_bytes() == FILE


def test_attachment_size_type_and_retry_limits(env, store):
    store.track("101")
    env.acc.set_settings(save_attachments=True, max_attachment_mb=1)
    rows = [msg(i) for i in range(3)]
    for m, fields in zip(rows, [{"kind": "video"}, {"size": 2 << 20}, {"sha1": "wrong"}]):
        m["attachment"] = {"kind": "image", "url": URL, **fields}
    store.capture("101", source(rows))
    get = env.engine.fetch_to_file
    assert store.fetch_attachments("101", get) == dict(saved=0, failed=1, skipped=2, gone=0)
    assert [store.fetch_attachments("101", get)["failed"] for _ in range(3)] == [1, 1, 0]
    assert env.downloads == [(URL, 1 << 20)] * 3
    assert not list(Path(store.tmp).iterdir())


def test_unregister_preserves_log_and_missing_key_is_not_recreated(env, store):
    store.capture("101", source([msg(1)]))
    env.acc.set_registered("orbit-a", False)
    with pytest.raises(PermissionError):
        env.acc.store("orbit-a")
    env.acc.set_registered("orbit-a")
    assert env.acc.store("orbit-a").read_log("101") == [msg(1)]
    key = Path(env.acc.vault.key_path)
    key.rename(env.root / "old.key")
    with pytest.raises(env.vault.KeyMissing, match="saved chats exist"):
        env.store.Accounts(str(env.data)).key_ready()
    assert not key.exists()
