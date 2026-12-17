"""Where the tool keeps its data.

Default: %LOCALAPPDATA%\\kakaotalk-pc-mcp — outside the program folder, so the
program folder can sit on the desktop or in a synced folder (SQLite's WAL is
not safe on network or cloud-synced folders) and sharing the program folder
never shares chats. KAKAOTALK_MCP_DATA overrides it.

Older versions kept data in <program folder>\\data; data_dir() moves it once.
"""
from __future__ import annotations

import os
import shutil
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEGACY = os.path.join(PROJECT, "data")


def default_dir():
    env = os.environ.get("KAKAOTALK_MCP_DATA")
    if env:
        return env
    base = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(base, "kakaotalk-pc-mcp")


def data_dir():
    """The data folder, created if needed. Moves an older version's
    <program folder>\\data here the first time (same drive: one rename)."""
    target = default_dir()
    if os.path.isdir(LEGACY) and not os.path.exists(target) \
            and os.path.normcase(os.path.abspath(LEGACY)) != os.path.normcase(os.path.abspath(target)):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            os.rename(LEGACY, target)
        except OSError:
            # another drive, or a file still open: copy, then keep the
            # original as a marked backup instead of deleting it
            if not os.path.exists(target):
                shutil.copytree(LEGACY, target)
                os.rename(LEGACY, LEGACY + ".moved-%s" % time.strftime("%Y%m%d%H%M%S"))
    os.makedirs(target, exist_ok=True)
    return target


def legacy_leftovers():
    """Data an older, still-running server wrote to the old folder after the
    move (its process keeps the old code until the AI app restarts)."""
    return LEGACY if os.path.isdir(LEGACY) else None
