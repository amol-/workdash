"""Shared data models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class WorkItemType(StrEnum):
    """GitHub object types shown in workdash."""

    ISSUE = "issue"
    PR = "pr"


class WorkItemKind(StrEnum):
    """Work categories shown in workdash."""

    AUTHORED_PR = "authored_pr"
    REVIEW_REQUESTED_PR = "review_requested_pr"
    ASSIGNED_ISSUE = "assigned_issue"
    TRACKED_PR = "tracked_pr"
    TRACKED_ISSUE = "tracked_issue"


# Items a coding session reviews instead of implementing.
REVIEW_KINDS = {WorkItemKind.REVIEW_REQUESTED_PR, WorkItemKind.TRACKED_PR}


@dataclass(slots=True)
class WorkItem:
    """Normalized dashboard row model."""

    kind: WorkItemKind
    item_type: WorkItemType
    repo: str
    number: int
    title: str
    created_at: datetime
    updated_at: datetime
    url: str
    analysis: str | None = None
    analyzed_at: datetime | None = None
    included: bool = False
    pinned: bool = False
    todo_target: str | None = None
    ci_state: str | None = None
    review_decision: str | None = None
    review_requested: bool = False
    has_unresolved_comments: bool = False
    closing_issue_numbers: tuple[int, ...] = ()
    linked_issues: tuple[tuple[str, int], ...] = ()
    has_sub_issues: bool = False
    sub_issue_total: int | None = None
    state: str = "OPEN"
    is_cross_repository: bool | None = None


_TYPE_LABELS = {
    WorkItemKind.ASSIGNED_ISSUE: "ISSUE",
    WorkItemKind.TRACKED_ISSUE: "ISSUE",
    WorkItemKind.AUTHORED_PR: "PR",
    WorkItemKind.REVIEW_REQUESTED_PR: "REVIEW",
    # A pull request nobody asked the user about is still waiting to be looked
    # at, which is different work from the user's own PRs and reviews.
    WorkItemKind.TRACKED_PR: "CHECK",
}


def format_type_label(item: WorkItem) -> str:
    """Return the type column label for ``item`` including the ``+`` include suffix."""

    base = _TYPE_LABELS[item.kind]
    return f"{base}+" if item.included else base


def pin_key(item: WorkItem) -> str:
    """Return the stored-pin identifier for ``item``."""

    return f"{item.item_type.value}:{item.repo}#{item.number}"


def worktree_item_number(item: WorkItem) -> int:
    """Return the item number naming a freshly created worktree for ``item``."""

    return accepted_worktree_numbers(item)[0]


def accepted_worktree_numbers(item: WorkItem) -> tuple[int, ...]:
    """Return every item number a worktree of ``item`` may be named after, most preferred first.

    A pull request the user authored is the implementation of every issue it
    closes in its own repository, so all of them share one checkout instead of
    splitting the same work across several worktrees; only a same-repository
    issue qualifies, because a worktree directory is named after the
    repository the checkout belongs to and an issue elsewhere would name a
    foreign checkout. The lowest-numbered one comes first so a freshly created
    worktree keeps a stable name regardless of the order GitHub reports
    closing issues in, but a checkout already opened under the pull request's
    own number, or under any other closing issue, keeps resolving to it too.
    """

    if item.kind is WorkItemKind.AUTHORED_PR and item.closing_issue_numbers:
        lowest = min(item.closing_issue_numbers)
        others = tuple(number for number in item.closing_issue_numbers if number != lowest)
        return (lowest, item.number, *others)
    return (item.number,)


# One-character CI symbols, keyed by the GraphQL status check rollup states.
_CI_SYMBOLS = {
    "SUCCESS": ("\u2713", "green"),
    "FAILURE": ("\u2717", "red"),
    "ERROR": ("\u2717", "red"),
    "PENDING": ("\u25cf", "yellow"),
    "EXPECTED": ("\u25cf", "yellow"),
}
# One-character review symbols, keyed by GitHub's review decision.
_REVIEW_SYMBOLS = {
    "APPROVED": ("\u2713", "green"),
    "CHANGES_REQUESTED": ("\u2717", "red"),
}
_REVIEW_PENDING_SYMBOL = ("?", "yellow")
_REVIEW_COMMENTED_SYMBOL = ("?", "dodger_blue1")
_BLANK_SYMBOL = (" ", None)


def ci_status_symbol(
    ci_state: str | None,
    review_decision: str | None,
    review_requested: bool,
    has_unresolved_comments: bool = False,
) -> tuple[tuple[str, str | None], tuple[str, str | None]]:
    """Return the ((ci_symbol, ci_color), (review_symbol, review_color)) pair for one item.

    The CI symbol reports the latest check result. The review symbol reports
    the review state independently: approved or changes-requested win over
    unresolved review comments, which win over a still-pending request, which
    in turn wins over no reviewer at all.
    """

    ci = _CI_SYMBOLS.get(ci_state or "", _BLANK_SYMBOL)
    if review_decision in _REVIEW_SYMBOLS:
        review = _REVIEW_SYMBOLS[review_decision]
    elif has_unresolved_comments:
        review = _REVIEW_COMMENTED_SYMBOL
    elif review_requested:
        review = _REVIEW_PENDING_SYMBOL
    else:
        review = _BLANK_SYMBOL
    return ci, review


def display_repo(item: WorkItem) -> str:
    """Return the repository column value for ``item``.

    A targeted todo is work on its target even though the issue itself lives
    in the todo repository, so the target is what the user should see.
    """

    return todo_target_repo(item.todo_target) or item.repo


def todo_target_repo(todo_target: str | None) -> str | None:
    """Return the repository the ``todo_target`` names.

    A todo records its target as a bare repository or as the remote it was
    cloned from, so a remote address is reduced to the repository it names.
    """

    if todo_target is not None and ":" in todo_target:
        from .git import GitHelper

        return GitHelper.repo_from_remote_url(todo_target)
    return todo_target
