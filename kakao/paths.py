"""Keep chats outside shared program folders: synced drives are unsafe for SQLite WAL."""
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
    """Move legacy data once, by rename on the same drive."""
    target = default_dir()
    if os.path.isdir(LEGACY) and not os.path.exists(target) \
            and os.path.normcase(os.path.abspath(LEGACY)) != os.path.normcase(os.path.abspath(target)):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            os.rename(LEGACY, target)
        except OSError:
            # Cross-drive or open files: keep the original as a backup.
            if not os.path.exists(target):
                shutil.copytree(LEGACY, target)
                os.rename(LEGACY, LEGACY + ".moved-%s" % time.strftime("%Y%m%d%H%M%S"))
    os.makedirs(target, exist_ok=True)
    return target


def legacy_leftovers():
    """A server still running the old code may write here after migration."""
    return LEGACY if os.path.isdir(LEGACY) else None
