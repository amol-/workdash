"""Prove the release workflow: tag validation accepts the pyproject.toml version,
version tags trigger it, and it builds the wheel and sdist, attaches them to a
generated GitHub release, and publishes to PyPI through Trusted Publishing."""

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


def test_release_workflow_builds_wheel_and_sdist():
    workflow = yaml.safe_load((_ROOT / ".github/workflows/release.yml").read_text())
    steps = workflow["jobs"]["release"]["steps"]
    builds = [step["run"] for step in steps if "python -m build" in step.get("run", "")]
    assert len(builds) == 1, "release job must build the distributions with python -m build"
    # Without --wheel/--sdist, python -m build writes both artifacts into dist/.
    assert "--wheel" not in builds[0] and "--sdist" not in builds[0]


def test_release_workflow_attaches_dist_to_a_generated_github_release():
    workflow = yaml.safe_load((_ROOT / ".github/workflows/release.yml").read_text())
    steps = workflow["jobs"]["release"]["steps"]
    creates = [step["run"] for step in steps if "gh release create" in step.get("run", "")]
    assert len(creates) == 1, "release job must create the GitHub release with gh"
    assert "--generate-notes" in creates[0]
    assert "dist/*" in creates[0]


def test_release_workflow_publishes_to_pypi_through_trusted_publishing():
    workflow = yaml.safe_load((_ROOT / ".github/workflows/release.yml").read_text())
    steps = workflow["jobs"]["release"]["steps"]
    publishers = [step for step in steps if "pypa/gh-action-pypi-publish" in step.get("uses", "")]
    assert len(publishers) == 1, "release job must publish with pypa/gh-action-pypi-publish"
    # Trusted Publishing authenticates through OIDC, which needs id-token: write.
    assert workflow["permissions"]["id-token"] == "write"
