"""Daily scheduled sync via macOS launchd (a per-user LaunchAgent).

Why launchd and not a timer inside the MCP server: the MCP server only runs
while an MCP client (Claude) is open. launchd runs the job even if Claude is
closed, and if the Mac was asleep at the scheduled time it runs the job on wake.
A run missed entirely loses nothing anyway: the next run fetches everything
after the per-chat cursor.

The job runs `tg-connector sync` (fetch + summarize finished days, never today),
under the same lock as manual syncs, so a manual sync_now at 09:00 is safe.

The plist contains only paths, never secrets: the job reads .env at run time.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import PROJECT_ROOT, Settings

LABEL = "com.tg-mcp-connector.daily-sync"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_path(settings: Settings) -> Path:
    return settings.db_path.parent / "logs" / "daily-sync.log"


def local_run_time(at: time, tz: ZoneInfo, on: date | None = None) -> tuple[time, bool]:
    """Convert SYNC_DAILY_AT (in SUMMARY_TIMEZONE) to the Mac's local time,
    which is what launchd uses. Returns (local time, timezones_differ)."""
    on = on or date.today()
    target = datetime.combine(on, at, tzinfo=tz)
    local = target.astimezone()  # system local timezone
    differ = local.utcoffset() != target.utcoffset()
    return local.time().replace(second=0, microsecond=0), differ


def build_plist(settings: Settings, python: str | None = None) -> dict:
    run_at, _ = local_run_time(settings.sync_daily_at, settings.summary_timezone)
    log = str(log_path(settings))
    return {
        "Label": LABEL,
        # The project's own interpreter: no dependency on PATH or on uv.
        "ProgramArguments": [python or sys.executable, "-m", "tg_connector.cli", "sync"],
        "WorkingDirectory": str(PROJECT_ROOT),
        "StartCalendarInterval": {"Hour": run_at.hour, "Minute": run_at.minute},
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
        "ProcessType": "Background",
    }


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def install(settings: Settings) -> str:
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path(settings)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.parent.chmod(0o700)  # the log can contain chat titles
    data = build_plist(settings)
    # Replace an existing job cleanly (bootout fails harmlessly if not loaded).
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    with path.open("wb") as f:
        plistlib.dump(data, f)
    path.chmod(0o644)
    res = _launchctl("bootstrap", _domain(), str(path))
    if res.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed: {res.stderr.strip() or res.stdout.strip()}")
    t = data["StartCalendarInterval"]
    return f"{t['Hour']:02d}:{t['Minute']:02d} local time"


def uninstall() -> bool:
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    path = plist_path()
    if path.exists():
        path.unlink()
        return True
    return False


def status() -> dict:
    path = plist_path()
    info: dict = {"installed": path.exists(), "plist": str(path), "loaded": False}
    res = _launchctl("print", f"{_domain()}/{LABEL}")
    if res.returncode == 0:
        info["loaded"] = True
        for line in res.stdout.splitlines():
            line = line.strip()
            for key in ("state", "last exit code", "runs"):
                if line.startswith(f"{key} ="):
                    info[key] = line.split("=", 1)[1].strip()
    if path.exists():
        with path.open("rb") as f:
            t = plistlib.load(f).get("StartCalendarInterval", {})
        info["runs_at_local"] = f"{t.get('Hour', 0):02d}:{t.get('Minute', 0):02d}"
    return info


def run_now() -> None:
    """Trigger the installed job immediately (to test it without waiting)."""
    res = _launchctl("kickstart", f"{_domain()}/{LABEL}")
    if res.returncode != 0:
        raise RuntimeError(f"launchctl kickstart failed: {res.stderr.strip()}")
