"""Git worktree management for work items."""

import contextlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Condition, Event, Lock

from .git import GitHelper, RepositoryTarget
from .github_client import GitHubClient
from .models import WorkItem, WorkItemType, accepted_worktree_numbers, worktree_item_number

_ISSUE_BRANCH_RE = re.compile(r"^issue-(\d+)$")
_checkout_publication = Condition(Lock())
_ordinary_base_clones: dict[Path, int] = {}


def main_repo_path(
    workdir: str, repo: str | RepositoryTarget, *, git: GitHelper | None = None
) -> Path:
    """Resolve the shared checkout, keeping verified legacy checkouts in place."""
    target = _resolve_target(repo) if isinstance(repo, str) else repo
    name = "_".join(target.path.rsplit("/", 2)[-2:])
    base = Path(workdir).expanduser()
    git = git if git is not None else GitHelper()
    if target.host == "github.com":
        name = name.lower()
        if base.is_dir():
            for candidate in sorted(base.iterdir()):
                if candidate.name.lower() == name and git.repository_matches(candidate, target):
                    return candidate
        return base / name
    legacy = base / name
    if legacy.exists() and git.repository_matches(legacy, target):
        return legacy
    return base / ".workdash-chat" / sha256(target.key.encode()).hexdigest() / name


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
    try:
        main = main_repo_path(workdir, target, git=git)
        with _chat_checkout_publication(main, unattended):
            exists = main.exists()
        if exists:
            if not git.repository_matches(main, target):
                raise RuntimeError(
                    f"Local directory {main} belongs to a different repository than {project}."
                )
            return main
        main.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise RuntimeError(f"Cannot prepare the shared checkout for {project}: {error}") from error

    try:
        with tempfile.TemporaryDirectory(dir=main.parent, prefix=".workdash-clone-") as directory:
            checkout = Path(directory) / main.name
            if target.shorthand:
                github_client.clone_repository(
                    target.clone_reference, checkout, unattended=unattended
                )
            else:
                git.clone_repository(target.clone_reference, checkout, unattended=unattended)
            if not git.repository_matches(checkout, target):
                raise RuntimeError(
                    f"Cloned checkout belongs to a different repository than {project}."
                )
            with _chat_checkout_publication(main, unattended):
                if not main.exists():
                    checkout.rename(main)
    except (OSError, RuntimeError) as error:
        raise RuntimeError(
            f"{error}\nCheck repository access and configure Git credentials on the dashboard."
        ) from error
    if not git.repository_matches(main, target):
        raise RuntimeError(f"Prepared checkout {main} no longer matches {project}.")
    return main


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
    """Return the item worktree git already tracks for a branch of a repository.

    :param str workdir: Base working directory (may use ~ for home).
    :param str repo: Repository in "owner/repo" format.
    :param str branch: Branch the checkout is expected to hold.
    """
    git = git if git is not None else GitHelper()
    target = _resolve_target(repo)
    worktree = git.find_worktree_for_branch(main_repo_path(workdir, target, git=git), branch)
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
        git.create_worktree(main, wt, branch, "origin/HEAD")
        with contextlib.suppress(subprocess.CalledProcessError, OSError):
            git.pull_ff_only(wt)
        return str(wt)
    if item.item_type != WorkItemType.PR:
        try:
            _refresh_origin_head(main)
        except (subprocess.CalledProcessError, OSError, RuntimeError) as exc:
            raise RuntimeError(
                f"Cannot determine the remote default branch for {repo} in {main}; "
                "check origin and retry."
            ) from exc
    git.fetch_remote(main, "origin")
    git.fast_forward_default_branch(main)
    if item.item_type == WorkItemType.PR:
        _create_pull_request_worktree(main, wt, item, (branch, repo), git=git)
    elif todo_target is not None:
        git.create_worktree(main, wt, branch, "origin/HEAD")
    else:
        if not git.fetch_origin_branch(main, branch, missing_ok=True):
            if item.repo.lower() == todo_repository.lower():
                git.create_worktree(main, wt, branch, "origin/HEAD")
                return str(wt)
            try:
                github.create_issue_branch(repo, item.number, branch)
            except RuntimeError:
                found = False
                with contextlib.suppress(OSError, RuntimeError):
                    found = git.fetch_origin_branch(main, branch, missing_ok=True)
                if not found:
                    git.create_worktree(main, wt, branch, "origin/HEAD")
                    return str(wt)
            else:
                git.fetch_origin_branch(main, branch)
        git.create_worktree(main, wt, branch, f"origin/{branch}")
    return str(wt)


@dataclass(frozen=True)
class PullRequestCheckout:
    """The checkout selected for an exact PR and its observed head branch."""

    path: Path
    claim_paths: tuple[Path, ...]
    _pr: WorkItem
    _head: tuple[str, str]
    _workdir: str
    _git: GitHelper

    def prepare(self, *, github_client: GitHubClient) -> str:
        """Prepare only this checkout, keeping local work on divergence."""
        git, path = self._git, self.path
        if path.exists():
            self.verify()
            _update_existing_worktree(path, self._pr, git=git)
        else:
            _, repo = self._head
            main, _ = _prepare_ordinary_base(
                self._workdir, _resolve_target(repo), path, git=git, github_client=github_client
            )
            git.fetch_remote(main, "origin")
            git.fast_forward_default_branch(main)
            _create_pull_request_worktree(
                main, path, self._pr, self._head, git=git, keep_on_divergence=True
            )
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
    main: Path,
    wt: Path,
    item: WorkItem,
    head: tuple[str, str],
    *,
    git: GitHelper,
    keep_on_divergence: bool = False,
) -> None:
    branch, repo = head
    if repo.lower() != item.repo.lower():
        git.ensure_upstream_remote(main, item.repo)
        git.fetch_remote(main, "upstream")
    local_branch = git.local_branch_exists(main, branch)
    git.create_worktree(main, wt, branch, f"origin/{branch}")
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
    """Reserve and verify the base, then clone at the final path only if worktree checks allow it."""
    main = main_repo_path(workdir, target, git=git)
    key = main.resolve()
    with _checkout_publication:
        needs_clone = not main.exists()
        if needs_clone:
            _ordinary_base_clones[key] = _ordinary_base_clones.get(key, 0) + 1
    try:
        _require_repository_paths(target, main, worktree, git=git)
        existing = git.find_worktree_for_branch(main, branch) if branch is not None else None
        if existing is not None:
            _require_repository_paths(target, existing, git=git)
            return main, existing
        if worktree.exists():
            raise RuntimeError(f"Worktree path {worktree} is already occupied.")
        if needs_clone:
            main.parent.mkdir(parents=True, exist_ok=True)
            if target.shorthand:
                git.clone_github_repository(target.reference, main, github_client=github_client)
            else:
                git.clone_repository(target.clone_reference, main)
        return main, None
    finally:
        if needs_clone:
            with _checkout_publication:
                _ordinary_base_clones[key] -= 1
                if _ordinary_base_clones[key] == 0:
                    del _ordinary_base_clones[key]
                    _checkout_publication.notify_all()


@contextlib.contextmanager
def _chat_checkout_publication(main: Path, cancellation: Event):
    """Wait only on the chat worker while an ordinary clone owns the final path."""
    key = main.resolve()
    with _checkout_publication:
        while key in _ordinary_base_clones and not cancellation.is_set():
            _checkout_publication.wait(timeout=0.1)
        if cancellation.is_set():
            raise RuntimeError("The Workdash server is stopping.")
        yield


def _require_repository_paths(target: RepositoryTarget, *paths: Path, git: GitHelper) -> None:
    """Reject occupied paths before any repository reuse can pull or fetch."""
    for path in paths:
        if path.exists() and not git.repository_matches(path, target):
            raise RuntimeError(
                f"Local directory {path} belongs to a different repository than {target.reference}."
            )
