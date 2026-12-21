"""State of the optional Windows scheduled task that records auto rooms."""

import codecs
import subprocess
import xml.etree.ElementTree as ET

TASK = "KakaoTalkSync"


def scheduled_capture_on() -> bool:
    return task_state() is True


def _query():
    try:
        r = subprocess.run(["schtasks", "/query", "/tn", TASK, "/xml"],
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return None
    if r.returncode != 0:
        return None
    task = _parse(r.stdout)
    if task is None or task.tag.split("}")[-1] != "Task":
        return None
    return task


def task_action() -> str | None:
    """The task's command and arguments as one string, or None if unknown."""
    task = _query()
    if task is None:
        return None
    return " ".join(task.findtext("{*}Actions/{*}Exec/" + f, "").strip()
                    for f in ("{*}Command", "{*}Arguments"))


def task_state() -> bool | None:
    """Only a confirmed disabled task is False; never refresh an unknown state."""
    task = _query()
    if task is None:
        return None
    enabled = task.findtext("{*}Settings/{*}Enabled", "true")
    return {"true": True, "1": True, "false": False, "0": False}.get(enabled.strip().lower())


def _parse(raw):
    """Piped schtasks output is UTF-16 or, on Korean Windows, often the OEM
    code page (cp949). Undecodable bytes are replaced as a last resort, so a
    path with such bytes may not compare equal and is reported as not matching."""
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        tries = ["utf-16"]
    elif b"\0" in raw[:2]:
        tries = ["utf-16be" if raw[0] == 0 else "utf-16le"]
    else:
        tries = ["utf-8-sig", "oem", "mbcs"]
    for i, enc in enumerate(tries + [tries[0]]):
        try:
            text = raw.decode(enc, "replace" if i == len(tries) else "strict")
            return ET.fromstring(text)
        except (UnicodeError, LookupError, ET.ParseError):
            continue
    return None
