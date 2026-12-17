"""Standalone CLI command for viewing branch diffs.

This module provides the `workdash branchdiff` CLI command that displays a
side-by-side diff viewer for the current git repository. It compares the current
branch against the repository default branch (or a specified target) and shows
committed, working-tree, and untracked changes.

The command is spawned by workdash's TUI when the user presses 'd'.
Workdash only needs to ensure the worktree exists and spawn this command.

Uses textual-diff-view for the actual side-by-side diff rendering.
"""

from __future__ import annotations

import asyncio
import difflib
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from functools import partial
from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.color import Color
from textual.containers import Container, Horizontal
from textual.content import Content
from textual.screen import ModalScreen, Screen
from textual.style import Style
from textual.widgets import DataTable, Footer, Static, TextArea
from textual.worker import WorkerCancelled
from textual_diff_view import DiffView
from textual_diff_view._diff_view import LineAnnotations

from . import launcher
from .branchinfo import BranchContext
from .git import GitHelper
from .github_client import GitHubClient
from .models import ci_status_symbol

_SCROLL_DIFF_BINDING_GROUP = Binding.Group("Scroll diff", compact=True)
_FILE_BINDING_GROUP = Binding.Group("Prev/Next file", compact=True)
_LINE_BINDING_GROUP = Binding.Group("Insert/Edit/Delete line", compact=True)


class WorkdashDiffView(DiffView):
    """DiffView with stronger added/removed line highlighting."""

    @property
    def grouped_opcodes(self) -> list[list[tuple[str, int, int, int, int]]]:
        if self._grouped_opcodes is None:
            text_lines_a = self.code_original.splitlines()
            text_lines_b = self.code_modified.splitlines()
            sequence_matcher = difflib.SequenceMatcher(
                lambda character: character in {" ", "\t"},
                text_lines_a,
                text_lines_b,
                autojunk=True,
            )
            self._grouped_opcodes = list(sequence_matcher.get_grouped_opcodes(12))

        return self._grouped_opcodes

    def _update_styles(self) -> None:
        super()._update_styles()
        self._line_styles["+"] = Style.parse("white on #143f24")
        self._line_styles["-"] = Style.parse("white on #680000")
        self._annotation_styles["+"] = Style(
            foreground=Color.parse("#7ee787"),
            bold=True,
        )
        self._annotation_styles["-"] = Style(
            foreground=Color.parse("#ff7b72"),
            bold=True,
        )

    @property
    def working_tree_lines(self) -> list[int]:
        return [
            line
            for group in self.grouped_opcodes
            for _, _, _, start, end in group
            for line in range(start + 1, end + 1)
        ]

    def working_tree_rows(self) -> dict[int, int]:
        """Map working-tree line numbers to rows relative to the viewport."""
        top = self.scrollable_content_region.y
        return {
            line: gutter.region.y - top + index
            for gutter, lines in self._working_tree_gutters()
            for index, line in enumerate(lines)
            if line is not None
        }

    def mark_line(self, selected: int, *, screen_row: int | None = None) -> None:
        y = self._paint_selection(selected)
        viewport = self.scrollable_content_region
        if y is None or viewport.height <= 0:
            return
        row = y - viewport.y
        target = max(0, min(row if screen_row is None else screen_row, viewport.height - 1))
        if row != target:
            self.scroll_to(
                y=self.scroll_offset.y + row - target,
                animate=False,
                force=True,
                immediate=screen_row is not None,
            )

    def page_down(self, selected: int | None) -> int | None:
        height = self.scrollable_content_region.height
        scroll_y = self.scroll_offset.y
        next_y = min(scroll_y + height, self.max_scroll_y)
        if next_y <= scroll_y:
            return selected

        advance = next_y - scroll_y
        rows = self.working_tree_rows()
        preferred_row = advance + max(0, min(rows.get(selected or 0, 0), height - 1))
        selected = min(
            (line for line, row in rows.items() if advance <= row < advance + height),
            key=lambda line: abs(rows[line] - preferred_row),
            default=None,
        )
        self._paint_selection(selected)
        self.scroll_to(y=next_y, animate=False, force=True)
        return selected

    @property
    def code_scroll_x(self) -> float:
        return max((widget.scroll_x for widget in self.query("DiffScrollContainer")), default=0)

    def scroll_code_to(self, x: float, *, immediate: bool = False) -> None:
        for container in self.query("DiffScrollContainer"):
            container.scroll_to(x=x, animate=False, force=True, immediate=immediate)

    def _paint_selection(self, selected: int | None) -> int | None:
        y = None
        for gutter, lines in self._working_tree_gutters():
            for index, line in enumerate(lines):
                if line is None:
                    continue
                marker = "▶" if line == selected else "▎"
                gutter.numbers[index] = Content(marker) + gutter.numbers[index][1:]
                if line == selected:
                    y = gutter.region.y + index
            gutter.refresh()
        return y

    def _working_tree_gutters(self) -> Iterator[tuple[LineAnnotations, list[int | None]]]:
        # DiffView exposes no line-selection API; its split gutters follow each diff group.
        gutters = list(self.query(LineAnnotations))[2::4]
        for group, gutter in zip(self.grouped_opcodes, gutters, strict=False):
            lines: list[int | None] = []
            for _, i1, i2, j1, j2 in group:
                lines.extend(range(j1 + 1, j2 + 1))
                lines.extend([None] * max(i2 - i1 - (j2 - j1), 0))
            yield gutter, lines


class InsertTextScreen(ModalScreen[str | None]):
    """Compose text to insert above or replace the selected line."""

    DEFAULT_CSS = """
    InsertTextScreen { align: center middle; }
    #insert-dialog { width: 80%; height: 50%; }
    #insert-editor { height: 1fr; border: solid $accent; }
    """
    BINDINGS = [
        Binding("shift+enter", "submit", "Save", priority=True),
        Binding("ctrl+s", "submit", "Save", priority=True),
        Binding("enter", "newline", show=False, priority=True),
        Binding("escape", "cancel", "Cancel", priority=True),
    ]

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self._text = text

    def compose(self) -> ComposeResult:
        with Container(id="insert-dialog"):
            yield Static("Ctrl+S or Shift+Enter: save, Escape: cancel")
            editor = TextArea(self._text, id="insert-editor", tab_behavior="indent")
            editor.indent_type = "tabs"
            yield editor

    def on_mount(self) -> None:
        editor = self.query_one(TextArea)
        end = editor.document.end
        editor.selection = (end, end)

    def action_newline(self) -> None:
        editor = self.query_one(TextArea)
        start, end = sorted(editor.selection)
        line = editor.document.get_line(start[0])[: start[1]]
        indentation = line[: len(line) - len(line.lstrip(" \t"))]
        editor.replace("\n" + indentation, start, end, maintain_selection_offset=False)

    def action_submit(self) -> None:
        self.dismiss(self.query_one(TextArea).text)

    def action_cancel(self) -> None:
        self.dismiss(None)


class FileListTable(DataTable):
    """File list table that keeps long path scroll while changing rows."""

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # The diff owns the arrows, including their order in the footer.
        if action in {"cursor_up", "cursor_down", "cursor_left", "cursor_right"}:
            return False
        return super().check_action(action, parameters)

    def _scroll_cursor_into_view(self, animate: bool = False) -> None:
        scroll_x = self.scroll_x
        super()._scroll_cursor_into_view(animate=False)
        self.scroll_x = scroll_x
        self.call_after_refresh(setattr, self, "scroll_x", scroll_x)


class BranchDiffScreen(Screen[None], inherit_bindings=False):
    """Textual screen for displaying branch diff with file navigation.

    Two-panel layout:
    - Left: List of changed files
    - Right: textual-diff-view.DiffView showing side-by-side diff
    """

    DEFAULT_CSS = """
    #branch-header {
        height: 2;
        padding: 0 1;
    }

    #diff-layout {
        width: 1fr;
        height: 1fr;
    }

    #file-list {
        width: 1fr;
        height: 1fr;
    }

    #diff-pane {
        width: 4fr;
        height: 1fr;
        overflow-y: auto;
    }

    #diff-view {
        width: 1fr;
        height: 1fr;
    }
    """

    # Textual's inherited Copy binding would retain its earlier footer position.
    BINDINGS = [
        Binding(
            "up",
            "previous_line",
            "Scroll diff",
            key_display="↑",
            priority=True,
            group=_SCROLL_DIFF_BINDING_GROUP,
        ),
        Binding(
            "down",
            "next_line",
            "Scroll diff",
            key_display="↓",
            priority=True,
            group=_SCROLL_DIFF_BINDING_GROUP,
        ),
        Binding(
            "left",
            "scroll_diff_left",
            "Scroll diff",
            key_display="←",
            priority=True,
            group=_SCROLL_DIFF_BINDING_GROUP,
        ),
        Binding(
            "right",
            "scroll_diff_right",
            "Scroll diff",
            key_display="→",
            priority=True,
            group=_SCROLL_DIFF_BINDING_GROUP,
        ),
        Binding(
            "space",
            "scroll_diff_page_down",
            "Scroll diff",
            key_display="/space",
            priority=True,
            group=_SCROLL_DIFF_BINDING_GROUP,
        ),
        Binding("j", "previous_file", "Previous file", group=_FILE_BINDING_GROUP),
        Binding("k", "next_file", "Next file", key_display="/k", group=_FILE_BINDING_GROUP),
        Binding("ctrl+c", "screen.copy_text", "Copy selected text"),
        Binding("super+c", "screen.copy_text", "Copy selected text", show=False),
        *(binding for binding in Screen.BINDINGS if binding.action != "screen.copy_text"),
        Binding("i", "write_line", "Insert above line", group=_LINE_BINDING_GROUP),
        Binding("e", "write_line(True)", "Edit line", key_display="/e", group=_LINE_BINDING_GROUP),
        Binding("d", "delete_line", "Delete line", key_display="/d", group=_LINE_BINDING_GROUP),
        ("r", "refresh_diff", "Refresh"),
        ("q", "quit", "Close"),
        ("enter", "view_file", "View file"),
    ]

    def __init__(
        self,
        files: list[str],
        repo_path: Path,
        base_branch: str,
        git: GitHelper | None = None,
        github_client: GitHubClient | None = None,
        *,
        pull_request_ref: tuple[str, int] | None = None,
    ) -> None:
        super().__init__()
        self._files = files
        self._repo_path = repo_path
        self._base_branch = base_branch
        self._git = git if git is not None else GitHelper()
        self._github_client = github_client
        self._pull_request_ref = pull_request_ref
        self._branch_context: BranchContext | None = None
        self._context_worker = None
        self._selected_index = 0
        self._selected_line: int | None = 1
        self._refreshing = False
        self._cache: dict[str, tuple[str, str]] = {}
        self._replace_diff_view_lock = asyncio.Lock()

    def compose(self) -> ComposeResult:
        yield Static(id="branch-header")
        with Horizontal(id="diff-layout"):
            yield FileListTable(id="file-list")
            with Container(id="diff-pane"):
                yield self._make_diff_view(0)
        yield Footer()

    def on_mount(self) -> None:
        file_list = self.query_one("#file-list", DataTable)
        file_list.add_column("Changed Files", key="filename")
        for filepath in self._files:
            file_list.add_row(filepath)
        file_list.focus()
        if self._files:
            file_list.move_cursor(row=0)
        self._start_context_worker()
        self.call_after_refresh(self._initial_line)

    async def action_next_file(self) -> None:
        file_list = self.query_one("#file-list", DataTable)
        if file_list.cursor_row is not None and file_list.cursor_row < len(self._files) - 1:
            next_row = file_list.cursor_row + 1
            scroll_x = file_list.scroll_x
            file_list.move_cursor(row=next_row)
            self._restore_file_list_scroll_x(file_list, scroll_x)
            await self._select_file(next_row)

    async def action_previous_file(self) -> None:
        file_list = self.query_one("#file-list", DataTable)
        if file_list.cursor_row is not None and file_list.cursor_row > 0:
            previous_row = file_list.cursor_row - 1
            scroll_x = file_list.scroll_x
            file_list.move_cursor(row=previous_row)
            self._restore_file_list_scroll_x(file_list, scroll_x)
            await self._select_file(previous_row)

    async def action_view_file(self) -> None:
        file_list = self.query_one("#file-list", DataTable)
        if file_list.cursor_row is not None:
            await self._select_file(file_list.cursor_row)

    def action_next_line(self) -> None:
        self._move_line(1)

    def action_previous_line(self) -> None:
        self._move_line(-1)

    def action_write_line(self, replace: bool = False) -> None:
        if not self._files or self._selected_line is None:
            return
        filepath = self._files[self._selected_index]
        path = self._repo_path / filepath
        if path.is_symlink():
            operation = "edit" if replace else "insert into"
            self.notify(f"Cannot {operation} a symlink", severity="error")
            return
        if not path.is_file():
            self.notify("The selected file is not in the working tree", severity="error")
            return
        text = ""
        if replace:
            displayed = self._get_file_diff_cached(filepath)[1].splitlines()
            if not 1 <= self._selected_line <= len(displayed):
                return
            text = displayed[self._selected_line - 1].lstrip(" \t")
        self.app.push_screen(InsertTextScreen(text), partial(self._write_line, replace=replace))

    def action_scroll_diff_right(self) -> None:
        self._scroll_diff_horizontally(1)

    def action_scroll_diff_left(self) -> None:
        self._scroll_diff_horizontally(-1)

    def action_scroll_diff_page_down(self) -> None:
        if (diff_view := self._diff_view()) is not None:
            self._selected_line = diff_view.page_down(self._selected_line)

    async def action_refresh_diff(self, *, edit_position: tuple[int, float] | None = None) -> None:
        previous_file = self._files[self._selected_index] if self._files else None
        previous_line = self._selected_line
        # Rebuilding the file list fires row-highlight events; ignore them so
        # they cannot reset the selected file/line mid-refresh.
        self._refreshing = True
        try:
            # Cancel only the latest lookup; older ones may still be reaping gh.
            if self._context_worker is not None and not self._context_worker.is_finished:
                self._context_worker.cancel()
            context = await self._read_branch_context()
            self._files = self._git.get_changed_files(self._base_branch, self._repo_path)
            self._cache.clear()

            with self.app.batch_update():
                file_list = self.query_one("#file-list", DataTable)
                scroll_x = file_list.scroll_x
                file_list.clear(columns=False)
                for filepath in self._files:
                    file_list.add_row(filepath)

                if previous_file in self._files:
                    next_index = self._files.index(previous_file)
                else:
                    next_index = min(self._selected_index, len(self._files) - 1)
                self._selected_index = max(next_index, 0)
                self._selected_line = previous_line

                if self._files:
                    file_list.move_cursor(row=self._selected_index)
                    self._restore_file_list_scroll_x(file_list, scroll_x)
                file_list.focus()
                self._branch_context = context
                self._refresh_header()
                await self._replace_diff_view(
                    self._selected_index, edit_position if previous_file in self._files else None
                )
        finally:
            self._refreshing = False
        self._start_context_worker(context)

    async def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "file-list":
            await self._select_file(event.cursor_row)

    async def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "file-list":
            await self._select_file(event.cursor_row)

    async def on_data_table_cell_highlighted(self, event: DataTable.CellHighlighted) -> None:
        if event.data_table.id == "file-list":
            await self._select_file(event.coordinate.row)

    async def on_data_table_cell_selected(self, event: DataTable.CellSelected) -> None:
        if event.data_table.id == "file-list":
            await self._select_file(event.coordinate.row)

    async def action_quit(self) -> None:
        if self._context_worker is not None and not self._context_worker.is_finished:
            self._context_worker.cancel()
        # Superseded lookups can still be cleaning up gh. Let them finish
        # before Textual shutdown can cancel them again.
        for worker in self.workers:
            if worker.node is self and worker.group == "branch-context":
                with suppress(WorkerCancelled):
                    await worker.wait()
        self.app.exit()

    def on_resize(self, event: events.Resize) -> None:
        # Textual only repaints the cells its compositor believes changed. A terminal
        # multiplexer shifts the pane contents when the pane is resized, which Textual
        # cannot see, so those rows are never rewritten and the file list is left
        # showing duplicated and stale rows. Erase the display so the repaint that
        # follows this resize has to draw every cell, the way vim redraws on SIGWINCH.
        self.app._driver.write("\x1b[2J")
        self._refresh_header(event.size.width)

    def _move_line(self, delta: int) -> None:
        diff_view = self._diff_view()
        if diff_view is None:
            return
        selected = self._selected_line
        if selected is None:
            height = diff_view.scrollable_content_region.height
            candidates = [
                line
                for line, row in diff_view.working_tree_rows().items()
                if (row >= 0 if delta > 0 else row < height)
            ]
        else:
            candidates = [
                number for number in diff_view.working_tree_lines if (number - selected) * delta > 0
            ]
        if candidates:
            self._selected_line = min(candidates) if delta > 0 else max(candidates)
        if self._selected_line is not None:
            diff_view.mark_line(self._selected_line)

    def _initial_line(self, edit_position: tuple[int, float] | None = None) -> None:
        diff_view = self._diff_view()
        if diff_view is None:
            return
        numbers = diff_view.working_tree_lines
        if not numbers:
            self._selected_line = None
            return
        selected = self._selected_line
        if selected is None:
            selected = numbers[0]
        elif selected not in numbers:
            selected = (
                min(numbers, key=lambda line: (abs(line - selected), -line))
                if edit_position is not None
                else numbers[0]
            )
        self._selected_line = selected
        if edit_position is None:
            diff_view.mark_line(selected)
        else:
            row, scroll_x = edit_position
            diff_view.mark_line(selected, screen_row=row)
            diff_view.scroll_code_to(scroll_x, immediate=True)

    def _read_checked_lines(self, path: Path) -> tuple[str, list[str]]:
        if path.is_symlink():
            raise ValueError("Cannot edit a symlink")
        with path.open("r", encoding="utf-8", newline="") as file:
            content = file.read()
        displayed = self._get_file_diff_cached(self._files[self._selected_index])[1]
        if content.replace("\r\n", "\n").replace("\r", "\n") != displayed:
            raise ValueError("File changed since the diff was displayed; refresh and try again")
        return content, content.splitlines(keepends=True)

    def _write_checked_lines(self, path: Path, content: str, lines: list[str]) -> None:
        fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
                file.write("".join(lines))
            os.chmod(temp_name, path.stat().st_mode)
            with path.open("r", encoding="utf-8", newline="") as file:
                if file.read() != content:
                    raise ValueError(
                        "File changed since the diff was displayed; refresh and try again"
                    )
            os.replace(temp_name, path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp_name)

    def _edit_position(self) -> tuple[int, float] | None:
        diff_view = self._diff_view()
        if diff_view is not None and self._selected_line is not None:
            row = diff_view.working_tree_rows().get(self._selected_line)
            if row is not None:
                return row, diff_view.code_scroll_x
        return None

    async def _write_line(self, text: str | None, *, replace: bool) -> None:
        selected = self._selected_line
        if selected is None or text is None or (not replace and not text):
            return
        edit_position = self._edit_position()
        path = self._repo_path / self._files[self._selected_index]
        try:
            content, lines = self._read_checked_lines(path)
            if not 1 <= selected <= len(lines):
                raise ValueError("Selected line is no longer available")
            target = lines[selected - 1]
            target_text = target.splitlines()[0]
            unindented = target_text.lstrip(" \t")
            if replace and text == unindented:
                return
            indentation = target_text[: len(target_text) - len(unindented)]
            newline = "\r\n" if "\r\n" in content else "\n"
            ending = target[len(target_text) :] if replace else newline
            written = (ending or newline).join(
                indentation + line if line.strip() else line for line in text.split("\n")
            ) + ending
            if replace:
                if written == target:
                    return
                lines[selected - 1] = written
            else:
                lines.insert(selected - 1, written)
            self._write_checked_lines(path, content, lines)
        except (OSError, UnicodeError, ValueError) as error:
            operation = "edit line" if replace else "insert text"
            self.notify(
                f"Could not {operation}: {error}. Copy your draft, then press Escape and refresh.",
                severity="error",
            )
            self.app.push_screen(InsertTextScreen(text), partial(self._write_line, replace=replace))
            return
        await self.action_refresh_diff(edit_position=edit_position)

    async def action_delete_line(self) -> None:
        selected = self._selected_line
        if not self._files or selected is None:
            return
        edit_position = self._edit_position()
        path = self._repo_path / self._files[self._selected_index]
        try:
            content, lines = self._read_checked_lines(path)
            if not 1 <= selected <= len(lines):
                raise ValueError("Selected line is no longer available")
            del lines[selected - 1]
            self._write_checked_lines(path, content, lines)
        except (OSError, UnicodeError, ValueError) as error:
            self.notify(f"Could not delete line: {error}", severity="error")
            return
        await self.action_refresh_diff(edit_position=edit_position)

    # TODO(EVO-002): Handle binary files and encoding errors gracefully
    # Why: Some files cannot be displayed as text (binary, encoding issues).
    # Done: get_file_diff handles FileNotFoundError and UnicodeDecodeError by returning empty strings.
    # Non-Goals: Do not add file type detection or conversion - just skip unreadable files.

    def _scroll_diff_horizontally(self, delta: int) -> None:
        diff_view = self._diff_view()
        if diff_view is not None:
            diff_view.scroll_code_to(diff_view.code_scroll_x + delta)

    def _restore_file_list_scroll_x(self, file_list: DataTable, scroll_x: float) -> None:
        file_list.scroll_x = scroll_x
        file_list.call_after_refresh(setattr, file_list, "scroll_x", scroll_x)

    def _get_file_diff_cached(self, filepath: str) -> tuple[str, str]:
        if filepath not in self._cache:
            self._cache[filepath] = self._git.get_file_diff(
                filepath, self._base_branch, self._repo_path
            )
        return self._cache[filepath]

    def _diff_view(self) -> WorkdashDiffView | None:
        widget = self.query_one("#diff-view")
        return widget if isinstance(widget, WorkdashDiffView) else None

    async def _read_branch_context(self) -> BranchContext:
        return await asyncio.to_thread(
            BranchContext.read,
            self._repo_path,
            self._base_branch,
            self._git,
            pull_request_ref=self._pull_request_ref,
        )

    def _start_context_worker(self, context: BranchContext | None = None) -> None:
        self._context_worker = (
            self.run_worker(
                partial(self._load_branch_context, context),
                name="branch-context",
                group="branch-context",
            )
            if context is None or context.loading
            else None
        )

    async def _load_branch_context(self, context: BranchContext | None) -> None:
        if context is None:
            context = await self._read_branch_context()
            self._branch_context = context
            self._refresh_header()
        if context.loading:
            github = self._github_client if self._github_client is not None else GitHubClient()
            self._branch_context = await context.resolve_pull_request(github)
            self._refresh_header()

    def _refresh_header(self, screen_width: int | None = None) -> None:
        header = self.query_one("#branch-header", Static)
        width = self.size.width if screen_width is None else screen_width
        header.update(self._header_content(max(width - header.styles.padding.width, 0)))

    def _header_content(self, max_width: int) -> Text:
        """Render the branch and pull request header above the diff, two lines at most."""
        context = self._branch_context
        if context is None:
            return Text()
        ref = context.upstream or self._base_branch
        counts = (
            f" (+{context.ahead}/-{context.behind})"
            if context.ahead is not None and context.behind is not None
            else ""
        )
        # The diff is merge-base vs the working tree, so the SHA labels the
        # checked-out commit, not the revision shown on screen.
        head = f"  HEAD: {context.head_sha[:12]}" if context.head_sha else ""
        if context.branch is None:
            branch_label = "unknown"
        elif context.branch == "HEAD":
            branch_label = "detached HEAD"
        else:
            branch_label = context.branch
        branch_name = Text(branch_label)
        ref_name = Text(ref)
        suffix = f"{counts}{head}"
        # Share the remaining cells between the two refs after reserving the fixed fields.
        name_width = max(max_width - len("branch:   ") - len(suffix), 0)
        branch_width = max(name_width // 2, name_width - ref_name.cell_len)
        branch_name.truncate(branch_width, overflow="ellipsis" if branch_width else "crop")
        ref_width = name_width - branch_name.cell_len
        ref_name.truncate(ref_width, overflow="ellipsis" if ref_width else "crop")
        branch_line = Text(f"branch: {branch_name.plain}  {ref_name.plain}{suffix}", style="bold")

        pull_request = context.pull_request
        if context.loading:
            pr_line = Text("PR: loading…")
        elif pull_request is None:
            detail = f" ({context.error})" if context.error else ""
            state = "unknown" if context.error else "none"
            pr_line = Text(f"PR: {state}{detail}", style="yellow" if context.error else "")
        else:
            draft = " [DRAFT]" if pull_request.is_draft else ""
            pr_line = Text()
            pr_line.append(f"PR #{pull_request.number}", style=f"link {pull_request.url}")
            pr_line.append(f"{draft} {pull_request.state} ")
            if context.error:
                pr_line.append("CI: unknown", style="yellow")
            else:
                (ci_symbol, ci_color), (review_symbol, review_color) = ci_status_symbol(
                    context.ci_state,
                    context.review_decision,
                    context.review_requested or context.review_decision == "REVIEW_REQUIRED",
                )
                pr_line.append(ci_symbol, style=ci_color)
                pr_line.append(review_symbol, style=review_color)
            pr_line.append(f" {pull_request.title} ")
            pr_line.append(pull_request.url, style=f"link {pull_request.url}")

        branch_line.truncate(max_width, overflow="ellipsis")
        pr_line.truncate(max_width, overflow="ellipsis")
        header = Text()
        header.append_text(branch_line)
        header.append("\n")
        header.append_text(pr_line)
        return header

    def _make_diff_view(self, index: int) -> DiffView | Static:
        if not self._files:
            return Static(id="diff-view")

        filepath = self._files[index]
        old_content, new_content = self._get_file_diff_cached(filepath)

        return WorkdashDiffView(
            filepath,
            filepath,
            old_content,
            new_content,
            annotations=True,
            id="diff-view",
        )

    async def _select_file(self, index: int) -> None:
        """Display the diff for a file-list row."""
        if self._refreshing:
            return
        if not 0 <= index < len(self._files):
            return
        if index == self._selected_index:
            return

        self._selected_index = index
        self._selected_line = 1
        await self._replace_diff_view(index)

    async def _replace_diff_view(
        self, index: int, edit_position: tuple[int, float] | None = None
    ) -> None:
        async with self._replace_diff_view_lock:
            diff_pane = self.query_one("#diff-pane", Container)
            await diff_pane.remove_children()
            await diff_pane.mount(self._make_diff_view(index))
            if edit_position is None:
                self.call_after_refresh(self._initial_line)
            else:
                # Measure the replacement and apply its scroll offsets before the refresh batch paints.
                self._refresh_layout()
                self._initial_line(edit_position)
                self._refresh_layout(scroll=True)


class BranchDiffApp(App[None]):
    """Standalone Textual app for branch diff viewing."""

    TITLE = "workdash branchdiff"

    def __init__(
        self,
        files: list[str],
        repo_path: Path,
        base_branch: str,
        git: GitHelper | None = None,
        github_client: GitHubClient | None = None,
        *,
        pull_request_ref: tuple[str, int] | None = None,
    ) -> None:
        os.environ.setdefault("COLORTERM", "truecolor")
        super().__init__()
        self._files = files
        self._repo_path = repo_path
        self._base_branch = base_branch
        self._git = git if git is not None else GitHelper()
        self._github_client = github_client
        self._pull_request_ref = pull_request_ref

    def on_mount(self) -> None:
        self.push_screen(
            BranchDiffScreen(
                self._files,
                self._repo_path,
                self._base_branch,
                self._git,
                self._github_client,
                pull_request_ref=self._pull_request_ref,
            )
        )


def run_branchdiff(
    target: str | None = None, *, pull_request_ref: tuple[str, int] | None = None
) -> int:
    """Run the branchdiff TUI for the current git repository."""
    git = GitHelper()
    try:
        repo_path = git.get_repo_root()
    except RuntimeError:
        print("Error: Not a git repository.", file=sys.stderr)
        return 1

    if target is None:
        target = git.get_base_branch(repo_path)

    files = git.get_changed_files(target, repo_path)

    if not files:
        print("No changes found.")
        return 0

    app = BranchDiffApp(
        files, repo_path, target, git, GitHubClient(), pull_request_ref=pull_request_ref
    )
    with launcher.zellij.zellij_fullscreen_pane():
        app.run()
    return 0
