"""Persisted Workdash addresses and dashboard identity by Zellij session."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from . import data_tree
from .config import CONFIG_PATH, load_config

_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DashboardRecord:
    """The session address and, while running, its dashboard identity."""

    session: str
    pid: int | None
    address: str
    pane_id: str | None = None


class DashboardRecords:
    """Dashboard records keyed by Zellij session.

    Records live in the configured workdir's data tree. Without a readable
    config or workdir there is no record directory: reads load as no record
    and writes raise a clear error. A missing, unreadable, or malformed record
    loads as no record. Writes are atomic.
    """

    def __init__(self, *, environ: Mapping[str, str] | None = None) -> None:
        self._directory = _sessions_directory()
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
        socket_path = Path(socket_base).resolve() if socket_base is not None else None
        self.socket_namespace = hashlib.sha256(
            os.fsencode(socket_path) if socket_path is not None else b""
        ).hexdigest()
        scoped = socket_dir is not None
        if sys.platform == "linux":
            # A login must not change which records belong to the temp socket.
            scoped = socket_path != Path(f"/run/user/{os.getuid()}/zellij")
        if scoped and self._directory is not None:
            self._directory /= self.socket_namespace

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
        if self._directory is None:
            return None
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
        return DashboardRecord(session, pid, address, pane_id if pid is not None else None)

    def load_assistant(self, session: str) -> tuple[str, str] | None:
        """Read the assistant's launch tag and pane ID."""

        if self._directory is None:
            return None
        try:
            tag, pane_id = self._assistant_path(session).read_text().split()
        except (OSError, UnicodeError, ValueError):
            return None
        return (tag, pane_id) if pane_id.startswith("terminal_") else None

    def save_assistant(self, session: str, tag: str, pane_id: str) -> None:
        self._assistant_path(session).write_text(f"{tag} {pane_id}\n")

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
        path = self._path(record.session)
        self._directory.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_path = tempfile.mkstemp(
            prefix=f"{path.name}.",
            suffix=".tmp",
            dir=self._directory,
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
            self.require_unchanged(record.session, previous)
            os.replace(temporary_path, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(temporary_path)
            raise

    def _clear(self, record: DashboardRecord) -> None:
        """Clear the exiting dashboard's identity but keep its address."""
        if self.load(record.session) == record:
            self._save(DashboardRecord(record.session, None, record.address), previous=record)

    def _assistant_path(self, session: str) -> Path:
        return self._path(session).with_suffix(".assistant")

    def _path(self, session: str) -> Path:
        if self._directory is None:
            raise RuntimeError(
                "Cannot access Workdash address records: no workdir is configured. "
                "Run 'workdash --configure' to set one."
            )
        return self._directory / f"{quote(session, safe='')}.json"


def _sessions_directory() -> Path | None:
    """Return the record directory for the configured workdir, or None without one.

    Reads the module-level CONFIG_PATH so tests can monkeypatch it. An
    unresolvable workdir means no record directory: reads load as no record
    and writes raise from _path.
    """

    try:
        workdir = load_config(CONFIG_PATH).workdir
    except RuntimeError:
        return None
    if not isinstance(workdir, str) or not workdir.strip():
        return None
    try:
        return data_tree.sessions_dir(data_tree.data_root(workdir))
    except Exception:
        return None
