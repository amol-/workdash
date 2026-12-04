"""Standalone CLI command reporting the current branch's pull request and issues.

This module provides the `workdash branchinfo` CLI command, which reports the
pull request for the currently checked-out branch and every issue it closes in
the same repository, resolved from GitHub metadata. When GitHub links no issue,
a workdash issue branch (``issue-N``) names the issue instead. Merged and closed
items are reported too, flagged with their state. It works in any git
repository directory with no server dependency, the same as `workdash
branchdiff`.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from .git import GitHelper, is_repository_name
from .github_client import BranchPullRequestFacts, GitHubClient
from .models import ci_status_symbol
from .repo_worktree import issue_branch_number


def run_branchinfo(github_client: GitHubClient | None = None) -> int:
    """Report the pull request and the issues it closes for the current branch."""
    return asyncio.run(_report_branchinfo(github_client))


@dataclass(frozen=True, slots=True)
class BranchContext:
    """The local branch facts and the independently resolved pull request status."""

    repo: str | None
    branch: str | None
    head_sha: str | None
    upstream: str | None
    ahead: int | None
    behind: int | None
    _pull_request_lookup: tuple[str, str, str] | int | None
    _tracking_branch: tuple[str, str] | None = None
    pull_request: BranchPullRequestFacts | None = None
    ci_state: str | None = None
    review_decision: str | None = None
    review_requested: bool = False
    error: str | None = None

    @property
    def loading(self) -> bool:
        return self._pull_request_lookup is not None

    @classmethod
    def read(
        cls,
        repo_path: Path,
        base_ref: str,
        git: GitHelper,
        *,
        pull_request_ref: tuple[str, int] | None = None,
    ) -> BranchContext:
        """Read the local header facts without contacting GitHub."""
        branch = head_sha = upstream = None
        ahead = behind = None
        try:
            branch = git.get_current_branch(repo_path)
            head_sha = git.get_head_sha(repo_path)
            upstream = git.get_upstream(repo_path)
            ahead, behind = git.get_ahead_behind(upstream or base_ref, repo_path)
        except (RuntimeError, OSError, UnicodeDecodeError):
            pass

        repo = error = tracking_branch = None
        lookup: tuple[str, str, str] | int | None = None
        if pull_request_ref is not None:
            repo, lookup = pull_request_ref
        else:
            try:
                repo = _public_github_remote_repo(git, repo_path, "origin")
                if branch is None or branch == "HEAD":
                    error = "detached HEAD" if branch == "HEAD" else "branch unknown"
                elif comparison := git.get_comparison_branch(base_ref, repo_path):
                    base_remote, base_branch = comparison
                    tracking = git.get_tracking_branch(repo_path)
                    publishing = (
                        git.get_comparison_branch(upstream, repo_path) if upstream else tracking
                    )
                    head_remote = git.get_push_remote(branch, repo_path) or (
                        publishing[0] if publishing and publishing != comparison else "origin"
                    )
                    head_owner = _public_github_remote_repo(git, repo_path, head_remote).split(
                        "/", 1
                    )[0]
                    if base_remote != "origin":
                        repo = _public_github_remote_repo(git, repo_path, base_remote)
                    lookup = (branch, base_branch, head_owner)
                    if (
                        tracking
                        and tracking[1] != branch
                        and head_sha
                        and not git.has_unpublished_work(str(repo_path), head_sha)
                    ):
                        tracking_owner = _public_github_remote_repo(
                            git, repo_path, tracking[0]
                        ).split("/", 1)[0]
                        tracking_branch = (tracking[1], tracking_owner)
                else:
                    error = "comparison target does not identify a base branch"
            except (RuntimeError, OSError, UnicodeDecodeError) as repo_error:
                error = str(repo_error)

        return cls(
            repo,
            branch,
            head_sha,
            upstream,
            ahead,
            behind,
            lookup,
            _tracking_branch=tracking_branch,
            error=error,
        )

    async def resolve_pull_request(self, github: GitHubClient) -> BranchContext:
        """Resolve the PR status without changing the displayed local facts."""
        repo, lookup = self.repo, self._pull_request_lookup
        if repo is None or lookup is None:
            return self

        pull_request = ci_state = review_decision = error = None
        review_requested = False
        try:
            if isinstance(lookup, int):
                pull_request = await github.branch_pull_request(repo, lookup)
            else:
                branch, base_branch, head_owner = lookup
                pull_request = await github.open_branch_pull_request(
                    repo, branch, base_branch=base_branch, head_owner=head_owner
                )
                tracking = self._tracking_branch
                if pull_request is None and tracking:
                    pull_request = await github.open_branch_pull_request(
                        repo,
                        tracking[0],
                        base_branch=base_branch,
                        head_owner=tracking[1],
                        expected_head_sha=self.head_sha,
                    )
                if pull_request is None:
                    pull_request = await github.open_branch_pull_request(
                        repo, branch, base_branch=None, head_owner=head_owner
                    )
                if pull_request is None and tracking:
                    pull_request = await github.open_branch_pull_request(
                        repo,
                        tracking[0],
                        base_branch=None,
                        head_owner=tracking[1],
                        expected_head_sha=self.head_sha,
                    )
            if pull_request is not None:
                (
                    ci_state,
                    review_decision,
                    review_requested,
                    _closing,
                ) = await github.branch_ci_and_closing_issues(
                    repo,
                    pull_request.number,
                    public_github=isinstance(lookup, tuple),
                )
        except (RuntimeError, OSError, UnicodeError) as lookup_error:
            # Keep the PR facts if CI/review status is unavailable.
            error = str(lookup_error)
        return replace(
            self,
            _pull_request_lookup=None,
            _tracking_branch=None,
            pull_request=pull_request,
            ci_state=ci_state,
            review_decision=review_decision,
            review_requested=review_requested,
            error=error,
        )


def _public_github_remote_repo(git: GitHelper, repo_path: Path, remote: str) -> str:
    remote_url = git.remote_url(repo_path, remote)
    if not remote_url:
        raise RuntimeError(f"No {remote} remote configured for this repository.")
    # A bare owner/repo is a local path here, not a GitHub shorthand.
    identity = None if is_repository_name(remote_url) else git.repository_identity(remote_url)
    github_hosts = {"github.com"}
    if remote_url.lower().startswith("ssh://"):
        github_hosts.update(("github.com:22", "ssh.github.com:443"))
    if identity is None or identity[0] not in github_hosts or not is_repository_name(identity[1]):
        label = "Origin" if remote == "origin" else f"Remote {remote!r}"
        raise RuntimeError(f"{label} is not a github.com repository.")
    return identity[1]


async def _report_branchinfo(github_client: GitHubClient | None) -> int:
    try:
        repo_path = GitHelper().get_repo_root()
    except RuntimeError:
        print("Error: Not a git repository.", file=sys.stderr)
        return 1

    github = github_client if github_client is not None else GitHubClient()
    try:
        repo = _current_repo(repo_path)
        branch = GitHelper().get_current_branch(repo_path)
        pull_request = await github.branch_pull_request(repo, branch)
        symbol: str | None = None
        issues = []
        if pull_request is not None:
            (
                ci_state,
                review_decision,
                review_requested,
                closing_issues,
            ) = await github.branch_ci_and_closing_issues(repo, pull_request.number)
            (ci_symbol, _ci_color), (review_symbol, _review_color) = ci_status_symbol(
                ci_state, review_decision, review_requested
            )
            symbol = f"{ci_symbol}{review_symbol}"
            issues = [github.branch_issue(*issue) for issue in _linked_issues(repo, closing_issues)]
        branch_issue = issue_branch_number(branch)
        if not issues and branch_issue is not None:
            issues = [github.branch_issue(repo, branch_issue)]
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    if pull_request is None:
        print("PR: unknown")
    else:
        flag = _state_flag(pull_request.state)
        print(f"PR: {pull_request.title} {pull_request.url} {symbol}{flag}")
    if not issues:
        print("ISSUE: unknown")
    for issue in issues:
        print(f"ISSUE: {issue.title} {issue.url}{_state_flag(issue.state)}")
    return 0


def _state_flag(state: str) -> str:
    """Return a ``[MERGED]``/``[CLOSED]`` marker for anything no longer open."""
    return "" if state == "OPEN" else f" [{state}]"


def _current_repo(repo_path: Path) -> str:
    """Return the ``owner/repo`` the ``origin`` remote points at."""
    git_helper = GitHelper()
    remote_url = git_helper.remote_url(repo_path, "origin")
    if remote_url is None:
        raise RuntimeError("No origin remote configured for this repository.")
    repo = git_helper.repo_from_remote_url(remote_url)
    if not repo:
        raise RuntimeError(f"Could not determine owner/repo from origin remote {remote_url!r}.")
    return repo


def _linked_issues(repo: str, closing_issues: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """Return every closing issue that lives in ``repo``, lowest number first."""
    return sorted(issue for issue in closing_issues if issue[0] == repo)
