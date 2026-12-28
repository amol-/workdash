import re
import shutil
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from workdash.config import (
    ZELLIJ_VERSION,
    AgentConfig,
    WorkdashConfig,
    WorkdashConfigValidationError,
    load_config,
    save_config,
)
from workdash.launcher import _zellij_startup_layout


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


def test_new_session_layout_launches_agent_with_prompt_in_workdir(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/bash")
    layout = _zellij_startup_layout(
        ["workdash"],
        session_name="workdash-1",
        agent_command=["agent", "--flag"],
        workdir=str(tmp_path),
    )
    assert 'name="workdash tui"' in layout
    assert 'name="workdash assistant"' in layout
    assert str(tmp_path) in layout
    assert "agent --flag" in layout
    assert 'command="/bin/bash"' in layout
    assert 'args "-ic"' in layout
    assert str(tmp_path / ".agents/skills/workdash-control/SKILL.md") in layout


def test_zellij_layout_keeps_plugin_locations_separate_for_distinct_installs(tmp_path, monkeypatch):
    from workdash import launcher

    monkeypatch.setattr(launcher, "CONFIG_PATH", tmp_path / "config" / "config.json")
    locations = {}
    for directory in ("install #one", "install #two", "install three"):
        package = tmp_path / directory / "workdash"
        plugin = package / "plugins" / "workdash.wasm"
        plugin.parent.mkdir(parents=True)
        plugin.touch()
        monkeypatch.setattr(launcher, "__file__", str(package / "launcher.py"))
        layout = _zellij_startup_layout(
            ["workdash"], session_name="workdash-1", agent_command=["agent"], workdir=str(tmp_path)
        )
        [url] = re.findall(r'plugin location="(file:[^"]+)"', layout)
        locations[plugin] = Path(unquote(urlsplit(url).path))

    assert len(set(locations.values())) == len(locations), locations
    assert locations[plugin] == plugin
    assert all(location.resolve() == source for source, location in locations.items())


def test_conversational_agent_launch_preserves_environment_and_prompt(tmp_path):
    import json
    import shlex
    import subprocess

    output = tmp_path / "output.json"
    agent = tmp_path / "agent"
    agent.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"open({str(output)!r}, 'w').write(json.dumps([os.environ['API_KEY'], sys.argv[1:]]))\n"
    )
    agent.chmod(0o755)
    layout = _zellij_startup_layout(
        ["workdash"],
        session_name="workdash-1",
        agent_command=shlex.split(f'API_KEY="hello world" {shlex.quote(str(agent))}'),
        workdir=str(tmp_path / "it's $(false)"),
    )
    line = next(line for line in layout.splitlines() if 'args "-ic"' in line)
    command = json.loads(line.split('args "-ic" ', 1)[1])
    subprocess.run(["/bin/sh", "-c", command], check=True)
    key, args = json.loads(output.read_text())
    assert key == "hello world"
    assert len(args) == 1
    assert "conversational interface to Workdash" in args[0]
    assert "it's $(false)" in args[0]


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
    import hashlib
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

    plugin = installed / "workdash/plugins/workdash.wasm"
    digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
    assert digest in (plugin.parent / "README.md").read_text().splitlines()
    assert not (plugin.parent / "move_panes.wasm").exists()
    assert (installed / "workdash/plugins/workdash/README.md").is_file()
    assert (installed / "workdash/plugins/workdash/rust-toolchain.toml").is_file()
    assert (installed / "workdash/plugins/workdash/Cargo.toml").is_file()
    assert (installed / "workdash/plugins/workdash/Cargo.lock").is_file()
    assert (installed / "workdash/plugins/workdash/src/main.rs").is_file()


@pytest.mark.private_zellij_server
@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize(
    "install_dir", ["install workdash", "install #workdash"], ids=["space", "hash"]
)
def test_installed_distribution_plugin_moves_live_pane_in_real_zellij(
    tmp_path, monkeypatch, install_dir
):
    import json
    import os
    import subprocess
    import sys

    from test_zellij_integration import (
        _approve_workdash_plugin,
        _private_zellij_env,
        _start_live_zellij_session,
    )
    from workdash.launcher import zellij as zellij_client

    installed = _build_and_install_distribution(tmp_path, install_dir)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    layout = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import sys; from workdash.launcher import _zellij_startup_layout; "
            "print(_zellij_startup_layout(['/bin/sh', '-i'], session_name='workdash-layout', "
            "agent_command=['sleep', '120'], workdir=sys.argv[1]))",
            str(tmp_path),
        ],
        env={**os.environ, "PYTHONPATH": str(installed)},
        text=True,
    )

    zellij = shutil.which("zellij")
    assert zellij is not None
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None, layout=layout) as (name, _),
    ):
        stop = tmp_path / "stop"
        launch = zellij_client.launch_pane(
            str(tmp_path),
            ["/bin/sh", "-c", f"while [ ! -e {stop} ]; do sleep 0.1; done"],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )
        try:
            _approve_workdash_plugin(
                lambda *args: subprocess.run(
                    [zellij, "--session", name, "action", *args],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
            )

            output = subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    "import json,sys; from workdash.launcher import zellij; "
                    "result=zellij.move_live_panes_to_group_tab(sys.argv[1],[sys.argv[2]],'project',context='test');"
                    "print(json.dumps(result))",
                    name,
                    launch.pane_id,
                ],
                env={**os.environ, "PYTHONPATH": str(installed)},
                text=True,
                timeout=20,
            )
            moved = json.loads(output)
            assert moved["pane_ids"] == [launch.pane_id]
            assert moved["tab_name"] == "project"

            pane = next(
                pane
                for pane in zellij_client.load_zellij_panes(name)
                if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
                and not pane.get("is_plugin")
            )
            assert pane["tab_name"] == "project"
        finally:
            stop.touch()


def test_wizard_selection_launches_agent_with_skill_in_workdir(tmp_path, monkeypatch):
    import json
    import subprocess
    import sys

    from workdash import config, launcher

    workdir = tmp_path / "work"
    workdir.mkdir()
    output = tmp_path / "record.json"
    agent = tmp_path / "agent"
    agent.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(output)!r}).write_text(json.dumps({{"
        "'cwd': os.getcwd(), 'prompt': sys.argv[1], "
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
                "second": AgentConfig(launch=str(agent)),
            },
            repositories=("alice/*",),
            workdir=str(workdir),
            todo_repository="alice/todos",
        ),
        path,
    )
    config.configure(
        path,
        input_fn=lambda prompt: "2" if prompt.startswith("Conversational agent") else "",
        which_fn=lambda name: "/bin/true",
        install_zellij_fn=lambda: str(path.parent / "bin" / "zellij"),
    )
    assert load_config(path).require_valid().conversational_agent == "second"
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "/zellij")
    monkeypatch.setenv("SHELL", "/bin/sh")
    run = subprocess.run

    def launch_zellij(args, **kwargs):
        if args[0] != "/zellij":
            return run(args, **kwargs)
        if args[1:] == ["--version"]:
            return subprocess.CompletedProcess(args, 0, f"zellij {ZELLIJ_VERSION}\n", "")
        if args[1] == "--layout-string":
            lines = args[2].splitlines()
            pane = next(line for line in lines if 'pane name="workdash assistant"' in line)
            cwd = json.loads(pane.split("cwd=", 1)[1].split(" command=", 1)[0])
            command = json.loads(
                next(line for line in lines if 'args "-ic"' in line).split('args "-ic" ', 1)[1]
            )
            run(["/bin/sh", "-c", command], cwd=cwd, check=True)
            return subprocess.CompletedProcess(args, 0, "", "")
        if "list-panes" in args:
            return subprocess.CompletedProcess(args, 0, "[]", "")
        if "pipe" in args:
            # Session bootstrap warms up the workdash plugin with a ping.
            return subprocess.CompletedProcess(args, 0, '{"ok": true}', "")
        assert args[1:] == ["list-sessions", "--no-formatting"]
        listing = "workdash-9432 [Created now]\n" if output.exists() else ""
        return subprocess.CompletedProcess(args, 0, listing, "")

    monkeypatch.setattr(subprocess, "run", launch_zellij)
    monkeypatch.setattr(launcher.os, "execvp", lambda *args: (_ for _ in ()).throw(SystemExit(0)))
    with pytest.raises(SystemExit):
        launcher.Zellij.exec_zellij_wrapped_workdash(
            [], lambda: load_config(path).require_valid(), control_address=("127.0.0.1", 9432)
        )
    recorded = json.loads(output.read_text())
    assert recorded["cwd"] == str(workdir)
    assert "conversational interface to Workdash" in recorded["prompt"]
    assert str(workdir / ".agents/skills/workdash-control/SKILL.md") in recorded["prompt"]
    assert "workdash" in recorded["skill"].lower()


def test_reattach_restores_missing_assistant_without_replacing_dashboard(monkeypatch, tmp_path):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "dashboard", "title": "workdash tui"},
        {"id": 5, "tab_id": 1, "title": "my assistant", "pane_command": "chat --interactive"},
    ]
    panes.extend(
        [
            {"id": 7, "tab_id": 1, "title": "workdash assistant", "exited": True},
            {"id": 8, "tab_id": 2, "title": "other work"},
        ]
    )
    launches = []
    moves = []
    closed = []
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(
        launcher.Zellij,
        "move_live_panes_to_group_tab",
        lambda self, session, ids, group, **kw: moves.append((ids, group)),
    )
    monkeypatch.setattr(
        launcher.Zellij, "close_zellij_pane", lambda session, pane: closed.append(pane)
    )
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a, **k: {
            "conversational_agent_command": ["chat", "--interactive"],
            "workdir": str(tmp_path),
        },
    )
    monkeypatch.setattr(
        launcher,
        "_launch_zellij_pane",
        lambda command, **kw: launches.append((command, kw)) or "terminal_6",
    )
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *args, **kwargs: None)
    launcher.Zellij._restore_dashboard_assistant("workdash-1", "127.0.0.1:1", "4")
    assert moves == [(["terminal_5"], "user")]
    assert closed == ["terminal_7"]
    assert len(launches) == 1
    command, options = launches[0]
    assert options["name"] == "workdash assistant"
    assert options["direction"] == "down"
    assert options["cwd"] == str(tmp_path)
    assert "chat --interactive" in command[-1]
    assert str(tmp_path / ".agents/skills/workdash-control/SKILL.md") in command[-1]
    panes.append(
        {"id": 6, "tab_id": 1, "title": "workdash assistant", "pane_command": "chat --interactive"}
    )
    launcher.Zellij._restore_dashboard_assistant("workdash-1", "127.0.0.1:1", "4")
    assert len(launches) == 1


def test_reattach_moves_renamed_assistant_to_user_and_launches_new_one(monkeypatch, tmp_path):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "dashboard", "title": "workdash tui"},
        {
            "id": 5,
            "tab_id": 1,
            "title": "workdash agent",
            "pane_command": "chat --interactive conversation",
        },
    ]
    commands = []
    launches = []

    def move(session, ids, group, **kwargs):
        assert ids == ["terminal_5"]
        panes[1].update(tab_id=2, tab_name=group)

    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(launcher.zellij, "move_live_panes_to_group_tab", move)
    monkeypatch.setattr(
        launcher.Zellij, "close_zellij_pane", lambda *a: pytest.fail("closed running pane")
    )
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(
        launcher, "_run_launch_command", lambda command, **kw: commands.append(command)
    )
    monkeypatch.setattr(
        launcher,
        "_launch_zellij_pane",
        lambda command, **kw: launches.append((command, kw)) or "terminal_6",
    )
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a: {
            "conversational_agent_command": ["chat", "--interactive"],
            "workdir": str(tmp_path),
        },
    )

    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")

    # A pane with any other title is user-managed: moved aside, never renamed or closed.
    assert panes[1] == {
        "id": 5,
        "tab_id": 2,
        "tab_name": "user",
        "title": "workdash agent",
        "pane_command": "chat --interactive conversation",
    }
    assert len(launches) == 1
    command, options = launches[0]
    assert "chat --interactive" in command[-1]
    assert options["name"] == "workdash assistant"
    # The new pane's reserved title is reasserted after launch.
    assert commands == [
        ["zellij", "--session", "session", "action", "focus-pane-id", "terminal_4"],
        [
            "zellij",
            "--session",
            "session",
            "action",
            "rename-pane",
            "-p",
            "terminal_6",
            "workdash assistant",
        ],
    ]


def test_reattach_moves_duplicate_assistants_without_replacing_running_pane(monkeypatch):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "dashboard", "title": "workdash tui"},
        *[
            {
                "id": i,
                "tab_id": 1,
                "tab_name": "dashboard",
                "title": "workdash assistant",
                "pane_command": "chat",
            }
            for i in (5, 6, 7)
        ],
        {
            "id": 8,
            "tab_id": 2,
            "tab_name": "project",
            "title": "workdash assistant",
            "pane_command": "chat",
        },
    ]
    outside = panes[-1].copy()
    geometry = []
    commands = []

    def move(session, ids, group, **kwargs):
        for pane in panes:
            if f"terminal_{pane['id']}" in ids:
                pane.update(tab_id=3, tab_name=group)

    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(launcher.zellij, "move_live_panes_to_group_tab", move)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(
        launcher, "_run_launch_command", lambda command, **kw: commands.append(command)
    )
    monkeypatch.setattr(
        launcher.Zellij, "_restore_dashboard_geometry", lambda *a: geometry.append(a)
    )
    monkeypatch.setattr(
        launcher.Zellij, "close_zellij_pane", lambda *a: pytest.fail("closed live pane")
    )
    monkeypatch.setattr(
        launcher, "_launch_zellij_pane", lambda *a, **k: pytest.fail("launched assistant")
    )
    monkeypatch.setattr(
        WorkdashControlClient, "request", lambda *a: {"conversational_agent_command": ["chat"]}
    )

    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")

    assert [p["id"] for p in panes if p["tab_name"] == "dashboard"] == [4, 5]
    # Duplicate assistants keep running as user-managed work under their own title.
    assert [(p["id"], p["title"]) for p in panes if p["tab_name"] == "user"] == [
        (6, "workdash assistant"),
        (7, "workdash assistant"),
    ]
    assert panes[-1] == outside
    assert geometry == [("session", "4", panes[1])]
    assert commands == []


def test_external_assistant_title_does_not_block_dashboard_repair(monkeypatch, tmp_path):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "dashboard", "title": "workdash tui"},
        {"id": 5, "tab_id": 2, "tab_name": "project", "title": "workdash assistant"},
    ]
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a: {"conversational_agent_command": ["chat"], "workdir": str(tmp_path)},
    )
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *a, **k: None)
    launches = []
    monkeypatch.setattr(
        launcher, "_launch_zellij_pane", lambda *a, **k: launches.append((a, k)) or "terminal_6"
    )
    monkeypatch.setattr(
        launcher.Zellij, "close_zellij_pane", lambda *a: pytest.fail("closed outside pane")
    )
    monkeypatch.setattr(
        launcher.zellij,
        "move_live_panes_to_group_tab",
        lambda *a, **k: pytest.fail("moved outside pane"),
    )
    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")
    assert len(launches) == 1
    assert "chat" in launches[0][0][0][-1]
    assert launches[0][1]["name"] == "workdash assistant"
    assert panes[1] == {"id": 5, "tab_id": 2, "tab_name": "project", "title": "workdash assistant"}


def test_dashboard_moves_user_plugin_but_keeps_chrome(monkeypatch, tmp_path):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "dashboard", "title": "workdash tui"},
        {"id": 5, "tab_id": 1, "is_plugin": True, "plugin_url": "zellij:strider"},
        {"id": 6, "tab_id": 1, "is_plugin": True, "plugin_url": "zellij:tab-bar"},
        {"id": 7, "tab_id": 1, "is_plugin": True, "plugin_url": "zellij:status-bar"},
    ]
    moved = []
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(
        launcher.Zellij,
        "move_live_panes_to_group_tab",
        lambda self, session, ids, group, **kw: moved.extend(ids),
    )
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a: {"conversational_agent_command": ["chat"], "workdir": str(tmp_path)},
    )
    monkeypatch.setattr(launcher, "_launch_zellij_pane", lambda *a, **k: "terminal_8")
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *a, **k: None)
    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")
    assert moved == ["plugin_5"]


@pytest.mark.parametrize(
    "command", ["chat --interactive prompt text", "other --interactive prompt text", None]
)
def test_reattach_retains_live_assistant_without_inspecting_its_command(
    monkeypatch, tmp_path, command
):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "dashboard", "title": "workdash tui"},
        {
            "id": 5,
            "tab_id": 1,
            "title": "workdash assistant",
            "pane_command": command,
        },
    ]
    moves, closed, launches, geometry = [], [], [], []
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(
        launcher.Zellij,
        "move_live_panes_to_group_tab",
        lambda self, session, ids, group, **kw: moves.extend(ids),
    )
    monkeypatch.setattr(
        launcher.Zellij, "close_zellij_pane", lambda session, pane: closed.append(pane)
    )
    monkeypatch.setattr(
        launcher.Zellij, "_restore_dashboard_geometry", lambda *a: geometry.append(a)
    )
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a, **k: {
            "conversational_agent_command": ["chat", "--interactive"],
            "workdir": str(tmp_path),
        },
    )
    monkeypatch.setattr(
        launcher, "_launch_zellij_pane", lambda *a, **k: launches.append(k) or "terminal_6"
    )

    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")

    # A live pane titled exactly "workdash assistant" is kept whatever command it runs.
    assert moves == [] and closed == [] and launches == []
    assert geometry == [("session", "4", panes[1])]


def test_restoration_never_cleans_an_unrelated_tab(monkeypatch, tmp_path):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "project", "title": "workdash tui"},
        {
            "id": 5,
            "tab_id": 1,
            "tab_name": "project",
            "title": "workdash assistant",
            "exited": True,
        },
        {"id": 6, "tab_id": 1, "tab_name": "project", "title": "shell"},
    ]
    moves, closed = [], []

    def move(session, ids, group, **kwargs):
        moves.append((ids, group))
        if group == "dashboard":
            panes[0].update(tab_id=2, tab_name="dashboard")

    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher.Zellij, "close_zellij_pane", lambda *args: closed.append(args))
    monkeypatch.setattr(launcher.zellij, "move_live_panes_to_group_tab", move)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *args: {})
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *args, **kwargs: None)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(launcher, "_launch_zellij_pane", lambda *args, **kwargs: "terminal_8")
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *args: {
            "conversational_agent_command": ["chat"],
            "workdir": str(tmp_path),
        },
    )
    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")
    assert moves == [(["terminal_4"], "dashboard")]
    assert not closed


def test_restoration_moves_held_user_output(monkeypatch, tmp_path):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "dashboard", "title": "workdash tui"},
        {
            "id": 5,
            "tab_id": 1,
            "tab_name": "dashboard",
            "title": "build output",
            "is_held": True,
            "exited": True,
        },
    ]
    moved = []
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(
        launcher.Zellij,
        "move_live_panes_to_group_tab",
        lambda self, session, ids, group, **kw: moved.extend(ids),
    )
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a: {"conversational_agent_command": ["chat"], "workdir": str(tmp_path)},
    )
    monkeypatch.setattr(launcher, "_launch_zellij_pane", lambda *a, **k: "terminal_6")
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *a, **k: None)
    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")
    assert moved == ["terminal_5"]


def test_old_server_without_pane_id_warns_before_attach(monkeypatch, capsys):
    from workdash import launcher

    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    launcher.Zellij._attach_and_focus_dashboard("zellij", "session", [], None)
    warning = capsys.readouterr().out.lower()
    assert "server" in warning and "pane" in warning and "restart" in warning


def test_server_pane_in_work_tab_with_dashboard_name_conflict_is_preserved(monkeypatch, tmp_path):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "project", "title": "workdash tui"},
        {"id": 8, "tab_id": 1, "tab_name": "project", "title": "work"},
        {
            "id": 5,
            "tab_id": 2,
            "tab_name": "dashboard",
            "title": "workdash assistant",
            "pane_command": "chat",
        },
    ]
    moves = []

    def move(self, session, ids, group, **kw):
        moves.append((ids, group))
        panes[0].update(tab_id=2, tab_name="dashboard")

    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher.Zellij, "move_live_panes_to_group_tab", move)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(launcher.Zellij, "_restore_dashboard_geometry", lambda *a: None)
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a: {"conversational_agent_command": ["chat"], "workdir": str(tmp_path)},
    )
    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")
    assert moves == [(["terminal_4"], "dashboard")]
    assert panes[1]["tab_name"] == "project"


@pytest.mark.parametrize(
    "response", ['{"ok":true}\n', '{"ok":false,"error":"unknown_command"}\n', ""]
)
def test_reattach_restoration_waits_for_plugin_readiness(monkeypatch, response):
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from workdash import launcher

    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:1")
    clock = [0.0]
    monkeypatch.setattr(
        launcher,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ),
    )
    monkeypatch.setattr(launcher, "_read_zellij_panes", lambda *a, **kw: [{"id": 4, "tab_id": 0}])
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {"id": 7})
    events = []
    monkeypatch.setattr(
        launcher.Zellij, "_restore_dashboard_assistant", lambda *a: events.append("restore")
    )
    client = MagicMock()
    client.wait.return_value = 0
    monkeypatch.setattr(
        launcher.subprocess, "Popen", lambda *a: (events.append("attach"), client)[1]
    )

    def run(command, **kwargs):
        if "pipe" in command:
            assert command[-1] == '{"command":"readiness"}\n'
            events.append("readiness")
            return subprocess.CompletedProcess(command, 0, response, "")
        output = "CLIENT_ID ZELLIJ_PANE_ID RUNNING_COMMAND\n"
        if "attach" in events:
            output += "1 terminal_4 sh\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    with pytest.raises(SystemExit):
        launcher.Zellij._attach_and_focus_dashboard("zellij", "session", ["attach"], "4")
    assert events.index("readiness") < events.index("restore")
    if response == '{"ok":true}\n':
        assert events.index("restore") < events.index("attach")
    else:
        assert events.index("attach") < events.index("restore")


@pytest.mark.private_zellij_server
def test_authorized_reattach_moves_work_before_opening_client_in_real_zellij(tmp_path, monkeypatch):
    import json
    import os
    import subprocess
    import time

    from test_zellij_integration import (
        _approve_workdash_plugin,
        _private_zellij_env,
        _start_live_zellij_session,
    )
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    binary = shutil.which("zellij")
    assert binary
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:1")
    layout = _zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="test",
        agent_command=["sh", "-c", "sleep 120"],
        workdir=str(tmp_path),
    )
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a: {
            "workdir": str(tmp_path),
            "conversational_agent_command": ["sh", "-c", "sleep 120"],
        },
    )
    with (
        _private_zellij_env(monkeypatch) as env,
        _start_live_zellij_session(env, None, layout=layout) as (name, fd),
    ):

        def action(*args):
            return subprocess.run(
                [binary, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )

        _approve_workdash_plugin(action)
        panes = launcher.Zellij.load_zellij_panes(name)
        dashboard = next(p for p in panes if p.get("title") == "workdash tui")
        assistant = next(p for p in panes if p.get("title") == "workdash assistant")
        action("close-pane", "-p", f"terminal_{assistant['id']}")
        action("new-pane", "--name", "user work", "--", "/bin/sh", "-i")
        action("new-pane", "--plugin", "zellij:strider", "--name", "user plugin")
        deadline = time.monotonic() + 10
        while True:
            panes = launcher.Zellij.load_zellij_panes(name)
            plugin = next((p for p in panes if p.get("title") == "user plugin"), None)
            if plugin:
                break
            assert time.monotonic() < deadline
            time.sleep(0.1)
        work = next(p for p in panes if p.get("title") == "user work")
        assert not any(
            t["name"] == "user" for t in json.loads(action("list-tabs", "--json").stdout)
        )
        os.write(fd, b" ")
        action("detach")
        deadline = time.monotonic() + 5
        while action("list-clients").stdout.splitlines()[1:]:
            assert time.monotonic() < deadline
            time.sleep(0.1)

        real_popen = subprocess.Popen
        checked = []

        def popen(command, *args, **kwargs):
            if command == [binary, "attach", name]:
                panes = launcher.Zellij.load_zellij_panes(name)
                moved = next(
                    p for p in panes if p.get("id") == work["id"] and not p.get("is_plugin")
                )
                assert moved["tab_name"] == "user" and not moved.get("exited")
                moved_plugin = next(
                    p for p in panes if p.get("id") == plugin["id"] and p.get("is_plugin")
                )
                assert moved_plugin["tab_name"] == "user"
                assert any(
                    p.get("title") == "workdash assistant"
                    and p.get("tab_name") == "dashboard"
                    and not p.get("exited")
                    for p in panes
                )
                checked.append(True)
                raise OSError("test stops before attaching")
            return real_popen(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", popen)
        launcher.Zellij._attach_and_focus_dashboard(
            binary, name, [binary, "attach", name], str(dashboard["id"])
        )
        assert checked


@pytest.mark.parametrize("state", ["is_held", "exited"])
def test_reattach_closes_suspended_reserved_assistant(monkeypatch, tmp_path, state):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient

    panes = [
        {"id": 4, "tab_id": 1, "tab_name": "dashboard", "title": "workdash tui"},
        {"id": 5, "tab_id": 1, "title": "workdash assistant", state: True, "pane_command": "chat"},
    ]
    closed, moved, launches = [], [], []
    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher, "_find_workdash_plugin", lambda *a: {})
    monkeypatch.setattr(launcher.Zellij, "close_zellij_pane", lambda s, p: closed.append(p))
    monkeypatch.setattr(
        launcher.zellij, "move_live_panes_to_group_tab", lambda *a, **k: moved.append(a)
    )
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *a, **k: None)
    monkeypatch.setattr(
        launcher, "_launch_zellij_pane", lambda *a, **k: launches.append(k) or "terminal_6"
    )
    monkeypatch.setattr(
        WorkdashControlClient,
        "request",
        lambda *a: {
            "conversational_agent_command": ["chat"],
            "workdir": str(tmp_path),
        },
    )

    launcher.Zellij._restore_dashboard_assistant("session", "127.0.0.1:1", "4")

    assert closed == ["terminal_5"]
    assert moved == []
    assert len(launches) == 1 and launches[0]["name"] == "workdash assistant"


def _geometry_pane(pane_id, *, pane_y, pane_rows, pane_x=0, pane_columns=80):
    return {
        "id": pane_id,
        "tab_id": 1,
        "pane_x": pane_x,
        "pane_y": pane_y,
        "pane_columns": pane_columns,
        "pane_rows": pane_rows,
        "is_plugin": False,
        "is_floating": False,
        "is_suppressed": False,
        "is_fullscreen": False,
    }


def test_restore_geometry_resizes_imbalanced_vertical_directly(monkeypatch):
    import subprocess

    from workdash import launcher

    reads = []

    def load_panes(session):
        reads.append(session)
        if len(reads) <= 2:
            # Initial read and first loop pass: 75/25 vertical stack.
            return [
                _geometry_pane(4, pane_y=0, pane_rows=37),
                _geometry_pane(5, pane_y=37, pane_rows=13),
            ]
        # Next loop pass: converged to 50/50.
        return [
            _geometry_pane(4, pane_y=0, pane_rows=25),
            _geometry_pane(5, pane_y=25, pane_rows=25),
        ]

    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", load_panes)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *a, **k: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda *a: None)

    launcher.Zellij._restore_dashboard_geometry("session", "4", {"id": 5})

    # Vertical-but-imbalanced skips the swap layout and resizes directly.
    assert not any("apply-tiled-swap-layout" in cmd for cmd in commands)
    assert [
        "zellij",
        "--session",
        "session",
        "action",
        "resize",
        "decrease",
        "down",
        "--pane-id",
        "terminal_4",
    ] in commands


def test_restore_geometry_balanced_vertical_needs_no_resize(monkeypatch):
    import subprocess

    from workdash import launcher

    panes = [
        _geometry_pane(4, pane_y=0, pane_rows=25),
        _geometry_pane(5, pane_y=25, pane_rows=25),
    ]
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", lambda session: panes)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *a, **k: None)

    launcher.Zellij._restore_dashboard_geometry("session", "4", {"id": 5})

    # Already balanced and vertical: no swap layout, no resize.
    assert commands == []


def test_restore_geometry_side_by_side_swaps_then_resizes(monkeypatch):
    import subprocess

    from workdash import launcher

    reads = []

    def load_panes(session):
        reads.append(session)
        if len(reads) == 1:
            # Initial read: side-by-side layout.
            return [
                _geometry_pane(4, pane_y=0, pane_rows=50, pane_x=0, pane_columns=40),
                _geometry_pane(5, pane_y=0, pane_rows=50, pane_x=40, pane_columns=40),
            ]
        if len(reads) <= 3:
            # After the swap layout and first loop pass: vertical but still 75/25.
            return [
                _geometry_pane(4, pane_y=0, pane_rows=37),
                _geometry_pane(5, pane_y=37, pane_rows=13),
            ]
        # Next loop pass: converged to 50/50.
        return [
            _geometry_pane(4, pane_y=0, pane_rows=25),
            _geometry_pane(5, pane_y=25, pane_rows=25),
        ]

    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(launcher.Zellij, "load_zellij_panes", load_panes)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(launcher, "_run_launch_command", lambda *a, **k: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda *a: None)

    launcher.Zellij._restore_dashboard_geometry("session", "4", {"id": 5})

    # Side-by-side applies the swap layout first, then resizes directly.
    swap = [
        "zellij",
        "--session",
        "session",
        "action",
        "apply-tiled-swap-layout",
        "--tab-id",
        "1",
        "workdash-dashboard",
    ]
    assert swap in commands
    resize = [
        "zellij",
        "--session",
        "session",
        "action",
        "resize",
        "decrease",
        "down",
        "--pane-id",
        "terminal_4",
    ]
    assert resize in commands
    assert commands.index(swap) < commands.index(resize)
