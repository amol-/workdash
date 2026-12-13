from datetime import UTC, datetime

import pytest
from kajiki import TextTemplate

from gh_work_state_fake import HEAD_SHA, check_run, install_fake_github
from workdash.models import WorkItem, WorkItemKind, WorkItemType
from workdash.prompt_templates import render_prompt
from workdash.work_instruction import autostart_briefing, work_prompt_fields
from workdash.work_state import PullRequestWorkState, ReviewFeedback, WorkAction

NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _item(item_type: WorkItemType, number: int) -> WorkItem:
    return WorkItem(
        kind=WorkItemKind.AUTHORED_PR
        if item_type == WorkItemType.PR
        else WorkItemKind.ASSIGNED_ISSUE,
        item_type=item_type,
        repo="owner/repo",
        number=number,
        title="Work",
        created_at=NOW,
        updated_at=NOW,
        url=f"https://github.com/owner/repo/{'pull' if item_type == WorkItemType.PR else 'issues'}/{number}",
    )


def _state(
    *,
    state: str = "OPEN",
    mergeability: str = "mergeable",
    ci_status: str = "passing",
    failing_checks: tuple[str, ...] = (),
    feedback: tuple[ReviewFeedback, ...] = (),
    review_decision: str | None = None,
) -> PullRequestWorkState:
    return PullRequestWorkState(
        item=_item(WorkItemType.PR, 51),
        state=state,
        author="testuser",
        linked_issues=(),
        head_sha="c0ffee2",
        head_writable=True,
        base_ref="main",
        base_head_sha="base1",
        mergeability=mergeability,
        review_decision=review_decision,
        ci_status=ci_status,
        failing_checks=failing_checks,
        feedback=feedback,
    )


REVIEW = ReviewFeedback("review_thread", "reviewer", "https://github.com/review/1", NOW)


def _instruction(action: str, work: WorkItem | PullRequestWorkState) -> str:
    """The paragraphs the action block renders for the action and the work it reads."""

    text = render_prompt("action_block.txt", action=action, **work_prompt_fields(work))
    return " ".join(text.split())


def test_implement_is_a_self_contained_kickoff_without_the_autostart_policy() -> None:
    text = _instruction("implement", _item(WorkItemType.ISSUE, 7))

    assert "Continue the assigned issue https://github.com/owner/repo/issues/7." in text
    assert "use the repository's GitHub default branch as its base" in text
    assert "Fixes #NUMBER" in text
    assert "without a repository prefix" in text
    assert "Validate the pull request's latest head before reporting." in text
    assert "coordination workflows" not in text


@pytest.mark.parametrize(
    ("state", "phrases"),
    [
        (
            _state(ci_status="failing", failing_checks=("tests", "lint {x}")),
            [
                "pull request https://github.com/owner/repo/pull/51 at head c0ffee2",
                "failing checks: tests, lint {x}.",
            ],
        ),
        (
            _state(mergeability="conflicting"),
            ["cannot merge cleanly into main (base head base1) from its head c0ffee2"],
        ),
        (
            _state(feedback=(REVIEW,)),
            ["actionable review feedback: review thread by reviewer (https://github.com/review/1)"],
        ),
    ],
)
def test_pull_request_actions_carry_the_state_data(state, phrases) -> None:
    text = _instruction(state.action, state)

    for phrase in phrases:
        assert phrase in text
    assert "Also" not in text


def test_a_work_action_renders_and_reads_as_its_plain_value_in_a_prompt() -> None:
    state = _state(ci_status="failing", failing_checks=("tests",))

    text = _instruction(WorkAction.FIX_CI, state)

    # The template compares the enum member to the action's string value.
    assert text == _instruction("fix_ci", state)
    assert "has failing checks: tests." in text
    # A prompt renders the action as its value, not as the enum member's name.
    assert TextTemplate("${action}")({"action": WorkAction.FIX_CI}).render() == "fix_ci"


def test_several_reasons_are_all_included_with_the_most_urgent_first() -> None:
    state = _state(
        mergeability="conflicting",
        ci_status="failing",
        failing_checks=("tests",),
        feedback=(REVIEW,),
    )

    text = _instruction(state.action, state)

    assert state.action == "address_review"
    assert (
        text.index("has actionable review feedback")
        < text.index("Also resolve the confirmed merge conflicts into main (base head base1)")
        < text.index("Also investigate and fix these failing checks: tests.")
    )


def test_conflicts_with_failing_checks_put_the_conflicts_first() -> None:
    state = _state(mergeability="conflicting", ci_status="failing", failing_checks=("tests",))

    text = _instruction(state.action, state)

    assert text.index("cannot merge cleanly") < text.index("Also investigate and fix")


@pytest.mark.parametrize(
    ("state", "status"),
    [
        (
            _state(ci_status="pending"),
            "still without a final CI result (its current head's checks are still running)",
        ),
        (
            _state(ci_status="unknown"),
            "still without a final CI result (GitHub reports an unknown or unavailable CI status",
        ),
    ],
    ids=["pending", "unknown"],
)
def test_a_pull_request_waiting_for_ci_tells_the_agent_to_watch_and_repair_the_checks(
    state, status
) -> None:
    text = _instruction(state.action, state)

    assert f"at head c0ffee2 is {status}" in text
    assert "so wait for its checks to finish" in text
    assert (
        "If a required check fails on the current head, fix the failure, run the relevant tests, "
        "commit and push to this pull request's existing head branch, then verify the checks on "
        "the new head SHA." in text
    )
    assert (
        "If every required check passes, change nothing and report the pull request URL, its head "
        f"SHA, its CI status ({state.ci_status}) and its mergeability (mergeable)." in text
    )
    assert "Never create another pull request." in text
    # An absent or unavailable CI result is never described as passing.
    if state.ci_status == "unknown":
        assert "checks pass" not in text


def test_the_merge_conflict_instruction_integrates_safely_and_never_merges() -> None:
    state = _state(mergeability="conflicting")

    text = _instruction(state.action, state)

    assert "Do not create another pull request, merge the pull request into the base" in text
    assert "force-push any branch other than this pull request's branch" in text
    assert "Follow repository restrictions and prefer --force-with-lease" in text
    assert "check the CI of the NEW head SHA" in text
    assert "conflict-free against the current base" in text


@pytest.mark.parametrize(
    "work",
    [
        _item(WorkItemType.ISSUE, 7),
        _state(ci_status="failing", failing_checks=("tests",)),
        _state(mergeability="conflicting"),
        _state(feedback=(REVIEW,)),
    ],
)
def test_the_instruction_does_not_assume_when_the_session_started(work) -> None:
    action = "implement" if isinstance(work, WorkItem) else work.action

    text = _instruction(action, work).lower()

    for phrase in ("idle", "just started", "since you started"):
        assert phrase not in text


def test_autostart_tells_the_agent_to_watch_the_checks_of_a_pull_request(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request(
        "owner/repo#51", checks={HEAD_SHA: [check_run("tests", None, status="IN_PROGRESS")]}
    )

    _, work, action = autostart_briefing(
        _item(WorkItemType.PR, 51),
        github_username="testuser",
        todo_repository="testuser/todos",
    )
    briefing = _instruction(action, work)

    assert action == "awaiting_ci"
    assert "wait for its checks to finish" in briefing
    assert "If a required check fails on the current head, fix the failure" in briefing
    assert "If every required check passes, change nothing" in briefing


@pytest.mark.parametrize(
    ("pr_fields", "action"),
    [
        ({"state": "MERGED"}, "merged"),
        ({"state": "CLOSED"}, "closed"),
        ({"review_decision": "APPROVED"}, "awaiting_merge"),
        ({}, "awaiting_review"),
    ],
    ids=["merged", "closed", "awaiting-merge", "awaiting-review"],
)
def test_a_briefing_is_empty_for_a_pull_request_with_nothing_to_do(
    monkeypatch, pr_fields, action
) -> None:
    github = install_fake_github(monkeypatch)
    github.add_pull_request("owner/repo#51", **pr_fields)

    _, work, reported = autostart_briefing(
        _item(WorkItemType.PR, 51),
        github_username="testuser",
        todo_repository="testuser/todos",
    )

    assert (reported, work) == (action, None)


def test_a_briefing_does_not_redirect_an_issue_to_a_merged_pull_request(monkeypatch) -> None:
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#42")
    # GitHub reports a merged head as UNKNOWN mergeable, which is not worth asking about again.
    github.add_pull_request(
        "owner/repo#51", closes=("owner/repo#42",), state="MERGED", mergeable="UNKNOWN"
    )

    item, work, action = autostart_briefing(
        _item(WorkItemType.ISSUE, 42),
        github_username="testuser",
        todo_repository="testuser/todos",
    )
    text = _instruction(action, work)

    assert (item.item_type, item.number) == (WorkItemType.ISSUE, 42)
    assert "Continue the assigned issue https://github.com/owner/repo/issues/42." in text
    assert "--add-assignee" not in text
    assert github.pull_requests["owner/repo#51"]["lookups"] == 1


def test_implementation_instruction_proves_a_parent_goal_already_met_by_subissues(monkeypatch):
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#7")
    github.add_issue("owner/repo#8", parent="owner/repo#7", state="CLOSED")

    target, work, action = autostart_briefing(
        _item(WorkItemType.ISSUE, 7),
        github_username="testuser",
        todo_repository="testuser/todos",
    )
    text = _instruction(action, work)

    assert (target.number, action) == (7, "implement")
    assert "Continue the assigned issue https://github.com/owner/repo/issues/7." in text
    assert (
        "If sub-issues already fulfilled the issue goal, verify the described workflow and add a "
        "test proving it works instead of reimplementing it."
    ) in text


@pytest.mark.parametrize("pr_state", ["OPEN", "MERGED"])
def test_issue_pull_request_lookup_ignores_descendant_failures(monkeypatch, pr_state):
    from gh_work_state_fake import failure
    from workdash.github_client import GitHubClient

    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#7")
    github.add_issue("owner/repo#8", parent="owner/repo#7")
    github.add_issue("owner/repo#9", parent="owner/repo#8")
    github.add_pull_request("owner/repo#51", closes=("owner/repo#7",), state=pr_state)
    original = github._ReadyIssueTree

    def tree(query):
        if "issue(number: 8)" in query:
            raise failure("descendant unavailable")
        return original(query)

    monkeypatch.setattr(github, "_ReadyIssueTree", tree)
    state = GitHubClient().work_pull_request(
        _item(WorkItemType.ISSUE, 7), github_username="testuser", todo_repository="testuser/todos"
    )
    assert state is not None and state.item.number == 51


def test_issue_pull_request_lookup_reports_target_failure(monkeypatch):
    from gh_work_state_fake import failure
    from workdash.github_client import GitHubClient

    github = install_fake_github(monkeypatch)
    github.failures["ReadyIssueTree"] = failure("target unavailable")
    with pytest.raises(RuntimeError, match="owner/repo#7.*target unavailable"):
        GitHubClient().work_pull_request(
            _item(WorkItemType.ISSUE, 7),
            github_username="testuser",
            todo_repository="testuser/todos",
        )


def test_review_instructions_require_fix_or_explanation_and_resolution() -> None:
    text = _instruction("address_review", _state(feedback=(REVIEW,)))
    assert "Implement the valid changes" in text
    assert "reply in the relevant GitHub review thread" in text
    assert "fetch the pull request's `reviewThreads` IDs" in text
    assert "gh api graphql -f query='mutation { resolveReviewThread" in text
    assert 'threadId: "THREAD_ID"' in text
    assert "thread { id isResolved }" in text
    assert "gh pr review-thread" not in text
    assert "For EVERY thread you addressed" in text
    assert "a reply alone does not resolve a thread" in text
    assert "an unresolved thread keeps the pull request in address_review indefinitely" in text
    assert "full body of each changes-requested review" in text
    assert (
        "request re-review from each reviewer whose changes-requested review you addressed" in text
    )
    assert '422 "Review cannot be requested from pull request author"' in text
    assert "do not retry it in a loop; report it once as the blocker and stop" in text


def test_autonomous_implementation_distinguishes_todos_from_ordinary_issues() -> None:
    from workdash.work_instruction import render_autonomous_work_instruction

    text = render_autonomous_work_instruction("implement", _item(WorkItemType.ISSUE, 42))
    assert text.startswith("AUTOSTART: ACT, PUBLISH AND VERIFY")
    assert "Fixes #NUMBER" in text
    assert "Fixes OWNER/REPO#NUMBER" not in text
    assert "never disclose or reference the todo in the pull request" in text
