import asyncio
import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import UTC, datetime
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

import workdash.github_client as github_client_module
from gh_create_fake import fake_gh_create_run as _fake_gh_create_run
from gh_work_state_fake import install_fake_github, todo_body
from workdash.github_client import (
    GitHubClient,
    ParsedGitHubItemURL,
    TransientFetchError,
    parse_github_item_url,
)
from workdash.models import WorkItem, WorkItemKind, WorkItemType


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://github.com/owner/repo/pull/123",
            ParsedGitHubItemURL(
                repo="owner/repo",
                number=123,
                item_type=WorkItemType.PR,
                canonical_url="https://github.com/owner/repo/pull/123",
            ),
        ),
        (
            "https://github.com/owner/repo/issues/7",
            ParsedGitHubItemURL(
                repo="owner/repo",
                number=7,
                item_type=WorkItemType.ISSUE,
                canonical_url="https://github.com/owner/repo/issues/7",
            ),
        ),
        (
            "http://github.com/owner/repo/pull/8/files",
            ParsedGitHubItemURL(
                repo="owner/repo",
                number=8,
                item_type=WorkItemType.PR,
                canonical_url="https://github.com/owner/repo/pull/8",
            ),
        ),
        (
            "https://www.github.com/owner/repo/issues/9?foo=bar#diff",
            ParsedGitHubItemURL(
                repo="owner/repo",
                number=9,
                item_type=WorkItemType.ISSUE,
                canonical_url="https://github.com/owner/repo/issues/9",
            ),
        ),
    ],
)
def test_parse_github_item_url_accepts_pr_and_issue_variants(
    url: str, expected: ParsedGitHubItemURL
) -> None:
    assert parse_github_item_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "not a url",
        "ftp://github.com/owner/repo/pull/1",
        "https://gitlab.com/owner/repo/pull/1",
        "https://github.com/owner/pull/1",  # missing repo segment
        "https://github.com/owner/repo/discussions/1",
        "https://github.com/owner/repo/pull/",
        "https://github.com/owner/repo/pull/abc",
    ],
)
def test_parse_github_item_url_rejects_invalid_inputs(url: str) -> None:
    assert parse_github_item_url(url) is None


@pytest.mark.parametrize("variable", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_download_release_sends_token_authorization_header(monkeypatch, variable) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv(variable, "test-token")
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b"payload"
    open_request = MagicMock(return_value=response)
    monkeypatch.setattr(urllib.request, "urlopen", open_request)

    assert GitHubClient().download_release("https://api.github.com/example") == b"payload"

    request = open_request.call_args.args[0]
    assert isinstance(request, urllib.request.Request)
    assert request.full_url == "https://api.github.com/example"
    assert request.get_header("Authorization") == "Bearer test-token"
    assert open_request.call_args.kwargs == {
        "timeout": github_client_module._RELEASE_SOCKET_TIMEOUT_SECONDS
    }


def test_download_release_without_token_uses_plain_url(monkeypatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b"payload"
    open_request = MagicMock(return_value=response)
    monkeypatch.setattr(urllib.request, "urlopen", open_request)

    assert GitHubClient().download_release("https://example.test/file") == b"payload"

    assert open_request.call_args.args[0] == "https://example.test/file"
    assert open_request.call_args.kwargs == {
        "timeout": github_client_module._RELEASE_SOCKET_TIMEOUT_SECONDS
    }


@pytest.mark.parametrize("method", ["squash", "merge", "rebase"])
def test_merge_pull_request_uses_a_repository_enabled_method(monkeypatch, method) -> None:
    settings = {
        "allow_squash_merge": method == "squash",
        "allow_merge_commit": method == "merge",
        "allow_rebase_merge": method == "rebase",
    }
    run_gh = MagicMock(return_value=json.dumps(settings))
    monkeypatch.setattr("workdash.github_client._run_gh", run_gh)
    GitHubClient().merge_pull_request("owner/repo", 42, "head")
    assert run_gh.call_args_list[0].args[0] == ["gh", "api", "repos/owner/repo"]
    assert run_gh.call_args_list[1].args[0] == [
        "gh",
        "api",
        "--method",
        "PUT",
        "repos/owner/repo/pulls/42/merge",
        "-f",
        f"merge_method={method}",
        "-f",
        "sha=head",
    ]


@pytest.mark.parametrize(
    ("message", "conflict"),
    [
        ("gh: Pull Request is not mergeable (HTTP 405)", True),
        ("Resource not accessible by integration", False),
    ],
)
def test_merge_pull_request_distinguishes_conflict_from_other_failures(
    monkeypatch, message, conflict
) -> None:
    from workdash.github_client import MergeConflictError

    settings = json.dumps({"allow_squash_merge": True})
    monkeypatch.setattr(
        "workdash.github_client._run_gh",
        MagicMock(side_effect=[settings, RuntimeError(message), json.dumps({"mergeable": False})]),
    )
    with pytest.raises(MergeConflictError if conflict else RuntimeError) as error:
        GitHubClient().merge_pull_request("owner/repo", 42, "head")
    assert isinstance(error.value, MergeConflictError) is conflict
    assert message in str(error.value)


@pytest.mark.parametrize("mergeable", [False, True, None])
def test_merge_pull_request_rechecks_unknown_mergeability(monkeypatch, mergeable) -> None:
    from workdash.github_client import MergeConflictError

    message = "gh: Pull Request is not mergeable (HTTP 405)"
    run_gh = MagicMock(
        side_effect=[
            json.dumps({"allow_squash_merge": True}),
            RuntimeError(message),
            json.dumps({"mergeable": None}),
            json.dumps({"mergeable": mergeable}),
        ]
    )
    monkeypatch.setattr("workdash.github_client._run_gh", run_gh)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)
    with pytest.raises(RuntimeError) as error:
        GitHubClient().merge_pull_request("owner/repo", 42, "head")
    assert isinstance(error.value, MergeConflictError) is (mergeable is False)
    assert message in str(error.value)
    assert run_gh.call_count == 4


def test_merge_pull_request_does_not_treat_protection_failure_as_conflict(monkeypatch) -> None:
    settings = json.dumps({"allow_squash_merge": True})
    message = "gh: Pull Request is not mergeable (HTTP 405)"
    monkeypatch.setattr(
        "workdash.github_client._run_gh",
        MagicMock(side_effect=[settings, RuntimeError(message), json.dumps({"mergeable": True})]),
    )
    from workdash.github_client import MergeConflictError

    with pytest.raises(RuntimeError) as error:
        GitHubClient().merge_pull_request("owner/repo", 42, "head")
    assert not isinstance(error.value, MergeConflictError)


def _authored_search_stdout(nodes: list[dict[str, object]] | None = None) -> str:
    """Return a ``gh search prs`` response for authored pull requests."""

    return json.dumps(nodes or [])


def test_list_open_authored_prs_returns_open_prs_including_drafts_and_forks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_commands: list[list[str]] = []

    def fake_run(*args, **kwargs):
        command = args[0]
        captured_commands.append(command)
        if command[:3] == ["gh", "search", "prs"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=_authored_search_stdout(
                    [
                        {
                            "id": "A",
                            "number": 10,
                            "title": "draft pr",
                            "url": "https://example.com/pull/10",
                            "createdAt": "2026-02-01T00:00:00Z",
                            "updatedAt": "2026-02-02T00:00:00Z",
                            "isDraft": True,
                            "repository": {"nameWithOwner": "someone/fork-repo"},
                        },
                        {
                            "id": "B",
                            "number": 11,
                            "title": "ready pr",
                            "url": "https://example.com/pull/11",
                            "createdAt": "2026-02-03T00:00:00Z",
                            "updatedAt": "2026-02-04T00:00:00Z",
                            "isDraft": False,
                            "repository": {"nameWithOwner": "upstream/main-repo"},
                        },
                    ]
                ),
                stderr="",
            )
        if command[:3] == ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=json.dumps(
                    {
                        "data": {
                            "p0": {
                                "pullRequest": {
                                    "commits": {
                                        "nodes": [
                                            {"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}
                                        ]
                                    },
                                    "reviewDecision": "APPROVED",
                                    "reviewRequests": {"totalCount": 0},
                                    "reviewThreads": {"nodes": [{"isResolved": True}]},
                                }
                            },
                            "p1": {
                                "pullRequest": {
                                    "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]},
                                    "reviewDecision": None,
                                    "reviewRequests": {"totalCount": 1},
                                    "reviewThreads": {
                                        "nodes": [{"isResolved": True}, {"isResolved": False}]
                                    },
                                }
                            },
                        }
                    }
                ),
                stderr="",
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = GitHubClient().list_open_authored_prs("testuser")

    search_command, ci_command = captured_commands
    assert search_command == [
        "gh",
        "search",
        "prs",
        "--author",
        "testuser",
        "--state",
        "open",
        "--limit",
        "100",
        "--json",
        "id,number,title,url,createdAt,updatedAt,isDraft,repository",
    ]
    assert "number: 10" in ci_command[4]
    assert "number: 11" in ci_command[4]
    assert "statusCheckRollup { state }" in ci_command[4]
    assert "reviewThreads(first: 100) { nodes { isResolved } }" in ci_command[4]
    assert ci_command[4].count("{") == ci_command[4].count("}")
    assert result == [
        {
            "id": "A",
            "repo": "someone/fork-repo",
            "number": 10,
            "title": "draft pr",
            "url": "https://example.com/pull/10",
            "created_at": "2026-02-01T00:00:00Z",
            "updated_at": "2026-02-02T00:00:00Z",
            "is_draft": True,
            "ci_state": "SUCCESS",
            "review_decision": "APPROVED",
            "review_requested": False,
            "has_unresolved_comments": False,
        },
        {
            "id": "B",
            "repo": "upstream/main-repo",
            "number": 11,
            "title": "ready pr",
            "url": "https://example.com/pull/11",
            "created_at": "2026-02-03T00:00:00Z",
            "updated_at": "2026-02-04T00:00:00Z",
            "is_draft": False,
            "ci_state": None,
            "review_decision": None,
            "review_requested": True,
            "has_unresolved_comments": True,
        },
    ]


@pytest.mark.parametrize(
    "error_message",
    [
        "Resource protected by organization SAML enforcement.",
        "Could not resolve to a Repository with the name 'protected-org/private'.",
    ],
)
def test_list_open_authored_prs_skips_only_an_attributed_inaccessible_pr(
    monkeypatch: pytest.MonkeyPatch, error_message: str
) -> None:
    progress_messages: list[str] = []

    def fake_run(*args, **kwargs):
        command = args[0]
        if command[:3] == ["gh", "search", "prs"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=_authored_search_stdout(
                    [
                        {
                            "id": "PRIVATE",
                            "number": 10,
                            "title": "private",
                            "url": "https://github.com/protected-org/private/pull/10",
                            "createdAt": "2026-02-01T00:00:00Z",
                            "updatedAt": "2026-02-02T00:00:00Z",
                            "isDraft": False,
                            "repository": {"nameWithOwner": "protected-org/private"},
                        },
                        {
                            "id": "PUBLIC",
                            "number": 11,
                            "title": "public",
                            "url": "https://github.com/owner/repo/pull/11",
                            "createdAt": "2026-02-03T00:00:00Z",
                            "updatedAt": "2026-02-04T00:00:00Z",
                            "isDraft": False,
                            "repository": {"nameWithOwner": "owner/repo"},
                        },
                    ]
                ),
                stderr="",
            )
        if command[:3] == ["gh", "api", "graphql"]:
            payload = {
                "data": {
                    "p0": None,
                    "p1": {
                        "pullRequest": {
                            "commits": {
                                "nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]
                            }
                        }
                    },
                },
                "errors": [{"path": ["p0"], "message": error_message}],
            }
            raise subprocess.CalledProcessError(
                1, command, output=json.dumps(payload), stderr=error_message
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = GitHubClient().list_open_authored_prs(
        "testuser", progress_callback=progress_messages.append
    )

    assert [(item["repo"], item["number"], item["ci_state"]) for item in result] == [
        ("owner/repo", 11, "SUCCESS")
    ]
    assert progress_messages == [
        f"Warning: skipped authored pull request protected-org/private#10: {error_message}"
    ]


def test_list_open_authored_prs_surfaces_unrelated_ci_lookup_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        command = args[0]
        if command[:3] == ["gh", "search", "prs"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=_authored_search_stdout(
                    [
                        {
                            "id": "A",
                            "number": 10,
                            "title": "authored",
                            "url": "https://github.com/owner/repo/pull/10",
                            "createdAt": "2026-02-01T00:00:00Z",
                            "updatedAt": "2026-02-02T00:00:00Z",
                            "isDraft": False,
                            "repository": {"nameWithOwner": "owner/repo"},
                        }
                    ]
                ),
                stderr="",
            )
        if command[:3] == ["gh", "api", "graphql"]:
            payload = {
                "data": {"p0": None},
                "errors": [{"path": ["p0"], "message": "Something went wrong."}],
            }
            raise subprocess.CalledProcessError(
                1, command, output=json.dumps(payload), stderr="Something went wrong."
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match=r"\(owner/repo#10\): Something went wrong"):
        GitHubClient().list_open_authored_prs("testuser")


def test_list_open_authored_prs_rejects_partial_ci_responses_without_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        command = args[0]
        if command[:3] == ["gh", "search", "prs"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=_authored_search_stdout(
                    [
                        {
                            "id": "A",
                            "number": 10,
                            "title": "authored",
                            "url": "https://github.com/owner/repo/pull/10",
                            "createdAt": "2026-02-01T00:00:00Z",
                            "updatedAt": "2026-02-02T00:00:00Z",
                            "isDraft": False,
                            "repository": {"nameWithOwner": "owner/repo"},
                        }
                    ]
                ),
                stderr="",
            )
        if command[:3] == ["gh", "api", "graphql"]:
            raise subprocess.CalledProcessError(
                1,
                command,
                output='{"message":"Bad credentials","status":"401"}',
                stderr="Bad credentials",
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Bad credentials"):
        GitHubClient().list_open_authored_prs("testuser")


def test_list_open_authored_prs_rejects_ci_response_missing_authored_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    progress_messages: list[str] = []

    def fake_run(*args, **kwargs):
        command = args[0]
        if command[:3] == ["gh", "search", "prs"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=_authored_search_stdout(
                    [
                        {
                            "id": "A",
                            "number": 10,
                            "title": "authored",
                            "url": "https://github.com/owner/repo/pull/10",
                            "createdAt": "2026-02-01T00:00:00Z",
                            "updatedAt": "2026-02-02T00:00:00Z",
                            "isDraft": False,
                            "repository": {"nameWithOwner": "owner/repo"},
                        }
                    ]
                ),
                stderr="",
            )
        if command[:3] == ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=json.dumps({"data": {}}),
                stderr="",
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(
        RuntimeError,
        match="Invalid gh authored PR CI payload for owner/repo#10: expected an object",
    ):
        GitHubClient().list_open_authored_prs(
            "testuser", progress_callback=progress_messages.append
        )

    assert progress_messages == []


def test_list_open_authored_prs_accepts_custom_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*args, **kwargs):
        captured["command"] = args[0]
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=_authored_search_stdout(),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = GitHubClient().list_open_authored_prs(author_login="octocat")

    assert result == []
    assert captured["command"] == [
        "gh",
        "search",
        "prs",
        "--author",
        "octocat",
        "--state",
        "open",
        "--limit",
        "100",
        "--json",
        "id,number,title,url,createdAt,updatedAt,isDraft,repository",
    ]


def test_list_open_authored_prs_raises_clear_error_when_gh_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="gh CLI is not installed or not on PATH"):
        GitHubClient().list_open_authored_prs("testuser")


def test_list_open_authored_prs_raises_clear_error_when_gh_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args[0],
            stderr="authentication failed",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(
        RuntimeError, match="Failed to list open authored PRs for 'testuser' via gh"
    ):
        GitHubClient().list_open_authored_prs("testuser")


def test_list_open_authored_prs_surfaces_transient_ci_lookup_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ci_attempts = 0

    def fake_run(*args, **kwargs):
        nonlocal ci_attempts
        command = args[0]
        if command[:3] == ["gh", "search", "prs"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=_authored_search_stdout(
                    [
                        {
                            "id": "A",
                            "number": 10,
                            "title": "authored",
                            "url": "https://github.com/owner/repo/pull/10",
                            "createdAt": "2026-02-01T00:00:00Z",
                            "updatedAt": "2026-02-02T00:00:00Z",
                            "isDraft": False,
                            "repository": {"nameWithOwner": "owner/repo"},
                        }
                    ]
                ),
                stderr="",
            )
        if command[:3] == ["gh", "api", "graphql"]:
            ci_attempts += 1
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=command,
                stderr="non-200 OK status code: 504 Gateway Timeout",
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)

    with pytest.raises(TransientFetchError, match="504 Gateway Timeout"):
        GitHubClient().list_open_authored_prs("testuser")
    assert ci_attempts == 7


def test_list_open_authored_prs_raises_clear_error_for_bad_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout="{not valid json",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to parse gh authored PR JSON"):
        GitHubClient().list_open_authored_prs("testuser")


def test_list_open_authored_prs_raises_error_for_invalid_payload_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=_authored_search_stdout([{"id": "A", "number": "not-an-int"}]),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="entry 0 has missing or invalid repository"):
        GitHubClient().list_open_authored_prs("testuser")


def _review_search_pr(number, *, repo="owner/repo", updated_at="2026-02-05T00:00:00Z"):
    return {
        "id": f"P{number}",
        "repository": {"nameWithOwner": repo},
        "number": number,
        "title": f"PR {number}",
        "url": f"https://github.com/{repo}/pull/{number}",
        "createdAt": "2026-02-01T00:00:00Z",
        "updatedAt": updated_at,
        "isDraft": False,
    }


def test_list_actionable_review_prs_keeps_direct_requests_without_a_lookup(monkeypatch):
    row = _review_search_pr(42)
    gh = MagicMock(
        side_effect=[
            subprocess.CompletedProcess([], 0, stdout=json.dumps([row]), stderr=""),
            subprocess.CompletedProcess([], 0, stdout=json.dumps([row]), stderr=""),
        ]
    )
    monkeypatch.setattr(subprocess, "run", gh)
    progress = []

    items, suppressed = GitHubClient().list_actionable_review_prs(
        "octocat", [], progress_callback=progress.append
    )

    assert [(item.kind, item.repo, item.number, item.updated_at) for item in items] == [
        (WorkItemKind.REVIEW_REQUESTED_PR, "owner/repo", 42, datetime(2026, 2, 5, tzinfo=UTC))
    ]
    assert suppressed == set()
    search_options = [
        "--state",
        "open",
        "--limit",
        "100",
        "--json",
        "id,number,title,url,createdAt,updatedAt,isDraft,repository",
    ]
    recent_first = ["--sort", "updated", "--order", "desc"]
    assert [call.args[0] for call in gh.call_args_list] == [
        ["gh", "search", "prs", "user-review-requested:octocat", *recent_first, *search_options],
        ["gh", "search", "prs", "--reviewed-by", "octocat", *recent_first, *search_options],
    ]
    assert progress == [
        "Fetching open review-requested pull requests...",
        "Fetched 1 open review-requested pull request(s).",
        "Fetching open reviewed pull requests...",
        "Fetched 1 open reviewed pull request(s).",
    ]


@pytest.mark.parametrize("relationship", ["review-requested", "reviewed"])
def test_list_actionable_review_prs_raises_clear_search_error(monkeypatch, relationship):
    def run(command, **kwargs):
        if command[3] == "--reviewed-by" or relationship == "review-requested":
            raise subprocess.CalledProcessError(1, command, stderr="authentication failed")
        return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(
        RuntimeError, match=f"Failed to list open {relationship} PRs for 'testuser' via gh"
    ):
        GitHubClient().list_actionable_review_prs("testuser", [])


@pytest.mark.parametrize("overflow", [False, True], ids=["full-page", "tracked-overflow"])
def test_list_actionable_review_prs_batches_and_filters_by_reviewer(
    monkeypatch: pytest.MonkeyPatch, overflow: bool
) -> None:
    batches = []

    def fake_run(command, **kwargs):
        if command[:3] == ["gh", "search", "prs"]:
            rows = (
                [_review_search_pr(n) for n in range(1, 101)]
                if command[3] == "--reviewed-by"
                else []
            )
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(rows), stderr="")
        if command[:2] == ["gh", "api"] and command[2].startswith("search/issues?"):
            assert parse_qs(urlsplit(command[2]).query)["page"] == ["2"]
            return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
        assert command[:4] == ["gh", "api", "graphql", "-f"]
        query = command[4]
        pulls = re.findall(
            r'(p\d+): repository\(owner: "owner", name: "repo"\) '
            r"\{ pullRequest\(number: (\d+)\)",
            query,
        )
        batches.append([int(number) for _, number in pulls])
        filters = re.findall(
            r'reviews\(author: "configured-user", states: \[([^\]]+)\], '
            r"last: 1\) \{ nodes \{ submittedAt \} \}",
            query,
        )
        assert len(filters) == len(pulls)
        # GitHub keeps the dismissed approval's original submission time.
        submitted_reviews = [
            ("APPROVED", "2026-02-04T00:00:00Z"),
            ("DISMISSED", "2026-02-05T01:00:00+01:00"),
            ("COMMENTED", "2026-02-06T00:00:00Z"),
        ]
        reviews_by_number = {"100": submitted_reviews, "101": submitted_reviews[:1]}
        data = {}
        for (alias, number), states in zip(pulls, filters, strict=True):
            reviews = reviews_by_number.get(number, [])
            nodes = [
                {"submittedAt": submitted_at}
                for state, submitted_at in reviews
                if state in states.split(", ")
            ][-1:]
            data[alias] = {"pullRequest": {"reviews": {"nodes": nodes}}}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"data": data}), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    tracked = (
        [
            WorkItem(
                kind=WorkItemKind.TRACKED_PR,
                item_type=WorkItemType.PR,
                repo="owner/repo",
                number=101,
                title="PR 101",
                url="https://github.com/owner/repo/pull/101",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
                updated_at=datetime(2026, 2, 5, tzinfo=UTC),
            )
        ]
        if overflow
        else []
    )
    items, suppressed = GitHubClient().list_actionable_review_prs("configured-user", tracked)

    assert [(item.kind, item.number) for item in items] == (
        [(WorkItemKind.REVIEW_REQUESTED_PR, 101)] if overflow else []
    )
    assert suppressed == {(WorkItemType.PR, "owner/repo", 100)}
    assert batches == ([list(range(1, 101)), [101]] if overflow else [list(range(1, 101))])


@pytest.mark.parametrize(
    ("error_type", "message", "path", "unavailable"),
    [
        (
            "NOT_FOUND",
            "Could not resolve to a PullRequest with the number of 1.",
            ["p0", "pullRequest"],
            {"pullRequest": None},
        ),
        (
            "FORBIDDEN",
            "Resource protected by organization SAML enforcement.",
            ["p0"],
            None,
        ),
    ],
)
def test_list_actionable_review_prs_keeps_available_pr_from_partial_response(
    monkeypatch, error_type, message, path, unavailable
):
    payload = {
        "data": {
            "p0": unavailable,
            "p1": {
                "pullRequest": {"reviews": {"nodes": [{"submittedAt": "2026-02-05T00:00:00Z"}]}}
            },
        },
        "errors": [{"type": error_type, "message": message, "path": path}],
    }
    gh = MagicMock(
        side_effect=subprocess.CalledProcessError(
            1, ["gh", "api", "graphql"], output=json.dumps(payload), stderr=f"gh: {message}"
        )
    )

    def run(command, **kwargs):
        if command[:3] == ["gh", "search", "prs"]:
            rows = (
                [
                    _review_search_pr(1),
                    _review_search_pr(2, repo="other/repo", updated_at="2026-02-06T00:00:00Z"),
                ]
                if command[3] == "--reviewed-by"
                else []
            )
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(rows), stderr="")
        return gh(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    items, suppressed = GitHubClient().list_actionable_review_prs("testuser", [])

    assert [(item.repo, item.number) for item in items] == [("other/repo", 2)]
    assert suppressed == set()
    gh.assert_called_once()


def test_list_actionable_review_prs_reports_whole_query_failure(monkeypatch):
    gh = MagicMock(
        side_effect=subprocess.CalledProcessError(
            1,
            ["gh", "api", "graphql"],
            output=json.dumps({"errors": [{"message": "Bad credentials"}]}),
            stderr="gh: Bad credentials",
        )
    )

    def run(command, **kwargs):
        if command[:3] == ["gh", "search", "prs"]:
            rows = [_review_search_pr(1)] if command[3] == "--reviewed-by" else []
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(rows), stderr="")
        return gh(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError, match=r"latest reviews for owner/repo#1.*Bad credentials"):
        GitHubClient().list_actionable_review_prs("testuser", [])


@pytest.mark.parametrize(
    ("nodes", "error"),
    [(None, "Invalid gh payload"), ([{"submittedAt": "2026-02-05"}], "timezone offset")],
)
def test_list_actionable_review_prs_rejects_malformed_results(monkeypatch, nodes, error):
    def run(command, **kwargs):
        if command[:3] == ["gh", "search", "prs"]:
            payload = [_review_search_pr(1)] if command[3] == "--reviewed-by" else []
        else:
            payload = {"data": {"p0": {"pullRequest": {"reviews": {"nodes": nodes}}}}}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError, match=error):
        GitHubClient().list_actionable_review_prs("testuser", [])


def test_fetch_linked_issues_reads_every_pull_request_in_one_graphql_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_commands: list[list[str]] = []

    def fake_run(*args, **kwargs):
        command = args[0]
        captured_commands.append(command)
        if command[:3] == ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=json.dumps(
                    {
                        "data": {
                            "p0": {
                                "pullRequest": {
                                    "closingIssuesReferences": {
                                        "nodes": [
                                            {
                                                "number": 41999,
                                                "repository": {
                                                    "nameWithOwner": "posit-dev/connect"
                                                },
                                            },
                                            # Every closing issue is reported,
                                            # including one in another repository.
                                            {
                                                "number": 41830,
                                                "repository": {
                                                    "nameWithOwner": "posit-dev/planning"
                                                },
                                            },
                                        ]
                                    }
                                }
                            },
                            "p1": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}},
                        }
                    }
                ),
                stderr="",
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = GitHubClient().fetch_linked_issues([("posit-dev/connect", 42149), ("owner/repo", 7)])

    assert result == {
        ("posit-dev/connect", 42149): [
            ("posit-dev/connect", 41999),
            ("posit-dev/planning", 41830),
        ]
    }
    # Every pull request is asked for in one aliased document.
    assert len(captured_commands) == 1
    query = captured_commands[0][4]
    assert query.startswith("query={ p0: ")
    assert 'p0: repository(owner: "posit-dev", name: "connect")' in query
    assert "pullRequest(number: 42149)" in query
    assert 'p1: repository(owner: "owner", name: "repo")' in query
    assert "pullRequest(number: 7)" in query
    assert (
        "closingIssuesReferences(first: 5) { nodes { number repository { nameWithOwner } } }"
        in query
    )


def test_fetch_linked_issues_asks_gh_nothing_when_there_are_no_pull_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        raise AssertionError(f"Unexpected command: {args[0]}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert GitHubClient().fetch_linked_issues([]) == {}


@pytest.mark.parametrize(
    ("error_type", "skip_error", "expected_fragment"),
    [
        (
            "FORBIDDEN",
            "GraphQL: Resource protected by organization SAML enforcement. "
            "You must grant your OAuth token access to this organization.",
            "SAML enforcement",
        ),
        (
            "NOT_FOUND",
            "Could not resolve to a Repository with the name 'protected-org/protected-repo'.",
            "Could not resolve to a Repository",
        ),
    ],
)
def test_fetch_linked_issues_warns_and_skips_an_unreachable_pull_request(
    monkeypatch: pytest.MonkeyPatch,
    error_type: str,
    skip_error: str,
    expected_fragment: str,
) -> None:
    warnings: list[str] = []

    def fake_run(*args, **kwargs):
        command = args[0]
        if command[:3] == ["gh", "api", "graphql"]:
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=command,
                output=json.dumps(
                    {
                        "data": {
                            "p0": None,
                            "p1": {
                                "pullRequest": {
                                    "closingIssuesReferences": {
                                        "nodes": [
                                            {
                                                "number": 12,
                                                "repository": {"nameWithOwner": "owner/repo"},
                                            }
                                        ]
                                    }
                                }
                            },
                        },
                        "errors": [{"type": error_type, "path": ["p0"], "message": skip_error}],
                    }
                ),
                stderr=skip_error,
            )
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = GitHubClient().fetch_linked_issues(
        [("protected-org/protected-repo", 860), ("owner/repo", 42)],
        progress_callback=warnings.append,
    )

    # The denied pull request has no linked issue, so it never redirects a
    # worktree or hides an issue row.
    assert result == {("owner/repo", 42): [("owner/repo", 12)]}
    assert any(
        "Warning: skipped linked issue lookup for protected-org/protected-repo#860" in warning
        and expected_fragment in warning
        for warning in warnings
    )


def test_fetch_linked_issues_reraises_a_non_authorization_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[str] = []

    def fake_run(*args, **kwargs):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args[0],
            stderr="permission denied",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="permission denied"):
        GitHubClient().fetch_linked_issues(
            [("owner/repo", 42)],
            progress_callback=warnings.append,
        )

    assert not any("Warning: skipped linked issue lookup" in warning for warning in warnings)


def test_fetch_linked_issues_for_pull_request_lists_the_issues_it_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        command = args[0]
        assert command[:3] == ["gh", "api", "graphql"]
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout=json.dumps(
                {
                    "data": {
                        "p0": {
                            "pullRequest": {
                                "closingIssuesReferences": {
                                    "nodes": [
                                        {
                                            "number": 41830,
                                            "repository": {"nameWithOwner": "other/repo"},
                                        }
                                    ]
                                }
                            }
                        }
                    }
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert GitHubClient().fetch_linked_issues_for_pull_request("owner/repo", 42) == [
        ("other/repo", 41830)
    ]


def test_fetch_linked_issues_for_pull_request_returns_nothing_when_it_closes_no_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps(
                {"data": {"p0": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}}
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert GitHubClient().fetch_linked_issues_for_pull_request("owner/repo", 42) == []


@pytest.mark.parametrize(
    "skip_error",
    [
        "GraphQL: Resource protected by organization SAML enforcement. "
        "You must grant your OAuth token access to this organization.",
        "Could not resolve to a Repository with the name 'owner/repo'.",
    ],
)
def test_fetch_linked_issues_for_pull_request_raises_the_reason_github_denied_it(
    monkeypatch: pytest.MonkeyPatch, skip_error: str
) -> None:
    def fake_run(*args, **kwargs):
        command = args[0]
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=command,
            output=json.dumps(
                {
                    "data": {"p0": None},
                    "errors": [{"path": ["p0"], "message": skip_error}],
                }
            ),
            stderr=skip_error,
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError) as raised:
        GitHubClient().fetch_linked_issues_for_pull_request("owner/repo", 42)

    assert str(raised.value) == skip_error


def test_list_actionable_review_prs_fetches_older_reviewed_search_hits(monkeypatch):
    pages = []

    def run(command, **kwargs):
        if command[:3] == ["gh", "search", "prs"]:
            if command[3] == "--reviewed-by":
                payload = [_review_search_pr(n) for n in range(1, 101)]
            else:
                payload = [_review_search_pr(999, updated_at="2026-02-02T00:00:00Z")]
        elif command[:2] == ["gh", "api"] and urlsplit(command[2]).path == "search/issues":
            params = parse_qs(urlsplit(command[2]).query)
            assert params == {
                "q": ["reviewed-by:configured-user state:open type:pr"],
                "sort": ["updated"],
                "order": ["desc"],
                "per_page": ["100"],
                "page": ["2"],
            }
            assert "--jq" in command
            pages.append(params["page"][0])
            payload = [_review_search_pr(101, updated_at="2026-02-04T00:00:00Z")]
        else:
            assert command[:4] == ["gh", "api", "graphql", "-f"]
            data = {}
            for alias, number in re.findall(
                r"(p\d+): repository[^}]+pullRequest\(number: (\d+)\)", command[4]
            ):
                submitted_at = "2026-02-05T00:00:00Z" if number == "1" else "2026-02-03T00:00:00Z"
                data[alias] = {
                    "pullRequest": {"reviews": {"nodes": [{"submittedAt": submitted_at}]}}
                }
            payload = {"data": data}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    items, suppressed = GitHubClient().list_actionable_review_prs("configured-user", [])

    assert [item.number for item in items] == [999, *range(2, 102)]
    assert pages == ["2"]
    assert suppressed == {(WorkItemType.PR, "owner/repo", 1)}


@pytest.mark.parametrize("possibly_truncated", [False, True])
def test_list_actionable_review_prs_checks_tracked_prs_when_reviewed_search_fills(
    monkeypatch, possibly_truncated
):
    monkeypatch.setattr(github_client_module, "_ITEMS_FETCH_LIMIT", 2)
    checked = []

    def run(command, **kwargs):
        if command[3] == "user-review-requested:configured-user":
            payload = [_review_search_pr(4)]
        elif command[3:5] == ["--reviewed-by", "configured-user"]:
            payload = [_review_search_pr(5)]
            if possibly_truncated:
                payload.append(_review_search_pr(6))
        elif command[2].startswith("search/issues?"):
            payload = []
        else:
            assert command[:4] == ["gh", "api", "graphql", "-f"]
            assert "reviewRequests" not in command[4]
            times = {1: "2026-02-04T00:00:00Z", 2: "2026-02-05T00:00:00Z"}
            data = {}
            for alias, number in re.findall(
                r"(p\d+): repository[^}]+pullRequest\(number: (\d+)\)", command[4]
            ):
                n = int(number)
                checked.append(n)
                nodes = [{"submittedAt": times[n]}] if n in times else []
                data[alias] = {"pullRequest": {"reviews": {"nodes": nodes}}}
            payload = {"data": data}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    tracked = [
        WorkItem(
            kind=WorkItemKind.TRACKED_PR,
            item_type=WorkItemType.PR,
            repo="owner/repo",
            number=n,
            title=f"PR {n}",
            url=f"https://github.com/owner/repo/pull/{n}",
            created_at=datetime(2026, 2, 1, tzinfo=UTC),
            updated_at=datetime(2026, 2, 5, tzinfo=UTC),
        )
        for n in range(1, 5)
    ]

    items, suppressed = GitHubClient().list_actionable_review_prs("configured-user", tracked)

    if possibly_truncated:
        assert [item.number for item in items] == [4, 1]
        assert suppressed == {(WorkItemType.PR, "owner/repo", 2)}
        assert checked == [5, 6, 1, 2, 3]
    else:
        assert [item.number for item in items] == [4]
        assert suppressed == set()
        assert checked == [5]
    assert all(item.kind == WorkItemKind.REVIEW_REQUESTED_PR for item in items)


def _tracked_pr_node(
    number: int, *, repo: str = "owner/repo-one", state: str = "OPEN", **overrides: object
) -> dict[str, object]:
    node: dict[str, object] = {
        "__typename": "PullRequest",
        "id": f"PR-{number}",
        "number": number,
        "title": f"pr {number}",
        "url": f"https://example.com/pull/{number}",
        "createdAt": "2026-02-20T00:00:00Z",
        "updatedAt": "2026-02-21T00:00:00Z",
        "state": state,
        "repository": {"nameWithOwner": repo},
    }
    node.update(overrides)
    return node


def _tracked_issue_node(
    number: int, *, repo: str = "owner/repo-one", state: str = "OPEN", **overrides: object
) -> dict[str, object]:
    node: dict[str, object] = {
        "__typename": "Issue",
        "subIssuesSummary": {"total": 0},
        "id": f"ISSUE-{number}",
        "number": number,
        "title": f"issue {number}",
        "url": f"https://example.com/issues/{number}",
        "createdAt": "2026-02-20T00:00:00Z",
        "updatedAt": "2026-02-21T00:00:00Z",
        "state": state,
        "repository": {"nameWithOwner": repo},
    }
    node.update(overrides)
    return node


def _tracked_search_response(nodes: list[dict[str, object]]) -> dict[str, object]:
    return {"nodes": nodes}


def test_list_recent_tracked_items_returns_issue_and_pr_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_commands: list[list[str]] = []

    def fake_run(*args, **kwargs):
        command = args[0]
        captured_commands.append(command)
        assert command[:3] == ["gh", "api", "graphql"]
        assert command[4] == (
            "query={ tracked: search(type: ISSUE, first: 100, "
            'query: "is:open sort:updated-desc user:owner") '
            "{ nodes { __typename "
            "... on PullRequest { id number title url createdAt updatedAt state "
            "repository { nameWithOwner } } "
            "... on Issue { id number title url createdAt updatedAt state "
            "repository { nameWithOwner } subIssuesSummary { total } } } } }"
        )
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout=json.dumps(
                {
                    "data": {
                        "tracked": _tracked_search_response(
                            [
                                _tracked_issue_node(1, subIssuesSummary={"total": 3}),
                                _tracked_pr_node(2),
                            ]
                        )
                    }
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = GitHubClient().list_recent_tracked_items("user:owner")

    assert len(captured_commands) == 1
    assert result == [
        {
            "id": "ISSUE-1",
            "repo": "owner/repo-one",
            "number": 1,
            "title": "issue 1",
            "url": "https://example.com/issues/1",
            "created_at": "2026-02-20T00:00:00Z",
            "updated_at": "2026-02-21T00:00:00Z",
            "is_pull_request": False,
            "sub_issue_total": 3,
        },
        {
            "id": "PR-2",
            "repo": "owner/repo-one",
            "number": 2,
            "title": "pr 2",
            "url": "https://example.com/pull/2",
            "created_at": "2026-02-20T00:00:00Z",
            "updated_at": "2026-02-21T00:00:00Z",
            "is_pull_request": True,
        },
    ]


def test_list_recent_tracked_items_returns_empty_list_for_an_empty_search_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        raise AssertionError("gh should not be called when nothing is tracked")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert GitHubClient().list_recent_tracked_items("") == []


def test_list_recent_tracked_items_filters_out_closed_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps(
                {
                    "data": {
                        "tracked": _tracked_search_response(
                            [
                                _tracked_pr_node(1, state="CLOSED"),
                                _tracked_issue_node(2, state="CLOSED"),
                                _tracked_issue_node(3, state="OPEN"),
                            ]
                        )
                    }
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = GitHubClient().list_recent_tracked_items("user:owner")

    assert [item["number"] for item in result] == [3]


def test_list_recent_tracked_items_raises_clear_error_when_gh_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="gh CLI is not installed or not on PATH"):
        GitHubClient().list_recent_tracked_items("user:owner")


def test_list_recent_tracked_items_raises_clear_error_when_gh_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args[0],
            stderr="permission denied",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to list recent tracked items via gh"):
        GitHubClient().list_recent_tracked_items("user:owner")


@pytest.mark.parametrize(
    "error_message",
    [
        "Resource protected by organization SAML enforcement.",
        "Could not resolve to a PullRequest with the number of 999.",
    ],
    ids=["denied_repository", "unresolvable_item"],
)
def test_list_recent_tracked_items_keeps_the_resolved_items_when_scope_entry_is_denied(
    error_message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A denied repo or unresolvable item still answers for the rest of the scope."""
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        command = args[0]
        calls.append(command)
        error_stdout = json.dumps(
            {
                "data": {"tracked": _tracked_search_response([_tracked_issue_node(1)])},
                "errors": [{"message": error_message}],
            }
        )
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=command,
            output=error_stdout,
            stderr=error_message,
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = GitHubClient().list_recent_tracked_items("user:owner")

    assert len(calls) == 1
    assert [item["number"] for item in result] == [1]


def test_list_recent_tracked_items_raises_when_an_error_does_not_classify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrelated, unclassified error must raise, even alongside a well-formed response."""

    def fake_run(*args, **kwargs):
        command = args[0]
        error_stdout = json.dumps(
            {
                "data": {"tracked": _tracked_search_response([_tracked_issue_node(2)])},
                "errors": [
                    {"message": "Resource protected by organization SAML enforcement."},
                    {"message": "Something else entirely went wrong."},
                ],
            }
        )
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=command,
            output=error_stdout,
            stderr="Something else entirely went wrong.",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Something else entirely went wrong."):
        GitHubClient().list_recent_tracked_items("user:owner")


def test_list_recent_tracked_items_retries_on_transient_http_5xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_count = 0

    def fake_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=args[0],
                stderr="HTTP 502: Server Error (https://api.github.com/graphql)",
            )
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"data": {"tracked": _tracked_search_response([])}}),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)

    result = GitHubClient().list_recent_tracked_items("user:owner")
    assert result == []
    assert call_count == 2


def test_list_recent_tracked_items_retries_error_connecting_to_api_github_com(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connectivity blip to api.github.com is transient: 6 retries with
    exponential backoff from 4s, then TransientFetchError."""
    call_count = 0

    def fake_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args[0],
            stderr="error connecting to api.github.com",
        )

    sleeps: list[float] = []
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("workdash.github_client.time.sleep", sleeps.append)

    with pytest.raises(TransientFetchError, match="error connecting to api.github.com"):
        GitHubClient().list_recent_tracked_items("user:owner")

    assert call_count == 7
    assert sleeps == [4.0, 8.0, 16.0, 32.0, 64.0, 128.0]


def test_list_recent_tracked_items_rate_limit_keeps_its_fixed_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rate limit is the only exception to the uniform backoff: same 6
    retries, but the fixed 70s delay instead of 4/8/16/32/64/128s."""
    call_count = 0

    def fake_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args[0],
            stderr="API rate limit exceeded",
        )

    sleeps: list[float] = []
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("workdash.github_client.time.sleep", sleeps.append)

    with pytest.raises(TransientFetchError, match="rate limit"):
        GitHubClient().list_recent_tracked_items("user:owner")

    assert call_count == 7
    assert sleeps == [70.0] * 6


def test_list_recent_tracked_items_waits_longer_for_a_secondary_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retrying a rate limit after the usual 2s just digs the penalty deeper."""
    call_count = 0

    def fake_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=args[0],
                stderr=(
                    "HTTP 403: You have exceeded a secondary rate limit. "
                    "(https://api.github.com/graphql)"
                ),
            )
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"data": {"tracked": _tracked_search_response([])}}),
            stderr="",
        )

    sleeps: list[float] = []
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("workdash.github_client.time.sleep", sleeps.append)

    result = GitHubClient().list_recent_tracked_items("user:owner")

    assert result == []
    assert sleeps == [70.0]


def test_list_recent_tracked_items_raises_clear_error_for_bad_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout="{not valid json",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to parse gh recent tracked item JSON"):
        GitHubClient().list_recent_tracked_items("user:owner")


def test_list_recent_tracked_items_raises_clear_error_for_missing_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps({"message": "Bad credentials"}),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="response contained no data"):
        GitHubClient().list_recent_tracked_items("user:owner")


def test_list_recent_tracked_items_raises_error_for_invalid_payload_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps(
                {
                    "data": {
                        "tracked": _tracked_search_response(
                            [{"__typename": "Issue", "id": "A", "number": 1, "title": "x"}]
                        )
                    }
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="entry 0 has missing or invalid url"):
        GitHubClient().list_recent_tracked_items("user:owner")


def test_list_open_assigned_issues_returns_assigned_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*args, **kwargs):
        command = args[0]
        captured["command"] = command
        node = _tracked_issue_node(5)
        node["subIssuesSummary"] = {"total": 2}
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout=json.dumps({"data": {"assigned": {"nodes": [node]}}}),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = GitHubClient().list_open_assigned_issues("testuser")
    command = captured["command"]
    assert command[:3] == ["gh", "api", "graphql"]
    assert "is:issue is:open assignee:testuser sort:updated-desc" in command[4]
    assert "subIssuesSummary { total }" in command[4]
    assert result == [
        {
            "id": "ISSUE-5",
            "repo": "owner/repo-one",
            "number": 5,
            "title": "issue 5",
            "url": "https://example.com/issues/5",
            "created_at": "2026-02-20T00:00:00Z",
            "updated_at": "2026-02-21T00:00:00Z",
            "sub_issue_total": 2,
        }
    ]


def test_list_open_assigned_issues_raises_clear_error_when_gh_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args, **kwargs):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args[0],
            stderr="authentication failed",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(
        RuntimeError, match="Failed to list open assigned issues for 'testuser' via gh"
    ):
        GitHubClient().list_open_assigned_issues("testuser")


@pytest.mark.parametrize(
    ("author_login", "expected_kind"),
    [
        ("testuser", WorkItemKind.AUTHORED_PR),
        # GitHub logins are case-insensitive, so a differently-cased login is
        # still the user's own pull request.
        ("TestUser", WorkItemKind.AUTHORED_PR),
        ("somebody-else", WorkItemKind.TRACKED_PR),
    ],
)
def test_fetch_item_by_url_classifies_a_pull_request_by_its_author(
    monkeypatch: pytest.MonkeyPatch, author_login: str, expected_kind: WorkItemKind
) -> None:
    # An included pull request of the user's own is their work to implement, not
    # somebody else's work to review.
    parsed = parse_github_item_url("https://github.com/owner/repo/pull/1")
    assert parsed is not None
    captured_commands: list[list[str]] = []

    def fake_run(*args, **kwargs):
        captured_commands.append(args[0])
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps(
                {
                    "number": 1,
                    "title": "Included pull request",
                    "url": "https://github.com/owner/repo/pull/1",
                    "createdAt": "2026-01-01T00:00:00Z",
                    "updatedAt": "2026-01-02T00:00:00Z",
                    "state": "OPEN",
                    "author": {"login": author_login},
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    item = GitHubClient().fetch_item_by_url(parsed, "testuser")

    assert item is not None
    assert item.kind is expected_kind
    assert item.included is True
    assert "author" in captured_commands[0][-1]


def test_fetch_item_by_url_raises_transient_for_malformed_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A present-but-unparseable timestamp must surface as TransientFetchError.

    Otherwise the plain RuntimeError from parse_github_datetime escapes the
    included-items refresh loop and the offending URL is silently re-queued
    without the store being re-saved.
    """

    parsed = parse_github_item_url("https://github.com/owner/repo/pull/1")
    assert parsed is not None
    payload = {
        "number": 1,
        "title": "t",
        "url": "https://github.com/owner/repo/pull/1",
        "createdAt": "not-an-iso-ts",
        "updatedAt": "2026-01-01T00:00:00Z",
        "state": "OPEN",
        "isDraft": False,
    }

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps(payload),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(TransientFetchError, match="invalid timestamp"):
        GitHubClient().fetch_item_by_url(parsed, "testuser")


@pytest.mark.parametrize(
    ("simulated", "expected"),
    [
        # Transient bucket: upstream 5xx, rate limit, network DNS failures, and
        # a missing gh binary must all be classified as TransientFetchError so
        # the included-items store retains the URL for a later refresh.
        ("stderr:HTTP 503: Service Unavailable", "transient"),
        ("stderr:API rate limit exceeded", "transient"),
        ("stderr:dial tcp: lookup api.github.com: no such host", "transient"),
        ("stderr:error connecting to api.github.com", "transient"),
        ("missing_gh", "transient"),
        # Permanent-drop bucket: state != OPEN and permanent gh errors (e.g.
        # "could not resolve to a PullRequest" = 404) must return None so the
        # URL is dropped from the store.
        ("state:CLOSED", "none"),
        (
            "stderr:could not resolve to a PullRequest with the number of 999",
            "none",
        ),
    ],
)
def test_fetch_item_by_url_classifies_errors_and_states(
    monkeypatch: pytest.MonkeyPatch, simulated: str, expected: str
) -> None:
    parsed = parse_github_item_url("https://github.com/owner/repo/pull/1")
    assert parsed is not None
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)

    if simulated == "missing_gh":

        def fake_run(*args, **kwargs):
            raise FileNotFoundError("gh")
    elif simulated.startswith("state:"):
        state = simulated.split(":", 1)[1]
        payload = {
            "number": 1,
            "title": "t",
            "url": "https://github.com/owner/repo/pull/1",
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-02T00:00:00Z",
            "state": state,
        }

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=args[0], returncode=0, stdout=json.dumps(payload), stderr=""
            )
    else:
        stderr_value = simulated.split(":", 1)[1]

        def fake_run(*args, **kwargs):
            raise subprocess.CalledProcessError(returncode=1, cmd=args[0], stderr=stderr_value)

    monkeypatch.setattr(subprocess, "run", fake_run)

    if expected == "transient":
        with pytest.raises(TransientFetchError):
            GitHubClient().fetch_item_by_url(parsed, "testuser")
    else:
        assert GitHubClient().fetch_item_by_url(parsed, "testuser") is None


@pytest.mark.parametrize(
    "target",
    [
        None,
        "owner/repo",
        "https://gitlab.com/owner/repo.git",
        "https://codeberg.org/owner/repo.git",
    ],
)
def test_list_open_todo_issues_reads_targets_from_issue_body_metadata(
    target: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    payload = [
        {
            "subIssuesSummary": {"total": 0},
            "id": "I110",
            "number": 110,
            "title": "Fix the flaky test",
            "url": "https://github.com/testuser/todos/issues/110",
            "createdAt": "2026-02-01T00:00:00Z",
            "updatedAt": "2026-02-02T00:00:00Z",
            "body": todo_body(target),
        },
        {
            "subIssuesSummary": {"total": 0},
            "id": "I111",
            "number": 111,
            "title": "Buy milk",
            "url": "https://github.com/testuser/todos/issues/111",
            "createdAt": "2026-02-03T00:00:00Z",
            "updatedAt": "2026-02-03T00:00:00Z",
            "body": "someone replaced the metadata by hand",
        },
    ]

    def fake_run(*args, **kwargs):
        captured["command"] = args[0]
        return subprocess.CompletedProcess(
            args[0],
            0,
            stdout=json.dumps({"data": {"repository": {"issues": {"nodes": payload}}}}),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = GitHubClient().list_open_todo_issues("testuser/todos")

    assert captured["command"][:3] == ["gh", "api", "graphql"]
    query = captured["command"][-1]
    assert 'owner: "testuser"' in query
    assert 'name: "todos"' in query
    assert 'labels: ["workdash-todo"]' in query
    assert "states: OPEN" in query
    assert "field: CREATED_AT, direction: DESC" in query
    assert "subIssuesSummary { total } body" in query
    assert [(issue["repo"], issue["number"], issue["target"]) for issue in result] == [
        ("testuser/todos", 110, target),
        ("testuser/todos", 111, None),
    ]


def test_list_open_todo_issues_rejects_a_malformed_gh_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0],
            0,
            stdout='{"data":{"repository":{"issues":{"nodes":[{"number":"110"}]}}}}',
            stderr="",
        ),
    )

    with pytest.raises(RuntimeError, match="entry 0 has missing or invalid id"):
        GitHubClient().list_open_todo_issues("testuser/todos")


@pytest.mark.parametrize(
    ("stderr", "tolerated"),
    [
        ("GraphQL: Could not resolve to a Repository with the name 'testuser/todos'.", True),
        # `gh issue list` resolves the repository over GraphQL, so the REST 404 shape
        # is deliberate defensive coverage of the classifier shared with label creation.
        ("HTTP 404: Not Found (https://api.github.com/repos/testuser/todos/issues)", True),
        ("HTTP 401: Bad credentials", False),
        ("HTTP 403: Resource not accessible by integration", False),
        # Incidental mentions of 404 or a not-found reference are other failures.
        ("HTTP 422: Validation Failed (label not found), see 404 handling docs", False),
    ],
)
def test_list_open_todo_issues_tolerates_only_a_todo_repository_that_is_missing(
    stderr: str, tolerated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The todo repository may not exist yet, but every other gh failure is real."""

    def fake_run(command, **kwargs):
        raise subprocess.CalledProcessError(1, command, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    progress: list[str] = []

    if not tolerated:
        with pytest.raises(RuntimeError, match="Failed to list open todo issues"):
            GitHubClient().list_open_todo_issues("testuser/todos")
        return
    assert (
        GitHubClient().list_open_todo_issues("testuser/todos", progress_callback=progress.append)
        == []
    )
    assert progress == ["Todo repository testuser/todos does not exist yet."]


def test_list_open_todo_issues_keeps_a_transient_failure_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry-exhausted GitHub outage must not be read as a missing repository."""

    def fake_run(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command, stderr="HTTP 503: Service Unavailable (not found in cache)"
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)

    with pytest.raises(TransientFetchError, match="Failed to list open todo issues"):
        GitHubClient().list_open_todo_issues("testuser/todos")


def _item_lookup_run(payload: dict[str, object], *, failed: bool = False):
    def fake_run(command, **kwargs):
        assert command[:3] == ["gh", "api", "graphql"], command
        if failed:
            raise subprocess.CalledProcessError(
                1, command, output=json.dumps(payload), stderr="GraphQL: error"
            )
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    return fake_run


def _item_lookup_payload(repo: str, node: dict[str, object]) -> dict[str, object]:
    fields = {
        "title": "Work",
        "url": f"https://github.com/{repo}/issues/5",
        "createdAt": "2026-02-01T00:00:00Z",
        "updatedAt": "2026-02-02T00:00:00Z",
        "author": {"login": "TestUser"},
    }
    return {"data": {"repository": {"nameWithOwner": repo, "issueOrPullRequest": fields | node}}}


def test_fetch_item_reads_an_authored_pull_request_and_its_own_repository_closing_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closing = [
        {"number": 9, "repository": {"nameWithOwner": "owner/repo"}},
        {"number": 3, "repository": {"nameWithOwner": "owner/repo"}},
        {"number": 1, "repository": {"nameWithOwner": "other/repo"}},
    ]
    payload = _item_lookup_payload(
        "owner/repo",
        {"__typename": "PullRequest", "closingIssuesReferences": {"nodes": closing}},
    )
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload))

    item = GitHubClient().fetch_item(
        "Owner/Repo", 5, github_username="testuser", todo_repository="testuser/todos"
    )

    assert item is not None
    assert (item.kind, item.item_type, item.repo, item.number) == (
        WorkItemKind.AUTHORED_PR,
        WorkItemType.PR,
        "owner/repo",
        5,
    )
    assert item.closing_issue_numbers == (3, 9)


def test_linked_authored_open_pull_request_returns_only_the_newest_created(monkeypatch):
    """Returning only the newest eligible PR by creation time is an explicit design choice."""
    github = install_fake_github(monkeypatch)
    github.add_issue("owner/repo#1")
    closes = ("owner/repo#1",)
    github.add_pull_request("owner/repo#49", closes=closes, updated="2026-02-06T00:00:00Z")
    github.add_pull_request("owner/repo#51", closes=closes, created="2026-02-03T00:00:00Z")
    github.add_pull_request("owner/repo#50", closes=closes, created="2026-02-02T00:00:00Z")
    github.add_pull_request(
        "owner/repo#52", closes=closes, created="2026-02-04T00:00:00Z", author="someone-else"
    )
    github.add_pull_request(
        "owner/repo#53", closes=closes, created="2026-02-05T00:00:00Z", state="CLOSED"
    )
    client = GitHubClient()
    issue = client.fetch_item("owner/repo", 1, github_username="testuser", todo_repository="")
    assert issue is not None

    github.operations.clear()
    pull_request = client.linked_authored_open_pull_request_context(
        issue, github_username="testuser"
    )

    assert pull_request["url"] == "https://github.com/owner/repo/pull/51"
    assert [ref for ref, pr in github.pull_requests.items() if pr["lookups"]] == ["owner/repo#51"]


@pytest.mark.parametrize(
    ("repo", "expected_target"), [("testuser/todos", "owner/repo"), ("owner/repo", None)]
)
def test_fetch_item_reads_the_todo_target_only_for_todo_repository_issues(
    monkeypatch: pytest.MonkeyPatch, repo: str, expected_target: str | None
) -> None:
    body = '```json\n{"workdash_todo_version": 1, "target": "owner/repo"}\n```\n'
    payload = _item_lookup_payload(
        repo, {"__typename": "Issue", "body": body, "subIssuesSummary": {"total": 0}}
    )
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload))

    item = GitHubClient().fetch_item(
        repo, 5, github_username="testuser", todo_repository="testuser/todos"
    )

    assert item is not None
    assert (item.item_type, item.todo_target) == (WorkItemType.ISSUE, expected_target)


@pytest.mark.parametrize(
    "message",
    [
        "Could not resolve to an issue or pull request with the number of 5.",
        "Could not resolve to a Repository with the name 'owner/gone'.",
        "Resource protected by organization SAML enforcement.",
    ],
)
def test_fetch_item_reports_missing_or_inaccessible_items_as_none(
    monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    payload = {"data": {"repository": None}, "errors": [{"message": message}]}
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload, failed=True))

    assert (
        GitHubClient().fetch_item(
            "owner/repo", 5, github_username="testuser", todo_repository="testuser/todos"
        )
        is None
    )


def test_fetch_item_raises_on_other_github_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"data": None, "errors": [{"message": "Something went wrong while executing"}]}
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload, failed=True))

    with pytest.raises(RuntimeError, match="Something went wrong while executing"):
        GitHubClient().fetch_item(
            "owner/repo", 5, github_username="testuser", todo_repository="testuser/todos"
        )


def test_assigned_graphql_search_keeps_resolved_open_issues_and_rejects_other_errors(monkeypatch):
    node = _tracked_issue_node(1, subIssuesSummary={"total": 0})
    payload = {
        "data": {"assigned": {"nodes": [node, _tracked_issue_node(2, state="CLOSED")]}},
        "errors": [{"message": "Could not resolve to a Repository"}],
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(payload), stderr=""
        ),
    )
    result = GitHubClient().list_open_assigned_issues("user")
    assert [(item["number"], item["sub_issue_total"]) for item in result] == [(1, 0)]
    payload["errors"] = [{"message": "API rate limit exceeded"}]
    with pytest.raises(RuntimeError, match="API rate limit exceeded"):
        GitHubClient().list_open_assigned_issues("user")


@pytest.mark.parametrize(
    "message",
    ["Could not resolve to a Repository", "Resource protected by organization SAML enforcement."],
)
def test_assigned_search_skips_only_null_nodes_with_inaccessible_errors(monkeypatch, message):
    payload = {
        "data": {"assigned": {"nodes": [_tracked_issue_node(1), None]}},
        "errors": [{"message": message, "path": ["assigned", "nodes", 1]}],
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(payload), stderr=""
        ),
    )
    assert [item["number"] for item in GitHubClient().list_open_assigned_issues("user")] == [1]
    payload["errors"][0]["path"] = ["assigned", "nodes", 0]
    with pytest.raises(RuntimeError):
        GitHubClient().list_open_assigned_issues("user")
    payload["errors"] = []
    with pytest.raises(RuntimeError):
        GitHubClient().list_open_assigned_issues("user")


def test_graphql_todos_include_target_and_sub_issue_count(monkeypatch):
    node = {
        "id": "I1",
        "number": 1,
        "title": "Todo",
        "url": "https://github.com/u/t/issues/1",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "state": "OPEN",
        "repository": {"nameWithOwner": "u/t"},
        "subIssuesSummary": {"total": 2},
        "body": '```json\n{"workdash_todo_version": 1, "target": "o/r"}\n```',
    }
    payload = {"data": {"repository": {"issues": {"nodes": [node]}}}}
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload))
    item = GitHubClient().list_open_todo_issues("u/t")[0]
    assert (item["target"], item["sub_issue_total"]) == ("o/r", 2)


def test_direct_issue_includes_native_sub_issue_count(monkeypatch):
    payload = _item_lookup_payload(
        "owner/repo", {"__typename": "Issue", "subIssuesSummary": {"total": 2}}
    )
    run = MagicMock(side_effect=_item_lookup_run(payload))
    monkeypatch.setattr(subprocess, "run", run)
    item = GitHubClient().fetch_item("owner/repo", 5, github_username="u", todo_repository="u/t")
    assert item is not None and item.has_sub_issues and item.sub_issue_total == 2
    query = run.call_args.args[0][4]
    issue_selection = query.split("... on Issue {", 1)[1].split("... on PullRequest", 1)[0]
    assert "subIssuesSummary { total }" in issue_selection


def test_included_issue_uses_graphql_and_retains_sub_issue_count(monkeypatch):
    payload = _item_lookup_payload(
        "owner/repo", {"__typename": "Issue", "state": "OPEN", "subIssuesSummary": {"total": 2}}
    )
    payload["data"]["repository"]["issue"] = payload["data"]["repository"].pop("issueOrPullRequest")
    run = MagicMock(side_effect=_item_lookup_run(payload))
    monkeypatch.setattr(subprocess, "run", run)
    parsed = parse_github_item_url("https://github.com/owner/repo/issues/5")
    item = GitHubClient().fetch_item_by_url(parsed, "u")
    assert item is not None and item.included and item.has_sub_issues
    query = run.call_args.args[0][4]
    issue_selection = query.split("issue(number: 5) {", 1)[1]
    assert "subIssuesSummary { total }" in issue_selection


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"data": {"repository": {"issue": {"state": "CLOSED"}}}}, "none"),
        (
            {
                "data": {"repository": None},
                "errors": [{"message": "Could not resolve to a Repository"}],
            },
            "none",
        ),
        ({"data": {"repository": {"issue": {"state": "OPEN"}}}}, "transient"),
        ({"errors": [{"message": "API rate limit exceeded"}]}, "transient"),
        ({"errors": [{"message": "Bad credentials"}]}, "none"),
        (
            {
                "errors": [
                    {"message": "missing", "type": "NOT_FOUND", "path": ["repository", "issue"]}
                ]
            },
            "none",
        ),
        (
            {
                "errors": [
                    {
                        "message": "missing",
                        "type": "NOT_FOUND",
                        "path": ["repository", "issue", "title"],
                    }
                ]
            },
            "transient",
        ),
        (
            {
                "errors": [
                    {"message": "Could not resolve to a Repository"},
                    {"message": "Bad credentials"},
                ]
            },
            "none",
        ),
    ],
)
def test_included_issue_graphql_preserves_drop_and_retry_semantics(monkeypatch, response, expected):
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(response))
    parsed = parse_github_item_url("https://github.com/owner/repo/issues/5")
    if expected == "transient":
        with pytest.raises(TransientFetchError):
            GitHubClient().fetch_item_by_url(parsed, "u")
    else:
        assert GitHubClient().fetch_item_by_url(parsed, "u") is None


def test_included_issue_permanent_command_error_is_dropped(monkeypatch):
    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(1, command, stderr="Bad credentials")

    monkeypatch.setattr(subprocess, "run", fail)
    parsed = parse_github_item_url("https://github.com/owner/repo/issues/5")
    assert GitHubClient().fetch_item_by_url(parsed, "u") is None


def test_todo_rejects_invalid_native_sub_issue_count(monkeypatch):
    node = {
        "id": "I1",
        "number": 1,
        "title": "Todo",
        "url": "https://github.com/u/t/issues/1",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "subIssuesSummary": {"total": "invalid"},
    }
    payload = {"data": {"repository": {"issues": {"nodes": [node]}}}}
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload))
    with pytest.raises(RuntimeError, match="subIssuesSummary"):
        GitHubClient().list_open_todo_issues("u/t")


def test_direct_issue_rejects_invalid_sub_issue_count(monkeypatch):
    payload = _item_lookup_payload(
        "owner/repo", {"__typename": "Issue", "subIssuesSummary": {"total": "bad"}}
    )
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload))
    with pytest.raises(RuntimeError, match="subIssuesSummary"):
        GitHubClient().fetch_item("owner/repo", 5, github_username="u", todo_repository="u/t")


@pytest.mark.parametrize("source", ["assigned", "tracked", "todo", "direct", "included"])
@pytest.mark.parametrize("message", ["summary unavailable", "API rate limit exceeded"])
def test_summary_partial_error_keeps_issue_without_highlight(monkeypatch, source, message):
    node = _tracked_issue_node(5, subIssuesSummary=None, body="", author={"login": "u"})
    if source in ("assigned", "tracked"):
        path = [source, "nodes", 0]
        payload = {"data": {source: {"nodes": [node]}}}
    elif source == "todo":
        path = ["repository", "issues", "nodes", 0]
        payload = {"data": {"repository": {"issues": {"nodes": [node]}}}}
    else:
        key = "issueOrPullRequest" if source == "direct" else "issue"
        path = ["repository", key]
        payload = {"data": {"repository": {"nameWithOwner": "owner/repo", key: node}}}
    payload["errors"] = [{"message": message, "path": path + ["subIssuesSummary"]}]
    calls = []

    def failed_gh(command, **kwargs):
        calls.append(command)
        raise subprocess.CalledProcessError(
            1, command, output=json.dumps(payload), stderr=f"GraphQL: {message}"
        )

    monkeypatch.setattr(subprocess, "run", failed_gh)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)
    client = GitHubClient()
    if source == "assigned":
        item = client.list_open_assigned_issues("u")[0]
    elif source == "tracked":
        item = client.list_recent_tracked_items("repo:owner/repo")[0]
    elif source == "todo":
        item = client.list_open_todo_issues("u/t")[0]
    elif source == "direct":
        item = client.fetch_item("owner/repo", 5, github_username="u", todo_repository="u/t")
    else:
        item = client.fetch_item_by_url(
            parse_github_item_url("https://github.com/owner/repo/issues/5"), "u"
        )
    assert item is not None
    assert len(calls) == 1
    if isinstance(item, dict):
        assert item.get("sub_issue_total") is None
    else:
        assert item.sub_issue_total is None and not item.has_sub_issues


@pytest.mark.parametrize("source", ["assigned", "tracked"])
@pytest.mark.parametrize(
    "message",
    ["Resource protected by organization SAML enforcement", "Could not resolve to a Repository"],
)
def test_search_keeps_results_with_transient_summary_and_inaccessible_item(
    monkeypatch, source, message
):
    node = _tracked_issue_node(5, subIssuesSummary=None)
    payload = {
        "data": {source: {"nodes": [node]}},
        "errors": [
            {
                "message": "API rate limit exceeded",
                "path": [source, "nodes", 0, "subIssuesSummary"],
            },
            {"message": message, "path": [source, "nodes", 1]},
        ],
    }
    calls = []

    def failed_gh(command, **kwargs):
        calls.append(command)
        raise subprocess.CalledProcessError(
            1,
            command,
            output=json.dumps(payload),
            stderr=f"GraphQL: API rate limit exceeded; {message}",
        )

    monkeypatch.setattr(subprocess, "run", failed_gh)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)
    client = GitHubClient()
    items = (
        client.list_open_assigned_issues("u")
        if source == "assigned"
        else client.list_recent_tracked_items("repo:owner/repo")
    )
    assert [(item["number"], item.get("sub_issue_total")) for item in items] == [(5, None)]
    assert len(calls) == 1


def test_search_does_not_accept_fatal_error_with_transient_summary_and_denial(monkeypatch):
    payload = {
        "data": {"tracked": {"nodes": [_tracked_issue_node(5, subIssuesSummary=None)]}},
        "errors": [
            {
                "message": "API rate limit exceeded",
                "path": ["tracked", "nodes", 0, "subIssuesSummary"],
            },
            {"message": "Resource protected by organization SAML enforcement"},
            {"message": "Unexpected query failure", "path": ["tracked"]},
        ],
    }

    def failed_gh(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command, output=json.dumps(payload), stderr="GraphQL: API rate limit exceeded"
        )

    monkeypatch.setattr(subprocess, "run", failed_gh)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)
    with pytest.raises(TransientFetchError):
        GitHubClient().list_recent_tracked_items("repo:owner/repo")


@pytest.mark.parametrize("other_error", [False, True])
def test_transient_partial_response_retries_without_usable_summary_only_data(
    monkeypatch, other_error
):
    node = _tracked_issue_node(5, subIssuesSummary=None)
    errors = [
        {"message": "API rate limit exceeded", "path": ["tracked", "nodes", 0, "subIssuesSummary"]}
    ]
    if other_error:
        errors.append(
            {"message": "API rate limit exceeded", "path": ["tracked", "nodes", 0, "title"]}
        )
    payload = {"data": {"tracked": {"nodes": [node]}} if other_error else None, "errors": errors}
    calls = []

    def failed_gh(command, **kwargs):
        calls.append(command)
        raise subprocess.CalledProcessError(
            1, command, output=json.dumps(payload), stderr="GraphQL: API rate limit exceeded"
        )

    monkeypatch.setattr(subprocess, "run", failed_gh)
    monkeypatch.setattr("workdash.github_client.time.sleep", lambda _: None)
    with pytest.raises(TransientFetchError):
        GitHubClient().list_recent_tracked_items("repo:owner/repo")
    assert len(calls) == 7


@pytest.mark.parametrize("source", ["assigned", "tracked"])
@pytest.mark.parametrize("summary", [None, {}, {"total": None}, {"total": True}, {"total": -1}])
def test_search_rejects_missing_or_invalid_issue_summary(monkeypatch, source, summary):
    node = _tracked_issue_node(1, subIssuesSummary=summary)
    payload = {"data": {source: {"nodes": [node]}}}
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload))
    client = GitHubClient()
    with pytest.raises(RuntimeError, match="subIssuesSummary"):
        if source == "assigned":
            client.list_open_assigned_issues("u")
        else:
            client.list_recent_tracked_items("repo:owner/repo")


def test_summary_error_does_not_hide_another_search_error_or_other_issue_failure(monkeypatch):
    nodes = [
        _tracked_issue_node(1, subIssuesSummary=None),
        _tracked_issue_node(2, subIssuesSummary=None),
    ]
    payload = {
        "data": {"tracked": {"nodes": nodes}},
        "errors": [
            {"message": "summary unavailable", "path": ["tracked", "nodes", 0, "subIssuesSummary"]}
        ],
    }
    monkeypatch.setattr(subprocess, "run", _item_lookup_run(payload, failed=True))
    with pytest.raises(RuntimeError, match="subIssuesSummary"):
        GitHubClient().list_recent_tracked_items("repo:owner/repo")
    nodes[1]["subIssuesSummary"] = {"total": 0}
    payload["errors"].append(
        {"message": "unexpected failure", "path": ["tracked", "nodes", 1, "title"]}
    )
    with pytest.raises(RuntimeError, match="unexpected failure"):
        GitHubClient().list_recent_tracked_items("repo:owner/repo")


def test_linked_open_pull_request_paginates_and_returns_cross_repository_pr(monkeypatch):
    from datetime import UTC, datetime

    from workdash.models import WorkItem

    item = WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=42,
        title="Issue",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        url="https://github.com/owner/repo/issues/42",
    )
    queries = []

    def run(command, **kwargs):
        query = command[-1]
        queries.append(query)
        if len(queries) == 1:
            assert 'repository(owner: "owner", name: "repo")' in query
            assert "issue(number: 42)" in query
            assert "after: null" in query
            nodes = [
                {"state": "MERGED", "number": 3, "repository": {"nameWithOwner": "owner/repo"}}
            ]
            page = {"hasNextPage": True, "endCursor": 'cursor"1'}
        else:
            assert 'after: "cursor\\"1"' in query
            nodes = [{"state": "OPEN", "number": 9, "repository": {"nameWithOwner": "other/fork"}}]
            page = {"hasNextPage": True, "endCursor": "unused"}
        data = {
            "repository": {
                "issue": {"closedByPullRequestsReferences": {"nodes": nodes, "pageInfo": page}}
            }
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"data": data}), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    assert GitHubClient().linked_open_pull_request(item) == ("other/fork", 9)
    assert len(queries) == 2


def test_linked_open_pull_request_none_and_replaceable(monkeypatch):
    from datetime import UTC, datetime

    from workdash.models import WorkItem

    item = WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=42,
        title="Issue",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        url="https://github.com/owner/repo/issues/42",
    )
    data = {
        "repository": {
            "issue": {
                "closedByPullRequestsReferences": {
                    "nodes": [
                        {
                            "state": "CLOSED",
                            "number": 1,
                            "repository": {"nameWithOwner": "owner/repo"},
                        }
                    ],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, stdout=json.dumps({"data": data}), stderr=""
        ),
    )
    client = GitHubClient()
    assert client.linked_open_pull_request(item) is None
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected gh"))
    client.linked_open_pull_request = MagicMock(return_value=("fork/repo", 7))
    assert client.linked_open_pull_request(item) == ("fork/repo", 7)
    client.linked_open_pull_request.assert_called_once_with(item)


def test_fetch_item_refreshes_issue_state_and_pull_request_status(monkeypatch):
    issue = _item_lookup_payload(
        "owner/repo", {"__typename": "Issue", "state": "CLOSED", "subIssuesSummary": {"total": 0}}
    )
    pull = _item_lookup_payload(
        "owner/repo",
        {
            "__typename": "PullRequest",
            "state": "OPEN",
            "reviewDecision": "CHANGES_REQUESTED",
            "reviewRequests": {"totalCount": 0},
            "reviewThreads": {"nodes": []},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]},
            "closingIssuesReferences": {"nodes": []},
        },
    )
    for payload in (issue, pull):

        def run(command, **kwargs):
            query = command[-1]
            assert "state" in query and "statusCheckRollup" in query and "reviewDecision" in query
            return _item_lookup_run(payload)(command, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)
        item = GitHubClient().fetch_item(
            "owner/repo", 5, github_username="TestUser", todo_repository="u/t"
        )
        if payload is issue:
            assert item.state == "CLOSED"
        else:
            assert item.ci_state == "FAILURE"
            assert item.review_decision == "CHANGES_REQUESTED"


def test_sha_pinned_merge_rejection_is_distinguished(monkeypatch):
    from workdash.github_client import MergeHeadChangedError

    monkeypatch.setattr(
        "workdash.github_client._run_gh",
        MagicMock(side_effect=[json.dumps({"allow_squash_merge": True}), RuntimeError("HTTP 409")]),
    )
    with pytest.raises(MergeHeadChangedError):
        GitHubClient().merge_pull_request("owner/repo", 42, "old-head")


# ----- workdash create: GitHubClient.create_issue -----


def test_create_issue_root_creates_a_plain_issue_without_linking(monkeypatch):
    recorded: list[list[str]] = []
    fake = _fake_gh_create_run(recorded)
    monkeypatch.setattr(subprocess, "run", fake)

    item = GitHubClient().create_issue(
        repo="owner/repo", title="Root task", body="## Plan\n\n- step\n"
    )

    assert item.repo == "owner/repo"
    assert item.number == 42
    assert item.title == "Root task"
    assert item.url == "https://github.com/owner/repo/issues/42"
    assert item.item_type == WorkItemType.ISSUE
    assert item.kind == WorkItemKind.TRACKED_ISSUE
    [create] = [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]
    assert create[create.index("--repo") + 1] == "owner/repo"
    assert create[create.index("--title") + 1] == "Root task"
    # The body is piped via stdin (`--body-file -`), never passed as an argument.
    assert create[create.index("--body-file") + 1] == "-"
    assert "--body" not in create
    [created] = fake.state["created"]
    assert created["body"] == "## Plan\n\n- step\n"
    assert "--label" not in create and "--assignee" not in create
    assert not [cmd for cmd in recorded if cmd[:3] == ["gh", "api", "graphql"]]


def test_create_issue_pipes_an_oversized_body_via_stdin_instead_of_argv(monkeypatch):
    recorded: list[list[str]] = []
    fake = _fake_gh_create_run(recorded)
    monkeypatch.setattr(subprocess, "run", fake)

    # 200 KiB exceeds the Linux per-argv-entry limit (MAX_ARG_STRLEN = 131072),
    # so the body must travel on gh's stdin rather than its command line.
    body = "x" * 200_000
    item = GitHubClient().create_issue(repo="owner/repo", title="Big body", body=body)

    assert item.number == 42
    [create] = [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]
    assert create[create.index("--body-file") + 1] == "-"
    assert all(len(argument) < 131_072 for argument in create)
    [created] = fake.state["created"]
    assert created["body"] == body


def test_create_issue_translates_an_oserror_from_gh_into_a_runtime_error(monkeypatch):
    def raise_oserror(command, **_kwargs):
        raise OSError(7, "Argument list too long")

    monkeypatch.setattr(subprocess, "run", raise_oserror)

    with pytest.raises(RuntimeError, match="Failed to create the issue in owner/repo"):
        GitHubClient().create_issue(repo="owner/repo", title="T", body="details")


def test_create_issue_does_not_repeat_write_after_transient_failure(monkeypatch):
    attempts = []

    def run(command, **_kwargs):
        attempts.append(command)
        raise subprocess.CalledProcessError(1, command, stderr="HTTP 503: unavailable")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        GitHubClient().create_issue(repo="owner/repo", title="T", body="details")

    assert len(attempts) == 1
    assert attempts[0][:3] == ["gh", "issue", "create"]


def test_create_issue_with_parent_links_a_native_sub_issue(monkeypatch):
    recorded: list[list[str]] = []
    fake = _fake_gh_create_run(
        recorded, nodes={"owner/repo#23": ("Issue", "I_parent_23"), "other/lib#7": ("Issue", "I_x")}
    )
    # The child node id is registered by the fake `gh issue create`; point the
    # parent lookup at a cross-repository parent.
    monkeypatch.setattr(subprocess, "run", fake)

    item = GitHubClient().create_issue(
        repo="other/lib",
        title="Child task",
        body="details",
        parent_id="I_parent_23",
        parent_ref="owner/repo#23",
    )

    assert item.repo == "other/lib"
    assert item.number == 42
    assert fake.state["links"] == [("owner/repo#23", "other/lib#42")]
    mutation = next(cmd for cmd in recorded if "addSubIssue" in cmd[-1])
    assert 'issueId: "I_parent_23"' in mutation[-1]
    assert 'subIssueId: "I_new_other/lib_42"' in mutation[-1]


def test_create_issue_rejects_a_pull_request_parent_before_creating(monkeypatch):
    recorded: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        _fake_gh_create_run(recorded, nodes={"owner/repo#51": ("PullRequest", "PR_51")}),
    )

    with pytest.raises(RuntimeError, match="not a GitHub issue"):
        GitHubClient().issue_node_id("owner/repo", 51)

    assert not [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]


def test_create_issue_rejects_a_missing_parent_before_creating(monkeypatch):
    recorded: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_gh_create_run(recorded))

    with pytest.raises(RuntimeError, match="does not exist or is not accessible"):
        GitHubClient().issue_node_id("owner/repo", 999)

    assert not [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]


def test_issue_node_id_selects_union_fields_via_an_inline_fragment(monkeypatch):
    """GitHub rejects direct field selection on the issueOrPullRequest union, so
    id/url must be selected through an inline fragment on Issue."""
    recorded: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        _fake_gh_create_run(recorded, nodes={"owner/repo#23": ("Issue", "I_parent_23")}),
    )

    assert GitHubClient().issue_node_id("owner/repo", 23) == "I_parent_23"

    query = next(cmd for cmd in recorded if cmd[:3] == ["gh", "api", "graphql"])[-1]
    union_selection = query.split("issueOrPullRequest(number: 23) {", 1)[1]
    direct_fields, _, _ = union_selection.partition("... on Issue {")
    assert direct_fields.strip() == "__typename"
    assert "... on Issue { id url }" in union_selection


def test_create_issue_closes_the_orphan_when_linking_fails(monkeypatch):
    recorded: list[list[str]] = []
    fake = _fake_gh_create_run(
        recorded, nodes={"owner/repo#23": ("Issue", "I_parent_23")}, fail_add_sub_issue=True
    )
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(RuntimeError, match="closed to avoid leaving an orphan"):
        GitHubClient().create_issue(
            repo="owner/repo",
            title="Child task",
            body="details",
            parent_id="I_parent_23",
            parent_ref="owner/repo#23",
        )

    assert fake.state["links"] == []
    assert fake.state["closed"] == [["gh", "issue", "close", "42", "--repo", "owner/repo"]]


def test_create_issue_reports_both_failures_when_orphan_close_also_fails(monkeypatch):
    recorded: list[list[str]] = []
    fake = _fake_gh_create_run(
        recorded,
        nodes={"owner/repo#23": ("Issue", "I_parent_23")},
        fail_add_sub_issue=True,
        fail_close=True,
    )
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(RuntimeError) as exc_info:
        GitHubClient().create_issue(
            repo="owner/repo",
            title="Child task",
            body="details",
            parent_id="I_parent_23",
            parent_ref="owner/repo#23",
        )

    message = str(exc_info.value)
    # The surfaced error keeps the created issue's URL, the addSubIssue failure,
    # and the close failure instead of being replaced by the close error alone.
    assert "https://github.com/owner/repo/issues/42" in message
    assert "could not add the sub-issue" in message
    assert "close failed too" in message
    assert fake.state["links"] == []


def test_create_issue_in_the_todo_repository_applies_todo_conventions(monkeypatch):
    from workdash.github_client import TODO_LABEL

    recorded: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", _fake_gh_create_run(recorded))

    item = GitHubClient().create_issue(
        repo="testuser/todos", title="Todo child", body="details", todo=True
    )

    assert item.kind == WorkItemKind.ASSIGNED_ISSUE
    assert item.repo == "testuser/todos"
    assert any(cmd[:3] == ["gh", "label", "create"] for cmd in recorded)
    [create] = [cmd for cmd in recorded if cmd[:3] == ["gh", "issue", "create"]]
    assert create[create.index("--label") + 1] == TODO_LABEL
    assert create[create.index("--assignee") + 1] == "@me"


def test_branch_lookup_reaps_gh_when_cancelled_before_receiving_its_handle(
    tmp_path, monkeypatch
) -> None:
    gh = tmp_path / "gh"
    gh.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    create_subprocess = asyncio.create_subprocess_exec

    async def lookup():
        spawned = asyncio.Event()
        release_handle = asyncio.Event()
        process = None

        async def hold_process_handle(*args, **kwargs):
            nonlocal process
            process = await create_subprocess(*args, **kwargs)
            spawned.set()
            await release_handle.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", hold_process_handle)
        task = asyncio.create_task(GitHubClient().branch_pull_request("owner/repo", "feature"))
        try:
            await asyncio.wait_for(spawned.wait(), timeout=5)
            assert process is not None
            os.kill(process.pid, 0)

            task.cancel()
            # Deliver cancellation while the handle is still withheld.
            await asyncio.sleep(0)
            release_handle.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            with pytest.raises(ProcessLookupError):
                os.kill(process.pid, 0)
        finally:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()

    asyncio.run(lookup())


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_branch_lookup_reaps_gh_wrapper_without_waiting_for_its_child(
    tmp_path, monkeypatch, stop
) -> None:
    ready = tmp_path / "lookup-pid"
    gh = tmp_path / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)'])\n"
        f"ready = Path({str(ready)!r})\n"
        "pid_file = ready.with_suffix('.tmp')\n"
        "pid_file.write_text(str(os.getpid()))\n"
        "pid_file.replace(ready)\n"
        "child.wait()\n"
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setattr("workdash.github_client._BRANCH_LOOKUP_TIMEOUT_SECONDS", 1)

    async def lookup():
        client = GitHubClient()
        if stop == "cancel":
            task = asyncio.create_task(client.branch_pull_request("owner/repo", "feature"))
        else:
            task = asyncio.create_task(client.branch_ci_and_closing_issues("owner/repo", 5))
        async with asyncio.timeout(2):
            while not ready.exists():
                await asyncio.sleep(0.01)
        pid = int(ready.read_text())
        process_group = os.getpgid(pid)
        started = asyncio.get_running_loop().time()
        if stop == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeError, match="timed out"):
                await task
        assert asyncio.get_running_loop().time() - started < 2
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert process_group == os.getpgrp()

    asyncio.run(lookup())


@pytest.mark.parametrize("method", ["linked", "issue"])
def test_post_merge_github_requests_obey_deadline(monkeypatch, method):
    import subprocess

    from workdash.github_client import GitHubClient

    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: 10.0)

    def run(command, **kwargs):
        assert kwargs["timeout"] == 5.0
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr("workdash.github_client.subprocess.run", run)
    client = GitHubClient()
    with pytest.raises(RuntimeError, match="[Tt]imed out"):
        if method == "linked":
            client.fetch_linked_issues_for_pull_request("owner/repo", 1, deadline=15.0)
        else:
            client.branch_issue("owner/repo", 1, deadline=15.0)


def test_merged_closing_pull_requests_obey_deadline(monkeypatch):
    """A deadline disables retry: a rate-limited read fails fast, not after minutes."""
    monkeypatch.setattr("workdash.github_client.time.monotonic", lambda: 10.0)
    attempts = []
    delays = []

    def run(command, **kwargs):
        assert kwargs["timeout"] == 5.0
        attempts.append(command)
        raise subprocess.CalledProcessError(1, command, stderr="API rate limit exceeded")

    monkeypatch.setattr("workdash.github_client.subprocess.run", run)
    monkeypatch.setattr("workdash.github_client.time.sleep", delays.append)
    client = github_client_module.GitHubClient()
    with pytest.raises(RuntimeError, match="rate limit"):
        client.merged_closing_pull_requests("owner/repo", 1, deadline=15.0)
    assert len(attempts) == 1
    assert delays == []


def test_queue_budget_caps_checkout_commands_but_not_unrelated_writes(monkeypatch, tmp_path):
    from workdash._queue_budget import reset_queue_deadline, set_queue_deadline

    monkeypatch.setattr("workdash._queue_budget.time.monotonic", lambda: 10.0)
    run = MagicMock(
        return_value=subprocess.CompletedProcess([], 0, stdout='{"default_branch":"main"}')
    )
    checkout = MagicMock(returncode=0)
    checkout.__enter__.return_value = checkout
    checkout.communicate.return_value = ("", "")
    popen = MagicMock(return_value=checkout)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", popen)
    client = GitHubClient()

    token = set_queue_deadline(15.0)
    try:
        assert client.default_branch("owner/repo") == "main"
        client.create_issue_branch("owner/repo", 1, "work")
        client.clone_repository("owner/repo", tmp_path)
        client.close_todo(todo_repository="owner/todos", number=1)
    finally:
        reset_queue_deadline(token)

    assert [call.kwargs.get("timeout") for call in run.call_args_list] == [5.0, None]
    assert [call.args[0][:3] for call in popen.call_args_list] == [
        ["gh", "issue", "develop"],
        ["gh", "repo", "clone"],
    ]
    assert [call.kwargs["timeout"] for call in checkout.communicate.call_args_list] == [5.0, 5.0]


def test_server_errors_retry_with_backoff(monkeypatch):
    from workdash.github_client import _run_gh_command_with_retry

    attempts = []
    delays = []

    def run(command, **kwargs):
        attempts.append(command)
        if len(attempts) <= 5:
            raise subprocess.CalledProcessError(1, command, stderr="HTTP 503: unavailable")
        return subprocess.CompletedProcess(command, 0, stdout="ok")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("workdash.github_client.time.sleep", delays.append)
    result = _run_gh_command_with_retry(
        ["gh", "api", "repos/o/r"], not_found_message="missing", failure_message_prefix="failed"
    )
    assert result.stdout == "ok"
    assert len(attempts) == 6
    assert len(delays) == 5
    assert all(delay >= 2 * 2**index for index, delay in enumerate(delays))
    assert all(first < second for first, second in zip(delays, delays[1:]))


def test_launch_context_server_errors_use_exponential_backoff(monkeypatch):
    now = datetime.now(UTC)
    item = WorkItem(
        WorkItemKind.TRACKED_ISSUE,
        WorkItemType.ISSUE,
        "o/r",
        1,
        "issue",
        now,
        now,
        "https://github.com/o/r/issues/1",
    )
    delays = []
    attempts = []

    def run(command, **kwargs):
        attempts.append(command)
        if len(attempts) <= 5:
            raise subprocess.CalledProcessError(1, command, stderr="HTTP 503: unavailable")
        return subprocess.CompletedProcess(command, 0, stdout='{"title": "issue"}')

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("workdash.github_client.time.sleep", delays.append)
    assert GitHubClient().fetch_launch_context(item)["title"] == "issue"
    assert delays == [github_client_module._TRANSIENT_RETRY_DELAY_SECONDS * 2**i for i in range(5)]
