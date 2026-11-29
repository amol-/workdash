"""Step definitions for `workdash create` (F-CREATE)."""

from __future__ import annotations

import io
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pytest_bdd import given, parsers, then, when

from .common import ensure_api_session

MARKDOWN_BODY = (
    "## Plan\n\n- first step\n- second step with `code`\n\n```python\nprint('hello')\n```\n"
)
# First issue number the fake GitHub hands out per destination repository.
NEXT_NUMBERS = {"owner/repo": 11, "other/lib": 7, "testuser/todos": 12}


def install_fake_gh_create(scenario_state: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict:
    """Fake the ``gh`` boundary of issue creation and record everything it sees.

    ``scenario_state["create_gh"]`` then holds the recorded gh commands, the known
    GitHub nodes, the created issues, the native sub-issue links, and every GraphQL
    mutation.
    """

    import workdash.github_client as github_client_module

    state: dict[str, Any] = {
        "commands": [],
        "nodes": dict(scenario_state.get("create_nodes", {})),
        "numbers": dict(NEXT_NUMBERS),
        "created": [],
        "closed": [],
        "links": [],
        "mutations": [],
        "fail_add_sub_issue": scenario_state.get("fail_add_sub_issue", False),
    }
    scenario_state["create_gh"] = state

    def fake_run(command, **_kwargs):
        command = list(command)
        state["commands"].append(command)
        if command[:3] == ["gh", "api", "graphql"]:
            query = command[-1]
            if "addSubIssue" in query:
                state["mutations"].append(query)
                if state["fail_add_sub_issue"]:
                    raise subprocess.CalledProcessError(
                        1, command, stderr="GraphQL: Field 'addSubIssue' doesn't exist"
                    )
                parent_id = re.search(r'issueId: "([^"]+)"', query).group(1)
                sub_id = re.search(r'subIssueId: "([^"]+)"', query).group(1)
                parent = next(ref for ref, node in state["nodes"].items() if node[1] == parent_id)
                child = next(ref for ref, node in state["nodes"].items() if node[1] == sub_id)
                state["links"].append((parent, child))
                payload = {"data": {"addSubIssue": {"clientMutationId": "m1"}}}
                return subprocess.CompletedProcess(
                    command, 0, stdout=json.dumps(payload), stderr=""
                )
            match = re.search(
                r'repository\(owner: "([^"]+)", name: "([^"]+)"\) '
                r"\{ issueOrPullRequest\(number: (\d+)\)",
                query,
            )
            assert match is not None, query
            repo, number = f"{match.group(1)}/{match.group(2)}", int(match.group(3))
            ref = f"{repo}#{number}"
            node = state["nodes"].get(ref)
            if node is None:
                message = (
                    f"Could not resolve to an issue or pull request with the number of {number}."
                )
                raise subprocess.CalledProcessError(1, command, stderr=f"GraphQL: {message}")
            typename, node_id = node
            payload = {
                "data": {
                    "repository": {
                        "issueOrPullRequest": {
                            "__typename": typename,
                            "id": node_id,
                            "url": f"https://github.com/{repo}/issues/{number}",
                        }
                    }
                }
            }
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        if command[:3] == ["gh", "label", "create"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if command[:3] == ["gh", "issue", "create"]:
            repo = command[command.index("--repo") + 1]
            number = state["numbers"].get(repo, 11)
            state["numbers"][repo] = number + 1
            url = f"https://github.com/{repo}/issues/{number}"
            state["nodes"][f"{repo}#{number}"] = (
                "Issue",
                f"I_new_{repo.replace('/', '_')}_{number}",
            )
            state["created"].append(
                {
                    "repo": repo,
                    "number": number,
                    "title": command[command.index("--title") + 1],
                    "body": command[command.index("--body") + 1],
                    "url": url,
                    "command": command,
                }
            )
            return subprocess.CompletedProcess(command, 0, stdout=f"{url}\n", stderr="")
        if command[:3] == ["gh", "issue", "close"]:
            state["closed"].append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected gh command in a create test: {command}")

    monkeypatch.setattr(github_client_module.subprocess, "run", fake_run)
    return state


def _gh_state(scenario_state: dict[str, Any]) -> dict[str, Any]:
    return scenario_state["create_gh"]


def _run_create_cli(
    scenario_state: dict[str, Any],
    work_items: list,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    *,
    stdin_text: str | None = None,
) -> None:
    import workdash.workdash as workdash_module

    session = ensure_api_session(scenario_state, work_items, tmp_path)
    if "create_gh" not in scenario_state:
        install_fake_gh_create(scenario_state, monkeypatch)
    requests: list[tuple[str, dict[str, object]]] = []
    scenario_state["create_requests"] = requests

    if not scenario_state.get("no_server"):

        class FakeControlClient:
            def __init__(self, selected_host="127.0.0.1") -> None:
                scenario_state["client_host"] = selected_host
                scenario_state["gh_commands_before_request"] = len(
                    _gh_state(scenario_state)["commands"]
                )

            def request(self, endpoint: str, payload: dict[str, object] | None = None):
                requests.append((endpoint, dict(payload or {})))
                assert endpoint == "create"
                return session.create_issue(**payload)  # type: ignore[arg-type]

        monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)
    if stdin_text is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
    try:
        code = workdash_module.main(argv)
    except SystemExit as error:
        code = error.code
    scenario_state["exit_code"] = code
    captured = capsys.readouterr()
    scenario_state["stdout"] = captured.out
    scenario_state["stderr"] = captured.err


# ----- Given -----


@given(parsers.parse("the user has a body file `{name}` with multiline Markdown content"))
def _body_file_with_markdown(name, scenario_state, tmp_path):
    path = tmp_path / name
    path.write_text(MARKDOWN_BODY, encoding="utf-8")
    scenario_state.setdefault("body_files", {})[name] = str(path)


@given(parsers.parse("the user has a whitespace-only body file `{name}`"))
def _whitespace_body_file(name, scenario_state, tmp_path):
    path = tmp_path / name
    path.write_text("  \n\n\t\n", encoding="utf-8")
    scenario_state.setdefault("body_files", {})[name] = str(path)


@given("the user pipes Markdown content to standard input")
def _piped_markdown(scenario_state):
    scenario_state["stdin_body"] = MARKDOWN_BODY


@given(parsers.parse("GitHub issue `{ref}` exists"))
def _github_issue_exists(ref, scenario_state):
    scenario_state.setdefault("create_nodes", {})[ref] = (
        "Issue",
        f"I_{ref.replace('#', '_').replace('/', '_')}",
    )


@given(parsers.parse("GitHub pull request `{ref}` exists"))
def _github_pull_request_exists(ref, scenario_state):
    scenario_state.setdefault("create_nodes", {})[ref] = (
        "PullRequest",
        f"PR_{ref.replace('#', '_').replace('/', '_')}",
    )


# ----- When -----


@when(
    parsers.re(
        r"the user runs `workdash create (?P<args>[^`]+)`(?P<stdin> reading standard input)?"
    )
)
def _run_create(args, stdin, scenario_state, work_items, tmp_path, monkeypatch, capsys):
    argv = ["create", *shlex.split(args)]
    body_files = scenario_state.get("body_files", {})
    for index, token in enumerate(argv):
        if token == "--body-file" and argv[index + 1] in body_files:
            argv[index + 1] = body_files[argv[index + 1]]
    _run_create_cli(
        scenario_state,
        work_items,
        tmp_path,
        monkeypatch,
        capsys,
        argv,
        stdin_text=scenario_state.get("stdin_body") if stdin else None,
    )


@when(parsers.parse("the user creates `{first}` and `{second}` as children of `{parent}`"))
def _create_two_children(
    first, second, parent, scenario_state, work_items, tmp_path, monkeypatch, capsys
):
    body = scenario_state["body_files"]["task.md"]
    for _ in (first, second):
        _run_create_cli(
            scenario_state,
            work_items,
            tmp_path,
            monkeypatch,
            capsys,
            [
                "create",
                parent,
                "--repo",
                "owner/repo",
                "--title",
                "Child task",
                "--body-file",
                body,
            ],
        )
        capsys.readouterr()


# ----- Then -----


@then("the command is rejected before contacting the server")
def _rejected_before_server(scenario_state):
    assert scenario_state["exit_code"] == 2
    assert scenario_state.get("create_requests", []) == []
    assert _gh_state(scenario_state)["commands"] == []


@then(
    parsers.parse(
        'the server creates issue #{number:d} in `{repo}` titled "{title}" with no parent'
    )
)
def _server_created_root(number, repo, title, scenario_state):
    state = _gh_state(scenario_state)
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [created] = [c for c in state["created"] if c["repo"] == repo]
    assert created["number"] == number
    assert created["title"] == title
    assert state["links"] == []
    payload = scenario_state["create_requests"][0][1]
    assert payload["parent"] == "none"
    assert payload["repo"] == repo


@then(parsers.parse('the server creates issue #{number:d} in `{repo}` titled "{title}"'))
def _server_created(number, repo, title, scenario_state):
    state = _gh_state(scenario_state)
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [created] = [c for c in state["created"] if c["repo"] == repo]
    assert created["number"] == number
    assert created["title"] == title


@then("the command reports the new item ID and issue URL")
def _reports_item_id_and_url(scenario_state):
    state = _gh_state(scenario_state)
    [created] = state["created"]
    assert f"{created['repo']}#ISSUE-{created['number']}" in scenario_state["stdout"]
    assert created["url"] in scenario_state["stdout"]


@then("the issue body preserves the Markdown content exactly")
def _body_preserved(scenario_state):
    [created] = _gh_state(scenario_state)["created"]
    assert created["body"] == MARKDOWN_BODY


@then("the issue body is the piped Markdown content exactly")
def _piped_body_preserved(scenario_state):
    [created] = _gh_state(scenario_state)["created"]
    assert created["body"] == scenario_state["stdin_body"] == MARKDOWN_BODY


@then(parsers.parse("GitHub links `{child}` as a native sub-issue of `{parent}`"))
def _linked_as_sub_issue(child, parent, scenario_state):
    assert (parent, child) in _gh_state(scenario_state)["links"]


@then(parsers.parse("the command reports parent `{parent}`"))
def _reports_parent(parent, scenario_state):
    assert f"Parent: {parent}" in scenario_state["stdout"]


@then("the command reports that the parent is not an issue")
def _parent_not_an_issue(scenario_state):
    assert scenario_state["exit_code"] == 1
    assert "not a GitHub issue" in scenario_state["stderr"]


@then("the command reports that the parent does not exist")
def _parent_missing(scenario_state):
    assert scenario_state["exit_code"] == 1
    assert "does not exist" in scenario_state["stderr"]


@then("no issue is created on GitHub")
def _no_issue_created(scenario_state):
    assert _gh_state(scenario_state)["created"] == []


@then("the command is rejected and no issue is created on GitHub")
def _rejected_no_issue(scenario_state):
    assert scenario_state["exit_code"] == 1
    assert _gh_state(scenario_state)["created"] == []


@then(parsers.parse("the command contacts the server at `{host}`"))
def _contacts_host(host, scenario_state):
    assert scenario_state["client_host"] == host
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]


@then("the CLI issues no local `gh` command")
def _cli_issues_no_gh(scenario_state):
    # The CLI reads the body file itself; every gh command runs server-side,
    # after the client request started.
    assert scenario_state["gh_commands_before_request"] == 0
    payload = scenario_state["create_requests"][0][1]
    assert payload["body"] == MARKDOWN_BODY


@then(parsers.parse("the server creates the issue in the configured todo repository `{repo}`"))
def _created_in_todo_repo(repo, scenario_state):
    state = _gh_state(scenario_state)
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [created] = state["created"]
    assert created["repo"] == repo
    payload = scenario_state["create_requests"][0][1]
    assert payload["repo"] == "todo"


@then(parsers.parse("the todo issue is labeled `{label}` and self-assigned"))
def _todo_conventions(label, scenario_state):
    state = _gh_state(scenario_state)
    [created] = state["created"]
    command = created["command"]
    assert command[command.index("--label") + 1] == label
    assert command[command.index("--assignee") + 1] == "@me"
    assert any(cmd[:3] == ["gh", "label", "create"] for cmd in state["commands"])


@then(parsers.parse("GitHub links it as a sub-issue of `{parent}`"))
def _todo_linked(parent, scenario_state):
    state = _gh_state(scenario_state)
    [created] = state["created"]
    assert (parent, f"{created['repo']}#{created['number']}") in state["links"]


@then(parsers.parse("both are native sub-issues of `{parent}`"))
def _both_sub_issues(parent, scenario_state):
    links = _gh_state(scenario_state)["links"]
    assert ("owner/repo#23", "owner/repo#11") in links
    assert ("owner/repo#23", "owner/repo#12") in links


@then(parsers.parse("GitHub records no blocker between `{first}` and `{second}`"))
def _no_blockers(first, second, scenario_state):
    mutations = _gh_state(scenario_state)["mutations"]
    assert mutations and all("addSubIssue" in mutation for mutation in mutations)


@then("the command prints the created issue as JSON with id, repo, number, title, url, and parent")
def _json_output(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    result = json.loads(scenario_state["stdout"])
    [created] = _gh_state(scenario_state)["created"]
    assert result == {
        "id": f"{created['repo']}#ISSUE-{created['number']}",
        "repo": created["repo"],
        "number": created["number"],
        "title": created["title"],
        "url": created["url"],
        "parent": None,
    }
