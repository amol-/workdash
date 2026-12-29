import base64
import json
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from importlib.metadata import version
from pathlib import Path
from textwrap import dedent
from threading import Barrier, Event, Lock, Thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, call

import pytest
from webob import Request

import workdash.control.client as client_module
import workdash.control.httpserver.app as app_module
import workdash.control.session as control_module
import workdash.git as git_module
import workdash.launcher as launcher_module
import workdash.repo_worktree as repo_worktree
from conftest import stub_session_dispatch
from gh_todo_fake import fake_gh_todo_run
from gh_work_state_fake import (
    AFTER_PUSH,
    BEFORE_PUSH,
    HEAD_SHA,
    OLD_HEAD_SHA,
    check_run,
    comment,
    failure,
    install_fake_github,
    review,
    thread,
    todo_body,
)
from pane_launch_fake import install_pane_launch
from workdash import analysis_cache as cache_module
from workdash.analysis_cache import AnalysisCache
from workdash.backend import IncludeResult, WorkdashBackend
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.client import probe_dashboard_session
from workdash.control.httpserver.app import make_control_app
from workdash.control.session import (
    WorkdashControlError,
    WorkdashSession,
    format_work_item_id,
)
from workdash.editors import EditorConfig
from workdash.git import GitHelper
from workdash.github_client import GitHubClient
from workdash.included_items import IncludedItemsStore
from workdash.models import WorkItem, WorkItemKind, WorkItemType, accepted_worktree_numbers
from workdash.prompt_templates import render_prompt
from workdash.work_instruction import work_prompt_fields
from worktree_fake import install_worktree_fake
from zellij_pane_launch import mark_pane_started, pane_launch


def _local_control_request(path, **kwargs):
    return Request.blank(
        path,
        environ={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Workdash": version("workdash")},
        **kwargs,
    )


def _work_item(
    *, number: int, title: str, item_type: WorkItemType = WorkItemType.ISSUE
) -> WorkItem:
    created_at = datetime(2026, 2, number, tzinfo=UTC)
    return WorkItem(
        kind=WorkItemKind.TRACKED_PR
        if item_type == WorkItemType.PR
        else WorkItemKind.TRACKED_ISSUE,
        item_type=item_type,
        repo="owner/repo",
        number=number,
        title=title,
        created_at=created_at,
        updated_at=created_at,
        url=f"https://example.com/{number}",
    )


def test_list_api_reads_cached_items_and_refreshes_shared_state() -> None:
    initial_item = replace(_work_item(number=1, title="Initial"), analysis="Cached analysis")
    refreshed_item = _work_item(number=2, title="Refreshed", item_type=WorkItemType.PR)
    authored_pr = replace(
        _work_item(number=3, title="Authored PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
    )
    review_pr = replace(
        _work_item(number=4, title="Requested review", item_type=WorkItemType.PR),
        kind=WorkItemKind.REVIEW_REQUESTED_PR,
    )
    marker = {(WorkItemType.PR, "owner/repo", 2): "*"}
    backend = MagicMock()
    backend.load_items.return_value = [refreshed_item], marker
    repainted_item_ids: list[list[str]] = []
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[initial_item, authored_pr, review_pr],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
        items_changed_callback=lambda: repainted_item_ids.append(
            [format_work_item_id(item) for item in session.work_items]
        ),
    )
    app = make_control_app(session)

    def list_items(*, refresh: bool):
        response = _local_control_request(
            "/api/v0/list",
            method="POST",
            content_type="application/json",
            body=json.dumps({"refresh": refresh}).encode(),
        ).get_response(app)
        assert response.status_int == 200
        return response.json["result"]["items"]

    assert list_items(refresh=False) == [
        {
            "id": "owner/repo#REVIEW-4",
            "type": "pr",
            "display_type": "REVIEW",
            "kind": "review_requested_pr",
            "repo": "owner/repo",
            "number": 4,
            "title": "Requested review",
            "url": "https://example.com/4",
            "created_at": "2026-02-04T00:00:00+00:00",
            "updated_at": "2026-02-04T00:00:00+00:00",
            "suggested": False,
            "analysis_available": False,
            "analysis_url": None,
        },
        {
            "id": "owner/repo#PR-3",
            "type": "pr",
            "display_type": "PR",
            "kind": "authored_pr",
            "repo": "owner/repo",
            "number": 3,
            "title": "Authored PR",
            "url": "https://example.com/3",
            "created_at": "2026-02-03T00:00:00+00:00",
            "updated_at": "2026-02-03T00:00:00+00:00",
            "suggested": False,
            "analysis_available": False,
            "analysis_url": None,
        },
        {
            "id": "owner/repo#ISSUE-1",
            "type": "issue",
            "display_type": "ISSUE",
            "kind": "tracked_issue",
            "repo": "owner/repo",
            "number": 1,
            "title": "Initial",
            "url": "https://example.com/1",
            "created_at": "2026-02-01T00:00:00+00:00",
            "updated_at": "2026-02-01T00:00:00+00:00",
            "suggested": False,
            "analysis_available": True,
            "analysis_url": "http://127.0.0.1:18765/api/items/owner/repo%23ISSUE-1/analysis",
        },
    ]
    backend.load_items.assert_not_called()
    assert repainted_item_ids == []

    result = list_items(refresh=True)

    assert [(item["id"], item["display_type"], item["suggested"]) for item in result] == [
        ("owner/repo#CHECK-2", "CHECK", True)
    ]
    assert result[0]["analysis_available"] is False
    assert result[0]["analysis_url"] is None
    assert session.suggestion_markers == marker
    assert repainted_item_ids == [["owner/repo#CHECK-2"]]
    assert list_items(refresh=False) == result
    backend.load_items.assert_called_once()


def test_autodispatch_refresh_updates_issue_and_linked_pr() -> None:
    issue = _work_item(number=1, title="Old issue")
    pr = replace(
        _work_item(number=2, title="Linked PR", item_type=WorkItemType.PR),
        closing_issue_numbers=(1,),
    )
    backend = MagicMock()
    backend.github_client.fetch_item.side_effect = lambda repo, number, **kwargs: replace(
        issue if number == 1 else pr, title="Updated issue" if number == 1 else "Updated PR"
    )
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[pr, issue],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    session.refresh_autodispatch_item("owner/repo#ISSUE-1")

    assert [item.title for item in session.work_items] == ["Updated PR", "Updated issue"]
    assert {call.args[:2] for call in backend.github_client.fetch_item.call_args_list} == {
        ("owner/repo", 1),
        ("owner/repo", 2),
    }


@pytest.mark.parametrize("target", ["new/repo", None])
def test_autodispatch_refresh_uses_changed_todo_target(target, monkeypatch) -> None:
    item = replace(_work_item(number=1, title="Todo"), repo="owner/todos", todo_target="old/repo")
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(item, todo_target=target)
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="owner/todos"),
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    ensure = MagicMock(return_value=Path("/worktree"))
    monkeypatch.setattr(control_module, "ensure_worktree", ensure)
    monkeypatch.setattr(
        control_module,
        "launch_terminal_context",
        MagicMock(
            return_value=SimpleNamespace(
                session=None, cwd="/worktree", pane_title="term", pane_id=1
            )
        ),
    )

    session.refresh_autodispatch_item("old/repo#ISSUE-WT1")

    expected_id = "new/repo#ISSUE-WT1" if target else "owner/todos#ISSUE-1"
    assert session.list_items()["items"][0]["id"] == expected_id
    assert session.terminal(target=expected_id)["item_id"] == expected_id
    assert ensure.call_args.args[1].todo_target == target


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (WorkItemKind.AUTHORED_PR, "✓✓PR 2"),
        (WorkItemKind.REVIEW_REQUESTED_PR, "  RV 2"),
        (WorkItemKind.TRACKED_PR, "  VR 2"),
    ],
)
def test_autodispatch_refresh_keeps_status_symbols_for_authored_prs_only(kind, expected) -> None:
    from workdash.tui.app import _type_column

    pr = replace(
        _work_item(number=2, title="Linked PR", item_type=WorkItemType.PR),
        kind=kind,
        closing_issue_numbers=(1,),
    )
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(
        pr, ci_state="SUCCESS", review_decision="APPROVED", title="Updated"
    )
    backend.github_client.fetch_linked_issues_for_pull_request.return_value = [("owner/repo", 1)]
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[pr],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    session.refresh_autodispatch_item("owner/repo#ISSUE-1")

    assert pr.title == "Updated"
    assert _type_column(pr, bold=False).plain == expected


def test_autodispatch_refresh_clears_stale_analysis() -> None:
    item = _work_item(number=1, title="Old")
    item.analysis = "old analysis"
    item.analyzed_at = item.updated_at
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(item)
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    session.refresh_autodispatch_item("owner/repo#ISSUE-1")
    assert session.work_items[0].analysis == "old analysis"
    assert session.work_items[0].analyzed_at == item.updated_at

    backend.github_client.fetch_item.return_value = replace(
        item, title="New", updated_at=_work_item(number=2, title="").updated_at
    )
    session.refresh_autodispatch_item("owner/repo#ISSUE-1")

    assert session.work_items[0].analysis is None
    assert session.work_items[0].analyzed_at is None
    assert not session.list_items()["items"][0]["analysis_available"]


def test_analysis_survives_metadata_refresh_after_item_resolution(tmp_path, monkeypatch) -> None:
    item = _work_item(number=1, title="Old")
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(item, title="Updated")
    path = tmp_path / "analysis.md"
    path.write_text("Analysis", encoding="utf-8")

    def analyze(requested_item, *, tool, **kwargs):
        if tool == "cached":
            return None
        requested_item.analysis = "Analysis"
        return str(path)

    backend.analyze_item.side_effect = analyze
    monkeypatch.setattr(
        control_module, "analysis_worktree", lambda *args, **kwargs: nullcontext(tmp_path)
    )
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(analyze="pi")}),
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 18765),
    )
    require_item = session.require_item

    def resolve_then_refresh(target):
        resolved = require_item(target)
        session.refresh_autodispatch_item(target)
        return resolved

    monkeypatch.setattr(session, "require_item", resolve_then_refresh)
    session.analyze(target="owner/repo#ISSUE-1")

    assert session.work_items[0].title == "Updated"
    assert session.work_items[0].analysis == "Analysis"
    assert session.list_items()["items"][0]["analysis_available"]


def test_autodispatch_refresh_finds_cross_repository_linked_pr() -> None:
    pr = _work_item(number=2, title="Old", item_type=WorkItemType.PR)
    pr.linked_issues = (("other/repo", 1),)
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(pr, title="New")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[pr],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    session.refresh_autodispatch_item("OTHER/repo#ISSUE-1")

    assert session.work_items[0].title == "New"
    assert backend.github_client.fetch_item.call_args.args[:2] == ("owner/repo", 2)


def test_autodispatch_refresh_updates_pr_links() -> None:
    pr = replace(
        _work_item(number=2, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
        linked_issues=(("owner/repo", 1),),
        closing_issue_numbers=(1,),
    )
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = replace(pr)
    backend.github_client.fetch_linked_issues_for_pull_request.return_value = [
        ("owner/repo", 3),
        ("other/repo", 4),
    ]
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[pr],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    session.refresh_autodispatch_item("owner/repo#ISSUE-1")
    assert pr.linked_issues == (("owner/repo", 3), ("other/repo", 4))
    assert pr.closing_issue_numbers == (3,)
    assert accepted_worktree_numbers(pr) == (3, 2)
    assert session.refresh_autodispatch_item("owner/repo#ISSUE-1") == ([], None)
    backend.github_client.fetch_linked_issues_for_pull_request.return_value = []
    assert session.refresh_autodispatch_item("other/repo#ISSUE-4") == ([pr], None)
    assert pr.linked_issues == ()
    assert pr.closing_issue_numbers == ()
    assert accepted_worktree_numbers(pr) == (2,)


def test_analysis_lookup_does_not_block_dashboard_and_uses_current_item(tmp_path, monkeypatch):
    item = _work_item(number=1, title="Fetched")
    current = replace(item, title="Dashboard")
    entered, release = Event(), Event()
    backend = MagicMock()

    def fetch(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return item

    backend.github_client.fetch_item.side_effect = fetch
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(analyze="pi")}),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    path = tmp_path / "analysis.md"
    path.write_text("Analysis")

    def analyze(requested_item, **kwargs):
        requested_item.analysis = "Analysis"
        return str(path)

    monkeypatch.setattr(session, "_analyze_item", analyze)
    with ThreadPoolExecutor(max_workers=2) as pool:
        analysis = pool.submit(session.analyze, target="owner/repo#ISSUE-1")
        try:
            assert entered.wait(5)
            listing = pool.submit(session.list_items)
            assert listing.result(timeout=1)["items"] == []
            with session._lock:
                session.work_items.append(current)
        finally:
            release.set()
        analysis.result(timeout=5)
    assert current.analysis == "Analysis"
    assert item.analysis != "Analysis"


def test_autodispatch_refresh_retries_after_concurrent_full_refresh() -> None:
    item = _work_item(number=1, title="Old")
    backend = MagicMock()
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    backend.load_items.return_value = ([replace(item, title="Full refresh")], {})

    def fetch(*args, **kwargs):
        if backend.github_client.fetch_item.call_count == 1:
            session.list_items(refresh=True)
            return replace(item, title="Stale fetch")
        return replace(item, title="After completion")

    backend.github_client.fetch_item.side_effect = fetch
    session.refresh_autodispatch_item("owner/repo#ISSUE-1")

    assert session.list_items()["items"][0]["title"] == "After completion"
    assert backend.github_client.fetch_item.call_count == 2


def test_session_list_payload_keeps_copy_paste_id_plain_and_display_type_included() -> None:
    included_item = _work_item(number=2, title="Included", item_type=WorkItemType.PR)
    included_item.included = True

    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=object(),  # type: ignore[arg-type]
        work_items=[included_item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    result = session.list_items()

    assert result["items"][0]["id"] == "owner/repo#CHECK-2"
    assert result["items"][0]["display_type"] == "CHECK+"


def test_session_include_notifies_items_changed_callback() -> None:
    initial_item = _work_item(number=1, title="Initial")
    included_item = _work_item(number=2, title="Included", item_type=WorkItemType.PR)
    included_item.included = True
    repainted_item_ids: list[list[str]] = []

    class FakeBackend:
        def include_item_by_url(self, url, existing_identities):
            assert url == "https://github.com/owner/repo/pull/2"
            assert existing_identities == {(WorkItemType.ISSUE, "owner/repo", 1)}
            return IncludeResult(fetched_item=included_item)

    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=FakeBackend(),  # type: ignore[arg-type]
        work_items=[initial_item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
        items_changed_callback=lambda: repainted_item_ids.append(
            [format_work_item_id(item) for item in session.work_items]
        ),
    )

    result = session.include_item_by_url("https://github.com/owner/repo/pull/2")

    assert result.fetched_item is included_item
    assert [format_work_item_id(item) for item in session.work_items] == [
        "owner/repo#ISSUE-1",
        "owner/repo#CHECK-2",
    ]
    assert repainted_item_ids == [["owner/repo#ISSUE-1", "owner/repo#CHECK-2"]]


def test_agent_panes_map_an_authored_pr_to_the_worktree_of_the_issue_it_closes(
    tmp_path, monkeypatch
) -> None:
    # The agent works in the checkout opened from the linked issue, so the pane
    # must still be reported against the pull request that owns that work.
    worktree = tmp_path / "owner_repo_41830"
    worktree.mkdir()
    item = WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=42149,
        title="Implement the issue",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
        url="https://example.com/42149",
        closing_issue_numbers=(41830,),
    )

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"{Path(kwargs['cwd']).resolve()}\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        control_module.launcher.zellij,
        "load_zellij_panes",
        lambda _session: [
            {
                "id": 1,
                "title": "code_owner_repo_41830",
                "pane_cwd": str(worktree),
                "pane_command": "pi",
                "tab_id": 7,
                "tab_name": "work",
                "state": "Running",
                "exited": False,
            }
        ],
    )

    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=MagicMock(),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )

    assert [pane["item"] for pane in session.info()["panes"]] == ["owner/repo#PR-42149"]


@pytest.mark.parametrize("body", [None, "  Context\n\nMore details\n  "])
def test_todo_notifies_the_live_tui_after_capturing(body, monkeypatch) -> None:
    """A captured todo must reach a running TUI without waiting for the next refresh."""

    initial_item = _work_item(number=1, title="Initial")
    todo_item = _work_item(number=10, title="Fix the flaky test")
    todo_item.repo = "testuser/todos"
    todo_item.todo_target = "owner/repo"
    create_todo = MagicMock(return_value=todo_item)

    repainted_item_ids: list[list[str]] = []

    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=SimpleNamespace(github_client=SimpleNamespace(create_todo=create_todo)),
        work_items=[initial_item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
        items_changed_callback=lambda: repainted_item_ids.append(
            [format_work_item_id(item) for item in session.work_items]
        ),
    )

    result = session.todo(text="  Fix the flaky test  ", target="owner/repo", body=body)

    create_todo.assert_called_once_with(
        todo_repository="testuser/todos", text="Fix the flaky test", target="owner/repo", body=body
    )
    assert result["item_id"] == "owner/repo#ISSUE-WT10"
    assert repainted_item_ids == [["owner/repo#ISSUE-1", "owner/repo#ISSUE-WT10"]]


@pytest.mark.parametrize(
    ("text", "target", "message"),
    [
        ("   ", None, "The todo text is required."),
        ("Fix the flaky test", "not-a-repo", "must be a GitHub owner/repo or a supported git URL"),
    ],
)
def test_todo_session_rejects_invalid_input_before_contacting_github(text, target, message):
    github = MagicMock(spec=GitHubClient)
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=github),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    with pytest.raises(WorkdashControlError, match=message):
        session.todo(text=text, target=target)

    assert github.mock_calls == []
    assert session.work_items == []


@pytest.mark.parametrize(
    ("fields", "expected_status", "message"),
    [
        ({}, 200, None),
        ({"body": None}, 200, None),
        ({"body": "  Details\n\n  "}, 200, None),
        ({"body": ""}, 400, "Optional field 'body' must be a non-empty string."),
        ({"body": 123}, 400, "Optional field 'body' must be a non-empty string."),
        ({"body": ["details"]}, 400, "Optional field 'body' must be a non-empty string."),
        pytest.param({"target": "owner/repo"}, 200, None, id="github-target"),
        pytest.param(
            {"target": "https://gitlab.com/owner/repo.git"}, 200, None, id="gitlab-target"
        ),
        pytest.param(
            {"target": "https://codeberg.org/owner/repo.git"}, 200, None, id="codeberg-target"
        ),
        pytest.param(
            {
                "target": "owner/repo",
                "body": (
                    "  Detailed context\n\n" * 16
                    + '```json\n{"workdash_todo_version": 1, "target": "wrong/repository"}\n```\n  '
                ),
            },
            200,
            None,
            id="long-details",
        ),
        pytest.param(
            {"target": "not-a-repo"},
            400,
            "must be a GitHub owner/repo or a supported git URL",
            id="invalid-target",
        ),
    ],
)
def test_todo_api_validates_input_and_captures_the_issue(
    fields, expected_status, message, monkeypatch
):
    recorded: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", fake_gh_todo_run(recorded))
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    request = _local_control_request(
        "/api/v0/todo",
        method="POST",
        content_type="application/json",
        body=json.dumps({"text": "Short title", **fields}).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == expected_status
    payload = response.json
    if expected_status == 400:
        assert payload["ok"] is False
        assert payload["error"]["code"] == "bad_request"
        assert message in payload["error"]["message"]
        assert recorded == []
        assert session.work_items == []
        return

    command = recorded[-1]
    assert command[:3] == ["gh", "issue", "create"]
    assert command[command.index("--repo") + 1] == "testuser/todos"
    assert command[command.index("--title") + 1] == "Short title"
    target = fields.get("target")
    metadata = {"workdash_todo_version": 1}
    if target is not None:
        metadata["target"] = target
    expected_body = f"```json\n{json.dumps(metadata, indent=2)}\n```\n"
    if fields.get("body") is not None:
        expected_body += "\n" + fields["body"]
    assert command[command.index("--body") + 1] == expected_body
    item_id = "owner/repo#ISSUE-WT110" if target else "testuser/todos#ISSUE-110"
    assert payload == {
        "ok": True,
        "result": {
            "item_id": item_id,
            "todo_repository": "testuser/todos",
            "target": target,
            "number": 110,
            "url": "https://github.com/testuser/todos/issues/110",
        },
    }
    [entry] = session.list_items()["items"]
    assert entry["id"] == item_id
    assert entry["repo"] == ("owner/repo" if target else "testuser/todos")


def test_capture_and_refresh_use_todo_metadata_over_conflicting_body_details(tmp_path, monkeypatch):
    from gh_todo_fake import TODO_ISSUE_NUMBER, TODO_ISSUE_URL, TODO_REPOSITORY

    config = WorkdashConfig(
        github_username="testuser", todo_repository=TODO_REPOSITORY, workdir=str(tmp_path)
    )
    backend = WorkdashBackend(config=config, cache_root=tmp_path / "cache")
    github = backend.github_client
    for method in (
        "list_open_authored_prs",
        "list_open_assigned_issues",
        "list_recent_tracked_items",
    ):
        monkeypatch.setattr(github, method, lambda *args, **kwargs: [])
    monkeypatch.setattr(github, "list_actionable_review_prs", lambda *a, **kw: ([], set()))
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    title = "Fix the flaky test"
    conflicting_metadata = todo_body("wrong/repository")
    details = f"Research for wrong/repository.\n\n{conflicting_metadata}"
    commands = []
    capture = fake_gh_todo_run(commands)

    def run(cmd, **kwargs):
        if cmd[:3] != ["gh", "api", "graphql"]:
            return capture(cmd, **kwargs)
        create = commands[-1]
        assert create[:3] == ["gh", "issue", "create"]
        body = create[create.index("--body") + 1]
        assert conflicting_metadata in body
        node = {
            "id": "I110",
            "number": TODO_ISSUE_NUMBER,
            "title": title,
            "url": TODO_ISSUE_URL,
            "createdAt": "2026-04-01T00:00:00Z",
            "updatedAt": "2026-04-02T00:00:00Z",
            "subIssuesSummary": {"total": 0},
            "body": body,
        }
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "data": {"repository": {"issues": {"nodes": [node]}}},
                }
            ),
        )

    monkeypatch.setattr(subprocess, "run", run)
    checkout = str(tmp_path / "owner_repo_todo_110")
    prepare = MagicMock(return_value=checkout)
    launch = MagicMock(
        return_value=SimpleNamespace(
            session=None, cwd=checkout, pane_title="Todo", pane_id="terminal_23"
        )
    )
    monkeypatch.setattr(control_module, "ensure_worktree", prepare)
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)
    result = session.todo(text=title, target="owner/repo", body=details)
    assert result["item_id"] == "owner/repo#ISSUE-WT110"
    [captured] = session.work_items
    assert captured.todo_target == "owner/repo"
    assert session.terminal(target=result["item_id"])["cwd"] == checkout
    assert prepare.call_args.args[1] is captured

    [entry] = session.list_items(refresh=True)["items"]

    [refreshed] = session.work_items
    assert refreshed is not captured
    assert (entry["repo"], entry["id"], refreshed.todo_target) == (
        "owner/repo",
        "owner/repo#ISSUE-WT110",
        "owner/repo",
    )
    assert session.terminal(target=entry["id"])["cwd"] == checkout
    assert prepare.call_args.args[1] is refreshed


def _ready_session(tmp_path, *, repositories: tuple[str, ...] = ()) -> WorkdashSession:
    """A session resolving explicit targets through the real GitHub client."""

    backend = MagicMock(github_client=GitHubClient())
    backend.analysis_cache.load_analysis.return_value = None
    backend.analysis_cache.load_analysis_date.return_value = None
    return WorkdashSession(
        config=WorkdashConfig(
            github_username="testuser",
            repositories=repositories,
            todo_repository="testuser/todos",
            workdir=str(tmp_path),
        ),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )


def _post_ready(session: WorkdashSession, payload: dict[str, object]):
    request = _local_control_request(
        "/api/v0/ready",
        method="POST",
        content_type="application/json",
        body=json.dumps(payload).encode(),
    )
    response = request.get_response(make_control_app(session))
    return response.status_int, json.loads(response.text)


def test_ready_api_reports_ready_work(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("testuser/todos#3")
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _session: [])

    status, body = _post_ready(_ready_session(tmp_path), {"scope": "todo"})

    assert status == 200
    assert body["result"]["scope"] == "todo"
    assert [item["id"] for item in body["result"]["items"]] == ["testuser/todos#ISSUE-3"]


@pytest.mark.parametrize(
    ("payload", "status", "code"),
    [
        ({}, 400, "bad_request"),
        ({"scope": "https://github.com/owner/repo/pull/5"}, 400, "unsupported_item_type"),
        ({"scope": "owner/repo#404"}, 404, "unknown_item"),
        ({"scope": "owner/repo#PR-51"}, 400, "unsupported_item_type"),
        ({"scope": "not a scope"}, 400, "invalid_target"),
        ({"scope": "owner/down"}, 502, "github_error"),
    ],
)
def test_ready_api_reports_a_scope_error(payload, status, code, monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    if code == "github_error":
        github.failures["ReadyRepositoryIssues"] = failure("GraphQL: Something went wrong")
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _session: [])

    status_code, body = _post_ready(_ready_session(tmp_path), payload)

    assert (status_code, body["error"]["code"]) == (status, code)
    assert body["ok"] is False
    if status < 500:
        assert "ReadyRepositoryIssues" not in github.operations


@pytest.fixture
def ready_session(monkeypatch, tmp_path):
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _session: [])
    return _ready_session(tmp_path, repositories=("owner/repo", "team/*"))


def test_ready_reports_work_outside_the_dashboard_without_side_effects(monkeypatch, ready_session):
    github = install_fake_github(monkeypatch)
    for number in (1, 2, 3):
        github.add_issue(f"owner/repo#{number}", state="CLOSED" if number == 3 else "OPEN")
    dashboard_item = replace(_work_item(number=9, title="Other work"), repo="elsewhere/dashboard")
    ready_session.work_items[:] = [dashboard_item]
    launch = MagicMock()
    terminal = MagicMock()
    prepare = MagicMock()
    monkeypatch.setattr(control_module.agent_execution.executor, "launch", launch)
    monkeypatch.setattr(control_module, "launch_terminal_context", terminal)
    monkeypatch.setattr(control_module, "ensure_worktree", prepare)

    items = ready_session.ready(scope="owner/repo")["items"]

    assert [(item["id"], item["action"]) for item in items] == [
        ("owner/repo#ISSUE-1", "implement"),
        ("owner/repo#ISSUE-2", "implement"),
    ]
    assert all(item["number"] != 3 for item in items)
    assert ready_session.work_items == [dashboard_item]
    launch.assert_not_called()
    terminal.assert_not_called()
    prepare.assert_not_called()


def test_ready_todo_lists_targeted_and_ordinary_todos(monkeypatch, ready_session):
    github = install_fake_github(monkeypatch)
    github.add_issue("testuser/todos#7", body=todo_body("owner/other"))
    github.add_issue("testuser/todos#8", body=todo_body(None))

    assert [
        (item["id"], item["action"]) for item in ready_session.ready(scope="todo")["items"]
    ] == [("owner/other#ISSUE-WT7", "implement"), ("testuser/todos#ISSUE-8", "implement")]
    assert [item["id"] for item in ready_session.ready(scope="owner/other#ISSUE-WT7")["items"]] == [
        "owner/other#ISSUE-WT7"
    ]


def test_ready_any_expands_selectors_and_lists_linked_targeted_todo_once(
    monkeypatch, ready_session
):
    github = install_fake_github(monkeypatch)
    github.owners["team"] = ["team/a", "team/b"]
    ready_session.config = replace(
        ready_session.config, repositories=("owner/repo", "team/a", "team/*", "testuser/todos")
    )
    for repo in ("owner/repo", "team/a", "team/b"):
        github.add_issue(f"{repo}#1")
    github.add_issue("testuser/todos#9", body=todo_body("owner/repo"))
    github.add_pull_request(
        "owner/repo#30",
        closes=("testuser/todos#9",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )

    todo, *other = ready_session.ready(scope="any")["items"]

    assert (todo["id"], todo["action"], todo["pr_id"]) == (
        "owner/repo#ISSUE-WT9",
        "fix_ci",
        "owner/repo#PR-30",
    )
    assert [item["id"] for item in other] == [
        "owner/repo#ISSUE-1",
        "team/a#ISSUE-1",
        "team/b#ISSUE-1",
    ]


@pytest.mark.parametrize(
    "replacement_check, expected_ids",
    [
        pytest.param(check_run("tests", None, status="IN_PROGRESS"), [], id="pending"),
        pytest.param(check_run("tests", "FAILURE"), ["owner/repo#ISSUE-42"], id="failing"),
    ],
)
def test_ready_result_carries_current_head_failure_details(
    monkeypatch, ready_session, replacement_check, expected_ids
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    pr = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#42",),
        head=OLD_HEAD_SHA,
        checks={OLD_HEAD_SHA: [check_run("tests", "FAILURE")]},
    )

    [item] = ready_session.ready(scope="owner/repo")["items"]

    assert (item["id"], item["action"], item["reasons"]) == (
        "owner/repo#ISSUE-42",
        "fix_ci",
        ["fix_ci"],
    )
    assert item["pr_id"] == "owner/repo#PR-51"
    assert item["issue_url"] == "https://github.com/owner/repo/issues/42"
    assert (item["ci_status"], item["failing_checks"], item["pr_head_sha"]) == (
        "failing",
        ["tests"],
        OLD_HEAD_SHA,
    )

    pr.update(head=HEAD_SHA, pushed_at="2026-03-10T00:00:00Z")
    pr["checks"][HEAD_SHA] = [replacement_check]
    assert [item["id"] for item in ready_session.ready(scope="owner/repo")["items"]] == expected_ids


def test_ready_reports_actionable_feedback_references(monkeypatch, ready_session):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    verdict = review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)
    inline = comment("another-reviewer", created=AFTER_PUSH)
    github.add_pull_request(
        "owner/repo#51", closes=("owner/repo#42",), reviews=[verdict], threads=[thread(inline)]
    )

    [item] = ready_session.ready(scope="owner/repo")["items"]

    assert (item["id"], item["pr_id"]) == ("owner/repo#ISSUE-42", "owner/repo#PR-51")
    assert (item["action"], item["reasons"]) == ("address_review", ["address_review"])
    assert sorted((ref["kind"], ref["author"], ref["url"]) for ref in item["feedback"]) == [
        ("changes_requested", "reviewer", verdict["url"]),
        ("review_thread", "another-reviewer", inline["url"]),
    ]


def test_ready_lists_one_issue_with_all_reasons_in_priority_order(monkeypatch, ready_session):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#42",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
        mergeable="CONFLICTING",
        threads=[thread(comment("reviewer", created=AFTER_PUSH))],
    )

    status, body = _post_ready(ready_session, {"scope": "owner/repo"})

    assert status == 200
    [item] = body["result"]["items"]
    assert (item["id"], item["action"], item["reasons"]) == (
        "owner/repo#ISSUE-42",
        "address_review",
        ["address_review", "fix_merge_conflicts", "fix_ci"],
    )


def test_ready_respects_a_rerequested_review_but_keeps_unresolved_threads(
    monkeypatch, ready_session
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    pr = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#42",),
        reviews=[
            review(
                "reviewer",
                "CHANGES_REQUESTED",
                created=BEFORE_PUSH,
                commit=OLD_HEAD_SHA,
                body="Please rework this.",
            )
        ],
    )
    expected = [("owner/repo#ISSUE-42", "address_review", ["address_review"])]

    assert [
        (i["id"], i["action"], i["reasons"])
        for i in ready_session.ready(scope="owner/repo")["items"]
    ] == expected
    pr["review_requests"].append("reviewer")
    assert ready_session.ready(scope="owner/repo")["items"] == []
    pr["threads"].append(thread(comment("reviewer", created=AFTER_PUSH)))
    assert [
        (i["id"], i["action"], i["reasons"])
        for i in ready_session.ready(scope="owner/repo")["items"]
    ] == expected


def test_ready_reports_conflicts_against_the_current_base(monkeypatch, ready_session):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    pr = github.add_pull_request("owner/repo#51", closes=("owner/repo#42",), base_sha="base1")

    assert ready_session.ready(scope="owner/repo")["items"] == []

    pr.update(base_sha="base2", mergeable="CONFLICTING")
    [item] = ready_session.ready(scope="owner/repo")["items"]

    assert (item["id"], item["action"], item["mergeability"]) == (
        "owner/repo#ISSUE-42",
        "fix_merge_conflicts",
        "conflicting",
    )
    assert (item["base_ref"], item["base_head_sha"], item["pr_head_sha"]) == (
        "main",
        "base2",
        HEAD_SHA,
    )


@pytest.mark.parametrize(
    "required, ci_status",
    [
        pytest.param([], "no_checks", id="no-checks-required"),
        pytest.param(["build"], "unknown", id="absent-required-check"),
        pytest.param("unreadable", "unknown", id="unreadable-ruleset"),
    ],
)
def test_ready_projects_ci_status_when_review_needs_work(
    monkeypatch, ready_session, required, ci_status
):
    github = install_fake_github(monkeypatch)
    github.ruleset_checks["owner/repo", "main"] = required
    github.add_issue("owner/repo#42")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#42",),
        checks={},
        threads=[thread(comment("reviewer", created=AFTER_PUSH))],
    )

    status, body = _post_ready(ready_session, {"scope": "owner/repo"})

    assert status == 200
    [item] = body["result"]["items"]
    assert (item["id"], item["action"]) == ("owner/repo#ISSUE-42", "address_review")
    assert (item["ci_status"], item["failing_checks"]) == (ci_status, [])


def test_ready_ignores_terminal_panes_but_filters_agent_claims(
    monkeypatch, ready_session, tmp_path
):
    github = install_fake_github(monkeypatch)
    for number in (42, 43, 44):
        github.add_issue(f"owner/repo#{number}")
    for number, links in [(51, ("owner/repo#42",)), (52, ())]:
        github.add_pull_request(
            f"owner/repo#{number}",
            closes=links,
            author="someone-else",
            checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
        )
    ready_session.git = MagicMock()
    ready_session.git.worktree_proves_item.return_value = True
    panes = []
    for number, kind in [(42, "code"), (43, "terminal"), (44, "code"), (52, "code")]:
        worktree = tmp_path / f"owner_repo_{number}"
        worktree.mkdir()
        panes.append({"id": number, "title": f"{kind}_{worktree.name}", "pane_cwd": str(worktree)})
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _session: panes)

    assert [item["id"] for item in ready_session.ready(scope="owner/repo")["items"]] == [
        "owner/repo#ISSUE-43"
    ]


@pytest.mark.parametrize(
    "state, blocker, check, action",
    [
        pytest.param("OPEN", None, None, "implement", id="open-no-pr"),
        pytest.param("CLOSED", None, None, None, id="closed-no-pr"),
        pytest.param("OPEN", "owner/blockers#1", None, None, id="open-blocker"),
        pytest.param("OPEN", None, check_run("tests", "FAILURE"), "fix_ci", id="open-failing-ci"),
        pytest.param(
            "OPEN", None, check_run("tests", None, status="IN_PROGRESS"), None, id="open-pending-ci"
        ),
        pytest.param("CLOSED", None, check_run("tests", "FAILURE"), None, id="closed-failing-ci"),
    ],
)
def test_ready_exact_leaf_scope_does_not_fall_back_to_the_repository(
    monkeypatch, ready_session, state, blocker, check, action
):
    github = install_fake_github(monkeypatch)
    if blocker is not None:
        github.add_issue(blocker)
        # A pull request of another author keeps the blocker from being workable.
        github.add_pull_request("owner/blockers#9", closes=(blocker,), author="someone-else")
    github.add_issue("owner/repo#42", state=state, blocked_by=(blocker,) if blocker else ())
    github.add_issue("owner/repo#43")
    if check is not None:
        github.add_pull_request(
            "owner/repo#51", closes=("owner/repo#42",), checks={HEAD_SHA: [check]}
        )

    items = ready_session.ready(scope="owner/repo#42")["items"]

    assert [(item["id"], item["action"]) for item in items] == (
        [("owner/repo#ISSUE-42", action)] if action else []
    )


def test_ready_reports_the_blockers_of_an_issue_scope_with_no_ready_work(
    monkeypatch, ready_session
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#2")
    # A pull request of another author keeps the blocker from being workable.
    github.add_pull_request("owner/repo#3", closes=("owner/repo#2",), author="someone-else")
    github.add_issue("owner/repo#1", blocked_by=("owner/repo#2",))

    result = ready_session.ready(scope="owner/repo#1")

    assert result["items"] == []
    assert result["blockers"] == [{"issue": "owner/repo#1", "blocked_by": ["owner/repo#2"]}]


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_ready_scopes_open_descendants_of_an_open_or_closed_parent(
    monkeypatch, ready_session, state
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#99", state=state)
    github.add_issue("owner/repo#101", parent="owner/repo#99")
    github.add_issue("owner/repo#102", parent="owner/repo#99", state="CLOSED")

    assert [item["id"] for item in ready_session.ready(scope="owner/repo#ISSUE-99")["items"]] == [
        "owner/repo#ISSUE-101"
    ]


def test_ready_epic_scope_shows_a_descendant_open_pr_in_its_resume_stage(
    monkeypatch, ready_session
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#99")
    github.add_issue("owner/repo#100", parent="owner/repo#99")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#100",))

    items = ready_session.ready(scope="owner/repo#ISSUE-99")["items"]

    assert [(item["id"], item["action"], item["pr_id"]) for item in items] == [
        ("owner/repo#ISSUE-100", "review", "owner/repo#PR-51")
    ]


def test_ready_url_scopes_only_eligible_descendants_across_repositories(monkeypatch, ready_session):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#99")
    github.add_issue("owner/repo#100", parent="owner/repo#99")
    github.add_issue("owner/repo#101", parent="owner/repo#100")
    github.add_issue("other/lib#7", parent="owner/repo#100")
    github.add_issue("owner/repo#102", parent="owner/repo#99")
    github.add_issue("owner/repo#103", parent="owner/repo#99", state="CLOSED")
    github.add_issue("owner/repo#200")
    failed = {HEAD_SHA: [check_run("tests", "FAILURE")]}
    github.add_pull_request("owner/repo#110", closes=("owner/repo#102",), checks=failed)
    github.add_pull_request("owner/repo#210", checks=failed)

    items = ready_session.ready(scope="https://github.com/owner/repo/issues/99")["items"]

    assert [item["id"] for item in items] == [
        "owner/repo#ISSUE-102",
        "other/lib#ISSUE-7",
        "owner/repo#ISSUE-101",
    ]


def test_ready_cli_formats_the_same_prioritized_issues_in_text_and_json(
    monkeypatch, ready_session, capsys
):
    import workdash.workdash as cli

    github = install_fake_github(monkeypatch)
    for issue, created, pr_created in [
        (1, "2026-01-01", None),
        (2, "2026-01-03", None),
        (60, "2026-02-01", "2026-03-02"),
        (61, "2026-02-02", "2026-03-01"),
    ]:
        ref = f"owner/repo#{issue}"
        github.add_issue(ref, created=f"{created}T00:00:00Z")
        if pr_created is not None:
            github.add_pull_request(
                f"owner/repo#{issue + 100}",
                closes=(ref,),
                created=f"{pr_created}T00:00:00Z",
                checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
            )

    def request(endpoint, payload):
        assert endpoint == "ready"
        return ready_session.ready(**payload)

    monkeypatch.setattr(
        cli, "WorkdashControlClient", lambda _host: SimpleNamespace(request=request)
    )
    args = ["ready", "owner/repo"]
    assert cli.main([*args, "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["items"]
    assert [item["id"] for item in items] == [f"owner/repo#ISSUE-{n}" for n in (61, 60, 1, 2)]

    assert cli.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    for line, item in zip(lines, items, strict=True):
        assert line.split()[:3] == [item["type"].upper(), item["id"], item["action"]]
        assert f"{item['title']} {item['url']}" in line


@pytest.mark.parametrize(
    "outage, status, code, messages",
    [
        ("zellij", 503, "zellij_unavailable", ("Failed to list Zellij panes",)),
        (
            "github",
            502,
            "github_error",
            ("GitHub lookup for 'owner/repo' failed", "HTTP 502"),
        ),
    ],
)
def test_ready_api_reports_outages_instead_of_empty_results(
    monkeypatch, ready_session, outage, status, code, messages
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    if outage == "github":
        github.failures["ReadyRepositoryIssues"] = failure("HTTP 502: Bad Gateway")
    else:

        def unavailable(_session):
            raise RuntimeError("Failed to list Zellij panes for workdash-main: session not found")

        monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", unavailable)

    status_code, body = _post_ready(ready_session, {"scope": "owner/repo"})

    assert (status_code, body["error"]["code"]) == (status, code)
    assert body["ok"] is False
    assert "result" not in body
    assert all(message in body["error"]["message"] for message in messages)


def test_ready_ids_resolve_to_the_same_items_code_acts_on(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    github.add_issue("testuser/todos#7", body=todo_body("owner/other"))
    github.add_pull_request(
        "owner/repo#52",
        author="testuser",
        closes=("owner/repo#42",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _session: [])
    session = _ready_session(tmp_path, repositories=("owner/repo",))

    ready = session.ready(scope="any")["items"]

    assert [item["id"] for item in ready] == ["owner/repo#ISSUE-42", "owner/other#ISSUE-WT7"]
    for item in ready:
        resolved = session.require_item(item["id"])
        assert (format_work_item_id(resolved), resolved.url) == (item["id"], item["url"])


def test_ready_leaves_out_the_pull_request_of_a_targeted_todo_an_agent_works_on(
    monkeypatch, tmp_path
) -> None:
    worktree = tmp_path / "owner_other_todo_7"
    worktree.mkdir()

    def fake_git(cmd, *args, **kwargs):
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{kwargs['cwd']}\n", stderr="")
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/other.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_git)
    github = install_fake_github(monkeypatch)
    github.add_issue("testuser/todos#7", body=todo_body("owner/other"))
    github.add_pull_request(
        "owner/other#51",
        author="testuser",
        closes=("testuser/todos#7",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    panes: list[dict[str, object]] = []
    monkeypatch.setattr(
        control_module.launcher.zellij, "load_zellij_panes", lambda _session: list(panes)
    )
    session = _ready_session(tmp_path)

    assert [item["id"] for item in session.ready(scope="owner/other")["items"]] == [
        "owner/other#ISSUE-WT7"
    ]
    panes.append(
        {
            "id": 1,
            "title": "code_owner_other_todo_7",
            "pane_cwd": str(worktree),
            "pane_command": "pi",
            "exited": False,
        }
    )
    assert session.ready(scope="owner/other")["items"] == []


def test_ready_reports_a_failed_issue_tree_lookup_without_widening_the_scope(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#99")
    github.failures["ReadyIssueTree"] = failure("HTTP 502: Bad Gateway")

    with pytest.raises(WorkdashControlError) as raised:
        _ready_session(tmp_path).ready(scope="owner/repo#99")

    assert (raised.value.code, raised.value.status) == ("github_error", HTTPStatus.BAD_GATEWAY)
    assert "ReadyRepositoryIssues" not in github.operations


@pytest.mark.parametrize("blocked_io", ["gh", "panes", "git"])
def test_ready_io_does_not_block_list_items(monkeypatch, tmp_path, blocked_io) -> None:
    worktree = tmp_path / "owner_repo_1"
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        cwd=worktree,
        check=True,
    )
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    session = _ready_session(tmp_path)
    session.work_items.append(_work_item(number=1, title="Issue"))
    entered, release = Event(), Event()

    def run(command, *args, **kwargs):
        if command[0] == blocked_io:
            entered.set()
            assert release.wait(5)
        return github.run(command, *args, **kwargs)

    def load_panes(_session):
        if blocked_io == "panes":
            entered.set()
            assert release.wait(5)
        return [{"id": 1, "title": "code_owner_repo_1", "pane_cwd": str(worktree)}]

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", load_panes)
    with ThreadPoolExecutor(max_workers=2) as pool:
        ready = pool.submit(session.ready, scope="owner/repo", fail_unconfirmed=True)
        try:
            assert entered.wait(5), f"ready did not reach {blocked_io}"
            listing = pool.submit(session.list_items).result(2)
            assert [item["id"] for item in listing["items"]] == ["owner/repo#ISSUE-1"]
        finally:
            release.set()
        assert ready.result(5)["items"] == []


def test_session_reports_the_operation_blocking_the_dashboard(tmp_path) -> None:
    session = _ready_session(tmp_path)
    assert session.busy_message() is None

    with session._blocking("Checking ready work..."):
        assert session.busy_message() == "Checking ready work..."
        # Operations overlap, so the dialog names the one that started last.
        with session._blocking("Starting autodispatch..."):
            assert session.busy_message() == "Starting autodispatch..."
        assert session.busy_message() == "Checking ready work..."
    assert session.busy_message() is None

    with pytest.raises(RuntimeError):
        with session._blocking("Starting autodispatch..."):
            raise RuntimeError("Could not confirm existing coding pane was closed.")
    assert session.busy_message() is None


def test_busy_message_answers_while_an_operation_holds_the_session_lock(tmp_path) -> None:
    session = _ready_session(tmp_path)
    holding, release = Event(), Event()

    def hold_lock() -> None:
        with session._lock:
            holding.set()
            release.wait(5)

    with session._blocking("Starting autodispatch..."):
        holder = Thread(target=hold_lock)
        holder.start()
        assert holding.wait(5)
        answers: list[str | None] = []
        reader = Thread(target=lambda: answers.append(session.busy_message()))
        reader.start()
        reader.join(1)
        answered_without_the_lock = not reader.is_alive()
        release.set()
        holder.join(5)
        assert answered_without_the_lock
        assert answers == ["Starting autodispatch..."]


def test_session_analyze_returns_cached_analysis_without_configured_agents(
    tmp_path, monkeypatch
) -> None:
    item = _work_item(number=1, title="Cached")
    item.analysis = "# cached analysis"
    cached_path = tmp_path / "cached-analysis.md"
    cached_path.write_text("# cached analysis\n", encoding="utf-8")
    analyze_calls: list[tuple[WorkItem, str]] = []

    class FakeBackend:
        analysis_cache = AnalysisCache(tmp_path)

        def analyze_item(self, requested_item, tool="codex"):
            analyze_calls.append((requested_item, tool))
            if tool == "cached":
                return str(cached_path)
            raise AssertionError(f"Unexpected fresh analysis with {tool}")

    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=FakeBackend(),  # type: ignore[arg-type]
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    monkeypatch.setattr(
        control_module,
        "analysis_worktree",
        MagicMock(side_effect=AssertionError("prepared worktree")),
    )
    monkeypatch.setattr(
        control_module,
        "ensure_worktree",
        MagicMock(side_effect=AssertionError("prepared worktree")),
    )
    result = session.analyze(target="owner/repo#ISSUE-1")

    assert not (tmp_path / "owner_repo_1").exists()
    assert result == {
        "item_id": "owner/repo#ISSUE-1",
        "path": str(cached_path),
        "url": "http://127.0.0.1:18765/api/items/owner/repo%23ISSUE-1/analysis",
        "agent": "cached",
        "cache_used": True,
        "status": "cached",
        "content_type": "text/markdown",
        "file_name": "cached-analysis.md",
        "file_content": base64.b64encode(b"# cached analysis\n").decode("ascii"),
    }
    assert analyze_calls == [(item, "cached")]


@pytest.mark.parametrize(
    ("action", "agent", "code", "message"),
    [
        ("analyze", "ghost", "unknown_agent", "Agent 'ghost' is not configured."),
        ("code", "ghost", "unknown_agent", "Agent 'ghost' is not configured."),
        ("code", "vscode", "unknown_agent", "Agent 'vscode' is not configured."),
        (
            "analyze",
            "pi",
            "unsupported_agent",
            "Agent 'pi' cannot analyze: it has no analyze command.",
        ),
        (
            "code",
            "aider",
            "unsupported_agent",
            "Agent 'aider' cannot code: it has no launch command.",
        ),
    ],
)
def test_session_rejects_agents_that_are_unknown_or_cannot_do_the_action(
    action, agent, code, message
) -> None:
    session = WorkdashSession(
        config=WorkdashConfig(
            agents={"pi": AgentConfig(launch="pi"), "aider": AgentConfig(analyze="aider")}
        ),
        backend=object(),  # type: ignore[arg-type]
        work_items=[_work_item(number=1, title="Issue")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    with pytest.raises(control_module.WorkdashControlError) as error:
        getattr(session, action)(target="owner/repo#ISSUE-1", agent=agent)

    assert (error.value.code, error.value.status, str(error.value)) == (code, 400, message)


def test_session_without_agents_reports_no_agent_for_each_action() -> None:
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=object(),  # type: ignore[arg-type]
        work_items=[_work_item(number=1, title="Issue")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    for action, message in [
        ("analyze", "No analysis agents are configured."),
        ("code", "No coding agents are configured."),
    ]:
        with pytest.raises(control_module.WorkdashControlError) as error:
            getattr(session, action)(target="owner/repo#ISSUE-1")
        assert (error.value.code, error.value.status, str(error.value)) == (
            "no_agent",
            409,
            message,
        )


def _coding_session(
    monkeypatch,
    tmp_path,
    panes,
    *,
    zellij_session="workdash-main",
    primary_address=("127.0.0.1", 18765),
) -> tuple[WorkdashSession, Path, MagicMock, MagicMock]:
    """A session whose item worktree exists, with Zellij reporting ``panes``."""

    worktree = tmp_path / "owner_repo_1"
    worktree.mkdir(exist_ok=True)
    ensure_worktree = MagicMock(return_value=str(worktree))

    def launch(repo, *_args, **_kwargs):
        title = f"code_{Path(repo).name}"
        panes.append({"id": 30, "title": title, "pane_cwd": repo})
        return SimpleNamespace(session=None, pane_id="terminal_30", pane_title=title, cwd=repo)

    launch_agent = MagicMock(side_effect=launch)
    monkeypatch.setattr(
        control_module.launcher.zellij, "load_zellij_panes", lambda _session: list(panes)
    )
    monkeypatch.setattr(
        control_module, "existing_worktree_path", lambda _wd, _item, **kwargs: worktree
    )
    install_worktree_fake(monkeypatch, ensure_worktree)
    monkeypatch.setattr(control_module, "get_merge_base", lambda _path, **kwargs: None)
    monkeypatch.setattr(
        control_module,
        "build_launch_agent_prompt",
        MagicMock(return_value="PROMPT"),
    )
    monkeypatch.setattr(control_module.agent_execution.executor, "launch", launch_agent)
    monkeypatch.setattr(control_module, "_LAUNCH_VISIBILITY_INTERVAL_SECONDS", 0)
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi")}, workdir=str(tmp_path)),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[_work_item(number=1, title="Issue")],
        suggestion_markers={},
        zellij_session=zellij_session,
        primary_address=primary_address,
    )
    return session, worktree, ensure_worktree, launch_agent


def test_code_fetches_launch_context_without_session_lock(monkeypatch, tmp_path) -> None:
    import threading

    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _worktree, _ensure, _launch_agent = _coding_session(monkeypatch, tmp_path, [])
    original = session.backend.github_client.fetch_launch_context

    def fetch(item):
        acquired = threading.Event()

        def check_lock():
            with session._lock:
                acquired.set()

        thread = threading.Thread(target=check_lock, daemon=True)
        thread.start()
        try:
            assert acquired.wait(1), "session lock held while fetching launch context"
        finally:
            thread.join(timeout=1)
        return original(item)

    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", fetch)
    assert session.code(target="owner/repo#ISSUE-1", agent="pi")["status"] == "launched"


def test_coding_merge_base_does_not_block_list_items(monkeypatch, tmp_path):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, [])
    resolving, release = Event(), Event()

    def merge_base(path, **_):
        assert path == str(worktree)
        resolving.set()
        assert release.wait(5)
        return "base-commit"

    monkeypatch.setattr(control_module, "get_merge_base", merge_base)
    with ThreadPoolExecutor(max_workers=2) as pool:
        coding = pool.submit(session.code, target="owner/repo#1", agent="pi")
        try:
            assert resolving.wait(5), "coding did not reach merge-base lookup"
            items = pool.submit(session.list_items).result(2)["items"]
            assert "owner/repo#ISSUE-1" in {item["id"] for item in items}
        finally:
            release.set()
        assert coding.result(5)["status"] == "launched"
    assert control_module.build_launch_agent_prompt.call_args.kwargs["merge_base"] == "base-commit"


def test_coding_default_branch_lookup_does_not_repeat_when_a_review_round_advances(
    monkeypatch, tmp_path
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    panes = []
    session, worktree, ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    pr_worktree = tmp_path / "owner_repo_51"
    pr_worktree.mkdir()

    def checkout(item):
        return worktree if item.item_type == WorkItemType.ISSUE else pr_worktree

    ensure.side_effect = lambda _wd, item, **kw: str(checkout(item))
    monkeypatch.setattr(
        control_module, "existing_worktree_path", lambda _wd, item, **kw: checkout(item)
    )
    resolving, release = Event(), Event()

    def default_branch(repo):
        resolving.set()
        assert release.wait(5)
        return "development"

    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    lookup = MagicMock(side_effect=default_branch)
    monkeypatch.setattr(session.backend.github_client, "default_branch", lookup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        coding = pool.submit(session.code, target="owner/repo#1", agent="pi", autostart=True)
        try:
            assert resolving.wait(5), "coding did not reach default-branch lookup"
            items = pool.submit(session.list_items).result(2)["items"]
            assert "owner/repo#ISSUE-1" in {item["id"] for item in items}
            github.add_pull_request(
                "owner/repo#51",
                closes=("owner/repo#1",),
                reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
            )
            reviewed = pool.submit(session.code, target="owner/repo#1", agent="pi", autostart=True)
            assert reviewed.result(2)["cwd"] == str(pr_worktree)
            panes.clear()
        finally:
            release.set()
        assert coding.result(5)["cwd"] == str(worktree)
    lookup.assert_called_once_with("owner/repo")
    assert "use development, GitHub's reported default branch" in _launched_prompt(launch_agent)


def test_concurrent_code_requests_launch_one_agent(monkeypatch, tmp_path) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    target = "owner/repo#ISSUE-1"
    launching, second_request = Event(), Event()
    launch = launch_agent.side_effect
    parse_target = session._item_target

    def launch_while_second_request_arrives(*args, **kwargs):
        launching.set()
        assert second_request.wait(5)
        return launch(*args, **kwargs)

    def signal_target(ref):
        if launching.is_set():
            second_request.set()
        return parse_target(ref)

    launch_agent.side_effect = launch_while_second_request_arrives
    monkeypatch.setattr(session, "_item_target", signal_target)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.code, target=target, agent="pi")
        assert launching.wait(5)
        second = pool.submit(session.code, target=target, agent="pi")
        launched, running = first.result(timeout=5), second.result(timeout=5)

    assert (launched["status"], launched["pane_id"]) == ("launched", "terminal_30")
    assert (running["status"], running["pane_id"]) == ("already_running", launched["pane_id"])
    launch_agent.assert_called_once()


@pytest.mark.parametrize(
    "panes",
    [
        [{"id": 3, "title": "code_owner_repo_1", "pane_cwd": "owner_repo_1", "exited": True}],
        [
            {"id": 4, "title": "terminal_owner_repo_1", "pane_cwd": "owner_repo_1"},
            {"id": 5, "title": "code_owner_repo_2", "pane_cwd": "owner_repo_2"},
        ],
    ],
    ids=["exited-agent", "terminal-and-other-worktree"],
)
def test_code_launches_in_existing_worktree_without_a_live_claim(
    monkeypatch, tmp_path, panes
) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    panes = [{**pane, "pane_cwd": str(tmp_path / pane["pane_cwd"])} for pane in panes]
    session, worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, panes)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert (result["status"], result["pane_id"], result["cwd"]) == (
        "launched",
        "terminal_30",
        str(worktree),
    )
    launch_agent.assert_called_once()
    assert launch_agent.call_args.args[0] == str(worktree)


def test_code_reports_the_lowest_live_agent_pane_tied_to_the_worktree(
    monkeypatch, tmp_path
) -> None:
    worktree = tmp_path / "owner_repo_1"
    panes = [
        # The lowest agent changed directory, but its title still names the worktree.
        {"id": 4, "title": "code_owner_repo_1", "pane_cwd": "/elsewhere"},
        {"id": 9, "title": "code_owner_repo_1", "pane_cwd": str(worktree / "src")},
        # An agent of another worktree that changed directory into this one.
        {"id": 3, "title": "code_owner_repo_2", "pane_cwd": str(worktree)},
        {"id": 1, "title": "code_owner_repo_1", "pane_cwd": str(worktree), "exited": True},
        {"id": 2, "title": "terminal_owner_repo_1", "pane_cwd": str(worktree)},
        {"id": 0, "title": "code_owner_repo_10", "pane_cwd": str(tmp_path / "owner_repo_10")},
    ]
    session, worktree, ensure_worktree, launch_agent = _coding_session(monkeypatch, tmp_path, panes)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert result == {
        "status": "already_running",
        "item_id": "owner/repo#ISSUE-1",
        "session": "workdash-main",
        "agent": None,
        "cwd": "/elsewhere",
        "pane_title": "code_owner_repo_1",
        "pane_id": "terminal_4",
        "tab_name": None,
    }
    ensure_worktree.assert_not_called()
    launch_agent.assert_not_called()


@pytest.mark.parametrize(
    ("zellij_session", "panes", "code"),
    [
        (None, [], "zellij_session_required"),
        ("workdash-main", [{"title": "code_owner_repo_1", "pane_cwd": "/x"}], "zellij_unavailable"),
    ],
)
def test_code_starts_nothing_when_live_agent_panes_cannot_be_checked(
    monkeypatch, tmp_path, zellij_session, panes, code
) -> None:
    session, _worktree, ensure_worktree, launch_agent = _coding_session(
        monkeypatch, tmp_path, panes, zellij_session=zellij_session
    )

    with pytest.raises(control_module.WorkdashControlError) as error:
        session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert error.value.code == code
    ensure_worktree.assert_not_called()
    launch_agent.assert_not_called()


def test_code_does_not_launch_when_pane_listing_fails(monkeypatch, tmp_path) -> None:
    session, _worktree, ensure_worktree, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    monkeypatch.setattr(
        control_module.launcher.zellij,
        "load_zellij_panes",
        MagicMock(side_effect=RuntimeError("pane listing failed")),
    )

    response = _post_item_action(session, "code", "owner/repo#ISSUE-1", agent="pi")

    assert response.status_int == 503
    assert response.json["error"]["code"] == "zellij_unavailable"
    assert "pane listing failed" in response.json["error"]["message"]

    ensure_worktree.assert_not_called()
    launch_agent.assert_not_called()


@pytest.mark.parametrize("unusable_count", [1, 2], ids=["first-read", "first-two-reads"])
def test_code_launches_after_unusable_pane_listings(monkeypatch, tmp_path, unusable_count):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    panes = []
    session, _worktree, _ensure, launch = _coding_session(monkeypatch, tmp_path, panes)
    unusable = [
        subprocess.CompletedProcess([], 0, stdout="Session 'workdash-main' not found.\n")
    ] * unusable_count

    def run(command, **_kwargs):
        assert command[3:5] == ["action", "list-panes"]
        if unusable:
            return unusable.pop()
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(panes))

    monkeypatch.setattr(launcher_module, "subprocess", SimpleNamespace(run=run))
    monkeypatch.setattr(launcher_module, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(launcher_module, "_ZELLIJ_PANE_READ_RETRY_SECONDS", 0)
    monkeypatch.setattr(
        launcher_module.zellij, "load_zellij_panes", launcher_module.Zellij.load_zellij_panes
    )

    response = _post_item_action(session, "code", "owner/repo#ISSUE-1", agent="pi")

    assert response.status_int == HTTPStatus.OK
    result = response.json["result"]
    assert (result["status"], result["pane_id"]) == ("launched", "terminal_30")
    assert not unusable
    launch.assert_called_once()


def test_edit_opens_a_pane_editor_in_a_zellij_pane(monkeypatch, tmp_path) -> None:
    session, worktree, _ensure, _launch = _coding_session(monkeypatch, tmp_path, [])
    monkeypatch.setattr(repo_worktree, "existing_worktree_path", lambda *a, **k: worktree)
    session.config = replace(
        session.config,
        editors={"vim": EditorConfig(command="vim {worktree}", needs_pane=True)},
    )
    launch_pane = MagicMock(
        return_value=SimpleNamespace(
            session="workdash-main",
            pane_id="terminal_31",
            pane_title=f"edit_{worktree.name}",
            cwd=str(worktree),
        )
    )
    monkeypatch.setattr(control_module.launcher.zellij, "launch_pane", launch_pane)

    result = session.edit(target="owner/repo#ISSUE-1", editor="vim")

    assert (result["status"], result["editor"], result["pane_id"]) == (
        "launched",
        "vim",
        "terminal_31",
    )
    assert result["cwd"] == str(worktree)
    launch_pane.assert_called_once_with(
        str(worktree),
        ["vim", str(worktree)],
        context="Failed to launch editor vim in zellij",
        work_action="edit",
        zellij_session="workdash-main",
    )


def test_edit_creates_a_checkout_and_opens_a_direct_editor_without_zellij(
    monkeypatch, tmp_path, issue_checkout_git_fake
) -> None:
    worktree = tmp_path / "owner_repo_1"
    session = WorkdashSession(
        config=WorkdashConfig(
            workdir=str(tmp_path),
            editors={
                "code": EditorConfig(command="code --new-window {worktree}", needs_pane=False)
            },
        ),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Issue")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    launch_editor = MagicMock()
    monkeypatch.setattr(control_module.agent_execution.executor, "launch_editor", launch_editor)

    response = _post_item_action(session, "edit", "owner/repo#ISSUE-1", editor="code")

    assert response.status_int == HTTPStatus.OK
    result = response.json["result"]
    assert (result["status"], result["editor"]) == ("launched", "code")
    assert result["session"] is None
    assert result["pane_id"] is None
    assert result["cwd"] == str(worktree)
    assert worktree.is_dir()
    launch_editor.assert_called_once_with(
        ["code", "--new-window", str(worktree)], cwd=str(worktree)
    )


def test_edit_rejects_an_unconfigured_editor(monkeypatch, tmp_path) -> None:
    session, _worktree, _ensure, _launch = _coding_session(monkeypatch, tmp_path, [])

    with pytest.raises(WorkdashControlError, match="Editor 'emacs' is not configured."):
        session.edit(target="owner/repo#ISSUE-1", editor="emacs")


def test_edit_defaults_to_branchdiff_when_no_editors_are_configured(monkeypatch, tmp_path) -> None:
    session, worktree, _ensure, _launch = _coding_session(monkeypatch, tmp_path, [])
    monkeypatch.setattr(repo_worktree, "existing_worktree_path", lambda *a, **k: worktree)
    launch = MagicMock(
        return_value=SimpleNamespace(
            session="workdash-main",
            pane_id="terminal_9",
            pane_title="branchdiff",
            cwd=str(worktree),
        )
    )
    monkeypatch.setattr(control_module.launcher, "launch_branchdiff_context", launch)

    result = session.edit(target="owner/repo#ISSUE-1")

    assert (result["status"], result["editor"]) == ("launched", "branchdiff")
    launch.assert_called_once()


def test_edit_pane_editor_requires_a_zellij_session(monkeypatch, tmp_path) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _worktree, _ensure, _launch = _coding_session(
        monkeypatch, tmp_path, [], zellij_session=None
    )
    session.config = replace(
        session.config,
        editors={"vim": EditorConfig(command="vim {worktree}", needs_pane=True)},
    )
    monkeypatch.delenv("ZELLIJ", raising=False)

    with pytest.raises(WorkdashControlError, match="needs a Zellij pane"):
        session.edit(target="owner/repo#ISSUE-1", editor="vim")


def test_edit_pane_editor_without_zellij_fails_before_preparing_a_worktree(
    monkeypatch, tmp_path
) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _worktree, ensure, _launch = _coding_session(
        monkeypatch, tmp_path, [], zellij_session=None
    )
    session.config = replace(
        session.config,
        editors={"vim": EditorConfig(command="vim {worktree}", needs_pane=True)},
    )
    monkeypatch.delenv("ZELLIJ", raising=False)
    # No existing worktree, so any preparation attempt would clone.
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *a, **k: None)
    launch_pane = MagicMock()
    monkeypatch.setattr(control_module.launcher.zellij, "launch_pane", launch_pane)

    with pytest.raises(WorkdashControlError, match="needs a Zellij pane") as error:
        session.edit(target="owner/repo#ISSUE-1", editor="vim")

    assert error.value.code == "zellij_session_required"
    assert error.value.status == HTTPStatus.CONFLICT
    ensure.assert_not_called()
    launch_pane.assert_not_called()


def test_edit_branchdiff_without_zellij_fails_before_preparing_a_worktree(
    monkeypatch, tmp_path
) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _worktree, ensure, _launch = _coding_session(
        monkeypatch, tmp_path, [], zellij_session=None
    )
    monkeypatch.delenv("ZELLIJ", raising=False)
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *a, **k: None)
    launch = MagicMock()
    monkeypatch.setattr(control_module.launcher, "launch_branchdiff_context", launch)

    with pytest.raises(WorkdashControlError, match="branchdiff needs a Zellij pane"):
        session.edit(target="owner/repo#ISSUE-1", editor="branchdiff")

    ensure.assert_not_called()
    launch.assert_not_called()


def test_edit_branchdiff_requires_a_zellij_session(monkeypatch, tmp_path) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _worktree, _ensure, _launch = _coding_session(
        monkeypatch, tmp_path, [], zellij_session=None
    )
    monkeypatch.delenv("ZELLIJ", raising=False)
    launch = MagicMock()
    monkeypatch.setattr(control_module.launcher, "launch_branchdiff_context", launch)

    with pytest.raises(WorkdashControlError, match="branchdiff needs a Zellij pane"):
        session.edit(target="owner/repo#ISSUE-1", editor="branchdiff")
    launch.assert_not_called()


def test_edit_branchdiff_reuses_the_original_pr_worktree_without_refreshing(
    monkeypatch, tmp_path, local_checkout_git
) -> None:
    session, _, _, _ = _coding_session(monkeypatch, tmp_path, [])
    pr = replace(
        _work_item(number=7, title="PR", item_type=WorkItemType.PR), kind=WorkItemKind.AUTHORED_PR
    )
    session.work_items = [session.work_items[0], pr]
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    pr_worktree = tmp_path / "owner_repo_7"
    git = local_checkout_git
    git(origin, "branch", "release/2026")
    git(origin, "switch", "-c", "feature")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", "-b", "feature", str(pr_worktree), "origin/feature")
    initial = git(pr_worktree, "rev-parse", "HEAD")
    git(origin, "commit", "--allow-empty", "-qm", "update PR")
    monkeypatch.setattr(
        session.backend.github_client,
        "fetch_linked_issues_for_pull_request",
        lambda _repo, _number: [("owner/repo", 1)],
    )
    metadata_requests = []
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if command[0] != "gh":
            return real_run(command, *args, **kwargs)
        assert command[:4] == ["gh", "api", "graphql", "-f"]
        assert command[5:] == ["--jq", ".data.repository.pullRequest"]
        query = command[4]
        metadata_requests.append(query)
        data = {
            "baseRefName": "release/2026",
            "baseRefOid": initial,
            "baseRef": {"target": {"oid": initial}},
            "headRefName": "feature",
            "headRepository": {"name": "repo"},
            "headRepositoryOwner": {"login": "owner"},
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(data))

    monkeypatch.setattr(subprocess, "run", run)
    launches = []

    def fake_launch_pane(
        repo_path, command, *, context, work_action, zellij_session=None, group=None
    ):
        launches.append((repo_path, command, work_action, zellij_session))
        return SimpleNamespace(
            session=zellij_session,
            pane_id="terminal_40",
            pane_title=f"diff_{Path(repo_path).name}",
            cwd=repo_path,
        )

    monkeypatch.setattr(control_module.launcher.zellij, "launch_pane", fake_launch_pane)

    result = session.edit(target="owner/repo#PR-7", editor="branchdiff")

    assert result["status"] == "launched"
    assert result["session"] == "workdash-main"
    assert result["item_id"] == "owner/repo#PR-7"
    [(repo_path, command, work_action, _session_name)] = launches
    # The PR's own worktree, not the linked issue's: branchdiff diffs the PR branch.
    assert repo_path == str(pr_worktree)
    assert result["cwd"] == str(pr_worktree)
    assert git(pr_worktree, "rev-parse", "HEAD") == initial
    assert metadata_requests == [
        'query=query { repository(owner: "owner", name: "repo") '
        "{ pullRequest(number: 7) { baseRefName baseRefOid baseRef { target { oid } } "
        "headRefName headRepository { name } headRepositoryOwner { login } } } }"
    ]
    assert work_action == "diff"
    assert shlex.split(command[-1]) == [
        "workdash",
        "branchdiff",
        "origin/release/2026",
        "--pull-request",
        "owner/repo#7",
    ]
    assert session.prepare_branch_diff(pr) == (str(pr_worktree), "origin/release/2026")
    assert git(pr_worktree, "rev-parse", "HEAD") == git(origin, "rev-parse", "feature")


def test_edit_on_an_authored_pr_with_a_linked_issue_opens_the_issue_worktree(
    monkeypatch, tmp_path
) -> None:
    session, issue_worktree, _ensure, _launch = _coding_session(monkeypatch, tmp_path, [])
    pr = replace(
        _work_item(number=7, title="PR", item_type=WorkItemType.PR), kind=WorkItemKind.AUTHORED_PR
    )
    session.work_items = [session.work_items[0], pr]
    pr_worktree = tmp_path / "owner_repo_pr_7"

    def worktree_for(_workdir, item, **kwargs):
        return pr_worktree if item.kind == WorkItemKind.AUTHORED_PR else issue_worktree

    monkeypatch.setattr(repo_worktree, "existing_worktree_path", worktree_for)
    monkeypatch.setattr(
        session.backend.github_client,
        "fetch_linked_issues_for_pull_request",
        lambda _repo, _number: [("owner/repo", 1)],
    )
    session.config = replace(
        session.config,
        editors={"code": EditorConfig(command="code --new-window {worktree}", needs_pane=False)},
    )
    launch_editor = MagicMock()
    monkeypatch.setattr(control_module.agent_execution.executor, "launch_editor", launch_editor)

    result = session.edit(target="owner/repo#PR-7", editor="code")

    # Editors other than branchdiff keep resolving to the linked issue's worktree.
    assert result["item_id"] == "owner/repo#ISSUE-1"
    assert result["cwd"] == str(issue_worktree)
    launch_editor.assert_called_once_with(
        ["code", "--new-window", str(issue_worktree)], cwd=str(issue_worktree)
    )


def test_code_retry_does_not_repeat_an_unconfirmed_launch(monkeypatch, tmp_path) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    launch_agent.side_effect = None
    launch_agent.return_value = SimpleNamespace(
        pane_id="terminal_30", pane_title=f"code_{worktree.name}"
    )

    for _ in range(2):
        response = _post_item_action(session, "code", "owner/repo#ISSUE-1", agent="pi")
        assert response.status_int == 409
        assert response.json["error"]["code"] == "launch_unconfirmed"

    launch_agent.assert_called_once()


def test_an_unconfirmed_launch_whose_pane_shows_up_later_is_reported_as_running(
    monkeypatch, tmp_path
) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    panes: list[dict[str, object]] = []
    session, worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, panes)
    side_effect = launch_agent.side_effect
    launch_agent.side_effect = None

    with pytest.raises(control_module.WorkdashControlError) as error:
        session.code(target="owner/repo#ISSUE-1", agent="pi")
    assert error.value.code == "launch_unconfirmed"

    panes.append({"id": 8, "title": "code_owner_repo_1", "pane_cwd": str(worktree)})
    result = session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert (result["status"], result["pane_id"]) == ("already_running", "terminal_8")
    assert launch_agent.call_count == 1

    # The pane settled the earlier launch, so once it exits a new agent may start.
    panes.clear()
    launch_agent.side_effect = side_effect
    result = session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert (result["status"], result["pane_id"]) == ("launched", "terminal_30")
    assert launch_agent.call_count == 2


def test_an_agent_that_exits_right_after_launch_fails_without_blocking_a_retry(
    monkeypatch, tmp_path
) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    # An earlier agent pane for this worktree that exited long ago.
    panes = [{"id": 1, "title": "code_owner_repo_1", "exited": True}]
    session, worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, panes)
    side_effect = launch_agent.side_effect
    launch_agent.side_effect = lambda repo, *_args, **_kwargs: (
        panes.append({"id": 8, "title": "code_owner_repo_1", "pane_cwd": repo, "is_held": True})
        or SimpleNamespace(
            session=None, pane_id="terminal_8", pane_title="code_owner_repo_1", cwd=repo
        )
    )

    with pytest.raises(control_module.WorkdashControlError) as error:
        session.code(target="owner/repo#ISSUE-1", agent="pi")
    assert error.value.code == "agent_exited"
    assert "terminal_8" in str(error.value)

    launch_agent.side_effect = side_effect
    result = session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert (result["status"], result["pane_id"]) == ("launched", "terminal_30")
    assert launch_agent.call_count == 2


@pytest.mark.parametrize(
    ("winner_state", "code"),
    [
        ("live", None),
        (None, "launch_unconfirmed"),
        ("held", "agent_exited"),
        ("wrong-title", "launch_unconfirmed"),
    ],
)
def test_code_reports_and_supervises_only_the_winning_retry(
    monkeypatch, tmp_path, winner_state, code
):
    panes = []
    session, _, _, launch_agent = _coding_session(monkeypatch, tmp_path, panes)
    supervise = MagicMock()
    monkeypatch.setattr(session.autoclose, "supervise", supervise)

    install_fake_github(monkeypatch).add_issue("owner/repo#1")

    def launch(repo, *_args, **_kwargs):
        title = "code_owner_repo_1"
        panes.append({"id": 29, "title": title, "pane_cwd": repo})
        if winner_state is not None:
            panes.append(
                {
                    "id": 30,
                    "title": "other" if winner_state == "wrong-title" else title,
                    "is_held": winner_state == "held",
                }
            )
        return SimpleNamespace(session=None, pane_id="terminal_30", pane_title=title, cwd=repo)

    launch_agent.side_effect = launch
    options = dict(target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=True)
    if code is None:
        result = session.code(**options)
        assert (result["status"], result["pane_id"], result["autoclose_enabled"]) == (
            "launched",
            "terminal_30",
            True,
        )
        supervise.assert_called_once()
        assert supervise.call_args.kwargs["pane_id"] == "terminal_30"
    else:
        with pytest.raises(control_module.WorkdashControlError) as error:
            session.code(**options)
        assert error.value.code == code
        supervise.assert_not_called()


def test_code_waits_for_a_launched_agent_pane_that_zellij_lists_late(monkeypatch, tmp_path) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    launch_agent.side_effect = None
    late_pane = {"id": 8, "title": "code_owner_repo_1", "pane_cwd": str(worktree)}
    launch_agent.return_value.pane_id = "terminal_8"
    launch_agent.return_value.pane_title = "code_owner_repo_1"
    # The pane first appears on the second check after launch.
    after_launch = [[], [late_pane]]
    monkeypatch.setattr(
        control_module.launcher.zellij,
        "load_zellij_panes",
        MagicMock(
            side_effect=lambda _session: [] if launch_agent.call_count == 0 else after_launch.pop(0)
        ),
    )

    result = session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert (result["status"], result["pane_id"]) == ("launched", "terminal_8")
    launch_agent.assert_called_once()


def test_an_expired_unconfirmed_launch_no_longer_blocks_the_worktree(monkeypatch, tmp_path) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    panes: list[dict[str, object]] = []
    session, _worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, panes)
    side_effect = launch_agent.side_effect
    launch_agent.side_effect = None
    monkeypatch.setattr(control_module, "_UNCONFIRMED_LAUNCH_TTL_SECONDS", 0)
    with pytest.raises(control_module.WorkdashControlError):
        session.code(target="owner/repo#ISSUE-1", agent="pi")

    launch_agent.side_effect = side_effect
    result = session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert (result["status"], result["pane_id"]) == ("launched", "terminal_30")
    assert launch_agent.call_count == 2


@pytest.mark.parametrize(("ttl", "listed"), [(60, []), (0, ["owner/repo#ISSUE-1"])])
def test_ready_leaves_out_work_whose_agent_launch_is_still_unconfirmed(
    monkeypatch, tmp_path, ttl, listed
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    session, _worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    launch_agent.side_effect = None
    monkeypatch.setattr(control_module, "_UNCONFIRMED_LAUNCH_TTL_SECONDS", ttl)
    with pytest.raises(WorkdashControlError, match="did not appear"):
        session.code(target="owner/repo#ISSUE-1", agent="pi")

    assert [item["id"] for item in session.ready(scope="owner/repo")["items"]] == listed


def _launched_prompt(launch_agent: MagicMock) -> str:
    return launch_agent.call_args.args[1]


def _prompt_arguments() -> dict:
    """The action, work and conditions the launch handed the prompt builder."""

    return control_module.build_launch_agent_prompt.call_args.kwargs


def _action_paragraphs() -> str:
    """The action paragraphs the launch will render, which a launch without work renders none of."""

    arguments = _prompt_arguments()
    if arguments["work"] is None:
        return ""
    text = render_prompt(
        "action_block.txt", action=arguments["work_action"], **work_prompt_fields(arguments["work"])
    )
    return " ".join(text.split())


def _authored_session(monkeypatch, tmp_path, panes=None):
    """A coding session whose user authored the pull requests of the fake GitHub."""

    session, worktree, ensure, launch_agent = _coding_session(
        monkeypatch, tmp_path, [] if panes is None else panes
    )
    session.config = replace(session.config, github_username="testuser")
    prepare = MagicMock(return_value="PROMPT")
    monkeypatch.setattr(control_module, "build_launch_agent_prompt", prepare)
    helper = MagicMock()
    helper.fetch_worktree_head.side_effect = lambda item: ("pr-branch", item.repo)
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", helper.fetch_worktree_head
    )
    git = MagicMock()
    git.branch_tracks_repository.return_value = True
    session.git = git
    return session, worktree, ensure, launch_agent, prepare


def test_code_with_autostart_hands_the_action_to_the_launch(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    session, _worktree, _ensure, _launch_agent = _coding_session(monkeypatch, tmp_path, [])

    session.work_items[0].url = "https://github.com/owner/repo/issues/1"

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    assert result["status"] == "launched"
    launched = _prompt_arguments()
    assert launched["work_action"] == "implement"
    assert _action_paragraphs().startswith(
        "Continue the assigned issue https://github.com/owner/repo/issues/1."
    )
    assert launched["decompose"] is False


def test_code_with_decompose_briefs_the_agent_to_split_the_issue(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    session, _worktree, _ensure, _launch_agent = _coding_session(monkeypatch, tmp_path, [])

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True, decompose=True)

    assert result["status"] == "launched"
    launched = _prompt_arguments()
    assert launched["decompose"] is True
    assert launched["item_id"] == "owner/repo#ISSUE-1"


def test_code_never_decomposes_work_that_is_not_an_issue_to_implement(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), mergeable="CONFLICTING")
    session, _worktree, _ensure, _launch_agent, prepare = _authored_session(monkeypatch, tmp_path)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True, decompose=True)

    assert result["status"] == "launched"
    assert prepare.call_args.kwargs["item"].item_type == WorkItemType.PR
    assert _prompt_arguments()["decompose"] is False


@pytest.mark.parametrize("conflict", [False, True])
def test_autostart_full_briefing_publishes(monkeypatch, tmp_path, conflict):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    if conflict:
        github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), mergeable="CONFLICTING")
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(monkeypatch, tmp_path)
    session.config = replace(
        session.config, github_username="testuser", todo_repository="testuser/todos"
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    prompt = _launched_prompt(launch_agent)
    assert prompt.startswith("TASK: RESOLVE MERGE CONFLICTS" if conflict else "TASK: IMPLEMENT")
    assert "Do not start implementing code yet" not in prompt
    assert "Commit and push are explicitly requested and permitted" in prompt
    assert "force-push only the pull request branch" in prompt
    assert "--force-with-lease" in prompt
    assert "repository" in prompt and "restrictions" in prompt
    assert "--add-assignee" not in prompt
    assert "Never merge the pull request or close the issue" in prompt
    if conflict:
        assert "cannot merge cleanly" in prompt
        assert "force-push unless the repository's explicit policy authorizes it" not in prompt


def test_autostart_cycles_the_simplification_suggestion_over_review_rounds(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    prompts = []
    # The first dispatch implements the issue before any pull request exists.
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    prompts.append(_launched_prompt(launch_agent))
    panes.clear()
    # The agent opens a pull request; the following dispatches address its reviews.
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )
    for _ in range(5):
        result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
        assert result["status"] == "launched"
        prompts.append(_launched_prompt(launch_agent))
        panes.clear()

    # The issue and the pull request carrying its work share one round count.
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 6}
    assert "review round" not in prompts[0]
    assert "This is review round 2 for this work item." in prompts[1]
    assert "Seriously evaluate opportunities for simplification" in prompts[1]
    assert "Recurring findings strongly suggest" not in prompts[1]
    assert "This is review round 3 for this work item." in prompts[2]
    assert "Recurring findings strongly suggest the design itself is overcomplicated." in prompts[2]
    assert "This is review round 4 for this work item." in prompts[3]
    assert "Seriously evaluate opportunities for simplification" not in prompts[3]
    assert "Recurring findings strongly suggest" not in prompts[3]
    # The cycle repeats: round 5 is mild again and round 6 strong again.
    assert "This is review round 5 for this work item." in prompts[4]
    assert "Seriously evaluate opportunities for simplification" in prompts[4]
    assert "This is review round 6 for this work item." in prompts[5]
    assert "Recurring findings strongly suggest the design itself is overcomplicated." in prompts[5]


def test_a_failed_launch_does_not_count_as_a_review_round(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    # Two dispatches reach an agent: the implement and the first review round.
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    panes.clear()
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    panes.clear()

    # A dispatch whose agent exits right after launch fails and counts no round.
    side_effect = launch_agent.side_effect
    launch_agent.side_effect = lambda repo, *_args, **_kwargs: (
        panes.append(
            {"id": 8, "title": f"code_{Path(repo).name}", "pane_cwd": repo, "is_held": True}
        )
        or SimpleNamespace(
            session=None, pane_id="terminal_8", pane_title=f"code_{Path(repo).name}", cwd=repo
        )
    )
    with pytest.raises(control_module.WorkdashControlError) as error:
        session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert error.value.code == "agent_exited"
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 2}
    panes.clear()
    launch_agent.side_effect = side_effect

    # The retry briefs the round the failed launch attempted, not the next one.
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    prompt = _launched_prompt(launch_agent)
    assert "This is review round 3 for this work item." in prompt
    assert "review round 4" not in prompt
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 3}


def test_review_rounds_share_one_count_across_the_issues_a_pull_request_closes(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    # One pull request closes both issues; dispatches alternate between the
    # co-owner issues and the pull request itself.
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1", "owner/repo#2"),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )
    prompts = []
    for target in (
        "owner/repo#ISSUE-1",
        "owner/repo#ISSUE-2",
        "owner/repo#PR-51",
        "owner/repo#ISSUE-2",
        "owner/repo#PR-51",
    ):
        result = session.code(target=target, agent="pi", autostart=True)
        assert result["status"] == "launched"
        prompts.append(_launched_prompt(launch_agent))
        panes.clear()

    assert session._implement_rounds == {"owner/repo#ISSUE-1": 5, "owner/repo#ISSUE-2": 5}
    assert "review round" not in prompts[0]
    assert "This is review round 2 for this work item." in prompts[1]
    assert "This is review round 3 for this work item." in prompts[2]
    assert "This is review round 4 for this work item." in prompts[3]
    assert "This is review round 5 for this work item." in prompts[4]


def test_review_rounds_continue_on_a_successor_pull_request(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )
    for _ in range(5):
        result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
        assert result["status"] == "launched"
        panes.clear()
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 5}

    # The agent replaces the pull request without closing the issue.
    github.pull_requests["owner/repo#51"]["state"] = "CLOSED"
    github.add_pull_request(
        "owner/repo#52",
        closes=("owner/repo#1",),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    prompt = _launched_prompt(launch_agent)
    assert "This is review round 6 for this work item." in prompt
    assert "Recurring findings strongly suggest the design itself is overcomplicated." in prompt
    assert "Strongly evaluate opportunities for a simpler design" in prompt
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 6}


def test_a_merged_pull_request_resets_the_rounds_of_a_reopened_issue(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )
    for _ in range(3):
        result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
        assert result["status"] == "launched"
        panes.clear()
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 3}

    # The pull request merges and closes the issue; a human reopens it for new work.
    github.pull_requests["owner/repo#51"]["state"] = "MERGED"
    github.issues["owner/repo#1"]["state"] = "CLOSED"
    github.issues["owner/repo#1"]["state"] = "OPEN"
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    prompt = _launched_prompt(launch_agent)
    assert "review round" not in prompt
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 1}
    panes.clear()

    # The reset happens once: the next dispatch counts on from the new attempt.
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    prompt = _launched_prompt(launch_agent)
    assert "review round" not in prompt
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 2}


def test_an_unread_merge_lookup_keeps_a_co_owner_issue_out_of_the_shared_count(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1", "owner/repo#2"),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )
    for _ in range(3):
        result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
        assert result["status"] == "launched"
        panes.clear()
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 3, "owner/repo#ISSUE-2": 3}

    # The pull request merges; a successor carries the reopened issues' work.
    github.pull_requests["owner/repo#51"]["state"] = "MERGED"
    github.add_pull_request(
        "owner/repo#52",
        closes=("owner/repo#1", "owner/repo#2"),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )

    # Issue #2's merge lookup fails: its stale pre-merge count takes no part in the number.
    real_lookup = session.backend.github_client.merged_closing_pull_requests
    failing = {"issue_2": True}

    def lookup(repo, number, deadline=None):
        if failing["issue_2"] and number == 2:
            raise RuntimeError("GitHub unavailable")
        return real_lookup(repo, number, deadline=deadline)

    monkeypatch.setattr(session.backend.github_client, "merged_closing_pull_requests", lookup)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    prompt = _launched_prompt(launch_agent)
    assert "review round" not in prompt
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 1, "owner/repo#ISSUE-2": 3}
    panes.clear()

    # Once the lookup recovers, the stale count drops and the new attempt counts on.
    failing["issue_2"] = False
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    prompt = _launched_prompt(launch_agent)
    assert "This is review round 2 for this work item." in prompt
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 2, "owner/repo#ISSUE-2": 2}
    panes.clear()

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    prompt = _launched_prompt(launch_agent)
    assert "This is review round 3 for this work item." in prompt
    assert "seriously consider a simpler approach" not in prompt
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 3, "owner/repo#ISSUE-2": 3}


def test_dispatches_with_an_unread_merge_state_count_no_round(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    # A long-merged pull request from a previous attempt still references the issue.
    github.add_pull_request("owner/repo#40", closes=("owner/repo#1",), state="MERGED")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )

    # Every merge lookup fails: the dispatches launch but count no round.
    real_lookup = session.backend.github_client.merged_closing_pull_requests
    failing = {"on": True}

    def lookup(repo, number, deadline=None):
        if failing["on"]:
            raise RuntimeError("GitHub unavailable")
        return real_lookup(repo, number, deadline=deadline)

    monkeypatch.setattr(session.backend.github_client, "merged_closing_pull_requests", lookup)

    for _ in range(3):
        result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
        assert result["status"] == "launched"
        assert "review round" not in _launched_prompt(launch_agent)
        panes.clear()
    assert session._implement_rounds == {}

    # The lookup recovers: the historical merge pops nothing, and the count starts over.
    failing["on"] = False
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    assert "review round" not in _launched_prompt(launch_agent)
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 1}
    panes.clear()

    for expected in (2, 3):
        result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
        assert result["status"] == "launched"
        assert session._implement_rounds == {"owner/repo#ISSUE-1": expected}
        panes.clear()
    prompt = _launched_prompt(launch_agent)
    assert "This is review round 3 for this work item." in prompt


def test_launch_funnel_gives_the_merge_state_lookup_a_deadline(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    deadlines = []
    real_lookup = session.backend.github_client.merged_closing_pull_requests

    def lookup(repo, number, deadline=None):
        deadlines.append(deadline)
        return real_lookup(repo, number, deadline=deadline)

    monkeypatch.setattr(session.backend.github_client, "merged_closing_pull_requests", lookup)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    assert len(deadlines) == 1
    assert deadlines[0] is not None


def test_a_merge_past_the_first_reference_page_still_resets_the_count(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.page_size = 2
    github.add_issue("owner/repo#1")
    panes = []
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    # Closed-unmerged references fill the first pages of the issue's history.
    github.add_pull_request("owner/repo#40", closes=("owner/repo#1",), state="CLOSED")
    github.add_pull_request("owner/repo#41", closes=("owner/repo#1",), state="CLOSED")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        reviews=[review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
    )
    for _ in range(2):
        result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
        assert result["status"] == "launched"
        panes.clear()
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 2}

    # The pull request merges; its reference sits past the first page.
    github.pull_requests["owner/repo#51"]["state"] = "MERGED"
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 1}
    panes.clear()

    # The reset happens once: the next dispatch counts on from the new attempt.
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    assert session._implement_rounds == {"owner/repo#ISSUE-1": 2}


@pytest.mark.parametrize("autostart", [False, True])
def test_code_on_a_live_agent_sends_nothing_and_reads_no_github_state_even_when_it_is_down(
    monkeypatch, tmp_path, autostart
) -> None:
    github = install_fake_github(monkeypatch)
    github.failures["ReadyIssueTree"] = failure("HTTP 502: Bad Gateway")
    panes = [{"id": 5, "title": "code_owner_repo_1", "pane_cwd": str(tmp_path / "owner_repo_1")}]
    session, worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, panes)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=autostart)

    assert result == {
        "status": "already_running",
        "item_id": "owner/repo#ISSUE-1",
        "session": "workdash-main",
        "agent": None,
        "cwd": str(worktree),
        "pane_title": "code_owner_repo_1",
        "pane_id": "terminal_5",
        "tab_name": None,
    }
    launch_agent.assert_not_called()
    assert github.operations == []


def test_code_on_a_live_authored_pr_reports_its_pane_during_github_outage(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.failures["ReadyPullRequests"] = failure("HTTP 502: Bad Gateway")
    panes = [{"id": 5, "title": "code_owner_repo_1", "pane_cwd": str(tmp_path / "owner_repo_1")}]
    session, _worktree, ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    session.work_items = [
        replace(
            _work_item(number=1, title="PR", item_type=WorkItemType.PR),
            kind=WorkItemKind.AUTHORED_PR,
        )
    ]

    result = session.code(target="owner/repo#PR-1", agent="pi", autostart=True)

    assert (result["status"], result["item_id"], result["pane_id"]) == (
        "already_running",
        "owner/repo#PR-1",
        "terminal_5",
    )
    ensure.assert_not_called()
    launch_agent.assert_not_called()
    assert github.operations == []


def test_edit_reuses_the_existing_issue_worktree_without_refreshing(
    monkeypatch, tmp_path, local_checkout_git
) -> None:
    git = local_checkout_git
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    worktree = tmp_path / "owner_repo_1"
    git(main, "worktree", "add", "--track", "-b", "issue-1", str(worktree), "origin/main")
    initial = git(worktree, "rev-parse", "HEAD")
    git(origin, "commit", "--allow-empty", "-qm", "Update upstream")
    session = WorkdashSession(
        config=WorkdashConfig(
            workdir=str(tmp_path),
            editors={"code": EditorConfig(command="code --new-window {worktree}")},
        ),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[_work_item(number=1, title="Issue")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    launch_editor = MagicMock()
    monkeypatch.setattr(control_module.agent_execution.executor, "launch_editor", launch_editor)

    result = session.edit(target="owner/repo#ISSUE-1", editor="code")

    assert (result["status"], result["cwd"]) == ("launched", str(worktree))
    launch_editor.assert_called_once_with(
        ["code", "--new-window", str(worktree)], cwd=str(worktree)
    )
    assert git(worktree, "rev-parse", "HEAD") == initial


@pytest.mark.parametrize(
    ("kind", "label"),
    [(WorkItemKind.AUTHORED_PR, "PR"), (WorkItemKind.REVIEW_REQUESTED_PR, "REVIEW")],
)
def test_edit_reuses_a_same_repository_checkout_found_by_branch(
    monkeypatch, tmp_path, local_checkout_git, kind, label
):
    session, _, _, _ = _coding_session(monkeypatch, tmp_path, [])
    pr = replace(_work_item(number=7, title="PR", item_type=WorkItemType.PR), kind=kind)
    session.work_items = [pr]
    session.config = replace(session.config, editors={"code": EditorConfig(command="code .")})
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    worktree = tmp_path / "owner_repo_8"
    git = local_checkout_git
    git(origin, "switch", "-c", "proposal")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", "-b", "proposal", str(worktree), "origin/proposal")
    initial = git(worktree, "rev-parse", "HEAD")
    git(origin, "commit", "--allow-empty", "-qm", "Update PR")
    github = session.backend.github_client
    monkeypatch.setattr(github, "fetch_linked_issues_for_pull_request", lambda *_: [])
    monkeypatch.setattr(github, "fetch_worktree_head", lambda _: ("proposal", "owner/repo"))
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    launch = MagicMock()
    monkeypatch.setattr(control_module.agent_execution.executor, "launch_editor", launch)

    result = session.edit(target=f"owner/repo#{label}-7", editor="code")

    assert result["cwd"] == str(worktree)
    launch.assert_called_once_with(["code", "."], cwd=str(worktree))
    assert git(worktree, "rev-parse", "HEAD") == initial


@pytest.mark.parametrize("action", ["code", "edit"])
@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_authored_unlinked_fork_pr_opens_its_working_branch(
    tmp_path, monkeypatch, local_checkout_git, action, warm
):
    session, placeholder, _, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    placeholder.rmdir()
    session.config = replace(session.config, editors={"vscode": EditorConfig(command="code .")})
    pr = replace(
        _work_item(number=2, title="PR", item_type=WorkItemType.PR),
        number=42,
        kind=WorkItemKind.AUTHORED_PR,
    )
    session.work_items = [pr]
    session.git = GitHelper()
    origin = tmp_path / "origin"
    git = local_checkout_git
    fork = tmp_path / "fork"
    git(tmp_path, "clone", str(origin), str(fork))
    git(fork, "switch", "-c", "feature")
    (fork / "proposal.txt").write_text("fork proposal")
    git(fork, "add", "proposal.txt")
    git(
        fork,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "Proposal",
    )
    git(fork, "switch", "main")
    base_branch = "release/2026"
    git(origin, "branch", base_branch)
    for index, (repo, path) in enumerate((("owner/repo", origin), ("me/repo", fork))):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", f"url.{path}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", f"https://github.com/{repo}.git")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("feature", "me/repo")
    github.fetch_branchdiff_comparison.return_value = (base_branch, ("feature", "me/repo"), None)
    github.fetch_linked_issues_for_pull_request.return_value = ()

    def gh_clone(repo, path):
        git(tmp_path, "clone", f"https://github.com/{repo}.git", str(path))
        git(path, "remote", "add", "-f", "upstream", "https://github.com/owner/repo.git")

    github.clone_repository.side_effect = gh_clone
    if warm:
        git(fork, "branch", "issue-41")
        issue = replace(_work_item(number=2, title="Fork issue"), number=41, repo="me/repo")
        issue_path = Path(repo_worktree.ensure_worktree(str(tmp_path), issue, github_client=github))
        assert issue_path == tmp_path / "me_repo_41"
        (issue_path / "draft.txt").write_text("uncommitted issue work")
        assert session.git.remote_repo(issue_path, "upstream") == "owner/repo"
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    editor = MagicMock()
    monkeypatch.setattr(control_module.agent_execution.executor, "launch_editor", editor)
    target = "owner/repo#PR-42"
    result = (
        session.code(target=target, agent="pi")
        if action == "code"
        else session.edit(target=target, editor="vscode")
    )
    workspace = Path(result["cwd"])
    assert workspace == tmp_path / "me_repo_42"
    assert git(workspace, "branch", "--show-current") == "feature"
    assert (workspace / "proposal.txt").read_text() == "fork proposal"
    assert session.git.branch_tracks_repository(workspace, "feature", "me/repo")
    github.clone_repository.assert_called_once()
    (workspace / ".workdash").mkdir()
    report = b"Saved proposal report\n"
    (workspace / ".workdash/report.md").write_bytes(report)
    with monkeypatch.context() as offline:
        offline.setenv("GIT_ALLOW_PROTOCOL", "")
        github.reset_mock()
        response = _local_control_request(
            "/api/items/owner/repo%23PR-42/files/.workdash/report.md"
        ).get_response(make_control_app(session))
        assert response.status_int == 200
        assert response.body == report
        assert github.mock_calls == []
        path, comparison = repo_worktree.prepare_branch_diff(
            str(tmp_path),
            pr,
            git=session.git,
            github_client=github,
            refresh_existing_upstream=False,
        )
        assert path == workspace
        assert git(path, "rev-parse", comparison) == git(origin, "rev-parse", base_branch)
        assert session.git.get_changed_files(comparison, path) == [
            "proposal.txt",
            ".workdash/report.md",
        ]
    assert session.git.remote_repo(workspace, "upstream") == "owner/repo"
    if warm:
        assert git(issue_path, "branch", "--show-current") == "issue-41"
        assert (issue_path / "draft.txt").read_text() == "uncommitted issue work"
    if action == "edit":
        changed = workspace / "proposal.txt"
        changed.write_text("uncommitted edit")
        assert session.edit(target=target, editor="vscode")["cwd"] == str(workspace)
        assert changed.read_text() == "uncommitted edit"
        assert editor.call_count == 2
    else:
        launch_agent.assert_called_once()


def test_editor_reuses_fork_checkout_without_fetching_or_repointing_upstream(
    monkeypatch, tmp_path, local_checkout_git
):
    git = local_checkout_git
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    checkout = tmp_path / "owner_repo_42"
    for repo in ("parent/repo", "sibling/repo"):
        git(main, "config", "--add", f"url.{origin}.insteadOf", f"https://github.com/{repo}.git")
    upstream = "https://github.com/parent/repo.git"
    git(main, "remote", "add", "-f", "upstream", upstream)
    git(origin, "branch", "feature")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", "-b", "feature", str(checkout), "origin/feature")
    original = replace(
        _work_item(number=7, title="Original proposal", item_type=WorkItemType.PR),
        number=42,
        repo="parent/repo",
        kind=WorkItemKind.AUTHORED_PR,
    )
    sibling = replace(original, repo="sibling/repo", number=43)
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")
    github.fetch_linked_issues_for_pull_request.return_value = ()
    session = WorkdashSession(
        config=WorkdashConfig(
            workdir=str(tmp_path), editors={"vscode": EditorConfig(command="code .")}
        ),
        backend=MagicMock(github_client=github),
        work_items=[original, sibling],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    launch_editor = MagicMock()
    monkeypatch.setattr(control_module.agent_execution.executor, "launch_editor", launch_editor)
    with monkeypatch.context() as edit:
        run = MagicMock(wraps=subprocess.run)
        edit.setattr(subprocess, "run", run)
        result = session.edit(target="sibling/repo#PR-43", editor="vscode")
        assert not any("fetch" in call.args[0][:4] for call in run.call_args_list)

    assert result["cwd"] == str(checkout)
    launch_editor.assert_called_once()
    assert launch_editor.call_args.kwargs["cwd"] == str(checkout)
    assert git(checkout, "config", "--local", "--get-all", "remote.upstream.url") == upstream
    assert repo_worktree.existing_worktree_path(str(tmp_path), original) == checkout


def test_edit_branchdiff_opens_the_last_verified_fork_base_after_upgrade(
    monkeypatch, tmp_path, local_checkout_git
):
    session, _, _, _ = _coding_session(monkeypatch, tmp_path, [])
    pr = replace(
        _work_item(number=7, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.REVIEW_REQUESTED_PR,
        repo="owner/.github",
    )
    session.work_items = [pr]
    git = local_checkout_git
    main, origin, parent = tmp_path / "owner_repo", tmp_path / "origin", tmp_path / "parent"
    checkout = tmp_path / "owner_repo_7"
    parent_url = "https://github.com/owner/.github.git"
    git(tmp_path, "clone", str(origin), str(parent))
    git(parent, "switch", "-c", "release")
    git(main, "config", f"url.{parent}.insteadOf", parent_url)
    git(main, "remote", "add", "-f", "upstream", parent_url)
    historical_base = git(main, "rev-parse", "upstream/release")
    git(origin, "switch", "-c", "proposal")
    (origin / "proposal.txt").write_text("published proposal\n")
    git(origin, "add", "proposal.txt")
    git(origin, "commit", "-qm", "Publish proposal")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", "-b", "proposal", str(checkout), "origin/proposal")
    assert not git(checkout, "for-each-ref", "refs/workdash/branchdiff/")
    (checkout / "proposal.txt").write_text("local proposal edit\n")
    git(
        parent,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-qm",
        "Advance parent",
    )
    live_base = git(parent, "rev-parse", "release")
    parent.rename(tmp_path / "offline-parent")
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if command[0] != "gh":
            return real_run(command, *args, **kwargs)
        assert command[:3] == ["gh", "api", "graphql"]
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "baseRefName": "release",
                    "baseRefOid": historical_base,
                    "baseRef": {"target": {"oid": live_base}},
                    "headRefName": "proposal",
                    "headRepository": {"name": "repo"},
                    "headRepositoryOwner": {"login": "owner"},
                }
            ),
        )

    monkeypatch.setattr(subprocess, "run", run)
    launch_pane = MagicMock(
        return_value=SimpleNamespace(
            session="workdash-main", pane_id="terminal_40", pane_title="diff", cwd=str(checkout)
        )
    )
    monkeypatch.setattr(control_module.launcher.zellij, "launch_pane", launch_pane)

    assert (
        session.edit(target="owner/.github#REVIEW-7", editor="branchdiff")["status"] == "launched"
    )

    launch_pane.assert_called_once()
    cwd, command = launch_pane.call_args.args
    assert cwd == str(checkout)
    invocation = shlex.split(command[-1])
    assert invocation[:2] == ["workdash", "branchdiff"]
    comparison = invocation[2]
    assert git(cwd, "rev-parse", comparison) == historical_base
    assert "+local proposal edit" in git(cwd, "diff", comparison, "--", "proposal.txt")


def test_fork_branchdiff_reuses_a_clean_checkout_without_refreshing_it_from_cli(
    monkeypatch, tmp_path, local_checkout_git
):
    session, _, _, _ = _coding_session(monkeypatch, tmp_path, [])
    pr = replace(
        _work_item(number=7, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.REVIEW_REQUESTED_PR,
        repo="owner/.github",
    )
    session.work_items = [pr]
    main, origin, parent = tmp_path / "owner_repo", tmp_path / "origin", tmp_path / "parent"
    worktree = tmp_path / "owner_repo_8"
    git = local_checkout_git
    git(tmp_path, "clone", str(origin), str(parent))
    git(main, "config", f"url.{parent}.insteadOf", "https://github.com/owner/.github.git")
    git(origin, "switch", "-c", "proposal")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", "-b", "proposal", str(worktree), "origin/proposal")
    initial = git(worktree, "rev-parse", "HEAD")
    (origin / "proposal.txt").write_text("proposed change\n")
    git(origin, "add", "proposal.txt")
    git(origin, "commit", "-qm", "Update PR")
    metadata_requests = []
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if command[0] != "gh":
            return real_run(command, *args, **kwargs)
        assert command[:4] == ["gh", "api", "graphql", "-f"]
        assert command[5:] == ["--jq", ".data.repository.pullRequest"]
        query = command[4]
        assert 'repository(owner: "owner", name: ".github") { pullRequest(number: 7)' in query
        metadata_requests.append(query)
        metadata = {
            "baseRefName": "main",
            "baseRef": {"target": {"oid": initial}},
            "headRefName": "proposal",
            "headRepository": {"name": "repo"},
            "headRepositoryOwner": {"login": "owner"},
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(metadata))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        control_module.launcher.zellij,
        "launch_pane",
        lambda path, *args, **kwargs: SimpleNamespace(
            session=None, pane_id="terminal_40", pane_title="diff", cwd=path
        ),
    )

    assert session.edit(target="owner/.github#REVIEW-7", editor="branchdiff")["cwd"] == str(
        worktree
    )
    assert git(worktree, "rev-parse", "HEAD") == initial
    assert not (worktree / "proposal.txt").exists()
    assert len(metadata_requests) == 1
    metadata_requests.clear()

    assert session.prepare_branch_diff(pr)[0] == str(worktree)
    assert len(metadata_requests) == 1
    assert git(worktree, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD")
    assert (worktree / "proposal.txt").read_text() == "proposed change\n"


def test_fork_branchdiff_shares_a_base_ref_between_pull_requests_in_the_same_clone(
    monkeypatch, tmp_path, local_checkout_git
):
    session, _, _, _ = _coding_session(monkeypatch, tmp_path, [])
    first = replace(
        _work_item(number=7, title="PR", item_type=WorkItemType.PR), repo="owner/.github"
    )
    second = replace(first, number=8)
    main, origin, parent = tmp_path / "owner_repo", tmp_path / "origin", tmp_path / "parent"
    first_checkout, second_checkout = tmp_path / "owner_repo_7", tmp_path / "owner_repo_8"
    git = local_checkout_git
    git(origin, "branch", "other-proposal")
    git(origin, "switch", "-c", "proposal")
    (origin / "proposal.txt").write_text("proposed change\n")
    git(origin, "add", "proposal.txt")
    git(origin, "commit", "-qm", "Update PR")
    git(tmp_path, "clone", "-b", "main", str(origin), str(parent))
    git(main, "config", f"url.{parent}.insteadOf", "https://github.com/owner/.github.git")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", "-b", "proposal", str(first_checkout), "origin/proposal")
    git(
        main,
        "worktree",
        "add",
        "-b",
        "other-proposal",
        str(second_checkout),
        "origin/other-proposal",
    )
    monkeypatch.setattr(
        session.backend.github_client,
        "fetch_branchdiff_comparison",
        lambda item: (
            "main",
            ({7: "proposal", 8: "other-proposal"}[item.number], "owner/repo"),
            None,
        ),
    )

    path, base_ref = session.prepare_branch_diff(first)
    assert path == str(first_checkout)
    assert session.git.get_changed_files(base_ref, first_checkout) == ["proposal.txt"]

    git(parent, "merge", "--ff-only", "origin/proposal")
    assert session.prepare_branch_diff(second) == (str(second_checkout), base_ref)
    assert session.git.get_changed_files(base_ref, first_checkout) == []


def test_autostart_does_not_launch_where_the_redirected_pull_requests_agent_lives(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    pull_request_worktree = tmp_path / "owner_repo_51"
    pull_request_worktree.mkdir()
    panes = [{"id": 6, "title": "code_owner_repo_51", "pane_cwd": str(pull_request_worktree)}]
    session, _worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda _wd, item, **kwargs: pull_request_worktree if item.number == 51 else None,
    )

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    assert (result["status"], result["item_id"], result["pane_id"]) == (
        "already_running",
        "owner/repo#ISSUE-1",
        "terminal_6",
    )
    launch_agent.assert_not_called()


@pytest.mark.parametrize(
    ("pull_request", "instruction"),
    [
        pytest.param(
            {"checks": {HEAD_SHA: [check_run("tests", "FAILURE")]}},
            "has failing checks: tests",
            id="failing_ci",
        ),
        pytest.param(
            {"mergeable": "CONFLICTING", "checks": {HEAD_SHA: [check_run("tests", "SUCCESS")]}},
            "cannot merge cleanly into main (base head base1)",
            id="merge_conflicts",
        ),
        pytest.param(
            {"threads": [thread(comment("reviewer", created=AFTER_PUSH))]},
            None,
            id="review_feedback",
        ),
    ],
)
def test_autostarting_an_issue_with_an_authored_pull_request_repairs_that_pull_request(
    pull_request, instruction, monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), **pull_request)
    session, worktree, ensure, launch_agent, prepare = _authored_session(monkeypatch, tmp_path)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    [state] = GitHubClient().evaluate_pull_requests(
        [("owner/repo", 51)], github_username="testuser", todo_repository="testuser/todos"
    )
    paragraphs = _action_paragraphs()
    worked_on = prepare.call_args.kwargs["item"]
    assert (worked_on.item_type, worked_on.number) == (WorkItemType.PR, 51)
    assert ensure.call_args.args[1] == worked_on
    assert result["cwd"] == str(worktree)
    assert _prompt_arguments()["work"] == state
    if instruction is not None:
        assert instruction in paragraphs
        assert "do not create another pull request" in paragraphs.lower()
    # The result still names the target that was asked for.
    assert result["item_id"] == "owner/repo#ISSUE-1"


@pytest.mark.parametrize(
    ("pr_fields", "instructions"),
    [
        pytest.param(
            {
                "mergeable": "CONFLICTING",
                "checks": {HEAD_SHA: [check_run("tests", "FAILURE")]},
                "threads": [thread(comment("reviewer", created=AFTER_PUSH))],
            },
            (
                "has actionable review feedback",
                "Also resolve the confirmed merge conflicts into main (base head base1)",
                "Also investigate and fix these failing checks: tests.",
            ),
            id="review-conflicts-ci",
        ),
        pytest.param(
            {
                "reviews": [
                    review(
                        "reviewer",
                        "CHANGES_REQUESTED",
                        created=AFTER_PUSH,
                        body="Please rework this.",
                    )
                ]
            },
            (
                "full body of each changes-requested review",
                "mark it resolved with `gh api graphql -f query=",
                "request re-review from each reviewer whose changes-requested review you addressed",
                "report it once as the blocker and stop",
            ),
            id="requested-changes",
        ),
    ],
)
def test_autostart_briefs_the_agent_on_pr_feedback_in_work_order(
    monkeypatch, tmp_path, pr_fields, instructions
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), **pr_fields)
    session, _worktree, _ensure, _launch, _prepare = _authored_session(monkeypatch, tmp_path)

    session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    paragraphs = _action_paragraphs()
    positions = [paragraphs.index(instruction) for instruction in instructions]
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    ("ci", "status"),
    [
        (
            "pending",
            "still without a final CI result (its current head's checks are still running)",
        ),
        (
            "unknown",
            "still without a final CI result (GitHub reports an unknown or unavailable CI status for its current head, which is neither passing nor proof that no checks exist)",
        ),
    ],
    ids=["pending", "unknown"],
)
def test_autostarting_a_pull_request_waiting_for_ci_has_the_agent_watch_its_checks(
    monkeypatch, tmp_path, ci, status
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    checks = [check_run("tests", None, status="IN_PROGRESS")] if ci == "pending" else []
    if ci == "unknown":
        github.ruleset_checks[("owner/repo", "main")] = ["build"]
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), checks={HEAD_SHA: checks})
    session, worktree, ensure, launch_agent, _prepare = _authored_session(monkeypatch, tmp_path)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    checkout = ensure.call_args.args[1]
    assert (checkout.repo, checkout.item_type, checkout.number) == (
        "owner/repo",
        WorkItemType.PR,
        51,
    )
    assert result["cwd"] == str(worktree)
    paragraphs = _action_paragraphs()
    assert status in paragraphs
    assert "wait for its checks to finish" in paragraphs
    assert "If a required check fails on the current head, fix the failure" in paragraphs
    assert "If every required check passes, change nothing" in paragraphs
    assert "--add-assignee" not in paragraphs


@pytest.mark.parametrize(
    ("pr_fields", "fact"),
    [
        ({"state": "MERGED"}, "is already merged."),
        ({"state": "CLOSED"}, "was closed without merging; there is nothing to do."),
        (
            {"review_decision": "APPROVED"},
            "is approved and waiting for a human to merge it; there is nothing to do.",
        ),
        ({}, "is waiting for review; there is nothing to do."),
    ],
    ids=["merged", "closed", "awaiting-merge", "awaiting-review"],
)
def test_autostarting_a_pull_request_with_nothing_to_do_starts_nothing(
    monkeypatch, tmp_path, pr_fields, fact
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request("owner/repo#1", **pr_fields)
    session, _worktree, ensure, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    session.config = replace(session.config, github_username="testuser")
    item = replace(
        _work_item(number=1, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
        url="https://github.com/owner/repo/pull/1",
    )
    session.work_items = [item]
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda _wd, _item, **kwargs: None)

    with pytest.raises(WorkdashControlError) as raised:
        session.code(target="owner/repo#PR-1", agent="pi", autostart=True)

    assert (raised.value.code, raised.value.status) == ("nothing_to_do", HTTPStatus.CONFLICT)
    assert str(raised.value) == f"{item.url} {fact}"
    ensure.assert_not_called()
    launch_agent.assert_not_called()


def test_autostarting_an_issue_closed_by_somebody_elses_pull_request_still_implements_it(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), author="someone-else")
    session, worktree, ensure, launch_agent, prepare = _authored_session(monkeypatch, tmp_path)
    issue = session.work_items[0]
    issue.url = "https://github.com/owner/repo/issues/1"

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    assert prepare.call_args.kwargs["item"] is issue
    assert ensure.call_args.args[1] is issue
    assert result["cwd"] == str(worktree)
    assert (
        "Continue the assigned issue https://github.com/owner/repo/issues/1."
        in _action_paragraphs()
    )


def test_autostart_prefers_the_users_own_pull_request_among_several(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#50", closes=("owner/repo#1",), author="someone-else")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _worktree, _ensure, _launch_agent, prepare = _authored_session(monkeypatch, tmp_path)

    session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    assert prepare.call_args.kwargs["item"].number == 51
    assert "has failing checks: tests" in _action_paragraphs()


@pytest.mark.parametrize("autostart", [False, True])
@pytest.mark.parametrize("target", [None, "owner/other"])
def test_coding_a_todo_protects_its_identity(monkeypatch, tmp_path, autostart, target) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("testuser/todos#7", body=todo_body("owner/other"))
    session, _worktree, _ensure, launch_agent, prepare = _authored_session(monkeypatch, tmp_path)
    session.config = replace(session.config, todo_repository="testuser/todos")
    todo = _work_item(number=7, title="Todo")
    todo.repo = session.config.todo_repository
    todo.todo_target = target
    session.work_items.append(todo)

    session.code(target=format_work_item_id(todo), agent="pi", autostart=autostart)

    assert prepare.call_args.kwargs["item"] is todo
    launched = _prompt_arguments()
    assert launched["todo"] is True
    assert "Fixes testuser/todos#7" not in _action_paragraphs()
    assert "Fixes owner/other#7" not in _action_paragraphs()


@pytest.mark.parametrize(
    "target",
    ["owner/repo", "https://gitlab.com/owner/repo.git", "https://codeberg.org/owner/repo.git"],
)
def test_coding_a_targeted_todo_launches_in_its_checkout_with_the_original_task(
    target, monkeypatch, tmp_path
):
    install_fake_github(monkeypatch).add_issue("testuser/todos#1")
    prepare_prompt = control_module.build_launch_agent_prompt
    session, _, ensure, launch = _coding_session(monkeypatch, tmp_path, [])
    monkeypatch.setattr(control_module, "build_launch_agent_prompt", prepare_prompt)
    session.config = replace(session.config, todo_repository="testuser/todos")
    todo = replace(
        _github_issue("testuser/todos", 1, todo_target=target),
        url="https://github.com/testuser/todos/issues/1",
    )
    session.work_items = [todo]
    checkout = str(tmp_path / "owner_repo_todo_1")
    ensure.return_value = checkout
    body = "Find what makes the test fail intermittently"
    context = MagicMock(return_value={"title": todo.title, "body": body})
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", context)

    result = session.code(target="owner/repo#ISSUE-WT1", agent="pi")

    assert result["cwd"] == launch.call_args.args[0] == checkout
    assert ensure.call_args.args == (str(tmp_path), todo)
    context.assert_called_once_with(todo)
    prompt = _launched_prompt(launch)
    assert {"- repo: testuser/todos", "- number: 1", f"- url: {todo.url}"} <= set(
        prompt.splitlines()
    )
    assert f"- repo: {target}" not in prompt.splitlines()
    assert body in prompt


def test_autostarting_a_review_reads_no_github_state_and_stays_review_only(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    session, _worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    github.add_pull_request(
        "owner/repo#2", author="someone-else", checks={HEAD_SHA: [check_run("tests", "FAILURE")]}
    )
    session.work_items.append(_work_item(number=2, title="Review", item_type=WorkItemType.PR))

    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    session.code(target="owner/repo#CHECK-2", agent="pi", autostart=True)

    prompt = " ".join(_launched_prompt(launch_agent).split())
    assert prompt.startswith("TASK: REVIEW")
    assert (
        "start reviewing the pull request right away without asking for routine confirmation"
        in prompt
    )
    assert "Never edit files, commit, push, or change the pull request." in prompt
    assert "IMPLEMENT" not in prompt and "closing keyword" not in prompt
    assert "coordination workflows" not in prompt
    assert "--add-assignee" not in prompt and "force-push" not in prompt
    assert github.operations == []


def test_autostart_reports_a_failed_work_state_lookup_without_launching(
    monkeypatch, tmp_path
) -> None:
    github = install_fake_github(monkeypatch)
    github.failures["ReadyIssueTree"] = failure("HTTP 502: Bad Gateway")
    session, _worktree, _ensure, launch_agent = _coding_session(monkeypatch, tmp_path, [])

    response = _post_item_action(session, "code", "owner/repo#ISSUE-1", agent="pi", autostart=True)

    assert response.status_int == HTTPStatus.BAD_GATEWAY
    assert response.json["error"]["code"] == "github_error"
    launch_agent.assert_not_called()


def test_autostart_reads_github_outside_the_session_lock(monkeypatch, tmp_path) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    session, _worktree, _ensure, _launch_agent = _coding_session(monkeypatch, tmp_path, [])
    lock_held: list[bool] = []

    def gh(*args, **kwargs):
        lock_held.append(session._lock._is_owned())
        return github.run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", gh)

    session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    assert lock_held
    assert not any(lock_held)


@pytest.mark.parametrize(
    ("body", "autostart", "autoclose"),
    [
        ({}, False, False),
        ({"autostart": None}, False, False),
        ({"autostart": False}, False, False),
        ({"autostart": True}, True, False),
        ({"autostart": True, "autoclose": True}, True, True),
        ({"autostart": True, "autoclose": False}, True, False),
    ],
)
def test_code_api_forwards_boolean_autostart_and_autoclose_defaulting_to_false(
    body, autostart, autoclose
) -> None:
    session = MagicMock()
    session.code.return_value = {"status": "launched"}
    request = _local_control_request(
        "/api/v0/code",
        method="POST",
        content_type="application/json",
        body=json.dumps({"target": "owner/repo#1", **body}).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 200
    session.code.assert_called_once_with(
        target="owner/repo#1", agent=None, autostart=autostart, autoclose=autoclose
    )


def test_code_api_ignores_a_decompose_key_in_the_payload() -> None:
    session = MagicMock()
    session.code.return_value = {"status": "launched"}
    request = _local_control_request(
        "/api/v0/code",
        method="POST",
        content_type="application/json",
        body=json.dumps({"target": "owner/repo#1", "decompose": True}).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 200
    session.code.assert_called_once_with(
        target="owner/repo#1", agent=None, autostart=False, autoclose=False
    )


def test_dispatch_api_ignores_a_decompose_key_in_the_payload() -> None:
    session = MagicMock()
    session.dispatch_once.return_value = {"status": "no_ready_task"}
    request = _local_control_request(
        "/api/v0/dispatch",
        method="POST",
        content_type="application/json",
        body=json.dumps({"scope": "owner/repo", "decompose": True}).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 200
    session.dispatch_once.assert_called_once_with(scope="owner/repo", agent=None)


def test_code_api_ignores_a_take_over_key_in_the_payload() -> None:
    session = MagicMock()
    session.code.return_value = {"status": "launched"}
    request = _local_control_request(
        "/api/v0/code",
        method="POST",
        content_type="application/json",
        body=json.dumps({"target": "owner/repo#1", "take_over": True}).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 200
    session.code.assert_called_once_with(
        target="owner/repo#1", agent=None, autostart=False, autoclose=False
    )


def test_dispatch_api_ignores_a_take_over_key_in_the_payload() -> None:
    session = MagicMock()
    session.dispatch_once.return_value = {"status": "no_ready_task"}
    request = _local_control_request(
        "/api/v0/dispatch",
        method="POST",
        content_type="application/json",
        body=json.dumps({"scope": "owner/repo", "take_over": True}).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 200
    session.dispatch_once.assert_called_once_with(scope="owner/repo", agent=None)


def test_code_api_rejects_autoclose_without_autostart(monkeypatch, tmp_path) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _, _, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    request = _local_control_request(
        "/api/v0/code",
        method="POST",
        content_type="application/json",
        body=json.dumps(
            {"target": "owner/repo#1", "agent": "pi", "autostart": False, "autoclose": True}
        ).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert (response.status_int, json.loads(response.text)["error"]["code"]) == (400, "bad_request")
    launch_agent.assert_not_called()


@pytest.mark.parametrize("value", ["false", "true", 1, 0, [], {}])
@pytest.mark.parametrize("field", ["autostart", "autoclose"])
def test_code_api_rejects_a_non_boolean_flag(field, value) -> None:
    session = MagicMock()
    request = _local_control_request(
        "/api/v0/code",
        method="POST",
        content_type="application/json",
        body=json.dumps({"target": "owner/repo#1", field: value}).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert (response.status_int, json.loads(response.text)["error"]["code"]) == (
        400,
        "bad_request",
    )
    session.code.assert_not_called()


def test_list_api_hides_repositories_without_restricting_explicit_targets(tmp_path) -> None:
    hidden = _github_issue("archive/private", 7)
    hidden_todo = _github_issue(
        "owner/todos", 9, todo_target="git@gitlab.example.com:Platform_Team/import*export.git"
    )
    visible = _github_issue("archives/public", 8)
    items = [hidden, hidden_todo, visible]
    markers = {(WorkItemType.ISSUE, hidden.repo, hidden.number): "*"}
    analysis_path = tmp_path / "analysis.md"
    analysis_path.write_text("# Cached\n")
    backend = MagicMock()
    backend.load_items.return_value = (items, markers)
    backend.analyze_item.return_value = str(analysis_path)
    session = WorkdashSession(
        config=WorkdashConfig(excluded_repositories=["Archive/*", "platform_team/*"]),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    expected_item_ids = [format_work_item_id(item) for item in items]
    expected_markers = markers.copy()

    response = _local_control_request(
        "/api/v0/list",
        method="POST",
        content_type="application/json",
        body=b'{"refresh":true}',
    ).get_response(app)
    assert response.status_int == 200
    listed = json.loads(response.text)["result"]["items"]
    assert [(row["id"], row["suggested"]) for row in listed] == [("archives/public#ISSUE-8", False)]
    assert [format_work_item_id(item) for item in session.work_items] == expected_item_ids
    assert session.suggestion_markers == expected_markers

    response = _local_control_request(
        "/api/v0/analyze",
        method="POST",
        content_type="application/json",
        body=b'{"target":"archive/private#ISSUE-7","agent":"cached"}',
    ).get_response(app)
    assert response.status_int == 200
    assert json.loads(response.text)["result"]["item_id"] == "archive/private#ISSUE-7"
    backend.github_client.fetch_item.assert_not_called()
    backend.analyze_item.assert_called_once_with(hidden, tool="cached")


def _post_item_action(session, action, target, **fields):
    request = _local_control_request(
        f"/api/v0/{action}",
        method="POST",
        content_type="application/json",
        body=json.dumps({"target": target, **fields}).encode(),
    )
    return request.get_response(make_control_app(session))


@pytest.mark.parametrize(
    ("fields", "agent", "group", "agents"),
    [
        pytest.param(
            {"agent": "codex"}, "codex", "repo", ("pi", "claude", "codex"), id="selected-agent"
        ),
        pytest.param({"agent": "codex"}, "codex", "repo", ("codex",), id="analyze-only-config"),
        pytest.param({}, "pi", "repo", ("pi", "claude", "codex"), id="first-agent"),
        pytest.param(
            {"group": "epic"}, "pi", "epic", ("pi", "claude", "codex"), id="requested-tab"
        ),
    ],
)
def test_analyze_api_runs_the_configured_agent(monkeypatch, tmp_path, fields, agent, group, agents):
    item = _work_item(number=1, title="Issue")
    analysis = tmp_path / "analysis.md"
    analysis.write_bytes(b"analysis body\n")
    worktree = str(tmp_path / "owner_repo_1")
    monkeypatch.setattr(control_module, "analysis_worktree", lambda *a, **k: nullcontext(worktree))
    analyze_item = MagicMock(side_effect=[None, str(analysis)])
    analyze_commands = {"pi": "pi", "claude": "claude -p", "codex": "codex exec"}
    session = WorkdashSession(
        config=WorkdashConfig(
            agents={name: AgentConfig(analyze=analyze_commands[name]) for name in agents}
        ),
        backend=SimpleNamespace(
            analyze_item=analyze_item,
            github_client=MagicMock(),
            analysis_cache=AnalysisCache(tmp_path),
        ),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )

    response = _post_item_action(session, "analyze", "owner/repo#ISSUE-1", **fields)

    assert response.status_int == 200
    url = "http://localhost:80/api/items/owner/repo%23ISSUE-1/analysis"
    assert response.json == {
        "ok": True,
        "result": {
            "item_id": "owner/repo#ISSUE-1",
            "agent": agent,
            "path": str(analysis),
            "url": url,
            "markdown_url": url,
            "html_url": url + "/html",
            "cache_used": False,
            "status": "generated",
            "content_type": "text/markdown",
            "file_name": "analysis.md",
            "file_content": base64.b64encode(b"analysis body\n").decode(),
        },
    }
    assert analyze_item.call_args_list == [
        call(item, tool="cached"),
        call(item, tool=agent, cwd=worktree, zellij_session="workdash-main", group=group),
    ]


def test_code_api_launches_the_selected_agent(monkeypatch, tmp_path):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, worktree, _, launch_agent = _coding_session(monkeypatch, tmp_path, [])

    response = _post_item_action(session, "code", "owner/repo#ISSUE-1", agent="pi")

    assert response.status_int == 200
    assert response.json == {
        "ok": True,
        "result": {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "session": "workdash-main",
            "agent": "pi",
            "cwd": str(worktree),
            "pane_title": "code_owner_repo_1",
            "pane_id": "terminal_30",
            "tab_name": None,
        },
    }
    launch_agent.assert_called_once_with(
        str(worktree),
        "PROMPT",
        agent_command_tokens=["pi"],
        zellij_session="workdash-main",
        group="repo",
    )


@pytest.mark.parametrize(
    ("action", "target", "repo", "number", "item_type", "item_id", "worktree_name"),
    [
        pytest.param(
            "analyze",
            "other/tool#7",
            "other/tool",
            7,
            WorkItemType.ISSUE,
            "other/tool#ISSUE-7",
            "other_tool_7",
            id="analyze-issue",
        ),
        pytest.param(
            "code",
            "owner/repo#ISSUE-99",
            "owner/repo",
            99,
            WorkItemType.ISSUE,
            "owner/repo#ISSUE-99",
            "owner_repo_99",
            id="code-issue",
        ),
        pytest.param(
            "terminal",
            "https://github.com/owner/repo/issues/42",
            "owner/repo",
            42,
            WorkItemType.ISSUE,
            "owner/repo#ISSUE-42",
            "owner_repo_42",
            id="terminal-issue",
        ),
        pytest.param(
            "code",
            "owner/repo#REVIEW-5",
            "owner/repo",
            5,
            WorkItemType.PR,
            "owner/repo#CHECK-5",
            "owner_repo_5",
            id="code-pr-id",
        ),
        pytest.param(
            "code",
            "https://github.com/owner/repo/pull/5",
            "owner/repo",
            5,
            WorkItemType.PR,
            "owner/repo#CHECK-5",
            "owner_repo_5",
            id="code-pr-url",
        ),
    ],
)
def test_actions_use_items_outside_the_dashboard_without_including_them(
    monkeypatch, tmp_path, action, target, repo, number, item_type, item_id, worktree_name
):
    visible_item = _work_item(number=1, title="Visible issue")
    item = replace(
        _work_item(number=5, title="Other work", item_type=item_type), repo=repo, number=number
    )
    config = WorkdashConfig(
        workdir=str(tmp_path),
        agents={"pi": AgentConfig(launch="pi"), "codex": AgentConfig(analyze="codex exec")},
    )
    github = MagicMock()
    github.fetch_item.return_value = item
    backend = WorkdashBackend(
        config=config,
        github_client=github,
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included-items.json"),
    )
    worktree = str(tmp_path / worktree_name)
    prepare = MagicMock(return_value=worktree)
    install_worktree_fake(monkeypatch, prepare)
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *a, **k: None)
    monkeypatch.setattr(control_module, "get_merge_base", lambda *a, **k: None)
    monkeypatch.setattr(control_module, "build_launch_agent_prompt", lambda *a, **k: "PROMPT")
    monkeypatch.setattr(
        control_module, "analysis_worktree", lambda *a, **k: nullcontext(prepare(*a, **k))
    )
    analysis = tmp_path / "analysis.md"
    analysis.write_text("# Analysis\n")
    analyze = MagicMock(side_effect=[None, str(analysis)])
    monkeypatch.setattr(backend, "analyze_item", analyze)
    terminal = MagicMock(
        return_value=SimpleNamespace(
            session="workdash-main",
            cwd=worktree,
            pane_title=f"terminal_{worktree_name}",
            pane_id="terminal_23",
        )
    )
    monkeypatch.setattr(control_module, "launch_terminal_context", terminal)
    panes = []

    def launch(cwd, *_args, **_kwargs):
        title = f"code_{worktree_name}"
        panes.append({"id": 30, "title": title, "pane_cwd": cwd})
        return SimpleNamespace(pane_id="terminal_30", pane_title=title, cwd=cwd, session=None)

    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: panes)
    monkeypatch.setattr(control_module.agent_execution.executor, "launch", launch)
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[visible_item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )

    fields = {"analyze": {"agent": "codex"}, "code": {"agent": "pi"}}
    response = _post_item_action(session, action, target, **fields.get(action, {}))

    assert response.status_int == 200, response.text
    assert response.json["ok"] is True
    result = response.json["result"]
    assert result["item_id"] == item_id
    if action == "analyze":
        analyze.assert_called_with(
            item, tool="codex", cwd=worktree, zellij_session="workdash-main", group="tool"
        )
    elif action == "code":
        assert result["status"] == "launched"
        assert [pane["pane_cwd"] for pane in panes] == [worktree]
    else:
        terminal.assert_called_once_with(worktree, zellij_session="workdash-main", group="repo")
    github.fetch_item.assert_called_once_with(
        repo, number, github_username=config.github_username, todo_repository=config.todo_repository
    )
    assert prepare.call_count == 1
    assert prepare.call_args.args == (str(tmp_path), item)
    assert [row["id"] for row in session.list_items()["items"]] == ["owner/repo#ISSUE-1"]
    assert backend.included_items_store.load() == []


@pytest.mark.parametrize(
    ("target", "hidden"),
    [
        pytest.param("owner/repo#42", False, id="issue-number"),
        pytest.param("owner/repo#ISSUE-42", False, id="issue-id"),
        pytest.param("owner/repo#42", True, id="hidden-by-closing-pr"),
    ],
)
def test_terminal_resolves_issue_references(monkeypatch, tmp_path, target, hidden):
    item = replace(
        _work_item(number=1, title="Issue"),
        number=42,
        url="https://github.com/owner/repo/issues/42",
    )
    pull_request = replace(
        _work_item(number=5, title="Fix it", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
        closing_issue_numbers=(42,),
    )
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = item
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=backend,
        work_items=[pull_request] if hidden else [],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    worktree = str(tmp_path / "owner_repo_42")
    prepare = MagicMock(return_value=worktree)
    launch = MagicMock(
        return_value=SimpleNamespace(
            session="workdash-main",
            cwd=worktree,
            pane_title="terminal_owner_repo_42",
            pane_id="terminal_23",
        )
    )
    monkeypatch.setattr(control_module, "ensure_worktree", prepare)
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)

    response = _post_item_action(session, "terminal", target)

    assert response.status_int == 200, response.text
    assert response.json["ok"] is True
    assert response.json["result"]["item_id"] == "owner/repo#ISSUE-42"
    assert backend.github_client.fetch_item.call_args.args == ("owner/repo", 42)
    assert prepare.call_args.args == (str(tmp_path), item)
    assert prepare.call_count == 1
    launch.assert_called_once_with(worktree, zellij_session="workdash-main", group="repo")


def _terminal_group_session(monkeypatch, tmp_path):
    item = _work_item(number=1, title="Issue")
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = item
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    worktree = str(tmp_path / "owner_repo_1")
    monkeypatch.setattr(control_module, "ensure_worktree", MagicMock(return_value=worktree))
    launch = MagicMock(
        return_value=SimpleNamespace(
            session="workdash-main",
            cwd=worktree,
            pane_title="terminal_owner_repo_1",
            pane_id="terminal_23",
        )
    )
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)
    return session, backend, worktree, launch


def test_terminal_defaults_group_to_the_project_name(monkeypatch, tmp_path):
    session, _, worktree, launch = _terminal_group_session(monkeypatch, tmp_path)

    session.terminal(target="owner/repo#1")

    launch.assert_called_once_with(worktree, zellij_session="workdash-main", group="repo")


def test_terminal_forwards_an_explicit_group(monkeypatch, tmp_path):
    session, _, worktree, launch = _terminal_group_session(monkeypatch, tmp_path)

    session.terminal(target="owner/repo#1", group="epic")

    launch.assert_called_once_with(worktree, zellij_session="workdash-main", group="epic")


def test_terminal_rejects_a_blank_group_before_looking_up_item(monkeypatch, tmp_path):
    session, backend, _, launch = _terminal_group_session(monkeypatch, tmp_path)

    with pytest.raises(control_module.WorkdashControlError) as error:
        session.terminal(target="owner/repo#1", group="  ")

    assert error.value.code == "bad_request"
    backend.github_client.fetch_item.assert_not_called()
    launch.assert_not_called()


def test_terminal_api_forwards_group_and_rejects_invalid_group():
    session = MagicMock()
    session.terminal.return_value = {"status": "launched"}
    app = make_control_app(session)
    for group, status in [("epic", 200), ("", 400), ([], 400)]:
        request = _local_control_request(
            "/api/v0/terminal",
            method="POST",
            content_type="application/json",
            body=json.dumps({"target": "owner/repo#1", "group": group}).encode(),
        )
        assert request.get_response(app).status_int == status
    session.terminal.assert_called_once_with(target="owner/repo#1", group="epic")


def test_terminal_resolves_an_unlisted_targeted_todo_not_the_targets_issue(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("testuser/todos#42", body=todo_body("owner/repo"))
    github.add_issue("owner/repo#42")
    session = _ready_session(tmp_path)
    lookup = MagicMock(wraps=session.backend.github_client.fetch_item)
    monkeypatch.setattr(session.backend.github_client, "fetch_item", lookup)
    worktree = str(tmp_path / "owner_repo_todo_42")
    prepare = MagicMock(return_value=worktree)
    launch = MagicMock(
        return_value=SimpleNamespace(
            session="workdash-main", cwd=worktree, pane_title="Todo", pane_id="terminal_23"
        )
    )
    monkeypatch.setattr(control_module, "ensure_worktree", prepare)
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)

    response = _post_item_action(session, "terminal", "owner/repo#ISSUE-WT42")

    assert response.status_int == 200, response.text
    result = response.json["result"]
    assert (result["item_id"], result["cwd"], result["pane_id"]) == (
        "owner/repo#ISSUE-WT42",
        worktree,
        "terminal_23",
    )
    assert [called.args for called in lookup.call_args_list] == [("testuser/todos", 42)]
    assert prepare.call_count == 1
    workdir, item = prepare.call_args.args
    assert workdir == str(tmp_path)
    assert (item.repo, item.number, item.todo_target) == ("testuser/todos", 42, "owner/repo")
    launch.assert_called_once_with(worktree, zellij_session="workdash-main", group="repo")
    assert session.work_items == []


def test_terminal_does_not_launch_when_todo_checkout_conflicts(monkeypatch, tmp_path):
    session = _ready_session(tmp_path)
    todo = _github_issue("testuser/todos", 1, todo_target="https://codeberg.org/owner/repo.git")
    session.work_items.append(todo)
    clone = tmp_path / "owner_repo"
    clone.mkdir()
    marker = clone / "work.txt"
    marker.write_text("local changes")

    def run(cmd, *, cwd, **kwargs):
        assert cwd == clone
        match cmd:
            case ["git", "rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{clone}\n")
            case ["git", "config", "--local", "--get", "remote.origin.url"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/owner/repo.git\n"
                )
            case _:
                pytest.fail(f"Unexpected command against the unrelated clone: {cmd}")

    monkeypatch.setattr(subprocess, "run", run)
    launch = MagicMock()
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)

    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        session.terminal(target="owner/repo#ISSUE-WT1")

    launch.assert_not_called()
    assert marker.read_text() == "local changes"


def test_terminal_reuses_matching_todo_worktree_when_main_clone_is_unrelated(tmp_path, monkeypatch):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    main = workdir / "owner_repo"
    worktree = workdir / "owner_repo_todo_110"
    source = tmp_path / "source"
    target = "https://codeberg.org/owner/repo.git"
    for path, origin in ((main, "https://github.com/owner/repo.git"), (source, target)):
        subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", origin], cwd=path, check=True)
    (source / "work.txt").write_text("todo work")
    subprocess.run(["git", "add", "work.txt"], cwd=source, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "initial",
        ],
        cwd=source,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "worktree", "add", "-b", "wt-110", str(worktree)],
        cwd=source,
        check=True,
        capture_output=True,
    )
    (main / "work.txt").write_text("other repository work")
    (worktree / "work.txt").write_text("uncommitted todo work")
    pulls = []
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: pulls.append(path))

    session = _ready_session(workdir)
    session.work_items.append(
        replace(_github_issue("testuser/todos", 1, todo_target=target), number=110)
    )
    launch = MagicMock(
        return_value=SimpleNamespace(
            cwd=str(worktree), session="workdash-main", pane_title="Todo", pane_id="terminal_23"
        )
    )
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)

    assert session.terminal(target="owner/repo#ISSUE-WT110")["cwd"] == str(worktree)

    launch.assert_called_once_with(str(worktree), zellij_session="workdash-main", group="repo")
    assert pulls == [worktree]
    assert (main / "work.txt").read_text() == "other repository work"
    assert (worktree / "work.txt").read_text() == "uncommitted todo work"
    assert subprocess.check_output(
        ["git", "remote", "get-url", "origin"], cwd=main, text=True
    ).strip() == ("https://github.com/owner/repo.git")
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=main, text=True) == (
        "?? work.txt\n"
    )


@pytest.mark.parametrize(
    ("target", "github_item", "error", "status"),
    [
        ("owner/repo#banana", _work_item(number=1, title="Issue"), "invalid_target", 400),
        ("owner/repo#404", None, "unknown_item", 404),
        (
            "owner/repo#5",
            _work_item(number=5, title="PR", item_type=WorkItemType.PR),
            "unsupported_item_type",
            400,
        ),
        ("owner/repo#ISSUE-77", RuntimeError("GitHub unavailable"), "github_error", 502),
    ],
    ids=["malformed", "missing", "wrong-kind", "outage"],
)
def test_terminal_api_rejects_unusable_targets_before_preparing_a_worktree(
    monkeypatch, target, github_item, error, status
):
    backend = MagicMock()
    if isinstance(github_item, RuntimeError):
        backend.github_client.fetch_item.side_effect = github_item
    else:
        backend.github_client.fetch_item.return_value = github_item
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    prepare = MagicMock()
    monkeypatch.setattr(control_module, "ensure_worktree", prepare)

    response = _post_item_action(session, "terminal", target)

    assert response.status_int == status
    assert response.json["ok"] is False
    assert response.json["error"]["code"] == error
    prepare.assert_not_called()


def test_analyze_uses_the_cached_analysis_of_an_item_fetched_from_github(tmp_path) -> None:
    analysis_path = tmp_path / "analysis.md"
    analysis_path.write_text("# Cached\n")
    item = _github_issue("other/tool", 7)
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = item
    backend.analysis_cache.load_analysis.return_value = "# Cached\n"
    backend.analyze_item.return_value = str(analysis_path)
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(analyze="pi")}),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )

    result = session.analyze(target="other/tool#7")

    assert (result["item_id"], result["cache_used"]) == ("other/tool#ISSUE-7", True)
    # Only the cache is read; no analysis agent runs.
    backend.analyze_item.assert_called_once_with(item, tool="cached")


def _github_issue(repo: str, number: int, *, todo_target: str | None = None) -> WorkItem:
    item = _work_item(number=number, title="From GitHub")
    item.repo = repo
    item.todo_target = todo_target
    return item


@pytest.mark.parametrize(
    ("target", "github_item", "code", "message"),
    [
        (
            "owner/repo#PR-WT5",
            None,
            "invalid_target",
            "'owner/repo#PR-WT5' is not a Workdash item ID, an owner/repo#NUMBER issue, "
            "or a GitHub issue or pull request URL.",
        ),
        (
            "owner/repo#5",
            _work_item(number=5, title="A PR", item_type=WorkItemType.PR),
            "unsupported_item_type",
            "owner/repo#5 is a pull request; use owner/repo#PR-5.",
        ),
        (
            "owner/repo#CHECK-5",
            _work_item(number=5, title="An issue"),
            "unsupported_item_type",
            "owner/repo#5 is an issue; use owner/repo#ISSUE-5.",
        ),
        (
            # The todo issue exists, but it targets another repository.
            "owner/repo#ISSUE-WT5",
            _github_issue("testuser/todos", 5, todo_target="other/repo"),
            "unknown_item",
            "No accessible GitHub issue or pull request matches 'owner/repo#ISSUE-WT5'.",
        ),
    ],
)
def test_explicit_targets_are_checked_against_what_github_reports(
    target, github_item, code, message
) -> None:
    backend = MagicMock()
    backend.github_client.fetch_item.return_value = github_item
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )

    with pytest.raises(control_module.WorkdashControlError) as error:
        session.terminal(target=target)

    assert (error.value.code, str(error.value)) == (code, message)
    assert session.work_items == []


def test_api_rejects_non_localhost_remote_addr() -> None:
    session = MagicMock()
    app = make_control_app(session)
    response = Request.blank(
        "/api/v0/list",
        method="POST",
        environ={"REMOTE_ADDR": "203.0.113.1"},
        headers={"X-Forwarded-For": "127.0.0.1", "X-Workdash": version("workdash")},
    ).get_response(app)

    assert response.status_int == 403
    session.list_items.assert_not_called()
    assert response.json == {
        "ok": False,
        "error": {
            "code": "forbidden",
            "message": "Workdash server does not accept this source IP.",
        },
    }


def test_listeners_share_sources_and_stop_all_sockets_and_threads(monkeypatch, tmp_path) -> None:
    import socket
    from http.client import HTTPConnection

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(control_module, "SERVER_PORT", port)
    monkeypatch.setattr(
        client_module.urllib.request,
        "urlopen",
        client_module.urllib.request.build_opener(
            client_module.urllib.request.ProxyHandler({})
        ).open,
    )
    create_todo = MagicMock(side_effect=AssertionError("denied request executed a todo"))

    hosts = ("127.0.0.1", "127.0.0.2", "127.0.0.3")
    session = WorkdashSession(
        config=WorkdashConfig(
            listens=(
                f"{hosts[0]}@127.0.0.18",
                f"{hosts[1]}@127.0.0.0/29",
                f"{hosts[2]}@127.0.0.21",
            ),
        ),
        backend=SimpleNamespace(
            github_client=SimpleNamespace(create_todo=create_todo),
            analysis_cache=AnalysisCache(tmp_path),
        ),
        work_items=[_work_item(number=1, title="Shared item")],
        suggestion_markers={},
        zellij_session="project",
        primary_address=(hosts[0], port),
    )
    server = app_module.WorkdashControlServer(session)
    server.start()
    httpds, threads = list(server._httpds), list(server._threads)
    try:
        for host in hosts:
            for source, status in (
                (hosts[1], 200),
                (hosts[2], 200),
                ("127.0.0.18", 200),
                ("127.0.0.21", 200),
                ("127.0.0.6", 200),
                ("127.0.0.9", 403),
            ):
                connection = HTTPConnection(host, port, timeout=2, source_address=(source, 0))
                try:
                    connection.request(
                        "POST",
                        "/api/v0/list",
                        "{}",
                        {"Content-Type": "application/json", "X-Workdash": version("workdash")},
                    )
                    response = connection.getresponse()
                    assert response.status == status
                    envelope = json.loads(response.read())
                    if status == 200:
                        assert envelope["ok"] is True
                        [item] = envelope["result"]["items"]
                        assert (item["id"], item["title"]) == ("owner/repo#ISSUE-1", "Shared item")
                    else:
                        assert envelope["error"]["code"] == "forbidden"
                finally:
                    connection.close()
            denied = HTTPConnection(host, port, timeout=2, source_address=("127.0.0.9", 0))
            try:
                denied.request(
                    "POST",
                    "/api/v0/todo",
                    '{"text":"not allowed"}',
                    {
                        "Content-Type": "application/json",
                        "X-Workdash": version("workdash"),
                        "X-Forwarded-For": "127.0.0.1",
                        "Forwarded": "for=127.0.0.1",
                    },
                )
                response = denied.getresponse()
                assert response.status == 403
                assert json.loads(response.read())["error"]["code"] == "forbidden"
            finally:
                denied.close()
        # The real urllib client reaches both hostname and alternate-IP listeners.
        list_workdash_panes = MagicMock()
        monkeypatch.setattr(launcher_module.zellij, "list_workdash_panes", list_workdash_panes)
        for host in ("localhost", hosts[1]):
            client = client_module.WorkdashControlClient(host)
            result = client.request("list")
            assert result["items"][0]["id"] == "owner/repo#ISSUE-1"
            assert client.request("info", {"panes": "none"}) == {
                "session": "project",
                "version": version("workdash"),
                "primary_address": f"{hosts[0]}:{port}",
                "addresses": [f"{address}:{port}" for address in hosts],
                "session_id": None,
                "socket_namespace": None,
                "pane_id": None,
            }
        list_workdash_panes.assert_not_called()
        create_todo.assert_not_called()
    finally:
        server.stop()
    assert all(not thread.is_alive() for thread in threads)
    assert all(httpd.socket.fileno() == -1 for httpd in httpds)
    for host in hosts:
        with socket.socket() as replacement:
            replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            replacement.bind((host, port))


def test_starting_the_server_starts_autoclose_and_stopping_it_ends_its_worker() -> None:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Shared item")],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", port),
    )
    server = app_module.WorkdashControlServer(session)

    server.start()
    worker = session.autoclose._worker
    assert worker is not None and worker.is_alive()
    tmpdir_worker = session.tmpdir_cleaner._worker
    assert tmpdir_worker is not None and tmpdir_worker.is_alive()

    server.stop()
    worker.join(timeout=5)
    assert not worker.is_alive()
    tmpdir_worker.join(timeout=5)
    assert not tmpdir_worker.is_alive()


def test_shutdown_waits_for_inflight_autodispatch_start(monkeypatch) -> None:
    import errno
    import socket
    import threading
    from queue import SimpleQueue

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", port),
    )
    entered, release, start_returned = Event(), Event(), Event()
    start_autodispatch = session.start_autodispatch

    def delayed_start(**kwargs):
        entered.set()
        assert release.wait(5)
        result = start_autodispatch(**kwargs)
        start_returned.set()
        return result

    dispatch_release = Event()

    def dispatch(**kwargs):
        assert dispatch_release.wait(5)
        return {"status": "no_ready_task"}

    def bind_error():
        with socket.socket() as replacement:
            replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                replacement.bind(("127.0.0.1", port))
            except OSError as error:
                return error.errno
        return None

    shutdown_phases = SimpleQueue()
    response_finished = Event()
    teardown_observations = []
    stop_autodispatch = session.stop_autodispatch_sessions
    drain_requests = app_module._ThreadedWSGIServer.drain_requests
    shutdown_request = app_module.WSGIServer.shutdown_request
    process_request = app_module._ThreadedWSGIServer.process_request
    admitted = SimpleQueue()

    def observe_admission(httpd, request, address):
        process_request(httpd, request, address)
        admitted.put((request, address[1]))

    def observe_drain(httpd):
        shutdown_phases.put("drain")
        drain_requests(httpd)

    def observe_response_end(httpd, request):
        shutdown_request(httpd, request)
        if request is action_socket:
            response_finished.set()

    def observe_teardown():
        teardown_observations.append(
            (start_returned.is_set(), response_finished.is_set(), bind_error())
        )
        shutdown_phases.put("teardown")
        stop_autodispatch()

    monkeypatch.setattr(app_module._ControlRequestHandler, "timeout", 0.5)
    monkeypatch.setattr(app_module._ThreadedWSGIServer, "drain_requests", observe_drain)
    monkeypatch.setattr(app_module._ThreadedWSGIServer, "process_request", observe_admission)
    monkeypatch.setattr(app_module.WSGIServer, "shutdown_request", observe_response_end)
    monkeypatch.setattr(session, "stop_autodispatch_sessions", observe_teardown)
    monkeypatch.setattr(session, "start_autodispatch", delayed_start)
    monkeypatch.setattr(session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, session)
    server = app_module.WorkdashControlServer(session)
    server.start()
    results = []
    request = threading.Thread(
        target=lambda: results.append(
            client_module.WorkdashControlClient(f"127.0.0.1:{port}").request(
                "autodispatch", {"scope": "owner/repo"}, timeout=5
            )
        ),
        daemon=True,
    )
    stop = threading.Thread(target=server.stop, daemon=True)
    stalled = []
    action_socket = None
    request.start()
    try:
        assert entered.wait(5)
        action_socket, _ = admitted.get(timeout=5)
        for data in (
            b"",
            b"POST /api/v0/list HTTP/1.0\r\nContent-Type: application/json\r\nX-Workdash:",
        ):
            connection = socket.create_connection(("127.0.0.1", port), timeout=5)
            stalled.append(connection)
            connection.sendall(data)
            assert admitted.get(timeout=5)[1] == connection.getsockname()[1]
        stop.start()
        assert shutdown_phases.get(timeout=5) == "drain", "teardown skipped the request drain"
        assert bind_error() == errno.EADDRINUSE
        for connection in stalled:
            assert connection.recv(1) == b""
        assert not start_returned.is_set()
        assert not teardown_observations
        release.set()
        stop.join(5)
        assert not stop.is_alive(), "shutdown waited for a stalled client to disconnect"
    finally:
        release.set()
        for connection in stalled:
            connection.close()
        request.join(5)
        if stop.ident is None:
            stop.start()
        stop.join(5)
        sessions = session.autodispatch_sessions()
        dispatch_release.set()
        stop_autodispatch()
    assert not request.is_alive() and not stop.is_alive()
    assert teardown_observations == [(True, True, errno.EADDRINUSE)]
    assert bind_error() is None
    assert results[0]["id"] == sessions[0]["id"]
    assert sessions[0]["status"] == "stopped"


def test_json_upload_can_pause_after_headers(monkeypatch) -> None:
    import socket
    from http.client import HTTPResponse
    from time import sleep

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        address = probe.getsockname()
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Upload test item")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=address,
    )
    headers_received = Event()
    get_environ = app_module._ControlRequestHandler.get_environ

    def observe_headers(handler):
        environ = get_environ(handler)
        headers_received.set()
        return environ

    header_timeout = 0.25
    monkeypatch.setattr(app_module._ControlRequestHandler, "timeout", header_timeout)
    monkeypatch.setattr(app_module._ControlRequestHandler, "get_environ", observe_headers)
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        with socket.create_connection(address, timeout=5) as connection:
            connection.sendall(
                (
                    f"POST /api/v0/list HTTP/1.0\r\nX-Workdash: {session.version}\r\n"
                    "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{"
                ).encode()
            )
            assert headers_received.wait(5)
            sleep(2 * header_timeout)
            connection.sendall(b"}")
            with HTTPResponse(connection) as response:
                response.begin()
                assert response.status == 200
                assert json.load(response)["result"]["items"][0]["title"] == "Upload test item"
    finally:
        server.stop()


def test_slow_artifact_download_outlasts_header_timeout(tmp_path, monkeypatch) -> None:
    import socket
    from http.client import HTTPResponse
    from time import sleep

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        address = probe.getsockname()
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=address,
    )
    artifacts = tmp_path / ".workdash"
    artifacts.mkdir()
    payload = b"artifact contents\n" * (256 * 1024)
    (artifacts / "report.bin").write_bytes(payload)
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, tmp_path),
    )
    accept = app_module._ThreadedWSGIServer.get_request

    def accept_with_small_send_buffer(httpd):
        connection, peer = accept(httpd)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32 * 1024)
        return connection, peer

    header_timeout = 0.25
    monkeypatch.setattr(
        app_module._ThreadedWSGIServer, "get_request", accept_with_small_send_buffer
    )
    monkeypatch.setattr(app_module._ControlRequestHandler, "timeout", header_timeout)
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        with socket.socket() as connection:
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
            connection.settimeout(5)
            connection.connect(address)
            connection.sendall(
                b"GET /api/items/owner/repo%23ISSUE-1/files/.workdash/report.bin HTTP/1.0\r\n\r\n"
            )
            with HTTPResponse(connection) as response:
                response.begin()
                assert response.status == 200
                # The artifact cannot fit in the socket buffers while the client pauses.
                sleep(2 * header_timeout)
                assert response.read() == payload
    finally:
        server.stop()


def test_listener_bind_failure_releases_all_earlier_sockets(monkeypatch) -> None:
    import errno
    import socket

    failing_host = "127.0.0.3"
    bound = []
    make_server = app_module.make_server

    def record_server(host, port, app, **kwargs):
        httpd = make_server(host, port, app, **kwargs)
        bound.append(httpd)
        return httpd

    monkeypatch.setattr(app_module, "make_server", record_server)
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.3", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        server = app_module.WorkdashControlServer(
            MagicMock(
                primary_address=("127.0.0.1", port),
                listeners=(
                    ("127.0.0.2", ("192.0.2.1",)),
                    (failing_host, ("192.0.2.2",)),
                ),
            ),
        )
        with pytest.raises(RuntimeError, match=f"{failing_host}:{port}") as error:
            server.start()
        assert "Cannot bind Workdash server" in str(error.value)
        assert "another Workdash server" in str(error.value)
        assert "WORKDASH_HOST" in str(error.value)
        assert isinstance(error.value.__cause__, OSError)
        assert error.value.__cause__.errno == errno.EADDRINUSE
        assert len(bound) == 2
        assert all(httpd.socket.fileno() == -1 for httpd in bound)
        for host in ("127.0.0.1", "127.0.0.2"):
            with socket.socket() as replacement:
                replacement.bind((host, port))
        server.stop()


def test_duplicate_extra_listener_fails_and_releases_sockets() -> None:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = app_module.WorkdashControlServer(
        MagicMock(
            primary_address=("127.0.0.1", port),
            listeners=(("127.0.0.2", ("192.0.2.1",)), ("127.0.0.2", ("192.0.2.2",))),
        ),
    )
    try:
        with pytest.raises(RuntimeError, match="127.0.0.2") as error:
            server.start()
        assert f"127.0.0.2:{port}" in str(error.value)
        assert "WORKDASH_HOST" in str(error.value)
        for host in ("127.0.0.1", "127.0.0.2"):
            with socket.socket() as replacement:
                replacement.bind((host, port))
    finally:
        server.stop()


def test_wildcard_listener_is_rejected_and_closed() -> None:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = app_module.WorkdashControlServer(
        MagicMock(primary_address=("127.0.0.1", port), listeners=(("0.0.0.0", ("192.0.2.1",)),))
    )
    with pytest.raises(RuntimeError, match="Cannot bind Workdash server"):
        server.start()
    with socket.socket() as replacement:
        replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        replacement.bind(("127.0.0.1", port))


@pytest.mark.parametrize("body", [b"not json", b'{"ok":false}', b'{"ok":true,"result":[]}'])
def test_client_names_selected_host_for_invalid_responses(monkeypatch, body) -> None:
    response = MagicMock()
    response.__enter__.return_value.read.return_value = body
    response.__enter__.return_value.geturl.return_value = "http://dashboard.lan:8765/api/v0/list"
    urlopen = MagicMock(return_value=response)
    monkeypatch.setattr(client_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(control_module.WorkdashControlError, match="dashboard.lan:8765") as error:
        client_module.WorkdashControlClient("dashboard.lan").request("list", {"refresh": True})
    assert error.value.code == "invalid_response"
    request = urlopen.call_args.args[0]
    assert request.get_header("X-workdash") == version("workdash")
    assert request.full_url == "http://dashboard.lan:8765/api/v0/list"
    assert json.loads(request.data) == {"refresh": True}


def test_client_refuses_a_reply_redirected_away_from_the_selected_host(monkeypatch) -> None:
    reply = MagicMock()
    reply.geturl.return_value = "http://dashboard.example:8765/api/v0/away"
    reply.read.return_value = b'{"ok": true, "result": {"items": []}}'
    requested = []

    def open_reply(request, timeout=None):
        requested.append(request.full_url)
        return nullcontext(reply)

    monkeypatch.setattr(
        client_module.urllib.request,
        "build_opener",
        lambda *args, **kwargs: SimpleNamespace(open=open_reply),
    )
    with pytest.raises(control_module.WorkdashControlError, match="redirected") as error:
        client_module.WorkdashControlClient("127.0.0.1").request("list")
    assert error.value.code == "invalid_response"
    assert requested == ["http://127.0.0.1:8765/api/v0/list"]

    # The same reply is accepted once it answers the URL that was asked for.
    reply.geturl.return_value = requested[0]
    assert client_module.WorkdashControlClient("127.0.0.1").request("list") == {"items": []}


@pytest.mark.parametrize(
    "status", [HTTPStatus.OK, HTTPStatus.SERVICE_UNAVAILABLE], ids=["answer", "refusal"]
)
def test_client_reports_a_reply_cut_short(monkeypatch, status) -> None:
    import http.client
    import io
    import urllib.error

    def open_url(request, timeout=None):
        # A reply that promises more body than the server sends before it closes.
        wire = f'HTTP/1.1 {int(status)} {status.phrase}\r\nContent-Length: 100\r\n\r\n{{"ok":'
        reply = http.client.HTTPResponse(
            SimpleNamespace(makefile=lambda *_: io.BytesIO(wire.encode()))
        )
        reply.begin()
        reply.url = request.full_url
        if reply.status != int(HTTPStatus.OK):
            raise urllib.error.HTTPError(request.full_url, reply.status, reply.reason, {}, reply)
        return reply

    monkeypatch.setattr(
        client_module.urllib.request,
        "build_opener",
        lambda *args, **kwargs: SimpleNamespace(open=open_url),
    )
    with pytest.raises(
        control_module.WorkdashControlError,
        match="127.0.0.1:8765 returned an incomplete or invalid",
    ) as error:
        client_module.WorkdashControlClient("127.0.0.1").request("show_config")
    assert error.value.code == "invalid_response"


def test_client_preserves_api_errors_and_names_selected_host(monkeypatch) -> None:
    import io
    import urllib.error

    failure = urllib.error.HTTPError(
        "http://dashboard.lan:8765/api/v0/list",
        403,
        "Forbidden",
        {},
        io.BytesIO(b'{"ok":false,"error":{"code":"forbidden","message":"Denied"}}'),
    )
    monkeypatch.setattr(client_module.urllib.request, "urlopen", MagicMock(side_effect=failure))
    with pytest.raises(
        control_module.WorkdashControlError, match="dashboard.lan:8765.*Denied"
    ) as error:
        client_module.WorkdashControlClient("dashboard.lan").request("list")
    assert error.value.status == 403
    assert error.value.code == "forbidden"
    assert error.value.__cause__ is failure


def test_client_names_selected_host_when_unreachable(monkeypatch) -> None:
    failure = ConnectionRefusedError("connection refused")
    monkeypatch.setattr(client_module.urllib.request, "urlopen", MagicMock(side_effect=failure))
    with pytest.raises(control_module.WorkdashControlError, match="dashboard.lan:8765") as error:
        client_module.WorkdashControlClient("dashboard.lan").request("list")
    assert error.value.status == 503
    assert error.value.code == "server_unreachable"
    assert error.value.__cause__ is failure


def test_probe_answers_without_waiting_for_the_session_lock(monkeypatch) -> None:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda session: [])
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="project",
        zellij_session_id="test-instance",
        zellij_socket_namespace="test-namespace",
        dashboard_pane_id="3",
        primary_address=("127.0.0.1", port),
    )
    server = app_module.WorkdashControlServer(session)
    real_build_opener = client_module.urllib.request.build_opener
    opened = []

    def spy_build_opener(*args, **kwargs):
        opener = real_build_opener(*args, **kwargs)
        real_open = opener.open

        def open_spy(request, timeout=None):
            opened.append(request)
            return real_open(request, timeout=timeout)

        opener.open = open_spy
        return opener

    monkeypatch.setattr(client_module.urllib.request, "build_opener", spy_build_opener)
    server.start()
    try:
        with session._lock:
            assert probe_dashboard_session(f"127.0.0.1:{port}") == {
                "session": "project",
                "session_id": "test-instance",
                "socket_namespace": "test-namespace",
                "pane_id": "3",
                "primary_address": f"127.0.0.1:{port}",
            }
        request = opened[0]
        assert request.get_method() == "POST"
        assert request.full_url == f"http://127.0.0.1:{port}/api/v0/info"
        assert json.loads(request.data) == {"panes": "none"}
    finally:
        server.stop()


def test_probe_refuses_a_server_that_is_not_a_dashboard(monkeypatch) -> None:
    import socket
    import threading
    from wsgiref.simple_server import make_server

    monkeypatch.setattr(control_module.time, "sleep", lambda seconds: None)

    def not_workdash(environ, start_response):
        start_response("200 OK", [("Content-Type", "application/json")])
        return [b'{"ok": true, "result": {"panes": []}}']

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    httpd = make_server("127.0.0.1", port, not_workdash)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(WorkdashControlError):
            probe_dashboard_session(f"127.0.0.1:{port}")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_show_config_api_reports_session_agents_and_primary_address(monkeypatch):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1:19876")
    session = WorkdashSession(
        config=WorkdashConfig(
            agents={
                "codex": AgentConfig(analyze="codex exec", launch="codex"),
                "claude": AgentConfig(analyze="claude -p", launch="claude"),
                "pi": AgentConfig(launch="pi --model 'custom model'"),
            },
            conversational_agent="pi",
            workdir="~/configured-workdir",
        ),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    request = _local_control_request(
        "/api/v0/show-config",
        method="POST",
        content_type="application/json",
        body=b"{}",
    )

    response = request.get_response(app)

    assert response.status_int == 200
    payload = response.json
    assert payload["ok"] is True
    assert payload["result"] == {
        "agents": {"analyze": ["codex", "claude"], "code": ["codex", "claude", "pi"]},
        "conversational_agent_command": ["pi", "--model", "custom model"],
        "editors": [],
        "server": {"host": "127.0.0.1", "port": 18765},
        "workdir": "~/configured-workdir",
    }


def test_control_server_checks_loopback_alias_sources():
    import errno
    import socket
    from http.client import HTTPConnection

    sources = (("127.0.0.2", 200), ("127.0.0.3", 403))
    for source, _ in sources:
        with socket.socket() as probe:
            try:
                probe.bind((source, 0))
            except OSError as error:
                if error.errno != errno.EADDRNOTAVAIL:
                    raise
                pytest.skip(f"loopback alias {source} is not available")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    host = "127.0.0.1"
    session = WorkdashSession(
        config=WorkdashConfig(listens=(f"{host}@127.0.0.2",)),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Isolated")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=(host, port),
    )
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        for source, status in sources:
            connection = HTTPConnection(host, port, timeout=2, source_address=(source, 0))
            try:
                connection.request(
                    "POST",
                    "/api/v0/list",
                    "{}",
                    {"Content-Type": "application/json", "X-Workdash": version("workdash")},
                )
                response = connection.getresponse()
                assert response.status == status
                if status == 200:
                    assert json.loads(response.read())["result"]["items"][0]["id"] == (
                        "owner/repo#ISSUE-1"
                    )
            finally:
                connection.close()
    finally:
        server.stop()


def test_two_control_servers_route_cli_by_address(monkeypatch, capsys):
    import socket

    import workdash.workdash as cli

    ports = []
    servers = []
    try:
        for number in (1, 2):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            assert port not in ports
            ports.append(port)
            item = replace(_work_item(number=number, title=f"Server {number}"), analysis="Cached")
            session = WorkdashSession(
                config=WorkdashConfig(),
                backend=MagicMock(),
                work_items=[item],
                suggestion_markers={},
                zellij_session=None,
                primary_address=("127.0.0.1", port),
            )
            server = app_module.WorkdashControlServer(session)
            server.start()
            servers.append(server)
        monkeypatch.setenv("WORKDASH_HOST", f"127.0.0.1:{ports[1]}")
        for number, host_flag in ((2, []), (1, ["--host", f"127.0.0.1:{ports[0]}"])):
            port = ports[number - 1]
            assert cli.main([*host_flag, "list", "--json"]) == 0
            item = json.loads(capsys.readouterr().out)["items"][0]
            assert item["title"] == f"Server {number}"
            assert item["analysis_url"] == (
                f"http://127.0.0.1:{port}/api/items/owner/repo%23ISSUE-{number}/analysis"
            )
            config = client_module.WorkdashControlClient(f"127.0.0.1:{port}").request("show-config")
            assert config["server"] == {"host": "127.0.0.1", "port": port}
    finally:
        for server in servers:
            server.stop()


def test_explicit_host_only_client_uses_default_port(monkeypatch, capsys):
    import socket
    import urllib.request

    import workdash.workdash as cli

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv("WORKDASH_HOST", f"127.0.0.1:{port}")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Default port")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", port),
    )
    server = app_module.WorkdashControlServer(session)
    server.start()
    real_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    requested = []

    def redirect(request, timeout=None):
        requested.append(request.full_url)
        with real_opener.open(
            urllib.request.Request(
                request.full_url.replace("127.0.0.1:8765", f"127.0.0.1:{port}"),
                data=request.data,
                headers=dict(request.header_items()),
                method=request.method,
            )
        ) as response:
            raw = response.read()
        reply = MagicMock()
        reply.__enter__.return_value = reply
        reply.read.return_value = raw
        reply.geturl.return_value = request.full_url
        return reply

    # A loopback address bypasses the environment proxy, so the client opens the
    # request through a proxy-free opener rather than urlopen.
    monkeypatch.setattr(
        client_module.urllib.request,
        "build_opener",
        lambda *args, **kwargs: SimpleNamespace(open=redirect),
    )
    try:
        assert cli.main(["--host", "127.0.0.1", "list", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["items"][0]["title"] == "Default port"
        assert requested == ["http://127.0.0.1:8765/api/v0/list"]
    finally:
        server.stop()


@pytest.mark.parametrize("host_only", [True, False])
def test_local_non_loopback_primary_accepts_default_client(monkeypatch, host_only):
    import socket
    from ipaddress import ip_address

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        try:
            route.connect(("192.0.2.1", 80))
            host = route.getsockname()[0]
        except OSError:
            pytest.skip("no local IPv4 network route")
    if ip_address(host).is_loopback:
        pytest.skip("no non-loopback IPv4 address")
    with socket.socket() as probe:
        probe.bind((host, 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(control_module, "SERVER_PORT", port)
    monkeypatch.setenv("WORKDASH_HOST", host if host_only else f"{host}:{port}")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Local network")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=(host, port),
    )
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        result = client_module.WorkdashControlClient().request("list")
        assert result["items"][0]["title"] == "Local network"
    finally:
        server.stop()


def test_selected_primary_accepts_itself_but_not_an_unlisted_peer():
    import errno
    import socket
    from http.client import HTTPConnection

    host = "127.0.0.2"
    unlisted = "127.0.0.3"
    for peer in (unlisted, host):
        with socket.socket() as probe:
            try:
                probe.bind((peer, 0))
            except OSError as error:
                if error.errno != errno.EADDRNOTAVAIL:
                    raise
                pytest.skip(f"loopback alias {peer} is unavailable")
            port = probe.getsockname()[1]
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Work")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=(host, port),
    )
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        for peer, status in ((host, 200), (unlisted, 403)):
            connection = HTTPConnection(host, port, timeout=2, source_address=(peer, 0))
            try:
                connection.request(
                    "POST",
                    "/api/v0/list",
                    "{}",
                    {"Content-Type": "application/json", "X-Workdash": version("workdash")},
                )
                response = connection.getresponse()
                assert response.status == status
                envelope = json.loads(response.read())
                if status == 200:
                    assert envelope["result"]["items"][0]["id"] == "owner/repo#ISSUE-1"
                else:
                    assert envelope["error"]["code"] == "forbidden"
            finally:
                connection.close()
    finally:
        server.stop()


def test_wildcard_primary_is_rejected_without_opening_listeners():
    import socket

    with socket.socket() as probe:
        probe.bind(("0.0.0.0", 0))
        port = probe.getsockname()[1]
    server = app_module.WorkdashControlServer(
        MagicMock(primary_address=("0.0.0.0", port), listeners=(("127.0.0.2", ("192.0.2.1",)),))
    )
    with pytest.raises(RuntimeError, match="Wildcard listener binds"):
        server.start()
    assert not server._httpds


def test_grouped_code_preserves_existing_claim_and_reports_actual_tab(monkeypatch, tmp_path):
    panes = [
        {"id": 4, "title": "code_owner_repo_1", "pane_cwd": "/elsewhere", "tab_name": "actual"}
    ]
    session, _, _, launch = _coding_session(monkeypatch, tmp_path, panes)
    result = session.code(target="owner/repo#ISSUE-1", group="requested")
    assert result["status"] == "already_running"
    assert result["tab_name"] == "actual"
    launch.assert_not_called()


def test_code_api_forwards_group_and_rejects_invalid_group():
    session = MagicMock()
    session.code.return_value = {"status": "launched"}
    app = make_control_app(session)
    for group, status in [("epic", 200), ("", 400), ([], 400)]:
        request = _local_control_request(
            "/api/v0/code",
            method="POST",
            content_type="application/json",
            body=json.dumps({"target": "owner/repo#1", "group": group}).encode(),
        )
        assert request.get_response(app).status_int == status
    session.code.assert_called_once_with(
        target="owner/repo#1", agent=None, autostart=False, group="epic", autoclose=False
    )


def test_review_api_forwards_group_and_rejects_invalid_group():
    session = MagicMock()
    session.review.return_value = {"status": "started"}
    app = make_control_app(session)
    for group, status in [("epic", 200), ("", 400), ([], 400)]:
        request = _local_control_request(
            "/api/v0/review",
            method="POST",
            content_type="application/json",
            body=json.dumps({"target": "owner/repo#1", "group": group}).encode(),
        )
        assert request.get_response(app).status_int == status
    session.review.assert_called_once_with(
        target="owner/repo#1", agent=None, background=True, group="epic"
    )


def test_grouped_code_forwards_group_and_reports_live_tab(monkeypatch, tmp_path):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    panes = []
    session, _, _, launch = _coding_session(monkeypatch, tmp_path, panes)
    launch.side_effect = lambda repo, prompt, **kwargs: (
        panes.append({"id": 30, "title": "code_owner_repo_1", "pane_cwd": repo, "tab_name": "epic"})
        or SimpleNamespace(
            session=None, pane_id="terminal_30", pane_title="code_owner_repo_1", cwd=repo
        )
    )
    result = session.code(target="owner/repo#ISSUE-1", group="epic")
    assert launch.call_args.kwargs["group"] == "epic"
    assert result["status"] == "launched"
    assert result["tab_name"] == "epic"


def test_code_defaults_group_to_the_project_name(monkeypatch, tmp_path):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _, _, launch = _coding_session(monkeypatch, tmp_path, [])
    result = session.code(target="owner/repo#ISSUE-1", agent="pi")
    assert launch.call_args.kwargs["group"] == "repo"
    assert result["status"] == "launched"


def test_code_rejects_blank_group_before_looking_up_item():
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    with pytest.raises(control_module.WorkdashControlError) as error:
        session.code(target="owner/repo#1", group="  ")
    assert error.value.code == "bad_request"
    session.backend.github_client.fetch_item.assert_not_called()


def _pin_test_worktree(stack, path):
    if path is None:
        return None
    fd = control_module.os.open(path, control_module.os.O_RDONLY | control_module.os.O_DIRECTORY)
    stack.callback(control_module.os.close, fd)
    return path, fd


@pytest.mark.parametrize(
    ("filename", "content_type", "encoding", "compression"),
    [
        ("image.svgz", "image/svg+xml", "gzip", "gzip"),
        ("image.svg.bz2", "application/x-bzip2", None, "bzip2"),
        ("image.svg.xz", "application/x-xz", None, "xz"),
        ("archive.tar.gz", "application/gzip", None, "gzip"),
        ("data.unknownworkdash.gz", "application/gzip", None, "gzip"),
        ("archive.tar.bz2", "application/x-bzip2", None, "bzip2"),
    ],
)
def test_compressed_item_file_response(
    tmp_path, monkeypatch, filename, content_type, encoding, compression
):
    import bz2
    import gzip
    import lzma

    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    artifacts.mkdir(parents=True)
    original = b"artifact contents"
    compressor = {"bzip2": bz2, "gzip": gzip, "xz": lzma}[compression]
    compressed = compressor.compress(original)
    (artifacts / filename).write_bytes(compressed)
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    app = make_control_app(session)
    path = f"/api/items/owner/repo%23ISSUE-1/files/.workdash/{filename}"
    response = Request.blank(path, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(app)
    assert response.status_int == 200
    assert response.content_type == content_type
    policy = {
        words[0]: words[1:]
        for directive in response.headers["Content-Security-Policy"].split(";")
        if (words := directive.split())
    }
    assert policy == {
        "sandbox": [],
        "default-src": ["'none'"],
        "img-src": ["http:", "https:", "data:"],
        "style-src": ["'unsafe-inline'"],
    }
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers.get("Content-Encoding") == encoding
    assert response.body == compressed
    assert compressor.decompress(response.body) == original


@pytest.mark.parametrize("symlinked_worktree", [False, True])
def test_item_files_http_confinement(tmp_path, monkeypatch, symlinked_worktree):
    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    artifacts.mkdir(parents=True)
    (artifacts / "review.md").write_text("real review")
    (artifacts / "nested").mkdir()
    (artifacts / "nested" / "review.md").write_text("nested review")
    (worktree / "secret").write_text("secret")
    (artifacts / "escape").symlink_to(worktree / "secret")
    (artifacts / "escape-dir").symlink_to(worktree)
    (artifacts / "root-alias").symlink_to(".")
    (artifacts / "alias").symlink_to(artifacts / "review.md")
    (artifacts / "alias.md").symlink_to("review.md")
    (artifacts / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
    (artifacts / "data.unknownworkdash").write_bytes(b"\x00\xff")
    (artifacts / "nested-alias").symlink_to("nested")
    (artifacts / "nested" / "relative-alias").symlink_to("../review.md")
    (artifacts / "chain").symlink_to("nested/relative-alias")
    (artifacts / "nested" / "escape").symlink_to("../../secret")
    (artifacts / "chain-escape").symlink_to("nested/escape")
    (artifacts / "loop").symlink_to("loop")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    worktree_path = worktree
    if symlinked_worktree:
        worktree_path = tmp_path / "checkout-link"
        worktree_path.symlink_to(worktree, target_is_directory=True)
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree_path),
    )
    app = make_control_app(session)

    def get(path, method="GET", peer="127.0.0.1", header=version("workdash")):
        headers = {"X-Workdash": header} if header is not None else {}
        request = Request.blank(path, method=method, headers=headers)
        request.environ["REMOTE_ADDR"] = peer
        return request.get_response(app)

    base = "/api/items/owner/repo%23ISSUE-1/files/"
    response = get(base + ".workdash/review.md")
    assert response.status_int == 200 and response.text == "real review", response.text
    assert response.content_type == "text/markdown"
    assert get(base + ".workdash/nested/review.md").text == "nested review"
    for name, body, media_type in (
        ("alias.md", b"real review", "text/markdown"),
        ("image.png", b"\x89PNG\r\n\x1a\n\x00\xff", "image/png"),
        ("data.unknownworkdash", b"\x00\xff", "application/octet-stream"),
    ):
        response = get(base + ".workdash/" + name)
        assert response.status_int == 200
        assert response.body == body
        assert response.content_type == media_type
    for header in (None, "wrong"):
        response = get(base + ".workdash/review.md", header=header)
        assert response.status_int == 200
        assert response.body == b"real review"
    assert get(base + ".workdash/alias").text == "real review"
    assert get(base + ".workdash/nested-alias/relative-alias").text == "real review"
    assert get(base, header=None).json["result"]["entries"] == [
        "alias",
        "alias.md",
        "chain",
        "data.unknownworkdash",
        "image.png",
        "nested",
        "nested-alias",
        "review.md",
        "root-alias",
    ]
    for path in (
        ".workdash/../secret",
        ".workdash/%2e%2e/secret",
        "secret",
        ".workdash/escape",
        ".workdash/escape-dir/secret",
        ".workdash/root-alias",
        "/etc/passwd",
    ):
        response = get(base + path)
        assert response.status_int in (403, 404), path
        assert response.json["ok"] is False, path

    for path in (".workdash/../secret", ".workdash/..%252fsecret"):
        response = get(base + path, header=None)
        assert response.status_int == 404, path
        assert response.json == {
            "ok": False,
            "error": {"code": "not_found", "message": "Artifact not found."},
        }, path
    assert get(base, method="POST").status_int == 405
    assert get(base, peer="192.0.2.7").status_int == 403
    session.backend.github_client.fetch_item.return_value = None
    assert get("/api/items/owner/repo%23ISSUE-2/files/").status_int == 404
    monkeypatch.setattr(
        control_module, "existing_worktree_path", lambda *args, pinned, git, **kwargs: None
    )
    assert get(base).status_int == 404
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    (artifacts / "review.md").unlink()
    (artifacts / "escape").unlink()
    (artifacts / "escape-dir").unlink()
    (artifacts / "root-alias").unlink()
    (artifacts / "alias").unlink()
    (artifacts / "alias.md").unlink()
    (artifacts / "image.png").unlink()
    (artifacts / "data.unknownworkdash").unlink()
    (artifacts / "nested-alias").unlink()
    (artifacts / "chain").unlink()
    (artifacts / "chain-escape").unlink()
    (artifacts / "loop").unlink()
    (artifacts / "nested" / "escape").unlink()
    (artifacts / "nested" / "relative-alias").unlink()
    (artifacts / "nested" / "review.md").unlink()
    (artifacts / "nested").rmdir()
    artifacts.rmdir()
    assert get(base).status_int == 404
    artifacts.symlink_to(tmp_path)
    assert get(base).status_int in (403, 404)


@pytest.mark.parametrize("component", ["file", "alias-target", "directory", "root", "listing"])
def test_item_files_reject_symlink_substitution(tmp_path, monkeypatch, component):
    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    directory = artifacts / "nested"
    directory.mkdir(parents=True)
    (directory / "review.md").write_text("safe")
    (artifacts / "alias").symlink_to("nested/review.md")
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    (outside / "nested" / "review.md").write_text("secret")
    (outside / "review.md").write_text("secret")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    app = make_control_app(session)

    original_open = control_module.os.open
    original_read = Path.read_bytes
    original_iterdir = Path.iterdir
    replaced = False

    def replace():
        nonlocal replaced
        if replaced:
            return
        replaced = True
        target = {
            "file": directory / "review.md",
            "alias-target": directory / "review.md",
            "directory": directory,
            "root": artifacts,
            "listing": artifacts,
        }[component]
        destination = {
            "file": outside / "review.md",
            "alias-target": outside / "review.md",
            "directory": outside,
            "root": outside,
            "listing": outside,
        }[component]
        target.rename(target.with_name(target.name + ".old"))
        target.symlink_to(destination)

    def open_with_replacement(path, flags, *args, **kwargs):
        name = {
            "file": "review.md",
            "alias-target": "review.md",
            "directory": "nested",
            "root": ".workdash",
            "listing": ".workdash",
        }[component]
        if path == name and kwargs.get("dir_fd") is not None:
            replace()
        return original_open(path, flags, *args, **kwargs)

    def read_with_replacement(path):
        replace()
        return original_read(path)

    def list_with_replacement(path):
        replace()
        return original_iterdir(path)

    monkeypatch.setattr(control_module.os, "open", open_with_replacement)
    monkeypatch.setattr(Path, "read_bytes", read_with_replacement)
    monkeypatch.setattr(Path, "iterdir", list_with_replacement)
    suffix = {
        "listing": "",
        "alias-target": ".workdash/alias",
    }.get(component, ".workdash/nested/review.md")
    request = _local_control_request(
        f"/api/items/owner/repo%23ISSUE-1/files/{suffix}",
    )
    response = request.get_response(app)
    assert replaced
    assert response.status_int == 404
    assert "secret" not in response.text


@pytest.mark.parametrize("suffix", ["", ".workdash/review.md"])
def test_item_files_reject_worktree_symlink_substitution(tmp_path, monkeypatch, suffix):
    worktree = tmp_path / "checkout"
    (worktree / ".workdash").mkdir(parents=True)
    (worktree / ".workdash" / "review.md").write_text("safe")
    outside = tmp_path / "outside"
    (outside / ".workdash").mkdir(parents=True)
    (outside / ".workdash" / "review.md").write_text("secret")
    (outside / ".workdash" / "outside-only.txt").write_text("secret")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    original_open = control_module.os.open

    def open_with_replacement(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if path == worktree:
            worktree.rename(tmp_path / "original")
            worktree.symlink_to(outside)
        return fd

    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    monkeypatch.setattr(control_module.os, "open", open_with_replacement)
    app = make_control_app(session)
    request = _local_control_request(
        f"/api/items/owner/repo%23ISSUE-1/files/{suffix}",
    )
    response = request.get_response(app)
    assert response.status_int in (200, 404)
    assert "secret" not in response.text
    if not suffix and response.status_int == 200:
        assert "outside-only.txt" not in response.json["result"]["entries"]
        assert response.json["result"]["entries"] == ["review.md"]


def test_item_files_listing_validates_pinned_entries_after_replacement(tmp_path, monkeypatch):
    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    artifacts.mkdir(parents=True)
    (worktree / "secret").write_text("secret")
    (artifacts / "escape").symlink_to(worktree / "secret")
    (artifacts / "safe").write_text("safe")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    original_listdir = control_module.os.listdir

    def list_with_replacement(fd):
        artifacts.rename(worktree / ".workdash-old")
        artifacts.mkdir()
        (artifacts / "escape").write_text("harmless")
        (artifacts / "safe").write_text("safe")
        return original_listdir(fd)

    monkeypatch.setattr(control_module.os, "listdir", list_with_replacement)
    app = make_control_app(session)
    request = _local_control_request("/api/items/owner/repo%23ISSUE-1/files/")
    response = request.get_response(app)
    assert (worktree / ".workdash-old").is_dir()
    assert response.status_int == 404 or response.json["result"]["entries"] == ["safe"]


def test_item_files_listing_rejects_directory_substitution(tmp_path, monkeypatch):
    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    nested = artifacts / "nested"
    nested.mkdir(parents=True)
    (nested / "review.md").write_text("safe")
    (artifacts / "alias").symlink_to("nested/review.md")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "review.md").write_text("secret")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    original_open = control_module.os.open
    replaced = False

    def open_with_replacement(path, flags, *args, **kwargs):
        nonlocal replaced
        if path == "nested" and kwargs.get("dir_fd") is not None and not replaced:
            replaced = True
            nested.rename(artifacts / "old")
            nested.symlink_to(outside)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(control_module.os, "open", open_with_replacement)
    app = make_control_app(session)
    request = _local_control_request("/api/items/owner/repo%23ISSUE-1/files/")
    response = request.get_response(app)
    assert replaced
    assert "alias" not in response.json["result"]["entries"]


def test_item_files_list_and_read_from_issue_worktree(tmp_path):
    checkout = tmp_path / "owner_repo_1"
    subprocess.run(["git", "init", "-q", "-b", "issue-1", str(checkout)], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        cwd=checkout,
        check=True,
    )
    artifacts = checkout / ".workdash"
    artifacts.mkdir()
    (artifacts / "review.md").write_text("Review contents")
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Issue")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    base = "/api/items/owner/repo%23ISSUE-1/files/"
    listing = Request.blank(base, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(app)
    assert listing.status_int == 200
    assert listing.json["result"]["entries"] == ["review.md"]
    artifact = Request.blank(
        base + ".workdash/review.md", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert artifact.status_int == 200
    assert artifact.text == "Review contents"


@pytest.mark.parametrize("symlinked_worktree", [False, True])
def test_item_files_resolve_shared_pr_and_targeted_todo_worktrees(
    tmp_path, monkeypatch, symlinked_worktree
):
    resolve = Path.resolve

    def resolve_without_fd_path(self, *args, **kwargs):
        if self.parent == Path("/dev/fd"):
            return self
        return resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_without_fd_path)
    pr = replace(
        _work_item(number=2, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
        closing_issue_numbers=(1,),
    )
    todo = replace(_work_item(number=3, title="Todo"), repo="owner/todos", todo_target="owner/repo")
    for name, content in (("owner_repo_1", "shared"), ("owner_repo_todo_3", "todo")):
        path = tmp_path / name
        path.mkdir()
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(path),
                "remote",
                "add",
                "origin",
                "https://github.com/owner/repo.git",
            ],
            check=True,
        )
        (path / ".workdash").mkdir()
        (path / ".workdash" / "artifact.txt").write_text(content)
        if symlinked_worktree:
            target = tmp_path / (name + "-target")
            path.rename(target)
            path.symlink_to(target, target_is_directory=True)
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path), todo_repository="owner/todos"),
        backend=MagicMock(),
        work_items=[pr, todo],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    for item_id, expected in (("owner/repo%23PR-2", "shared"), ("owner/repo%23ISSUE-WT3", "todo")):
        request = _local_control_request(
            f"/api/items/{item_id}/files/.workdash/artifact.txt",
        )
        response = request.get_response(app)
        assert response.status_int == 200
        assert response.text == expected


@pytest.mark.parametrize("base", [None, "other/repo", "owner/repo", "ambiguous"])
def test_item_files_verify_legacy_fork_checkout(tmp_path, local_checkout_git, base):
    git = local_checkout_git
    origin = tmp_path / "origin"
    git(origin, "branch", "feature")
    fork = tmp_path / "fork_repo"
    (tmp_path / "owner_repo").rename(fork)
    git(fork, "remote", "set-url", "origin", str(origin))
    git(fork, "fetch", "origin")
    git(fork, "remote", "set-url", "origin", "https://github.com/fork/repo.git")
    checkout = tmp_path / "fork_repo_2"
    git(fork, "worktree", "add", "-b", "feature", str(checkout), "origin/feature")
    (checkout / ".workdash").mkdir()
    (checkout / ".workdash/review.md").write_text("Review contents")
    pr = _work_item(number=2, title="PR", item_type=WorkItemType.PR)
    backend = MagicMock()
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=backend,
        work_items=[pr],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    url = "/api/items/owner/repo%23PR-2/files/.workdash/review.md"

    if base:
        git(
            fork,
            "remote",
            "add",
            "upstream",
            f"https://github.com/{'owner/repo' if base == 'ambiguous' else base}.git",
        )
    if base == "ambiguous":
        other = tmp_path / "another_repo_2"
        git(tmp_path, "init", str(other))
        git(other, "remote", "add", "origin", "https://github.com/another/repo.git")
        git(other, "remote", "add", "upstream", "https://github.com/owner/repo.git")
    response = _local_control_request(url).get_response(app)
    assert response.status_int == (200 if base == "owner/repo" else 404)
    if base == "owner/repo":
        assert response.body == b"Review contents"
    backend.github_client.fetch_worktree_head.assert_not_called()


@pytest.mark.parametrize("suffix", ["", ".workdash/artifact.txt"])
def test_item_files_reject_worktree_replacement_after_resolution(tmp_path, monkeypatch, suffix):
    checkout = tmp_path / "owner_repo_1"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "remote",
            "add",
            "origin",
            "https://github.com/owner/repo.git",
        ],
        check=True,
    )
    (checkout / ".workdash").mkdir()
    (checkout / ".workdash" / "artifact.txt").write_text("safe")
    outside = tmp_path / "outside"
    (outside / ".workdash").mkdir(parents=True)
    (outside / ".workdash" / "artifact.txt").write_text("secret")
    (outside / ".workdash" / "outside-only.txt").write_text("secret")
    subprocess.run(["git", "init", "-q", str(outside)], check=True)
    subprocess.run(
        ["git", "-C", str(outside), "remote", "add", "origin", "https://github.com/owner/repo.git"],
        check=True,
    )
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    original = control_module.existing_worktree_path

    def replace_after_resolution(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result is not None and result[0] == checkout
        checkout.rename(tmp_path / "old")
        checkout.symlink_to(outside)
        return result

    monkeypatch.setattr(control_module, "existing_worktree_path", replace_after_resolution)
    app = make_control_app(session)
    request = _local_control_request(
        f"/api/items/owner/repo%23ISSUE-1/files/{suffix}",
    )
    response = request.get_response(app)
    assert response.status_int in (200, 404)
    assert "secret" not in response.text
    if not suffix and response.status_int == 200:
        assert "outside-only.txt" not in response.json["result"]["entries"]
        assert response.json["result"]["entries"] == ["artifact.txt"]


def test_item_files_pins_worktree_before_git_validation(tmp_path, monkeypatch):
    from workdash.git import GitHelper

    checkout = tmp_path / "owner_repo_1"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "remote",
            "add",
            "origin",
            "https://github.com/owner/repo.git",
        ],
        check=True,
    )
    (checkout / ".workdash").mkdir()
    (checkout / ".workdash" / "artifact.txt").write_text("safe")
    outside = tmp_path / "outside"
    (outside / ".workdash").mkdir(parents=True)
    (outside / ".workdash" / "artifact.txt").write_text("secret")
    original = GitHelper.worktree_proves_item
    descriptors = []

    def replace_during_validation(self, candidate, item, *, directory, **kwargs):
        descriptors.append(int(directory.name))
        checkout.rename(tmp_path / "old")
        checkout.symlink_to(outside)
        return original(self, candidate, item, directory=directory, **kwargs)

    monkeypatch.setattr(GitHelper, "worktree_proves_item", replace_during_validation)
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    request = _local_control_request(
        "/api/items/owner/repo%23ISSUE-1/files/.workdash/artifact.txt",
    )
    response = request.get_response(app)
    assert response.status_int in (200, 404)
    assert "secret" not in response.text
    assert descriptors
    for fd in descriptors:
        with pytest.raises(OSError):
            control_module.os.fstat(fd)


@pytest.mark.parametrize("autostart", [False, True])
def test_coding_authored_pr_uses_linked_issue_analysis_and_claim(monkeypatch, tmp_path, autostart):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, worktree, ensure, launch, prepare = _authored_session(monkeypatch, tmp_path)
    issue = session.work_items[0]
    issue.analysis = "issue analysis"
    pr = _work_item(number=2, title="PR", item_type=WorkItemType.PR)
    pr.number = 51
    pr.kind = WorkItemKind.AUTHORED_PR
    pr.analysis = "pr analysis"
    session.work_items.append(pr)

    result = session.code(target="owner/repo#PR-51", agent="pi", autostart=autostart)
    assert result["item_id"] == "owner/repo#ISSUE-1"
    assert prepare.call_args.kwargs["analysis_path"] == session.analysis_url(issue)
    checkout = ensure.call_args.args[1]
    assert prepare.call_args.kwargs["item"] is checkout
    assert (checkout.repo, checkout.item_type, checkout.number) == (
        "owner/repo",
        WorkItemType.PR if autostart else WorkItemType.ISSUE,
        51 if autostart else 1,
    )
    if autostart:
        session.git.branch_tracks_repository.assert_called_with(worktree, "pr-branch", "owner/repo")
    assert ("has failing checks: tests" in _action_paragraphs()) == autostart
    assert github.operations.count("ReadyPullRequests") == int(autostart)

    repeated = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=autostart)

    assert (repeated["status"], repeated["pane_id"]) == ("already_running", result["pane_id"])
    launch.assert_called_once()


def test_coding_shared_worktree_does_not_report_the_requested_agent(monkeypatch, tmp_path):
    import workdash.repo_worktree as repo_worktree

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",))
    session, worktree, _ensure, launch, _prepare = _authored_session(monkeypatch, tmp_path)
    monkeypatch.setattr(session.backend.github_client, "clone_repository", MagicMock())
    worktree.rmdir()
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    session.git.find_worktree_for_branch.return_value = None
    session.git.local_branch_exists.return_value = False
    session.git.worktree_proves_item.return_value = True

    session.git.create_worktree.side_effect = lambda _main, path, *_args, **_kwargs: path.mkdir()
    session.config = replace(
        session.config, agents={**session.config.agents, "claude": AgentConfig(launch="claude")}
    )
    session.work_items.append(
        replace(
            _work_item(number=1, title="PR", item_type=WorkItemType.PR),
            number=51,
            kind=WorkItemKind.AUTHORED_PR,
            closing_issue_numbers=(1,),
        )
    )

    first = session.code(target="owner/repo#PR-51", agent="pi")
    second = session.code(target="owner/repo#ISSUE-1", agent="claude")

    assert (first["status"], first["agent"], first["item_id"], first["cwd"]) == (
        "launched",
        "pi",
        "owner/repo#ISSUE-1",
        str(worktree),
    )
    assert (second["status"], second["pane_id"], second["agent"]) == (
        "already_running",
        first["pane_id"],
        None,
    )
    launch.assert_called_once()


def _take_over_session(monkeypatch, tmp_path, panes=None):
    """A coding session whose Zellij reports ``panes``; one unsupervised pane by default."""

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    worktree = tmp_path / "owner_repo_1"
    if panes is None:
        panes = [{"id": 7, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)}]
    session, worktree, _ensure, launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, panes
    )
    closed = []

    def close(_session, pane_id):
        closed.append(pane_id)
        panes[:] = [pane for pane in panes if f"terminal_{pane['id']}" != pane_id]

    monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close)
    return session, worktree, panes, closed, launch_agent


def _supervise_pane(session, worktree, pane_id, item):
    """Register a pane with the autoclose supervisor, as a confirmed launch would."""
    session.autoclose.supervise(
        session=session.zellij_session,
        pane_id=f"terminal_{pane_id}",
        pane_title=f"code_{worktree.name}",
        item=item,
        repo_path=str(worktree),
        launched_at=datetime.now(UTC),
    )


def _resumed_target(monkeypatch, session, worktree):
    """A resumed PR target whose checkout claim paths hold the item worktree."""
    from workdash.autodispatch import _ResumedPullRequestTarget
    from workdash.work_state import WorkAction

    issue = session.work_items[0]
    pr = replace(
        _work_item(number=25, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
    )
    monkeypatch.setattr(
        control_module,
        "autostart_briefing",
        lambda item, **kwargs: (item, None, WorkAction.ADDRESS_REVIEW),
    )
    selection = SimpleNamespace(
        claim_paths=(worktree,),
        path=worktree,
        exists=worktree.exists,
        protect_merge=lambda _head, **_kwargs: nullcontext("unpublished"),
        resolve=lambda **kwargs: repo_worktree.PreparedWorktree(worktree, session.git),
        verify=lambda: None,
        refresh=lambda: None,
        verify_selected_root_branch=lambda: None,
        has_unpublished_work=lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(session, "_select_resumed_checkout", lambda _target, **kwargs: selection)
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", lambda _pr: ("issue-1", issue.repo)
    )
    return _ResumedPullRequestTarget(issue, pr, explicit=False)


def test_code_take_over_closes_the_existing_pane_and_launches_a_supervised_replacement(
    monkeypatch, tmp_path
):
    session, _worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)
    supervise = MagicMock()
    monkeypatch.setattr(session.autoclose, "supervise", supervise)

    result = session.code(
        target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=True, take_over=True
    )

    assert result["status"] == "launched"
    assert closed == ["terminal_7"]
    assert [pane["id"] for pane in panes] == [30]
    assert supervise.call_args.kwargs["pane_id"] == result["pane_id"]
    launch_agent.assert_called_once()


def test_code_without_take_over_keeps_the_existing_pane(monkeypatch, tmp_path):
    session, _worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=True)

    assert (result["status"], result["pane_id"]) == ("already_running", "terminal_7")
    assert closed == []
    assert [pane["id"] for pane in panes] == [7]
    launch_agent.assert_not_called()


def test_code_take_over_lookup_failure_leaves_the_existing_pane(monkeypatch, tmp_path):
    session, _worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)

    def boom(_item):
        raise RuntimeError("transient GitHub failure")

    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", boom)

    with pytest.raises(RuntimeError, match="transient GitHub failure"):
        session.code(
            target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=True, take_over=True
        )

    assert closed == []
    assert [pane["id"] for pane in panes] == [7]
    launch_agent.assert_not_called()


def test_code_take_over_respects_a_supervised_pane_launched_while_reading_github(
    monkeypatch, tmp_path
):
    session, worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path, [])

    def launch_context(_item):
        # Another session opens a supervised pane on the worktree during the lookups.
        panes.append({"id": 8, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)})
        _supervise_pane(session, worktree, 8, session.work_items[0])
        return {}

    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", launch_context)

    result = session.code(
        target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=True, take_over=True
    )

    assert (result["status"], result["pane_id"]) == ("already_running", "terminal_8")
    assert closed == []
    assert [pane["id"] for pane in panes] == [8]
    launch_agent.assert_not_called()


def test_dispatch_once_take_over_replaces_an_orphaned_pane_on_the_target_worktree(
    monkeypatch, tmp_path
):
    session, _worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)
    supervise = MagicMock()
    monkeypatch.setattr(session.autoclose, "supervise", supervise)

    result = session._dispatch_once(scope="owner/repo", agent="pi", take_over=True)

    assert result["status"] == "launched"
    assert closed == ["terminal_7"]
    assert [pane["id"] for pane in panes] == [30]
    assert supervise.call_args.kwargs["pane_id"] == result["pane_id"]
    launch_agent.assert_called_once()


def test_dispatch_once_take_over_respects_a_supervised_pane(monkeypatch, tmp_path):
    session, worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)
    _supervise_pane(session, worktree, 7, session.work_items[0])

    result = session._dispatch_once(scope="owner/repo", agent="pi", take_over=True)

    assert result["status"] == "no_ready_task"
    assert closed == []
    assert [pane["id"] for pane in panes] == [7]
    launch_agent.assert_not_called()


def test_code_resumed_launch_takes_over_an_orphaned_pane(monkeypatch, tmp_path):
    session, worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)
    target = _resumed_target(monkeypatch, session, worktree)
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    result = session._code(target=target, agent="pi", autostart=True, autoclose=True)

    assert result["status"] == "launched"
    assert closed == ["terminal_7"]
    assert [pane["id"] for pane in panes] == [30]
    launch_agent.assert_called_once()


def test_code_resumed_launch_respects_a_supervised_pane(monkeypatch, tmp_path):
    session, worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)
    _supervise_pane(session, worktree, 7, session.work_items[0])
    target = _resumed_target(monkeypatch, session, worktree)
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    result = session._code(target=target, agent="pi", autostart=True, autoclose=True)

    assert (result["status"], result["pane_id"]) == ("already_running", "terminal_7")
    assert closed == []
    assert [pane["id"] for pane in panes] == [7]
    launch_agent.assert_not_called()


@pytest.mark.parametrize("active_pane", [False, True])
def test_resumed_default_branch_uses_checkout_published_by_another_issue(
    monkeypatch, tmp_path, local_checkout_git, active_pane, observe_checkout_wait
):
    from workdash.autodispatch import _ResumedPullRequestTarget
    from workdash.work_state import WorkAction

    panes = []
    session, _, _, launch = _coding_session(monkeypatch, tmp_path, panes)
    workdir, origin = tmp_path / "fresh", tmp_path / "origin"
    main = workdir / "owner_repo"
    canonical = workdir / "owner_repo_1"
    session.config = replace(session.config, workdir=str(workdir))
    git = local_checkout_git
    git(origin, "branch", "issue-43")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("main", "owner/repo")
    github.fetch_linked_issues_for_pull_request.return_value = ()
    issue = session.work_items[0]
    pr = replace(
        _work_item(number=2, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
        closing_issue_numbers=(issue.number,),
    )
    target = _ResumedPullRequestTarget(issue, pr, explicit=True)
    monkeypatch.setattr(
        control_module,
        "autostart_briefing",
        lambda item, **kwargs: (item, None, WorkAction.ADDRESS_REVIEW),
    )
    cloning, publish = Event(), Event()

    def clone(repo, path):
        git(workdir, "clone", f"https://github.com/{repo}.git", str(path))
        cloning.set()
        assert publish.wait(5)

    resolve = repo_worktree.PullRequestCheckout.resolve

    def check_initial_selection(selection, **kwargs):
        assert selection.path == canonical
        return resolve(selection, **kwargs)

    github.clone_repository.side_effect = clone
    monkeypatch.setattr(repo_worktree.PullRequestCheckout, "resolve", check_initial_selection)
    refresh = MagicMock(wraps=session.git.refresh_pr_head)
    monkeypatch.setattr(session.git, "refresh_pr_head", refresh)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(
            repo_worktree.prepare_worktree,
            str(workdir),
            replace(issue, number=43),
            git=session.git,
            github_client=github,
        )
        try:
            assert cloning.wait(5)
            resumed = pool.submit(session._code, target=target, agent="pi", autostart=True)
            assert observe_checkout_wait.wait(5), "resume did not wait for the backing clone"
            if active_pane:
                _supervise_pane(session, main, 7, issue)
                panes.append({"id": 7, "title": "code_owner_repo", "pane_cwd": str(main)})
        finally:
            publish.set()
        assert creator.result(5).path == workdir / "owner_repo_43"
        result = resumed.result(5)

    assert result["cwd"] == str(main)
    assert not canonical.exists()
    if active_pane:
        assert (result["status"], result["pane_id"]) == ("already_running", "terminal_7")
        refresh.assert_not_called()
        launch.assert_not_called()
    else:
        assert result["status"] == "launched"
        refresh.assert_called_once_with(main, ("main", "owner/repo"), expected_branch="main")
        launch.assert_called_once()


@pytest.mark.parametrize("claim", ["orphaned", "active", "reselected-orphan", "reselected-active"])
def test_resumed_review_settles_coding_claims_before_starting(
    monkeypatch, tmp_path, local_checkout_git, pause_git_hook, observe_checkout_wait, claim
):
    reselected = claim.startswith("reselected-")
    entry, resumed, paths, panes, close_pane = _resumed_review_session(
        monkeypatch, tmp_path, local_checkout_git, reselected=reselected
    )
    session, issue = entry.owner, resumed.target.issue
    canonical, _, selected = paths
    initial_panes = len(panes)

    def review(*_args, **kwargs):
        assert not panes, "resumed review started while a coding pane still held the checkout"
        assert kwargs["document"].is_relative_to(selected)
        # The review pane's lifetime must not hold any coding path guard.
        with session._protect_coding_paths(paths, wait=False) as protected:
            assert protected
        return {"status": "reviewed"}

    reviewer = MagicMock(side_effect=review)
    monkeypatch.setattr(control_module, "review_pull_request", reviewer)
    active = claim in {"active", "reselected-active"}
    if active:
        _supervise_pane(session, selected, 9, issue)
    wait = MagicMock()
    monkeypatch.setattr(entry, "_wait_for_pane", wait)

    if reselected:
        monkeypatch.setattr(
            control_module,
            "launch_terminal_context",
            lambda path, **kwargs: SimpleNamespace(
                cwd=path, session=None, pane_title="terminal", pane_id="terminal_10"
            ),
        )
        gate, wait_for_hook = pause_git_hook
        hook = tmp_path / "owner_repo" / ".git/hooks/post-checkout"
        hook.write_text(
            f'#!/bin/sh\nif [ "$PWD" = {shlex.quote(str(canonical))} ]; then\n{gate}\nfi\n'
        )
        hook.chmod(0o755)
        with ThreadPoolExecutor(max_workers=2) as pool:
            creator = pool.submit(session.terminal, target=format_work_item_id(issue))
            with wait_for_hook("issue checkout did not reach its hook", worker=creator):
                reviewing = pool.submit(entry._review_and_merge, resumed.result, resumed, "pi")
                assert observe_checkout_wait.wait(5), "review did not wait for publication"
                assert not reviewing.done()
                close_pane.assert_not_called()
            assert creator.result(5)["cwd"] == str(canonical)
            assert reviewing.result(5) is active
    else:
        assert entry._review_and_merge(resumed.result, resumed, "pi") is active

    if active:
        assert wait.call_args.args[0]["pane_id"] == "terminal_9"
        close_pane.assert_not_called()
        reviewer.assert_not_called()
        if not reselected:
            session.backend.github_client.fetch_launch_context.assert_not_called()
    else:
        wait.assert_not_called()
        reviewer.assert_called_once()
        assert close_pane.call_count == initial_panes


@pytest.mark.parametrize("coding_started", [False, True])
def test_resumed_review_leaves_working_branch_unchanged(
    monkeypatch, tmp_path, local_checkout_git, coding_started
):
    git = local_checkout_git
    entry, resumed, paths, panes, close_pane = _resumed_review_session(monkeypatch, tmp_path, git)
    session, selected = entry.owner, paths[-1]
    origin = tmp_path / "origin"
    initial_head = git(selected, "rev-parse", "HEAD")
    panes.clear()
    checking, resume = Event(), Event()

    def launch_context(_item):
        checking.set()
        assert resume.wait(5)
        return {"state": "OPEN"}

    def review(*_args, cwd, document, **_kwargs):
        assert document.is_relative_to(selected)
        assert git(cwd, "branch", "--show-current") == ""
        assert git(cwd, "rev-parse", "HEAD") == new_head
        assert (Path(cwd) / "published").read_text() == "PR work\n"
        return {"status": "reviewed"}

    github = session.backend.github_client
    github.fetch_launch_context.side_effect = launch_context
    reviewer = MagicMock(side_effect=review)
    monkeypatch.setattr(control_module, "review_pull_request", reviewer)
    wait = MagicMock()
    monkeypatch.setattr(entry, "_wait_for_pane", wait)

    with ThreadPoolExecutor(max_workers=1) as pool:
        reviewing = pool.submit(entry._review_and_merge, resumed.result, resumed, "pi")
        try:
            assert checking.wait(5), "resume did not pass the early claim check"
            if coding_started:
                _supervise_pane(session, selected, 9, resumed.target.issue)
                panes.append({"id": 9, "title": "code_owner_repo_3", "pane_cwd": str(selected)})
            git(origin, "switch", "feature")
            (origin / "published").write_text("PR work\n")
            git(origin, "add", "published")
            git(origin, "commit", "-m", "Published change")
            new_head = git(origin, "rev-parse", "HEAD")
            github.work_pull_request.return_value = replace(resumed.pr, head_sha=new_head)
        finally:
            resume.set()
        reviewing.result(5)

    assert git(selected, "rev-parse", "HEAD") == initial_head
    assert not (selected / "published").exists()
    close_pane.assert_not_called()
    if coding_started:
        assert wait.call_args.args[0]["pane_id"] == "terminal_9"
        reviewer.assert_not_called()
    else:
        wait.assert_not_called()
        reviewer.assert_called_once()


def test_resumed_review_cancelled_during_coding_guard_releases_waiting_manual_review(
    monkeypatch, tmp_path, local_checkout_git, observe_lock_contention
):
    entry, resumed, paths, _, close_pane = _resumed_review_session(
        monkeypatch, tmp_path, local_checkout_git
    )
    session, pr = entry.owner, resumed.target.pr
    canonical = paths[0]
    reviewer = MagicMock(return_value={"status": "reviewed"})
    monkeypatch.setattr(control_module, "review_pull_request", reviewer)
    session._autodispatch[entry.id] = entry
    wait_for_settlement = observe_lock_contention(
        session._coding_checkout_locks, str(canonical.resolve())
    )
    waiting_for_review = Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        with session._protect_coding_paths((canonical,)):
            reviewing = pool.submit(entry._review_and_merge, resumed.result, resumed, "pi")
            assert wait_for_settlement(), "review did not contend on the claim guard"
            starting = session._starting_reviews[(pr.repo, pr.number)]
            get_review = starting.result

            def join_review():
                waiting_for_review.set()
                return get_review(5)

            monkeypatch.setattr(starting, "result", join_review)
            manual = pool.submit(session.review, target=format_work_item_id(pr))
            assert waiting_for_review.wait(5), "manual review did not join the pending startup"
            assert session.stop_autodispatch(entry.id)["status"] == "stopped"
        assert reviewing.result(5) is False
        assert manual.result(5)["status"] == "reviewed"
    close_pane.assert_not_called()
    reviewer.assert_called_once()
    assert reviewer.call_args.kwargs["stop_event"] is None


def _resumed_review_session(monkeypatch, tmp_path, git, *, reselected=False):
    from workdash.autodispatch import (
        _AutodispatchSession,
        _ResumedPullRequest,
        _ResumedPullRequestTarget,
    )
    from workdash.work_state import PullRequestWorkState

    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    canonical, linked_path, selected = (tmp_path / f"owner_repo_{n}" for n in (1, 2, 3))
    for branch in ("issue-1", "feature"):
        git(origin, "branch", branch)
    git(main, "fetch", "origin")
    if not reselected:
        git(main, "worktree", "add", "--track", "-b", "issue-1", str(canonical), "origin/issue-1")
    git(main, "worktree", "add", "--track", "-b", "feature", str(selected), "origin/feature")
    paths = (canonical, linked_path, selected)
    panes = [
        {"id": i, "title": f"code_{path.name}", "pane_cwd": str(path)}
        for i, path in enumerate(paths, 7)
        if not reselected or path == selected
    ]
    issue, linked = [_work_item(number=n, title="Issue") for n in (1, 2)]
    pr = replace(
        _work_item(number=3, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
    )
    state = PullRequestWorkState(
        item=pr,
        state="OPEN",
        author="testuser",
        linked_issues=(linked,),
        head_sha=git(selected, "rev-parse", "HEAD"),
        head_writable=True,
        base_ref="main",
        base_head_sha=git(main, "rev-parse", "HEAD"),
        mergeability="mergeable",
        review_decision=None,
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("feature", pr.repo)
    github.fetch_linked_issues_for_pull_request.return_value = [(linked.repo, linked.number)]
    github.fetch_launch_context.return_value = {"state": "OPEN"}
    github.work_pull_request.return_value = state
    session = WorkdashSession(
        config=WorkdashConfig(
            agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}, workdir=str(tmp_path)
        ),
        backend=MagicMock(github_client=github),
        work_items=[issue, linked, pr],
        suggestion_markers={},
        zellij_session="test-resumed-review",
        primary_address=("127.0.0.1", 18765),
    )

    def close(_session, pane_id):
        panes[:] = [pane for pane in panes if f"terminal_{pane['id']}" != pane_id]

    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: list(panes))
    close_pane = MagicMock(side_effect=close)
    monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close_pane)
    entry = _AutodispatchSession(session, "owner/repo#1", None, "pi", automerge=False)
    target = _ResumedPullRequestTarget(issue, pr, explicit=True)
    result = {"status": "finished", "item_id": format_work_item_id(issue), "session": "test"}
    resumed = _ResumedPullRequest(result, target, state, None)
    return entry, resumed, paths, panes, close_pane


def test_resumed_work_claim_leaves_an_orphaned_pane_alone(monkeypatch, tmp_path):
    session, worktree, panes, closed, _launch_agent = _take_over_session(monkeypatch, tmp_path)
    target = _resumed_target(monkeypatch, session, worktree)
    monkeypatch.setattr(
        session.backend.github_client, "fetch_linked_issues_for_pull_request", lambda *_args: []
    )

    claim = session._resumed_work_claim(target)

    assert claim is None
    assert closed == []
    assert [pane["id"] for pane in panes] == [7]


def test_resumed_work_claim_respects_a_supervised_pane(monkeypatch, tmp_path):
    session, worktree, panes, closed, _launch_agent = _take_over_session(monkeypatch, tmp_path)
    _supervise_pane(session, worktree, 7, session.work_items[0])
    key = str(worktree.resolve())
    session._unconfirmed_launches[key] = monotonic() + 60
    target = _resumed_target(monkeypatch, session, worktree)
    monkeypatch.setattr(
        session.backend.github_client, "fetch_linked_issues_for_pull_request", lambda *_args: []
    )

    claim = session._resumed_work_claim(target)

    assert (claim["status"], claim["pane_id"]) == ("already_running", "terminal_7")
    assert key in session._unconfirmed_launches
    assert closed == []
    assert [pane["id"] for pane in panes] == [7]


@pytest.mark.parametrize("on_close", ["nothing", "write", "remove"])
def test_protect_resumed_checkout_checks_work_left_by_the_closed_orphan(
    monkeypatch, tmp_path, local_checkout_git, on_close
):
    from workdash.autodispatch import _ResumedPullRequestTarget

    panes = []
    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, panes)
    worktree.rmdir()
    git = local_checkout_git
    main = tmp_path / "owner_repo"
    head = git(main, "rev-parse", "HEAD")
    git(main, "update-ref", "refs/remotes/origin/issue-1", head)
    git(main, "worktree", "add", "--track", "-b", "issue-1", str(worktree), "origin/issue-1")
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("issue-1", "owner/repo")
    github.fetch_linked_issues_for_pull_request.return_value = ()
    target = _ResumedPullRequestTarget(
        session.work_items[0],
        _work_item(number=2, title="PR", item_type=WorkItemType.PR),
        explicit=False,
    )
    panes.append({"id": 7, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)})

    unpublished = worktree / "unpublished"
    if on_close == "remove":
        unpublished.touch()

    def close(*_):
        if on_close == "write":
            unpublished.touch()
        elif on_close == "remove":
            unpublished.unlink()
        panes.clear()

    close_pane = MagicMock(side_effect=close)
    monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close_pane)
    with session._protect_resumed_checkout(target, head) as authorization:
        assert authorization == ("unpublished" if on_close == "write" else "authorized", None)
        close_pane.assert_called_once_with(session.zellij_session, "terminal_7")


def test_dispatch_once_forwards_take_over_to_the_launch(monkeypatch, tmp_path):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, _worktree, _ensure, _launch_agent, _prepare = _authored_session(
        monkeypatch, tmp_path, []
    )
    code = MagicMock(
        return_value={
            "status": "launched",
            "item_id": "owner/repo#ISSUE-1",
            "pane_id": "terminal_30",
            "session": "workdash-main",
        }
    )
    monkeypatch.setattr(session, "code", code)

    result = session._dispatch_once(scope="owner/repo", agent="pi", take_over=True)

    assert result["status"] == "launched"
    assert code.call_args.kwargs["take_over"] is True
    session._dispatch_once(scope="owner/repo", agent="pi")
    assert code.call_args.kwargs["take_over"] is False


def test_code_take_over_before_launch_failure_leaves_the_existing_pane(monkeypatch, tmp_path):
    session, _worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)

    def boom():
        raise RuntimeError("selection limit reached")

    with pytest.raises(RuntimeError, match="selection limit reached"):
        session.code(
            target="owner/repo#ISSUE-1",
            agent="pi",
            autostart=True,
            autoclose=True,
            take_over=True,
            before_launch=boom,
        )

    assert closed == []
    assert [pane["id"] for pane in panes] == [7]
    launch_agent.assert_not_called()


def test_code_take_over_respects_a_supervised_pane_launched_while_preparing_the_prompt(
    monkeypatch, tmp_path
):
    session, worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path, [])

    def prepare(*args, **kwargs):
        # Another session opens a supervised pane on the worktree during prompt prep.
        panes.append({"id": 8, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)})
        _supervise_pane(session, worktree, 8, session.work_items[0])
        return "PROMPT"

    monkeypatch.setattr(control_module, "build_launch_agent_prompt", prepare)

    result = session.code(
        target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=True, take_over=True
    )

    assert (result["status"], result["pane_id"]) == ("already_running", "terminal_8")
    assert closed == []
    assert [pane["id"] for pane in panes] == [8]
    launch_agent.assert_not_called()


def test_code_take_over_respects_a_manually_launched_pane(monkeypatch, tmp_path):
    session, _worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path, [])
    first = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=False)
    assert first["status"] == "launched"

    result = session.code(
        target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=True, take_over=True
    )

    assert (result["status"], result["pane_id"]) == ("already_running", first["pane_id"])
    assert closed == []
    assert [pane["id"] for pane in panes] == [30]
    assert launch_agent.call_count == 1


def test_dispatch_once_take_over_respects_a_manually_launched_pane(monkeypatch, tmp_path):
    session, _worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path, [])
    first = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=False)
    assert first["status"] == "launched"

    result = session._dispatch_once(scope="owner/repo", agent="pi", take_over=True)

    assert result["status"] == "no_ready_task"
    assert closed == []
    assert [pane["id"] for pane in panes] == [30]
    assert launch_agent.call_count == 1


@pytest.mark.parametrize(
    ("ci_status", "failing_checks"),
    [("failing", ("tests",)), ("passing", ())],
    ids=["needs-repair", "clean-reconcile"],
)
def test_launch_resumed_work_takes_over_an_orphaned_pane(
    monkeypatch, tmp_path, ci_status, failing_checks
):
    from workdash.work_state import PullRequestWorkState

    session, worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path)
    target = _resumed_target(monkeypatch, session, worktree)
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})
    pr_state = PullRequestWorkState(
        item=target.pr,
        state="OPEN",
        author="testuser",
        linked_issues=(),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status=ci_status,
        failing_checks=failing_checks,
        feedback=(),
    )

    result, _reconciliation = session._launch_resumed_work(
        target=target,
        pr=pr_state,
        agent="pi",
        group="owner_repo",
        before_launch=lambda: None,
        allow_behind=False,
        leave_if_clean=False,
    )

    assert result["status"] == "launched"
    assert closed == ["terminal_7"]
    assert [pane["id"] for pane in panes] == [30]
    launch_agent.assert_called_once()


def test_launch_resumed_work_respects_a_supervised_pane_opened_while_preparing_the_launch(
    monkeypatch, tmp_path
):
    from workdash.work_state import PullRequestWorkState

    session, worktree, panes, closed, launch_agent = _take_over_session(monkeypatch, tmp_path, [])
    target = _resumed_target(monkeypatch, session, worktree)
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})
    pr_state = PullRequestWorkState(
        item=target.pr,
        state="OPEN",
        author="testuser",
        linked_issues=(),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )

    def before_launch():
        # Another session opens a supervised pane on the checkout during preparation.
        panes.append({"id": 8, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)})
        _supervise_pane(session, worktree, 8, session.work_items[0])

    result, _reconciliation = session._launch_resumed_work(
        target=target,
        pr=pr_state,
        agent="pi",
        group="owner_repo",
        before_launch=before_launch,
        allow_behind=False,
        leave_if_clean=False,
    )

    assert (result["status"], result["pane_id"]) == ("already_running", "terminal_8")
    assert closed == []
    assert [pane["id"] for pane in panes] == [8]
    launch_agent.assert_not_called()


@pytest.mark.parametrize("manual", [False, True], ids=["supervised", "manual"])
def test_launch_resumed_work_respects_an_active_pane_present_at_entry(
    monkeypatch, tmp_path, manual
):
    from workdash.work_state import PullRequestWorkState

    session, worktree, panes, closed, launch_agent = _take_over_session(
        monkeypatch, tmp_path, [] if manual else None
    )
    if manual:
        first = session.code(
            target="owner/repo#ISSUE-1", agent="pi", autostart=True, autoclose=False
        )
        assert first["status"] == "launched"
        pane_id = first["pane_id"]
    else:
        _supervise_pane(session, worktree, 7, session.work_items[0])
        pane_id = "terminal_7"
    target = _resumed_target(monkeypatch, session, worktree)
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})
    pr_state = PullRequestWorkState(
        item=target.pr,
        state="OPEN",
        author="testuser",
        linked_issues=(),
        head_sha="head",
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision=None,
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    launches_before = launch_agent.call_count

    result, _reconciliation = session._launch_resumed_work(
        target=target,
        pr=pr_state,
        agent="pi",
        group="owner_repo",
        before_launch=lambda: None,
        allow_behind=False,
        leave_if_clean=False,
    )

    assert (result["status"], result["pane_id"]) == ("already_running", pane_id)
    assert closed == []
    assert launch_agent.call_count == launches_before


@pytest.mark.parametrize("autostart", [False, True])
def test_coding_pr_ignores_removed_issue_link_without_changing_dashboard(
    monkeypatch, tmp_path, autostart
):
    github = install_fake_github(monkeypatch)
    github.add_pull_request("owner/repo#51", checks={HEAD_SHA: [check_run("tests", "FAILURE")]})
    session, _, _, _, _ = _authored_session(monkeypatch, tmp_path)
    monkeypatch.setattr(session.backend.github_client, "clone_repository", MagicMock())
    pr = replace(
        _work_item(number=2, title="PR", item_type=WorkItemType.PR),
        number=51,
        kind=WorkItemKind.AUTHORED_PR,
        closing_issue_numbers=(1,),
        linked_issues=(("owner/repo", 1),),
    )
    session.work_items.append(pr)
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    session.git.find_worktree_for_branch.return_value = None
    session.git.local_branch_exists.return_value = False
    session.git.create_worktree.side_effect = lambda _main, path, *_args, **_kwargs: path.mkdir()

    result = session.code(target="owner/repo#PR-51", agent="pi", autostart=autostart)

    assert (result["item_id"], result["cwd"]) == (
        "owner/repo#PR-51",
        str(tmp_path / "owner_repo_51"),
    )
    assert session.work_items[-1] is pr
    assert pr.closing_issue_numbers == (1,)
    assert pr.linked_issues == (("owner/repo", 1),)


def test_authored_pr_without_issue_never_uses_pr_analysis(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_pull_request("owner/repo#51")
    session, worktree, ensure, _launch, prepare = _authored_session(monkeypatch, tmp_path)
    pr = _work_item(number=2, title="PR", item_type=WorkItemType.PR)
    pr.number = 51
    pr.kind = WorkItemKind.AUTHORED_PR
    pr.analysis = "pr analysis"
    session.work_items.append(pr)
    result = session.code(target="owner/repo#PR-51", agent="pi")
    assert result["item_id"] == "owner/repo#PR-51"
    assert prepare.call_args.kwargs["analysis_path"] is None

    assert ensure.call_args.args[1] is pr
    assert result["cwd"] == str(worktree)
    session.git.branch_tracks_repository.assert_called_with(worktree, "pr-branch", "owner/repo")


def test_coding_somebody_elses_pr_uses_pr_analysis_not_the_linked_issue_analysis(
    monkeypatch, tmp_path
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#2", closes=("owner/repo#1",), author="someone-else")
    session, _worktree, _ensure, launch, _prepare = _authored_session(monkeypatch, tmp_path)
    issue = session.work_items[0]
    issue.analysis = "issue analysis"
    pr = replace(
        _work_item(number=2, title="Review", item_type=WorkItemType.PR),
        analysis="pr analysis",
        closing_issue_numbers=(1,),
    )
    session.work_items.append(pr)
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    monkeypatch.setattr(session.backend.github_client, "fetch_launch_context", lambda _item: {})

    session.code(target="owner/repo#CHECK-2", agent="pi")

    prompt = _launched_prompt(launch)
    assert "Discuss review findings, risks, and open questions for the author." in prompt
    assert session.analysis_url(pr) in prompt
    assert session.analysis_url(issue) not in prompt


def test_issue_redirect_preserves_issue_analysis(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _worktree, _ensure, _launch, prepare = _authored_session(monkeypatch, tmp_path)
    issue = session.work_items[0]
    issue.analysis = "issue analysis"
    session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert prepare.call_args.kwargs["analysis_path"] == session.analysis_url(issue)


def test_plan_first_issue_uses_linked_pr_as_context_not_checkout(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", body="Issue implementation goal")
    github.add_pull_request(
        "other/implementation#51",
        closes=("owner/repo#1",),
        body="PR implementation details",
        threads=[
            thread(comment("reviewer", created=AFTER_PUSH) | {"body": "Add a regression case"})
            | {"path": "src/app.py", "line": 7}
        ],
    )
    session, worktree, ensure, launch, _ = _authored_session(monkeypatch, tmp_path)
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *_args, **kwargs: None)
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    entered, release = Event(), Event()
    client = session.backend.github_client
    fetch = client.linked_authored_open_pull_request_context

    def slow_fetch(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return fetch(*args, **kwargs)

    monkeypatch.setattr(client, "linked_authored_open_pull_request_context", slow_fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        coding = pool.submit(session.code, target="owner/repo#ISSUE-1", agent="pi")
        try:
            assert entered.wait(5)
            listing = pool.submit(session.list_items).result(timeout=1)
            assert [item["id"] for item in listing["items"]] == ["owner/repo#ISSUE-1"]
        finally:
            release.set()
        result = coding.result(timeout=5)

    assert (result["item_id"], result["cwd"]) == ("owner/repo#ISSUE-1", str(worktree))
    issue = session.work_items[0]
    assert ensure.call_args.args[1] is issue
    prompt = _launched_prompt(launch)
    assert prompt.startswith("TASK: IMPLEMENT\n")
    assert "https://github.com/other/implementation/pull/51" in prompt
    assert "Issue implementation goal" in prompt
    assert "WORK ALREADY IN PROGRESS:" in prompt
    assert "PR implementation details" in prompt
    assert '<thread path="src/app.py" line="7">' in prompt
    assert "Add a regression case" in prompt
    assert "do not assume this checkout contains its commits" in prompt
    assert "AUTOSTART" not in prompt


def test_plan_first_authored_pr_and_issue_use_same_context_and_worktree(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",))
    results = []
    for target in ("owner/repo#ISSUE-1", "owner/repo#PR-51"):
        session, worktree, ensure, launch, prepare = _authored_session(monkeypatch, tmp_path)
        issue = session.work_items[0]
        issue.analysis = "issue analysis"
        pr = _work_item(number=2, title="PR", item_type=WorkItemType.PR)
        pr.number = 51
        pr.kind = WorkItemKind.AUTHORED_PR
        session.work_items.append(pr)
        monkeypatch.setattr(
            control_module,
            "existing_worktree_path",
            lambda _wd, item, **kwargs: worktree if item.item_type == WorkItemType.ISSUE else None,
        )
        result = session.code(target=target, agent="pi")
        results.append(
            (
                result["item_id"],
                ensure.call_args.args[1],
                prepare.call_args.kwargs,
                launch.call_args.args,
            )
        )
    assert results[0] == results[1]
    assert results[0][1] is results[0][2]["item"]
    assert results[0][1].item_type == WorkItemType.ISSUE


def test_dispatch_revalidates_and_retries_claimed_candidate(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _session: [])
    session = _ready_session(tmp_path)
    calls = []

    def code(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"status": "already_running"}
        return {
            "status": "launched",
            "pane_id": "terminal_7",
            "agent": "pi",
            "autoclose_enabled": True,
        }

    monkeypatch.setattr(session, "code", code)
    request = _local_control_request(
        "/api/v0/dispatch",
        method="POST",
        content_type="application/json",
        body=json.dumps({"scope": "owner/repo", "agent": "pi"}).encode(),
    )
    response = request.get_response(make_control_app(session))
    result = json.loads(response.text)["result"]
    assert response.status_int == 200
    assert result["issue_id"] == "owner/repo#ISSUE-2"
    assert result["pane_id"] == "terminal_7"
    assert [call["target"] for call in calls] == ["owner/repo#ISSUE-1", "owner/repo#ISSUE-2"]
    assert all(
        call["autostart"] and call["autoclose"] and call["group"] == "repo" for call in calls
    )


def test_dispatch_racing_callers_launch_distinct_issues(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    for number in (1, 2):
        github.add_issue(f"owner/repo#{number}")
    panes = []
    session, _, _, launch = _coding_session(monkeypatch, tmp_path, panes)
    session.config = replace(session.config, github_username="testuser")

    def checkout(_workdir, item, **kwargs):
        path = tmp_path / f"owner_repo_{item.number}"
        path.mkdir(exist_ok=True)
        return path

    def start(repo, *_args, **kwargs):
        number = int(Path(repo).name.rsplit("_", 1)[1])
        title = f"code_{Path(repo).name}"
        panes.append({"id": number, "title": title, "pane_cwd": repo})
        return SimpleNamespace(
            pane_id=f"terminal_{number}",
            pane_title=title,
            cwd=repo,
            session=kwargs["zellij_session"],
        )

    monkeypatch.setattr(control_module, "existing_worktree_path", checkout)
    install_worktree_fake(
        monkeypatch,
        lambda *a, **kw: str(checkout(*a, **kw)),
    )
    launch.side_effect = start
    ready = session._ready
    selected = Barrier(2)

    def synchronize_selection(scope, *args, **kwargs):
        result = ready(scope, *args, **kwargs)
        if scope == "owner/repo":
            assert [work.item.number for work in result.items] == [1, 2]
            selected.wait(timeout=5)
        return result

    monkeypatch.setattr(session, "_ready", synchronize_selection)
    app = make_control_app(session)

    def dispatch_request():
        request = _local_control_request(
            "/api/v0/dispatch",
            method="POST",
            content_type="application/json",
            body=b'{"scope":"owner/repo"}',
        )
        response = request.get_response(app)
        assert response.status_int == 200
        return json.loads(response.text)["result"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(dispatch_request) for _ in range(2)]
        results = [call.result(timeout=10) for call in calls]

    assert {(r["status"], r["issue_id"], r["pane_id"]) for r in results} == {
        ("launched", "owner/repo#ISSUE-1", "terminal_1"),
        ("launched", "owner/repo#ISSUE-2", "terminal_2"),
    }
    assert launch.call_count == 2


def test_dispatch_skips_waiting_and_others_pull_requests(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    github.add_issue("owner/repo#43")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#42",))
    github.add_pull_request(
        "owner/repo#52",
        closes=("owner/repo#43",),
        author="other",
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _, _, launch = _coding_session(monkeypatch, tmp_path, [])
    session.config = replace(session.config, github_username="testuser")

    assert session.dispatch_once(scope="owner/repo")["status"] == "no_ready_task"
    launch.assert_not_called()


@pytest.mark.parametrize(
    ("fault", "message", "launches"),
    [
        ("github", "GitHub lookup", 0),
        ("zellij", "Cannot check for running coding agents", 0),
        ("unconfirmed", "its pane did not appear", 1),
    ],
)
def test_dispatch_cli_reports_failures_without_trying_another_launch(
    monkeypatch, tmp_path, capsys, fault, message, launches
):
    import workdash.workdash as cli

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    session, _, ensure, launch = _coding_session(monkeypatch, tmp_path, [])
    session.config = replace(session.config, github_username="testuser")
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda workdir, item, **kwargs: Path(workdir) / f"owner_repo_{item.number}",
    )
    ensure.side_effect = lambda workdir, item, **kwargs: str(
        Path(workdir) / f"owner_repo_{item.number}"
    )
    if fault == "github":
        github.failures["ReadyRepositoryIssues"] = failure("HTTP 502")
    elif fault == "zellij":
        monkeypatch.setattr(
            control_module.launcher.zellij,
            "load_zellij_panes",
            MagicMock(side_effect=RuntimeError("pane listing failed")),
        )
    else:
        launch.side_effect = None  # The launch returned a pane ID, but it never becomes visible.
        launch.return_value = SimpleNamespace(pane_id="terminal_30", pane_title="code_owner_repo_1")
    client = MagicMock()
    client.request.side_effect = lambda _endpoint, payload: session.dispatch_once(**payload)
    monkeypatch.setattr(cli, "WorkdashControlClient", MagicMock(return_value=client))

    assert cli.main(["dispatch", "owner/repo", "--json"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("Error: ") and message in err
    assert "no_ready_task" not in err and '"launched"' not in err
    assert launch.call_count == launches


def test_dispatch_skips_claim_before_checking_launch_limit(monkeypatch, tmp_path):
    panes = [{"id": 5, "title": "code_owner_repo_1", "pane_cwd": str(tmp_path / "owner_repo_1")}]
    session, _worktree, _ensure, launch = _coding_session(monkeypatch, tmp_path, panes)
    candidate = SimpleNamespace(item=session.work_items[0], pull_request=None)
    from workdash.work_state import ScopedReadyWork

    scope_issue = SimpleNamespace(item=session.work_items[0], is_open=True, blocked=True)
    monkeypatch.setattr(
        session, "_ready", lambda *args, **kwargs: ScopedReadyWork([candidate], scope_issue)
    )
    limit = MagicMock(side_effect=RuntimeError("limit reached"))
    on_ready = MagicMock()

    result = session.dispatch_once(
        scope="owner/repo", agent="pi", before_launch=limit, on_ready=on_ready
    )

    assert result["status"] == "no_ready_task"
    limit.assert_not_called()
    on_ready.assert_not_called()
    launch.assert_not_called()


def test_dispatch_notifies_after_launch_limit_check(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    session, _worktree, _ensure, launch = _coding_session(monkeypatch, tmp_path, [])
    from workdash.work_state import ReadyWork, ScopedReadyWork

    candidate = ReadyWork(session.work_items[0])
    scope_issue = SimpleNamespace(item=session.work_items[0], is_open=True, blocked=True)
    monkeypatch.setattr(
        session, "_ready", lambda *args, **kwargs: ScopedReadyWork([candidate], scope_issue)
    )
    calls = []

    def limit(item_id):
        calls.append(item_id)
        raise RuntimeError("limit reached")

    with pytest.raises(RuntimeError, match="limit reached"):
        session.dispatch_once(
            scope="owner/repo",
            agent="pi",
            before_launch=limit,
            on_ready=lambda: calls.append("ready"),
        )
    assert calls == ["owner/repo#ISSUE-1"]
    launch.assert_not_called()

    calls.clear()
    result = session.dispatch_once(
        scope="owner/repo",
        agent="pi",
        before_launch=lambda item_id: calls.append(item_id),
        on_ready=lambda: calls.append("ready"),
    )
    assert result["status"] == "launched"
    assert calls == ["owner/repo#ISSUE-1", "ready"]


def test_remote_dispatch_cli_through_http(monkeypatch, tmp_path, capsys):
    import socket

    import workdash.workdash as cli

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    panes = []
    session, _, _, launch = _coding_session(
        monkeypatch, tmp_path, panes, primary_address=("127.0.0.1", port)
    )
    session.config = replace(session.config, github_username="testuser")
    start = launch.side_effect

    def start_in_group(*args, **kwargs):
        pane = start(*args, **kwargs)
        panes[-1]["tab_name"] = kwargs["group"]
        return pane

    launch.side_effect = start_in_group
    server = app_module.WorkdashControlServer(session)
    server.start()
    host = f"127.0.0.1:{port}"
    monkeypatch.setenv("WORKDASH_HOST", "invalid default address")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(
        cli.GitHubClient,
        "check_authentication",
        MagicMock(side_effect=AssertionError("unexpected client GitHub preflight")),
    )
    monkeypatch.setattr(
        launcher_module,
        "_resolve_zellij_binary",
        MagicMock(side_effect=AssertionError("unexpected local Zellij lookup")),
    )
    try:
        assert (
            cli.main(["dispatch", "owner/repo", "--host", host, "--agent", "missing", "--json"])
            == 1
        )
        assert "Agent 'missing' is not configured" in capsys.readouterr().err
        with pytest.raises(WorkdashControlError) as error:
            client_module.WorkdashControlClient(host).request(
                "dispatch", {"scope": "owner/repo", "agent": "missing"}
            )
        assert error.value.code == "unknown_agent"
        assert (
            cli.main(
                [
                    "dispatch",
                    "owner/repo",
                    "--host",
                    host,
                    "--agent",
                    "pi",
                    "--group",
                    "epic",
                    "--json",
                ]
            )
            == 0
        )
        result = json.loads(capsys.readouterr().out)
        assert (result["status"], result["issue_id"], result["agent"], result["group"]) == (
            "launched",
            "owner/repo#ISSUE-1",
            "pi",
            "epic",
        )
        assert result["tab_name"] == "epic"
        assert result["pane_id"] == f"terminal_{panes[0]['id']}"
        assert result["autoclose_enabled"] is True
        assert (result["session"], result["pane_id"]) in session.autoclose._panes
        assert launch.call_count == 1
    finally:
        server.stop()
    assert cli.main(["dispatch", "owner/repo", "--host", host, "--json"]) == 1
    assert "No Workdash server is reachable" in capsys.readouterr().err
    with pytest.raises(WorkdashControlError) as error:
        client_module.WorkdashControlClient(host).request("dispatch", {"scope": "owner/repo"})
    assert error.value.code == "server_unreachable"


@pytest.mark.parametrize("closed_subissue", [False, True], ids=["unstarted", "parent"])
def test_dispatch_launches_and_supervises_selected_issue(monkeypatch, tmp_path, closed_subissue):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    if closed_subissue:
        github.add_issue("owner/repo#43", parent="owner/repo#42", state="CLOSED")
    session, _, _, launch = _coding_session(monkeypatch, tmp_path, [])
    session.config = replace(
        session.config, github_username="testuser", todo_repository="testuser/todos"
    )

    result = session.dispatch_once(scope="owner/repo#42", agent="pi")

    assert (result["status"], result["issue_id"], result["action"]) == (
        "launched",
        "owner/repo#ISSUE-42",
        "implement",
    )
    assert result["pane_id"] == "terminal_30"
    assert result["autoclose_enabled"] is True
    assert launch.call_count == 1
    assert launch.call_args.kwargs["group"] == "repo"
    assert ("workdash-main", "terminal_30") in session.autoclose._panes
    launched = _prompt_arguments()
    assert launched["work_action"] == "implement"
    paragraphs = _action_paragraphs()
    assert "https://github.com/owner/repo/issues/42" in paragraphs
    if closed_subissue:
        assert (
            "If sub-issues already fulfilled the issue goal, verify the described workflow "
            "and add a test proving it works instead of reimplementing it."
        ) in paragraphs


@pytest.mark.parametrize("target", ["owner/other", "https://github.com/owner/other.git"])
def test_dispatch_groups_unstarted_targeted_todo_by_implementation_repo(
    monkeypatch, tmp_path, target
):
    github = install_fake_github(monkeypatch)
    github.add_issue("testuser/todos#7", body=todo_body(target))
    session, _, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    session.config = replace(session.config, todo_repository="testuser/todos")
    todo = _work_item(number=7, title="Todo")
    todo.repo = "testuser/todos"
    todo.todo_target = target
    session.work_items.append(todo)

    result = session.dispatch_once(scope="owner/other#ISSUE-WT7", agent="pi")

    assert (result["status"], result["issue_id"], result["group"]) == (
        "launched",
        "owner/other#ISSUE-WT7",
        "other",
    )
    assert launch.call_args.kwargs["group"] == "other"


def test_dispatch_resumes_targeted_todo_pull_request(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("testuser/todos#7", body=todo_body("owner/other"))
    github.add_pull_request(
        "owner/other#51",
        closes=("testuser/todos#7",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _, ensure, launch, prepare = _authored_session(monkeypatch, tmp_path)
    session.config = replace(session.config, todo_repository="testuser/todos")
    todo = _work_item(number=7, title="Todo")
    todo.repo = "testuser/todos"
    todo.todo_target = "owner/other"
    session.work_items.append(todo)

    result = session.dispatch_once(scope="owner/other#ISSUE-WT7", agent="pi")

    assert (result["issue_id"], result["action"]) == ("owner/other#ISSUE-WT7", "fix_ci")
    pr = ensure.call_args.args[1]
    assert (pr.item_type, pr.repo, pr.number) == (WorkItemType.PR, "owner/other", 51)
    assert prepare.call_args.kwargs["item"] is pr
    launched = _prompt_arguments()
    assert "has failing checks: tests" in _action_paragraphs()
    assert launched["todo"] is True


@pytest.mark.parametrize("change", ["closed", "blocked", "descendant", "external_pr"])
def test_dispatch_retries_when_issue_becomes_ineligible_before_final_check(
    monkeypatch, tmp_path, change
):
    github = install_fake_github(monkeypatch)
    issue = github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    session, _, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    next_issue = _work_item(number=2, title="Next issue")
    next_issue.url = "https://github.com/owner/repo/issues/2"
    session.work_items.append(next_issue)
    find = session.backend.github_client.find_ready_work
    calls = 0

    def change_before_final_check(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            if change == "closed":
                issue["state"] = "CLOSED"
            elif change == "blocked":
                github.add_issue("owner/other#3")
                issue["blocked_by"] = ("owner/other#3",)
            elif change == "descendant":
                github.add_issue("owner/other#3", parent="owner/repo#1")
            else:
                github.add_pull_request(
                    "owner/repo#51", closes=("owner/repo#1",), author="someoneelse"
                )
        return find(**kwargs)

    monkeypatch.setattr(session.backend.github_client, "find_ready_work", change_before_final_check)
    result = session.dispatch_once(scope="owner/repo", agent="pi")

    assert result["issue_id"] == "owner/repo#ISSUE-2"
    assert launch.call_count == 1
    assert "github.com/owner/repo/issues/2" in _action_paragraphs()


def test_dispatch_retries_another_issue_for_same_pr(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#10", state="CLOSED")
    issue = github.add_issue("owner/repo#1", parent="owner/repo#10")
    github.add_issue("owner/repo#2", parent="owner/repo#10")
    github.add_issue("owner/repo#3")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1", "owner/repo#2", "owner/repo#3"),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _, ensure, launch, _ = _authored_session(monkeypatch, tmp_path)
    session.work_items.extend(
        [_work_item(number=10, title="Parent"), _work_item(number=2, title="Second")]
    )
    assert [item["id"] for item in session.ready(scope="owner/repo#10")["items"]] == [
        "owner/repo#ISSUE-1"
    ]
    find = session.backend.github_client.find_ready_work
    calls = 0

    def block_before_final_check(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            github.add_issue("owner/other#3")
            issue["blocked_by"] = ("owner/other#3",)
        return find(**kwargs)

    monkeypatch.setattr(session.backend.github_client, "find_ready_work", block_before_final_check)
    result = session.dispatch_once(scope="owner/repo#10", agent="pi")

    assert (result["status"], result["issue_id"], result["action"], result["group"]) == (
        "launched",
        "owner/repo#ISSUE-2",
        "fix_ci",
        "repo",
    )
    assert result["reasons"] == ["fix_ci"]
    assert ensure.call_args.args[1].number == 51
    assert launch.call_count == 1
    assert "has failing checks: tests" in _action_paragraphs()


@pytest.mark.parametrize("change", ["merged", "ci_fixed"])
def test_dispatch_retries_when_pr_stops_needing_work_before_final_check(
    monkeypatch, tmp_path, change
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    pr = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    issue = _work_item(number=2, title="Next issue")
    issue.url = "https://github.com/owner/repo/issues/2"
    session.work_items.append(issue)
    find = session.backend.github_client.find_ready_work
    calls = 0

    def change_before_final_check(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            if change == "merged":
                pr["state"] = "MERGED"
            else:
                pr["checks"] = {HEAD_SHA: [check_run("tests")]}
        return find(**kwargs)

    monkeypatch.setattr(session.backend.github_client, "find_ready_work", change_before_final_check)
    result = session.dispatch_once(scope="owner/repo", agent="pi")

    assert result["issue_id"] == "owner/repo#ISSUE-2"
    assert result["pane_id"] == "terminal_30"
    assert launch.call_count == 1
    assert "github.com/owner/repo/issues/2" in _action_paragraphs()


def test_dispatch_skips_a_candidate_that_has_nothing_to_do(monkeypatch, tmp_path):
    from workdash.work_state import ReadyWork, ScopedReadyWork

    session, *_ = _coding_session(monkeypatch, tmp_path, [])
    candidates = [_work_item(number=1, title="Issue"), _work_item(number=2, title="Next")]
    monkeypatch.setattr(
        session,
        "_ready",
        lambda *args, **kwargs: ScopedReadyWork([ReadyWork(item) for item in candidates]),
    )
    # The first candidate's pull request merged after the ready check that found it.
    code = MagicMock(
        side_effect=[
            WorkdashControlError(
                "nothing_to_do",
                "https://github.com/owner/repo/pull/51 is already merged.",
                status=HTTPStatus.CONFLICT,
            ),
            {"status": "launched", "item_id": "owner/repo#ISSUE-2", "pane_id": "terminal_30"},
        ]
    )
    monkeypatch.setattr(session, "code", code)

    result = session.dispatch_once(scope="owner/repo", agent="pi")

    assert [entry.kwargs["target"] for entry in code.call_args_list] == [
        "owner/repo#ISSUE-1",
        "owner/repo#ISSUE-2",
    ]
    assert (result["status"], result["issue_id"]) == ("launched", "owner/repo#ISSUE-2")


def test_dispatch_propagates_any_other_launch_failure(monkeypatch, tmp_path):
    from workdash.work_state import ReadyWork, ScopedReadyWork

    session, *_ = _coding_session(monkeypatch, tmp_path, [])
    candidate = ReadyWork(_work_item(number=1, title="Issue"))
    monkeypatch.setattr(session, "_ready", lambda *args, **kwargs: ScopedReadyWork([candidate]))
    monkeypatch.setattr(
        session,
        "code",
        MagicMock(
            side_effect=WorkdashControlError(
                "github_error", "GitHub is unavailable.", status=HTTPStatus.BAD_GATEWAY
            )
        ),
    )

    with pytest.raises(WorkdashControlError, match="GitHub is unavailable"):
        session.dispatch_once(scope="owner/repo", agent="pi")


def test_dispatch_uses_current_reasons_when_pr_remains_actionable(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    pr = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        mergeable="CONFLICTING",
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _, ensure, launch, _ = _authored_session(monkeypatch, tmp_path)
    find = session.backend.github_client.find_ready_work
    calls = 0

    def resolve_conflict(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            pr["mergeable"] = "MERGEABLE"
        return find(**kwargs)

    monkeypatch.setattr(session.backend.github_client, "find_ready_work", resolve_conflict)
    result = session.dispatch_once(scope="owner/repo", agent="pi")

    assert (result["status"], result["issue_id"], result["pr_id"]) == (
        "launched",
        "owner/repo#ISSUE-1",
        "owner/repo#PR-51",
    )
    assert (result["action"], result["reasons"], result["mergeability"]) == (
        "fix_ci",
        ["fix_ci"],
        "mergeable",
    )
    assert ensure.call_args.args[1].number == 51
    assert launch.call_count == 1
    paragraphs = _action_paragraphs().lower()
    assert "has failing checks: tests" in paragraphs
    assert "merge conflict" not in paragraphs


@pytest.mark.parametrize("replacement_pr", [False, True])
def test_dispatch_briefs_current_github_work_after_revalidation(
    monkeypatch, tmp_path, replacement_pr
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    pr = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("old-check", "FAILURE")]},
    )
    session, _, ensure, launch, prepare = _authored_session(monkeypatch, tmp_path)
    issue = session.work_items[0]
    issue.analysis = "issue analysis"
    ready = session._ready
    calls = 0
    current_number = 52 if replacement_pr else 51
    current_head = "new-head"

    def change_after_revalidation(*args, **kwargs):
        nonlocal calls
        result = ready(*args, **kwargs)
        calls += 1
        if calls == 2:
            current = pr
            if replacement_pr:
                pr["state"] = "CLOSED"
                current = github.add_pull_request("owner/repo#52", closes=("owner/repo#1",))
            current["head"] = current_head
            current["checks"] = {current_head: [check_run("current-check", "FAILURE")]}
        return result

    monkeypatch.setattr(session, "_ready", change_after_revalidation)
    result = session.dispatch_once(scope="owner/repo", agent="pi")

    assert result["status"] == "launched"
    assert result["pr_id"] == "owner/repo#PR-51"
    assert result["failing_checks"] == ["old-check"]
    assert ensure.call_args.args[1].number == current_number
    assert prepare.call_args.kwargs["item"].number == current_number
    assert prepare.call_args.kwargs["analysis_path"] == session.analysis_url(issue)
    paragraphs = _action_paragraphs()
    assert f"https://github.com/owner/repo/pull/{current_number} at head {current_head}" in (
        paragraphs
    )
    assert "has failing checks: current-check" in paragraphs
    assert "old-check" not in paragraphs
    assert launch.call_count == 1
    supervised = session.autoclose._panes[("workdash-main", result["pane_id"])]
    assert supervised.item.number == current_number


def test_dispatch_uses_newly_actionable_pr_before_launch(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    first = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("old-check", "FAILURE")]},
    )
    second = github.add_pull_request("owner/other#52", closes=("owner/repo#1",))
    session, worktree, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    worktree.rmdir()
    main = tmp_path / "owner_other"
    main.mkdir()
    checkout = tmp_path / "owner_other_52"
    git = session.git
    git.repository_matches.side_effect = lambda path, repo: path == main and repo == "owner/other"
    git.find_worktree_for_branch.return_value = None
    git.local_branch_exists.return_value = False

    def create(_main, path, *_args, **_kwargs):
        path.mkdir()
        return False

    git.create_worktree.side_effect = create
    find = session.backend.github_client.find_ready_work
    calls = 0

    def switch_checks(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            first["checks"] = {HEAD_SHA: [check_run("old-check")]}
            second["checks"] = {HEAD_SHA: [check_run("new-check", "FAILURE")]}
        return find(**kwargs)

    monkeypatch.setattr(session.backend.github_client, "find_ready_work", switch_checks)
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    github_helper = MagicMock()
    github_helper.fetch_worktree_head.return_value = ("pr-52-branch", "owner/other")
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", github_helper.fetch_worktree_head
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)

    result = session.dispatch_once(scope="owner/repo#1", agent="pi")

    assert (result["status"], result["issue_id"], result["pr_id"], result["action"]) == (
        "launched",
        "owner/repo#ISSUE-1",
        "owner/other#PR-52",
        "fix_ci",
    )
    assert result["reasons"] == ["fix_ci"]
    assert result["group"] == launch.call_args.kwargs["group"] == "other"
    assert result["pane_id"] == "terminal_30"
    assert github_helper.fetch_worktree_head.call_args.args[0].number == 52
    assert "has failing checks: new-check" in _action_paragraphs()
    git.create_worktree.assert_called_once_with(
        main,
        checkout,
        "pr-52-branch",
        "origin/pr-52-branch",
        pr_head_repo="owner/other",
        pull_existing=False,
        publication=ANY,
    )
    launch.assert_called_once()
    assert Path(launch.call_args.args[0]) == checkout


@pytest.mark.parametrize("branch", ["local-pr-branch", "selected-pr-branch"])
@pytest.mark.parametrize("mode", ["dispatch", "autostart", "explicit-pr"])
@pytest.mark.parametrize(
    ("head_repo", "fork_remote", "tracking_remote", "tracking_branch", "matches"),
    [
        ("owner/repo", None, "origin", "selected-pr-branch", True),
        ("testuser/repo", "testuser/repo", "fork", "selected-pr-branch", True),
        ("testuser/repo", "testuser/repo", "origin", "selected-pr-branch", False),
        ("testuser/repo", "testuser/repo", "fork", "other-branch", False),
        ("testuser/repo", "testuser/repo", "fork", "ambiguous", False),
        ("testuser/repo", "testuser/repo", None, None, False),
        ("owner/repo", None, None, None, False),
        ("testuser/repo", "other/repo", None, None, False),
        ("testuser/repo", "testuser/repo", None, "partial", False),
        ("testuser/repo", "testuser/repo", None, "missing-ref", False),
        ("testuser/repo", "other/repo", "fork", "selected-pr-branch", False),
    ],
)
def test_issue_coding_verifies_selected_pr_in_real_worktree(
    monkeypatch,
    tmp_path,
    branch,
    mode,
    head_repo,
    fork_remote,
    tracking_remote,
    tracking_branch,
    matches,
):
    import workdash.repo_worktree as repo_worktree

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#50", closes=("owner/repo#1",))
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, worktree, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    session.work_items.append(
        replace(
            _work_item(number=1, title="PR", item_type=WorkItemType.PR),
            number=51,
            kind=WorkItemKind.AUTHORED_PR,
        )
    )
    worktree.rmdir()
    main = tmp_path / "owner_repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(main), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(main), "commit", "--allow-empty", "-qm", "initial"], check=True
    )
    subprocess.run(
        ["git", "-C", str(main), "remote", "add", "origin", "https://github.com/owner/repo.git"],
        check=True,
    )
    if fork_remote:
        subprocess.run(
            [
                "git",
                "-C",
                str(main),
                "remote",
                "add",
                "fork",
                f"https://github.com/{fork_remote}.git",
            ],
            check=True,
        )
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", "-qb", branch, str(worktree)], check=True
    )
    if tracking_remote is None and tracking_branch != "missing-ref":
        remote = "fork" if fork_remote else "origin"
        subprocess.run(
            [
                "git",
                "-C",
                str(main),
                "update-ref",
                f"refs/remotes/{remote}/selected-pr-branch",
                "HEAD",
            ],
            check=True,
        )
    if tracking_branch == "partial":
        subprocess.run(
            ["git", "-C", str(worktree), "config", f"branch.{branch}.remote", "fork"],
            check=True,
        )
    ambiguous = tracking_branch == "ambiguous"
    if ambiguous:
        tracking_branch = "selected-pr-branch"
    if tracking_remote:
        subprocess.run(
            [
                "git",
                "-C",
                str(main),
                "update-ref",
                f"refs/remotes/{tracking_remote}/{tracking_branch}",
                "HEAD",
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(worktree),
                "branch",
                "--set-upstream-to",
                f"{tracking_remote}/{tracking_branch}",
            ],
            check=True,
            capture_output=True,
        )
    if tracking_remote:
        assert (
            subprocess.check_output(
                ["git", "-C", str(worktree), "rev-parse", "--abbrev-ref", "@{upstream}"],
                text=True,
            ).strip()
            == f"{tracking_remote}/{tracking_branch}"
        )
    if ambiguous:
        subprocess.run(
            [
                "git",
                "-C",
                str(worktree),
                "config",
                "--add",
                f"branch.{branch}.merge",
                "refs/heads/other",
            ],
            check=True,
        )
    (worktree / "uncommitted.txt").write_text("keep this")
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    helper = MagicMock()
    helper.fetch_worktree_head.return_value = ("selected-pr-branch", head_repo)
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", helper.fetch_worktree_head
    )
    session.git = repo_worktree.GitHelper()
    git_run = subprocess.run
    pulls = []

    def run_git(command, **kwargs):
        if command[:4] == ["git", "-c", "fetch.hideRefs=worktrees/", "fetch"]:
            assert command[-1] == tracking_remote
            pulls.append(kwargs["cwd"])
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        return git_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_git)

    def run():
        if mode == "dispatch":
            return session.dispatch_once(scope="owner/repo#1", agent="pi")
        target = "owner/repo#PR-51" if mode == "explicit-pr" else "owner/repo#ISSUE-1"
        return session.code(target=target, agent="pi", autostart=True)

    if not matches:
        with pytest.raises(RuntimeError, match="selected-pr-branch"):
            run()
        launch.assert_not_called()
    else:
        result = run()
        assert result["status"] == "launched"
        if mode == "dispatch":
            assert (result["pr_id"], result["action"]) == ("owner/repo#PR-51", "fix_ci")
        launch.assert_called_once()
        assert Path(launch.call_args.args[0]) == worktree
    assert pulls == ([worktree] if matches else [])
    assert (worktree / "uncommitted.txt").read_text() == "keep this"
    assert (
        subprocess.check_output(
            ["git", "-C", str(worktree), "branch", "--show-current"], text=True
        ).strip()
        == branch
    )


def test_issue_coding_does_not_launch_when_pr_head_is_unavailable(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _worktree, ensure, launch, _ = _authored_session(monkeypatch, tmp_path)
    helper = MagicMock()
    helper.fetch_worktree_head.side_effect = RuntimeError("head unavailable")
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", helper.fetch_worktree_head
    )

    with pytest.raises(RuntimeError, match="head unavailable"):
        session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    ensure.assert_not_called()
    launch.assert_not_called()


@pytest.fixture
def issue_checkout_git_fake(monkeypatch, tmp_path):
    main = tmp_path / "owner_repo"
    main.mkdir()
    git = MagicMock(spec=GitHelper)
    git.repository_matches.side_effect = lambda path, repo: (path, repo) == (main, "owner/repo")
    git.find_worktree_for_branch.return_value = None
    git.local_branch_exists.side_effect = lambda path, branch: (path, branch) == (main, "issue-1")
    git.create_worktree.side_effect = lambda _main, path, *args, **kwargs: path.mkdir()
    monkeypatch.setattr(control_module, "GitHelper", lambda: git)


@pytest.fixture
def local_checkout_git(monkeypatch, tmp_path):
    def git(cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()

    origin = tmp_path / "origin"
    main = tmp_path / "owner_repo"
    url = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git(tmp_path, "init", "-q", "-b", "main", str(origin))
    git(origin, "config", "user.name", "Test")
    git(origin, "config", "user.email", "test@example.com")
    git(origin, "commit", "--allow-empty", "-qm", "initial")
    git(tmp_path, "clone", "-q", str(origin), str(main))
    git(main, "config", f"url.{origin}.insteadOf", url)
    git(main, "remote", "set-url", "origin", url)
    return git


def test_autodispatch_retry_reuses_divergent_checkout(monkeypatch, tmp_path, local_checkout_git):
    git = local_checkout_git
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    local = git(main, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Unpublished work")
    git(main, "branch", "feature", local)
    git(origin, "switch", "-c", "feature")
    git(origin, "commit", "--allow-empty", "-m", "Published work")
    head = git(origin, "rev-parse", "HEAD")
    git(origin, "switch", "main")

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    pr = github.add_pull_request(
        "owner/repo#9",
        closes=("owner/repo#1",),
        review_decision="APPROVED",
        head=head,
        checks={head: [check_run("tests", "FAILURE")]},
    )
    session, checkout, _, launch = _coding_session(monkeypatch, tmp_path, [])
    checkout.rmdir()
    session.config = replace(
        session.config,
        github_username="testuser",
        agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
    )
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", lambda item: ("feature", item.repo)
    )
    monkeypatch.setattr(session.autoclose, "supervise", MagicMock())
    launched = Event()
    open_agent = launch.side_effect

    def record_launch(*args, **kwargs):
        pane = open_agent(*args, **kwargs)
        launched.set()
        return pane

    launch.side_effect = record_launch
    first = session.start_autodispatch(scope="owner/repo#ISSUE-1", agent="pi", automerge=True)
    worker = session._autodispatch[first["id"]].thread
    try:
        worker.join(timeout=5)
        assert not worker.is_alive()
        failed = session.autodispatch_status(first["id"])["session"]
        assert failed["status"] == "failed"
        assert "reconcile the local branch" in failed["error"]
        launch.assert_not_called()
        assert git(checkout, "rev-parse", "HEAD") == local

        pr["checks"][head] = [check_run("tests")]
        retry = session.retry_autodispatch(first["id"])
        worker = session._autodispatch[retry["id"]].thread
        assert launched.wait(5), session.autodispatch_status(retry["id"])
        launch.assert_called_once()
        cwd, prompt = launch.call_args.args
        assert Path(cwd) == checkout
        assert git(checkout, "rev-parse", "HEAD") == local
        assert "Reconcile unpublished work" in prompt
        assert f"published head {head}" in prompt
    finally:
        session.stop_autodispatch_sessions()
        worker.join(timeout=5)
        assert not worker.is_alive()


def test_cli_reports_tracking_failure_without_losing_existing_pr_branch(
    monkeypatch, tmp_path, local_checkout_git, capsys
):
    import socket

    from workdash.workdash import main as cli

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    session, worktree, _, launch = _coding_session(
        monkeypatch, tmp_path, [], primary_address=("127.0.0.1", port)
    )
    worktree.rmdir()
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    git = local_checkout_git
    git(origin, "branch", "feature")
    git(main, "branch", "feature")
    local_head = git(main, "rev-parse", "feature")
    pr = replace(
        _work_item(number=1, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
    )
    session.work_items = [pr]
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("feature", pr.repo)
    github.fetch_linked_issues_for_pull_request.return_value = ()
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    lock = main / ".git/config.lock"
    lock.touch()
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        assert cli(["--host", f"127.0.0.1:{port}", "code", "owner/repo#PR-1"]) == 1
    finally:
        server.stop()
        lock.unlink()

    error = capsys.readouterr().err
    assert f"Failed to configure tracking for feature in {worktree}" in error
    assert "exit " in error
    assert "could not lock config file" not in error
    launch.assert_not_called()
    assert git(main, "rev-parse", "feature") == local_head
    assert not worktree.exists()
    assert f"worktree {worktree}" not in git(main, "worktree", "list", "--porcelain").splitlines()


def test_code_rechecks_pr_tracking_after_the_merge_hook(monkeypatch, tmp_path, local_checkout_git):
    session, checkout, _, launch = _coding_session(monkeypatch, tmp_path, [])
    checkout.rmdir()
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    git = local_checkout_git
    git(origin, "switch", "-c", "feature")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", "--track", "-b", "feature", str(checkout), "origin/feature")
    git(origin, "commit", "--allow-empty", "-qm", "Published work")
    hook = main / ".git/hooks/post-merge"
    hook.write_text("#!/bin/sh\ngit config branch.feature.merge refs/heads/main\n")
    hook.chmod(0o755)
    pr = replace(
        _work_item(number=1, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
    )
    session.work_items = [pr]
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("feature", pr.repo)
    github.fetch_linked_issues_for_pull_request.return_value = ()
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)

    with pytest.raises(RuntimeError, match="Cannot verify worktree .* owner/repo's branch feature"):
        session.code(target="owner/repo#PR-1")

    launch.assert_not_called()
    assert git(checkout, "config", "branch.feature.merge") == "refs/heads/main"
    assert git(checkout, "rev-parse", "HEAD") == git(origin, "rev-parse", "feature")


@pytest.mark.parametrize("action", ["edit", "code"])
def test_pr_launch_does_not_use_root_after_branch_switch(
    monkeypatch, tmp_path, local_checkout_git, observe_lock_contention, action
):
    session, checkout, _, launch_agent = _coding_session(monkeypatch, tmp_path, [])
    checkout.rmdir()
    main = tmp_path / "owner_repo"
    git = local_checkout_git
    # Tracking alone does not distinguish the two local branches.
    git(main, "branch", "--track", "next", "origin/main")
    original_tip = git(main, "rev-parse", "refs/heads/next")
    pr = replace(
        _work_item(number=1, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
    )
    session.work_items = [pr]
    session.config = replace(
        session.config, editors={"code": EditorConfig(command="code", needs_pane=False)}
    )
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("main", pr.repo)
    github.fetch_linked_issues_for_pull_request.return_value = ()
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    launch_editor = MagicMock()
    monkeypatch.setattr(control_module.agent_execution.executor, "launch_editor", launch_editor)
    wait_for_root = observe_lock_contention(git_module._repository_locks, (main, "FETCH_HEAD"))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with session.git.checkout_refresh_lock(main):
            opening = pool.submit(getattr(session, action), target="owner/repo#PR-1")
            assert wait_for_root(), f"{action} did not wait for the root switch"
            origin = tmp_path / "origin"
            git(origin, "branch", "next")
            git(origin, "switch", "next")
            git(main, "fetch", "origin")
            git(main, "remote", "set-head", "origin", "next")
            git(main, "switch", "next")
            git(origin, "switch", "main")
            git(origin, "commit", "--allow-empty", "-qm", "Published PR update")
            git(origin, "switch", "next")
        if action == "code":
            with pytest.raises(RuntimeError, match="changed branches.*Retry"):
                opening.result(5)
            launch_agent.assert_not_called()
        else:
            assert Path(opening.result(5)["cwd"]) == checkout
            assert git(checkout, "branch", "--show-current") == "main"
            launch_editor.assert_called_once_with(["code"], cwd=str(checkout))
    assert git(main, "branch", "--show-current") == "next"
    assert git(main, "rev-parse", "refs/heads/next") == original_tip
    if action == "code":
        assert git(main, "rev-parse", "refs/remotes/origin/main") == original_tip


@pytest.mark.parametrize(
    ("take_over", "switch_on_close"),
    [(False, False), (True, False), (True, True)],
    ids=["no-claim", "before-orphan-close", "during-orphan-close"],
)
def test_code_rechecks_shared_pr_branch_before_launch(
    monkeypatch, tmp_path, local_checkout_git, take_over, switch_on_close
):
    panes = []
    session, checkout, _, launch_agent = _coding_session(monkeypatch, tmp_path, panes)
    checkout.rmdir()
    main = tmp_path / "owner_repo"
    git = local_checkout_git
    git(main, "branch", "--track", "next", "origin/main")
    pr = replace(
        _work_item(number=1, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
    )
    session.work_items = [pr]
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("main", pr.repo)
    github.fetch_linked_issues_for_pull_request.return_value = ()
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    prompt = control_module.build_launch_agent_prompt
    checked_claims = False

    def list_panes(_session):
        nonlocal checked_claims
        if prompt.called and not checked_claims:
            assert prompt.call_args.kwargs["repo_path"] == str(main)
            assert git(main, "branch", "--show-current") == "main"
            checked_claims = True
            if not switch_on_close:
                git(main, "switch", "next")
            if take_over:
                panes.append({"id": 8, "title": "code_owner_repo", "pane_cwd": str(main)})
        return list(panes)

    def close_orphan(*_):
        panes.clear()
        if switch_on_close:
            git(main, "switch", "next")

    close_pane = MagicMock(side_effect=close_orphan)
    monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close_pane)

    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", list_panes)

    with pytest.raises(RuntimeError, match="changed branches.*Retry the action"):
        session.code(target="owner/repo#PR-1", take_over=take_over)

    assert git(main, "branch", "--show-current") == "next"
    launch_agent.assert_not_called()
    if switch_on_close:
        close_pane.assert_called_once_with(session.zellij_session, "terminal_8")
        assert not panes
    else:
        close_pane.assert_not_called()


@pytest.mark.parametrize("switch_on_close", [False, True], ids=["before-close", "during-close"])
def test_autodispatch_reconciliation_rechecks_shared_pr_branch(
    monkeypatch, tmp_path, local_checkout_git, switch_on_close
):
    from workdash.autodispatch import _ResumedPullRequestTarget
    from workdash.work_state import PullRequestWorkState

    root = tmp_path / "owner_repo"
    panes = [{"id": 8, "title": "code_owner_repo", "pane_cwd": str(root)}]
    session, checkout, _, launch_agent = _coding_session(monkeypatch, tmp_path, panes)
    checkout.rmdir()
    git = local_checkout_git
    git(root, "branch", "--track", "next", "origin/main")
    (root / "local.txt").write_text("Unpublished work")
    pr = replace(
        _work_item(number=9, title="PR", item_type=WorkItemType.PR),
        kind=WorkItemKind.AUTHORED_PR,
    )
    target = _ResumedPullRequestTarget(session.work_items[0], pr, explicit=False)
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("main", pr.repo)
    pr_state = PullRequestWorkState(
        item=pr,
        state="OPEN",
        author="testuser",
        linked_issues=(),
        head_sha=git(root, "rev-parse", "HEAD"),
        head_writable=True,
        base_ref="main",
        base_head_sha="base",
        mergeability="mergeable",
        review_decision="APPROVED",
        ci_status="passing",
        failing_checks=(),
        feedback=(),
    )
    before_launch = MagicMock()
    switched = False

    def list_panes(_session):
        nonlocal switched
        if before_launch.called and not switch_on_close and not switched:
            git(root, "switch", "next")
            switched = True
        return list(panes)

    def close_orphan(*_):
        panes.clear()
        if switch_on_close:
            assert git(root, "branch", "--show-current") == "main"
            git(root, "switch", "next")

    close_pane = MagicMock(side_effect=close_orphan)
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", list_panes)
    monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close_pane)

    with pytest.raises(RuntimeError, match="changed branches.*Retry the action"):
        session._launch_resumed_work(
            target=target,
            pr=pr_state,
            agent="pi",
            group="owner_repo",
            before_launch=before_launch,
            allow_behind=True,
            leave_if_clean=False,
        )

    before_launch.assert_called_once()
    assert git(root, "branch", "--show-current") == "next"
    assert (root / "local.txt").read_text() == "Unpublished work"
    launch_agent.assert_not_called()
    if switch_on_close:
        close_pane.assert_called_once_with(session.zellij_session, "terminal_8")
        assert not panes
    else:
        close_pane.assert_not_called()
        assert [pane["id"] for pane in panes] == [8]


def test_dispatch_checks_out_pull_request_head_branch(monkeypatch, tmp_path, local_checkout_git):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, worktree, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    worktree.rmdir()
    local_checkout_git(tmp_path / "origin", "branch", "existing-pr-branch")
    session.git = GitHelper()
    monkeypatch.setattr(
        session.backend.github_client,
        "fetch_worktree_head",
        lambda item: ("existing-pr-branch", item.repo),
    )
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    start = launch.side_effect

    def start_in_checkout(cwd, *args, **kwargs):
        assert Path(cwd) == worktree
        assert local_checkout_git(cwd, "branch", "--show-current") == "existing-pr-branch"
        assert (
            local_checkout_git(cwd, "rev-parse", "--abbrev-ref", "@{upstream}")
            == "origin/existing-pr-branch"
        )
        return start(cwd, *args, **kwargs)

    launch.side_effect = start_in_checkout
    result = session.dispatch_once(scope="owner/repo", agent="pi")

    assert result["status"] == "launched"
    launch.assert_called_once()


@pytest.mark.parametrize("scope", ["owner/repo", "owner/repo#1"])
def test_dispatch_rechecks_conflict_before_launch(monkeypatch, tmp_path, scope):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    pr = github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), mergeable="CONFLICTING")
    session = _ready_session(tmp_path)
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: [])
    original = session.backend.github_client.find_ready_work

    def find_then_resolve(**kwargs):
        result = original(**kwargs)
        pr["mergeable"] = "MERGEABLE"
        return result

    monkeypatch.setattr(session.backend.github_client, "find_ready_work", find_then_resolve)
    launch = MagicMock()
    monkeypatch.setattr(session, "code", launch)

    assert session.dispatch_once(scope=scope) == {
        "status": "no_ready_task",
        "scope": scope,
    }
    launch.assert_not_called()


@pytest.mark.parametrize("all_reasons", [False, True], ids=["failed-ci", "all-reasons"])
def test_dispatch_resumes_existing_pr_and_passes_its_reasons_to_the_agent(
    monkeypatch, tmp_path, all_reasons
):
    import workdash.repo_worktree as repo_worktree

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#42", created="2026-01-02T00:00:00Z")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#42",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
        **(
            {
                "mergeable": "CONFLICTING",
                "threads": [thread(comment("reviewer", created=AFTER_PUSH))],
            }
            if all_reasons
            else {}
        ),
    )
    panes = []
    session, _, _, launch, _ = _authored_session(monkeypatch, tmp_path, panes)
    main = tmp_path / "owner_repo"
    path = tmp_path / "owner_repo_51"
    branch = "fix-ci-51"
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    subprocess.run(["git", "init", "-qb", "main", str(main)], check=True)
    git = ["git", "-C", str(main)]
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    subprocess.run(
        [*git, "remote", "add", "origin", "https://github.com/owner/repo.git"], check=True
    )
    subprocess.run([*git, "update-ref", f"refs/remotes/origin/{branch}", "HEAD"], check=True)
    subprocess.run(
        [*git, "worktree", "add", "-q", "--track", "-b", branch, str(path), f"origin/{branch}"],
        check=True,
    )
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda *_, **_kwargs: None)
    session.git = GitHelper()
    session.backend.github_client.fetch_worktree_head.side_effect = lambda item: (
        f"fix-ci-{item.number}",
        item.repo,
    )
    scope = "owner/repo#42" if all_reasons else "owner/repo"
    if not all_reasons:
        assert [item["id"] for item in session.ready(scope=scope)["items"]] == [
            "owner/repo#ISSUE-42",
            "owner/repo#ISSUE-1",
        ]

    result = session.dispatch_once(scope=scope, agent="pi")

    expected = ["address_review", "fix_merge_conflicts", "fix_ci"] if all_reasons else ["fix_ci"]
    assert (result["status"], result["issue_id"], result["action"], result["reasons"]) == (
        "launched",
        "owner/repo#ISSUE-42",
        expected[0],
        expected,
    )
    assert result["pane_id"] == f"terminal_{panes[0]['id']}"
    assert result["autoclose_enabled"] is True
    assert (result["session"], result["pane_id"]) in session.autoclose._panes
    launch.assert_called_once()
    assert result["pr_id"] == "owner/repo#PR-51"
    assert launch.call_args.args[0] == panes[0]["pane_cwd"] == result["cwd"] == str(path)
    assert (
        subprocess.check_output(["git", "branch", "--show-current"], cwd=path, text=True).strip()
        == branch
    )
    paragraphs = _action_paragraphs()
    if all_reasons:
        assert (
            paragraphs.index("https://github.com/comment/")
            < paragraphs.index("confirmed merge conflicts")
            < paragraphs.index("failing checks: tests")
        )
        assert list(github.pull_requests) == ["owner/repo#51"]
    else:
        [state] = session.backend.github_client.evaluate_pull_requests(
            [("owner/repo", 51)],
            github_username=session.config.github_username,
            todo_repository=session.config.todo_repository,
        )
        assert state.action == "fix_ci"
        assert _prompt_arguments()["work_action"] == "fix_ci"


def test_dispatch_groups_nested_descendant_by_its_own_repository(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/parent#42", state="CLOSED")
    github.add_issue("owner/parent#43", parent="owner/parent#42")
    github.add_issue("owner/child#7", parent="owner/parent#43")
    github.add_issue("owner/parent#50")
    session, _, ensure, launch = _coding_session(monkeypatch, tmp_path, [])
    session.config = replace(session.config, github_username="testuser")

    result = session.dispatch_once(scope="owner/parent#42")

    assert (result["status"], result["issue_id"], result["pane_id"], result["group"]) == (
        "launched",
        "owner/child#ISSUE-7",
        "terminal_30",
        "child",
    )
    launch.assert_called_once()
    assert launch.call_args.kwargs["group"] == "child"
    ensure.assert_called_once()
    item = ensure.call_args.args[1]
    assert (item.repo, item.number) == ("owner/child", 7)


def test_dispatch_briefs_the_ci_wait_when_the_conflict_disappears_after_revalidation(
    monkeypatch, tmp_path
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    pr = github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        mergeable="CONFLICTING",
        checks={HEAD_SHA: [check_run("tests", None, status="IN_PROGRESS")]},
    )
    session, _, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    ready = session._ready

    def resolve_after_recheck(scope, *args, **kwargs):
        result = ready(scope, *args, **kwargs)
        if scope == "owner/repo#ISSUE-1":
            pr["mergeable"] = "MERGEABLE"
        return result

    monkeypatch.setattr(session, "_ready", resolve_after_recheck)
    result = session.dispatch_once(scope="owner/repo#1")

    assert (result["status"], result["issue_id"], result["pane_id"]) == (
        "launched",
        "owner/repo#ISSUE-1",
        "terminal_30",
    )
    assert result["action"] == "fix_merge_conflicts"
    launch.assert_called_once()
    paragraphs = _action_paragraphs()
    assert "https://github.com/owner/repo/pull/51" in paragraphs
    assert "wait for its checks to finish" in paragraphs
    assert "cannot merge cleanly" not in paragraphs
    assert result["autoclose_enabled"] is True
    assert (result["session"], result["pane_id"]) in session.autoclose._panes


def test_dispatch_retries_a_transient_github_launch_context_read(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    session, _, _, launch = _coding_session(monkeypatch, tmp_path, [])
    session.config = replace(session.config, github_username="testuser")
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )
    run = subprocess.run
    responses = iter([failure("HTTP 502"), {"state": "OPEN", "title": "Fix the thing"}])
    reads = []

    def flaky(command, *args, **kwargs):
        if command[:3] != ["gh", "issue", "view"]:
            return run(command, *args, **kwargs)
        reads.append(command[:4])
        response = next(responses)
        if isinstance(response, subprocess.CalledProcessError):
            raise response
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(response))

    monkeypatch.setattr(subprocess, "run", flaky)
    result = session.dispatch_once(scope="owner/repo")

    assert (result["status"], result["issue_id"], result["action"], result["pane_id"]) == (
        "launched",
        "owner/repo#ISSUE-42",
        "implement",
        "terminal_30",
    )
    assert reads == [["gh", "issue", "view", "42"]] * 2
    launch.assert_called_once()
    assert "https://github.com/owner/repo/issues/42" in _launched_prompt(launch)


def test_dispatch_uses_cross_repo_pr_for_default_group(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/parent#1")
    github.add_pull_request(
        "owner/implementation#51", closes=("owner/parent#1",), mergeable="CONFLICTING"
    )
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: [])
    session = _ready_session(tmp_path)
    launch = MagicMock(return_value={"status": "launched", "pane_id": "terminal_1"})
    monkeypatch.setattr(session, "code", launch)
    result = session.dispatch_once(scope="owner/parent#1")
    assert result["pr_id"] == "owner/implementation#PR-51"
    assert launch.call_args.kwargs["target"] == "owner/parent#ISSUE-1"
    assert launch.call_args.kwargs["group"] == "implementation"


def test_dispatch_does_not_skip_an_unconfirmed_launch(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    session, path, _, launch = _coding_session(monkeypatch, tmp_path, [])
    session.config = replace(
        session.config, github_username="testuser", todo_repository="testuser/todos"
    )
    session._unconfirmed_launches[str(path)] = float("inf")
    with pytest.raises(WorkdashControlError) as error:
        session.dispatch_once(scope="owner/repo")
    assert error.value.code == "launch_unconfirmed"
    launch.assert_not_called()


def test_dispatch_resumes_the_actionable_pr_among_multiple_authored_prs(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#50", closes=("owner/repo#1",))
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, _, ensure, launch, prepare = _authored_session(monkeypatch, tmp_path)

    result = session.dispatch_once(scope="owner/repo#1", agent="pi")

    assert (result["pr_id"], result["action"]) == ("owner/repo#PR-51", "fix_ci")
    assert ensure.call_args.args[1].number == 51
    assert prepare.call_args.kwargs["item"].number == 51
    assert "has failing checks: tests" in _action_paragraphs()
    assert launch.call_count == 1
    assert result["autoclose_enabled"] is True


@pytest.mark.parametrize(
    "case", ["default", "no-upstream", "wrong-remote", "wrong-branch", "ambiguous"]
)
def test_dispatch_rejects_invalid_issue_branch_upstream(monkeypatch, tmp_path, case):
    import workdash.repo_worktree as repo_worktree

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, worktree, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    worktree.rmdir()
    remote = tmp_path / "remote.git"
    main = tmp_path / "owner_repo"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(main)], check=True)

    def git(*args, cwd=main):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()

    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git("remote", "set-url", "origin", "https://github.com/owner/repo.git")
    git("commit", "--allow-empty", "-qm", "initial")
    git("push", "-qu", "origin", "main")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git("worktree", "add", "-b", "issue-1", str(worktree), "origin/HEAD")
    git("commit", "--allow-empty", "-qm", "issue work", cwd=worktree)
    git("push", "origin", "HEAD", cwd=worktree)
    issue_head = git("rev-parse", "HEAD", cwd=worktree)
    assert git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=worktree) == "origin/main"
    git("commit", "--allow-empty", "-qm", "default advanced")
    git("push", "origin", "main")
    if case == "no-upstream":
        git("branch", "--unset-upstream", cwd=worktree)
    elif case == "wrong-remote":
        git("remote", "add", "other", "https://github.com/other/repo.git")
        git("config", "branch.issue-1.remote", "other")
    elif case == "wrong-branch":
        git("config", "branch.issue-1.merge", "refs/heads/other")
    elif case == "ambiguous":
        git("config", "--add", "branch.issue-1.merge", "refs/heads/other")
    (worktree / "uncommitted.txt").write_text("keep this")

    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    helper = MagicMock()
    helper.fetch_worktree_head.return_value = ("issue-1", "owner/repo")
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", helper.fetch_worktree_head
    )
    session.git = repo_worktree.GitHelper()

    config_before = subprocess.run(
        [
            "git",
            "-C",
            str(worktree),
            "config",
            "--get-regexp",
            r"^branch\.issue-1\.(remote|merge)$",
        ],
        capture_output=True,
        text=True,
    ).stdout
    with pytest.raises(RuntimeError, match="configure its upstream"):
        session.dispatch_once(scope="owner/repo#1", agent="pi")
    launch.assert_not_called()
    assert (
        subprocess.run(
            [
                "git",
                "-C",
                str(worktree),
                "config",
                "--get-regexp",
                r"^branch\.issue-1\.(remote|merge)$",
            ],
            capture_output=True,
            text=True,
        ).stdout
        == config_before
    )
    assert git("rev-parse", "HEAD", cwd=worktree) == issue_head
    assert (worktree / "uncommitted.txt").read_text() == "keep this"


@pytest.mark.parametrize(
    "case", ["tracked", "default", "wrong-remote", "wrong-branch", "ambiguous", "wrong-checkout"]
)
def test_dispatch_resumes_pushed_targeted_todo_branch(monkeypatch, tmp_path, case):
    import workdash.repo_worktree as repo_worktree

    github = install_fake_github(monkeypatch)
    github.add_issue("testuser/todos#7", body=todo_body("owner/other"))
    github.add_pull_request(
        "owner/other#51",
        closes=("testuser/todos#7",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, placeholder, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    placeholder.rmdir()
    session.config = replace(session.config, todo_repository="testuser/todos")
    todo = _work_item(number=7, title="Todo")
    todo.repo = "testuser/todos"
    todo.todo_target = "owner/other"
    session.work_items.append(todo)
    remote = tmp_path / "remote.git"
    main = tmp_path / "owner_other"
    worktree = tmp_path / "owner_other_todo_7"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(main)], check=True)

    def git(*args, cwd=main):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()

    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", f"url.{remote}.insteadOf", "https://github.com/owner/other.git")
    git("remote", "set-url", "origin", "https://github.com/owner/other.git")
    git("commit", "--allow-empty", "-qm", "initial")
    git("push", "-qu", "origin", "main")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git("worktree", "add", "-b", "wt-7", str(worktree), "origin/HEAD")
    git("commit", "--allow-empty", "-qm", "todo work", cwd=worktree)
    git("push", "origin", "HEAD", cwd=worktree)
    head = git("rev-parse", "HEAD", cwd=worktree)
    assert git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=worktree) == "origin/main"
    git("merge", "--ff-only", "wt-7")
    git("commit", "--allow-empty", "-qm", "default advanced")
    git("push", "origin", "main")
    if case == "tracked":
        git("branch", "--set-upstream-to", "origin/wt-7", cwd=worktree)
    elif case == "wrong-remote":
        git("remote", "add", "other", "https://github.com/other/repo.git")
        git("config", "branch.wt-7.remote", "other")
    elif case == "wrong-branch":
        git("config", "branch.wt-7.merge", "refs/heads/other")
    elif case == "ambiguous":
        git("config", "--add", "branch.wt-7.merge", "refs/heads/other")
    elif case == "wrong-checkout":
        git("checkout", "-qb", "other-branch", cwd=worktree)
    (worktree / "uncommitted.txt").write_text("keep this")

    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    helper = MagicMock()
    helper.fetch_worktree_head.return_value = ("wt-7", "owner/other")
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", helper.fetch_worktree_head
    )
    session.git = repo_worktree.GitHelper()
    panes = []
    monkeypatch.setattr(
        control_module.launcher.zellij, "load_zellij_panes", lambda _session: list(panes)
    )
    launch.side_effect = lambda repo, *_args, **_kwargs: (
        panes.append({"id": 30, "title": "code_owner_other_todo_7", "pane_cwd": repo})
        or SimpleNamespace(
            session=None, pane_id="terminal_30", pane_title="code_owner_other_todo_7", cwd=repo
        )
    )

    if case == "tracked":
        result = session.dispatch_once(scope="owner/other#ISSUE-WT7", agent="pi")
        assert result["status"] == "launched"
        launch.assert_called_once()
        assert Path(launch.call_args.args[0]) == worktree
        assert git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=worktree) == "origin/wt-7"
    else:
        with pytest.raises(RuntimeError, match="wt-7"):
            session.dispatch_once(scope="owner/other#ISSUE-WT7", agent="pi")
        launch.assert_not_called()
    assert git("branch", "--show-current", cwd=worktree) == (
        "other-branch" if case == "wrong-checkout" else "wt-7"
    )
    assert git("rev-parse", "HEAD", cwd=worktree) == head
    assert (worktree / "uncommitted.txt").read_text() == "keep this"


def test_untracked_pr_branch_requires_upstream(monkeypatch, tmp_path):
    import workdash.repo_worktree as repo_worktree

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, worktree, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    worktree.rmdir()
    main = tmp_path / "owner_repo"

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(main), *args], check=True, capture_output=True, text=True
        )

    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("commit", "--allow-empty", "-qm", "initial")
    git("remote", "add", "origin", "https://github.com/owner/repo.git")
    git("update-ref", "refs/remotes/origin/selected-pr-branch", "HEAD")
    git(
        "worktree",
        "add",
        "--no-track",
        "-qb",
        "selected-pr-branch",
        str(worktree),
        "origin/selected-pr-branch",
    )
    (worktree / "uncommitted.txt").write_text("keep this")
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    helper = MagicMock()
    helper.fetch_worktree_head.return_value = ("selected-pr-branch", "owner/repo")
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", helper.fetch_worktree_head
    )
    session.git = repo_worktree.GitHelper()
    with pytest.raises(RuntimeError, match="configure its upstream"):
        session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    launch.assert_not_called()
    assert (worktree / "uncommitted.txt").read_text() == "keep this"
    assert git("branch", "--show-current").stdout.strip() == "main"
    assert (
        subprocess.check_output(
            ["git", "-C", str(worktree), "branch", "--show-current"], text=True
        ).strip()
        == "selected-pr-branch"
    )


def test_dispatch_rejects_unverified_branch_worktree_before_pull(monkeypatch, tmp_path):
    import workdash.repo_worktree as repo_worktree

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, placeholder, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    placeholder.rmdir()
    main = tmp_path / "owner_repo"
    worktree = tmp_path / "custom-worktree"

    def git(*args):
        return subprocess.check_output(["git", "-C", str(main), *args], text=True).strip()

    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("commit", "--allow-empty", "-qm", "initial")
    git("remote", "add", "origin", "https://github.com/owner/repo.git")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("worktree", "add", "-qb", "selected-pr-branch", str(worktree), "origin/main")
    helper = MagicMock()
    helper.fetch_worktree_head.return_value = ("selected-pr-branch", "owner/repo")
    monkeypatch.setattr(
        session.backend.github_client, "fetch_worktree_head", helper.fetch_worktree_head
    )
    session.git = repo_worktree.GitHelper()
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    git_run = subprocess.run

    def run_git(command, **kwargs):
        if command == ["git", "-c", "fetch.hideRefs=worktrees/", "fetch", "--atomic", "origin"]:
            pytest.fail("pulled an unverified PR head")
        return git_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_git)

    with pytest.raises(RuntimeError, match="configure its upstream"):
        session.dispatch_once(scope="owner/repo#1", agent="pi")
    launch.assert_not_called()


def test_ready_and_code_share_replaceable_github_state(monkeypatch, tmp_path):
    from workdash.backend import WorkdashBackend
    from workdash.work_state import PullRequestWorkState, ReadyWork, ScopedReadyWork

    panes = []
    session, _, _, launch, _ = _authored_session(monkeypatch, tmp_path, panes)
    item = session.work_items[0]
    pr = _work_item(number=2, title="Linked PR", item_type=WorkItemType.PR)
    pr.kind = WorkItemKind.AUTHORED_PR
    state = PullRequestWorkState(
        item=pr,
        state="OPEN",
        author="testuser",
        linked_issues=(item,),
        head_sha="head1",
        head_writable=True,
        base_ref="main",
        base_head_sha="base1",
        mergeability="mergeable",
        review_decision=None,
        ci_status="failing",
        failing_checks=("tests",),
        feedback=(),
    )

    class FakeGitHub:
        def __init__(self):
            self.state = state
            self.lookups = []

        def find_ready_work(self, **kwargs):
            self.lookups.append("ready")
            return ScopedReadyWork(
                [ReadyWork(item=item, pull_request=self.state)] if self.state.ready else []
            )

        def work_pull_request(self, item, **kwargs):
            self.lookups.append("linked PR")
            return self.state

        def fetch_worktree_head(self, item):
            return ("pr-branch", item.repo)

        def fetch_launch_context(self, item):
            self.lookups.append("context")
            return {"title": "Context from fake GitHub"}

        def fetch_analysis_context(self, item):
            self.lookups.append("analysis context")
            return {"body": "Analysis from fake GitHub"}

    github = FakeGitHub()
    git = session.git
    config = replace(session.config, agents={"pi": AgentConfig(launch="pi", analyze="pi")})
    backend = WorkdashBackend(github_client=github, config=config, cache_root=tmp_path / "cache")
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    session.git = git
    prompts = []
    monkeypatch.setattr(
        control_module.agent_execution.executor,
        "run_in_pane",
        lambda **kwargs: prompts.append(kwargs["prompt"]) or "Analysis result",
    )
    backend.analyze_item(
        item, "pi", cwd=str(tmp_path), zellij_session="workdash-main", group="repo"
    )
    assert "Analysis from fake GitHub" in prompts[0]
    monkeypatch.setattr(
        control_module, "build_launch_agent_prompt", launcher_module.build_launch_agent_prompt
    )

    assert session.ready(scope="owner/repo")["items"][0]["action"] == "fix_ci"
    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)
    assert result["status"] == "launched"
    assert "Context from fake GitHub" in _launched_prompt(launch)
    assert "has failing checks: tests" in _launched_prompt(launch)
    panes.clear()
    github.state = replace(
        state, ci_status="passing", failing_checks=(), mergeability="conflicting"
    )
    assert session.ready(scope="owner/repo")["items"][0]["action"] == "fix_merge_conflicts"
    assert backend.github_client.work_pull_request(item).action == "fix_merge_conflicts"
    assert (
        session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)["status"]
        == "launched"
    )
    assert "GitHub reports merge conflicts" in _launched_prompt(launch)
    assert "has failing checks: tests" not in _launched_prompt(launch)
    assert github.lookups == [
        "analysis context",
        "ready",
        "linked PR",
        "context",
        "ready",
        "linked PR",
        "linked PR",
        "context",
    ]


def test_zellij_replacement_tracks_terminal_and_coding_lifecycle(monkeypatch, tmp_path):
    class FakeZellij:
        def __init__(self):
            self.panes = {}
            self.content = {}
            self.launches = []

        def launch_pane(
            self,
            repo_path,
            command,
            *,
            context,
            work_action,
            zellij_session,
            group=None,
            tmpdir_prefix=None,
        ):
            self.launches.append((repo_path, command, context, work_action, zellij_session, group))
            pane_number = len(self.launches)
            pane_id = f"terminal_{pane_number}"
            title = f"{work_action}_{Path(repo_path).name}"
            self.panes[pane_id] = {"id": pane_number, "title": title, "pane_cwd": repo_path}
            self.content[pane_id] = ""
            return launcher_module.ZellijPaneLaunch(zellij_session, pane_id, title, repo_path)

        def list_workdash_panes(self, session):
            assert session == "workdash-test"
            return list(self.panes.values())

        def send_zellij_pane_input(self, session, pane_id, data, *, raw=False):
            self.content[pane_id] += data + ("" if raw else "\n")

        def dump_zellij_pane(self, session, pane_id, *, full=False):
            return self.content[pane_id]

        def close_zellij_pane(self, session, pane_id):
            del self.panes[pane_id]

    fake = FakeZellij()
    monkeypatch.setattr(launcher_module, "zellij", fake)
    install_worktree_fake(monkeypatch, lambda *args, **kwargs: str(tmp_path))
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(control_module, "get_merge_base", lambda path, **kwargs: None)
    monkeypatch.setattr(control_module, "build_launch_agent_prompt", lambda *a, **k: "It's a task")
    monkeypatch.setenv("SHELL", "/bin/sh")
    item = _work_item(number=1, title="Task")
    session = WorkdashSession(
        config=WorkdashConfig(agents={"pi": AgentConfig(launch="pi --model 'a b'")}),
        backend=MagicMock(),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-test",
        primary_address=("127.0.0.1", 18765),
    )
    launch = session.terminal(target="owner/repo#ISSUE-1")
    pane_id = launch["pane_id"]
    assert [pane["pane_id"] for pane in session.info()["panes"]] == [pane_id]
    session.pane_send(pane_id=pane_id, data="hello")
    assert session.pane_content(pane_id=pane_id)["content"] == "hello\n"
    session.pane_close(pane_id=pane_id)
    assert session.info()["panes"] == []

    coding = session.code(target="owner/repo#ISSUE-1", agent="pi", group="my group")
    assert coding["status"] == "launched"
    assert coding["session"] == "workdash-test"
    assert coding["pane_id"] == "terminal_2"
    assert coding["cwd"] == str(tmp_path)
    repo_path, command, context, action, selected_session, group = fake.launches[-1]
    assert (repo_path, context, action, selected_session, group) == (
        str(tmp_path),
        "Failed to launch coding agent in zellij",
        "code",
        "workdash-test",
        "my group",
    )
    assert command[:2] == ["/bin/sh", "-ic"]
    assert shlex.split(command[2]) == ["pi", "--model", "a b", "It's a task"]
    assert session.code(target="owner/repo#ISSUE-1", agent="pi")["status"] == "already_running"
    assert [pane["pane_id"] for pane in session.info()["panes"]] == ["terminal_2"]
    session.pane_send(pane_id="terminal_2", data="continue")
    assert session.pane_content(pane_id="terminal_2")["content"] == "continue\n"
    session.pane_close(pane_id="terminal_2")
    assert session.info()["panes"] == []


def test_review_compatibility_delegates_raw_output_to_current_executor(monkeypatch):
    from workdash import agent_execution
    from workdash.analyzer import Analyzer

    item = _work_item(number=1, title="Task")
    fake = MagicMock()
    fake.run_in_pane.return_value = "  raw output\n"
    monkeypatch.setattr(agent_execution, "executor", fake)
    result = Analyzer()._run_analysis_command(
        item=item,
        prompt="review prompt",
        command_tokens=["agent", "-p"],
        cwd="/tmp",
        work_action="review",
        zellij_session="workdash-main",
        group="repo",
    )
    assert result == "  raw output\n"
    fake.run_in_pane.assert_called_once_with(
        item=item,
        prompt="review prompt",
        command_tokens=["agent", "-p"],
        cwd="/tmp",
        work_action="review",
        zellij_session="workdash-main",
        group="repo",
    )


def test_session_uses_its_git_to_identify_worktrees_for_ready_and_panes(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    worktree = tmp_path / "owner_repo_1"
    worktree.mkdir()
    item = _work_item(number=1, title="Issue")
    git = MagicMock()
    git.worktree_proves_item.side_effect = lambda path, item, **kwargs: path == worktree
    monkeypatch.setattr(control_module, "GitHelper", lambda: git)
    panes = []
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: panes)
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=SimpleNamespace(github_client=GitHubClient()),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )

    assert len(session.ready(scope="owner/repo", fail_unconfirmed=True)["items"]) == 1
    session._unconfirmed_launches[str(worktree)] = float("inf")
    with pytest.raises(WorkdashControlError, match="still unconfirmed"):
        session.ready(scope="owner/repo", fail_unconfirmed=True)
    session._unconfirmed_launches.clear()
    panes.append({"id": 1, "title": "code_owner_repo_1", "pane_cwd": str(worktree)})
    assert session.ready(scope="owner/repo")["items"] == []
    assert session.info()["panes"][0]["item"] == "owner/repo#ISSUE-1"


def test_terminal_api_opens_issue_worktree(monkeypatch, tmp_path, issue_checkout_git_fake) -> None:
    item = _work_item(number=1, title="Issue")
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=MagicMock(),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    worktree = tmp_path / "owner_repo_1"

    def open_terminal(path, *, zellij_session, group=None):
        assert Path(path).is_dir()
        return SimpleNamespace(
            session=zellij_session,
            cwd=path,
            pane_title="terminal_owner_repo_1",
            pane_id="terminal_23",
        )

    launch = MagicMock(side_effect=open_terminal)
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)

    response = _post_item_action(session, "terminal", "owner/repo#ISSUE-1")
    assert response.status_int == 200
    assert response.json == {
        "ok": True,
        "result": {
            "item_id": "owner/repo#ISSUE-1",
            "session": "workdash-main",
            "cwd": str(worktree),
            "pane_title": "terminal_owner_repo_1",
            "pane_id": "terminal_23",
        },
    }
    launch.assert_called_once_with(str(worktree), zellij_session="workdash-main", group="repo")


@pytest.mark.parametrize("traced", [False, True], ids=["plain", "multiline-xtrace"])
def test_terminal_api_reports_checkout_failure_without_leaking_hook_xtrace(
    monkeypatch, tmp_path, local_checkout_git, caplog, traced
):
    main = tmp_path / "owner_repo"
    local_checkout_git(main, "branch", "issue-1")
    trace_value = "synthetic-expanded-value\nsynthetic-private-continuation"
    monkeypatch.setenv("WORKDASH_TEST_HOOK_VALUE", trace_value)
    hook = main / ".git/hooks/post-checkout"
    trace = 'set -x\n: "$WORKDASH_TEST_HOOK_VALUE"\nset +x\n' if traced else ""
    hook.write_text(f"#!/bin/bash\n{trace}echo 'Install the project toolchain' >&2\nexit 1\n")
    hook.chmod(0o755)
    local_checkout_git(main, "config", "--local", "core.hooksPath", str(hook.parent))
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="Issue")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    launch = MagicMock()
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)

    response = _post_item_action(session, "terminal", "owner/repo#ISSUE-1")

    assert response.status_int == 500, response.text
    message = response.json["error"]["message"]
    assert str(tmp_path / "owner_repo_1") in message
    assert "Git failed (exit 1)" in message
    assert "Control request failed:" in caplog.text
    for line in trace_value.splitlines():
        assert line not in response.text
        assert line not in caplog.text
    assert ("Install the project toolchain" in message) is not traced
    if traced:
        assert message.endswith("Git failed (exit 1)")
    launch.assert_not_called()


def test_terminal_uses_current_zellij_session_without_an_override(monkeypatch, tmp_path):
    item = _work_item(number=1, title="Issue")
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=SimpleNamespace(github_client=GitHubClient()),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    worktree = str(tmp_path / "owner_repo_1")
    prepare = MagicMock(return_value=worktree)
    monkeypatch.setattr(control_module, "ensure_worktree", prepare)
    monkeypatch.setattr(
        launcher_module.shutil,
        "which",
        lambda name: "/usr/bin/zellij" if name == "zellij" else None,
    )

    def run_zellij(argv, **kwargs):
        if "list-tabs" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
        if "new-tab" in argv:
            assert "--name=repo" in argv
            return subprocess.CompletedProcess(argv, 0, stdout="2\n", stderr="")
        mark_pane_started(argv, "23")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    run = MagicMock(side_effect=run_zellij)
    monkeypatch.setattr(subprocess, "run", run)

    session.terminal(target="owner/repo#ISSUE-1")

    assert prepare.call_args.args == (str(tmp_path), item)
    zellij_args, _ = pane_launch(run.call_args.args[0])
    assert zellij_args[:4] == ["/usr/bin/zellij", "--session", "workdash-main", "action"]
    assert zellij_args[zellij_args.index("--tab-id") + 1] == "2"
    assert zellij_args[zellij_args.index("--cwd") + 1] == worktree


def test_session_analyzes_and_launches_coding_agent_with_real_executor(
    monkeypatch, tmp_path
) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    worktree = tmp_path / "owner_repo_1"
    worktree.mkdir()
    item = _work_item(number=1, title="Implement the issue")
    agent = tmp_path / "pi"
    agent.write_text(f"#!{sys.executable}\nprint('  Useful analysis  ')\n")
    agent.chmod(0o755)
    config = WorkdashConfig(
        agents={"pi": AgentConfig(analyze=str(agent), launch="pi")}, workdir=str(tmp_path)
    )
    backend = WorkdashBackend(cache_root=tmp_path / "cache", config=config)
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=("127.0.0.1", 18765),
    )
    panes = []
    install_worktree_fake(
        monkeypatch,
        lambda *a, **kw: str(worktree),
    )
    monkeypatch.setattr(
        control_module, "analysis_worktree", lambda *_, **kwargs: nullcontext(str(worktree))
    )
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *_, **kwargs: worktree)
    monkeypatch.setattr(control_module, "get_merge_base", lambda *_, **kwargs: None)
    monkeypatch.setattr("workdash.github_client.GitHubClient.fetch_analysis_context", lambda *_: {})
    monkeypatch.setattr(
        "workdash.github_client.GitHubClient.fetch_launch_context",
        lambda *_: {"body": "Keep existing shortcuts", "url": item.url},
    )

    analysis_launches = []
    coding_launches = []

    def launch_pane_and_wait(
        repo_path, command, *, context, work_action, zellij_session, group, tmpdir_prefix=None
    ):
        analysis_launches.append(
            {
                "repo_path": repo_path,
                "command": command,
                "work_action": work_action,
                "zellij_session": zellij_session,
                "group": group,
                "tmpdir_prefix": tmpdir_prefix,
            }
        )
        subprocess.run(command, cwd=repo_path, capture_output=True, text=True)

    def launch_pane(repo, command, **kwargs):
        coding_launches.append((repo, command, kwargs))
        panes.append({"id": 30, "title": "code_owner_repo_1", "pane_cwd": str(worktree)})
        return launcher_module.ZellijPaneLaunch(
            "workdash-main", "terminal_30", "code_owner_repo_1", repo
        )

    fake_zellij = MagicMock()
    fake_zellij.list_workdash_panes.side_effect = lambda _: list(panes)
    fake_zellij.launch_pane_and_wait.side_effect = launch_pane_and_wait
    fake_zellij.launch_pane.side_effect = launch_pane
    monkeypatch.setattr(launcher_module, "zellij", fake_zellij)

    analysis = session.analyze(target="owner/repo#ISSUE-1", agent="pi")
    assert analysis["status"] == "generated"
    assert base64.b64decode(analysis["file_content"]).decode() == "Useful analysis"
    assert item.analysis == "Useful analysis"
    assert backend.analysis_cache.load_analysis(item) == "Useful analysis"
    (launch,) = analysis_launches
    assert launch["repo_path"] == str(worktree)
    assert (launch["work_action"], launch["group"]) == ("analyse", "repo")
    assert launch["zellij_session"] == "workdash-main"
    assert launch["tmpdir_prefix"] == "/tmp/workdash-main"
    shell_command = launch["command"][2]
    assert launch["command"][:2] == ["/bin/sh", "-c"]
    assert f"-ic '{agent} " in shell_command
    assert "Implement the issue" in shell_command

    coding = session.code(target="owner/repo#ISSUE-1", agent="pi", group="team")
    assert coding["status"] == "launched"
    assert coding["pane_id"] == "terminal_30"
    assert coding["cwd"] == str(worktree)
    assert len(coding_launches) == 1
    repo, command, kwargs = coding_launches[0]
    assert repo == str(worktree)
    assert kwargs == {
        "context": "Failed to launch coding agent in zellij",
        "work_action": "code",
        "zellij_session": "workdash-main",
        "group": "team",
        "tmpdir_prefix": "/tmp/workdash-main",
    }
    assert command[1] == "-ic"
    agent, prompt = shlex.split(command[2])
    assert agent == "pi"
    assert "Implement the issue" in prompt
    assert "PREVIOUS ANALYSIS:" in prompt
    assert AnalysisCache.build_analysis_url_path(item) in prompt
    assert analysis["url"] in prompt
    assert str(backend.analysis_cache.build_analysis_path(item)) not in prompt
    assert item.url in prompt
    assert "Keep existing shortcuts" in prompt
    assert "Propose a concrete implementation plan and clarifying questions." in prompt
    assert "Do not start implementing code yet." in prompt
    assert "Discuss review findings" not in prompt
    assert "AUTOSTART" not in prompt
    assert (
        "development practices, skills, and coordination workflows you have been configured"
        not in prompt
    )


def test_shared_agent_execution_can_simulate_analysis_and_coding(monkeypatch, tmp_path) -> None:
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    from workdash.analyzer import Analyzer

    panes = []
    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, panes)
    item = session.work_items[0]

    class FakeAgentExecution:
        def __init__(self):
            self.calls = []

        def run_in_pane(
            self, *, item, prompt, command_tokens, cwd, work_action, zellij_session, group
        ):
            self.calls.append(("analysis", item, prompt, command_tokens, cwd))
            return "  Analysis from fake  \n"

        def launch_editor(self, command_tokens, *, cwd=None):
            self.calls.append(("editor", command_tokens, cwd))

        def launch(self, repo_path, prompt, agent_command_tokens, *, zellij_session, group=None):
            self.calls.append(("code", repo_path, prompt, agent_command_tokens, zellij_session))
            panes.append({"id": 30, "title": "code_owner_repo_1", "pane_cwd": repo_path})
            return SimpleNamespace(
                session=zellij_session,
                pane_id="terminal_30",
                pane_title="code_owner_repo_1",
                cwd=repo_path,
            )

    fake = FakeAgentExecution()
    monkeypatch.setattr(control_module.agent_execution, "executor", fake)
    monkeypatch.setattr(Analyzer, "_collect_github_context", lambda self, item: {})
    monkeypatch.setattr(
        Analyzer, "_build_agent_prompt", lambda self, item, context, **kw: "analysis prompt"
    )

    assert (
        Analyzer().analyze(item, ["pi", "-p"], cwd=str(worktree), zellij_session="workdash-main")
        == "Analysis from fake"
    )
    assert session.code(target="owner/repo#ISSUE-1", agent="pi")["status"] == "launched"
    panes.clear()
    session.config = replace(
        session.config,
        editors={"code": EditorConfig(command="code --new-window {worktree}", needs_pane=False)},
    )
    assert session.edit(target="owner/repo#ISSUE-1", editor="code")["status"] == "launched"
    assert fake.calls == [
        ("analysis", item, "analysis prompt", ["pi", "-p"], str(worktree)),
        ("code", str(worktree), "PROMPT", ["pi"], "workdash-main"),
        ("editor", ["code", "--new-window", str(worktree)], str(worktree)),
    ]


def _terminal_session(workdir: Path, item: WorkItem) -> WorkdashSession:
    return WorkdashSession(
        config=WorkdashConfig(workdir=str(workdir)),
        backend=MagicMock(),
        work_items=[item],
        suggestion_markers={},
        zellij_session="workdash",
        primary_address=("127.0.0.1", 18765),
    )


def test_terminal_panes_match_worktree_and_exclude_agents_and_exited_panes(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/usr/local/bin/nu")
    worktree = tmp_path / "owner_repo_1"
    worktree.mkdir()
    item = _work_item(number=1, title="Work")
    monkeypatch.setattr(repo_worktree, "existing_worktree_path", lambda *args, **kwargs: worktree)
    monkeypatch.setattr(
        control_module.launcher.zellij,
        "load_zellij_panes",
        lambda _: [
            {
                "id": 1,
                "title": "code_owner_repo_1",
                "pane_command": "/bin/bash",
                "pane_cwd": str(worktree),
                "exited": False,
            },
            {
                "id": 2,
                "title": "terminal_owner_repo_1",
                "pane_command": "/bin/bash -i",
                "pane_cwd": str(worktree / "subdir"),
                "exited": False,
            },
            {
                "id": 3,
                "title": "terminal_owner_repo_1",
                "pane_command": "/bin/bash",
                "pane_cwd": str(worktree),
                "exited": True,
            },
            {"id": 4, "title": "terminal_owner_repo_2", "pane_cwd": str(worktree), "exited": False},
            {
                "id": 6,
                "title": "diff_owner_repo_1",
                "pane_command": "/bin/bash",
                "pane_cwd": str(worktree),
                "exited": False,
            },
            {
                "id": 7,
                "title": "amol@host: cwd",
                "pane_command": "/bin/bash",
                "pane_cwd": str(worktree),
            },
            {
                "id": 11,
                "title": "terminal_owner_repo_1",
                "pane_command": "nvim",
                "pane_cwd": str(worktree),
            },
            {
                "id": 12,
                "title": "terminal_owner_repo_1",
                "pane_command": "pytest",
                "pane_cwd": str(worktree),
            },
            {
                "id": 15,
                "title": "terminal_owner_repo_1",
                "pane_command": "sleep 300",
                "pane_cwd": str(worktree),
            },
            {
                "id": 14,
                "title": "my shell",
                "pane_command": "/usr/local/bin/nu -i",
                "pane_cwd": str(worktree),
            },
            {"id": 13, "title": "terminal_owner_repo_1", "pane_cwd": str(worktree)},
            {"id": 8, "title": "nvim", "pane_command": "nvim", "pane_cwd": str(worktree)},
            {"id": 9, "title": "pytest", "pane_command": "pytest", "pane_cwd": str(worktree)},
            {"id": 10, "title": "claude", "pane_cwd": str(worktree)},
            {
                "id": 5,
                "title": "terminal_owner_repo_1",
                "pane_command": "/bin/bash",
                "pane_cwd": str(tmp_path / "other" / worktree.name),
                "exited": False,
            },
        ],
    )
    session = _terminal_session(tmp_path, item)
    assert [pane["pane_id"] for pane in session.get_terminal_panes_for_item(item)] == [
        "terminal_2",
        "terminal_7",
        "terminal_11",
        "terminal_12",
        "terminal_15",
        "terminal_14",
        "terminal_13",
    ]


def test_terminal_lookup_ignores_a_viewer_in_the_worktree(tmp_path, monkeypatch):
    worktree = tmp_path / "owner_repo_1"
    worktree.mkdir()
    item = _work_item(number=1, title="Work")
    session = _terminal_session(tmp_path, item)
    session.git = MagicMock()
    session.git.worktree_proves_item.return_value = True
    viewer = {
        "id": 3,
        "title": "view",
        "pane_command": '/bin/sh -c claim="$ZELLIJ_PANE_ID"; ... '
        "workdash-pane /tmp/workdash-pane-test/launch/pane workdash view analysis.md",
        "pane_cwd": str(worktree),
    }
    list_panes = MagicMock(return_value=[viewer])
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", list_panes)

    assert session.get_terminal_panes_for_item(item) == []
    list_panes.assert_called_once_with("workdash")


@pytest.mark.parametrize("item_type", [WorkItemType.ISSUE, WorkItemType.PR])
def test_terminal_lookup_finds_worktree_reused_by_branch(tmp_path, monkeypatch, item_type):
    from workdash.launcher import _zellij_pane_name_for_work_action

    item = _work_item(number=7, title="work", item_type=item_type)
    session = _terminal_session(tmp_path, item)
    worktree = tmp_path / "custom-checkout"
    worktree.mkdir()
    (tmp_path / "owner_repo").mkdir()
    monkeypatch.setattr(repo_worktree, "existing_worktree_path", lambda *args, **kwargs: None)
    session.git = MagicMock()
    session.git.find_worktree_for_branch.return_value = worktree
    session.git.repository_matches.return_value = True
    session.backend.github_client.fetch_worktree_head.return_value = ("pr-branch", "owner/repo")
    title = _zellij_pane_name_for_work_action("terminal", str(worktree))
    monkeypatch.setattr(
        control_module.launcher.zellij,
        "load_zellij_panes",
        lambda _: [
            {"id": 5, "title": title, "pane_command": "/bin/bash -i", "pane_cwd": str(worktree)}
        ],
    )
    assert session.get_terminal_panes_for_item(item)[0]["pane_id"] == "terminal_5"
    branch = "pr-branch" if item_type == WorkItemType.PR else "issue-7"
    session.git.find_worktree_for_branch.assert_called_once_with(tmp_path / "owner_repo", branch)


def test_fork_terminal_lookup_is_read_only_during_checkout_creation(tmp_path, monkeypatch):
    item = _work_item(number=7, title="Fork PR", item_type=WorkItemType.PR)
    session = _terminal_session(tmp_path, item)
    session.git = MagicMock(spec=GitHelper)
    session.git.find_worktree_for_branch.return_value = None
    session.git.local_branch_exists.return_value = False
    session.git.create_worktree.side_effect = lambda _main, path, *a, **k: path.mkdir()
    session.git.worktree_proves_item.side_effect = lambda path, *_, **kwargs: (
        path.name == "contributor_repo_7"
    )
    session.git.branch_tracks_repository.return_value = True
    github = session.backend.github_client
    github.fetch_worktree_head.return_value = ("feature", "contributor/repo")
    cloning, release = Event(), Event()
    panes = []

    def clone(_repo, path):
        cloning.set()
        assert release.wait(5)

    github.clone_repository.side_effect = clone
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: panes)
    monkeypatch.setattr(
        control_module,
        "launch_terminal_context",
        lambda cwd, **_: (
            panes.append({"id": 5, "pane_cwd": cwd, "pane_command": "/bin/bash -i"})
            or SimpleNamespace(cwd=cwd, session=None, pane_title="terminal", pane_id="terminal_5")
        ),
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(session.terminal, target="owner/repo#PR-7")
        try:
            assert cloning.wait(5)
            with session._lock:
                lookup = pool.submit(session.get_terminal_panes_for_item, item)
                assert lookup.result(timeout=2) == []
        finally:
            release.set()
        assert creator.result(timeout=5)["cwd"] == panes[0]["pane_cwd"]

    panes.insert(
        0,
        {
            "id": 4,
            "title": "terminal_contributor_repo_7",
            "pane_cwd": str(tmp_path.parent),
            "pane_command": "/bin/bash -i",
        },
    )
    panes[:] = panes[1:]
    panes[0]["title"] = "terminal_contributor_repo_7"
    panes[0]["pane_cwd"] = str(tmp_path.parent)
    assert [pane["pane_id"] for pane in session.get_terminal_panes_for_item(item)] == ["terminal_5"]
    github.clone_repository.assert_called_once()
    session.git.refresh_pr_head.assert_not_called()
    session.git.pull_ff_only.assert_not_called()


def test_fork_and_issue_terminals_reuse_their_own_panes(tmp_path, monkeypatch):
    workdir = tmp_path / "workdir"
    pr = _work_item(number=8, title="Fork PR", item_type=WorkItemType.PR)
    issue = replace(_work_item(number=7, title="Issue"), repo="contributor/repo")
    session = _terminal_session(workdir, pr)
    session.work_items.append(issue)
    issue_checkout = workdir / "contributor_repo_7"
    fork_checkout = workdir / "contributor_repo_8"
    issue_checkout.mkdir(parents=True)
    fork_checkout.mkdir(parents=True)
    checkouts = {pr.repo: fork_checkout, issue.repo: issue_checkout}
    monkeypatch.setattr(
        control_module,
        "ensure_worktree",
        lambda _workdir, item, **_: str(checkouts[item.repo]),
    )
    session.git = MagicMock(spec=GitHelper)
    session.git.worktree_proves_item.side_effect = lambda path, item, **_: (
        path == checkouts[item.repo]
    )
    session.git.find_worktree_for_branch.return_value = None
    session.git.branch_tracks_repository.return_value = True
    session.backend.github_client.fetch_worktree_head.return_value = ("feature", issue.repo)
    panes = []

    def launch(command, *, name, cwd, **_):
        pane_id = len(panes) + 1
        panes.append({"id": pane_id, "title": name, "pane_cwd": cwd, "pane_command": command[0]})
        return f"terminal_{pane_id}"

    monkeypatch.setattr(launcher_module, "_launch_zellij_pane", launch)
    monkeypatch.setattr(launcher_module, "_resolve_zellij_binary", lambda: "zellij")
    monkeypatch.setattr(launcher_module.zellij, "_group_tab_id", lambda *args, **kwargs: "1")
    monkeypatch.setattr(launcher_module.zellij, "load_zellij_panes", lambda _: panes)

    fork_pane = session.terminal(target="owner/repo#PR-8")
    issue_pane = session.terminal(target="contributor/repo#ISSUE-7")
    for pane in panes:
        pane["pane_cwd"] = str(tmp_path)

    assert issue_pane["pane_title"] == "terminal_contributor_repo_7"
    assert {
        item.repo: [pane["pane_id"] for pane in session.get_terminal_panes_for_item(item)]
        for item in (pr, issue)
    } == {pr.repo: [fork_pane["pane_id"]], issue.repo: [issue_pane["pane_id"]]}


def test_terminal_pane_is_reused_unless_it_moved_into_another_worktree(tmp_path, monkeypatch):
    workdir = tmp_path / "workdir"
    worktree = workdir / "owner_repo_1"
    worktree.mkdir(parents=True)
    other_worktree = workdir / "other" / worktree.name
    other_worktree.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    item = _work_item(number=1, title="Work")
    panes = [
        {
            "id": 5,
            "title": "terminal_owner_repo_1",
            "pane_command": "/bin/bash -i",
            "pane_cwd": str(other_worktree),
        }
    ]
    monkeypatch.setattr(repo_worktree, "existing_worktree_path", lambda *args, **kwargs: worktree)
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: list(panes))
    session = _terminal_session(workdir, item)
    assert session.get_terminal_panes_for_item(item) == []
    # Our own terminal shares the title but changed directory outside the workdir.
    panes.append(
        {
            "id": 6,
            "title": "terminal_owner_repo_1",
            "pane_command": "/bin/bash -i",
            "pane_cwd": str(elsewhere),
        }
    )
    assert [pane["pane_id"] for pane in session.get_terminal_panes_for_item(item)] == ["terminal_6"]


def test_terminal_pane_lookup_returns_nothing_without_a_zellij_session(monkeypatch, tmp_path):
    session, _worktree, _ensure, _launch = _coding_session(
        monkeypatch, tmp_path, [], zellij_session=None
    )
    assert session.get_terminal_panes_for_item(session.work_items[0]) == []


def test_control_boundary_requires_header_except_analysis_documents():
    session = MagicMock()
    session.show_config.return_value = {"ok": "yes"}
    session.list_items.return_value = {"items": []}
    session.load_cached_analysis.return_value = "![diagram](https://example.com/image.png)"
    app = make_control_app(session)

    def call(path, method="GET", headers=None, peer="127.0.0.1"):
        req = Request.blank(path, method=method, headers=headers or {})
        req.environ["REMOTE_ADDR"] = peer
        if path == "/api/v0/list" and method == "POST":
            req.content_type = "application/json"
            req.body = b"{}"
        return req.get_response(app)

    control = "/api/v0/show-config"
    list_api = "/api/v0/list"
    artifact = "/api/items/owner/repo%23ISSUE-1/files/"
    analysis = "/api/items/owner/repo%23ISSUE-1/analysis"
    short_item = "/api/items"
    for path, method in (
        (control, "POST"),
        (list_api, "POST"),
        (analysis, "POST"),
        (analysis + "/extra", "GET"),
        (artifact + ".workdash/review.md", "POST"),
        ("/api/items/owner/repo%23ISSUE-1/unknown", "GET"),
        (short_item, "GET"),
    ):
        assert call(path, method).status_int == 403
        assert call(path, method, {"X-Workdash": "wrong"}).status_int == 403
    form = call(
        control, "POST", {"Content-Type": "application/x-www-form-urlencoded", "Origin": "null"}
    )
    assert form.status_int == 403
    assert "Access-Control-Allow-Origin" not in form.headers
    session.show_config.assert_not_called()
    session.list_items.assert_not_called()
    assert call(control, "POST", {"X-Workdash": version("workdash")}).status_int == 200
    response = call(list_api, "POST", {"X-Workdash": version("workdash")})
    assert response.status_int == 200
    assert response.json["ok"] is True
    list_preflight = call(
        list_api,
        "OPTIONS",
        {"Origin": "https://example.com", "Access-Control-Request-Method": "POST"},
    )
    assert list_preflight.status_int == 403
    for path in (analysis, analysis + "/html"):
        assert call(path).status_int == 200
        assert call(path, peer="192.0.2.1").status_int == 403
    preflight = call(
        control,
        "OPTIONS",
        {
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-workdash",
            "X-Workdash": version("workdash"),
        },
    )
    assert preflight.status_int == 403
    assert preflight.json["error"]["message"] == "Cross-origin preflights are denied."
    assert "Access-Control-Allow-Origin" not in preflight.headers
    assert "Access-Control-Allow-Headers" not in preflight.headers


@pytest.mark.parametrize("cached", [True, False], ids=["cached", "missing"])
def test_analysis_links_serve_cached_documents_without_a_version_header(tmp_path, cached):
    item = _work_item(number=1, title="Work")
    cache = AnalysisCache(tmp_path / "analysis-cache")
    markdown = "# Cached analysis\n\nRecommended next step: **réviser**.\n"
    if cached:
        cache.save(item, markdown)
        item.analysis = cache.load_analysis(item)
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=WorkdashBackend(analysis_cache=cache),
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    path = "/api/items/owner/repo%23ISSUE-1/analysis"
    peer = {"REMOTE_ADDR": "127.0.0.1"}
    if not cached:
        response = Request.blank(path, environ=peer).get_response(app)
        assert response.status_int == 404
        assert response.json["ok"] is False
        assert response.json["error"]["code"] == "not_found"
        return
    result = Request.blank(
        "/api/v0/analyze",
        method="POST",
        host="dashboard.test:9876",
        headers={"X-Workdash": version("workdash")},
        content_type="application/json",
        body=b'{"target":"owner/repo#ISSUE-1"}',
        environ=peer,
    ).get_response(app)
    assert result.status_int == 200
    urls = result.json["result"]
    assert urls["markdown_url"] == f"http://dashboard.test:9876{path}"
    assert urls["html_url"] == urls["markdown_url"] + "/html"
    response = Request.blank(urls["markdown_url"], environ=peer).get_response(app)
    assert response.status_int == 200
    assert response.content_type == "text/markdown"
    assert response.charset.lower() == "utf-8"
    assert response.body == markdown.encode()
    html = Request.blank(urls["html_url"], environ=peer).get_response(app)
    assert html.status_int == 200
    assert html.content_type == "text/html"
    assert html.charset.lower() == "utf-8"
    assert "<h1>Cached analysis</h1>" in html.text
    assert "<p>Recommended next step: <strong>réviser</strong>.</p>" in html.text
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in html.text


def test_control_boundary_allows_trailing_slash_analysis_documents():
    session = MagicMock()
    session.load_cached_analysis.return_value = "# Analysis"
    app = make_control_app(session)

    def call(path, method="GET"):
        req = Request.blank(path, method=method)
        req.environ["REMOTE_ADDR"] = "127.0.0.1"
        return req.get_response(app)

    item = "/api/items/owner/repo%23ISSUE-1"
    for path in (f"{item}/analysis/", f"{item}/analysis/html/"):
        assert call(path).status_int == 200, path
    assert call(f"{item}/analysis/").body == b"# Analysis"
    for path, method in (
        (f"{item}/files/", "POST"),
        (f"{item}/analysis/extra/", "GET"),
        ("/api/v0/show-config/", "POST"),
    ):
        assert call(path, method).status_int == 403, path


def test_browser_read_exemption_requires_a_canonical_path(tmp_path, monkeypatch):
    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    artifacts.mkdir(parents=True)
    (artifacts / "review.md").write_text("real review")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.backend.analysis_cache.load_analysis.return_value = "# Analysis"
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    app = make_control_app(session)

    def call(path):
        request = Request.blank(path)
        request.environ["REMOTE_ADDR"] = "127.0.0.1"
        return request.get_response(app)

    item = "/api/items/owner/repo%23ISSUE-1"
    # The dispatcher drops empty segments when resolving the action, but the
    # version exemption must not fire for non-canonical paths.
    for path in (
        f"{item}//analysis",
        f"{item}/analysis//html",
        f"{item}//files/",
        f"{item}//files/.workdash/review.md",
        f"{item}/files//.workdash/review.md",
        "/api//items/owner/repo%23ISSUE-1/analysis",
    ):
        response = call(path)
        assert response.status_int == 403, path
        assert response.json["error"]["code"] == "version_mismatch", path


@pytest.mark.parametrize(
    ("path", "method", "session_action"),
    [
        ("/api/v0/list", "POST", "list_items"),
        ("/api/items/owner/repo%23ISSUE-1/analysis", "GET", "load_cached_analysis"),
    ],
)
def test_control_errors_are_reported_and_logged(path, method, session_action, caplog):
    session = MagicMock()
    getattr(session, session_action).side_effect = WorkdashControlError(
        "backend_failed", "Cannot read dashboard data."
    )
    response = _local_control_request(path, method=method).get_response(make_control_app(session))
    assert response.status_int == 500
    assert response.json == {
        "ok": False,
        "error": {"code": "backend_failed", "message": "Cannot read dashboard data."},
    }
    assert "Control request failed (backend_failed):" in caplog.text


def test_cli_dispatch_does_not_parse_form_parameters(monkeypatch):
    parse_form = MagicMock(side_effect=Request.POST.fget)
    monkeypatch.setattr(Request, "POST", property(parse_form))
    session = MagicMock()
    app = make_control_app(session)

    response = _local_control_request(
        "/api/v0/list",
        method="POST",
        body=b"refresh=true",
        content_type="application/x-www-form-urlencoded",
    ).get_response(app)

    assert response.status_int == 400
    assert response.json["error"]["code"] == "invalid_json"
    session.list_items.assert_not_called()
    parse_form.assert_not_called()


def test_request_and_action_decoding_errors_are_reported_as_invalid_json():
    session = MagicMock()
    session.list_items.side_effect = json.JSONDecodeError("Invalid backend JSON", "{", 1)
    app = make_control_app(session)

    response = _local_control_request(
        "/api/v0/list", method="POST", body=b"{", content_type="application/json"
    ).get_response(app)
    assert response.status_int == 400
    assert response.json["error"]["code"] == "invalid_json"
    session.list_items.assert_not_called()

    response = _local_control_request(
        "/api/v0/list", method="POST", body=b"{}", content_type="application/json"
    ).get_response(app)
    assert response.status_int == 400
    assert response.json == {
        "ok": False,
        "error": {
            "code": "invalid_json",
            "message": "Request body is not valid JSON: Invalid backend JSON: line 1 column 2 (char 1)",
        },
    }
    session.list_items.assert_called_once_with(refresh=False)


@pytest.mark.parametrize("failure", [OSError("disk gone"), RuntimeError("boom")])
def test_analysis_serve_converts_backend_errors_into_the_404_envelope(failure):
    session = MagicMock()
    session.load_cached_analysis.side_effect = failure
    app = make_control_app(session)

    def call(path):
        request = Request.blank(path)
        request.environ["REMOTE_ADDR"] = "127.0.0.1"
        return request.get_response(app)

    item = "/api/items/owner/repo%23ISSUE-1"
    for path in (f"{item}/analysis", f"{item}/analysis/html"):
        response = call(path)
        assert response.status_int == 404, path
        assert response.json == {
            "ok": False,
            "error": {"code": "not_found", "message": "Artifact not found."},
        }


def test_static_controller_serves_artifact_names_with_literal_percent(tmp_path, monkeypatch):
    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    artifacts.mkdir(parents=True)
    (artifacts / "x%20y.txt").write_text("literal percent")
    (artifacts / "x y.txt").write_text("plain space")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    app = make_control_app(session)

    def get(path):
        request = _local_control_request(path)
        return request.get_response(app)

    base = "/api/items/owner/repo%23ISSUE-1/files/.workdash/"
    # %2520 decodes once to the literal name "x%20y.txt", not to "x y.txt".
    response = get(base + "x%2520y.txt")
    assert response.status_int == 200
    assert response.body == b"literal percent"
    response = get(base + "x%20y.txt")
    assert response.status_int == 200
    assert response.body == b"plain space"


def test_control_imports_server_and_webdav_only_when_needed():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent("""
                import sys

                import workdash.workdash

                assert "tg" not in sys.modules, "CLI import loaded TurboGears"

                from workdash.control.client import WorkdashControlClient
                from workdash.control.session import WorkdashSession

                assert "tg" not in sys.modules, "Client import loaded TurboGears"

                from webob import Request
                from workdash.config import WorkdashConfig
                from workdash.control.httpserver.app import make_control_app

                session = WorkdashSession(
                    config=WorkdashConfig(),
                    backend=None,
                    work_items=[],
                    suggestion_markers={},
                    zellij_session=None,
                    primary_address=("127.0.0.1", 18765),
                )
                app = make_control_app(session, server_version="test")
                assert "workdash.control.httpserver.webdav" not in sys.modules, "App setup loaded WebDAV"

                response = Request.blank(
                    "/api/v0/list",
                    method="POST",
                    headers={"X-Workdash": "test"},
                    environ={"REMOTE_ADDR": "127.0.0.1"},
                ).get_response(app)
                assert response.status_int == 200
                assert response.json["result"]["items"] == []
                assert "workdash.control.httpserver.webdav" not in sys.modules, "CLI request loaded WebDAV"

                for method, headers, peer, code in (
                    ("PROPFIND", {}, "198.51.100.10", "forbidden"),
                    ("OPTIONS", {"Origin": "https://example.com"}, "127.0.0.1", "forbidden"),
                    ("PROPFIND", {"Origin": "https://example.com"}, "127.0.0.1", "version_mismatch"),
                ):
                    response = Request.blank(
                        "/webdav/", method=method, headers=headers, environ={"REMOTE_ADDR": peer}
                    ).get_response(app)
                    assert response.status_int == 403
                    assert response.json["error"]["code"] == code
                    assert "workdash.control.httpserver.webdav" not in sys.modules, f"Rejected {method} loaded WebDAV"
                """),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_unknown_item_routes_return_the_404_envelope():
    session = MagicMock()
    app = make_control_app(session)

    def call(path):
        return _local_control_request(path).get_response(app)

    response = call("/api/items/owner/repo%23ISSUE-1/no-such-endpoint")
    assert response.status_int == 404
    assert response.json == {
        "ok": False,
        "error": {"code": "not_found", "message": "Unknown endpoint."},
    }
    response = call("/api/items")
    assert response.status_int == 404
    assert response.json["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    ("endpoint", "status"),
    [("pane/content", 200), ("pane/unknown", 404), ("unknown", 404), ("", 404)],
)
def test_cli_subtree_checks_version_before_actions_and_misses(endpoint, status):
    session = MagicMock()
    session.pane_content.return_value = "pane output"
    app = make_control_app(session, server_version="test")
    path = f"/api/v0/{endpoint}"
    for headers in ({}, {"X-Workdash": "wrong"}):
        response = Request.blank(
            path, method="POST", headers=headers, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert response.status_int == 403
        assert response.json["error"]["code"] == "version_mismatch"
    session.pane_content.assert_not_called()

    response = Request.blank(
        path,
        method="POST",
        headers={"X-Workdash": "test"},
        environ={"REMOTE_ADDR": "127.0.0.1"},
        body=b'{"pane_id": "terminal_1"}',
        content_type="application/json",
    ).get_response(app)
    assert response.status_int == status
    if status == 200:
        assert response.json == {"ok": True, "result": "pane output"}
    else:
        assert response.json == {
            "ok": False,
            "error": {"code": "not_found", "message": "Unknown Workdash API endpoint."},
        }


@pytest.mark.parametrize(
    ("client_version", "status", "error_code"),
    [
        (None, 403, "version_mismatch"),
        ("wrong", 403, "version_mismatch"),
        ("test", 400, "bad_request"),
    ],
)
def test_cli_subtree_checks_version_before_rejecting_malformed_query(
    client_version, status, error_code
):
    session = MagicMock()
    app = make_control_app(session, server_version="test")

    response = Request.blank(
        "/api/v0/list?refresh=%FF",
        method="POST",
        headers={} if client_version is None else {"X-Workdash": client_version},
        environ={"REMOTE_ADDR": "127.0.0.1"},
    ).get_response(app)

    session.list_items.assert_not_called()
    assert response.status_int == status
    assert response.json["error"]["code"] == error_code


def test_unrouted_paths_still_require_the_version_header():
    session = MagicMock()
    app = make_control_app(session)

    def call(path, method, header=True):
        headers = {"X-Workdash": version("workdash")} if header else {}
        request = Request.blank(path, method=method, headers=headers)
        request.environ["REMOTE_ADDR"] = "127.0.0.1"
        return request.get_response(app)

    for path, method in (
        ("/", "GET"),
        ("/nonexistent", "GET"),
        ("/api", "POST"),
        ("/api/v0", "GET"),
    ):
        response = call(path, method, header=False)
        assert response.status_int == 403, path
        assert response.json["error"]["code"] == "version_mismatch", path
        response = call(path, method, header=True)
        assert response.status_int == 404, path
        assert response.json["error"]["code"] == "not_found", path


def test_items_routes_reject_non_get_methods():
    session = MagicMock()
    app = make_control_app(session)

    def call(path, method, header=version("workdash")):
        headers = {"X-Workdash": header} if header is not None else {}
        request = Request.blank(path, method=method, headers=headers)
        request.environ["REMOTE_ADDR"] = "127.0.0.1"
        return request.get_response(app)

    item = "/api/items/owner/repo%23ISSUE-1"
    expected = {
        "ok": False,
        "error": {"code": "method_not_allowed", "message": "Only GET is supported."},
    }
    for path, method in (
        (f"{item}/analysis", "POST"),
        (f"{item}/analysis", "PUT"),
        (f"{item}/analysis/html", "PUT"),
        (f"{item}/analysis/extra", "POST"),
        (f"{item}/files/.workdash/review.md", "POST"),
        (f"{item}/files/", "POST"),
        (f"{item}/unknown", "POST"),
        ("/api/items", "POST"),
    ):
        response = call(path, method)
        assert response.status_int == 405, path
        assert response.json == expected, path
        # Without the version header the version check still fires first.
        assert call(path, method, header=None).status_int == 403, path


def test_static_controller_rejects_trailing_slash_on_artifacts(tmp_path, monkeypatch):
    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    artifacts.mkdir(parents=True)
    (artifacts / "files").write_text("an artifact named files")
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[_work_item(number=1, title="one")],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        control_module,
        "existing_worktree_path",
        lambda *args, pinned, git, **kwargs: _pin_test_worktree(pinned, worktree),
    )
    app = make_control_app(session)

    def get(path):
        request = _local_control_request(path)
        return request.get_response(app)

    base = "/api/items/owner/repo%23ISSUE-1/files"
    assert get(f"{base}/").json == {"ok": True, "result": {"entries": ["files"]}}
    assert get(f"{base}/.workdash/files").body == b"an artifact named files"
    for path in (f"{base}/.workdash/files/", f"{base}//.workdash/files", f"{base}//"):
        response = get(path)
        assert response.status_int == 404, path
        assert response.json == {
            "ok": False,
            "error": {"code": "not_found", "message": "Artifact not found."},
        }, path


def test_fresh_analysis_needs_a_session_before_preparing_worktree(tmp_path, monkeypatch):
    item = _work_item(number=1, title="Issue")
    workdir = tmp_path / "work"
    config = WorkdashConfig(workdir=str(workdir), agents={"pi": AgentConfig(analyze="pi")})
    github = MagicMock(spec=GitHubClient)
    backend = WorkdashBackend(config=config, github_client=github, cache_root=tmp_path / "cache")
    launches = install_pane_launch(monkeypatch)
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    with pytest.raises(
        WorkdashControlError, match="Analysis requires a known Workdash Zellij session"
    ):
        session.analyze(target="owner/repo#ISSUE-1", prefer_cache=False)

    assert not workdir.exists()
    github.clone_repository.assert_not_called()
    github.fetch_analysis_context.assert_not_called()
    assert not launches


@pytest.mark.parametrize("outcome", ["success", "error", "empty"])
def test_issue_analysis_uses_disposable_default_branch_worktree(tmp_path, monkeypatch, outcome):
    source = tmp_path / "source"
    source.mkdir()

    def git(*args, cwd=source):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (source / "code.txt").write_text("default code")
    git("add", ".")
    git("commit", "-m", "initial")
    item = _work_item(number=1, title="Issue")
    github = MagicMock(spec=GitHubClient)
    github.fetch_analysis_context.return_value = {"body": "Issue discussion"}
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{source}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    github.clone_repository.side_effect = lambda repo, target: git(
        "clone", f"https://github.com/{repo}.git", str(target)
    )
    monkeypatch.setenv("SHELL", "/bin/sh")
    launches = install_pane_launch(monkeypatch)
    script = (
        "import pathlib, subprocess, sys\n"
        "assert pathlib.Path('code.txt').read_text() == 'default code'\n"
        "assert subprocess.check_output(['git', 'rev-parse', '--abbrev-ref', 'HEAD']) == b'HEAD\\n'\n"
        "assert 'Issue discussion' in sys.argv[-1]\n"
        "pathlib.Path('agent-created').touch()\n"
        + {
            "success": "print('# Fresh analysis')",
            "error": "print('# Partial analysis')\nsys.exit('agent failed')",
            "empty": "pass",
        }[outcome]
    )
    workdir = tmp_path / "work"
    config = WorkdashConfig(
        workdir=str(workdir),
        agents={"pi": AgentConfig(analyze=shlex.join([sys.executable, "-c", script]))},
    )
    backend = WorkdashBackend(config=config, github_client=github, cache_root=tmp_path / "cache")
    cache = backend.analysis_cache
    if outcome != "success":
        cache.save(item, "# Prior analysis")
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 18765),
    )
    if outcome == "success":
        result = session.analyze(target="owner/repo#ISSUE-1", prefer_cache=False)
        assert result["status"] == "generated"
        assert Path(result["path"]).read_text() == cache.load_analysis(item) == "# Fresh analysis"
    else:
        message = "agent failed" if outcome == "error" else "Analysis failed for owner/repo#ISSUE-1"
        with pytest.raises(RuntimeError, match=message):
            session.analyze(target="owner/repo#ISSUE-1", prefer_cache=False)
        assert cache.load_analysis(item) == "# Prior analysis"
    [launch] = launches
    assert not Path(launch["repo_path"]).exists()
    assert launch["pane_name"] == "analyse_owner_repo_1"
    assert launch["group"] == "repo"
    main = workdir / "owner_repo"
    assert not (workdir / "owner_repo_1").exists()
    assert len(git("worktree", "list", "--porcelain", cwd=main).split("worktree ")) == 2
    assert git("branch", "-a", "--list", "*issue-1", cwd=main) == ""
    github.create_issue_branch.assert_not_called()


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("target_url", [None, "https://codeberg.org/owner/target.git"])
def test_targeted_todo_analysis_uses_target_default_branch(tmp_path, monkeypatch, fail, target_url):
    repos = {"owner/todos": tmp_path / "todos", "owner/target": tmp_path / "target"}

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    for name, source in repos.items():
        source.mkdir()
        git(source, "init", "-b", "main")
        git(source, "config", "user.email", "test@example.com")
        git(source, "config", "user.name", "Test")
        (source / "code.txt").write_text(f"{name} default")
        git(source, "add", ".")
        git(source, "commit", "-m", "default")
    target = repos["owner/target"]
    git(target, "switch", "-c", "other")
    (target / "code.txt").write_text("target other branch")
    git(target, "commit", "-am", "other branch")
    git(target, "switch", "main")

    if target_url is None:
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{target}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/target.git")
    else:
        # Exercise Git URL cloning without contacting the forge.
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{target}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", target_url)

    item = replace(
        _work_item(number=1, title="Todo"),
        repo="owner/todos",
        todo_target=target_url or "owner/target",
    )
    backend = MagicMock()
    paths = []
    output = tmp_path / "analysis.md"
    output.write_text("analysis")

    def analyze(requested_item, *, tool, **kwargs):
        if tool == "cached":
            return None
        path = Path(kwargs["cwd"])
        paths.append(path)
        assert requested_item == item
        assert (path / "code.txt").read_text() == "owner/target default"
        (path / "agent-created").write_text("untracked")
        if fail:
            raise RuntimeError("agent failed")
        return str(output)

    backend.analyze_item.side_effect = analyze
    backend.github_client.clone_repository.side_effect = lambda repo, dest: git(
        tmp_path, "clone", f"https://github.com/{repo}.git", str(dest)
    )
    session = WorkdashSession(
        config=WorkdashConfig(
            workdir=str(tmp_path / "work"),
            todo_repository="owner/todos",
            agents={"pi": AgentConfig(analyze="pi")},
        ),
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 18765),
    )
    if fail:
        with pytest.raises(RuntimeError, match="agent failed"):
            session.analyze(target="owner/target#ISSUE-WT1")
    else:
        assert session.analyze(target="owner/target#ISSUE-WT1")["status"] == "generated"
    [temporary_checkout] = paths
    assert temporary_checkout.name == "owner_target_todo_1"
    assert not temporary_checkout.exists()
    main = tmp_path / "work" / "owner_target"
    assert len(git(main, "worktree", "list", "--porcelain").split("worktree ")) == 2
    assert "wt-1" not in git(main, "branch", "--list")
    if target_url:
        backend.github_client.clone_repository.assert_not_called()
    else:
        backend.github_client.clone_repository.assert_called_once()
        assert backend.github_client.clone_repository.call_args.args[0] == "owner/target"
    backend.github_client.create_issue_branch.assert_not_called()


def test_issue_analysis_reuses_existing_worktree_with_local_changes(tmp_path):
    source = tmp_path / "source"
    source.mkdir()

    def git(*args, cwd=source):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (source / "code.txt").write_text("base")
    git("add", ".")
    git("commit", "-m", "initial")
    workdir = tmp_path / "work"
    workdir.mkdir()
    main = workdir / "owner_repo"
    git("clone", str(source), str(main))
    git("remote", "set-url", "origin", "https://github.com/owner/repo.git", cwd=main)
    worktree = workdir / "owner_repo_1"
    git("worktree", "add", "-b", "issue-1", str(worktree), cwd=main)
    (worktree / "code.txt").write_text("local work")
    item = _work_item(number=1, title="Issue")
    output = tmp_path / "analysis.md"
    output.write_text("analysis")
    backend = MagicMock()

    def analyze(requested_item, *, tool, **kwargs):
        if tool == "cached":
            return None
        assert Path(kwargs["cwd"]) == worktree
        assert (worktree / "code.txt").read_text() == "local work"
        return str(output)

    backend.analyze_item.side_effect = analyze
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(workdir), agents={"pi": AgentConfig(analyze="pi")}),
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 18765),
    )
    assert session.analyze(target="owner/repo#ISSUE-1")["status"] == "generated"
    assert (worktree / "code.txt").read_text() == "local work"
    backend.github_client.create_issue_branch.assert_not_called()


@pytest.mark.parametrize("upstream", ["none", "different"])
def test_code_creates_worktree_for_existing_pr_branch(monkeypatch, tmp_path, upstream):
    import workdash.repo_worktree as repo_worktree

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    session, placeholder, _, launch, _ = _authored_session(monkeypatch, tmp_path)
    placeholder.rmdir()
    origin = tmp_path / "origin.git"
    main = tmp_path / "owner_repo"

    def git(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-b", "main", str(main))
    git(main, "config", "user.email", "test@example.com")
    git(main, "config", "user.name", "Test")
    git(main, "commit", "--allow-empty", "-m", "base")
    git(main, "remote", "add", "origin", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    git(main, "push", "origin", "main")
    git(main, "switch", "-c", "selected-pr-branch")
    git(main, "push", "origin", "selected-pr-branch")
    git(main, "commit", "--allow-empty", "-m", "local work")
    local = git(main, "rev-parse", "HEAD")
    git(main, "switch", "main")
    if upstream == "different":
        git(main, "config", "branch.selected-pr-branch.remote", "origin")
        git(main, "config", "branch.selected-pr-branch.merge", "refs/heads/main")
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    head = MagicMock(return_value=("selected-pr-branch", "owner/repo"))
    monkeypatch.setattr(session.backend.github_client, "fetch_worktree_head", head)
    session.git = repo_worktree.GitHelper()
    verify = MagicMock(wraps=session.git.branch_tracks_repository)
    monkeypatch.setattr(session.git, "branch_tracks_repository", verify)

    result = session.code(target="owner/repo#ISSUE-1", agent="pi", autostart=True)

    worktree = Path(result["cwd"])
    assert result["status"] == "launched"
    launch.assert_called_once()
    assert git(worktree, "rev-parse", "HEAD") == local
    assert git(worktree, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/selected-pr-branch"
    head.assert_called()
    verify.assert_called_with(worktree, "selected-pr-branch", "owner/repo")


@pytest.mark.parametrize(
    "reference",
    [
        "10",
        "#10",
        "testuser/todos#10",
        "testuser/todos#ISSUE-10",
        "https://github.com/testuser/todos/issues/10",
        "owner/repo#ISSUE-WT10",
    ],
)
def test_close_todo_api_closes_correct_issue_and_notifies(reference, monkeypatch):
    item = _work_item(number=10, title="todo")
    item.repo = "testuser/todos"
    item.todo_target = "owner/repo"
    other = replace(
        _work_item(number=10, title="unrelated"),
        created_at=datetime(2026, 2, 11, tzinfo=UTC),
    )
    commands = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: commands.append(command) or SimpleNamespace(stdout=""),
    )
    notifications = []
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[item, other],
        suggestion_markers={(WorkItemType.ISSUE, "testuser/todos", 10): "*"},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
        items_changed_callback=lambda: notifications.append(list(session.work_items)),
    )
    assert [entry["suggested"] for entry in session.list_items()["items"]] == [True, False]
    request = _local_control_request(
        "/api/v0/todo_close",
        method="POST",
        content_type="application/json",
        body=json.dumps({"item": reference}).encode(),
    )
    response = request.get_response(make_control_app(session))
    assert response.status_int == 200
    result = json.loads(response.text)["result"]
    assert result == {
        "item_id": "owner/repo#ISSUE-WT10",
        "todo_repository": "testuser/todos",
        "number": 10,
        "url": "https://github.com/testuser/todos/issues/10",
        "status": "closed",
    }
    assert commands == [["gh", "issue", "close", "10", "--repo", "testuser/todos"]]
    assert session.work_items == [other]
    assert session.list_items()["items"][0]["suggested"] is True
    assert notifications == [[other]]


@pytest.mark.parametrize("targeted", [True, False])
def test_close_todo_absent_from_dashboard(targeted):
    item = _work_item(number=10, title="todo")
    item.repo = "testuser/todos"
    item.todo_target = "owner/repo"
    github = MagicMock()
    github.fetch_item.return_value = item
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=github),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    reference = "owner/repo#ISSUE-WT10" if targeted else "10"
    result = session.close_todo(item=reference)
    assert result["item_id"] == ("owner/repo#ISSUE-WT10" if targeted else "testuser/todos#ISSUE-10")
    github.close_todo.assert_called_once_with(todo_repository="testuser/todos", number=10)
    assert session.work_items == []


def test_close_todo_api_rejects_wrong_repository_and_preserves_state_on_failure(monkeypatch):
    item = _work_item(number=10, title="todo")
    item.repo = "testuser/todos"
    notifications = MagicMock()
    run = MagicMock(side_effect=subprocess.CalledProcessError(1, "gh", stderr="permission denied"))
    monkeypatch.setattr(subprocess, "run", run)
    markers = {(WorkItemType.ISSUE, "testuser/todos", 10): "*"}
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[item],
        suggestion_markers=markers.copy(),
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
        items_changed_callback=notifications,
    )
    app = make_control_app(session)
    for reference, status in [("other/repo#ISSUE-10", 400), ("10", 500), (12, 400)]:
        response = _local_control_request(
            "/api/v0/todo_close",
            method="POST",
            content_type="application/json",
            body=json.dumps({"item": reference}).encode(),
        ).get_response(app)
        assert response.status_int == status
        if reference == "10":
            assert (
                "Failed to close todo issue 10 in testuser/todos: permission denied"
                in (json.loads(response.text)["error"]["message"])
            )
    run.assert_called_once_with(
        ["gh", "issue", "close", "10", "--repo", "testuser/todos"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert session.work_items == [item]
    assert session.suggestion_markers == markers
    notifications.assert_not_called()


def test_close_todo_rejects_mismatched_target_without_closing():
    item = _work_item(number=10, title="todo")
    item.repo = "testuser/todos"
    item.todo_target = "owner/repo"
    github = MagicMock()
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=github),
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    response = _local_control_request(
        "/api/v0/todo_close",
        method="POST",
        content_type="application/json",
        body=json.dumps({"item": "wrong/repo#ISSUE-WT10"}).encode(),
    ).get_response(make_control_app(session))
    assert response.status_int == 404
    github.close_todo.assert_not_called()
    assert session.work_items == [item]


@pytest.mark.parametrize("operation", ["create", "close", "resolve"])
def test_todo_github_calls_do_not_block_session_reads(operation):
    item = _work_item(number=10, title="todo")
    item.repo = "testuser/todos"
    item.todo_target = "owner/repo"
    entered = Event()
    release = Event()

    def blocked(**kwargs):
        entered.set()
        assert release.wait(5)
        return item

    github = MagicMock()
    if operation == "create":
        github.create_todo.side_effect = blocked
    elif operation == "close":
        github.close_todo.side_effect = blocked
    else:
        github.fetch_item.side_effect = lambda *args, **kwargs: blocked(**kwargs)
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=github),
        work_items=[] if operation == "resolve" else [item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        if operation == "create":
            mutation = executor.submit(session.todo, text="todo")
        else:
            reference = "owner/repo#ISSUE-WT10" if operation == "resolve" else "10"
            mutation = executor.submit(session.close_todo, item=reference)
        try:
            assert entered.wait(5)
            listing = executor.submit(session.list_items)
            assert len(listing.result(timeout=1)["items"]) == (operation != "resolve")
        finally:
            release.set()
        mutation.result(timeout=5)


def test_refresh_during_todo_creation_does_not_duplicate_item():
    item = replace(
        _work_item(number=10, title="todo"), repo="testuser/todos", todo_target="owner/repo"
    )

    def create(**kwargs):
        assert len(session.list_items(refresh=True)["items"]) == 1
        return item

    backend = MagicMock()
    backend.github_client.create_todo.side_effect = create
    backend.load_items.return_value = ([replace(item, title="refreshed todo")], {})
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    result = session.todo(text="todo", target="owner/repo")

    items = session.list_items()["items"]
    assert result["item_id"] == "owner/repo#ISSUE-WT10"
    assert [(row["id"], row["title"]) for row in items] == [
        ("owner/repo#ISSUE-WT10", "refreshed todo")
    ]


def test_included_todo_during_capture_keeps_target_and_can_be_closed(monkeypatch):
    import workdash.github_client as github_module
    from workdash.github_client import parse_github_item_url

    url = "https://github.com/testuser/todos/issues/110"
    node = {
        "state": "OPEN",
        "title": "todo",
        "url": url,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "subIssuesSummary": {"total": 0},
    }
    monkeypatch.setattr(subprocess, "run", fake_gh_todo_run([]))
    monkeypatch.setattr(
        github_module,
        "_run_gh_command_with_retry",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=json.dumps({"data": {"repository": {"issue": node}}})
        ),
    )
    github = GitHubClient()
    create = github.create_todo
    github.close_todo = MagicMock()
    backend = MagicMock(github_client=github)
    backend.include_item_by_url.side_effect = lambda url, identities: IncludeResult(
        fetched_item=github.fetch_item_by_url(parse_github_item_url(url), "testuser")
    )
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    def create_with_include(**kwargs):
        item = create(**kwargs)
        session.include_item_by_url(url)
        return item

    github.create_todo = create_with_include
    result = session.todo(text="todo", target="owner/repo")
    assert result["item_id"] == "owner/repo#ISSUE-WT110"
    assert [row["id"] for row in session.list_items()["items"]] == [result["item_id"]]
    assert session.work_items[0].included
    assert session.close_todo(item=result["item_id"])["status"] == "closed"
    github.close_todo.assert_called_once_with(todo_repository="testuser/todos", number=110)
    assert session.work_items == []


@pytest.mark.parametrize(
    "reference, closes", [("owner/repo#ISSUE-WT110", True), ("wrong/repo#ISSUE-WT110", False)]
)
def test_close_targeted_todo_included_independently_by_url(reference, closes, monkeypatch):
    import workdash.github_client as github_module
    from workdash.github_client import parse_github_item_url

    url = "https://github.com/testuser/todos/issues/110"
    node = {
        "state": "OPEN",
        "title": "todo",
        "url": url,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "subIssuesSummary": {"total": 0},
    }
    monkeypatch.setattr(
        github_module,
        "_run_gh_command_with_retry",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=json.dumps({"data": {"repository": {"issue": node}}})
        ),
    )
    github = GitHubClient()
    actual = _work_item(number=10, title="todo")
    actual.number = 110
    actual.repo = "testuser/todos"
    actual.todo_target = "owner/repo"
    github.fetch_item = MagicMock(return_value=actual)
    github.close_todo = MagicMock()
    backend = MagicMock(github_client=github)
    backend.include_item_by_url.side_effect = lambda url, identities: IncludeResult(
        fetched_item=github.fetch_item_by_url(parse_github_item_url(url), "testuser")
    )
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    session.include_item_by_url(url)
    response = _local_control_request(
        "/api/v0/todo_close",
        method="POST",
        content_type="application/json",
        body=json.dumps({"item": reference}).encode(),
    ).get_response(make_control_app(session))
    assert response.status_int == (200 if closes else 404)
    if closes:
        assert json.loads(response.text)["result"]["item_id"] == reference
        github.close_todo.assert_called_once_with(todo_repository="testuser/todos", number=110)
        assert session.work_items == []
    else:
        github.close_todo.assert_not_called()
        assert len(session.work_items) == 1


def test_close_waits_for_inflight_todo_creation():
    item = _work_item(number=10, title="todo")
    item.repo = "testuser/todos"
    created = Event()
    release = Event()
    closed = Event()

    def create(**kwargs):
        created.set()
        assert release.wait(5)
        return item

    github = MagicMock()
    github.create_todo.side_effect = create
    github.close_todo.side_effect = lambda **kwargs: closed.set()
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=github),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        creation = executor.submit(session.todo, text="todo")
        assert created.wait(5)
        lock = session._todo_lock
        attempting_close = Event()

        @contextmanager
        def observed_lock():
            attempting_close.set()
            with lock:
                yield

        session._todo_lock = observed_lock()
        closing = executor.submit(session.close_todo, item="10")
        try:
            assert attempting_close.wait(5)
            assert not closed.wait(0.3)
        finally:
            release.set()
        creation.result(timeout=5)
        closing.result(timeout=5)
    assert closed.is_set()
    assert session.work_items == []


def test_close_todo_api_updates_tui_table():
    import asyncio

    from textual.widgets import DataTable

    from workdash.tui.app import WorkdashApp

    todo = _work_item(number=10, title="Close this todo")
    todo.repo = "testuser/todos"
    other = _work_item(number=11, title="Keep this item")
    github = MagicMock()
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=github),
        work_items=[todo, other],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    app = WorkdashApp(session=session)
    session.items_changed_callback = lambda: app.call_from_thread(app.refresh_from_session)
    api = make_control_app(session)

    async def exercise():
        async with app.run_test() as pilot:
            table = app.query_one("#work-items", DataTable)
            assert {str(table.get_row_at(i)[2]).lstrip("* ") for i in range(table.row_count)} == {
                "Close this todo",
                "Keep this item",
            }
            request = _local_control_request(
                "/api/v0/todo_close",
                method="POST",
                content_type="application/json",
                body=json.dumps({"item": "10"}).encode(),
            )

            def close_todo():
                response = request.get_response(api)
                assert response.status_int == 200
                return response.json["result"]

            result = await asyncio.to_thread(close_todo)
            assert result["item_id"] == "testuser/todos#ISSUE-10"
            assert result["status"] == "closed"
            await pilot.pause()
            assert table.row_count == 1
            assert str(table.get_row_at(0)[2]).lstrip("* ") == "Keep this item"
            github.close_todo.assert_called_once_with(todo_repository="testuser/todos", number=10)

    asyncio.run(exercise())


def test_dispatch_api_reports_blockers_and_keeps_blocked_issue_internal(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#2")
    # A pull request of another author keeps the blocker from being dispatchable.
    github.add_pull_request("owner/repo#3", closes=("owner/repo#2",), author="someone-else")
    github.add_issue("owner/repo#1", blocked_by=("owner/repo#2",))
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: [])
    session = _ready_session(tmp_path)
    assert session.dispatch_once(scope="owner/repo#1")["blocked_issue"] == ("owner/repo", 1)
    request = _local_control_request(
        "/api/v0/dispatch",
        method="POST",
        content_type="application/json",
        body=json.dumps({"scope": "owner/repo#1"}).encode(),
    )
    response = request.get_response(make_control_app(session))
    assert response.status_int == 200
    assert json.loads(response.text)["result"] == {
        "status": "no_ready_task",
        "scope": "owner/repo#1",
        "blockers": [{"issue": "owner/repo#1", "blocked_by": ["owner/repo#2"]}],
    }


def test_info_api_filters_unrelated_panes_unless_all_requested(monkeypatch, tmp_path):
    worktree = tmp_path / "owner_repo_1"
    panes = [
        {
            "id": 1,
            "title": "code_owner_repo_1",
            "pane_cwd": str(worktree),
            "tab_id": 7,
            "tab_name": "work",
            "pane_command": "codex",
            "state": "Running",
        },
        {
            "id": 2,
            "title": "terminal_owner_repo_1",
            "pane_cwd": str(worktree),
            "tab_id": 7,
            "tab_name": "work",
            "terminal_command": "bash",
        },
        {
            "id": 5,
            "title": "code_unknown",
            "pane_cwd": str(worktree),
            "pane_command": "pi",
            "state": "Running",
        },
        {"id": 6, "title": "code_old", "exited": True},
        {"id": 7, "title": "terminal_held", "exited": False, "is_held": True},
        {
            "id": 11,
            "title": "shell",
            "pane_cwd": str(worktree),
            "pane_command": "bash",
            "tab_name": "scratch",
        },
        {"id": 12, "title": "old-shell", "exited": True},
        {"id": 13, "title": "held-shell", "is_held": True},
        {"id": 14, "title": "status", "is_plugin": True},
    ]
    monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", lambda _: panes)
    monkeypatch.setattr(control_module, "existing_worktree_path", lambda *args, **kwargs: worktree)
    item = _work_item(number=1, title="Work")
    item.url = "https://github.com/owner/repo/issues/1"
    session = WorkdashSession(
        config=WorkdashConfig(workdir=str(tmp_path)),
        backend=MagicMock(),
        work_items=[item],
        suggestion_markers={},
        zellij_session="project",
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    for payload in ({}, {"panes": "work"}, {"panes": "all"}):
        request = _local_control_request(
            "/api/v0/info",
            method="POST",
            content_type="application/json",
            body=json.dumps(payload).encode(),
        )
        response = request.get_response(app)
        assert response.status_int == 200
        assert response.json["result"]["session"] == "project"
        result = response.json["result"]["panes"]
        expected_ids = ["terminal_1", "terminal_2", "terminal_5"]
        if payload.get("panes") == "all":
            expected_ids.append("terminal_11")
        assert [pane["pane_id"] for pane in result] == expected_ids
        assert result[0]["session"] == "project"
        assert result[0]["tab_id"] == 7
        assert result[0]["tab_name"] == "work"
        assert result[0]["title"] == "code_owner_repo_1"
        assert result[0]["cwd"] == str(worktree)
        assert result[0]["command"] == "codex"
        assert result[0]["kind"] == "agent"
        assert result[0]["state"] == "Running"
        assert result[0]["item"] == "owner/repo#ISSUE-1"
        assert result[0]["item_url"] == "https://github.com/owner/repo/issues/1"
        terminal, unmatched = result[1:3]
        assert terminal["session"] == "project"
        assert terminal["tab_id"] == 7
        assert terminal["tab_name"] == "work"
        assert terminal["title"] == "terminal_owner_repo_1"
        assert terminal["cwd"] == str(worktree)
        assert terminal["command"] == "bash"
        assert terminal["kind"] == "terminal"
        assert terminal["state"] == "running"
        assert terminal["item"] == "owner/repo#ISSUE-1"
        assert unmatched["title"] == "code_unknown"
        assert unmatched["cwd"] == str(worktree)
        assert unmatched["command"] == "pi"
        assert unmatched["state"] == "Running"
        assert unmatched["item"] == "unknown"
        if payload.get("panes") == "all":
            shell = result[3]
            assert shell["title"] == "shell"
            assert shell["kind"] == "unknown"
            assert shell["item"] == "unknown"
            assert shell["cwd"] == str(worktree)
            assert shell["command"] == "bash"
            assert shell["tab_name"] == "scratch"


@pytest.mark.parametrize(
    ("endpoint", "payload", "zellij_action", "args", "options", "output", "result"),
    [
        pytest.param(
            "content",
            {},
            "dump_zellij_pane",
            (),
            {"full": False},
            "visible output",
            {"content": "visible output", "full": False},
            id="viewport",
        ),
        pytest.param(
            "content",
            {"full": True},
            "dump_zellij_pane",
            (),
            {"full": True},
            "full output",
            {"content": "full output", "full": True},
            id="scrollback",
        ),
        pytest.param(
            "send",
            {"data": "pwd"},
            "send_zellij_pane_input",
            ("pwd",),
            {"raw": False},
            None,
            {"accepted": True, "raw": False},
            id="send-with-enter",
        ),
        pytest.param(
            "send",
            {"data": "pwd", "raw": True},
            "send_zellij_pane_input",
            ("pwd",),
            {"raw": True},
            None,
            {"accepted": True, "raw": True},
            id="send-raw",
        ),
        pytest.param(
            "close",
            {},
            "close_zellij_pane",
            (),
            {},
            None,
            {"accepted": True},
            id="close",
        ),
    ],
)
def test_pane_api_calls_zellij_and_reports_result(
    monkeypatch, endpoint, payload, zellij_action, args, options, output, result
):
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="project",
        primary_address=("127.0.0.1", 18765),
    )
    action = MagicMock(return_value=output)
    monkeypatch.setattr(launcher_module.zellij, zellij_action, action)
    response = _local_control_request(
        f"/api/v0/pane/{endpoint}",
        method="POST",
        content_type="application/json",
        body=json.dumps({"pane_id": "terminal_23", **payload}).encode(),
    ).get_response(make_control_app(session))
    assert response.status_int == 200
    assert response.json == {"ok": True, "result": {"pane_id": "terminal_23", **result}}
    action.assert_called_once_with("project", "terminal_23", *args, **options)


@pytest.mark.parametrize(
    ("endpoint", "zellij_action"), [("content", "dump_zellij_pane"), ("close", "close_zellij_pane")]
)
def test_pane_api_reports_zellij_failure(monkeypatch, endpoint, zellij_action):
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="project",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(
        launcher_module.zellij,
        zellij_action,
        MagicMock(side_effect=RuntimeError("Zellij rejected terminal_404")),
    )
    response = _local_control_request(
        f"/api/v0/pane/{endpoint}",
        method="POST",
        content_type="application/json",
        body=b'{"pane_id":"terminal_404"}',
    ).get_response(make_control_app(session))
    assert response.status_int == 500
    assert response.json == {
        "ok": False,
        "error": {"code": "server_error", "message": "Zellij rejected terminal_404"},
    }


def test_running_server_refuses_cli_after_installed_version_changes(monkeypatch, capsys):
    import socket

    import workdash.workdash as workdash_module

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("WORKDASH_HOST", f"127.0.0.1:{port}")
    installed = ["1.0.0"]
    monkeypatch.setattr(control_module, "version", lambda _name: installed[0])
    monkeypatch.setattr(client_module, "version", lambda _name: installed[0])
    backend = MagicMock()
    backend.load_items.return_value = ([], {})
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=backend,
        work_items=[],
        suggestion_markers={},
        zellij_session="project",
        primary_address=("127.0.0.1", port),
    )
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        assert (
            client_module.WorkdashControlClient().request("info", {"panes": "none"})["version"]
            == "1.0.0"
        )
        assert workdash_module.main(["list", "--refresh"]) == 0
        backend.load_items.assert_called_once()
        backend.load_items.reset_mock()
        capsys.readouterr()

        installed[0] = "2.0.0"
        assert workdash_module.main(["list", "--refresh"]) == 1
        output = capsys.readouterr()
        assert "1.0.0" in output.err
        assert "2.0.0" in output.err
        assert "restart the dashboard" in output.err
        backend.load_items.assert_not_called()
    finally:
        server.stop()


@pytest.mark.parametrize("header", [None, "different"])
def test_version_mismatch_reports_both_versions_and_restart(header):
    session = MagicMock()
    app = make_control_app(session)
    headers = {"X-Workdash": header} if header is not None else {}
    request = Request.blank("/api/v0/info", method="POST", headers=headers, body=b"{}")
    request.environ["REMOTE_ADDR"] = "127.0.0.1"
    response = request.get_response(app)
    assert response.status_int == 403
    error = response.json["error"]
    assert error["code"] == "version_mismatch"
    assert repr(header) in error["message"]
    assert version("workdash") in error["message"]
    assert "restart the dashboard" in error["message"]
    session.info.assert_not_called()


def test_info_rejects_invalid_panes():
    session = WorkdashSession(
        config=WorkdashConfig(),
        backend=MagicMock(),
        work_items=[],
        suggestion_markers={},
        zellij_session="project",
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)
    request = _local_control_request(
        "/api/v0/info",
        method="POST",
        content_type="application/json",
        body=b'{"panes":"invalid"}',
    )
    response = request.get_response(app)
    assert response.status_int == 400
    assert response.json["error"]["code"] == "bad_request"


# ----- workdash create: POST /api/v0/create -----


def test_create_api_creates_a_root_issue_and_reports_it(monkeypatch):
    from gh_create_fake import fake_gh_create_run

    recorded: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", fake_gh_create_run(recorded))
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    request = _local_control_request(
        "/api/v0/create",
        method="POST",
        content_type="application/json",
        body=json.dumps(
            {
                "parent": "none",
                "repo": "owner/repo",
                "title": "Root task",
                "body": "## Plan\n\n- step\n",
            }
        ).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 200
    assert response.json == {
        "ok": True,
        "result": {
            "id": "owner/repo#ISSUE-42",
            "repo": "owner/repo",
            "number": 42,
            "title": "Root task",
            "url": "https://github.com/owner/repo/issues/42",
            "parent": None,
        },
    }
    [create] = [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]
    assert create[create.index("--repo") + 1] == "owner/repo"
    # The body travels on gh's stdin (`--body-file -`), not as an argument.
    assert create[create.index("--body-file") + 1] == "-"
    assert not [cmd for cmd in recorded if cmd[:3] == ["gh", "api", "graphql"]]
    [entry] = session.list_items()["items"]
    assert entry["id"] == "owner/repo#ISSUE-42"


def test_create_api_links_a_cross_repository_parent_as_a_native_sub_issue(monkeypatch):
    from gh_create_fake import fake_gh_create_run

    recorded: list[list[str]] = []
    fake = fake_gh_create_run(recorded, nodes={"owner/repo#23": ("Issue", "I_parent_23")})
    monkeypatch.setattr(subprocess, "run", fake)
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    request = _local_control_request(
        "/api/v0/create",
        method="POST",
        content_type="application/json",
        body=json.dumps(
            {
                "parent": "owner/repo#23",
                "repo": "other/lib",
                "title": "Child task",
                "body": "details",
            }
        ).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 200
    result = response.json["result"]
    assert result["repo"] == "other/lib"
    assert result["id"] == "other/lib#ISSUE-42"
    assert result["parent"] == "owner/repo#23"
    assert fake.state["links"] == [("owner/repo#23", "other/lib#42")]


def test_create_api_resolves_the_todo_alias_and_keeps_todo_conventions(monkeypatch):
    from gh_create_fake import fake_gh_create_run

    recorded: list[list[str]] = []
    fake = fake_gh_create_run(recorded, nodes={"owner/repo#23": ("Issue", "I_parent_23")})
    monkeypatch.setattr(subprocess, "run", fake)
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    request = _local_control_request(
        "/api/v0/create",
        method="POST",
        content_type="application/json",
        body=json.dumps(
            {
                "parent": "owner/repo#23",
                "repo": "todo",
                "title": "Todo child",
                "body": "details",
            }
        ).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 200
    result = response.json["result"]
    assert result["repo"] == "testuser/todos"
    assert result["parent"] == "owner/repo#23"
    assert fake.state["links"] == [("owner/repo#23", "testuser/todos#42")]
    [create] = [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]
    assert create[create.index("--repo") + 1] == "testuser/todos"
    assert create[create.index("--label") + 1] == "workdash-todo"
    assert create[create.index("--assignee") + 1] == "@me"


@pytest.mark.parametrize(
    ("payload", "code", "message"),
    [
        (
            {"parent": "none", "repo": "owner/repo", "title": "  ", "body": "details"},
            "bad_request",
            "The issue title is required.",
        ),
        (
            {"parent": "none", "repo": "owner/repo", "title": "T", "body": " \n\t "},
            "bad_request",
            "The issue body is required.",
        ),
        (
            {"parent": "none", "repo": "not a repo", "title": "T", "body": "details"},
            "bad_request",
            "must be an owner/repo name or 'todo'",
        ),
        (
            {"parent": "garbage", "repo": "owner/repo", "title": "T", "body": "details"},
            "invalid_parent",
            "must be owner/repo#NUMBER or 'none'",
        ),
        (
            {"parent": "owner/repo#PR-51", "repo": "owner/repo", "title": "T", "body": "details"},
            "invalid_parent",
            "names a pull request",
        ),
        (
            {"parent": "owner/repo#999", "repo": "owner/repo", "title": "T", "body": "details"},
            "invalid_parent",
            "does not exist or is not accessible",
        ),
    ],
)
def test_create_api_rejects_invalid_input_without_creating_an_issue(
    payload, code, message, monkeypatch
):
    from gh_create_fake import fake_gh_create_run

    recorded: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", fake_gh_create_run(recorded))
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    request = _local_control_request(
        "/api/v0/create",
        method="POST",
        content_type="application/json",
        body=json.dumps(payload).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 400
    assert response.json["ok"] is False
    assert response.json["error"]["code"] == code
    assert message in response.json["error"]["message"]
    assert not [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]
    assert session.work_items == []


def test_create_api_rejects_a_pull_request_parent_without_creating_an_issue(monkeypatch):
    from gh_create_fake import fake_gh_create_run

    recorded: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        fake_gh_create_run(recorded, nodes={"owner/repo#51": ("PullRequest", "PR_51")}),
    )
    session = WorkdashSession(
        config=WorkdashConfig(todo_repository="testuser/todos"),
        backend=MagicMock(github_client=GitHubClient()),
        work_items=[],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )
    request = _local_control_request(
        "/api/v0/create",
        method="POST",
        content_type="application/json",
        body=json.dumps(
            {"parent": "owner/repo#51", "repo": "owner/repo", "title": "T", "body": "details"}
        ).encode(),
    )

    response = request.get_response(make_control_app(session))

    assert response.status_int == 400
    assert response.json["error"]["code"] == "invalid_parent"
    assert "not a GitHub issue" in response.json["error"]["message"]
    assert not [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]


def _post_block(session, payload):
    return _local_control_request(
        "/api/v0/block",
        method="POST",
        content_type="application/json",
        body=json.dumps(payload).encode(),
    ).get_response(make_control_app(session))


def test_block_api_targets_backing_todo_and_checks_exact_edge_on_all_pages(monkeypatch, tmp_path):
    github = install_fake_github(monkeypatch)
    github.page_size = 1
    todo = github.add_issue(
        "testuser/todos#44", body=todo_body("owner/repo"), blocked_by=("owner/repo#43",)
    )
    github.add_issue("owner/repo#43")
    github.add_issue("other/lib#43", state="CLOSED")
    session = _ready_session(tmp_path)
    payload = {"issue": "owner/repo#ISSUE-WT44", "blocked_by": "other/lib#43"}

    created = _post_block(session, payload)
    assert created.status_int == 200
    result = {
        "issue": {
            "id": "testuser/todos#ISSUE-44",
            "url": "https://github.com/testuser/todos/issues/44",
        },
        "blocked_by": {"id": "other/lib#ISSUE-43", "url": "https://github.com/other/lib/issues/43"},
        "status": "created",
    }
    assert created.json == {"ok": True, "result": result}
    assert todo["blocked_by"] == ("owner/repo#43", "other/lib#43")

    repeated = _post_block(session, payload)
    assert repeated.status_int == 200
    assert repeated.json == {"ok": True, "result": {**result, "status": "already_exists"}}
    assert github.issue_edit_commands == [
        ["gh", "issue", "edit", "--help"],
        [
            "gh",
            "issue",
            "edit",
            "44",
            "--repo",
            "testuser/todos",
            "--add-blocked-by",
            result["blocked_by"]["url"],
        ],
    ]
    assert session.work_items == []


@pytest.mark.parametrize(
    ("issue", "blocker", "status", "code", "message"),
    [
        (None, "owner/repo#43", 400, "bad_request", "'issue'"),
        ("owner/repo#44", None, 400, "bad_request", "'blocked_by'"),
        ("not a ref", "owner/repo#43", 400, "invalid_target", "not a Workdash item ID"),
        (
            "https://[github.com/owner/repo/issues/44",
            "owner/repo#43",
            400,
            "invalid_target",
            "'https://[github.com/owner/repo/issues/44' is not a Workdash item ID",
        ),
        (
            "https://github.com:not-a-port/owner/repo/issues/44",
            "owner/repo#43",
            400,
            "invalid_target",
            "not a Workdash item ID",
        ),
        (
            "owner/repo#" + "9" * 4301,
            "owner/repo#43",
            400,
            "invalid_target",
            "not a Workdash item ID",
        ),
        (
            "https://github.com/owner/repo/issues/" + "9" * 4301,
            "owner/repo#43",
            400,
            "invalid_target",
            "not a Workdash item ID",
        ),
        ("owner/repo#44", "owner/repo#999", 404, "unknown_item", "No accessible GitHub issue"),
        ("owner/repo#51", "owner/repo#43", 400, "unsupported_item_type", "pull request"),
        (
            "owner/repo#44",
            "https://github.com/owner/repo/pull/51",
            400,
            "unsupported_item_type",
            "pull request",
        ),
        ("owner/repo#ISSUE-WT44", "testuser/todos#44", 400, "self_dependency", "itself"),
    ],
)
def test_block_api_rejects_invalid_issue_pairs_before_editing(
    monkeypatch, tmp_path, issue, blocker, status, code, message
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#43")
    github.add_issue("owner/repo#44")
    github.add_issue("testuser/todos#44", body=todo_body("owner/repo"))
    github.add_pull_request("owner/repo#51")
    payload = {
        key: value
        for key, value in {"issue": issue, "blocked_by": blocker}.items()
        if value is not None
    }

    response = _post_block(_ready_session(tmp_path), payload)

    assert response.status_int == status
    assert response.json["error"]["code"] == code
    assert message in response.json["error"]["message"]
    assert github.issue_edit_commands == []


@pytest.mark.parametrize(
    ("operation", "message", "edits"),
    [
        (None, "does not support 'gh issue edit --add-blocked-by'", 1),
        ("IssueBlockers", "GraphQL: dependency lookup denied", 0),
        ("IssueEdit", "GraphQL: this dependency would create a cycle", 2),
        ("IssueEdit", "GraphQL: not authorized to update this issue", 2),
    ],
)
def test_block_api_surfaces_github_failures_without_retrying_the_edit(
    monkeypatch, tmp_path, operation, message, edits
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#43", blocked_by=("owner/repo#44",))
    target = github.add_issue("owner/repo#44")
    if operation is None:
        github.supports_issue_dependencies = False
    else:
        github.failures[operation] = failure(message)

    response = _post_block(
        _ready_session(tmp_path), {"issue": "owner/repo#44", "blocked_by": "owner/repo#43"}
    )

    assert response.status_int == 502
    assert response.json["error"]["code"] == "github_error"
    assert message in response.json["error"]["message"]
    assert len(github.issue_edit_commands) == edits
    assert target["blocked_by"] == ()


def test_checkout_waiter_leaves_http_listener_available(
    monkeypatch, tmp_path, local_checkout_git, observe_checkout_wait
):
    install_fake_github(monkeypatch).add_issue("owner/repo#42")
    session, placeholder, _, _ = _coding_session(
        monkeypatch, tmp_path, [], primary_address=("127.0.0.1", 0)
    )
    placeholder.rmdir()
    session.work_items = [
        replace(session.work_items[0], number=42),
        replace(session.work_items[0], number=43),
    ]
    worktree = tmp_path / "owner_repo_42"
    main = tmp_path / "owner_repo"
    other_worktree = tmp_path / "owner_repo_43"
    local_checkout_git(main, "branch", "issue-42")
    local_checkout_git(main, "branch", "issue-43")
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    monkeypatch.setattr(
        control_module, "existing_worktree_path", repo_worktree.existing_worktree_path
    )
    monkeypatch.setattr(control_module, "ensure_worktree", repo_worktree.ensure_worktree)
    preparing, release = Event(), Event()
    follower_target = "owner/repo#ISSUE-42"

    def prepare(path, **_kwargs):
        if path == worktree:
            preparing.set()
            assert release.wait(5)
            (path / "generated.txt").write_text("ready\n")

    monkeypatch.setattr(session.git, "pull_ff_only", prepare)

    def open_terminal(cwd, **_):
        branch = "issue-42" if Path(cwd) == worktree else "issue-43"
        assert local_checkout_git(cwd, "branch", "--show-current") == branch
        if branch == "issue-42":
            assert (Path(cwd) / "generated.txt").read_text() == "ready\n"
        return SimpleNamespace(cwd=cwd, session=None, pane_title="terminal", pane_id="terminal_31")

    monkeypatch.setattr(control_module, "launch_terminal_context", open_terminal)
    monkeypatch.setattr(app_module, "SERVER_LOG_PATH", tmp_path / "server.log")
    server = app_module.WorkdashControlServer(session)
    server.start()
    client = client_module.WorkdashControlClient(f"127.0.0.1:{server._httpds[0].server_port}")
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            creator = pool.submit(session.code, target=follower_target, agent="pi")
            try:
                assert preparing.wait(5)
                follower = pool.submit(
                    client.request, "terminal", {"target": follower_target}, timeout=5
                )
                assert observe_checkout_wait.wait(5), (
                    "same-item terminal did not wait for publication"
                )
                assert not other_worktree.exists()
                other = pool.submit(
                    client.request, "terminal", {"target": "owner/repo#ISSUE-43"}, timeout=5
                )
                assert other.result(2)["cwd"] == str(other_worktree)
                assert not creator.done() and not follower.done()
            finally:
                release.set()
            launched = creator.result(5)
            assert launched["status"] == "launched"
            assert launched["cwd"] == follower.result(5)["cwd"] == str(worktree)
    finally:
        server.stop()
    registered = local_checkout_git(main, "worktree", "list", "--porcelain").splitlines()
    assert registered.count("branch refs/heads/issue-42") == 1


def test_coding_checkout_lookup_does_not_block_list_items(monkeypatch, tmp_path):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, [])
    session.work_items.append(_work_item(number=2, title="Other issue"))
    resolving, release = Event(), Event()

    def pause_lookup(_workdir, item, **kwargs):
        if item.number == 1 and not resolving.is_set():
            resolving.set()
            assert release.wait(5)
        return worktree

    monkeypatch.setattr(control_module, "existing_worktree_path", pause_lookup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        coding = pool.submit(session.code, target="owner/repo#1", agent="pi")
        try:
            assert resolving.wait(5), "coding did not reach existing checkout lookup"
            items = pool.submit(session.list_items).result(2)["items"]
            assert "owner/repo#ISSUE-2" in {item["id"] for item in items}
        finally:
            release.set()
        assert coding.result(5)["status"] == "launched"


@pytest.mark.parametrize("phase", ["terminal launch", "agent launch", "agent confirmation"])
def test_pane_start_does_not_block_listing_or_allow_a_conflicting_merge(
    monkeypatch, tmp_path, phase
):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    panes = []
    session, worktree, _, launch = _coding_session(monkeypatch, tmp_path, panes)
    session.work_items.append(_work_item(number=2, title="Other issue"))
    target = _resumed_target(monkeypatch, session, worktree)
    monkeypatch.setattr(
        session.backend.github_client, "fetch_linked_issues_for_pull_request", lambda *_: ()
    )
    entered, release = Event(), Event()

    def pause():
        entered.set()
        assert release.wait(5)

    def terminal(cwd, **kwargs):
        pause()
        return SimpleNamespace(cwd=cwd, session=None, pane_title="terminal", pane_id="terminal_31")

    def agent(*args, **kwargs):
        pause()
        return original_launch(*args, **kwargs)

    def list_panes(_session):
        if panes and not entered.is_set():
            pause()
        return list(panes)

    options = {"target": "owner/repo#1", "group": "project"}
    action = session.code
    if phase == "terminal launch":
        monkeypatch.setattr(control_module, "launch_terminal_context", terminal)
        action = session.terminal
    elif phase == "agent launch":
        original_launch = launch.side_effect
        launch.side_effect = agent
    else:
        monkeypatch.setattr(control_module.launcher.zellij, "load_zellij_panes", list_panes)

    with ThreadPoolExecutor(max_workers=2) as pool:
        opening = pool.submit(action, **options)
        try:
            assert entered.wait(5), f"did not reach {phase}"
            items = pool.submit(session.list_items).result(2)["items"]
            assert "owner/repo#ISSUE-2" in {item["id"] for item in items}
            if phase != "terminal launch":
                with session._protect_resumed_checkout(target, "head") as authorization:
                    assert authorization == ("defer", None)
                launch.assert_called_once()
        finally:
            release.set()
        assert opening.result(5)["cwd"] == str(worktree)


def test_concurrent_code_does_not_refresh_under_live_agent(
    monkeypatch, tmp_path, local_checkout_git
):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    panes = []
    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, panes)
    worktree.rmdir()
    local_checkout_git(tmp_path / "owner_repo", "worktree", "add", "-b", "issue-1", str(worktree))
    entered, release, pulling, finish_pull = Event(), Event(), Event(), Event()
    pulls_with_live_agent = []

    def pull(path):
        pulls_with_live_agent.append(bool(panes))
        pulling.set()
        assert finish_pull.wait(5)

    monkeypatch.setattr(session.git, "pull_ff_only", pull)

    def prepare(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return repo_worktree.prepare_worktree(*args, **kwargs)

    monkeypatch.setattr(control_module, "prepare_worktree", prepare)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(session.code, target="owner/repo#1", agent="pi")
        try:
            assert entered.wait(5)
            second = pool.submit(session.code, target="owner/repo#1", agent="pi")
            assert pulling.wait(5)
            assert pool.submit(session.list_items).result(2)["items"]
            finish_pull.set()
            assert second.result(3)["status"] == "launched"
        finally:
            finish_pull.set()
            release.set()
        assert first.result(5)["status"] == "already_running"
    assert pulls_with_live_agent == [False]


def test_concurrent_code_refreshes_once_before_launch(
    monkeypatch, tmp_path, local_checkout_git, observe_lock_contention
):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, worktree, _, launch = _coding_session(monkeypatch, tmp_path, [])
    worktree.rmdir()
    local_checkout_git(tmp_path / "owner_repo", "worktree", "add", "-b", "issue-1", str(worktree))
    pulling, release = Event(), Event()
    wait_for_coding = observe_lock_contention(
        session._coding_checkout_locks, str(worktree.resolve())
    )

    def block_pull(path):
        pulling.set()
        assert release.wait(5)

    pull = MagicMock(side_effect=block_pull)
    monkeypatch.setattr(session.git, "pull_ff_only", pull)
    monkeypatch.setattr(control_module, "prepare_worktree", repo_worktree.prepare_worktree)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.code, target="owner/repo#1", agent="pi")
        try:
            assert pulling.wait(5)
            second = pool.submit(session.code, target="owner/repo#1", agent="pi")
            assert wait_for_coding(), "second launch did not contend on the checkout claim"
            pull.assert_called_once_with(worktree)
            launch.assert_not_called()
        finally:
            release.set()
        assert first.result(5)["status"] == "launched"
        assert second.result(5)["status"] == "already_running"
    pull.assert_called_once_with(worktree)
    launch.assert_called_once()


@pytest.mark.parametrize("collision", [False, True])
def test_same_item_analysis_waits_for_response_without_blocking_other_items(
    monkeypatch, tmp_path, collision
):
    config = WorkdashConfig(
        agents={name: AgentConfig(analyze=name) for name in ("one", "two")}, workdir=str(tmp_path)
    )
    analyzer = MagicMock()
    analyzer.analyze.side_effect = lambda item, command_tokens, **kw: (
        f"{command_tokens[0]} analysis"
    )
    backend = WorkdashBackend(config=config, analyzer=analyzer, cache_root=tmp_path)
    first_item = replace(_work_item(number=1, title="Issue"), repo="owner/.github")
    other_item = replace(_work_item(number=2, title="Other"), repo="owner/.github")
    colliding_item = replace(first_item, repo="owner/github") if collision else first_item
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[first_item, colliding_item, other_item],
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(control_module, "analysis_worktree", lambda *a, **kw: nullcontext(tmp_path))
    reading, contending, release = Event(), Event(), Event()
    analysis_path = backend.analysis_cache.build_analysis_path(session.work_items[0])
    key = analysis_path.resolve() if collision else (first_item.repo, 1, first_item.item_type)
    lock = Lock()

    class ObservedGuard:
        def __enter__(self):
            if not lock.acquire(blocking=False):
                contending.set()
                lock.acquire()

        def __exit__(self, *_):
            lock.release()

    guard = ObservedGuard()
    session._analysis_locks[key] = guard

    def open_analysis(path, mode):
        if Path(path) == analysis_path and not reading.is_set():
            reading.set()
            assert release.wait(5)
        return open(path, mode)

    monkeypatch.setattr(control_module, "open", open_analysis, raising=False)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(
            session.analyze, target="owner/.github#1", agent="one", prefer_cache=False
        )
        try:
            assert reading.wait(5)
            second = pool.submit(
                session.analyze, target=f"{colliding_item.repo}#1", agent="two", prefer_cache=False
            )
            assert contending.wait(5)
            other = pool.submit(
                session.analyze, target="owner/.github#2", agent="two", prefer_cache=False
            ).result(2)
            assert base64.b64decode(other["file_content"]) == b"two analysis"
            assert not second.done()
        finally:
            release.set()
        first, second = first.result(5), second.result(5)
    assert [base64.b64decode(result["file_content"]) for result in (first, second)] == [
        b"one analysis",
        b"two analysis",
    ]


def test_analysis_get_waits_for_matching_cache_publication(
    monkeypatch, tmp_path, observe_lock_contention
):
    config = WorkdashConfig(agents={"pi": AgentConfig(analyze="pi")}, workdir=str(tmp_path))
    first = replace(_work_item(number=1, title="First"), repo="owner/.github")
    second = replace(first, repo="owner/github", title="Second")
    analyzing, finish_analysis = Event(), Event()
    replacing, finish_publication = Event(), Event()

    def generate(*args, **kwargs):
        analyzing.set()
        assert finish_analysis.wait(5)
        return "Second repository report"

    analyzer = MagicMock()
    analyzer.analyze.side_effect = generate
    backend = WorkdashBackend(config=config, analyzer=analyzer, cache_root=tmp_path)
    cache = backend.analysis_cache
    cache.save(first, "First repository report")
    wait_for_get = observe_lock_contention(
        cache_module._publication_locks, cache.build_cache_path(second).resolve()
    )
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[first, second],
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 18765),
    )
    app = make_control_app(session)

    def get(item):
        response = _local_control_request(cache.build_analysis_url_path(item)).get_response(app)
        return response.status_int, response.text

    monkeypatch.setattr(control_module, "analysis_worktree", lambda *a, **kw: nullcontext(tmp_path))
    replace_file = cache_module.os.replace

    def pause_publication(source, destination):
        replace_file(source, destination)
        if destination == cache.build_cache_path(second):
            replacing.set()
            assert finish_publication.wait(10)

    monkeypatch.setattr(cache_module.os, "replace", pause_publication)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(session.analyze, target="owner/github#1", prefer_cache=False)
        try:
            assert analyzing.wait(5)
            assert pool.submit(get, first).result(2) == (200, "First repository report")
            assert pool.submit(get, second).result(2)[0] == 404
            finish_analysis.set()
            assert replacing.wait(5)
            reading = pool.submit(get, second)
            assert wait_for_get(), "GET did not contend on the cache publication guard"
            assert not reading.done()
        finally:
            finish_analysis.set()
            finish_publication.set()
        assert base64.b64decode(writing.result(5)["file_content"]) == b"Second repository report"
        assert reading.result(5) == (200, "Second repository report")
    assert get(first)[0] == 404


def test_analysis_running_during_issue_refresh_is_not_current(monkeypatch, tmp_path):
    config = WorkdashConfig(agents={"pi": AgentConfig(analyze="pi")}, workdir=str(tmp_path))
    item = _work_item(number=1, title="Old requirements")
    fresh = replace(item, title="New requirements", updated_at=datetime(2026, 3, 1, tzinfo=UTC))
    analyzer = MagicMock()
    github = MagicMock(spec=GitHubClient)
    github.fetch_item.return_value = fresh
    backend = WorkdashBackend(
        config=config, analyzer=analyzer, github_client=github, cache_root=tmp_path
    )
    session = WorkdashSession(
        config=config,
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 18765),
    )
    monkeypatch.setattr(control_module, "analysis_worktree", lambda *a, **kw: nullcontext(tmp_path))
    started, release = Event(), Event()

    def analyze(requested, **kwargs):
        title = requested.title
        started.set()
        assert release.wait(5)
        return title

    analyzer.analyze.side_effect = analyze
    with ThreadPoolExecutor(max_workers=1) as pool:
        analysis = pool.submit(session.analyze, target="owner/repo#1", prefer_cache=False)
        try:
            assert started.wait(5)
            session.refresh_autodispatch_item("owner/repo#1")
            assert item.updated_at == fresh.updated_at
        finally:
            release.set()
        assert base64.b64decode(analysis.result(5)["file_content"]) == b"Old requirements"

    assert session.load_cached_analysis("owner/repo#1") is None
    assert not session.list_items()["items"][0]["analysis_available"]


@pytest.mark.parametrize(
    "creation",
    ["before_selection", "after_selection", "published_after_selection"],
)
def test_merge_guard_defers_during_checkout_creation(
    monkeypatch, tmp_path, local_checkout_git, creation
):
    from workdash.autodispatch import _AutodispatchSession, _ResumedPullRequestTarget

    panes = []
    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, panes)
    worktree.rmdir()
    main = tmp_path / "owner_repo"
    git = local_checkout_git
    sha = git(main, "rev-parse", "HEAD")
    git(main, "update-ref", "refs/remotes/origin/issue-1", sha)
    git(main, "switch", "-c", "issue-1", "--track", "origin/issue-1")
    git(
        main,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "local work",
    )
    git(main, "switch", "main")
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("issue-1", "owner/repo")
    github.fetch_linked_issues_for_pull_request.return_value = ()
    github.work_pull_request.return_value = SimpleNamespace(state="OPEN", head_sha=sha)
    dispatch = _AutodispatchSession(session, "owner/repo#1", None, None, automerge=True)
    monkeypatch.setattr(dispatch, "_merge_readiness", lambda *a, **k: "ready")
    monkeypatch.setattr(dispatch, "_merge_revealed_dependencies", lambda resumed: False)
    issue = session.work_items[0]
    target = _ResumedPullRequestTarget(
        issue, _work_item(number=2, title="PR", item_type=WorkItemType.PR), explicit=True
    )
    preparing, release = Event(), Event()
    panes.append({"id": 7, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)})
    close = MagicMock(side_effect=lambda *_: panes.clear())
    monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close)

    def pull(path, **_kwargs):
        preparing.set()
        assert release.wait(5)

    monkeypatch.setattr(session.git, "pull_ff_only", pull)

    def attempt_merge():
        return dispatch._attempt_merge(
            target.pr, sha, SimpleNamespace(target=target), require_approval=True
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        creations = []

        def start_creation():
            creations.append(
                pool.submit(
                    repo_worktree.ensure_worktree,
                    str(tmp_path),
                    issue,
                    git=session.git,
                    github_client=github,
                )
            )
            assert preparing.wait(5)

        try:
            with monkeypatch.context() as patch:
                select = session._select_resumed_checkout
                selections = 0

                def select_then_create(target):
                    nonlocal selections
                    checkout = select(target)
                    selections += 1
                    # The first selection observes an early claim; race the merge selection.
                    if selections == 2:
                        start_creation()
                        if creation == "published_after_selection":
                            release.set()
                            assert creations[0].result(5) == str(worktree)
                    return checkout

                if creation == "before_selection":
                    start_creation()
                else:
                    patch.setattr(session, "_select_resumed_checkout", select_then_create)
                assert pool.submit(attempt_merge).result(2) == "waiting"
                close.assert_not_called()
        finally:
            release.set()
        assert creations[0].result(5) == str(worktree)
    assert attempt_merge() == "redispatch"
    close.assert_called_once_with(session.zellij_session, "terminal_7")
    github.merge_pull_request.assert_not_called()


@pytest.mark.parametrize(
    "metadata", ["fetch_worktree_head", "fetch_linked_issues_for_pull_request"]
)
def test_merge_guard_rechecks_panes_without_blocking_list_items(
    monkeypatch, tmp_path, local_checkout_git, metadata, pause_first_fetch
):
    from workdash.autodispatch import _AutodispatchSession, _ResumedPullRequestTarget

    panes = []
    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, panes)
    worktree.rmdir()
    git = local_checkout_git
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    git(main, "update-ref", "refs/remotes/origin/issue-1", git(main, "rev-parse", "HEAD"))
    git(main, "worktree", "add", "--track", "-b", "issue-1", str(worktree), "origin/issue-1")
    git(origin, "commit", "--allow-empty", "-qm", "published work")
    head = git(origin, "rev-parse", "HEAD")
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("issue-1", "owner/repo")
    github.fetch_linked_issues_for_pull_request.return_value = ()
    github.work_pull_request.return_value = SimpleNamespace(state="OPEN", head_sha=head)
    dispatch = _AutodispatchSession(session, "owner/repo#1", None, None, automerge=True)
    monkeypatch.setattr(dispatch, "_merge_readiness", lambda *a, **k: "ready")
    monkeypatch.setattr(dispatch, "_merge_revealed_dependencies", lambda resumed: False)
    wait_for_pane = MagicMock()
    monkeypatch.setattr(dispatch, "_wait_for_pane", wait_for_pane)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda _target: None)
    issue = session.work_items[0]
    target = _ResumedPullRequestTarget(
        issue, _work_item(number=2, title="PR", item_type=WorkItemType.PR), explicit=True
    )
    looking_up, release_lookup = Event(), Event()
    lookup = getattr(github, metadata)

    def pause_lookup(*args, **kwargs):
        looking_up.set()
        assert release_lookup.wait(5)
        return lookup.return_value

    lookup.side_effect = pause_lookup
    with ThreadPoolExecutor(max_workers=2) as pool:
        merging = pool.submit(
            dispatch._attempt_merge,
            target.pr,
            head,
            SimpleNamespace(target=target),
            require_approval=True,
        )
        try:
            assert looking_up.wait(5)
            assert pool.submit(session.list_items).result(2)["items"]
            release_lookup.set()
            with pause_first_fetch():
                assert pool.submit(session.list_items).result(2)["items"]
                panes.append(
                    {"id": 30, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)}
                )
                _supervise_pane(session, worktree, 30, issue)
        finally:
            release_lookup.set()
        assert merging.result(5) == "redispatch"
    assert git(worktree, "rev-parse", f"{head}^{{commit}}") == head
    github.fetch_worktree_head.assert_called_once_with(target.pr)
    github.fetch_linked_issues_for_pull_request.assert_called_once_with(
        target.pr.repo, target.pr.number
    )
    wait_for_pane.assert_called_once()
    github.merge_pull_request.assert_not_called()


@pytest.mark.parametrize(
    ("conflict", "merge_fails"), [("destination", False), ("branch", False), ("branch", True)]
)
def test_checkout_creation_waits_for_sha_guarded_merge(
    monkeypatch, tmp_path, local_checkout_git, observe_checkout_wait, conflict, merge_fails
):
    from workdash.autodispatch import _AutodispatchSession, _ResumedPullRequestTarget

    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, [])
    worktree.rmdir()
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    git = local_checkout_git
    git(main, "branch", "issue-1")
    git(main, "branch", "issue-43")
    git(origin, "branch", "feature")
    head = git(origin, "rev-parse", "feature")
    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")
    github.fetch_linked_issues_for_pull_request.return_value = ()
    github.work_pull_request.return_value = SimpleNamespace(state="OPEN", head_sha=head)
    issue = session.work_items[0]
    target = _ResumedPullRequestTarget(
        issue, _work_item(number=2, title="PR", item_type=WorkItemType.PR), explicit=True
    )
    contender = issue if conflict == "destination" else target.pr
    destination = worktree if conflict == "destination" else tmp_path / "owner_repo_2"
    hook = main / ".git/hooks/post-checkout"
    hook.write_text(f'#!/bin/sh\nif [ "$PWD" = "{destination}" ]; then touch unpublished; fi\n')
    hook.chmod(0o755)
    git(main, "config", "--local", "core.hooksPath", str(hook.parent))

    dispatch = _AutodispatchSession(session, "owner/repo#1", None, None, automerge=True)
    monkeypatch.setattr(dispatch, "_merge_readiness", lambda *a, **k: "ready")
    monkeypatch.setattr(dispatch, "_merge_revealed_dependencies", lambda resumed: False)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda _target: None)
    looking, release, authorized, merge_finished = (Event() for _ in range(4))
    find = session.git.find_worktree_for_branch

    def pause_selection(*args):
        if not looking.is_set():
            looking.set()
            assert release.wait(5)
        return find(*args)

    def merge(*args):
        authorized.set()
        assert merge_finished.wait(5)
        if merge_fails:
            raise RuntimeError("GitHub merge failed")

    def poll(*args, deadline=None):
        if deadline is not None:
            assert checkout.result(3) == str(destination)
        return ()

    monkeypatch.setattr(session.git, "find_worktree_for_branch", pause_selection)
    github.merge_pull_request.side_effect = merge
    github.fetch_linked_issues_for_pull_request.side_effect = poll
    with ThreadPoolExecutor(max_workers=3) as pool:
        merging = pool.submit(
            dispatch._attempt_merge,
            target.pr,
            head,
            SimpleNamespace(target=target),
            require_approval=True,
        )
        try:
            assert looking.wait(5)
            assert pool.submit(session.list_items).result(2)["items"]
            release.set()
            assert authorized.wait(5)
            checkout = pool.submit(
                repo_worktree.ensure_worktree,
                str(tmp_path),
                contender,
                git=session.git,
                github_client=github,
            )
            assert observe_checkout_wait.wait(5), f"{conflict} contender did not wait for the merge"
            unrelated = pool.submit(
                repo_worktree.ensure_worktree,
                str(tmp_path),
                replace(issue, number=43),
                git=session.git,
            )
            assert unrelated.result(2) == str(tmp_path / "owner_repo_43")
            assert not (destination / "unpublished").exists()
        finally:
            release.set()
            merge_finished.set()
        if merge_fails:
            with pytest.raises(RuntimeError, match="GitHub merge failed"):
                merging.result(5)
        else:
            assert merging.result(5) == "merged"
        assert checkout.result(5) == str(destination)
    github.merge_pull_request.assert_called_once_with(target.pr.repo, target.pr.number, head)
    assert git(destination, "status", "--porcelain") == "?? unpublished"


def test_published_checkout_refresh_waits_for_sha_guarded_merge(
    monkeypatch, tmp_path, local_checkout_git, observe_lock_contention
):
    from workdash.autodispatch import _AutodispatchSession, _ResumedPullRequestTarget

    session, worktree, _, _ = _coding_session(monkeypatch, tmp_path, [])
    worktree.rmdir()
    git = local_checkout_git
    main, origin = tmp_path / "owner_repo", tmp_path / "origin"
    git(origin, "switch", "-c", "issue-1")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", "--track", "-b", "issue-1", str(worktree), "origin/issue-1")
    old = git(worktree, "rev-parse", "HEAD")
    git(origin, "commit", "--allow-empty", "-qm", "published work")
    head = git(origin, "rev-parse", "HEAD")
    hook = main / ".git/hooks/post-merge"
    hook.write_text("#!/bin/sh\ntouch unpublished\n")
    hook.chmod(0o755)
    git(main, "config", "--local", "core.hooksPath", str(hook.parent))

    github = session.backend.github_client = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("issue-1", "owner/repo")
    github.fetch_linked_issues_for_pull_request.return_value = ()
    github.work_pull_request.return_value = SimpleNamespace(state="OPEN", head_sha=head)
    issue = session.work_items[0]
    target = _ResumedPullRequestTarget(
        issue, _work_item(number=2, title="PR", item_type=WorkItemType.PR), explicit=True
    )
    dispatch = _AutodispatchSession(session, "owner/repo#1", None, None, automerge=True)
    monkeypatch.setattr(dispatch, "_merge_readiness", lambda *a, **k: "ready")
    monkeypatch.setattr(dispatch, "_merge_revealed_dependencies", lambda resumed: False)
    monkeypatch.setattr(session, "_resumed_work_claim", lambda _target: None)
    monkeypatch.setattr(control_module, "ensure_worktree", repo_worktree.ensure_worktree)
    launch = MagicMock(
        return_value=SimpleNamespace(
            session=None, cwd=str(worktree), pane_title="terminal", pane_id="terminal_31"
        )
    )
    monkeypatch.setattr(control_module, "launch_terminal_context", launch)
    merging, release = Event(), Event()
    wait_for_refresh = observe_lock_contention(
        git_module._repository_locks, (worktree.resolve(), "FETCH_HEAD")
    )

    def merge(*args):
        merging.set()
        assert release.wait(5)

    github.merge_pull_request.side_effect = merge
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempt = pool.submit(
            dispatch._attempt_merge,
            target.pr,
            head,
            SimpleNamespace(target=target),
            require_approval=True,
        )
        try:
            assert merging.wait(5)
            terminal = pool.submit(session.terminal, target="owner/repo#1")
            assert wait_for_refresh(), "terminal refresh did not contend with merge"
            assert git(worktree, "rev-parse", "HEAD") == old
            assert not (worktree / "unpublished").exists()
            launch.assert_not_called()
        finally:
            release.set()
        assert attempt.result(5) == "merged"
        assert terminal.result(5)["cwd"] == str(worktree)
    github.merge_pull_request.assert_called_once_with(target.pr.repo, target.pr.number, head)
    assert git(worktree, "rev-parse", "HEAD") == head
    assert git(worktree, "status", "--porcelain") == "?? unpublished"


@pytest.mark.parametrize("claim_path", ["canonical", "alternate", "linked"])
def test_coding_pane_for_merge_claim_path_waits_for_merge(
    monkeypatch, tmp_path, claim_path, observe_lock_contention
):
    install_fake_github(monkeypatch).add_issue("owner/repo#1")
    session, canonical, prepare, launch = _coding_session(monkeypatch, tmp_path, [])
    target = _resumed_target(monkeypatch, session, canonical)
    alternate = tmp_path / "owner_repo_25"
    linked = tmp_path / "owner_repo_2"
    selection = session._select_resumed_checkout(target)
    selection.path = alternate
    selection.claim_paths = (canonical, alternate)
    selection.protect_merge = lambda _head, **_kwargs: nullcontext("authorized")
    monkeypatch.setattr(session, "_linked_claim_path", lambda _pr: linked)
    release, merging = Event(), Event()
    checkout = {"canonical": canonical, "alternate": alternate, "linked": linked}[claim_path]
    wait_for_coding = observe_lock_contention(
        session._coding_checkout_locks, str(checkout.resolve())
    )
    # A lookup miss isolates the claim for the checkout returned by preparation.
    monkeypatch.setattr(session, "_code_checkout_path", lambda *_: None)
    prepare.return_value = str(checkout)

    def authorize():
        with session._protect_resumed_checkout(target, "head") as authorization:
            assert authorization == ("authorized", None)
            merging.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=3) as pool:
        merge = pool.submit(authorize)
        try:
            assert merging.wait(5)
            coding = pool.submit(session.code, target="owner/repo#1", agent="pi")
            assert pool.submit(session.list_items).result(2)["items"]
            assert wait_for_coding(), "coding did not contend on the merge claim path"
            launch.assert_not_called()
        finally:
            release.set()
        merge.result(5)
        assert coding.result(5)["cwd"] == str(checkout)
