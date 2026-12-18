"""Step definitions for dashboard startup scenarios."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
import time

import pytest
from pytest_bdd import given, parsers, then, when

from test_zellij_integration import (
    _free_dashboard_address,
    _shared_socket_dir,
    _temporary_home,
    dashboard_address_recovery,
    dashboard_restart,
    live_zellij_session,
    running_dashboard_return,
)
from workdash.config import AgentConfig, WorkdashConfig, save_config


@given("the GitHub CLI is installed but not authenticated")
def _gh_unauthenticated(scenario_state):
    scenario_state["gh_unauthenticated"] = True


@given(
    parsers.parse('the user has a tracked issue titled "{title}"'), target_fixture="startup_pane"
)
def _tracked_issue_at_startup(title, scenario_state, monkeypatch, tmp_path):
    home = _temporary_home(tmp_path)
    save_config(
        WorkdashConfig(
            github_username="testuser",
            open_command="/bin/true",
            analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
            agents={"agent": AgentConfig(launch="sh")},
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
    script = tmp_path / "workdash"
    script.write_text(
        f"#!{sys.executable}\n"
        "from datetime import UTC, datetime\n"
        "import workdash.workdash as cli\n"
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
    monkeypatch.setenv("WORKDASH_HOST", _free_dashboard_address())
    with live_zellij_session(monkeypatch) as session:
        panes = json.loads(action("list-panes", "--json", "--all"))
        pane = next(p for p in panes if not p["is_plugin"])
        pane_id = f"terminal_{pane['id']}"

        def type_command(command):
            action("write-chars", "--pane-id", pane_id, command)
            action("send-keys", "--pane-id", pane_id, "Enter")

        def wait_for_text(text):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                screen = action("dump-screen", "--pane-id", pane_id)
                if text in screen:
                    return screen
                time.sleep(0.1)
            pytest.fail(f"{pane_id} did not show {text!r}:\n{screen}")

        yield type_command, wait_for_text


@when("the user runs `workdash`")
@when("the user runs `workdash` again")
def _user_starts_interactive_dashboard(startup_pane):
    type_command, _ = startup_pane
    type_command("workdash")


@then("Workdash tells the user to sign in with `gh auth login`")
def _reports_gh_auth_required(startup_pane, tmp_path):
    _, wait_for_text = startup_pane
    screen = wait_for_text(f"{tmp_path / 'gh'} auth login")
    assert "gh CLI is not authenticated" in screen


@when("the user signs in with `gh auth login`")
def _sign_in_to_github(startup_pane):
    type_command, _ = startup_pane
    type_command("gh auth login")


@then(parsers.parse('the dashboard opens in the current pane and shows "{title}"'))
def _dashboard_opens_showing_the_issue(title, startup_pane):
    _, wait_for_text = startup_pane
    wait_for_text(title)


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


@given("the user has configured a conversational agent", target_fixture="dashboard_lifecycle")
@given(
    "the user is outside Zellij and has configured a conversational agent",
    target_fixture="dashboard_lifecycle",
)
def _before_first_launch(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    with _shared_socket_dir() as sockets:
        yield from dashboard_restart(tmp_path, sockets)


@when("the user starts a new Workdash session", target_fixture="original_panes")
@when("the user launches `workdash` from the terminal", target_fixture="original_panes")
def _launch_dashboard(dashboard_lifecycle):
    return dashboard_lifecycle["launch_dashboard"]()


@then("the dashboard responds to `/` and the user types text in the conversational agent pane")
def _dashboard_and_agent_are_usable(dashboard_lifecycle, original_panes):
    dashboard_lifecycle["verify_dashboard_and_agent"](original_panes)


@when(
    "the user presses `q` in the dashboard and runs `workdash --debug` from another terminal",
    target_fixture="reopened_panes",
)
def _quit_and_reopen_dashboard(dashboard_lifecycle, original_panes):
    return dashboard_lifecycle["reopen_dashboard"](original_panes)


@then("the reopened dashboard is usable and the existing conversational agent pane remains open")
def _reopened_dashboard_preserves_agent_work(dashboard_lifecycle, reopened_panes):
    dashboard_lifecycle["verify_reopened_dashboard_and_agent"](reopened_panes[:2])


@then("the `dashboard` tab contains exactly one `workdash tui` pane: the reopened dashboard")
def _dashboard_tab_has_single_tui_pane(reopened_panes):
    dashboard, _, tui_panes = reopened_panes
    assert tui_panes == [dashboard]


@when(
    "the user opens another tab, closes the dashboard tab's agent pane, quits the dashboard, and runs `workdash --debug`",
    target_fixture="reopened_alone_panes",
)
def _quit_and_reopen_alone_in_tab(dashboard_lifecycle, original_panes):
    return dashboard_lifecycle["reopen_dashboard_alone_in_tab"](original_panes)


@then(
    "the `dashboard` tab is recreated with exactly one `workdash tui` pane: the reopened dashboard"
)
def _dashboard_tab_recreated_with_single_tui_pane(reopened_alone_panes):
    dashboard, tui_panes = reopened_alone_panes
    assert tui_panes == [dashboard]


@given(
    "the dashboard is running at the selected address",
    target_fixture="address_recovery",
)
def _dashboard_at_selected_address(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    with _shared_socket_dir() as sockets:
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
    "the dashboard is above the conversational agent in the work directory, prompted to help manage Workdash projects using its CLI and control skill"
)
def _agent_layout_and_prompt(dashboard_lifecycle, original_panes):
    dashboard_lifecycle["verify_agent_layout"](original_panes)


@given(
    "a Workdash session already exists with a legacy shell pane", target_fixture="existing_session"
)
def _existing_session(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    with _shared_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            yield lifecycle, lifecycle["launch_legacy_dashboard"]()


@given("a dashboard is running alongside a sibling shell", target_fixture="original_panes")
def _dashboard_with_sibling_shell(dashboard_lifecycle):
    return dashboard_lifecycle["launch_legacy_dashboard"]()


@then("the dashboard responds to `/` and its sibling shell accepts work")
def _dashboard_and_shell_are_usable(dashboard_lifecycle, original_panes):
    dashboard_lifecycle["verify_dashboard_and_shell"](original_panes)


@when("the user runs `workdash --refresh` in the sibling shell")
def _refresh_from_sibling_shell(dashboard_lifecycle, original_panes):
    dashboard_lifecycle["refresh_from_shell"](original_panes)


@then("Workdash reports that the new options are ignored and leaves the original dashboard running")
def _original_dashboard_keeps_running(dashboard_lifecycle, original_panes):
    dashboard_lifecycle["verify_original_dashboard"](original_panes)


@then("the reopened dashboard is usable and the sibling shell still holds the user's work")
def _reopened_dashboard_preserves_shell_work(dashboard_lifecycle, reopened_panes):
    dashboard_lifecycle["verify_reopened_dashboard_and_shell"](reopened_panes[:2])


@when("the user opens Workdash again")
def _reattach(existing_session):
    lifecycle, panes = existing_session
    lifecycle["reattach"](panes)


@then("Workdash reuses the existing session without launching a conversational agent")
def _existing_agent_preserved(existing_session):
    lifecycle, panes = existing_session
    lifecycle["verify_legacy_layout"](panes)
