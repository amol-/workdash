"""The active autodispatch worker's queue deadline, if it is still queued."""

import os
import signal
import subprocess
import time
from _thread import LockType, RLock
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar, Token
from pathlib import Path

_queue_deadline: ContextVar[float | None] = ContextVar("queue_deadline", default=None)


def set_queue_deadline(deadline: float | None) -> Token[float | None]:
    return _queue_deadline.set(deadline)


def reset_queue_deadline(token: Token[float | None]) -> None:
    _queue_deadline.reset(token)


@contextmanager
def suspend_queue_budget() -> Iterator[None]:
    token = set_queue_deadline(None)
    try:
        yield
    finally:
        reset_queue_deadline(token)


def remaining_queue_time(*, cause: Exception | None = None) -> float | None:
    deadline = _queue_deadline.get()
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _QueueExpired from cause
    return remaining


def queue_retry_delay(delay: float) -> float:
    remaining = remaining_queue_time()
    return delay if remaining is None else min(delay, remaining)


@contextmanager
def queue_lock(lock: LockType | RLock) -> Iterator[None]:
    """Keep a queued worker from blocking past its deadline on a shared lock."""
    remaining = remaining_queue_time()
    if not lock.acquire(timeout=-1 if remaining is None else remaining):
        raise _QueueExpired
    try:
        remaining_queue_time()
        yield
    finally:
        lock.release()


def run_queue_read(
    command: list[str],
    *,
    timeout: float | None = None,
    cwd: Path | None = None,
    check: bool = True,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a read without letting it outlive the active queue budget."""
    remaining = remaining_queue_time()
    queue_limited = remaining is not None and (timeout is None or remaining <= timeout)
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            check=check,
            capture_output=True,
            text=True,
            timeout=remaining if queue_limited else timeout,
            input=input,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as error:
        if queue_limited and isinstance(error, subprocess.TimeoutExpired):
            raise _QueueExpired from error
        remaining_queue_time(cause=error)
        raise
    remaining_queue_time()
    return result


def run_queue_process(
    command: list[str],
    *,
    cwd: str | Path | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Bound checkout commands and stop their process group on expiry."""
    if remaining_queue_time() is None:
        return subprocess.run(command, cwd=cwd, check=check, capture_output=True, text=True)
    try:
        with subprocess.Popen(
            command,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=remaining_queue_time())
            except (_QueueExpired, subprocess.TimeoutExpired) as error:
                # Let Git release its locks and stop the transport.
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                raise _QueueExpired from error
    except OSError as error:
        remaining_queue_time(cause=error)
        raise
    remaining_queue_time()
    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


class _QueueExpired(Exception):
    """End the wait instead of treating budget exhaustion as a lookup failure."""
