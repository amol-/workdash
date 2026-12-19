"""Textual list view for work items."""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, TypeVar, cast

from rich.cells import cell_len
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Input, Static

from .autodispatch import AutodispatchCompletion
from .backend import IncludeResult, compute_suggestion_markers
from .config import WorkdashAgentChoice
from .control import format_short_item_label, format_work_item_id
from .editors import BRANCHDIFF_EDITOR, EditorChoice
from .launcher import (
    ANSI_ESCAPE_RE,
    launch_branchdiff_context,
    open_in_browser,
    open_markdown,
)
from .models import (
    WorkItem,
    WorkItemKind,
    WorkItemType,
    ci_status_symbol,
    display_repo,
    format_type_label,
)
from .repo_resolver import dashboard_items

SuggestionMarkers = dict[tuple[WorkItemType, str, int], str]
RefreshCallbackResult = Sequence[WorkItem] | tuple[Sequence[WorkItem], SuggestionMarkers]
AnalyzeCallbackResult = str | None
_CallbackResult = TypeVar("_CallbackResult")
# The Repo column is capped at this reference name so the title keeps more room.
_MAX_REPO_WIDTH = 15
# A failed session's error is external text, so one progress row shows at most this much.
_MAX_PROGRESS_ERROR_WIDTH = 60
# Sizing the scope assumes the reason needs no more than this, so a long error cannot hide what failed.
_MIN_FAILURE_REASON_WIDTH = 20
_TYPE_CODES = {"ISSUE": "IS", "PR": "PR", "REVIEW": "RV", "CHECK": "VR"}

if TYPE_CHECKING:
    from .control import WorkdashSession


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(UTC)
    return dt.replace(tzinfo=UTC)


def _is_todo_item(item: WorkItem, todo_repository: str) -> bool:
    """Whether ``item`` is a todo issue living in the configured todo repository."""

    return item.item_type == WorkItemType.ISSUE and item.repo.lower() == todo_repository.lower()


def _type_column(item: WorkItem, *, bold: bool, todo_repository: str = "") -> Text:
    """Return the Type column cell, prefixed with the item's CI and review symbols.

    An item without a CI result or review state keeps a blank prefix so every
    Type label stays aligned under the ones that carry a symbol.

    :param WorkItem item: the work item whose type is shown.
    :param bool bold: whether the whole row is highlighted as recently updated.
    """

    (ci_symbol, ci_color), (review_symbol, review_color) = ci_status_symbol(
        item.ci_state, item.review_decision, item.review_requested, item.has_unresolved_comments
    )
    prefix = f"{ci_symbol}{review_symbol}"
    label = format_type_label(item)
    code = (
        "TD" if _is_todo_item(item, todo_repository) else _TYPE_CODES[label.removesuffix("+")]
    ) + ("+" if item.included else "")
    cell = Text(
        f"{prefix}{code} {item.number}",
        style="bold" if bold else "",
    )
    if ci_color is not None:
        cell.stylize(ci_color, 0, len(ci_symbol))
    if review_color is not None:
        cell.stylize(review_color, len(ci_symbol), len(prefix))
    return cell


def _repo_column(item: WorkItem) -> str:
    """Return the Repo column text, cutting a long owner off the left.

    :param WorkItem item: the work item whose repository is shown.
    """

    repo = display_repo(item)
    if len(repo) <= _MAX_REPO_WIDTH:
        return repo
    return f"…{repo[-(_MAX_REPO_WIDTH - 1) :]}"


class BusyScreen(ModalScreen[None]):
    """Modal status view shown while long-running callbacks execute."""

    DEFAULT_CSS = """
        #busy-shell {
            align: center middle;
            width: 40;
            height: 7;
            border: solid $accent;
            background: $surface;
        }
        #busy-message {
            width: 100%;
            content-align: center middle;
            text-style: bold;
        }
        """

    def __init__(self, *, message: str) -> None:
        super().__init__()
        self._message = message

    @property
    def message(self) -> str:
        return self._message

    @message.setter
    def message(self, message: str) -> None:
        self._message = message
        if self.is_mounted:
            self.query_one("#busy-message", Static).update(message)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="busy-shell"):
            yield Static(self._message, id="busy-message", markup=False)


class AnalyzeDialog(ModalScreen[str | None]):
    """Modal dialog for choosing an analysis action."""

    DEFAULT_CSS = """
        #analyze-shell {
            align: center middle;
            width: 50;
            height: auto;
            max-height: 19;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        .analyze-line {
            width: 100%;
        }
        """
    BINDINGS = [
        ("a", "open_analysis", "Open"),
        ("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        *,
        item: WorkItem,
        now_utc: datetime,
        choices: Sequence[WorkdashAgentChoice],
    ) -> None:
        super().__init__()
        self._item = item
        self._now_utc = now_utc
        self._choices = tuple(choices)
        self._choices_by_key = {choice.key: choice for choice in self._choices}

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="analyze-shell"):
            if self._item.analyzed_at is not None:
                age_days = max(0, (self._now_utc - self._item.analyzed_at).days)
                yield Static(
                    f"Last analyzed: {age_days}d ago",
                    classes="analyze-line",
                )
                yield Static("")
                yield Static("(a) Open analysis", classes="analyze-line")
            else:
                yield Static("No previous analysis.", classes="analyze-line")
            yield Static("")
            for choice in self._choices:
                yield Static(f"({choice.key}) {choice.label}", classes="analyze-line", markup=False)
            if not self._choices:
                yield Static("No analysis agents configured.", classes="analyze-line")
            yield Static("")
            yield Static("(Esc) Cancel", classes="analyze-line")

    def action_open_analysis(self) -> None:
        if self._item.analyzed_at is not None:
            self.dismiss("cached")

    def on_key(self, event) -> None:
        choice = self._choices_by_key.get(event.key)
        if choice is not None:
            event.stop()
            self.dismiss(choice.agent)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ReviewDialog(ModalScreen[str | None]):
    """Modal dialog for choosing which analysis agent reviews the selected item."""

    DEFAULT_CSS = """
        #review-shell {
            align: center middle;
            width: 50;
            height: auto;
            max-height: 17;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        .review-line {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, *, choices: Sequence[WorkdashAgentChoice], dispatch: bool = False) -> None:
        super().__init__()
        self._choices = tuple(choices)
        self._dispatch = dispatch
        self._page = 0

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="review-shell"):
            yield Static(
                "Autodispatch with:" if self._dispatch else "Review with:", classes="review-line"
            )
            yield Static("")
            if self._dispatch and len(self._choices) > 9:
                yield Static(
                    f"(←/→) Page {self._page + 1} of {(len(self._choices) + 8) // 9}",
                    classes="review-line",
                )
            choices = (
                self._choices[self._page * 9 : (self._page + 1) * 9]
                if self._dispatch
                else self._choices
            )
            for index, choice in enumerate(choices, 1):
                key = str(index) if self._dispatch else choice.key
                yield Static(f"({key}) {choice.agent}", classes="review-line", markup=False)
            if not self._choices:
                yield Static(
                    "No compatible agents configured."
                    if self._dispatch
                    else "No analysis agents configured.",
                    classes="review-line",
                )
            yield Static("")
            yield Static("(Esc) Cancel", classes="review-line")

    def on_key(self, event) -> None:
        if self._dispatch:
            if event.key in ("left", "right"):
                self._page = max(
                    0,
                    min(
                        (len(self._choices) - 1) // 9,
                        self._page + (1 if event.key == "right" else -1),
                    ),
                )
                self.refresh(recompose=True)
                event.stop()
                return
            index = int(event.key) - 1 if event.key in "123456789" else -1
            index = self._page * 9 + index if index >= 0 else -1
            choice = self._choices[index] if 0 <= index < len(self._choices) else None
        else:
            choice = next((choice for choice in self._choices if choice.key == event.key), None)
        if choice is not None:
            event.stop()
            self.dismiss(choice.agent)

    def action_cancel(self) -> None:
        self.dismiss(None)


class YesNoDialog(ModalScreen[bool | None]):
    """Ask a yes/no question. Esc dismisses with None; each caller decides what that means."""

    DEFAULT_CSS = ReviewDialog.DEFAULT_CSS
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, prompt: str) -> None:
        super().__init__()
        self._prompt = prompt

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="review-shell"):
            yield Static(self._prompt, classes="review-line")
            yield Static("(y) Yes  (n) No  (Esc) Cancel", classes="review-line")

    def on_key(self, event) -> None:
        if event.key in ("y", "n"):
            event.stop()
            self.dismiss(event.key == "y")

    def action_cancel(self) -> None:
        self.dismiss(None)


class CodeDialog(ModalScreen[str | None]):
    """Modal dialog for choosing a coding action for the selected item."""

    DEFAULT_CSS = """
        #code-shell {
            align: center middle;
            width: 50;
            height: auto;
            max-height: 21;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        .code-line {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, *, choices: Sequence[WorkdashAgentChoice]) -> None:
        super().__init__()
        self._choices = tuple(choices)
        self._choices_by_key = {choice.key: choice for choice in self._choices}

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="code-shell"):
            yield Static("Code menu:", classes="code-line")
            yield Static("")
            for choice in self._choices:
                yield Static(f"({choice.key}) {choice.label}", classes="code-line", markup=False)
            if not self._choices:
                yield Static("No coding agents configured.", classes="code-line")
            yield Static("")
            yield Static("(t) terminal", classes="code-line")
            yield Static("(r) auto review", classes="code-line")
            yield Static("(Esc) Cancel", classes="code-line")

    def on_key(self, event) -> None:
        if event.key in {"t", "r"}:
            event.stop()
            self.dismiss({"t": ":terminal", "r": ":review"}[event.key])
            return
        choice = self._choices_by_key.get(event.key)
        if choice is not None:
            event.stop()
            self.dismiss(choice.agent)

    def action_cancel(self) -> None:
        self.dismiss(None)


class EditDialog(ModalScreen[str | None]):
    """Modal dialog for choosing an editor for the selected item."""

    DEFAULT_CSS = """
        #edit-shell {
            align: center middle;
            width: 50;
            height: auto;
            max-height: 21;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        .edit-line {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, *, choices: Sequence[EditorChoice]) -> None:
        super().__init__()
        self._choices = tuple(choices)
        self._choices_by_key = {choice.key: choice for choice in self._choices}

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="edit-shell"):
            yield Static("Edit menu:", classes="edit-line")
            yield Static("")
            for choice in self._choices:
                yield Static(f"({choice.key}) {choice.label}", classes="edit-line", markup=False)
            if not self._choices:
                yield Static("No editors configured.", classes="edit-line")
            yield Static("")
            yield Static("(Esc) Cancel", classes="edit-line")

    def on_key(self, event) -> None:
        choice = self._choices_by_key.get(event.key)
        if choice is not None:
            event.stop()
            self.dismiss(choice.name)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ViewDialog(ModalScreen[str | None]):
    """Modal dialog for choosing how to open the selected item."""

    DEFAULT_CSS = """
        #view-shell {
            align: center middle;
            width: 40;
            height: auto;
            max-height: 9;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        .view-line {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="view-shell"):
            yield Static("View menu:", classes="view-line")
            yield Static("")
            yield Static("(v) view", classes="view-line")
            yield Static("(o) open", classes="view-line")
            yield Static("")
            yield Static("(Esc) Cancel", classes="view-line")

    def on_key(self, event) -> None:
        if event.key in {"v", "o"}:
            event.stop()
            self.dismiss(event.key)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TrackDialog(ModalScreen[str | None]):
    """Modal dialog grouping the list-management actions for the selected item."""

    DEFAULT_CSS = """
        #track-shell {
            align: center middle;
            width: 40;
            height: auto;
            max-height: 11;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        .track-line {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, *, pinned: bool) -> None:
        super().__init__()
        self._pinned = pinned

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="track-shell"):
            yield Static("Track menu:", classes="track-line")
            yield Static("")
            yield Static("(i) include", classes="track-line")
            yield Static("(w) todo", classes="track-line")
            yield Static("(p) unpin" if self._pinned else "(p) pin", classes="track-line")
            yield Static("")
            yield Static("(Esc) Cancel", classes="track-line")

    def on_key(self, event) -> None:
        if event.key in {"i", "w", "p"}:
            event.stop()
            self.dismiss(event.key)

    def action_cancel(self) -> None:
        self.dismiss(None)


class IncludeDialog(ModalScreen[str | None]):
    """Modal dialog that accepts a GitHub issue or pull request URL."""

    DEFAULT_CSS = """
        #include-shell {
            align: center middle;
            width: 70;
            height: auto;
            max-height: 9;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        #include-url {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="include-shell"):
            yield Static("Paste a GitHub issue or pull request URL:")
            yield Input(placeholder="https://github.com/owner/repo/pull/123", id="include-url")
            yield Static("(Enter to confirm, Esc to cancel)")

    def on_mount(self) -> None:
        self.query_one("#include-url", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())  # single strip; caller trusts this value

    def action_cancel(self) -> None:
        self.dismiss(None)


class TodoDialog(ModalScreen[tuple[str, str] | None]):
    """Modal dialog that accepts a todo text and an optional target repository."""

    DEFAULT_CSS = """
        #todo-shell {
            align: center middle;
            width: 70;
            height: auto;
            max-height: 13;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        #todo-text, #todo-target {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="todo-shell"):
            yield Static("What do you want to remember?")
            yield Input(placeholder="Fix the flaky test", id="todo-text")
            yield Static("Target repository (optional):")
            yield Input(placeholder="owner/repo", id="todo-target")
            yield Static("(Enter to confirm, Esc to cancel)")

    def on_mount(self) -> None:
        self.query_one("#todo-text", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(
            (
                self.query_one("#todo-text", Input).value.strip(),
                self.query_one("#todo-target", Input).value.strip(),
            )
        )

    def action_cancel(self) -> None:
        self.dismiss(None)


class SearchDialog(ModalScreen[str | None]):
    """Modal dialog that accepts text to narrow the listed work items."""

    DEFAULT_CSS = """
        #search-shell {
            align: center middle;
            width: 70;
            height: auto;
            max-height: 9;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        #search-text {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="search-shell"):
            yield Static("Filter items by type, repository, or title:")
            yield Input(placeholder="parser", id="search-text")
            yield Static("(Enter to confirm, Esc to cancel)")

    def on_mount(self) -> None:
        self.query_one("#search-text", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


class WorkItemsTable(DataTable):
    def on_resize(self, event: events.Resize) -> None:
        old_height = getattr(self, "_previous_height", 0)
        old_width = getattr(self, "_previous_width", 0)
        self._previous_width = event.size.width
        if old_width != event.size.width and self.columns:
            self.app._sync_table()
        old_app_size = getattr(self, "_previous_app_size", None)
        self._previous_height = event.size.height
        self._previous_app_size = self.app.size
        row_y = self._get_row_region(self.cursor_row).y - self.scroll_y if self.row_count else -1
        if old_app_size != self.app.size or self.header_height <= row_y < old_height:
            self.call_after_refresh(self.move_cursor)
        self.call_after_refresh(self.app._reserve_table_space)

    def watch_show_horizontal_scrollbar(self) -> None:
        self.call_after_refresh(self.app._reserve_table_space)


class DashboardScreen(Screen):
    def on_screen_suspend(self) -> None:
        # A dialog can be pushed while a blocking operation holds the session lock,
        # so the redraw reads the snapshot the poll fetched in a thread.
        self.app._update_autodispatch_progress(self.app._autodispatch_sessions)

    def on_screen_resume(self) -> None:
        self.app._update_autodispatch_progress(self.app._autodispatch_sessions)


@dataclass
class _DispatchCompleted(Message):
    completion: AutodispatchCompletion


class WorkdashApp(App[None]):
    """Main Textual app shell."""

    TITLE = "workdash"
    DEFAULT_CSS = """
        #autodispatch-scroll {
            display: none;
            height: auto;
        }
        #autodispatch-progress {
            height: auto;
            padding: 0 1;
        }
        #work-items {
            height: 1fr;
            overflow-x: hidden;
        }
        #status-footer {
            height: 1;
            padding: 0 1;
        }
        #command-footer {
            height: 1;
            padding: 0 1;
        }
        """
    SEARCH_HINT_TEXT = "(/)search"
    COMMAND_HINT_TEXT = (
        f"{SEARCH_HINT_TEXT} (v)iew (r)efresh (a)nalyze (c)ode (e)dit (d)ispatch (t)rack (q)uit"
    )
    BINDINGS = [
        ("/", "search_items", "Search"),
        ("v", "view_item", "View"),
        ("r", "refresh_items", "Refresh"),
        ("a", "analyze_item", "Analyze"),
        ("c", "launch_code", "Code"),
        ("e", "launch_edit", "Edit"),
        ("d", "dispatch_item", "Dispatch"),
        ("m", "toggle_automerge", "Merge"),
        ("s", "stop_blocked", "Stop blocked"),
        ("f", "focus_autodispatch", "Focus session"),
        ("t", "track_item", "Track"),
        ("q", "quit_app", "Quit"),
    ]

    def on_resize(self, event: events.Resize) -> None:
        self._reserve_table_space()

    def _reserve_table_space(self) -> None:
        table = self.query_one("#work-items", DataTable)
        self.query_one("#autodispatch-scroll", VerticalScroll).styles.max_height = max(
            0, self.size.height - 4 - int(table.show_horizontal_scrollbar)
        )

    def __init__(
        self,
        work_items: Sequence[WorkItem] | None = None,
        suggestion_markers: SuggestionMarkers | None = None,
        open_callback: Callable[[WorkItem], None] | None = None,
        open_markdown_callback: Callable[[str, str], None] | None = None,
        open_url_callback: Callable[[str], None] | None = None,
        view_callback: Callable[[WorkItem], None] | None = None,
        refresh_callback: Callable[[], RefreshCallbackResult] | None = None,
        analyze_callback: Callable[[WorkItem, str], AnalyzeCallbackResult] | None = None,
        launch_callback: Callable[[WorkItem, str, bool], dict[str, object]] | None = None,
        review_callback: Callable[[WorkItem, str], dict[str, object]] | None = None,
        worktree_callback: Callable[[WorkItem], str] | None = None,
        analyze_choices: Sequence[WorkdashAgentChoice] | None = None,
        code_choices: Sequence[WorkdashAgentChoice] | None = None,
        edit_choices: Sequence[EditorChoice] | None = None,
        edit_callback: Callable[[WorkItem, str], dict[str, object]] | None = None,
        terminal_callback: Callable[[WorkItem], dict[str, object]] | None = None,
        include_callback: (
            Callable[[str, set[tuple[WorkItemType, str, int]]], IncludeResult] | None
        ) = None,
        todo_callback: Callable[[str, str | None], dict[str, object]] | None = None,
        pin_callback: Callable[[WorkItem], bool] | None = None,
        session: WorkdashSession | None = None,
        now_utc: datetime | None = None,
        focus_callback: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._session = session
        self._todo_repository = session.config.todo_repository if session is not None else ""
        self._work_items = sorted(
            work_items or (), key=lambda item: (item.pinned, item.updated_at), reverse=True
        )
        self._sorted_work_items: list[WorkItem] = []
        self._listed_item_count = 0
        self._search_filter = ""
        self._suggestion_markers = dict(suggestion_markers or {})
        self._open_callback = open_callback
        self._open_markdown_callback = open_markdown_callback or (
            lambda path, item_target: open_markdown(path, item_target=item_target)
        )
        self._open_url_callback = open_url_callback or open_in_browser
        self._view_callback = view_callback
        self._refresh_callback = refresh_callback
        self._analyze_callback = analyze_callback
        self._launch_callback = launch_callback
        self._review_callback = review_callback
        self._worktree_callback = worktree_callback
        self._analyze_choices = tuple(analyze_choices or ())
        self._code_choices = tuple(code_choices or ())
        self._edit_choices = tuple(edit_choices or ())
        self._edit_callback = edit_callback
        self._terminal_callback = terminal_callback
        self._include_callback = include_callback
        self._todo_callback = todo_callback
        self._pin_callback = pin_callback
        self._now_utc = now_utc or datetime.now(UTC)
        self._focus_callback = focus_callback
        self._completed_autodispatch: set[str] = set()
        self._pending_dispatch_notices: dict[str, str | AutodispatchCompletion] = {}
        self._dispatch_notice_active = False
        self._status_message = "Ready."
        self._current_autodispatch: set[tuple[str, int] | str] = set()
        self._pending_autodispatch: set[str] = set()
        self._autodispatch_refreshing = False
        self._progress_index = 0
        self._progress_entries: list[dict[str, object]] = []
        self._dismissed_autodispatch: set[str] = set()
        self._known_autodispatch: set[str] = set()
        # Latest autodispatch snapshot. The 1s poll fills it from a thread, so redraws
        # never take the session lock, which `code` and `analyze` hold for seconds.
        self._autodispatch_sessions: list[dict[str, object]] = []
        self._blocked_panes: list[dict[str, str]] = []
        self._busy_screen: BusyScreen | None = None

    def get_default_screen(self) -> Screen:
        return DashboardScreen(id="_default")

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="autodispatch-scroll"):
            yield Static("", id="autodispatch-progress", markup=False)
        yield WorkItemsTable(id="work-items")
        yield Static(self.COMMAND_HINT_TEXT, id="command-footer")
        yield Static(self._status_message, id="status-footer", markup=False)

    def on_mount(self) -> None:
        self.query_one("#work-items", DataTable).focus()
        if self._session is not None:

            def dispatch_completed(completion: AutodispatchCompletion) -> None:
                self.post_message(_DispatchCompleted(completion))

            self._session.autodispatch_completed_callback = dispatch_completed
            self.set_interval(1, self._poll_autodispatch_progress)
            self.set_interval(0.2, self._sync_busy_screen)
            # Sessions already running at startup are not newly started.
            sessions = self._session.autodispatch_sessions()
            self._autodispatch_sessions = sessions
            self._known_autodispatch.update(str(entry["id"]) for entry in sessions)
            self.refresh_from_session()
            self._update_status(f"Loaded {self._listed_item_count} item(s).")
            self._update_autodispatch_progress(sessions)
            # The control server can finish a CLI dispatch before the app mounts.
            for entry in sessions:
                status = entry["status"]
                if status in {"finished", "failed"}:
                    session_id = str(entry["id"])
                    self._queue_dispatch_notice(
                        session_id,
                        AutodispatchCompletion(
                            session_id,
                            str(entry["scope"]),
                            cast(int, entry.get("iteration", 0)),
                            error=str(entry["error"] or "") if status == "failed" else None,
                            outcome=cast(str | None, entry.get("outcome")),
                        ),
                    )
        else:
            self._sync_table()
            self._update_status(f"Loaded {self._listed_item_count} item(s).")

    def on_unmount(self) -> None:
        if self._session is not None:
            self._session.autodispatch_completed_callback = None

    @on(_DispatchCompleted)
    def _on_dispatch_completed(self, message: _DispatchCompleted) -> None:
        completion = message.completion
        self._queue_dispatch_notice(completion.session_id, completion)

    def _queue_dispatch_notice(self, session_id: str, notice: str | AutodispatchCompletion) -> None:
        """Queue a start scope or worker completion for the autodispatch footer."""
        if not self.is_running or session_id in self._completed_autodispatch:
            return
        if isinstance(notice, AutodispatchCompletion):
            self._completed_autodispatch.add(session_id)
            # A queued or late start should not announce a session that has already finished.
            self._pending_dispatch_notices.pop(session_id, None)
            if notice.error is None and not notice.outcome and notice.iteration != 1:
                return
        elif session_id in self._known_autodispatch:
            return
        self._known_autodispatch.add(session_id)
        self._pending_dispatch_notices[session_id] = notice
        if not self._dispatch_notice_active:
            self._show_next_dispatch_notice()

    def _show_next_dispatch_notice(self) -> None:
        self._dispatch_notice_active = False
        if not self._pending_dispatch_notices:
            return
        session_id = next(iter(self._pending_dispatch_notices))
        notice = self._pending_dispatch_notices.pop(session_id)
        if isinstance(notice, str):
            message = f"Started autodispatch for {notice}: {session_id}."
        elif notice.error is not None:
            message = self._format_dispatch_failure(
                notice.scope, notice.error, "Dispatch failed: ", self.size.width - 2
            )
        else:
            outcome = notice.outcome or "no work available to dispatch"
            message = f"Dispatch: {outcome}. ({format_short_item_label(notice.scope)})"
        self._update_status(message)
        if isinstance(notice, AutodispatchCompletion) or self._pending_dispatch_notices:
            self._dispatch_notice_active = True
            self.query_one("#status-footer", Static).set_timer(1, self._show_next_dispatch_notice)

    @staticmethod
    def _format_dispatch_failure(scope: str, error: str, prefix: str, width: int) -> str:
        """Render a failed session as one line within ``width`` cells.

        The reason is capped at ``_MAX_PROGRESS_ERROR_WIDTH``; ``workdash info`` shows the
        full error.
        """

        def fit(text: Text, room: int) -> Text:
            if room <= 0:
                return Text()
            text.truncate(room, overflow="ellipsis")
            return text

        error = " ".join(ANSI_ESCAPE_RE.sub("", error).split())
        scope = Text(format_short_item_label(scope))
        scope_width = max(
            0, width - cell_len(prefix) - min(cell_len(error), _MIN_FAILURE_REASON_WIDTH) - 3
        )
        issue = re.search(r"#\d+$", scope.plain)
        if issue and scope.cell_len > scope_width:
            # Keep the issue number visible; the repository name shrinks or disappears.
            scope = fit(Text(scope.plain[: issue.start()]), scope_width - cell_len(issue.group()))
            scope.append(issue.group())
        else:
            scope = fit(scope, scope_width)
        reason = fit(
            Text(error),
            min(_MAX_PROGRESS_ERROR_WIDTH, width - cell_len(prefix) - scope.cell_len - 3),
        )
        return f"{prefix}{reason.plain} ({scope.plain})"

    async def _sync_busy_screen(self) -> None:
        """Show the operation holding the session, and clear it when the session frees up.

        Only the dialog this poll pushed is removed, so the dialogs of actions the
        dashboard runs itself stay up until those actions return.
        """

        if self._session is None:
            return
        message = self._session.busy_message()
        if message is None:
            if (
                self._busy_screen is not None
                and self.screen_stack
                and self.screen is self._busy_screen
            ):
                self._busy_screen = None
                await self.pop_screen()
        elif self._busy_screen is not None:
            # Operations overlap, so the dialog names the one that took over.
            self._busy_screen.message = message
        elif len(self.screen_stack) == 1:
            # A dialog the user opened keeps the keys they are typing.
            busy_screen = BusyScreen(message=message)
            await self.push_screen(busy_screen)
            # Another screen may arrive while this one mounts, so the dialog to remove
            # later is the one pushed here, not whatever is on top by then.
            self._busy_screen = busy_screen

    async def _poll_autodispatch_progress(self) -> None:
        if self._session is not None:
            sessions = await asyncio.to_thread(self._session.autodispatch_sessions)
            blocked_panes = await asyncio.to_thread(self._session.autoclose.blocked_panes)
            if not self.is_running:
                return
            self._autodispatch_sessions = sessions
            self._blocked_panes = blocked_panes
            for entry in sessions:
                session_id = str(entry["id"])
                if entry["status"] in {"running", "blocked"}:
                    self._queue_dispatch_notice(session_id, str(entry["scope"]))
                else:
                    self._known_autodispatch.add(session_id)
            self._update_autodispatch_progress(sessions)

    def _update_autodispatch_progress(
        self, sessions: list[dict[str, object]] | None = None
    ) -> None:
        if self._session is None:
            return
        if sessions is None:
            sessions = self._session.autodispatch_sessions()
            self._autodispatch_sessions = sessions
        running = [entry for entry in sessions if entry["status"] in {"running", "blocked"}]
        current = {
            self._session._scope_identity(str(entry["current_item"]))
            for entry in running
            if entry["current_item"]
        }
        changed = current != self._current_autodispatch
        self._current_autodispatch = current
        if changed:
            self._sync_table()
        self._pending_autodispatch.update(self._session.take_completed_autodispatch_items())
        if self._pending_autodispatch and not self._autodispatch_refreshing:
            self._autodispatch_refreshing = True
            asyncio.create_task(self._refresh_autodispatch_items())

        failed = [entry for entry in sessions if entry["status"] == "failed"]
        empty = [
            entry
            for entry in sessions
            if entry["status"] == "finished" and (entry["iteration"] == 1 or entry.get("outcome"))
        ]
        running = [
            entry for entry in running if str(entry["id"]) not in self._dismissed_autodispatch
        ]
        failed = [entry for entry in failed if str(entry["id"]) not in self._dismissed_autodispatch]
        empty = [entry for entry in empty if str(entry["id"]) not in self._dismissed_autodispatch]
        running = [entry for entry in running if not entry.get("dismissed")]
        failed = [entry for entry in failed if not entry.get("dismissed")]
        empty = [entry for entry in empty if not entry.get("dismissed")]
        session_panes = {entry.get("pane_id") for entry in running}
        standalone = [
            {**entry, "standalone": True}
            for entry in self._blocked_panes
            if entry["pane_id"] not in session_panes
        ]
        entries = running + failed[-3:] + empty[-3:] + standalone
        self._progress_entries = entries
        widget = self.query_one("#autodispatch-progress", Static)
        self.query_one("#autodispatch-scroll", VerticalScroll).display = bool(entries)

        self._progress_index = min(self._progress_index, max(0, len(entries) - 1))
        rows = []
        for index, entry in enumerate(entries):
            if entry.get("standalone"):
                line = f"blocked {entry['pane_id']}: {entry['error']}  {format_short_item_label(entry['item'])}"
            elif entry["status"] == "failed":
                line = self._format_dispatch_failure(
                    str(entry["scope"]), str(entry["error"]), "Failed: ", self.size.width - 6
                )
                suffix = f"  ({entry['id']})"
                if cell_len(line + suffix) <= self.size.width - 6:
                    line += suffix
            elif entry["status"] == "finished":
                line = f"{entry.get('outcome') or 'No work available to dispatch'}: {format_short_item_label(entry['scope'])}  ({entry['id']})"
            else:
                scope = format_short_item_label(entry["scope"])
                item = (
                    format_short_item_label(entry["current_item"])
                    if entry["current_item"]
                    else None
                )
                todo = re.search(r"#ISSUE-WT(\d+)$", item or "", re.IGNORECASE)
                same_todo = todo and scope.lower() == (
                    f"{self._session.config.todo_repository}#{int(todo.group(1))}".lower()
                )
                target = (
                    f"scope: {scope}  item: {item}"
                    if item and item.lower() != scope.lower() and not same_todo
                    else scope
                )
                reason = (
                    f" ({entry['launch_reason'].replace('_', ' ')})"
                    if entry["stage"] == "developing" and entry["launch_reason"]
                    else ""
                )
                status = "blocked (s)top" if entry["status"] == "blocked" else entry["stage"]
                line = f"{entry['selected_group'] or 'automatic'}  {target}  {status}{reason}  {entry['iteration']}/{entry['elapsed_seconds']}s"
                if entry["status"] == "blocked" and entry.get("error"):
                    line = f"{status}: {entry['error']}  {target}  {entry['iteration']}/{entry['elapsed_seconds']}s"
            if entry.get("automerge"):
                line = (
                    f"{line}  [automerge]"
                    if entry["status"] in {"failed", "finished"}
                    else f"[automerge] {line}"
                )
            marker = (
                "> "
                if self.query_one("#autodispatch-scroll", VerticalScroll).has_focus
                and self.screen is widget.screen
                and index == self._progress_index
                else "  "
            )
            text = Text(marker + " ".join(line.splitlines()))
            text.truncate(max(0, self.size.width - 4), overflow="ellipsis")
            rows.append(text)
        widget.update(Text("\n").join(rows))
        self.query_one("#command-footer", Static).update(self._command_hint())

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if event.widget.id == "autodispatch-scroll":
            self._update_autodispatch_progress(self._autodispatch_sessions)
        if self.query("#command-footer"):
            self.query_one("#command-footer", Static).update(self._command_hint())

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        if event.widget.id == "autodispatch-scroll":
            self._update_autodispatch_progress(self._autodispatch_sessions)
        if self.query("#command-footer"):
            self.query_one("#command-footer", Static).update(self._command_hint())

    def on_key(self, event: events.Key) -> None:
        scroll = self.query_one("#autodispatch-scroll", VerticalScroll)
        if not scroll.has_focus or event.key not in {"up", "down"}:
            return
        count = len(self._progress_entries)
        self._progress_index = max(
            0, min(count - 1, self._progress_index + (1 if event.key == "down" else -1))
        )
        scroll.scroll_to(y=self._progress_index, animate=False)
        self._update_autodispatch_progress(self._autodispatch_sessions)
        event.prevent_default()
        event.stop()

    def action_stop_blocked(self) -> None:
        scroll = self.query_one("#autodispatch-scroll", VerticalScroll)
        if self._session is None or not scroll.has_focus:
            return
        entries = self._progress_entries
        index = self._progress_index
        if index < len(entries) and not entries[index].get("standalone"):
            session_id = str(entries[index]["id"])
            try:
                self._session.stop_autodispatch(session_id, dismiss=True)
            except Exception as error:
                self._update_status(f"Could not stop autodispatch: {error}")
                return
            self._dismissed_autodispatch.add(session_id)
            self._autodispatch_sessions = [
                entry for entry in self._autodispatch_sessions if str(entry["id"]) != session_id
            ]
            self._update_autodispatch_progress(self._autodispatch_sessions)

    async def action_focus_autodispatch(self) -> None:
        if not self.query_one("#autodispatch-scroll", VerticalScroll).has_focus:
            return
        entries = self._progress_entries[self._progress_index : self._progress_index + 1]
        await self._focus_pane(str(entries[0].get("pane_id") or "") if entries else "")

    def _item_identity(self, item: WorkItem) -> tuple[str, int]:
        repo = self._session.config.todo_repository if item.todo_target else item.repo
        return repo.lower(), item.number

    def _matches_filter(self, item: WorkItem) -> bool:
        needle = self._search_filter.lower()
        return any(
            needle in value.lower()
            for value in (
                str(_type_column(item, bold=False, todo_repository=self._todo_repository))[2:],
                f"{format_type_label(item)}#{item.number}",
                display_repo(item),
                item.title if item.state == "OPEN" else f"{item.title} ({item.state.lower()})",
            )
        )

    def _title_cell(
        self, item: WorkItem, current_without_rows: set[tuple[str, int] | str], title_width: int
    ) -> Text:
        marker = (
            "* " if self._suggestion_markers.get((item.item_type, item.repo, item.number)) else ""
        ) + ("• " if item.pinned else "")
        title = item.title
        if item.state != "OPEN":
            title = f"{title} ({item.state.lower()})"
        bold = _to_utc(item.updated_at) >= self._now_utc - timedelta(hours=24)
        current = self._current_autodispatch
        linked = {(repo.lower(), number) for repo, number in item.linked_issues}
        linked.update((item.repo.lower(), number) for number in item.closing_issue_numbers)
        if item.item_type == WorkItemType.PR and linked:
            prefix = f"(IS {min(number for _, number in linked)}) "
            if cell_len(f"{marker}{prefix}{item.title[:1]}") <= title_width:
                title = f"{prefix}{title}"
        title = f"{marker}{title}"
        if self._session is not None and (
            (item.item_type == WorkItemType.ISSUE and self._item_identity(item) in current)
            or (item.item_type == WorkItemType.PR and bool(linked & current_without_rows))
        ):
            return Text(title, style="bold magenta" if bold or item.has_sub_issues else "magenta")
        if item.item_type == WorkItemType.ISSUE and item.has_sub_issues:
            return Text(title, style="bold cyan")
        return Text(title, style="bold" if bold else "")

    async def _refresh_autodispatch_items(self) -> None:
        try:
            while self._pending_autodispatch:
                target = self._pending_autodispatch.pop()
                try:
                    items, error = await asyncio.to_thread(
                        self._session.refresh_autodispatch_item, target
                    )
                    if not items:
                        if error:
                            raise error
                        continue
                    for item in items:
                        for index, old in enumerate(self._work_items):
                            if (old.item_type, old.repo, old.number) == (
                                item.item_type,
                                item.repo,
                                item.number,
                            ):
                                self._work_items[index] = item
                                break
                    self._set_items(self._work_items, self._suggestion_markers)
                    if error:
                        raise error
                except Exception as error:
                    self._update_status(f"Autodispatch refresh failed: {error}")
                    self.set_timer(30, lambda target=target: self._pending_autodispatch.add(target))
        finally:
            self._autodispatch_refreshing = False

    def refresh_from_session(self) -> None:
        if self._session is None:
            return
        self._set_items(self._session.work_items, self._session.suggestion_markers)

    def _set_items(self, items, markers) -> None:
        self._work_items = sorted(
            items, key=lambda item: (item.pinned, item.updated_at), reverse=True
        )
        self._suggestion_markers = dict(markers)
        self._sync_table()

    def _update_status(self, message: str) -> None:
        self._status_message = message
        self.query_one("#status-footer", Static).update(message)

    def _command_hint(self) -> Text:
        if self.query_one("#autodispatch-scroll", VerticalScroll).has_focus:
            entries = self._progress_entries[self._progress_index : self._progress_index + 1]
            action = "(m)erge off" if entries and entries[0].get("automerge") else "(m)erge"
            hint_text = (
                "(f)ocus"
                if entries and entries[0].get("standalone")
                else f"(f)ocus {action} (s)top"
            )
        else:
            hint_text = self.COMMAND_HINT_TEXT
            item = self._selected_item()
            if item is not None and _is_todo_item(item, self._todo_repository):
                hint_text = hint_text.replace("(d)ispatch", "(d)one")
        hint = Text(hint_text)
        for match in re.finditer(r"\((.)\)", hint.plain):
            hint.stylize("bold", match.start() + 1, match.end() - 1)
        if self._search_filter:
            hint.stylize("bold", 0, len(self.SEARCH_HINT_TEXT))
        return hint

    def _sync_table(self, *, focus_item: WorkItem | None = None) -> None:
        table = self.query_one("#work-items", DataTable)
        table.cursor_type = "row"
        scroll_x, scroll_y = table.scroll_x, table.scroll_y
        previous_row = table.cursor_row
        row_y = table._get_row_region(previous_row).y - scroll_y if table.row_count else -1
        selection_visible = table.header_height <= row_y < table.size.height
        explicit_focus = focus_item is not None
        if focus_item is None:
            focus_item = self._selected_item()
        listed_items = self._work_items
        if self._session is not None:
            listed_items = dashboard_items(listed_items, self._session.config.excluded_repositories)
        self._listed_item_count = len(listed_items)
        matched_items = [item for item in listed_items if self._matches_filter(item)]
        type_width = max(
            (
                len(str(_type_column(item, bold=False, todo_repository=self._todo_repository)))
                for item in matched_items
            ),
            default=4,
        )
        repo_width = max((cell_len(_repo_column(item)) for item in matched_items), default=4)
        update_width = max(
            (
                len(f"{max(0, (self._now_utc - _to_utc(item.updated_at)).days)}d")
                for item in matched_items
            ),
            default=7,
        )
        title_width = max(
            1,
            (table.size.width or self.size.width)
            - 1
            - 10
            - max(4, type_width)
            - max(4, repo_width)
            - max(7, update_width),
        )
        widths = (max(4, type_width), max(4, repo_width), title_width, max(7, update_width))
        columns = ("type", "repo", "title", "last_update")
        if not table.columns:
            for label, key, width in zip(
                ("Type", "Repo", "Title", "Updated"), columns, widths, strict=True
            ):
                table.add_column(label, key=key, width=width)
        else:
            for key, width in zip(columns, widths, strict=True):
                table.columns[key].width = width

        keys = {f"{item.item_type.value}:{item.repo}#{item.number}" for item in matched_items}
        for key in list(table.rows):
            if key.value not in keys and key in table.rows:
                table.remove_row(key)
        cutoff = self._now_utc - timedelta(hours=24)
        issue_rows = (
            {
                self._item_identity(item)
                for item in matched_items
                if item.item_type == WorkItemType.ISSUE
            }
            if self._session is not None and self._current_autodispatch
            else set()
        )
        current_without_rows = self._current_autodispatch - issue_rows
        order = {}
        for index, item in enumerate(matched_items):
            key = f"{item.item_type.value}:{item.repo}#{item.number}"
            bold = _to_utc(item.updated_at) >= cutoff
            days = max(0, (self._now_utc - _to_utc(item.updated_at)).days)
            title = self._title_cell(item, current_without_rows, title_width)
            cells = (
                _type_column(item, bold=bold, todo_repository=self._todo_repository),
                Text(_repo_column(item), style="bold") if bold else _repo_column(item),
                title,
                Text(f"{days}d", style="bold") if bold else f"{days}d",
            )
            order[id(title)] = index
            if key in table.rows:
                for column, value in zip(columns, cells, strict=True):
                    if key in table.rows:
                        table.update_cell(key, column, value)
            else:
                table.add_row(*cells, key=key)
        table.sort("title", key=lambda title: order[id(title)])
        self._sorted_work_items = matched_items
        if matched_items:
            target_row = previous_row
            if focus_item is not None:
                identity = (focus_item.item_type, focus_item.repo, focus_item.number)
                target_row = next(
                    (
                        i
                        for i, item in enumerate(matched_items)
                        if (item.item_type, item.repo, item.number) == identity
                    ),
                    previous_row,
                )
            target_row = min(max(target_row, 0), len(matched_items) - 1)
            table.move_cursor(row=target_row, scroll=False)
            if (
                focus_item is not None
                and (explicit_focus or selection_visible)
                and (
                    matched_items[target_row].item_type,
                    matched_items[target_row].repo,
                    matched_items[target_row].number,
                )
                == (focus_item.item_type, focus_item.repo, focus_item.number)
            ):
                table.call_after_refresh(table.move_cursor, scroll=True)
            else:
                # Textual's cursor watcher may scroll after the next refresh even with scroll=False.
                table.scroll_to(x=scroll_x, y=scroll_y, animate=False, force=True)
                table.call_after_refresh(
                    table.scroll_to, x=scroll_x, y=scroll_y, animate=False, force=True
                )
        self.query_one("#command-footer", Static).update(self._command_hint())

    def _selected_item(self) -> WorkItem | None:
        table = self.query_one("#work-items", DataTable)
        if (
            table.cursor_row is None
            or table.cursor_row < 0
            or table.cursor_row >= len(self._sorted_work_items)
        ):
            return None
        return self._sorted_work_items[table.cursor_row]

    def _run_after_dialog(self, callback: Callable[[], Awaitable[None]]) -> None:
        async def _runner() -> None:
            # Let Textual finish removing the choice/input modal before
            # starting the next progress/error flow. Without this handoff
            # a fast subprocess failure can report behind the still-visible
            # dialog the user just acted on.
            await asyncio.sleep(0)
            await callback()

        asyncio.create_task(_runner())

    async def _run_with_busy_screen(
        self,
        *,
        message: str,
        callback: Callable[[], _CallbackResult],
    ) -> _CallbackResult:
        busy_screen = BusyScreen(message=message)
        await self.push_screen(busy_screen)
        try:
            return await asyncio.to_thread(callback)
        finally:
            if self.screen is busy_screen:
                removal = self.pop_screen()
                if inspect.isawaitable(removal):
                    await removal
                else:
                    await asyncio.sleep(0)

    def _choice_tool_label(self, choices: Sequence[WorkdashAgentChoice], agent: str) -> str:
        return next((choice.tool_label for choice in choices if choice.agent == agent), agent)

    async def action_search_items(self) -> None:
        if self._search_filter:
            self._search_filter = ""
            self._sync_table()
            self._update_status(f"Search cleared; {self._listed_item_count} item(s) shown.")
            return

        def _on_dialog_result(query: str | None) -> None:
            if not query:
                return
            self._search_filter = query
            self._sync_table()
            self._update_status(
                f"Search matched {len(self._sorted_work_items)} of {self._listed_item_count} item(s)."
            )

        await self.push_screen(SearchDialog(), callback=_on_dialog_result)

    async def action_view_item(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None:
            self._update_status("View skipped.")
            return

        def _on_dialog_result(choice: str | None) -> None:
            if choice == "v":
                self._run_after_dialog(lambda: self._perform_view(selected_item))
            elif choice == "o":
                self._run_after_dialog(self.action_open_link)

        await self.push_screen(ViewDialog(), callback=_on_dialog_result)

    async def _perform_view(self, item: WorkItem) -> None:
        """Show ``item`` as a document in its own viewer pane."""
        if self._view_callback is None:
            self._update_status("View skipped.")
            return
        try:
            await self._run_with_busy_screen(
                message="Opening viewer...",
                callback=lambda: self._view_callback(item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"View failed: {error}")
            self.notify(f"View failed: {error}", severity="error", timeout=10, markup=False)
            return
        self._update_status(f"Opened viewer for {item.item_type.value} {item.repo}#{item.number}.")

    async def action_open_link(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None or self._open_callback is None:
            self._update_status("Open skipped.")
            return
        try:
            await self._run_with_busy_screen(
                message="Opening link...",
                callback=lambda: self._open_callback(selected_item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Open failed: {error}")
            self.notify(f"Open failed: {error}", severity="error", timeout=10)
            return
        self._update_status(
            f"Opened {selected_item.item_type.value} {selected_item.repo}#{selected_item.number}."
        )

    async def action_refresh_items(self) -> None:
        if self._refresh_callback is None:
            self._update_status("Refresh skipped.")
            return
        try:
            refreshed = await self._run_with_busy_screen(
                message="Refreshing work items...",
                callback=self._refresh_callback,
            )
            if self._session is not None:
                self.refresh_from_session()
            elif (
                isinstance(refreshed, tuple)
                and len(refreshed) == 2
                and isinstance(refreshed[1], dict)
            ):
                self._work_items = list(refreshed[0])
                self._suggestion_markers = dict(refreshed[1])
            else:
                self._work_items = list(refreshed)
            if self._session is None:
                self._set_items(self._work_items, self._suggestion_markers)
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Refresh failed: {error}")
            self.notify(f"Refresh failed: {error}", severity="error", timeout=10)
            return
        self._update_status(f"Refreshed {self._listed_item_count} item(s).")

    async def action_analyze_item(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None or self._analyze_callback is None:
            self._update_status("Analyze skipped.")
            return
        dialog = AnalyzeDialog(
            item=selected_item,
            now_utc=self._now_utc,
            choices=self._analyze_choices,
        )

        def _on_dialog_result(choice: str | None) -> None:
            if choice is not None:
                self._run_after_dialog(lambda: self._perform_analysis(selected_item, choice))

        await self.push_screen(dialog, callback=_on_dialog_result)

    def _session_analysis_url(self, item: WorkItem) -> str | None:
        """Return the server analysis URL for ``item`` when the shared session is known."""

        session = self._session
        if session is None:
            return None
        return session.analysis_url(item)

    async def _perform_analysis(self, item: WorkItem, choice: str) -> None:
        """Execute analysis after the user picks a tool from the dialog."""

        tool_label = (
            "cached"
            if choice == "cached"
            else self._choice_tool_label(self._analyze_choices, choice)
        )
        busy_message = (
            "Loading analysis..." if choice == "cached" else f"Analyzing with {tool_label}..."
        )
        try:
            analysis_path = await self._run_with_busy_screen(
                message=busy_message,
                callback=lambda c=choice: self._analyze_callback(item, c),
            )
            if choice != "cached":
                self._sync_table()
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Analyze failed: {error}")
            self.notify(f"Analyze failed: {error}", severity="error", timeout=10, markup=False)
            return
        if analysis_path is not None:
            # An item URL names its own launch item, but a targeted todo has no URL for
            # that, so its Workdash ID names the todo the viewer resolves.
            item_target = format_work_item_id(item) if item.todo_target is not None else item.url
            try:
                self._open_markdown_callback(analysis_path, item_target)
            except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
                self._update_status(f"Failed to open analysis: {error}")
                self.notify(f"Failed to open analysis: {error}", severity="error", timeout=10)
                return
        item_label = f"{item.item_type.value} {item.repo}#{item.number}"
        if choice == "cached":
            self._update_status(f"Opened analysis for {item_label}.")
        else:
            self._update_status(f"Analyzed {item_label} with {tool_label}.")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if self.query("#command-footer") and self.query("#work-items"):
            self.query_one("#command-footer", Static).update(self._command_hint())

    def action_toggle_automerge(self) -> None:
        if not self.query_one("#autodispatch-scroll", VerticalScroll).has_focus:
            self._update_status(
                "Automerge toggles only for a session selected in the progress section."
            )
            return
        entries = self._progress_entries[self._progress_index : self._progress_index + 1]
        if not entries or entries[0].get("standalone"):
            self._update_status("No autodispatch session for selected work.")
            return
        entry = entries[0]
        try:
            enabled = self._session.toggle_automerge(str(entry["id"]))
        except (KeyError, RuntimeError) as error:
            self._update_status(f"Automerge toggle failed: {error}")
            return
        # The cached snapshot carries the toggle until the next poll replaces it.
        entry["automerge"] = enabled
        self._update_status(
            f"Automerge {'enabled' if enabled else 'disabled'} for {entry['scope']} ({entry['id']})."
            + (" A merge already in progress may still complete." if not enabled else "")
        )
        self._update_autodispatch_progress(self._autodispatch_sessions)
        self.query_one("#command-footer", Static).update(self._command_hint())

    async def action_dispatch_item(self) -> None:
        if self.query_one("#autodispatch-scroll", VerticalScroll).has_focus:
            return
        item = self._selected_item()
        if item is None or self._session is None:
            self._update_status("Dispatch skipped.")
            return
        if _is_todo_item(item, self._todo_repository):
            await self._close_todo(item)
            return
        if item.kind != WorkItemKind.AUTHORED_PR and item.item_type != WorkItemType.ISSUE:
            self._update_status("Dispatch is only available for issues and authored pull requests.")
            return

        analyze_agents = self._session.config.configured_analyze_agents()
        agents = [
            name for name in self._session.config.configured_code_agents() if name in analyze_agents
        ]
        choices = [
            WorkdashAgentChoice(str(i), name, name, name) for i, name in enumerate(agents, 1)
        ]

        def on_choice(choice: str | None) -> None:
            if choice is not None:
                self._run_after_dialog(lambda: self._choose_dispatch_automerge(item, choice))

        await self.push_screen(ReviewDialog(choices=choices, dispatch=True), callback=on_choice)

    async def _close_todo(self, item: WorkItem) -> None:
        """Close the todo issue behind a TD row and drop it from the list."""

        try:
            result = await self._run_with_busy_screen(
                message="Closing todo...",
                callback=lambda: self._session.close_todo(item=format_work_item_id(item)),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            message = f"Close failed: {error}"
            self._update_status(message)
            self.notify(message, severity="error", timeout=10)
            return
        self.refresh_from_session()
        self._update_status(f"Closed todo {result['item_id']}.")

    async def _choose_dispatch_automerge(self, item: WorkItem, agent: str) -> None:
        def on_choice(automerge: bool | None) -> None:
            if automerge is not None:
                self._run_after_dialog(
                    lambda: self._start_dashboard_dispatch(item, agent, automerge)
                )

        await self.push_screen(YesNoDialog("Enable automerge?"), callback=on_choice)

    async def _start_dashboard_dispatch(
        self, item: WorkItem, agent: str, automerge: bool = False
    ) -> None:
        try:
            started = await self._run_with_busy_screen(
                message="Starting autodispatch...",
                callback=lambda: self._session.start_autodispatch_for_item(
                    item, agent=agent, automerge=automerge
                ),
            )
        except Exception as error:
            self._update_status(f"Dispatch failed: {error}")
            self.notify(f"Dispatch failed: {error}", severity="error", timeout=10)
            return
        if started is None:
            self._update_status("Cannot dispatch a pull request without a linked issue.")
            self.notify("Cannot dispatch a pull request without a linked issue.", severity="error")
            return
        self._queue_dispatch_notice(str(started["id"]), str(started["scope"]))

    async def action_show_branchdiff(self, item: WorkItem | None = None) -> None:
        """Launch branchdiff command in a new zellij pane for ``item``.

        Ensures the worktree exists, then spawns `workdash branchdiff`
        as a standalone command. Workdash doesn't handle the diff itself.

        :param WorkItem item: the target item, defaulting to the current selection.
        """
        selected_item = item if item is not None else self._selected_item()
        if selected_item is None:
            self._update_status("No item selected for diff.")
            return

        # Ensure worktree exists
        if self._worktree_callback is None:
            self._update_status("Worktree not configured.")
            return

        try:
            repo_path = await self._run_with_busy_screen(
                message="Preparing worktree for diff...",
                callback=lambda: self._worktree_callback(selected_item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Worktree setup failed: {error}")
            self.notify(f"Worktree setup failed: {error}", severity="error", timeout=10)
            return

        # Launch branchdiff in a new zellij pane
        try:
            await self._run_with_busy_screen(
                message="Opening diff viewer...",
                callback=lambda: launch_branchdiff_context(
                    repo_path,
                    selected_item,
                    github_client=self._session.backend.github_client if self._session else None,
                ),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Failed to open diff: {error}")
            self.notify(f"Failed to open diff: {error}", severity="error", timeout=10)
            return

        self._update_status(
            f"Opened diff for {selected_item.item_type.value} "
            f"{selected_item.repo}#{selected_item.number}."
        )

    async def action_launch_code(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None:
            self._update_status("Code launch skipped.")
            return
        if self._session is not None:
            pane_id = await self._existing_agent_pane(selected_item)
            if pane_id is not None:
                await self._focus_pane(pane_id)
                return

        def _on_dialog_result(choice: str | None) -> None:
            if choice is None:
                return
            if choice == ":terminal":
                self._run_after_dialog(lambda: self.action_open_terminal(selected_item))
            elif choice == ":review":
                self._run_after_dialog(lambda: self._choose_review_agent(selected_item))
            else:
                self._run_after_dialog(lambda: self._choose_code_autostart(selected_item, choice))

        await self.push_screen(CodeDialog(choices=self._code_choices), callback=_on_dialog_result)

    async def _choose_code_autostart(self, item: WorkItem, agent: str) -> None:
        def on_choice(autostart: bool | None) -> None:
            if autostart is not None:
                self._run_after_dialog(lambda: self._perform_launch(item, agent, autostart))

        await self.push_screen(YesNoDialog("Autostart?"), callback=on_choice)

    async def action_launch_edit(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None:
            self._update_status("Edit launch skipped.")
            return

        def _on_dialog_result(choice: str | None) -> None:
            if choice is None:
                return
            if choice == BRANCHDIFF_EDITOR:
                self._run_after_dialog(lambda: self.action_show_branchdiff(selected_item))
            else:
                self._run_after_dialog(lambda: self._perform_edit(selected_item, choice))

        await self.push_screen(EditDialog(choices=self._edit_choices), callback=_on_dialog_result)

    async def _perform_edit(self, item: WorkItem, editor: str) -> None:
        """Open the chosen editor after the user picks from the edit dialog."""

        if self._edit_callback is None:
            self._update_status("Edit launch skipped.")
            return
        tool_label = next(
            (choice.label for choice in self._edit_choices if choice.name == editor), editor
        )
        try:
            await self._run_with_busy_screen(
                message=f"Opening {tool_label}...",
                callback=lambda: self._edit_callback(item, editor),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Edit failed: {error}")
            self.notify(f"Edit failed: {error}", severity="error", timeout=10, markup=False)
            return
        self._update_status(
            f"Opened {tool_label} for {item.item_type.value} {item.repo}#{item.number}."
        )

    async def _perform_launch(self, item: WorkItem, choice: str, autostart: bool = False) -> None:
        """Execute coding tool launch after the user picks from the dialog."""

        if self._launch_callback is None:
            self._update_status("Code launch skipped.")
            return
        tool_label = self._choice_tool_label(self._code_choices, choice)
        try:
            result = await self._run_with_busy_screen(
                message=f"Launching {tool_label}...",
                callback=lambda c=choice, a=autostart: self._launch_callback(item, c, a),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Launch failed: {error}")
            self.notify(f"Launch failed: {error}", severity="error", timeout=10, markup=False)
            return
        if result["status"] == "already_running":
            await self._focus_pane(str(result["pane_id"]))
            return
        self._update_status(
            f"Launched {tool_label} for {item.item_type.value} {item.repo}#{item.number}."
        )

    async def _choose_review_agent(self, item: WorkItem) -> None:
        """Ask which analysis agent reviews ``item``, then start the review."""

        def _on_dialog_result(choice: str | None) -> None:
            if choice is not None:
                self._run_after_dialog(lambda: self._perform_review(item, choice))

        await self.push_screen(
            ReviewDialog(choices=self._analyze_choices), callback=_on_dialog_result
        )

    async def _perform_review(self, item: WorkItem, choice: str) -> None:
        """Review the pull request after the user picks an analysis agent."""

        if self._review_callback is None:
            self._update_status("Review skipped.")
            return
        tool_label = self._choice_tool_label(self._analyze_choices, choice)
        item_label = f"{item.item_type.value} {item.repo}#{item.number}"
        try:
            result = await self._run_with_busy_screen(
                message=f"Reviewing with {tool_label}...",
                callback=lambda c=choice: self._review_callback(item, c),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Review failed: {error}")
            self.notify(f"Review failed: {error}", severity="error", timeout=10, markup=False)
            return
        if result["status"] == "nothing_to_review":
            self._update_status(f"Nothing to review for {item_label}.")
            return
        # A repeated request waits on the running review, whose agent may differ.
        reviewed_label = self._choice_tool_label(self._analyze_choices, str(result["agent"]))
        self._update_status(f"Reviewed {item_label} with {reviewed_label}.")

    async def _existing_agent_pane(self, item: WorkItem) -> str | None:
        """Return the pane ID of the live agent pane for ``item``, if one exists.

        The server ties agent panes to work items by their launch title, so a
        pane opened by ``code`` or by autodispatch is found alike.
        """
        try:
            panes = (await asyncio.to_thread(self._session.info, panes="work"))["panes"]
        except Exception:  # noqa: BLE001 - a failed pane check must not block launching
            return None
        item_id = format_work_item_id(item)
        for pane in panes:
            if pane.get("kind") == "agent" and pane.get("item") == item_id and pane.get("pane_id"):
                return str(pane["pane_id"])
        return None

    async def _focus_pane(self, pane_id: str) -> None:
        """Focus a Zellij pane by its ID."""
        if not pane_id or self._focus_callback is None:
            self._update_status("Cannot focus pane: no pane ID or callback.")
            return
        try:
            await self._run_with_busy_screen(
                message="Focusing pane...",
                callback=lambda: self._focus_callback(pane_id),
            )
            self._update_status(f"Focused pane {pane_id}.")
        except Exception as error:
            self._update_status(f"Failed to focus pane: {error}")
            self.notify(f"Failed to focus pane: {error}", severity="error", timeout=10)

    async def action_open_terminal(self, item: WorkItem | None = None) -> None:
        """Open a terminal for ``item``, reusing its live pane when one exists.

        :param WorkItem item: the target item, defaulting to the current selection.
        """
        selected_item = item if item is not None else self._selected_item()
        if selected_item is None or self._terminal_callback is None:
            self._update_status("Terminal launch skipped.")
            return
        if self._session is not None:
            try:
                panes = await self._run_with_busy_screen(
                    message="Checking terminal panes...",
                    callback=lambda: self._session.get_terminal_panes_for_item(selected_item),
                )
            except Exception:  # noqa: BLE001 - reusing a terminal is advisory
                panes = []
            if panes:
                await self._focus_pane(str(panes[0]["pane_id"]))
                return
        try:
            await self._run_with_busy_screen(
                message="Opening terminal...",
                callback=lambda: self._terminal_callback(selected_item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Terminal failed: {error}")
            self.notify(f"Terminal failed: {error}", severity="error", timeout=10)
            return
        self._update_status(
            f"Opened terminal for {selected_item.item_type.value} {selected_item.repo}#{selected_item.number}."
        )

    async def action_track_item(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None:
            self._update_status("Track skipped.")
            return

        def _on_dialog_result(choice: str | None) -> None:
            if choice == "i":
                self._run_after_dialog(self.action_include_item)
            elif choice == "w":
                self._run_after_dialog(self.action_capture_todo)
            elif choice == "p":
                self._run_after_dialog(lambda: self._perform_toggle_pin(selected_item))

        await self.push_screen(TrackDialog(pinned=selected_item.pinned), callback=_on_dialog_result)

    async def _perform_toggle_pin(self, item: WorkItem) -> None:
        """Toggle the stored pin for ``item`` and move it to its place in the list."""

        if self._pin_callback is None:
            self._update_status("Pin skipped.")
            return
        try:
            pinned = await self._run_with_busy_screen(
                message="Toggling pin...",
                callback=lambda: self._pin_callback(item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self._update_status(f"Pin failed: {error}")
            self.notify(f"Pin failed: {error}", severity="error", timeout=10, markup=False)
            return
        self._work_items = sorted(
            self._work_items, key=lambda entry: (entry.pinned, entry.updated_at), reverse=True
        )
        self._sync_table(focus_item=item)
        item_label = f"{item.item_type.value} {item.repo}#{item.number}"
        self._update_status(f"{'Pinned' if pinned else 'Unpinned'} {item_label}.")

    async def action_include_item(self) -> None:
        if self._include_callback is None:
            self._update_status("Include skipped.")
            return
        dialog = IncludeDialog()

        def _on_dialog_result(normalized_url: str | None) -> None:
            if normalized_url is not None:
                self._run_after_dialog(lambda: self._perform_include(normalized_url))

        await self.push_screen(dialog, callback=_on_dialog_result)

    async def _perform_include(self, url: str) -> None:
        """Fetch the pasted URL and fold the item into the visible list."""

        if not url:
            self._update_status("No URL provided.")
            self.notify("No URL provided.", severity="warning", timeout=10)
            return
        existing_identities = {
            (item.item_type, item.repo, item.number) for item in self._work_items
        }
        try:
            result = await self._run_with_busy_screen(
                message="Including work item...",
                callback=lambda: self._include_callback(url, existing_identities),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            message = f"Failed to persist URL: {error}"
            self._update_status(message)
            self.notify(message, severity="error", timeout=10)
            return
        if result.invalid:
            self._update_status(f"Invalid URL: {url}")
            self.notify(f"Invalid URL: {url}", severity="error", timeout=10)
            return
        if result.transient_failure:
            message = "GitHub unreachable — URL not saved. Try again later."
            self._update_status(message)
            self.notify(message, severity="error", timeout=10)
            return
        if self._session is not None:
            self.refresh_from_session()
        if result.duplicate_identity is not None:
            item_type, repo, number = result.duplicate_identity
            existing = next(
                (
                    item
                    for item in self._work_items
                    if item.item_type == item_type and item.repo == repo and item.number == number
                ),
                None,
            )
            if existing is None:
                self._update_status("Included item is no longer on the dashboard.")
                return
            existing.included = True
            self._search_filter = ""
            self._sync_table(focus_item=existing)
            outcome = (
                "moved cursor" if self._selected_item() is existing else "repository is excluded"
            )
            self._update_status(
                f"Already tracking {existing.item_type.value} "
                f"{existing.repo}#{existing.number}; {outcome}."
            )
            return
        fetched_item = result.fetched_item
        assert fetched_item is not None  # IncludeResult invariant
        existing = next(
            (
                item
                for item in self._work_items
                if item.item_type == fetched_item.item_type
                and item.repo == fetched_item.repo
                and item.number == fetched_item.number
            ),
            None,
        )
        if existing is None and self._session is not None:
            self._update_status("Included item is no longer on the dashboard.")
            if result.linked_issues_unavailable:
                self.notify(
                    "Linked issues unavailable; refresh the dashboard to retry.",
                    severity="warning",
                    timeout=10,
                )
            return
        if existing is None:
            self._work_items.append(fetched_item)
            self._work_items.sort(key=lambda item: (item.pinned, item.updated_at), reverse=True)
            # Suggestion markers depend on the full item set; recompute so any
            # newer/better candidate is highlighted correctly on the next render.
            self._suggestion_markers = compute_suggestion_markers(self._work_items)
            existing = fetched_item
        self._search_filter = ""
        self._sync_table(focus_item=existing)
        self._update_status(
            f"Included {fetched_item.item_type.value} {fetched_item.repo}#{fetched_item.number}."
        )
        if result.linked_issues_unavailable:
            message = "Linked issues unavailable; refresh the dashboard to retry."
            self._update_status(message)
            self.notify(message, severity="warning", timeout=10)

    async def action_capture_todo(self) -> None:
        if self._todo_callback is None:
            self._update_status("Todo skipped.")
            return
        dialog = TodoDialog()

        def _on_dialog_result(entry: tuple[str, str] | None) -> None:
            if entry is not None:
                self._run_after_dialog(lambda: self._perform_todo(entry[0], entry[1]))

        await self.push_screen(dialog, callback=_on_dialog_result)

    async def _perform_todo(self, text: str, target: str) -> None:
        """Capture a todo and fold the new item into the visible list."""

        try:
            result = await self._run_with_busy_screen(
                message="Capturing todo...",
                callback=lambda: self._todo_callback(text, target or None),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            message = f"Todo failed: {error}"
            self._update_status(message)
            self.notify(message, severity="error", timeout=10)
            return
        self.refresh_from_session()
        self._update_status(f"Captured todo {result['item_id']}.")

    def action_quit_app(self) -> None:
        self.exit()
