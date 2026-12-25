"""Git worktree management for work items."""

import contextlib
import fcntl
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Event
from uuid import uuid4

from .git import GitHelper, RepositoryTarget
from .github_client import GitHubClient
from .models import WorkItem, WorkItemType, accepted_worktree_numbers, worktree_item_number

_ISSUE_BRANCH_RE = re.compile(r"^issue-(\d+)$")
_ITEM_PATH_RE = re.compile(r".+_.+_[1-9][0-9]*")


class CheckoutCloneInProgress(RuntimeError):
    """The shared checkout is not ready to use yet."""


def main_repo_path(workdir: str, repo: str | RepositoryTarget) -> Path:
    """Return the ordinary clone location."""
    target = _resolve_target(repo) if isinstance(repo, str) else repo
    name = "_".join(target.path.rsplit("/", 2)[-2:])
    # Keep numbered GitHub bases at their established location so a case change
    # cannot take another item's worktree path.
    if target.checkout_host == "github.com" and (
        not target.shorthand or _ITEM_PATH_RE.fullmatch(name)
    ):
        name = name.lower()
    return Path(workdir).expanduser() / name


def ensure_project_checkout(
    workdir: str,
    target: RepositoryTarget,
    *,
    git: GitHelper,
    github_client: GitHubClient,
    unattended: Event,
) -> Path:
    """Return a verified shared checkout without updating it or prompting on the dashboard."""
    project = target.reference
    guidance = "Check repository access and configure Git credentials on the dashboard."

    def clone_chat(path: Path) -> None:
        nonlocal guidance
        if unattended.is_set():
            raise RuntimeError("The Workdash server is stopping.")
        try:
            with _owned_clone(path) as config:
                clone = github_client.clone_repository if target.shorthand else git.clone_repository
                clone(target.clone_reference, path, unattended=unattended, config=config)
                if not git.repository_matches(path, target):
                    raise RuntimeError(
                        f"Cloned checkout belongs to a different repository than {project}."
                    )
                if unattended.is_set():
                    raise RuntimeError("The Workdash server is stopping.")
        except BaseException:
            if os.path.lexists(path):
                guidance = f"Inspect {path} and move it aside before retrying."
            raise

    try:
        if unattended.is_set():
            raise RuntimeError("The Workdash server is stopping.")
        main, _ = _reuse_or_clone_base(workdir, target, clone_chat, git=git)
        return main
    except CheckoutCloneInProgress as error:
        raise CheckoutCloneInProgress(
            f"Project {project} is busy; retry once it is ready."
        ) from error
    except (OSError, RuntimeError) as error:
        raise RuntimeError(
            f"Cannot prepare the shared checkout for {project}: {error}\n{guidance}"
        ) from error


def worktree_path(workdir: str, repo: str, number: int, *, todo: bool = False) -> Path:
    """Return the worktree directory for a work item in the given repo.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    :param int number: The issue or PR number.
    :param bool todo: Return the targeted todo worktree instead of the
        repository's own worktree for that number.
    """
    name = GitHelper().worktree_name(repo, number, todo=todo)
    if not name or "/" in name:
        raise ValueError(f"Invalid repo format {repo!r}, expected 'owner/repo'")
    return Path(workdir).expanduser() / name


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
    # A linked issue can have its own checkout, so prefer proven exact PR matches.
    exact = [match for match in matches if match[0].name.endswith(f"_{item.number}")]
    match = exact[0] if len(exact) == 1 else None
    if match is None and item.item_type == WorkItemType.PR:
        match = _existing_standalone_pr_checkout(workdir, item, git=git, pinned=pinned)
    if match is None:
        for number in accepted_worktree_numbers(item):
            if number == item.number:
                continue
            preferred = [match for match in matches if match[0].name.endswith(f"_{number}")]
            if len(preferred) == 1:
                match = preferred[0]
                break
    if match is None:
        return None
    candidate, fd = match
    return (candidate, fd) if pinned is not None else candidate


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
        branch, repo = (github_client or GitHubClient()).fetch_worktree_head(item)
        return repo, branch
    return item.repo, f"issue-{item.number}"


def existing_worktree_for_branch(
    workdir: str, repo: str, branch: str, *, git: GitHelper | None = None
) -> Path | None:
    """Return the item worktree git already tracks for a branch of a repository.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    :param str branch: Branch the checkout is expected to hold.
    """
    git = git if git is not None else GitHelper()
    target = _resolve_target(repo)
    main = _find_base_checkout(_base_checkout_paths(workdir, target), target, git=git)
    if main is None:
        return None
    worktree = git.find_worktree_for_branch(main, branch)
    if worktree is not None:
        _require_repository_paths(target, worktree, git=git)
    return worktree


def ensure_worktree(
    workdir: str,
    item: WorkItem,
    *,
    git: GitHelper | None = None,
    github_client=None,
    todo_repository: str = "",
) -> str:
    """Ensure a worktree exists for the given work item and return its path.

    Clones the repository if it does not exist locally, fetches the latest
    changes, and creates a worktree checked out to the appropriate branch.

    :param str workdir: Base working directory (may use ~ for home).
    :param WorkItem item: The work item to prepare a worktree for.
    """
    git = git if git is not None else GitHelper()
    github = github_client if github_client is not None else GitHubClient()
    existing = existing_worktree_path(workdir, item, git=git)
    if existing is not None:
        return _update_existing_worktree(existing, item, git=git)

    todo_target = item.todo_target
    repo, branch = worktree_branch(item, github_client=github)
    main, wt, git_existing = _prepare_worktree_base(
        workdir, item, repo, branch, git=git, github_client=github
    )
    if git_existing is not None:
        with contextlib.suppress(subprocess.CalledProcessError, OSError):
            git.pull_ff_only(git_existing)
        if item.item_type == WorkItemType.PR and repo.lower() != item.repo.lower():
            git.ensure_upstream_remote(main, item.repo)
            git.fetch_remote(main, "upstream")
        return str(git_existing)

    if (
        item.item_type != WorkItemType.PR
        and todo_target is None
        and git.local_branch_exists(main, branch)
    ):
        _add_worktree(main, wt, branch, "origin/HEAD", git=git)
        with contextlib.suppress(subprocess.CalledProcessError, OSError):
            git.pull_ff_only(wt)
        return str(wt)
    if item.item_type == WorkItemType.PR:
        return str(_create_pull_request_worktree(workdir, main, wt, item, (branch, repo), git=git))
    try:
        _refresh_origin_head(main)
    except (subprocess.CalledProcessError, OSError, RuntimeError) as exc:
        raise RuntimeError(
            f"Cannot determine the remote default branch for {repo} in {main}; "
            "check origin and retry."
        ) from exc
    git.fetch_remote(main, "origin")
    git.fast_forward_default_branch(main)
    if todo_target is not None:
        _add_worktree(main, wt, branch, "origin/HEAD", git=git)
    else:
        if not git.fetch_origin_branch(main, branch, missing_ok=True):
            if item.repo.lower() == todo_repository.lower():
                _add_worktree(main, wt, branch, "origin/HEAD", git=git)
                return str(wt)
            try:
                github.create_issue_branch(repo, item.number, branch)
            except RuntimeError:
                found = False
                with contextlib.suppress(OSError, RuntimeError):
                    found = git.fetch_origin_branch(main, branch, missing_ok=True)
                if not found:
                    _add_worktree(main, wt, branch, "origin/HEAD", git=git)
                    return str(wt)
            else:
                git.fetch_origin_branch(main, branch)
        _add_worktree(main, wt, branch, f"origin/{branch}", git=git)
    return str(wt)


@dataclass
class PullRequestCheckout:
    """The checkout selected for an exact PR and its observed head branch.

    ``path`` identifies the actual checkout after preparation; ``claim_paths``
    remains the set of pre-launch candidates.
    """

    path: Path
    claim_paths: tuple[Path, ...]
    _pr: WorkItem
    _head: tuple[str, str]
    _workdir: str
    _git: GitHelper

    def prepare(self, *, github_client: GitHubClient) -> str:
        """Prepare and return the actual checkout path, keeping local work on divergence."""
        git, path = self._git, self.path
        if path.exists():
            self.verify()
            _update_existing_worktree(path, self._pr, git=git)
        else:
            _, repo = self._head
            main, _ = _prepare_ordinary_base(
                self._workdir, _resolve_target(repo), path, git=git, github_client=github_client
            )
            self.path = _create_pull_request_worktree(
                self._workdir,
                main,
                path,
                self._pr,
                self._head,
                git=git,
                keep_on_divergence=True,
            )
        self.verify()
        return str(self.path)

    def verify(self) -> None:
        verify_pr_checkout(self.path, self._head, git=self._git)

    def has_unpublished_work(self, head_sha: str, *, allow_behind: bool) -> bool:
        return self._git.has_unpublished_work(
            self.path, head_sha, published_repo=self._head[1] if allow_behind else None
        )


def select_pull_request_checkout(
    workdir: str,
    issue: WorkItem,
    pr: WorkItem,
    head: tuple[str, str],
    *,
    explicit: bool,
    git: GitHelper,
) -> PullRequestCheckout:
    """Select the checkout to prepare and the paths that can hold a coding claim."""
    repo, _ = worktree_branch(issue)
    canonical = worktree_path(workdir, repo, issue.number, todo=issue.todo_target is not None)
    selected = canonical
    branch, head_repo = head
    canonical_tracks_head = canonical.exists() and git.branch_tracks_repository(canonical, *head)
    if explicit and not canonical_tracks_head and git.is_worktree_root(canonical):
        current = git.get_current_branch(canonical)
        if current and current != branch and git.branch_tracks_repository(canonical, current, repo):
            selected = worktree_path(workdir, head_repo, pr.number)
    standalone = None
    if head_repo.lower() != pr.repo.lower():
        standalone = _standalone_pr_path(workdir, pr)
        if not canonical_tracks_head:
            existing = _existing_standalone_pr_checkout(workdir, pr, git=git)
            if existing is not None:
                selected, _ = existing
                verify_pr_checkout(selected, head, git=git)
    if not selected.exists():
        selected = existing_worktree_for_branch(workdir, head_repo, branch, git=git) or selected
    paths = tuple(
        dict.fromkeys(path for path in (canonical, selected, standalone) if path is not None)
    )
    return PullRequestCheckout(selected, paths, pr, head, workdir, git)


def verify_pr_checkout(path: str | Path, head: tuple[str, str] | None, *, git: GitHelper) -> None:
    """Require a checkout to track the PR head when one is specified."""
    if head is not None and not git.branch_tracks_repository(Path(path), *head):
        branch, repo = head
        raise RuntimeError(
            f"Cannot verify worktree {path} is on {repo}'s branch {branch}. "
            "Verify the checkout and configure its upstream to the PR head branch."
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
    if existing_worktree_path(workdir, item, git=git) is not None:
        yield ensure_worktree(
            workdir, item, git=git, github_client=github_client, todo_repository=todo_repository
        )
        return

    repo, branch = worktree_branch(item, github_client=github_client)
    main, wt, git_existing = _prepare_worktree_base(
        workdir, item, repo, branch, git=git, github_client=github_client
    )
    if git_existing is not None:
        yield ensure_worktree(
            workdir, item, git=git, github_client=github_client, todo_repository=todo_repository
        )
        return
    _refresh_origin_head(main, configure_fetch=False)
    with tempfile.TemporaryDirectory(prefix="workdash-analysis-") as directory:
        path = Path(directory) / wt.name
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(path), "origin/HEAD"],
            cwd=main,
            check=True,
            capture_output=True,
            text=True,
        )
        try:
            yield str(path)
        finally:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(path)],
                cwd=main,
                check=True,
                capture_output=True,
                text=True,
            )


def get_merge_base(worktree: str, *, git: GitHelper | None = None) -> str | None:
    """Return the merge-base commit between HEAD and origin's default branch.

    Returns None if the merge-base cannot be determined (e.g. shallow clone).
    """
    return (git if git is not None else GitHelper()).merge_base_with_origin_default(worktree)


def issue_branch_number(branch: str) -> int | None:
    """Return the issue number of a branch named the way ``ensure_worktree`` names an issue's."""
    match = _ISSUE_BRANCH_RE.match(branch)
    return int(match.group(1)) if match else None


def _update_existing_worktree(existing: Path, item: WorkItem, *, git: GitHelper) -> str:
    # Local divergence or missing upstream shouldn't block the user.
    with contextlib.suppress(subprocess.CalledProcessError, OSError):
        git.pull_ff_only(existing)
    # A fork's base branches are only reachable through the upstream remote.
    if item.item_type == WorkItemType.PR and not git.repository_matches(existing, item.repo):
        with contextlib.suppress(RuntimeError):
            git.fetch_remote(existing, "upstream")
    return str(existing)


def _create_pull_request_worktree(
    workdir: str,
    main: Path,
    wt: Path,
    item: WorkItem,
    head: tuple[str, str],
    *,
    git: GitHelper,
    keep_on_divergence: bool = False,
) -> Path:
    branch, repo = head
    fork = repo.lower() != item.repo.lower()
    cached_default = git.resolve_origin_head(main, refresh=False) if fork else ""
    default = cached_default.partition("/")[2]
    if fork and (not default or (default != branch and git.get_current_branch(main) == branch)):
        default = _advertised_origin_head_ref(main).removeprefix("refs/heads/")
    if default != branch:
        git.fetch_remote(main, "origin")
        if cached_default:
            # Pruning can invalidate origin/HEAD before the shared clone switches branches.
            default = git.resolve_origin_head(main, refresh=False).partition("/")[2]
            if not default:
                default = _advertised_origin_head_ref(main).removeprefix("refs/heads/")
    if fork and default == branch:
        checkout = _standalone_pr_path(workdir, item)
        origin = git.remote_url(main, "origin")
        if origin is None:
            raise RuntimeError(f"Cannot determine origin for {repo} in {main}.")
        # Clone at the final path so checkout-scoped Git configuration applies.
        with _clone_destination(checkout, _resolve_target(repo)), _owned_clone(checkout) as config:
            git.clone_repository(origin, checkout, branch=branch, config=config)
            git.ensure_upstream_remote(checkout, item.repo)
            verify_pr_checkout(checkout, head, git=git)
            git.fetch_remote(checkout, "upstream")
        return checkout

    git.fast_forward_default_branch(main)
    if fork:
        git.ensure_upstream_remote(main, item.repo)
        git.fetch_remote(main, "upstream")
    local_branch = git.local_branch_exists(main, branch)
    _add_worktree(main, wt, branch, f"origin/{branch}", git=git)
    if local_branch:
        git.set_branch_upstream(main, branch)
        try:
            git.fast_forward_branch(wt, f"origin/{branch}")
        except (subprocess.CalledProcessError, OSError) as exc:
            if keep_on_divergence:
                raise RuntimeError(
                    f"Cannot update worktree {wt} to {repo}’s branch {branch}. "
                    "Reconcile the local branch with the pull request head before retrying."
                ) from exc
            try:
                subprocess.run(
                    ["git", "worktree", "remove", str(wt)],
                    cwd=main,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except (subprocess.CalledProcessError, OSError) as cleanup_exc:
                raise RuntimeError(
                    f"Failed to update {branch} from origin/{branch}; "
                    f"remove or resolve the worktree at {wt} before retrying. "
                    f"Cleanup failed: {cleanup_exc}"
                ) from exc
            raise RuntimeError(
                f"Failed to update {branch} from origin/{branch}; "
                "reconcile the local branch with the pull request head before retrying."
            ) from exc
    return wt


def _advertised_origin_head_ref(main: Path) -> str:
    remote_head = subprocess.run(
        ["git", "ls-remote", "--symref", "origin", "HEAD"],
        cwd=main,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    default_ref = next(
        (line.split()[1] for line in remote_head.splitlines() if line.startswith("ref: ")),
        None,
    )
    if default_ref is None or not default_ref.startswith("refs/heads/"):
        raise RuntimeError("Failed to determine origin's default branch.")
    return default_ref


def _refresh_origin_head(main: Path, *, configure_fetch: bool = True) -> None:
    default_ref = _advertised_origin_head_ref(main)
    branch = default_ref.removeprefix("refs/heads/")
    fetch_spec = f"+{default_ref}:refs/remotes/origin/{branch}"
    if configure_fetch:
        fetch_specs = subprocess.run(
            ["git", "config", "--get-all", "remote.origin.fetch"],
            cwd=main,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        if (
            fetch_spec not in fetch_specs
            and "+refs/heads/*:refs/remotes/origin/*" not in fetch_specs
        ):
            subprocess.run(
                [
                    "git",
                    "config",
                    "--add",
                    "remote.origin.fetch",
                    "+refs/heads/*:refs/remotes/origin/*",
                ],
                cwd=main,
                check=True,
                capture_output=True,
                text=True,
            )
    subprocess.run(
        ["git", "fetch", "origin", fetch_spec],
        cwd=main,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "remote", "set-head", "origin", branch],
        cwd=main,
        check=True,
        capture_output=True,
        text=True,
    )


def _standalone_pr_path(workdir: str, pr: WorkItem) -> Path:
    return worktree_path(
        str(Path(workdir).expanduser() / ".workdash-pr"), pr.repo.lower(), pr.number
    )


def _existing_standalone_pr_checkout(
    workdir: str, pr: WorkItem, *, git: GitHelper, pinned: contextlib.ExitStack | None = None
) -> tuple[Path, int | None] | None:
    path = _standalone_pr_path(workdir, pr)
    lock = _destination_lock(path)
    with contextlib.ExitStack() as proof:
        try:
            reader = proof.enter_context(lock.open("rb"))
        except FileNotFoundError:
            return None  # Standalone PR clones are always reserved before creation.
        _try_lock(reader, fcntl.LOCK_SH, f"A clone of {path} is in progress")
        if not (path / ".git").is_dir():
            return None
        if _incomplete_checkout_marker(path, lock).exists():
            raise RuntimeError(f"Found an incomplete checkout at {path}; move it aside and retry.")
        fd = None
        directory = path
        if pinned is not None:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            except OSError:
                return None
            pinned.callback(os.close, fd)
            directory = Path(f"/dev/fd/{fd}")
        origin = git.remote_repo(directory, "origin")
        upstream = git.remote_repo(directory, "upstream")
        branch = git.get_current_branch(directory)
        if (
            origin
            and upstream
            and branch
            and origin.lower() != pr.repo.lower()
            and upstream.lower() == pr.repo.lower()
            and git.branch_tracks_repository(directory, branch, origin)
        ):
            return path, fd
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


def _prepare_worktree_base(
    workdir: str,
    item: WorkItem,
    repo: str,
    branch: str,
    *,
    git: GitHelper,
    github_client: GitHubClient,
) -> tuple[Path, Path, Path | None]:
    """Select the checkout paths, reusing tracked work before cloning the base."""
    wt = worktree_path(workdir, repo, worktree_item_number(item), todo=item.todo_target is not None)
    main, existing = _prepare_ordinary_base(
        workdir, _resolve_target(repo), wt, git=git, github_client=github_client, branch=branch
    )
    return main, wt, existing


def _resolve_target(repo: str) -> RepositoryTarget:
    target = GitHelper.resolve_repository(repo)
    if target is None:
        raise ValueError(
            f"Invalid repo format {repo!r}, expected 'owner/repo' or a supported Git URL"
        )
    return target


def _prepare_ordinary_base(
    workdir: str,
    target: RepositoryTarget,
    worktree: Path,
    *,
    git: GitHelper,
    github_client: GitHubClient,
    branch: str | None = None,
) -> tuple[Path, Path | None]:
    """Reuse a base checkout or clone at the ordinary path when it is available."""
    _require_repository_paths(target, worktree, git=git)

    def clone_for_worktree(path: Path) -> None:
        if target.shorthand:
            git.clone_github_repository(target.reference, path, github_client=github_client)
        else:
            git.clone_repository(target.clone_reference, path)

    main, cloned = _reuse_or_clone_base(
        workdir, target, clone_for_worktree, git=git, worktree=worktree
    )
    if cloned:
        return main, None

    existing = git.find_worktree_for_branch(main, branch) if branch is not None else None
    if existing is not None:
        _require_repository_paths(target, existing, git=git)
    elif os.path.lexists(worktree):
        raise RuntimeError(f"Worktree path {worktree} is already occupied.")
    return main, existing


def _reuse_or_clone_base(
    workdir: str,
    target: RepositoryTarget,
    clone: Callable[[Path], None],
    *,
    git: GitHelper,
    worktree: Path | None = None,
) -> tuple[Path, bool]:
    """Return the base and whether it was cloned, locking only on a cold launch."""
    paths = _base_checkout_paths(workdir, target)
    # Chat can skip busy candidates: a cold launch reserves its exact project and scoped path.
    skip_busy = worktree is None
    if main := _find_base_checkout(paths, target, git=git, skip_busy=skip_busy):
        return main, False
    with _coordinate_project_clone(workdir, target):
        if main := _find_base_checkout(paths, target, git=git, skip_busy=skip_busy):
            return main, False
        ordinary, cache = paths
        destination = cache
        if worktree is not None and os.path.lexists(worktree):
            raise RuntimeError(f"Worktree path {worktree} is already occupied.")
        # New URL bases must leave item-shaped paths free for issues, PRs, and Todos.
        if worktree is not None and (target.shorthand or not re.search(r"_\d+$", ordinary.name)):
            if not os.path.lexists(ordinary):
                destination = ordinary
            # Shorthand coding still refuses unrecognized occupants of its usual path.
            elif target.shorthand and not (
                git.is_worktree_root(ordinary)
                and GitHelper.resolve_repository(git.remote_url(ordinary, "origin") or "")
            ):
                raise RuntimeError(
                    f"Local directory {ordinary} belongs to a different repository than {target.reference}."
                )
        with _clone_destination(destination, target):
            clone(destination)
        return destination, True


def _base_checkout_paths(workdir: str, target: RepositoryTarget) -> tuple[Path, Path]:
    ordinary = main_repo_path(workdir, target)
    cache_name = ordinary.name.lower() if target.checkout_host == "github.com" else ordinary.name
    cache = (
        ordinary.parent
        / ".workdash-chat"
        / sha256(target.remote_identity.encode()).hexdigest()
        / cache_name
    )
    return ordinary, cache


def _find_base_checkout(
    paths: tuple[Path, Path], target: RepositoryTarget, *, git: GitHelper, skip_busy: bool = False
) -> Path | None:
    """Find a ready checkout without creating directories or locks."""
    ordinary, cache = paths
    legacy = []
    if target.checkout_host == "github.com" and ordinary.parent.is_dir():
        ordinary = ordinary.with_name(ordinary.name.lower())
        legacy = sorted(
            path
            for path in ordinary.parent.iterdir()
            if path.name != ordinary.name and path.name.lower() == ordinary.name
        )
    busy = None
    for path in (*legacy, ordinary, cache):
        if not path.is_dir() or (path / ".git").is_file():
            continue
        lock = _destination_lock(path)
        with contextlib.ExitStack() as proof:
            try:
                reader = proof.enter_context(lock.open("rb"))
            except FileNotFoundError:
                pass  # Legacy checkouts have no reservation to read.
            else:
                try:
                    _try_lock(reader, fcntl.LOCK_SH, f"A clone of {path} is in progress")
                except CheckoutCloneInProgress as error:
                    # A different project can be using the same ordinary path.
                    busy = busy or error
                    continue
            if not git.repository_matches(path, target):
                continue
            if _incomplete_checkout_marker(path, lock).exists():
                raise RuntimeError(
                    f"Found an incomplete checkout at {path}; move it aside and retry."
                )
            return path
    if busy is not None and not skip_busy:
        raise busy
    return None


def _coordinate_project_clone(workdir: str, target: RepositoryTarget):
    """Serialize cold chat and coding launches even if their destinations differ."""
    key = sha256(target.remote_identity.encode()).hexdigest()
    lock = Path(workdir).expanduser() / ".workdash-checkout-locks" / f"project-{key}"
    return _exclusive_lock(lock, f"Project {target.reference} is busy")


@contextlib.contextmanager
def _clone_destination(path: Path, target: RepositoryTarget):
    lock = _destination_lock(path)
    with _exclusive_lock(lock, f"A clone of {path} is in progress"):
        if os.path.lexists(path):
            raise RuntimeError(
                f"Local directory {path} belongs to a different repository than {target.reference}; "
                "inspect it and move it aside before retrying."
            )
        incomplete = _incomplete_checkout_marker(path, lock)
        incomplete.parent.mkdir(exist_ok=True)
        incomplete.touch()
        try:
            yield
        except BaseException:
            # A checkout left by a failed clone must not be mistaken for a ready base.
            if not os.path.lexists(path):
                with contextlib.suppress(OSError):
                    incomplete.unlink()
            raise
        else:
            incomplete.unlink()


@contextlib.contextmanager
def _owned_clone(path: Path) -> Iterator[str]:
    """Reserve the directory inside its destination lock and clean up owned failures."""
    path.mkdir()
    attempt = uuid4().hex
    try:
        yield f"workdash.cloneAttempt={attempt}"
    except BaseException:
        _remove_failed_clone(path, attempt)
        raise


def _remove_failed_clone(path: Path, attempt: str) -> None:
    try:
        path.rmdir()
        return
    except FileNotFoundError:
        return
    except OSError:
        pass
    # An external Git command can claim an empty directory without taking our lock.
    with contextlib.suppress(OSError):
        owner = subprocess.run(
            [
                "git",
                "config",
                "--file",
                str(path / ".git" / "config"),
                "--get",
                "workdash.cloneAttempt",
            ],
            capture_output=True,
        )
        if owner.returncode == 0 and owner.stdout.strip() == attempt.encode():
            shutil.rmtree(path)


def _add_worktree(main: Path, path: Path, branch: str, start_point: str, *, git: GitHelper) -> None:
    with _exclusive_lock(_destination_lock(path), f"Worktree {path} is busy"):
        if os.path.lexists(path):
            raise RuntimeError(f"Worktree path {path} is already occupied.")
        git.create_worktree(main, path, branch, start_point)


def _destination_lock(path: Path) -> Path:
    destination = path.resolve()
    # Different spellings can refer to the same checkout on a case-insensitive filesystem.
    key = sha256(os.fsencode(str(destination).casefold())).hexdigest()
    return destination.parent / ".workdash-checkout-locks" / key


def _incomplete_checkout_marker(path: Path, lock: Path) -> Path:
    return lock.parent / "incomplete" / path.resolve().name


@contextlib.contextmanager
def _exclusive_lock(path: Path, conflict: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as lock:
        _try_lock(lock, fcntl.LOCK_EX, conflict)
        yield


def _try_lock(lock, mode: int, conflict: str) -> None:
    try:
        fcntl.flock(lock, mode | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise CheckoutCloneInProgress(f"{conflict}; retry once it is ready.") from error


def _require_repository_paths(target: RepositoryTarget, *paths: Path, git: GitHelper) -> None:
    """Reject occupied paths before any repository reuse can pull or fetch."""
    for path in paths:
        if os.path.lexists(path) and not git.repository_matches(path, target):
            raise RuntimeError(
                f"Local directory {path} belongs to a different repository than {target.reference}."
            )
