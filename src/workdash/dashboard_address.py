"""Local address hints for dashboards started inside Zellij."""

import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import quote

from . import config


def recorded_dashboard_address(session: str) -> str | None:
    """Return a candidate address; the caller must still check the live server."""
    from .control.session import server_address

    try:
        address = _address_file(session).read_text(encoding="utf-8").strip()
        host, port = server_address(address, bind=True)
    except (OSError, ValueError):
        return None
    return f"{host}:{port}"


@contextmanager
def publish_dashboard_address(session: str | None, host: str, port: int) -> Iterator[None]:
    """Leave a best-effort address hint while the dashboard is running."""
    if not session or not os.getenv("ZELLIJ_PANE_ID"):
        yield
        return

    path = _address_file(session)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as staged:
                staged.write(f"{host}:{port}\n")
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
