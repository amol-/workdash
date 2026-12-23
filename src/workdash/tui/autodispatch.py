"""Dashboard autodispatch progress and controls."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from rich.cells import cell_len
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Static

from ..autodispatch import AutodispatchCompletion
from ..config import WorkdashAgentChoice
from ..control.session import format_short_item_label
from ..launcher import ANSI_ESCAPE_RE
from ..models import WorkItemKind, WorkItemType
from .dialogs import ReviewDialog, YesNoDialog

if TYPE_CHECKING:
    from ..control.session import WorkdashSession
    from ..models import WorkItem


class AutodispatchPanel(Vertical):
    """Show session progress and handle dashboard autodispatch actions."""

    @dataclass
    class ItemsChanged(Message):
        """Report active item targets and newly completed work to the dashboard."""

        current: set[str]
        completed: set[str]

    DEFAULT_CSS = """
        AutodispatchPanel {
            height: auto;
        }
        #autodispatch-scroll {
            display: none;
        }
        #autodispatch-scroll, #autodispatch-progress {
            height: auto;
        }
        #autodispatch-progress, #autodispatch-footer {
            padding: 0 1;
        }
        #autodispatch-footer {
            height: 1;
            display: none;
        }
    """
    BINDINGS = [
        ("m", "toggle_automerge", "Merge"),
        ("s", "stop_blocked", "Stop blocked"),
        ("f", "focus_autodispatch", "Focus session"),
    ]

    def __init__(self, session: WorkdashSession | None) -> None:
        super().__init__()
        self._session = session
        self._completed_autodispatch: set[str] = set()
        self._pending_dispatch_notices: dict[str, str | AutodispatchCompletion] = {}
        self._dispatch_notice_active = False
        self._progress_index = 0
        self._progress_entries: list[dict[str, object]] = []
        # Set while a retry is starting, so a second "r" press stays the Refresh key.
        self._retry_pending = False
        self._dismissed_autodispatch: set[str] = set()
        self._known_autodispatch: set[str] = set()
        # Latest autodispatch snapshot. The 1s poll fills it from a thread, so redraws
        # never take the session lock, which `code` and `analyze` hold for seconds.
        self._autodispatch_sessions: list[dict[str, object]] = []
        self._blocked_panes: list[dict[str, str]] = []

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="autodispatch-scroll"):
            yield Static("", id="autodispatch-progress", markup=False)
        yield Static("", id="autodispatch-footer")

    async def dispatch(self, item: WorkItem) -> None:
        """Offer dispatch options and start the session once confirmed."""
        if self._session is None:
            self.app.update_status("Dispatch skipped.")
            return
        if item.kind != WorkItemKind.AUTHORED_PR and item.item_type != WorkItemType.ISSUE:
            self.app.update_status(
                "Dispatch is only available for issues and authored pull requests."
            )
            return
        analyze_agents = self._session.config.configured_analyze_agents()
        agents = [
            name for name in self._session.config.configured_code_agents() if name in analyze_agents
        ]
        choices = [
            WorkdashAgentChoice(str(i), name, name, name) for i, name in enumerate(agents, 1)
        ]

        async def choose_automerge(agent: str) -> None:
            def on_automerge(automerge: bool | None) -> None:
                if automerge is not None:
                    self.app.run_after_dialog(
                        lambda: self._start_dashboard_dispatch(item, agent, automerge)
                    )

            await self.app.push_screen(YesNoDialog("Enable automerge?"), callback=on_automerge)

        def on_choice(choice: str | None) -> None:
            if choice is not None:
                self.app.run_after_dialog(lambda: choose_automerge(choice))

        await self.app.push_screen(ReviewDialog(choices=choices, dispatch=True), callback=on_choice)

    def on_mount(self) -> None:
        if self._session is None:
            return

        def dispatch_completed(completion: AutodispatchCompletion) -> None:
            self.post_message(_DispatchCompleted(completion))

        self._session.autodispatch_completed_callback = dispatch_completed
        self.set_interval(1, self._poll_autodispatch_progress)
        # Sessions already running at startup are not newly started.
        sessions = self._session.autodispatch_sessions()
        self._autodispatch_sessions = sessions
        self._known_autodispatch.update(str(entry["id"]) for entry in sessions)
        self._report_items()
        self._redraw()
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

    def on_unmount(self) -> None:
        if self._session is not None:
            self._session.autodispatch_completed_callback = None

    def limit_scroll_height(self, height: int) -> None:
        self.query_one("#autodispatch-scroll", VerticalScroll).styles.max_height = max(0, height)

    def dashboard_activation_changed(self) -> None:
        self._redraw()

    def on_key(self, event: events.Key) -> None:
        scroll = self.query_one("#autodispatch-scroll", VerticalScroll)
        if not scroll.has_focus:
            return
        if event.key == "r":
            # "r" retries only a failed session; otherwise it stays the Refresh key.
            entry = self._selected_failed_session()
            if entry is not None:
                event.prevent_default()
                event.stop()
                self._retry_pending = True
                asyncio.create_task(self._retry_failed_session(entry))
            return
        if event.key not in {"up", "down"}:
            return
        count = len(self._progress_entries)
        self._progress_index = max(
            0, min(count - 1, self._progress_index + (1 if event.key == "down" else -1))
        )
        scroll.scroll_to(y=self._progress_index, animate=False)
        self._redraw()
        event.prevent_default()
        event.stop()

    def _selected_failed_session(self) -> dict[str, object] | None:
        """The failed session selected in progress, if the selection is one."""
        if self._retry_pending:
            return None
        entries = self._progress_entries[self._progress_index : self._progress_index + 1]
        if entries and not entries[0].get("standalone") and entries[0].get("status") == "failed":
            return entries[0]
        return None

    async def _retry_failed_session(self, entry: dict[str, object]) -> None:
        """Re-run autodispatch on the failed session's scope with its own settings.

        The server replaces the same-scope session, so the failed row gives way to
        the replacement instead of duplicating it. The scope is the session's own,
        never the item it failed on, so a tree scope resumes the whole tree.
        """
        try:
            started = await self.app.run_with_busy_screen(
                message="Retrying autodispatch...",
                callback=lambda: self._session.start_autodispatch(
                    scope=str(entry["scope"]),
                    group=str(entry["group"]) if entry.get("group") else None,
                    agent=str(entry["agent"]) if entry.get("agent") else None,
                    automerge=bool(entry.get("automerge")),
                ),
            )
        except Exception as error:
            self.app.update_status(f"Retry failed: {error}")
            self.app.notify(f"Retry failed: {error}", severity="error", timeout=10)
        else:
            self._queue_dispatch_notice(str(started["id"]), str(started["scope"]))
            # The server already replaced the failed session; refresh now, not at the next poll.
            self._autodispatch_sessions = await asyncio.to_thread(
                self._session.autodispatch_sessions
            )
            self._redraw()
        finally:
            self._retry_pending = False

    def action_stop_blocked(self) -> None:
        entries = self._progress_entries
        index = self._progress_index
        if index < len(entries) and not entries[index].get("standalone"):
            session_id = str(entries[index]["id"])
            try:
                self._session.stop_autodispatch(session_id, dismiss=True)
            except Exception as error:
                self.app.update_status(f"Could not stop autodispatch: {error}")
                return
            self._dismissed_autodispatch.add(session_id)
            self._autodispatch_sessions = [
                entry for entry in self._autodispatch_sessions if str(entry["id"]) != session_id
            ]
            self._report_items()
            self._redraw()

    async def action_focus_autodispatch(self) -> None:
        entries = self._progress_entries[self._progress_index : self._progress_index + 1]
        await self.app.focus_pane(str(entries[0].get("pane_id") or "") if entries else "")

    def action_toggle_automerge(self) -> None:
        entries = self._progress_entries[self._progress_index : self._progress_index + 1]
        if not entries or entries[0].get("standalone"):
            self.app.update_status("No autodispatch session for selected work.")
            return
        entry = entries[0]
        try:
            enabled = self._session.toggle_automerge(str(entry["id"]))
        except (KeyError, RuntimeError) as error:
            self.app.update_status(f"Automerge toggle failed: {error}")
            return
        # The cached snapshot carries the toggle until the next poll replaces it.
        entry["automerge"] = enabled
        self.app.update_status(
            f"Automerge {'enabled' if enabled else 'disabled'} for {entry['scope']} ({entry['id']})."
            + (" A merge already in progress may still complete." if not enabled else "")
        )
        self._redraw()

    def _redraw(self) -> None:
        if self._session is None:
            return
        sessions = self._autodispatch_sessions
        running = [
            entry for entry in sessions if entry["status"] in {"running", "blocked", "queued"}
        ]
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
        had_focus = self.has_focus_within
        self.query_one("#autodispatch-scroll", VerticalScroll).display = bool(entries)
        if had_focus and not entries:
            self.screen.focus_next()
        show_actions = had_focus and bool(entries)
        active = show_actions and self.app.screen is self.screen

        self._progress_index = min(self._progress_index, max(0, len(entries) - 1))
        rows = []
        for index, entry in enumerate(entries):
            if entry.get("standalone"):
                line = f"blocked {entry['pane_id']}: {entry['error']}  {format_short_item_label(entry['item'])}"
            elif entry["status"] == "failed":
                line = self._format_dispatch_failure(
                    str(entry["scope"]), str(entry["error"]), "Failed: ", self.app.size.width - 6
                )
                suffix = f"  ({entry['id']})"
                if cell_len(line + suffix) <= self.app.size.width - 6:
                    line += suffix
            elif entry["status"] == "finished":
                line = f"{entry.get('outcome') or 'No work available to dispatch'}: {format_short_item_label(entry['scope'])}  ({entry['id']})"
            elif entry["status"] == "queued":
                scope = format_short_item_label(entry["scope"])
                behind = format_short_item_label(str(entry.get("queued_behind") or ""))
                line = f"queued  scope: {scope}  behind {behind}  {entry['iteration']}/{entry['elapsed_seconds']}s"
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
            marker = "> " if active and index == self._progress_index else "  "
            text = Text(marker + " ".join(line.splitlines()))
            text.truncate(max(0, self.app.size.width - 4), overflow="ellipsis")
            rows.append(text)
        widget.update(Text("\n").join(rows))
        entries = entries[self._progress_index : self._progress_index + 1]
        if entries and entries[0].get("standalone"):
            hint = Text("(f)ocus")
        else:
            action = "(m)erge off" if entries and entries[0].get("automerge") else "(m)erge"
            retry = " (r)etry" if entries and entries[0].get("status") == "failed" else ""
            hint = Text(f"(f)ocus {action} (s)top{retry}")
        for match in re.finditer(r"\((.)\)", hint.plain):
            hint.stylize("bold", match.start() + 1, match.end() - 1)
        footer = self.query_one("#autodispatch-footer", Static)
        footer.update(hint)
        footer.display = show_actions

    @on(events.DescendantFocus)
    @on(events.DescendantBlur)
    def _redraw_selection(self) -> None:
        self._redraw()

    async def _start_dashboard_dispatch(
        self, item: WorkItem, agent: str, automerge: bool = False
    ) -> None:
        try:
            started = await self.app.run_with_busy_screen(
                message="Starting autodispatch...",
                callback=lambda: self._session.start_autodispatch_for_item(
                    item, agent=agent, automerge=automerge
                ),
            )
        except Exception as error:
            self.app.update_status(f"Dispatch failed: {error}")
            self.app.notify(f"Dispatch failed: {error}", severity="error", timeout=10)
            return
        if started is None:
            self.app.update_status("Cannot dispatch a pull request without a linked issue.")
            self.app.notify(
                "Cannot dispatch a pull request without a linked issue.", severity="error"
            )
            return
        session_id = str(started["id"])
        scope = str(started["scope"])
        self._queue_dispatch_notice(session_id, scope)
        # The server already replaced any stale session for this target; refresh the
        # progress list now instead of waiting for the next poll.
        sessions = await asyncio.to_thread(self._session.autodispatch_sessions)
        self._autodispatch_sessions = sessions
        self._redraw()

    async def _poll_autodispatch_progress(self) -> None:
        if self._session is not None:
            # Fetch blocked_panes first: it can hold the session lock for seconds.
            # Fetching sessions last keeps the fetch-and-assign atomic, so an
            # in-flight poll cannot overwrite a fresher list with a stale snapshot.
            blocked_panes = await asyncio.to_thread(self._session.autoclose.blocked_panes)
            sessions = await asyncio.to_thread(self._session.autodispatch_sessions)
            if not self.app.is_running:
                return
            self._autodispatch_sessions = sessions
            self._blocked_panes = blocked_panes
            for entry in sessions:
                session_id = str(entry["id"])
                if entry["status"] in {"running", "blocked", "queued"}:
                    self._queue_dispatch_notice(session_id, str(entry["scope"]))
                else:
                    self._known_autodispatch.add(session_id)
            self._report_items()
            self._redraw()

    def _report_items(self) -> None:
        self.post_message(
            self.ItemsChanged(
                {
                    str(entry["current_item"])
                    for entry in self._autodispatch_sessions
                    if entry["status"] in {"running", "blocked", "queued"} and entry["current_item"]
                },
                self._session.take_completed_autodispatch_items(),
            )
        )

    def _on__dispatch_completed(self, message: _DispatchCompleted) -> None:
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
            self._dispatch_notice_active = True
            # Publish after any in-flight app action has finished updating the status line.
            self.app.call_later(self._show_next_dispatch_notice)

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
                notice.scope, notice.error, "Dispatch failed: ", self.app.size.width - 2
            )
        else:
            outcome = notice.outcome or "no work available to dispatch"
            message = f"Dispatch: {outcome}. ({format_short_item_label(notice.scope)})"
        self.app.update_status(message)
        if isinstance(notice, AutodispatchCompletion) or self._pending_dispatch_notices:
            self._dispatch_notice_active = True
            self.app.set_timer(1, self._show_next_dispatch_notice)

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


@dataclass
class _DispatchCompleted(Message):
    completion: AutodispatchCompletion


# A failed session's error is external text, so one progress row shows at most this much.
_MAX_PROGRESS_ERROR_WIDTH = 60
# Sizing the scope assumes the reason needs no more than this, so a long error cannot hide what failed.
_MIN_FAILURE_REASON_WIDTH = 20
