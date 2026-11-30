"""What a coding agent is told to do for GitHub work, from its current GitHub state."""

from __future__ import annotations

from typing import Any

from .github_client import GitHubClient
from .models import REVIEW_KINDS, WorkItem, WorkItemType
from .prompt_templates import render_prompt
from .work_state import PullRequestWorkState, WorkAction

# Pull requests whose next step belongs to Automerge or to a human, with what each one
# waits for. Autostart launches no agent for them, and autodispatch skips them.
NOTHING_TO_DO = {
    WorkAction.MERGED: "is already merged.",
    WorkAction.CLOSED: "was closed without merging; there is nothing to do.",
    WorkAction.AWAITING_MERGE: (
        "is approved and waiting for a human to merge it; there is nothing to do."
    ),
    WorkAction.AWAITING_REVIEW: "is waiting for review; there is nothing to do.",
}
# A pull request without a final CI result still gets an agent that waits for the checks
# and repairs what fails: what each CI status means.
_CI = {
    "passing": "its current head's checks pass",
    "failing": "its current head's checks fail",
    "pending": "its current head's checks are still running",
    "no_checks": "GitHub reports no required or observed checks for its current head",
    "unknown": "GitHub reports an unknown or unavailable CI status for its current head, "
    "which is neither passing nor proof that no checks exist",
}


def autostart_briefing(
    item: WorkItem,
    *,
    github_username: str,
    todo_repository: str,
    github_client=None,
) -> tuple[WorkItem, WorkItem | PullRequestWorkState | None, WorkAction]:
    """Return the item an autostarted agent works on, the work its action reads, and that action.

    An issue that an open pull request already closes is worked on through that
    pull request, so its checkout is the one to use. Somebody else's pull request
    stays a review, which the review templates brief, and needs no GitHub lookup. A
    pull request in ``NOTHING_TO_DO`` leaves nothing to launch an agent for, so it
    has no work and no action paragraph.

    :param WorkItem item: The explicit coding target.
    """

    if item.kind in REVIEW_KINDS:
        return item, None, WorkAction.REVIEW

    github = github_client if github_client is not None else GitHubClient()
    state = github.work_pull_request(
        item, github_username=github_username, todo_repository=todo_repository
    )
    if item.item_type == WorkItemType.ISSUE:
        # Only an open pull request carries the issue's work on; a merged one has finished it.
        state = state if state is not None and state.state == "OPEN" else None
        if state is not None:
            item = state.item

    if state is None:
        return item, item, WorkAction.IMPLEMENT
    if state.action in NOTHING_TO_DO:
        return item, None, state.action
    return item, state, state.action


def work_prompt_fields(work: WorkItem | PullRequestWorkState) -> dict[str, Any]:
    """The values the action paragraphs read, from the work's current GitHub state.

    The paragraphs after the action's own one cover the pull request's other
    reasons, so they are flagged rather than rendered here.
    """

    if isinstance(work, WorkItem):
        return {"url": work.url, "also_fix_merge_conflicts": False, "also_fix_ci": False}
    also = work.reasons[1:]
    return {
        "url": work.item.url,
        "head_sha": work.head_sha,
        "status": f"still without a final CI result ({_CI[work.ci_status]})",
        "mergeability": work.mergeability,
        "base_ref": work.base_ref,
        "base_sha": work.base_head_sha or "unknown",
        "ci_status": work.ci_status,
        "failing_checks": ", ".join(work.failing_checks),
        "feedback": ", ".join(
            f"{feedback.kind.replace('_', ' ')} by {feedback.author} ({feedback.url})"
            for feedback in work.feedback
        ),
        "also_fix_merge_conflicts": WorkAction.FIX_MERGE_CONFLICTS in also,
        "also_fix_ci": WorkAction.FIX_CI in also,
    }


def render_autonomous_work_instruction(action: str, work: WorkItem | PullRequestWorkState) -> str:
    """Render actionable work with its autonomous publishing rules."""

    return render_prompt("nudge.txt", action=action, **work_prompt_fields(work)).strip()
