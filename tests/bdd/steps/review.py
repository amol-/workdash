"""Review journeys through the CLI and dashboard."""

import asyncio
import re
import subprocess
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pytest_bdd import given, parsers, then, when
from textual.widgets import Static

import workdash.agent_execution as agent_execution
import workdash.control.client as client_module
import workdash.control.session as control
import workdash.workdash as cli
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.session import format_work_item_id
from workdash.models import WorkItem, WorkItemKind, WorkItemType
from workdash.repo_worktree import prepare_worktree
from workdash.tui.app import BusyScreen, CodeDialog
from workdash.tui.dialogs import ReviewDialog

from .common import run_app


@pytest.fixture
def review_state(monkeypatch, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    head = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    now = datetime.now(UTC)
    pr = WorkItem(
        WorkItemKind.TRACKED_PR,
        WorkItemType.PR,
        "owner/repo",
        2,
        "PR",
        now,
        now,
        "https://github.com/owner/repo/pull/2",
    )
    backend = MagicMock()
    backend.github_client.work_pull_request.return_value.state = "OPEN"
    backend.github_client.work_pull_request.return_value.head_sha = head
    backend.github_client.fetch_worktree_head.return_value = ("main", "owner/repo")
    backend.github_client.fetch_launch_context.return_value = {
        "state": "OPEN",
        "author": {"login": "someone"},
    }
    backend.resolve_analyze_command_tokens.return_value = ["agent", "-p"]
    session = control.WorkdashSession(
        config=WorkdashConfig(
            github_username="me",
            agents={
                "claude": AgentConfig(analyze="claude -p"),
                "agent": AgentConfig(analyze="agent -p"),
            },
        ),
        backend=backend,
        work_items=[pr],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "remote",
            "add",
            "origin",
            "https://github.com/owner/repo.git",
        ],
        check=True,
    )
    monkeypatch.setattr(session.git, "fetch_origin_branch", lambda *args: None)
    state = {
        "session": session,
        "pane_ready": threading.Event(),
        "worktree": tmp_path,
        "head": head,
    }
    monkeypatch.setattr(control, "prepare_worktree", lambda *a, **k: SimpleNamespace(path=tmp_path))

    def run_in_pane(*, prompt, cwd=None, **kwargs):
        path = re.search(r"completion document at (\S+)", prompt).group(1)
        Path(path).write_text("Review outcome: success\nOutcome: approved\nInline comments: none")
        state["document"] = path
        state["review_cwd"] = cwd
        state["review_head"] = subprocess.check_output(
            ["git", "-C", str(cwd), "rev-parse", "HEAD"], text=True
        ).strip()
        state["pane_ready"].set()
        return ""

    monkeypatch.setattr(agent_execution.executor, "run_in_pane", run_in_pane)
    return state


@given("an open pull request is available for review")
def pr_available(review_state):
    pass


@given("an open pull request in a fork closes an issue whose worktree is on a different branch")
def fork_pr_with_linked_worktree(review_state, monkeypatch):
    session = review_state["session"]
    repo = review_state["worktree"]
    workdir = repo / "work"
    workdir.mkdir()
    issue_checkout = workdir / "fork_repo_1"
    session.config = replace(session.config, workdir=str(workdir))
    session.work_items[0] = replace(
        session.work_items[0],
        kind=WorkItemKind.AUTHORED_PR,
        repo="fork/repo",
        url="https://github.com/fork/repo/pull/2",
        closing_issue_numbers=(1,),
    )
    with monkeypatch.context() as checkout:
        checkout.chdir(repo)
        subprocess.run(
            ["git", "worktree", "add", "-qb", "issue-1", str(issue_checkout)], check=True
        )
        subprocess.run(["git", "switch", "-qc", "feature"], check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "--allow-empty",
                "-qm",
                "Feature",
            ],
            check=True,
        )
        url = "https://github.com/fork/repo.git"
        subprocess.run(["git", "remote", "set-url", "origin", url], check=True)
        subprocess.run(["git", "config", f"url.{repo}.insteadOf", url], check=True)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.delattr(session.git, "fetch_origin_branch")
    monkeypatch.setattr(control, "prepare_worktree", prepare_worktree)
    session.backend.github_client.fetch_worktree_head.return_value = ("feature", "fork/repo")
    session.backend.github_client.work_pull_request.return_value.head_sha = head
    review_state.update(worktree=issue_checkout, head=head)


@when(parsers.parse("the user runs `workdash review {target}`"))
def start_review(review_state, monkeypatch, capsys, target):
    def request(client, endpoint, payload):
        assert endpoint == "review"
        return review_state["session"].review(**payload, background=True)

    monkeypatch.setattr(client_module.WorkdashControlClient, "request", request)
    assert cli.main(["review", target]) == 0
    review_state["output"] = capsys.readouterr().out
    assert review_state["pane_ready"].wait(5), "review pane did not open"


@then("the command reports that the review started and where to find its document")
def review_started(review_state):
    assert "Review started: owner/repo#PR-2" in review_state["output"]
    assert f"Document (on server): {review_state['document']}" in review_state["output"]


@when("the user presses `c`, `r`, then `2` to choose a review agent")
def review_from_code_menu(review_state, monkeypatch):
    session = review_state["session"]
    monkeypatch.setattr(control.launcher.zellij, "load_zellij_panes", lambda _: [])
    release = threading.Event()

    def review_callback(item, tool):
        assert release.wait(5)
        return session.review(target=format_work_item_id(item), agent=tool)

    async def interactions(app, pilot):
        await pilot.press("c")
        async with asyncio.timeout(5):
            while not isinstance(app.screen, CodeDialog):
                await asyncio.sleep(0.01)
        await pilot.press("r")
        assert isinstance(app.screen, ReviewDialog)
        review_state["review_dialog_lines"] = [
            widget.render().plain for widget in app.screen.query(".review-line")
        ]
        try:
            await pilot.press("2")
            assert isinstance(app.screen, BusyScreen)
            review_state["busy_screen_message"] = (
                app.screen.query_one("#busy-message", Static).render().plain
            )
        finally:
            release.set()
        footer = app.query_one("#status-footer", Static)
        for _ in range(40):
            review_state["review_status"] = footer.render().plain
            if review_state["review_status"].startswith("Reviewed"):
                break
            await pilot.pause()
        assert len(app.screen_stack) == 1

    run_app(
        work_items=session.work_items,
        session=session,
        config=session.config,
        review_callback=review_callback,
        interactions=interactions,
    )


@then("the code menu offers a choice of analysis agent")
def review_agent_choice(review_state):
    assert review_state["review_dialog_lines"] == [
        "Review with:",
        "(1) claude",
        "(2) agent",
        "(Esc) Cancel",
    ]


@then("the dashboard shows a progress dialog until the review finishes")
def review_shows_progress(review_state):
    assert review_state["busy_screen_message"] == "Reviewing with agent..."


@then("the dashboard reports the reviewed pull request with the agent that reviewed it")
def review_reports_completion(review_state):
    assert review_state["review_status"] == "Reviewed pr owner/repo#2 with agent."


@given("the issue worktree has uncommitted local changes")
def worktree_has_local_changes(review_state):
    (Path(review_state["worktree"]) / "local.txt").write_text("local work")


@then("the review runs in a temporary worktree at the pull request head")
def review_runs_in_temporary_worktree(review_state):
    cwd = Path(review_state["review_cwd"])
    assert cwd != Path(review_state["worktree"])
    assert cwd.parent.name.startswith("workdash-review-")
    assert review_state["review_head"] == review_state["head"]


@then("the issue worktree stays on its branch and keeps its local changes")
def worktree_keeps_local_changes(review_state):
    worktree = review_state["worktree"]
    assert (worktree / "local.txt").read_text() == "local work"
    assert (
        subprocess.check_output(
            ["git", "branch", "--show-current"], cwd=worktree, text=True
        ).strip()
        == "issue-1"
    )
    assert Path(review_state["document"]).is_relative_to(worktree)
