"""Textual list view for work items."""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, TypeVar

from rich.cells import cell_len
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Input, Static, TextArea

from ..backend import IncludeResult, compute_suggestion_markers
from ..config import WorkdashAgentChoice
from ..control.session import format_work_item_id
from ..editors import BRANCHDIFF_EDITOR, EditorChoice
from ..launcher import (
    launch_branchdiff_context,
    open_in_browser,
    open_markdown,
)
from ..models import (
    WorkItem,
    WorkItemType,
    ci_status_symbol,
    display_repo,
    format_type_label,
)
from ..repo_resolver import dashboard_items
from .autodispatch import AutodispatchPanel
from .dialogs import ReviewDialog, YesNoDialog

SuggestionMarkers = dict[tuple[WorkItemType, str, int], str]
RefreshCallbackResult = Sequence[WorkItem] | tuple[Sequence[WorkItem], SuggestionMarkers]
AnalyzeCallbackResult = str | None
_CallbackResult = TypeVar("_CallbackResult")
# The Repo column is capped at this reference name so the title keeps more room.
_MAX_REPO_WIDTH = 15
_TYPE_CODES = {"ISSUE": "IS", "PR": "PR", "REVIEW": "RV", "CHECK": "VR"}

if TYPE_CHECKING:
    from ..control.session import WorkdashSession


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(UTC)
    return dt.replace(tzinfo=UTC)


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
    code = ("TD" if _is_todo(item, todo_repository) else _TYPE_CODES[label.removesuffix("+")]) + (
        "+" if item.included else ""
    )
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


@dataclass(frozen=True)
class AnalyzeChoice:
    """The analysis action chosen in the analyze dialog."""

    kind: Literal["view", "perform"]
    agent: str | None = None  # None for "view"


def format_analysis_age(age: timedelta) -> str:
    """Format a cached analysis age compactly: <1h, 3h, 2d, 11d."""

    hours = int(age.total_seconds() // 3600)
    if hours < 1:
        return "<1h"
    if hours < 24:
        return f"{hours}h"
    return f"{age.days}d"


class AnalyzeDialog(ModalScreen[AnalyzeChoice | None]):
    """Two-level modal menu: pick an analysis action, then an agent."""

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
        self._level = 1

    @property
    def _item_kind(self) -> str:
        return "PR" if self._item.item_type is WorkItemType.PR else "issue"

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="analyze-shell"):
            if self._level == 1:
                yield Static("Analyze", classes="analyze-line")
                if self._item.analyzed_at is not None:
                    age = format_analysis_age(self._now_utc - self._item.analyzed_at)
                    yield Static(
                        f"  (v) View current analysis [{age} old]",
                        classes="analyze-line",
                        markup=False,
                    )
                yield Static(
                    f"  (a) Perform {self._item_kind} analysis",
                    classes="analyze-line",
                    markup=False,
                )
                yield Static("  (Esc) Cancel", classes="analyze-line", markup=False)
            else:
                yield Static(
                    f"Perform {self._item_kind} analysis with:",
                    classes="analyze-line",
                    markup=False,
                )
                for choice in self._choices:
                    yield Static(
                        f"  ({choice.key}) {choice.agent}",
                        classes="analyze-line",
                        markup=False,
                    )
                if not self._choices:
                    yield Static(
                        "  No analysis agents configured.",
                        classes="analyze-line",
                        markup=False,
                    )
                yield Static("  (Esc) Back", classes="analyze-line", markup=False)

    async def on_key(self, event) -> None:
        # Handle every key on the dialog's own pump so keys apply in arrival
        # order: a digit batched with "a" must see the new level, not the stale one.
        if self._level == 1:
            if event.key == "a":
                event.stop()
                self._level = 2
                await self.recompose()
            elif event.key == "v":
                event.stop()
                if self._item.analyzed_at is not None:
                    self.dismiss(AnalyzeChoice(kind="view"))
            elif event.key == "escape":
                event.stop()
                self.dismiss(None)
            return
        choice = self._choices_by_key.get(event.key)
        if choice is not None:
            event.stop()
            self.dismiss(AnalyzeChoice(kind="perform", agent=choice.agent))
        elif event.key == "escape":
            event.stop()
            self._level = 1
            await self.recompose()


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


class TodoDialog(ModalScreen[tuple[str, str, str | None] | None]):
    """Modal dialog that accepts a todo text and an optional target repository."""

    DEFAULT_CSS = """
        #todo-shell {
            align: center middle;
            width: 70;
            max-width: 100%;
            height: auto;
            max-height: 100%;
            border: solid $accent;
            background: $surface;
            padding: 1 2;
        }
        #todo-body {
            height: 6;
        }
        #todo-text, #todo-target {
            width: 100%;
        }
        """
    BINDINGS = [("escape", "cancel", "Cancel"), ("ctrl+s", "submit", "Submit")]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="todo-shell"):
            yield Static("What do you want to remember?")
            yield Input(placeholder="Fix the flaky test", id="todo-text")
            yield Static("Body (optional, Markdown):")
            yield TextArea(id="todo-body")
            yield Static("Target repository (optional):")
            yield Input(placeholder="owner/repo", id="todo-target")
            yield Static("(Enter on title/target or Ctrl+S to confirm, Esc to cancel)")

    def on_mount(self) -> None:
        self.query_one("#todo-text", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.action_submit()

    def action_submit(self) -> None:
        self.dismiss(
            (
                self.query_one("#todo-text", Input).value.strip(),
                self.query_one("#todo-target", Input).value.strip(),
                self.query_one("#todo-body", TextArea).text or None,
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
    BINDINGS = [("d", "app.dispatch_item", "Done or dispatch")]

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
    # Dashboard commands remain available from the table and progress.
    BINDINGS = [
        ("/", "app.search_items", "Search"),
        ("v", "app.view_item", "View"),
        ("r", "app.refresh_items", "Refresh"),
        ("a", "app.analyze_item", "Analyze"),
        ("c", "app.launch_code", "Code"),
        ("e", "app.launch_edit", "Edit"),
        ("t", "app.track_item", "Track"),
    ]

    @on(events.ScreenSuspend)
    @on(events.ScreenResume)
    def _on_dashboard_activation_changed(self) -> None:
        self.app.autodispatch_panel.dashboard_activation_changed()


class WorkdashApp(App[None]):
    """Main Textual app shell."""

    TITLE = "workdash"
    DEFAULT_CSS = """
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
    BINDINGS = [("q", "quit_app", "Quit")]

    def on_resize(self, event: events.Resize) -> None:
        self._reserve_table_space()

    def _reserve_table_space(self) -> None:
        table = self.query_one("#work-items", DataTable)
        self.autodispatch_panel.limit_scroll_height(
            self.size.height - 4 - int(table.show_horizontal_scrollbar)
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
        todo_callback: Callable[[str, str | None, str | None], dict[str, object]] | None = None,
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
        self.autodispatch_panel = AutodispatchPanel(session)
        self._status_message = "Ready."
        self._current_autodispatch: set[tuple[str, int] | str] = set()
        self._pending_autodispatch: set[str] = set()
        self._autodispatch_refreshing = False
        self._busy_screen: BusyScreen | None = None

    def get_default_screen(self) -> Screen:
        return DashboardScreen(id="_default")

    def compose(self) -> ComposeResult:
        yield self.autodispatch_panel
        yield WorkItemsTable(id="work-items")
        yield Static(self.COMMAND_HINT_TEXT, id="command-footer")
        yield Static(self._status_message, id="status-footer", markup=False)

    def on_mount(self) -> None:
        self.query_one("#work-items", DataTable).focus()
        if self._session is not None:
            self.set_interval(0.2, self._sync_busy_screen)
            self.refresh_from_session()
        else:
            self._sync_table()
        self.update_status(f"Loaded {self._listed_item_count} item(s).")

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

    @on(AutodispatchPanel.ItemsChanged)
    def _on_autodispatch_items_changed(self, message: AutodispatchPanel.ItemsChanged) -> None:
        current = {self._session._scope_identity(target) for target in message.current}
        if current != self._current_autodispatch:
            self._current_autodispatch = current
            self._sync_table()
        self._pending_autodispatch.update(message.completed)
        if self._pending_autodispatch and not self._autodispatch_refreshing:
            self._autodispatch_refreshing = True
            asyncio.create_task(self._refresh_autodispatch_items())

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
                    self.update_status(f"Autodispatch refresh failed: {error}")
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

    def update_status(self, message: str) -> None:
        """Set the shared dashboard status line, even while a modal is open."""
        self._status_message = message
        self.query_one("#status-footer", Static).update(message)

    @on(events.DescendantFocus)
    @on(events.DescendantBlur)
    def _show_table_actions(self) -> None:
        footer = self.query_one("#command-footer", Static)
        footer.display = not self.autodispatch_panel.has_focus_within

    def _command_hint(self) -> Text:
        item = self._selected_item()
        hint_text = self.COMMAND_HINT_TEXT
        if item is not None and _is_todo(item, self._todo_repository):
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

    def run_after_dialog(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Schedule the next UI action after a dismiss callback yields to Textual."""

        async def _runner() -> None:
            await asyncio.sleep(0)
            await callback()

        asyncio.create_task(_runner())

    async def run_with_busy_screen(
        self,
        *,
        message: str,
        callback: Callable[[], _CallbackResult],
    ) -> _CallbackResult:
        """Run blocking work off the UI thread with a temporary busy screen."""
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
            self.update_status(f"Search cleared; {self._listed_item_count} item(s) shown.")
            return

        def _on_dialog_result(query: str | None) -> None:
            if not query:
                return
            self._search_filter = query
            self._sync_table()
            self.update_status(
                f"Search matched {len(self._sorted_work_items)} of {self._listed_item_count} item(s)."
            )

        await self.push_screen(SearchDialog(), callback=_on_dialog_result)

    async def action_view_item(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None:
            self.update_status("View skipped.")
            return

        def _on_dialog_result(choice: str | None) -> None:
            if choice == "v":
                self.run_after_dialog(lambda: self._perform_view(selected_item))
            elif choice == "o":
                self.run_after_dialog(self.action_open_link)

        await self.push_screen(ViewDialog(), callback=_on_dialog_result)

    async def _perform_view(self, item: WorkItem) -> None:
        """Show ``item`` as a document in its own viewer pane."""
        if self._view_callback is None:
            self.update_status("View skipped.")
            return
        try:
            await self.run_with_busy_screen(
                message="Opening viewer...",
                callback=lambda: self._view_callback(item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"View failed: {error}")
            self.notify(f"View failed: {error}", severity="error", timeout=10, markup=False)
            return
        self.update_status(f"Opened viewer for {item.item_type.value} {item.repo}#{item.number}.")

    async def action_open_link(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None or self._open_callback is None:
            self.update_status("Open skipped.")
            return
        try:
            await self.run_with_busy_screen(
                message="Opening link...",
                callback=lambda: self._open_callback(selected_item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Open failed: {error}")
            self.notify(f"Open failed: {error}", severity="error", timeout=10)
            return
        self.update_status(
            f"Opened {selected_item.item_type.value} {selected_item.repo}#{selected_item.number}."
        )

    async def action_refresh_items(self) -> None:
        if self._refresh_callback is None:
            self.update_status("Refresh skipped.")
            return
        try:
            refreshed = await self.run_with_busy_screen(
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
            self.update_status(f"Refresh failed: {error}")
            self.notify(f"Refresh failed: {error}", severity="error", timeout=10)
            return
        self.update_status(f"Refreshed {self._listed_item_count} item(s).")

    async def action_analyze_item(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None or self._analyze_callback is None:
            self.update_status("Analyze skipped.")
            return
        dialog = AnalyzeDialog(
            item=selected_item,
            now_utc=self._now_utc,
            choices=self._analyze_choices,
        )

        def _on_dialog_result(choice: AnalyzeChoice | None) -> None:
            if choice is not None:
                self.run_after_dialog(lambda: self._perform_analysis(selected_item, choice))

        await self.push_screen(dialog, callback=_on_dialog_result)

    def _session_analysis_url(self, item: WorkItem) -> str | None:
        """Return the server analysis URL for ``item`` when the shared session is known."""

        session = self._session
        if session is None:
            return None
        return session.analysis_url(item)

    async def _perform_analysis(self, item: WorkItem, choice: AnalyzeChoice) -> None:
        """Execute the analysis action chosen in the analyze dialog."""

        viewing = choice.kind == "view"
        if viewing:
            agent = "cached"
            busy_message = "Loading analysis..."
        else:
            agent = choice.agent
            tool_label = self._choice_tool_label(self._analyze_choices, choice.agent)
            busy_message = f"Analyzing with {tool_label}..."
        try:
            analysis_path = await self.run_with_busy_screen(
                message=busy_message,
                callback=lambda: self._analyze_callback(item, agent),
            )
            if not viewing:
                self._sync_table()
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Analyze failed: {error}")
            self.notify(f"Analyze failed: {error}", severity="error", timeout=10, markup=False)
            return
        if analysis_path is not None:
            # An item URL names its own launch item, but a targeted todo has no URL for
            # that, so its Workdash ID names the todo the viewer resolves.
            item_target = format_work_item_id(item) if item.todo_target is not None else item.url
            try:
                self._open_markdown_callback(analysis_path, item_target)
            except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
                self.update_status(f"Failed to open analysis: {error}")
                self.notify(f"Failed to open analysis: {error}", severity="error", timeout=10)
                return
        item_label = f"{item.item_type.value} {item.repo}#{item.number}"
        if viewing:
            self.update_status(f"Opened analysis for {item_label}.")
        else:
            self.update_status(f"Analyzed {item_label} with {tool_label}.")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if self.query("#command-footer") and self.query("#work-items"):
            self.query_one("#command-footer", Static).update(self._command_hint())

    async def action_dispatch_item(self) -> None:
        item = self._selected_item()
        if item is None:
            self.update_status("No item selected.")
            return
        if _is_todo(item, self._todo_repository):
            await self._close_todo(item)
            return
        await self.autodispatch_panel.dispatch(item)

    async def _close_todo(self, item: WorkItem) -> None:
        """Close the todo issue behind a TD row and drop it from the list."""

        try:
            result = await self.run_with_busy_screen(
                message="Closing todo...",
                callback=lambda: self._session.close_todo(item=format_work_item_id(item)),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            message = f"Close failed: {error}"
            self.update_status(message)
            self.notify(message, severity="error", timeout=10)
            return
        self.refresh_from_session()
        self.update_status(f"Closed todo {result['item_id']}.")

    async def action_show_branchdiff(self, item: WorkItem | None = None) -> None:
        """Launch branchdiff command in a new zellij pane for ``item``.

        Ensures the worktree exists, then spawns `workdash branchdiff`
        as a standalone command. Workdash doesn't handle the diff itself.

        :param WorkItem item: the target item, defaulting to the current selection.
        """
        selected_item = item if item is not None else self._selected_item()
        if selected_item is None:
            self.update_status("No item selected for diff.")
            return

        # Ensure worktree exists
        if self._worktree_callback is None:
            self.update_status("Worktree not configured.")
            return

        try:
            repo_path = await self.run_with_busy_screen(
                message="Preparing worktree for diff...",
                callback=lambda: self._worktree_callback(selected_item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Worktree setup failed: {error}")
            self.notify(f"Worktree setup failed: {error}", severity="error", timeout=10)
            return

        # Launch branchdiff in a new zellij pane
        try:
            await self.run_with_busy_screen(
                message="Opening diff viewer...",
                callback=lambda: launch_branchdiff_context(
                    repo_path,
                    selected_item,
                    github_client=self._session.backend.github_client if self._session else None,
                ),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Failed to open diff: {error}")
            self.notify(f"Failed to open diff: {error}", severity="error", timeout=10)
            return

        self.update_status(
            f"Opened diff for {selected_item.item_type.value} "
            f"{selected_item.repo}#{selected_item.number}."
        )

    async def action_launch_code(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None:
            self.update_status("Code launch skipped.")
            return
        if self._session is not None:
            pane_id = await self._existing_agent_pane(selected_item)
            if pane_id is not None:
                await self.focus_pane(pane_id)
                return

        def _on_dialog_result(choice: str | None) -> None:
            if choice is None:
                return
            if choice == ":terminal":
                self.run_after_dialog(lambda: self.action_open_terminal(selected_item))
            elif choice == ":review":
                self.run_after_dialog(lambda: self._choose_review_agent(selected_item))
            else:
                self.run_after_dialog(lambda: self._choose_code_autostart(selected_item, choice))

        await self.push_screen(CodeDialog(choices=self._code_choices), callback=_on_dialog_result)

    async def _choose_code_autostart(self, item: WorkItem, agent: str) -> None:
        def on_choice(autostart: bool | None) -> None:
            if autostart is not None:
                self.run_after_dialog(lambda: self._perform_launch(item, agent, autostart))

        await self.push_screen(YesNoDialog("Autostart?"), callback=on_choice)

    async def action_launch_edit(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None:
            self.update_status("Edit launch skipped.")
            return

        def _on_dialog_result(choice: str | None) -> None:
            if choice is None:
                return
            if choice == BRANCHDIFF_EDITOR:
                self.run_after_dialog(lambda: self.action_show_branchdiff(selected_item))
            else:
                self.run_after_dialog(lambda: self._perform_edit(selected_item, choice))

        await self.push_screen(EditDialog(choices=self._edit_choices), callback=_on_dialog_result)

    async def _perform_edit(self, item: WorkItem, editor: str) -> None:
        """Open the chosen editor after the user picks from the edit dialog."""

        if self._edit_callback is None:
            self.update_status("Edit launch skipped.")
            return
        tool_label = next(
            (choice.label for choice in self._edit_choices if choice.name == editor), editor
        )
        try:
            await self.run_with_busy_screen(
                message=f"Opening {tool_label}...",
                callback=lambda: self._edit_callback(item, editor),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Edit failed: {error}")
            self.notify(f"Edit failed: {error}", severity="error", timeout=10, markup=False)
            return
        self.update_status(
            f"Opened {tool_label} for {item.item_type.value} {item.repo}#{item.number}."
        )

    async def _perform_launch(self, item: WorkItem, choice: str, autostart: bool = False) -> None:
        """Execute coding tool launch after the user picks from the dialog."""

        if self._launch_callback is None:
            self.update_status("Code launch skipped.")
            return
        tool_label = self._choice_tool_label(self._code_choices, choice)
        try:
            result = await self.run_with_busy_screen(
                message=f"Launching {tool_label}...",
                callback=lambda c=choice, a=autostart: self._launch_callback(item, c, a),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Launch failed: {error}")
            self.notify(f"Launch failed: {error}", severity="error", timeout=10, markup=False)
            return
        if result["status"] == "already_running":
            await self.focus_pane(str(result["pane_id"]))
            return
        self.update_status(
            f"Launched {tool_label} for {item.item_type.value} {item.repo}#{item.number}."
        )

    async def _choose_review_agent(self, item: WorkItem) -> None:
        """Ask which analysis agent reviews ``item``, then start the review."""

        def _on_dialog_result(choice: str | None) -> None:
            if choice is not None:
                self.run_after_dialog(lambda: self._perform_review(item, choice))

        await self.push_screen(
            ReviewDialog(choices=self._analyze_choices), callback=_on_dialog_result
        )

    async def _perform_review(self, item: WorkItem, choice: str) -> None:
        """Review the pull request after the user picks an analysis agent."""

        if self._review_callback is None:
            self.update_status("Review skipped.")
            return
        tool_label = self._choice_tool_label(self._analyze_choices, choice)
        item_label = f"{item.item_type.value} {item.repo}#{item.number}"
        try:
            result = await self.run_with_busy_screen(
                message=f"Reviewing with {tool_label}...",
                callback=lambda c=choice: self._review_callback(item, c),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Review failed: {error}")
            self.notify(f"Review failed: {error}", severity="error", timeout=10, markup=False)
            return
        if result["status"] == "nothing_to_review":
            self.update_status(f"Nothing to review for {item_label}.")
            return
        # A repeated request waits on the running review, whose agent may differ.
        reviewed_label = self._choice_tool_label(self._analyze_choices, str(result["agent"]))
        self.update_status(f"Reviewed {item_label} with {reviewed_label}.")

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

    async def focus_pane(self, pane_id: str) -> None:
        """Focus a Zellij pane by its ID."""
        if not pane_id or self._focus_callback is None:
            self.update_status("Cannot focus pane: no pane ID or callback.")
            return
        try:
            await self.run_with_busy_screen(
                message="Focusing pane...",
                callback=lambda: self._focus_callback(pane_id),
            )
            self.update_status(f"Focused pane {pane_id}.")
        except Exception as error:
            self.update_status(f"Failed to focus pane: {error}")
            self.notify(f"Failed to focus pane: {error}", severity="error", timeout=10)

    async def action_open_terminal(self, item: WorkItem | None = None) -> None:
        """Open a terminal for ``item``, reusing its live pane when one exists.

        :param WorkItem item: the target item, defaulting to the current selection.
        """
        selected_item = item if item is not None else self._selected_item()
        if selected_item is None or self._terminal_callback is None:
            self.update_status("Terminal launch skipped.")
            return
        if self._session is not None:
            try:
                panes = await self.run_with_busy_screen(
                    message="Checking terminal panes...",
                    callback=lambda: self._session.get_terminal_panes_for_item(selected_item),
                )
            except Exception:  # noqa: BLE001 - reusing a terminal is advisory
                panes = []
            if panes:
                await self.focus_pane(str(panes[0]["pane_id"]))
                return
        try:
            await self.run_with_busy_screen(
                message="Opening terminal...",
                callback=lambda: self._terminal_callback(selected_item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Terminal failed: {error}")
            self.notify(f"Terminal failed: {error}", severity="error", timeout=10)
            return
        self.update_status(
            f"Opened terminal for {selected_item.item_type.value} {selected_item.repo}#{selected_item.number}."
        )

    async def action_track_item(self) -> None:
        selected_item = self._selected_item()
        if selected_item is None:
            self.update_status("Track skipped.")
            return

        def _on_dialog_result(choice: str | None) -> None:
            if choice == "i":
                self.run_after_dialog(self.action_include_item)
            elif choice == "w":
                self.run_after_dialog(self.action_capture_todo)
            elif choice == "p":
                self.run_after_dialog(lambda: self._perform_toggle_pin(selected_item))

        await self.push_screen(TrackDialog(pinned=selected_item.pinned), callback=_on_dialog_result)

    async def _perform_toggle_pin(self, item: WorkItem) -> None:
        """Toggle the stored pin for ``item`` and move it to its place in the list."""

        if self._pin_callback is None:
            self.update_status("Pin skipped.")
            return
        try:
            pinned = await self.run_with_busy_screen(
                message="Toggling pin...",
                callback=lambda: self._pin_callback(item),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            self.update_status(f"Pin failed: {error}")
            self.notify(f"Pin failed: {error}", severity="error", timeout=10, markup=False)
            return
        self._work_items = sorted(
            self._work_items, key=lambda entry: (entry.pinned, entry.updated_at), reverse=True
        )
        self._sync_table(focus_item=item)
        item_label = f"{item.item_type.value} {item.repo}#{item.number}"
        self.update_status(f"{'Pinned' if pinned else 'Unpinned'} {item_label}.")

    async def action_include_item(self) -> None:
        if self._include_callback is None:
            self.update_status("Include skipped.")
            return
        dialog = IncludeDialog()

        def _on_dialog_result(normalized_url: str | None) -> None:
            if normalized_url is not None:
                self.run_after_dialog(lambda: self._perform_include(normalized_url))

        await self.push_screen(dialog, callback=_on_dialog_result)

    async def _perform_include(self, url: str) -> None:
        """Fetch the pasted URL and fold the item into the visible list."""

        if not url:
            self.update_status("No URL provided.")
            self.notify("No URL provided.", severity="warning", timeout=10)
            return
        existing_identities = {
            (item.item_type, item.repo, item.number) for item in self._work_items
        }
        try:
            result = await self.run_with_busy_screen(
                message="Including work item...",
                callback=lambda: self._include_callback(url, existing_identities),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            message = f"Failed to persist URL: {error}"
            self.update_status(message)
            self.notify(message, severity="error", timeout=10)
            return
        if result.invalid:
            self.update_status(f"Invalid URL: {url}")
            self.notify(f"Invalid URL: {url}", severity="error", timeout=10)
            return
        if result.transient_failure:
            message = "GitHub unreachable — URL not saved. Try again later."
            self.update_status(message)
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
                self.update_status("Included item is no longer on the dashboard.")
                return
            existing.included = True
            self._search_filter = ""
            self._sync_table(focus_item=existing)
            outcome = (
                "moved cursor" if self._selected_item() is existing else "repository is excluded"
            )
            self.update_status(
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
            self.update_status("Included item is no longer on the dashboard.")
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
        self.update_status(
            f"Included {fetched_item.item_type.value} {fetched_item.repo}#{fetched_item.number}."
        )
        if result.linked_issues_unavailable:
            message = "Linked issues unavailable; refresh the dashboard to retry."
            self.update_status(message)
            self.notify(message, severity="warning", timeout=10)

    async def action_capture_todo(self) -> None:
        if self._todo_callback is None:
            self.update_status("Todo skipped.")
            return
        dialog = TodoDialog()

        def _on_dialog_result(entry: tuple[str, str, str | None] | None) -> None:
            if entry is not None:
                self.run_after_dialog(lambda: self._perform_todo(entry[0], entry[1], entry[2]))

        await self.push_screen(dialog, callback=_on_dialog_result)

    async def _perform_todo(self, text: str, target: str, body: str | None) -> None:
        """Capture a todo and fold the new item into the visible list."""

        try:
            result = await self.run_with_busy_screen(
                message="Capturing todo...",
                callback=lambda: self._todo_callback(text, target or None, body),
            )
        except Exception as error:  # noqa: BLE001 - keep TUI alive on callback errors
            message = f"Todo failed: {error}"
            self.update_status(message)
            self.notify(message, severity="error", timeout=10)
            return
        self.refresh_from_session()
        self.update_status(f"Captured todo {result['item_id']}.")

    def action_quit_app(self) -> None:
        if self._session is not None:
            self._session.cancel_chat_jobs()
        self.exit()


def _is_todo(item: WorkItem, todo_repository: str) -> bool:
    return item.item_type == WorkItemType.ISSUE and item.repo.lower() == todo_repository.lower()
