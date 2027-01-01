"""Server-owned sequences of supervised dispatches."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING

from . import launcher
from .github_client import MergeConflictError, MergeHeadChangedError
from .log_diagnostics import safe_error
from .repo_worktree import ReviewSnapshotChangedError
from .work_state import CIConfirmation, effective_ci_status, select_actionable_pull_request

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import Literal

    from .control.session import WorkdashSession
    from .models import WorkItem
    from .work_state import IssueWorkState, PullRequestWorkState

logger = logging.getLogger(__name__)

_AUTODISPATCH_POLL_SECONDS = 30.0
_QUEUE_TIMEOUT_SECONDS = 24 * 3600
_QUEUED_POLL_SCHEDULE = ((3600, 5 * 60), (4 * 3600, 10 * 60), (_QUEUE_TIMEOUT_SECONDS, 3600))


@dataclass(frozen=True)
class AutodispatchCompletion:
    """The terminal result of a finished or failed autodispatch worker."""

    session_id: str
    scope: str
    iteration: int
    error: str | None = None
    outcome: str | None = None


@dataclass(frozen=True)
class _ResumedPullRequestTarget:
    """The exact PR to work on and the issue that scopes the session."""

    issue: WorkItem
    pr: WorkItem
    explicit: bool


class _AutodispatchSession:
    """One independently running sequence of supervised dispatches."""

    class Status(StrEnum):
        RUNNING = "running"
        QUEUED = "queued"
        STOPPED = "stopped"
        FINISHED = "finished"
        FAILED = "failed"

    def __init__(
        self,
        owner: WorkdashSession,
        scope: str,
        group: str | None,
        agent: str | None,
        automerge: bool = False,
        *,
        selected_pr: WorkItem | None = None,
    ):
        self.owner, self.scope, self.group, self.agent = owner, scope, group, agent
        self.automerge = automerge
        self.selected_pr = selected_pr
        self.id = uuid.uuid4().hex
        self.started_at = datetime.now(UTC).isoformat()
        self.started = time.monotonic()
        self.iteration_started = self.started
        self.ended: float | None = None
        self.status = self.Status.RUNNING
        self.current_item: str | None = None
        # The issue whose pull request this session waits on for CI; unlike
        # current_item it stays visible while the session holds no pane.
        self.awaiting_item: str | None = None
        self.pane: tuple[str, str] | None = None
        self.selected_group: str | None = group
        self.stage = "checking"
        self.launch_reason: str | None = None
        self.iteration = 0
        self.error: str | None = None
        self.outcome: str | None = None
        self.queued_behind: str | None = None
        self._queued_since: float | None = None
        self.ci_confirmation = CIConfirmation()
        self.ci_no_checks_head = None
        self.initial_check = threading.Event()
        self.dismissed = False
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self.run, name=f"autodispatch-{self.id}", daemon=True)

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            blocked = self.pane and self.owner.autoclose.blocked(*self.pane)
            return {
                "id": self.id,
                "scope": self.scope,
                "group": self.group,
                "agent": self.agent,
                "automerge": self.automerge,
                "started_at": self.started_at,
                # Ended sessions report total duration rather than the last iteration.
                "elapsed_seconds": (
                    int(self.ended - self.started)
                    if self.ended is not None
                    else int(time.monotonic() - self.iteration_started)
                ),
                "current_item": self.current_item,
                "awaiting_item": self.awaiting_item,
                "pane_id": self.pane[1] if self.pane else None,
                "scope_is_current_item": bool(
                    self.current_item
                    and self.owner._scope_identity(self.scope)
                    == self.owner._scope_identity(self.current_item)
                ),
                "selected_group": self.selected_group,
                "stage": self.stage,
                "launch_reason": self.launch_reason,
                "iteration": self.iteration,
                "status": "blocked"
                if self.status == self.Status.RUNNING and blocked
                else str(self.status),
                "error": self.error
                or (self.owner.autoclose.blocked_reason(*self.pane) if blocked else None),
                "outcome": self.outcome,
                "queued_behind": self.queued_behind,
                "dismissed": self.dismissed,
                "initial_check_complete": self.initial_check.is_set(),
            }

    def stop(self, *, close_blocked: bool = False) -> None:
        with self.lock:
            if close_blocked and self.pane and self.owner.autoclose.blocked(*self.pane):
                self.owner.autoclose.stop_blocked(*self.pane)
            self.stop_event.set()
            self.initial_check.set()
            if self.status in {self.Status.RUNNING, self.Status.QUEUED}:
                self.status = self.Status.STOPPED
                self.ended = time.monotonic()
                self.owner.completed_autodispatch_item(self.current_item)

    def _in_flight_blocker(self, scope_issue: WorkItem | None) -> str | None:
        """Return the identifier of in-flight work blocking this scope, or None.

        In-flight work is an open descendant, or an open blocker of the scope or
        of an open descendant, being worked on by another active autodispatch
        session. An item blocked only by an open issue with no active work
        returns None, so the session finishes normally.
        """
        from .control.session import format_work_item_id, parse_item_target

        if scope_issue is None:
            return None
        active_items = {
            str(item)
            for entry in self.owner.autodispatch_sessions()
            if entry.get("status") in {"running", "blocked", "queued"}
            and str(entry["id"]) != self.id
            for item in (entry.get("current_item"), entry.get("awaiting_item"))
            if item
        }
        if not active_items:
            return None
        github = self.owner.backend.github_client
        tree = github.resolve_issue_scope(
            scope_issue.repo,
            scope_issue.number,
            todo_repository=self.owner.config.todo_repository,
        )
        for index, entry in enumerate(tree):
            if not entry.is_open:
                continue
            item_id = format_work_item_id(entry.item)
            if index and item_id in active_items:
                # An open descendant worked on by another session holds the scope's turn.
                return item_id
            if not entry.blocked:
                continue
            # An open blocker of the scope or of an open descendant, worked on by
            # another session, holds the scope's turn.
            for ref in github.open_issue_blockers(entry.item.repo, entry.item.number):
                parsed = parse_item_target(ref)
                if parsed is None:
                    continue
                repo, number, _, _ = parsed
                blocker_id = f"{repo}#ISSUE-{number}"
                if blocker_id in active_items:
                    return blocker_id
        return None

    def _development_revealed_dependencies(self, result: dict[str, object]) -> bool:
        """True when the worked issue gained open sub-issues or blockers during development.

        The next dispatch cycle then picks the sub-issue or blocker first, because
        ready work skips issues with open descendants or blockers.
        """

        from .control.session import _ITEM_REFERENCE_RE

        with contextlib.suppress(RuntimeError):
            match = _ITEM_REFERENCE_RE.match(str(result["item_id"]))
            if match is None:
                return False
            state = self.owner.backend.github_client.resolve_issue_scope(
                self.owner.config.todo_repository if match["todo"] else match["repo"],
                int(match["number"]),
                todo_repository=self.owner.config.todo_repository,
            )[0]
            if state.is_open is True and (
                state.has_open_descendants is True or state.blocked is True
            ):
                logger.info(
                    "Session %s defers %s: open sub-issues or blockers appeared during development",
                    self.id,
                    result["item_id"],
                )
                return True
        return False

    def run(self) -> None:
        from .control.session import format_work_item_id

        self._diagnostic_stage = "configuration"
        try:
            logger.info("Session %s started", self.id)
            agents = self.owner.config.configured_code_agents()
            selected = self.agent or (agents[0] if agents else None)
            if selected is None or selected not in agents:
                raise RuntimeError(f"Coding agent {selected!r} has no launch command.")
            if selected not in self.owner.config.configured_analyze_agents():
                raise RuntimeError(f"Coding agent {selected!r} has no analysis command.")
            self._diagnostic_stage = "prepare"
            issue = (
                self.owner.prepare_autodispatch(self.scope, take_over=False)
                if self.selected_pr is not None
                else self.owner.prepare_autodispatch(self.scope)
            )
            github = self.owner.backend.github_client
            scope_issue = issue.item if issue else None
            pending_pr = self.selected_pr if scope_issue is not None else None
            completed_pr = False
            deferred_issue = None
            previous = None
            consecutive = 0

            def check_limit(item_id: str) -> None:
                if item_id == previous and consecutive >= 9:
                    raise RuntimeError(f"Issue {item_id} selected 10 consecutive times.")

            def resume_parent(
                pr: WorkItem,
            ) -> tuple[WorkItem | None, _ResumedPullRequest | None]:
                if issue is not None:
                    parent, tree = issue, None
                else:
                    tree = github.resolve_issue_scope(
                        scope_issue.repo,
                        scope_issue.number,
                        todo_repository=self.owner.config.todo_repository,
                    )
                    parent = tree[0]
                if not parent.is_open:
                    return None, None

                def owns(state: IssueWorkState) -> bool:
                    return any(
                        repo.lower() == pr.repo.lower() and number == pr.number
                        for repo, number in state.open_pull_requests
                    )

                # The pinned pull request can belong to a descendant of the scope, not
                # only to the scope issue itself, so search the tree for its entry.
                if tree is None:
                    tree = github.resolve_issue_scope(
                        parent.item.repo,
                        parent.item.number,
                        todo_repository=self.owner.config.todo_repository,
                    )
                # The pinned pull request can close several issues in the same
                # tree, so a blocked or deferring co-owner must not hide a later
                # co-owner that can resume it.
                deferred = False
                for entry in tree:
                    if not entry.is_open or not owns(entry):
                        continue
                    # The scope root defers to its open descendants (dispatched
                    # first); a descendant owning this PR is judged solely by
                    # `_resume_issue`, which accepts open descendants when the
                    # entry owns an open PR.
                    if entry.blocked or (entry is tree[0] and entry.has_open_descendants):
                        deferred = True
                        continue
                    resumed = self._resume_issue(entry, selected, check_limit, pending_pr=pr)
                    if resumed is not None:
                        return pr, resumed
                if deferred or self._awaiting_observed_ci:
                    return pr, None
                return None, None

            while not self.stop_event.is_set():
                self._check_queue_deadline()
                self._awaiting_observed_ci = False
                with self.lock:
                    self.iteration += 1
                    self.iteration_started = time.monotonic()
                    self.stage = "checking"
                    self.owner.completed_autodispatch_item(self.current_item)
                    # Keep current_item advertised across the checking phase: the
                    # session is still working on it until the next dispatch replaces
                    # it, and queued sessions read it as in-flight work.
                    self.pane = None
                    self.launch_reason = None
                self._diagnostic_stage = "dispatch"
                if pending_pr is None:
                    resumed = (
                        self._resume_issue(issue, selected, check_limit)
                        if issue is not None and not issue.has_open_descendants
                        else None
                    )
                elif completed_pr:
                    resumed = None
                else:
                    pending_pr, resumed = resume_parent(pending_pr)
                issue = None
                if resumed is None:

                    def resume_candidate(
                        candidate, completed_pr=completed_pr, pending_pr=pending_pr
                    ):
                        nonlocal resumed
                        if completed_pr and candidate.pull_request.item == pending_pr:
                            return None
                        candidate_issue = github.resolve_issue_scope(
                            candidate.item.repo,
                            candidate.item.number,
                            todo_repository=self.owner.config.todo_repository,
                        )[0]
                        resumed = self._resume_issue(
                            candidate_issue,
                            selected,
                            check_limit,
                            pending_pr=candidate.pull_request.item,
                        )
                        if resumed and resumed.result["status"] != "no_ready_task":
                            return resumed.result
                        resumed = None
                        return None

                    self._check_queue_deadline()
                    result = self.owner._dispatch_once(
                        scope=self.scope,
                        group=self.group,
                        agent=selected,
                        before_dispatch=self._check_queue_deadline,
                        before_launch=check_limit,
                        on_ready=self.initial_check.set,
                        decompose=True,
                        take_over=True,
                        automerge=self._automerge_enabled(),
                        exclude_item_id=(
                            format_work_item_id(scope_issue)
                            if scope_issue is not None
                            and (pending_pr is not None or self.selected_pr)
                            else deferred_issue
                        ),
                        resume_pull_request=resume_candidate,
                    )
                    # The last child can close between the parent check and ordinary dispatch.
                    if (
                        result["status"] == "no_ready_task"
                        and pending_pr is not None
                        and not completed_pr
                        and not self.stop_event.is_set()
                    ):
                        self._check_queue_deadline()
                        pending_pr, resumed = resume_parent(pending_pr)
                        if pending_pr is None:
                            # Readiness may have excluded the now-dispatchable parent.
                            continue
                if resumed is not None:
                    # Keep this PR pinned across deferral and skipped launches.
                    if scope_issue is not None:
                        pending_pr = resumed.pr.item
                    result = resumed.result
                if result["status"] == "no_ready_task":
                    self._check_queue_deadline()
                # A session still queued behind in-flight work adopts no CI wait.
                if (
                    result["status"] == "no_ready_task"
                    and self._awaiting_observed_ci
                    and self.status != self.Status.QUEUED
                ):
                    self.initial_check.set()
                    if self.stop_event.wait(_AUTODISPATCH_POLL_SECONDS):
                        return
                    if scope_issue is not None:
                        issue = github.resolve_issue_scope(
                            scope_issue.repo,
                            scope_issue.number,
                            todo_repository=self.owner.config.todo_repository,
                        )[0]
                    continue
                outcome = None
                blocked_issue = result.get("blocked_issue")
                if result["status"] == "no_ready_task" and blocked_issue:
                    blockers = github.open_issue_blockers(*blocked_issue)
                    if blockers:
                        outcome = f"blocked by {blockers[0]}"
                if result["status"] == "no_ready_task" and not self.stop_event.is_set():
                    queued_behind = self._in_flight_blocker(scope_issue)
                    if queued_behind is None and self.status == self.Status.QUEUED:
                        # The in-flight blocker cleared: rejoin the ordinary path so
                        # the CI wait or finish decision applies as for a fresh start.
                        with self.lock:
                            if self.stop_event.is_set():
                                return
                            self._check_queue_deadline()
                            logger.info("Session %s leaving queue", self.id)
                            self.status = self.Status.RUNNING
                            self.queued_behind = None
                            self._queued_since = None
                        if self._awaiting_observed_ci:
                            # The next poll takes the ordinary CI wait as a running session.
                            continue
                    if queued_behind is not None:
                        with self.lock:
                            if self.stop_event.is_set():
                                return
                            # A queued session holds no in-flight work of its own.
                            self.current_item = None
                            self.awaiting_item = None
                            self.queued_behind = queued_behind
                            if self._queued_since is None:
                                self._queued_since = time.monotonic()
                            self.status = self.Status.QUEUED
                            self.stage = "queued"
                            self.initial_check.set()
                        logger.info("Session %s queued behind %s", self.id, queued_behind)
                        elapsed = self._check_queue_deadline()
                        interval = next(
                            interval for until, interval in _QUEUED_POLL_SCHEDULE if elapsed < until
                        )
                        if self.stop_event.wait(min(interval, _QUEUE_TIMEOUT_SECONDS - elapsed)):
                            return
                        continue
                with self.lock:
                    if self.stop_event.is_set():
                        if result["status"] == "launched":
                            self.owner.completed_autodispatch_item(str(result["item_id"]))
                        return
                    if result["status"] == "no_ready_task":
                        logger.info("Session %s finished", self.id)
                        self.outcome = outcome
                        self.status = self.Status.FINISHED
                        self.current_item = None
                        self.awaiting_item = None
                        self.queued_behind = None
                        self.ended = time.monotonic()
                        self.initial_check.set()
                        return
                    if self.status == self.Status.QUEUED:
                        logger.info("Session %s leaving queue", self.id)
                        self.status = self.Status.RUNNING
                        self.queued_behind = None
                        self._queued_since = None
                    # In-flight visibility hands off from awaiting_item to current_item.
                    self.awaiting_item = None
                    self.current_item = str(result["item_id"])
                    skipped = result["status"] in {"already_running", "nothing_to_do"}
                    if skipped:
                        check_limit(self.current_item)
                    if result["status"] in {"launched", "already_running"}:
                        self.stage = "developing"
                    if result["status"] == "launched":
                        logger.info("Session %s launched pane %s", self.id, result["pane_id"])
                        self.pane = (str(result["session"]), str(result["pane_id"]))
                        self.selected_group = (
                            result.get("tab_name") or result.get("group") or self.group
                        )
                        self.launch_reason = result.get("launch_reason")
                    consecutive = consecutive + 1 if self.current_item == previous else 1
                    previous = self.current_item
                    if result["status"] != "nothing_to_do":
                        self.initial_check.set()
                if result["status"] in {"launched", "already_running"}:
                    self._diagnostic_stage = "pane polling"
                    self._wait_for_pane(result)
                    if self.stop_event.is_set():
                        return
                if skipped or (
                    result["status"] == "launched"
                    and self._development_revealed_dependencies(result)
                ):
                    continue
                self._deferred_issue = None
                self._merged_pr = None
                self._unclosed_merge_issues = None
                if not self._review_and_merge(result, resumed, selected) and resumed is not None:
                    if self._unclosed_merge_issues is not None:
                        # The merge landed, but the issues it closes were still open when
                        # the closure wait timed out. Dispatching them again now would open
                        # duplicate pull requests, so finish and let a later run continue.
                        with self.lock:
                            if self.stop_event.is_set():
                                return
                            logger.info("Session %s finished", self.id)
                            refs = ", ".join(
                                f"{repo}#{number}" for repo, number in self._unclosed_merge_issues
                            )
                            self.outcome = (
                                f"merged {format_work_item_id(self._merged_pr)} but timed out"
                                f" waiting for {refs or 'its linked issues'} to close;"
                                " re-run autodispatch to continue"
                            )
                            self.status = self.Status.FINISHED
                            self.owner.completed_autodispatch_item(self.current_item)
                            self.current_item = None
                            self.awaiting_item = None
                            self.queued_behind = None
                            self.ended = time.monotonic()
                            self.initial_check.set()
                        return
                    if self._merged_pr is not None:
                        # The pinned pull request merged and closed its issue; drop
                        # the pin so the next pass dispatches the work it unblocked.
                        pending_pr = None
                        completed_pr = False
                    else:
                        completed_pr = True
                deferred_issue = self._deferred_issue if scope_issue is None else None

        except _QueueExpired:
            with self.lock:
                if not self.stop_event.is_set():
                    self.outcome = (
                        f"{self.scope} gave up waiting behind {self.queued_behind} after 24 hours"
                    )
                    self.status = self.Status.FINISHED
                    self.ended = time.monotonic()
                    logger.info("Session %s: %s", self.id, self.outcome)
        except Exception as error:
            logger.error(
                "Session %s failed during %s: %s",
                self.id,
                self._diagnostic_stage,
                safe_error(error),
            )
            with self.lock:
                if not self.stop_event.is_set():
                    self.status = self.Status.FAILED
                    self.error = str(error)
                    self.ended = time.monotonic()
                    self.owner.completed_autodispatch_item(self.current_item)
        finally:
            self.initial_check.set()
            completion = None
            with self.lock:
                if self._diagnostic_stage in {"review", "merge"} and self.stop_event.is_set():
                    self.owner.completed_autodispatch_item(self.current_item)
                if self.status in {self.Status.FINISHED, self.Status.FAILED}:
                    completion = AutodispatchCompletion(
                        self.id,
                        self.scope,
                        self.iteration,
                        error=self.error,
                        outcome=self.outcome,
                    )
            if completion is not None and (callback := self.owner.autodispatch_completed_callback):
                callback(completion)

    def _check_queue_deadline(self) -> float:
        elapsed = time.monotonic() - self._queued_since if self._queued_since is not None else 0
        if elapsed >= _QUEUE_TIMEOUT_SECONDS:
            raise _QueueExpired
        return elapsed

    def _review_and_merge(
        self, result: dict[str, object], resumed: _ResumedPullRequest | None, selected: str
    ) -> bool:
        """Return whether the same PR needs another dispatch pass."""

        target = str(result.get("pr_id", result["item_id"]))
        if self.stop_event.is_set():
            return False
        github = self.owner.backend.github_client
        approved = None
        if resumed and (path := resumed.reconciliation) is not None:
            pr = github.work_pull_request(
                resumed.pr.item,
                github_username=self.owner.config.github_username,
                todo_repository=self.owner.config.todo_repository,
            )
            if pr is None:
                raise RuntimeError("Pull request state is unavailable after reconciliation.")
            if pr.review_decision == "APPROVED":
                approved = pr
            self.owner._verify_reconciled_checkout(path, pr)
            if (
                resumed.pr.observed_ci_status is not None
                and resumed.pr.ci_status in {"pending", "unknown"}
                and not resumed.pr.reasons
            ):
                return True
        elif (
            resumed and result["status"] == "finished" and resumed.pr.review_decision == "APPROVED"
        ):
            approved = resumed.pr
        elif resumed and result["status"] == "launched" and self.automerge:
            pr = github.work_pull_request(
                resumed.pr.item,
                github_username=self.owner.config.github_username,
                todo_repository=self.owner.config.todo_repository,
            )
            if pr and pr.state == "OPEN" and pr.review_decision == "APPROVED":
                approved = pr
        with self.lock:
            self.pane = None
            self.launch_reason = None

        for _ in range(4):
            if self.stop_event.is_set():
                return False
            self._diagnostic_stage = "review"
            if (
                not approved
                and resumed
                and self._wait_for_claim(self.owner._resumed_work_claim(resumed.target))
            ):
                return True
            with self.lock:
                if not approved:
                    self.stage = "reviewing"
                require_fresh = self.automerge

            if approved:
                item, head = approved.item, approved.head_sha
                reviewed_base_ref = None
            else:

                def pane_callback(pane_id, session=str(result["session"])):
                    with self.lock:
                        if not self.stop_event.is_set():
                            self.pane = (session, pane_id) if pane_id else None

                review_options = {
                    "require_agent": True,
                    "pane_callback": pane_callback,
                    "stop_event": self.stop_event,
                }
                review_target = resumed.target if resumed else target
                run_review = self.owner._review if resumed else self.owner.review
                try:
                    review = run_review(
                        target=review_target,
                        agent=selected,
                        group=self.group,
                        require_fresh=require_fresh,
                        **review_options,
                    )
                    if (
                        resumed is None
                        and "pr_id" in result
                        and review["status"] == "nothing_to_review"
                    ):
                        target = str(result["item_id"])
                        review = self.owner.review(
                            target=target,
                            agent=selected,
                            group=self.group,
                            require_fresh=require_fresh,
                            **review_options,
                        )
                except ReviewSnapshotChangedError:
                    continue
                with self.lock:
                    merge = self.automerge and not self.stop_event.is_set()
                if review.get("status") != "reviewed" or self.stop_event.is_set():
                    return False
                if not merge:
                    if resumed is None:
                        return False
                    state = github.work_pull_request(
                        resumed.pr.item,
                        github_username=self.owner.config.github_username,
                        todo_repository=self.owner.config.todo_repository,
                    )
                    return state is not None and state.ready
                if not require_fresh:
                    continue
                reviewed_base_ref = review.get("base_ref")
                if not isinstance(reviewed_base_ref, str) or not reviewed_base_ref.strip():
                    raise RuntimeError("The reviewed pull request base is unavailable.")
                item = (
                    resumed.target.pr
                    if resumed
                    else self.owner.require_item(str(review["item_id"]))
                )
                head = review.get("head_sha")
            self._diagnostic_stage = "merge"
            try:
                while self._automerge_enabled():
                    outcome = self._attempt_merge(
                        item,
                        head,
                        resumed,
                        require_approval=bool(approved),
                        reviewed_base_ref=reviewed_base_ref,
                    )
                    if outcome in {"merged", "merged_unclosed"}:
                        self._merged_pr = item
                        return False
                    if outcome == "done":
                        return False
                    if outcome == "redispatch":
                        return True
                    if outcome == "head_changed":
                        break
                    with self.lock:
                        self.stage = "waiting"
                    if self.stop_event.wait(_AUTODISPATCH_POLL_SECONDS):
                        return False
                else:
                    return False
            except MergeHeadChangedError:
                if approved:
                    raise
                continue
            except MergeConflictError:
                if self.stop_event.is_set():
                    raise
                state = github.work_pull_request(
                    item,
                    github_username=self.owner.config.github_username,
                    todo_repository=self.owner.config.todo_repository,
                )
                if not state or "fix_merge_conflicts" not in state.reasons:
                    raise
                return True
        raise RuntimeError("Pull request changed too often to merge safely.")

    def _attempt_merge(
        self,
        item: WorkItem,
        head: str | None,
        resumed: _ResumedPullRequest | None,
        *,
        require_approval: bool,
        reviewed_base_ref: str | None = None,
    ) -> Literal["done", "merged", "merged_unclosed", "redispatch", "head_changed", "waiting"]:
        """Authorize and merge once, or tell the session why it should continue."""
        if resumed and self._wait_for_claim(self.owner._resumed_work_claim(resumed.target)):
            return "redispatch"

        github = self.owner.backend.github_client
        state = github.work_pull_request(
            item,
            github_username=self.owner.config.github_username,
            todo_repository=self.owner.config.todo_repository,
        )
        readiness = self._merge_readiness(
            state, head, require_approval=require_approval, reviewed_base_ref=reviewed_base_ref
        )
        if readiness == "ready":
            with self.lock:
                self.stage = "awaiting_merge" if require_approval else "reviewing"
            if not self._automerge_enabled():
                return "done"
            if resumed:
                if self._merge_revealed_dependencies(resumed):
                    from .control.session import format_work_item_id

                    self._deferred_issue = format_work_item_id(resumed.target.issue)
                    return "redispatch"
                if not self._automerge_enabled():
                    return "done"
                # Dependency lookup can outlast an approval or check result.
                state = github.work_pull_request(
                    item,
                    github_username=self.owner.config.github_username,
                    todo_repository=self.owner.config.todo_repository,
                )

            guard = (
                self.owner._protect_resumed_checkout(resumed.target, state.head_sha)
                if resumed and state and state.state == "OPEN" and state.head_sha == head
                else contextlib.nullcontext((None, False))
            )
            merged = False
            with guard as (claim, unpublished):
                if unpublished:
                    return "redispatch"
                if not claim:
                    if resumed:
                        readiness = self._merge_readiness(
                            state,
                            head,
                            require_approval=require_approval,
                            reviewed_base_ref=reviewed_base_ref,
                        )
                    if readiness == "ready":
                        if self._automerge_enabled():
                            github.merge_pull_request(item.repo, item.number, head)
                            merged = True
                        else:
                            return "done"
            if merged:
                deadline = time.monotonic() + 60
                linked = None
                while not self.stop_event.is_set():
                    try:
                        if linked is None:
                            linked = github.fetch_linked_issues_for_pull_request(
                                item.repo, item.number, deadline=deadline
                            )
                        linked = [
                            (repo, number)
                            for repo, number in linked
                            if github.branch_issue(repo, number, deadline=deadline).state
                            != "CLOSED"
                        ]
                        if not linked:
                            break
                    except RuntimeError as error:
                        logger.warning(
                            f"Could not check linked issues after merging "
                            f"{item.repo}#{item.number}: {error}"
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        logger.warning(
                            f"Timed out waiting for issues {linked} to close "
                            f"after merging {item.repo}#{item.number}"
                        )
                        self._unclosed_merge_issues = tuple(linked or ())
                        return "merged_unclosed"
                    if self.stop_event.wait(min(1, remaining)):
                        break
                return "merged"
            if self._wait_for_claim(claim):
                return "redispatch"

        if readiness == "head_changed":
            if resumed and self._wait_for_claim(self.owner._resumed_work_claim(resumed.target)):
                return "redispatch"
            if require_approval:
                raise RuntimeError("Pull request approval changed before merge.")
            return "head_changed"
        if readiness == "repair":
            return "redispatch" if self._automerge_enabled() else "done"
        return "waiting"

    def _merge_readiness(self, state, head, *, require_approval, reviewed_base_ref=None):
        observed = getattr(state, "observed_ci_status", None)
        status = effective_ci_status(state) if state is not None else None
        if state and getattr(state, "no_checks_observed", False):
            self.ci_no_checks_head = (state.item.repo, state.item.number, state.head_sha)
        readiness = _merge_readiness(
            state,
            head,
            require_approval=require_approval,
            ci_status=status,
            reviewed_base_ref=reviewed_base_ref,
        )
        if readiness != "ready":
            self.ci_confirmation.reset()
            return readiness
        if (
            observed is not None
            or status == "no_checks"
            or (
                self.ci_no_checks_head is not None
                and self.ci_no_checks_head == (state.item.repo, state.item.number, state.head_sha)
            )
        ) and self.ci_confirmation.deadline(state, time.monotonic(), _AUTODISPATCH_POLL_SECONDS):
            return "waiting"
        return readiness

    def _automerge_enabled(self) -> bool:
        with self.lock:
            return self.automerge and not self.stop_event.is_set()

    def _merge_revealed_dependencies(self, resumed: _ResumedPullRequest) -> bool:
        github = self.owner.backend.github_client
        issue, item = resumed.target.issue, resumed.target.pr
        linked = github.fetch_linked_issues_for_pull_request(item.repo, item.number)
        if not any(
            repo.lower() == issue.repo.lower() and number == issue.number for repo, number in linked
        ):
            raise RuntimeError(
                f"Cannot merge {item.repo}#{item.number}: "
                f"it no longer closes {issue.repo}#{issue.number}."
            )
        tree = github.resolve_issue_scope(
            issue.repo, issue.number, todo_repository=self.owner.config.todo_repository
        )
        parent = tree[0]
        if parent.blocked:
            return True
        # Open descendants that are themselves blocked cannot be dispatched before
        # this merge — merging closes the linked issue and unblocks them — so only
        # open, unblocked descendants with no open descendants of their own defer it.
        return any(
            entry.is_open and not entry.blocked and not entry.has_open_descendants
            for entry in tree[1:]
        )

    def _wait_for_pane(self, result: dict[str, object]) -> None:
        absent = 0
        while not self.stop_event.wait(_AUTODISPATCH_POLL_SECONDS):
            if (
                self.pane
                and getattr(self.owner, "autoclose", None)
                and self.owner.autoclose.blocked(*self.pane) is True
            ):
                absent = 0
                continue
            panes = launcher.zellij.list_workdash_panes(str(result["session"]))
            pane = launcher.find_zellij_pane(panes, result["pane_id"])
            present = pane is not None and (
                result["status"] == "launched"
                or (
                    launcher.is_live_zellij_pane(pane) and pane.get("title") == result["pane_title"]
                )
            )
            # A listing can miss a live pane, so one miss is not proof it is gone.
            absent = 0 if present else absent + 1
            if absent >= 2:
                return

    def _wait_for_claim(self, claim: dict[str, object] | None) -> bool:
        if not claim:
            return False
        with self.lock:
            self.pane = None
            self.stage = "developing"
        self._wait_for_pane(claim)
        return True

    def _resume_issue(
        self,
        issue: IssueWorkState | None,
        selected: str,
        before_launch: Callable[[str], None],
        *,
        pending_pr: WorkItem | None = None,
    ) -> _ResumedPullRequest | None:
        from .control.session import _default_group, format_work_item_id

        if (
            not issue
            or not issue.is_open
            or issue.blocked
            or (issue.has_open_descendants and not issue.open_pull_requests)
        ):
            return None

        github = self.owner.backend.github_client
        if pending_pr is not None:
            states = [
                github.work_pull_request(
                    pending_pr,
                    github_username=self.owner.config.github_username,
                    todo_repository=self.owner.config.todo_repository,
                )
            ]
        elif issue.open_pull_requests:
            states = github.evaluate_pull_requests(
                issue.open_pull_requests,
                github_username=self.owner.config.github_username,
                todo_repository=self.owner.config.todo_repository,
            )
        else:
            return None
        resume = select_actionable_pull_request(
            states[:1], self.owner.config.github_username, all_stages=self._automerge_enabled()
        )
        if not resume:
            return None
        resume = github.confirm_ready_ci(resume)
        if not resume:
            return None
        awaiting_ci = bool(
            resume
            and resume.observed_ci_status is not None
            and resume.ci_status in {"pending", "unknown"}
            and resume.state == "OPEN"
            and resume.head_writable
            and not resume.reasons
        )
        if awaiting_ci:
            self._awaiting_observed_ci = True
        if resume and resume.state == "OPEN" and resume.head_writable and resume.head_sha:
            issue_id = format_work_item_id(issue.item)
            # A queued session holds no in-flight work, so it advertises none.
            if awaiting_ci and self.status != self.Status.QUEUED:
                self.awaiting_item = issue_id
            group = self.group or _default_group(resume.item)
            check_launch = partial(before_launch, issue_id)
            approved = resume.review_decision == "APPROVED"
            self._check_queue_deadline()
            if resume.ready:
                self.initial_check.set()
            target = _ResumedPullRequestTarget(
                issue.item, resume.item, explicit=self.selected_pr is not None
            )
            result, reconciliation = self.owner._launch_resumed_work(
                target=target,
                pr=resume,
                agent=selected,
                group=group,
                before_launch=check_launch,
                allow_behind=approved,
                leave_if_clean=awaiting_ci or (approved and not self.automerge),
            )
            if awaiting_ci and result["status"] == "no_ready_task":
                return None
            if result["status"] != "no_ready_task":
                result["pr_id"] = format_work_item_id(resume.item)
            return _ResumedPullRequest(result, target, resume, reconciliation)
        return None


class _QueueExpired(Exception):
    """Finish a queued session without starting new work after its deadline."""


@dataclass(frozen=True)
class _ResumedPullRequest:
    result: dict[str, object]
    target: _ResumedPullRequestTarget
    pr: PullRequestWorkState
    reconciliation: Path | None


def _merge_readiness(
    state: PullRequestWorkState | None,
    head: str | None,
    *,
    require_approval: bool,
    ci_status: str | None = None,
    reviewed_base_ref: str | None = None,
) -> Literal["head_changed", "repair", "ready", "waiting"]:
    if not head or not state or state.state != "OPEN" or not state.head_sha:
        raise RuntimeError("Pull request head is unavailable after review.")
    if state.head_sha != head:
        return "head_changed"
    if reviewed_base_ref is not None:
        if not state.base_ref:
            raise RuntimeError("Pull request base is unavailable after review.")
        if state.base_ref != reviewed_base_ref:
            return "head_changed"
    if not state.review_threads_complete:
        raise RuntimeError("Cannot verify all pull request review feedback.")
    if state.reasons:
        if not state.head_writable:
            raise RuntimeError("Pull request needs fixes but its head is not writable.")
        return "repair"
    if require_approval and state.review_decision != "APPROVED":
        raise RuntimeError("Pull request approval changed before merge.")
    if (
        not state.changes_requested
        and state.mergeability == "mergeable"
        and (ci_status if ci_status is not None else state.ci_status) in {"passing", "no_checks"}
    ):
        return "ready"
    return "waiting"
