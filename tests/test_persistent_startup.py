"""Persistent dashboard startup behavior at the Zellij boundary."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from workdash import config, launcher
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.session import WorkdashControlError
from workdash.dashboard_address import DashboardAddressHint
from zellij_pane_launch import mark_pane_started, pane_launch, stub_zellij_attach

ADDRESS = "127.0.0.1:9432"
SESSION = "workdash-9432"


@pytest.fixture
def no_dashboard_at_address(monkeypatch):
    monkeypatch.setenv("WORKDASH_HOST", ADDRESS)
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", lambda address: None)


def test_exited_session_recovery_failure_does_not_create_a_new_session(
    monkeypatch, no_dashboard_at_address
):
    calls = []
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")

    def run(command, **kwargs):
        calls.append(command)
        if "attach" in command:
            raise subprocess.CalledProcessError(1, command, stderr="recovery failed")
        return subprocess.CompletedProcess(
            command, 0, f"{SESSION} [Created now] (EXITED - attach to resurrect)\n", ""
        )

    monkeypatch.setattr(launcher.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="recovery failed"):
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"])
    assert calls == [
        ["/zellij", "list-sessions", "--no-formatting"],
        [
            "/zellij",
            "--layout-string",
            "session_serialization true\ndisable_session_metadata false\nlayout {}",
            "attach",
            "-b",
            SESSION,
        ],
    ]


def test_exited_session_restarts_dashboard_in_its_tab(
    monkeypatch, no_dashboard_at_address, startup_config
):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(sys, "argv", ["workdash"])
    panes = {
        "terminal_4": {
            "id": 4,
            "title": "workdash tui",
            "tab_name": "dashboard",
            "tab_id": 3,
            "exited": True,
        },
        "terminal_5": {"id": 5, "title": "work", "tab_name": "project", "tab_id": 4},
    }
    resurrected = False

    def run(command, **kwargs):
        nonlocal resurrected
        if command[1] == "list-sessions":
            output = f"{SESSION} [Created now] (EXITED - attach to resurrect)\n"
        elif command[-3:] == ["attach", "-b", SESSION]:
            assert "-f" not in command
            resurrected = True
            output = ""
        else:
            assert resurrected and command[:4] == ["/zellij", "--session", SESSION, "action"]
            action, *options = command[4:]
            output = ""
            if action == "list-panes":
                output = json.dumps(list(panes.values()))
            elif action == "new-pane":
                tab = int(options[options.index("--tab-id") + 1])
                assert any(pane["tab_id"] == tab for pane in panes.values())
                title = options[options.index("--name") + 1]
                pane_id = 24 if title == "workdash tui" else 25
                if title == "workdash tui":
                    assert pane_launch(command)[1] == [
                        "workdash",
                        "--persistent-pane",
                        "--refresh",
                    ]
                mark_pane_started(command, str(pane_id))
                panes[f"terminal_{pane_id}"] = {
                    "id": pane_id,
                    "title": title,
                    "tab_name": "dashboard",
                    "tab_id": tab,
                }
            elif action == "close-pane":
                assert options[0] == "-p"
                del panes[options[1]]
            elif action == "focus-pane-id":
                assert options == ["terminal_24"]
            else:
                assert action == "go-to-tab-by-id", command
        return subprocess.CompletedProcess(command, 0, output, "")

    attach = stub_zellij_attach(monkeypatch, run)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: startup_config)
    assert {pane_id: (pane["title"], pane["tab_id"]) for pane_id, pane in panes.items()} == {
        "terminal_5": ("work", 4),
        "terminal_24": ("workdash tui", 3),
        "terminal_25": ("workdash assistant", 3),
    }
    attach.assert_called_once_with(["/zellij", "attach", SESSION])


@pytest.mark.parametrize(
    ("current_session", "hint", "hint_result", "swap_layout_unsupported"),
    [
        (None, None, None, False),
        (None, None, None, True),
        (SESSION, None, None, False),
        (
            SESSION,
            "127.0.0.1:9433",
            WorkdashControlError("server_unresponsive", "The hinted server did not answer."),
            False,
        ),
        (
            SESSION,
            "127.0.0.1:9433",
            WorkdashControlError("version_mismatch", "Restart the running dashboard."),
            False,
        ),
        (SESSION, "127.0.0.1:9433", ("other", "terminal_9"), False),
    ],
    ids=[
        "attach",
        "unsupported-swap-layout",
        "same-session",
        "unusable-hint",
        "version-mismatch-hint",
        "different-session-hint",
    ],
)
def test_dashboard_serving_the_derived_session_at_the_start_address_is_focused(
    monkeypatch,
    capsys,
    no_dashboard_at_address,
    current_session,
    hint,
    hint_result,
    swap_layout_unsupported,
):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        launcher,
        "recorded_dashboard_address",
        lambda session: DashboardAddressHint(hint, os.getpid()) if hint else None,
    )
    panes = [
        {"id": 1, "title": "workdash tui", "tab_name": "user", "tab_id": 0},
        {"id": 2, "title": "renamed dashboard", "tab_name": "dashboard", "tab_id": 1},
        {
            "id": 3,
            "title": "workdash assistant",
            "tab_name": "dashboard",
            "tab_id": 1,
            "pane_y": 20,
        },
    ]
    if swap_layout_unsupported:
        panes[1]["pane_y"] = 40
    focused = []

    def run(command, **kwargs):
        if command[1] == "list-sessions":
            output = f"{SESSION} [Created now]\n"
        else:
            assert command[:4] == ["/zellij", "--session", SESSION, "action"]
            action = command[4]
            if swap_layout_unsupported:
                if action == "apply-tiled-swap-layout":
                    raise subprocess.CalledProcessError(
                        2, command, stderr="unknown action: apply-tiled-swap-layout"
                    )
                if action == "toggle-pane-embed-or-floating":
                    assert command[5:] == ["--pane-id", "terminal_3"]
                    assistant = panes[2]
                    assistant["is_floating"] = not assistant.get("is_floating", False)
                    return subprocess.CompletedProcess(command, 0, "", "")
            assert action in ("list-panes", "go-to-tab-by-id", "focus-pane-id"), command
            if action == "focus-pane-id":
                focused.append(command[5:])
                if current_session:
                    raise subprocess.CalledProcessError(
                        1, command, stderr="Pane Terminal(2) is already focused"
                    )
            output = json.dumps(panes) if action == "list-panes" else ""
        return subprocess.CompletedProcess(command, 0, output, "")

    attach = stub_zellij_attach(monkeypatch, run)
    probes = []

    def probe(address):
        probes.append(address)
        if address == hint:
            if isinstance(hint_result, WorkdashControlError):
                raise hint_result
            return hint_result
        assert address == ADDRESS
        return SESSION, "terminal_2"

    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", probe)
    preflight = MagicMock(side_effect=AssertionError("must not require GitHub authentication"))
    if current_session:
        assert launcher.zellij.exec_zellij_wrapped_workdash(
            ["--refresh"], preflight, current_session=current_session
        )
        attach.assert_not_called()
    else:
        with pytest.raises(SystemExit) as result:
            launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], preflight)
        assert result.value.code == 0
        attach.assert_called_once_with(["/zellij", "attach", SESSION])
        attach.return_value.terminate.assert_not_called()
    assert probes == ([hint, ADDRESS] if hint else [ADDRESS])
    assert focused == [["terminal_2"]]
    output = capsys.readouterr()
    assert "options are ignored" in output.out
    if swap_layout_unsupported:
        assert "Warning: TUI is not above the assistant" in output.err
        assert "unknown action: apply-tiled-swap-layout" in output.err


@pytest.mark.parametrize("current_session", [None, SESSION], ids=["attach", "same-session"])
@pytest.mark.parametrize("attach_only", [True, False])
def test_older_dashboard_can_be_reopened_without_changing_its_layout(
    monkeypatch, capsys, no_dashboard_at_address, current_session, attach_only
):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher, "recorded_dashboard_address", lambda session: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session", lambda address: (SESSION, None)
    )

    def list_sessions(command, **kwargs):
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        return subprocess.CompletedProcess(command, 0, f"{SESSION} [Created now]\n", "")

    monkeypatch.setattr(launcher.subprocess, "run", list_sessions)
    native_attach = MagicMock(side_effect=SystemExit(0))
    monkeypatch.setattr(launcher.os, "execvp", native_attach)
    preflight = MagicMock(side_effect=AssertionError("must not start another dashboard"))
    if current_session:
        assert launcher.zellij.exec_zellij_wrapped_workdash(
            [], preflight, current_session=current_session, attach_only=attach_only
        )
        native_attach.assert_not_called()
    else:
        with pytest.raises(SystemExit) as result:
            launcher.zellij.exec_zellij_wrapped_workdash([], preflight, attach_only=attach_only)
        assert result.value.code == 0
        native_attach.assert_called_once_with("/zellij", ["/zellij", "attach", SESSION])
    assert "Dashboard reconciliation skipped" in capsys.readouterr().err


@pytest.mark.parametrize("hint_response", [None, ("other", "terminal_10")])
def test_a_dead_recorded_process_does_not_prevent_startup(
    monkeypatch, no_dashboard_at_address, startup_config, tmp_path, hint_response
):
    calls = []
    panes = []
    hint = "127.0.0.1:9433"
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / f"{SESSION}.address").write_text(f"{hint}\n1234\n")
    kill = MagicMock(side_effect=ProcessLookupError)
    monkeypatch.setattr(os, "kill", kill)

    def run(command, **kwargs):
        calls.append(command)
        if "list-sessions" in command:
            output = f"{SESSION} [Created now]\n"
        elif "list-panes" in command:
            output = json.dumps(panes)
        elif "new-tab" in command:
            panes.append({"id": 17, "title": "workdash tui", "tab_name": "dashboard", "tab_id": 17})
            mark_pane_started(command, "17")
            output = "17\n"
        else:
            mark_pane_started(command, "18")
            output = ""
        return subprocess.CompletedProcess(command, 0, output, "")

    attach = stub_zellij_attach(monkeypatch, run)
    probe = MagicMock(
        side_effect=lambda address: hint_response if address == hint else ("other", "terminal_9")
    )
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", probe)

    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: startup_config)
    assert [call.args[0] for call in probe.call_args_list] == [ADDRESS, hint]
    kill.assert_called_once_with(1234, 0)
    # The foreign responder at the selected address is not reused.
    assert any("new-tab" in command and "--refresh" in command for command in calls)
    attach.assert_called_once_with(["/zellij", "attach", SESSION])


def test_an_address_that_does_not_answer_stops_startup(monkeypatch, no_dashboard_at_address):
    calls = []
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    attach = stub_zellij_attach(
        monkeypatch,
        lambda command, **kw: (
            calls.append(command)
            or subprocess.CompletedProcess(command, 0, f"{SESSION} [Created now]\n", "")
        ),
    )

    def probe(address):
        raise WorkdashControlError(
            "server_unresponsive", f"The server at {address} did not answer."
        )

    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", probe)
    with pytest.raises(RuntimeError, match="Cannot tell whether a Workdash dashboard is running"):
        launcher.zellij.exec_zellij_wrapped_workdash([])

    assert calls == [["/zellij", "list-sessions", "--no-formatting"]]
    attach.assert_not_called()


@pytest.mark.parametrize("current_session", [SESSION, None], ids=["inside", "outside"])
@pytest.mark.parametrize(
    ("hint_result", "reason"),
    [
        (
            WorkdashControlError("server_unresponsive", "The server did not answer."),
            "The server did not answer.",
        ),
        (
            WorkdashControlError(
                "version_mismatch",
                "Workdash client version '1' does not match dashboard version '2'.",
            ),
            "Workdash client version '1' does not match dashboard version '2'.",
        ),
        (("other", "terminal_9"), "reported Zellij session 'other'"),
    ],
    ids=["busy", "version-mismatch", "foreign-dashboard"],
)
def test_ambiguous_recorded_address_without_a_match_stops_startup(
    monkeypatch, no_dashboard_at_address, current_session, hint_result, reason
):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    hint = "127.0.0.1:9433"
    monkeypatch.setattr(
        launcher,
        "recorded_dashboard_address",
        lambda session: DashboardAddressHint(hint, os.getpid()),
    )
    run = MagicMock(
        return_value=subprocess.CompletedProcess([], 0, f"{SESSION} [Created now]\n", "")
    )
    attach = stub_zellij_attach(monkeypatch, run)
    probe = MagicMock(side_effect=[hint_result, None] if current_session else [None, hint_result])
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", probe)
    preflight = MagicMock(return_value=None)

    with pytest.raises(RuntimeError, match=r"recorded address 127\.0\.0\.1:9433") as error:
        launcher.zellij.exec_zellij_wrapped_workdash([], preflight, current_session=current_session)

    message = str(error.value)
    assert "Retry" in message and "restart" in message
    assert reason in message
    assert [call.args[0] for call in probe.call_args_list] == (
        [hint, ADDRESS] if current_session else [ADDRESS, hint]
    )
    run.assert_called_once_with(
        ["/zellij", "list-sessions", "--no-formatting"], capture_output=True, text=True, check=True
    )
    preflight.assert_not_called()
    attach.assert_not_called()


@pytest.mark.parametrize(
    ("extra_is_floating", "failure"),
    [
        (True, None),
        (True, "no room"),
        (False, None),
        (True, "invalid config"),
        (None, "invalid config"),
    ],
    ids=["safe-split", "launch-fails", "cannot-split", "optional-config", "required-config"],
)
def test_attach_preserves_client_when_assistant_restoration_is_optional(
    monkeypatch, capsys, no_dashboard_at_address, startup_config, extra_is_floating, failure
):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    load_config = MagicMock(return_value=startup_config)
    if failure == "invalid config":
        load_config.side_effect = RuntimeError(failure)
    monkeypatch.setattr("workdash.config.load_config", load_config)
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session", lambda address: (SESSION, "terminal_8")
    )
    move = MagicMock(side_effect=RuntimeError("permission denied"))
    monkeypatch.setattr(launcher.zellij, "move_live_panes_to_group_tab", move)
    panes = [
        {"id": 8, "title": "workdash tui", "tab_name": "dashboard", "tab_id": 0},
        {
            "id": 9,
            "title": "draft",
            "tab_name": "dashboard",
            "tab_id": 0,
            "is_floating": extra_is_floating,
        },
    ]
    if extra_is_floating is None:
        panes.pop()
    actions = []

    def run(command, **kwargs):
        output = ""
        if command[1] == "list-sessions":
            output = f"{SESSION} [Created now]\n"
        else:
            action, *options = command[4:]
            actions.append(action)
            if action == "list-panes":
                output = json.dumps(panes)
            elif action == "new-pane":
                assert actions[-2] == "focus-pane-id"
                assert options[options.index("--direction") + 1] == "down"
                if failure == "no room":
                    raise subprocess.CalledProcessError(1, command, output="", stderr="no room")
                mark_pane_started(command, "10")
            else:
                assert [action, *options] in (
                    ["go-to-tab-by-id", "0"],
                    ["focus-pane-id", "terminal_8"],
                )
        return subprocess.CompletedProcess(command, 0, output, "")

    attach = stub_zellij_attach(monkeypatch, run)
    if extra_is_floating is None:
        with pytest.raises(RuntimeError, match="invalid config"):
            launcher.zellij.exec_zellij_wrapped_workdash([])
        attach.return_value.terminate.assert_called_once()
        return

    with pytest.raises(SystemExit) as result:
        launcher.zellij.exec_zellij_wrapped_workdash([])

    assert result.value.code == 0
    assert actions[-2:] == ["go-to-tab-by-id", "focus-pane-id"]
    assert ("new-pane" in actions) == (extra_is_floating and failure != "invalid config")
    attach.return_value.terminate.assert_not_called()
    warning = capsys.readouterr().err
    assert "Dashboard cleanup skipped" in warning
    if failure:
        assert failure in warning


@pytest.mark.parametrize("existing_tab", [False, True], ids=["missing-tab", "plugin-tab"])
def test_start_restores_dashboard_with_new_options(
    monkeypatch, no_dashboard_at_address, startup_config, existing_tab
):
    panes = {
        "terminal_4": {
            "id": 4,
            "title": "workdash assistant",
            "tab_name": "user",
            "tab_id": 3,
            "pane_y": 12,
        },
        "terminal_5": {"id": 5, "title": "draft", "tab_name": "user", "tab_id": 3},
    }
    if existing_tab:
        panes["plugin_4"] = {"id": 4, "is_plugin": True, "tab_name": "dashboard", "tab_id": 17}
    focused = None
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(sys, "argv", ["workdash"])
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)

    def run(command, **kwargs):
        nonlocal focused
        if command[1] == "list-sessions":
            output = f"{SESSION} [Created now]\n"
        else:
            assert command[:4] == ["/zellij", "--session", SESSION, "action"]
            action, *options = command[4:]
            output = ""
            if action == "list-panes":
                output = json.dumps(list(panes.values()))
            elif action == "new-pane" and "--plugin" in options:
                request = options[options.index("--configuration") + 1]
                ids, target = request.split(",")
                tab_id = int(target.removeprefix("target_tab_id="))
                tab_name = next(
                    pane["tab_name"] for pane in panes.values() if pane["tab_id"] == tab_id
                )
                if pane_ids := ids.removeprefix("pane_ids="):
                    for pane_id in pane_ids.split("|"):
                        panes[pane_id].update(tab_name=tab_name, tab_id=tab_id)
                else:
                    status_dir = Path(options[options.index("--cwd") + 1])
                    (status_dir / "status").write_text("permission_granted")
                output = "plugin_1\n"
            elif action in ("new-tab", "new-pane"):
                assert pane_launch(command)[1] == [
                    "workdash",
                    "--persistent-pane",
                    "--refresh",
                ]
                mark_pane_started(command, "6")
                if action == "new-tab":
                    layout = options[options.index("--layout-string") + 1]
                    assert not existing_tab and 'tab name="dashboard"' in layout
                    assert 'pane name="workdash tui"' in layout
                    title = "workdash tui"
                    output = "17\n"
                else:
                    assert existing_tab and options[options.index("--tab-id") + 1] == "17"
                    title = options[options.index("--name") + 1]
                panes["terminal_6"] = {
                    "id": 6,
                    "title": title,
                    "tab_name": "dashboard",
                    "tab_id": 17,
                }
            elif action == "close-pane":
                assert options == ["-p", "plugin_1"]
            elif action == "focus-pane-id":
                (focused,) = options
            else:
                assert action == "go-to-tab-by-id", command
        return subprocess.CompletedProcess(command, 0, output, "")

    stub_zellij_attach(monkeypatch, run)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: startup_config)
    expected = {
        "terminal_4": ("workdash assistant", 17),
        "terminal_5": ("draft", 3),
        "terminal_6": ("workdash tui", 17),
    }
    if existing_tab:
        expected["plugin_4"] = (None, 3)
    assert {
        pane_id: (pane.get("title"), pane["tab_id"]) for pane_id, pane in panes.items()
    } == expected
    assert focused == "terminal_6"


@pytest.mark.parametrize("existing_tab", [False, True], ids=["missing-tab", "plugin-tab"])
def test_a_dashboard_launch_that_never_starts_reports_the_failure(
    monkeypatch, no_dashboard_at_address, startup_config, existing_tab
):
    panes = [{"id": 4, "is_plugin": True, "tab_name": "dashboard", "tab_id": 3}]
    if not existing_tab:
        panes.clear()
    commands = []
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher, "_ZELLIJ_PANE_MARKER_TIMEOUT_SECONDS", 0)

    def run(command, **kwargs):
        commands.append(command)
        if "list-sessions" in command:
            output = f"{SESSION} [Created now]\n"
        elif "list-panes" in command:
            output = json.dumps(panes)
        elif "new-tab" in command:
            # The tab and a listed terminal do not prove the TUI command ran.
            panes.append({"id": 5, "title": "sh", "tab_name": "dashboard", "tab_id": 3})
            output = "3\n"
        elif "rename-pane" in command:
            pytest.fail("Renamed a pane that never confirmed startup")
        else:
            output = ""
        return subprocess.CompletedProcess(command, 0, output, "")

    stub_zellij_attach(monkeypatch, run)
    with pytest.raises(
        RuntimeError, match="Failed to start dashboard in Zellij: the pane never ran"
    ):
        launcher.zellij.exec_zellij_wrapped_workdash([], lambda: startup_config)
    if existing_tab:
        assert any("new-pane" in command for command in commands)
    else:
        assert sum("new-tab" in command for command in commands) == 1


@pytest.fixture
def startup_config(tmp_path):
    return WorkdashConfig(
        github_username="test",
        open_command="open",
        analysis_viewer={"command": "view", "format": "markdown", "needs_pane": True},
        agents={"agent": AgentConfig(launch="agent")},
        conversational_agent="agent",
        repositories=("test/repo",),
        workdir=str(tmp_path),
        todo_repository="test/todos",
    )


def test_start_sets_workdash_host_for_the_zellij_session(
    monkeypatch, no_dashboard_at_address, startup_config
):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda command, **kw: subprocess.CompletedProcess(command, 0, "", ""),
    )
    exec_calls = []

    def fake_execvpe(file, args, env):
        exec_calls.append((file, args, env))
        raise SystemExit(0)

    monkeypatch.setattr(launcher.os, "execvpe", fake_execvpe)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: startup_config)
    assert exec_calls[0][2]["WORKDASH_HOST"] == ADDRESS
    with open(exec_calls[0][1][2], encoding="utf-8") as layout_file:
        layout = layout_file.read()
    assert f'session_name "{SESSION}"' in layout


def test_host_flag_is_not_forwarded_to_the_dashboard_pane(monkeypatch, startup_config):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", lambda address: None)
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda command, **kw: subprocess.CompletedProcess(command, 0, "", ""),
    )
    monkeypatch.setattr(launcher.sys, "argv", ["workdash"])
    exec_calls = []

    def fake_execvpe(file, args, env):
        exec_calls.append((file, args, env))
        raise SystemExit(0)

    monkeypatch.setattr(launcher.os, "execvpe", fake_execvpe)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(
            ["--host", "127.0.0.1:9777", "--refresh"],
            lambda: startup_config,
            bind_address=("127.0.0.1", 9777),
        )
    assert "WORKDASH_HOST" not in os.environ
    assert exec_calls[0][2]["WORKDASH_HOST"] == "127.0.0.1:9777"
    with open(exec_calls[0][1][2], encoding="utf-8") as layout_file:
        layout = layout_file.read()
    assert 'session_name "workdash-9777"' in layout
    assert 'args "--persistent-pane" "--refresh"' in layout
    assert "--host" not in layout


@pytest.mark.parametrize(
    "stage", ["discover", "launch", "poll", "go-to-tab-by-id", "focus-pane-id"]
)
def test_attach_reports_failures_and_only_cleans_up_its_own_client(
    monkeypatch, no_dashboard_at_address, stage
):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session", lambda address: (SESSION, "terminal_8")
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    prefix = ["/zellij", "--session", SESSION, "action"]
    list_clients = [*prefix, "list-clients"]
    focus_target = {"go-to-tab-by-id": "0", "focus-pane-id": "terminal_8"}.get(stage)
    if focus_target is not None:
        cause = subprocess.CalledProcessError(
            1, [*prefix, stage, focus_target], output="", stderr="focus unavailable"
        )
        message = (
            "focus Zellij pane terminal_8.*focus unavailable"
            if stage == "focus-pane-id"
            else "go-to-tab-by-id.*focus unavailable"
        )
    else:
        cause, message = {
            "discover": (subprocess.TimeoutExpired(list_clients, 2), "list-clients.*timed out"),
            "launch": (PermissionError("permission denied"), "attach.*permission denied"),
            "poll": (
                subprocess.CalledProcessError(1, list_clients, stderr="client list unavailable"),
                "list-clients.*client list unavailable",
            ),
        }[stage]
    existing_clients = subprocess.CompletedProcess(list_clients, 0, "CLIENT_ID\n1\n", "")
    joined_clients = subprocess.CompletedProcess(list_clients, 0, "CLIENT_ID\n1\n2\n", "")
    client = MagicMock()
    attach = MagicMock(return_value=client, side_effect=cause if stage == "launch" else None)
    monkeypatch.setattr(launcher.subprocess, "Popen", attach)

    def run(command, **kwargs):
        if command[1] == "list-sessions":
            return subprocess.CompletedProcess(command, 0, f"{SESSION} [Created now]\n", "")
        if command == list_clients:
            if stage == "discover" or (stage == "poll" and attach.called):
                raise cause
            return joined_clients if attach.called else existing_clients
        assert command[:4] == prefix
        if command[4:] == [stage, focus_target]:
            raise cause
        if command[4] == "list-panes":
            panes = [
                {"id": 8, "title": "workdash tui", "tab_name": "dashboard", "tab_id": 0},
                {
                    "id": 9,
                    "title": "workdash assistant",
                    "tab_name": "dashboard",
                    "tab_id": 0,
                    "pane_y": 10,
                },
            ]
            return subprocess.CompletedProcess(command, 0, json.dumps(panes), "")
        assert command[4:] == ["go-to-tab-by-id", "0"]
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    with pytest.raises(RuntimeError, match=message) as error:
        launcher.zellij.exec_zellij_wrapped_workdash([])

    assert SESSION in str(error.value)
    assert error.value.__cause__ is cause
    if stage == "discover":
        attach.assert_not_called()
    else:
        attach.assert_called_once_with(["/zellij", "attach", SESSION])
    assert (
        client.terminate.call_count
        == client.wait.call_count
        == (stage not in {"discover", "launch"})
    )


@pytest.mark.parametrize(
    ("fullscreen_id", "toggle_fails", "cleanup_refused"),
    [(1, False, True), (2, False, True), (3, False, True), (1, True, True), (1, True, False)],
    ids=["tui", "assistant", "user-pane", "optional-fullscreen", "required-fullscreen"],
)
def test_attach_restores_fullscreen_without_reordering_after_cleanup_refusal(
    monkeypatch, capsys, no_dashboard_at_address, fullscreen_id, toggle_fails, cleanup_refused
):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session", lambda address: (SESSION, "terminal_1")
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    focused = []
    panes = [
        {"id": 1, "title": "workdash tui", "tab_name": "dashboard", "tab_id": 0},
        {
            "id": 2,
            "title": "workdash assistant",
            "tab_name": "dashboard",
            "tab_id": 0,
            "pane_x": 40,
        },
        {"id": 3, "title": "draft", "tab_name": "dashboard", "tab_id": 0, "pane_x": 80},
    ]
    fullscreen_pane = panes[fullscreen_id - 1]
    fullscreen_pane["is_fullscreen"] = True

    def run(command, **kwargs):
        if command[1] == "list-sessions":
            output = f"{SESSION} [Created now]\n"
        elif command[4] == "list-panes":
            output = json.dumps(panes)
        else:
            if command[4] == "toggle-fullscreen":
                assert command[5:] == ["--pane-id", f"terminal_{fullscreen_id}"]
                assert fullscreen_id != 3 and fullscreen_pane["is_fullscreen"]
                if toggle_fails:
                    raise subprocess.CalledProcessError(
                        1, command, output="", stderr="fullscreen unavailable"
                    )
                fullscreen_pane["is_fullscreen"] = False
            elif command[4] == "focus-pane-id":
                focused.append(command[5])
            else:
                assert command[4] == "go-to-tab-by-id", command
            output = ""
        return subprocess.CompletedProcess(command, 0, output, "")

    move = MagicMock(
        side_effect=RuntimeError("Zellij permission was refused; panes were not moved.")
    )
    if cleanup_refused:
        monkeypatch.setattr(launcher.zellij, "move_live_panes_to_group_tab", move)
    else:
        panes.pop()
    attach = stub_zellij_attach(monkeypatch, run)
    if not cleanup_refused:
        with pytest.raises(RuntimeError, match="fullscreen unavailable"):
            launcher.zellij.exec_zellij_wrapped_workdash([])
        attach.return_value.terminate.assert_called_once()
        assert not focused
        return

    with pytest.raises(SystemExit) as result:
        launcher.zellij.exec_zellij_wrapped_workdash([])

    assert result.value.code == 0
    assert focused == ["terminal_1"]
    assert move.call_args.args == (SESSION, ["terminal_3"], "user")
    assert fullscreen_pane["is_fullscreen"] == (fullscreen_id == 3 or toggle_fails)
    attach.return_value.terminate.assert_not_called()
    warning = capsys.readouterr().err
    assert "Dashboard cleanup skipped" in warning
    if toggle_fails:
        assert "fullscreen unavailable" in warning


def test_attach_reports_missing_tui_when_server_is_running(monkeypatch, no_dashboard_at_address):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session", lambda address: (SESSION, "terminal_1")
    )

    def run(command, **kwargs):
        if command[1] == "list-sessions":
            output = f"{SESSION} [Created now]\n"
        else:
            assert command[1:5] == ["--session", SESSION, "action", "list-panes"], command
            output = "[]"
        return subprocess.CompletedProcess(command, 0, output, "")

    stub_zellij_attach(monkeypatch, run)
    with pytest.raises(RuntimeError, match="running.*TUI pane.*missing"):
        launcher.zellij.exec_zellij_wrapped_workdash([])


def test_attach_moves_and_renames_legacy_assistant(monkeypatch, no_dashboard_at_address):
    panes = {
        "terminal_1": {"id": 1, "title": "workdash tui", "tab_name": "dashboard", "tab_id": 2},
        "terminal_2": {
            "id": 2,
            "title": "workdash agent",
            "tab_name": "project",
            "tab_id": 3,
            "pane_y": 12,
        },
        "terminal_3": {"id": 3, "title": "work", "tab_name": "project", "tab_id": 3},
    }
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session", lambda address: (SESSION, "terminal_1")
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)

    def run(command, **kwargs):
        if command[1] == "list-sessions":
            output = f"{SESSION} [Created now]\n"
        else:
            assert command[:4] == ["/zellij", "--session", SESSION, "action"]
            action, *options = command[4:]
            output = ""
            if action == "list-panes":
                output = json.dumps(list(panes.values()))
            elif action == "rename-pane":
                assert options[0] == "-p"
                panes[options[1]]["title"] = options[2]
            elif action == "new-pane" and "--plugin" in options:
                request = options[options.index("--configuration") + 1]
                ids, target = request.split(",")
                tab_id = int(target.removeprefix("target_tab_id="))
                tab_name = next(
                    pane["tab_name"] for pane in panes.values() if pane["tab_id"] == tab_id
                )
                if pane_ids := ids.removeprefix("pane_ids="):
                    for pane_id in pane_ids.split("|"):
                        panes[pane_id].update(tab_name=tab_name, tab_id=tab_id)
                else:
                    status_dir = Path(options[options.index("--cwd") + 1])
                    (status_dir / "status").write_text("permission_granted")
                output = "plugin_1\n"
            elif action == "close-pane":
                assert options == ["-p", "plugin_1"]
            else:
                assert action in ("go-to-tab-by-id", "focus-pane-id"), command
        return subprocess.CompletedProcess(command, 0, output, "")

    stub_zellij_attach(monkeypatch, run)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash([])

    assert {pane_id: (pane["title"], pane["tab_id"]) for pane_id, pane in panes.items()} == {
        "terminal_1": ("workdash tui", 2),
        "terminal_2": ("workdash assistant", 2),
        "terminal_3": ("work", 3),
    }


@pytest.mark.parametrize("has_dashboard", [False, True], ids=["missing-tab", "plugin-tab"])
def test_attach_restores_displaced_tui_and_recreates_assistant(
    monkeypatch, no_dashboard_at_address, startup_config, has_dashboard
):
    tabs = {3: "project", 4: "user"}
    panes = {
        "terminal_1": {"id": 1, "title": "workdash tui", "tab_name": "project", "tab_id": 3},
        "terminal_2": {"id": 2, "title": "coding agent", "tab_name": "project", "tab_id": 3},
        "terminal_3": {"id": 3, "title": "draft", "tab_name": "user", "tab_id": 4},
    }
    if has_dashboard:
        tabs[2] = "dashboard"
        panes["plugin_2"] = {
            "id": 2,
            "title": "plugin",
            "is_plugin": True,
            "tab_name": "dashboard",
            "tab_id": 2,
        }
    focused_pane = "terminal_2"
    focused_tab = 3
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session", lambda address: (SESSION, "terminal_1")
    )
    monkeypatch.setattr("workdash.config.load_config", lambda: startup_config)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)

    def run(command, **kwargs):
        nonlocal focused_pane, focused_tab
        if command[1] == "list-sessions":
            output = f"{SESSION} [Created now]\n"
        else:
            assert command[:4] == ["/zellij", "--session", SESSION, "action"]
            action, *options = command[4:]
            output = ""
            if action == "list-panes":
                output = json.dumps(list(panes.values()))
            elif action == "new-tab":
                tab_id = max(tabs) + 1
                tabs[tab_id] = options[0].removeprefix("--name=")
                output = f"{tab_id}\n"
            elif action == "new-pane" and "--plugin" in options:
                request = options[options.index("--configuration") + 1]
                ids, target = request.split(",")
                tab_id = int(target.removeprefix("target_tab_id="))
                if pane_ids := ids.removeprefix("pane_ids="):
                    for pane_id in pane_ids.split("|"):
                        panes[pane_id].update(tab_name=tabs[tab_id], tab_id=tab_id)
                else:
                    status_dir = Path(options[options.index("--cwd") + 1])
                    (status_dir / "status").write_text("permission_granted")
                panes["plugin_99"] = {"id": 99, "is_plugin": True, "tab_id": focused_tab}
                output = "plugin_99\n"
            elif action == "new-pane":
                tab_id = int(options[options.index("--tab-id") + 1])
                pane_id = max(pane["id"] for pane in panes.values()) + 1
                panes[f"terminal_{pane_id}"] = {
                    "id": pane_id,
                    "title": options[options.index("--name") + 1],
                    "tab_name": tabs[tab_id],
                    "tab_id": tab_id,
                }
                mark_pane_started(command, str(pane_id))
            elif action == "close-pane":
                assert options[0] == "-p"
                del panes[options[1]]
            elif action == "go-to-tab-by-id":
                focused_tab = int(options[0])
            elif action == "focus-pane-id":
                (pane_id,) = options
                if panes[pane_id]["tab_id"] == focused_tab:
                    focused_pane = pane_id
            else:
                pytest.fail(f"Unexpected Zellij action: {command}")
        return subprocess.CompletedProcess(command, 0, output, "")

    stub_zellij_attach(monkeypatch, run)
    with pytest.raises(SystemExit) as result:
        launcher.zellij.exec_zellij_wrapped_workdash([])

    assert result.value.code == 0
    assert focused_pane == "terminal_1"
    expected = {
        "terminal_1": ("workdash tui", "dashboard"),
        "terminal_2": ("coding agent", "project"),
        "terminal_3": ("draft", "user"),
        "terminal_4": ("workdash assistant", "dashboard"),
    }
    if has_dashboard:
        expected["plugin_2"] = ("plugin", "user")
    assert {
        pane_id: (pane["title"], pane["tab_name"]) for pane_id, pane in panes.items()
    } == expected
