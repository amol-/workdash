import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from capture.drive import capture
from capture.shots import SHOTS
from capture.world import build
from generate import validate_capture
from pytest_bdd import then, when

ROOT = Path(__file__).resolve().parents[3]


@when("a visitor opens the issue viewer demo on the Work page", target_fixture="demo_shot")
def open_issue_demo():
    return "viewer"


@when("a visitor opens the cached analysis demo on the Work page", target_fixture="demo_shot")
def open_analysis_demo():
    return "analysis-viewer"


@when('a visitor watches "From issue to merged pull request"', target_fixture="demo_shot")
def watch_dispatch_demo():
    return "loop"


@then(
    "they can read issue #42's context, expected behavior, and acceptance criteria for improving contributor handoffs"
)
@then("they can read findings, a proposed approach, and verification steps for the same issue #42")
@then(
    "they see Workdash above a staged Claude Code session actively working on issue #42's handoff guide",
    target_fixture="dispatch_pull_requests",
)
def demo_shows_the_task(demo_shot):
    if not os.environ.get("WORKDASH_TEST_SITE_CAPTURES"):
        pytest.skip(
            "Set WORKDASH_TEST_SITE_CAPTURES=1 with pinned Zellij and uv to run the captures"
        )
    assert shutil.which("zellij") and shutil.which("uv")
    _, size, steps, _ = SHOTS[demo_shot]
    # Zellij sockets require a shorter directory than pytest's per-test paths.
    with TemporaryDirectory(prefix="wds-") as temp:
        work = Path(temp)
        cast = work / f"{demo_shot}.cast"
        capture(build(ROOT, work / "world"), size, steps, cast)
        validate_capture(demo_shot, cast)
        home = work / "world/home"
        assert not (home / "gh-errors.log").exists()
        if demo_shot == "loop":
            return json.loads((home / "gh-state.json").read_text())["pull_requests"]


@then("they see the pull request go through review and merge, closing the issue")
def demo_shows_the_merge(dispatch_pull_requests):
    (pull,) = dispatch_pull_requests.values()
    assert pull["state"] == "MERGED"
    assert pull["body"] == "Fixes #42"
