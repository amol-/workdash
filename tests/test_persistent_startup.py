"""Persistent dashboard startup behavior at the Zellij boundary."""

import os
import subprocess
import sys

import pytest

from workdash import launcher
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.session import WorkdashControlError
from workdash.dashboard_record import DashboardRecord, DashboardRecords
from zellij_pane_launch import mark_pane_started, pane_launch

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


@pytest.mark.parametrize("exited", [False, True], ids=["stopped-dashboard", "exited-session"])
def test_existing_session_restarts_dashboard_in_its_tab(
    monkeypatch, no_dashboard_at_address, exited
):
    calls = []
    attaches = []
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(sys, "argv", ["workdash"])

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
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: WorkdashConfig())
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


def test_recorded_dashboard_for_the_derived_session_attaches_without_starting_another(
    monkeypatch, capsys, no_dashboard_at_address
):
    calls = []
    DashboardRecords().save(DashboardRecord(session=SESSION, pid=os.getpid(), address=ADDRESS))
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(
        launcher.Zellij,
        "load_zellij_panes",
        lambda session: [{"id": 2, "title": "workdash tui", "pane_command": "/bin/sh"}],
    )
    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session",
        lambda address: SESSION if address == ADDRESS else None,
    )

    def run(command, **kwargs):
        assert command == ["/zellij", "list-sessions", "--no-formatting"]
        return subprocess.CompletedProcess(command, 0, f"{SESSION} [Created now]\n", "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: calls.append(("sleep", seconds)))
    monkeypatch.setattr(
        launcher.os,
        "execvp",
        lambda file, command: calls.append((file, command)) or (_ for _ in ()).throw(SystemExit()),
    )
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"])
    assert calls == [("sleep", 1), ("/zellij", ["/zellij", "attach", SESSION])]
    assert "options are ignored" in capsys.readouterr().out
    assert DashboardRecords().load(SESSION) is not None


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
        )
    assert calls == [("sleep", 1), ("/zellij", ["/zellij", "attach", SESSION])]
    assert "options are ignored" in capsys.readouterr().out


def test_a_dashboard_serving_a_foreign_session_is_not_attached(
    monkeypatch, no_dashboard_at_address
):
    calls = []
    execs = []
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: [])

    def run(command, **kwargs):
        calls.append(command)
        mark_pane_started(command, "17")
        output = f"{SESSION} [Created now]\n" if "list-sessions" in command else "17\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", lambda address: "other")

    def fake_execvp(file, command):
        execs.append((file, command))
        raise SystemExit(0)

    monkeypatch.setattr(launcher.os, "execvp", fake_execvp)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: WorkdashConfig())
    # The normal start flow ran: the dashboard tab/pane was created, then we attached.
    assert any("new-pane" in command and "--refresh" in command for command in calls)
    assert execs == [("/zellij", ["/zellij", "attach", SESSION])]


def test_an_address_that_does_not_answer_starts_nothing_and_keeps_the_record(
    monkeypatch, no_dashboard_at_address
):
    calls = []
    DashboardRecords().save(DashboardRecord(session=SESSION, pid=os.getpid(), address=ADDRESS))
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
        launcher.zellij.exec_zellij_wrapped_workdash([])

    assert not any("new-pane" in command for command in calls)
    assert DashboardRecords().load(SESSION) is not None


def _finished_process_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def test_a_pane_named_like_a_dashboard_does_not_count_as_a_running_one(
    monkeypatch, no_dashboard_at_address
):
    calls = []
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
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: WorkdashConfig())

    launch = next(command for command in calls if "new-pane" in command)
    assert "--refresh" in launch


def test_missing_dashboard_tab_is_created_with_new_options(monkeypatch, no_dashboard_at_address):
    calls = []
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
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: WorkdashConfig())
    assert any("new-tab" in command and "dashboard" in command for command in calls)
    assert not any("close-tab" in command or "close-pane" in command for command in calls)
    launch = next(command for command in calls if "new-pane" in command)
    assert launch[launch.index("--tab-id") + 1] == "17"
    assert "--refresh" in launch


def test_existing_plugin_only_dashboard_tab_is_reused(monkeypatch, no_dashboard_at_address):
    calls = []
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
        launcher.zellij.exec_zellij_wrapped_workdash([], lambda: WorkdashConfig())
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
        launcher.zellij.exec_zellij_wrapped_workdash([], lambda: WorkdashConfig())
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

    def fake_execvp(file, args):
        exec_calls.append((file, args))
        raise SystemExit(0)

    monkeypatch.setattr(launcher.os, "execvp", fake_execvp)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(["--refresh"], lambda: startup_config)
    assert os.environ["WORKDASH_HOST"] == ADDRESS
    with open(exec_calls[0][1][2], encoding="utf-8") as layout_file:
        layout = layout_file.read()
    assert f'session_name "{SESSION}"' in layout


def test_host_flag_is_not_forwarded_to_the_dashboard_pane(monkeypatch, startup_config):
    # _parse_args rewrites a plain-start --host into WORKDASH_HOST; the launcher then
    # derives the session from that address and strips --host from the inner command.
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:9777")
    monkeypatch.setattr("workdash.control.client.probe_dashboard_session", lambda address: None)
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda command, **kw: subprocess.CompletedProcess(command, 0, "", ""),
    )
    monkeypatch.setattr(launcher.sys, "argv", ["workdash"])
    exec_calls = []

    def fake_execvp(file, args):
        exec_calls.append((file, args))
        raise SystemExit(0)

    monkeypatch.setattr(launcher.os, "execvp", fake_execvp)
    with pytest.raises(SystemExit):
        launcher.zellij.exec_zellij_wrapped_workdash(
            ["--host", "127.0.0.1:9777", "--refresh"], lambda: startup_config
        )
    assert os.environ["WORKDASH_HOST"] == "127.0.0.1:9777"
    with open(exec_calls[0][1][2], encoding="utf-8") as layout_file:
        layout = layout_file.read()
    assert 'session_name "workdash-9777"' in layout
    assert 'args "--persistent-pane" "--refresh"' in layout
    assert "--host" not in layout
