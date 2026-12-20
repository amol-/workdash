"""Local address hints for dashboards started inside Zellij."""

import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from . import config


@dataclass(frozen=True)
class DashboardAddressHint:
    """A candidate address and its publisher, not proof of a serving dashboard."""

    address: str
    pid: int

    def process_is_alive(self) -> bool:
        if self.pid <= 0:
            return False
        try:
            os.kill(self.pid, 0)
        except (ProcessLookupError, OverflowError):
            return False
        except PermissionError:
            return True
        return True


def recorded_dashboard_address(session: str) -> DashboardAddressHint | None:
    """Read the hint; only HTTP can identify the serving session and TUI."""
    from .control.session import server_address

    try:
        address, pid = _address_file(session).read_text(encoding="utf-8").split()
        host, port = server_address(address, bind=True)
        return DashboardAddressHint(f"{host}:{port}", int(pid))
    except (OSError, ValueError):
        return None


@contextmanager
def publish_dashboard_address(session: str | None, host: str, port: int) -> Iterator[None]:
    """Leave a best-effort address hint while the dashboard starts and runs."""
    if not session or not os.getenv("ZELLIJ_PANE_ID"):
        yield
        return

    path = _address_file(session)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as staged:
                staged.write(f"{host}:{port}\n{os.getpid()}\n")
            os.replace(temporary, path)
        finally:
            with suppress(OSError):
                Path(temporary).unlink()
    except OSError as error:
        print(
            f"Warning: Cannot record dashboard address for {session}: {error}. "
            "A rerun at a different address may not reuse this dashboard.",
            file=sys.stderr,
            flush=True,
        )
        path = None

    try:
        yield
    finally:
        if path is not None:
            with suppress(OSError):
                path.unlink()


def _address_file(session: str) -> Path:
    return config.CONFIG_PATH.parent / "sessions" / f"{quote(session, safe='')}.address"
