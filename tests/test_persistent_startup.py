"""Persistent dashboard startup behavior at the Zellij boundary."""

import json
import os
import re
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from workdash import dashboard_record, launcher
from workdash import workdash as cli
from workdash.config import ZELLIJ_VERSION, WorkdashConfig
from workdash.control import client as control_client
from workdash.dashboard_record import DashboardRecord, DashboardRecords
from zellij_pane_launch import mark_pane_started

CONTROL_ADDRESS = ("127.0.0.1", 9432)
ADDRESS = "127.0.0.1:9432"
SESSION = "workdash-9432"


@pytest.mark.parametrize("custom_sockets", [None, "explicit", "runtime", "tmp_fallback"])
def test_exited_session_with_pre_upgrade_record(monkeypatch, tmp_path, custom_sockets):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.delenv("ZELLIJ_SOCKET_DIR", raising=False)
    if custom_sockets == "explicit":
        monkeypatch.setenv("ZELLIJ_SOCKET_DIR", str(tmp_path / "sockets"))
    elif custom_sockets == "runtime":
        if sys.platform != "linux":
            pytest.skip("Zellij uses XDG_RUNTIME_DIR on Linux")
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    elif custom_sockets == "tmp_fallback":
        if sys.platform != "linux":
            pytest.skip("Linux runtime socket selection")
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.delenv("TMPDIR", raising=False)
    elif sys.platform == "linux":
        monkeypatch.setenv("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    directory = dashboard_record.SESSIONS_DIR
    directory.mkdir()
    record = directory / f"{SESSION}.json"
    legacy = {
        "schema_version": 1,
        "session": SESSION,
        "dashboard": {
            "pid": None,
            "address": ADDRESS,
            "pane_id": None,
        },
    }
    record.write_text(json.dumps(legacy))

    def run(command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, f"zellij {ZELLIJ_VERSION}\n", "")
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        return subprocess.CompletedProcess(command, 0, f"{SESSION} [Created now] (EXITED)\n", "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", lambda *args: pytest.fail("unexpected attachment"))
    other = ("127.0.0.2", CONTROL_ADDRESS[1])
    preflight = Mock(side_effect=WorkdashConfig)
    with pytest.raises(
        RuntimeError,
        match=f"{SESSION}.*{ADDRESS}.*127.0.0.2"
        if not custom_sockets
        else f"{SESSION}.*original address.*delete-session {SESSION}",
    ):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [],
            preflight,
            control_address=other if not custom_sockets else CONTROL_ADDRESS,
        )
    if not custom_sockets:
        preflight.assert_not_called()
    assert json.loads(record.read_text()) == legacy


def test_exited_session_recovery_failure_does_not_create_a_new_session(monkeypatch):
    calls = []
    with DashboardRecords().dashboard_registration(
        DashboardRecord(SESSION, os.getpid(), ADDRESS), previous=None
    ):
        pass
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")

    def run(command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, f"zellij {ZELLIJ_VERSION}\n", "")
        calls.append(command)
        if "attach" in command:
            assert command[1:] == ["--layout-string", "layout {}", "attach", "-b", SESSION]
            assert kwargs["env"]["WORKDASH_HOST"] == ADDRESS
            assert kwargs["env"]["WORKDASH_SESSION_ADDRESS"] == ADDRESS
            raise subprocess.CalledProcessError(1, command, stderr="recovery failed")
        return subprocess.CompletedProcess(
            command, 0, f"{SESSION} [Created now] (EXITED - attach to resurrect)\n", ""
        )

    monkeypatch.setattr(launcher.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="recovery failed"):
        launcher.zellij.exec_zellij_wrapped_workdash(
            ["--refresh"], lambda: WorkdashConfig(), control_address=CONTROL_ADDRESS
        )
    assert [command[1] for command in calls] == [
        "list-sessions",
        "list-sessions",
        "--layout-string",
    ]


def test_old_zellij_client_cannot_verify_a_dashboard_instance(monkeypatch):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        control_client,
        "probe_dashboard_session",
        lambda address: {
            "session": SESSION,
            "session_id": "foreign-instance",
            "socket_namespace": DashboardRecords().socket_namespace,
            "primary_address": ADDRESS,
        },
    )

    def run(command, **kwargs):
        output = "zellij 0.45.1\n" if command[1:] == ["--version"] else f"{SESSION} [Created now]\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", lambda *args: pytest.fail("unexpected attachment"))
    with pytest.raises(
        RuntimeError, match=rf"requires Zellij {re.escape(ZELLIJ_VERSION)} or later"
    ):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], control_address=CONTROL_ADDRESS, attach_only=True
        )


def test_a_dashboard_launch_that_never_starts_reports_the_failure(monkeypatch):
    calls = []
    with DashboardRecords().dashboard_registration(
        DashboardRecord(SESSION, os.getpid(), ADDRESS), previous=None
    ):
        pass
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        launcher.Zellij,
        "_attach_dashboard",
        lambda *args, restart, **kwargs: restart(),
    )
    monkeypatch.setattr(launcher, "_ZELLIJ_PANE_MARKER_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(
        launcher,
        "_read_zellij_panes",
        lambda session: [{"id": 4, "is_plugin": True, "tab_name": "dashboard", "tab_id": 3}],
    )

    def run(command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, f"zellij {ZELLIJ_VERSION}\n", "")
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, f"{SESSION} [Created now]\n", "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(
        launcher.os,
        "execvp",
        lambda *args: pytest.fail("attached to a dashboard that never started"),
    )

    with pytest.raises(
        RuntimeError, match="Failed to start dashboard in Zellij: the pane never ran"
    ):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], lambda: WorkdashConfig(), control_address=CONTROL_ADDRESS
        )
    assert any("new-pane" in command for command in calls)


def test_restart_leaves_failed_pane_when_dump_screen_is_unavailable(monkeypatch, tmp_path, capsys):
    with DashboardRecords().dashboard_registration(
        DashboardRecord(SESSION, os.getpid(), ADDRESS), previous=None
    ):
        pass
    config = tmp_path / "config.json"
    config.touch()
    monkeypatch.setattr(cli, "CONFIG_PATH", config)
    monkeypatch.setattr(cli.WorkdashCommands, "_preflight_dashboard", lambda self: WorkdashConfig())
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    attach = Mock()
    monkeypatch.setattr(launcher.subprocess, "Popen", attach)
    pane = None
    actions = []

    def run(command, **kwargs):
        nonlocal pane
        if command[1:] == ["--version"]:
            output = f"zellij {ZELLIJ_VERSION}\n"
        elif command[1:] == ["list-sessions", "--no-formatting"]:
            output = f"{SESSION} [Created now]\n"
        else:
            assert command[:4] == ["/zellij", "--session", SESSION, "action"]
            action = command[4]
            actions.append(command[4:])
            output = ""
            if action == "list-clients":
                output = "CLIENT_ID PANE_ID\n1 terminal_3\n" if attach.called else ""
            elif action == "list-panes":
                output = json.dumps([pane] if pane else [])
            elif action == "new-tab":
                mark_pane_started(command, "4")
                pane = {"id": 4, "tab_name": "dashboard", "tab_id": 0, "exited": True}
            elif action == "dump-screen":
                raise subprocess.CalledProcessError(1, command, stderr="screen unavailable")
            else:
                assert action == "close-pane", command
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(launcher.subprocess, "run", run)

    assert cli.main(["--host", ADDRESS]) == 1
    error = capsys.readouterr().err
    assert "The dashboard pane exited before serving" in error
    assert f"Inspect Zellij pane terminal_4 in session {SESSION!r}" in error
    assert ["dump-screen", "--full", "--pane-id", "terminal_4"] in actions
    assert not any(action[0] == "close-pane" for action in actions)


def test_dashboard_start_reports_pending_without_replacing_the_pane(monkeypatch):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher, "_dashboard_session_at", Mock(return_value=None))
    monkeypatch.setattr(
        launcher,
        "_read_zellij_panes",
        lambda session: [{"id": 4, "tab_name": "dashboard", "tab_id": 0}],
    )
    launches = []

    def launch(argv, **kwargs):
        launches.append(argv)
        mark_pane_started(argv, "4")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(launcher, "_run_launch_command", launch)
    elapsed = 0

    def sleep(seconds):
        nonlocal elapsed
        assert elapsed == 0, "startup kept polling after its deadline"
        elapsed = 10_000

    monkeypatch.setattr(launcher, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    zellij = launcher.Zellij()
    repair, close = Mock(), Mock()
    monkeypatch.setattr(zellij, "restore_dashboard_layout", repair)
    monkeypatch.setattr(zellij, "close_zellij_pane", close)
    with pytest.raises(RuntimeError, match="still be starting.*left open"):
        zellij.start_dashboard_in_session(SESSION, ADDRESS, [], WorkdashConfig())
    assert len(launches) == 1
    repair.assert_not_called()
    close.assert_not_called()


def test_overlapping_restart_leaves_the_new_dashboard_running(monkeypatch):
    with DashboardRecords().dashboard_registration(
        DashboardRecord(SESSION, os.getpid(), ADDRESS), previous=None
    ):
        pass
    running = False

    def list_panes(session):
        nonlocal running
        running = True
        return [{"id": 5, "tab_name": "dashboard", "title": "workdash tui"}]

    def run(command, **kwargs):
        output = (
            f"zellij {ZELLIJ_VERSION}\n"
            if command[1:] == ["--version"]
            else f"{SESSION} [Created now]\n"
        )
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        launcher.Zellij,
        "_attach_dashboard",
        lambda *args, restart, **kwargs: restart(),
    )
    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher, "_read_zellij_panes", list_panes)
    monkeypatch.setattr(
        control_client,
        "probe_dashboard_session",
        lambda address: (
            {
                "session": SESSION,
                "session_id": "instance",
                "socket_namespace": DashboardRecords().socket_namespace,
                "primary_address": ADDRESS,
            }
            if running
            else None
        ),
    )
    monkeypatch.setattr(
        launcher.Zellij, "close_zellij_pane", lambda *args: pytest.fail("closed the new dashboard")
    )
    with pytest.raises(RuntimeError, match="dashboard.*started.*retry"):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], WorkdashConfig, control_address=CONTROL_ADDRESS
        )


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("session", "Zellij session.*changed during startup; retry"),
        ("record", "address record.*changed under you; retry"),
        ("restart record", "address record.*changed under you; retry"),
        ("foreign dashboard", "serves a different Zellij session instance"),
    ],
)
def test_launch_refuses_changes_during_preflight(monkeypatch, change, error):
    records = DashboardRecords()
    record = None
    if change != "session":
        with records.dashboard_registration(
            DashboardRecord(SESSION, os.getpid(), ADDRESS), previous=None
        ):
            pass
        record = records.load(SESSION)
        path = next(dashboard_record.SESSIONS_DIR.rglob(f"{SESSION}.json"))
    session_exists = change in ("restart record", "foreign dashboard")
    foreign_dashboard = None
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        control_client, "probe_dashboard_session", lambda address: foreign_dashboard
    )

    def run(command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, f"zellij {ZELLIJ_VERSION}\n", "")
        if command == ["/zellij", "action", "list-tabs"]:
            assert change == "foreign dashboard"
            assert kwargs["env"]["ZELLIJ_SESSION_ID"] == "foreign-instance"
            raise subprocess.CalledProcessError(1, command)
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        listing = f"{SESSION} [Created now]\n" if session_exists else ""
        return subprocess.CompletedProcess(command, 0, listing, "")

    def preflight():
        nonlocal session_exists, record, foreign_dashboard
        if change == "foreign dashboard":
            foreign_dashboard = {
                "session": SESSION,
                "session_id": "foreign-instance",
                "socket_namespace": records.socket_namespace,
                "primary_address": ADDRESS,
            }
        elif record is not None:
            record = DashboardRecord(SESSION, 42, "127.0.0.2:9432")
            raw = json.loads(path.read_text())
            raw["dashboard"].update(pid=record.pid, address=record.address)
            path.write_text(json.dumps(raw))
        else:
            session_exists = True
        return WorkdashConfig()

    def execvp(file, command):
        pytest.fail(f"Unexpected launch with record {records.load(SESSION)}")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", execvp)
    with pytest.raises(RuntimeError, match=error):
        launcher.zellij.exec_zellij_wrapped_workdash([], preflight, control_address=CONTROL_ADDRESS)
    assert records.load(SESSION) == record
