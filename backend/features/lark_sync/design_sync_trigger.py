"""Best-effort immediate wake-up for the independently scheduled design sync."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import shutil
import subprocess

from config import settings


logger = logging.getLogger(__name__)


def request_design_sync() -> bool:
    """Start one local sync after a committed catalog update.

    The minute-based scheduled task remains the durability fallback.  A missing local
    sync configuration is normal on development/test hosts and must never make a
    completed review fail.
    """
    if os.name != "nt":
        return False
    root = Path(settings.BASE_DIR).resolve()
    script = root / "scripts" / "design_sync.ps1"
    config = root / "data" / "design-sync" / "config.json"
    executable = shutil.which("pwsh.exe")
    if not executable or not script.is_file() or not config.is_file():
        return False
    try:
        subprocess.Popen(
            [
                executable,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "-Action",
                "Run",
            ],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
        return True
    except OSError:
        logger.exception("无法立即启动设计查询同步，将由每分钟计划任务补同步")
        return False
