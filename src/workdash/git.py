"""Git command helpers for Workdash-owned repositories."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from .models import WorkItem, WorkItemType, accepted_worktree_numbers

_CLONE_TIMEOUT_SECONDS = 120
_PUBLIC_FORGES = {"github.com", "gitlab.com", "codeberg.org"}
_SSH_TRANSPORTS = {"ssh", "scp"}


class BinaryFileError(ValueError):
    """Raised when a file's content is binary, so no text diff is available."""

    def __init__(self, filepath: str) -> None:
        super().__init__(f"{filepath} is a binary file")


@dataclass(frozen=True)
class RepositoryTarget:
    """Repository coordinates, with exact remote identity and local checkout compatibility."""

    reference: str
    host: str
    path: str
    remote_identity: str
    checkout_host: str
    transport: str
    shorthand: bool
    has_embedded_credentials: bool
    login: str | None
    todo_path: str

    @property
    def clone_reference(self) -> str:
        return f"{self.host}/{self.path}" if self.shorthand else self.reference

    @property
    def repository_url(self) -> str:
        return f"https://{self.clone_reference}" if self.shorthand else self.reference

    def _matches_named_todo(self, target: RepositoryTarget) -> bool:
        """Keep existing Todo work across standard origin edits, not fresh clones."""
        if self.remote_identity == target.remote_identity:
            return True
        if self.host != target.host or self.todo_path != target.todo_path:
            return False
        transports = {self.transport, target.transport}
        if transports == {"https"}:
            return urlsplit(self.reference).path == urlsplit(target.reference).path
        if "https" not in transports or not transports & _SSH_TRANSPORTS:
            return False
        # An HTTPS username authenticates the request; an SSH login can select a namespace.
        ssh = target if self.transport == "https" else self
        return ssh.login == "git"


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
            checkout = directory or candidate
            if not self.is_worktree_root(checkout):
                return False
            target = self.resolve_repository(item.todo_target)
            origin = self.resolve_repository(self.remote_url(checkout, "origin") or "")
            if target is None or origin is None or not origin._matches_named_todo(target):
                return False
            name = self.worktree_name(item.todo_target, item.number, todo=True)
            if target.checkout_host == "github.com":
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
        if item.item_type == WorkItemType.PR and ((directory or candidate) / ".git").is_file():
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
        target = self.resolve_repository(remote_url or "")
        if target is None or target.checkout_host != "github.com":
            return None
        return target.path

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
        return (
            result.returncode == 0
            and upstream.returncode == 0
            and ref == f"refs/heads/{branch}"
            and merge.returncode == 0
            and merge.stdout.splitlines() == [ref]
            and configured_remote.returncode == 0
            and configured_remote.stdout.splitlines() == [remote]
            and self._remote_has_identity(candidate, remote, repo)
        )

    def repository_matches(self, candidate: Path, target: str | RepositoryTarget) -> bool:
        """Check origin's exact identity, including transport and login on unknown hosts."""
        return self.is_worktree_root(candidate) and self._remote_has_identity(
            candidate, "origin", target
        )

    @classmethod
    def resolve_repository(cls, target: str) -> RepositoryTarget | None:
        """Resolve repository coordinates and exact remote identity."""
        if _REPOSITORY_RE.fullmatch(target):
            return RepositoryTarget(
                target,
                "github.com",
                target,
                f"github.com/{target.lower()}",
                checkout_host="github.com",
                transport="github",
                shorthand=True,
                has_embedded_credentials=False,
                login=None,
                todo_path=target.lower(),
            )
        if not target or any(char.isspace() for char in target):
            return None
        if "://" not in target:
            match = re.fullmatch(r"([^/@:]+)@([^/:]+):(.+)", target)
            if match is None:
                return None
            login, host, server_path = match.groups()
            transport = "scp"
            has_embedded_credentials = False
        else:
            try:
                url = urlsplit(target)
                if url.scheme not in {"https", "ssh", "git"} or not url.hostname:
                    return None
                if url.query or url.fragment:
                    return None
                host, server_path = url.netloc.rsplit("@", 1)[-1], url.path
                transport, login = url.scheme, url.username
                has_embedded_credentials = login is not None and (
                    transport != "ssh" or url.password is not None
                )
            except ValueError:
                return None
        host = host.lower()
        todo_path = server_path if transport == "scp" else server_path.removeprefix("/")
        todo_path = todo_path.rstrip("/").removesuffix(".git")
        path = todo_path if transport == "scp" else todo_path.lstrip("/")
        parts = path.split("/")
        if len(parts) < 2 or any(part in {"", ".", ".."} for part in parts):
            return None
        checkout_host = host
        if (
            host == "ssh.github.com:443"
            and transport == "ssh"
            and login == "git"
            and not has_embedded_credentials
            and _REPOSITORY_RE.fullmatch(todo_path)
        ):
            checkout_host = "github.com"
        if checkout_host in _PUBLIC_FORGES:
            identity = f"{checkout_host}/{path.lower() if checkout_host == 'github.com' else path}"
        elif transport == "scp":
            identity = f"{login}@{host}:{server_path}"
        else:
            # Other servers may serve distinct repositories by login, transport, or literal path.
            authority = f"{login}@{host}" if login is not None else host
            identity = f"{transport}://{authority}{server_path}"
        return RepositoryTarget(
            target,
            host,
            path,
            identity,
            checkout_host=checkout_host,
            transport=transport,
            shorthand=False,
            has_embedded_credentials=has_embedded_credentials,
            login=login,
            todo_path=todo_path.lower() if host == "github.com" else todo_path,
        )

    @classmethod
    def repository_identity(cls, target: str) -> tuple[str, str] | None:
        """Normalize supported remote syntaxes without conflating hosts or nested paths."""
        resolved = cls.resolve_repository(target)
        return (resolved.host, resolved.path) if resolved is not None else None

    def clone_github_repository(self, repo: str, target: Path, *, github_client) -> None:
        github_client.clone_repository(repo, target)

    def clone_repository(
        self,
        url: str,
        destination: Path,
        *,
        unattended: Event | None = None,
        config: str | None = None,
        branch: str | None = None,
    ) -> None:
        """Clone a URL target with Git rather than a hosting-service CLI."""
        command = ["git", "clone"]
        if config is not None:
            command.extend(["--config", config])
        if branch is not None:
            command.extend(["--branch", branch])
        try:
            run_repository_clone(
                [*command, url, str(destination)],
                repository=url,
                unattended=unattended,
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

    def fetch_remote(self, main_path: Path, remote: str) -> None:
        try:
            subprocess.run(
                ["git", "fetch", "--prune", remote],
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

    def resolve_origin_head(self, main_path: Path, *, refresh: bool = True) -> str:
        """Resolve origin/HEAD, returning an empty string if missing and refresh is disabled."""
        command = ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]
        try:
            return subprocess.run(
                command, cwd=main_path, check=True, capture_output=True, text=True
            ).stdout.strip()
        except subprocess.CalledProcessError:
            if not refresh:
                return ""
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
        """Switch the root clone to its default branch and fast-forward it."""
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

    def create_worktree(
        self, main_path: Path, wt_path: Path, branch: str, start_point: str
    ) -> None:
        try:
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=main_path,
                capture_output=True,
            )
            if self.local_branch_exists(main_path, branch):
                subprocess.run(
                    ["git", "worktree", "add", str(wt_path), branch],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            else:
                subprocess.run(
                    ["git", "worktree", "add", "-b", branch, str(wt_path), start_point],
                    cwd=main_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                self.set_branch_upstream(main_path, branch)
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Failed to create worktree for branch {branch}: "
                "git is not installed or not on PATH."
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise RuntimeError(f"Failed to create worktree for branch {branch}: {stderr}") from exc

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
        subprocess.run(
            ["git", "config", f"branch.{branch}.remote", "origin"],
            cwd=main_path,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", f"branch.{branch}.merge", f"refs/heads/{branch}"],
            cwd=main_path,
            capture_output=True,
        )

    def find_worktree_for_branch(self, main_path: Path, branch: str) -> Path | None:
        """Find a worktree on the branch, excluding the shared checkout itself."""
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
                    if wt.is_dir() and wt.resolve() != main_path.resolve():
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

    def _remote_has_identity(
        self, candidate: Path, remote: str, target: str | RepositoryTarget
    ) -> bool:
        origin = self.resolve_repository(self.remote_url(candidate, remote) or "")
        expected = self.resolve_repository(target) if isinstance(target, str) else target
        return (
            origin is not None
            and expected is not None
            and origin.remote_identity == expected.remote_identity
        )


_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def is_repository_name(value: str) -> bool:
    """Report whether ``value`` names a repository as ``owner/repo``."""

    return bool(_REPOSITORY_RE.match(value))


def is_todo_target(value: str) -> bool:
    """Accept GitHub repository names and supported Git remote URLs for todos."""
    return is_repository_name(value) or GitHelper.repository_identity(value) is not None


def run_repository_clone(
    command: list[str],
    *,
    repository: str,
    unattended: Event | None = None,
) -> None:
    """Run an ordinary clone, or an unattended clone with a dashboard stop signal."""
    if unattended is None:
        subprocess.run(command, check=True, capture_output=True, text=True)
        return
    if unattended.is_set():
        raise RuntimeError("The Workdash server is stopping.")

    env = {
        **os.environ,
        "GH_PROMPT_DISABLED": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "SSH_ASKPASS_REQUIRE": "never",
        "GCM_INTERACTIVE": "false",
    }
    env.pop("SSH_ASKPASS", None)
    with subprocess.Popen(
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        deadline = time.monotonic() + _CLONE_TIMEOUT_SECONDS
        try:
            while not unattended.is_set():
                try:
                    _, stderr = process.communicate(timeout=min(0.1, deadline - time.monotonic()))
                    break
                except subprocess.TimeoutExpired as error:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(
                            f"Timed out cloning {repository} on the dashboard."
                        ) from error
            else:
                raise RuntimeError("The Workdash server is stopping.")
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command, stderr=stderr)
