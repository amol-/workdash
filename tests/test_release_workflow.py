"""Prove the release workflow accepts the version currently in pyproject.toml."""

import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_version_passes_release_tag_validation():
    workflow = (_ROOT / ".github/workflows/release.yml").read_text()
    # Use the patterns the workflow itself enforces, not private copies.
    tag_pattern = re.search(r"grep -qE '([^']+)'", workflow).group(1)
    version_grep = re.search(r"grep -oP '([^']+)'", workflow).group(1)
    # Python's re lacks \K, so turn the post-\K remainder into a capture group.
    py_pattern = version_grep.replace(r"\K", "(") + ")"
    pyproject = (_ROOT / "pyproject.toml").read_text()
    version = re.search(py_pattern, pyproject, re.MULTILINE).group(1)
    assert re.match(tag_pattern, version), (
        f"version {version!r} would fail the release workflow tag check"
    )


def test_release_workflow_triggers_on_version_tags():
    workflow = yaml.safe_load((_ROOT / ".github/workflows/release.yml").read_text())
    # YAML 1.1 parses the bare key "on" as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["push"]["tags"] == ["*.*.*"]
