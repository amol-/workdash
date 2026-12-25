"""Launcher-private entrypoint for handing a checkout to a replacement pane."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .launcher import ZellijPaneLaunch

_FRAME_END = b"\n"
_OK = b"1"
_FAILED = b"0"
_TIMED_OUT = b"T"


def handoff(
    shell_argv: Sequence[str],
    *,
    launch_staged: Callable[[list[str]], ZellijPaneLaunch],
    authorize_closes: Callable[[ZellijPaneLaunch], list[list[str]]],
    context: str,
    startup_timeout: float,
    close_timeout: float,
) -> ZellijPaneLaunch:
    """Stage a replacement and commit only after it is ready and authorized."""
    with (
        tempfile.TemporaryDirectory(prefix="wd-") as directory,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        address = f"{directory}/pane.sock"
        listener.bind(address)
        listener.listen(1)
        launch = launch_staged(
            [sys.executable, "-I", str(Path(__file__).resolve()), address, *shell_argv]
        )
        with _wait_for_ready(listener, context=context, timeout=startup_timeout) as conn:
            closes = authorize_closes(launch)
            _commit(
                conn,
                closes,
                context=context,
                close_deadline=time.monotonic() + close_timeout,
                ack_timeout=close_timeout,
            )
        return launch


@contextmanager
def _wait_for_ready(
    listener: socket.socket, *, context: str, timeout: float
) -> Iterator[socket.socket]:
    """Wait for the worker to verify that the configured shell is available."""
    from ._queue_budget import queue_retry_delay, remaining_queue_time

    listener.settimeout(queue_retry_delay(timeout))
    try:
        conn, _ = listener.accept()
    except OSError as error:
        remaining_queue_time(cause=error)
        raise RuntimeError(f"{context}: the replacement pane did not connect") from error
    with conn:
        conn.settimeout(queue_retry_delay(timeout))
        try:
            ready = conn.recv(1)
        except OSError as error:
            remaining_queue_time(cause=error)
            raise RuntimeError(f"{context}: the replacement pane was not ready") from error
        if ready != _OK:
            message = (
                "Shell executable is not available in the Zellij pane"
                if ready == _FAILED
                else "the replacement pane was not ready"
            )
            raise RuntimeError(f"{context}: {message}")
        yield conn


def _commit(
    conn: socket.socket,
    closes: list[list[str]],
    *,
    context: str,
    close_deadline: float,
    ack_timeout: float,
) -> None:
    """Authorize takeover within the queue budget, then wait for its outcome."""
    from ._queue_budget import remaining_queue_time

    frame = json.dumps([close_deadline, closes]).encode() + _FRAME_END
    # A complete frame commits the handoff even if the dashboard disconnects.
    conn.settimeout(remaining_queue_time())
    try:
        conn.sendall(frame)
    except OSError as error:
        remaining_queue_time(cause=error)
        raise RuntimeError(f"{context}: could not authorize the replacement pane") from error
    conn.settimeout(ack_timeout)
    failure = f"{context}: the replacement pane did not complete the handoff"
    timed_out = f"{context}: timed out during the committed handoff; check `workdash info`"
    try:
        result = conn.recv(1)
    except TimeoutError as error:
        raise RuntimeError(timed_out) from error
    except OSError as error:
        raise RuntimeError(failure) from error
    if result == _TIMED_OUT:
        raise RuntimeError(timed_out)
    if result != _OK:
        raise RuntimeError(failure)


def _run(address: str, shell_argv: list[str]) -> int:
    with socket.socket(socket.AF_UNIX) as conn, conn.makefile("rb") as request:
        try:
            conn.connect(address)
            if shutil.which(shell_argv[0]) is None:
                conn.sendall(_FAILED)
                return 1
            conn.sendall(_OK)
            frame = request.readline()
        except OSError:
            return 1
        if not frame.endswith(_FRAME_END):
            return 1
        deadline, closes = json.loads(frame)
        result = _FAILED
        try:
            for close in closes:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise TimeoutError
                if subprocess.run(close, timeout=timeout).returncode != 0:
                    break
            else:
                result = _OK
        except (TimeoutError, subprocess.TimeoutExpired):
            result = _TIMED_OUT
        with suppress(OSError):
            conn.sendall(result)
    if result != _OK:
        return 1
    os.execvp(shell_argv[0], shell_argv)


if __name__ == "__main__":
    sys.exit(_run(sys.argv[1], sys.argv[2:]))
