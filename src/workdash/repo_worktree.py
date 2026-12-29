"""Git worktree management for work items."""

import contextlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Literal

from .git import CheckoutRollbackError, GitHelper, WorktreeBranchChangedError, verify_pr_checkout
from .github_client import GitHubClient
from .log_diagnostics import safe_error
from .models import (
    WorkItem,
    WorkItemType,
    accepted_worktree_numbers,
    worktree_item_number,
)

_DestinationKey = tuple[Path]
_CreationKey = Path | _DestinationKey | tuple[Path, str] | tuple[_DestinationKey, str]
_creation_lock = Lock()
_creating: dict[_CreationKey, Future[Path | None]] = {}
_unpublished: set[_DestinationKey] = set()
_case_insensitive_workdirs: dict[Path, bool] = {}

_ISSUE_BRANCH_RE = re.compile(r"^issue-(\d+)$")


def main_repo_path(workdir: str, repo: str) -> Path:
    """Return the local clone directory for a repository.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    """
    name = GitHelper.repo_from_remote_url(repo) if ":" in repo else repo
    parts = name.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Invalid repo format {repo!r}, expected 'owner/repo'")
    return Path(workdir).expanduser() / f"{parts[0]}_{parts[1]}"


def worktree_path(workdir: str, repo: str, number: int, *, todo: bool = False) -> Path:
    """Return the worktree directory for a work item in the given repo.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    :param int number: The issue or PR number.
    :param bool todo: Return the targeted todo worktree instead of the
        repository's own worktree for that number.
    """
    main = main_repo_path(workdir, repo)
    return main.parent / GitHelper().worktree_name(repo, number, todo=todo)


def existing_worktree_path(
    workdir: str,
    item: WorkItem,
    *,
    pinned: contextlib.ExitStack | None = None,
    git: GitHelper | None = None,
    include_diff_marker: bool = False,
) -> Path | tuple[Path, int] | None:
    """Find a locally proven worktree without creating, fetching, or querying GitHub."""
    return _existing_worktree_path(
        workdir, item, pinned=pinned, git=git, include_diff_marker=include_diff_marker
    )


def worktree_branch(
    item: WorkItem, *, github_client: GitHubClient | None = None
) -> tuple[str, str]:
    """Return the repository and branch the item's worktree is checked out on.

    :param WorkItem item: The work item whose worktree branch is named.
    """
    if item.todo_target is not None:
        # A targeted todo is work on the target repository; the issue itself
        # stays in the todo repository, so the branch needs no GitHub lookup.
        return item.todo_target, f"wt-{item.number}"
    if item.item_type == WorkItemType.PR:
        head = (github_client or GitHubClient()).fetch_worktree_head(item)
        branch, repo = head
        return repo, branch
    return item.repo, f"issue-{item.number}"


def existing_worktree_for_branch(
    workdir: str, repo: str, branch: str, *, git: GitHelper | None = None
) -> Path | None:
    """Return the checkout Git already tracks for a repository branch.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    :param str branch: Branch the checkout is expected to hold.
    """
    git = git if git is not None else GitHelper()
    main = main_repo_path(workdir, repo)
    if _checkout_presence(main) != "directory":
        return None
    worktree = git.find_worktree_for_branch(main, branch)
    if worktree is None or _checkout_presence(worktree) != "directory":
        return None
    _require_repository_paths(repo, worktree, git=git)
    return worktree


def ensure_worktree(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper | None = None,
    github_client=None,
    todo_repository: str = "",
    expected_head: tuple[str, str] | None = None,
    for_terminal: bool = False,
) -> str:
    """Ensure a worktree exists for the given work item and return its path.

    Clones the repository if it does not exist locally, fetches the latest
    changes, and creates a worktree checked out to the appropriate branch.

    :param str workdir: Base working directory (may use ~ for home).
    :param WorkItem item: The work item to prepare a worktree for.
    """
    git = git if git is not None else GitHelper()
    github = github_client if github_client is not None else GitHubClient()
    head = None
    if for_terminal and item.item_type == WorkItemType.PR:
        existing, head = _terminal_target(workdir, item, git=git, github=github)
        if head is None:
            checkout = _reuse_worktree(existing, item, git)
            checkout.refresh()
            return str(checkout.path)
        expected_head = None

    while True:
        if head is not None:
            checkout = _prepare_item_worktree(
                workdir, item, git=git, github=github, todo_repository=todo_repository, head=head
            )
        else:
            checkout = prepare_worktree(
                workdir,
                item,
                git=git,
                github_client=github,
                todo_repository=todo_repository,
                expected_head=expected_head,
            )
        try:
            checkout.refresh()
        except _RootBranchChanged:
            if expected_head is not None:
                raise
            head = checkout._root_pr_head
        else:
            return str(checkout.path)


class _RootBranchChanged(RuntimeError):
    """The shared clone no longer holds the selected PR branch."""


@dataclass(frozen=True)
class PreparedWorktree:
    """A published worktree and its refresh policy."""

    path: Path
    _git: GitHelper
    _head: tuple[str, str] | None = None
    _refresh: bool = False
    claim_paths: tuple[Path, ...] = ()
    _fork_parent: str | None = None
    _root_pr_head: tuple[str, str] | None = None

    def refresh(self) -> None:
        """Refresh the working branch and best-effort fork comparison refs."""
        self._refresh_branch()
        if self._fork_parent is not None:
            with contextlib.suppress(RuntimeError):
                self._git.fetch_upstream(self.path)
            verify_pr_checkout(self.path, self._head, git=self._git)
        self.verify_selected_root_branch()

    def verify_selected_root_branch(self) -> None:
        """Reject a shared clone that no longer holds the selected PR branch."""
        if not self._matches_selected_root_branch():
            raise _RootBranchChanged(f"Checkout {self.path} changed branches. Retry the action.")

    def _refresh_branch(self) -> bool:
        """Apply the action's tracking requirement, even after joining a creator."""
        if self._head is not None:
            if self._refresh:
                if self._root_pr_head is not None:
                    return self._git.refresh_pr_head(
                        self.path, self._head, expected_branch=self._root_pr_head[0]
                    )
                return self._git.refresh_pr_head(self.path, self._head)
            verify_pr_checkout(self.path, self._head, git=self._git)
        elif self._refresh:
            return _pull_existing(
                self.path,
                git=self._git,
                fork_parent=self._fork_parent,
                expected_branch=self._root_pr_head[0] if self._root_pr_head is not None else None,
            )
        return False

    def _matches_selected_root_branch(self) -> bool:
        if self._root_pr_head is None:
            return True
        # Let any root switch finish, but don't hold its lock during the action.
        with self._git.checkout_refresh_lock(self.path):
            return self._git.get_current_branch(self.path) == self._root_pr_head[0]


def prepare_worktree(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper | None = None,
    github_client: GitHubClient | None = None,
    todo_repository: str = "",
    expected_head: tuple[str, str] | None = None,
    for_editor: bool = False,
) -> PreparedWorktree:
    """Resolve or create a worktree. Editors leave published checkouts unchanged."""
    git = git if git is not None else GitHelper()
    github = github_client if github_client is not None else GitHubClient()
    head = expected_head
    while True:
        checkout = _prepare_item_worktree(
            workdir,
            item,
            git=git,
            github=github,
            todo_repository=todo_repository,
            head=head,
            for_editor=for_editor,
        )
        if not for_editor or checkout._matches_selected_root_branch():
            return replace(checkout, _head=expected_head) if expected_head is not None else checkout
        head = checkout._root_pr_head


def existing_terminal_worktree(
    workdir: str, item: WorkItem, *, git: GitHelper, github_client: GitHubClient
) -> Path | None:
    """Find the terminal's checkout without creating it or waiting for publication."""
    existing, _ = _terminal_target(workdir, item, git=git, github=github_client)
    return existing


@dataclass(frozen=True)
class ReviewCheckout:
    """The persistent checkout for reports and its source for detached reviews."""

    path: Path
    _branch: str
    _remote: str
    _git: GitHelper
    claim_paths: tuple[Path, ...] = ()

    @contextlib.contextmanager
    def detached(self, head_sha: str) -> Iterator[str]:
        """Review the observed head without detaching the development checkout."""
        if self._remote == "origin":
            self._git.fetch_origin_branch(self.path, self._branch)
        else:
            self._git.fetch_commit(self.path, head_sha, remote=self._remote)
        with self._git.detached_worktree(
            self.path,
            head_sha,
            prefix="workdash-review-",
            name="checkout",
            warn_on_cleanup_failure=True,
        ) as path:
            yield str(path)


def prepare_review_checkout(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper,
    github_client: GitHubClient,
    todo_repository: str = "",
    resume_issue: WorkItem | None = None,
    explicit_resume: bool = False,
) -> ReviewCheckout:
    """Select the report checkout and the source of the PR's head."""
    branch, repo = github_client.fetch_worktree_head(item)
    if resume_issue is not None:
        selection = select_pull_request_checkout(
            workdir, resume_issue, item, (branch, repo), explicit=explicit_resume, git=git
        )
        checkout = selection.resolve(github_client=github_client)
        # Resolution verifies tracking; the detached review only needs the observed head.
        remote, branch = git.get_tracking_branch(checkout.path) or ("origin", branch)
    else:
        checkout = _prepare_item_worktree(
            workdir,
            item,
            git=git,
            github=github_client,
            todo_repository=todo_repository,
            head=(branch, repo),
        )
        remote = git.remote_for_repository(checkout.path, repo) or f"https://github.com/{repo}.git"
    return ReviewCheckout(checkout.path, branch, remote, git, checkout.claim_paths)


def prepare_branch_diff(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper,
    github_client: GitHubClient,
    todo_repository: str = "",
    refresh_existing_upstream: bool,
) -> tuple[Path, str | None]:
    """Prepare the checkout and comparison revision before opening Branch Diff."""
    if item.item_type == WorkItemType.PR:
        base, head, base_oids = github_client.fetch_branchdiff_comparison(item)
        _, repo = head
        same_repo = repo.lower() == item.repo.lower()
        legacy_base_oids = base_oids if not same_repo and not refresh_existing_upstream else None
        while True:
            checkout = _prepare_item_worktree(
                workdir,
                item,
                git=git,
                github=github_client,
                todo_repository=todo_repository,
                head=head,
                fork_diff_repo=None if same_repo else repo,
            )
            if same_repo:
                if refresh_existing_upstream and not checkout._refresh_branch():
                    git.refresh_same_repository_diff_base(checkout.path)
                comparison = f"origin/{base}"
            else:
                if refresh_existing_upstream:
                    checkout._refresh_branch()
                # Creation already fetched tracking refs, but may not have seeded the comparison.
                comparison = git.fork_diff_base(
                    checkout.path,
                    item.repo,
                    base,
                    refresh=refresh_existing_upstream,
                    refresh_tracking=checkout._fork_parent is not None,
                    base_oids=legacy_base_oids,
                )
            if checkout._matches_selected_root_branch():
                if not same_repo:
                    git.record_fork_diff_checkout(checkout.path, item, head)
                return checkout.path, comparison
    checkout = prepare_worktree(
        workdir, item, git=git, github_client=github_client, todo_repository=todo_repository
    )
    if refresh_existing_upstream and not checkout._refresh_branch():
        git.refresh_same_repository_diff_base(checkout.path)
    return checkout.path, None


@dataclass(frozen=True)
class PullRequestCheckout:
    """An observed selection for a PR with exact tracking requirements."""

    path: Path
    claim_paths: tuple[Path, ...]
    _pr: WorkItem
    _head: tuple[str, str]
    _workdir: str
    _git: GitHelper
    _issue: WorkItem
    _explicit: bool
    _published: bool

    def prepare(self, *, github_client: GitHubClient) -> str:
        checkout = self.resolve(github_client=github_client)
        checkout.refresh()
        return str(checkout.path)

    def resolve(self, *, github_client: GitHubClient) -> PreparedWorktree:
        canonical = self.claim_paths[0]
        selection = self
        creation = _CheckoutCreation()
        if self.path != canonical or not self._published:
            # A canonical creator can hold its reservation before any files exist.
            issue_repo = self._issue.todo_target or self._issue.repo
            with _reserve_creation(_checkout_keys(canonical, issue_repo), creation=creation):
                selection = self._current_selection()
        if selection._published:
            selection.verify()
            checkout = _reuse_worktree(selection.path, self._pr, self._git, creation)
        else:

            def recheck() -> tuple[Path, Path | None]:
                current = self._current_selection()
                return current.path, current.path if current._published else None

            checkout = _prepare_worktree(
                self._workdir,
                self._pr,
                self._head,
                selection.path,
                recheck,
                git=self._git,
                github=github_client,
            )
            verify_pr_checkout(checkout.path, self._head, git=self._git)
        claims = (canonical,) if checkout.path == canonical else (canonical, checkout.path)
        return replace(
            checkout,
            _head=self._head,
            claim_paths=claims,
            _root_pr_head=self._head_if_root(checkout.path),
        )

    def exists(self) -> bool:
        return _checkout_presence(self.path) == "directory"

    @contextlib.contextmanager
    def protect_merge(
        self,
        head_sha: str,
        *,
        linked_path: Path | None = None,
        settle_claims: Callable[[], Literal["blocked", "closed", "clear"]] | None = None,
    ) -> Iterator[Literal["authorized", "defer", "unpublished"]]:
        """Reselect, settle pane claims and decide whether the checkout permits merge."""
        keys = self._merge_keys()
        if linked_path is not None:
            keys += _checkout_keys(linked_path, self._pr.repo)
        with (
            _reserve_creation(keys, for_merge=True) as reservation,
            contextlib.ExitStack() as locks,
        ):
            if reservation is None:
                yield "defer"
                return
            refresh_paths = self.claim_paths + ((linked_path,) if linked_path else ())
            for path in dict.fromkeys(path.resolve() for path in refresh_paths):
                refresh = self._git.checkout_refresh_lock(path)
                if not refresh.acquire(blocking=False):
                    yield "defer"
                    return
                locks.callback(refresh.release)
            branch, repo = self._head
            main = main_repo_path(self._workdir, repo)
            if _checkout_presence(main) == "directory":
                # A root switch could otherwise put the PR head in an unchecked checkout.
                branch_lock = self._git.branch_checkout_lock(main, branch)
                if not branch_lock.acquire(blocking=False):
                    yield "defer"
                    return
                locks.callback(branch_lock.release)
            current = self._current_selection()
            if current != self or _checkout_presence(current.path) == "private":
                yield "defer"
                return

            def check_unpublished() -> bool:
                if not current.exists():
                    return False
                current.verify()
                return current.has_unpublished_work(head_sha, allow_behind=True)

            # A missing head can require a fetch; settle claims after that wait.
            unpublished = check_unpublished()
            if settle_claims is not None:
                settlement = settle_claims()
                if settlement == "blocked":
                    yield "defer"
                    return
                if settlement == "closed":
                    # A closing pane can change the work left in the checkout.
                    unpublished = check_unpublished()
            yield "unpublished" if unpublished else "authorized"

    def verify(self) -> None:
        verify_pr_checkout(self.path, self._head, git=self._git)

    def refresh(self) -> None:
        self._observed_worktree().refresh()

    def verify_selected_root_branch(self) -> None:
        """Reject a shared clone that no longer holds the selected PR branch."""
        self._observed_worktree().verify_selected_root_branch()

    def has_unpublished_work(self, head_sha: str, *, allow_behind: bool) -> bool:
        return self._git.has_unpublished_work(self.path, head_sha, allow_behind=allow_behind)

    def _observed_worktree(self) -> PreparedWorktree:
        return PreparedWorktree(
            self.path,
            self._git,
            self._head,
            _refresh=True,
            _root_pr_head=self._head_if_root(self.path),
        )

    def _head_if_root(self, path: Path) -> tuple[str, str] | None:
        if path.resolve() == main_repo_path(self._workdir, self._head[1]).resolve():
            return self._head
        return None

    def _current_selection(self) -> "PullRequestCheckout":
        return select_pull_request_checkout(
            self._workdir, self._issue, self._pr, self._head, explicit=self._explicit, git=self._git
        )

    def _merge_keys(self) -> tuple[_CreationKey, ...]:
        branch, repo = self._head
        main = main_repo_path(self._workdir, repo)
        keys = (*_checkout_keys(self.path, repo), *_branch_keys(main, repo, branch))
        if self.claim_paths[0] != self.path:
            keys += _checkout_keys(self.claim_paths[0], self._issue.todo_target or self._issue.repo)
        if _checkout_presence(main) != "directory":
            keys += _checkout_keys(main, repo)
        return keys


def select_pull_request_checkout(
    workdir: str,
    issue: WorkItem,
    pr: WorkItem,
    head: tuple[str, str],
    *,
    explicit: bool,
    git: GitHelper,
) -> PullRequestCheckout:
    """Select the checkout and relevant claim paths from published local state."""
    repo = issue.todo_target or issue.repo
    canonical = worktree_path(workdir, repo, issue.number, todo=issue.todo_target is not None)
    branch, head_repo = head
    path = canonical
    presence = _checkout_presence(path)
    if (
        explicit
        and presence == "directory"
        and git.is_worktree_root(canonical)
        and not git.branch_tracks_repository(canonical, *head)
    ):
        current = git.get_current_branch(canonical)
        if current and current != branch and git.branch_tracks_repository(canonical, current, repo):
            path = worktree_path(workdir, head_repo, pr.number)
            presence = _checkout_presence(path)
    # A private preferred checkout must be joined, not bypassed by branch lookup.
    if presence == "absent":
        fallback = existing_worktree_for_branch(workdir, head_repo, branch, git=git)
        presence = _checkout_presence(path)
        if fallback is not None and presence == "absent":
            path, presence = fallback, "directory"
    paths = (canonical,) if path == canonical else (canonical, path)
    return PullRequestCheckout(
        path, paths, pr, head, workdir, git, issue, explicit, presence in ("directory", "occupied")
    )


@contextlib.contextmanager
def analysis_worktree(
    workdir: str, item: WorkItem, *, git: GitHelper, github_client, todo_repository: str = ""
):
    """Reuse item work or temporarily check out the target's default branch."""
    if item.item_type == WorkItemType.PR:
        yield ensure_worktree(
            workdir, item, git=git, github_client=github_client, todo_repository=todo_repository
        )
        return

    repo, branch = worktree_branch(item, github_client=github_client)
    main = main_repo_path(workdir, repo)
    wt = worktree_path(workdir, repo, worktree_item_number(item), todo=item.todo_target is not None)

    _probe_workdir_case(main.parent.resolve())
    # Choose only after a same-issue creator publishes, but refresh outside the reservation.
    with _reserve_creation((*_checkout_keys(wt, repo), *_branch_keys(main, repo, branch))):
        existing = existing_worktree_path(workdir, item, git=git) or existing_worktree_for_branch(
            workdir, repo, branch, git=git
        )
        if existing is None and _checkout_presence(wt) != "absent":
            _require_repository_paths(repo, wt, git=git)
            raise RuntimeError(f"Worktree path {wt} is already occupied.")
    if existing is not None:
        _pull_existing(existing, git=git)
        yield str(existing)
        return
    _ensure_clone(main, repo, item.todo_target, git=git, github=github_client)
    try:
        git.refresh_origin_head(main, configure_fetch=False)
    except subprocess.CalledProcessError as error:
        detail = safe_error(error)
        raise RuntimeError(f"Failed to refresh origin/HEAD in {main}: {detail}") from error
    with git.detached_worktree(
        main, "origin/HEAD", prefix="workdash-analysis-", name=wt.name
    ) as path:
        yield str(path)


def get_merge_base(worktree: str, *, git: GitHelper | None = None) -> str | None:
    """Return the merge-base commit between HEAD and origin's default branch.

    Returns None if the merge-base cannot be determined (e.g. shallow clone).
    """
    return (git if git is not None else GitHelper()).merge_base_with_origin_default(worktree)


def issue_branch_number(branch: str) -> int | None:
    """Return the issue number of a branch named the way ``ensure_worktree`` names an issue's."""
    match = _ISSUE_BRANCH_RE.match(branch)
    return int(match.group(1)) if match else None


@dataclass
class _CheckoutCreation:
    published: Path | None = None
    joined: set[Path] = field(default_factory=set)


def _terminal_target(
    workdir: str, item: WorkItem, *, git: GitHelper, github: GitHubClient
) -> tuple[Path | None, tuple[str, str] | None]:
    """Return the visible path and the head to prepare for normal branch reuse or creation."""
    existing = existing_worktree_path(workdir, item, git=git)
    if existing is not None:
        return existing, None

    def remembered_draft() -> Path | None:
        if item.item_type == WorkItemType.PR:
            return existing_worktree_path(workdir, item, git=git, include_diff_marker=True)
        return None

    try:
        repo, branch = worktree_branch(item, github_client=github)
    except RuntimeError:
        if draft := remembered_draft():
            return draft, None
        raise
    existing = existing_worktree_for_branch(workdir, repo, branch, git=git)
    if existing is None and (draft := remembered_draft()):
        return draft, None
    return existing, (branch, repo)


def _prepare_item_worktree(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper,
    github: GitHubClient,
    todo_repository: str,
    head: tuple[str, str] | None = None,
    fork_diff_repo: str | None = None,
    for_editor: bool = False,
) -> PreparedWorktree:
    def find_existing() -> Path | None:
        path = (
            existing_worktree_path(workdir, item, git=git, include_diff_marker=True)
            if for_editor or fork_diff_repo is not None
            else existing_worktree_path(workdir, item, git=git)
        )
        # A fork diff needs fork files, but repository filtering must not change item ranking.
        if (
            path is not None
            and fork_diff_repo is not None
            and not git.repository_matches(path, fork_diff_repo)
        ):
            return None
        return path

    if (existing := find_existing()) is not None:
        return _reuse_worktree(existing, item, git)

    if head is None:
        repo, branch = worktree_branch(item, github_client=github)
    else:
        branch, repo = head
    destination_number = worktree_item_number(item)
    destination = worktree_path(
        workdir, repo, destination_number, todo=item.todo_target is not None
    )

    def recheck() -> tuple[Path, Path | None]:
        return destination, find_existing()

    return _prepare_worktree(
        workdir,
        item,
        (branch, repo),
        destination,
        recheck,
        git=git,
        github=github,
        todo_repository=todo_repository,
        repoint_upstream_on_reuse=not for_editor and fork_diff_repo is None,
        linked_issues=tuple(
            number
            for number in accepted_worktree_numbers(item)
            if number not in (item.number, destination_number)
        )
        if repo.lower() == item.repo.lower()
        else (),
    )


def _prepare_worktree(
    workdir: str,
    item: WorkItem,
    branch_repo: tuple[str, str],
    destination: Path,
    recheck: Callable[[], tuple[Path, Path | None]],
    *,
    git: GitHelper,
    github: GitHubClient,
    todo_repository: str = "",
    linked_issues: tuple[int, ...] = (),
    repoint_upstream_on_reuse: bool = True,
) -> PreparedWorktree:
    """Reserve the preferred path and branch, then recheck for a published checkout."""
    branch, repo = branch_repo
    main = main_repo_path(workdir, repo)
    creation = _CheckoutCreation()
    _probe_workdir_case(main.parent.resolve())
    if not main.is_dir() and destination.exists():
        # Reject an occupied destination without cloning just to discover the conflict.
        with _reserve_creation(_checkout_keys(destination, repo), creation=creation):
            current, existing = recheck()
            if existing is not None:
                return _reuse_worktree(existing, item, git, creation)
            if current == destination:
                _require_repository_paths(repo, destination, git=git)
    is_pr = item.item_type == WorkItemType.PR
    parent = item.repo if is_pr and repo.lower() != item.repo.lower() else None
    _ensure_clone(main, repo, item.todo_target, git=git, github=github)

    path = destination
    while True:
        # A PR and an issue can request the same branch under different directory names.
        keys = (*_checkout_keys(path, repo), *_branch_keys(main, repo, branch))
        with contextlib.ExitStack() as reservation:
            reservation.enter_context(_reserve_creation(keys, creation=creation))
            # Capture the publication before lookup so a newly ready path cannot slip past both.
            active = (
                _active_linked_issue_creation(workdir, repo, main, linked_issues)
                if linked_issues
                else None
            )
            current, existing = recheck()
            if existing is not None:
                return _reuse_worktree(existing, item, git, creation)
            if current != path:
                path = current
                continue
            if active is not None:
                # Reuse the published lookup after waiting, without holding fallback keys.
                reservation.close()
                if (published := active.result()) is not None:
                    creation.joined.add(published)
                continue
            _require_repository_paths(repo, path, git=git)
            existing = existing_worktree_for_branch(workdir, repo, branch, git=git)
            if existing is not None:
                break
            if path.exists():
                raise RuntimeError(f"Worktree path {path} is already occupied.")
            ordinary_issue = not is_pr and item.todo_target is None
            local_issue = ordinary_issue and git.local_branch_exists(main, branch)
            if not local_issue:
                _refresh_checkout_base(main, repo, is_pr=is_pr, git=git)
                if git.find_worktree_for_branch(main, branch) == main:
                    continue
            if parent is not None:
                git.fetch_upstream(main, parent)
            if ordinary_issue:
                start_ref = None
                if not local_issue and not git.local_branch_exists(main, branch):
                    start_ref = _issue_start_point(
                        main, item, branch, todo_repository, git=git, github=github
                    )
            else:
                start_ref = f"origin/{branch}" if is_pr else "origin/HEAD"
            try:
                diverged = git.create_worktree(
                    main,
                    path,
                    branch,
                    start_ref,
                    pr_head_repo=repo if is_pr else None,
                    pull_existing=ordinary_issue,
                    publication=_unpublished_path(path, _destination_key(path.resolve())),
                )
            except WorktreeBranchChangedError:
                # Reselect outside the branch guards so reuse and fallback discovery can fetch.
                continue
            creation.published = path.resolve()
        if diverged:
            raise RuntimeError(
                f"Failed to update {branch} from origin/{branch} in {path}; "
                "reconcile the local branch with the pull request head before retrying."
            )
        return PreparedWorktree(path, git)

    if (
        repoint_upstream_on_reuse
        and parent is not None
        and (git.remote_repo(main, "upstream") or "").lower() != parent.lower()
    ):
        tracking = git.get_tracking_branch(existing)
        # If upstream tracks the working branch, leave it to the best-effort refresh.
        if tracking is None or tracking[0] != "upstream":
            git.fetch_upstream(main, parent)
    checkout = _reuse_worktree(existing, item, git, creation)
    if is_pr and existing.resolve() == main.resolve():
        return replace(checkout, _root_pr_head=branch_repo)
    return checkout


def _reuse_worktree(
    path: Path, item: WorkItem, git: GitHelper, creation: _CheckoutCreation | None = None
) -> PreparedWorktree:
    return PreparedWorktree(
        path,
        git,
        _refresh=creation is None or path.resolve() not in creation.joined,
        _fork_parent=(
            item.repo
            if item.item_type == WorkItemType.PR and not git.repository_matches(path, item.repo)
            else None
        ),
    )


def _pull_existing(
    existing: Path,
    *,
    git: GitHelper,
    fork_parent: str | None = None,
    expected_branch: str | None = None,
) -> bool:
    with contextlib.suppress(subprocess.CalledProcessError, OSError):
        if expected_branch is not None:
            return git.pull_ff_only(
                existing, fork_parent=fork_parent, expected_branch=expected_branch
            )
        if fork_parent is not None:
            return git.pull_ff_only(existing, fork_parent=fork_parent)
        return git.pull_ff_only(existing)
    return False


def _checkout_keys(path: Path, repo: str) -> tuple[_CreationKey, ...]:
    path = path.resolve()
    physical = _destination_key(path)
    repository = GitHelper.repository_identity(repo)
    if repository and repository[0] == "github.com":
        return physical, path.parent / path.name.lower()
    return (physical,)


def _branch_keys(main: Path, repo: str, branch: str) -> tuple[_CreationKey, ...]:
    return tuple((key, branch) for key in _checkout_keys(main, repo))


def _active_linked_issue_creation(
    workdir: str, repo: str, main: Path, numbers: tuple[int, ...]
) -> Future[Path | None] | None:
    candidates = [
        (
            _checkout_keys(worktree_path(workdir, repo, number), repo),
            _branch_keys(main, repo, f"issue-{number}"),
        )
        for number in numbers
    ]
    with _creation_lock:
        for paths, branches in candidates:
            for path, branch in zip(paths, branches, strict=True):
                # A path collision alone may be a clone or another repository.
                active = _creating.get(path)
                if active is not None and _creating.get(branch) is active:
                    return active
    return None


@contextlib.contextmanager
def _reserve_creation(
    keys: tuple[_CreationKey, ...],
    *,
    creation: _CheckoutCreation | None = None,
    for_merge: bool = False,
):
    keys = tuple(dict.fromkeys(keys))
    while True:
        with _creation_lock:
            active = next((_creating[key] for key in keys if key in _creating), None)
            if active is None:
                done: Future[Path | None] = Future()
                for key in keys:
                    _creating[key] = done
                break
        if for_merge:
            yield None
            return
        published = active.result()
        if creation is not None and published is not None:
            creation.joined.add(published)
    error = None
    try:
        yield done
    except BaseException as exc:
        error = exc
        raise
    finally:
        with _creation_lock:
            for key in keys:
                del _creating[key]
        if error is not None and not for_merge:
            done.set_exception(error)
        else:
            done.set_result(creation.published if creation is not None else None)


def _destination_key(resolved: Path) -> _DestinationKey:
    if _case_insensitive_workdirs.get(resolved.parent):
        resolved = resolved.with_name(resolved.name.casefold())
    return (resolved,)


def _is_published(path: Path) -> bool:
    resolved = path.resolve()
    with _creation_lock:
        return _destination_key(resolved) not in _unpublished


def _checkout_presence(path: Path) -> Literal["absent", "private", "directory", "occupied"]:
    resolved = path.resolve()
    with _creation_lock:
        if _destination_key(resolved) in _unpublished:
            return "private"
        if path.is_dir():
            return "directory"
        return "occupied" if path.exists() else "absent"


@contextlib.contextmanager
def _unpublished_path(path: Path, key: _DestinationKey) -> Iterator[None]:
    # The caller already holds the physical destination reservation.
    occupied = path.exists()
    with _creation_lock:
        if key in _unpublished:
            raise RuntimeError(f"Path {path} is occupied by an incomplete checkout.")
        if occupied:
            raise RuntimeError(f"Checkout path {path} is already occupied.")
        _unpublished.add(key)
    try:
        yield
    except CheckoutRollbackError:
        raise
    except BaseException:
        # If cleanup itself failed, never expose the incomplete directory.
        if not path.exists():
            with _creation_lock:
                _unpublished.remove(key)
        raise
    else:
        with _creation_lock:
            _unpublished.remove(key)


def _probe_workdir_case(workdir: Path) -> None:
    with _creation_lock:
        if workdir in _case_insensitive_workdirs:
            return
    # Probe in the managed directory itself: case sensitivity can vary by directory.
    workdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=workdir, prefix=".workdash-case-") as temporary:
        probe = Path(temporary)
        insensitive = probe.with_name(probe.name.upper()).exists()
    with _creation_lock:
        _case_insensitive_workdirs.setdefault(workdir, insensitive)


def _ensure_clone(
    main: Path,
    repo: str,
    todo_target: str | None,
    *,
    git: GitHelper,
    github,
) -> None:
    """Publish the clone at its final name so path-conditional config and hooks work."""
    # Rollback can clear the publication marker after the directory disappeared.
    if (
        main.is_dir()
        and _is_published(main)
        and git.repository_matches(main, repo)
        and _is_published(main)
        and main.is_dir()
    ):
        return
    _probe_workdir_case(main.parent.resolve())
    key = _destination_key(main.resolve())
    with _reserve_creation(_checkout_keys(main, repo)):
        if main.exists():
            _require_repository_paths(repo, main, git=git)
            return
        with _unpublished_path(main, key):
            main.mkdir(parents=True)
            try:
                if todo_target is not None and ":" in repo:
                    git.clone_repository(repo, main)
                else:
                    github.clone_repository(repo, main)
                    # Branch Diff can refresh its cache separately; it must not block publication.
                    with contextlib.suppress(subprocess.CalledProcessError, OSError, UnicodeError):
                        git.cache_cloned_upstream(main)
                if not git.repository_matches(main, repo):
                    raise RuntimeError(f"Clone at {main} does not match {repo}.")
            except BaseException:
                try:
                    shutil.rmtree(main)
                except FileNotFoundError:
                    pass
                except OSError as cleanup:
                    raise RuntimeError(
                        f"Could not discard incomplete clone {main}: {safe_error(cleanup)}"
                    ) from cleanup
                raise


def _refresh_checkout_base(main: Path, repo: str, *, is_pr: bool, git: GitHelper) -> None:
    if not is_pr:
        try:
            git.refresh_origin_head(main)
        except (subprocess.CalledProcessError, OSError, RuntimeError) as exc:
            raise RuntimeError(
                f"Cannot determine the remote default branch for {repo} in {main}; "
                "check origin and retry."
            ) from exc
    git.fetch_origin(main)
    git.fast_forward_default_branch(main)


def _issue_start_point(
    main: Path,
    item: WorkItem,
    branch: str,
    todo_repository: str,
    *,
    git: GitHelper,
    github: GitHubClient,
) -> str:
    if git.fetch_origin_branch(main, branch, missing_ok=True):
        return f"origin/{branch}"
    if item.repo.lower() == todo_repository.lower():
        return "origin/HEAD"
    try:
        github.create_issue_branch(item.repo, item.number, branch)
    except RuntimeError:
        with contextlib.suppress(OSError, RuntimeError):
            if git.fetch_origin_branch(main, branch, missing_ok=True):
                return f"origin/{branch}"
        return "origin/HEAD"
    git.fetch_origin_branch(main, branch)
    return f"origin/{branch}"


def _existing_worktree_path(
    workdir: str,
    item: WorkItem,
    *,
    pinned: contextlib.ExitStack | None = None,
    git: GitHelper | None = None,
    include_diff_marker: bool = False,
) -> Path | tuple[Path, int] | None:
    base = Path(workdir).expanduser()
    if not base.is_dir():
        return None
    git = git if git is not None else GitHelper()
    proves_item = git.worktree_proves_item
    if include_diff_marker:
        proves_item = partial(proves_item, include_diff_marker=True)
    matches = []
    for candidate in _worktree_candidates(base, item):
        if not _is_published(candidate):
            continue
        if pinned is None:
            if proves_item(candidate, item):
                matches.append((candidate, None))
            continue
        try:
            fd = os.open(candidate, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            continue
        pinned.callback(os.close, fd)
        directory = Path(f"/dev/fd/{fd}")
        if proves_item(candidate, item, directory=directory):
            matches.append((candidate, fd))
    # A checkout named after the item's own number is beyond doubt this item's,
    # so it wins over any closing issue's directory when several exist. Anything
    # still ambiguous after every accepted number is somebody's guess, not an answer.
    for number in (item.number, *accepted_worktree_numbers(item)):
        preferred = [
            (path, fd)
            for path, fd in matches
            if path.name.endswith(f"_{number}") and _is_published(path) and path.is_dir()
        ]
        if len(preferred) == 1:
            candidate, fd = preferred[0]
            if fd is not None:
                try:
                    if not candidate.samefile(Path(f"/dev/fd/{fd}")):
                        continue
                except OSError:
                    continue
            return (candidate, fd) if pinned is not None else candidate
    return None


def _worktree_candidates(base: Path, item: WorkItem) -> list[Path]:
    suffixes = tuple(f"_{number}" for number in accepted_worktree_numbers(item))
    return sorted(
        (
            candidate
            for candidate in base.iterdir()
            if candidate.is_dir() and candidate.name.endswith(suffixes)
        ),
        key=lambda candidate: candidate.name,
    )


def _require_repository_paths(repo: str, *paths: Path, git: GitHelper) -> None:
    """Reject occupied paths before any repository reuse can pull or fetch."""
    for path in paths:
        if path.exists():
            if not _is_published(path):
                raise RuntimeError(f"Path {path} is occupied by an incomplete checkout.")
            if not git.repository_matches(path, repo):
                raise RuntimeError(
                    f"Local directory {path} belongs to a different repository than {repo}."
                )
