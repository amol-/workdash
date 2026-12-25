import subprocess
from types import SimpleNamespace

import pytest

from workdash._queue_budget import (
    _QueueExpired,
    reset_queue_deadline,
    run_queue_read,
    set_queue_deadline,
)


@pytest.mark.parametrize(
    "failure",
    [
        None,
        subprocess.TimeoutExpired("read", 1),
        subprocess.CalledProcessError(1, "read"),
        FileNotFoundError("missing executable"),
        AssertionError("unexpected read failure"),
    ],
    ids=["success", "timeout", "nonzero-exit", "missing-executable", "unexpected"],
)
def test_queue_read_rechecks_deadline_without_masking_unexpected_errors(monkeypatch, failure):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr("workdash._queue_budget.time", SimpleNamespace(monotonic=lambda: clock.now))

    def run(argv, *, timeout, **kwargs):
        assert timeout == 1
        clock.now = 1
        if failure is not None:
            raise failure
        return subprocess.CompletedProcess(argv, 0, stdout="result")

    monkeypatch.setattr(subprocess, "run", run)
    token = set_queue_deadline(1)
    try:
        if isinstance(failure, AssertionError):
            with pytest.raises(AssertionError) as error:
                run_queue_read(["read"])
            assert error.value is failure
        else:
            with pytest.raises(_QueueExpired) as error:
                run_queue_read(["read"])
            assert error.value.__cause__ is failure
    finally:
        reset_queue_deadline(token)
