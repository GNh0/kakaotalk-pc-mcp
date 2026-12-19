"""Run from the repository root: python tests/snapshot.py tests/current.json"""
import argparse
import asyncio
import json
from pathlib import Path

from offline import PASSWORD, ROOT, START, offline, user


async def tool_list(server):
    from mcp import types
    try:
        from mcp import Client
    except ImportError:  # SDK 1: same result object used by the list_tools handler
        result = types.ListToolsResult(tools=await server.mcp.list_tools())
    else:
        async with Client(server.mcp) as client:
            result = await client.list_tools()
    return result.model_dump(mode="json", by_alias=True, exclude_none=True)


def scenario(env):
    s = env.server
    results = {}

    def call(step, tool, **args):
        rec = {"tool": tool.__name__, "args": dict(args)}
        results[step] = rec
        if args.get("password"):
            rec["args"]["password"] = "<test-password>"
        try:
            rec["result"] = tool(**args)
        except (RuntimeError, ValueError, OSError) as exc:
            rec["error"] = {"type": type(exc).__name__, "message": str(exc)}
            return None
        return rec["result"]

    user(env)
    env.pid = None
    call("stopped", s.status)
    call("stopped_read", s.list_rooms)
    env.pid = -123
    call("unknown", s.status)
    call("refused", s.read_room, room="101")
    call("refused_sync", s.sync)
    assert not env.scans
    call("register", s.register_account)
    call("empty_label", s.label_account, label="  ")
    call("label", s.label_account, label="  Nova  ")
    call("ready", s.status)
    call("rooms", s.list_rooms)
    call("ambiguous", s.read_room, room="Moon")
    call("unknown_room", s.read_room, room="missing")
    call("read", s.read_room, room="LAB")
    call("latest", s.read_room, room="101", limit=0)
    call("search", s.search_room, room="101", keyword="Orbit", sender="콩")
    call("new", s.new_messages, since=START)
    call("new_room", s.new_messages, since=START + 60, room="Lab")
    call("live", s.download_attachment, room="101", log_id=3)
    call("no_file", s.download_attachment, room="101", log_id=2)

    call("empty", s.sync)
    call("track", s.track, room="Lab")
    call("inactive", s.track, room="103")
    call("sync", s.sync)
    call("sync_again", s.sync, rooms="101,Silent")
    call("demand", s.read_log, room="Dock")
    call("list", s.list_tracked)
    call("before", s.settings)
    call("bad_flag", s.settings, encrypt_logs="maybe")
    call("bad_kind", s.settings, attachment_types="sound")
    call("off", s.settings, save_attachments="off")
    call("answered", s.status)
    call("room_on", s.settings, room="101", account="Nova", save_attachments="on")
    call("room_off", s.settings, room="101", save_attachments="off")
    call("global", s.settings, save_attachments="yes", max_attachment_mb=3,
         attachment_types=["image", "file", "video"])
    call("inherit", s.settings, room="Lab", save_attachments="default")
    call("types", s.settings, attachment_types="file, image")
    call("usage", s.usage)
    call("plain", s.settings, encrypt_logs="off")
    call("plain_copy", s.download_attachment, room="101", log_id=3)
    call("encrypted", s.settings, encrypt_logs="on")

    saved = []
    for key, password in [("key", ""), ("wrapped", PASSWORD)]:
        backup = call("backup_" + key, s.backup_key, save_path=str(env.root), password=password)
        saved.append((key, password, backup["file"]))
    call("already", s.restore_key, path=saved[0][2])
    call("wrong_password", s.restore_key, path=saved[1][2], password="other-test")
    env.pid = None
    call("need_login", s.restore_key, path=saved[0][2])
    env.pid = -123
    for key, password, path in saved:
        # Simulate a fresh install with the copied registry and no DPAPI file.
        Path(s._ACC.vault.key_path).rename(env.root / ("old-" + key))
        s._ACC = env.store.Accounts(str(env.data))
        call("restore_" + key, s.restore_key, path=path, password=password)

    env.pid = None
    call("offline", s.read_log, room="101")
    call("copy", s.download_attachment, room="101", log_id=3)
    call("export", s.export_log, room="101")
    call("filter", s.read_log, room="Lab", keyword="oRbiT", sender="별")
    call("unix", s.read_log, room="Lab", since=str(START), until=str(START + 60))
    call("date", s.read_log, room="Lab", since="2024-04-15", until="2024-04-16", limit=2)
    call("minutes", s.read_log, room="Lab", since="2024-04-15 10:01", until="2024-04-15 10:02")
    call("seconds", s.read_log, room="Lab", since="2024-04-15 10:01:01")
    call("bad_date", s.read_log, room="Lab", since="yesterday")
    call("same_account", s.read_log, room="Moon")

    env.pid = -123
    user(env, "orbit-b")
    call("wrong_account", s.restore_key, path=saved[0][2])
    call("register_b", s.register_account, label="Nova")
    call("track_b", s.track, room="101", auto=False)
    call("ambiguous_account", s.read_log, room="101")
    call("first", s.read_log, room="101", account="nova")
    call("second", s.read_log, room="101", account="(2)")
    call("missing_account", s.read_log, room="101", account="missing")
    call("unregister", s.unregister_account)
    call("hidden", s.list_tracked)
    call("again", s.register_account)
    call("retained", s.read_log, room="101", account="Nova(2)")
    call("untrack", s.untrack, room="101", account="Nova(2)")
    call("untracked", s.list_tracked)
    return results


def normalize(obj, root):
    if isinstance(obj, dict):
        return {k: normalize(v, root) for k, v in obj.items()}
    if isinstance(obj, list):
        return [normalize(v, root) for v in obj]
    if isinstance(obj, str) and str(root) in obj:
        return obj.replace(str(root), "<TEMP>").replace("\\", "/")
    return obj


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    # Windows creates a local socketpair for the asyncio loop before the guard.
    with asyncio.Runner() as runner, offline() as env:
        tools = runner.run(tool_list(env.server))
        obj = {"tools/list": tools, "calls": normalize(scenario(env), env.root)}
        if env.compat:
            print("SDK 2: test-only FastMCP -> MCPServer alias")
    raw = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()
    args.output.write_bytes(raw)
    print("snapshot:", len(raw), "bytes")
    print("tools/list:", len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode()),
          "bytes (compact UTF-8 result)")
    print("skill:", (ROOT / "skill/kakaotalk/SKILL.md").stat().st_size, "bytes")


if __name__ == "__main__":
    main()
