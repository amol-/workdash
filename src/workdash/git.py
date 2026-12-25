"""Git command helpers for Workdash-owned repositories."""

import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from threading import Condition, Lock
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from .log_diagnostics import safe_error
from .models import WorkItem, WorkItemType, accepted_worktree_numbers

_repository_locks_guard = Lock()
_repository_locks: WeakValueDictionary[Path | tuple[Path, str], Lock] = WeakValueDictionary()
_tracking_refs_changed = Condition()
_tracking_refs_in_use: dict[Path, set[str | None]] = {}


class BinaryFileError(ValueError):
    """Raised when a file's content is binary, so no text diff is available."""

    def __init__(self, filepath: str) -> None:
        super().__init__(f"{filepath} is a binary file")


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
        return result.stdout.strip().removeprefix("refs/heads/")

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
        branch = head.stdout.strip().removeprefix("refs/heads/")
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
        self, worktree: str | Path, head_sha: str, *, published_repo: str | None = None
    ) -> bool:
        """Whether a worktree has local changes or differs from the PR head.

        That includes a file the agent created but never added. Only the worktree's
        ``.workdash`` artifact directory is left out.

        :param str head_sha: The head commit GitHub reports for the worktree's pull request.
        :param str published_repo: If supplied, count ancestors of the PR head as published,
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
        if published_repo is None:
            return True
        if git("cat-file", "-e", f"{head_sha}^{{commit}}", allow_failure=True).returncode:
            remote = "origin"
            if (self.remote_repo(Path(worktree), remote) or "").lower() != published_repo.lower():
                remote = f"https://github.com/{published_repo}.git"
            git(
                "fetch",
                "--no-write-fetch-head",
                "--no-tags",
                "--no-prune",
                "--no-prune-tags",
                "--refmap=",
                remote,
                head_sha,
            )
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
        self, candidate: Path, item: WorkItem, *, directory: Path | None = None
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
        if origin_repo.lower() == item.repo.lower():
            return candidate.name.lower() in accepted_names
        if item.item_type == WorkItemType.PR:
            upstream_repo = self.remote_repo(directory or candidate, "upstream")
            if upstream_repo is None or upstream_repo.lower() != item.repo.lower():
                return False
            return candidate.name.lower() in accepted_names
        return False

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
            remote, ref = result.stdout.strip().split("\t")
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

    def clone_github_repository(self, repo: str, target: Path, *, github_client) -> None:
        github_client.clone_repository(repo, target)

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

    def checkout_refresh_lock(self, worktree: Path) -> Lock:
        """Exclude refresh and keep FETCH_HEAD stable throughout a checkout operation."""
        return _git_write_lock((worktree.resolve(), "FETCH_HEAD"))

    def pull_ff_only(self, worktree: Path, *, expected_head: tuple[str, str] | None = None) -> None:
        """Fast-forward, treating the pull as best-effort when verifying a PR head."""
        pull_errors = (
            suppress(subprocess.CalledProcessError, OSError)
            if expected_head is not None
            else nullcontext()
        )
        with self.checkout_refresh_lock(worktree):
            branch, remote = self._tracking_branch_and_remote(worktree)
            upstream = (
                self._upstream_remote_lock(worktree) if remote == "upstream" else nullcontext()
            )
            with pull_errors:
                with upstream:
                    verify_pr_checkout(worktree, expected_head, git=self)
                    fetched = self._fetch_for_pull(worktree, branch, remote)
                if fetched.returncode != 0:
                    logging.getLogger(__name__).warning(
                        "Could not fetch updates for %s (git exit %s). Checkout left unchanged. "
                        "Check remote access and fetch configuration.",
                        worktree,
                        fetched.returncode,
                    )
                else:
                    merge_heads = [
                        fields[0].decode("ascii")
                        for line in self.get_git_path("FETCH_HEAD", worktree)
                        .read_bytes()
                        .splitlines()
                        if len(fields := line.split(b"\t", 2)) == 3 and not fields[1]
                    ]
                    if len(merge_heads) == 1:
                        # Let pull honor Git's checkout settings without fetching shared refs again.
                        subprocess.run(
                            [
                                "git",
                                "-c",
                                "fetch.pruneTags=false",
                                "pull",
                                "--ff-only",
                                "--no-tags",
                                "--no-prune",
                                "--refmap=",
                                "--",
                                ".",
                                merge_heads[0],
                            ],
                            cwd=worktree,
                            capture_output=True,
                            text=True,
                        )
            if expected_head is not None:
                # Another checkout may have retargeted upstream during the local pull.
                with upstream:
                    verify_pr_checkout(worktree, expected_head, git=self)

    def refresh_pr_head(self, worktree: Path, head: tuple[str, str]) -> None:
        """Best-effort fast-forward only after verifying the PR's tracking branch."""
        self.pull_ff_only(worktree, expected_head=head)

    def fetch_remote(self, main_path: Path, remote: str) -> None:
        """Refresh tracking refs without reserving the checkout."""
        try:
            with self._shared_fetch_locks(main_path, remote):
                subprocess.run(
                    ["git", "fetch", "--prune", "--no-write-fetch-head", remote],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Failed to fetch {remote}: git is not installed or not on PATH."
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise RuntimeError(
                f"Failed to fetch {remote}: {stderr or f'exit code {exc.returncode}'}"
            ) from exc

    def fetch_origin_branch(
        self, main_path: Path, branch: str, *, missing_ok: bool = False
    ) -> bool:
        ref = f"refs/heads/{branch}"
        result = subprocess.run(
            ["git", "ls-remote", "--exit-code", "--heads", "origin", ref],
            cwd=main_path,
            capture_output=True,
            text=True,
        )
        if result.returncode == 2 and missing_ok:
            return False
        if result.returncode:
            raise RuntimeError(
                f"Failed to find origin/{branch}: {result.stderr.strip() or 'branch not found'}"
            )
        refspec = f"+{ref}:refs/remotes/origin/{branch}"
        try:
            # Callers use the tracking ref or a known SHA, so checkout-local work needn't wait.
            with self._shared_fetch_locks(main_path, "origin"):
                subprocess.run(
                    ["git", "fetch", "--no-write-fetch-head", "origin", refspec],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            with self._repository_write_lock(main_path):
                fetch_specs = subprocess.run(
                    ["git", "config", "--get-all", "remote.origin.fetch"],
                    cwd=main_path,
                    capture_output=True,
                    text=True,
                ).stdout.splitlines()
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

    def fetch_pull_request_head(
        self, checkout: Path, base_repo: str, head: tuple[str, str]
    ) -> None:
        """Fetch the PR branch, honoring any configured remote for its fork."""
        branch, repo = head
        if repo.lower() == base_repo.lower():
            self.fetch_origin_branch(checkout, branch)
            return
        remotes = subprocess.run(
            ["git", "remote"], cwd=checkout, check=True, capture_output=True, text=True
        ).stdout.splitlines()

        def fetch(remote: str) -> None:
            with self._shared_fetch_locks(checkout, remote):
                subprocess.run(
                    ["git", "fetch", "--no-write-fetch-head", remote, f"refs/heads/{branch}"],
                    cwd=checkout,
                    check=True,
                    capture_output=True,
                    text=True,
                )

        for remote in remotes:
            if (self.remote_repo(checkout, remote) or "").lower() != repo.lower():
                continue
            if remote != "upstream":
                fetch(remote)
                return
            with self._upstream_remote_lock(checkout):
                if (self.remote_repo(checkout, remote) or "").lower() == repo.lower():
                    fetch(remote)
                    return
        fetch(f"https://github.com/{repo}.git")

    def refresh_origin_head(self, main_path: Path, *, configure_fetch: bool = True) -> None:
        """Fetch the current default branch and update origin/HEAD."""
        remote_head = subprocess.run(
            ["git", "ls-remote", "--symref", "origin", "HEAD"],
            cwd=main_path,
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
            with self._repository_write_lock(main_path):
                fetch_specs = subprocess.run(
                    ["git", "config", "--get-all", "remote.origin.fetch"],
                    cwd=main_path,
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
                        cwd=main_path,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
        with self._shared_fetch_locks(main_path, "origin"):
            subprocess.run(
                ["git", "fetch", "--no-write-fetch-head", "origin", fetch_spec],
                cwd=main_path,
                check=True,
                capture_output=True,
                text=True,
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
            git_dir = self.get_git_path("config", main_path).parent.resolve()
            with _lock_tracking_refs(git_dir, "origin"):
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
        try:
            upstream = self.resolve_origin_head(main_path)
            default_branch = upstream.partition("/")[2]
            local_ref = f"refs/heads/{default_branch}"
            # The root clone can itself be the checkout of a PR on the default branch.
            with self.checkout_refresh_lock(main_path):
                branch = subprocess.run(
                    ["git", "symbolic-ref", "--quiet", "HEAD"],
                    cwd=main_path,
                    capture_output=True,
                    text=True,
                )
                if branch.returncode == 0 and branch.stdout.strip() == local_ref:
                    shas = subprocess.run(
                        [
                            "git",
                            "show-ref",
                            "--hash",
                            "--verify",
                            local_ref,
                            f"refs/remotes/{upstream}",
                        ],
                        cwd=main_path,
                        capture_output=True,
                        text=True,
                    )
                    commits = shas.stdout.splitlines()
                    if shas.returncode == 0 and len(commits) == 2 and commits[0] == commits[1]:
                        return
                subprocess.run(
                    ["git", "switch", default_branch],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                subprocess.run(
                    ["git", "merge", "--ff-only", upstream],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "Failed to fast-forward the default branch: git is not installed or not on PATH."
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise RuntimeError(
                "Failed to fast-forward the default branch: "
                f"{stderr or f'exit code {exc.returncode}'}"
            ) from exc

    def fetch_upstream(self, main_path: Path, repo: str) -> None:
        """Point the shared upstream at the requested base and fetch before it can change."""
        with self.prepared_upstream(main_path, repo):
            pass

    @contextmanager
    def prepared_upstream(self, main_path: Path, repo: str) -> Iterator[None]:
        """Fetch the PR base and keep the shared upstream pointing there through setup."""
        upstream_url = f"https://github.com/{repo}.git"
        with self._upstream_remote_lock(main_path):
            try:
                with self._repository_write_lock(main_path):
                    existing = subprocess.run(
                        ["git", "remote", "get-url", "upstream"],
                        cwd=main_path,
                        capture_output=True,
                        text=True,
                    )
                    action = "set-url" if existing.returncode == 0 else "add"
                    subprocess.run(
                        ["git", "remote", action, "upstream", upstream_url],
                        cwd=main_path,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                self.fetch_remote(main_path, "upstream")
            except FileNotFoundError as exc:
                raise RuntimeError(
                    "Failed to configure upstream: git is not installed or not on PATH."
                ) from exc
            except subprocess.CalledProcessError as exc:
                stderr = (exc.stderr or "").strip()
                raise RuntimeError(
                    f"Failed to configure upstream for {repo}: "
                    f"{stderr or f'exit code {exc.returncode}'}"
                ) from exc
            yield

    def fetch_configured_upstream(self, checkout: Path, repo: str) -> None:
        """Refresh an existing upstream only if it still points at the PR base."""
        with self._upstream_remote_lock(checkout):
            if (self.remote_repo(checkout, "upstream") or "").lower() == repo.lower():
                self.fetch_remote(checkout, "upstream")

    def create_worktree(
        self,
        main_path: Path,
        wt_path: Path,
        branch: str,
        start_ref: str | None,
        *,
        pr_head_repo: str | None = None,
        pull_existing: bool = False,
    ) -> None:
        """Prepare a worktree at an unused path and roll back creation if setup fails.

        Use an existing branch when start_ref is None, otherwise create it from start_ref.
        For PR heads, require tracking from the specified repository; other callers may
        request a best-effort pull when reusing a branch.
        """
        created_branch = None
        try:
            try:
                if start_ref is not None:
                    # Branch creation can write shared tracking config; checkout need not wait on it.
                    with self._repository_write_lock(main_path):
                        existed = self.local_branch_exists(main_path, branch)
                        try:
                            subprocess.run(
                                ["git", "branch", branch, start_ref],
                                cwd=main_path,
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                        except subprocess.CalledProcessError:
                            # Git can write the ref before it fails to configure tracking.
                            if not existed and self.local_branch_exists(main_path, branch):
                                created_branch = branch
                            raise
                        else:
                            created_branch = branch
                subprocess.run(
                    ["git", "worktree", "add", str(wt_path), branch],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                if created_branch is not None:
                    self._set_branch_upstream(main_path, wt_path, created_branch)
            except FileNotFoundError as exc:
                raise RuntimeError(
                    f"Failed to create worktree for branch {branch}: "
                    "git is not installed or not on PATH."
                ) from exc
            except subprocess.CalledProcessError as exc:
                stderr = (exc.stderr or "").strip()
                raise RuntimeError(
                    f"Failed to create worktree for branch {branch}: {stderr}"
                ) from exc
            if pr_head_repo is not None:
                if start_ref is None:
                    self._set_branch_upstream(main_path, wt_path, branch)
                    try:
                        subprocess.run(
                            ["git", "merge", "--ff-only", f"origin/{branch}"],
                            cwd=wt_path,
                            check=True,
                            capture_output=True,
                            text=True,
                        )
                    except (subprocess.CalledProcessError, OSError) as exc:
                        raise RuntimeError(
                            f"Failed to update {branch} from origin/{branch} in {wt_path}; "
                            "reconcile the local branch with the pull request head before retrying."
                        ) from exc
                verify_pr_checkout(wt_path, (branch, pr_head_repo), git=self)
            elif start_ref is None and pull_existing:
                with suppress(subprocess.CalledProcessError, OSError):
                    self.pull_ff_only(wt_path)
        except BaseException:
            self._discard_worktree_creation(main_path, wt_path, created_branch)
            raise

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
                subprocess.run(
                    ["git", "worktree", "add", "--detach", str(path), ref],
                    cwd=repo_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                added = True
                yield path
            finally:
                try:
                    if added:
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

    def _set_branch_upstream(self, main_path: Path, wt_path: Path, branch: str) -> None:
        """Configure the local branch to track origin/<branch> for push/pull."""
        try:
            with self._repository_write_lock(main_path):
                for key, value in (("remote", "origin"), ("merge", f"refs/heads/{branch}")):
                    subprocess.run(
                        ["git", "config", f"branch.{branch}.{key}", value],
                        cwd=main_path,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip() or f"exit code {exc.returncode}"
            raise RuntimeError(
                f"Failed to configure tracking for {branch} in {wt_path}: {detail}"
            ) from exc

    def _remove_worktree(self, repo_path: Path, path: Path) -> None:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(path)],
            cwd=repo_path,
            check=True,
            capture_output=True,
            text=True,
        )

    def _discard_worktree_creation(
        self, repo_path: Path, path: Path, new_branch: str | None = None
    ) -> None:
        """Discard the directory and branch owned by an unsuccessful add."""
        if path.exists():
            try:
                self._remove_worktree(repo_path, path)
            except subprocess.CalledProcessError as error:
                registered = subprocess.run(
                    ["git", "worktree", "list", "--porcelain", "-z"],
                    cwd=repo_path,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.split("\0")
                if f"worktree {path.resolve()}" in registered:
                    raise RuntimeError(f"Could not discard incomplete worktree {path}.") from error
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

    def _fetch_for_pull(
        self, worktree: Path, branch: str, remote: str
    ) -> subprocess.CompletedProcess[str]:
        """Fetch merge candidates without updating checked-out branches."""
        refspecs = (
            subprocess.run(
                ["git", "config", "--get-all", f"remote.{remote}.fetch"],
                cwd=worktree,
                capture_output=True,
                text=True,
            )
            .stdout.strip()
            .splitlines()
        )
        command = ["git", "fetch"]
        branch_ref = f"refs/heads/{branch}"
        identity_map = f"{branch_ref}:{branch_ref}"
        if (
            branch
            and (identity_map in refspecs or f"+{identity_map}" in refspecs)
            and not any(spec.startswith("^") for spec in refspecs)
        ):
            merge_refs = subprocess.run(
                ["git", "config", "--get-all", f"branch.{branch}.merge"],
                cwd=worktree,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            if set(merge_refs) == {branch_ref}:
                # Fetch the upstream without moving local branches before the fast-forward check.
                refspecs = [
                    spec
                    for spec in refspecs
                    if (dest := spec.partition(":")[2]).startswith(("refs/", "tags/", "remotes/"))
                    and not dest.startswith("refs/heads/")
                ]
                command.extend(f"--refmap={spec}" for spec in (refspecs or [""]))
                command.extend(("--", remote, branch_ref))
        with self._shared_fetch_locks(worktree, remote, refspecs=refspecs):
            return subprocess.run(command, cwd=worktree, capture_output=True, text=True)

    def _tracking_branch_and_remote(self, worktree: Path) -> tuple[str, str]:
        branch = (
            subprocess.run(
                ["git", "symbolic-ref", "--quiet", "HEAD"],
                cwd=worktree,
                capture_output=True,
                text=True,
            )
            .stdout.strip()
            .removeprefix("refs/heads/")
        )
        remote = (
            subprocess.run(
                ["git", "config", "--get", f"branch.{branch}.remote"],
                cwd=worktree,
                capture_output=True,
                text=True,
            ).stdout.strip()
            if branch
            else ""
        )
        return branch, remote or "origin"

    @contextmanager
    def _shared_fetch_locks(
        self, checkout: Path, remote: str, *, refspecs: list[str] | None = None
    ) -> Iterator[None]:
        """Coordinate writes to shared refs and tags during a fetch."""

        def config(*args: str) -> str:
            return subprocess.run(
                ["git", "config", *args], cwd=checkout, capture_output=True, text=True
            ).stdout.strip()

        git_dir = self.get_git_path("config", checkout).parent.resolve()
        if refspecs is None:
            refspecs = config("--get-all", f"remote.{remote}.fetch").splitlines()
        destinations = [spec.partition(":")[2] for spec in refspecs]
        namespaces = {
            match[1] if (match := re.fullmatch(r"refs/remotes/([^/*]+)/.+", dest)) else None
            for dest in destinations
            if dest and not dest.startswith("refs/tags/")
        }
        if remote == "origin" and namespaces:
            # Workdash also writes explicit origin refs and can add their mapping.
            namespaces.add("origin")
        namespace = next(iter(namespaces)) if len(namespaces) == 1 else None
        with _lock_tracking_refs(git_dir, namespace):
            writes_tags = config("--get", f"remote.{remote}.tagOpt") != "--no-tags"
            if not writes_tags:
                prune_tags = config("--type=bool", "--get", f"remote.{remote}.pruneTags")
                if not prune_tags:
                    prune_tags = config("--type=bool", "--get", "fetch.pruneTags")
                writes_tags = prune_tags == "true" or any(
                    dest.startswith("refs/tags/") for dest in destinations
                )
            tag_lock = _git_write_lock((git_dir, "tags")) if writes_tags else nullcontext()
            with tag_lock:
                yield

    def _repository_write_lock(self, repo_path: Path) -> Lock:
        """Protect shared writes to the same repository's admin directory."""
        return _git_write_lock(self.get_git_path("config", repo_path).parent.resolve())

    def _upstream_remote_lock(self, repo_path: Path) -> Lock:
        """Keep the shared upstream URL stable across verification and fetch."""
        git_dir = self.get_git_path("config", repo_path).parent.resolve()
        return _git_write_lock((git_dir, "upstream-url"))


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


@contextmanager
def _lock_tracking_refs(git_dir: Path, namespace: str | None) -> Iterator[None]:
    """Reserve one tracking namespace, or exclude all tracking writers if ambiguous."""

    def available() -> bool:
        active = _tracking_refs_in_use.get(git_dir)
        return not active or (
            namespace is not None and None not in active and namespace not in active
        )

    with _tracking_refs_changed:
        _tracking_refs_changed.wait_for(available)
        _tracking_refs_in_use.setdefault(git_dir, set()).add(namespace)
    try:
        yield
    finally:
        with _tracking_refs_changed:
            active = _tracking_refs_in_use[git_dir]
            active.remove(namespace)
            if not active:
                del _tracking_refs_in_use[git_dir]
            _tracking_refs_changed.notify_all()


def _git_write_lock(key: Path | tuple[Path, str]) -> Lock:
    with _repository_locks_guard:
        lock = _repository_locks.get(key)
        if lock is None:
            _repository_locks[key] = lock = Lock()
        return lock
