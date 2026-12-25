import re
import shlex
import shutil
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

import kdl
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


def _assistant_launch(layout):
    root = next(node for node in kdl.parse(layout).nodes if node.name == "layout")
    tab = next(
        node for node in root.nodes if node.name == "tab" and node.props.get("name") == "dashboard"
    )
    pane = next(
        pane
        for split in tab.nodes
        if split.name == "pane"
        for pane in split.nodes
        if pane.props.get("name") == "workdash assistant"
    )
    args = next(node.args for node in pane.nodes if node.name == "args")
    return [pane.props["command"], *args], pane.props["cwd"]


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
    argv, cwd = _assistant_launch(layout)
    shell_flag, command = argv[argv.index("/bin/bash") + 1 :]
    assert shell_flag == "-ic"
    executable, flag, prompt = shlex.split(command)
    assert (executable, flag) == ("agent", "--flag")
    assert Path(cwd) == tmp_path
    assert str(tmp_path / ".agents/skills/workdash-control/SKILL.md") in prompt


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


def test_conversational_agent_launch_preserves_environment_and_prompt(tmp_path, monkeypatch):
    import json
    import subprocess
    import sys

    monkeypatch.setenv("SHELL", "/bin/sh")
    workdir = tmp_path / "it's $(false)"
    workdir.mkdir()
    output = tmp_path / "output.json"
    agent = tmp_path / "agent"
    agent.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(output)!r}, 'w').write(json.dumps([os.environ['API_KEY'], sys.argv[1:], os.getcwd()]))\n"
    )
    agent.chmod(0o755)
    layout = _zellij_startup_layout(
        ["workdash"],
        session_name="workdash-1",
        agent_command=shlex.split(f'API_KEY="hello world" {shlex.quote(str(agent))}'),
        workdir=str(workdir),
    )
    argv, cwd = _assistant_launch(layout)
    subprocess.run(argv, cwd=cwd, check=True)
    key, args, agent_cwd = json.loads(output.read_text())
    assert Path(agent_cwd) == workdir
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
            argv, cwd = _assistant_launch(args[2])
            run(argv, cwd=cwd, check=True)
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
