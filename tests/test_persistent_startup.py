"""Persistent dashboard startup behavior at the Zellij boundary."""

import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock

import pytest

from workdash import launcher
from workdash import workdash as cli
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control import client as control_client
from workdash.control.client import WorkdashControlClient, probe_dashboard_session
from workdash.control.httpserver.app import WorkdashControlServer
from workdash.control.session import WorkdashControlError, WorkdashSession
from workdash.dashboard_record import DashboardRecord, DashboardRecords
from zellij_pane_launch import mark_pane_started, pane_launch

CONTROL_ADDRESS = ("127.0.0.1", 9432)
ADDRESS = "127.0.0.1:9432"
SESSION = "workdash-9432"


@pytest.fixture
def no_dashboard_at_address(monkeypatch):
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", lambda address: None)


@pytest.mark.parametrize("exited", [False, True], ids=["active", "exited"])
def test_unrecorded_session_cannot_be_restarted_from_outside(monkeypatch, startup_config, exited):
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    listing = f"{SESSION} [Created now]" + (" (EXITED)" if exited else "")

    def run(command, **kwargs):
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        return subprocess.CompletedProcess(command, 0, listing, "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    with pytest.raises(RuntimeError, match=f"{SESSION}.*pane.*WORKDASH_HOST"):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], lambda: startup_config, control_address=("127.0.0.2", CONTROL_ADDRESS[1])
        )
    assert DashboardRecords().load(SESSION) is None


def test_exited_session_recovery_failure_does_not_create_a_new_session(
    monkeypatch, no_dashboard_at_address
):
    calls = []
    DashboardRecords().register_dashboard(DashboardRecord(SESSION, None, ADDRESS))
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.Zellij, "_set_recovered_session_address", lambda *args: None)

    def run(command, **kwargs):
        calls.append(command)
        if "attach" in command:
            raise subprocess.CalledProcessError(1, command, stderr="recovery failed")
        return subprocess.CompletedProcess(
            command, 0, f"{SESSION} [Created now] (EXITED - attach to resurrect)\n", ""
        )

    monkeypatch.setattr(launcher.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="recovery failed"):
        launcher.zellij.exec_zellij_wrapped_workdash(
            ["--refresh"], lambda: WorkdashConfig(), control_address=CONTROL_ADDRESS
        )
    assert [command for command in calls if "list-sessions" not in command] == [
        [
            "/zellij",
            "--layout-string",
            "session_serialization true\ndisable_session_metadata false\nlayout {}",
            "attach",
            "-b",
            SESSION,
        ],
    ]


@pytest.mark.parametrize("exited", [False, True], ids=["stopped-dashboard", "exited-session"])
def test_existing_session_restarts_dashboard_in_its_tab(
    monkeypatch, no_dashboard_at_address, exited
):
    calls = []
    attaches = []
    DashboardRecords().register_dashboard(
        DashboardRecord(SESSION, _finished_process_pid(), ADDRESS)
    )
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(sys, "argv", ["workdash"])
    monkeypatch.setattr(launcher.Zellij, "_set_recovered_session_address", lambda *args: None)

    pane_reads = 0

    def load_panes(session):
        nonlocal pane_reads
        pane_reads += 1
        assert session == SESSION
        if exited and pane_reads == 1:
            assert calls[-1][-3:] == ["attach", "-b", session]
            assert "-f" not in calls[-1]
        return [
            {"id": 4, "title": "workdash tui", "is_plugin": True},
            {
                "id": 4,
                "title": "workdash tui",
                "tab_name": "dashboard",
                "tab_id": 3,
                "is_plugin": False,
                "pane_command": "/bin/bash",
            },
            {"id": 5, "title": "work", "tab_name": "project", "tab_id": 4},
        ]

    def run(command, **kwargs):
        calls.append(command)
        mark_pane_started(command, "24")
        listing = f"{SESSION} [Created now]" + (" (EXITED - attach to resurrect)" if exited else "")
        return subprocess.CompletedProcess(command, 0, stdout=f"{listing}\n", stderr="")

    def attach(file, command):
        attaches.append((file, command))
        raise SystemExit(0)

    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", load_panes)
    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", attach)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(
            ["--refresh"], lambda: WorkdashConfig(), control_address=CONTROL_ADDRESS
        )
    # The identity probe reported no dashboard, so the stale "workdash tui" pane in the
    # dashboard tab is closed; the plugin pane and the work tab are left alone.
    closes = [command for command in calls if "close-pane" in command]
    assert closes == [["/zellij", "--session", SESSION, "action", "close-pane", "-p", "terminal_4"]]
    assert not any("rename-pane" in command or "terminal_5" in command for command in calls)
    launch = next(command for command in calls if "new-pane" in command)
    assert launch[1:3] == ["--session", SESSION]
    assert launch[launch.index("--tab-id") + 1] == "3"
    assert launch[launch.index("--name") + 1] == "workdash tui"
    _, launched = pane_launch(launch)
    assert launched == [
        "env",
        f"WORKDASH_HOST={ADDRESS}",
        "workdash",
        "--persistent-pane",
        "--refresh",
    ]
    assert attaches == [("/zellij", ["/zellij", "attach", SESSION])]


def test_dashboard_serving_the_derived_session_at_the_start_address_is_attached(
    monkeypatch, capsys, no_dashboard_at_address
):
    calls = []
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: [])
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda command, **kw: subprocess.CompletedProcess(
            command, 0, f"{SESSION} [Created now]\n", ""
        ),
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: calls.append(("sleep", seconds)))
    monkeypatch.setattr(
        launcher.os,
        "execvp",
        lambda file, command: calls.append((file, command)) or (_ for _ in ()).throw(SystemExit()),
    )
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", lambda address: SESSION)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(
            ["--refresh"],
            preflight=lambda: pytest.fail("attachment must not require GitHub authentication"),
            control_address=CONTROL_ADDRESS,
        )
    assert calls == [("sleep", 1), ("/zellij", ["/zellij", "attach", SESSION])]
    assert "options are ignored" in capsys.readouterr().out


def test_a_foreign_dashboard_prevents_session_recovery(monkeypatch):
    owner = "other-session"
    server = WorkdashControlServer(
        WorkdashSession(
            config=WorkdashConfig(),
            backend=MagicMock(),
            work_items=[],
            suggestion_markers={},
            zellij_session=owner,
            primary_address=("127.0.0.1", 0),
        )
    )
    try:
        server.start()
        host, port = server._httpds[0].server_address
        address = f"{host}:{port}"
        DashboardRecords().register_dashboard(
            DashboardRecord(f"workdash-{port}", None, f"127.0.0.2:{port}")
        )
        monkeypatch.setattr(control_client, "probe_dashboard_session", probe_dashboard_session)
        monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")

        def run(command, **kwargs):
            assert command == ["/zellij", "list-sessions", "--no-formatting"]
            return subprocess.CompletedProcess(
                command, 0, f"workdash-{port} [Created now] (EXITED)\n", ""
            )

        monkeypatch.setattr(launcher.subprocess, "run", run)
        monkeypatch.setattr(
            launcher.os, "execvp", lambda *args: pytest.fail("unexpected Zellij exec")
        )
        with pytest.raises(RuntimeError) as refusal:
            launcher.zellij.exec_zellij_wrapped_workdash(
                ["--refresh"],
                lambda: pytest.fail("unexpected startup preflight"),
                control_address=(host, port),
            )
        assert owner in str(refusal.value)
        assert address in str(refusal.value)
        assert WorkdashControlClient(address).dashboard_session(timeout=2) == owner
    finally:
        server.stop()


@pytest.mark.parametrize(
    "session_exists, foreign",
    [(True, False), (False, False), (True, True), (False, True)],
    ids=[
        "attach-live-dashboard",
        "attach-during-first-launch",
        "foreign-during-restart",
        "foreign-during-first-launch",
    ],
)
def test_dashboard_starts_during_preflight(
    monkeypatch, capsys, startup_config, session_exists, foreign
):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        host, port = reserved.getsockname()
        address = f"{host}:{port}"
        session = f"workdash-{port}"
        if session_exists:
            DashboardRecords().register_dashboard(DashboardRecord(session, None, address))
        owner = "other-session" if foreign else session
        server = WorkdashControlServer(
            WorkdashSession(
                config=startup_config,
                backend=MagicMock(),
                work_items=[],
                suggestion_markers={},
                zellij_session=owner,
                primary_address=(host, port),
            )
        )

        def preflight():
            nonlocal session_exists
            reserved.close()
            server.start()
            session_exists = session_exists or not foreign
            return startup_config

        def run(command, **kwargs):
            assert command == ["/zellij", "list-sessions", "--no-formatting"], command
            listing = f"{session} [Created now]\n" if session_exists else ""
            return subprocess.CompletedProcess(command, 0, listing, "")

        def execvp(file, command):
            if "--layout" in command:
                Path(command[2]).unlink()
            assert not foreign, "launched or attached instead of refusing a foreign dashboard"
            assert (file, command) == ("/zellij", ["/zellij", "attach", session])
            raise SystemExit(0)

        monkeypatch.setattr(control_client, "probe_dashboard_session", probe_dashboard_session)
        monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
        monkeypatch.setattr(launcher.subprocess, "run", run)
        monkeypatch.setattr(launcher.os, "execvp", execvp)
        monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(
            launcher.Zellij,
            "load_zellij_panes",
            lambda _: [{"id": 4, "title": "workdash tui", "tab_name": "dashboard", "tab_id": 3}],
        )
        try:
            if foreign:
                with pytest.raises(RuntimeError, match=f"{owner}.*{address}"):
                    launcher.zellij.exec_zellij_wrapped_workdash(
                        ["--refresh"], preflight, control_address=(host, port)
                    )
            else:
                with pytest.raises(SystemExit) as attached:
                    launcher.zellij.exec_zellij_wrapped_workdash(
                        ["--refresh"], preflight, control_address=(host, port)
                    )
                assert attached.value.code == 0
                assert "options are ignored" in capsys.readouterr().out
        finally:
            server.stop()


def test_an_address_that_does_not_answer_starts_nothing_and_keeps_the_record(
    monkeypatch, no_dashboard_at_address
):
    calls = []
    DashboardRecords().register_dashboard(
        DashboardRecord(session=SESSION, pid=os.getpid(), address=ADDRESS)
    )
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: [])
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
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
        launcher.zellij.exec_zellij_wrapped_workdash([], control_address=CONTROL_ADDRESS)

    assert not any("new-pane" in command for command in calls)
    assert DashboardRecords().load(SESSION) is not None


def test_address_only_record_does_not_count_as_a_running_dashboard(monkeypatch):
    DashboardRecords().register_dashboard(DashboardRecord(SESSION, None, ADDRESS))

    def probe(address):
        assert address == ADDRESS
        return None

    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", probe)
    assert not launcher.dashboard_is_running(SESSION, control_address=CONTROL_ADDRESS)


def _finished_process_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def test_an_exited_session_refuses_a_different_recorded_address(monkeypatch):
    recorded_address = "127.0.0.2:9432"
    record = DashboardRecord(SESSION, _finished_process_pid(), recorded_address)
    DashboardRecords().register_dashboard(record)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")

    def list_sessions(command, **kwargs):
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        return subprocess.CompletedProcess(command, 0, f"{SESSION} [Created now] (EXITED)\n", "")

    def probe(address):
        assert address == ADDRESS
        return None

    monkeypatch.setattr(launcher.subprocess, "run", list_sessions)
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", probe)
    monkeypatch.setattr(launcher.os, "execvp", lambda *args: pytest.fail("unexpected attachment"))
    with pytest.raises(RuntimeError, match=f"{SESSION}.*{recorded_address}.*{ADDRESS}"):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], lambda: pytest.fail("unexpected startup preflight"), control_address=CONTROL_ADDRESS
        )
    assert DashboardRecords().load(SESSION) == record


def test_a_pane_named_like_a_dashboard_does_not_count_as_a_running_one(
    monkeypatch, no_dashboard_at_address
):
    calls = []
    DashboardRecords().register_dashboard(DashboardRecord(SESSION, None, ADDRESS))
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        launcher.Zellij,
        "load_zellij_panes",
        lambda session: [
            {
                "id": 2,
                "title": "workdash tui",
                "tab_name": "dashboard",
                "tab_id": 3,
                "pane_command": "/usr/bin/python3 -m workdash --persistent-pane",
            }
        ],
    )

    def run(command, **kwargs):
        calls.append(command)
        mark_pane_started(command, "3")
        output = f"{SESSION} [Created now]\n" if "list-sessions" in command else "3\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", lambda *args: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(
            ["--refresh"], lambda: WorkdashConfig(), control_address=CONTROL_ADDRESS
        )

    launch = next(command for command in calls if "new-pane" in command)
    assert "--refresh" in launch


def test_missing_dashboard_tab_is_created_with_new_options(monkeypatch, no_dashboard_at_address):
    calls = []
    DashboardRecords().register_dashboard(DashboardRecord(SESSION, None, ADDRESS))
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        launcher.Zellij,
        "load_zellij_panes",
        lambda session: [{"id": 5, "tab_name": "keep", "tab_id": 3}],
    )

    def run(command, **kwargs):
        calls.append(command)
        mark_pane_started(command, "17")
        output = f"{SESSION} [Created now]\n" if "list-sessions" in command else "17\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", lambda *args: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(
            ["--refresh"], lambda: WorkdashConfig(), control_address=CONTROL_ADDRESS
        )
    assert any("new-tab" in command and "dashboard" in command for command in calls)
    assert not any("close-tab" in command or "close-pane" in command for command in calls)
    launch = next(command for command in calls if "new-pane" in command)
    assert launch[launch.index("--tab-id") + 1] == "17"
    assert "--refresh" in launch


def test_existing_plugin_only_dashboard_tab_is_reused(monkeypatch, no_dashboard_at_address):
    calls = []
    DashboardRecords().register_dashboard(DashboardRecord(SESSION, None, ADDRESS))
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        launcher.Zellij,
        "load_zellij_panes",
        lambda session: [{"id": 4, "is_plugin": True, "tab_name": "dashboard", "tab_id": 3}],
    )

    def run(command, **kwargs):
        calls.append(command)
        mark_pane_started(command, "4")
        return subprocess.CompletedProcess(command, 0, f"{SESSION} [Created now]\n", "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", lambda *args: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], lambda: WorkdashConfig(), control_address=CONTROL_ADDRESS
        )
    assert not any("new-tab" in command for command in calls)
    launch = next(command for command in calls if "new-pane" in command)
    assert launch[launch.index("--tab-id") + 1] == "3"


def test_inside_start_names_only_the_dashboard_own_pane(monkeypatch):
    calls = []
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.subprocess, "run", lambda command, **kwargs: calls.append(command))
    launcher.zellij.name_dashboard_pane("project", "3")
    assert [command[-3:] for command in calls] == [["-p", "terminal_3", "workdash tui"]]


def test_a_dashboard_launch_that_never_starts_reports_the_failure(
    monkeypatch, no_dashboard_at_address
):
    calls = []
    DashboardRecords().register_dashboard(DashboardRecord(SESSION, None, ADDRESS))
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher, "_ZELLIJ_PANE_MARKER_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(
        launcher.Zellij,
        "load_zellij_panes",
        lambda session: [{"id": 4, "is_plugin": True, "tab_name": "dashboard", "tab_id": 3}],
    )

    def run(command, **kwargs):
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


def test_first_launch_that_leaves_only_the_agent_requires_inherited_pane_recovery(
    monkeypatch, no_dashboard_at_address, startup_config
):
    session_address = None
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")

    def run(command, **kwargs):
        nonlocal session_address
        if command[1] == "--layout":
            # The assistant inherited the address, but the TUI failed before saving its record.
            Path(command[2]).unlink()
            session_address = kwargs["env"]["WORKDASH_HOST"]
            return subprocess.CompletedProcess(command, 0, "", "")
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        listing = f"{SESSION} [Created now]\n" if session_address else ""
        return subprocess.CompletedProcess(command, 0, listing, "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", lambda *args: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], lambda: startup_config, control_address=CONTROL_ADDRESS
        )

    with pytest.raises(RuntimeError, match=f"{SESSION}.*pane.*WORKDASH_HOST"):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], lambda: startup_config, control_address=CONTROL_ADDRESS
        )
    assert DashboardRecords().load(SESSION) is None


@pytest.mark.parametrize("recorded_address", [ADDRESS, "127.0.0.2:9432"])
def test_first_launch_does_not_replace_a_session_that_appears_during_preflight(
    monkeypatch, no_dashboard_at_address, startup_config, recorded_address
):
    record = DashboardRecord(SESSION, None, recorded_address)
    records = DashboardRecords()
    session_exists = False
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")

    def list_sessions(command, **kwargs):
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        listing = f"{SESSION} [Created now]\n" if session_exists else ""
        return subprocess.CompletedProcess(command, 0, listing, "")

    def preflight():
        nonlocal session_exists
        records.register_dashboard(record)
        session_exists = True
        return startup_config

    def execvp(file, command):
        pytest.fail(f"Unexpected launch with record {records.load(SESSION)}")

    monkeypatch.setattr(launcher.subprocess, "run", list_sessions)
    monkeypatch.setattr(launcher.os, "execvp", execvp)
    refusal = (
        f"{SESSION}.*appeared.*[Rr]etry"
        if recorded_address == ADDRESS
        else f"{SESSION}.*{recorded_address}.*{ADDRESS}"
    )
    with pytest.raises(RuntimeError, match=refusal):
        launcher.zellij.exec_zellij_wrapped_workdash([], preflight, control_address=CONTROL_ADDRESS)
    assert records.load(SESSION) == record


@pytest.mark.parametrize("pause_at", ["final-observation", "detached-handoff"])
def test_losing_launcher_is_refused_before_the_winning_session_is_visible(
    monkeypatch, startup_config, pause_at
):
    winner_paused = Event()
    finish_startup = Event()
    session_address = None
    attachments = []
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: [])
    winning_probes = 0

    def pause_winner():
        winner_paused.set()
        assert finish_startup.wait(5), "losing launcher did not return while startup was paused"

    def probe(address):
        nonlocal winning_probes
        observed_session = SESSION if address == session_address else None
        if address == ADDRESS:
            winning_probes += 1
            if pause_at == "final-observation" and winning_probes == 2:
                pause_winner()
        return observed_session

    monkeypatch.setattr(control_client, "probe_dashboard_session", probe)

    def run(command, **kwargs):
        nonlocal session_address
        if "--layout" in command:
            Path(command[2]).unlink()
            assert kwargs["env"]["WORKDASH_HOST"] == ADDRESS, (
                "the losing launcher started a session"
            )
            if pause_at == "detached-handoff":
                pause_winner()
            session_address = ADDRESS
            return subprocess.CompletedProcess(command, 0, "", "")
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        listing = f"{SESSION} [Created now]\n" if session_address else ""
        return subprocess.CompletedProcess(command, 0, listing, "")

    def execvp(file, command):
        attachments.append(command)
        raise SystemExit(0)

    def launch(address):
        launcher.zellij.exec_zellij_wrapped_workdash(
            [], lambda: startup_config, control_address=address
        )

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", execvp)
    with ThreadPoolExecutor(max_workers=1) as pool:
        winning_launch = pool.submit(launch, CONTROL_ADDRESS)
        try:
            assert winner_paused.wait(5), f"first launcher did not reach {pause_at}"
            with pytest.raises(RuntimeError, match=f"{SESSION}.*already starting.*Retry Workdash"):
                launch(("127.0.0.2", CONTROL_ADDRESS[1]))
            assert session_address is None
            assert DashboardRecords().load(SESSION) is None
        finally:
            finish_startup.set()
        with pytest.raises(SystemExit):
            winning_launch.result(timeout=5)

    records = DashboardRecords()
    assert records.load(SESSION) is None
    dashboard = DashboardRecord(SESSION, os.getpid(), session_address)
    records.register_dashboard(dashboard)
    with pytest.raises(SystemExit):
        launch(CONTROL_ADDRESS)
    assert attachments == [
        ["/zellij", "attach", SESSION, "options", "--on-force-close", "detach"],
        ["/zellij", "attach", SESSION],
    ]
    assert records.load(SESSION) == dashboard


@pytest.mark.parametrize(
    "inherited, host_flag, port",
    [(None, None, 8765), (ADDRESS, None, 9432), (None, "127.0.0.2:9777", 9777)],
    ids=["default", "environment", "flag"],
)
def test_main_passes_selected_address_to_zellij(
    monkeypatch, startup_config, tmp_path, inherited, host_flag, port
):
    address = host_flag or f"127.0.0.1:{port}"
    session_name = f"workdash-{port}"
    records = DashboardRecords()
    records.register_dashboard(
        DashboardRecord(session_name, _finished_process_pid(), f"127.0.0.3:{port}")
    )
    if inherited is None:
        monkeypatch.delenv("WORKDASH_HOST", raising=False)
    else:
        monkeypatch.setenv("WORKDASH_HOST", inherited)
    config_path = tmp_path / "config.json"
    config_path.touch()
    monkeypatch.setattr(cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(cli.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(cli, "load_config", lambda: startup_config)

    probes = set()

    def probe(target):
        probes.add(target)
        assert os.environ.get("WORKDASH_HOST") == inherited
        return None

    created = False

    def run(command, **kw):
        nonlocal created
        if command[1] == "--layout":
            assert command[3:] == ["attach", "-b", session_name]
            assert kw["env"]["WORKDASH_HOST"] == address
            assert records.load(session_name) is None
            path = Path(command[2])
            layout = path.read_text(encoding="utf-8")
            path.unlink()
            assert f'session_name "workdash-{port}"' in layout
            assert 'args "--persistent-pane" "--refresh"' in layout
            assert "--host" not in layout
            created = True
            return subprocess.CompletedProcess(command, 0, "", "")
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        listing = f"{session_name} [Created now]\n" if created else ""
        return subprocess.CompletedProcess(command, 0, listing, "")

    def execvp(file, args):
        assert file == "/zellij"
        assert args == ["/zellij", "attach", session_name, "options", "--on-force-close", "detach"]
        raise SystemExit(0)

    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", probe)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.os, "execvp", execvp)
    monkeypatch.setattr(launcher.sys, "argv", ["workdash"])
    args = ["--host", host_flag, "--refresh"] if host_flag else ["--refresh"]
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 0
    assert probes == {address}
