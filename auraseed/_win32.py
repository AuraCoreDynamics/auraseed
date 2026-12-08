"""Windows process-creation helpers for windowless background subprocess execution."""

from __future__ import annotations

import os
import subprocess


def windowless_creationflags() -> int:
    """Return CREATE_NO_WINDOW on Windows so child processes do not spawn a console window."""
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0

