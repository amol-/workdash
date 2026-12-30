import asyncio
import base64
import errno
import http.client
import io
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import urllib.error
import urllib.request
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import HTTPError

import pytest
from textual.widgets import DataTable, Input, Static, TextArea

import workdash.backend as backend_module
import workdash.config as config_module
import workdash.control.client as client_module
import workdash.control.httpserver.app as app_module
import workdash.control.session as control_module
import workdash.github_client as github_client_module
import workdash.workdash as workdash_module
from view_fake import ISSUE_URL, fake_gh_view_run
from workdash import dashboard_record
from workdash.backend import compute_suggestion_markers
from workdash.config import ZELLIJ_VERSION, AgentConfig, WorkdashConfig, load_config, save_config
from workdash.control.client import probe_dashboard_session
from workdash.control.httpserver.app import WorkdashControlServer
from workdash.control.session import WorkdashSession
from workdash.dashboard_record import DashboardRecord, DashboardRecords
from workdash.models import WorkItem, WorkItemKind, WorkItemType
from workdash.workdash import _print_work_items, _print_work_items_result
from zellij_pane_launch import mark_pane_started, pane_launch


@pytest.fixture(autouse=True)
def _fake_dashboard_services(monkeypatch):
    monkeypatch.setattr(app_module, "WorkdashControlServer", MagicMock())
    monkeypatch.setattr(
        workdash_module.launcher.zellij, "prepare_dashboard_session", lambda session: nullcontext()
    )


@pytest.fixture(autouse=True)
def _existing_config_path(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    config_path.touch()
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


_VALID_CONFIG = WorkdashConfig(
    github_username="testuser",
    open_command="xdg-open",
    analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
    agents={
        "codex": AgentConfig(analyze="codex exec", launch="codex"),
        "claude": AgentConfig(analyze="claude -p", launch="claude"),
        "pi": AgentConfig(launch="pi --no-tips"),
    },
    conversational_agent="codex",
    repositories=("owner/*",),
    workdir="~/wrk",
    todo_repository="testuser/todos",
)


def _auth_status_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_client_module.subprocess, "run", lambda *args, **kwargs: None)


def _git_origin_proves(monkeypatch: pytest.MonkeyPatch, worktree: object, repo: str) -> None:
    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            if str(kwargs.get("cwd")) == str(worktree):
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{worktree}\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            if str(kwargs.get("cwd")) == str(worktree):
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"https://github.com/{repo}.git\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(github_client_module.subprocess, "run", fake_run)


def _issue(repo: str = "owner/repo", number: int = 1) -> WorkItem:
    created_at = datetime(2026, 2, 1, tzinfo=UTC)
    return WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo=repo,
        number=number,
        title="Issue title",
        created_at=created_at,
        updated_at=created_at,
        url=f"https://example.com/{number}",
    )


def _run_tui_pane(monkeypatch):
    monkeypatch.setattr(workdash_module.os, "execvp", lambda *_: None)
    return workdash_module.main(["--persistent-pane"])


def test_main_loads_initial_table_without_a_zellij_binary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    item = _issue()
    titles = []

    def load_items(_backend, progress_callback=None):
        assert progress_callback is not None
        return [item], {}

    def run_dashboard(app, *, mouse: bool) -> None:
        assert mouse is False
        assert capsys.readouterr().out.startswith("Loading work items from GitHub...\n")

        async def read_initial_table():
            async with app.run_test() as pilot:
                table = app.query_one("#work-items", DataTable)
                titles.extend(str(table.get_row_at(i)[2]) for i in range(table.row_count))
                await pilot.press("q")

        asyncio.run(read_initial_table())

    monkeypatch.setattr(
        github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh" if cmd == "gh" else None
    )
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module.WorkdashBackend, "load_items", load_items)
    monkeypatch.setattr(workdash_module.WorkdashApp, "run", run_dashboard)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert _run_tui_pane(monkeypatch) == 0
    assert titles == [item.title]


def test_main_todo_wiring_passes_multiline_body_to_session(monkeypatch):
    todo = MagicMock(return_value={"item_id": "testuser/todos#1"})
    body = "First line\n- second line\n\nLast line"

    def run_dashboard(app, *, mouse):
        async def submit():
            async with app.run_test() as pilot:
                await pilot.press("t", "w")
                app.screen.query_one("#todo-text", Input).value = "Remember"
                app.screen.query_one("#todo-body", TextArea).load_text(body)
                app.screen.query_one("#todo-target", Input).value = "owner/repo"
                await pilot.press("ctrl+s")
                async with asyncio.timeout(3):
                    while not todo.called:
                        await pilot.pause(0.01)

        asyncio.run(submit())

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(
        workdash_module.WorkdashBackend, "load_items", lambda self, **kwargs: ([_issue()], {})
    )
    monkeypatch.setattr(workdash_module.WorkdashSession, "todo", todo)
    monkeypatch.setattr(workdash_module.WorkdashApp, "run", run_dashboard)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert _run_tui_pane(monkeypatch) == 0
    todo.assert_called_once_with(text="Remember", target="owner/repo", body=body)


def test_main_bare_interactive_uses_own_zellij_session_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The dashboard must find active agent panes for itself
    # (e.g. to offer focusing one instead of only starting a new session), so
    # it needs its own Zellij session name without asking Zellij to enumerate
    # sessions, which is reserved for a separate process finding it later.
    captured: dict[str, object] = {}

    class FakeBackend:
        def toggle_pin(self, item):
            return False

        def __init__(self, config=None, **kwargs) -> None:
            pass

        def load_items(self, progress_callback=None):
            return [], {}

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            captured["session"] = kwargs["session"]

        def run(self, *, mouse: bool) -> None:
            pass

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert _run_tui_pane(monkeypatch) == 0

    assert captured["session"].zellij_session == "workdash-19876"


@pytest.mark.parametrize(
    ("argv", "listeners"),
    [
        ([], ()),
        ([], (("dashboard.lan", ("192.0.2.1",)), ("192.0.2.5", ("192.0.2.2", "192.0.2.3")))),
        (["--persistent-pane"], (("127.0.0.2", ("127.0.0.4",)),)),
    ],
    ids=["no-extra-listeners", "multiple-listeners", "reopened-dashboard"],
)
def test_main_server_refresh_before_tui_run_updates_session_and_repaints_when_running(
    monkeypatch: pytest.MonkeyPatch,
    argv,
    listeners,
    tmp_path,
) -> None:
    initial_item = _issue(number=1)
    early_refresh_item = _issue(number=2)
    running_refresh_item = _issue(number=3)
    captured: dict[str, object] = {"scheduled_callbacks": []}
    load_results = [initial_item, early_refresh_item, running_refresh_item]

    class FakeBackend:
        def toggle_pin(self, item):
            return False

        def __init__(self, config=None, **kwargs) -> None:
            pass

        def load_items(self, progress_callback=None):
            item = load_results.pop(0)
            return [item], {}

        def include_item_by_url(self, _url, _existing_identities):
            return None

    class FakeControlServer:
        def __init__(self, session) -> None:
            assert session.show_config()["server"] == {"host": "127.0.0.1", "port": 19876}
            assert session.info(panes="none")["addresses"] == [
                f"{host}:19876" for host in ("127.0.0.1", *(host for host, _ in listeners))
            ]
            self.session = session

        def start(self) -> None:
            assert self.session.items_changed_callback is not None
            payload = self.session.list_items(refresh=True)
            captured["early_api_ids"] = [item["id"] for item in payload["items"]]
            captured["early_session_ids"] = [item.number for item in self.session.work_items]
            captured["server_started"] = True

        def stop(self) -> None:
            captured["server_stopped"] = True

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            self.is_running = False
            captured["app"] = self
            captured["app_session"] = kwargs["session"]

        def call_from_thread(self, callback):
            if not self.is_running:
                raise RuntimeError("App is not running")
            captured["scheduled_callbacks"].append(callback.__name__)
            callback()

        def refresh_from_session(self) -> None:
            session = captured["app_session"]
            captured["app_refreshed_ids"] = [item.number for item in session.work_items]

        def run(self, *, mouse: bool) -> None:
            self.is_running = True
            session = captured["app_session"]
            session.list_items(refresh=True)
            captured["app_ran"] = True

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    config_path = tmp_path / "config.json"
    save_config(
        replace(_VALID_CONFIG, listens=tuple(f"{host}@{','.join(ips)}" for host, ips in listeners)),
        config_path,
    )
    monkeypatch.setattr(workdash_module, "load_config", lambda: load_config(config_path))
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(app_module, "WorkdashControlServer", FakeControlServer)
    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)
    monkeypatch.setattr(
        workdash_module.launcher.zellij, "list_workdash_sessions", lambda: ["workdash-19876"]
    )
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    if argv:
        shell = MagicMock(side_effect=SystemExit(0))
        monkeypatch.setenv("SHELL", "/bin/sh")
        monkeypatch.setattr(workdash_module.os, "execvp", shell)
        with pytest.raises(SystemExit) as stopped:
            workdash_module.main(argv)
        assert stopped.value.code == 0
        shell.assert_called_once_with("/bin/sh", ["/bin/sh", "-i"])
    else:
        assert _run_tui_pane(monkeypatch) == 0
    assert captured["app_session"].listeners == listeners
    assert captured["app_session"].items_changed_callback is not None
    assert captured["early_api_ids"] == ["owner/repo#ISSUE-2"]
    assert captured["early_session_ids"] == [2]
    assert captured["scheduled_callbacks"] == ["refresh_from_session"]
    assert captured["app_refreshed_ids"] == [3]
    assert captured["server_started"] is True
    assert captured["app_ran"] is True
    assert captured["server_stopped"] is True


def test_main_server_refresh_callback_reraises_unrelated_runtime_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _issue()
    captured: dict[str, object] = {}

    class FakeBackend:
        def toggle_pin(self, item):
            return False

        def __init__(self, config=None, **kwargs) -> None:
            pass

        def load_items(self, progress_callback=None):
            return [item], {}

        def include_item_by_url(self, _url, _existing_identities):
            return None

    class FakeControlServer:
        def __init__(self, session) -> None:
            assert session.listeners == ()
            self.session = session

        def start(self) -> None:
            captured["server_started"] = True

        def stop(self) -> None:
            captured["server_stopped"] = True

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            self.is_running = True
            captured["app_session"] = kwargs["session"]

        def call_from_thread(self, callback):
            raise RuntimeError("refresh exploded")

        def refresh_from_session(self) -> None:
            raise AssertionError("refresh should be reached through call_from_thread")

        def run(self, *, mouse: bool) -> None:
            session = captured["app_session"]
            session.items_changed_callback()

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(app_module, "WorkdashControlServer", FakeControlServer)
    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)
    monkeypatch.setattr(
        workdash_module.launcher.zellij, "list_workdash_sessions", lambda: ["workdash-19876"]
    )
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    with pytest.raises(RuntimeError, match="refresh exploded"):
        _run_tui_pane(monkeypatch)

    assert captured["server_started"] is True
    assert captured["server_stopped"] is True


@pytest.mark.parametrize("needs_pane", [False, True])
def test_main_passes_configured_agent_choices_and_separate_viewers_to_tui(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    needs_pane: bool,
) -> None:
    captured_kwargs: dict[str, object] = {}
    commands: list[list[str]] = []
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    config = WorkdashConfig(
        github_username="testuser",
        open_command='term-copy --label "two words"',
        open_needs_pane=needs_pane,
        analysis_viewer={"command": "analysis-viewer", "format": "html", "needs_pane": needs_pane},
        agents={"codex": AgentConfig(analyze="codex exec", launch="codex")},
        conversational_agent="codex",
        repositories=("owner/*",),
        workdir="~/wrk",
        todo_repository="testuser/todos",
    )

    class FakeBackend:
        def toggle_pin(self, item):
            return False

        def __init__(self, config=None, **kwargs) -> None:
            pass

        def load_items(self, progress_callback=None):
            return [], {}

        def include_item_by_url(self, _url, _existing_identities):
            return None

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            captured_kwargs.update(kwargs)

        def run(self, *, mouse: bool) -> None:
            return None

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setattr(workdash_module, "load_config", lambda: config)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)

    def fake_run(command, **kwargs):
        commands.append(command)
        mark_pane_started(command, "17")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    def fake_popen(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(wait=lambda **kw: 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert _run_tui_pane(monkeypatch) == 0

    assert captured_kwargs["analyze_choices"] == config.tui_analyze_choices()
    assert captured_kwargs["code_choices"] == config.tui_code_choices()
    commands.clear()
    item = replace(_issue(), url="https://example.com/1?q=$(touch nope);&x=two words")
    analysis_path = tmp_path / "analysis ; literal.md"
    analysis_path.write_text("# Viewer analysis\n\n**Rendered content**")
    captured_kwargs["open_callback"](item)
    captured_kwargs["open_markdown_callback"](str(analysis_path), item.url)
    html_path = analysis_path.with_suffix(".html")
    assert "<h1>Viewer analysis</h1>" in html_path.read_text()
    assert "<strong>Rendered content</strong>" in html_path.read_text()
    viewer_argv = ["term-copy", "--label", "two words"]
    if needs_pane:
        prefix = ["/usr/bin/zellij", "--session", "workdash-19876", "action"]
        assert commands[2] == [*prefix, "focus-pane-id", "terminal_17"]
        assert [pane_launch(command) for command in commands[:2]] == [
            (
                [
                    *prefix,
                    "new-pane",
                    "-f",
                    "-x",
                    "0",
                    "-y",
                    "0",
                    "--width",
                    "100%",
                    "--height",
                    "100%",
                    "--name",
                    "term-copy",
                    "--close-on-exit",
                ],
                [*viewer_argv, item.url],
            ),
            (
                [
                    *prefix,
                    "new-pane",
                    "-f",
                    "-x",
                    "0",
                    "-y",
                    "0",
                    "--width",
                    "100%",
                    "--height",
                    "100%",
                    "--name",
                    "analysis-viewer",
                    "--close-on-exit",
                ],
                ["analysis-viewer", html_path.as_uri()],
            ),
        ]
    else:
        assert commands == [[*viewer_argv, item.url], ["analysis-viewer", html_path.as_uri()]]

    # An item document always needs a pane of its own, whatever the open command does.
    commands.clear()
    captured_kwargs["view_callback"](item)
    assert [pane_launch(command) for command in commands] == [
        (
            [
                "/usr/bin/zellij",
                "--session",
                "workdash-19876",
                "action",
                "new-pane",
                "-f",
                "-x",
                "0",
                "-y",
                "0",
                "--width",
                "100%",
                "--height",
                "100%",
                "--name",
                "sh",
                "--close-on-exit",
            ],
            [
                "/bin/sh",
                "-c",
                '"$@" || { printf "\\nPress Enter to close this pane.\\n"; read -r _; }',
                "workdash-view",
                "/usr/bin/workdash",
                "view",
                item.url,
            ],
        )
    ]


@pytest.mark.parametrize(
    ("key", "browser_needs_pane", "failure", "status"),
    [
        pytest.param("v", False, None, "Opened viewer for issue owner/repo#12.", id="document"),
        pytest.param("o", False, None, "Opened issue owner/repo#12.", id="direct-browser"),
        pytest.param("o", True, None, "Opened issue owner/repo#12.", id="terminal-browser"),
        pytest.param("v", False, "zellij exploded", "View failed:", id="document-error"),
        pytest.param("o", False, "cannot open display", "Open failed:", id="browser-error"),
        pytest.param("o", False, "timeout", "Open failed:", id="browser-timeout"),
    ],
)
def test_main_view_menu_reaches_the_launcher(
    key, browser_needs_pane, failure, status, monkeypatch, tmp_path
):
    browser = 'term-copy --label "two words"'
    url = f"{ISSUE_URL}?a=one&b=two"
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    needs_pane = key == "v" or browser_needs_pane
    tools = {"gh": "/usr/bin/gh", "workdash": "/usr/bin/workdash"}
    if needs_pane:
        tools["zellij"] = "/usr/bin/zellij"
    monkeypatch.setattr(github_client_module.shutil, "which", tools.get)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setattr(backend_module, "_DEFAULT_INCLUDED_STORE_PATH", tmp_path / "included.json")
    config = replace(_VALID_CONFIG, open_command=browser, open_needs_pane=browser_needs_pane)
    monkeypatch.setattr(workdash_module, "load_config", lambda: config)

    selected_issue = {
        "__typename": "Issue",
        "id": "ISSUE-12",
        "number": 12,
        "title": "Crash on startup",
        "url": url,
        "createdAt": "2026-02-20T00:00:00Z",
        "updatedAt": "2026-02-25T10:00:00Z",
        "state": "OPEN",
        "repository": {"nameWithOwner": "owner/repo"},
        "subIssuesSummary": {"total": 0},
    }
    first_issue = {
        **selected_issue,
        "id": "ISSUE-11",
        "number": 11,
        "title": "Update the docs",
        "url": "https://github.com/owner/repo/issues/11",
        "updatedAt": "2026-02-26T10:00:00Z",
    }
    gh_run = fake_gh_view_run(
        {
            "auth status": {},
            "search prs": [],
            "api graphql -f query={ assigned:": {"data": {"assigned": {"nodes": []}}},
            "api graphql -f query={ tracked:": {
                "data": {"tracked": {"nodes": [first_issue, selected_issue]}}
            },
            "api graphql -f query={ repository(": {
                "data": {"repository": {"issues": {"nodes": []}}}
            },
        }
    )
    launches = []

    def run_subprocess(command, **kwargs):
        if Path(command[0]).name == "gh":
            return gh_run(command, **kwargs)
        launches.append(command)
        if not needs_pane:
            assert kwargs["timeout"] == 4
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if failure:
            raise subprocess.CalledProcessError(1, command, output="", stderr=failure)
        mark_pane_started(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    expected_status = status
    if failure:
        details = failure
        if failure == "timeout":
            details = (
                "command did not finish within 4 seconds. "
                "Opening a browser may not be supported from this session."
            )
        command_name = "workdash view" if key == "v" else browser
        expected_status = f"{status} Failed to open URL via {command_name}: {details}"

    def run_dashboard(app, *, mouse):
        async def drive_menu():
            async with app.run_test() as pilot:
                dashboard = app.screen
                footer = dashboard.query_one("#status-footer", Static)
                await pilot.press("down", "v")
                labels = [widget.render().plain for widget in app.screen.query(Static)]
                assert "(v) view" in labels and "(o) open" in labels
                await pilot.press("escape")
                assert list(app.screen_stack) == [dashboard]
                assert not launches
                await pilot.press("v", key)
                for _ in range(60):
                    if footer.render().plain == expected_status:
                        break
                    await asyncio.sleep(0.05)
                assert footer.render().plain == expected_status
                assert list(app.screen_stack) == [dashboard]

        asyncio.run(drive_menu())

    monkeypatch.setattr(subprocess, "run", run_subprocess)
    monkeypatch.setattr(workdash_module.WorkdashApp, "run", run_dashboard)
    assert _run_tui_pane(monkeypatch) == 0

    (launch,) = launches
    browser_argv = ["term-copy", "--label", "two words", url]
    if needs_pane:
        pane_args, viewer_argv = pane_launch(launch)
        assert pane_args == [
            tools["zellij"],
            "--session",
            "workdash-19876",
            "action",
            "new-pane",
            *"-f -x 0 -y 0 --width 100% --height 100%".split(),
            "--name",
            "sh" if key == "v" else "term-copy",
            "--close-on-exit",
        ]
        if key == "v":
            assert viewer_argv[-3:] == [tools["workdash"], "view", url]
        else:
            assert viewer_argv == browser_argv
    else:
        assert launch == browser_argv


def test_main_tui_analyze_callback_uses_worktree_and_backend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    item = _issue()
    analysis_path = tmp_path / "analysis.md"
    ensure_calls: list[tuple[str | None, WorkItem]] = []
    analyze_calls: list[tuple[WorkItem, str, str | None, str | None, str | None]] = []
    captured_callback: dict[str, object] = {}

    class FakeBackend:
        def toggle_pin(self, item):
            return False

        def __init__(self, config=None, **kwargs) -> None:
            self.github_client = object()

        def load_items(self, progress_callback=None):
            assert progress_callback is not None
            return [item], {}

        def analyze_item(self, item, tool="codex", *, cwd=None, zellij_session=None, group=None):
            analyze_calls.append((item, tool, cwd, zellij_session, group))
            analysis_path.write_text("analysis body\n", encoding="utf-8")
            return str(analysis_path)

        def include_item_by_url(self, _url, _existing_identities):
            return None

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            captured_callback["analyze"] = kwargs["analyze_callback"]

        def run(self, *, mouse: bool) -> None:
            return None

    def fake_ensure_worktree(workdir, item, **_kwargs):
        ensure_calls.append((workdir, item))
        return "/tmp/worktree"

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)
    monkeypatch.setattr(control_module, "ensure_worktree", fake_ensure_worktree)
    monkeypatch.setattr(
        control_module,
        "analysis_worktree",
        lambda *args, **kwargs: nullcontext(fake_ensure_worktree(*args, **kwargs)),
    )
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert _run_tui_pane(monkeypatch) == 0

    result = captured_callback["analyze"](item, tool="codex")

    assert ensure_calls == [(_VALID_CONFIG.workdir, item)]
    assert analyze_calls == [(item, "codex", "/tmp/worktree", "workdash-19876", "repo")]
    assert result == str(analysis_path)


def test_main_tui_review_callback_waits_for_the_review_to_finish(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=1,
        title="PR title",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
        url="https://example.com/pull/1",
    )
    captured_callback: dict[str, object] = {}
    review_running = threading.Event()
    release_review = threading.Event()
    review_finished = threading.Event()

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

    class FakeBackend:
        def toggle_pin(self, item):
            return False

        def __init__(self, config=None, **kwargs) -> None:
            self.github_client = SimpleNamespace(
                fetch_launch_context=lambda _item: {"state": "OPEN"},
                fetch_worktree_head=lambda _item: ("main", "owner/repo"),
                work_pull_request=lambda *args, **kwargs: SimpleNamespace(
                    state="OPEN", head_sha=head, linked_issues=()
                ),
            )

        def load_items(self, progress_callback=None):
            return [item], {}

        def resolve_analyze_command_tokens(self, _tool):
            return ["agent", "-p"]

        def include_item_by_url(self, _url, _existing_identities):
            return None

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            captured_callback["review"] = kwargs["review_callback"]

        def run(self, *, mouse: bool) -> None:
            return None

    def blocking_review(_item, **_kwargs):
        review_running.set()
        release_review.wait(5)
        review_finished.set()
        return {"status": "reviewed", "document_path": str(tmp_path / "review.md")}

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)
    monkeypatch.setattr(control_module, "ensure_worktree", lambda *args, **kwargs: str(tmp_path))
    monkeypatch.setattr(control_module, "review_pull_request", blocking_review)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(
            stdout=head if "rev-parse" in cmd else "", returncode=0
        ),
    )
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert _run_tui_pane(monkeypatch) == 0

    results: list[dict[str, object]] = []
    thread = threading.Thread(
        target=lambda: results.append(captured_callback["review"](item, "codex"))
    )
    thread.start()
    try:
        assert review_running.wait(5)
        assert not review_finished.is_set()
        thread.join(0.2)
        assert thread.is_alive()
        assert results == []
    finally:
        release_review.set()
    thread.join(10)
    assert review_finished.is_set()
    assert results == [
        {
            "status": "reviewed",
            "document_path": str(tmp_path / "review.md"),
            "agent": "codex",
            "head_sha": head,
        }
    ]


@pytest.mark.parametrize(
    ("items", "expected_stdout"),
    [
        pytest.param([], "No work items found.\n", id="empty"),
        pytest.param(
            [
                {
                    "id": "owner/repo#ISSUE-2",
                    "display_type": "ISSUE",
                    "updated_at": "2026-02-02T00:00:00+00:00",
                    "title": "Fix parser",
                    "suggested": True,
                },
                {
                    "id": "owner/repo#PR-1",
                    "display_type": "PR",
                    "updated_at": "2026-02-01T00:00:00+00:00",
                    "title": "Add logs",
                },
                {
                    "id": "owner/repo#REVIEW-3",
                    "display_type": "REVIEW",
                    "updated_at": "2026-01-31T00:00:00+00:00",
                    "title": "Review docs",
                },
                {
                    "id": "owner/repo#CHECK-4",
                    "display_type": "CHECK",
                    "updated_at": "2026-01-30T00:00:00+00:00",
                    "title": "Update README",
                },
            ],
            "ISSUE   owner/repo#ISSUE-2       2026-02-02 * Fix parser\n"
            "PR      owner/repo#PR-1          2026-02-01 Add logs\n"
            "REVIEW  owner/repo#REVIEW-3      2026-01-31 Review docs\n"
            "CHECK   owner/repo#CHECK-4       2026-01-30 Update README\n",
            id="multiple-rows",
        ),
    ],
)
def test_main_list_command_prints_only_the_listing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    items: list[dict[str, str | bool]],
    expected_stdout: str,
) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "list"
            assert payload == {"refresh": False}
            return {"items": items}

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)
    monkeypatch.setattr(
        workdash_module,
        "load_config",
        lambda: (_ for _ in ()).throw(AssertionError("unexpected config load")),
    )

    exit_code = workdash_module.main(["list"])

    assert exit_code == 0
    assert capsys.readouterr().out == expected_stdout


def test_main_list_json_hides_excluded_repositories_after_refresh(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hidden = _issue("team/old")
    visible = _issue("team/current", number=2)
    markers = {(hidden.item_type, hidden.repo, hidden.number): "*"}
    session = WorkdashSession(
        config=WorkdashConfig(excluded_repositories=["Team/OLD"]),
        backend=SimpleNamespace(load_items=lambda: ([hidden, visible], markers)),  # type: ignore[arg-type]
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    def request(endpoint: str, payload: dict[str, bool]) -> dict[str, object]:
        assert endpoint == "list"
        return session.list_items(refresh=payload["refresh"])

    monkeypatch.setattr(
        workdash_module, "WorkdashControlClient", lambda host: SimpleNamespace(request=request)
    )

    assert workdash_module.main(["list", "--json", "--refresh"]) == 0
    rows = json.loads(capsys.readouterr().out)["items"]
    assert [(row["id"], row["suggested"]) for row in rows] == [("team/current#ISSUE-2", False)]


@pytest.mark.parametrize(
    ("kind", "item_type", "number", "included", "label", "item_id"),
    [
        (WorkItemKind.TRACKED_PR, WorkItemType.PR, 111, True, "CHECK+", "CHECK-111"),
        (WorkItemKind.TRACKED_ISSUE, WorkItemType.ISSUE, 222, True, "ISSUE+", "ISSUE-222"),
        (WorkItemKind.REVIEW_REQUESTED_PR, WorkItemType.PR, 333, True, "REVIEW+", "REVIEW-333"),
        (WorkItemKind.AUTHORED_PR, WorkItemType.PR, 555, True, "PR+", "PR-555"),
        (WorkItemKind.TRACKED_PR, WorkItemType.PR, 444, False, "CHECK", "CHECK-444"),
    ],
)
def test_list_prints_included_suffix_by_item_id(
    kind, item_type, number, included, label, item_id, capsys
):
    updated = datetime(2026, 4, 28, tzinfo=UTC)
    item = WorkItem(
        kind=kind,
        item_type=item_type,
        repo="owner/repo",
        number=number,
        title="Dashboard item",
        url=f"https://github.com/owner/repo/{'pull' if item_type is WorkItemType.PR else 'issues'}/{number}",
        created_at=updated,
        updated_at=updated,
        included=included,
    )

    _print_work_items_result(control_module._work_items_payload([item], {}, ("127.0.0.1", 18765)))

    assert capsys.readouterr().out.startswith(f"{label:7} owner/repo#{item_id} ")


def test_main_exits_with_error_when_gh_is_not_installed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    exit_code = workdash_module.main([])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "gh CLI is not installed" in captured.err


@pytest.mark.parametrize(
    "failure",
    [EOFError("EOF when reading a line"), PermissionError("denied")],
)
def test_main_reports_a_failed_wizard_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    failure: Exception,
) -> None:
    config_path = tmp_path / "missing.json"
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(
        workdash_module,
        "configure",
        lambda **kwargs: (_ for _ in ()).throw(failure),
    )

    exit_code = workdash_module.main([])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.err.startswith(f"Error: {failure}")
    assert "Run 'workdash' again" not in captured.out


@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        (urllib.error.URLError("timed out"), "timed out"),
        (http.client.IncompleteRead(b"abc", 4), "IncompleteRead(3 bytes read, 4 more expected)"),
    ],
    ids=["timeout", "incomplete"],
)
def test_automatic_setup_stops_when_the_dependency_download_fails(
    tmp_path, monkeypatch, capsys, failure, detail
):
    path = tmp_path / "missing.json"
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", path)
    monkeypatch.setattr(workdash_module.launcher, "_WORKDASH_LOCAL_BIN", tmp_path / "bin")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(config_module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(config_module.platform, "system", lambda: "Linux")
    if isinstance(failure, http.client.IncompleteRead):
        urlopen = MagicMock()
        urlopen.return_value.__enter__.return_value.read.side_effect = failure
    else:
        urlopen = MagicMock(side_effect=failure)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(workdash_module, "configure", partial(config_module.configure, path))
    monkeypatch.setattr(
        workdash_module.WorkdashCommands,
        "_run_dashboard",
        lambda *args: pytest.fail("unexpected dashboard"),
    )

    assert workdash_module.main([]) == 1

    captured = capsys.readouterr()
    assert captured.err.startswith(
        "Error: Failed to download https://github.com/zellij-org/zellij/"
    )
    assert detail in captured.err
    assert "Traceback" not in captured.err
    assert not path.exists()
    assert "Configuration complete" not in captured.out
    assert "Run 'workdash' again" not in captured.out


@pytest.mark.parametrize("args", [[], ["--configure"]], ids=["automatic", "explicit"])
def test_cancelled_setup_exits_without_saving_or_reporting_success(
    tmp_path, monkeypatch, capsys, args
):
    path = tmp_path / "missing.json"
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", path)
    monkeypatch.setattr(workdash_module.launcher, "_WORKDASH_LOCAL_BIN", tmp_path / "bin")
    monkeypatch.setenv("PATH", str(tmp_path))

    def cancel(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr(
        workdash_module,
        "configure",
        partial(
            config_module.configure,
            path,
            input_fn=cancel,
            which_fn=lambda command: f"/usr/bin/{command}",
            install_zellij_fn=lambda: str(path.parent / "bin" / "zellij"),
        ),
    )
    assert workdash_module.main(args) == 130
    captured = capsys.readouterr()
    assert captured.err.strip() == "Configuration cancelled."
    assert "Configuration complete" not in captured.out
    assert "Run 'workdash' again" not in captured.out
    assert not path.exists()


def test_automatic_setup_does_not_report_success_if_another_run_saves_first(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "missing.json"
    other_config = b'{"github_username": "other-user"}\n'
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", path)
    monkeypatch.setattr(workdash_module.launcher, "_WORKDASH_LOCAL_BIN", tmp_path / "bin")
    monkeypatch.setenv("PATH", str(tmp_path))

    def answer(prompt):
        if prompt.startswith("GitHub username"):
            return "octocat"
        if prompt.startswith("Todo repository"):
            path.write_bytes(other_config)
        return ""

    monkeypatch.setattr(
        workdash_module,
        "configure",
        partial(
            config_module.configure,
            path,
            input_fn=answer,
            which_fn=lambda command: f"/usr/bin/{command}",
            install_zellij_fn=lambda: str(path.parent / "bin" / "zellij"),
        ),
    )

    assert workdash_module.main([]) == 1
    captured = capsys.readouterr()
    assert path.read_bytes() == other_config
    assert f"Configuration already exists at {path}" in captured.err
    assert "Your answers were not saved" in captured.err
    assert "Configuration saved" not in captured.out
    assert "Configuration complete" not in captured.out
    assert "Run 'workdash' again" not in captured.out


def test_relaunch_hands_repaired_setup_to_the_new_local_zellij(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.json"
    repaired = replace(_VALID_CONFIG, open_command="/bin/sh")
    save_config(replace(repaired, analysis_viewer=None), path)
    local_zellij = tmp_path / "bin" / "zellij"
    session_marker = tmp_path / "session"
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\n[ "$*" = "auth status" ]\n')
    gh.chmod(0o755)

    def install_zellij():
        local_zellij.parent.mkdir()
        local_zellij.write_text(
            '#!/bin/sh\ncase "$1" in\n'
            f'--version) echo "zellij {ZELLIJ_VERSION}" ;;\n'
            f'--layout-string) : > "{session_marker}" ;;\n'
            '--session) echo "[]" ;;\n'
            f'list-sessions) if [ -f "{session_marker}" ]; then '
            'echo "workdash-9432 [Created now]"; fi ;;\n'
            "*) exit 1 ;;\nesac\n"
        )
        local_zellij.chmod(0o755)
        return str(local_zellij)

    launcher = workdash_module.launcher
    monkeypatch.setattr(launcher, "_WORKDASH_LOCAL_BIN", local_zellij.parent)
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:9432")
    load = MagicMock(wraps=partial(load_config, path))
    monkeypatch.setattr(workdash_module, "load_config", load)
    monkeypatch.setattr(
        workdash_module,
        "configure",
        partial(
            config_module.configure,
            path,
            input_fn=lambda prompt: "",
            install_zellij_fn=install_zellij,
        ),
    )
    launch = MagicMock(side_effect=SystemExit(0))
    monkeypatch.setattr(launcher.os, "execvp", launch)

    monkeypatch.setenv("PATH", str(tmp_path))
    assert workdash_module.main([]) == 1
    # The config is invalid too, so the error suggests --configure, which repairs
    # the config and installs the pinned Zellij; --dependencies cannot fix it.
    error = capsys.readouterr().err
    assert "analysis_viewer" in error
    assert "Run 'workdash --configure'" in error
    assert "--dependencies" not in error
    monkeypatch.setenv("PATH", str(tmp_path))
    assert workdash_module.main(["--configure"]) == 0
    assert load_config(path) == repaired
    launch.assert_not_called()

    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(SystemExit, match="^0$"):
        workdash_module.main([])

    assert load.call_count == 2
    launch.assert_called_once()
    executable, argv = launch.call_args.args
    assert session_marker.exists()
    assert executable == argv[0] == str(local_zellij)
    assert argv[1:] == ["attach", "workdash-9432", "options", "--on-force-close", "detach"]


def test_main_runs_configuration_when_the_config_file_is_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    config_path = tmp_path / "missing.json"
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(
        workdash_module,
        "configure",
        lambda **kwargs: save_config(_VALID_CONFIG, config_path),
    )
    monkeypatch.setattr(
        workdash_module,
        "WorkdashBackend",
        lambda *args, **kwargs: pytest.fail("first run should not load work items"),
    )
    # A machine without Zellij is the main first-time case: setup must run before
    # anything needs the Zellij binary it installs.
    monkeypatch.setattr(workdash_module.launcher.shutil, "which", lambda command: None)
    monkeypatch.delenv("ZELLIJ", raising=False)

    exit_code = workdash_module.main([])

    assert exit_code == 0
    assert load_config(config_path) == _VALID_CONFIG
    captured = capsys.readouterr()
    assert "Run 'workdash' again to start the dashboard." in captured.out
    assert "zellij is not installed" not in captured.err


def test_persistent_pane_reports_missing_config_without_running_setup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    config_path = tmp_path / "session-home" / ".config" / "workdash" / "config.json"
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setattr(
        workdash_module,
        "configure",
        lambda **kwargs: save_config(_VALID_CONFIG, config_path),
    )

    exit_code = workdash_module.main(["--persistent-pane"])

    assert not config_path.exists(), "the dashboard pane must not create configuration"
    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.err == f"Error: Configuration file not found at {config_path}.\n"
    assert not captured.out


@pytest.mark.parametrize("path_is_set", [True, False], ids=["set-path", "unset-path"])
def test_first_run_replaces_private_gh_without_a_system_install(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    path_is_set: bool,
) -> None:
    config_path = tmp_path / "missing.json"
    private_bin = tmp_path / "bin"
    private_bin.mkdir()
    system_bin = tmp_path / "system-bin"
    system_bin.mkdir()
    gh = private_bin / "gh"
    for binary in (private_bin / "zellij", gh, system_bin / "claude"):
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
    gh.write_text("not an executable format\n", encoding="utf-8")

    original_path = str(system_bin) if path_is_set else None
    if path_is_set:
        monkeypatch.setenv("PATH", str(system_bin))
    else:
        monkeypatch.delenv("PATH", raising=False)
        monkeypatch.setattr(os, "confstr", lambda name: str(system_bin))
    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(workdash_module.launcher, "_WORKDASH_LOCAL_BIN", private_bin)

    from unittest.mock import MagicMock

    def run_mock(command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(
                command, 0, stdout=f"zellij {ZELLIJ_VERSION}\n", stderr=""
            )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    list_sessions = MagicMock(side_effect=run_mock)
    monkeypatch.setattr(workdash_module.launcher.subprocess, "run", list_sessions)

    def install_gh():
        gh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        return str(gh)

    monkeypatch.setattr(
        workdash_module,
        "configure",
        lambda **kwargs: config_module.configure(
            config_path,
            **kwargs,
            input_fn=lambda prompt: (
                "/bin/sh"
                if prompt.startswith("Open command")
                else "octocat"
                if prompt == "GitHub username: "
                else ""
            ),
            install_zellij_fn=lambda: str(private_bin / "zellij"),
            install_gh_fn=install_gh,
        ),
    )

    assert workdash_module.main([]) == 0
    output = capsys.readouterr().out
    assert f"Installed GitHub CLI to: {gh}" in output
    assert "Run 'workdash' again to start the dashboard." in output
    assert gh.read_text(encoding="utf-8").startswith("#!/bin/sh")
    assert os.environ.get("PATH") == original_path
    assert [call.args[0] for call in list_sessions.call_args_list] == [
        [str(private_bin / "zellij"), "list-sessions", "--no-formatting"],
        [str(private_bin / "zellij"), "--version"],
    ]


def test_main_does_not_configure_again_when_the_config_file_exists(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    save_config(WorkdashConfig(github_username="testuser"), config_path)
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(workdash_module, "load_config", lambda: load_config(config_path))
    monkeypatch.setattr(
        workdash_module,
        "configure",
        lambda **kwargs: pytest.fail("an existing config must not be reconfigured"),
    )
    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    exit_code = _run_tui_pane(monkeypatch)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "missing configuration fields" in captured.err
    assert "workdash --configure" in captured.err


def test_main_reports_a_dangling_config_symlink_without_running_the_wizard(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    config_path = tmp_path / "config-link.json"
    config_path.symlink_to(tmp_path / "missing.json")
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(workdash_module, "load_config", lambda: load_config(config_path))
    monkeypatch.setattr(
        workdash_module,
        "configure",
        lambda **kwargs: pytest.fail("a dangling config symlink must not start the wizard"),
    )
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert workdash_module.main([]) == 1
    assert "workdash --configure" in capsys.readouterr().err
    assert config_path.is_symlink()
    assert not config_path.exists()


@pytest.mark.parametrize(
    ("config", "expected_fields"),
    [
        (
            WorkdashConfig(),
            "github_username, open, analysis_viewer, repositories, workdir, "
            "todo_repository, agents, conversational_agent",
        ),
        (
            replace(_VALID_CONFIG, agents={}, conversational_agent=""),
            "agents, conversational_agent",
        ),
        (replace(_VALID_CONFIG, conversational_agent=""), "conversational_agent"),
    ],
    ids=["incomplete", "no-agents", "upgrade-missing-conversational-agent"],
)
def test_main_exits_with_error_when_config_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config: WorkdashConfig,
    expected_fields: str,
) -> None:
    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setattr(workdash_module, "load_config", lambda: config)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert workdash_module.main([]) == 1

    error = capsys.readouterr().err
    prefix = "Error: missing configuration fields: "
    fields = next(
        line.removeprefix(prefix) for line in error.splitlines() if line.startswith(prefix)
    )
    assert fields == expected_fields
    assert "--configure" in error


@pytest.mark.parametrize(
    ("config", "diagnostic"),
    [
        (replace(_VALID_CONFIG, open_command=""), "missing configuration fields: open"),
        (replace(_VALID_CONFIG, open_command="   "), "missing configuration fields: open"),
        (
            replace(_VALID_CONFIG, open_command="open 'broken"),
            "invalid configuration fields: open: No closing quotation",
        ),
        (
            replace(
                _VALID_CONFIG,
                agents={**_VALID_CONFIG.agents, "pi": AgentConfig(launch="pi 'broken")},
            ),
            "invalid configuration fields: agents.pi.launch: No closing quotation",
        ),
    ],
    ids=["no-opener", "blank-opener", "malformed-opener", "malformed-agent"],
)
def test_main_rejects_invalid_commands_before_zellij_wrapping(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config: WorkdashConfig,
    diagnostic: str,
) -> None:
    def run(command, **kwargs):
        if command == ["/usr/bin/zellij", "--version"]:
            return subprocess.CompletedProcess(command, 0, f"zellij {ZELLIJ_VERSION}\n", "")
        assert command in [
            ["/usr/bin/gh", "auth", "status"],
            ["/usr/bin/zellij", "list-sessions", "--no-formatting"],
        ]
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(workdash_module, "load_config", lambda: config)
    execvp = MagicMock()
    backend = MagicMock()
    monkeypatch.setattr(os, "execvp", execvp)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", backend)

    assert workdash_module.main([]) == 1

    execvp.assert_not_called()
    backend.assert_not_called()
    error = capsys.readouterr().err
    assert diagnostic in error
    assert "workdash --configure" in error
    assert "Traceback" not in error


@pytest.mark.parametrize(
    ("argv", "expected_endpoint", "expected_payload"),
    [
        (["list"], "list", {"refresh": False}),
        (["list", "--json"], "list", {"refresh": False}),
        (["list", "--refresh"], "list", {"refresh": True}),
        (["info"], "info", {"panes": "work"}),
        (["ready", "any"], "ready", {"scope": "any"}),
        (["ready", "owner/repo#42", "--json"], "ready", {"scope": "owner/repo#42"}),
        (["ready", "owner/repo", "--json"], "ready", {"scope": "owner/repo"}),
        (
            ["terminal", "owner/repo#ISSUE-1", "--json"],
            "terminal",
            {"target": "owner/repo#ISSUE-1"},
        ),
        (
            ["todo", "Fix it", "--target", "owner/repo"],
            "todo",
            {"text": "Fix it", "target": "owner/repo"},
        ),
        (
            [
                "todo",
                "Fix it",
                "--target",
                "owner/repo",
                "--body",
                "  Details\n\nMore context\n",
                "--json",
            ],
            "todo",
            {"text": "Fix it", "target": "owner/repo", "body": "  Details\n\nMore context\n"},
        ),
        (["close", "terminal_23"], "pane/close", {"pane_id": "terminal_23"}),
        (["info", "--all"], "info", {"panes": "all"}),
        (
            ["analyze", "owner/repo#ISSUE-1", "--agent", "codex"],
            "analyze",
            {"target": "owner/repo#ISSUE-1", "agent": "codex"},
        ),
        (
            ["code", "owner/repo#ISSUE-1", "--agent", "pi"],
            "code",
            {"target": "owner/repo#ISSUE-1", "agent": "pi"},
        ),
        (["read", "terminal_23"], "pane/content", {"pane_id": "terminal_23", "full": False}),
        (
            ["read", "terminal_23", "--full"],
            "pane/content",
            {"pane_id": "terminal_23", "full": True},
        ),
        (
            ["write", "terminal_23", "continue"],
            "pane/send",
            {"pane_id": "terminal_23", "data": "continue", "raw": False},
        ),
        (
            ["write", "terminal_23", "continue", "--raw"],
            "pane/send",
            {"pane_id": "terminal_23", "data": "continue", "raw": True},
        ),
    ],
)
@pytest.mark.parametrize(
    ("host", "environment_host", "host_position"),
    [
        ("127.0.0.1", None, None),
        ("192.0.2.10", None, "after"),
        ("dashboard.lan", None, "after"),
        ("127.0.0.1:19876", "127.0.0.1:19876", None),
        ("dashboard.lan:1234", "127.0.0.1:19876", "before"),
        ("dashboard.lan:1234", "127.0.0.1:19876", "after"),
    ],
)
def test_main_server_backed_commands_are_pure_http_clients(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path,
    host: str,
    environment_host: str | None,
    host_position: str | None,
    argv: list[str],
    expected_endpoint: str,
    expected_payload: dict[str, object],
) -> None:
    requests: list[tuple[str, dict[str, object]]] = []
    analysis_path = tmp_path / "missing-analysis.md"
    ready_item = {
        "id": "owner/repo#PR-51",
        "type": "pr",
        "title": "Fix the parser",
        "url": "https://github.com/owner/repo/pull/51",
        "action": "address_review",
        "reasons": ["address_review", "fix_ci"],
        "issue_id": "owner/repo#ISSUE-42",
    }

    repository_ready_item = {
        "id": "owner/repo#ISSUE-1",
        "type": "issue",
        "title": "Implement the parser",
        "url": "https://github.com/owner/repo/issues/1",
        "action": "implement",
        "reasons": ["implement"],
        "issue_id": "owner/repo#ISSUE-1",
    }
    if argv == ["ready", "owner/repo", "--json"]:
        monkeypatch.setenv("PATH", str(tmp_path))
        ready_item = repository_ready_item

    list_result = {
        "items": [
            {
                "id": "owner/repo#ISSUE-42",
                "type": "issue",
                "display_type": "ISSUE",
                "kind": "tracked_issue",
                "repo": "owner/repo",
                "number": 42,
                "title": "Fix parser",
                "url": "https://github.com/owner/repo/issues/42",
                "created_at": "2026-02-01T00:00:00+00:00",
                "updated_at": "2026-02-02T00:00:00+00:00",
                "suggested": True,
                "analysis_available": False,
                "analysis_url": None,
            }
        ]
    }

    class FakeControlClient:
        def __init__(self, selected_host="127.0.0.1") -> None:
            assert selected_host == host

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            requests.append((endpoint, dict(payload or {})))
            if endpoint == "list":
                return list_result if "--json" in argv else {"items": []}
            if endpoint == "info":
                return {"session": "workdash", "panes": []}
            if endpoint == "ready":
                return {"scope": payload["scope"], "items": [ready_item]}
            if endpoint == "analyze":
                return {
                    "item_id": "owner/repo#ISSUE-1",
                    "path": str(analysis_path),
                    "url": "http://127.0.0.1:8765/api/items/owner/repo%23ISSUE-1/analysis",
                    "agent": "codex",
                    "cache_used": False,
                    "status": "generated",
                    "content_type": "text/markdown",
                    "file_name": "analysis.md",
                    "file_content": base64.b64encode(b"analysis body\n").decode("ascii"),
                }
            if endpoint == "code":
                return {
                    "status": "launched",
                    "item_id": "owner/repo#ISSUE-1",
                    "session": "workdash",
                    "agent": "pi",
                    "cwd": "/tmp/wt",
                    "pane_title": "code_owner_repo_1",
                    "pane_id": "terminal_1",
                }
            if endpoint == "terminal":
                return {
                    "item_id": "owner/repo#ISSUE-1",
                    "session": "workdash",
                    "cwd": "/tmp/wt",
                    "pane_title": "terminal_owner_repo_1",
                    "pane_id": "terminal_1",
                }
            if endpoint == "todo":
                return {
                    "item_id": "owner/repo#ISSUE-WT1",
                    "todo_repository": "me/todos",
                    "target": payload["target"],
                    "url": "https://example.com/1",
                }
            if endpoint == "pane/close":
                return {"pane_id": payload["pane_id"], "accepted": True}
            if endpoint == "pane/content":
                return {"pane_id": "terminal_23", "content": "ready\n", "full": payload["full"]}
            if endpoint == "pane/send":
                return {"pane_id": "terminal_23", "raw": payload["raw"], "accepted": True}
            raise AssertionError(f"unexpected endpoint: {endpoint}")

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)
    monkeypatch.setattr(
        workdash_module.GitHubClient,
        "check_authentication",
        lambda self: (_ for _ in ()).throw(AssertionError("unexpected GitHub preflight")),
    )
    monkeypatch.setattr(
        workdash_module,
        "load_config",
        lambda: (_ for _ in ()).throw(AssertionError("unexpected config load")),
    )
    monkeypatch.setattr(
        workdash_module,
        "WorkdashBackend",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected backend construction")
        ),
    )
    monkeypatch.setattr(
        workdash_module.launcher.zellij,
        "exec_zellij_wrapped_workdash",
        lambda _argv: (_ for _ in ()).throw(AssertionError("unexpected Zellij wrapper")),
    )

    def unexpected_app(*args, **kwargs):
        pytest.fail("Server-backed commands must not start the TUI")

    monkeypatch.setattr(workdash_module, "WorkdashApp", unexpected_app)

    if expected_endpoint in {"info", "code"}:
        monkeypatch.setenv("PATH", str(tmp_path))

    if environment_host is None:
        monkeypatch.delenv("WORKDASH_HOST", raising=False)
    else:
        monkeypatch.setenv("WORKDASH_HOST", environment_host)
    host_args = ["--host", host] if host_position else []
    command = host_args + argv if host_position == "before" else argv + host_args
    assert workdash_module.main(command) == 0

    output, stderr = capsys.readouterr()
    if expected_endpoint == "info":
        assert "Session: workdash" in output
        assert "gh CLI" not in output + stderr
    if expected_endpoint == "analyze":
        analysis_url = next(
            line.removeprefix("Analysis URL: ")
            for line in output.splitlines()
            if line.startswith("Analysis URL: ")
        )
        assert analysis_url == "http://127.0.0.1:8765/api/items/owner/repo%23ISSUE-1/analysis"
    assert requests == [(expected_endpoint, expected_payload)]
    if expected_endpoint == "list" and "--json" in argv:
        assert json.loads(output) == list_result
    if expected_endpoint == "ready" and "--json" in argv:
        assert json.loads(output) == {"scope": expected_payload["scope"], "items": [ready_item]}
    elif expected_endpoint == "ready":
        assert output == (
            "PR    owner/repo#PR-51             address_review       Fix the parser "
            "https://github.com/owner/repo/pull/51 [address_review,fix_ci] "
            "(issue owner/repo#ISSUE-42)\n"
        )
    if expected_endpoint == "terminal":
        assert json.loads(output) == {
            "item_id": "owner/repo#ISSUE-1",
            "session": "workdash",
            "cwd": "/tmp/wt",
            "pane_title": "terminal_owner_repo_1",
            "pane_id": "terminal_1",
        }
    if expected_endpoint == "todo" and "--json" in argv:
        assert json.loads(output) == {
            "item_id": "owner/repo#ISSUE-WT1",
            "todo_repository": "me/todos",
            "target": "owner/repo",
            "url": "https://example.com/1",
        }


@pytest.mark.parametrize(
    "argv",
    [
        ["list"],
        ["info"],
        ["ready", "any"],
        ["analyze", "owner/repo#ISSUE-1"],
        ["code", "owner/repo#ISSUE-1"],
        ["read", "terminal_23"],
        ["write", "terminal_23", "continue"],
        ["terminal", "owner/repo#ISSUE-1"],
        ["todo", "Fix the flaky test"],
    ],
)
def test_main_server_backed_command_reports_unreachable_server(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    refuse_connection = MagicMock(side_effect=ConnectionRefusedError)
    # The default address is loopback, so the client bypasses the proxy opener.
    monkeypatch.setattr(
        "urllib.request.build_opener",
        lambda *args, **kwargs: SimpleNamespace(open=refuse_connection),
    )
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    assert workdash_module.main(argv) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        "No Workdash server is reachable at 127.0.0.1:8765. Start one with `workdash`."
        in captured.err
    )
    refuse_connection.assert_called_once()


@pytest.mark.parametrize(
    "scope, status, code, message",
    [
        ("owner/repo#404", 404, "unknown_item", "No accessible issue matches 'owner/repo#404'."),
        ("owner/repo#PR-51", 400, "unsupported_item_type", "Ready requires an issue, not a PR."),
        ("not a scope", 400, "invalid_target", "'not a scope' is not a supported scope."),
        (
            "owner/repo",
            502,
            "github_error",
            "GitHub lookup for 'owner/repo' failed: HTTP 502: Bad Gateway",
        ),
        ("owner/repo", 503, "zellij_unavailable", "Failed to list Zellij panes"),
    ],
    ids=["missing-issue", "pull-request", "malformed-scope", "github-outage", "zellij-outage"],
)
def test_ready_cli_forwards_scope_and_reports_server_error(
    monkeypatch, capsys, scope, status, code, message
):
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    address = "dashboard.example:9876"
    requests = []

    def respond_with_error(request, *, timeout):
        requests.append((request.get_method(), request.full_url, json.loads(request.data)))
        body = json.dumps({"ok": False, "error": {"code": code, "message": message}})
        raise HTTPError(request.full_url, status, "Request failed", {}, io.BytesIO(body.encode()))

    monkeypatch.setattr("urllib.request.urlopen", respond_with_error)

    assert workdash_module.main(["ready", scope, "--json", "--host", address]) == 1

    assert requests == [("POST", f"http://{address}/api/v0/ready", {"scope": scope})]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Error: Workdash server at {address}: {message}\n"


def test_unreachable_server_reports_startup_guidance():
    import socket

    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        port = unavailable.getsockname()[1]
        client = workdash_module.WorkdashControlClient(f"127.0.0.1:{port}")
        with pytest.raises(workdash_module.WorkdashControlError) as error:
            client.request("info")
    assert "Start one with `workdash`." in str(error.value)


def test_main_analyze_human_output_formats_server_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    markdown_url = "http://127.0.0.1:8765/api/items/owner/repo%23ISSUE-1/analysis"
    html_url = f"{markdown_url}/html"

    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "analyze"
            assert payload == {"target": "owner/repo#ISSUE-1", "agent": None, "group": "epic"}
            return {
                "item_id": "owner/repo#ISSUE-1",
                "path": "/server/cache/analysis.md",
                "url": markdown_url,
                "markdown_url": markdown_url,
                "html_url": html_url,
                "agent": "codex",
                "cache_used": False,
                "status": "generated",
                "content_type": "text/markdown",
                "file_name": "analysis.md",
                "file_content": base64.b64encode(b"analysis body\n").decode("ascii"),
            }

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(["analyze", "owner/repo#ISSUE-1", "--group", "epic"]) == 0

    output = capsys.readouterr().out
    analysis_url = next(
        line.removeprefix("Analysis URL: ")
        for line in output.splitlines()
        if line.startswith("Analysis URL: ")
    )
    assert analysis_url == markdown_url
    assert html_url not in output
    assert "Item: owner/repo#ISSUE-1" in output
    assert "Agent: codex" in output
    assert "Status: generated" in output


def test_main_analyze_json_outputs_analysis_url_without_server_content_fields(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "analyze"
            assert payload == {"target": "https://github.com/owner/repo/issues/1", "agent": None}
            return {
                "item_id": "owner/repo#ISSUE-1",
                "path": "/server/cache/cached.md",
                "url": "http://127.0.0.1:8765/api/items/owner/repo%23ISSUE-1/analysis",
                "agent": "codex",
                "cache_used": True,
                "status": "cached",
                "content_type": "text/markdown",
                "file_name": "cached.md",
                "file_content": base64.b64encode(b"cached body\n").decode("ascii"),
            }

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert (
        workdash_module.main(["--json", "analyze", "https://github.com/owner/repo/issues/1"]) == 0
    )

    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "item_id": "owner/repo#ISSUE-1",
        "url": "http://127.0.0.1:8765/api/items/owner/repo%23ISSUE-1/analysis",
        "agent": "codex",
        "cache_used": True,
        "status": "cached",
    }


def test_main_analyze_json_reports_the_same_server_analysis_url_twice(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "analyze"
            assert payload == {"target": "owner/repo#ISSUE-1", "agent": "codex"}
            return {
                "item_id": "owner/repo#ISSUE-1",
                "path": "/server/cache/analysis.md",
                "url": "http://127.0.0.1:8765/api/items/owner/repo%23ISSUE-1/analysis",
                "agent": "codex",
                "cache_used": False,
                "status": "generated",
                "content_type": "text/markdown",
                "file_name": "owner_repo_ISSUE1.md",
                "file_content": base64.b64encode(b"analysis body\n").decode("ascii"),
            }

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert (
        workdash_module.main(["analyze", "owner/repo#ISSUE-1", "--agent", "codex", "--json"]) == 0
    )
    first_payload = json.loads(capsys.readouterr().out)
    assert (
        workdash_module.main(["analyze", "owner/repo#ISSUE-1", "--agent", "codex", "--json"]) == 0
    )
    second_payload = json.loads(capsys.readouterr().out)

    assert (
        first_payload
        == second_payload
        == {
            "item_id": "owner/repo#ISSUE-1",
            "url": "http://127.0.0.1:8765/api/items/owner/repo%23ISSUE-1/analysis",
            "agent": "codex",
            "cache_used": False,
            "status": "generated",
        }
    )


@pytest.mark.parametrize(
    ("response_fields", "expected_error"),
    [
        ({"url": None}, "missing the analysis url"),
        ({"url": 123}, "missing the analysis url"),
        ({"url": ""}, "missing the analysis url"),
    ],
)
def test_main_analyze_reports_invalid_content_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    response_fields: dict[str, object],
    expected_error: str,
) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "analyze"
            return {
                "item_id": "owner/repo#ISSUE-1",
                "path": "/server/cache/analysis.md",
                "url": "http://127.0.0.1:8765/api/items/owner/repo%23ISSUE-1/analysis",
                "agent": "codex",
                "cache_used": False,
                "status": "generated",
                "content_type": "text/markdown",
                "file_name": "analysis.md",
                **response_fields,
            }

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(["analyze", "owner/repo#ISSUE-1"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert expected_error in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("argv", "endpoint", "payload", "code", "message"),
    [
        (
            ["analyze", "owner/repo#ISSUE-1", "--agent", "vscode"],
            "analyze",
            {"target": "owner/repo#ISSUE-1", "agent": "vscode"},
            "unknown_agent",
            "Agent 'vscode' is not configured.",
        ),
        (
            ["analyze", "owner/repo#ISSUE-1", "--agent", "pi"],
            "analyze",
            {"target": "owner/repo#ISSUE-1", "agent": "pi"},
            "unsupported_agent",
            "Agent 'pi' cannot analyze: it has no analyze command.",
        ),
        (
            ["code", "owner/repo#ISSUE-1", "--agent", "aider"],
            "code",
            {"target": "owner/repo#ISSUE-1", "agent": "aider"},
            "unsupported_agent",
            "Agent 'aider' cannot code: it has no launch command.",
        ),
        (
            ["terminal", "owner/repo#ISSUE-99", "--json"],
            "terminal",
            {"target": "owner/repo#ISSUE-99"},
            "unknown_item",
            "No accessible GitHub issue or pull request matches 'owner/repo#ISSUE-99'.",
        ),
    ],
)
def test_main_item_command_reports_server_error(
    monkeypatch, capsys, argv, endpoint, payload, code, message
):
    client = MagicMock()
    client.request.side_effect = workdash_module.WorkdashControlError(code, message)
    monkeypatch.setattr(workdash_module, "WorkdashControlClient", MagicMock(return_value=client))

    assert workdash_module.main(argv) == 1

    client.request.assert_called_once_with(endpoint, payload)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Error: {message}\n"


@pytest.mark.parametrize(
    "target", ["https://gitlab.com/owner/repo.git", "https://codeberg.org/owner/repo.git"]
)
def test_main_todo_forwards_git_url_target_unchanged(monkeypatch, capsys, target):
    client = MagicMock()
    client.request.return_value = {
        "item_id": "owner/repo#ISSUE-WT110",
        "todo_repository": "testuser/todos",
        "target": target,
        "url": "https://github.com/testuser/todos/issues/110",
    }
    monkeypatch.setattr(workdash_module, "WorkdashControlClient", MagicMock(return_value=client))

    assert workdash_module.main(["todo", "Fix the flaky test", "--target", target]) == 0

    client.request.assert_called_once_with("todo", {"text": "Fix the flaky test", "target": target})
    assert {
        "Item: owner/repo#ISSUE-WT110",
        "Issue: https://github.com/testuser/todos/issues/110",
    } <= set(capsys.readouterr().out.splitlines())


@pytest.mark.parametrize(
    ("arguments", "expected_payload", "result", "expected_lines"),
    [
        (
            ["code", "owner/repo#ISSUE-1", "--agent", "pi", *flags],
            {"target": "owner/repo#ISSUE-1", "agent": "pi", **mode},
            {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "session": "workdash-main",
                "agent": "pi",
                "cwd": "/tmp/wt",
                "pane_title": "code_wt",
                "pane_id": "terminal_7",
            },
            [
                "Status: launched",
                "Item: owner/repo#ISSUE-1",
                "Agent: pi",
                "Session: workdash-main",
                "Tab: -",
                "Cwd: /tmp/wt",
                "Pane title: code_wt",
                "Pane id: terminal_7",
            ],
        )
        for flags, mode in [([], {}), (["--autostart"], {"autostart": True})]
    ]
    + [
        (
            ["code", "owner/repo#ISSUE-1", "--agent", "pi", "--autoclose"],
            {
                "target": "owner/repo#ISSUE-1",
                "agent": "pi",
                "autostart": True,
                "autoclose": True,
            },
            {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "session": "workdash-main",
                "agent": "pi",
                "cwd": "/tmp/wt",
                "pane_title": "code_wt",
                "pane_id": "terminal_7",
                "autoclose_enabled": True,
            },
            [
                "Status: launched",
                "Item: owner/repo#ISSUE-1",
                "Agent: pi",
                "Session: workdash-main",
                "Tab: -",
                "Cwd: /tmp/wt",
                "Pane title: code_wt",
                "Pane id: terminal_7",
                "Autoclose: enabled",
            ],
        ),
        (
            ["code", "owner/repo#ISSUE-1", "--agent", "pi", "--autoclose"],
            {
                "target": "owner/repo#ISSUE-1",
                "agent": "pi",
                "autostart": True,
                "autoclose": True,
            },
            {
                "status": "already_running",
                "item_id": "owner/repo#ISSUE-1",
                "session": "workdash-main",
                "agent": None,
                "cwd": "/tmp/wt",
                "pane_title": "code_wt",
                "pane_id": "terminal_7",
                "autoclose_enabled": False,
            },
            [
                "Status: already_running",
                "Item: owner/repo#ISSUE-1",
                "Agent: -",
                "Session: workdash-main",
                "Tab: -",
                "Cwd: /tmp/wt",
                "Pane title: code_wt",
                "Pane id: terminal_7",
                "Autoclose: not enabled",
            ],
        ),
    ],
)
def test_main_code_human_output_formats_the_server_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    expected_payload: dict[str, object],
    result: dict[str, object],
    expected_lines: list[str],
) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "code"
            assert payload == expected_payload
            return result

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(arguments) == 0

    assert capsys.readouterr().out.splitlines() == expected_lines


def test_main_code_json_outputs_server_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    response = {
        "status": "launched",
        "item_id": "owner/repo#ISSUE-1",
        "session": "workdash-main",
        "agent": "codex",
        "cwd": "/tmp/owner_repo_1",
        "pane_title": "code_owner_repo_1",
        "pane_id": "terminal_23",
        "tab_name": None,
    }

    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "code"
            assert payload == {
                "target": "https://github.com/owner/repo/issues/1",
                "agent": "codex",
            }
            return response

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert (
        workdash_module.main(
            ["code", "https://github.com/owner/repo/issues/1", "--agent", "codex", "--json"]
        )
        == 0
    )

    assert json.loads(capsys.readouterr().out) == response


def test_main_edit_sends_the_editor_to_the_server_and_prints_the_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    response = {
        "status": "launched",
        "item_id": "owner/repo#ISSUE-1",
        "session": "workdash-main",
        "editor": "vim",
        "cwd": "/tmp/owner_repo_1",
        "pane_title": "edit_owner_repo_1",
        "pane_id": "terminal_23",
    }

    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "edit"
            assert payload == {"target": "owner/repo#ISSUE-1", "editor": "vim"}
            return response

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(["edit", "owner/repo#ISSUE-1", "--editor", "vim"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "Status: launched",
        "Item: owner/repo#ISSUE-1",
        "Editor: vim",
        "Session: workdash-main",
        "Cwd: /tmp/owner_repo_1",
        "Pane title: edit_owner_repo_1",
        "Pane id: terminal_23",
    ]


def test_main_edit_reports_server_error(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "edit"
            assert payload == {"target": "owner/repo#ISSUE-1", "editor": "emacs"}
            raise workdash_module.WorkdashControlError(
                "unknown_editor",
                "Editor 'emacs' is not configured.",
            )

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(["edit", "owner/repo#ISSUE-1", "--editor", "emacs"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error: Editor 'emacs' is not configured.\n"


def test_main_code_reports_server_error_before_local_worktree(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "code"
            assert payload == {"target": "owner/repo#ISSUE-1", "agent": "vscode"}
            raise workdash_module.WorkdashControlError(
                "unknown_agent",
                "Agent 'vscode' is not configured.",
            )

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)
    monkeypatch.setattr(
        workdash_module,
        "ensure_worktree",
        lambda _workdir, _item: (_ for _ in ()).throw(AssertionError("unexpected worktree")),
    )

    assert workdash_module.main(["code", "owner/repo#ISSUE-1", "--agent", "vscode", "--json"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error: Agent 'vscode' is not configured.\n"


@pytest.mark.parametrize("content", ["visible output\nnext", "visible output\nnext\n"])
def test_main_read_human_output_prints_pane_content(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: str,
) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "pane/content"
            assert payload == {"pane_id": "terminal_23", "full": False}
            return {"pane_id": "terminal_23", "content": content, "full": False}

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(["read", "terminal_23"]) == 0

    assert capsys.readouterr().out == "visible output\nnext\n"


def test_main_read_json_outputs_server_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    response = {"pane_id": "terminal_23", "content": "history", "full": True}

    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "pane/content"
            assert payload == {"pane_id": "terminal_23", "full": True}
            return response

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(["read", "terminal_23", "--full", "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == response


def test_main_write_human_output_confirms_accepted_input(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "pane/send"
            assert payload == {"pane_id": "terminal_23", "data": "sample text", "raw": False}
            return {"pane_id": "terminal_23", "raw": False, "accepted": True}

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(["write", "terminal_23", "sample text"]) == 0

    assert capsys.readouterr().out == "Accepted input for terminal_23 (raw: no).\n"


@pytest.mark.parametrize("mode", ["--raw", "--no-enter"])
def test_main_write_json_outputs_server_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    response = {"pane_id": "terminal_23", "raw": True, "accepted": True}

    class FakeControlClient:
        def __init__(self, host="127.0.0.1") -> None:
            assert host == "127.0.0.1"

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            assert endpoint == "pane/send"
            assert payload == {"pane_id": "terminal_23", "data": "sample text", "raw": True}
            return response

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)

    assert workdash_module.main(["write", "terminal_23", "sample text", mode, "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == response


@pytest.mark.parametrize("json_output", [False, True], ids=["human", "json"])
def test_main_close_reports_accepted_pane(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], json_output: bool
) -> None:
    response = {"pane_id": "terminal_26", "accepted": True}
    client = MagicMock()
    client.request.return_value = response
    monkeypatch.setattr(workdash_module, "WorkdashControlClient", lambda host: client)

    assert workdash_module.main(["close", "terminal_26", *(["--json"] if json_output else [])]) == 0

    client.request.assert_called_once_with("pane/close", {"pane_id": "terminal_26"})
    output = capsys.readouterr().out
    if json_output:
        assert json.loads(output) == response
    else:
        assert output == "Accepted close for terminal_26.\n"


def test_main_info_human_output_formats_server_response(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = MagicMock()
    client.request.return_value = {
        "session": "workdash",
        "panes": [
            {
                "kind": kind,
                "pane_id": pane_id,
                "title": title,
                "cwd": "/tmp/wt",
                "command": command,
                "tab_name": "work",
                "state": "Running",
                "item": "owner/repo#ISSUE-1",
            }
            for kind, pane_id, title, command in (
                ("agent", "terminal_1", "code_owner_repo_1", "pi"),
                ("terminal", "terminal_2", "terminal_owner_repo_1", "bash"),
            )
        ],
    }
    monkeypatch.setattr(workdash_module, "WorkdashControlClient", lambda host: client)

    assert workdash_module.main(["info"]) == 0

    client.request.assert_called_once_with("info", {"panes": "work"})
    assert capsys.readouterr().out.splitlines() == [
        "Session: workdash",
        "agent    terminal_1 code_owner_repo_1 cwd=/tmp/wt command=pi tab=work "
        "state=Running item=owner/repo#ISSUE-1",
        "terminal terminal_2 terminal_owner_repo_1 cwd=/tmp/wt command=bash tab=work "
        "state=Running item=owner/repo#ISSUE-1",
    ]


@pytest.mark.parametrize(
    ("argv", "panes"),
    [
        (["info", "--json"], "work"),
        (["--json", "info"], "work"),
        (["info", "--all", "--json"], "all"),
    ],
)
def test_main_info_json_outputs_server_response(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str], panes: str
) -> None:
    response = {
        "session": "workdash",
        "panes": [
            {
                "session": "workdash",
                "tab_id": 7,
                "tab_name": "work",
                "pane_id": "terminal_1",
                "title": "code_owner_repo_1",
                "cwd": "/tmp/wt",
                "command": "pi",
                "kind": "agent",
                "state": "running",
                "item": "owner/repo#ISSUE-1",
            },
        ],
    }
    client = MagicMock()
    client.request.return_value = response
    monkeypatch.setattr(workdash_module, "WorkdashControlClient", lambda host: client)

    assert workdash_module.main(argv) == 0

    client.request.assert_called_once_with("info", {"panes": panes})
    assert json.loads(capsys.readouterr().out) == response


def test_main_configure_reports_invalid_listeners(monkeypatch, tmp_path, capsys):
    from workdash.config import configure

    path = tmp_path / "config.json"
    original = '{"listens": "127.0.0.2@127.0.0.4"}'
    path.write_text(original)
    monkeypatch.setattr(workdash_module, "configure", lambda **kwargs: configure(path))

    assert workdash_module.main(["--configure"]) == 1
    error = capsys.readouterr().err
    assert "listens" in error and "list" in error and str(path) in error
    assert path.read_text() == original


def test_main_configure_reports_an_unparsable_config_file_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from workdash.config import configure

    config_path = tmp_path / "config.json"
    config_path.write_text("{invalid json", encoding="utf-8")
    monkeypatch.setattr(workdash_module, "configure", lambda **kwargs: configure(config_path))

    exit_code = workdash_module.main(["--configure"])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("Error: Configuration at ")
    assert "is not valid JSON" in captured.err


def test_main_configure_runs_setup_and_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_called = False

    def fake_configure(*, github_client, create_only):
        nonlocal configure_called
        configure_called = True
        assert not create_only
        return _VALID_CONFIG

    monkeypatch.setattr(workdash_module, "configure", fake_configure)
    monkeypatch.setattr(
        workdash_module.GitHubClient,
        "check_authentication",
        lambda self: (_ for _ in ()).throw(AssertionError("unexpected gh preflight")),
    )

    exit_code = workdash_module.main(["--configure"])

    assert exit_code == 0
    assert configure_called


@pytest.mark.parametrize("argv", [["--help"], ["--version"]])
def test_main_help_and_version_exit_without_gh_preflight(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    monkeypatch.setattr(
        workdash_module.GitHubClient,
        "check_authentication",
        lambda self: (_ for _ in ()).throw(AssertionError("unexpected gh preflight")),
    )

    with pytest.raises(SystemExit) as error:
        workdash_module.main(argv)

    assert error.value.code == 0


@pytest.mark.parametrize(
    "inherited, host_flag, port",
    [(None, None, 8765), ("127.0.0.1:9432", None, 9432), (None, "127.0.0.1:9777", 9777)],
)
def test_main_outside_zellij_replaces_process_with_zellij(monkeypatch, inherited, host_flag, port):
    wrapper_calls: list[object] = []

    def fake_wrapper(argv, preflight, *, control_address):
        assert preflight()
        assert control_address == ("127.0.0.1", port)
        wrapper_calls.append(argv)
        raise SystemExit(0)

    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    if inherited is not None:
        monkeypatch.setenv("WORKDASH_HOST", inherited)
    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(
        workdash_module.launcher.zellij, "exec_zellij_wrapped_workdash", fake_wrapper
    )

    with pytest.raises(SystemExit):
        workdash_module.main(["--host", host_flag, "--refresh"] if host_flag else ["--refresh"])
    assert wrapper_calls == [["--refresh"]]


def test_main_reports_gh_authentication_failure_before_invalid_config_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def fake_run(*args, **kwargs):
        raise github_client_module.subprocess.CalledProcessError(1, ["gh", "auth", "status"])

    config_path = tmp_path / "config.json"
    config_path.write_text("{invalid json", encoding="utf-8")
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(workdash_module, "load_config", lambda: load_config(config_path))
    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    monkeypatch.setattr(github_client_module.subprocess, "run", fake_run)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    exit_code = workdash_module.main([])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "gh CLI is not authenticated" in captured.err
    assert "is not valid JSON" not in captured.err
    assert (
        "Run this command to authenticate the GitHub CLI used by workdash:\n"
        "  /usr/bin/gh auth login\n"
    ) in captured.err


@pytest.mark.parametrize("gh_installed", [False, True], ids=["missing-gh", "expired-auth"])
def test_main_outside_zellij_checks_gh_before_replacing_process(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh_installed,
) -> None:
    wrapper_calls: list[object] = []

    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setattr(
        github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh" if gh_installed else None
    )
    if gh_installed:
        monkeypatch.setattr(
            github_client_module.subprocess,
            "run",
            MagicMock(side_effect=subprocess.CalledProcessError(1, ["gh", "auth", "status"])),
        )
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(
        workdash_module.launcher.zellij,
        "exec_zellij_wrapped_workdash",
        lambda argv, preflight, *, control_address: (
            wrapper_calls.append(argv) if preflight() else None
        ),
    )

    exit_code = workdash_module.main([])

    assert exit_code == 1
    assert wrapper_calls == []
    assert (
        "gh CLI is not authenticated" if gh_installed else "gh CLI is not installed"
    ) in capsys.readouterr().err


def test_main_outside_zellij_reports_missing_zellij(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr("workdash.launcher.shutil.which", lambda cmd: None)

    exit_code = workdash_module.main([])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "zellij is not installed" in captured.err
    assert "--dependencies" in captured.err


def test_main_preserves_a_zellij_wrapper_error_when_config_access_is_denied(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import MagicMock

    monkeypatch.delenv("ZELLIJ", raising=False)
    config_path = MagicMock(spec=Path)
    config_path.lstat.side_effect = PermissionError("Configuration is inaccessible")
    monkeypatch.setattr(workdash_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(
        workdash_module.launcher.zellij,
        "exec_zellij_wrapped_workdash",
        MagicMock(side_effect=RuntimeError("Failed to list Zellij sessions")),
    )

    assert workdash_module.main([]) == 1
    assert capsys.readouterr().err == "Error: Failed to list Zellij sessions\n"


@pytest.fixture
def startup_zellij(monkeypatch):
    launcher = workdash_module.launcher
    monkeypatch.setattr(
        launcher.shutil, "which", lambda command: "/usr/bin/zellij" if command == "zellij" else None
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:9999")
    monkeypatch.setattr(
        workdash_module.WorkdashApp, "run", lambda *args, **kwargs: pytest.fail("dashboard started")
    )
    execvp = MagicMock(side_effect=SystemExit(0))
    monkeypatch.setattr(launcher.os, "execvp", execvp)
    sessions = MagicMock(return_value="workdash-9999 [Created now]\n")

    def run(command, **kwargs):
        if command == ["/usr/bin/zellij", "--version"]:
            return subprocess.CompletedProcess(command, 0, f"zellij {ZELLIJ_VERSION}\n", "")
        if command == ["/usr/bin/zellij", "action", "list-tabs"]:
            assert kwargs["env"]["ZELLIJ_SESSION_ID"] == "test-instance"
            return subprocess.CompletedProcess(command, 0, "", "")
        assert command == ["/usr/bin/zellij", "list-sessions", "--no-formatting"]
        return subprocess.CompletedProcess(command, 0, sessions(), "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    return sessions, execvp


@pytest.fixture
def deny_startup_config_access(monkeypatch, tmp_path):
    config_path = workdash_module.CONFIG_PATH
    lstat, path_open = Path.lstat, Path.open

    def denied_lstat(path):
        if path == config_path:
            raise PermissionError("Permission denied")
        return lstat(path)

    def denied_open(path, *args, **kwargs):
        if path == config_path or path.is_relative_to(tmp_path / "sessions"):
            raise PermissionError("Permission denied")
        return path_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", denied_lstat)
    monkeypatch.setattr(Path, "open", denied_open)


@pytest.mark.parametrize("config_state", ["invalid-json", "access-denied", "missing"])
def test_main_attaches_to_running_dashboard_without_usable_config(
    monkeypatch, capsys, request, startup_zellij, config_state
):
    _, execvp = startup_zellij
    config_path = workdash_module.CONFIG_PATH
    if config_state == "invalid-json":
        config_path.write_text("{invalid json", encoding="utf-8")
    elif config_state == "access-denied":
        request.getfixturevalue("deny_startup_config_access")
    else:
        config_path.unlink()

    probe = MagicMock(
        return_value={
            "session": "workdash-9999",
            "session_id": "test-instance",
            "socket_namespace": DashboardRecords().socket_namespace,
            "primary_address": "127.0.0.1:9999",
        }
    )
    monkeypatch.setattr(client_module, "probe_dashboard_session", probe)
    wizard = MagicMock()
    auth = MagicMock()
    monkeypatch.setattr(workdash_module, "configure", wizard)
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", auth)

    with pytest.raises(SystemExit) as exit_info:
        workdash_module.main([])

    assert exit_info.value.code == 0
    probe.assert_called_once_with("127.0.0.1:9999")
    execvp.assert_called_once_with(
        "/usr/bin/zellij", ["/usr/bin/zellij", "attach", "workdash-9999"]
    )
    wizard.assert_not_called()
    auth.assert_not_called()
    captured = capsys.readouterr()
    assert "options are ignored. Attaching..." in captured.out
    assert not captured.err
    if config_state == "missing":
        assert not config_path.exists()


def test_main_outside_zellij_reports_invalid_config_json(monkeypatch, capsys, startup_zellij):
    _, execvp = startup_zellij
    config_path = workdash_module.CONFIG_PATH
    config_path.write_text("{invalid json", encoding="utf-8")
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: load_config(config_path))

    assert workdash_module.main([]) == 1

    captured = capsys.readouterr()
    (line,) = (captured.out + captured.err).splitlines()
    assert line.startswith(f"Error: Configuration at {config_path} is not valid JSON:")
    execvp.assert_not_called()


def test_main_outside_zellij_reports_layout_build_failure(monkeypatch, capsys, startup_zellij):
    sessions, execvp = startup_zellij
    sessions.return_value = ""
    monkeypatch.setattr(
        workdash_module.WorkdashCommands,
        "_preflight_dashboard",
        lambda self: WorkdashConfig(
            agents={"test": AgentConfig(launch="test")}, conversational_agent="test"
        ),
    )
    monkeypatch.setattr(
        workdash_module.launcher,
        "render_prompt",
        MagicMock(side_effect=OSError(errno.EACCES, "Permission denied")),
    )

    assert workdash_module.main([]) == 1
    assert (
        "Error: Failed to start Workdash for 'workdash-9999': [Errno 13] Permission denied"
        in capsys.readouterr().err
    )
    execvp.assert_not_called()


@pytest.mark.parametrize("zellij_available", [True, False], ids=["no-dashboard", "no-zellij"])
def test_main_outside_zellij_reports_denied_config_access(
    monkeypatch, capsys, startup_zellij, deny_startup_config_access, zellij_available
):
    sessions, execvp = startup_zellij
    wizard = MagicMock()
    monkeypatch.setattr(workdash_module, "configure", wizard)
    if not zellij_available:
        monkeypatch.setattr(workdash_module.launcher.shutil, "which", lambda command: None)

    assert workdash_module.main([] if zellij_available else []) == 1

    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err == (
        f"Error: Cannot inspect configuration at {workdash_module.CONFIG_PATH}: Permission denied\n"
    )
    assert sessions.call_count == int(zellij_available)
    execvp.assert_not_called()
    wizard.assert_not_called()


@pytest.mark.parametrize("address_state", ["indeterminate", "version-mismatch"])
def test_main_refuses_to_start_at_an_unusable_dashboard_address(
    monkeypatch, capsys, startup_zellij, address_state
):
    _, execvp = startup_zellij
    address = "127.0.0.1:9999"
    monkeypatch.setattr(client_module, "probe_dashboard_session", probe_dashboard_session)
    if address_state == "indeterminate":
        status, code, message = 404, "not_found", "No such endpoint."
    else:
        status, code, message = (
            403,
            "version_mismatch",
            "Workdash client version differs from dashboard version; restart the dashboard.",
        )

    def open_info(request, timeout=None):
        assert request.full_url == f"http://{address}/api/v0/info"
        body = json.dumps({"ok": False, "error": {"code": code, "message": message}})
        raise HTTPError(request.full_url, status, message, {}, io.BytesIO(body.encode()))

    # The address is loopback, so the client bypasses the proxy opener.
    monkeypatch.setattr(
        client_module.urllib.request,
        "build_opener",
        lambda *args, **kwargs: SimpleNamespace(open=open_info),
    )

    assert workdash_module.main([]) == 1

    captured = capsys.readouterr()
    assert not captured.out
    assert address in captured.err
    if address_state == "indeterminate":
        assert "Cannot tell whether a Workdash dashboard is running" in captured.err
    else:
        assert "version" in captured.err and "restart the dashboard" in captured.err
        assert "Cannot tell" not in captured.err
    execvp.assert_not_called()


def test_tui_refuses_an_address_served_by_a_foreign_session(monkeypatch, capsys, startup_zellij):
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-9999")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setattr(
        client_module,
        "probe_dashboard_session",
        lambda _: {
            "session": "workdash-9900",
            "session_id": "other",
            "primary_address": "127.0.0.1:9999",
        },
    )
    auth = MagicMock()
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", auth)
    assert workdash_module.main([]) == 1
    error = capsys.readouterr().err
    assert "workdash-9900" in error and "127.0.0.1:9999" in error
    auth.assert_not_called()


def test_tui_refuses_a_session_created_by_an_older_zellij(monkeypatch, capsys) -> None:
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-9999")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:9999")
    monkeypatch.delenv("ZELLIJ_SESSION_ID", raising=False)
    assert workdash_module.main([]) == 1
    error = capsys.readouterr().err
    assert f"requires Zellij {ZELLIJ_VERSION} or later" in error
    assert "workdash-9999" in error
    assert "workdash --dependencies" in error


@pytest.mark.parametrize("owner", ["workdash-9999", "workdash-9900"], ids=["same", "foreign"])
def test_main_tui_leaves_pane_unchanged_if_a_dashboard_starts_during_preflight(
    monkeypatch, capsys, startup_zellij, owner
):
    _, execvp = startup_zellij
    address = "127.0.0.1:9999"
    session = "workdash-9999"
    owners = {}

    def authenticate(self):
        owners[address] = {
            "session": owner,
            "session_id": "test-instance",
            "socket_namespace": DashboardRecords().socket_namespace,
            "primary_address": address,
        }

    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", session)
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setenv("ZELLIJ_PANE_ID", "3")
    monkeypatch.setattr(client_module, "probe_dashboard_session", owners.get)
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", authenticate)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module.WorkdashBackend, "load_items", lambda self, **kw: ([], {}))
    launch = MagicMock(return_value=0)
    monkeypatch.setattr(workdash_module, "_launch_dashboard", launch)

    status = workdash_module.main([])

    execvp.assert_not_called()
    app_module.WorkdashControlServer.return_value.start.assert_not_called()
    captured = capsys.readouterr()
    if owner == session:
        assert status == 0
        launch.assert_called_once()
    else:
        assert status == 1
        launch.assert_not_called()
        assert owner in captured.err and address in captured.err


@pytest.mark.parametrize(
    "location, local_session",
    [
        pytest.param("outside", "running", id="no-serving-dashboard-outside-zellij"),
        pytest.param("inside", "running", id="no-serving-dashboard-inside-zellij"),
        pytest.param("outside", "exited", id="exited-local-session"),
    ],
)
def test_main_runs_first_time_setup_when_it_cannot_attach(
    monkeypatch, capsys, startup_zellij, location, local_session
):
    sessions, execvp = startup_zellij
    config_path = workdash_module.CONFIG_PATH
    config_path.unlink()
    if location == "inside":
        monkeypatch.setenv("ZELLIJ", "0")
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-9999")
        monkeypatch.setenv("ZELLIJ_PANE_ID", "3")
        monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    if local_session == "exited":
        sessions.return_value = "workdash-9999 [Created now] (EXITED - attach to resurrect)\n"
    probe = MagicMock(return_value=None)
    monkeypatch.setattr(client_module, "probe_dashboard_session", probe)

    def configure(*, github_client, create_only):
        assert create_only
        save_config(_VALID_CONFIG, config_path)

    monkeypatch.setattr(workdash_module, "configure", configure)

    assert workdash_module.main([]) == 0

    assert load_config(config_path) == _VALID_CONFIG
    captured = capsys.readouterr()
    assert "Run 'workdash' again to start the dashboard." in captured.out
    assert not captured.err
    probe.assert_called_once_with("127.0.0.1:9999")
    assert sessions.call_count == (0 if location == "inside" else 1)
    execvp.assert_not_called()


@pytest.mark.parametrize(
    "tool, expected_tokens",
    [
        ("claude", ["claude"]),
        ("codex", ["codex"]),
        ("pi", ["pi", "--no-tips"]),
    ],
)
def test_main_launch_callback_dispatches_agent_command_tokens_per_tool(
    monkeypatch: pytest.MonkeyPatch, tool: str, expected_tokens: list[str]
) -> None:
    captured_callback: dict[str, object] = {}
    agent_calls: list[tuple[str, str, list[str] | None, str | None]] = []
    item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="t",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
        url="https://example.com/1",
    )

    class FakeBackend:
        def toggle_pin(self, item):
            return False

        def __init__(self, config=None, **kwargs) -> None:
            from workdash.github_client import GitHubClient

            self.github_client = GitHubClient()
            self.analysis_cache = type(
                "_C", (), {"build_analysis_path": staticmethod(lambda _i: "/x")}
            )()

        def load_items(self, progress_callback=None):
            return [item], {}

        def analyze_item(self, _item, tool="codex"):
            return None

        def include_item_by_url(self, _url, _existing):
            return None

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            captured_callback["launch"] = kwargs["launch_callback"]

        def run(self, *, mouse: bool) -> None:
            return None

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    from gh_work_state_fake import install_fake_github

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)
    monkeypatch.setattr(control_module, "ensure_worktree", lambda _wd, _item, **kwargs: "/tmp/wt")
    monkeypatch.setattr(control_module, "get_merge_base", lambda _path, **kwargs: None)
    monkeypatch.setattr(
        control_module,
        "prepare_launch_agent_prompt",
        lambda *args, **kwargs: "PROMPT",
    )

    panes: list[dict[str, object]] = []

    def fake_launch_agent_context(
        repo, prompt, agent_command_tokens=None, *, zellij_session=None, group=None
    ):
        agent_calls.append((repo, prompt, agent_command_tokens, zellij_session))
        panes.append({"id": 4, "title": "code_wt", "pane_cwd": repo})
        return SimpleNamespace(
            session=zellij_session,
            pane_id="terminal_4",
            pane_title="code_wt",
            cwd=repo,
        )

    monkeypatch.setattr(
        control_module.agent_execution.executor, "launch", fake_launch_agent_context
    )
    monkeypatch.setattr(
        control_module.launcher.zellij, "load_zellij_panes", lambda _session: list(panes)
    )
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda _wd, _item, **kwargs: None)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    code_calls: list[dict[str, object]] = []
    real_code = control_module.WorkdashSession.code

    def spy_code(self, **kwargs):
        code_calls.append(kwargs)
        return real_code(self, **kwargs)

    monkeypatch.setattr(control_module.WorkdashSession, "code", spy_code)

    assert _run_tui_pane(monkeypatch) == 0

    result = captured_callback["launch"](item, tool, False)

    # The launch callback passes the TUI's autostart answer through, always unsupervised.
    captured_callback["launch"](item, tool, True)
    assert [(call["autostart"], call["autoclose"]) for call in code_calls] == [
        (False, False),
        (True, False),
    ]
    assert agent_calls == [("/tmp/wt", "PROMPT", expected_tokens, "workdash-19876")]
    assert (result["status"], result["pane_id"]) == ("launched", "terminal_4")


def test_main_launch_callback_raises_on_unknown_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_callback: dict[str, object] = {}
    item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="t",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
        url="https://example.com/1",
    )

    class FakeBackend:
        def toggle_pin(self, item):
            return False

        def __init__(self, config=None, **kwargs) -> None:
            from workdash.github_client import GitHubClient

            self.github_client = GitHubClient()
            self.analysis_cache = type(
                "_C", (), {"build_analysis_path": staticmethod(lambda _i: "/x")}
            )()

        def load_items(self, progress_callback=None):
            return [item], {}

        def analyze_item(self, _item, tool="codex"):
            return None

        def include_item_by_url(self, _url, _existing):
            return None

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            captured_callback["launch"] = kwargs["launch_callback"]

        def run(self, *, mouse: bool) -> None:
            return None

    monkeypatch.setattr(github_client_module.shutil, "which", lambda cmd: "/usr/bin/gh")
    _auth_status_succeeds(monkeypatch)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)
    monkeypatch.setattr(control_module, "ensure_worktree", lambda _wd, _item, **_kwargs: "/tmp/wt")
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")

    assert _run_tui_pane(monkeypatch) == 0

    with pytest.raises(
        control_module.WorkdashControlError, match="Agent 'bogus' is not configured"
    ):
        captured_callback["launch"](item, "bogus", False)


def test_print_work_items_prefixes_suggested_title_with_marker(
    capsys: pytest.CaptureFixture[str],
) -> None:
    created_at = datetime(2026, 2, 1, tzinfo=UTC)
    suggested = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=7,
        title="Suggested issue",
        created_at=created_at,
        updated_at=created_at,
        url="https://example.com/issues/7",
    )
    other = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=8,
        title="Other item",
        created_at=created_at,
        updated_at=created_at,
        url="https://example.com/pull/8",
    )

    _print_work_items(
        [suggested, other],
        {(WorkItemType.ISSUE, "owner/repo", 7): "*"},
    )

    output_lines = capsys.readouterr().out.strip().splitlines()
    assert output_lines[0].endswith("2026-02-01 * Suggested issue")
    assert output_lines[1].endswith("2026-02-01 Other item")


def test_print_work_items_uses_review_label_for_review_requested_pr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    created_at = datetime(2026, 2, 1, tzinfo=UTC)
    review_item = WorkItem(
        kind=WorkItemKind.REVIEW_REQUESTED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=9,
        title="Review this",
        created_at=created_at,
        updated_at=created_at,
        url="https://example.com/pull/9",
    )

    _print_work_items([review_item], {})

    output_line = capsys.readouterr().out.strip()
    assert output_line.startswith("REVIEW")
    assert "owner/repo#REVIEW-9" in output_line


@pytest.mark.parametrize(
    "listener",
    [
        "",
        "127.0.0.2",
        "127.0.0.2@",
        "127.0.0.2@192.0.2.1,",
        "127.0.0.2@client.lan",
        "0.0.0.0@192.0.2.1",
        "*@192.0.2.1",
        "dashboard.lan:9000@192.0.2.1",
    ],
)
def test_invalid_configured_listeners_abort_startup(monkeypatch, capsys, listener):
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-19876")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(
        workdash_module, "load_config", lambda: replace(_VALID_CONFIG, listens=(listener,))
    )
    assert workdash_module.main([]) == 1
    assert "listens" in capsys.readouterr().err


def test_environment_address_and_explicit_host_precedence(monkeypatch, capsys):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    assert workdash_module._parse_args(["list"]).host == "127.0.0.1:19876"
    assert workdash_module._parse_args(["--host", "example.org", "list"]).host == "example.org"
    assert (
        workdash_module._parse_args(["list", "--host", "example.org:1234"]).host
        == "example.org:1234"
    )
    monkeypatch.setenv("WORKDASH_HOST", "bad:port")
    assert workdash_module._parse_args(["list", "--host", "example.org"]).host == "example.org"
    with pytest.raises(SystemExit):
        workdash_module._parse_args(["list"])
    assert "WORKDASH_HOST" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["list"],
        ["info"],
        ["ready", "owner/repo"],
        ["analyze", "item"],
        ["code", "item"],
        ["terminal", "item"],
        ["todo", "text"],
        ["read", "pane"],
        ["write", "pane", "text"],
        ["close", "pane"],
    ],
)
def test_all_clients_accept_host_on_either_side(monkeypatch, args):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    assert workdash_module._parse_args(args).host == "127.0.0.1:19876"
    monkeypatch.setenv("WORKDASH_HOST", "bad:port")
    assert workdash_module._parse_args(["--host", "example.org", *args]).host == "example.org"
    assert (
        workdash_module._parse_args([*args, "--host", "example.org:1234"]).host
        == "example.org:1234"
    )


@pytest.mark.parametrize("port", [None, 18765])
def test_main_show_config_json_reports_agents_and_resolved_server(monkeypatch, capsys, port):
    if port is None:
        monkeypatch.delenv("WORKDASH_HOST", raising=False)
    else:
        monkeypatch.setenv("WORKDASH_HOST", f"127.0.0.1:{port}")
    config = replace(
        _VALID_CONFIG,
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "pi": AgentConfig(launch="pi"),
        },
    )

    monkeypatch.setattr(workdash_module, "load_config", lambda: config)

    assert workdash_module.main(["show-config", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "agents": {"analyze": ["codex"], "code": ["codex", "pi"]},
        "conversational_agent_command": ["codex"],
        "editors": [],
        "server": {"host": "127.0.0.1", "port": port or 8765},
        "workdir": "~/wrk",
    }


def test_address_validation_and_host_only_default(monkeypatch, capsys):
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    assert control_module.server_address() == ("127.0.0.1", 8765)
    monkeypatch.setenv("WORKDASH_HOST", "dashboard.lan")
    with pytest.raises(ValueError, match="WORKDASH_HOST"):
        control_module.server_address()
    assert workdash_module._parse_args(["list", "--host", "example.org"]).host == "example.org"
    monkeypatch.setenv("WORKDASH_HOST", "localhost:invalid")
    with pytest.raises(SystemExit):
        workdash_module.main(["list"])
    error = capsys.readouterr().err
    assert "WORKDASH_HOST" in error and "localhost:invalid" in error
    assert control_module.server_address("dashboard.lan") == ("dashboard.lan", 8765)


@pytest.mark.parametrize("value", ["", ":1234", "localhost:", "localhost:0", "localhost:65536"])
@pytest.mark.parametrize("explicit", [False, True])
def test_cli_rejects_invalid_control_addresses(monkeypatch, capsys, value, explicit):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:9876" if explicit else value)
    args = ["list", "--host", value] if explicit else ["list"]
    with pytest.raises(SystemExit):
        workdash_module.main(args)
    error = capsys.readouterr().err
    assert ("--host" if explicit else "WORKDASH_HOST") in error
    assert repr(value) in error


@pytest.mark.parametrize(
    "args",
    [
        ["show-config"],
        ["--configure"],
        ["branchdiff"],
        ["branchinfo"],
        ["--configure", "list"],
    ],
)
def test_host_is_rejected_for_nonclient_commands(monkeypatch, capsys, args):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:9999")
    monkeypatch.setattr(
        workdash_module, "WorkdashCommands", lambda **kwargs: pytest.fail("command was executed")
    )
    monkeypatch.setattr(workdash_module, "configure", lambda: pytest.fail("setup was executed"))
    with pytest.raises(SystemExit) as error:
        workdash_module.main(["--host", "127.0.0.1:9001", *args])
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert "--host" in message and "client" in message


def test_startup_serves_each_dashboard_with_its_own_state_and_session(monkeypatch):
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        addresses = [f"127.0.0.1:{sock.getsockname()[1]}" for sock in (first, second)]
    names = [f"workdash-{address.rsplit(':', 1)[1]}" for address in addresses]
    items = [[replace(_issue(number=i), title=f"Issue {i}")] for i in (1, 2)]
    markers = [compute_suggestion_markers(rows) for rows in items]
    dashboards = []

    class Dashboard:
        def __init__(self, **kwargs):
            dashboards.append(kwargs)

        def run(self, *, mouse):
            if len(dashboards) == 1:
                with monkeypatch.context() as other:
                    other.setenv("ZELLIJ_SESSION_NAME", names[1])
                    other.setenv("WORKDASH_HOST", addresses[1])
                    assert _run_tui_pane(monkeypatch) == 0
                return

            for index, (address, name, dashboard) in enumerate(zip(addresses, names, dashboards)):
                session = dashboard["session"]
                assert dashboard["work_items"] is session.work_items
                assert dashboard["suggestion_markers"] is session.suggestion_markers
                assert session.suggestion_markers == markers[index]
                client = client_module.WorkdashControlClient(address)
                info = client.request("info", {"panes": "none"})
                assert info["session"] == name
                assert info["addresses"] == [address]
                assert [row["title"] for row in client.request("list")["items"]] == [
                    items[index][0].title
                ]

    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", names[0])
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setenv("WORKDASH_HOST", addresses[0])

    def check_authentication(self):
        if dashboards:
            # Even if the environment changes during startup, keep the address already checked.
            os.environ["WORKDASH_HOST"] = addresses[0]

    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", check_authentication)
    monkeypatch.setattr(client_module, "probe_dashboard_session", probe_dashboard_session)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(
        workdash_module.launcher.zellij, "list_workdash_sessions", lambda: [names[0]]
    )
    monkeypatch.setattr(
        workdash_module.launcher.zellij,
        "exec_zellij_wrapped_workdash",
        lambda *args, **kwargs: pytest.fail("inside Zellij, do not wrap or attach"),
    )
    loads = iter(zip(items, markers))
    backend = SimpleNamespace(
        load_items=lambda **kwargs: next(loads), toggle_pin=lambda item: False
    )
    monkeypatch.setattr(workdash_module, "WorkdashBackend", lambda **kwargs: backend)
    monkeypatch.setattr(app_module, "WorkdashControlServer", WorkdashControlServer)
    monkeypatch.setattr(workdash_module, "WorkdashApp", Dashboard)

    assert _run_tui_pane(monkeypatch) == 0
    assert len(dashboards) == 2


def test_startup_reports_an_occupied_server_address_before_running_tui(monkeypatch, capsys):
    def bind_occupied(host, port, app):
        assert (host, port) == ("127.0.0.1", 18765)
        raise OSError(errno.EADDRINUSE, os.strerror(errno.EADDRINUSE))

    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-18765")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:18765")
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    backend = SimpleNamespace(load_items=lambda **kwargs: ([], {}), toggle_pin=lambda item: False)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", lambda **kwargs: backend)
    app = MagicMock()
    monkeypatch.setattr(workdash_module, "WorkdashApp", app)
    monkeypatch.setattr(app_module, "WorkdashControlServer", WorkdashControlServer)
    monkeypatch.setattr(app_module, "make_server", bind_occupied)

    assert _run_tui_pane(monkeypatch) != 0
    error = capsys.readouterr().err
    assert "Cannot bind Workdash server at 127.0.0.1:18765" in error
    assert os.strerror(errno.EADDRINUSE) in error
    assert "WORKDASH_HOST" in error
    app.return_value.run.assert_not_called()


def test_server_inside_zellij_requires_current_session_name(monkeypatch, capsys):
    backend = MagicMock()
    backend.load_items.return_value = ([], {})
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", lambda **kwargs: backend)
    monkeypatch.setattr(
        workdash_module.launcher.zellij,
        "list_workdash_sessions",
        lambda: pytest.fail("must not select another session"),
    )
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    monkeypatch.delenv("ZELLIJ_SESSION_NAME", raising=False)
    assert workdash_module.main([]) == 1
    assert "Cannot determine the current Zellij session" in capsys.readouterr().err


def test_version_writes_to_stdout_without_preflight(monkeypatch, capsys):
    monkeypatch.setenv("WORKDASH_HOST", "invalid:port")
    monkeypatch.setattr(
        workdash_module.GitHubClient,
        "check_authentication",
        lambda self: pytest.fail("unexpected preflight"),
    )
    with pytest.raises(SystemExit) as error:
        workdash_module.main(["--version"])
    assert error.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == f"workdash {workdash_module.__version__}\n"
    assert captured.err == ""


def test_workdash_control_skill_examples_are_valid_commands_and_explain_code_claims() -> None:
    skill = (Path(__file__).parents[1] / "skills/workdash-control/SKILL.md").read_text()
    examples = [
        shlex.split(line, comments=True)[1:]
        for block in re.findall(r"```bash\n(.*?)```", skill, re.DOTALL)
        for line in block.splitlines()
        if line.startswith("workdash ")
    ]

    assert {argv[0] for argv in examples} >= {
        "code",
        "list",
        "info",
        "ready",
        "dispatch",
        "read",
        "write",
        "close",
    }
    for argv in examples:
        workdash_module._parse_args(argv)
    # The live code pane is the claim, so agents must learn to reuse it.
    assert "already_running" in skill
    assert "no `workdash claim` command" in skill
    with pytest.raises(SystemExit):
        workdash_module._parse_args(["claim", "owner/repo#1"])
    # Agents must learn both CLI launch modes and that nothing is merged.
    assert any(argv[0] == "code" and "--autostart" in argv for argv in examples)
    for text in (
        "`workdash code ITEM` uses the plan-first briefing by default",
        "plan-first briefing",
        "resumes that pull request in place",
        "merge conflicts, or failing CI",
        "`no_checks`",
        "never as CI passed",
        "Nothing is injected into it",
        "never merges a pull request or closes an issue",
    ):
        assert text in " ".join(skill.split())
    assert "--autoclose" not in skill
    # Ready previews issue-only dispatch, which supervises one selected task.
    for text in (
        "Pull requests are never ready items",
        "issues with actionable authored pull",
        "No ready work found.",
        "status=no_ready_task",
        "actual `pane_id`",
        "never start one yourself",
    ):
        assert text in skill
    assert "autocode" not in skill


def test_code_group_is_forwarded_to_remote_server_and_reports_actual_tab(monkeypatch, capsys):
    class Client:
        def __init__(self, host):
            assert host == "dashboard.lan"

        def request(self, endpoint, payload):
            assert endpoint == "code"
            assert payload == {
                "target": "owner/repo#1",
                "agent": None,
                "group": "epic",
            }
            return {
                "status": "already_running",
                "item_id": "owner/repo#ISSUE-1",
                "agent": None,
                "session": "server",
                "cwd": "/repo",
                "pane_title": "code_repo",
                "pane_id": "terminal_1",
                "tab_name": "actual",
            }

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", Client)
    assert (
        workdash_module.main(["code", "owner/repo#1", "--group", "epic", "--host", "dashboard.lan"])
        == 0
    )
    assert "Tab: actual" in capsys.readouterr().out


def test_interactive_diff_prepares_worktree_with_session_git(monkeypatch, tmp_path) -> None:
    address = "127.0.0.1:19876"
    session = "workdash-19876"
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", session)
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setenv("WORKDASH_HOST", address)
    monkeypatch.setenv("WORKDASH_SESSION_ADDRESS", address)
    git = MagicMock()
    git.find_worktree_for_branch.return_value = None
    git.local_branch_exists.return_value = True
    launch_pane = MagicMock()
    config = replace(_VALID_CONFIG, workdir=str(tmp_path))

    def run_dashboard(app, *, mouse):
        async def open_diff():
            async with app.run_test() as pilot:
                footer = app.query_one("#status-footer", Static)
                await pilot.press("e", "1")
                expected = "Opened diff for issue owner/repo#1."
                for _ in range(60):
                    if footer.render().plain == expected:
                        break
                    await asyncio.sleep(0.05)
                assert footer.render().plain == expected

        asyncio.run(open_diff())

    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: config)
    monkeypatch.setattr(
        workdash_module.WorkdashBackend, "load_items", lambda self, **kwargs: ([_issue()], {})
    )
    monkeypatch.setattr(control_module, "GitHelper", MagicMock(return_value=git))
    monkeypatch.setattr(workdash_module.launcher.zellij, "launch_pane", launch_pane)
    monkeypatch.setattr(workdash_module.WorkdashApp, "run", run_dashboard)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("real subprocess"))

    assert _run_tui_pane(monkeypatch) == 0
    worktree = tmp_path / "worktrees" / "owner_repo_1"
    cwd, command = launch_pane.call_args.args
    assert cwd == str(worktree)
    assert shlex.split(command[2]) == ["workdash", "branchdiff"]
    git.create_worktree.assert_called_once_with(
        tmp_path / "base" / "owner_repo", worktree, "issue-1", "origin/HEAD"
    )


@pytest.mark.parametrize("failing", [False, True])
def test_tui_records_the_serving_dashboard_for_its_session(monkeypatch, failing) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    address = f"127.0.0.1:{port}"
    session = f"workdash-{port}"
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", session)
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setenv("WORKDASH_HOST", address)
    monkeypatch.setattr(app_module, "WorkdashControlServer", WorkdashControlServer)
    with DashboardRecords().dashboard_registration(
        DashboardRecord(session, os.getpid(), address), previous=None
    ):
        pass
    monkeypatch.setenv("ZELLIJ_PANE_ID", "3")
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    backend = MagicMock()
    backend.load_items.return_value = ([], {})
    monkeypatch.setattr(
        workdash_module.WorkdashCommands,
        "_load_config_and_backend",
        lambda self: (_VALID_CONFIG, backend),
    )
    recorded = []

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            pass

        def run(self, *, mouse) -> None:
            info = client_module.WorkdashControlClient().request("info", {"panes": "none"})
            assert info["session"] == session
            recorded.append((DashboardRecords().load(session), info["addresses"][0]))
            if failing:
                raise RuntimeError("dashboard crashed")

    monkeypatch.setattr(workdash_module, "WorkdashApp", FakeApp)
    with pytest.raises(RuntimeError, match="dashboard crashed") if failing else nullcontext():
        assert _run_tui_pane(monkeypatch) == 0

    [(record, primary_address)] = recorded
    assert record == DashboardRecord(
        session=session, pid=os.getpid(), address=primary_address, pane_id="3"
    )
    assert DashboardRecords().load(session) == DashboardRecord(
        session=session, pid=None, address=primary_address
    )


@pytest.mark.parametrize("during_preflight", [True, False], ids=["during-preflight", "after-bind"])
def test_tui_refuses_a_record_changed_during_startup(monkeypatch, capsys, during_preflight):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    address = f"127.0.0.1:{port}"
    session = f"workdash-{port}"
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", session)
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setenv("WORKDASH_HOST", address)
    monkeypatch.setenv("WORKDASH_SESSION_ADDRESS", address)
    records = DashboardRecords()
    with records.dashboard_registration(
        DashboardRecord(session, os.getpid(), address), previous=None
    ):
        pass
    path = next(dashboard_record.SESSIONS_DIR.rglob(f"{session}.json"))
    updated = DashboardRecord(session, os.getpid(), address, pane_id="7")

    def replace_record():
        raw = json.loads(path.read_text())
        raw["dashboard"].update(pid=updated.pid, pane_id=updated.pane_id)
        path.write_text(json.dumps(raw))

    def authenticate(self):
        if during_preflight:
            replace_record()

    def start(server):
        start_server(server)
        if not during_preflight:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                replace_record()

    start_server = WorkdashControlServer.start
    monkeypatch.setattr(WorkdashControlServer, "start", start)
    monkeypatch.setattr(app_module, "WorkdashControlServer", WorkdashControlServer)
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", authenticate)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    backend = MagicMock()
    backend.load_items.return_value = ([], {})
    monkeypatch.setattr(
        workdash_module.WorkdashCommands,
        "_load_config_and_backend",
        lambda self: (_VALID_CONFIG, backend),
    )
    app = MagicMock()
    monkeypatch.setattr(workdash_module, "WorkdashApp", app)

    assert _run_tui_pane(monkeypatch) == 1
    assert "changed under you; retry" in capsys.readouterr().err
    assert records.load(session) == updated
    app.return_value.run.assert_not_called()

    with socket.socket() as replacement:
        replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        replacement.bind(("127.0.0.1", port))


def test_a_failed_record_write_stops_the_dashboard_server(monkeypatch, tmp_path) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    address = f"127.0.0.1:{port}"
    session = f"workdash-{port}"
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", session)
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setenv("WORKDASH_HOST", address)
    monkeypatch.setattr(app_module, "WorkdashControlServer", WorkdashControlServer)
    unwritable = tmp_path / "record-file"
    unwritable.write_text("")
    monkeypatch.setattr("workdash.dashboard_record.SESSIONS_DIR", unwritable / "sessions")
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    backend = MagicMock()
    backend.load_items.return_value = ([], {})
    monkeypatch.setattr(
        workdash_module.WorkdashCommands,
        "_load_config_and_backend",
        lambda self: (_VALID_CONFIG, backend),
    )
    app = MagicMock()
    monkeypatch.setattr(workdash_module, "WorkdashApp", app)

    with pytest.raises(OSError):
        _run_tui_pane(monkeypatch)

    app.return_value.run.assert_not_called()
    with socket.socket() as replacement:
        replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        replacement.bind(("127.0.0.1", port))


@pytest.mark.parametrize(
    "config_missing, address_source",
    [
        pytest.param(False, None, id="configured"),
        pytest.param(True, None, id="config-moved-aside"),
        pytest.param(True, "equivalent", id="inherited-with-zero-padded-port"),
        pytest.param(True, "record", id="remembered-at-another-address"),
        pytest.param(True, "env", id="inherited-at-another-address"),
        pytest.param(True, "invalid", id="invalid-inherited-address"),
    ],
)
def test_main_inside_zellij_observes_the_current_dashboard_address(
    monkeypatch, capsys, config_missing, address_source
) -> None:
    config_path = workdash_module.CONFIG_PATH
    if config_missing:
        config_path.unlink()
    auth = MagicMock(return_value=None)
    wizard = MagicMock()
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", auth)
    monkeypatch.setattr(workdash_module, "configure", wizard)
    monkeypatch.setattr(workdash_module, "load_config", lambda: _VALID_CONFIG)
    monkeypatch.setenv("ZELLIJ", "0")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-9999")
    monkeypatch.setenv("ZELLIJ_PANE_ID", "3")
    chosen_address = "127.0.0.1:9999"
    monkeypatch.setenv("WORKDASH_HOST", chosen_address)
    rejects_address = address_source in {"record", "env", "invalid"}
    original_address = "127.0.0.2:9999" if rejects_address else chosen_address
    record = None
    if address_source == "record":
        record = DashboardRecord("workdash-9999", None, original_address)
        with DashboardRecords().dashboard_registration(record, previous=None):
            pass
    elif address_source:
        if address_source == "invalid":
            original_address = "0.0.0.0:9999"
        elif address_source == "equivalent":
            original_address = "127.0.0.1:09999"
        monkeypatch.setenv("WORKDASH_SESSION_ADDRESS", original_address)
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    probe = MagicMock(
        return_value=(
            None
            if rejects_address
            else {
                "session": "workdash-9999",
                "session_id": "test-instance",
                "socket_namespace": DashboardRecords().socket_namespace,
                "primary_address": chosen_address,
            }
        )
    )
    monkeypatch.setattr(client_module, "probe_dashboard_session", probe)
    monkeypatch.setattr(
        workdash_module, "WorkdashApp", lambda **kwargs: pytest.fail("the dashboard must not start")
    )

    launch = MagicMock(return_value=0)
    monkeypatch.setattr(workdash_module, "_launch_dashboard", launch)

    status = workdash_module.main(["--refresh"])
    captured = capsys.readouterr()
    if rejects_address:
        assert status == 1
        assert original_address in captured.err
        if address_source == "invalid":
            assert "Invalid WORKDASH_SESSION_ADDRESS" in captured.err
        else:
            assert chosen_address in captured.err
        assert DashboardRecords().load("workdash-9999") == record
        probe.assert_not_called()
        launch.assert_not_called()
    else:
        assert status == 0
        launch.assert_called_once()
        probe.assert_called_with(chosen_address)
    wizard.assert_not_called()
    auth.assert_not_called()
    if config_missing:
        assert not config_path.exists()


def test_todo_close_json_uses_server(monkeypatch, capsys):
    result = {
        "item_id": "me/todos#ISSUE-42",
        "status": "closed",
        "url": "https://github.com/me/todos/issues/42",
    }
    requests = []

    class Client:
        def __init__(self, host):
            assert host == "dashboard.lan"

        def request(self, endpoint, payload):
            requests.append((endpoint, payload))
            return result

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", Client)
    assert (
        workdash_module.main(["todo", "--close", "#42", "--host", "dashboard.lan", "--json"]) == 0
    )
    assert requests == [("todo_close", {"item": "#42"})]
    assert json.loads(capsys.readouterr().out) == result


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--close", "42", "text"],
        ["--close", "42", "--target", "owner/repo"],
        ["--close", "42", "--body", "details"],
    ],
)
def test_todo_rejects_invalid_arguments(arguments, capsys):
    with pytest.raises(SystemExit) as error:
        workdash_module.main(["todo", *arguments])
    assert error.value.code == 2
    assert "todo requires TEXT or --close ITEM" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--server", "--direct", "--listen", "--session"])
def test_removed_flags_are_rejected(flag, capsys):
    with pytest.raises(SystemExit) as error:
        workdash_module.main([flag])
    assert error.value.code == 2
    assert f"unrecognized arguments: {flag}" in capsys.readouterr().err


def test_session_name_for_address_derives_the_name_from_the_port():
    assert control_module.session_name_for_address("127.0.0.1", 8765) == "workdash-8765"
    assert control_module.session_name_for_address("192.168.1.10", 9000) == "workdash-9000"
    assert control_module.session_name_for_address(
        "127.0.0.1", 8765
    ) != control_module.session_name_for_address("127.0.0.1", 8766)


def test_is_workdash_session_name_matches_only_derived_names():
    assert control_module.is_workdash_session_name("workdash-8765")
    assert not control_module.is_workdash_session_name("workdash-")
    assert not control_module.is_workdash_session_name("workdash-abc")
    assert not control_module.is_workdash_session_name("other-8765")


def test_format_short_item_label_shortens_urls_and_ids():
    assert (
        control_module.format_short_item_label("https://github.com/owner/repo/issues/42")
        == "owner/repo#42"
    )
    assert control_module.format_short_item_label("owner/repo#ISSUE-42") == "owner/repo#42"
    assert control_module.format_short_item_label("owner/repo#PR-7") == "owner/repo#PR-7"
    assert control_module.format_short_item_label("owner/repo") == "owner/repo"


@pytest.mark.parametrize(
    "args, diagnostic",
    [
        ([], "requires a Workdash Zellij session with WORKDASH_HOST"),
        (["--persistent-pane"], "requires a Workdash Zellij session with WORKDASH_HOST"),
        (["--host", "127.0.0.1:9001"], "--host is not a TUI option"),
    ],
)
def test_tui_requires_an_inherited_address(monkeypatch, capsys, args, diagnostic):
    def unexpected_start(*args):
        pytest.fail("Workdash tried to start without an inherited address")

    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-8765")
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    monkeypatch.setattr(workdash_module, "_run_dashboard_tui", unexpected_start)
    monkeypatch.setattr(workdash_module, "_launch_dashboard", unexpected_start)
    with pytest.raises(SystemExit) as error:
        workdash_module.main(args)
    assert error.value.code == 2
    assert diagnostic in capsys.readouterr().err


@pytest.mark.parametrize(
    "host, inherited, diagnostic",
    [
        ("dashboard.lan", False, "IPv4"),
        ("0.0.0.0:9001", False, "wildcard"),
        ("0.0.0.0:9001", True, "wildcard"),
    ],
)
def test_start_rejects_an_invalid_bind_address(monkeypatch, capsys, host, inherited, diagnostic):
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    if inherited:
        monkeypatch.setenv("WORKDASH_HOST", host)
    with pytest.raises(SystemExit) as error:
        workdash_module.main([] if inherited else ["--host", host])
    assert error.value.code == 2
    assert diagnostic in capsys.readouterr().err


# ----- workdash create CLI -----


_CREATE_RESULT = {
    "id": "owner/repo#ISSUE-42",
    "repo": "owner/repo",
    "number": 42,
    "title": "Root task",
    "url": "https://github.com/owner/repo/issues/42",
    "parent": None,
}


def _patch_create_client(monkeypatch, requests, result=_CREATE_RESULT, host="127.0.0.1"):
    class FakeControlClient:
        def __init__(self, selected_host="127.0.0.1") -> None:
            assert selected_host == host

        def request(self, endpoint: str, payload: dict[str, object] | None = None):
            requests.append((endpoint, dict(payload or {})))
            assert endpoint == "create"
            return dict(result)

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)


def test_main_create_reads_the_body_file_and_prints_the_created_issue(
    monkeypatch, capsys, tmp_path
):
    requests: list[tuple[str, dict[str, object]]] = []
    _patch_create_client(monkeypatch, requests)
    body_file = tmp_path / "plan.md"
    body_file.write_text("## Plan\n\n- step one\n- step two\n", encoding="utf-8")
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    assert (
        workdash_module.main(
            [
                "create",
                "none",
                "--repo",
                "owner/repo",
                "--title",
                "Root task",
                "--body-file",
                str(body_file),
            ]
        )
        == 0
    )

    assert requests == [
        (
            "create",
            {
                "parent": "none",
                "repo": "owner/repo",
                "title": "Root task",
                "body": "## Plan\n\n- step one\n- step two\n",
            },
        )
    ]
    output = capsys.readouterr().out
    assert output == (
        "Item: owner/repo#ISSUE-42\n"
        "Repo: owner/repo\n"
        "Title: Root task\n"
        "Parent: -\n"
        "Issue: https://github.com/owner/repo/issues/42\n"
    )


def test_main_create_json_outputs_the_server_response(monkeypatch, capsys, tmp_path):
    requests: list[tuple[str, dict[str, object]]] = []
    result = dict(_CREATE_RESULT, parent="owner/repo#23")
    _patch_create_client(monkeypatch, requests, result=result, host="dashboard.lan")
    body_file = tmp_path / "task.md"
    body_file.write_text("details\n", encoding="utf-8")
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    assert (
        workdash_module.main(
            [
                "create",
                "owner/repo#23",
                "--repo",
                "owner/repo",
                "--title",
                "Child task",
                "--body-file",
                str(body_file),
                "--json",
                "--host",
                "dashboard.lan",
            ]
        )
        == 0
    )

    assert requests[0][1]["parent"] == "owner/repo#23"
    assert requests[0][1]["body"] == "details\n"
    assert json.loads(capsys.readouterr().out) == result


def test_main_create_reads_the_body_from_stdin(monkeypatch, capsys, tmp_path):
    requests: list[tuple[str, dict[str, object]]] = []
    _patch_create_client(monkeypatch, requests)
    monkeypatch.setattr("sys.stdin", io.StringIO("piped body\nwith two lines\n"))
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    assert (
        workdash_module.main(
            ["create", "none", "--repo", "owner/repo", "--title", "T", "--body-file", "-"]
        )
        == 0
    )

    assert requests[0][1]["body"] == "piped body\nwith two lines\n"


@pytest.mark.parametrize(
    "argv",
    [
        ["create", "none", "--repo", "owner/repo", "--title", "   ", "--body-file", "x.md"],
        ["create", "none", "--repo", "owner/repo", "--title", "T", "--body-file", "missing.md"],
    ],
    ids=["blank-title", "missing-body-file"],
)
def test_main_create_rejects_invalid_local_input_without_contacting_the_server(
    argv, monkeypatch, capsys, tmp_path
):
    class NoServerClient:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pytest.fail("the CLI must not contact the server for invalid local input")

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", NoServerClient)
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    assert workdash_module.main(argv) == 1
    assert capsys.readouterr().err.startswith("Error:")


def test_main_create_rejects_a_whitespace_only_body_file(monkeypatch, capsys, tmp_path):
    class NoServerClient:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pytest.fail("the CLI must not contact the server for a blank body")

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", NoServerClient)
    body_file = tmp_path / "empty.md"
    body_file.write_text("  \n\n", encoding="utf-8")
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    assert (
        workdash_module.main(
            [
                "create",
                "none",
                "--repo",
                "owner/repo",
                "--title",
                "T",
                "--body-file",
                str(body_file),
            ]
        )
        == 1
    )
    assert "must not be empty" in capsys.readouterr().err


def test_main_create_rejects_a_non_utf8_body_file_without_a_traceback(
    monkeypatch, capsys, tmp_path
):
    class NoServerClient:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pytest.fail("the CLI must not contact the server for an unreadable body file")

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", NoServerClient)
    body_file = tmp_path / "bad.md"
    body_file.write_bytes(b"\xff\xfe\x00bad")
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    assert (
        workdash_module.main(
            [
                "create",
                "none",
                "--repo",
                "owner/repo",
                "--title",
                "T",
                "--body-file",
                str(body_file),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert captured.err.startswith("Error: Cannot read the body file")
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    "argv",
    [
        ["create", "--repo", "owner/repo", "--title", "T", "--body-file", "x.md"],
        ["create", "none", "--title", "T", "--body-file", "x.md"],
        ["create", "none", "--repo", "owner/repo", "--title", "T"],
    ],
    ids=["missing-parent", "missing-repo", "missing-body-file"],
)
def test_main_create_requires_parent_repo_title_and_body_file(argv, monkeypatch):
    class NoServerClient:
        def __init__(self, *args, **kwargs):
            pytest.fail("argparse must reject the invocation before any client exists")

    monkeypatch.setattr(workdash_module, "WorkdashControlClient", NoServerClient)
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    with pytest.raises(SystemExit) as error:
        workdash_module.main(argv)
    assert error.value.code == 2


def test_main_create_reports_unreachable_server_without_github_fallback(
    monkeypatch, capsys, tmp_path
):
    refuse_connection = MagicMock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(
        "urllib.request.build_opener",
        lambda *args, **kwargs: SimpleNamespace(open=refuse_connection),
    )
    body_file = tmp_path / "plan.md"
    body_file.write_text("details\n", encoding="utf-8")
    monkeypatch.delenv("WORKDASH_HOST", raising=False)

    assert (
        workdash_module.main(
            [
                "create",
                "none",
                "--repo",
                "owner/repo",
                "--title",
                "T",
                "--body-file",
                str(body_file),
            ]
        )
        == 1
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        "No Workdash server is reachable at 127.0.0.1:8765. Start one with `workdash`."
        in captured.err
    )
    refuse_connection.assert_called_once()


def test_main_block_posts_only_references_to_the_selected_host(monkeypatch, capsys):
    result = {
        "issue": {"id": "owner/repo#ISSUE-44", "url": "https://github.com/owner/repo/issues/44"},
        "blocked_by": {"id": "other/lib#ISSUE-43", "url": "https://github.com/other/lib/issues/43"},
        "status": "created",
    }
    requests = []

    def reply(request, timeout=None):
        requests.append((request.get_method(), request.full_url, json.loads(request.data)))
        response = io.BytesIO(json.dumps({"ok": True, "result": result}).encode())
        response.geturl = lambda: request.full_url
        return response

    monkeypatch.setattr(urllib.request, "urlopen", reply)
    no_github = MagicMock(side_effect=AssertionError("block must not use local GitHub access"))
    monkeypatch.setattr(workdash_module, "GitHubClient", no_github)
    monkeypatch.setattr(subprocess, "run", no_github)
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:9999")
    issue, blocker = "owner/repo#44", "https://github.com/other/lib/issues/43"

    assert (
        workdash_module.main(["block", issue, "--by", blocker, "--host", "dashboard.lan", "--json"])
        == 0
    )

    assert requests == [
        ("POST", "http://dashboard.lan:8765/api/v0/block", {"issue": issue, "blocked_by": blocker})
    ]
    assert json.loads(capsys.readouterr().out) == result
    no_github.assert_not_called()


@pytest.mark.parametrize("args", [["--by", "owner/repo#43"], ["owner/repo#44"]])
def test_main_block_requires_both_issue_references(monkeypatch, args):
    client = MagicMock(side_effect=AssertionError("invalid arguments must not contact the server"))
    monkeypatch.setattr(workdash_module, "WorkdashControlClient", client)

    with pytest.raises(SystemExit) as error:
        workdash_module.main(["block", *args])

    assert error.value.code == 2
    client.assert_not_called()


def test_in_session_start_restores_running_dashboard(monkeypatch, capsys):
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-9999")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setattr(workdash_module.launcher, "dashboard_is_running", lambda *a, **k: True)
    monkeypatch.setattr(
        workdash_module.launcher,
        "_dashboard_session_at",
        lambda *a: ("test-instance", "127.0.0.1:9999", "4"),
    )
    restore = MagicMock()
    monkeypatch.setattr(workdash_module.launcher.Zellij, "_restore_dashboard_assistant", restore)
    assert workdash_module._run_dashboard_tui(MagicMock(), ("127.0.0.1", 9999)) == 0
    restore.assert_called_once_with("workdash-9999", "127.0.0.1:9999", "4")


@pytest.mark.parametrize(
    "dashboard",
    [None, ("other-instance", "127.0.0.1:9999", "4"), ("test-instance", "127.0.0.1:9999", None)],
)
def test_in_session_start_does_not_restore_unverified_dashboard(monkeypatch, capsys, dashboard):
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "workdash-9999")
    monkeypatch.setenv("ZELLIJ_SESSION_ID", "test-instance")
    monkeypatch.setattr(workdash_module.launcher, "dashboard_is_running", lambda *a, **k: True)
    monkeypatch.setattr(workdash_module.launcher, "_dashboard_session_at", lambda *a: dashboard)
    restore = MagicMock()
    monkeypatch.setattr(workdash_module.launcher.Zellij, "_restore_dashboard_assistant", restore)

    assert workdash_module._run_dashboard_tui(MagicMock(), ("127.0.0.1", 9999)) == 0
    restore.assert_not_called()
    assert (
        "Warning: dashboard restoration failed: Cannot verify the running dashboard pane."
        in capsys.readouterr().out
    )
