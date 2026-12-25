"""Persisted Workdash addresses and process registrations by Zellij session."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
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
    record. Address writes are atomic (temp file + ``os.replace``).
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
        try:
            path = self._path(session)
            if previous is not None:
                path.unlink(missing_ok=True)
            path.with_suffix(".tab-owner").unlink(missing_ok=True)
        except OSError as error:
            raise RuntimeError(
                f"Failed to remove stale Workdash address record for {session!r}: {error}"
            ) from error

    def tab_owner_token(self, session: str, *, create: bool = False) -> str | None:
        """Keep one ownership token for the saved Zellij session, not its live pane IDs."""
        path = self._path(session).with_suffix(".tab-owner")
        try:
            with contextlib.suppress(FileNotFoundError):
                return path.read_text(encoding="ascii") or None
            if not create:
                return None
            token = secrets.token_hex(16)
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="ascii", dir=path.parent, delete_on_close=False
            ) as handle:
                handle.write(token)
                handle.close()
                try:
                    os.link(handle.name, path)
                except FileExistsError:
                    return path.read_text(encoding="ascii") or None
            return token
        except (OSError, UnicodeError) as error:
            raise RuntimeError(
                f"Cannot access Workdash tab ownership for {session!r}: {error}"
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
