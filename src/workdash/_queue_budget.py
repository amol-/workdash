"""The active autodispatch worker's queue deadline, if it is still queued."""

import subprocess
import time
from _thread import LockType, RLock
from collections.abc import Iterator
from contextlib import contextmanager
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
    command: list[str], *, timeout: float | None = None, cwd: Path | None = None, check: bool = True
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
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as error:
        if queue_limited and isinstance(error, subprocess.TimeoutExpired):
            raise _QueueExpired from error
        remaining_queue_time(cause=error)
        raise
    remaining_queue_time()
    return result


class _QueueExpired(Exception):
    """End the wait instead of treating budget exhaustion as a lookup failure."""
