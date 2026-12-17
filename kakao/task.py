"""State of the optional Windows scheduled task that records auto rooms."""
from __future__ import annotations

import re
import subprocess

TASK = "KakaoTalkSync"


def scheduled_capture_on() -> bool:
    """True only if the task exists and is enabled (a disabled task is off)."""
    try:
        r = subprocess.run(["schtasks", "/query", "/tn", TASK, "/xml"],
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return False
    if r.returncode != 0:
        return False
    # The XML only carries <Enabled>false</Enabled> when the task is disabled.
    return not re.search(rb"<Enabled>\s*false\s*</Enabled>", r.stdout, re.I)
