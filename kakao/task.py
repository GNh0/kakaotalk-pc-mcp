"""State of the optional Windows scheduled task that records auto rooms."""

import codecs
import subprocess
import xml.etree.ElementTree as ET

TASK = "KakaoTalkSync"


def scheduled_capture_on() -> bool:
    try:
        r = subprocess.run(["schtasks", "/query", "/tn", TASK, "/xml"],
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return False
    if r.returncode != 0:
        return False
    utf16 = r.stdout.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    try:
        task = ET.fromstring(r.stdout.decode("utf-16" if utf16 else "utf-8-sig"))
    except (UnicodeError, ET.ParseError):
        return False
    if task.tag.split("}")[-1] != "Task":
        return False
    enabled = task.findtext("{*}Settings/{*}Enabled", "true")
    return enabled.strip().lower() in ("true", "1")
