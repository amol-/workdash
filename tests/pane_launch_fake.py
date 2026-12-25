"""Shared fake for the Zellij pane that one-shot agent commands run in.

The fake runs each pane command in its working directory, as Zellij does, and
records the launch so tests can assert on the pane name, tab, session, and the
output the pane showed the user.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from workdash import launcher
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control import session as control_module
from workdash.control.session import WorkdashSession
from workdash.github_client import GitHubClient

# The pane command is a real process even when a test fakes ``subprocess.run`` for
# the other boundaries the agent path crosses.
_REAL_RUN = subprocess.run


def install_pane_launch(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Run each pane command in its cwd, as Zellij does, recording the launch."""

    launches: list[dict[str, object]] = []

    def launch_pane_and_wait(
        repo_path, command, *, context, work_action, zellij_session, group, pane_callback=None
    ):
        completed = _REAL_RUN(command, cwd=repo_path, capture_output=True, text=True)
        launches.append(
            {
                "repo_path": repo_path,
                "command": command,
                "context": context,
                "work_action": work_action,
                "pane_name": launcher._zellij_pane_name_for_work_action(work_action, repo_path),
                "zellij_session": zellij_session,
                "group": group,
                "stdout": completed.stdout,
            }
        )

    monkeypatch.setattr(launcher.zellij, "launch_pane_and_wait", launch_pane_and_wait)
    return launches


def coding_session(
    monkeypatch,
    tmp_path,
    panes,
    items,
    *,
    zellij_session="workdash-main",
    primary_address=("127.0.0.1", 18765),
    todo_repository="",
):
    """Use a real coding session with an existing checkout and a fake agent pane."""
    worktree = tmp_path / "owner_repo_1"
    worktree.mkdir(exist_ok=True)
    ensure_worktree = MagicMock(return_value=str(worktree))

    def launch(repo, *_args, **_kwargs):
        title = f"code_{Path(repo).name}"
        panes.append({"id": 30, "title": title, "pane_cwd": repo})
        return SimpleNamespace(session=None, pane_id="terminal_30", pane_title=title, cwd=repo)

    launch_agent = MagicMock(side_effect=launch)
    monkeypatch.setattr(launcher.zellij, "load_zellij_panes", lambda _session: list(panes))
    monkeypatch.setattr(
        control_module, "existing_worktree_path", lambda _wd, _item, **kwargs: worktree
    )
    monkeypatch.setattr(control_module, "ensure_worktree", ensure_worktree)
    monkeypatch.setattr(control_module, "get_merge_base", lambda _path, **kwargs: None)
    monkeypatch.setattr(control_module.agent_execution.executor, "launch", launch_agent)
    monkeypatch.setattr(control_module, "_LAUNCH_VISIBILITY_INTERVAL_SECONDS", 0)
    session = WorkdashSession(
        config=WorkdashConfig(
            agents={"pi": AgentConfig(launch="pi")},
            workdir=str(tmp_path),
            todo_repository=todo_repository,
        ),
        backend=MagicMock(
            github_client=GitHubClient(), analysis_cache=MagicMock(root=tmp_path / "cache")
        ),
        work_items=items,
        suggestion_markers={},
        zellij_session=zellij_session,
        primary_address=primary_address,
    )
    return session, worktree, ensure_worktree, launch_agent
