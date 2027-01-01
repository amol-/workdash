"""GitHub data access wrappers."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from .git import is_todo_target
from .log_diagnostics import safe_error
from .models import WorkItem, WorkItemKind, WorkItemType
from .work_state import (
    CI_CONFIRMATION_INTERVAL,
    CIConfirmation,
    IssueWorkState,
    PullRequestWorkState,
    ScopedReadyWork,
    _actionable_feedback,
    effective_ci_status,
    parse_github_datetime,
    select_ready_work,
)

logger = logging.getLogger(__name__)

_RELEASE_SOCKET_TIMEOUT_SECONDS = 30
_BRANCH_LOOKUP_TIMEOUT_SECONDS = 10
# GitHub computes mergeability in the background after it is first asked for,
# so an UNKNOWN answer is asked once more after this delay.
_MERGEABILITY_RETRY_DELAY_SECONDS = 3.0
# Keeps one aliased pull request query well within GitHub's 10 second query timeout:
# a pull request with a hundred checks takes about half a second.
_PULL_REQUESTS_PER_QUERY = 10
_PUSH_PERMISSIONS = {"WRITE", "MAINTAIN", "ADMIN"}
_FAILED_RESULTS = {
    "FAILURE",
    "ERROR",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
}
_PENDING_RESULTS = {"PENDING", "EXPECTED"}
_SUCCESSFUL_RESULTS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
# Nobody closes an issue with more than a handful of pull requests.
_ISSUE_FRAGMENT = """
fragment ReadyIssue on Issue {
    number title url createdAt updatedAt state body
    repository { nameWithOwner }
    subIssuesSummary { total }
    issueDependenciesSummary { blockedBy }
    closedByPullRequestsReferences(first: 10) {
        nodes { number state repository { nameWithOwner } }
    }
}
"""
_ACTOR = "author { __typename login }"
_CHECK_CONTEXTS = f"""
    {_PAGE_INFO}
    nodes {{
        __typename
        ... on CheckRun {{
            databaseId name status conclusion startedAt
            checkSuite {{ app {{ slug }} workflowRun {{ databaseId runNumber runAttempt workflow {{ databaseId }} }} }}
        }}
        ... on StatusContext {{ context state }}
    }}
"""
# Per pull request feedback lists stop at GitHub's page size of 100, keeping the
# newest entries.
_PULL_REQUEST_FRAGMENT = f"""
fragment ReadyPullRequest on PullRequest {{
    number title url createdAt updatedAt state
    {_ACTOR}
    repository {{ nameWithOwner }}
    headRefOid mergedAt maintainerCanModify
    headRef {{ refUpdateRule {{ viewerCanPush }} }}
    headRepository {{ viewerPermission }}
    baseRepository {{ viewerPermission }}
    baseRefName baseRef {{ target {{ oid }} }} mergeable reviewDecision
    closingIssuesReferences(first: 10) {{
        nodes {{ number title url createdAt updatedAt body repository {{ nameWithOwner }} }}
    }}
    commits(last: 1) {{
        nodes {{ commit {{
            oid
            statusCheckRollup {{ contexts(first: 100) {{ {_CHECK_CONTEXTS} }} }}
        }} }}
    }}
    reviewRequests(first: 100) {{
        nodes {{ requestedReviewer {{ __typename ... on User {{ login }} }} }}
    }}
    latestOpinionatedReviews(first: 100) {{
        pageInfo {{ hasNextPage }}
        nodes {{ state url submittedAt isMinimized commit {{ oid }} {_ACTOR} }}
    }}
    reviews(last: 100) {{ nodes {{ state body url submittedAt isMinimized {_ACTOR} }} }}
    reviewThreads(last: 100) {{
        pageInfo {{ hasPreviousPage }}
        nodes {{ isResolved isOutdated
            comments(last: 10) {{ nodes {{ url publishedAt isMinimized {_ACTOR} }} }}
        }}
    }}
    comments(last: 100) {{ nodes {{ url createdAt isMinimized {_ACTOR} }} }}
}}
"""


_LAUNCH_ISSUE_CONTEXT_JSON_FIELDS = (
    "number,title,body,author,assignees,labels,url,state,createdAt,updatedAt,comments"
)
_LAUNCH_PR_CONTEXT_JSON_FIELDS = (
    "number,title,body,author,assignees,labels,url,state,createdAt,updatedAt,"
    "isDraft,reviewDecision,additions,deletions,changedFiles,headRefName,headRefOid,baseRefName,"
    "comments,reviews"
)
_ANALYSIS_ISSUE_CONTEXT_JSON_FIELDS = (
    "number,title,body,author,assignees,labels,url,state,createdAt,updatedAt,comments"
)
_ANALYSIS_PR_CONTEXT_JSON_FIELDS = (
    "number,title,body,author,assignees,labels,url,state,createdAt,updatedAt,"
    "isDraft,reviewDecision,additions,deletions,changedFiles,headRefName,baseRefName,"
    "comments,reviews"
)
_HEAD_METADATA_JSON_FIELDS = "headRefName,headRepository,headRepositoryOwner"
_BASE_METADATA_JSON_FIELDS = "baseRefName,headRepository,headRepositoryOwner"


TODO_LABEL = "workdash-todo"

_TODO_METADATA_VERSION = 1
_METADATA_BLOCK_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_ISSUE_NUMBER_RE = re.compile(r"/issues/(\d+)$")


def todo_target_from_body(body: object) -> str | None:
    """Read the todo target recorded in a todo issue body.

    Absent, unparseable, or unexpected metadata means the todo has no target;
    a hand-edited issue body must never break a dashboard refresh.
    """

    if not isinstance(body, str):
        return None
    match = _METADATA_BLOCK_RE.search(body)
    if match is None:
        return None
    try:
        metadata = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(metadata, dict):
        return None
    target = metadata.get("target")
    if isinstance(target, str) and is_todo_target(target):
        return target
    return None


def is_missing_repository_error(gh_message: str) -> bool:
    """Report whether a gh failure message says the repository does not exist.

    The todo repository is allowed to not exist until the first capture, so
    callers need to tell this failure apart from every other gh failure. gh
    names the same missing repository differently per endpoint: GraphQL-backed
    issue commands fail to resolve it, while REST calls such as label creation
    report an HTTP 404. Only those two shapes count, so an unrelated failure
    that merely mentions 404 or a not-found reference, and authentication or
    permission failures, are not mistaken for a missing repository.
    """

    message = gh_message.lower()
    return any(marker in message for marker in ("could not resolve to a repository", "http 404"))


_GITHUB_HOSTS = {"github.com", "www.github.com"}
_ITEM_SEGMENT_TYPES = {"pull": WorkItemType.PR, "issues": WorkItemType.ISSUE}
_NUMBER_RE = re.compile(r"^\d+$")


@dataclass(frozen=True, slots=True)
class ParsedGitHubItemURL:
    """A parsed GitHub issue or pull request URL."""

    repo: str
    number: int
    item_type: WorkItemType
    canonical_url: str


def parse_github_item_url(url: str) -> ParsedGitHubItemURL | None:
    """Parse a GitHub issue/PR URL, ignoring trailing path/query/fragment.

    Returns ``None`` for any input that does not name a GitHub issue or
    pull request: wrong host, wrong path shape, or a non-numeric item
    number.
    """

    if not isinstance(url, str):
        return None
    stripped = url.strip()
    if not stripped:
        return None
    try:
        parts = urlsplit(stripped)
        # Reject malformed ports before canonicalizing the URL without its port.
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    if parts.hostname is None or parts.hostname.lower() not in _GITHUB_HOSTS:
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) < 4:
        return None
    owner, repository, kind_segment, number_segment = segments[:4]
    if not owner or not repository:
        return None
    item_type = _ITEM_SEGMENT_TYPES.get(kind_segment)
    if item_type is None:
        return None
    if not _NUMBER_RE.match(number_segment):
        return None
    try:
        number = int(number_segment)
    except ValueError:
        return None
    canonical_url = f"https://github.com/{owner}/{repository}/{kind_segment}/{number}"
    return ParsedGitHubItemURL(
        repo=f"{owner}/{repository}",
        number=number,
        item_type=item_type,
        canonical_url=canonical_url,
    )


# GitHub returns at most 100 search results per page.
_ITEMS_FETCH_LIMIT = 100
_REVIEW_STATUS_PRS_PER_QUERY = _ITEMS_FETCH_LIMIT
_PR_JSON_FIELDS = "id,number,title,url,createdAt,updatedAt,isDraft,repository"
# `gh search prs` cannot report the CI result, review decision, or pending
# review requests shown next to authored PRs.
_AUTHORED_CI_SELECTION = (
    "commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } "
    "reviewDecision reviewRequests { totalCount }"
)
# GraphQL selection for the review threads of an authored pull request, so a
# reviewer's comment nobody resolved yet can be told apart from no review at
# all. Nobody leaves more than 100 threads on one pull request.
_UNRESOLVED_THREADS_SELECTION = "reviewThreads(first: 100) { nodes { isResolved } }"
# GraphQL selection naming the issues a pull request closes, so the pull request
# can take the place of that issue on the dashboard. Nobody links a pull request
# to more than a handful of issues.
_CLOSING_ISSUES_SELECTION = (
    "closingIssuesReferences(first: 5) { nodes { number repository { nameWithOwner } } }"
)
# `search` returns a union type, so PullRequest and Issue each need their own
# inline fragment even though they ask for the same fields.
_ISSUE_FIELDS = "id number title url createdAt updatedAt state repository { nameWithOwner } subIssuesSummary { total }"
_RECENT_TRACKED_ITEM_FRAGMENT = (
    "__typename "
    "... on PullRequest { id number title url createdAt updatedAt state repository { nameWithOwner } } "
    f"... on Issue {{ {_ISSUE_FIELDS} }}"
)
_TRANSIENT_RETRIES = 6
_TRANSIENT_RETRY_DELAY_SECONDS = 4.0
# gh never surfaces the `Retry-After` header on rate-limit errors (it is
# dropped before the CLI formats its error text), so this is a fixed stand-in
# for GitHub's own guidance to wait about a minute before retrying.
_RATE_LIMIT_RETRY_DELAY_SECONDS = 70.0
# gh surfaces transient API failures in several shapes we've seen in the wild:
#   - "HTTP 5xx: ..." / "non-200 OK status code: 5xx ..." (5xx server errors)
#   - "HTTP 429" / "API rate limit exceeded" / "abuse detection" (rate limiting)
#   - "dial tcp ... no such host" / "connection reset" / "i/o timeout" ... (network)
#   - "result of a timeout" (GraphQL execution timeout, sometimes with HTTP 200)
#   - "unexpected end of JSON input" (GraphQL timeout cutting off an HTTP 200 body)
# Each of these can succeed on a later retry, so the caller should retain the
# URL in the included-items store and retry on the next refresh.
_TRANSIENT_HTTP_STATUS_RE = re.compile(r"(?:HTTP |status code:?\s*)5\d{2}", re.IGNORECASE)
# Rate-limit shapes get the fixed _RATE_LIMIT_RETRY_DELAY_SECONDS instead of the
# exponential backoff: retrying a rate limit after a few seconds just digs the
# penalty deeper, unlike a 5xx or network blip.
_RATE_LIMIT_SUBSTRINGS = (
    "http 429",
    "rate limit",
    "abuse detection",
)
_TRANSIENT_SUBSTRINGS = (
    *_RATE_LIMIT_SUBSTRINGS,
    "dial tcp",
    "error connecting to api.github.com",
    "connection refused",
    "connection reset",
    "no such host",
    "i/o timeout",
    "result of a timeout",
    "context deadline exceeded",
    "unexpected end of json input",
    "eof",
)
_REPOSITORY_AUTHORIZATION_SUBSTRINGS = (
    "resource protected by organization saml enforcement",
    "saml enforcement",
    "must grant your oauth token access",
    "organization has enabled oauth app access restrictions",
)


class BlockerLookupError(RuntimeError):
    """An open blocked issue's blockers could not be identified."""


def _lookup_error(subject: str, error: RuntimeError | OSError) -> RuntimeError:
    """Return the lookup failure to defer, keeping a RuntimeError intact.

    A raw OSError carries no subject, so it is wrapped in one that names the
    issue, blocker, or pull request the lookup was for.
    """
    if isinstance(error, RuntimeError):
        return error
    return RuntimeError(f"Could not inspect {subject}: {error}")


class MergeHeadChangedError(RuntimeError):
    """A SHA-pinned merge was rejected because the head changed."""


class MergeConflictError(RuntimeError):
    """A pull request merge was rejected because of conflicts."""


class TransientFetchError(RuntimeError):
    """Raised when a gh command failed with a retryable network/5xx/429 error.

    Callers that maintain a persistent store of URLs should retain the
    entry so the next refresh can try again.
    """


def _is_transient_gh_error(error: subprocess.CalledProcessError) -> bool:
    stderr = (error.stderr or "").strip()
    if not stderr:
        return False
    if _TRANSIENT_HTTP_STATUS_RE.search(stderr):
        return True
    stderr_lower = stderr.lower()
    return any(needle in stderr_lower for needle in _TRANSIENT_SUBSTRINGS)


def _is_rate_limit_error(stderr: str) -> bool:
    stderr_lower = stderr.lower()
    return any(needle in stderr_lower for needle in _RATE_LIMIT_SUBSTRINGS)


def _is_repository_authorization_error(message: str) -> bool:
    message_lower = message.lower()
    return any(needle in message_lower for needle in _REPOSITORY_AUTHORIZATION_SUBSTRINGS)


def _extract_ci_state(entry: dict[str, object]) -> str | None:
    """Return the CI result GitHub rolled up for a pull request's head commit.

    Only the GraphQL authored search asks for it, so every other payload yields
    no result at all, as does a pull request whose checks GitHub has not rolled
    up or that has no checks configured.

    :param dict entry: One raw pull request payload.
    """

    commits = entry.get("commits")
    if commits is None:
        return None
    # A pull request always has a head commit, but GitHub reports no rollup at
    # all when it has no checks configured or has not rolled them up yet.
    rollup = commits["nodes"][0]["commit"]["statusCheckRollup"]
    return rollup["state"] if rollup else None


def _extract_pending_review_request(entry: dict[str, object]) -> bool:
    """Report whether a pull request still has an unresolved review request.

    A requested reviewer stays pending until they approve or request changes;
    a comment-only review does not clear the request.

    :param dict entry: One raw pull request payload.
    """

    review_requests = entry.get("reviewRequests")
    if not isinstance(review_requests, dict):
        return False
    total_count = review_requests.get("totalCount")
    return isinstance(total_count, int) and total_count > 0


def _extract_unresolved_comments(entry: dict[str, object]) -> bool:
    """Report whether a pull request has a review thread nobody resolved yet.

    Only the GraphQL authored lookup asks for review threads, so every other
    payload reports none.

    :param dict entry: One raw pull request payload.
    """

    review_threads = entry.get("reviewThreads")
    if review_threads is None:
        return False
    return any(not thread["isResolved"] for thread in review_threads["nodes"])


def _is_unresolvable_item_error(message: str) -> bool:
    """Report whether a GraphQL error says GitHub cannot resolve the queried item.

    A repository that was renamed, deleted, or is no longer visible, and a pull
    request that is gone, are all as inaccessible as an authorization denial:
    the work item cannot be loaded, but every other item still can.
    """

    return "could not resolve to a" in message.lower()


def _accept_summary_error(error: object, data: object, prefix: list[object]) -> bool:
    """Accept only an error attached to an existing issue's summary field."""
    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
        return False
    path = error.get("path")
    if not isinstance(path, list) or path[: len(prefix)] != prefix:
        return False
    if path[len(prefix) :] not in (["subIssuesSummary"], ["subIssuesSummary", "total"]):
        return False
    node = data
    try:
        for part in prefix:
            node = node[part]
    except (KeyError, IndexError, TypeError):
        return False
    if not isinstance(node, dict) or node.get("__typename", "Issue") != "Issue":
        return False
    summary = node.get("subIssuesSummary")
    if summary is None or (isinstance(summary, dict) and summary.get("total") is None):
        node["_summary_error"] = True
    return True


def _sub_issue_total(node: dict, error: Exception) -> int | None:
    summary = node.get("subIssuesSummary")
    total = summary.get("total") if isinstance(summary, dict) else None
    if total is None and node.get("_summary_error"):
        return None
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise error
    return total


def _recent_tracked_items_selection(query: str) -> str:
    """Build the single-page ``search`` selection for the tracked-items GraphQL query."""

    return (
        f"tracked: search(type: ISSUE, first: {_ITEMS_FETCH_LIMIT}, query: {json.dumps(query)}) "
        f"{{ nodes {{ {_RECENT_TRACKED_ITEM_FRAGMENT} }} }}"
    )


def _recent_tracked_item_node_entry(node: object) -> object:
    """Add the ``isPullRequest`` flag ``_parse_recent_tracked_item_payload`` expects.

    GraphQL reports a node's type via ``__typename`` instead of the REST
    search API's ``isPullRequest`` boolean.
    """

    if not isinstance(node, dict):
        return node
    return {**node, "isPullRequest": node.get("__typename") == "PullRequest"}


def _noop_progress_callback(_message: str) -> None:
    """Ignore progress updates when no reporting target is configured."""


def _run_gh_command_with_retry(
    command: list[str],
    *,
    not_found_message: str,
    failure_message_prefix: str,
    report_progress: Callable[[str], None] = _noop_progress_callback,
    retry_label: str | None = None,
    tolerate_partial_response: bool = False,
    deadline: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a ``gh`` subprocess with bounded retry on transient failures.

    Raises ``TransientFetchError`` when retries are exhausted and the
    final failure was classified transient (5xx, 429, rate-limit, common
    network errors). Raises a plain ``RuntimeError`` for permanent errors
    (bad auth, 404, malformed command) so existing callers continue to
    surface the same descriptive message they did before.

    :param bool tolerate_partial_response: Return the output of a failed gh
        command instead of raising when it still printed something. GraphQL
        answers a partially denied query with both data and errors, and gh
        reports that as a failure.
    :param float | None deadline: Monotonic time limit for an optional read; do not retry.
    """

    for attempt in range(_TRANSIENT_RETRIES + 1):
        timeout = None if deadline is None else deadline - time.monotonic()
        if timeout is not None and timeout <= 0:
            raise TransientFetchError(f"{failure_message_prefix}: timed out")
        try:
            return subprocess.run(
                command, check=True, capture_output=True, text=True, timeout=timeout
            )
        except subprocess.TimeoutExpired as error:
            raise TransientFetchError(f"{failure_message_prefix}: timed out") from error
        except FileNotFoundError as error:
            # Missing gh is treated as transient: the user can install it and
            # refresh. Raising a TransientFetchError (itself a RuntimeError)
            # keeps the existing "gh CLI is not installed..." message so
            # pytest.raises(RuntimeError, match=...) still matches, while
            # letting fetch_item_by_url retain the URL for a later retry.
            raise TransientFetchError(not_found_message) from error
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            transient = _is_transient_gh_error(error)
            if transient and tolerate_partial_response and error.stdout:
                try:
                    payload = json.loads(error.stdout)
                except json.JSONDecodeError:
                    payload = None
                if isinstance(payload, dict) and isinstance(payload.get("errors"), list):
                    errors = payload["errors"]
                    summary_errors = 0
                    for entry in errors:
                        path = entry.get("path") if isinstance(entry, dict) else None
                        message = entry.get("message") if isinstance(entry, dict) else None
                        if (
                            isinstance(path, list)
                            and "subIssuesSummary" in path
                            and _accept_summary_error(
                                entry, payload.get("data"), path[: path.index("subIssuesSummary")]
                            )
                        ):
                            summary_errors += 1
                        elif not isinstance(message, str) or not (
                            _is_repository_authorization_error(message)
                            or _is_unresolvable_item_error(message)
                        ):
                            break
                    else:
                        if summary_errors:
                            return subprocess.CompletedProcess(
                                command, error.returncode, stdout=error.stdout, stderr=stderr
                            )
            if deadline is None and attempt < _TRANSIENT_RETRIES and transient:
                if _is_rate_limit_error(stderr):
                    delay = _RATE_LIMIT_RETRY_DELAY_SECONDS
                else:
                    delay = _TRANSIENT_RETRY_DELAY_SECONDS * 2**attempt
                if retry_label is not None:
                    report_progress(
                        f"{retry_label} got transient error, "
                        f"retrying in {delay:.0f}s ({attempt + 1}/{_TRANSIENT_RETRIES})..."
                    )
                time.sleep(delay)
                continue
            message = (
                f"{failure_message_prefix}: "
                f"{stderr or f'process exited with code {error.returncode}'}"
            )
            if transient:
                raise TransientFetchError(message) from error
            if tolerate_partial_response and error.stdout:
                return subprocess.CompletedProcess(
                    command, error.returncode, stdout=error.stdout, stderr=stderr
                )
            raise RuntimeError(message) from error
    raise AssertionError("unreachable: retry loop exited without return or raise")


class AuthoredPullRequest(TypedDict):
    """Raw authored PR record from gh search, normalized for later conversion."""

    id: str | int
    repo: str
    number: int
    title: str
    url: str
    created_at: str
    updated_at: str
    is_draft: bool
    ci_state: str | None
    review_decision: str | None
    review_requested: bool
    has_unresolved_comments: bool


class ReviewRequestedPullRequest(TypedDict):
    """Raw review-requested PR record from gh search, normalized for conversion."""

    id: str | int
    repo: str
    number: int
    title: str
    url: str
    created_at: str
    updated_at: str
    is_draft: bool
    ci_state: str | None
    review_decision: str | None
    review_requested: bool
    has_unresolved_comments: bool


class RecentTrackedItem(TypedDict):
    """Raw issue/PR record from gh search, normalized for later conversion."""

    id: str | int
    repo: str
    number: int
    title: str
    url: str
    created_at: str
    updated_at: str
    is_pull_request: bool
    sub_issue_total: NotRequired[int | None]


class AssignedIssue(TypedDict):
    """Raw assigned issue record from gh search, normalized for conversion."""

    id: str | int
    repo: str
    number: int
    title: str
    url: str
    created_at: str
    updated_at: str
    sub_issue_total: NotRequired[int | None]


class TodoIssue(TypedDict):
    """Raw todo issue record from gh, with its target already decoded."""

    id: str | int
    repo: str
    number: int
    title: str
    url: str
    created_at: str
    updated_at: str
    target: str | None
    sub_issue_total: NotRequired[int | None]


def normalize_authored_pull_request(item: AuthoredPullRequest) -> WorkItem:
    """Convert one raw authored PR payload into the internal WorkItem model."""

    return WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo=item["repo"],
        number=item["number"],
        title=item["title"],
        created_at=parse_github_datetime(item["created_at"]),
        updated_at=parse_github_datetime(item["updated_at"]),
        url=item["url"],
        ci_state=item["ci_state"],
        review_decision=item["review_decision"],
        review_requested=item["review_requested"],
        has_unresolved_comments=item["has_unresolved_comments"],
    )


def normalize_review_requested_pull_request(item: ReviewRequestedPullRequest) -> WorkItem:
    """Convert one raw review-requested PR payload into the internal WorkItem model."""

    return WorkItem(
        kind=WorkItemKind.REVIEW_REQUESTED_PR,
        item_type=WorkItemType.PR,
        repo=item["repo"],
        number=item["number"],
        title=item["title"],
        created_at=parse_github_datetime(item["created_at"]),
        updated_at=parse_github_datetime(item["updated_at"]),
        url=item["url"],
    )


def normalize_recent_tracked_item(item: RecentTrackedItem) -> WorkItem:
    """Convert one raw tracked issue/PR payload into the internal WorkItem model."""

    return WorkItem(
        kind=WorkItemKind.TRACKED_PR if item["is_pull_request"] else WorkItemKind.TRACKED_ISSUE,
        item_type=WorkItemType.PR if item["is_pull_request"] else WorkItemType.ISSUE,
        repo=item["repo"],
        number=item["number"],
        title=item["title"],
        created_at=parse_github_datetime(item["created_at"]),
        updated_at=parse_github_datetime(item["updated_at"]),
        url=item["url"],
        sub_issue_total=item.get("sub_issue_total"),
    )


def normalize_assigned_issue(item: AssignedIssue) -> WorkItem:
    """Convert one raw assigned issue payload into the internal WorkItem model."""

    return WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo=item["repo"],
        number=item["number"],
        title=item["title"],
        created_at=parse_github_datetime(item["created_at"]),
        updated_at=parse_github_datetime(item["updated_at"]),
        url=item["url"],
        sub_issue_total=item.get("sub_issue_total"),
    )


def normalize_todo_issue(item: TodoIssue) -> WorkItem:
    """Convert one raw todo issue payload into the internal WorkItem model.

    A todo issue is assigned to the user, so it belongs to the same work
    category as any other assigned issue; only its target sets it apart.
    """

    return WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo=item["repo"],
        number=item["number"],
        title=item["title"],
        created_at=parse_github_datetime(item["created_at"]),
        updated_at=parse_github_datetime(item["updated_at"]),
        url=item["url"],
        todo_target=item["target"],
        sub_issue_total=item.get("sub_issue_total"),
    )


def normalize_todo_issues(items: list[TodoIssue]) -> list[WorkItem]:
    """Convert todo issue records into internal WorkItems."""

    return [normalize_todo_issue(item) for item in items]


def normalize_assigned_issues(items: list[AssignedIssue]) -> list[WorkItem]:
    """Convert assigned issue records into internal WorkItems."""

    return [normalize_assigned_issue(item) for item in items]


def normalize_authored_pull_requests(items: list[AuthoredPullRequest]) -> list[WorkItem]:
    """Convert authored PR records into internal WorkItems."""

    return [normalize_authored_pull_request(item) for item in items]


def normalize_review_requested_pull_requests(
    items: list[ReviewRequestedPullRequest],
) -> list[WorkItem]:
    """Convert review-requested PR records into internal WorkItems."""

    return [normalize_review_requested_pull_request(item) for item in items]


def normalize_recent_tracked_items(items: list[RecentTrackedItem]) -> list[WorkItem]:
    """Convert tracked issue/PR records into internal WorkItems."""

    return [normalize_recent_tracked_item(item) for item in items]


def merge_normalized_work_items(
    primary_items: list[WorkItem],
    secondary_items: list[WorkItem],
) -> list[WorkItem]:
    """Merge normalized WorkItems with deterministic dedupe semantics.

    Identity is ``(item_type, repo, number)`` so issues and PRs remain independent.
    Output order is stable: primary input order first, then remaining secondary order.
    The ``included`` flag is sticky: if either side of a collision was
    included the surviving record keeps ``included=True``.
    """

    merged_items: list[WorkItem] = []
    indexes_by_identity: dict[tuple[WorkItemType, str, int], int] = {}
    for item in primary_items:
        identity = (item.item_type, item.repo, item.number)
        if identity in indexes_by_identity:
            existing = merged_items[indexes_by_identity[identity]]
            if existing.sub_issue_total is None:
                existing.sub_issue_total = item.sub_issue_total
            continue
        indexes_by_identity[identity] = len(merged_items)
        merged_items.append(item)
    for item in secondary_items:
        identity = (item.item_type, item.repo, item.number)
        if identity in indexes_by_identity:
            existing = merged_items[indexes_by_identity[identity]]
            if item.included:
                existing.included = True
            if existing.sub_issue_total is None:
                existing.sub_issue_total = item.sub_issue_total
            continue
        indexes_by_identity[identity] = len(merged_items)
        merged_items.append(item)
    return merged_items


@dataclass(frozen=True)
class ProjectIssueDetails:
    blocker_count: int | None
    blockers: list[str] | None
    linked_pulls: dict[tuple[str, int], str] | None
    links_complete: bool


@dataclass(frozen=True)
class ProjectPullDetails:
    work: PullRequestWorkState
    draft: bool
    review_requested: bool


@dataclass(frozen=True, slots=True)
class BranchPullRequestFacts:
    """The pull request resolved by branch or by number for branch reporting."""

    number: int
    title: str
    url: str
    state: str
    is_draft: bool = False


class GitHubClient:
    """All GitHub interactions must go through this object."""

    def __init__(self, *, work_state_deadline: float | None = None) -> None:
        self._work_state_deadline = work_state_deadline
        self._ready_ci_confirmations: dict[tuple[str, int], CIConfirmation] = {}

    def close_todo(self, *, todo_repository: str, number: int) -> None:
        """Close an issue in the todo repository."""
        _run_gh(
            ["gh", "issue", "close", str(number), "--repo", todo_repository],
            operation=f"close todo issue {number} in {todo_repository}",
            todo_repository=todo_repository,
        )

    def create_todo(
        self, *, todo_repository: str, text: str, target: str | None = None, body: str | None = None
    ) -> WorkItem:
        """Create a labeled, self-assigned todo issue and return it as a dashboard item.

        :param str todo_repository: Repository that hosts todos, as ``owner/repo``.
        :param str text: Todo text, used as the issue title.
        :param str | None target: Optional repository the todo is about.
        :param str | None body: Optional content appended after the metadata block.
        """

        _ensure_todo_label(todo_repository)
        output = _run_gh(
            [
                "gh",
                "issue",
                "create",
                "--repo",
                todo_repository,
                "--title",
                text,
                "--body",
                _encode_todo_metadata(target) + ("\n" + body if body is not None else ""),
                "--assignee",
                "@me",
                "--label",
                TODO_LABEL,
            ],
            operation=f"create the todo issue in {todo_repository}",
            todo_repository=todo_repository,
        )
        url = output.strip().splitlines()[-1].strip() if output.strip() else ""
        match = _ISSUE_NUMBER_RE.search(url)
        if match is None:
            raise RuntimeError(
                f"Failed to read the new todo issue URL from gh output: {output.strip()!r}"
            )
        captured_at = datetime.now(UTC)
        # A todo is assigned to the user, so it joins the dashboard in the same work
        # category as any other assigned issue; only its target sets it apart.
        return WorkItem(
            kind=WorkItemKind.ASSIGNED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo=todo_repository,
            number=int(match.group(1)),
            title=text,
            created_at=captured_at,
            updated_at=captured_at,
            url=url,
            todo_target=target,
        )

    def issue_node_id(self, repo: str, number: int) -> str:
        """Return the GraphQL node ID of the issue ``repo#number``.

        Raises ``RuntimeError`` when the item does not exist or is not an issue,
        so a sub-issue parent is always a real GitHub issue and never a pull
        request.
        """

        owner, _, name = repo.partition("/")
        query = (
            f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
            # issueOrPullRequest is a union: fields must be selected via an inline
            # fragment, GitHub rejects selecting them directly on the union.
            f"{{ issueOrPullRequest(number: {number}) "
            f"{{ __typename ... on Issue {{ id url }} }} }} }}"
        )
        command = ["gh", "api", "graphql", "-f", f"query={query}"]
        try:
            completed = subprocess.run(command, check=True, capture_output=True, text=True)
        except FileNotFoundError as error:
            raise RuntimeError("gh CLI is not installed or not on PATH.") from error
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            if "could not resolve to an issue or pull request" in stderr.lower():
                raise RuntimeError(
                    f"{repo}#{number} does not exist or is not accessible on GitHub."
                ) from error
            raise RuntimeError(
                f"Failed to look up {repo}#{number}: "
                f"{stderr or f'gh exited with code {error.returncode}'}"
            ) from error
        payload = _parse_json_object(completed.stdout, context=f"issue lookup for {repo}#{number}")
        data = payload.get("data")
        repository = data.get("repository") if isinstance(data, dict) else None
        node = repository.get("issueOrPullRequest") if isinstance(repository, dict) else None
        typename = node.get("__typename") if isinstance(node, dict) else None
        node_id = node.get("id") if isinstance(node, dict) else None
        if node is None:
            raise RuntimeError(f"{repo}#{number} does not exist or is not accessible on GitHub.")
        if typename != "Issue" or not isinstance(node_id, str) or not node_id:
            raise RuntimeError(
                f"{repo}#{number} is not a GitHub issue; a sub-issue parent must be an issue, "
                "not a pull request."
            )
        return node_id

    def create_issue(
        self,
        *,
        repo: str,
        title: str,
        body: str,
        parent_id: str | None = None,
        parent_ref: str | None = None,
        todo: bool = False,
    ) -> WorkItem:
        """Create an issue in ``repo``, optionally as a native sub-issue of a parent.

        :param str repo: Destination repository as ``owner/repo``.
        :param str title: Issue title.
        :param str body: Full Markdown issue body, preserved as given.
        :param str | None parent_id: GraphQL node ID of the parent issue when the
            new issue is a sub-issue.
        :param str | None parent_ref: ``owner/repo#NUMBER`` form of the parent, used
            in error messages.
        :param bool todo: Apply the todo conventions (``workdash-todo`` label and
            self-assignment) because ``repo`` is the configured todo repository.
        """

        if todo:
            _ensure_todo_label(repo)
        # The body goes via stdin, not argv: a long Markdown body would exceed
        # the per-argument length limit and kill the gh process with OSError.
        command = ["gh", "issue", "create", "--repo", repo, "--title", title, "--body-file", "-"]
        if todo:
            command += ["--assignee", "@me", "--label", TODO_LABEL]
        output = _run_gh_operation(
            command, operation=f"create the issue in {repo}", input_text=body
        )
        url = output.strip().splitlines()[-1].strip() if output.strip() else ""
        match = _ISSUE_NUMBER_RE.search(url)
        if match is None:
            raise RuntimeError(
                f"Failed to read the new issue URL from gh output: {output.strip()!r}"
            )
        number = int(match.group(1))
        if parent_id is not None:
            try:
                sub_issue_id = self.issue_node_id(repo, number)
                _add_sub_issue(
                    parent_id=parent_id, sub_issue_id=sub_issue_id, parent_ref=parent_ref or ""
                )
            except RuntimeError as error:
                # Never leave an orphan root issue behind when linking fails.
                try:
                    _run_gh_operation(
                        ["gh", "issue", "close", str(number), "--repo", repo],
                        operation=f"close the unlinked issue {repo}#{number}",
                    )
                    cleanup = " The new issue was closed to avoid leaving an orphan."
                except RuntimeError as close_error:
                    cleanup = (
                        f" Closing the unlinked issue {repo}#{number} also failed: {close_error}"
                    )
                raise RuntimeError(
                    f"Created {url} but failed to link it as a sub-issue of {parent_ref}: "
                    f"{error}{cleanup}"
                ) from error
        captured_at = datetime.now(UTC)
        return WorkItem(
            kind=WorkItemKind.ASSIGNED_ISSUE if todo else WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo=repo,
            number=number,
            title=title,
            created_at=captured_at,
            updated_at=captured_at,
            url=url,
        )

    async def branch_pull_request(
        self, repo: str, branch: str | int
    ) -> BranchPullRequestFacts | None:
        """Look up a PR by branch or by number; only branch discovery can return no PR."""
        lookup = f"{repo}#{branch}" if isinstance(branch, int) else f"branch {branch!r}"
        command = [
            "gh",
            "pr",
            "view",
            str(branch),
            "--repo",
            repo,
            "--json",
            "number,title,url,state,isDraft",
        ]
        try:
            stdout = await _run_branch_lookup(command)
        except TimeoutError as error:
            raise RuntimeError(
                f"Failed to look up the pull request for {lookup}: timed out"
            ) from error
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            if isinstance(branch, str) and "no pull requests found" in stderr.lower():
                return None
            raise RuntimeError(
                f"Failed to look up the pull request for {lookup}: "
                f"{stderr or f'gh exited with code {error.returncode}'}"
            ) from error
        return _parse_branch_pull_request(_parse_json_object(stdout, context="pull request lookup"))

    async def open_branch_pull_request(
        self,
        repo: str,
        branch: str,
        *,
        base_branch: str | None,
        head_owner: str,
        expected_head_sha: str | None = None,
    ) -> BranchPullRequestFacts | None:
        """Find an open PR in the base repository from the specified head owner and branch.

        :param expected_head_sha: If provided, only accept a PR at this commit.
        """
        command = [
            "gh",
            "api",
            "-X",
            "GET",
            f"repos/{repo}/pulls",
            "-f",
            "state=open",
            "-f",
            f"head={head_owner}:{branch}",
            "-F",
            "per_page=1",
            "--hostname",
            "github.com",
        ]
        if base_branch is not None:
            command[9:9] = ["-f", f"base={base_branch}"]
        try:
            stdout = await _run_branch_lookup(command)
        except TimeoutError as error:
            raise RuntimeError(
                f"Failed to list open pull requests for branch {branch!r}: timed out"
            ) from error
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            raise RuntimeError(
                f"Failed to list open pull requests for branch {branch!r}: "
                f"{stderr or f'gh exited with code {error.returncode}'}"
            ) from error
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"Failed to parse gh pull request list JSON: {error.msg}") from error
        if not isinstance(payload, list) or (payload and not isinstance(payload[0], dict)):
            raise RuntimeError(
                "Invalid gh pull request list payload: expected an array of objects."
            )
        if not payload:
            return None
        pull = payload[0]
        if expected_head_sha is not None:
            head = pull.get("head")
            if not isinstance(head, dict) or head.get("sha") != expected_head_sha:
                return None
        return _parse_branch_pull_request(
            {**pull, "url": pull.get("html_url"), "state": "OPEN", "isDraft": pull.get("draft")}
        )

    async def branch_ci_and_closing_issues(
        self, repo: str, number: int, *, public_github: bool = False
    ) -> tuple[str | None, str | None, bool, list[tuple[str, int]]]:
        """Return CI state, review decision, pending review request, and closing issues.

        :param public_github: The PR was discovered in a verified public GitHub repository.
        """
        owner, _, name = repo.partition("/")
        query = (
            f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
            f"{{ pullRequest(number: {number}) "
            f"{{ {_AUTHORED_CI_SELECTION} {_CLOSING_ISSUES_SELECTION} }} }} }}"
        )
        command = ["gh", "api", "graphql"]
        if public_github:
            command.extend(["--hostname", "github.com"])
        command.extend(["-f", f"query={query}"])
        try:
            stdout = await _run_branch_lookup(command)
        except TimeoutError as error:
            raise RuntimeError(
                f"Failed to fetch CI status and closing issues for {repo}#{number}: timed out"
            ) from error
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            raise RuntimeError(
                f"Failed to fetch CI status and closing issues for {repo}#{number}: "
                f"{stderr or f'gh exited with code {error.returncode}'}"
            ) from error
        payload = _parse_json_object(stdout, context="CI status and closing issues lookup")
        data = payload.get("data")
        repository = data.get("repository") if isinstance(data, dict) else None
        pull_request = repository.get("pullRequest") if isinstance(repository, dict) else None
        if not isinstance(pull_request, dict):
            raise RuntimeError(
                f"Invalid gh GraphQL payload for {repo}#{number}: missing pullRequest."
            )
        with _github_payload(f"{repo}#{number}"):
            return (
                _extract_ci_state(pull_request),
                pull_request.get("reviewDecision"),
                _extract_pending_review_request(pull_request),
                _closing_issues(
                    pull_request,
                    references_error="Invalid gh GraphQL payload: missing closingIssuesReferences.",
                    issue_error="Invalid gh GraphQL payload: missing closing issue reference.",
                ),
            )

    def branch_issue(self, repo: str, number: int, *, deadline: float | None = None) -> _IssueInfo:
        """Return the title and url of one issue."""
        command = ["gh", "issue", "view", str(number), "--repo", repo, "--json", "title,url,state"]
        try:
            completed = subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                **(
                    {"timeout": max(0, deadline - time.monotonic())} if deadline is not None else {}
                ),
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"Timed out looking up issue {repo}#{number}.") from error
        except FileNotFoundError as error:
            raise RuntimeError("gh CLI is not installed or not on PATH.") from error
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            raise RuntimeError(
                f"Failed to look up issue {repo}#{number}: "
                f"{stderr or f'gh exited with code {error.returncode}'}"
            ) from error
        payload = _parse_json_object(completed.stdout, context=f"issue lookup for {repo}#{number}")
        title, url, state = payload.get("title"), payload.get("url"), payload.get("state")
        if not isinstance(title, str) or not isinstance(url, str) or not isinstance(state, str):
            raise RuntimeError(
                f"Invalid gh issue payload for {repo}#{number}: missing title, url, or state."
            )
        return _IssueInfo(title=title, url=url, state=state)

    def check_authentication(self) -> str | None:
        gh = shutil.which("gh")
        if gh is None:
            return (
                "gh CLI is not installed or not configured. Run 'workdash --configure' "
                "to install a local copy, or install gh globally from https://cli.github.com/."
            )
        try:
            subprocess.run(
                [gh, "auth", "status"],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError:
            auth_command = shlex.join([gh, "auth", "login"])
            return (
                "gh CLI is not authenticated.\n"
                "Run this command to authenticate the GitHub CLI used by workdash:\n"
                f"  {auth_command}"
            )
        except OSError as error:
            return f"failed to run gh auth status: {error}"
        return None

    def download_release(self, url: str) -> bytes:
        # api.github.com rate-limits unauthenticated calls per IP, which shared CI
        # runners routinely exhaust; a token raises the limit far above CI usage.
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        request: str | urllib.request.Request = url
        if token:
            request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(
                request, timeout=_RELEASE_SOCKET_TIMEOUT_SECONDS
            ) as response:
                return response.read()
        except (OSError, http.client.HTTPException) as error:
            raise RuntimeError(f"Failed to download {url}: {error}") from error

    def release_asset_url(self, url: str, archive_suffix: str) -> str:
        release_bytes = self.download_release(url)
        try:
            release = json.loads(release_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Failed to parse GitHub CLI release metadata: {error}") from error
        assets = release.get("assets") if isinstance(release, dict) else None
        if not isinstance(assets, list):
            raise RuntimeError("GitHub CLI release metadata did not contain an assets list.")
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = asset.get("name")
            download_url = asset.get("browser_download_url")
            if (
                isinstance(name, str)
                and name.endswith(archive_suffix)
                and isinstance(download_url, str)
            ):
                return download_url
        raise RuntimeError(
            f"GitHub CLI latest release did not contain an asset ending with {archive_suffix!r}."
        )

    def confirm_ready_ci(self, state: PullRequestWorkState) -> PullRequestWorkState:
        """Apply stable observed CI to readiness for this pull request."""
        key = (state.item.repo.lower(), state.item.number)
        if (
            state.observed_ci_status in {"passing", "no_checks"}
            and state.state == "OPEN"
            and state.head_writable
            and state.mergeability == "mergeable"
            and not state.reasons
        ):
            confirmation = self._ready_ci_confirmations.setdefault(key, CIConfirmation())
            if confirmation.deadline(state, time.monotonic(), CI_CONFIRMATION_INTERVAL) is None:
                return replace(state, ci_status=effective_ci_status(state))
        else:
            self._ready_ci_confirmations.pop(key, None)
            if state.observed_ci_status not in {None, "passing", "no_checks"}:
                return replace(state, ci_status=effective_ci_status(state))
        return state

    def find_ready_work(
        self,
        *,
        repositories: Sequence[str] = (),
        issue: tuple[str, int] | None = None,
        github_username: str,
        todo_repository: str,
        include_shared_pr_issues: bool = False,
        automerge: bool | None = None,
    ) -> ScopedReadyWork:
        """Return ready issues, actionable pull request work first, oldest first in each group.

        :param Sequence repositories: ``owner/repo`` or ``owner/*`` selectors.
        :param tuple issue: ``(repo, number)`` of the scope issue, instead of repositories.
        """

        states: dict[tuple[str, int], PullRequestWorkState] = {}

        def evaluate(refs):
            try:
                evaluated = self.evaluate_pull_requests(
                    refs, github_username=github_username, todo_repository=todo_repository
                )
            except (RuntimeError, OSError):
                for repo, number in refs:
                    self._ready_ci_confirmations.pop((repo.lower(), number), None)
                raise
            return [self.confirm_ready_ci(state) for state in evaluated]

        blocker_error = None
        blockers: tuple[tuple[str, tuple[str, ...]], ...] = ()
        followed: set[tuple[str, int]] = set()
        if issue is not None:
            issues = self.resolve_issue_scope(*issue, todo_repository=todo_repository)
            scope_issue = issues[0]
            scope = {(entry.item.repo.lower(), entry.item.number) for entry in issues}
            issues, blocker_error, blockers = self._follow_open_blockers(
                issues, todo_repository=todo_repository
            )
            followed = {(entry.item.repo.lower(), entry.item.number) for entry in issues} - scope
        else:
            scope_issue = None
            names: dict[str, str] = {}
            for selector in repositories:
                owner, _, name = selector.partition("/")
                for repo in self._owner_repositories(owner) if name == "*" else [selector]:
                    names.setdefault(repo.lower(), repo)
            issues = []
            for repo in names.values():
                try:
                    issues += self._repository_issues(repo, todo_repository)
                except RuntimeError as error:
                    if repo.lower() != todo_repository.lower() or not is_missing_repository_error(
                        str(error)
                    ):
                        raise
            issue_states: dict[tuple[str, int], IssueWorkState] = {}
            repository_prs = []
            for repo in names.values():
                try:
                    owner, _, name = repo.partition("/")
                    nodes = self._all_nodes(
                        repo,
                        lambda after, owner=owner, name=name: (
                            f"""query ReadyRepositoryPullRequests {{
                                repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{
                                    pullRequests(states: OPEN, first: 100, after: {after}) {{
                                        {_PAGE_INFO}
                                        nodes {{ number }}
                                    }}
                                }}
                            }}"""
                        ),
                        ("repository", "pullRequests"),
                    )
                    repository_prs.extend((repo, node["number"]) for node in nodes)
                except RuntimeError as error:
                    if repo.lower() != todo_repository.lower() or not is_missing_repository_error(
                        str(error)
                    ):
                        raise
            for state in evaluate(repository_prs):
                states[(state.item.repo.lower(), state.item.number)] = state
                if (
                    (state.ready or (automerge and state.state == "OPEN" and state.head_writable))
                    and state.author
                    and state.author.lower() == github_username.lower()
                ):
                    for linked in state.linked_issues:
                        if linked.repo.lower() not in names:
                            issues.append(
                                self.resolve_issue_scope(
                                    linked.repo,
                                    linked.number,
                                    todo_repository=todo_repository,
                                    _states=issue_states,
                                )[0]
                            )
            issues = [
                self.resolve_issue_scope(
                    entry.item.repo,
                    entry.item.number,
                    todo_repository=todo_repository,
                    _states=issue_states,
                )[0]
                if entry.has_sub_issues
                else entry
                for entry in issues
            ]

        issues = list(
            {(entry.item.repo.lower(), entry.item.number): entry for entry in issues}.values()
        )
        resume_pr_stages = issue is not None and scope_issue.has_open_descendants
        # Route each open, unblocked issue's pull requests by whether a followed
        # blocker reached the issue: only those lookups defer on failure.
        pull_requests: dict[tuple[str, int], tuple[str, int]] = {}
        followed_pull_requests: dict[tuple[str, int], tuple[str, int]] = {}
        for entry in issues:
            if not entry.is_open or entry.blocked:
                continue
            key = (entry.item.repo.lower(), entry.item.number)
            refs = followed_pull_requests if key in followed else pull_requests
            for repo, number in entry.open_pull_requests:
                refs[(repo.lower(), number)] = (repo, number)
        states.update(
            {
                (state.item.repo.lower(), state.item.number): state
                for state in evaluate(
                    [ref for key, ref in pull_requests.items() if key not in states]
                )
            }
        )
        # A followed blocker whose pull requests cannot be read is as unworkable as
        # one whose issue lookup failed: defer the error and leave it out of the
        # selection, so other ready work in scope still proceeds.
        try:
            states.update(
                {
                    (state.item.repo.lower(), state.item.number): state
                    for state in evaluate(
                        [ref for key, ref in followed_pull_requests.items() if key not in states]
                    )
                }
            )
        except (RuntimeError, OSError) as lookup_error:
            blocker_error = blocker_error or _lookup_error(
                ", ".join(f"{repo}#{number}" for repo, number in followed_pull_requests.values()),
                lookup_error,
            )
            issues = [
                entry
                for entry in issues
                if (entry.item.repo.lower(), entry.item.number) not in followed
                or all(
                    (repo.lower(), number) in states for repo, number in entry.open_pull_requests
                )
            ]
        selected = select_ready_work(
            issues,
            states,
            github_username,
            include_shared_pr_issues,
            resume_pr_stages=resume_pr_stages,
            automerge=automerge,
            followed=followed,
        )
        if not selected and blocker_error is not None:
            raise blocker_error
        return ScopedReadyWork(selected, scope_issue, () if selected else blockers)

    @staticmethod
    def project_issue_details(
        issues: Sequence[tuple[str, int]], *, github_username: str = ""
    ) -> tuple[
        str, dict[tuple[str, int], ProjectIssueDetails], dict[tuple[str, int], ProjectPullDetails]
    ]:
        """Read GitHub evidence for issues already discovered by the viewer."""
        client = GitHubClient(work_state_deadline=time.monotonic() + 5)

        def query(source: str) -> dict:
            with suppress(RuntimeError, OSError):
                return client._graphql(source, "project details")
            return {}

        details, open_pulls = {}, {}
        for start in range(0, len(issues), 10):
            batch = issues[start : start + 10]
            aliases = " ".join(
                f"i{i}: repository(owner: {json.dumps(repo.split('/')[0])}, "
                f"name: {json.dumps(repo.split('/')[1])}) {{ issue(number: {number}) {{ ...ProjectIssueDetails }} }}"
                for i, (repo, number) in enumerate(batch)
            )
            data = query(
                f"query ProjectIssue {{ viewer {{ login }} {aliases} }} "
                "fragment ProjectIssueDetails on Issue { issueDependenciesSummary { blockedBy } "
                "closedByPullRequestsReferences(first: 10, includeClosedPrs: true) "
                "{ nodes { number state repository { nameWithOwner } } pageInfo { hasNextPage } } }",
            )
            github_username = github_username or (data.get("viewer") or {}).get("login") or ""
            for i, ref in enumerate(batch):
                node = (data.get(f"i{i}") or {}).get("issue") or {}
                count = (node.get("issueDependenciesSummary") or {}).get("blockedBy")
                links, complete = None, False
                with suppress(RuntimeError), _github_payload(str(ref)):
                    connection = node["closedByPullRequestsReferences"]
                    nodes = connection["nodes"]
                    links = {
                        (pr["repository"]["nameWithOwner"], pr["number"]): pr["state"]
                        for pr in nodes
                        if pr is not None
                    }
                    complete = not connection["pageInfo"]["hasNextPage"] and all(nodes)
                    for (repo, number), state in links.items():
                        if state == "OPEN":
                            open_pulls[repo.lower(), number] = repo, number
                details[ref] = ProjectIssueDetails(
                    count, [] if count == 0 else None, links, complete
                )

        for ref, issue in details.items():
            if issue.blocker_count:
                with suppress(RuntimeError, OSError):
                    details[ref] = replace(issue, blockers=client.open_issue_blockers(*ref))

        # Complex review mechanisms are out of scope for this summary. Classify
        # the normal response; leave incomplete evidence unknown rather than recovering it.
        pulls = {}
        refs = list(open_pulls.values())
        for start in range(0, len(refs), _PULL_REQUESTS_PER_QUERY):
            batch = refs[start : start + _PULL_REQUESTS_PER_QUERY]
            aliases = _pull_request_aliases(batch, "...ReadyPullRequest isDraft")
            data = query(f"query ReadyPullRequests {{ {aliases} }} {_PULL_REQUEST_FRAGMENT}")
            for i, (repo, number) in enumerate(batch):
                node = (data.get(f"p{i}") or {}).get("pullRequest")
                if node:
                    subject = f"{repo}#{number}"
                    with suppress(RuntimeError), _github_payload(subject):
                        pulls[repo.lower(), number] = ProjectPullDetails(
                            client._pull_request_state(
                                node,
                                {},
                                github_username,
                                "",
                                subject=subject,
                                observed_checks_only=True,
                            ),
                            node["isDraft"],
                            bool(node["reviewRequests"]["nodes"]),
                        )
        return github_username, details, pulls

    def resolve_issue_scope(
        self,
        repo: str,
        number: int,
        *,
        todo_repository: str,
        _states: dict[tuple[str, int], IssueWorkState] | None = None,
    ) -> list[IssueWorkState]:
        """Return the issue and its native descendants with open-descendant eligibility."""

        with _github_payload(f"{repo}#{number}"):
            if _states is not None and (repo.lower(), number) in _states:
                return [_states[(repo.lower(), number)]]
            root = self._issue_tree(repo, number)
            issues = []

            def visit(node: dict) -> bool:
                state = self._issue_state(node, todo_repository)
                index = len(issues)
                issues.append(state)
                open_descendants = False
                for child in node["subIssues"]["nodes"]:
                    child_state = self._issue_state(child, todo_repository)
                    key = (child_state.item.repo.lower(), child_state.item.number)
                    if _states is not None and key in _states:
                        child_state = _states[key]
                        issues.append(child_state)
                        descendant_open = child_state.has_open_descendants
                    elif child_state.has_sub_issues:
                        descendant_open = visit(
                            self._issue_tree(child_state.item.repo, child_state.item.number)
                        )
                    else:
                        issues.append(child_state)
                        descendant_open = False
                    open_descendants |= child_state.is_open or descendant_open
                issues[index] = replace(state, has_open_descendants=open_descendants)
                if _states is not None:
                    _states[(state.item.repo.lower(), state.item.number)] = issues[index]
                return open_descendants

            visit(root)
            return issues

    def evaluate_pull_requests(
        self,
        pull_requests: Sequence[tuple[str, int]],
        *,
        github_username: str,
        todo_repository: str,
    ) -> list[PullRequestWorkState]:
        """Return the work state of each ``(repo, number)`` pull request, in the same order.

        :param str github_username: The user whose pull requests are their own work.
        :param str todo_repository: Repository whose issues are todos, so a linked
            issue's target is read from its body.
        """

        nodes = self._fetch_pull_requests(pull_requests)
        # GitHub computes mergeability lazily, but reports UNKNOWN for a head it no longer
        # recomputes, so asking a merged or closed one again only costs a call.
        recomputing = [
            index
            for index, node in enumerate(nodes)
            if node["state"] == "OPEN" and node.get("mergeable") == "UNKNOWN"
        ]
        if recomputing:
            time.sleep(_MERGEABILITY_RETRY_DELAY_SECONDS)
            refreshed = self._fetch_pull_requests([pull_requests[index] for index in recomputing])
            for index, node in zip(recomputing, refreshed, strict=True):
                nodes[index] = node
        required_checks: dict[tuple[str, str], frozenset[str] | str | None] = {}
        return [
            self._pull_request_state(
                node, required_checks, github_username, todo_repository, subject=f"{repo}#{number}"
            )
            for (repo, number), node in zip(pull_requests, nodes, strict=True)
        ]

    def merge_pull_request(self, repo: str, number: int, head_sha: str) -> None:
        """Merge a pull request directly on GitHub."""
        settings = json.loads(
            _run_gh(
                ["gh", "api", f"repos/{repo}"],
                operation=f"get {repo} merge methods",
                todo_repository="",
            )
        )
        method = next(
            (
                flag
                for key, flag in (
                    ("allow_squash_merge", "squash"),
                    ("allow_merge_commit", "merge"),
                    ("allow_rebase_merge", "rebase"),
                )
                if settings[key]
            ),
            None,
        )
        if method is None:
            raise RuntimeError(f"No merge method enabled for {repo}.")
        try:
            _run_gh(
                [
                    "gh",
                    "api",
                    "--method",
                    "PUT",
                    f"repos/{repo}/pulls/{number}/merge",
                    "-f",
                    f"merge_method={method}",
                    "-f",
                    f"sha={head_sha}",
                ],
                operation=f"merge {repo}#{number}",
                todo_repository="",
            )
        except RuntimeError as error:
            if "HTTP 409" in str(error):
                raise MergeHeadChangedError(str(error)) from error
            if "Pull Request is not mergeable (HTTP 405)" in str(error):
                pull_request = json.loads(
                    _run_gh(
                        ["gh", "api", f"repos/{repo}/pulls/{number}"],
                        operation=f"get {repo}#{number}",
                        todo_repository="",
                    )
                )
                if pull_request.get("mergeable") is None:
                    time.sleep(_MERGEABILITY_RETRY_DELAY_SECONDS)
                    pull_request = json.loads(
                        _run_gh(
                            ["gh", "api", f"repos/{repo}/pulls/{number}"],
                            operation=f"get {repo}#{number}",
                            todo_repository="",
                        )
                    )
                if pull_request.get("mergeable") is False:
                    raise MergeConflictError(str(error)) from error
            raise

    def linked_open_pull_request(self, item: WorkItem) -> tuple[str, int] | None:
        """Find an issue's linked open pull request without evaluating readiness."""
        owner, name = item.repo.split("/", 1)
        subject = f"{item.repo}#{item.number}"
        after = "null"
        while True:
            query = (
                f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
                f"{{ issue(number: {item.number}) {{ closedByPullRequestsReferences(first: 100, after: {after}) "
                "{ nodes { number state repository { nameWithOwner } } "
                "pageInfo { hasNextPage endCursor } } } } }"
            )
            data = self._graphql(query, subject)
            with _github_payload(subject):
                connection = data["repository"]["issue"]["closedByPullRequestsReferences"]
                for node in connection["nodes"]:
                    if node["state"] == "OPEN":
                        return node["repository"]["nameWithOwner"], node["number"]
                if not connection["pageInfo"]["hasNextPage"]:
                    return None
                after = json.dumps(connection["pageInfo"]["endCursor"])

    def merged_closing_pull_requests(
        self, repo: str, number: int, *, deadline: float | None = None
    ) -> tuple[tuple[str, int], ...]:
        """Return every merged pull request that ever referenced the issue as closing.

        The references accumulate over an issue's lifetime, so the connection is
        paged through rather than read from one window.

        :param float | None deadline: Monotonic time limit for an optional read; do not retry.
        """
        owner, name = repo.split("/", 1)
        subject = f"{repo}#{number}"
        merged = []
        after = "null"
        while True:
            query = (
                f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
                f"{{ issue(number: {number}) {{ closedByPullRequestsReferences(first: 100, after: {after}) "
                "{ nodes { number state repository { nameWithOwner } } "
                "pageInfo { hasNextPage endCursor } } } } }"
            )
            data = self._graphql(query, subject, deadline=deadline)
            with _github_payload(subject):
                connection = data["repository"]["issue"]["closedByPullRequestsReferences"]
                merged.extend(
                    (node["repository"]["nameWithOwner"], node["number"])
                    for node in connection["nodes"]
                    if node["state"] == "MERGED"
                )
                if not connection["pageInfo"]["hasNextPage"]:
                    return tuple(merged)
                after = json.dumps(connection["pageInfo"]["endCursor"])

    def linked_authored_open_pull_request_context(
        self, item: WorkItem, *, github_username: str
    ) -> dict[str, Any] | None:
        """Return launch context for the user's newest open PR that closes the issue."""
        owner, name = item.repo.split("/", 1)
        subject = f"{item.repo}#{item.number}"
        newest = None
        after = "null"
        with _github_payload(subject):
            while True:
                data = self._graphql(
                    f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
                    f"{{ issue(number: {item.number}) {{ closedByPullRequestsReferences(first: 100, after: {after}) "
                    "{ nodes { number title url state createdAt updatedAt author { login } "
                    "repository { nameWithOwner } } "
                    "pageInfo { hasNextPage endCursor } } } } }",
                    subject,
                )
                connection = data["repository"]["issue"]["closedByPullRequestsReferences"]
                for node in connection["nodes"]:
                    if (
                        node["state"] == "OPEN"
                        and _pull_request_kind(node, github_username) is WorkItemKind.AUTHORED_PR
                    ):
                        created = parse_github_datetime(node["createdAt"])
                        if newest is None or created > newest[0]:
                            newest = (created, node)
                if not connection["pageInfo"]["hasNextPage"]:
                    break
                after = json.dumps(connection["pageInfo"]["endCursor"])
            if newest is None:
                return None
            created, node = newest
            pull_request = WorkItem(
                kind=WorkItemKind.AUTHORED_PR,
                item_type=WorkItemType.PR,
                repo=node["repository"]["nameWithOwner"],
                number=node["number"],
                title=node["title"],
                created_at=created,
                updated_at=parse_github_datetime(node["updatedAt"]),
                url=node["url"],
            )
            return self.fetch_launch_context(pull_request)

    def work_pull_request(
        self,
        item: WorkItem,
        *,
        github_username: str,
        todo_repository: str,
        merged_since: datetime | None = None,
    ) -> PullRequestWorkState | None:
        """Return the pull request whose state carries an item's work, ``None`` when it has none.

        That is the item's own pull request, or the user's closing pull request of the
        issue: the open one when there is one, otherwise one that merged before it was
        looked for.
        """

        candidates: list[tuple[str, int]] = []
        if item.item_type == WorkItemType.PR:
            candidates = [(item.repo, item.number)]
        else:
            with _github_payload(f"{item.repo}#{item.number}"):
                entry = self._issue_state(self._issue_tree(item.repo, item.number), todo_repository)
                candidates = [*entry.open_pull_requests, *entry.merged_pull_requests]
        if not candidates:
            return None
        states = self.evaluate_pull_requests(
            candidates, github_username=github_username, todo_repository=todo_repository
        )
        if item.item_type == WorkItemType.PR:
            return states[0]
        # Prefer the same actionable pull request that readiness selects for this issue.
        authored = [
            state
            for state in states
            if state.item.kind is WorkItemKind.AUTHORED_PR
            and (merged_since is None or state.merged_at is None or state.merged_at > merged_since)
        ]
        actionable = [state for state in authored if state.ready]
        if actionable:
            return min(
                actionable,
                key=lambda state: (
                    state.item.created_at,
                    state.item.repo.lower(),
                    state.item.number,
                ),
            )
        return authored[0] if authored else None

    def pull_request_states(
        self, pull_requests: Sequence[tuple[str, int]]
    ) -> dict[tuple[str, int], tuple[str, datetime | None]]:
        """Return each pull request's state and merge time.

        Repeated checks of pull requests that are already tracked only need their state,
        so this reads one metadata query instead of a whole work state evaluation.
        """

        states: dict[tuple[str, int], tuple[str, datetime | None]] = {}
        for start in range(0, len(pull_requests), _PULL_REQUESTS_PER_QUERY):
            batch = pull_requests[start : start + _PULL_REQUESTS_PER_QUERY]
            subject = ", ".join(f"{repo}#{number}" for repo, number in batch)
            data = self._graphql(
                f"query PullRequestStates {{ {_pull_request_aliases(batch, 'state mergedAt')} }}",
                subject,
            )
            with _github_payload(subject):
                for index, pull_request in enumerate(batch):
                    node = data[f"p{index}"]["pullRequest"]
                    merged_at = (
                        parse_github_datetime(node["mergedAt"]) if node["mergedAt"] else None
                    )
                    if node["state"] == "MERGED" and merged_at is None:
                        raise ValueError("Merged pull request has no merge time")
                    states[pull_request] = (node["state"], merged_at)
        return states

    def default_branch(self, repo: str) -> str:
        """Return the repository's GitHub default branch."""
        return json.loads(
            _run_gh(
                ["gh", "api", f"repos/{repo}"],
                operation=f"get {repo} default branch",
                todo_repository="",
            )
        )["default_branch"]

    def fetch_launch_context(self, item: WorkItem) -> dict[str, Any]:
        context = self._fetch_item_context(
            item,
            issue_fields=_LAUNCH_ISSUE_CONTEXT_JSON_FIELDS,
            pr_fields=_LAUNCH_PR_CONTEXT_JSON_FIELDS,
            context_label="launch context",
        )
        if item.item_type == WorkItemType.PR:
            context.update(self._fetch_pr_discussion(item))
        return context

    @classmethod
    def linked_issues_from_context(
        cls, context: dict[str, Any], *, todo_repository: str
    ) -> tuple[WorkItem, ...]:
        """Normalize linked issues already loaded for the prompt, without another lookup."""
        return tuple(
            cls._issue_item(
                {**issue, "repository": {"nameWithOwner": issue["repository"]}}, todo_repository
            )
            for issue in context.get("linkedIssues", ())
        )

    def fetch_review_metadata(self, item: WorkItem) -> dict[str, Any]:
        """Read PR state and refs without evaluating readiness or loading discussion."""
        metadata = self._run_json_command(
            item=item,
            command=[
                "gh",
                "pr",
                "view",
                str(item.number),
                "--repo",
                item.repo,
                "--json",
                "state,headRefOid,baseRefName,isCrossRepository,headRepository,headRepositoryOwner",
            ],
            context_label="review metadata",
        )
        metadata["headRepo"] = self._head_repo_from_payload(metadata, "")
        return metadata

    def fetch_analysis_context(self, item: WorkItem) -> dict[str, Any]:
        return self._fetch_item_context(
            item,
            issue_fields=_ANALYSIS_ISSUE_CONTEXT_JSON_FIELDS,
            pr_fields=_ANALYSIS_PR_CONTEXT_JSON_FIELDS,
            context_label="gh context",
        )

    def fetch_diff(self, item: WorkItem) -> str:
        command = ["gh", "pr", "diff", str(item.number), "--repo", item.repo]
        try:
            completed = subprocess.run(command, check=True, capture_output=True, text=True)
        except FileNotFoundError as error:
            raise RuntimeError(
                "Failed to gather GitHub diff context with gh: "
                "gh CLI is not installed or not on PATH."
            ) from error
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            raise RuntimeError(
                f"Failed to gather gh diff context for {item.item_type.value} "
                f"{item.repo}#{item.number}: "
                f"{stderr or f'process exited with code {error.returncode}'}"
            ) from error
        return completed.stdout

    def fetch_worktree_head(self, item: WorkItem) -> tuple[str, str]:
        payload = self._run_json_command(
            item=item,
            command=[
                "gh",
                "pr",
                "view",
                str(item.number),
                "--repo",
                item.repo,
                "--json",
                _HEAD_METADATA_JSON_FIELDS,
            ],
            context_label="PR head info",
        )
        head_ref = payload.get("headRefName")
        if not isinstance(head_ref, str):
            raise RuntimeError(
                f"Missing or invalid headRefName in gh output for {item.repo}#{item.number}"
            )
        return head_ref, self._head_repo_from_payload(payload, item.repo)

    def fetch_branchdiff_base(self, item: WorkItem) -> tuple[str, str]:
        payload = self._run_json_command(
            item=item,
            command=[
                "gh",
                "pr",
                "view",
                str(item.number),
                "--repo",
                item.repo,
                "--json",
                _BASE_METADATA_JSON_FIELDS,
            ],
            context_label="branchdiff base branch",
        )
        base_ref_name = payload.get("baseRefName")
        if not isinstance(base_ref_name, str) or not base_ref_name.strip():
            raise RuntimeError(
                f"Invalid branchdiff base branch payload for {item.item_type.value} "
                f"{item.repo}#{item.number}: expected a non-empty baseRefName."
            )
        return base_ref_name.strip(), self._head_repo_from_payload(payload, item.repo)

    def create_issue_branch(self, repo: str, number: int, branch: str) -> None:
        """Create a GitHub branch linked to an issue."""
        try:
            subprocess.run(
                ["gh", "issue", "develop", str(number), "--repo", repo, "--name", branch],
                check=True,
                capture_output=True,
                text=True,
            )
        except (FileNotFoundError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(
                f"Failed to create linked branch {branch} for {repo}#{number}."
            ) from exc

    def repository_clone_url(self, repo: str) -> str:
        """Use gh's configured transport so Git can apply the user's URL rewrites."""
        protocol = _run_gh_operation(
            ["gh", "config", "get", "git_protocol", "--host", "github.com"],
            operation="read the configured Git transport",
        ).strip()
        if protocol == "ssh":
            return f"git@github.com:{repo}.git"
        return f"https://github.com/{repo}.git"

    def clone_repository(self, repo: str, target: Path) -> None:
        try:
            subprocess.run(
                ["gh", "repo", "clone", repo, str(target)],
                check=True,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "Failed to clone repository: gh CLI is not installed or not on PATH."
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise RuntimeError(
                f"Failed to clone {repo}: {stderr or f'exit code {exc.returncode}'}"
            ) from exc

    def list_open_authored_prs(
        self,
        author_login: str,
        progress_callback: Callable[[str], None] | None = None,
    ) -> list[AuthoredPullRequest]:
        """List open authored PRs and their CI results across accessible repositories."""

        report_progress = (
            progress_callback if progress_callback is not None else _noop_progress_callback
        )
        parsed_items = self._search_open_pull_requests(
            ["--author", author_login], login=author_login, relationship="authored"
        )
        if not parsed_items:
            return []

        pull_requests = [(item["repo"], item["number"]) for item in parsed_items]
        aliases = _pull_request_aliases(
            pull_requests, f"{_AUTHORED_CI_SELECTION} {_UNRESOLVED_THREADS_SELECTION}"
        )
        ci_command = ["gh", "api", "graphql", "-f", f"query={{ {aliases} }}"]
        failure_message_prefix = f"Failed to inspect authored PR CI for {author_login!r} via gh"
        ci_completed = _run_gh_command_with_retry(
            ci_command,
            not_found_message=(
                "Failed to run gh authored PR CI lookup: gh CLI is not installed or not on PATH."
            ),
            failure_message_prefix=failure_message_prefix,
            tolerate_partial_response=True,
        )
        try:
            ci_payload = json.loads(ci_completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"Failed to parse gh authored PR CI JSON for {author_login!r}: {error.msg}"
            ) from error
        ci_by_alias = ci_payload.get("data") if isinstance(ci_payload, dict) else None
        if not isinstance(ci_by_alias, dict):
            raise RuntimeError(
                f"{failure_message_prefix}: "
                f"{ci_completed.stderr.strip() or 'response contained no data'}"
            )

        errors = ci_payload.get("errors")
        if errors is not None and not isinstance(errors, list):
            raise RuntimeError(f"{failure_message_prefix}: response contained invalid errors.")
        if ci_completed.returncode != 0 and not errors:
            raise RuntimeError(
                f"{failure_message_prefix}: "
                f"{ci_completed.stderr.strip() or 'response contained no errors'}"
            )
        subjects_by_alias = {
            f"p{index}": f"{repo}#{number}" for index, (repo, number) in enumerate(pull_requests)
        }
        skips_by_alias = _aliased_pull_request_skips(
            errors or [], subjects_by_alias, failure_message_prefix
        )

        authored_pull_requests: list[AuthoredPullRequest] = []
        for index, item in enumerate(parsed_items):
            alias = f"p{index}"
            subject = subjects_by_alias[alias]
            skip_reason = skips_by_alias.get(alias)
            if skip_reason is not None:
                report_progress(f"Warning: skipped authored pull request {subject}: {skip_reason}")
                continue
            repository_node = ci_by_alias.get(alias)
            pull_request = (
                repository_node.get("pullRequest") if isinstance(repository_node, dict) else None
            )
            if not isinstance(pull_request, dict):
                raise RuntimeError(
                    f"Invalid gh authored PR CI payload for {subject}: expected an object."
                )
            item["ci_state"] = _extract_ci_state(pull_request)
            item["review_decision"] = pull_request.get("reviewDecision")
            item["review_requested"] = _extract_pending_review_request(pull_request)
            item["has_unresolved_comments"] = _extract_unresolved_comments(pull_request)
            authored_pull_requests.append(item)
        return authored_pull_requests

    def list_actionable_review_prs(
        self,
        reviewer_login: str,
        tracked_pull_requests: Sequence[WorkItem],
        *,
        discovered_cap_reached: Callable[
            [list[WorkItem], set[tuple[WorkItemType, str, int]], datetime], bool
        ]
        | None = None,
        progress_callback: Callable[[str], None] | None = None,
    ) -> tuple[list[WorkItem], set[tuple[WorkItemType, str, int]]]:
        """Return PRs needing review and identities to suppress from tracked results.

        :param discovered_cap_reached: Whether surviving discovered rows strictly newer
            than the oldest hit on this page already fill the dashboard cap.
        """

        report_progress = progress_callback or _noop_progress_callback
        recent_first = ["--sort", "updated", "--order", "desc"]
        report_progress("Fetching open review-requested pull requests...")
        requested_pull_requests = self._search_open_pull_requests(
            [f"user-review-requested:{reviewer_login}", *recent_first],
            login=reviewer_login,
            relationship="review-requested",
        )
        report_progress(
            f"Fetched {len(requested_pull_requests)} open review-requested pull request(s)."
        )

        report_progress("Fetching open reviewed pull requests...")
        reviewed_pull_requests = self._search_open_pull_requests(
            ["--reviewed-by", reviewer_login, *recent_first],
            login=reviewer_login,
            relationship="reviewed",
        )
        report_progress(f"Fetched {len(reviewed_pull_requests)} open reviewed pull request(s).")

        requests_may_be_truncated = len(requested_pull_requests) == _ITEMS_FETCH_LIMIT
        reviews_may_be_truncated = len(reviewed_pull_requests) == _ITEMS_FETCH_LIMIT
        review_items = [
            normalize_review_requested_pull_request(item) for item in requested_pull_requests
        ]
        seen = {(item.repo, item.number) for item in review_items}
        suppressed_reviews: set[tuple[WorkItemType, str, int]] = set()
        # GitHub Search only exposes the first 1,000 matches.
        last_page = 1000 // _ITEMS_FETCH_LIMIT
        for page in range(1, last_page + 1):
            candidates = {}
            for pr in reviewed_pull_requests:
                item = normalize_review_requested_pull_request(pr)
                key = (item.repo, item.number)
                if key not in seen:
                    candidates.setdefault(key, item)

            # Check tracked PRs that either search may have omitted.
            if page == 1 and (requests_may_be_truncated or reviews_may_be_truncated):
                for item in tracked_pull_requests:
                    key = (item.repo, item.number)
                    if key not in seen:
                        candidates.setdefault(key, item)

            if candidates:
                report_progress(f"Checking latest reviews for {len(candidates)} pull request(s)...")
                latest_reviews, pending_requests = self._fetch_review_status(
                    reviewer_login,
                    list(candidates),
                    check_pending_requests=requests_may_be_truncated,
                )
                seen.update(candidates)
                for key, item in candidates.items():
                    submitted_at = latest_reviews[key]
                    if key in pending_requests or (
                        submitted_at is not None and item.updated_at > submitted_at
                    ):
                        review_items.append(replace(item, kind=WorkItemKind.REVIEW_REQUESTED_PR))
                    elif submitted_at is not None:
                        suppressed_reviews.add((item.item_type, item.repo, item.number))

            if len(reviewed_pull_requests) < _ITEMS_FETCH_LIMIT or page == last_page:
                break
            if discovered_cap_reached is not None and discovered_cap_reached(
                review_items,
                suppressed_reviews,
                parse_github_datetime(reviewed_pull_requests[-1]["updated_at"]),
            ):
                break
            report_progress("Fetching more open reviewed pull requests...")
            reviewed_pull_requests = self._search_reviewed_pull_requests_page(
                reviewer_login, page + 1
            )
            report_progress(f"Fetched {len(reviewed_pull_requests)} open reviewed pull request(s).")
        return review_items, suppressed_reviews

    def list_open_assigned_issues(
        self,
        assignee_login: str,
        progress_callback: Callable[[str], None] | None = None,
    ) -> list[AssignedIssue]:
        """List open issues assigned to the given user, most recently updated first."""

        report_progress = (
            progress_callback if progress_callback is not None else _noop_progress_callback
        )
        query = f"is:issue is:open assignee:{assignee_login} sort:updated-desc"
        command = [
            "gh",
            "api",
            "graphql",
            "-f",
            (
                f"query={{ assigned: search(type: ISSUE, first: {_ITEMS_FETCH_LIMIT}, "
                f"query: {json.dumps(query)}) {{ nodes {{ __typename ... on Issue {{ {_ISSUE_FIELDS} }} }} }} }}"
            ),
        ]
        completed = _run_gh_command_with_retry(
            command,
            not_found_message="Failed to run gh assigned issue search: gh CLI is not installed or not on PATH.",
            failure_message_prefix=f"Failed to list open assigned issues for {assignee_login!r} via gh",
            tolerate_partial_response=True,
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"Failed to parse gh assigned issue JSON for {assignee_login!r}: {error.msg}"
            ) from error
        data = payload.get("data") if isinstance(payload, dict) else None
        assigned = data.get("assigned") if isinstance(data, dict) else None
        errors = payload.get("errors") if isinstance(payload, dict) else None
        inaccessible_nodes = set()
        if isinstance(errors, list) and errors:
            for entry in errors:
                message = entry.get("message") if isinstance(entry, dict) else None
                path = entry.get("path") if isinstance(entry, dict) else None
                if (
                    isinstance(path, list)
                    and len(path) > 2
                    and path[:2] == ["assigned", "nodes"]
                    and type(path[2]) is int
                    and path[2] >= 0
                    and _accept_summary_error(entry, data, path[:3])
                ):
                    report_progress(f"Warning: sub-issue lookup failed: {message}")
                    continue
                if not isinstance(message, str) or not (
                    _is_repository_authorization_error(message)
                    or _is_unresolvable_item_error(message)
                ):
                    raise RuntimeError(
                        f"Failed to list open assigned issues for {assignee_login!r} via gh: {message or 'unknown error'}"
                    )
                if (
                    isinstance(path, list)
                    and len(path) > 2
                    and path[:2] == ["assigned", "nodes"]
                    and type(path[2]) is int
                    and path[2] >= 0
                ):
                    inaccessible_nodes.add(path[2])
        nodes = assigned.get("nodes") if isinstance(assigned, dict) else None
        if not isinstance(nodes, list):
            if errors and isinstance(data, dict):
                nodes = []
            else:
                raise RuntimeError(
                    f"Failed to list open assigned issues for {assignee_login!r} via gh: response contained no data"
                )
        items = self._parse_recent_tracked_item_payload(
            [
                _recent_tracked_item_node_entry(node)
                for index, node in enumerate(nodes)
                if node is not None or index not in inaccessible_nodes
            ],
            repositories=[assignee_login],
        )
        return [
            cast(AssignedIssue, {k: v for k, v in item.items() if k != "is_pull_request"})
            for item in items
            if not item["is_pull_request"]
        ]

    def list_open_todo_issues(
        self,
        todo_repository: str,
        progress_callback: Callable[[str], None] | None = None,
    ) -> list[TodoIssue]:
        """List the open todo issues of the todo repository with their targets.

        A todo repository only has to exist once the user captures their first
        todo, so one that is not on GitHub yet simply holds no todo issues.
        """

        report_progress = (
            progress_callback if progress_callback is not None else _noop_progress_callback
        )
        owner, _, name = todo_repository.partition("/")
        command = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
            f"{{ issues(first: {_ITEMS_FETCH_LIMIT}, states: OPEN, labels: [{json.dumps(TODO_LABEL)}], "
            f"orderBy: {{field: CREATED_AT, direction: DESC}}) {{ nodes {{ {_ISSUE_FIELDS} body }} }} }} }}",
        ]
        try:
            completed = _run_gh_command_with_retry(
                command,
                not_found_message=(
                    "Failed to run gh todo issue list: gh CLI is not installed or not on PATH."
                ),
                failure_message_prefix=(
                    f"Failed to list open todo issues in {todo_repository} via gh"
                ),
                tolerate_partial_response=True,
            )
        except TransientFetchError:
            # A retry-exhausted failure says nothing about the repository existing.
            raise
        except RuntimeError as error:
            if not is_missing_repository_error(str(error)):
                raise
            report_progress(f"Todo repository {todo_repository} does not exist yet.")
            return []
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"Failed to parse gh todo issue JSON for {todo_repository}: {error.msg}"
            ) from error
        data = payload.get("data") if isinstance(payload, dict) else None
        errors = payload.get("errors") if isinstance(payload, dict) else None
        for entry in errors if isinstance(errors, list) else []:
            message = entry.get("message") if isinstance(entry, dict) else None
            path = entry.get("path") if isinstance(entry, dict) else None
            if (
                isinstance(path, list)
                and len(path) > 3
                and path[:3] == ["repository", "issues", "nodes"]
                and type(path[3]) is int
                and path[3] >= 0
                and _accept_summary_error(entry, data, path[:4])
            ):
                report_progress(f"Warning: sub-issue lookup failed: {message}")
                continue
            if isinstance(message, str) and is_missing_repository_error(message):
                report_progress(f"Todo repository {todo_repository} does not exist yet.")
                return []
            raise RuntimeError(
                f"Failed to list open todo issues in {todo_repository} via gh: {message or 'unknown error'}"
            )
        data = payload.get("data") if isinstance(payload, dict) else None
        repository = data.get("repository") if isinstance(data, dict) else None
        issues = repository.get("issues") if isinstance(repository, dict) else None
        nodes = issues.get("nodes") if isinstance(issues, dict) else None
        return self._parse_todo_issue_payload(nodes, todo_repository=todo_repository)

    def list_recent_tracked_items(
        self,
        search_scope: str,
        progress_callback: Callable[[str], None] | None = None,
    ) -> list[RecentTrackedItem]:
        """List recently updated open issues/PRs across the tracked search scope.

        ``search_scope`` is the space-joined ``user:``/``repo:`` GitHub search
        qualifiers built from the configured repository selectors; an empty
        scope means nothing is tracked. One aggregated GraphQL ``search`` query
        replaces the old per-repository-batch REST searches. A repository or
        item the scope cannot reach is silently absent from the results,
        exactly like any other GitHub search.
        """

        report_progress = (
            progress_callback if progress_callback is not None else _noop_progress_callback
        )
        if not search_scope:
            return []

        query = f"is:open sort:updated-desc {search_scope}"
        command = [
            "gh",
            "api",
            "graphql",
            "-f",
            "query={ " + _recent_tracked_items_selection(query) + " }",
        ]
        completed = _run_gh_command_with_retry(
            command,
            not_found_message=(
                "Failed to run gh recent tracked item search: "
                "gh CLI is not installed or not on PATH."
            ),
            failure_message_prefix="Failed to list recent tracked items via gh",
            report_progress=report_progress,
            # A repository or item denied mid-scan still answers for the rest
            # of the scope, and gh reports that partial answer as a failure.
            tolerate_partial_response=True,
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"Failed to parse gh recent tracked item JSON: {error.msg}"
            ) from error
        data = payload.get("data") if isinstance(payload, dict) else None
        alias_data = data.get("tracked") if isinstance(data, dict) else None
        errors = payload.get("errors") if isinstance(payload, dict) else None

        nodes: list[object] = []
        if isinstance(errors, list) and errors:
            for entry in errors:
                message = entry.get("message") if isinstance(entry, dict) else None
                path = entry.get("path") if isinstance(entry, dict) else None
                if (
                    isinstance(path, list)
                    and len(path) > 2
                    and path[:2] == ["tracked", "nodes"]
                    and type(path[2]) is int
                    and path[2] >= 0
                    and _accept_summary_error(entry, data, path[:3])
                ):
                    report_progress(f"Warning: sub-issue lookup failed: {message}")
                    continue
                if not isinstance(message, str) or not (
                    _is_repository_authorization_error(message)
                    or _is_unresolvable_item_error(message)
                ):
                    raise RuntimeError(
                        f"Failed to list recent tracked items via gh: {message or 'unknown error'}"
                    )
            # A denied or unresolvable repository/item in the scope still
            # answers with whatever it could resolve.
            resolved_nodes = alias_data.get("nodes") if isinstance(alias_data, dict) else None
            if isinstance(resolved_nodes, list):
                nodes.extend(resolved_nodes)
        else:
            if not isinstance(alias_data, dict):
                raise RuntimeError(
                    "Failed to list recent tracked items via gh: "
                    f"{completed.stderr.strip() or 'response contained no data'}"
                )
            resolved_nodes = alias_data.get("nodes")
            if not isinstance(resolved_nodes, list):
                raise RuntimeError(
                    "Invalid gh recent tracked item payload: expected a nodes array."
                )
            nodes.extend(resolved_nodes)

        return self._parse_recent_tracked_item_payload(
            [_recent_tracked_item_node_entry(node) for node in nodes],
            repositories=[search_scope],
        )

    def fetch_linked_issues(
        self,
        pull_requests: list[tuple[str, int]],
        progress_callback: Callable[[str], None] | None = None,
    ) -> dict[tuple[str, int], list[tuple[str, int]]]:
        """Map each ``(repo, number)`` pull request to the issues it closes.

        Pull requests that close no issue are absent from the result. Every
        closing issue is reported, because a caller hiding covered work and a
        caller naming a worktree do not accept the same issues. A pull request
        GitHub denies or cannot resolve is reported through the progress callback
        and left out.

        :param list pull_requests: ``(repo, number)`` pairs to look up.
        """

        report_progress = (
            progress_callback if progress_callback is not None else _noop_progress_callback
        )
        linked_issues, skips = self._lookup_closing_issues(pull_requests)
        for subject, reason in skips.items():
            report_progress(f"Warning: skipped linked issue lookup for {subject}: {reason}")
        return linked_issues

    def fetch_linked_issues_for_pull_request(
        self, repo: str, number: int, *, deadline: float | None = None
    ) -> list[tuple[str, int]]:
        """List the issues one pull request closes.

        Coding sessions use this lookup to resolve PR targets to their issues,
        without evaluating PR readiness.

        Returns an empty list when it closes no issue. Raises ``RuntimeError``
        carrying GitHub's reason when the lookup is denied or cannot be resolved,
        so an unknown answer never passes for a pull request without linked issues.

        :param str repo: Repository of the pull request.
        :param int number: Pull request number.
        """

        linked_issues, skips = self._lookup_closing_issues([(repo, number)], deadline=deadline)
        if skips:
            raise RuntimeError(skips[f"{repo}#{number}"])
        return linked_issues.get((repo, number), [])

    def fetch_item(
        self, repo: str, number: int, *, github_username: str, todo_repository: str
    ) -> WorkItem | None:
        """Look up one issue or pull request by number, whatever its state.

        Returns ``None`` when GitHub cannot resolve the repository or the item, or
        denies access to it. Every other failure raises, so a GitHub outage is never
        mistaken for a missing item.

        :param str todo_repository: Repository whose issues are todos, so their
            target is read from the issue body.
        """

        subject = f"{repo}#{number}"
        owner, _, name = repo.partition("/")
        fields = "title url createdAt updatedAt author { login }"
        command = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
            f"{{ nameWithOwner issueOrPullRequest(number: {number}) {{ __typename "
            f"... on Issue {{ {_ISSUE_FIELDS} body }} "
            f"... on PullRequest {{ {fields} state {_AUTHORED_CI_SELECTION} "
            f"{_UNRESOLVED_THREADS_SELECTION} {_CLOSING_ISSUES_SELECTION} }} }} }} }}",
        ]
        failure_message_prefix = f"Failed to look up {subject} via gh"
        completed = _run_gh_command_with_retry(
            command,
            not_found_message="Failed to run gh item lookup: gh CLI is not installed or not on PATH.",
            failure_message_prefix=failure_message_prefix,
            # gh reports "could not resolve" and access denials as a failed command
            # that still prints the GraphQL errors.
            tolerate_partial_response=True,
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"Failed to parse gh item JSON for {subject}: {error.msg}"
            ) from error
        data = payload.get("data") if isinstance(payload, dict) else None
        errors = payload.get("errors") if isinstance(payload, dict) else None
        for entry in errors if isinstance(errors, list) else []:
            message = entry.get("message") if isinstance(entry, dict) else None
            if _accept_summary_error(entry, data, ["repository", "issueOrPullRequest"]):
                continue
            if isinstance(message, str) and (
                _is_unresolvable_item_error(message) or _is_repository_authorization_error(message)
            ):
                return None
            raise RuntimeError(f"{failure_message_prefix}: {message or 'unknown error'}")
        data = payload.get("data") if isinstance(payload, dict) else None
        repository = data.get("repository") if isinstance(data, dict) else None
        node = repository.get("issueOrPullRequest") if isinstance(repository, dict) else None
        if node is None and isinstance(repository, dict):
            return None
        context = f"Invalid gh item payload for {subject}"
        if not isinstance(node, dict):
            raise RuntimeError(f"{context}: missing repository.issueOrPullRequest.")
        repo = repository.get("nameWithOwner")
        typename = node.get("__typename")
        invalid_fields = RuntimeError(f"{context}: missing or invalid fields.")
        if typename not in {"Issue", "PullRequest"} or not isinstance(repo, str):
            raise invalid_fields
        title, url, created_at, updated_at = _item_text_fields(node, invalid_fields)
        if typename == "Issue":
            total = _sub_issue_total(
                node, RuntimeError(f"{context}: invalid subIssuesSummary.total.")
            )
            return WorkItem(
                kind=WorkItemKind.TRACKED_ISSUE,
                item_type=WorkItemType.ISSUE,
                repo=repo,
                number=number,
                title=title,
                created_at=parse_github_datetime(created_at),
                updated_at=parse_github_datetime(updated_at),
                url=url,
                state=node.get("state", "OPEN"),
                sub_issue_total=total,
                has_sub_issues=(total or 0) > 0,
                todo_target=todo_target_from_body(node.get("body"))
                if repo.lower() == todo_repository.lower()
                else None,
            )
        kind = _pull_request_kind(node, github_username)
        # Only an issue in the pull request's own repository can name its worktree.
        closing_issues = _linked_closing_issues(node, subject)
        return WorkItem(
            kind=kind,
            item_type=WorkItemType.PR,
            repo=repo,
            number=number,
            title=title,
            created_at=parse_github_datetime(created_at),
            updated_at=parse_github_datetime(updated_at),
            url=url,
            state=node.get("state", "OPEN"),
            ci_state=_extract_ci_state(node),
            review_decision=node.get("reviewDecision"),
            review_requested=_extract_pending_review_request(node),
            has_unresolved_comments=_extract_unresolved_comments(node),
            closing_issue_numbers=tuple(
                sorted(
                    issue_number
                    for issue_repo, issue_number in closing_issues
                    if issue_repo == repo
                )
            ),
        )

    def fetch_item_by_url(
        self,
        parsed_url: ParsedGitHubItemURL,
        github_username: str,
        progress_callback: Callable[[str], None] | None = None,
    ) -> WorkItem | None:
        """Fetch a single issue or pull request described by ``parsed_url``.

        A pull request authored by ``github_username`` is the user's own work,
        so it is included as an authored pull request rather than as one waiting
        to be looked at.

        Returns a ``WorkItem`` when the item is OPEN. Returns ``None`` for
        permanent-drop cases: state != OPEN (closed/merged), an inaccessible
        item, or a permanent ``gh`` command error. Raises ``TransientFetchError``
        when the URL should be retained for a later retry.
        """

        if parsed_url.item_type == WorkItemType.ISSUE:
            owner, _, name = parsed_url.repo.partition("/")
            command = [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
                f"{{ issue(number: {parsed_url.number}) {{ {_ISSUE_FIELDS} }} }} }}",
            ]
            try:
                completed = _run_gh_command_with_retry(
                    command,
                    not_found_message="Failed to run gh item view: gh CLI is not installed or not on PATH.",
                    failure_message_prefix=f"Failed to view issue {parsed_url.repo}#{parsed_url.number} via gh",
                    tolerate_partial_response=True,
                )
            except TransientFetchError:
                raise
            except RuntimeError:
                return None
            try:
                payload = json.loads(completed.stdout)
                if not isinstance(payload, dict):
                    raise ValueError("expected an object")
                errors = payload.get("errors", [])
                if errors:
                    if not isinstance(errors, list) or any(
                        not isinstance(error, dict) or not isinstance(error.get("message"), str)
                        for error in errors
                    ):
                        raise ValueError("invalid errors")
                    remaining_errors = []
                    for error in errors:
                        if _accept_summary_error(
                            error, payload.get("data"), ["repository", "issue"]
                        ):
                            if progress_callback is not None:
                                progress_callback(
                                    f"Warning: sub-issue lookup failed: {error['message']}"
                                )
                        else:
                            remaining_errors.append(error)
                    errors = remaining_errors
                    if errors:
                        if all(
                            "bad credentials" in error["message"].lower()
                            or _is_repository_authorization_error(error["message"])
                            or error.get("path") in (None, ["repository"], ["repository", "issue"])
                            and (
                                error.get("type") == "NOT_FOUND"
                                or error["message"].startswith(
                                    (
                                        "Could not resolve to a Repository",
                                        "Could not resolve to an Issue",
                                    )
                                )
                            )
                            for error in errors
                        ):
                            return None
                        raise ValueError(" ".join(error["message"] for error in errors))
                repository = payload["data"]["repository"]
                if repository is None or repository["issue"] is None:
                    return None
                node = repository["issue"]
                state = node["state"]
                if not isinstance(state, str):
                    raise ValueError("invalid state")
                if state.upper() != "OPEN":
                    return None
                total = _sub_issue_total(node, ValueError("invalid sub-issue count"))
                title, url, created, updated = (
                    node[key] for key in ("title", "url", "createdAt", "updatedAt")
                )
                if not all(isinstance(value, str) for value in (title, url, created, updated)):
                    raise ValueError("missing required fields")
                return WorkItem(
                    kind=WorkItemKind.TRACKED_ISSUE,
                    item_type=WorkItemType.ISSUE,
                    repo=parsed_url.repo,
                    number=parsed_url.number,
                    title=title,
                    url=url,
                    created_at=parse_github_datetime(created),
                    updated_at=parse_github_datetime(updated),
                    included=True,
                    sub_issue_total=total,
                    has_sub_issues=(total or 0) > 0,
                )
            except (ValueError, KeyError, TypeError, RuntimeError) as error:
                raise TransientFetchError(
                    f"Malformed gh view payload for {parsed_url.repo}#{parsed_url.number}: {error}"
                ) from error

        kind_subcommand = "pr" if parsed_url.item_type == WorkItemType.PR else "issue"
        command = [
            "gh",
            kind_subcommand,
            "view",
            str(parsed_url.number),
            "--repo",
            parsed_url.repo,
            "--json",
            "number,title,url,createdAt,updatedAt,state,author",
        ]
        try:
            completed = _run_gh_command_with_retry(
                command,
                not_found_message=(
                    "Failed to run gh item view: gh CLI is not installed or not on PATH."
                ),
                failure_message_prefix=(
                    f"Failed to view {parsed_url.item_type.value} "
                    f"{parsed_url.repo}#{parsed_url.number} via gh"
                ),
            )
        except TransientFetchError:
            raise
        except RuntimeError:
            # Permanent error (e.g. 404 "not found", bad auth). Treat as gone
            # so the caller drops the URL from the store.
            return None
        # Malformed responses from gh are treated as transient so a botched
        # upstream response does not silently prune a valid URL from the store.
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise TransientFetchError(
                f"Malformed gh view JSON for {parsed_url.repo}#{parsed_url.number}: {error.msg}"
            ) from error
        if not isinstance(payload, dict):
            raise TransientFetchError(
                f"Malformed gh view payload for {parsed_url.repo}#{parsed_url.number}: "
                "expected an object."
            )
        state = payload.get("state")
        if not isinstance(state, str):
            raise TransientFetchError(
                f"Malformed gh view payload for {parsed_url.repo}#{parsed_url.number}: "
                "missing state."
            )
        if state.upper() != "OPEN":
            return None
        title, url, created_at, updated_at = _item_text_fields(
            payload,
            TransientFetchError(
                f"Malformed gh view payload for {parsed_url.repo}#{parsed_url.number}: "
                "missing required fields."
            ),
        )
        # Convert parse errors into TransientFetchError so the included-items
        # store keeps the URL for a later retry instead of aborting the refresh
        # (other callers of parse_github_datetime still want the plain RuntimeError).
        try:
            created_at_parsed = parse_github_datetime(created_at)
            updated_at_parsed = parse_github_datetime(updated_at)
        except RuntimeError as error:
            raise TransientFetchError(
                f"gh payload contains invalid timestamp for "
                f"{parsed_url.repo}#{parsed_url.number}: {error}"
            ) from error
        kind = _pull_request_kind(payload, github_username)
        if parsed_url.item_type != WorkItemType.PR:
            kind = WorkItemKind.TRACKED_ISSUE
        return WorkItem(
            kind=kind,
            item_type=parsed_url.item_type,
            repo=parsed_url.repo,
            number=parsed_url.number,
            title=title,
            created_at=created_at_parsed,
            updated_at=updated_at_parsed,
            url=url,
            included=True,
        )

    def add_issue_blocker(self, issue: WorkItem, blocker: WorkItem) -> str:
        """Record one native prerequisite, unless GitHub already lists the exact edge."""
        subject = f"{issue.repo}#{issue.number}"
        nodes = self._issue_blockers(issue.repo, issue.number)
        with _github_payload(subject):
            if any(
                node["repository"]["nameWithOwner"].lower() == blocker.repo.lower()
                and node["number"] == blocker.number
                for node in nodes
            ):
                return "already_exists"

        edit = ["gh", "issue", "edit"]
        help_text = _run_gh_operation([*edit, "--help"], operation="check gh issue edit support")
        if "--add-blocked-by" not in help_text.split():
            raise RuntimeError(
                "The Workdash server's gh CLI does not support 'gh issue edit --add-blocked-by'."
            )
        _run_gh_operation(
            [*edit, str(issue.number), "--repo", issue.repo, "--add-blocked-by", blocker.url],
            operation=f"block {subject} by {blocker.repo}#{blocker.number}",
        )
        return "created"

    def open_issue_blockers(self, repo: str, number: int) -> list[str]:
        """Return open GitHub blockers of an issue."""
        subject = f"{repo}#{number}"
        try:
            nodes = self._issue_blockers(repo, number)
            with _github_payload(subject):
                return [
                    f"{node['repository']['nameWithOwner']}#{node['number']}"
                    for node in nodes
                    if node["state"] == "OPEN"
                ]
        except RuntimeError as error:
            raise BlockerLookupError(
                f"Could not identify blockers for {subject}: {error}"
            ) from error

    def _issue_blockers(self, repo: str, number: int) -> list[dict]:
        owner, name = repo.split("/", 1)
        return self._all_nodes(
            f"{repo}#{number}",
            lambda after: (
                f"query IssueBlockers {{ repository(owner: {json.dumps(owner)}, "
                f"name: {json.dumps(name)}) {{ issue(number: {number}) {{ "
                f"blockedBy(first: 100, after: {after}) {{ {_PAGE_INFO} "
                "nodes { number state repository { nameWithOwner } } } } } }"
            ),
            ("repository", "issue", "blockedBy"),
        )

    def _issue_tree(self, repo: str, number: int) -> dict:
        owner, _, name = repo.partition("/")
        # GitHub allows at most 100 sub-issues per issue.
        data = self._graphql(
            f"query ReadyIssueTree {{ repository(owner: {json.dumps(owner)}, "
            f"name: {json.dumps(name)}) {{ issue(number: {number}) {{ ...ReadyIssue "
            f"subIssues(first: 100) {{ nodes {{ ...ReadyIssue }} }} }} }} }} {_ISSUE_FRAGMENT}",
            f"{repo}#{number}",
        )
        return data["repository"]["issue"]

    def _follow_open_blockers(
        self, issues: list[IssueWorkState], *, todo_repository: str
    ) -> tuple[list[IssueWorkState], RuntimeError | None, tuple[tuple[str, tuple[str, ...]], ...]]:
        """Expand an issue scope with the open blockers of its issues, recursively.

        Each blocker brings its own sub-issues, and a blocker shared by several
        issues is resolved once per pass. A blocker that cannot be inspected is
        left out and returned as the error, so the caller can report it when no
        other work in scope can proceed; the issue it blocks stays blocked. An
        issue whose blockers all closed since the tree query counts as unblocked.
        The open blockers of each blocked issue are returned as well, so the
        caller can name what an empty scope is waiting on.
        """

        expanded = list(issues)
        seen = {(entry.item.repo.lower(), entry.item.number) for entry in expanded}
        error = None
        blockers = []
        index = 0
        while index < len(expanded):
            entry = expanded[index]
            index += 1
            if not entry.is_open or not entry.blocked:
                continue
            subject = f"{entry.item.repo}#{entry.item.number}"
            try:
                refs = self.open_issue_blockers(entry.item.repo, entry.item.number)
            except (RuntimeError, OSError) as lookup_error:
                error = error or _lookup_error(subject, lookup_error)
                continue
            if not refs:
                # Every blocker closed since the tree query: the issue is unblocked now.
                expanded[index - 1] = replace(entry, blocked=False)
                continue
            blockers.append((subject, tuple(refs)))
            for ref in refs:
                repo, _, number = ref.rpartition("#")
                key = (repo.lower(), int(number))
                if key in seen:
                    continue
                try:
                    branch = self.resolve_issue_scope(
                        repo, int(number), todo_repository=todo_repository
                    )
                except (RuntimeError, OSError) as lookup_error:
                    error = error or _lookup_error(ref, lookup_error)
                    seen.add(key)
                    continue
                for state in branch:
                    state_key = (state.item.repo.lower(), state.item.number)
                    if state_key not in seen:
                        seen.add(state_key)
                        expanded.append(state)
        return expanded, error, tuple(blockers)

    def _owner_repositories(self, owner: str) -> list[str]:
        nodes = self._all_nodes(
            f"{owner}/*",
            lambda after: (
                f"query ReadyOwnerRepositories {{ repositoryOwner(login: {json.dumps(owner)}) "
                f"{{ repositories(first: 100, after: {after}, isArchived: false, "
                f"ownerAffiliations: OWNER) {{ {_PAGE_INFO} nodes {{ nameWithOwner "
                "issues(states: OPEN) { totalCount } pullRequests(states: OPEN) { totalCount } "
                "} } } }"
            ),
            ("repositoryOwner", "repositories"),
        )
        # Most repositories of an owner have no open work; skipping them saves two lookups each.
        with _github_payload(f"{owner}/*"):
            return [
                node["nameWithOwner"]
                for node in nodes
                if node["issues"]["totalCount"] or node["pullRequests"]["totalCount"]
            ]

    def _repository_issues(self, repo: str, todo_repository: str) -> list[IssueWorkState]:
        owner, _, name = repo.partition("/")
        nodes = self._all_nodes(
            repo,
            lambda after: (
                f"""query ReadyRepositoryIssues {{
                    repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{
                        issues(states: OPEN, first: 100, after: {after}) {{
                            {_PAGE_INFO}
                            nodes {{ ...ReadyIssue }}
                        }}
                    }}
                }}
                {_ISSUE_FRAGMENT}"""
            ),
            ("repository", "issues"),
        )
        with _github_payload(repo):
            return [self._issue_state(node, todo_repository) for node in nodes]

    def _fetch_pull_requests(self, pull_requests: Sequence[tuple[str, int]]) -> list[dict]:
        nodes = []
        for start in range(0, len(pull_requests), _PULL_REQUESTS_PER_QUERY):
            batch = pull_requests[start : start + _PULL_REQUESTS_PER_QUERY]
            subject = ", ".join(f"{repo}#{number}" for repo, number in batch)
            data = self._graphql(
                f"query ReadyPullRequests {{ {_pull_request_aliases(batch, '...ReadyPullRequest')} }} "
                f"{_PULL_REQUEST_FRAGMENT}",
                subject,
            )
            with _github_payload(subject):
                for index in range(len(batch)):
                    node = data[f"p{index}"]["pullRequest"]
                    nodes.append(node)
        return nodes

    def _issue_state(self, node: dict, todo_repository: str) -> IssueWorkState:
        return IssueWorkState(
            item=self._issue_item(node, todo_repository),
            is_open=node["state"] == "OPEN",
            has_sub_issues=node["subIssuesSummary"]["total"] > 0,
            has_open_descendants=node["subIssuesSummary"]["total"] > 0,
            blocked=node["issueDependenciesSummary"]["blockedBy"] > 0,
            open_pull_requests=tuple(
                (pr["repository"]["nameWithOwner"], pr["number"])
                for pr in node["closedByPullRequestsReferences"]["nodes"]
                if pr["state"] == "OPEN"
            ),
            merged_pull_requests=tuple(
                (pr["repository"]["nameWithOwner"], pr["number"])
                for pr in node["closedByPullRequestsReferences"]["nodes"]
                if pr["state"] == "MERGED"
            ),
        )

    @staticmethod
    def _issue_item(node: dict, todo_repository: str) -> WorkItem:
        repo = node["repository"]["nameWithOwner"]
        return WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo=repo,
            number=node["number"],
            title=node["title"],
            created_at=parse_github_datetime(node["createdAt"]),
            updated_at=parse_github_datetime(node["updatedAt"]),
            url=node["url"],
            todo_target=todo_target_from_body(node["body"])
            if repo.lower() == todo_repository.lower()
            else None,
        )

    def _pull_request_state(
        self,
        node: dict,
        required_checks: dict[tuple[str, str], frozenset[str] | str | None],
        github_username: str,
        todo_repository: str,
        *,
        subject: str,
        observed_checks_only: bool = False,
    ) -> PullRequestWorkState:
        with _github_payload(subject):
            repo = node["repository"]["nameWithOwner"]
            author = (node["author"] or {}).get("login")
            linked_issues = tuple(
                self._issue_item(issue, todo_repository)
                for issue in node["closingIssuesReferences"]["nodes"]
            )
            head_sha = node["headRefOid"]
            head_repository = node["headRepository"]
            commit = node["commits"]["nodes"][0]["commit"]
            observed_ci_status = None
            observed_checks = ()
            no_checks_observed = False
            if observed_checks_only:
                rollup = commit["statusCheckRollup"]
                if rollup and rollup["contexts"]["pageInfo"]["hasNextPage"]:
                    ci_status, failing_checks = "unknown", ()
                else:
                    ci_status, failing_checks, _, _ = self._ci_status(
                        repo, commit, head_sha, frozenset()
                    )
            else:
                base_key = (repo, node["baseRefName"])
                if base_key not in required_checks:
                    required_checks[base_key] = self._required_checks(*base_key)
                required = required_checks[base_key]
                rollup = commit["statusCheckRollup"]
                no_checks_observed = (
                    isinstance(required, frozenset)
                    and commit["oid"] == head_sha
                    and (
                        not rollup
                        or (
                            not rollup["contexts"]["nodes"]
                            and not rollup["contexts"]["pageInfo"]["hasNextPage"]
                        )
                    )
                )
                ci_status, failing_checks, observed_ci_status, observed_checks = self._ci_status(
                    repo,
                    commit,
                    head_sha,
                    required if isinstance(required, frozenset) else None,
                )
                if required is None:
                    observed_ci_status = None
            return PullRequestWorkState(
                item=WorkItem(
                    kind=WorkItemKind.AUTHORED_PR
                    if author and author.lower() == github_username.strip().lower()
                    else WorkItemKind.TRACKED_PR,
                    item_type=WorkItemType.PR,
                    repo=repo,
                    number=node["number"],
                    title=node["title"],
                    created_at=parse_github_datetime(node["createdAt"]),
                    updated_at=parse_github_datetime(node["updatedAt"]),
                    url=node["url"],
                    # Only an issue of the pull request's own repository can name its worktree.
                    closing_issue_numbers=tuple(
                        sorted(issue.number for issue in linked_issues if issue.repo == repo)
                    ),
                ),
                state=node["state"],
                author=author,
                linked_issues=linked_issues,
                head_sha=head_sha,
                head_writable=head_repository is not None
                and node["headRef"] is not None
                # A protected head branch can refuse pushes even from a writer.
                and (node["headRef"]["refUpdateRule"] or {}).get("viewerCanPush", True)
                and (
                    head_repository["viewerPermission"] in _PUSH_PERMISSIONS
                    or (
                        node["maintainerCanModify"]
                        and node["baseRepository"]["viewerPermission"] in _PUSH_PERMISSIONS
                    )
                ),
                base_ref=node["baseRefName"],
                base_head_sha=node["baseRef"]["target"]["oid"] if node["baseRef"] else None,
                mergeability={"MERGEABLE": "mergeable", "CONFLICTING": "conflicting"}.get(
                    node["mergeable"], "unknown"
                ),
                review_decision=node["reviewDecision"],
                ci_status=ci_status,
                failing_checks=failing_checks,
                observed_ci_status=observed_ci_status,
                observed_checks=observed_checks,
                no_checks_observed=no_checks_observed,
                feedback=_actionable_feedback(node),
                changes_requested=node["reviewDecision"] == "CHANGES_REQUESTED"
                or any(
                    review["state"] == "CHANGES_REQUESTED"
                    for review in node["latestOpinionatedReviews"]["nodes"]
                ),
                review_threads_complete=(
                    not node["reviewThreads"]["pageInfo"]["hasPreviousPage"]
                    and not node["latestOpinionatedReviews"]["pageInfo"]["hasNextPage"]
                    and all(
                        thread["isResolved"]
                        or any(comment["publishedAt"] for comment in thread["comments"]["nodes"])
                        for thread in node["reviewThreads"]["nodes"]
                    )
                ),
                merged_at=parse_github_datetime(node["mergedAt"]) if node["mergedAt"] else None,
            )

    def _ci_status(
        self,
        repo: str,
        commit: dict,
        head_sha: str,
        required: frozenset[str] | None,
    ) -> tuple[str, tuple[str, ...], str | None, tuple[str, ...]]:
        """Classify the latest run of each check of the current head.

        Incomplete metadata fails closed. Checks beyond the first page are read by
        the head commit, so a push between pages cannot mix two heads.

        :param frozenset required: Checks the base branch requires, ``None`` when unreadable.
        """

        if commit["oid"] != head_sha:
            return "unknown", (), None, ()
        rollup = commit["statusCheckRollup"]
        contexts = rollup["contexts"]["nodes"] if rollup else []
        if rollup and rollup["contexts"]["pageInfo"]["hasNextPage"]:
            owner, _, name = repo.partition("/")
            contexts = self._all_nodes(
                f"{repo}@{head_sha}",
                lambda after: (
                    f"""query ReadyCommitChecks {{
                        repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{
                            object(oid: {json.dumps(head_sha)}) {{
                                ... on Commit {{
                                    statusCheckRollup {{
                                        contexts(first: 100, after: {after}) {{ {_CHECK_CONTEXTS} }}
                                    }}
                                }}
                            }}
                        }}
                    }}"""
                ),
                ("repository", "object", "statusCheckRollup", "contexts"),
            )
        # Duplicate names in an execution cannot be matched safely across runs.
        groups: dict[tuple, list[dict]] = {}
        for context in contexts:
            if context["__typename"] != "CheckRun":
                continue
            suite = context["checkSuite"]
            run = suite["workflowRun"]
            if run and run.get("databaseId") and run.get("runAttempt"):
                key = (
                    suite["app"] and suite["app"]["slug"],
                    run["databaseId"],
                    context["name"],
                )
                groups.setdefault(key, []).append(context)
        superseded = set()
        for group in groups.values():
            versions = [check["checkSuite"]["workflowRun"]["runAttempt"] for check in group]
            if len(set(versions)) == len(versions):
                latest = max(versions)
                superseded.update(
                    id(check)
                    for check, version in zip(group, versions, strict=True)
                    if version < latest
                )

        results: dict[tuple, str] = {}
        attempts = {}
        for index, context in enumerate(contexts):
            if id(context) in superseded:
                continue
            if context["__typename"] == "CheckRun":
                suite = context["checkSuite"]
                run = suite["workflowRun"]
                key = (
                    suite["app"] and suite["app"]["slug"],
                    run and run["workflow"]["databaseId"],
                    context["name"],
                    ("id", context["databaseId"])
                    if context.get("databaseId") is not None
                    else ("index", index),
                )
                attempts[key] = context.get("databaseId") or context.get("startedAt")
                results[key] = (
                    context["conclusion"] if context["status"] == "COMPLETED" else "PENDING"
                )
            else:
                key = (None, None, context["context"])
                results[key] = context["state"]
                attempts[key] = None
        checks = tuple(sorted(repr((key, attempts[key])) for key in results))
        failing = tuple(
            dict.fromkeys(key[2] for key, result in results.items() if result in _FAILED_RESULTS)
        )
        if failing:
            observed = "failing"
        elif any(result in _PENDING_RESULTS for result in results.values()):
            observed = "pending"
        elif any(result not in _SUCCESSFUL_RESULTS for result in results.values()):
            observed = "unknown"
        elif not results:
            observed = "no_checks"
        else:
            observed = "passing"
        if required is None:
            return (
                (observed if observed in {"failing", "pending"} else "unknown"),
                failing,
                observed,
                checks,
            )
        if observed in {"failing", "pending", "unknown"}:
            return observed, failing, None, checks
        if required - {key[2] for key in results}:
            return "unknown", (), None, checks
        return observed, (), None, checks

    def _required_checks(self, repo: str, branch: str) -> frozenset[str] | str | None:
        """Return required checks, or distinguish inaccessible rules from invalid metadata."""

        def rest(path: str) -> object:
            completed = _run_gh_command_with_retry(
                ["gh", "api", path],
                not_found_message="Failed to run gh required checks lookup: "
                "gh CLI is not installed or not on PATH.",
                failure_message_prefix=f"Failed to read the required checks of {repo}:{branch} via gh",
            )
            return json.loads(completed.stdout)

        quoted_branch = urllib.parse.quote(branch, safe="")
        try:
            # A branch has far fewer than 100 rules.
            rules = rest(f"repos/{repo}/rules/branches/{quoted_branch}?per_page=100")
            required = {
                check["context"]
                for rule in rules
                if rule["type"] == "required_status_checks"
                for check in rule["parameters"]["required_status_checks"]
            }
            # The branch summary shows branch protection to every reader, unlike the
            # admin-only protection endpoints.
            branch_summary = rest(f"repos/{repo}/branches/{quoted_branch}")
            if branch_summary["protected"]:
                protection = branch_summary["protection"]["required_status_checks"]
                required |= set(protection["contexts"])
                required |= {check["context"] for check in protection["checks"]}
            return frozenset(required)
        except TransientFetchError as error:
            logger.warning(
                "Failed to read branch rules for %s:%s: %s", repo, branch, safe_error(error)
            )
            return None
        except RuntimeError as error:
            logger.warning(
                "Branch rules unavailable for %s:%s: %s", repo, branch, safe_error(error)
            )
            return "unavailable"
        except (ValueError, KeyError, TypeError) as error:
            logger.warning("Invalid branch rules for %s:%s: %s", repo, branch, safe_error(error))
            return None

    def _all_nodes(
        self, subject: str, query: Callable[[str], str], connection_path: Sequence[str]
    ) -> list[dict]:
        """Collect every node of a paginated GraphQL connection.

        :param Callable query: Builds the query for an ``after`` cursor literal.
        """

        nodes: list[dict] = []
        after = "null"
        while True:
            connection = self._graphql(query(after), subject)
            with _github_payload(subject):
                for key in connection_path:
                    connection = connection[key]
                nodes += connection["nodes"]
                if not connection["pageInfo"]["hasNextPage"]:
                    return nodes
                after = json.dumps(connection["pageInfo"]["endCursor"])

    def _graphql(self, query: str, subject: str, *, deadline: float | None = None) -> dict:
        # gh exits non-zero on any GraphQL error, so a partial answer fails the lookup.
        if deadline is None:
            deadline = self._work_state_deadline
        completed = _run_gh_command_with_retry(
            ["gh", "api", "graphql", "-f", f"query={query}"],
            not_found_message="Failed to run gh work state lookup: "
            "gh CLI is not installed or not on PATH.",
            failure_message_prefix=f"Failed to look up {subject} via gh",
            deadline=deadline,
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"Failed to parse gh JSON for {subject}: {error.msg}") from error
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise RuntimeError(f"Invalid gh payload for {subject}: missing data.")
        if deadline is not None and payload.get("errors"):
            raise RuntimeError(f"GitHub could not provide {subject}.")
        return data

    def _fetch_item_context(
        self,
        item: WorkItem,
        *,
        issue_fields: str,
        pr_fields: str,
        context_label: str,
    ) -> dict[str, Any]:
        if item.item_type == WorkItemType.ISSUE:
            command = [
                "gh",
                "issue",
                "view",
                str(item.number),
                "--repo",
                item.repo,
                "--json",
                issue_fields,
            ]
        else:
            command = [
                "gh",
                "pr",
                "view",
                str(item.number),
                "--repo",
                item.repo,
                "--json",
                pr_fields,
            ]
        return self._run_json_command(item=item, command=command, context_label=context_label)

    def _fetch_pr_discussion(self, item: WorkItem) -> dict[str, Any]:
        owner, _, name = item.repo.partition("/")
        # Lists are capped at 100 entries without pagination: more is not realistic.
        comments = "comments(first: 100) { nodes { author { login } body createdAt isMinimized minimizedReason } }"
        query = (
            f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
            f"{{ pullRequest(number: {item.number}) {{ "
            f"closingIssuesReferences(first: 100) {{ nodes {{ "
            f"number title body author {{ login }} repository {{ nameWithOwner }} "
            f"url createdAt updatedAt {comments} }} }} "
            f"reviewThreads(first: 100) {{ nodes {{ isResolved path line {comments} }} }} "
            "} } }"
        )
        payload = self._run_json_command(
            item=item,
            command=["gh", "api", "graphql", "-f", f"query={query}"],
            context_label="linked issues and review threads",
        )
        pull_request = payload["data"]["repository"]["pullRequest"]
        return {
            "linkedIssues": [
                {
                    **issue,
                    "repository": issue["repository"]["nameWithOwner"],
                    "comments": issue["comments"]["nodes"],
                }
                for issue in pull_request["closingIssuesReferences"]["nodes"]
            ],
            "unresolvedReviewThreads": [
                {
                    "path": thread["path"],
                    "line": thread["line"],
                    "comments": thread["comments"]["nodes"],
                }
                for thread in pull_request["reviewThreads"]["nodes"]
                if not thread["isResolved"]
            ],
        }

    def _run_json_command(
        self,
        *,
        item: WorkItem,
        command: list[str],
        context_label: str,
    ) -> dict[str, Any]:
        completed = _run_gh_command_with_retry(
            command,
            not_found_message=(
                f"Failed to gather {context_label} with gh: gh CLI is not installed or not on PATH."
            ),
            failure_message_prefix=(
                f"Failed to gather {context_label} for {item.item_type.value} "
                f"{item.repo}#{item.number}"
            ),
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"Failed to parse {context_label} JSON for {item.item_type.value} "
                f"{item.repo}#{item.number}: {error.msg}"
            ) from error
        if not isinstance(payload, dict):
            raise RuntimeError(
                f"Invalid {context_label} payload for {item.item_type.value} "
                f"{item.repo}#{item.number}: expected a JSON object."
            )
        return payload

    @staticmethod
    def _head_repo_from_payload(payload: dict[str, Any], fallback_repo: str) -> str:
        head_repo_owner = payload.get("headRepositoryOwner", {})
        head_repo_info = payload.get("headRepository", {})
        owner_login = head_repo_owner.get("login", "") if isinstance(head_repo_owner, dict) else ""
        repo_name = head_repo_info.get("name", "") if isinstance(head_repo_info, dict) else ""
        return f"{owner_login}/{repo_name}" if owner_login and repo_name else fallback_repo

    def _fetch_review_status(
        self,
        reviewer_login: str,
        pull_requests: Sequence[tuple[str, int]],
        *,
        check_pending_requests: bool,
    ) -> tuple[dict[tuple[str, int], datetime | None], set[tuple[str, int]]]:
        """Return latest decisive review times and, if requested, pending direct requests.

        Dismissed reviews retain their submission time. Unavailable PRs have neither.
        """

        fields = (
            f"reviews(author: {json.dumps(reviewer_login)}, "
            "states: [APPROVED, CHANGES_REQUESTED, DISMISSED], last: 1) { nodes { submittedAt } }"
        )
        if check_pending_requests:
            fields += (
                " reviewRequests(first: 100) { nodes { requestedReviewer {"
                " __typename ... on User { login } } } }"
            )
        login = reviewer_login.casefold()
        reviews: dict[tuple[str, int], datetime | None] = {}
        pending: set[tuple[str, int]] = set()
        for start in range(0, len(pull_requests), _REVIEW_STATUS_PRS_PER_QUERY):
            batch = pull_requests[start : start + _REVIEW_STATUS_PRS_PER_QUERY]
            subjects_by_alias = {
                f"p{index}": f"{repo}#{number}" for index, (repo, number) in enumerate(batch)
            }
            subject = "latest reviews for " + ", ".join(subjects_by_alias.values())
            failure = f"Failed to look up {subject} via gh"
            query = f"query LatestDecisiveReviews {{ {_pull_request_aliases(batch, fields)} }}"
            completed = _run_gh_command_with_retry(
                ["gh", "api", "graphql", "-f", f"query={query}"],
                not_found_message=f"{failure}: gh CLI is not installed or not on PATH.",
                failure_message_prefix=failure,
                tolerate_partial_response=True,
            )
            payload = _parse_json_object(completed.stdout, context=subject)
            data = payload.get("data")
            if not isinstance(data, dict):
                raise RuntimeError(
                    f"{failure}: {completed.stderr.strip() or 'response contained no data'}"
                )
            errors = payload.get("errors", [])
            if not isinstance(errors, list) or (completed.returncode != 0 and not errors):
                raise RuntimeError(
                    f"{failure}: {completed.stderr.strip() or 'missing or invalid errors'}"
                )
            skips_by_alias = _aliased_pull_request_skips(errors, subjects_by_alias, failure)
            with _github_payload(subject):
                for index, pull_request in enumerate(batch):
                    alias = f"p{index}"
                    if alias in skips_by_alias:
                        reviews[pull_request] = None
                        continue
                    node = data[alias]["pullRequest"]
                    nodes = node["reviews"]["nodes"]
                    if not isinstance(nodes, list) or len(nodes) > 1:
                        raise TypeError("latest review nodes")
                    reviews[pull_request] = (
                        parse_github_datetime(nodes[0]["submittedAt"]) if nodes else None
                    )
                    if check_pending_requests and any(
                        (reviewer := request["requestedReviewer"])
                        and reviewer["__typename"] == "User"
                        and reviewer["login"].casefold() == login
                        for request in node["reviewRequests"]["nodes"]
                    ):
                        pending.add(pull_request)
        return reviews, pending

    def _search_reviewed_pull_requests_page(
        self, reviewer_login: str, page: int
    ) -> list[AuthoredPullRequest]:
        # gh search prs has no page flag; continue the same REST search directly.
        params = urllib.parse.urlencode(
            {
                "q": f"reviewed-by:{reviewer_login} state:open type:pr",
                "sort": "updated",
                "order": "desc",
                "per_page": _ITEMS_FETCH_LIMIT,
                "page": page,
            }
        )
        command = [
            "gh",
            "api",
            f"search/issues?{params}",
            "--jq",
            ".items | map({id: .node_id, number, title, url: .html_url, "
            "createdAt: .created_at, updatedAt: .updated_at, isDraft: .draft, "
            'repository: {nameWithOwner: (.repository_url | split("/") | .[-2:] | join("/"))}})',
        ]
        failure = f"Failed to list open reviewed PRs for {reviewer_login!r} via gh (page {page})"
        completed = _run_gh_command_with_retry(
            command,
            not_found_message=f"{failure}: gh CLI is not installed or not on PATH.",
            failure_message_prefix=failure,
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"{failure}: {error.msg}") from error
        return self._parse_open_pull_request_payload(
            payload, context=f"reviewed for {reviewer_login!r} (page {page})"
        )

    def _search_open_pull_requests(
        self, search_args: list[str], *, login: str, relationship: str
    ) -> list[AuthoredPullRequest]:
        command = [
            "gh",
            "search",
            "prs",
            *search_args,
            "--state",
            "open",
            "--limit",
            str(_ITEMS_FETCH_LIMIT),
            "--json",
            _PR_JSON_FIELDS,
        ]
        completed = _run_gh_command_with_retry(
            command,
            not_found_message=(
                f"Failed to run gh {relationship} PR search: gh CLI is not installed or not on PATH."
            ),
            failure_message_prefix=f"Failed to list open {relationship} PRs for {login!r} via gh",
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"Failed to parse gh {relationship} PR JSON for {login!r}: {error.msg}"
            ) from error
        return self._parse_open_pull_request_payload(
            payload, context=f"{relationship} for {login!r}"
        )

    @staticmethod
    def _parse_open_pull_request_payload(
        payload: object,
        *,
        context: str,
    ) -> list[AuthoredPullRequest]:
        if not isinstance(payload, list):
            raise RuntimeError(f"Invalid gh {context} PR payload: expected a JSON array.")

        pull_requests: list[AuthoredPullRequest] = []
        for index, entry in enumerate(payload):
            if not isinstance(entry, dict):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} is not an object."
                )
            repository = entry.get("repository")
            if not isinstance(repository, dict):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid repository."
                )
            repository_name_with_owner = repository.get("nameWithOwner")
            if not isinstance(repository_name_with_owner, str) or not repository_name_with_owner:
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid repository.nameWithOwner."
                )
            pr_id = entry.get("id")
            if not isinstance(pr_id, (str, int)):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid id."
                )
            number = entry.get("number")
            if not isinstance(number, int):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid number."
                )
            title = entry.get("title")
            if not isinstance(title, str):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid title."
                )
            url = entry.get("url")
            if not isinstance(url, str):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid url."
                )
            created_at = entry.get("createdAt")
            if not isinstance(created_at, str):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid createdAt."
                )
            updated_at = entry.get("updatedAt")
            if not isinstance(updated_at, str):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid updatedAt."
                )
            is_draft = entry.get("isDraft")
            if not isinstance(is_draft, bool):
                raise RuntimeError(
                    f"Invalid gh {context} PR payload: entry {index} has missing or invalid isDraft."
                )
            pull_requests.append(
                AuthoredPullRequest(
                    id=pr_id,
                    repo=repository_name_with_owner,
                    number=number,
                    title=title,
                    url=url,
                    created_at=created_at,
                    updated_at=updated_at,
                    is_draft=is_draft,
                    ci_state=_extract_ci_state(entry),
                    review_decision=entry.get("reviewDecision"),
                    review_requested=_extract_pending_review_request(entry),
                    has_unresolved_comments=_extract_unresolved_comments(entry),
                )
            )
        return pull_requests

    @staticmethod
    def _parse_todo_issue_payload(
        payload: object,
        *,
        todo_repository: str,
    ) -> list[TodoIssue]:
        context = f"Invalid gh todo issue payload for {todo_repository}"
        if not isinstance(payload, list):
            raise RuntimeError(f"{context}: expected a JSON array.")
        issues: list[TodoIssue] = []
        for index, entry in enumerate(payload):
            if not isinstance(entry, dict):
                raise RuntimeError(f"{context}: entry {index} is not an object.")
            values: dict[str, object] = {}
            for key, expected_types in (
                ("id", (str, int)),
                ("number", (int,)),
                ("title", (str,)),
                ("url", (str,)),
                ("createdAt", (str,)),
                ("updatedAt", (str,)),
            ):
                value = entry.get(key)
                if not isinstance(value, expected_types):
                    raise RuntimeError(f"{context}: entry {index} has missing or invalid {key}.")
                values[key] = value
            total = _sub_issue_total(
                entry, RuntimeError(f"{context}: entry {index} has invalid subIssuesSummary.total.")
            )
            issues.append(
                TodoIssue(
                    id=cast(str | int, values["id"]),
                    repo=todo_repository,
                    number=cast(int, values["number"]),
                    title=cast(str, values["title"]),
                    url=cast(str, values["url"]),
                    created_at=cast(str, values["createdAt"]),
                    updated_at=cast(str, values["updatedAt"]),
                    target=todo_target_from_body(entry.get("body")),
                    sub_issue_total=total,
                )
            )
        return issues

    @staticmethod
    def _parse_recent_tracked_item_payload(
        payload: object,
        *,
        repositories: list[str],
    ) -> list[RecentTrackedItem]:
        context = f"Invalid gh recent tracked item payload for repository batch {repositories!r}"
        if not isinstance(payload, list):
            raise RuntimeError(f"{context}: expected a JSON array.")

        required_fields = (
            ("id", (str, int)),
            ("number", (int,)),
            ("title", (str,)),
            ("url", (str,)),
            ("createdAt", (str,)),
            ("updatedAt", (str,)),
            ("state", (str,)),
            ("isPullRequest", (bool,)),
        )
        items: list[RecentTrackedItem] = []
        for index, entry in enumerate(payload):
            if not isinstance(entry, dict):
                raise RuntimeError(f"{context}: entry {index} is not an object.")

            values: dict[str, object] = {}
            for key, expected_types in required_fields:
                value = entry.get(key)
                if not isinstance(value, expected_types):
                    raise RuntimeError(f"{context}: entry {index} has missing or invalid {key}.")
                values[key] = value

            repository = entry.get("repository")
            if not isinstance(repository, dict):
                raise RuntimeError(f"{context}: entry {index} has missing or invalid repository.")
            repository_name_with_owner = repository.get("nameWithOwner")
            if not isinstance(repository_name_with_owner, str) or not repository_name_with_owner:
                raise RuntimeError(
                    f"{context}: entry {index} has missing or invalid repository.nameWithOwner."
                )
            if cast(str, values["state"]).upper() != "OPEN":
                continue
            if values["isPullRequest"]:
                summary = entry.get("subIssuesSummary")
                total = summary.get("total") if isinstance(summary, dict) else None
            else:
                total = _sub_issue_total(
                    entry,
                    RuntimeError(f"{context}: entry {index} has invalid subIssuesSummary.total."),
                )
            item = RecentTrackedItem(
                id=cast(str | int, values["id"]),
                repo=repository_name_with_owner,
                number=cast(int, values["number"]),
                title=cast(str, values["title"]),
                url=cast(str, values["url"]),
                created_at=cast(str, values["createdAt"]),
                updated_at=cast(str, values["updatedAt"]),
                is_pull_request=cast(bool, values["isPullRequest"]),
            )
            if total is not None:
                item["sub_issue_total"] = total
            items.append(item)
        return items

    def _lookup_closing_issues(
        self, pull_requests: list[tuple[str, int]], *, deadline: float | None = None
    ) -> tuple[dict[tuple[str, int], list[tuple[str, int]]], dict[str, str]]:
        """Read the issues each pull request closes in one GraphQL call.

        Returns the linked issues by pull request, plus GitHub's reason for every
        pull request it denied or could not resolve.
        """

        if not pull_requests:
            return {}, {}

        # One aliased GraphQL document for every pull request: `gh pr view` per
        # pull request would cost a round trip each.
        aliases = _pull_request_aliases(pull_requests, _CLOSING_ISSUES_SELECTION)
        command = ["gh", "api", "graphql", "-f", f"query={{ {aliases} }}"]
        failure_message_prefix = "Failed to inspect linked issues via gh"
        completed = _run_gh_command_with_retry(
            command,
            not_found_message=(
                "Failed to run gh linked issue lookup: gh CLI is not installed or not on PATH."
            ),
            failure_message_prefix=failure_message_prefix,
            # A query where some aliases are denied still answers for the
            # others, and gh reports that partial answer as a failure.
            tolerate_partial_response=True,
            deadline=deadline,
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"Failed to parse gh linked issue JSON: {error.msg}") from error
        # A response without `data` is a whole-query failure such as expired
        # credentials, which must not be mistaken for "no pull request closes an issue".
        repositories_by_alias = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(repositories_by_alias, dict):
            raise RuntimeError(
                f"{failure_message_prefix}: "
                f"{completed.stderr.strip() or 'response contained no data'}"
            )
        errors = payload.get("errors")
        subjects_by_alias = {
            f"p{index}": f"{repo}#{number}" for index, (repo, number) in enumerate(pull_requests)
        }
        skips_by_alias = _aliased_pull_request_skips(
            errors if isinstance(errors, list) else [], subjects_by_alias, failure_message_prefix
        )

        linked_issues: dict[tuple[str, int], list[tuple[str, int]]] = {}
        for index, (repo, number) in enumerate(pull_requests):
            alias = f"p{index}"
            if alias in skips_by_alias:
                continue
            repository = repositories_by_alias.get(alias)
            pull_request = repository.get("pullRequest") if isinstance(repository, dict) else None
            closing_issues = _linked_closing_issues(pull_request, subjects_by_alias[alias])
            if closing_issues:
                linked_issues[(repo, number)] = closing_issues
        return linked_issues, {
            subjects_by_alias[alias]: reason for alias, reason in skips_by_alias.items()
        }


@dataclass(frozen=True, slots=True)
class _IssueInfo:
    """An issue a pull request closes."""

    title: str
    url: str
    state: str


def _item_text_fields(node: dict[str, Any], error: Exception) -> tuple[str, str, str, str]:
    title, url, created_at, updated_at = (
        node.get(key) for key in ("title", "url", "createdAt", "updatedAt")
    )
    if not all(isinstance(value, str) for value in (title, url, created_at, updated_at)):
        raise error
    return title, url, created_at, updated_at


def _pull_request_kind(node: dict[str, Any], github_username: str) -> WorkItemKind:
    author = node.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    # GitHub logins are case-insensitive and the configured username is free text.
    if isinstance(login, str) and login.strip().lower() == github_username.strip().lower():
        return WorkItemKind.AUTHORED_PR
    return WorkItemKind.TRACKED_PR


def _linked_closing_issues(pull_request: object, subject: str) -> list[tuple[str, int]]:
    context = f"Invalid gh linked issue payload for {subject}"
    if not isinstance(pull_request, dict):
        raise RuntimeError(f"{context}: expected an object.")
    return _closing_issues(
        pull_request,
        references_error=f"{context}: missing or invalid closingIssuesReferences.",
        issue_error=f"{context}: missing or invalid closing issue reference.",
    )


def _closing_issues(
    pull_request: dict[str, Any], *, references_error: str, issue_error: str
) -> list[tuple[str, int]]:
    """Collect the ``(repo, number)`` issues one pull request closes."""
    references = pull_request.get("closingIssuesReferences")
    nodes = references.get("nodes") if isinstance(references, dict) else None
    if not isinstance(nodes, list):
        raise RuntimeError(references_error)
    issues: list[tuple[str, int]] = []
    for node in nodes:
        node_fields = node if isinstance(node, dict) else {}
        number = node_fields.get("number")
        repository = node_fields.get("repository")
        repo = repository.get("nameWithOwner") if isinstance(repository, dict) else None
        if not isinstance(number, int) or not isinstance(repo, str) or not repo:
            raise RuntimeError(issue_error)
        issues.append((repo, number))
    return issues


async def _run_branch_lookup(command: list[str]) -> str:
    # Capture small gh replies in files so inherited output cannot hold up the wait.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        # Keep gh in the pane's process group so it stops when the pane closes.
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *command,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
            )
        )
        try:
            # Keep the process handle even if cancellation arrives during launch.
            process = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            with suppress(OSError):
                await _stop_branch_lookup(await spawn)
            raise
        except FileNotFoundError as error:
            raise RuntimeError("gh CLI is not installed or not on PATH.") from error
        try:
            async with asyncio.timeout(_BRANCH_LOOKUP_TIMEOUT_SECONDS):
                returncode = await process.wait()
        except (asyncio.CancelledError, TimeoutError):
            await _stop_branch_lookup(process)
            raise
        if returncode:
            stderr.seek(0)
            raise subprocess.CalledProcessError(returncode, command, stderr=stderr.read().decode())
        stdout.seek(0)
        return stdout.read().decode()


async def _stop_branch_lookup(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        process.kill()
    await process.wait()


def _parse_branch_pull_request(payload: dict[str, Any]) -> BranchPullRequestFacts:
    number, title, url, state = (
        payload.get("number"),
        payload.get("title"),
        payload.get("url"),
        payload.get("state"),
    )
    if (
        not isinstance(number, int)
        or not isinstance(title, str)
        or not isinstance(url, str)
        or not isinstance(state, str)
    ):
        raise RuntimeError("Invalid gh pull request payload: missing number, title, url, or state.")
    return BranchPullRequestFacts(
        number=number, title=title, url=url, state=state, is_draft=bool(payload.get("isDraft"))
    )


def _parse_json_object(raw: str, *, context: str) -> dict[str, Any]:
    """Parse ``raw`` as a gh JSON object, translating malformed output into ``RuntimeError``."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"Failed to parse gh {context} JSON: {error.msg}") from error
    if not isinstance(payload, dict):
        raise RuntimeError(f"Invalid gh {context} payload: expected a JSON object.")
    return payload


@contextmanager
def _github_payload(subject: str) -> Iterator[None]:
    """Report a GitHub answer lacking an expected field as a failed lookup."""

    try:
        yield
    except (KeyError, TypeError, AttributeError, IndexError) as error:
        raise RuntimeError(
            f"Invalid gh payload for {subject}: missing or invalid {error}."
        ) from error


def _pull_request_aliases(batch: Sequence[tuple[str, int]], fields: str) -> str:
    """Name each pull request of a batch by one alias, selecting ``fields`` of it."""

    return " ".join(
        f"p{index}: repository(owner: {json.dumps(repo.partition('/')[0])}, "
        f"name: {json.dumps(repo.partition('/')[2])}) "
        f"{{ pullRequest(number: {number}) {{ {fields} }} }}"
        for index, (repo, number) in enumerate(batch)
    )


def _aliased_pull_request_skips(
    errors: list[object], subjects_by_alias: dict[str, str], failure_message_prefix: str
) -> dict[str, str]:
    """Skip only inaccessible pull requests identified by the alias in the error path."""
    skips_by_alias: dict[str, str] = {}
    for entry in errors:
        entry_fields = entry if isinstance(entry, dict) else {}
        message = entry_fields.get("message")
        path = entry_fields.get("path")
        alias = path[0] if isinstance(path, list) and path else None
        subject = subjects_by_alias.get(alias)
        if subject is None:
            raise RuntimeError(f"{failure_message_prefix}: {message or 'unknown error'}")
        if not isinstance(message, str) or not (
            _is_repository_authorization_error(message) or _is_unresolvable_item_error(message)
        ):
            raise RuntimeError(
                f"{failure_message_prefix} ({subject}): {message or 'unknown error'}"
            )
        skips_by_alias[alias] = message
    return skips_by_alias


def _ensure_todo_label(todo_repository: str) -> None:
    """Create the todo label when missing; an existing label is the steady state."""

    # gh exits non-zero when the label is already there, which is the steady
    # state after the first capture and not a failure for us.
    _run_gh(
        [
            "gh",
            "label",
            "create",
            TODO_LABEL,
            "--repo",
            todo_repository,
            "--description",
            "Captured with workdash",
        ],
        operation=f"create the {TODO_LABEL} label in {todo_repository}",
        todo_repository=todo_repository,
        tolerate_stderr="already exists",
    )


def _add_sub_issue(*, parent_id: str, sub_issue_id: str, parent_ref: str) -> None:
    """Link ``sub_issue_id`` as a native sub-issue of the issue ``parent_id``."""

    mutation = (
        "mutation { addSubIssue(input: {issueId: "
        f"{json.dumps(parent_id)}, subIssueId: {json.dumps(sub_issue_id)}"
        "}) { clientMutationId } }"
    )
    _run_gh_operation(
        ["gh", "api", "graphql", "-f", f"query={mutation}"],
        operation=f"link the new issue as a sub-issue of {parent_ref}",
    )


def _run_gh_operation(command: list[str], *, operation: str, input_text: str | None = None) -> str:
    """Run a gh command once, translating its failures into a user-facing error.

    :param str | None input_text: Optional stdin payload for the gh command.
    """

    try:
        return subprocess.run(
            command, check=True, capture_output=True, text=True, input=input_text
        ).stdout
    except FileNotFoundError as error:
        raise RuntimeError(
            f"Failed to {operation}: gh CLI is not installed or not on PATH."
        ) from error
    except OSError as error:
        raise RuntimeError(f"Failed to {operation}: {error}") from error
    except subprocess.CalledProcessError as error:
        stderr = (error.stderr or "").strip()
        raise RuntimeError(
            f"Failed to {operation}: {stderr or f'exit code {error.returncode}'}"
        ) from error


def _encode_todo_metadata(target: str | None) -> str:
    metadata: dict[str, object] = {"workdash_todo_version": _TODO_METADATA_VERSION}
    if target is not None:
        metadata["target"] = target
    return f"```json\n{json.dumps(metadata, indent=2, ensure_ascii=True)}\n```\n"


def _run_gh(
    command: list[str],
    *,
    operation: str,
    todo_repository: str,
    tolerate_stderr: str | None = None,
) -> str:
    """Run a gh command, translating its failures into user-facing advice.

    :param str | None tolerate_stderr: Marker that makes a gh failure a success.
    """

    try:
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout
    except FileNotFoundError as error:
        raise RuntimeError(
            f"Failed to {operation}: gh CLI is not installed or not on PATH."
        ) from error
    except subprocess.CalledProcessError as error:
        stderr = (error.stderr or "").strip()
        if tolerate_stderr is not None and tolerate_stderr in stderr.lower():
            return ""
        message = f"Failed to {operation}: {stderr or f'exit code {error.returncode}'}"
        if is_missing_repository_error(stderr):
            message = (
                f"{message.rstrip('.')}. Create the todo repository {todo_repository} "
                "on GitHub if it does not exist yet."
            )
        raise RuntimeError(message) from error
