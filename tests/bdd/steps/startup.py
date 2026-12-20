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
from workdash import workdash as cli
from workdash.config import AgentConfig, WorkdashConfig, save_config


@given("the user is in a Zellij session without a Workdash address")
def _in_zellij_without_workdash_address(monkeypatch):
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", "personal")
    monkeypatch.delenv("WORKDASH_HOST", raising=False)


@given(parsers.parse('the user is in a Workdash agent shell with address "{address}"'))
def _in_workdash_agent_shell(monkeypatch, address):
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", f"workdash-{address.split(':')[1]}")
    monkeypatch.setenv("WORKDASH_HOST", address)
    monkeypatch.setattr(cli, "WorkdashCommands", lambda **kw: pytest.fail("unexpected startup"))


@when(
    parsers.parse("the user runs `workdash --host {address}` in that shell"),
    target_fixture="startup_result",
)
def _start_from_agent_shell_with_host(capsys, address):
    with pytest.raises(SystemExit) as error:
        cli.main(["--host", address])
    return error.value.code, capsys.readouterr().err


@then(
    "Workdash refuses, names both addresses, and explains that the session address is already fixed"
)
def _reports_agent_shell_address_conflict(startup_result):
    status, error = startup_result
    assert status == 2
    assert "--host '127.0.0.1:9001'" in error
    assert "WORKDASH_HOST='127.0.0.1:9000'" in error
    assert "already fixes the session address" in error


@when("the user tries to open the dashboard there with `workdash`", target_fixture="startup_result")
def _start_without_workdash_address(capsys):
    with pytest.raises(SystemExit) as error:
        cli.main([])
    return error.value.code, capsys.readouterr().err


@then("Workdash tells the user to select an address by running `workdash` outside Zellij")
@then("Workdash refuses and tells the user to run `workdash` outside Zellij")
def _launcher_guidance(startup_result):
    status, error = startup_result
    assert status == 2
    assert "run 'workdash' outside Zellij" in error


@given("the GitHub CLI is installed but not authenticated")
def _gh_unauthenticated(scenario_state):
    scenario_state["gh_unauthenticated"] = True


@given(
    parsers.parse(
        'the user is in a Zellij session with a Workdash address and has a tracked issue titled "{title}"'
    ),
    target_fixture="startup_pane",
)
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


@given(
    "the user configured Zellij to quit when a terminal closes",
    target_fixture="dashboard_lifecycle",
)
def _with_quit_on_terminal_close(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    with _shared_socket_dir() as sockets:
        yield from dashboard_restart(tmp_path, sockets, quit_on_close=True)


@when("the first terminal closes unexpectedly")
def _close_first_terminal(dashboard_lifecycle, original_panes):
    dashboard_lifecycle["close_first_terminal"](original_panes)


@then("the dashboard is still serving its address and the original agent pane is still open")
def _verify_dashboard_and_panes_survived(dashboard_lifecycle, original_panes):
    dashboard_lifecycle["verify_dashboard_and_panes_survived"](original_panes)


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
    return address_recovery["start_second_on_free_address"]()


@then(
    "`workdash info` reports the session named after the new port at the new address "
    "and the original session at the selected address"
)
def _both_dashboards_are_listed(address_recovery, second_dashboard):
    address_recovery["verify_both_dashboards"](second_dashboard)


@when(
    "the user runs `workdash --host` with a free port while `WORKDASH_HOST` is set",
    target_fixture="host_conflict",
)
def _host_flag_while_env_is_set(address_recovery):
    return address_recovery["conflict_with_host_flag"]()


@then(
    "Workdash exits with a usage error naming both addresses and explaining that "
    "`WORKDASH_HOST` already fixes the session address"
)
def _host_env_conflict_is_reported(address_recovery, host_conflict):
    selected_address = address_recovery["original_address"]
    requested_address, result = host_conflict
    assert result.returncode == 2
    assert selected_address in result.stderr
    assert requested_address in result.stderr
    assert "already fixes the session address" in result.stderr


@when(
    "the user runs `workdash --host` from another terminal with a different host on the same port",
    target_fixture="same_port_conflict",
)
def _launch_on_same_port(address_recovery):
    return address_recovery["conflict_with_same_port"]()


@then("Workdash refuses, names both addresses, and leaves the original dashboard running")
def _same_port_conflict_is_reported(address_recovery, same_port_conflict):
    original_address = address_recovery["original_address"]
    requested_address, refusal, original = same_port_conflict
    assert original.returncode == 0, original.stderr
    assert refusal.returncode == 1, refusal.stderr
    assert original_address in refusal.stderr
    assert requested_address in refusal.stderr


@when(
    "the user presses `q` in the dashboard and retries the same launch",
    target_fixture="stopped_dashboard_conflict",
)
def _quit_and_retry_on_same_port(address_recovery):
    return address_recovery["retry_same_port_after_quit"]()


@when(
    "the user presses `q` and reruns `workdash` inside the session with a different `WORKDASH_HOST`",
    target_fixture="stopped_dashboard_conflict",
)
def _quit_and_retry_inside_zellij(address_recovery):
    return address_recovery["retry_same_port_after_quit"](inside=True)


@then("Workdash refuses, names both addresses, and leaves the existing panes unchanged")
@then("Workdash still refuses, names both addresses, and leaves the existing panes unchanged")
def _stopped_dashboard_conflict_is_reported(address_recovery, stopped_dashboard_conflict):
    original_address = address_recovery["original_address"]
    requested_address, refusal, original, before, after = stopped_dashboard_conflict
    assert refusal.returncode == 1, refusal.stderr
    assert original_address in refusal.stderr
    assert requested_address in refusal.stderr
    assert original.returncode != 0, original.stdout
    assert before == after


@given(
    "the dashboard quit before the upgrade, leaving its panes open without a remembered session address",
    target_fixture="legacy_dashboard",
)
def _quit_unrecorded_dashboard(address_recovery):
    return address_recovery["quit_legacy_dashboard"]()


@then(
    "Workdash refuses, names the session, and tells the user to reopen it from a pane that inherited `WORKDASH_HOST`"
)
def _unknown_address_is_reported(address_recovery, same_port_conflict):
    _, refusal, original = same_port_conflict
    assert refusal.returncode == 1, refusal.stderr
    assert address_recovery["session"] in refusal.stderr
    assert "Run 'workdash'" in refusal.stderr
    assert "pane in that session that inherited WORKDASH_HOST" in refusal.stderr
    assert original.returncode != 0, original.stdout


@then("the existing panes remain unchanged")
def _legacy_panes_are_unchanged(address_recovery, legacy_dashboard):
    _, before = legacy_dashboard
    assert address_recovery["terminal_panes"]() == before


@when("the user runs `workdash` in a pane that inherited the address")
def _reopen_legacy_dashboard(address_recovery, legacy_dashboard):
    dashboard, _ = legacy_dashboard
    address_recovery["reopen_from_dashboard_shell"](dashboard)


@then("the dashboard serves the original address and preserves the other panes")
def _legacy_dashboard_is_recovered(address_recovery, legacy_dashboard):
    _, before = legacy_dashboard
    address_recovery["verify_reopened_dashboard_shell"](before)


@given(
    "a dashboard in another Zellij session is serving the selected address",
    target_fixture="foreign_dashboard",
)
def _foreign_dashboard(monkeypatch, tmp_path):
    address, owner = _free_dashboard_address(), "other-session"
    monkeypatch.setenv("WORKDASH_HOST", address)
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "missing-config.json")
    monkeypatch.setattr(cli.launcher, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(
        cli.launcher.subprocess,
        "run",
        lambda command, **kw: subprocess.CompletedProcess(command, 0, "", ""),
    )
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session",
        lambda target: owner if target == address else None,
    )
    monkeypatch.setattr(cli, "_run_configure", lambda **kw: pytest.fail("unexpected setup"))
    return address, owner


@when(
    "the user launches Workdash at the selected address from outside Zellij",
    target_fixture="startup_result",
)
def _launch_at_served_address(foreign_dashboard, capsys):
    return cli.main([]), capsys.readouterr().err


@then("Workdash refuses and names the session already serving the address")
def _foreign_owner_is_reported(foreign_dashboard, startup_result):
    status, error = startup_result
    address, owner = foreign_dashboard
    assert status == 1
    assert address in error
    assert owner in error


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
