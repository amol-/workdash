"""User journeys for sequencing work with native issue prerequisites."""

import shlex

from pytest_bdd import given, parsers, then, when

from .cli_orchestration import _run_workdash
from .ready import _ready_session


@given("issues `owner/repo#44` and `owner/repo#43` are independently ready siblings")
def _ready_siblings(scenario_state, work_items, tmp_path, monkeypatch, capsys):
    _ready_session(scenario_state, work_items, tmp_path, monkeypatch)
    github = scenario_state["github"]
    github.add_issue("owner/repo#42")
    github.add_issue("owner/repo#44", parent="owner/repo#42", body="First draft")
    github.add_issue("owner/repo#43", parent="owner/repo#42", created="2026-01-02T00:00:00Z")
    assert _ready_issues(scenario_state, monkeypatch, capsys) == [
        "owner/repo#ISSUE-44",
        "owner/repo#ISSUE-43",
    ]


@given("the dashboard at `dashboard.lan` does not list the issues to link")
def _unlisted_issues(scenario_state, work_items, tmp_path, monkeypatch):
    _ready_session(scenario_state, work_items, tmp_path, monkeypatch)
    github = scenario_state["github"]
    github.add_issue("owner/repo#44")
    github.add_issue("other/lib#43")


@when(parsers.parse("the user runs `workdash block {args}`"))
def _block(scenario_state, monkeypatch, capsys, args):
    scenario_state["block_argv"] = ["block", *shlex.split(args)]
    _repeat_block(scenario_state, monkeypatch, capsys)


@when("the user repeats the command")
def _repeat_block(scenario_state, monkeypatch, capsys):
    _run_workdash(scenario_state["block_argv"], scenario_state, monkeypatch, capsys)


@then(parsers.parse("the command reports that `{issue}` is blocked by `{blocker}`"))
def _reported(scenario_state, issue, blocker):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert scenario_state["stdout"].strip() == f"{issue} is blocked by {blocker}"


@then("the command reports that the prerequisite already exists")
def _already_exists(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert "already exists" in scenario_state["stdout"]


@then("only `owner/repo#43` remains ready and is selected by dispatch")
def _dispatch_sibling(scenario_state, monkeypatch, capsys):
    issues = scenario_state["github"].issues
    assert issues["owner/repo#44"]["blocked_by"] == ("owner/repo#43",)
    assert issues["owner/repo#43"]["blocked_by"] == ()
    assert issues["owner/repo#44"]["parent"] == issues["owner/repo#43"]["parent"] == "owner/repo#42"
    assert issues["owner/repo#44"]["body"] == "First draft"
    assert len(issues) == 3
    assert _ready_issues(scenario_state, monkeypatch, capsys) == ["owner/repo#ISSUE-43"]
    _run_workdash(["dispatch", "owner/repo"], scenario_state, monkeypatch, capsys)
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert "Status: launched" in scenario_state["stdout"].splitlines()
    assert "Item: owner/repo#ISSUE-43" in scenario_state["stdout"].splitlines()


@when(parsers.parse("`{issue}` closes on GitHub"))
def _close_issue(scenario_state, issue):
    scenario_state["github"].issues[issue]["state"] = "CLOSED"


@then("`owner/repo#44` is ready again")
def _unblocked(scenario_state, monkeypatch, capsys):
    assert _ready_issues(scenario_state, monkeypatch, capsys) == ["owner/repo#ISSUE-44"]


def _ready_issues(scenario_state, monkeypatch, capsys):
    _run_workdash(["ready", "owner/repo"], scenario_state, monkeypatch, capsys)
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    return [row.split()[1] for row in scenario_state["stdout"].splitlines()]
