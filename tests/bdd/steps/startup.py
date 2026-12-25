"""Step definitions for dashboard startup scenarios."""

from __future__ import annotations

import errno
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pytest_bdd import given, parsers, then, when

from test_zellij_integration import (
    _SHELL_READY,
    _cleanup_sessions,
    _dashboard_startup_environment,
    _free_dashboard_address,
    _private_socket_dir,
    _run_dashboard_terminal,
    _session_name_for_address,
    _shared_socket_dir,
    _start_dashboard_terminal,
    _temporary_home,
    _wait_for_initial_pty_output,
    _workdash_plugin_panes,
    dashboard_address_recovery,
    dashboard_restart,
    private_live_zellij_session,
    running_dashboard_return,
)
from workdash import workdash as cli
from workdash.config import ZELLIJ_VERSION, AgentConfig, WorkdashConfig, save_config
from workdash.control.client import WorkdashControlClient
from workdash.control.session import WorkdashControlError

from .common import make_valid_config


@given(parsers.parse('the user is in a Zellij session named "{name}" with {address}'))
def _in_personal_session(monkeypatch, name, address):
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", name)
    if address == "a Workdash address":
        monkeypatch.setenv("WORKDASH_HOST", _free_dashboard_address())
    else:
        monkeypatch.delenv("WORKDASH_HOST", raising=False)


@given(parsers.parse('the user is in a Workdash agent shell with address "{address}"'))
def _in_workdash_agent_shell(monkeypatch, address):
    monkeypatch.setenv("ZELLIJ", "1")
    monkeypatch.setenv("ZELLIJ_SESSION_NAME", f"workdash-{address.split(':')[1]}")
    monkeypatch.setenv("WORKDASH_HOST", address)


@given(
    parsers.parse(
        'the user is in a Workdash agent shell with address "{address}" from an older Zellij'
    )
)
def _in_workdash_agent_shell_from_an_older_zellij(monkeypatch, address):
    _in_workdash_agent_shell(monkeypatch, address)
    monkeypatch.delenv("ZELLIJ_SESSION_ID", raising=False)


@given(parsers.parse('the user has `WORKDASH_HOST` set to "{address}" outside Zellij'))
def _host_set_outside_zellij(monkeypatch, address):
    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setenv("WORKDASH_HOST", address)


@when(parsers.parse("the user runs `workdash --host {address}`"), target_fixture="host_conflict")
def _start_with_host_conflict(monkeypatch, capsys, address):
    for startup in ("_launch_dashboard", "_run_dashboard_tui"):
        monkeypatch.setattr(cli, startup, lambda *args: pytest.fail("unexpected startup"))
    with pytest.raises(SystemExit) as error:
        cli.main(["--host", address])
    return error.value.code, capsys.readouterr().err, address


@then(
    "Workdash exits with a usage error naming both addresses and explaining that "
    "`WORKDASH_HOST` already fixes the session address"
)
def _host_env_conflict_is_reported(host_conflict):
    status, error, address = host_conflict
    assert status == 2
    assert f"--host {address!r}" in error
    assert f"WORKDASH_HOST={os.environ['WORKDASH_HOST']!r}" in error
    assert "already fixes the session address" in error


@then("Workdash tells the user to select the address outside Zellij")
def _reports_agent_shell_address_conflict(host_conflict):
    _, error, _ = host_conflict
    assert "run 'workdash' outside Zellij to select the address" in error


@when("the user tries to open the dashboard there with `workdash`", target_fixture="startup_result")
def _start_in_hand_created_session(capsys):
    try:
        status = cli.main([])
    except SystemExit as error:
        status = error.code
    return status, capsys.readouterr().err


@then("Workdash refuses and tells the user to run `workdash` outside Zellij")
def _launcher_guidance(startup_result):
    status, error = startup_result
    assert status in (1, 2)
    assert "run 'workdash' outside Zellij" in error


@then(
    "Workdash refuses and tells the user to run `workdash --dependencies` and start a new session from outside Zellij"
)
def _older_zellij_guidance(startup_result):
    status, error = startup_result
    assert status == 1
    assert f"requires Zellij {ZELLIJ_VERSION} or later" in error
    assert "workdash --dependencies" in error


@given("the GitHub CLI is installed but not authenticated")
def _gh_unauthenticated(scenario_state):
    scenario_state["gh_unauthenticated"] = True


@given("the GitHub CLI is not signed in, but the user has a GitHub token")
def _github_token(scenario_state):
    _gh_unauthenticated(scenario_state)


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
            agents={"agent": AgentConfig(launch="sh -c 'exec sleep 300'")},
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
        f'  "auth status") test "${{GH_TOKEN-}}" = workdash-test-token || test -f {shlex.quote(str(signed_in))} '
        '|| { test "${GH_HOST-}" = github.example.test && test -f "${GH_CONFIG_DIR-}/hosts.yml"; } ;;\n'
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
    address = _free_dashboard_address()
    monkeypatch.setenv("WORKDASH_HOST", address)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with private_live_zellij_session(
        monkeypatch, name=_session_name_for_address(address)
    ) as session:
        panes = json.loads(action("list-panes", "--json", "--all"))
        pane = next(p for p in panes if not p["is_plugin"])
        pane_id = f"terminal_{pane['id']}"

        def type_command(command, *, pane=pane_id, enter=True):
            action("write-chars", "--pane-id", pane, command)
            if enter:
                action("send-keys", "--pane-id", pane, "Enter")

        def wait_for_text(text, *, tab=None, pane=pane_id):
            deadline = time.monotonic() + 15
            screen = ""
            while time.monotonic() < deadline:
                targets = (
                    [pane]
                    if tab is None
                    else [
                        f"terminal_{p['id']}"
                        for p in json.loads(action("list-panes", "--json", "--all"))
                        if not p["is_plugin"] and p["tab_name"] == tab
                    ]
                )
                for target in targets:
                    screen = action("dump-screen", "--pane-id", target)
                    if text in screen:
                        return screen
                time.sleep(0.1)
            pytest.fail(
                f"{tab or pane_id} did not show {text!r}:\n{screen}\nInvoking pane:\n{action('dump-screen', '--pane-id', pane_id)}"
            )

        yield type_command, wait_for_text


@when("the user runs `workdash`")
@when("the user runs `workdash` again")
def _user_starts_interactive_dashboard(startup_pane):
    type_command, _ = startup_pane
    type_command("workdash")


@when("the user supplies the token only for the `workdash` command")
def _start_with_github_token(startup_pane):
    type_command, _ = startup_pane
    type_command("GH_TOKEN=workdash-test-token workdash")


@when("the user selects an authenticated GitHub CLI profile and host only for `workdash`")
def _start_with_github_profile(startup_pane, tmp_path):
    profile = tmp_path / "GitHub profile"
    profile.mkdir()
    (profile / "hosts.yml").touch()
    type_command, _ = startup_pane
    type_command(f"GH_CONFIG_DIR={shlex.quote(str(profile))} GH_HOST=github.example.test workdash")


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
    wait_for_text(title, tab="dashboard")


@when(
    "the user quits the dashboard and checks GitHub authentication in its replacement shell",
    target_fixture="dashboard_shell",
)
def _quit_and_check_auth(startup_pane):
    type_command, wait_for_text = startup_pane
    info = WorkdashControlClient().request("info", {"panes": "none"})
    tui = f"terminal_{info['pane_id']}"
    type_command("q", pane=tui, enter=False)
    wait_for_text(_SHELL_READY.rstrip(), pane=tui)
    type_command('gh auth status; printf "AUTH:%s\\n" "$?"', pane=tui)
    return tui


@then("the replacement shell no longer uses the one-command token")
def _replacement_shell_has_no_token(startup_pane, dashboard_shell):
    _, wait_for_text = startup_pane
    wait_for_text("AUTH:1", pane=dashboard_shell)


@given(
    "the dashboard is running in the session named after its address and the active tab is a work tab",
    target_fixture="dashboard_return",
)
def _dashboard_in_other_tab(tmp_path):
    if not shutil.which("zellij"):
        pytest.skip("Zellij is not installed")
    with running_dashboard_return(tmp_path) as dashboard:
        yield dashboard


@given("the user has moved the configuration file aside", target_fixture="moved_config_path")
def _move_config_aside(dashboard_return, tmp_path):
    config = tmp_path / "home" / ".config" / "workdash" / "config.json"
    config.rename(config.with_suffix(".backup"))
    return config


@when(
    "the user runs `workdash --refresh` from another terminal",
    target_fixture="returning_cli_output",
)
def _reattach_with_refresh(dashboard_return):
    return dashboard_return["attach"]()


@then("Workdash reports that the new options are ignored")
def _return_reports_ignored_options(returning_cli_output):
    assert b"new options are ignored" in returning_cli_output


@when("the user selects the `dashboard` tab and presses `/` in the returning terminal")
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
def _before_first_launch(tmp_path, request, scenario_state):
    sockets_dir = (
        _private_socket_dir
        if request.node.get_closest_marker("private_zellij_server")
        else _shared_socket_dir
    )
    with sockets_dir() as sockets:
        yield from dashboard_restart(
            tmp_path, sockets, work_repositories=scenario_state.get("work_repositories", ())
        )


@given(
    "the user configured Zellij to quit when a terminal closes",
    target_fixture="dashboard_lifecycle",
)
def _with_quit_on_terminal_close(tmp_path):
    with _shared_socket_dir() as sockets:
        yield from dashboard_restart(tmp_path, sockets, quit_on_close=True)


@given(parsers.parse("the user has Zellij {version}"))
def _installed_zellij(monkeypatch, tmp_path, version):
    zellij = tmp_path / "zellij"
    zellij.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {version}"\n')
    zellij.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    config = tmp_path / "config.json"
    config.touch()
    monkeypatch.setattr(cli, "CONFIG_PATH", config)
    # A Zellij failure makes startup check the config, so keep it valid and local.
    monkeypatch.setattr(cli, "load_config", lambda: make_valid_config())
    monkeypatch.setenv("WORKDASH_HOST", _free_dashboard_address())
    monkeypatch.setattr(
        cli.GitHubClient, "check_authentication", lambda self: pytest.fail("preflight")
    )


@when("the user runs `workdash` from outside Zellij", target_fixture="startup_result")
@when(
    "the user launches Workdash at the selected address from outside Zellij",
    target_fixture="startup_result",
)
def _run_dashboard_launcher(capsys):
    return cli.main([]), capsys.readouterr().err


@then("Workdash refuses to launch and tells the user to run `workdash --dependencies`")
def _reports_zellij_upgrade(startup_result):
    status, error = startup_result
    assert status == 1
    assert f"requires Zellij {ZELLIJ_VERSION} or later" in error
    assert "workdash --dependencies" in error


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


@when("approves Workdash's first Zellij permission prompt")
def _approve_plugin(dashboard_lifecycle):
    dashboard_lifecycle["approve_plugin"]()


@when("declines Workdash's first Zellij permission prompt")
def _deny_plugin(dashboard_lifecycle):
    dashboard_lifecycle["answer_plugin_prompt"]("n")
    dashboard_lifecycle["wait_for"](
        lambda: dashboard_lifecycle["action"]("dump-screen", check=False),
        lambda text: "Loaded 0 item(s)." in text and "asks permission" not in text,
        "Workdash permission prompt did not close after declining",
    )


@when("selects the reopened dashboard tab and presses Space there")
def _select_reopened_dashboard_tab(dashboard_lifecycle):
    action = dashboard_lifecycle["action"]
    dashboard_lifecycle["wait_for"](
        lambda: action("list-clients", check=False),
        lambda text: len(text.splitlines()[1:]) == 2,
        "second terminal did not attach",
    )
    action("go-to-tab-name", "dashboard")
    dashboard_lifecycle["press_key"](b" ")


@then("the Workdash permission prompt is available again in that tab")
def _verify_new_plugin_prompt(dashboard_lifecycle):
    action = dashboard_lifecycle["action"]
    [plugin] = dashboard_lifecycle["wait_for"](
        lambda: _workdash_plugin_panes(json.loads(action("list-panes", "--json", "--all"))),
        lambda plugins: any(not plugin["is_suppressed"] for plugin in plugins),
        "Workdash did not reopen its permission pane",
    )
    assert plugin["tab_name"] == "dashboard"
    action("focus-pane-id", f"plugin_{plugin['id']}")
    dashboard_lifecycle["wait_for"](
        lambda: action("dump-screen", check=False),
        lambda text: "asks permission" in text and "workdash.wasm" in text,
        "Zellij did not ask for Workdash's permissions again",
    )


@then("the permission prompt closes and the dashboard is ready to use")
def _plugin_prompt_closes(dashboard_lifecycle):
    dashboard_lifecycle["verify_plugin_prompt_closed"]()


@then("the dashboard responds to `/` and the user types text in the conversational agent pane")
def _dashboard_and_agent_are_usable(dashboard_lifecycle, original_panes):
    dashboard_lifecycle["verify_dashboard_and_agent"](original_panes)


@when(
    "the user presses `q` in the dashboard and runs `workdash` from another terminal",
    target_fixture="reopened_panes",
)
@when(
    "the user presses `q` in the dashboard and runs `workdash --debug` from another terminal",
    target_fixture="reopened_panes",
)
def _quit_and_reopen_dashboard(dashboard_lifecycle, original_panes):
    return dashboard_lifecycle["reopen_dashboard"](original_panes)


@when(
    "the user quits the dashboard, detaches, and runs `workdash --debug` from another terminal",
    target_fixture="reopened_panes",
)
def _quit_detach_and_reopen_dashboard(dashboard_lifecycle, original_panes):
    return dashboard_lifecycle["reopen_dashboard"](original_panes, detach_first=True)


@then("the reopened dashboard is usable and the existing conversational agent pane remains open")
def _reopened_dashboard_preserves_agent_work(dashboard_lifecycle, reopened_panes):
    dashboard_lifecycle["verify_reopened_dashboard_and_agent"](reopened_panes[:2])


@then("the `dashboard` tab contains the reopened dashboard above the conversational agent")
def _reopened_split(dashboard_lifecycle, reopened_panes):
    dashboard_lifecycle["wait_for_split"](reopened_panes[0])


@when(
    "the user quits the dashboard, closes its tab, detaches from Zellij, and runs `workdash --debug` from another terminal",
    target_fixture="reopened_alone_panes",
)
def _quit_and_reopen_alone_in_tab(dashboard_lifecycle, original_panes):
    return dashboard_lifecycle["reopen_dashboard_alone_in_tab"](original_panes)


@then(
    "the `dashboard` tab contains the reopened dashboard above a new configured conversational agent"
)
def _dashboard_tab_and_assistant_recreated(dashboard_lifecycle, reopened_alone_panes):
    dashboard_lifecycle["wait_for_split"](reopened_alone_panes)


@given(
    parsers.re(
        r"the dashboard is running (?:at the selected address|(?P<secondary>with a secondary listener on the same port))$"
    ),
    target_fixture="address_recovery",
)
def _dashboard_at_selected_address(tmp_path, secondary):
    listens = ("127.0.0.2@127.0.0.1",) if secondary else ()
    with (
        _shared_socket_dir() as sockets,
        dashboard_address_recovery(tmp_path, sockets, listens=listens) as dashboard,
    ):
        yield dashboard


def _same_port_address(address_recovery):
    return f"127.0.0.2:{address_recovery['env']['WORKDASH_HOST'].rsplit(':', 1)[1]}"


@then("`workdash info` can reach the dashboard through the secondary listener")
def _dashboard_reachable_at_secondary_listener(address_recovery):
    original_address = address_recovery["env"]["WORKDASH_HOST"]
    result = address_recovery["info"](_same_port_address(address_recovery))
    assert result.returncode == 0, result.stderr
    assert f"Session: {_session_name_for_address(original_address)}" in result.stdout.splitlines()


@when(
    "the user sets `WORKDASH_HOST` to a free address and reruns `workdash` from another terminal",
    target_fixture="second_address",
)
def _start_second_dashboard_on_free_address(address_recovery):
    address = _free_dashboard_address()
    address_recovery["start"](WORKDASH_HOST=address)
    return address


@then(
    "`workdash info` reports the session named after the new port at the new address "
    "and the original session at the selected address"
)
def _both_dashboards_are_listed(address_recovery, second_address):
    for address in (address_recovery["env"]["WORKDASH_HOST"], second_address):
        result = address_recovery["info"](address)
        assert result.returncode == 0, result.stderr
        assert f"Session: {_session_name_for_address(address)}" in result.stdout.splitlines()


@when(
    "the user runs `workdash --host` from another terminal with a different host on the same port",
    target_fixture="same_port_conflict",
)
def _launch_on_same_port(address_recovery):
    env = address_recovery["env"].copy()
    env.pop("WORKDASH_HOST")
    return address_recovery["run"]("--host", _same_port_address(address_recovery), launch_env=env)


@then("Workdash refuses, names both addresses, and leaves the original dashboard running")
def _same_port_conflict_is_reported(address_recovery, same_port_conflict):
    original_address = address_recovery["env"]["WORKDASH_HOST"]
    original = address_recovery["info"](original_address)
    assert original.returncode == 0, original.stderr
    assert same_port_conflict.returncode == 1, same_port_conflict.stderr
    assert original_address in same_port_conflict.stderr
    assert _same_port_address(address_recovery) in same_port_conflict.stderr


@when(
    "the user presses `q` in the dashboard and retries the same launch",
    target_fixture="stopped_dashboard_conflict",
)
def _quit_and_retry_on_same_port(address_recovery):
    _, panes = address_recovery["quit_dashboard"]()
    return _launch_on_same_port(address_recovery), panes


@when(
    "the user presses `q` and reruns `workdash` inside the session with a different `WORKDASH_HOST`",
    target_fixture="stopped_dashboard_conflict",
)
def _quit_and_retry_inside_zellij(address_recovery):
    env = address_recovery["env"]
    dashboard, panes = address_recovery["quit_dashboard"]()
    # Retry from the sibling pane so an accidental rename changes its title.
    pane_id = next(pane for pane in panes if pane != dashboard)
    refusal = address_recovery["run"](
        launch_env={
            **env,
            "ZELLIJ": "1",
            "ZELLIJ_SESSION_NAME": _session_name_for_address(env["WORKDASH_HOST"]),
            "ZELLIJ_PANE_ID": str(pane_id),
            "WORKDASH_HOST": _same_port_address(address_recovery),
        },
    )
    return refusal, panes


@then("Workdash refuses, names both addresses, and leaves the existing panes unchanged")
@then("Workdash still refuses, names both addresses, and leaves the existing panes unchanged")
def _stopped_dashboard_conflict_is_reported(address_recovery, stopped_dashboard_conflict):
    original_address = address_recovery["env"]["WORKDASH_HOST"]
    refusal, panes = stopped_dashboard_conflict
    assert refusal.returncode == 1, refusal.stderr
    assert original_address in refusal.stderr
    assert _same_port_address(address_recovery) in refusal.stderr
    assert panes == address_recovery["terminal_panes"]()


@then("`workdash info` cannot reach the stopped dashboard")
def _dashboard_no_longer_reachable(address_recovery):
    result = address_recovery["info"](address_recovery["env"]["WORKDASH_HOST"])
    assert result.returncode == 1, result.stdout
    assert "No Workdash server is reachable" in result.stderr, result.stderr


@given(
    "the user quit Workdash 0.7.0 before upgrading, leaving its panes open",
    target_fixture="legacy_dashboard",
)
def _quit_unrecorded_dashboard(address_recovery):
    env = address_recovery["env"]
    dashboard = address_recovery["quit_dashboard"]()
    records = Path(env["HOME"]) / ".config/workdash/sessions"
    next(records.rglob(f"{_session_name_for_address(env['WORKDASH_HOST'])}.json")).unlink()
    return dashboard


@then(
    "Workdash leaves the panes unchanged and tells the user to reopen it from a pane that inherited `WORKDASH_HOST`"
)
def _unknown_address_is_reported(address_recovery, same_port_conflict, legacy_dashboard):
    original_address = address_recovery["env"]["WORKDASH_HOST"]
    assert same_port_conflict.returncode == 1, same_port_conflict.stderr
    assert _session_name_for_address(original_address) in same_port_conflict.stderr
    assert "Run 'workdash'" in same_port_conflict.stderr
    assert "pane in that session that inherited WORKDASH_HOST" in same_port_conflict.stderr
    original = address_recovery["info"](original_address)
    assert original.returncode != 0, original.stdout
    _, before = legacy_dashboard
    assert address_recovery["terminal_panes"]() == before


@when("the user runs `workdash` in a pane that inherited the address")
def _reopen_legacy_dashboard(address_recovery, legacy_dashboard):
    dashboard, _ = legacy_dashboard
    pane = f"terminal_{dashboard}"
    action = address_recovery["action"]
    action("write-chars", "--pane-id", pane, "env -u WORKDASH_SESSION_ADDRESS workdash")
    action("send-keys", "--pane-id", pane, "Enter")


@then("the dashboard serves the original address and preserves the other panes")
def _legacy_dashboard_is_recovered(address_recovery, legacy_dashboard):
    _, before = legacy_dashboard
    address_recovery["wait_for_dashboard"](address_recovery["env"]["WORKDASH_HOST"])
    after = address_recovery["terminal_panes"]()
    assert all(after.get(pane_id) == title for pane_id, title in before.items())


def _configure_conflicting_default_layout(exited_dashboard, tmp_path):
    layout = tmp_path / "default.kdl"
    wrong_address = exited_dashboard.address.replace("127.0.0.1", "127.0.0.2")
    layout.write_text(f'env {{ WORKDASH_HOST "{wrong_address}"; }}\nlayout {{ pane; }}\n')
    config = exited_dashboard.config
    config.write_text(config.read_text() + f'default_layout "{layout}"\n')


@given("a Workdash Zellij session has exited and Workdash knows its original address")
def _exited_dashboard_with_known_address(exited_dashboard, tmp_path):
    _configure_conflicting_default_layout(exited_dashboard, tmp_path)


@given(
    "an exited Workdash Zellij session has no known original address and the user has not granted Workdash plugin permissions"
)
def _exited_dashboard_with_unknown_address(exited_dashboard, tmp_path):
    assert not any(Path(exited_dashboard.env["XDG_CACHE_HOME"]).rglob("permissions.kdl"))
    _configure_conflicting_default_layout(exited_dashboard, tmp_path)
    records = Path(exited_dashboard.env["HOME"]) / ".config/workdash/sessions"
    next(records.rglob(f"{exited_dashboard.name}.json")).unlink()


@when(
    "the user reopens Workdash at that address and runs `workdash info` in a new pane without specifying an address",
    target_fixture="reopened_pane_info",
)
def _info_from_new_pane(exited_dashboard, tmp_path):
    exited_dashboard.reopen()
    return _run_info_in_new_pane(exited_dashboard, tmp_path)


def _run_info_in_new_pane(session, tmp_path):
    output = tmp_path / "pane-info"
    result = session.run(
        "--session",
        session.name,
        "action",
        "new-pane",
        "--block-until-exit",
        "--close-on-exit",
        "--",
        "/bin/sh",
        "-c",
        f'printf "%s\\n" "$WORKDASH_HOST" "$WORKDASH_TEST_SENTINEL" > {shlex.quote(str(output))}; '
        f"exec {shlex.quote(str(session.script))} info >> {shlex.quote(str(output))} 2>&1",
    )
    assert result.returncode == 0, result.stderr
    return output.read_text().splitlines()


@then("`workdash info` reports the reopened session")
def _info_reports_reopened_session(exited_dashboard, reopened_pane_info):
    assert reopened_pane_info[:2] == [exited_dashboard.address, "from-config"]
    assert f"Session: {exited_dashboard.name}" in reopened_pane_info


@when("the user tries to reopen that session with `workdash --host`", target_fixture="exit_refusal")
def _try_reopening_with_unknown_address(exited_dashboard):
    session = exited_dashboard
    return subprocess.run(
        [str(session.script), "--host", session.address],
        env=session.env,
        capture_output=True,
        text=True,
        timeout=10,
    )


@then(
    "Workdash refuses, leaves the session exited, and explains how to restore it at its original address or delete it to start fresh"
)
def _exited_session_recovery_is_reported(exited_dashboard, exit_refusal):
    name = exited_dashboard.name
    assert exit_refusal.returncode == 1, exit_refusal
    assert f"Cannot verify the Workdash address of Zellij session {name!r}" in exit_refusal.stderr
    assert (
        f"WORKDASH_HOST=<original-address> WORKDASH_SESSION_ADDRESS=<original-address> "
        f"zellij --layout-string 'layout {{}}' attach {name}"
    ) in exit_refusal.stderr
    assert (
        "Remove any conflicting address or socket settings from the Zellij config first"
        in exit_refusal.stderr
    )
    assert f"zellij delete-session {name}" in exit_refusal.stderr
    sessions = exited_dashboard.run("list-sessions", "--no-formatting").stdout.splitlines()
    assert any(line.startswith(f"{name} ") and "(EXITED" in line for line in sessions)


@when("the user restores the session with Zellij using the original address")
def _restore_exited_session_with_zellij(exited_dashboard):
    session = exited_dashboard
    result = session.run(
        "--layout-string",
        "layout {}",
        "attach",
        "-b",
        session.name,
        launch_env={
            **session.env,
            "WORKDASH_HOST": session.address,
            "WORKDASH_SESSION_ADDRESS": session.address,
        },
    )
    assert result.returncode == 0, result.stderr


@then("the saved work tab and its command are still available", target_fixture="restored_shell")
def _saved_work_tab_is_restored(exited_dashboard, tmp_path):
    session = exited_dashboard
    deadline = time.monotonic() + 10
    while True:
        result = session.run(
            "--session", session.name, "action", "list-panes", "--json", "--all", "--command"
        )
        if result.returncode == 0 and result.stdout.lstrip().startswith("["):
            work = [pane for pane in json.loads(result.stdout) if pane["tab_name"] == "work"]
            if any(
                pane["title"] == "saved-command"
                and pane["is_held"]
                and pane["terminal_command"] == f"/bin/sh {tmp_path / 'saved-command'}"
                for pane in work
            ):
                for pane in work:
                    if not pane["is_plugin"] and not pane["is_held"]:
                        return f"terminal_{pane['id']}"
        assert time.monotonic() < deadline, f"Zellij did not restore {session.name}: {result}"
        time.sleep(0.1)


@when(
    "the user tries to start Workdash at a different address from a restored pane",
    target_fixture="restored_pane_launch",
)
def _try_starting_at_a_different_address(exited_dashboard, restored_shell, tmp_path):
    session = exited_dashboard
    other = f"127.0.0.2:{session.address.rsplit(':', 1)[1]}"
    output = tmp_path / "wrong-address"
    pending = shlex.quote(str(output.with_suffix(".tmp")))
    action = ("--session", session.name, "action")
    command = (
        f"WORKDASH_HOST={other} {shlex.quote(str(session.script))} > {pending} 2>&1; "
        f'printf "%s\\n" "$?" >> {pending}; mv {pending} {shlex.quote(str(output))}'
    )
    result = session.run(*action, "write-chars", "--pane-id", restored_shell, command)
    assert result.returncode == 0, result.stderr
    result = session.run(*action, "send-keys", "--pane-id", restored_shell, "Enter")
    assert result.returncode == 0, result.stderr
    deadline = time.monotonic() + 10
    while not output.exists():
        assert time.monotonic() < deadline, "the restored shell did not finish the launch attempt"
        time.sleep(0.1)
    return other, output.read_text().splitlines()


@then("Workdash refuses to start at the different address")
def _restored_pane_cannot_change_address(exited_dashboard, restored_pane_launch):
    other, output = restored_pane_launch
    assert output == [
        f"Error: Zellij session {exited_dashboard.name!r} already uses Workdash address "
        f"{exited_dashboard.address}; cannot launch it at {other}.",
        "1",
    ]


@when(
    "the user starts Workdash from the restored work tab and runs `workdash info` in a new pane without specifying an address",
    target_fixture="reopened_pane_info",
)
def _reopen_from_restored_work_tab(exited_dashboard, restored_shell, tmp_path):
    session = exited_dashboard
    action = ("--session", session.name, "action")
    command = shlex.quote(str(session.script))
    result = session.run(*action, "write-chars", "--pane-id", restored_shell, command)
    assert result.returncode == 0, result.stderr
    result = session.run(*action, "send-keys", "--pane-id", restored_shell, "Enter")
    assert result.returncode == 0, result.stderr
    deadline = time.monotonic() + 10
    while True:
        try:
            info = session.client.request("info", {"panes": "none"})
            break
        except WorkdashControlError as error:
            if time.monotonic() >= deadline:
                screen = session.run(*action, "dump-screen", "--pane-id", restored_shell)
                pytest.fail(
                    f"dashboard did not reopen at {session.address}: {error}\n{screen.stdout}"
                )
            time.sleep(0.1)
    assert info["session"] == session.name
    clients = session.run(*action, "list-clients")
    assert clients.returncode == 0 and not clients.stdout.splitlines()[1:], clients
    return _run_info_in_new_pane(session, tmp_path)


@when(
    "the user attaches to Zellij, selects the tab containing the reopened dashboard, and presses Space there",
    target_fixture="reopened_dashboard_terminal",
)
def _select_dashboard_tab_after_restoring_session(exited_dashboard):
    session = exited_dashboard
    action = ("--session", session.name, "action")
    terminal = session.attach()
    deadline = time.monotonic() + 10
    while not session.run(*action, "list-clients").stdout.splitlines()[1:]:
        assert time.monotonic() < deadline, "Zellij terminal did not attach"
        time.sleep(0.1)
    result = session.run(*action, "go-to-tab-name", "dashboard")
    assert result.returncode == 0, result.stderr
    os.write(terminal, b" ")
    return terminal


@when(
    "the user shows floating panes and selects the Workdash permission pane",
    target_fixture="reopened_dashboard_plugin",
)
def _select_reopened_dashboard_plugin(exited_dashboard):
    session = exited_dashboard
    action = ("--session", session.name, "action")
    deadline = time.monotonic() + 10
    while True:
        panes = session.run(*action, "list-panes", "--json", "--all")
        if panes.returncode == 0:
            plugins = _workdash_plugin_panes(json.loads(panes.stdout))
            if plugins:
                [plugin] = plugins
                break
        assert time.monotonic() < deadline, "Workdash permission pane did not open"
        time.sleep(0.1)

    shown = session.run(*action, "show-floating-panes", "--tab-id", str(plugin["tab_id"]))
    assert shown.returncode in (0, 2), shown
    focused = session.run(*action, "focus-pane-id", f"plugin_{plugin['id']}")
    assert focused.returncode == 0 or (
        focused.returncode == 2
        and focused.stderr.strip() == f"Pane Plugin({plugin['id']}) is already focused"
    ), focused
    return plugin


@then("Zellij opens the Workdash permission pane in that tab")
def _plugin_opens_in_reopened_dashboard_tab(reopened_dashboard_plugin, reopened_dashboard_terminal):
    assert reopened_dashboard_plugin["tab_name"] == "dashboard"
    # The native permission overlay is rendered to the client, not stored in the plugin pane.
    output = _wait_for_initial_pty_output(
        reopened_dashboard_terminal, b"asks permission", timeout=10
    )
    assert b"workdash.wasm" in output, output[-4000:]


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
        lambda target: (
            {"session": owner, "session_id": "foreign-instance", "primary_address": address}
            if target == address
            else None
        ),
    )
    monkeypatch.setattr(cli, "_run_configure", lambda **kw: pytest.fail("unexpected setup"))
    return address, owner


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
    "a Workdash session has a running dashboard and a legacy shell pane but no assistant pane",
    target_fixture="existing_session",
)
def _existing_session(tmp_path):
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


@then(
    "the reopened dashboard is usable and the sibling shell still holds the user's work in the `user` tab"
)
def _reopened_dashboard_preserves_shell_work(dashboard_lifecycle, reopened_panes):
    dashboard_lifecycle["verify_reopened_dashboard_and_shell"](reopened_panes[:2])


@when("the user detaches and opens Workdash again")
def _reattach(existing_session):
    lifecycle, panes = existing_session
    lifecycle["reattach"](panes, sole_client=True)


@then(
    "the original dashboard remains above a new configured conversational agent in the `dashboard` tab"
)
def _assistant_restored(existing_session):
    lifecycle, (tui, _) = existing_session
    panes = lifecycle["wait_for_split"](tui)
    (assistant,) = [
        pid
        for pid, pane in panes.items()
        if pane["tab_id"] == panes[tui]["tab_id"]
        and pane["title"] == "workdash assistant"
        and not pane["exited"]
    ]
    lifecycle["type_in"](assistant, "resume work", enter=True)
    lifecycle["wait_for"](
        lambda: lifecycle["screen"](assistant),
        lambda text: "Received: resume work" in text.splitlines(),
        "restored pane did not respond as the configured agent",
    )


@then("the legacy shell stays open in the `user` tab")
def _legacy_shell_moved(existing_session):
    lifecycle, (_, shell) = existing_session
    assert lifecycle["panes"]()[shell]["tab_name"] == "user"


@given("the user tracks issues from `owner/repo` and `owner/dashboard`")
def _dashboard_has_work_items(scenario_state):
    scenario_state["work_repositories"] = ("owner/repo", "owner/dashboard")


@when(
    "opens one work terminal with `--group dashboard` and another for the `dashboard` project without `--group`",
    target_fixture="work_panes",
)
def _open_work_terminals(dashboard_lifecycle, original_panes, tmp_path):
    run = dashboard_lifecycle
    tui, _ = original_panes
    run["wait_for"](
        lambda: run["screen"](tui), lambda text: "Loaded 2 item(s)." in text, "dashboard not ready"
    )
    panes = []
    for args in (["owner/repo#1", "--group", "dashboard"], ["owner/dashboard#1"]):
        response = subprocess.run(
            [str(tmp_path / "workdash"), "terminal", *args, "--json"],
            env=run["env"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert response.returncode == 0, response.stderr
        panes.append(json.loads(response.stdout)["pane_id"])
    return panes


@then(
    "both work terminals share a `workdash group: dashboard` work tab separate from the dashboard",
    target_fixture="work_tab",
)
def _work_tab_is_separate(dashboard_lifecycle, original_panes, work_panes):
    panes = dashboard_lifecycle["panes"]()
    tui, _ = original_panes
    assert len(set(work_panes)) == 2
    work, default = (panes[pane] for pane in work_panes)
    assert work["tab_id"] == default["tab_id"]
    assert work["tab_id"] != panes[tui]["tab_id"]
    assert work["tab_name"] == "workdash group: dashboard"
    return work["tab_id"]


@when(
    parsers.parse("the user opens a terminal with `--group {group}`"), target_fixture="group_pane"
)
def _open_group_terminal(dashboard_lifecycle, tmp_path, group):
    existing_panes = dashboard_lifecycle["panes"]()
    response = subprocess.run(
        [
            str(tmp_path / "workdash"),
            "terminal",
            "owner/repo#1",
            "--group",
            *shlex.split(group),
            "--json",
        ],
        env=dashboard_lifecycle["env"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert response.returncode == 0, response.stderr
    pane_id = json.loads(response.stdout)["pane_id"]
    assert pane_id not in existing_panes
    return pane_id


@then(
    "that terminal opens in a separate work tab named `workdash group: group: dashboard`",
    target_fixture="literal_tab",
)
def _literal_group_keeps_its_name(dashboard_lifecycle, group_pane, work_tab):
    pane = dashboard_lifecycle["panes"]()[group_pane]
    assert pane["tab_name"] == "workdash group: group: dashboard"
    assert pane["tab_id"] != work_tab
    return pane["tab_id"]


@when("the user leaves unfinished work in all three terminals")
def _seed_work_terminals(dashboard_lifecycle, work_panes, group_pane):
    run = dashboard_lifecycle
    for index, pane in enumerate((*work_panes, group_pane), 1):
        run["type_in"](pane, f"draft=work-{index}; echo DRAFT_READY", enter=True)
        run["wait_for"](
            lambda: run["screen"](pane),
            lambda text: "DRAFT_READY" in text.splitlines(),
            "work terminal did not store its draft",
        )


@then("all three work terminals are still open in their original tabs with their work intact")
def _work_terminals_preserved(dashboard_lifecycle, work_panes, work_tab, group_pane, literal_tab):
    run = dashboard_lifecycle
    panes = run["panes"]()
    for index, (pane, tab) in enumerate(
        zip((*work_panes, group_pane), (work_tab, work_tab, literal_tab), strict=True), 1
    ):
        assert panes[pane]["tab_id"] == tab and not panes[pane]["exited"]
        run["type_in"](pane, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
        run["wait_for"](
            lambda: run["screen"](pane),
            lambda text: f"DRAFT:work-{index}" in text.splitlines(),
            "work terminal lost its draft",
        )


@then("the new terminal joins the original work tab for the `dashboard` group")
def _dashboard_group_reused(dashboard_lifecycle, group_pane, work_tab):
    assert dashboard_lifecycle["panes"]()[group_pane]["tab_id"] == work_tab


@then("the new terminal joins the original literal group tab")
def _literal_group_reused(dashboard_lifecycle, group_pane, literal_tab):
    assert dashboard_lifecycle["panes"]()[group_pane]["tab_id"] == literal_tab


@when(
    "the user exits Zellij with the work tabs saved and opens Workdash again",
    target_fixture="saved_work_tabs",
)
def _restore_work_tabs(dashboard_lifecycle):
    run = dashboard_lifecycle
    original_tabs = {}
    jobs = ("197", "198")
    for group, duration in zip(("dashboard", "group: dashboard"), jobs, strict=True):
        name = f"workdash group: {group}"
        panes = {pid: p for pid, p in run["panes"]().items() if p["tab_name"] == name}
        (starter,) = [
            pid for pid, pane in panes.items() if not pane["title"].startswith("terminal_")
        ]
        work_titles = sorted(pane["title"] for pid, pane in panes.items() if pid != starter)
        chrome = _work_tab_controls(run, name)
        assert work_titles and chrome
        original_tabs[name] = (work_titles, chrome)
        run["wait_for"](
            lambda: run["screen"](starter),
            lambda s: _SHELL_READY.rstrip() in s,
            "starter not ready",
        )
        run["type_in"](starter, f"sleep {duration}", enter=True)
    run["save_and_exit"](*original_tabs, *jobs)
    run["start"]()
    client = WorkdashControlClient(run["env"]["WORKDASH_HOST"])

    def dashboard_ready():
        try:
            return client.request("info", {"panes": "none"}, timeout=1)
        except WorkdashControlError:
            return None

    info = run["wait_for"](dashboard_ready, bool, "dashboard did not reopen")
    return f"terminal_{info['pane_id']}", original_tabs


def _work_tab_controls(run, tab):
    panes = json.loads(run["action"]("list-panes", "--json", "--all", "--tab"))
    return sorted(p["plugin_url"] for p in panes if p["tab_name"] == tab and p["is_plugin"])


@then(
    "the `dashboard` tab reopens with the dashboard above the conversational agent, "
    "and both work tabs reopen separately with their original panes and tab controls"
)
def _saved_work_tabs_survive(dashboard_lifecycle, saved_work_tabs):
    run = dashboard_lifecycle
    tui, original_tabs = saved_work_tabs
    current = run["wait_for_split"](tui)
    tab_ids = {current[tui]["tab_id"]}
    for name, (work_titles, chrome) in original_tabs.items():
        panes = [p for p in current.values() if p["tab_name"] == name]
        (tab_id,) = {p["tab_id"] for p in panes}
        assert tab_id not in tab_ids
        tab_ids.add(tab_id)
        assert (
            sorted(p["title"] for p in panes if p["title"].startswith("terminal_")) == work_titles
        )
        assert len(panes) == len(work_titles) + 1
        assert any(p["is_held"] and "sleep " in p["terminal_command"] for p in panes)
        assert _work_tab_controls(run, name) == chrome


@then("new terminals for `dashboard` and `group: dashboard` still join their respective work tabs")
def _restored_work_tabs_are_reused(dashboard_lifecycle, tmp_path):
    panes = dashboard_lifecycle["panes"]
    for group in ("dashboard", "group: dashboard"):
        name = f"workdash group: {group}"
        current = panes()
        restored_tabs = {pane["tab_id"] for pane in current.values() if pane["tab_name"] == name}
        assert len(restored_tabs) == 1, current
        (restored_tab,) = restored_tabs
        new_pane = _open_group_terminal(dashboard_lifecycle, tmp_path, shlex.quote(group))
        current = panes()
        assert current[new_pane]["tab_id"] == restored_tab
        assert {pane["tab_id"] for pane in current.values() if pane["tab_name"] == name} == {
            restored_tab
        }


@given("a saved Workdash session has a work tab named `user` and a spare dashboard shell")
def _save_user_work_tab(dashboard_lifecycle):
    run = dashboard_lifecycle
    tui, assistant = run["launch_dashboard"]()
    run["approve_plugin"]()
    run["verify_dashboard_and_agent"]((tui, assistant))
    tab = str(run["panes"]()[tui]["tab_id"])
    run["action"]("new-pane", "--tab-id", tab, "--name", "spare shell", "--no-focus")
    run["action"](
        "new-tab",
        "--name",
        "user",
        "--no-focus",
        "--layout-string",
        'layout { pane name="workdash user shell"; }',
    )
    run["save_and_exit"]("user", "workdash user shell", "spare shell")


@when("the user opens Workdash again", target_fixture="restored_user_session_fd")
def _restore_user_session(dashboard_lifecycle):
    return dashboard_lifecycle["start"]()


@then("Workdash warns that it cannot safely reuse the `user` tab")
def _reports_unknown_user_tab(dashboard_lifecycle, restored_user_session_fd):
    run = dashboard_lifecycle
    run["wait_for"](
        lambda: run["cli_output"][restored_user_session_fd],
        lambda out: b"cannot safely reuse the `user` tab" in out,
        "Workdash did not warn about the restored user tab",
    )


@then(
    "the original `workdash user shell` stays open in the `user` tab "
    "and the spare shell stays open in the `dashboard` tab"
)
def _keeps_user_tab_and_dashboard_shell(dashboard_lifecycle):
    panes = dashboard_lifecycle["panes"]().values()
    (user_shell,) = [p for p in panes if p["tab_name"] == "user"]
    (spare_shell,) = [p for p in panes if p["title"] == "spare shell"]
    assert user_shell["title"] == "workdash user shell" and not user_shell["exited"]
    assert spare_shell["tab_name"] == "dashboard" and not spare_shell["exited"]


@when("quits the dashboard and detaches")
def _quit_and_detach(dashboard_lifecycle, original_panes):
    tui, _ = original_panes
    dashboard_lifecycle["verify_dashboard_and_agent"](original_panes)
    dashboard_lifecycle["type_in"](tui, "q")
    dashboard_lifecycle["wait_for"](
        lambda: dashboard_lifecycle["screen"](tui),
        lambda text: "Ctrl+Q" in text,
        "dashboard did not quit",
    )
    dashboard_lifecycle["detach"]()


@given("the dashboard is configured with a secondary listener", target_fixture="secondary_address")
def _configure_secondary_listener(dashboard_lifecycle):
    env = dashboard_lifecycle["env"]
    port = int(env["WORKDASH_HOST"].split(":")[1])
    host = "127.0.0.2"
    config = Path(env["HOME"]) / ".config/workdash/config.json"
    settings = json.loads(config.read_text())
    settings["listens"] = [f"{host}@127.0.0.1"]
    config.write_text(json.dumps(settings))
    return host, port


@when(
    "another program takes the dashboard's secondary listener address",
    target_fixture="busy_listener",
)
def _occupy_listener(secondary_address):
    with socket.socket() as listener:
        listener.bind(secondary_address)
        listener.listen()
        host, port = secondary_address
        yield f"{host}:{port}"


@when("the user runs `workdash` to reopen the session", target_fixture="reopen_result")
def _reopen_session(dashboard_lifecycle):
    return dashboard_lifecycle["run_to_exit"]()


@then("the command fails and names the occupied address")
def _startup_failure_visible(busy_listener, reopen_result):
    status, output = reopen_result
    assert status != 0
    assert f"Cannot bind Workdash server at {busy_listener}" in output
    assert os.strerror(errno.EADDRINUSE) in output


@then("the conversational agent is still running")
def _conversation_survives_failed_reopen(dashboard_lifecycle, original_panes):
    run = dashboard_lifecycle
    _, assistant = original_panes
    assert not run["clients"]()
    assert not run["panes"]()[assistant]["exited"]
    run["type_in"](assistant, " continued", enter=True)
    run["wait_for"](
        lambda: run["screen"](assistant),
        lambda text: "Received: work-in-progress continued" in text.splitlines(),
        "original agent did not respond to the continued draft",
    )


@when(
    "closes the assistant and moves the dashboard pane beside a work shell",
    target_fixture="existing_session",
)
def _move_dashboard_to_work_tab(dashboard_lifecycle, original_panes, monkeypatch):
    from workdash.launcher import zellij

    run = dashboard_lifecycle
    tui, assistant = original_panes
    run["filter_items"](tui)
    action, panes = run["action"], run["panes"]
    original_tab = panes()[tui]["tab_id"]
    action("close-pane", "-p", assistant)
    action("new-pane", "--tab-id", str(original_tab), "--no-focus")
    tab = int(action("new-tab", "--name", "project").strip())
    (shell,) = [pid for pid, pane in panes().items() if pane["tab_id"] == tab]
    run["type_in"](shell, "draft=preserved; echo DRAFT_READY", enter=True)
    run["wait_for"](
        lambda: run["screen"](shell),
        lambda text: "DRAFT_READY" in text.splitlines(),
        "shell not ready",
    )
    with monkeypatch.context() as patch:
        for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
            patch.setenv(key, run["env"][key])
        zellij.move_live_panes_to_group_tab(
            _session_name_for_address(run["env"]["WORKDASH_HOST"]), [tui], "project", context="test"
        )
    assert panes()[tui]["tab_id"] == tab
    assert not any(p["title"] == "workdash assistant" for p in panes().values())
    return run, (tui, shell)


@then("the user's work shell stays in its own tab with its work intact")
def _work_shell_preserved(existing_session):
    run, (_, shell) = existing_session
    assert run["panes"]()[shell]["tab_name"] == "project"
    run["type_in"](shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
    run["wait_for"](
        lambda: run["screen"](shell),
        lambda text: "DRAFT:preserved" in text.splitlines(),
        "shell lost its draft",
    )


@when(
    "the user renames the dashboard tab and its assistant pane and opens Workdash again",
    target_fixture="renamed_dashboard_tab",
)
def _reattach_with_renamed_assistant(dashboard_lifecycle, original_panes):
    tui, assistant = original_panes
    tab = dashboard_lifecycle["panes"]()[tui]["tab_id"]
    dashboard_lifecycle["action"]("rename-pane", "-p", assistant, "conversation")
    dashboard_lifecycle["action"]("rename-tab", "--tab-id", str(tab), "my dashboard")
    dashboard_lifecycle["reattach"](original_panes)
    return tab


@then(
    "the original tab is named `dashboard` again and the renamed assistant still holds the user's work below the original dashboard"
)
def _renamed_assistant_preserved(dashboard_lifecycle, original_panes, renamed_dashboard_tab):
    tui, assistant = original_panes
    panes = dashboard_lifecycle["wait_for_split"](tui, assistant)
    assert panes[tui]["tab_id"] == renamed_dashboard_tab
    assert panes[assistant]["title"] == "conversation"
    assert "work-in-progress" in dashboard_lifecycle["screen"](assistant)


@when("the user closes the assistant and reopens Workdash but the assistant fails to start")
def _reattach_with_failing_assistant(dashboard_lifecycle, original_panes, tmp_path):
    (tmp_path / "agent").write_text("#!/bin/sh\necho 'Could not load agent settings'\nexit 23\n")
    dashboard_lifecycle["action"]("close-pane", "-p", original_panes[1])
    dashboard_lifecycle["reattach"](original_panes)


@then("the original dashboard is still usable and the assistant pane shows its startup failure")
def _assistant_failure_is_visible(dashboard_lifecycle, original_panes):
    tui, assistant = original_panes
    lifecycle = dashboard_lifecycle
    panes = lifecycle["wait_for"](
        lifecycle["panes"],
        lambda panes: any(
            p["title"] == "workdash assistant" and p["exited"] for p in panes.values()
        ),
        "failed assistant pane did not stay open",
    )
    (failed,) = [pid for pid, p in panes.items() if p["title"] == "workdash assistant"]
    assert failed != assistant
    assert panes[failed]["tab_id"] == panes[tui]["tab_id"]
    assert panes[tui]["pane_y"] < panes[failed]["pane_y"]
    output = lifecycle["screen"](failed)
    assert "Could not load agent settings" in output
    assert "Workdash assistant failed (exit 23)" in output
    lifecycle["filter_items"](tui)
    assert len(lifecycle["clients"]()) == 2


@when(
    "the user opens Workdash from a second terminal without detaching the first",
    target_fixture="second_terminal",
)
def _open_second_terminal(dashboard_lifecycle):
    return dashboard_lifecycle["start"]()


@then("Workdash warns that moving panes and restoring the assistant must wait")
def _cleanup_deferred(dashboard_lifecycle, second_terminal):
    dashboard_lifecycle["wait_for"](
        lambda: dashboard_lifecycle["cli_output"][second_terminal],
        lambda out: (
            b"Dashboard cleanup deferred" in out
            and b"cannot restore the dashboard assistant" in out
        ),
        "cleanup and assistant deferral were not reported",
    )


@then("the original dashboard and shell remain available")
def _original_dashboard_and_shell_remain(dashboard_lifecycle, original_panes):
    tui, shell = original_panes
    lifecycle = dashboard_lifecycle
    panes = lifecycle["panes"]()
    assert panes[tui]["tab_name"] == panes[shell]["tab_name"] == "dashboard"
    assert "(q)uit" in lifecycle["screen"](tui)
    lifecycle["type_in"](shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
    lifecycle["wait_for"](
        lambda: lifecycle["screen"](shell),
        lambda text: "DRAFT:work-in-progress" in text.splitlines(),
        "sibling shell lost its draft",
    )


@given(
    parsers.parse(
        'the user\'s Zellij configuration sets "{setting}" so panes would use a different '
        "Zellij socket directory than the launching terminal"
    ),
    target_fixture="reserved_config",
)
@given(
    parsers.parse('the user\'s Zellij configuration sets "{setting}"'),
    target_fixture="reserved_config",
)
def _configure_reserved_setting(tmp_path, setting):
    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")
    if setting == "XDG_RUNTIME_DIR" and sys.platform != "linux":
        pytest.skip("Zellij uses XDG_RUNTIME_DIR on Linux")
    with _private_socket_dir() as sockets, _private_socket_dir() as other_sockets:
        script, env = _dashboard_startup_environment(tmp_path, sockets)
        if setting == "XDG_RUNTIME_DIR":
            env.pop("ZELLIJ_SOCKET_DIR")
            env["XDG_RUNTIME_DIR"] = sockets
        config = Path(env["ZELLIJ_CONFIG_FILE"])
        original = config.read_text()
        value = "127.0.0.2" if setting == "WORKDASH_HOST" else other_sockets
        conflicting = original + f'env {{ "{setting}" "{value}"; }}\n'
        config.write_text(conflicting)
        clients = []
        try:
            yield {
                "script": script,
                "env": env,
                "config": config,
                "original": original,
                "conflicting": conflicting,
                "clients": clients,
            }
        finally:
            _cleanup_sessions(zellij, env, clients)


@when("the user starts Workdash from outside Zellij", target_fixture="reserved_config_result")
def _launch_with_reserved_config(reserved_config):
    env = reserved_config["env"]
    return _run_dashboard_terminal(
        reserved_config["script"],
        env,
        _session_name_for_address(env["WORKDASH_HOST"]),
        reserved_config["clients"],
    )


@then("Workdash refuses and tells the user to remove the variable from the Zellij configuration")
def _reserved_variable_is_reported(reserved_config, reserved_config_result):
    config = reserved_config["config"]
    status, output = reserved_config_result
    assert status == 1, output
    assert f"Remove WORKDASH_HOST from {config}" in output
    assert config.read_text() == reserved_config["conflicting"]


@then("Workdash refuses and tells the user to set the socket directory in the launching terminal")
def _conflicting_socket_directory_is_reported(reserved_config, reserved_config_result):
    status, output = reserved_config_result
    assert status == 1, output
    assert str(reserved_config["config"]) in output
    assert "set it in the launching terminal instead" in output
    assert reserved_config["config"].read_text() == reserved_config["conflicting"]


@when("the user removes the setting and starts Workdash again", target_fixture="dashboard_fd")
def _remove_reserved_setting(reserved_config):
    reserved_config["config"].write_text(reserved_config["original"])
    env = reserved_config["env"]
    name = _session_name_for_address(env["WORKDASH_HOST"])
    pid, fd = _start_dashboard_terminal(reserved_config["script"], env)
    reserved_config["clients"].append((name, pid, fd))
    return fd


@then("the dashboard serves the selected address")
def _dashboard_uses_selected_address(reserved_config, dashboard_fd):
    _wait_for_initial_pty_output(dashboard_fd, b"Loaded 0 item(s).", timeout=15)
    address = reserved_config["env"]["WORKDASH_HOST"]
    assert WorkdashControlClient(address).dashboard_session(timeout=2) == _session_name_for_address(
        address
    )
