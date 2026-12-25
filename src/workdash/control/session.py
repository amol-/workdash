"""Domain session state and actions for the Workdash control surface."""

from __future__ import annotations

import base64
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from importlib.metadata import version
from ipaddress import IPv4Address
from pathlib import Path
from shlex import quote
from typing import cast
from uuid import uuid4

from .. import agent_execution, launcher
from ..analysis_cache import AnalysisCache
from ..autoclose import AutocloseSupervisor
from ..autodispatch import AutodispatchCompletion, _AutodispatchSession, _ResumedPullRequestTarget
from ..backend import IncludeResult, SuggestionMarkers, WorkdashBackend, compute_suggestion_markers
from ..birdview import birdview
from ..config import WorkdashConfig
from ..editors import BRANCHDIFF_EDITOR
from ..git import GitHelper, is_repository_name, is_todo_target
from ..github_client import parse_github_item_url
from ..launcher import (
    ZellijPaneLaunch,
    _zellij_pane_name_for_work_action,
    is_live_zellij_pane,
    is_zellij_shell_pane,
    launch_terminal_context,
    prepare_launch_agent_prompt,
)
from ..log_diagnostics import safe_error
from ..models import (
    REVIEW_KINDS,
    WorkItem,
    WorkItemKind,
    WorkItemType,
    display_repo,
    format_type_label,
)
from ..prompt_templates import render_prompt
from ..repo_resolver import dashboard_items, validate_repository_selectors
from ..repo_worktree import (
    CheckoutCloneInProgress,
    PullRequestCheckout,
    analysis_worktree,
    ensure_project_checkout,
    ensure_worktree,
    existing_worktree_for_branch,
    existing_worktree_path,
    get_merge_base,
    select_pull_request_checkout,
    verify_pr_checkout,
    worktree_branch,
    worktree_path,
)
from ..review import review_pull_request
from ..work_instruction import NOTHING_TO_DO, autostart_briefing
from ..work_state import (
    IssueWorkState,
    PullRequestWorkState,
    ReadyWork,
    ScopedReadyWork,
    WorkAction,
)

logger = logging.getLogger("workdash.control")

SERVER_HOST = "127.0.0.1"
SERVER_PORT = 8765
SERVER_URL = f"http://{SERVER_HOST}:{SERVER_PORT}"

# `owner/repo#42`, a Workdash item ID such as `owner/repo#CHECK-42`, or a
# targeted todo ID such as `owner/repo#ISSUE-WT42`.
_ITEM_REFERENCE_RE = re.compile(
    r"^(?P<repo>[^#\s]+)#(?:(?P<label>ISSUE|PR|REVIEW|CHECK)-(?P<todo>WT)?)?(?P<number>\d+)$"
)
# The `workdash create` parent: `owner/repo#42` or `owner/repo#ISSUE-42`, or `none`.
_CREATE_PARENT_RE = re.compile(r"^(?P<repo>[^#\s]+)#(?:ISSUE-)?(?P<number>\d+)$")
_CREATE_LABELED_PARENT_RE = re.compile(r"^(?P<repo>[^#\s]+)#(?P<label>[A-Za-z]+)-(?P<number>\d+)$")
# Zellij lists a new pane shortly after creating it; a launched agent whose pane
# is still missing after these checks is reported as unconfirmed.
_LAUNCH_VISIBILITY_CHECKS = 10
_LAUNCH_VISIBILITY_INTERVAL_SECONDS = 0.5
# An unconfirmed launch may still have started an agent, so the worktree refuses
# new launches for this long unless its pane shows up first.
_UNCONFIRMED_LAUNCH_TTL_SECONDS = 60.0
_CHAT_JOB_TTL_SECONDS = 10 * 60
# The merge-state read behind the review round count is optional, so it gets one
# shared monotonic deadline that disables retry: a rate-limited dispatch skips
# the count instead of stalling the launch.
_MERGE_STATE_LOOKUP_SECONDS = 5.0


def parse_item_target(target: str) -> tuple[str, int, WorkItemType | None, bool] | None:
    """Read the item a target names, or return None when it names no item.

    A targeted todo is listed under the repository it targets, so its repository is
    that target repository while the todo itself lives in the todo repository. The
    type is None when the target names no kind.

    :param str target: A Workdash item ID, ``owner/repo#NUMBER``, or an item URL.
    """

    if (parsed_url := parse_github_item_url(target)) is not None:
        return parsed_url.repo, parsed_url.number, parsed_url.item_type, False
    reference = _ITEM_REFERENCE_RE.match(target)
    if (
        reference is None
        or not is_repository_name(reference["repo"])
        or (reference["todo"] is not None and reference["label"] != "ISSUE")
    ):
        return None
    try:
        number = int(reference["number"])
    except ValueError:
        return None
    label = reference["label"]
    if label is None:
        item_type = None
    else:
        item_type = WorkItemType.ISSUE if label == "ISSUE" else WorkItemType.PR
    return reference["repo"], number, item_type, reference["todo"] is not None


def format_item_kind_hint(repo: str, number: int, item_type: WorkItemType) -> str:
    """Name the item's own kind and the Workdash ID that names it."""

    kind, label = (
        ("a pull request", "PR") if item_type == WorkItemType.PR else ("an issue", "ISSUE")
    )
    return f"{repo}#{number} is {kind}; use {repo}#{label}-{number}."


def server_address(value: str | None = None, *, bind: bool = False) -> tuple[str, int]:
    """Resolve HOST[:PORT], defaulting to WORKDASH_HOST or the built-in address.

    WORKDASH_HOST must be IPv4. An explicit client --host may also be a DNS
    name. A server bind always requires non-wildcard IPv4, regardless of source.
    """
    label = "WORKDASH_HOST" if value is None else "--host"
    ipv4_only = value is None or bind
    value = os.environ.get("WORKDASH_HOST", SERVER_HOST) if value is None else value
    host, separator, port = value.partition(":")
    if (
        not host
        or any(c.isspace() or c in "/@?#[]" for c in host)
        or (separator and (not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535))
    ):
        raise ValueError(f"Invalid {label} {value!r}: expected HOST or HOST:PORT")
    if ipv4_only:
        try:
            IPv4Address(host)
        except ValueError as error:
            raise ValueError(
                f"Invalid {label} {value!r}: expected IPv4 address or IPv4:PORT"
            ) from error
    if bind and host == "0.0.0.0":
        raise ValueError(f"Invalid {label} {value!r}: wildcard listener binds are not allowed")
    return host, int(port) if separator else SERVER_PORT


def session_name_for_address(host: str, port: int) -> str:
    """Derive the one Zellij session name a Workdash dashboard uses for a control address.

    The name is a function of the control address alone (its port), so rerunning
    Workdash on the same address finds the same session and a different port gets
    its own session. ``host`` is part of the address even though only the port
    feeds the name.
    """
    return f"workdash-{port}"


def is_workdash_session_name(name: str) -> bool:
    """Whether ``name`` is a Zellij session name derived by ``session_name_for_address``."""

    return re.fullmatch(r"workdash-\d+", name) is not None


class WorkdashControlError(RuntimeError):
    """A user-visible control API or client failure."""

    def __init__(self, code: str, message: str, *, status: int = 500) -> None:
        self.code = code
        self.status = status
        super().__init__(message)


class WorkdashSession:
    """Shared in-memory dashboard state used by the TUI and JSON API."""

    def __init__(
        self,
        *,
        config: WorkdashConfig,
        backend: WorkdashBackend,
        work_items: Sequence[WorkItem],
        suggestion_markers: SuggestionMarkers,
        zellij_session: str | None,
        primary_address: tuple[str, int],
        zellij_session_id: str | None = None,
        zellij_socket_namespace: str | None = None,
        items_changed_callback: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self.work_items = list(work_items)
        self.suggestion_markers = dict(suggestion_markers)
        self.zellij_session = zellij_session
        self._zellij_session_id = zellij_session_id
        self._zellij_socket_namespace = zellij_socket_namespace
        self.version = version("workdash")
        self.primary_address = primary_address
        self.listeners = config.listener_addresses()
        self.items_changed_callback = items_changed_callback
        self.autodispatch_completed_callback: Callable[[AutodispatchCompletion], None] | None = None
        self._lock = threading.RLock()
        self._todo_lock = threading.Lock()
        # Normalized worktree path -> monotonic deadline of an unconfirmed agent launch.
        self._unconfirmed_launches: dict[str, float] = {}
        # Pane IDs this server launched without autoclose (TUI, CLI, or API manual
        # launches). A taking-over dispatch respects these panes as active claims
        # instead of closing them as orphaned; the set dies with the server, so a
        # pane left behind by a previous server is taken over like any orphan.
        self._manual_panes: set[str] = set()
        # Issue identity (or the pull request's own, when it closes no issue) -> how
        # many implement actions have been dispatched for that work.
        self._implement_rounds: dict[str, int] = {}
        # Issue identity -> the closing pull requests whose merges the count already
        # accounts for; a merge outside this set ended the attempt and resets the count.
        self._round_merges: dict[str, frozenset[tuple[str, int]]] = {}
        self._git = GitHelper()
        self.autoclose = AutocloseSupervisor(
            config=config,
            lock=self._lock,
            git=self._git,
            github_client=getattr(backend, "github_client", None),
        )
        self._chat_jobs_lock = threading.Lock()
        self._chat_jobs: dict[str, tuple[Future[dict[str, object]], float | None]] = {}
        self._chat_stop = threading.Event()
        self._chat_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="workdash-chat")
        self._review_lock = threading.Lock()
        self._active_reviews: dict[
            tuple[str, int], tuple[dict[str, object], Future[dict[str, object]]]
        ] = {}
        self._review_panes = {}
        self._starting_reviews: dict[tuple[str, int], Future] = {}
        self._autodispatch_lock = threading.RLock()
        self._autodispatch: dict[str, _AutodispatchSession] = {}
        self._completed_autodispatch_items: set[str] = set()
        self._completed_autodispatch_lock = threading.Lock()
        # The dashboard reads this while a blocking operation holds _lock, so it is
        # kept under its own lock. Blocking operations overlap on different threads.
        self._busy: list[str] = []
        self._busy_lock = threading.Lock()

    @property
    def git(self) -> GitHelper:
        return self._git

    @git.setter
    def git(self, git: GitHelper) -> None:
        self._git = git
        self.autoclose.git = git

    def busy_message(self) -> str | None:
        """Return the operation holding the dashboard, if any."""

        with self._busy_lock:
            return self._busy[-1] if self._busy else None

    def list_items(self, *, refresh: bool = False) -> dict[str, object]:
        """Return the visible dashboard items without removing anything from the session."""

        notify_items_changed = False
        with self._lock:
            if refresh:
                self.work_items, self.suggestion_markers = self.backend.load_items()
                notify_items_changed = True
            visible_items = dashboard_items(self.work_items, self.config.excluded_repositories)
            payload = _work_items_payload(
                visible_items, self.suggestion_markers, self.primary_address
            )
        if notify_items_changed:
            self._notify_items_changed()
        return payload

    def info(self, *, panes: str = "work", include_shared_items: bool = False) -> dict[str, object]:
        """Return live pane state for the server-backed Workdash session."""

        if panes not in ("work", "all", "none"):
            raise WorkdashControlError("bad_request", "Invalid panes value.", status=400)
        if not self.zellij_session:
            raise WorkdashControlError(
                "zellij_session_required",
                "The Workdash server is not attached to a known Workdash Zellij session.",
                status=HTTPStatus.CONFLICT,
            )
        if panes == "none":
            primary_host, port = self.primary_address
            return {
                "session": self.zellij_session,
                "session_id": self._zellij_session_id,
                "socket_namespace": self._zellij_socket_namespace,
                "primary_address": f"{primary_host}:{port}",
                "addresses": [
                    f"{host}:{port}"
                    for host in dict.fromkeys([primary_host, *(host for host, _ in self.listeners)])
                ],
                "version": self.version,
            }
        with self._lock:
            result = _pane_info_payload(
                self.zellij_session,
                self.config.workdir,
                self.work_items,
                git=self.git,
                include_all_panes=panes == "all",
                include_shared_items=include_shared_items,
            )
        for pane in result["panes"]:
            reason = self.autoclose.blocked_reason(self.zellij_session, pane["pane_id"])
            if reason:
                pane["blocked_reason"] = reason
        result["autodispatch_sessions"] = self.autodispatch_sessions()
        return result

    def birdview(self, *, top: int, format: str) -> dict:
        """Snapshot available dashboard and live pane state."""
        return birdview(self, top=top, format=format)

    def show_config(self) -> dict[str, object]:
        """Return configured automation choices visible to local API clients."""

        return show_config_payload(self.config, address=self.primary_address)

    def include_item_by_url(self, url: str) -> IncludeResult:
        """Include a GitHub URL in the shared dashboard session."""

        notify_items_changed = False
        with self._lock:
            existing_identities = {
                (item.item_type, item.repo, item.number) for item in self.work_items
            }
            result = self.backend.include_item_by_url(url, existing_identities)
            if result.duplicate_identity is not None:
                item_type, repo, number = result.duplicate_identity
                existing = next(
                    item
                    for item in self.work_items
                    if item.item_type == item_type and item.repo == repo and item.number == number
                )
                existing.included = True
                notify_items_changed = True
            elif result.fetched_item is not None:
                self.work_items.append(result.fetched_item)
                self.suggestion_markers = compute_suggestion_markers(self.work_items)
                notify_items_changed = True
        if notify_items_changed:
            self._notify_items_changed()
        return result

    def todo(
        self, *, text: str, target: str | None = None, body: str | None = None
    ) -> dict[str, object]:
        """Capture a todo as an issue in the configured todo repository.

        :param str text: Todo text, used as the issue title.
        :param str | None target: Optional repository the todo is about.
        :param str | None body: Optional content appended after the metadata block.
        """

        todo_text = text.strip()
        if not todo_text:
            raise WorkdashControlError(
                "bad_request",
                "The todo text is required.",
                status=HTTPStatus.BAD_REQUEST,
            )
        if target is not None and not is_todo_target(target):
            raise WorkdashControlError(
                "bad_request",
                f"The todo target {target!r} must be a GitHub owner/repo or a supported git URL.",
                status=HTTPStatus.BAD_REQUEST,
            )
        with self._todo_lock:
            item = self.backend.github_client.create_todo(
                todo_repository=self.config.todo_repository,
                text=todo_text,
                target=target,
                body=body,
            )
            with self._lock:
                existing = next(
                    (
                        current
                        for current in self.work_items
                        if current.item_type == item.item_type
                        and current.repo.lower() == item.repo.lower()
                        and current.number == item.number
                    ),
                    None,
                )
                if existing is None:
                    self.work_items.append(item)
                    self.suggestion_markers = compute_suggestion_markers(self.work_items)
                elif existing.todo_target is None:
                    existing.todo_target = item.todo_target
        self._notify_items_changed()
        return {
            "item_id": format_work_item_id(item),
            "todo_repository": item.repo,
            "target": item.todo_target,
            "number": item.number,
            "url": item.url,
        }

    def close_todo(self, *, item: str) -> dict[str, object]:
        """Close an issue in the configured todo repository."""
        repository = self.config.todo_repository
        reference = item.strip()
        targeted = False
        if re.fullmatch(r"#?[0-9]+", reference):
            number = int(reference.lstrip("#"))
        else:
            repo, number, item_type, targeted = self._item_target(reference)
            if item_type != WorkItemType.ISSUE or repo.lower() != repository.lower():
                raise WorkdashControlError(
                    "invalid_target",
                    "Todo must belong to the configured todo repository.",
                    status=HTTPStatus.BAD_REQUEST,
                )
        if number < 1:
            raise WorkdashControlError(
                "invalid_target", "Issue number must be positive.", status=HTTPStatus.BAD_REQUEST
            )
        with self._todo_lock:
            if targeted:
                resolved = self.require_item(reference)
            else:
                with self._lock:
                    resolved = next(
                        (
                            current
                            for current in self.work_items
                            if current.item_type == WorkItemType.ISSUE
                            and current.repo.lower() == repository.lower()
                            and current.number == number
                        ),
                        None,
                    )
            self.backend.github_client.close_todo(todo_repository=repository, number=number)
            with self._lock:
                self.work_items = [
                    current
                    for current in self.work_items
                    if not (
                        current.item_type == WorkItemType.ISSUE
                        and current.repo.lower() == repository.lower()
                        and current.number == number
                    )
                ]
                self.suggestion_markers = compute_suggestion_markers(self.work_items)
        self._notify_items_changed()
        return {
            "item_id": format_work_item_id(resolved)
            if resolved
            else f"{repository}#ISSUE-{number}",
            "todo_repository": repository,
            "number": number,
            "url": f"https://github.com/{repository}/issues/{number}",
            "status": "closed",
        }

    def create_issue(self, *, parent: str, repo: str, title: str, body: str) -> dict[str, object]:
        """Create a GitHub issue in ``repo``, optionally as a native sub-issue of ``parent``.

        :param str parent: ``owner/repo#NUMBER`` (or ``owner/repo#ISSUE-NUMBER``)
            naming the parent issue, or ``none`` to create a root issue.
        :param str repo: Destination repository ``owner/repo`` for the new issue,
            or ``todo`` for the configured todo repository.
        :param str title: Issue title; must not be blank.
        :param str body: Full Markdown issue body; must not be blank.
        """

        issue_title = title.strip()
        if not issue_title:
            raise WorkdashControlError(
                "bad_request", "The issue title is required.", status=HTTPStatus.BAD_REQUEST
            )
        if not body.strip():
            raise WorkdashControlError(
                "bad_request", "The issue body is required.", status=HTTPStatus.BAD_REQUEST
            )
        destination = repo.strip()
        if destination == "todo":
            destination = self.config.todo_repository
        if not is_repository_name(destination):
            raise WorkdashControlError(
                "bad_request",
                f"The repository {repo!r} must be an owner/repo name or 'todo'.",
                status=HTTPStatus.BAD_REQUEST,
            )
        parent_value = parent.strip()
        parent_repo: str | None = None
        parent_number = 0
        if parent_value != "none":
            reference = _CREATE_PARENT_RE.match(parent_value)
            if reference is not None and is_repository_name(reference["repo"]):
                parent_repo = reference["repo"]
                parent_number = int(reference["number"])
            else:
                labeled = _CREATE_LABELED_PARENT_RE.match(parent_value)
                if labeled is not None and is_repository_name(labeled["repo"]):
                    raise WorkdashControlError(
                        "invalid_parent",
                        f"The parent {parent_value!r} names a pull request; a sub-issue parent "
                        "must be a GitHub issue.",
                        status=HTTPStatus.BAD_REQUEST,
                    )
                raise WorkdashControlError(
                    "invalid_parent",
                    f"The parent {parent_value!r} must be owner/repo#NUMBER or 'none'.",
                    status=HTTPStatus.BAD_REQUEST,
                )
        parent_ref = f"{parent_repo}#{parent_number}" if parent_repo is not None else None
        with self._todo_lock:
            parent_id = None
            if parent_repo is not None:
                try:
                    parent_id = self.backend.github_client.issue_node_id(parent_repo, parent_number)
                except RuntimeError as error:
                    raise WorkdashControlError(
                        "invalid_parent", str(error), status=HTTPStatus.BAD_REQUEST
                    ) from error
            item = self.backend.github_client.create_issue(
                repo=destination,
                title=issue_title,
                body=body,
                parent_id=parent_id,
                parent_ref=parent_ref,
                todo=destination.lower() == self.config.todo_repository.lower(),
            )
            with self._lock:
                existing = next(
                    (
                        current
                        for current in self.work_items
                        if current.item_type == item.item_type
                        and current.repo.lower() == item.repo.lower()
                        and current.number == item.number
                    ),
                    None,
                )
                if existing is None:
                    self.work_items.append(item)
                    self.suggestion_markers = compute_suggestion_markers(self.work_items)
        self._notify_items_changed()
        return {
            "id": format_work_item_id(item),
            "repo": item.repo,
            "number": item.number,
            "title": item.title,
            "url": item.url,
            "parent": parent_ref,
        }

    def block_issue(self, *, issue: str, blocked_by: str) -> dict[str, object]:
        """Record an explicit GitHub prerequisite without changing the dashboard."""
        blocked, blocker = self.require_item(issue), self.require_item(blocked_by)
        for item in (blocked, blocker):
            if item.item_type != WorkItemType.ISSUE:
                raise WorkdashControlError(
                    "unsupported_item_type",
                    f"{item.repo}#{item.number} is a pull request; blockers require GitHub issues.",
                    status=HTTPStatus.BAD_REQUEST,
                )
        if (blocked.repo.lower(), blocked.number) == (blocker.repo.lower(), blocker.number):
            raise WorkdashControlError(
                "self_dependency",
                "An issue cannot be blocked by itself.",
                status=HTTPStatus.BAD_REQUEST,
            )
        try:
            status = self.backend.github_client.add_issue_blocker(blocked, blocker)
        except RuntimeError as error:
            raise WorkdashControlError(
                "github_error",
                f"Could not record {blocked.repo}#{blocked.number} as blocked by "
                f"{blocker.repo}#{blocker.number}: {error}",
                status=HTTPStatus.BAD_GATEWAY,
            ) from error
        return {
            "issue": {"id": f"{blocked.repo}#ISSUE-{blocked.number}", "url": blocked.url},
            "blocked_by": {"id": f"{blocker.repo}#ISSUE-{blocker.number}", "url": blocker.url},
            "status": status,
        }

    def analyze(
        self,
        *,
        target: str,
        agent: str | None = None,
        prefer_cache: bool = True,
        group: str | None = None,
    ) -> dict[str, object]:
        """Analyze an explicit target through the shared action path."""

        _validate_group(group)
        item = self.require_item(target)
        with self._lock:
            item = next(
                (
                    current
                    for current in self.work_items
                    if (current.repo, current.number, current.item_type)
                    == (item.repo, item.number, item.item_type)
                ),
                item,
            )
            item_id = format_work_item_id(item)
            cache_used = item.analysis is not None and prefer_cache
            if agent == "cached":
                selected_agent = "cached"
            else:
                agents = self.config.configured_analyze_agents()
                if agent is not None and agent not in agents:
                    raise self._unusable_agent_error(agent, "analyze", "analyze")
                selected_agent = agent or (agents[0] if agents else None)
                if selected_agent is None and cache_used:
                    selected_agent = "cached"
                if selected_agent is None:
                    raise WorkdashControlError(
                        "no_agent",
                        "No analysis agents are configured.",
                        status=HTTPStatus.CONFLICT,
                    )
            with self._blocking(f"Analyzing {target}..."):
                path = self._analyze_item(
                    item,
                    tool=selected_agent or "cached",
                    prefer_cache=prefer_cache,
                    group=group or _default_group(item),
                )
            if path is None:
                raise WorkdashControlError(
                    "analysis_failed",
                    f"Analysis failed for {item_id} with agent {selected_agent}.",
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
            try:
                with open(path, "rb") as analysis_file:
                    file_content = base64.b64encode(analysis_file.read()).decode("ascii")
            except OSError as error:
                raise WorkdashControlError(
                    "analysis_failed",
                    f"Analysis output could not be read for {item_id}.",
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                ) from error
            return {
                "item_id": item_id,
                "path": path,
                "url": self.analysis_url(item),
                "agent": selected_agent,
                "cache_used": cache_used,
                "status": "cached" if cache_used else "generated",
                "content_type": "text/markdown",
                "file_name": os.path.basename(path),
                "file_content": file_content,
            }

    @property
    def webdav_cache_root(self) -> Path:
        """Root of the analysis cache projected over WebDAV."""
        return self.backend.analysis_cache.root

    def load_cached_analysis(self, target: str) -> str | None:
        """Read an item's cached analysis without launching an agent."""
        return self.backend.analysis_cache.load_analysis(self.require_item(target))

    def review(
        self,
        *,
        target: str,
        agent: str | None = None,
        background: bool = False,
        group: str | None = None,
        require_fresh: bool = False,
        require_agent: bool = False,
        pane_callback=None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, object]:
        """Review an open pull request using a configured one-shot agent."""
        return self._review(
            target=target,
            agent=agent,
            background=background,
            group=group,
            require_fresh=require_fresh,
            require_agent=require_agent,
            pane_callback=pane_callback,
            stop_event=stop_event,
        )

    def _review(
        self,
        *,
        target: str | _ResumedPullRequestTarget,
        agent: str | None = None,
        background: bool = False,
        group: str | None = None,
        require_fresh: bool = False,
        require_agent: bool = False,
        pane_callback=None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, object]:
        _validate_group(group)
        item = self.require_item(target) if isinstance(target, str) else target.pr
        if item.item_type == WorkItemType.ISSUE:
            linked = self.backend.github_client.linked_open_pull_request(item)
            if linked is None:
                return {"status": "nothing_to_review", "item_id": format_work_item_id(item)}
            item = self.require_item(f"{linked[0]}#PR-{linked[1]}")
        key = (item.repo.lower(), item.number)
        with self._review_lock:
            active = self._active_reviews.get(key)
            starting = self._starting_reviews.get(key)
            if active is None and starting is None:
                starting = Future()
                self._starting_reviews[key] = starting
                owner = True
            else:
                owner = False

        if not owner and active is None:
            active = starting.result()
            if isinstance(active, dict):
                return active.copy()

        if owner:
            try:
                context = self.backend.github_client.fetch_launch_context(item)
            except BaseException as error:
                with self._review_lock:
                    del self._starting_reviews[key]
                    starting.set_exception(error)
                raise

        self._review_lock.acquire()
        try:
            if active is not None and require_fresh:
                raise RuntimeError("Cannot automerge using an already running review.")
            if active is not None and require_agent and agent != active[0]["agent"]:
                raise RuntimeError(
                    f"Pull request is already being reviewed by {active[0]['agent']}."
                )
            if active is None:
                if context.get("state", "").upper() != "OPEN":
                    result = {"status": "nothing_to_review", "item_id": format_work_item_id(item)}
                    del self._starting_reviews[key]
                    starting.set_result(result)
                    return result
                agents = self.config.configured_analyze_agents()
                if agent is not None and agent not in agents:
                    raise self._unusable_agent_error(agent, "review", "analyze")
                selected = agent or (agents[0] if agents else None)
                if selected is None:
                    raise WorkdashControlError(
                        "no_agent", "No analysis agents are configured.", status=HTTPStatus.CONFLICT
                    )
                if not self.zellij_session:
                    raise WorkdashControlError(
                        "zellij_session_required",
                        "Review requires a known Workdash Zellij session.",
                        status=HTTPStatus.CONFLICT,
                    )
                selected_group = group or _default_group(item)
                with self._lock:
                    github = self.backend.github_client
                    if isinstance(target, _ResumedPullRequestTarget):
                        checkout = self._select_resumed_checkout(target)
                        cwd = checkout.prepare(github_client=github)
                    else:
                        cwd = ensure_worktree(
                            self.config.workdir,
                            item,
                            git=self.git,
                            github_client=github,
                            todo_repository=self.config.todo_repository,
                        )
                tokens = self.backend.resolve_analyze_command_tokens(selected)
                document = Path(cwd) / ".workdash" / "reviews" / f"review-{uuid4().hex}.md"
                active_documents = {
                    Path(started["document_path"]) for started, _ in self._active_reviews.values()
                }
                for old_document in document.parent.glob("review-*.md"):
                    if (
                        re.fullmatch(r"review-[0-9a-f]{32}\.md", old_document.name)
                        and old_document not in active_documents
                        and old_document.is_file()
                    ):
                        old_document.unlink()
                started = {
                    "status": "started",
                    "item_id": f"{item.repo}#PR-{item.number}",
                    "agent": selected,
                    "document_path": str(document),
                }
                future: Future[dict[str, object]] = Future()
                self._active_reviews[key] = (started, future)
                self._review_panes[key] = [None, []]
                del self._starting_reviews[key]
                starting.set_result((started, future))
            if pane_callback is not None and (
                active is None or self._active_reviews.get(key) is active
            ):
                pane, callbacks = self._review_panes[key]
                callbacks.append(pane_callback)
                if pane is not None:
                    pane_callback(pane)
        except BaseException as error:
            if owner and key in self._starting_reviews:
                del self._starting_reviews[key]
                starting.set_exception(error)
            raise
        finally:
            self._review_lock.release()

        if active is not None:
            started, future = active
            return started.copy() if background else future.result()

        def report_pane(pane_id):
            with self._review_lock:
                self._review_panes[key][0] = pane_id
                for callback in self._review_panes[key][1]:
                    callback(pane_id)

        def run_review():
            def fetch_head():
                branch, repo = self.backend.github_client.fetch_worktree_head(item)
                if repo.lower() == item.repo.lower():
                    self.git.fetch_origin_branch(Path(cwd), branch)
                    return
                remotes = subprocess.run(
                    ["git", "remote"], cwd=cwd, check=True, capture_output=True, text=True
                ).stdout.splitlines()
                remote = next(
                    (
                        name
                        for name in remotes
                        if (self.git.remote_repo(Path(cwd), name) or "").lower() == repo.lower()
                    ),
                    f"https://github.com/{repo}.git",
                )
                subprocess.run(
                    ["git", "fetch", remote, f"refs/heads/{branch}"],
                    cwd=cwd,
                    check=True,
                    capture_output=True,
                    text=True,
                )

            try:
                with ExitStack() as stack:
                    # Every review runs in its own temporary worktree at the pull
                    # request's current head, so a reviewer's checkout can never
                    # detach the development worktree autodispatch resumes later.
                    state = self.backend.github_client.work_pull_request(
                        item,
                        github_username=self.config.github_username,
                        todo_repository=self.config.todo_repository,
                    )
                    if not state or state.state != "OPEN" or not state.head_sha:
                        raise RuntimeError("Cannot determine the pull request head before review.")
                    fetch_head()
                    directory = tempfile.mkdtemp(prefix="workdash-review-")
                    review_cwd = str(Path(directory) / "checkout")
                    try:
                        subprocess.run(
                            [
                                "git",
                                "worktree",
                                "add",
                                "--detach",
                                review_cwd,
                                state.head_sha,
                            ],
                            cwd=cwd,
                            check=True,
                            capture_output=True,
                            text=True,
                        )
                    except BaseException:
                        os.rmdir(directory)
                        raise

                    def cleanup_review_checkout():
                        try:
                            subprocess.run(
                                ["git", "worktree", "remove", "--force", review_cwd],
                                cwd=cwd,
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                            os.rmdir(directory)
                        except (subprocess.CalledProcessError, OSError) as error:
                            # A leftover temporary checkout must not fail an already
                            # delivered review or mask a review error.
                            logger.warning(
                                "Could not clean up review checkout at %s: %s",
                                review_cwd,
                                safe_error(error),
                            )

                    stack.callback(cleanup_review_checkout)
                    result = review_pull_request(
                        item,
                        context=context,
                        cwd=review_cwd,
                        tokens=tokens,
                        document=document,
                        git=self.git,
                        zellij_session=self.zellij_session,
                        group=selected_group,
                        pane_callback=report_pane,
                        stop_event=stop_event,
                    )
                    result["agent"] = selected
                    result["head_sha"] = state.head_sha
            except BaseException as error:
                with self._review_lock:
                    del self._active_reviews[key]
                    del self._review_panes[key]
                    future.set_exception(error)
                raise
            with self._review_lock:
                del self._active_reviews[key]
                del self._review_panes[key]
                future.set_result(result)
            return result

        if not background:
            return run_review()

        def run_background():
            try:
                result = run_review()
                logger.info(
                    "Review completed for %s#%s: %s",
                    item.repo,
                    item.number,
                    result["document_path"],
                )
            except Exception as error:
                logger.error(
                    "Review failed for %s#%s: %s", item.repo, item.number, safe_error(error)
                )

        try:
            threading.Thread(target=run_background, name="workdash-review", daemon=True).start()
        except BaseException as error:
            with self._review_lock:
                del self._active_reviews[key]
                del self._review_panes[key]
                future.set_exception(error)
            raise
        return started.copy()

    def code(
        self,
        *,
        target: str,
        agent: str | None = None,
        autostart: bool = False,
        group: str | None = None,
        autoclose: bool = False,
        decompose: bool = False,
        take_over: bool = False,
        before_launch: Callable[[], None] | None = None,
        include_launch_reason: bool = False,
    ) -> dict[str, object]:
        """Launch a coding agent for an explicit target unless one already works in its worktree.

        An authored PR with a linked issue resolves to that issue before choosing a checkout.
        A live agent claims the checkout: return ``already_running``
        without pulling. Otherwise, ``ensure_worktree`` prepares the checkout before launch.

        :param bool autostart: Brief a newly launched agent to work autonomously from the
            current GitHub state of the work, instead of proposing a plan first.
        :param bool autoclose: Let the server supervise the newly launched pane, nudging it
            from GitHub state and closing it when the work is done. Needs ``autostart``.
        :param bool decompose: Also brief the agent to decompose the issue it implements
            into GitHub sub-issues. Only autodispatch sets this; no client payload can.
        :param bool take_over: Take over orphaned coding panes on the target worktree —
            panes this server neither supervises, launched manually, nor deliberately
            left open — by closing them immediately before the launch and launching a
            supervised replacement, instead of returning ``already_running``. A
            supervised, manually launched, or deliberately preserved pane keeps its
            claim. Only autodispatch sets this; no client payload can.
        """

        return self._code(
            target=target,
            agent=agent,
            autostart=autostart,
            group=group,
            autoclose=autoclose,
            decompose=decompose,
            take_over=take_over,
            before_launch=before_launch,
            include_launch_reason=include_launch_reason,
        )

    def _code(
        self,
        *,
        target: str | _ResumedPullRequestTarget,
        agent: str | None = None,
        autostart: bool = False,
        group: str | None = None,
        autoclose: bool = False,
        decompose: bool = False,
        take_over: bool = False,
        before_launch: Callable[[], None] | None = None,
        include_launch_reason: bool = False,
    ) -> dict[str, object]:
        _validate_group(group)
        if autoclose and not autostart:
            raise WorkdashControlError(
                "bad_request",
                "An autoclosed pane must be autostarted: pass autostart with autoclose.",
                status=HTTPStatus.BAD_REQUEST,
            )
        if isinstance(target, str):
            resumed = None
            item = self.require_item(target)
            target_label = target
        else:
            resumed = target
            item = resumed.issue
            target_label = format_work_item_id(item)
        item_id = format_work_item_id(item)
        selected_agent = self._select_coding_agent(agent)
        git = self.git

        def existing_claim(item: WorkItem, item_id: str) -> dict[str, object] | None:
            with self._lock:
                repo_path = existing_worktree_path(self.config.workdir, item, git=git)
                if repo_path is None:
                    return None
                return self._claimed_launch(
                    item_id, repo_path, self._live_panes(), autoclose=autoclose
                )

        # A taking-over dispatch skips this fast exit: it settles claims under the
        # launch lock below, so closing an orphaned pane and launching its
        # replacement stay one atomic step no earlier failure can split.
        if (
            autostart
            and resumed is None
            and not take_over
            and (claimed := existing_claim(item, item_id)) is not None
        ):
            return claimed
        analysis_item = (
            item if item.item_type == WorkItemType.ISSUE or item.kind in REVIEW_KINDS else None
        )
        if item.kind == WorkItemKind.AUTHORED_PR:
            linked_item = self._linked_issue_for_pr(item, target_label)
            if linked_item is not None:
                item = linked_item
                analysis_item = item
                item_id = format_work_item_id(item)
            elif item.closing_issue_numbers:
                item = replace(item, closing_issue_numbers=())
        if (
            not autostart
            and (item.item_type == WorkItemType.ISSUE or item.kind == WorkItemKind.AUTHORED_PR)
            and (claimed := existing_claim(item, item_id)) is not None
        ):
            return claimed
        # The autonomous action and the work its paragraph reads; an interactive
        # launch carries neither.
        work = None
        if autostart:
            try:
                item, work, launch_reason = autostart_briefing(
                    resumed.pr if resumed else item,
                    github_client=self.backend.github_client,
                    github_username=self.config.github_username,
                    todo_repository=self.config.todo_repository,
                )
            except RuntimeError as error:
                raise WorkdashControlError(
                    "github_error",
                    f"GitHub lookup for {target_label!r} failed: {error}",
                    status=HTTPStatus.BAD_GATEWAY,
                ) from error
            if (fact := NOTHING_TO_DO.get(launch_reason)) is not None:
                raise WorkdashControlError(
                    "nothing_to_do",
                    f"{item.url} {fact}",
                    status=HTTPStatus.CONFLICT,
                )
        selected_head = None
        if resumed is None and item.kind == WorkItemKind.AUTHORED_PR:
            selected_head = self.backend.github_client.fetch_worktree_head(item)

        linked_pr_context = None
        if item.item_type == WorkItemType.ISSUE:
            try:
                linked_pr_context = (
                    self.backend.github_client.linked_authored_open_pull_request_context(
                        item, github_username=self.config.github_username
                    )
                )
            except RuntimeError as error:
                raise WorkdashControlError(
                    "github_error",
                    f"GitHub lookup for {target_label!r} failed: {error}",
                    status=HTTPStatus.BAD_GATEWAY,
                ) from error

        github_context = self.backend.github_client.fetch_launch_context(item)
        # The work items carrying the round count this dispatch continues. A pull
        # request closing no issue counts under its own identity, which no merge can
        # reset; an issue counts only when this dispatch read its merged closing pull
        # requests, so a stale count never takes part in the shared number.
        counting_keys: list[str] = []
        observed_merges: list[tuple[str, frozenset[tuple[str, int]]]] = []
        if autostart and launch_reason in (WorkAction.IMPLEMENT, WorkAction.ADDRESS_REVIEW):
            merge_state_deadline = time.monotonic() + _MERGE_STATE_LOOKUP_SECONDS
            round_items = (
                work.linked_issues
                if item.item_type == WorkItemType.PR
                and isinstance(work, PullRequestWorkState)
                and work.linked_issues
                else (item,)
            )
            for issue in round_items:
                key = format_work_item_id(issue)
                if issue.item_type != WorkItemType.ISSUE:
                    counting_keys.append(key)
                    continue
                try:
                    merged = self.backend.github_client.merged_closing_pull_requests(
                        issue.repo, issue.number, deadline=merge_state_deadline
                    )
                except RuntimeError:
                    continue
                counting_keys.append(key)
                observed_merges.append(
                    (key, frozenset((repo.lower(), number) for repo, number in merged))
                )
        # A resumed target arrives only from autodispatch's resumed launch, which always
        # takes over orphaned panes; an explicit target takes them over when asked.
        take_over_orphans = take_over or resumed is not None
        with self._lock:
            panes = self._live_panes()
            # Paths whose claims this launch settles; orphaned panes on them are
            # closed immediately before the launch, not during the checks below.
            checked_paths: list[Path] = []
            # Reuse a live agent before updating its checkout.
            if resumed:
                selection = self._select_resumed_checkout(resumed)
                for path in selection.claim_paths:
                    checked_paths.append(path)
                    if claimed := self._active_claim(
                        item_id, path, panes, autoclose=autoclose, take_over=take_over_orphans
                    ):
                        return claimed
                repo_path = selection.prepare(github_client=self.backend.github_client)
            else:
                repo_path = self._code_checkout_path(item, analysis_item, selected_head)
                if repo_path is not None:
                    checked_paths.append(repo_path)
                    if claimed := self._active_claim(
                        item_id,
                        repo_path,
                        panes,
                        autoclose=autoclose,
                        take_over=take_over_orphans,
                    ):
                        return claimed
                    verify_pr_checkout(repo_path, selected_head, git=self.git)
                repo_path = ensure_worktree(
                    self.config.workdir,
                    item,
                    git=self.git,
                    github_client=self.backend.github_client,
                    todo_repository=self.config.todo_repository,
                )
                verify_pr_checkout(repo_path, selected_head, git=self.git)
            checked_paths.append(Path(repo_path))
            if claimed := self._active_claim(
                item_id, repo_path, panes, autoclose=autoclose, take_over=take_over_orphans
            ):
                return claimed
            if before_launch is not None:
                before_launch()
            from_todo = (
                analysis_item is not None
                and analysis_item.item_type == WorkItemType.ISSUE
                and (
                    analysis_item.todo_target is not None
                    or analysis_item.repo.lower() == self.config.todo_repository.lower()
                )
            )
            # Count the implement actions dispatched for this work under the issues
            # carrying it, so the count survives the work moving between an issue and
            # the pull requests that carry it; from the third review round the
            # briefing suggests a simpler approach. A closing pull request that merged
            # ended the attempt the count belongs to, so a reopened issue starts over.
            review_round = 0
            if counting_keys:
                for key, merged in observed_merges:
                    # A merge outside the recorded baseline ended the attempt the
                    # count belongs to; with no baseline recorded, historical merges
                    # must not pop a live count.
                    if key in self._round_merges and merged - self._round_merges[key]:
                        self._implement_rounds.pop(key, None)
                    self._round_merges[key] = merged
                review_round = (
                    max((self._implement_rounds.get(key, 0) for key in counting_keys), default=0)
                    + 1
                )
            prompt = prepare_launch_agent_prompt(
                item,
                repo_path,
                analysis_path=(
                    self.analysis_url(analysis_item)
                    if analysis_item is not None and analysis_item.analysis is not None
                    else None
                ),
                merge_base=get_merge_base(repo_path, git=git),
                github_client=self.backend.github_client,
                github_context=github_context,
                linked_pr_context=linked_pr_context,
                work_action=launch_reason if autostart else None,
                work=work,
                todo=from_todo,
                # Only an issue that this launch implements can still be split into sub-issues.
                decompose=(
                    autostart
                    and decompose
                    and item.item_type == WorkItemType.ISSUE
                    and launch_reason == "implement"
                ),
                item_id=item_id,
                review_round=review_round,
            )
            # Settle orphaned claims immediately before the launch: every fallible step
            # above ran while the existing pane was still alive, and an active pane that
            # appeared meanwhile keeps its claim instead of a double launch.
            if take_over_orphans and (
                claimed := self._close_orphaned_claims(item_id, checked_paths, autoclose=autoclose)
            ):
                return claimed
            launched = self._launch_coding_pane(
                item,
                item_id,
                repo_path,
                prompt,
                agent=selected_agent,
                group=group,
                autoclose=autoclose,
                launch_reason=launch_reason if autostart and include_launch_reason else None,
            )
            if review_round:
                # A launch that failed before reaching an agent is retried, not a round.
                for key in counting_keys:
                    self._implement_rounds[key] = review_round
            return launched

    def edit(self, *, target: str, editor: str | None = None) -> dict[str, object]:
        """Open a configured editor on an explicit target's worktree.

        An authored PR with a linked issue resolves to that issue before choosing a
        checkout, except for branchdiff, which diffs the PR's own branch in the PR's
        worktree. The item's existing worktree is reused when there is one.
        Editors never hold the worktree claim: a pane editor opens in the active
        Zellij session, a non-pane editor launches directly.
        """

        item = self.require_item(target)
        item_id = format_work_item_id(item)
        editors = self.config.configured_editors()
        if editor is not None and editor not in editors and editor != BRANCHDIFF_EDITOR:
            raise WorkdashControlError(
                "unknown_editor",
                f"Editor {editor!r} is not configured.",
                status=HTTPStatus.BAD_REQUEST,
            )
        # With no configured editors the CLI defaults to the built-in branchdiff,
        # matching the TUI edit menu which always lists it.
        selected_editor = editor or (editors[0] if editors else BRANCHDIFF_EDITOR)
        # Pane-requiring editors need the active Zellij session before any worktree
        # is prepared, so a missing session is always a clear 409, never a clone error.
        # selected_editor is either the built-in branchdiff or a configured editor.
        needs_pane = (
            selected_editor == BRANCHDIFF_EDITOR or self.config.editors[selected_editor].needs_pane
        )
        if needs_pane and not self.zellij_session and not os.getenv("ZELLIJ", "").strip():
            subject = (
                "branchdiff"
                if selected_editor == BRANCHDIFF_EDITOR
                else f"Editor {selected_editor!r}"
            )
            raise WorkdashControlError(
                "zellij_session_required",
                f"{subject} needs a Zellij pane, but no Workdash Zellij session is active.",
                status=HTTPStatus.CONFLICT,
            )
        # branchdiff must run in the PR's own worktree, so it skips the swap to the
        # linked issue that editors open in.
        if selected_editor != BRANCHDIFF_EDITOR and item.kind == WorkItemKind.AUTHORED_PR:
            linked_item = self._linked_issue_for_pr(item, target)
            if linked_item is not None:
                item = linked_item
                item_id = format_work_item_id(item)
            elif item.closing_issue_numbers:
                item = replace(item, closing_issue_numbers=())
        with self._lock:
            repo_path = existing_worktree_path(self.config.workdir, item, git=self.git)
            if repo_path is None and item.kind == WorkItemKind.AUTHORED_PR:
                branch, repo = self.backend.github_client.fetch_worktree_head(item)
                repo_path = existing_worktree_for_branch(
                    self.config.workdir, repo, branch, git=self.git
                )
            if repo_path is None:
                repo_path = ensure_worktree(
                    self.config.workdir,
                    item,
                    git=self.git,
                    github_client=self.backend.github_client,
                    todo_repository=self.config.todo_repository,
                )
            repo_path = str(repo_path)
        launch: ZellijPaneLaunch | None
        if selected_editor == BRANCHDIFF_EDITOR:
            launch = launcher.launch_branchdiff_context(
                repo_path, item, github_client=self.backend.github_client
            )
        else:
            command_tokens = self.config.editor_command_tokens(selected_editor, repo_path)
            if self.config.editors[selected_editor].needs_pane:
                launch = launcher.zellij.launch_pane(
                    repo_path,
                    command_tokens,
                    context=f"Failed to launch editor {selected_editor} in zellij",
                    work_action="edit",
                    zellij_session=self.zellij_session,
                )
            else:
                agent_execution.executor.launch_editor(command_tokens, cwd=repo_path)
                launch = None
        return {
            "status": "launched",
            "item_id": item_id,
            "session": (launch.session if launch is not None else None) or self.zellij_session,
            "editor": selected_editor,
            "cwd": launch.cwd if launch is not None else repo_path,
            "pane_title": launch.pane_title if launch is not None else None,
            "pane_id": launch.pane_id if launch is not None else None,
        }

    def _launch_resumed_work(
        self,
        *,
        target: _ResumedPullRequestTarget,
        pr: PullRequestWorkState,
        agent: str,
        group: str,
        before_launch: Callable[[], None],
        allow_behind: bool,
        leave_if_clean: bool,
    ) -> tuple[dict[str, object], Path | None]:
        """Return the launch outcome and the path an agent was asked to reconcile, if any."""
        item_id = format_work_item_id(target.issue)
        no_launch = {
            "status": "no_ready_task" if leave_if_clean else "finished",
            "item_id": item_id,
            "session": self.zellij_session,
        }
        with self._lock:
            selection = self._select_resumed_checkout(target)
            checkout = selection.path
            if (
                leave_if_clean
                and not pr.reasons
                and (
                    not checkout.exists()
                    or not selection.has_unpublished_work(pr.head_sha, allow_behind=allow_behind)
                )
            ):
                return no_launch, None
            # A resumed launch always takes over orphaned panes: nothing supervises
            # them, so waiting on one never converges. Active panes stay claims, and
            # the orphaned ones are closed immediately before the launch below.
            if claim := self._find_resumed_work_claim(
                item_id, selection.claim_paths, take_over=True
            ):
                return claim, None
            if not pr.reasons:
                if not checkout.exists():
                    return no_launch, None
                selection.verify()
                if not allow_behind:
                    with suppress(subprocess.CalledProcessError, OSError):
                        self.git.pull_ff_only(checkout)
                if not selection.has_unpublished_work(pr.head_sha, allow_behind=allow_behind):
                    return no_launch, None
                _validate_group(group)
                selected_agent = self._select_coding_agent(agent)
                if allow_behind:
                    # Local edits may obstruct the fast-forward that reconciliation would unblock.
                    with suppress(subprocess.CalledProcessError, OSError):
                        self.git.pull_ff_only(checkout)
                before_launch()
                # Settle orphaned claims immediately before the launch, as `_code` does.
                if claim := self._close_orphaned_claims(
                    item_id, selection.claim_paths, autoclose=True
                ):
                    return claim, None
                result = self._launch_coding_pane(
                    pr.item,
                    item_id,
                    str(checkout),
                    render_prompt(
                        "reconcile_unpublished_work.txt", url=pr.item.url, head_sha=pr.head_sha
                    ),
                    agent=selected_agent,
                    group=group,
                    autoclose=True,
                    launch_reason=pr.action,
                )
                return result, checkout

        try:
            result = self._code(
                target=target,
                group=group,
                agent=agent,
                autostart=True,
                autoclose=True,
                include_launch_reason=True,
                before_launch=before_launch,
            )
        except WorkdashControlError as error:
            if error.code != "nothing_to_do":
                raise
            result = {"status": "nothing_to_do", "item_id": item_id}
        return result, None

    @contextmanager
    def _protect_resumed_checkout(
        self, target: _ResumedPullRequestTarget, head_sha: str
    ) -> Iterator[tuple[dict[str, object] | None, bool]]:
        """Keep Workdash launches out until the caller finishes with the checked checkout."""
        with self._scan_resumed_checkout(target) as (checkout, claim):
            unpublished = False
            if not claim and checkout.path.exists():
                checkout.verify()
                unpublished = checkout.has_unpublished_work(head_sha, allow_behind=True)
            yield claim, unpublished

    def _resumed_work_claim(self, target: _ResumedPullRequestTarget) -> dict[str, object] | None:
        with self._scan_resumed_checkout(target) as (_, claim):
            return claim

    @contextmanager
    def _scan_resumed_checkout(
        self, target: _ResumedPullRequestTarget
    ) -> Iterator[tuple[PullRequestCheckout, dict[str, object] | None]]:
        with self._lock:
            checkout = self._select_resumed_checkout(target)
            linked = self._linked_issue_for_pr(target.pr, format_work_item_id(target.pr))
            paths = checkout.claim_paths
            if linked is not None:
                repo, _ = worktree_branch(linked)
                path = worktree_path(
                    self.config.workdir, repo, linked.number, todo=linked.todo_target is not None
                )
                if path not in paths:
                    paths += (path,)
            item_id = format_work_item_id(target.issue)
            # Orphaned panes never converge a wait, so the scan settles them instead of
            # reporting them as claims: an active pane keeps its claim, and orphaned ones
            # are closed here so no wait or merge runs under a live, unsupervised agent.
            claim = self._find_resumed_work_claim(item_id, paths, take_over=True)
            if claim is None:
                claim = self._close_orphaned_claims(item_id, paths, autoclose=True)
            yield checkout, claim

    def _select_resumed_checkout(self, target: _ResumedPullRequestTarget) -> PullRequestCheckout:
        """Rediscover the exact PR's checkout while holding the launch lock."""
        head = self.backend.github_client.fetch_worktree_head(target.pr)
        return select_pull_request_checkout(
            self.config.workdir,
            target.issue,
            target.pr,
            head,
            explicit=target.explicit,
            git=self.git,
        )

    def _find_resumed_work_claim(
        self, item_id: str, paths: tuple[Path, ...], *, take_over: bool = False
    ) -> dict[str, object] | None:
        """Check candidate checkouts using one pane listing, under the session lock."""
        if paths:
            panes = self._live_panes()
            for path in paths:
                if claim := self._active_claim(
                    item_id, path, panes, autoclose=True, take_over=take_over
                ):
                    return claim
        return None

    def _verify_reconciled_checkout(self, path: Path, pr: PullRequestWorkState) -> None:
        head = self.backend.github_client.fetch_worktree_head(pr.item)
        verify_pr_checkout(path, head, git=self.git)
        published_repo = head[1] if pr.review_decision == "APPROVED" else None
        if self.git.has_unpublished_work(path, pr.head_sha, published_repo=published_repo):
            raise RuntimeError(
                f"The coding worktree still has unpublished work: {path} ({pr.item.url})."
            )

    def _select_coding_agent(self, agent: str | None) -> str:
        agents = self.config.configured_code_agents()
        if agent is not None and agent not in agents:
            raise self._unusable_agent_error(agent, "code", "launch")
        selected_agent = agent or (agents[0] if agents else None)
        if selected_agent is None:
            raise WorkdashControlError(
                "no_agent",
                "No coding agents are configured.",
                status=HTTPStatus.CONFLICT,
            )
        return selected_agent

    def _launch_coding_pane(
        self,
        item: WorkItem,
        item_id: str,
        repo_path: str,
        prompt: str,
        *,
        agent: str,
        group: str | None,
        autoclose: bool,
        launch_reason: str | None = None,
    ) -> dict[str, object]:
        """Confirm and optionally supervise a new pane while holding the launch lock."""
        launch_key = _normalized_path(repo_path)
        command_tokens = self.config.code_agent_launch_command_tokens(agent)
        self._unconfirmed_launches[launch_key] = time.monotonic() + _UNCONFIRMED_LAUNCH_TTL_SECONDS
        launched_at = datetime.now(UTC).replace(microsecond=0)
        launch = agent_execution.executor.launch(
            repo_path,
            prompt,
            agent_command_tokens=command_tokens,
            zellij_session=self.zellij_session,
            group=group or _default_group(item),
        )
        try:
            pane = self._confirm_agent_pane(launch, f"coding agent for {item_id}")
        except WorkdashControlError as error:
            if error.code == "agent_exited":
                del self._unconfirmed_launches[launch_key]
            raise
        del self._unconfirmed_launches[launch_key]
        pane_id = launcher._format_zellij_pane_id(pane["id"])
        launched = {
            "status": "launched",
            "item_id": item_id,
            "session": launch.session or self.zellij_session,
            "agent": agent,
            "cwd": launch.cwd,
            "pane_title": launch.pane_title,
            "pane_id": pane_id,
            "tab_name": pane.get("tab_name"),
        }
        if launch_reason is not None:
            launched["launch_reason"] = launch_reason
        if autoclose:
            # Only this confirmed pane is supervised; an existing one never is.
            self.autoclose.supervise(
                session=launch.session or self.zellij_session,
                pane_id=pane_id,
                pane_title=str(pane.get("title") or ""),
                item=item,
                repo_path=repo_path,
                launched_at=launched_at,
            )
            launched["autoclose_enabled"] = True
        else:
            # A manual launch stays this server's active claim, so a taking-over
            # dispatch respects it instead of closing it as an orphaned pane.
            self._manual_panes.add(pane_id)
        return launched

    def _confirm_agent_pane(
        self,
        launch: launcher.ZellijPaneLaunch,
        agent_description: str,
        *,
        info_command: str = "workdash info",
    ) -> dict[str, object]:
        for check in range(_LAUNCH_VISIBILITY_CHECKS):
            if check:
                time.sleep(_LAUNCH_VISIBILITY_INTERVAL_SECONDS)
            pane = launcher.find_zellij_pane(self._live_panes(), launch.pane_id)
            if pane is not None and pane.get("title") == launch.pane_title:
                if launcher.is_live_zellij_pane(pane):
                    return pane
                raise WorkdashControlError(
                    "agent_exited",
                    f"The {agent_description} exited right after launch in pane "
                    f"{launch.pane_id}; check the agent command.",
                )
        raise WorkdashControlError(
            "launch_unconfirmed",
            f"Launched a {agent_description}, but its pane did not appear in "
            f"Zellij; check `{info_command}` before retrying.",
            status=HTTPStatus.CONFLICT,
        )

    def _linked_issue_for_pr(self, item: WorkItem, target: str) -> WorkItem | None:
        """The linked issue of an authored pull request, resolved from GitHub."""
        try:
            linked = self.backend.github_client.fetch_linked_issues_for_pull_request(
                item.repo, item.number
            )
        except RuntimeError as error:
            raise WorkdashControlError(
                "github_error",
                f"GitHub lookup for {target!r} failed: {error}",
                status=HTTPStatus.BAD_GATEWAY,
            ) from error
        if not linked:
            return None
        repo, number = min(linked, key=lambda issue: (issue[0].lower(), issue[1]))
        return self.require_item(f"{repo}#ISSUE-{number}")

    def _claimed_launch(
        self,
        item_id: str,
        repo_path: os.PathLike[str] | str,
        panes: list[dict[str, object]],
        *,
        autoclose: bool,
    ) -> dict[str, object] | None:
        """Report the live agent holding a worktree, or fail while its launch is unconfirmed.

        Called with the session lock held. ``None`` means nothing holds the worktree.
        """

        running = _agent_panes_in_worktree(panes, repo_path)
        launch_key = _normalized_path(repo_path)
        if running:
            # The live pane now holds the claim, settling any unconfirmed launch.
            self._unconfirmed_launches.pop(launch_key, None)
            claimed = {
                "status": "already_running",
                "item_id": item_id,
                "session": self.zellij_session,
                "agent": None,
                "cwd": running[0].get("pane_cwd"),
                "pane_title": running[0].get("title"),
                "pane_id": launcher._format_zellij_pane_id(running[0]["id"]),
                "tab_name": running[0].get("tab_name"),
            }
            if autoclose:
                # The running agent is nobody's supervised session.
                claimed["autoclose_enabled"] = False
            return claimed
        if self._unconfirmed_launches.get(launch_key, 0.0) > time.monotonic():
            raise WorkdashControlError(
                "launch_unconfirmed",
                f"An earlier coding agent launch for {item_id} is still unconfirmed; "
                "check `workdash info` or retry in a minute.",
                status=HTTPStatus.CONFLICT,
            )
        return None

    def _is_active_pane(self, pane: dict[str, object]) -> bool:
        """Whether this server actively manages the pane.

        Active means supervised, deliberately released by autoclose while still alive,
        or launched manually here; anything else is orphaned.
        """
        pane_id = pane.get("id")
        if not isinstance(pane_id, int):
            return False
        formatted = launcher._format_zellij_pane_id(pane_id)
        return formatted in self._manual_panes or self.autoclose.is_active(
            self.zellij_session, formatted
        )

    def _active_claim(
        self,
        item_id: str,
        repo_path: os.PathLike[str] | str,
        panes: list[dict[str, object]],
        *,
        autoclose: bool,
        take_over: bool,
    ) -> dict[str, object] | None:
        """Return the live claim on a worktree, or None when only orphaned panes hold it.

        Called with the session lock held. With ``take_over``, a claim counts only
        when an active pane holds the worktree; orphaned panes — nothing will ever
        close them, so waiting on one never converges — are left for the close
        immediately before the launch instead of being settled here.
        """
        claimed = self._claimed_launch(item_id, repo_path, panes, autoclose=autoclose)
        if claimed is None or not take_over:
            return claimed
        claiming = _agent_panes_in_worktree(panes, repo_path)
        if any(self._is_active_pane(pane) for pane in claiming):
            return claimed
        return None

    def _close_orphaned_claims(
        self, item_id: str, paths: Iterable[os.PathLike[str] | str], *, autoclose: bool
    ) -> dict[str, object] | None:
        """Close orphaned claiming panes on ``paths`` immediately before a launch.

        Called with the session lock held, after every fallible step before the
        launch, so a failure above leaves the existing pane alive. Returns the claim
        of an active pane that appeared since the earlier checks, so the caller skips
        the launch; otherwise closes the orphaned panes and returns None.
        """
        panes = self._live_panes()
        orphaned = []
        for path in paths:
            claiming = _agent_panes_in_worktree(panes, path)
            if not claiming:
                continue
            if any(self._is_active_pane(pane) for pane in claiming):
                return self._claimed_launch(item_id, path, panes, autoclose=autoclose)
            orphaned.append(path)
        if orphaned:
            self._close_coding_panes(orphaned)
        return None

    def terminal(self, *, target: str, group: str | None = None) -> dict[str, object]:
        """Open a terminal for an explicit target."""

        _validate_group(group)
        item = self.require_item(target)
        with self._lock:
            item_id = format_work_item_id(item)
            repo_path = ensure_worktree(
                self.config.workdir,
                item,
                git=self.git,
                github_client=self.backend.github_client,
                todo_repository=self.config.todo_repository,
            )
            launch = launch_terminal_context(
                repo_path,
                zellij_session=self.zellij_session,
                group=group or _default_group(item),
            )
            return {
                "item_id": item_id,
                "session": launch.session or self.zellij_session,
                "cwd": launch.cwd,
                "pane_title": launch.pane_title,
                "pane_id": launch.pane_id,
            }

    def start_chat(
        self, *, project: str, agent: str | None = None, group: str | None = None
    ) -> dict[str, object]:
        """Open a chat without blocking the dashboard listener."""
        job_id = uuid4().hex
        with self._chat_jobs_lock:
            self._require_chat_running()
            now = time.monotonic()
            for key, (_, expires_at) in list(self._chat_jobs.items()):
                if expires_at is not None and expires_at <= now:
                    del self._chat_jobs[key]
            future = self._chat_executor.submit(
                self._open_chat, project=project, agent=agent, group=group
            )
            self._chat_jobs[job_id] = (future, None)

        def mark_completed(completed):
            with self._chat_jobs_lock:
                if job_id in self._chat_jobs:
                    self._chat_jobs[job_id] = (completed, time.monotonic() + _CHAT_JOB_TTL_SECONDS)

        # A completed future can invoke the callback immediately.
        future.add_done_callback(mark_completed)
        return {"job_id": job_id}

    def poll_chat(self, job_id: str) -> dict[str, object]:
        """Return the pending handle or collect the outcome once."""
        with self._chat_jobs_lock:
            job = self._chat_jobs.get(job_id)
            if job is None:
                raise WorkdashControlError("not_found", "Chat job not found.", status=404)
            future, _ = job
            if not future.done():
                return {"job_id": job_id}
            del self._chat_jobs[job_id]
        return future.result()

    def cancel_chat_jobs(self) -> None:
        """Signal chat cancellation without waiting for the worker."""
        self._chat_stop.set()

    def stop_chat_jobs(self) -> None:
        """Cancel active clones, drain chat work, and discard outstanding handles."""
        with self._chat_jobs_lock:
            self.cancel_chat_jobs()
        self._chat_executor.shutdown(cancel_futures=True)
        with self._chat_jobs_lock:
            self._chat_jobs.clear()

    def _open_chat(
        self, *, project: str, agent: str | None, group: str | None
    ) -> dict[str, object]:
        _validate_group(group)
        project = project.strip()
        target = self.git.resolve_repository(project)
        if parse_item_target(project) is not None or (
            target is not None and _is_forge_item_path(target.host, target.path)
        ):
            raise WorkdashControlError(
                "bad_request",
                "Chat requires a project, not an issue or pull request.",
                status=HTTPStatus.BAD_REQUEST,
            )
        if target is None:
            raise WorkdashControlError(
                "bad_request",
                "Chat project must be a GitHub owner/repo or a supported Git URL.",
                status=HTTPStatus.BAD_REQUEST,
            )
        if target.has_embedded_credentials:
            raise WorkdashControlError(
                "bad_request",
                "Chat does not accept embedded credentials in project URLs; "
                "configure Git credentials on the dashboard.",
                status=HTTPStatus.BAD_REQUEST,
            )
        selected_agent = self.config.conversational_agent if agent is None else agent
        if selected_agent not in self.config.configured_code_agents():
            raise self._unusable_agent_error(selected_agent, "chat", "launch")
        command = self.config.code_agent_launch_command_tokens(selected_agent)

        skill = Path(self.config.workdir).expanduser() / ".agents/skills/workdash-control/SKILL.md"
        prompt = render_prompt(
            "project_chat.txt",
            assistant_prompt=render_prompt("conversational_agent.txt", skill_path=skill).strip(),
            repository_url=target.repository_url,
            backend=target.checkout_host,
            todo_target=quote(project),
        )
        try:
            checkout = ensure_project_checkout(
                self.config.workdir,
                target,
                git=self.git,
                github_client=self.backend.github_client,
                unattended=self._chat_stop,
            )
        except CheckoutCloneInProgress as error:
            raise WorkdashControlError(
                "project_busy", str(error), status=HTTPStatus.CONFLICT
            ) from error
        self._require_chat_running()
        while not self._lock.acquire(timeout=0.1):
            self._require_chat_running()
        try:
            self._require_chat_running()
            launch = agent_execution.executor.launch(
                str(checkout),
                prompt,
                command,
                work_action="chat",
                zellij_session=self.zellij_session,
                group=group or target.path.rsplit("/", 1)[-1],
            )
            self._confirm_agent_pane(
                launch, f"chat agent for {project}", info_command="workdash info --all"
            )
        finally:
            self._lock.release()
        return {
            "project": project,
            "backend": target.host,
            "cwd": launch.cwd,
            "pane_title": launch.pane_title,
            "pane_id": launch.pane_id,
        }

    def _require_chat_running(self) -> None:
        if self._chat_stop.is_set():
            raise WorkdashControlError(
                "server_stopping", "The Workdash server is stopping.", status=503
            )

    def ready(self, *, scope: str, fail_unconfirmed: bool = False) -> dict[str, object]:
        """Report the ready work of a scope, ready pull requests first.

        The scope is ``owner/repo``, an issue, ``todo``, or ``any``. Work a live
        agent pane already holds is left out. Nothing is claimed or launched, and
        the dashboard is left alone.
        """

        with self._blocking("Checking ready work..."):
            readiness = self._ready(scope, fail_unconfirmed)
            result: dict[str, object] = {
                "scope": scope,
                "items": [_ready_work_payload(work) for work in readiness.items],
            }
            if readiness.blockers:
                result["blockers"] = _blockers_payload(readiness.blockers)
            return result

    def _ready(
        self,
        scope: str,
        fail_unconfirmed: bool,
        *,
        include_shared_pr_issues: bool = False,
        automerge: bool | None = None,
        panes: Sequence[dict[str, object]] | None = None,
        take_over: bool = False,
    ) -> ScopedReadyWork:
        """Return the ready work of a scope; ``panes`` overrides the live panes that claim it.

        With ``take_over``, work held only by orphaned panes — panes this server
        neither supervises, launched manually, nor deliberately left open — stays
        ready: the dispatch takes those panes over at launch instead of skipping the
        work. Active panes still hide their work.
        """

        issue = None
        if scope == "todo":
            repositories = [self.config.todo_repository]
        elif scope == "any":
            repositories = [
                *validate_repository_selectors(list(self.config.repositories)),
                self.config.todo_repository,
            ]
        elif is_repository_name(scope):
            repositories = [scope]
        else:
            reference = _ITEM_REFERENCE_RE.match(scope)
            parsed_url = parse_github_item_url(scope)
            if (reference is not None and reference["label"] not in {None, "ISSUE"}) or (
                parsed_url is not None and parsed_url.item_type == WorkItemType.PR
            ):
                raise WorkdashControlError(
                    "unsupported_item_type",
                    f"{scope!r} names a pull request; ready takes an issue as its scope.",
                    status=HTTPStatus.BAD_REQUEST,
                )
            item = self.require_item(scope)
            repositories, issue = [], (item.repo, item.number)
        try:
            readiness = self.backend.github_client.find_ready_work(
                repositories=repositories,
                issue=issue,
                github_username=self.config.github_username,
                todo_repository=self.config.todo_repository,
                include_shared_pr_issues=include_shared_pr_issues,
                **({"automerge": automerge} if automerge is not None else {}),
            )
        except RuntimeError as error:
            raise WorkdashControlError(
                "github_error",
                f"GitHub lookup for {scope!r} failed: {error}",
                status=HTTPStatus.BAD_GATEWAY,
            ) from error
        with self._lock:
            panes = self._live_panes() if panes is None else panes
            now = time.monotonic()
            if fail_unconfirmed:
                for work in readiness.items:
                    for claim in work.claims:
                        path = existing_worktree_path(self.config.workdir, claim, git=self.git)
                        if path is not None:
                            self._claimed_launch(
                                format_work_item_id(claim), path, panes, autoclose=False
                            )

            def holds_claim(path) -> bool:
                """Whether a live agent pane holds the claim on path and hides the work."""
                claiming = _agent_panes_in_worktree(panes, path)
                if take_over:
                    # A taking-over dispatch closes orphaned panes at launch, so only
                    # an active pane — supervised, released while alive, or launched
                    # manually by this server — hides ready work from it.
                    return any(self._is_active_pane(pane) for pane in claiming)
                return bool(claiming)

            # An agent launch `code` has not confirmed yet holds its worktree too.
            unclaimed = [
                work
                for work in readiness.items
                if not any(
                    (path := existing_worktree_path(self.config.workdir, claim, git=self.git))
                    is not None
                    and (
                        holds_claim(path)
                        or self._unconfirmed_launches.get(_normalized_path(path), 0.0) > now
                    )
                    for claim in work.claims
                )
            ]
        return ScopedReadyWork(unclaimed, readiness.scope_issue, readiness.blockers)

    def start_autodispatch(
        self,
        *,
        scope: str,
        group: str | None = None,
        agent: str | None = None,
        automerge: bool = False,
        _selected_pr: WorkItem | None = None,
    ) -> dict[str, object]:
        """Start an independent server-owned sequence of dispatches."""
        if (
            not isinstance(scope, str)
            or not scope.strip()
            or (group is not None and (not isinstance(group, str) or not group.strip()))
        ):
            raise WorkdashControlError(
                "bad_request",
                "Scope and any supplied group must be non-empty strings.",
                status=HTTPStatus.BAD_REQUEST,
            )
        entry = _AutodispatchSession(
            self,
            scope.strip(),
            group.strip() if group is not None else None,
            agent,
            automerge,
            selected_pr=_selected_pr,
        )
        with self._autodispatch_lock:
            identity = self._scope_identity(entry.scope)
            # A target has at most one session, so a new start replaces the old one
            # instead of leaving two sessions competing for the same work.
            for old in [
                old
                for old in self._autodispatch.values()
                if self._scope_identity(old.scope) == identity
            ]:
                old.stop(close_blocked=True)
                del self._autodispatch[old.id]
            self._autodispatch[entry.id] = entry
            entry.thread.start()
        return {**entry.snapshot(), "issue_scope": isinstance(identity, tuple)}

    def start_autodispatch_for_item(
        self, item: WorkItem, *, agent: str | None = None, automerge: bool = False
    ) -> dict[str, object] | None:
        """Start an autodispatch session scoped to the item's issue.

        An authored pull request resumes that exact PR in the scope of the issue
        it closes, picking the lowest repository name and then issue number as
        coding the pull request does. It returns None when the
        pull request closes no issue, and raises when GitHub cannot report them.

        :param WorkItem item: The dashboard item the user dispatched.
        """
        scope = format_work_item_id(item)
        selected_pr = None
        if item.kind == WorkItemKind.AUTHORED_PR:
            try:
                linked = self.backend.github_client.fetch_linked_issues_for_pull_request(
                    item.repo, item.number
                )
            except RuntimeError as error:
                raise WorkdashControlError(
                    "github_error",
                    f"GitHub lookup for {scope!r} failed: {error}",
                    status=HTTPStatus.BAD_GATEWAY,
                ) from error
            if not linked:
                return None
            repo, number = min(linked, key=lambda issue: (issue[0].lower(), issue[1]))
            scope = f"{repo}#ISSUE-{number}"
            selected_pr = item
        # A session reviews its own work, so its agent must analyze as well as code.
        if agent is None:
            analyze_agents = self.config.configured_analyze_agents()
            agent = next(
                (name for name in self.config.configured_code_agents() if name in analyze_agents),
                None,
            )
        return self.start_autodispatch(
            scope=scope,
            agent=agent,
            automerge=automerge,
            _selected_pr=selected_pr,
        )

    def retry_autodispatch(self, session_id: str) -> dict[str, object]:
        """Re-run a failed session with its own settings, PR pin included.

        The settings come from the live session, so the pull-request pin a row
        dispatch set survives and the replacement resumes the same pull request.
        The same-scope start replaces the failed session.
        """
        with self._autodispatch_lock:
            entry = self._autodispatch.get(session_id)
            if entry is None:
                raise WorkdashControlError(
                    "not_found", "Autodispatch session not found.", status=HTTPStatus.NOT_FOUND
                )
            return self.start_autodispatch(
                scope=entry.scope,
                group=entry.group,
                agent=entry.agent,
                automerge=entry.automerge,
                _selected_pr=entry.selected_pr,
            )

    def prepare_autodispatch(self, scope: str, *, take_over: bool = True) -> IssueWorkState | None:
        """Resolve an exact issue and take over ready implementation work.

        For an open PR, resumption decides whether to take over after selecting the PR.
        """

        with self._blocking("Starting autodispatch..."):
            try:
                item = self.require_item(scope)
            except WorkdashControlError:
                if take_over:
                    return None
                raise
            if item.item_type != WorkItemType.ISSUE:
                return None
            if not take_over:
                return self.backend.github_client.resolve_issue_scope(
                    item.repo, item.number, todo_repository=self.config.todo_repository
                )[0]
            item_id = format_work_item_id(item)
            # Local panes are ignored: the pane this session is about to close must not
            # hide the work it holds.
            ready = self._ready(item_id, True, panes=[])
            if ready.scope_issue and ready.scope_issue.open_pull_requests:
                return ready.scope_issue
            work = next(
                (work for work in ready.items if format_work_item_id(work.item) == item_id), None
            )
            if work is not None:
                self._close_coding_panes(
                    path
                    for claim in work.claims
                    if (path := existing_worktree_path(self.config.workdir, claim, git=self.git))
                    is not None
                )
            return ready.scope_issue

    def _close_coding_panes(self, paths: Iterable[Path]) -> None:
        paths = set(paths)
        if not paths:
            return
        live = self._live_panes()
        pane_ids = sorted(
            {pane["id"] for path in paths for pane in _agent_panes_in_worktree(live, path)}
        )
        if not pane_ids:
            return
        for pane_id in pane_ids:
            launcher.zellij.close_zellij_pane(
                self.zellij_session, launcher._format_zellij_pane_id(pane_id)
            )
        for _ in range(_LAUNCH_VISIBILITY_CHECKS):
            live = self._live_panes()
            if not any(_agent_panes_in_worktree(live, path) for path in paths):
                return
            time.sleep(_LAUNCH_VISIBILITY_INTERVAL_SECONDS)
        raise RuntimeError("Could not confirm existing coding pane was closed.")

    def _code_checkout_path(
        self, item: WorkItem, issue: WorkItem | None, head: tuple[str, str] | None
    ) -> Path | None:
        if (
            head is not None
            and issue is not None
            and issue.todo_target
            and (path := existing_worktree_path(self.config.workdir, issue, git=self.git))
            is not None
        ):
            return path
        path = existing_worktree_path(self.config.workdir, item, git=self.git)
        if path is None and head is not None:
            branch, repo = head
            return existing_worktree_for_branch(self.config.workdir, repo, branch, git=self.git)
        return path

    def _scope_identity(self, scope: str) -> tuple[str, int] | str:
        """Return the key that matches equivalent scopes, such as a todo ID and its URL.

        GitHub numbers are unique across issues and pull requests, so the repository and
        number identify the target whatever form names it.
        """

        try:
            repo, number, _, _ = self._item_target(scope)
        except WorkdashControlError:
            return scope
        return repo.lower(), number

    def refresh_autodispatch_item(self, target: str) -> tuple[list[WorkItem], Exception | None]:
        """Refresh an existing row without discovering new work."""
        identity = self._scope_identity(target)
        if isinstance(identity, str):
            return [], None
        while True:
            with self._lock:
                item = next(
                    (
                        item
                        for item in self.work_items
                        if (
                            (
                                self.config.todo_repository if item.todo_target else item.repo
                            ).lower(),
                            item.number,
                        )
                        == identity
                        and item.item_type == WorkItemType.ISSUE
                    ),
                    None,
                )
                items = ([item] if item is not None else []) + [
                    pr
                    for pr in self.work_items
                    if pr.item_type == WorkItemType.PR
                    and (
                        (pr.repo.lower() == identity[0] and identity[1] in pr.closing_issue_numbers)
                        or any(
                            (repo.lower(), number) == identity for repo, number in pr.linked_issues
                        )
                    )
                ]
            refreshed = []
            error = None
            for item in items:
                repo = self.config.todo_repository if item.todo_target else item.repo
                try:
                    fresh = self.backend.github_client.fetch_item(
                        repo,
                        item.number,
                        github_username=self.config.github_username,
                        todo_repository=self.config.todo_repository,
                    )
                    if fresh is None:
                        raise RuntimeError(f"Cannot refresh {repo}#{item.number}")
                    linked_issues = (
                        self.backend.github_client.fetch_linked_issues_for_pull_request(
                            repo, item.number
                        )
                        if item.item_type == WorkItemType.PR
                        else None
                    )
                    refreshed.append((item, repo, fresh, linked_issues))
                except Exception as exc:
                    error = exc
            with self._lock:
                if any(not any(current is item for current in self.work_items) for item in items):
                    continue
                for item, repo, fresh, linked_issues in refreshed:
                    if item.updated_at != fresh.updated_at:
                        item.analysis = None
                        item.analyzed_at = None
                    item.title = fresh.title
                    item.todo_target = fresh.todo_target
                    item.updated_at = fresh.updated_at
                    item.state = fresh.state
                    item.has_sub_issues = fresh.has_sub_issues
                    item.sub_issue_total = fresh.sub_issue_total
                    if item.kind == WorkItemKind.AUTHORED_PR:
                        item.ci_state = fresh.ci_state
                        item.review_decision = fresh.review_decision
                        item.review_requested = fresh.review_requested
                        item.has_unresolved_comments = fresh.has_unresolved_comments
                    if linked_issues is not None:
                        item.linked_issues = tuple(linked_issues)
                        item.closing_issue_numbers = tuple(
                            sorted(
                                number
                                for linked_repo, number in linked_issues
                                if linked_repo == repo
                            )
                        )
            return [item for item, _, _, _ in refreshed], error

    def completed_autodispatch_item(self, item: str | None) -> None:
        if item:
            with self._completed_autodispatch_lock:
                self._completed_autodispatch_items.add(item)

    def take_completed_autodispatch_items(self) -> set[str]:
        with self._completed_autodispatch_lock:
            items = self._completed_autodispatch_items
            self._completed_autodispatch_items = set()
            return items

    def autodispatch_sessions(self) -> list[dict[str, object]]:
        with self._autodispatch_lock:
            return [entry.snapshot() for entry in self._autodispatch.values()]

    def autodispatch_status(self, session_id: str) -> dict[str, object]:
        with self._autodispatch_lock:
            entry = self._autodispatch.get(session_id)
            return {"session": entry.snapshot() if entry else None}

    def toggle_automerge(self, session_id: str) -> bool:
        with self._autodispatch_lock:
            entry = self._autodispatch[session_id]
            with entry.lock:
                if entry.status not in {entry.Status.RUNNING, entry.Status.QUEUED}:
                    raise RuntimeError("Autodispatch session is no longer running.")
                entry.automerge = not entry.automerge
                return entry.automerge

    def stop_autodispatch(self, session_id: str, *, dismiss: bool = False) -> dict[str, object]:
        with self._autodispatch_lock:
            entry = self._autodispatch.get(session_id)
            if entry is None:
                raise WorkdashControlError(
                    "not_found", "Autodispatch session not found.", status=HTTPStatus.NOT_FOUND
                )
            entry.stop(close_blocked=True)
            if dismiss:
                with entry.lock:
                    entry.dismissed = True
            return entry.snapshot()

    def stop_autodispatch_sessions(self) -> None:
        with self._autodispatch_lock:
            for entry in self._autodispatch.values():
                entry.stop()

    def dispatch_once(
        self,
        *,
        scope: str,
        agent: str | None = None,
        group: str | None = None,
        before_launch: Callable[[str], None] | None = None,
        on_ready: Callable[[], None] | None = None,
        decompose: bool = False,
        automerge: bool | None = None,
        take_over: bool = False,
    ) -> dict[str, object]:
        """Launch at most one currently ready issue, in ready order.

        :param bool decompose: Brief the launched agent to decompose its issue into
            GitHub sub-issues. Only autodispatch sets this; no client payload can.
        :param bool take_over: Take over orphaned coding panes on the target worktree —
            panes this server neither supervises, launched manually, nor deliberately
            left open — closing them immediately before the launch and launching a
            supervised replacement. Supervised, manually launched, or deliberately
            preserved panes keep their claim. Only autodispatch sets this; no client
            payload can.
        """
        return self._dispatch_once(
            scope=scope,
            agent=agent,
            group=group,
            before_launch=before_launch,
            on_ready=on_ready,
            decompose=decompose,
            automerge=automerge,
            take_over=take_over,
        )

    def _dispatch_once(
        self,
        *,
        scope: str,
        agent: str | None = None,
        group: str | None = None,
        before_launch: Callable[[str], None] | None = None,
        on_ready: Callable[[], None] | None = None,
        decompose: bool = False,
        exclude_item_id: str | None = None,
        automerge: bool | None = None,
        resume_pull_request: Callable[[ReadyWork], dict[str, object] | None] | None = None,
        take_over: bool = False,
    ) -> dict[str, object]:
        if group is not None and (not isinstance(group, str) or not group.strip()):
            raise WorkdashControlError(
                "bad_request", "Group must be a non-empty string.", status=HTTPStatus.BAD_REQUEST
            )
        readiness = self._ready(
            scope,
            True,
            include_shared_pr_issues=True,
            automerge=automerge,
            take_over=take_over,
        )
        candidates = readiness.items
        if exclude_item_id is not None:
            candidates = [
                work for work in candidates if format_work_item_id(work.item) != exclude_item_id
            ]
        if (
            candidates
            and on_ready
            and not (readiness.scope_issue and readiness.scope_issue.blocked)
        ):
            on_ready()
        checkout_conflict = None
        for candidate in candidates:
            candidate_id = format_work_item_id(candidate.item)
            had_pull_request = candidate.pull_request is not None
            current = self._ready(candidate_id, True, automerge=automerge, take_over=take_over)
            candidate = next(
                (work for work in current.items if format_work_item_id(work.item) == candidate_id),
                None,
            )
            if candidate is None or (had_pull_request and candidate.pull_request is None):
                continue
            if resume_pull_request and candidate.pull_request and not candidate.pull_request.ready:
                try:
                    result = resume_pull_request(candidate)
                except CheckoutCloneInProgress as error:
                    checkout_conflict = error
                    continue
                if result is not None:
                    return result
                continue
            implementation = (
                candidate.pull_request.item if candidate.pull_request else candidate.item
            )
            selected_group = group or _default_group(implementation)

            def notify_before_launch(item_id: str = candidate_id) -> None:
                if before_launch:
                    before_launch(item_id)
                if on_ready:
                    on_ready()

            try:
                launch = self.code(
                    target=candidate_id,
                    agent=agent,
                    group=selected_group,
                    autostart=True,
                    autoclose=True,
                    decompose=decompose,
                    take_over=take_over,
                    include_launch_reason=True,
                    **(
                        {"before_launch": notify_before_launch} if before_launch or on_ready else {}
                    ),
                )
            except CheckoutCloneInProgress as error:
                checkout_conflict = error
                continue
            except WorkdashControlError as error:
                # The candidate's pull request can still stop needing work after the ready check.
                if error.code != "nothing_to_do":
                    raise
                continue
            if launch["status"] == "already_running":
                continue
            return {**_ready_work_payload(candidate), **launch, "group": selected_group}
        if checkout_conflict is not None:
            raise checkout_conflict
        result = {"status": "no_ready_task", "scope": scope}
        if (
            readiness.scope_issue
            and readiness.scope_issue.is_open
            and readiness.scope_issue.blocked
        ):
            item = readiness.scope_issue.item
            result["blocked_issue"] = (item.repo, item.number)
        if readiness.blockers:
            result["blockers"] = _blockers_payload(readiness.blockers)
        return result

    def pane_content(self, *, pane_id: str, full: bool = False) -> dict[str, object]:
        """Return visible or full scrollback content for a Zellij pane."""

        if not self.zellij_session:
            raise WorkdashControlError(
                "zellij_session_required",
                "Pane content requires a known Workdash Zellij session.",
                status=HTTPStatus.CONFLICT,
            )
        content = launcher.zellij.dump_zellij_pane(self.zellij_session, pane_id, full=full)
        return {"pane_id": pane_id, "content": content, "full": full}

    def pane_send(self, *, pane_id: str, data: str, raw: bool = False) -> dict[str, object]:
        """Send input to a Zellij pane, appending Enter unless raw is requested."""

        if not self.zellij_session:
            raise WorkdashControlError(
                "zellij_session_required",
                "Pane input requires a known Workdash Zellij session.",
                status=HTTPStatus.CONFLICT,
            )
        with self._lock:
            launcher.zellij.send_zellij_pane_input(self.zellij_session, pane_id, data, raw=raw)
            self.autoclose.pane_input(self.zellij_session, pane_id)
        return {"pane_id": pane_id, "raw": raw, "accepted": True}

    def pane_close(self, *, pane_id: str) -> dict[str, object]:
        """Close a Zellij pane by its ID."""

        if not self.zellij_session:
            raise WorkdashControlError(
                "zellij_session_required",
                "Pane close requires a known Workdash Zellij session.",
                status=HTTPStatus.CONFLICT,
            )
        launcher.zellij.close_zellij_pane(self.zellij_session, pane_id)
        return {"pane_id": pane_id, "accepted": True}

    @contextmanager
    def _blocking(self, message: str) -> Iterator[None]:
        """Tell the dashboard which operation is holding it until the block exits.

        :param str message: The operation the dashboard reports to the user.
        """

        with self._busy_lock:
            self._busy.append(message)
        try:
            yield
        finally:
            with self._busy_lock:
                self._busy.remove(message)

    def _notify_items_changed(self) -> None:
        if self.items_changed_callback is not None:
            self.items_changed_callback()

    def _analyze_item(
        self, item: WorkItem, *, tool: str, prefer_cache: bool, group: str
    ) -> str | None:
        if prefer_cache:
            cached_path = self.backend.analyze_item(item, tool="cached")
            if cached_path is not None:
                return cached_path
        if tool == "cached":
            return None
        if not self.zellij_session:
            raise WorkdashControlError(
                "zellij_session_required",
                "Analysis requires a known Workdash Zellij session.",
                status=HTTPStatus.CONFLICT,
            )
        with analysis_worktree(
            self.config.workdir,
            item,
            git=self.git,
            github_client=self.backend.github_client,
            todo_repository=self.config.todo_repository,
        ) as cwd:
            return self.backend.analyze_item(
                item, tool=tool, cwd=cwd, zellij_session=self.zellij_session, group=group
            )

    def analysis_url(self, item: WorkItem) -> str:
        """Return the HTTP URL serving the item's cached analysis."""

        return _analysis_http_url(item, self.primary_address)

    def pin_item_worktree(self, item: WorkItem, stack: ExitStack) -> tuple[Path, int] | None:
        """Pin the item's existing checkout until the caller closes the stack."""
        return cast(
            "tuple[Path, int] | None",
            existing_worktree_path(self.config.workdir, item, pinned=stack, git=self.git),
        )

    def require_item(self, target: str) -> WorkItem:
        """Resolve an explicit target, fetching it from GitHub when the dashboard lacks it.

        The fetched item never joins the dashboard: what the dashboard shows is a
        presentation choice, not a limit on which items can be acted on.
        """

        repo, number, item_type, targeted_todo = self._item_target(target)
        with self._lock:
            item = next(
                (item for item in self.work_items if (item.repo, item.number) == (repo, number)),
                None,
            )
        if item is None or (targeted_todo and item.todo_target is None):
            try:
                item = self.backend.github_client.fetch_item(
                    repo,
                    number,
                    github_username=self.config.github_username,
                    todo_repository=self.config.todo_repository,
                )
            except RuntimeError as error:
                raise WorkdashControlError(
                    "github_error",
                    f"GitHub lookup for {target!r} failed: {error}",
                    status=HTTPStatus.BAD_GATEWAY,
                ) from error
            if item is not None:
                item.analysis = self.backend.analysis_cache.load_analysis(item)
                item.analyzed_at = self.backend.analysis_cache.load_analysis_date(item)
        if item is None or (targeted_todo and format_work_item_id(item) != target):
            raise WorkdashControlError(
                "unknown_item",
                f"No accessible GitHub issue or pull request matches {target!r}.",
                status=HTTPStatus.NOT_FOUND,
            )
        if item.item_type != item_type:
            raise WorkdashControlError(
                "unsupported_item_type",
                format_item_kind_hint(item.repo, number, item.item_type),
                status=HTTPStatus.BAD_REQUEST,
            )
        return item

    def _item_target(self, target: str) -> tuple[str, int, WorkItemType, bool]:
        """Resolve a target to its repository, number, type, and whether it is a todo."""

        reference = parse_item_target(target)
        if reference is not None:
            repo, number, item_type, targeted_todo = reference
            return (
                self.config.todo_repository if targeted_todo else repo,
                number,
                item_type or WorkItemType.ISSUE,
                targeted_todo,
            )
        raise WorkdashControlError(
            "invalid_target",
            f"{target!r} is not a Workdash item ID, an owner/repo#NUMBER issue, "
            "or a GitHub issue or pull request URL.",
            status=HTTPStatus.BAD_REQUEST,
        )

    def _live_panes(self) -> list[dict[str, object]]:
        """Return the Zellij panes, failing closed when they cannot be read."""

        if not self.zellij_session:
            raise WorkdashControlError(
                "zellij_session_required",
                "Coding agents need a known Workdash Zellij session to check for running agents.",
                status=HTTPStatus.CONFLICT,
            )
        try:
            return launcher.zellij.list_workdash_panes(self.zellij_session)
        except RuntimeError as error:
            raise WorkdashControlError(
                "zellij_unavailable",
                f"Cannot check for running coding agents: {error}",
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            ) from error

    def _unusable_agent_error(self, agent: str, action: str, command: str) -> WorkdashControlError:
        """Explain why an agent cannot perform an action: unknown name or missing command."""
        if agent not in self.config.agents:
            return WorkdashControlError(
                "unknown_agent",
                f"Agent {agent!r} is not configured.",
                status=HTTPStatus.BAD_REQUEST,
            )
        return WorkdashControlError(
            "unsupported_agent",
            f"Agent {agent!r} cannot {action}: it has no {command} command.",
            status=HTTPStatus.BAD_REQUEST,
        )

    def get_terminal_panes_for_item(self, item: WorkItem) -> list[dict[str, object]]:
        """Return live terminal panes working in the item's worktree, in Zellij's listing order.

        Callers reuse the first listed pane.
        """
        worktree = existing_worktree_path(self.config.workdir, item, git=self.git)
        if worktree is None and self.zellij_session:
            repo, branch = worktree_branch(item, github_client=self.backend.github_client)
            worktree = existing_worktree_for_branch(self.config.workdir, repo, branch, git=self.git)
        if worktree is None or not self.zellij_session:
            return []
        item_id = format_work_item_id(item)
        item_by_cwd = {_normalized_path(worktree): item_id}
        terminal_title = _zellij_pane_name_for_work_action("terminal", str(worktree))
        workdir_root = _normalized_path(self.config.workdir) + os.sep
        panes = []
        for pane in self._live_panes():
            if not is_live_zellij_pane(pane):
                continue
            title = str(pane.get("title") or "")
            if title.startswith(("code_", "diff_")):
                continue
            if title != terminal_title and not is_zellij_shell_pane(pane):
                continue
            payload = _pane_payload(self.zellij_session, pane, item_by_cwd, kind="terminal")
            # A Workdash terminal keeps its launch title when its shell changes
            # directory, so a title match outside the workdir is still ours.
            # Anything under the workdir belongs to a worktree, so it needs its
            # cwd to match.
            cwd = pane.get("pane_cwd")
            outside_workdir = isinstance(cwd, str) and not _normalized_path(cwd).startswith(
                workdir_root
            )
            if payload["item"] == item_id or (title == terminal_title and outside_workdir):
                panes.append(payload)
        return panes

    def focus_pane(self, pane_id: str) -> None:
        """Focus a Zellij pane by its ID.

        Raises RuntimeError if the focus command fails.
        """
        if not self.zellij_session:
            raise RuntimeError("No Zellij session available for focusing panes.")
        launcher.zellij.focus_zellij_pane(self.zellij_session, pane_id)


def format_work_item_id(item: WorkItem) -> str:
    """Return the copy/paste identifier accepted by work-item commands."""

    if item.todo_target is not None:
        return format_targeted_todo_id(display_repo(item), item.number)
    item_type = format_type_label(item).removesuffix("+")
    return f"{item.repo}#{item_type}-{item.number}"


def format_short_item_label(value: str) -> str:
    """Shorten a work-item URL or ID to a compact label for narrow displays."""

    parsed = parse_github_item_url(value)
    if parsed and parsed.item_type == WorkItemType.ISSUE:
        return f"{parsed.repo}#{parsed.number}"
    return re.sub(
        r"#(?:ISSUE-)?(\d+)$",
        lambda match: f"#{int(match.group(1))}",
        value,
        flags=re.IGNORECASE,
    )


def format_targeted_todo_id(repo: str, number: int) -> str:
    """Return the identifier of the targeted todo in ``repo`` numbered ``number``.

    A targeted todo is listed under its target, so the ID is marked to never
    collide with the target's own issue of the same number.
    """

    return f"{repo}#ISSUE-WT{number}"


def show_config_payload(config: WorkdashConfig, *, address: tuple[str, int]) -> dict[str, object]:
    host, port = address
    return {
        "agents": {
            "analyze": config.configured_analyze_agents(),
            "code": config.configured_code_agents(),
        },
        "editors": config.configured_editors(),
        "server": {"host": host, "port": port},
    }


def _analysis_http_url(item: WorkItem, address: tuple[str, int]) -> str:
    """Return the absolute HTTP URL serving ``item``'s cached analysis markdown."""

    host, port = address
    return f"http://{host}:{port}{AnalysisCache.build_analysis_url_path(item)}"


def _work_items_payload(
    work_items: Sequence[WorkItem],
    suggestion_markers: SuggestionMarkers,
    address: tuple[str, int],
) -> dict[str, object]:
    items = []
    for item in sorted(work_items, key=lambda entry: entry.updated_at, reverse=True):
        items.append(
            {
                "id": format_work_item_id(item),
                "type": item.item_type.value,
                "display_type": format_type_label(item),
                "kind": item.kind.value,
                "repo": display_repo(item),
                "number": item.number,
                "title": item.title,
                "url": item.url,
                "created_at": item.created_at.isoformat(),
                "updated_at": item.updated_at.isoformat(),
                "suggested": bool(
                    suggestion_markers.get((item.item_type, item.repo, item.number), "")
                ),
                "analysis_available": item.analysis is not None,
                "analysis_url": (
                    _analysis_http_url(item, address) if item.analysis is not None else None
                ),
            }
        )
    return {"items": items}


def _blockers_payload(
    blockers: tuple[tuple[str, tuple[str, ...]], ...],
) -> list[dict[str, object]]:
    """Format the open blockers of a scope with no ready work for API clients."""
    return [{"issue": issue, "blocked_by": list(refs)} for issue, refs in blockers]


def _ready_work_payload(work: ReadyWork) -> dict[str, object]:
    item, pull_request = work.item, work.pull_request
    payload: dict[str, object] = {
        "id": format_work_item_id(item),
        "type": item.item_type.value,
        "repo": display_repo(item),
        "number": item.number,
        "title": item.title,
        "url": item.url,
        "created_at": item.created_at.isoformat(),
        "action": work.action,
        "reasons": list(work.reasons),
        "issue_id": format_work_item_id(item),
        "issue_url": item.url,
    }
    if pull_request is not None:
        payload |= {
            "pr_id": format_work_item_id(pull_request.item),
            "pr_url": pull_request.item.url,
            "pr_head_sha": pull_request.head_sha,
            "base_ref": pull_request.base_ref,
            "base_head_sha": pull_request.base_head_sha,
            "mergeability": pull_request.mergeability,
            "ci_status": pull_request.ci_status,
            "failing_checks": list(pull_request.failing_checks),
            "feedback": [
                {
                    "kind": feedback.kind,
                    "author": feedback.author,
                    "url": feedback.url,
                    "created_at": feedback.created_at.isoformat(),
                }
                for feedback in pull_request.feedback
            ],
        }
    return payload


def _pane_info_payload(
    session: str,
    workdir: str | None,
    work_items: Sequence[WorkItem],
    *,
    git: GitHelper,
    include_all_panes: bool = False,
    include_shared_items: bool = False,
) -> dict[str, object]:
    item_by_cwd = {}
    checkouts_by_title = {}
    if workdir is not None:
        for item in work_items:
            item_path = existing_worktree_path(workdir, item, git=git)
            if item_path is not None:
                root, item_id = _normalized_path(item_path), format_work_item_id(item)
                item_by_cwd[root] = item_id
                title = _zellij_pane_name_for_work_action("code", os.fspath(item_path))
                checkouts_by_title.setdefault(title, set()).add((root, item_id, item.url))
    panes = []
    for pane in launcher.zellij.list_workdash_panes(session):
        if _is_workdash_work_pane(pane):
            title = str(pane["title"])
            agent = title.startswith("code_")
            payload = _pane_payload(session, pane, {} if agent else item_by_cwd)
            if agent and isinstance(pane.get("id"), int):
                # An agent can change directory into an unrelated checkout.
                matches = checkouts_by_title.get(title, ())
                if len(matches) == 1:
                    _, payload["item"], payload["item_url"] = next(iter(matches))
                elif include_shared_items and len({root for root, _, _ in matches}) == 1:
                    payload["items"] = [
                        {"id": item_id, "url": url}
                        for _, item_id, url in sorted(matches, key=lambda match: match[1])
                    ]
            panes.append(payload)
        elif include_all_panes and is_live_zellij_pane(pane):
            panes.append(
                _pane_payload(
                    selected_session=session,
                    pane=pane,
                    item_by_cwd={},
                    kind="unknown",
                )
            )
    return {"session": session, "panes": panes}


def _validate_group(group: str | None) -> None:
    if group is not None and (not isinstance(group, str) or not group.strip()):
        raise WorkdashControlError(
            "bad_request", "Group must be a non-empty string.", status=HTTPStatus.BAD_REQUEST
        )


def _is_forge_item_path(backend: str, path: str) -> bool:
    """Reject forge item pages without treating nested GitLab namespaces as items."""
    return bool(
        re.search(r"/-/(?:issues|merge_requests)/\d+(?:/|$)", path)
        or (
            backend == "codeberg.org" and re.match(r"[^/]+/[^/]+/(?:issues|pulls)/\d+(?:/|$)", path)
        )
    )


def _default_group(item: WorkItem) -> str:
    """The Zellij tab that groups the panes of the item's code repository."""

    return display_repo(item).rsplit("/", 1)[-1]


def _is_workdash_work_pane(pane: dict[str, object]) -> bool:
    if not is_live_zellij_pane(pane):
        return False
    title = pane.get("title")
    return isinstance(title, str) and (title.startswith("code_") or title.startswith("terminal_"))


def _pane_payload(
    selected_session: str,
    pane: dict[str, object],
    item_by_cwd: dict[str, str],
    *,
    kind: str | None = None,
) -> dict[str, object]:
    title = str(pane.get("title") or "")
    pane_id = pane.get("id")
    kind = kind or ("agent" if title.startswith("code_") else "terminal")
    cwd = pane.get("pane_cwd")
    mapped_item = None
    if isinstance(cwd, str) and cwd:
        normalized_cwd = _normalized_path(cwd)
        matches = [
            (root, item_id)
            for root, item_id in item_by_cwd.items()
            if normalized_cwd == root or normalized_cwd.startswith(root + os.sep)
        ]
        if matches:
            mapped_item = max(matches, key=lambda match: len(match[0]))[1]
    state = pane.get("state")
    if not isinstance(state, str) or not state:
        state = "exited" if pane.get("exited") is True else "running"
    return {
        "session": selected_session,
        "tab_id": pane.get("tab_id"),
        "tab_name": pane.get("tab_name"),
        "pane_id": launcher._format_zellij_pane_id(pane_id),
        "title": title,
        "cwd": cwd,
        "command": pane.get("pane_command") or pane.get("terminal_command"),
        "kind": kind,
        "state": state,
        "exited": pane.get("exited"),
        "focused": pane.get("is_focused"),
        "floating": pane.get("is_floating"),
        "item": mapped_item or "unknown",
    }


def _normalized_path(path: os.PathLike[str] | str) -> str:
    return os.path.realpath(os.path.expanduser(os.fspath(path)))


def _agent_panes_in_worktree(
    panes: Sequence[dict[str, object]], worktree: os.PathLike[str] | str
) -> list[dict[str, object]]:
    """Return the live agent panes holding the claim on ``worktree``, lowest pane ID first.

    Only the launch title ties a pane to its worktree: an agent may change directory
    into another worktree, and Zellij keeps the launch title even when it sets its own.
    """

    title = _zellij_pane_name_for_work_action("code", os.fspath(worktree))
    claiming = []
    for pane in panes:
        if not _is_workdash_work_pane(pane) or pane.get("title") != title:
            continue
        if not isinstance(pane.get("id"), int):
            # A pane that cannot be named can neither be reused nor ruled out.
            raise WorkdashControlError(
                "zellij_unavailable",
                f"Zellij reported a live agent pane in {worktree} without a pane ID.",
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        claiming.append(pane)
    return sorted(claiming, key=lambda pane: pane["id"])
