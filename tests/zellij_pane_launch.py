"""Helpers for tests that fake the Zellij boundary instead of a real session.

A pane launch wraps the pane's command so the pane writes its own
``$ZELLIJ_PANE_ID`` to a private marker before exec. Tests that fake
``subprocess.run`` declare the launch as started by writing that marker, and read
the pane command back from the recorded ``zellij`` invocation.
"""

from __future__ import annotations

from pathlib import Path

_PANE_WRAPPER_NAMES = {
    "workdash-pane",
    "workdash-group-pane",
    "workdash-assistant",
    "workdash-dashboard",
    "workdash-view",
    "workdash-viewer",
}


def pane_marker(argv: list[str]) -> Path | None:
    """The marker path a launch's pane writes, or None when ``argv`` is not one."""

    if "--" in argv:
        command = argv[argv.index("--") + 1 :]
        if len(command) >= 5 and command[3] in _PANE_WRAPPER_NAMES:
            return Path(command[4])
    return None


def pane_launch(argv: list[str]) -> tuple[list[str], list[str]]:
    """Split a launch into its ``zellij`` arguments and the command the pane runs."""

    marker = pane_marker(argv)
    assert marker is not None, argv
    return argv[: argv.index("--")], argv[argv.index(str(marker)) + 2 :]


def mark_pane_started(argv: list[str], pane_id: str = "17") -> None:
    """Record that the pane of this launch started, as the pane itself would."""

    if (marker := pane_marker(argv)) is not None:
        marker.symlink_to(pane_id)
