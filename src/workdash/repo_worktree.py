"""Git worktree management for work items."""

import contextlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock
from typing import Literal
from weakref import WeakValueDictionary

from .git import GitHelper, verify_pr_checkout
from .github_client import GitHubClient
from .models import (
    WorkItem,
    WorkItemKind,
    WorkItemType,
    accepted_worktree_numbers,
    worktree_item_number,
)

_DestinationKey = tuple[Path]
_CreationKey = Path | _DestinationKey | tuple[Path, str] | tuple[_DestinationKey, str]
_CheckoutPublication = tuple[Path, str]
_creation_lock = Lock()
_creating: dict[_CreationKey, Future[_CheckoutPublication | None]] = {}
_selection_changes: WeakValueDictionary[_CreationKey, Event] = WeakValueDictionary()
_unpublished: set[_DestinationKey] = set()
_case_insensitive_workdirs: dict[Path, bool] = {}

_ISSUE_BRANCH_RE = re.compile(r"^issue-(\d+)$")
_FORK_INSPECTIONS_DIR = ".workdash-fork-inspections"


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


def require_same_repository_pr(item: WorkItem, head: tuple[str, str]) -> None:
    """Reject a split PR when its head repository is already known."""
    _, repo = head
    if repo.lower() != item.repo.lower():
        raise RuntimeError(
            f"{item.repo}#{item.number}: pull requests from another repository ({repo}) "
            "are unsupported; handle this PR manually."
        )


def existing_worktree_path(
    workdir: str,
    item: WorkItem,
    *,
    pinned: contextlib.ExitStack | None = None,
    git: GitHelper | None = None,
) -> Path | tuple[Path, int] | None:
    """Find a locally proven worktree without creating, fetching, or querying GitHub."""
    base = Path(workdir).expanduser()
    if not base.is_dir():
        return None
    git = git if git is not None else GitHelper()
    matches = []
    for candidate in _worktree_candidates(base, item):
        if not _is_published(candidate):
            continue
        if pinned is None:
            if git.worktree_proves_item(candidate, item):
                matches.append((candidate, None))
            continue
        try:
            fd = os.open(candidate, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            continue
        pinned.callback(os.close, fd)
        directory = Path(f"/dev/fd/{fd}")
        if git.worktree_proves_item(candidate, item, directory=directory):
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
            return (candidate, fd) if pinned is not None else candidate
    return None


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
        require_same_repository_pr(item, head)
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
    if not _is_published(main):
        return None
    worktree = git.find_worktree_for_branch(main, branch)
    if (
        worktree is None
        or not _is_published(main)
        or not _is_published(worktree)
        or not worktree.is_dir()
    ):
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
) -> str:
    """Ensure a worktree exists for the given work item and return its path.

    Clones the repository if it does not exist locally, fetches the latest
    changes, and creates a worktree checked out to the appropriate branch.

    :param str workdir: Base working directory (may use ~ for home).
    :param WorkItem item: The work item to prepare a worktree for.
    """
    checkout = prepare_worktree(
        workdir,
        item,
        git=git,
        github_client=github_client,
        todo_repository=todo_repository,
        expected_head=expected_head,
    )
    checkout.refresh()
    return str(checkout.path)


@dataclass(frozen=True)
class PreparedWorktree:
    """A published worktree and its refresh policy."""

    path: Path
    _git: GitHelper
    _head: tuple[str, str] | None = None
    _reused: bool = False
    claim_paths: tuple[Path, ...] = ()

    def refresh(self, *, mode: Literal["default", "upstream", "inspection"] = "default") -> None:
        """Verify new worktrees and refresh reused ones according to the action."""
        if not self._reused:
            # Inspection trusts the creator's setup rather than requiring an exact PR head.
            if mode != "inspection":
                verify_pr_checkout(self.path, self._head, git=self._git)
        elif mode in ("upstream", "inspection") or self._head is None:
            _pull_existing(self.path, git=self._git)
        else:
            self._git.refresh_pr_head(self.path, self._head)


def prepare_worktree(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper | None = None,
    github_client: GitHubClient | None = None,
    todo_repository: str = "",
    expected_head: tuple[str, str] | None = None,
) -> PreparedWorktree:
    """Resolve or create a worktree without refreshing an existing checkout."""
    return _prepare_worktree(
        workdir,
        item,
        git=git if git is not None else GitHelper(),
        github=github_client if github_client is not None else GitHubClient(),
        todo_repository=todo_repository,
        expected_head=expected_head,
    )


def inspection_worktree(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper,
    github_client: GitHubClient,
    todo_repository: str = "",
) -> str:
    """Prepare the working checkout for a terminal or fresh analysis."""
    if item.item_type != WorkItemType.PR:
        return ensure_worktree(
            workdir, item, git=git, github_client=github_client, todo_repository=todo_repository
        )
    existing, head = _resolve_inspection_pr(workdir, item, git=git, github=github_client)
    if existing is not None:
        _pull_existing(existing, git=git)
        return str(existing)
    assert head is not None
    if head[1].lower() != item.repo.lower():
        return str(
            _prepare_fork_checkout(
                workdir, item, head, git=git, github=github_client, refresh_existing_upstream=True
            )
        )
    checkout = _prepare_worktree(workdir, item, git=git, github=github_client, expected_head=head)
    checkout.refresh(mode="inspection")
    return str(checkout.path)


def existing_terminal_worktree(
    workdir: str, item: WorkItem, *, git: GitHelper, github_client: GitHubClient
) -> Path | None:
    """Find the terminal's checkout without creating it or waiting for publication."""
    if item.item_type == WorkItemType.PR:
        existing, head = _resolve_inspection_pr(workdir, item, git=git, github=github_client)
        if existing is not None:
            return existing
        assert head is not None
        branch, repo = head
        if repo.lower() != item.repo.lower():
            private, ordinary = _fork_checkout_candidates(workdir, item, head, git=git)
            if ordinary is not None:
                return ordinary
            if (
                private.exists()
                and _is_published(private)
                and git.branch_tracks_repository(private, *head)
            ):
                return private
            return None
    else:
        existing = existing_worktree_path(workdir, item, git=git)
        if existing is not None:
            return existing
        repo, branch = worktree_branch(item, github_client=github_client)
    return existing_worktree_for_branch(workdir, repo, branch, git=git)


def is_private_fork_checkout(workdir: str, path: Path) -> bool:
    """Whether the checkout is separate from the fork's ordinary worktrees."""
    return path.is_relative_to(Path(workdir).expanduser() / _FORK_INSPECTIONS_DIR)


def editor_worktree(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper,
    github_client: GitHubClient,
    todo_repository: str = "",
    expected_head: tuple[str, str] | None = None,
) -> Path:
    """Prepare an editor checkout without refreshing one the editor can reuse."""
    existing = existing_worktree_path(workdir, item, git=git)
    if existing is None and item.item_type == WorkItemType.PR:
        expected_head = expected_head or github_client.fetch_worktree_head(item)
        require_same_repository_pr(item, expected_head)
        if item.kind == WorkItemKind.AUTHORED_PR:
            branch, repo = expected_head
            existing = existing_worktree_for_branch(workdir, repo, branch, git=git)
            if existing is not None:
                verify_pr_checkout(existing, expected_head, git=git)
    if existing is not None:
        return existing
    return Path(
        ensure_worktree(
            workdir,
            item,
            git=git,
            github_client=github_client,
            todo_repository=todo_repository,
            expected_head=expected_head,
        )
    )


def prepare_review_checkout(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper,
    github_client: GitHubClient,
    todo_repository: str = "",
) -> tuple[Path, str]:
    """Find a checkout for detached review without refreshing its working branch."""
    head = github_client.fetch_worktree_head(item)
    branch, repo = head
    if repo.lower() != item.repo.lower():
        # Detached review doesn't need a working branch or a Branch Diff checkout.
        main = main_repo_path(workdir, repo)
        _ensure_clone(main, repo, None, git=git, github=github_client)
        return main, branch
    checkout = prepare_worktree(
        workdir,
        item,
        git=git,
        github_client=github_client,
        todo_repository=todo_repository,
        expected_head=head,
    )
    return checkout.path, branch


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
    base, head = (
        github_client.fetch_branchdiff_comparison(item)
        if item.item_type == WorkItemType.PR
        else (None, None)
    )
    if head is not None and head[1].lower() != item.repo.lower():
        path = _prepare_fork_checkout(
            workdir,
            item,
            head,
            git=git,
            github=github_client,
            refresh_existing_upstream=refresh_existing_upstream,
        )
        assert base is not None
        return path, git.fetch_pull_request_base(path, item.repo, base)

    if refresh_existing_upstream:
        checkout = prepare_worktree(
            workdir,
            item,
            git=git,
            github_client=github_client,
            todo_repository=todo_repository,
            expected_head=head,
        )
        # The dashboard follows the checkout's own upstream, even for a linked issue.
        checkout.refresh(mode="upstream")
        path = checkout.path
        git.refresh_same_repository_diff_base(path, base)
    else:
        path = editor_worktree(
            workdir,
            item,
            git=git,
            github_client=github_client,
            todo_repository=todo_repository,
            expected_head=head,
        )
    return path, f"origin/{base}" if base is not None else None


@dataclass(frozen=True)
class PullRequestCheckout:
    """An observed PR checkout, fixed once it has been published."""

    path: Path
    claim_paths: tuple[Path, ...]
    _pr: WorkItem
    _head: tuple[str, str]
    _workdir: str
    _git: GitHelper
    _issue: WorkItem
    _explicit: bool
    _selection_changes: tuple[Event, ...]
    _selection_keys: tuple[_CreationKey, ...]
    _destination_keys: tuple[_CreationKey, ...]
    _joined: frozenset[_CheckoutPublication]

    def prepare(self, *, github_client: GitHubClient) -> str:
        """Prepare the PR checkout, keeping local work on divergence."""
        checkout = self.resolve(github_client=github_client)
        checkout.refresh()
        return str(checkout.path)

    def resolve(self, *, github_client: GitHubClient) -> PreparedWorktree:
        """Prepare the checkout and its final claim paths without refreshing it."""
        return _prepare_worktree(
            self._workdir, self._pr, git=self._git, github=github_client, selected=self
        )

    def exists(self) -> bool:
        """Whether the selected checkout is available for use."""
        return self.path.exists() and _is_published(self.path)

    def claimable_paths(self) -> tuple[Path, ...] | None:
        """Return the checkout paths to check for pane claims, or defer to a later scan."""
        with _creation_lock:
            if not any(change.is_set() for change in self._selection_changes):
                return self.claim_paths
        return None

    @contextlib.contextmanager
    def protect_merge(
        self, head_sha: str, *, is_unclaimed: Callable[[], bool]
    ) -> Iterator[Literal["authorized", "defer", "unpublished"]]:
        """Keep the merge decision current without waiting on refresh or creation."""
        refresh = self._git.checkout_refresh_lock(self.path)
        if not refresh.acquire(blocking=False):
            yield "defer"
            return
        try:
            unpublished = False
            if self.exists() and self.claimable_paths() is not None:
                self.verify()
                unpublished = self.has_unpublished_work(head_sha, allow_behind=True)
            if not is_unclaimed():
                yield "defer"
                return
            # Creation stays optimistic through the final pane check.
            with _reserve_creation(
                self._selection_keys, unless_changed=self._selection_changes, for_merge=True
            ) as reserved:
                if not reserved:
                    yield "defer"
                else:
                    yield "unpublished" if unpublished else "authorized"
        finally:
            refresh.release()

    def verify(self) -> None:
        verify_pr_checkout(self.path, self._head, git=self._git)

    def refresh(self) -> None:
        """Refresh the existing checkout only if it tracks this PR's head."""
        self._git.refresh_pr_head(self.path, self._head)

    def has_unpublished_work(self, head_sha: str, *, allow_behind: bool) -> bool:
        return self._git.has_unpublished_work(self.path, head_sha, allow_behind=allow_behind)


def select_pull_request_checkout(
    workdir: str,
    issue: WorkItem,
    pr: WorkItem,
    head: tuple[str, str],
    *,
    explicit: bool,
    git: GitHelper,
    wait_for_creation: bool = True,
) -> PullRequestCheckout | None:
    """Find the PR checkout without reserving it; a nonwaiting caller can defer."""
    require_same_repository_pr(pr, head)
    repo = issue.todo_target or issue.repo
    canonical = worktree_path(workdir, repo, issue.number, todo=issue.todo_target is not None)
    branch, head_repo = head
    main = main_repo_path(workdir, head_repo).resolve()
    alternate = worktree_path(workdir, head_repo, pr.number) if explicit else None
    canonical_keys = _checkout_keys(canonical, repo)
    alternate_keys = _checkout_keys(alternate, head_repo) if alternate is not None else ()
    joined = set()
    while True:
        # Observe before consulting Git; only the keys used by the policy can invalidate it.
        with _creation_lock:
            branch_keys = _watched_branch_keys(main, branch)
            clone_keys = ()
            if not wait_for_creation:
                # Merge must watch a cold clone; preparation already waits in _ensure_clone.
                clone_exists = main.is_dir()
                clone_keys = tuple(
                    key for key, _ in branch_keys if not clone_exists or key in _unpublished
                )
            watched = {
                key: (_creating.get(key), _selection_changes.setdefault(key, Event()))
                for key in (*canonical_keys, *alternate_keys, *branch_keys, *clone_keys)
            }
        path = _select_pull_request_path(canonical, alternate, repo, head, git=git)
        creation_keys = canonical_keys if path == canonical else alternate_keys
        occupied = path.exists()
        published = _is_published(path)
        ready = occupied and published
        # A published canonical checkout still informs selection but is not being created.
        selection_keys = creation_keys if path == canonical else (*canonical_keys, *creation_keys)
        selection_keys = (*selection_keys, *branch_keys)
        if not occupied and published:
            selection_keys += clone_keys
        active = next(
            (watched[key][0] for key in selection_keys if watched[key][0] is not None), None
        )
        if not occupied and published and active is None:
            match = existing_worktree_for_branch(workdir, head_repo, branch, git=git)
            if match is not None:
                path, ready = match, True
        changes = tuple(watched[key][1] for key in selection_keys)
        if active is not None:
            if not wait_for_creation:
                return None
            if publication := active.result():
                joined.add(publication)
            continue
        paths = (canonical,) if path == canonical else (canonical, path)
        checkout = PullRequestCheckout(
            path,
            paths,
            pr,
            head,
            workdir,
            git,
            issue,
            explicit,
            changes,
            (*selection_keys, *_checkout_keys(path, head_repo)),
            () if ready else creation_keys,
            frozenset(joined),
        )
        if checkout.claimable_paths() is not None:
            return checkout
        if not wait_for_creation:
            return None


@contextlib.contextmanager
def analysis_worktree(
    workdir: str, item: WorkItem, *, git: GitHelper, github_client, todo_repository: str = ""
):
    """Reuse item work or temporarily check out the target's default branch."""
    if item.item_type == WorkItemType.PR:
        yield inspection_worktree(
            workdir, item, git=git, github_client=github_client, todo_repository=todo_repository
        )
        return

    repo, branch = worktree_branch(item, github_client=github_client)
    main = main_repo_path(workdir, repo)
    wt = worktree_path(workdir, repo, worktree_item_number(item), todo=item.todo_target is not None)
    # Only an occupied, published path can be unexpected. Check before discovery.
    occupied = wt.exists() and _is_published(wt)
    existing = existing_worktree_path(workdir, item, git=git) or existing_worktree_for_branch(
        workdir, repo, branch, git=git
    )
    if existing is not None:
        _pull_existing(existing, git=git)
        yield str(existing)
        return
    if occupied:
        _require_repository_paths(repo, wt, git=git)
        raise RuntimeError(f"Worktree path {wt} is already occupied.")
    _ensure_clone(main, repo, item.todo_target, git=git, github=github_client)
    try:
        git.refresh_origin_head(main, configure_fetch=False)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip() or f"exit code {error.returncode}"
        raise RuntimeError(f"Failed to refresh origin/HEAD in {main}: {detail}") from error
    with git.detached_worktree(
        main, "origin/HEAD", prefix="workdash-analysis-", name=wt.name
    ) as path:
        yield str(path)


@contextlib.contextmanager
def review_worktree(checkout: Path, branch: str, head_sha: str, *, git: GitHelper):
    """Fetch the PR head and open a disposable checkout at the observed commit."""
    git.fetch_origin_branch(checkout, branch)
    with git.detached_worktree(
        checkout, head_sha, prefix="workdash-review-", name="checkout", warn_on_cleanup_failure=True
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


def _resolve_inspection_pr(
    workdir: str, item: WorkItem, *, git: GitHelper, github: GitHubClient
) -> tuple[Path | None, tuple[str, str] | None]:
    existing = existing_worktree_path(workdir, item, git=git)
    # A linked issue's checkout alone doesn't prove the PR is from the base repo.
    if existing is not None and (
        item.is_cross_repository is False
        or (item.is_cross_repository is None and existing.name.endswith(f"_{item.number}"))
    ):
        return existing, None
    head = github.fetch_worktree_head(item)
    return (existing if head[1].lower() == item.repo.lower() else None), head


def _prepare_fork_checkout(
    workdir: str,
    item: WorkItem,
    head: tuple[str, str],
    *,
    git: GitHelper,
    github: GitHubClient,
    refresh_existing_upstream: bool,
) -> Path:
    """Prepare the fork's working checkout without fetching its comparison base."""
    branch, repo = head
    path, existing = _fork_checkout_candidates(workdir, item, head, git=git)
    if existing is not None:
        if refresh_existing_upstream:
            git.refresh_pr_head(existing, head)
        return existing

    with _clone_destination(path, repo, git=git) as create:
        if create:
            github.clone_repository(repo, path, branch=branch)
        if create or not refresh_existing_upstream:
            # Verify before publication so a failed clone can be rolled back.
            verify_pr_checkout(path, head, git=git)
            return path
    git.refresh_pr_head(path, head)
    return path


def _fork_checkout_candidates(
    workdir: str, item: WorkItem, head: tuple[str, str], *, git: GitHelper
) -> tuple[Path, Path | None]:
    """Return the private destination and any eligible ordinary checkout."""
    branch, repo = head
    # A private clone keeps this PR's branch out of ordinary worktrees and survives issue linking.
    private = Path(workdir).expanduser() / _FORK_INSPECTIONS_DIR / item.repo.lower()
    path = worktree_path(str(private / str(item.number)), repo, item.number)
    if not path.exists():
        existing = existing_worktree_for_branch(workdir, repo, branch, git=git)
        if existing is not None and git.branch_tracks_repository(existing, *head):
            return path, existing
    return path, None


@dataclass
class _CheckoutCreation:
    published: _CheckoutPublication | None = None
    joined: set[_CheckoutPublication] = field(default_factory=set)


def _select_pull_request_path(
    canonical: Path,
    alternate: Path | None,
    issue_repo: str,
    head: tuple[str, str],
    *,
    git: GitHelper,
) -> Path:
    branch, _ = head
    if (
        alternate is not None
        and canonical.exists()
        and _is_published(canonical)
        and git.is_worktree_root(canonical)
        and not git.branch_tracks_repository(canonical, *head)
    ):
        current = git.get_current_branch(canonical)
        if (
            current
            and current != branch
            and git.branch_tracks_repository(canonical, current, issue_repo)
        ):
            return alternate
    return canonical


def _prepare_worktree(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper,
    github: GitHubClient,
    todo_repository: str = "",
    expected_head: tuple[str, str] | None = None,
    selected: PullRequestCheckout | None = None,
) -> PreparedWorktree:
    is_pr = item.item_type == WorkItemType.PR
    todo_target = item.todo_target
    if selected is None:
        if expected_head is not None:
            require_same_repository_pr(item, expected_head)
        existing = existing_worktree_path(workdir, item, git=git)
        if existing is not None:
            return PreparedWorktree(existing, git, expected_head, _reused=True)
        if expected_head is None:
            repo, branch = worktree_branch(item, github_client=github)
        else:
            branch, repo = expected_head
        path = worktree_path(
            workdir, repo, worktree_item_number(item), todo=todo_target is not None
        )
    else:
        branch, repo = selected._head
    main = main_repo_path(workdir, repo)
    if selected is None or selected._destination_keys:
        _probe_workdir_case(main.parent.resolve())
    branch_key = (_destination_key(main.resolve()), branch)

    def find_existing_branch_checkout(destination: Path) -> Path | None:
        cloned = _ensure_clone(
            main, repo, todo_target, git=git, github=github, create=not destination.exists()
        )
        checkout = existing_worktree_for_branch(workdir, repo, branch, git=git)
        # A clone made for this attempt is not an existing checkout for the item.
        if cloned and checkout is not None and checkout.resolve() == main.resolve():
            return None
        return checkout

    creation = _CheckoutCreation()
    diverged = False
    with contextlib.ExitStack() as reservation:
        if selected is None:
            keys = (*_checkout_keys(path, repo), branch_key)
            reservation.enter_context(_reserve_creation(keys, creation=creation))
            existing = existing_worktree_path(workdir, item, git=git)
            if existing is None:
                _require_repository_paths(repo, path, git=git)
                existing = find_existing_branch_checkout(path)
            claim_paths = ()
        else:
            while selected._destination_keys:
                reserved = reservation.enter_context(
                    _reserve_creation(
                        (*selected._destination_keys, branch_key),
                        creation=creation,
                        unless_changed=selected._selection_changes,
                    )
                )
                if reserved:
                    if selected.path.exists():
                        break
                    branch_checkout = find_existing_branch_checkout(selected.path)
                    if branch_checkout is None:
                        break
                    if _destination_key(branch_checkout.resolve()) != branch_key[0]:
                        raise RuntimeError(
                            f"Cannot prepare selected worktree {selected.path}: branch {branch} "
                            f"is already checked out at {branch_checkout}."
                        )
                    creation.joined.update(selected._joined)
                # Selection may wait on creation, so release the provisional destination first.
                reservation.close()
                selected = select_pull_request_checkout(
                    workdir,
                    selected._issue,
                    item,
                    selected._head,
                    explicit=selected._explicit,
                    git=git,
                )
                assert selected is not None
            path, expected_head = selected.path, selected._head
            creation.joined.update(selected._joined)
            existing = path if path.exists() else None
            if existing is not None and not _is_published(existing):
                raise RuntimeError(f"Worktree path {path} is occupied by an incomplete checkout.")
            if existing is None and not selected._destination_keys:
                raise RuntimeError(f"Selected worktree {path} no longer exists.")
            claim_paths = selected.claim_paths
        if existing is None:
            if path.exists():
                raise RuntimeError(f"Worktree path {path} is already occupied.")
            ordinary_issue = not is_pr and todo_target is None

            if not ordinary_issue:
                _refresh_checkout_base(main, repo, is_pr=is_pr, git=git)

            if git.local_branch_exists(main, branch):
                start_ref = None
            elif ordinary_issue:
                _refresh_checkout_base(main, repo, is_pr=False, git=git)
                start_ref = _issue_start_point(
                    main, item, branch, todo_repository, git=git, github=github
                )
            else:
                start_ref = f"origin/{branch}" if is_pr else "origin/HEAD"
            key = _destination_key(path.resolve())
            with _reserve_creation((key,)), _unpublished_path(path, key):
                diverged = git.create_worktree(
                    main,
                    path,
                    branch,
                    start_ref,
                    pr_head_repo=repo if is_pr else None,
                    pull_existing=ordinary_issue,
                )
            creation.published = path.resolve(), item.repo.lower()

    # Reconciliation stops the initiating action, not publication to waiters.
    if diverged:
        raise RuntimeError(
            f"Failed to update {branch} from origin/{branch} in {path}; "
            "reconcile the local branch with the pull request head before retrying."
        )
    if existing is None:
        return PreparedWorktree(path, git, expected_head, claim_paths=claim_paths)
    reused = (existing.resolve(), item.repo.lower()) not in creation.joined
    return PreparedWorktree(existing, git, expected_head, reused, claim_paths)


def _pull_existing(existing: Path, *, git: GitHelper) -> None:
    # Local divergence or missing upstream shouldn't block the user.
    with contextlib.suppress(subprocess.CalledProcessError, OSError):
        git.pull_ff_only(existing)


def _checkout_keys(path: Path, repo: str) -> tuple[_CreationKey, ...]:
    path = path.resolve()
    repository = GitHelper.repository_identity(repo)
    if repository and repository[0] == "github.com":
        return path, (path.parent, path.name.lower())
    return (path,)


@contextlib.contextmanager
def _reserve_creation(
    keys: tuple[_CreationKey, ...],
    *,
    creation: _CheckoutCreation | None = None,
    unless_changed: tuple[Event, ...] = (),
    for_merge: bool = False,
):
    keys = tuple(dict.fromkeys(keys))
    while True:
        with _creation_lock:
            changed = any(change.is_set() for change in unless_changed)
            active = next((_creating[key] for key in keys if key in _creating), None)
            if not changed and active is None:
                done: Future[_CheckoutPublication | None] = Future()
                for key in keys:
                    _creating[key] = done
                    if change := _selection_changes.pop(key, None):
                        change.set()
                break
        if changed or for_merge:
            yield False
            return
        published = active.result()
        if creation is not None and published is not None:
            creation.joined.add(published)
    try:
        yield True
    except BaseException as exc:
        if not for_merge:
            done.set_exception(exc)
        raise
    finally:
        with _creation_lock:
            for key in keys:
                del _creating[key]
            if not done.done():
                done.set_result(creation.published if creation is not None else None)


def _destination_key(resolved: Path) -> _DestinationKey:
    if _case_insensitive_workdirs.get(resolved.parent):
        resolved = resolved.with_name(resolved.name.casefold())
    return (resolved,)


def _watched_branch_keys(main: Path, branch: str) -> tuple[tuple[_DestinationKey, str], ...]:
    key = _destination_key(main), branch
    if main.parent in _case_insensitive_workdirs:
        return (key,)
    # A selection made before the first clone probe must survive either result.
    folded = main.with_name(main.name.casefold())
    return (key,) if folded == main else (key, ((folded,), branch))


def _is_published(path: Path) -> bool:
    resolved = path.resolve()
    with _creation_lock:
        return _destination_key(resolved) not in _unpublished


@contextlib.contextmanager
def _unpublished_path(path: Path, key: _DestinationKey):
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
    main: Path, repo: str, todo_target: str | None, *, git: GitHelper, github, create: bool = True
) -> bool:
    """Ensure the backing clone is ready and report whether this call created it."""
    with _clone_destination(main, repo, git=git, create=create) as clone:
        if clone:
            if todo_target is not None and ":" in repo:
                git.clone_repository(repo, main)
            else:
                github.clone_repository(repo, main)
    return clone


@contextlib.contextmanager
def _clone_destination(
    path: Path, repo: str, *, git: GitHelper, create: bool = True
) -> Iterator[bool]:
    """Reserve a destination until its clone is published or rolled back."""
    _probe_workdir_case(path.parent.resolve())
    key = _destination_key(path.resolve())
    with _reserve_creation((key,)):
        if path.exists():
            _require_repository_paths(repo, path, git=git)
            yield False
        elif not create:
            yield False
        else:
            with _unpublished_path(path, key):
                # Git's path-conditional config and hooks need the final destination.
                path.mkdir(parents=True)
                try:
                    yield True
                except BaseException:
                    with contextlib.suppress(FileNotFoundError):
                        shutil.rmtree(path)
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
