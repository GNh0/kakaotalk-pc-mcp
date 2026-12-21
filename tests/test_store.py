import base64
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from threading import Barrier

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from offline import FILE, KEYS, START, URL, chat_image, dpapi, edb, user


def msg(i, ts=None):
    return dict(log_id=i, sent_at=ts or START + i, text=f"row {i}", author="Clover", type=1)


def source(rows):
    def fetch(since, limit, oldest_first):
        if isinstance(since, tuple):
            pool = [m for m in rows if (m["sent_at"], m["log_id"]) > since]
        else:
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


def test_capture_dense_second_cannot_block_newer_rows(store):
    rows = [msg(1)]
    store.capture("101", source(rows))
    rows.extend(msg(i, START + 2) for i in range(2, 1005))
    rows.append(msg(1005))
    assert store.capture("101", source(rows)) == rows[1:]
    assert not store.capture("101", source(rows))
    assert store.log_count("101") == len(rows)


def test_retry_mirrors_committed_page(env, store):
    env.acc.set_encryption(False)
    store.capture("101", source([msg(1)]))
    rows = [msg(2), msg(3)]

    def fetch(since, *_):
        if isinstance(since, tuple):
            raise OSError("second page")
        return rows

    with pytest.raises(OSError, match="second page"):
        store.capture("101", fetch, page=2)
    assert store.capture("101", source(rows)) == []
    path, = Path(store.readable).rglob("*.jsonl")
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == [msg(1), *rows]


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
        raw, = db.execute("SELECT raw FROM quarantine").fetchone()
        assert store.vault.open(raw, b"quarantine") == b"broken"
    archive, = Path(store.base).glob("legacy-*/101.jsonl.enc")
    assert store.vault.open(archive.read_bytes(), b"legacy") == original
    os.utime(archive.parent, (START, START))
    store.import_legacy()
    assert not archive.parent.exists()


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


def test_dense_engine_pages(env, store):
    user(env)
    fetch = env.engine.KakaoSession().fetcher("101")
    store.capture("101", fetch)
    assert [m["log_id"] for m in store.capture("102", fetch, page=2)] == [3, 4]
    store.capture("103", source([msg(0, START)]))
    assert [m["log_id"] for m in store.capture("103", fetch, page=1)] == [1, 2, 3, 4]


def test_folder_race(env):
    env.acc.set_registered("orbit-a")
    lock = env.store._locked
    other = env.store.Accounts(str(env.data))
    paths = []

    @contextmanager
    def interleave(path):
        # Let another opener win just before the first gets the registry lock.
        env.mp.setattr(env.store, "_locked", lock)
        paths.append(other.store("orbit-a").base)
        with lock(path):
            yield

    env.mp.setattr(env.store, "_locked", interleave)
    assert env.acc.store("orbit-a").base == paths[0] == other.store("orbit-a").base


def test_quarantine_conversion(env, store):
    env.acc.set_encryption(False)
    logs = env.root / "old/logs"
    logs.mkdir(parents=True)
    (logs / "101.jsonl").write_bytes(b"old broken line")
    store.import_legacy(logs.parent)
    pack = store._pack
    env.mp.setattr(store, "_pack", lambda obj, fmt, aad:
                   b"damaged" if aad.startswith(b"msg|") else pack(obj, fmt, aad))
    store.capture("101", source([msg(1)]))
    env.acc.set_encryption(True)
    store.converge()
    with store._db() as db:
        blobs = db.execute("SELECT raw FROM quarantine ORDER BY id")
        assert [store.vault.open(raw, b"quarantine") for raw, in blobs] == [
            b"old broken line", b"damaged"]


def test_no_decrypted_temp(env):
    db = env.root / "moon.edb"
    raw = bytearray(chat_image([]))
    raw[18:20] = b"\x02\x02"  # WAL database
    edb(db, "101", raw)
    with env.engine.open_decrypted(str(db), KEYS["101"]) as con:
        assert not list(env.root.glob("kktmp_*"))
        assert con.execute("SELECT * FROM chatLogs").fetchall() == []


def saved_file(env, store):
    m = dict(msg(1), attachment={"kind": "file", "url": URL, "name": "luna.txt"})
    store.set_room_attachments("101", True)
    store.capture("101", source([m]))
    assert store.fetch_attachments("101", env.engine.fetch_to_file)["saved"] == 1
    return m


@pytest.mark.parametrize("fail", [False, True])
def test_competing_attachment(env, store, fail):
    m = dict(msg(1), attachment={"kind": "file", "url": URL})
    store.set_room_attachments("101", True)
    store.capture("101", source([m]))

    def late(*args):
        store.fetch_attachments("101", env.engine.fetch_to_file)
        if fail:
            raise OSError("late failure")
        return env.engine.fetch_to_file(*args)

    store.fetch_attachments("101", late)
    assert store.read_log("101")[0]["attachment"]["saved"]
    assert len([p for p in Path(store.files).rglob("*") if p.is_file()]) == 1
    assert not list(Path(store.tmp).iterdir())


def test_export_cleanup(env, store):
    m = saved_file(env, store)
    dest = env.root / "export"

    def fail(src, out, aad):
        out.write(b"partial")
        raise OSError("interrupted")

    env.mp.setattr(store.vault, "open_file", fail)
    with pytest.raises(OSError, match="interrupted"):
        store.export_attachment("101", m, dest)
    assert not list(dest.iterdir())


@pytest.mark.parametrize("on", [True, False])
def test_user_files(env, store, on):
    store.capture("101", source([msg(1)]))
    if on:
        env.acc.set_encryption(False)
    folder = Path(store._room_dir("101", "101"))
    extra = [folder / "notes.jsonl", folder / "2023-03.jsonl", folder / "moon.txt"]
    for path in extra:
        path.write_bytes(FILE)
    result = env.server.settings(encrypt_logs=str(on))
    assert all(path.read_bytes() == FILE for path in extra)
    assert all(any(f.endswith(p.name) for f in result["files_kept"]) for p in extra)
    assert (folder / "2024-04.jsonl").exists() != on


@pytest.mark.parametrize("first", ["capture", "encrypt", "reopen"])
def test_released_mirrors(env, store, first):
    env.acc.set_encryption(False)
    rows = [msg(1, START - 31 * 86400), dict(msg(2), text="달"), msg(3)]
    # Released stores saved the watermark but no per-file records.
    store._write_batch("101", rows)
    with store._db(write=True) as con:
        store._put_room(con, "101", mirrored=len(rows))
    folder = Path(store._room_dir("101", "101"))
    march, april = folder / "2024-03.jsonl", folder / "2024-04.jsonl"
    edited = json.dumps(dict(rows[0], text="row X")) + "\n"
    march.write_text(edited, encoding="utf-8")
    april.write_text("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in rows[1:]),
                     encoding="utf-8")

    if first == "capture":
        store._write_batch("101", [msg(4)])  # committed but not mirrored yet
        upgraded = env.acc.store("orbit-a")
        upgraded.capture("101", source([msg(5)]))
        assert not (folder / "2024-04 (2).jsonl").exists()
        assert [json.loads(line) for line in april.read_bytes().splitlines()] == [
            *rows[1:], msg(4), msg(5)]
    elif first == "reopen":
        env.acc.store("orbit-a")
        # A rejected file stays unmanaged even if later restored byte for byte.
        edited = json.dumps(rows[0]) + "\n"
        march.write_text(edited, encoding="utf-8")
    result = env.server.settings(encrypt_logs="on")
    assert not april.exists()
    assert march.read_text(encoding="utf-8") == edited
    assert result["files_kept"] == [str(march)]


@pytest.mark.parametrize("name, order, newline", [
    ("2024-04", [1, 0], os.linesep.encode()),
    ("2024-03", [0], os.linesep.encode()),
    ("2024-04", [1], os.linesep.encode()),
    ("2024-04", [0, 1], b"\n"),
    ("2024-04", [0, 1], b"\r\n"),
    ("2024-04", [0], b""),
    ("part", [0, None, 1], b"\r\n"),
])
def test_released_jsonl(env, store, name, order, newline):
    env.acc.set_encryption(False)
    rows = [msg(1, int(datetime(2024, 4, 1, 0, 10).timestamp())), msg(2)]
    store._write_batch("101", rows)
    with store._db(write=True) as con:
        store._put_room(con, "101", mirrored=len(rows))
    folder = Path(store.readable) / "Old_101"
    folder.mkdir(parents=True)
    path = folder / (name + ".jsonl")
    lines = [json.dumps(m).encode() for m in rows]
    data = b"".join((lines[i] if i is not None else b"") + newline for i in order)
    path.write_bytes(data)
    store._write_batch("102", [msg(3)])
    foreign = folder / "2024-05.jsonl"
    mixed = data + json.dumps(msg(3)).encode() + b"\n"
    foreign.write_bytes(mixed)

    upgraded = env.acc.store("orbit-a")
    if name == "part":
        # Released versions wrote <YYYY-MM>.jsonl only: any other name is the user's.
        assert upgraded.room_info("101")["mirrors"] == {}
        result = env.server.settings(encrypt_logs="on")
        assert path.read_bytes() == data and foreign.read_bytes() == mixed
        assert sorted(result["files_kept"]) == sorted([str(path), str(foreign)])
        return
    assert upgraded.room_info("101")["mirrors"] == {
        name: [path.name, len(data), hashlib.sha256(data).hexdigest()]}
    if name == "2024-04":
        upgraded.capture("101", source([msg(4)]))
        assert [json.loads(line) for line in path.read_bytes().splitlines()] == [
            *(rows[i] for i in order), msg(4)]
    result = env.server.settings(encrypt_logs="on")
    assert not path.exists() and foreign.read_bytes() == mixed
    assert result["files_kept"] == [str(foreign)]


@pytest.mark.parametrize("edited", [False, True])
def test_released_attachment(env, store, edited):
    env.acc.set_encryption(False)
    m = dict(msg(1), attachment={"kind": "file", "url": URL, "name": "luna.txt"})
    store.set_room_attachments("101", True)
    store._write_batch("101", [m])
    with store._db(write=True) as con:
        store._put_room(con, "101", mirrored=1)
    store.fetch_attachments("101", env.engine.fetch_to_file)
    folder = Path(store._room_dir("101", "101"))
    (folder / "2024-04.jsonl").write_text(json.dumps(m) + "\n", encoding="utf-8")
    path = folder / "attachments/2024-04-15_1000_luna.txt"
    assert path.read_bytes() == FILE
    if edited:
        path.write_bytes(b"x" * len(FILE))
    result = env.server.settings(encrypt_logs="on")
    assert result["attachments_unconverted"] == int(edited)
    if edited:
        assert path.read_bytes() == b"x" * len(FILE) and result["files_kept"] == [str(path)]
    else:
        assert not folder.exists()
        out, = store.export_attachment("101", m, env.root / "export")
        assert Path(out).read_bytes() == FILE


def test_same_month_user_file(env, store):
    store.capture("101", source([msg(1)]))
    path = Path(store._room_dir("101", "101")) / "2024-04.jsonl"
    path.write_bytes(FILE)
    env.acc.set_encryption(False)
    store.capture("101", source([msg(2)]))
    env.acc.set_encryption(True)
    assert path.read_bytes() == FILE


@pytest.mark.parametrize("keep_first", [True, False])
def test_mirror_redirect(env, store, keep_first):
    env.acc.set_encryption(False)
    store.capture("101", source([msg(1)]))
    path, = Path(store.readable).rglob("*.jsonl")
    changed = (path.read_bytes() if keep_first else b"") + FILE
    path.write_bytes(changed)
    store.capture("101", source([msg(2)]))
    assert path.read_bytes() == changed
    new = path.with_name("2024-04 (2).jsonl")
    assert new.exists()
    assert str(path) in store.files_kept and store.mirror_redirects == [str(new)]
    env.acc.store("orbit-a").capture("101", source([msg(3)]))
    assert [json.loads(line) for line in new.read_bytes().splitlines()] == [msg(2), msg(3)]
    assert str(path) in env.server.settings(encrypt_logs="on")["files_kept"]
    assert path.read_bytes() == changed and not new.exists()


def test_mirror_retry_after_write_failure(env, store):
    store.capture("101", source([msg(1)]))
    path = Path(store._room_dir("101", "101")) / "2024-04.jsonl"
    path.write_bytes(FILE)

    def blocked(*args):
        raise PermissionError

    with env.mp.context() as mp:
        mp.setattr(os, "rename", blocked)
        env.server.settings(encrypt_logs="off")
    assert store.room_info("101")["mirrored"] == 0
    result = env.server.settings(encrypt_logs="off")
    new = path.with_name("2024-04 (2).jsonl")
    assert result["mirror_redirects"] == [str(new)]
    assert result["files_kept"] == [str(path)] and path.read_bytes() == FILE
    assert json.loads(new.read_bytes()) == msg(1)
    assert store.room_info("101")["mirrored"] > 0


def test_retry_second_month(env, store):
    rows = [msg(1), msg(2, START + 30 * 86400)]
    store.capture("101", source(rows))
    write = env.store.Store._write_month

    def fail(st, folder, month, *args):
        if month == "2024-05":
            raise OSError("second month")
        return write(st, folder, month, *args)

    with env.mp.context() as mp:
        mp.setattr(env.store.Store, "_write_month", fail)
        env.acc.set_encryption(False)
    folder = Path(store.readable)
    first, = folder.rglob("*.jsonl")
    assert first.name == "2024-04.jsonl"
    before = first.stat()
    env.acc.set_encryption(False)
    assert os.path.samestat(before, first.stat())
    assert [json.loads(p.read_bytes()) for p in sorted(folder.rglob("*.jsonl"))] == rows


def locked_mirror(env, store):
    store.capture("101", source([msg(1)]))
    env.acc.set_encryption(False)
    path, = Path(store.readable).rglob("*.jsonl")
    remove = os.remove

    def locked(p):
        if Path(p).parent == path.parent:  # also block deletion after rename
            raise PermissionError
        remove(p)

    with env.mp.context() as mp:
        mp.setattr(os, "remove", locked)
        assert str(path) in env.server.settings(encrypt_logs="on")["files_kept"]
    return path


def test_rebuild_locked_mirror(env, store):
    path = locked_mirror(env, store)
    store.capture("101", source([msg(2)]))
    env.acc.set_encryption(False)
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == [msg(1), msg(2)]


@pytest.mark.parametrize("restart", [True, False])
def test_retry_locked_mirror(env, store, restart):
    path = locked_mirror(env, store)
    if restart:
        env.acc.store("orbit-a")
    else:
        assert env.server.settings(encrypt_logs="on")["rooms_converted"] == 0
    assert not path.exists()


def test_keep_both_saves_on_retry(env, store):
    path = locked_mirror(env, store)
    path.write_bytes(b"first edit")
    rename = os.rename

    def save_again(src, dest):
        rename(src, dest)
        if Path(src) == path:
            path.write_bytes(b"second edit")

    env.mp.setattr(os, "rename", save_again)
    kept = env.server.settings(encrypt_logs="on")["files_kept"]
    assert path.read_bytes() == b"second edit"
    assert sorted(Path(p).read_bytes() for p in kept) == [b"first edit", b"second edit"]


@pytest.mark.parametrize("operation", ["delete", "rebuild", "attachment"])
def test_save_at_last_rename(env, store, operation):
    if operation == "rebuild":
        path = locked_mirror(env, store)
        store.capture("101", source([msg(2)]))
    else:
        env.acc.set_encryption(False)
        if operation == "attachment":
            saved_file(env, store)
            path, = Path(store.readable).rglob("*luna.txt")
        else:
            store.capture("101", source([msg(1)]))
            path, = Path(store.readable).rglob("*.jsonl")
    remove, rename, replace = os.remove, os.rename, os.replace

    def save(p, action, *args):
        if Path(p) == path:
            path.write_bytes(b"user edit")
        return action(*args)

    with env.mp.context() as mp:
        mp.setattr(os, "remove", lambda p: save(p, remove, p))
        mp.setattr(os, "replace", lambda a, b: save(b, replace, a, b))
        mp.setattr(os, "rename", lambda a, b: save(a, rename, a, b))
        result = env.server.settings(encrypt_logs=str(operation != "rebuild"))
    assert path.read_bytes() == b"user edit"
    assert str(path) in result["files_kept"]


@pytest.mark.parametrize("on", [True, False])
def test_replaced_during_move(env, store, on):
    saved_file(env, store)
    if on:
        env.acc.set_encryption(False)
        path, = Path(store.readable).rglob("*luna.txt")
    else:
        path, = (p for p in Path(store.files).rglob("*") if p.is_file())
    move = env.store.Store._record_move
    before = path.stat()
    changed = b"x" * before.st_size

    def replace(*args):
        result = move(*args)
        path.write_bytes(changed)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        return result

    env.mp.setattr(env.store.Store, "_record_move", replace)
    result = env.server.settings(encrypt_logs=str(on))
    assert path.exists() and path.read_bytes() == changed
    assert str(path) in result["files_kept"]


def test_registered_conversion_only(env, store):
    env.acc.set_encryption(False)
    store.capture("101", source([msg(1)]))
    env.acc.set_registered("orbit-b")
    env.acc.set_label("orbit-b", "Frost")
    other = env.acc.store("orbit-b")
    other.track("102", "Snow")
    other.capture("102", source([msg(2)]))
    path, = Path(other.readable).rglob("*.jsonl")
    (path.parent / "ice.txt").write_bytes(FILE)
    env.acc.set_registered("orbit-b", False)
    result = env.server.settings(encrypt_logs="on")
    assert path.exists() and result["rooms_converted"] == 1
    assert result["other_accounts_unconverted"] == 1
    assert not any(s in str(result) for s in ("Frost", "Snow", "ice.txt", "orbit-b"))


@pytest.mark.parametrize("missing", [True, False])
def test_legacy_key_required(env, missing):
    key = Path(env.acc.vault.key_path)
    if not missing:
        env.acc.key_ready()
    path = env.data / "accounts/orbit-a/logs/101.jsonl"
    path.parent.mkdir(parents=True)
    nonce = os.urandom(12)
    ct = AESGCM(os.urandom(32)).encrypt(nonce, json.dumps(msg(1)).encode(), None)
    original = b"E1:" + base64.b64encode(nonce + ct)
    path.write_bytes(original)
    with pytest.raises(env.vault.KeyMissing, match="restore_key"):
        env.acc.ensure_settings()
        env.acc.set_registered("orbit-a")
        env.acc.store("orbit-a")
    assert key.exists() != missing
    saved, = env.data.glob("accounts/*/logs/101.jsonl")
    assert saved.read_bytes() == original


@pytest.mark.parametrize("existing", ["missing", "wrong", "startup"])
def test_restore_legacy_only(env, existing):
    key = Path(env.acc.vault.key_path)
    master, nonce = os.urandom(32), os.urandom(12)
    ct = AESGCM(master).encrypt(nonce, json.dumps(msg(1)).encode(), None)
    logs = env.data / "accounts/orbit-a/logs"
    logs.mkdir(parents=True)
    (logs / "101.jsonl").write_bytes(b"E1:broken\nE1:" + base64.b64encode(nonce + ct))
    if existing == "missing":
        with pytest.raises(env.vault.KeyMissing):
            env.acc.restore_key(os.urandom(32))
        assert not key.exists()
    else:
        key.write_bytes(dpapi(os.urandom(32), True))
        if existing == "startup":
            with pytest.raises(env.vault.KeyMissing):
                env.acc.ensure_settings()
                env.acc.set_registered("orbit-a")
                env.acc.store("orbit-a")
    env.acc.restore_key(master)
    with pytest.raises(FileExistsError):
        env.acc.restore_key(os.urandom(32))
    env.acc.set_registered("orbit-a")
    assert env.acc.store("orbit-a").read_log("101") == [msg(1)]


def test_repeat_encryption_request(env, store):
    store.capture("101", source([msg(1)]))
    env.acc.set_encryption(False)
    path, = Path(store.readable).rglob("*.jsonl")
    extra = path.parent / "notes.txt"
    extra.write_bytes(FILE)
    env.acc.set_settings(encrypt_logs=True)  # interrupted before opening the stores
    for count in (1, 0):
        result = env.server.settings(encrypt_logs="on")
        assert result["rooms_converted"] == count and not path.exists()
        assert result["files_kept"] == [str(extra)]


@pytest.mark.parametrize("expired", [False, True])
def test_plain_legacy_kept(env, store, expired):
    env.acc.set_encryption(False)
    logs = Path(store.base) / "logs"
    logs.mkdir()
    original = json.dumps(msg(1)).encode()
    (logs / "101.jsonl").write_bytes(original)
    store.import_legacy()
    path, = Path(store.base).glob("legacy-*/101.jsonl")
    if expired:
        os.utime(path.parent, (START, START))
    result = env.server.settings(encrypt_logs="on")
    assert path.read_bytes() == original
    assert str(path) in result["files_kept"]


def test_replaced_attachment(env, store):
    saved_file(env, store)
    env.acc.set_encryption(False)
    path, = Path(store.readable).rglob("*luna.txt")
    path.write_bytes(b"private")
    result = env.server.settings(encrypt_logs="on")
    assert path.read_bytes() == b"private"
    assert result["attachments_unconverted"] == 1
    assert str(path) in result["files_kept"]


@pytest.mark.parametrize("missing", [False, True])
def test_conversion_pending(env, store, missing):
    saved_file(env, store)
    path, = (p for p in Path(store.files).rglob("*") if p.is_file())
    if missing:
        path.rename(env.root / "missing")
    else:
        path.write_bytes(b"damaged")
    result = env.server.settings(encrypt_logs="off")
    assert result["attachments_unconverted"] == store.usage()["attachments_unconverted"] == 1


@pytest.mark.parametrize("encrypted", [True, False])
def test_recover_wrong_key(env, store, encrypted):
    store.capture("101", source([msg(1)]))
    if not encrypted:
        env.acc.set_encryption(False)
    path = env.root / "luna.ktrk"
    path.write_bytes(store.vault.export_recovery())
    wrong = env.vault.Vault(str(env.root / "other")).create()
    bad = env.root / "bad.ktrk"
    bad.write_bytes(wrong.export_recovery())
    key = Path(store.vault.key_path)
    invalid = dpapi(os.urandom(32), True)
    key.write_bytes(invalid)
    s = env.server
    s._ACC = env.store.Accounts(str(env.data))
    with pytest.raises((ValueError, FileExistsError, env.vault.KeyMissing)):
        s.restore_key(str(bad))
    assert key.read_bytes() == invalid
    assert s.restore_key(str(path))["restored"]
    assert s._ACC.store("orbit-a").read_log("101") == [msg(1)]
    with pytest.raises(FileExistsError):
        s.restore_key(str(bad))


def test_unnamed_account_keys(env):
    """Unnamed accounts keep the released short label, the same one other tools show."""
    env.acc.set_registered("aurora-orbit-7")
    st = env.acc.store("aurora-orbit-7")
    st.track("101", "Moon")
    st.capture("101", source([dict(msg(1), attachment={"kind": "file", "url": URL})]))
    accounts = env.server.usage()["accounts"]
    saved = env.server.settings(save_attachments="on")["attachments_saved_now"]
    label = env.acc.label("aurora-orbit-7")
    assert label == "계정-aurora" and list(accounts) == [label]
    assert list(saved) == [label + " / Moon"]
    assert "aurora-orbit-7" not in json.dumps([accounts, saved], ensure_ascii=False)


def test_account_name_roundtrip(env):
    for i, label in enumerate(("Luna", "Luna", "Luna(2)", "luna")):
        key = f"orbit-{i}"
        env.acc.set_registered(key)
        env.acc.set_label(key, label)
        env.acc.store(key).track("101", "Moon")
    labels = list(env.server.usage()["accounts"])
    assert env.server._account_keys("Luna(2)") == ["orbit-1"]
    assert env.server._account_keys("Luna(2) (2)") == ["orbit-2"]
    assert [env.server._account_keys(label) for label in labels] == [[f"orbit-{i}"] for i in range(4)]
    assert [r["account"] for r in env.server.list_tracked()] == labels
    for label in labels:
        assert env.server.read_log("101", account=label)["account"] == label


def test_released_statistics(env, store):
    env.acc.set_label("orbit-a", "Luna")
    store.track("101", "Moon")
    store.capture("101", source([dict(msg(1), attachment={"kind": "file", "url": URL})]))
    stats = env.server.usage()["accounts"]["Luna"]
    assert set(stats) == {"database_bytes", "encrypted_files_bytes", "readable_bytes",
                          "attachments_by_kind_year", "attachments_skipped", "rooms", "saved_rooms"}
    assert stats["rooms"] == {"Moon": {"messages": 1, "attachment_bytes": 0}}
    saved = env.server.settings(save_attachments="on")["attachments_saved_now"]
    assert saved == {"Luna / Moon": dict(saved=1, skipped=0, gone=0, failed=0)}


def test_duplicate_names(env, store):
    for key, label in [("orbit-a", "Luna"), ("orbit-b", "Luna"), ("orbit-c", "Luna(2)")]:
        env.acc.set_registered(key)
        env.acc.set_label(key, label)
        st = env.acc.store(key)
        for room in ("101", "102"):
            st.track(room, "Moon")
            st.capture(room, source([dict(msg(1), attachment={"kind": "file", "url": URL})]))
    accounts = env.server.usage()["accounts"]
    assert list(accounts) == ["Luna", "Luna(2)", "Luna(2) (2)"]
    rooms = accounts["Luna"]["rooms"]
    assert list(rooms) == ["Moon", "Moon (2)"]
    assert rooms["Moon"] == rooms["Moon (2)"] == {"messages": 1, "attachment_bytes": 0}
    saved = env.server.settings(save_attachments="on")["attachments_saved_now"]
    assert list(saved) == ["Luna / Moon", "Luna / Moon (2)", "Luna(2) / Moon",
                           "Luna(2) / Moon (2)", "Luna(2) (2) / Moon", "Luna(2) (2) / Moon (2)"]
    assert all(sum(stats.values()) == 1 for stats in saved.values())


def test_wider_policy(env, store):
    env.acc.set_settings(save_attachments=True, max_attachment_mb=1)
    rows = [dict(msg(1), attachment={"kind": "video", "url": URL + "/video"}),
            dict(msg(2), attachment={"kind": "file", "url": URL, "size": 2 << 20}),
            dict(msg(3), attachment={"kind": "image", "url": URL})]
    store.capture("101", source(rows))

    def get(url, path, limit):
        if url.endswith("/video"):
            return env.engine.fetch_to_file(URL, path, limit)
        if limit < 2 << 20:
            raise ValueError("attachment larger than 1 MB")
        Path(path).write_bytes(bytes(2 << 20))
        return 2 << 20, "test"

    assert store.fetch_attachments("101", get)["skipped"] == 3
    assert not any(store.fetch_attachments("101", get).values())
    env.acc.set_settings(attachment_types=["image", "file", "video"])
    assert store.fetch_attachments("101", get, limit=1)["saved"] == 1
    env.acc.set_settings(max_attachment_mb=2)
    assert store.fetch_attachments("101", get)["saved"] == 2


def test_watch_skips_damaged_row(store):
    store.capture("101", source([msg(1)]))
    assert store.watch_pending(None) == {}          # first sight starts at the tail
    store.capture("101", source([msg(1), msg(2), msg(3)]))
    with store._db(write=True) as con:
        con.execute("UPDATE messages SET body=x'00' WHERE rowid=(SELECT MAX(rowid) - 1 "
                    "FROM messages)")
    rows = store.watch_pending(None)["101"]
    assert [m and m["log_id"] for _, m in rows] == [None, 3]
    store.mark_delivered("101", rows[-1][0])
    assert store.watch_pending(None) == {}


def test_delivered_never_moves_back(store):
    store.capture("101", source([msg(1), msg(2)]))
    store.watch_pending(None)
    store.capture("101", source([msg(1), msg(2), msg(3), msg(4)]))
    rows = store.watch_pending(None)["101"]
    store.mark_delivered("101", rows[-1][0])
    store.mark_delivered("101", rows[0][0])        # a slower watcher finishing late
    assert store.watch_pending(None) == {}


def test_room_saved_elsewhere_starts_at_tail(store):
    store.capture("101", source([msg(1)]))
    store.watch_pending(None)
    store.capture("102", source([msg(i) for i in range(10, 20)]))   # e.g. read_log on demand
    assert store.watch_pending(None) == {}
    store.capture("102", source([msg(i) for i in range(10, 21)]))
    assert [m["log_id"] for _, m in store.watch_pending(None)["102"]] == [20]


def test_resumed_auto_starts_at_tail(store):
    store.track("101", "Moon", auto=True)
    store.capture("101", source([msg(1)]))
    store.watch_pending({"101"})
    store.track("101", "Moon", auto=False)
    store.capture("101", source([msg(1), msg(2), msg(3)]))      # saved while not auto
    store.track("101", "Moon", auto=True)
    assert store.watch_pending({"101"}) == {}


def test_encrypting_leaves_no_plain_text_in_the_file(env, store):
    env.acc.set_encryption(False)
    secret = "plain-orbit-secret"
    rows = [dict(msg(i), text="%s %d" % (secret, i)) for i in range(300)]
    store.capture("101", source(rows))
    env.acc.set_encryption(True)
    raw = b"".join(p.read_bytes() for p in Path(store.base).glob("store.db*"))
    assert secret.encode() not in raw
    assert [m["text"] for m in env.acc.store("orbit-a").read_log("101", limit=1000)] == \
        [m["text"] for m in rows]


def test_opposite_switches_do_not_interleave(env, store):
    """A switch that read its target first must not finish after the opposite one."""
    store.capture("101", source([msg(1), msg(2)]))
    store.track("101", "Moon")
    started, release = Barrier(2), Barrier(2)
    real = env.store.Store._convert_room

    def slow(self, rid, target):
        if target == env.store.PLAIN:
            started.wait(5)
            release.wait(5)
        return real(self, rid, target)

    env.mp.setattr(env.store.Store, "_convert_room", slow)
    with ThreadPoolExecutor(2) as pool:
        to_plain = pool.submit(env.acc.set_encryption, False)
        started.wait(5)
        to_enc = pool.submit(env.acc.set_encryption, True)
        wait([to_enc], timeout=2)          # unguarded, the opposite switch finishes first
        release.wait(5)
        to_plain.result(10)
        to_enc.result(10)
    assert env.acc.settings()["encrypt_logs"] is True
    with store._db() as con:
        assert {f for f, in con.execute("SELECT fmt FROM messages")} == {env.store.ENC}
        assert {f for f, in con.execute("SELECT fmt FROM rooms")} == {env.store.ENC}


def _plain_bytes(store, needle):
    return needle.encode() in b"".join(p.read_bytes() for p in Path(store.base).glob("store.db*"))


@pytest.mark.parametrize("rooms_too", [True, False])
def test_scrub_covers_sealed_quarantine(env, store, rooms_too):
    if rooms_too:
        env.acc.set_encryption(False)
    store.capture("101", source([msg(1)]))
    with store._db(write=True) as con:     # e.g. left plain by an interrupted older version
        con.execute("INSERT INTO quarantine(source, raw, at) VALUES('x', ?, 0)",
                    (b"quarantined-plain-orbit " * 400,))   # spills to overflow pages
    if rooms_too:
        env.acc.set_encryption(True)
    else:
        env.acc.store("orbit-a")           # only the quarantine row needs sealing
    assert not _plain_bytes(store, "quarantined-plain-orbit")


def test_scrub_flag_commits_with_the_rows(env, store):
    """A kill right after the last room converts must still scrub on the next open."""
    env.acc.set_encryption(False)
    store.capture("101", source([dict(msg(i), text="kill-window-orbit %d" % i) for i in range(50)]))
    env.mp.setattr(env.store.Store, "_scrub", lambda self: None)
    env.acc.set_encryption(True)
    env.mp.undo()
    with store._db() as con:
        assert con.execute("SELECT v FROM meta WHERE k='scrub'").fetchone() == ("1",)
    env.acc.store("orbit-a")
    assert not _plain_bytes(store, "kill-window-orbit")


def test_scrub_waits_for_a_complete_checkpoint(env, store):
    env.acc.set_encryption(False)
    store.capture("101", source([dict(msg(i), text="busy-reader-orbit %d" % i) for i in range(50)]))
    reader = store._connect()
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM messages").fetchone()
        env.acc.set_encryption(True)
        with store._db() as con:
            assert con.execute("SELECT v FROM meta WHERE k='scrub'").fetchone() == ("2",)
    finally:
        reader.close()
    env.acc.store("orbit-a")
    with store._db() as con:
        assert not con.execute("SELECT 1 FROM meta WHERE k='scrub'").fetchone()
    assert not _plain_bytes(store, "busy-reader-orbit")


def test_open_does_not_wait_for_another_switch(env, store):
    import msvcrt
    store.capture("101", source([msg(1)]))
    with open(env.acc._convert, "a+") as f:          # held as if by another process
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            assert env.acc.store("orbit-a").read_log("101") == [msg(1)]
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def test_empty_auto_room_first_capture_is_history(store):
    """Tracked before anything is saved: old messages in the first capture are not new."""
    import time
    store.track("101", "Moon", auto=True)
    assert store.watch_pending({"101"}) == {}
    store.capture("101", source([msg(i) for i in range(10)]))        # dated 2024
    assert store.watch_pending({"101"}) == {}
    now = int(time.time())
    store.capture("101", source([msg(i) for i in range(10)] + [msg(10, now)]))
    assert [m["log_id"] for _, m in store.watch_pending({"101"})["101"]] == [10]
