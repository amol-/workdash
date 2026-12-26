"""Step definitions for autoclose supervision scenarios.

The scenarios drive a real ``WorkdashSession`` and its supervisor with fake
GitHub, Zellij, worktree, and clock boundaries. The CLI journeys also run the
real command against that session without opening a network connection.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pytest_bdd import given, parsers, then, when
from textual.widgets import Static

import workdash.autoclose as autoclose_module
import workdash.control.session as control_module
import workdash.workdash as workdash_module
from gh_work_state_fake import AFTER_PUSH, HEAD_SHA, check_run, review
from workdash.models import WorkItem
from workdash.tui.app import WorkdashApp
from worktree_fake import install_worktree_fake

from .api import _call_api
from .common import install_zellij_agent_fakes, wait_for_ui

# The phrase each instructed action must contain to prove the right work was sent.
INSTRUCTION_PHRASES = {
    "address_review": "has actionable review feedback",
    "fix_ci": "has failing checks: tests",
}


def _install_supervision(
    scenario_state: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fake the boundaries of an autoclosed launch and of the supervisor's own checks."""

    install_zellij_agent_fakes(scenario_state, monkeypatch)
    worktree = tmp_path / "owner_repo_42"
    worktree.mkdir(parents=True, exist_ok=True)
    install_worktree_fake(
        monkeypatch,
        lambda *a, **kw: str(worktree),
    )
    monkeypatch.setattr(
        "workdash.github_client.GitHubClient.fetch_worktree_head",
        lambda self, item: ("pr-branch", item.repo),
    )
    monkeypatch.setattr(
        control_module,
        "GitHelper",
        lambda: SimpleNamespace(
            branch_tracks_repository=lambda *_: True,
            find_worktree_for_branch=lambda *_: None,
            has_unpublished_work=lambda *_: scenario_state.get("unpublished", False),
            pull_ff_only=lambda *_: None,
            repository_matches=lambda *_: True,
        ),
    )
    if "api_session" in scenario_state:
        scenario_state["api_session"].git = control_module.GitHelper()
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *_, **_kwargs: None)
    monkeypatch.setattr(control_module, "get_merge_base", lambda _path, **kwargs: None)
    monkeypatch.setattr(control_module, "prepare_launch_agent_prompt", lambda *a, **k: "PROMPT")

    clock = scenario_state.setdefault("clock", {"now": 0.0})
    panes = scenario_state.setdefault("panes", [])

    def screen(_session: str, _pane_id: str, *, full: bool = False) -> str:
        if not scenario_state.get("screen_keeps_changing"):
            return scenario_state.get("screen", "idle\n")
        counter = scenario_state.get("dumps", 0) + 1
        scenario_state["dumps"] = counter
        return f"output line {counter}\n"

    def send(_session: str, pane_id: str, data: str, *, raw: bool = False) -> None:
        scenario_state.setdefault("sent", []).append((pane_id, data))

    def press_enter(_session: str, pane_id: str) -> None:
        scenario_state.setdefault("submitted", []).append(pane_id)

    def close(_session: str, pane_id: str) -> None:
        scenario_state.setdefault("closed", []).append(pane_id)
        panes[:] = [pane for pane in panes if f"terminal_{pane['id']}" != pane_id]

    monkeypatch.setattr(
        autoclose_module.launcher.zellij,
        "load_zellij_panes",
        lambda _session: [dict(p) for p in panes],
    )
    monkeypatch.setattr(autoclose_module.launcher.zellij, "dump_zellij_pane", screen)
    monkeypatch.setattr(autoclose_module.launcher.zellij, "send_zellij_pane_input", send)
    monkeypatch.setattr(autoclose_module.launcher.zellij, "press_zellij_pane_enter", press_enter)
    monkeypatch.setattr(autoclose_module.launcher.zellij, "close_zellij_pane", close)
    # A fake clock makes minute-by-minute checks instant and deterministic.
    monkeypatch.setattr(autoclose_module, "time", SimpleNamespace(monotonic=lambda: clock["now"]))


def _supervised_coding_pane_without_pull_request(
    scenario_state: dict[str, Any],
    work_items: list[WorkItem],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario_state["github"].add_issue("owner/repo#42")
    _install_supervision(scenario_state, monkeypatch, tmp_path)
    _call_api(
        scenario_state,
        work_items,
        tmp_path,
        "code",
        {"target": "owner/repo#ISSUE-42", "agent": "pi", "autostart": True, "autoclose": True},
    )
    result = scenario_state["api_payload"]["result"]
    assert result["autoclose_enabled"] is True
    scenario_state["supervised_pane_id"] = result["pane_id"]


@when(parsers.parse("pull request `{ref}` develops a failing check `{check}`"))
def _failing_check(ref: str, check: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["github"].pull_requests[ref]["checks"] = {
        HEAD_SHA: [check_run(check, "FAILURE")]
    }


@when(parsers.parse("a reviewer requests changes on pull request `{ref}`"))
def _reviewer_requests_changes(ref: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["github"].pull_requests[ref]["reviews"].append(
        review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)
    )


@when(parsers.parse("pull request `{ref}` becomes ready to merge with all changes published"))
def _pull_request_becomes_ready_to_merge(ref: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["github"].pull_requests[ref]["checks"] = {HEAD_SHA: [check_run("tests")]}


@given(
    parsers.parse(
        "issue `{issue}` has an open pull request `{pull_request}` whose checks are still running"
    )
)
def _issue_has_pull_request(issue: str, pull_request: str, scenario_state: dict[str, Any]) -> None:
    github = scenario_state["github"]
    github.add_issue(issue)
    github.add_pull_request(
        pull_request,
        closes=(issue,),
        checks={HEAD_SHA: [check_run("tests", None, status="IN_PROGRESS")]},
    )


@when(parsers.parse("the user runs `workdash code {item_id} --agent pi --autoclose`"))
def _run_code_with_autoclose(
    item_id: str,
    scenario_state: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_supervision(scenario_state, monkeypatch, tmp_path)
    session = scenario_state["api_session"]

    def request(endpoint, payload):
        assert endpoint == "code"
        return session.code(**payload)

    client = SimpleNamespace(request=request)
    monkeypatch.setattr(workdash_module, "WorkdashControlClient", lambda *_: client)
    assert workdash_module.main(["code", item_id, "--agent", "pi", "--autoclose"]) == 0
    scenario_state["stdout"] = capsys.readouterr().out
    [pane] = scenario_state["panes"]
    scenario_state["supervised_pane_id"] = f"terminal_{pane['id']}"


@then("Workdash reports the new agent pane with autoclose enabled")
def _reports_autoclose_launch(scenario_state: dict[str, Any]) -> None:
    lines = scenario_state["stdout"].splitlines()
    assert "Status: launched" in lines
    assert f"Pane id: {scenario_state['supervised_pane_id']}" in lines
    assert "Autoclose: enabled" in lines


@when("the agent goes idle")
def _agent_goes_idle(scenario_state: dict[str, Any]) -> None:
    for _ in range(10):
        scenario_state["clock"]["now"] += 30
        scenario_state["api_session"].autoclose.poll_once()


@when(parsers.parse("issue `{issue}` gains an open sub-issue `{sub_issue}`"))
def _issue_gains_sub_issue(issue: str, sub_issue: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["github"].add_issue(sub_issue, parent=issue)


@when(parsers.parse("pull request `{ref}` merges while the agent is still producing output"))
def _active_pane_merges(ref: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["screen_keeps_changing"] = True
    supervisor = scenario_state["api_session"].autoclose
    supervisor.poll_once()
    scenario_state["github"].pull_requests[ref].update(
        state="MERGED", merged=datetime.now(UTC).isoformat()
    )
    scenario_state["clock"]["now"] += 30
    supervisor.poll_once()


@then(parsers.parse("the agent receives a message to {task}"))
def _agent_receives_message(task: str, scenario_state: dict[str, Any]) -> None:
    action = {
        "fix the failing checks": "fix_ci",
        "address the review feedback": "address_review",
    }[task]
    pane_id, instruction = scenario_state["sent"][-1]
    assert pane_id == scenario_state["supervised_pane_id"]
    assert INSTRUCTION_PHRASES[action] in instruction
    assert scenario_state["submitted"][-1] == pane_id


@then("the supervised pane is closed")
def _supervised_pane_closed(scenario_state: dict[str, Any]) -> None:
    assert scenario_state.get("closed") == [scenario_state["supervised_pane_id"]]


@then("the agent receives no message")
def _agent_receives_no_message(scenario_state: dict[str, Any]) -> None:
    assert not scenario_state.get("sent")


@when(
    parsers.parse(
        "pull request `{ref}` becomes ready to merge with unpublished work in the checkout"
    )
)
def _ready_with_unpublished(ref: str, scenario_state: dict[str, Any]) -> None:
    _pull_request_becomes_ready_to_merge(ref, scenario_state)
    scenario_state["unpublished"] = True


@then("the agent is asked to resolve the unpublished work safely")
def _asked_to_resolve(scenario_state: dict[str, Any]) -> None:
    pane, instruction = scenario_state["sent"][-1]
    assert pane == scenario_state["supervised_pane_id"]
    assert "unpublished" in instruction.lower()
    assert "preserve" in instruction.lower()
    assert scenario_state["submitted"][-1] == pane
    assert not scenario_state.get("closed")


@when("the agent publishes or safely resolves the work and goes idle")
def _work_resolved(scenario_state: dict[str, Any]) -> None:
    scenario_state["unpublished"] = False
    scenario_state["screen"] = "work resolved"
    _agent_goes_idle(scenario_state)
    _agent_goes_idle(scenario_state)


@when("the agent remains idle despite reminders")
def _agent_remains_idle(scenario_state: dict[str, Any]) -> None:
    for _ in range(4):
        _agent_goes_idle(scenario_state)


async def _wait_for_unpublished_pane(progress: Static, pane_id: str) -> None:
    def pane_is_blocked() -> bool:
        text = progress.render().plain
        return pane_id in text and "blocked" in text and "unpublished work" in text

    await wait_for_ui(pane_is_blocked)


@then("the dashboard reports the pane is blocked by unpublished work")
def _dashboard_reports_unpublished(scenario_state: dict[str, Any]) -> None:
    app = WorkdashApp(session=scenario_state["api_session"])

    async def check_dashboard() -> None:
        async with app.run_test():
            await _wait_for_unpublished_pane(
                app.query_one("#autodispatch-progress", Static),
                scenario_state["supervised_pane_id"],
            )

    asyncio.run(check_dashboard())


@when("the user resolves the unpublished work in another terminal")
def _user_resolves_unpublished(scenario_state: dict[str, Any]) -> None:
    app = WorkdashApp(session=scenario_state["api_session"])

    async def resolve() -> None:
        async with app.run_test():
            progress = app.query_one("#autodispatch-progress", Static)
            pane_id = scenario_state["supervised_pane_id"]
            await _wait_for_unpublished_pane(progress, pane_id)
            scenario_state["unpublished"] = False
            scenario_state["sent_before_cleanup"] = list(scenario_state.get("sent", []))
            _agent_goes_idle(scenario_state)
            await wait_for_ui(lambda: pane_id not in progress.render().plain)
            scenario_state["progress_after_resolution"] = progress.render().plain

    asyncio.run(resolve())


@then("the dashboard no longer reports the blocked pane")
def _dashboard_clears_unpublished(scenario_state: dict[str, Any]) -> None:
    progress = scenario_state["progress_after_resolution"]
    assert scenario_state["supervised_pane_id"] not in progress
    assert "unpublished work" not in progress


@then("the agent receives no further reminders")
def _no_further_reminders(scenario_state: dict[str, Any]) -> None:
    assert scenario_state.get("sent", []) == scenario_state["sent_before_cleanup"]
