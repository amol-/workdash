import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from workdash.config import (
    AgentConfig,
    WorkdashConfig,
    WorkdashConfigValidationError,
    load_config,
    save_config,
)


def test_conversational_agent_round_trips_and_must_have_a_launch_command(tmp_path):
    path = tmp_path / "config.json"
    config = WorkdashConfig(
        github_username="alice",
        open_command="open",
        analysis_viewer={"command": "view", "format": "markdown", "needs_pane": True},
        agents={
            "chat": AgentConfig(launch="chat --interactive"),
            "analyzer": AgentConfig(analyze="analyze"),
        },
        conversational_agent="chat",
        repositories=("alice/*",),
        workdir=str(tmp_path),
        todo_repository="alice/todos",
    )
    save_config(config, path)
    assert load_config(path).require_valid().conversational_agent == "chat"
    save_config(replace(config, conversational_agent="analyzer"), path)
    with pytest.raises(WorkdashConfigValidationError, match="conversational_agent"):
        load_config(path).require_valid()


def _build_and_install_distribution(tmp_path, install_dir="installed"):
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy(root / name, source / name)
    shutil.copytree(root / "src", source / "src", ignore=shutil.ignore_patterns("target"))
    dist = tmp_path / "dist"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(dist),
            str(source),
        ],
        check=True,
    )
    installed = tmp_path / install_dir
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--target",
            str(installed),
            str(next(dist.glob("*.whl"))),
        ],
        check=True,
    )
    return installed


def test_installed_distribution_configures_skill_link(tmp_path):
    import os
    import subprocess
    import sys

    installed = _build_and_install_distribution(tmp_path)

    workdir = tmp_path / "work"
    script = f"""
from pathlib import Path
from workdash.config import configure
answers = iter(["", "", "", "", "octocat", {str(workdir)!r}, ""])
configure(Path("config.json"), input_fn=lambda prompt: "" if prompt.startswith(("Analysis viewer [", "Conversational agent [")) else next(answers),
          which_fn=lambda name: "/bin/true" if name in ("zellij", "gh", "pi", "xdg-open") else None,
          install_zellij_fn=lambda: "bin/zellij")
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(installed)},
        check=True,
    )
    skill = workdir / ".agents/skills/workdash-control"
    assert skill.is_symlink()
    assert (skill / "SKILL.md").resolve() == installed / "workdash/skills/workdash-control/SKILL.md"
    assert "workdash" in (skill / "SKILL.md").read_text().lower()


@pytest.mark.parametrize("known_workdir", [True, False])
@pytest.mark.parametrize(
    ("launch", "executable"),
    [("./bin/agent=stable", "agent=stable"), ("PATH=bin agent", "agent"), ("agent", "agent")],
)
def test_wizard_selection_launches_agent_with_skill_in_workdir(
    tmp_path, monkeypatch, known_workdir, launch, executable
):
    import json
    import os
    import shutil
    import subprocess
    import sys

    from workdash import config, launcher

    workdir = tmp_path / "work"
    workdir.mkdir()
    output = tmp_path / "record.json"
    agent = workdir / "bin" / executable
    agent.parent.mkdir()
    (agent.parent / "workdash-test-python").symlink_to(sys.executable)
    agent.write_text(
        "#!/usr/bin/env workdash-test-python\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(output)!r}).write_text(json.dumps({{"
        "'cwd': os.getcwd(), 'prompt': sys.argv[1], 'token': os.environ['ASSISTANT_TOKEN'], "
        f"'skill': Path('.agents/skills/workdash-control/SKILL.md').read_text()}}))\n"
    )
    agent.chmod(0o755)
    path = tmp_path / "config.json"
    save_config(
        WorkdashConfig(
            github_username="alice",
            open_command="open",
            analysis_viewer={"command": "view", "format": "markdown", "needs_pane": True},
            agents={
                "first": AgentConfig(launch="wrong-agent"),
                "second": AgentConfig(launch=f'ASSISTANT_TOKEN="two words" {launch}'),
            },
            repositories=("alice/*",),
            workdir=str(workdir) if known_workdir else "",
            todo_repository="alice/todos",
        ),
        path,
    )
    monkeypatch.chdir(tmp_path)
    session_path = f"{agent.parent}{os.pathsep}{os.environ['PATH']}"
    config.configure(
        path,
        input_fn=lambda prompt: str(workdir) if prompt.startswith("Work directory") else "",
        which_fn=lambda name: (
            "/bin/true"
            if name in {"zellij", "gh", "open"}
            else shutil.which(name, path=session_path)
        ),
        install_zellij_fn=lambda: str(path.parent / "bin" / "zellij"),
    )
    selected = load_config(path).require_valid()
    assert selected.conversational_agent == "second"
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setattr(launcher, "_read_zellij_panes", lambda session: [{"id": 4, "tab_id": 0}])
    from workdash.dashboard_record import DashboardRecord, DashboardRecords

    run = subprocess.run
    server_path = os.environ["PATH"]
    monkeypatch.setenv("PATH", session_path)

    def launch_zellij(args, **kwargs):
        assert args[1:5] == ["--session", "workdash-9432", "action", "new-pane"]
        cwd = args[args.index("--cwd") + 1]
        run(
            args[args.index("--") + 1 :],
            cwd=cwd,
            env={**os.environ, "PATH": server_path},
            check=True,
        )
        return subprocess.CompletedProcess(args, 0, "terminal_5\n", "")

    monkeypatch.setattr(subprocess, "run", launch_zellij)
    with DashboardRecords().dashboard_registration(
        DashboardRecord("workdash-9432", 1, "127.0.0.1:9432", "4"), previous=None
    ):
        launcher.zellij.start_dashboard_assistant(
            "workdash-9432",
            "4",
            selected.resolve_conversational_agent_command(),
            selected.workdir,
            warn=pytest.fail,
        )
    recorded = json.loads(output.read_text())
    assert recorded["cwd"] == str(workdir)
    assert recorded["token"] == "two words"
    assert "conversational interface to Workdash" in recorded["prompt"]
    assert str(workdir / ".agents/skills/workdash-control/SKILL.md") in recorded["prompt"]
    assert "workdash" in recorded["skill"].lower()


def test_assistant_executable_resolves_inherited_relative_path_from_workdir(monkeypatch, tmp_path):
    workdir = tmp_path / "work"
    agent = workdir / "assistant-bin" / "workdash-chat-test"
    agent.parent.mkdir(parents=True)
    agent.touch(mode=0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "assistant-bin")
    config = WorkdashConfig(
        agents={"chat": AgentConfig(launch=agent.name)},
        conversational_agent="chat",
        workdir=str(workdir),
    )
    assert config.resolve_conversational_agent_command() == ["PATH=assistant-bin", str(agent)]


def test_starting_legacy_assistant_command_suggests_reconfiguration(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from workdash import launcher, workdash
    from workdash.control.httpserver import app as httpserver
    from workdash.dashboard_record import DashboardRecords

    config = WorkdashConfig(
        agents={"chat": AgentConfig(launch="chat-alias")},
        conversational_agent="chat",
        workdir=str(tmp_path),
    )
    backend = Mock()
    backend.load_items.return_value = ([], {})
    app = Mock()
    start = Mock()
    commands = workdash.WorkdashCommands()
    monkeypatch.setattr(commands, "_load_config_and_backend", lambda: (config, backend))
    monkeypatch.setattr(httpserver, "WorkdashControlServer", Mock())
    monkeypatch.setattr(workdash, "WorkdashApp", Mock(return_value=app))
    monkeypatch.setattr(launcher.zellij, "start_dashboard_assistant", start)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("ZELLIJ_PANE_ID", "4")
    assert (
        commands._run_dashboard(
            ("127.0.0.1", 9432), "workdash-9432", records=DashboardRecords(), previous=None
        )
        == 0
    )
    start.assert_not_called()
    app.run.assert_called_once()
    assert "shell alias" in app.call_after_refresh.call_args.args[1]
    assert "workdash --configure" in app.call_after_refresh.call_args.args[1]


def test_assistant_status_rejects_recycled_pane_id(monkeypatch):
    from workdash import launcher
    from workdash.dashboard_record import DashboardRecord, DashboardRecords

    records = DashboardRecords()
    session = "workdash-9432"
    with records.dashboard_registration(
        DashboardRecord(session, 1, "127.0.0.1:9432", "4"), previous=None
    ):
        records.save_assistant(session, "marker", "terminal_5")
    pane = {
        "id": 5,
        "title": "renamed",
        "terminal_command": "/usr/bin/env WORKDASH_ASSISTANT=marker chat",
    }
    monkeypatch.setattr(launcher, "_read_zellij_panes", lambda *a, **k: [pane])
    assert launcher.zellij.dashboard_assistant_id(session) == "terminal_5"
    pane.update(terminal_command="/bin/sh", title="workdash assistant")
    assert launcher.zellij.dashboard_assistant_id(session) is None


def test_old_server_without_pane_id_warns_before_attach(monkeypatch, capsys):
    from workdash import launcher

    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    launcher.Zellij._attach_and_focus_dashboard("zellij", "session", [], None)
    warning = capsys.readouterr().out.lower()
    assert "server" in warning and "pane" in warning and "restart" in warning
