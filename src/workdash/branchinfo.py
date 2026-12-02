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
from dataclasses import dataclass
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
    """Everything the branchdiff header shows above the diff.

    Every field degrades to a ``None``/empty state: a detached HEAD reports
    ``branch == "HEAD"``, a failed git lookup leaves ``branch`` as ``None``,
    a branch without upstream has no ``upstream``, and a failed or skipped
    GitHub lookup records ``error`` instead of a pull request.
    """

    repo: str | None
    branch: str | None
    head_sha: str | None
    upstream: str | None
    ahead: int | None
    behind: int | None
    pull_request: BranchPullRequestFacts | None
    ci_state: str | None
    review_decision: str | None
    review_requested: bool
    error: str | None


async def collect_branch_context(
    repo_path: Path,
    base_ref: str,
    github_client: GitHubClient | None = None,
    git: GitHelper | None = None,
    *,
    pull_request_ref: tuple[str, int] | None = None,
) -> BranchContext:
    """Gather the branch and pull request facts for the header above a branch diff.

    ``base_ref`` is the branch the diff compares against; it backs the
    ahead/behind counts when the branch has no upstream. Never raises: git and
    GitHub failures become the context's ``None``/``error`` states.
    """
    git_helper = git if git is not None else GitHelper()
    github = github_client if github_client is not None else GitHubClient()

    def local_facts() -> tuple[
        str | None, str | None, str | None, int | None, int | None, str | None, str | None
    ]:
        branch = head_sha = upstream = None
        ahead = behind = None
        try:
            # Keep "HEAD" distinct from a failed branch lookup.
            branch = git_helper.get_current_branch(repo_path)
            head_sha = git_helper.get_head_sha(repo_path)
            upstream = git_helper.get_upstream(repo_path)
            ahead, behind = git_helper.get_ahead_behind(upstream or base_ref, repo_path)
        except Exception:
            pass

        repo = error = None
        if pull_request_ref is None:
            try:
                remote_url = git_helper.remote_url(repo_path, "origin")
                if not remote_url:
                    raise RuntimeError("No origin remote configured for this repository.")
                # A bare owner/repo is a local path here, not a GitHub shorthand.
                identity = (
                    None
                    if is_repository_name(remote_url)
                    else git_helper.repository_identity(remote_url)
                )
                if (
                    identity is None
                    or identity[0] != "github.com"
                    or not is_repository_name(identity[1])
                ):
                    raise RuntimeError("Origin is not a github.com repository.")
                repo = identity[1]
            except (RuntimeError, OSError) as repo_error:
                error = str(repo_error)
        return branch, head_sha, upstream, ahead, behind, repo, error

    branch, head_sha, upstream, ahead, behind, repo, error = await asyncio.to_thread(local_facts)
    pull_request: BranchPullRequestFacts | None = None
    ci_state: str | None = None
    review_decision: str | None = None
    review_requested = False
    try:
        if pull_request_ref is not None:
            repo, number = pull_request_ref
            pull_request = await github.branch_pull_request(repo, number)
        elif repo is not None:
            if branch is None or branch == "HEAD":
                error = "detached HEAD" if branch == "HEAD" else "branch unknown"
            else:
                pull_request = await github.open_branch_pull_request(repo, branch)
        if pull_request is not None and repo is not None:
            # Keep the PR facts if CI/review status is unavailable.
            (
                ci_state,
                review_decision,
                review_requested,
                _closing,
            ) = await github.branch_ci_and_closing_issues(repo, pull_request.number)
    except RuntimeError as lookup_error:
        error = str(lookup_error)

    return BranchContext(
        repo=repo,
        branch=branch,
        head_sha=head_sha,
        upstream=upstream,
        ahead=ahead,
        behind=behind,
        pull_request=pull_request,
        ci_state=ci_state,
        review_decision=review_decision,
        review_requested=review_requested,
        error=error,
    )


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
