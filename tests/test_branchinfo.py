"""Unit tests for `workdash branchinfo` gh/git helpers and closing-issue selection."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from workdash import branchinfo
from workdash.github_client import GitHubClient
from workdash.models import ci_status_symbol
from workdash.workdash import main as workdash_main

pytestmark = pytest.mark.usefixtures("fake_branch_gh")


def test_ci_status_symbol_gives_independent_ci_and_review_symbols() -> None:
    assert ci_status_symbol("SUCCESS", "APPROVED", False) == (("✓", "green"), ("✓", "green"))
    assert ci_status_symbol("SUCCESS", "CHANGES_REQUESTED", False) == (
        ("✓", "green"),
        ("✗", "red"),
    )
    assert ci_status_symbol("SUCCESS", None, True) == (("✓", "green"), ("?", "yellow"))


def test_ci_status_symbol_colors_the_question_mark_by_whether_reviewers_left_comments() -> None:
    assert ci_status_symbol(None, None, True) == ((" ", None), ("?", "yellow"))
    assert ci_status_symbol(None, None, False, True) == ((" ", None), ("?", "dodger_blue1"))
    # Unresolved comments mean a reviewer already looked, even if the request was cleared.
    assert ci_status_symbol(None, None, True, True) == ((" ", None), ("?", "dodger_blue1"))


def test_ci_status_symbol_lets_a_verdict_win_over_unresolved_comments() -> None:
    assert ci_status_symbol(None, "APPROVED", False, True)[1] == ("✓", "green")
    assert ci_status_symbol(None, "CHANGES_REQUESTED", False, True)[1] == ("✗", "red")


def test_ci_status_symbol_falls_back_to_a_blank_glyph_for_unknown_states() -> None:
    assert ci_status_symbol(None, None, False) == ((" ", None), (" ", None))
    assert ci_status_symbol("SOMETHING_NEW", None, False) == ((" ", None), (" ", None))


def test_current_repo_reads_the_origin_remote(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == ["git", "config", "--local", "--get", "remote.origin.url"]
        return subprocess.CompletedProcess(
            command, returncode=0, stdout="https://github.com/owner/repo.git\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert branchinfo._current_repo(tmp_path) == "owner/repo"


def test_current_repo_rejects_a_missing_origin_remote(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, returncode=1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="No origin remote"):
        branchinfo._current_repo(tmp_path)


def test_fetch_pull_request_returns_none_when_gh_reports_no_pull_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(
            1, command, stderr='no pull requests found for branch "feature"'
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert asyncio.run(GitHubClient().branch_pull_request("owner/repo", "feature")) is None


@pytest.mark.parametrize("state", ["OPEN", "MERGED", "CLOSED"])
def test_fetch_pull_request_reports_the_branch_pull_request_whatever_its_state(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        payload = {"number": 1, "title": "t", "url": "u", "state": state}
        return subprocess.CompletedProcess(
            command, returncode=0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    pull_request = asyncio.run(GitHubClient().branch_pull_request("owner/repo", "feature"))

    assert pull_request is not None
    assert pull_request.number == 1
    assert pull_request.state == state


def test_fetch_pull_request_raises_on_a_genuine_gh_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(1, command, stderr="authentication required")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="authentication required"):
        asyncio.run(GitHubClient().branch_pull_request("owner/repo", "feature"))


@pytest.mark.parametrize("review_requests", [None, 1])
def test_fetch_ci_and_closing_issues_combines_both_selections_in_one_gh_call(
    monkeypatch: pytest.MonkeyPatch,
    review_requests: int | None,
) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        payload = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "commits": {
                            "nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]
                        },
                        "reviewDecision": "APPROVED",
                        "closingIssuesReferences": {
                            "nodes": [{"number": 3, "repository": {"nameWithOwner": "owner/repo"}}]
                        },
                    }
                }
            }
        }
        if review_requests is not None:
            payload["data"]["repository"]["pullRequest"]["reviewRequests"] = {
                "totalCount": review_requests
            }
        return subprocess.CompletedProcess(
            command, returncode=0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    ci_state, review_decision, review_requested, closing_issues = asyncio.run(
        GitHubClient().branch_ci_and_closing_issues("owner/repo", 5)
    )

    assert len(calls) == 1
    assert ci_state == "SUCCESS"
    assert review_decision == "APPROVED"
    assert review_requested is bool(review_requests)
    assert closing_issues == [("owner/repo", 3)]


def test_fetch_ci_and_closing_issues_raises_on_a_genuine_gh_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(1, command, stderr="authentication required")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="authentication required"):
        asyncio.run(GitHubClient().branch_ci_and_closing_issues("owner/repo", 5))


def test_fetch_ci_and_closing_issues_raises_on_malformed_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, returncode=0, stdout="not json", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to parse gh"):
        asyncio.run(GitHubClient().branch_ci_and_closing_issues("owner/repo", 5))


def test_fetch_ci_and_closing_issues_guards_against_a_response_missing_pull_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        payload = {"data": {"repository": {}}}
        return subprocess.CompletedProcess(
            command, returncode=0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="missing pullRequest"):
        asyncio.run(GitHubClient().branch_ci_and_closing_issues("owner/repo", 5))


def test_fetch_ci_and_closing_issues_guards_against_malformed_closing_issues_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        payload = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]},
                        "reviewDecision": None,
                    }
                }
            }
        }
        return subprocess.CompletedProcess(
            command, returncode=0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="missing closingIssuesReferences"):
        asyncio.run(GitHubClient().branch_ci_and_closing_issues("owner/repo", 5))


def test_fetch_issue_reads_title_url_and_state(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == [
            "gh",
            "issue",
            "view",
            "4",
            "--repo",
            "owner/repo",
            "--json",
            "title,url,state",
        ]
        payload = {
            "title": "Bug",
            "url": "https://github.com/owner/repo/issues/4",
            "state": "CLOSED",
        }
        return subprocess.CompletedProcess(
            command, returncode=0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    issue = GitHubClient().branch_issue("owner/repo", 4)

    assert issue.title == "Bug"
    assert issue.url == "https://github.com/owner/repo/issues/4"
    assert issue.state == "CLOSED"


def _make_repo_with_origin(tmp_path: Path, *, upstream: bool = True) -> str:
    """Create a repo on a feature branch one commit ahead of its origin refs."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-qm", "Initial commit", "--allow-empty"], cwd=tmp_path, check=True
    )
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        cwd=tmp_path,
        check=True,
    )
    main_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", main_sha], cwd=tmp_path, check=True
    )
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(["git", "switch", "-qc", "feature"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-qm", "Feature work", "--allow-empty"], cwd=tmp_path, check=True
    )
    if upstream:
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/feature", main_sha], cwd=tmp_path, check=True
        )
        subprocess.run(
            ["git", "branch", "--set-upstream-to=origin/feature", "feature"],
            cwd=tmp_path,
            check=True,
        )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.strip()


def _branch_context(path, base_ref, *, pull_request_ref=None):
    context = branchinfo.BranchContext.read(
        path, base_ref, branchinfo.GitHelper(), pull_request_ref=pull_request_ref
    )
    return asyncio.run(context.resolve_pull_request(GitHubClient()))


def _fake_gh_only(
    monkeypatch: pytest.MonkeyPatch, pr_payload=None, pr_error=None, graphql=None, *, head=None
):
    real_run = subprocess.run

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[:5] == ["gh", "api", "-X", "GET", "repos/owner/repo/pulls"]:
            assert command[-2:] == ["--hostname", "github.com"]
            if pr_error is not None:
                raise subprocess.CalledProcessError(1, command, stderr=pr_error)
            matches = pr_payload and (head is None or f"head=owner:{head}" in command)
            return subprocess.CompletedProcess(
                command,
                returncode=0,
                stdout=json.dumps([pr_payload] if matches else []),
                stderr="",
            )
        if command[:3] == ["gh", "api", "graphql"]:
            assert command[3:5] == ["--hostname", "github.com"]
            return subprocess.CompletedProcess(
                command, returncode=0, stdout=json.dumps(graphql), stderr=""
            )
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)


_APPROVED_CI_GRAPHQL = {
    "data": {
        "repository": {
            "pullRequest": {
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
                "reviewDecision": "APPROVED",
                "reviewRequests": {"totalCount": 0},
                "closingIssuesReferences": {"nodes": []},
            }
        }
    }
}


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/owner/repo.git",
        "git@github.com:owner/repo.git",
        "ssh://git@github.com/owner/repo.git",
        "ssh://git@github.com:22/owner/repo.git",
        "ssh://git@ssh.github.com:443/owner/repo.git",
        "git://github.com/owner/repo.git",
    ],
)
def test_collect_branch_context_reports_branch_upstream_counts_sha_and_draft_pr(
    tmp_path, monkeypatch, origin
) -> None:
    monkeypatch.setenv("GH_HOST", "enterprise.example")
    head_sha = _make_repo_with_origin(tmp_path)
    subprocess.run(["git", "remote", "set-url", "origin", origin], cwd=tmp_path, check=True)
    _fake_gh_only(
        monkeypatch,
        pr_payload={
            "number": 3,
            "title": "Implement renderer",
            "html_url": "https://github.com/owner/repo/pull/3",
            "state": "open",
            "draft": True,
        },
        graphql=_APPROVED_CI_GRAPHQL,
    )

    context = _branch_context(tmp_path, "origin/main")

    assert os.environ["GH_HOST"] == "enterprise.example"
    assert context.repo == "owner/repo"
    assert context.branch == "feature"
    assert context.head_sha == head_sha
    assert context.upstream == "origin/feature"
    assert (context.ahead, context.behind) == (1, 0)
    assert context.pull_request is not None
    assert context.pull_request.number == 3
    assert context.pull_request.is_draft is True
    assert context.ci_state == "SUCCESS"
    assert context.review_decision == "APPROVED"
    assert context.review_requested is False
    assert context.error is None


@pytest.mark.parametrize(
    "origin",
    [
        "ssh://git@gitlab.example:443/owner/repo.git",
        "https://ssh.github.com:443/owner/repo.git",
    ],
)
def test_collect_branch_context_skips_lookup_for_unsupported_origins(
    tmp_path, monkeypatch, origin
) -> None:
    _make_repo_with_origin(tmp_path)
    subprocess.run(["git", "remote", "set-url", "origin", origin], cwd=tmp_path, check=True)
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        assert command[0] != "gh", f"Unexpected GitHub lookup: {command!r}"
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    context = _branch_context(tmp_path, "origin/main")

    assert context.repo is None
    assert context.pull_request is None
    assert context.error == "Origin is not a github.com repository."


def test_collect_branch_context_honors_explicit_pr_on_gh_host_with_non_github_origin(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("GH_HOST", "enterprise.example")
    _make_repo_with_origin(tmp_path)
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://gitlab.example/owner/repo.git"],
        cwd=tmp_path,
        check=True,
    )
    real_run = subprocess.run
    url = "https://enterprise.example/upstream/project/pull/42"

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[0] != "gh":
            return real_run(command, **kwargs)
        assert os.environ["GH_HOST"] == "enterprise.example"
        if command[:3] == ["gh", "api", "graphql"]:
            assert command[3:-1] == ["-f"]
            payload = _APPROVED_CI_GRAPHQL
        else:
            assert command[:6] == [
                "gh",
                "pr",
                "view",
                "42",
                "--repo",
                "upstream/project",
            ]
            payload = {"number": 42, "title": "Update renderer", "url": url, "state": "OPEN"}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    context = _branch_context(tmp_path, "origin/main", pull_request_ref=("upstream/project", 42))

    assert context.repo == "upstream/project"
    assert context.pull_request is not None
    assert context.pull_request.number == 42
    assert context.pull_request.url == url
    assert context.ci_state == "SUCCESS"
    assert context.error is None


@pytest.mark.parametrize("other_upstream", [False, True])
def test_collect_branch_context_looks_up_numeric_branch_as_an_open_pr_head(
    tmp_path, monkeypatch, other_upstream
) -> None:
    _make_repo_with_origin(tmp_path, upstream=False)
    subprocess.run(["git", "branch", "-m", "274"], cwd=tmp_path, check=True)
    if other_upstream:
        subprocess.run(["git", "branch", "--set-upstream-to=main"], cwd=tmp_path, check=True)
    real_run = subprocess.run

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[0] == "gh":
            assert command[:9] == [
                "gh",
                "api",
                "-X",
                "GET",
                "repos/owner/repo/pulls",
                "-f",
                "state=open",
                "-f",
                "head=owner:274",
            ]
            assert command[9:] in (
                ["-f", "base=main", "-F", "per_page=1", "--hostname", "github.com"],
                ["-F", "per_page=1", "--hostname", "github.com"],
            )
            return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    context = _branch_context(tmp_path, "origin/main")

    assert context.branch == "274"
    assert context.pull_request is None
    assert context.error is None


@pytest.mark.parametrize("base_ref", ["origin/release", "refs/remotes/origin/release"])
def test_collect_branch_context_finds_pr_for_a_different_base(
    tmp_path, monkeypatch, base_ref
) -> None:
    _make_repo_with_origin(tmp_path)
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/release", "main"], cwd=tmp_path, check=True
    )
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if command[:5] == ["gh", "api", "-X", "GET", "repos/owner/repo/pulls"]:
            main_pr = {
                "number": 3,
                "title": "Implement renderer for main",
                "html_url": "https://github.com/owner/repo/pull/3",
            }
            payload = [] if "base=release" in command else [main_pr]
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        if command[:3] == ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(_APPROVED_CI_GRAPHQL), stderr=""
            )
        assert command[0] != "gh", f"Unexpected GitHub lookup: {command!r}"
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    context = _branch_context(tmp_path, base_ref)

    assert context.pull_request.number == 3
    assert context.ci_state == "SUCCESS"
    assert context.error is None


@pytest.mark.parametrize("base_ref", ["sha", "release-tag", "upstream/main"])
def test_collect_branch_context_skips_pr_discovery_without_a_github_base_branch(
    tmp_path, monkeypatch, base_ref
) -> None:
    _make_repo_with_origin(tmp_path)
    subprocess.run(["git", "tag", "release-tag", "main"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "remote", "add", "upstream", "https://gitlab.example/owner/repo.git"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["git", "update-ref", "refs/remotes/upstream/main", "main"], cwd=tmp_path, check=True
    )
    if base_ref == "sha":
        base_ref = subprocess.check_output(
            ["git", "rev-parse", "main"], cwd=tmp_path, text=True
        ).strip()
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        assert command[0] != "gh", f"Unexpected GitHub lookup: {command!r}"
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    context = _branch_context(tmp_path, base_ref)

    assert context.pull_request is None
    assert context.error == (
        "Remote 'upstream' is not a github.com repository."
        if base_ref == "upstream/main"
        else "comparison target does not identify a base branch"
    )


@pytest.mark.parametrize("base_ref", ["upstream/main", "refs/remotes/upstream/main"])
def test_collect_branch_context_uses_origin_owner_when_tracking_comparison_base(
    tmp_path, monkeypatch, base_ref
) -> None:
    _make_repo_with_origin(tmp_path, upstream=False)
    subprocess.run(
        ["git", "remote", "add", "upstream", "https://github.com/upstream/repo.git"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["git", "update-ref", "refs/remotes/upstream/main", "main"], cwd=tmp_path, check=True
    )
    subprocess.run(
        ["git", "branch", "--set-upstream-to=upstream/main", "feature"],
        cwd=tmp_path,
        check=True,
    )
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if command[:5] == ["gh", "api", "-X", "GET", "repos/upstream/repo/pulls"]:
            payload = [
                {
                    "number": 7,
                    "title": "Feature",
                    "html_url": "https://github.com/upstream/repo/pull/7",
                }
            ]
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(payload if "head=owner:feature" in command else []),
                stderr="",
            )
        if command[:3] == ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(_APPROVED_CI_GRAPHQL), stderr=""
            )
        assert command[0] != "gh", f"Unexpected GitHub lookup: {command!r}"
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    context = _branch_context(tmp_path, base_ref)

    assert context.repo == "upstream/repo"
    assert context.pull_request is not None
    assert context.pull_request.number == 7
    assert context.error is None


def test_collect_branch_context_finds_renamed_branch_pr_without_a_fetch_mapping(
    tmp_path, monkeypatch
) -> None:
    head_sha = _make_repo_with_origin(tmp_path, upstream=False)
    tracked_branch = "feature\u00a0"
    for key, value in (
        ("remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main"),
        ("branch.feature.remote", "origin"),
        ("branch.feature.merge", f"refs/heads/{tracked_branch}"),
    ):
        subprocess.run(["git", "config", key, value], cwd=tmp_path, check=True)
    subprocess.run(["git", "branch", "-m", "local-review"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "--add", "branch.local-review.merge", "refs/heads/main"],
        cwd=tmp_path,
        check=True,
    )
    _fake_gh_only(
        monkeypatch,
        pr_payload={
            "number": 7,
            "title": "Update renderer",
            "html_url": "https://github.com/owner/repo/pull/7",
            "state": "open",
            "head": {"sha": head_sha},
        },
        graphql=_APPROVED_CI_GRAPHQL,
        head=tracked_branch,
    )

    context = _branch_context(tmp_path, "origin/main")

    assert context.branch == "local-review"
    assert context.upstream is None
    assert (context.ahead, context.behind) == (1, 0)
    assert context.pull_request is not None
    assert context.pull_request.number == 7


def test_collect_branch_context_falls_back_to_base_ref_counts_without_upstream(
    tmp_path, monkeypatch
) -> None:
    head_sha = _make_repo_with_origin(tmp_path, upstream=False)
    _fake_gh_only(monkeypatch)

    context = _branch_context(tmp_path, "origin/main")

    assert context.upstream is None
    assert (context.ahead, context.behind) == (1, 0)
    assert context.pull_request is None
    assert context.error is None
    assert context.head_sha == head_sha


@pytest.mark.parametrize(
    "empty_commit_nodes", [False, True], ids=["gh-error", "empty-commit-nodes"]
)
def test_collect_branch_context_keeps_pr_facts_when_the_ci_lookup_fails(
    tmp_path, monkeypatch, empty_commit_nodes
) -> None:
    _make_repo_with_origin(tmp_path)
    real_run = subprocess.run

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[:5] == ["gh", "api", "-X", "GET", "repos/owner/repo/pulls"]:
            payload = {
                "number": 3,
                "title": "Implement renderer",
                "html_url": "https://github.com/owner/repo/pull/3",
                "state": "open",
                "draft": False,
            }
            return subprocess.CompletedProcess(
                command, returncode=0, stdout=json.dumps([payload]), stderr=""
            )
        if command[:3] == ["gh", "api", "graphql"]:
            if not empty_commit_nodes:
                raise subprocess.CalledProcessError(1, command, stderr="boom ci")
            pull_request = {
                **_APPROVED_CI_GRAPHQL["data"]["repository"]["pullRequest"],
                "commits": {"nodes": []},
            }
            payload = {"data": {"repository": {"pullRequest": pull_request}}}
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    context = _branch_context(tmp_path, "origin/main")

    assert not context.loading
    assert context.pull_request is not None
    assert context.pull_request.number == 3
    assert context.pull_request.title == "Implement renderer"
    assert context.pull_request.url == "https://github.com/owner/repo/pull/3"
    assert context.ci_state is None
    assert context.review_decision is None
    assert context.review_requested is False
    assert context.error is not None
    assert (
        "Invalid gh payload for owner/repo#3" if empty_commit_nodes else "boom ci"
    ) in context.error


def test_collect_branch_context_marks_pr_unknown_when_github_lookup_fails(
    tmp_path, monkeypatch
) -> None:
    _make_repo_with_origin(tmp_path)
    _fake_gh_only(monkeypatch, pr_error="authentication required")

    context = _branch_context(tmp_path, "origin/main")

    assert context.pull_request is None
    assert context.error is not None
    assert "authentication required" in context.error
    assert context.branch == "feature"


def test_collect_branch_context_marks_pr_unknown_without_origin_remote(
    tmp_path, monkeypatch
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-qm", "Initial commit", "--allow-empty"], cwd=tmp_path, check=True
    )

    real_run = subprocess.run

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[0] == "gh":
            pytest.fail("gh must not be called without an origin remote")
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    context = _branch_context(tmp_path, "main")

    assert context.repo is None
    assert context.pull_request is None
    assert context.error is not None
    assert "origin" in context.error
    assert context.branch == "main"


def test_collect_branch_context_reports_detached_head_without_querying_github(
    tmp_path, monkeypatch
) -> None:
    _make_repo_with_origin(tmp_path)
    subprocess.run(["git", "checkout", "-q", "--detach", "HEAD"], cwd=tmp_path, check=True)
    real_run = subprocess.run

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[0] == "gh":
            pytest.fail("gh must not be called when no branch is checked out")
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    context = _branch_context(tmp_path, "origin/main")

    assert context.branch == "HEAD"
    assert context.head_sha is not None
    assert context.pull_request is None
    assert context.error is not None
    assert "detached" in context.error


def test_collect_branch_context_never_raises_when_git_itself_fails(tmp_path, monkeypatch) -> None:
    def missing_git_binary(self, repo_path):
        raise FileNotFoundError(2, "No such file or directory", "git")

    monkeypatch.setattr(branchinfo.GitHelper, "get_current_branch", missing_git_binary)

    context = _branch_context(tmp_path, "main")

    assert context.branch is None
    assert context.head_sha is None


def test_branchinfo_rejects_non_git_directory(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))

    assert workdash_main(["branchinfo"]) != 0
    assert capsys.readouterr().err == "Error: Not a git repository.\n"


def test_branchinfo_reports_unknown_pr_and_issue_on_ordinary_branch(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], check=True)
    subprocess.run(["git", "commit", "-qm", "Initial commit", "--allow-empty"], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"], check=True
    )

    real_run = subprocess.run

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[0] != "gh":
            return real_run(command, **kwargs)
        assert command[:6] == ["gh", "pr", "view", "main", "--repo", "owner/repo"]
        raise subprocess.CalledProcessError(
            1, command, stderr='no pull requests found for branch "main"'
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert workdash_main(["branchinfo"]) == 0
    assert capsys.readouterr() == ("PR: unknown\nISSUE: unknown\n", "")


@pytest.mark.parametrize(
    ("closing_issues", "expected_issues"),
    [
        ([("owner/other", 9)], ["ISSUE: unknown"]),
        (
            [("owner/repo", 42), ("owner/other", 9), ("owner/repo", 7)],
            [
                "ISSUE: Fix theme https://github.com/owner/repo/issues/7 [CLOSED]",
                "ISSUE: Fix renderer https://github.com/owner/repo/issues/42",
            ],
        ),
    ],
    ids=["other-repository-only", "mixed-repositories"],
)
def test_branchinfo_reports_pending_review_and_same_repo_issues(
    tmp_path, monkeypatch, capsys, closing_issues, expected_issues
) -> None:
    monkeypatch.setattr(branchinfo.GitHelper, "get_repo_root", lambda self: tmp_path)
    monkeypatch.setattr(branchinfo.GitHelper, "get_current_branch", lambda self, repo: "feature")
    monkeypatch.setattr(
        branchinfo.GitHelper,
        "remote_url",
        lambda self, path, remote: "https://github.com/owner/repo",
    )
    issues = {
        "42": {
            "title": "Fix renderer",
            "url": "https://github.com/owner/repo/issues/42",
            "state": "OPEN",
        },
        "7": {
            "title": "Fix theme",
            "url": "https://github.com/owner/repo/issues/7",
            "state": "CLOSED",
        },
    }

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[:4] == ["gh", "pr", "view", "feature"]:
            payload = {
                "number": 5,
                "title": "Implement renderer",
                "url": "https://github.com/owner/repo/pull/5",
                "state": "OPEN",
            }
        elif command[:3] == ["gh", "api", "graphql"]:
            assert command[3:-1] == ["-f"]
            pull_request = {
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
                "reviewDecision": None,
                "reviewRequests": {"totalCount": 1},
                "closingIssuesReferences": {
                    "nodes": [
                        {"number": number, "repository": {"nameWithOwner": repo}}
                        for repo, number in closing_issues
                    ]
                },
            }
            payload = {"data": {"repository": {"pullRequest": pull_request}}}
        elif command[:3] == ["gh", "issue", "view"]:
            assert command[4:6] == ["--repo", "owner/repo"]
            payload = issues[command[3]]
        else:
            pytest.fail(f"Unexpected command: {command}")
        return subprocess.CompletedProcess(
            command, returncode=0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert workdash_main(["branchinfo"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "PR: Implement renderer https://github.com/owner/repo/pull/5 ✓?",
        *expected_issues,
    ]


def test_branch_context_uses_configured_push_remote_over_base_tracking(tmp_path):
    from unittest.mock import AsyncMock

    _make_repo_with_origin(tmp_path, upstream=False)
    for args in (
        ["remote", "add", "fork", "https://github.com/contributor/repo.git"],
        ["branch", "--set-upstream-to=origin/main", "feature"],
        ["config", "branch.feature.pushRemote", "fork"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    github = AsyncMock()
    github.open_branch_pull_request.return_value = None
    context = branchinfo.BranchContext.read(tmp_path, "origin/main", branchinfo.GitHelper())
    asyncio.run(context.resolve_pull_request(github))
    assert github.open_branch_pull_request.await_args_list[0].kwargs["head_owner"] == "contributor"


def test_branch_context_finds_renamed_fork_tracking_branch(tmp_path):
    from unittest.mock import AsyncMock

    head_sha = _make_repo_with_origin(tmp_path, upstream=False)
    for args in (
        ["remote", "add", "fork", "https://github.com/contributor/repo.git"],
        ["update-ref", "refs/remotes/fork/feature", "HEAD"],
        ["switch", "-qc", "local-review", "--track", "fork/feature"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    from unittest.mock import Mock

    github = AsyncMock()
    pr = Mock(number=7)
    github.open_branch_pull_request.side_effect = [None, pr]
    github.branch_ci_and_closing_issues.return_value = (None, None, False, [])
    context = branchinfo.BranchContext.read(tmp_path, "origin/main", branchinfo.GitHelper())
    resolved = asyncio.run(context.resolve_pull_request(github))
    assert resolved.pull_request is pr
    assert any(
        call.args == ("owner/repo", "feature")
        and call.kwargs
        == {"base_branch": "main", "head_owner": "contributor", "expected_head_sha": head_sha}
        for call in github.open_branch_pull_request.await_args_list
    )
