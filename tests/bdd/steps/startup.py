"""Step definitions for dashboard startup scenarios."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time

import pytest
from pytest_bdd import given, parsers, then, when

from test_zellij_integration import (
    _SHELL_READY,
    _free_dashboard_address,
    _private_socket_dir,
    _temporary_home,
    _wait_for_initial_pty_output,
    dashboard_address_recovery,
    dashboard_in_existing_session,
    dashboard_restart,
    is_vertical_tiled_split,
    live_zellij_session,
    running_dashboard_return,
)
from workdash.config import AgentConfig, WorkdashConfig, save_config
from workdash.control.client import WorkdashControlClient
from workdash.control.session import WorkdashControlError


@given("the GitHub CLI is installed but not authenticated")
def _gh_unauthenticated(scenario_state):
    scenario_state["gh_unauthenticated"] = True


@given(
    parsers.parse('the user has a tracked issue titled "{title}"'), target_fixture="startup_pane"
)
@given(
    "the current Zellij session inherits a custom `WORKDASH_HOST`", target_fixture="startup_pane"
)
def _startup_with_inherited_address(scenario_state, monkeypatch, tmp_path, title="Fix the issue"):
    yield from _startup_shell(
        title, scenario_state, monkeypatch, tmp_path, _free_dashboard_address()
    )


@given("the user is in a Zellij session with no `WORKDASH_HOST` set", target_fixture="startup_pane")
def _startup_without_inherited_address(scenario_state, monkeypatch, tmp_path):
    yield from _startup_shell("Fix the issue", scenario_state, monkeypatch, tmp_path, None)


def _startup_shell(title, scenario_state, monkeypatch, tmp_path, address):
    home = _temporary_home(tmp_path)
    save_config(
        WorkdashConfig(
            github_username="testuser",
            open_command="/bin/true",
            analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
            agents={"agent": AgentConfig(launch="sh -c 'exec sh -i'")},
            conversational_agent="agent",
            repositories=("owner/repo",),
            workdir=str(tmp_path),
            todo_repository="testuser/todos",
        ),
        tmp_path / "home" / ".config" / "workdash" / "config.json",
    )
    signed_in = tmp_path / "signed-in"
    if not scenario_state.get("gh_unauthenticated"):
        signed_in.touch()
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f'  "auth status") test -f {shlex.quote(str(signed_in))} ;;\n'
        f'  "auth login") touch {shlex.quote(str(signed_in))} ;;\n'
        "  *) exit 1 ;;\nesac\n"
    )
    gh.chmod(0o755)
    default_port = _free_dashboard_address().rsplit(":", 1)[1]
    script = tmp_path / "workdash"
    script.write_text(
        f"#!{sys.executable}\n"
        "from datetime import UTC, datetime\n"
        "import workdash.workdash as cli\n"
        "import workdash.control.session as control\n"
        f"control.SERVER_PORT = {default_port}\n"
        "from workdash.models import WorkItem, WorkItemKind, WorkItemType\n"
        "item = WorkItem(kind=WorkItemKind.TRACKED_ISSUE, item_type=WorkItemType.ISSUE, "
        f"repo='owner/repo', number=1, title={title!r}, created_at=datetime.now(UTC), "
        "updated_at=datetime.now(UTC), url='https://example.com/1')\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([item], {})\n"
        "raise SystemExit(cli.main())\n"
    )
    script.chmod(0o755)

    def action(*args):
        return subprocess.run(
            [shutil.which("zellij"), "--session", session, "action", *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout

    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    if address is None:
        monkeypatch.delenv("WORKDASH_HOST", raising=False)
    else:
        monkeypatch.setenv("WORKDASH_HOST", address)
    with live_zellij_session(monkeypatch, with_pty=True) as (session, fd):
        panes = json.loads(action("list-panes", "--json", "--all"))
        pane = next(p for p in panes if not p["is_plugin"])
        pane_id = f"terminal_{pane['id']}"
        (client,) = action("list-clients").splitlines()[1:]
        client_id = client.split()[0]

        def type_command(command):
            action("write-chars", "--pane-id", pane_id, command)
            action("send-keys", "--pane-id", pane_id, "Enter")

        def wait_for_text(text, *, dashboard=False):
            deadline = time.monotonic() + 15
            screen = ""
            while time.monotonic() < deadline:
                if dashboard:
                    panes = json.loads(action("list-panes", "--json", "--all"))
                    dashboard_panes = {
                        p["title"]: p
                        for p in panes
                        if not p["is_plugin"] and p["tab_name"] == "dashboard"
                    }
                    tui = dashboard_panes.get("workdash tui")
                    assistant = dashboard_panes.get("workdash assistant")
                    if len(dashboard_panes) != 2 or not (
                        tui and assistant and is_vertical_tiled_split(tui, assistant)
                    ):
                        time.sleep(0.1)
                        continue
                    dashboard_ids = {f"terminal_{pane['id']}" for pane in (tui, assistant)}
                    if any(
                        client == client_id and focused in dashboard_ids
                        for client, focused, *_ in (
                            row.split() for row in action("list-clients").splitlines()[1:]
                        )
                    ):
                        _wait_for_initial_pty_output(fd, text.encode(), timeout=5)
                        return
                    time.sleep(0.1)
                    continue
                screen = action("dump-screen", "--pane-id", pane_id)
                if text in screen:
                    return screen
                time.sleep(0.1)
            pytest.fail(
                f"Startup did not show {text!r}:\n{screen or action('dump-screen')}\n"
                f"{action('list-clients')}"
            )

        scenario_state["startup_session"] = session
        yield type_command, wait_for_text


@when("the user runs `workdash`")
@when("the user runs `workdash` in that session")
@when("the user runs `workdash` again")
def _user_starts_interactive_dashboard(startup_pane):
    type_command, _ = startup_pane
    type_command("workdash")


@then("the user can run `workdash info` from their shell without passing an address")
def _shell_reaches_dashboard(startup_pane, scenario_state):
    type_command, wait_for_text = startup_pane
    wait_for_text("Fix the issue", dashboard=True)
    type_command("workdash info")
    wait_for_text(f"Session: {scenario_state['startup_session']}")


@when("the user runs `workdash --host` with a custom address in that session")
def _start_with_host_option(startup_pane, scenario_state):
    type_command, _ = startup_pane
    address = scenario_state["startup_address"] = _free_dashboard_address()
    type_command(f"workdash --host {address}")


@then("the user can run `workdash info --host` at the custom address")
def _shell_reaches_dashboard_at_explicit_address(startup_pane, scenario_state):
    type_command, wait_for_text = startup_pane
    type_command(f"workdash info --host {scenario_state['startup_address']}")
    wait_for_text(f"Session: {scenario_state['startup_session']}")


@then("Workdash tells the user to sign in with `gh auth login`")
def _reports_gh_auth_required(startup_pane, tmp_path):
    _, wait_for_text = startup_pane
    screen = wait_for_text(f"{tmp_path / 'gh'} auth login")
    assert "gh CLI is not authenticated" in screen


@when("the user signs in with `gh auth login`")
def _sign_in_to_github(startup_pane):
    type_command, _ = startup_pane
    type_command("gh auth login")


@then(parsers.parse('the dashboard opens in the `dashboard` tab and shows "{title}"'))
def _dashboard_opens_showing_the_issue(title, startup_pane):
    _, wait_for_text = startup_pane
    wait_for_text(title, dashboard=True)


@given(
    "the dashboard is running in the session named after its address and the active tab is a work tab",
    target_fixture="dashboard_return",
)
def _dashboard_in_other_tab(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    with running_dashboard_return(tmp_path, new_last_input=True) as dashboard:
        yield dashboard


@given("the user has moved the configuration file aside", target_fixture="moved_config_path")
def _move_config_aside(dashboard_return, tmp_path):
    config = tmp_path / "home" / ".config" / "workdash" / "config.json"
    config.rename(config.with_suffix(".backup"))
    return config


@when(
    "the user runs `workdash --refresh` from another terminal and sends input there",
    target_fixture="returning_cli_output",
)
def _reattach_with_refresh(dashboard_return):
    output = dashboard_return["attach"]()
    dashboard_return["send_input_before_focus"]()
    return output


@then("Workdash reports that the new options are ignored")
def _return_reports_ignored_options(returning_cli_output):
    assert b"new options are ignored" in returning_cli_output


@when("the user presses `/` in the returning terminal")
def _press_filter_in_returning_terminal(dashboard_return):
    dashboard_return["press_filter"]()


@then("the filter opens in the original dashboard without starting a second dashboard")
def _original_dashboard_opens_filter(dashboard_return):
    dashboard_return["verify_original_dashboard"]()


@then("Workdash does not prompt for setup or recreate the configuration file")
def _return_does_not_run_setup(returning_cli_output, moved_config_path):
    assert b"Attaching..." in returning_cli_output
    assert b"Open command" not in returning_cli_output
    assert not moved_config_path.exists()


@pytest.fixture
def dashboard_lifecycle(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    with _private_socket_dir() as sockets, dashboard_restart(tmp_path, sockets) as lifecycle:
        yield lifecycle


@given("the user has configured a conversational agent")
@given("the user is outside Zellij and has configured a conversational agent")
def _before_first_launch(dashboard_lifecycle):
    """The isolated session is configured with a conversational agent."""


@when("the user starts a new Workdash session", target_fixture="original_panes")
@when("the user launches `workdash` from the terminal", target_fixture="original_panes")
def _launch_dashboard(dashboard_lifecycle):
    _, dashboard, agent = dashboard_lifecycle["launch_dashboard"]()
    return dashboard, agent


@then("the dashboard responds to `/` and the user types text in the conversational agent pane")
def _dashboard_and_agent_are_usable(dashboard_lifecycle, original_panes):
    dashboard, agent = original_panes
    dashboard_lifecycle["filter_items"](dashboard)
    dashboard_lifecycle["type_in"](agent, "work-in-progress")
    dashboard_lifecycle["wait_for_screen"](agent, "work-in-progress")


@when(
    "the user presses `q` in the dashboard and runs `workdash --debug` from another terminal",
    target_fixture="reopened_dashboard",
)
def _quit_and_reopen_dashboard(dashboard_lifecycle, original_panes, scenario_state):
    dashboard, _ = original_panes
    type_in = dashboard_lifecycle["type_in"]
    wait_for_screen = dashboard_lifecycle["wait_for_screen"]
    type_in(dashboard, "q")
    wait_for_screen(dashboard, "Ctrl+Q")
    type_in(dashboard, "draft=preserved; echo SHELL_READY", enter=True)
    wait_for_screen(dashboard, "SHELL_READY", whole_line=True)
    fd = dashboard_lifecycle["start"]("--debug")
    if not scenario_state.get("move_permission_granted"):
        dashboard_lifecycle["approve_move"](fd)
    return dashboard_lifecycle["dashboard_pane"]("--debug")


@then("the reopened dashboard is usable and the existing conversational agent pane remains open")
def _reopened_dashboard_preserves_agent_work(
    dashboard_lifecycle, original_panes, reopened_dashboard
):
    old_dashboard, agent = original_panes
    assert dashboard_lifecycle["dashboard_split"]() == (reopened_dashboard, agent)
    dashboard_lifecycle["filter_items"](reopened_dashboard)
    dashboard_lifecycle["wait_for_screen"](agent, "work-in-progress")
    _shell_kept_its_work(dashboard_lifecycle, old_dashboard, "preserved")


@then(
    "the `dashboard` tab contains the running `workdash tui` pane above the existing running `workdash assistant` pane"
)
def _restarted_dashboard_layout_with_original_agent(
    dashboard_lifecycle, original_panes, reopened_dashboard
):
    _, agent = original_panes
    assert dashboard_lifecycle["dashboard_split"]() == (reopened_dashboard, agent)


@then(
    "the `dashboard` tab contains the running `workdash tui` pane above the running `workdash assistant` pane"
)
@then(
    "the `dashboard` tab contains the reopened `workdash tui` pane above a new running `workdash assistant` pane using the configured conversational agent"
)
def _restarted_dashboard_layout(dashboard_lifecycle, original_panes, reopened_dashboard):
    old_dashboard, old_sibling = original_panes
    dashboard, assistant = dashboard_lifecycle["dashboard_split"]()
    assert dashboard == reopened_dashboard != old_dashboard
    assert assistant != old_sibling
    dashboard_lifecycle["filter_items"](dashboard)
    dashboard_lifecycle["wait_for"](
        dashboard_lifecycle["panes"],
        lambda panes: panes.get(old_dashboard, {}).get("tab_name") == "user",
        "former dashboard shell was not preserved in the user tab",
    )


@when(
    "the user opens another tab, closes the dashboard tab's agent pane, quits the dashboard, and runs `workdash --debug`",
    target_fixture="reopened_dashboard",
)
def _quit_and_reopen_alone_in_tab(dashboard_lifecycle, original_panes):
    dashboard, agent = original_panes
    action = dashboard_lifecycle["action"]
    # Keep Zellij alive even if restart removes the last pane in the dashboard tab.
    action("new-tab", "--name", "work")
    action("close-pane", "-p", agent)
    dashboard_lifecycle["type_in"](dashboard, "q")
    dashboard_lifecycle["wait_for_screen"](dashboard, "Ctrl+Q")
    fd = dashboard_lifecycle["start"]("--debug")
    dashboard_lifecycle["approve_move"](fd)
    return dashboard_lifecycle["dashboard_pane"]("--debug")


@given(
    "the dashboard is running at the selected address",
    target_fixture="address_recovery",
)
def _dashboard_at_selected_address(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    with _private_socket_dir() as sockets:
        yield from dashboard_address_recovery(tmp_path, sockets)


@when(
    "the user sets `WORKDASH_HOST` to a free address and reruns `workdash` from another terminal",
    target_fixture="second_dashboard",
)
def _start_second_dashboard_on_free_address(address_recovery):
    *_, start_second, verify_both = address_recovery
    return start_second()


@then(
    "`workdash info` reports the session named after the new port at the new address "
    "and the original session at the selected address"
)
def _both_dashboards_are_listed(address_recovery, second_dashboard):
    *_, verify_both = address_recovery
    verify_both(second_dashboard)


@given(
    "the user started Workdash with `--host` in an existing Zellij session and the assistant pane is closed",
    target_fixture="dashboard_before_rerun",
)
def _dashboard_without_assistant(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    other_address = _free_dashboard_address()
    with dashboard_in_existing_session(tmp_path, "custom", default_address=other_address) as (
        action,
        name,
        address,
        tui,
        assistant,
    ):
        tui_id = f"terminal_{tui['id']}"
        shell_id = next(
            f"terminal_{pane['id']}"
            for pane in json.loads(action("list-panes", "--json", "--all"))
            if pane["tab_id"] != tui["tab_id"] and not pane["is_plugin"]
        )
        action("rename-pane", "-p", tui_id, "renamed live dashboard")
        action("rename-pane", "-p", shell_id, "workdash tui")
        action("close-pane", "-p", f"terminal_{assistant['id']}")
        yield action, name, address, tui_id, shell_id, other_address


@when(
    parsers.parse(
        "the user reruns Workdash with a different address using `{option}` in the same session"
    ),
    target_fixture="requested_address",
)
def _rerun_at_another_address(dashboard_before_rerun, tmp_path, option):
    action, _, address, _, shell_id, other_address = dashboard_before_rerun
    (tmp_path / "check-info").touch()
    assert other_address != address
    command = (
        f"WORKDASH_HOST={other_address} workdash"
        if option == "WORKDASH_HOST"
        else f"workdash --host {other_address}"
    )
    action("write-chars", "--pane-id", shell_id, command)
    action("send-keys", "--pane-id", shell_id, "Enter")
    return other_address


@then("the original dashboard remains running at its original address above a new assistant pane")
def _dashboard_reused_at_original_address(dashboard_before_rerun, requested_address):
    action, name, address, tui_id, shell_id, _ = dashboard_before_rerun
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        panes = {
            f"terminal_{pane['id']}": pane
            for pane in json.loads(action("list-panes", "--json", "--all"))
            if not pane["is_plugin"]
        }
        tui = panes.get(tui_id)
        assistant = next((p for p in panes.values() if p["title"] == "workdash assistant"), None)
        if tui and assistant and is_vertical_tiled_split(tui, assistant):
            break
        time.sleep(0.1)
    else:
        pytest.fail("the original dashboard was not restored above the assistant")
    assert tui["tab_name"] == "dashboard"
    assert panes[shell_id]["tab_id"] != tui["tab_id"]
    assert not panes[shell_id]["exited"]
    assert WorkdashControlClient(address).request("info")["session"] == name
    with pytest.raises(WorkdashControlError) as error:
        WorkdashControlClient(requested_address).request("info", timeout=2)
    assert error.value.code == "server_unreachable"


@then("`workdash info` in the new assistant pane reaches the original dashboard without `--host`")
def _replacement_assistant_reaches_original_dashboard(dashboard_before_rerun, tmp_path):
    action, name, address, _, shell_id, _ = dashboard_before_rerun
    assistant_info = tmp_path / "assistant-info"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if (
            assistant_info.exists()
            and f"Session: {name}" in assistant_info.read_text().splitlines()
        ):
            break
        time.sleep(0.1)
    else:
        pytest.fail("the restored assistant could not reach the running dashboard")
    assert (tmp_path / "assistant-host").read_text() == address
    action(
        "write-chars",
        "--pane-id",
        shell_id,
        'printf "ORIGINAL_HOST:%s\\n" "${WORKDASH_HOST-unset}"',
    )
    action("send-keys", "--pane-id", shell_id, "Enter")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if "ORIGINAL_HOST:unset" in action("dump-screen", "--pane-id", shell_id):
            break
        time.sleep(0.1)
    else:
        pytest.fail("the sibling shell did not retain an unset WORKDASH_HOST")


@when(
    "the user runs `workdash --host` with a free port while `WORKDASH_HOST` is set",
    target_fixture="host_conflict",
)
def _host_flag_while_env_is_set(address_recovery):
    _, conflict_with_host_flag, *_ = address_recovery
    return conflict_with_host_flag()


@then("Workdash exits with an error that `--host` and `WORKDASH_HOST` cannot be combined")
def _host_env_conflict_is_reported(host_conflict):
    assert host_conflict.returncode == 2
    assert "--host" in host_conflict.stderr
    assert "WORKDASH_HOST" in host_conflict.stderr


@then(
    "the dashboard appears above the configured conversational agent in the work directory, ready to help manage Workdash projects"
)
def _agent_layout_and_prompt(dashboard_lifecycle, original_panes, tmp_path):
    assert dashboard_lifecycle["dashboard_split"]() == original_panes
    launches = (tmp_path / "agent-launches").read_text()
    assert launches.splitlines()[0] == str(tmp_path)
    assert "manage Workdash projects" in launches
    assert "workdash CLI" in launches and "workdash-control skill" in launches
    assert "Introduce yourself in one or two short lines" in launches
    assert "saying you are available and what you do; stay quiet otherwise" in launches


@given(
    "a Workdash session already exists with a running dashboard and a legacy shell pane but no assistant pane",
    target_fixture="original_panes",
)
def _existing_session(dashboard_lifecycle):
    _, dashboard, shell = dashboard_lifecycle["launch_legacy_dashboard"]()
    _dashboard_and_shell_are_usable(dashboard_lifecycle, (dashboard, shell))
    return dashboard, shell


@given("a dashboard is running alongside a sibling shell", target_fixture="original_panes")
def _dashboard_with_sibling_shell(dashboard_lifecycle, scenario_state):
    fd, dashboard, shell = dashboard_lifecycle["launch_legacy_dashboard"]()
    scenario_state["legacy_client_fd"] = fd
    return dashboard, shell


@then("the dashboard responds to `/` and its sibling shell accepts work")
@given("the session has other running panes containing the user's work")
def _dashboard_and_shell_are_usable(dashboard_lifecycle, original_panes):
    dashboard, shell = original_panes
    dashboard_lifecycle["filter_items"](dashboard)
    dashboard_lifecycle["type_in"](shell, "draft=work-in-progress; echo SHELL_READY", enter=True)
    dashboard_lifecycle["wait_for_screen"](shell, "SHELL_READY", whole_line=True)


@when("the user runs `workdash --refresh` in the sibling shell")
def _refresh_from_sibling_shell(dashboard_lifecycle, original_panes, scenario_state):
    _, shell = original_panes
    dashboard_lifecycle["type_in"](shell, "workdash --refresh", enter=True)
    dashboard_lifecycle["approve_move"](scenario_state["legacy_client_fd"])
    scenario_state["move_permission_granted"] = True


@then("Workdash reports that the new options are ignored and leaves the original dashboard running")
def _original_dashboard_keeps_running(dashboard_lifecycle, original_panes):
    dashboard, shell = original_panes
    dashboard_lifecycle["wait_for_screen"](shell, "new options are ignored")
    actual_dashboard, _ = dashboard_lifecycle["dashboard_split"]()
    assert actual_dashboard == dashboard
    assert dashboard_lifecycle["panes"]()[shell]["tab_name"] == "user"
    dashboard_lifecycle["filter_items"](dashboard)


@then(
    "the reopened dashboard is usable and the sibling shell still holds the user's work in the `user` tab"
)
def _reopened_dashboard_preserves_shell_work(
    dashboard_lifecycle, original_panes, reopened_dashboard
):
    old_dashboard, shell = original_panes
    dashboard, _ = dashboard_lifecycle["dashboard_split"]()
    assert dashboard == reopened_dashboard
    dashboard_lifecycle["filter_items"](dashboard)
    _shell_kept_its_work(dashboard_lifecycle, old_dashboard, "preserved")
    _shell_kept_its_work(dashboard_lifecycle, shell, "work-in-progress")


@when("the user opens Workdash again", target_fixture="returning_client")
def _reattach(dashboard_lifecycle, original_panes):
    dashboard, _ = original_panes
    dashboard_lifecycle["wait_for_screen"](dashboard, "Loaded 0 item(s).")
    fd, client = dashboard_lifecycle["attach"]()
    dashboard_lifecycle["approve_move"](fd)
    return client


@then(
    "the existing dashboard remains running above a new `workdash assistant` pane using the configured conversational agent in the `dashboard` tab"
)
def _existing_dashboard_restored(dashboard_lifecycle, original_panes):
    dashboard, shell = original_panes
    actual_dashboard, agent = dashboard_lifecycle["dashboard_split"]()
    assert actual_dashboard == dashboard
    assert agent != shell
    dashboard_lifecycle["filter_items"](dashboard)


@then("the extra shell remains running with its work in the `user` tab")
@then("the legacy shell remains running with its work in the `user` tab")
@then("the moved panes remain running without losing their work")
def _legacy_shell_preserved(dashboard_lifecycle, original_panes):
    _, shell = original_panes
    _shell_kept_its_work(dashboard_lifecycle, shell, "work-in-progress")


def _shell_kept_its_work(lifecycle, shell, draft):
    lifecycle["wait_for"](
        lifecycle["panes"],
        lambda panes: panes.get(shell, {}).get("tab_name") == "user",
        f"{shell} was not preserved in the user tab",
    )
    lifecycle["type_in"](shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
    lifecycle["wait_for_screen"](shell, f"DRAFT:{draft}", whole_line=True)


@given(
    "Workdash created the `dashboard` tab and it has a running `workdash tui` pane and a running `workdash assistant` pane containing the user's work",
    target_fixture="complete_session",
)
def _complete_session(dashboard_lifecycle):
    fd, dashboard, agent = dashboard_lifecycle["launch_dashboard"]()
    _dashboard_and_agent_are_usable(dashboard_lifecycle, (dashboard, agent))
    return fd, dashboard, agent


@when(
    "the user maximizes the dashboard and runs `workdash` from another tab in the same terminal",
    target_fixture="returning_input",
)
def _return_to_same_dashboard(dashboard_lifecycle, complete_session):
    fd, dashboard, agent = complete_session
    dashboard_lifecycle["action"]("focus-pane-id", agent)
    dashboard_lifecycle["action"]("toggle-fullscreen", "--pane-id", dashboard)
    dashboard_lifecycle["wait_for"](
        dashboard_lifecycle["panes"],
        lambda panes: panes[dashboard]["is_fullscreen"],
        "dashboard did not fill its tab",
    )
    shell = dashboard_lifecycle["switch_to_other_tab"]()
    ((client, focused),) = dashboard_lifecycle["focused_clients"]().items()
    assert focused == shell
    dashboard_lifecycle["wait_for_screen"](shell, _SHELL_READY.rstrip())
    os.write(fd, b"workdash\r")
    return client, shell


@then(
    "that terminal focuses the same running `workdash tui` pane above the same running `workdash assistant` pane"
)
def _same_dashboard_panes(dashboard_lifecycle, complete_session, returning_input):
    _, dashboard, agent = complete_session
    client, shell = returning_input
    dashboard_lifecycle["wait_for"](
        dashboard_lifecycle["focused_clients"],
        lambda clients: clients == {client: dashboard},
        "the original client did not return to the dashboard pane",
    )
    assert dashboard_lifecycle["dashboard_split"]() == (dashboard, agent)
    dashboard_lifecycle["filter_items"](dashboard)
    assert dashboard_lifecycle["panes"]().keys() == {dashboard, agent, shell}


@then("the assistant still holds the user's work")
def _assistant_work_preserved(dashboard_lifecycle, complete_session):
    _, _, agent = complete_session
    dashboard_lifecycle["wait_for_screen"](agent, "work-in-progress")


@given(
    "a Workdash session has exited panes titled `workdash tui` and `workdash assistant`",
    target_fixture="original_panes",
)
def _session_with_exited_panes(dashboard_lifecycle, scenario_state):
    _, dashboard, shell = dashboard_lifecycle["launch_legacy_dashboard"]()
    action = dashboard_lifecycle["action"]
    action("focus-pane-id", dashboard)
    exited = {
        action("new-pane", "--name", title, "--", "/bin/false").strip()
        for title in ("workdash tui", "workdash assistant")
    }
    dashboard_lifecycle["wait_for"](
        dashboard_lifecycle["panes"],
        lambda panes: (
            exited <= panes.keys()
            and all(panes[pane]["exited"] or panes[pane]["is_held"] for pane in exited)
        ),
        "dashboard panes did not exit",
    )
    scenario_state["exited_panes"] = exited
    return dashboard, shell


@given("the user is in another tab")
def _switch_to_other_tab(dashboard_lifecycle):
    dashboard_lifecycle["switch_to_other_tab"]()


@then(
    "the returning terminal focuses the dashboard with the exited panes closed and the other running panes moved to the `user` tab"
)
def _clean_dashboard_focused(dashboard_lifecycle, original_panes, returning_client, scenario_state):
    dashboard, shell = original_panes
    dashboard_lifecycle["wait_for"](
        dashboard_lifecycle["focused_clients"],
        lambda clients: clients.get(returning_client) == dashboard,
        "returning client did not focus the original dashboard",
    )
    remaining = dashboard_lifecycle["panes"]()
    assert not remaining.keys() & scenario_state["exited_panes"]
    assert remaining[shell]["tab_name"] == "user"


@then("the returning terminal stays attached to the session")
def _returning_terminal_stays_attached(dashboard_lifecycle, returning_client):
    assert returning_client in dashboard_lifecycle["focused_clients"]()


@then(
    "the `dashboard` tab presents a running `workdash tui` pane above a running `workdash assistant` pane using the configured conversational agent"
)
@then(
    "the `dashboard` tab presents a running `workdash tui` pane above a running `workdash assistant` pane"
)
def _dashboard_layout_restored(dashboard_lifecycle, original_panes, scenario_state):
    original_dashboard, _ = original_panes
    dashboard, agent = dashboard_lifecycle["dashboard_split"]()
    assert dashboard == original_dashboard
    if "original_agent" in scenario_state:
        assert agent == scenario_state["original_agent"]
    dashboard_lifecycle["filter_items"](dashboard)


@given(
    "a Workdash session has group and item layouts with running panes containing the user's work and an extra shell in the `dashboard` tab",
    target_fixture="original_panes",
)
def _session_with_work_layouts(dashboard_lifecycle, scenario_state):
    _, dashboard, agent = dashboard_lifecycle["launch_dashboard"]()
    action = dashboard_lifecycle["action"]
    action("focus-pane-id", dashboard)
    shell = action("new-pane", "--name", "extra shell", "--", "/bin/sh").strip()
    dashboard_lifecycle["wait_for_screen"](shell, _SHELL_READY.rstrip())
    _dashboard_and_shell_are_usable(dashboard_lifecycle, (dashboard, shell))

    saved_layouts = {}
    for tab in ("project", "item"):
        action("new-tab", "--name", tab)
        action("new-pane", "--", "/bin/sh")
        layout = dashboard_lifecycle["wait_for"](
            lambda: _work_tab_layout(dashboard_lifecycle["panes"](), tab),
            lambda layout: len(layout) == 2,
            f"{tab} layout not ready",
        )
        for pane in layout:
            dashboard_lifecycle["wait_for_screen"](pane, _SHELL_READY.rstrip())
            dashboard_lifecycle["type_in"](pane, f"draft={tab}; echo WORK_READY", enter=True)
            dashboard_lifecycle["wait_for_screen"](pane, "WORK_READY", whole_line=True)
        saved_layouts[tab] = layout
    scenario_state["work_layouts"] = saved_layouts
    scenario_state["original_agent"] = agent
    return dashboard, shell


@then("the group and item layouts and their running panes remain unchanged")
def _work_layouts_preserved(dashboard_lifecycle, scenario_state):
    panes = dashboard_lifecycle["panes"]()
    for tab, expected in scenario_state["work_layouts"].items():
        assert _work_tab_layout(panes, tab) == expected
        for pane in expected:
            dashboard_lifecycle["type_in"](pane, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
            dashboard_lifecycle["wait_for_screen"](pane, f"DRAFT:{tab}", whole_line=True)


def _work_tab_layout(panes, tab):
    return {
        pane_id: (p["pane_x"], p["pane_y"], p["pane_rows"], p["pane_columns"])
        for pane_id, p in panes.items()
        if p["tab_name"] == tab
    }
