"""Git worktree management for work items."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock

from .git import GitHelper, WorktreeRemovalError, is_repository_name
from .github_client import GitHubClient
from .log_diagnostics import safe_error
from .models import (
    WorkItem,
    WorkItemKind,
    WorkItemType,
    accepted_worktree_numbers,
    worktree_item_number,
)

logger = logging.getLogger(__name__)

_ISSUE_BRANCH_RE = re.compile(r"^issue-(\d+)$")
_SETUP_LOCK = Lock()
# Keep refused cleanups blocked for this process without managing recovery.
_FAILED_WORKTREE_CLEANUPS: set[Path] = set()


def main_repo_path(workdir: str, repo: str) -> Path:
    """Return the local clone directory for a repository.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    """
    return Path(workdir).expanduser() / "base" / _repository_name(repo).replace("/", "_")


def worktree_path(workdir: str, repo: str, number: int, *, todo: bool = False) -> Path:
    """Return the worktree directory for a work item in the given repo.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    :param int number: The issue or PR number.
    :param bool todo: Return the targeted todo worktree instead of the
        repository's own worktree for that number.
    """
    # Validate without passing a stripped URL that could be parsed again.
    _repository_name(repo)
    name = GitHelper().worktree_name(repo, number, todo=todo)
    return _worktrees_dir(workdir) / name


def chat_worktree_path(workdir: str, project: str) -> Path:
    """Name the chat checkout by shorthand or the exact Git locator."""
    # Native locators with similar paths can resolve to different repositories.
    key = project.lower() if is_repository_name(project) else project
    return Path(workdir).expanduser() / "chats" / sha256(key.encode()).hexdigest()


def existing_worktree_path(
    workdir: str,
    item: WorkItem,
    *,
    pinned: contextlib.ExitStack | None = None,
    git: GitHelper | None = None,
) -> Path | tuple[Path, int] | None:
    """Find a locally proven worktree without creating, fetching, or querying GitHub."""
    base = _worktrees_dir(workdir)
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
    # A checkout named after the item's own number is beyond doubt this item's,
    # so it wins over any closing issue's directory when several exist. Anything
    # still ambiguous after every accepted number is somebody's guess, not an answer.
    for number in (item.number, *accepted_worktree_numbers(item)):
        preferred = [match for match in matches if match[0].name.endswith(f"_{number}")]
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
        branch, repo = (github_client or GitHubClient()).fetch_worktree_head(item)
        return repo, branch
    return item.repo, f"issue-{item.number}"


def existing_worktree_for_branch(
    workdir: str, repo: str, branch: str, *, git: GitHelper | None = None
) -> Path | None:
    """Return the checkout git already tracks for a branch of a repository.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    :param str branch: Branch the checkout is expected to hold.
    """
    git = git if git is not None else GitHelper()
    worktree = git.find_worktree_for_branch(main_repo_path(workdir, repo), branch)
    # Git also lists the maintenance clone; only item checkouts can be reused.
    if worktree is None or worktree.resolve().parent != _worktrees_dir(workdir).resolve():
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
    refresh: bool = True,
) -> str:
    """Get or create a ready checkout, with any refresh outside the setup gate.

    :param bool refresh: Refresh reused checkouts. Freshly attached local issue
        branches always get a best-effort pull.
    """
    git = git if git is not None else GitHelper()
    github = github_client if github_client is not None else GitHubClient()
    with _worktree_readiness():
        checkout = _reuse_or_clone_for_item(workdir, item, git=git, github=github)
        if isinstance(checkout, _ItemBranch) and checkout.alias is None:
            main, wt, repo, branch = checkout.main, checkout.path, checkout.repo, checkout.branch
            wt.parent.mkdir(parents=True, exist_ok=True)
            if item.item_type == WorkItemType.PR:
                _create_pull_request_worktree(main, wt, item, (branch, repo), git=git)
                return str(wt)
            if item.todo_target is not None or not git.local_branch_exists(main, branch):
                _create_issue_worktree(
                    main,
                    wt,
                    item,
                    repo,
                    branch,
                    git=git,
                    github=github,
                    todo_repository=todo_repository,
                )
                return str(wt)
            git.create_worktree(main, wt, branch, "origin/HEAD")
            refresh = True

    if isinstance(checkout, Path):
        if refresh:
            _refresh_item_worktree(checkout, item, git=git)
        return str(checkout)
    path = checkout.alias or checkout.path
    if refresh:
        _pull_worktree(path, git=git)
    # Edit skips the pull, but a reused tracked fork branch still needs its PR base refs.
    if (
        item.item_type == WorkItemType.PR
        and checkout.repo.lower() != item.repo.lower()
        and (refresh or item.kind != WorkItemKind.AUTHORED_PR)
    ):
        git.ensure_upstream_remote(checkout.main, item.repo)
        # This refresh runs outside the setup gate and must not overwrite a review's base snapshot.
        git.fetch_remote(checkout.main, "upstream", write_fetch_head=False)
    return str(path)


@dataclass(frozen=True)
class PullRequestCheckout:
    """The checkout selected for an exact PR and its observed head branch."""

    path: Path
    claim_paths: tuple[Path, ...]
    _pr: WorkItem
    _head: tuple[str, str]
    _workdir: str
    _git: GitHelper
    _issue: WorkItem
    _explicit: bool

    def prepare(self, *, github_client: GitHubClient) -> str:
        """Prepare only this checkout, keeping verified local work on divergence."""
        path, git = self.path, self._git
        with _worktree_readiness():
            selection = select_pull_request_checkout(
                self._workdir, self._issue, self._pr, self._head, explicit=self._explicit, git=git
            )
            _require_ready_worktree(selection.path)
            if selection.path != path:
                raise RuntimeError(
                    f"The checkout for {self._pr.repo}#PR-{self._pr.number} changed from "
                    f"{path} to {selection.path}. Retry to check the new path for claims."
                )
            if not path.exists():
                _, repo = self._head
                main = main_repo_path(self._workdir, repo)
                _require_repository_paths(repo, main, git=git)
                _clone_item_base(main, repo, self._pr, git=git, github=github_client)
                path.parent.mkdir(parents=True, exist_ok=True)
                _create_pull_request_worktree(main, path, self._pr, self._head, git=git, exact=True)
                return str(path)
            self.verify()

        _refresh_item_worktree(path, self._pr, git=git)
        self.verify()
        return str(path)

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
    if (
        explicit
        and git.is_worktree_root(canonical)
        and not git.branch_tracks_repository(canonical, *head)
    ):
        current = git.get_current_branch(canonical)
        if current and current != branch and git.branch_tracks_repository(canonical, current, repo):
            selected = worktree_path(workdir, head_repo, pr.number)
    if not selected.exists():
        selected = existing_worktree_for_branch(workdir, head_repo, branch, git=git) or selected
    paths = (canonical,) if selected == canonical else (canonical, selected)
    return PullRequestCheckout(selected, paths, pr, head, workdir, git, issue, explicit)


def select_existing_pull_request_checkout(
    workdir: str,
    issue: WorkItem,
    pr: WorkItem,
    head: tuple[str, str],
    *,
    explicit: bool,
    git: GitHelper,
) -> tuple[PullRequestCheckout, bool]:
    """Select coding claim paths and report whether the selected checkout is published."""
    with _worktree_readiness():
        selection = select_pull_request_checkout(
            workdir, issue, pr, head, explicit=explicit, git=git
        )
        _require_ready_worktree(selection.path)
        return selection, selection.path.exists()


def prepare_chat_worktree(repo: str, path: Path, *, git: GitHelper, github: GitHubClient) -> None:
    """Replace a closed chat's checkout with a detached snapshot of origin's default."""
    # Duplicate the clone rather than sharing refs or colliding with an item repository.
    main = path.parent / "base" / path.name
    with _worktree_readiness():
        _require_ready_worktree(path)
        native = not is_repository_name(repo)
        if native:
            for checkout in (main, path):
                if checkout.exists() and git.remote_url(checkout, "origin") != repo:
                    raise RuntimeError(f"Local directory {checkout} does not have origin {repo}.")
        else:
            _require_repository_paths(repo, main, path, git=git)
        try:
            _clone_repository_base(main, repo, git=git, github=github, native=native)
            # Fetch before removal, without updating named tracking refs that may conflict
            # when the remote default branch is renamed.
            subprocess.run(
                ["git", "fetch", "--refmap=", "--no-tags", "origin", "HEAD"],
                cwd=main,
                check=True,
                capture_output=True,
                text=True,
            )
            if path.exists():
                git.remove_worktree(main, path)
            git.create_worktree(main, path, None, "FETCH_HEAD", preserve_local_files=True)
        except (subprocess.CalledProcessError, OSError) as exc:
            raise RuntimeError(
                f"Cannot refresh chat for {repo} at {path}. Check the Git checkout, "
                "origin and your Git authentication, then retry."
            ) from exc


def prepare_review_repository(
    workdir: str, repo: str, *, git: GitHelper, github: GitHubClient
) -> Path:
    """Prepare the base clone for review without touching development worktrees."""
    main = main_repo_path(workdir, repo)
    with _worktree_readiness():
        _require_repository_paths(repo, main, git=git)
        _clone_repository_base(main, repo, git=git, github=github, native=False)
    return main


class ReviewSnapshotChangedError(RuntimeError):
    """The pull request moved before the pinned snapshot could be reviewed."""


@contextlib.contextmanager
def review_worktree(
    main: Path,
    head_ref: str,
    head_sha: str,
    base_ref: str,
    *,
    git: GitHelper,
    github: GitHubClient,
    fork_head: tuple[str, str] | None = None,
):
    """Check out exactly the reviewed commit using only the base repository."""
    source = git.fetch_pull_request_head(
        main,
        head_ref,
        head_sha,
        fork_head=fork_head,
        fork_url=lambda repo: github.repository_clone_url(repo),
    )

    with contextlib.ExitStack() as cleanup:
        try:
            with _worktree_readiness():
                path = cleanup.enter_context(
                    _disposable_worktree(main, "checkout", head_sha, git=git, review=True)
                )
        except subprocess.CalledProcessError as error:
            with contextlib.suppress(subprocess.CalledProcessError, OSError):
                if git.review_head_changed(main, source, head_sha):
                    raise ReviewSnapshotChangedError(
                        f"Pull request head changed and {head_sha} is no longer available; retry the review."
                    ) from error
            raise
        verify_review_head(path, head_sha, git=git)
        # Capture the base before another setup can overwrite the maintenance clone's FETCH_HEAD.
        with _worktree_readiness():
            base_commit = git.fetch_review_base(main, base_ref)
        yield str(path), base_commit


def verify_review_head(path: Path, head_sha: str, *, git: GitHelper) -> None:
    """Require the disposable review checkout to remain detached at the pinned commit."""
    if git.get_head_sha(path) != head_sha or git.get_current_branch(path) != "HEAD":
        raise RuntimeError(
            f"Review checkout is not detached at the pinned pull request head {head_sha}."
        )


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
    with contextlib.ExitStack() as cleanup:
        with _worktree_readiness():
            checkout = _reuse_or_clone_for_item(workdir, item, git=git, github=github_client)
            if isinstance(checkout, Path):
                existing = checkout
            else:
                existing = checkout.alias
                if existing is None:
                    main = checkout.main
                    _refresh_origin_head(main, configure_fetch=False)
                    path = cleanup.enter_context(
                        _disposable_worktree(main, checkout.path.name, "origin/HEAD", git=git)
                    )
        if existing is not None:
            _pull_worktree(existing, git=git)
            path = existing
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


@contextlib.contextmanager
def _disposable_worktree(
    main: Path, name: str, commit: str, *, git: GitHelper, review: bool = False
):
    """Enter under the setup gate; let Git release the checkout before its parent is deleted."""
    action = "review" if review else "analysis"
    temporary = tempfile.TemporaryDirectory(prefix=f"workdash-{action}-", delete=False)
    path = Path(temporary.name) / name
    try:
        git.add_detached_worktree(main, path, commit)
    except BaseException:
        rollback_error = None
        try:
            # Parent cleanup could fail partway through and leave Git without its checkout marker.
            git.rollback_disposable_worktrees(main, path)
        except (subprocess.CalledProcessError, OSError) as error:
            rollback_error = error
        try:
            temporary.cleanup()
        except (OSError, RecursionError) as error:
            logger.warning(
                "Could not clean up %s checkout at %s: %s", action, path, safe_error(error)
            )
        else:
            if rollback_error is not None:
                # Git can unregister a missing checkout even if it could not delete it.
                try:
                    git.rollback_disposable_worktrees(main, path)
                except (subprocess.CalledProcessError, OSError) as error:
                    rollback_error = error
                else:
                    rollback_error = None
        if rollback_error is not None:
            logger.warning(
                "Could not roll back %s checkout at %s: %s",
                action,
                path,
                safe_error(rollback_error),
            )
        raise
    try:
        yield path
    finally:
        removed = False
        try:
            try:
                git.remove_worktree(main, path, force=True)
                removed = True
            finally:
                # Review leaves a refused checkout for inspection; analysis still discards its scratch files.
                if removed or not review:
                    temporary.cleanup()
        except (subprocess.CalledProcessError, OSError, RecursionError) as error:
            if not review:
                raise
            logger.warning("Could not clean up review checkout at %s: %s", path, safe_error(error))


@contextlib.contextmanager
def _worktree_readiness():
    """Serialize checkout readiness and setup, including failed-setup rollback."""
    with _SETUP_LOCK:
        try:
            yield
        except WorktreeRemovalError as exc:
            _FAILED_WORKTREE_CLEANUPS.add(exc.path.resolve())
            raise


def _require_ready_worktree(path: Path) -> None:
    if _FAILED_WORKTREE_CLEANUPS and path.resolve() in _FAILED_WORKTREE_CLEANUPS:
        raise RuntimeError(
            f"Cannot use worktree at {path}: setup failed and Git could not remove it. "
            "Save any changes and remove the incomplete worktree before restarting Workdash."
        )


@dataclass(frozen=True)
class _ItemBranch:
    main: Path
    path: Path
    repo: str
    branch: str
    alias: Path | None


def _reuse_or_clone_for_item(
    workdir: str, item: WorkItem, *, git: GitHelper, github: GitHubClient
) -> Path | _ItemBranch:
    """Prefer locally proven work, then a branch alias, before cloning for new work."""
    existing = existing_worktree_path(workdir, item, git=git)
    if existing is not None:
        _require_ready_worktree(existing)
        return existing
    repo, branch = worktree_branch(item, github_client=github)
    main = main_repo_path(workdir, repo)
    wt = worktree_path(workdir, repo, worktree_item_number(item), todo=item.todo_target is not None)
    _require_repository_paths(repo, main, wt, git=git)
    alias = existing_worktree_for_branch(workdir, repo, branch, git=git)
    _require_ready_worktree(wt if alias is None else alias)
    if alias is None:
        if wt.exists():
            raise RuntimeError(f"Worktree path {wt} is already occupied.")
        _clone_item_base(main, repo, item, git=git, github=github)
    return _ItemBranch(main, wt, repo, branch, alias)


def _clone_item_base(
    main: Path, repo: str, item: WorkItem, *, git: GitHelper, github: GitHubClient
) -> None:
    _clone_repository_base(
        main, repo, git=git, github=github, native=item.todo_target is not None and ":" in repo
    )


def _clone_repository_base(
    main: Path, repo: str, *, git: GitHelper, github: GitHubClient, native: bool
) -> None:
    main.parent.mkdir(parents=True, exist_ok=True)
    git.clone_repository_if_missing(repo, main, github_client=github, native=native)


def _pull_worktree(path: Path, *, git: GitHelper) -> None:
    # Local divergence or a missing upstream shouldn't block reuse.
    with contextlib.suppress(subprocess.CalledProcessError, OSError):
        git.pull_ff_only(path)


def _refresh_item_worktree(path: Path, item: WorkItem, *, git: GitHelper) -> None:
    _pull_worktree(path, git=git)
    if item.item_type == WorkItemType.PR and not git.repository_matches(path, item.repo):
        with contextlib.suppress(RuntimeError):
            git.fetch_remote(path, "upstream")


def _create_issue_worktree(
    main: Path,
    wt: Path,
    item: WorkItem,
    repo: str,
    branch: str,
    *,
    git: GitHelper,
    github: GitHubClient,
    todo_repository: str,
) -> None:
    try:
        _refresh_origin_head(main)
    except (subprocess.CalledProcessError, OSError, RuntimeError) as exc:
        raise RuntimeError(
            f"Cannot determine the remote default branch for {repo} in {main}; "
            "check origin and retry."
        ) from exc
    git.fetch_remote(main, "origin")
    git.fast_forward_default_branch(main)
    if item.todo_target is not None:
        git.create_worktree(main, wt, branch, "origin/HEAD")
    else:
        if not git.fetch_origin_branch(main, branch, missing_ok=True):
            if item.repo.lower() == todo_repository.lower():
                git.create_worktree(main, wt, branch, "origin/HEAD")
                return
            try:
                github.create_issue_branch(repo, item.number, branch)
            except RuntimeError:
                found = False
                with contextlib.suppress(OSError, RuntimeError):
                    found = git.fetch_origin_branch(main, branch, missing_ok=True)
                if not found:
                    git.create_worktree(main, wt, branch, "origin/HEAD")
                    return
            else:
                git.fetch_origin_branch(main, branch)
        git.create_worktree(main, wt, branch, f"origin/{branch}")


def _create_pull_request_worktree(
    main: Path,
    wt: Path,
    item: WorkItem,
    head: tuple[str, str],
    *,
    git: GitHelper,
    exact: bool = False,
) -> None:
    git.fetch_remote(main, "origin")
    git.fast_forward_default_branch(main)
    branch, repo = head
    if repo.lower() != item.repo.lower():
        git.ensure_upstream_remote(main, item.repo)
        git.fetch_remote(main, "upstream")
    local_branch = git.local_branch_exists(main, branch)
    git.create_worktree(main, wt, branch, f"origin/{branch}")
    with contextlib.ExitStack() as setup:
        setup.callback(git.rollback_worktree, main, wt, new_branch=None if local_branch else branch)
        if local_branch:
            git.set_branch_upstream(main, branch)
            try:
                git.fast_forward_branch(wt, f"origin/{branch}")
            except (subprocess.CalledProcessError, OSError) as exc:
                if exact:
                    verify_pr_checkout(wt, head, git=git)
                    # A verified checkout is useful for reconciling local commits.
                    setup.pop_all()
                    raise RuntimeError(
                        f"Cannot update worktree {wt} to {repo}’s branch {branch}. "
                        "Reconcile the local branch with the pull request head before retrying."
                    ) from exc
                raise RuntimeError(
                    f"Failed to update {branch} from origin/{branch}; "
                    "reconcile the local branch with the pull request head before retrying."
                ) from exc
        if exact:
            verify_pr_checkout(wt, head, git=git)
        setup.pop_all()


def _refresh_origin_head(main: Path, *, configure_fetch: bool = True) -> None:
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


def _worktrees_dir(workdir: str) -> Path:
    return Path(workdir).expanduser() / "worktrees"


def _repository_name(repo: str) -> str:
    name = GitHelper.repo_from_remote_url(repo) if ":" in repo else repo
    parts = name.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Invalid repo format {repo!r}, expected 'owner/repo'")
    return name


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
        if path.exists() and not git.repository_matches(path, repo):
            raise RuntimeError(
                f"Local directory {path} belongs to a different repository than {repo}."
            )
