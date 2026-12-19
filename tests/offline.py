"""Shared test boundary. Do not import application modules outside offline()."""
import ctypes
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
START = int(datetime(2024, 4, 15, 10).timestamp())
FILE = b"paper moon\n"
URL = "https://example.invalid/moon"
PASSWORD = "orbit-test-only"
PAGE, RESERVE = 4096, 80
KEYS = {name: hashlib.sha256(name.encode()).digest()
        for name in ("TalkUserDB", "chatListInfo", "101", "102", "103")}


def forbidden(*args, **kwargs):
    raise AssertionError("real process, system command or network access forbidden")


def dpapi(data, protect):
    if protect:
        return b"TEST:" + data
    if not data.startswith(b"TEST:"):
        raise ValueError("not a test key")
    return data[5:]


@contextmanager
def workspace():
    # In restricted Windows sessions mkdtemp's owner-only ACL can deny the
    # sandbox access. Inherit the worktree ACL for synthetic files instead.
    parent = ROOT / "tests"
    root = parent / ("tmp-" + os.urandom(6).hex())
    root.mkdir()
    try:
        yield root
    finally:
        assert root.resolve().parent == parent.resolve()
        shutil.rmtree(root)


@contextmanager
def offline():
    with workspace() as root, pytest.MonkeyPatch.context() as mp:
        home = root / "home"
        data = root / "data"
        for var, path in {"KAKAOTALK_MCP_DATA": data, "USERPROFILE": home,
                          "HOME": home, "LOCALAPPDATA": home / "local",
                          "APPDATA": home / "roaming", "CODEX_HOME": home / ".codex",
                          "TEMP": root, "TMP": root, "TMPDIR": root}.items():
            mp.setenv(var, str(path))
        home.mkdir()
        mp.setattr(tempfile, "tempdir", str(root))
        mp.syspath_prepend(str(ROOT))
        mp.setattr(subprocess.Popen, "__init__", forbidden)
        commands = Mock(return_value=subprocess.CompletedProcess([], 1, b"", b""))
        mp.setattr(subprocess, "run", commands)
        mp.setattr(os, "system", forbidden)
        mp.setattr(socket.socket, "connect", forbidden)
        mp.setattr(socket, "getaddrinfo", forbidden)

        from kakao import paths, vault
        mp.setattr(paths, "LEGACY", str(root / "legacy"))
        mp.setattr(vault, "_dpapi", dpapi)
        # The engine binds Win32 functions even at import. Never bind a real handle.
        with pytest.MonkeyPatch.context() as imports:
            imports.setattr(ctypes, "windll", Mock(), raising=False)
            from kakao import engine
            if os.name != "nt":
                import fcntl
                imports.setitem(sys.modules, "msvcrt", SimpleNamespace(
                    locking=fcntl.lockf, LK_LOCK=fcntl.LOCK_EX, LK_UNLCK=fcntl.LOCK_UN))
            from kakao import store

        env = SimpleNamespace(root=root, home=home, data=data, mp=mp, commands=commands,
                              paths=paths, engine=engine, store=store, vault=vault,
                              pid=-123, scans=[], downloads=[])

        class Scanner:
            def __init__(self, pid):
                assert pid == -123
                env.scans.append(pid)

            def find_keys(self, targets):
                return {name: KEYS[name] for name, path in targets.items()
                        if name != "103" and Path(path).is_relative_to(home) and name in KEYS}

        def fetch(url, dest_path, max_bytes=200 << 20, timeout=30):
            assert url == URL and Path(dest_path).resolve().is_relative_to(root)
            env.downloads.append((url, max_bytes))
            Path(dest_path).write_bytes(FILE)
            return len(FILE), hashlib.sha1(FILE).hexdigest()

        mp.setattr(engine, "_read_private_rw", forbidden)
        mp.setattr(engine, "find_kakao_pid", lambda: env.pid)
        mp.setattr(engine, "KeyScanner", Scanner)
        mp.setattr(engine, "fetch_to_file", fetch)
        mp.setattr(engine, "download_attachment", forbidden)
        # Re-import entry points: Accounts and host paths are bound at import time.
        for name in ("install", "server", "watcher", "sync_cli"):
            mp.delitem(sys.modules, name, raising=False)
        import install
        env.compat = False
        try:
            import server
        except ModuleNotFoundError as exc:
            if exc.name != "mcp.server.fastmcp":
                raise
            # SDK 2 removed the import path. Keep the real decorator/schema
            # implementation; test the unmodified import separately.
            from mcp.server.mcpserver import MCPServer
            with pytest.MonkeyPatch.context() as compat:
                compat.setitem(sys.modules, exc.name, SimpleNamespace(FastMCP=MCPServer))
                import server
            env.compat = True
        import watcher
        import sync_cli

        assert Path(install.HOME) == home and Path(server._ACC.base) == data
        env.install, env.server, env.watcher, env.cli = install, server, watcher, sync_cli
        env.acc = server._ACC
        try:
            yield env
        finally:
            for name in ("install", "server", "watcher", "sync_cli"):
                sys.modules.pop(name, None)


def image(*tables):
    """Start with an empty page whose b-tree ends before the reserved tail."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA page_size=4096")
        db.execute("VACUUM")
        empty = bytearray(db.serialize())
        empty[20] = RESERVE
        empty[105:107] = struct.pack(">H", PAGE - RESERVE)
        db.deserialize(bytes(empty))
        for table, columns, rows in tables:
            db.execute(f"CREATE TABLE {table} ({columns})")
            args = ",".join("?" for _ in columns.split(","))
            db.executemany(f"INSERT INTO {table} VALUES ({args})", rows)
        db.commit()
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return db.serialize()


def encrypted_pages(raw, key):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    for offset in range(0, len(raw), PAGE):
        page = raw[offset:offset + PAGE]
        prefix = os.urandom(16) if not offset else b""
        iv = os.urandom(16)
        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        # The reader consumes the IV, not the remaining 64 bytes of reserve.
        yield prefix + enc.update(page[len(prefix):-RESERVE]) + enc.finalize() + iv + bytes(64)


def chat_image(rows):
    return image(("chatLogs", "logId, authorId, type, sendAt, message, attachement", rows))


def chat_rows(n):
    return [(i, 8, 1, START + i, ("orbit" if i % 100 == 0 else "moon") + f" {i}", "")
            for i in range(1, n + 1)]


def edb(path, name, raw, updated=None):
    path.write_bytes(b"".join(encrypted_pages(raw, KEYS[name])))
    os.utime(path, (START, START))
    if updated is not None:
        # The reader only needs frame boundaries and big-endian page numbers.
        with Path(str(path) + "-wal").open("wb") as wal:
            wal.write(bytes(32))
            for i, page in enumerate(encrypted_pages(updated, KEYS[name]), 1):
                wal.write(struct.pack(">II16x", i, len(updated) // PAGE if i * PAGE == len(updated) else 0))
                wal.write(page)
        os.utime(str(path) + "-wal", (START, START))


def user(env, account="orbit-a"):
    """Create a logged-in fixture. Room 103 exists but is not readable."""
    folder = Path(env.engine.user_root()) / account
    assert folder.resolve().is_relative_to(env.home)
    chat = folder / "chat_data"
    chat.mkdir(parents=True)
    users = image(("talkUser", "userId, nickName, friendNickName",
                   [(7, "", ""), (8, "Sol", "별콩"), (9, "Clover", "")]),
                  ("Profile", "userId, nickname", [(7, "루미")]))
    rooms = image(("chatMembers", "chatId, userId",
                   [(101, 7), (101, 8), (102, 7), (102, 9)]),
                  ("chatRoomList", "chatId, type, chatRoomTitle, useCustomChatRoomTitle, "
                   "directChatMemberId, lastUpdatedAt",
                   [(101, 1, "Moon Lab", 1, 8, START), (102, 1, "Moon Dock", 1, 9, START),
                    (103, 2, "Silent", 1, None, START)]))
    edb(folder / "TalkUserDB.edb", "TalkUserDB", users)
    edb(chat / "chatListInfo.edb", "chatListInfo", rooms)
    attachment = json.dumps({"url": URL, "name": "moon.txt", "size": len(FILE),
                             "cs": hashlib.sha1(FILE).hexdigest()})
    rows = [(1, 7, 1, START, "orbit " + account, ""),
            (2, 8, 1, START + 60, "ORBIT 달", ""),
            (3, 8, 18, START + 60, "", attachment),
            (4, 42, 1, START + 120, "landing", "")]
    edb(chat / "chatLogs_101.edb", "101", chat_image(rows[:2]), chat_image(rows))
    edb(chat / "chatLogs_102.edb", "102", chat_image([(5, 9, 1, START, "dock", "")]))
    edb(chat / "chatLogs_103.edb", "103", chat_image([]))
    os.utime(chat / "chatLogs_101.edb", (START + 120,) * 2)
    os.utime(chat, (START + (account == "orbit-b"),) * 2)
    assert env.engine.find_user_dir() == str(folder)
    return chat
