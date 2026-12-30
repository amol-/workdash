"""Every prompt Workdash can send an agent, frozen as exact golden text.

Each golden holds exactly what the production prompt builders return for fixed
inputs, so a single changed character fails here. Regenerate the goldens with
``WORKDASH_UPDATE_PROMPTS=1 pytest tests/test_prompts.py``.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime
from difflib import unified_diff
from pathlib import Path

import pytest

from workdash.analyzer import Analyzer
from workdash.control.session import format_work_item_id
from workdash.launcher import build_launch_agent_prompt
from workdash.models import REVIEW_KINDS, WorkItem, WorkItemKind, WorkItemType
from workdash.review import build_review_prompt
from workdash.work_instruction import autostart_briefing, render_autonomous_work_instruction
from workdash.work_state import PullRequestWorkState, ReviewFeedback

GOLDENS_DIR = Path(__file__).parent / "prompts"
FIXTURE_ROOT = Path("/tmp/wd-prompt-fixture")
WORKDIR = str(FIXTURE_ROOT)
CHECKOUT = str(FIXTURE_ROOT / "workdash")
MERGE_BASE = "4b8f0d1"
ANALYSIS_URL = "http://127.0.0.1:8765/analysis/workdash-workdash-57.md"
REVIEW_DOCUMENT = FIXTURE_ROOT / "workdash" / ".workdash" / "reviews" / "review-151.md"
REVIEW_CONTEXT_FILE = FIXTURE_ROOT / "workdash-review" / "github-context.txt"
REVIEW_PREVIOUS_OUTPUT = FIXTURE_ROOT / "workdash-review" / "previous-output.txt"
DIFF_PATH = str(FIXTURE_ROOT / "workdash" / "pr-57.diff")
TODO_REPOSITORY = "workdash/todos"

ISSUE = WorkItem(
    kind=WorkItemKind.ASSIGNED_ISSUE,
    item_type=WorkItemType.ISSUE,
    repo="workdash/workdash",
    number=42,
    title="Refresh keeps rows GitHub no longer returns",
    created_at=datetime(2026, 2, 24, 8, 0, tzinfo=UTC),
    updated_at=datetime(2026, 3, 1, 17, 45, tzinfo=UTC),
    url="https://github.com/workdash/workdash/issues/42",
)
AUTHORED_PR = WorkItem(
    kind=WorkItemKind.AUTHORED_PR,
    item_type=WorkItemType.PR,
    repo="workdash/workdash",
    number=57,
    title="Cluster review threads in the diff view",
    created_at=datetime(2026, 2, 27, 9, 15, tzinfo=UTC),
    updated_at=datetime(2026, 3, 1, 18, 20, tzinfo=UTC),
    url="https://github.com/workdash/workdash/pull/57",
)
REVIEW_PR = WorkItem(
    kind=WorkItemKind.REVIEW_REQUESTED_PR,
    item_type=WorkItemType.PR,
    repo="northwind/parcel",
    number=151,
    title="Cache parsed manifests between builds",
    created_at=datetime(2026, 2, 26, 11, 5, tzinfo=UTC),
    updated_at=datetime(2026, 3, 1, 12, 40, tzinfo=UTC),
    url="https://github.com/northwind/parcel/pull/151",
)
TODO = WorkItem(
    kind=WorkItemKind.ASSIGNED_ISSUE,
    item_type=WorkItemType.ISSUE,
    repo=TODO_REPOSITORY,
    number=7,
    title="Cluster review threads in the diff view",
    created_at=datetime(2026, 2, 25, 7, 30, tzinfo=UTC),
    updated_at=datetime(2026, 2, 25, 7, 30, tzinfo=UTC),
    url="https://github.com/workdash/todos/issues/7",
    todo_target="workdash/workdash",
)

ISSUE_CONTEXT = {
    "number": 42,
    "title": "Refresh keeps rows GitHub no longer returns",
    "body": (
        "After a refresh the dashboard keeps rows that GitHub no longer returns.\n\n"
        "1. Open the dashboard on a repository with one open issue.\n"
        "2. Close that issue on GitHub.\n"
        "3. Press `r` twice.\n\nThe closed issue stays in the list."
    ),
    "author": {"login": "octocat"},
    "assignees": [{"login": "octocat"}],
    "labels": [{"name": "bug"}, {"name": "tui"}],
    "url": "https://github.com/workdash/workdash/issues/42",
    "state": "OPEN",
    "createdAt": "2026-02-24T08:00:00Z",
    "updatedAt": "2026-03-01T17:45:00Z",
    "comments": [
        {
            "author": {"login": "octocat"},
            "body": "Still reproducible on main after the second refresh.",
            "createdAt": "2026-02-25T10:12:00Z",
            "isMinimized": False,
            "minimizedReason": None,
        },
        {
            "author": {"login": "maintainer"},
            "body": "The merge keeps rows keyed by item id, so a removed row survives it.",
            "createdAt": "2026-02-26T07:03:00Z",
            "isMinimized": False,
            "minimizedReason": None,
        },
        {
            "author": {"login": "growth-hacker"},
            "body": "Cheap followers at example.com.",
            "createdAt": "2026-02-26T09:00:00Z",
            "isMinimized": True,
            "minimizedReason": "spam",
        },
    ],
}

PR_CONTEXT = {
    "number": 57,
    "title": "Cluster review threads in the diff view",
    "body": (
        "Groups the review threads of one file under a single heading instead of\n"
        "repeating the file path for every thread.\n\nCloses #42."
    ),
    "author": {"login": "octocat"},
    "assignees": [{"login": "octocat"}],
    "labels": [{"name": "tui"}],
    "url": "https://github.com/workdash/workdash/pull/57",
    "state": "OPEN",
    "createdAt": "2026-02-27T09:15:00Z",
    "updatedAt": "2026-03-01T18:20:00Z",
    "isDraft": False,
    "reviewDecision": "CHANGES_REQUESTED",
    "additions": 148,
    "deletions": 32,
    "changedFiles": 6,
    "headRefName": "cluster-review-threads",
    "baseRefName": "main",
    "comments": [
        {
            "author": {"login": "octocat"},
            "body": "Pushed the grouping helper, the tests follow in the next commit.",
            "createdAt": "2026-02-28T08:31:00Z",
            "isMinimized": False,
            "minimizedReason": None,
        },
        {
            "author": {"login": "maintainer"},
            "body": "The grouping hides threads that span a rename.",
            "createdAt": "2026-03-01T16:00:00Z",
            "isMinimized": False,
            "minimizedReason": None,
        },
        {
            "author": {"login": "growth-hacker"},
            "body": "Free stickers at example.com.",
            "createdAt": "2026-03-01T17:00:00Z",
            "isMinimized": True,
            "minimizedReason": "spam",
        },
    ],
    "reviews": [
        {
            "author": {"login": "maintainer"},
            "body": "Grouping is right, but a renamed file loses its threads.",
            "state": "CHANGES_REQUESTED",
            "submittedAt": "2026-03-01T16:00:00Z",
        }
    ],
    "linkedIssues": [
        {
            "number": 42,
            "title": "Refresh keeps rows GitHub no longer returns",
            "body": "After a refresh the dashboard keeps rows GitHub no longer returns.",
            "author": {"login": "octocat"},
            "repository": "workdash/workdash",
            "comments": [
                {
                    "author": {"login": "maintainer"},
                    "body": "Both come from the same merge function.",
                    "createdAt": "2026-02-26T07:03:00Z",
                    "isMinimized": False,
                    "minimizedReason": None,
                }
            ],
        }
    ],
    "unresolvedReviewThreads": [
        {
            "path": "src/workdash/branchdiff.py",
            "line": 118,
            "comments": [
                {
                    "author": {"login": "octocat"},
                    "body": "A rename is not a new file, so the thread should stay with it.",
                    "createdAt": "2026-03-01T16:40:00Z",
                    "isMinimized": False,
                    "minimizedReason": None,
                }
            ],
        }
    ],
}

# fetch_analysis_context reads the item's own fields, without the discussion details
# that only a launch asks for.
ANALYSIS_PR_CONTEXT = {
    key: value
    for key, value in PR_CONTEXT.items()
    if key not in {"linkedIssues", "unresolvedReviewThreads"}
}

REVIEW_PR_CONTEXT = {
    "number": 151,
    "title": "Cache parsed manifests between builds",
    "body": "Parsing the manifest on every build costs a second on a cold cache.\nKeep it.",
    "author": {"login": "maintainer"},
    "assignees": [],
    "labels": [{"name": "performance"}],
    "url": "https://github.com/northwind/parcel/pull/151",
    "state": "OPEN",
    "createdAt": "2026-02-26T11:05:00Z",
    "updatedAt": "2026-03-01T12:40:00Z",
    "isDraft": False,
    "reviewDecision": None,
    "additions": 64,
    "deletions": 12,
    "changedFiles": 3,
    "headRefName": "cache-manifests",
    "baseRefName": "main",
    "comments": [
        {
            "author": {"login": "maintainer"},
            "body": "The cache key covers the manifest mtime and its format version.",
            "createdAt": "2026-02-27T09:20:00Z",
            "isMinimized": False,
            "minimizedReason": None,
        },
        {
            "author": {"login": "octocat"},
            "body": "Does a manifest edited in place keep its mtime on a network share?",
            "createdAt": "2026-02-28T14:02:00Z",
            "isMinimized": False,
            "minimizedReason": None,
        },
    ],
    "reviews": [],
    "linkedIssues": [],
    "unresolvedReviewThreads": [],
}

TODO_CONTEXT = {
    "number": 7,
    "title": "Cluster review threads in the diff view",
    "body": '```json\n{"workdash_todo_version": 1, "target": "workdash/workdash"}\n```\n',
    "author": {"login": "octocat"},
    "assignees": [{"login": "octocat"}],
    "labels": [{"name": "workdash-todo"}],
    "url": "https://github.com/workdash/todos/issues/7",
    "state": "OPEN",
    "createdAt": "2026-02-25T07:30:00Z",
    "updatedAt": "2026-02-25T07:30:00Z",
    "comments": [],
}

LAUNCH_CONTEXTS = {
    ISSUE.url: ISSUE_CONTEXT,
    AUTHORED_PR.url: PR_CONTEXT,
    REVIEW_PR.url: REVIEW_PR_CONTEXT,
    TODO.url: TODO_CONTEXT,
}

CHANGES_REQUESTED = ReviewFeedback(
    kind="changes_requested",
    author="maintainer",
    url="https://github.com/workdash/workdash/pull/57#pullrequestreview-9102",
    created_at=datetime(2026, 3, 1, 16, 0, tzinfo=UTC),
)
PR_STATE = PullRequestWorkState(
    item=AUTHORED_PR,
    state="OPEN",
    author="octocat",
    linked_issues=(ISSUE,),
    head_sha="7c2d9e4",
    head_writable=True,
    base_ref="main",
    base_head_sha="b31f806",
    mergeability="mergeable",
    review_decision=None,
    ci_status="passing",
    failing_checks=(),
    feedback=(),
)
ADDRESS_REVIEW_STATE = replace(PR_STATE, feedback=(CHANGES_REQUESTED,))
FIX_CI_STATE = replace(
    PR_STATE, ci_status="failing", failing_checks=("unit-tests (ubuntu-latest)", "lint")
)
FIX_CONFLICTS_STATE = replace(PR_STATE, mergeability="conflicting")
AWAITING_CI_STATE = replace(PR_STATE, ci_status="pending")
MULTI_REASON_STATE = replace(
    PR_STATE,
    feedback=(CHANGES_REQUESTED,),
    mergeability="conflicting",
    base_head_sha=None,
    ci_status="failing",
    failing_checks=("unit-tests (ubuntu-latest)", "lint"),
)


class StubGitHub:
    """Answers the pull request state lookup a briefing makes with one fixed answer."""

    def __init__(self, state: PullRequestWorkState | None = None) -> None:
        self._state = state

    def work_pull_request(self, item, *, github_username, todo_repository):
        return self._state


def launch(
    item: WorkItem,
    *,
    analysis_path: str | None = None,
    linked_pr_context=None,
    work_action: str | None = None,
) -> str:
    """The prompt a coding session starts with."""

    return build_launch_agent_prompt(
        item=item,
        github_context=LAUNCH_CONTEXTS[item.url],
        repo_path=CHECKOUT,
        workdir=WORKDIR,
        analysis_path=analysis_path,
        merge_base=MERGE_BASE,
        linked_pr_context=linked_pr_context,
        work_action=work_action,
    )


def autostart(
    item: WorkItem,
    state: PullRequestWorkState | None,
    *,
    analysis_path=None,
    decompose: bool = False,
    review_round: int = 0,
) -> str:
    """The prompt an autostarted session starts with, as ``Control.code`` builds it.

    :param bool decompose: Also brief the agent to split its issue into sub-issues,
        which only ``dispatch_once`` asks for. Only an issue that is being implemented
        can be split, so review, waiting and pull request briefings never carry it.
    :param int review_round: The implement-action dispatch count the server hands the
        prompt builder for this work item.
    """

    # The sub-issue parent and the todo note are resolved before the briefing can
    # switch an issue to the open pull request that already carries its work.
    item_id = format_work_item_id(item)
    analysis_item = (
        item if item.item_type == WorkItemType.ISSUE or item.kind in REVIEW_KINDS else None
    )
    item, work, action = autostart_briefing(
        item,
        github_username="octocat",
        todo_repository=TODO_REPOSITORY,
        github_client=StubGitHub(state),
    )
    return build_launch_agent_prompt(
        item=item,
        github_context=LAUNCH_CONTEXTS[item.url],
        repo_path=CHECKOUT,
        workdir=WORKDIR,
        analysis_path=analysis_path,
        merge_base=MERGE_BASE,
        work_action=action,
        work=work,
        todo=(
            analysis_item is not None
            and analysis_item.item_type == WorkItemType.ISSUE
            and (
                analysis_item.todo_target is not None
                or analysis_item.repo.lower() == TODO_REPOSITORY.lower()
            )
        ),
        decompose=decompose and item.item_type == WorkItemType.ISSUE and action == "implement",
        item_id=item_id,
        review_round=review_round,
    )


PROMPTS = {
    "launch_issue_interactive": lambda: launch(ISSUE),
    "launch_issue_interactive_analysis": lambda: launch(ISSUE, analysis_path=ANALYSIS_URL),
    "launch_issue_interactive_linked_pr": lambda: launch(ISSUE, linked_pr_context=PR_CONTEXT),
    "launch_authored_pr_interactive": lambda: launch(AUTHORED_PR),
    "launch_review_interactive": lambda: launch(REVIEW_PR),
    "autostart_implement_issue": lambda: autostart(ISSUE, None, decompose=True),
    "autostart_implement_issue_no_decompose": lambda: autostart(ISSUE, None),
    "autostart_implement_issue_analysis": lambda: autostart(
        ISSUE, None, analysis_path=ANALYSIS_URL, decompose=True
    ),
    "autostart_implement_issue_todo": lambda: autostart(TODO, None, decompose=True),
    "autostart_todo_with_open_pr": lambda: autostart(TODO, ADDRESS_REVIEW_STATE, decompose=True),
    "autostart_address_review_from_issue": lambda: autostart(
        ISSUE, ADDRESS_REVIEW_STATE, decompose=True
    ),
    "autostart_review_pr": lambda: autostart(REVIEW_PR, None),
    "autostart_address_review_pr": lambda: autostart(
        AUTHORED_PR, ADDRESS_REVIEW_STATE, decompose=True
    ),
    "autostart_address_review_pr_round3": lambda: autostart(
        AUTHORED_PR, ADDRESS_REVIEW_STATE, decompose=True, review_round=3
    ),
    "autostart_address_review_pr_round4": lambda: autostart(
        AUTHORED_PR, ADDRESS_REVIEW_STATE, decompose=True, review_round=4
    ),
    "autostart_address_review_pr_round5": lambda: autostart(
        AUTHORED_PR, ADDRESS_REVIEW_STATE, decompose=True, review_round=5
    ),
    "autostart_fix_ci_pr": lambda: autostart(AUTHORED_PR, FIX_CI_STATE, decompose=True),
    "autostart_fix_merge_conflicts_pr": lambda: autostart(
        AUTHORED_PR, FIX_CONFLICTS_STATE, decompose=True
    ),
    "autostart_awaiting_ci": lambda: autostart(AUTHORED_PR, AWAITING_CI_STATE),
    "nudge_implement": lambda: render_autonomous_work_instruction("implement", ISSUE),
    "nudge_address_review": lambda: render_autonomous_work_instruction(
        "address_review", ADDRESS_REVIEW_STATE
    ),
    "nudge_fix_ci": lambda: render_autonomous_work_instruction("fix_ci", FIX_CI_STATE),
    "nudge_fix_merge_conflicts": lambda: render_autonomous_work_instruction(
        "fix_merge_conflicts", FIX_CONFLICTS_STATE
    ),
    "nudge_multi_reason": lambda: render_autonomous_work_instruction(
        "address_review", MULTI_REASON_STATE
    ),
    "analyze_issue": lambda: Analyzer(github_client=StubGitHub())._build_agent_prompt(
        ISSUE, ISSUE_CONTEXT
    ),
    "analyze_pr": lambda: Analyzer(github_client=StubGitHub())._build_agent_prompt(
        AUTHORED_PR, ANALYSIS_PR_CONTEXT, diff_path=DIFF_PATH
    ),
    "review_pull_request": lambda: build_review_prompt(
        REVIEW_PR, REVIEW_DOCUMENT, context_file=REVIEW_CONTEXT_FILE
    ),
    "review_pull_request_round3": lambda: build_review_prompt(
        REVIEW_PR, REVIEW_DOCUMENT, context_file=REVIEW_CONTEXT_FILE, review_round=3
    ),
    "review_pull_request_retry": lambda: build_review_prompt(
        REVIEW_PR,
        REVIEW_DOCUMENT,
        context_file=REVIEW_CONTEXT_FILE,
        previous_output=REVIEW_PREVIOUS_OUTPUT,
    ),
}


def test_goldens_cover_every_prompt_exactly_once() -> None:
    assert {path.stem for path in GOLDENS_DIR.glob("*.txt")} == set(PROMPTS)


@pytest.mark.parametrize("name", sorted(PROMPTS))
def test_prompt_matches_golden(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(FIXTURE_ROOT))
    golden = GOLDENS_DIR / f"{name}.txt"
    text = PROMPTS[name]()
    if os.environ.get("WORKDASH_UPDATE_PROMPTS") == "1":
        golden.write_text(text, encoding="utf-8")
        return
    # Splitting on newlines alone keeps a missing final newline visible as a diff.
    expected = golden.read_text(encoding="utf-8").split("\n")
    actual = text.split("\n")
    if actual != expected:
        diff = unified_diff(
            expected,
            actual,
            fromfile=f"{golden} (golden)",
            tofile="prompt Workdash sends",
            n=2,
            lineterm="",
        )
        pytest.fail(
            "Prompt text drifted:\n"
            + "\n".join(diff)
            + "\n\nRegenerate with: WORKDASH_UPDATE_PROMPTS=1 pytest tests/test_prompts.py"
        )
