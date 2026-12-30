"""Backend orchestration for loading and ranking work items."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .analysis_cache import AnalysisCache
from .analyzer import Analyzer
from .config import CONFIG_PATH, DEFAULT_MAX_ITEMS, WorkdashConfig, load_pins, save_pins
from .data_tree import data_root
from .github_client import (
    GitHubClient,
    TransientFetchError,
    _noop_progress_callback,
    merge_normalized_work_items,
    normalize_assigned_issues,
    normalize_authored_pull_requests,
    normalize_recent_tracked_items,
    normalize_todo_issues,
    parse_github_item_url,
)
from .included_items import IncludedItemsStore
from .models import WorkItem, WorkItemType, pin_key
from .repo_resolver import build_tracked_search_scope, validate_repository_selectors

SuggestionMarkers = dict[tuple[WorkItemType, str, int], str]
ItemIdentity = tuple[WorkItemType, str, int]


@dataclass(frozen=True, slots=True)
class IncludeResult:
    """Outcome of including a URL into the dashboard.

    Exactly one of ``invalid``, ``transient_failure``, ``duplicate_identity``,
    or ``fetched_item`` is truthy.
    """

    invalid: bool = False
    transient_failure: bool = False
    duplicate_identity: ItemIdentity | None = None
    fetched_item: WorkItem | None = None
    linked_issues_unavailable: bool = False


_SUGGESTION_MARKER = "*"
# Rows the dashboard shows; the oldest discovered work beyond the configured
# max_items is dropped.
_MAX_WORK_ITEMS = DEFAULT_MAX_ITEMS
_DEFAULT_INCLUDED_STORE_PATH = Path.home() / ".config" / "workdash" / "included.json"


def _suggestion_sort_key(item: WorkItem) -> tuple[object, int, str, int]:
    return (
        item.created_at,
        0 if item.item_type == WorkItemType.PR else 1,
        item.repo,
        item.number,
    )


def compute_suggestion_markers(work_items: list[WorkItem]) -> SuggestionMarkers:
    """Return a single suggestion marker using the v1 ranking heuristic."""

    if not work_items:
        return {}
    suggested_item = min(work_items, key=_suggestion_sort_key)
    return {
        (suggested_item.item_type, suggested_item.repo, suggested_item.number): _SUGGESTION_MARKER
    }


class WorkdashBackend:
    """Backend service coordinating repository resolution, retrieval, and cache use."""

    def __init__(
        self,
        *,
        cache_root: Path | None = None,
        github_client: GitHubClient | None = None,
        analysis_cache: AnalysisCache | None = None,
        analyzer: Analyzer | None = None,
        config: WorkdashConfig | None = None,
        included_items_store: IncludedItemsStore | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.github_client = github_client if github_client is not None else GitHubClient()
        self.config = config if config is not None else WorkdashConfig()
        if analysis_cache is not None:
            self.analysis_cache = analysis_cache
        else:
            # Without an injected root the cache lives in the workdir data tree.
            root = cache_root if cache_root is not None else data_root(self.config.workdir)
            self.analysis_cache = AnalysisCache(root)
        self.analyzer = analyzer if analyzer is not None else Analyzer(self.github_client)
        self.included_items_store = (
            included_items_store
            if included_items_store is not None
            else IncludedItemsStore(_DEFAULT_INCLUDED_STORE_PATH)
        )
        self.config_path = config_path if config_path is not None else CONFIG_PATH

    def load_items(
        self, progress_callback: Callable[[str], None] | None = None
    ) -> tuple[list[WorkItem], SuggestionMarkers]:
        """Load work items from GitHub sources and attach cached analysis state."""

        report_progress = (
            progress_callback if progress_callback is not None else _noop_progress_callback
        )
        selectors = validate_repository_selectors(list(self.config.repositories))
        report_progress(f"Tracking {len(selectors)} repository selector(s):")
        for selector in selectors:
            report_progress(f"  - {selector}")
        tracked_search_scope = build_tracked_search_scope(selectors)
        github_username = self.config.github_username

        report_progress("Fetching open authored pull requests...")
        authored_pull_requests = self.github_client.list_open_authored_prs(
            github_username, progress_callback=report_progress
        )
        report_progress(f"Fetched {len(authored_pull_requests)} open authored pull request(s).")

        report_progress("Fetching open assigned issues...")
        assigned_issues = self.github_client.list_open_assigned_issues(
            github_username, progress_callback=report_progress
        )
        report_progress(f"Fetched {len(assigned_issues)} open assigned issue(s).")

        report_progress("Fetching tracked issues and pull requests...")
        recent_tracked_items = self.github_client.list_recent_tracked_items(
            tracked_search_scope, progress_callback=report_progress
        )
        report_progress(f"Fetched {len(recent_tracked_items)} recent tracked item(s).")

        report_progress("Fetching open todo issues...")
        todo_issues = self.github_client.list_open_todo_issues(
            self.config.todo_repository, progress_callback=report_progress
        )
        report_progress(f"Fetched {len(todo_issues)} open todo issue(s).")
        authored_items = normalize_authored_pull_requests(authored_pull_requests)
        assigned_items = normalize_assigned_issues(assigned_issues)
        tracked_items = normalize_recent_tracked_items(recent_tracked_items)

        def merge_discovered_items(
            review_items: list[WorkItem], suppressed_reviews: set[ItemIdentity]
        ) -> list[WorkItem]:
            merged = merge_normalized_work_items(authored_items, review_items)
            merged = merge_normalized_work_items(merged, assigned_items)
            return merge_normalized_work_items(
                merged,
                [
                    item
                    for item in tracked_items
                    if (item.item_type, item.repo, item.number) not in suppressed_reviews
                ],
            )

        def discovered_cap_reached(
            review_items: list[WorkItem], suppressed_reviews: set[ItemIdentity], cutoff: datetime
        ) -> bool:
            return (
                sum(
                    item.updated_at > cutoff
                    for item in merge_discovered_items(review_items, suppressed_reviews)
                )
                >= self.config.max_items
            )

        review_items, suppressed_reviews = self.github_client.list_actionable_review_prs(
            github_username,
            [item for item in tracked_items if item.item_type == WorkItemType.PR],
            discovered_cap_reached=discovered_cap_reached,
            progress_callback=report_progress,
        )
        merged_items = merge_discovered_items(review_items, suppressed_reviews)
        # Tracked repositories can hold years of open work, so only the most
        # recently updated discovered items are kept. Pinned items survive the
        # cap so they stay at the top, and todo and included items are merged
        # after the cap because the user asked for those by hand and must not
        # lose them to a busy week elsewhere.
        # A pin is pruned only when GitHub stops returning the item, so count the
        # full fetched set, including review-suppressed PRs the merge drops.
        fetched_identities = {pin_key(item) for item in merge_discovered_items(review_items, set())}
        if len(merged_items) > self.config.max_items:
            pinned_keys = set(load_pins(self.config_path))
            kept_pinned = [item for item in merged_items if pin_key(item) in pinned_keys]
            unpinned = [item for item in merged_items if pin_key(item) not in pinned_keys]
            report_progress(
                f"Keeping the {self.config.max_items} most recently updated "
                f"of {len(merged_items)} discovered work item(s)"
                + (f", plus {len(kept_pinned)} pinned" if kept_pinned else "")
                + "."
            )
            keep = max(self.config.max_items - len(kept_pinned), 0)
            merged_items = (
                kept_pinned
                + sorted(unpinned, key=lambda item: item.updated_at, reverse=True)[:keep]
            )
        # Todo records go first so the target they carry survives dedupe against
        # the same issue found through the assigned-issue source.
        merged_items = merge_normalized_work_items(
            normalize_todo_issues(todo_issues),
            merged_items,
        )
        included_work_items = self._load_included_items(report_progress)
        if included_work_items:
            merged_items = merge_normalized_work_items(merged_items, included_work_items)
        fetched_identities.update(pin_key(item) for item in merged_items)
        pull_request_items = [item for item in merged_items if item.item_type == WorkItemType.PR]
        if pull_request_items:
            report_progress(
                f"Fetching linked issues for {len(pull_request_items)} pull request(s)..."
            )
            linked_issues = self.github_client.fetch_linked_issues(
                [(item.repo, item.number) for item in pull_request_items],
                progress_callback=report_progress,
            )
            for item in pull_request_items:
                item.linked_issues = tuple(linked_issues.get((item.repo, item.number), []))
                # Only an issue in the pull request's own repository can name the
                # pull request's worktree, so a foreign closing issue is not one
                # of its closing issue numbers even though it is still hidden below.
                own_repo_issues = [
                    issue
                    for issue in linked_issues.get((item.repo, item.number), [])
                    if issue[0] == item.repo
                ]
                item.closing_issue_numbers = tuple(sorted(issue[1] for issue in own_repo_issues))
            # A pull request already carries the work of the issue it closes, so
            # listing that issue as well would show the same work twice.
            hidden_issues = {issue for issues in linked_issues.values() for issue in issues}
            merged_items = [
                item
                for item in merged_items
                if item.item_type != WorkItemType.ISSUE
                or (item.repo, item.number) not in hidden_issues
            ]
        for item in merged_items:
            if item.item_type == WorkItemType.ISSUE:
                item.has_sub_issues = (item.sub_issue_total or 0) > 0
        report_progress(
            f"Merged {len(merged_items)} unique work item(s); loading cached analyses..."
        )
        for item in merged_items:
            item.analysis = self.analysis_cache.load_analysis(item)
            item.analyzed_at = self.analysis_cache.load_analysis_date(item)
        self._apply_pins(merged_items, fetched_identities)
        report_progress("Done loading work items.")
        return merged_items, compute_suggestion_markers(merged_items)

    def _apply_pins(self, items: list[WorkItem], fetched_identities: set[str]) -> None:
        """Mark pinned items and drop stored pins GitHub no longer returns.

        Pruning runs against *fetched_identities* — every item the refresh
        fetched, before the max_items cap — so a cap-evicted item keeps its
        pin until GitHub stops returning it.
        """

        pins = load_pins(self.config_path)
        if not pins:
            return
        survivors = [pin for pin in pins if pin in fetched_identities]
        if survivors != pins:
            save_pins(survivors, self.config_path)
        for item in items:
            item.pinned = pin_key(item) in survivors

    def toggle_pin(self, item: WorkItem) -> bool:
        """Toggle the stored pin for ``item``, returning the new pinned state."""

        pins = load_pins(self.config_path)
        key = pin_key(item)
        if key in pins:
            pins.remove(key)
            pinned = False
        else:
            pins.append(key)
            pinned = True
        save_pins(pins, self.config_path)
        item.pinned = pinned
        return pinned

    def _load_included_items(self, report_progress: Callable[[str], None]) -> list[WorkItem]:
        """Fetch each persisted included URL, pruning gone or invalid entries.

        Transient failures keep the URL in the store so the next refresh
        can retry. Only permanent drops (state != OPEN, 404-style errors)
        remove the URL.
        """

        stored_urls = self.included_items_store.load()
        if not stored_urls:
            return []
        report_progress(f"Fetching {len(stored_urls)} included item(s)...")
        survivors: list[str] = []
        fetched: list[WorkItem] = []
        for url in stored_urls:
            parsed = parse_github_item_url(url)
            if parsed is None:
                continue
            try:
                item = self.github_client.fetch_item_by_url(
                    parsed, self.config.github_username, progress_callback=report_progress
                )
            except TransientFetchError:
                survivors.append(parsed.canonical_url)
                continue
            if item is None:
                continue
            survivors.append(parsed.canonical_url)
            fetched.append(item)
        if survivors != stored_urls:
            self.included_items_store.save(survivors)
        return fetched

    def include_item_by_url(
        self, url: str, existing_identities: set[ItemIdentity]
    ) -> IncludeResult:
        """Resolve a pasted URL to an ``IncludeResult`` for the TUI.

        The backend owns URL parsing, duplicate detection, fetching, and
        persistence so the TUI only has to consume the result. ``url`` is
        parsed; a known identity short-circuits with ``duplicate_identity``
        after idempotently persisting the canonical URL; an unknown
        identity is fetched and persisted on success. Transient fetch
        failures surface via ``transient_failure`` and do NOT persist so
        the URL is not retained for a URL that may never resolve.
        """

        parsed = parse_github_item_url(url)
        if parsed is None:
            return IncludeResult(invalid=True)
        identity: ItemIdentity = (parsed.item_type, parsed.repo, parsed.number)
        if identity in existing_identities:
            # Persist canonical URL idempotently so a URL pasted in a
            # non-canonical form (e.g. ``/pull/7/files``) is still saved
            # under its canonical shape for future sessions.
            self.included_items_store.add(parsed.canonical_url)
            return IncludeResult(duplicate_identity=identity)
        try:
            item = self.github_client.fetch_item_by_url(parsed, self.config.github_username)
        except TransientFetchError:
            return IncludeResult(transient_failure=True)
        if item is None:
            return IncludeResult(invalid=True)
        linked_issues_unavailable = False
        if item.item_type == WorkItemType.PR:
            try:
                linked = self.github_client.fetch_linked_issues_for_pull_request(
                    item.repo, item.number
                )
            except RuntimeError:
                linked_issues_unavailable = True
            else:
                item.linked_issues = tuple(linked)
                item.closing_issue_numbers = tuple(
                    sorted(number for repo, number in linked if repo == item.repo)
                )
        self.included_items_store.add(parsed.canonical_url)
        return IncludeResult(fetched_item=item, linked_issues_unavailable=linked_issues_unavailable)

    def resolve_analyze_command_tokens(self, tool: str) -> list[str]:
        return self.config.analyze_agent_command_tokens(tool)

    def analyze_item(
        self,
        item: WorkItem,
        tool: str,
        *,
        cwd: str | None = None,
        zellij_session: str | None = None,
        group: str | None = None,
    ) -> str | None:
        """Generate or retrieve analysis, returning the markdown file path.

        :param str tool: ``"cached"`` to return existing analysis, or the name of a
            configured analysis agent to force a fresh run with it.
        :param str cwd: Worktree the analysis pane runs in, needed for a fresh run.
        :param str zellij_session: Zellij session that hosts the analysis pane.
        :param str group: Zellij tab for the analysis pane.
        """

        if tool == "cached":
            cached_analysis = self.analysis_cache.load_analysis(item)
            if cached_analysis is not None:
                item.analysis = cached_analysis
                return str(self.analysis_cache.build_analysis_path(item))
            return None
        command_tokens = self.resolve_analyze_command_tokens(tool)
        analysis_content = self.analyzer.analyze(
            item,
            command_tokens=command_tokens,
            cwd=cwd,
            zellij_session=zellij_session,
            group=group,
        )
        if analysis_content is None:
            return None
        self.analysis_cache.save(item, analysis_content)
        item.analysis = analysis_content
        item.analyzed_at = self.analysis_cache.load_analysis_date(item)
        return str(self.analysis_cache.build_analysis_path(item))
