import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import workdash.github_client as github_client_module
from workdash.backend import (
    _MAX_WORK_ITEMS,
    IncludeResult,
    WorkdashBackend,
    compute_suggestion_markers,
)
from workdash.config import AgentConfig, WorkdashConfig, WorkdashConfigValidationError
from workdash.github_client import GitHubClient, TransientFetchError
from workdash.included_items import IncludedItemsStore
from workdash.models import WorkItem, WorkItemKind, WorkItemType, display_repo


def make_work_item(
    *,
    item_type: WorkItemType,
    kind: WorkItemKind,
    number: int,
    created_at: datetime,
) -> WorkItem:
    return WorkItem(
        kind=kind,
        item_type=item_type,
        repo="owner/repo",
        number=number,
        title=f"Item {number}",
        created_at=created_at,
        updated_at=created_at,
        url=f"https://example.com/{number}",
    )


def test_backend_derives_the_analysis_cache_root_from_the_config_workdir(tmp_path: Path) -> None:
    backend = WorkdashBackend(
        config=WorkdashConfig(workdir=str(tmp_path)), github_client=MagicMock()
    )

    assert backend.analysis_cache.root == tmp_path / "data"

    item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=7,
        created_at=datetime(2026, 2, 2, 0, 0, 0, tzinfo=UTC),
    )
    backend.analysis_cache.save(item, "the analysis")

    assert backend.analysis_cache.load_analysis(item) == "the analysis"
    assert (tmp_path / "data" / "owner" / "repo" / "analyses" / "ISSUE-7.md").is_file()


def test_backend_without_a_workdir_raises_a_clear_error() -> None:
    with pytest.raises(RuntimeError, match="no workdir is configured"):
        WorkdashBackend(config=WorkdashConfig(workdir=""), github_client=MagicMock())


def test_load_items_parses_selectors_fetches_merges_and_applies_cached_analyses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}
    included_prs = {number: _make_fetched_item(number) for number in (10, 12)}
    store = IncludedItemsStore(tmp_path / "included.json")
    store.save([item.url for item in included_prs.values()])

    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            captured["authored_called"] = True
            return [
                {
                    "id": "PR-1",
                    "repo": "owner/repo",
                    "number": 10,
                    "title": "Authored PR",
                    "url": included_prs[10].url,
                    "created_at": "2026-02-01T00:00:00Z",
                    "updated_at": "2026-02-01T01:00:00Z",
                    "is_draft": False,
                    "ci_state": None,
                    "review_decision": None,
                    "review_requested": False,
                    "has_unresolved_comments": False,
                }
            ]

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            captured["tracked_pull_requests"] = [item.number for item in tracked_pull_requests]
            return [
                make_work_item(
                    item_type=WorkItemType.PR,
                    kind=WorkItemKind.REVIEW_REQUESTED_PR,
                    number=number,
                    created_at=datetime(2026, 2, number - 9, tzinfo=UTC),
                )
                for number in (10, 12, 13)
            ], set()

        def list_open_assigned_issues(self, login, progress_callback=None):
            captured["assigned_called"] = True
            return [
                {
                    "sub_issue_total": 2,
                    "id": "ASSIGNED-ISSUE-1",
                    "repo": "owner/repo",
                    "number": 11,
                    "title": "Assigned issue",
                    "url": "https://example.com/issues/11",
                    "created_at": "2026-02-02T00:00:00Z",
                    "updated_at": "2026-02-02T01:00:00Z",
                }
            ]

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            captured["tracked_search_scope"] = search_scope
            captured["tracked_progress_callback"] = progress_callback is not None
            return [
                {
                    "id": "TRACKED-DUPLICATE-PR",
                    "repo": "owner/repo",
                    "number": 10,
                    "title": "Duplicate tracked PR row",
                    "url": included_prs[10].url,
                    "created_at": "2026-02-01T00:00:00Z",
                    "updated_at": "2026-02-01T01:00:00Z",
                    "is_pull_request": True,
                },
                {
                    "id": "TRACKED-DUPLICATE-REVIEWED-PR",
                    "repo": "owner/repo",
                    "number": 12,
                    "title": "Duplicate tracked reviewed PR row",
                    "url": included_prs[12].url,
                    "created_at": "2026-02-03T00:00:00Z",
                    "updated_at": "2026-02-03T01:00:00Z",
                    "is_pull_request": True,
                },
                {
                    "id": "TRACKED-ISSUE-2",
                    "repo": "owner/repo",
                    "number": 11,
                    "title": "Tracked issue",
                    "url": "https://example.com/issues/11",
                    "created_at": "2026-02-02T00:00:00Z",
                    "updated_at": "2026-02-02T01:00:00Z",
                    "is_pull_request": False,
                },
            ]

        def list_open_todo_issues(self, todo_repository, progress_callback=None):
            captured["todo_repository"] = todo_repository
            return []

        def fetch_item_by_url(self, parsed, login, progress_callback=None):
            return included_prs[parsed.number]

        def fetch_linked_issues(self, pull_requests, progress_callback=None):
            return {}

    class FakeAnalysisCache:
        def is_valid(self, item: WorkItem) -> bool:
            return item.number == 11

        def load_analysis(self, item: WorkItem) -> str | None:
            if item.number == 11:
                return "cached analysis"
            return None

        def load_analysis_date(self, item: WorkItem) -> datetime | None:
            return None

    class FakeAnalyzer:
        def analyze(
            self, item: WorkItem, command_tokens: list[str] | None = None
        ) -> str | None:  # pragma: no cover - unused here
            raise AssertionError("analyze should not be called while loading items")

    config = WorkdashConfig(repositories=("owner/*",))
    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        analysis_cache=FakeAnalysisCache(),
        analyzer=FakeAnalyzer(),
        config=config,
        included_items_store=store,
    )

    work_items, suggestion_markers = backend.load_items(progress_callback=lambda _: None)

    assert captured["authored_called"] is True
    assert captured["tracked_pull_requests"] == [10, 12]
    assert captured["assigned_called"] is True
    assert captured["tracked_search_scope"] == "user:owner"
    assert captured["tracked_progress_callback"] is True
    assert [(item.kind, item.number, item.included) for item in work_items] == [
        (WorkItemKind.AUTHORED_PR, 10, True),
        (WorkItemKind.REVIEW_REQUESTED_PR, 12, True),
        (WorkItemKind.REVIEW_REQUESTED_PR, 13, False),
        (WorkItemKind.ASSIGNED_ISSUE, 11, False),
    ]
    assert work_items[0].analysis is None
    assert work_items[1].analysis is None
    assert work_items[2].analysis is None
    assert work_items[3].has_sub_issues is True
    assert work_items[3].analysis == "cached analysis"
    assert work_items[3].analyzed_at is None
    assert suggestion_markers == {(WorkItemType.PR, "owner/repo", 10): "*"}


def test_load_items_only_suppresses_tracked_copies_of_reviewed_prs(tmp_path: Path) -> None:
    client = MagicMock(spec=GitHubClient)
    store = IncludedItemsStore(tmp_path / "included.json")
    included = _make_fetched_item(12)
    store.save([included.url])
    client.fetch_item_by_url.return_value = included
    client.fetch_linked_issues.return_value = {}
    client.list_open_assigned_issues.return_value = []
    client.list_open_todo_issues.return_value = []
    base = {
        "repo": "owner/repo",
        "title": "Reviewed PR",
        "created_at": "2026-04-01T00:00:00Z",
        "updated_at": "2026-04-02T00:00:00Z",
    }
    reviewed = [
        dict(base, number=n, url=f"https://github.com/owner/repo/pull/{n}") for n in (10, 12, 13)
    ]
    client.list_actionable_review_prs.return_value = (
        [],
        {(WorkItemType.PR, "owner/repo", 10), (WorkItemType.PR, "owner/repo", 12)},
    )
    client.list_open_authored_prs.return_value = [
        dict(
            reviewed[0],
            ci_state=None,
            review_decision=None,
            review_requested=False,
            has_unresolved_comments=False,
        )
    ]
    client.list_recent_tracked_items.return_value = [
        *(dict(pr, is_pull_request=True) for pr in reviewed),
        dict(reviewed[-1], is_pull_request=False, url="https://github.com/owner/repo/issues/13"),
        dict(
            reviewed[-1],
            repo="owner/other",
            is_pull_request=True,
            url="https://github.com/owner/other/pull/13",
        ),
    ]
    backend = WorkdashBackend(
        github_client=client,
        config=WorkdashConfig(github_username="configured-user", repositories=("owner/*",)),
        included_items_store=store,
        cache_root=tmp_path / "cache",
    )

    work_items, _ = backend.load_items()

    assert {(item.repo, item.kind, item.number, item.included) for item in work_items} == {
        ("owner/repo", WorkItemKind.AUTHORED_PR, 10, False),
        ("owner/repo", WorkItemKind.TRACKED_PR, 12, True),
        ("owner/repo", WorkItemKind.TRACKED_PR, 13, False),
        ("owner/repo", WorkItemKind.TRACKED_ISSUE, 13, False),
        ("owner/other", WorkItemKind.TRACKED_PR, 13, False),
    }


@pytest.mark.parametrize("search_is_full", [False, True])
def test_load_items_recovers_direct_review_requests_outside_full_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, search_is_full: bool
) -> None:
    reviewed_at = "2026-04-03T00:00:00Z"

    def pr(number, updated_at=reviewed_at):
        return {
            "id": f"P{number}",
            "repository": {"nameWithOwner": "owner/repo"},
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/owner/repo/pull/{number}",
            "createdAt": "2026-04-01T00:00:00Z",
            "updatedAt": updated_at,
            "isDraft": False,
        }

    def run_gh(command, **kwargs):
        if command[3] == "user-review-requested:configured-user":
            limit = int(command[command.index("--limit") + 1])
            rows = limit if search_is_full else limit - 1
            payload = [pr(4)] + [pr(n + 100, "2026-04-02T00:00:00Z") for n in range(rows - 1)]
        elif command[3:5] == ["--reviewed-by", "configured-user"]:
            payload = [pr(1), pr(2), pr(4)]
        else:
            assert command[:4] == ["gh", "api", "graphql", "-f"]
            query = command[4]
            assert ("reviewRequests" in query) is search_is_full
            matching_user = {
                "requestedReviewer": {"__typename": "User", "login": "Configured-User"}
            }
            matching_team = {"requestedReviewer": {"__typename": "Team"}}
            another_user = {"requestedReviewer": {"__typename": "User", "login": "another-user"}}
            requests = {1: [matching_user], 2: [matching_team, another_user], 3: [matching_user]}
            data = {}
            for alias, number in re.findall(
                r"(p\d+): repository[^}]+pullRequest\(number: (\d+)\)", query
            ):
                n = int(number)
                node = {"reviews": {"nodes": [{"submittedAt": reviewed_at}] if n != 3 else []}}
                if "reviewRequests" in query:
                    node["reviewRequests"] = {"nodes": requests[n]}
                data[alias] = {"pullRequest": node}
            payload = {"data": data}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    gh = MagicMock(side_effect=run_gh)
    monkeypatch.setattr(subprocess, "run", gh)
    client = GitHubClient()
    for name in ("list_open_authored_prs", "list_open_assigned_issues", "list_open_todo_issues"):
        monkeypatch.setattr(client, name, MagicMock(return_value=[]))
    monkeypatch.setattr(client, "fetch_linked_issues", MagicMock(return_value={}))
    monkeypatch.setattr(
        client,
        "list_recent_tracked_items",
        MagicMock(
            return_value=[
                {
                    "repo": "owner/repo",
                    "is_pull_request": True,
                    "number": n,
                    "title": pr(n)["title"],
                    "url": pr(n)["url"],
                    "created_at": pr(n)["createdAt"],
                    "updated_at": reviewed_at,
                }
                for n in (2, 3, 4)
            ]
        ),
    )
    backend = WorkdashBackend(
        github_client=client,
        config=WorkdashConfig(github_username="configured-user", repositories=("owner/repo",)),
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
        cache_root=tmp_path / "cache",
    )

    items, _ = backend.load_items()

    review = WorkItemKind.REVIEW_REQUESTED_PR
    assert {item.number: item.kind for item in items if item.number < 100} == (
        {1: review, 3: review, 4: review}
        if search_is_full
        else {3: WorkItemKind.TRACKED_PR, 4: review}
    )
    assert gh.call_count == 3  # Two searches and one batch, regardless of fullness.


@pytest.mark.parametrize("first_page", ["full", "duplicate", "suppressed", "tied"])
def test_load_items_pages_reviews_only_until_discovered_rows_fill_the_cap(
    monkeypatch, tmp_path, first_page
):
    monkeypatch.setattr(github_client_module, "_ITEMS_FETCH_LIMIT", 4)
    newer = "2026-04-04T00:00:00Z"
    cutoff = "2026-04-03T00:00:00Z"
    older = "2026-04-02T00:00:00Z"
    pages = []

    def record(number, updated_at=newer, *, path="pull"):
        return {
            "id": f"item-{number}",
            "repo": "owner/repo",
            "number": number,
            "title": f"Item {number}",
            "url": f"https://github.com/owner/repo/{path}/{number}",
            "created_at": older,
            "updated_at": updated_at,
        }

    def search_pr(number, updated_at=newer):
        item = record(number, updated_at)
        return {
            "id": item["id"],
            "repository": {"nameWithOwner": item["repo"]},
            "number": number,
            "title": item["title"],
            "url": item["url"],
            "createdAt": item["created_at"],
            "updatedAt": updated_at,
            "isDraft": False,
        }

    def run_gh(command, **kwargs):
        if command[3] == "user-review-requested:configured-user":
            payload = []
        elif command[3:5] == ["--reviewed-by", "configured-user"]:
            payload = [search_pr(n) for n in (1, 2, 3)] + [search_pr(4, cutoff)]
        elif command[2].startswith("search/issues?"):
            pages.append(command[2])
            payload = [search_pr(5, cutoff)]
        else:
            assert command[:4] == ["gh", "api", "graphql", "-f"]
            times = {"3": newer, "4": cutoff, "6": newer}
            payload = {
                "data": {
                    alias: {
                        "pullRequest": {
                            "reviews": {"nodes": [{"submittedAt": times.get(number, older)}]}
                        }
                    }
                    for alias, number in re.findall(
                        r"(p\d+): repository[^}]+pullRequest\(number: (\d+)\)", command[4]
                    )
                }
            }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", run_gh)
    client = GitHubClient()
    authored = [record(3)]  # A suppressed tracked copy must not hide this row.
    if first_page == "duplicate":
        authored.append(record(1, older))  # This copy takes precedence over the newer review.
    for pr in authored:
        pr.update(
            ci_state=None,
            review_decision=None,
            review_requested=False,
            has_unresolved_comments=False,
        )
    assigned = [record(n, path="issues") for n in range(1, _MAX_WORK_ITEMS - 2)]
    if first_page == "suppressed":
        assigned.pop()
    if first_page == "tied":
        assigned[-1]["updated_at"] = cutoff
    tracked = [dict(record(n), is_pull_request=True) for n in (3, 6)]
    monkeypatch.setattr(client, "list_open_authored_prs", MagicMock(return_value=authored))
    monkeypatch.setattr(client, "list_open_assigned_issues", MagicMock(return_value=assigned))
    monkeypatch.setattr(client, "list_recent_tracked_items", MagicMock(return_value=tracked))
    todo = dict(record(201, path="issues"), repo="owner/todos", target=None)
    monkeypatch.setattr(client, "list_open_todo_issues", MagicMock(return_value=[todo]))
    included = _make_fetched_item(202)
    included.updated_at = datetime.fromisoformat(newer)
    monkeypatch.setattr(client, "fetch_item_by_url", MagicMock(return_value=included))
    store = IncludedItemsStore(tmp_path / "included.json")
    store.save([included.url])
    monkeypatch.setattr(client, "fetch_linked_issues", MagicMock(return_value={}))
    backend = WorkdashBackend(
        github_client=client,
        config=WorkdashConfig(github_username="configured-user", repositories=("owner/repo",)),
        included_items_store=store,
        cache_root=tmp_path / "cache",
    )

    items, _ = backend.load_items()

    assert len(items) == _MAX_WORK_ITEMS + 2
    assert any(item.number == 201 for item in items)
    assert included in items
    expected_prs = {2: WorkItemKind.REVIEW_REQUESTED_PR, 3: WorkItemKind.AUTHORED_PR}
    if first_page != "duplicate":
        expected_prs[1] = WorkItemKind.REVIEW_REQUESTED_PR
    if first_page != "full":
        expected_prs[5] = WorkItemKind.REVIEW_REQUESTED_PR
    assert {
        item.number: item.kind
        for item in items
        if item.item_type == WorkItemType.PR and not item.included
    } == expected_prs
    assert len(pages) == (0 if first_page == "full" else 1)


def test_load_items_keeps_only_the_most_recently_updated_items(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # One more tracked issue than the dashboard shows, oldest last, so the cap
    # has to drop the oldest one rather than the tail of the fetch order.
    overflow = _MAX_WORK_ITEMS + 1
    tracked_payload = [
        {
            "id": f"ISSUE-{number}",
            "repo": "owner/repo",
            "number": number,
            "title": f"Tracked {number}",
            "url": f"https://example.com/{number}",
            "created_at": "2026-02-01T00:00:00Z",
            "updated_at": (datetime(2026, 2, 1, tzinfo=UTC) + timedelta(minutes=number)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "is_pull_request": False,
            "state": "OPEN",
        }
        for number in range(overflow)
    ]

    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            return []

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            return [], set()

        def list_open_assigned_issues(self, login, progress_callback=None):
            return []

        def list_open_todo_issues(self, repository, progress_callback=None):
            return []

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            return tracked_payload

    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        config=WorkdashConfig(repositories=("owner/repo",)),
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    assert len(work_items) == _MAX_WORK_ITEMS
    # Most recently updated first, and the single oldest item is the one dropped.
    assert [item.number for item in work_items] == list(range(overflow - 1, 0, -1))


def test_load_items_honors_a_configured_max_items(
    tmp_path: Path,
) -> None:
    # A config.json max_items below the default drops the oldest discovered
    # items beyond the configured cap.
    cap = 5
    overflow = cap + 3
    tracked_payload = [
        {
            "id": f"ISSUE-{number}",
            "repo": "owner/repo",
            "number": number,
            "title": f"Tracked {number}",
            "url": f"https://example.com/{number}",
            "created_at": "2026-02-01T00:00:00Z",
            "updated_at": (datetime(2026, 2, 1, tzinfo=UTC) + timedelta(minutes=number)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "is_pull_request": False,
            "state": "OPEN",
        }
        for number in range(overflow)
    ]

    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            return []

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            return [], set()

        def list_open_assigned_issues(self, login, progress_callback=None):
            return []

        def list_open_todo_issues(self, repository, progress_callback=None):
            return []

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            return tracked_payload

    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        config=WorkdashConfig(repositories=("owner/repo",), max_items=cap),
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    assert len(work_items) == cap
    assert [item.number for item in work_items] == list(range(overflow - 1, overflow - 1 - cap, -1))


def test_load_items_keeps_a_hand_picked_item_older_than_every_discovered_item(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The user asked for these two by hand, so a full dashboard must not hide
    # them even though they are older than everything the selectors found.
    stale_timestamp = "2020-01-01T00:00:00Z"
    todo_payload = [
        {
            "id": "ISSUE-777",
            "repo": "testuser/todos",
            "number": 777,
            "title": "An ancient todo",
            "url": "https://github.com/testuser/todos/issues/777",
            "created_at": stale_timestamp,
            "updated_at": stale_timestamp,
            "target": None,
        }
    ]
    tracked_payload = [
        {
            "id": f"ISSUE-{number}",
            "repo": "owner/repo",
            "number": number,
            "title": f"Tracked {number}",
            "url": f"https://example.com/{number}",
            "created_at": "2026-02-01T00:00:00Z",
            "updated_at": (datetime(2026, 2, 1, tzinfo=UTC) + timedelta(minutes=number)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "is_pull_request": False,
            "state": "OPEN",
        }
        for number in range(_MAX_WORK_ITEMS + 10)
    ]
    included_item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=888,
        created_at=datetime(2020, 1, 1, tzinfo=UTC),
    )
    included_item.included = True

    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            return []

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            return [], set()

        def list_open_assigned_issues(self, login, progress_callback=None):
            return []

        def list_open_todo_issues(self, repository, progress_callback=None):
            return todo_payload

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            return tracked_payload

    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        config=WorkdashConfig(repositories=("owner/repo",), todo_repository="testuser/todos"),
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )
    monkeypatch.setattr(backend, "_load_included_items", lambda report_progress: [included_item])

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    numbers = [item.number for item in work_items]
    assert 777 in numbers, "the todo item was dropped by the row cap"
    assert 888 in numbers, "the included item was dropped by the row cap"


@pytest.mark.parametrize(
    "target",
    ["owner/repo", "https://gitlab.com/owner/repo.git", "https://codeberg.org/owner/repo.git"],
)
def test_load_items_keeps_the_todo_target_when_the_same_issue_is_also_assigned(
    target: str, tmp_path: Path
) -> None:
    issue_payload = {
        "id": "ISSUE-110",
        "repo": "testuser/todos",
        "number": 110,
        "title": "Fix the flaky test",
        "url": "https://github.com/testuser/todos/issues/110",
        "created_at": "2026-02-01T00:00:00Z",
        "updated_at": "2026-02-01T01:00:00Z",
    }

    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            return []

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            return [], set()

        def list_open_assigned_issues(self, login, progress_callback=None):
            return [dict(issue_payload)]

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            return []

        def list_open_todo_issues(self, todo_repository, progress_callback=None):
            return [dict(issue_payload, target=target)]

    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        analysis_cache=MagicMock(),
        config=WorkdashConfig(repositories=("owner/repo",), todo_repository="testuser/todos"),
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    assert [(item.repo, item.number, item.todo_target) for item in work_items] == [
        ("testuser/todos", 110, target)
    ]

    assert display_repo(work_items[0]) == "owner/repo"


def test_load_items_survives_a_todo_repository_that_does_not_exist_yet(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A fresh user has no todo repository yet, so the dashboard must still load."""

    assigned_issue = {
        "id": "ISSUE-11",
        "repo": "owner/repo",
        "number": 11,
        "title": "Broken renderer",
        "url": "https://github.com/owner/repo/issues/11",
        "created_at": "2026-02-01T00:00:00Z",
        "updated_at": "2026-02-01T01:00:00Z",
    }
    monkeypatch.setattr(
        GitHubClient, "list_open_authored_prs", lambda self, login, progress_callback=None: []
    )
    monkeypatch.setattr(GitHubClient, "list_actionable_review_prs", lambda *a, **kw: ([], set()))
    monkeypatch.setattr(
        GitHubClient,
        "list_open_assigned_issues",
        lambda self, login, progress_callback=None: [assigned_issue],
    )
    monkeypatch.setattr(
        GitHubClient,
        "list_recent_tracked_items",
        lambda self, search_scope, progress_callback=None: [],
    )

    def fake_run(command, **kwargs):
        assert command[:3] == ["gh", "api", "graphql"], command
        raise subprocess.CalledProcessError(
            1,
            command,
            stderr="GraphQL: Could not resolve to a Repository with the name 'testuser/todos'.",
        )

    monkeypatch.setattr(github_client_module.subprocess, "run", fake_run)
    backend = WorkdashBackend(
        github_client=GitHubClient(),
        analysis_cache=MagicMock(),
        config=WorkdashConfig(repositories=("owner/repo",), todo_repository="testuser/todos"),
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    assert [(item.repo, item.number) for item in work_items] == [("owner/repo", 11)]


@pytest.mark.parametrize(
    ("closing_issues", "expected_visible", "expected_closing_issue_numbers"),
    [
        # A closing issue in another repository cannot name this pull request's
        # worktree, so only the issues in its own repository are kept. A closing
        # issue in the middle of the range must survive too, not just the min
        # and max, since any of them can name the pull request's worktree.
        (
            [
                ("other/repo", 12),
                ("owner/repo", 41999),
                ("owner/repo", 41900),
                ("owner/repo", 41830),
            ],
            {("owner/repo", 42149), ("owner/repo", 500)},
            (41830, 41900, 41999),
        ),
        # With nothing to redirect to the pull request keeps its own number, but
        # the foreign issue is still work the pull request covers.
        (
            [("other/repo", 12)],
            {("owner/repo", 42149), ("owner/repo", 41830), ("owner/repo", 500)},
            (),
        ),
    ],
)
def test_load_items_hides_every_issue_a_pull_request_closes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    closing_issues: list[tuple[str, int]],
    expected_visible: set[tuple[str, int]],
    expected_closing_issue_numbers: tuple[int, ...],
) -> None:
    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            return [
                {
                    "id": "PR-42149",
                    "repo": "owner/repo",
                    "number": 42149,
                    "title": "Implement the tracked issue",
                    "url": "https://example.com/pull/42149",
                    "created_at": "2026-02-01T00:00:00Z",
                    "updated_at": "2026-02-05T01:00:00Z",
                    "is_draft": False,
                    "ci_state": None,
                    "review_decision": None,
                    "review_requested": False,
                    "has_unresolved_comments": False,
                }
            ]

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            return [], set()

        def list_open_assigned_issues(self, login, progress_callback=None):
            return [
                {
                    "id": "ISSUE-41830",
                    "repo": "owner/repo",
                    "number": 41830,
                    "title": "The issue the pull request closes",
                    "url": "https://example.com/issues/41830",
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-02-04T01:00:00Z",
                },
                {
                    "id": "ISSUE-500",
                    "repo": "owner/repo",
                    "number": 500,
                    "title": "Unrelated assigned issue",
                    "url": "https://example.com/issues/500",
                    "created_at": "2026-01-02T00:00:00Z",
                    "updated_at": "2026-02-03T01:00:00Z",
                },
            ]

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            return [
                {
                    "id": "ISSUE-12",
                    "repo": "other/repo",
                    "number": 12,
                    "title": "Planning issue in another repository",
                    "url": "https://example.com/other/issues/12",
                    "created_at": "2026-01-03T00:00:00Z",
                    "updated_at": "2026-02-02T01:00:00Z",
                    "is_pull_request": False,
                }
            ]

        def list_open_todo_issues(self, todo_repository, progress_callback=None):
            return []

        def fetch_linked_issues(self, pull_requests, progress_callback=None):
            assert pull_requests == [("owner/repo", 42149)]
            return {("owner/repo", 42149): closing_issues}

    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        config=WorkdashConfig(repositories=("owner/repo",)),
        cache_root=tmp_path / "cache",
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
    )

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    assert {(item.repo, item.number) for item in work_items} == expected_visible
    pull_request = next(item for item in work_items if item.item_type == WorkItemType.PR)
    assert pull_request.closing_issue_numbers == expected_closing_issue_numbers
    assert pull_request.linked_issues == tuple(closing_issues)


def test_load_items_hides_an_included_issue_that_a_listed_pull_request_closes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Including the issue by URL brings it back for the session, but a refresh
    # must drop it again because the pull request already covers that work.
    included_issue = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=41830,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    included_issue.included = True

    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            return [
                {
                    "id": "PR-42149",
                    "repo": "owner/repo",
                    "number": 42149,
                    "title": "Implement the tracked issue",
                    "url": "https://example.com/pull/42149",
                    "created_at": "2026-02-01T00:00:00Z",
                    "updated_at": "2026-02-05T01:00:00Z",
                    "is_draft": False,
                    "ci_state": None,
                    "review_decision": None,
                    "review_requested": False,
                    "has_unresolved_comments": False,
                }
            ]

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            return [], set()

        def list_open_assigned_issues(self, login, progress_callback=None):
            return []

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            return []

        def list_open_todo_issues(self, todo_repository, progress_callback=None):
            return []

        def fetch_item_by_url(self, parsed_url, github_username, progress_callback=None):
            return included_issue

        def fetch_linked_issues(self, pull_requests, progress_callback=None):
            return {("owner/repo", 42149): [("owner/repo", 41830)]}

    store = IncludedItemsStore(tmp_path / "included.json")
    store.save(["https://github.com/owner/repo/issues/41830"])
    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        config=WorkdashConfig(repositories=("owner/repo",)),
        cache_root=tmp_path / "cache",
        included_items_store=store,
    )

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    assert [(item.item_type, item.number) for item in work_items] == [(WorkItemType.PR, 42149)]
    # The URL stays in the store, so the issue is still there to be re-included.
    assert store.load() == ["https://github.com/owner/repo/issues/41830"]


def test_compute_suggestion_markers_marks_only_the_oldest_created_item() -> None:
    now = datetime(2026, 2, 26, tzinfo=UTC)
    items = [
        make_work_item(
            item_type=WorkItemType.ISSUE,
            kind=WorkItemKind.TRACKED_ISSUE,
            number=number,
            created_at=now - timedelta(days=age),
        )
        for number, age in ((1, 2), (2, 30), (3, 10))
    ]
    items[1].updated_at = now  # The oldest creation has the newest update.
    assert compute_suggestion_markers(items) == {(WorkItemType.ISSUE, "owner/repo", 2): "*"}


def test_compute_suggestion_markers_prefers_pr_when_age_is_tied() -> None:
    created_at = datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC)
    issue = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=20,
        created_at=created_at,
    )
    pull_request = make_work_item(
        item_type=WorkItemType.PR,
        kind=WorkItemKind.TRACKED_PR,
        number=21,
        created_at=created_at,
    )

    assert compute_suggestion_markers([issue, pull_request]) == {
        (WorkItemType.PR, "owner/repo", 21): "*"
    }


def test_compute_suggestion_markers_returns_empty_for_no_work_items() -> None:
    assert compute_suggestion_markers([]) == {}


def test_analyze_item_uses_cache_then_falls_back_to_analyzer_and_saves() -> None:
    class FakeGitHubClient:
        def list_open_authored_prs(
            self, login, progress_callback=None
        ):  # pragma: no cover - unused here
            raise AssertionError("list_open_authored_prs should not be called")

        def list_open_assigned_issues(
            self, login, progress_callback=None
        ):  # pragma: no cover - unused here
            raise AssertionError("list_open_assigned_issues should not be called")

        def list_recent_tracked_items(
            self, repositories, progress_callback=None
        ):  # pragma: no cover - unused here
            raise AssertionError("list_recent_tracked_items should not be called")

    class FakeAnalysisCache:
        def __init__(self) -> None:
            self.saved: list[tuple[int, str | None]] = []

        def is_valid(self, item: WorkItem) -> bool:
            return item.number == 100

        def load_analysis(self, item: WorkItem) -> str | None:
            if item.number == 100:
                return "cached analysis"
            return None

        def load_analysis_date(self, item: WorkItem) -> datetime | None:
            return None

        def build_analysis_path(self, item: WorkItem) -> Path:
            return Path(f"/tmp/analyses/owner_repo_PR{item.number}.md")

        def save(self, item: WorkItem, analysis: str | None = None) -> None:
            self.saved.append((item.number, analysis))

    class FakeAnalyzer:
        def __init__(self) -> None:
            self.analyze_calls: list[tuple[int, list[str] | None]] = []

        def analyze(
            self,
            item: WorkItem,
            command_tokens: list[str] | None = None,
            *,
            cwd=None,
            zellij_session=None,
            group=None,
        ) -> str | None:
            self.analyze_calls.append((item.number, command_tokens))
            return f"## Summary\nanalysis {item.number}"

    cache = FakeAnalysisCache()
    analyzer = FakeAnalyzer()
    config = WorkdashConfig(
        github_username="testuser",
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
            "pi": AgentConfig(launch="pi"),
        },
        repositories=("owner/*",),
        workdir="~/src",
    )
    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        analysis_cache=cache,
        analyzer=analyzer,
        config=config,
    )
    cached_item = make_work_item(
        item_type=WorkItemType.PR,
        kind=WorkItemKind.AUTHORED_PR,
        number=100,
        created_at=datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC),
    )
    uncached_item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=101,
        created_at=datetime(2026, 2, 2, 0, 0, 0, tzinfo=UTC),
    )

    cached_result = backend.analyze_item(cached_item, tool="cached")
    generated_result = backend.analyze_item(
        uncached_item, tool="codex", cwd="/tmp/worktree", zellij_session="workdash-main"
    )

    assert cached_result == "/tmp/analyses/owner_repo_PR100.md"
    assert generated_result == "/tmp/analyses/owner_repo_PR101.md"
    assert uncached_item.analysis == "## Summary\nanalysis 101"
    assert cache.saved == [(101, "## Summary\nanalysis 101")]
    assert analyzer.analyze_calls == [(101, ["codex", "exec"])]


def test_analyze_item_tool_claude_bypasses_cache() -> None:
    class FakeGitHubClient:
        def list_open_authored_prs(
            self, login, progress_callback=None
        ):  # pragma: no cover - unused here
            raise AssertionError("list_open_authored_prs should not be called")

        def list_open_assigned_issues(
            self, login, progress_callback=None
        ):  # pragma: no cover - unused here
            raise AssertionError("list_open_assigned_issues should not be called")

        def list_recent_tracked_items(
            self, repositories, progress_callback=None
        ):  # pragma: no cover - unused here
            raise AssertionError("list_recent_tracked_items should not be called")

    class FakeAnalysisCache:
        def __init__(self) -> None:
            self.saved: list[tuple[int, str | None]] = []

        def is_valid(self, item: WorkItem) -> bool:
            return True

        def load_analysis(self, item: WorkItem) -> str | None:
            return "cached analysis"

        def load_analysis_date(self, item: WorkItem) -> datetime | None:
            return None

        def build_analysis_path(self, item: WorkItem) -> Path:
            return Path(f"/tmp/analyses/owner_repo_PR{item.number}.md")

        def save(self, item: WorkItem, analysis: str | None = None) -> None:
            self.saved.append((item.number, analysis))

    class FakeAnalyzer:
        def __init__(self) -> None:
            self.analyze_calls: list[tuple[int, list[str] | None]] = []

        def analyze(
            self,
            item: WorkItem,
            command_tokens: list[str] | None = None,
            *,
            cwd=None,
            zellij_session=None,
            group=None,
        ) -> str | None:
            self.analyze_calls.append((item.number, command_tokens))
            return f"## Summary\nfresh analysis {item.number}"

    cache = FakeAnalysisCache()
    analyzer = FakeAnalyzer()
    config = WorkdashConfig(
        github_username="testuser",
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
            "pi": AgentConfig(launch="pi"),
        },
        repositories=("owner/*",),
        workdir="~/src",
    )
    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        analysis_cache=cache,
        analyzer=analyzer,
        config=config,
    )
    item = make_work_item(
        item_type=WorkItemType.PR,
        kind=WorkItemKind.AUTHORED_PR,
        number=55,
        created_at=datetime(2026, 2, 3, 0, 0, 0, tzinfo=UTC),
    )

    analysis_path = backend.analyze_item(item, tool="claude")

    assert analysis_path == "/tmp/analyses/owner_repo_PR55.md"
    assert cache.saved == [(55, "## Summary\nfresh analysis 55")]
    assert analyzer.analyze_calls == [(55, ["claude", "-p"])]


def test_analyze_item_uses_config_boundary_for_malformed_agent_command(tmp_path) -> None:
    analyzer = MagicMock()
    config = WorkdashConfig(
        github_username="testuser",
        agents={
            "codex": AgentConfig(analyze="codex 'broken", launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
        },
        repositories=("owner/*",),
        workdir="~/src",
    )
    backend = WorkdashBackend(
        github_client=MagicMock(),
        analyzer=analyzer,
        config=config,
        cache_root=tmp_path / "cache",
    )
    item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=101,
        created_at=datetime(2026, 2, 2, 0, 0, 0, tzinfo=UTC),
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        backend.analyze_item(item, tool="codex")

    assert error.value.invalid_fields == ("agents.codex.analyze: No closing quotation",)
    analyzer.analyze.assert_not_called()


def test_analyze_item_uses_config_boundary_for_non_string_agent_command(tmp_path) -> None:
    analyzer = MagicMock()
    config = WorkdashConfig(
        github_username="testuser",
        agents={
            "codex": AgentConfig(analyze=["codex", "exec"], launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
        },
        repositories=("owner/*",),
        workdir="~/src",
    )
    backend = WorkdashBackend(
        github_client=MagicMock(),
        analyzer=analyzer,
        config=config,
        cache_root=tmp_path / "cache",
    )
    item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=101,
        created_at=datetime(2026, 2, 2, 0, 0, 0, tzinfo=UTC),
    )

    with pytest.raises(WorkdashConfigValidationError) as error:
        backend.analyze_item(item, tool="codex")

    assert error.value.invalid_fields == ("agents.codex.analyze: expected a non-empty string",)
    analyzer.analyze.assert_not_called()


def test_analyze_item_runs_pi_with_its_configured_analyze_command() -> None:
    analyzer = MagicMock()
    analyzer.analyze.return_value = "## Summary\nanalysis"
    cache = MagicMock()
    config = WorkdashConfig(
        github_username="testuser",
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "pi": AgentConfig(analyze="pi --no-session --tools read,grep,find,ls -p"),
        },
        repositories=("owner/*",),
        workdir="~/src",
    )
    backend = WorkdashBackend(
        github_client=MagicMock(),
        analysis_cache=cache,
        analyzer=analyzer,
        config=config,
    )
    item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=101,
        created_at=datetime(2026, 2, 2, 0, 0, 0, tzinfo=UTC),
    )

    backend.analyze_item(
        item, tool="pi", cwd="/tmp/worktree", zellij_session="workdash-main", group="repo"
    )

    analyzer.analyze.assert_called_once_with(
        item,
        command_tokens=["pi", "--no-session", "--tools", "read,grep,find,ls", "-p"],
        cwd="/tmp/worktree",
        zellij_session="workdash-main",
        group="repo",
    )
    cache.save.assert_called_once_with(item, "## Summary\nanalysis")


def test_analyze_item_rejects_unsupported_agent_without_codex_fallback(tmp_path) -> None:
    analyzer = MagicMock()
    config = WorkdashConfig(
        github_username="testuser",
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
        },
        repositories=("owner/*",),
        workdir="~/src",
    )
    backend = WorkdashBackend(
        github_client=MagicMock(),
        analyzer=analyzer,
        config=config,
        cache_root=tmp_path / "cache",
    )
    item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.TRACKED_ISSUE,
        number=101,
        created_at=datetime(2026, 2, 2, 0, 0, 0, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="Unsupported analyze agent: 'vscode'"):
        backend.analyze_item(item, tool="vscode")

    analyzer.analyze.assert_not_called()


# ---------------------------------------------------------------------------
# include entry points
# ---------------------------------------------------------------------------


def _make_include_backend(
    tmp_path: Path, github_client: GitHubClient
) -> tuple[WorkdashBackend, IncludedItemsStore]:
    store = IncludedItemsStore(tmp_path / "included.json")
    backend = WorkdashBackend(
        github_client=github_client,
        included_items_store=store,
        cache_root=tmp_path / "cache",
    )
    return backend, store


def _make_fetched_item(number: int = 1) -> WorkItem:
    return WorkItem(
        kind=WorkItemKind.TRACKED_PR,
        item_type=WorkItemType.PR,
        repo="owner/repo",
        number=number,
        title="fetched",
        created_at=datetime(2026, 4, 1, 0, 0, 0, tzinfo=UTC),
        updated_at=datetime(2026, 4, 2, 0, 0, 0, tzinfo=UTC),
        url=f"https://github.com/owner/repo/pull/{number}",
        included=True,
    )


def test_include_item_by_url_persists_canonical_url_on_success(tmp_path: Path) -> None:
    # URL with noisy path/query/fragment must collapse to the canonical form
    # when saved so subsequent refreshes match by identity.
    github_client = MagicMock(spec=GitHubClient)
    github_client.fetch_item_by_url.return_value = _make_fetched_item(1)
    backend, store = _make_include_backend(tmp_path, github_client)

    result = backend.include_item_by_url(
        "https://github.com/owner/repo/pull/1/files?diff=1#diff-abc",
        existing_identities=set(),
    )

    assert result.fetched_item is not None
    assert store.load() == ["https://github.com/owner/repo/pull/1"]


def test_include_item_by_url_marks_invalid_and_does_not_persist_for_invalid_url(
    tmp_path: Path,
) -> None:
    github_client = MagicMock(spec=GitHubClient)
    backend, store = _make_include_backend(tmp_path, github_client)

    result = backend.include_item_by_url(
        "https://example.com/not-github", existing_identities=set()
    )

    assert result == IncludeResult(invalid=True)
    github_client.fetch_item_by_url.assert_not_called()
    assert store.load() == []


def test_include_item_by_url_reports_transient_without_persisting(tmp_path: Path) -> None:
    github_client = MagicMock(spec=GitHubClient)
    github_client.fetch_item_by_url.side_effect = TransientFetchError("HTTP 503")
    backend, store = _make_include_backend(tmp_path, github_client)

    result = backend.include_item_by_url(
        "https://github.com/owner/repo/pull/1", existing_identities=set()
    )

    assert result == IncludeResult(transient_failure=True)
    assert store.load() == []


def test_include_item_by_url_duplicate_identity_persists_canonical_without_fetch(
    tmp_path: Path,
) -> None:
    # An identity already visible on-screen must short-circuit the fetch, persist
    # the canonical URL idempotently, and surface ``duplicate_identity`` so the
    # TUI can move the cursor without mutating its item list.
    github_client = MagicMock(spec=GitHubClient)
    backend, store = _make_include_backend(tmp_path, github_client)
    identity = (WorkItemType.PR, "owner/repo", 1)

    first = backend.include_item_by_url(
        "https://github.com/owner/repo/pull/1/files",
        existing_identities={identity},
    )
    second = backend.include_item_by_url(
        "https://github.com/owner/repo/pull/1?diff=1",
        existing_identities={identity},
    )

    assert first == IncludeResult(duplicate_identity=identity)
    assert second == IncludeResult(duplicate_identity=identity)
    github_client.fetch_item_by_url.assert_not_called()
    assert store.load() == ["https://github.com/owner/repo/pull/1"]


@pytest.mark.parametrize("total, expected", [(0, False), (2, True)])
def test_included_issue_immediately_has_its_native_sub_issue_status(
    monkeypatch, tmp_path, total, expected
):
    import json

    url = "https://github.com/owner/repo/issues/1"
    payload = {
        "data": {
            "repository": {
                "issue": {
                    "state": "OPEN",
                    "title": "Work",
                    "url": url,
                    "createdAt": "2026-01-01T00:00:00Z",
                    "updatedAt": "2026-01-02T00:00:00Z",
                    "subIssuesSummary": {"total": total},
                }
            }
        }
    }

    def fake_run(command, **kwargs):
        assert command[:3] == ["gh", "api", "graphql"]
        assert "subIssuesSummary { total }" in command[4]
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend, store = _make_include_backend(tmp_path, GitHubClient())
    result = backend.include_item_by_url(f"{url}?query=1#fragment", set())

    assert result.fetched_item is not None
    assert result.fetched_item.url == url
    assert result.fetched_item.item_type is WorkItemType.ISSUE
    assert result.fetched_item.included is True
    assert result.fetched_item.has_sub_issues is expected
    assert result.fetched_item.sub_issue_total == total
    assert store.load() == [url]


def test_native_sub_issue_totals_survive_dedup(tmp_path):
    client = MagicMock(spec=GitHubClient)
    for name in (
        "list_open_authored_prs",
        "list_open_assigned_issues",
        "list_recent_tracked_items",
        "list_open_todo_issues",
    ):
        getattr(client, name).return_value = []
    client.list_actionable_review_prs.return_value = ([], set())
    issue = {
        "id": "I1",
        "repo": "owner/repo",
        "number": 1,
        "title": "parent",
        "url": "https://github.com/owner/repo/issues/1",
        "created_at": "2026-02-01T00:00:00Z",
        "updated_at": "2026-02-02T00:00:00Z",
    }
    client.list_open_assigned_issues.return_value = [
        {**issue, "sub_issue_total": 2},
        {**issue, "number": 4, "sub_issue_total": 0},
        {**issue, "number": 5, "sub_issue_total": 2},
        {**issue, "number": 6, "sub_issue_total": None},
    ]
    client.list_open_todo_issues.return_value = [{**issue, "target": None}]
    client.list_recent_tracked_items.return_value = [
        {**issue, "number": 2, "is_pull_request": False, "sub_issue_total": 1},
        {**issue, "number": 3, "is_pull_request": False, "sub_issue_total": 0},
        {**issue, "number": 4, "is_pull_request": False, "sub_issue_total": 2},
        {**issue, "number": 5, "is_pull_request": False, "sub_issue_total": 0},
        {**issue, "number": 6, "is_pull_request": False, "sub_issue_total": 2},
    ]
    backend, _ = _make_include_backend(tmp_path, client)
    items, _ = backend.load_items()
    assert {item.number: (item.sub_issue_total, item.has_sub_issues) for item in items} == {
        1: (2, True),
        2: (1, True),
        3: (0, False),
        4: (0, False),
        5: (2, True),
        6: (2, True),
    }


@pytest.mark.parametrize("initial_state", ["missing", "CLOSED", "HTTP 503"])
def test_load_items_handles_unavailable_included_pull_request(monkeypatch, tmp_path, initial_state):
    import json

    item = _make_fetched_item(111)
    client = MagicMock(spec=GitHubClient)
    for name in (
        "list_open_authored_prs",
        "list_open_assigned_issues",
        "list_recent_tracked_items",
        "list_open_todo_issues",
    ):
        getattr(client, name).return_value = []
    client.list_actionable_review_prs.return_value = ([], set())
    client.fetch_item_by_url.side_effect = GitHubClient().fetch_item_by_url
    client.fetch_linked_issues.return_value = {}
    backend, store = _make_include_backend(tmp_path, client)
    state = initial_state
    if state != "missing":
        store.save([item.url])

    def run(command, **kwargs):
        assert command[:6] == ["gh", "pr", "view", "111", "--repo", "owner/repo"]
        if state == "HTTP 503":
            raise subprocess.CalledProcessError(1, command, stderr="HTTP 503: Service Unavailable")
        assert state in {"CLOSED", "OPEN"}
        payload = {
            "state": state,
            "title": item.title,
            "url": item.url,
            "createdAt": item.created_at.isoformat(),
            "updatedAt": item.updated_at.isoformat(),
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(github_client_module.time, "sleep", lambda _: None)

    items, _ = backend.load_items()
    assert items == []
    if initial_state == "HTTP 503":
        assert store.load() == [item.url]
        state = "OPEN"
        items, _ = backend.load_items()
        assert [(row.url, row.included) for row in items] == [(item.url, True)]
    else:
        assert store.load() == []
        if initial_state == "missing":
            client.fetch_item_by_url.assert_not_called()


@pytest.mark.parametrize(
    ("stderr", "retained"),
    [("Bad credentials", False), ("HTTP 503: Service Unavailable", True)],
)
def test_included_issue_command_failure_lifecycle(monkeypatch, tmp_path, stderr, retained):
    url = "https://github.com/owner/repo/issues/5"

    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(1, command, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fail)
    monkeypatch.setattr(github_client_module.time, "sleep", lambda _: None)
    backend, store = _make_include_backend(tmp_path, GitHubClient())
    store.save([url])

    assert backend._load_included_items(lambda _: None) == []
    assert store.load() == ([url] if retained else [])


@pytest.mark.parametrize("failed_command", [False, True])
@pytest.mark.parametrize(
    ("message", "retained"),
    [("Bad credentials", False), ("API rate limit exceeded", True)],
)
def test_included_issue_graphql_error_lifecycle(
    monkeypatch, tmp_path, failed_command, message, retained
):
    import json

    url = "https://github.com/owner/repo/issues/5"
    payload = json.dumps({"errors": [{"message": message}]})

    def run(command, **kwargs):
        if failed_command:
            raise subprocess.CalledProcessError(1, command, output=payload, stderr=message)
        return subprocess.CompletedProcess(command, 0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(github_client_module.time, "sleep", lambda _: None)
    backend, store = _make_include_backend(tmp_path, GitHubClient())
    store.save([url])

    assert backend._load_included_items(lambda _: None) == []
    assert store.load() == ([url] if retained else [])


@pytest.mark.parametrize("failed_command", [False, True])
@pytest.mark.parametrize(
    "error",
    [
        {"message": "Something went wrong"},
        {
            "message": "Could not resolve to an Issue",
            "type": "NOT_FOUND",
            "path": ["repository", "issue", "title"],
        },
    ],
)
def test_included_issue_unexpected_graphql_error_survives_refresh_and_recovers(
    monkeypatch, tmp_path, failed_command, error
):
    import json

    url = "https://github.com/owner/repo/issues/5"
    payload = {"errors": [error]}

    def run(command, **kwargs):
        if failed_command and "errors" in payload:
            raise subprocess.CalledProcessError(
                1, command, output=json.dumps(payload), stderr="GraphQL error"
            )
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    backend, store = _make_include_backend(tmp_path, GitHubClient())
    store.save([url])

    assert backend._load_included_items(lambda _: None) == []
    assert store.load() == [url]
    payload.clear()
    payload.update(
        {
            "data": {
                "repository": {
                    "issue": {
                        "state": "OPEN",
                        "title": "Work",
                        "url": url,
                        "createdAt": "2026-01-01T00:00:00Z",
                        "updatedAt": "2026-01-02T00:00:00Z",
                        "subIssuesSummary": {"total": 0},
                    }
                }
            }
        }
    )
    items = backend._load_included_items(lambda _: None)
    assert len(items) == 1 and items[0].url == url
    assert store.load() == [url]


def test_included_issue_summary_error_survives_refresh_and_recovers(monkeypatch, tmp_path):
    import json

    url = "https://github.com/owner/repo/issues/5"
    node = {
        "state": "OPEN",
        "title": "Work",
        "url": url,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "subIssuesSummary": None,
    }
    payload = {
        "data": {"repository": {"issue": node}},
        "errors": [
            {"message": "summary unavailable", "path": ["repository", "issue", "subIssuesSummary"]}
        ],
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(payload), stderr=""
        ),
    )
    backend, store = _make_include_backend(tmp_path, GitHubClient())
    store.save([url])
    items = backend._load_included_items(lambda _: None)
    assert len(items) == 1 and not items[0].has_sub_issues
    assert store.load() == [url]
    node["subIssuesSummary"] = {"total": 2}
    del payload["errors"]
    items = backend._load_included_items(lambda _: None)
    assert len(items) == 1 and items[0].has_sub_issues
    assert store.load() == [url]


@pytest.mark.parametrize("source", ["assigned", "tracked", "todo", "included"])
def test_refresh_warns_when_sub_issue_lookup_fails(monkeypatch, tmp_path, source):
    import json

    url = "https://github.com/owner/repo/issues/5"
    node = {
        "__typename": "Issue",
        "id": "I5",
        "number": 5,
        "title": "Work",
        "url": url,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "state": "OPEN",
        "repository": {"nameWithOwner": "owner/repo"},
        "subIssuesSummary": None,
        "body": "",
    }
    if source in ("assigned", "tracked"):
        path = [source, "nodes", 0]
        data = {source: {"nodes": [node]}}
    elif source == "todo":
        path = ["repository", "issues", "nodes", 0]
        data = {"repository": {"issues": {"nodes": [node]}}}
    else:
        path = ["repository", "issue"]
        data = {"repository": {"issue": node}}
    payload = {
        "data": data,
        "errors": [{"message": "summary unavailable", "path": path + ["subIssuesSummary"]}],
    }

    def failed_gh(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command, output=json.dumps(payload), stderr="GraphQL: summary unavailable"
        )

    monkeypatch.setattr(subprocess, "run", failed_gh)
    methods = {
        "assigned": "list_open_assigned_issues",
        "tracked": "list_recent_tracked_items",
        "todo": "list_open_todo_issues",
        "included": "fetch_item_by_url",
    }
    for name in (
        "list_open_authored_prs",
        "list_open_assigned_issues",
        "list_recent_tracked_items",
        "list_open_todo_issues",
    ):
        if name != methods[source]:
            monkeypatch.setattr(GitHubClient, name, lambda *args, **kwargs: [])
    monkeypatch.setattr(GitHubClient, "list_actionable_review_prs", lambda *a, **kw: ([], set()))
    backend, store = _make_include_backend(tmp_path, GitHubClient())
    backend.config = WorkdashConfig(repositories=("owner/repo",), todo_repository="owner/repo")
    if source == "included":
        store.save([url])
    progress = []
    items, _ = backend.load_items(progress_callback=progress.append)
    assert [(item.number, item.sub_issue_total) for item in items] == [(5, None)]
    assert any(
        "Warning" in line and "sub-issue" in line and "summary unavailable" in line
        for line in progress
    )


def test_include_pull_request_when_linked_issue_lookup_fails(tmp_path: Path) -> None:
    github_client = MagicMock(spec=GitHubClient)
    item = _make_fetched_item(2)
    github_client.fetch_item_by_url.return_value = item
    github_client.fetch_linked_issues_for_pull_request.side_effect = RuntimeError("unavailable")
    backend, store = _make_include_backend(tmp_path, github_client)

    result = backend.include_item_by_url(item.url, set())

    assert result.fetched_item == item
    assert store.load() == [item.url]


def test_included_pull_request_loads_linked_issue_metadata(tmp_path: Path) -> None:
    github_client = MagicMock(spec=GitHubClient)
    github_client.fetch_item_by_url.return_value = _make_fetched_item(2)
    github_client.fetch_linked_issues_for_pull_request.return_value = [
        ("owner/repo", 1),
        ("other/repo", 3),
    ]
    backend, _ = _make_include_backend(tmp_path, github_client)

    item = backend.include_item_by_url("https://github.com/owner/repo/pull/2", set()).fetched_item

    assert item.linked_issues == (("owner/repo", 1), ("other/repo", 3))
    assert item.closing_issue_numbers == (1,)


def _pin_backend(tmp_path: Path) -> WorkdashBackend:
    return WorkdashBackend(
        github_client=MagicMock(),
        analysis_cache=MagicMock(),
        analyzer=MagicMock(),
        config=WorkdashConfig(repositories=("owner/repo",)),
        config_path=tmp_path / "config.json",
    )


def test_toggle_pin_persists_and_flips_item_state(tmp_path: Path) -> None:
    from workdash.config import load_pins
    from workdash.models import pin_key

    backend = _pin_backend(tmp_path)
    item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.ASSIGNED_ISSUE,
        number=7,
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )

    assert backend.toggle_pin(item) is True
    assert item.pinned is True
    assert load_pins(tmp_path / "config.json") == [pin_key(item)]

    assert backend.toggle_pin(item) is False
    assert item.pinned is False
    assert load_pins(tmp_path / "config.json") == []


def test_apply_pins_marks_listed_items_and_prunes_gone_pins(tmp_path: Path) -> None:
    from workdash.config import load_pins, save_pins
    from workdash.models import pin_key

    backend = _pin_backend(tmp_path)
    present = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.ASSIGNED_ISSUE,
        number=7,
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    gone = make_work_item(
        item_type=WorkItemType.PR,
        kind=WorkItemKind.AUTHORED_PR,
        number=9,
        created_at=datetime(2026, 2, 2, tzinfo=UTC),
    )
    save_pins([pin_key(present), pin_key(gone)], tmp_path / "config.json")

    backend._apply_pins([present], {pin_key(present)})

    assert present.pinned is True
    assert load_pins(tmp_path / "config.json") == [pin_key(present)]


def test_load_items_keeps_a_pin_on_an_item_the_max_items_cap_would_drop(
    tmp_path: Path,
) -> None:
    # A pin is dropped only when GitHub stops returning the item, so the cap
    # must keep the pinned item and its stored pin even when newer work fills
    # the dashboard.
    from workdash.config import load_pins, save_pins

    cap = 3
    stale_timestamp = "2020-01-01T00:00:00Z"
    tracked_payload = [
        {
            "id": "ISSUE-1",
            "repo": "owner/repo",
            "number": 1,
            "title": "Ancient pinned issue",
            "url": "https://example.com/1",
            "created_at": stale_timestamp,
            "updated_at": stale_timestamp,
            "is_pull_request": False,
            "state": "OPEN",
        }
    ] + [
        {
            "id": f"ISSUE-{number}",
            "repo": "owner/repo",
            "number": number,
            "title": f"Tracked {number}",
            "url": f"https://example.com/{number}",
            "created_at": "2026-02-01T00:00:00Z",
            "updated_at": (datetime(2026, 2, 1, tzinfo=UTC) + timedelta(minutes=number)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "is_pull_request": False,
            "state": "OPEN",
        }
        for number in range(2, 2 + cap + 2)
    ]

    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            return []

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            return [], set()

        def list_open_assigned_issues(self, login, progress_callback=None):
            return []

        def list_open_todo_issues(self, repository, progress_callback=None):
            return []

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            return tracked_payload

    config_path = tmp_path / "config.json"
    save_pins(["issue:owner/repo#1"], config_path)
    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        analysis_cache=MagicMock(),
        config=WorkdashConfig(repositories=("owner/repo",), max_items=cap),
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
        config_path=config_path,
    )

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    assert len(work_items) == cap
    assert work_items[0].number == 1
    assert work_items[0].pinned is True
    assert load_pins(config_path) == ["issue:owner/repo#1"]


def test_load_items_keeps_a_pin_on_a_review_suppressed_pr(tmp_path: Path) -> None:
    # A suppressed-but-open PR is still returned by GitHub, so its stored pin
    # must survive the refresh even though the PR is hidden from the list.
    from workdash.config import load_pins, save_pins

    pr_payload = {
        "id": "PR-1",
        "repo": "owner/repo",
        "number": 1,
        "title": "Suppressed review",
        "url": "https://example.com/pr/1",
        "created_at": "2026-02-01T00:00:00Z",
        "updated_at": "2026-02-02T00:00:00Z",
        "is_pull_request": True,
        "state": "OPEN",
    }

    class FakeGitHubClient:
        def list_open_authored_prs(self, login, progress_callback=None):
            return []

        def list_actionable_review_prs(self, login, tracked_pull_requests, **kwargs):
            return [], {(WorkItemType.PR, "owner/repo", 1)}

        def list_open_assigned_issues(self, login, progress_callback=None):
            return []

        def list_open_todo_issues(self, repository, progress_callback=None):
            return []

        def list_recent_tracked_items(self, search_scope, progress_callback=None):
            return [pr_payload]

    config_path = tmp_path / "config.json"
    save_pins(["pr:owner/repo#1"], config_path)
    backend = WorkdashBackend(
        github_client=FakeGitHubClient(),
        analysis_cache=MagicMock(),
        config=WorkdashConfig(repositories=("owner/repo",)),
        included_items_store=IncludedItemsStore(tmp_path / "included.json"),
        config_path=config_path,
    )

    work_items, _markers = backend.load_items(progress_callback=lambda _: None)

    assert all(item.number != 1 for item in work_items)
    assert load_pins(config_path) == ["pr:owner/repo#1"]
