"""What a coding agent is told to do for GitHub work, from its current GitHub state."""

from __future__ import annotations

from .github_client import GitHubClient
from .models import REVIEW_KINDS, WorkItem, WorkItemType
from .prompt_templates import render_prompt
from .work_state import PullRequestWorkState

# Pull requests whose next step belongs to Automerge or to a human, with what each one
# waits for. Autostart launches no agent for them, and autodispatch skips them.
NOTHING_TO_DO = {
    "merged": "is already merged.",
    "closed": "was closed without merging; there is nothing to do.",
    "awaiting_merge": "is approved and waiting for a human to merge it; there is nothing to do.",
    "awaiting_review": "is waiting for review; there is nothing to do.",
}
# A pull request without a final CI result still gets an agent that waits for the checks
# and repairs what fails: what it waits for, and what each incomplete CI status means.
_AWAITING = {"awaiting_ci": "still without a final CI result"}
_CI = {
    "passing": "its current head's checks pass",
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
) -> tuple[WorkItem, str, str]:
    """Return the item an autostarted agent works on and the text closing its briefing.

    An issue that an open pull request already closes is worked on through that
    pull request, so its checkout is the one to use. Somebody else's pull request
    stays a review, and needs no GitHub lookup. A pull request in ``NOTHING_TO_DO``
    leaves nothing to launch an agent for, so it gets no text.

    :param WorkItem item: The explicit coding target.
    """

    if item.kind in REVIEW_KINDS:
        return item, render_prompt("autostart_review.txt"), "review"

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
        return item, render_autonomous_work_instruction("implement", item), "implement"
    if state.action in NOTHING_TO_DO:
        return item, "", state.action
    return item, render_autonomous_work_instruction(state.action, state), state.action


def render_autonomous_work_instruction(action: str, work: WorkItem | PullRequestWorkState) -> str:
    """Render actionable work with its autonomous publishing rules."""

    appendix = render_prompt("autostart_implement.txt")
    return f"{appendix}\n{render_work_instruction(action, work)}"


def render_work_instruction(action: str, work: WorkItem | PullRequestWorkState) -> str:
    """Render the instruction for a work action, independent of how the agent got it.

    :param str action: ``implement`` for an issue ``WorkItem``, otherwise the action
        of a pull request's work state, which also lists its other reasons as
        ``Also`` clauses.
    :param work: The issue to implement, or the pull request state to act on.
    """

    if action != ("implement" if isinstance(work, WorkItem) else work.action):
        raise ValueError(f"Action {action!r} does not match the work it is rendered for.")
    if action == "implement":
        return render_prompt("work_implement.txt", url=work.url).strip()
    fields = {
        "url": work.item.url,
        "head_sha": work.head_sha,
        "mergeability": work.mergeability,
        "base_ref": work.base_ref,
        "base_sha": work.base_head_sha or "unknown",
        "ci_status": work.ci_status,
        "failing_checks": ", ".join(work.failing_checks),
        "feedback": ", ".join(
            f"{feedback.kind.replace('_', ' ')} by {feedback.author} ({feedback.url})"
            for feedback in work.feedback
        ),
    }
    if action in _AWAITING:
        fields["status"] = f"{_AWAITING[action]} ({_CI[work.ci_status]})"
    template_name = "work_awaiting.txt" if action in _AWAITING else f"work_{action}.txt"
    also = (
        []
        if action in _AWAITING
        else [
            render_prompt(f"work_also_{reason}.txt", **fields).strip()
            for reason in work.reasons[1:]
        ]
    )
    return " ".join([render_prompt(template_name, **fields).strip(), *also])


def render_decompose_instruction(*, item_id: str, repo: str) -> str:
    """Render the briefing that teaches an autodispatched agent to decompose its issue.

    :param str item_id: The dispatched work item, prefilled into the ``workdash create``
        command for its sub-issues.
    :param str repo: The repository the sub-issues are created in.
    """

    return render_prompt("autodispatch_decompose.txt", item_id=item_id, repo=repo).strip()
