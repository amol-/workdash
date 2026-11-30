"""Editor configuration: custom editors launched from the edit menu.

Editors live under ``editors`` in ``~/.config/workdash/config.json`` as
``{name: {"command": template, "needs_pane": bool}}``. The command template
uses ``{worktree}`` as the placeholder for the work item's worktree path.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from dataclasses import dataclass

# The built-in branchdiff entry of the edit menu; also reserved so a
# user-configured editor cannot shadow it.
BRANCHDIFF_EDITOR = "branchdiff"
RESERVED_EDITOR_NAMES = frozenset({BRANCHDIFF_EDITOR})
# The edit menu numbers entries with single keys and branchdiff always keeps the
# last one, so at most this many configured editors are listed.
MAX_EDITORS = 8

# Editors the wizard detects on PATH, in detection order, with their command
# template and whether they need a Zellij pane by default (GUI vs terminal).
DETECTABLE_EDITORS: dict[str, tuple[str, bool]] = {
    "code": ("code --new-window {worktree}", False),
    "vim": ("vim {worktree}", True),
}


@dataclass(frozen=True)
class EditorConfig:
    """Per-editor command configuration."""

    command: str = ""
    needs_pane: bool = False


@dataclass(frozen=True)
class EditorChoice:
    """An edit menu entry the user can choose."""

    key: str
    name: str
    label: str


def parse_editors(raw: object) -> dict[str, EditorConfig]:
    """Parse the raw ``editors`` JSON value; non-dict entries are dropped."""
    if not isinstance(raw, dict):
        return {}
    return {
        name: EditorConfig(
            command=entry.get("command", ""),
            needs_pane=entry.get("needs_pane", False),
        )
        for name, entry in raw.items()
        if isinstance(entry, dict)
    }


def editors_to_json(editors: dict[str, EditorConfig]) -> dict[str, dict[str, object]]:
    return {
        name: {"command": editor.command, "needs_pane": editor.needs_pane}
        for name, editor in editors.items()
    }


def command_problem(command: object) -> str | None:
    """Why *command* is not a usable shell command template, or ``None``."""
    if not isinstance(command, str) or not command.strip():
        return "expected a non-empty string"
    try:
        tokens = shlex.split(command)
    except ValueError as error:
        return str(error)
    if any(not token.strip() for token in tokens):
        return "contains a blank shell token"
    return None


def editor_problem(editor: EditorConfig) -> str | None:
    problem = command_problem(editor.command)
    if problem is not None:
        return f"command: {problem}"
    if not isinstance(editor.needs_pane, bool):
        return "needs_pane: expected a boolean"
    return None


def configured_editor_names(editors: dict[str, EditorConfig]) -> list[str]:
    return [name for name, editor in editors.items() if command_problem(editor.command) is None]


def autodetect_editors(which_fn: Callable[[str], str | None]) -> dict[str, tuple[str, bool]]:
    """Detect supported editors on PATH as ``name -> (command, default needs_pane)``."""
    return {
        name: (command, needs_pane)
        for name, (command, needs_pane) in DETECTABLE_EDITORS.items()
        if which_fn(name)
    }


def render_editor_command(template: str, worktree: str) -> list[str]:
    """Render a command template into argv, substituting ``{worktree}``.

    The template is split before substitution so quoting inside the template
    (e.g. ``"{worktree}"``) is honored by the split and the raw path lands in
    argv as a single element even when it contains spaces.
    """
    problem = command_problem(template)
    if problem is not None:
        raise ValueError(f"Invalid editor command: {problem}")
    return [token.replace("{worktree}", worktree) for token in shlex.split(template)]


def tui_edit_choices(editors: dict[str, EditorConfig]) -> list[EditorChoice]:
    """Numbered edit menu entries: configured editors, then the built-in branchdiff.

    Configured editors are capped at :data:`MAX_EDITORS` so branchdiff always
    keeps a single-character key.
    """
    names = configured_editor_names(editors)[:MAX_EDITORS]
    choices = [EditorChoice(str(index), name, name) for index, name in enumerate(names, start=1)]
    choices.append(EditorChoice(str(len(choices) + 1), BRANCHDIFF_EDITOR, BRANCHDIFF_EDITOR))
    return choices
