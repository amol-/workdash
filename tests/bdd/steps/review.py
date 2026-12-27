"""Review journeys through the CLI and dashboard."""

import asyncio
import re
import subprocess
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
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
from workdash.repo_worktree import ReviewCheckout, prepare_review_checkout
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
    backend.github_client.work_pull_request.return_value.linked_issues = ()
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
    monkeypatch.setattr(
        control,
        "prepare_review_checkout",
        lambda *a, **k: ReviewCheckout(tmp_path, "main", "origin", k["git"]),
    )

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


@given(
    "an open pull request from a contributor fork closes an issue in the parent repository "
    "whose worktree is on a different branch"
)
def fork_pr_with_linked_worktree(review_state, monkeypatch):
    session = review_state["session"]
    repo = review_state["worktree"]
    workdir = repo / "work"
    workdir.mkdir()
    issue_checkout = workdir / "owner_repo_1"
    session.config = replace(session.config, workdir=str(workdir))
    session.work_items[0] = replace(session.work_items[0], closing_issue_numbers=(1,))
    fork = repo / "fork"
    url = "https://github.com/contributor/repo.git"
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{repo}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "https://github.com/owner/repo.git")
    subprocess.run(
        ["git", "worktree", "add", "-qb", "issue-1", str(issue_checkout)], cwd=repo, check=True
    )
    subprocess.run(["git", "clone", "-q", str(repo), str(fork)], check=True)
    subprocess.run(["git", "switch", "-qc", "feature"], cwd=fork, check=True)
    for message in ("Observed contributor commit", "Later contributor commit"):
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
                message,
            ],
            cwd=fork,
            check=True,
        )
    head = subprocess.check_output(["git", "rev-parse", "HEAD^"], cwd=fork, text=True).strip()
    monkeypatch.delattr(session.git, "fetch_origin_branch")
    monkeypatch.setattr(control, "prepare_review_checkout", prepare_review_checkout)
    github = session.backend.github_client
    github.fetch_worktree_head.return_value = ("feature", "contributor/repo")
    github.work_pull_request.return_value.head_sha = head

    def clone(repo_name, path):
        assert repo_name == "contributor/repo"
        subprocess.run(["git", "clone", "-q", url, str(path)], check=True)

    github.clone_repository.side_effect = clone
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


@given("the pull request's worktree has uncommitted local changes")
@given("the issue worktree has uncommitted local changes")
def worktree_has_local_changes(review_state):
    (Path(review_state["worktree"]) / "local.txt").write_text("local work")


@then("the review runs in a temporary worktree at the pull request head")
def review_runs_in_temporary_worktree(review_state):
    cwd = Path(review_state["review_cwd"])
    assert cwd != Path(review_state["worktree"])
    assert cwd.parent.name.startswith("workdash-review-")
    assert review_state["review_head"] == review_state["head"]


@then("the pull request's worktree keeps its local changes")
def pr_worktree_keeps_local_changes(review_state):
    assert (Path(review_state["worktree"]) / "local.txt").read_text() == "local work"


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
    assert "Review started: owner/repo#PR-2" in review_state["output"]
