"""Prove the release workflow accepts the version currently in pyproject.toml."""

import re
import tomllib
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_TAG_FORMAT = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")


def test_pyproject_version_passes_release_tag_validation():
    version = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert _TAG_FORMAT.match(version), (
        f"version {version!r} would fail the release workflow tag check"
    )


def test_release_workflow_triggers_on_version_tags():
    workflow = yaml.safe_load((_ROOT / ".github/workflows/release.yml").read_text())
    # YAML 1.1 parses the bare key "on" as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["push"]["tags"] == ["*.*.*"]
