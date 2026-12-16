"""Local server-backed control surface for Workdash."""

from __future__ import annotations

import base64
import http.client
import json
import logging
import mimetypes
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from importlib.metadata import version
from ipaddress import IPv4Address, ip_address, ip_network
from pathlib import Path
from socketserver import BaseServer
from uuid import uuid4
from wsgiref.simple_server import make_server

from . import agent_execution, launcher
from .analysis_cache import AnalysisCache
from .autoclose import AutocloseSupervisor
from .autodispatch import _AutodispatchSession, _ResumedPullRequestTarget
from .backend import IncludeResult, SuggestionMarkers, WorkdashBackend, compute_suggestion_markers
from .birdview import DEFAULT_TOP, FORMATS, birdview
from .config import WorkdashConfig
from .editors import BRANCHDIFF_EDITOR
from .git import GitHelper, is_repository_name, is_todo_target
from .github_client import parse_github_item_url
from .launcher import (
    ZellijPaneLaunch,
    _zellij_pane_name_for_work_action,
    is_live_zellij_pane,
    is_zellij_shell_pane,
    launch_terminal_context,
    prepare_launch_agent_prompt,
)
from .log_diagnostics import safe_error
from .models import (
    REVIEW_KINDS,
    WorkItem,
    WorkItemKind,
    WorkItemType,
    display_repo,
    format_type_label,
)
from .prompt_templates import render_prompt
from .repo_resolver import dashboard_items, validate_repository_selectors
from .repo_worktree import (
    PullRequestCheckout,
    analysis_worktree,
    ensure_worktree,
    existing_worktree_for_branch,
    existing_worktree_path,
    get_merge_base,
    select_pull_request_checkout,
    verify_pr_checkout,
    worktree_branch,
    worktree_path,
)
from .review import review_pull_request
from .work_instruction import NOTHING_TO_DO, autostart_briefing
from .work_state import IssueWorkState, PullRequestWorkState, ReadyWork, ScopedReadyWork

logger = logging.getLogger(__name__)

SERVER_HOST = "127.0.0.1"
SERVER_PORT = 8765
SERVER_URL = f"http://{SERVER_HOST}:{SERVER_PORT}"
# Every successful server start appends to this diagnostic log.
SERVER_LOG_PATH = Path.home() / ".config" / "workdash" / "workdash.log"
# These loggers explain background supervision, so the server records them at INFO.
_LOGGED_LOGGERS = (
    "workdash.autodispatch",
    "workdash.control",
    "workdash.autoclose",
    "workdash.github_client",
)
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
# A dashboard answers its info request quickly, and a probe runs before every
# dashboard start, so it retries once and never waits long.
_DASHBOARD_PROBE_ATTEMPTS = 2
_DASHBOARD_PROBE_RETRY_SECONDS = 0.5
_DASHBOARD_PROBE_TIMEOUT_SECONDS = 2.0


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


def server_address(value: str | None = None) -> tuple[str, int]:
    """Resolve a control address, applying the environment default when omitted."""
    label = "WORKDASH_HOST" if value is None else "--host"
    value = os.environ.get("WORKDASH_HOST", SERVER_HOST) if value is None else value
    host, separator, port = value.partition(":")
    if (
        not host
        or any(c.isspace() or c in "/@?#[]" for c in host)
        or (separator and (not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535))
    ):
        raise ValueError(f"Invalid {label} {value!r}: expected HOST or HOST:PORT")
    if label == "WORKDASH_HOST":
        try:
            IPv4Address(host)
        except ValueError as error:
            raise ValueError(
                f"Invalid {label} {value!r}: expected IPv4 address or IPv4:PORT"
            ) from error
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
        items_changed_callback: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self.work_items = list(work_items)
        self.suggestion_markers = dict(suggestion_markers)
        self.zellij_session = zellij_session
        self.version = version("workdash")
        host, port = server_address()
        self.addresses = [f"{host}:{port}"]
        self.items_changed_callback = items_changed_callback
        self._lock = threading.RLock()
        self._todo_lock = threading.Lock()
        # Normalized worktree path -> monotonic deadline of an unconfirmed agent launch.
        self._unconfirmed_launches: dict[str, float] = {}
        self._git = GitHelper()
        self.autoclose = AutocloseSupervisor(
            config=config,
            lock=self._lock,
            git=self._git,
            github_client=getattr(backend, "github_client", None),
        )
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
            payload = _work_items_payload(visible_items, self.suggestion_markers)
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
            return {
                "session": self.zellij_session,
                "addresses": self.addresses,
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

        return show_config_payload(self.config)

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
                resolved = self._require_item(reference)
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
        blocked, blocker = self._require_item(issue), self._require_item(blocked_by)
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
        item = self._require_item(target)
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
        item = self._require_item(target) if isinstance(target, str) else target.pr
        if item.item_type == WorkItemType.ISSUE:
            linked = self.backend.github_client.linked_open_pull_request(item)
            if linked is None:
                return {"status": "nothing_to_review", "item_id": format_work_item_id(item)}
            item = self._require_item(f"{linked[0]}#PR-{linked[1]}")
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
                            if self.git.has_unpublished_work(review_cwd, state.head_sha):
                                raise RuntimeError("Checkout contains unpublished work.")
                            status = subprocess.run(
                                ["git", "status", "--porcelain", "--ignored"],
                                cwd=review_cwd,
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                            if status.stdout:
                                logger.info("Review checkout preserved at %s", review_cwd)
                                return
                            subprocess.run(
                                ["git", "worktree", "remove", review_cwd],
                                cwd=cwd,
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                        except Exception as error:
                            raise RuntimeError(
                                f"Review checkout preserved for recovery at {review_cwd}: {error}"
                            ) from error
                        os.rmdir(directory)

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
                    if self.git.has_unpublished_work(review_cwd, state.head_sha):
                        raise RuntimeError(
                            "Review worktree has unpublished work or does not match the pull request head."
                        )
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
        """

        return self._code(
            target=target,
            agent=agent,
            autostart=autostart,
            group=group,
            autoclose=autoclose,
            decompose=decompose,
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
            item = self._require_item(target)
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

        if autostart and resumed is None and (claimed := existing_claim(item, item_id)) is not None:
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
        with self._lock:
            panes = self._live_panes()
            # Reuse a live agent before updating its checkout.
            if resumed:
                selection = self._select_resumed_checkout(resumed)
                for path in selection.claim_paths:
                    if claimed := self._claimed_launch(item_id, path, panes, autoclose=autoclose):
                        return claimed
                repo_path = selection.prepare(github_client=self.backend.github_client)
            else:
                repo_path = self._code_checkout_path(item, analysis_item, selected_head)
                if repo_path is not None:
                    if claimed := self._claimed_launch(
                        item_id, repo_path, panes, autoclose=autoclose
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
            claimed = self._claimed_launch(item_id, repo_path, panes, autoclose=autoclose)
            if claimed is not None:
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
            )
            return self._launch_coding_pane(
                item,
                item_id,
                repo_path,
                prompt,
                agent=selected_agent,
                group=group,
                autoclose=autoclose,
                launch_reason=launch_reason if autostart and include_launch_reason else None,
            )

    def edit(self, *, target: str, editor: str | None = None) -> dict[str, object]:
        """Open a configured editor on an explicit target's worktree.

        An authored PR with a linked issue resolves to that issue before choosing a
        checkout, except for branchdiff, which diffs the PR's own branch in the PR's
        worktree. The item's existing worktree is reused when there is one.
        Editors never hold the worktree claim: a pane editor opens in the active
        Zellij session, a non-pane editor launches directly.
        """

        item = self._require_item(target)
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
        take_over: bool,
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
            if take_over:
                self._close_coding_panes([checkout])
            if claim := self._find_resumed_work_claim(item_id, selection.claim_paths):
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
            yield checkout, self._find_resumed_work_claim(format_work_item_id(target.issue), paths)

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
        self, item_id: str, paths: tuple[Path, ...]
    ) -> dict[str, object] | None:
        """Check candidate checkouts using one pane listing, under the session lock."""
        if paths:
            panes = self._live_panes()
            for path in paths:
                if claim := self._claimed_launch(item_id, path, panes, autoclose=True):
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
            **({"group": group} if group is not None else {}),
        )
        for check in range(_LAUNCH_VISIBILITY_CHECKS):
            if check:
                time.sleep(_LAUNCH_VISIBILITY_INTERVAL_SECONDS)
            listed = self._live_panes()
            pane = launcher.find_zellij_pane(listed, launch.pane_id)
            if pane is not None and pane.get("title") == launch.pane_title:
                if launcher.is_live_zellij_pane(pane):
                    break
                del self._unconfirmed_launches[launch_key]
                raise WorkdashControlError(
                    "agent_exited",
                    f"The coding agent for {item_id} exited right after launch in pane "
                    f"{launch.pane_id}; check the agent command.",
                )
        else:
            raise WorkdashControlError(
                "launch_unconfirmed",
                f"Launched a coding agent for {item_id}, but its pane did not appear in "
                "Zellij; check `workdash info` before retrying.",
                status=HTTPStatus.CONFLICT,
            )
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
        return launched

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
        return self._require_item(f"{repo}#ISSUE-{number}")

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

    def terminal(self, *, target: str) -> dict[str, object]:
        """Open a terminal for an explicit target."""

        item = self._require_item(target)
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
            )
            return {
                "item_id": item_id,
                "session": launch.session or self.zellij_session,
                "cwd": launch.cwd,
                "pane_title": launch.pane_title,
                "pane_id": launch.pane_id,
            }

    def ready(self, *, scope: str, fail_unconfirmed: bool = False) -> dict[str, object]:
        """Report the ready work of a scope, ready pull requests first.

        The scope is ``owner/repo``, an issue, ``todo``, or ``any``. Work a live
        agent pane already holds is left out. Nothing is claimed or launched, and
        the dashboard is left alone.
        """

        with self._blocking("Checking ready work..."):
            return {
                "scope": scope,
                "items": [
                    _ready_work_payload(work) for work in self._ready(scope, fail_unconfirmed).items
                ],
            }

    def _ready(
        self,
        scope: str,
        fail_unconfirmed: bool,
        *,
        include_shared_pr_issues: bool = False,
        automerge: bool | None = None,
        panes: Sequence[dict[str, object]] | None = None,
    ) -> ScopedReadyWork:
        """Return the ready work of a scope; ``panes`` overrides the live panes that claim it."""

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
            item = self._require_item(scope)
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
            # An agent launch `code` has not confirmed yet holds its worktree too.
            unclaimed = [
                work
                for work in readiness.items
                if not any(
                    (path := existing_worktree_path(self.config.workdir, claim, git=self.git))
                    is not None
                    and (
                        _agent_panes_in_worktree(panes, path)
                        or self._unconfirmed_launches.get(_normalized_path(path), 0.0) > now
                    )
                    for claim in work.claims
                )
            ]
        return ScopedReadyWork(unclaimed, readiness.scope_issue)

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
            scope=scope, agent=agent, automerge=automerge, _selected_pr=selected_pr
        )

    def prepare_autodispatch(self, scope: str, *, take_over: bool = True) -> IssueWorkState | None:
        """Resolve an exact issue and take over ready implementation work.

        For an open PR, resumption decides whether to take over after selecting the PR.
        """

        with self._blocking("Starting autodispatch..."):
            try:
                item = self._require_item(scope)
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
                if entry.status != entry.Status.RUNNING:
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
    ) -> dict[str, object]:
        """Launch at most one currently ready issue, in ready order.

        :param bool decompose: Brief the launched agent to decompose its issue into
            GitHub sub-issues. Only autodispatch sets this; no client payload can.
        """
        return self._dispatch_once(
            scope=scope,
            agent=agent,
            group=group,
            before_launch=before_launch,
            on_ready=on_ready,
            decompose=decompose,
            automerge=automerge,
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
        for candidate in candidates:
            candidate_id = format_work_item_id(candidate.item)
            had_pull_request = candidate.pull_request is not None
            current = self._ready(candidate_id, True, automerge=automerge)
            candidate = next(
                (work for work in current.items if format_work_item_id(work.item) == candidate_id),
                None,
            )
            if candidate is None or (had_pull_request and candidate.pull_request is None):
                continue
            if resume_pull_request and candidate.pull_request and not candidate.pull_request.ready:
                result = resume_pull_request(candidate)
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
                    include_launch_reason=True,
                    **(
                        {"before_launch": notify_before_launch} if before_launch or on_ready else {}
                    ),
                )
            except WorkdashControlError as error:
                # The candidate's pull request can still stop needing work after the ready check.
                if error.code != "nothing_to_do":
                    raise
                continue
            if launch["status"] == "already_running":
                continue
            return {**_ready_work_payload(candidate), **launch, "group": selected_group}
        result = {"status": "no_ready_task", "scope": scope}
        if (
            readiness.scope_issue
            and readiness.scope_issue.is_open
            and readiness.scope_issue.blocked
        ):
            item = readiness.scope_issue.item
            result["blocked_issue"] = (item.repo, item.number)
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
        """Return the HTTP URL under which this item's analysis markdown is served."""

        return _analysis_http_url(item)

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

    def _require_item(self, target: str) -> WorkItem:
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


class WorkdashControlServer:
    """Background HTTP listeners for a server-backed Workdash session."""

    def __init__(
        self, session: WorkdashSession, *, listeners: Sequence[tuple[str, Sequence[str]]] = ()
    ) -> None:
        self._session = session
        self._listeners = listeners
        host, port = server_address()
        self._session.addresses = [
            f"{address}:{port}"
            for address in dict.fromkeys([host, *(address for address, _ in listeners)])
        ]
        self._httpds: list[BaseServer] = []
        self._threads: list[threading.Thread] = []
        self._log_handler: logging.Handler | None = None
        self._log_levels: dict[str, int] = {}

    def start(self) -> None:
        """Bind every listener before serving the shared JSON API."""

        primary_host, port = server_address()
        accepted_ips = {
            "127.0.0.1",
            primary_host,
            *(ip for _host, ips in self._listeners for ip in ips),
        }
        host = primary_host
        try:
            app = _source_and_header_guarded_wsgi_app(
                _make_turbogears_app(self._session),
                accepted_ips,
                server_version=self._session.version,
            )
            for host in [
                primary_host,
                *(host for host, _ips in self._listeners if host != primary_host),
            ]:
                httpd = make_server(host, port, app)
                self._httpds.append(httpd)
                if ip_address(httpd.server_address[0]).is_unspecified:
                    raise OSError("Wildcard listener binds are not allowed")
        except OSError as error:
            self.stop()
            raise RuntimeError(
                f"Cannot bind Workdash server at {host}:{port}: {error}. "
                "Check for another Workdash server or change WORKDASH_HOST."
            ) from error
        log_path = SERVER_LOG_PATH
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
            self._log_handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
            for name in _LOGGED_LOGGERS:
                logged = logging.getLogger(name)
                self._log_levels[name] = logged.level
                logged.setLevel(logging.INFO)
                logged.addHandler(self._log_handler)
        except OSError as error:
            self.stop()
            raise RuntimeError(
                f"Cannot write the Workdash server log at {log_path}: {error}. "
                "Check that the directory is writable."
            ) from error
        for httpd in self._httpds:
            thread = threading.Thread(
                target=httpd.serve_forever,
                name="workdash-control-server",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        self._session.autoclose.start()

    def stop(self) -> None:
        self._session.autoclose.stop()
        for httpd in self._httpds[: len(self._threads)]:
            httpd.shutdown()
        self._session.stop_autodispatch_sessions()
        if self._log_handler is not None:
            for name in _LOGGED_LOGGERS:
                logged = logging.getLogger(name)
                logged.removeHandler(self._log_handler)
                logged.setLevel(self._log_levels.get(name, logging.NOTSET))
            self._log_levels.clear()
            self._log_handler.close()
            self._log_handler = None
        for httpd in self._httpds:
            httpd.server_close()
        for thread in self._threads:
            thread.join()
        self._httpds.clear()
        self._threads.clear()


class WorkdashControlClient:
    """HTTP client used by thin CLI commands."""

    def __init__(self, host: str | None = None) -> None:
        selected_host, port = server_address(host)
        self._address = f"{selected_host}:{port}"

    def request(
        self,
        endpoint: str,
        payload: dict[str, object] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        return _dashboard_api_result(self._address, endpoint, payload, timeout=timeout)

    def dashboard_session(self, *, timeout: float | None = None) -> str:
        """Ask the dashboard at this address which Zellij session it serves."""
        session = self.request("info", {"panes": "none"}, timeout=timeout).get("session")
        if not isinstance(session, str) or not session:
            raise WorkdashControlError(
                "invalid_response",
                f"Workdash server at {self._address} did not report a Zellij session.",
            )
        return session

    def start_autodispatch(
        self,
        scope: str,
        *,
        agent: str | None = None,
        group: str | None = None,
        automerge: bool = False,
    ) -> dict[str, object] | None:
        """Start a session and await an issue's first check, or None if it disappears."""
        payload: dict[str, object] = {"scope": scope, "agent": agent}
        if group is not None:
            payload["group"] = group
        if automerge:
            payload["automerge"] = True

        result = self.request("autodispatch", payload)
        if result.pop("issue_scope", False):
            session_id = result["id"]
            while not result["initial_check_complete"]:
                time.sleep(0.1)
                result = self.request("autodispatch_status", {"id": session_id})["session"]
                if result is None:
                    return None
        return result


def probe_dashboard_session(address: str) -> str | None:
    """Ask the server at ``address`` which Zellij session its dashboard serves.

    ``None`` means nothing listens at that address. An answer that is not a Workdash
    dashboard, or no answer at all, raises ``WorkdashControlError`` so callers never
    mistake an inconclusive probe for a missing dashboard.

    :param str address: ``HOST:PORT`` to ask.
    """

    client = WorkdashControlClient(address)
    for attempt in range(1, _DASHBOARD_PROBE_ATTEMPTS + 1):
        try:
            return client.dashboard_session(timeout=_DASHBOARD_PROBE_TIMEOUT_SECONDS)
        except WorkdashControlError as error:
            if error.code == "server_unreachable":
                return None
            if error.code == "version_mismatch":
                raise
            if attempt == _DASHBOARD_PROBE_ATTEMPTS:
                raise
            time.sleep(_DASHBOARD_PROBE_RETRY_SECONDS)


def _is_loopback_address(address: str) -> bool:
    """Return whether a ``HOST:PORT`` address names the local machine."""
    host = address.rsplit(":", 1)[0]
    if host in ("localhost", "::1"):
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _dashboard_api_result(
    address: str,
    endpoint: str,
    payload: dict[str, object] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, object]:
    """POST to a dashboard endpoint and return its envelope result.

    Transport, HTTP, and envelope failures become ``WorkdashControlError``, so no
    caller mistakes another server for a dashboard. Workdash is designed for
    localhost, LAN, or Tailscale use only — never through an internet proxy — so
    a request to a loopback address bypasses any environment proxy. A redirect
    is always an error: the dashboard API never redirects.
    """

    request = urllib.request.Request(
        f"http://{address}/api/v0/{endpoint}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Workdash": version("workdash"),
        },
        method="POST",
    )
    open_url = (
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        if _is_loopback_address(address)
        else urllib.request.urlopen
    )
    # A reply cut short is translated outermost, so it also covers an error reply that
    # is cut short while its own body is read.
    try:
        try:
            with open_url(request, timeout=timeout) as response:
                if response.geturl() != request.full_url:
                    raise WorkdashControlError(
                        "invalid_response", "Workdash server redirected the request."
                    )
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            with error:
                api_error = _client_error_from_body(error)
            raise WorkdashControlError(
                api_error.code,
                f"Workdash server at {address}: {api_error}",
                status=api_error.status,
            ) from error
    except http.client.HTTPException as error:
        raise WorkdashControlError(
            "invalid_response",
            f"Workdash server at {address} returned an incomplete or invalid HTTP reply.",
        ) from error
    except OSError as error:
        if isinstance(getattr(error, "reason", error), ConnectionRefusedError):
            raise WorkdashControlError(
                "server_unreachable",
                f"No Workdash server is reachable at {address}. Start one with `workdash`.",
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            ) from error
        # Anything short of a refusal may still be a dashboard that is slow to answer.
        raise WorkdashControlError(
            "server_unresponsive",
            f"The server at {address} did not answer.",
            status=HTTPStatus.SERVICE_UNAVAILABLE,
        ) from error
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as error:
        raise WorkdashControlError(
            "invalid_response", f"Workdash server at {address} returned invalid JSON: {error.msg}"
        ) from error
    if not isinstance(envelope, dict) or envelope.get("ok") is not True:
        raise WorkdashControlError(
            "invalid_response", f"Workdash server at {address} returned an invalid response."
        )
    result = envelope.get("result")
    if not isinstance(result, dict):
        raise WorkdashControlError(
            "invalid_response", f"Workdash server at {address} result was not an object."
        )
    return result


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


def show_config_payload(config: WorkdashConfig) -> dict[str, object]:
    host, port = server_address()
    return {
        "agents": {
            "analyze": config.configured_analyze_agents(),
            "code": config.configured_code_agents(),
        },
        "editors": config.configured_editors(),
        "server": {"host": host, "port": port},
    }


def _analysis_http_url(item: WorkItem) -> str:
    """Return the absolute HTTP URL serving ``item``'s cached analysis markdown."""

    host, port = server_address()
    return f"http://{host}:{port}{AnalysisCache.build_analysis_url_path(item)}"


def _work_items_payload(
    work_items: Sequence[WorkItem], suggestion_markers: SuggestionMarkers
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
                "analysis_url": _analysis_http_url(item) if item.analysis is not None else None,
            }
        )
    return {"items": items}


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


def _make_turbogears_app(session: WorkdashSession):
    # TurboGears is imported only when the server starts so ordinary client commands
    # can still report "server not running" without constructing the web app.
    from tg import MinimalApplicationConfigurator, TGController, expose, request, response
    from tg.appwrappers.base import ApplicationWrapper
    from tg.decorators import before_call
    from webob import Response
    from webob.exc import HTTPException, status_map

    _STATUS_ERROR_CODES = {
        400: "bad_request",
        403: "forbidden",
        404: "not_found",
        405: "method_not_allowed",
        409: "conflict",
        500: "server_error",
    }

    def abort(status: int, code: str, message: str) -> HTTPException:
        """HTTP error that the registered error handler renders as the JSON envelope."""
        error = status_map[status](detail=message)
        error.error_code = code
        error.error_message = message
        return error

    def envelope_response(status: int, code: str, message: str) -> Response:
        body = json.dumps(_error_envelope(code, message)).encode("utf-8")
        return Response(body, status=status, content_type="application/json")

    def error_parts(error: HTTPException) -> tuple[int, str, str]:
        code = getattr(error, "error_code", _STATUS_ERROR_CODES.get(error.code, "error"))
        message = getattr(error, "error_message", error.detail or error.explanation)
        return error.code, code, message

    class ErrorEnvelopeWrapper(ApplicationWrapper):
        """The single registered error handler for the HTTP surface.

        HTTP exceptions raised by controllers and control errors escaping them
        are rendered as the shared JSON error envelope.
        """

        def __call__(self, controller, environ, context):
            try:
                result = self.next_handler(controller, environ, context)
            except WorkdashControlError as error:
                return envelope_response(error.status, error.code, str(error))
            except HTTPException as error:
                return self._error_response(error)
            if isinstance(result, HTTPException):
                return self._error_response(result)
            return result

        def _error_response(self, error: HTTPException) -> Response:
            # Dispatcher-raised errors (unknown routes) never reach a
            # controller's before_call hooks, so the X-Workdash version check
            # runs here too when dispatch resolved no action.
            state = getattr(request, "dispatch_state", None)
            if getattr(state, "action", None) is None:
                try:
                    require_client_version((), {})
                except HTTPException as version_error:
                    return envelope_response(*error_parts(version_error))
            return envelope_response(*error_parts(error))

    def require_client_version(remainder, params):
        """Enforce the X-Workdash header on routed requests.

        The source guard publishes the expected version in the WSGI environ.
        Routes that browsers fetch with a plain GET are marked @browser_read,
        so the exemption is declared where the route is declared.
        """
        expected = request.environ.get("workdash.server_version")
        if expected is None:
            return
        state = getattr(request, "dispatch_state", None)
        action = getattr(state, "action", None)
        # The dispatcher drops empty segments when resolving the action, so a
        # non-canonical path like //analysis still resolves to a browser-read
        # action; only canonical paths get the exemption.
        canonical = "" not in request.path_info.rstrip("/").split("/")[1:]
        if request.method == "GET" and canonical and getattr(action, "_browser_read", False):
            return
        client_version = request.headers.get("X-Workdash")
        if client_version != expected:
            raise abort(
                403, "version_mismatch", _version_mismatch_message(client_version, expected)
            )

    def browser_read(func):
        """Mark a route as readable by browsers without the X-Workdash header."""
        func._browser_read = True
        return func

    def require_get_method():
        """Everything under /api/items is read-only; other methods get the 405 envelope."""
        if request.method != "GET":
            raise abort(405, "method_not_allowed", "Only GET is supported.")

    def json_action(func):
        """Expose a POST JSON endpoint: method check, JSON decode, ok/error envelope."""

        @expose("json")
        @before_call(require_client_version)
        def action(self, *args, **kwargs):
            if args:
                raise abort(404, "not_found", "Unknown Workdash API endpoint.")
            return _handle_json_request(request, response, lambda payload: func(self, payload))

        return action

    class PaneController(TGController):
        def __init__(self, workdash_session: WorkdashSession) -> None:
            self._session = workdash_session

        @json_action
        def content(self, payload):
            return self._session.pane_content(
                pane_id=_required_text(payload, "pane_id"),
                full=bool(payload.get("full", False)),
            )

        @json_action
        def send(self, payload):
            return self._session.pane_send(
                pane_id=_required_text(payload, "pane_id"),
                data=_required_text(payload, "data"),
                raw=bool(payload.get("raw", False)),
            )

        @json_action
        def close(self, payload):
            return self._session.pane_close(pane_id=_required_text(payload, "pane_id"))

    class V0Controller(TGController):
        def __init__(self, workdash_session: WorkdashSession) -> None:
            self._session = workdash_session
            self.pane = PaneController(workdash_session)

        @json_action
        def list(self, payload):
            return self._session.list_items(refresh=bool(payload.get("refresh", False)))

        @json_action
        def info(self, payload):
            return self._session.info(panes=payload.get("panes", "work"))

        @json_action
        def birdview(self, payload):
            top = payload.get("top", DEFAULT_TOP)
            output_format = payload.get("format", "telegram")
            if type(top) is not int or top < 1:
                raise WorkdashControlError(
                    "bad_request", "top must be a positive integer.", status=400
                )
            if output_format not in FORMATS:
                raise WorkdashControlError("bad_request", "Invalid birdview format.", status=400)
            return self._session.birdview(top=top, format=output_format)

        @json_action
        def analyze(self, payload):
            return self._analyze(payload)

        def _analyze(self, payload):
            host = request.host
            match = re.fullmatch(r"([A-Za-z0-9._-]+)(?::([0-9]{1,5}))?", host)
            if (
                not match
                or len(match.group(1)) > 253
                or any(
                    not re.fullmatch(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?", label)
                    for label in match.group(1).removesuffix(".").split(".")
                )
                or (match.group(2) and not 1 <= int(match.group(2)) <= 65535)
            ):
                raise WorkdashControlError("bad_request", "Invalid request host.", status=400)
            result = self._session.analyze(
                target=_required_text(payload, "target"),
                agent=_optional_text(payload, "agent"),
                **({"group": _required_text(payload, "group")} if "group" in payload else {}),
            )
            path = urllib.parse.urlsplit(result["url"]).path
            result["url"] = f"http://{host}{path}"
            result["markdown_url"] = result["url"]
            result["html_url"] = result["url"] + "/html"
            return result

        @json_action
        def review(self, payload):
            return self._session.review(
                target=_required_text(payload, "target"),
                agent=_optional_text(payload, "agent"),
                background=True,
                **({"group": _required_text(payload, "group")} if "group" in payload else {}),
            )

        @json_action
        def code(self, payload):
            return self._session.code(
                target=_required_text(payload, "target"),
                agent=_optional_text(payload, "agent"),
                autostart=_optional_bool(payload, "autostart"),
                **({"group": _required_text(payload, "group")} if "group" in payload else {}),
                autoclose=_optional_bool(payload, "autoclose"),
            )

        @json_action
        def edit(self, payload):
            return self._session.edit(
                target=_required_text(payload, "target"),
                editor=_optional_text(payload, "editor"),
            )

        @json_action
        def terminal(self, payload):
            return self._session.terminal(target=_required_text(payload, "target"))

        @json_action
        def ready(self, payload):
            return self._session.ready(scope=_required_text(payload, "scope"))

        @json_action
        def dispatch(self, payload):
            return {
                key: value
                for key, value in self._session.dispatch_once(
                    scope=_required_text(payload, "scope"),
                    agent=_optional_text(payload, "agent"),
                    **({"group": _required_text(payload, "group")} if "group" in payload else {}),
                ).items()
                if key != "blocked_issue"
            }

        @json_action
        def autodispatch(self, payload):
            return self._session.start_autodispatch(
                scope=_required_text(payload, "scope"),
                **({"group": _required_text(payload, "group")} if "group" in payload else {}),
                agent=_optional_text(payload, "agent"),
                automerge=_optional_bool(payload, "automerge"),
            )

        @json_action
        def autodispatch_status(self, payload):
            return self._session.autodispatch_status(_required_text(payload, "id"))

        @json_action
        def autodispatch_stop(self, payload):
            return self._session.stop_autodispatch(_required_text(payload, "id"))

        @json_action
        def todo(self, payload):
            return self._session.todo(
                text=_required_text(payload, "text"),
                target=_optional_text(payload, "target"),
                body=_optional_text(payload, "body"),
            )

        @json_action
        def todo_close(self, payload):
            return self._session.close_todo(item=_required_text(payload, "item"))

        @json_action
        def create(self, payload):
            return self._session.create_issue(
                parent=_required_text(payload, "parent"),
                repo=_required_text(payload, "repo"),
                title=_required_text(payload, "title"),
                body=_required_text(payload, "body"),
            )

        @json_action
        def block(self, payload):
            return self._session.block_issue(
                issue=_required_text(payload, "issue"),
                blocked_by=_required_text(payload, "blocked_by"),
            )

        @json_action
        def show_config(self, payload):
            return self._session.show_config()

        @expose("json")
        @before_call(require_client_version)
        def _default(self, *path):
            raise abort(404, "not_found", "Unknown Workdash API endpoint.")

    class AnalysisController(TGController):
        """Serves the cached analysis of one item as markdown or rendered HTML."""

        def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
            self._session = workdash_session
            self._item_id = item_id

        @expose()
        @browser_read
        @before_call(require_client_version)
        def index(self):
            return self._serve(html=False)

        @expose()
        @browser_read
        @before_call(require_client_version)
        def html(self):
            return self._serve(html=True)

        @expose()
        @before_call(require_client_version)
        def _default(self, *path):
            require_get_method()
            raise abort(404, "not_found", "Unknown endpoint.")

        def _serve(self, *, html: bool) -> bytes:
            try:
                require_get_method()
                item = self._session._require_item(self._item_id)
                analysis = self._session.backend.analysis_cache.load_analysis(item)
                if analysis is None:
                    raise abort(404, "not_found", "No cached analysis for this item.")
                if html:
                    response.content_type = "text/html; charset=utf-8"
                    return launcher.render_analysis_html(analysis).encode("utf-8")
                response.content_type = "text/markdown; charset=utf-8"
                return analysis.encode("utf-8")
            except WorkdashControlError:
                raise
            except (OSError, ValueError, RuntimeError):
                raise abort(404, "not_found", "Artifact not found.") from None

    class StaticFilesController(TGController):
        """Serves the .workdash artifacts of one item; the file path is the route."""

        def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
            self._session = workdash_session
            self._item_id = item_id

        @expose()
        @browser_read
        @before_call(require_client_version)
        def _default(self, *path):
            try:
                require_get_method()
                item = self._session._require_item(self._item_id)
                parts = tuple(path)
                listing = not parts
                # The dispatcher strips trailing empty segments, so a trailing
                # slash on an artifact path is detected on the raw path instead.
                if request.path_info.endswith("/") and not request.path_info.endswith("/files/"):
                    raise abort(404, "not_found", "Artifact not found.")
                if not listing and (
                    parts[0] != ".workdash" or any(p in (".", "..", "") for p in parts)
                ):
                    raise abort(404, "not_found", "Artifact not found.")
                with ExitStack() as stack:
                    selected = existing_worktree_path(
                        self._session.config.workdir, item, pinned=stack, git=self._session.git
                    )
                    if selected is None:
                        raise abort(404, "not_found", "Worktree not found.")
                    worktree, fd = selected
                    worktree = worktree.resolve(strict=True)
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    fd = os.open(".workdash", flags, dir_fd=fd)
                    stack.callback(os.close, fd)
                    root = worktree / ".workdash"
                    if listing:
                        entries = []
                        for name in os.listdir(fd):
                            try:
                                with ExitStack() as entry_stack:
                                    directories = [fd]
                                    pending = [name]
                                    links = 0
                                    while pending:
                                        part = pending.pop(0)
                                        if part in ("", "."):
                                            continue
                                        if part == "..":
                                            if len(directories) == 1:
                                                raise ValueError("Symlink escapes artifact root")
                                            directories.pop()
                                            continue
                                        info = os.stat(
                                            part, dir_fd=directories[-1], follow_symlinks=False
                                        )
                                        if stat.S_ISLNK(info.st_mode):
                                            links += 1
                                            if links > 40:
                                                raise ValueError("Too many symlinks")
                                            target = os.readlink(part, dir_fd=directories[-1])
                                            if os.path.isabs(target):
                                                target = str(Path(target).relative_to(root))
                                                directories = directories[:1]
                                            pending = target.split("/") + pending
                                        elif pending:
                                            child = os.open(part, flags, dir_fd=directories[-1])
                                            entry_stack.callback(os.close, child)
                                            directories.append(child)
                            except (OSError, ValueError):
                                continue
                            entries.append(name)
                        entries.sort()
                        response.content_type = "application/json"
                        return json.dumps({"ok": True, "result": {"entries": entries}}).encode()
                    if len(parts) < 2:
                        raise abort(404, "not_found", "Artifact not found.")
                    # Resolve aliases first, then reopen only beneath the pinned root without links.
                    resolved = (root.joinpath(*parts[1:])).resolve(strict=True).relative_to(root)
                    if not resolved.parts:
                        raise abort(404, "not_found", "Artifact not found.")
                    for part in resolved.parts[:-1]:
                        fd = os.open(part, flags, dir_fd=fd)
                        stack.callback(os.close, fd)
                    fd = os.open(
                        resolved.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                    )
                    with os.fdopen(fd, "rb") as artifact:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise abort(404, "not_found", "Artifact not found.")
                        content = artifact.read()
                    content_type, encoding = mimetypes.guess_type(parts[-1])
                    if encoding == "gzip" and content_type == "image/svg+xml":
                        response.headers["Content-Encoding"] = encoding
                    elif encoding == "bzip2":
                        content_type = "application/x-bzip2"
                    elif encoding:
                        content_type = mimetypes.types_map.get(Path(parts[-1]).suffix.lower())
                    response.content_type = content_type or "application/octet-stream"
                    response.headers["Content-Security-Policy"] = (
                        "sandbox; default-src 'none'; img-src http: https: data:; "
                        "style-src 'unsafe-inline'"
                    )
                    response.headers["X-Content-Type-Options"] = "nosniff"
                    return content
            except WorkdashControlError:
                raise
            except (OSError, ValueError, RuntimeError):
                raise abort(404, "not_found", "Artifact not found.") from None

    class ItemController(TGController):
        def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
            self.analysis = AnalysisController(workdash_session, item_id)
            self.files = StaticFilesController(workdash_session, item_id)

        @expose()
        @before_call(require_client_version)
        def _default(self, *path):
            require_get_method()
            raise abort(404, "not_found", "Unknown endpoint.")

    class UnknownEndpointController(TGController):
        @expose()
        @before_call(require_client_version)
        def _default(self, *path):
            require_get_method()
            raise abort(404, "not_found", "Unknown endpoint.")

    class ItemsController(TGController):
        def __init__(self, workdash_session: WorkdashSession) -> None:
            self._session = workdash_session

        @expose()
        def _lookup(self, *args):
            # _lookup receives the still URL-encoded segments, while the dispatcher
            # decodes the remainder once more before calling the action. Forward the
            # remainder unchanged so artifact names are decoded exactly once, and
            # decode only the item id here.
            if len(args) >= 2:
                item_id = "/".join(urllib.request.url2pathname(arg) for arg in args[:2])
                return (
                    ItemController(self._session, item_id),
                    tuple(args[2:]),
                )
            return UnknownEndpointController(), args

    class ApiController(TGController):
        def __init__(self, workdash_session: WorkdashSession) -> None:
            self.v0 = V0Controller(workdash_session)
            self.items = ItemsController(workdash_session)

    class RootController(TGController):
        def __init__(self, workdash_session: WorkdashSession) -> None:
            self.api = ApiController(workdash_session)

    config = MinimalApplicationConfigurator()
    config.update_blueprint(
        {
            "root_controller": RootController(session),
            # Artifact file names are route parameters and keep their extensions.
            "disable_request_extensions": True,
            # Responses are plain bytes/dicts rendered before the body is sent,
            # so the request-local registry can be released right away.
            "registry_streaming": False,
        }
    )
    config.register_application_wrapper(ErrorEnvelopeWrapper)
    app = config.make_wsgi_app()

    webdav_state = {}

    def with_webdav(environ, start_response):
        if environ.get("PATH_INFO", "").split("/")[1:2] == ["webdav"]:
            from .webdav import serve_webdav

            return serve_webdav(
                environ, start_response, session.backend.analysis_cache.root, webdav_state
            )
        return app(environ, start_response)

    return with_webdav


def _handle_json_request(request, response, action) -> dict[str, object]:
    if request.method != "POST":
        response.status_int = HTTPStatus.METHOD_NOT_ALLOWED
        return _error_envelope(
            "method_not_allowed", "Workdash API endpoints accept POST JSON only."
        )
    try:
        body = request.body or b"{}"
        if isinstance(body, str):
            body = body.encode("utf-8")
        payload = json.loads(body.decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise WorkdashControlError(
                "invalid_json",
                "Request JSON body must be an object.",
                status=HTTPStatus.BAD_REQUEST,
            )
        return {"ok": True, "result": action(payload)}
    except WorkdashControlError as error:
        if error.status >= 500:
            logger.error("Control request failed (%s): %s", error.code, safe_error(error))
        response.status_int = error.status
        return _error_envelope(error.code, str(error))
    except RuntimeError as error:
        logger.error("Control request failed: %s", safe_error(error))
        response.status_int = HTTPStatus.INTERNAL_SERVER_ERROR
        return _error_envelope("server_error", str(error))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        logger.warning("Invalid request JSON: %s", safe_error(error))
        response.status_int = HTTPStatus.BAD_REQUEST
        return _error_envelope("invalid_json", f"Request body is not valid JSON: {error}")
    except Exception as error:
        logger.error("Unexpected control request failure: %s", safe_error(error))
        raise


def _version_mismatch_message(client_version: str | None, server_version: str) -> str:
    return (
        f"Workdash client version {client_version!r} does not match dashboard version "
        f"{server_version!r}; restart the dashboard."
    )


def _source_and_header_guarded_wsgi_app(
    app, accepted_ips: Collection[str] = (), *, server_version: str | None = None
):
    """Wrap ``app`` so only accepted source IPs reach it and preflights are denied.

    The X-Workdash version check itself runs inside the TurboGears app, driven by
    the declared routes; this middleware publishes the expected version in the
    WSGI environ. The header is not authentication: non-browser clients can send it.
    """

    if server_version is None:
        server_version = version("workdash")
    allowed: set[ip_network] = {ip_network("127.0.0.1"), ip_network("::1")}
    for entry in accepted_ips:
        with suppress(ValueError):
            allowed.add(ip_network(entry, strict=False))

    def guarded(environ, start_response):
        def respond(status: str, code: str, message: str):
            body = json.dumps(_error_envelope(code, message)).encode("utf-8")
            start_response(
                status,
                [("Content-Type", "application/json"), ("Content-Length", str(len(body)))],
            )
            return [body]

        try:
            remote = ip_address(environ.get("REMOTE_ADDR", ""))
            accepted = any(remote in net for net in allowed)
        except ValueError:
            accepted = False
        if not accepted:
            return respond(
                "403 Forbidden", "forbidden", "Workdash server does not accept this source IP."
            )
        webdav = environ.get("PATH_INFO", "").split("/")[1:2] == ["webdav"]
        if webdav and not environ.get("HTTP_ORIGIN"):
            return app(environ, start_response)
        if environ.get("REQUEST_METHOD") == "OPTIONS":
            return respond("403 Forbidden", "forbidden", "Cross-origin preflights are denied.")
        if webdav:
            # WebDAV is served outside the TurboGears routes, so cross-origin
            # calls are version-checked here instead of by a controller hook.
            client_version = environ.get("HTTP_X_WORKDASH")
            if client_version != server_version:
                return respond(
                    "403 Forbidden",
                    "version_mismatch",
                    _version_mismatch_message(client_version, server_version),
                )
            return app(environ, start_response)
        environ["workdash.server_version"] = server_version
        return app(environ, start_response)

    return guarded


def _client_error_from_body(error: urllib.error.HTTPError) -> WorkdashControlError:
    raw = error.read().decode("utf-8", errors="replace")
    try:
        envelope = json.loads(raw)
        api_error = envelope.get("error") if isinstance(envelope, dict) else None
        if isinstance(api_error, dict):
            return WorkdashControlError(
                str(api_error.get("code") or "server_error"),
                str(api_error.get("message") or error.reason),
                status=error.code,
            )
    except json.JSONDecodeError:
        pass
    return WorkdashControlError("server_error", raw or str(error.reason), status=error.code)


def _error_envelope(code: str, message: str) -> dict[str, object]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _required_text(payload: dict[str, object], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value:
        raise WorkdashControlError(
            "bad_request",
            f"Missing required string field {field!r}.",
            status=HTTPStatus.BAD_REQUEST,
        )
    return value


def _optional_text(payload: dict[str, object], field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise WorkdashControlError(
            "bad_request",
            f"Optional field {field!r} must be a non-empty string.",
            status=HTTPStatus.BAD_REQUEST,
        )
    return value


def _validate_group(group: str | None) -> None:
    if group is not None and (not isinstance(group, str) or not group.strip()):
        raise WorkdashControlError(
            "bad_request", "Group must be a non-empty string.", status=HTTPStatus.BAD_REQUEST
        )


def _default_group(item: WorkItem) -> str:
    """The Zellij tab that groups the panes of the item's code repository."""

    return display_repo(item).rsplit("/", 1)[-1]


def _optional_bool(payload: dict[str, object], field: str) -> bool:
    value = payload.get(field)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise WorkdashControlError(
            "bad_request",
            f"Optional field {field!r} must be a boolean.",
            status=HTTPStatus.BAD_REQUEST,
        )
    return value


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
