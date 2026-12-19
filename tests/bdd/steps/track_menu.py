"""Step definitions for the track-menu feature file.

Covers the (t)rack sub-menu grouping include, todo, and the pin action, plus
the pin's persistence in the config file. Only the external GitHub boundary
is faked; the app and backend run for real.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pytest_bdd import given, then, when
from textual.widgets import DataTable, Static

from workdash.backend import WorkdashBackend
from workdash.config import AgentConfig, WorkdashConfig, load_pins, save_pins
from workdash.github_client import GitHubClient
from workdash.included_items import IncludedItemsStore
from workdash.models import WorkItemKind, WorkItemType, pin_key
from workdash.tui.app import TrackDialog

from .common import NOW_UTC, make_work_item, run_app

_PINNED_PR_URL = "https://github.com/owner/other/pull/111"


@pytest.fixture
def pin_backend(tmp_path: Path) -> WorkdashBackend:
    config = WorkdashConfig(
        github_username="testuser",
        agents={"pi": AgentConfig(launch="pi")},
        repositories=("owner/repo",),
        workdir=str(tmp_path / "wrk"),
        todo_repository="testuser/todos",
    )
    return WorkdashBackend(
        cache_root=tmp_path / "cache",
        github_client=GitHubClient(),
        analysis_cache=MagicMock(),
        analyzer=MagicMock(),
        config=config,
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
        config_path=tmp_path / "config.json",
    )


def _config_path(pin_backend: WorkdashBackend) -> Path:
    return pin_backend.config_path


def _table_rows(app) -> list[list[str]]:
    table = app.query_one("#work-items", DataTable)
    return [[str(cell) for cell in table.get_row_at(index)] for index in range(table.row_count)]


# --------------------------------------------------------------------------
# F-TRACK-MENU
# --------------------------------------------------------------------------


@when('the user opens the track menu with "t"')
def _open_track_menu(work_items, scenario_state):
    async def interactions(app, pilot):
        await pilot.press("t")
        scenario_state["track_menu_open"] = isinstance(app.screen, TrackDialog)
        scenario_state["track_menu_lines"] = [
            widget.render().plain for widget in app.screen.query(Static)
        ]

    run_app(work_items=work_items, interactions=interactions)


@then("the track menu offers include, todo, and pin for the selected item")
def _track_menu_contents(scenario_state):
    assert scenario_state["track_menu_open"]
    lines = scenario_state["track_menu_lines"]
    assert "(i) include" in lines
    assert "(w) todo" in lines
    assert "(p) pin" in lines


@given("the dashboard lists an older issue below a recently updated pull request")
def _older_issue_below_new_pr(work_items):
    work_items.extend(
        [
            make_work_item(
                item_type=WorkItemType.PR,
                kind=WorkItemKind.TRACKED_PR,
                number=22,
                title="Recently updated pull request",
                created_at=NOW_UTC - timedelta(days=20),
                updated_at=NOW_UTC,
            ),
            make_work_item(
                number=11,
                title="Older issue",
                created_at=NOW_UTC - timedelta(days=10),
                updated_at=NOW_UTC - timedelta(days=10),
            ),
        ]
    )


@when('the user selects the older issue, opens the track menu with "t", and pins with "p"')
def _pin_selected_issue(work_items, scenario_state, pin_backend):
    async def interactions(app, pilot):
        table = app.query_one("#work-items", DataTable)
        assert str(table.get_row_at(1)[2]).endswith("Older issue")
        await pilot.press("down")
        await pilot.press("t")
        assert isinstance(app.screen, TrackDialog)
        await pilot.press("p")
        footer = app.query_one("#status-footer", Static)
        for _ in range(100):
            if footer.render().plain.startswith(("Pinned ", "Unpinned ")):
                break
            await pilot.pause(0.01)
        else:
            raise AssertionError(footer.render().plain)
        scenario_state["footer"] = footer.render().plain
        scenario_state["rows"] = _table_rows(app)

    run_app(
        work_items=work_items,
        pin_callback=pin_backend.toggle_pin,
        interactions=interactions,
    )


@then("the issue is the first row with a dot before its title")
def _issue_pinned_on_top(scenario_state):
    assert scenario_state["rows"][0][2].startswith("• ")
    assert "Older issue" in scenario_state["rows"][0][2]


@then("the dashboard reports that the issue is pinned")
def _pin_reported(scenario_state):
    assert scenario_state["footer"] == "Pinned issue owner/repo#11."


@then("the stored pins contain the issue")
def _pin_stored(scenario_state, pin_backend, work_items):
    issue = next(item for item in work_items if item.title == "Older issue")
    assert pin_key(issue) in load_pins(_config_path(pin_backend))


@given("the dashboard lists a pinned issue at the top of the work list")
def _pinned_issue_on_top(work_items, pin_backend):
    issue = make_work_item(
        number=11,
        title="Pinned issue",
        created_at=NOW_UTC - timedelta(days=10),
        updated_at=NOW_UTC - timedelta(days=10),
    )
    issue.pinned = True
    work_items.extend(
        [
            make_work_item(
                item_type=WorkItemType.PR,
                kind=WorkItemKind.TRACKED_PR,
                number=22,
                title="Recently updated pull request",
                created_at=NOW_UTC - timedelta(days=20),
                updated_at=NOW_UTC,
            ),
            issue,
        ]
    )
    save_pins([pin_key(issue)], _config_path(pin_backend))
    return issue


@when('the user opens the track menu with "t" and unpins with "p"')
def _unpin_selected_issue(work_items, scenario_state, pin_backend):
    async def interactions(app, pilot):
        table = app.query_one("#work-items", DataTable)
        assert str(table.get_row_at(0)[2]).startswith("• ")
        await pilot.press("t")
        assert isinstance(app.screen, TrackDialog)
        await pilot.press("p")
        footer = app.query_one("#status-footer", Static)
        for _ in range(100):
            if footer.render().plain.startswith(("Pinned ", "Unpinned ")):
                break
            await pilot.pause(0.01)
        else:
            raise AssertionError(footer.render().plain)
        scenario_state["footer"] = footer.render().plain
        scenario_state["rows"] = _table_rows(app)

    run_app(
        work_items=work_items,
        pin_callback=pin_backend.toggle_pin,
        interactions=interactions,
    )


@then("the issue loses its dot and returns to its place by update date")
def _issue_unpinned(scenario_state):
    assert scenario_state["footer"] == "Unpinned issue owner/repo#11."
    titles = [row[2] for row in scenario_state["rows"]]
    assert titles[0].endswith("Recently updated pull request")
    assert titles[1].endswith("Pinned issue") and not titles[1].startswith("• ")


@then("the stored pins no longer contain the issue")
def _pin_removed(scenario_state, pin_backend, work_items):
    issue = next(item for item in work_items if item.title == "Pinned issue")
    assert pin_key(issue) not in load_pins(_config_path(pin_backend))


@given("the dashboard lists an included pull request pinned in the stored pins")
def _included_pr_pinned(scenario_state, pin_backend, monkeypatch):
    backend = pin_backend
    pr = make_work_item(
        item_type=WorkItemType.PR,
        kind=WorkItemKind.TRACKED_PR,
        repo="owner/other",
        number=111,
        title="Off-dashboard pull request",
        url=_PINNED_PR_URL,
        updated_at=NOW_UTC,
    )
    monkeypatch.setattr(
        GitHubClient, "list_open_authored_prs", lambda self, login, progress_callback=None: []
    )
    monkeypatch.setattr(
        GitHubClient, "list_open_assigned_issues", lambda self, login, progress_callback=None: []
    )
    monkeypatch.setattr(
        GitHubClient, "list_recent_tracked_items", lambda self, scope, progress_callback=None: []
    )
    monkeypatch.setattr(
        GitHubClient, "list_open_todo_issues", lambda self, repo, progress_callback=None: []
    )
    monkeypatch.setattr(
        GitHubClient,
        "list_actionable_review_prs",
        lambda self, login, items, discovered_cap_reached=None, progress_callback=None: ([], set()),
    )
    monkeypatch.setattr(
        GitHubClient, "fetch_linked_issues", lambda self, prs, progress_callback=None: {}
    )
    monkeypatch.setattr(
        GitHubClient,
        "fetch_item_by_url",
        lambda self, parsed, username, progress_callback=None: pr,
    )
    assert backend.include_item_by_url(_PINNED_PR_URL, set()).fetched_item is not None
    save_pins([pin_key(pr)], _config_path(backend))
    items, markers = backend.load_items()
    assert any(item.number == 111 for item in items)
    scenario_state["items"] = items
    scenario_state["markers"] = markers
    scenario_state["pr"] = pr


@given("the pull request has since closed on GitHub")
def _included_pr_closed(scenario_state, monkeypatch):
    monkeypatch.setattr(
        GitHubClient,
        "fetch_item_by_url",
        lambda self, parsed, username, progress_callback=None: None,
    )


@when('the user presses "r" and the refreshed list no longer contains the pull request')
def _refresh_without_pinned_pr(scenario_state, pin_backend):
    backend = pin_backend

    async def interactions(app, pilot):
        table = app.query_one("#work-items", DataTable)
        assert any("111" in str(table.get_row_at(i)[0]) for i in range(table.row_count))
        await pilot.press("r")
        footer = app.query_one("#status-footer", Static)
        for _ in range(100):
            if footer.render().plain.startswith("Refreshed "):
                break
            await pilot.pause(0.01)
        else:
            raise AssertionError(footer.render().plain)
        scenario_state["rows"] = _table_rows(app)

    run_app(
        work_items=scenario_state["items"],
        suggestion_markers=scenario_state["markers"],
        refresh_callback=backend.load_items,
        pin_callback=backend.toggle_pin,
        interactions=interactions,
    )


@then("the pull request is no longer listed")
def _pinned_pr_gone(scenario_state):
    assert not any("111" in row[0] for row in scenario_state["rows"])


@then("the stored pins no longer contain the pull request")
def _pin_removed_for_pr(scenario_state, pin_backend):
    assert pin_key(scenario_state["pr"]) not in load_pins(_config_path(pin_backend))
