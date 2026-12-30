import errno
import io
import json
import os
import platform
import shlex
import shutil
import tarfile
import urllib.request
import zipfile
from functools import partial
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, call

import pytest

import workdash.config as config_module
from workdash import launcher, workdash
from workdash.config import (
    DEFAULT_MAX_ITEMS,
    ZELLIJ_VERSION,
    AgentConfig,
    WorkdashAgentChoice,
    WorkdashConfig,
    WorkdashConfigValidationError,
    configure,
    load_config,
    load_pins,
    save_config,
    save_pins,
    validate_config,
)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def _fake_dependency_installers(monkeypatch, request):
    """Write tiny fake binaries instead of downloading releases.

    Wizard tests do not exercise installation, and a real release binary is
    ~80 MiB per test. Every installer call in this file goes through the
    workdash.config module attribute, never a direct from-import, so this
    patch reaches all of them. Tests that run the real installer against fake
    release archives opt out with @pytest.mark.real_installer.
    """

    if request.node.get_closest_marker("real_installer") is not None:
        return

    def fake_zellij(destination, *, github_client=None, automatic=False):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {ZELLIJ_VERSION}"\n'
        )
        destination.chmod(0o755)
        return str(destination)

    def fake_gh(destination, *, github_client=None, automatic=False):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text('#!/bin/sh\n[ "$1" = --version ] && echo "gh test"\n')
        destination.chmod(0o755)
        return str(destination)

    monkeypatch.setattr(config_module, "install_zellij_binary", fake_zellij)
    monkeypatch.setattr(config_module, "install_gh_binary", fake_gh)


def test_load_config_returns_empty_when_file_missing(tmp_path):
    config_path = tmp_path / "workdash.json"

    config = load_config(config_path)

    assert config == WorkdashConfig()
    assert config.github_username == ""
    assert config.agents == {}
    assert config.repositories == ()
    assert config.workdir == ""
    assert not config_path.exists()


def test_load_config_reads_existing_config(tmp_path):
    config_path = tmp_path / "workdash.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {
                    "pi": {"analyze": "pi -p", "launch": "pi"},
                    "aider": {"analyze": "aider --yes"},
                    "claude": {"launch": "claude"},
                    "ignored": "not an object",
                },
                "repositories": ["owner/repo"],
            }
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.github_username == "octocat"
    assert config.open_command == "xdg-open"
    assert config.open_needs_pane is False
    assert list(config.agents.items()) == [
        ("pi", AgentConfig(analyze="pi -p", launch="pi")),
        ("aider", AgentConfig(analyze="aider --yes")),
        ("claude", AgentConfig(launch="claude")),
    ]
    assert config.repositories == ("owner/repo",)
    assert config.workdir == ""


def test_load_config_returns_empty_for_missing_keys(tmp_path):
    config_path = tmp_path / "workdash.json"
    config_path.write_text(json.dumps({"github_username": "octocat"}), encoding="utf-8")

    config = load_config(config_path)

    assert config.github_username == "octocat"
    assert config.agents == {}
    assert config.repositories == ()


def test_load_config_defaults_max_items_when_missing(tmp_path):
    config_path = tmp_path / "workdash.json"
    config_path.write_text(json.dumps({"github_username": "octocat"}), encoding="utf-8")

    config = load_config(config_path)

    assert config.max_items == DEFAULT_MAX_ITEMS == 100


def test_load_config_reads_max_items(tmp_path):
    config_path = tmp_path / "workdash.json"
    config_path.write_text(json.dumps({"max_items": 250}), encoding="utf-8")

    config = load_config(config_path)

    assert config.max_items == 250


def test_save_config_round_trips_max_items(tmp_path):
    config_path = tmp_path / "workdash.json"

    save_config(WorkdashConfig(max_items=42), config_path)

    assert json.loads(config_path.read_text(encoding="utf-8"))["max_items"] == 42
    assert load_config(config_path).max_items == 42


@pytest.mark.parametrize("bad_value", [0, -3, "100", 1.5, True])
def test_require_valid_rejects_invalid_max_items(bad_value):
    config = WorkdashConfig(
        conversational_agent="codex",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={"codex": AgentConfig(analyze="codex exec", launch="codex")},
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
        max_items=bad_value,
    )

    with pytest.raises(
        WorkdashConfigValidationError, match="max_items: expected a positive integer"
    ):
        config.require_valid()


def test_load_config_raises_for_malformed_json(tmp_path):
    config_path = tmp_path / "workdash.json"
    config_path.write_text("{invalid json", encoding="utf-8")

    with pytest.raises(RuntimeError, match="not valid JSON"):
        load_config(config_path)


def test_load_config_raises_for_non_dict_json(tmp_path):
    config_path = tmp_path / "workdash.json"
    config_path.write_text('"hello"', encoding="utf-8")

    with pytest.raises(RuntimeError, match="must be a JSON object"):
        load_config(config_path)


def test_save_config_creates_parent_dirs_and_writes_json(tmp_path):
    config_path = tmp_path / "sub" / "dir" / "config.json"
    config = WorkdashConfig(
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
            "pi": AgentConfig(analyze="pi -p", launch="pi"),
        },
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    save_config(config, config_path)

    written = json.loads(config_path.read_text(encoding="utf-8"))
    assert list(written["agents"]) == ["codex", "claude", "pi"]
    assert written == {
        "conversational_agent": "",
        "github_username": "octocat",
        "open": "xdg-open",
        "open_needs_pane": False,
        "analysis_viewer": {
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        "agents": {
            "claude": {"analyze": "claude -p", "launch": "claude"},
            "codex": {"analyze": "codex exec", "launch": "codex"},
            "pi": {"analyze": "pi -p", "launch": "pi"},
        },
        "editors": {},
        "repositories": ["owner/repo"],
        "excluded_repositories": [],
        "workdir": "~/src",
        "todo_repository": "octocat/todos",
        "listens": [],
        "max_items": 100,
        "pins": [],
    }


def _fail_writes_after_first_byte(monkeypatch):
    open_file = io.open

    def open_with_failed_write(path, mode="r", *args, **kwargs):
        file = open_file(path, mode, *args, **kwargs)
        if "w" in mode or "x" in mode:
            write = file.write

            def fail_write(contents):
                write(contents[:1])
                file.flush()
                raise OSError("simulated write failure")

            file.write = fail_write
        return file

    monkeypatch.setattr(io, "open", open_with_failed_write)


def test_failed_create_only_save_leaves_no_partial_config_and_can_be_retried(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config = WorkdashConfig(github_username="octocat")
    with monkeypatch.context() as patch:
        _fail_writes_after_first_byte(patch)
        with pytest.raises(OSError, match="simulated write failure"):
            save_config(config, config_path, create_only=True)

    assert list(tmp_path.iterdir()) == []
    save_config(config, config_path, create_only=True)
    assert load_config(config_path) == config
    assert list(tmp_path.iterdir()) == [config_path]


def test_create_only_save_preserves_config_created_at_publication(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config = WorkdashConfig(github_username="octocat")
    competing_bytes = b'{ "github_username": "other-user" }\n'
    link = os.link

    def publish_after_competing_save(source, destination):
        with config_path.open("xb") as competing_config:
            competing_config.write(competing_bytes)
        link(source, destination)

    monkeypatch.setattr(os, "link", publish_after_competing_save)
    with pytest.raises(RuntimeError, match="Your answers were not saved"):
        save_config(config, config_path, create_only=True)

    assert config_path.read_bytes() == competing_bytes
    assert list(tmp_path.iterdir()) == [config_path]


@pytest.mark.parametrize(
    ("link_error", "diagnostic"),
    [
        ("EOPNOTSUPP", "the filesystem does not support hard links"),
        ("ENOTSUP", "the filesystem does not support hard links"),
        ("EPERM", "creating a hard link was denied"),
    ],
)
def test_create_only_save_when_hardlink_is_unavailable_directs_to_explicit_setup(
    tmp_path, monkeypatch, link_error, diagnostic
):
    config_path = tmp_path / "config.json"
    config = WorkdashConfig(github_username="octocat")
    # Keep both unsupported errors independently testable on platforms that alias them.
    if errno.ENOTSUP == errno.EOPNOTSUPP:
        monkeypatch.setattr(errno, "ENOTSUP", max(errno.errorcode) + 1)
    link_errno = getattr(errno, link_error)

    def failed_link(source, destination):
        raise OSError(link_errno, "simulated hard link failure")

    monkeypatch.setattr(os, "link", failed_link)
    with pytest.raises(RuntimeError, match="workdash --configure") as error:
        save_config(config, config_path, create_only=True)

    assert str(config_path) in str(error.value)
    assert diagnostic in str(error.value)
    assert list(tmp_path.iterdir()) == []
    save_config(config, config_path)
    assert load_config(config_path) == config


def test_create_only_save_warns_but_succeeds_if_staged_cleanup_fails(tmp_path, monkeypatch, capsys):
    config_path = tmp_path / "config.json"
    config = WorkdashConfig(github_username="octocat")

    def denied_unlink(path, *, missing_ok=False):
        raise PermissionError(errno.EACCES, "Permission denied", path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", denied_unlink)
        save_config(config, config_path, create_only=True)

    assert load_config(config_path) == config
    (staged_path,) = set(tmp_path.iterdir()) - {config_path}
    warning = capsys.readouterr().err
    assert "Warning:" in warning
    assert str(staged_path) in warning


def test_validate_config_returns_empty_for_complete_config():
    config = WorkdashConfig(
        conversational_agent="codex",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
            "pi": AgentConfig(analyze="pi -p", launch="pi"),
        },
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    assert validate_config(config) == []
    assert config.require_valid() is config


def test_require_valid_accepts_partial_agent_config():
    config = WorkdashConfig(
        conversational_agent="claude",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "codex": AgentConfig(analyze="codex exec"),
            "claude": AgentConfig(launch="claude"),
        },
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    assert validate_config(config) == []
    assert config.require_valid() is config
    assert config.configured_analyze_agents() == ["codex"]
    assert config.configured_code_agents() == ["claude"]
    assert config.tui_analyze_choices() == [
        WorkdashAgentChoice("1", "codex", "Analyze with codex", "codex")
    ]
    assert config.tui_code_choices() == [WorkdashAgentChoice("1", "claude", "claude", "claude")]


def test_agents_without_a_command_are_omitted_from_that_capability():
    config = WorkdashConfig(
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "claude": AgentConfig(launch="claude"),
            "pi": AgentConfig(analyze="pi -p"),
        },
    )

    assert config.configured_analyze_agents() == ["codex", "pi"]
    assert config.configured_code_agents() == ["codex", "claude"]


def test_agents_are_offered_by_name_in_configuration_order():
    config = WorkdashConfig(
        agents={
            "pi": AgentConfig(analyze="pi --no-session --tools read,grep,find,ls -p", launch="pi"),
            "aider": AgentConfig(analyze="aider --yes"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
        },
    )

    assert config.configured_analyze_agents() == ["pi", "aider", "claude"]
    assert config.configured_code_agents() == ["pi", "claude"]
    assert config.tui_analyze_choices() == [
        WorkdashAgentChoice("1", "pi", "Analyze with pi", "pi"),
        WorkdashAgentChoice("2", "aider", "Analyze with aider", "aider"),
        WorkdashAgentChoice("3", "claude", "Analyze with claude", "claude"),
    ]
    assert config.tui_code_choices() == [
        WorkdashAgentChoice("1", "pi", "pi", "pi"),
        WorkdashAgentChoice("2", "claude", "claude", "claude"),
    ]
    assert config.analyze_agent_command_tokens("pi") == [
        "pi",
        "--no-session",
        "--tools",
        "read,grep,find,ls",
        "-p",
    ]
    assert config.code_agent_launch_command_tokens("claude") == ["claude"]


def test_agent_order_survives_a_config_save_and_load(tmp_path):
    config_path = tmp_path / "config.json"
    agents = {
        "pi": AgentConfig(analyze="pi -p", launch="pi"),
        "aider": AgentConfig(analyze="aider --yes"),
        "claude": AgentConfig(launch="claude"),
    }

    save_config(WorkdashConfig(agents=agents), config_path)

    assert list(load_config(config_path).agents.items()) == list(agents.items())


@pytest.mark.parametrize("agent", ["vscode", "typo"])
def test_analyze_agent_command_tokens_rejects_unsupported_agent_without_codex_fallback(
    agent: str,
):
    config = WorkdashConfig(agents={"codex": AgentConfig(analyze="codex exec")})

    with pytest.raises(ValueError, match=f"Unsupported analyze agent: '{agent}'"):
        config.analyze_agent_command_tokens(agent)


def test_require_valid_rejects_malformed_command_strings():
    config = WorkdashConfig(
        conversational_agent="codex",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "codex": AgentConfig(analyze="codex 'broken", launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
            "pi": AgentConfig(analyze="pi 'broken", launch="pi 'broken"),
        },
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()

    assert error.value.missing_fields == ()
    assert error.value.invalid_fields == (
        "agents.codex.analyze: No closing quotation",
        "agents.pi.analyze: No closing quotation",
        "agents.pi.launch: No closing quotation",
    )
    assert str(error.value) == (
        "invalid configuration fields: agents.codex.analyze: No closing quotation, "
        "agents.pi.analyze: No closing quotation, agents.pi.launch: No closing quotation"
    )


def test_require_valid_rejects_malformed_open_command():
    config = WorkdashConfig(
        github_username="octocat",
        open_command="open 'broken",
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()

    assert error.value.invalid_fields == ("open: No closing quotation",)


def test_require_valid_rejects_non_string_command_values():
    config = WorkdashConfig(
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "codex": AgentConfig(analyze=["codex", "exec"], launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
            "pi": AgentConfig(analyze="pi -p", launch="pi"),
        },
        repositories=("owner/repo",),
        workdir="~/src",
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()

    assert error.value.invalid_fields == ("agents.codex.analyze: expected a non-empty string",)


@pytest.mark.parametrize("command", ["''", '""'])
def test_require_valid_rejects_blank_command_tokens(command: str):
    config = WorkdashConfig(
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "codex": AgentConfig(analyze="codex exec", launch=command),
        },
        repositories=("owner/repo",),
        workdir="~/src",
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()

    assert error.value.invalid_fields == ("agents.codex.launch: contains a blank shell token",)
    assert config.configured_code_agents() == []


def test_validate_config_returns_all_missing_fields():
    expected_missing = [
        "github_username",
        "open",
        "analysis_viewer",
        "repositories",
        "workdir",
        "todo_repository",
        "agents",
        "conversational_agent",
    ]

    assert validate_config(WorkdashConfig()) == expected_missing
    with pytest.raises(WorkdashConfigValidationError) as error:
        WorkdashConfig().require_valid()
    assert error.value.missing_fields == tuple(expected_missing)
    assert str(error.value) == "missing configuration fields: " + ", ".join(expected_missing)


def test_require_valid_rejects_a_todo_repository_that_is_not_owner_slash_repo():
    """A hand-edited todo repository must fail at the config edge, not later in gh."""

    config = WorkdashConfig(
        conversational_agent="claude",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
        },
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="todos",
    )

    # The value is present, so the user must be told it is wrong, not absent.
    assert validate_config(config) == []
    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()

    assert error.value.missing_fields == ()
    assert str(error.value) == "invalid configuration fields: todo_repository: expected owner/repo"


def test_an_agent_without_any_command_does_not_count_as_an_agent():
    config = WorkdashConfig(
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={"pi": AgentConfig(analyze="", launch=" ")},
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    assert validate_config(config) == ["agents", "conversational_agent"]
    with pytest.raises(WorkdashConfigValidationError, match="missing configuration fields: agents"):
        config.require_valid()


@pytest.mark.parametrize("name", ["cached", "vscode"])
def test_require_valid_rejects_reserved_agent_names(name: str):
    config = WorkdashConfig(
        conversational_agent="pi",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "pi": AgentConfig(launch="pi"),
            name: AgentConfig(analyze="aider --yes"),
        },
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()

    assert error.value.missing_fields == ()
    assert error.value.invalid_fields == (f"agents.{name}: reserved name",)


def test_validate_config_returns_subset_of_missing_fields():
    config = WorkdashConfig(
        github_username="octocat",
        agents={
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
        },
    )

    assert validate_config(config) == [
        "open",
        "analysis_viewer",
        "repositories",
        "workdir",
        "todo_repository",
        "conversational_agent",
    ]


def _scripted_input(*answers: str):
    """An ``input_fn`` that replays *answers* and records the prompts it was asked."""

    remaining = iter(answers)
    prompts: list[str] = []

    def input_fn(prompt: str) -> str:
        prompts.append(prompt)
        if prompt.startswith(("Analysis viewer [", "Conversational agent [")):
            return ""
        return next(remaining)

    return input_fn, prompts


def _on_path(*commands: str):
    return lambda cmd: f"/usr/bin/{cmd}" if cmd in commands else None


def _fake_managed_zellij(config_path: Path, version: str = ZELLIJ_VERSION) -> Path:
    """Create a fake managed Zellij binary reporting *version* next to *config_path*."""

    binary = config_path.parent / "bin" / "zellij"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {version}"\n')
    binary.chmod(0o755)
    return binary


@pytest.fixture
def shell_with_programs(tmp_path, monkeypatch):
    """Make `/bin/sh` the user's shell and give it only fake `my-agent`/`other-agent` programs."""

    bin_dir = tmp_path / "shell-bin"
    bin_dir.mkdir()
    for program in ("my-agent", "other-agent"):
        (bin_dir / program).write_text("#!/bin/sh\n", encoding="utf-8")
        (bin_dir / program).chmod(0o755)
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("ENV", raising=False)  # an interactive shell would source it


@pytest.mark.parametrize("broken", [False, True], ids=["stale", "broken"])
def test_configure_replaces_stale_skill_symlink(tmp_path, broken):
    workdir = tmp_path / "work"
    skill = workdir / ".agents/skills/workdash-control"
    skill.parent.mkdir(parents=True)
    old_target = tmp_path / "old-skill"
    if not broken:
        old_target.mkdir()
        (old_target / "SKILL.md").write_text("obsolete")
    skill.symlink_to(old_target, target_is_directory=True)
    config_path = tmp_path / "config.json"
    input_fn, _ = _scripted_input("", "", "", "", "octocat", str(workdir), "")

    configured = configure(
        config_path, input_fn=input_fn, which_fn=_on_path("zellij", "gh", "pi", "xdg-open")
    )

    assert skill.is_symlink()
    assert skill.resolve() != old_target
    assert "workdash-control" in (skill / "SKILL.md").read_text()
    assert load_config(config_path).require_valid() == configured


def test_configure_preserves_existing_skill_directory_and_reports_how_to_fix(tmp_path):
    workdir = tmp_path / "work"
    skill = workdir / ".agents/skills/workdash-control"
    skill.mkdir(parents=True)
    (skill / "user-file").write_text("keep me")
    config_path = tmp_path / "config.json"
    input_fn, _ = _scripted_input("", "", "", "", "octocat", str(workdir), "")

    with pytest.raises(RuntimeError, match="workdash-control.*move or remove") as error:
        configure(
            config_path, input_fn=input_fn, which_fn=_on_path("zellij", "gh", "pi", "xdg-open")
        )

    assert str(skill) in str(error.value)
    assert (skill / "user-file").read_text() == "keep me"
    assert not config_path.exists()


def test_configure_fresh_adds_detected_agents_in_order_and_asks_username(tmp_path, capsys):
    config_path = tmp_path / "config.json"
    # open command, viewer terminal, no more analyze agents, no more code agents,
    # username, workdir, todo default
    input_fn, prompts = _scripted_input("", "", "", "", "octocat", "~/projects", "")
    _fake_managed_zellij(config_path)

    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "pi", "claude", "codex", "vibe", "xdg-open"),
    )

    assert config.open_command == "xdg-open"
    assert config.open_needs_pane is False
    assert "Enter to accept" in prompts[0]
    assert config.analysis_viewer == {
        "command": "workdash view",
        "format": "markdown",
        "needs_pane": True,
    }
    assert config.todo_repository == "octocat/todos"
    assert config.github_username == "octocat"
    assert list(config.agents.items()) == [
        ("claude", AgentConfig(analyze="claude -p", launch="claude")),
        ("codex", AgentConfig(analyze="codex exec", launch="codex")),
        ("pi", AgentConfig(analyze="pi -p", launch="pi --approve")),
        ("vibe", AgentConfig(analyze="vibe -p", launch="vibe --trust")),
    ]
    assert config.workdir == "~/projects"
    assert config.repositories == ("octocat/*",)
    assert list(json.loads(config_path.read_text(encoding="utf-8"))["agents"]) == [
        "claude",
        "codex",
        "pi",
        "vibe",
    ]
    output = capsys.readouterr().out
    assert "Detected 'claude' on PATH" in output
    assert "Detected 'codex' on PATH" in output
    assert "Detected 'pi' on PATH, using analyze: pi -p, launch: pi --approve" in output
    assert "Detected 'vibe' on PATH, using analyze: vibe -p, launch: vibe --trust" in output
    assert "Repositories set to: octocat/*" in output
    assert f"Detected local Zellij {ZELLIJ_VERSION}:" in output
    assert json.loads(config_path.read_text())["listens"] == []
    assert "listens" in output and "10.0.0.50@10.0.0.213" in output


def test_configure_suggests_the_macos_open_command(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    input_fn, prompts = _scripted_input("", "", "", "", "octocat", "", "")

    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "claude", "open"),
    )

    assert config.open_command == "open"
    assert prompts[:2] == [
        "Open command [open] (Enter to accept): ",
        "Does the viewer require its own terminal window? [y/N] ",
    ]
    assert prompts[-3:] == [
        "GitHub username: ",
        "Work directory [~/wrk]: ",
        "Todo repository [octocat/todos]: ",
    ]


def test_configure_reprompts_for_an_invalid_open_command(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "open 'broken",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {
                    "claude": {"analyze": "claude -p", "launch": "claude"},
                    "codex": {"analyze": "codex exec", "launch": "codex"},
                    "pi": {"analyze": "pi -p", "launch": "pi"},
                },
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
            }
        ),
        encoding="utf-8",
    )

    prompts: list[str] = []
    inputs = iter(["term-copy", ""])
    config = configure(
        config_path,
        input_fn=lambda prompt: (
            prompts.append(prompt),
            "" if prompt.startswith("Conversational agent [") else next(inputs),
        )[1],
        which_fn=lambda cmd: (
            f"/usr/bin/{cmd}"
            if cmd in ("zellij", "gh", "term-copy", "claude", "codex", "pi")
            else None
        ),
    )

    assert config.open_command == "term-copy"
    assert config.open_needs_pane is False
    assert prompts == [
        "Open command (required): ",
        "Does the viewer require its own terminal window? [y/N] ",
        "Conversational agent [1]: ",
    ]


@pytest.mark.parametrize("pane_choice", [None, "false", False, True])
def test_configure_repairs_viewer_executable_and_preserves_other_settings(
    tmp_path, capsys, pane_choice
):
    config_path = tmp_path / "config.json"
    original = WorkdashConfig(
        github_username="octocat",
        open_command="missing-viewer --quiet",
        analysis_viewer={
            "command": "workdash view",
            "format": "markdown",
            "needs_pane": True,
        },
        agents={
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "pi": AgentConfig(launch="pi"),
        },
        repositories=("specific/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )
    save_config(original, config_path)
    raw = json.loads(config_path.read_text())
    if pane_choice is None:
        del raw["open_needs_pane"]
    else:
        raw["open_needs_pane"] = pane_choice
    config_path.write_text(json.dumps(raw))
    viewer = tmp_path / "safe viewer"
    viewer.write_text("#!/bin/sh\nexit 0\n")
    viewer.chmod(0o755)
    not_executable = tmp_path / "not-executable"
    not_executable.write_text("not executable")
    command = f'{shlex.quote(str(viewer))} --label "two words"'
    responses = ["", "viewer 'broken", "missing-viewer", str(not_executable), command]
    if not isinstance(pane_choice, bool):
        responses += ["maybe", "y"]
    inputs = iter(responses)
    prompts = []

    def which(cmd):
        if cmd in {"zellij", "gh", "claude", "codex", "pi"}:
            return f"/usr/bin/{cmd}"
        return shutil.which(cmd, path=str(tmp_path))

    configured = configure(
        config_path,
        input_fn=lambda prompt: (
            prompts.append(prompt),
            "" if prompt.startswith("Conversational agent [") else next(inputs),
        )[1],
        which_fn=which,
    )
    expected = json.loads(config_path.read_text())
    assert expected == {
        **raw,
        "conversational_agent": "claude",
        "open": command,
        "open_needs_pane": pane_choice if isinstance(pane_choice, bool) else True,
    }
    assert configured.require_valid() is configured
    assert sum("Open command" in prompt for prompt in prompts) == 5
    assert sum("Does the viewer" in prompt for prompt in prompts) == (
        0 if isinstance(pane_choice, bool) else 2
    )
    output = capsys.readouterr().out
    assert "executable exists" in output
    assert "advanced viewer commands" in output


def test_configure_adds_custom_agents_that_the_users_shell_can_run(
    tmp_path, capsys, shell_with_programs
):
    config_path = tmp_path / "config.json"
    input_fn, prompts = _scripted_input(
        "term-copy",  # open command
        "y",  # viewer terminal
        "aidre --yes",  # analyze command no program matches: asked again
        "my-agent 'broken",  # not a valid command line: asked again
        "FOO=1",  # only an environment assignment, no program: asked again
        "FOO=1 my-agent -p",  # analyze command, run with an environment variable
        "mine",  # its name
        "",  # no more analyze agents
        "my-agent",  # code command of the same program...
        "mine",  # ...under the same name: one agent holding both commands
        "other-agent",  # a second code agent
        "other",
        "",  # no more code agents
        "octocat",
        "~/code",
        "octocat/notes",
    )

    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "term-copy", "my-agent", "other-agent"),
    )

    assert list(config.agents.items()) == [
        ("mine", AgentConfig(analyze="FOO=1 my-agent -p", launch="my-agent")),
        ("other", AgentConfig(launch="other-agent")),
    ]
    assert load_config(config_path).agents == config.agents
    output = capsys.readouterr().out
    assert "`aidre` was not found" in output
    assert "`FOO=1` was not found" in output
    assert "Invalid command: No closing quotation" in output
    assert sum(prompt.startswith("Agents for analyze") for prompt in prompts) == 5
    assert config.open_command == "term-copy"
    assert config.open_needs_pane is True
    assert config.workdir == "~/code"
    assert config.todo_repository == "octocat/notes"
    assert config.github_username == "octocat"
    assert config.repositories == ("octocat/*",)


def test_configure_accepts_commands_that_are_shell_aliases_or_functions(
    tmp_path, monkeypatch, capsys, shell_with_programs
):
    shell_startup = tmp_path / "shell-startup"
    shell_startup.write_text("myagent() { :; }\nalias myalias=my-agent\n", encoding="utf-8")
    monkeypatch.setenv("ENV", str(shell_startup))
    input_fn, _ = _scripted_input(
        "",
        "",
        "myagent -p",
        "fn",
        "myalias -p",
        "al",
        "",
        "myagent",
        "fn",
        "my-agent",
        "chat",
        "",
        "octocat",
        "",
        "",
    )

    config = configure(
        tmp_path / "config.json",
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "xdg-open", "my-agent"),
    )

    assert config.agents == {
        "fn": AgentConfig(analyze="myagent -p", launch="myagent"),
        "al": AgentConfig(analyze="myalias -p"),
        "chat": AgentConfig(launch="my-agent"),
    }
    assert config.conversational_agent == "chat"
    assert "was not found" not in capsys.readouterr().out


def test_configure_rejects_commands_when_the_shell_cannot_be_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SHELL", str(tmp_path / "no-such-shell"))
    input_fn, _ = _scripted_input("", "", "my-claude -p", "", "", "octocat", "", "")

    config = configure(
        tmp_path / "config.json",
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "xdg-open", "claude"),
    )

    assert "`my-claude` was not found" in capsys.readouterr().out
    assert list(config.agents) == ["claude"]


def test_configure_asks_again_for_names_that_are_empty_reserved_or_taken(
    tmp_path, capsys, shell_with_programs
):
    config_path = tmp_path / "config.json"
    input_fn, _ = _scripted_input(
        "",  # open command
        "",  # viewer terminal
        "my-agent -p",
        "",  # a name is required
        "vscode",  # reserved
        "cached",  # reserved
        "mine",
        "my-agent -x",
        "mine",  # already has an analyze command in this section
        "other",
        "",  # no more analyze agents
        "my-agent",
        "mine",
        "",  # no more code agents
        "octocat",
        "",
        "",
    )

    config = configure(
        config_path, input_fn=input_fn, which_fn=_on_path("zellij", "gh", "xdg-open", "my-agent")
    )

    assert config.agents == {
        "mine": AgentConfig(analyze="my-agent -p", launch="my-agent"),
        "other": AgentConfig(analyze="my-agent -x"),
    }
    output = capsys.readouterr().out
    assert "The agent name is required" in output
    assert "'vscode' is reserved" in output
    assert "'cached' is reserved" in output
    assert "'mine' is already used in this section" in output


def test_configure_requires_an_agent_before_saving(tmp_path, capsys, shell_with_programs):
    config_path = tmp_path / "config.json"
    input_fn, prompts = _scripted_input(
        "",  # open command
        "",  # viewer terminal
        "",  # no analyze agent
        "",  # no code agent: the wizard asks again
        "my-agent -p",
        "mine",
        "",
        "my-agent",
        "mine",
        "",
        "octocat",
        "",
        "",
    )

    def reply(prompt):
        if prompt.startswith(("Agents for", "Agent name")):
            assert not config_path.exists()
        return input_fn(prompt)

    configure(
        config_path, input_fn=reply, which_fn=_on_path("zellij", "gh", "xdg-open", "my-agent")
    )

    output = capsys.readouterr().out
    assert output.index(
        "No supported agent found on PATH (looked for claude, codex, pi, vibe)"
    ) < output.index("At least one agent is required")
    assert sum(prompt.startswith("Agents for analyze") for prompt in prompts) == 3
    assert load_config(config_path).agents == {
        "mine": AgentConfig(analyze="my-agent -p", launch="my-agent")
    }


@pytest.mark.parametrize("detected", [(), ("claude", "codex", "pi")], ids=["manual", "detected"])
def test_configure_counts_detected_agents_toward_the_section_limits(
    tmp_path, capsys, shell_with_programs, detected
):
    config_path = tmp_path / "config.json"
    remaining = 9 - len(detected)
    analyze_agents = [("my-agent -p", f"analyze-{number}") for number in range(remaining)]
    code_agents = [("my-agent", f"code-{number}") for number in range(remaining)]
    input_fn, prompts = _scripted_input(
        "",  # open command
        "",  # viewer terminal
        *[answer for pair in analyze_agents for answer in pair],
        *[answer for pair in code_agents for answer in pair],
        "octocat",
        "",
        "",
    )

    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "xdg-open", "my-agent", *detected),
    )

    assert sum(prompt.startswith("Agents for analyze") for prompt in prompts) == remaining
    assert sum(prompt.startswith("Agents for code") for prompt in prompts) == remaining
    assert sum(1 for agent in config.agents.values() if agent.analyze) == 9
    assert sum(1 for agent in config.agents.values() if agent.launch) == 9
    assert capsys.readouterr().out.count("section is full") == 2


def test_configure_asks_about_agents_when_the_only_entry_has_no_commands(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {"pi": {"analyze": "", "launch": ""}},
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
            }
        ),
        encoding="utf-8",
    )
    input_fn, _ = _scripted_input("", "", "")

    config = configure(
        config_path, input_fn=input_fn, which_fn=_on_path("zellij", "gh", "claude", "xdg-open")
    )

    assert config.agents == {"claude": AgentConfig(analyze="claude -p", launch="claude")}


@pytest.mark.parametrize(
    "invalid_username",
    [
        "",
        "Kat",
        "-octocat",
        "octocat/repo",
        "a" * 40,
        "octocat_ab",
        "octocat_abcdefghi",
        "octo--cat_octo",
        "a" * 35 + "_octo",
    ],
)
def test_configure_reprompts_for_invalid_github_username(tmp_path, capsys, invalid_username):
    config_path = tmp_path / "config.json"
    # Viewer defaults, both agent sections ended, username retry, workdir and todo defaults.
    input_fn, prompts = _scripted_input("", "", "", "", invalid_username, "Octo-Cat", "", "")

    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "claude", "xdg-open"),
    )

    assert config.github_username == "Octo-Cat"
    assert config.repositories == ("octo-cat/*",)
    assert config.workdir == "~/wrk"
    assert sum("GitHub username" in prompt for prompt in prompts) == 2
    if invalid_username:
        assert "Enter a GitHub username of 1–39 characters" in capsys.readouterr().out
    else:
        assert "GitHub username is required" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("stored_username", "selector"), [("Existing-User", "existing-user/*"), (123, "123/*")]
)
def test_configure_fills_only_missing_fields(tmp_path, stored_username, selector):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": stored_username,
                "open": "existing-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "open_needs_pane": True,
                "agents": {
                    "claude": {
                        "analyze": "existing-claude-analyze",
                        "launch": "existing-claude-launch",
                    },
                    "codex": {
                        "analyze": "existing-codex-analyze",
                        "launch": "existing-codex-launch",
                    },
                    "pi": {"analyze": "existing-pi-analyze", "launch": "existing-pi-launch"},
                },
            }
        ),
        encoding="utf-8",
    )
    inputs = iter(["~/src", ""])  # only the workdir and todo repository are empty

    config = configure(
        config_path,
        input_fn=lambda prompt: (
            ""
            if prompt.startswith(("Analysis viewer [", "Conversational agent ["))
            else next(inputs)
        ),
        which_fn=lambda cmd: (
            f"/opt/homebrew/bin/{cmd}"
            if cmd
            in (
                "zellij",
                "gh",
                "existing-open",
                "existing-claude-launch",
                "existing-codex-launch",
                "existing-pi-launch",
            )
            else None
        ),
    )
    assert config.github_username == stored_username
    assert list(config.agents.items()) == [
        ("claude", AgentConfig("existing-claude-analyze", "existing-claude-launch")),
        ("codex", AgentConfig("existing-codex-analyze", "existing-codex-launch")),
        ("pi", AgentConfig("existing-pi-analyze", "existing-pi-launch")),
    ]
    assert config.workdir == "~/src"
    assert config.repositories == (selector,)


def test_configure_preserves_stored_pins(tmp_path):
    config_path = tmp_path / "config.json"
    pins = ["issue:octocat/repo#1", "pr:octocat/repo#2"]
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "existing-open",
                "open_needs_pane": True,
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {"claude": {"analyze": "claude -p", "launch": "claude"}},
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
                "pins": pins,
            }
        ),
        encoding="utf-8",
    )

    config = configure(
        config_path,
        input_fn=lambda prompt: "",
        which_fn=lambda cmd: (
            f"/usr/bin/{cmd}" if cmd in ("zellij", "gh", "existing-open", "claude") else None
        ),
    )

    assert config.pins == tuple(pins)
    assert json.loads(config_path.read_text())["pins"] == pins


@pytest.mark.parametrize(
    "previous_viewer",
    [
        None,
        "workdash markdownview",
        "/home/u/.local/bin/workdash mdview",
        "workdash  mdview",
        "workdash mdview --extra",
    ],
)
def test_configure_restores_the_analysis_viewer_without_changing_other_settings(
    tmp_path, previous_viewer
):
    config_path = tmp_path / "config.json"
    settings = {
        "github_username": "existing-user",
        "open": "existing-open",
        "open_needs_pane": False,
        "agents": {"claude": {"analyze": "claude -p", "launch": "claude"}},
        "repositories": ["existing-user/*"],
        "excluded_repositories": ["existing-user/old"],
        "workdir": "~/src",
        "todo_repository": "existing-user/todos",
        "listens": [],
    }
    existing = settings.copy()
    if previous_viewer:
        existing["analysis_viewer"] = {
            "command": previous_viewer,
            "format": "markdown",
            "needs_pane": True,
        }
    config_path.write_text(json.dumps(existing), encoding="utf-8")

    prompts: list[str] = []
    configure(
        config_path,
        input_fn=lambda prompt: prompts.append(prompt) or "",
        which_fn=_on_path("zellij", "gh", "existing-open", "claude"),
    )

    assert prompts == ["Analysis viewer [workdash view]: ", "Conversational agent [1]: "]
    assert json.loads(config_path.read_text()) == {
        **settings,
        "conversational_agent": "claude",
        "analysis_viewer": {"command": "workdash view", "format": "markdown", "needs_pane": True},
        "editors": {},
        "max_items": 100,
        "pins": [],
    }


@pytest.mark.parametrize("removed", ["workdash mdview", "/home/u/bin/workdash markdownview --x"])
def test_configure_refuses_the_removed_viewer_typed_again(tmp_path, removed):
    """The repair cannot save the removed viewer it just rejected."""

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "existing-user",
                "open": "existing-open",
                "open_needs_pane": False,
                "analysis_viewer": {
                    "command": "workdash mdview",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {"claude": {"analyze": "claude -p", "launch": "claude"}},
                "repositories": ["existing-user/*"],
                "workdir": "~/src",
                "todo_repository": "existing-user/todos",
            }
        ),
        encoding="utf-8",
    )
    answers = iter([removed, "workdash view"])
    prompts: list[str] = []

    def input_fn(prompt: str) -> str:
        prompts.append(prompt)
        if prompt.startswith("Conversational agent"):
            return ""
        assert prompt.startswith("Analysis viewer"), prompt
        return next(answers)

    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "existing-open", "claude"),
    )

    assert prompts == [
        "Analysis viewer [workdash view]: ",
        "Analysis viewer command (required): ",
        "Conversational agent [1]: ",
    ]
    assert config.analysis_viewer == {
        "command": "workdash view",
        "format": "markdown",
        "needs_pane": True,
    }
    load_config(config_path).require_valid()


@pytest.mark.parametrize(
    "command", ["workdash view", "workdash view --reuse-window", "myworkdash mdview"]
)
def test_analysis_viewer_accepts_a_command_that_is_not_the_removed_viewer(command):
    config = WorkdashConfig(
        conversational_agent="claude",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={"command": command, "format": "markdown", "needs_pane": True},
        agents={"claude": AgentConfig(analyze="claude -p", launch="claude")},
        repositories=("owner/repo",),
        workdir="~/wrk",
        todo_repository="octocat/todos",
    )

    config.require_valid()


def test_removed_markdown_viewer_configuration_is_invalid():
    config = WorkdashConfig(
        conversational_agent="claude",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={"command": "workdash mdview", "format": "markdown", "needs_pane": True},
        agents={"claude": AgentConfig(analyze="claude -p", launch="claude")},
        repositories=("owner/repo",),
        workdir="~/wrk",
        todo_repository="octocat/todos",
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()

    assert error.value.invalid_fields == (
        "analysis_viewer: 'workdash mdview' was removed; use workdash view",
    )


def test_malformed_analysis_viewer_configuration_keeps_the_generic_message():
    config = WorkdashConfig(
        conversational_agent="claude",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={"command": "workdash view", "format": "pdf", "needs_pane": True},
        agents={"claude": AgentConfig(analyze="claude -p", launch="claude")},
        repositories=("owner/repo",),
        workdir="~/wrk",
        todo_repository="octocat/todos",
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()

    assert error.value.invalid_fields == (
        "analysis_viewer: expected command, format (markdown or html), and needs_pane boolean",
    )


def test_configure_reprompts_for_a_malformed_todo_repository(tmp_path):
    """A hand-broken todo repository would lock the user out, so the wizard asks again."""

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {
                    "claude": {"analyze": "claude -p", "launch": "claude"},
                    "codex": {"analyze": "codex exec", "launch": "codex"},
                    "pi": {"analyze": "pi -p", "launch": "pi"},
                },
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "todos",
            }
        ),
        encoding="utf-8",
    )

    prompts = []

    def input_fn(prompt: str) -> str:
        prompts.append(prompt)
        return ""

    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=lambda cmd: (
            f"/usr/bin/{cmd}"
            if cmd in ("zellij", "gh", "xdg-open", "claude", "codex", "pi")
            else None
        ),
    )

    assert prompts == [
        "Does the viewer require its own terminal window? [y/N] ",
        "Conversational agent [1]: ",
        "Todo repository [octocat/todos]: ",
    ]
    assert config.todo_repository == "octocat/todos"
    assert config.require_valid() is config


def test_configure_creates_missing_symlink_target_without_replacing_link(tmp_path):
    config_path = tmp_path / "config.json"
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    target = dotfiles / "workdash.json"
    config_path.symlink_to(target)

    config = configure(
        config_path,
        input_fn=lambda prompt: "octocat" if prompt == "GitHub username: " else "",
        which_fn=_on_path("zellij", "gh", "claude", "xdg-open", "open"),
    )

    assert config_path.readlink() == target
    assert load_config(target).require_valid() == config
    assert config.github_username == "octocat"


def test_configure_preserves_existing_repositories(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {
                    "claude": {"analyze": "claude -p", "launch": "claude"},
                    "codex": {"analyze": "codex exec", "launch": "codex"},
                    "pi": {"analyze": "pi -p", "launch": "pi"},
                },
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
                "open_needs_pane": False,
                "listens": ["10.0.0.50@10.0.0.213"],
            }
        ),
        encoding="utf-8",
    )

    config = configure(
        config_path,
        input_fn=lambda prompt: (
            ""
            if prompt.startswith("Conversational agent [")
            else (_ for _ in ()).throw(AssertionError("should not prompt"))
        ),
        which_fn=lambda cmd: (
            f"/usr/bin/{cmd}"
            if cmd in ("zellij", "gh", "xdg-open", "claude", "codex", "pi")
            else None
        ),
    )

    assert config.repositories == ("specific/repo",)
    assert config.workdir == "~/src"
    assert json.loads(config_path.read_text())["listens"] == ["10.0.0.50@10.0.0.213"]


@pytest.mark.parametrize(
    "exclusions",
    [
        {},
        {"excluded_repositories": ["Team/Old", None, "Archive/*"]},
        {"excluded_repositories": None},
        {"excluded_repositories": {"archive/*": True}},
    ],
    ids=["absent", "mixed-list", "null", "object"],
)
def test_configure_preserves_excluded_repositories(tmp_path, exclusions):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "open_needs_pane": False,
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {"claude": {"analyze": "claude -p", "launch": "claude"}},
                "conversational_agent": "claude",
                "repositories": ["team/*"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
                **exclusions,
            }
        )
    )
    expected = exclusions.get("excluded_repositories", [])
    assert load_config(path).require_valid().excluded_repositories == expected

    config = configure(
        path,
        input_fn=lambda prompt: (
            ""
            if prompt.startswith("Conversational agent [")
            else pytest.fail(f"Unexpected prompt: {prompt}")
        ),
        which_fn=_on_path("zellij", "gh", "xdg-open", "claude"),
    )

    assert json.loads(path.read_text())["excluded_repositories"] == expected
    assert load_config(path).require_valid() == config


def test_configure_excludes_non_executable_conversational_agent(tmp_path, capsys):
    path = tmp_path / "config.json"
    save_config(
        WorkdashConfig(
            github_username="octocat",
            open_command="xdg-open",
            analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
            agents={
                "alias": AgentConfig(launch="chat-alias"),
                "chat": AgentConfig(launch="TOKEN=value chat"),
            },
            conversational_agent="alias",
            repositories=("octocat/*",),
            workdir=str(tmp_path),
            todo_repository="octocat/todos",
        ),
        path,
    )
    config = configure(
        path, input_fn=lambda _: "", which_fn=_on_path("zellij", "gh", "xdg-open", "chat")
    )
    assert config.conversational_agent == "chat"
    assert config.agents["alias"].launch == "chat-alias"
    assert "1. chat" in capsys.readouterr().out


def test_configure_keeps_conversational_agent_without_prompting_when_valid(tmp_path):
    path = tmp_path / "config.json"
    save_config(
        WorkdashConfig(
            github_username="octocat",
            open_command="xdg-open",
            analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
            agents={"claude": AgentConfig(launch="claude"), "aider": AgentConfig(launch="aider")},
            conversational_agent="aider",
            repositories=("octocat/*",),
            workdir=str(tmp_path),
            todo_repository="octocat/todos",
        ),
        path,
    )

    configure(
        path,
        input_fn=lambda prompt: pytest.fail(f"Unexpected prompt: {prompt}"),
        which_fn=_on_path("zellij", "gh", "xdg-open", "claude", "aider"),
    )

    assert load_config(path).require_valid().conversational_agent == "aider"


def test_configure_reprompts_for_invalid_conversational_agent_number(tmp_path, capsys):
    path = tmp_path / "config.json"
    save_config(
        WorkdashConfig(
            github_username="octocat",
            open_command="xdg-open",
            analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
            agents={"claude": AgentConfig(launch="claude"), "aider": AgentConfig(launch="aider")},
            repositories=("octocat/*",),
            workdir=str(tmp_path),
            todo_repository="octocat/todos",
        ),
        path,
    )
    answers = iter(["3", "2"])
    prompts = []

    def input_fn(prompt):
        prompts.append(prompt)
        assert prompt.startswith("Conversational agent [")
        return next(answers)

    configure(
        path, input_fn=input_fn, which_fn=_on_path("zellij", "gh", "xdg-open", "claude", "aider")
    )

    assert prompts == ["Conversational agent [1]: "] * 2
    assert "Choose an agent by number." in capsys.readouterr().out
    assert load_config(path).require_valid().conversational_agent == "aider"


def test_configure_reprompts_for_non_ascii_conversational_agent_number(tmp_path, capsys):
    path = tmp_path / "config.json"
    save_config(
        WorkdashConfig(
            github_username="octocat",
            open_command="xdg-open",
            analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
            agents={"claude": AgentConfig(launch="claude"), "aider": AgentConfig(launch="aider")},
            repositories=("octocat/*",),
            workdir=str(tmp_path),
            todo_repository="octocat/todos",
        ),
        path,
    )
    answers = iter(["²", "2"])
    prompts = []

    def input_fn(prompt):
        prompts.append(prompt)
        assert prompt.startswith("Conversational agent [")
        return next(answers)

    configure(
        path, input_fn=input_fn, which_fn=_on_path("zellij", "gh", "xdg-open", "claude", "aider")
    )

    assert prompts == ["Conversational agent [1]: "] * 2
    assert "Choose an agent by number." in capsys.readouterr().out
    assert load_config(path).require_valid().conversational_agent == "aider"


def test_configure_errors_when_no_launch_agent_is_added(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {"aider": {"analyze": "aider --yes"}},
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="No executable launch command"):
        configure(
            config_path,
            input_fn=lambda prompt: "",
            which_fn=_on_path("zellij", "gh", "xdg-open"),
        )


def test_configure_tells_where_to_edit_agents_even_when_agents_are_configured(tmp_path, capsys):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "open_needs_pane": False,
                "agents": {
                    "pi": {"analyze": "pi -p", "launch": "pi"},
                    "aider": {"analyze": "aider --yes"},
                    "claude": {"launch": "claude"},
                },
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
            }
        ),
        encoding="utf-8",
    )

    before = load_config(config_path)
    configure(
        config_path,
        input_fn=lambda prompt: (
            ""
            if prompt.startswith("Conversational agent [")
            else (_ for _ in ()).throw(AssertionError("should not prompt"))
        ),
        which_fn=_on_path("zellij", "gh", "xdg-open", "codex", "pi", "claude"),
    )

    output = capsys.readouterr().out
    assert f"To add or edit agents later, edit 'agents' in {config_path}." in output
    assert "Agents for" not in output
    assert list(load_config(config_path).agents.items()) == list(before.agents.items())
    hint = (
        'Hide repositories from the dashboard by adding "owner/repo" or "owner/*" '
        f'entries to "excluded_repositories" in {config_path}.'
    )
    assert output.index(f"Configuration saved to {config_path}") < output.index(hint)


def test_configure_installs_zellij_when_not_on_path(tmp_path, capsys):
    config_path = tmp_path / "config.json"
    inputs = iter(
        [
            "",  # open command default
            "",  # viewer terminal default
            "",  # no more analyze agents
            "",  # no more code agents
            "octocat",
            "",  # workdir default
            "",  # todo repository default
        ]
    )
    install_calls: list[str] = []

    def fake_install() -> str:
        install_calls.append("install")
        return str(tmp_path / "bin" / "zellij")

    configure(
        config_path,
        input_fn=lambda prompt: (
            ""
            if prompt.startswith(("Analysis viewer [", "Conversational agent ["))
            else next(inputs)
        ),
        which_fn=lambda cmd: (
            f"/usr/bin/{cmd}" if cmd in ("gh", "claude", "codex", "xdg-open") else None
        ),
        install_zellij_fn=fake_install,
    )

    assert install_calls == ["install"]
    output = capsys.readouterr().out
    assert f"Installing Zellij {ZELLIJ_VERSION} from" in output
    assert "Installed Zellij to:" in output


def test_configure_redownloads_zellij_when_no_global_binary_exists(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "open_needs_pane": False,
                "agents": {
                    "claude": {"analyze": "claude -p", "launch": "claude"},
                    "codex": {"analyze": "codex exec", "launch": "codex"},
                    "pi": {"analyze": "pi -p", "launch": "pi"},
                },
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
            }
        ),
        encoding="utf-8",
    )
    install_calls: list[str] = []

    def fake_install() -> str:
        install_calls.append("install")
        return "/new/local/zellij"

    config = configure(
        config_path,
        input_fn=lambda prompt: (
            ""
            if prompt.startswith("Conversational agent [")
            else (_ for _ in ()).throw(AssertionError(f"Unexpected prompt {prompt}"))
        ),
        which_fn=lambda cmd: (
            f"/usr/bin/{cmd}" if cmd in ("xdg-open", "claude", "codex", "pi") else None
        ),
        install_zellij_fn=fake_install,
        install_gh_fn=lambda: "/new/local/gh",
    )
    assert install_calls == ["install"]
    assert config.repositories == ("specific/repo",)


def test_configure_installs_gh_when_not_on_path(tmp_path, capsys):
    config_path = tmp_path / "config.json"
    inputs = iter(
        [
            "",  # open command default
            "",  # viewer terminal default
            "",  # no more analyze agents
            "",  # no more code agents
            "octocat",
            "",  # workdir default
            "",  # todo repository default
        ]
    )
    install_calls: list[str] = []

    def fake_install() -> str:
        install_calls.append("install")
        return str(tmp_path / "bin" / "gh")

    configure(
        config_path,
        input_fn=lambda prompt: (
            ""
            if prompt.startswith(("Analysis viewer [", "Conversational agent ["))
            else next(inputs)
        ),
        which_fn=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("zellij", "xdg-open", "claude") else None,
        install_gh_fn=fake_install,
    )

    assert install_calls == ["install"]
    output = capsys.readouterr().out
    assert "GitHub CLI is not on PATH. Installing a local GitHub CLI binary from" in output
    assert "To use a global GitHub CLI instead" in output
    assert "Installed GitHub CLI to:" in output


def test_configure_redownloads_gh_when_no_global_binary_exists(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "open_needs_pane": False,
                "agents": {
                    "claude": {"analyze": "claude -p", "launch": "claude"},
                    "codex": {"analyze": "codex exec", "launch": "codex"},
                    "pi": {"analyze": "pi -p", "launch": "pi"},
                },
                "repositories": ["specific/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
            }
        ),
        encoding="utf-8",
    )
    install_calls: list[str] = []

    def fake_install() -> str:
        install_calls.append("install")
        return "/new/local/gh"

    config = configure(
        config_path,
        input_fn=lambda prompt: (
            ""
            if prompt.startswith("Conversational agent [")
            else (_ for _ in ()).throw(AssertionError(f"Unexpected prompt {prompt}"))
        ),
        which_fn=lambda cmd: (
            f"/usr/bin/{cmd}" if cmd in ("xdg-open", "claude", "codex", "pi") else None
        ),
        install_zellij_fn=lambda: "/new/local/zellij",
        install_gh_fn=fake_install,
    )
    assert install_calls == ["install"]
    assert config.repositories == ("specific/repo",)


@pytest.mark.real_installer
def test_installers_use_falsy_github_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("workdash.config.platform.machine", lambda: "arm64")
    monkeypatch.setattr("workdash.config.platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "workdash.github_client.GitHubClient", MagicMock(side_effect=AssertionError)
    )
    tar_bytes = BytesIO()
    with tarfile.open(fileobj=tar_bytes, mode="w:gz") as archive:
        info = tarfile.TarInfo("zellij")
        info.size = len(b"zellij binary")
        archive.addfile(info, BytesIO(b"zellij binary"))
    zip_bytes = BytesIO()
    with zipfile.ZipFile(zip_bytes, mode="w") as archive:
        archive.writestr("bin/gh", b"gh binary")

    client = MagicMock()
    client.__bool__.return_value = False
    client.release_asset_url.return_value = "https://example.test/gh.zip"
    client.download_release.side_effect = [tar_bytes.getvalue(), zip_bytes.getvalue()]
    zellij, gh = tmp_path / "zellij", tmp_path / "gh"

    config_module.install_zellij_binary(zellij, github_client=client)
    config_module.install_gh_binary(gh, github_client=client)

    assert zellij.read_bytes() == b"zellij binary"
    assert gh.read_bytes() == b"gh binary"
    assert client.release_asset_url.call_count == 1
    assert client.download_release.call_count == 2
    assert client.download_release.call_args.args[0] == "https://example.test/gh.zip"


@pytest.mark.real_installer
@pytest.mark.parametrize(
    ("create_only", "symlinked"),
    [(False, False), (False, True), (True, False)],
    ids=["explicit-file", "explicit-symlink", "automatic-file"],
)
def test_configure_repairs_zellij_from_pinned_platform_archive(
    tmp_path, monkeypatch: pytest.MonkeyPatch, create_only: bool, symlinked: bool
):
    archive_bytes = BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as archive:
        payload = b"fake-zellij"
        info = tarfile.TarInfo("zellij")
        info.size = len(payload)
        archive.addfile(info, BytesIO(payload))
    client = MagicMock()
    client.download_release.return_value = archive_bytes.getvalue()
    monkeypatch.setattr("workdash.config.platform.machine", lambda: "arm64")
    monkeypatch.setattr("workdash.config.platform.system", lambda: "Darwin")
    destination = tmp_path / "config" / "workdash" / "bin" / "zellij"
    destination.parent.mkdir(parents=True)
    target = destination
    if symlinked:
        target = tmp_path / "shared-zellij"
        destination.symlink_to(target)
    previous_bytes = b"previous-zellij"
    target.write_bytes(previous_bytes)
    target.chmod(0o640)

    with destination.open("rb") as previous_install:
        configure(
            destination.parent.parent / "config.json",
            input_fn=lambda prompt: "octocat" if prompt == "GitHub username: " else "",
            which_fn=_on_path("gh", "claude", "xdg-open", "open"),
            github_client=client,
            create_only=create_only,
        )

        # Replaced, not truncated in place: a running executable can be updated
        # and an open handle keeps the old bytes.
        assert previous_install.read() == previous_bytes
    assert not destination.is_symlink()
    assert destination.read_bytes() == payload
    if symlinked:
        # The link itself is replaced; its target is left untouched.
        assert target.read_bytes() == previous_bytes
        assert target.stat().st_mode & 0o777 == 0o640
        new_file = tmp_path / "new-file"
        new_file.touch()
        expected_mode = (new_file.stat().st_mode & 0o777) | 0o111
    else:
        expected_mode = 0o751
    assert destination.stat().st_mode & 0o777 == expected_mode
    assert client.download_release.call_args.args[0] == (
        f"https://github.com/zellij-org/zellij/releases/download/v{ZELLIJ_VERSION}/"
        "zellij-aarch64-apple-darwin.tar.gz"
    )


@pytest.mark.real_installer
@pytest.mark.parametrize("binary,on_path", [("zellij", "gh"), ("gh", "zellij")])
def test_automatic_setup_replaces_private_dependency_symlink(
    tmp_path, monkeypatch, binary, on_path
):
    destination = tmp_path / "bin" / binary
    destination.parent.mkdir()
    target = tmp_path / "shared-binary"
    target.write_bytes(b"previous binary")
    target.chmod(0o600)
    destination.symlink_to(target)
    if binary == "gh":
        # Zellij must already be satisfied so only the gh installation is attempted.
        zellij = tmp_path / "bin" / "zellij"
        zellij.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {ZELLIJ_VERSION}"\n')
        zellij.chmod(0o755)
    new_file = tmp_path / "new-file"
    new_file.touch()
    expected_mode = (new_file.stat().st_mode & 0o777) | 0o111

    payload = b"fresh binary"
    archive_bytes = BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as archive:
        info = tarfile.TarInfo(binary)
        info.size = len(payload)
        archive.addfile(info, BytesIO(payload))
    client = MagicMock()
    client.release_asset_url.return_value = "https://example.test/gh.tar.gz"
    client.download_release.return_value = archive_bytes.getvalue()
    monkeypatch.setattr("workdash.config.platform.machine", lambda: "x86_64")
    monkeypatch.setattr("workdash.config.platform.system", lambda: "Linux")

    configure(
        tmp_path / "config.json",
        input_fn=lambda prompt: "octocat" if prompt == "GitHub username: " else "",
        which_fn=_on_path(on_path, "claude", "xdg-open", "open"),
        github_client=client,
        create_only=True,
    )

    assert not destination.is_symlink()
    assert destination.read_bytes() == payload
    assert destination.stat().st_mode & 0o777 == expected_mode
    assert target.read_bytes() == b"previous binary"
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.fixture(params=["config", "bin"])
def symlinked_setup_directory(tmp_path, request):
    config_dir = tmp_path / "workdash"
    bin_dir = config_dir / "bin"
    linked_dir = config_dir if request.param == "config" else bin_dir
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    linked_dir.parent.mkdir(exist_ok=True)
    linked_dir.symlink_to(shared_dir, target_is_directory=True)
    bin_dir.mkdir(exist_ok=True)
    return config_dir / "config.json", linked_dir


@pytest.mark.real_installer
@pytest.mark.parametrize("binary,on_path", [("zellij", "gh"), ("gh", "zellij")])
def test_automatic_setup_refuses_symlinked_directory(
    symlinked_setup_directory, monkeypatch, binary, on_path
):
    config_path, linked_dir = symlinked_setup_directory
    original_target = linked_dir.readlink()
    bin_dir = config_path.parent / "bin"
    # The binary under test must need installation; the other must already be satisfied.
    zellij_content = (
        "existing zellij"
        if binary == "zellij"
        else f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {ZELLIJ_VERSION}"\n'
    )
    (bin_dir / "zellij").write_text(zellij_content)
    (bin_dir / "zellij").chmod(0o755)
    (bin_dir / "gh").write_text("existing gh")

    archive_bytes = BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as archive:
        payload = b"fake binary"
        info = tarfile.TarInfo(binary)
        info.size = len(payload)
        archive.addfile(info, BytesIO(payload))
    client = MagicMock()
    client.release_asset_url.return_value = "https://example.test/gh.tar.gz"
    client.download_release.return_value = archive_bytes.getvalue()
    monkeypatch.setattr("workdash.config.platform.machine", lambda: "x86_64")
    monkeypatch.setattr("workdash.config.platform.system", lambda: "Linux")
    with monkeypatch.context() as patch:
        patch.setattr(
            "workdash.config.tempfile.TemporaryDirectory",
            MagicMock(side_effect=AssertionError("Dependency staging must not start")),
        )
        with pytest.raises(RuntimeError, match="workdash --configure") as refusal:
            configure(
                config_path, which_fn=_on_path(on_path), github_client=client, create_only=True
            )

    assert f"symlinked directory {linked_dir}." in str(refusal.value)
    assert linked_dir.readlink() == original_target
    assert {file.name: file.read_text() for file in bin_dir.iterdir()} == {
        "zellij": zellij_content,
        "gh": "existing gh",
    }
    assert not config_path.exists()

    configure(
        config_path,
        input_fn=lambda prompt: "octocat" if prompt == "GitHub username: " else "",
        which_fn=_on_path(on_path, "claude", "xdg-open"),
        github_client=client,
    )

    assert linked_dir.readlink() == original_target
    assert (bin_dir / binary).read_bytes() == payload
    assert json.loads(config_path.read_text())["github_username"] == "octocat"


def test_automatic_setup_allows_symlinked_directory_when_dependencies_are_satisfied(
    symlinked_setup_directory,
):
    config_path, _ = symlinked_setup_directory
    bin_dir = config_path.parent / "bin"
    _fake_managed_zellij(config_path)
    client = MagicMock()

    configure(
        config_path,
        input_fn=lambda prompt: "octocat" if prompt == "GitHub username: " else "",
        which_fn=_on_path("gh", "claude", "xdg-open", "open"),
        github_client=client,
        create_only=True,
    )

    assert json.loads(config_path.read_text())["github_username"] == "octocat"
    assert [file.name for file in bin_dir.iterdir()] == ["zellij"]
    assert not client.mock_calls


@pytest.mark.real_installer
@pytest.mark.parametrize("binary,on_path", [("zellij", "gh"), ("gh", "zellij")])
def test_failed_automatic_installer_write_leaves_previous_install_usable(
    tmp_path, monkeypatch, binary, on_path
):
    destination = tmp_path / "bin" / binary
    destination.parent.mkdir()
    previous_bytes = b"previous complete binary"
    destination.write_bytes(previous_bytes)
    destination.chmod(0o755)
    if binary == "gh":
        # Zellij must already be satisfied so only the gh installation is attempted.
        zellij = tmp_path / "bin" / "zellij"
        zellij.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {ZELLIJ_VERSION}"\n')
        zellij.chmod(0o755)
    archive_bytes = BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as archive:
        payload = b"new complete binary"
        info = tarfile.TarInfo(binary)
        info.size = len(payload)
        archive.addfile(info, BytesIO(payload))
    client = MagicMock()
    client.release_asset_url.return_value = "https://example.test/gh.tar.gz"
    client.download_release.return_value = archive_bytes.getvalue()
    monkeypatch.setattr("workdash.config.platform.machine", lambda: "x86_64")
    monkeypatch.setattr("workdash.config.platform.system", lambda: "Linux")

    with monkeypatch.context() as patch:
        _fail_writes_after_first_byte(patch)
        with pytest.raises(OSError, match="simulated write failure"):
            configure(
                tmp_path / "config.json",
                which_fn=_on_path(on_path),
                github_client=client,
                create_only=True,
            )

    assert destination.read_bytes() == previous_bytes
    assert destination.stat().st_mode & 0o111 == 0o111
    expected_files = {destination.name}
    if binary == "gh":
        expected_files.add("zellij")
    assert {file.name for file in destination.parent.iterdir()} == expected_files


@pytest.mark.real_installer
@pytest.mark.parametrize("on_path", [True, False])
def test_dependencies_keep_existing_executables(tmp_path, monkeypatch, capsys, on_path):
    config_path = tmp_path / "settings" / "config.json"
    private_bin = config_path.parent / "bin"
    private_bin.mkdir(parents=True)
    config_path.write_text("not JSON")
    system_bin = tmp_path / "system-bin"
    system_bin.mkdir()
    for binary in ("zellij", "gh"):
        for directory in (system_bin, private_bin) if on_path else (private_bin,):
            executable = directory / binary
            version = ZELLIJ_VERSION if binary == "zellij" else "test"
            executable.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "{binary} {version}"\n')
            executable.chmod(0o755)
    monkeypatch.setattr(workdash, "CONFIG_PATH", config_path)
    monkeypatch.setenv("PATH", str(system_bin))
    monkeypatch.setenv("WORKDASH_HOST", "not an address")
    monkeypatch.setattr(urllib.request, "urlopen", MagicMock(side_effect=AssertionError))

    for _ in range(2):
        assert workdash.main(["--dependencies"]) == 0
        output = capsys.readouterr().out
        assert str(private_bin / "zellij") in output
        gh_location = system_bin if on_path else private_bin
        assert str(gh_location / "gh") in output
    assert config_path.read_text() == "not JSON"
    assert os.environ["PATH"] == str(system_bin)


@pytest.mark.real_installer
def test_dependencies_reports_download_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(workdash, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(urllib.request, "urlopen", MagicMock(side_effect=OSError("offline")))

    assert workdash.main(["--dependencies"]) == 1
    assert "Error: Failed to download" in capsys.readouterr().err
    assert not (tmp_path / "bin").exists()


@pytest.mark.parametrize("args", [["--configure"], ["list"], ["--host", "127.0.0.1"]])
def test_dependencies_rejects_other_modes(args, capsys):
    with pytest.raises(SystemExit) as exc:
        workdash.main(["--dependencies", *args])
    assert exc.value.code == 2
    assert "--dependencies cannot be combined" in capsys.readouterr().err


def test_dependencies_updates_outdated_managed_zellij(tmp_path, monkeypatch, capsys):
    """An outdated managed Zellij is replaced with the pinned release."""

    config_path = tmp_path / "settings" / "config.json"
    private_bin = config_path.parent / "bin"
    private_bin.mkdir(parents=True)
    config_path.write_text("not JSON")
    system_bin = tmp_path / "system-bin"
    system_bin.mkdir()
    gh = system_bin / "gh"
    gh.write_text('#!/bin/sh\n[ "$1" = --version ] && echo "gh test"\n')
    gh.chmod(0o755)
    # Managed zellij reports an older version than the pin.
    managed = private_bin / "zellij"
    managed.write_text('#!/bin/sh\n[ "$1" = --version ] && echo "zellij 0.45.1"\n')
    managed.chmod(0o755)
    monkeypatch.setattr(workdash, "CONFIG_PATH", config_path)
    monkeypatch.setenv("PATH", str(system_bin))

    install_calls: list[str] = []

    def fake_install() -> str:
        install_calls.append("install")
        managed.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {ZELLIJ_VERSION}"\n')
        managed.chmod(0o755)
        return str(managed)

    monkeypatch.setattr(
        config_module,
        "install_zellij_binary",
        lambda *args, **kwargs: fake_install(),
    )

    assert workdash.main(["--dependencies"]) == 0
    output = capsys.readouterr().out
    assert install_calls == ["install"]
    assert f"Installing Zellij {ZELLIJ_VERSION} from" in output
    assert f"Installed Zellij to: {managed}" in output

    # A second run sees the pinned version and skips the download.
    assert workdash.main(["--dependencies"]) == 0
    output = capsys.readouterr().out
    assert install_calls == ["install"]
    assert f"Detected local Zellij {ZELLIJ_VERSION}: {managed}" in output


def test_dependencies_keeps_newer_managed_zellij(tmp_path, monkeypatch, capsys):
    """A managed Zellij newer than the pin is satisfied, not downgraded."""

    config_path = tmp_path / "settings" / "config.json"
    private_bin = config_path.parent / "bin"
    private_bin.mkdir(parents=True)
    config_path.write_text("not JSON")
    system_bin = tmp_path / "system-bin"
    system_bin.mkdir()
    gh = system_bin / "gh"
    gh.write_text('#!/bin/sh\n[ "$1" = --version ] && echo "gh test"\n')
    gh.chmod(0o755)
    # Derived from the pin so a pin bump cannot turn this into an outdated case.
    pin = tuple(map(int, ZELLIJ_VERSION.split(".")))
    newer = f"{pin[0]}.{pin[1]}.{pin[2] + 1}"
    managed = private_bin / "zellij"
    managed.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {newer}"\n')
    managed.chmod(0o755)
    monkeypatch.setattr(workdash, "CONFIG_PATH", config_path)
    monkeypatch.setenv("PATH", str(system_bin))

    assert workdash.main(["--dependencies"]) == 0
    output = capsys.readouterr().out
    assert f"Detected local Zellij {newer}: {managed}" in output
    assert "Installing Zellij" not in output
    assert f"zellij {newer}" in managed.read_text()


def test_dependencies_installs_managed_zellij_even_when_path_has_one(tmp_path, monkeypatch, capsys):
    """A zellij on PATH does not satisfy the managed-binary check."""

    config_path = tmp_path / "settings" / "config.json"
    private_bin = config_path.parent / "bin"
    private_bin.mkdir(parents=True)
    config_path.write_text("not JSON")
    system_bin = tmp_path / "system-bin"
    system_bin.mkdir()
    for binary in ("zellij", "gh"):
        executable = system_bin / binary
        version = ZELLIJ_VERSION if binary == "zellij" else "test"
        executable.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "{binary} {version}"\n')
        executable.chmod(0o755)
    monkeypatch.setattr(workdash, "CONFIG_PATH", config_path)
    monkeypatch.setenv("PATH", str(system_bin))

    install_calls: list[str] = []

    def fake_install() -> str:
        install_calls.append("install")
        managed = private_bin / "zellij"
        managed.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "zellij {ZELLIJ_VERSION}"\n')
        managed.chmod(0o755)
        return str(managed)

    monkeypatch.setattr(
        config_module,
        "install_zellij_binary",
        lambda *args, **kwargs: fake_install(),
    )

    assert workdash.main(["--dependencies"]) == 0
    output = capsys.readouterr().out
    assert install_calls == ["install"]
    assert f"Installed Zellij to: {private_bin / 'zellij'}" in output


def test_zellij_binary_version_parses_release_output(tmp_path):
    from workdash.config import _zellij_binary_version

    binary = tmp_path / "zellij"
    binary.write_text('#!/bin/sh\n[ "$1" = --version ] && echo "zellij 0.46.1"\n')
    binary.chmod(0o755)
    assert _zellij_binary_version(binary) == (0, 46, 1)

    binary.write_text('#!/bin/sh\necho "not a version"\n')
    binary.chmod(0o755)
    assert _zellij_binary_version(binary) is None

    assert _zellij_binary_version(tmp_path / "missing") is None


@pytest.mark.real_installer
def test_install_zellij_binary_uses_socket_timeout(tmp_path, monkeypatch):
    url = (
        f"https://github.com/zellij-org/zellij/releases/download/v{ZELLIJ_VERSION}/"
        "zellij-x86_64-unknown-linux-musl.tar.gz"
    )
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    response = MagicMock()
    response.__enter__.return_value.read.side_effect = TimeoutError("timed out")
    open_request = MagicMock(return_value=response)
    monkeypatch.setattr(urllib.request, "urlopen", open_request)
    monkeypatch.setattr("workdash.config.platform.machine", lambda: "x86_64")
    monkeypatch.setattr("workdash.config.platform.system", lambda: "Linux")

    with pytest.raises(RuntimeError, match="Failed to download .*zellij-.*: timed out"):
        config_module.install_zellij_binary(tmp_path / "zellij")

    open_request.assert_called_once_with(url, timeout=30)


@pytest.mark.real_installer
def test_install_gh_binary_downloads_latest_platform_archive(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    release_payload = json.dumps(
        {
            "assets": [
                {
                    "name": "gh_2.90.0_macOS_arm64.zip",
                    "browser_download_url": "https://example.test/gh_2.90.0_macOS_arm64.zip",
                }
            ]
        }
    ).encode("utf-8")
    archive_bytes = BytesIO()
    with zipfile.ZipFile(archive_bytes, mode="w") as archive:
        archive.writestr("gh_2.90.0_macOS_arm64/bin/gh", b"fake-gh")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    open_request = MagicMock(
        side_effect=[BytesIO(release_payload), BytesIO(archive_bytes.getvalue())]
    )
    monkeypatch.setattr(urllib.request, "urlopen", open_request)
    monkeypatch.setattr("workdash.config.platform.machine", lambda: "arm64")
    monkeypatch.setattr("workdash.config.platform.system", lambda: "Darwin")
    destination = tmp_path / "config" / "workdash" / "bin" / "gh"

    installed = config_module.install_gh_binary(destination)

    assert installed == str(destination)
    assert destination.read_bytes() == b"fake-gh"
    assert destination.stat().st_mode & 0o111
    assert open_request.call_args_list == [
        call("https://api.github.com/repos/cli/cli/releases/latest", timeout=30),
        call("https://example.test/gh_2.90.0_macOS_arm64.zip", timeout=30),
    ]


@pytest.mark.parametrize("value", ["127.0.0.2@127.0.0.4", None, 42])
def test_configure_rejects_non_list_listeners_without_changing_file(tmp_path, value):
    path = tmp_path / "config.json"
    original = json.dumps({"listens": value})
    path.write_text(original)

    with pytest.raises(WorkdashConfigValidationError, match="listens.*list"):
        configure(path)

    assert path.read_text() == original


def test_listeners_survive_config_round_trip(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"listens": ["10.0.0.50@10.0.0.0/24"]}))
    config = load_config(path)
    assert config.listens == ("10.0.0.50@10.0.0.0/24",)
    save_config(config, path)
    assert json.loads(path.read_text())["listens"] == ["10.0.0.50@10.0.0.0/24"]


def test_configure_explains_agent_sections_before_prompting(tmp_path, capsys):
    input_fn, prompts = _scripted_input("", "", "", "", "octocat", "", "")

    def reply(prompt):
        print(prompt)
        return input_fn(prompt)

    path = tmp_path / "config.json"
    configure(path, input_fn=reply, which_fn=_on_path("zellij", "gh", "xdg-open", "claude", "pi"))

    output = capsys.readouterr().out
    analyze = output.index("Agents for analyze (at most 9)")
    code = output.index("Agents for code (at most 9)")
    assert output.index("task prompt appended as its last argument") < analyze < code
    for title, purpose, section in (
        ("Agents for analyze", "print the analysis", output[analyze:code]),
        ("Agents for code", "interactive coding session", output[code:]),
    ):
        assert purpose in section.splitlines()[0] and "e.g." in section.splitlines()[0]
        assert "  claude:" in section and "  pi:" in section
        assert sum(prompt.startswith(title) for prompt in prompts) == 1
    assert output.index(f"edit 'agents' in {path}") < output.index("GitHub username:")


def test_automatic_setup_retries_invalid_github_username(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.json"
    input_fn, prompts = _scripted_input("", "", "", "", "@octocat", "Octo-Cat", "", "")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(launcher, "_WORKDASH_LOCAL_BIN", tmp_path / "bin")
    monkeypatch.setattr(workdash, "CONFIG_PATH", path)
    monkeypatch.setattr(
        workdash,
        "configure",
        partial(
            configure,
            path,
            input_fn=input_fn,
            which_fn=_on_path("zellij", "gh", "xdg-open", "claude"),
        ),
    )
    assert workdash.main([]) == 0

    saved = load_config(path).require_valid()
    assert saved.github_username == "Octo-Cat"
    assert saved.repositories == ("octo-cat/*",)
    assert saved.workdir == "~/wrk"
    assert prompts.count("GitHub username: ") == 2
    output = capsys.readouterr().out
    assert "Enter a GitHub username of 1–39 characters" in output
    assert "Repositories set to: octo-cat/*" in output


@pytest.mark.parametrize(
    ("username", "selector", "argv"),
    [
        ("Octocat", "octocat/*", ["--configure"]),
        ("Amol-", "amol-/*", []),
        ("john--doe", "john--doe/*", ["--configure"]),
    ],
)
def test_configure_preserves_login_spelling_and_announces_default_selector(
    tmp_path, monkeypatch, capsys, username, selector, argv
):
    path = tmp_path / "config.json"
    input_fn, prompts = _scripted_input("", "", "", "", username, "", "")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(launcher, "_WORKDASH_LOCAL_BIN", tmp_path / "bin")
    monkeypatch.setattr(workdash, "CONFIG_PATH", path)
    monkeypatch.setattr(
        workdash,
        "configure",
        partial(
            configure,
            path,
            input_fn=input_fn,
            which_fn=_on_path("zellij", "gh", "xdg-open", "claude"),
        ),
    )
    assert workdash.main(argv) == 0

    saved = load_config(path).require_valid()
    assert saved.github_username == username
    assert saved.repositories == (selector,)
    assert saved.todo_repository == f"{username}/todos"
    assert f"Todo repository [{username}/todos]: " in prompts
    assert f"Repositories set to: {selector}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("username", "selector", "argv"),
    [("mona-cat_octo", "octo-org/*", []), ("Mona-Cat_Octo", "octo-org/projects", ["--configure"])],
)
def test_configure_retries_both_repository_answers_for_managed_login(
    tmp_path, monkeypatch, capsys, username, selector, argv
):
    path = tmp_path / "config.json"
    input_fn, prompts = _scripted_input(
        "",
        "",
        "",
        "",
        username,
        "",
        "",
        "mona-cat_octo/*",
        selector,
        "",
        "octo-org/*",
        "octo-org/tasks",
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(launcher, "_WORKDASH_LOCAL_BIN", tmp_path / "bin")
    monkeypatch.setattr(workdash, "CONFIG_PATH", path)
    monkeypatch.setattr(
        workdash,
        "configure",
        partial(
            configure,
            path,
            input_fn=input_fn,
            which_fn=_on_path("zellij", "gh", "xdg-open", "claude"),
        ),
    )
    assert workdash.main(argv) == 0

    saved = load_config(path).require_valid()
    assert saved.github_username == username
    assert saved.repositories == (selector,)
    assert saved.todo_repository == "octo-org/tasks"
    assert prompts.count("GitHub username: ") == 1
    assert prompts.count("Repository selector (owner/repo or owner/*): ") == 3
    assert [prompt for prompt in prompts if prompt.startswith("Todo repository")] == [
        "Todo repository (owner/repo required): "
    ] * 3
    output = capsys.readouterr().out
    assert "Enter a repository selector in owner/repo or owner/* form." in output
    assert "Enter a todo repository in owner/repo form." in output


# -- Editors -----------------------------------------------------------------


def test_editors_round_trip_through_save_and_load(tmp_path):
    from workdash.editors import EditorConfig

    config_path = tmp_path / "config.json"
    editors = {
        "code": EditorConfig(command="code --new-window {worktree}", needs_pane=False),
        "vim": EditorConfig(command="vim {worktree}", needs_pane=True),
    }
    save_config(WorkdashConfig(editors=editors), config_path)

    written = json.loads(config_path.read_text(encoding="utf-8"))
    assert written["editors"] == {
        "code": {"command": "code --new-window {worktree}", "needs_pane": False},
        "vim": {"command": "vim {worktree}", "needs_pane": True},
    }
    assert load_config(config_path).editors == editors


def test_load_config_ignores_non_dict_editor_entries(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"editors": {"vim": "vim {worktree}", "code": 42}}))

    assert load_config(config_path).editors == {}


@pytest.mark.parametrize("name", ["branchdiff"])
def test_require_valid_rejects_reserved_editor_names(name: str):
    from workdash.editors import EditorConfig

    config = WorkdashConfig(
        conversational_agent="claude",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
        agents={"claude": AgentConfig(launch="claude")},
        editors={name: EditorConfig(command="tool {worktree}")},
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    with pytest.raises(WorkdashConfigValidationError, match=f"editors.{name}: reserved name"):
        config.require_valid()


def test_require_valid_rejects_malformed_editor_entries():
    from workdash.editors import EditorConfig

    config = WorkdashConfig(
        conversational_agent="claude",
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
        agents={"claude": AgentConfig(launch="claude")},
        editors={
            "blank": EditorConfig(command="   "),
            "unquoted": EditorConfig(command='vim "{worktree}'),
            "badflag": EditorConfig(command="vim {worktree}", needs_pane="yes"),
        },
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        config.require_valid()
    message = str(error.value)
    assert "editors.blank: command: expected a non-empty string" in message
    assert "editors.unquoted: command:" in message
    assert "editors.badflag: needs_pane: expected a boolean" in message


def test_tui_edit_choices_lists_configured_editors_then_branchdiff():
    from workdash.editors import BRANCHDIFF_EDITOR, EditorConfig

    config = WorkdashConfig(
        editors={
            "code": EditorConfig(command="code --new-window {worktree}"),
            "vim": EditorConfig(command="vim {worktree}", needs_pane=True),
        }
    )

    assert [(choice.key, choice.name) for choice in config.tui_edit_choices()] == [
        ("1", "code"),
        ("2", "vim"),
        ("3", BRANCHDIFF_EDITOR),
    ]
    assert config.configured_editors() == ["code", "vim"]


def test_editor_command_tokens_render_the_worktree_template():
    from workdash.editors import EditorConfig

    config = WorkdashConfig(editors={"code": EditorConfig(command="code --new-window {worktree}")})

    assert config.editor_command_tokens("code", "/tmp/plain") == [
        "code",
        "--new-window",
        "/tmp/plain",
    ]
    assert config.editor_command_tokens("code", "/tmp/with space") == [
        "code",
        "--new-window",
        "/tmp/with space",
    ]
    with pytest.raises(ValueError, match="Unsupported editor: 'ghost'"):
        config.editor_command_tokens("ghost", "/tmp/plain")


def test_autodetect_editors_finds_code_and_vim_defaults():
    from workdash.editors import autodetect_editors

    detected = autodetect_editors(_on_path("code", "vim"))
    assert detected == {
        "code": ("code --new-window {worktree}", False),
        "vim": ("vim {worktree}", True),
    }
    assert autodetect_editors(_on_path("code")) == {"code": ("code --new-window {worktree}", False)}
    assert autodetect_editors(_on_path()) == {}


def test_configure_detects_editors_and_asks_which_need_a_pane(tmp_path, capsys):
    from workdash.editors import EditorConfig

    config_path = tmp_path / "config.json"
    # open command, viewer terminal, no more analyze agents, no more code agents,
    # code editor pane (default n), vim editor pane (default y), username, workdir, todo
    input_fn, prompts = _scripted_input("", "", "", "", "n", "", "octocat", "~/projects", "")

    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "xdg-open", "claude", "code", "vim"),
    )

    assert config.editors == {
        "code": EditorConfig(command="code --new-window {worktree}", needs_pane=False),
        "vim": EditorConfig(command="vim {worktree}", needs_pane=True),
    }
    assert any(
        prompt.startswith("Does the code editor require its own Zellij pane? [y/N]")
        for prompt in prompts
    )
    assert any(
        prompt.startswith("Does the vim editor require its own Zellij pane? [Y/n]")
        for prompt in prompts
    )
    output = capsys.readouterr().out
    assert f"To add or edit editors later, edit 'editors' in {config_path}." in output


def test_configure_preserves_existing_editors_on_rerun(tmp_path, capsys):
    from workdash.editors import EditorConfig

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "github_username": "octocat",
                "open": "xdg-open",
                "open_needs_pane": False,
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {"claude": {"analyze": "claude -p", "launch": "claude"}},
                "editors": {"emacs": {"command": "emacs {worktree}", "needs_pane": True}},
                "repositories": ["owner/repo"],
                "workdir": "~/src",
                "todo_repository": "octocat/todos",
            }
        ),
        encoding="utf-8",
    )
    input_fn, prompts = _scripted_input()

    config = configure(
        config_path,
        input_fn=input_fn,
        which_fn=_on_path("zellij", "gh", "xdg-open", "claude", "code", "vim"),
    )

    assert config.editors == {"emacs": EditorConfig(command="emacs {worktree}", needs_pane=True)}
    assert not any("Zellij pane" in prompt for prompt in prompts)
    assert "Detected 'code'" not in capsys.readouterr().out


def test_save_and_load_pins_preserve_the_other_settings(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"github_username": "octocat", "pins": ["issue:owner/repo#1"]}),
        encoding="utf-8",
    )

    assert load_pins(config_path) == ["issue:owner/repo#1"]

    save_pins(["pr:owner/repo#2"], config_path)

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    assert raw["pins"] == ["pr:owner/repo#2"]
    assert raw["github_username"] == "octocat"
    assert load_config(config_path).pins == ("pr:owner/repo#2",)


def test_load_pins_defaults_to_empty(tmp_path):
    assert load_pins(tmp_path / "missing.json") == []
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    assert load_pins(config_path) == []


def test_save_config_round_trips_pins(tmp_path):
    config_path = tmp_path / "config.json"
    save_config(WorkdashConfig(pins=("issue:owner/repo#1",)), config_path)

    assert json.loads(config_path.read_text(encoding="utf-8"))["pins"] == ["issue:owner/repo#1"]
    assert load_config(config_path).pins == ("issue:owner/repo#1",)
