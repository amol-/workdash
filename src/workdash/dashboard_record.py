"""Persisted Workdash addresses and process registrations by Zellij session."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO
from urllib.parse import quote

from .config import CONFIG_PATH

SESSIONS_DIR = CONFIG_PATH.parent / "sessions"
_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DashboardRecord:
    """The session address and, while running, its dashboard process."""

    session: str
    pid: int | None
    address: str


class DashboardRecords:
    """Dashboard records keyed by Zellij session.

    A missing, unreadable, or malformed record is not an error; it loads as no
    record. Writes are atomic (temp file + ``os.replace``).
    """

    def __init__(self, *, environ: Mapping[str, str] | None = None) -> None:
        environ = os.environ if environ is None else environ
        socket_dir = environ.get("ZELLIJ_SOCKET_DIR")
        socket_base: str | Path | None = socket_dir
        if socket_dir is None and sys.platform == "linux":
            # Zellij uses an absolute XDG runtime directory or its per-user temp directory.
            runtime = Path(environ.get("XDG_RUNTIME_DIR", ""))
            temp_name = f"zellij-{os.getuid()}"
            socket_base = (
                runtime / "zellij"
                if runtime.is_absolute()
                else Path(environ.get("TMPDIR", "/tmp")) / temp_name
            )
        elif socket_dir is None and (temp_dir := environ.get("TMPDIR")):
            socket_base = Path(temp_dir) / f"zellij-{os.getuid()}"
        self._socket_path = Path(socket_base).resolve() if socket_base is not None else None
        self.socket_namespace = hashlib.sha256(
            os.fsencode(self._socket_path) if self._socket_path is not None else b""
        ).hexdigest()
        scoped = socket_dir is not None
        if sys.platform == "linux":
            # A login must not change which records belong to the temp socket.
            scoped = self._socket_path != Path(f"/run/user/{os.getuid()}/zellij")
        self._directory = SESSIONS_DIR / self.socket_namespace if scoped else SESSIONS_DIR

    @contextlib.contextmanager
    def dashboard_registration(
        self, record: DashboardRecord, *, previous: DashboardRecord | None
    ) -> Iterator[None]:
        """Publish the bound dashboard if the earlier observation still holds."""
        self._save(record, previous=previous)
        try:
            yield
        finally:
            # A failed cleanup must not crash the exiting dashboard; the stale
            # record self-heals on the next launch.
            with contextlib.suppress(OSError):
                self._clear(record)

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
        return DashboardRecord(session, pid, address)

    def require_unchanged(self, session: str, previous: DashboardRecord | None) -> None:
        if self.load(session) != previous:
            raise RuntimeError(f"Workdash address record for {session!r} changed under you; retry.")

    def discard_if_unchanged(self, session: str, previous: DashboardRecord | None) -> None:
        """Discard a stale address only if it still matches the earlier observation."""
        self.require_unchanged(session, previous)
        if previous is not None:
            try:
                self._path(session).unlink(missing_ok=True)
            except OSError as error:
                raise RuntimeError(
                    f"Failed to remove stale Workdash address record for {session!r}: {error}"
                ) from error

    def _save(self, record: DashboardRecord, *, previous: DashboardRecord | None) -> None:
        """Publish the dashboard record if the earlier observation still holds."""
        with _atomic_record_write(
            self._path(record.session),
            encoding="utf-8",
            before_replace=lambda: self.require_unchanged(record.session, previous),
        ) as handle:
            json.dump(
                {
                    "schema_version": _SCHEMA_VERSION,
                    "session": record.session,
                    "dashboard": {
                        "pid": record.pid,
                        "address": record.address,
                    },
                },
                handle,
                ensure_ascii=True,
                indent=2,
            )

    def _clear(self, record: DashboardRecord) -> None:
        """Clear the exiting dashboard's identity but keep its address."""
        if self.load(record.session) == record:
            self._save(DashboardRecord(record.session, None, record.address), previous=record)

    def _path(self, session: str) -> Path:
        return self._directory / f"{quote(session, safe='')}.json"


def dashboard_group_record(session: str, *, context: str) -> _DashboardGroupRecord:
    """Open the dashboard work group's record for the current live Zellij server."""
    session_id = os.getenv("ZELLIJ_SESSION_ID")
    if not session_id or os.getenv("ZELLIJ_SESSION_NAME") != session:
        raise RuntimeError(f"{context}: the dashboard group requires the current Zellij session.")
    records = DashboardRecords()
    # The implicit macOS default has an unscoped address namespace.
    socket_base = records._socket_path or Path(tempfile.gettempdir()) / f"zellij-{os.getuid()}"
    socket = socket_base / "contract_version_1" / session_id
    try:
        live = socket.stat()
    except OSError as error:
        raise RuntimeError(
            f"{context}: cannot identify the live Zellij instance: {error}"
        ) from error
    if not stat.S_ISSOCK(live.st_mode):
        raise RuntimeError(f"{context}: no live Zellij socket at {socket}.")
    # Zellij reuses the session ID on resurrection, but tab IDs belong to one live server.
    generation = f"{live.st_dev}:{live.st_ino}:{live.st_ctime_ns}"
    path = SESSIONS_DIR / records.socket_namespace / f"{quote(session, safe='')}.workdash-group"
    return _DashboardGroupRecord(path, generation, context)


class _DashboardGroupRecord:
    def __init__(self, path: Path, generation: str, context: str) -> None:
        self._path = path
        self._generation = generation
        self._context = context

    def load(self) -> tuple[str, set[str]] | None:
        try:
            saved = self._path.read_text(encoding="ascii", errors="replace").split()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise RuntimeError(
                f"{self._context}: cannot read the dashboard group tab: {error}"
            ) from error
        if len(saved) >= 3 and saved[0] == self._generation:
            return saved[1], set(saved[2:])
        return None

    def save(self, tab_id: str, pane_ids: set[str]) -> None:
        try:
            with _atomic_record_write(self._path, encoding="ascii") as handle:
                handle.write(" ".join((self._generation, tab_id, *sorted(pane_ids))))
        except OSError as error:
            raise RuntimeError(
                f"{self._context}: cannot save the dashboard group tab: {error}"
            ) from error


@contextlib.contextmanager
def _atomic_record_write(
    path: Path, *, encoding: str, before_replace: Callable[[], None] | None = None
) -> Iterator[TextIO]:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(file_descriptor, "w", encoding=encoding) as handle:
            yield handle
        if before_replace is not None:
            before_replace()
        os.replace(temporary_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temporary_path)
        raise
