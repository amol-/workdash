import asyncio
import json
import shutil
import subprocess
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from unittest.mock import MagicMock, call

import pytest

pytest.importorskip("textual")

from rich.text import Text
from textual import events
from textual.screen import ModalScreen
from textual.widgets import DataTable, Input, Static, TextArea
from webob import Request

import workdash.control.session as control_module
import workdash.launcher as launcher_module
import workdash.tui.app as tui_module
from bdd.steps.common import analyze_dialog_lines, wait_for_ui
from conftest import stub_session_dispatch
from workdash.autodispatch import AutodispatchCompletion
from workdash.backend import IncludeResult
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.httpserver.app import make_control_app
from workdash.control.session import WorkdashSession, format_work_item_id
from workdash.editors import EditorConfig
from workdash.models import WorkItem, WorkItemKind, WorkItemType
from workdash.tui.app import (
    AnalyzeChoice,
    AnalyzeDialog,
    BusyScreen,
    CodeDialog,
    EditDialog,
    IncludeDialog,
    SearchDialog,
    ViewDialog,
    WorkdashApp,
    _type_column,
    format_analysis_age,
)
from workdash.tui.dialogs import YesNoDialog
from workdash.work_state import ReadyWork, ScopedReadyWork
from worktree_fake import install_worktree_fake

_DEFAULT_TUI_CONFIG = WorkdashConfig(
    agents={
        "claude": AgentConfig(analyze="claude -p", launch="claude"),
        "codex": AgentConfig(analyze="codex exec", launch="codex"),
        "pi": AgentConfig(launch="pi"),
    },
)
_EDIT_TUI_CONFIG = replace(
    _DEFAULT_TUI_CONFIG,
    editors={"code": EditorConfig(command="code --new-window {worktree}", needs_pane=False)},
)


@pytest.mark.parametrize(
    ("linked_issues", "closing_issue_numbers", "expected_issue"),
    [
        ((("other/repo", 10), ("other/repo", 4)), (12, 8), 4),
        ((("other/repo", 10), ("other/repo", 8)), (12, 5), 5),
    ],
)
def test_dashboard_pr_title_uses_lowest_issue_number(
    linked_issues: tuple[tuple[str, int], ...],
    closing_issue_numbers: tuple[int, ...],
    expected_issue: int,
) -> None:
    now = datetime.now(UTC)
    pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=25,
        title="Fix login",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/25",
        linked_issues=linked_issues,
        closing_issue_numbers=closing_issue_numbers,
        state="MERGED",
    )
    app = WorkdashApp(
        work_items=[pr],
        suggestion_markers={(pr.item_type, pr.repo, pr.number): True},
        now_utc=now,
    )

    async def exercise() -> None:
        async with app.run_test():
            table = app.query_one("#work-items", DataTable)
            title = table.get_cell("pr:owner/repo#25", "title")
            assert title.plain == f"* (IS {expected_issue}) Fix login (merged)"
            assert title.style == "bold"

    asyncio.run(exercise())


def test_dashboard_suggested_pr_title_prefix_fits_after_resize() -> None:
    now = datetime.now(UTC)
    pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/long-repository",
        number=12345,
        title="Fix login",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/long-repository/pull/12345",
        linked_issues=(("owner/long-repository", 43210),),
    )
    app = WorkdashApp(
        work_items=[pr],
        suggestion_markers={(pr.item_type, pr.repo, pr.number): "*"},
        now_utc=now,
    )

    async def exercise() -> None:
        async with app.run_test(size=(56, 10)) as pilot:
            assert "* Fix login" in app.screen._compositor.render_strips()[1].text
            await pilot.resize_terminal(57, 10)
            await pilot.pause()
            assert "* (IS 43210) F" in app.screen._compositor.render_strips()[1].text

    asyncio.run(exercise())


def test_dashboard_todo_type_and_search() -> None:
    from workdash.control.session import format_work_item_id

    now = datetime.now(UTC)
    base = WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="Owner/Todos",
        number=21,
        title="Todo",
        created_at=now,
        updated_at=now,
        url="https://github.com/Owner/Todos/issues/21",
    )
    items = [
        base,
        replace(base, number=22, title="Targeted", todo_target="owner/project", included=True),
        replace(base, repo="owner/project", number=23, title="Issue"),
        replace(
            base,
            repo="owner/project",
            number=24,
            title="Target is todo repo",
            todo_target="owner/todos",
        ),
        replace(
            base, kind=WorkItemKind.AUTHORED_PR, item_type=WorkItemType.PR, number=25, title="PR"
        ),
    ]
    session = MagicMock()
    session.config = WorkdashConfig(todo_repository="owner/todos")
    session.work_items = items
    session.suggestion_markers = {}
    session.autodispatch_sessions.return_value = []
    session.busy_message.return_value = None
    app = WorkdashApp(session=session)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            labels = {
                str(row[2]): str(row[0]).strip()
                for row in (table.get_row_at(i) for i in range(table.row_count))
            }
            assert labels == {
                "Todo": "TD 21",
                "Targeted": "TD+ 22",
                "Issue": "IS 23",
                "Target is todo repo": "IS 24",
                "PR": "PR 25",
            }
            assert format_work_item_id(items[0]) == "Owner/Todos#ISSUE-21"
            assert format_work_item_id(items[1]) == "owner/project#ISSUE-WT22"
            await _submit_search(app, pilot, "TD+ 22")
            assert _listed_titles(app) == ["Targeted"]
            await pilot.press("/")
            await _submit_search(app, pilot, "IS 23")
            assert _listed_titles(app) == ["Issue"]

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("status", "iteration", "error", "outcome", "expected"),
    [
        ("finished", 2, None, "blocked by other/repo#4", "blocked by other/repo#4"),
        ("finished", 1, None, None, "no work available to dispatch"),
        ("finished", 2, None, None, "Loaded 0 item(s)."),
        ("failed", 0, "GitHub unavailable", None, "Dispatch failed: GitHub unavailable"),
    ],
)
def test_dashboard_reports_dispatch_outcomes_at_startup(
    status, iteration, error, outcome, expected, manual_autodispatch_poll
) -> None:
    session = MagicMock()
    session.config = _DEFAULT_TUI_CONFIG
    session.work_items = []
    session.suggestion_markers = {}
    session.busy_message.return_value = None
    session.autodispatch_sessions.return_value = [
        {
            "id": "session-1",
            "status": status,
            "scope": "owner/repo#ISSUE-42",
            "current_item": None,
            "iteration": iteration,
            "error": error,
            "outcome": outcome,
        }
    ]
    app = WorkdashApp(session=session)

    poll = manual_autodispatch_poll(app)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            assert expected in footer.render().plain
            await poll()
            await pilot.pause()
            assert expected in footer.render().plain

    asyncio.run(exercise())


@pytest.mark.parametrize("start_source", ["cli", "dashboard"])
def test_dashboard_preserves_blocker_reported_during_start(monkeypatch, start_source) -> None:
    session = MagicMock()
    session.config = _DEFAULT_TUI_CONFIG
    session.work_items = []
    session.suggestion_markers = {}
    session.busy_message.return_value = None
    session.autodispatch_sessions.return_value = []
    app = WorkdashApp(session=session)
    started = {"id": "session-1", "scope": "owner/repo#ISSUE-42"}
    running = _started_session(started["id"], started["scope"])
    other = _started_session("other-session", "owner/other")
    poll_progress = app.autodispatch_panel._poll_autodispatch_progress
    monkeypatch.setattr(app.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)
    completion = AutodispatchCompletion(
        started["id"], started["scope"], 1, outcome="blocked by other/repo#4"
    )

    async def exercise() -> None:
        async with app.run_test() as pilot:
            starting = asyncio.Event()
            release = asyncio.Event()
            acknowledgement = started

            async def start_with_busy_screen(**kwargs):
                starting.set()
                await release.wait()
                return acknowledgement

            app.run_with_busy_screen = start_with_busy_screen
            task = asyncio.create_task(
                app.autodispatch_panel._start_dashboard_dispatch(MagicMock(), "claude")
            )
            captured = asyncio.Event()
            release_poll = threading.Event()
            loop = asyncio.get_running_loop()

            def blocked_panes():
                loop.call_soon_threadsafe(captured.set)
                assert release_poll.wait(5)
                return []

            session.autoclose.blocked_panes.side_effect = blocked_panes
            stale = _started_session("stale-session", "owner/stale")
            snapshot = [running, stale]
            if start_source == "cli":
                snapshot.append(other)
            session.autodispatch_sessions.return_value = snapshot
            poll = asyncio.create_task(poll_progress())
            footer = app.query_one("#status-footer", Static)
            try:
                await asyncio.wait_for(starting.wait(), 5)
                await asyncio.wait_for(captured.wait(), 5)
                session.autodispatch_completed_callback(completion)
                await pilot.pause()
                assert "blocked by other/repo#4" in footer.render().plain
                # An older poll still saw the completed session running.
                release_poll.set()
                await asyncio.wait_for(poll, 5)
                if start_source == "dashboard":
                    release.set()
                    await asyncio.wait_for(task, 5)
                    acknowledgement = other
                    await app.autodispatch_panel._start_dashboard_dispatch(MagicMock(), "claude")
                else:
                    progress = app.query_one("#autodispatch-progress", Static)
                    assert "owner/other" in progress.render().plain
                # The queued CLI start is stale if the worker has already finished.
                session.autodispatch_completed_callback(
                    AutodispatchCompletion(stale["id"], stale["scope"], 2)
                )
                assert "blocked by other/repo#4" in footer.render().plain
            finally:
                release_poll.set()
                release.set()
                await asyncio.wait_for(asyncio.gather(task, poll), 5)
            assert "blocked by other/repo#4" in footer.render().plain
            # No additional progress polls run after the start has been discovered.
            async with asyncio.timeout(3):
                while (
                    footer.render().plain != "Started autodispatch for owner/other: other-session."
                ):
                    assert "stale-session" not in footer.render().plain
                    await pilot.pause(0.02)

    asyncio.run(exercise())


def test_dashboard_dispatch_replaces_finished_row_for_same_target(monkeypatch) -> None:
    """Starting a new dispatch drops the stale finished row for the same target."""
    session = MagicMock()
    session.config = _DEFAULT_TUI_CONFIG
    session.work_items = []
    session.suggestion_markers = {}
    session.busy_message.return_value = None
    finished = {
        "id": "old-session",
        "status": "finished",
        "scope": "owner/repo#ISSUE-42",
        "current_item": None,
        "selected_group": None,
        "stage": "checking",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 5,
        "error": None,
        "outcome": "No work available to dispatch",
        "automerge": False,
        "dismissed": False,
        "pane_id": None,
    }
    running = _started_session("new-session", "owner/repo#ISSUE-42")
    other_finished = {**finished, "id": "other-finished", "scope": "owner/other"}
    # The server already replaced the old session: only the new one is returned.
    session.autodispatch_sessions.return_value = [finished, other_finished]
    session.take_completed_autodispatch_items.return_value = set()
    session.autoclose.blocked_panes.return_value = []
    app = WorkdashApp(session=session)
    panel = app.autodispatch_panel
    # Disable the 1s poll so only the dispatch path refreshes the progress list.
    monkeypatch.setattr(panel, "_poll_autodispatch_progress", lambda: None)
    started = _started_session("new-session", "owner/repo#ISSUE-42")

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            # The poll has picked up the finished session.
            panel._autodispatch_sessions = [finished, other_finished]
            panel._redraw()
            await pilot.pause()
            progress = app.query_one("#autodispatch-progress", Static)
            assert "old-session" in progress.render().plain

            async def start_with_busy_screen(**kwargs):
                return started

            app.run_with_busy_screen = start_with_busy_screen
            # The server now returns only the replacement and the unrelated session.
            session.autodispatch_sessions.return_value = [running, other_finished]
            await panel._start_dashboard_dispatch(MagicMock(), "claude")
            await pilot.pause()
            text = progress.render().plain
            assert "old-session" not in text
            assert "new-session" in text or "owner/repo#42" in text
            # The unrelated finished session is still listed.
            assert "other-finished" in text

    asyncio.run(exercise())


def test_dashboard_poll_cannot_restore_a_stale_session_list(monkeypatch) -> None:
    """An in-flight poll must not overwrite the dispatch-start refresh with a stale snapshot."""
    session = MagicMock()
    session.config = _DEFAULT_TUI_CONFIG
    session.work_items = []
    session.suggestion_markers = {}
    session.busy_message.return_value = None
    finished = {
        "id": "old-session",
        "status": "finished",
        "scope": "owner/repo#ISSUE-42",
        "current_item": None,
        "selected_group": None,
        "stage": "checking",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 5,
        "error": None,
        "outcome": "No work available to dispatch",
        "automerge": False,
        "dismissed": False,
        "pane_id": None,
    }
    other_finished = {**finished, "id": "other-finished", "scope": "owner/other"}
    running = _started_session("new-session", "owner/repo#ISSUE-42")
    started = _started_session("new-session", "owner/repo#ISSUE-42")
    # The server replaces the old session once the dispatch has started, so a
    # fetch before that point sees the stale list and a fetch after sees the fresh one.
    dispatch_started = threading.Event()

    def autodispatch_sessions():
        if dispatch_started.is_set():
            return [running, other_finished]
        return [finished, other_finished]

    session.autodispatch_sessions.side_effect = autodispatch_sessions
    session.take_completed_autodispatch_items.return_value = set()
    app = WorkdashApp(session=session)
    panel = app.autodispatch_panel
    poll_progress = panel._poll_autodispatch_progress
    monkeypatch.setattr(panel, "_poll_autodispatch_progress", lambda: None)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            panel._autodispatch_sessions = [finished, other_finished]
            panel._redraw()
            await pilot.pause()
            progress = app.query_one("#autodispatch-progress", Static)
            assert "old-session" in progress.render().plain

            captured = asyncio.Event()
            release_poll = threading.Event()
            loop = asyncio.get_running_loop()

            def blocked_panes():
                loop.call_soon_threadsafe(captured.set)
                assert release_poll.wait(5)
                return []

            session.autoclose.blocked_panes.side_effect = blocked_panes
            poll = asyncio.create_task(poll_progress())
            await asyncio.wait_for(captured.wait(), 5)

            async def start_with_busy_screen(**kwargs):
                dispatch_started.set()
                return started

            app.run_with_busy_screen = start_with_busy_screen
            # The dispatch-start refresh fetches the post-replacement list mid-poll.
            await panel._start_dashboard_dispatch(MagicMock(), "claude")
            assert "old-session" not in progress.render().plain

            # The in-flight poll finishes; its snapshot must not resurrect the old row.
            release_poll.set()
            await asyncio.wait_for(poll, 5)
            ids = {str(entry["id"]) for entry in panel._autodispatch_sessions}
            assert ids == {"new-session", "other-finished"}
            assert "old-session" not in progress.render().plain

    asyncio.run(exercise())


def test_dashboard_initial_layout_and_shortcuts() -> None:
    items = _search_work_items()
    items[0] = replace(items[0], title="Long title " * 15)
    session = MagicMock()
    session.work_items = items
    session.suggestion_markers = {}
    session.autodispatch_sessions.return_value = []
    session.take_completed_autodispatch_items.return_value = []
    session.busy_message.return_value = None
    app = WorkdashApp(work_items=items[:1], session=session, now_utc=_SEARCH_NOW_UTC)

    async def exercise() -> None:
        async with app.run_test(size=(80, 10)) as pilot:
            table = app.query_one("#work-items", DataTable)
            command = app.query_one("#command-footer", Static)
            status = app.query_one("#status-footer", Static)
            assert status.render().plain == "Loaded 3 item(s)."
            assert table.region.bottom <= command.region.y < status.region.y
            for width in (80, 60, 100):
                await pilot.resize_terminal(width, 10)
                await pilot.pause()
                rows = [strip.text for strip in app.screen._compositor.render_strips()]
                assert "Updated" in rows[0], rows
                long_row = next(row for row in rows if "Long title" in row)
                assert "Long title " * 15 not in long_row, rows
                assert long_row.split().count("6d") == 1, rows
            assert not table.show_horizontal_scrollbar
            await pilot.press("right", "right", "down")
            assert table.scroll_x == 0
            assert table.cursor_row == 1
            hint = command.render()
            for key in "/vracedtq":
                index = hint.plain.index(f"({key})") + 1
                assert any(
                    span.start <= index < span.end and str(span.style) == "bold"
                    for span in hint.spans
                )
            assert hint.plain.startswith("(/)search")
            assert not any(span.start <= 3 < span.end for span in hint.spans)
            await _submit_search(app, pilot, "docs")
            hint = command.render()
            assert any(
                span.start == 0 and span.end == len(app.SEARCH_HINT_TEXT) for span in hint.spans
            )
            assert all("bold" in str(span.style) for span in hint.spans)
            assert hint.plain == (
                "(/)search (v)iew (r)efresh (a)nalyze (c)ode (e)dit (d)ispatch (t)rack (q)uit"
            )

    asyncio.run(exercise())


def test_scrolling_selects_visible_rows_above_the_action_bar_with_progress() -> None:
    template = _search_work_items()[0]
    work_items = [
        replace(
            template,
            number=i,
            title=f"Work item {i}",
            url=f"https://github.com/owner/repo/issues/{i}",
        )
        for i in range(1, 41)
    ]
    visible = []
    selected = []
    opened = []
    expected_opened = []
    session = MagicMock()
    session.work_items = work_items
    session.suggestion_markers = {}
    session.busy_message.return_value = None
    session.autodispatch_sessions.return_value = [
        {"id": "1", "status": "failed", "scope": "owner/repo", "error": "failed"}
    ]

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.query_one("#work-items", DataTable)
            footer = app.query_one("#command-footer", Static)
            progress = app.query_one("#autodispatch-progress", Static)
            assert progress.region.height > 0
            assert "Failed: failed (owner/repo)" in progress.render().plain
            initial_scroll_y = int(table.scroll_y)
            first_scrolled_row = None
            for index in range(table.row_count):
                item = app._selected_item()
                selected.append(item.number if item is not None else None)
                if first_scrolled_row is None and int(table.scroll_y) > initial_scroll_y:
                    first_scrolled_row = index
                if index in (0, first_scrolled_row, table.row_count - 1):
                    expected_opened.append(index + 1)
                    await pilot.press("v")
                    await pilot.press("o")
                row_y = table.region.y + table._get_row_region(index).y - int(table.scroll_y)
                rows = [strip.text for strip in app.screen._compositor.render_strips()]
                visible.append(
                    table.region.y <= row_y < footer.region.y
                    and f"Work item {index + 1}  " in rows[row_y]
                )
                if index < table.row_count - 1:
                    await pilot.press("down")

    app = WorkdashApp(work_items=work_items, session=session, open_callback=opened.append)
    asyncio.run(exercise())
    assert all(visible)
    assert selected == list(range(1, 41))
    assert len(expected_opened) == 3
    assert [item.number for item in opened] == expected_opened


def test_workdash_app_renders_type_repo_title_age_last_update_and_analysis_columns() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=22,
            title="Implement renderer",
            has_sub_issues=True,
            created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
            url="https://example.com/pull/22",
        ),
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=11,
            title="Fix parser",
            created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
            url="https://example.com/issues/11",
        ),
    ]
    app = WorkdashApp(
        work_items=work_items,
        suggestion_markers={(WorkItemType.ISSUE, "owner/repo", 11): "*"},
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as _:
            table = app.query_one("#work-items", DataTable)
            assert [str(column.label) for column in table.columns.values()] == [
                "Type",
                "Repo",
                "Title",
                "Updated",
            ]
            assert table.row_count == 2
            assert all(
                isinstance(cell, Text) and "bold" in str(cell.style) for cell in table.get_row_at(0)
            )
            assert all(
                not isinstance(cell, Text) or "bold" not in str(cell.style)
                for cell in table.get_row_at(1)
            )
            # Sorted by updated_at descending; PR #22 (updated 2/25) before issue #11 (updated 2/20)
            # PR #22 is within 24h of now_utc so cells are bold Text objects
            assert [str(c) for c in table.get_row_at(0)] == [
                "  VR 22",
                "owner/repo",
                "Implement renderer",
                "1d",
            ]
            assert [str(c) for c in table.get_row_at(1)] == [
                "  IS 11",
                "owner/repo",
                "* Fix parser",
                "6d",
            ]

    asyncio.run(run_smoke())


def test_workdash_app_truncates_a_long_repo_column_on_the_left() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_PR,
            item_type=WorkItemType.PR,
            repo="owner/123456789",  # exactly the column width
            number=22,
            title="Implement renderer",
            created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
            url="https://example.com/pull/22",
        ),
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="posit-dev/rsconnect-python-longer",
            number=11,
            title="Fix parser",
            created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
            url="https://example.com/issues/11",
        ),
    ]
    app = WorkdashApp(work_items=work_items, now_utc=now_utc)

    async def run_smoke() -> None:
        async with app.run_test() as _:
            table = app.query_one("#work-items", DataTable)
            assert str(table.get_row_at(0)[1]) == "owner/123456789"
            # The owner is cut, the repository name itself stays readable.
            assert str(table.get_row_at(1)[1]) == "…-python-longer"
            assert len(str(table.get_row_at(1)[1])) == 15

    asyncio.run(run_smoke())


@pytest.mark.parametrize(
    (
        "ci_state",
        "review_decision",
        "review_requested",
        "comments",
        "expected_prefix",
        "expected_spans",
    ),
    [
        ("SUCCESS", None, False, False, "✓ ", [(0, 1, "green")]),
        ("FAILURE", None, False, False, "✗ ", [(0, 1, "red")]),
        ("ERROR", None, False, False, "✗ ", [(0, 1, "red")]),
        ("PENDING", None, False, False, "● ", [(0, 1, "yellow")]),
        ("EXPECTED", None, False, False, "● ", [(0, 1, "yellow")]),
        # A pull request with no checks, and a state GitHub may add later, both
        # fall back to the blank CI symbol rather than inventing one.
        (None, None, False, False, "  ", []),
        ("SOMETHING_NEW", None, False, False, "  ", []),
        # The review symbol is independent of the CI symbol.
        (None, "APPROVED", False, False, " ✓", [(1, 2, "green")]),
        (None, "CHANGES_REQUESTED", False, False, " ✗", [(1, 2, "red")]),
        (None, None, True, False, " ?", [(1, 2, "yellow")]),
        # A pull request with no reviewer requested carries no review symbol.
        (None, None, False, False, "  ", []),
        ("SUCCESS", "APPROVED", False, False, "✓✓", [(0, 1, "green"), (1, 2, "green")]),
        ("SUCCESS", "CHANGES_REQUESTED", False, False, "✓✗", [(0, 1, "green"), (1, 2, "red")]),
        (None, None, False, True, " ?", [(1, 2, "dodger_blue1")]),
    ],
)
def test_workdash_app_colors_the_ci_and_review_symbols_in_the_type_column(
    ci_state: str | None,
    review_decision: str | None,
    review_requested: bool,
    comments: bool,
    expected_prefix: str,
    expected_spans: list[tuple[int, int, str]],
) -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        # Older than the 24h bold cutoff, so only the CI/review symbols carry a style.
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
        ci_state=ci_state,
        review_decision=review_decision,
        review_requested=review_requested,
        has_unresolved_comments=comments,
    )
    app = WorkdashApp(work_items=[work_item], now_utc=now_utc)

    async def run_smoke() -> None:
        async with app.run_test() as _:
            table = app.query_one("#work-items", DataTable)
            cell = table.get_row_at(0)[0]

            assert cell.plain == f"{expected_prefix}PR 22"
            assert [(s.start, s.end, s.style) for s in cell.spans] == expected_spans

    asyncio.run(run_smoke())


@pytest.mark.parametrize(
    ("kind", "item_type", "number", "expected"),
    [
        (WorkItemKind.TRACKED_PR, WorkItemType.PR, 111, "VR+ 111"),
        (WorkItemKind.TRACKED_ISSUE, WorkItemType.ISSUE, 222, "IS+ 222"),
        (WorkItemKind.REVIEW_REQUESTED_PR, WorkItemType.PR, 333, "RV+ 333"),
    ],
)
def test_included_item_type_column(kind, item_type, number, expected):
    now = datetime(2026, 4, 28, tzinfo=UTC)
    item = WorkItem(
        kind=kind,
        item_type=item_type,
        repo="owner/repo",
        number=number,
        title="Included work",
        url=f"https://github.com/owner/repo/{'pull' if item_type is WorkItemType.PR else 'issues'}/{number}",
        created_at=now,
        updated_at=now,
        included=True,
    )
    assert _type_column(item, bold=False).plain[2:] == expected


def test_workdash_app_keys_table_rows_by_work_item_identity_not_included_label() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    app = WorkdashApp(work_items=[work_item], now_utc=now_utc)

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            row_key = "pr:owner/repo#22"
            assert [key.value for key in table.rows] == [row_key]
            assert [str(c) for c in table.get_row(row_key)] == [
                "  VR 22",
                "owner/repo",
                "Implement renderer",
                "6d",
            ]

            work_item.included = True
            app._sync_table()

            assert [key.value for key in table.rows] == [row_key]
            assert [str(c) for c in table.get_row(row_key)] == [
                "  VR+ 22",
                "owner/repo",
                "Implement renderer",
                "6d",
            ]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_renders_review_for_review_requested_pr_type() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_items = [
        WorkItem(
            kind=WorkItemKind.REVIEW_REQUESTED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=22,
            title="Needs review",
            created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
            url="https://example.com/pull/22",
        ),
    ]
    app = WorkdashApp(
        work_items=work_items,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as _:
            table = app.query_one("#work-items", DataTable)
            assert [str(c) for c in table.get_row_at(0)] == [
                "  RV 22",
                "owner/repo",
                "Needs review",
                "1d",
            ]

    asyncio.run(run_smoke())


def test_workdash_app_keybindings_invoke_callbacks_for_selected_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("workdash.tui.app.open_markdown", lambda path, **_item: None)
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=11,
            title="Fix parser",
            created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
            url="https://example.com/issues/11",
        ),
        WorkItem(
            kind=WorkItemKind.TRACKED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=22,
            title="Implement renderer",
            created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
            url="https://example.com/pull/22",
        ),
    ]
    open_calls: list[tuple[WorkItemType, int]] = []
    analyze_calls: list[tuple[WorkItemType, int, str]] = []
    launch_calls: list[tuple[WorkItemType, int, str]] = []
    edit_calls: list[tuple[WorkItemType, int, str]] = []
    terminal_calls: list[tuple[WorkItemType, int]] = []

    def open_callback(item: WorkItem) -> None:
        open_calls.append((item.item_type, item.number))

    def analyze_callback(item: WorkItem, tool: str = "codex") -> str:
        analyze_calls.append((item.item_type, item.number, tool))

        return "/tmp/analyses/analysis.md"

    def launch_callback(item: WorkItem, tool: str = "codex", autostart: bool = False) -> None:
        launch_calls.append((item.item_type, item.number, tool))

    def edit_callback(item: WorkItem, editor: str = "code") -> dict[str, object]:
        edit_calls.append((item.item_type, item.number, editor))
        return {"status": "launched"}

    def terminal_callback(item: WorkItem) -> None:
        terminal_calls.append((item.item_type, item.number))

    app = WorkdashApp(
        work_items=work_items,
        open_callback=open_callback,
        analyze_callback=analyze_callback,
        launch_callback=launch_callback,
        edit_callback=edit_callback,
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        code_choices=_DEFAULT_TUI_CONFIG.tui_code_choices(),
        edit_choices=_EDIT_TUI_CONFIG.tui_edit_choices(),
        terminal_callback=terminal_callback,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            # PR #22 is row 0 (sorted by updated_at desc: 2/25 before 2/20)
            await pilot.pause()

            await _choose_open(pilot)
            await pilot.pause()

            # Press "a" to open the AnalyzeDialog, "a" for perform, then "1" for Claude
            await _open_analyze_menu(pilot, app)
            await _choose_perform_analysis(pilot, app)
            await pilot.press("1")

            # Press "c" to open CodeDialog, then "2" to choose Codex
            await pilot.press("c", "2", "n")

            # Press "c" to open CodeDialog, then "3" to choose pi
            await pilot.press("c", "3", "n")

            # Press "e" to open EditDialog, then "1" to choose the code editor
            await pilot.press("e")
            await pilot.press("1")

            await pilot.press("c", "t")

            await pilot.press("q")

            assert open_calls == [(WorkItemType.PR, 22)]
            assert analyze_calls == [(WorkItemType.PR, 22, "claude")]
            assert launch_calls == [
                (WorkItemType.PR, 22, "codex"),
                (WorkItemType.PR, 22, "pi"),
            ]
            assert edit_calls == [(WorkItemType.PR, 22, "code")]
            assert terminal_calls == [(WorkItemType.PR, 22)]
            assert [str(c) for c in table.get_row_at(0)] == [
                "  VR 22",
                "owner/repo",
                "Implement renderer",
                "1d",
            ]

    asyncio.run(run_smoke())


def test_workdash_app_refresh_keybinding_preserves_active_filter() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    initial_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    refreshed_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=33,
        title="Ship refresh",
        created_at=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/33",
    )
    other_item = replace(initial_item, number=12, title="Update docs")
    refresh_calls: list[str] = []

    def refresh_callback() -> tuple[list[WorkItem], dict[tuple[WorkItemType, str, int], str]]:
        refresh_calls.append("called")
        return [other_item, replace(refreshed_item, title="Ship parser")], {
            (WorkItemType.PR, "owner/repo", 33): "*"
        }

    app = WorkdashApp(
        work_items=[initial_item, other_item],
        refresh_callback=refresh_callback,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "parser")
            assert _listed_titles(app) == ["Fix parser"]

            await pilot.press("r")
            await _wait_for_footer(
                app.query_one("#status-footer", Static), "Refreshed 2 item(s).", pilot
            )

            table = app.query_one("#work-items", DataTable)
            assert refresh_calls == ["called"]
            assert _listed_titles(app) == ["* Ship parser"]
            assert [str(c) for c in table.get_row_at(0)] == [
                "  VR 33",
                "owner/repo",
                "* Ship parser",
                "0d",
            ]

    asyncio.run(run_smoke())


def test_workdash_app_uses_session_state_for_first_render() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    initial_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Stale constructor copy",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    refreshed_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=33,
        title="Session state before Textual starts",
        created_at=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/33",
    )
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[initial_item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(
        work_items=session.work_items,
        suggestion_markers=session.suggestion_markers,
        session=session,
        now_utc=now_utc,
    )
    session.work_items = [refreshed_item]
    session.suggestion_markers = {(WorkItemType.PR, "owner/repo", 33): "*"}

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            assert table.row_count == 1
            assert [str(c) for c in table.get_row_at(0)] == [
                "  VR 33",
                "owner/repo",
                "* Session state before Textual starts",
                "0d",
            ]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_refresh_from_session_reloads_visible_rows() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    initial_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    refreshed_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=33,
        title="Ship refresh",
        created_at=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/33",
    )

    class Session:
        config = WorkdashConfig()
        work_items = [initial_item]
        suggestion_markers = {}

        def autodispatch_sessions(self):
            return []

        def take_completed_autodispatch_items(self):
            return set()

        def busy_message(self):
            return None

    session = Session()
    app = WorkdashApp(
        work_items=[initial_item],
        session=session,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            assert [str(c) for c in table.get_row_at(0)] == [
                "  IS 11",
                "owner/repo",
                "Fix parser",
                "6d",
            ]

            session.work_items = [refreshed_item]
            session.suggestion_markers = {(WorkItemType.PR, "owner/repo", 33): "*"}
            app.refresh_from_session()

            assert table.row_count == 1
            assert [str(c) for c in table.get_row_at(0)] == [
                "  VR 33",
                "owner/repo",
                "* Ship refresh",
                "0d",
            ]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_footer_shows_success_status_for_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("workdash.tui.app.open_markdown", lambda path, **_item: None)
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )

    def analyze_callback(item: WorkItem, tool: str = "codex") -> str:

        return "/tmp/analysis.md"

    app = WorkdashApp(
        work_items=[work_item],
        open_callback=lambda _: None,
        refresh_callback=lambda: [work_item],
        analyze_callback=analyze_callback,
        launch_callback=lambda _, __tool="codex", __autostart=False: {"status": "launched"},
        edit_callback=lambda _, __editor="code": {"status": "launched"},
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        code_choices=_DEFAULT_TUI_CONFIG.tui_code_choices(),
        edit_choices=_EDIT_TUI_CONFIG.tui_edit_choices(),
        terminal_callback=lambda _: None,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            assert footer.render().plain == "Loaded 1 item(s)."

            await _choose_open(pilot)
            await pilot.pause()
            assert footer.render().plain == "Opened pr owner/repo#22."

            await pilot.press("r")
            assert footer.render().plain == "Refreshed 1 item(s)."

            # Press "a" to open AnalyzeDialog, "a" for perform, then "1" to choose Claude
            await _open_analyze_menu(pilot, app)
            await _choose_perform_analysis(pilot, app)
            await pilot.press("1")
            assert footer.render().plain == "Analyzed pr owner/repo#22 with claude."

            # Press "c" to open CodeDialog, then "2" to choose Codex
            await pilot.press("c", "2", "n")
            assert footer.render().plain == "Launched codex for pr owner/repo#22."

            # Press "c" to open CodeDialog, then "3" to choose pi
            await pilot.press("c", "3", "n")
            assert footer.render().plain == "Launched pi for pr owner/repo#22."

            # Press "e" to open EditDialog, then "1" to choose the code editor
            await pilot.press("e")
            await pilot.press("1")
            assert footer.render().plain == "Opened code for pr owner/repo#22."

            await pilot.press("c", "t")
            assert footer.render().plain == "Opened terminal for pr owner/repo#22."

            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_analyze_opens_markdown_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    opened_paths: list[str] = []
    monkeypatch.setattr(
        "workdash.tui.app.open_markdown", lambda path, **_item: opened_paths.append(path)
    )

    def analyze_callback(item: WorkItem, tool: str = "codex") -> str:

        return "/tmp/analyses/owner_repo_ISSUE11.md"

    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=analyze_callback,
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            # Press "a" to open AnalyzeDialog, "a" for perform, then "2" to choose Codex
            await _open_analyze_menu(pilot, app)
            await _choose_perform_analysis(pilot, app)
            await pilot.press("2")
            assert opened_paths == ["/tmp/analyses/owner_repo_ISSUE11.md"]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_analyze_runs_without_blocking_ui_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("workdash.tui.app.open_markdown", lambda path, **_item: None)
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    analyze_started = threading.Event()
    allow_finish = threading.Event()

    def analyze_callback(item: WorkItem, tool: str = "codex") -> str:
        analyze_started.set()
        allow_finish.wait(timeout=30)

        return "/tmp/analysis.md"

    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=analyze_callback,
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            # Press "a" to open the dialog, "a" for perform, then "1" to trigger analysis
            await _open_analyze_menu(pilot, app)
            await _choose_perform_analysis(pilot, app)
            analyze_press = asyncio.create_task(pilot.press("1"))
            while not analyze_started.is_set():
                await pilot.pause()
            table = app.query_one("#work-items", DataTable)
            assert table.row_count == 1
            assert analyze_press.done() is False
            allow_finish.set()
            await analyze_press
            await pilot.pause()
            assert [str(c) for c in table.get_row_at(0)] == [
                "  IS 11",
                "owner/repo",
                "Fix parser",
                "6d",
            ]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_shows_command_hint_bar() -> None:
    app = WorkdashApp()

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            command_bar = app.query_one("#command-footer", Static)
            assert command_bar.render().plain == (
                "(/)search (v)iew (r)efresh (a)nalyze (c)ode (e)dit (d)ispatch (t)rack (q)uit"
            )
            await pilot.press("q")

    asyncio.run(run_smoke())


def _assert_no_modal_screens(app: WorkdashApp) -> None:
    lingering = [
        screen.__class__.__name__ for screen in app.screen_stack if isinstance(screen, ModalScreen)
    ]
    assert lingering == []


def _dashboard_session() -> WorkdashSession:
    return WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )


def _started_session(session_id: str, scope: str) -> dict[str, object]:
    """Return the snapshot the session returns when a dispatch starts."""

    return {
        "id": session_id,
        "status": "running",
        "scope": scope,
        "current_item": None,
        "selected_group": None,
        "stage": "checking",
        "launch_reason": None,
        "iteration": 0,
        "elapsed_seconds": 0,
    }


async def _wait_for_busy_message(expected: str, pilot) -> None:
    # A dashboard action in flight keeps the pilot from settling, so poll the screen.
    for _ in range(40):
        await asyncio.sleep(0.05)
        screen = pilot.app.screen
        if not isinstance(screen, BusyScreen):
            continue
        messages = screen.query("#busy-message")
        if messages and (message := messages.first(Static)).is_mounted:
            assert message.render().plain == expected
            return
    raise AssertionError(f"no busy message mounted; expected {expected!r}")


async def _wait_for_no_dialog(app: WorkdashApp, pilot) -> None:
    for _ in range(30):
        await pilot.pause(0.1)
        if not isinstance(app.screen, BusyScreen):
            return
    raise AssertionError("the blocking dialog never cleared")


async def _choose_open(pilot) -> None:
    """Pick the menu's ``open`` choice, which needs the view menu first."""
    await pilot.press("v")
    await pilot.press("o")


async def _wait_for_footer(footer: Static, expected: str, pilot) -> None:
    for _ in range(20):
        await pilot.pause()
        if footer.render().plain == expected:
            return
    assert footer.render().plain == expected


async def _open_analyze_menu(pilot, app: WorkdashApp) -> None:
    """Press "a" and wait for the analyze dialog's action level to render.

    pilot.press returns on a heuristic idle, so the async dialog open can still
    be in flight; sending the next key before the render lands can misdeliver it.
    """
    await pilot.press("a")
    await wait_for_ui(lambda: analyze_dialog_lines(app))


async def _choose_perform_analysis(pilot, app: WorkdashApp) -> None:
    """Press "a" on the action level and wait for the agent level to render."""
    await pilot.press("a")
    await wait_for_ui(lambda: any("(Esc) Back" in line for line in analyze_dialog_lines(app)))


@pytest.mark.parametrize("cached", [False, True])
def test_analyze_dialog_lists_agent_choices_in_configuration_order(cached):
    item = _search_work_items()[0]
    now = datetime(2026, 2, 26, tzinfo=UTC)
    item.analyzed_at = datetime(2026, 2, 24, tzinfo=UTC) if cached else None
    config = WorkdashConfig(
        agents={
            "pi": AgentConfig(analyze="pi -p"),
            "codex": AgentConfig(launch="codex"),
            "claude": AgentConfig(analyze="claude -p"),
        }
    )
    analyze = MagicMock()
    app = WorkdashApp(
        work_items=[item],
        analyze_callback=analyze,
        analyze_choices=config.tui_analyze_choices(),
        now_utc=now,
    )

    async def exercise():
        async with app.run_test() as pilot:
            await _open_analyze_menu(pilot, app)
            assert isinstance(app.screen, AnalyzeDialog)
            lines = analyze_dialog_lines(app)
            assert lines[0] == "Analyze"
            assert "  (a) Perform issue analysis" in lines
            if cached:
                assert "  (v) View current analysis [2d old]" in lines
            else:
                assert not any("View current analysis" in line for line in lines)
            # Level 2 lists the agents numbered from 1 in configuration order.
            await _choose_perform_analysis(pilot, app)
            lines = analyze_dialog_lines(app)
            assert lines == [
                "Perform issue analysis with:",
                "  (1) pi",
                "  (2) claude",
                "  (Esc) Back",
            ]
            # Esc at level 2 returns to the actions; a second Esc closes the dialog.
            await pilot.press("escape")
            await wait_for_ui(
                lambda: any("(Esc) Cancel" in line for line in analyze_dialog_lines(app))
            )
            assert isinstance(app.screen, AnalyzeDialog)
            await pilot.press("escape")
            await wait_for_ui(lambda: not isinstance(app.screen, AnalyzeDialog))
            analyze.assert_not_called()

    asyncio.run(exercise())


def test_analyze_dialog_shows_nine_agents_and_cached_analysis_without_scrolling() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
        analyzed_at=datetime(2026, 2, 24, 0, 0, 0, tzinfo=UTC),
    )
    config = WorkdashConfig(
        agents={f"agent{number}": AgentConfig(analyze="agent -p") for number in range(1, 10)}
    )
    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=lambda item, tool: None,
        analyze_choices=config.tui_analyze_choices(),
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _open_analyze_menu(pilot, app)
            assert isinstance(app.screen, AnalyzeDialog)
            lines = [str(line.render()) for line in app.screen.query(".analyze-line")]
            assert "  (v) View current analysis [2d old]" in lines
            await _choose_perform_analysis(pilot, app)
            lines = [str(line.render()) for line in app.screen.query(".analyze-line")]
            assert lines[-2:] == ["  (9) agent9", "  (Esc) Back"]
            assert app.screen.query_one("#analyze-shell").max_scroll_y == 0

    asyncio.run(run_smoke())


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(minutes=30), "<1h"),
        (timedelta(hours=1), "1h"),
        (timedelta(hours=3, minutes=30), "3h"),
        (timedelta(hours=23), "23h"),
        (timedelta(days=2), "2d"),
        (timedelta(days=11), "11d"),
    ],
)
def test_format_analysis_age(age, expected):
    assert format_analysis_age(age) == expected


def test_analyze_dialog_says_pr_for_pull_request_items() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=lambda item, tool: None,
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _open_analyze_menu(pilot, app)
            lines = analyze_dialog_lines(app)
            assert "  (a) Perform PR analysis" in lines
            await _choose_perform_analysis(pilot, app)
            lines = analyze_dialog_lines(app)
            assert lines[0] == "Perform PR analysis with:"
            await pilot.press("escape", "escape")

    asyncio.run(run_smoke())


def test_analyze_dialog_view_opens_the_cached_analysis_without_running_an_agent() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
        analyzed_at=now_utc - timedelta(hours=3),
    )
    analyze_calls: list[tuple[WorkItem, str]] = []
    open_markdown = MagicMock()
    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=lambda item, tool="codex": (
            analyze_calls.append((item, tool)) or "/tmp/analysis.md"
        ),
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        open_markdown_callback=open_markdown,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _open_analyze_menu(pilot, app)
            lines = analyze_dialog_lines(app)
            assert "  (v) View current analysis [3h old]" in lines
            await pilot.press("v")
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Opened analysis for issue owner/repo#11.",
                pilot,
            )
            # The callback receives the cache-only tool, so no agent runs.
            assert analyze_calls == [(work_item, "cached")]
            open_markdown.assert_called_once_with(
                "/tmp/analysis.md", "https://example.com/issues/11"
            )
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_analyze_dialog_view_key_does_nothing_without_a_cached_analysis() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    analyze = MagicMock()
    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=analyze,
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _open_analyze_menu(pilot, app)
            await pilot.press("v")
            assert isinstance(app.screen, AnalyzeDialog)
            await pilot.press("escape")
            await wait_for_ui(lambda: not isinstance(app.screen, AnalyzeDialog))
            analyze.assert_not_called()

    asyncio.run(run_smoke())


def test_analyze_dialog_dismisses_with_a_typed_choice() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    dialog = AnalyzeDialog(
        item=work_item,
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
    )
    app = WorkdashApp(work_items=[work_item])

    async def run_smoke() -> None:
        results = []
        async with app.run_test() as pilot:
            await app.push_screen(dialog, callback=results.append)
            await _choose_perform_analysis(pilot, app)
            await pilot.press("2")
            await wait_for_ui(lambda: results)
        assert results == [AnalyzeChoice(kind="perform", agent="codex")]

    asyncio.run(run_smoke())


def test_analyze_dialog_keeps_back_to_back_keys_in_arrival_order() -> None:
    """A digit arriving in the same input batch as "a" still runs that agent."""

    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    analyze_calls: list[tuple[WorkItem, str]] = []
    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=lambda item, tool: analyze_calls.append((item, tool)),
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        now_utc=datetime(2026, 2, 26, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _open_analyze_menu(pilot, app)
            # Post "a" and "1" back-to-back, as a fast typist or a paste delivers
            # them, with no idle wait between the two keys.
            app.post_message(events.Key("a", "a"))
            app.post_message(events.Key("1", "1"))
            await wait_for_ui(lambda: analyze_calls)
            # Let the analysis flow settle before the app tears down.
            status = app.query_one("#status-footer", Static)
            await wait_for_ui(
                lambda: status.render().plain == "Analyzed issue owner/repo#11 with claude."
            )
        assert analyze_calls == [(work_item, "claude")]

    asyncio.run(run_smoke())


def test_code_dialog_shows_every_choice_without_scrolling() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    config = WorkdashConfig(
        agents={f"agent{number}": AgentConfig(launch="agent") for number in range(1, 10)}
    )
    app = WorkdashApp(
        work_items=[work_item],
        code_choices=config.tui_code_choices(),
        launch_callback=lambda item, tool, autostart=False: {"status": "launched"},
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.press("c")
            assert isinstance(app.screen, CodeDialog)
            lines = [str(line.render()) for line in app.screen.query(".code-line")]
            assert lines[1] == "(1) agent1"
            assert lines[-3:] == [
                "(t) terminal",
                "(r) auto review",
                "(Esc) Cancel",
            ]
            assert app.screen.query_one("#code-shell").max_scroll_y == 0

    asyncio.run(run_smoke())


def test_edit_dialog_lists_configured_editors_then_branchdiff() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    config = WorkdashConfig(
        editors={
            "code": EditorConfig(command="code --new-window {worktree}", needs_pane=False),
            "vim": EditorConfig(command="vim {worktree}", needs_pane=True),
        }
    )
    edit_calls: list[tuple[WorkItem, str]] = []
    app = WorkdashApp(
        work_items=[work_item],
        edit_choices=config.tui_edit_choices(),
        edit_callback=lambda item, editor: (
            edit_calls.append((item, editor)) or {"status": "launched"}
        ),
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.press("e")
            assert isinstance(app.screen, EditDialog)
            lines = [str(line.render()) for line in app.screen.query(".edit-line")]
            assert lines[0] == "Edit menu:"
            assert lines[1:4] == ["(1) code", "(2) vim", "(3) branchdiff"]
            assert lines[-1] == "(Esc) Cancel"
            await pilot.press("2")
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Opened vim for pr owner/repo#22.",
                pilot,
            )
            assert edit_calls == [(work_item, "vim")]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_code_menu_auto_review_reports_the_agent_that_reviewed() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    review_calls: list[tuple[WorkItem, str]] = []
    app = WorkdashApp(
        work_items=[work_item],
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        code_choices=_DEFAULT_TUI_CONFIG.tui_code_choices(),
        review_callback=lambda item, agent: (
            review_calls.append((item, agent)) or {"status": "reviewed", "agent": "claude"}
        ),
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.press("c", "r", "2")
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Reviewed pr owner/repo#22 with claude.",
                pilot,
            )
            assert review_calls == [(work_item, "codex")]

    asyncio.run(run_smoke())


def test_code_menu_auto_review_reports_nothing_to_review() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=11,
        title="Fix parser",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/issues/11",
    )
    app = WorkdashApp(
        work_items=[work_item],
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        review_callback=lambda item, agent: {"status": "nothing_to_review"},
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.press("c", "r", "1")
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Nothing to review for issue owner/repo#11.",
                pilot,
            )

    asyncio.run(run_smoke())


def test_code_menu_auto_review_failure_reports_the_error() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )

    def failing_review(item: WorkItem, agent: str) -> dict[str, object]:
        raise RuntimeError("review failed")

    app = WorkdashApp(
        work_items=[work_item],
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        review_callback=failing_review,
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )
    notifications: list[tuple[str, str | None]] = []
    app.notify = lambda message, **kwargs: notifications.append(  # type: ignore[method-assign]
        (message, kwargs.get("severity"))
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.press("c", "r", "1")
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Review failed: review failed",
                pilot,
            )
            assert notifications == [("Review failed: review failed", "error")]
            _assert_no_modal_screens(app)

    asyncio.run(run_smoke())


def test_code_dialog_actions_target_the_item_selected_when_the_dialog_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("workdash.tui.app.launch_branchdiff_context", MagicMock())
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    selected = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    other = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=23,
        title="Fix parser",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/23",
    )
    session = MagicMock()
    session.work_items = [selected, other]
    session.suggestion_markers = {}
    session.get_terminal_panes_for_item.return_value = []
    session.busy_message.return_value = None
    worktree_calls: list[WorkItem] = []
    terminal_calls: list[WorkItem] = []
    app = WorkdashApp(
        session=session,
        worktree_callback=lambda item: (
            worktree_calls.append(item) or ("/tmp/worktree", "origin/main")
        ),
        terminal_callback=lambda item: terminal_calls.append(item) or {"status": "opened"},
        edit_choices=_DEFAULT_TUI_CONFIG.tui_edit_choices(),
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()

            # A server refresh drops the selected item while the dialog is open.
            await pilot.press("e")
            session.work_items = [other]
            app.refresh_from_session()
            await pilot.press("1")
            for _ in range(20):
                await pilot.pause()
                if worktree_calls:
                    break
            assert worktree_calls == [selected]

            await pilot.press("c")
            session.work_items = [selected]
            app.refresh_from_session()
            await pilot.press("t")
            for _ in range(20):
                await pilot.pause()
                if terminal_calls:
                    break
            assert terminal_calls == [other]

    asyncio.run(run_smoke())


def test_agent_names_with_markup_characters_are_shown_literally() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    config = WorkdashConfig(agents={"a[/b]": AgentConfig(launch="agent")})
    app = WorkdashApp(
        work_items=[work_item],
        code_choices=config.tui_code_choices(),
        worktree_callback=lambda item: ("/tmp/worktree", "origin/main"),
        launch_callback=lambda item, tool, autostart=False: {"status": "launched"},
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.press("c")
            assert isinstance(app.screen, CodeDialog)
            lines = [str(line.render()) for line in app.screen.query(".code-line")]
            assert "(1) a[/b]" in lines
            await pilot.press("1", "n")
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Launched a[/b] for pr owner/repo#22.",
                pilot,
            )

    asyncio.run(run_smoke())


def test_workdash_app_uses_only_configured_tui_agent_choices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("workdash.tui.app.open_markdown", lambda path, **_item: None)
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    analyze_calls: list[tuple[WorkItem, str]] = []
    launch_calls: list[tuple[WorkItem, str]] = []
    worktree_attempts: list[WorkItem] = []

    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=lambda item, tool="codex": (
            analyze_calls.append((item, tool)) or "/tmp/analysis.md"
        ),
        worktree_callback=lambda item: (
            worktree_attempts.append(item) or ("/tmp/worktree", "origin/main")
        ),
        launch_callback=lambda item, tool="codex", autostart=False: (
            launch_calls.append((item, tool)) or {"status": "launched"}
        ),
        analyze_choices=WorkdashConfig(
            agents={"codex": AgentConfig(analyze="codex exec")}
        ).tui_analyze_choices(),
        code_choices=WorkdashConfig().tui_code_choices(),
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _open_analyze_menu(pilot, app)
            assert isinstance(app.screen, AnalyzeDialog)
            # Digits do nothing on the action level.
            await pilot.press("2")
            assert analyze_calls == []
            assert isinstance(app.screen, AnalyzeDialog)
            await _choose_perform_analysis(pilot, app)
            # Only agent 1 (codex) is configured, so key 2 chooses nothing.
            await pilot.press("2")
            assert analyze_calls == []
            assert isinstance(app.screen, AnalyzeDialog)
            await pilot.press("1")
            await wait_for_ui(lambda: analyze_calls)
            assert analyze_calls == [(work_item, "codex")]

            await pilot.press("c")
            assert isinstance(app.screen, CodeDialog)
            await pilot.press("2")
            assert worktree_attempts == []
            assert launch_calls == []
            assert isinstance(app.screen, CodeDialog)
            await pilot.press("escape")
            await pilot.press("e")
            assert isinstance(app.screen, EditDialog)
            assert launch_calls == []

            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_reports_shared_analysis_failure_without_opening_viewer() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    analyze_calls: list[tuple[WorkItem, str]] = []
    worktree_attempts: list[WorkItem] = []

    def worktree_callback(item: WorkItem) -> tuple[str, str | None]:
        worktree_attempts.append(item)
        raise RuntimeError("unexpected TUI worktree prep")

    def analyze_callback(item: WorkItem, tool: str = "codex") -> str:
        analyze_calls.append((item, tool))
        raise RuntimeError("Invalid configured analysis command for agent 'claude'")

    open_markdown = MagicMock()
    app = WorkdashApp(
        work_items=[work_item],
        worktree_callback=worktree_callback,
        analyze_callback=analyze_callback,
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        open_markdown_callback=open_markdown,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)

            await _open_analyze_menu(pilot, app)
            await _choose_perform_analysis(pilot, app)
            await pilot.press("1")
            await _wait_for_footer(
                footer,
                "Analyze failed: Invalid configured analysis command for agent 'claude'",
                pilot,
            )
            _assert_no_modal_screens(app)
            assert analyze_calls == [(work_item, "claude")]
            assert worktree_attempts == []
            open_markdown.assert_not_called()

            await pilot.press("q")

    asyncio.run(run_smoke())


@pytest.mark.parametrize(
    ("todo_target", "number", "expected_target"),
    [
        (None, 12, "https://github.com/owner/repo/issues/12"),
        ("owner/repo", 110, "owner/repo#ISSUE-WT110"),
    ],
    ids=["issue", "targeted-todo"],
)
def test_analysis_viewer_receives_the_items_launch_target(todo_target, number, expected_target):
    """A targeted todo has no URL naming its work, so its Workdash ID stands in."""
    now_utc = datetime(2026, 2, 26, tzinfo=UTC)
    repo = "owner/todos" if todo_target else "owner/repo"
    work_item = WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo=repo,
        number=number,
        title="Crash on startup",
        created_at=now_utc,
        updated_at=now_utc,
        url=f"https://github.com/{repo}/issues/{number}",
        todo_target=todo_target,
    )
    open_markdown = MagicMock()
    app = WorkdashApp(
        work_items=[work_item],
        analyze_callback=lambda item, tool="codex": "/tmp/analysis.md",
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        open_markdown_callback=open_markdown,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _open_analyze_menu(pilot, app)
            await _choose_perform_analysis(pilot, app)
            await pilot.press("1")
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                f"Analyzed issue {repo}#{number} with claude.",
                pilot,
            )
            assert open_markdown.call_args == call("/tmp/analysis.md", expected_target)
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_footer_shows_error_status_for_action_failures() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )

    def failing_open_callback(_: WorkItem) -> None:
        raise RuntimeError("xdg-open failed")

    def failing_refresh_callback() -> list[WorkItem]:
        raise RuntimeError("gh refresh failed")

    def failing_launch_callback(
        _: WorkItem, __tool: str = "codex", __autostart: bool = False
    ) -> None:
        raise RuntimeError("codex launch failed")

    def failing_terminal_callback(_: WorkItem) -> None:
        raise RuntimeError("zellij pane failed")

    app = WorkdashApp(
        work_items=[work_item],
        open_callback=failing_open_callback,
        refresh_callback=failing_refresh_callback,
        launch_callback=failing_launch_callback,
        code_choices=_DEFAULT_TUI_CONFIG.tui_code_choices(),
        terminal_callback=failing_terminal_callback,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)

            await _choose_open(pilot)
            await _wait_for_footer(footer, "Open failed: xdg-open failed", pilot)
            _assert_no_modal_screens(app)

            await pilot.press("r")
            await _wait_for_footer(footer, "Refresh failed: gh refresh failed", pilot)
            _assert_no_modal_screens(app)
            assert _listed_titles(app) == [work_item.title]

            # Press "c" to open CodeDialog, then "2" to choose Codex
            await pilot.press("c", "2", "n")
            await _wait_for_footer(footer, "Launch failed: codex launch failed", pilot)
            _assert_no_modal_screens(app)

            await pilot.press("c", "t")
            await _wait_for_footer(footer, "Terminal failed: zellij pane failed", pilot)
            _assert_no_modal_screens(app)

            await pilot.press("q")

    asyncio.run(run_smoke())


@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        ("worktree", "worktree failed"),
        ("launch", "Failed to launch terminal in zellij: terminal launch failed"),
        ("timeout", "Failed to launch terminal in zellij: command timed out"),
    ],
)
def test_terminal_failure_reports_details_and_clears_progress(
    monkeypatch, tmp_path, failure, detail
):
    item = _search_work_items()[0]
    session = _dashboard_session()
    session.work_items = [item]
    session.config = replace(session.config, workdir=str(tmp_path))
    session.git = MagicMock()
    session.git.find_worktree_for_branch.return_value = None
    if failure == "worktree":
        session.git.create_worktree.side_effect = RuntimeError("worktree failed")
    else:
        session.git.create_worktree.side_effect = lambda _main, path, *_args, **_kwargs: (
            path.mkdir()
        )

    def fail_launch(command, *, timeout=None, **_kwargs):
        if "list-panes" in command:
            return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
        if "new-tab" in command:
            return subprocess.CompletedProcess(command, 0, stdout="2\n", stderr="")
        assert "new-pane" in command
        if failure == "worktree":
            pytest.fail("Zellij must not launch a terminal after worktree preparation fails")
        if failure == "timeout":
            assert timeout is not None
            raise subprocess.TimeoutExpired(command, timeout)
        raise subprocess.CalledProcessError(1, command, stderr="terminal launch failed")

    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/zellij" if name == "zellij" else None
    )
    monkeypatch.setattr(subprocess, "run", fail_launch)
    app = WorkdashApp(
        session=session,
        terminal_callback=lambda item: session.terminal(target=format_work_item_id(item)),
    )

    async def exercise():
        async with app.run_test():
            await app.action_open_terminal(item)
            footer = app.query_one("#status-footer", Static)
            assert footer.render().plain.startswith(f"Terminal failed: {detail}")
            _assert_no_modal_screens(app)

    asyncio.run(exercise())


def test_terminal_opens_when_zellij_cannot_list_existing_panes(monkeypatch, tmp_path):
    item = _search_work_items()[0]
    worktree = tmp_path / "owner_repo_11"
    worktree.mkdir()
    session = _dashboard_session()
    session.work_items = [item]
    session.config = replace(session.config, workdir=str(tmp_path))
    session.git = MagicMock()
    list_panes = MagicMock(side_effect=RuntimeError("Zellij session not found"))
    monkeypatch.setattr(launcher_module.zellij, "load_zellij_panes", list_panes)
    launch = MagicMock(
        return_value=launcher_module.ZellijPaneLaunch(
            session="workdash",
            pane_id="terminal_22",
            pane_title="terminal_owner_repo_11",
            cwd=str(worktree),
        )
    )
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)
    app = WorkdashApp(
        session=session,
        terminal_callback=lambda item: session.terminal(target=format_work_item_id(item)),
    )

    async def exercise():
        async with app.run_test():
            await app.action_open_terminal(item)
            footer = app.query_one("#status-footer", Static)
            assert footer.render().plain == "Opened terminal for issue owner/repo#11."

    asyncio.run(exercise())
    list_panes.assert_called_once_with("workdash")
    launch.assert_called_once_with(str(worktree), zellij_session="workdash", group="repo")


@pytest.mark.parametrize(
    ("agent_names", "agent_running"),
    [
        pytest.param(("pi", "claude"), False, id="idle"),
        pytest.param(("claude", "codex", "pi"), True, id="running"),
    ],
)
def test_code_menu_lists_numbered_agents_in_configuration_order_before_actions(
    monkeypatch, tmp_path, agent_names, agent_running
):
    item = _search_work_items()[0]
    session = _dashboard_session()
    session.config = WorkdashConfig(
        agents={name: AgentConfig(launch=name) for name in agent_names}, workdir=str(tmp_path)
    )
    session.work_items = [item]
    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *a, **k: worktree)
    panes = [{"id": 7, "title": "code_wt", "pane_cwd": str(worktree)}] if agent_running else []
    monkeypatch.setattr(launcher_module.zellij, "load_zellij_panes", lambda _: panes)
    focus = MagicMock()
    app = WorkdashApp(
        session=session,
        code_choices=session.config.tui_code_choices(),
        focus_callback=focus,
    )

    async def exercise():
        async with app.run_test() as pilot:
            panes_at_menu = [
                (pane["pane_id"], pane["state"], pane["item"]) for pane in session.info()["panes"]
            ]
            assert panes_at_menu == (
                [("terminal_7", "running", format_work_item_id(item))] if agent_running else []
            )
            await pilot.press("c")
            if agent_running:
                # A live agent pane for the selected item is focused, no dialog.
                footer = app.query_one("#status-footer", Static)
                await _wait_for_footer(footer, "Focused pane terminal_7.", pilot)
                assert not isinstance(app.screen, CodeDialog)
                return
            assert isinstance(app.screen, CodeDialog)
            options = [str(line.render()) for line in app.screen.query(".code-line")][1:]
            assert options == [
                *(f"({index}) {name}" for index, name in enumerate(agent_names, 1)),
                "(t) terminal",
                "(r) auto review",
                "(Esc) Cancel",
            ]

    asyncio.run(exercise())
    if agent_running:
        focus.assert_called_once_with("terminal_7")
    else:
        focus.assert_not_called()


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("worktree failure", "Launch failed: worktree failed"),
        ("agent launch failure", "Launch failed: coding launch failed"),
        ("late agent", "Focused pane terminal_9."),
    ],
)
def test_code_selection_handles_launch_failures_and_late_claims(
    monkeypatch, tmp_path, outcome, status
):
    item = _search_work_items()[0]
    session = _dashboard_session()
    session.work_items = [item]
    session.config = replace(session.config, workdir=str(tmp_path))
    worktree = tmp_path / "wt"
    worktree.mkdir()
    panes = []
    monkeypatch.setattr(launcher_module.zellij, "load_zellij_panes", lambda _: list(panes))
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *a, **k: worktree)
    prepare = MagicMock(return_value=str(worktree))
    if outcome == "worktree failure":
        prepare.side_effect = RuntimeError("worktree failed")
    install_worktree_fake(monkeypatch, prepare)
    monkeypatch.setattr(control_module, "get_merge_base", lambda *a, **k: None)
    monkeypatch.setattr(control_module, "build_launch_agent_prompt", lambda *a, **k: "Briefing")
    launch = MagicMock(side_effect=RuntimeError("coding launch failed"))
    monkeypatch.setattr(control_module.agent_execution.executor, "launch", launch)
    focus = MagicMock()
    app = WorkdashApp(
        session=session,
        code_choices=session.config.tui_code_choices(),
        launch_callback=lambda item, agent, autostart=False: session.code(
            target=format_work_item_id(item), agent=agent, autostart=autostart
        ),
        focus_callback=focus,
    )

    async def exercise():
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            await pilot.press("c")
            assert isinstance(app.screen, CodeDialog)
            if outcome == "late agent":
                panes.append({"id": 9, "title": "code_wt", "pane_cwd": str(worktree)})
            await pilot.press("1", "n")
            await _wait_for_footer(footer, status, pilot)
            _assert_no_modal_screens(app)

    asyncio.run(exercise())
    if outcome == "late agent":
        focus.assert_called_once_with("terminal_9")
        prepare.assert_not_called()
    else:
        focus.assert_not_called()
        prepare.assert_called_once()
    if outcome == "agent launch failure":
        launch.assert_called_once()
    else:
        launch.assert_not_called()


def test_workdash_app_code_reports_a_failed_focus_of_the_running_agent_pane() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    launch_callback = MagicMock(return_value={"status": "already_running", "pane_id": "terminal_7"})

    app = WorkdashApp(
        work_items=[work_item],
        launch_callback=launch_callback,
        code_choices=_DEFAULT_TUI_CONFIG.tui_code_choices(),
        focus_callback=MagicMock(side_effect=RuntimeError("pane is gone")),
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)

            await pilot.press("c", "1", "n")
            await _wait_for_footer(footer, "Failed to focus pane: pane is gone", pilot)
            _assert_no_modal_screens(app)
            launch_callback.assert_called_once()

            await pilot.press("q")

    asyncio.run(run_smoke())


def test_code_action_asks_autostart_and_passes_the_answer_to_the_launch() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    launch_calls: list[tuple[str, bool]] = []
    app = WorkdashApp(
        work_items=[work_item],
        launch_callback=lambda item, tool, autostart: (
            launch_calls.append((tool, autostart)) or {"status": "launched"}
        ),
        code_choices=_DEFAULT_TUI_CONFIG.tui_code_choices(),
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)

            # "y" at the autostart prompt launches with autostart enabled.
            await pilot.press("c", "1", "y")
            await _wait_for_footer(footer, "Launched claude for pr owner/repo#22.", pilot)
            assert launch_calls == [("claude", True)]

            # "n" launches exactly as before, without autostart.
            await pilot.press("c", "2", "n")
            await _wait_for_footer(footer, "Launched codex for pr owner/repo#22.", pilot)
            assert launch_calls == [("claude", True), ("codex", False)]

            # Esc backs out of the autostart prompt without launching.
            await pilot.press("c", "1")
            assert isinstance(app.screen, YesNoDialog)
            await pilot.press("escape")
            _assert_no_modal_screens(app)
            assert launch_calls == [("claude", True), ("codex", False)]

            await pilot.press("q")

    asyncio.run(run_smoke())


def test_code_action_focuses_a_live_agent_pane_instead_of_opening_the_dialog() -> None:
    item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    session = _dashboard_session()
    session.work_items = [item]
    session.info = MagicMock(
        return_value={
            "panes": [
                {
                    "kind": "agent",
                    "item": format_work_item_id(item),
                    "pane_id": "terminal_7",
                    "title": "code_owner_repo_22",
                }
            ]
        }
    )
    focus = MagicMock()
    launch_callback = MagicMock()
    app = WorkdashApp(
        work_items=[item],
        session=session,
        launch_callback=launch_callback,
        code_choices=_DEFAULT_TUI_CONFIG.tui_code_choices(),
        focus_callback=focus,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            await pilot.press("c")
            await _wait_for_footer(footer, "Focused pane terminal_7.", pilot)
            assert not isinstance(app.screen, CodeDialog)
            await pilot.press("q")

    asyncio.run(run_smoke())
    focus.assert_called_once_with("terminal_7")
    launch_callback.assert_not_called()


def test_code_action_opens_the_dialog_when_the_live_pane_belongs_to_another_item() -> None:
    item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    session = _dashboard_session()
    session.work_items = [item]
    session.info = MagicMock(
        return_value={
            "panes": [
                {
                    "kind": "agent",
                    "item": "owner/repo#23",
                    "pane_id": "terminal_8",
                    "title": "code_owner_repo_23",
                }
            ]
        }
    )
    focus = MagicMock()
    app = WorkdashApp(
        work_items=[item],
        session=session,
        launch_callback=MagicMock(),
        code_choices=_DEFAULT_TUI_CONFIG.tui_code_choices(),
        focus_callback=focus,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.press("c")
            await pilot.pause()
            assert isinstance(app.screen, CodeDialog)
            await pilot.press("escape")
            await pilot.press("q")

    asyncio.run(run_smoke())
    focus.assert_not_called()


def test_workdash_app_include_recomputes_suggestion_marker(monkeypatch, tmp_path) -> None:
    """A successful include must reshuffle the suggestion marker to the new oldest item.

    The v1 suggestion heuristic picks the item with the earliest ``created_at``.
    If ``_perform_include`` appends an item without recomputing the markers,
    the render would still star the previously-suggested row even though the
    freshly fetched item is now the oldest (and thus the true suggestion).
    """
    from workdash.backend import WorkdashBackend
    from workdash.included_items import IncludedItemsStore

    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    existing_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Previously suggested",
        created_at=datetime(2026, 2, 10, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://github.com/owner/repo/pull/22",
    )
    # Older created_at so after the include this becomes the new suggestion.
    newly_fetched_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=77,
        title="Freshly fetched older issue",
        created_at=datetime(2026, 1, 5, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 24, 0, 0, 0, tzinfo=UTC),
        url="https://github.com/owner/repo/issues/77",
        included=True,
        has_sub_issues=True,
        sub_issue_total=1,
    )
    backend = WorkdashBackend(
        config=WorkdashConfig(github_username="user"),
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )
    monkeypatch.setattr(
        backend.github_client, "fetch_item_by_url", lambda *args: newly_fetched_item
    )

    app = WorkdashApp(
        work_items=[existing_item],
        suggestion_markers={(WorkItemType.PR, "owner/repo", 22): "*"},
        include_callback=backend.include_item_by_url,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._perform_include("https://github.com/owner/repo/issues/77")
            await pilot.pause()
            # Marker must now point at the freshly included item's identity.
            assert app._suggestion_markers == {(WorkItemType.ISSUE, "owner/repo", 77): "*"}
            title = app.query_one("#work-items", DataTable).get_row("issue:owner/repo#77")[2]
            assert title.style == "bold cyan"
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_include_updates_server_session_state() -> None:
    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    existing_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Previously suggested",
        created_at=datetime(2026, 2, 10, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        url="https://github.com/owner/repo/pull/22",
    )
    newly_fetched_item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=77,
        title="Freshly fetched older issue",
        created_at=datetime(2026, 1, 5, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 24, 0, 0, 0, tzinfo=UTC),
        url="https://github.com/owner/repo/issues/77",
        included=True,
    )
    backend = MagicMock()
    backend.include_item_by_url.return_value = IncludeResult(fetched_item=newly_fetched_item)
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[existing_item],
        suggestion_markers={(WorkItemType.PR, "owner/repo", 22): "*"},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(
        work_items=session.work_items,
        suggestion_markers=session.suggestion_markers,
        include_callback=lambda url, _identities: session.include_item_by_url(url),
        session=session,
        now_utc=now_utc,
    )
    session.items_changed_callback = lambda: app.call_from_thread(app.refresh_from_session)

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._perform_include("https://github.com/owner/repo/issues/77")
            await pilot.pause()
            table = app.query_one("#work-items", DataTable)
            assert table.row_count == 2
            assert str(table.get_row_at(table.cursor_row)[0]).endswith("IS+ 77")
            assert session.work_items == [existing_item, newly_fetched_item]
            assert session.suggestion_markers == {(WorkItemType.ISSUE, "owner/repo", 77): "*"}
            assert session.list_items()["items"][0]["id"] == "owner/repo#ISSUE-77"
            await pilot.press("q")

    asyncio.run(run_smoke())
    backend.include_item_by_url.assert_called_once_with(
        "https://github.com/owner/repo/issues/77", {(WorkItemType.PR, "owner/repo", 22)}
    )


def test_workdash_app_include_duplicate_url_surfaces_persist_failure() -> None:
    """An OSError raised by the backend callback must be reported, not raised.

    When the pasted URL matches an already-tracked item the backend
    persists the canonical URL synchronously; if that write fails the TUI
    must keep running, surface the error via status, and MUST NOT flip
    ``included=True`` since the store and the UI would otherwise disagree.
    """

    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://github.com/owner/repo/pull/22",
    )
    assert work_item.included is False

    def failing_include_callback(_url: str, _identities) -> IncludeResult:
        raise OSError("disk full")

    app = WorkdashApp(
        work_items=[work_item],
        include_callback=failing_include_callback,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._perform_include("https://github.com/owner/repo/pull/22")
            await pilot.pause()
            footer = app.query_one("#status-footer", Static)
            assert footer.render().plain == "Failed to persist URL: disk full"
            # The in-memory flag must not have been flipped before the write
            # succeeded, otherwise the UI and the store disagree.
            assert work_item.included is False
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_todo_body_newline_submit_and_empty_body() -> None:
    callback = MagicMock(return_value={"item_id": "owner/todos#1"})
    app = WorkdashApp(work_items=_search_work_items(), todo_callback=callback)

    async def run() -> None:
        async with app.run_test(size=(60, 16)) as pilot:
            await pilot.press("t", "w")
            app.screen.query_one("#todo-text", Input).value = "Remember"
            await pilot.press("tab")
            body = app.screen.query_one("#todo-body", TextArea)
            assert app.focused is body
            await pilot.press("a", "enter", "b")
            assert body.text == "a\nb"
            assert not callback.called
            await pilot.press("tab")
            assert app.focused.id == "todo-target"
            shell = app.screen.query_one("#todo-shell")
            hint = list(shell.query(Static))[-1]
            assert shell.region.y >= 0
            assert hint.region.bottom <= shell.region.bottom
            await pilot.press("shift+tab")
            assert app.focused is body
            await pilot.press("ctrl+s")
            async with asyncio.timeout(3):
                while callback.call_count < 1:
                    await pilot.pause(0.01)
            callback.assert_called_with("Remember", None, "a\nb")
            await pilot.press("t", "w")
            app.screen.query_one("#todo-text", Input).value = "Title only"
            await pilot.press("enter")
            async with asyncio.timeout(3):
                while callback.call_count < 2:
                    await pilot.pause(0.01)
            callback.assert_called_with("Title only", None, None)
            await pilot.press("t", "w", "tab", "escape")
            assert app.screen.id == "_default"
            assert callback.call_count == 2

    asyncio.run(run())


def test_workdash_app_capture_todo_reports_the_failure_and_keeps_the_app_alive() -> None:
    """A gh failure while capturing must reach the footer instead of tearing down the TUI."""

    now_utc = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://github.com/owner/repo/pull/22",
    )

    def failing_todo_callback(
        _text: str, _target: str | None, _body: str | None
    ) -> dict[str, object]:
        raise RuntimeError("Failed to create the todo issue in testuser/todos: HTTP 401")

    app = WorkdashApp(
        work_items=[work_item],
        todo_callback=failing_todo_callback,
        now_utc=now_utc,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._perform_todo("Fix the flaky test", "", None)
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Todo failed: Failed to create the todo issue in testuser/todos: HTTP 401",
                pilot,
            )
            assert app.is_running
            _assert_no_modal_screens(app)
            await pilot.press("q")

    asyncio.run(run_smoke())


_SEARCH_NOW_UTC = datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC)


def _search_work_items() -> list[WorkItem]:
    """Three items whose Type/Repo/Title columns are pairwise distinguishable."""

    return [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=11,
            title="Fix the parser",
            created_at=datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
            url="https://github.com/owner/repo/issues/11",
        ),
        WorkItem(
            kind=WorkItemKind.TRACKED_PR,
            item_type=WorkItemType.PR,
            repo="owner/other",
            number=22,
            title="Ship the docs",
            created_at=datetime(2026, 2, 10, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 21, 0, 0, 0, tzinfo=UTC),
            url="https://github.com/owner/other/pull/22",
        ),
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=33,
            title="Unrelated chore",
            created_at=datetime(2026, 2, 15, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, 22, 0, 0, 0, tzinfo=UTC),
            url="https://github.com/owner/repo/issues/33",
        ),
    ]


async def _submit_search(app: WorkdashApp, pilot, query: str) -> None:
    """Open the search box and submit ``query``; no filter may be active."""

    await pilot.press("/")
    assert isinstance(app.screen, SearchDialog)
    app.screen.query_one("#search-text", Input).value = query
    await pilot.press("enter")


def _listed_titles(app: WorkdashApp) -> list[str]:
    table = app.query_one("#work-items", DataTable)
    return [str(table.get_row_at(index)[2]) for index in range(table.row_count)]


# The unfiltered listing of _search_work_items(), newest update first.
_ALL_SEARCH_TITLES = ["Unrelated chore", "Ship the docs", "Fix the parser"]


def test_dashboard_exclusions_remain_after_refresh_and_search() -> None:
    hidden, visible, other = _search_work_items()
    # The displayed repository is the todo target, not where the issue is stored.
    hidden = replace(
        hidden, repo="owner/todos", todo_target="https://gitlab.example.com/Platform_Team/tool.git"
    )
    markers = {(hidden.item_type, hidden.repo, hidden.number): "*"}
    refreshed = replace(visible, title="Updated docs")
    backend = MagicMock()
    backend.load_items.return_value = ([hidden, refreshed, other], markers)
    session = WorkdashSession(
        config=replace(_DEFAULT_TUI_CONFIG, excluded_repositories=["PLATFORM_TEAM/TOOL"]),
        backend=backend,
        work_items=[hidden, visible, other],
        suggestion_markers=markers,
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, refresh_callback=lambda: session.list_items(refresh=True))

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            await _submit_search(app, pilot, "fix the parser")
            assert footer.render().plain == "Search matched 0 of 2 item(s)."
            assert _listed_titles(app) == []

            await pilot.press("r")
            assert _listed_titles(app) == []
            assert footer.render().plain == "Refreshed 2 item(s)."
            assert session.work_items == [hidden, refreshed, other]

            await pilot.press("/")
            await _submit_search(app, pilot, "unrelated chore")
            assert _listed_titles(app) == ["Unrelated chore"]

    asyncio.run(run_smoke())


def test_type_width_tracks_widest_visible_item_after_search() -> None:
    work_items = _search_work_items()
    work_items[0].number = 123456789
    work_items[0].included = True
    app = WorkdashApp(work_items=work_items, now_utc=_SEARCH_NOW_UTC)

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            assert table.columns["type"].width == len("  IS+ 123456789")
            await _submit_search(app, pilot, "ship the docs")
            assert table.columns["type"].width == len("  VR 22")
            await pilot.press("/")
            assert table.columns["type"].width == len("  IS+ 123456789")

    asyncio.run(run_smoke())


def test_workdash_app_search_matches_displayed_state_suffix() -> None:
    work_items = _search_work_items()
    work_items[0].state = "CLOSED"
    app = WorkdashApp(work_items=work_items, now_utc=_SEARCH_NOW_UTC)

    async def run() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "parser (closed)")
            assert _listed_titles(app) == ["Fix the parser (closed)"]

    asyncio.run(run())


def test_workdash_app_search_matches_the_owner_cut_from_the_repo_column() -> None:
    work_items = _search_work_items()
    work_items[0].repo = "a-very-long-owner-name/some-repository"
    app = WorkdashApp(work_items=work_items, now_utc=_SEARCH_NOW_UTC)

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "a-very-long-owner-name")
            assert _listed_titles(app) == ["Fix the parser"]
            await pilot.press("q")

    asyncio.run(run_smoke())


@pytest.mark.parametrize(
    ("query", "title", "repo"),
    [
        ("33", "Unrelated chore", "owner/repo"),
        ("other", "Ship the docs", "owner/other"),
    ],
)
def test_search_accepts_a_bare_number_or_repository_fragment(query, title, repo) -> None:
    app = WorkdashApp(work_items=_search_work_items(), now_utc=_SEARCH_NOW_UTC)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, query)
            assert _listed_titles(app) == [title]
            row = app.query_one("#work-items", DataTable).get_row_at(0)
            assert str(row[1]) == repo
            if query == "33":
                assert str(row[0]).endswith("IS 33")

    asyncio.run(exercise())


def test_workdash_app_search_matches_rendered_columns_ignoring_case() -> None:
    work_items = _search_work_items()
    app = WorkdashApp(
        work_items=work_items,
        # The oldest item carries the suggestion marker, so its rendered title
        # is "* Fix the parser".
        suggestion_markers={(WorkItemType.ISSUE, "owner/repo", 11): "*"},
        now_utc=_SEARCH_NOW_UTC,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)
            command_bar = app.query_one("#command-footer", Static)

            assert _listed_titles(app) == ["Unrelated chore", "Ship the docs", "* Fix the parser"]

            # Case is ignored and internal spaces must match literally.
            await _submit_search(app, pilot, "fix the PARSER")
            assert _listed_titles(app) == ["* Fix the parser"]
            assert footer.render().plain == "Search matched 1 of 3 item(s)."

            await pilot.press("/")
            # The same words in reversed order carry no match: the needle is one
            # literal substring, not a set of independently matched words.
            await _submit_search(app, pilot, "parser fix")
            assert _listed_titles(app) == []

            await pilot.press("/")
            assert _listed_titles(app) == ["Unrelated chore", "Ship the docs", "* Fix the parser"]
            assert footer.render().plain == "Search cleared; 3 item(s) shown."
            # The search action is emphasized only while a filter is active.
            assert not any(s.start == 0 and s.end == 9 for s in command_bar.render().spans)

            await _submit_search(app, pilot, "OWNER/REPO")
            assert _listed_titles(app) == ["Unrelated chore", "* Fix the parser"]

            await pilot.press("/")
            await _submit_search(app, pilot, "issue#33")
            assert _listed_titles(app) == ["Unrelated chore"]

            await pilot.press("/")
            await _submit_search(app, pilot, "is 33")
            assert _listed_titles(app) == ["Unrelated chore"]

            await pilot.press("/")
            await _submit_search(app, pilot, "vr 22")
            assert _listed_titles(app) == ["Ship the docs"]

            await pilot.press("/")
            await _submit_search(app, pilot, "check#22")
            assert _listed_titles(app) == ["Ship the docs"]

            await pilot.press("/")
            # The Updated column is never searched: "6d" is the rendered
            # Updated value of the parser issue.
            await _submit_search(app, pilot, "6d")
            assert _listed_titles(app) == []

            await pilot.press("/")
            # The suggestion marker is decoration, not searchable content.
            await _submit_search(app, pilot, "*")
            assert _listed_titles(app) == []
            assert footer.render().plain == "Search matched 0 of 3 item(s)."

            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_search_box_dismissed_without_text_leaves_the_list_unchanged() -> None:
    app = WorkdashApp(work_items=_search_work_items(), now_utc=_SEARCH_NOW_UTC)

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await pilot.press("/")
            await pilot.press("escape")
            assert _listed_titles(app) == _ALL_SEARCH_TITLES

            await _submit_search(app, pilot, "")
            assert _listed_titles(app) == _ALL_SEARCH_TITLES

            await _submit_search(app, pilot, "   ")
            assert _listed_titles(app) == _ALL_SEARCH_TITLES

            _assert_no_modal_screens(app)
            assert app.query_one("#status-footer", Static).render().plain == "Loaded 3 item(s)."
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_actions_use_the_row_selected_in_the_filtered_list() -> None:
    work_items = _search_work_items()
    opened: list[WorkItem] = []
    app = WorkdashApp(
        work_items=work_items,
        open_callback=opened.append,
        now_utc=_SEARCH_NOW_UTC,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            # Sorted by updated_at descending the parser issue is last; after
            # filtering the cursor must clamp onto it as the only row.
            await _submit_search(app, pilot, "parser")
            assert table.cursor_row == 0
            assert app._selected_item() is work_items[0]
            await _choose_open(pilot)
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Opened issue owner/repo#11.",
                pilot,
            )
            assert opened == [work_items[0]]

            await pilot.press("/")
            await _submit_search(app, pilot, "no-such-item")
            assert app._selected_item() is None
            await pilot.press("v")
            await _wait_for_footer(app.query_one("#status-footer", Static), "View skipped.", pilot)
            assert opened == [work_items[0]]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_capture_todo_preserves_the_search_filter() -> None:
    work_items = _search_work_items()
    session = MagicMock(work_items=work_items, suggestion_markers={})
    session.busy_message.return_value = None

    def capture_todo(text, _target, _body):
        session.work_items = [
            *work_items,
            replace(work_items[0], repo="owner/todos", number=7, title=text),
        ]
        return {"item_id": "issue owner/todos#7"}

    app = WorkdashApp(
        work_items=work_items,
        session=session,
        todo_callback=capture_todo,
        now_utc=_SEARCH_NOW_UTC,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "parser")
            assert _listed_titles(app) == ["Fix the parser"]

            # Refreshing after capture keeps the active search.
            await app._perform_todo("Write the changelog", "", None)
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Captured todo issue owner/todos#7.",
                pilot,
            )
            assert _listed_titles(app) == ["Fix the parser"]
            await pilot.press("/")
            assert "Write the changelog" in _listed_titles(app)
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_including_new_work_restores_the_full_dashboard() -> None:
    items = _search_work_items()
    included = replace(
        items[1],
        number=111,
        title="Newly included",
        url="https://github.com/owner/other/pull/111",
        included=True,
    )
    app = WorkdashApp(
        work_items=items,
        include_callback=lambda *_: IncludeResult(fetched_item=included),
        now_utc=_SEARCH_NOW_UTC,
    )

    async def exercise() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "parser")
            assert _listed_titles(app) == ["Fix the parser"]
            await app._perform_include(included.url)
            titles = [title.removeprefix("* ") for title in _listed_titles(app)]
            assert sorted(titles) == sorted([*_ALL_SEARCH_TITLES, "Newly included"])

    asyncio.run(exercise())


def test_workdash_app_include_of_an_already_tracked_item_clears_the_search_filter() -> None:
    work_items = _search_work_items()
    duplicate = work_items[1]
    app = WorkdashApp(
        work_items=work_items,
        include_callback=lambda _url, _identities: IncludeResult(
            duplicate_identity=(duplicate.item_type, duplicate.repo, duplicate.number)
        ),
        now_utc=_SEARCH_NOW_UTC,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "parser")
            assert _listed_titles(app) == ["Fix the parser"]

            await app._perform_include(duplicate.url)
            await pilot.pause()
            assert _listed_titles(app) == _ALL_SEARCH_TITLES
            assert app._selected_item() is duplicate
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_reincluding_a_hidden_issue_saves_its_url_without_selecting_it(tmp_path) -> None:
    from workdash.backend import WorkdashBackend
    from workdash.included_items import IncludedItemsStore

    hidden, visible, _ = _search_work_items()
    store = IncludedItemsStore(tmp_path / "included.json")
    session = WorkdashSession(
        config=replace(_DEFAULT_TUI_CONFIG, excluded_repositories=["owner/repo"]),
        backend=WorkdashBackend(included_items_store=store, github_client=MagicMock()),
        work_items=[hidden, visible],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(
        session=session, include_callback=lambda url, _: session.include_item_by_url(url)
    )

    async def run() -> None:
        async with app.run_test() as pilot:
            await pilot.press("t", "i")
            assert isinstance(app.screen, IncludeDialog)
            app.screen.query_one("#include-url", Input).value = hidden.url
            await pilot.press("enter")

            footer = app.query_one("#status-footer", Static)
            await _wait_for_footer(
                footer, "Already tracking issue owner/repo#11; repository is excluded.", pilot
            )
            assert _listed_titles(app) == ["Ship the docs"]
            assert app._selected_item() is visible
            assert hidden.url in store.load()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("url", "error"),
    [
        ("https://example.com/not-github", "Invalid URL: https://example.com/not-github"),
        (
            "https://github.com/owner/repo/issues/44",
            "GitHub unreachable — URL not saved. Try again later.",
        ),
    ],
    ids=["invalid-url", "github-unavailable"],
)
def test_workdash_app_failed_include_keeps_the_search_filter_active(tmp_path, url, error) -> None:
    from workdash.backend import WorkdashBackend
    from workdash.github_client import TransientFetchError
    from workdash.included_items import IncludedItemsStore

    github = MagicMock()
    github.fetch_item_by_url.side_effect = TransientFetchError("HTTP 503")
    backend = WorkdashBackend(
        github_client=github,
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )
    app = WorkdashApp(
        work_items=_search_work_items(),
        include_callback=backend.include_item_by_url,
        now_utc=_SEARCH_NOW_UTC,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            command_bar = app.query_one("#command-footer", Static)
            footer = app.query_one("#status-footer", Static)
            await _submit_search(app, pilot, "parser")

            await pilot.press("t", "i")
            app.screen.query_one("#include-url", Input).value = url
            await pilot.press("enter")
            await _wait_for_footer(footer, error, pilot)
            _assert_no_modal_screens(app)
            assert _listed_titles(app) == ["Fix the parser"]
            spans = command_bar.render().spans
            assert (0, 9, "bold") in [(s.start, s.end, str(s.style)) for s in spans]

            # The filter is still live, so "/" clears it instead of reopening search.
            await pilot.press("/")
            _assert_no_modal_screens(app)
            assert _listed_titles(app) == _ALL_SEARCH_TITLES
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_analyze_keeps_the_active_search_filter() -> None:
    app = WorkdashApp(
        work_items=_search_work_items(),
        analyze_callback=lambda _item, _choice="codex": None,
        analyze_choices=_DEFAULT_TUI_CONFIG.tui_analyze_choices(),
        now_utc=_SEARCH_NOW_UTC,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "parser")
            assert _listed_titles(app) == ["Fix the parser"]

            # A fresh analysis re-renders the table to show the new suggestion
            # markers, but it does not change the loaded list, so the filter stays.
            await _open_analyze_menu(pilot, app)
            await _choose_perform_analysis(pilot, app)
            await pilot.press("1")
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Analyzed issue owner/repo#11 with claude.",
                pilot,
            )
            assert _listed_titles(app) == ["Fix the parser"]
            await pilot.press("q")

    asyncio.run(run_smoke())


def _cursor_anchor_work_items() -> list[WorkItem]:
    """Five items where the "parser" matches land on different rows once unfiltered."""

    def _item(number: int, title: str, updated_day: int) -> WorkItem:
        return WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=number,
            title=title,
            created_at=datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC),
            updated_at=datetime(2026, 2, updated_day, 0, 0, 0, tzinfo=UTC),
            url=f"https://github.com/owner/repo/issues/{number}",
        )

    # Listed newest first: epsilon, beta, gamma, delta, alpha.
    return [
        _item(1, "epsilon parser", 25),
        _item(2, "beta docs", 24),
        _item(3, "gamma parser", 23),
        _item(4, "delta chore", 22),
        _item(5, "alpha parser", 21),
    ]


# The unfiltered listing of _cursor_anchor_work_items(), newest update first.
_ALL_CURSOR_ANCHOR_TITLES = [
    "epsilon parser",
    "beta docs",
    "gamma parser",
    "delta chore",
    "alpha parser",
]


def test_workdash_app_clearing_the_search_filter_keeps_the_selected_item() -> None:
    work_items = _cursor_anchor_work_items()
    opened: list[WorkItem] = []
    app = WorkdashApp(
        work_items=work_items,
        open_callback=opened.append,
        now_utc=_SEARCH_NOW_UTC,
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            await _submit_search(app, pilot, "parser")
            assert _listed_titles(app) == ["epsilon parser", "gamma parser", "alpha parser"]

            await pilot.press("down", "down")
            assert app._selected_item() is work_items[4]

            # Clearing the filter must keep the same item selected, not row 2 of
            # the full list ("gamma parser").
            await pilot.press("/")
            assert _listed_titles(app) == _ALL_CURSOR_ANCHOR_TITLES
            assert app._selected_item() is work_items[4]
            assert table.cursor_row == 4

            await _choose_open(pilot)
            await _wait_for_footer(
                app.query_one("#status-footer", Static),
                "Opened issue owner/repo#5.",
                pilot,
            )
            assert opened == [work_items[4]]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_session_refresh_keeps_the_selected_item_while_filtered() -> None:
    work_items = _cursor_anchor_work_items()
    session = MagicMock(work_items=work_items, suggestion_markers={})
    session.busy_message.return_value = None
    app = WorkdashApp(work_items=work_items, session=session, now_utc=_SEARCH_NOW_UTC)

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "parser")
            await pilot.press("down", "down")
            assert app._selected_item() is work_items[4]

            # A control-server push preserves the filter and selection.
            app.refresh_from_session()
            await pilot.pause()
            assert _listed_titles(app) == ["epsilon parser", "gamma parser", "alpha parser"]
            assert app._selected_item() is work_items[4]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_workdash_app_session_refresh_dropping_the_selected_item_clamps_the_cursor() -> None:
    """With no search involved, a shorter refreshed list must pull the cursor back in range."""

    work_items = _cursor_anchor_work_items()
    session = MagicMock(work_items=work_items, suggestion_markers={})
    session.busy_message.return_value = None
    app = WorkdashApp(work_items=work_items, session=session, now_utc=_SEARCH_NOW_UTC)

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            await pilot.press("down", "down", "down", "down")
            assert app._selected_item() is work_items[4]

            session.work_items = work_items[:2]
            app.refresh_from_session()
            await pilot.pause()
            assert _listed_titles(app) == ["epsilon parser", "beta docs"]
            assert table.cursor_row == 1
            assert app._selected_item() is work_items[1]
            await pilot.press("q")

    asyncio.run(run_smoke())


def test_refresh_renders_sub_issue_parents_from_github(monkeypatch, tmp_path) -> None:
    import json
    import subprocess

    from workdash.backend import WorkdashBackend
    from workdash.included_items import IncludedItemsStore

    children = {("alpha", "one", "41"): ["CLOSED", "CLOSED"]}
    nodes = []
    for typename, repo, number, title in [
        ("Issue", "alpha/one", 41, "Parent issue with closed children"),
        ("Issue", "beta/two", 41, "Leaf issue"),
        ("PullRequest", "alpha/one", 42, "Pull request for issue"),
    ]:
        nodes.append(
            {
                "__typename": typename,
                "id": f"{repo}-{number}",
                "number": number,
                "title": title,
                "url": f"https://github.com/{repo}/issues/{number}",
                "createdAt": "2026-02-20T00:00:00Z",
                "updatedAt": "2026-02-20T00:00:00Z",
                "state": "OPEN",
                "repository": {"nameWithOwner": repo},
                **(
                    {
                        "subIssuesSummary": {
                            "total": len(children.get((*repo.split("/"), str(number)), []))
                        }
                    }
                    if typename == "Issue"
                    else {}
                ),
            }
        )

    def fake_gh(command, **kwargs):
        if command[:3] in (
            ["gh", "search", "prs"],
            ["gh", "search", "issues"],
            ["gh", "issue", "list"],
        ):
            payload = []
        elif "assigned: search" in command[4]:
            payload = {"data": {"assigned": {"nodes": []}}}
        elif "tracked: search" in command[4]:
            payload = {"data": {"tracked": {"nodes": nodes}}}
        elif "issues(first:" in command[4]:
            payload = {"data": {"repository": {"issues": {"nodes": []}}}}
        elif "closingIssuesReferences" in command[4]:
            payload = {"data": {"p0": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}}
        else:
            payload = {"data": {"tracked": {"nodes": nodes}}}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_gh)
    backend = WorkdashBackend(
        config=WorkdashConfig(github_username="user", repositories=("alpha/one", "beta/two")),
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )
    app = WorkdashApp(
        work_items=[],
        refresh_callback=backend.load_items,
        now_utc=datetime(2026, 2, 26, tzinfo=UTC),
    )

    async def run() -> None:
        async with app.run_test() as pilot:
            await app.action_refresh_items()
            await pilot.pause()
            await _submit_search(app, pilot, "issue")
            table = app.query_one("#work-items", DataTable)
            parent = table.get_row("issue:alpha/one#41")
            leaf = table.get_row("issue:beta/two#41")
            pr = table.get_row("pr:alpha/one#42")
            assert str(parent[0]).endswith("IS 41") and str(parent[1]) == "alpha/one"
            assert (
                str(parent[2]).endswith("Parent issue with closed children")
                and parent[2].style == "bold cyan"
            )
            assert str(leaf[0]).endswith("IS 41") and str(leaf[1]) == "beta/two"
            assert str(leaf[2]).endswith("Leaf issue") and not leaf[2].style
            assert (
                str(pr[0]).endswith("VR 42")
                and str(pr[2]).endswith("Pull request for issue")
                and not pr[2].style
            )

    asyncio.run(run())


def test_autodispatch_refresh_coalesces_transitions_without_blocking(monkeypatch) -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    first = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="First",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/1",
        has_sub_issues=True,
    )
    second = replace(first, number=2, title="Second", has_sub_issues=False)
    started, release = threading.Event(), threading.Event()
    backend = MagicMock()

    def fetch(repo, number, **kwargs):
        if number == 1:
            started.set()
            assert release.wait(5)
            return replace(first, title="Finished")
        return replace(second, title="Also finished")

    backend.github_client.fetch_item.side_effect = fetch
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[first, second],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    entry = {
        "id": "s",
        "status": "running",
        "scope": "owner/repo#ISSUE-2",
        "current_item": "owner/repo#ISSUE-1",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": None,
    }
    session.autodispatch_sessions = MagicMock(return_value=[entry])
    app = WorkdashApp(session=session, now_utc=now)
    poll_progress = app.autodispatch_panel._poll_autodispatch_progress
    monkeypatch.setattr(app.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)

    async def run():
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            assert table.get_row("issue:owner/repo#1")[2].style == "bold magenta"
            assert table.get_row("issue:owner/repo#2")[2].style == "bold"
            session.completed_autodispatch_item(entry["current_item"])
            entry["current_item"] = "owner/repo#ISSUE-2"
            await poll_progress()
            for _ in range(100):
                await pilot.pause(0.01)
                if started.is_set():
                    break
            assert started.is_set()
            await pilot.press("down")
            assert table.cursor_row == 1
            assert table.get_row("issue:owner/repo#1")[2].style == "bold cyan"
            assert table.get_row("issue:owner/repo#2")[2].style == "bold magenta"
            session.completed_autodispatch_item(entry["current_item"])
            entry["status"] = "stopped"
            await poll_progress()
            await wait_for_ui(lambda: table.get_row("issue:owner/repo#2")[2].style == "bold")
            backend.github_client.fetch_item.assert_called_once()
            release.set()
            for _ in range(150):
                await pilot.pause(0.02)
                if str(table.get_row("issue:owner/repo#2")[2]) == "Also finished":
                    break
            assert str(table.get_row("issue:owner/repo#1")[2]) == "Finished"
            assert str(table.get_row("issue:owner/repo#2")[2]) == "Also finished"
            assert table.cursor_row == 1

    try:
        asyncio.run(run())
    finally:
        release.set()


def test_autodispatch_refresh_retries_after_failure_without_blocking() -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="Before",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/1",
    )
    backend = MagicMock()
    backend.github_client.fetch_item.side_effect = [
        RuntimeError("unavailable"),
        replace(item, title="After"),
    ]
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[item, replace(item, number=2, title="Other")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.autodispatch_sessions = MagicMock(return_value=[])
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test() as pilot:
            original_set_timer = app.set_timer
            delays = []

            def shorten_retry(delay, callback):
                delays.append(delay)
                return original_set_timer(0.1, callback)

            app.set_timer = shorten_retry
            session.completed_autodispatch_item("owner/repo#ISSUE-1")
            await wait_for_ui(lambda: bool(delays))
            assert backend.github_client.fetch_item.call_count == 1
            assert delays == [30]
            await pilot.press("down")
            table = app.query_one("#work-items", DataTable)
            assert table.cursor_row == 1
            for _ in range(150):
                await pilot.pause(0.02)
                if str(table.get_row("issue:owner/repo#1")[2]) == "After":
                    break
            assert str(table.get_row("issue:owner/repo#1")[2]) == "After"
            assert backend.github_client.fetch_item.call_count == 2

    asyncio.run(run())


def test_autodispatch_updates_known_linked_pull_request_status(manual_autodispatch_poll) -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=9,
        title="Pull request",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/9",
        closing_issue_numbers=(1,),
        ci_state="SUCCESS",
    )
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(pr, ci_state="FAILURE")
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[pr],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    poll = manual_autodispatch_poll(app)

    async def run():
        async with app.run_test():
            table = app.query_one("#work-items", DataTable)
            assert str(table.get_row("pr:owner/repo#9")[0]).startswith("✓")
            session.completed_autodispatch_item("owner/repo#ISSUE-1")
            await poll()
            await wait_for_ui(lambda: str(table.get_row("pr:owner/repo#9")[0]).startswith("✗"))
            backend.load_items.assert_not_called()
            assert backend.github_client.fetch_item.call_args.args[:2] == ("owner/repo", 9)

    asyncio.run(run())


def test_autodispatch_refresh_updates_filtered_linked_pr_status() -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    issue = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="Issue",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/1",
    )
    pr = replace(
        issue,
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        number=9,
        title="Pull request",
        closing_issue_numbers=(1,),
        ci_state="SUCCESS",
    )
    backend = MagicMock()
    backend.github_client.fetch_item.side_effect = lambda repo, number, **kwargs: (
        replace(issue, title="Updated issue") if number == 1 else replace(pr, ci_state="FAILURE")
    )
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[issue, pr],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    entry = {
        "id": "s",
        "status": "running",
        "scope": "owner/repo",
        "current_item": "owner/repo#ISSUE-1",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": None,
    }
    session.autodispatch_sessions = MagicMock(return_value=[entry])
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test() as pilot:
            await _submit_search(app, pilot, "Pull request")
            table = app.query_one("#work-items", DataTable)
            assert table.row_count == 1
            assert table.get_row("pr:owner/repo#9")[2].style == "bold magenta"
            assert str(table.get_row("pr:owner/repo#9")[0]).startswith("✓")
            entry["status"] = "stopped"
            session.completed_autodispatch_item("owner/repo#ISSUE-1")
            await wait_for_ui(lambda: str(table.get_row("pr:owner/repo#9")[0]).startswith("✗"))
            assert table.get_row("pr:owner/repo#9")[2].style == "bold"
            assert issue.title == "Updated issue"
            assert app._selected_item() is pr

    asyncio.run(run())


def test_autodispatch_progress_preserves_scroll_away_from_selection() -> None:
    now = datetime(2026, 2, 26, tzinfo=UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=n,
            title=f"Issue {n}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/issues/{n}",
        )
        for n in range(1, 51)
    ]
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=items,
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.autodispatch_sessions = MagicMock(return_value=[])
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test(size=(80, 12)) as pilot:
            table = app.query_one("#work-items", DataTable)
            progress = app.query_one("#autodispatch-scroll")
            await pilot.pause()
            assert not progress.display
            table.scroll_to(y=25, animate=False, force=True)
            await pilot.pause()
            assert table.cursor_row == 0 and table.scroll_y == 25
            session.autodispatch_sessions.return_value = [
                {
                    "id": "s",
                    "status": "running",
                    "scope": "owner/repo#1",
                    "current_item": None,
                    "selected_group": None,
                    "stage": "developing",
                    "launch_reason": None,
                    "iteration": 1,
                    "elapsed_seconds": 0,
                    "error": None,
                }
            ]
            await wait_for_ui(lambda: progress.display and progress.region.height > 0)
            await pilot.pause()
            assert table.cursor_row == 0 and table.scroll_y == 25
            session.autodispatch_sessions.return_value = []
            await wait_for_ui(lambda: not progress.display)
            await pilot.pause()
            assert table.cursor_row == 0 and table.scroll_y == 25
            await pilot.resize_terminal(80, 10)
            await pilot.pause()
            assert table.scroll_y == 0
            table.move_cursor(row=48)
            await pilot.pause()
            assert table.cursor_row == 48
            row_y = table.region.y + table._get_row_region(48).y - int(table.scroll_y)
            rows = app.screen._compositor.render_strips()
            assert table.region.y + table.header_height <= row_y < table.region.bottom
            assert "Issue 49 " in rows[row_y].text
            await pilot.press("down")
            assert table.cursor_row == 49 and table.scroll_y > 0

    asyncio.run(run())


def test_autodispatch_refresh_preserves_scroll_away_from_selection() -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=n,
            title=f"Issue {n}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/issues/{n}",
        )
        for n in range(1, 51)
    ]
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(items[0], title="Updated issue")
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=items,
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test(size=(80, 12)) as pilot:
            table = app.query_one("#work-items", DataTable)
            await pilot.pause()
            selected = app._selected_item()
            table.scroll_to(y=25, animate=False, force=True)
            await pilot.pause()
            assert table.scroll_y == 25
            session.completed_autodispatch_item("owner/repo#ISSUE-1")
            app._pending_autodispatch.add("owner/repo#ISSUE-1")
            await app._refresh_autodispatch_items()
            await pilot.pause()
            assert str(table.get_row("issue:owner/repo#1")[2]) == "Updated issue"
            assert app._selected_item().number == selected.number
            assert table.scroll_y == 25

    asyncio.run(run())


def test_autodispatch_refresh_preserves_search_selection_and_viewport() -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=n,
            title="Hidden" if n == 1 else f"Match {n}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/issues/{n}",
        )
        for n in range(1, 31)
    ]
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(items[0], title="Match added")
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=items,
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test(size=(80, 12)) as pilot:
            await pilot.press("/", "m", "a", "t", "c", "h", "enter")
            table = app.query_one("#work-items", DataTable)
            table.move_cursor(row=15)
            await pilot.pause()
            selected = app._selected_item()
            scroll = table.scroll_y
            assert table._get_row_region(table.cursor_row).y - scroll == table.size.height - 1
            session.completed_autodispatch_item("owner/repo#ISSUE-1")
            app._pending_autodispatch.add("owner/repo#ISSUE-1")
            await app._refresh_autodispatch_items()
            for _ in range(100):
                await pilot.pause(0.01)
                if table._get_row_region(table.cursor_row).y - table.scroll_y < table.size.height:
                    break
            assert app._selected_item() == selected
            assert table._get_row_region(table.cursor_row).y - table.scroll_y < table.size.height

    asyncio.run(run())


def test_autodispatch_refresh_updates_search_membership() -> None:
    from dataclasses import replace
    from datetime import timedelta

    now = datetime(2026, 2, 26, tzinfo=UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=n,
            title=f"Match {n}" if n != 21 else "Hidden",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/issues/{n}",
        )
        for n in range(1, 22)
    ]
    backend = MagicMock()
    backend.github_client.fetch_item.side_effect = lambda repo, number, **kwargs: replace(
        items[number - 1],
        title="Hidden" if number == 1 else "Match added",
        updated_at=now + timedelta(days=1) if number == 21 else now,
    )
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=items,
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test(size=(80, 12)) as pilot:
            await pilot.press("/", "m", "a", "t", "c", "h", "enter")
            table = app.query_one("#work-items", DataTable)
            table.move_cursor(row=10)
            await pilot.pause()
            selected = app._selected_item()
            scroll = table.scroll_y
            assert scroll > 0
            for number in (1, 21):
                session.completed_autodispatch_item(f"owner/repo#ISSUE-{number}")
                app._pending_autodispatch.add(f"owner/repo#ISSUE-{number}")
                await app._refresh_autodispatch_items()
                await pilot.pause()
                assert app._selected_item() == selected
                assert table.scroll_y == scroll
            assert table.row_count == 20
            assert all(str(table.get_row_at(i)[2]).startswith("Match") for i in range(20))
            assert str(table.get_row_at(0)[2]) == "Match added"
            await pilot.press("/")
            assert table.row_count == 21
            assert str(table.get_row("issue:owner/repo#1")[2]) == "Hidden"

    asyncio.run(run())


def test_autodispatch_refresh_updates_all_displayed_linked_pull_requests() -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=n,
            title=f"Old {n}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/pull/{n}",
            closing_issue_numbers=(1,),
        )
        for n in (2, 3)
    ]
    backend = MagicMock()
    backend.github_client.fetch_item.side_effect = lambda repo, number, **kwargs: replace(
        items[number - 2], title=f"Updated {number}"
    )
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=items,
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test(size=(80, 12)) as pilot:
            app._pending_autodispatch.add("owner/repo#ISSUE-1")
            await app._refresh_autodispatch_items()
            await pilot.pause()
            table = app.query_one("#work-items", DataTable)
            assert {str(table.get_row_at(i)[2]) for i in range(2)} == {"Updated 2", "Updated 3"}
            assert {item["title"] for item in session.list_items()["items"]} == {
                "Updated 2",
                "Updated 3",
            }

    asyncio.run(run())


def test_autodispatch_refresh_sorts_and_preserves_selection_and_scroll() -> None:
    from dataclasses import replace
    from datetime import timedelta

    now = datetime(2026, 2, 26, tzinfo=UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=n,
            title=f"Issue {n}",
            created_at=now,
            updated_at=now - timedelta(days=n),
            url=f"https://github.com/owner/repo/issues/{n}",
        )
        for n in range(1, 21)
    ]
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(items[-1], updated_at=now)
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=items,
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test(size=(80, 12)) as pilot:
            table = app.query_one("#work-items", DataTable)
            table.move_cursor(row=10)
            await pilot.pause()
            table.move_cursor(row=9)
            await pilot.pause()
            selected = app._selected_item()
            scroll = table.scroll_y
            assert scroll > 0
            session.completed_autodispatch_item("owner/repo#ISSUE-20")
            app._pending_autodispatch.add("owner/repo#ISSUE-20")
            await app._refresh_autodispatch_items()
            await pilot.pause()
            assert [str(table.get_row_at(i)[2]) for i in range(20)] == [
                f"Issue {n}" for n in (20, *range(1, 20))
            ]
            assert app._selected_item() == selected
            assert table.scroll_y == scroll
            app.refresh_from_session()
            assert str(table.get_row_at(0)[2]) == "Issue 20"

    asyncio.run(run())


def test_autodispatch_refresh_preserves_scrolled_selection_when_timestamp_changes() -> None:
    from dataclasses import replace
    from datetime import timedelta

    now = datetime(2026, 2, 26, tzinfo=UTC)
    updated_at = now
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=n,
            title=f"Issue {n}",
            created_at=now,
            updated_at=now - timedelta(days=n),
            url=f"https://github.com/owner/repo/issues/{n}",
        )
        for n in range(1, 21)
    ]
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(items[-1], updated_at=updated_at)
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=items,
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test(size=(80, 12)) as pilot:
            table = app.query_one("#work-items", DataTable)
            table.move_cursor(row=19)
            await pilot.pause()
            scroll = table.scroll_y
            assert scroll > 0
            session.completed_autodispatch_item("owner/repo#ISSUE-20")
            await wait_for_ui(lambda: app._selected_item().updated_at == updated_at)
            assert app._selected_item().number == 20
            assert table.cursor_row == 0
            await pilot.pause()
            assert table._get_row_region(table.cursor_row).y - table.scroll_y >= table.header_height

    asyncio.run(run())


def test_autodispatch_lifecycle_refreshes_completed_issue_and_highlights_next(monkeypatch) -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    first = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="First",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/1",
    )
    second = replace(first, number=2, title="Second", url="https://github.com/owner/repo/issues/2")
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(first, state="CLOSED")
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[first, second],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    session.prepare_autodispatch = MagicMock()
    session.dispatch_once = MagicMock(
        side_effect=[
            {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-1",
                "pane_id": "terminal_1",
                "session": "workdash",
            },
            {
                "status": "launched",
                "item_id": "owner/repo#ISSUE-2",
                "pane_id": "terminal_2",
                "session": "workdash",
            },
        ]
    )
    stub_session_dispatch(monkeypatch, session)
    session.review = MagicMock(return_value={"status": "nothing_to_review"})
    finished = threading.Event()
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr(
        "workdash.launcher.zellij.load_zellij_panes",
        lambda _: [{"id": 2} if finished.is_set() else {"id": 1}],
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test() as pilot:
            session.start_autodispatch(scope="owner/repo", agent="claude")
            for _ in range(100):
                await pilot.pause(0.02)
                if table_style(1) == "bold magenta":
                    break
            assert table_style(1) == "bold magenta"
            finished.set()
            for _ in range(150):
                await pilot.pause(0.02)
                table = app.query_one("#work-items", DataTable)
                if (
                    str(table.get_row("issue:owner/repo#1")[2]) == "First (closed)"
                    and table_style(2) == "bold magenta"
                ):
                    break
            assert str(table.get_row("issue:owner/repo#1")[2]) == "First (closed)"
            assert session.work_items[0].state == "CLOSED"
            assert table_style(1) == "bold"
            assert table_style(2) == "bold magenta"

    def table_style(number):
        return (
            app.query_one("#work-items", DataTable).get_row(f"issue:owner/repo#{number}")[2].style
        )

    try:
        asyncio.run(run())
    finally:
        for entry in session._autodispatch.values():
            entry.stop()
            entry.thread.join(timeout=2)


def test_autodispatch_highlights_linked_prs_when_issue_row_is_absent(
    manual_autodispatch_poll,
) -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    pr = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=9,
        title="Same repo",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/9",
        closing_issue_numbers=(1,),
    )
    cross = replace(
        pr,
        repo="other/repo",
        number=10,
        title="Cross repo",
        closing_issue_numbers=(),
        linked_issues=(("OWNER/repo", 1),),
    )
    scope = replace(pr, number=11, title="Scope", closing_issue_numbers=(2,))
    issue = replace(
        pr,
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        number=1,
        title="Issue",
        closing_issue_numbers=(),
    )
    parent = replace(issue, number=2, title="Parent issue", has_sub_issues=True)
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[pr, cross, scope, parent],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    entry = {
        "id": "s",
        "status": "running",
        "scope": "owner/repo#ISSUE-2",
        "current_item": "owner/repo#ISSUE-1",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": None,
    }
    session.autodispatch_sessions = MagicMock(return_value=[entry])
    app = WorkdashApp(session=session, now_utc=now)

    poll = manual_autodispatch_poll(app)

    async def run():
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            assert table.get_row("pr:owner/repo#9")[2].style == "bold magenta"
            assert table.get_row("pr:other/repo#10")[2].style == "bold magenta"
            assert table.get_row("pr:owner/repo#11")[2].style == "bold"
            session.work_items.append(issue)
            app.refresh_from_session()
            assert table.get_row("issue:owner/repo#1")[2].style == "bold magenta"
            assert table.get_row("issue:owner/repo#2")[2].style == "bold cyan"
            assert table.get_row("pr:owner/repo#9")[2].style == "bold"
            await _submit_search(app, pilot, "Same repo")
            assert table.get_row("pr:owner/repo#9")[2].style == "bold magenta"
            entry["status"] = "stopped"
            await poll()
            await pilot.pause()
            assert table.get_row("pr:owner/repo#9")[2].style == "bold"
            entry["status"] = "running"
            await poll()
            await pilot.pause()
            assert table.get_row("pr:owner/repo#9")[2].style == "bold magenta"
            await pilot.press("/")
            assert table.get_row("pr:owner/repo#9")[2].style == "bold"
            session.work_items.remove(issue)
            app.refresh_from_session()
            entry["status"] = "stopped"
            await poll()
            await pilot.pause()
            assert table.get_row("pr:owner/repo#9")[2].style == "bold"
            assert table.get_row("pr:other/repo#10")[2].style == "bold"

    asyncio.run(run())


def test_autodispatch_retries_all_pr_rows_after_fetch_failure() -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    prs = [
        WorkItem(
            kind=WorkItemKind.TRACKED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=n,
            title=f"Old {n}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/pull/{n}",
            closing_issue_numbers=(1,),
        )
        for n in (2, 3)
    ]
    backend = MagicMock()
    backend.github_client.fetch_item.side_effect = [
        replace(prs[0], title="New 2"),
        RuntimeError("unavailable"),
        replace(prs[1], title="New 3"),
    ]
    backend.github_client.fetch_linked_issues_for_pull_request.return_value = []
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=prs,
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test() as pilot:
            original_set_timer = app.set_timer
            delays = []

            def shorten_retry(delay, callback):
                delays.append(delay)
                return original_set_timer(0.5, callback)

            app.set_timer = shorten_retry
            table = app.query_one("#work-items", DataTable)
            session.completed_autodispatch_item("owner/repo#ISSUE-1")
            await wait_for_ui(lambda: bool(delays))
            assert delays == [30]
            assert [pr.title for pr in session.work_items] == ["New 2", "Old 3"]
            assert [str(table.get_row(f"pr:owner/repo#{n}")[2]) for n in (2, 3)] == [
                "New 2",
                "(IS 1) Old 3",
            ]
            for _ in range(150):
                await pilot.pause(0.02)
                if str(table.get_row("pr:owner/repo#3")[2]) == "New 3":
                    break
            assert [pr.title for pr in session.work_items] == ["New 2", "New 3"]
            assert [str(table.get_row(f"pr:owner/repo#{n}")[2]) for n in (2, 3)] == [
                "New 2",
                "New 3",
            ]

    asyncio.run(run())


def test_autodispatch_refresh_removes_selected_nonmatching_search_result(
    manual_autodispatch_poll,
) -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="Match first",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/1",
    )
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(item, title="Changed")
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[item, replace(item, number=2, title="Match second")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    poll = manual_autodispatch_poll(app)

    async def run():
        async with app.run_test() as pilot:
            await pilot.press("/", "m", "a", "t", "c", "h", "enter")
            assert app._selected_item().number == 1
            session.completed_autodispatch_item("owner/repo#ISSUE-1")
            table = app.query_one("#work-items", DataTable)
            await poll()
            await wait_for_ui(lambda: table.row_count == 1)
            assert app._selected_item().number == 2
            assert str(table.get_row_at(0)[2]) == "Match second"

    asyncio.run(run())


def test_loaded_linked_pr_tracks_autodispatch_stop(monkeypatch) -> None:
    from dataclasses import replace
    from datetime import timedelta

    from workdash.backend import WorkdashBackend

    now = datetime(2026, 2, 26, tzinfo=UTC)
    github = MagicMock()
    raw = {
        "repo": "owner/repo",
        "number": 1,
        "title": "Issue",
        "url": "https://github.com/owner/repo/issues/1",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    github.list_open_assigned_issues.return_value = [
        {
            **raw,
            "number": n,
            "title": f"Issue {n}",
            "updated_at": (now - timedelta(days=n)).isoformat(),
        }
        for n in range(1, 22)
    ]
    github.list_open_authored_prs.return_value = [
        {
            **raw,
            "number": 99,
            "title": "Linked PR",
            "url": "https://github.com/owner/repo/pull/99",
            "ci_state": "SUCCESS",
            "review_decision": None,
            "review_requested": False,
            "has_unresolved_comments": False,
        }
    ]
    for method in (
        "list_recent_tracked_items",
        "list_open_todo_issues",
    ):
        getattr(github, method).return_value = []
    github.list_actionable_review_prs.return_value = ([], set())
    github.fetch_linked_issues.return_value = {("owner/repo", 99): [("owner/repo", 1)]}
    github.fetch_linked_issues_for_pull_request.return_value = [("owner/repo", 1)]
    cache, store = MagicMock(), MagicMock()
    cache.load_analysis.return_value = cache.load_analysis_date.return_value = None
    store.load.return_value = []
    backend = WorkdashBackend(
        github_client=github,
        analysis_cache=cache,
        included_items_store=store,
        config=_DEFAULT_TUI_CONFIG,
    )
    items, markers = backend.load_items()
    assert not any(item.item_type == WorkItemType.ISSUE and item.number == 1 for item in items)
    pr = next(item for item in items if item.item_type == WorkItemType.PR)
    github.fetch_item.return_value = replace(pr, ci_state="FAILURE")
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=items,
        suggestion_markers=markers,
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    session.prepare_autodispatch = MagicMock()
    session.dispatch_once = MagicMock(
        return_value={
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_1",
            "session": "workdash",
        }
    )
    stub_session_dispatch(monkeypatch, session)
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        async with app.run_test(size=(80, 12)) as pilot:
            entry = session.start_autodispatch(scope="owner/repo", agent="claude")
            table = app.query_one("#work-items", DataTable)
            for _ in range(100):
                await pilot.pause(0.02)
                if table.get_row("pr:owner/repo#99")[2].style == "bold magenta":
                    break
            assert table.get_row("pr:owner/repo#99")[2].style == "bold magenta"
            assert str(table.get_row("pr:owner/repo#99")[0]).startswith("✓")
            table.move_cursor(row=10)
            for _ in range(100):
                await pilot.pause(0.02)
                if (
                    table.scroll_y == table.scroll_target_y
                    and table.scroll_y > 0
                    and table._get_row_region(table.cursor_row).y - table.scroll_y
                    < table.size.height
                ):
                    break
            assert table.scroll_y == table.scroll_target_y
            assert table._get_row_region(table.cursor_row).y - table.scroll_y < table.size.height
            footer = app.query_one("#command-footer", Static)

            def visible_selection() -> str:
                row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
                title = str(table.get_row(row_key)[2])
                strips = app.screen._compositor.render_strips()
                table_rows = strips[table.region.y : min(table.region.bottom, footer.region.y)]
                assert any(f"{title} " in strip.text for strip in table_rows)
                return row_key.value

            selected, scroll = visible_selection(), table.scroll_y
            assert scroll > 0
            session.stop_autodispatch(str(entry["id"]))
            for _ in range(100):
                await pilot.pause(0.02)
                if str(table.get_row("pr:owner/repo#99")[0]).startswith("✗"):
                    break
            assert str(table.get_row("pr:owner/repo#99")[0]).startswith("✗")
            assert table.get_row("pr:owner/repo#99")[2].style == "bold"
            assert visible_selection() == selected
            assert table.scroll_y == scroll

    try:
        asyncio.run(run())
    finally:
        session.stop_autodispatch_sessions()
        for entry in session._autodispatch.values():
            entry.thread.join(timeout=2)


def test_autodispatch_refresh_displays_successes_and_retries_failed_rows() -> None:
    from dataclasses import replace

    now = datetime(2026, 2, 26, tzinfo=UTC)
    issue = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="Old issue",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/1",
    )
    prs = [
        WorkItem(
            kind=WorkItemKind.TRACKED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=n,
            title=f"Old {n}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/pull/{n}",
            closing_issue_numbers=(1,),
        )
        for n in (2, 3)
    ]
    backend = MagicMock()
    failed = True

    def fetch(repo, number, **kwargs):
        if number == 2 and failed:
            return None
        return replace({1: issue, 2: prs[0], 3: prs[1]}[number], title=f"Updated {number}")

    backend.github_client.fetch_item.side_effect = fetch
    backend.github_client.fetch_linked_issues_for_pull_request.return_value = [("owner/repo", 1)]
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[issue, *prs],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session, now_utc=now)

    async def run():
        nonlocal failed
        async with app.run_test(size=(80, 12)) as pilot:
            app._pending_autodispatch.add("owner/repo#ISSUE-1")
            await app._refresh_autodispatch_items()
            await pilot.pause()
            table = app.query_one("#work-items", DataTable)
            assert {str(table.get_row_at(i)[2]) for i in range(3)} == {
                "Updated 1",
                "(IS 1) Old 2",
                "(IS 1) Updated 3",
            }
            assert "Cannot refresh owner/repo#2" in app._status_message
            failed = False
            app._pending_autodispatch.add("owner/repo#ISSUE-1")
            await app._refresh_autodispatch_items()
            await pilot.pause()
            assert {str(table.get_row_at(i)[2]) for i in range(3)} == {
                "Updated 1",
                "(IS 1) Updated 2",
                "(IS 1) Updated 3",
            }

    asyncio.run(run())


def test_included_pull_request_highlights_running_autodispatch() -> None:
    from workdash.backend import WorkdashBackend

    now = datetime(2026, 2, 26, tzinfo=UTC)
    pr = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=2,
        title="Included PR",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/2",
        included=True,
    )
    github = MagicMock()
    github.fetch_item_by_url.return_value = pr
    github.fetch_linked_issues_for_pull_request.return_value = [("owner/repo", 1)]
    backend = WorkdashBackend(
        github_client=github,
        analysis_cache=MagicMock(),
        included_items_store=MagicMock(),
        config=_DEFAULT_TUI_CONFIG,
    )
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.autodispatch_sessions = MagicMock(
        return_value=[
            {
                "id": "s",
                "status": "running",
                "scope": "owner/repo",
                "current_item": "owner/repo#ISSUE-1",
                "selected_group": None,
                "stage": "developing",
                "launch_reason": None,
                "iteration": 1,
                "elapsed_seconds": 0,
                "error": None,
            }
        ]
    )
    app = WorkdashApp(
        session=session,
        now_utc=now,
        include_callback=lambda url, _: session.include_item_by_url(url),
    )

    async def run():
        async with app.run_test() as pilot:
            await pilot.pause()
            await app._perform_include(pr.url)
            await pilot.pause()
            assert (
                app.query_one("#work-items", DataTable).get_row("pr:owner/repo#2")[2].style
                == "bold magenta"
            )

    asyncio.run(run())


def test_include_pull_request_warns_when_linked_issues_unavailable(tmp_path) -> None:
    from workdash.backend import WorkdashBackend
    from workdash.included_items import IncludedItemsStore

    now = datetime(2026, 2, 26, tzinfo=UTC)
    pr = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=2,
        title="Included PR",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/pull/2",
        included=True,
    )
    github = MagicMock()
    github.fetch_item_by_url.return_value = pr
    github.fetch_linked_issues_for_pull_request.side_effect = RuntimeError("unavailable")
    store = IncludedItemsStore(tmp_path / "included.json")
    backend = WorkdashBackend(
        github_client=github,
        analysis_cache=MagicMock(),
        included_items_store=store,
        config=_DEFAULT_TUI_CONFIG,
    )
    app = WorkdashApp(
        work_items=[],
        suggestion_markers={},
        now_utc=now,
        include_callback=backend.include_item_by_url,
    )
    notifications = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs.get("severity")))

    async def run():
        async with app.run_test() as pilot:
            await app._perform_include(pr.url)
            await pilot.pause()
            assert "Included PR" in str(app.query_one("#work-items", DataTable).get_row_at(0)[2])
            assert store.load() == [pr.url]
            assert any(
                "linked" in message.lower()
                and "refresh" in message.lower()
                and severity == "warning"
                for message, severity in notifications
            )

    asyncio.run(run())


def test_refresh_does_not_restore_todo_closed_after_capture() -> None:
    now = datetime.now(UTC)
    item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/todos",
        number=42,
        title="Close me",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/todos/issues/42",
    )
    backend = MagicMock()
    backend.load_items.return_value = ([item], {})
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="owner/todos"),
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(
        session=session,
        refresh_callback=lambda: (
            session.list_items(refresh=True) and (session.work_items, session.suggestion_markers)
        ),
    )
    session.items_changed_callback = app.refresh_from_session

    async def run_test() -> None:
        async with app.run_test():

            async def interrupted_refresh(*, message, callback):
                captured = callback()
                session.close_todo(item="42")
                return captured

            app.run_with_busy_screen = interrupted_refresh
            await app.action_refresh_items()
            assert app.query_one("#work-items", DataTable).row_count == 0
            assert session.list_items()["items"] == []

    asyncio.run(run_test())


@pytest.mark.parametrize("duplicate", [False, True])
def test_include_closed_todo_is_pruned_on_refresh(tmp_path, duplicate: bool) -> None:
    from workdash.backend import WorkdashBackend
    from workdash.github_client import GitHubClient
    from workdash.included_items import IncludedItemsStore

    now = datetime.now(UTC)
    item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/todos",
        number=42,
        title="Close me",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/todos/issues/42",
    )
    github = MagicMock(spec=GitHubClient)
    for name in (
        "list_open_authored_prs",
        "list_open_assigned_issues",
        "list_recent_tracked_items",
        "list_open_todo_issues",
    ):
        getattr(github, name).return_value = []
    github.list_actionable_review_prs.return_value = ([], set())
    github.fetch_item_by_url.side_effect = [None] if duplicate else [item, None]
    store = IncludedItemsStore(tmp_path / "included.json")
    config = WorkdashConfig(todo_repository="owner/todos")
    backend = WorkdashBackend(
        config=config,
        github_client=github,
        included_items_store=store,
        cache_root=tmp_path / "cache",
    )
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[item] if duplicate else [],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(
        session=session,
        include_callback=lambda url, _: session.include_item_by_url(url),
        refresh_callback=lambda: session.list_items(refresh=True),
    )
    session.items_changed_callback = app.refresh_from_session

    async def run_test() -> None:
        async with app.run_test():

            async def interrupted_include(*, message, callback):
                captured = callback()
                assert store.load() == [item.url]
                session.close_todo(item="42")
                return captured

            app.run_with_busy_screen = interrupted_include
            await app._perform_include(item.url)
            assert app.query_one("#work-items", DataTable).row_count == 0
            assert session.list_items()["items"] == []
            session.list_items(refresh=True)
            assert app.query_one("#work-items", DataTable).row_count == 0
            assert session.list_items()["items"] == []
            assert store.load() == []
            github.close_todo.assert_called_once_with(todo_repository="owner/todos", number=42)
            assert github.fetch_item_by_url.call_count == (1 if duplicate else 2)

    asyncio.run(run_test())


def test_done_key_on_todo_row_reports_close_failure_and_keeps_the_row() -> None:
    now = datetime.now(UTC)
    item = WorkItem(
        kind=WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/todos",
        number=42,
        title="Close me",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/todos/issues/42",
    )
    session = WorkdashSession(
        config=replace(_DEFAULT_TUI_CONFIG, todo_repository="owner/todos"),
        backend=MagicMock(),
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.close_todo = MagicMock(side_effect=RuntimeError("API down"))
    app = WorkdashApp(session=session)
    notifications = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs.get("severity")))

    async def run_test() -> None:
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            status = app.query_one("#status-footer", Static)
            table.move_cursor(row=0)
            await pilot.pause()
            await pilot.press("d")
            for _ in range(50):
                await pilot.pause(0.02)
                if status.render().plain.startswith("Close failed: "):
                    break
            footer = status.render().plain
            assert footer.startswith("Close failed: "), footer
            assert "API down" in footer
            session.close_todo.assert_called_once()
            assert table.row_count == 1
            assert "Close me" in str(table.get_row_at(0)[2])
            assert any(
                message.startswith("Close failed: ") and severity == "error"
                for message, severity in notifications
            )
            _assert_no_modal_screens(app)

    asyncio.run(run_test())


def test_progress_command_hint_tracks_selection_and_focus():
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    running = {
        "id": "running",
        "status": "running",
        "scope": "owner/repo#1",
        "current_item": "owner/repo#1",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": None,
        "automerge": True,
    }
    blocked = {**running, "id": "blocked", "status": "blocked", "automerge": False}
    failed = {**blocked, "id": "failed", "status": "failed", "error": "failed"}
    session.autodispatch_sessions = MagicMock(return_value=[running, blocked, failed])
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test() as pilot:
            table_footer = app.query_one("#command-footer", Static)
            progress_footer = app.query_one("#autodispatch-footer", Static)
            assert table_footer.display and "(d)ispatch" in table_footer.render().plain
            assert not progress_footer.display
            await pilot.press("shift+tab")
            assert not table_footer.display
            assert progress_footer.display
            assert progress_footer.render().plain == "(f)ocus (m)erge off (s)top"
            await pilot.press("down")
            assert progress_footer.render().plain == "(f)ocus (m)erge (s)top"
            await pilot.press("down")
            assert progress_footer.render().plain == "(f)ocus (m)erge (s)top (r)etry"
            await pilot.press("tab")
            assert table_footer.display and "(d)ispatch" in table_footer.render().plain
            assert not progress_footer.display

    asyncio.run(run())


def test_progress_r_retries_only_the_selected_failed_session(monkeypatch):
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    running = {
        "id": "running",
        "status": "running",
        "scope": "owner/repo#1",
        "current_item": "owner/repo#1",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": None,
        "automerge": False,
    }
    failed = {
        **running,
        "id": "failed",
        "status": "failed",
        "scope": "owner/repo#2",
        "current_item": "owner/repo#9",
        "error": "boom",
        "automerge": True,
    }
    replacement = {**failed, "id": "replacement", "status": "running", "error": None}
    session.autodispatch_sessions = MagicMock(return_value=[running, failed])

    def retry_autodispatch(session_id):
        # The server replaces the failed session with the running replacement.
        session.autodispatch_sessions.return_value = [running, replacement]
        return replacement

    session.retry_autodispatch = MagicMock(side_effect=retry_autodispatch)
    app = WorkdashApp(session=session)
    # Keep the 1s poll from refreshing progress behind the retry's own refresh.
    monkeypatch.setattr(app.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)

    async def run():
        async with app.run_test() as pilot:
            await pilot.press("shift+tab")
            # The running session is selected first: r stays the Refresh key.
            await pilot.press("r")
            session.retry_autodispatch.assert_not_called()
            assert app.query_one("#status-footer", Static).render().plain == "Refresh skipped."
            # Selecting the failed session makes r retry that session by id.
            await pilot.press("down", "r")
            # Retry runs off the UI thread under a busy screen; wait for its redraw.
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "Failed:" not in progress.render().plain)
            session.retry_autodispatch.assert_called_once_with("failed")

    asyncio.run(run())


def test_progress_r_ignores_a_second_press_while_retry_is_starting(monkeypatch):
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    failed = {
        "id": "failed",
        "status": "failed",
        "scope": "owner/repo#2",
        "current_item": "owner/repo#2",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": "boom",
        "automerge": False,
    }
    replacement = {**failed, "id": "replacement", "status": "running", "error": None}
    session.autodispatch_sessions = MagicMock(return_value=[failed])
    fetch_started = threading.Event()
    finish_fetch = threading.Event()

    def retry_autodispatch(session_id):
        def blocked_sessions():
            # The snapshot fetch blocks on the session lock while the dashboard
            # is interactive again, the window a second "r" press could hit.
            fetch_started.set()
            finish_fetch.wait(timeout=5)
            return [replacement]

        session.autodispatch_sessions = MagicMock(side_effect=blocked_sessions)
        return replacement

    session.retry_autodispatch = MagicMock(side_effect=retry_autodispatch)
    app = WorkdashApp(session=session)
    # Keep the 1s poll from refreshing progress behind the retry's own refresh.
    monkeypatch.setattr(app.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)

    async def run():
        async with app.run_test() as pilot:
            await pilot.press("shift+tab", "r")
            await wait_for_ui(lambda: fetch_started.is_set())
            # The busy screen is gone and the failed row is still selected: a second
            # press must stay the Refresh key, not replace the just-started session.
            await pilot.press("r")
            session.retry_autodispatch.assert_called_once()
            assert app.query_one("#status-footer", Static).render().plain == "Refresh skipped."
            finish_fetch.set()
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "Failed:" not in progress.render().plain)

    asyncio.run(run())


def test_progress_retry_start_failure_notifies_and_offers_retry_again(monkeypatch):
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    failed = {
        "id": "failed",
        "status": "failed",
        "scope": "owner/repo#2",
        "current_item": "owner/repo#2",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": "boom",
        "automerge": False,
    }
    session.autodispatch_sessions = MagicMock(return_value=[failed])
    session.retry_autodispatch = MagicMock(side_effect=RuntimeError("server unreachable"))
    app = WorkdashApp(session=session)
    notifications = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs.get("severity")))
    # Keep the 1s poll from refreshing progress behind the retry's own refresh.
    monkeypatch.setattr(app.autodispatch_panel, "_poll_autodispatch_progress", lambda: None)

    async def run():
        async with app.run_test() as pilot:
            await pilot.press("shift+tab", "r")
            await wait_for_ui(lambda: len(notifications) == 1)
            assert notifications[0] == ("Retry failed: server unreachable", "error")
            # The failed start clears the in-flight guard, so r retries again.
            await pilot.press("r")
            await wait_for_ui(lambda: len(notifications) == 2)
            assert session.retry_autodispatch.call_count == 2

    asyncio.run(run())


def test_progress_selects_and_stops_a_blocked_session():
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[
            WorkItem(
                kind=WorkItemKind.TRACKED_ISSUE,
                item_type=WorkItemType.ISSUE,
                repo="owner/repo",
                number=1,
                title="Selected item",
                created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
                updated_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
                url="https://example.com/issues/1",
            )
        ],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    entry = {
        "id": "first",
        "status": "running",
        "scope": "owner/repo#1",
        "current_item": "owner/repo#1",
        "pane_id": "terminal_1",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": None,
    }
    blocked = {
        **entry,
        "id": "blocked",
        "scope": "owner/repo#2",
        "status": "blocked",
        "pane_id": "terminal_2",
        "error": "The worktree still contains unpublished work.",
    }
    session.autodispatch_sessions = MagicMock(return_value=[entry, blocked])
    session.stop_autodispatch = MagicMock()
    focus = MagicMock()
    app = WorkdashApp(session=session, todo_callback=MagicMock(), focus_callback=focus)

    async def run():
        async with app.run_test() as pilot:
            progress = app.query_one("#autodispatch-progress", Static)
            assert all(not row.startswith(">") for row in progress.render().plain.splitlines())
            await pilot.press("shift+tab")
            assert progress.render().plain.splitlines()[0].startswith("> ")
            await pilot.press("down")
            assert progress.render().plain.splitlines()[1].startswith("> ")
            await pilot.press("t")
            assert all(not row.startswith(">") for row in progress.render().plain.splitlines())
            await pilot.press("escape")
            assert progress.render().plain.splitlines()[1].startswith("> ")
            await pilot.press("tab")
            assert app.focused is app.query_one("#work-items")
            assert all(not row.startswith(">") for row in progress.render().plain.splitlines())
            await pilot.press("f", "s")
            focus.assert_not_called()
            session.stop_autodispatch.assert_not_called()
            await pilot.press("shift+tab")
            assert progress.render().plain.splitlines()[1].startswith("> ")
            footer = str(app.query_one("#autodispatch-footer").render())
            assert "(s)top" in footer
            assert "(d)ispatch" not in footer
            await pilot.press("d")
            _assert_no_modal_screens(app)
            assert app.focused is app.query_one("#autodispatch-scroll")
            progress_text = app.query_one("#autodispatch-progress", Static).render().plain
            assert "blocked (s)top" in progress_text
            assert "The worktree still contains unpublished work." in progress_text
            await pilot.press("s")
            session.stop_autodispatch.assert_called_once_with("blocked", dismiss=True)

    asyncio.run(run())


def test_view_menu_offers_view_and_open_for_the_selected_item() -> None:
    work_item = WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=22,
        title="Implement renderer",
        created_at=datetime(2026, 2, 20, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 2, 25, 0, 0, 0, tzinfo=UTC),
        url="https://example.com/pull/22",
    )
    viewed: list[WorkItem] = []
    opened: list[WorkItem] = []
    app = WorkdashApp(
        work_items=[work_item],
        view_callback=viewed.append,
        open_callback=opened.append,
        now_utc=datetime(2026, 2, 26, 0, 0, 0, tzinfo=UTC),
    )

    async def run_smoke() -> None:
        async with app.run_test() as pilot:
            footer = app.query_one("#status-footer", Static)

            await pilot.press("v")
            assert any(isinstance(screen, ViewDialog) for screen in app.screen_stack)
            menu = [str(widget.render()) for widget in app.screen.query(Static)]
            assert "(v) view" in menu and "(o) open" in menu

            await pilot.press("v")
            await _wait_for_footer(footer, "Opened viewer for pr owner/repo#22.", pilot)
            assert viewed == [work_item]
            _assert_no_modal_screens(app)

            await _choose_open(pilot)
            await _wait_for_footer(footer, "Opened pr owner/repo#22.", pilot)
            assert opened == [work_item]

            await pilot.press("v")
            await pilot.press("escape")
            _assert_no_modal_screens(app)
            assert viewed == [work_item] and opened == [work_item]

            # "o" alone no longer opens anything.
            await pilot.press("o")
            _assert_no_modal_screens(app)
            assert opened == [work_item]

            await pilot.press("q")

    asyncio.run(run_smoke())


@pytest.mark.parametrize(
    ("item_index", "preparation_fails", "message"),
    [
        (0, False, "Opened diff for issue owner/repo#11."),
        (1, False, "Opened diff for pr owner/other#22."),
        (0, True, "Worktree setup failed: worktree failed"),
    ],
    ids=["issue", "pull-request", "preparation-failure"],
)
def test_edit_menu_diff_uses_the_selected_worktree(
    item_index, preparation_fails, message, tmp_path, monkeypatch
):
    items = _search_work_items()[:2]
    item = items[item_index]
    comparison_ref = "origin/release" if item.item_type == WorkItemType.PR else None
    prepare = MagicMock(return_value=(str(tmp_path), comparison_ref))
    if preparation_fails:
        prepare.side_effect = RuntimeError("worktree failed")
    launch = MagicMock()
    monkeypatch.setattr(tui_module, "launch_branchdiff_context", launch)
    app = WorkdashApp(
        work_items=items,
        worktree_callback=prepare,
        edit_choices=WorkdashConfig().tui_edit_choices(),
    )

    async def run():
        async with app.run_test() as pilot:
            # Items start sorted by most recent update, so the issue is the second row.
            if item_index == 0:
                await pilot.press("down")
            await pilot.press("e", "1")
            await _wait_for_footer(app.query_one("#status-footer", Static), message, pilot)
            prepare.assert_called_once_with(item)
            if preparation_fails:
                launch.assert_not_called()
            else:
                launch.assert_called_once_with(str(tmp_path), item, comparison_ref=comparison_ref)
            _assert_no_modal_screens(app)

    asyncio.run(run())


def test_progress_arrows_reach_empty_sessions_on_short_screen():
    session = MagicMock()
    session.config = _DEFAULT_TUI_CONFIG
    session.work_items = []
    session.suggestion_markers = {}
    session.busy_message.return_value = None
    session.take_completed_autodispatch_items.return_value = []
    session.autodispatch_sessions.return_value = [
        {"id": f"failed{n}", "status": "failed", "error": "error", "scope": f"owner/repo#{n}"}
        for n in range(3)
    ] + [
        {"id": str(n), "status": "finished", "iteration": 1, "scope": f"owner/repo#{n}"}
        for n in range(3)
    ]
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test(size=(60, 8)) as pilot:
            await pilot.press("shift+tab", *(["down"] * 5))
            scroll = app.query_one("#autodispatch-scroll")
            rows = app.query_one("#autodispatch-progress", Static).render().plain.splitlines()
            assert rows[5].startswith("> ") and "owner/repo#2" in rows[5]
            assert scroll.scroll_y > 0
            await pilot.press("up")
            rows = app.query_one("#autodispatch-progress", Static).render().plain.splitlines()
            assert rows[4].startswith("> ")

    asyncio.run(run())


@pytest.mark.parametrize("busy_dialog", [False, True])
def test_busy_poll_after_dashboard_shutdown(busy_dialog: bool) -> None:
    session = _dashboard_session()
    app = WorkdashApp(session=session)

    async def run() -> None:
        async with app.run_test():
            if busy_dialog:
                with session._blocking("Checking ready work..."):
                    await app._sync_busy_screen()
                assert isinstance(app.screen, BusyScreen)
        assert not app.screen_stack
        await app._sync_busy_screen()

    asyncio.run(run())


def test_autodispatch_poll_finishing_after_dashboard_shutdown(monkeypatch) -> None:
    session = _dashboard_session()
    app = WorkdashApp(session=session)
    started = threading.Event()
    release = threading.Event()

    def sessions():
        started.set()
        release.wait(5)
        return []

    async def run() -> None:
        async with app.run_test():
            monkeypatch.setattr(session, "autodispatch_sessions", sessions)
            poll = asyncio.create_task(app.autodispatch_panel._poll_autodispatch_progress())
            assert await asyncio.to_thread(started.wait, 5)
        release.set()
        await poll

    asyncio.run(run())


def test_dashboard_reports_dispatch_failure_after_refresh() -> None:
    session = _dashboard_session()
    refreshing, release_refresh = threading.Event(), threading.Event()
    items = _search_work_items()[:1]
    failure = "GitHub lookup for 'owner/repo' failed: GitHub unavailable"

    def load_items():
        refreshing.set()
        assert release_refresh.wait(5)
        return items, {}

    def find_ready_work(**_kwargs):
        assert refreshing.wait(5)
        raise RuntimeError("GitHub unavailable")

    session.backend.load_items.side_effect = load_items
    session.backend.github_client.find_ready_work.side_effect = find_ready_work
    app = WorkdashApp(session=session, refresh_callback=lambda: session.list_items(refresh=True))

    async def run() -> None:
        async with app.run_test(size=(100, 24)) as pilot:
            loop = asyncio.get_running_loop()
            completed = asyncio.Event()
            callback = session.autodispatch_completed_callback

            def dispatch_completed(completion):
                callback(completion)
                # Let the panel process any queued completion while refresh is still held.
                loop.call_soon_threadsafe(app.autodispatch_panel.call_later, completed.set)

            session.autodispatch_completed_callback = dispatch_completed
            session.start_autodispatch(scope="owner/repo", agent="claude")
            press = asyncio.create_task(pilot.press("r"))
            try:
                await _wait_for_busy_message("Refreshing work items...", pilot)
                await asyncio.wait_for(completed.wait(), 3)
            finally:
                refreshing.set()
                release_refresh.set()
                await press
                session.stop_autodispatch_sessions()
            _assert_no_modal_screens(app)
            assert _listed_titles(app) == [items[0].title]
            footer = app.query_one("#status-footer", Static)
            assert footer.render().plain.startswith(f"Dispatch failed: {failure}")

    asyncio.run(run())


def test_dashboard_keeps_its_own_progress_dialog_while_the_session_is_idle() -> None:
    session = _dashboard_session()
    release = threading.Event()

    def refresh() -> list[WorkItem]:
        release.wait(5)
        return []

    app = WorkdashApp(session=session, refresh_callback=refresh)

    async def run() -> None:
        async with app.run_test() as pilot:
            press = asyncio.create_task(pilot.press("r"))
            await asyncio.sleep(0.1)
            assert isinstance(app.screen, BusyScreen)
            # Let several busy-screen polls run while the action still blocks.
            await asyncio.sleep(0.6)
            message = app.screen.query_one("#busy-message", Static).render().plain
            assert message == "Refreshing work items..."
            release.set()
            await press
            _assert_no_modal_screens(app)

    asyncio.run(run())


@pytest.mark.parametrize("status", ["failed", "finished"])
def test_narrow_progress_prioritizes_terminal_outcome_over_automerge(status):
    session = MagicMock()
    session.config = _DEFAULT_TUI_CONFIG
    session.work_items = []
    session.suggestion_markers = {}
    session.busy_message.return_value = None
    session.take_completed_autodispatch_items.return_value = []
    session.autodispatch_sessions.return_value = [
        {
            "id": "s",
            "status": status,
            "iteration": 1,
            "scope": "owner/repo",
            "error": "network error",
            "automerge": True,
        }
    ]
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test(size=(36, 10)) as pilot:
            row = app.query_one("#autodispatch-progress", Static).render().plain
            if status == "failed":
                assert row.startswith("  Failed: network error")
            else:
                assert row.startswith("  No work available to dispatch")
            await pilot.resize_terminal(100, 10)
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "[automerge]" in progress.render().plain)
            row = progress.render().plain
            assert row.index("[automerge]") > row.index("owner/repo")

    asyncio.run(run())


def test_busy_dialog_and_row_highlight_render_from_the_polled_snapshot() -> None:
    """The dashboard never reads the session's autodispatch state on the event loop."""

    session = _dashboard_session()
    session.work_items = _search_work_items()
    entry = {
        "id": "s",
        "status": "running",
        "scope": "owner/other#22",
        "current_item": "owner/other#22",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": None,
    }
    reader_threads: list[threading.Thread] = []

    def autodispatch_sessions() -> list[dict[str, object]]:
        reader_threads.append(threading.current_thread())
        return [entry]

    # The snapshot reads the autoclose supervisor, which shares the session lock.
    session.autodispatch_sessions = autodispatch_sessions
    app = WorkdashApp(session=session)

    async def run() -> None:
        async with app.run_test() as pilot:
            # Mounting seeds the cache once; everything after it reads that cache.
            reader_threads.clear()
            await wait_for_ui(lambda: bool(reader_threads))
            footer = app.query_one("#command-footer", Static)
            # Row 1 is the dispatched pull request; the work table never offers (m)erge.
            await pilot.press("down")
            assert "(d)ispatch" in footer.render().plain
            assert "(m)erge" not in footer.render().plain
            await app.push_screen(BusyScreen(message="Checking ready work..."))
            await pilot.pause(0.4)
            await app.pop_screen()
            assert "(d)ispatch" in footer.render().plain
            assert "(m)erge" not in footer.render().plain
            await pilot.press("up")
            assert "(d)ispatch" in footer.render().plain
            await pilot.press("down")
            assert "(m)erge" not in footer.render().plain

    asyncio.run(run())
    # Only the thread the poll runs in may read the session; the event loop never does.
    assert reader_threads
    assert all(thread is not threading.main_thread() for thread in reader_threads)


def test_dashboard_dialog_names_the_operation_that_took_over() -> None:
    session = _dashboard_session()
    app = WorkdashApp(session=session)

    async def run() -> None:
        async with app.run_test() as pilot:
            with session._blocking("Checking ready work..."):
                await _wait_for_busy_message("Checking ready work...", pilot)
                with session._blocking("Starting autodispatch..."):
                    for _ in range(20):
                        await pilot.pause()
                        message = app.screen.query_one("#busy-message", Static).render().plain
                        if message == "Starting autodispatch...":
                            break
                    assert message == "Starting autodispatch..."
            await _wait_for_no_dialog(app, pilot)
            _assert_no_modal_screens(app)

    asyncio.run(run())


def _control_post(session, operation, payload):
    # Consume the WSGI response on the request thread, where TurboGears stores its context.
    response = Request.blank(
        f"/api/v0/{operation}",
        environ={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Workdash": version("workdash")},
        method="POST",
        content_type="application/json",
        body=json.dumps(payload).encode(),
    ).get_response(make_control_app(session))
    return response.status_int, response.json


@pytest.mark.parametrize(
    ("operation", "message", "lookup_fails"),
    [
        ("ready", "Checking ready work...", False),
        ("analyze", "Analyzing owner/repo#ISSUE-11...", False),
        ("autodispatch", "Starting autodispatch...", False),
        ("ready", "Checking ready work...", True),
    ],
    ids=["readiness", "analysis", "autodispatch-start", "readiness-failure"],
)
def test_control_operation_shows_and_clears_its_dashboard_dialog(
    operation, message, lookup_fails, tmp_path, monkeypatch
):
    session = _dashboard_session()
    session.work_items = _search_work_items()[:1]
    item_id = format_work_item_id(session.work_items[0])
    monkeypatch.setattr(session, "_live_panes", lambda: [])
    entered, release = threading.Event(), threading.Event()
    analysis = tmp_path / "analysis.md"
    analysis.write_text("# Analysis\n")

    def hold_lookup(**_kwargs):
        entered.set()
        assert release.wait(10), "test never released the GitHub lookup"
        if lookup_fails:
            raise RuntimeError("GitHub is unreachable")
        return ScopedReadyWork([])

    def hold_analysis(*_args, **_kwargs):
        entered.set()
        assert release.wait(10), "test never released analysis"
        return str(analysis)

    session.backend.github_client.find_ready_work.side_effect = hold_lookup
    session.backend.analyze_item.side_effect = hold_analysis
    payload = {
        "ready": {"scope": "owner/repo"},
        "analyze": {"target": item_id, "agent": "claude"},
        "autodispatch": {"scope": item_id, "agent": "claude"},
    }[operation]
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test() as pilot:
            response_task = asyncio.create_task(
                asyncio.to_thread(_control_post, session, operation, payload)
            )
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                await _wait_for_busy_message(message, pilot)
            finally:
                release.set()
                status, body = await response_task
            await _wait_for_no_dialog(app, pilot)
            _assert_no_modal_screens(app)
            assert session.busy_message() is None
            if lookup_fails:
                assert status == 502
                assert body["ok"] is False
                assert body["error"]["code"] == "github_error"
                assert "GitHub is unreachable" in body["error"]["message"]
            else:
                assert status == 200
                assert body["ok"] is True

    try:
        asyncio.run(run())
    finally:
        session.stop_autodispatch_sessions()


def test_dashboard_ignores_search_key_until_blocking_dialog_clears():
    session = _dashboard_session()
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test() as pilot:
            with session._blocking("Checking ready work..."):
                await _wait_for_busy_message("Checking ready work...", pilot)
                await pilot.press("/")
                assert isinstance(app.screen, BusyScreen)
                assert not any(isinstance(screen, SearchDialog) for screen in app.screen_stack)
            await _wait_for_no_dialog(app, pilot)
            await pilot.press("/")
            assert isinstance(app.screen, SearchDialog)

    asyncio.run(run())


def test_search_keeps_receiving_keys_during_a_blocking_operation():
    session = _dashboard_session()
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test() as pilot:
            await pilot.press("/")
            search = app.screen
            assert isinstance(search, SearchDialog)
            with session._blocking("Checking ready work..."):
                await app._sync_busy_screen()
                await pilot.press("s", "e", "a")
                assert search.query_one(Input).value == "sea"
                assert app.screen is search
                assert not any(isinstance(screen, BusyScreen) for screen in app.screen_stack)

    asyncio.run(run())


def test_external_autodispatch_start_is_acknowledged_before_background_work(tmp_path, monkeypatch):
    session = _dashboard_session()
    session.config = replace(session.config, workdir=tmp_path)
    item = _search_work_items()[0]
    session.work_items = [item]
    item_id = format_work_item_id(item)
    entered, release = threading.Event(), threading.Event()

    def first_lookup(**_kwargs):
        entered.set()
        assert release.wait(10), "test never released the initial readiness check"
        return ScopedReadyWork([ReadyWork(item)])

    session.backend.github_client.find_ready_work.side_effect = first_lookup
    monkeypatch.setattr(
        launcher_module.zellij, "list_workdash_panes", lambda _: [{"id": 1, "title": "code_wt"}]
    )
    monkeypatch.setattr(
        session,
        "code",
        lambda **kwargs: {
            "status": "launched",
            "item_id": item_id,
            "pane_id": "terminal_1",
            "session": "workdash",
            "launch_reason": "implement",
        },
    )
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test() as pilot:
            response_task = asyncio.create_task(
                asyncio.to_thread(
                    _control_post, session, "autodispatch", {"scope": item_id, "agent": "claude"}
                )
            )
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                await _wait_for_busy_message("Starting autodispatch...", pilot)
                status, body = await asyncio.wait_for(asyncio.shield(response_task), timeout=3)
                assert status == 200
                started = body["result"]
                assert started["id"]
                assert started["scope"] == item_id
                assert session.busy_message() == "Starting autodispatch..."
            finally:
                release.set()
                await response_task
            footer = app.query_one("#status-footer", Static)
            progress = app.query_one("#autodispatch-progress", Static)
            for _ in range(30):
                if "developing" in progress.render().plain:
                    break
                await pilot.pause(0.1)
            assert "developing" in progress.render().plain
            assert footer.render().plain == f"Started autodispatch for {item_id}: {started['id']}."
            await _wait_for_no_dialog(app, pilot)
            _assert_no_modal_screens(app)

    try:
        asyncio.run(run())
    finally:
        session.stop_autodispatch_sessions()


def test_autodispatch_dispatch_iterations_leave_the_dashboard_interactive(monkeypatch) -> None:
    session = _dashboard_session()
    monkeypatch.setattr(session, "prepare_autodispatch", lambda _scope: None)
    dispatching, release = threading.Event(), threading.Event()

    def find_ready_work(**_kwargs):
        from workdash.work_state import ScopedReadyWork

        dispatching.set()
        release.wait(5)
        return ScopedReadyWork([])

    session.backend.github_client.find_ready_work.side_effect = find_ready_work
    monkeypatch.setattr(launcher_module, "zellij", MagicMock(list_workdash_panes=lambda _: []))
    app = WorkdashApp(session=session)

    async def run() -> None:
        async with app.run_test() as pilot:
            started = session.start_autodispatch(scope="owner/repo", agent="claude")
            try:
                assert await asyncio.to_thread(dispatching.wait, 5)
                await pilot.pause(0.6)
                assert not isinstance(app.screen, BusyScreen)
                await pilot.press("/")
                assert isinstance(app.screen, SearchDialog)
            finally:
                release.set()
                session.stop_autodispatch(started["id"])

    asyncio.run(run())


def test_a_dispatch_started_from_the_dashboard_shows_one_blocking_dialog(monkeypatch) -> None:
    session = _dashboard_session()
    session.work_items = _search_work_items()[:1]
    release = threading.Event()

    def start(_item, *, agent, automerge) -> dict[str, object]:
        # The session reports the operation the dashboard's own dialog names.
        with session._blocking("Starting autodispatch..."):
            release.wait(5)
        return _started_session("session-1", "owner/repo#ISSUE-11")

    monkeypatch.setattr(session, "start_autodispatch_for_item", start)
    app = WorkdashApp(session=session)

    async def run() -> None:
        async with app.run_test() as pilot:
            await pilot.press("d")
            await pilot.press("1")
            press = asyncio.create_task(pilot.press("n"))
            await _wait_for_busy_message("Starting autodispatch...", pilot)
            # Let several busy-screen polls run while the session reports the operation.
            await asyncio.sleep(0.6)
            dialogs = [screen for screen in app.screen_stack if isinstance(screen, BusyScreen)]
            assert len(dialogs) == 1
            message = dialogs[0].query_one("#busy-message", Static).render().plain
            assert message == "Starting autodispatch..."
            release.set()
            await press
            await _wait_for_no_dialog(app, pilot)
            _assert_no_modal_screens(app)

    asyncio.run(run())


def test_dismissed_failed_session_stays_gone_in_new_dashboard():
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )
    session.start_autodispatch(scope="owner/repo")
    entry = next(iter(session._autodispatch.values()))
    entry.thread.join(timeout=3)
    assert entry.status == "failed"

    async def run():
        app = WorkdashApp(session=session)
        async with app.run_test() as pilot:
            assert app.query_one("#autodispatch-scroll").display
            await pilot.press("shift+tab", "s")
            assert not app.query_one("#autodispatch-scroll").display
        app = WorkdashApp(session=session)
        async with app.run_test():
            assert not app.query_one("#autodispatch-scroll").display

    asyncio.run(run())


def test_progress_stops_selected_running_session_and_rejects_failed_merge():
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    running = {
        "id": "running",
        "status": "running",
        "scope": "owner/repo#1",
        "current_item": "owner/repo#1",
        "selected_group": None,
        "stage": "developing",
        "launch_reason": None,
        "iteration": 1,
        "elapsed_seconds": 0,
        "error": None,
    }
    failed = {**running, "id": "failed", "status": "failed", "error": "failed"}
    session.autodispatch_sessions = MagicMock(return_value=[running, failed])
    session.stop_autodispatch = MagicMock()
    session.toggle_automerge = MagicMock(side_effect=RuntimeError("no longer running"))
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test() as pilot:
            await pilot.press("shift+tab", "s")
            session.stop_autodispatch.assert_called_once_with("running", dismiss=True)
            await pilot.press("m")
            session.toggle_automerge.assert_called_once_with("failed")
            assert "no longer running" in app.query_one("#status-footer", Static).render().plain
            await pilot.press("s")
            session.stop_autodispatch.assert_called_with("failed", dismiss=True)
            assert not app.query_one("#autodispatch-scroll").display
            assert app.focused is app.query_one("#work-items")
            assert app.query_one("#command-footer").display

    asyncio.run(run())


def test_sync_reconciles_rows_and_keeps_selection_by_identity() -> None:
    items = _cursor_anchor_work_items()
    app = WorkdashApp(work_items=items, now_utc=_SEARCH_NOW_UTC)

    async def run() -> None:
        async with app.run_test():
            table = app.query_one("#work-items", DataTable)
            table.move_cursor(row=2)
            selected = app._selected_item()
            updated = replace(selected, title="Updated parser", updated_at=_SEARCH_NOW_UTC)
            added = replace(items[0], number=999, title="New parser")
            app._set_items(
                [updated, added], {(updated.item_type, updated.repo, updated.number): "*"}
            )
            assert table.row_count == 2
            assert app._selected_item() == updated
            assert str(table.get_row_at(0)[2]) == "* Updated parser"
            assert str(table.get_row_at(1)[2]) == "New parser"
            table.move_cursor(row=1)
            assert app._selected_item() == added
            app._set_items([updated], {})
            assert table.row_count == 1
            assert table.cursor_row == 0
            assert app._selected_item() == updated

    asyncio.run(run())


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("target_at_top", [False, True])
def test_including_work_scrolls_selected_item_into_view(duplicate, target_at_top) -> None:
    now = datetime(2026, 2, 26, tzinfo=UTC)
    items = [
        WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=n,
            title=f"Issue {n}",
            created_at=now,
            updated_at=now,
            url=f"https://github.com/owner/repo/issues/{n}",
        )
        for n in range(1, 41)
    ]
    if target_at_top:
        items[0] = replace(items[0], updated_at=now + timedelta(seconds=1))
    target = items[0] if target_at_top else items[-1]
    result = (
        IncludeResult(duplicate_identity=(target.item_type, target.repo, target.number))
        if duplicate
        else IncludeResult(fetched_item=target)
    )
    app = WorkdashApp(
        work_items=items if duplicate else [item for item in items if item is not target],
        include_callback=lambda *_: result,
        now_utc=now,
    )

    async def run() -> None:
        async with app.run_test(size=(80, 12)) as pilot:
            table = app.query_one("#work-items", DataTable)
            if target_at_top:
                table.move_cursor(row=table.row_count - 1)
                await pilot.pause()
            await app._perform_include(target.url)
            await pilot.pause()
            assert app._selected_item() is target
            for _ in range(100):
                row_y = table._get_row_region(table.cursor_row).y - table.scroll_y
                if table.header_height <= row_y < table.size.height:
                    break
                await asyncio.sleep(0.01)
            assert table.header_height <= row_y < table.size.height

    asyncio.run(run())


def test_standalone_unpublished_blocker_in_progress():
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.autoclose.blocked_panes = MagicMock(return_value=[])
    session.stop_autodispatch = MagicMock()
    focus = MagicMock()
    app = WorkdashApp(session=session, focus_callback=focus)

    async def run():
        async with app.run_test() as pilot:
            session.autoclose.blocked_panes.return_value = [
                {
                    "pane_id": "terminal_21",
                    "item": "owner/repo#42",
                    "error": "The worktree still contains unpublished work.",
                }
            ]
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "terminal_21" in progress.render().plain)
            assert "unpublished work" in progress.render().plain
            await pilot.press("shift+tab")
            footer = app.query_one("#autodispatch-footer", Static).render().plain
            assert "(f)ocus" in footer
            assert "(s)top" not in footer
            assert "(m)erge" not in footer
            await pilot.press("f")
            focus.assert_called_once_with("terminal_21")
            await pilot.press("s")
            session.stop_autodispatch.assert_not_called()

    asyncio.run(run())


def test_existing_dashboard_clears_standalone_blocker_after_cleanup(manual_autodispatch_poll):
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.autoclose.blocked_panes = MagicMock(
        return_value=[
            {"pane_id": "terminal_21", "item": "owner/repo#42", "error": "unpublished work"}
        ]
    )
    app = WorkdashApp(session=session)

    poll = manual_autodispatch_poll(app)

    async def run():
        async with app.run_test() as pilot:
            progress = app.query_one("#autodispatch-progress", Static)
            await poll()
            await pilot.pause()
            assert "terminal_21" in progress.render().plain
            session.autoclose.blocked_panes.return_value = []
            scroll = app.query_one("#autodispatch-scroll")
            await poll()
            await pilot.pause()
            assert not scroll.display
            assert "terminal_21" not in progress.render().plain

    asyncio.run(run())


def test_progress_does_not_duplicate_managed_blocker_with_standalone_blocker():
    session = WorkdashSession(
        config=_DEFAULT_TUI_CONFIG,
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.autodispatch_sessions = MagicMock(
        return_value=[
            {
                "id": "managed",
                "status": "blocked",
                "scope": "owner/repo#42",
                "current_item": "owner/repo#42",
                "selected_group": None,
                "stage": "developing",
                "launch_reason": None,
                "iteration": 1,
                "elapsed_seconds": 0,
                "error": "unpublished work",
                "pane_id": "terminal_21",
            }
        ]
    )
    session.autoclose.blocked_panes = MagicMock(
        return_value=[
            {"pane_id": "terminal_21", "item": "owner/repo#42", "error": "unpublished work"},
            {"pane_id": "terminal_22", "item": "owner/repo#43", "error": "unpublished work"},
        ]
    )
    app = WorkdashApp(session=session)

    async def run():
        async with app.run_test():
            progress = app.query_one("#autodispatch-progress", Static)
            await wait_for_ui(lambda: "terminal_22" in progress.render().plain)
            rows = progress.render().plain
            assert len(rows.splitlines()) == 2
            assert rows.count("repo#42") == 1

    asyncio.run(run())
