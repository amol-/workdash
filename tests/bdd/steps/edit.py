"""BDD steps for the edit menu (TUI) and the `workdash edit` command (CLI)."""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pytest_bdd import given, parsers, then, when
from textual.widgets import Static

import workdash.control.session as control_module
from workdash.backend import WorkdashBackend
from workdash.control.session import WorkdashSession, format_work_item_id
from workdash.editors import EditorConfig
from workdash.tui.app import EditDialog

from .branchdiff import (
    fork_and_parent_renderer,
    install_pull_request_diff_github,
    render_opened_pull_request_diff,
)
from .cli_orchestration import _run_workdash
from .common import make_valid_config, modal_screen_names, run_app, set_session_items

_VSCODE_EDITOR = EditorConfig(command="code --new-window {worktree}", needs_pane=False)
_VIM_EDITOR = EditorConfig(command="vim {worktree}", needs_pane=True)


def _configure_editors(scenario_state: dict[str, Any], editors: dict[str, EditorConfig]) -> None:
    scenario_state["editors"] = editors
    session = scenario_state.get("api_session")
    if session is not None:
        session.config = replace(session.config, editors=editors)
        if scenario_state.get("no_zellij_session"):
            session.zellij_session = None


# -- TUI givens --------------------------------------------------------------


@given("VSCode is configured as an editor that does not need a pane")
def _vscode_editor(scenario_state, monkeypatch):
    _configure_editors(scenario_state, {"code": _VSCODE_EDITOR})
    launches = scenario_state.setdefault("editor_launches", [])
    monkeypatch.setattr(
        control_module.agent_execution.executor,
        "launch_editor",
        lambda tokens, *, cwd=None: launches.append((tokens, cwd)),
    )


@given("vim is configured as an editor that needs a pane")
def _vim_editor(scenario_state):
    _configure_editors(scenario_state, {"vim": _VIM_EDITOR})


# -- TUI whens ---------------------------------------------------------------


def _open_from_edit_menu(choice, scenario_state, tmp_path, monkeypatch):
    item = scenario_state["dashboard_item"]
    config = replace(
        make_valid_config(),
        workdir=str(tmp_path / "work"),
        editors=scenario_state.get("editors", {}),
    )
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

    async def interactions(app, pilot):
        footer = app.query_one("#status-footer", Static)
        await pilot.press("e", choice)
        async with asyncio.timeout(5):
            while not (status := footer.render().plain).startswith(
                ("Opened", "Edit failed", "Focused")
            ):
                await asyncio.sleep(0.01)
        scenario_state["edit_status"] = status

    run_app(
        config=config,
        work_items=[item],
        session=session,
        interactions=interactions,
        launch_callback=lambda item, agent, autostart=False: pytest.fail(
            f"Unexpected agent launch: {agent}"
        ),
        edit_callback=lambda item, editor: session.edit(
            target=format_work_item_id(item), editor=editor
        ),
        terminal_callback=lambda item: session.terminal(target=format_work_item_id(item)),
        focus_callback=scenario_state.setdefault("focused_panes", []).append,
    )


@when(parsers.parse('I press "e" and choose "{choice}" from the edit menu'))
def _choose_numbered_editor(choice, scenario_state, tmp_path, monkeypatch):
    _open_from_edit_menu(choice, scenario_state, tmp_path, monkeypatch)


@when('I press "e" and choose the vim entry from the edit menu')
def _choose_vim_editor(scenario_state, tmp_path, monkeypatch):
    _open_from_edit_menu("1", scenario_state, tmp_path, monkeypatch)


@when('I press "e" and then Esc in the edit menu')
def _cancel_edit_menu(scenario_state):
    async def interactions(app, pilot):
        await pilot.press("e")
        assert isinstance(app.screen, EditDialog)
        await pilot.press("escape")
        scenario_state["cancelled_edit_menu"] = not modal_screen_names(app)

    def unexpected_edit(item, editor):
        pytest.fail(f"Unexpected editor launch: {editor} for {item}")

    def unexpected_prepare(item):
        pytest.fail(f"Unexpected worktree preparation for {item}")

    run_app(
        work_items=[scenario_state["dashboard_item"]],
        edit_callback=unexpected_edit,
        worktree_callback=unexpected_prepare,
        interactions=interactions,
    )


# -- TUI thens ---------------------------------------------------------------


@then("the editor opens directly on the issue's worktree")
def _editor_opens_on_issue_worktree(scenario_state, worktree_remote):
    [(tokens, cwd)] = scenario_state["editor_launches"]
    assert tokens[:2] == ["code", "--new-window"]
    assert tokens[2] == cwd
    assert (Path(cwd) / "source.py").read_text() == "current project code\n"


@then("the TUI reports that the editor was launched for that issue")
def _edit_launch_reported_for_issue(scenario_state):
    assert scenario_state["edit_status"] == "Opened code for issue owner/repo#42."


@then("the editor opens in a Zellij pane in the pull request's worktree")
def _editor_opens_in_pr_pane(scenario_state, worktree_remote):
    assert scenario_state["edit_status"].startswith("Opened vim"), scenario_state["edit_status"]
    cwd = scenario_state["terminal_cwd"]
    branch = subprocess_git(cwd, "branch", "--show-current")
    assert branch == "contribution"
    assert (Path(cwd) / "source.py").read_text() == "proposed project code\n"


@then("the TUI reports that the editor was launched for that pull request")
def _edit_launch_reported_for_pr(scenario_state):
    assert scenario_state["edit_status"] == "Opened vim for pr owner/repo#73."


@then("no coding agent is launched")
def _no_agent_launched(scenario_state):
    assert scenario_state.get("agent_launches", []) == []


@then("I return to the dashboard without starting an editor or preparing a checkout")
def _edit_menu_cancelled(scenario_state):
    assert scenario_state["cancelled_edit_menu"]


# -- CLI givens --------------------------------------------------------------


@given("the session has vim configured as an editor that needs a pane")
def _session_vim_editor(scenario_state, monkeypatch):
    _configure_editors(scenario_state, {"vim": _VIM_EDITOR})
    _fake_pane_editor_launches(scenario_state, monkeypatch)


@given("the session has VSCode configured as an editor that does not need a pane")
def _session_vscode_editor(scenario_state, monkeypatch):
    _configure_editors(scenario_state, {"code": _VSCODE_EDITOR})
    launches = scenario_state.setdefault("direct_editor_launches", [])
    monkeypatch.setattr(
        control_module.agent_execution.executor,
        "launch_editor",
        lambda tokens, *, cwd=None: launches.append((tokens, cwd)),
    )


@given("a fork pull request I authored targets the parent repository's release branch")
def _fork_pull_request(scenario_state, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1")
    fork_and_parent_renderer(scenario_state, tmp_path, monkeypatch)
    install_pull_request_diff_github(scenario_state, monkeypatch)
    scenario_state["github_lookup_installed"] = True
    session = scenario_state["api_session"]
    session.config = replace(session.config, workdir=str(scenario_state["diff_workdir"]))
    set_session_items(scenario_state, [scenario_state["diff_item"]])
    _fake_pane_editor_launches(scenario_state, monkeypatch, action="diff")


@given("I have uncommitted renderer edits and the author has since published a newer renderer")
def _edit_renderer_before_newer_version(scenario_state, tmp_path):
    session = scenario_state["api_session"]
    checkout, _ = session.prepare_branch_diff(scenario_state["diff_item"])
    scenario_state["diff_checkout"] = checkout
    scenario_state["diff_checkout_head"] = subprocess_git(checkout, "rev-parse", "HEAD")
    (Path(checkout) / "renderer.txt").write_text("locally edited renderer\n")
    renderer = scenario_state["renderer"]
    subprocess_git(renderer.parent, "switch", "feature")
    renderer.write_text("newer renderer\n")
    subprocess_git(renderer.parent, "commit", "-qam", "Publish newer renderer")
    subprocess_git(renderer.parent, "push", str(tmp_path / "fork.git"), "feature")


@given("the parent release branch has adopted the author's newer renderer")
def _advance_parent_renderer(scenario_state, tmp_path):
    parent = tmp_path / "base.git"
    subprocess_git(scenario_state["renderer"].parent, "push", str(parent), "feature:release/2026")
    scenario_state["base_oid"] = subprocess_git(parent, "rev-parse", "refs/heads/release/2026")


def _fake_pane_editor_launches(scenario_state, monkeypatch, *, action="edit"):
    launches = scenario_state.setdefault("pane_editor_launches", [])

    def fake_launch_pane(
        repo_path, command, *, context, work_action, zellij_session=None, group=None
    ):
        assert work_action == action
        launches.append((repo_path, command, zellij_session))
        pane_id = 30 + len(launches)
        return SimpleNamespace(
            session=zellij_session,
            pane_id=f"terminal_{pane_id}",
            pane_title=f"edit_{Path(repo_path).name}",
            cwd=repo_path,
        )

    monkeypatch.setattr(control_module.launcher.zellij, "launch_pane", fake_launch_pane)


# -- CLI whens ---------------------------------------------------------------


@when(parsers.parse("the user runs `workdash edit {target} --editor {editor:w}`"))
def _run_edit(target, editor, scenario_state, monkeypatch, capsys):
    _run_workdash(
        ["edit", target, "--editor", editor],
        scenario_state,
        monkeypatch,
        capsys,
        real_worktree=editor == "branchdiff",
    )


# -- CLI thens ---------------------------------------------------------------


@then("the diff pane shows the previous parent release renderer beside my uncommitted edits")
def _diff_compares_existing_checkout(scenario_state, monkeypatch, request, fake_branch_gh):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [(cwd, command, _)] = scenario_state["pane_editor_launches"]
    assert cwd == scenario_state["diff_checkout"]
    render_opened_pull_request_diff(cwd, command, scenario_state, monkeypatch, request)
    screen = scenario_state["pr_diff_screen"]
    assert any(
        "release renderer" in row and "locally edited renderer" in row
        for row in screen.splitlines()
    ), screen
    assert "new renderer" not in screen and "newer renderer" not in screen, screen
    assert subprocess_git(cwd, "rev-parse", "HEAD") == scenario_state["diff_checkout_head"]


@then(parsers.parse("the command reports that {editor:w} opened in a pane for `{item_id}`"))
def _reports_pane_editor(editor, item_id, scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    worktree = Path(scenario_state["api_session"].config.workdir) / "owner_repo_1"
    [(repo_path, command, session)] = scenario_state["pane_editor_launches"]
    assert command == [editor, str(worktree)]
    assert session == "workdash-main"
    assert {
        "Status: launched",
        f"Item: {item_id}",
        f"Editor: {editor}",
        f"Cwd: {repo_path}",
    } <= set(scenario_state["stdout"].splitlines())


@then("the command reports that the code editor opened on the issue's checkout")
def _reports_direct_editor(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    worktree = Path(scenario_state["api_session"].config.workdir) / "owner_repo_1"
    [(tokens, cwd)] = scenario_state["direct_editor_launches"]
    assert tokens[:2] == ["code", "--new-window"]
    assert tokens[2] == cwd == str(worktree)
    assert {
        "Status: launched",
        "Item: owner/repo#ISSUE-1",
        "Editor: code",
        f"Cwd: {cwd}",
        "Pane id: -",
    } <= set(scenario_state["stdout"].splitlines())


@then("the command reports that a Zellij session is required for pane editors")
def _reports_zellij_required(scenario_state):
    assert scenario_state["exit_code"] == 1
    assert "needs a Zellij pane" in scenario_state["stderr"]
    assert scenario_state.get("pane_editor_launches", []) == []


@then(parsers.parse("the command reports that `{editor}` is not a configured editor"))
def _reports_unknown_editor(editor, scenario_state):
    assert scenario_state["exit_code"] == 1
    assert f"Editor '{editor}' is not configured." in scenario_state["stderr"]


def subprocess_git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()
