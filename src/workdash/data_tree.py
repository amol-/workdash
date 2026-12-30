"""The persistent Workdash data tree inside the configured workdir.

Analyses, repository notes, WebDAV memory notes, and dashboard session records
live under ``<workdir>/data``; configuration, binaries, and logs stay in the
config directory.
"""

from __future__ import annotations

import re
from pathlib import Path

_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
_ANALYSIS_KINDS = {"issue": "ISSUE", "pr": "PR"}


def sanitize_cache_filename_component(component: str) -> str:
    """Map an arbitrary text component to a filesystem-safe cache token."""

    sanitized = _UNSAFE_FILENAME_CHARS.sub("_", component.strip()).strip("._-")
    return sanitized or "unknown"


def split_repository(repo: str) -> tuple[str, str]:
    """Return the owner and name of an ``owner/repo`` repository string."""

    owner, separator, repository = repo.partition("/")
    if separator != "/" or not owner or not repository:
        raise ValueError(f"Work item repo must be in 'owner/repo' format: {repo!r}")
    return owner, repository


def analysis_kind(item_type: str) -> str:
    """Return the analysis file kind prefix for a work item type name."""

    return _ANALYSIS_KINDS[item_type.lower()]


def data_root(workdir: str) -> Path:
    """Return the root of the persistent data tree inside *workdir*."""

    # Config values are strings, but callers may hand a Path through.
    if not str(workdir or "").strip():
        raise RuntimeError(
            "Cannot locate the Workdash data tree: no workdir is configured. "
            "Run 'workdash --configure' to set one."
        )
    return Path(workdir).expanduser() / "data"


def repo_data_dir(root: Path, repo: str) -> Path:
    """Return the directory of one repository inside the data tree *root*.

    Owner and repository components stay raw so the on-disk name matches the
    repository string kept in analysis metadata.
    A path-dangerous component — empty, ``.``, ``..``, or containing ``/`` —
    falls back to the sanitized token so it cannot escape the data tree.
    """

    owner, repository = split_repository(repo)
    return root / _directory_name(owner) / _directory_name(repository)


def _directory_name(component: str) -> str:
    if component in ("", ".", "..") or "/" in component:
        return sanitize_cache_filename_component(component)
    return component


def notes_dir(root: Path, repo: str) -> Path:
    """Return the repository notes directory inside the data tree *root*."""

    return repo_data_dir(root, repo) / "notes"


def sessions_dir(root: Path) -> Path:
    """Return the dashboard session record directory inside the data tree *root*."""

    return root / "sessions"


def analysis_paths(root: Path, repo: str, kind: str, number: int) -> tuple[Path, Path]:
    """Return the (metadata JSON, markdown) paths of one cached analysis."""

    directory = repo_data_dir(root, repo) / "analyses"
    stem = f"{kind}-{number}"
    return directory / f"{stem}.json", directory / f"{stem}.md"
