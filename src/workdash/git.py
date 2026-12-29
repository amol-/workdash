"""Git command helpers for Workdash-owned repositories."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from _thread import LockType, RLock
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from errno import ENOEXEC
from hashlib import sha256
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary

from .log_diagnostics import safe_error
from .models import WorkItem, WorkItemType, accepted_worktree_numbers

_GitLock = LockType | RLock
_repository_locks_guard = Lock()
_repository_locks: WeakValueDictionary[Path | tuple[Path, str], _GitLock] = WeakValueDictionary()
# Protected by each repository's writer.
_root_checkout_changes: dict[
    Path, tuple[Path, Callable[[], bool], set[Path] | None, str | None]
] = {}


# Linked worktree HEADs are private; fetch never updates them.
_FETCH_CONFIG = ("-c", "fetch.hideRefs=worktrees/")
_UPSTREAM_REFS = "refs/remotes/upstream/"


class BinaryFileError(ValueError):
    """Raised when a file's content is binary, so no text diff is available."""

    def __init__(self, filepath: str) -> None:
        super().__init__(f"{filepath} is a binary file")


class CheckoutRollbackError(RuntimeError):
    """The owned checkout could not be fully discarded after preparation failed."""


class WorktreeBranchChangedError(RuntimeError):
    """Branch ownership or availability changed before worktree registration."""


class GitHelper:
    """Git operations for Workdash. All Git interactions must go through this object."""

    def get_repo_root(self, repo_path: Path | None = None) -> Path:
        """Get the repository root for any path inside a git worktree."""
        if repo_path is None:
            repo_path = Path.cwd()

        try:
            result = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as error:
            raise RuntimeError("Not a git repository.") from error
        return Path(result.stdout.strip())

    def get_git_path(self, path: str, repo_path: Path) -> Path:
        """Resolve a Git administrative path for the given worktree."""
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", path],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(result.stdout.strip())

    def get_current_branch(self, repo_path: Path) -> str:
        """Get the branch checked out at ``repo_path``."""
        result = subprocess.run(
            ["git", "rev-parse", "--symbolic-full-name", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError("Failed to determine the current branch.")
        return result.stdout.removesuffix("\n").removeprefix("refs/heads/")

    def get_head_sha(self, repo_path: Path) -> str:
        """Get the full SHA of the commit checked out at ``repo_path``."""
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError("Failed to determine the HEAD SHA.")
        return result.stdout.strip()

    def get_upstream(self, repo_path: Path) -> str | None:
        """Get the upstream ref of the current branch, or ``None`` if it cannot be resolved."""
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "@{upstream}"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def get_tracking_branch(self, repo_path: Path) -> tuple[str, str] | None:
        """Get the remote and branch that the checkout is configured to track."""
        head = subprocess.run(
            ["git", "symbolic-ref", "--quiet", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if head.returncode != 0:
            return None
        branch = head.stdout.removesuffix("\n").removeprefix("refs/heads/")
        remote = subprocess.run(
            ["git", "config", "--get", f"branch.{branch}.remote"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if remote.returncode != 0 or not remote.stdout.strip() or remote.stdout.strip() == ".":
            return None
        merge = subprocess.run(
            ["git", "config", "--get-all", f"branch.{branch}.merge"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        # Git uses the first merge ref as the upstream, but --get returns the last.
        ref = merge.stdout.partition("\n")[0]
        if merge.returncode == 0 and ref.startswith("refs/heads/"):
            return remote.stdout.strip(), ref.removeprefix("refs/heads/")
        return None

    def get_push_remote(self, branch: str, repo_path: Path) -> str | None:
        """Return an explicitly configured push remote, if any."""
        for key in (f"branch.{branch}.pushRemote", "remote.pushDefault"):
            result = subprocess.run(
                ["git", "config", "--get", key],
                cwd=repo_path,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        return None

    def get_ahead_behind(self, ref: str, repo_path: Path) -> tuple[int, int]:
        """Return ``(ahead, behind)`` commit counts of HEAD against ``ref``."""
        result = subprocess.run(
            ["git", "rev-list", "--left-right", "--count", f"{ref}...HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Failed to count commits against {ref}.")
        try:
            behind, ahead = result.stdout.strip().split("\t")
            return int(ahead), int(behind)
        except ValueError as error:
            raise RuntimeError(f"Failed to count commits against {ref}.") from error

    def has_unpublished_work(
        self, worktree: str | Path, head_sha: str, *, allow_behind: bool = False
    ) -> bool:
        """Whether a worktree has local changes or differs from the PR head.

        That includes a file the agent created but never added. Only the worktree's
        ``.workdash`` artifact directory is left out.

        :param str head_sha: The head commit GitHub reports for the worktree's pull request.
        :param bool allow_behind: Count ancestors of the PR head as published,
            fetching that commit from this repository if needed without advancing the checkout.
        """

        def git(*args: str, allow_failure: bool = False) -> subprocess.CompletedProcess[str]:
            result = subprocess.run(["git", "-C", worktree, *args], capture_output=True, text=True)
            if result.returncode != 0 and not allow_failure:
                raise RuntimeError(f"Failed to inspect {worktree}: {result.stderr.strip()}")
            return result

        if git(
            "status", "--porcelain", "--untracked-files=normal", "--", ".", ":(exclude).workdash"
        ).stdout.strip():
            return True
        if git("rev-parse", "HEAD").stdout.strip() == head_sha:
            return False
        if not allow_behind:
            return True
        if git("cat-file", "-e", f"{head_sha}^{{commit}}", allow_failure=True).returncode:
            tracking = self.get_tracking_branch(Path(worktree))
            self.fetch_commit(worktree, head_sha, remote=tracking[0] if tracking else "origin")
        ancestry = git("merge-base", "--is-ancestor", "HEAD", head_sha, allow_failure=True)
        if ancestry.returncode not in (0, 1):
            raise RuntimeError(f"Failed to inspect {worktree}: {ancestry.stderr.strip()}")
        return ancestry.returncode == 1

    def get_base_branch(self, repo_path: Path | None = None) -> str:
        """Get the branch the current branch is compared against."""
        if repo_path is None:
            repo_path = Path.cwd()

        original_cwd = Path.cwd()
        try:
            os.chdir(repo_path)

            # The remote default branch, not this branch's upstream: once a branch is
            # pushed its upstream is that same branch, which would diff it against
            # itself. Prefer the remote-tracking ref so a stale local default branch
            # cannot drag the merge base back and mix other people's commits in.
            try:
                result = subprocess.run(
                    ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                default_branch = result.stdout.strip()
                if default_branch:
                    return default_branch
            except subprocess.CalledProcessError:
                pass

            # Fallback: try main/master
            for candidate in ["main", "master"]:
                try:
                    subprocess.run(
                        ["git", "show-ref", "--verify", f"refs/heads/{candidate}"],
                        capture_output=True,
                        check=True,
                    )
                    return candidate
                except subprocess.CalledProcessError:
                    continue

            raise ValueError("Cannot determine base branch")

        finally:
            os.chdir(original_cwd)

    def get_comparison_branch(self, ref: str, repo_path: Path) -> tuple[str, str] | None:
        """Return the remote and branch for a comparison ref, using origin for local branches."""
        if ref in {"HEAD", "@"} or "@{" in ref:
            return None
        result = subprocess.run(
            [
                "git",
                "rev-parse",
                "--symbolic-full-name",
                "--verify",
                "--quiet",
                "--end-of-options",
                ref,
            ],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            resolved = result.stdout.removesuffix("\n")
            if resolved.startswith("refs/heads/"):
                return "origin", resolved.removeprefix("refs/heads/")
            if resolved.startswith("refs/remotes/"):
                remote, _, branch = resolved.removeprefix("refs/remotes/").partition("/")
                if branch:
                    return remote, branch
        return None

    def get_merge_base(self, base_branch: str, repo_path: Path | None = None) -> str:
        """Get the merge base between HEAD and the base branch."""
        if repo_path is None:
            repo_path = Path.cwd()

        original_cwd = Path.cwd()
        try:
            os.chdir(repo_path)
            result = subprocess.run(
                ["git", "merge-base", "HEAD", base_branch],
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f"Failed to get merge base: {error.stderr}") from error
        finally:
            os.chdir(original_cwd)

    def get_changed_files(
        self,
        base_branch: str | None,
        repo_path: Path | None = None,
    ) -> list[str]:
        """Get list of committed, working-tree, and untracked changed files."""
        if repo_path is None:
            repo_path = Path.cwd()

        if base_branch is None:
            base_branch = self.get_base_branch(repo_path)

        original_cwd = Path.cwd()
        try:
            os.chdir(repo_path)

            # Get diff against merge base (only our changes, not upstream changes)
            merge_base = self.get_merge_base(base_branch, repo_path)
            try:
                result = subprocess.run(
                    ["git", "diff", "--name-only", merge_base],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                files = result.stdout.strip().split("\n") if result.stdout.strip() else []
            except subprocess.CalledProcessError as error:
                raise RuntimeError(f"Failed to get diff: {error.stderr}") from error

            # Include untracked files
            try:
                result = subprocess.run(
                    ["git", "ls-files", "--others", "--exclude-standard"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                untracked = result.stdout.strip().split("\n") if result.stdout.strip() else []
                files.extend(untracked)
            except subprocess.CalledProcessError:
                pass

            return [f for f in files if f and f.strip()]

        finally:
            os.chdir(original_cwd)

    def get_file_content_at_ref(self, filepath: str, ref: str, repo_path: Path) -> str:
        """Get file content at a specific git reference."""
        original_cwd = Path.cwd()
        try:
            os.chdir(repo_path)

            try:
                result = subprocess.run(
                    ["git", "show", f"{ref}:{filepath}"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                return result.stdout
            except subprocess.CalledProcessError:
                return ""
            except UnicodeDecodeError:
                raise BinaryFileError(filepath) from None

        finally:
            os.chdir(original_cwd)

    def get_file_diff(self, filepath: str, base_branch: str, repo_path: Path) -> tuple[str, str]:
        """Get old and new content for a specific file."""
        # Get merge base to compare against branching point, not upstream tip
        merge_base = self.get_merge_base(base_branch, repo_path)
        old_content = self.get_file_content_at_ref(filepath, merge_base, repo_path)

        file_path = repo_path / filepath
        try:
            new_content = file_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            try:
                result = subprocess.run(
                    ["git", "show", f":{filepath}"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                new_content = result.stdout
            except subprocess.CalledProcessError:
                new_content = ""
            except UnicodeDecodeError:
                raise BinaryFileError(filepath) from None
        except UnicodeDecodeError:
            raise BinaryFileError(filepath) from None

        # Git treats content with a NUL byte in its first 8000 bytes as binary,
        # even when it decodes as UTF-8.
        if "\x00" in old_content[:8000] or "\x00" in new_content[:8000]:
            raise BinaryFileError(filepath)
        return old_content, new_content

    def worktree_proves_item(
        self,
        candidate: Path,
        item: WorkItem,
        *,
        directory: Path | None = None,
        include_diff_marker: bool = False,
    ) -> bool:
        if item.todo_target is not None:
            # A targeted todo works on the target's code, so its worktree is a
            # clone of the target under a name of its own.
            if not self.repository_matches(candidate, item.todo_target, directory=directory):
                return False
            name = self.worktree_name(item.todo_target, item.number, todo=True)
            identity = self.repository_identity(item.todo_target)
            if identity is not None and identity[0] == "github.com":
                return candidate.name.lower() == name.lower()
            return candidate.name == name
        if not self.is_worktree_root(directory or candidate):
            return False
        origin_repo = self.remote_repo(directory or candidate, "origin")
        if origin_repo is None:
            return False
        accepted_names = {
            self.worktree_name(origin_repo, number).lower()
            for number in accepted_worktree_numbers(item)
        }
        if candidate.name.lower() not in accepted_names:
            return False
        if origin_repo.lower() == item.repo.lower():
            return True
        if item.item_type != WorkItemType.PR:
            return False
        worktree = directory or candidate
        upstream = self.remote_repo(worktree, "upstream")
        if upstream is not None and upstream.lower() == item.repo.lower():
            return True
        # A remembered draft can outlive a branch switch, so it cannot prove PR ownership.
        return include_diff_marker and self._fork_diff_marker(worktree, item).is_file()

    def is_worktree_root(self, candidate: Path) -> bool:
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=candidate,
                capture_output=True,
                text=True,
            )
        except OSError:
            return False
        if result.returncode != 0:
            return False
        root = result.stdout.strip()
        try:
            return bool(root) and Path(root).samefile(candidate)
        except OSError:
            return False

    def remote_repo(self, candidate: Path, remote_name: str) -> str | None:
        remote_url = self.remote_url(candidate, remote_name)
        identity = self.repository_identity(remote_url or "")
        if identity is None or identity[0] != "github.com":
            return None
        return identity[1]

    def remote_for_repository(self, checkout: Path, repo: str) -> str | None:
        """Find a configured remote for a GitHub repository without contacting it."""
        if (self.remote_repo(checkout, "origin") or "").lower() == repo.lower():
            return "origin"
        try:
            remotes = subprocess.run(
                ["git", "remote"], cwd=checkout, check=True, capture_output=True, text=True
            ).stdout.splitlines()
        except (subprocess.CalledProcessError, OSError) as exc:
            raise RuntimeError(f"Cannot list remotes in {checkout}: {safe_error(exc)}") from exc
        return next(
            (
                name
                for name in remotes
                if (self.remote_repo(checkout, name) or "").lower() == repo.lower()
            ),
            None,
        )

    def worktree_name(self, repo: str, number: int, *, todo: bool = False) -> str:
        """Return the Workdash-owned worktree directory name for a work item.

        :param str repo: Repository the worktree is a clone of, as ``owner/repo``.
        :param int number: Issue or pull request number.
        :param bool todo: Name a targeted todo worktree, which must not collide
            with the target repository's own worktree for the same number.
        """
        owner, _, name = (self.repo_from_remote_url(repo) if ":" in repo else repo).partition("/")
        if not owner or not name:
            return ""
        return f"{owner}_{name}_todo_{number}" if todo else f"{owner}_{name}_{number}"

    def remote_url(self, candidate: Path, remote_name: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", "config", "--local", "--get", f"remote.{remote_name}.url"],
                cwd=candidate,
                capture_output=True,
                text=True,
            )
        except OSError:
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def branch_tracks_repository(self, candidate: Path, branch: str, repo: str) -> bool:
        """Verify the checked-out branch tracks the requested repository and branch."""
        if not self.is_worktree_root(candidate):
            return False
        local_branch = self.get_current_branch(candidate)
        if not local_branch:
            return False
        try:
            result = subprocess.run(
                [
                    "git",
                    "for-each-ref",
                    "--format=%(upstream:remotename)%09%(upstream:remoteref)",
                    f"refs/heads/{local_branch}",
                ],
                cwd=candidate,
                capture_output=True,
                text=True,
            )
            remote, ref = result.stdout.removesuffix("\n").split("\t")
            upstream = subprocess.run(
                ["git", "rev-parse", "--verify", "@{upstream}"],
                cwd=candidate,
                capture_output=True,
                text=True,
            )
            merge = subprocess.run(
                ["git", "config", "--get-all", f"branch.{local_branch}.merge"],
                cwd=candidate,
                capture_output=True,
                text=True,
            )
            urls = subprocess.run(
                ["git", "config", "--null", "--get-all", f"remote.{remote}.url"],
                cwd=candidate,
                capture_output=True,
                text=True,
            )
        except (OSError, ValueError):
            return False
        # Fetch uses the first configured URL; rewrites can change its transport.
        actual = self.repository_identity(urls.stdout.partition("\0")[0])
        expected = self.repository_identity(repo)
        if actual and expected and actual[0] == expected[0] == "github.com":
            actual = (actual[0], actual[1].lower())
            expected = (expected[0], expected[1].lower())
        return (
            result.returncode == 0
            and upstream.returncode == 0
            and ref == f"refs/heads/{branch}"
            and merge.returncode == 0
            and set(merge.stdout.splitlines()) == {ref}
            and urls.returncode == 0
            and expected is not None
            and actual == expected
        )

    def repository_matches(
        self, candidate: Path, target: str, *, directory: Path | None = None
    ) -> bool:
        """Prove repository identity using the origin host and full repository path."""
        if not self.is_worktree_root(directory or candidate):
            return False
        origin = self.remote_url(directory or candidate, "origin")
        identity = self.repository_identity(target)
        origin_identity = self.repository_identity(origin or "")
        if identity is None or origin_identity is None or identity[0] != origin_identity[0]:
            return False
        if identity[0] == "github.com":
            return identity[1].lower() == origin_identity[1].lower()
        return identity[1] == origin_identity[1]

    @staticmethod
    def repository_identity(target: str) -> tuple[str, str] | None:
        """Normalize supported remote syntaxes without conflating hosts or nested paths."""
        if re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", target):
            return "github.com", target
        if not target or any(char.isspace() for char in target):
            return None
        if "://" not in target:
            match = re.fullmatch(r"[^/@:]+@([^/:]+):(.+)", target)
            if match is None:
                return None
            host, path = match.groups()
        else:
            try:
                url = urlsplit(target)
                if url.scheme not in {"https", "ssh", "git"} or not url.hostname:
                    return None
                if url.query or url.fragment:
                    return None
                host, path = url.netloc.rsplit("@", 1)[-1], url.path.lstrip("/")
            except ValueError:
                return None
        path = path.rstrip("/").removesuffix(".git")
        parts = path.split("/")
        if len(parts) < 2 or any(part in {"", ".", ".."} for part in parts):
            return None
        return host.lower(), path

    def clone_repository(self, url: str, destination: Path) -> None:
        """Clone a URL target with Git rather than a hosting-service CLI."""
        try:
            subprocess.run(
                ["git", "clone", url, str(destination)],
                check=True,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as error:
            raise RuntimeError(
                f"Failed to clone {url}: git is not installed or not on PATH."
            ) from error
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                f"Failed to clone {url}: {(error.stderr or '').strip() or f'exit code {error.returncode}'}"
            ) from error

    def checkout_refresh_lock(self, worktree: Path) -> _GitLock:
        """Exclude refresh and keep FETCH_HEAD stable throughout a checkout operation."""
        return _git_write_lock((worktree.resolve(), "FETCH_HEAD"))

    def branch_checkout_lock(self, repo_path: Path, branch: str) -> _GitLock:
        """Keep the branch from being checked out while its location matters."""
        return _git_write_lock(
            (self.get_git_path("config", repo_path).parent.resolve(), f"refs/heads/{branch}")
        )

    def pull_ff_only(
        self,
        worktree: Path,
        *,
        expected_head: tuple[str, str] | None = None,
        wait_for_fetch: bool = True,
        fork_parent: str | None = None,
        expected_branch: str | None = None,
    ) -> bool:
        """Fast-forward and report whether the configured origin fetch ran successfully."""
        pull_errors = (
            suppress(subprocess.CalledProcessError, OSError)
            if expected_head is not None
            else nullcontext()
        )
        with self.checkout_refresh_lock(worktree), pull_errors:
            # Two local branches can share an upstream; leave reselection to the caller.
            if expected_branch is not None and self.get_current_branch(worktree) != expected_branch:
                return False
            merge_head, fetched_origin = self._fetch_for_pull(
                worktree,
                expected_head=expected_head,
                wait_for_fetch=wait_for_fetch,
                fork_parent=fork_parent,
            )
            if merge_head:
                # Let pull honor Git's checkout settings without fetching shared refs again.
                subprocess.run(
                    [
                        "git",
                        "-c",
                        "fetch.pruneTags=false",
                        *_FETCH_CONFIG,
                        "pull",
                        "--ff-only",
                        "--no-tags",
                        "--no-prune",
                        "--refmap=",
                        "--",
                        ".",
                        merge_head,
                    ],
                    cwd=worktree,
                    capture_output=True,
                    text=True,
                )
            return fetched_origin
        return False

    def refresh_pr_head(
        self, worktree: Path, head: tuple[str, str], *, expected_branch: str | None = None
    ) -> bool:
        """Best-effort fast-forward while requiring the PR's tracking branch."""
        if expected_branch is not None:
            fetched = self.pull_ff_only(
                worktree, expected_head=head, expected_branch=expected_branch
            )
        else:
            fetched = self.pull_ff_only(worktree, expected_head=head)
        # A merge hook can change tracking even when the refresh is best effort.
        verify_pr_checkout(worktree, head, git=self)
        return fetched

    def fetch_origin(self, main_path: Path) -> None:
        """Refresh and prune origin tracking refs without reserving the checkout."""
        try:
            with self._fetch_write_guard(main_path, "origin"):
                self._fetch_remote(main_path, "origin")
        except (subprocess.CalledProcessError, OSError) as exc:
            raise RuntimeError(f"Failed to fetch origin in {main_path}: {safe_error(exc)}") from exc

    def fetch_upstream(self, checkout: Path, repo: str | None = None) -> None:
        """Set the fork's parent when preparing a checkout, then fetch its base refs."""

        def prepare_upstream() -> str:
            if repo is not None and (
                self._upstream_source(checkout)[1] != repo.lower()
                or (self.remote_repo(checkout, "upstream") or "").lower() != repo.lower()
            ):
                existing = subprocess.run(
                    ["git", "remote", "get-url", "upstream"],
                    cwd=checkout,
                    capture_output=True,
                    text=True,
                )
                action = "set-url" if existing.returncode == 0 else "add"
                subprocess.run(
                    ["git", "remote", action, "upstream", f"https://github.com/{repo}.git"],
                    cwd=checkout,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            return "upstream"

        try:
            with self._fetch_write_guard(checkout, "upstream", select_remote=prepare_upstream):
                source = self._native_upstream_fetch_source(checkout)
                self._fetch_remote(checkout, "upstream")
                if source is None or self._native_upstream_fetch_source(checkout) != source:
                    return

                parent, _, _, tracked_branches = source
                namespace = f"{self._fork_diff_namespace(parent)}/"
                try:
                    refs = self._comparison_ref_snapshot(checkout, _UPSTREAM_REFS, namespace)
                except (subprocess.CalledProcessError, OSError, UnicodeError):
                    return  # Branch Diff can refresh its cache separately.
                # A single snapshot is enough to seed comparisons and verify pruning in the mapping.
                updates = {}
                for ref in refs:
                    prefix = namespace if ref.startswith(namespace) else _UPSTREAM_REFS
                    branch = ref.removeprefix(prefix)
                    if tracked_branches is None or branch in tracked_branches:
                        comparison = f"{namespace}{branch}"
                        tip = refs.get(f"{_UPSTREAM_REFS}{branch}")
                        if tip != refs.get(comparison):
                            updates[comparison] = tip
                self._write_comparison_refs(checkout, updates)
        except (subprocess.CalledProcessError, OSError) as exc:
            raise RuntimeError(
                f"Cannot inspect or configure upstream in {checkout}: {safe_error(exc)}"
            ) from exc

    def cache_cloned_upstream(self, checkout: Path) -> None:
        """Record gh's parent refs before the fresh clone can change upstream."""
        _, parent = self._upstream_source(checkout)
        local_parent = self._github_upstream_repo(self.remote_url(checkout, "upstream") or "")
        if parent is None or (local_parent or "").lower() != parent:
            return
        try:
            if self._conflicting_github_rewrite(checkout, "upstream", parent):
                return
        except (subprocess.CalledProcessError, OSError):
            return
        specs = subprocess.run(
            ["git", "config", "--get-regexp", r"^remote\.(origin|upstream)\.fetch$"],
            cwd=checkout,
            capture_output=True,
            text=True,
        )
        if specs.returncode != 1:
            specs.check_returncode()
        # A parent tracking ref must come from the same-named branch of upstream.
        upstream = "refs/remotes/upstream/"
        trusted = False
        for entry in specs.stdout.split("\n"):
            setting, _, spec = entry.partition(" ")
            source, _, target = spec.partition(":")
            if not target or source.startswith("^"):
                continue
            target = self._fetch_destination(target)
            prefix, wildcard, _ = target.lower().partition("*")
            if prefix.startswith(upstream) or (wildcard and upstream.startswith(prefix)):
                if (
                    setting != "remote.upstream.fetch"
                    or not target.startswith(upstream)
                    or source.removeprefix("+") != f"refs/heads/{target.removeprefix(upstream)}"
                ):
                    return
                trusted = True
        if not trusted:
            return
        namespace = self._fork_diff_namespace(parent)
        refs = self._comparison_ref_snapshot(checkout, upstream)
        self._write_comparison_refs(
            checkout,
            {f"{namespace}/{ref.removeprefix(upstream)}": sha for ref, sha in refs.items()},
        )

    def fetch_origin_branch(
        self, main_path: Path, branch: str, *, missing_ok: bool = False
    ) -> bool:
        ref = f"refs/heads/{branch}"
        refspec = f"+{ref}:refs/remotes/origin/{branch}"
        try:
            # Callers use the tracking ref or a known SHA, so checkout-local work needn't wait.
            with self._origin_fetch_guard(main_path, branch) as (found_ref, fetch_specs):
                if found_ref is None:
                    if missing_ok:
                        return False
                    raise RuntimeError(f"Failed to find origin/{branch}: branch not found")
                subprocess.run(
                    [
                        "git",
                        *_FETCH_CONFIG,
                        "fetch",
                        "--no-write-fetch-head",
                        "origin",
                        refspec,
                    ],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                    errors="surrogateescape",
                )
                issue_spec = "+refs/heads/issue-*:refs/remotes/origin/issue-*"
                if (
                    issue_spec not in fetch_specs
                    and "+refs/heads/*:refs/remotes/origin/*" not in fetch_specs
                ):
                    subprocess.run(
                        ["git", "config", "--add", "remote.origin.fetch", issue_spec],
                        cwd=main_path,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Failed to fetch origin/{branch}: {(exc.stderr or '').strip()}"
            ) from exc
        return True

    def fetch_commit(self, worktree: str | Path, sha: str, *, remote: str) -> None:
        """Fetch an observed commit without updating shared refs or FETCH_HEAD."""
        try:
            subprocess.run(
                [
                    "git",
                    "-C",
                    worktree,
                    *_FETCH_CONFIG,
                    "fetch",
                    "--no-write-fetch-head",
                    "--no-tags",
                    "--no-prune",
                    "--no-prune-tags",
                    "--refmap=",
                    "--",
                    remote,
                    sha,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except (subprocess.CalledProcessError, OSError) as exc:
            raise RuntimeError(
                f"Failed to fetch the published commit in {worktree}: {safe_error(exc)}"
            ) from exc

    def record_fork_diff_checkout(
        self, checkout: Path, item: WorkItem, head: tuple[str, str]
    ) -> None:
        """Remember a fork checkout only when it independently matches the PR head."""
        branch, repo = head
        if (
            not self.repository_matches(checkout, repo)
            or self.get_current_branch(checkout) != branch
        ):
            return
        try:
            marker = self._fork_diff_marker(checkout, item)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        except (OSError, subprocess.CalledProcessError) as exc:
            logging.getLogger(__name__).warning(
                "Could not record Branch Diff checkout in %s: %s", checkout, safe_error(exc)
            )

    def fork_diff_base(
        self,
        checkout: Path,
        repo: str,
        branch: str,
        *,
        refresh: bool,
        refresh_tracking: bool = True,
        base_oids: tuple[str, ...] | None = None,
    ) -> str:
        """Use a comparison cache that is independent of the clone's upstream alias."""
        namespace = self._fork_diff_namespace(repo)
        ref = f"{namespace}/{branch}"
        if not refresh and self._comparison_ref_matches(checkout, ref):
            return ref
        if not refresh and base_oids:
            # Preserve a verified pre-upgrade base before a fetch can advance it.
            with self._repository_write_lock(checkout):
                if self._comparison_ref_matches(checkout, ref):
                    return ref
                if legacy_oid := self._verified_legacy_diff_base(checkout, branch, base_oids):
                    self._write_comparison_refs(checkout, {ref: legacy_oid})
                    return (
                        ref
                        if self._comparison_ref_matches(checkout, ref, legacy_oid)
                        else legacy_oid
                    )
        upstream_url, parent = "", None

        def select_upstream() -> str | None:
            nonlocal upstream_url, parent
            upstream_url, parent = self._upstream_source(checkout)
            if refresh and refresh_tracking and parent == repo.lower():
                return "upstream"
            return None

        try:
            with self._fetch_write_guard(checkout, "upstream", select_remote=select_upstream):
                if parent == repo.lower():
                    if refresh and refresh_tracking:
                        self._refresh_upstream_comparison(checkout, parent)
                    else:
                        self._fetch_comparison_refs(checkout, "upstream", parent)
                else:
                    # A published diff must not repoint the remote used by other worktrees.
                    self._fetch_comparison_refs(
                        checkout,
                        f"https://github.com/{repo}.git",
                        repo.lower(),
                        default=not upstream_url,
                    )
                if self._comparison_ref_matches(checkout, ref):
                    return ref
        except (RuntimeError, subprocess.CalledProcessError, OSError) as exc:
            with self._repository_write_lock(checkout):
                if self._comparison_ref_matches(checkout, ref):
                    return ref
            raise RuntimeError(
                f"Cannot fetch Branch Diff base {repo}:{branch} in {checkout}: {safe_error(exc)}"
            ) from exc
        raise RuntimeError(f"Branch Diff base {repo}:{branch} is not available in {checkout}.")

    def refresh_same_repository_diff_base(self, checkout: Path) -> None:
        """Refresh comparison refs using origin's configured fetch policy."""
        try:
            self.fetch_origin(checkout)
        except RuntimeError as exc:
            logging.getLogger(__name__).warning(
                "Could not refresh origin comparison refs for %s: %s", checkout, safe_error(exc)
            )

    def refresh_origin_head(self, main_path: Path, *, configure_fetch: bool = True) -> None:
        """Fetch the current default branch and update origin/HEAD."""
        with self._origin_fetch_guard(main_path) as (default_ref, fetch_specs):
            if default_ref is None:
                raise RuntimeError("Failed to determine origin's default branch.")
            branch = default_ref.removeprefix("refs/heads/")
            fetch_spec = f"+{default_ref}:refs/remotes/origin/{branch}"
            if (
                configure_fetch
                and fetch_spec not in fetch_specs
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
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            subprocess.run(
                ["git", *_FETCH_CONFIG, "fetch", "--no-write-fetch-head", "origin", fetch_spec],
                cwd=main_path,
                check=True,
                capture_output=True,
                text=True,
                errors="surrogateescape",
            )
            subprocess.run(
                ["git", "remote", "set-head", "origin", branch],
                cwd=main_path,
                check=True,
                capture_output=True,
                text=True,
            )

    def resolve_origin_head(self, main_path: Path) -> str:
        command = ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]
        try:
            return subprocess.run(
                command, cwd=main_path, check=True, capture_output=True, text=True
            ).stdout.strip()
        except subprocess.CalledProcessError:
            with self._repository_write_lock(main_path):
                subprocess.run(
                    ["git", "remote", "set-head", "origin", "--auto"],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            return subprocess.run(
                command, cwd=main_path, check=True, capture_output=True, text=True
            ).stdout.strip()

    def fast_forward_default_branch(self, main_path: Path) -> None:
        """Switch the root clone to its default branch and fast-forward it.

        The root clone is exclusively managed by Workdash and must always stay
        on the default branch; item branches live in dedicated worktrees.
        """

        def default_branch_state() -> tuple[str, bool, bool]:
            upstream = self.resolve_origin_head(main_path)
            local_ref = f"refs/heads/{upstream.removeprefix('origin/')}"
            branch = subprocess.run(
                ["git", "symbolic-ref", "--quiet", "HEAD"],
                cwd=main_path,
                capture_output=True,
                text=True,
            )
            if branch.returncode != 0 or branch.stdout.strip() != local_ref:
                return upstream, False, False
            shas = subprocess.run(
                ["git", "show-ref", "--hash", "--verify", local_ref, f"refs/remotes/{upstream}"],
                cwd=main_path,
                capture_output=True,
                text=True,
            )
            commits = shas.stdout.splitlines()
            return (
                upstream,
                True,
                shas.returncode == 0 and len(commits) == 2 and commits[0] == commits[1],
            )

        branch_description = "the default branch"
        try:
            # The ref may already be current while another request's post-merge hook runs.
            upstream, _, current = default_branch_state()
            if current:
                return
            branch_description = f"the default branch ({upstream.removeprefix('origin/')})"
            with self.checkout_refresh_lock(main_path):
                upstream, on_default, current = default_branch_state()
                if current:
                    return
                default_branch = upstream.removeprefix("origin/")
                branch_description = f"the default branch ({default_branch})"
                if on_default:
                    # Unlike switch, merge can advance HEAD during a staged revert resolution.
                    if self.get_git_path("REVERT_HEAD", main_path).exists():
                        raise RuntimeError(
                            f"Failed to fast-forward {branch_description} in {main_path}: "
                            "finish or abort the in-progress revert before retrying."
                        )
                else:
                    # Git selects the tree and checks occupancy before moving HEAD.
                    # Guard just the destination so unrelated checkouts can still proceed.
                    branch_ref = f"refs/heads/{default_branch}"
                    common_dir = self.get_git_path("config", main_path).parent.resolve()
                    with (
                        self.branch_checkout_lock(main_path, default_branch),
                        self._branch_ref_lock(common_dir, branch_ref),
                        self._root_checkout_config(main_path, branch_ref),
                    ):
                        subprocess.run(
                            ["git", "switch", default_branch],
                            cwd=main_path,
                            check=True,
                            capture_output=True,
                            text=True,
                        )
                with self._root_checkout_config(main_path, upstream=upstream) as target:
                    subprocess.run(
                        ["git", "merge", "--ff-only", target],
                        cwd=main_path,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Failed to fast-forward {branch_description} in {main_path}: "
                "git is not installed or not on PATH."
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Failed to fast-forward {branch_description} in {main_path}: {safe_error(exc)}"
            ) from exc

    def create_worktree(
        self,
        main_path: Path,
        wt_path: Path,
        branch: str,
        start_ref: str | None,
        *,
        pr_head_repo: str | None = None,
        pull_existing: bool = False,
        publication: AbstractContextManager[None] | None = None,
    ) -> bool:
        """Prepare a worktree, rolling back failures. Return whether the PR branch diverged.

        Reuse the local branch if it exists; start_ref is the fallback for a missing branch.
        For PR heads, require tracking from the specified repository; other callers may
        request a best-effort pull when reusing a branch. The publication context keeps
        the checkout private until preparation succeeds or rollback finishes.
        """
        if wt_path.exists():
            raise RuntimeError(f"Worktree path {wt_path} is already occupied.")
        created_branch = None
        tracking_undo: dict[str, bytes | None] = {}
        moved_tip = None
        adding = False
        with ExitStack() as checkout_guard:
            try:
                try:
                    # A root switch must not claim a new branch before creation or rollback finishes.
                    checkout_guard.enter_context(self.branch_checkout_lock(main_path, branch))
                    # A default-branch switch can claim the branch after checkout selection.
                    if self.find_worktree_for_branch(main_path, branch) == main_path.resolve():
                        raise WorktreeBranchChangedError(
                            f"Failed to create worktree for branch {branch}: {str(wt_path)!r}: "
                            f"the branch is now checked out in {main_path}."
                        )
                    # A fetch can prune even a checked-out ref. Exclude only that ref until publication.
                    common_dir = self.get_git_path("config", main_path).parent.resolve()
                    checkout_guard.enter_context(
                        self._branch_ref_lock(common_dir, f"refs/heads/{branch}")
                    )
                    if start_ref is None:
                        local_ref = subprocess.run(
                            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                            cwd=main_path,
                            capture_output=True,
                            text=True,
                            errors="replace",
                        )
                        if local_ref.returncode == 1:
                            raise WorktreeBranchChangedError(
                                f"Local branch {branch} no longer exists in {main_path}."
                            )
                        local_ref.check_returncode()
                    if publication is not None:
                        checkout_guard.enter_context(publication)
                    if start_ref is not None:
                        # Branch creation can also write shared tracking config.
                        with self._repository_write_lock(main_path):
                            if not self.local_branch_exists(main_path, branch):
                                try:
                                    subprocess.run(
                                        ["git", "branch", branch, start_ref],
                                        cwd=main_path,
                                        check=True,
                                        capture_output=True,
                                        text=True,
                                        errors="replace",
                                    )
                                except subprocess.CalledProcessError:
                                    # Git can write the ref before it fails to configure tracking.
                                    if self.local_branch_exists(main_path, branch):
                                        created_branch = branch
                                    raise
                                created_branch = branch
                    adding = True
                    self._add_worktree(main_path, wt_path, branch)
                    if created_branch is not None or pr_head_repo is not None:
                        self._set_branch_upstream(
                            main_path,
                            wt_path,
                            branch,
                            tracking_undo if created_branch is None else None,
                        )
                except FileNotFoundError as exc:
                    raise RuntimeError(
                        f"Failed to create worktree for branch {branch}: {str(wt_path)!r}: "
                        "git is not installed or not on PATH."
                    ) from exc
                except (subprocess.CalledProcessError, OSError) as exc:
                    raise RuntimeError(
                        f"Failed to create worktree for branch {branch}: {str(wt_path)!r}: "
                        f"{_checkout_error(exc)}"
                    ) from exc
                if pr_head_repo is not None:
                    # Verify before moving an existing branch; a verified divergent checkout is kept.
                    head = (branch, pr_head_repo)
                    verify_pr_checkout(wt_path, head, git=self)
                    diverged = False
                    if created_branch is None:
                        try:
                            # Another checkout can fetch into the shared tracking ref.
                            upstream_sha = subprocess.run(
                                ["git", "rev-parse", "--verify", f"refs/remotes/origin/{branch}"],
                                cwd=wt_path,
                                check=True,
                                capture_output=True,
                                text=True,
                            ).stdout.strip()
                            ahead, behind = self.get_ahead_behind(upstream_sha, wt_path)
                            diverged = bool(ahead and behind)
                            if not diverged:
                                old_tip = self.get_head_sha(wt_path) if behind else None
                                subprocess.run(
                                    ["git", "merge", "--ff-only", upstream_sha],
                                    cwd=wt_path,
                                    check=True,
                                    capture_output=True,
                                    text=True,
                                    errors="replace",  # Merge hooks may emit non-text bytes.
                                )
                                if old_tip is not None:
                                    moved_tip = old_tip, upstream_sha
                                    verify_pr_checkout(wt_path, head, git=self)
                        except (subprocess.CalledProcessError, OSError) as exc:
                            raise RuntimeError(
                                f"Failed to update {branch} from origin/{branch} in {wt_path}: "
                                f"{safe_error(exc)}"
                            ) from exc
                    return diverged
                elif created_branch is None and pull_existing:
                    # Publish the usable local branch rather than queue its optional refresh.
                    with suppress(subprocess.CalledProcessError, OSError):
                        self.pull_ff_only(wt_path, wait_for_fetch=False)
                    # Even a successful fetch can prune the local branch under a configured refspec.
                    if subprocess.run(
                        ["git", "rev-parse", "--verify", "HEAD"], cwd=wt_path, capture_output=True
                    ).returncode:
                        raise RuntimeError(
                            f"Cannot publish worktree {wt_path}: {branch} has no valid HEAD after refresh."
                        )
            except BaseException:
                try:
                    if moved_tip is not None:
                        self._undo_pr_fast_forward(main_path, branch, *moved_tip)
                    if tracking_undo:
                        self._restore_local_tracking(main_path, branch, tracking_undo)
                finally:
                    self._discard_worktree_creation(
                        main_path, wt_path, created_branch, adding=adding
                    )
                raise
        return False

    @contextmanager
    def detached_worktree(
        self,
        repo_path: Path,
        ref: str,
        *,
        prefix: str,
        name: str,
        warn_on_cleanup_failure: bool = False,
    ) -> Iterator[Path]:
        """Own a detached checkout without letting review cleanup mask its outcome."""
        with (
            nullcontext(tempfile.mkdtemp(prefix=prefix))
            if warn_on_cleanup_failure
            else tempfile.TemporaryDirectory(prefix=prefix)
        ) as directory:
            path = Path(directory) / name
            added = False
            try:
                self._add_worktree(repo_path, path, ref, detach=True)
                added = True
                yield path
            finally:
                try:
                    if added:
                        with self._registration_lock(repo_path):
                            self._remove_worktree(repo_path, path)
                    else:
                        self._discard_worktree_creation(repo_path, path)
                    if warn_on_cleanup_failure:
                        path.parent.rmdir()
                except (subprocess.CalledProcessError, OSError, RuntimeError) as error:
                    if not warn_on_cleanup_failure:
                        raise
                    logging.getLogger(__name__).warning(
                        "Could not clean up review checkout at %s: %s", path, safe_error(error)
                    )

    def local_branch_exists(self, main_path: Path, branch: str) -> bool:
        result = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=main_path,
            capture_output=True,
        )
        return result.returncode == 0

    def remote_branch_exists(self, main_path: Path, branch: str) -> bool:
        result = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
            cwd=main_path,
            capture_output=True,
        )
        return result.returncode == 0

    def find_worktree_for_branch(self, main_path: Path, branch: str) -> Path | None:
        """Find an existing worktree checked out on the given branch via git."""
        if not main_path.is_dir():
            return None
        try:
            lock = self._registration_lock(main_path)
        except (subprocess.CalledProcessError, OSError, RuntimeError):
            return None
        with lock:
            result = subprocess.run(
                ["git", "worktree", "list", "--porcelain"],
                cwd=main_path,
                capture_output=True,
                text=True,
            )
        if result.returncode != 0:
            return None
        current_path = None
        for line in result.stdout.splitlines():
            if line.startswith("worktree "):
                current_path = line[len("worktree ") :]
            elif line.startswith("branch refs/heads/"):
                wt_branch = line[len("branch refs/heads/") :]
                if wt_branch == branch and current_path is not None:
                    wt = Path(current_path)
                    if wt.is_dir():
                        return wt
        return None

    def merge_base_with_origin_default(self, worktree: str) -> str | None:
        """Return the merge-base commit between HEAD and origin's default branch."""
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"],
            cwd=worktree,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None
        default_branch = result.stdout.strip()
        if not default_branch:
            return None
        result = subprocess.run(
            ["git", "merge-base", "HEAD", default_branch],
            cwd=worktree,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None
        commit = result.stdout.strip()
        return commit if commit else None

    @staticmethod
    def repo_from_remote_url(remote_url: str) -> str:
        normalized = remote_url.strip().rstrip("/").removesuffix(".git")
        if "://" not in normalized and ":" in normalized:
            normalized = normalized.replace(":", "/", 1)
        parts = normalized.rsplit("/", 2)
        if len(parts) < 2:
            return ""
        return f"{parts[-2]}/{parts[-1]}"

    def _github_upstream_repo(self, url: str) -> str | None:
        if "://" not in url and (
            match := re.fullmatch(
                r"((?:[^/@:\s]+@)?(?:ssh\.)?github\.com\.?):(\S+)", url, re.IGNORECASE
            )
        ):
            authority, path = match.groups()
            url = f"ssh://{authority}/{path}"
        if "://" in url and not any(char.isspace() for char in url):
            try:
                parsed = urlsplit(url)
            except ValueError:
                return None
            if (parsed.hostname or "").removesuffix(".") in {"github.com", "ssh.github.com"}:
                # Normalize only the parent identity; Git still uses the configured transport.
                url = parsed._replace(scheme="https", netloc="github.com").geturl()
        identity = self.repository_identity(url)
        return identity[1] if identity and identity[0] == "github.com" else None

    def _upstream_source(self, checkout: Path) -> tuple[str, str | None]:
        # Fetch uses the first raw URL. Git's URL rewriting may change its transport.
        urls = subprocess.run(
            ["git", "config", "--null", "--get-all", "remote.upstream.url"],
            cwd=checkout,
            capture_output=True,
            text=True,
        )
        if urls.returncode != 1:
            urls.check_returncode()
        url = urls.stdout.partition("\0")[0]
        parent = self._github_upstream_repo(url) if ":" in url else None
        return url, parent.lower() if parent else None

    def _conflicting_github_rewrite(self, checkout: Path, remote: str, repo: str) -> str | None:
        """Keep the configured identity for transport rewrites that do not name a GitHub repo."""
        effective = self._github_upstream_repo(self._fetch_url(checkout, remote).strip())
        return effective.lower() if effective and effective.lower() != repo else None

    @staticmethod
    def _fetch_url(checkout: Path, remote: str) -> str:
        return subprocess.run(
            ["git", "ls-remote", "--get-url", "--", remote],
            cwd=checkout,
            capture_output=True,
            text=True,
            errors="surrogateescape",
            check=True,
        ).stdout.removesuffix("\n")

    @staticmethod
    def _fetch_destination(destination: str) -> str:
        """Match Git's literal ref expansion; wildcard destinations expand as written."""
        if not destination or destination.startswith("refs/") or "*" in destination:
            return destination
        if destination.startswith(("heads/", "tags/", "remotes/")):
            return f"refs/{destination}"
        return f"refs/heads/{destination}"

    def _fork_diff_marker(self, checkout: Path, item: WorkItem) -> Path:
        identity = sha256(f"{item.repo.lower()}#{item.number}".encode()).hexdigest()
        return self.get_git_path(f"workdash/branchdiff-prs/{identity}", checkout)

    def _comparison_ref_matches(
        self, checkout: Path, ref: str, expected_sha: str | None = None
    ) -> bool:
        result = subprocess.run(
            ["git", "show-ref", "--hash", "--verify", ref],
            cwd=checkout,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and expected_sha in {None, result.stdout.strip()}

    def _verified_legacy_diff_base(
        self, checkout: Path, branch: str, base_oids: tuple[str, ...]
    ) -> str | None:
        """Verify a tracking ref by commit, independently of the upstream URL."""
        with suppress(OSError):
            result = subprocess.run(
                ["git", "rev-parse", "--verify", f"refs/remotes/upstream/{branch}^{{commit}}"],
                cwd=checkout,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0 and (oid := result.stdout.strip()) in base_oids:
                return oid
        return None

    def _native_upstream_fetch_source(
        self, checkout: Path
    ) -> tuple[str, str, str, set[str] | None] | None:
        """Verify which parent branches a native fetch can mirror into the comparison cache."""
        with suppress(subprocess.CalledProcessError, OSError, UnicodeError):
            url, parent = self._upstream_source(checkout)
            if parent is None:
                return None
            specs = subprocess.run(
                ["git", "config", "--null", "--get-all", "remote.upstream.fetch"],
                cwd=checkout,
                capture_output=True,
                text=True,
            )
            if specs.returncode != 0:
                return None
            # Leave custom mappings to explicit Branch Diff refreshes.
            if specs.stdout == f"+refs/heads/*:{_UPSTREAM_REFS}*\0":
                tracked_branches = None
            else:
                tracked_branches = set()
                for spec in specs.stdout.removesuffix("\0").split("\0"):
                    match = re.fullmatch(rf"\+refs/heads/([^:*]+):{_UPSTREAM_REFS}\1", spec)
                    if not match:
                        return None
                    tracked_branches.add(match[1])
            effective_url = self._fetch_url(checkout, "upstream")
            effective_parent = self._github_upstream_repo(effective_url)
            if effective_parent is None or effective_parent.lower() == parent:
                return parent, url, effective_url, tracked_branches
        return None

    def _comparison_ref_snapshot(self, checkout: Path, *prefixes: str) -> dict[str, str]:
        result = subprocess.run(
            [
                "git",
                "for-each-ref",
                "--format=%(if)%(symref)%(then)%(else)%(refname) %(objectname)%(end)",
                *prefixes,
            ],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        )
        return dict(line.split(" ", 1) for line in result.stdout.split("\n") if line)

    def _refresh_upstream_comparison(self, checkout: Path, parent: str) -> None:
        self._fetch_remote(checkout, "upstream")
        try:
            _, current_parent = self._upstream_source(checkout)
            if current_parent != parent:
                logging.getLogger(__name__).warning(
                    "Could not cache Branch Diff refs for %s in %s: upstream changed during fetch",
                    parent,
                    checkout,
                )
                return
            # Prune the comparison refs even if upstream was pruned on an earlier fetch.
            self._fetch_comparison_refs(checkout, "upstream", parent)
        except (RuntimeError, subprocess.CalledProcessError, OSError) as exc:
            logging.getLogger(__name__).warning(
                "Could not cache Branch Diff refs in %s: %s", checkout, safe_error(exc)
            )

    def _fetch_comparison_refs(
        self,
        checkout: Path,
        remote: str,
        parent: str,
        *,
        default: bool = False,
    ) -> None:
        namespace = self._fork_diff_namespace(parent)
        result = subprocess.run(
            ["git", "config", "--get-all", "remote.upstream.fetch"],
            cwd=checkout,
            capture_output=True,
            text=True,
        )
        if result.returncode != 1:
            result.check_returncode()
        specs = [line for line in result.stdout.split("\n") if line]
        prefix = "refs/remotes/upstream/"
        if default and not any(not spec.startswith("^") for spec in specs):
            specs.append(f"+refs/heads/*:{prefix}*")
        scoped = []
        for spec in specs:
            source, _, destination = spec.partition(":")
            destination = self._fetch_destination(destination)
            if spec.startswith("^"):
                scoped.append(spec)
            elif destination.startswith(prefix):
                scoped.append(f"{source}:{namespace}/{destination.removeprefix(prefix)}")
        if any(not spec.startswith("^") for spec in scoped):
            if self._conflicting_github_rewrite(checkout, remote, parent):
                raise RuntimeError(
                    "Git rewrites the comparison remote to a different GitHub repository."
                )
            subprocess.run(
                [
                    "git",
                    *_FETCH_CONFIG,
                    "fetch",
                    "--atomic",
                    "--prune",
                    "--no-write-fetch-head",
                    "--no-tags",
                    "--no-prune-tags",
                    "--no-recurse-submodules",
                    "--refmap=",
                    "--",
                    remote,
                    *scoped,
                ],
                cwd=checkout,
                check=True,
                capture_output=True,
                text=True,
            )

    @staticmethod
    def _fork_diff_namespace(repo: str) -> str:
        # GitHub names such as .github are not valid components in Git ref paths.
        return f"refs/workdash/branchdiff/{sha256(repo.lower().encode()).hexdigest()}"

    def _fetch_remote(self, checkout: Path, remote: str) -> None:
        try:
            subprocess.run(
                [
                    "git",
                    *_FETCH_CONFIG,
                    "fetch",
                    "--atomic",
                    "--prune",
                    "--no-write-fetch-head",
                    remote,
                ],
                cwd=checkout,
                check=True,
                capture_output=True,
                text=True,
                errors="surrogateescape",
            )
        except (subprocess.CalledProcessError, OSError) as exc:
            raise RuntimeError(
                f"Failed to fetch {remote} in {checkout}: {safe_error(exc)}"
            ) from exc

    def _write_comparison_refs(self, checkout: Path, confirmed: dict[str, str | None]) -> None:
        """Cache verified tips or deletions without requiring the transaction to succeed."""
        if not confirmed:
            return
        payload = "".join(
            f"update {ref} {sha}\n" if sha is not None else f"delete {ref}\n"
            for ref, sha in confirmed.items()
        )
        try:
            subprocess.run(
                ["git", "update-ref", "--no-deref", "--stdin"],
                cwd=checkout,
                input=payload,
                check=True,
                capture_output=True,
                text=True,
            )
        except (subprocess.CalledProcessError, OSError) as exc:
            logging.getLogger(__name__).warning(
                "Could not cache Branch Diff refs in %s: %s", checkout, safe_error(exc)
            )

    def _set_branch_upstream(
        self, main_path: Path, wt_path: Path, branch: str, undo: dict[str, bytes | None] | None
    ) -> None:
        """Configure local tracking, recording successful writes to an existing branch."""
        try:
            with self._repository_write_lock(main_path):
                for setting, value in (("remote", "origin"), ("merge", f"refs/heads/{branch}")):
                    key = f"branch.{branch}.{setting}"
                    previous = None
                    if undo is not None:
                        result = subprocess.run(
                            ["git", "config", "--local", "--null", "--get", key],
                            cwd=main_path,
                            capture_output=True,
                        )
                        if result.returncode != 1:
                            result.check_returncode()
                            previous = result.stdout.removesuffix(b"\0")
                    subprocess.run(
                        ["git", "config", key, value],
                        cwd=main_path,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    if undo is not None:
                        # A merge hook can change tracking even if this write kept the same value.
                        undo[key] = previous
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Failed to configure tracking for {branch} in {wt_path}: {safe_error(exc)}"
            ) from exc

    def _undo_pr_fast_forward(
        self, main_path: Path, branch: str, old_tip: str, fast_forward_tip: str
    ) -> None:
        # A merge hook may have moved the branch again; never undo that work.
        try:
            with self._repository_write_lock(main_path):
                subprocess.run(
                    ["git", "update-ref", f"refs/heads/{branch}", old_tip, fast_forward_tip],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
        except (subprocess.CalledProcessError, OSError) as exc:
            logging.getLogger(__name__).warning(
                "Could not restore the tip of %s in %s: %s", branch, main_path, safe_error(exc)
            )

    def _restore_local_tracking(
        self, main_path: Path, branch: str, previous: dict[str, bytes | None]
    ) -> None:
        try:
            with self._repository_write_lock(main_path):
                for key, value in previous.items():
                    if value is not None:
                        present = subprocess.run(
                            ["git", "config", "--local", "--get", key],
                            cwd=main_path,
                            capture_output=True,
                        )
                        if present.returncode == 1:
                            # Re-inserting a removed key can move it across an include.
                            logging.getLogger(__name__).warning(
                                "%s was removed during checkout setup in %s; leaving it absent.",
                                key,
                                main_path,
                            )
                            continue
                        present.check_returncode()
                    assignment = (
                        ["--replace-all", key, value] if value is not None else ["--unset-all", key]
                    )
                    result = subprocess.run(
                        ["git", "config", "--local", *assignment],
                        cwd=main_path,
                        capture_output=True,
                    )
                    if (
                        value is not None or result.returncode != 5
                    ):  # Git reports missing keys as 5.
                        result.check_returncode()
        except (subprocess.CalledProcessError, OSError) as exc:
            raise RuntimeError(
                f"Failed to restore tracking for {branch} in {main_path}: {safe_error(exc)}"
            ) from exc

    def _add_worktree(self, repo_path: Path, path: Path, ref: str, *, detach: bool = False) -> None:
        args = [*(["--detach"] if detach else []), str(path), ref]

        def add_with_native_hooks() -> None:
            self._remove_worktree(repo_path, path)
            subprocess.run(
                ["git", "worktree", "add", *args],
                cwd=repo_path,
                check=True,
                capture_output=True,
                text=True,
                errors="replace",
            )

        with self._registration_lock(repo_path):
            subprocess.run(
                ["git", "worktree", "add", "--no-checkout", *args],
                cwd=repo_path,
                check=True,
                capture_output=True,
                text=True,
                errors="replace",
            )
            configured = self._post_checkout_config(repo_path)
            if configured != self._post_checkout_config(path):
                add_with_native_hooks()
                return
        subprocess.run(
            ["git", "reset", "--hard", "--no-recurse-submodules"],
            cwd=path,
            check=True,
            capture_output=True,
            text=True,
            errors="replace",
        )
        # Reset can materialize a tracked hook or config include.
        if configured and (
            configured != self._post_checkout_config(path)
            or self._post_checkout_file(repo_path) != self._post_checkout_file(path)
        ):
            with self._registration_lock(repo_path):
                add_with_native_hooks()
            return
        env = None
        if configured:
            command = ["git", "hook", "run"]
            # Native worktree add runs hooks serially. Git 2.54 has configured
            # hooks but no jobs option; inspect help without dispatching a hook.
            help_output = subprocess.run(
                [*command, "-h"], cwd=path, capture_output=True, env={**os.environ, "LC_ALL": "C"}
            ).stdout
            if b"--jobs" in help_output:
                command.append("--jobs=1")
            command.extend(("--ignore-missing", "post-checkout", "--"))
        elif (hook := self._post_checkout_file(repo_path)) is not None:
            # Native add resolves the file hook in the source but runs it in the new checkout.
            command = [str(hook)]
            exec_path = subprocess.run(
                ["git", "--exec-path"], cwd=repo_path, check=True, capture_output=True, text=True
            ).stdout.rstrip("\n")
            env = os.environ.copy()
            # Native add clears the source context so Git discovers the new worktree.
            env.pop("GIT_DIR", None)
            env.pop("GIT_WORK_TREE", None)
            env["GIT_EXEC_PATH"] = exec_path
            env["PATH"] = os.pathsep.join((exec_path, env.get("PATH", os.defpath)))
        else:
            return
        sha = self.get_head_sha(path)
        command.extend(("0" * len(sha), sha, "1"))
        try:
            subprocess.run(
                command,
                cwd=path,
                check=True,
                capture_output=True,
                text=True,
                errors="replace",
                stdin=subprocess.DEVNULL,
                env=env,
            )
        except OSError as exc:
            if configured or exc.errno != ENOEXEC:
                raise
            # Native Git runs executable hooks without a shebang through the shell.
            subprocess.run(
                ["/bin/sh", *command],
                cwd=path,
                check=True,
                capture_output=True,
                text=True,
                errors="replace",
                stdin=subprocess.DEVNULL,
                env=env,
            )

    def _post_checkout_file(self, checkout: Path) -> Path | None:
        hook = self.get_git_path("hooks/post-checkout", checkout)
        return hook if hook.is_file() and os.access(hook, os.X_OK) else None

    def _post_checkout_config(self, checkout: Path) -> list[tuple[bytes, bytes]]:
        """Compare values without trying to interpret Git's hook configuration."""
        result = subprocess.run(
            ["git", "config", "--null", "--get-regexp", r"^hook\..+\.(event|command|enabled)$"],
            cwd=checkout,
            capture_output=True,
        )
        if result.returncode != 1:
            result.check_returncode()
        entries = [entry.partition(b"\n") for entry in result.stdout.split(b"\0")]
        names = {
            key.removesuffix(b".event")
            for key, _, value in entries
            if key.endswith(b".event") and value == b"post-checkout"
        }
        if not names:
            return []
        return [
            (key, value)
            for key, _, value in entries
            if key == b"hook.post-checkout.enabled"
            or (key.endswith(b".event") and value == b"post-checkout")
            or (key.rpartition(b".")[0] in names and (not key.endswith(b".event") or not value))
        ]

    def _remove_worktree(self, repo_path: Path, path: Path) -> None:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(path)],
            cwd=repo_path,
            check=True,
            capture_output=True,
            text=True,
        )

    @staticmethod
    def _branch_ref_lock(common_dir: Path, ref: str) -> _GitLock:
        # Creation already holds this ref when its own best-effort fetch runs.
        return _git_write_lock((common_dir, f"branch-ref:{ref}"), RLock)

    def _registration_lock(self, repo_path: Path) -> _GitLock:
        return _git_write_lock(
            (self.get_git_path("config", repo_path).parent.resolve(), "worktree")
        )

    def _discard_worktree_creation(
        self, repo_path: Path, path: Path, new_branch: str | None = None, *, adding: bool = True
    ) -> None:
        """Discard the directory and branch owned by an unsuccessful add."""
        try:
            if adding:
                with self._registration_lock(repo_path):
                    try:
                        self._remove_worktree(repo_path, path)
                    except subprocess.CalledProcessError:
                        registered = subprocess.run(
                            ["git", "worktree", "list", "--porcelain", "-z"],
                            cwd=repo_path,
                            check=True,
                            capture_output=True,
                            text=True,
                        ).stdout.split("\0")
                        if f"worktree {path.resolve()}" in registered:
                            raise
                        if path.exists():
                            shutil.rmtree(path)
            if new_branch is not None and self.local_branch_exists(repo_path, new_branch):
                with self._repository_write_lock(repo_path):
                    subprocess.run(
                        ["git", "branch", "-D", new_branch],
                        cwd=repo_path,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
        except (subprocess.CalledProcessError, OSError) as exc:
            raise CheckoutRollbackError(
                f"Could not discard incomplete worktree {path}: {safe_error(exc)}"
            ) from exc

    def _fetch_for_pull(
        self,
        worktree: Path,
        *,
        expected_head: tuple[str, str] | None,
        wait_for_fetch: bool,
        fork_parent: str | None = None,
    ) -> tuple[str | None, bool]:
        """Fetch the upstream and report the merge candidate and configured origin fetch status."""
        branch = ""

        def select_remote() -> str:
            nonlocal branch
            branch = (
                subprocess.run(
                    ["git", "symbolic-ref", "--quiet", "HEAD"],
                    cwd=worktree,
                    capture_output=True,
                    text=True,
                )
                .stdout.removesuffix("\n")
                .removeprefix("refs/heads/")
            )
            if not branch:
                return "origin"
            return (
                subprocess.run(
                    ["git", "config", "--get", f"branch.{branch}.remote"],
                    cwd=worktree,
                    capture_output=True,
                    text=True,
                ).stdout.removesuffix("\n")
                or "origin"
            )

        write_guard = ExitStack()
        try:
            remote, refspecs = write_guard.enter_context(
                self._fetch_write_guard(
                    worktree, None, select_remote=select_remote, wait=wait_for_fetch
                )
            )
            if remote is None:
                return None, False
            verify_pr_checkout(worktree, expected_head, git=self)
            if expected_head is None and fork_parent is not None and remote == "upstream":
                _, source = self._upstream_source(worktree)
                fork = self.remote_repo(worktree, "origin")
                # Another PR can repoint this shared alias; skip rather than merge unrelated work.
                if source is None or source not in {fork_parent.lower(), (fork or "").lower()}:
                    logging.getLogger(__name__).warning(
                        "Skipped working-branch refresh in %s: upstream source %s "
                        "is neither the selected fork nor its parent.",
                        worktree,
                        source if source and is_repository_name(source) else "(unrecognized)",
                    )
                    return None, False
                if rewritten := self._conflicting_github_rewrite(worktree, remote, source):
                    logging.getLogger(__name__).warning(
                        "Skipped working-branch refresh in %s: Git rewrites upstream from %s to %s.",
                        worktree,
                        source if is_repository_name(source) else "(unrecognized)",
                        rewritten if is_repository_name(rewritten) else "(unrecognized)",
                    )
                    return None, False
            # Keep pruning and updates in Git's transaction if a mapping is refused.
            command = ["git", *_FETCH_CONFIG, "fetch", "--atomic"]
            branch_ref = f"refs/heads/{branch}"
            identity_map = f"{branch_ref}:{branch_ref}"
            current_head_mappings = {identity_map, f"+{identity_map}"}
            candidate_ref = None
            if branch and current_head_mappings.intersection(refspecs):
                merge_refs = (
                    subprocess.run(
                        ["git", "config", "--null", "--get-all", f"branch.{branch}.merge"],
                        cwd=worktree,
                        capture_output=True,
                        text=True,
                    )
                    .stdout.removesuffix("\0")
                    .split("\0")
                )
                if set(merge_refs) == {branch_ref}:
                    # Only the fast-forward check may move HEAD; leave other mappings to Git.
                    candidate_ref = f"refs/worktree/workdash-pull/{uuid4().hex}"
                    write_guard.callback(
                        subprocess.run,
                        ["git", "update-ref", "-d", candidate_ref],
                        cwd=worktree,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    refspecs = [spec for spec in refspecs if spec not in current_head_mappings]
                    command += [
                        "--no-write-fetch-head",
                        "--refmap=",
                        "--",
                        remote,
                        *refspecs,
                        f"{branch_ref}:{candidate_ref}",
                    ]
            if candidate_ref is None:
                command.append(remote)
            subprocess.run(command, cwd=worktree, capture_output=True, check=True)
            if candidate_ref is not None:
                merge_head = subprocess.run(
                    ["git", "rev-parse", "--verify", "--quiet", candidate_ref],
                    cwd=worktree,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                return merge_head or None, False
            merge_heads = [
                fields[0].decode("ascii")
                for line in self.get_git_path("FETCH_HEAD", worktree).read_bytes().splitlines()
                if len(fields := line.split(b"\t", 2)) == 3 and not fields[1]
            ]
            # A configured origin fetch already applied its mappings and exclusions.
            return (merge_heads[0] if len(merge_heads) == 1 else None), remote == "origin"
        except subprocess.CalledProcessError as exc:
            logging.getLogger(__name__).warning(
                "Could not fetch updates for %s (git exit %s). Checkout left unchanged. "
                "Check remote access and fetch configuration.",
                worktree,
                exc.returncode,
            )
            return None, False
        finally:
            write_guard.close()

    @contextmanager
    def _origin_fetch_guard(
        self, checkout: Path, branch: str | None = None
    ) -> Iterator[tuple[str | None, list[str]]]:
        """Discover a named branch or HEAD without blocking writes in the clone."""
        ref = f"refs/heads/{branch}" if branch is not None else None
        args = ["--exit-code", "--heads", "origin", ref] if ref else ["--symref", "origin", "HEAD"]

        while True:
            url = self._fetch_url(checkout, "origin")
            result = subprocess.run(
                ["git", "ls-remote", *args],
                cwd=checkout,
                capture_output=True,
                text=True,
                errors="surrogateescape",
            )
            if ref is None:
                result.check_returncode()
                source_ref = next(
                    (
                        line.removeprefix("ref: ").partition("\t")[0]
                        for line in result.stdout.split("\n")
                        if line.startswith("ref: refs/heads/")
                    ),
                    None,
                )
            else:
                if result.returncode not in (0, 2):
                    raise RuntimeError(
                        f"Failed to find origin/{branch}: {result.stderr.strip() or 'branch not found'}"
                    )
                source_ref = ref
            with self._fetch_write_guard(
                checkout, "origin", source_ref=source_ref, expected_url=url
            ) as (remote, specs):
                if remote is not None:
                    yield source_ref if result.returncode == 0 else None, specs
                    return

    @contextmanager
    def _fetch_write_guard(
        self,
        checkout: Path,
        known_remote: str | None,
        *,
        select_remote: Callable[[], str | None] | None = None,
        source_ref: str | None = None,
        expected_url: str | None = None,
        wait: bool = True,
    ) -> Iterator[tuple[str | None, list[str]]]:
        """Keep the writer only once no configured fetch destination is busy.

        A known remote can bypass unrelated switches even when it needs preparation.
        """
        common_dir = self.get_git_path("config", checkout).parent.resolve()
        writer = _git_write_lock(common_dir)
        while True:
            with ExitStack() as locks:
                if not writer.acquire(blocking=wait):
                    break
                locks.callback(writer.release)
                change = _root_checkout_changes.get(common_dir)
                refresh_pending = False
                switch_ref = None
                if change is not None:
                    root, is_pending, changed_paths, switch_ref = change
                    if (changed_paths is None or changed_paths) and is_pending():
                        affected = self._affected_fetch_remotes(checkout, root, changed_paths)
                        refresh_pending = (
                            affected is None
                            or bool(affected)
                            and (known_remote is None or known_remote in affected)
                        )
                if refresh_pending:
                    busy = self.checkout_refresh_lock(root)
                else:
                    # Once HEAD has moved, the hook can finish on its own; the writer
                    # keeps another refresh from changing which config the fetch reads.
                    remote = select_remote() if select_remote is not None else known_remote
                    if (
                        expected_url is not None
                        and remote is not None
                        and self._fetch_url(checkout, remote) != expected_url
                    ):
                        # Discovery must use the same transport as the guarded fetch.
                        remote = None
                    specs = self._fetch_refspecs(checkout, remote) if remote is not None else []
                    for ref in sorted(
                        self._fetch_branch_refs(checkout, specs, source_ref, switch_ref)
                    ):
                        busy = self._branch_ref_lock(common_dir, ref)
                        if not busy.acquire(blocking=False):
                            break
                        locks.callback(busy.release)
                    else:
                        yield remote, specs
                        return
            if not wait:
                break
            # Other checkouts need the writer. Redo selection and mappings after waiting.
            if refresh_pending:
                # Git doesn't signal when HEAD moves, and the refresh lock outlives that move.
                if busy.acquire(timeout=0.1):
                    busy.release()
            else:
                with busy:
                    pass
        yield None, []

    @contextmanager
    def _root_checkout_config(
        self, checkout: Path, branch_ref: str | None = None, *, upstream: str | None = None
    ) -> Iterator[str]:
        """Publish the root update until native Git finishes changing checkout files."""
        root = checkout.absolute()
        common_dir = self.get_git_path("config", checkout).parent.resolve()
        writer = _git_write_lock(common_dir)
        head_command = (
            ["git", "symbolic-ref", "--quiet", "HEAD"]
            if branch_ref is not None
            else ["git", "rev-parse", "--verify", "HEAD"]
        )

        def read_head() -> bytes:
            return subprocess.run(head_command, cwd=root, capture_output=True).stdout

        def is_pending() -> bool:
            # Git writes the files before updating HEAD and running the hook.
            head = read_head()
            if branch_ref is not None:
                return head != checkpoint
            return not head or head == checkpoint

        target = branch_ref or ""
        changed_paths = None
        with writer:
            checkpoint = read_head() if branch_ref is None else os.fsencode(f"{branch_ref}\n")
            if upstream is not None:
                # Pin the merge target so a concurrent fetch cannot invalidate the path diff.
                target = subprocess.run(
                    ["git", "rev-parse", "--verify", f"{upstream}^{{commit}}"],
                    cwd=root,
                    capture_output=True,
                    check=True,
                    text=True,
                ).stdout.strip()
                paths_command = (
                    ["git", "diff", "--name-only", "--no-renames", "-z", "HEAD", target, "--"]
                    if checkpoint
                    else ["git", "ls-tree", "-r", "--name-only", "-z", target]
                )
                paths = subprocess.run(
                    paths_command, cwd=root, capture_output=True, check=True
                ).stdout
                changed_paths = {Path(os.fsdecode(path)) for path in paths.split(b"\0")[:-1]}
            _root_checkout_changes[common_dir] = (root, is_pending, changed_paths, branch_ref)
        try:
            yield target
        finally:
            with writer:
                del _root_checkout_changes[common_dir]

    def _affected_fetch_remotes(
        self, checkout: Path, root: Path, changed_paths: set[Path] | None
    ) -> set[str] | None:
        """Report remotes whose config the pending root update could change."""
        includes = subprocess.run(
            [
                "git",
                "config",
                "--includes",
                "--type=path",
                "--null",
                "--show-origin",
                "--get-regexp",
                r"^include(if\..*)?\.path$",
            ],
            cwd=checkout,
            capture_output=True,
        )
        if includes.returncode:
            return set() if includes.returncode == 1 and not includes.stderr else None
        affected_remotes: set[str] | None = set()
        resolved_root = root.resolve()
        roots = (Path(os.path.abspath(root)), resolved_root)
        branch_switch = changed_paths is None and checkout.resolve() == resolved_root
        changed_files = {tree / path for tree in roots for path in changed_paths or ()}

        def root_changes(path: Path) -> bool:
            # The root can replace an included file or a symlink along its path.
            candidates = (Path(os.path.abspath(path)), Path(os.path.realpath(path)))
            if changed_paths is None:
                return any(
                    candidate.is_relative_to(tree) and not candidate.is_relative_to(tree / ".git")
                    for candidate in candidates
                    for tree in roots
                )
            return any(
                candidate in changed_files or not changed_files.isdisjoint(candidate.parents)
                for candidate in candidates
            )

        records = includes.stdout.removesuffix(b"\0").split(b"\0")
        for origin, entry in zip(records[::2], records[1::2], strict=True):
            include_key, _, value = entry.partition(b"\n")
            if not origin.startswith(b"file:") or not value:
                return None
            source = checkout / os.fsdecode(origin.removeprefix(b"file:"))
            path = source.parent / os.fsdecode(value)
            if root_changes(source) or root_changes(path):
                return None
            if (
                not branch_switch
                or affected_remotes is None
                or not include_key.startswith((b"includeif.onbranch:", b"includeif.hasconfig:"))
            ):
                continue
            # Leave nested or unreadable conditional includes to Git.
            if not os.path.isfile(path):
                affected_remotes = None
                continue
            relevant = subprocess.run(
                [
                    "git",
                    "config",
                    "--file",
                    str(path),
                    "--no-includes",
                    "--name-only",
                    "--null",
                    "--get-regexp",
                    r"^(remote\.|remotes\.|url\.|fetch\.|branch\.|include(if)?\.)",
                ],
                cwd=checkout,
                capture_output=True,
            )
            if relevant.returncode not in (0, 1) or relevant.stderr:
                affected_remotes = None
                continue
            for key in relevant.stdout.split(b"\0")[:-1]:
                name, _, setting = key.removeprefix(b"remote.").rpartition(b".")
                # A remote URL can activate hasconfig includes that affect other remotes.
                if not key.startswith(b"remote.") or not name or setting == b"url":
                    affected_remotes = None
                    break
                affected_remotes.add(os.fsdecode(name))
        return affected_remotes

    def _fetch_refspecs(self, checkout: Path, remote: str) -> list[str]:
        result = subprocess.run(
            ["git", "config", "--null", "--get-all", f"remote.{remote}.fetch"],
            cwd=checkout,
            capture_output=True,
            text=True,
            errors="surrogateescape",
        )
        if result.returncode != 1:
            result.check_returncode()
        return result.stdout.removesuffix("\0").split("\0") if result.stdout else []

    def _fetch_branch_refs(
        self, checkout: Path, refspecs: list[str], source_ref: str | None, switch_ref: str | None
    ) -> set[str]:
        """Find local destinations that may be written or pruned by native fetch."""

        def capture(pattern: str, ref: str) -> str | None:
            prefix, _, suffix = pattern.partition("*")
            if (
                len(ref) >= len(prefix) + len(suffix)
                and ref.startswith(prefix)
                and ref.endswith(suffix)
            ):
                return ref.removeprefix(prefix).removesuffix(suffix)
            return None

        # Explicit fetches use configured positive mappings, but not configured negatives.
        excluded = (
            [spec[1:] for spec in refspecs if spec.startswith("^")] if source_ref is None else []
        )
        heads = "refs/heads/"
        refs: set[str] = set()
        patterns = []
        for spec in refspecs:
            source, _, destination = spec.removeprefix("+").partition(":")
            destination = self._fetch_destination(destination)
            if source_ref is not None:
                if "*" in source:
                    captured = capture(source, source_ref)
                    if captured is None:
                        continue
                    destination = destination.replace("*", captured, 1)
                elif (
                    (source or "HEAD")
                    not in (
                        source_ref,
                        source_ref.removeprefix("refs/"),
                        source_ref.removeprefix(heads),
                    )
                    # Git can apply exact object-ID mappings independently of the explicit ref.
                    and (len(source) not in (40, 64) or not re.fullmatch(r"[0-9a-fA-F]+", source))
                ):
                    continue
            prefix, wildcard, _ = destination.partition("*")
            if wildcard and (prefix.startswith(heads) or heads.startswith(prefix)):
                patterns.append((source, destination))
            elif destination.startswith(heads):
                # Git versions can still prune an excluded literal remap; keep its guard.
                refs.add(destination)
        if patterns:
            branches = subprocess.run(
                ["git", "for-each-ref", "--format=%(refname)", heads],
                cwd=checkout,
                check=True,
                capture_output=True,
                text=True,
                errors="surrogateescape",
            ).stdout.split("\n")
            # Git switch can still be creating its destination, so it may not be listed yet.
            if switch_ref is not None:
                branches.append(switch_ref)
            for source, destination in patterns:
                for ref in branches:
                    captured = capture(destination, ref) if ref else None
                    if captured is None:
                        continue
                    remote_ref = source.replace("*", captured, 1)
                    if not any(
                        capture(pattern, remote_ref) is not None
                        if "*" in pattern
                        else pattern == remote_ref
                        for pattern in excluded
                    ):
                        refs.add(ref)
        return refs

    def _repository_write_lock(self, repo_path: Path) -> _GitLock:
        """Serialize even disjoint writes rather than classify Git refspecs and tags."""
        return _git_write_lock(self.get_git_path("config", repo_path).parent.resolve())


_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def is_repository_name(value: str) -> bool:
    """Report whether ``value`` names a repository as ``owner/repo``."""

    return bool(_REPOSITORY_RE.match(value))


def is_todo_target(value: str) -> bool:
    """Accept GitHub repository names and supported Git remote URLs for todos."""
    return is_repository_name(value) or GitHelper.repository_identity(value) is not None


def verify_pr_checkout(path: str | Path, head: tuple[str, str] | None, *, git: GitHelper) -> None:
    """Require a checkout to track the PR head when one is specified."""
    if head is not None and not git.branch_tracks_repository(Path(path), *head):
        branch, repo = head
        raise RuntimeError(
            f"Cannot verify worktree {path} is on {repo}'s branch {branch}. "
            "Verify the checkout and configure its upstream to the PR head branch."
        )


def _checkout_error(error: subprocess.CalledProcessError | OSError) -> str:
    """Keep a short recovery hint for the caller; logs still use safe_error."""
    if not isinstance(error, subprocess.CalledProcessError):
        return safe_error(error)
    stderr = error.stderr or ""
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    stderr = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", stderr)
    stderr = "".join(char for char in stderr if char.isprintable() or char in "\n\t")
    failure = f"Git failed (exit {error.returncode})"
    # Xtrace can expose multiline arguments whose continuations have no trace prefix.
    if re.search(r"(?m)^[ \t]*\++[ \t]", stderr):
        return failure
    # Git can echo a multi-line filter command verbatim, including private arguments.
    stderr = re.sub(
        r"(?ms)^error: (?:(?:read from )?external filter '.*?' "
        r"(?:failed(?: \d+)?|(?:is not available|signaled that)[^\n]*)"
        r"|cannot (?:fork to run|feed the input to) external filter '.*?')$",
        "",
        stderr,
    )
    sensitive = re.compile(
        r"^(?:error|fatal): cannot (?:run|exec|fork\(\) for)\b"
        r"|\b(?:authorization\s*:|(?:password|passwd|token|credential|api[-_ ]key)\s*[:=])",
        re.IGNORECASE,
    )
    stderr = "\n".join(line for line in stderr.split("\n") if not sensitive.search(line))
    stderr = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "[redacted URL]", stderr)
    diagnostic = " ".join(stderr.split())
    if len(diagnostic) > 500:
        diagnostic = f"{diagnostic[:500]}…"
    return f"{failure}: {diagnostic}" if diagnostic else failure


def _git_write_lock(
    key: Path | tuple[Path, str], lock_type: Callable[[], _GitLock] = Lock
) -> _GitLock:
    with _repository_locks_guard:
        lock = _repository_locks.get(key)
        if lock is None:
            _repository_locks[key] = lock = lock_type()
        return lock
