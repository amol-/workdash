import asyncio
import json
import os
import queue
import re
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from rich.cells import cell_len
from textual.widgets import DataTable, Static
from webob import Request

from bdd.steps.autodispatch import autodispatch_state as autodispatch_state
from bdd.steps.autodispatch import blocked_session, wait_for
from bdd.steps.common import make_work_item, wait_for_ui
from conftest import stub_session_dispatch
from gh_work_state_fake import HEAD_SHA, check_run, comment, install_fake_github, thread, todo_body
from workdash.autodispatch import AutodispatchCompletion
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.client import WorkdashControlClient
from workdash.control.httpserver.app import make_control_app
from workdash.control.session import (
    WorkdashControlError,
    WorkdashSession,
)
from workdash.github_client import GitHubClient
from workdash.launcher import Zellij
from workdash.models import WorkItem, WorkItemKind, WorkItemType
from workdash.tui.app import WorkdashApp
from workdash.tui.autodispatch import _MAX_PROGRESS_ERROR_WIDTH
from workdash.work_state import ReadyWork, ScopedReadyWork


def _issue_item(number: int) -> WorkItem:
    now = datetime.now(UTC)
    return WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=number,
        title="Fix the thing",
        created_at=now,
        updated_at=now,
        url=f"https://github.com/owner/repo/issues/{number}",
    )


def _clean_issue_state(item: WorkItem, **overrides):
    from dataclasses import replace

    from workdash.work_state import IssueWorkState

    return replace(
        IssueWorkState(
            item=item,
            is_open=True,
            has_sub_issues=False,
            has_open_descendants=False,
            blocked=False,
            open_pull_requests=(),
            merged_pull_requests=(),
        ),
        **overrides,
    )


def test_autodispatch_supervises_reminders_blocking_and_recovery(monkeypatch, tmp_path, capsys):
    from bdd.steps.autoclose import _install_supervision
    from bdd.steps.common import ensure_api_session
    from workdash.workdash import main

    real_monotonic = time.monotonic
    state = {}
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    session = ensure_api_session(state, [], tmp_path)
    _install_supervision(state, monkeypatch, tmp_path)
    started = session.start_autodispatch(scope="owner/repo", agent="codex")
    entry = session._autodispatch[started["id"]]
    try:
        deadline = real_monotonic() + 3
        while session.autodispatch_sessions()[0]["stage"] != "developing":
            assert entry.status == "running", entry.error
            assert real_monotonic() < deadline
            time.sleep(0.01)
        pane_id = f"terminal_{state['panes'][0]['id']}"
        assert state["agent_launches"][0][1] == "PROMPT"
        assert session.autodispatch_sessions()[0]["current_item"] == "owner/repo#ISSUE-42"
        for _ in range(40):
            state["clock"]["now"] += 30
            session.autoclose.poll_once()
        # The supervisor's nudges re-send the autonomous work instruction, which carries
        # the publishing rules but never the launch's decompose briefing.
        instruction = state["sent"][0][1]
        assert state["sent"] == [(pane_id, instruction)] * 3
        assert "AUTOSTART: ACT, PUBLISH AND VERIFY" in instruction
        assert "DECOMPOSE" not in instruction
        info = session.info()
        monkeypatch.setattr(
            "workdash.workdash.WorkdashControlClient",
            lambda *args, **kwargs: MagicMock(request=MagicMock(return_value=info)),
        )
        assert main(["info"]) == 0
        assert f"Autodispatch {entry.id} blocked" in capsys.readouterr().out
        for _ in range(10):
            state["clock"]["now"] += 30
            session.autoclose.poll_once()
        assert len(state["sent"]) == 3
        state["screen"] = "agent resumed work"
        session.autoclose.poll_once()
        assert session.info()["autodispatch_sessions"][0]["status"] == "running"
        for _ in range(10):
            state["clock"]["now"] += 30
            session.autoclose.poll_once()
        assert state["sent"] == [(pane_id, instruction)] * 4
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(timeout=3)
        assert not entry.thread.is_alive()


def test_dashboard_stops_only_selected_running_session(request, monkeypatch):
    autodispatch_state = request.getfixturevalue("autodispatch_state")
    session = autodispatch_state["session"]
    closed = MagicMock()
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.close_zellij_pane", closed)
    session.work_items = [_issue_item(1)]
    first = session.start_autodispatch(scope="owner/repo#ISSUE-1")["id"]
    second = session.start_autodispatch(scope="owner/repo#ISSUE-2")["id"]
    wait_for(lambda: len(autodispatch_state["panes"]) == 2)
    wait_for(
        lambda: all(entry["stage"] == "developing" for entry in session.autodispatch_sessions())
    )
    entries = {entry["id"]: entry for entry in session.autodispatch_sessions()}
    for session_id in (first, second):
        assert entries[session_id]["status"] == "running"
        assert entries[session_id]["elapsed_seconds"] >= 0

    selected_pane = entries[second]["pane_id"]

    async def run():
        focused = MagicMock()
        app = WorkdashApp(session=session, focus_callback=focused)
        async with app.run_test() as pilot:
            await pilot.press("shift+tab", "down", "f")
            focused.assert_called_once_with(selected_pane)
            await pilot.press("s")
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "owner/repo#2" not in progress.render().plain)
            assert "owner/repo#1" in progress.render().plain
            entries = {entry["id"]: entry for entry in session.autodispatch_sessions()}
            assert entries[first]["status"] == "running"
            assert entries[second]["status"] == "stopped"
            assert len(autodispatch_state["panes"]) == 2
            closed.assert_not_called()

    asyncio.run(run())


def test_dashboard_toggles_automerge_for_selected_blocked_session(monkeypatch, tmp_path):
    state = {}
    blocked_session(state, [], tmp_path, monkeypatch)
    session = state["api_session"]

    async def run():
        app = WorkdashApp(session=session)
        async with app.run_test() as pilot:
            await pilot.press("shift+tab", "m")
            assert session.autodispatch_sessions()[0]["automerge"] is True
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "[automerge]" in progress.render().plain)
            assert "blocked" in progress.render().plain

    asyncio.run(run())


def test_api_starts_reports_and_stops_session_without_closing_pane(monkeypatch):
    waits = queue.Queue()
    original_wait = threading.Event.wait

    def observe_wait(event, timeout=None):
        if threading.current_thread().name.startswith("autodispatch-"):
            waits.put(timeout)
        return original_wait(event, timeout)

    monkeypatch.setattr(threading.Event, "wait", observe_wait)
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        session,
        "dispatch_once",
        lambda **kwargs: {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
            "tab_name": "team",
            "launch_reason": "fix_ci",
        },
    )
    stub_session_dispatch(monkeypatch, session)
    panes = [{"id": 1, "title": "code_test", "exited": False}]
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: panes)
    monkeypatch.setattr(
        "workdash.control.session.launcher.zellij.load_zellij_panes", lambda _: panes
    )
    close_pane = MagicMock()
    monkeypatch.setattr("workdash.control.session.launcher.zellij.close_zellij_pane", close_pane)
    app = make_control_app(session)

    def request(endpoint, payload):
        req = Request.blank(
            f"/api/v0/{endpoint}",
            environ={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Workdash": version("workdash")},
            method="POST",
            content_type="application/json",
            body=json.dumps(payload).encode(),
        )
        resp = req.get_response(app)
        return resp.status_int, json.loads(resp.text)

    status, error = request("autodispatch", {"scope": "owner/repo", "group": "  "})
    assert status == 400 and error["error"]["code"] == "bad_request"
    status, error = request("autodispatch", {"scope": "owner/repo", "group": None})
    assert status == 400 and error["error"]["code"] == "bad_request"
    status, error = request("autodispatch", {"scope": "owner/repo", "automerge": "yes"})
    assert status == 400 and error["error"]["code"] == "bad_request"
    status, started = request(
        "autodispatch", {"scope": "owner/repo", "group": "team", "agent": "pi", "automerge": True}
    )
    assert status == 200
    session_id = started["result"]["id"]
    assert waits.get(timeout=2) == 30
    status, info = request("info", {})
    assert status == 200, info
    entry = info["result"]["autodispatch_sessions"][0]
    assert entry["id"] == session_id
    assert entry["automerge"] is True
    assert (entry["scope"], entry["group"], entry["agent"], entry["current_item"]) == (
        "owner/repo",
        "team",
        "pi",
        "owner/repo#ISSUE-1",
    )
    assert entry["selected_group"] == "team"
    assert entry["stage"] == "developing"
    assert entry["iteration"] == 1
    assert entry["launch_reason"] == "fix_ci"
    status, stopped = request("autodispatch_stop", {"id": session_id})
    assert status == 200 and stopped["result"]["status"] == "stopped"
    thread = session._autodispatch[session_id].thread
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert session.take_completed_autodispatch_items() == {"owner/repo#ISSUE-1"}
    assert panes == [{"id": 1, "title": "code_test", "exited": False}]
    close_pane.assert_not_called()


@pytest.mark.parametrize("group", [None, "team"])
def test_api_dispatches_real_ready_work_until_no_issues_remain(monkeypatch, tmp_path, group):
    github = install_fake_github(monkeypatch)
    issues = [github.add_issue(f"owner/repo#{n}") for n in (1, 2)]
    now = datetime.now(UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=n,
            title=f"Issue {n}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/issues/{n}",
        )
        for n in (1, 2)
    ]
    panes = []
    launches = []

    def worktree(_workdir, item, **_kwargs):
        return str(tmp_path / f"owner_repo_{item.number}")

    def launch(repo, prompt, **kwargs):
        repo = Path(repo)
        pane = {"id": len(launches) + 1, "title": f"code_{repo.name}", "pane_cwd": str(repo)}
        launches.append((repo, prompt, kwargs))
        panes.append(pane)
        return SimpleNamespace(
            session="workdash",
            pane_id=f"terminal_{pane['id']}",
            pane_title=pane["title"],
            cwd=str(repo),
        )

    monkeypatch.setattr("workdash.control.session.existing_worktree_path", worktree)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", worktree)
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda _, **kwargs: None)
    from workdash.github_client import GitHubClient

    github_client = GitHubClient()
    original_run = subprocess.run
    launch_reads = []

    def run(command, *args, **kwargs):
        if command[:3] == ["gh", "issue", "view"]:
            launch_reads.append(command)
            if len(launch_reads) == 1:
                raise subprocess.CalledProcessError(1, command, stderr="HTTP 503")
            return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    polls = queue.Queue()

    def load_panes(_):
        if threading.current_thread().name.startswith("autodispatch-") and panes:
            polls.put(None)
        return list(panes)

    monkeypatch.setattr("workdash.control.session.launcher.zellij.load_zellij_panes", load_panes)
    monkeypatch.setattr("workdash.agent_execution.executor.launch", launch)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            workdir=str(tmp_path),
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(github_client=github_client),
        work_items=items,
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "review", MagicMock(return_value={"status": "nothing_to_review"}))
    app = make_control_app(session)
    request = Request.blank(
        "/api/v0/autodispatch",
        environ={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Workdash": version("workdash")},
        method="POST",
        content_type="application/json",
        body=json.dumps(
            {"scope": "owner/repo", "agent": "pi", **({"group": group} if group else {})}
        ).encode(),
    )
    response = request.get_response(app)
    assert response.status_int == 200
    session_id = json.loads(response.text)["result"]["id"]

    def wait_for(item=None, status="running"):
        deadline = time.monotonic() + 3
        while True:
            entry = session.autodispatch_sessions()[0]
            assert entry["status"] != "failed", entry["error"]
            if entry["status"] == status and entry["current_item"] == item:
                return entry
            assert time.monotonic() < deadline, entry
            time.sleep(0.01)

    try:
        entry = wait_for("owner/repo#ISSUE-1")
        assert entry["id"] == session_id and entry["group"] == group
        assert (
            entry["selected_group"],
            entry["stage"],
            entry["launch_reason"],
            entry["iteration"],
        ) == (group or "repo", "developing", "implement", 1)
        assert [work["issue_id"] for work in session.ready(scope="owner/repo")["items"]] == [
            "owner/repo#ISSUE-2"
        ]
        while not polls.empty():
            polls.get_nowait()
        polls.get(timeout=3)
        polls.get(timeout=3)
        assert len(launch_reads) == 2
        assert len(launches) == 1 and launches[0][2]["group"] == (group or "repo")
        panes.clear()
        deadline = time.monotonic() + 3
        while len(launches) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert launches[1][0].name == "owner_repo_1"
        while not polls.empty():
            polls.get_nowait()
        polls.get(timeout=3)
        polls.get(timeout=3)
        issues[0]["state"] = "CLOSED"
        panes.clear()
        entry = wait_for("owner/repo#ISSUE-2")
        assert entry["iteration"] == 3
        assert len(launches) == 3 and launches[2][2]["group"] == (group or "repo")
        assert [launch[0].name for launch in launches] == [
            "owner_repo_1",
            "owner_repo_1",
            "owner_repo_2",
        ]
        assert all("AUTOSTART: ACT" in launch[1] for launch in launches)
        issues[1]["state"] = "CLOSED"
        panes.clear()
        wait_for(status="finished")
        assert len(launches) == 3
    finally:
        session.stop_autodispatch_sessions()


def test_autodispatch_briefs_the_launched_agent_to_decompose_the_dispatched_issue(
    monkeypatch, tmp_path
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    item = _issue_item(1)
    panes = []
    launches = []

    def worktree(_workdir, work_item, **_kwargs):
        return str(tmp_path / f"owner_repo_{work_item.number}")

    def launch(repo, prompt, **kwargs):
        repo = Path(repo)
        pane = {"id": len(launches) + 1, "title": f"code_{repo.name}", "pane_cwd": str(repo)}
        launches.append((repo, prompt))
        panes.append(pane)
        return SimpleNamespace(
            session="workdash",
            pane_id=f"terminal_{pane['id']}",
            pane_title=pane["title"],
            cwd=str(repo),
        )

    monkeypatch.setattr("workdash.control.session.existing_worktree_path", worktree)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", worktree)
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda _, **kwargs: None)
    monkeypatch.setattr(
        "workdash.control.session.launcher.zellij.load_zellij_panes", lambda _: list(panes)
    )
    monkeypatch.setattr("workdash.agent_execution.executor.launch", launch)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            workdir=str(tmp_path),
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "review", MagicMock(return_value={"status": "nothing_to_review"}))
    try:
        session.start_autodispatch(scope="owner/repo", agent="pi")
        deadline = time.monotonic() + 3
        while not launches:
            assert session.autodispatch_sessions()[0]["status"] != "failed"
            assert time.monotonic() < deadline
            time.sleep(0.01)

        prompt = " ".join(launches[0][1].split())
        assert "AUTOSTART: ACT" in prompt
        assert prompt.count("DECOMPOSE") == 1
        assert (
            'workdash create owner/repo#ISSUE-1 --repo owner/repo --title "..." --body-file -'
            in prompt
        )
    finally:
        session.stop_autodispatch_sessions()


def test_autodispatch_uses_each_implementation_repository_group(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/parent#1", state="CLOSED")
    github.add_issue("owner/first#2", parent="owner/parent#1")
    github.add_issue("owner/second#3", parent="owner/parent#1")
    github.add_pull_request(
        "owner/implementation#51", closes=("owner/second#3",), mergeable="CONFLICTING"
    )
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser", agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}
        ),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    launches = []
    panes = []

    def code(**kwargs):
        launches.append(kwargs)
        panes.append({"id": len(launches)})
        return {
            "status": "launched",
            "item_id": kwargs["target"],
            "pane_id": f"terminal_{len(launches)}",
            "session": "workdash",
        }

    monkeypatch.setattr(session, "code", code)
    monkeypatch.setattr(session, "review", MagicMock(return_value={"status": "nothing_to_review"}))
    monkeypatch.setattr(
        "workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: list(panes)
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)

    try:
        session.start_autodispatch(scope="owner/parent#1")
        wait_for(
            lambda: (
                bool(launches)
                and session.autodispatch_sessions()[0]["selected_group"] == launches[0]["group"]
            )
        )
        target = launches[0]["target"]
        issue = github.issues[target.replace("#ISSUE-", "#")]
        issue["state"] = "CLOSED"
        panes.clear()
        wait_for(
            lambda: (
                len(launches) == 2
                and session.autodispatch_sessions()[0]["selected_group"] == launches[1]["group"]
            )
        )
        assert {launch["target"]: launch["group"] for launch in launches} == {
            "owner/first#ISSUE-2": "first",
            "owner/second#ISSUE-3": "implementation",
        }
        assert session.autodispatch_sessions()[0]["group"] is None
    finally:
        session.stop_autodispatch_sessions()


@pytest.mark.parametrize("targeted_todo", [False, True])
def test_dashboard_refreshes_elapsed_time_and_shows_real_ci_dispatch(
    monkeypatch, tmp_path, targeted_todo
):
    github = install_fake_github(monkeypatch)
    issue = "testuser/todos#1" if targeted_todo else "owner/repo#1"
    github.add_issue(issue, body=todo_body("owner/repo") if targeted_todo else "")
    github.add_pull_request(
        "owner/repo#51",
        closes=(issue,),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    client = GitHubClient()
    entered, release = threading.Event(), threading.Event()

    def fetch_head(_item):
        if targeted_todo:
            entered.set()
            assert release.wait(5)
        return "branch", "owner/repo"

    monkeypatch.setattr(client, "fetch_launch_context", lambda _: {})
    monkeypatch.setattr(client, "fetch_worktree_head", fetch_head)
    worktree = str(tmp_path / "owner_repo_1")
    monkeypatch.setattr("workdash.control.session.existing_worktree_path", lambda *a, **k: worktree)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", lambda *a, **k: worktree)
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda *a, **k: None)
    panes = []
    prompts = []

    def launch(repo, prompt, **kwargs):
        prompts.append(prompt)
        panes.append({"id": 1, "title": "code_owner_repo_1", "pane_cwd": str(repo)})
        return SimpleNamespace(
            session="workdash", pane_id="terminal_1", pane_title=panes[0]["title"], cwd=str(repo)
        )

    monkeypatch.setattr("workdash.launcher.zellij.load_zellij_panes", lambda _: list(panes))
    monkeypatch.setattr("workdash.agent_execution.executor.launch", launch)
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            todo_repository="testuser/todos",
            workdir=str(tmp_path),
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(github_client=client),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    session.git = MagicMock()
    session.git.has_unpublished_work.return_value = False
    scope = "https://github.com/testuser/todos/issues/1" if targeted_todo else "owner/repo"
    session.start_autodispatch(scope=scope, group="project" if targeted_todo else None)
    app = WorkdashApp(session=session)

    async def exercise():
        if targeted_todo:
            assert await asyncio.to_thread(entered.wait, 2)
        async with app.run_test(size=(120, 30)) as pilot:
            if targeted_todo:
                rows = [strip.text for strip in app.screen._compositor.render_strips()]
                assert any("project  testuser/todos#1  checking  1/" in row for row in rows), rows
                release.set()
            deadline = time.monotonic() + 5
            initial = None
            while time.monotonic() < deadline:
                rows = [strip.text for strip in app.screen._compositor.render_strips()]
                row = next((row for row in rows if "fix ci" in row), "")
                if targeted_todo and row:
                    assert "project  testuser/todos#1  developing (fix ci)  1/" in row
                    assert "owner/repo#ISSUE-WT1" not in row
                match = re.search(r"1/(\d+)s", row)
                if match:
                    elapsed = int(match.group(1))
                    if initial is None:
                        initial = elapsed
                    elif elapsed > initial:
                        return
                await pilot.pause(0.1)
            pytest.fail(f"Dashboard did not show advancing CI dispatch: {rows}")

    try:
        asyncio.run(exercise())
        assert len(prompts) == 1 and "tests" in prompts[0]
        entry = session.autodispatch_sessions()[0]
        assert (entry["current_item"], entry["launch_reason"]) == (
            "owner/repo#ISSUE-WT1" if targeted_todo else "owner/repo#ISSUE-1",
            "fix_ci",
        )
    finally:
        release.set()
        session.stop_autodispatch_sessions()
        next(iter(session._autodispatch.values())).thread.join(timeout=3)


def test_elapsed_time_tracks_the_current_iteration_and_total_duration(
    monkeypatch, autodispatch_state
):
    session = autodispatch_state["session"]
    session.config.workdir = None
    clock = [1000.0]
    # A fake clock makes the elapsed-time assertions exact.
    monkeypatch.setattr("workdash.autodispatch.time", SimpleNamespace(monotonic=lambda: clock[0]))
    panes = autodispatch_state["panes"]
    checks = []

    def dispatch(**kwargs):
        checks.append(session.autodispatch_sessions()[0])
        if len(checks) == 3:
            return {"status": "no_ready_task"}
        clock[0] += 15
        pane = f"terminal_{len(checks)}"
        panes.append({"id": len(checks), "title": pane})
        return {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": pane,
            "cwd": "/worktree",
            "session": "workdash",
        }

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    session.start_autodispatch(scope="owner/repo")
    wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "developing")
    clock[0] += 120
    panes.clear()
    wait_for(
        lambda: (
            (entry := session.autodispatch_sessions()[0])["iteration"] == 2
            and entry["stage"] == "developing"
        )
    )
    checking = checks[1]
    assert (checking["iteration"], checking["stage"], checking["elapsed_seconds"]) == (
        2,
        "checking",
        0,
    )
    entry = session.autodispatch_sessions()[0]
    assert entry["current_item"] == "owner/repo#ISSUE-1"
    assert entry["elapsed_seconds"] == 15
    panes.clear()
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
    assert session.autodispatch_sessions()[0]["elapsed_seconds"] == 150


@pytest.mark.parametrize("group", [None, "team"])
def test_checking_progress_before_first_launch(monkeypatch, group):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    entered, release = threading.Event(), threading.Event()

    def dispatch(**kwargs):
        entered.set()
        assert release.wait(3)
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    session.start_autodispatch(scope="owner/repo", group=group)
    try:
        assert entered.wait(3)
        entry = session.autodispatch_sessions()[0]
        assert (entry["selected_group"], entry["stage"], entry["iteration"]) == (
            group,
            "checking",
            1,
        )
    finally:
        release.set()
        next(iter(session._autodispatch.values())).thread.join(timeout=3)


@pytest.mark.parametrize("group", [None, "team"])
def test_checking_next_task_retains_previous_group(monkeypatch, group):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    entered, release = threading.Event(), threading.Event()
    calls = 0

    def dispatch(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "group": "previous-task",
                "pane_id": "terminal_1",
                "session": "workdash",
            }
        entered.set()
        assert release.wait(3)
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr(session, "review", MagicMock(return_value={"status": "nothing_to_review"}))
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    session.start_autodispatch(scope="owner/repo", group=group)
    thread = next(iter(session._autodispatch.values())).thread
    try:
        assert entered.wait(3)
        entry = session.autodispatch_sessions()[0]
        assert (
            entry["stage"],
            entry["iteration"],
            entry["current_item"],
            entry["selected_group"],
        ) == (
            "checking",
            2,
            # The previous item stays advertised while the next task is checked.
            "owner/repo#ISSUE-1",
            "previous-task",
        )
    finally:
        release.set()
        thread.join(timeout=3)
    assert not thread.is_alive()


def test_failed_pane_lookup_fails_session_without_dispatching_again(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = MagicMock(
        return_value={
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
        }
    )
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr(
        "workdash.autodispatch.launcher.zellij.load_zellij_panes",
        MagicMock(side_effect=RuntimeError("unavailable")),
    )
    session.start_autodispatch(scope="owner/repo", group="team")
    deadline = time.monotonic() + 2
    while session.autodispatch_sessions()[0]["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    entry = session.autodispatch_sessions()[0]
    assert entry["status"] == "failed" and "unavailable" in entry["error"]
    assert dispatch.call_count == 1


def test_blocked_session_does_not_poll_for_pane_disappearance(monkeypatch):
    polled = threading.Event()
    original_wait = threading.Event.wait
    waits = 0

    def controlled_wait(event, timeout=None):
        nonlocal waits
        if threading.current_thread().name.startswith("autodispatch-"):
            waits += 1
            if waits == 1:
                return False
            polled.set()
        return original_wait(event, timeout)

    monkeypatch.setattr(threading.Event, "wait", controlled_wait)
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        session,
        "dispatch_once",
        MagicMock(
            return_value={
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "pane_id": "terminal_1",
                "session": "workdash",
            }
        ),
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr(session.autoclose, "blocked", lambda *_: True)
    load_panes = MagicMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", load_panes)
    started = session.start_autodispatch(scope="owner/repo")
    entry = session._autodispatch[started["id"]]
    try:
        assert polled.wait(2), entry.error
        assert session.autodispatch_sessions()[0]["status"] == "blocked"
        load_panes.assert_not_called()
    finally:
        session.stop_autodispatch_sessions()
        entry.thread.join(timeout=3)
        assert not entry.thread.is_alive()


def test_one_empty_pane_listing_does_not_end_supervision(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        session,
        "dispatch_once",
        MagicMock(
            side_effect=[
                {
                    "status": "launched",
                    "item_id": "owner/repo#ISSUE-1",
                    "pane_id": "terminal_1",
                    "session": "workdash",
                },
                {"status": "no_ready_task"},
            ]
        ),
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    listings = [[], [{"id": 1}], [{"id": 1}], [], []]
    polls = 0

    def load_panes(_session):
        nonlocal polls
        polls += 1
        return listings.pop(0) if listings else []

    review = MagicMock(return_value={"status": "started"})
    monkeypatch.setattr(session, "review", review)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", load_panes)
    session.start_autodispatch(scope="owner/repo")
    deadline = time.monotonic() + 3
    while session.autodispatch_sessions()[0]["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert session.autodispatch_sessions()[0]["status"] == "finished"
    # The pane counts as gone only after two consecutive listings miss it, so the empty
    # listing while the agent was still working did not end supervision.
    assert polls == 5
    review.assert_called_once()


def test_dispatch_reports_a_failed_linked_issue_lookup_as_a_github_error():
    now = datetime.now(UTC)
    pull_request = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=9,
        title="Authored pull request",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/9",
    )
    github_client = MagicMock()
    github_client.fetch_linked_issues_for_pull_request.side_effect = RuntimeError(
        "Could not resolve to a Repository with the name 'owner/repo'."
    )
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(github_client=github_client),
        work_items=[pull_request],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )

    with pytest.raises(WorkdashControlError) as raised:
        session.start_autodispatch_for_item(pull_request)

    assert (raised.value.code, raised.value.status) == ("github_error", HTTPStatus.BAD_GATEWAY)
    assert str(raised.value) == (
        "GitHub lookup for 'owner/repo#PR-9' failed: "
        "Could not resolve to a Repository with the name 'owner/repo'."
    )
    assert session.autodispatch_sessions() == []


async def _choose_open(pilot, opened: list) -> None:
    """Pick the view menu's open choice and wait for the open callback to run."""
    count = len(opened)
    await pilot.press("v")
    await pilot.press("o")
    for _ in range(20):
        await pilot.pause()
        if len(opened) > count:
            return


def _tui_session(*items: WorkItem) -> MagicMock:
    """Return a fake session whose dashboard shows the given work items."""

    session = MagicMock()
    session.work_items = list(items)
    session.suggestion_markers = {}
    session.busy_message.return_value = None
    session.config.configured_code_agents.return_value = ["pi"]
    session.config.configured_analyze_agents.return_value = ["pi"]
    return session


def _started_session(
    session_id: str, scope: str, *, current_item: str | None = None
) -> dict[str, object]:
    """Return the snapshot the session returns when a dispatch starts."""

    return {
        "id": session_id,
        "status": "running",
        "scope": scope,
        "current_item": current_item,
        "selected_group": None,
        "stage": "checking",
        "launch_reason": None,
        "iteration": 0,
        "elapsed_seconds": 0,
    }


def _visible_task() -> WorkItem:
    now = datetime.now(UTC)
    return WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=42,
        title="Visible task",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/42",
    )


@pytest.mark.parametrize(
    "scope",
    [
        "https://github.com/owner/a/issues/1",
        "http://github.com/owner/a/issues/1/comments?view=all#note",
        "https://github.com/owner/a/issues/1?x=1#note",
        "owner/a#001",
        "owner/a#ISSUE-001",
    ],
)
def test_tui_shows_running_sessions_and_remains_interactive(scope):
    session = _tui_session(_visible_task())
    session.autodispatch_sessions.return_value = [
        {
            "id": "first",
            "status": "running",
            "scope": scope,
            "group": "first",
            "current_item": "owner/a#ISSUE-1",
            "elapsed_seconds": 5,
            "selected_group": "first",
            "stage": "developing",
            "launch_reason": "fix_ci",
            "iteration": 1,
        },
        {
            "id": "second",
            "status": "running",
            "scope": "owner/b",
            "group": None,
            "current_item": "owner/b#ISSUE-2",
            "elapsed_seconds": 10,
            "selected_group": None,
            "stage": "checking",
            "launch_reason": None,
            "iteration": 2,
        },
    ]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            progress = app.query_one("#autodispatch-progress", Static)
            lines = progress.render().plain.splitlines()
            first = next(line for line in lines if "first" in line)
            assert first.count("owner/a#1") == 1 and "1/5s" in first and "fix ci" in first
            assert "scope:" not in first and "item:" not in first
            assert any(
                "automatic" in line
                and "scope: owner/b" in line
                and "item: owner/b#2" in line
                and "2/10s" in line
                and "checking" in line
                for line in lines
            )
            table = app.query_one("#work-items", DataTable)
            assert str(table.get_row_at(0)[2]) == "Visible task"
            assert progress.region.y < table.region.y
            await pilot.press("/")
            assert len(app.screen_stack) > 1

    asyncio.run(exercise())


def test_tui_reports_the_failure_of_the_session_the_user_started():
    session = _tui_session(_visible_task())
    running = {
        "id": "session-1",
        "status": "running",
        "scope": "owner/repo#ISSUE-42",
        "group": None,
        "current_item": None,
        "elapsed_seconds": 1,
        "selected_group": None,
        "stage": "checking",
        "launch_reason": None,
        "iteration": 1,
    }

    def start(*args, **kwargs):
        session.autodispatch_sessions.return_value = [running]
        return running

    session.start_autodispatch_for_item.side_effect = start
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            await pilot.press("d", "1", "n")
            assert footer.render().plain == (
                "Started autodispatch for owner/repo#ISSUE-42: session-1."
            )
            # Another action replaces the footer before the session fails.
            await pilot.press("r")
            assert footer.render().plain == "Refresh skipped."
            session.autodispatch_completed_callback(
                AutodispatchCompletion(
                    "session-1",
                    running["scope"],
                    1,
                    error="\x1b[31mGitHub\x1b[0m\nunavailable",
                )
            )
            await pilot.pause()
            assert footer.render().plain == "Dispatch failed: GitHub unavailable (owner/repo#42)"

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (None, "no work available to dispatch"),
        ("GitHub unavailable", "failed: GitHub unavailable"),
    ],
)
def test_dispatch_outcome_is_visible_on_narrow_screen(error, expected):
    session = _tui_session(_visible_task())
    scope = "owner/" + "long-repository-name" * 4
    session.start_autodispatch_for_item.return_value = {"id": "a", "scope": scope}
    running = {
        "id": "a",
        "status": "running",
        "scope": scope,
        "current_item": None,
        "elapsed_seconds": 1,
        "selected_group": None,
        "stage": "checking",
        "launch_reason": None,
        "iteration": 1,
    }
    session.autodispatch_sessions.return_value = [running]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test(size=(45, 24)) as pilot:
            await pilot.press("d", "1", "n")
            session.autodispatch_completed_callback(
                AutodispatchCompletion("a", scope, 1, error=error)
            )
            await pilot.pause()
            footer = app.query_one("#status-footer", Static)
            displayed = app.screen._compositor.render_strips()[footer.region.y].text
            assert expected in displayed

    asyncio.run(exercise())


def test_tui_reports_overlapping_dispatch_outcomes(monkeypatch):
    first, second = _issue_item(41), _issue_item(42)
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[first, second],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    release_failure, release_empty = threading.Event(), threading.Event()

    def dispatch(*, scope, **kwargs):
        if scope == "owner/repo#ISSUE-41":
            assert release_failure.wait(5)
            raise RuntimeError("GitHub unavailable")
        assert release_empty.wait(5)
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: None)
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    app = WorkdashApp(session=session)
    poll_progress = app.autodispatch_panel._poll_autodispatch_progress
    monkeypatch.setattr(app.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)
    status = MagicMock(wraps=app.update_status)
    monkeypatch.setattr(app, "update_status", status)

    async def exercise():
        async with app.run_test():
            status.reset_mock()
            footer = app.query_one("#status-footer", Static)
            session.start_autodispatch_for_item(first)
            session.start_autodispatch_for_item(second)
            assert [entry["status"] for entry in session.autodispatch_sessions()] == [
                "running",
                "running",
            ]
            # Both workers must publish before the UI processes either notice.
            for release, entry in zip(
                (release_failure, release_empty), session._autodispatch.values()
            ):
                release.set()
                entry.thread.join(timeout=3)
                assert not entry.thread.is_alive()
            failure = "Dispatch failed: GitHub unavailable (owner/repo#41)"
            empty = "Dispatch: no work available to dispatch. (owner/repo#42)"
            await wait_for_ui(lambda: footer.render().plain == failure)
            await wait_for_ui(lambda: footer.render().plain == empty)
            await poll_progress()
            progress = app.query_one("#autodispatch-progress", Static).render().plain
            assert "No work available to dispatch: owner/repo#42" in progress
            assert "Failed: GitHub unavailable (owner/repo#41)" in progress
            session.autodispatch_completed_callback(
                AutodispatchCompletion("next", "owner/repo#43", 1)
            )
            next_notice = "Dispatch: no work available to dispatch. (owner/repo#43)"
            await wait_for_ui(lambda: footer.render().plain == next_notice)
            assert status.call_args_list == [call(failure), call(empty), call(next_notice)]

    try:
        asyncio.run(exercise())
    finally:
        release_failure.set()
        release_empty.set()
        for entry in session._autodispatch.values():
            entry.thread.join(timeout=5)


def test_tui_does_not_reannounce_the_session_it_started():
    session = _tui_session(_visible_task())
    sessions: list[dict[str, object]] = []

    def start(_item, *, agent, automerge) -> dict[str, object]:
        started = _started_session("session-1", "owner/repo#ISSUE-42")
        sessions.append(started)
        return started

    session.autodispatch_sessions.side_effect = lambda: list(sessions)
    session.start_autodispatch_for_item.side_effect = start
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            await pilot.press("d", "1", "n")
            assert (
                footer.render().plain == "Started autodispatch for owner/repo#ISSUE-42: session-1."
            )
            app.update_status("Other status")
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "owner/repo#42" in progress.render().plain)
            await pilot.pause()
            assert footer.render().plain == "Other status"

    asyncio.run(exercise())


def test_tui_reports_a_dispatch_that_cannot_start():
    session = _tui_session(_visible_task())
    session.autodispatch_sessions.return_value = []
    session.start_autodispatch_for_item.side_effect = RuntimeError("linked issue lookup denied")
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            await pilot.press("d", "1", "n")
            for _ in range(100):
                await pilot.pause(0.02)
                if "Dispatch failed" in footer.render().plain:
                    break
            assert footer.render().plain == "Dispatch failed: linked issue lookup denied"

    asyncio.run(exercise())


def test_tui_limits_old_failures_without_hiding_running_sessions():
    session = _tui_session()
    session.autodispatch_sessions.return_value = [
        {
            "id": str(i),
            "status": "failed",
            "scope": f"owner/failure-{i}",
            "group": None,
            "current_item": None,
            "elapsed_seconds": 1,
            "error": "dispatch failed",
        }
        for i in range(10)
    ] + [
        {
            "id": "active",
            "status": "running",
            "scope": "owner/active",
            "group": None,
            "current_item": "owner/active#ISSUE-1",
            "elapsed_seconds": 2,
            "selected_group": None,
            "stage": "checking",
            "launch_reason": None,
            "iteration": 1,
        }
    ]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test():
            lines = app.query_one("#autodispatch-progress", Static).render().plain.splitlines()
            assert any("owner/active" in line for line in lines)
            for i in range(7, 10):
                assert any(
                    f"owner/failure-{i}" in line and "dispatch failed" in line for line in lines
                )
            assert not any("owner/failure-6" in line for line in lines)
            assert app.query_one("#work-items", DataTable).region.height > 0

    asyncio.run(exercise())


@pytest.mark.parametrize("width", [40, 80])
def test_tui_short_dashboard_scrolls_progress_and_keeps_table_visible(width):
    session = _tui_session(_visible_task())
    session.autodispatch_sessions.return_value = [
        {
            "id": str(i),
            "status": "failed",
            "scope": f"owner/f{i}",
            "group": None,
            "current_item": None,
            "elapsed_seconds": 1,
            "error": "dispatch failed",
        }
        for i in range(3)
    ]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test(size=(width, 6)) as pilot:
            await pilot.pause()
            assert app.query_one("#work-items", DataTable).region.height >= 2
            assert any("IS 42" in strip.text for strip in app.screen._compositor.render_strips())
            assert "owner/f0" in app.export_screenshot()
            assert "owner/f2" not in app.export_screenshot()
            await pilot.press("shift+tab", "end")
            assert "owner/f2" in app.export_screenshot()
            assert any("IS 42" in strip.text for strip in app.screen._compositor.render_strips())

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "scope", ["owner/repo#42", "owner/really-long-repository-name-for-production#42"]
)
def test_tui_long_failure_shows_scope_and_reason_at_80_columns(scope):
    session = _tui_session(_visible_task())
    session.start_autodispatch_for_item.return_value = {"id": "a", "scope": scope}
    running = {
        "id": "a",
        "status": "running",
        "scope": scope,
        "current_item": None,
        "elapsed_seconds": 1,
        "selected_group": None,
        "stage": "checking",
        "launch_reason": None,
        "iteration": 1,
    }
    session.autodispatch_sessions.return_value = [running]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("d", "1", "n")
            failed = {**running, "status": "failed", "error": "GitHub unavailable " * 20}
            session.autodispatch_sessions.return_value = [failed]
            session.autodispatch_completed_callback(
                AutodispatchCompletion("a", scope, 1, error=failed["error"])
            )
            progress_widget = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "Failed:" in progress_widget.render().plain)
            await pilot.pause()
            rows = [strip.text for strip in app.screen._compositor.render_strips()]
            progress = next(row for row in rows if "Failed:" in row)
            footer = next(row for row in rows if "Dispatch failed:" in row)
            for row in (progress, footer):
                assert "owner/" in row
                assert "#42" in row
                assert "GitHub unavailable" in row
                assert "…" in row

    asyncio.run(exercise())


def test_tui_narrow_failure_keeps_the_issue_number():
    session = _tui_session(_visible_task())
    session.autodispatch_sessions.return_value = [
        {
            "id": "a",
            "status": "failed",
            "scope": "owner/repo#42",
            "group": None,
            "current_item": None,
            "elapsed_seconds": 1,
            "error": "GitHub unavailable " * 20,
        }
    ]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test(size=(40, 24)):
            rows = [strip.text for strip in app.screen._compositor.render_strips()]
            progress = next(row for row in rows if "Failed:" in row)
            assert "#42" in progress
            assert "GitHub unavailable" in progress

    asyncio.run(exercise())


def test_tui_narrow_failure_footer_keeps_the_issue_number():
    session = _tui_session(_visible_task())
    session.start_autodispatch_for_item.return_value = {"id": "a", "scope": "owner/repo#42"}
    running = {
        "id": "a",
        "status": "running",
        "scope": "owner/repo#42",
        "current_item": None,
        "elapsed_seconds": 1,
        "selected_group": None,
        "stage": "checking",
        "launch_reason": None,
        "iteration": 1,
    }
    session.autodispatch_sessions.return_value = [running]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test(size=(40, 24)) as pilot:
            await pilot.press("d", "1", "n")
            session.autodispatch_completed_callback(
                AutodispatchCompletion("a", "owner/repo#42", 1, error="GitHub unavailable " * 20)
            )
            await pilot.pause()
            footer = app.query_one("#status-footer", Static).render().plain
            assert "#42" in footer
            assert cell_len(footer) <= 40

    asyncio.run(exercise())


def test_tui_long_failures_leave_room_for_work_items():
    session = _tui_session(_visible_task())
    error = "dispatch failed " + "long error " * 80 + "\nmore details"
    session.autodispatch_sessions.return_value = [
        {
            "id": str(i),
            "status": "failed",
            "scope": f"owner/failure-{i}",
            "group": None,
            "current_item": None,
            "elapsed_seconds": 1,
            "error": error,
        }
        for i in range(3)
    ]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test(size=(80, 24)):
            table = app.query_one("#work-items", DataTable)
            assert str(table.get_row_at(0)[2]) == "Visible task"
            assert table.region.height > 0
            assert app.query_one("#autodispatch-progress", Static).region.height == 3

    asyncio.run(exercise())


def test_tui_progress_keeps_a_failed_error_on_one_plain_line():
    session = _tui_session()
    error = "first line\n\x1b[31msecond line\x1b[0m\n" + "x" * 200
    session.autodispatch_sessions.return_value = [
        {
            "id": "session-1",
            "status": "failed",
            "scope": "owner/repo",
            "group": None,
            "current_item": "owner/repo#ISSUE-1",
            "elapsed_seconds": 2,
            "selected_group": None,
            "stage": "checking",
            "launch_reason": None,
            "iteration": 1,
            "error": error,
        }
    ]
    app = WorkdashApp(session=session)

    async def exercise():
        # Wide enough that the row is not clipped by the screen, so the assertion below
        # proves the truncation rather than the terminal width.
        async with app.run_test(size=(200, 24)):
            region = app.query_one("#autodispatch-progress", Static).region
            [progress] = app.screen._compositor.render_strips()[region.y : region.bottom]
            truncated = ("first line second line " + "x" * 200)[: _MAX_PROGRESS_ERROR_WIDTH - 1]
            assert f"Failed: {truncated}…" in progress.text
            assert "\x1b" not in progress.text

    asyncio.run(exercise())


def test_client_reports_when_issue_session_disappears_during_first_check(monkeypatch):
    client = WorkdashControlClient()
    request = MagicMock(
        side_effect=[
            {"id": "abc", "issue_scope": True, "initial_check_complete": False},
            {"session": None},
        ]
    )
    monkeypatch.setattr(client, "request", request)

    assert client.start_autodispatch("owner/repo#1") is None
    assert request.call_args_list == [
        call("autodispatch", {"scope": "owner/repo#1", "agent": None}),
        call("autodispatch_status", {"id": "abc"}),
    ]


def test_cli_starts_and_stops_through_server(monkeypatch, capsys):
    from workdash.workdash import main

    request = MagicMock(
        side_effect=[
            {"id": "abc", "status": "running", "scope": "owner/repo", "group": "team"},
            {"id": "abc", "status": "stopped", "scope": "owner/repo", "group": "team"},
        ]
    )
    monkeypatch.setattr(WorkdashControlClient, "request", request)
    assert (
        main(
            [
                "autodispatch",
                "owner/repo",
                "--group",
                "team",
                "--agent",
                "pi",
                "--automerge",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == "abc"
    request.assert_called_with(
        "autodispatch",
        {
            "scope": "owner/repo",
            "group": "team",
            "agent": "pi",
            "automerge": True,
        },
    )
    assert main(["autodispatch-stop", "abc"]) == 0
    request.assert_called_with("autodispatch_stop", {"id": "abc"})
    assert "stopped" in capsys.readouterr().out


def test_cli_omits_group_and_reports_automatic_group(monkeypatch, capsys):
    from workdash.workdash import main

    request = MagicMock(
        return_value={"id": "abc", "status": "running", "scope": "owner/repo", "group": None}
    )
    monkeypatch.setattr(WorkdashControlClient, "request", request)
    assert main(["autodispatch", "owner/repo"]) == 0
    request.assert_called_with("autodispatch", {"scope": "owner/repo", "agent": None})
    assert "None" not in capsys.readouterr().out


def test_info_reports_automatic_group_without_none(capsys):
    from workdash.workdash import _print_pane_info

    _print_pane_info(
        {
            "session": "workdash",
            "panes": [],
            "autodispatch_sessions": [
                {
                    "id": "abc",
                    "status": "running",
                    "scope": "owner/repo",
                    "group": None,
                    "selected_group": None,
                    "current_item": None,
                    "stage": "checking",
                    "launch_reason": None,
                    "iteration": 1,
                    "elapsed_seconds": 1,
                }
            ],
        }
    )
    output = capsys.readouterr().out
    assert "group=automatic" in output and "None" not in output


@pytest.mark.parametrize(
    "items, expected_launches, expected_status",
    [
        (["1"] * 10, 9, "failed"),
        (["1"] * 9 + ["2"] + ["1"] * 9, 19, "finished"),
    ],
)
def test_autodispatch_reviews_before_reselecting_and_limits_consecutive_issues(
    monkeypatch, items, expected_launches, expected_status
):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    remaining = iter(items)
    events = []

    def dispatch(**kwargs):
        number = next(remaining, None)
        if number is None:
            return {"status": "no_ready_task"}
        item = f"owner/repo#ISSUE-{number}"
        kwargs["before_launch"](item)
        events.append(("dispatch", item, kwargs["agent"]))
        return {
            "status": "launched",
            "item_id": item,
            "pane_id": "terminal_1",
            "session": "workdash",
        }

    def review(**kwargs):
        events.append(("review", kwargs["target"], kwargs["agent"]))
        return {"status": "nothing_to_review"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr(session, "review", review)
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    session.start_autodispatch(scope="owner/repo")
    entry = next(iter(session._autodispatch.values()))
    entry.thread.join(timeout=3)
    assert not entry.thread.is_alive()
    assert entry.status == expected_status
    assert len(events) == 2 * expected_launches
    for dispatch_event, review_event in zip(events[::2], events[1::2], strict=True):
        assert dispatch_event[0] == "dispatch"
        assert review_event == ("review", *dispatch_event[1:])


def test_autodispatch_skips_review_when_development_reveals_dependencies(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    issue = _issue_item(1)
    events = []

    def dispatch(**kwargs):
        if events:
            events.append("no_ready_task")
            return {"status": "no_ready_task"}
        events.append("dispatch")
        return {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
        }

    def review(**kwargs):
        events.append("review")
        return {"status": "nothing_to_review"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr(session, "review", review)
    session.backend.github_client.resolve_issue_scope.return_value = [
        _clean_issue_state(issue, has_open_descendants=True)
    ]
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    session.start_autodispatch(scope="owner/repo")
    entry = next(iter(session._autodispatch.values()))
    entry.thread.join(timeout=3)
    assert not entry.thread.is_alive()
    assert entry.status == "finished"
    assert events == ["dispatch", "no_ready_task"]


def test_autodispatch_reviews_in_its_group(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = MagicMock(
        side_effect=[
            {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "pr_id": "owner/repo#PR-2",
                "pane_id": "terminal_1",
                "session": "workdash",
            },
            {"status": "no_ready_task"},
        ]
    )
    reviews = []

    def review(**kwargs):
        reviews.append((kwargs["target"], kwargs["group"]))
        return {"status": "nothing_to_review"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr(session, "review", review)
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    session.start_autodispatch(scope="owner/repo", group="epic")
    entry = next(iter(session._autodispatch.values()))
    entry.thread.join(timeout=3)
    assert not entry.thread.is_alive()
    assert entry.status == "finished"
    # The pull request review and the retry on the issue both stay in the group.
    assert reviews == [("owner/repo#PR-2", "epic"), ("owner/repo#ISSUE-1", "epic")]


def test_stopping_during_dispatch_queues_launched_item_for_refresh(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    entered, release = threading.Event(), threading.Event()

    def dispatch(**kwargs):
        entered.set()
        assert release.wait(3)
        return {"status": "launched", "item_id": "owner/repo#ISSUE-1", "pane_id": "terminal_1"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    started = session.start_autodispatch(scope="owner/repo")
    entry = session._autodispatch[started["id"]]
    try:
        assert entered.wait(3)
        session.stop_autodispatch(started["id"])
        assert session.take_completed_autodispatch_items() == set()
    finally:
        release.set()
        entry.thread.join(timeout=3)
    assert not entry.thread.is_alive()
    assert entry.status == "stopped"
    assert session.take_completed_autodispatch_items() == {"owner/repo#ISSUE-1"}


@pytest.mark.parametrize("fails", [False, True])
def test_stopping_during_review_queues_refresh_after_review_ends(monkeypatch, fails):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = MagicMock(
        return_value={
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
        }
    )
    entered, release = threading.Event(), threading.Event()
    review_stop_events = []

    def review(**kwargs):
        review_stop_events.append(kwargs["stop_event"])
        entered.set()
        assert release.wait(3)
        if fails:
            raise RuntimeError("review failed")
        return {"status": "started"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr(session, "review", review)
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    started = session.start_autodispatch(scope="owner/repo")
    entry = session._autodispatch[started["id"]]
    try:
        assert entered.wait(3)
        session.stop_autodispatch(started["id"])
        assert session.take_completed_autodispatch_items() == {"owner/repo#ISSUE-1"}
    finally:
        release.set()
        entry.thread.join(timeout=3)
    assert not entry.thread.is_alive()
    assert session.take_completed_autodispatch_items() == {"owner/repo#ISSUE-1"}
    assert entry.status == "stopped"
    assert review_stop_events == [entry.stop_event]
    assert dispatch.call_count == 1


def test_autodispatch_fails_on_review_error(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = MagicMock(
        return_value={
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
        }
    )
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr(session, "review", MagicMock(side_effect=RuntimeError("review failed")))
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    session.start_autodispatch(scope="owner/repo")
    entry = next(iter(session._autodispatch.values()))
    entry.thread.join(timeout=3)
    assert entry.status == "failed" and "review failed" in entry.error
    assert dispatch.call_count == 1


def test_autodispatch_rejects_agent_without_analysis(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = MagicMock()
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    session.start_autodispatch(scope="owner/repo")
    entry = next(iter(session._autodispatch.values()))
    entry.thread.join(timeout=3)
    assert entry.status == "failed" and "analysis command" in entry.error
    dispatch.assert_not_called()


def test_autodispatch_rejects_selected_agent_without_launch(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(
            agents={
                "coder": AgentConfig(launch="coder", analyze="coder -p"),
                "analyst": AgentConfig(analyze="analyst -p"),
            }
        ),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = MagicMock()
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    session.start_autodispatch(scope="owner/repo", agent="analyst")
    entry = next(iter(session._autodispatch.values()))
    entry.thread.join(timeout=3)
    assert entry.status == "failed" and "launch command" in entry.error
    dispatch.assert_not_called()


def test_repeated_actual_selection_stops_before_tenth_launch(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )

    def launch(**kwargs):
        kwargs["before_launch"]()
        return {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
        }

    code = MagicMock(side_effect=launch)
    monkeypatch.setattr(session, "code", code)
    monkeypatch.setattr(session, "review", MagicMock(return_value={"status": "nothing_to_review"}))
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    session.start_autodispatch(scope="owner/repo")
    entry = next(iter(session._autodispatch.values()))
    entry.thread.join(timeout=3)
    assert not entry.thread.is_alive()
    assert entry.status == "failed" and "10 consecutive" in entry.error
    assert code.call_count == 10


@pytest.mark.parametrize("selected_open", [True, False])
def test_autodispatch_waits_for_selected_pull_request_review(monkeypatch, tmp_path, selected_open):
    now = datetime.now(UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE if n == 1 else WorkItemKind.AUTHORED_PR,
            item_type=WorkItemType.ISSUE if n == 1 else WorkItemType.PR,
            repo="owner/repo",
            number=n,
            title=str(n),
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/{'issues' if n == 1 else 'pull'}/{n}",
        )
        for n in (1, 51, 52)
    ]
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=items,
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = MagicMock(
        side_effect=[
            {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "pr_id": "owner/repo#PR-52",
                "pane_id": "terminal_1",
                "session": "workdash",
            },
            {"status": "no_ready_task"},
        ]
    )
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
    session.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN", head_sha=head
    )
    session.backend.github_client.fetch_worktree_head.return_value = ("main", "owner/repo")
    monkeypatch.setattr(session.git, "fetch_origin_branch", lambda *args: None)
    entered, release = threading.Event(), threading.Event()
    reviewed = []

    def reviewer(
        *, item, prompt, command_tokens, cwd, work_action, zellij_session, group, pane_callback=None
    ):
        reviewed.append(item.number)
        entered.set()
        assert release.wait(3)
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nOutcome: approved\nInline comments: none"
        )
        return ""

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    session.backend.github_client.linked_open_pull_request.return_value = ("owner/repo", 51)
    session.backend.github_client.fetch_launch_context.side_effect = lambda item: {
        "state": "OPEN" if item.number == 51 or selected_open else "CLOSED"
    }
    session.backend.resolve_analyze_command_tokens.return_value = ["pi", "-p"]
    monkeypatch.setattr(
        "workdash.control.session.ensure_worktree", lambda *args, **kwargs: str(tmp_path)
    )
    monkeypatch.setattr("workdash.agent_execution.executor", MagicMock(run_in_pane=reviewer))
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    session.start_autodispatch(scope="owner/repo")
    entry = next(iter(session._autodispatch.values()))
    try:
        assert entered.wait(3)
        assert reviewed == [52 if selected_open else 51]
        assert dispatch.call_count == 1
    finally:
        release.set()
        entry.thread.join(timeout=3)
    assert not entry.thread.is_alive()
    assert entry.status == "finished"
    assert dispatch.call_count == 2


@pytest.mark.parametrize(
    "outcome", ["no_pr", "success", "toggle_on", "empty", "failed", "failure", "unconfirmed"]
)
def test_autodispatch_real_review_controls_merge(monkeypatch, tmp_path, outcome):
    now = datetime.now(UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE if n == 1 else WorkItemKind.AUTHORED_PR,
            item_type=WorkItemType.ISSUE if n == 1 else WorkItemType.PR,
            repo="owner/repo",
            number=n,
            title=str(n),
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/pull/{n}",
        )
        for n in (1, 51)
    ]
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=items,
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = MagicMock(
        side_effect=[
            {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "pane_id": "terminal_1",
                "session": "workdash",
            },
            {"status": "no_ready_task"},
        ]
    )
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    session.backend.github_client.linked_open_pull_request.return_value = (
        None if outcome == "no_pr" else ("owner/repo", 51)
    )
    session.backend.github_client.fetch_launch_context.return_value = {"state": "OPEN"}
    session.backend.github_client.fetch_item.side_effect = lambda repo, number, **kwargs: next(
        (item for item in items if item.repo == repo and item.number == number), None
    )
    session.backend.resolve_analyze_command_tokens.return_value = ["pi", "-p"]
    monkeypatch.setattr(
        "workdash.control.session.ensure_worktree", lambda *args, **kwargs: str(tmp_path)
    )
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
            "head",
        ],
        check=True,
    )
    head = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    session.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN",
        head_sha=head,
        reasons=(),
        changes_requested=False,
        review_threads_complete=True,
        mergeability="mergeable",
        ci_status="passing",
    )
    session.backend.github_client.fetch_worktree_head.return_value = ("main", "owner/repo")
    monkeypatch.setattr(session.git, "fetch_origin_branch", lambda *args: None)

    def run_review(**kwargs):
        if outcome == "failed":
            raise RuntimeError("review failed")
        if content := {
            "success": "Review outcome: success\nInline comments: none",
            "failure": "Review outcome: failure\nGitHub rejected the major finding.",
            "unconfirmed": "Outcome: approved\nInline comments: none",
        }.get("success" if outcome == "toggle_on" else outcome):
            if toggle_on:
                # Stay in the review until the dashboard toggle lands, so pressing "m"
                # always finds the session running instead of already finished.
                wait_for(lambda: session.autodispatch_sessions()[0]["automerge"])
            Path(re.search(r"completion document at (\S+)", kwargs["prompt"]).group(1)).write_text(
                content
            )
        return ""

    monkeypatch.setattr("workdash.review.time.sleep", lambda _: None)
    reviewer = MagicMock(side_effect=run_review)
    monkeypatch.setattr("workdash.agent_execution.executor", MagicMock(run_in_pane=reviewer))
    toggle_on = outcome == "toggle_on"
    panes = [{"id": 1, "title": "Coding"}] if toggle_on else []
    monkeypatch.setattr(
        "workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: list(panes))
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    if toggle_on:
        monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    session.start_autodispatch(
        scope="owner/repo#ISSUE-1" if toggle_on else "owner/repo", automerge=not toggle_on
    )
    entry = next(iter(session._autodispatch.values()))
    if toggle_on:

        async def enable_automerge():
            async with WorkdashApp(session=session).run_test() as pilot:
                pilot.app.query_one("#autodispatch-scroll").focus()
                await pilot.pause()
                await pilot.press("m")
                assert session.autodispatch_sessions()[0]["automerge"]

        try:
            wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "developing")
            asyncio.run(enable_automerge())
        finally:
            panes.clear()
            entry.thread.join(timeout=3)
    else:
        entry.thread.join(timeout=3)
    assert not entry.thread.is_alive()
    merge = session.backend.github_client.merge_pull_request
    if outcome in {"success", "toggle_on"}:
        assert entry.status == "finished"
        merge.assert_called_once_with("owner/repo", 51, head)
    else:
        merge.assert_not_called()
        if outcome == "no_pr":
            assert entry.status == "finished" and dispatch.call_count == 2
            reviewer.assert_not_called()
        else:
            assert entry.status == "failed" and dispatch.call_count == 1
            assert reviewer.called
            if outcome == "failure":
                assert "review outcome not confirmed" in entry.error


def test_autodispatch_review_feedback_cycle(monkeypatch, tmp_path):
    from workdash.work_state import PullRequestWorkState, ReadyWork, ReviewFeedback

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("Unexpected process"))
    monkeypatch.setattr(socket, "socket", lambda *a, **k: pytest.fail("Unexpected network"))
    now = datetime.now(UTC)
    issue = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="Issue",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/1",
    )
    pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=51,
        title="PR",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/51",
        closing_issue_numbers=(1,),
    )
    feedback = ReviewFeedback("thread", "reviewer", "https://github.com/comment/1", now)

    class FakeGitHub:
        opened = False
        finding = False
        resolved = False
        stale_ready = False

        def resolve_issue_scope(self, repo, number, **kwargs):
            return [_clean_issue_state({1: issue, 51: pr}[number])]

        def merged_closing_pull_requests(self, repo, number, **kwargs):
            return ()

        def find_ready_work(self, **kwargs):
            if self.stale_ready and not self.resolved:
                return ScopedReadyWork([ReadyWork(issue)])
            state = self.work_pull_request(issue)
            if state is None:
                return ScopedReadyWork([ReadyWork(issue)])
            return ScopedReadyWork([ReadyWork(issue, state)] if state.ready else [])

        def work_pull_request(self, item, **kwargs):
            if not self.opened:
                return None
            return PullRequestWorkState(
                item=pr,
                state="OPEN",
                author="testuser",
                linked_issues=(issue,),
                head_sha="fixed-head" if self.resolved else "original-head",
                head_writable=True,
                base_ref="main",
                base_head_sha="base",
                mergeability="clean",
                review_decision=None,
                ci_status="passing",
                failing_checks=(),
                feedback=(feedback,) if self.finding and not self.resolved else (),
            )

        def linked_open_pull_request(self, item):
            return (pr.repo, pr.number) if self.opened else None

        def linked_authored_open_pull_request_context(self, item, **kwargs):
            return self.fetch_launch_context(pr) if self.opened else None

        def fetch_item(self, repo, number, **kwargs):
            return {1: issue, 51: pr}.get(number)

        def default_branch(self, repo):
            return "main"

        def fetch_launch_context(self, item):
            return {"state": "OPEN"}

        def fetch_worktree_head(self, item):
            return "branch", "owner/repo"

    class FakeGit:
        def worktree_proves_item(self, path, item):
            return True

        def refresh_worktree(self, path):
            pass

        def repository_matches(self, path, repo):
            return True

        def branch_tracks_repository(self, path, branch, repo):
            return True

        def fetch_origin_branch(self, path, branch):
            pass

        def has_unpublished_work(self, *args, **kwargs):
            return False

        def merge_base_with_origin_default(self, path):
            return None

        def get_git_path(self, name, cwd):
            return cwd / ".git" / name

    class FakeZellij:
        def __init__(self):
            self.panes = []
            self.polled = threading.Event()

        def list_workdash_panes(self, session):
            if threading.current_thread().name.startswith("autodispatch-") and self.panes:
                self.polled.set()
            return list(self.panes)

    class FakeAgent:
        def __init__(self):
            self.launches = queue.Queue(maxsize=2)
            self.reviews = queue.Queue(maxsize=2)
            self.review_prompts = queue.Queue(maxsize=2)
            self.release_review = threading.Event()

        def launch(self, repo, prompt, **kwargs):
            pane = {"id": 1, "title": f"code_{Path(repo).name}", "pane_cwd": str(repo)}
            zellij.panes.append(pane)
            self.launches.put(prompt)
            return SimpleNamespace(
                session="workdash",
                pane_id=f"terminal_{pane['id']}",
                pane_title=pane["title"],
                cwd=str(repo),
            )

        def finish_implementation(self):
            if not github.opened:
                github.opened = True
            else:
                github.resolved = True
            zellij.panes.clear()

        def run_in_pane(
            self,
            *,
            item,
            prompt,
            command_tokens,
            cwd,
            work_action,
            zellij_session,
            group,
            pane_callback=None,
        ):
            if not github.finding:
                github.finding = True
                outcome = "Major finding posted inline"
            else:
                outcome = "No major findings; no inline comments"
            Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
                "Review outcome: success\n" + outcome
            )
            self.review_prompts.put(prompt)
            self.reviews.put((item.url, outcome))
            assert self.release_review.wait(3)
            self.release_review.clear()
            return ""

    github = FakeGitHub()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(
            stdout=("fixed-head" if github.resolved else "original-head")
            if cmd[1] == "rev-parse"
            else ""
        ),
    )
    zellij = FakeZellij()
    agent = FakeAgent()
    worktree = tmp_path / "owner_repo_1"
    (worktree / ".git/info").mkdir(parents=True)
    monkeypatch.setattr("workdash.launcher.zellij", zellij)
    monkeypatch.setattr("workdash.agent_execution.executor", agent)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    backend = MagicMock(github_client=github)
    backend.resolve_analyze_command_tokens.return_value = ["fake", "-p"]
    backend.analysis_cache.load_analysis.return_value = None
    backend.analysis_cache.load_analysis_date.return_value = None
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            workdir=str(tmp_path),
            agents={"fake": AgentConfig(launch="fake", analyze="fake -p")},
        ),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    session.git = FakeGit()
    try:
        assert session.ready(scope="owner/repo")["items"][0]["action"] == "implement"
        session.start_autodispatch(scope="owner/repo", agent="fake")
        prompt = agent.launches.get(timeout=3)
        assert "https://github.com/owner/repo/issues/1" in prompt
        assert "AUTOSTART: ACT" in prompt
        assert "start working without asking" in prompt
        assert zellij.polled.wait(3)
        entry = session.autodispatch_sessions()[0]
        assert (entry["stage"], entry["launch_reason"], entry["iteration"]) == (
            "developing",
            "implement",
            1,
        )
        agent.finish_implementation()
        assert agent.reviews.get(timeout=3) == (
            "https://github.com/owner/repo/pull/51",
            "Major finding posted inline",
        )
        entry = session.autodispatch_sessions()[0]
        assert entry["stage"] == "reviewing" and entry["launch_reason"] is None
        review_prompt = agent.review_prompts.get(timeout=3)
        assert (
            "Report only major findings whose value outweighs the author's effort" in review_prompt
        )
        assert "Post findings as inline review comments on the pull request" in review_prompt
        assert github.work_pull_request(issue).linked_issues == (issue,)
        ready = session.ready(scope="owner/repo")["items"]
        assert len(ready) == 1 and ready[0]["issue_id"] == "owner/repo#ISSUE-1"
        assert ready[0]["action"] == "address_review"
        assert github.finding and not github.resolved
        github.stale_ready = True
        zellij.polled.clear()
        agent.release_review.set()
        prompt = agent.launches.get(timeout=3)
        assert "https://github.com/owner/repo/pull/51" in prompt
        assert feedback.url in prompt
        assert "review feedback" in prompt and "resolveReviewThread" in prompt
        assert zellij.polled.wait(3)
        entry = session.autodispatch_sessions()[0]
        assert (entry["stage"], entry["launch_reason"], entry["iteration"]) == (
            "developing",
            "address_review",
            2,
        )
        agent.finish_implementation()
        assert agent.reviews.get(timeout=3) == (
            "https://github.com/owner/repo/pull/51",
            "No major findings; no inline comments",
        )
        assert github.work_pull_request(issue).head_sha == "fixed-head" and github.resolved
        assert session.ready(scope="owner/repo")["items"] == []
        agent.release_review.set()
        entry = next(iter(session._autodispatch.values()))
        entry.thread.join(timeout=3)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        assert agent.launches.empty() and agent.reviews.empty()
    finally:
        agent.release_review.set()
        session.stop_autodispatch_sessions()
        if session._autodispatch:
            next(iter(session._autodispatch.values())).thread.join(timeout=3)


def test_explicit_issue_does_not_dispatch_if_pane_close_is_unconfirmed(monkeypatch, tmp_path):
    item = _issue_item(1)
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        session, "_ready", MagicMock(return_value=ScopedReadyWork([ReadyWork(item=item)]))
    )
    monkeypatch.setattr(
        "workdash.control.session.existing_worktree_path", lambda *a, **kw: str(tmp_path)
    )
    pane = {"id": 7, "title": f"code_{tmp_path.name}", "exited": False}
    monkeypatch.setattr(session, "_live_panes", lambda: [pane])
    monkeypatch.setattr("workdash.control.session._LAUNCH_VISIBILITY_CHECKS", 1)
    monkeypatch.setattr("workdash.control.session._LAUNCH_VISIBILITY_INTERVAL_SECONDS", 0)
    close = MagicMock()
    monkeypatch.setattr("workdash.launcher.zellij.close_zellij_pane", close)
    dispatch = MagicMock()
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    started = session.start_autodispatch(scope="owner/repo#ISSUE-1")
    session._autodispatch[started["id"]].thread.join(2)
    assert session.autodispatch_sessions()[0]["status"] == "failed"
    close.assert_called_once()
    dispatch.assert_not_called()


def test_autodispatch_closes_pull_request_worktree_pane_before_dispatch(monkeypatch, tmp_path):
    from workdash.work_state import PullRequestWorkState

    item = _issue_item(1)
    now = datetime.now(UTC)
    pull_request = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=51,
        title="Fix the thing",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/51",
        closing_issue_numbers=(1,),
    )
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[item, pull_request],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    state = PullRequestWorkState(
        item=pull_request,
        state="OPEN",
        author="testuser",
        linked_issues=(item,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="clean",
        review_decision=None,
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    monkeypatch.setattr(
        session,
        "_ready",
        MagicMock(return_value=ScopedReadyWork([ReadyWork(item=item, pull_request=state)])),
    )
    # Both the issue and the pull request have a worktree, and the agent works in the
    # pull request one.
    issue_worktree = tmp_path / "owner_repo_1"
    pull_request_worktree = tmp_path / "owner_repo_51"
    issue_worktree.mkdir()
    pull_request_worktree.mkdir()
    monkeypatch.setattr(
        "workdash.control.session.existing_worktree_path",
        lambda _workdir, claim, **kwargs: (
            issue_worktree if claim.number == 1 else pull_request_worktree
        ),
    )
    panes = [{"id": 7, "title": "code_owner_repo_51", "pane_cwd": str(pull_request_worktree)}]
    monkeypatch.setattr(session, "_live_panes", lambda: list(panes))
    close = MagicMock(side_effect=lambda _session, _pane_id: panes.clear())
    monkeypatch.setattr("workdash.launcher.zellij.close_zellij_pane", close)
    panes_at_dispatch = []

    def dispatch(**_):
        panes_at_dispatch.append(list(panes))
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    started = session.start_autodispatch(scope="owner/repo#ISSUE-1")
    session._autodispatch[started["id"]].thread.join(2)
    close.assert_called_once_with("workdash", "terminal_7")
    assert panes == []
    assert panes_at_dispatch == [[]]


@pytest.mark.parametrize("scope", ["owner/repo", "any", "owner/repo#PR-1", "owner/repo#ISSUE-2"])
def test_prepare_autodispatch_leaves_panes_open_without_an_exact_ready_issue(
    monkeypatch, tmp_path, scope
):
    now = datetime.now(UTC)
    pull_request = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=1,
        title="Fix the thing",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/1",
    )
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[pull_request, _issue_item(2)],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        session,
        "_ready",
        lambda target, *a, **kw: ScopedReadyWork(
            [] if target == "owner/repo#ISSUE-2" else [ReadyWork(item=_issue_item(2))]
        ),
    )
    monkeypatch.setattr(
        "workdash.control.session.existing_worktree_path", lambda *a, **kw: str(tmp_path)
    )
    monkeypatch.setattr(
        session, "_live_panes", lambda: [{"id": 7, "title": f"code_{tmp_path.name}"}]
    )
    close = MagicMock()
    monkeypatch.setattr("workdash.launcher.zellij.close_zellij_pane", close)
    session.prepare_autodispatch(scope)
    close.assert_not_called()


def test_rate_limited_launch_read_does_not_hold_the_session_lock(monkeypatch, tmp_path):
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            workdir=str(tmp_path),
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[_issue_item(1)],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr("workdash.control.session.ensure_worktree", lambda *a, **kw: str(tmp_path))
    monkeypatch.setattr("workdash.control.session.existing_worktree_path", lambda *a, **kw: None)
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda *a, **kw: None)
    monkeypatch.setattr(
        "workdash.control.session.autostart_briefing", lambda item, **kw: (item, "briefing", None)
    )
    monkeypatch.setattr("workdash.control.session.launcher.zellij.load_zellij_panes", lambda _: [])
    monkeypatch.setattr("workdash.github_client._RATE_LIMIT_RETRY_DELAY_SECONDS", 0.01)
    reading = threading.Event()

    def run(command, *args, **kwargs):
        reading.set()
        raise subprocess.CalledProcessError(1, command, stderr="API rate limit exceeded")

    monkeypatch.setattr(subprocess, "run", run)
    failures = []

    def launch():
        try:
            session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=True)
        except RuntimeError as error:
            failures.append(str(error))

    worker = threading.Thread(target=launch)
    worker.start()
    assert reading.wait(2)
    probe = threading.Thread(target=session.list_items)
    probe.start()
    probe.join(5)
    assert not probe.is_alive(), "the session lock was held while waiting out a rate limit"
    worker.join(10)
    assert failures and "rate limit" in failures[0]


@pytest.mark.parametrize(
    ("first_scope", "second_scope"),
    [
        ("owner/repo#42", "https://github.com/OWNER/repo/issues/42"),
        ("owner/repo#PR-7", "https://github.com/OWNER/repo/pull/7"),
        ("target/repo#ISSUE-WT42", "https://github.com/owner/todos/issues/42"),
    ],
)
def test_restart_equivalent_scope_replaces_failure(monkeypatch, first_scope, second_scope):
    session = WorkdashSession(
        config=WorkdashConfig(
            todo_repository="owner/todos", agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}
        ),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(session, "dispatch_once", MagicMock(side_effect=RuntimeError("failed")))
    stub_session_dispatch(monkeypatch, session)
    first = session.start_autodispatch(scope=first_scope)
    other = session.start_autodispatch(scope="owner/other#7")
    for entry_id in (first["id"], other["id"]):
        session._autodispatch[entry_id].thread.join(2)
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)
    second = session.start_autodispatch(scope=second_scope)
    session._autodispatch[second["id"]].thread.join(2)
    # Only the failure of the restarted target is replaced.
    assert [entry["id"] for entry in session.autodispatch_sessions()] == [other["id"], second["id"]]


def test_starting_a_running_scope_replaces_it(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    dispatching = threading.Event()
    release = threading.Event()

    def dispatch(**_):
        dispatching.set()
        release.wait(2)
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    try:
        first = session.start_autodispatch(scope="owner/repo#42")
        assert dispatching.wait(2)
        first_entry = session._autodispatch[first["id"]]
        second = session.start_autodispatch(scope="owner/repo#42")
        assert [entry["id"] for entry in session.autodispatch_sessions()] == [second["id"]]
        assert first_entry.status == "stopped"
        release.set()
        for entry in (first_entry, session._autodispatch[second["id"]]):
            entry.thread.join(2)
            assert not entry.thread.is_alive()
    finally:
        release.set()
        session.stop_autodispatch_sessions()
        for entry in session._autodispatch.values():
            entry.thread.join(2)


def test_retry_autodispatch_reruns_the_failed_session_with_its_settings_and_pin(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    now = datetime.now(UTC)
    pinned_pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=101,
        title="Fix the thing",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/101",
        closing_issue_numbers=(1,),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda *args, **kwargs: None)
    monkeypatch.setattr(session, "dispatch_once", MagicMock(side_effect=RuntimeError("failed")))
    stub_session_dispatch(monkeypatch, session)
    first = session.start_autodispatch(
        scope="owner/repo#ISSUE-1",
        group="project",
        agent="pi",
        automerge=True,
        _selected_pr=pinned_pr,
    )
    session._autodispatch[first["id"]].thread.join(2)
    assert session.autodispatch_sessions()[0]["status"] == "failed"
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)
    second = session.retry_autodispatch(first["id"])
    session._autodispatch[second["id"]].thread.join(2)
    # The retry replaces the failed session instead of duplicating it.
    assert [entry["id"] for entry in session.autodispatch_sessions()] == [second["id"]]
    replacement = session._autodispatch[second["id"]]
    assert replacement.scope == "owner/repo#ISSUE-1"
    assert replacement.group == "project"
    assert replacement.agent == "pi"
    assert replacement.automerge is True
    # The pull-request row pin survives the retry, so the same PR resumes.
    assert replacement.selected_pr is pinned_pr
    with pytest.raises(WorkdashControlError):
        session.retry_autodispatch("missing")


def test_server_start_reports_an_unusable_log_path(monkeypatch, tmp_path):
    from workdash.control.httpserver.app import WorkdashControlServer

    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setattr("workdash.control.httpserver.app.SERVER_LOG_PATH", blocker / "workdash.log")
    with pytest.raises(RuntimeError, match="workdash.log"):
        WorkdashControlServer(MagicMock(primary_address=("127.0.0.1", 0), listeners=())).start()


def test_started_server_logs_to_the_server_log_path_until_it_stops(monkeypatch, tmp_path):
    import logging

    from workdash.control.httpserver.app import WorkdashControlServer

    log = tmp_path / "workdash.log"
    monkeypatch.setattr("workdash.control.httpserver.app.SERVER_LOG_PATH", log)
    server = WorkdashControlServer(MagicMock(primary_address=("127.0.0.1", 0), listeners=()))
    server.start()
    handler = server._log_handler
    logging.getLogger("workdash.autodispatch").info("started")
    server.stop()
    assert "started" in log.read_text()
    assert all(
        handler not in logging.getLogger(name).handlers
        for name in ("workdash.autodispatch", "workdash.control", "workdash.autoclose")
    )


def test_failed_second_server_preserves_running_server_log(monkeypatch, tmp_path):
    import logging

    from workdash.control.httpserver.app import WorkdashControlServer

    log = tmp_path / "workdash.log"
    monkeypatch.setattr("workdash.control.httpserver.app.SERVER_LOG_PATH", log)
    first = WorkdashControlServer(MagicMock(primary_address=("127.0.0.1", 0), listeners=()))
    first.start()
    try:
        port = first._httpds[0].server_address[1]
        logging.getLogger("workdash.autodispatch").info("first server event")
        with pytest.raises(RuntimeError, match="Cannot bind"):
            WorkdashControlServer(
                MagicMock(primary_address=("127.0.0.1", port), listeners=())
            ).start()
        assert "first server event" in log.read_text()
        logging.getLogger("workdash.autodispatch").info("later server event")
        assert "later server event" in log.read_text()
    finally:
        first.stop()


def test_server_log_keeps_earlier_runs(monkeypatch, tmp_path):
    import logging

    from workdash.control.httpserver.app import WorkdashControlServer

    log = tmp_path / "workdash.log"
    log.write_text("earlier run\n")
    monkeypatch.setattr("workdash.control.httpserver.app.SERVER_LOG_PATH", log)
    server = WorkdashControlServer(MagicMock(primary_address=("127.0.0.1", 0), listeners=()))
    server.start()
    try:
        logging.getLogger("workdash.autodispatch").info("current run")
    finally:
        server.stop()
    text = log.read_text()
    assert "earlier run" in text and "current run" in text


def test_server_log_records_autoclose_decisions(monkeypatch, tmp_path):
    import logging

    from workdash.control.httpserver.app import WorkdashControlServer

    log = tmp_path / "workdash.log"
    monkeypatch.setattr("workdash.control.httpserver.app.SERVER_LOG_PATH", log)
    autoclose = logging.getLogger("workdash.autoclose")
    level = autoclose.level
    server = WorkdashControlServer(MagicMock(primary_address=("127.0.0.1", 0), listeners=()))
    server.start()
    try:
        assert autoclose.level == logging.INFO
        autoclose.info("Closed the autoclosed pane terminal_1")
    finally:
        server.stop()
    assert "Closed the autoclosed pane terminal_1" in log.read_text()
    assert autoclose.level == level


def test_server_log_records_background_dispatch_failure_without_raw_details(monkeypatch, tmp_path):
    from workdash.control.httpserver.app import WorkdashControlServer

    log = tmp_path / "workdash.log"
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="project",
        primary_address=("127.0.0.1", 0),
    )

    def fail_dispatch(**_kwargs):
        raise RuntimeError("Failed to gather work state") from subprocess.CalledProcessError(
            4, ["gh", "api", "graphql"], stderr="gh: Not Found (HTTP 404) token=ghp_secret"
        )

    monkeypatch.setattr(session, "dispatch_once", fail_dispatch)
    stub_session_dispatch(monkeypatch, session)
    server = WorkdashControlServer(session)
    server.start()
    try:
        started = session.start_autodispatch(scope="owner/repo")
        wait_for(
            lambda: session.autodispatch_status(started["id"])["session"]["status"] == "failed"
        )
    finally:
        server.stop()
    text = log.read_text()
    assert "failed during dispatch" in text
    assert re.search(r"RuntimeError at fail_dispatch:\d+", text)
    assert "exit 4" in text
    assert "HTTP 404" in text
    assert "ghp_secret" not in text


def test_server_log_records_request_failures(monkeypatch, tmp_path):
    import logging

    from workdash.control.httpserver.app import WorkdashControlServer

    log = tmp_path / "workdash.log"
    monkeypatch.setattr("workdash.control.httpserver.app.SERVER_LOG_PATH", log)
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 0),
    )
    autodispatch_level = logging.getLogger("workdash.autodispatch").level
    server = WorkdashControlServer(session)
    server.start()
    try:
        app = make_control_app(session)
        response = Request.blank(
            "/api/v0/info",
            environ={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Workdash": version("workdash")},
            method="POST",
            content_type="application/json",
            body=b'{"secret token": }',
        ).get_response(app)
        assert response.status_int == 400
        session.info = MagicMock(
            side_effect=WorkdashControlError("github_error", "GitHub is unavailable", status=502)
        )
        response = Request.blank(
            "/api/v0/info",
            environ={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Workdash": version("workdash")},
            method="POST",
            content_type="application/json",
            body=b"{}",
        ).get_response(app)
        assert response.status_int == 502
        session.info = MagicMock(side_effect=ValueError("unexpected failure"))
        with pytest.raises(ValueError, match="unexpected failure"):
            Request.blank(
                "/api/v0/info",
                environ={"REMOTE_ADDR": "127.0.0.1"},
                headers={"X-Workdash": version("workdash")},
                method="POST",
                content_type="application/json",
                body=b"{}",
            ).get_response(app)
        text = log.read_text()
        assert "JSONDecodeError" in text and "Expecting value" in text
        assert (
            "Control request failed (github_error): WorkdashControlError: GitHub is unavailable"
            in text
        )
        assert "Unexpected control request failure: ValueError: unexpected failure" in text
        assert "secret token" not in text
    finally:
        server.stop()
    assert logging.getLogger("workdash.autodispatch").level == autodispatch_level


@pytest.mark.parametrize(
    "scope,item,same,stage,expected,absent",
    [
        (
            "https://github.com/owner/repo/issues/0042",
            "owner/repo#ISSUE-42",
            True,
            "developing",
            ["group=project", "scope=owner/repo#42", "fix ci"],
            ["item="],
        ),
        (
            "owner/repo",
            "owner/other#ISSUE-7",
            False,
            "reviewing",
            ["scope=owner/repo", "item=owner/other#7"],
            ["fix ci"],
        ),
        ("owner/repo", None, False, "checking", ["group=automatic"], ["item=", "fix ci"]),
        (
            "https://github.com/owner/todos/issues/42",
            "owner/target#ISSUE-WT42",
            True,
            "developing",
            ["scope=owner/todos#42"],
            ["item="],
        ),
    ],
)
def test_info_progress_and_json(monkeypatch, capsys, scope, item, same, stage, expected, absent):
    from workdash.workdash import main

    entry = {
        "id": "abc",
        "status": "failed",
        "error": "failure details\nsecond line",
        "scope": scope,
        "group": None,
        "selected_group": None if stage == "checking" else "project",
        "current_item": item,
        "scope_is_current_item": same,
        "stage": stage,
        "launch_reason": "fix_ci",
        "iteration": 3,
        "elapsed_seconds": 15,
    }
    info = {"session": "workdash", "panes": [], "autodispatch_sessions": [entry]}
    client = MagicMock()
    client.request.return_value = info
    monkeypatch.setattr("workdash.workdash.WorkdashControlClient", lambda *a, **kw: client)
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    for value in [
        "failed",
        "failure details\nsecond line",
        f"stage={stage}",
        "iteration=3",
        "elapsed=15s",
        *expected,
    ]:
        assert value in output
    for value in absent:
        assert value not in output
    assert main(["info", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["autodispatch_sessions"][0] == entry


def test_snapshot_identifies_targeted_todo_as_scope():
    from workdash.autodispatch import _AutodispatchSession

    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="owner/todos"),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    dispatch = _AutodispatchSession(session, "https://github.com/owner/todos/issues/42", None, None)
    dispatch.current_item = "owner/target#ISSUE-WT42"
    assert dispatch.snapshot()["scope_is_current_item"] is True
    dispatch.current_item = "owner/other#ISSUE-42"
    assert dispatch.snapshot()["scope_is_current_item"] is False


def test_tui_failure_reason_remains_visible_after_another_outcome():
    session = _tui_session(_issue_item(1))
    failure = {
        "id": "failed",
        "status": "failed",
        "scope": "owner/" + "long-repository-name" * 3,
        "error": "GitHub unavailable",
    }
    session.autodispatch_sessions.return_value = [failure]
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test(size=(40, 12)) as pilot:
            session.autodispatch_completed_callback(
                AutodispatchCompletion("empty", "owner/other", 1)
            )
            session.autodispatch_sessions.return_value = [
                failure,
                {"id": "empty", "status": "finished", "scope": "owner/other", "iteration": 1},
            ]
            footer = app.query_one("#status-footer", Static)
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "No work available" in progress.render().plain)
            await wait_for_ui(lambda: "no work" in footer.render().plain)
            await pilot.pause()
            rows = [strip.text for strip in app.screen._compositor.render_strips()]
            assert any("Failed" in row and "GitHub unavailable" in row for row in rows)

    asyncio.run(exercise())


def test_tui_short_pane_keeps_a_work_item_visible_with_progress():
    items = [_issue_item(i) for i in range(1, 11)]
    for item in items:
        item.updated_at = items[0].updated_at
    session = _tui_session(*items)
    session.autodispatch_sessions.return_value = [
        {
            "id": "running",
            "status": "running",
            "scope": "owner/repo",
            "current_item": None,
            "selected_group": None,
            "stage": "checking",
            "launch_reason": None,
            "iteration": 1,
            "elapsed_seconds": 0,
        },
        *[
            {"id": str(i), "status": "failed", "scope": "owner/repo", "error": "failed"}
            for i in range(3)
        ],
    ]
    opened = []
    app = WorkdashApp(session=session, open_callback=opened.append)

    async def exercise():
        async with app.run_test(size=(40, 7)) as pilot:
            table = app.query_one("#work-items", DataTable)
            progress = app.query_one("#autodispatch-progress", Static)
            status = app.query_one("#status-footer", Static)
            assert progress.region.height > 0
            assert table.region.height >= 2
            await pilot.press(*(["down"] * 9))
            rows = [strip.text for strip in app.screen._compositor.render_strips()]
            assert any("IS 10" in row for row in rows[table.region.y : status.region.y])
            await _choose_open(pilot, opened)
            assert opened[-1].number == 10

    asyncio.run(exercise())


@pytest.mark.parametrize("with_progress", [False, True])
def test_tui_selected_item_remains_visible_after_resize(with_progress):
    items = [_issue_item(i) for i in range(1, 41)]
    for item in items:
        item.updated_at = items[0].updated_at
    session = _tui_session(*items)
    session.autodispatch_sessions.return_value = (
        [{"id": "1", "status": "failed", "scope": "owner/repo", "error": "failed"}]
        if with_progress
        else []
    )
    opened = []
    app = WorkdashApp(session=session, open_callback=opened.append)

    async def exercise():
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press(*(["down"] * 39))
            await pilot.resize_terminal(80, 10)
            await pilot.pause()
            rows = [strip.text for strip in app.screen._compositor.render_strips()]
            assert any("IS 40" in row for row in rows)
            await _choose_open(pilot, opened)
            assert opened[-1].number == 40

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (40, 7)])
def test_tui_scrolling_remains_visible_when_progress_changes(size):
    items = [_issue_item(i) for i in range(1, 41)]
    for item in items:
        item.updated_at = items[0].updated_at
    session = _tui_session(*items)
    session.autodispatch_sessions.return_value = []
    opened = []
    app = WorkdashApp(session=session, open_callback=opened.append)

    async def exercise():
        async with app.run_test(size=size) as pilot:
            table = app.query_one("#work-items", DataTable)
            progress = app.query_one("#autodispatch-progress", Static)
            status = app.query_one("#status-footer", Static)
            footer = app.query_one("#command-footer", Static)

            def row_y(row):
                return table.region.y + table._get_row_region(row).y - int(table.scroll_y)

            def assert_selected_row_visible(row):
                assert table.cursor_row == row
                y = row_y(row)
                assert table.region.y + table.header_height <= y < table.region.bottom
                rows = [strip.text for strip in app.screen._compositor.render_strips()]
                assert f"IS {row + 1} " in rows[y]

            last_row = len(items) - 1
            table.move_cursor(row=last_row)
            for entries in (
                [],
                [{"id": "1", "status": "failed", "scope": "owner/repo", "error": "failed"}],
                [],
            ):
                session.autodispatch_sessions.return_value = entries
                await wait_for_ui(lambda: ("Failed:" in progress.render().plain) == bool(entries))
                await pilot.pause()
                # Let the table handle the resize from the progress panel's relayout.
                await pilot.pause()
                assert not entries or progress.region.y == 0
                assert table.region.bottom <= footer.region.y < status.region.y
                rows = [strip.text for strip in app.screen._compositor.render_strips()]
                assert any("Failed: failed (owner/repo)" in row for row in rows) == bool(entries)
                assert_selected_row_visible(last_row)

                # Jump to each viewport edge so the real keypress must scroll the table.
                top_row = int(table.scroll_y)  # Work items are one line each.
                table.move_cursor(row=top_row)
                await pilot.pause()
                assert_selected_row_visible(top_row)
                assert row_y(top_row - 1) < table.region.y + table.header_height
                await pilot.press("up")
                assert_selected_row_visible(top_row - 1)
                await _choose_open(pilot, opened)
                assert opened[-1].number == top_row

                table.move_cursor(row=last_row - 1)
                await pilot.pause()
                assert_selected_row_visible(last_row - 1)
                assert row_y(last_row) >= table.region.bottom
                await pilot.press("down")
                assert_selected_row_visible(last_row)
                await _choose_open(pilot, opened)
                assert opened[-1].number == len(items)

    asyncio.run(exercise())


@pytest.fixture
def merge_session(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="s",
        primary_address=("127.0.0.1", 18765),
    )
    session.prepare_autodispatch = MagicMock(return_value=None)
    session.dispatch_once = MagicMock()
    stub_session_dispatch(monkeypatch, session)
    session.review = MagicMock()
    session.require_item = MagicMock()
    session.completed_autodispatch_item = MagicMock()
    session.git = MagicMock()
    return session


@pytest.mark.parametrize(
    "automerge,reviewed,merge_error",
    [(False, True, False), (True, True, False), (True, False, False), (True, True, True)],
)
def test_automerge_after_review(monkeypatch, merge_session, automerge, reviewed, merge_error):
    from workdash.autodispatch import _AutodispatchSession

    owner = merge_session
    owner.dispatch_once.side_effect = [
        {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pr_id": "owner/repo#PR-3",
            "pane_id": "terminal_1",
            "session": "s",
            "cwd": "/worktree",
        },
        {"status": "no_ready_task"},
    ]
    owner.review.side_effect = [
        {"status": "nothing_to_review"},
        {"status": "reviewed", "item_id": "other/repo#PR-2", "head_sha": "head"}
        if reviewed
        else {"status": "nothing_to_review"},
    ]
    owner.require_item.return_value = MagicMock(repo="other/repo", number=2)
    owner.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN",
        head_sha="head",
        reasons=(),
        changes_requested=False,
        review_threads_complete=True,
        mergeability="mergeable",
        ci_status="passing",
    )
    merge = owner.backend.github_client.merge_pull_request
    if merge_error:
        merge.side_effect = RuntimeError("merge rejected")
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=automerge)
    entry.run()
    assert entry.snapshot()["status"] == ("failed" if merge_error else "finished")
    assert owner.review.call_args_list[1].kwargs["target"] == "owner/repo#ISSUE-1"
    owner.git.has_unpublished_work.assert_not_called()
    if automerge and reviewed:
        owner.require_item.assert_called_once_with("other/repo#PR-2")
        merge.assert_called_once_with("other/repo", 2, "head")
    else:
        merge.assert_not_called()
    if merge_error:
        assert "merge rejected" in entry.snapshot()["error"]


@pytest.mark.parametrize("permission_error", [False, True])
def test_automerge_retries_conflicting_pull_request(monkeypatch, permission_error):
    from dataclasses import replace

    from workdash.autodispatch import _AutodispatchSession
    from workdash.github_client import MergeConflictError
    from workdash.work_state import PullRequestWorkState

    issue = _issue_item(1)
    pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=2,
        title="Fix",
        created_at=issue.created_at,
        updated_at=issue.updated_at,
        url="https://github.com/owner/repo/pull/2",
    )
    state = PullRequestWorkState(
        item=pr,
        state="OPEN",
        author="testuser",
        linked_issues=(issue,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="conflicting",
        review_decision=None,
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    owner = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[issue, pr],
        suggestion_markers={},
        zellij_session="s",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(owner, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(
        owner,
        "review",
        MagicMock(
            return_value={"status": "reviewed", "item_id": "owner/repo#PR-2", "head_sha": "head"}
        ),
    )
    clean = replace(state, mergeability="mergeable")
    owner.backend.github_client.work_pull_request.side_effect = [clean, state, clean]
    owner.backend.github_client.merge_pull_request.side_effect = [
        RuntimeError("permission denied") if permission_error else MergeConflictError("conflict"),
        None,
    ]
    ready = MagicMock(
        side_effect=[
            ScopedReadyWork([ReadyWork(issue)]),
            ScopedReadyWork([ReadyWork(issue)]),
            ScopedReadyWork([ReadyWork(issue, state)]),
            ScopedReadyWork([ReadyWork(issue, state)]),
            ScopedReadyWork([]),
        ]
    )
    monkeypatch.setattr(owner, "_ready", ready)
    launches = []

    def code(**kwargs):
        kwargs["before_launch"]()
        launches.append(kwargs["target"])
        return {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "s",
            "launch_reason": "implement" if len(launches) == 1 else state.action,
        }

    monkeypatch.setattr(owner, "code", code)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=True)
    entry.run()
    if permission_error:
        assert entry.status == "failed"
        assert "permission denied" in entry.error
        assert len(launches) == 1
        return
    assert entry.status == "finished"
    assert entry.automerge is True
    assert len(launches) == 2
    assert ready.call_count == 5
    assert state.action == "fix_merge_conflicts"
    assert owner.backend.github_client.merge_pull_request.call_count == 2
    assert owner.backend.github_client.work_pull_request.call_count == 3


def test_tui_dispatch_replaces_selected_running_session():
    item = _issue_item(1)
    session = _tui_session(item)
    session.autodispatch_sessions.return_value = [
        {
            "id": "old",
            "status": "running",
            "scope": "owner/repo#ISSUE-1",
            "current_item": "owner/repo#ISSUE-1",
            "stage": "developing",
            "iteration": 1,
            "elapsed_seconds": 0,
            "launch_reason": None,
            "selected_group": None,
        }
    ]
    session._scope_identity.side_effect = lambda value: ("owner/repo", 1)
    session.start_autodispatch_for_item.return_value = _started_session("new", "owner/repo#ISSUE-1")
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            assert "(d)ispatch" in app._command_hint().plain
            assert "(m)erge" not in app._command_hint().plain
            await pilot.press("d", "escape")
            session.start_autodispatch_for_item.assert_not_called()
            await pilot.press("d", "1", "n")
            session.start_autodispatch_for_item.assert_called_once_with(
                item, agent="pi", automerge=False
            )

    asyncio.run(exercise())


def test_tui_toggles_automerge_for_the_session_it_just_dispatched():
    item = _issue_item(1)
    session = _tui_session(item)
    sessions: list[dict[str, object]] = []

    def start(_item, *, agent, automerge) -> dict[str, object]:
        started = _started_session("new", "owner/repo#ISSUE-1", current_item="owner/repo#ISSUE-1")
        sessions.append(started)
        return started

    session.autodispatch_sessions.side_effect = lambda: list(sessions)
    session.start_autodispatch_for_item.side_effect = start
    session._scope_identity.side_effect = lambda value: ("owner/repo", 1)
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            await pilot.press("d", "1", "n")
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "owner/repo#1" in progress.render().plain)
            # The work table offers no merge toggle; the progress section does.
            footer = app.query_one("#status-footer", Static)
            status_before = footer.render().plain
            await pilot.press("m")
            session.toggle_automerge.assert_not_called()
            assert footer.render().plain == status_before
            await pilot.press("shift+tab", "m")
            session.toggle_automerge.assert_called_once_with("new")

    asyncio.run(exercise())


def test_command_footer_for_row_without_session():
    item = _issue_item(1)
    session = _tui_session(item)
    session.autodispatch_sessions.return_value = []
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test():
            footer = app.query_one("#command-footer", Static).render().plain
            assert "(d)ispatch" in footer
            assert "(m)erge" not in footer

    asyncio.run(exercise())


@pytest.mark.parametrize("merge_fails", [False, True])
def test_stopping_during_merge_refreshes_after_it_finishes(monkeypatch, merge_session, merge_fails):
    from workdash.autodispatch import _AutodispatchSession

    owner = merge_session
    owner.dispatch_once.return_value = {
        "status": "launched",
        "item_id": "owner/repo#ISSUE-1",
        "pane_id": "terminal_1",
        "session": "s",
        "cwd": "/worktree",
    }
    owner.review.return_value = {
        "status": "reviewed",
        "item_id": "owner/repo#PR-2",
        "head_sha": "head",
    }
    owner.require_item.return_value = MagicMock(repo="owner/repo", number=2)
    owner.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN",
        head_sha="head",
        reasons=(),
        changes_requested=False,
        review_threads_complete=True,
        mergeability="mergeable",
        ci_status="passing",
    )
    entered, release = threading.Event(), threading.Event()

    def merge(*args):
        entered.set()
        assert release.wait(2)
        if merge_fails:
            raise RuntimeError("merge rejected")

    owner.backend.github_client.merge_pull_request.side_effect = merge
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=True)
    entry.thread.start()
    assert entered.wait(2)
    entry.stop()
    owner.completed_autodispatch_item.reset_mock()
    release.set()
    entry.thread.join(2)
    assert not entry.thread.is_alive()
    owner.completed_autodispatch_item.assert_called_once_with("owner/repo#ISSUE-1")


@pytest.mark.parametrize("problem", ["merge_conflict", "review_conflict", "pending_ci"])
def test_automerge_redispatches_real_ready_work(monkeypatch, tmp_path, problem):
    from workdash.github_client import MergeConflictError

    github = install_fake_github(monkeypatch)
    issue = github.add_issue("owner/repo#1")
    pr = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    client = GitHubClient()
    monkeypatch.setattr(client, "fetch_launch_context", lambda _: {})
    monkeypatch.setattr(client, "fetch_worktree_head", lambda _: ("branch", "owner/repo"))
    worktree = str(tmp_path / "owner_repo_1")
    monkeypatch.setattr("workdash.control.session.existing_worktree_path", lambda *a, **k: worktree)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", lambda *a, **k: worktree)
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda *a, **k: None)
    panes, prompts = [], []

    def launch(repo, prompt, **kwargs):
        prompts.append(prompt)
        panes.append({"id": len(prompts), "title": "code_owner_repo_1", "pane_cwd": str(repo)})
        return SimpleNamespace(
            session="workdash",
            pane_id=f"terminal_{len(prompts)}",
            pane_title=panes[-1]["title"],
            cwd=str(repo),
        )

    def merge(repo, number, sha):
        if len(prompts) == 1 and problem == "merge_conflict":
            pr["mergeable"] = "CONFLICTING"
            raise MergeConflictError("conflict")
        issue["state"] = "CLOSED"
        pr["state"] = "MERGED"

    monkeypatch.setattr(client, "merge_pull_request", merge)
    monkeypatch.setattr("workdash.launcher.zellij.load_zellij_panes", lambda _: list(panes))
    monkeypatch.setattr("workdash.agent_execution.executor.launch", launch)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            workdir=str(tmp_path),
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(github_client=client),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    session.git = MagicMock()

    def review(**_):
        if problem == "review_conflict" and len(prompts) == 1:
            pr["mergeable"] = "CONFLICTING"
        return {"status": "reviewed", "item_id": "owner/repo#PR-51", "head_sha": HEAD_SHA}

    monkeypatch.setattr(session, "review", review)
    session.start_autodispatch(scope="owner/repo", automerge=True)
    entry = next(iter(session._autodispatch.values()))

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            assert entry.status != "failed", entry.error
            assert time.monotonic() < deadline, entry.snapshot()
            time.sleep(0.01)

    try:
        wait_for(lambda: len(prompts) == 1 and entry.stage == "developing")
        pr["checks"] = {
            HEAD_SHA: [
                check_run("tests", None, status="IN_PROGRESS")
                if problem == "pending_ci"
                else check_run("tests")
            ]
        }
        panes.clear()
        if problem == "pending_ci":
            wait_for(lambda: entry.stage == "waiting")
            assert len(prompts) == 1
            pr["checks"] = {HEAD_SHA: [check_run("tests", "FAILURE")]}
        wait_for(lambda: len(prompts) == 2 and entry.stage == "developing")
        if problem == "pending_ci":
            assert "has failing checks: tests" in prompts[1]
            pr["checks"] = {HEAD_SHA: [check_run("tests")]}
        else:
            assert "GitHub reports merge conflicts" in prompts[1]
            assert "resolve the conflicting files" in prompts[1]
            pr["mergeable"] = "MERGEABLE"
        panes.clear()
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        assert issue["state"] == "CLOSED"
    finally:
        entry.stop()
        entry.thread.join(3)


def test_review_feedback_redispatches_real_ready_work(monkeypatch, tmp_path):

    github = install_fake_github(monkeypatch)
    issue = github.add_issue("owner/repo#1")
    pr = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    client = GitHubClient()
    monkeypatch.setattr(client, "fetch_launch_context", lambda _: {})
    monkeypatch.setattr(client, "fetch_worktree_head", lambda _: ("branch", "owner/repo"))
    worktree = str(tmp_path / "owner_repo_1")
    monkeypatch.setattr("workdash.control.session.existing_worktree_path", lambda *a, **k: worktree)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", lambda *a, **k: worktree)
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda *a, **k: None)
    panes, prompts = [], []

    def launch(repo, prompt, **kwargs):
        prompts.append(prompt)
        panes.append({"id": len(prompts), "title": "code_owner_repo_1", "pane_cwd": str(repo)})
        return SimpleNamespace(
            session="workdash",
            pane_id=f"terminal_{len(prompts)}",
            pane_title=panes[-1]["title"],
            cwd=str(repo),
        )

    def merge(repo, number, sha):
        issue["state"] = "CLOSED"
        pr["state"] = "MERGED"

    monkeypatch.setattr(client, "merge_pull_request", merge)
    monkeypatch.setattr("workdash.launcher.zellij.load_zellij_panes", lambda _: list(panes))
    monkeypatch.setattr("workdash.agent_execution.executor.launch", launch)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            workdir=str(tmp_path),
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(github_client=client),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    session.git = MagicMock()

    def review(**_):
        if len(prompts) == 1:
            pr["threads"].append(thread(comment("reviewer", created="2026-03-03T00:00:00Z")))
        return {"status": "reviewed", "item_id": "owner/repo#PR-51", "head_sha": HEAD_SHA}

    monkeypatch.setattr(session, "review", review)
    session.start_autodispatch(scope="owner/repo", automerge=True)
    entry = next(iter(session._autodispatch.values()))

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            assert entry.status != "failed", entry.error
            assert time.monotonic() < deadline, entry.snapshot()
            time.sleep(0.01)

    try:
        wait_for(lambda: len(prompts) == 1 and entry.stage == "developing")
        pr["checks"] = {HEAD_SHA: [check_run("tests")]}
        panes.clear()
        wait_for(lambda: len(prompts) == 2 and entry.stage == "developing")
        assert "review" in prompts[1].lower()
        assert "https://github.com/comment/" in prompts[1]
        pr["threads"][0]["isResolved"] = True
        panes.clear()
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        assert issue["state"] == "CLOSED"
    finally:
        entry.stop()
        entry.thread.join(3)


@pytest.mark.parametrize("change", ["during_review", "merge_rejected", "enabled_during_review"])
def test_automerge_rereviews_head_when_needed(monkeypatch, merge_session, change):
    from workdash.autodispatch import _AutodispatchSession
    from workdash.github_client import MergeHeadChangedError

    owner = merge_session
    owner.dispatch_once.side_effect = [
        {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "s",
        },
        {"status": "no_ready_task"},
    ]
    github = owner.backend.github_client
    state = SimpleNamespace(
        state="OPEN",
        head_sha="old",
        reasons=(),
        changes_requested=False,
        review_threads_complete=True,
        mergeability="mergeable",
        ci_status="passing",
    )
    github.work_pull_request.return_value = state
    owner.require_item.return_value = MagicMock(repo="owner/repo", number=2)
    entry = _AutodispatchSession(
        owner, "owner/repo", None, None, automerge=change != "enabled_during_review"
    )

    reviewed_heads = []

    def review(**kwargs):
        head = state.head_sha
        reviewed_heads.append(head)
        if change == "enabled_during_review" and not kwargs["require_fresh"]:
            entry.automerge = True
            head = None
        elif change == "during_review" and head == "old":
            state.head_sha = "new"
        return {"status": "reviewed", "item_id": "owner/repo#PR-2", "head_sha": head}

    def merge(repo, number, head):
        if change == "during_review":
            assert reviewed_heads == ["old", "new"]
            assert head == "new"
        if change == "merge_rejected" and head == "old":
            state.head_sha = "new"
            raise MergeHeadChangedError("SHA does not match (HTTP 409)")

    owner.review.side_effect = review
    github.merge_pull_request.side_effect = merge
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry.run()
    assert entry.status == "finished", entry.error
    assert owner.review.call_count == 2
    assert github.merge_pull_request.call_args.args[2] == (
        "old" if change == "enabled_during_review" else "new"
    )


@pytest.mark.parametrize(
    "reasons,ci,mergeability,expected",
    [
        (("address_review",), "passing", "mergeable", "finished"),
        (("fix_ci",), "failing", "mergeable", "finished"),
        (("fix_merge_conflicts",), "passing", "conflicting", "finished"),
    ],
)
def test_automerge_rechecks_readiness_after_review(
    monkeypatch, merge_session, reasons, ci, mergeability, expected
):
    from workdash.autodispatch import _AutodispatchSession

    owner = merge_session
    owner.dispatch_once.side_effect = [
        {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "s",
        },
        {"status": "no_ready_task"},
    ]
    owner.review.return_value = {
        "status": "reviewed",
        "item_id": "owner/repo#PR-2",
        "head_sha": "head",
    }
    owner.require_item.return_value = MagicMock(repo="owner/repo", number=2)
    owner.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN",
        head_sha="head",
        reasons=reasons,
        changes_requested=False,
        review_threads_complete=True,
        head_writable=True,
        ci_status=ci,
        mergeability=mergeability,
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=True)
    entry.run()
    assert entry.status == expected
    assert owner.dispatch_once.call_count == (2 if reasons else 1)
    owner.backend.github_client.merge_pull_request.assert_not_called()


@pytest.mark.parametrize("changes_requested,review_threads_complete", [(False, False)])
def test_automerge_fails_when_feedback_is_not_cleared(
    monkeypatch, merge_session, changes_requested, review_threads_complete
):
    from workdash.autodispatch import _AutodispatchSession

    owner = merge_session
    owner.dispatch_once.side_effect = [
        {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "s",
        },
        {"status": "no_ready_task"},
    ]
    owner.review.return_value = {
        "status": "reviewed",
        "item_id": "owner/repo#PR-2",
        "head_sha": "head",
    }
    owner.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN",
        head_sha="head",
        reasons=(),
        changes_requested=changes_requested,
        review_threads_complete=review_threads_complete,
        mergeability="mergeable",
        ci_status="passing",
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=True)
    entry.run()
    assert entry.status == "failed"
    assert owner.dispatch_once.call_count == 1
    owner.backend.github_client.merge_pull_request.assert_not_called()


def test_automerge_stops_retrying_a_continually_changing_head(monkeypatch, merge_session):
    from workdash.autodispatch import _AutodispatchSession

    owner = merge_session
    owner.dispatch_once.return_value = {
        "status": "launched",
        "item_id": "owner/repo#ISSUE-1",
        "pane_id": "terminal_1",
        "session": "s",
    }
    owner.review.return_value = {
        "status": "reviewed",
        "item_id": "owner/repo#PR-2",
        "head_sha": "old",
    }
    owner.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN", head_sha="new"
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=True)
    entry.run()
    assert entry.status == "failed"
    assert "too often" in entry.error
    assert owner.review.call_count == 4
    owner.backend.github_client.merge_pull_request.assert_not_called()


@pytest.mark.parametrize("force_push", [False, True])
def test_automerge_reviews_changed_git_head_before_merge(monkeypatch, tmp_path, force_push):
    from workdash.autodispatch import _AutodispatchSession

    source = tmp_path / "source"
    source.mkdir()

    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()

    git(source, "init", "-q")
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.com")
    (source / "change.txt").write_text("base")
    git(source, "add", "change.txt")
    git(source, "commit", "-qm", "base")
    default_branch = git(source, "branch", "--show-current")
    git(source, "checkout", "-qb", "feature")
    (source / "change.txt").write_text("old change")
    git(source, "commit", "-qam", "old")
    old_head = git(source, "rev-parse", "HEAD")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(origin)], check=True)
    git(origin, "symbolic-ref", "HEAD", f"refs/heads/{default_branch}")
    git(source, "remote", "add", "origin", str(origin))
    workdir = tmp_path / "work"
    workdir.mkdir()
    clone = workdir / "owner_repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    git(clone, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    git(clone, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")

    now = datetime.now(UTC)
    pr = WorkItem(
        WorkItemKind.TRACKED_PR,
        WorkItemType.PR,
        "owner/repo",
        2,
        "pr",
        now,
        now,
        "https://github.com/owner/repo/pull/2",
    )
    backend = MagicMock()
    client = backend.github_client
    client.fetch_launch_context.return_value = {"state": "OPEN"}
    client.fetch_worktree_head.return_value = ("feature", "owner/repo")
    local_heads = []

    def pull_request(*args, **kwargs):
        head = git(origin, "rev-parse", "refs/heads/feature")
        if force_push and head != old_head and not local_heads:
            worktree = workdir / "owner_repo_2"
            git(worktree, "config", "user.name", "Test")
            git(worktree, "config", "user.email", "test@example.com")
            (worktree / "commit.txt").write_text("local commit")
            git(worktree, "add", "commit.txt")
            git(worktree, "commit", "-qm", "unpublished")
            local_heads.append(git(worktree, "rev-parse", "HEAD"))
            (worktree / "local.txt").write_text("unpublished")
        return SimpleNamespace(
            state="OPEN",
            head_sha=head,
            reasons=(),
            changes_requested=False,
            review_threads_complete=True,
            head_writable=True,
            mergeability="mergeable",
            ci_status="passing",
        )

    client.work_pull_request.side_effect = pull_request
    session = WorkdashSession(
        config=WorkdashConfig(
            workdir=str(workdir), agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}
        ),
        backend=backend,
        work_items=[pr],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    backend.resolve_analyze_command_tokens.return_value = ["pi", "-p"]
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(
        session,
        "dispatch_once",
        MagicMock(
            side_effect=[
                {
                    "status": "launched",
                    "item_id": "owner/repo#PR-2",
                    "pane_id": "terminal_1",
                    "session": "workdash",
                },
                {"status": "no_ready_task"},
            ]
        ),
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    reviewed = []
    artifact_checkout = []

    def agent(*, prompt, cwd, **kwargs):
        reviewed.append((git(cwd, "rev-parse", "HEAD"), (Path(cwd) / "change.txt").read_text()))
        if len(reviewed) == 2:
            artifact_checkout.append(Path(cwd))
            (Path(cwd) / ".pytest_cache").mkdir()
            (Path(cwd) / ".pytest_cache" / "data").write_text("keep")
            exclude = Path(
                git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
            )
            exclude.write_text(".pytest_cache/\n")
        if len(reviewed) == 1:
            if force_push:
                git(source, "reset", "--hard", "HEAD^")
            (source / "change.txt").write_text("new change")
            git(source, "commit", "-qam", "new")
            git(source, "push", "-q", "--force" if force_push else "--", "origin", "feature")
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nreviewed"
        )
        return ""

    monkeypatch.setattr("workdash.agent_execution.executor.run_in_pane", agent)
    entry = _AutodispatchSession(session, "owner/repo", None, None, automerge=True)
    entry.run()
    new_head = git(origin, "rev-parse", "refs/heads/feature")
    assert new_head != old_head
    assert entry.status == "finished", entry.error
    assert reviewed == [(old_head, "old change"), (new_head, "new change")]
    client.merge_pull_request.assert_called_once_with("owner/repo", 2, new_head)
    assert not artifact_checkout[0].parent.exists()
    if force_push:
        worktree = workdir / "owner_repo_2"
        assert git(worktree, "rev-parse", "HEAD") == local_heads[0]
        assert (worktree / "commit.txt").read_text() == "local commit"
        assert (worktree / "local.txt").read_text() == "unpublished"


@pytest.mark.parametrize("incomplete", ["opinions", "thread"])
def test_automerge_rejects_incomplete_github_feedback(monkeypatch, merge_session, incomplete):
    from gh_work_state_fake import AFTER_PUSH, review
    from workdash.autodispatch import _AutodispatchSession

    github = install_fake_github(monkeypatch)
    pr = github.add_pull_request("owner/repo#2")
    if incomplete == "opinions":
        pr["reviews"] = [review(f"reviewer{i}", "APPROVED", created=AFTER_PUSH) for i in range(101)]
    else:
        pr["threads"] = [
            thread(
                comment("reviewer", created=AFTER_PUSH),
                *[comment("author", created=AFTER_PUSH) | {"publishedAt": None} for _ in range(10)],
            )
        ]
    state = GitHubClient().evaluate_pull_requests(
        [("owner/repo", 2)], github_username="testuser", todo_repository="testuser/todos"
    )[0]
    owner = merge_session
    owner.dispatch_once.return_value = {
        "status": "launched",
        "item_id": "owner/repo#ISSUE-1",
        "pane_id": "terminal_1",
        "session": "s",
    }
    owner.review.return_value = {
        "status": "reviewed",
        "item_id": "owner/repo#PR-2",
        "head_sha": HEAD_SHA,
    }
    owner.backend.github_client.work_pull_request.return_value = state
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=True)
    entry.run()
    assert entry.status == "failed"
    assert owner.dispatch_once.call_count == 1
    owner.backend.github_client.merge_pull_request.assert_not_called()


@pytest.mark.parametrize("pending", ["ci", "unknown_ci", "mergeability", "review"])
@pytest.mark.parametrize("outcome", ["merge", "fix", "head", "stop", "toggle"])
def test_automerge_waits_for_readiness(monkeypatch, merge_session, pending, outcome):
    from workdash.autodispatch import _AutodispatchSession

    owner = merge_session
    owner.dispatch_once.side_effect = [
        {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "s",
        },
        {"status": "no_ready_task"},
    ]
    state = SimpleNamespace(
        state="OPEN",
        head_sha="head",
        reasons=(),
        changes_requested=pending == "review",
        review_threads_complete=True,
        head_writable=True,
        ci_status={"ci": "pending", "unknown_ci": "unknown"}.get(pending, "passing"),
        mergeability="unknown" if pending == "mergeability" else "mergeable",
    )
    github = owner.backend.github_client
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=True)
    owner.review.side_effect = lambda **kwargs: {
        "status": "reviewed",
        "item_id": "owner/repo#PR-2",
        "head_sha": state.head_sha,
    }
    calls = 0

    def lookup(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1 and outcome == "stop":
            entry.stop()
        elif calls == 1 and outcome == "toggle":
            entry.automerge = False
        elif calls == 2:
            assert entry.status == "running"
            github.merge_pull_request.assert_not_called()
            assert owner.dispatch_once.call_count == 1
            state.ci_status = "passing"
            state.mergeability = "mergeable"
            state.changes_requested = False
            if outcome == "fix":
                state.reasons = ("fix_ci",)
            elif outcome == "head":
                state.head_sha = "new-head"
        return state

    github.work_pull_request.side_effect = lookup
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry.run()
    assert entry.status == ("stopped" if outcome == "stop" else "finished"), entry.error
    if outcome in {"merge", "head"}:
        assert github.merge_pull_request.call_args.args[2] == (
            "new-head" if outcome == "head" else "head"
        )
        assert owner.review.call_count == (2 if outcome == "head" else 1)
    else:
        github.merge_pull_request.assert_not_called()


@pytest.mark.parametrize("disable_before_lookup", [False, True])
def test_automerge_does_not_resume_after_disabled_observation(
    monkeypatch, merge_session, disable_before_lookup
):
    from workdash.autodispatch import _AutodispatchSession

    owner = merge_session
    owner.dispatch_once.side_effect = [
        {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "s",
        },
        {"status": "no_ready_task"},
    ]
    owner.review.return_value = {
        "status": "reviewed",
        "item_id": "owner/repo#PR-2",
        "head_sha": "head",
    }
    entry = _AutodispatchSession(owner, "owner/repo", None, None, automerge=True)
    github = owner.backend.github_client
    github.work_pull_request.return_value = SimpleNamespace(
        state="OPEN",
        head_sha="head",
        reasons=(),
        changes_requested=False,
        review_threads_complete=True,
        head_writable=True,
        ci_status="pending",
        mergeability="unknown",
    )
    if disable_before_lookup:

        def require_item(_):
            entry.automerge = False
            return MagicMock()

        owner.require_item.side_effect = require_item
    else:

        def wait(timeout):
            if entry.stage == "waiting":
                entry.automerge = False
            return False

        monkeypatch.setattr(entry.stop_event, "wait", wait)

    lock = MagicMock()

    def unlock(*args):
        if not entry.automerge:
            entry.automerge = True

    lock.__exit__.side_effect = unlock
    entry.lock = lock
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", lambda _: [])
    entry.run()
    assert entry.status == "finished", entry.error
    github.merge_pull_request.assert_not_called()
    assert github.work_pull_request.call_count == (0 if disable_before_lookup else 1)


def test_autodispatch_does_not_reuse_another_agents_review(monkeypatch):
    from concurrent.futures import Future

    issue = _issue_item(1)
    pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo=issue.repo,
        number=2,
        title="PR",
        created_at=issue.created_at,
        updated_at=issue.updated_at,
        url="https://github.com/owner/repo/pull/2",
    )
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[issue, pr],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    review = Future()
    session._active_reviews[("owner/repo", 2)] = ({"agent": "other"}, review)
    dispatch = MagicMock(
        side_effect=[
            {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "pr_id": "owner/repo#PR-2",
                "pane_id": "terminal_1",
                "session": "workdash",
            },
            {"status": "no_ready_task"},
        ]
    )
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.launcher.zellij", MagicMock(load_zellij_panes=lambda _: []))
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    started = session.start_autodispatch(scope="owner/repo", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(2)
        assert entry.status == "failed"
        assert "review" in entry.error and "other" in entry.error
        assert dispatch.call_count == 1
    finally:
        review.set_result({"status": "reviewed", "item_id": "owner/repo#PR-2"})
        entry.thread.join(3)


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("no-session", "Dispatch skipped."),
        ("review-request", "Dispatch is only available for issues and authored pull requests."),
    ],
)
def test_tui_dispatch_rejects_unavailable_work(case, message):
    item = _issue_item(1)
    if case == "review-request":
        item.kind = WorkItemKind.REVIEW_REQUESTED_PR
        item.item_type = WorkItemType.PR
    session = None if case == "no-session" else _tui_session(item)
    app = WorkdashApp(work_items=[item], session=session)

    async def exercise():
        async with app.run_test() as pilot:
            dashboard = app.screen
            table = app.query_one("#work-items", DataTable)
            assert table.has_focus and table.row_count == 1 and table.cursor_row == 0
            await pilot.press("d")
            assert app.screen is dashboard
            assert app.query_one("#status-footer", Static).render().plain == message

    asyncio.run(exercise())


def test_tui_dispatch_chooser_pages_and_selects_tenth():
    item = _issue_item(1)
    session = _tui_session(item)
    agents = [f"agent-{i}" for i in range(1, 21)]
    session.config.configured_code_agents.return_value = agents
    session.config.configured_analyze_agents.return_value = agents
    session.autodispatch_sessions.return_value = []
    session.start_autodispatch_for_item.return_value = _started_session("new", "owner/repo#ISSUE-1")
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            await pilot.press("d")
            lines = [widget.render().plain for widget in app.screen.query(".review-line")]
            assert "(9) agent-9" in lines
            assert not any("agent-10" in line for line in lines)
            await pilot.press("right")
            lines = [widget.render().plain for widget in app.screen.query(".review-line")]
            assert "(1) agent-10" in lines
            await pilot.press("right")
            lines = [widget.render().plain for widget in app.screen.query(".review-line")]
            assert "(2) agent-20" in lines
            await pilot.press("left", "left")
            lines = [widget.render().plain for widget in app.screen.query(".review-line")]
            assert "(9) agent-9" in lines
            await pilot.press("right", "1", "n")
            session.start_autodispatch_for_item.assert_called_once_with(
                item, agent="agent-10", automerge=False
            )

    asyncio.run(exercise())


def test_tui_empty_dispatch_chooser_does_not_start_session():
    session = _tui_session(_issue_item(1))
    session.config.configured_code_agents.return_value = ["code-only"]
    session.config.configured_analyze_agents.return_value = ["analyze-only"]
    session.autodispatch_sessions.return_value = []
    app = WorkdashApp(session=session)

    async def exercise():
        async with app.run_test() as pilot:
            await pilot.press("d")
            lines = [widget.render().plain for widget in app.screen.query(".review-line")]
            assert "No compatible agents configured." in lines
            await pilot.press("1", "escape")
            session.start_autodispatch_for_item.assert_not_called()
            assert session.autodispatch_sessions() == []

    asyncio.run(exercise())


def test_initial_check_returns_before_slow_preparation_for_unblocked_issue(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    issue = _issue_item(1)
    scope_issue = SimpleNamespace(item=issue, is_open=True, blocked=False)
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(
        session, "_ready", lambda *args, **kwargs: ScopedReadyWork([ReadyWork(issue)], scope_issue)
    )
    entered = threading.Event()
    release = threading.Event()

    def slow_code(**kwargs):
        entered.set()
        assert release.wait(3)
        return {"status": "already_running"}

    monkeypatch.setattr(session, "code", slow_code)
    started = session.start_autodispatch(scope="owner/repo#1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        assert entered.wait(1)
        assert entry.initial_check.wait(0.2)
    finally:
        release.set()
        entry.thread.join(3)


def test_initial_check_waits_for_blocker_when_candidate_disappears(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    issue = _issue_item(1)
    child = _issue_item(2)
    scope_issue = SimpleNamespace(item=issue, is_open=True, blocked=True)
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(
        session,
        "_ready",
        MagicMock(
            side_effect=[ScopedReadyWork([ReadyWork(child)], scope_issue), ScopedReadyWork([])]
        ),
    )
    entered = threading.Event()
    release = threading.Event()

    def blockers(*args):
        entered.set()
        assert release.wait(3)
        return ["owner/repo#3"]

    session.backend.github_client.open_issue_blockers.side_effect = blockers
    started = session.start_autodispatch(scope="owner/repo#1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        assert entered.wait(1)
        assert not entry.initial_check.is_set()
    finally:
        release.set()
        entry.thread.join(3)
    assert entry.initial_check.is_set()
    assert entry.snapshot()["outcome"] == "blocked by owner/repo#3"


def test_initial_check_waits_for_blocker_when_candidate_is_claimed(monkeypatch):
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    issue = _issue_item(1)
    child = _issue_item(2)
    scope_issue = SimpleNamespace(item=issue, is_open=True, blocked=True)
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(
        session, "_ready", lambda *args, **kwargs: ScopedReadyWork([ReadyWork(child)], scope_issue)
    )
    monkeypatch.setattr(session, "code", lambda **kwargs: {"status": "already_running"})
    entered = threading.Event()
    release = threading.Event()

    def blockers(*args):
        entered.set()
        assert release.wait(3)
        return ["owner/repo#3"]

    session.backend.github_client.open_issue_blockers.side_effect = blockers
    started = session.start_autodispatch(scope="owner/repo#1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        assert entered.wait(1)
        assert not entry.initial_check.is_set()
    finally:
        release.set()
        entry.thread.join(3)
    assert entry.snapshot()["outcome"] == "blocked by owner/repo#3"


def test_repository_start_does_not_wait_for_initial_check(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()

    def dispatch(**kwargs):
        entered.set()
        release.wait(3)
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    thread = threading.Thread(
        target=lambda: (
            session.start_autodispatch(scope="owner/repo"),
            returned.set(),
        )
    )
    thread.start()
    try:
        assert entered.wait(1)
        assert returned.wait(1)
    finally:
        release.set()
        thread.join(3)


def test_issue_start_request_does_not_block_control_server(autodispatch_state, monkeypatch):
    from webob import Request

    from workdash.control.httpserver.app import make_control_app

    session = autodispatch_state["session"]
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()

    def dispatch(**kwargs):
        entered.set()
        release.wait(3)
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    app = make_control_app(session)

    def start():
        response = Request.blank(
            "/api/v0/autodispatch",
            environ={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Workdash": version("workdash")},
            method="POST",
            content_type="application/json",
            body=json.dumps({"scope": "owner/repo#1", "wait_initial": True}).encode(),
        ).get_response(app)
        assert response.status_int == 200
        returned.set()

    thread = threading.Thread(target=start)
    thread.start()
    try:
        assert entered.wait(1)
        assert returned.wait(1)
    finally:
        release.set()
        thread.join(3)


def test_issue_cli_returns_while_ready_work_is_launching(autodispatch_state, monkeypatch, capsys):
    from workdash.workdash import WorkdashCommands

    session = autodispatch_state["session"]
    monkeypatch.setattr(session, "dispatch_once", WorkdashSession.dispatch_once.__get__(session))
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: None)
    monkeypatch.setattr(
        session, "_ready", lambda *args, **kwargs: ScopedReadyWork([ReadyWork(_issue_item(1))])
    )
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()

    def code(**kwargs):
        kwargs["before_launch"]()
        entered.set()
        release.wait(5)
        return {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
        }

    monkeypatch.setattr(session, "code", code)
    commands = WorkdashCommands()
    monkeypatch.setattr(
        commands._client,
        "request",
        lambda endpoint, payload: (
            session.start_autodispatch(**payload)
            if endpoint == "autodispatch"
            else session.autodispatch_status(payload["id"])
        ),
    )
    thread = threading.Thread(
        target=lambda: (
            commands.autodispatch_cli(
                target="owner/repo#1", agent="pi", group=None, stop=False, json_output=False
            ),
            returned.set(),
        )
    )
    thread.start()
    try:
        assert entered.wait(2)
        assert returned.wait(1)
        assert "running" in capsys.readouterr().out
    finally:
        release.set()
        thread.join(3)


def test_stopping_session_releases_issue_cli_waiting_for_readiness(
    autodispatch_state, monkeypatch, capsys
):
    from workdash.workdash import WorkdashCommands

    session = autodispatch_state["session"]
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()

    def dispatch(**kwargs):
        entered.set()
        release.wait(5)
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    commands = WorkdashCommands()
    monkeypatch.setattr(
        commands._client,
        "request",
        lambda endpoint, payload: (
            session.start_autodispatch(**payload)
            if endpoint == "autodispatch"
            else session.autodispatch_status(payload["id"])
        ),
    )
    thread = threading.Thread(
        target=lambda: (
            commands.autodispatch_cli(
                target="owner/repo#1", agent="pi", group=None, stop=False, json_output=False
            ),
            returned.set(),
        )
    )
    thread.start()
    try:
        assert entered.wait(2)
        session.stop_autodispatch(session.autodispatch_sessions()[0]["id"])
        assert returned.wait(1)
        assert "stopped" in capsys.readouterr().out
    finally:
        release.set()
        thread.join(3)


def _stub_scope_readiness(monkeypatch, session, issues, states):
    from workdash.work_state import select_ready_work

    def ready(scope, *args, automerge=None, **kwargs):
        candidates = select_ready_work(
            issues,
            {(state.item.repo.lower(), state.item.number): state for state in states},
            "testuser",
            True,
            automerge=automerge,
        )
        if "#ISSUE-" in scope:
            candidates = [
                candidate
                for candidate in candidates
                if candidate.item.number == int(scope.split("-")[-1])
            ]
        return ScopedReadyWork(candidates)

    monkeypatch.setattr(session, "_ready", ready)
    session.backend.github_client.resolve_issue_scope.side_effect = lambda repo, number, **kwargs: [
        next(issue for issue in issues if issue.item.number == number)
    ]
    session.backend.github_client.work_pull_request.side_effect = lambda pr, **kwargs: next(
        state for state in states if state.item == pr
    )


def test_autodispatch_epic_scope_resumes_a_descendant_open_pr(monkeypatch, tmp_path):
    from workdash.work_state import PullRequestWorkState

    epic, child = _issue_item(285), _issue_item(330)
    now = datetime.now(UTC)
    pr_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=339,
        title="Produce evidence-backed video review packages",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/339",
        closing_issue_numbers=(330,),
    )
    pr_state = PullRequestWorkState(
        item=pr_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    epic_state = _clean_issue_state(epic, has_sub_issues=True, has_open_descendants=True)
    child_state = _clean_issue_state(
        child, has_open_descendants=True, open_pull_requests=(("owner/repo", 339),)
    )
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[epic, child, pr_item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: epic_state)
    github = session.backend.github_client
    github.confirm_ready_ci.side_effect = lambda state: state
    github.resolve_issue_scope.return_value = [epic_state, child_state]
    github.evaluate_pull_requests.return_value = [pr_state]
    launch = MagicMock(
        return_value=(
            {"status": "finished", "item_id": "owner/repo#ISSUE-330", "session": "workdash"},
            None,
        )
    )
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)
    monkeypatch.setattr(session, "_review", MagicMock(return_value={"status": "nothing_to_review"}))
    _stub_scope_readiness(monkeypatch, session, [epic_state, child_state], [pr_state])
    started = session.start_autodispatch(scope="owner/repo#285", agent="pi", automerge=True)
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        launch.assert_called_once()
        assert launch.call_args.kwargs["target"].issue == child
        assert launch.call_args.kwargs["pr"] is pr_state
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_autodispatch_epic_scope_merges_approved_descendant_pr_with_automerge(
    monkeypatch, tmp_path
):
    from contextlib import contextmanager
    from dataclasses import replace

    from workdash.work_state import PullRequestWorkState

    epic, child, grandchild = _issue_item(285), _issue_item(330), _issue_item(293)
    now = datetime.now(UTC)
    pr_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=339,
        title="Produce evidence-backed video review packages",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/339",
        closing_issue_numbers=(330,),
    )
    pr_state = PullRequestWorkState(
        item=pr_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision="APPROVED",
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    epic_state = _clean_issue_state(epic, has_sub_issues=True, has_open_descendants=True)
    child_state = _clean_issue_state(
        child, has_open_descendants=True, open_pull_requests=(("owner/repo", 339),)
    )
    # The child's only open descendant is blocked by the child, so nothing in the
    # chain is dispatchable until the child's pull request merges.
    grandchild_state = _clean_issue_state(grandchild, blocked=True)
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[epic, child, pr_item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: epic_state)
    github = session.backend.github_client
    github.confirm_ready_ci.side_effect = lambda state: state

    def resolve_scope(repo, number, *, todo_repository, **kwargs):
        if number == 285:
            return [epic_state, child_state, grandchild_state]
        if number == 330:
            return [child_state, grandchild_state]
        raise AssertionError(number)

    github.resolve_issue_scope.side_effect = resolve_scope
    github.evaluate_pull_requests.return_value = [pr_state]
    github.work_pull_request.return_value = pr_state
    github.fetch_linked_issues_for_pull_request.return_value = [("owner/repo", 330)]
    github.branch_issue.return_value = SimpleNamespace(state="CLOSED")
    launch = MagicMock(
        return_value=(
            {"status": "finished", "item_id": "owner/repo#ISSUE-330", "session": "workdash"},
            None,
        )
    )
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)

    @contextmanager
    def unprotected(target, head_sha):
        yield None, False

    monkeypatch.setattr(session, "_protect_resumed_checkout", unprotected)
    issues = [epic_state, child_state, grandchild_state]
    states = [pr_state]

    def merge_pull_request(repo, number, head):
        # The merged pull request leaves the open set, so the next pass finds no
        # actionable work in the chain and the session finishes.
        states[:] = [replace(pr_state, state="MERGED")]

    github.merge_pull_request.side_effect = merge_pull_request
    _stub_scope_readiness(monkeypatch, session, issues, states)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.001)
    started = session.start_autodispatch(scope="owner/repo#285", agent="pi", automerge=True)
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        launch.assert_called_once()
        github.merge_pull_request.assert_called_once_with("owner/repo", 339, "head")
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_autodispatch_redispatch_resumes_scoped_pr_whose_issue_has_open_descendants(
    monkeypatch, tmp_path
):
    from workdash.work_state import PullRequestWorkState

    epic, child = _issue_item(285), _issue_item(330)
    now = datetime.now(UTC)
    pr_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=339,
        title="Produce evidence-backed video review packages",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/339",
        closing_issue_numbers=(330,),
    )
    pr_state = PullRequestWorkState(
        item=pr_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    epic_state = _clean_issue_state(epic, has_sub_issues=True, has_open_descendants=True)
    child_state = _clean_issue_state(
        child, has_open_descendants=True, open_pull_requests=(("owner/repo", 339),)
    )
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[epic, child, pr_item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: epic_state)
    github = session.backend.github_client
    github.confirm_ready_ci.side_effect = lambda state: state
    github.resolve_issue_scope.return_value = [epic_state, child_state]
    github.evaluate_pull_requests.return_value = [pr_state]
    github.work_pull_request.return_value = pr_state
    launch = MagicMock(
        side_effect=[
            ({"status": "nothing_to_do", "item_id": "owner/repo#ISSUE-330"}, None),
            ({"status": "no_ready_task"}, None),
        ]
    )
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)
    _stub_scope_readiness(monkeypatch, session, [epic_state, child_state], [pr_state])
    started = session.start_autodispatch(scope="owner/repo#285", agent="pi", automerge=True)
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        assert launch.call_count == 2
        for resumed_call in launch.call_args_list:
            assert resumed_call.kwargs["target"].issue == child
            assert resumed_call.kwargs["pr"] is pr_state
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_autodispatch_selected_pr_skips_blocked_coowner_and_resumes_open_one(monkeypatch, tmp_path):
    from workdash.work_state import PullRequestWorkState

    epic, blocked_child, open_child = _issue_item(285), _issue_item(330), _issue_item(331)
    now = datetime.now(UTC)
    pr_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=339,
        title="Work on 330 and 331",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/339",
        closing_issue_numbers=(330, 331),
    )
    pr_state = PullRequestWorkState(
        item=pr_item,
        state="OPEN",
        author="testuser",
        linked_issues=(blocked_child, open_child),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="failing",
        failing_checks=("ci",),
        feedback=(),
    )
    epic_state = _clean_issue_state(epic, has_sub_issues=True, has_open_descendants=True)
    blocked_state = _clean_issue_state(
        blocked_child, blocked=True, open_pull_requests=(("owner/repo", 339),)
    )
    open_state = _clean_issue_state(open_child, open_pull_requests=(("owner/repo", 339),))
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[epic, blocked_child, open_child, pr_item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope, take_over=False: epic_state)
    github = session.backend.github_client
    github.confirm_ready_ci.side_effect = lambda state: state
    github.resolve_issue_scope.return_value = [epic_state, blocked_state, open_state]
    github.work_pull_request.return_value = pr_state
    # The pinned PR closes both the blocked child and the open child, so the
    # scan must pass the blocked co-owner and resume the PR through the open
    # one instead of reporting no ready work.
    launch = MagicMock(
        return_value=(
            {"status": "finished", "item_id": "owner/repo#ISSUE-331", "session": "workdash"},
            None,
        )
    )
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)
    monkeypatch.setattr(session, "_review", MagicMock(return_value={"status": "nothing_to_review"}))
    no_ready = MagicMock(return_value={"status": "no_ready_task"})
    monkeypatch.setattr(session, "dispatch_once", no_ready)
    stub_session_dispatch(monkeypatch, session)
    started = session.start_autodispatch(scope="owner/repo#285", agent="pi", _selected_pr=pr_item)
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        assert launch.call_count == 1
        assert launch.call_args.kwargs["target"].issue == open_child
        assert launch.call_args.kwargs["pr"] is pr_state
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_autodispatch_epic_scope_skips_clean_approved_pr_and_resumes_next_descendant(
    monkeypatch, tmp_path
):
    from workdash.work_state import PullRequestWorkState

    epic, child_a, child_b = _issue_item(285), _issue_item(330), _issue_item(331)
    now = datetime.now(UTC)

    def pr_item(number: int, closing: int) -> WorkItem:
        return WorkItem(
            kind=WorkItemKind.AUTHORED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=number,
            title=f"Work on {closing}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/pull/{number}",
            closing_issue_numbers=(closing,),
        )

    pr_a_item, pr_b_item = pr_item(339, 330), pr_item(340, 331)
    # Without automerge, only child B's failing CI needs work.
    pr_a_state = PullRequestWorkState(
        item=pr_a_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child_a,),
        head_sha="head-a",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision="APPROVED",
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    pr_b_state = PullRequestWorkState(
        item=pr_b_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child_b,),
        head_sha="head-b",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="failing",
        failing_checks=("ci",),
        feedback=(),
    )
    epic_state = _clean_issue_state(epic, has_sub_issues=True, has_open_descendants=True)
    child_a_state = _clean_issue_state(child_a, open_pull_requests=(("owner/repo", 339),))
    child_b_state = _clean_issue_state(child_b, open_pull_requests=(("owner/repo", 340),))
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[epic, child_a, child_b, pr_a_item, pr_b_item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: epic_state)
    github = session.backend.github_client
    github.confirm_ready_ci.side_effect = lambda state: state
    github.resolve_issue_scope.return_value = [epic_state, child_a_state, child_b_state]
    github.evaluate_pull_requests.side_effect = [[pr_a_state], [pr_b_state]]
    launch = MagicMock(
        return_value=(
            {"status": "finished", "item_id": "owner/repo#ISSUE-331", "session": "workdash"},
            None,
        )
    )
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)
    monkeypatch.setattr(session, "_review", MagicMock(return_value={"status": "nothing_to_review"}))
    _stub_scope_readiness(
        monkeypatch, session, [epic_state, child_a_state, child_b_state], [pr_a_state, pr_b_state]
    )
    code = MagicMock(return_value={"status": "already_running"})
    monkeypatch.setattr(session, "code", code)

    started = session.start_autodispatch(scope="owner/repo#285", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        code.assert_called_once()
        assert code.call_args.kwargs["target"] == "owner/repo#ISSUE-331"
        launch.assert_not_called()
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_autodispatch_scope_pr_no_ready_task_still_scans_descendant_prs(monkeypatch, tmp_path):
    from workdash.work_state import PullRequestWorkState

    epic, child = _issue_item(285), _issue_item(330)
    now = datetime.now(UTC)

    def pr_item(number: int, closing: int) -> WorkItem:
        return WorkItem(
            kind=WorkItemKind.AUTHORED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=number,
            title=f"Work on {closing}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/pull/{number}",
            closing_issue_numbers=(closing,),
        )

    pr_epic_item, pr_child_item = pr_item(339, 285), pr_item(340, 330)
    # Without automerge, the descendant's failing CI needs work first.
    pr_epic_state = PullRequestWorkState(
        item=pr_epic_item,
        state="OPEN",
        author="testuser",
        linked_issues=(epic,),
        head_sha="head-epic",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision="APPROVED",
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    pr_child_state = PullRequestWorkState(
        item=pr_child_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child,),
        head_sha="head-child",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="failing",
        failing_checks=("ci",),
        feedback=(),
    )
    epic_state = _clean_issue_state(
        epic,
        has_sub_issues=True,
        has_open_descendants=True,
        open_pull_requests=(("owner/repo", 339),),
    )
    child_state = _clean_issue_state(child, open_pull_requests=(("owner/repo", 340),))
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[epic, child, pr_epic_item, pr_child_item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: epic_state)
    github = session.backend.github_client
    github.confirm_ready_ci.side_effect = lambda state: state
    github.resolve_issue_scope.return_value = [epic_state, child_state]
    github.evaluate_pull_requests.side_effect = [[pr_epic_state], [pr_child_state]]
    launch = MagicMock(
        return_value=(
            {"status": "finished", "item_id": "owner/repo#ISSUE-330", "session": "workdash"},
            None,
        )
    )
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)
    monkeypatch.setattr(session, "_review", MagicMock(return_value={"status": "nothing_to_review"}))
    _stub_scope_readiness(
        monkeypatch, session, [epic_state, child_state], [pr_epic_state, pr_child_state]
    )
    code = MagicMock(return_value={"status": "already_running"})
    monkeypatch.setattr(session, "code", code)

    started = session.start_autodispatch(scope="owner/repo#285", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        code.assert_called_once()
        assert code.call_args.kwargs["target"] == "owner/repo#ISSUE-330"
        launch.assert_not_called()
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_branch_lookup_failure_reaches_server_log(monkeypatch, tmp_path):
    from gh_work_state_fake import install_fake_github
    from workdash.control.httpserver.app import WorkdashControlServer
    from workdash.github_client import GitHubClient

    github = install_fake_github(monkeypatch)
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    log = tmp_path / "workdash.log"
    monkeypatch.setattr("workdash.control.httpserver.app.SERVER_LOG_PATH", log)
    server = WorkdashControlServer(MagicMock(primary_address=("127.0.0.1", 0), listeners=()))
    server.start()
    try:
        GitHubClient()._required_checks("owner/repo", "main")
        logged = log.read_text()
        assert "Branch rules unavailable for owner/repo:main" in logged
        assert "HTTP 403" in logged
    finally:
        server.stop()


def test_automerge_confirms_classified_checks_from_github(monkeypatch, merge_session):
    from gh_work_state_fake import HEAD_SHA, check_run, install_fake_github
    from workdash.autodispatch import _AutodispatchSession
    from workdash.github_client import GitHubClient

    fake = install_fake_github(monkeypatch)
    pr = fake.add_pull_request("owner/repo#51")
    fake.ruleset_checks[("owner/repo", "main")] = "unreadable"
    github = GitHubClient()
    item = github.evaluate_pull_requests(
        [("owner/repo", 51)], github_username="testuser", todo_repository="testuser/todos"
    )[0].item
    merge = MagicMock()
    monkeypatch.setattr(github, "merge_pull_request", merge)
    merge_session.backend.github_client = github
    entry = _AutodispatchSession(merge_session, "owner/repo", None, None, automerge=True)
    clock = [100.0]
    monkeypatch.setattr("workdash.autodispatch.time.monotonic", lambda: clock[0])

    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == "waiting"
    pr["checks"][HEAD_SHA].append(check_run("lint"))
    clock[0] += 30
    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == "waiting"
    merge.assert_not_called()
    clock[0] += 30
    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == "merged"
    merge.assert_called_once_with("owner/repo", 51, HEAD_SHA)


@pytest.mark.parametrize("interruption", ["pending", "failure"])
def test_automerge_restarts_confirmation_after_checks_stop_passing(
    monkeypatch, merge_session, interruption
):
    from gh_work_state_fake import HEAD_SHA, check_run, install_fake_github
    from workdash.autodispatch import _AutodispatchSession
    from workdash.github_client import GitHubClient

    fake = install_fake_github(monkeypatch)
    pr = fake.add_pull_request("owner/repo#51")
    fake.ruleset_checks[("owner/repo", "main")] = "unreadable"
    github = GitHubClient()
    item = github.evaluate_pull_requests(
        [("owner/repo", 51)], github_username="testuser", todo_repository="testuser/todos"
    )[0].item
    merge = MagicMock()
    monkeypatch.setattr(github, "merge_pull_request", merge)
    merge_session.backend.github_client = github
    entry = _AutodispatchSession(merge_session, "owner/repo", None, None, automerge=True)
    clock = [100.0]
    monkeypatch.setattr("workdash.autodispatch.time.monotonic", lambda: clock[0])

    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == "waiting"
    clock[0] += 20
    pr["checks"][HEAD_SHA] = [
        check_run("tests", None, status="IN_PROGRESS")
        if interruption == "pending"
        else check_run("tests", "FAILURE")
    ]
    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == (
        "waiting" if interruption == "pending" else "redispatch"
    )
    pr["checks"][HEAD_SHA] = [check_run("tests")]
    clock[0] += 1
    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == "waiting"
    clock[0] += 29
    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == "waiting"
    merge.assert_not_called()
    clock[0] += 1
    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == "merged"
    merge.assert_called_once_with("owner/repo", 51, HEAD_SHA)


@pytest.mark.parametrize("checks", [[check_run("tests")], []], ids=["passing", "no-checks"])
def test_dispatch_selection_uses_confirmed_observed_ci(monkeypatch, tmp_path, checks):
    from bdd.steps.common import ensure_api_session

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#2",), checks={HEAD_SHA: checks})
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.1)
    session = ensure_api_session({}, [_issue_item(1)], tmp_path)
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", lambda item: ("feature", "owner/repo")
    )
    review = MagicMock(return_value={"status": "nothing_to_review"})
    monkeypatch.setattr(session, "_review", review)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)

    started = session.start_autodispatch(scope="owner/repo#1", agent="codex", automerge=True)
    entry = session._autodispatch[started["id"]]
    try:
        assert entry.initial_check.wait(5)
        assert entry.thread.is_alive()
        review.assert_not_called()

        now[0] += 30
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        review.assert_called_once()
        assert review.call_args.kwargs["target"].pr.number == 51
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_resumed_pr_waits_for_observed_checks_to_stabilize(monkeypatch, tmp_path):
    from bdd.steps.common import ensure_api_session
    from workdash.autodispatch import _AutodispatchSession

    fake = install_fake_github(monkeypatch)
    fake.add_issue("owner/repo#1")
    pr = fake.add_pull_request("owner/repo#51", closes=("owner/repo#1",))
    fake.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    session = ensure_api_session({}, [_issue_item(1)], tmp_path)
    github = session.backend.github_client
    issue = github.resolve_issue_scope("owner/repo", 1, todo_repository="testuser/todos")[0]
    item = github.evaluate_pull_requests(
        [("owner/repo", 51)], github_username="testuser", todo_repository="testuser/todos"
    )[0].item
    launch = MagicMock(
        side_effect=lambda **kwargs: (
            {"status": "no_ready_task" if kwargs["leave_if_clean"] else "nothing_to_review"},
            None,
        )
    )
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    entry = _AutodispatchSession(session, "owner/repo#1", None, None, automerge=True)

    def resume():
        return entry._resume_issue(issue, "codex", lambda _: None, pending_pr=item)

    assert resume() is None
    now[0] += 20
    pr["checks"][HEAD_SHA] = [check_run("tests", None, status="IN_PROGRESS")]
    assert resume() is None
    assert launch.call_args.kwargs["leave_if_clean"]
    pr["checks"][HEAD_SHA] = [check_run("tests")]
    now[0] += 10
    assert resume() is None
    now[0] += 29
    assert resume() is None
    assert launch.call_args.kwargs["leave_if_clean"]
    now[0] += 1
    assert resume() is not None
    assert launch.call_args.kwargs["pr"].resume_stage == "review"
    pr["checks"][HEAD_SHA] = [check_run("tests", "FAILURE")]
    assert resume() is not None
    assert launch.call_args.kwargs["pr"].resume_stage == "fix_ci"


@pytest.mark.parametrize(
    "checks",
    [[check_run("tests")], [check_run("tests", None, status="IN_PROGRESS")]],
    ids=["confirming", "pending"],
)
def test_observed_ci_wait_reconciles_real_checkout_before_review(monkeypatch, tmp_path, checks):
    from dataclasses import replace

    from bdd.steps.common import ensure_api_session
    from workdash.autodispatch import _AutodispatchSession

    fake = install_fake_github(monkeypatch)
    fake.add_issue("owner/repo#1")
    fake.add_pull_request("owner/repo#51", closes=("owner/repo#1",), checks={HEAD_SHA: checks})
    fake.ruleset_checks[("owner/repo", "main")] = "unreadable"
    session = ensure_api_session({}, [_issue_item(1)], tmp_path)
    checkout = Path(session.config.workdir) / "owner_repo_1"
    checkout.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(["git", "-C", str(checkout), *args], text=True).strip()

    git("init", "-q", "-b", "feature")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    (checkout / "file").write_text("published")
    git("add", "file")
    git("commit", "-qm", "published")
    head = git("rev-parse", "HEAD")
    git("remote", "add", "origin", "https://github.com/owner/repo.git")
    git("update-ref", "refs/remotes/origin/feature", head)
    git("branch", "--set-upstream-to=origin/feature", "feature")
    (checkout / "file").write_text("local work")
    github = session.backend.github_client
    original = github.work_pull_request
    monkeypatch.setattr(
        github, "work_pull_request", lambda *a, **kw: replace(original(*a, **kw), head_sha=head)
    )
    monkeypatch.setattr(github, "fetch_worktree_head", lambda item: ("feature", "owner/repo"))
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    monkeypatch.setattr(session.git, "refresh_worktree", lambda path: None)
    launch = MagicMock(
        return_value={
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "session": "s",
            "pane_id": "p",
        }
    )
    monkeypatch.setattr(session, "_launch_coding_pane", launch)
    review = MagicMock()
    monkeypatch.setattr(session, "_review", review)
    issue = github.resolve_issue_scope("owner/repo", 1, todo_repository="testuser/todos")[0]
    item = github.evaluate_pull_requests(
        [("owner/repo", 51)], github_username="testuser", todo_repository="testuser/todos"
    )[0].item
    entry = _AutodispatchSession(session, "owner/repo#1", None, None, automerge=True)
    resumed = entry._resume_issue(issue, "codex", lambda _: None, pending_pr=item)
    assert resumed is not None
    assert resumed.reconciliation == checkout
    assert launch.call_args.args[2] == str(checkout)
    assert "unpublished" in launch.call_args.args[3].lower()
    (checkout / "file").write_text("published")
    assert entry._review_and_merge(resumed.result, resumed, "codex")
    review.assert_not_called()


def test_selected_pr_stays_selected_while_observed_ci_is_confirmed(monkeypatch, tmp_path):
    from bdd.steps.common import ensure_api_session

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#50", closes=("owner/repo#1",))
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",))
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.05)
    session = ensure_api_session({}, [_issue_item(1)], tmp_path)
    client = session.backend.github_client
    selected = client.evaluate_pull_requests(
        [("owner/repo", 51)], github_username="testuser", todo_repository="testuser/todos"
    )[0].item
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    monkeypatch.setattr(client, "fetch_worktree_head", lambda item: ("feature", "owner/repo"))
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)
    review = MagicMock(return_value={"status": "nothing_to_review"})
    monkeypatch.setattr(session, "_review", review)
    work_pr = MagicMock(wraps=client.work_pull_request)
    polled = threading.Event()

    def poll_pr(*args, **kwargs):
        result = work_pr(*args, **kwargs)
        if work_pr.call_count >= 3:
            polled.set()
        return result

    monkeypatch.setattr(client, "work_pull_request", poll_pr)

    started = session.start_autodispatch(
        scope="owner/repo#1", agent="codex", automerge=True, _selected_pr=selected
    )
    entry = session._autodispatch[started["id"]]
    try:
        assert entry.initial_check.wait(5)
        assert polled.wait(5)
        review.assert_not_called()
        now[0] += 30
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        review.assert_called_once()
        assert review.call_args.kwargs["target"].pr.number == 51
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_automerge_toggle_applies_to_next_repository_selection(monkeypatch, tmp_path):
    from bdd.steps.common import ensure_api_session
    from workdash.autodispatch import _AutodispatchSession

    github = install_fake_github(monkeypatch)
    first = github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#2",))
    session = ensure_api_session({}, [], tmp_path)
    entry = _AutodispatchSession(session, "owner/repo", None, "codex")
    session._autodispatch[entry.id] = entry
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    monkeypatch.setattr(
        session,
        "code",
        lambda **kwargs: {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "s",
        },
    )
    monkeypatch.setattr(entry, "_wait_for_pane", lambda _: None)
    launch = MagicMock(return_value=({"status": "finished", "item_id": "owner/repo#ISSUE-2"}, None))
    monkeypatch.setattr(session, "_launch_resumed_work", launch)

    def review(result, resumed, selected):
        if resumed is None:
            first["state"] = "CLOSED"
            assert session.toggle_automerge(entry.id)
        else:
            entry.stop_event.set()
        return True

    monkeypatch.setattr(entry, "_review_and_merge", review)
    entry.run()
    assert launch.call_count == 1, entry.error
    assert launch.call_args.kwargs["pr"].item.number == 51


@pytest.mark.parametrize(
    "automerge,checks,expected",
    [
        (False, [check_run("tests")], False),
        (True, [check_run("tests")], True),
        (False, [check_run("tests", "FAILURE")], True),
    ],
)
def test_selected_pr_obeys_automerge_eligibility(
    monkeypatch, tmp_path, automerge, checks, expected
):
    from bdd.steps.common import ensure_api_session

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#50", closes=("owner/repo#1",))
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), checks={HEAD_SHA: checks})
    session = ensure_api_session({}, [], tmp_path)
    client = session.backend.github_client
    selected = client.evaluate_pull_requests(
        [("owner/repo", 51)], github_username="testuser", todo_repository="testuser/todos"
    )[0].item
    launch = MagicMock(
        return_value=({"status": "finished", "item_id": "owner/repo#ISSUE-1", "session": "s"}, None)
    )
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)
    monkeypatch.setattr(session, "_review", MagicMock(return_value={"status": "nothing_to_review"}))
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)
    started = session.start_autodispatch(
        scope="owner/repo#1", agent="codex", automerge=automerge, _selected_pr=selected
    )
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        if expected:
            launch.assert_called_once()
            assert launch.call_args.kwargs["target"].pr == selected
        else:
            launch.assert_not_called()
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


@pytest.mark.parametrize("automerge", [False, True])
@pytest.mark.parametrize("scope", ["owner/repo#1", "owner/repo#2", "owner/repo"])
@pytest.mark.parametrize("stage", ["review", "approved", "fix"])
def test_resume_pr_respects_automerge_for_all_scopes(
    monkeypatch, tmp_path, automerge, scope, stage
):
    from bdd.steps.common import ensure_api_session

    fake = install_fake_github(monkeypatch)
    fake.add_issue("owner/repo#2")
    fake.add_issue("owner/repo#1", parent="owner/repo#2")
    pr = fake.add_pull_request("owner/repo#51", closes=("owner/repo#1",))
    if stage == "approved":
        pr["review_decision"] = "APPROVED"
    elif stage == "fix":
        pr["checks"][HEAD_SHA] = [check_run("tests", "FAILURE")]
    session = ensure_api_session({}, [_issue_item(1), _issue_item(2)], tmp_path)
    launch = MagicMock(return_value=({"status": "no_ready_task"}, None))
    pane = MagicMock(return_value={"status": "already_running"})
    checkout = MagicMock(return_value=str(tmp_path))
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    monkeypatch.setattr(session, "_launch_coding_pane", pane)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", checkout)
    monkeypatch.setattr("workdash.control.session.existing_worktree_path", lambda *a, **k: None)
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda *a, **k: None)
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", lambda item: ("issue-1", item.repo)
    )
    session.git = MagicMock()
    session.git.branch_tracks_repository.return_value = True
    started = session.start_autodispatch(scope=scope, agent="codex", automerge=automerge)
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
        if stage == "fix" and scope != "owner/repo#1":
            from workdash.models import worktree_item_number

            launch.assert_not_called()
            pane.assert_called_once()
            item = checkout.call_args.args[1]
            assert (item.number, worktree_item_number(item)) == (51, 1)
            prompt = pane.call_args.args[3]
            assert "https://github.com/owner/repo/pull/51" in prompt
            assert "failing checks: tests" in prompt
            assert "Do not create another pull request" in prompt
        elif automerge or stage == "fix":
            pane.assert_not_called()
            launch.assert_called_once()
            assert launch.call_args.kwargs["target"].pr.number == 51
            assert launch.call_args.kwargs["target"].pr.repo == "owner/repo"
        else:
            pane.assert_not_called()
            launch.assert_not_called()
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


@pytest.mark.parametrize("scope", ["owner/repo#1", "owner/repo"])
@pytest.mark.parametrize("automerge", [False, True])
def test_resume_uses_first_pull_request_despite_later_other_author(
    monkeypatch, tmp_path, scope, automerge
):
    from bdd.steps.common import ensure_api_session
    from workdash.autodispatch import _AutodispatchSession

    fake = install_fake_github(monkeypatch)
    fake.add_issue("owner/repo#1")
    fake.add_pull_request(
        "owner/repo#50",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    fake.add_pull_request("owner/repo#51", closes=("owner/repo#1",), author="someone-else")
    session = ensure_api_session({}, [_issue_item(1)], tmp_path)
    issue = session.backend.github_client.resolve_issue_scope(
        "owner/repo", 1, todo_repository="testuser/todos"
    )[0]
    launch = MagicMock(return_value=({"status": "nothing_to_review"}, None))
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    entry = _AutodispatchSession(session, scope, None, None, automerge=automerge)
    entry._resume_issue(issue, "codex", lambda _: None)
    assert launch.call_args.kwargs["target"].pr.number == 50


@pytest.mark.parametrize("scope", ["owner/repo#1", "owner/repo"])
def test_resume_issue_scope_keeps_first_linked_pull_request(monkeypatch, tmp_path, scope):
    from bdd.steps.common import ensure_api_session
    from workdash.autodispatch import _AutodispatchSession

    fake = install_fake_github(monkeypatch)
    fake.add_issue("owner/repo#1")
    fake.add_pull_request("owner/repo#50", closes=("owner/repo#1",))
    fake.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session = ensure_api_session({}, [_issue_item(1)], tmp_path)
    issue = session.backend.github_client.resolve_issue_scope(
        "owner/repo", 1, todo_repository="testuser/todos"
    )[0]
    launch = MagicMock(return_value=({"status": "nothing_to_review"}, None))
    monkeypatch.setattr(session, "_launch_resumed_work", launch)
    entry = _AutodispatchSession(session, scope, None, None)
    entry._resume_issue(issue, "codex", lambda _: None)
    launch.assert_not_called()


def test_repository_automerge_dispatches_child_before_retrying_parent(monkeypatch):
    from workdash.work_state import PullRequestWorkState

    parent, child = _issue_item(10), _issue_item(11)
    pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo=parent.repo,
        number=12,
        title="PR",
        created_at=parent.created_at,
        updated_at=parent.updated_at,
        url="https://github.com/owner/repo/pull/12",
    )
    state = PullRequestWorkState(
        item=pr,
        state="OPEN",
        author="testuser",
        linked_issues=(parent,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision="APPROVED",
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    parent_state = _clean_issue_state(
        parent, has_open_descendants=True, open_pull_requests=((parent.repo, 12),)
    )
    child_state = _clean_issue_state(child)
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser", agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}
        ),
        backend=MagicMock(),
        work_items=[parent, child, pr],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: None)
    github = session.backend.github_client
    github.resolve_issue_scope.side_effect = lambda repo, number, **kwargs: (
        [parent_state, child_state] if number == 10 else [child_state]
    )
    github.work_pull_request.return_value = state
    github.confirm_ready_ci.side_effect = lambda value: value
    github.fetch_linked_issues_for_pull_request.return_value = [(parent.repo, parent.number)]
    monkeypatch.setattr(session, "_resumed_work_claim", lambda target: None)
    monkeypatch.setattr(
        session,
        "_launch_resumed_work",
        lambda **kwargs: (
            {"status": "finished", "item_id": "owner/repo#ISSUE-10", "session": "workdash"},
            None,
        ),
    )
    calls = []

    def dispatch(**kwargs):
        calls.append(kwargs.get("exclude_item_id"))
        if len(calls) > 2:
            return {"status": "no_ready_task"}
        if kwargs.get("exclude_item_id") == "owner/repo#ISSUE-10":
            return {"status": "nothing_to_do", "item_id": "owner/repo#ISSUE-11"}
        return kwargs["resume_pull_request"](ReadyWork(item=parent, pull_request=state))

    monkeypatch.setattr(session, "_dispatch_once", dispatch)
    started = session.start_autodispatch(scope="owner/repo", agent="pi", automerge=True)
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert calls[:2] == [None, "owner/repo#ISSUE-10"]
    finally:
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)


def test_autodispatch_issue_and_repository_scope_choose_oldest_descendant_pr(monkeypatch):
    from datetime import timedelta

    from workdash.work_state import PullRequestWorkState, select_ready_work

    root, first, second = _issue_item(1), _issue_item(2), _issue_item(3)
    now = datetime.now(UTC)
    prs = [
        WorkItem(
            kind=WorkItemKind.AUTHORED_PR,
            item_type=WorkItemType.PR,
            repo=root.repo,
            number=number,
            title="PR",
            created_at=now - timedelta(days=age),
            updated_at=now,
            url=f"https://github.com/owner/repo/pull/{number}",
        )
        for number, age in [(10, 1), (11, 2)]
    ]
    states = [
        PullRequestWorkState(
            item=pr,
            state="OPEN",
            author="testuser",
            linked_issues=(issue,),
            head_sha="head",
            head_writable=True,
            base_ref="main",
            base_head_sha="base",
            mergeability="mergeable",
            review_decision="APPROVED",
            ci_status="passing",
            failing_checks=(),
            feedback=(),
        )
        for pr, issue in zip(prs, (first, second))
    ]
    tree = [
        _clean_issue_state(root, has_sub_issues=True, has_open_descendants=True),
        _clean_issue_state(first, open_pull_requests=((root.repo, 10),)),
        _clean_issue_state(second, open_pull_requests=((root.repo, 11),)),
    ]
    chosen = []
    for scope in ("owner/repo#1", "owner/repo"):
        session = WorkdashSession(
            config=WorkdashConfig(
                github_username="testuser", agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}
            ),
            backend=MagicMock(),
            work_items=[root, first, second, *prs],
            suggestion_markers={},
            zellij_session="workdash",
            primary_address=("127.0.0.1", 18765),
        )
        github = session.backend.github_client
        monkeypatch.setattr(
            session, "prepare_autodispatch", lambda scope: tree[0] if "#" in scope else None
        )
        github.resolve_issue_scope.side_effect = lambda repo, number, **kwargs: (
            tree if number == 1 else [tree[number - 1]]
        )
        github.evaluate_pull_requests.side_effect = lambda refs, **kwargs: [
            states[number - 10] for _, number in refs
        ]
        github.work_pull_request.side_effect = lambda pr, **kwargs: states[pr.number - 10]
        github.confirm_ready_ci.side_effect = lambda state: state
        monkeypatch.setattr(
            session,
            "_launch_resumed_work",
            lambda **kwargs: (
                chosen.append(kwargs["pr"].item.number) or {"status": "no_ready_task"},
                None,
            ),
        )

        def dispatch(**kwargs):
            candidates = select_ready_work(
                tree,
                {(s.item.repo.lower(), s.item.number): s for s in states},
                "testuser",
                True,
                automerge=True,
            )
            kwargs["resume_pull_request"](candidates[0])
            return {"status": "no_ready_task"}

        monkeypatch.setattr(session, "_dispatch_once", dispatch)
        started = session.start_autodispatch(scope=scope, agent="pi", automerge=True)
        entry = session._autodispatch[started["id"]]
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished", entry.error
    assert chosen == [11, 11]


def test_repository_autodispatch_continues_after_issue_closure_timeout(
    monkeypatch, autodispatch_state, caplog
):
    from bdd.steps.autodispatch import prepare_merge

    prepare_merge(autodispatch_state, monkeypatch)
    session = autodispatch_state["session"]
    github = session.backend.github_client
    github.fetch_linked_issues_for_pull_request.return_value = [("owner/repo", 1)]
    clock = [0.0]
    monkeypatch.setattr("workdash.autodispatch.time", SimpleNamespace(monotonic=lambda: clock[0]))

    def issue(*args, deadline):
        clock[0] = deadline
        return SimpleNamespace(state="OPEN")

    github.branch_issue.side_effect = issue
    started = session.start_autodispatch(scope="owner/repo", agent="pi", automerge=True)
    entry = session._autodispatch[started["id"]]
    wait_for(lambda: bool(autodispatch_state["panes"]))
    autodispatch_state["panes"].clear()
    entry.thread.join(5)
    assert not entry.thread.is_alive()
    assert entry.status == "finished", entry.error
    assert "Timed out waiting for issues" in caplog.text
    assert session.dispatch_once.call_count == 2


@pytest.mark.parametrize("outcome", ["timeout", "stopped", "no_links"])
def test_automerge_waits_at_most_a_minute_for_linked_issues(
    monkeypatch, merge_session, caplog, outcome
):
    from workdash.autodispatch import _AutodispatchSession

    github = merge_session.backend.github_client
    github.fetch_linked_issues_for_pull_request.return_value = (
        [] if outcome == "no_links" else [("other/repo", 7)]
    )
    github.branch_issue.return_value = SimpleNamespace(state="OPEN")
    entry = _AutodispatchSession(merge_session, "owner/repo", None, None, automerge=True)
    monkeypatch.setattr(entry, "_merge_readiness", lambda *args, **kwargs: "ready")
    clock = [0.0]
    monkeypatch.setattr("workdash.autodispatch.time.monotonic", lambda: clock[0])

    def wait(seconds):
        clock[0] += seconds
        if outcome == "stopped":
            entry.stop_event.set()
            return True
        return False

    monkeypatch.setattr(entry.stop_event, "wait", wait)
    item = _issue_item(2)
    expected = "merged_unclosed" if outcome == "timeout" else "merged"
    assert entry._attempt_merge(item, HEAD_SHA, None, require_approval=False) == expected
    github.merge_pull_request.assert_called_once_with("owner/repo", 2, HEAD_SHA)
    if outcome == "timeout":
        assert clock[0] == 60
        assert "other/repo" in caplog.text and "owner/repo#2" in caplog.text
        assert entry._unclosed_merge_issues == (("other/repo", 7),)
    elif outcome == "stopped":
        assert clock[0] == 1
    else:
        github.branch_issue.assert_not_called()
        assert clock[0] == 0


def test_post_merge_lookup_runs_outside_checkout_guard_with_deadline(monkeypatch, merge_session):
    import contextlib

    from workdash.autodispatch import _AutodispatchSession

    github = merge_session.backend.github_client
    entry = _AutodispatchSession(merge_session, "owner/repo", None, None, automerge=True)
    monkeypatch.setattr(entry, "_merge_readiness", lambda *args, **kwargs: "ready")
    monkeypatch.setattr(entry, "_merge_revealed_dependencies", lambda resumed: False)
    monkeypatch.setattr(entry, "_wait_for_claim", lambda claim: False)
    monkeypatch.setattr(merge_session, "_resumed_work_claim", lambda target: None)
    state = SimpleNamespace(state="OPEN", head_sha=HEAD_SHA)
    github.work_pull_request.return_value = state
    guarded = [False]

    @contextlib.contextmanager
    def guard(*args):
        guarded[0] = True
        yield None, False
        guarded[0] = False

    monkeypatch.setattr(merge_session, "_protect_resumed_checkout", guard)
    monkeypatch.setattr("workdash.autodispatch.time.monotonic", lambda: 100.0)

    def lookup(repo, number, *, deadline):
        assert not guarded[0]
        assert deadline == 160.0
        return [("other/repo", 7)]

    def issue(repo, number, *, deadline):
        assert not guarded[0]
        assert deadline == 160.0
        return SimpleNamespace(state="CLOSED")

    github.fetch_linked_issues_for_pull_request.side_effect = lookup
    github.branch_issue.side_effect = issue
    resumed = SimpleNamespace(target=object())
    assert (
        entry._attempt_merge(_issue_item(2), HEAD_SHA, resumed, require_approval=False) == "merged"
    )


@pytest.mark.parametrize("failure", ["lookup", "poll"])
def test_automerge_retries_transient_linked_issue_errors(monkeypatch, merge_session, failure):
    from workdash.autodispatch import _AutodispatchSession

    github = merge_session.backend.github_client
    github.fetch_linked_issues_for_pull_request.return_value = [("other/repo", 7)]
    github.branch_issue.return_value = SimpleNamespace(state="CLOSED")
    if failure == "lookup":
        github.fetch_linked_issues_for_pull_request.side_effect = [
            RuntimeError("unavailable"),
            [("other/repo", 7)],
        ]
    else:
        github.branch_issue.side_effect = [
            RuntimeError("unavailable"),
            SimpleNamespace(state="CLOSED"),
        ]
    entry = _AutodispatchSession(merge_session, "owner/repo", None, None, automerge=True)
    monkeypatch.setattr(entry, "_merge_readiness", lambda *args, **kwargs: "ready")
    clock = [0.0]
    monkeypatch.setattr("workdash.autodispatch.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        entry.stop_event, "wait", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    assert entry._attempt_merge(_issue_item(2), HEAD_SHA, None, require_approval=False) == "merged"
    assert github.branch_issue.call_count == (1 if failure == "lookup" else 2)
    assert clock[0] == 1


def test_repository_autodispatch_waits_for_all_linked_issues(monkeypatch, autodispatch_state):
    from bdd.steps.autodispatch import prepare_merge

    prepare_merge(autodispatch_state, monkeypatch)
    session = autodispatch_state["session"]
    github = session.backend.github_client
    github.fetch_linked_issues_for_pull_request.return_value = [
        ("owner/repo", 1),
        ("owner/repo", 2),
    ]
    observed = threading.Event()
    release = threading.Event()

    def issue(repo, number, *, deadline):
        if number == 1:
            return SimpleNamespace(state="CLOSED")
        if observed.is_set():
            assert release.wait(5)
            return SimpleNamespace(state="CLOSED")
        observed.set()
        return SimpleNamespace(state="OPEN")

    github.branch_issue.side_effect = issue
    try:
        session.start_autodispatch(scope="owner/repo", agent="pi", automerge=True)
        wait_for(lambda: bool(autodispatch_state["panes"]))
        autodispatch_state["panes"].clear()
        wait_for(lambda: bool(autodispatch_state["merged"]))
        wait_for(lambda: github.branch_issue.call_count >= 3)
        session.dispatch_once.assert_called_once()
        release.set()
        wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
        assert session.dispatch_once.call_count == 2
    finally:
        release.set()


def test_repository_autodispatch_waits_for_linked_issue_to_close(monkeypatch, autodispatch_state):
    from bdd.steps.autodispatch import prepare_merge

    prepare_merge(autodispatch_state, monkeypatch)
    session = autodispatch_state["session"]
    github = session.backend.github_client
    github.fetch_linked_issues_for_pull_request.return_value = [("owner/repo", 1)]
    observed = threading.Event()
    release = threading.Event()

    def issue(*args, deadline=None):
        if observed.is_set():
            assert release.wait(5)
            return SimpleNamespace(state="CLOSED")
        observed.set()
        return SimpleNamespace(state="OPEN")

    github.branch_issue.side_effect = issue
    try:
        session.start_autodispatch(scope="owner/repo", agent="pi", automerge=True)
        wait_for(lambda: bool(autodispatch_state["panes"]))
        autodispatch_state["panes"].clear()
        wait_for(lambda: bool(autodispatch_state["merged"]))
        wait_for(lambda: github.branch_issue.call_count >= 2)
        session.dispatch_once.assert_called_once()
        release.set()
        wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
        assert session.dispatch_once.call_count == 2
    finally:
        release.set()


@pytest.mark.parametrize("blocker_status", ["running", "blocked"])
def test_queued_session_waits_for_descendant_session(monkeypatch, blocker_status):
    """A session whose descendant is active in another session queues instead of finishing."""
    from workdash.autodispatch import _AutodispatchSession

    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    child = _issue_item(2)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    child_state = _clean_issue_state(child)

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: parent_state)
    session.backend.github_client.resolve_issue_scope.return_value = [parent_state, child_state]
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr("workdash.autodispatch._QUEUED_POLL_SCHEDULE", ((24 * 3600, 0.01),))

    # Another session is actively working on the child.
    blocker = _AutodispatchSession(session, "owner/repo#ISSUE-2", None, "pi")
    blocker.status = blocker.Status.RUNNING
    blocker.current_item = "owner/repo#ISSUE-2"
    session._autodispatch[blocker.id] = blocker
    if blocker_status == "blocked":
        blocker.pane = ("workdash", "terminal_2")
        monkeypatch.setattr(session.autoclose, "blocked", lambda *pane: pane == blocker.pane)
    assert blocker.snapshot()["status"] == blocker_status

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        wait_for(lambda: entry.status == "queued")
        snap = entry.snapshot()
        assert snap["status"] == "queued"
        assert snap["queued_behind"] == "owner/repo#ISSUE-2"

        # When the blocker goes away, the session leaves the queue. Install the
        # launching dispatch before retiring the blocker, so no poll can see the
        # old no_ready_task dispatch next to a finished blocker and finish early.
        monkeypatch.setattr(
            session,
            "dispatch_once",
            MagicMock(
                return_value={
                    "status": "launched",
                    "item_id": "owner/repo#ISSUE-1",
                    "pane_id": "terminal_1",
                    "session": "workdash",
                }
            ),
        )
        session.backend.github_client.resolve_issue_scope.return_value = [parent_state]
        blocker.status = blocker.Status.FINISHED
        blocker.current_item = None
        wait_for(lambda: entry.status == "running")
        assert entry.snapshot()["queued_behind"] is None
    finally:
        session.stop_autodispatch(started["id"])
        session.stop_autodispatch(blocker.id)
        entry.thread.join(3)


def test_blocked_by_open_issue_without_active_work_finishes(monkeypatch):
    """An item blocked by an open issue with no active work finishes, not queues."""
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    issue = _issue_item(1)
    issue_state = _clean_issue_state(issue, blocked=True)

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: issue_state)
    session.backend.github_client.resolve_issue_scope.return_value = [issue_state]
    session.backend.github_client.open_issue_blockers.return_value = ["owner/repo#99"]
    monkeypatch.setattr(
        session,
        "dispatch_once",
        MagicMock(
            return_value={
                "status": "no_ready_task",
                "blocked_issue": ("owner/repo", 1),
            }
        ),
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(3)
        assert not entry.thread.is_alive()
        assert entry.status == "finished"
        assert entry.outcome == "blocked by owner/repo#99"
    finally:
        session.stop_autodispatch(started["id"])


@pytest.fixture
def queued_autodispatch(monkeypatch, autodispatch_state):
    from workdash.autodispatch import _AutodispatchSession

    session = autodispatch_state["session"]
    monkeypatch.setattr(session, "dispatch_once", WorkdashSession.dispatch_once.__get__(session))
    parent = _issue_item(1)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: parent_state)
    session.backend.github_client.resolve_issue_scope.return_value = [
        parent_state,
        _clean_issue_state(_issue_item(2)),
        _clean_issue_state(_issue_item(3)),
    ]
    blocker = _AutodispatchSession(session, "owner/repo#ISSUE-2", None, "pi")
    blocker.current_item = blocker.scope
    entry = _AutodispatchSession(session, "owner/repo#ISSUE-1", None, "pi")
    session._autodispatch.update({blocker.id: blocker, entry.id: entry})

    clock = SimpleNamespace(now=0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    monkeypatch.setattr("workdash.autodispatch.time", fake_time)
    monkeypatch.setattr("workdash._queue_budget.time", fake_time)

    def wait(seconds):
        clock.now += seconds
        assert clock.now <= 48 * 3600
        return False

    monkeypatch.setattr(entry.stop_event, "wait", wait)
    return session, entry, blocker, parent, clock


@pytest.mark.parametrize("final_check_seconds", [0, 73])
def test_queued_poll_cadence_and_timeout_name_last_blocker(
    monkeypatch, queued_autodispatch, final_check_seconds
):
    session, entry, blocker, _, clock = queued_autodispatch
    polls = []

    def ready(*args, **kwargs):
        polls.append(clock.now)
        if clock.now == 3600:
            blocker.current_item = "owner/repo#ISSUE-3"
        if clock.now == 23 * 3600:
            clock.now += final_check_seconds
        return ScopedReadyWork([], None)

    monkeypatch.setattr(session, "_ready", ready)
    completion = MagicMock()
    session.autodispatch_completed_callback = completion
    entry.run()

    assert polls == [
        *range(0, 3600, 300),
        *range(3600, 4 * 3600, 600),
        *range(4 * 3600, 24 * 3600, 3600),
    ]
    assert clock.now == 24 * 3600
    assert entry.status == "finished"
    assert (
        entry.outcome
        == "owner/repo#ISSUE-1 gave up waiting behind owner/repo#ISSUE-3 after 24 hours"
    )
    assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-3"
    assert completion.call_args.args[0].outcome == entry.outcome


def test_queue_clock_restarts_after_dispatching_ready_work(monkeypatch, queued_autodispatch):
    session, entry, _, parent, clock = queued_autodispatch
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 30)
    polls = []
    launched = []

    def ready(*args, **kwargs):
        polls.append(clock.now)
        items = [ReadyWork(item=parent)] if clock.now == 4 * 3600 else []
        return ScopedReadyWork(items, None)

    def code(*, before_launch, **kwargs):
        before_launch()
        launched.append(clock.now)
        return {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
        }

    def panes(_):
        assert entry.status == "running"
        assert entry.snapshot()["queued_behind"] is None
        return []

    monkeypatch.setattr(session, "_ready", ready)
    monkeypatch.setattr(session, "code", code)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.list_workdash_panes", panes)
    entry.run()

    assert launched == [4 * 3600]
    requeued_at = 4 * 3600 + 60  # Two ordinary 30-second pane polls.
    assert polls[polls.index(requeued_at) + 1] == requeued_at + 300
    assert clock.now == requeued_at + 24 * 3600
    assert entry.status == "finished"


@pytest.mark.parametrize("becomes_ready", [True, False])
def test_queued_readiness_crossing_deadline_cannot_dispatch(
    monkeypatch, queued_autodispatch, becomes_ready
):
    session, entry, _, parent, clock = queued_autodispatch
    polls = []

    def ready(*args, **kwargs):
        polls.append(clock.now)
        if len(polls) == 1:
            return ScopedReadyWork([], None)
        if len(polls) == (3 if becomes_ready else 2):
            # The readiness lookup starts on time but returns after the deadline.
            clock.now = 24 * 3600 + 1
        return ScopedReadyWork([ReadyWork(item=parent)] if becomes_ready else [], None)

    launch = MagicMock()

    def code(*, before_launch, **kwargs):
        before_launch()
        return launch(**kwargs)

    monkeypatch.setattr(session, "_ready", ready)
    monkeypatch.setattr(session, "code", code)
    entry.run()

    launch.assert_not_called()
    assert len(polls) == (3 if becomes_ready else 2)
    assert polls[:2] == [0, 300]
    assert entry.status == "finished"
    assert (
        entry.outcome
        == "owner/repo#ISSUE-1 gave up waiting behind owner/repo#ISSUE-2 after 24 hours"
    )


def _assert_expires_while_session_lock_is_held(session, entry, waiting, locked):
    entry.thread.start()
    try:
        assert waiting.wait(3)
        with session._lock:
            locked.set()
            entry.thread.join(1)
            assert not entry.thread.is_alive(), "queued session waited past its deadline"
    finally:
        locked.set()
        entry.stop()
        entry.thread.join(3)


@pytest.mark.parametrize("lock_before", ["item_lookup", "claim_filter", "code"])
def test_queued_session_expires_while_another_launch_holds_session_lock(
    monkeypatch, queued_autodispatch, lock_before
):
    session, entry, _, parent, clock = queued_autodispatch
    session.work_items = [parent]
    waiting = threading.Event()
    locked = threading.Event()

    def await_launch_lock():
        waiting.set()
        assert locked.wait(3)

    def wait(_seconds):
        clock.now = 24 * 3600 - 0.1
        if lock_before == "item_lookup":
            await_launch_lock()
        return False

    def find_ready_work(*args, **kwargs):
        if not clock.now:
            return ScopedReadyWork([])
        if lock_before == "claim_filter":
            await_launch_lock()
        return ScopedReadyWork([ReadyWork(item=parent)])

    github = session.backend.github_client
    github.find_ready_work.side_effect = find_ready_work
    if lock_before == "code":
        session.config.todo_repository = "owner/todos"
        github.work_pull_request.return_value = None
        github.merged_closing_pull_requests.return_value = ()
        github.fetch_launch_context.side_effect = lambda _: await_launch_lock()
    monkeypatch.setattr(entry.stop_event, "wait", wait)
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    monkeypatch.setattr(session, "_code_checkout_path", lambda *args: None)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", lambda *a, **kw: "/worktree")
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda *a, **kw: None)
    monkeypatch.setattr(
        "workdash.control.session.prepare_launch_agent_prompt", lambda *a, **kw: "implement"
    )
    launch = MagicMock(side_effect=AssertionError("queued work dispatched"))
    monkeypatch.setattr(session, "_launch_coding_pane", launch)
    _assert_expires_while_session_lock_is_held(session, entry, waiting, locked)

    launch.assert_not_called()
    assert entry.status == "finished", entry.error
    assert entry.outcome == (
        "owner/repo#ISSUE-1 gave up waiting behind owner/repo#ISSUE-2 after 24 hours"
    )


@pytest.mark.parametrize("held_lock", ["registry", "worker", "pane_status"])
def test_queued_blocker_checks_respect_deadline_under_contention(
    monkeypatch, queued_autodispatch, held_lock
):
    session, entry, blocker, _, clock = queued_autodispatch
    lock = {
        "registry": session._autodispatch_lock,
        "worker": blocker.lock,
        "pane_status": session._lock,
    }[held_lock]
    queued = threading.Event()
    locked = threading.Event()
    blocker.pane = ("workdash", "terminal_2")
    monkeypatch.setattr(session, "_ready", lambda *a, **kw: ScopedReadyWork([]))

    def wait(_seconds):
        if not queued.is_set():
            clock.now = 24 * 3600 - 0.1
            blocker.current_item = "owner/repo#ISSUE-3"
            queued.set()
            assert locked.wait(3)
        else:
            clock.now = 24 * 3600
        return False

    monkeypatch.setattr(entry.stop_event, "wait", wait)
    entry.thread.start()
    try:
        assert queued.wait(3)
        with lock:
            locked.set()
            entry.thread.join(1)
            assert not entry.thread.is_alive(), "queued session waited past its deadline"
    finally:
        locked.set()
        entry.stop()
        entry.thread.join(3)

    blocker_number = 3 if held_lock == "pane_status" else 2
    assert entry.status == "finished", entry.error
    assert entry.outcome == (
        f"owner/repo#ISSUE-1 gave up waiting behind owner/repo#ISSUE-{blocker_number} after 24 hours"
    )


@pytest.fixture
def queued_pr_checkout(monkeypatch, tmp_path, queued_autodispatch):
    from workdash._queue_budget import reset_queue_deadline, set_queue_deadline
    from workdash.work_state import PullRequestWorkState

    session, entry, _, _, clock = queued_autodispatch
    entry.automerge = True
    session.config.github_username = "testuser"
    session.config.workdir = str(tmp_path)
    child = _issue_item(2)
    checkout = tmp_path / "owner_repo_2"
    origin = tmp_path / "origin"
    origin.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global.gitconfig"))

    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()

    git(origin, "init", "-q", "-b", "feature")
    git(origin, "config", "user.name", "Test")
    git(origin, "config", "user.email", "test@example.com")
    git(origin, "commit", "-qm", "old head", "--allow-empty")
    old_head = git(origin, "rev-parse", "HEAD")
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    git(checkout, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    git(checkout, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    git(checkout, "config", "merge.autostash", "true")
    git(checkout, "config", "user.name", "Test")
    git(checkout, "config", "user.email", "test@example.com")

    def publish():
        (origin / "local.txt").write_text("published")
        git(origin, "add", "--force", "local.txt")
        git(origin, "commit", "-qm", "published head")
        return git(origin, "rev-parse", "HEAD")

    github = session.backend.github_client
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")
    github.fetch_launch_context.return_value = {}
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    launch = MagicMock(return_value={"status": "launched"})
    monkeypatch.setattr(session, "_launch_coding_pane", launch)

    def resume(head, *, passing=False, rebrief_with_pending_ci=False):
        pr = PullRequestWorkState(
            item=make_work_item(item_type=WorkItemType.PR, kind=WorkItemKind.AUTHORED_PR, number=9),
            state="OPEN",
            author="testuser",
            linked_issues=(child,),
            head_sha=head,
            head_writable=True,
            base_ref="main",
            base_head_sha=None,
            mergeability="mergeable",
            review_decision=None,
            ci_status="passing" if passing else "failing",
            failing_checks=() if passing else ("tests",),
            feedback=(),
        )
        github.work_pull_request.return_value = pr
        if rebrief_with_pending_ci:
            github.work_pull_request.side_effect = [
                pr,
                replace(pr, ci_status="pending", failing_checks=()),
            ]
        github.confirm_ready_ci.return_value = pr
        token = set_queue_deadline(10)
        try:
            return entry._resume_issue(
                _clean_issue_state(child), "pi", lambda _: None, pending_pr=pr.item
            )
        finally:
            reset_queue_deadline(token)

    return SimpleNamespace(
        git=git,
        origin=origin,
        checkout=checkout,
        old_head=old_head,
        publish=publish,
        resume=resume,
        launch=launch,
        clock=clock,
    )


def test_queued_resume_leaves_clean_behind_checkout_for_review(queued_pr_checkout):
    pr = queued_pr_checkout
    head = pr.publish()

    resumed = pr.resume(head, passing=True)

    assert pr.git(pr.checkout, "rev-parse", "origin/feature") == head
    assert pr.git(pr.checkout, "rev-parse", "HEAD") == pr.old_head
    assert resumed is not None
    assert resumed.pr.resume_stage == "review"
    assert resumed.result["status"] == "finished"
    assert resumed.reconciliation is None
    pr.launch.assert_not_called()


@pytest.mark.parametrize("local_work", ["dirty", "ahead", "diverged"])
def test_queued_resume_launches_repair_without_replacing_local_work(queued_pr_checkout, local_work):
    pr = queued_pr_checkout
    head = pr.publish()
    local_file = pr.checkout / "local.txt"
    if local_work == "dirty":
        local_file.write_text("unpublished")
    else:
        if local_work == "ahead":
            pr.git(pr.checkout, "pull", "--ff-only")
        pr.git(pr.checkout, "commit", "-qm", "unpublished", "--allow-empty")
    local_head = pr.git(pr.checkout, "rev-parse", "HEAD")

    resumed = pr.resume(head)

    assert pr.git(pr.checkout, "rev-parse", "origin/feature") == head
    assert pr.git(pr.checkout, "rev-parse", "HEAD") == local_head
    if local_work == "dirty":
        assert local_file.read_text() == "unpublished"
    assert resumed is not None
    assert resumed.result["status"] == "launched"
    assert resumed.reconciliation is None
    pr.launch.assert_called_once()


def test_queued_resume_advances_checkout_with_unused_lfs(queued_pr_checkout):
    pr = queued_pr_checkout
    (pr.origin / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    pr.git(pr.origin, "add", ".gitattributes")
    head = pr.publish()
    pr.git(pr.checkout, "config", "--global", "filter.lfs.process", "git-lfs filter-process")
    pr.git(pr.checkout, "config", "--global", "filter.lfs.required", "true")

    resumed = pr.resume(head)

    assert pr.git(pr.checkout, "rev-parse", "origin/feature") == head
    assert pr.git(pr.checkout, "rev-parse", "HEAD") == head
    assert (pr.checkout / "local.txt").read_text() == "published"
    assert resumed is not None
    assert resumed.result["status"] == "launched"
    assert resumed.reconciliation is None
    pr.launch.assert_called_once()


def test_queued_resume_advances_checkout_when_launch_briefing_switches_to_pending_ci(
    queued_pr_checkout,
):
    pr = queued_pr_checkout
    head = pr.publish()

    resumed = pr.resume(head, rebrief_with_pending_ci=True)

    assert resumed.result["status"] == "launched"
    assert pr.git(pr.checkout, "rev-parse", "HEAD") == head
    assert "wait for its checks to finish" in pr.launch.call_args.args[3]
    assert pr.launch.call_args.kwargs["launch_reason"] == "awaiting_ci"


@pytest.mark.parametrize("unchanged", ["smudge-filter", "submodule"])
def test_queued_resume_advances_checkout_past_unchanged_paths(queued_pr_checkout, unchanged):
    pr = queued_pr_checkout
    if unchanged == "smudge-filter":
        (pr.origin / ".gitattributes").write_text("asset.bin filter=example\n")
        (pr.origin / "asset.bin").write_bytes(b"asset")
        pr.git(pr.origin, "add", ".gitattributes", "asset.bin")
    else:
        pr.git(pr.origin, "update-index", "--add", "--cacheinfo", f"160000,{pr.old_head},module")
    pr.git(pr.origin, "commit", "-qm", "add unchanged path")
    pr.git(pr.checkout, "pull", "--ff-only")
    if unchanged == "smudge-filter":
        pr.git(pr.checkout, "config", "filter.example.smudge", "touch .git/smudge-ran; cat")
    else:
        pr.git(pr.checkout, "config", "submodule.recurse", "true")
    head = pr.publish()

    resumed = pr.resume(head)

    assert resumed.result["status"] == "launched"
    assert pr.git(pr.checkout, "rev-parse", "HEAD") == head
    assert (pr.checkout / "local.txt").read_text() == "published"
    assert not (pr.checkout / ".git/smudge-ran").exists()


def test_queued_resume_refuses_clean_filter_that_merge_can_run_on_an_unchanged_path(
    queued_pr_checkout,
):
    pr = queued_pr_checkout
    (pr.origin / ".gitattributes").write_text("asset.bin filter=example\n")
    (pr.origin / "asset.bin").write_bytes(b"asset")
    pr.git(pr.origin, "add", ".gitattributes", "asset.bin")
    pr.git(pr.origin, "commit", "-qm", "add unchanged path")
    pr.git(pr.checkout, "pull", "--ff-only")
    base = pr.git(pr.checkout, "rev-parse", "HEAD")
    pr.git(pr.checkout, "config", "filter.example.clean", "cat")
    os.utime(pr.checkout / "asset.bin", (1, 1))
    head = pr.publish()

    with pytest.raises(RuntimeError, match="Git checkout filters"):
        pr.resume(head)

    assert pr.git(pr.checkout, "rev-parse", "HEAD") == base
    assert (pr.checkout / "asset.bin").read_bytes() == b"asset"
    pr.launch.assert_not_called()


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        pytest.param(
            ("branch.feature.mergeOptions", "--no-stat"),
            "branch-specific merge options",
            id="branch-options",
        ),
        pytest.param(
            ("branch.feature.mergeOptions", '"--verify-s"'),
            "branch-specific merge options",
            id="quoted-branch-options",
        ),
        pytest.param(
            ("merge.verifySignatures", "true"),
            "Git merge signature verification",
            id="local-signature-check",
        ),
        pytest.param(
            ("--global", "merge.verifySignatures", "true"),
            "Git merge signature verification",
            id="global-signature-check",
        ),
        pytest.param(
            ("--global", "filter.workdash-test.process", "false"),
            "Git checkout filters",
            id="active-filter",
        ),
        pytest.param(
            ("submodule.recurse", "true"), "recursive submodule updates", id="recursive-submodules"
        ),
    ],
)
def test_queued_resume_requires_manual_update_and_leaves_checkout_intact(
    queued_pr_checkout, config, reason
):
    pr = queued_pr_checkout
    if "filter.workdash-test.process" in config:
        (pr.origin / ".gitattributes").write_text("local.txt filter=workdash-test\n")
        pr.git(pr.origin, "add", ".gitattributes")
    if "submodule.recurse" in config:
        pr.git(pr.origin, "update-index", "--add", "--cacheinfo", f"160000,{pr.old_head},module")
    head = pr.publish()
    if "filter.workdash-test.process" in config:
        pr.git(pr.checkout, "config", "--global", "filter.workdash-test.required", "true")
    pr.git(pr.checkout, "config", *config)

    with pytest.raises(
        RuntimeError, match=rf"{re.escape(str(pr.checkout))}.*{head}.*{reason}.*manually"
    ):
        pr.resume(head)

    assert pr.git(pr.checkout, "rev-parse", "origin/feature") == head
    assert pr.git(pr.checkout, "rev-parse", "HEAD") == pr.old_head
    assert not (pr.checkout / "local.txt").exists()
    assert pr.git(pr.checkout, "status", "--porcelain") == ""
    pr.launch.assert_not_called()


def test_queued_resume_refuses_to_overwrite_ignored_file(queued_pr_checkout):
    pr = queued_pr_checkout
    head = pr.publish()
    (pr.checkout / ".git/info/exclude").write_text("/local.txt\n")
    local_file = pr.checkout / "local.txt"
    local_file.write_text("unpublished")
    assert pr.git(pr.checkout, "status", "--porcelain") == ""

    with pytest.raises(
        RuntimeError,
        match=rf"(?s){re.escape(str(pr.checkout))}.*{head}.*would be overwritten.*local\.txt",
    ):
        pr.resume(head)

    assert pr.git(pr.checkout, "rev-parse", "origin/feature") == head
    assert pr.git(pr.checkout, "rev-parse", "HEAD") == pr.old_head
    assert local_file.read_text() == "unpublished"
    pr.launch.assert_not_called()


@pytest.mark.parametrize("conflict", [False, True], ids=["updated", "conflict"])
def test_queued_resume_does_not_launch_when_deadline_expires_during_checkout_write(
    monkeypatch, queued_pr_checkout, conflict
):
    from workdash._queue_budget import _QueueExpired

    pr = queued_pr_checkout
    head = pr.publish()
    local_file = pr.checkout / "local.txt"
    if conflict:
        (pr.checkout / ".git/info/exclude").write_text("/local.txt\n")
        local_file.write_text("unpublished")
        assert pr.git(pr.checkout, "status", "--porcelain") == ""
    hook = pr.checkout / ".git/hooks/post-merge"
    hook.write_text("#!/bin/sh\ntouch .git/post-merge-ran\n")
    hook.chmod(0o755)
    merge_timeouts = []
    real_popen = subprocess.Popen

    def popen(command, **kwargs):
        process = real_popen(command, **kwargs)
        if command[0] == "git" and "merge" in command:
            communicate = process.communicate

            def settle(*args, timeout=None, **kwargs):
                # Cross the cutoff after Git has started the real checkout update.
                pr.clock.now = 11
                merge_timeouts.append(timeout)
                return communicate(*args, timeout=timeout, **kwargs)

            process.communicate = settle
        return process

    monkeypatch.setattr(subprocess, "Popen", popen)

    with pytest.raises(_QueueExpired):
        pr.resume(head)

    assert pr.git(pr.checkout, "rev-parse", "origin/feature") == head
    assert pr.git(pr.checkout, "rev-parse", "HEAD") == (pr.old_head if conflict else head)
    assert local_file.read_text() == ("unpublished" if conflict else "published")
    assert merge_timeouts == [None], "a timeout could interrupt the checkout update"
    assert not (pr.checkout / ".git/post-merge-ran").exists()
    assert pr.git(pr.checkout, "status", "--porcelain") == ""
    pr.launch.assert_not_called()


@pytest.mark.parametrize(
    "slow_step", ["ci", "reconciliation_prompt", "resume_lock", "git_status", "git_ancestry"]
)
def test_queued_pr_cannot_resume_after_deadline(
    monkeypatch, tmp_path, queued_autodispatch, slow_step
):
    from workdash.work_state import PullRequestWorkState

    session, entry, _, _, clock = queued_autodispatch
    entry.automerge = True
    session.config.github_username = "testuser"
    child = _issue_item(2)
    pr = PullRequestWorkState(
        item=make_work_item(item_type=WorkItemType.PR, kind=WorkItemKind.AUTHORED_PR, number=9),
        state="OPEN",
        author="testuser",
        linked_issues=(child,),
        head_sha=HEAD_SHA,
        head_writable=True,
        base_ref="main",
        base_head_sha=None,
        mergeability="mergeable",
        review_decision="APPROVED" if slow_step == "git_ancestry" else None,
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    candidate = ReadyWork(item=child, pull_request=pr)
    monkeypatch.setattr(
        session, "_ready", lambda *a, **kw: ScopedReadyWork([candidate] if clock.now else [])
    )
    github = session.backend.github_client
    tree = github.resolve_issue_scope.return_value
    github.resolve_issue_scope.side_effect = lambda repo, number, **kwargs: (
        tree if number == 1 else [_clean_issue_state(child, open_pull_requests=((child.repo, 9),))]
    )
    github.work_pull_request.return_value = pr

    waiting = threading.Event()
    locked = threading.Event()

    def confirm_ci(state):
        assert clock.now == 300
        if slow_step == "ci":
            clock.now = 24 * 3600 + 1
        elif slow_step == "resume_lock":
            clock.now = 24 * 3600 - 0.1
            waiting.set()
            assert locked.wait(3)
        elif slow_step in {"git_status", "git_ancestry"}:
            clock.now = 24 * 3600 - 1
        return state

    def render(*args, **kwargs):
        clock.now = 24 * 3600 + 1
        return "reconcile"

    github.confirm_ready_ci.side_effect = confirm_ci
    render_reconciliation = MagicMock(side_effect=render)
    monkeypatch.setattr("workdash.control.session.render_prompt", render_reconciliation)
    # An unpublished checkout would launch a reconciliation pane through the real resume path.
    session.config.workdir = str(tmp_path)
    checkout = tmp_path / "owner_repo_2"
    checkout.mkdir()
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")
    monkeypatch.setattr(session.git, "branch_tracks_repository", MagicMock(return_value=True))
    pane = {"id": 7, "title": f"code_{checkout.name}", "pane_cwd": str(checkout)}

    def list_panes():
        assert clock.now < 24 * 3600, "claim settlement started after expiry"
        return [pane]

    monkeypatch.setattr(session, "_live_panes", list_panes)
    monkeypatch.setattr(session.git, "refresh_worktree", MagicMock())

    run = MagicMock(side_effect=AssertionError("unexpected untimed command"))
    launch = MagicMock()
    monkeypatch.setattr("workdash.launcher._resolve_zellij_binary", lambda: "fake-zellij")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(session, "_launch_coding_pane", launch)

    if slow_step in {"git_status", "git_ancestry"}:
        stalled_timeouts = []
        stalled = "status" if slow_step == "git_status" else "merge-base"

        def popen(command, **kwargs):
            guarded_status = command[1] == "--no-optional-locks"
            step = command[4 if guarded_status else 3]
            assert guarded_status == (step == "status")
            assert kwargs["start_new_session"]
            process = MagicMock(pid=321, returncode=0)
            process.__enter__.return_value = process

            def communicate(*, timeout):
                if step == stalled and not stalled_timeouts:
                    stalled_timeouts.append(timeout)
                    clock.now += timeout
                    raise subprocess.TimeoutExpired(command, timeout)
                return ("older-head\n" if step == "rev-parse" else ""), ""

            process.communicate.side_effect = communicate
            return process

        monkeypatch.setattr(subprocess, "Popen", popen)
        terminate = MagicMock()
        monkeypatch.setattr("os.killpg", terminate)
    else:
        monkeypatch.setattr(session.git, "has_unpublished_work", MagicMock(return_value=True))

    if slow_step == "resume_lock":
        _assert_expires_while_session_lock_is_held(session, entry, waiting, locked)
    else:
        entry.run()
    if slow_step == "reconciliation_prompt":
        render_reconciliation.assert_called_once()
    run.assert_not_called()
    launch.assert_not_called()
    assert entry.status == "finished", entry.error
    assert (
        entry.outcome
        == "owner/repo#ISSUE-1 gave up waiting behind owner/repo#ISSUE-2 after 24 hours"
    )
    if slow_step in {"git_status", "git_ancestry"}:
        assert stalled_timeouts == [1]
        assert clock.now == 24 * 3600
        terminate.assert_called_once()
        render_reconciliation.assert_not_called()

        def list_items():
            assert session._lock.acquire(timeout=1), "Git inspection left the dashboard lock held"
            try:
                return session.list_items()
            finally:
                session._lock.release()

        with ThreadPoolExecutor(max_workers=1) as clients:
            assert "items" in clients.submit(list_items).result(timeout=2)


@pytest.mark.parametrize("failure", ["stalled", "backoff", "denied"])
def test_queued_github_readiness_respects_remaining_budget(
    monkeypatch, queued_autodispatch, failure
):
    session, entry, _, parent, clock = queued_autodispatch
    fake = install_fake_github(monkeypatch)
    fake.add_issue("owner/repo#1")
    fake.add_issue("owner/repo#2", parent="owner/repo#1")
    session.backend.github_client = GitHubClient()
    session.work_items = [parent]
    session.config.todo_repository = "owner/todos"
    ready = session._ready
    monkeypatch.setattr(
        session, "_ready", lambda *a, **kw: ready(*a, **kw) if clock.now else ScopedReadyWork([])
    )
    monkeypatch.setattr(entry.stop_event, "wait", lambda _: setattr(clock, "now", 24 * 3600 - 1))
    timeouts = []

    def run(command, **kwargs):
        if command[:3] == ["gh", "api", "graphql"] and clock.now:
            timeouts.append(kwargs.get("timeout"))
            if failure == "stalled":
                clock.now += kwargs.get("timeout") or 60
                raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
            stderr = "HTTP 503" if failure == "backoff" else "GitHub denied access"
            raise subprocess.CalledProcessError(1, command, stderr=stderr)
        return fake.run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("workdash.github_client._TRANSIENT_RETRY_DELAY_SECONDS", 4)
    monkeypatch.setattr(
        "workdash.github_client.time",
        SimpleNamespace(
            monotonic=lambda: clock.now,
            sleep=lambda delay: setattr(clock, "now", clock.now + delay),
        ),
    )
    launch = MagicMock()
    monkeypatch.setattr(session, "code", launch)
    entry.run()

    assert timeouts == [1]
    launch.assert_not_called()
    if failure != "denied":
        assert clock.now == 24 * 3600
        assert entry.status == "finished", entry.error
        assert entry.outcome == (
            "owner/repo#ISSUE-1 gave up waiting behind owner/repo#ISSUE-2 after 24 hours"
        )
    else:
        assert entry.status == "failed"
        assert "GitHub denied access" in entry.error


_QUEUED_LAUNCH_DEADLINE = 24 * 3600


@pytest.fixture
def queued_issue_launch(monkeypatch, tmp_path, queued_autodispatch):
    session, entry, _, parent, clock = queued_autodispatch
    session.work_items = [parent]
    session.config.todo_repository = "owner/todos"
    session.backend.github_client.work_pull_request.return_value = None
    session.backend.github_client.merged_closing_pull_requests.return_value = ()
    monkeypatch.setattr(
        session,
        "_ready",
        lambda *a, **kw: ScopedReadyWork([ReadyWork(item=parent)] if clock.now else []),
    )
    monkeypatch.setattr(
        entry.stop_event, "wait", lambda _: setattr(clock, "now", _QUEUED_LAUNCH_DEADLINE - 1)
    )
    monkeypatch.setattr(session, "_code_checkout_path", lambda *args: None)
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    monkeypatch.setattr("workdash.control.session.ensure_worktree", lambda *a, **kw: str(tmp_path))
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda *a, **kw: None)
    prompt = MagicMock(return_value="implement")
    monkeypatch.setattr("workdash.control.session.prepare_launch_agent_prompt", prompt)
    monkeypatch.setattr("workdash.launcher._resolve_zellij_binary", lambda: "fake-zellij")
    run = MagicMock(side_effect=AssertionError("unexpected Zellij command"))
    monkeypatch.setattr(subprocess, "run", run)
    return session, entry, clock, prompt, run


@pytest.fixture
def orphaned_coding_panes(monkeypatch, tmp_path, queued_issue_launch):
    session, *_ = queued_issue_launch
    panes = [{"id": 7, "title": f"code_{tmp_path.name}", "pane_cwd": str(tmp_path)}]
    monkeypatch.setattr(session, "_live_panes", lambda: panes)
    return panes


def _assert_queued_launch_expired(session, entry):
    assert not session._unconfirmed_launches
    assert entry.status == "finished", entry.error
    assert entry.outcome == (
        "owner/repo#ISSUE-1 gave up waiting behind owner/repo#ISSUE-2 after 24 hours"
    )


def test_queued_prompt_github_lookup_respects_remaining_budget(
    monkeypatch, queued_issue_launch, orphaned_coding_panes
):
    from workdash.launcher import prepare_launch_agent_prompt

    session, entry, clock, prompt, zellij_run = queued_issue_launch
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1")
    session.backend.github_client = GitHubClient()
    session.config.github_username = "testuser"
    prompt.side_effect = prepare_launch_agent_prompt
    timeouts = []

    def run(command, **kwargs):
        if command[0] == "fake-zellij":
            return zellij_run(command, **kwargs)
        if command == ["gh", "api", "repos/owner/repo"]:
            timeout = kwargs.get("timeout")
            timeouts.append(timeout)
            delay = 2
            if timeout is not None and timeout < delay:
                clock.now += timeout
                raise subprocess.TimeoutExpired(command, timeout)
            clock.now += delay
        return github.run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    entry.run()

    prompt.assert_called_once()
    assert timeouts == [1]
    assert clock.now == _QUEUED_LAUNCH_DEADLINE
    zellij_run.assert_not_called()
    _assert_queued_launch_expired(session, entry)


def test_queued_prompt_crossing_deadline_leaves_orphaned_pane(
    monkeypatch, queued_autodispatch, queued_issue_launch, orphaned_coding_panes
):
    session, entry, clock, prompt, run = queued_issue_launch
    _, _, blocker, _, _ = queued_autodispatch
    pane_scans = []

    def clear_blocker(_seconds):
        clock.now = _QUEUED_LAUNCH_DEADLINE - 1
        blocker.stop()
        return False

    def prepare(*args, **kwargs):
        assert clock.now == _QUEUED_LAUNCH_DEADLINE - 1
        clock.now += 2
        return "implement"

    def list_panes():
        pane_scans.append(clock.now)
        return orphaned_coding_panes

    monkeypatch.setattr(entry.stop_event, "wait", clear_blocker)
    monkeypatch.setattr(session, "_live_panes", list_panes)
    prompt.side_effect = prepare
    entry.run()

    prompt.assert_called_once()
    run.assert_not_called()
    assert pane_scans and max(pane_scans) < _QUEUED_LAUNCH_DEADLINE
    _assert_queued_launch_expired(session, entry)


def test_queued_checkout_respects_remaining_budget(monkeypatch, tmp_path, queued_issue_launch):
    from workdash.repo_worktree import ensure_worktree

    session, entry, clock, prompt, run = queued_issue_launch
    checkout = tmp_path / "owner_repo_1"
    checkout.mkdir()
    session.config.workdir = str(tmp_path)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", ensure_worktree)
    pane = {"id": 7, "title": f"code_{checkout.name}", "pane_cwd": str(checkout)}
    monkeypatch.setattr(session, "_live_panes", lambda: [pane])
    monkeypatch.setattr(session, "_code_checkout_path", lambda *args: checkout)
    fetch = ["git", "fetch"]
    timeouts = []

    def wait_for_fetch(*, timeout):
        if not timeouts:
            timeouts.append(timeout)
            clock.now += timeout
            raise subprocess.TimeoutExpired(fetch, timeout)
        return "", ""

    def popen(command, **kwargs):
        assert command[0] == "git" and kwargs["cwd"] == checkout
        child = MagicMock(pid=321, returncode=0)
        child.__enter__.return_value = child
        if command == fetch:
            child.communicate.side_effect = wait_for_fetch
        else:
            stdout = {
                ("rev-parse", "--show-toplevel"): str(checkout),
                (
                    "config",
                    "--local",
                    "--get",
                    "remote.origin.url",
                ): "https://github.com/owner/repo.git",
            }[tuple(command[1:])]
            child.communicate.return_value = (stdout, "")
        return child

    monkeypatch.setattr(subprocess, "Popen", popen)
    signal_git = MagicMock()
    monkeypatch.setattr("os.killpg", signal_git)
    entry.run()

    assert timeouts == [1]
    assert clock.now == _QUEUED_LAUNCH_DEADLINE
    signal_git.assert_called_once()
    run.assert_not_called()
    prompt.assert_not_called()
    _assert_queued_launch_expired(session, entry)

    def list_items():
        assert session._lock.acquire(timeout=1), "checkout left the dashboard lock held"
        try:
            return session.list_items()
        finally:
            session._lock.release()

    with ThreadPoolExecutor(max_workers=1) as clients:
        assert clients.submit(list_items).result(timeout=2)["items"]


@pytest.mark.parametrize(
    "outcome",
    [
        "started",
        "close-failed",
        "late-ack",
        "expired",
        "new-claim",
        "startup-failed",
        "orphan-exited",
    ],
)
def test_queued_takeover_closes_only_the_selected_orphan_before_starting_agent(
    monkeypatch,
    tmp_path,
    queued_autodispatch,
    queued_issue_launch,
    orphaned_coding_panes,
    outcome,
):
    from workdash import launcher

    session, entry, clock, _, run = queued_issue_launch
    _, _, blocker, _, _ = queued_autodispatch
    panes = orphaned_coding_panes
    panes[0].update(tab_name="old", tab_id=2)
    entry.group = "replacement"
    panes.append(
        {
            **panes[0],
            "id": 10,
            "title": "code_other_checkout",
            "pane_cwd": str(tmp_path / "other_checkout"),
        }
    )
    if outcome in {"close-failed", "late-ack"}:
        panes.append({**panes[0], "id": 8})
    events = tmp_path / "pane-events"
    events.touch()
    binary = tmp_path / "fake-zellij"
    binary.write_text(
        '#!/bin/sh\n[ "$4" = close-pane ] || exit 1\n'
        '[ "$PANE_OUTCOME" != close-failed ] || [ "$6" != terminal_8 ] || exit 1\n'
        'printf "%s\\n" "$6" >> "$PANE_EVENTS"\n'
        'if [ "$PANE_OUTCOME" = late-ack ] && [ "$6" = terminal_7 ]; then read -r acknowledged; fi\n'
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PANE_EVENTS", str(events))
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("PANE_OUTCOME", outcome)
    if outcome == "late-ack":
        monkeypatch.setattr(launcher, "_ZELLIJ_COMMAND_TIMEOUT_SECONDS", 1)
    session.config.code_agent_launch_command_tokens.return_value = [
        "/bin/sh",
        "-c",
        'printf "agent %s\\n" "$1" >> "$PANE_EVENTS"',
        "fake-agent",
    ]
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: str(binary))
    monkeypatch.setattr(launcher, "zellij", Zellij())
    monkeypatch.setattr(session, "_live_panes", WorkdashSession._live_panes.__get__(session))
    worker = None
    staged_panes = None

    def live_panes():
        closed = events.read_text().splitlines()
        return [pane for pane in panes if f"terminal_{pane['id']}" not in closed]

    real_run = subprocess.run

    def zellij_io(argv, **kwargs):
        nonlocal worker, staged_panes
        assert argv[:4] == [str(binary), "--session", "workdash", "action"]
        if argv[4] == "list-panes":
            if worker is None:
                snapshot = [*live_panes(), {"tab_name": "replacement", "tab_id": 3}]
            else:
                if staged_panes is None:
                    assert events.read_text() == "", (
                        "a pane closed or the agent started before commit"
                    )
                    if outcome == "expired":
                        clock.now = _QUEUED_LAUNCH_DEADLINE
                    elif outcome == "new-claim":
                        panes.append({**panes[0], "id": 6})
                        session._manual_panes.add("terminal_6")
                    elif outcome == "orphan-exited":
                        panes[:] = [pane for pane in panes if pane["id"] != 7]
                    staged_panes = [pane["id"] for pane in live_panes()]
                snapshot = live_panes()
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(snapshot), stderr="")
        if argv[4] == "close-pane":
            return real_run(argv, **kwargs)
        assert argv[4] == "new-pane" and worker is None
        assert entry.status == "queued"
        if outcome == "startup-failed":
            raise subprocess.CalledProcessError(1, argv, stderr="could not start replacement pane")
        assert argv[argv.index("--tab-id") + 1] == "3"
        panes.append(
            {
                **panes[0],
                "id": 9,
                "tab_name": "replacement",
                "tab_id": 3,
                "title": argv[argv.index("--name") + 1],
            }
        )
        worker = subprocess.Popen(
            argv[argv.index("--") + 1 :],
            cwd=tmp_path,
            env={**os.environ, "ZELLIJ_PANE_ID": "9"},
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def wait(_):
        if not clock.now:
            assert entry.status == "queued"
            clock.now = _QUEUED_LAUNCH_DEADLINE - 1
            blocker.stop()
            return False
        entry.stop()
        return True

    # Closing is allowed to outlive the queue budget once the handoff is committed.
    def monotonic():
        if "terminal_7" in events.read_text().splitlines():
            return _QUEUED_LAUNCH_DEADLINE + 1
        return clock.now

    monkeypatch.setattr("workdash._queue_budget.time", SimpleNamespace(monotonic=monotonic))
    run.side_effect = zellij_io
    monkeypatch.setattr(entry.stop_event, "wait", wait)
    try:
        entry.run()
        stderr = ""
        if outcome == "late-ack":
            assert entry.status == "failed"
            assert "timed out during the committed handoff" in entry.error
            assert events.read_text().splitlines() == ["terminal_7"]
        if worker is not None:
            _, stderr = worker.communicate(
                input="closed\n" if outcome == "late-ack" else None, timeout=3
            )
        started = outcome in {"started", "orphan-exited", "late-ack"}
        if outcome == "startup-failed":
            assert worker is None
            assert entry.status == "failed"
            assert "could not start replacement pane" in entry.error
        else:
            assert worker is not None
            assert worker.returncode == (0 if started else 1), stderr
        if outcome == "late-ack":
            assert events.read_text().splitlines() == [
                "terminal_7",
                "terminal_8",
                "agent implement",
            ]
            assert [pane["id"] for pane in live_panes()] == [10, 9]
            assert entry.pane is None
            assert not session.autoclose.is_active("workdash", "terminal_9")
            with session._lock:
                claim = session._find_resumed_work_claim(
                    "owner/repo#ISSUE-1", (tmp_path,), take_over=True
                )
            assert claim is not None
            assert claim["status"] == "already_running"
            assert claim["pane_id"] == "terminal_9"
        elif started:
            expected = ["terminal_7"] if outcome == "started" else []
            assert events.read_text().splitlines() == [*expected, "agent implement"]
            assert [pane["id"] for pane in live_panes()] == [10, 9]
            assert entry.pane == ("workdash", "terminal_9"), entry.error
            assert session.autoclose.is_active(*entry.pane)
        else:
            assert entry.pane is None
            assert not session.autoclose.is_active("workdash", "terminal_9")
            assert not session._unconfirmed_launches
            if outcome == "close-failed":
                assert events.read_text().splitlines() == ["terminal_7"]
                assert [pane["id"] for pane in live_panes() if pane["id"] != 9] == [10, 8]
                assert entry.status == "failed"
                assert "did not complete the handoff" in entry.error
                with session._lock:
                    assert (
                        session._find_resumed_work_claim(
                            "owner/repo#ISSUE-1", (tmp_path,), take_over=True
                        )
                        is None
                    )
            else:
                assert not events.read_text()
                assert [pane["id"] for pane in live_panes() if pane["id"] != 9] == (
                    [7, 10, 6] if outcome == "new-claim" else [7, 10]
                )
                if outcome == "expired":
                    _assert_queued_launch_expired(session, entry)
                elif outcome == "new-claim":
                    assert entry.error is None
    finally:
        if worker is not None:
            with worker:
                worker.stdin.close()
                try:
                    worker.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    worker.kill()


@pytest.mark.parametrize("group_exists", [False, True], ids=["missing-group", "existing-group"])
def test_queued_group_lookup_crossing_deadline_cannot_open_pane(
    monkeypatch, queued_issue_launch, group_exists
):
    session, entry, clock, _, run = queued_issue_launch

    def list_panes(_session):
        clock.now = _QUEUED_LAUNCH_DEADLINE + 1
        return [{"tab_name": "repo", "tab_id": 0}] if group_exists else []

    load_panes = MagicMock(side_effect=list_panes)
    monkeypatch.setattr("workdash.launcher.zellij.load_zellij_panes", load_panes)
    entry.run()

    load_panes.assert_called_once()
    run.assert_not_called()
    _assert_queued_launch_expired(session, entry)


@pytest.mark.parametrize("stalls", [False, True], ids=["timely-failure", "stall"])
def test_queued_tab_creation_finishes_without_launching(monkeypatch, queued_issue_launch, stalls):
    session, entry, clock, _, run = queued_issue_launch
    monkeypatch.setattr("workdash.launcher.zellij.load_zellij_panes", lambda _: [])

    def create_tab(command, **kwargs):
        assert command[0] == "fake-zellij" and command[4] == "new-tab"
        assert clock.now == _QUEUED_LAUNCH_DEADLINE - 1
        if stalls:
            assert kwargs["timeout"] == 1
            clock.now += kwargs["timeout"]
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        raise subprocess.CalledProcessError(1, command, stderr="tab creation failed")

    run.side_effect = create_tab
    entry.run()

    run.assert_called_once()
    if stalls:
        assert clock.now == _QUEUED_LAUNCH_DEADLINE
        _assert_queued_launch_expired(session, entry)
    else:
        assert entry.status == "failed"
        assert entry.error.endswith("tab creation failed")


def test_queued_launch_expires_while_group_tab_lock_is_held(monkeypatch, queued_issue_launch):
    from workdash.launcher import _GROUP_TAB_LOCK

    session, entry, clock, prompt, run = queued_issue_launch
    monkeypatch.setattr(
        entry.stop_event, "wait", lambda _: setattr(clock, "now", _QUEUED_LAUNCH_DEADLINE - 0.1)
    )
    load_panes = MagicMock()
    monkeypatch.setattr("workdash.launcher.zellij.load_zellij_panes", load_panes)
    try:
        with _GROUP_TAB_LOCK:
            entry.thread.start()
            entry.thread.join(1)
            assert not entry.thread.is_alive(), "queued session waited on the group tab lock"
    finally:
        entry.stop()
        entry.thread.join(3)

    prompt.assert_called_once()
    load_panes.assert_not_called()
    run.assert_not_called()
    _assert_queued_launch_expired(session, entry)


def test_queued_pane_launch_is_not_retried_after_deadline(monkeypatch, queued_issue_launch):
    session, entry, clock, _, run = queued_issue_launch
    monkeypatch.setattr(
        "workdash.launcher.zellij.load_zellij_panes", lambda _: [{"tab_name": "repo", "tab_id": 0}]
    )

    def launch(command, *, timeout, **kwargs):
        assert command[0] == "fake-zellij" and command[4] == "new-pane"
        clock.now = _QUEUED_LAUNCH_DEADLINE
        raise subprocess.TimeoutExpired(command, timeout)

    run.side_effect = launch
    entry.run()

    run.assert_called_once()
    _assert_queued_launch_expired(session, entry)


def test_queued_launch_is_claimed_when_its_pane_appears_after_deadline(
    monkeypatch, tmp_path, queued_autodispatch
):
    session, entry, blocker, parent, clock = queued_autodispatch
    session.work_items = [parent]
    session.config.todo_repository = "owner/todos"
    session.config.code_agent_launch_command_tokens.return_value = ["pi"]
    session.backend.github_client.work_pull_request.return_value = None
    session.backend.github_client.merged_closing_pull_requests.return_value = ()
    monkeypatch.setattr(
        session,
        "_ready",
        lambda *a, **kw: ScopedReadyWork([ReadyWork(item=parent)] if clock.now else []),
    )
    monkeypatch.setattr(session, "_code_checkout_path", lambda *args: None)
    monkeypatch.setattr("workdash.control.session.ensure_worktree", lambda *a, **kw: str(tmp_path))
    monkeypatch.setattr("workdash.control.session.get_merge_base", lambda *a, **kw: None)
    monkeypatch.setattr(
        "workdash.control.session.prepare_launch_agent_prompt", lambda *a, **kw: "implement"
    )
    monkeypatch.setattr("workdash.launcher.zellij", Zellij())
    monkeypatch.setattr("workdash.launcher._resolve_zellij_binary", lambda: "fake-zellij")
    deadline = 24 * 3600
    submissions = []
    panes = [{"id": 1, "tab_name": "repo", "tab_id": 0}]

    def wait(_):
        if not clock.now:
            clock.now = deadline - 0.1
            blocker.stop()
            return False
        entry.stop()
        return True

    def start_pane(delay):
        clock.now += delay
        marker.symlink_to("7")
        panes.append({"id": 7, "title": f"code_{tmp_path.name}", "pane_cwd": str(tmp_path)})

    marker = None

    def run(command, *, timeout=None, **kwargs):
        nonlocal marker
        assert command[0] == "fake-zellij"
        if command[4] == "list-panes":
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(panes), stderr="")
        assert command[4] == "new-pane"
        submissions.append(clock.now)
        delay = 0.2
        if timeout is not None and timeout < delay:
            clock.now += timeout
            raise subprocess.TimeoutExpired(command, timeout)
        clock.now += delay
        marker = Path(command[command.index("workdash-pane") + 1])
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(entry.stop_event, "wait", wait)
    monkeypatch.setattr(
        "workdash.launcher.time", SimpleNamespace(monotonic=lambda: clock.now, sleep=start_pane)
    )
    monkeypatch.setattr(subprocess, "run", run)
    entry.run()

    assert submissions == [deadline - 0.1]
    assert clock.now > deadline
    assert entry.pane == ("workdash", "terminal_7")
    assert session.autoclose.is_active(*entry.pane)
    assert not session._unconfirmed_launches


@pytest.mark.parametrize("answer", ["timeout", "invalid"])
def test_queued_pane_listing_and_retry_stop_at_deadline(monkeypatch, queued_autodispatch, answer):
    session, entry, _, parent, clock = queued_autodispatch
    session.work_items = [parent]
    session.backend.github_client.work_pull_request.return_value = None
    session.backend.github_client.merged_closing_pull_requests.return_value = ()
    monkeypatch.setattr(
        session,
        "_ready",
        lambda *a, **kw: ScopedReadyWork([ReadyWork(item=parent)] if clock.now else []),
    )
    monkeypatch.setattr(entry.stop_event, "wait", lambda _: setattr(clock, "now", 24 * 3600 - 1))
    monkeypatch.setattr("workdash.launcher.zellij", Zellij())
    monkeypatch.setattr("workdash.launcher._resolve_zellij_binary", lambda: "fake-zellij")
    sleep = MagicMock(side_effect=lambda delay: setattr(clock, "now", clock.now + delay))
    monkeypatch.setattr("workdash.launcher.time", SimpleNamespace(sleep=sleep))

    def run(command, *, timeout, **kwargs):
        assert command[4] == "list-panes"
        if answer == "timeout":
            clock.now += timeout
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0, stdout="session unavailable")

    command = MagicMock(side_effect=run)
    monkeypatch.setattr(subprocess, "run", command)
    entry.run()

    assert [call.kwargs["timeout"] for call in command.call_args_list] == [1]
    assert sleep.call_args_list == ([call(1)] if answer == "invalid" else [])
    assert clock.now == 24 * 3600
    assert entry.status == "finished", entry.error
    assert entry.outcome == (
        "owner/repo#ISSUE-1 gave up waiting behind owner/repo#ISSUE-2 after 24 hours"
    )


def test_stopping_a_queued_session(monkeypatch):
    """A queued session stopped by the user ends like any other stopped session."""
    from workdash.autodispatch import _AutodispatchSession

    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    child = _issue_item(2)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    child_state = _clean_issue_state(child)

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: parent_state)
    session.backend.github_client.resolve_issue_scope.return_value = [parent_state, child_state]
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)

    blocker = _AutodispatchSession(session, "owner/repo#ISSUE-2", None, "pi")
    blocker.status = blocker.Status.RUNNING
    blocker.current_item = "owner/repo#ISSUE-2"
    session._autodispatch[blocker.id] = blocker

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        wait_for(lambda: entry.status == "queued")
        session.stop_autodispatch(started["id"])
        entry.thread.join(3)
        assert not entry.thread.is_alive()
        assert entry.status == "stopped"
    finally:
        session.stop_autodispatch(blocker.id)


def test_queued_session_stays_queued_while_blocker_awaits_ci(monkeypatch):
    """A blocker running its real run loop keeps the queue held while awaiting CI.

    Its awaited item must stay visible continuously across iterations, and the
    queued session must never finish while the blocker waits.
    """
    from workdash.work_state import PullRequestWorkState

    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    child = _issue_item(2)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    now = datetime.now(UTC)
    pr_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=9,
        title="Child work",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/9",
    )
    pr_state = PullRequestWorkState(
        item=pr_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="pending",
        failing_checks=(),
        feedback=(),
        observed_ci_status="pending",
    )
    child_state = _clean_issue_state(child, open_pull_requests=(("owner/repo", 9),))

    states = {"owner/repo#ISSUE-1": parent_state, "owner/repo#ISSUE-2": child_state}
    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: states[scope])
    github = session.backend.github_client

    def resolve_scope(repo, number, **kwargs):
        return [parent_state, child_state] if number == 1 else [child_state]

    github.resolve_issue_scope.side_effect = resolve_scope

    def evaluate_pull_requests(*args, **kwargs):
        # Widen the check phase so a cross-thread reader would observe any gap
        # in the blocker's in-flight visibility between iterations.
        time.sleep(0.05)
        return [pr_state]

    github.evaluate_pull_requests.side_effect = evaluate_pull_requests
    github.confirm_ready_ci.side_effect = lambda state: state
    monkeypatch.setattr(
        session,
        "_launch_resumed_work",
        MagicMock(return_value=({"status": "no_ready_task"}, None)),
    )
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr("workdash.autodispatch._QUEUED_POLL_SCHEDULE", ((24 * 3600, 0.01),))

    # The blocker runs its real run loop and waits on its own PR's pending CI.
    blocker_started = session.start_autodispatch(
        scope="owner/repo#ISSUE-2", agent="pi", automerge=True
    )
    blocker = session._autodispatch[blocker_started["id"]]
    entry = None
    try:
        wait_for(lambda: blocker.snapshot()["awaiting_item"] == "owner/repo#ISSUE-2")
        assert blocker.snapshot()["current_item"] is None

        started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
        entry = session._autodispatch[started["id"]]
        wait_for(lambda: entry.status == "queued")
        assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-2"

        # Across several blocker iterations the awaited item must never flicker
        # to None and the queued session must never finish.
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            assert blocker.snapshot()["awaiting_item"] == "owner/repo#ISSUE-2"
            assert entry.status == "queued"
            time.sleep(0.002)
        assert blocker.iteration >= 3
        wait_for(lambda: entry.iteration >= 3)
        assert entry.status == "queued"
        assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-2"
    finally:
        session.stop_autodispatch_sessions()
        if entry is not None:
            entry.thread.join(3)
        blocker.thread.join(3)


def test_queued_session_resuming_pending_ci_pr_still_times_out(monkeypatch):
    """Pending CI does not displace a queued wait or advertise in-flight work."""
    from workdash.autodispatch import _AutodispatchSession
    from workdash.work_state import PullRequestWorkState

    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    child = _issue_item(2)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    now = datetime.now(UTC)
    pr_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=9,
        title="Child work",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/9",
    )
    pr_state = PullRequestWorkState(
        item=pr_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="pending",
        failing_checks=(),
        feedback=(),
        observed_ci_status="pending",
    )
    child_state = _clean_issue_state(child, open_pull_requests=(("owner/repo", 9),))

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: parent_state)
    github = session.backend.github_client
    github.resolve_issue_scope.side_effect = lambda repo, number, **kwargs: (
        [parent_state, child_state] if number == 1 else [child_state]
    )
    github.work_pull_request.return_value = pr_state
    github.confirm_ready_ci.side_effect = lambda state: state
    monkeypatch.setattr(
        session,
        "_launch_resumed_work",
        MagicMock(return_value=({"status": "no_ready_task"}, None)),
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    now = 0
    fake_time = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr("workdash.autodispatch.time", fake_time)
    monkeypatch.setattr("workdash._queue_budget.time", fake_time)
    monkeypatch.setattr("workdash.autodispatch._QUEUED_POLL_SCHEDULE", ((24 * 3600, 0.01),))

    # Another session is actively working on the child.
    worker = _AutodispatchSession(session, "owner/repo#ISSUE-2", None, "pi")
    worker.status = worker.Status.RUNNING
    worker.current_item = "owner/repo#ISSUE-2"
    session._autodispatch[worker.id] = worker

    # The child's pull request appears after the first pass, so every later poll
    # reaches the real resume path through the dispatch's resume callback.
    armed = threading.Event()
    resume_observations = []
    dispatches = 0

    def dispatch(**kwargs):
        nonlocal dispatches
        dispatches += 1
        if dispatches > 1:
            armed.wait(3)
            kwargs["resume_pull_request"](ReadyWork(item=child, pull_request=pr_state))
            resume_observations.append(
                (entry.status, entry._awaiting_observed_ci, entry.awaiting_item)
            )
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "_dispatch_once", dispatch)

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi", automerge=True)
    entry = session._autodispatch[started["id"]]
    armed.set()
    try:
        wait_for(lambda: entry.status == "queued")
        assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-2"
        wait_for(lambda: len(resume_observations) >= 2)
        now += 24 * 3600
        wait_for(lambda: entry.status == "finished")
        assert "gave up waiting behind owner/repo#ISSUE-2" in entry.outcome
        # Pending CI never displaces the queue or advertises in-flight work.
        for status, awaiting_ci, awaiting_item in resume_observations:
            assert status == "queued"
            assert awaiting_ci is True
            assert awaiting_item is None
    finally:
        session.stop_autodispatch_sessions()
        entry.thread.join(3)


def test_queued_session_takes_ordinary_ci_wait_when_blocker_clears(monkeypatch):
    """A queued session whose blocker clears while a PR awaits CI shepherds it.

    Regression: the poll skipped the CI-wait branch while still QUEUED and, with
    the blocker gone, fell through to the finish block with no outcome, dropping
    the standing request silently instead of waiting on CI like a fresh start.
    """
    from workdash.autodispatch import _AutodispatchSession
    from workdash.work_state import PullRequestWorkState

    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    child = _issue_item(2)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    now = datetime.now(UTC)
    pr_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=9,
        title="Child work",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/9",
    )
    pr_state = PullRequestWorkState(
        item=pr_item,
        state="OPEN",
        author="testuser",
        linked_issues=(child,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="pending",
        failing_checks=(),
        feedback=(),
        observed_ci_status="pending",
    )
    child_state = _clean_issue_state(child, open_pull_requests=(("owner/repo", 9),))

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: parent_state)
    github = session.backend.github_client
    github.resolve_issue_scope.side_effect = lambda repo, number, **kwargs: (
        [parent_state, child_state] if number == 1 else [child_state]
    )
    github.work_pull_request.return_value = pr_state
    github.confirm_ready_ci.side_effect = lambda state: state
    monkeypatch.setattr(
        session,
        "_launch_resumed_work",
        MagicMock(return_value=({"status": "no_ready_task"}, None)),
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr("workdash.autodispatch._QUEUED_POLL_SCHEDULE", ((24 * 3600, 0.01),))

    # Another session is actively working on the child.
    worker = _AutodispatchSession(session, "owner/repo#ISSUE-2", None, "pi")
    worker.status = worker.Status.RUNNING
    worker.current_item = "owner/repo#ISSUE-2"
    session._autodispatch[worker.id] = worker

    # The child's pull request appears after the first pass, so later polls
    # reach the real resume path through the dispatch's resume callback.
    armed = threading.Event()
    dispatches = 0

    def dispatch(**kwargs):
        nonlocal dispatches
        dispatches += 1
        if dispatches > 1:
            armed.wait(3)
            kwargs["resume_pull_request"](ReadyWork(item=child, pull_request=pr_state))
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "_dispatch_once", dispatch)

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi", automerge=True)
    entry = session._autodispatch[started["id"]]
    try:
        wait_for(lambda: entry.status == "queued")
        assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-2"
        # Polls that reach the pending-CI resume path stay queued while the
        # worker is still active.
        armed.set()
        wait_for(lambda: entry.iteration >= 2)
        assert entry.status == "queued"

        # The worker stops while the child's pull request still awaits CI.
        worker.status = worker.Status.FINISHED
        worker.current_item = None

        # The session leaves the queue and takes the ordinary CI wait instead
        # of finishing silently: it advertises the awaited item and keeps
        # polling like a fresh session in the same state.
        wait_for(lambda: entry.status == "running")
        snap = entry.snapshot()
        assert snap["queued_behind"] is None
        wait_for(lambda: entry.snapshot()["awaiting_item"] == "owner/repo#ISSUE-2")
        iteration = entry.iteration
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            assert entry.status == "running"
            assert entry.outcome is None
            time.sleep(0.01)
        assert entry.iteration > iteration
    finally:
        session.stop_autodispatch_sessions()
        entry.thread.join(3)


def test_finished_session_clears_queued_behind(monkeypatch):
    """Finishing after the queue names no blocker whose work already ended."""
    from workdash.autodispatch import _AutodispatchSession

    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    child = _issue_item(2)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    child_state = _clean_issue_state(child)

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: parent_state)
    session.backend.github_client.resolve_issue_scope.return_value = [parent_state, child_state]
    session.backend.github_client.open_issue_blockers.return_value = ["owner/repo#99"]
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr("workdash.autodispatch._QUEUED_POLL_SCHEDULE", ((24 * 3600, 0.01),))

    blocker = _AutodispatchSession(session, "owner/repo#ISSUE-2", None, "pi")
    blocker.status = blocker.Status.RUNNING
    blocker.current_item = "owner/repo#ISSUE-2"
    session._autodispatch[blocker.id] = blocker

    release = threading.Event()
    polls = 0

    def dispatch(**kwargs):
        nonlocal polls
        polls += 1
        if polls == 2:
            # The in-flight work finishes while the item stays blocked by an
            # open issue with no active work of its own.
            release.wait(3)
            blocker.status = blocker.Status.FINISHED
        return {
            "status": "no_ready_task",
            "blocked_issue": ("owner/repo", 1),
        }

    monkeypatch.setattr(session, "dispatch_once", dispatch)

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        wait_for(lambda: entry.status == "queued")
        assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-2"
        release.set()
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "finished"
        assert entry.outcome == "blocked by owner/repo#99"
        assert entry.snapshot()["queued_behind"] is None
    finally:
        release.set()
        session.stop_autodispatch(started["id"])
        session.stop_autodispatch(blocker.id)


def test_queued_session_fails_when_blocker_check_errors(monkeypatch):
    """A GitHub failure during the in-flight check fails the session, not a silent finish."""
    from workdash.autodispatch import _AutodispatchSession

    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: parent_state)
    session.backend.github_client.resolve_issue_scope.side_effect = RuntimeError(
        "GitHub unavailable"
    )
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)

    blocker = _AutodispatchSession(session, "owner/repo#ISSUE-2", None, "pi")
    blocker.status = blocker.Status.RUNNING
    blocker.current_item = "owner/repo#ISSUE-2"
    session._autodispatch[blocker.id] = blocker

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        entry.thread.join(5)
        assert not entry.thread.is_alive()
        assert entry.status == "failed"
        assert "GitHub unavailable" in entry.snapshot()["error"]
    finally:
        session.stop_autodispatch(started["id"])
        session.stop_autodispatch(blocker.id)


def test_queued_session_clears_stale_in_flight_items(monkeypatch):
    """A session queuing after a CI wait advertises no phantom in-flight work.

    Regression: the queue transition kept the stale awaiting_item, so other
    sessions read it as in-flight work and queued behind an item nobody was
    working on instead of finishing with "blocked by X".
    """
    from workdash.autodispatch import _AutodispatchSession
    from workdash.work_state import PullRequestWorkState

    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    scope_item = _issue_item(1)
    now = datetime.now(UTC)
    pr_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=9,
        title="Scope work",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/9",
    )
    pr_state = PullRequestWorkState(
        item=pr_item,
        state="OPEN",
        author="testuser",
        linked_issues=(scope_item,),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="pending",
        failing_checks=(),
        feedback=(),
        observed_ci_status="pending",
    )
    open_state = _clean_issue_state(scope_item, open_pull_requests=(("owner/repo", 9),))
    blocked_state = _clean_issue_state(scope_item, blocked=True)

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: open_state)
    github = session.backend.github_client
    github.resolve_issue_scope.side_effect = lambda repo, number, **kwargs: [blocked_state]
    github.evaluate_pull_requests.side_effect = lambda *args, **kwargs: [pr_state]
    github.confirm_ready_ci.side_effect = lambda state: state
    github.open_issue_blockers.return_value = ["owner/repo#77"]
    monkeypatch.setattr(
        session,
        "_launch_resumed_work",
        MagicMock(return_value=({"status": "no_ready_task"}, None)),
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)

    # Another session is genuinely working on the scope's blocker.
    worker = _AutodispatchSession(session, "owner/repo#ISSUE-77", None, "pi")
    worker.status = worker.Status.RUNNING
    worker.current_item = "owner/repo#ISSUE-77"
    session._autodispatch[worker.id] = worker

    release = threading.Event()
    dispatches = 0

    def dispatch(**kwargs):
        nonlocal dispatches
        dispatches += 1
        if dispatches >= 2:
            # Hold the second pass so the test can observe the CI-wait state.
            release.wait(3)
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi", automerge=True)
    entry = session._autodispatch[started["id"]]
    try:
        # The first pass waits on the scope PR's pending CI, advertising it.
        wait_for(lambda: entry.snapshot()["awaiting_item"] == "owner/repo#ISSUE-1")
        assert entry.snapshot()["status"] == "running"
        # The PR is closed externally and the scope is now blocked by the item the
        # other session works on: the session queues, holding no work of its own.
        release.set()
        wait_for(lambda: entry.status == "queued")
        snap = entry.snapshot()
        assert snap["queued_behind"] == "owner/repo#ISSUE-77"
        assert snap["awaiting_item"] is None
        assert snap["current_item"] is None
        advertised = {
            str(item)
            for other in session.autodispatch_sessions()
            if other["status"] in {"running", "blocked", "queued"}
            for item in (other["current_item"], other["awaiting_item"])
            if item
        }
        assert advertised == {"owner/repo#ISSUE-77"}
    finally:
        release.set()
        session.stop_autodispatch_sessions()
        entry.thread.join(3)


def test_queued_session_survives_blocker_checking_window(monkeypatch):
    """A queued session must not finish while the blocker re-checks between dispatches.

    Regression: the run loop cleared current_item at the top of every iteration,
    so a poll landing in the blocker's checking phase saw no in-flight work and
    the queued session finished while the blocker was still working.
    """
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    child = _issue_item(2)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    child_state = _clean_issue_state(child)
    states = {"owner/repo#ISSUE-1": parent_state, "owner/repo#ISSUE-2": child_state}

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: states[scope])
    session.backend.github_client.resolve_issue_scope.side_effect = lambda repo, number, **kwargs: (
        [parent_state, child_state] if number == 1 else [child_state]
    )
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr("workdash.autodispatch._QUEUED_POLL_SCHEDULE", ((24 * 3600, 0.01),))

    def dispatch(**kwargs):
        if kwargs.get("scope") == "owner/repo#ISSUE-2":
            # The blocker keeps working on the child; the sleep widens its
            # checking phase so a poll can land inside it.
            time.sleep(0.05)
            return {"status": "nothing_to_do", "item_id": "owner/repo#ISSUE-2"}
        return {"status": "no_ready_task"}

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)

    blocker_started = session.start_autodispatch(scope="owner/repo#ISSUE-2", agent="pi")
    blocker = session._autodispatch[blocker_started["id"]]
    entry = None
    try:
        wait_for(lambda: blocker.snapshot()["current_item"] == "owner/repo#ISSUE-2")
        started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
        entry = session._autodispatch[started["id"]]
        wait_for(lambda: entry.status == "queued")
        assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-2"
        # Across several blocker iterations the child must stay advertised and
        # the queued session must never finish.
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            assert entry.status == "queued"
            assert blocker.snapshot()["current_item"] == "owner/repo#ISSUE-2"
            time.sleep(0.005)
        assert blocker.iteration >= 3
    finally:
        session.stop_autodispatch_sessions()
        if entry is not None:
            entry.thread.join(3)
        blocker.thread.join(3)


def test_queued_session_waits_for_descendant_blocker(monkeypatch):
    """A scope whose open descendant is blocked by in-flight work queues behind it.

    Regression: only the scope root's blockers were checked, so a descendant
    blocked by an item another session is working on finished instead of queuing.
    """
    from workdash.autodispatch import _AutodispatchSession

    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    parent = _issue_item(1)
    child = _issue_item(2)
    parent_state = _clean_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    child_state = _clean_issue_state(child, blocked=True)

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: parent_state)
    github = session.backend.github_client
    github.resolve_issue_scope.return_value = [parent_state, child_state]
    github.open_issue_blockers.return_value = ["owner/repo#77"]
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)

    worker = _AutodispatchSession(session, "owner/repo#ISSUE-77", None, "pi")
    worker.status = worker.Status.RUNNING
    worker.current_item = "owner/repo#ISSUE-77"
    session._autodispatch[worker.id] = worker

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        wait_for(lambda: entry.status == "queued")
        assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-77"
        assert call("owner/repo", 2) in github.open_issue_blockers.call_args_list
    finally:
        session.stop_autodispatch(started["id"])
        session.stop_autodispatch(worker.id)
        entry.thread.join(3)


def test_queued_session_waits_for_scope_blocker(monkeypatch):
    """A scope blocked by an item another session works on queues behind that item."""
    from workdash.autodispatch import _AutodispatchSession

    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    issue = _issue_item(1)
    issue_state = _clean_issue_state(issue, blocked=True)

    monkeypatch.setattr(session, "prepare_autodispatch", lambda scope: issue_state)
    github = session.backend.github_client
    github.resolve_issue_scope.return_value = [issue_state]
    github.open_issue_blockers.return_value = ["owner/repo#77"]
    monkeypatch.setattr(
        session,
        "dispatch_once",
        MagicMock(return_value={"status": "no_ready_task", "blocked_issue": ("owner/repo", 1)}),
    )
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)

    worker = _AutodispatchSession(session, "owner/repo#ISSUE-77", None, "pi")
    worker.status = worker.Status.RUNNING
    worker.current_item = "owner/repo#ISSUE-77"
    session._autodispatch[worker.id] = worker

    started = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi")
    entry = session._autodispatch[started["id"]]
    try:
        wait_for(lambda: entry.status == "queued")
        assert entry.snapshot()["queued_behind"] == "owner/repo#ISSUE-77"
    finally:
        session.stop_autodispatch(started["id"])
        session.stop_autodispatch(worker.id)
        entry.thread.join(3)
