"""Review journeys through the CLI and dashboard."""

import asyncio
import re
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pytest_bdd import given, then, when
from textual.widgets import Static

import workdash.agent_execution as agent_execution
import workdash.control.client as client_module
import workdash.control.session as control
import workdash.workdash as cli
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.session import format_work_item_id
from workdash.models import WorkItem, WorkItemKind, WorkItemType
from workdash.repo_worktree import main_repo_path
from workdash.tui.app import BusyScreen, CodeDialog
from workdash.tui.dialogs import ReviewDialog

from .common import run_app


@pytest.fixture
def review_state(monkeypatch, tmp_path):
    base = main_repo_path(tmp_path, "owner/repo")
    subprocess.run(["git", "init", "-q", "-b", "main", str(base)], check=True)
    subprocess.run(
        ["git", "-C", str(base), "remote", "add", "origin", "https://github.com/owner/repo.git"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(base),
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
    head = subprocess.check_output(["git", "-C", str(base), "rev-parse", "HEAD"], text=True).strip()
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
    backend.github_client.fetch_review_metadata.return_value = {
        "state": "OPEN",
        "headRefOid": head,
        "baseRefName": "main",
    }
    backend.github_client.fetch_launch_context.return_value = {
        "state": "OPEN",
        "baseRefName": "main",
        "headRefOid": head,
        "author": {"login": "someone"},
    }
    backend.resolve_analyze_command_tokens.return_value = ["agent", "-p"]
    session = control.WorkdashSession(
        config=WorkdashConfig(
            github_username="me",
            workdir=str(tmp_path),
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
    monkeypatch.setattr(
        session.git, "fetch_pull_request_head", lambda _, ref, *args, **kwargs: ("origin", ref)
    )
    monkeypatch.setattr(session.git, "fetch_review_base", lambda *args: head)
    state = {
        "session": session,
        "pane_ready": threading.Event(),
        "base": base,
        "worktree": tmp_path / "worktrees/owner_repo_2",
        "reports": [],
        "head": head,
    }

    def run_in_pane(*, prompt, cwd=None, **kwargs):
        path = re.search(r"completion document at (\S+)", prompt).group(1)
        Path(path).write_text(f"Review outcome: success\nReview {len(state['reports']) + 1}")
        state["review_cwd"] = cwd
        state["review_head"] = subprocess.check_output(
            ["git", "-C", str(cwd), "rev-parse", "HEAD"], text=True
        ).strip()
        state["review_future"] = session._active_reviews[(pr.repo.lower(), pr.number)][1]
        state["review_thread"] = threading.current_thread()
        state["pane_ready"].set()
        return ""

    monkeypatch.setattr(agent_execution.executor, "run_in_pane", run_in_pane)
    return state


@given("an open pull request is available for review")
def pr_available(review_state):
    pass


@when("the user runs `workdash review owner/repo#PR-2`")
def start_review(review_state, monkeypatch, capsys):
    def request(client, endpoint, payload):
        assert endpoint == "review"
        return review_state["session"].review(**payload, background=True)

    monkeypatch.setattr(client_module.WorkdashControlClient, "request", request)
    review_state["pane_ready"].clear()
    assert cli.main(["review", "owner/repo#PR-2"]) == 0
    review_state["output"] = capsys.readouterr().out
    assert review_state["pane_ready"].wait(5), "review pane did not open"
    result = review_state["review_future"].result(timeout=5)
    review_state["reports"].append(Path(result["document_path"]))
    review_state["review_thread"].join(timeout=5)
    assert not review_state["review_thread"].is_alive(), "review thread did not finish"


@then("the command reports that the review started and where to find its document")
def review_started(review_state):
    assert "Review started: owner/repo#PR-2" in review_state["output"]
    assert f"Document (on server): {review_state['reports'][-1]}" in review_state["output"]


@when("the user runs the same review again after it completes")
def review_again(review_state, monkeypatch, capsys):
    start_review(review_state, monkeypatch, capsys)
    review_started(review_state)


@then("the user can still read both review reports")
def read_review_reports(review_state):
    assert [path.read_text() for path in review_state["reports"]] == [
        "Review outcome: success\nReview 1",
        "Review outcome: success\nReview 2",
    ]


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
def worktree_has_local_changes(review_state):
    subprocess.run(
        [
            "git",
            "-C",
            str(review_state["base"]),
            "worktree",
            "add",
            "-qb",
            "feature",
            str(review_state["worktree"]),
        ],
        check=True,
    )
    (Path(review_state["worktree"]) / "local.txt").write_text("local work")


@then("the review runs in a temporary worktree at the pull request head")
def review_runs_in_temporary_worktree(review_state):
    cwd = Path(review_state["review_cwd"])
    assert cwd != Path(review_state["worktree"])
    assert cwd.parent.name.startswith("workdash-review-")
    assert review_state["review_head"] == review_state["head"]


@then("the pull request's worktree keeps its local changes")
def worktree_keeps_local_changes(review_state):
    assert (Path(review_state["worktree"]) / "local.txt").read_text() == "local work"
