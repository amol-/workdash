"""Git command helpers for Workdash-owned repositories."""

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from ._queue_budget import (
    remaining_queue_time,
    run_queue_process,
    run_queue_read,
)
from .models import WorkItem, WorkItemType, accepted_worktree_numbers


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
        result = run_queue_process(
            ["git", "rev-parse", "--symbolic-full-name", "HEAD"],
            cwd=repo_path,
            check=False,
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
            queued_status = args[0] == "status" and remaining_queue_time() is not None
            command = ["git"]
            if queued_status:
                command.append("--no-optional-locks")
            command.extend(["-C", str(worktree), *args])
            result = run_queue_process(command)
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
            result = run_queue_process(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=candidate,
                check=False,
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
            result = run_queue_process(
                ["git", "config", "--local", "--get", f"remote.{remote_name}.url"],
                cwd=candidate,
                check=False,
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
            result = run_queue_process(
                [
                    "git",
                    "for-each-ref",
                    "--format=%(upstream:remotename)%09%(upstream:remoteref)",
                    f"refs/heads/{local_branch}",
                ],
                cwd=candidate,
                check=False,
            )
            remote, ref = result.stdout.strip().split("\t")
            upstream = run_queue_process(
                ["git", "rev-parse", "--verify", "@{upstream}"],
                cwd=candidate,
                check=False,
            )
            merge = run_queue_process(
                ["git", "config", "--get-all", f"branch.{local_branch}.merge"],
                cwd=candidate,
                check=False,
            )
            configured_remote = run_queue_process(
                ["git", "config", "--get-all", f"branch.{local_branch}.remote"],
                cwd=candidate,
                check=False,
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

    def clone_github_repository(self, repo: str, target: Path, *, github_client) -> None:
        github_client.clone_repository(repo, target)

    def clone_repository(self, url: str, destination: Path) -> None:
        """Clone a URL target with Git rather than a hosting-service CLI."""
        try:
            run_queue_process(
                ["git", "clone", url, str(destination)],
                check=True,
            )
        except FileNotFoundError as error:
            raise RuntimeError(
                f"Failed to clone {url}: git is not installed or not on PATH."
            ) from error
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                f"Failed to clone {url}: {(error.stderr or '').strip() or f'exit code {error.returncode}'}"
            ) from error

    def refresh_worktree(self, worktree: Path) -> None:
        """Refresh from the branch's remote without touching the checkout while queued."""
        command = (
            ["git", "fetch"] if remaining_queue_time() is not None else ["git", "pull", "--ff-only"]
        )
        run_queue_process(command, cwd=worktree)

    def fetch_remote(self, main_path: Path, remote: str) -> None:
        try:
            run_queue_process(
                ["git", "fetch", "--prune", remote],
                cwd=main_path,
                check=True,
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
        result = run_queue_process(
            ["git", "ls-remote", "--exit-code", "--heads", "origin", ref],
            cwd=main_path,
        )
        if result.returncode == 2 and missing_ok:
            return False
        if result.returncode:
            raise RuntimeError(
                f"Failed to find origin/{branch}: {result.stderr.strip() or 'branch not found'}"
            )
        refspec = f"{ref}:refs/remotes/origin/{branch}"
        try:
            run_queue_process(
                ["git", "fetch", "origin", f"+{refspec}"],
                cwd=main_path,
                check=True,
            )
            fetch_specs = run_queue_process(
                ["git", "config", "--get-all", "remote.origin.fetch"],
                cwd=main_path,
                check=False,
            ).stdout.splitlines()
            issue_spec = "+refs/heads/issue-*:refs/remotes/origin/issue-*"
            if (
                issue_spec not in fetch_specs
                and "+refs/heads/*:refs/remotes/origin/*" not in fetch_specs
            ):
                run_queue_process(
                    ["git", "config", "--add", "remote.origin.fetch", issue_spec],
                    cwd=main_path,
                    check=True,
                )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Failed to fetch origin/{branch}: {(exc.stderr or '').strip()}"
            ) from exc
        return True

    def resolve_origin_head(self, main_path: Path) -> str:
        command = ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]
        try:
            return run_queue_process(command, cwd=main_path, check=True).stdout.strip()
        except subprocess.CalledProcessError:
            run_queue_process(
                ["git", "remote", "set-head", "origin", "--auto"],
                cwd=main_path,
                check=True,
            )
            return run_queue_process(command, cwd=main_path, check=True).stdout.strip()

    def fast_forward_default_branch(self, main_path: Path) -> None:
        """Switch the root clone to its default branch and fast-forward it.

        Item branches live in dedicated worktrees. A queued checkout can skip
        this refresh because it uses fetched refs and the root may be in use.
        """
        try:
            if remaining_queue_time() is not None:
                return
            default_branch = self.resolve_origin_head(main_path).partition("/")[2]
            run_queue_process(["git", "switch", default_branch], cwd=main_path, check=True)
            self.fast_forward_branch(main_path, "origin/HEAD")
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
            existing = run_queue_process(
                ["git", "remote", "get-url", "upstream"],
                cwd=main_path,
                check=False,
            )
            command = (
                ["git", "remote", "set-url", "upstream", upstream_url]
                if existing.returncode == 0
                else ["git", "remote", "add", "upstream", upstream_url]
            )
            run_queue_process(
                command,
                cwd=main_path,
                check=True,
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
        self,
        main_path: Path,
        wt_path: Path,
        branch: str,
        start_point: str,
        *,
        track_existing: bool = False,
    ) -> None:
        """Check out a branch, tracking origin/<branch> if new or requested."""
        try:
            run_queue_process(["git", "worktree", "prune"], cwd=main_path)
            existing = self.local_branch_exists(main_path, branch)
            track_origin = not existing or track_existing
            track_before_checkout = track_origin and remaining_queue_time() is not None
            command = ["git", "worktree", "add"]
            if track_before_checkout:
                # Leave a reusable worktree even if a checkout hook runs past cutoff.
                if not existing and start_point == f"origin/{branch}":
                    command.append("--track")
                else:
                    self._set_branch_upstream(main_path, branch)
                    if not existing:
                        command.append("--no-track")
            if existing:
                command.extend([str(wt_path), branch])
            else:
                command.extend(["-b", branch, str(wt_path), start_point])
            run_queue_process(command, cwd=main_path, check=True)
            if track_origin and not track_before_checkout:
                self._set_branch_upstream(main_path, branch)
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Failed to create worktree for branch {branch}: "
                "git is not installed or not on PATH."
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise RuntimeError(f"Failed to create worktree for branch {branch}: {stderr}") from exc

    def fast_forward_branch(self, worktree: Path, remote_branch: str) -> None:
        run_queue_process(["git", "merge", "--ff-only", remote_branch], cwd=worktree, check=True)

    def fast_forward_clean_pr_checkout(self, worktree: Path, head_sha: str, head_repo: str) -> None:
        """Advance a clean ancestor to the published PR head, preserving local work."""
        if self.has_unpublished_work(worktree, head_sha, published_repo=head_repo):
            return
        if (
            run_queue_process(["git", "rev-parse", "HEAD"], cwd=worktree, check=True).stdout.strip()
            == head_sha
        ):
            return
        self._check_pr_checkout_update(worktree, head_sha)

        # Finish the local checkout write even if the deadline passes. Keep Git from
        # running external helpers or updating other checkouts during that write.
        remaining_queue_time()
        try:
            subprocess.run(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "maintenance.auto=false",
                    "-c",
                    "submodule.recurse=false",
                    "merge",
                    "--ff-only",
                    "--no-autostash",
                    "--no-overwrite-ignore",
                    "--no-stat",
                    head_sha,
                ],
                cwd=worktree,
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
                capture_output=True,
                text=True,
                check=True,
            )
        except (subprocess.CalledProcessError, OSError) as error:
            remaining_queue_time(cause=error)
            if not isinstance(error, subprocess.CalledProcessError):
                raise
            diagnostic = (
                error.stderr.strip() or error.stdout.strip() or f"exit code {error.returncode}"
            )
            raise RuntimeError(
                f"Failed to fast-forward {worktree} to {head_sha}: {diagnostic}"
            ) from error
        remaining_queue_time()

    def fast_forward_branch_before_checkout(self, main_path: Path, branch: str) -> None:
        """Fast-forward a branch before checkout, retaining commits ahead of origin."""
        local_ref = f"refs/heads/{branch}"
        remote_ref = f"refs/remotes/origin/{branch}"
        ancestry = run_queue_process(
            ["git", "merge-base", "--is-ancestor", remote_ref, local_ref], cwd=main_path
        )
        if ancestry.returncode != 1:
            ancestry.check_returncode()
            return
        # A local fetch refuses both divergence and updates to checked-out branches.
        run_queue_process(
            [
                "git",
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--no-write-fetch-head",
                ".",
                f"{remote_ref}:{local_ref}",
            ],
            cwd=main_path,
            check=True,
        )

    def local_branch_exists(self, main_path: Path, branch: str) -> bool:
        result = run_queue_process(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=main_path,
            check=False,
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
        result = run_queue_process(
            ["git", "worktree", "list", "--porcelain"],
            cwd=main_path,
            check=False,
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
        result = run_queue_read(
            ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"],
            cwd=worktree,
            check=False,
        )
        if result.returncode != 0:
            return None
        default_branch = result.stdout.strip()
        if not default_branch:
            return None
        result = run_queue_read(
            ["git", "merge-base", "HEAD", default_branch],
            cwd=worktree,
            check=False,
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

    def _set_branch_upstream(self, main_path: Path, branch: str) -> None:
        queued = remaining_queue_time() is not None
        run_queue_process(
            ["git", "config", f"branch.{branch}.remote", "origin"],
            cwd=main_path,
            check=queued,
        )
        run_queue_process(
            ["git", "config", f"branch.{branch}.merge", f"refs/heads/{branch}"],
            cwd=main_path,
            check=queued,
        )

    def _check_pr_checkout_update(self, worktree: Path, head_sha: str) -> None:
        """Refuse fast-forwards that need external helpers or update nested checkouts."""

        def config(*args: str) -> str:
            result = run_queue_read(["git", "config", *args], cwd=worktree, check=False)
            if result.returncode not in (0, 1):
                raise RuntimeError(
                    f"Cannot inspect Git config in {worktree}: {result.stderr.strip()}"
                )
            return result.stdout.removesuffix("\n")

        def refuse(reason: str) -> None:
            raise RuntimeError(
                f"Cannot fast-forward {worktree} to {head_sha} within the queue deadline: "
                f"{reason}. Update the checkout manually and retry."
            )

        branch = self.get_current_branch(worktree)
        if config("--get", f"branch.{branch}.mergeOptions"):
            refuse("Git branch-specific merge options are unsupported")
        if config("--type=bool", "--get", "merge.verifySignatures") == "true":
            refuse("Git merge signature verification is enabled")
        recurse = config("--type=bool", "--get", "submodule.recurse") == "true"
        drivers = set()
        refresh_drivers = set()
        for key in config(
            "--null",
            "--name-only",
            "--get-regexp",
            r"^filter\..*\.(clean|smudge|process|required)$",
        ).split("\0"):
            if key:
                driver, _, setting = key.removeprefix("filter.").rpartition(".")
                drivers.add(driver)
                if setting in {"clean", "process"}:
                    refresh_drivers.add(driver)
        if not (drivers or recurse):
            return

        # Git's quoted path format can be fed directly to check-attr --stdin.
        git = ["git", "-c", "core.quotePath=true"]

        def check_filters(paths: str, drivers: set[str], *source: str) -> None:
            attrs = run_queue_read(
                [*git, "check-attr", "--stdin", *source, "filter"], cwd=worktree, input=paths
            ).stdout
            if any(line.rpartition(": filter: ")[2] in drivers for line in attrs.splitlines()):
                refuse("Git checkout filters apply to tracked paths")

        changes = run_queue_read(
            [
                *git,
                "diff-tree",
                "--raw",
                "-r",
                "--no-renames",
                "--ignore-submodules=none",
                "HEAD",
                head_sha,
                "--",
            ],
            cwd=worktree,
        ).stdout
        paths = []
        for entry in changes.splitlines():
            modes, _, path = entry.partition("\t")
            if recurse and "160000" in modes[1:].split(" ", 2)[:2]:
                refuse("Git recursive submodule updates are enabled")
            paths.append(path)
        if drivers and paths:
            changed_paths = "\n".join(paths) + "\n"
            check_filters(changed_paths, drivers)
            check_filters(changed_paths, drivers, "--cached")
            if any(path.strip('"').rsplit("/", 1)[-1] == ".gitattributes" for path in paths):
                check_filters(changed_paths, drivers, "--source", head_sha)
        if refresh_drivers:
            # Merge refreshes index entries with changed stat metadata before checkout,
            # so clean/process filters can run even on paths the PR does not change.
            tracked_paths = run_queue_read([*git, "ls-files", "--cached"], cwd=worktree).stdout
            check_filters(tracked_paths, refresh_drivers)
            check_filters(tracked_paths, refresh_drivers, "--cached")


_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def is_repository_name(value: str) -> bool:
    """Report whether ``value`` names a repository as ``owner/repo``."""

    return bool(_REPOSITORY_RE.match(value))


def is_todo_target(value: str) -> bool:
    """Accept GitHub repository names and supported Git remote URLs for todos."""
    return is_repository_name(value) or GitHelper.repository_identity(value) is not None
