"""Server-owned supervision of autoclosed coding panes.

Autoclose leaves the agent in its ordinary interactive pane and lets the server
decide from pane output and GitHub state when to nudge it and when to close it.
Nothing here starts, restarts, or takes over a pane: an entry is created only
for the pane a ``code`` request just launched, and it is dropped as soon as that
pane no longer matches the session, pane ID and title it was registered with.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime

from . import launcher
from .config import WorkdashConfig
from .git import GitHelper
from .github_client import GitHubClient
from .launcher import (
    is_live_zellij_pane,
)
from .log_diagnostics import safe_error
from .models import REVIEW_KINDS, WorkItem, WorkItemType
from .work_instruction import render_autonomous_work_instruction
from .work_state import CIConfirmation, PullRequestWorkState, WorkAction, effective_ci_status

logger = logging.getLogger(__name__)

# Every supervised pane is checked this often.
POLL_SECONDS = 30.0
# Unchanged output and no Workdash message for this long makes a pane a candidate.
IDLE_SECONDS = 3 * 60.0
# Waits after successive failed checks, so an outage slows supervision instead of acting.
RETRY_SECONDS = (120.0, 300.0, 900.0)
# A pane's whole work state costs several queries, so it is resolved every five minutes:
# once to find the pull request an issue now has, and once to decide what an idle pane
# needs. A known pull request is only asked for its state, which every check can afford.
RESOLVE_SECONDS = 5 * 60.0
# The only actions worth sending; every other action describes waiting for others.
_WORK_ACTIONS = {
    WorkAction.IMPLEMENT,
    WorkAction.FIX_CI,
    WorkAction.FIX_MERGE_CONFLICTS,
    WorkAction.ADDRESS_REVIEW,
}
_UNLINKED_ISSUE_REASON = (
    "When blocked, GitHub reported no linked pull request. GitHub only recognizes closing "
    "links on the default branch; ask the user to resolve this without changing an existing "
    "pull request's base. After resolving, interact with the agent pane to resume supervision."
)
_COMPLETED_ACTIONS = {WorkAction.AWAITING_REVIEW, WorkAction.AWAITING_MERGE}


class AutocloseSupervisor:
    """Nudge and close autoclosed coding panes from their output and GitHub state.

    One worker checks every registered pane every 30 seconds. A merged pull request
    closes its pane on the next check; every other decision waits until the pane
    has shown no new output and received no Workdash message for three minutes.
    """

    def __init__(
        self, *, config: WorkdashConfig, lock: threading.RLock, git: GitHelper, github_client=None
    ) -> None:
        """
        :param threading.RLock lock: The session lock pane operations share with code launches.
        """
        self._github_client = github_client if github_client is not None else GitHubClient()
        self._config = config
        self._lock = lock
        self.git = git
        self._panes: dict[tuple[str, str], _SupervisedPane] = {}
        # Panes deliberately dropped from supervision while still alive: their pull
        # request closed without merging, or merged before the pane launched. They keep
        # their launch title and claim their worktree, so they stay active claims — a
        # taking-over dispatch respects them instead of closing them as orphaned.
        self._retained: set[tuple[str, str]] = set()
        self._stopped = threading.Event()
        self._worker: threading.Thread | None = None

    def start(self) -> None:
        """Poll in the background until :meth:`stop`; the server owns this lifetime."""

        if self._worker is None:
            self._worker = threading.Thread(
                target=self._run, name="workdash-autoclose", daemon=True
            )
            self._worker.start()

    def stop(self) -> None:
        """Stop polling; a check already talking to GitHub finishes unwatched."""

        self._stopped.set()

    def supervise(
        self,
        *,
        session: str,
        pane_id: str,
        pane_title: str,
        item: WorkItem,
        repo_path: str,
        launched_at: datetime,
    ) -> None:
        """Watch the pane a request just launched, keyed by its identity.

        :param str pane_id: The pane ID reported for the launch, revalidated before every action.
        :param str pane_title: The launch pane title, which Zellij reports back.
        :param str repo_path: The worktree the agent works in, checked for unpublished work.
        """

        with self._lock:
            self._panes[(session, pane_id)] = _SupervisedPane(
                session=session,
                pane_id=pane_id,
                pane_title=pane_title,
                item=item,
                repo_path=repo_path,
                launched_at=launched_at,
                last_activity=time.monotonic(),
                review_only=item.kind in REVIEW_KINDS,
            )

    def blocked(self, session: str, pane_id: str) -> bool:
        with self._lock:
            entry = self._panes.get((session, pane_id))
            return bool(entry and entry.blocked)

    def is_active(self, session: str, pane_id: str) -> bool:
        """Whether this server still claims the pane: supervised, or released while alive."""
        with self._lock:
            key = (session, pane_id)
            return key in self._panes or key in self._retained

    def blocked_reason(self, session: str, pane_id: str) -> str | None:
        with self._lock:
            entry = self._panes.get((session, pane_id))
            if entry and entry.blocked:
                if entry.reminder_kind == "unpublished":
                    return "The worktree still contains unpublished work."
                if entry.item.item_type == WorkItemType.ISSUE:
                    return _UNLINKED_ISSUE_REASON
            return None

    def blocked_panes(self) -> list[dict[str, str]]:
        with self._lock:
            return [
                {
                    "pane_id": entry.pane_id,
                    "item": f"{entry.item.repo}#{entry.item.number}",
                    "error": reason,
                }
                for entry in self._panes.values()
                if (reason := self.blocked_reason(entry.session, entry.pane_id))
            ]

    def pane_input(self, session: str, pane_id: str) -> None:
        with self._lock:
            entry = self._panes.get((session, pane_id))
            if entry and entry.blocked:
                entry.last_activity = time.monotonic()
                entry.blocked, entry.attempts = False, 0

    def stop_blocked(self, session: str, pane_id: str) -> None:
        with self._lock:
            entry = self._panes.get((session, pane_id))
            if entry and entry.blocked:
                self._close(entry, after_idle=True)

    def poll_once(self) -> None:
        """Check every supervised pane once: close merged work, act on idle panes."""

        with self._lock:
            panes = list(self._panes.values())
        for entry in panes:
            if self._stopped.is_set():
                return
            if time.monotonic() < entry.retry_at:
                if not entry.awaiting_enter:
                    # The next full check reports failures at the backoff interval.
                    with suppress(Exception):
                        self._check(entry, local_only=True)
                continue
            try:
                self._check(entry)
            except Exception as error:
                # One pane that cannot be checked must not end supervision of the others.
                entry.failures += 1
                entry.retry_at = (
                    time.monotonic() + RETRY_SECONDS[min(entry.failures, len(RETRY_SECONDS)) - 1]
                )
                logger.warning(
                    "Autoclose check of pane %s failed: %s", entry.pane_id, safe_error(error)
                )
                if entry.failures > len(RETRY_SECONDS) and not entry.stalled:
                    # Past the longest retry the pane is effectively unsupervised; say so once.
                    entry.stalled = True
                    logger.warning(
                        "Autoclose supervision of pane %s is stalled: %d failed checks, retrying "
                        "every %d minutes",
                        entry.pane_id,
                        entry.failures,
                        RETRY_SECONDS[-1] // 60,
                    )
            else:
                entry.failures = 0
                entry.retry_at = 0.0
                entry.stalled = False

    def _run(self) -> None:
        while not self._stopped.wait(POLL_SECONDS):
            self.poll_once()

    def _check(self, entry: _SupervisedPane, *, local_only: bool = False) -> None:
        if entry.awaiting_enter:
            # The instruction text is already in the pane, so only its Enter is retried.
            self._submit(entry)
            return
        with self._lock:
            if self._drop_unidentified(entry):
                return
            screen = launcher.zellij.dump_zellij_pane(entry.session, entry.pane_id)
            now = time.monotonic()
            if not entry.screen_known:
                entry.screen, entry.screen_known = screen, True
            elif screen != entry.screen:
                entry.screen, entry.last_activity = screen, now
                entry.ci_confirmation.reset()
                entry.ci_confirmation_required = False
                entry.ci_no_checks_head = None
                if entry.blocked:
                    entry.blocked, entry.attempts = False, 0
        if local_only:
            return
        state, merged_at = self._merge_state(entry)
        if state == "MERGED":
            if merged_at <= entry.launched_at:
                if entry.item.item_type == WorkItemType.PR:
                    self._release(entry)
                else:
                    entry.pull_request = None
                return
            # A merge ends the work whether or not the agent is still writing.
            self._close(entry, after_idle=False)
        elif state == "CLOSED":
            # Closed without merging is neither completion nor work to redo on its own.
            self._release(entry)
            logger.info(
                "Pane %s needs review: its pull request was closed without merging",
                entry.pane_id,
            )
        elif (
            not entry.review_only
            and (not entry.blocked or entry.reminder_kind == "unpublished")
            and now >= entry.decide_at
            and now - entry.last_activity >= IDLE_SECONDS
        ):
            self._decide(entry)

    def _decide(self, entry: _SupervisedPane) -> None:
        """Send what GitHub says the idle pane's work needs, or close finished work."""

        entry.decide_at = time.monotonic() + RESOLVE_SECONDS
        state = self._work_state(entry)
        if state is not None and state.observed_ci_status is not None:
            logger.info(
                "Pane %s PR %s#%s: branch rules unavailable; observed checks are %s",
                entry.pane_id,
                state.item.repo,
                state.item.number,
                state.observed_ci_status,
            )
            state = replace(state, ci_status=effective_ci_status(state))
        action = state.action if state is not None else WorkAction.IMPLEMENT
        if state is not None and state.no_checks_observed:
            entry.ci_no_checks_head = (state.item.repo, state.item.number, state.head_sha)
        if state is None or not _finished(state):
            entry.ci_confirmation.reset()
            if entry.blocked:
                if state is None:
                    return
                if not self.git.has_unpublished_work(entry.repo_path, state.head_sha):
                    entry.blocked, entry.attempts = False, 0
        if state is None:
            if (
                entry.item.item_type != WorkItemType.PR
                and self._github_client.linked_open_pull_request(entry.item) is not None
            ):
                return
            # An open issue deferred to sub-issues or blockers gets its idle pane closed
            # rather than nudged, so autodispatch picks a sub-issue on its next dispatch.
            deferred = False
            if entry.item.item_type == WorkItemType.ISSUE:
                scope = self._github_client.resolve_issue_scope(
                    entry.item.repo,
                    entry.item.number,
                    todo_repository=self._config.todo_repository,
                )[0]
                deferred = scope.is_open and (scope.has_open_descendants or scope.blocked)
            with self._lock:
                if time.monotonic() - entry.last_activity < IDLE_SECONDS:
                    return
                if deferred:
                    self._close(entry, after_idle=True)
                    return
                self._remind(
                    entry,
                    "no_pull_request",
                    None,
                    _state_fingerprint(action, state),
                )
        elif action in _WORK_ACTIONS:
            if state.failing_checks:
                logger.info(
                    "Pane %s PR %s#%s: failed checks: %s",
                    entry.pane_id,
                    state.item.repo,
                    state.item.number,
                    ", ".join(state.failing_checks),
                )
            fingerprint = _state_fingerprint(action, state)
            if fingerprint != entry.notified:
                instruction = render_autonomous_work_instruction(action, state)
                self._send(entry, instruction, fingerprint, bounded=False, action=action)
        elif state is not None and _finished(state):
            if (
                state.observed_ci_status is not None
                or state.ci_status == "no_checks"
                or entry.ci_no_checks_head == (state.item.repo, state.item.number, state.head_sha)
            ):
                entry.ci_confirmation_required = True
            if entry.ci_confirmation_required:
                now = time.monotonic()
                deadline = entry.ci_confirmation.deadline(state, now, POLL_SECONDS)
                if deadline is not None:
                    entry.decide_at = deadline
                    return
            if self.git.has_unpublished_work(entry.repo_path, state.head_sha):
                if entry.blocked:
                    return
                self._remind(
                    entry,
                    "unpublished",
                    "Inspect the unpublished work in this checkout. Validate, commit and push "
                    "changes that belong to the pull request. Handle generated or temporary "
                    "artifacts according to the repository's conventions; keep, commit, ignore "
                    "or remove them as appropriate. Discard only work you know is safe to remove. "
                    "Preserve unrelated user work and anything whose intent is unclear, including "
                    "unpublished commits. If you cannot resolve the work without losing it, "
                    "report a blocker and leave it intact. Do not merge or create another pull request.",
                    "unpublished",
                )
            else:
                self._close(entry, after_idle=True)

    def _remind(
        self, entry: _SupervisedPane, kind: str, instruction: str | None, fingerprint: str
    ) -> None:
        """Send bounded reminders, or block an unchanged pane after three attempts."""

        with self._lock:
            if time.monotonic() - entry.last_activity < IDLE_SECONDS:
                return
            if entry.reminder_kind != kind:
                entry.reminder_kind, entry.attempts = kind, 0
            if entry.attempts >= 3:
                if self._drop_unidentified(entry):
                    return
                screen = launcher.zellij.dump_zellij_pane(entry.session, entry.pane_id)
                if screen != entry.screen:
                    entry.screen, entry.last_activity = screen, time.monotonic()
                    return
                entry.blocked = True
                if kind == "unpublished":
                    logger.info(
                        "Blocked pane %s: its worktree holds unpublished work", entry.pane_id
                    )
                else:
                    logger.info(
                        "Blocked pane %s after %d reminders without a pull request",
                        entry.pane_id,
                        entry.attempts,
                    )
            else:
                if kind == "unpublished":
                    logger.info(
                        "Keeping pane %s open: its worktree holds unpublished work", entry.pane_id
                    )
                if instruction is None:
                    instruction = render_autonomous_work_instruction(
                        WorkAction.IMPLEMENT, entry.item
                    )
                self._send(entry, instruction, fingerprint, bounded=True, action=kind)

    def _work_state(self, entry: _SupervisedPane) -> PullRequestWorkState | None:
        """The pull request carrying the pane's work, by the same resolution as the briefing."""

        return self._github_client.work_pull_request(
            entry.item,
            github_username=self._config.github_username,
            todo_repository=self._config.todo_repository,
            merged_since=entry.launched_at if entry.item.item_type != WorkItemType.PR else None,
        )

    def _merge_state(self, entry: _SupervisedPane) -> tuple[str | None, datetime | None]:
        """The state of the pull request carrying the pane's work; cheap enough for every check."""

        if entry.item.item_type == WorkItemType.PR:
            pull_request = (entry.item.repo, entry.item.number)
        elif entry.pull_request is not None:
            pull_request = entry.pull_request
        elif time.monotonic() >= entry.discover_at:
            # Finding the pull request an issue now has costs a whole resolution, so look rarely.
            entry.discover_at = time.monotonic() + RESOLVE_SECONDS
            state = self._work_state(entry)
            if state is None:
                return None, None
            pull_request = (state.item.repo, state.item.number)
            entry.pull_request = pull_request
        else:
            return None, None
        return self._github_client.pull_request_states([pull_request])[pull_request]

    def _send(
        self,
        entry: _SupervisedPane,
        instruction: str,
        fingerprint: str,
        *,
        bounded: bool,
        action: str,
    ) -> None:
        """Send an instruction to an idle pane, revalidating the pane and its last screen."""

        with self._lock:
            if self._drop_unidentified(entry):
                return
            screen = launcher.zellij.dump_zellij_pane(entry.session, entry.pane_id)
            if screen != entry.screen:
                # The agent is working again, so let it finish rather than interrupt it.
                entry.screen, entry.last_activity = screen, time.monotonic()
                logger.info("Postponed the autoclose instruction for pane %s", entry.pane_id)
                return
            launcher.zellij.send_zellij_pane_input(
                entry.session, entry.pane_id, instruction, raw=True
            )
            logger.info(
                "Sent the autoclose instruction to pane %s: action=%s", entry.pane_id, action
            )
            # The text carries the instruction, so it counts as delivered before its Enter,
            # and the pane now shows it, which is what a retried Enter is compared against.
            entry.notified, entry.awaiting_enter = fingerprint, True
            entry.notified_action = action
            if bounded:
                entry.attempts += 1
            entry.screen = launcher.zellij.dump_zellij_pane(entry.session, entry.pane_id)
            entry.last_activity = time.monotonic()
            launcher.zellij.press_zellij_pane_enter(entry.session, entry.pane_id)
            entry.awaiting_enter = False

    def _submit(self, entry: _SupervisedPane) -> None:
        """Submit the text an earlier check left in the pane, without typing it again.

        An Enter is only pressed into the screen the text was typed into: an agent that
        printed something since then moved on, so the instruction is dropped instead of
        answering whatever it now asks.
        """

        with self._lock:
            if self._drop_unidentified(entry):
                return
            screen = launcher.zellij.dump_zellij_pane(entry.session, entry.pane_id)
            if screen != entry.screen:
                entry.screen, entry.last_activity = screen, time.monotonic()
                entry.awaiting_enter = False
                logger.info("Dropped the autoclose instruction for pane %s", entry.pane_id)
                return
            launcher.zellij.press_zellij_pane_enter(entry.session, entry.pane_id)
            logger.info(
                "Submitted the autoclose instruction for pane %s: action=%s",
                entry.pane_id,
                entry.notified_action,
            )
            entry.awaiting_enter = False
            entry.last_activity = time.monotonic()

    def _close(self, entry: _SupervisedPane, *, after_idle: bool) -> None:
        """Close a pane whose work is done, revalidating the pane and, except for merges, its screen."""

        with self._lock:
            if self._drop_unidentified(entry):
                return
            if after_idle:
                # The decision needed an idle pane; only a screen that changed since postpones it.
                screen = launcher.zellij.dump_zellij_pane(entry.session, entry.pane_id)
                if screen != entry.screen:
                    entry.screen, entry.last_activity = screen, time.monotonic()
                    if entry.blocked:
                        entry.blocked, entry.attempts = False, 0
                    logger.info("Postponed closing the autoclosed pane %s", entry.pane_id)
                    return
            launcher.zellij.close_zellij_pane(entry.session, entry.pane_id)
            self._panes.pop((entry.session, entry.pane_id), None)
            logger.info("Closed the autoclosed pane %s", entry.pane_id)

    def _identified(self, entry: _SupervisedPane) -> bool:
        """Whether a live pane in this session still has the registered ID and launch title."""

        panes = launcher.zellij.list_workdash_panes(entry.session)
        pane = launcher.find_zellij_pane(panes, entry.pane_id)
        return (
            pane is not None and is_live_zellij_pane(pane) and pane.get("title") == entry.pane_title
        )

    def _release(self, entry: _SupervisedPane) -> None:
        """Drop supervision of a pane deliberately left open for the user to salvage.

        The pane keeps its launch title and still claims its worktree, so it remains an
        active claim: a taking-over dispatch respects it instead of closing it as orphaned.
        """
        with self._lock:
            self._panes.pop((entry.session, entry.pane_id), None)
            self._retained.add((entry.session, entry.pane_id))

    def _drop_unidentified(self, entry: _SupervisedPane) -> bool:
        """Stop supervising a pane that no longer matches its identity; True when it was dropped."""

        if self._identified(entry):
            return False
        self._panes.pop((entry.session, entry.pane_id), None)
        logger.info(
            "Stopped supervising pane %s: it no longer matches its launch identity",
            entry.pane_id,
        )
        return True


@dataclass
class _SupervisedPane:
    """One newly launched coding pane and what the supervisor last saw there."""

    session: str
    pane_id: str
    pane_title: str
    item: WorkItem
    repo_path: str
    launched_at: datetime
    last_activity: float
    review_only: bool
    screen: str = ""
    screen_known: bool = False
    pull_request: tuple[str, int] | None = None
    notified: str | None = None
    notified_action: str | None = None
    awaiting_enter: bool = False
    discover_at: float = 0.0
    decide_at: float = 0.0
    failures: int = 0
    retry_at: float = 0.0
    stalled: bool = False
    attempts: int = 0
    reminder_kind: str | None = None
    blocked: bool = False
    ci_confirmation: CIConfirmation = field(default_factory=CIConfirmation)
    ci_confirmation_required: bool = False
    ci_no_checks_head: tuple[str, int, str] | None = None


def _finished(state: PullRequestWorkState) -> bool:
    """Whether GitHub reports nothing left for the agent on the current head.

    Awaiting review or merge means the current head's checks pass or are verifiably
    absent, no review asks for changes and no feedback is outstanding; a clean
    mergeability answer is required on top, so unknown or conflicting holds the pane.
    """

    return (
        state.action in _COMPLETED_ACTIONS
        and state.head_writable
        and state.mergeability == "mergeable"
    )


def _state_fingerprint(action: WorkAction, state: PullRequestWorkState | None) -> str:
    """Identify the GitHub state an instruction was rendered from."""

    if state is None:
        return action
    parts = [
        action,
        state.head_sha,
        state.base_head_sha or "",
        state.mergeability,
        *state.failing_checks,
        *(feedback.url for feedback in state.feedback),
    ]
    return "|".join(parts)
