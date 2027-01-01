"""Git command helpers for Workdash-owned repositories."""

import ast
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from .models import WorkItem, WorkItemType, accepted_worktree_numbers


class BinaryFileError(ValueError):
    """Raised when a file's content is binary, so no text diff is available."""

    def __init__(self, filepath: str) -> None:
        super().__init__(f"{filepath} is a binary file")


class WorktreeRemovalError(RuntimeError):
    """A named checkout could not be removed after failed setup."""

    def __init__(self, path: Path, detail: str) -> None:
        super().__init__(f"Could not roll back failed worktree setup at {path}: {detail}")
        self.path = path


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
            git("fetch", "--no-tags", remote, head_sha)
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
            configured_remote = subprocess.run(
                ["git", "config", "--get-all", f"branch.{local_branch}.remote"],
                cwd=candidate,
                capture_output=True,
                text=True,
            )
        except (OSError, ValueError):
            return False
        actual = self.repository_identity(self.remote_url(candidate, remote) or "")
        expected = self.repository_identity(repo)
        if actual and expected and actual[0] == expected[0] == "github.com":
            actual = (actual[0], actual[1].lower())
            expected = (expected[0], expected[1].lower())
        return (
            result.returncode == 0
            and upstream.returncode == 0
            and ref == f"refs/heads/{branch}"
            and merge.returncode == 0
            and merge.stdout.splitlines() == [ref]
            and configured_remote.returncode == 0
            and configured_remote.stdout.splitlines() == [remote]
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

    def clone_repository_if_missing(
        self, repo: str, target: Path, *, github_client, native: bool = False
    ) -> None:
        """Clone the base repository using the transport chosen by the caller."""
        if target.exists():
            return
        # Keep incomplete clones off the published path, even if cloning is interrupted.
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".workdash-clone-") as stage:
            staged_clone = Path(stage) / target.name
            if native:
                self.clone_repository(repo, staged_clone)
            else:
                self.clone_github_repository(repo, staged_clone, github_client=github_client)
            staged_clone.rename(target)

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

    def pull_ff_only(self, worktree: Path) -> None:
        subprocess.run(
            ["git", "pull", "--ff-only"],
            cwd=worktree,
            capture_output=True,
            text=True,
        )

    def fetch_remote(self, main_path: Path, remote: str, *, write_fetch_head: bool = True) -> None:
        command = ["git", "fetch", "--prune"]
        if not write_fetch_head:
            command.append("--no-write-fetch-head")
        try:
            subprocess.run(
                [*command, remote],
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

    def fetch_pull_request_head(
        self,
        main_path: Path,
        ref: str,
        pinned: str,
        *,
        fork_head: tuple[str, str] | None = None,
        fork_url: Callable[[str], str],
    ) -> tuple[str, str]:
        """Fetch the missing pinned head and return the source used to fetch it."""
        remote = "origin"
        if self._review_head_object(main_path, pinned) == f"{pinned} commit":
            return remote, ref
        try:
            self._fetch_review_ref(main_path, remote, ref)
        except subprocess.CalledProcessError:
            if fork_head is None:
                raise
            # Only a successful remote connection with no match permits using the fork.
            probe = subprocess.run(
                ["git", "ls-remote", "--exit-code", remote, ref],
                cwd=main_path,
                capture_output=True,
            )
            if probe.returncode != 2:
                raise
            branch, repo = fork_head
            names = subprocess.check_output(["git", "remote"], cwd=main_path, text=True)
            remote = next(
                (
                    name
                    for name in names.splitlines()
                    if (self.remote_repo(main_path, name) or "").casefold() == repo.casefold()
                ),
                None,
            ) or fork_url(repo)
            ref = f"refs/heads/{branch}"
            self._fetch_review_ref(main_path, remote, ref)
        return remote, ref

    def _fetch_review_ref(self, main_path: Path, remote: str, ref: str) -> None:
        subprocess.run(
            [
                "git",
                "fetch",
                "--no-tags",
                "--refmap=",
                "--no-write-fetch-head",
                remote,
                ref,
            ],
            cwd=main_path,
            check=True,
            capture_output=True,
            text=True,
        )

    def review_head_changed(self, main_path: Path, source: tuple[str, str], pinned: str) -> bool:
        """Confirm a change only when the pinned object is missing locally."""
        if self._review_head_object(main_path, pinned) != f"{pinned} missing":
            return False
        remote, ref = source
        advertised = subprocess.check_output(
            ["git", "ls-remote", "--exit-code", remote, ref], cwd=main_path, text=True
        )
        sha, _, name = advertised.strip().partition("\t")
        return name == ref and sha != pinned and re.fullmatch(r"[0-9a-f]{40}", sha) is not None

    def _review_head_object(self, main_path: Path, pinned: str) -> str:
        return subprocess.check_output(
            ["git", "cat-file", "--batch-check=%(objectname) %(objecttype)"],
            cwd=main_path,
            input=f"{pinned}\n",
            text=True,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        ).strip()

    def fetch_review_base(self, main_path: Path, base_ref: str) -> str:
        """Snapshot the base using the maintenance clone's Git configuration."""
        subprocess.run(
            ["git", "fetch", "--no-tags", "--refmap=", "origin", f"refs/heads/{base_ref}"],
            cwd=main_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return subprocess.check_output(
            ["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"], cwd=main_path, text=True
        ).strip()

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
        refspec = f"{ref}:refs/remotes/origin/{branch}"
        try:
            subprocess.run(
                ["git", "fetch", "origin", f"+{refspec}"],
                cwd=main_path,
                check=True,
                capture_output=True,
                text=True,
            )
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

    def resolve_origin_head(self, main_path: Path) -> str:
        command = ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]
        try:
            return subprocess.run(
                command, cwd=main_path, check=True, capture_output=True, text=True
            ).stdout.strip()
        except subprocess.CalledProcessError:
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
            default_branch = self.resolve_origin_head(main_path).partition("/")[2]
            subprocess.run(
                ["git", "switch", default_branch],
                cwd=main_path,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "merge", "--ff-only", "origin/HEAD"],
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

    def ensure_upstream_remote(self, main_path: Path, repo: str) -> None:
        upstream_url = f"https://github.com/{repo}.git"
        try:
            existing = subprocess.run(
                ["git", "remote", "get-url", "upstream"],
                cwd=main_path,
                capture_output=True,
                text=True,
            )
            command = (
                ["git", "remote", "set-url", "upstream", upstream_url]
                if existing.returncode == 0
                else ["git", "remote", "add", "upstream", upstream_url]
            )
            subprocess.run(
                command,
                cwd=main_path,
                check=True,
                capture_output=True,
                text=True,
            )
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

    def add_detached_worktree(self, main_path: Path, wt_path: Path, commit: str) -> None:
        """Add a detached checkout; its owning caller handles any setup failure."""
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(wt_path), commit],
            cwd=main_path,
            check=True,
            capture_output=True,
            text=True,
            errors="surrogateescape",
        )

    def rollback_disposable_worktrees(self, main_path: Path, attempted: Path) -> None:
        """Remove registrations owned by a fresh disposable parent after a failed add."""

        def remove(checkout: Path, *, locked: bool) -> None:
            subprocess.run(
                ["git", "worktree", "remove", *(["--force"] * (2 if locked else 1)), str(checkout)],
                cwd=main_path,
                check=True,
                capture_output=True,
                text=True,
                errors="surrogateescape",
            )

        result = subprocess.run(
            ["git", "worktree", "list", "--porcelain", "-z"],
            cwd=main_path,
            capture_output=True,
        )
        separator = b"\0"
        if result.returncode == 129:
            # Older porcelain can print embedded newlines literally. Try the known path first;
            # the hook may have relocated it, so still look for registrations under its parent.
            with suppress(subprocess.CalledProcessError):
                remove(attempted, locked=True)
            separator = b"\n"
            result = subprocess.run(
                ["git", "-c", "core.quotePath=true", "worktree", "list", "--porcelain"],
                cwd=main_path,
                capture_output=True,
            )
        if result.returncode:
            raise subprocess.CalledProcessError(
                result.returncode, result.args, stderr=os.fsdecode(result.stderr)
            )
        parent = attempted.parent.resolve()
        if separator == b"\n":
            # Raw paths can contain record separators. Anchor on the owned parent and
            # consume the path through its HEAD field before looking for the record end.
            entries = re.findall(
                rb"(?:\A|\n\n)(worktree (?:"
                + re.escape(os.fsencode(parent) + b"/")
                + rb'.*?\nHEAD [0-9a-f]{40,64}\n|"[^\n]*"\n).*?)(?=\n\n|\Z)',
                result.stdout,
                re.DOTALL,
            )
        else:
            entries = result.stdout.split(b"\0\0")
        for entry in entries:
            if separator == b"\n":
                # Legacy Git can print newlines inside the path; HEAD is the next porcelain field.
                path, marker, rest = entry.rpartition(b"\nHEAD ")
                if not marker:
                    continue
                fields = rest.split(b"\n")[1:]
            else:
                path, *fields = entry.split(separator)
            if not path.startswith(b"worktree "):
                continue
            path = path.removeprefix(b"worktree ")
            if separator == b"\n" and path.startswith(b'"'):
                path = ast.literal_eval(os.fsdecode(b"b" + path))
            checkout = Path(os.fsdecode(path))
            if not checkout.is_relative_to(parent):
                continue
            if separator == b"\n" and not Path(os.path.realpath(checkout)).is_relative_to(parent):
                continue
            # A failed hook may have locked or relocated the new checkout.
            locked = any(field == b"locked" or field.startswith(b"locked ") for field in fields)
            remove(checkout, locked=locked)

    def create_worktree(
        self,
        main_path: Path,
        wt_path: Path,
        branch: str | None,
        start_point: str,
        *,
        preserve_local_files: bool = False,
    ) -> None:
        # Rollback owns only artifacts created by this attempt at a fresh destination.
        if os.path.lexists(wt_path):
            raise RuntimeError(f"Worktree path {wt_path} is already occupied.")
        new_branch = None
        try:
            if branch is None:
                self.add_detached_worktree(main_path, wt_path, start_point)
                return
            subprocess.run(["git", "worktree", "prune"], cwd=main_path, capture_output=True)
            if self.local_branch_exists(main_path, branch):
                command = [str(wt_path), branch]
            else:
                new_branch = branch
                command = ["-b", branch, str(wt_path), start_point]
            subprocess.run(
                ["git", "worktree", "add", *command],
                cwd=main_path,
                check=True,
                capture_output=True,
                text=True,
            )
            if new_branch is not None:
                self.set_branch_upstream(main_path, new_branch)
        except BaseException as exc:
            self.rollback_worktree(
                main_path,
                wt_path,
                new_branch=new_branch,
                force=branch is None and not preserve_local_files,
            )
            if branch is not None and isinstance(exc, FileNotFoundError):
                raise RuntimeError(
                    f"Failed to create worktree for branch {branch}: "
                    "git is not installed or not on PATH."
                ) from exc
            if branch is not None and isinstance(exc, subprocess.CalledProcessError):
                stderr = (exc.stderr or "").strip()
                raise RuntimeError(
                    f"Failed to create worktree for branch {branch}: {stderr}"
                ) from exc
            raise

    def rollback_worktree(
        self, main_path: Path, wt_path: Path, *, new_branch: str | None, force: bool = False
    ) -> None:
        """Remove only the checkout and branch created by failed setup."""
        removing = not force
        try:
            if wt_path.exists():
                self.remove_worktree(main_path, wt_path, force=force)
            removing = False
            if new_branch is not None and self.local_branch_exists(main_path, new_branch):
                # Preserving post-checkout hook changes is best-effort: deleting the new
                # branch after setup fails may discard commits made by a hook.
                subprocess.run(
                    ["git", "branch", "-D", "--", new_branch],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
        except (subprocess.CalledProcessError, OSError, RuntimeError) as exc:
            detail = (
                (exc.stderr or "").strip()
                if isinstance(exc, subprocess.CalledProcessError)
                else str(exc)
            )
            if removing:
                raise WorktreeRemovalError(wt_path, detail) from exc
            raise RuntimeError(
                f"Could not roll back failed worktree setup at {wt_path}: {detail}"
            ) from exc

    def remove_worktree(self, main_path: Path, wt_path: Path, *, force: bool = False) -> None:
        """Remove a worktree only if clean, unless explicitly forced."""
        # Git's non-forced removal still deletes ignored files.
        if (
            not force
            and subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=normal", "--ignored"],
                cwd=wt_path,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        ):
            raise RuntimeError(
                f"Cannot remove worktree {wt_path}: it contains modified, untracked, "
                "or ignored files. Save and remove the local changes before retrying."
            )
        args = ["--force"] if force else []
        subprocess.run(
            ["git", "worktree", "remove", *args, str(wt_path)],
            cwd=main_path,
            check=True,
            capture_output=True,
            text=True,
        )

    def fast_forward_branch(self, worktree: Path, remote_branch: str) -> None:
        subprocess.run(
            ["git", "merge", "--ff-only", remote_branch],
            cwd=worktree,
            check=True,
            capture_output=True,
            text=True,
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

    def set_branch_upstream(self, main_path: Path, branch: str) -> None:
        """Configure the local branch to track origin/<branch> for push/pull."""
        try:
            for key, value in (("remote", "origin"), ("merge", f"refs/heads/{branch}")):
                subprocess.run(
                    ["git", "config", f"branch.{branch}.{key}", value],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Failed to configure upstream for {branch}: {exc.stderr.strip()}"
            ) from exc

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


_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def is_repository_name(value: str) -> bool:
    """Report whether ``value`` names a repository as ``owner/repo``."""

    return bool(_REPOSITORY_RE.match(value))


def is_todo_target(value: str) -> bool:
    """Accept GitHub repository names and supported Git remote URLs for todos."""
    return is_repository_name(value) or GitHelper.repository_identity(value) is not None
