"""Unit tests for the editors configuration module."""

from dataclasses import replace

import pytest

from workdash.config import AgentConfig, WorkdashConfig, WorkdashConfigValidationError
from workdash.editors import (
    BRANCHDIFF_EDITOR,
    MAX_EDITORS,
    EditorConfig,
    render_editor_command,
    tui_edit_choices,
)


def _editors(count: int) -> dict[str, EditorConfig]:
    return {f"editor{n}": EditorConfig(command=f"editor{n} {{worktree}}") for n in range(count)}


def test_tui_edit_choices_keeps_branchdiff_on_a_single_character_key_with_many_editors():
    choices = tui_edit_choices(_editors(MAX_EDITORS + 3))

    assert [choice.name for choice in choices] == [
        *(f"editor{n}" for n in range(MAX_EDITORS)),
        BRANCHDIFF_EDITOR,
    ]
    assert all(len(choice.key) == 1 for choice in choices)
    assert choices[-1].key == str(MAX_EDITORS + 1)


def test_tui_edit_choices_lists_branchdiff_after_configured_editors():
    choices = tui_edit_choices({"code": EditorConfig(command="code --new-window {worktree}")})

    assert [(choice.key, choice.name) for choice in choices] == [
        ("1", "code"),
        ("2", BRANCHDIFF_EDITOR),
    ]


def test_require_valid_rejects_more_than_max_editors():
    config = WorkdashConfig(
        github_username="octocat",
        open_command="xdg-open",
        analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
        agents={"claude": AgentConfig(launch="claude")},
        conversational_agent="claude",
        editors=_editors(MAX_EDITORS + 1),
        repositories=("owner/repo",),
        workdir="~/src",
        todo_repository="octocat/todos",
    )

    with pytest.raises(WorkdashConfigValidationError, match="at most 8 editors"):
        config.require_valid()

    replace(config, editors=_editors(MAX_EDITORS)).require_valid()


def test_render_editor_command_quotes_the_worktree_path():
    assert render_editor_command("vim {worktree}", "/tmp/with space") == [
        "vim",
        "/tmp/with space",
    ]
    with pytest.raises(ValueError, match="Invalid editor command"):
        render_editor_command('vim "{worktree}', "/tmp/plain")


def test_render_editor_command_honors_quoting_inside_the_template():
    worktree = "/tmp/with space"
    for template in ('code --new-window "{worktree}"', "code --new-window '{worktree}'"):
        assert render_editor_command(template, worktree) == ["code", "--new-window", worktree]
    assert render_editor_command("vim {worktree}/src", worktree) == ["vim", f"{worktree}/src"]
