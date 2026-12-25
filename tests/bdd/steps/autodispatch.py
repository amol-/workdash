"""Autodispatch behavior at the dispatch and pane boundaries."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pytest_bdd import given, parsers, then, when
from textual.widgets import DataTable, Static
from webob import Request

import workdash.control.client as client_module
import workdash.control.session as control_module
import workdash.launcher as launcher_module
from conftest import stub_session_dispatch
from gh_work_state_fake import AFTER_PUSH, check_run, install_fake_github, review
from workdash.autoclose import AutocloseSupervisor
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.httpserver.app import make_control_app
from workdash.control.session import WorkdashSession, format_short_item_label
from workdash.github_client import GitHubClient
from workdash.models import WorkItemKind, WorkItemType
from workdash.tui.autodispatch import AutodispatchPanel
from workdash.workdash import main
from zellij_pane_launch import mark_pane_started

from .common import install_zellij_agent_fakes, make_work_item, run_app, wait_for_ui
from .triage import is_linked_issues_query, linked_issues_response


@pytest.fixture
def autodispatch_state(monkeypatch):
    session = WorkdashSession(
        config=MagicMock(),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    session.config.configured_code_agents.return_value = ["pi"]
    session.config.configured_analyze_agents.return_value = ["pi"]
    monkeypatch.setattr(session, "review", lambda **_: {"status": "nothing_to_review"})
    calls = []
    panes = []
    polled = threading.Event()
    state = {"session": session, "calls": calls, "panes": panes, "polled": polled}

    def dispatch(*, scope, group, **_):
        calls.append((scope, group))
        if scope == "owner/empty":
            return {"status": "no_ready_task"}
        pane = f"terminal_{len(calls)}"
        panes.append({"id": len(calls), "title": pane})
        return {
            "status": "launched",
            "item_id": state.get("next_item", f"owner/repo#ISSUE-{len(calls)}"),
            "pane_id": pane,
            "cwd": "/worktree",
            "tab_name": group,
            "session": "workdash",
        }

    def load_panes(_):
        snapshot = list(panes)
        if threading.current_thread().name.startswith("autodispatch-"):
            polled.set()
        return snapshot

    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    monkeypatch.setattr("workdash.autodispatch.launcher.zellij.load_zellij_panes", load_panes)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    yield state
    session.stop_autodispatch_sessions()


def wait_for(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@given("an autodispatch server with two ready issues")
def server_two(dashboard_dispatch, scenario_state, monkeypatch, request):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    github.pull_requests.clear()
    monkeypatch.setattr(
        session.backend.github_client, "fetch_launch_context", lambda _: {"state": "OPEN"}
    )
    release = threading.Event()

    def review(*, target, **kwargs):
        if target == "owner/repo#ISSUE-1":
            assert release.wait(5)
        return {"status": "nothing_to_review"}

    request.addfinalizer(release.set)
    scenario_state["release_review"] = release
    monkeypatch.setattr(session, "review", review)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    _install_cli(monkeypatch, session)


@when("the user runs `workdash autodispatch owner/repo --group project`")
def start_project():
    assert main(["autodispatch", "owner/repo", "--group", "project"]) == 0


@given("an autodispatch server with one ready issue")
def server_one(dashboard_dispatch, scenario_state, monkeypatch):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("owner/repo#1")
    github.pull_requests.clear()
    monkeypatch.setattr(
        session.backend.github_client, "fetch_launch_context", lambda _: {"state": "OPEN"}
    )
    monkeypatch.setattr(session, "review", lambda **_: {"status": "nothing_to_review"})
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    _install_cli(monkeypatch, session)


@when("the user runs `workdash autodispatch owner/repo`")
def start_repo():
    assert main(["autodispatch", "owner/repo"]) == 0


@then(
    "the launched agent is briefed to decompose the dispatched issue into GitHub sub-issues "
    "via `workdash create` with the exact command prefilled for it"
)
def briefed_to_decompose(scenario_state):
    wait_for(lambda: scenario_state.get("agent_launches"))
    prompt = " ".join(scenario_state["agent_launches"][0][1].split())
    assert "DECOMPOSE" in prompt
    assert "sub-issue" in prompt
    assert (
        'workdash create owner/repo#ISSUE-1 --repo owner/repo --title "..." --body-file -' in prompt
    )


@then("the briefing explains how to keep reused work in scope or hand it off explicitly")
def briefed_to_keep_reused_work_in_scope(scenario_state):
    prompt = " ".join(scenario_state["agent_launches"][0][1].split())
    assert "attach it to owner/repo#ISSUE-1 as a native GitHub sub-issue" in prompt
    assert "hand it off explicitly" in prompt
    assert "follows the open blockers of that tree" in prompt


@then(parsers.parse("`workdash info` shows the {ordinal} issue developing in group `project`"))
def developing_in_project(scenario_state, capsys, ordinal):
    session = scenario_state["dashboard_session"]
    number = {"first": 1, "second": 2}[ordinal]
    wait_for(
        lambda: (
            (entry := session.autodispatch_sessions()[0])["stage"] == "developing"
            and entry["current_item"] == f"owner/repo#ISSUE-{number}"
        )
    )
    capsys.readouterr()
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    assert f"group=project scope=owner/repo item=owner/repo#{number} stage=developing" in output
    assert "tab=project" in output


@when(parsers.parse("the {ordinal} agent pane exits"))
def finish_issue(scenario_state, ordinal):
    number = {"first": 1, "second": 2}[ordinal]
    scenario_state["github"].issues[f"owner/repo#{number}"]["state"] = "CLOSED"
    scenario_state["panes"].clear()


@then("`workdash info` shows the first issue being reviewed")
def reviewing_first(scenario_state, capsys):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "reviewing")
    assert main(["info"]) == 0
    assert "item=owner/repo#1 stage=reviewing" in capsys.readouterr().out


@when("the review completes")
def finish_review(scenario_state):
    scenario_state["release_review"].set()


@then("`workdash info` shows the session has finished")
def session_finishes(scenario_state, capsys):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
    assert main(["info"]) == 0
    assert "finished group=project scope=owner/repo" in capsys.readouterr().out


@given(
    parsers.parse(
        "an autodispatch server with issue `{issue}` blocked by `{blocker}`, "
        "itself blocked by `{root}`"
    )
)
def server_blocker_chain(dashboard_dispatch, scenario_state, monkeypatch, issue, blocker, root):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.pull_requests.clear()
    github.add_issue(root)
    github.add_issue(blocker, blocked_by=(root,))
    github.add_issue(issue, blocked_by=(blocker,))
    monkeypatch.setattr(
        session.backend.github_client, "fetch_launch_context", lambda _: {"state": "OPEN"}
    )
    monkeypatch.setattr(session, "review", lambda **_: {"status": "nothing_to_review"})
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    _install_cli(monkeypatch, session)


@given(parsers.parse("an autodispatch server with issue `{issue}` blocked by `{blocker}`"))
def server_blocked_issue(dashboard_dispatch, scenario_state, monkeypatch, issue, blocker):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.pull_requests.clear()
    github.add_issue(blocker)
    github.add_issue(issue, blocked_by=(blocker,))
    monkeypatch.setattr(
        session.backend.github_client, "fetch_launch_context", lambda _: {"state": "OPEN"}
    )
    monkeypatch.setattr(session, "review", lambda **_: {"status": "nothing_to_review"})
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    _install_cli(monkeypatch, session)


@given(parsers.parse("issue `{issue}` has an approved pull request `{pr}` with passing checks"))
def approved_pull_request_for_issue(scenario_state, monkeypatch, issue, pr):
    github = scenario_state["github"]
    session = scenario_state["dashboard_session"]
    repo, _, number = pr.rpartition("#")
    pull_request = github.add_pull_request(pr, closes=(issue,), review_decision="APPROVED")

    def merge(merge_repo, merge_number, head):
        assert (merge_repo, merge_number) == (repo, int(number))
        pull_request["state"] = "MERGED"
        for issue_ref in pull_request["closes"]:
            github.issues[issue_ref]["state"] = "CLOSED"

    monkeypatch.setattr(session.backend.github_client, "merge_pull_request", merge)


@then(parsers.parse("`workdash info` shows the session working on `{item_id}`"))
def working_on_chained_item(scenario_state, capsys, item_id):
    session = scenario_state["dashboard_session"]
    wait_for(
        lambda: (
            (entry := session.autodispatch_sessions()[0])["stage"] == "developing"
            and entry["current_item"] == item_id
        )
    )
    capsys.readouterr()
    assert main(["info"]) == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if "Autodispatch" in line)
    assert "stage=developing" in line
    assert format_short_item_label(item_id) in line


@when(parsers.parse("the agent pane working on `{item_id}` exits and GitHub closes issue `{ref}`"))
def finish_chained_item(scenario_state, item_id, ref):
    scenario_state["github"].issues[ref]["state"] = "CLOSED"
    scenario_state["panes"].clear()


@then("`workdash info` shows the session finished with no work left")
def chain_session_finished(scenario_state, capsys):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
    capsys.readouterr()
    assert main(["info"]) == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if "Autodispatch" in line)
    assert " finished " in line


@given("an autodispatch server with two independent running sessions")
def independent(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    session.config.workdir = None
    _install_cli(monkeypatch, session)
    for scope, group in [("owner/a", "a"), ("owner/b", "b")]:
        session.start_autodispatch(scope=scope, group=group)
        wait_for(lambda: session.autodispatch_sessions()[-1]["stage"] == "developing")


@when(
    "the user runs `workdash info` to inspect autodispatch sessions",
    target_fixture="autodispatch_info_output",
)
def run_info(capsys):
    capsys.readouterr()
    assert main(["info"]) == 0
    return capsys.readouterr().out


@then("both sessions show their group, scope and current task")
def progress(autodispatch_state, autodispatch_info_output):
    entries = [
        line for line in autodispatch_info_output.splitlines() if line.startswith("Autodispatch ")
    ]
    assert len(entries) == 2, entries
    first, second = entries
    assert "running group=a scope=owner/a item=owner/repo#1" in first
    assert "running group=b scope=owner/b item=owner/repo#2" in second
    autodispatch_state["stop_id"] = first.split()[1]


@when("the user runs `workdash autodispatch-stop` with one session's ID")
def stop_one(autodispatch_state, capsys):
    session_id = autodispatch_state["stop_id"]
    assert main(["autodispatch-stop", session_id]) == 0
    assert f"Autodispatch {session_id}: stopped" in capsys.readouterr().out


@then("its agent pane remains open and the other session continues")
def remains(autodispatch_state, capsys):
    panes = autodispatch_state["panes"]
    assert {pane["id"] for pane in panes} == {1, 2}
    panes[:] = [pane for pane in panes if pane["id"] != 2]
    session = autodispatch_state["session"]
    wait_for(lambda: session.autodispatch_sessions()[-1]["current_item"] == "owner/repo#ISSUE-3")
    assert {pane["id"] for pane in panes} == {1, 3}
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    assert f"Autodispatch {autodispatch_state['stop_id']} stopped" in output
    assert "running group=b scope=owner/b item=owner/repo#3" in output
    panes[:] = [pane for pane in panes if pane["id"] != 1]
    autodispatch_state["polled"].clear()
    assert autodispatch_state["polled"].wait(2)
    assert autodispatch_state["calls"] == [("owner/a", "a"), ("owner/b", "b"), ("owner/b", "b")]


@then("the failed session and its error are visible")
def failure_visible(autodispatch_state, autodispatch_info_output):
    output = autodispatch_info_output
    assert "failed group=automatic scope=owner/repo#42" in output, repr(output)
    assert autodispatch_state["failure"] in output


@when("the user resolves the failure and runs `workdash autodispatch` for the same scope")
def restart_failed(autodispatch_state, monkeypatch, capsys):
    session = autodispatch_state["session"]
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    stub_session_dispatch(monkeypatch, session)
    assert main(["autodispatch", "owner/repo#42"]) == 0
    assert "finished (owner/repo#42, automatic)" in capsys.readouterr().out


@then("`workdash info` shows the replacement instead of the failure")
def failure_removed(autodispatch_state, capsys):
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    assert "finished group=automatic scope=owner/repo#42" in output
    assert autodispatch_state["failure"] not in output
    assert output.count("Autodispatch ") == 1


@given("a coding agent is already working on ready issue `owner/repo#ISSUE-1`")
def coding_agent_running(dashboard_dispatch, scenario_state, monkeypatch):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("owner/repo#1")
    github.pull_requests.clear()
    monkeypatch.setattr(
        session.backend.github_client, "fetch_launch_context", lambda _: {"state": "OPEN"}
    )
    worktree = session.config.workdir / "owner_repo_9"
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *a, **kw: str(worktree))
    panes = scenario_state["panes"]
    panes.extend(
        [
            {"id": 7, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)},
            {"id": 9, "title": "code_other"},
        ]
    )
    closed = []
    scenario_state["closed_panes"] = closed

    def close(_session, pane_id):
        closed.append(pane_id)
        panes[:] = [pane for pane in panes if f"terminal_{pane['id']}" != pane_id]

    monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close)
    supervised = []
    scenario_state["supervised"] = supervised

    def supervise(**kw):
        # Record the call and still register the pane, so the scenario runs with
        # real supervision state instead of a stubbed registry.
        supervised.append(kw)
        AutocloseSupervisor.supervise(session.autoclose, **kw)

    monkeypatch.setattr(session.autoclose, "supervise", supervise)
    _install_cli(monkeypatch, session)


@given("the user manually launched a coding agent on ready issue `owner/repo#ISSUE-1`")
def manual_coding_agent_running(dashboard_dispatch, scenario_state, monkeypatch):
    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("owner/repo#1")
    github.pull_requests.clear()
    worktree = session.config.workdir / "owner_repo_9"
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *a, **kw: str(worktree))
    panes = scenario_state["panes"]
    panes.append({"id": 9, "title": "code_other"})
    closed = []
    scenario_state["closed_panes"] = closed

    def close(_session, pane_id):
        closed.append(pane_id)
        panes[:] = [pane for pane in panes if f"terminal_{pane['id']}" != pane_id]

    monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close)
    _install_cli(monkeypatch, session)
    launched = session.code(
        target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=False
    )
    assert launched["status"] == "launched"
    scenario_state["manual_pane_id"] = launched["pane_id"]


@when("the user runs `workdash autodispatch owner/repo#ISSUE-1`")
def start_for_issue():
    assert main(["autodispatch", "owner/repo#ISSUE-1"]) == 0


@then("the existing coding pane closes and autodispatch takes over the issue")
def issue_taken_over(scenario_state, capsys):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "developing")
    capsys.readouterr()
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    assert "scope=owner/repo#1 stage=developing" in output
    assert "terminal_7" not in output
    assert {pane["id"] for pane in scenario_state["panes"]} == {9, 23}


@then("the existing coding pane closes and a new supervised pane develops the issue")
def pane_replaced_at_dispatch(scenario_state, capsys):
    session = scenario_state["dashboard_session"]
    wait_for(
        lambda: (
            (entry := session.autodispatch_sessions()[0])["stage"] == "developing"
            and entry["current_item"] == "owner/repo#ISSUE-1"
        )
    )
    assert scenario_state["closed_panes"] == ["terminal_7"]
    assert {pane["id"] for pane in scenario_state["panes"]} == {9, 23}
    assert [call["pane_id"] for call in scenario_state["supervised"]] == ["terminal_23"]
    capsys.readouterr()
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    assert "scope=owner/repo item=owner/repo#1 stage=developing" in output
    assert "terminal_7" not in output


@then("the manual coding pane keeps running and the session finishes without a replacement")
def manual_pane_kept(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
    assert scenario_state["closed_panes"] == []
    assert scenario_state["manual_pane_id"] in {
        f"terminal_{pane['id']}" for pane in scenario_state["panes"]
    }
    assert len(scenario_state["agent_launches"]) == 1


def _install_cli(monkeypatch, session):
    app = make_control_app(session)

    def request(_client, endpoint, payload):
        response = Request.blank(
            f"/api/v0/{endpoint}",
            environ={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Workdash": version("workdash")},
            method="POST",
            content_type="application/json",
            body=json.dumps(payload).encode(),
        ).get_response(app)
        assert response.status_int == 200, response.text
        return json.loads(response.body)["result"]

    monkeypatch.setattr(client_module.WorkdashControlClient, "request", request)


@given("an autodispatch session has failed")
def failed_cli_session(autodispatch_state, monkeypatch):
    failed_session(autodispatch_state, monkeypatch)
    session = autodispatch_state["session"]
    session.config.workdir = None
    _install_cli(monkeypatch, session)


def failed_session(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    autodispatch_state["failure"] = "dispatch failed: " + "x" * 200
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(
        session,
        "dispatch_once",
        MagicMock(side_effect=RuntimeError(autodispatch_state["failure"])),
    )
    stub_session_dispatch(monkeypatch, session)
    session.start_autodispatch(scope="owner/repo#42")
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "failed")


@pytest.fixture
def dashboard_dispatch(scenario_state, monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("other/repo#3")
    github.add_pull_request("owner/repo#9", closes=("other/repo#3",), mergeable="CONFLICTING")
    original_run = subprocess.run

    def run(command, *args, **kwargs):
        if not is_linked_issues_query(command):
            return original_run(command, *args, **kwargs)
        if scenario_state.get("linked_issue_lookup_denied"):
            return subprocess.CompletedProcess(
                command,
                1,
                stdout=json.dumps(
                    {
                        "data": {"p0": None},
                        "errors": [
                            {
                                "message": "Could not resolve to a Repository with the name "
                                "'owner/repo'.",
                                "path": ["p0"],
                            }
                        ],
                    }
                ),
                stderr="gh: Not Found (HTTP 404)",
            )
        closed_issues = {}
        for ref, pull_request in github.pull_requests.items():
            closed_issues[ref] = tuple(
                (repo, int(number))
                for repo, _, number in (close.partition("#") for close in pull_request["closes"])
            )
        return linked_issues_response(command, closed_issues=closed_issues)

    monkeypatch.setattr(subprocess, "run", run)
    session = WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            workdir=tmp_path,
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
        ),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", lambda item: ("branch", item.repo)
    )
    session.git = MagicMock()
    session.git.find_worktree_for_branch.return_value = None
    install_zellij_agent_fakes(scenario_state, monkeypatch)
    worktree = tmp_path / "owner_repo_9"
    worktree.mkdir()
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *args, **kwargs: None)
    monkeypatch.setattr(control_module, "ensure_worktree", lambda *args, **kwargs: str(worktree))
    monkeypatch.setattr(control_module, "get_merge_base", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        control_module, "prepare_launch_agent_prompt", launcher_module.prepare_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})
    monkeypatch.setattr(session.autoclose, "supervise", lambda **kwargs: None)
    scenario_state["github"] = github
    scenario_state["dashboard_session"] = session
    yield
    session.stop_autodispatch_sessions()


@given("a ready issue selected in the dashboard")
def dashboard_issue(dashboard_dispatch, scenario_state):
    scenario_state["dashboard_item"] = make_work_item(repo="other/repo", number=3)
    scenario_state["dashboard_expected"] = "other/repo#ISSUE-3"


@given("a ready issue selected in the dashboard and another item to triage")
def dashboard_issue_and_triage_item(dashboard_dispatch, scenario_state):
    dashboard_issue(dashboard_dispatch, scenario_state)
    scenario_state["triage_item"] = make_work_item(number=4, title="Update docs")


@given("the default coding agent cannot analyze but another agent can code and analyze")
def compatible_agent(scenario_state):
    agents = scenario_state["dashboard_session"].config.agents
    agents.clear()
    agents.update(
        {
            "code-only": AgentConfig(launch="code-only"),
            "pi": AgentConfig(launch="pi", analyze="pi -p"),
        }
    )


@given(
    "an authored pull request selected in the dashboard linked only to an issue in another repository"
)
def dashboard_pr(dashboard_dispatch, scenario_state):
    scenario_state["dashboard_item"] = make_work_item(
        item_type=WorkItemType.PR, kind=WorkItemKind.AUTHORED_PR, number=9
    )
    scenario_state["dashboard_expected"] = "other/repo#ISSUE-3"


@given("an authored pull request linked to an issue that is not ready")
def dashboard_pr_not_ready(dashboard_dispatch, scenario_state):
    dashboard_pr(dashboard_dispatch, scenario_state)
    scenario_state["github"].issues["other/repo#3"]["state"] = "CLOSED"
    scenario_state["expect_no_ready"] = True


@given("an issue blocked by an open dependency awaiting review selected in the dashboard")
def dashboard_blocked_issue(dashboard_dispatch, scenario_state):
    dashboard_issue(dashboard_dispatch, scenario_state)
    github = scenario_state["github"]
    github.add_issue("other/repo#4")
    github.add_pull_request("other/repo#5", closes=("other/repo#4",))
    github.issues["other/repo#3"]["blocked_by"] = ("other/repo#4",)
    scenario_state["expect_no_ready"] = True


@when("the user presses d and chooses an autodispatch agent")
@when("the user presses d, chooses agent 1, and uses / to find the other item once work begins")
def dashboard_press_dispatch(scenario_state, automerge=False):
    session = scenario_state["dashboard_session"]
    item = scenario_state["dashboard_item"]
    triage_item = scenario_state.get("triage_item")
    session.work_items = [item] if triage_item is None else [item, triage_item]

    async def interact(app, pilot):
        footer = app.query_one("#status-footer", Static)
        progress = app.query_one("#autodispatch-progress", Static)
        before = footer.render().plain
        await pilot.press("d", "1", "y" if automerge else "n")
        for _ in range(100):
            await pilot.pause(0.02)
            status = footer.render().plain
            if scenario_state.get("expect_no_ready"):
                if any(
                    outcome in status.lower() and outcome in progress.render().plain.lower()
                    for outcome in ("no work available to dispatch", "blocked by")
                ):
                    break
            elif status != before:
                break
        scenario_state["dispatch_status"] = footer.render().plain
        scenario_state["dispatch_progress"] = progress.render().plain

        if triage_item is not None:
            for _ in range(100):
                if "developing" in progress.render().plain:
                    break
                await pilot.pause(0.02)
            assert "developing" in progress.render().plain
            await pilot.press("/", "d", "o", "c", "s", "enter")
            table = app.query_one("#work-items", DataTable)
            scenario_state["triage_titles"] = [
                str(table.get_row_at(index)[2]).lstrip("* ") for index in range(table.row_count)
            ]
            scenario_state["progress_after_triage"] = progress.render().plain

    run_app(work_items=session.work_items, session=session, interactions=interact)


@when("the user runs `workdash autodispatch other/repo#ISSUE-3`")
def cli_dispatch_not_ready(scenario_state, monkeypatch):
    session = scenario_state["dashboard_session"]
    _install_cli(monkeypatch, session)

    async def interact(app, pilot):
        assert await asyncio.to_thread(main, ["autodispatch", "other/repo#ISSUE-3"]) == 0
        footer = app.query_one("#status-footer", Static)
        async with asyncio.timeout(2):
            while "no work available to dispatch" not in footer.render().plain:
                await pilot.pause(0.02)
        scenario_state["dispatch_status"] = footer.render().plain

    run_app(work_items=[], session=session, interactions=interact)


@when("the user presses d, chooses an autodispatch agent, and enables automerge")
def dashboard_press_dispatch_with_automerge(scenario_state):
    dashboard_press_dispatch(scenario_state, automerge=True)


@then("the dashboard has announced the start and shows the other item while autodispatch continues")
def dashboard_continues_triage(scenario_state):
    assert scenario_state["dispatch_status"].startswith("Started autodispatch")
    assert scenario_state["triage_titles"] == [scenario_state["triage_item"].title]
    assert (
        scenario_state["dashboard_expected"].replace("#ISSUE-", "#")
        in scenario_state["progress_after_triage"]
    )
    assert "developing" in scenario_state["progress_after_triage"]


@when("the user presses d and then Escape to cancel agent selection")
def dashboard_cancel_dispatch(scenario_state):
    session = scenario_state["dashboard_session"]
    item = scenario_state["dashboard_item"]
    session.work_items = [item]

    async def interact(app, pilot):
        await pilot.press("d")
        assert app.screen is not app.screen_stack[0]
        await pilot.press("escape")
        assert app.query_one("#work-items", DataTable).has_focus

    run_app(work_items=[item], session=session, interactions=interact)


@then("the work table is available again and no autodispatch session starts")
def dashboard_cancelled(scenario_state):
    assert scenario_state["dashboard_session"].autodispatch_sessions() == []


@then("an autodispatch session launches that linked issue")
def dashboard_launched(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(
        lambda: (
            session.autodispatch_sessions()
            and (
                session.autodispatch_sessions()[0]["current_item"]
                or session.autodispatch_sessions()[0]["status"] != "running"
            )
        )
    )
    snapshot = session.autodispatch_sessions()[0]
    expected = scenario_state["dashboard_expected"]
    assert snapshot["current_item"] == expected, snapshot
    assert snapshot["scope"] == expected
    assert len(scenario_state.get("agent_launches", [])) == 1


@then("an autodispatch session launches that issue with the compatible agent")
def dashboard_launched_compatible(scenario_state):
    dashboard_launched(scenario_state)
    assert scenario_state["dashboard_session"].autodispatch_sessions()[0]["agent"] == "pi"


@then("the dashboard reports that no work is available to dispatch")
def dashboard_no_ready_tasks(scenario_state):
    status = scenario_state["dispatch_status"].lower()
    assert "no work available to dispatch" in status
    assert "other/repo#3" in status


@then("the dashboard reports that the issue is blocked by its open dependency")
def dashboard_blocked_by_dependency(scenario_state):
    assert "blocked by other/repo#4" in scenario_state["dispatch_status"].lower()
    assert "blocked by other/repo#4" in scenario_state["dispatch_progress"].lower()
    snapshot = scenario_state["dashboard_session"].autodispatch_sessions()[0]
    assert snapshot["outcome"] == "blocked by other/repo#4"
    assert not scenario_state.get("agent_launches")


@then("an autodispatch session starts for the selected issue")
@then("an autodispatch session starts for the linked issue")
def dashboard_session_started(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(
        lambda: (
            session.autodispatch_sessions()
            and session.autodispatch_sessions()[0]["status"] != "running"
        )
    )
    snapshot = session.autodispatch_sessions()[0]
    assert snapshot["scope"] == scenario_state["dashboard_expected"]
    assert snapshot["status"] == "finished", snapshot
    assert snapshot["current_item"] is None
    assert scenario_state.get("agent_launches", []) == []


@given("an autodispatch session is running for `owner/repo`")
def running_session(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    session.config.workdir = None
    _install_cli(monkeypatch, session)
    started = session.start_autodispatch(scope="owner/repo")
    autodispatch_state["previous_id"] = started["id"]
    wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "developing")


@when("the user runs `workdash autodispatch owner/repo --group project` again")
def start_again(autodispatch_state, capsys):
    assert main(["autodispatch", "owner/repo", "--group", "project"]) == 0
    output = capsys.readouterr().out
    assert "running (owner/repo, project)" in output
    autodispatch_state["replacement_id"] = output.split()[1].removesuffix(":")


@then("`workdash info` shows only the replacement session in group `project`")
def previous_replaced(autodispatch_state, capsys):
    replacement = autodispatch_state["replacement_id"]
    assert replacement != autodispatch_state["previous_id"]
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    assert output.count("Autodispatch ") == 1
    assert f"Autodispatch {replacement} running group=project scope=owner/repo" in output


@given("ready work in `owner/repo` whose pull request will need a re-review")
def rereview_needed(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    session.config.workdir = None
    _install_cli(monkeypatch, session)
    prepare_merge(autodispatch_state, monkeypatch)
    session.backend.github_client.work_pull_request.return_value.changes_requested = True


@when("the user runs `workdash autodispatch owner/repo --automerge`")
def opt_into_automerge(autodispatch_state, capsys):
    assert main(["autodispatch", "owner/repo", "--automerge"]) == 0
    assert "running (owner/repo, automatic)" in capsys.readouterr().out
    wait_for(lambda: bool(autodispatch_state["panes"]))


@when("the completed pull request has been reviewed by Workdash")
def finish_work_before_rereview(autodispatch_state):
    session = autodispatch_state["session"]
    autodispatch_state["panes"].clear()
    wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "waiting")


@then("the session waits without merging or dispatching again")
def waiting_prevents_merge_and_dispatch(autodispatch_state, capsys):
    assert main(["info"]) == 0
    assert "running group=automatic scope=owner/repo item=owner/repo#1 stage=waiting" in (
        capsys.readouterr().out
    )
    assert not autodispatch_state["merged"]
    autodispatch_state["session"].dispatch_once.assert_called_once()


@when("the reviewer approves the pull request")
def reviewer_approves(autodispatch_state):
    session = autodispatch_state["session"]
    session.backend.github_client.work_pull_request.return_value.changes_requested = False
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")


@then("the pull request is merged")
def automerge_merged(autodispatch_state):
    assert autodispatch_state["merged"] == {("owner/repo", 2)}


def prepare_merge(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    github = session.backend.github_client
    merged = set()
    monkeypatch.setattr(
        github, "merge_pull_request", lambda repo, number, sha: merged.add((repo, number))
    )
    autodispatch_state["merged"] = merged
    github.work_pull_request.return_value = SimpleNamespace(
        state="OPEN",
        head_sha="head",
        reasons=(),
        changes_requested=False,
        review_threads_complete=True,
        mergeability="mergeable",
        ci_status="passing",
    )
    dispatch = session.dispatch_once
    monkeypatch.setattr(
        session,
        "dispatch_once",
        MagicMock(
            side_effect=lambda **kwargs: (
                {"status": "no_ready_task"} if autodispatch_state["calls"] else dispatch(**kwargs)
            )
        ),
    )
    stub_session_dispatch(monkeypatch, session)
    session.require_item = MagicMock(
        return_value=make_work_item(item_type=WorkItemType.PR, number=2)
    )

    def review(**kwargs):
        head = github.work_pull_request.return_value.head_sha
        return {
            "status": "reviewed",
            "item_id": "owner/repo#PR-2",
            "content": "Review completed.",
            "head_sha": head,
        }

    monkeypatch.setattr(session, "review", MagicMock(side_effect=review))


@when("its completed pull request has been reviewed successfully")
def automerge_reviewed(autodispatch_state):
    session = autodispatch_state["session"]
    autodispatch_state["panes"].clear()
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
    session.review.assert_called_once()


@given("an autodispatch session for the selected dashboard work")
def dashboard_automerge(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    item = make_work_item(item_type=WorkItemType.ISSUE, number=1)
    session.work_items = [item]
    autodispatch_state["item"] = item
    prepare_merge(autodispatch_state, monkeypatch)
    session.start_autodispatch(scope=f"{item.repo}#ISSUE-1")
    wait_for(lambda: bool(autodispatch_state["panes"]))


@when("the user presses Shift+Tab and m to turn automerge on, then m to turn it back off")
def dashboard_toggle_automerge(autodispatch_state):
    session = autodispatch_state["session"]

    async def interact(app, pilot):
        await pilot.press("shift+tab")
        autodispatch_state["command_off"] = (
            app.query_one("#autodispatch-footer", Static).render().plain
        )
        await pilot.press("m")
        autodispatch_state["command_on"] = (
            app.query_one("#autodispatch-footer", Static).render().plain
        )
        autodispatch_state["enabled"] = session.autodispatch_sessions()[0]["automerge"]
        autodispatch_state["footer"] = app.query_one("#status-footer", Static).render().plain
        autodispatch_state["progress_text"] = (
            app.query_one("#autodispatch-progress", Static).render().plain
        )
        await pilot.press("m")
        autodispatch_state["disabled_footer"] = (
            app.query_one("#status-footer", Static).render().plain
        )
        autodispatch_state["command_disabled"] = (
            app.query_one("#autodispatch-footer", Static).render().plain
        )

    run_app(work_items=[autodispatch_state["item"]], session=session, interactions=interact)


@given(
    "the work table has an issue selected and progress shows its session and another issue's session"
)
def dashboard_different_sessions(autodispatch_state):
    session = autodispatch_state["session"]
    item = make_work_item(item_type=WorkItemType.ISSUE, number=1)
    session.work_items = [item]
    autodispatch_state["item"] = item
    first = session.start_autodispatch(scope="owner/repo#ISSUE-1")["id"]
    wait_for(lambda: len(autodispatch_state["panes"]) == 1)
    second = session.start_autodispatch(scope="owner/repo#ISSUE-2")["id"]
    wait_for(lambda: len(autodispatch_state["panes"]) == 2)
    autodispatch_state["ids"] = (first, second)


@when(
    "the user presses Shift+Tab to move to session progress, Down and m to change automerge, "
    "then Tab to return to the work table"
)
def toggle_progress_automerge(autodispatch_state):
    async def interact(app, pilot):
        def terminal_rows():
            return [strip.text.strip() for strip in app.screen._compositor.render_strips()]

        autodispatch_state["rows_before"] = terminal_rows()
        await pilot.press("shift+tab")
        autodispatch_state["progress_rows"] = terminal_rows()

        await pilot.press("down", "m")
        autodispatch_state["footer"] = app.query_one("#status-footer", Static).render().plain

        await pilot.press("tab")
        autodispatch_state["rows_after"] = terminal_rows()

    run_app(
        work_items=[autodispatch_state["item"]],
        session=autodispatch_state["session"],
        interactions=interact,
    )


@then(
    "on entering session progress, Focus, Merge and Stop appear directly below it "
    "in place of the work table actions"
)
def progress_actions_replace_table_actions(autodispatch_state):
    rows = autodispatch_state["progress_rows"]
    assert any(
        "owner/repo#2 " in progress and actions.split() == ["(f)ocus", "(m)erge", "(s)top"]
        for progress, actions in pairwise(rows)
    ), rows
    assert not any("(d)ispatch" in row for row in rows)


@then("only the selected progress session changes and the dashboard identifies it")
def progress_automerge_visible(autodispatch_state):
    first, second = autodispatch_state["ids"]
    entries = {
        entry["id"]: entry for entry in autodispatch_state["session"].autodispatch_sessions()
    }
    assert not entries[first]["automerge"]
    assert entries[second]["automerge"]
    assert second in autodispatch_state["footer"]
    assert "enabled" in autodispatch_state["footer"]


@then(
    "on returning to the work table, its actions reappear and the session progress actions disappear"
)
def table_actions_restored(autodispatch_state):
    before = [row for row in autodispatch_state["rows_before"] if "(d)ispatch" in row]
    after = [row for row in autodispatch_state["rows_after"] if "(d)ispatch" in row]
    assert before and after == before
    assert not any("(f)ocus" in row for row in autodispatch_state["rows_before"])
    assert not any("(f)ocus" in row for row in autodispatch_state["rows_after"])


@when("the user presses m in the work table")
def press_merge_in_work_table(autodispatch_state):
    session = autodispatch_state["session"]

    async def interact(app, pilot):
        autodispatch_state["table_hint"] = app.query_one("#command-footer", Static).render().plain
        autodispatch_state["table_footer_before"] = (
            app.query_one("#status-footer", Static).render().plain
        )
        await pilot.press("m")
        autodispatch_state["table_footer"] = app.query_one("#status-footer", Static).render().plain
        autodispatch_state["automerge_after"] = session.autodispatch_sessions()[0]["automerge"]

    run_app(work_items=[autodispatch_state["item"]], session=session, interactions=interact)


@then("the work table offers no automerge action and the key has no effect")
def work_table_merge_has_no_effect(autodispatch_state):
    assert autodispatch_state["table_footer"] == autodispatch_state["table_footer_before"]
    assert "(m)erge" not in autodispatch_state["table_hint"]
    assert "(d)ispatch" in autodispatch_state["table_hint"]


@then("the session's automerge stays unchanged")
def work_table_merge_leaves_automerge_unchanged(autodispatch_state):
    assert not autodispatch_state["automerge_after"]


@then("the pull request is left open")
def dashboard_merge_outcome(autodispatch_state):
    assert not autodispatch_state["merged"]


@then("the dashboard reports and displays both changes")
def dashboard_automerge_visible(autodispatch_state):
    assert "(m)erge" in autodispatch_state["command_off"]
    assert "(m)erge off" in autodispatch_state["command_on"]
    assert "(d)ispatch" not in autodispatch_state["command_on"]
    assert autodispatch_state["enabled"]
    assert "enabled" in autodispatch_state["footer"]
    assert "[automerge]" in autodispatch_state["progress_text"]
    assert "disabled" in autodispatch_state["disabled_footer"]
    assert "(m)erge" in autodispatch_state["command_disabled"]
    assert "(m)erge off" not in autodispatch_state["command_disabled"]
    assert not autodispatch_state["session"].autodispatch_sessions()[0]["automerge"]


@given("an autodispatch agent remains idle without a linked pull request")
@given("a blocked autodispatch session visible in dashboard progress")
def blocked_session(scenario_state, work_items, tmp_path, monkeypatch):
    from workdash.autodispatch import _AutodispatchSession

    from .autoclose import _supervised_coding_pane_without_pull_request

    scenario_state["github"] = install_fake_github(monkeypatch)
    _supervised_coding_pane_without_pull_request(scenario_state, work_items, tmp_path, monkeypatch)
    session = scenario_state["api_session"]
    activity = _AutodispatchSession(session, "owner/repo", None, "pi")
    activity.pane = (session.zellij_session, scenario_state["supervised_pane_id"])
    activity.stage = "developing"
    activity.current_item = "owner/repo#ISSUE-42"
    session._autodispatch[activity.id] = activity
    scenario_state["work"] = tmp_path / "owner_repo_42" / "unpublished.txt"
    scenario_state["work"].write_text("keep this")
    for _ in range(40):
        scenario_state["clock"]["now"] += 30
        session.autoclose.poll_once()
    assert len(scenario_state["sent"]) == 3
    _install_cli(monkeypatch, session)


@then(
    "the blocked session explains the missing link and advises against changing an existing pull request's base"
)
def blocked_session_explanation(autodispatch_info_output):
    assert "blocked" in autodispatch_info_output
    assert "no linked pull request" in autodispatch_info_output.lower()
    assert "default branch" in autodispatch_info_output
    assert "without changing an existing pull request's base" in autodispatch_info_output


@when("the user presses Shift+Tab and f, then types guidance directly into the focused agent pane")
def guide_blocked_agent(scenario_state, work_items, monkeypatch):

    session = scenario_state["api_session"]
    focus = MagicMock()
    monkeypatch.setattr(control_module.launcher.zellij, "focus_zellij_pane", focus)

    async def interact(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        assert "blocked" in progress.render().plain
        await pilot.press("shift+tab", "f")
        pane_id = scenario_state["supervised_pane_id"]
        footer = app.query_one("#status-footer", Static)
        await wait_for_ui(lambda: f"Focused pane {pane_id}" in footer.render().plain)
        assert "blocked" in progress.render().plain
        focus.assert_called_once_with(session.zellij_session, pane_id)

        # Typing directly into Zellij is observed by Workdash only as changed pane content.
        scenario_state["screen"] = "Please continue with the implementation.\n"
        scenario_state["clock"]["now"] += 30
        session.autoclose.poll_once()
        await wait_for_ui(lambda: "developing" in progress.render().plain)
        scenario_state["resumed_progress"] = progress.render().plain

    run_app(
        work_items=work_items,
        session=session,
        interactions=interact,
        focus_callback=session.focus_pane,
    )


@then("the dashboard shows that the session has resumed")
def blocked_session_resumes(scenario_state):
    progress = scenario_state["resumed_progress"]
    assert "owner/repo#42" in progress
    assert "developing" in progress
    assert "blocked" not in progress


@when("the user presses Shift+Tab and s to stop the blocked session")
def stop_blocked_session(scenario_state, work_items):
    async def stop(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        assert "blocked" in progress.render().plain
        await pilot.press("shift+tab", "s")
        scenario_state["progress_visible"] = app.query_one("#autodispatch-scroll").display

    run_app(work_items=work_items, session=scenario_state["api_session"], interactions=stop)


@then("the session disappears from progress")
def stopped_session_disappears(scenario_state):
    assert not scenario_state["progress_visible"]


@then("its agent pane closes and its worktree is preserved")
def blocked_pane_closed(scenario_state):
    assert scenario_state["closed"] == [scenario_state["supervised_pane_id"]]
    assert scenario_state["api_session"].info()["autodispatch_sessions"][0]["status"] == "stopped"
    assert scenario_state["work"].read_text() == "keep this"


@given("an autodispatch session is reviewing after its coding pane closes")
def reviewing_after_pane_closes(autodispatch_state, monkeypatch, request):
    session = autodispatch_state["session"]
    entered, release = threading.Event(), threading.Event()

    def review(**kwargs):
        kwargs["pane_callback"]("terminal_99")
        entered.set()
        assert release.wait(3)
        return {"status": "nothing_to_review"}

    monkeypatch.setattr(session, "review", review)
    request.addfinalizer(release.set)
    session.start_autodispatch(scope="owner/repo")
    wait_for(lambda: len(autodispatch_state["panes"]) == 1)
    autodispatch_state["panes"].clear()
    assert entered.wait(3)


@when("the user presses Shift+Tab and f on the session in progress")
def focus_review_session(autodispatch_state):
    focused = MagicMock()

    async def interact(app, pilot):
        await pilot.press("shift+tab", "f")

    run_app(
        work_items=[],
        session=autodispatch_state["session"],
        interactions=interact,
        focus_callback=focused,
    )
    autodispatch_state["focused_review"] = focused


@then("the active review pane is focused")
def review_pane_focused(autodispatch_state):
    autodispatch_state["focused_review"].assert_called_once_with("terminal_99")


@given("a failed autodispatch session is visible in progress")
def failed_selected_in_progress(autodispatch_state, monkeypatch):
    failed_session(autodispatch_state, monkeypatch)


@when("the user presses Shift+Tab and s on the failed session")
def stop_selected_progress(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]

    async def interact(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        assert "Failed:" in progress.render().plain
        await pilot.press("shift+tab", "s")
        autodispatch_state["progress_after_stop"] = progress.render().plain

        # A newly visible blocker proves the dashboard has applied a fresh poll.
        monkeypatch.setattr(
            session.autoclose,
            "blocked_panes",
            lambda: [
                {"pane_id": "terminal_21", "item": "owner/repo#43", "error": "Unpublished work"}
            ],
        )
        await wait_for_ui(lambda: "terminal_21" in progress.render().plain)
        autodispatch_state["progress_after_poll"] = progress.render().plain

    run_app(work_items=[], session=session, interactions=interact)


@then("the failed session disappears from progress")
def failed_session_disappears(autodispatch_state):
    assert "Failed:" not in autodispatch_state["progress_after_stop"]
    assert "Failed:" not in autodispatch_state["progress_after_poll"]
    assert autodispatch_state["session"].autodispatch_sessions()[0]["status"] == "failed"


# ----- F-AUTODISPATCH-S071..S073 (TUI): retrying a failed session -----


def _fail_at_review_after_launch(autodispatch_state, monkeypatch, **start_kwargs):
    """Fail a session at review after it launched an item, so current_item is set."""
    session = autodispatch_state["session"]
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(session, "review", MagicMock(side_effect=RuntimeError("review failed")))
    session.start_autodispatch(**start_kwargs)
    wait_for(lambda: len(autodispatch_state["panes"]) == 1)
    # Closing the pane listing ends the pane wait so the session reaches review.
    autodispatch_state["panes"].clear()
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "failed")
    autodispatch_state["failed_snapshot"] = session.autodispatch_sessions()[0]


@given(
    "a failed autodispatch session with its own agent, group, and automerge is visible in progress"
)
def failed_custom_session_in_progress(autodispatch_state, monkeypatch):
    _fail_at_review_after_launch(
        autodispatch_state,
        monkeypatch,
        scope="owner/repo#42",
        group="project",
        agent="pi",
        automerge=True,
    )


@given("a failed autodispatch session that was working on an item within its scope")
def failed_tree_session_in_progress(autodispatch_state, monkeypatch):
    autodispatch_state["next_item"] = "owner/repo#ISSUE-2"
    _fail_at_review_after_launch(autodispatch_state, monkeypatch, scope="owner/repo#ISSUE-1")


@given("a failed autodispatch session whose retry fails again with a new error")
def failed_session_whose_retry_fails(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    autodispatch_state["failure"] = "dispatch failed: first error"
    autodispatch_state["retry_failure"] = "dispatch failed: second error"
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(
        session,
        "dispatch_once",
        MagicMock(
            side_effect=[
                RuntimeError(autodispatch_state["failure"]),
                RuntimeError(autodispatch_state["retry_failure"]),
            ]
        ),
    )
    stub_session_dispatch(monkeypatch, session)
    session.start_autodispatch(scope="owner/repo#42")
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "failed")
    autodispatch_state["failed_snapshot"] = session.autodispatch_sessions()[0]


@when("the user presses Shift+Tab and r on the failed session")
def retry_failed_from_progress(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    # Keep the replacement alive at review while the scenario inspects it.
    monkeypatch.setattr(session, "review", lambda **_: {"status": "nothing_to_review"})

    async def interact(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        await pilot.press("shift+tab")
        autodispatch_state["progress_before_retry"] = progress.render().plain
        await pilot.press("r")
        # Retry runs off the UI thread under a busy screen; the failure row leaves
        # progress only once the replacement session is fetched and redrawn.
        await wait_for_ui(lambda: "Failed:" not in progress.render().plain)
        autodispatch_state["progress_after_retry"] = progress.render().plain
        autodispatch_state["sessions_after_retry"] = session.autodispatch_sessions()

    run_app(work_items=[], session=session, interactions=interact)


@when("the user presses Shift+Tab and r on the failed session and the retry fails again")
def retry_failed_from_progress_fails_again(autodispatch_state):
    session = autodispatch_state["session"]

    async def interact(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        footer = app.query_one("#autodispatch-footer", Static)
        await pilot.press("shift+tab")
        await pilot.press("r")
        # The retried session fails on its own thread; wait for the dashboard to show it.
        await wait_for_ui(lambda: autodispatch_state["retry_failure"] in progress.render().plain)
        autodispatch_state["progress_after_retry"] = progress.render().plain
        autodispatch_state["footer_after_retry"] = footer.render().plain
        autodispatch_state["sessions_after_retry"] = session.autodispatch_sessions()

    run_app(work_items=[], session=session, interactions=interact)


@then("the progress shows the replacement session instead of the failure")
def progress_shows_retry_replacement(autodispatch_state):
    before = autodispatch_state["progress_before_retry"]
    after = autodispatch_state["progress_after_retry"]
    old_id = autodispatch_state["failed_snapshot"]["id"]
    assert "Failed:" in before
    assert old_id in before
    assert "Failed:" not in after
    assert old_id not in after


@then("the replacement keeps the failed session's scope, agent, group, and automerge")
def retry_replacement_keeps_settings(autodispatch_state):
    failed = autodispatch_state["failed_snapshot"]
    sessions = autodispatch_state["sessions_after_retry"]
    assert len(sessions) == 1
    replacement = sessions[0]
    assert replacement["id"] != failed["id"]
    for key in ("scope", "agent", "group", "automerge"):
        assert replacement[key] == failed[key], key


@then("the replacement session keeps the original scope instead of narrowing to that item")
def retry_replacement_keeps_tree_scope(autodispatch_state):
    failed = autodispatch_state["failed_snapshot"]
    assert failed["current_item"] != failed["scope"]
    sessions = autodispatch_state["sessions_after_retry"]
    assert len(sessions) == 1
    replacement = sessions[0]
    assert replacement["id"] != failed["id"]
    assert replacement["scope"] == failed["scope"]
    assert replacement["scope"] != failed["current_item"]


@then("the progress shows the new error instead of the old one")
def progress_shows_new_retry_error(autodispatch_state):
    after = autodispatch_state["progress_after_retry"]
    assert autodispatch_state["retry_failure"] in after
    assert autodispatch_state["failure"] not in after


@then("the progress actions still offer Retry")
def progress_still_offers_retry(autodispatch_state):
    assert "(r)etry" in autodispatch_state["footer_after_retry"]


@given(parsers.re(r"issue `owner/repo#ISSUE-1` has an? (?P<condition>.+)"))
def resumable_pull_request(dashboard_dispatch, scenario_state, monkeypatch, request, condition):
    github = scenario_state["github"]
    github.add_issue("owner/repo#1")
    github.pull_requests.clear()
    pr = github.add_pull_request("owner/repo#9", closes=("owner/repo#1",))
    session = scenario_state["dashboard_session"]
    _enable_resume(scenario_state, monkeypatch, pr)
    if condition.endswith("checkout is behind"):
        _real_pr_checkout(scenario_state, monkeypatch, pr, behind=True)
        if "failing checks" in condition:
            pr["checks"][pr["head"]] = [check_run("tests", "FAILURE")]
            return
    if "pull request with failing checks" in condition:
        if condition == "pull request with failing checks":
            _real_pr_checkout(scenario_state, monkeypatch, pr)
        pr["checks"][pr["head"]] = [check_run("tests", "FAILURE")]
    if condition.startswith("approved"):
        from workdash.git import GitHelper
        from workdash.repo_worktree import ensure_worktree, existing_worktree_path

        pr["review_decision"] = "APPROVED"
        if condition.endswith("checkout is behind"):
            git = scenario_state["git"]
            with pytest.raises(subprocess.CalledProcessError):
                git("cat-file", "-e", pr["head"])
            scenario_state["original_head"] = git("rev-parse", "HEAD")
            return
        if condition.endswith("an existing coding pane"):
            worktree = _real_pr_checkout(scenario_state, monkeypatch, pr)
            panes = scenario_state["panes"]
            panes.append({"id": 7, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)})
            monkeypatch.setattr(
                launcher_module.zellij, "close_zellij_pane", lambda *_: panes.clear()
            )
            return
        if condition.endswith("no checkout"):
            checkout = _real_pr_checkout(scenario_state, monkeypatch, pr)
            origin = session.config.workdir / "published"
            main_clone = session.config.workdir / "owner_repo"
            git = scenario_state["git"]
            branch = "pr-head" if "failing checks" in condition else "issue-1"
            git("branch", branch, "branch", cwd=origin)
            git("clone", "-q", str(origin), str(main_clone), cwd=origin)
            url = "https://github.com/owner/repo.git"
            git("remote", "set-url", "origin", url, cwd=main_clone)
            git("config", f"url.{origin}.insteadOf", url, cwd=main_clone)
            if branch == "issue-1":
                git("branch", "--track", branch, f"origin/{branch}", cwd=main_clone)
            monkeypatch.setattr(
                session.backend.github_client,
                "fetch_worktree_head",
                lambda item: (branch, item.repo),
            )
            shutil.rmtree(checkout)
            assert not checkout.exists()
            scenario_state["new_issue_checkout"] = checkout, branch
        if condition.startswith("approved pull request with pending checks"):
            if condition.endswith("a clean checkout"):
                scenario_state["cleanup_worktree"] = _real_pr_checkout(
                    scenario_state, monkeypatch, pr
                )
            elif not condition.endswith("no checkout"):
                (session.config.workdir / "owner_repo_1").rmdir()
            pr["checks"][pr["head"]] = [check_run("tests", None, "IN_PROGRESS")]
            return
        if condition == "approved pull request with passing checks":
            (session.config.workdir / "owner_repo_1").rmdir()
            monkeypatch.setattr(control_module, "existing_worktree_path", existing_worktree_path)
            monkeypatch.setattr(control_module, "ensure_worktree", ensure_worktree)
            session.git = GitHelper()
            assert not list(session.config.workdir.iterdir())
            return
    if condition.endswith("pull request awaiting review"):
        _real_pr_checkout(scenario_state, monkeypatch, pr)
    if condition == "pull request with changes requested":
        _real_pr_checkout(scenario_state, monkeypatch, pr)
        pr.update(
            review_decision="CHANGES_REQUESTED",
            reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
        )
    if condition == "approved pull request with failing checks":
        _real_pr_checkout(scenario_state, monkeypatch, pr)
    release = threading.Event()
    request.addfinalizer(release.set)

    def run_agent(*, prompt, **kwargs):
        assert "https://github.com/owner/repo/pull/9" in prompt
        document = Path(re.search(r"completion document at (\S+)", prompt).group(1))
        scenario_state["review_worktree"] = Path(kwargs["cwd"])
        if "git" in scenario_state:
            scenario_state["review_head"] = scenario_state["git"](
                "rev-parse", "HEAD", cwd=kwargs["cwd"]
            )
        scenario_state["review_started"] = True
        assert release.wait(5)
        if condition == "pull request awaiting review":
            request_changes_while_waiting(scenario_state)
        document.write_text("Review outcome: success\nReviewed the head.")
        return ""

    if "git" not in scenario_state:
        session.git.has_unpublished_work.return_value = False
        session.git.get_git_path.return_value = session.config.workdir / "exclude"
    session.backend.resolve_analyze_command_tokens.return_value = ["pi", "-p"]
    monkeypatch.setattr(
        session.backend.github_client, "fetch_launch_context", lambda _: {"state": "OPEN"}
    )
    monkeypatch.setattr(control_module.agent_execution.executor, "run_in_pane", run_agent)
    scenario_state["finish_review"] = release.set


def _enable_resume(scenario_state, monkeypatch, pr):
    session = scenario_state["dashboard_session"]

    workdir = session.config.workdir
    (workdir / "owner_repo_9").rename(workdir / "owner_repo_1")

    def merge(repo, number, head):
        assert (repo, number, head) == ("owner/repo", 9, pr["head"])
        pr["state"] = "MERGED"
        for issue_ref in pr["closes"]:
            scenario_state["github"].issues[issue_ref]["state"] = "CLOSED"

    monkeypatch.setattr(session.backend.github_client, "merge_pull_request", merge)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    _install_cli(monkeypatch, session)


@given(
    parsers.parse(
        "a targeted todo has an approved pull request and {local_work} in an existing coding pane"
    )
)
def unpublished_todo(dashboard_dispatch, scenario_state, monkeypatch, local_work):
    github = scenario_state["github"]
    session = scenario_state["dashboard_session"]
    session.config = replace(session.config, todo_repository="testuser/todos")
    github.add_issue("testuser/todos#7", body='```json\n{"target":"owner/repo"}\n```')
    github.add_issue("owner/repo#8")
    github.add_issue("owner/repo#7", blocked_by=("owner/repo#8",))
    github.pull_requests.clear()
    pr = github.add_pull_request(
        "owner/repo#9", closes=("testuser/todos#7",), review_decision="APPROVED"
    )
    _enable_resume(scenario_state, monkeypatch, pr)
    worktree = _real_pr_checkout(scenario_state, monkeypatch, pr, todo=True)
    if local_work != "changes on close":
        (worktree / "local.txt").write_text("Unpublished work")
    scenario_state["cleanup_worktree"] = worktree
    if local_work == "an unpublished commit":
        git = scenario_state["git"]
        git("add", "local.txt")
        git("commit", "-qm", "Local work")
    panes = scenario_state["panes"]
    panes.append({"id": 7, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)})

    def close(_session, pane_id):
        assert pane_id == "terminal_7"
        if local_work == "changes on close":
            (worktree / "local.txt").write_text("Unpublished work")
        panes.clear()

    monkeypatch.setattr(launcher_module.zellij, "close_zellij_pane", close)


def _real_pr_checkout(scenario_state, monkeypatch, pr, *, todo=False, behind=False):
    from workdash.git import GitHelper
    from workdash.repo_worktree import (
        ensure_worktree,
        existing_worktree_path,
    )

    session = scenario_state["dashboard_session"]
    worktree = session.config.workdir / ("owner_repo_todo_7" if todo else "owner_repo_1")
    worktree.mkdir(exist_ok=True)
    origin = session.config.workdir / "published"

    def git(*args, cwd=worktree):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()

    git("init", "-q", "-b", "branch")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("commit", "--allow-empty", "-qm", "Initial")
    git("clone", "-q", "--bare", str(worktree), str(origin))
    url = "https://github.com/owner/repo.git"
    git("config", f"url.{origin}.insteadOf", url)
    git("remote", "add", "origin", url)
    git("fetch", "-q", "origin")
    git("branch", "--set-upstream-to=origin/branch")
    pr["head"] = git("rev-parse", "HEAD")
    if todo:
        main = session.config.workdir / "owner_repo"
        git("clone", "-q", str(origin), str(main))
        git("remote", "set-url", "origin", url, cwd=main)
        git("config", f"url.{origin}.insteadOf", url, cwd=main)
        shutil.rmtree(worktree)
        git("checkout", "-q", "--detach", cwd=main)
        git("worktree", "add", "-q", str(worktree), "branch", cwd=main)
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        (session.config.workdir / "owner_repo_1").rmdir()
    if behind:
        publisher = session.config.workdir / "publisher"
        git("clone", "-q", str(origin), str(publisher))
        git(
            "-c",
            "user.name=Publisher",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "Published change",
            cwd=publisher,
        )
        pr["head"] = git("rev-parse", "HEAD", cwd=publisher)
        git("push", "-q", "origin", "branch", cwd=publisher)
    pr["checks"][pr["head"]] = next(iter(pr["checks"].values()))
    monkeypatch.setattr(control_module, "existing_worktree_path", existing_worktree_path)
    monkeypatch.setattr(control_module, "ensure_worktree", ensure_worktree)
    session.git = GitHelper()
    scenario_state["git"] = git
    return worktree


@then("a coding agent is asked to fix the failing checks")
def at_published_head(scenario_state):
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    wait_for(lambda: scenario_state.get("agent_launches"))
    [(cwd, prompt, _, _)] = scenario_state["agent_launches"]
    if "git" in scenario_state:
        git = scenario_state["git"]
        assert git("rev-parse", "HEAD", cwd=cwd) == pr["head"]
        if "new_issue_checkout" in scenario_state:
            checkout, branch = scenario_state["new_issue_checkout"]
            assert Path(cwd) == checkout
            assert git("branch", "--show-current", cwd=cwd) == branch
            assert git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=cwd) == f"origin/{branch}"
    assert "has failing checks: tests" in prompt


@when(
    "another pull request is linked to the issue and the checks pass while the repair agent is still working"
)
def checks_pass_during_repair(scenario_state):
    github = scenario_state["github"]
    repaired = github.pull_requests.pop("owner/repo#9")
    github.add_pull_request("owner/repo#10", closes=("owner/repo#1",))
    github.pull_requests["owner/repo#9"] = repaired
    repaired["checks"][repaired["head"]] = [check_run("tests")]


@then("the pull request stays open while the new coding pane is active, even without edits")
@then("the original pull request stays open without starting review")
def repair_pr_stays_open(scenario_state, monkeypatch):
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    [repair_pane] = scenario_state["panes"]
    load_panes = launcher_module.zellij.load_zellij_panes
    sightings = 0

    def list_panes(name):
        nonlocal sightings
        panes = load_panes(name)
        if repair_pane in panes:
            sightings += 1
        return panes

    with monkeypatch.context() as patch:
        patch.setattr(launcher_module.zellij, "load_zellij_panes", list_panes)
        # Observe repeated polling after CI turns green, not just a single claim check.
        wait_for(
            lambda: sightings >= 3 or scenario_state.get("review_started") or pr["state"] != "OPEN"
        )
    assert pr["state"] == "OPEN" and not scenario_state.get("review_started")
    assert repair_pane in scenario_state["panes"]


@when("the repair agent exits")
def exit_repair(scenario_state):
    scenario_state["panes"].clear()


@then("the other pull request stays open")
@then("the newly linked pull request stays open")
def newly_linked_pr_stays_open(scenario_state):
    assert scenario_state["github"].pull_requests["owner/repo#10"]["state"] == "OPEN"


@when(parsers.parse("the user runs `workdash autodispatch {scope} --automerge`"))
def resume_with_automerge(scope):
    assert main(["autodispatch", scope, "--automerge"]) == 0


@then("`workdash info` shows the issue being reviewed without launching a coding agent")
def resumed_review(scenario_state, capsys):
    wait_for(lambda: scenario_state.get("review_started"))
    capsys.readouterr()
    assert main(["info"]) == 0
    assert "scope=owner/repo#1 stage=reviewing" in capsys.readouterr().out
    assert not scenario_state.get("agent_launches")
    if "git" in scenario_state:
        assert (
            scenario_state["git"]("rev-parse", "HEAD")
            == scenario_state["github"].pull_requests["owner/repo#9"]["head"]
        )


@then(
    "the pull request stays open and a coding agent is asked to reconcile the changes without discarding unrelated edits"
)
@then(
    "a replacement coding agent opens the same checkout with local work intact and is asked to publish PR work and preserve unrelated edits"
)
def cleanup_briefing(scenario_state):
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    wait_for(
        lambda: (
            (
                scenario_state.get("agent_launches")
                and {pane["id"] for pane in scenario_state["panes"]} == {23}
            )
            or pr["state"] == "MERGED"
        )
    )
    assert pr["state"] == "OPEN", "Merged the old head while the worktree was dirty"
    [(cwd, prompt, _, _)] = scenario_state["agent_launches"]
    assert Path(cwd) == scenario_state["cleanup_worktree"]
    assert (Path(cwd) / "local.txt").read_text() == "Unpublished work"
    assert {pane["id"] for pane in scenario_state["panes"]} == {23}
    assert "commit and push" in prompt
    assert "Preserve unrelated user edits" in prompt
    assert "report a blocker" in prompt
    assert "https://github.com/owner/repo/pull/9" in prompt


@when("the agent publishes the local changes and exits")
def publish_unpublished_work(scenario_state):
    git = scenario_state["git"]
    if git("status", "--porcelain"):
        git("add", "local.txt")
        git("commit", "-qm", "Publish")
    git("push", "-q", "origin", "branch")
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    pr["checks"][git("rev-parse", "HEAD")] = pr["checks"][pr["head"]]
    pr["head"] = git("rev-parse", "HEAD")
    scenario_state["panes"].clear()


@when("the user adds a sub-issue and the reconciliation agent discards its changes and exits")
def add_subissue_during_reconciliation(scenario_state):
    scenario_state["github"].add_issue("owner/repo#11", parent="testuser/todos#7")
    worktree = scenario_state["cleanup_worktree"]
    scenario_state["git"]("branch", "issue-11", cwd=worktree.parent / "owner_repo")
    (worktree / "local.txt").unlink()
    scenario_state["panes"].clear()


@then("the sub-issue is dispatched before the pull request can merge")
def subissue_before_merge(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["current_item"] == "owner/repo#ISSUE-11")
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "OPEN"


@given("GitHub lists an older pull request with failing checks after it for the same issue")
def add_later_failing_pr(scenario_state):
    other = scenario_state["github"].add_pull_request(
        "owner/repo#10", closes=("owner/repo#1",), created="2026-01-02T00:00:00Z"
    )
    other["checks"][other["head"]] = [check_run("tests", "FAILURE")]


@when(parsers.parse("the user links an older pull request with failing checks to `{issue}`"))
def link_older_failing_pr(scenario_state, issue):
    github = scenario_state["github"]
    original = github.pull_requests.pop("owner/repo#9")
    other = github.add_pull_request(
        "owner/repo#10", closes=(issue,), created="2026-01-02T00:00:00Z"
    )
    other["checks"][other["head"]] = [check_run("tests", "FAILURE")]
    github.pull_requests["owner/repo#9"] = original


@when("the sub-issue is closed and its coding agent exits")
def close_dispatched_subissue(scenario_state):
    scenario_state["github"].issues["owner/repo#11"]["state"] = "CLOSED"
    scenario_state["panes"].clear()


@then("the pull request waits for its checks without merging")
def waits_for_checks(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "waiting")
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "OPEN"
    assert not scenario_state.get("agent_launches")


@when("the user opens a coding pane with `workdash code owner/repo#PR-9` and the checks pass")
def open_coding_pane_during_checks(scenario_state, capsys):
    capsys.readouterr()
    assert main(["code", "owner/repo#PR-9"]) == 0
    assert "terminal_23" in capsys.readouterr().out
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    pr["checks"][pr["head"]] = [check_run("tests")]


@when("the coding pane exits without changes")
def exit_clean_coding_pane(scenario_state):
    [(checkout, _, _, _)] = scenario_state["agent_launches"]
    assert not scenario_state["git"]("status", "--porcelain", cwd=checkout)
    scenario_state["panes"].clear()


@when("the user adds a sub-issue and the checks pass")
def add_subissue_during_checks(scenario_state):
    github = scenario_state["github"]
    github.add_issue("owner/repo#11", parent="owner/repo#1")
    pr = github.pull_requests["owner/repo#9"]
    pr["checks"][pr["head"]] = [check_run("tests")]


@when("a reviewer requests changes")
def request_changes_while_waiting(scenario_state):
    scenario_state["github"].pull_requests["owner/repo#9"].update(
        review_decision="CHANGES_REQUESTED",
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )


@then("a coding agent is asked to address the review feedback")
@then("a coding agent is asked to address the original pull request's review feedback")
def address_original_review_briefing(scenario_state):
    wait_for(lambda: scenario_state.get("agent_launches"))
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "https://github.com/owner/repo/pull/9" in prompt
    assert "changes requested by reviewer" in prompt


@when("the agent requests re-review and exits")
def request_rereview(scenario_state):
    scenario_state["github"].pull_requests["owner/repo#9"]["review_requests"] = ["reviewer"]
    scenario_state["panes"].clear()


@when("a reviewer requests changes again")
def request_changes_again(scenario_state):
    # The baseline count gates the next briefing assertion on the coming dispatch.
    scenario_state["review_round_baseline"] = len(scenario_state.get("agent_launches", []))
    scenario_state["github"].pull_requests["owner/repo#9"].update(
        review_decision="CHANGES_REQUESTED",
        review_requests=[],
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )


def _latest_review_briefing(scenario_state) -> str:
    session = scenario_state["dashboard_session"]
    baseline = scenario_state.get("review_round_baseline", 0)
    wait_for(
        lambda: (
            len(scenario_state.get("agent_launches", [])) > baseline
            and session.autodispatch_sessions()[0]["stage"] == "developing"
        )
    )
    [(_, prompt, _, _)] = scenario_state["agent_launches"][baseline:]
    return prompt


@then("the latest briefing names no review round")
def latest_briefing_names_no_round(scenario_state):
    prompt = _latest_review_briefing(scenario_state)
    assert "changes requested by reviewer" in prompt
    assert "review round" not in prompt


@then(parsers.parse("the latest briefing says this is review round {number}"))
def latest_briefing_names_round(scenario_state, number):
    prompt = _latest_review_briefing(scenario_state)
    assert f"This is review round {number} for this work item." in prompt
    assert "Consider whether a simpler approach would satisfy the reviewers" in prompt
    assert "Stop and rethink" not in prompt


@then(
    parsers.parse(
        "the review round {number} briefing directs the agent to stop and rethink the design "
        "before making further changes, simplify the implementation, and reduce the risk of bugs"
    )
)
def latest_briefing_directs_agent_to_rethink_design(scenario_state, number):
    prompt = _latest_review_briefing(scenario_state)
    assert f"This is review round {number} for this work item." in prompt
    assert "Stop and rethink the design before making further changes." in prompt
    assert "Simplify the implementation to reduce the risk of bugs" in prompt


@then("the session waits without merging the pull request")
def wait_for_requested_reviewer(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "waiting")
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "OPEN"
    assert (
        len(scenario_state["agent_launches"]) == scenario_state.get("review_round_baseline", 0) + 1
    )


@when("the requested reviewer approves the pull request")
def approve_after_repair(scenario_state):
    scenario_state["github"].pull_requests["owner/repo#9"].update(
        review_decision="APPROVED",
        review_requests=[],
        reviews=[review("reviewer", "APPROVED", created=AFTER_PUSH)],
    )


@when("the review passes")
@when("the Workdash review passes")
def pass_resumed_review(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(
        lambda: (
            scenario_state.get("review_started")
            or session.autodispatch_sessions()[0]["status"] != "running"
        )
    )
    assert scenario_state.get("review_started"), session.autodispatch_sessions()
    scenario_state["finish_review"]()


@then("GitHub shows that pull request as merged")
@then("GitHub shows the original parent pull request as merged")
def resumed_merge(scenario_state):
    wait_for(lambda: scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "MERGED")


@then("the work directory stays empty")
def work_directory_stays_empty(scenario_state):
    assert not list(scenario_state["dashboard_session"].config.workdir.iterdir())


@then("the session finishes without launching an agent or merging the pull request")
def approved_pr_stays_open(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "OPEN"
    assert not scenario_state.get("agent_launches") and not scenario_state.get("review_started")


@then("the checkout stays at its original commit")
def original_checkout_remains(scenario_state):
    git = scenario_state["git"]
    assert git("rev-parse", "HEAD") == scenario_state["original_head"]
    assert not git("status", "--porcelain")


@then("the existing coding pane stays open")
def existing_coding_pane_stays_open(scenario_state):
    assert {pane["id"] for pane in scenario_state["panes"]} == {7}


@when(
    "the user runs `workdash autodispatch owner/repo#ISSUE-1 --automerge` and repair setup is slow"
)
def start_with_slow_repair(scenario_state, monkeypatch, request, capsys):
    session = scenario_state["dashboard_session"]
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    code = session._code

    def slow_code(**kwargs):
        entered.set()
        assert release.wait(5)
        return code(**kwargs)

    def start():
        scenario_state["start_result"] = main(["autodispatch", "owner/repo#ISSUE-1", "--automerge"])
        returned.set()

    monkeypatch.setattr(session, "_code", slow_code)
    thread = threading.Thread(target=start)
    capsys.readouterr()
    thread.start()

    def finish():
        release.set()
        thread.join(5)

    request.addfinalizer(finish)
    scenario_state.update(repair_entered=entered, start_returned=returned, release_repair=release)


@then("the command reports the session has started without waiting for the repair agent to open")
def start_returns_before_repair(scenario_state, capsys):
    assert scenario_state["repair_entered"].wait(2)
    assert scenario_state["start_returned"].wait(2)
    assert scenario_state["start_result"] == 0
    assert ": running " in capsys.readouterr().out
    assert not scenario_state.get("agent_launches")
    scenario_state["release_repair"].set()


@when("the user edits the original checkout before the checks pass")
def edit_during_checks(scenario_state):
    waits_for_checks(scenario_state)
    (scenario_state["cleanup_worktree"] / "local.txt").write_text("Unpublished work")
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    pr["checks"][pr["head"]] = [check_run("tests")]


@when("the user removes the closing link before the checks pass")
def unlink_during_checks(scenario_state):
    waits_for_checks(scenario_state)
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    pr["closes"] = ()
    pr["checks"][pr["head"]] = [check_run("tests")]


@then("the pull request stays open")
def unlinked_pr_stays_open(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "OPEN"


@then("`workdash info` reports why the session could not merge it")
def unlinked_pr_failure(capsys):
    capsys.readouterr()
    assert main(["info"]) == 0
    assert "no longer closes owner/repo#1" in capsys.readouterr().out


@when("the user runs `workdash autodispatch owner/repo#ISSUE-1`")
def resume_without_automerge():
    assert main(["autodispatch", "owner/repo#ISSUE-1"]) == 0


@when("the failing checks pass on rerun and the repair agent exits")
def rerun_checks_and_exit(scenario_state):
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    pr["checks"][pr["head"]] = [check_run("tests")]
    exit_repair(scenario_state)


@then("GitHub shows that pull request as merged without another Workdash review")
def merged_without_review(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "MERGED", (
        session.autodispatch_sessions()
    )
    assert not scenario_state.get("review_started")


@when("the reviewer withdraws approval while the repair agent is still working")
def withdraw_approval_during_repair(scenario_state):
    assert scenario_state["panes"]
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    assert pr["review_decision"] == "APPROVED"
    pr["review_decision"] = None


@then("`workdash info` shows the pull request being reviewed instead of merging")
def review_after_approval_withdrawn(scenario_state, capsys):
    session = scenario_state["dashboard_session"]
    wait_for(
        lambda: (
            scenario_state.get("review_started")
            or session.autodispatch_sessions()[0]["status"] != "running"
        )
    )
    assert scenario_state.get("review_started"), session.autodispatch_sessions()
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "OPEN"
    capsys.readouterr()
    assert main(["info"]) == 0
    assert "scope=owner/repo#1 stage=reviewing" in capsys.readouterr().out


@when("the agent exits leaving the unrelated changes in place")
def leave_local_changes(scenario_state):
    scenario_state["panes"].clear()


@then("the changes remain and `workdash info` reports unpublished work instead of merging")
def unpublished_work_reported(scenario_state, capsys):
    unlinked_pr_stays_open(scenario_state)
    assert (scenario_state["cleanup_worktree"] / "local.txt").read_text() == "Unpublished work"
    capsys.readouterr()
    assert main(["info"]) == 0
    assert "The coding worktree still has unpublished work:" in capsys.readouterr().out


@given(
    parsers.parse("an authored pull request awaiting review is selected and {linked_prs} its issue")
)
def dashboard_linked_prs(dashboard_dispatch, scenario_state, monkeypatch, request, linked_prs):
    resumable_pull_request(
        None, scenario_state, monkeypatch, request, "clean pull request awaiting review"
    )
    if linked_prs == "another pull request also closes":
        github = scenario_state["github"]
        selected = github.pull_requests.pop("owner/repo#9")
        github.add_pull_request("owner/repo#10", closes=("owner/repo#1",))
        github.pull_requests["owner/repo#9"] = selected
    scenario_state["dashboard_item"] = make_work_item(
        item_type=WorkItemType.PR,
        kind=WorkItemKind.AUTHORED_PR,
        number=9,
        url="https://github.com/owner/repo/pull/9",
    )


@then("the session is scoped to the linked issue and reviews the selected pull request")
def dashboard_reviews_selected_pr(scenario_state):
    session = scenario_state["dashboard_session"]
    pass_resumed_review(scenario_state)
    assert session.autodispatch_sessions()[0]["scope"] == "owner/repo#ISSUE-1"
    assert not scenario_state.get("agent_launches")


@given(parsers.parse("the linked issue's checkout is {checkout}"))
def linked_issue_checkout(scenario_state, checkout):
    base = scenario_state["dashboard_session"].config.workdir
    if checkout == "not yet created":
        _prepare_main_clone(scenario_state)
        shutil.rmtree(base / "owner_repo_1")


@then("the review runs in a temporary worktree at the selected pull request's head")
def review_runs_in_temporary_worktree(scenario_state):
    session = scenario_state["dashboard_session"]
    workdir = str(session.config.workdir)
    review_cwd = scenario_state["review_worktree"]
    assert not str(review_cwd).startswith(workdir + os.sep)
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    assert scenario_state["review_head"] == pr["head"]


@then("the linked issue's checkout is left untouched")
def linked_issue_checkout_untouched(scenario_state):
    base = scenario_state["dashboard_session"].config.workdir
    checkout = base / "owner_repo_1"
    git = scenario_state["git"]
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    assert git("branch", "--show-current", cwd=checkout) == "branch"
    assert git("rev-parse", "HEAD", cwd=checkout) == pr["head"]
    assert not git("status", "--porcelain", cwd=checkout)
    assert not (base / "owner_repo_9").exists()


@given("the selected pull request already has a checkout from before the issue was linked")
def existing_pr_checkout(scenario_state):
    main = _prepare_main_clone(scenario_state)
    base = main.parent
    git = scenario_state["git"]
    shutil.rmtree(base / "owner_repo_1")
    git("worktree", "add", "-qb", "branch", str(base / "owner_repo_9"), "origin/branch", cwd=main)


@then("the pull request's checkout is left untouched")
def pr_checkout_untouched(scenario_state):
    base = scenario_state["dashboard_session"].config.workdir
    checkout = base / "owner_repo_9"
    git = scenario_state["git"]
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    assert git("branch", "--show-current", cwd=checkout) == "branch"
    assert git("rev-parse", "HEAD", cwd=checkout) == pr["head"]
    assert not git("status", "--porcelain", cwd=checkout)
    assert not (base / "owner_repo_1").exists()


def _prepare_main_clone(scenario_state):
    base = scenario_state["dashboard_session"].config.workdir
    git = scenario_state["git"]
    main_clone = base / "owner_repo"
    origin = base / "published"
    url = "https://github.com/owner/repo.git"
    git("branch", "main", "branch", cwd=origin)
    git("symbolic-ref", "HEAD", "refs/heads/main", cwd=origin)
    git("clone", "-q", str(origin), str(main_clone), cwd=origin)
    git("remote", "set-url", "origin", url, cwd=main_clone)
    git("config", f"url.{origin}.insteadOf", url, cwd=main_clone)
    return main_clone


@given("the only local checkout is the issue checkout on the other pull request's branch")
def competing_issue_checkout(scenario_state):
    main_clone = _prepare_main_clone(scenario_state)
    base = main_clone.parent
    github = scenario_state["github"]
    git = scenario_state["git"]
    git("push", "-q", "origin", "HEAD:refs/heads/issue-1", cwd=main_clone)
    checkout = base / "owner_repo_1"
    shutil.rmtree(checkout)
    git("worktree", "add", "-qb", "issue-1", str(checkout), "origin/issue-1", cwd=main_clone)
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-qm",
        "Competing PR",
        cwd=checkout,
    )
    git("push", "-q", "origin", "issue-1", cwd=checkout)
    github.pull_requests["owner/repo#10"]["head"] = git("rev-parse", "HEAD", cwd=checkout)
    scenario_state["competing_checkout"] = checkout


@then("the other pull request's checkout stays untouched")
def competing_checkout_untouched(scenario_state):
    git = scenario_state["git"]
    checkout = scenario_state["competing_checkout"]
    pr = scenario_state["github"].pull_requests["owner/repo#10"]
    assert git("branch", "--show-current", cwd=checkout) == "issue-1"
    assert git("rev-parse", "HEAD", cwd=checkout) == pr["head"]
    assert not git("status", "--porcelain", cwd=checkout)
    session = scenario_state["dashboard_session"]
    assert (
        git("rev-parse", "HEAD", cwd=session.config.workdir / "owner_repo_9")
        == (scenario_state["github"].pull_requests["owner/repo#9"]["head"])
    )


@given("a repository contains an authored pull request awaiting review")
def repository_review_pr(dashboard_dispatch, scenario_state, monkeypatch, request):
    resumable_pull_request(
        dashboard_dispatch,
        scenario_state,
        monkeypatch,
        request,
        "clean pull request awaiting review",
    )


@given("a repository contains an authored pull request awaiting review and another needing fixes")
def repository_prs(dashboard_dispatch, scenario_state, monkeypatch):
    github = scenario_state["github"]
    github.add_issue("owner/repo#1")
    github.pull_requests.clear()
    clean = github.add_pull_request("owner/repo#9", closes=("owner/repo#1",))
    _enable_resume(scenario_state, monkeypatch, clean)
    github.add_issue("owner/repo#2")
    pr = github.add_pull_request("owner/repo#10", closes=("owner/repo#2",))
    pr["checks"][pr["head"]] = [check_run("tests", "FAILURE")]
    scenario_state["repository_reviews"] = MagicMock(return_value={"status": "nothing_to_review"})
    monkeypatch.setattr(
        scenario_state["dashboard_session"], "_review", scenario_state["repository_reviews"]
    )


@when("the user starts repository autodispatch with `--automerge`")
def start_repo_automerge():
    assert main(["autodispatch", "owner/repo", "--automerge"]) == 0


@when("the user runs `workdash autodispatch owner/repo` without automerge")
def start_repo_without_automerge():
    start_repo()


@then("the pull request is reviewed and merged when approved")
def repository_review_and_merge(scenario_state, capsys):
    wait_for(lambda: scenario_state.get("review_started"))
    capsys.readouterr()
    assert main(["info"]) == 0
    assert "scope=owner/repo item=owner/repo#1 stage=reviewing" in capsys.readouterr().out
    pass_resumed_review(scenario_state)
    resumed_merge(scenario_state)


@then("the pull request needing fixes is worked on")
def repository_repair(scenario_state, capsys):
    wait_for(lambda: scenario_state.get("agent_launches"))
    capsys.readouterr()
    assert main(["info"]) == 0
    assert "scope=owner/repo item=owner/repo#2 stage=developing" in capsys.readouterr().out
    assert "failing checks" in scenario_state["agent_launches"][0][1]
    assert "https://github.com/owner/repo/pull/10" in scenario_state["agent_launches"][0][1]


@then("the pull request awaiting review is left open")
def repository_review_left_open(scenario_state):
    github = scenario_state["github"]
    session = scenario_state["dashboard_session"]
    session.git.has_unpublished_work.return_value = False
    pr = github.pull_requests["owner/repo#10"]
    pr["checks"][pr["head"]] = [check_run("tests")]
    scenario_state["panes"].clear()
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] != "running")
    assert session.autodispatch_sessions()[0]["status"] == "finished"
    assert github.pull_requests["owner/repo#9"]["state"] == "OPEN"
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "https://github.com/owner/repo/pull/10" in prompt
    for call in scenario_state["repository_reviews"].call_args_list:
        target = call.kwargs["target"]
        if not isinstance(target, str):
            target = f"{target.pr.repo}#PR-{target.pr.number}"
        assert target not in {"owner/repo#PR-9", "owner/repo#ISSUE-1"}


@when("the user presses d, chooses an agent, and enables automerge")
def dashboard_enable_automerge(scenario_state):
    session = scenario_state["dashboard_session"]
    session.work_items = [scenario_state["dashboard_item"]]

    async def interact(app, pilot):
        await pilot.press("d", "1")
        assert any(
            "Enable automerge?" in widget.render().plain for widget in app.screen.query(Static)
        )
        assert not session.autodispatch_sessions()
        await pilot.press("y")
        wait_for(lambda: bool(session.autodispatch_sessions()))

    run_app(work_items=session.work_items, session=session, interactions=interact)


@then("the autodispatch session starts with automerge enabled")
def dashboard_automerge_enabled(scenario_state):
    assert scenario_state["dashboard_session"].autodispatch_sessions()[0]["automerge"]


@given("repository autodispatch is fixing a pull request while another awaits review")
def running_repository_with_review(dashboard_dispatch, scenario_state, monkeypatch):
    repository_prs(dashboard_dispatch, scenario_state, monkeypatch)
    session = scenario_state["dashboard_session"]
    session.git.has_unpublished_work.return_value = False
    reviews = []

    def review_pr(*, target, **kwargs):
        reviews.append(
            target if isinstance(target, str) else f"{target.pr.repo}#PR-{target.pr.number}"
        )
        return {"status": "nothing_to_review"}

    monkeypatch.setattr(session, "_review", review_pr)
    scenario_state["selected_reviews"] = reviews
    session.start_autodispatch(scope="owner/repo")
    wait_for(lambda: bool(scenario_state.get("agent_launches")))
    assert session.autodispatch_sessions()[0]["current_item"] == "owner/repo#ISSUE-2"


@when("the user enables automerge in session progress")
def enable_running_repository_automerge(scenario_state):
    session = scenario_state["dashboard_session"]

    async def interact(app, pilot):
        await pilot.press("shift+tab", "m")
        assert session.autodispatch_sessions()[0]["automerge"]

    run_app(work_items=[], session=session, interactions=interact)


@when("the repair finishes and its pull request is merged")
def finish_repository_repair(scenario_state):
    github = scenario_state["github"]
    github.pull_requests["owner/repo#10"]["state"] = "MERGED"
    github.issues["owner/repo#2"]["state"] = "CLOSED"
    scenario_state["panes"].clear()


@then("the session picks the pull request awaiting review next")
def picks_awaiting_review(scenario_state):
    session = scenario_state["dashboard_session"]
    wait_for(
        lambda: (
            "owner/repo#PR-9" in scenario_state["selected_reviews"]
            or session.autodispatch_sessions()[0]["status"] != "running"
        )
    )
    assert "owner/repo#PR-9" in scenario_state["selected_reviews"], session.autodispatch_sessions()


@given(
    "an approved pull request closes an issue blocking a dependent issue that becomes ready after closure"
)
def repository_merge_with_delayed_issue_closure(dashboard_dispatch, scenario_state, monkeypatch):
    github = scenario_state["github"]
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", blocked_by=("owner/repo#1",))
    github.pull_requests.clear()
    pr = github.add_pull_request("owner/repo#9", closes=("owner/repo#1",))
    pr["review_decision"] = "APPROVED"
    _enable_resume(scenario_state, monkeypatch, pr)
    session = scenario_state["dashboard_session"]
    session.git.has_unpublished_work.return_value = False
    monkeypatch.setattr(
        session.backend.github_client,
        "merge_pull_request",
        lambda repo, number, head: pr.update(state="MERGED"),
    )
    checked = threading.Event()
    open_checks = 0
    branch_issue = session.backend.github_client.branch_issue

    def check_issue(*args, **kwargs):
        nonlocal open_checks
        result = branch_issue(*args, **kwargs)
        if pr["state"] == "MERGED" and result.state == "OPEN":
            open_checks += 1
            if open_checks >= 2:
                checked.set()
        return result

    monkeypatch.setattr(session.backend.github_client, "branch_issue", check_issue)
    scenario_state["merged_issue_checked"] = checked


@then(
    "the pull request is merged but the dependent issue is not started while its blocker remains open before the wait times out"
)
def dependent_issue_waits(scenario_state, capsys):
    assert scenario_state["merged_issue_checked"].wait(2)
    assert scenario_state["github"].pull_requests["owner/repo#9"]["state"] == "MERGED"
    capsys.readouterr()
    assert main(["info"]) == 0
    assert "item=owner/repo#2 stage=developing" not in capsys.readouterr().out


@when("GitHub closes the merged pull request's issue")
def close_merged_issue(scenario_state):
    scenario_state["github"].issues["owner/repo#1"]["state"] = "CLOSED"


@then("`workdash info` shows the dependent issue developing")
def dependent_issue_develops(scenario_state, capsys):
    def developing():
        capsys.readouterr()
        assert main(["info"]) == 0
        return "item=owner/repo#2 stage=developing" in capsys.readouterr().out

    wait_for(developing)


@given("a coding agent launched with autoclose is idle without a linked pull request")
def standalone_blocked_session(scenario_state, work_items, tmp_path, monkeypatch):
    blocked_session(scenario_state, work_items, tmp_path, monkeypatch)
    scenario_state["api_session"]._autodispatch.clear()


@when(
    "the user inspects the supervised pane with `workdash info`",
    target_fixture="standalone_info_output",
)
def standalone_info(capsys):
    capsys.readouterr()
    assert main(["info"]) == 0
    return capsys.readouterr().out


@then(
    "the pane explains the link was missing when blocked, advises against changing an existing pull request's base, and tells the user how to resume"
)
def standalone_blocked_explanation(standalone_info_output):
    assert "when blocked, github reported no linked pull request" in standalone_info_output.lower()
    assert "default branch" in standalone_info_output
    assert "without changing an existing pull request's base" in standalone_info_output
    assert "after resolving" in standalone_info_output.lower()
    assert "interact with the agent pane" in standalone_info_output.lower()


# ----- F-AUTODISPATCH-S059 (TUI): restarting replaces the finished row -----


@given("a finished autodispatch session is visible in dashboard progress")
def finished_session_in_progress(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    session.start_autodispatch(scope="owner/repo#42")
    wait_for(lambda: session.autodispatch_sessions()[0]["status"] == "finished")
    autodispatch_state["old_session_id"] = session.autodispatch_sessions()[0]["id"]
    session.start_autodispatch(scope="owner/other#7")
    wait_for(lambda: len(session.autodispatch_sessions()) == 2)
    # Both rows must render as finished (with their ids) before the dashboard opens.
    wait_for(
        lambda: all(entry["status"] == "finished" for entry in session.autodispatch_sessions())
    )
    autodispatch_state["other_session_id"] = next(
        entry["id"]
        for entry in session.autodispatch_sessions()
        if entry["scope"] == "owner/other#7"
    )


@when("the user starts autodispatch again on the same target from the dashboard")
def restart_dispatch_from_dashboard(autodispatch_state, monkeypatch):
    session = autodispatch_state["session"]
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    item = make_work_item(repo="owner/repo", number=42)
    session.work_items = [item]
    old_id = autodispatch_state["old_session_id"]
    other_id = autodispatch_state["other_session_id"]
    # Disable the live 1s poll so it cannot clear the stale row in place of the
    # dispatch-start refresh under test; the saved original runs once to arrange
    # the initial progress list.
    original_poll = AutodispatchPanel._poll_autodispatch_progress
    monkeypatch.setattr(AutodispatchPanel, "_poll_autodispatch_progress", lambda self: None)

    async def interact(app, pilot):
        panel = app.autodispatch_panel
        progress = app.query_one("#autodispatch-progress", Static)
        # Arrange: one manual poll picks up the finished sessions.
        await original_poll(panel)
        await pilot.pause()
        autodispatch_state["progress_before"] = progress.render().plain
        # Drive the real key flow: d opens agent selection, 1 picks pi, n declines automerge.
        await pilot.press("d", "1", "n")
        # Wait on the rendered list with a deadline, not on server state: the refresh
        # under test assigns the TUI's list after the server already replaced the session.
        for _ in range(250):
            await pilot.pause(0.02)
            if old_id[:20] not in progress.render().plain:
                break
        autodispatch_state["progress_after"] = progress.render().plain
        autodispatch_state["sessions_after"] = [
            entry["id"] for entry in session.autodispatch_sessions()
        ]
        autodispatch_state["new_session_id"] = next(
            entry["id"]
            for entry in session.autodispatch_sessions()
            if entry["id"] not in {old_id, other_id}
        )

    run_app(work_items=[item], session=session, interactions=interact)


@then("the progress list shows only the new session for that target")
def only_new_session_for_target(autodispatch_state):
    before = autodispatch_state["progress_before"]
    after = autodispatch_state["progress_after"]
    old_id = autodispatch_state["old_session_id"]
    new_id = autodispatch_state["new_session_id"]
    sessions_after = autodispatch_state["sessions_after"]
    # The server replaced the old session with the new one.
    assert old_id not in sessions_after
    assert new_id in sessions_after
    # The display no longer shows the old session's row (IDs are truncated in the UI).
    assert old_id[:20] in before
    assert old_id[:20] not in after


@then("a finished session for a different target is still listed")
def other_target_still_listed(autodispatch_state):
    after = autodispatch_state["progress_after"]
    assert autodispatch_state["other_session_id"][:20] in after


# ----- F-AUTODISPATCH-S060..S063: sessions queued behind in-flight work -----


def _open_issue_state(item, **overrides):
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


def _queue_behind_subissue(autodispatch_state, monkeypatch, *, scope, item):
    """Make `scope` report no ready task while a synthetic session works on `item`."""
    from workdash.autodispatch import _AutodispatchSession

    session = autodispatch_state["session"]
    repo, number, _, _ = control_module.parse_item_target(scope)
    child_repo, child_number, _, _ = control_module.parse_item_target(item)
    parent = make_work_item(repo=repo, number=number)
    parent_state = _open_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    child_state = _open_issue_state(make_work_item(repo=child_repo, number=child_number))
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: parent_state)
    session.backend.github_client.resolve_issue_scope.return_value = [parent_state, child_state]
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    blocker = _AutodispatchSession(session, item, None, "pi")
    blocker.status = blocker.Status.RUNNING
    blocker.current_item = item
    session._autodispatch[blocker.id] = blocker
    autodispatch_state["blocker"] = blocker
    autodispatch_state["queued_item_id"] = control_module.format_work_item_id(parent)
    return session


def _queue_clock(monkeypatch):
    clock = SimpleNamespace(now=0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now)
    monkeypatch.setattr("workdash.autodispatch.time", fake_time)
    monkeypatch.setattr("workdash._queue_budget.time", fake_time)
    monkeypatch.setattr("workdash.autodispatch._QUEUED_POLL_SCHEDULE", ((24 * 3600, 0.01),))
    return clock


@given(
    parsers.parse("another autodispatch session is working on `{item}`, a sub-issue of `{scope}`")
)
def session_working_on_subissue(autodispatch_state, monkeypatch, item, scope):
    session = _queue_behind_subissue(autodispatch_state, monkeypatch, scope=scope, item=item)
    autodispatch_state["queue_clock"] = _queue_clock(monkeypatch)
    _install_cli(monkeypatch, session)


@then(parsers.parse("`workdash info` shows the session queued behind `{item}`"))
def info_shows_queued_behind(capsys, item):
    def observed():
        capsys.readouterr()
        assert main(["info"]) == 0
        output = capsys.readouterr().out
        return (
            any(
                line.startswith("Autodispatch ") and " queued " in line
                for line in output.splitlines()
            )
            and f"behind {item}" in output
        )

    wait_for(observed)


@when(parsers.parse("the other session finishes work on `{item}`"))
def finish_in_flight_subissue(autodispatch_state, monkeypatch, item):
    session = autodispatch_state["session"]
    blocker = autodispatch_state["blocker"]
    panes = autodispatch_state["panes"]

    def dispatch(**kwargs):
        pane_number = 100 + len(panes)
        pane = f"terminal_{pane_number}"
        panes.append({"id": pane_number, "title": pane})
        return {
            "status": "launched",
            "item_id": autodispatch_state["queued_item_id"],
            "pane_id": pane,
            "session": "workdash",
        }

    # Install the launching dispatch before retiring the blocker, so a poll
    # either sees the old dispatch next to an active blocker (stays queued) or
    # the new dispatch (launches, skipping the queue branch) — never the old
    # dispatch next to a finished blocker, which would finish the session.
    monkeypatch.setattr(session, "dispatch_once", MagicMock(side_effect=dispatch))
    blocker.status = blocker.Status.FINISHED
    blocker.current_item = None


@then(parsers.parse("`workdash info` shows the session developing `{item}`"))
def info_shows_session_developing(autodispatch_state, capsys, item):
    session = autodispatch_state["session"]
    wait_for(
        lambda: any(
            entry["status"] == "running" and entry["stage"] == "developing"
            for entry in session.autodispatch_sessions()
        )
    )
    capsys.readouterr()
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    scope = control_module.format_short_item_label(item)
    assert f"scope={scope} stage=developing" in output


@when("the session has waited 24 hours without the other session finishing")
def queue_waits_for_a_day(autodispatch_state):
    autodispatch_state["queue_clock"].now += 24 * 3600


@then(parsers.parse("`workdash info` reports that `{scope}` gave up waiting behind `{item}`"))
def info_reports_gave_up_waiting(capsys, scope, item):
    def observed():
        capsys.readouterr()
        assert main(["info"]) == 0
        return f"{scope} gave up waiting behind {item} after 24 hours" in capsys.readouterr().out

    wait_for(observed)


@given(
    "another autodispatch session is working on `owner/repo#ISSUE-2`, "
    "which blocks `owner/repo#ISSUE-1`"
)
def session_working_on_blocker(scenario_state, monkeypatch, request):
    from workdash.autodispatch import _AutodispatchSession

    session = scenario_state["dashboard_session"]
    github = scenario_state["github"]
    github.add_issue("owner/repo#2")
    github.issues["owner/repo#1"]["blocked_by"] = ("owner/repo#2",)
    blocker = _AutodispatchSession(session, "owner/repo#ISSUE-2", None, "pi")
    blocker.status = blocker.Status.RUNNING
    blocker.current_item = blocker.scope
    session._autodispatch[blocker.id] = blocker
    scenario_state["blocker"] = blocker

    checkout = session.config.workdir / "owner_repo_2"
    existing = control_module.existing_worktree_path
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda workdir, item, **kw: checkout if item.number == 2 else existing(workdir, item, **kw),
    )
    scenario_state["panes"].append({"id": 8, "title": "code_owner_repo_2"})
    monkeypatch.setattr(session.autoclose, "is_active", lambda _, pane: pane == "terminal_8")

    scenario_state["queue_clock"] = _queue_clock(monkeypatch)
    cleared = scenario_state["blocker_cleared"] = threading.Event()
    request.addfinalizer(cleared.set)
    find_ready = session.backend.github_client.find_ready_work

    def find_ready_after_clearance(**kwargs):
        if control_module.remaining_queue_time() is not None:
            assert cleared.wait(5)
        return find_ready(**kwargs)

    monkeypatch.setattr(
        session.backend.github_client, "find_ready_work", find_ready_after_clearance
    )


@given(
    parsers.parse(
        "the selected {selection} points to a failing pull request whose clean checkout is behind"
    )
)
def selected_behind_repair(dashboard_dispatch, scenario_state, monkeypatch, request, selection):
    resumable_pull_request(
        dashboard_dispatch,
        scenario_state,
        monkeypatch,
        request,
        "pull request with failing checks and its checkout is behind",
    )
    if selection == "pull request":
        scenario_state["dashboard_item"] = make_work_item(
            item_type=WorkItemType.PR, kind=WorkItemKind.AUTHORED_PR, number=9
        )
    else:
        scenario_state["dashboard_item"] = make_work_item(number=1)
    scenario_state["agent_launch_heads"] = []


@when("another commit is pushed but GitHub still shows the earlier commit with failing checks")
def publish_ahead_of_github(scenario_state):
    git = scenario_state["git"]
    publisher = scenario_state["dashboard_session"].config.workdir / "publisher"
    reported_head = scenario_state["github"].pull_requests["owner/repo#9"]["head"]
    assert git("rev-parse", "HEAD", cwd=publisher) == reported_head
    git(
        "-c",
        "user.name=Publisher",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-qm",
        "Newer published change",
        cwd=publisher,
    )
    git("push", "-q", "origin", "branch", cwd=publisher)
    published_head = git("ls-remote", "origin", "refs/heads/branch", cwd=publisher).split()[0]
    assert published_head == git("rev-parse", "HEAD", cwd=publisher) != reported_head


@then("a coding agent is asked to fix the failing checks and starts from the commit GitHub showed")
def repairs_reported_commit(scenario_state):
    wait_for(lambda: scenario_state.get("agent_launches"))
    [(cwd, prompt, _, _)] = scenario_state["agent_launches"]
    pr = scenario_state["github"].pull_requests["owner/repo#9"]
    assert scenario_state["agent_launch_heads"] == [pr["head"]]
    assert Path(cwd) == scenario_state["dashboard_session"].config.workdir / "owner_repo_1"
    assert "has failing checks: tests" in prompt


@when("the blocking issue closes")
def close_autodispatch_blocker(scenario_state):
    scenario_state["panes"][:] = [p for p in scenario_state["panes"] if p["id"] != 8]
    scenario_state["github"].issues["owner/repo#2"]["state"] = "CLOSED"
    scenario_state["blocker"].stop()
    scenario_state["blocker_cleared"].set()


@when("the blocker clears but the replacement cannot start within 24 hours of queueing")
def replacement_misses_deadline(scenario_state, monkeypatch):
    clock = scenario_state["queue_clock"]
    executor = control_module.agent_execution.executor
    monkeypatch.setattr(executor, "launch", type(executor).launch.__get__(executor))
    monkeypatch.setattr(launcher_module, "_resolve_zellij_binary", lambda: "fake-zellij")
    run = subprocess.run

    def slow_zellij(command, *args, **kwargs):
        if command[0] != "fake-zellij":
            return run(command, *args, **kwargs)
        if command[4] == "new-tab":
            return subprocess.CompletedProcess(command, 0, stdout="1", stderr="")
        assert command[4] == "new-pane", command
        delay = 2
        timeout = kwargs.get("timeout")
        if timeout is not None and timeout < delay:
            clock.now += timeout
            raise subprocess.TimeoutExpired(command, timeout)
        clock.now += delay
        mark_pane_started(command, "10")
        scenario_state["panes"].append({"id": 10, "title": command[command.index("--name") + 1]})
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", slow_zellij)
    clock.now = 24 * 3600 - 1
    close_autodispatch_blocker(scenario_state)


@then("the original coding pane keeps running without a replacement")
def original_pane_kept(capsys):
    capsys.readouterr()
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    coding_panes = [line for line in output.splitlines() if " code_owner_repo_9 " in line]
    assert len(coding_panes) == 1, output
    assert " terminal_7 " in coding_panes[0] and " state=running " in coding_panes[0]


@given("a queued autodispatch session visible in dashboard progress")
def queued_session_in_progress(autodispatch_state):
    from workdash.autodispatch import _AutodispatchSession

    session = autodispatch_state["session"]
    queued = _AutodispatchSession(session, "owner/repo#ISSUE-1", None, "pi")
    queued.status = queued.Status.QUEUED
    queued.stage = "queued"
    queued.queued_behind = "owner/repo#ISSUE-2"
    session._autodispatch[queued.id] = queued


@then("the progress row shows the session queued with its scope and the item it waits behind")
def queued_progress_row(autodispatch_state, scenario_state):
    session = scenario_state.get("dashboard_session", autodispatch_state["session"])

    async def interact(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        await wait_for_ui(lambda: "queued" in progress.render().plain)
        scenario_state["queued_progress"] = progress.render().plain

    run_app(work_items=[], session=session, interactions=interact)
    row = scenario_state["queued_progress"]
    assert "queued" in row
    assert "scope: owner/repo#1" in row
    assert "behind owner/repo#2" in row


@when("the user presses Shift+Tab and s to stop the queued session")
def stop_queued_session(autodispatch_state, scenario_state):
    session = autodispatch_state["session"]

    async def stop(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        assert "queued" in progress.render().plain
        await pilot.press("shift+tab", "s")
        scenario_state["progress_visible"] = app.query_one("#autodispatch-scroll").display

    run_app(work_items=[], session=session, interactions=stop)


@given(
    parsers.parse(
        "another autodispatch session is working on `{item}`, which blocks `{child}`, "
        "a sub-issue of `{scope}`"
    )
)
def session_working_on_descendant_blocker(autodispatch_state, monkeypatch, item, child, scope):
    from workdash.autodispatch import _AutodispatchSession

    session = autodispatch_state["session"]
    repo, number, _, _ = control_module.parse_item_target(scope)
    child_repo, child_number, _, _ = control_module.parse_item_target(child)
    blocker_repo, blocker_number, _, _ = control_module.parse_item_target(item)
    parent = make_work_item(repo=repo, number=number)
    parent_state = _open_issue_state(parent, has_sub_issues=True, has_open_descendants=True)
    child_state = _open_issue_state(
        make_work_item(repo=child_repo, number=child_number), blocked=True
    )
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _: parent_state)
    session.backend.github_client.resolve_issue_scope.return_value = [parent_state, child_state]
    session.backend.github_client.open_issue_blockers.return_value = [
        f"{blocker_repo}#{blocker_number}"
    ]
    monkeypatch.setattr(
        session, "dispatch_once", MagicMock(return_value={"status": "no_ready_task"})
    )
    blocker = _AutodispatchSession(session, item, None, "pi")
    blocker.status = blocker.Status.RUNNING
    blocker.current_item = item
    session._autodispatch[blocker.id] = blocker
    autodispatch_state["blocker"] = blocker
    _install_cli(monkeypatch, session)


# ----- F-AUTODISPATCH-S065: the worked item stays visible while re-checking -----


@given(parsers.parse("an autodispatch session developing `{item}`"))
def session_developing_item(autodispatch_state, monkeypatch, item):
    session = autodispatch_state["session"]
    session.config.workdir = None
    _install_cli(monkeypatch, session)
    session.start_autodispatch(scope="owner/repo")
    wait_for(
        lambda: (
            (entry := session.autodispatch_sessions()[0])["stage"] == "developing"
            and entry["current_item"] == item
        )
    )


@when("the agent pane exits and the next readiness check is slow")
def pane_exits_into_slow_recheck(autodispatch_state, monkeypatch, request):
    session = autodispatch_state["session"]
    entered = threading.Event()
    release = threading.Event()
    request.addfinalizer(release.set)
    autodispatch_state["release_recheck"] = release
    fixture_dispatch = session.dispatch_once

    def slow_dispatch(**kwargs):
        if not entered.is_set():
            # Hold the re-check open so the checking phase is observable.
            entered.set()
            assert release.wait(5)
        return fixture_dispatch(**kwargs)

    monkeypatch.setattr(session, "dispatch_once", slow_dispatch)
    autodispatch_state["panes"].clear()
    assert entered.wait(2)


@then(parsers.parse("`workdash info` shows the session still on `{item}` while checking"))
def info_shows_item_while_checking(autodispatch_state, capsys, item):
    session = autodispatch_state["session"]
    wait_for(lambda: session.autodispatch_sessions()[0]["stage"] == "checking")
    assert session.autodispatch_sessions()[0]["current_item"] == item
    capsys.readouterr()
    assert main(["info"]) == 0
    output = capsys.readouterr().out
    short = control_module.format_short_item_label(item)
    assert f"item={short} stage=checking" in output
    autodispatch_state["release_recheck"].set()


# ----- F-AUTODISPATCH-S067: the progress timer counts seconds in the current iteration -----


@given(
    parsers.parse(
        "an autodispatch session that has worked on `{item}` for two minutes in dashboard progress"
    )
)
def session_worked_two_minutes(autodispatch_state, monkeypatch, item):
    session = autodispatch_state["session"]
    session.config.workdir = None
    clock = {"now": 1000.0}
    # A fake clock makes the two-minute wait instant and deterministic.
    monkeypatch.setattr(
        "workdash.autodispatch.time", SimpleNamespace(monotonic=lambda: clock["now"])
    )
    autodispatch_state["next_item"] = item
    session.start_autodispatch(scope="owner/repo")
    wait_for(
        lambda: (
            (entry := session.autodispatch_sessions()[0])["stage"] == "developing"
            and entry["current_item"] == item
        )
    )
    clock["now"] += 120

    async def interact(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        await wait_for_ui(lambda: "developing" in progress.render().plain)
        assert progress.render().plain.endswith("  1/120s")

    run_app(work_items=[], session=session, interactions=interact)


@when(parsers.parse("the session starts its next iteration on `{item}`"))
def session_starts_next_iteration(autodispatch_state, item):
    session = autodispatch_state["session"]
    autodispatch_state["next_item"] = item
    autodispatch_state["panes"].clear()
    wait_for(
        lambda: (
            (entry := session.autodispatch_sessions()[0])["iteration"] == 2
            and entry["current_item"] == item
            and entry["stage"] == "developing"
        )
    )


@then("dashboard progress shows `2/0s` for that issue")
def progress_timer_restarts(autodispatch_state):
    session = autodispatch_state["session"]
    label = control_module.format_short_item_label(autodispatch_state["next_item"])

    async def interact(app, pilot):
        progress = app.query_one("#autodispatch-progress", Static)
        await wait_for_ui(lambda: label in progress.render().plain)
        assert progress.render().plain.endswith("  2/0s")

    run_app(work_items=[], session=session, interactions=interact)
