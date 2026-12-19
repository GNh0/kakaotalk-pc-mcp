"""State of the optional Windows scheduled task that records auto rooms."""

import codecs
import subprocess
import xml.etree.ElementTree as ET

TASK = "KakaoTalkSync"


def scheduled_capture_on() -> bool:
    return task_state() is True


def task_state() -> bool | None:
    """Only a confirmed disabled task is False; never refresh an unknown state."""
    try:
        r = subprocess.run(["schtasks", "/query", "/tn", TASK, "/xml"],
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return None
    if r.returncode != 0:
        return None
    raw = r.stdout
    encoding = "utf-8-sig"
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    elif b"\0" in raw[:2]:
        encoding = "utf-16be" if raw[0] == 0 else "utf-16le"
    try:
        task = ET.fromstring(raw.decode(encoding))
    except (UnicodeError, ET.ParseError):
        return None
    if task.tag.split("}")[-1] != "Task":
        return None
    enabled = task.findtext("{*}Settings/{*}Enabled", "true")
    return {"true": True, "1": True, "false": False, "0": False}.get(enabled.strip().lower())
