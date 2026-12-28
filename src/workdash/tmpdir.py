"""Cleanup of per-pane TMPDIR directories left behind by closed agent panes.

Each agent pane gets a dedicated TMPDIR at ``/tmp/<session>/<pane_id>``. Zellij
kills pane processes with untrappable signals on close, so shell-based cleanup
cannot run. A background thread periodically removes directories whose pane no
longer exists, keeping orphaned temp data from accumulating on the system.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
from contextlib import suppress
from pathlib import Path

from . import launcher
from .launcher import is_live_zellij_pane
from .log_diagnostics import safe_error

logger = logging.getLogger(__name__)

# How often the cleanup thread scans for orphaned TMPDIR directories.
CLEANUP_INTERVAL_SECONDS = 5 * 60.0
# Directories younger than this are kept, avoiding races with pane startup.
GRACE_PERIOD_SECONDS = 10 * 60.0


def tmpdir_root(session_name: str) -> Path:
    """Root directory holding per-pane TMPDIRs for a Workdash Zellij session."""
    return Path("/tmp") / session_name


def tmpdir_prefix(session_name: str) -> str:
    """TMPDIR prefix string for agent pane wrappers (e.g. /tmp/workdash-8765)."""
    return str(tmpdir_root(session_name))


def cleanup_orphaned_tmpdirs(session_name: str) -> None:
    """Remove TMPDIR directories whose pane no longer exists in the session."""
    root = tmpdir_root(session_name)
    if not root.is_dir():
        return
    panes = launcher.Zellij.load_zellij_panes(session_name)
    active_ids = {str(pane.get("id")) for pane in panes if is_live_zellij_pane(pane)}
    cutoff = time.time() - GRACE_PERIOD_SECONDS
    for entry in root.iterdir():
        if not entry.is_dir() or entry.name in active_ids:
            continue
        with suppress(OSError):
            if entry.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(entry)
            logger.info("Removed orphaned TMPDIR %s", entry)


class TmpdirCleaner:
    """Background thread that periodically cleans orphaned per-pane TMPDIRs."""

    def __init__(self, session_name: str) -> None:
        self._session_name = session_name
        self._stopped = threading.Event()
        self._worker: threading.Thread | None = None

    def start(self) -> None:
        """Start the cleanup loop; the server owns this lifetime."""
        if self._worker is None:
            self._worker = threading.Thread(
                target=self._run, name="workdash-tmpdir-cleaner", daemon=True
            )
            self._worker.start()

    def stop(self) -> None:
        """Stop the cleanup loop."""
        self._stopped.set()

    def _run(self) -> None:
        while not self._stopped.wait(CLEANUP_INTERVAL_SECONDS):
            try:
                cleanup_orphaned_tmpdirs(self._session_name)
            except Exception as error:
                # One failed cleanup must not end the thread; log and continue.
                logger.warning("TMPDIR cleanup failed: %s", safe_error(error))
