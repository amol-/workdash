"""GitHub work readiness and pull request classification."""

from __future__ import annotations

from collections.abc import Container
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .models import WorkItem, display_repo


class WorkAction(StrEnum):
    """The next step the work needs, which is the task an agent is briefed to carry out."""

    IMPLEMENT = "implement"
    REVIEW = "review"
    ADDRESS_REVIEW = "address_review"
    FIX_CI = "fix_ci"
    FIX_MERGE_CONFLICTS = "fix_merge_conflicts"
    AWAITING_CI = "awaiting_ci"
    AWAITING_REVIEW = "awaiting_review"
    AWAITING_MERGE = "awaiting_merge"
    MERGED = "merged"
    CLOSED = "closed"


CI_CONFIRMATION_INTERVAL = 30.0


def effective_ci_status(state: PullRequestWorkState) -> str:
    """Use observed checks only when branch rules are unavailable."""
    observed = getattr(state, "observed_ci_status", None)
    return observed if observed is not None else getattr(state, "ci_status", None)


class CIConfirmation:
    """Require the same observed checks on the same head across two polls."""

    def __init__(self) -> None:
        self._observation: tuple[tuple, float] | None = None

    def reset(self) -> None:
        self._observation = None

    def deadline(self, state: PullRequestWorkState, now: float, interval: float) -> float | None:
        fingerprint = (state.item.repo, state.item.number, state.head_sha, state.observed_checks)
        if self._observation is None or self._observation[0] != fingerprint:
            self._observation = (fingerprint, now)
        deadline = self._observation[1] + interval
        return deadline if now < deadline else None


@dataclass(frozen=True, slots=True)
class ReviewFeedback:
    """A review, review thread, or comment a pull request still has to address."""

    kind: str
    author: str
    url: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PullRequestWorkState:
    """What a pull request's current head needs, according to GitHub."""

    item: WorkItem
    state: str
    author: str | None
    linked_issues: tuple[WorkItem, ...]
    head_sha: str
    head_writable: bool
    base_ref: str
    base_head_sha: str | None
    mergeability: str
    review_decision: str | None
    ci_status: str
    failing_checks: tuple[str, ...]
    feedback: tuple[ReviewFeedback, ...]
    merged_at: datetime | None = None
    changes_requested: bool = False
    review_threads_complete: bool = True
    observed_ci_status: str | None = None
    observed_checks: tuple[str, ...] = ()
    no_checks_observed: bool = False

    @property
    def reasons(self) -> tuple[WorkAction, ...]:
        """The work the current head needs, most urgent first."""

        return tuple(
            reason
            for reason, applies in (
                (WorkAction.ADDRESS_REVIEW, bool(self.feedback)),
                (WorkAction.FIX_MERGE_CONFLICTS, self.mergeability == "conflicting"),
                (WorkAction.FIX_CI, self.ci_status == "failing"),
            )
            if applies
        )

    @property
    def action(self) -> WorkAction:
        """The next step: the most urgent reason, or what the pull request waits for."""

        if self.state != "OPEN":
            return WorkAction(self.state.lower())
        if self.reasons:
            return self.reasons[0]
        if self.ci_status in {"pending", "unknown"}:
            return WorkAction.AWAITING_CI
        if self.review_decision == "APPROVED":
            return WorkAction.AWAITING_MERGE
        return WorkAction.AWAITING_REVIEW

    @property
    def ready(self) -> bool:
        return self.state == "OPEN" and self.head_writable and bool(self.reasons)

    @property
    def resume_stage(self) -> WorkAction:
        """The stage a scoped session resumes this open pull request in."""
        stage = self.action
        return WorkAction.REVIEW if stage == WorkAction.AWAITING_REVIEW else stage


@dataclass(frozen=True, slots=True)
class IssueWorkState:
    """Whether an issue can be implemented now, according to GitHub."""

    item: WorkItem
    is_open: bool
    has_sub_issues: bool
    has_open_descendants: bool
    blocked: bool
    open_pull_requests: tuple[tuple[str, int], ...]
    merged_pull_requests: tuple[tuple[str, int], ...]

    @property
    def ready(self) -> bool:
        return (
            self.is_open
            and not self.has_open_descendants
            and not self.blocked
            and not self.open_pull_requests
        )


@dataclass(frozen=True, slots=True)
class ReadyWork:
    """An issue ready to be worked on, with its actionable pull request if any."""

    item: WorkItem
    pull_request: PullRequestWorkState | None = None

    @property
    def reasons(self) -> tuple[WorkAction, ...]:
        return self.pull_request.reasons if self.pull_request else (WorkAction.IMPLEMENT,)

    @property
    def action(self) -> WorkAction:
        if self.pull_request is not None:
            return self.pull_request.resume_stage
        return self.reasons[0]

    @property
    def claims(self) -> tuple[WorkItem, ...]:
        """The work items whose worktrees hold this work when an agent runs there."""

        if self.pull_request:
            return (self.item, self.pull_request.item, *self.pull_request.linked_issues)
        return (self.item,)


@dataclass(frozen=True, slots=True)
class ScopedReadyWork:
    """Ready candidates, the issue defining their scope, and what blocks an empty one.

    ``blockers`` pairs each blocked issue of the scope with its open blockers, and
    is filled only when an issue scope produced no ready work, so the caller can
    name what the scope is waiting on.
    """

    items: list[ReadyWork]
    scope_issue: IssueWorkState | None = None
    blockers: tuple[tuple[str, tuple[str, ...]], ...] = ()


def select_ready_work(
    issues: list[IssueWorkState],
    states: dict[tuple[str, int], PullRequestWorkState],
    github_username: str,
    include_shared_pr_issues: bool,
    *,
    resume_pr_stages: bool = False,
    automerge: bool | None = None,
    followed: Container[tuple[str, int]] = (),
) -> list[ReadyWork]:
    """Select and order actionable work from the resolved GitHub state.

    ``resume_pr_stages`` marks a parent scope with open descendants: its chain's
    open pull requests are actionable in any stage a session can continue,
    including review and awaiting merge. ``followed`` keys the issues reached by
    following open blockers rather than the scope tree; they are selected like
    repository scope entries, so a pull request only waiting for CI, review, or
    merge on them stays with a human unless ``automerge`` says otherwise.
    """

    ready = []
    for entry in issues:
        if not entry.is_open or entry.blocked:
            continue
        key = (entry.item.repo.lower(), entry.item.number)
        resumes = resume_pr_stages and key not in followed
        if automerge is None and entry.has_open_descendants and not resumes:
            continue
        linked = [states[(repo.lower(), number)] for repo, number in entry.open_pull_requests]
        state = select_actionable_pull_request(
            linked if automerge is None else linked[:1],
            github_username,
            all_stages=resumes if automerge is None else automerge,
        )
        if state:
            ready.append(ReadyWork(item=entry.item, pull_request=state))
        elif not linked and not entry.has_open_descendants:
            ready.append(ReadyWork(item=entry.item))
    ready = sorted(
        ready,
        key=lambda work: (
            work.pull_request is None,
            (work.pull_request.item if work.pull_request else work.item).created_at,
            display_repo(work.pull_request.item if work.pull_request else work.item).lower(),
            (work.pull_request.item if work.pull_request else work.item).number,
            work.item.repo.lower(),
            work.item.number,
        ),
    )
    if include_shared_pr_issues:
        return ready
    seen_pull_requests = set()
    unique = []
    for work in ready:
        if work.pull_request:
            key = (work.pull_request.item.repo.lower(), work.pull_request.item.number)
            if key in seen_pull_requests:
                continue
            seen_pull_requests.add(key)
        unique.append(work)
    return unique


def select_actionable_pull_request(
    linked: list[PullRequestWorkState], github_username: str, *, all_stages: bool = False
) -> PullRequestWorkState | None:
    """Choose the oldest actionable repair when the user authored all linked open PRs.

    With ``all_stages``, any open pull request whose head the user can push to is
    actionable: a session can resume it in review, awaiting CI, or awaiting merge,
    not only in a repair stage.
    """
    if not all(pr.author and pr.author.lower() == github_username.lower() for pr in linked):
        return None
    return min(
        (
            pr
            for pr in linked
            if pr.ready or (all_stages and pr.state == "OPEN" and pr.head_writable)
        ),
        key=lambda pr: (pr.item.created_at, pr.item.repo.lower(), pr.item.number),
        default=None,
    )


def parse_github_datetime(timestamp: str) -> datetime:
    """Parse a GitHub ISO-8601 timestamp into a timezone-aware datetime."""

    try:
        parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as error:
        raise RuntimeError(f"Invalid GitHub timestamp {timestamp!r}: {error}") from error
    if parsed_timestamp.tzinfo is None:
        raise RuntimeError(f"Invalid GitHub timestamp {timestamp!r}: timezone offset is required.")
    return parsed_timestamp


def _actionable_feedback(node: dict) -> tuple[ReviewFeedback, ...]:
    """Collect changes-requested verdicts and unresolved inline threads."""
    feedback: dict[str, ReviewFeedback] = {}
    requested = {
        reviewer["login"].lower()
        for request in node["reviewRequests"]["nodes"]
        if (reviewer := request["requestedReviewer"]) and reviewer.get("__typename") == "User"
    }
    for review in node["latestOpinionatedReviews"]["nodes"]:
        actor = review["author"] or {}
        login = actor.get("login") or ""
        if (
            review["state"] == "CHANGES_REQUESTED"
            and login
            and login.lower() not in requested
            and review["submittedAt"]
        ):
            feedback[review["url"]] = ReviewFeedback(
                "changes_requested",
                login,
                review["url"],
                parse_github_datetime(review["submittedAt"]),
            )
    for thread in node["reviewThreads"]["nodes"]:
        if thread["isResolved"]:
            continue
        for comment in reversed(thread["comments"]["nodes"]):
            if comment["publishedAt"]:
                login = (comment["author"] or {}).get("login") or "unknown"
                feedback[comment["url"]] = ReviewFeedback(
                    "review_thread",
                    login,
                    comment["url"],
                    parse_github_datetime(comment["publishedAt"]),
                )
                break
    return tuple(feedback.values())
