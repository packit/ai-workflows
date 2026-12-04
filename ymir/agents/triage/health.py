"""Detect a stalled triage controller from its heartbeat file."""

import time
from pathlib import Path

HEARTBEAT_INTERVAL_SECONDS = 5
MAX_HEARTBEAT_AGE_SECONDS = 30


def controller_heartbeat_path() -> Path:
    return Path.home() / ".ymir-triage-controller-ready"


def heartbeat_is_fresh(path: Path) -> bool:
    try:
        modified = path.stat().st_mtime
    except FileNotFoundError:
        return False
    return time.time() - modified <= MAX_HEARTBEAT_AGE_SECONDS


if __name__ == "__main__":
    raise SystemExit(0 if heartbeat_is_fresh(controller_heartbeat_path()) else 1)
