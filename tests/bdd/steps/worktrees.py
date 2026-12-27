"""Dashboard worktree journeys and the legacy Git fake used by todo and analysis."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from io import StringIO
from pathlib import Path
from threading import Event
from typing import Any
from wsgiref.simple_server import make_server

import pytest
from pytest_bdd import given, parsers, then, when
from textual.widgets import Static

from gh_work_state_fake import AFTER_PUSH, comment, install_fake_github, thread
from workdash import workdash as cli
from workdash.backend import WorkdashBackend
from workdash.control.httpserver.app import make_control_app
from workdash.control.session import WorkdashSession, format_work_item_id
from workdash.models import WorkItemKind, WorkItemType
from workdash.tui.app import CodeDialog
from workdash.tui.dialogs import YesNoDialog
from zellij_pane_launch import mark_pane_started

from .common import (
    install_zellij_agent_fakes,
    make_valid_config,
    make_work_item,
    modal_screen_names,
    run_app,
)


def _install_fake_git(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    *,
    workdir: Path,
    existing_worktrees: dict[str, str] | None = None,
) -> None:
    """Patch ``subprocess.run`` with a recorder that simulates git/gh.

    :param dict existing_worktrees: Optional mapping of repo directory name
        to the branch it is currently on — used to simulate an existing
        worktree being discovered by ``git worktree list``.
    """

    recorded: list[list[str]] = []
    cloned_repositories: dict[Path, str] = {}
    target_source = scenario_state.get("target_source", {})
    source_repository = scenario_state["todo_item"].todo_target if target_source else None
    existing = existing_worktrees or {}

    def _porcelain() -> str:
        parts: list[str] = []
        for directory, branch in existing.items():
            parts.append(
                f"worktree {workdir / directory}\nHEAD abc123\nbranch refs/heads/{branch}\n\n"
            )
        return "".join(parts)

    def fake_run(*args, **kwargs):
        cmd = args[0]
        recorded.append(list(cmd))
        if cmd[:3] == ["gh", "issue", "develop"]:
            raise subprocess.CalledProcessError(1, cmd)
        if cmd[:3] == ["gh", "repo", "clone"] or cmd[:2] == ["git", "clone"]:
            repo, target = cmd[3:5] if cmd[0] == "gh" else cmd[-2:]
            cloned_repositories[Path(target)] = repo
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"]), stderr="")
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            origin = scenario_state.get("origin_url") or (
                scenario_state["todo_item"].todo_target
                if "todo_item" in scenario_state
                else "https://github.com/owner/repo.git"
            )
            if ":" not in origin:
                origin = f"https://github.com/{origin}.git"
            return subprocess.CompletedProcess(cmd, 0, stdout=origin, stderr="")
        if cmd == ["git", "ls-remote", "--symref", "origin", "HEAD"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="ref: refs/heads/main\tHEAD\nabc123\tHEAD\n", stderr=""
            )
        if cmd[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="")
        if cmd[:4] == ["git", "-c", "fetch.hideRefs=worktrees/", "fetch"] or cmd[:4] == [
            "git",
            "remote",
            "set-head",
            "origin",
        ]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(cmd, 0, stdout="abc123\nabc123\n", stderr="")
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd[:2] == ["git", "show-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:3] == ["git", "worktree", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=_porcelain(), stderr="")
        if cmd[:3] == ["git", "worktree", "add"]:
            wt_path = Path(cmd[4] if "--detach" in cmd else cmd[3])
            wt_path.mkdir(parents=True, exist_ok=True)
            if source_repository is not None and (
                cloned_repositories.get(kwargs["cwd"]) == source_repository
            ):
                for name, content in target_source.items():
                    source = wt_path / name
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_text(content)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["git", "worktree", "remove"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:6] == [
            "git",
            "-c",
            "fetch.pruneTags=false",
            "-c",
            "fetch.hideRefs=worktrees/",
            "pull",
        ]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command in worktree scenario: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    scenario_state["_recorded_git_calls"] = recorded


_ISSUE_BODY = "Keep the existing keyboard shortcuts."
_DEFAULT_CODE = "current project code\n"
_PR_CODE = "proposed project code\n"
_LOCAL_EDIT = "my draft notes\n"
_REMOTE_EDIT = "new project code from upstream\n"


@pytest.fixture
def worktree_remote(tmp_path, monkeypatch, scenario_state):
    """Use a local Git origin; only the GitHub and Zellij boundaries are simulated."""
    remote = tmp_path / "remote"
    url = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{remote}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    _git(tmp_path, "init", "-b", "main", str(remote))
    _git(remote, "config", "user.name", "Test User")
    _git(remote, "config", "user.email", "test@example.com")
    (remote / "source.py").write_text(_DEFAULT_CODE)
    (remote / "notes.txt").write_text("initial notes\n")
    _git(remote, "add", ".")
    _git(remote, "commit", "-m", "Default branch code")

    install_zellij_agent_fakes(scenario_state, monkeypatch)
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/zellij" if name == "zellij" else None
    )
    monkeypatch.setenv("SHELL", "/bin/sh")
    run = subprocess.run

    def external_command(command, **kwargs):
        match command[:3]:
            case ["gh", "api", "repos/owner/repo"]:
                payload = json.dumps({"default_branch": _git(remote, "branch", "--show-current")})
            case ["gh", "repo", "clone"]:
                assert command[3] in {"owner/repo", "contributor/repo"}
                assert command[5:] == ["--no-upstream", "--", "--origin", "origin"]
                return run(
                    [
                        "git",
                        "clone",
                        *command[7:],
                        f"https://github.com/{command[3]}.git",
                        command[4],
                    ],
                    **kwargs,
                )
            case ["gh", "issue", "develop"]:
                _, _, _, _, _, repo, _, branch = command
                assert repo == "owner/repo"
                _git(remote, "branch", branch, _git(remote, "branch", "--show-current"))
                payload = ""
            case ["gh", "issue", "view"]:
                item = scenario_state["dashboard_item"]
                assert command[3:6] == [str(item.number), "--repo", item.repo]
                payload = json.dumps(
                    dict(number=item.number, title=item.title, url=item.url, body=_ISSUE_BODY)
                )
            case ["gh", "pr", "view"]:
                assert command[4:6] == ["--repo", scenario_state["dashboard_item"].repo]
                if "headRepositoryOwner" in command[-1]:
                    if scenario_state.get("github_unavailable"):
                        return subprocess.CompletedProcess(command, 1, "", "GitHub unavailable")
                    if fork_branches := scenario_state.get("fork_pr_branches"):
                        branch, owner = fork_branches[int(command[3])], "contributor"
                    else:
                        assert command[3] == "73"
                        branch, owner = scenario_state["pr_branch"], "owner"
                    payload = json.dumps(
                        dict(
                            headRefName=branch,
                            headRepository={"name": "repo"},
                            headRepositoryOwner={"login": owner},
                        )
                    )
                else:
                    payload = json.dumps({"body": "Proposed keyboard shortcut changes."})
            case ["gh", "api", "graphql"] if "closedByPullRequestsReferences" in command[4]:
                connection = {"nodes": [], "pageInfo": {"hasNextPage": False}}
                issue = {"closedByPullRequestsReferences": connection}
                payload = json.dumps({"data": {"repository": {"issue": issue}}})
            case ["gh", "api", "graphql"] if command[4].startswith("query={ p0:"):
                pull_request = {"closingIssuesReferences": {"nodes": []}}
                payload = json.dumps({"data": {"p0": {"pullRequest": pull_request}}})
            case ["gh", "api", "graphql"] if "reviewThreads" in command[4]:
                discussion = {
                    "closingIssuesReferences": {"nodes": []},
                    "reviewThreads": {"nodes": []},
                }
                payload = json.dumps({"data": {"repository": {"pullRequest": discussion}}})
            case _ if Path(command[0]).name == "zellij" and "new-tab" in command:
                name = next(
                    arg.removeprefix("--name=") for arg in command if arg.startswith("--name=")
                )
                scenario_state.setdefault("zellij_tabs", []).append(name)
                payload = "2"
            case _ if Path(command[0]).name == "zellij":
                assert "new-pane" in command, command
                cwd = command[command.index("--cwd") + 1]
                scenario_state["terminal_cwd"] = Path(cwd)
                panes = scenario_state["panes"]
                pane_id = 22 + len(panes)
                panes.append(
                    {"id": pane_id, "title": f"terminal_{Path(cwd).name}", "pane_cwd": cwd}
                )
                mark_pane_started(command, str(pane_id))
                payload = ""
            case _:
                assert command[0] == "git", command
                return run(command, **kwargs)
        return subprocess.CompletedProcess(command, 0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", external_command)
    return remote


@given("an issue is selected for a repository I have not cloned")
def _select_new_issue(scenario_state, worktree_remote):
    scenario_state["dashboard_item"] = make_work_item(number=42, title="Keyboard shortcuts")


@given("issues #42 and #43 from the same repository are on the dashboard")
def _two_dashboard_issues(scenario_state, worktree_remote):
    _select_new_issue(scenario_state, worktree_remote)
    scenario_state["other_item"] = make_work_item(number=43, title="Improve help text")


@given("pull requests #42 and #43 target a base branch in their own fork")
def _two_fork_pull_requests(scenario_state, worktree_remote, tmp_path, monkeypatch):
    fork = tmp_path / "fork"
    _git(tmp_path, "clone", str(worktree_remote), str(fork))
    _git(fork, "config", "user.name", "Contributor")
    _git(fork, "config", "user.email", "contributor@example.com")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "https://github.com/contributor/repo.git")
    scenario_state["fork_pr_branches"] = {42: "shortcuts", 43: "help-text"}
    for number, branch in scenario_state["fork_pr_branches"].items():
        _git(fork, "switch", "-c", branch, "main")
        (fork / "source.py").write_text(f"Proposed changes for #{number}\n")
        _git(fork, "commit", "-am", f"Proposed changes for #{number}")
        key = "dashboard_item" if number == 42 else "other_item"
        scenario_state[key] = make_work_item(
            number=number,
            title=branch,
            item_type=WorkItemType.PR,
            kind=WorkItemKind.TRACKED_PR,
            repo="contributor/repo",
        )


@given("a pull request by another author is selected")
def _select_pr_for_review(scenario_state, worktree_remote):
    scenario_state["pr_branch"] = "contribution"
    _git(worktree_remote, "switch", "-c", "contribution")
    (worktree_remote / "source.py").write_text(_PR_CODE)
    _git(worktree_remote, "commit", "-am", "Proposed changes")
    _git(worktree_remote, "switch", "main")
    scenario_state["dashboard_item"] = make_work_item(
        number=73, item_type=WorkItemType.PR, kind=WorkItemKind.TRACKED_PR
    )


@given("my own pull request is selected on the dashboard")
def _select_authored_pr(scenario_state, worktree_remote):
    _select_pr_for_review(scenario_state, worktree_remote)
    scenario_state["dashboard_item"] = replace(
        scenario_state["dashboard_item"], kind=WorkItemKind.AUTHORED_PR
    )


@given("my selected issue has a running coding agent")
def _start_agent(scenario_state, worktree_remote, tmp_path, monkeypatch):
    _select_new_issue(scenario_state, worktree_remote)
    _launch_from_code_menu("1", "n", scenario_state, tmp_path, monkeypatch)
    assert len(scenario_state["agent_launches"]) == 1
    [pane] = scenario_state["panes"]
    scenario_state["running_agent"] = f"terminal_{pane['id']}"
    scenario_state["agent_launches"].clear()


@given("I started work from an issue and left local changes in its checkout")
@given("I closed the terminal for an issue after making local edits")
def _leave_issue_work(scenario_state, worktree_remote, tmp_path, monkeypatch):
    _select_new_issue(scenario_state, worktree_remote)
    _open_from_code_menu("t", scenario_state, tmp_path, monkeypatch)
    checkout = scenario_state.pop("terminal_cwd")
    (checkout / "notes.txt").write_text(_LOCAL_EDIT)
    scenario_state["original_checkout"] = checkout
    scenario_state["panes"].clear()  # The user has exited the previous shell.


@given("I closed the terminal for an issue whose branch follows another local branch")
def _leave_issue_tracking_local_branch(scenario_state, worktree_remote, tmp_path, monkeypatch):
    _select_new_issue(scenario_state, worktree_remote)
    _open_from_code_menu("t", scenario_state, tmp_path, monkeypatch)
    checkout = scenario_state.pop("terminal_cwd")
    _git(checkout, "branch", "team-base")
    _git(checkout, "branch", "--set-upstream-to=team-base", "issue-42")
    scenario_state["original_checkout"] = checkout
    scenario_state["panes"].clear()


@given("the upstream branch has a new commit")
def _advance_local_branch(scenario_state, tmp_path):
    checkout = scenario_state["original_checkout"]
    base = tmp_path / "team-checkout"
    _git(checkout, "worktree", "add", str(base), "team-base")
    (base / "source.py").write_text(_REMOTE_EDIT)
    _git(
        base,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-am",
        "Update team base",
    )
    scenario_state["upstream_head"] = _git(base, "rev-parse", "HEAD")


@given("my authored pull request closes the issue and has review feedback")
def _add_linked_pr_feedback(scenario_state, monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42", body=_ISSUE_BODY)
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#42",),
        threads=[
            thread(comment("reviewer", created=AFTER_PUSH) | {"body": "Add a regression test"})
            | {"path": "src/app.py", "line": 7}
        ],
    )


@given("my same-repository pull request from that branch now replaces the issue on the dashboard")
def _authored_pr_replaces_issue(scenario_state, worktree_remote):
    issue = scenario_state["dashboard_item"]
    branch = _git(scenario_state["original_checkout"], "branch", "--show-current")
    scenario_state["pr_branch"] = branch
    _git(worktree_remote, "switch", branch)
    (worktree_remote / "source.py").write_text(_PR_CODE)
    _git(worktree_remote, "commit", "-am", "First implementation")
    _git(worktree_remote, "switch", "main")
    pr = make_work_item(number=73, item_type=WorkItemType.PR, kind=WorkItemKind.AUTHORED_PR)
    pr.closing_issue_numbers = (issue.number,)
    # The dashboard already loaded the PR metadata before GitHub went offline.
    pr.is_cross_repository = False
    scenario_state["dashboard_item"] = pr


@given("GitHub is temporarily unavailable")
def _github_unavailable(scenario_state):
    scenario_state["github_unavailable"] = True


@given("a new commit is available on its branch that does not conflict with my edits")
def _publish_new_code(worktree_remote):
    _git(worktree_remote, "switch", "issue-42")
    (worktree_remote / "source.py").write_text(_REMOTE_EDIT)
    _git(worktree_remote, "commit", "-am", "Upstream changes")
    _git(worktree_remote, "switch", "main")


@when(parsers.parse('I press "c" and choose "{choice}" from the code menu'))
def _open_from_code_menu(choice, scenario_state, tmp_path, monkeypatch):
    _launch_from_code_menu(choice, None, scenario_state, tmp_path, monkeypatch)


@when('I press "c" to return to the running agent')
def _focus_running_agent(scenario_state, tmp_path, monkeypatch):
    item = scenario_state["dashboard_item"]
    config, session = _make_session(item, tmp_path, monkeypatch)

    async def interactions(app, pilot):
        footer = app.query_one("#status-footer", Static)
        await pilot.press("c")
        async with asyncio.timeout(5):
            while not (status := footer.render().plain).startswith("Focused"):
                assert not set(modal_screen_names(app)) & {"CodeDialog", "YesNoDialog"}
                await asyncio.sleep(0.01)
        assert not modal_screen_names(app)
        scenario_state["worktree_status"] = status

    def unexpected_launch(item, tool, autostart=False):
        pytest.fail(f"Unexpected launch of {tool} for {item}")

    run_app(
        config=config,
        work_items=[item],
        session=session,
        interactions=interactions,
        launch_callback=unexpected_launch,
        focus_callback=scenario_state.setdefault("focused_panes", []).append,
    )


@when(parsers.parse('I press "c", choose "{choice}" from the code menu, and decline autostart'))
def _open_from_code_menu_decline(choice, scenario_state, tmp_path, monkeypatch):
    _launch_from_code_menu(choice, "n", scenario_state, tmp_path, monkeypatch)


@when(parsers.parse('I press "c", choose "{choice}" from the code menu, and accept autostart'))
def _open_from_code_menu_accept(choice, scenario_state, tmp_path, monkeypatch):
    _launch_from_code_menu(choice, "y", scenario_state, tmp_path, monkeypatch)


@when(
    parsers.parse(
        'I press "c", choose "{choice}" from the code menu, and back out of the autostart prompt'
    )
)
def _back_out_of_autostart_prompt(choice, scenario_state):
    launches: list[tuple[str, bool]] = []

    async def interactions(app, pilot):
        await pilot.press("c", choice)
        assert isinstance(app.screen, YesNoDialog)
        await pilot.press("escape")
        scenario_state["backed_out_of_autostart"] = not modal_screen_names(app)

    run_app(
        work_items=[scenario_state["dashboard_item"]],
        launch_callback=lambda item, agent, autostart=False: (
            launches.append((agent, autostart)) or {"status": "launched"}
        ),
        interactions=interactions,
    )
    scenario_state["autostart_launches"] = launches


@when(
    parsers.parse(
        "`workdash terminal {target}` is waiting for its checkout and I use the code menu to "
        "open terminals for #43 and then #42"
    )
)
@when(
    parsers.parse(
        '`workdash terminal {target}` is waiting for its checkout and I press "c" then "t" on #43'
    )
)
def _open_terminals_during_checkout(target, scenario_state, tmp_path, monkeypatch):
    first = scenario_state["dashboard_item"]
    second = scenario_state["other_item"]
    reopen_first = first.item_type == WorkItemType.ISSUE
    first_branch = "issue-42" if reopen_first else scenario_state["fork_pr_branches"][42]
    items = [first, second]
    config, session = _make_session(first, tmp_path, monkeypatch)
    session.work_items = items
    preparing, release, dashboard_requested = Event(), Event(), Event()
    output = StringIO()
    monkeypatch.setattr(cli, "print", partial(print, file=output), raising=False)
    run = subprocess.run

    def slow_checkout(command, **kwargs):
        result = run(command, **kwargs)
        if command[:3] == ["git", "worktree", "add"] and command[-1] == first_branch:
            preparing.set()
            assert release.wait(10), "checkout was not released"
        return result

    monkeypatch.setattr(subprocess, "run", slow_checkout)

    def open_dashboard_terminal(item):
        if item.number == first.number:
            dashboard_requested.set()
        result = session.terminal(target=format_work_item_id(item))
        scenario_state[f"dashboard_checkout_{item.number}"] = Path(result["cwd"])
        return result

    async def interactions(app, pilot):
        footer = app.query_one("#status-footer", Static)

        async def open_terminal(direction, item):
            status = f"Opened terminal for {item.item_type.value} {item.repo}#{item.number}."
            async with asyncio.timeout(5):
                await pilot.press(direction, "c", "t")
                while footer.render().plain != status:
                    assert not footer.render().plain.startswith("Terminal failed"), (
                        footer.render().plain
                    )
                    await asyncio.sleep(0.01)

        command = asyncio.create_task(
            asyncio.to_thread(cli.main, ["terminal", target, "--host", host])
        )
        try:
            assert await asyncio.to_thread(preparing.wait, 5), "CLI never began preparing #42"
            await open_terminal("down", second)
            scenario_state["command_still_waiting"] = not command.done()

            if reopen_first:
                same_issue = asyncio.create_task(open_terminal("up", first))
                assert await asyncio.to_thread(dashboard_requested.wait, 5), (
                    "dashboard never requested #42"
                )
                done, _ = await asyncio.wait({same_issue}, timeout=0.2)
                assert not done, "dashboard did not wait for issue #42's checkout"
        finally:
            release.set()
        if reopen_first:
            await same_issue
        assert await asyncio.wait_for(command, 5) == 0

    with make_server("127.0.0.1", 0, make_control_app(session)) as server:
        host = f"127.0.0.1:{server.server_port}"
        with ThreadPoolExecutor(max_workers=1) as pool:
            serving = pool.submit(server.serve_forever)
            try:
                run_app(
                    config=config,
                    work_items=items,
                    session=session,
                    interactions=interactions,
                    terminal_callback=open_dashboard_terminal,
                )
            finally:
                server.shutdown()
                serving.result(timeout=5)
    scenario_state["terminal_command_output"] = output.getvalue()


@then("the terminal for #43 opens before the command for #42 finishes")
def _other_terminal_opens_first(scenario_state):
    assert scenario_state["command_still_waiting"]
    checkout = scenario_state["dashboard_checkout_43"]
    if scenario_state["other_item"].item_type == WorkItemType.PR:
        assert (checkout / "source.py").read_text() == "Proposed changes for #43\n"
    else:
        assert _git(checkout, "branch", "--show-current") == "issue-43"


@then("the dashboard terminal and the command for #42 both open in the same ready checkout")
def _terminal_requests_share_ready_checkout(scenario_state):
    checkout = scenario_state["dashboard_checkout_42"]
    assert f"Cwd: {checkout}" in scenario_state["terminal_command_output"].splitlines()
    assert _git(checkout, "branch", "--show-current") == "issue-42"
    assert _git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-42"
    assert (checkout / "source.py").read_text() == _DEFAULT_CODE


def _make_session(item, tmp_path, monkeypatch):
    config = replace(make_valid_config(), workdir=str(tmp_path / "work"))
    backend = WorkdashBackend(config=config, cache_root=tmp_path / "cache")
    monkeypatch.setattr(backend.github_client, "work_pull_request", lambda *_args, **_kwargs: None)
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    return config, session


def _launch_from_code_menu(choice, autostart_answer, scenario_state, tmp_path, monkeypatch):
    item = scenario_state["dashboard_item"]
    config, session = _make_session(item, tmp_path, monkeypatch)

    async def interactions(app, pilot):
        footer = app.query_one("#status-footer", Static)
        keys = ["c", choice] + ([autostart_answer] if autostart_answer else [])
        await pilot.press(*keys)
        async with asyncio.timeout(5):
            while not (status := footer.render().plain).startswith(
                ("Launched", "Opened terminal", "Focused", "Launch failed", "Terminal failed")
            ):
                await asyncio.sleep(0.01)
        scenario_state["worktree_status"] = status

    run_app(
        config=config,
        work_items=[item],
        session=session,
        interactions=interactions,
        launch_callback=lambda item, agent, autostart=False: session.code(
            target=format_work_item_id(item), agent=agent, autostart=autostart
        ),
        terminal_callback=lambda item: session.terminal(target=format_work_item_id(item)),
        focus_callback=scenario_state.setdefault("focused_panes", []).append,
    )
    if choice == "t":
        assert scenario_state["worktree_status"] == (
            f"Opened terminal for {item.item_type.value} {item.repo}#{item.number}."
        )


@then("the chosen coding agent opens with the repository's current default-branch code")
def _agent_starts_with_default_code(scenario_state, worktree_remote):
    [(cwd, _, command, _)] = scenario_state["agent_launches"]
    assert command == ["claude"]
    path = Path(cwd)
    assert (path / "source.py").read_text() == _DEFAULT_CODE
    assert _git(path, "rev-parse", "HEAD") == _git(worktree_remote, "rev-parse", "main")


@then("the agent is preloaded with the issue's GitHub context")
def _agent_sees_issue(scenario_state):
    item = scenario_state["dashboard_item"]
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    for context in (item.repo, str(item.number), item.url, _ISSUE_BODY):
        assert context in prompt


@then("the TUI reports that the session was launched for that issue")
def _agent_launch_reported(scenario_state):
    status = scenario_state["worktree_status"]
    assert status == "Launched claude for issue owner/repo#42.", status


@then("the agent is asked to propose a plan rather than start implementation")
def _agent_starts_plan_first(scenario_state):
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "Propose a concrete implementation plan" in prompt
    assert "Do not start implementing code yet." in prompt
    assert "AUTOSTART:" not in prompt


@then("the agent is briefed to work autonomously and publish a pull request")
def _agent_briefed_autonomous(scenario_state):
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "AUTOSTART: ACT, PUBLISH AND VERIFY" in prompt
    assert "Propose a concrete implementation plan" not in prompt


@then("I return to the dashboard without starting an agent")
def _backed_out_starts_no_agent(scenario_state):
    assert scenario_state["backed_out_of_autostart"]
    assert scenario_state["autostart_launches"] == []


@then("the agent opens in my existing issue checkout")
def _agent_opens_in_issue_checkout(scenario_state):
    assert scenario_state["worktree_status"].startswith("Launched"), scenario_state[
        "worktree_status"
    ]
    [(cwd, _, _, _)] = scenario_state["agent_launches"]
    assert Path(cwd) == scenario_state["original_checkout"]
    assert (Path(cwd) / "notes.txt").read_text() == _LOCAL_EDIT


@then("the agent is asked to plan how to build on the pull request and address its review feedback")
def _agent_plans_linked_pr_work(scenario_state):
    _agent_starts_plan_first(scenario_state)
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "build on the work already done instead of starting over" in prompt
    assert "Add a regression test" in prompt


@then("the coding agent opens on my pull request's branch to plan how to build on my changes")
@then(
    "the coding agent opens on the pull request's branch to discuss review findings, not to implement changes"
)
def _agent_opens_on_pr_branch(scenario_state):
    assert scenario_state["worktree_status"].startswith("Launched"), scenario_state[
        "worktree_status"
    ]
    [(cwd, prompt, command, _)] = scenario_state["agent_launches"]
    assert command == ["claude"]
    assert _git(cwd, "branch", "--show-current") == scenario_state["pr_branch"]
    assert (Path(cwd) / "source.py").read_text() == _PR_CODE
    if scenario_state["dashboard_item"].kind == WorkItemKind.AUTHORED_PR:
        assert "Propose a concrete implementation plan" in prompt
        assert "build on them instead of starting the work over" in prompt
    else:
        assert "Discuss review findings, risks, and open questions for the author." in prompt
        assert "Do not start implementing code changes." in prompt


@then("I return to the running agent's pane without starting a new agent")
def _return_to_running_agent(scenario_state):
    pane_id = scenario_state["running_agent"]
    assert scenario_state["focused_panes"] == [pane_id]
    assert f"Focused pane {pane_id}" in scenario_state["worktree_status"]
    assert scenario_state["agent_launches"] == []


@when('I press "c" and then Esc in the code menu')
def _cancel_code_menu(scenario_state):
    async def interactions(app, pilot):
        await pilot.press("c")
        assert isinstance(app.screen, CodeDialog)
        await pilot.press("escape")
        scenario_state["cancelled_code_menu"] = not modal_screen_names(app)

    def unexpected_launch(item, tool, autostart=False):
        pytest.fail(f"Unexpected launch of {tool} for {item}")

    def unexpected_prepare(item):
        pytest.fail(f"Unexpected worktree preparation for {item}")

    run_app(
        work_items=[scenario_state["dashboard_item"]],
        launch_callback=unexpected_launch,
        worktree_callback=unexpected_prepare,
        interactions=interactions,
    )


@then("I return to the dashboard without starting an agent or preparing a checkout")
def _code_menu_cancelled(scenario_state):
    assert scenario_state["cancelled_code_menu"]


@then("the terminal opens on the pull request's branch with its proposed changes")
def _terminal_has_pr_changes(scenario_state, worktree_remote):
    cwd = scenario_state["terminal_cwd"]
    assert _git(cwd, "branch", "--show-current") == "contribution"
    assert _git(cwd, "rev-parse", "HEAD") == _git(worktree_remote, "rev-parse", "contribution")
    assert (cwd / "source.py").read_text() == _PR_CODE


@then("the terminal opens in the same checkout with my local changes")
def _same_checkout_with_local_edits(scenario_state):
    checkout = scenario_state["terminal_cwd"]
    assert checkout == scenario_state["original_checkout"]
    assert (checkout / "notes.txt").read_text() == _LOCAL_EDIT


@then("the latest remote changes are visible in the checkout")
def _checkout_has_updated_code(scenario_state):
    assert (scenario_state["terminal_cwd"] / "source.py").read_text() == _REMOTE_EDIT


@then("the terminal opens in the same checkout with the upstream changes")
def _checkout_has_local_upstream_code(scenario_state):
    checkout = scenario_state["terminal_cwd"]
    assert checkout == scenario_state["original_checkout"]
    assert _git(checkout, "rev-parse", "HEAD") == scenario_state["upstream_head"]
    _checkout_has_updated_code(scenario_state)


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@given("an issue in a repository whose default branch is development")
def _issue_with_development_default(scenario_state, worktree_remote):
    _git(worktree_remote, "branch", "-m", "development")
    scenario_state["dashboard_item"] = make_work_item(number=42, title="Keyboard shortcuts")


@when("I start a coding agent for the issue")
def _start_issue_agent(scenario_state, tmp_path, monkeypatch):
    _launch_from_code_menu("1", "n", scenario_state, tmp_path, monkeypatch)


@then("the agent opens with the current default-branch code")
def _agent_starts_on_development(scenario_state, worktree_remote):
    [(cwd, _, _, _)] = scenario_state["agent_launches"]
    assert _git(Path(cwd), "rev-parse", "HEAD") == _git(worktree_remote, "rev-parse", "development")
    assert _git(Path(cwd), "branch", "--show-current") == "issue-42"
    assert _git(worktree_remote, "rev-parse", "issue-42") == _git(
        worktree_remote, "rev-parse", "development"
    )


@then("the agent is told to use development as the base for a new pull request")
def _agent_is_told_default_branch(scenario_state):
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "use development" in prompt
    assert "as the base" in prompt


@then("the agent is told to preserve the pull request's base")
def _agent_preserves_pr_base(scenario_state):
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "Preserve the existing pull request's actual base branch" in prompt


@given("an issue in a repository whose default branch metadata is unavailable")
def _issue_with_unavailable_default(scenario_state, worktree_remote, monkeypatch):
    from workdash.github_client import GitHubClient

    def unavailable(*args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(GitHubClient, "default_branch", unavailable)
    scenario_state["dashboard_item"] = make_work_item(number=42, title="Keyboard shortcuts")


@then("the agent is told to use GitHub's default branch as the base for a new pull request")
def _agent_is_told_github_default(scenario_state):
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "use GitHub's default branch as the base" in prompt
