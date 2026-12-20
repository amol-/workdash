"""Persisted Workdash addresses and dashboard identity by Zellij session."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO
from urllib.parse import quote

from .config import CONFIG_PATH

SESSIONS_DIR = CONFIG_PATH.parent / "sessions"
_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DashboardRecord:
    """The session address, recorded by the launcher and updated by the dashboard."""

    session: str
    pid: int | None
    address: str
    pane_id: str | None = None

    def __post_init__(self) -> None:
        if self.pid is None and self.pane_id is not None:
            object.__setattr__(self, "pane_id", None)


class DashboardRecords:
    """Dashboard records keyed by Zellij session.

    A missing, unreadable, or malformed record is not an error; it loads as no
    record. Writes are atomic (temp file + ``os.replace``).
    """

    def load(self, session: str) -> DashboardRecord | None:
        path = self._path(session)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict) or raw.get("schema_version") != _SCHEMA_VERSION:
            return None
        if raw.get("session") != session:
            return None
        dashboard = raw.get("dashboard")
        if not isinstance(dashboard, dict):
            return None
        pid = dashboard.get("pid")
        address = dashboard.get("address")
        if pid is not None and (not isinstance(pid, int) or pid <= 0):
            return None
        if not isinstance(address, str) or not address:
            return None
        pane_id = dashboard.get("pane_id")
        if not isinstance(pane_id, str) or not pane_id.isascii() or not pane_id.isdecimal():
            pane_id = None
        return DashboardRecord(session=session, pid=pid, address=address, pane_id=pane_id)

    def register_dashboard(self, record: DashboardRecord) -> None:
        """Publish the running dashboard without replacing the session's address."""

        with self._locked(record.session, fcntl.LOCK_EX):
            self.check_address(record.session, record.address)
            self._save(record)

    @contextlib.contextmanager
    def startup_claim(self, session: str) -> Iterator[Callable[[], None]]:
        """Hold the nonblocking claim and allow discarding a vanished session's record."""

        with self._locked(session, fcntl.LOCK_EX | fcntl.LOCK_NB) as lock:

            def discard_stale_record() -> None:
                if lock.closed:
                    raise RuntimeError(f"Startup claim for {session!r} is no longer held.")
                self._path(session).unlink(missing_ok=True)

            yield discard_stale_record

    def check_address(self, session: str, address: str, *, require_known: bool = False) -> None:
        record = self.load(session)
        if record is None and require_known:
            raise RuntimeError(
                f"Cannot verify the Workdash address of Zellij session {session!r}. "
                "Run 'workdash' from a pane in that session that inherited WORKDASH_HOST."
            )
        if record is not None and record.address != address:
            raise RuntimeError(
                f"Zellij session {session!r} already uses Workdash address "
                f"{record.address}; cannot launch it at {address}."
            )

    def clear_owned_identity(self, session: str, *, pid: int) -> None:
        """Keep the reserved address but clear identity if still owned by ``pid``."""

        with self._locked(session, fcntl.LOCK_EX):
            record = self.load(session)
            if record is not None and record.pid == pid:
                self._save(DashboardRecord(session=session, pid=None, address=record.address))

    def _save(self, record: DashboardRecord) -> None:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = self._path(record.session)
        file_descriptor, temporary_path = tempfile.mkstemp(
            prefix=f"{path.name}.",
            suffix=".tmp",
            dir=SESSIONS_DIR,
        )
        try:
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "schema_version": _SCHEMA_VERSION,
                        "session": record.session,
                        "dashboard": {
                            "pid": record.pid,
                            "address": record.address,
                            "pane_id": record.pane_id,
                        },
                    },
                    handle,
                    ensure_ascii=True,
                    indent=2,
                )
            os.replace(temporary_path, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(temporary_path)
            raise

    @contextlib.contextmanager
    def _locked(self, session: str, flags: int) -> Iterator[TextIO]:
        """Lock a stable file rather than the replaced record."""

        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        with self._path(session).with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, flags)
            except BlockingIOError as error:
                raise RuntimeError(
                    f"Zellij session {session!r} is already starting. Retry Workdash."
                ) from error
            yield lock

    def _path(self, session: str) -> Path:
        return SESSIONS_DIR / f"{quote(session, safe='')}.json"
