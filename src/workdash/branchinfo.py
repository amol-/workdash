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

import sys
from dataclasses import dataclass
from pathlib import Path

from .git import GitHelper
from .github_client import GitHubClient
from .models import ci_status_symbol
from .repo_worktree import issue_branch_number


@dataclass(frozen=True, slots=True)
class BranchPullRequest:
    """The pull request context shown for a branch."""

    number: int
    title: str
    url: str
    state: str
    is_draft: bool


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
    pull_request: BranchPullRequest | None
    ci_state: str | None
    review_decision: str | None
    review_requested: bool
    error: str | None


def collect_branch_context(
    repo_path: Path,
    base_ref: str,
    github_client=None,
    git: GitHelper | None = None,
) -> BranchContext:
    """Gather the branch and pull request facts for the header above a branch diff.

    ``base_ref`` is the branch the diff compares against; it backs the
    ahead/behind counts when the branch has no upstream. Never raises: git and
    GitHub failures become the context's ``None``/``error`` states.
    """
    git = git if git is not None else GitHelper()
    github = github_client if github_client is not None else GitHubClient()

    branch: str | None = None
    head_sha: str | None = None
    upstream: str | None = None
    ahead: int | None = None
    behind: int | None = None
    try:
        # Keep "HEAD" verbatim: it marks a detached HEAD, while leaving branch
        # as None marks a failed lookup so callers can tell the two apart.
        branch = git.get_current_branch(repo_path)
        head_sha = git.get_head_sha(repo_path)
        upstream = git.get_upstream(repo_path)
        ahead, behind = git.get_ahead_behind(upstream or base_ref, repo_path)
    except Exception:
        pass

    repo: str | None = None
    pull_request: BranchPullRequest | None = None
    ci_state: str | None = None
    review_decision: str | None = None
    review_requested = False
    error: str | None = None
    try:
        remote_url = git.remote_url(repo_path, "origin")
        repo = git.repo_from_remote_url(remote_url) if remote_url else ""
        if not repo:
            raise RuntimeError("No origin remote configured for this repository.")
    except RuntimeError as repo_error:
        error = str(repo_error)
        repo = None
    if repo is not None and branch is not None and branch != "HEAD":
        try:
            found = github.branch_pull_request(repo, branch)
        except RuntimeError as lookup_error:
            error = str(lookup_error)
        else:
            if found is not None:
                pull_request = BranchPullRequest(
                    number=found.number,
                    title=found.title,
                    url=found.url,
                    state=found.state,
                    is_draft=found.is_draft,
                )
                # A failed CI/review lookup only makes those symbols unknown;
                # the pull request facts above are kept.
                try:
                    ci_state, review_decision, review_requested, _closing = (
                        github.branch_ci_and_closing_issues(repo, found.number)
                    )
                except RuntimeError as ci_error:
                    error = str(ci_error)
    elif repo is not None and error is None:
        # No branch to query (detached HEAD or a failed git lookup): the pull
        # request state is unknown, not "none".
        error = "detached HEAD" if branch == "HEAD" else "branch unknown"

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


def run_branchinfo(github_client=None) -> int:
    """Report the pull request and the issues it closes for the current branch."""
    try:
        repo_path = GitHelper().get_repo_root()
    except RuntimeError:
        print("Error: Not a git repository.", file=sys.stderr)
        return 1

    github = github_client if github_client is not None else GitHubClient()
    try:
        repo = _current_repo(repo_path)
        branch = GitHelper().get_current_branch(repo_path)
        pull_request = github.branch_pull_request(repo, branch)
        symbol: str | None = None
        issues = []
        if pull_request is not None:
            ci_state, review_decision, review_requested, closing_issues = (
                github.branch_ci_and_closing_issues(repo, pull_request.number)
            )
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
