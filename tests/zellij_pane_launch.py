"""Helpers for tests that fake the Zellij boundary instead of a real session.

A pane launch wraps the pane's command so the pane writes its own
``$ZELLIJ_PANE_ID`` to a private marker before exec. Tests that fake
``subprocess.run`` declare the launch as started by writing that marker, and read
the pane command back from the recorded ``zellij`` invocation.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import Mock

_PANE_MARKER_NAME = "workdash-pane"


def pane_marker(argv: list[str]) -> Path | None:
    """The marker path a launch's pane writes, or None when ``argv`` is not one."""

    if _PANE_MARKER_NAME not in argv:
        return None
    return Path(argv[argv.index(_PANE_MARKER_NAME) + 1])


def pane_launch(argv: list[str]) -> tuple[list[str], list[str]]:
    """Split a launch into its ``zellij`` arguments and the command the pane runs."""

    marker = pane_marker(argv)
    assert marker is not None, argv
    return argv[: argv.index("--")], argv[argv.index(_PANE_MARKER_NAME) + 3 :]


def mark_pane_started(argv: list[str], pane_id: str = "17") -> None:
    """Record that the pane of this launch started, as the pane itself would."""

    if (marker := pane_marker(argv)) is not None:
        marker.symlink_to(pane_id)


def stub_zellij_attach(monkeypatch, run):
    """Simulate a client joining a session and exiting when it is done."""
    client = Mock()
    client.wait.return_value = 0
    attach = Mock(return_value=client)

    def run_with_client(command, **kwargs):
        if command[3:] == ["action", "list-clients"]:
            output = "CLIENT_ID ZELLIJ_PANE_ID RUNNING_COMMAND\n1 terminal_0 sh\n"
            if attach.called:
                output += "2 terminal_0 sh\n"
            return subprocess.CompletedProcess(command, 0, output, "")
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", attach)
    monkeypatch.setattr(subprocess, "run", run_with_client)
    return attach
