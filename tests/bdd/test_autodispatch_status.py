"""Dashboard feedback for real autodispatch sessions."""

import asyncio
import json
import re
import shutil
import subprocess
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from textual.widgets import Static
from webob import Request

from conftest import stub_session_dispatch
from gh_work_state_fake import HEAD_SHA
from workdash.autodispatch import AutodispatchCompletion
from workdash.control.client import WorkdashControlClient
from workdash.models import WorkItemKind, WorkItemType
from workdash.tui.app import WorkdashApp

from .steps.autodispatch import dashboard_dispatch  # noqa: F401
from .steps.common import make_work_item, wait_for_ui


def _claim_pane(session, pane, item):
    """Register a listed pane as an active autoclose claim, as a confirmed launch would."""
    from workdash.autoclose import AutocloseSupervisor

    AutocloseSupervisor.supervise(
        session.autoclose,
        session=session.zellij_session,
        pane_id=f"terminal_{pane['id']}",
        pane_title=str(pane["title"]),
        item=item,
        repo_path=str(pane["pane_cwd"]),
        launched_at=datetime.now(UTC),
    )


def _request_api(app, endpoint, payload):
    response = Request.blank(
        f"/api/v0/{endpoint}",
        environ={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Workdash": version("workdash")},
        method="POST",
        content_type="application/json",
        body=json.dumps(payload).encode(),
    ).get_response(app)
    assert response.status_int == 200
    return response.json["result"]


@pytest.mark.usefixtures("dashboard_dispatch")
def test_dashboard_reports_a_session_failure_after_start(scenario_state, monkeypatch):
    session = scenario_state["dashboard_session"]
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: None)
    session.work_items = [make_work_item(repo="other/repo", number=3)]
    release = threading.Event()

    def fail_after_start(*, on_ready, **kwargs):
        on_ready()
        assert release.wait(5)
        raise RuntimeError("GitHub unavailable")

    monkeypatch.setattr(session, "dispatch_once", fail_after_start)
    stub_session_dispatch(monkeypatch, session)

    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            await pilot.press("d", "1", "n")
            progress = app.query_one("#autodispatch-progress", Static)
            footer = app.query_one("#status-footer", Static)

            def reports_failure() -> bool:
                return all(
                    "GitHub unavailable" in widget.render().plain for widget in (progress, footer)
                )

            release.set()
            for _ in range(150):
                await pilot.pause(0.02)
                if reports_failure():
                    break
            assert reports_failure()
            assert "failed" in progress.render().plain.lower()
            assert "failed" in footer.render().plain.lower()

    try:
        asyncio.run(exercise())
    finally:
        release.set()


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("outcome", ["empty", "failure"])
def test_finished_before_start_returns_is_reported(scenario_state, monkeypatch, outcome):
    session = scenario_state["dashboard_session"]
    item = make_work_item(repo="other/repo", number=3)
    session.work_items = [item]
    if outcome == "empty":
        scenario_state["github"].issues["other/repo#3"]["state"] = "CLOSED"
    else:
        scenario_state["zellij_unavailable"] = True
    start = session.start_autodispatch_for_item

    def start_and_wait(item, *, agent, automerge):
        result = start(item, agent=agent, automerge=automerge)
        deadline = time.monotonic() + 2
        while session.autodispatch_sessions()[0]["status"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        return result

    monkeypatch.setattr(session, "start_autodispatch_for_item", start_and_wait)
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test(size=(60, 24)) as pilot:
            await pilot.press("d", "1", "n")
            footer = app.query_one("#status-footer", Static)
            for _ in range(100):
                await pilot.pause(0.02)
                if (
                    "no work available to dispatch" in footer.render().plain
                    or "failed:" in footer.render().plain
                ):
                    break
            status = footer.render().plain
            if outcome == "empty":
                assert "no work available to dispatch" in status
                assert session.autodispatch_sessions()[0]["status"] == "finished"
            else:
                assert "Dispatch failed:" in status
                assert "other/repo#3" in status
                assert "Cannot check for running" in status
                assert session.autodispatch_sessions()[0]["status"] == "failed"

    asyncio.run(exercise())


@pytest.mark.usefixtures("dashboard_dispatch")
def test_completed_work_is_not_reported_as_an_empty_start(
    scenario_state, monkeypatch, manual_autodispatch_poll
):
    session = scenario_state["dashboard_session"]
    session.work_items = [make_work_item(repo="other/repo", number=3)]
    scenario_state["github"].pull_requests.clear()
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    app = WorkdashApp(session=session)
    poll = manual_autodispatch_poll(app)

    async def exercise():
        async with app.run_test() as pilot:
            completed = asyncio.Event()
            loop = asyncio.get_running_loop()
            report = session.autodispatch_completed_callback

            def report_completion(completion):
                report(completion)
                loop.call_soon_threadsafe(completed.set)

            monkeypatch.setattr(session, "autodispatch_completed_callback", report_completion)
            await pilot.press("d", "1", "n")
            for _ in range(100):
                await pilot.pause(0.02)
                if scenario_state.get("agent_launches"):
                    break
            assert scenario_state.get("agent_launches")
            scenario_state["github"].issues["other/repo#3"]["state"] = "CLOSED"
            scenario_state["panes"].clear()
            await asyncio.wait_for(completed.wait(), 3)
            entries = session.autodispatch_sessions()
            assert entries[0]["status"] == "finished", entries
            await poll()
            await pilot.pause()
            assert (
                "no work available to dispatch"
                not in app.query_one("#status-footer", Static).render().plain
            )

    asyncio.run(exercise())


@pytest.mark.usefixtures("dashboard_dispatch")
def test_running_ready_descendant_is_not_reported_as_missing(scenario_state, monkeypatch, tmp_path):
    session = scenario_state["dashboard_session"]
    session.work_items = [make_work_item(repo="other/repo", number=3)]
    github = scenario_state["github"]
    github.pull_requests.clear()
    github.add_issue("other/repo#4", parent="other/repo#3")
    worktree = tmp_path / "worktrees" / "other_repo_4"
    worktree.mkdir(parents=True)
    monkeypatch.setattr(
        "workdash.control.session.existing_worktree_path",
        lambda workdir, item, **kwargs: str(worktree) if item.number == 4 else None,
    )
    scenario_state["panes"].append(
        {"id": 42, "title": "code_other_repo_4", "pane_cwd": str(worktree)}
    )
    # The pane is another session's active claim, so the dispatch must respect it.
    _claim_pane(session, scenario_state["panes"][-1], make_work_item(repo="other/repo", number=4))
    close_pane = Mock()
    monkeypatch.setattr("workdash.launcher.zellij.close_zellij_pane", close_pane)
    assert [work.item.number for work in session._ready("other/repo#3", True, panes=[]).items] == [
        4
    ]
    app = WorkdashApp(session=session)
    # The footer should receive the worker result without a progress poll.
    monkeypatch.setattr(app.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)

    async def exercise():
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("d", "1", "n")
            footer = app.query_one("#status-footer", Static)
            deadline = time.monotonic() + 5
            while "no work available to dispatch" not in footer.render().plain:
                assert time.monotonic() < deadline, footer.render().plain
                await pilot.pause(0.02)
            assert session.autodispatch_sessions()[0]["status"] == "finished"
            assert not scenario_state.get("agent_launches")
            assert [pane["id"] for pane in scenario_state["panes"]] == [42]

    asyncio.run(exercise())
    close_pane.assert_not_called()


@pytest.mark.usefixtures("dashboard_dispatch")
def test_dashboard_selects_agent_or_cancels(scenario_state, monkeypatch, tmp_path):
    from workdash.config import AgentConfig

    session = scenario_state["dashboard_session"]
    session.work_items = [make_work_item(repo="other/repo", number=3)]
    session.config.agents.clear()
    session.config.agents.update(
        {
            "first": AgentConfig(launch="first", analyze="first -p"),
            "code-only": AgentConfig(launch="code"),
            "analyze-only": AgentConfig(analyze="analyze -p"),
            "second": AgentConfig(launch="second", analyze="second -p"),
        }
    )
    scenario_state["github"].pull_requests.clear()
    session.backend.resolve_agent_command_tokens.side_effect = lambda agent: [agent]
    session.backend.resolve_analyze_command_tokens.side_effect = lambda agent: [agent, "-p"]
    monkeypatch.setattr(
        session.backend.github_client,
        "fetch_launch_context",
        lambda item: {"state": "OPEN", "headRefOid": HEAD_SHA, "baseRefName": "main"},
    )
    exclude = tmp_path / "exclude"
    session.git.get_git_path.return_value = exclude
    session.git.has_unpublished_work.return_value = False
    reviews = []

    def run_review(*, prompt, command_tokens, **kwargs):
        reviews.append(command_tokens)
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nNo major findings"
        )
        return ""

    original_run = subprocess.run

    def run(command, *args, **kwargs):
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return SimpleNamespace(stdout=HEAD_SHA)
        if command[:2] == ["git", "status"]:
            return SimpleNamespace(stdout="")
        if command[:2] == ["git", "worktree"]:
            return SimpleNamespace(stdout="")
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("workdash.agent_execution.executor.run_in_pane", run_review)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            await pilot.press("d")
            lines = [widget.render().plain for widget in app.screen.query(".review-line")]
            assert "(1) first" in lines and "(2) second" in lines
            assert not any("code-only" in line or "analyze-only" in line for line in lines)
            assert not session.autodispatch_sessions()
            await pilot.press("escape")
            assert not session.autodispatch_sessions()
            await pilot.press("d", "2", "y")
            for _ in range(100):
                await pilot.pause(0.02)
                if scenario_state.get("agent_launches"):
                    break
            assert scenario_state["agent_launches"][0][2] == ["second"]
            assert "AUTOSTART: ACT" in scenario_state["agent_launches"][0][1]
            scenario_state["github"].add_pull_request(
                "owner/repo#9", closes=("other/repo#3",), mergeable="CONFLICTING"
            )
            scenario_state["panes"].clear()
            for _ in range(100):
                await pilot.pause(0.02)
                if len(scenario_state["agent_launches"]) >= 2:
                    break
            assert reviews == [["second", "-p"]]
            assert scenario_state["agent_launches"][1][2] == ["second"]
            assert "merge conflicts" in scenario_state["agent_launches"][1][1]

    asyncio.run(exercise())


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize(
    ("kind", "linked_issues", "keys", "message"),
    [
        (WorkItemKind.AUTHORED_PR, "missing", ("d", "1", "n"), "without a linked issue"),
        (
            WorkItemKind.AUTHORED_PR,
            "denied",
            ("d", "1", "n"),
            "Dispatch failed: GitHub lookup for 'owner/repo#PR-9' failed: Could not resolve",
        ),
        (WorkItemKind.REVIEW_REQUESTED_PR, None, ("d",), "Dispatch is only available"),
        (WorkItemKind.TRACKED_PR, None, ("d",), "Dispatch is only available"),
    ],
)
def test_dashboard_reports_why_a_pull_request_cannot_dispatch(
    scenario_state, kind, linked_issues, keys, message
):
    session = scenario_state["dashboard_session"]
    session.work_items = [make_work_item(item_type=WorkItemType.PR, kind=kind, number=9)]
    if linked_issues == "missing":
        scenario_state["github"].pull_requests["owner/repo#9"]["closes"] = ()
    elif linked_issues == "denied":
        scenario_state["linked_issue_lookup_denied"] = True
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            await pilot.press(*keys)
            footer = app.query_one("#status-footer", Static)
            for _ in range(100):
                if message in footer.render().plain:
                    break
                await pilot.pause(0.02)
            assert message in footer.render().plain
            assert session.autodispatch_sessions() == []
            assert not scenario_state.get("agent_launches")

    asyncio.run(exercise())


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("ready", [True, False])
def test_autodispatch_scopes_authored_pr_to_lowest_linked_issue(scenario_state, ready):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("beta/repo#1")
    github.add_issue("alpha/repo#9")
    github.add_issue("alpha/repo#3", state="OPEN" if ready else "CLOSED")
    github.pull_requests["owner/repo#9"]["closes"] = ("beta/repo#1", "alpha/repo#9", "alpha/repo#3")
    item = make_work_item(item_type=WorkItemType.PR, kind=WorkItemKind.AUTHORED_PR, number=9)

    started = session.start_autodispatch_for_item(item)
    assert started["scope"] == "alpha/repo#ISSUE-3"
    deadline = time.monotonic() + 2
    while not (entry := session.autodispatch_sessions()[0])["initial_check_complete"]:
        assert time.monotonic() < deadline, entry
        time.sleep(0.01)
    if ready:
        while entry["stage"] != "developing":
            assert entry["status"] == "running" and time.monotonic() < deadline, entry
            time.sleep(0.01)
            entry = session.autodispatch_sessions()[0]
        assert entry["current_item"] == "alpha/repo#ISSUE-3"
        assert len(scenario_state["agent_launches"]) == 1
    else:
        assert entry["status"] == "finished", entry
        assert entry["current_item"] is None
        assert not scenario_state.get("agent_launches")


@pytest.mark.usefixtures("dashboard_dispatch")
def test_cli_start_json_reports_cross_repository_blocker_without_zellij(
    scenario_state, monkeypatch, capsys
):
    from workdash.control.httpserver.app import make_control_app
    from workdash.workdash import main

    github = scenario_state["github"]
    github.add_issue("another/repo#5")
    # A pull request of another author keeps the cross-repository blocker from being workable.
    github.add_pull_request("another/repo#6", closes=("another/repo#5",), author="someone-else")
    github.issues["other/repo#3"]["blocked_by"] = ("another/repo#5",)
    app = make_control_app(scenario_state["dashboard_session"])

    def request(_client, endpoint, payload):
        return _request_api(app, endpoint, payload)

    which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda name, *a, **kw: None if name == "zellij" else which(name, *a, **kw)
    )
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(WorkdashControlClient, "request", request)

    assert main(["autodispatch", "other/repo#3", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "finished"
    assert result["outcome"] == "blocked by another/repo#5"
    assert not scenario_state.get("agent_launches")


@pytest.mark.usefixtures("dashboard_dispatch")
def test_blocker_is_reported_by_cli_and_info(scenario_state, capsys, monkeypatch):
    from unittest.mock import MagicMock

    from workdash.control.httpserver.app import make_control_app
    from workdash.workdash import WorkdashCommands, _print_pane_info

    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("other/repo#4", state="CLOSED")
    github.add_issue("another/repo#5")
    # A pull request of another author keeps the open blocker from being workable.
    github.add_pull_request("another/repo#6", closes=("another/repo#5",), author="someone-else")
    github.issues["other/repo#3"]["blocked_by"] = ("other/repo#4", "another/repo#5")
    github.page_size = 1
    start = session.start_autodispatch

    def start_before_initial_check(**kwargs):
        result = start(**kwargs)
        result["initial_check_complete"] = False
        return result

    monkeypatch.setattr(session, "start_autodispatch", start_before_initial_check)
    monkeypatch.setattr(
        session, "info", MagicMock(side_effect=RuntimeError("pane info unavailable"))
    )
    app = make_control_app(session)

    def request(_client, endpoint, payload):
        return _request_api(app, endpoint, payload)

    monkeypatch.setattr(WorkdashControlClient, "request", request)
    commands = WorkdashCommands()
    assert (
        commands.autodispatch_cli(
            target="other/repo#3", agent="pi", group=None, stop=False, json_output=False
        )
        == 0
    )
    assert "blocked by another/repo#5" in capsys.readouterr().out
    snapshot = session.autodispatch_sessions()[0]
    assert snapshot["status"] == "finished"
    assert snapshot["outcome"] == "blocked by another/repo#5"
    _print_pane_info({"session": "workdash", "panes": [], "autodispatch_sessions": [snapshot]})
    assert "blocked by another/repo#5" in capsys.readouterr().out


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("state", ["closed", "unblocked", "blocked"])
def test_no_ready_issue_reports_blocker_check_failure(scenario_state, monkeypatch, state):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("other/repo#4")
    if state == "closed":
        github.issues["other/repo#3"]["state"] = "CLOSED"
        github.issues["other/repo#3"]["blocked_by"] = ("other/repo#4",)
    elif state == "unblocked":
        github.pull_requests["owner/repo#9"]["author"] = "someone-else"
    else:
        github.issues["other/repo#3"]["blocked_by"] = ("other/repo#4",)

    client = session.backend.github_client
    from unittest.mock import MagicMock

    check = MagicMock(side_effect=RuntimeError("GitHub unavailable"))
    monkeypatch.setattr(client, "open_issue_blockers", check)
    result = session.start_autodispatch(scope="other/repo#3")
    deadline = time.monotonic() + 2
    while not result["initial_check_complete"]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
        result = session.autodispatch_sessions()[0]
    if state == "blocked":
        assert result["status"] == "failed"
        assert "GitHub unavailable" in result["error"]
        check.assert_called_once()
    else:
        assert result["status"] == "finished"
        assert result["outcome"] is None
        check.assert_not_called()


@pytest.mark.usefixtures("dashboard_dispatch")
def test_blockers_clear_after_readiness(scenario_state, monkeypatch):
    from .steps.autodispatch import wait_for

    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("other/repo#4")
    github.issues["other/repo#3"]["blocked_by"] = ("other/repo#4",)
    query = github._IssueBlockers

    def clear_blocker(query_text):
        github.issues["other/repo#4"]["state"] = "CLOSED"
        return query(query_text)

    monkeypatch.setattr(github, "_IssueBlockers", clear_blocker)
    result = session.start_autodispatch(scope="other/repo#3")
    deadline = time.monotonic() + 2
    while not result["initial_check_complete"]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
        result = session.autodispatch_sessions()[0]
    # The cleared blocker leaves the scope issue's pull request repairable, so
    # the session keeps working it instead of finishing.
    wait_for(lambda: scenario_state.get("agent_launches"))
    entry = session.autodispatch_sessions()[0]
    assert entry["status"] == "running"
    assert entry["current_item"] == "other/repo#ISSUE-3"
    assert entry["launch_reason"] == "fix_merge_conflicts"


@pytest.mark.usefixtures("dashboard_dispatch")
def test_autodispatch_dispatches_the_scope_issue_after_merging_a_blockers_pr(
    scenario_state, monkeypatch
):
    from .steps.autodispatch import wait_for

    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.issues.clear()
    github.pull_requests.clear()
    github.add_issue("owner/repo#1", blocked_by=("owner/repo#2",))
    github.add_issue("owner/repo#2")
    pr = github.add_pull_request(
        "owner/repo#9", closes=("owner/repo#2",), review_decision="APPROVED"
    )

    def merge(repo, number, head):
        assert (repo, number) == ("owner/repo", 9)
        pr["state"] = "MERGED"
        for issue_ref in pr["closes"]:
            github.issues[issue_ref]["state"] = "CLOSED"

    monkeypatch.setattr(session.backend.github_client, "merge_pull_request", merge)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr(session, "review", lambda **_: {"status": "nothing_to_review"})

    session.start_autodispatch(scope="owner/repo#ISSUE-1", automerge=True)
    wait_for(lambda: pr["state"] == "MERGED")
    assert github.issues["owner/repo#2"]["state"] == "CLOSED"
    # The merge unblocks the scope issue, so the session dispatches it next
    # instead of finishing with the issue still open.
    wait_for(lambda: scenario_state.get("agent_launches"))
    entry = session.autodispatch_sessions()[0]
    assert entry["status"] == "running"
    assert entry["current_item"] == "owner/repo#ISSUE-1"


@pytest.mark.usefixtures("dashboard_dispatch")
def test_autodispatch_finishes_instead_of_relaunching_a_merged_blocker_whose_issue_stays_open(
    scenario_state, monkeypatch
):
    from .steps.autodispatch import wait_for

    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.issues.clear()
    github.pull_requests.clear()
    github.add_issue("owner/repo#1", blocked_by=("owner/repo#2",))
    github.add_issue("owner/repo#2")
    pr = github.add_pull_request(
        "owner/repo#9", closes=("owner/repo#2",), review_decision="APPROVED"
    )

    def merge(repo, number, head):
        assert (repo, number) == ("owner/repo", 9)
        # The merge lands, but the issue closure lags past the one-minute wait.
        pr["state"] = "MERGED"

    monkeypatch.setattr(session.backend.github_client, "merge_pull_request", merge)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr(session, "review", lambda **_: {"status": "nothing_to_review"})
    # Jump the post-merge closure wait past its one-minute deadline.
    real_monotonic = time.monotonic
    offset = [0.0]

    def monotonic():
        offset[0] += 120.0
        return real_monotonic() + offset[0]

    monkeypatch.setattr("workdash.autodispatch.time", SimpleNamespace(monotonic=monotonic))

    session.start_autodispatch(scope="owner/repo#ISSUE-1", automerge=True)
    wait_for(lambda: pr["state"] == "MERGED")
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
    entry = session.autodispatch_sessions()[0]
    # No coding agent launches on the blocker whose pull request just merged:
    # that would open a duplicate pull request while its closure is pending.
    assert not scenario_state.get("agent_launches")
    assert "owner/repo#PR-9" in entry["outcome"]
    assert "owner/repo#2" in entry["outcome"]


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("json_output", [False, True])
def test_blocker_lookup_failure_is_reported(scenario_state, monkeypatch, capsys, json_output):
    from workdash.control.httpserver.app import make_control_app
    from workdash.workdash import main

    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("other/repo#4")
    github.issues["other/repo#3"]["blocked_by"] = ("other/repo#4",)

    def fail(query):
        raise RuntimeError("GitHub unavailable")

    monkeypatch.setattr(github, "_IssueBlockers", fail)
    app = make_control_app(session)

    def request(_client, endpoint, payload):
        return _request_api(app, endpoint, payload)

    monkeypatch.setattr(WorkdashControlClient, "request", request)
    args = ["autodispatch", "other/repo#3"] + (["--json"] if json_output else [])
    assert main(args) == 1
    output = capsys.readouterr()
    if json_output:
        result = json.loads(output.out)
        assert result["status"] == "failed"
        assert "GitHub unavailable" in result["error"]
    else:
        assert "GitHub unavailable" in output.out + output.err


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("seen_running", [False, True])
def test_cli_session_blocker_reaches_dashboard_status_once(
    scenario_state, monkeypatch, seen_running
):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("other/repo#4")
    # A pull request of another author keeps the blocker from being workable.
    github.add_pull_request("other/repo#6", closes=("other/repo#4",), author="someone-else")
    github.issues["other/repo#3"]["blocked_by"] = ("other/repo#4",)
    app = WorkdashApp(session=session)
    # Only the explicit polls below should observe the session.
    poll_progress = app.autodispatch_panel._poll_autodispatch_progress
    monkeypatch.setattr(app.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)
    status = Mock(wraps=app.update_status)
    monkeypatch.setattr(app, "update_status", status)
    entered = threading.Event()
    release = threading.Event()
    if seen_running:
        dispatch = session._dispatch_once

        def pause_dispatch(**kwargs):
            entered.set()
            assert release.wait(5)
            return dispatch(**kwargs)

        monkeypatch.setattr(session, "_dispatch_once", pause_dispatch)

    async def exercise():
        async with app.run_test():
            status.reset_mock()
            footer = app.query_one("#status-footer", Static)
            started = session.start_autodispatch(scope="other/repo#3")
            expected = []
            if seen_running:
                try:
                    assert await asyncio.to_thread(entered.wait, 2), "Worker did not enter gate"
                    await poll_progress()
                    announcement = f"Started autodispatch for other/repo#3: {started['id']}."
                    await wait_for_ui(lambda: footer.render().plain == announcement)
                    expected.append(call(announcement))
                finally:
                    release.set()
            await wait_for_ui(lambda: "blocked by other/repo#4" in footer.render().plain)
            expected.append(call(footer.render().plain))
            assert session.autodispatch_sessions()[0]["status"] == "finished"
            await poll_progress()
            session.autodispatch_completed_callback(
                AutodispatchCompletion("next", "other/repo#5", 1)
            )
            next_notice = "Dispatch: no work available to dispatch. (other/repo#5)"
            await wait_for_ui(lambda: footer.render().plain == next_notice)
            assert status.call_args_list == [*expected, call(next_notice)]

    asyncio.run(exercise())


@pytest.mark.usefixtures("dashboard_dispatch")
def test_no_ready_issue_with_only_closed_blocker(scenario_state):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("other/repo#4", state="CLOSED")
    github.issues["other/repo#3"]["blocked_by"] = ("other/repo#4",)
    github.pull_requests["owner/repo#9"]["author"] = "someone-else"
    session.start_autodispatch(scope="other/repo#3")
    deadline = time.monotonic() + 2
    while not (result := session.autodispatch_sessions()[0])["initial_check_complete"]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert result["status"] == "finished"
    assert result["outcome"] is None


@pytest.mark.usefixtures("dashboard_dispatch")
def test_cli_issue_readiness_failure_exits_nonzero_and_updates_footer(
    scenario_state, monkeypatch, capfd
):
    from unittest.mock import MagicMock

    from workdash.control.httpserver.app import make_control_app
    from workdash.workdash import main

    session = scenario_state["dashboard_session"]
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: None)
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(side_effect=RuntimeError("readiness unavailable"))
    )
    stub_session_dispatch(monkeypatch, session)
    app = make_control_app(session)

    def request(_client, endpoint, payload):
        return _request_api(app, endpoint, payload)

    monkeypatch.setattr(WorkdashControlClient, "request", request)
    dashboard = WorkdashApp(session=session)
    monkeypatch.setattr(dashboard.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)

    async def exercise():
        async with dashboard.run_test() as pilot:
            assert await asyncio.to_thread(main, ["autodispatch", "other/repo#3"]) == 1
            assert "readiness unavailable" in capfd.readouterr().err
            footer = dashboard.query_one("#status-footer", Static)
            expected = "Dispatch failed: readiness unavailable (other/repo#3)"
            async with asyncio.timeout(2):
                while footer.render().plain != expected:
                    await pilot.pause(0.02)

    asyncio.run(exercise())


@pytest.mark.usefixtures("dashboard_dispatch")
def test_cli_repository_scope_does_not_poll(scenario_state, monkeypatch, capsys):
    import threading

    from workdash.control.httpserver.app import make_control_app
    from workdash.workdash import main

    session = scenario_state["dashboard_session"]
    ready = threading.Event()
    monkeypatch.setattr(
        session, "dispatch_once", lambda **kwargs: (ready.wait(2), {"status": "no_ready_task"})[1]
    )
    stub_session_dispatch(monkeypatch, session)
    app = make_control_app(session)
    endpoints = []

    def request(_client, endpoint, payload):
        endpoints.append(endpoint)
        return _request_api(app, endpoint, payload)

    monkeypatch.setattr(WorkdashControlClient, "request", request)
    try:
        assert main(["autodispatch", "owner/repo"]) == 0
        assert endpoints == ["autodispatch"]
        assert "running" in capsys.readouterr().out
    finally:
        ready.set()


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("json_output", [False, True])
def test_cli_stops_failed_session_successfully(scenario_state, monkeypatch, capsys, json_output):
    from unittest.mock import MagicMock

    from workdash.control.httpserver.app import make_control_app
    from workdash.workdash import main

    session = scenario_state["dashboard_session"]
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: None)
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(side_effect=RuntimeError("readiness unavailable"))
    )
    stub_session_dispatch(monkeypatch, session)
    started = session.start_autodispatch(scope="other/repo#3")
    deadline = time.monotonic() + 2
    while session.autodispatch_status(started["id"])["session"]["status"] != "failed":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    app = make_control_app(session)

    def request(_client, endpoint, payload):
        return _request_api(app, endpoint, payload)

    monkeypatch.setattr(WorkdashControlClient, "request", request)
    args = ["autodispatch-stop", started["id"]] + (["--json"] if json_output else [])
    assert main(args) == 0
    output = capsys.readouterr()
    if json_output:
        assert json.loads(output.out)["status"] == "failed"
        assert "readiness unavailable" in json.loads(output.out)["error"]
    else:
        assert "failed" in output.out
        assert "readiness unavailable" in output.err


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("failing", [False, True])
def test_resume_prepares_clean_behind_checkout(
    scenario_state, monkeypatch, request, capsys, failing
):
    from .steps.autodispatch import (
        at_published_head,
        pass_resumed_review,
        resumable_pull_request,
        resume_with_automerge,
        resumed_merge,
        resumed_review,
    )

    condition = (
        "pull request with failing checks and its checkout is behind"
        if failing
        else "clean pull request awaiting review and its checkout is behind"
    )
    resumable_pull_request(None, scenario_state, monkeypatch, request, condition)
    resume_with_automerge("owner/repo#ISSUE-1")
    if failing:
        at_published_head(scenario_state)
    else:
        resumed_review(scenario_state, capsys)
        pass_resumed_review(scenario_state)
        resumed_merge(scenario_state)


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("change", ["approval", "head"])
def test_approved_resume_cannot_merge_after_approval_or_head_changes(
    scenario_state, monkeypatch, request, change
):
    from gh_work_state_fake import check_run

    from .steps.autodispatch import (
        resumable_pull_request,
        resume_with_automerge,
        wait_for,
        waits_for_checks,
    )

    resumable_pull_request(
        None, scenario_state, monkeypatch, request, "approved pull request with pending checks"
    )
    resume_with_automerge("owner/repo#ISSUE-1")
    waits_for_checks(scenario_state)

    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    if change == "approval":
        pr["review_decision"] = "REVIEW_REQUIRED"
    else:
        pr["head"] = "replacement-head"
    pr["checks"][pr["head"]] = [check_run("tests")]

    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert (
        session.autodispatch_sessions()[0]["error"] == "Pull request approval changed before merge."
    )
    assert pr["state"] == "OPEN"
    assert not scenario_state.get("agent_launches")


@pytest.mark.usefixtures("dashboard_dispatch")
def test_cleanup_launch_failure_is_reported_before_initial_check(
    scenario_state, monkeypatch, capsys
):
    from workdash import agent_execution
    from workdash.workdash import main

    from .steps.autodispatch import unpublished_todo

    unpublished_todo(None, scenario_state, monkeypatch, "uncommitted changes")
    session = scenario_state["dashboard_session"]
    worktree = scenario_state["cleanup_worktree"]

    def fail_launch(repo_path, prompt, **kwargs):
        assert Path(repo_path) == worktree
        assert (worktree / "local.txt").is_file()
        assert not session.autodispatch_sessions()[0]["initial_check_complete"]
        raise RuntimeError("pane launch failed")

    monkeypatch.setattr(agent_execution.executor, "launch", fail_launch)
    assert main(["autodispatch", "testuser/todos#ISSUE-7", "--automerge"]) == 1
    output = capsys.readouterr()
    assert ": failed " in output.out
    assert "pane launch failed" in output.err


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("change", ["automerge_disabled", "approval_withdrawn"])
def test_checkout_claim_check_precedes_final_merge_decision(scenario_state, monkeypatch, change):
    from workdash.launcher import zellij

    from .steps.autodispatch import cleanup_briefing, unpublished_todo, wait_for

    unpublished_todo(None, scenario_state, monkeypatch, "uncommitted changes")
    session = scenario_state["dashboard_session"]
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    load_panes = zellij.load_zellij_panes
    changed = False

    def list_panes(name):
        nonlocal changed
        panes = load_panes(name)
        entry = session.autodispatch_sessions()[0]
        if entry["pane_id"] is None and not changed:
            if change == "automerge_disabled":
                session.toggle_automerge(entry["id"])
            else:
                pr["review_decision"] = "REVIEW_REQUIRED"
            changed = True
        return panes

    session.start_autodispatch(scope="testuser/todos#ISSUE-7", automerge=True)
    cleanup_briefing(scenario_state)
    wait_for(lambda: session.autodispatch_sessions()[0]["pane_id"] is not None)
    monkeypatch.setattr(zellij, "load_zellij_panes", list_panes)
    (scenario_state["cleanup_worktree"] / "local.txt").unlink()
    scenario_state["panes"].clear()

    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    entry = session.autodispatch_sessions()[0]
    assert changed and pr["state"] == "OPEN"
    if change == "automerge_disabled":
        assert entry["status"] == "finished"
    else:
        assert entry["error"] == "Pull request approval changed before merge."


@pytest.mark.usefixtures("dashboard_dispatch")
def test_resume_can_merge_after_reconciliation_removes_obstructing_file(
    scenario_state, monkeypatch
):
    from .steps.autodispatch import cleanup_briefing, unpublished_todo, wait_for

    unpublished_todo(None, scenario_state, monkeypatch, "uncommitted changes")
    session = scenario_state["dashboard_session"]
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    worktree = scenario_state["cleanup_worktree"]
    git = scenario_state["git"]
    old_head = git("rev-parse", "HEAD")
    origin = session.config.workdir / "published"
    other = worktree.parent / "owner_repo_9"
    git("clone", "-q", str(origin), str(other))
    (other / "local.txt").write_text("Published work")
    git("add", "local.txt", cwd=other)
    git(
        "-c",
        "user.name=Publisher",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "Publish",
        cwd=other,
    )
    git("push", "-q", "origin", "branch", cwd=other)
    pr["head"] = git("rev-parse", "HEAD", cwd=other)
    pr["checks"][pr["head"]] = pr["checks"][old_head]
    shutil.rmtree(other)
    with pytest.raises(subprocess.CalledProcessError):
        git("pull", "--ff-only")

    session.start_autodispatch(scope="testuser/todos#ISSUE-7", automerge=True)
    cleanup_briefing(scenario_state)
    (worktree / "local.txt").unlink()
    scenario_state["panes"].clear()

    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert pr["state"] == "MERGED", session.autodispatch_sessions()
    assert git("rev-parse", "HEAD") == old_head


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("checkout_kind", ["pr", "targeted_todo"])
@pytest.mark.parametrize("upstream", ["unset", "missing_ref"])
def test_resume_refuses_to_merge_dirty_checkout_with_unverifiable_upstream(
    scenario_state, monkeypatch, request, upstream, checkout_kind
):
    from .steps.autodispatch import resumable_pull_request, unpublished_todo, wait_for

    session = scenario_state["dashboard_session"]
    if checkout_kind == "targeted_todo":
        unpublished_todo(None, scenario_state, monkeypatch, "uncommitted changes")
        scope = "testuser/todos#ISSUE-7"
        checkout = scenario_state["cleanup_worktree"]
        git = scenario_state["git"]
    else:
        resumable_pull_request(
            None,
            scenario_state,
            monkeypatch,
            request,
            "approved pull request with an existing coding pane",
        )
        scope = "owner/repo#ISSUE-1"
        checkout = session.config.workdir / "worktrees" / "owner_repo_1"
        git = scenario_state["git"]
    if upstream == "unset":
        git("branch", "--unset-upstream")
    else:
        git("update-ref", "-d", "refs/remotes/origin/branch")
    local_work = checkout / "local.txt"
    local_work.write_text("Unpublished work")

    session.start_autodispatch(scope=scope, automerge=True)
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    entry = session.autodispatch_sessions()[0]
    assert entry["status"] == "failed", entry
    assert f"Cannot verify worktree {checkout}" in entry["error"]
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "OPEN"
    assert local_work.read_text() == "Unpublished work"
    assert not scenario_state.get("agent_launches")


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("claim", [False, True])
def test_resumed_repair_rechecks_pr_after_skipped_launch(
    scenario_state, monkeypatch, request, claim
):
    from gh_work_state_fake import check_run

    from .steps.autodispatch import pass_resumed_review, resumable_pull_request, wait_for

    resumable_pull_request(
        None,
        scenario_state,
        monkeypatch,
        request,
        "clean pull request awaiting review and its checkout is behind",
    )
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    pr = github.pull_requests["owner/repo#9"]
    pr["checks"][pr["head"]] = [check_run("tests", "FAILURE")]
    panes = scenario_state["panes"]
    worktree = session.config.workdir / "worktrees" / "owner_repo_1"

    def complete_checks():
        pr["checks"][pr["head"]] = [check_run("tests")]
        if claim:
            panes.append({"id": 7, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)})
            # The pane is another session's active claim, so the resume must wait on it.
            _claim_pane(
                session,
                panes[-1],
                make_work_item(item_type=WorkItemType.PR, kind=WorkItemKind.AUTHORED_PR, number=9),
            )
            pr["review_decision"] = "APPROVED"
            repaired = github.pull_requests.pop("owner/repo#9")
            github.add_pull_request(
                "owner/repo#10", closes=("owner/repo#1",), review_decision="APPROVED"
            )
            github.pull_requests["owner/repo#9"] = repaired
        else:
            other = github.add_pull_request("owner/repo#10", closes=("owner/repo#1",))
            other["checks"][other["head"]] = [check_run("tests", "FAILURE")]

    _complete_ci_during_repair_lookup(session, monkeypatch, complete_checks, claim)
    session.start_autodispatch(scope="owner/repo#ISSUE-1", automerge=True)
    if claim:
        _replace_waiting_pane(scenario_state, monkeypatch, pr, 7)
        panes.clear()
    else:
        pass_resumed_review(scenario_state)
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert pr["state"] == "MERGED", session.autodispatch_sessions()
    assert github.pull_requests["owner/repo#10"]["state"] == "OPEN"
    assert not scenario_state.get("agent_launches")


def _complete_ci_during_repair_lookup(session, monkeypatch, complete_checks, after_response):
    github = session.backend.github_client
    work_pull_request = github.work_pull_request
    changed = False

    def respond(item, **kwargs):
        nonlocal changed
        # The issue lookup selects the PR; the repair briefing asks for that PR directly.
        if changed or (item.item_type, item.repo, item.number) != (
            WorkItemType.PR,
            "owner/repo",
            9,
        ):
            return work_pull_request(item, **kwargs)
        changed = True
        # A passing response skips repair; a stale failure lets repair meet the new pane.
        if not after_response:
            complete_checks()
        response = work_pull_request(item, **kwargs)
        if after_response:
            complete_checks()
        return response

    monkeypatch.setattr(github, "work_pull_request", respond)


def _replace_waiting_pane(scenario_state, monkeypatch, pr, pane_id):
    from workdash.launcher import zellij

    from .steps.autodispatch import wait_for

    session = scenario_state["dashboard_session"]
    panes = scenario_state["panes"]
    load_panes = zellij.load_zellij_panes
    sightings = Counter()

    def list_panes(name):
        listed = load_panes(name)
        sightings.update(pane["id"] for pane in listed)
        return listed

    monkeypatch.setattr(zellij, "load_zellij_panes", list_panes)
    for claimed_id in (pane_id, pane_id + 1):
        # Keep each pane visible long enough to distinguish waiting from a one-off claim check.
        wait_for(
            lambda: (
                sightings[claimed_id] >= 5
                or session.autodispatch_sessions()[0]["status"] != "running"
            )
        )
        assert pr["state"] == "OPEN" and not scenario_state.get("review_started")
        assert not scenario_state.get("agent_launches") and sightings[claimed_id] >= 5
        assert [pane["id"] for pane in panes] == [claimed_id]
        if claimed_id == pane_id:
            panes[:] = [dict(panes[0], id=pane_id + 1)]
            # The replacement pane is the same active claim under a new pane ID.
            _claim_pane(
                session,
                panes[0],
                make_work_item(item_type=WorkItemType.PR, kind=WorkItemKind.AUTHORED_PR, number=9),
            )


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("next_launch", ["repair", "cleanup"])
def test_pinned_pr_stops_before_tenth_launch(scenario_state, monkeypatch, request, next_launch):
    from gh_work_state_fake import check_run

    from .steps.autodispatch import resumable_pull_request, wait_for

    resumable_pull_request(
        None,
        scenario_state,
        monkeypatch,
        request,
        "pull request with failing checks and its checkout is behind",
    )
    session = scenario_state["dashboard_session"]
    github = session.backend.github_client
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    launches = scenario_state.setdefault("agent_launches", [])
    get_pr = github.work_pull_request
    cleanup_next = False

    def review_completed(**kwargs):
        nonlocal cleanup_next
        cleanup_next = next_launch == "cleanup" and len(launches) == 9
        return {
            "status": "reviewed",
            "item_id": "owner/repo#PR-9",
            "head_sha": pr["head"],
            "base_ref": pr["base_ref"],
        }

    def check_pr(*args, **kwargs):
        nonlocal cleanup_next
        state = get_pr(*args, **kwargs)
        if cleanup_next:
            # The merge guard sees failed checks; by the next pass only local work remains.
            cleanup_next = False
            pr["checks"][pr["head"]] = [check_run("tests")]
            pr["review_decision"] = "APPROVED"
            (session.config.workdir / "worktrees" / "owner_repo_1" / "local.txt").write_text(
                "Unpublished work"
            )
        return state

    monkeypatch.setattr(session, "_review", review_completed)
    monkeypatch.setattr(github, "work_pull_request", check_pr)
    session.start_autodispatch(scope="owner/repo#ISSUE-1", automerge=True)
    for number in range(1, 10):
        wait_for(lambda: len(launches) >= number and scenario_state["panes"])
        wait_for(lambda: session.autodispatch_sessions()[0]["pane_id"] == f"terminal_{22 + number}")
        scenario_state["panes"].clear()

    def settled():
        return len(launches) > 9 or session.autodispatch_sessions()[0]["status"] != "running"

    wait_for(settled)
    assert len(launches) == 9
    assert session.autodispatch_sessions()[0]["error"] == (
        "Issue owner/repo#ISSUE-1 selected 10 consecutive times."
    )
    assert pr["state"] == "OPEN"


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("parent_pr_change", ["none", "closed", "unlinked"])
def test_deferred_parent_is_rechecked_when_child_closes(
    scenario_state, monkeypatch, parent_pr_change
):
    from .steps.autodispatch import (
        add_subissue_during_reconciliation,
        cleanup_briefing,
        link_older_failing_pr,
        subissue_before_merge,
        unpublished_todo,
        wait_for,
    )

    unpublished_todo(None, scenario_state, monkeypatch, "uncommitted changes")
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    original_pr = github.pull_requests["owner/repo#9"]
    session.start_autodispatch(scope="testuser/todos#ISSUE-7", automerge=True)
    cleanup_briefing(scenario_state)
    add_subissue_during_reconciliation(scenario_state)
    subissue_before_merge(scenario_state)
    if parent_pr_change == "none":
        link_older_failing_pr(scenario_state, "testuser/todos#7")
    run = subprocess.run

    def close_child_after_parent_snapshot(command, *args, **kwargs):
        response = run(command, *args, **kwargs)
        query = command[-1]
        if (
            command[:3] == ["gh", "api", "graphql"]
            and query.startswith("query=query ReadyIssueTree")
            and 'name: "todos") { issue(number: 7)' in query
        ):
            github.issues["owner/repo#11"]["state"] = "CLOSED"
            if parent_pr_change == "closed":
                original_pr["state"] = "CLOSED"
            elif parent_pr_change == "unlinked":
                original_pr["closes"] = ()
        return response

    monkeypatch.setattr(subprocess, "run", close_child_after_parent_snapshot)
    scenario_state["panes"].clear()

    def finished():
        return session.autodispatch_sessions()[0]["status"] != "running"

    if parent_pr_change == "none":
        wait_for(lambda: finished() or len(scenario_state["agent_launches"]) > 2)
        assert len(scenario_state["agent_launches"]) == 2, session.autodispatch_sessions()
        assert original_pr["state"] == "MERGED", session.autodispatch_sessions()
        assert github.pull_requests["owner/repo#10"]["state"] == "OPEN"
    else:
        wait_for(
            lambda: (
                session.autodispatch_sessions()[0]["launch_reason"] == "implement"
                and len(scenario_state["agent_launches"]) == 3
                or finished()
            )
        )
        assert len(scenario_state["agent_launches"]) == 3, session.autodispatch_sessions()
        assert session.autodispatch_sessions()[0]["launch_reason"] == "implement"
        assert original_pr["state"] == ("CLOSED" if parent_pr_change == "closed" else "OPEN")


@pytest.mark.usefixtures("dashboard_dispatch")
def test_automerge_keeps_pr_open_when_dependency_lookup_fails(scenario_state, monkeypatch, request):
    from gh_work_state_fake import check_run

    from .steps.autodispatch import resumable_pull_request, wait_for, waits_for_checks

    resumable_pull_request(
        None, scenario_state, monkeypatch, request, "approved pull request with pending checks"
    )
    session = scenario_state["dashboard_session"]
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    session.start_autodispatch(scope="owner/repo#ISSUE-1", automerge=True)
    waits_for_checks(scenario_state)

    def unavailable(*args, **kwargs):
        raise RuntimeError("Cannot look up issue dependencies")

    monkeypatch.setattr(session.backend.github_client, "resolve_issue_scope", unavailable)
    pr["checks"][pr["head"]] = [check_run("tests")]

    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert session.autodispatch_sessions()[0]["error"] == "Cannot look up issue dependencies"
    assert pr["state"] == "OPEN"


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("change", ["none", "push"])
def test_automerge_waits_for_pane_opened_during_merge_checks(
    scenario_state, monkeypatch, request, change
):
    from gh_work_state_fake import check_run
    from workdash.workdash import main

    from .steps.autodispatch import (
        exit_clean_coding_pane,
        resumable_pull_request,
        wait_for,
        waits_for_checks,
    )

    resumable_pull_request(
        None,
        scenario_state,
        monkeypatch,
        request,
        "approved pull request with pending checks and no checkout",
    )
    session = scenario_state["dashboard_session"]
    fake_github = scenario_state["github"]
    pr = fake_github.pull_requests["owner/repo#9"]
    fake_github.add_issue("owner/repo#2")
    pr["closes"] = ("owner/repo#1", "owner/repo#2")
    if change == "none":
        origin = session.config.workdir / "published"
        scenario_state["git"]("branch", "feature", "branch", cwd=origin)
        monkeypatch.setattr(
            session.backend.github_client,
            "fetch_worktree_head",
            lambda item: ("feature", item.repo),
        )
    # The coding pane uses a different linked issue from the autodispatch scope.
    session.start_autodispatch(scope="owner/repo#ISSUE-2", automerge=True)
    waits_for_checks(scenario_state)
    github = session.backend.github_client
    lookup = github.work_pull_request
    in_lookup = threading.Event()
    return_lookup = threading.Event()
    request.addfinalizer(return_lookup.set)

    def pause_lookup(*args, **kwargs):
        if threading.current_thread().name.startswith("autodispatch-") and not in_lookup.is_set():
            in_lookup.set()
            assert return_lookup.wait(5)
        return lookup(*args, **kwargs)

    monkeypatch.setattr(github, "work_pull_request", pause_lookup)
    assert in_lookup.wait(2)
    assert main(["code", "owner/repo#PR-9"]) == 0
    [(cwd, _, _, _)] = scenario_state["agent_launches"]
    assert Path(cwd) == session.config.workdir / "worktrees" / "owner_repo_1"
    assert not (session.config.workdir / "worktrees" / "owner_repo_2").exists()
    if change == "push":
        git = scenario_state["git"]
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "Published change",
            cwd=cwd,
        )
        git("push", "-q", "origin", "issue-1", cwd=cwd)
        pr["head"] = git("rev-parse", "HEAD", cwd=cwd)
    pr["checks"][pr["head"]] = [check_run("tests")]
    return_lookup.set()

    def paused_or_finished():
        entry = session.autodispatch_sessions()[0]
        return entry["stage"] == "developing" or entry["status"] != "running"

    wait_for(paused_or_finished)
    assert pr["state"] == "OPEN" and scenario_state["panes"]
    exit_clean_coding_pane(scenario_state)
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert pr["state"] == "MERGED", session.autodispatch_sessions()


@pytest.mark.usefixtures("dashboard_dispatch")
@pytest.mark.parametrize("withdraw_during", ["resolve_issue_scope", "work_pull_request"])
def test_automerge_rechecks_approval_after_ci_passes(
    scenario_state, monkeypatch, request, withdraw_during
):
    from gh_work_state_fake import check_run

    from .steps.autodispatch import at_published_head, resumable_pull_request, wait_for

    resumable_pull_request(
        None, scenario_state, monkeypatch, request, "approved pull request with failing checks"
    )
    session = scenario_state["dashboard_session"]
    github = session.backend.github_client
    lookup = getattr(github, withdraw_during)
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    withdrawn = False

    def withdraw_approval(*args, **kwargs):
        nonlocal withdrawn
        if session.autodispatch_sessions()[0]["stage"] == "awaiting_merge":
            pr["review_decision"] = "REVIEW_REQUIRED"
            withdrawn = True
        return lookup(*args, **kwargs)

    session.start_autodispatch(scope="owner/repo#ISSUE-1", automerge=True)
    at_published_head(scenario_state)
    monkeypatch.setattr(github, withdraw_during, withdraw_approval)
    pr["checks"][pr["head"]] = [check_run("tests")]
    scenario_state["panes"].clear()

    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert withdrawn and pr["state"] == "OPEN"
    assert (
        session.autodispatch_sessions()[0]["error"] == "Pull request approval changed before merge."
    )


@pytest.mark.usefixtures("dashboard_dispatch")
def test_exact_pr_repair_leaves_the_other_prs_issue_checkout_untouched(
    scenario_state, monkeypatch, request
):
    from gh_work_state_fake import check_run

    from .steps.autodispatch import (
        competing_checkout_untouched,
        competing_issue_checkout,
        dashboard_linked_prs,
        wait_for,
    )

    dashboard_linked_prs(
        None, scenario_state, monkeypatch, request, "another pull request also closes"
    )
    competing_issue_checkout(scenario_state)
    selected = scenario_state["github"].pull_requests["owner/repo#9"]
    selected["checks"][selected["head"]] = [check_run("tests", "FAILURE")]
    session = scenario_state["dashboard_session"]
    monkeypatch.setattr(
        session.backend.github_client,
        "fetch_worktree_head",
        lambda item: ("issue-1" if item.number == 10 else "branch", item.repo),
    )

    session.start_autodispatch_for_item(scenario_state["dashboard_item"])
    wait_for(
        lambda: (
            scenario_state.get("agent_launches")
            or session.autodispatch_sessions()[0]["status"] != "running"
        )
    )
    assert scenario_state.get("agent_launches"), session.autodispatch_sessions()
    [(cwd, prompt, _, _)] = scenario_state["agent_launches"]
    assert "https://github.com/owner/repo/pull/9" in prompt
    assert "has failing checks: tests" in prompt
    assert Path(cwd) == session.config.workdir / "worktrees" / "owner_repo_9"
    assert scenario_state["git"]("branch", "--show-current", cwd=cwd) == "branch"
    assert scenario_state["git"]("rev-parse", "HEAD", cwd=cwd) == selected["head"]
    competing_checkout_untouched(scenario_state)


@pytest.mark.usefixtures("dashboard_dispatch")
def test_automerge_refuses_unpublished_work_in_detached_repair_checkout(
    scenario_state, monkeypatch, request
):
    from gh_work_state_fake import check_run

    from .steps.autodispatch import (
        at_published_head,
        competing_checkout_untouched,
        competing_issue_checkout,
        dashboard_linked_prs,
        rerun_checks_and_exit,
        wait_for,
    )

    dashboard_linked_prs(
        None, scenario_state, monkeypatch, request, "another pull request also closes"
    )
    competing_issue_checkout(scenario_state)
    github = scenario_state["github"]
    pr = github.pull_requests["owner/repo#9"]
    pr["review_decision"] = "APPROVED"
    pr["checks"][pr["head"]] = [check_run("tests", "FAILURE")]
    session = scenario_state["dashboard_session"]
    monkeypatch.setattr(
        session.backend.github_client,
        "fetch_worktree_head",
        lambda item: ("issue-1" if item.number == 10 else "branch", item.repo),
    )

    start = session.start_autodispatch_for_item(scenario_state["dashboard_item"])
    at_published_head(scenario_state)
    [(cwd, _, _, _)] = scenario_state["agent_launches"]
    assert session.toggle_automerge(start["id"])
    git = scenario_state["git"]
    git("switch", "--detach", cwd=cwd)
    local_work = Path(cwd) / "local.txt"
    local_work.write_text("Unpublished repair")
    rerun_checks_and_exit(scenario_state)

    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    entry = session.autodispatch_sessions()[0]
    assert pr["state"] == "OPEN", entry
    assert entry["status"] == "failed", entry
    assert f"Cannot verify worktree {cwd}" in entry["error"]
    assert "configure its upstream to the PR head branch" in entry["error"]
    assert local_work.read_text() == "Unpublished repair"
    assert not git("branch", "--show-current", cwd=cwd)
    assert git("rev-parse", "HEAD", cwd=cwd) == pr["head"]
    assert len(scenario_state["agent_launches"]) == 1
    assert not scenario_state.get("review_started")
    competing_checkout_untouched(scenario_state)


@pytest.mark.usefixtures("dashboard_dispatch")
def test_autodispatch_finishes_when_an_approved_pr_is_manually_merged_during_repair(
    scenario_state, monkeypatch, request
):
    from .steps.autodispatch import at_published_head, resumable_pull_request, wait_for

    resumable_pull_request(
        None, scenario_state, monkeypatch, request, "approved pull request with failing checks"
    )
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    pr = github.pull_requests["owner/repo#9"]
    monkeypatch.setattr(
        session.backend.github_client, "fetch_launch_context", lambda _: {"state": pr["state"]}
    )

    session.start_autodispatch(scope="owner/repo#ISSUE-1", automerge=True)
    at_published_head(scenario_state)
    pr["state"] = "MERGED"
    github.issues["owner/repo#1"]["state"] = "CLOSED"
    scenario_state["panes"].clear()

    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    entry = session.autodispatch_sessions()[0]
    assert entry["status"] == "finished", entry
    assert not scenario_state.get("review_started")


@pytest.mark.usefixtures("dashboard_dispatch")
def test_issue_start_keeps_first_pr_after_passing_review(scenario_state, monkeypatch, request):
    from gh_work_state_fake import check_run

    from .steps.autodispatch import pass_resumed_review, resumable_pull_request, wait_for

    resumable_pull_request(
        None, scenario_state, monkeypatch, request, "clean pull request awaiting review"
    )
    github = scenario_state["github"]
    other = github.add_pull_request("owner/repo#10", closes=("owner/repo#1",))
    other["checks"][other["head"]] = [check_run("tests", "FAILURE")]
    session = scenario_state["dashboard_session"]
    session.start_autodispatch(scope="owner/repo#ISSUE-1", automerge=True)
    pass_resumed_review(scenario_state)
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert session.autodispatch_sessions()[0]["status"] == "finished"
    assert not scenario_state.get("agent_launches")
