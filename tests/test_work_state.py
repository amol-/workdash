import json
import subprocess
from unittest.mock import MagicMock

import pytest

from gh_work_state_fake import (
    AFTER_PUSH,
    BEFORE_PUSH,
    HEAD_SHA,
    OLD_HEAD_SHA,
    PUSHED_AT,
    check_run,
    comment,
    failure,
    install_fake_github,
    review,
    status_context,
    thread,
)
from workdash.control.session import format_work_item_id
from workdash.github_client import (
    _PULL_REQUESTS_PER_QUERY,
    BlockerLookupError,
    GitHubClient,
)
from workdash.models import WorkItemKind

PR = "owner/repo#51"


def test_open_issue_blockers_sends_balanced_queries(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.page_size = 1
    github.add_issue("owner/repo#1", blocked_by=("owner/repo#2", "other/repo#3"))
    github.add_issue("owner/repo#2")
    github.add_issue("other/repo#3")
    answer = github._IssueBlockers
    queries = []

    def check_query(query):
        queries.append(query)
        depth = 0
        for char in query:
            depth += (char == "{") - (char == "}")
            assert depth >= 0
        assert depth == 0
        return answer(query)

    monkeypatch.setattr(github, "_IssueBlockers", check_query)
    assert GitHubClient().open_issue_blockers("owner/repo", 1) == [
        "owner/repo#2",
        "other/repo#3",
    ]
    assert len(queries) == 2


def _evaluate(*refs: str):
    return GitHubClient().evaluate_pull_requests(
        [(ref.partition("#")[0], int(ref.partition("#")[2])) for ref in refs or (PR,)],
        github_username="TestUser",
        todo_repository="testuser/todos",
    )


@pytest.mark.parametrize(
    ("checks", "rulesets", "protection", "expected"),
    [
        pytest.param([], [], "unprotected", ("no_checks", ()), id="no-checks-required"),
        pytest.param([], ["build"], "unprotected", ("unknown", ()), id="absent-required-check"),
        (
            [check_run("tests"), status_context("lint", "SUCCESS")],
            [],
            "unprotected",
            ("passing", ()),
        ),
        (
            [check_run("a", "NEUTRAL"), check_run("b", "SKIPPED")],
            [],
            "unprotected",
            ("passing", ()),
        ),
        ([check_run("build")], ["build"], ["build"], ("passing", ())),
        ([check_run("tests")], ["build"], "unprotected", ("unknown", ())),
        ([], [], ["build"], ("unknown", ())),
        ([check_run("build")], [], ["build", "deploy"], ("unknown", ())),
        ([check_run("build")], ["build"], None, ("passing", ())),
        pytest.param([], "unreadable", "unprotected", ("unknown", ()), id="unreadable-ruleset"),
        ([], [], "unreadable", ("unknown", ())),
        (
            [check_run("a", "FAILURE"), check_run("b", None, status="QUEUED")],
            "unreadable",
            "unprotected",
            ("failing", ("a",)),
        ),
        (
            [check_run("slow", "TIMED_OUT"), status_context("ci/legacy", "ERROR")],
            [],
            "unprotected",
            ("failing", ("slow", "ci/legacy")),
        ),
        ([check_run("tests", None, status="IN_PROGRESS")], [], "unprotected", ("pending", ())),
        ([status_context("deploy", "EXPECTED")], [], "unprotected", ("pending", ())),
        ([check_run("tests", "STALE")], [], "unprotected", ("unknown", ())),
        (
            [check_run("tests"), check_run("tests", "CANCELLED", started=PUSHED_AT)],
            [],
            "unprotected",
            ("failing", ("tests",)),
        ),
        (
            [
                check_run("tests", "FAILURE", started=PUSHED_AT),
                check_run("tests", "FAILURE"),
                check_run("lint", "FAILURE"),
            ],
            [],
            "unprotected",
            ("failing", ("tests", "lint")),
        ),
        (
            [
                check_run("tests", None, status="QUEUED", started=None),
                check_run("tests", "FAILURE", started=PUSHED_AT),
            ],
            [],
            "unprotected",
            ("failing", ("tests",)),
        ),
        (
            [check_run("build", "FAILURE", workflow=1), check_run("build", workflow=2)],
            [],
            "unprotected",
            ("failing", ("build",)),
        ),
        (
            [
                check_run("lint", "FAILURE", app="circleci", workflow=None),
                check_run("lint", app="buildkite", workflow=None),
            ],
            [],
            "unprotected",
            ("failing", ("lint",)),
        ),
        (
            [
                check_run("build", "FAILURE", started=PUSHED_AT, workflow=2),
                check_run("build", workflow=2),
                check_run("build", workflow=3),
            ],
            ["build"],
            "unprotected",
            ("failing", ("build",)),
        ),
    ],
)
def test_ci_status_of_the_current_head(monkeypatch, checks, rulesets, protection, expected) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(PR, checks={HEAD_SHA: checks} if checks else {})
    github.ruleset_checks[("owner/repo", "main")] = rulesets
    if protection != "unprotected":
        github.protection_checks[("owner/repo", "main")] = protection

    [state] = _evaluate()

    assert (state.ci_status, state.failing_checks) == expected
    assert state.reasons == (("fix_ci",) if expected[0] == "failing" else ())
    assert state.ready == (expected[0] == "failing")


def test_ci_status_is_unknown_when_github_lists_an_older_commit_than_the_head(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(
        PR, latest_commit=OLD_HEAD_SHA, checks={OLD_HEAD_SHA: [check_run("tests", "FAILURE")]}
    )

    [state] = _evaluate()

    assert (state.ci_status, state.ready) == ("unknown", False)


@pytest.mark.parametrize(
    "new_check, expected_ci, reasons",
    [
        (check_run("tests", None, status="IN_PROGRESS"), "pending", ()),
        (check_run("tests"), "passing", ()),
        (check_run("tests", "FAILURE"), "failing", ("fix_ci",)),
    ],
    ids=["pending", "passing", "failing"],
)
def test_ci_uses_the_replacement_head(monkeypatch, new_check, expected_ci, reasons):
    github = install_fake_github(monkeypatch)
    github.add_pull_request(
        PR,
        head=HEAD_SHA,
        checks={OLD_HEAD_SHA: [check_run("old tests", "FAILURE")], HEAD_SHA: [new_check]},
    )

    [state] = _evaluate()

    assert (state.head_sha, state.ci_status, state.reasons) == (HEAD_SHA, expected_ci, reasons)
    assert state.ready is bool(reasons)
    assert state.failing_checks == (("tests",) if reasons else ())


def test_ci_status_reads_every_page_of_checks_of_the_current_head(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.page_size = 2
    checks = [check_run("a"), check_run("b"), check_run("c"), check_run("d", "FAILURE")]
    github.add_pull_request(PR, checks={HEAD_SHA: checks})

    [state] = _evaluate()

    assert (state.ci_status, state.failing_checks, state.ready) == ("failing", ("d",), True)


def test_required_checks_are_read_once_per_base_branch(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request("owner/repo#51")
    github.add_pull_request("owner/repo#52")
    github.add_pull_request("owner/repo#53", base_ref="release/1.x")

    states = _evaluate("owner/repo#51", "owner/repo#52", "owner/repo#53")

    assert [state.ci_status for state in states] == ["passing"] * 3
    assert [path for path in github.operations if "/rules/" in path] == [
        "repos/owner/repo/rules/branches/main?per_page=100",
        "repos/owner/repo/rules/branches/release%2F1.x?per_page=100",
    ]


@pytest.mark.parametrize(
    ("answers", "fields", "mergeability", "lookups"),
    [
        (["UNKNOWN", "CONFLICTING"], {}, "conflicting", 2),
        (["UNKNOWN", "UNKNOWN"], {}, "unknown", 2),
        (["MERGEABLE"], {}, "mergeable", 1),
        pytest.param(
            ["CONFLICTING"],
            {
                "review_decision": "APPROVED",
                "reviews": [review("reviewer", "APPROVED", created=AFTER_PUSH)],
            },
            "conflicting",
            1,
            id="approved-passing-ci",
        ),
        pytest.param(
            ["CONFLICTING"],
            {
                "review_decision": "APPROVED",
                "reviews": [review("reviewer", "APPROVED", created=AFTER_PUSH)],
                "checks": {HEAD_SHA: [check_run("tests", None, status="IN_PROGRESS")]},
            },
            "conflicting",
            1,
            id="approved-pending-ci",
        ),
    ],
)
def test_mergeability_classifies_conflicts_and_retries_unknown_answers(
    monkeypatch, answers, fields, mergeability, lookups
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(PR, mergeable=answers, **fields)

    [state] = _evaluate()

    assert state.mergeability == mergeability
    assert state.ready == (mergeability == "conflicting")
    assert state.reasons == (("fix_merge_conflicts",) if state.ready else ())
    assert github.pull_requests[PR]["lookups"] == lookups


def test_unknown_mergeability_does_not_hide_failed_ci(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(
        PR, mergeable=["UNKNOWN", "UNKNOWN"], checks={HEAD_SHA: [check_run("tests", "FAILURE")]}
    )

    [state] = _evaluate()

    assert (state.ready, state.reasons, state.mergeability) == (True, ("fix_ci",), "unknown")


def test_pull_requests_beyond_one_query_are_evaluated_like_the_first(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    refs = [f"owner/repo#{number}" for number in range(1, _PULL_REQUESTS_PER_QUERY + 2)]
    for ref in refs[:-1]:
        github.add_pull_request(ref)
    github.add_pull_request(
        refs[-1],
        mergeable=["UNKNOWN", "CONFLICTING"],
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )

    *first, last = _evaluate(*refs)

    assert [state.action for state in first] == ["awaiting_review"] * len(first)
    assert (last.item.number, last.reasons) == (len(refs), ("fix_merge_conflicts", "fix_ci"))
    assert github.operations.count("ReadyPullRequests") == 3


@pytest.mark.parametrize(
    ("fields", "kinds"),
    [
        ({"comments": [comment("reviewer", created=AFTER_PUSH)]}, []),
        pytest.param(
            {"comments": [comment("reviewer", created=BEFORE_PUSH)]}, [], id="old-reviewer-comment"
        ),
        pytest.param(
            {"comments": [comment("coverage-report[bot]", created=AFTER_PUSH)]},
            [],
            id="bot-comment",
        ),
        pytest.param(
            {"comments": [comment("testuser", created=AFTER_PUSH)]}, [], id="author-reply"
        ),
        pytest.param(
            {
                "reviews": [
                    review("reviewer", "DISMISSED", created=AFTER_PUSH, body="Please rework this.")
                ]
            },
            [],
            id="dismissed-verdict",
        ),
        (
            {
                "author": "other",
                "reviews": [review("other", "CHANGES_REQUESTED", created=AFTER_PUSH)],
            },
            ["changes_requested"],
        ),
        (
            {
                "reviews": [
                    review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH),
                    review("reviewer", "APPROVED", created="2026-03-03T00:00:00Z"),
                ]
            },
            [],
        ),
        ({"reviews": [review("reviewer", "COMMENTED", created=AFTER_PUSH, body="Feedback")]}, []),
        (
            {"reviews": [review("reviewer", "CHANGES_REQUESTED", created=BEFORE_PUSH)]},
            ["changes_requested"],
        ),
        (
            {
                "reviews": [
                    review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH, commit=OLD_HEAD_SHA)
                ]
            },
            ["changes_requested"],
        ),
        (
            {
                "reviews": [review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
                "review_requests": ["REVIEWER"],
            },
            [],
        ),
        (
            {
                "reviews": [review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
                "review_requests": ["another"],
            },
            ["changes_requested"],
        ),
        (
            {
                "reviews": [review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)],
                "review_requests": ["reviewer"],
                "threads": [thread(comment("reviewer", created=AFTER_PUSH))],
            },
            ["review_thread"],
        ),
        ({"threads": [thread(comment("reviewer", created=AFTER_PUSH), resolved=True)]}, []),
        (
            {
                "threads": [
                    thread(
                        comment("reviewer", created=BEFORE_PUSH),
                        comment("testuser", created=AFTER_PUSH),
                    )
                ]
            },
            ["review_thread"],
        ),
        pytest.param(
            {"threads": [thread(comment("renovate[bot]", created=BEFORE_PUSH), outdated=True)]},
            ["review_thread"],
            id="old-bot-thread",
        ),
        pytest.param(
            {"threads": [thread(comment("reviewer", created=AFTER_PUSH))]},
            ["review_thread"],
            id="new-reviewer-thread",
        ),
        pytest.param(
            {"reviews": [review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)]},
            ["changes_requested"],
            id="current-verdict",
        ),
        pytest.param(
            {"reviews": [review("testuser", "CHANGES_REQUESTED", created=AFTER_PUSH)]},
            ["changes_requested"],
            id="configured-user-verdict",
        ),
        pytest.param(
            {"reviews": [review("ci[bot]", "CHANGES_REQUESTED", created=AFTER_PUSH)]},
            ["changes_requested"],
            id="bot-verdict",
        ),
        pytest.param(
            {
                "reviews": [
                    review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)
                    | {"isMinimized": True}
                ]
            },
            ["changes_requested"],
            id="minimized-verdict",
        ),
    ],
)
def test_actionable_feedback(monkeypatch, fields, kinds) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(PR, **fields)
    [state] = _evaluate()
    assert [feedback.kind for feedback in state.feedback] == kinds
    assert state.reasons == (("address_review",) if kinds else ())
    assert state.ready is bool(kinds)


def test_review_feedback_takes_priority_over_failing_ci(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_pull_request(
        PR,
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
        threads=[thread(comment("reviewer", created=AFTER_PUSH))],
    )

    [state] = _evaluate()

    assert state.ready
    assert state.action == "address_review"
    assert state.reasons == ("address_review", "fix_ci")


@pytest.mark.parametrize(
    ("fields", "writable"),
    [
        ({}, True),
        ({"head_permission": "READ"}, False),
        ({"head_permission": "READ", "maintainer_can_modify": True}, True),
        (
            {"head_permission": "READ", "maintainer_can_modify": True, "base_permission": "READ"},
            False,
        ),
        ({"head_permission": None}, False),
        ({"head_ref": None}, False),
        ({"head_ref": {"refUpdateRule": {"viewerCanPush": False}}}, False),
        ({"head_ref": {"refUpdateRule": {"viewerCanPush": True}}}, True),
    ],
)
def test_only_a_pull_request_the_server_can_push_to_is_ready(monkeypatch, fields, writable) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(PR, checks={HEAD_SHA: [check_run("tests", "FAILURE")]}, **fields)

    [state] = _evaluate()

    assert (state.head_writable, state.ready) == (writable, writable)


@pytest.mark.parametrize(
    ("fields", "required", "action"),
    [
        ({}, [], "awaiting_review"),
        ({"review_decision": "APPROVED"}, [], "awaiting_merge"),
        ({"checks": {HEAD_SHA: [check_run("tests", None, status="QUEUED")]}}, [], "awaiting_ci"),
        ({}, ["build"], "awaiting_ci"),
        ({"state": "MERGED"}, [], "merged"),
        ({"state": "CLOSED", "checks": {HEAD_SHA: [check_run("t", "FAILURE")]}}, [], "closed"),
    ],
)
def test_a_pull_request_without_work_reports_what_it_waits_for(
    monkeypatch, fields, required, action
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(PR, **fields)
    github.ruleset_checks[("owner/repo", "main")] = required

    [state] = _evaluate()

    assert (state.action, state.ready) == (action, False)


def test_pull_request_identity_matches_the_dashboard_item(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    github.add_issue("other/lib#7")
    github.add_pull_request(PR, closes=("other/lib#7", "owner/repo#42"))
    github.add_pull_request("owner/repo#52", author="someone-else")

    mine, theirs = _evaluate(PR, "owner/repo#52")

    assert (mine.item.kind, mine.item.closing_issue_numbers) == (WorkItemKind.AUTHORED_PR, (42,))
    assert [(issue.repo, issue.number) for issue in mine.linked_issues] == [
        ("other/lib", 7),
        ("owner/repo", 42),
    ]
    assert (mine.head_sha, mine.base_ref, mine.base_head_sha) == (HEAD_SHA, "main", "base1")
    assert theirs.item.kind == WorkItemKind.TRACKED_PR


def test_repository_scope_reads_every_page(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.page_size = 2
    github.owners["team"] = ["team/a", "team/b", "team/c"]
    for repo in github.owners["team"]:
        for number in (1, 2, 3):
            github.add_issue(f"{repo}#{number}")
    for number in (10, 11, 12):
        github.add_pull_request(
            f"team/b#{number}", checks={HEAD_SHA: [check_run("tests", "FAILURE")]}
        )

    ready = (
        GitHubClient()
        .find_ready_work(
            repositories=["team/*", "team/a"],
            github_username="testuser",
            todo_repository="testuser/todos",
        )
        .items
    )

    assert [(work.item.repo, work.item.number) for work in ready] == [
        *((repo, number) for repo in ("team/a", "team/b", "team/c") for number in (1, 2, 3)),
    ]


def test_review_feedback_changes_readiness_for_the_same_pull_request(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    pr = github.add_pull_request(PR, closes=("owner/repo#1",))
    client = GitHubClient()

    def ready():
        return client.find_ready_work(
            repositories=["owner/repo"],
            github_username="testuser",
            todo_repository="testuser/todos",
        ).items

    assert ready() == []
    pr["threads"].append(thread(comment("reviewer", created=AFTER_PUSH)))
    [work] = ready()
    assert work.item.number == 1
    assert "address_review" in work.reasons
    pr["threads"][0]["isResolved"] = True
    assert ready() == []


def test_actionable_issues_are_ordered_by_pull_request_age(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", created="2026-01-01T00:00:00Z")
    github.add_issue("owner/repo#2", created="2026-01-02T00:00:00Z")
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        created="2026-02-02T00:00:00Z",
        mergeable="CONFLICTING",
    )
    github.add_pull_request(
        "owner/repo#52",
        closes=("owner/repo#2",),
        created="2026-02-01T00:00:00Z",
        mergeable="CONFLICTING",
    )

    ready = (
        GitHubClient()
        .find_ready_work(
            repositories=["owner/repo"],
            github_username="testuser",
            todo_repository="testuser/todos",
        )
        .items
    )

    assert [work.item.number for work in ready] == [2, 1]


def test_items_created_together_are_ordered_by_number(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#2")
    github.add_issue("owner/repo#1")

    ready = (
        GitHubClient()
        .find_ready_work(
            repositories=["owner/repo"],
            github_username="testuser",
            todo_repository="testuser/todos",
        )
        .items
    )

    assert [work.item.number for work in ready] == [1, 2]


def test_owner_repositories_without_open_work_are_never_queried(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.owners["team"] = ["team/a", "team/empty"]
    github.add_issue("team/a#1")
    github.add_issue("team/empty#1", state="CLOSED")

    ready = (
        GitHubClient()
        .find_ready_work(
            repositories=["team/*"], github_username="testuser", todo_repository="testuser/todos"
        )
        .items
    )

    assert [(work.item.repo, work.item.number) for work in ready] == [("team/a", 1)]
    assert github.operations == [
        "ReadyOwnerRepositories",
        "ReadyRepositoryIssues",
        "ReadyRepositoryPullRequests",
    ]


def test_only_a_missing_todo_repository_counts_as_empty(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.failures["ReadyRepositoryIssues"] = failure(
        "gh: Could not resolve to a Repository with the name 'testuser/todos'."
    )

    def ready(repo: str):
        return (
            GitHubClient()
            .find_ready_work(
                repositories=[repo], github_username="testuser", todo_repository="testuser/todos"
            )
            .items
        )

    assert ready("testuser/todos") == []
    with pytest.raises(RuntimeError, match="Could not resolve to a Repository"):
        ready("owner/missing")


def test_issue_scope_follows_sub_issues_across_repositories(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    failed_ci = {HEAD_SHA: [check_run("tests", "FAILURE")]}
    github.add_issue("owner/repo#1", state="CLOSED")
    github.add_issue("owner/repo#2", parent="owner/repo#1", state="CLOSED")
    github.add_issue("other/lib#3", parent="owner/repo#2")
    github.add_issue("other/lib#4", parent="other/lib#3")
    github.add_issue("owner/repo#5", parent="owner/repo#1")
    github.add_issue("owner/repo#6", parent="owner/repo#1", state="CLOSED")
    # Outside the tree, and preferred over #4 if the scope did not come first.
    github.add_issue("other/lib#1")
    github.add_pull_request("other/lib#9", closes=("other/lib#1", "other/lib#4"), checks=failed_ci)
    github.add_pull_request("owner/repo#10", closes=("owner/repo#6",), checks=failed_ci)

    ready = (
        GitHubClient()
        .find_ready_work(
            issue=("owner/repo", 1), github_username="testuser", todo_repository="testuser/todos"
        )
        .items
    )

    assert [(work.item.repo, work.item.number, work.action) for work in ready] == [
        ("other/lib", 4, "fix_ci"),
        ("owner/repo", 5, "implement"),
    ]


def _ready_issue_scope(repo: str, number: int):
    return (
        GitHubClient()
        .find_ready_work(
            issue=(repo, number), github_username="testuser", todo_repository="testuser/todos"
        )
        .items
    )


def test_issue_scope_follows_open_blockers_recursively(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2", blocked_by=("other/lib#3",))
    github.add_issue("other/lib#3")
    github.add_issue("other/lib#4", parent="other/lib#3")

    ready = _ready_issue_scope("owner/repo", 1)

    # The blocked issues stay back; the blocker's own sub-issue is the ready work.
    assert [format_work_item_id(work.item) for work in ready] == ["other/lib#ISSUE-4"]

    github.issues["other/lib#4"]["state"] = "CLOSED"
    assert [format_work_item_id(work.item) for work in _ready_issue_scope("owner/repo", 1)] == [
        "other/lib#ISSUE-3"
    ]

    github.issues["other/lib#3"]["state"] = "CLOSED"
    assert [format_work_item_id(work.item) for work in _ready_issue_scope("owner/repo", 1)] == [
        "other/lib#ISSUE-2"
    ]

    github.issues["other/lib#2"]["state"] = "CLOSED"
    assert [format_work_item_id(work.item) for work in _ready_issue_scope("owner/repo", 1)] == [
        "owner/repo#ISSUE-1"
    ]


def test_issue_scope_resolves_a_shared_blocker_once(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#9",))
    github.add_issue("owner/repo#2", parent="owner/repo#1", blocked_by=("other/lib#9",))
    github.add_issue("other/lib#9")

    ready = _ready_issue_scope("owner/repo", 1)

    assert [format_work_item_id(work.item) for work in ready] == ["other/lib#ISSUE-9"]
    # One tree query for the scope and one for the shared blocker, not one per reference.
    assert github.operations.count("ReadyIssueTree") == 2


def test_issue_scope_blocker_cycles_terminate(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("owner/repo#2",))
    github.add_issue("owner/repo#2", blocked_by=("owner/repo#1",))

    assert _ready_issue_scope("owner/repo", 1) == []


def test_issue_scope_reports_a_blocker_that_cannot_be_inspected(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")
    github.failures["IssueBlockers"] = failure("GraphQL: Resource not accessible by integration")

    with pytest.raises(
        BlockerLookupError, match="Could not identify blockers for owner/repo#1"
    ) as excinfo:
        _ready_issue_scope("owner/repo", 1)
    # The deferred error keeps the original type and chained cause for debugging.
    assert excinfo.value.__cause__ is not None


def test_issue_scope_keeps_other_ready_work_when_a_blocker_cannot_be_inspected(
    monkeypatch,
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")
    github.add_issue("owner/repo#3", parent="owner/repo#1")
    github.failures["IssueBlockers"] = failure("GraphQL: Resource not accessible by integration")

    ready = _ready_issue_scope("owner/repo", 1)

    assert [format_work_item_id(work.item) for work in ready] == ["owner/repo#ISSUE-3"]


def test_issue_scope_defers_an_oserror_from_a_blocker_lookup(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")
    github.add_issue("owner/repo#3", parent="owner/repo#1")

    def fail_with_oserror(self, repo, number):
        raise OSError("Too many open files")

    monkeypatch.setattr(GitHubClient, "open_issue_blockers", fail_with_oserror)

    # The OSError is deferred: other ready work in scope is still returned.
    ready = _ready_issue_scope("owner/repo", 1)
    assert [format_work_item_id(work.item) for work in ready] == ["owner/repo#ISSUE-3"]

    # With no other work in scope, the deferred error surfaces with its subject.
    github.issues["owner/repo#3"]["state"] = "CLOSED"
    with pytest.raises(RuntimeError, match="Could not inspect owner/repo#1: Too many open files"):
        _ready_issue_scope("owner/repo", 1)


def test_issue_scope_keeps_other_ready_work_when_a_blockers_pull_request_cannot_be_inspected(
    monkeypatch,
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")
    github.add_pull_request("other/lib#9", closes=("other/lib#2",))
    github.add_issue("owner/repo#5", parent="owner/repo#1")
    github.failures["ReadyPullRequests"] = failure(
        "GraphQL: Resource not accessible by integration"
    )

    ready = _ready_issue_scope("owner/repo", 1)

    assert [format_work_item_id(work.item) for work in ready] == ["owner/repo#ISSUE-5"]


def test_issue_scope_reports_a_blockers_pull_request_that_cannot_be_inspected(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")
    github.add_pull_request("other/lib#9", closes=("other/lib#2",))
    github.failures["ReadyPullRequests"] = failure(
        "GraphQL: Resource not accessible by integration"
    )

    with pytest.raises(RuntimeError, match="Failed to look up other/lib#9 via gh"):
        _ready_issue_scope("owner/repo", 1)


def test_issue_scope_defers_an_oserror_from_a_blockers_pull_request_lookup(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")
    github.add_pull_request("other/lib#9", closes=("other/lib#2",))
    github.add_issue("owner/repo#5", parent="owner/repo#1")

    def fail_with_oserror(self, refs, **kwargs):
        if refs:
            raise OSError("Too many open files")
        return []

    monkeypatch.setattr(GitHubClient, "evaluate_pull_requests", fail_with_oserror)

    # The OSError is deferred: other ready work in scope is still returned.
    ready = _ready_issue_scope("owner/repo", 1)
    assert [format_work_item_id(work.item) for work in ready] == ["owner/repo#ISSUE-5"]

    # With no other work in scope, the deferred error surfaces with its subject.
    github.issues["owner/repo#5"]["state"] = "CLOSED"
    with pytest.raises(RuntimeError, match="Could not inspect other/lib#9: Too many open files"):
        _ready_issue_scope("owner/repo", 1)


def test_issue_scope_reuses_a_blockers_existing_pull_request_only_with_automerge(
    monkeypatch,
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("owner/repo#2",))
    github.add_issue("owner/repo#2")
    github.add_pull_request("owner/repo#9", closes=("owner/repo#2",), review_decision="APPROVED")

    def ready(automerge):
        return (
            GitHubClient()
            .find_ready_work(
                issue=("owner/repo", 1),
                github_username="testuser",
                todo_repository="testuser/todos",
                automerge=automerge,
            )
            .items
        )

    # With automerge the approved pull request needs no coding, only merging.
    assert [(format_work_item_id(work.item), work.action) for work in ready(True)] == [
        ("owner/repo#ISSUE-2", "awaiting_merge")
    ]
    # Without automerge it stays open for a human and the open PR does not unblock #1.
    assert ready(None) == []
    assert ready(False) == []


def test_issue_scope_does_not_resume_a_followed_blockers_pull_request_without_automerge(
    monkeypatch,
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("owner/repo#2",))
    github.add_issue("owner/repo#7", parent="owner/repo#1")
    github.add_issue("owner/repo#2")
    github.add_pull_request("owner/repo#9", closes=("owner/repo#2",))

    ready = _ready_issue_scope("owner/repo", 1)

    # The scope root's open sub-issue must not make the followed blocker's
    # waiting-stage pull request actionable without automerge.
    assert [format_work_item_id(work.item) for work in ready] == ["owner/repo#ISSUE-7"]


def test_issue_scope_names_the_blockers_when_no_work_can_proceed(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2", blocked_by=("other/lib#3",))
    github.add_issue("other/lib#3")
    github.add_pull_request("other/lib#5", closes=("other/lib#3",), author="someone-else")

    readiness = GitHubClient().find_ready_work(
        issue=("owner/repo", 1), github_username="testuser", todo_repository="testuser/todos"
    )

    assert readiness.items == []
    # Every blocked issue of the chain is named with its open blockers.
    assert readiness.blockers == (
        ("owner/repo#1", ("other/lib#2",)),
        ("other/lib#2", ("other/lib#3",)),
    )


def test_issue_scope_reports_no_blockers_when_work_is_ready(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")

    readiness = GitHubClient().find_ready_work(
        issue=("owner/repo", 1), github_username="testuser", todo_repository="testuser/todos"
    )

    assert [format_work_item_id(work.item) for work in readiness.items] == ["other/lib#ISSUE-2"]
    assert readiness.blockers == ()


def _close_blocker_mid_pass(monkeypatch, github, blocker: str):
    """Close a blocker between the tree query and the blocker lookup of a pass."""
    lookup = GitHubClient.open_issue_blockers

    def close_then_lookup(self, repo, number):
        github.issues[blocker]["state"] = "CLOSED"
        return lookup(self, repo, number)

    monkeypatch.setattr(GitHubClient, "open_issue_blockers", close_then_lookup)


def test_issue_scope_treats_a_blocker_that_closed_mid_pass_as_resolved(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")
    _close_blocker_mid_pass(monkeypatch, github, "other/lib#2")

    readiness = GitHubClient().find_ready_work(
        issue=("owner/repo", 1), github_username="testuser", todo_repository="testuser/todos"
    )

    # The closed blocker counts as resolved, so the scope issue is ready this pass.
    assert [format_work_item_id(work.item) for work in readiness.items] == ["owner/repo#ISSUE-1"]
    assert readiness.blockers == ()


def test_issue_scope_reports_no_empty_blockers_when_a_blocker_closed_mid_pass(
    monkeypatch,
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1", blocked_by=("other/lib#2",))
    github.add_issue("other/lib#2")
    # Another author's open pull request keeps the issue from being ready.
    github.add_pull_request("owner/repo#9", closes=("owner/repo#1",), author="someone-else")
    _close_blocker_mid_pass(monkeypatch, github, "other/lib#2")

    readiness = GitHubClient().find_ready_work(
        issue=("owner/repo", 1), github_username="testuser", todo_repository="testuser/todos"
    )

    assert readiness.items == []
    # The resolved blocker is not reported as an empty "is blocked by" line.
    assert readiness.blockers == ()


def test_a_ready_pull_request_is_listed_once_for_eligible_issues_in_scope(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#100")
    github.add_issue("other/lib#1", parent="owner/repo#100")
    github.add_issue("owner/repo#42", parent="owner/repo#100")
    github.add_pull_request(
        PR, closes=("other/lib#1", "owner/repo#42"), checks={HEAD_SHA: [check_run("t", "FAILURE")]}
    )

    works = (
        GitHubClient()
        .find_ready_work(
            repositories=["owner/repo", "other/lib"],
            github_username="testuser",
            todo_repository="testuser/todos",
        )
        .items
    )

    assert [
        (work.item.repo, work.item.number, work.pull_request.item.number) for work in works
    ] == [("other/lib", 1, 51)]
    repository = (
        GitHubClient()
        .find_ready_work(
            repositories=["owner/repo"],
            github_username="testuser",
            todo_repository="testuser/todos",
        )
        .items
    )
    assert [(work.item.repo, work.item.number) for work in repository] == [("other/lib", 1)]

    scoped = (
        GitHubClient()
        .find_ready_work(
            issue=("owner/repo", 100), github_username="testuser", todo_repository="testuser/todos"
        )
        .items
    )
    assert [(work.item.repo, work.item.number) for work in scoped] == [("other/lib", 1)]
    leaf = (
        GitHubClient()
        .find_ready_work(
            issue=("owner/repo", 42), github_username="testuser", todo_repository="testuser/todos"
        )
        .items
    )
    assert [(work.item.repo, work.item.number) for work in leaf] == [("owner/repo", 42)]


def test_repository_scope_fetches_nested_subtrees_once(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#3", parent="other/lib#2")
    github.add_issue("other/lib#2", parent="owner/repo#1", state="CLOSED")
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#4", parent="owner/repo#3")

    ready = (
        GitHubClient()
        .find_ready_work(
            repositories=["owner/repo"],
            github_username="testuser",
            todo_repository="testuser/todos",
        )
        .items
    )

    assert [work.item.number for work in ready] == [4]
    assert github.operations.count("ReadyIssueTree") == 3


def test_issue_scope_of_a_parent_with_only_closed_sub_issues_is_ready(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1", state="CLOSED")

    ready = (
        GitHubClient()
        .find_ready_work(
            issue=("owner/repo", 1), github_username="testuser", todo_repository="testuser/todos"
        )
        .items
    )

    assert [work.item.number for work in ready] == [1]


def test_a_partial_graphql_answer_fails_the_lookup(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(PR, closes=("owner/repo#1",))
    message = "Resource not accessible by integration"
    github.failures["ReadyPullRequests"] = failure(
        f"GraphQL: {message} (p0.pullRequest)",
        json.dumps({"data": {"p0": None}, "errors": [{"message": message, "path": ["p0"]}]}),
    )

    with pytest.raises(RuntimeError, match=message):
        GitHubClient().find_ready_work(
            repositories=["owner/repo"],
            github_username="testuser",
            todo_repository="testuser/todos",
        ).items


def test_a_malformed_github_answer_fails_the_lookup(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(PR, checks={HEAD_SHA: [{"__typename": "CheckRun", "name": "tests"}]})

    with pytest.raises(RuntimeError, match=f"Invalid gh payload for {PR}"):
        _evaluate()


def test_an_answer_github_cut_off_at_its_timeout_is_retried(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(PR, checks={HEAD_SHA: [check_run("tests", "FAILURE")]})
    # GitHub sends the headers, then drops the body when the query runs out of time.
    github.failures["ReadyPullRequests"] = failure("unexpected end of JSON input")
    answered = github.run

    def cut_off_once(command, *args, **kwargs):
        try:
            return answered(command, *args, **kwargs)
        finally:
            github.failures.clear()

    monkeypatch.setattr(subprocess, "run", cut_off_once)
    [state] = _evaluate()
    assert (state.ci_status, state.ready) == ("failing", True)

    github.failures["ReadyPullRequests"] = failure("unexpected end of JSON input")
    monkeypatch.setattr(subprocess, "run", answered)
    with pytest.raises(RuntimeError, match=f"Failed to look up {PR} via gh: unexpected end"):
        _evaluate()


def test_ready_returns_issues_with_actionable_authored_prs_and_completed_parents(
    monkeypatch,
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1", state="CLOSED")
    github.add_issue("other/lib#3", parent="owner/repo#2")
    github.add_issue("owner/repo#4")
    github.add_issue("owner/repo#5")
    github.add_issue("owner/repo#6")
    github.add_pull_request(
        PR, closes=("owner/repo#4",), checks={HEAD_SHA: [check_run("t", "FAILURE")]}
    )
    github.add_pull_request(
        "owner/repo#52",
        closes=("owner/repo#5",),
        author="someone-else",
        checks={HEAD_SHA: [check_run("t", "FAILURE")]},
    )
    github.add_pull_request("owner/repo#53", checks={HEAD_SHA: [check_run("t", "FAILURE")]})

    def ready():
        return (
            GitHubClient()
            .find_ready_work(
                repositories=["owner/repo"],
                github_username="testuser",
                todo_repository="testuser/todos",
            )
            .items
        )

    result = ready()
    assert [(w.item.number, w.action) for w in result] == [(4, "fix_ci"), (6, "implement")]
    assert result[0].pull_request.item.number == 51
    github.issues["other/lib#3"]["state"] = "CLOSED"
    assert [(w.item.number, w.action) for w in ready()] == [
        (4, "fix_ci"),
        (1, "implement"),
        (6, "implement"),
    ]


@pytest.mark.parametrize("blocker_state", ["OPEN", "CLOSED"])
def test_ready_issue_is_held_only_by_an_open_blocker(monkeypatch, blocker_state):
    github = install_fake_github(monkeypatch)
    github.add_issue("other/lib#1", state=blocker_state)
    github.add_issue("owner/repo#5", blocked_by=("other/lib#1",))

    ready = GitHubClient().find_ready_work(
        repositories=["owner/repo"], github_username="testuser", todo_repository="testuser/todos"
    )

    assert [format_work_item_id(work.item) for work in ready.items] == (
        ["owner/repo#ISSUE-5"] if blocker_state == "CLOSED" else []
    )


@pytest.mark.parametrize(
    "check",
    [check_run("tests"), check_run("tests", None, status="IN_PROGRESS")],
    ids=["awaiting-review", "awaiting-ci"],
)
def test_ready_excludes_the_issue_of_an_authored_pr_waiting_for_ci_or_review(monkeypatch, check):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    github.add_pull_request(PR, closes=("owner/repo#42",), checks={HEAD_SHA: [check]})

    ready = GitHubClient().find_ready_work(
        repositories=["owner/repo"], github_username="testuser", todo_repository="testuser/todos"
    )

    assert ready.items == []


@pytest.mark.parametrize(
    "author, permission, state, expected",
    [
        ("testuser", "READ", "OPEN", []),
        ("someone-else", "WRITE", "OPEN", ["owner/repo#ISSUE-43"]),
        ("testuser", "WRITE", "CLOSED", ["owner/repo#ISSUE-42"]),
        ("testuser", "WRITE", "MERGED", ["owner/repo#ISSUE-42"]),
    ],
)
def test_ready_issue_depends_on_the_linked_pr_ownership_permission_and_state(
    monkeypatch, author, permission, state, expected
):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    github.add_pull_request(
        PR,
        closes=("owner/repo#42",),
        author=author,
        head_permission=permission,
        state=state,
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    if author != "testuser":
        github.add_issue("owner/repo#43")

    ready = GitHubClient().find_ready_work(
        repositories=["owner/repo"], github_username="testuser", todo_repository="testuser/todos"
    )

    assert [format_work_item_id(work.item) for work in ready.items] == expected


def test_work_state_keeps_other_pull_requests_when_review_threads_are_truncated(monkeypatch):
    github = install_fake_github(monkeypatch)
    pr = github.add_pull_request(PR)
    pr["threads"] = [thread(resolved=False)] + [thread(resolved=True) for _ in range(100)]
    github.add_pull_request("owner/repo#52")
    truncated, complete = _evaluate(PR, "owner/repo#52")
    assert not truncated.review_threads_complete
    assert complete.review_threads_complete
    assert not truncated.reasons


def test_rerequested_changes_remain_outstanding_without_actionable_feedback(monkeypatch):
    github = install_fake_github(monkeypatch)
    pr = github.add_pull_request(PR)
    pr["reviews"] = [review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)]
    pr["review_requests"] = ["reviewer"]
    state = _evaluate()[0]
    assert not state.reasons
    assert state.changes_requested


def test_client_owns_work_state_github_access(monkeypatch):
    from gh_work_state_fake import FakeGitHub
    from workdash.github_client import GitHubClient

    fake = FakeGitHub(subprocess.run)
    fake.page_size = 1
    fake.add_issue("owner/repo#42")
    fake.add_pull_request(
        PR,
        closes=("owner/repo#42",),
        mergeable="CONFLICTING",
        checks={HEAD_SHA: [check_run("build"), check_run("test", "FAILURE")]},
    )
    calls = []

    class Client(GitHubClient):
        def _graphql(self, query, subject):
            calls.append(subject)
            return json.loads(fake.run(["gh", "api", "graphql", "-f", f"query={query}"]).stdout)[
                "data"
            ]

        def _required_checks(self, repo, branch):
            calls.append((repo, branch))
            return frozenset()

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected gh"))
    client = Client()
    [work] = client.find_ready_work(
        issue=("owner/repo", 42), github_username="testuser", todo_repository="testuser/todos"
    ).items
    assert work.reasons == ("fix_merge_conflicts", "fix_ci")
    assert work.pull_request.failing_checks == ("test",)
    assert f"owner/repo@{HEAD_SHA}" in calls
    assert (
        client.work_pull_request(
            work.item, github_username="testuser", todo_repository="testuser/todos"
        ).item.number
        == 51
    )
    assert client.pull_request_states([("owner/repo", 51)]) == {("owner/repo", 51): ("OPEN", None)}
    assert ("owner/repo", "main") in calls


def test_incomplete_opinions_and_unpublished_thread_cannot_be_verified(monkeypatch):
    github = install_fake_github(monkeypatch)
    pr = github.add_pull_request(PR)
    pr["reviews"] = [review(f"reviewer{i}", "APPROVED", created=AFTER_PUSH) for i in range(101)]
    state = _evaluate()[0]
    assert not state.review_threads_complete
    pr["reviews"] = []
    pr["threads"] = [
        thread(*[comment("author", created=AFTER_PUSH) | {"publishedAt": None} for _ in range(10)])
    ]
    state = _evaluate()[0]
    assert not state.reasons
    assert not state.review_threads_complete


def test_opinion_query_requests_pagination_metadata():
    from workdash.github_client import _PULL_REQUEST_FRAGMENT

    selection = _PULL_REQUEST_FRAGMENT.split("latestOpinionatedReviews")[1].split("reviews(last")[0]
    assert "hasNextPage" in selection


def _epic_with_pull_request(monkeypatch, **pr_fields) -> list:
    """The "Why Workdash" shape: an epic, a child issue with an open PR, a blocked grandchild."""
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#285")
    github.add_issue("owner/repo#330", parent="owner/repo#285")
    github.add_issue("owner/repo#293", parent="owner/repo#330", blocked_by=("owner/repo#330",))
    github.add_pull_request("owner/repo#339", closes=("owner/repo#330",), **pr_fields)
    return (
        GitHubClient()
        .find_ready_work(
            issue=("owner/repo", 285), github_username="testuser", todo_repository="testuser/todos"
        )
        .items
    )


def test_epic_scope_resumes_a_descendant_pr_with_unresolved_review_threads(monkeypatch) -> None:
    ready = _epic_with_pull_request(
        monkeypatch, threads=[thread(comment("reviewer", created=AFTER_PUSH))]
    )

    assert [(work.item.number, work.action, work.pull_request.item.number) for work in ready] == [
        (330, "address_review", 339)
    ]


def test_epic_scope_resumes_a_clean_unapproved_descendant_pr_at_review(monkeypatch) -> None:
    ready = _epic_with_pull_request(monkeypatch)

    assert [(work.item.number, work.action, work.pull_request.item.number) for work in ready] == [
        (330, "review", 339)
    ]


def test_epic_scope_resumes_an_approved_mergeable_descendant_pr_at_awaiting_merge(
    monkeypatch,
) -> None:
    ready = _epic_with_pull_request(monkeypatch, review_decision="APPROVED")

    assert [(work.item.number, work.action, work.pull_request.item.number) for work in ready] == [
        (330, "awaiting_merge", 339)
    ]


def test_epic_scope_ignores_a_descendant_pr_that_needs_nothing_from_the_user(monkeypatch) -> None:
    ready = _epic_with_pull_request(monkeypatch, author="someone-else")

    assert ready == []


@pytest.mark.parametrize(
    ("checks", "automerge", "expected"),
    [
        ({HEAD_SHA: [check_run("tests", "FAILURE")]}, False, [(330, "fix_ci"), (293, "implement")]),
        ({}, False, [(293, "implement")]),
        ({}, True, [(330, "review"), (293, "implement")]),
    ],
)
def test_repository_scope_resumes_parent_pr_without_starting_parent_issue(
    monkeypatch, checks, automerge, expected
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#285")
    github.add_issue("owner/repo#330", parent="owner/repo#285")
    github.add_issue("owner/repo#293", parent="owner/repo#330")
    github.add_pull_request("owner/repo#339", closes=("owner/repo#330",), checks=checks)
    client = GitHubClient()

    for scope in ({"repositories": ["owner/repo"]}, {"issue": ("owner/repo", 285)}):
        ready = client.find_ready_work(
            **scope,
            github_username="testuser",
            todo_repository="testuser/todos",
            automerge=automerge,
        )
        assert [(work.item.number, work.action) for work in ready.items] == expected


def test_repository_ready_defers_parent_pr_until_open_descendant_closes(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1")
    github.add_pull_request(
        PR, closes=("owner/repo#1",), checks={HEAD_SHA: [check_run("t", "FAILURE")]}
    )
    client = GitHubClient()

    def ready():
        return client.find_ready_work(
            repositories=["owner/repo"],
            github_username="testuser",
            todo_repository="testuser/todos",
        ).items

    assert [(work.item.number, work.action) for work in ready()] == [(2, "implement")]
    github.issues["owner/repo#2"]["state"] = "CLOSED"
    assert [(work.item.number, work.action) for work in ready()] == [(1, "fix_ci")]


def test_readiness_keeps_scope_issue_with_eligible_descendants(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1")
    client = GitHubClient()

    scoped = client.find_ready_work(
        issue=("owner/repo", 1), github_username="testuser", todo_repository="testuser/todos"
    )
    assert scoped.scope_issue.item.number == 1
    assert scoped.scope_issue.has_open_descendants
    assert [work.item.number for work in scoped.items] == [2]
    repository = client.find_ready_work(
        repositories=["owner/repo"], github_username="testuser", todo_repository="testuser/todos"
    )
    assert repository.scope_issue is None
    assert [work.item.number for work in repository.items] == [2]


def test_transient_branch_rules_error_does_not_use_observed_checks(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_pull_request(PR, checks={HEAD_SHA: [check_run("tests")]})
    github.add_pull_request("other/repo#52", checks={HEAD_SHA: [check_run("lint", "FAILURE")]})
    original = github._rest

    def unavailable(command, path):
        if "repos/owner/repo/rules/" in path:
            raise failure("gh: upstream unavailable (HTTP 503)")
        return original(command, path)

    monkeypatch.setattr(github, "_rest", unavailable)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)
    states = _evaluate(PR, "other/repo#52")
    states = {(state.item.repo, state.item.number): state for state in states}
    assert states[("owner/repo", 51)].ci_status == "unknown"
    assert states[("owner/repo", 51)].observed_ci_status is None
    assert states[("other/repo", 52)].ci_status == "failing"


@pytest.mark.parametrize(
    ("older", "latest", "expected"),
    [
        (check_run("build", started=PUSHED_AT), check_run("build", "FAILURE"), "failing"),
        (
            check_run("build", "FAILURE", started=PUSHED_AT),
            check_run("build", None, status="IN_PROGRESS"),
            "pending",
        ),
        (check_run("build", "FAILURE", started=PUSHED_AT), check_run("build"), "passing"),
    ],
)
def test_unreadable_rules_classify_latest_same_name_check(monkeypatch, older, latest, expected):
    github = install_fake_github(monkeypatch)
    for check, check_id, attempt in ((older, 101, 1), (latest, 102, 2)):
        check["databaseId"] = check_id
        check["checkSuite"]["workflowRun"].update(databaseId=123, runNumber=10, runAttempt=attempt)
    github.add_pull_request(PR, checks={HEAD_SHA: [older, latest]})
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"

    [state] = _evaluate()
    assert state.observed_ci_status == expected
    assert state.ci_status == (expected if expected != "passing" else "unknown")
    assert state.reasons == (("fix_ci",) if expected == "failing" else ())


@pytest.mark.parametrize("result", ["FAILURE", None])
def test_same_named_jobs_in_one_workflow_do_not_hide_failure(monkeypatch, result):
    github = install_fake_github(monkeypatch)
    failed = check_run(
        "build", result, status="COMPLETED" if result else "IN_PROGRESS", started=PUSHED_AT
    )
    passed = check_run("build")
    for number, check in enumerate((failed, passed), 1):
        check["databaseId"] = number
        check["checkSuite"]["workflowRun"].update(databaseId=123, runNumber=10, runAttempt=1)
    github.add_pull_request(PR, checks={HEAD_SHA: [failed, passed]})
    [state] = _evaluate()
    assert state.ci_status == ("failing" if result else "pending")
    assert state.failing_checks == (("build",) if result else ())


@pytest.mark.parametrize("unreadable", [False, True])
def test_real_workflow_rerun_replaces_failed_attempt(monkeypatch, unreadable):
    github = install_fake_github(monkeypatch)
    failed = check_run("build", "FAILURE", started=PUSHED_AT)
    passed = check_run("build")
    for check, check_id, attempt in ((failed, 101, 1), (passed, 102, 2)):
        check["databaseId"] = check_id
        check["checkSuite"]["workflowRun"].update(databaseId=123, runNumber=10, runAttempt=attempt)
    github.add_pull_request(PR, checks={HEAD_SHA: [failed, passed]})
    github.ruleset_checks[("owner/repo", "main")] = "unreadable" if unreadable else ["build"]

    [state] = _evaluate()
    assert state.ci_status == ("unknown" if unreadable else "passing")
    assert state.observed_ci_status == ("passing" if unreadable else None)
    assert state.failing_checks == ()


def test_ambiguous_same_named_rerun_does_not_hide_failure(monkeypatch):
    github = install_fake_github(monkeypatch)
    checks = [check_run("build", "FAILURE"), check_run("build"), check_run("build")]
    for check, check_id, attempt in zip(checks, (101, 102, 103), (1, 1, 2), strict=True):
        check["databaseId"] = check_id
        check["checkSuite"]["workflowRun"].update(databaseId=123, runNumber=10, runAttempt=attempt)
    github.add_pull_request(PR, checks={HEAD_SHA: checks})
    github.ruleset_checks[("owner/repo", "main")] = ["build"]

    [state] = _evaluate()
    assert state.ci_status == "failing"
    assert state.failing_checks == ("build",)


def test_successful_rerun_does_not_bypass_missing_required_check(monkeypatch):
    github = install_fake_github(monkeypatch)
    checks = [check_run("build", "FAILURE"), check_run("build")]
    for check, check_id, attempt in zip(checks, (101, 102), (1, 2), strict=True):
        check["databaseId"] = check_id
        check["checkSuite"]["workflowRun"].update(databaseId=123, runNumber=10, runAttempt=attempt)
    github.add_pull_request(PR, checks={HEAD_SHA: checks})
    github.ruleset_checks[("owner/repo", "main")] = ["build", "lint"]

    [state] = _evaluate()
    assert state.ci_status == "unknown"


@pytest.mark.parametrize("unreadable", [False, True])
@pytest.mark.parametrize("result", ["FAILURE", None])
def test_independent_workflow_execution_does_not_hide_checks(monkeypatch, unreadable, result):
    github = install_fake_github(monkeypatch)
    earlier = check_run(
        "build", result, status="COMPLETED" if result else "IN_PROGRESS", started=PUSHED_AT
    )
    passed = check_run("build")
    for check, check_id, run_id, run_number in ((earlier, 101, 123, 10), (passed, 102, 124, 11)):
        check["databaseId"] = check_id
        check["checkSuite"]["workflowRun"].update(
            databaseId=run_id, runNumber=run_number, runAttempt=1
        )
    github.add_pull_request(PR, checks={HEAD_SHA: [earlier, passed]})
    github.ruleset_checks[("owner/repo", "main")] = "unreadable" if unreadable else ["build"]

    [state] = _evaluate()
    expected = "failing" if result else "pending"
    assert state.ci_status == expected
    assert state.observed_ci_status == (expected if unreadable else None)
    assert state.failing_checks == (("build",) if result else ())


def test_later_execution_does_not_hide_ambiguous_jobs(monkeypatch):
    github = install_fake_github(monkeypatch)
    checks = [check_run("build", "FAILURE"), check_run("build"), check_run("build")]
    for check, check_id, run_id, run_number in zip(
        checks, (101, 102, 103), (123, 123, 124), (10, 10, 11), strict=True
    ):
        check["databaseId"] = check_id
        check["checkSuite"]["workflowRun"].update(
            databaseId=run_id, runNumber=run_number, runAttempt=1
        )
    github.add_pull_request(PR, checks={HEAD_SHA: checks})
    github.ruleset_checks[("owner/repo", "main")] = ["build"]

    [state] = _evaluate()
    assert state.ci_status == "failing"
    assert state.failing_checks == ("build",)


def test_ready_confirms_observed_checks_for_descendant_pr(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1")
    pr = github.add_pull_request(PR, closes=("owner/repo#2",))
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    client = GitHubClient()

    def action():
        return (
            client.find_ready_work(
                issue=("owner/repo", 1),
                github_username="testuser",
                todo_repository="testuser/todos",
            )
            .items[0]
            .action
        )

    assert action() == "awaiting_ci"
    now[0] += 30
    assert action() == "review"
    pr["checks"] = {HEAD_SHA: [check_run("tests", "FAILURE")]}
    assert action() == "fix_ci"
    pr["checks"] = {HEAD_SHA: [check_run("tests")]}
    assert action() == "awaiting_ci"
    now[0] += 30
    assert action() == "review"


@pytest.mark.parametrize("checks", [[], [check_run("tests")]], ids=["no-checks", "passing"])
def test_ready_waits_for_confirmation_after_unknown_mergeability(monkeypatch, checks):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1")
    pr = github.add_pull_request(PR, closes=("owner/repo#2",), checks={HEAD_SHA: checks})
    pr["mergeable"] = "UNKNOWN"
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    client = GitHubClient()

    def action():
        return (
            client.find_ready_work(
                issue=("owner/repo", 1),
                github_username="testuser",
                todo_repository="testuser/todos",
            )
            .items[0]
            .action
        )

    assert action() == "awaiting_ci"
    now[0] += 30
    assert action() == "awaiting_ci"
    pr["mergeable"] = "MERGEABLE"
    assert action() == "awaiting_ci"
    now[0] += 30
    assert action() == "review"
    pr["mergeable"] = "UNKNOWN"
    pr["checks"] = {HEAD_SHA: [check_run("tests", "FAILURE")]}
    assert action() == "fix_ci"


def test_ready_restarts_confirmation_after_interrupted_pr_lookup(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1")
    github.add_pull_request(PR, closes=("owner/repo#2",))
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    client = GitHubClient()

    def action():
        return (
            client.find_ready_work(
                issue=("owner/repo", 1),
                github_username="testuser",
                todo_repository="testuser/todos",
            )
            .items[0]
            .action
        )

    assert action() == "awaiting_ci"
    with monkeypatch.context() as patch:
        patch.setattr(
            client,
            "evaluate_pull_requests",
            MagicMock(side_effect=RuntimeError("GitHub unavailable")),
        )
        with pytest.raises(RuntimeError, match="GitHub unavailable"):
            action()
    now[0] += 30
    assert action() == "awaiting_ci"
    now[0] += 30
    assert action() == "review"


@pytest.mark.parametrize("change", ["head", "checks"])
def test_ready_restarts_confirmation_when_observation_changes(monkeypatch, change):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2", parent="owner/repo#1")
    pr = github.add_pull_request(PR, closes=("owner/repo#2",))
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    client = GitHubClient()

    def action():
        return (
            client.find_ready_work(
                issue=("owner/repo", 1),
                github_username="testuser",
                todo_repository="testuser/todos",
            )
            .items[0]
            .action
        )

    assert action() == "awaiting_ci"
    now[0] += 20
    if change == "head":
        pr["head"] = OLD_HEAD_SHA
        pr["checks"][OLD_HEAD_SHA] = [check_run("tests")]
    else:
        pr["checks"][HEAD_SHA].append(check_run("lint"))
    assert action() == "awaiting_ci"
    now[0] += 10
    assert action() == "awaiting_ci"
    now[0] += 20
    assert action() == "review"


def test_ready_confirms_each_pull_request_independently(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_issue("owner/repo#2")
    github.add_issue("owner/repo#3", parent="owner/repo#1")
    github.add_issue("owner/repo#4", parent="owner/repo#2")
    first = github.add_pull_request("owner/repo#51", closes=("owner/repo#3",))
    github.add_pull_request("owner/repo#52", closes=("owner/repo#4",))
    github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    now = [100.0]
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: now[0])
    client = GitHubClient()

    def action(number):
        return (
            client.find_ready_work(
                issue=("owner/repo", number),
                github_username="testuser",
                todo_repository="testuser/todos",
            )
            .items[0]
            .action
        )

    assert action(1) == "awaiting_ci"
    now[0] += 10
    assert action(2) == "awaiting_ci"
    now[0] += 20
    assert action(1) == "review"
    assert action(2) == "awaiting_ci"
    first["checks"][HEAD_SHA] = [check_run("tests", "FAILURE")]
    assert action(1) == "fix_ci"
    now[0] += 10
    assert action(2) == "review"
    first["checks"][HEAD_SHA] = [check_run("tests")]
    assert action(1) == "awaiting_ci"
    assert action(2) == "review"
    now[0] += 30
    assert action(1) == "review"


def test_autodispatch_ready_uses_first_linked_pr(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request("owner/repo#50", closes=("owner/repo#1",))
    github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    ready = GitHubClient().find_ready_work(
        issue=("owner/repo", 1),
        github_username="testuser",
        todo_repository="testuser/todos",
        automerge=False,
    )
    assert ready.items == []


@pytest.mark.parametrize("scope", ["issue", "repository"])
@pytest.mark.parametrize("automerge", [False, True])
def test_autodispatch_ready_ignores_later_pull_request_author(monkeypatch, scope, automerge):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    github.add_pull_request(
        "owner/repo#50",
        closes=("owner/repo#1",),
        checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
    )
    github.add_pull_request("owner/repo#51", closes=("owner/repo#1",), author="someone-else")
    ready = GitHubClient().find_ready_work(
        **({"issue": ("owner/repo", 1)} if scope == "issue" else {"repositories": ["owner/repo"]}),
        github_username="testuser",
        todo_repository="testuser/todos",
        automerge=automerge,
    )
    assert [work.pull_request.item.number for work in ready.items] == [50]
