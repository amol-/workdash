"""Server-owned sequences of supervised dispatches."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from . import launcher
from .github_client import MergeConflictError, MergeHeadChangedError
from .log_diagnostics import safe_error
from .prompt_templates import render_prompt

if TYPE_CHECKING:
    from .control import WorkdashSession

logger = logging.getLogger(__name__)

_AUTODISPATCH_POLL_SECONDS = 30.0


class _AutodispatchSession:
    """One independently running sequence of supervised dispatches."""

    class Status(StrEnum):
        RUNNING = "running"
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
    ):
        self.owner, self.scope, self.group, self.agent = owner, scope, group, agent
        self.automerge = automerge
        self.id = uuid.uuid4().hex
        self.started_at = datetime.now(UTC).isoformat()
        self.started = time.monotonic()
        self.ended: float | None = None
        self.status = self.Status.RUNNING
        self.current_item: str | None = None
        self.pane: tuple[str, str] | None = None
        self.selected_group: str | None = group
        self.stage = "checking"
        self.launch_reason: str | None = None
        self.iteration = 0
        self.error: str | None = None
        self.outcome: str | None = None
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
                "elapsed_seconds": int((self.ended or time.monotonic()) - self.started),
                "current_item": self.current_item,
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
                "error": self.error,
                "outcome": self.outcome,
                "dismissed": self.dismissed,
                "initial_check_complete": self.initial_check.is_set(),
            }

    def stop(self, *, close_blocked: bool = False) -> None:
        with self.lock:
            if close_blocked and self.pane and self.owner.autoclose.blocked(*self.pane):
                self.owner.autoclose.stop_blocked(*self.pane)
            self.stop_event.set()
            self.initial_check.set()
            if self.status == self.Status.RUNNING:
                self.status = self.Status.STOPPED
                self.ended = time.monotonic()
                self.owner.completed_autodispatch_item(self.current_item)

    def _development_revealed_dependencies(self, result: dict[str, object]) -> bool:
        """True when the worked issue gained open sub-issues or blockers during development.

        The next dispatch cycle then picks the sub-issue or blocker first, because
        ready work skips issues with open descendants or blockers.
        """

        from .control import _ITEM_REFERENCE_RE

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
        stage = "configuration"
        try:
            logger.info("Session %s started", self.id)
            agents = self.owner.config.configured_code_agents()
            selected = self.agent or (agents[0] if agents else None)
            if selected is None or selected not in agents:
                raise RuntimeError(f"Coding agent {selected!r} has no launch command.")
            if selected not in self.owner.config.configured_analyze_agents():
                raise RuntimeError(f"Coding agent {selected!r} has no analysis command.")
            stage = "prepare"
            issue = self.owner.prepare_autodispatch(self.scope)
            if issue and (not issue.is_open or issue.blocked or issue.has_open_descendants):
                issue = None
            github = self.owner.backend.github_client
            previous = None
            consecutive = 0

            def check_limit(item_id: str) -> None:
                if item_id == previous and consecutive >= 9:
                    raise RuntimeError(f"Issue {item_id} selected 10 consecutive times.")

            while not self.stop_event.is_set():
                with self.lock:
                    self.iteration += 1
                    self.stage = "checking"
                    self.owner.completed_autodispatch_item(self.current_item)
                    self.current_item = None
                    self.pane = None
                    self.launch_reason = None
                stage = "dispatch"
                result, resume, path, unpublished = self._resume_issue(issue, selected)
                if result is None:
                    result = self.owner.dispatch_once(
                        scope=self.scope,
                        group=self.group,
                        agent=selected,
                        before_launch=check_limit,
                        on_ready=self.initial_check.set,
                        decompose=True,
                    )
                issue = None
                outcome = None
                blocked_issue = result.get("blocked_issue")
                if result["status"] == "no_ready_task" and blocked_issue:
                    blockers = github.open_issue_blockers(*blocked_issue)
                    if blockers:
                        outcome = f"blocked by {blockers[0]}"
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
                        self.ended = time.monotonic()
                        self.initial_check.set()
                        return
                    self.current_item = str(result["item_id"])
                    if result["status"] == "launched":
                        logger.info("Session %s launched pane %s", self.id, result["pane_id"])
                        self.pane = (str(result["session"]), str(result["pane_id"]))
                        self.selected_group = (
                            result.get("tab_name") or result.get("group") or self.group
                        )
                        self.launch_reason = result.get("launch_reason")
                        self.stage = "developing"
                    consecutive = consecutive + 1 if self.current_item == previous else 1
                    previous = self.current_item
                    self.initial_check.set()
                if result["status"] == "launched":
                    stage = "pane polling"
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
                        present = launcher.find_zellij_pane(panes, result["pane_id"]) is not None
                        # A listing can miss a live pane, so one miss is not proof it is gone.
                        absent = 0 if present else absent + 1
                        if absent >= 2:
                            break
                    if self.stop_event.is_set():
                        return
                    if self._development_revealed_dependencies(result):
                        continue
                target = str(result.get("pr_id", result["item_id"]))
                if unpublished:
                    resume = github.work_pull_request(
                        resume.item,
                        github_username=self.owner.config.github_username,
                        todo_repository=self.owner.config.todo_repository,
                    )
                    if self.owner.git.has_unpublished_work(path, resume.head_sha):
                        raise RuntimeError("The coding worktree still has unpublished work.")
                approved = (
                    result["status"] == "finished" or unpublished
                ) and resume.review_decision == "APPROVED"
                if not self.stop_event.is_set():
                    with self.lock:
                        if not approved:
                            self.stage = "reviewing"
                        self.pane = None
                        self.launch_reason = None
                    retry_head = False
                    for _ in range(4):
                        if self.stop_event.is_set():
                            return
                        stage = "review"
                        with self.lock:
                            require_fresh = self.automerge

                        if approved:
                            item, head = resume.item, resume.head_sha
                        else:

                            def pane_callback(pane_id, session=str(result["session"])):
                                with self.lock:
                                    if not self.stop_event.is_set():
                                        self.pane = (session, pane_id) if pane_id else None

                            review_options = {"require_agent": True, "pane_callback": pane_callback}
                            if retry_head:
                                review_options["detached"] = True
                            review = self.owner.review(
                                target=target,
                                agent=selected,
                                group=self.group,
                                require_fresh=require_fresh,
                                **review_options,
                            )
                            if (
                                resume is None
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
                            with self.lock:
                                merge = self.automerge and not self.stop_event.is_set()
                            if not merge or review.get("status") != "reviewed":
                                break
                            if not require_fresh:
                                continue
                            item = self.owner._require_item(str(review["item_id"]))
                            head = review.get("head_sha")
                        stage = "merge"
                        while True:
                            with self.lock:
                                merge = self.automerge and not self.stop_event.is_set()
                            if not merge:
                                break
                            state = self.owner.backend.github_client.work_pull_request(
                                item,
                                github_username=self.owner.config.github_username,
                                todo_repository=self.owner.config.todo_repository,
                            )
                            if not head or not state or state.state != "OPEN" or not state.head_sha:
                                raise RuntimeError("Pull request head is unavailable after review.")
                            if state.head_sha != head:
                                if approved:
                                    raise RuntimeError(
                                        "Pull request approval changed before merge."
                                    )
                                retry_head = True
                                break
                            if not state.review_threads_complete:
                                raise RuntimeError(
                                    "Cannot verify all pull request review feedback."
                                )
                            if state.reasons:
                                if not state.head_writable:
                                    raise RuntimeError(
                                        "Pull request needs fixes but its head is not writable."
                                    )
                                break
                            if approved and state.review_decision != "APPROVED":
                                raise RuntimeError("Pull request approval changed before merge.")
                            if (
                                not state.changes_requested
                                and state.mergeability == "mergeable"
                                and state.ci_status in {"passing", "no_checks"}
                            ):
                                break
                            with self.lock:
                                self.stage = "waiting"
                            if self.stop_event.wait(_AUTODISPATCH_POLL_SECONDS):
                                return
                        with self.lock:
                            merge = merge and self.automerge and not self.stop_event.is_set()
                            self.stage = "awaiting_merge" if approved else "reviewing"
                        if not merge:
                            break
                        if state.head_sha != head:
                            continue
                        if state.reasons:
                            break
                        if self.stop_event.is_set():
                            return
                        try:
                            self.owner.backend.github_client.merge_pull_request(
                                item.repo, item.number, head
                            )
                        except MergeHeadChangedError:
                            if approved:
                                raise
                            retry_head = True
                            continue
                        except MergeConflictError:
                            if self.stop_event.is_set():
                                raise
                            state = self.owner.backend.github_client.work_pull_request(
                                item,
                                github_username=self.owner.config.github_username,
                                todo_repository=self.owner.config.todo_repository,
                            )
                            if not state or "fix_merge_conflicts" not in state.reasons:
                                raise
                        break
                    else:
                        raise RuntimeError("Pull request head changed too often to merge safely.")

        except Exception as error:
            logger.error("Session %s failed during %s: %s", self.id, stage, safe_error(error))
            with self.lock:
                if not self.stop_event.is_set():
                    self.status = self.Status.FAILED
                    self.error = str(error)
                    self.ended = time.monotonic()
                    self.owner.completed_autodispatch_item(self.current_item)
        finally:
            self.initial_check.set()
            with self.lock:
                if stage in {"review", "merge"} and self.stop_event.is_set():
                    self.owner.completed_autodispatch_item(self.current_item)

    def _resume_issue(self, issue, selected):
        from .control import _default_group, ensure_worktree, format_work_item_id

        github = self.owner.backend.github_client
        resume = None
        if issue and len(issue.open_pull_requests) == 1:
            resume = github.work_pull_request(
                issue.item,
                github_username=self.owner.config.github_username,
                todo_repository=self.owner.config.todo_repository,
            )
        if resume and resume.state == "OPEN" and resume.head_writable and resume.head_sha:
            head = github.fetch_worktree_head(resume.item)
            path = self.owner._code_checkout_path(resume.item, issue.item, head)
            approved = resume.review_decision == "APPROVED"
            if (
                approved
                and not resume.reasons
                and not self.automerge
                and (
                    path is None
                    or not self.owner.git.has_unpublished_work(
                        path, resume.head_sha, published_repo=head[1]
                    )
                )
            ):
                return {"status": "no_ready_task"}, resume, path, False
            if path is not None:
                self.owner._close_coding_panes([path])
            if path is not None and not resume.reasons and not approved:
                ensure_worktree(
                    self.owner.config.workdir,
                    issue.item if issue.item.todo_target else resume.item,
                    git=self.owner.git,
                    github_client=github,
                    todo_repository=self.owner.config.todo_repository,
                )
            unpublished = (
                not resume.reasons
                and path is not None
                and self.owner.git.has_unpublished_work(
                    path, resume.head_sha, published_repo=head[1] if approved else None
                )
            )
            if unpublished or resume.reasons:
                result = self.owner.code(
                    target=format_work_item_id(issue.item),
                    group=self.group or _default_group(resume.item),
                    agent=selected,
                    autostart=True,
                    autoclose=True,
                    include_launch_reason=True,
                    prompt_override=render_prompt(
                        "reconcile_unpublished_work.txt",
                        url=resume.item.url,
                        head_sha=resume.head_sha,
                    )
                    if unpublished
                    else None,
                )
                result["pr_id"] = format_work_item_id(resume.item)
            elif approved and not self.automerge:
                result = {"status": "no_ready_task"}
            else:
                result = {
                    "status": "finished",
                    "item_id": format_work_item_id(issue.item),
                    "pr_id": format_work_item_id(resume.item),
                    "session": self.owner.zellij_session,
                }

            return result, resume, path, unpublished
        return None, None, None, False
