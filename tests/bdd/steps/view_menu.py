"""Drive the dashboard view menu, using live panes for terminal viewers."""

import asyncio
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from contextlib import AsyncExitStack, ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from pytest_bdd import given, parsers, then, when
from textual.widgets import DataTable, Static

from test_zellij_integration import (
    ZELLIJ_TEST_CONFIG,
    _approve_workdash_plugin,
    _shared_socket_dir,
    live_zellij_session,
)
from view_fake import ISSUE_URL, issue_routes
from workdash import launcher
from workdash.config import WorkdashConfig
from workdash.tui.app import WorkdashApp

from .common import NOW_UTC, make_work_item, wait_for_ui


@given(parsers.parse('the dashboard has selected the issue "{title}"'))
def _selected_item(scenario_state, title):
    scenario_state["title"] = title


@given(parsers.parse('I have pressed Down to select the second issue "{title}"'))
def _second_item(scenario_state, title):
    scenario_state.update(title=title, select_second=True)


@given("my configured browser opens links outside the terminal")
def _external_browser(scenario_state):
    scenario_state["browser_needs_pane"] = False


@given("my configured browser needs its own terminal")
def _terminal_browser(scenario_state):
    scenario_state["browser_needs_pane"] = True


@when(parsers.parse("I press v then {key} on the dashboard"))
def _press_view_keys(scenario_state, key, tmp_path, request, monkeypatch):
    if key == "Escape" or (key == "o" and not scenario_state.get("browser_needs_pane")):
        _start_in_process_dashboard(scenario_state, request, monkeypatch)
        _choose_view_menu(scenario_state, "escape" if key == "Escape" else key)
        return

    home = tmp_path / "home"
    config_dir = home / ".config" / "workdash"
    config_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    zellij_config = tmp_path / "zellij.kdl"
    zellij_config.write_text(ZELLIJ_TEST_CONFIG)
    browser_log = tmp_path / "browser-url"
    browser = bin_dir / "test-browser"
    needs_pane = scenario_state.get("browser_needs_pane", False)
    browser.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$1" > {shlex.quote(str(browser_log))}\n'
        'printf "GitHub page: %s\\n" "$1"\n'
        "if [ -t 1 ]; then read -r _; fi\n"
    )
    browser.chmod(0o755)
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "github_username": "test",
                "open": str(browser),
                "open_needs_pane": needs_pane,
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {"test": {"launch": "sh"}},
                "conversational_agent": "test",
                "repositories": ["owner/repo"],
                "workdir": str(tmp_path),
                "todo_repository": "test/todos",
            }
        )
    )
    workdash = bin_dir / "workdash"
    workdash.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m workdash "$@"\n')
    workdash.chmod(0o755)

    issue_node = {
        "__typename": "Issue",
        "id": "ISSUE-12",
        "number": 12,
        "title": scenario_state["title"],
        "url": ISSUE_URL,
        "createdAt": "2026-02-20T00:00:00Z",
        "updatedAt": "2026-02-25T10:00:00Z",
        "state": "OPEN",
        "repository": {"nameWithOwner": "owner/repo"},
        "subIssuesSummary": {"total": 2},
    }
    preceding_title = "Update the docs"
    issue_nodes = [issue_node]
    if scenario_state.get("select_second"):
        issue_nodes.insert(
            0,
            {
                **issue_node,
                "id": "ISSUE-11",
                "number": 11,
                "title": preceding_title,
                "url": "https://github.com/owner/repo/issues/11",
                "updatedAt": "2026-02-26T10:00:00Z",
                "subIssuesSummary": {"total": 0},
            },
        )
    routes = issue_routes() | {
        "auth status": {},
        "search prs": [],
        "api graphql -f query={ assigned:": {"data": {"assigned": {"nodes": []}}},
        "api graphql -f query={ tracked:": {"data": {"tracked": {"nodes": issue_nodes}}},
        "api graphql -f query={ repository(": {"data": {"repository": {"issues": {"nodes": []}}}},
    }
    gh = bin_dir / "gh"
    # Dashboard startup calls gh repeatedly; don't import the Python test suite for each call.
    responses = "".join(
        f"  {shlex.quote(prefix)}*) printf '%s\\n' {shlex.quote(json.dumps(routes[prefix]))} ;;\n"
        for prefix in sorted(routes, key=len, reverse=True)
    )
    gh.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" --slurp "*) echo "unknown flag: --slurp" >&2; exit 1 ;; esac\n'
        'case "$*" in\n'
        '  "api graphql -f query=query ProjectIssue"*|"api graphql -f query=query IssueBlockers"*)\n'
        '    echo "HTTP 403" >&2; exit 1 ;;\n'
        f"{responses}"
        '  *) echo "Unexpected gh call: $*" >&2; exit 1 ;;\nesac\n'
    )
    gh.chmod(0o755)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    root = Path(__file__).resolve().parents[3]
    resources = ExitStack()
    request.addfinalizer(resources.close)
    sockets = resources.enter_context(_shared_socket_dir())
    for env_key, value in {
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "ZELLIJ_SOCKET_DIR": sockets.name,
        "WORKDASH_HOST": f"127.0.0.1:{port}",
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PYTHONPATH": str(root / "src"),
    }.items():
        monkeypatch.setenv(env_key, value)
    name = resources.enter_context(
        live_zellij_session(monkeypatch, config=zellij_config, name=f"workdash-{port}")
    )

    def run_action(*args, timeout=5):
        return subprocess.run(
            ["zellij", "--session", name, "action", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def action(*args):
        result = run_action(*args)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def wait_for_terminals(expected, predicate, *, timeout=12):
        deadline = time.monotonic() + timeout
        last = "no response"
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = run_action("list-panes", "--json", "--all", timeout=min(5, remaining))
            except subprocess.TimeoutExpired as error:
                last = f"timed out; stdout={error.stdout!r}; stderr={error.stderr!r}"
            else:
                last = (
                    f"exit={result.returncode}; stdout={result.stdout!r}; stderr={result.stderr!r}"
                )
                if result.returncode == 0:
                    try:
                        panes = json.loads(result.stdout)
                    except json.JSONDecodeError:
                        panes = None
                    if isinstance(panes, list):
                        terminals = [p for p in panes if not p["is_plugin"]]
                        if terminals and predicate(terminals):
                            return terminals
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        raise AssertionError(f"Session {name}: expected {expected}; last list-panes: {last}")

    def screen_containing(expected, *args, without=None, timeout=12, phase="view menu"):
        screen = error = ""
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = run_action("dump-screen", *args, timeout=min(5, remaining))
            except subprocess.TimeoutExpired as exc:
                error = f"dump-screen timed out: stdout={exc.stdout!r}; stderr={exc.stderr!r}"
            else:
                if result.returncode == 0:
                    screen = result.stdout
                    error = ""
                    if expected in screen and (without is None or without not in screen):
                        return screen
                else:
                    error = f"dump-screen exited {result.returncode}: {result.stderr}"
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        raise AssertionError(
            f"Session {name}: {phase} did not show {expected!r} with {without!r} absent "
            f"within {timeout}s; last action error: {error or 'none'}; last screen:\n{screen}"
        )

    (dashboard,) = wait_for_terminals("one startup terminal", lambda panes: len(panes) == 1)
    dashboard_id = f"terminal_{dashboard['id']}"
    action("write-chars", "--pane-id", dashboard_id, "workdash --persistent-pane")
    action("send-keys", "--pane-id", dashboard_id, "Enter")
    _approve_workdash_plugin(run_action)
    screen = screen_containing(
        "(v)iew", "--pane-id", dashboard_id, timeout=15, phase="dashboard startup"
    )
    title = scenario_state["title"]
    assert title in screen, screen
    if scenario_state.get("select_second"):
        assert preceding_title in screen and screen.index(preceding_title) < screen.index(title), (
            screen
        )
        action("send-keys", "--pane-id", dashboard_id, "Down")
    scenario_state.update(
        action=action,
        screen_containing=screen_containing,
        dashboard_id=dashboard_id,
        dashboard=dashboard,
        wait_for_terminals=wait_for_terminals,
        browser_log=browser_log,
    )
    _choose_view_menu(scenario_state, key)


def _start_in_process_dashboard(scenario_state, request, monkeypatch):
    browser = Mock(return_value=subprocess.CompletedProcess([], 0))
    viewer = Mock(return_value="terminal_1")
    monkeypatch.setattr(
        launcher, "subprocess", SimpleNamespace(**(vars(subprocess) | {"run": browser}))
    )
    monkeypatch.setattr(launcher.zellij, "open_viewer", viewer)
    config = WorkdashConfig(open_command="test-browser", open_needs_pane=False)
    items = [make_work_item(number=12, title=scenario_state["title"], url=ISSUE_URL)]
    if scenario_state.get("select_second"):
        items.insert(0, make_work_item(number=11, title="Update the docs", updated_at=NOW_UTC))
    session_name = "workdash-test"
    app = WorkdashApp(
        work_items=items,
        open_callback=lambda item: launcher.open_in_browser(
            item.url,
            config.open_command,
            needs_pane=config.open_needs_pane,
            zellij_session=session_name,
        ),
        view_callback=lambda item: launcher.open_item_document(
            item.url, zellij_session=session_name
        ),
    )
    runner = asyncio.Runner()
    dashboard = AsyncExitStack()
    request.addfinalizer(runner.close)
    request.addfinalizer(lambda: runner.run(dashboard.aclose()))

    async def start():
        pilot = await dashboard.enter_async_context(app.run_test(size=(120, 40)))
        if scenario_state.get("select_second"):
            assert app._selected_item().number == 11
            await pilot.press("down")
        assert app._selected_item().title == scenario_state["title"]
        return pilot

    scenario_state.update(
        runner=runner,
        pilot=runner.run(start()),
        browser=browser,
        viewer=viewer,
    )


@when("I open the selected item in my browser from the view menu")
def _open_selected_item(scenario_state):
    _choose_view_menu(scenario_state, "o")


def _choose_view_menu(scenario_state, choice):
    if pilot := scenario_state.get("pilot"):

        async def choose():
            await pilot.press("v")
            screen = "\n".join(strip.text for strip in pilot.app.screen._compositor.render_strips())
            assert "(o) open" in screen and "(v) view" in screen
            await pilot.press(choice)
            if choice == "o":
                footer = pilot.app.query_one("#status-footer", Static)
                await wait_for_ui(lambda: footer.render().plain.startswith("Opened issue "))

        scenario_state["runner"].run(choose())
        return

    action = scenario_state["action"]
    pane = ("--pane-id", scenario_state["dashboard_id"])
    action("send-keys", *pane, "v")
    menu = scenario_state["screen_containing"]("(o) open", *pane)
    assert "(v) view" in menu
    action("send-keys", *pane, choice)


@then(parsers.parse('I can read "{text}" in a floating viewer in this session'))
def _read_in_pane(scenario_state, text):
    dashboard_id = scenario_state["dashboard"]["id"]
    panes = scenario_state["wait_for_terminals"](
        "the dashboard and viewer terminals",
        lambda panes: len(panes) >= 2 and any(p["id"] == dashboard_id for p in panes),
    )
    (viewer,) = (p for p in panes if p["id"] != dashboard_id)
    assert viewer["is_floating"], viewer
    pane_id = f"terminal_{viewer['id']}"
    screen_containing = scenario_state["screen_containing"]
    screen_containing(text, "--pane-id", pane_id)
    screen_containing("(v)iew", "--pane-id", scenario_state["dashboard_id"])
    scenario_state["viewer_opened"] = True


@when("I press q in the viewer")
def _quit_viewer(scenario_state):
    scenario_state["action"]("send-keys", "q")


@then("I return to the dashboard")
def _return_to_dashboard(scenario_state):
    if pilot := scenario_state.get("pilot"):
        screen = "\n".join(strip.text for strip in pilot.app.screen._compositor.render_strips())
        assert "(v)iew" in screen and "View menu:" not in screen
        assert pilot.app.query_one("#work-items", DataTable).has_focus
        return
    if scenario_state.get("viewer_opened"):
        dashboard_id = scenario_state["dashboard"]["id"]
        scenario_state["wait_for_terminals"](
            "only the dashboard terminal after closing the viewer",
            lambda panes: [p["id"] for p in panes] == [dashboard_id],
            timeout=10,
        )
    scenario_state["screen_containing"]("(v)iew", without="View menu:")


@then("neither viewer opens")
def _nothing_opens(scenario_state):
    scenario_state["browser"].assert_not_called()
    scenario_state["viewer"].assert_not_called()


@then(parsers.parse('my browser opens "{url}"'))
def _browser_opens(scenario_state, url):
    if "pilot" in scenario_state:
        (request,) = scenario_state["browser"].call_args_list
        assert request.args == (["test-browser", url],)
        _return_to_dashboard(scenario_state)
        return
    log = scenario_state["browser_log"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if log.exists():
            opened_url = log.read_text().strip()
            if opened_url:
                assert opened_url == url, f"Expected browser to open {url}, got {opened_url}"
                scenario_state["screen_containing"](
                    "(v)iew", "--pane-id", scenario_state["dashboard_id"]
                )
                return
        time.sleep(0.05)
    raise AssertionError(f"The browser did not open {url}")


@then("the dashboard confirms that the item was opened")
def _opened_confirmation(scenario_state):
    footer = scenario_state["pilot"].app.query_one("#status-footer", Static)
    assert footer.render().plain == "Opened issue owner/repo#12."
    scenario_state["viewer"].assert_not_called()
