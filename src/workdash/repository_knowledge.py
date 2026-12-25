"""Local repository knowledge shared by Joplin and coding agents."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
import time
from collections import defaultdict
from collections.abc import Iterable
from contextlib import ExitStack, suppress
from enum import Enum, IntEnum, auto
from functools import cache
from pathlib import Path
from stat import S_IMODE, S_ISDIR, S_ISREG
from typing import NamedTuple

from .analysis_cache import sanitize_cache_filename_component
from .git import GitHelper
from .models import WorkItem

logger = logging.getLogger("workdash.control")
_NOTEBOOK_RECORDS_DIR = ".joplin-notebooks"
_MAX_LOCAL_COMPONENT_BYTES = 255
_GITHUB = "github.com"


def repository_notes_path(
    cache_root: Path, item: WorkItem, dashboard_items: Iterable[WorkItem] = ()
) -> Path | None:
    """Find the notebook's notes directory without publishing it."""
    target = _notebook_target(item)
    if target is None:
        return None
    with suppress(OSError, UnicodeError):
        knowledge = _read_repository_knowledge(cache_root, dashboard_items, requested=target)
        selected = knowledge.notes_bindings.get(target)
        if selected is not None:
            return knowledge.notes_destinations[selected]
    return None


class ResolvedNotebook(NamedTuple):
    spelling: str
    notes_destination: Path | None
    disk_modified: float | None
    notes_published_ms: int


def notebook_inventory(
    cache_root: Path, dashboard_items: Iterable[WorkItem], minimum_publication_ms: int | None
) -> tuple[list[tuple[_AnalysisSource, float]], list[ResolvedNotebook]]:
    """Return dated analysis sources and resolved notebooks in spelling order."""
    with ExitStack() as publication:
        lock_denied = None
        if minimum_publication_ms is not None:
            # Dashboards sharing a config directory coordinate via a local filesystem lock.
            cache_root.parent.mkdir(parents=True, exist_ok=True)
            try:
                directory_fd = os.open(cache_root.parent, os.O_RDONLY | os.O_DIRECTORY)
            except PermissionError as error:
                lock_denied = error
            else:
                publication.callback(os.close, directory_fd)
                fcntl.flock(directory_fd, fcntl.LOCK_EX)

        knowledge = _read_repository_knowledge(cache_root, dashboard_items)
        published = {
            repo: record.published_ms
            for repo, record in knowledge.records.items()
            if record.published_ms is not None
        }
        if minimum_publication_ms is not None:
            records_root = cache_root.parent / _NOTEBOOK_RECORDS_DIR
            for repo, write in sorted(
                knowledge.marker_writes.items(),
                key=lambda entry: (
                    entry[1].kind is not _MarkerWriteKind.LEGACY_CONFIRMATION,
                    entry[0],
                ),
            ):
                required = write.kind is _MarkerWriteKind.REQUIRED_PUBLICATION
                if lock_denied is not None:
                    if required:
                        raise lock_denied
                    continue
                path = records_root / repo / "notes"
                try:
                    if write.kind is _MarkerWriteKind.LEGACY_CONFIRMATION:
                        _confirm_legacy_notes_record(path)
                        continue
                    record = _retain_notes_record(
                        path,
                        None
                        if write.kind is _MarkerWriteKind.OPTIONAL_PROVENANCE
                        else minimum_publication_ms,
                        host=write.host,
                        existing=knowledge.records.get(repo),
                        spelling=repo,
                    )
                except OSError:
                    if required:
                        raise
                    continue
                if record and record.published_ms is not None:
                    published[repo] = record.published_ms
        disk_modified = {
            repo: directory.stat().st_mtime for repo, directory in knowledge.notes.items()
        }
    analyses = []
    for source in knowledge.analyses:
        repo, _, _, analysis, _ = source
        modified = analysis.stat().st_mtime
        disk_modified[repo] = max(modified, disk_modified.get(repo, 0))
        analyses.append((source, modified))
    notebooks = [
        ResolvedNotebook(repo, destination, disk_modified.get(repo), published.get(repo, 0))
        for repo, destination in sorted(knowledge.notes_destinations.items())
    ]
    return analyses, notebooks


def memory_publication_ms(
    cache_root: Path, repo: str, minimum_publication_ms: int | None
) -> int | None:
    """Read the timestamp-only memory marker, creating it on first publication."""
    path = cache_root.parent / _NOTEBOOK_RECORDS_DIR / repo / "memory"
    if not _safe_marker_parents(path):
        return None
    if minimum_publication_ms is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with (
            suppress(FileExistsError),
            open(path, "xb", opener=_open_without_symlink) as marker,
        ):
            _set_publication_marker_time(marker.fileno(), minimum_publication_ms)
    info = _regular_marker_stat(path)
    return info.st_mtime_ns // 1_000_000 if info is not None else None


type _NotebookTarget = tuple[str, str]


def _notebook_target(item: WorkItem) -> _NotebookTarget | None:
    if item.todo_target is None:
        host, repo = _GITHUB, item.repo
    elif (identity := GitHelper.repository_identity(item.todo_target)) is not None:
        # Use the remote's existing authority, including explicitly written default ports.
        host, repo = identity
        if host != _GITHUB:
            repo = "/".join(repo.rsplit("/", 2)[-2:])
    else:
        return None
    return (repo, host) if _is_repository_path(repo) else None


type _AnalysisSource = tuple[str, str, int, Path, Path]


class _NotebookRecord(NamedTuple):
    published_ms: int | None
    host: str | None
    spelling: str

    _IDENTITY_ONLY = b"I"

    @property
    def is_published(self) -> bool:
        return self.published_ms is not None

    @property
    def retains_notebook(self) -> bool:
        # A known origin recorded on sync preserves the ID without setting a publication time.
        return self.is_published or bool(self.host)

    @property
    def is_legacy(self) -> bool:
        return self.host == ""

    @property
    def is_github(self) -> bool:
        return self.host == _GITHUB

    @property
    def external_host(self) -> str | None:
        return self.host if self.host and not self.is_github else None

    @classmethod
    def decode(cls, content: bytes, spelling: bytes, published_ms: int) -> _NotebookRecord:
        token = content.removeprefix(cls._IDENTITY_ONLY)
        host = {b"": "", b"G": _GITHUB}.get(token)
        if token.startswith(b"X:"):
            host = os.fsdecode(token[2:])
        return cls(
            published_ms=None if content.startswith(cls._IDENTITY_ONLY) else published_ms,
            host=host,
            spelling=os.fsdecode(spelling),
        )

    @classmethod
    def encode(cls, host: str, spelling: str = "", *, identity_only: bool) -> bytes:
        token = b"G" if host == _GITHUB else b"X:" + os.fsencode(host)
        header = (cls._IDENTITY_ONLY if identity_only else b"") + token
        return header + b"\n" + os.fsencode(spelling) if spelling else header


class _MarkerWriteKind(Enum):
    REQUIRED_PUBLICATION = auto()
    OPTIONAL_PROMOTION = auto()
    OPTIONAL_PROVENANCE = auto()
    LEGACY_CONFIRMATION = auto()


class _MarkerWrite(NamedTuple):
    kind: _MarkerWriteKind
    host: str


class _RepositoryKnowledge(NamedTuple):
    notes_bindings: dict[_NotebookTarget, str]
    analyses: list[_AnalysisSource]
    notes: dict[str, Path]
    notes_destinations: dict[str, Path | None]
    records: dict[str, _NotebookRecord]
    marker_writes: dict[str, _MarkerWrite]


def _read_repository_knowledge(
    cache_root: Path,
    dashboard_items: Iterable[WorkItem],
    *,
    requested: _NotebookTarget | None = None,
) -> _RepositoryKnowledge:
    repo_scope = requested[0] if requested is not None else None
    repo_key = repo_scope.casefold() if repo_scope is not None else None
    tracked = {
        candidate
        for item in dashboard_items
        if (candidate := _notebook_target(item)) is not None
        and (repo_key is None or candidate[0].casefold() == repo_key)
    }
    notes_root = cache_root.parent / "notes"
    records_root = cache_root.parent / _NOTEBOOK_RECORDS_DIR
    exact_only = False
    try:
        notes = dict(_discover_repository_dirs(notes_root, repo_key))
        record_dirs = (
            []
            if records_root.is_symlink()
            else list(_discover_repository_dirs(records_root, repo_key))
        )
    except PermissionError:
        if repo_scope is None:
            raise
        directory = notes_root / repo_scope
        if not (_is_safe_notes_directory(directory) and directory.is_dir()):
            raise
        # An incomplete alias scan can miss origin markers. Trust only the exact path.
        exact_only = True
        tracked = {candidate for candidate in tracked if candidate[0] == repo_scope}
        notes = {repo_scope: directory}
        record_dirs = [(repo_scope, records_root / repo_scope)]

    note_spellings = {}
    for spelling in notes:
        note_spellings.setdefault(spelling.casefold(), []).append(spelling)
    records = {}
    for spelling, directory in record_dirs:
        record = _read_notes_record(directory / "notes")
        if record is None:
            continue
        saved = record.spelling
        if saved.casefold() == spelling.casefold():
            with suppress(OSError):
                if (records_root / saved).samefile(directory):
                    spelling = saved
            # A note written after publication can inherit different directory
            # casing on disk. Keep it under the same ID only for the same path.
            notes_path = notes_root / spelling
            if spelling not in notes and not (
                notes_path.parent.is_symlink() or notes_path.is_symlink()
            ):
                for variant in note_spellings.get(spelling.casefold(), ()):
                    with suppress(OSError):
                        if variant in notes and notes_path.samefile(notes[variant]):
                            notes[spelling] = notes.pop(variant)
                            break
        records[spelling] = record
    analyses = [
        source
        for source in _discover_analyses(cache_root, repo_scope)
        if (not exact_only or source[0] == repo_scope) and _is_repository_path(source[0])
    ]

    return _resolve_notebook_notes(tracked, notes, analyses, records, cache_root.parent, requested)


def _resolve_notebook_notes(
    tracked: set[_NotebookTarget],
    notes: dict[str, Path],
    analyses: list[_AnalysisSource],
    records: dict[str, _NotebookRecord],
    knowledge_root: Path,
    requested: _NotebookTarget | None,
) -> _RepositoryKnowledge:
    notes_root = knowledge_root / "notes"
    memory_root = knowledge_root / "memory"
    analysis_repos = {source[0] for source in analyses}

    @cache
    def notes_destination(spelling: str) -> Path | None:
        directory = notes_root / spelling
        return directory if _is_safe_notes_directory(directory) else None

    groups: dict[str, dict[str, set[str]]] = defaultdict(dict)
    for spelling in notes.keys() | records.keys() | analysis_repos:
        groups[spelling.casefold()][spelling] = set()
    for spelling, host in tracked:
        groups[spelling.casefold()].setdefault(spelling, set()).add(host)

    requested_group = requested[0].casefold() if requested is not None else None
    bindings = {}
    marker_writes = {}
    read_only = set()
    for group, variants in groups.items():
        untracked_request = (
            requested if group == requested_group and requested not in tracked else None
        )
        github = {spelling for spelling, hosts in variants.items() if _GITHUB in hosts}
        tracked_notebooks = {}
        github_facts = {}
        # Reserve host-owned paths before considering GitHub aliases.
        for spelling, hosts in variants.items():
            record = records.get(spelling)
            if record and (external_host := record.external_host):
                if external_host in hosts:
                    tracked_notebooks[spelling] = external_host
                continue
            if (
                hosts
                and spelling not in github
                and spelling not in analysis_repos
                and (record is None or record.is_legacy)
            ):
                if len(hosts) == 1:
                    tracked_notebooks[spelling] = next(iter(hosts))
                continue
            if github or (untracked_request is not None and untracked_request[1] == _GITHUB):
                has_memory = False
                if _GITHUB in hosts:
                    directory = memory_root / spelling
                    with suppress(OSError):
                        has_memory = (
                            not (directory.parent.is_symlink() or directory.is_symlink())
                            and directory.is_dir()
                        )
                github_facts[spelling] = _NotebookFacts(
                    record=record,
                    has_notes=spelling in notes,
                    has_analysis=spelling in analysis_repos,
                    has_memory=has_memory,
                    notes_safe=(spelling in github or spelling in analysis_repos)
                    and notes_destination(spelling) is not None,
                )

        # Keep distinct legacy stores at their exact spellings rather than guessing ownership.
        ambiguous_notes = (
            sum(
                not (repo in records and records[repo].external_host)
                for repo in variants.keys() & notes.keys()
            )
            > 1
        )
        anchors, shared_github = _select_github_notebooks(
            github_facts, github, ambiguous_notes=ambiguous_notes
        )
        exact_github = github & anchors
        aliases = github - exact_github
        tracked_notebooks.update(dict.fromkeys(exact_github, _GITHUB))
        bindings.update({(repo, host): repo for repo, host in tracked_notebooks.items()})

        legacy_publications = {
            spelling
            for spelling in variants.keys() & records.keys()
            if records[spelling].is_published and records[spelling].is_legacy
        }
        github_notebooks = exact_github | {
            spelling for spelling in variants.keys() & records.keys() if records[spelling].is_github
        }
        if aliases and shared_github is not None:
            github_notebooks.add(shared_github)
            tracked_notebooks[shared_github] = _GITHUB
            bindings.update({(alias, _GITHUB): shared_github for alias in aliases})
            if shared_github in legacy_publications and variants[shared_github] == {_GITHUB}:
                marker_writes[shared_github] = _MarkerWrite(
                    _MarkerWriteKind.LEGACY_CONFIRMATION, _GITHUB
                )

        for repo, host in tracked_notebooks.items():
            if repo in records and records[repo].retains_notebook:
                continue
            if repo in notes or repo in analysis_repos:
                if notes_destination(repo) is not None and (
                    (host == _GITHUB and repo in analysis_repos)
                    or (not ambiguous_notes and variants[repo] == {host})
                ):
                    marker_writes[repo] = _MarkerWrite(_MarkerWriteKind.OPTIONAL_PROVENANCE, host)
            else:
                marker_writes[repo] = _MarkerWrite(_MarkerWriteKind.REQUIRED_PUBLICATION, host)

        # Disk notes can keep placeholders read-only even when no identity was saved.
        if (
            github_notebooks
            or any(
                tracked_notebooks.get(spelling, _GITHUB) == _GITHUB
                for spelling in legacy_publications
            )
            or any(
                (not hosts or _GITHUB in hosts)
                and (spelling not in records or not records[spelling].external_host)
                for spelling, hosts in variants.items()
                if spelling in notes
            )
        ):
            read_only.update(
                (variants.keys() & analysis_repos)
                - notes.keys()
                - records.keys()
                - github_notebooks
            )

        # An agent lookup follows the group's choice without claiming a path for its host.
        if untracked_request is not None:
            spelling, host = untracked_request
            record = records.get(spelling)
            if host == _GITHUB:
                selected = spelling if spelling in anchors else shared_github
                if selected is not None:
                    bindings[untracked_request] = selected
            elif (record and record.external_host == host) or (
                spelling not in github_notebooks
                and spelling not in analysis_repos
                and not variants.get(spelling)
                and (record is None or record.is_legacy)
                and (spelling in notes or spelling in legacy_publications)
            ):
                bindings[untracked_request] = spelling

    if requested is not None and requested_group not in groups:
        bindings[requested] = requested[0]
    disk_backed = notes.keys() | analysis_repos
    resolved = disk_backed | set(bindings.values())
    for repo, record in records.items():
        if record.retains_notebook:
            resolved.add(repo)
        if record.host and not record.is_published and repo not in disk_backed:
            # Timestamp the observed loss so memory can sync when it becomes eligible again.
            marker_writes[repo] = _MarkerWrite(_MarkerWriteKind.OPTIONAL_PROMOTION, record.host)
    destinations = {
        repo: None if repo in read_only else notes_destination(repo) for repo in resolved
    }
    return _RepositoryKnowledge(
        bindings,
        analyses,
        notes,
        destinations,
        records,
        marker_writes,
    )


class _NotebookEvidence(IntEnum):
    CONFIRMED_GITHUB = auto()
    PUBLICATION = auto()
    NOTES = auto()
    ANALYSIS = auto()
    MEMORY = auto()
    DASHBOARD = auto()


class _NotebookFacts(NamedTuple):
    record: _NotebookRecord | None
    has_notes: bool
    has_analysis: bool
    has_memory: bool
    notes_safe: bool


def _select_github_notebooks(
    facts_by_spelling: dict[str, _NotebookFacts], github: set[str], *, ambiguous_notes: bool
) -> tuple[set[str], str | None]:
    """Keep exact notebook anchors and rank the spellings available to aliases."""
    anchors = set()
    candidates = []
    for spelling, facts in facts_by_spelling.items():
        record = facts.record
        spelling_penalty = unpublished_confirmation = False
        if record and record.is_github:
            evidence = _NotebookEvidence.CONFIRMED_GITHUB
            spelling_penalty = spelling not in github
            unpublished_confirmation = not record.is_published
        elif record and record.is_published:
            evidence = _NotebookEvidence.PUBLICATION
            spelling_penalty = spelling not in github
        elif facts.has_notes:
            evidence = _NotebookEvidence.NOTES
        elif facts.has_analysis:
            evidence = _NotebookEvidence.ANALYSIS
        elif spelling in github:
            evidence = _NotebookEvidence.MEMORY if facts.has_memory else _NotebookEvidence.DASHBOARD
            spelling_penalty = not facts.has_memory and spelling != spelling.casefold()
        else:
            continue
        anchored = evidence <= _NotebookEvidence.NOTES
        if anchored:
            anchors.add(spelling)
        if ambiguous_notes and not (
            evidence == _NotebookEvidence.CONFIRMED_GITHUB or facts.has_notes and facts.has_analysis
        ):
            continue
        # Only unanchored spellings yield to safer paths; resolve ties by exact spelling.
        candidates.append(
            (
                not anchored and not facts.notes_safe,
                evidence,
                spelling_penalty,
                unpublished_confirmation,
                spelling,
            )
        )
    shared = min(candidates)[-1] if candidates else None
    return anchors, shared


def _is_safe_notes_directory(directory: Path) -> bool:
    """Allow a missing notes directory and links only at the notes root."""
    root = directory.parent.parent
    if root.is_symlink() and not root.is_dir():
        return False
    for component in (root, directory.parent, directory):
        with suppress(FileNotFoundError):
            if not S_ISDIR(component.stat(follow_symlinks=component == root).st_mode):
                return False
    return True


def _read_notes_record(path: Path) -> _NotebookRecord | None:
    if not _safe_marker_parents(path):
        return None
    info = _regular_marker_stat(path)
    if info is None:
        return None

    try:
        with open(path, "rb", opener=_open_without_symlink) as marker:
            content = marker.readline(2 * _MAX_LOCAL_COMPONENT_BYTES + 4).removesuffix(b"\n")
            spelling = marker.read(2 * _MAX_LOCAL_COMPONENT_BYTES + 1)
            info = os.fstat(marker.fileno())
    except FileNotFoundError:
        return None
    except OSError:
        # Keep the publication discoverable without assigning it a host.
        return _NotebookRecord(info.st_mtime_ns // 1_000_000, None, "")
    return _NotebookRecord.decode(content, spelling, info.st_mtime_ns // 1_000_000)


def _confirm_legacy_notes_record(path: Path) -> None:
    """Record the GitHub host without overriding separately discovered notebook IDs."""
    if not _safe_marker_parents(path) or _regular_marker_stat(path) is None:
        return
    with open(path, "r+b", opener=_open_without_symlink) as marker:
        if marker.read(1):
            return
        info = os.fstat(marker.fileno())
    _replace_notes_record(path, _NotebookRecord.encode(_GITHUB, identity_only=False), info)


def _retain_notes_record(
    path: Path,
    minimum_publication_ms: int | None,
    *,
    host: str,
    existing: _NotebookRecord | None,
    spelling: str,
) -> _NotebookRecord | None:
    if not _safe_marker_parents(path):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _NotebookRecord.encode(host, spelling, identity_only=minimum_publication_ms is None)
    mode = "r+b" if existing is not None else "xb"
    with (
        suppress(FileExistsError, FileNotFoundError),
        open(path, mode, opener=_open_without_symlink) as marker,
    ):
        if existing is not None:
            if marker.read(1) == _NotebookRecord._IDENTITY_ONLY:
                _replace_notes_record(
                    path, content, os.fstat(marker.fileno()), minimum_publication_ms
                )
        else:
            marker.write(content)
            if minimum_publication_ms is not None:
                marker.flush()
                _set_publication_marker_time(marker.fileno(), minimum_publication_ms)
    return _read_notes_record(path)


def _replace_notes_record(
    path: Path,
    content: bytes,
    info: os.stat_result,
    minimum_publication_ms: int | None = None,
) -> None:
    """Keep the old record intact until the replacement has its final timestamp."""
    fd, staged = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as marker:
            marker.write(content)
            marker.flush()
            os.fchmod(fd, S_IMODE(info.st_mode))
            if minimum_publication_ms is None:
                os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
            else:
                _set_publication_marker_time(fd, minimum_publication_ms)
        os.replace(staged, path)
    finally:
        Path(staged).unlink(missing_ok=True)


def _safe_marker_parents(path: Path) -> bool:
    return not any(directory.is_symlink() for directory in path.parents[:3])


def _regular_marker_stat(path: Path) -> os.stat_result | None:
    with suppress(FileNotFoundError):
        info = path.lstat()
        if S_ISREG(info.st_mode):
            return info
    return None


def _set_publication_marker_time(marker_fd: int, minimum_ms: int) -> None:
    """Keep a new publication visible to clients that already synced."""
    published_ns = max(time.time_ns() // 1_000_000, minimum_ms) * 1_000_000
    os.utime(marker_fd, ns=(published_ns, published_ns))


def _open_without_symlink(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW)


def _is_repository_path(repo):
    parts = repo.split("/")
    if len(parts) != 2 or "\0" in repo or any(part in ("", ".", "..") for part in parts):
        return False
    if any(len(os.fsencode(part)) > _MAX_LOCAL_COMPONENT_BYTES for part in parts):
        logger.warning(f"Skipping Joplin notebook for {repo!r}: local path is too long")
        return False
    return True


def _discover_analyses(cache_root: Path, repository: str | None):
    analyses = cache_root / "analyses"
    repo_key = repository.casefold() if repository is not None else None
    if repository is not None:
        prefix = "_".join(map(sanitize_cache_filename_component, repository.split("/"))).casefold()
        filename_prefixes = (f"{prefix}_issue", f"{prefix}_pr")
    for metadata in sorted(analyses.glob("*.json")):
        if repo_key is not None and not metadata.name.casefold().startswith(filename_prefixes):
            continue
        try:
            if metadata.is_symlink():
                continue
            item = json.loads(metadata.read_text(encoding="utf-8"))["work_item"]
            repo = item["repo"]
            if not isinstance(repo, str) or not isinstance(item["item_type"], str):
                continue
            if repo_key is not None and repo.casefold() != repo_key:
                continue
            owner, name = repo.split("/")
            number = item["number"]
            kind = {"issue": "ISSUE", "pr": "PR"}[item["item_type"].lower()]
            if not owner or not name or type(number) is not int or number < 1:
                continue
            prefix = f"{sanitize_cache_filename_component(owner)}_{sanitize_cache_filename_component(name)}_{kind}"
            if metadata.name != f"{prefix}{number}.json":
                continue
            analysis = analyses / f"{prefix}-{number}.md"
            if analysis.is_symlink() or not analysis.is_file():
                continue
        except (ValueError, KeyError, TypeError):
            continue
        except OSError:
            # Analysis metadata is optional evidence only for agent notes lookup.
            if repository is None:
                raise
            continue
        yield repo, kind, number, analysis, metadata


def _discover_repository_dirs(root: Path, repo_key: str | None):
    owner, name = repo_key.split("/") if repo_key is not None else (None, None)
    for owner_dir in sorted(root.iterdir()) if root.is_dir() else ():
        if owner is not None and owner_dir.name.casefold() != owner:
            continue
        if owner_dir.is_symlink() or not owner_dir.is_dir():
            continue
        for repo_dir in sorted(owner_dir.iterdir()):
            if name is not None and repo_dir.name.casefold() != name:
                continue
            if not repo_dir.is_symlink() and repo_dir.is_dir():
                yield f"{owner_dir.name}/{repo_dir.name}", repo_dir
