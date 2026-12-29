"""BDD step definitions for branchdiff feature.

Tests the standalone `workdash branchdiff` CLI command that displays
a side-by-side diff viewer for git repositories.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import shutil
import subprocess
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pytest_bdd import given, parsers, then, when
from textual.widgets import TextArea

import workdash.branchdiff as branchdiff_module
import workdash.launcher as launcher
from workdash.backend import WorkdashBackend
from workdash.control.session import WorkdashSession
from workdash.git import BinaryFileError
from workdash.github_client import GitHubClient
from workdash.models import WorkItemKind, WorkItemType
from workdash.workdash import main as workdash_main
from zellij_pane_launch import mark_pane_started, pane_launch

from .common import make_valid_config, make_work_item, run_app


@given("the default branch has the old renderer and my checkout has the new renderer")
def _renderer_branch(scenario_state, tmp_path, monkeypatch):
    repo = _create_git_repo(tmp_path)
    monkeypatch.chdir(repo)
    renderer = repo / "renderer.txt"
    renderer.write_text("old renderer\n")
    subprocess.run(["git", "add", renderer.name], check=True)
    subprocess.run(["git", "commit", "-qm", "Old renderer"], check=True)
    subprocess.run(["git", "switch", "-qc", "feature"], check=True)
    renderer.write_text("new renderer\n")
    scenario_state["renderer"] = renderer
    _fake_gh(monkeypatch)


@given("my work is based on the release branch, which has a different renderer")
def _release_renderer(scenario_state):
    renderer = scenario_state["renderer"]
    subprocess.run(["git", "switch", "-qc", "release"], check=True)
    renderer.write_text("release renderer\n")
    subprocess.run(["git", "commit", "-qam", "Release renderer"], check=True)
    subprocess.run(["git", "switch", "-qC", "feature"], check=True)
    renderer.write_text("new renderer\n")


@given("GitHub is slow to return pull request details")
def _add_github_origin():
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"], check=True
    )


@when(
    "I run `workdash branchdiff` from my tiled Zellij shell and press q while the pull request "
    "details are still loading"
)
def _quit_branchdiff_while_loading(scenario_state, quit_branchdiff_in_zellij):
    repo = scenario_state["renderer"].parent
    fullscreen, restored = quit_branchdiff_in_zellij(repo)
    scenario_state.update(fullscreen_while_reviewing=fullscreen, tiled_layout_restored=restored)


@when("I run `workdash branchdiff` outside Zellij")
@when("I run `workdash branchdiff`")
@when(parsers.parse("I run `workdash branchdiff {target}`"))
def _run_branchdiff(scenario_state, monkeypatch, fake_branch_gh, target=None):
    def run(app):
        async def review():
            async with app.run_test(size=(100, 20)) as pilot:
                if refresh := scenario_state.get("refresh_with_slow_github"):
                    await refresh(pilot)
                else:
                    await pilot.pause()
                    scenario_state["opening_screen"] = await _render_pull_request_diff(pilot)
                await pilot.press("q")
                assert not app.is_running

        asyncio.run(review())

    monkeypatch.setattr(branchdiff_module.BranchDiffApp, "run", run)
    monkeypatch.setenv("COLORTERM", "truecolor")
    assert workdash_main(["branchdiff", *([target] if target else [])]) == 0


@then("the viewer opens on the renderer file with the old and new lines side by side")
def _default_diff(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "renderer.txt" in screen
    assert any("old renderer" in row and "new renderer" in row for row in screen.splitlines())


@then("the viewer compares the release renderer with my new renderer")
def _release_diff(scenario_state):
    screen = scenario_state["opening_screen"]
    assert any("release renderer" in row and "new renderer" in row for row in screen.splitlines())
    assert "old renderer" not in screen


@given("my release pull request #7 is passing CI and my newer main pull request #9 is failing CI")
def _pull_requests_to_release_and_main(monkeypatch):
    _add_github_origin()

    def status(command):
        states = {7: "SUCCESS", 9: "FAILURE"}
        state = next(
            value
            for number, value in states.items()
            if f"pullRequest(number: {number})" in command[-1]
        )
        return {
            "data": {
                "repository": {
                    "pullRequest": {
                        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]},
                        "reviewRequests": {"totalCount": 0},
                        "closingIssuesReferences": {"nodes": []},
                    }
                }
            }
        }

    _fake_gh(
        monkeypatch,
        pulls=[
            {
                "number": number,
                "title": f"Update renderer for {base}",
                "html_url": f"https://github.com/owner/repo/pull/{number}",
                "state": "open",
                "draft": False,
                "head": {"label": "owner:feature"},
                "base": {"ref": base},
            }
            for number, base in [(9, "main"), (7, "release")]
        ],
        graphql_payload=status,
    )


@then("the header shows pull request #7 with passing CI")
def _header_shows_release_pr(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "PR #7 OPEN ✓" in screen, screen
    assert "PR #9" not in screen


@given(
    "my fork branch has an approved pull request with passing CI into the upstream "
    "repository's main branch"
)
def _fork_with_upstream_pr(scenario_state, tmp_path, monkeypatch):
    _, main_sha = _header_repo_with_origin(scenario_state, tmp_path, monkeypatch)
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/contributor/fork.git"],
        check=True,
    )
    subprocess.run(
        ["git", "remote", "add", "upstream", "https://github.com/owner/repo.git"], check=True
    )
    subprocess.run(["git", "update-ref", "refs/remotes/upstream/main", main_sha], check=True)

    def status(command):
        query = command[-1]
        approved = 'repository(owner: "owner", name: "repo") { pullRequest(number: 7)' in query
        state = "SUCCESS" if approved else "FAILURE"
        return {
            "data": {
                "repository": {
                    "pullRequest": {
                        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]},
                        "reviewDecision": "APPROVED" if approved else "CHANGES_REQUESTED",
                        "reviewRequests": {"totalCount": 0},
                        "closingIssuesReferences": {"nodes": []},
                    }
                }
            }
        }

    _fake_gh(
        monkeypatch,
        pulls=[
            {
                "number": number,
                "title": "Update renderer",
                "html_url": f"https://github.com/{repo}/pull/{number}",
                "state": "open",
                "draft": False,
                "head": {"label": f"{owner}:feature"},
                "base": {"ref": base},
            }
            for repo, number, owner, base in [
                ("contributor/fork", 7, "contributor", "main"),
                ("owner/repo", 9, "owner", "main"),
                ("owner/repo", 8, "contributor", "release"),
                ("owner/repo", 7, "contributor", "main"),
            ]
        ],
        graphql_payload=status,
    )


@then(
    "the header shows my fork's pull request in the upstream repository with passing CI and approval"
)
def _header_shows_upstream_pr(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "PR #7 OPEN ✓✓ Update renderer https://github.com/owner/repo/pull/7" in screen, screen


@then("the diff viewer fills the pane while I review")
def _review_fullscreen(scenario_state):
    assert scenario_state["fullscreen_while_reviewing"] is True


@then("I return promptly to my shell in its original tiled layout without waiting for GitHub")
def _restore_tiled_layout(scenario_state):
    assert scenario_state["tiled_layout_restored"] is True


def _header_repo_with_origin(scenario_state, tmp_path, monkeypatch, branch="feature"):
    """Create a repo whose branch has a renderer change, an origin remote, and origin/HEAD."""
    repo = _create_git_repo(tmp_path)
    monkeypatch.chdir(repo)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        check=True,
        capture_output=True,
    )
    main_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", main_sha], check=True)
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        check=True,
    )
    subprocess.run(["git", "switch", "-qc", branch], check=True)
    renderer = repo / "renderer.txt"
    renderer.write_text("new renderer\n")
    subprocess.run(["git", "add", renderer.name], check=True)
    subprocess.run(["git", "commit", "-qm", "New renderer"], check=True)
    scenario_state["head_sha"] = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    return repo, main_sha


def _fake_gh(monkeypatch, pulls=(), pr_error=None, graphql_payload=None, graphql_error=None):
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if command == [
            "gh",
            "pr",
            "view",
            "feature",
            "--repo",
            "owner/repo",
            "--json",
            "number,title,url,state,isDraft",
        ]:
            for pr in pulls:
                if pr["head"]["label"] == "owner:feature" and pr["state"] == "closed":
                    payload = {
                        "number": pr["number"],
                        "title": pr["title"],
                        "url": pr["html_url"],
                        "state": "MERGED",
                        "isDraft": pr["draft"],
                    }
                    return subprocess.CompletedProcess(
                        command, 0, stdout=json.dumps(payload), stderr=""
                    )
        if command[:4] == ["gh", "api", "-X", "GET"] and command[4].endswith("/pulls"):
            repo = command[4].removeprefix("repos/").removesuffix("/pulls")
            if pr_error is not None:
                raise subprocess.CalledProcessError(1, command, stderr=pr_error)
            fields = dict(arg.split("=", 1) for arg in command[5:] if "=" in arg)
            matches = [
                pr
                for pr in pulls
                if pr["html_url"].startswith(f"https://github.com/{repo}/pull/")
                and fields.get("state", pr["state"]) == pr["state"]
                and fields.get("head", pr["head"]["label"]) == pr["head"]["label"]
                and ("base" not in fields or fields["base"] == pr["base"]["ref"])
            ][: int(fields.get("per_page", 30))]
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(matches), stderr="")
        if command[:3] == ["gh", "api", "graphql"]:
            if graphql_error is not None:
                raise subprocess.CalledProcessError(1, command, stderr=graphql_error)
            if graphql_payload is not None:
                payload = graphql_payload(command) if callable(graphql_payload) else graphql_payload
                return subprocess.CompletedProcess(
                    command, 0, stdout=json.dumps(payload), stderr=""
                )
        if command[0] == "gh":
            pytest.fail(f"Unexpected gh lookup: {command!r}")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


@given(
    "my checkout is on a feature branch with an upstream and an open draft pull request "
    "that is passing CI and approved, and Workdash installed my only GitHub CLI"
)
def _branch_with_upstream_and_pr(scenario_state, tmp_path, monkeypatch):
    _, main_sha = _header_repo_with_origin(scenario_state, tmp_path, monkeypatch)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/feature", main_sha], check=True)
    subprocess.run(["git", "branch", "--set-upstream-to=origin/feature", "feature"], check=True)
    pulls = [
        {
            "number": 7,
            "title": "Update renderer",
            "html_url": "https://github.com/owner/repo/pull/7",
            "state": "open",
            "draft": True,
        }
    ]
    graphql = {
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
    local_bin = tmp_path / "workdash-bin"
    local_bin.mkdir()
    gh = local_bin / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  'api -X GET repos/owner/repo/pulls '*' --hostname github.com') printf %s {shlex.quote(json.dumps(pulls))} ;;\n"
        f"  'api graphql --hostname github.com '*) printf %s {shlex.quote(json.dumps(graphql))} ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    gh.chmod(0o755)
    system_bin = tmp_path / "system-bin"
    system_bin.mkdir()
    (system_bin / "git").symlink_to(shutil.which("git"))
    monkeypatch.setattr(launcher, "_WORKDASH_LOCAL_BIN", local_bin)
    monkeypatch.setenv("PATH", str(system_bin))


@given(parsers.parse("my checkout uses `{origin}` as its origin"))
def _set_checkout_origin(origin):
    subprocess.run(["git", "remote", "set-url", "origin", origin], check=True)


@given(
    "my renamed local branch still tracks the branch with my open pull request on GitHub "
    "and has no local changes"
)
def _renamed_branch(scenario_state, tmp_path, monkeypatch):
    _branch_tracking_open_pr(scenario_state, tmp_path, monkeypatch)
    subprocess.run(["git", "branch", "-m", "local-review"], check=True)


@given(
    "I started a follow-up branch that tracks a branch with an open pull request passing CI "
    "and edited the README"
)
def _follow_up_branch(scenario_state, tmp_path, monkeypatch):
    _branch_tracking_open_pr(scenario_state, tmp_path, monkeypatch)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/review/274", "HEAD"], check=True)
    subprocess.run(
        ["git", "switch", "-qc", "follow-up", "--track", "origin/review/274"], check=True
    )
    Path("README.md").write_text("# Follow-up documentation\n")


@given("my feature branch tracks origin/main and has its own open pull request on GitHub")
def _feature_branch_tracking_main(scenario_state, tmp_path, monkeypatch):
    _branch_tracking_open_pr(scenario_state, tmp_path, monkeypatch, upstream="main")


@given("my branch has an open pull request that requires review but has no open review requests")
def _branch_requiring_review(scenario_state, tmp_path, monkeypatch):
    _branch_tracking_open_pr(
        scenario_state, tmp_path, monkeypatch, review_decision="REVIEW_REQUIRED"
    )


@given("I am reviewing a branch diff with an open pull request")
def _branch_tracking_open_pr(
    scenario_state, tmp_path, monkeypatch, *, upstream="review/274", review_decision=None
):
    repo, main_sha = _header_repo_with_origin(scenario_state, tmp_path, monkeypatch, "review/274")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/review/274", main_sha], check=True)
    subprocess.run(["git", "branch", f"--set-upstream-to=origin/{upstream}"], check=True)
    scenario_state["renderer"] = repo / "renderer.txt"
    _fake_gh(
        monkeypatch,
        pulls=[
            {
                "number": 9,
                "title": "Promote main to release",
                "html_url": "https://github.com/owner/repo/pull/9",
                "state": "open",
                "draft": False,
                "head": {"label": "owner:main"},
                "base": {"ref": "release"},
            },
            {
                "number": 7,
                "title": "Update renderer",
                "html_url": "https://github.com/owner/repo/pull/7",
                "state": "open",
                "draft": False,
                "head": {"label": "owner:review/274", "sha": scenario_state["head_sha"]},
                "base": {"ref": "main"},
            },
        ],
        graphql_payload={
            "data": {
                "repository": {
                    "pullRequest": {
                        "commits": {
                            "nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]
                        },
                        "reviewDecision": review_decision,
                        "reviewRequests": {"totalCount": 0},
                        "closingIssuesReferences": {"nodes": []},
                    }
                }
            }
        },
    )


@when('I commit another change in a second shell and press "r" while GitHub is slow')
def _refresh_after_commit(scenario_state, monkeypatch, fake_branch_gh):
    lookup_started = asyncio.Event()

    async def slow_lookup(self, repo, branch, *, base_branch, head_owner):
        lookup_started.set()
        await asyncio.Future()

    async def refresh(pilot):
        await _wait_for_diff_screen(
            pilot, lambda screen: "new renderer" in screen and "PR #7 OPEN" in screen
        )
        scenario_state["renderer"].write_text("refreshed renderer\n")
        subprocess.run(["git", "commit", "-qam", "Refreshed renderer"], check=True)
        scenario_state["head_sha"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        )
        with monkeypatch.context() as refresh_only:
            refresh_only.setattr(GitHubClient, "open_branch_pull_request", slow_lookup)
            await pilot.press("r")
            await asyncio.wait_for(lookup_started.wait(), timeout=3)
            scenario_state["refresh_screen"] = await _wait_for_diff_screen(
                pilot, lambda screen: "refreshed renderer" in screen and "PR: loading" in screen
            )

    scenario_state["refresh_with_slow_github"] = refresh
    _run_branchdiff(scenario_state, monkeypatch, fake_branch_gh)


@then("the header shows my local branch name and the pull request for its upstream branch")
def _header_shows_renamed_branch_and_pr(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "branch: local-review" in screen
    assert "origin/review/274 (+1/-0)" in screen
    assert "PR #7 OPEN" in screen


@then(
    "the header shows the feature branch's pull request and the tracking counts against origin/main"
)
def _header_shows_feature_pr_and_main_counts(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "branch: review/274  origin/main (+1/-0)" in screen, screen
    assert "PR #7 OPEN" in screen, screen


@then("the header shows the pending review indicator")
def _header_shows_pending_review(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "PR #7 OPEN ✓? Update renderer" in screen, screen


@then("the viewer shows the new diff, HEAD and tracking counts while the pull request is loading")
def _refresh_shows_new_diff_and_local_facts(scenario_state):
    screen = scenario_state["refresh_screen"]
    assert "refreshed renderer" in screen
    assert f"origin/review/274 (+2/-0)  HEAD: {scenario_state['head_sha'][:12]}" in screen
    assert "PR: loading" in screen
    assert "PR #7" not in screen


@given("my checkout is on a branch with no upstream whose only pull request was merged")
def _branch_with_merged_pr(scenario_state, tmp_path, monkeypatch):
    _header_repo_with_origin(scenario_state, tmp_path, monkeypatch)
    scenario_state["pulls"] = [
        {
            "number": 7,
            "title": "Update renderer",
            "html_url": "https://github.com/owner/repo/pull/7",
            "state": "closed",
            "draft": False,
            "head": {"label": "owner:feature"},
            "base": {"ref": "main"},
        }
    ]


@given("other forks have open pull requests from branches with the same name")
def _fork_with_same_branch(scenario_state, monkeypatch):
    _fake_gh(
        monkeypatch,
        pulls=[
            *scenario_state["pulls"],
            {
                "number": 9,
                "title": "Fork renderer",
                "html_url": "https://github.com/owner/repo/pull/9",
                "state": "open",
                "draft": False,
                "head": {"label": "contributor:feature"},
                "base": {"ref": "main"},
            },
        ],
        graphql_payload={"data": {"repository": {"pullRequest": {}}}},
    )


@given("my checkout is on a branch whose GitHub pull request lookup fails")
def _branch_with_failing_github(scenario_state, tmp_path, monkeypatch):
    _header_repo_with_origin(scenario_state, tmp_path, monkeypatch)
    _fake_gh(monkeypatch, pr_error="authentication required")


@given("my checkout is on a branch whose origin is hosted outside github.com")
def _branch_with_non_github_origin(scenario_state, tmp_path, monkeypatch):
    _header_repo_with_origin(scenario_state, tmp_path, monkeypatch)
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://gitlab.example/owner/repo.git"], check=True
    )
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        assert command[0] != "gh", f"Unexpected GitHub lookup: {command!r}"
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


@given("my checkout is detached from any branch")
def _detached_checkout(scenario_state, tmp_path, monkeypatch):
    _header_repo_with_origin(scenario_state, tmp_path, monkeypatch)
    subprocess.run(["git", "checkout", "-q", "--detach", "HEAD"], check=True)
    _fake_gh(monkeypatch, pr_error='no pull requests found for branch "HEAD"')


@given("my checkout is on a branch with an open pull request whose CI status lookup fails")
def _branch_with_failing_ci_lookup(scenario_state, tmp_path, monkeypatch):
    _header_repo_with_origin(scenario_state, tmp_path, monkeypatch)
    scenario_state["pr_title"] = "Update renderer for the review pane"
    _fake_gh(
        monkeypatch,
        pulls=[
            {
                "number": 7,
                "title": scenario_state["pr_title"],
                "html_url": "https://github.com/owner/repo/pull/7",
                "state": "open",
                "draft": False,
                "head": {"label": "owner:feature"},
                "base": {"ref": "main"},
            },
        ],
        graphql_error="boom ci",
    )


@then(
    "the header above the diff shows my branch, the upstream with ahead and behind counts, "
    "and the head SHA"
)
def _header_shows_branch_upstream_and_sha(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "branch: feature" in screen
    assert "origin/feature (+1/-0)" in screen
    assert scenario_state["head_sha"][:12] in screen
    assert screen.index("branch: feature") < screen.index("renderer.txt")


@then("the header shows the pull request number, title, draft flag, CI and review status, and URL")
def _header_shows_pull_request(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "PR #7 [DRAFT] OPEN" in screen
    assert "✓✓" in screen
    assert "Update renderer" in screen
    assert "https://github.com/owner/repo/pull/7" in screen


@then("the header above the diff shows my branch, the base branch, and the head SHA")
def _header_shows_branch_base_and_sha(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "branch: feature" in screen
    assert "origin/main" in screen
    assert scenario_state["head_sha"][:12] in screen
    assert screen.index("branch: feature") < screen.index("renderer.txt")


@then("the header reports that there is no pull request")
def _header_reports_no_pull_request(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "PR: none" in screen, screen


@then("the header above the diff shows my branch and the head SHA")
def _header_shows_branch_and_sha(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "branch: feature" in screen
    assert scenario_state["head_sha"][:12] in screen
    assert screen.index("branch: feature") < screen.index("renderer.txt")


@then("the header reports the pull request as unknown")
def _header_reports_unknown_pull_request(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "PR: unknown" in screen
    assert "authentication required" in screen


@then("the header above the diff shows the pull request number, title, state, and URL")
def _header_shows_pull_request_facts(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "PR #7 OPEN" in screen, screen
    assert scenario_state["pr_title"] in screen, screen
    assert "https://github.com/owner/repo/pull/7" in screen, screen


@then('the header shows "CI: unknown"')
def _header_shows_unknown_ci_status(scenario_state):
    assert "CI: unknown" in scenario_state["opening_screen"].splitlines()[1]


@then("the header above the diff shows a detached HEAD and the head SHA")
def _header_shows_detached_head(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "branch: detached HEAD" in screen
    assert scenario_state["head_sha"][:12] in screen
    assert screen.index("branch: detached HEAD") < screen.index("renderer.txt")


@then("the header reports the pull request as unknown instead of none")
def _header_reports_unknown_pr_instead_of_none(scenario_state):
    screen = scenario_state["opening_screen"]
    assert "PR: unknown" in screen
    assert "PR: none" not in screen


@given("the diff viewer is open on the first of two changed files")
def _two_changed_files(scenario_state):
    scenario_state["diffs"] = {
        "a.txt": ("old renderer\n", "new renderer\n"),
        "b.txt": ("old theme\n", "new theme\n"),
    }


@given("the diff viewer is open on a changed line whose end is off screen")
def _wide_changed_line(scenario_state):
    scenario_state["diffs"] = {"wide.txt": ("short\n", "BEGIN" + "." * 18 + "END\n")}


@when("I press k, press j, and then click the second file")
def _navigate_diff_files(scenario_state, monkeypatch, tmp_path):
    async def navigate(app, pilot):
        opening = _screen_text(app)
        assert "new renderer" in opening
        scenario_state["navigation_footer"] = opening.splitlines()[-1]
        await pilot.press("k")
        second = _screen_text(app)
        await pilot.press("j")
        first = _screen_text(app)
        await pilot.click("#file-list", offset=(2, 2))
        scenario_state["navigation_screens"] = (second, first, _screen_text(app))

    _review_diff(scenario_state["diffs"], monkeypatch, tmp_path, (130, 20), navigate)


@when("I press Right to read farther along the line and Left to return")
def _scroll_wide_diff(scenario_state, monkeypatch, tmp_path):
    async def scroll(app, pilot):
        opening = _screen_text(app)
        await pilot.press(*(["right"] * 12))
        right = _screen_text(app)
        await pilot.press(*(["left"] * 12))
        scenario_state["scroll_screens"] = (opening, right, _screen_text(app))

    _review_diff(scenario_state["diffs"], monkeypatch, tmp_path, (50, 20), scroll)


@then(
    "I see the second file's changes, the first file's changes, and the second file's changes again"
)
def _see_each_file_diff(scenario_state):
    for screen, current, other in zip(
        scenario_state["navigation_screens"],
        ("new theme", "new renderer", "new theme"),
        ("new renderer", "new theme", "new renderer"),
        strict=True,
    ):
        assert current in screen and other not in screen


@then(
    "the footer shows Scroll, then j/k Prev/Next file, then Copy, then i/e/d Insert/Edit/Delete line"
)
def _see_file_navigation_hint(scenario_state):
    footer = scenario_state["navigation_footer"]
    assert re.search(
        r"↑↓←→\s*/space Scroll diff\s+j/k Prev/Next file\s+\^c Copy selected text"
        r"\s+i/e/d Insert/Edit/Delete line\s+r Refresh\s+q Close",
        footer,
    ), footer


@then("I see the end of the changed line before returning to its beginning")
def _see_wide_line_end(scenario_state):
    opening, right, left = scenario_state["scroll_screens"]
    assert "BEGIN" in opening and "END" not in opening
    assert "END" in right and "BEGIN" not in right
    assert "BEGIN" in left and "END" not in left


@given("the diff viewer lists a changed text file and a binary file")
def _text_and_binary_files(scenario_state):
    scenario_state["diffs"] = {
        "a.txt": ("old renderer\n", "new renderer\n"),
        "blob.wasm": BinaryFileError("blob.wasm"),
    }


@when("I select the binary file")
def _select_binary_file(scenario_state, monkeypatch, tmp_path):
    async def select(app, pilot):
        await pilot.press("k")
        scenario_state["binary_screen"] = _screen_text(app)

    _review_diff(scenario_state["diffs"], monkeypatch, tmp_path, (130, 20), select)


@then("I see a message that the diff is not available for binary files")
def _see_binary_diff_message(scenario_state):
    assert "Diff not available for binary files" in scenario_state["binary_screen"]


def _review_diff(diffs, monkeypatch, tmp_path, size, interact):
    monkeypatch.setenv("COLORTERM", "truecolor")

    def get_file_diff(self, file, *_):
        content = diffs[file]
        if isinstance(content, Exception):
            raise content
        return content

    monkeypatch.setattr(branchdiff_module.GitHelper, "get_file_diff", get_file_diff)
    app = branchdiff_module.BranchDiffApp(list(diffs), tmp_path, "main")

    async def run():
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await interact(app, pilot)

    asyncio.run(run())


async def _wait_for_diff_screen(pilot, matches):
    screen = _screen_text(pilot.app)
    try:
        async with asyncio.timeout(3):
            while not matches(screen):
                await pilot.pause(0.01)
                screen = _screen_text(pilot.app)
    except TimeoutError:
        pytest.fail(f"Branch diff did not reach the expected screen:\n{screen}", pytrace=False)
    return screen


def _screen_text(app):
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


@given("a git repository with a known upstream branch")
def _git_repo_with_upstream(
    scenario_state: dict[str, Any],
    tmp_path: Path,
) -> None:
    """Create a git repo with upstream branch."""
    repo_path = _create_git_repo(tmp_path)

    # Create feature branch
    subprocess.run(
        ["git", "checkout", "-b", "feature"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "feature"],
        cwd=repo_path,
        check=False,
        capture_output=True,
    )  # May fail without remote, but that's ok

    subprocess.run(
        ["git", "checkout", "main"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )

    scenario_state["repo_path"] = repo_path


@given("the selected pull request updates the renderer on a release branch")
def _renderer_pull_request(scenario_state, tmp_path, monkeypatch, repo="owner/repo"):
    # Give the default branch a different renderer so comparing against it cannot pass.
    with monkeypatch.context() as checkout:
        _renderer_branch(scenario_state, tmp_path, checkout)
        _release_renderer(scenario_state)
        subprocess.run(["git", "commit", "-qam", "Update the renderer"], check=True)
        subprocess.run(["git", "branch", "-m", "release", "release/2026"], check=True)
        base = tmp_path / "base.git"
        subprocess.run(["git", "clone", "--bare", ".", str(base)], check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", f"https://github.com/{repo}.git"], check=True
        )
        subprocess.run(
            ["git", "config", f"url.{base}.insteadOf", f"https://github.com/{repo}.git"],
            check=True,
        )
        subprocess.run(["git", "fetch", "origin"], check=True)
    renderer = scenario_state["renderer"]
    worktree = renderer.parent.with_name(f"{repo.replace('/', '_')}_9")
    renderer.parent.rename(worktree)
    scenario_state["renderer"] = worktree / renderer.name
    scenario_state["diff_workdir"] = worktree.parent
    scenario_state["diff_item"] = make_work_item(
        item_type=WorkItemType.PR,
        kind=WorkItemKind.AUTHORED_PR,
        number=9,
        title="Update renderer",
        repo=repo,
        url=f"https://github.com/{repo}/pull/9",
    )


@given("the selected pull request number 9 updates the renderer from a fork")
def _fork_renderer_pull_request(scenario_state, tmp_path, monkeypatch):
    fork_and_parent_renderer(scenario_state, tmp_path, monkeypatch)
    scenario_state["fork_pr"] = True


@given(
    "the selected pull request proposes changes from a fork into its parent "
    "and its linked issue already has a checkout"
)
def _cross_repository_renderer_pull_request(scenario_state, tmp_path, monkeypatch):
    fork_and_parent_renderer(scenario_state, tmp_path, monkeypatch)
    scenario_state["diff_item"] = replace(scenario_state["diff_item"], closing_issue_numbers=(42,))
    subprocess.run(
        [
            "git",
            "worktree",
            "add",
            "-qb",
            "issue-42",
            str(tmp_path / "work" / "owner_repo_42"),
            "main",
        ],
        cwd=scenario_state["renderer"].parent,
        check=True,
    )


def fork_and_parent_renderer(scenario_state, tmp_path, monkeypatch):
    _renderer_pull_request(scenario_state, tmp_path, monkeypatch)
    scenario_state["head_owner"] = "contributor"
    parent = scenario_state["renderer"].parent
    fork = tmp_path / "fork.git"
    # The fork release must not share the parent release's merge base with the proposal.
    subprocess.run(["git", "switch", "-qC", "release/2026", "main"], cwd=parent, check=True)
    scenario_state["renderer"].write_text("wrong fork renderer\n")
    subprocess.run(["git", "commit", "-qam", "Change the fork release"], cwd=parent, check=True)
    subprocess.run(["git", "switch", "-q", "main"], cwd=parent, check=True)
    subprocess.run(["git", "clone", "--bare", str(parent), str(fork)], check=True)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for i, (owner, remote) in enumerate((("owner", tmp_path / "base.git"), ("contributor", fork))):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", f"url.{remote}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", f"https://github.com/{owner}/repo.git")
    scenario_state["diff_workdir"] = tmp_path / "work"


def install_pull_request_diff_github(scenario_state, monkeypatch):
    fork = scenario_state.get("fork_pr", False)
    item = scenario_state["diff_item"]
    owner, name = item.repo.split("/")
    scenario_state["selected_pr_title"] = item.title
    scenario_state["selected_pr_status"] = ("SUCCESS", "APPROVED")
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        comparison = command[:3] == ["gh", "api", "graphql"] and command[-2:] == [
            "--jq",
            ".data.repository.pullRequest",
        ]
        if command[:3] == ["gh", "pr", "view"] or comparison:
            if command[-1] == "number,title,url,state,isDraft":
                repo = command[command.index("--repo") + 1]
                lookup = command[3]
                prs = {(item.repo, "9"): (9, scenario_state["selected_pr_title"])}
                if fork:
                    prs["contributor/repo", "feature"] = (10, "Another renderer")
                number, title = prs.get((repo, lookup), (None, None))
                if title is None:
                    raise subprocess.CalledProcessError(1, command, stderr="no pull requests found")
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps(
                        {
                            "number": number,
                            "title": title,
                            "url": f"https://github.com/{repo}/pull/{number}",
                            "state": "OPEN",
                        }
                    ),
                    stderr="",
                )
            metadata = {
                "baseRefName": scenario_state.get("base_branch", "release/2026"),
                "baseRef": {"target": {"oid": base_oid}}
                if (base_oid := scenario_state.get("base_oid"))
                else None,
                "headRefName": "feature",
                "headRepository": {"name": name},
                "headRepositoryOwner": {"login": scenario_state.get("head_owner", owner)},
            }
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(
                    metadata
                    if comparison
                    else {field: metadata[field] for field in command[-1].split(",")}
                ),
            )
        if command[:3] == ["gh", "api", "graphql"]:
            query = command[-1]
            status = None
            if f'repository(owner: "{owner}", name: "{name}") {{ pullRequest(number: 9)' in query:
                status = scenario_state["selected_pr_status"]
            elif fork and (
                'repository(owner: "contributor", name: "repo") { pullRequest(number: 10)' in query
            ):
                status = ("PENDING", None)
            pull_request = None
            if status is not None:
                ci_state, review_decision = status
                pull_request = {
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": ci_state}}}]},
                    "reviewDecision": review_decision,
                    "reviewRequests": {"totalCount": 0},
                    "closingIssuesReferences": {"nodes": []},
                }
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps({"data": {"repository": {"pullRequest": pull_request}}}),
                stderr="",
            )
        if command[:3] == ["gh", "repo", "clone"]:
            assert command[3] == "contributor/repo"
            return real_run(
                ["git", "clone", f"https://github.com/{command[3]}.git", command[4]],
                *args,
                **kwargs,
            )
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


@when('I press "e" and choose the branchdiff entry from the edit menu')
def _open_pull_request_diff(scenario_state, monkeypatch, fake_branch_gh, request):
    install_pull_request_diff_github(scenario_state, monkeypatch)
    cwd, command = _launch_dashboard_diff(scenario_state, monkeypatch)
    render_opened_pull_request_diff(cwd, command, scenario_state, monkeypatch, request)


def _launch_dashboard_diff(scenario_state, monkeypatch):
    panes = []

    async def interactions(app, pilot):
        finished = asyncio.Event()
        loop = asyncio.get_running_loop()
        real_run = subprocess.run
        update_status = app.update_status

        def run(command, *args, **kwargs):
            if command[0] == "/test/zellij":
                assert command[1:3] == ["action", "new-pane"], command
                panes.append(pane_launch(command))
                mark_pane_started(command)
                loop.call_soon_threadsafe(finished.set)
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            return real_run(command, *args, **kwargs)

        def signal_failure(message):
            update_status(message)
            if message.startswith(("Failed to open diff:", "Worktree setup failed:")):
                finished.set()

        zellij.setattr(app, "update_status", signal_failure)
        zellij.setattr(subprocess, "run", run)
        await pilot.press("e")
        branchdiff_key = next(
            choice.key for choice in app._edit_choices if choice.name == "branchdiff"
        )
        await pilot.press(branchdiff_key)
        async with asyncio.timeout(3):
            await finished.wait()
        assert panes, app.query_one("#status-footer").render().plain

    workdir = scenario_state["diff_workdir"]
    config = replace(make_valid_config(), workdir=str(workdir))
    session = WorkdashSession(
        config=config,
        backend=WorkdashBackend(config=config, cache_root=workdir.parent / "cache"),
        work_items=[scenario_state["diff_item"]],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 0),
    )

    with monkeypatch.context() as zellij:
        zellij.setenv("ZELLIJ", "0")
        zellij.setattr(launcher, "_resolve_zellij_binary", lambda: "/test/zellij")
        run_app(
            work_items=session.work_items,
            session=session,
            worktree_callback=session.prepare_branch_diff,
            interactions=interactions,
        )
    [(options, command)] = panes
    return options[options.index("--cwd") + 1], command


def render_opened_pull_request_diff(cwd, command, scenario_state, monkeypatch, request):
    # Stand in for Zellij executing the captured command, not for the diff viewer.
    monkeypatch.chdir(cwd)
    monkeypatch.delenv("ZELLIJ_PANE_ID", raising=False)
    monkeypatch.setenv("COLORTERM", "truecolor")

    runner = asyncio.Runner()
    viewer = AsyncExitStack()
    request.addfinalizer(runner.close)
    request.addfinalizer(lambda: runner.run(viewer.aclose()))

    def capture_viewer(app):
        async def capture():
            pilot = await viewer.enter_async_context(app.run_test(size=(100, 20)))
            await _wait_for_diff_screen(pilot, lambda screen: "renderer.txt" in screen)
            scenario_state.update(runner=runner, pilot=pilot)
            scenario_state["pr_diff_screen"] = await _render_pull_request_diff(pilot)

        runner.run(capture())

    monkeypatch.setattr(branchdiff_module.BranchDiffApp, "run", capture_viewer)
    executable, *args = shlex.split(command[-1])
    assert executable == "workdash"
    assert workdash_main(args) == 0


@when(
    "GitHub reports a new title, failing CI, and changes requested for the selected pull request "
    'and I press "r" in the diff pane'
)
def _refresh_after_status_change(scenario_state):
    scenario_state["selected_pr_status"] = ("FAILURE", "CHANGES_REQUESTED")
    _refresh_pull_request_diff(scenario_state, "Refreshed title")


@when(
    'the release branch has incorporated the renderer changes locally and I press "r" in the diff pane'
)
def _refresh_after_base_update(scenario_state):
    subprocess.run(["git", "update-ref", "refs/remotes/origin/release/2026", "HEAD"], check=True)
    _refresh_pull_request_diff(scenario_state, scenario_state["selected_pr_title"])


@then("the renderer is no longer listed as changed and the header still shows pull request #9")
def _see_updated_base(scenario_state):
    screen = scenario_state["pr_diff_screen"]
    assert "renderer.txt" not in screen, screen
    assert "PR #9 OPEN" in screen, screen


@then(
    "the new diff pane shows the parent release renderer and the contributor's proposed renderer side by side"
)
def _see_cross_repository_diff(scenario_state):
    _see_pull_request_diff(scenario_state)
    assert "PR #9 OPEN" in scenario_state["pr_diff_screen"]
    assert "wrong fork renderer" not in scenario_state["pr_diff_screen"]


@when(
    "the parent release branch incorporates the renderer changes and I open another comparison with that branch"
)
def _open_updated_release_comparison(scenario_state, tmp_path, monkeypatch):
    subprocess.run(
        ["git", "update-ref", "refs/heads/release/2026", "refs/heads/feature"],
        cwd=tmp_path / "base.git",
        check=True,
    )
    _launch_dashboard_diff(scenario_state, monkeypatch)


@when("I open another comparison after the pull request is retargeted to the parent default branch")
def _open_default_comparison(scenario_state, monkeypatch, request):
    scenario_state["base_branch"] = "main"
    cwd, command = _launch_dashboard_diff(scenario_state, monkeypatch)
    default_pane = {}
    with monkeypatch.context() as pane:
        render_opened_pull_request_diff(cwd, command, default_pane, pane, request)
    scenario_state["default_diff_screen"] = default_pane["pr_diff_screen"]


@when(
    "the parent repository is unreachable and I reopen the comparison with its default branch from the dashboard"
)
def _reopen_default_comparison_offline(scenario_state, tmp_path, monkeypatch, request):
    with monkeypatch.context() as offline:
        offline.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path / 'offline-parent'}.insteadOf")
        _open_default_comparison(scenario_state, offline, request)


@then("that pane shows the default renderer and the contributor's proposed renderer side by side")
def _see_default_comparison(scenario_state):
    screen = scenario_state["default_diff_screen"]
    assert any("old renderer" in row and "new renderer" in row for row in screen.splitlines()), (
        screen
    )


@when('I press "r" in the original diff pane')
def _refresh_original_diff(scenario_state):
    _refresh_pull_request_diff(scenario_state, scenario_state["selected_pr_title"])


@when('GitHub can no longer find the selected pull request and I press "r" in the diff pane')
def _refresh_after_lookup_failure(scenario_state):
    _refresh_pull_request_diff(scenario_state, None)


def _refresh_pull_request_diff(scenario_state, title):
    scenario_state["selected_pr_title"] = title
    pilot = scenario_state["pilot"]

    async def refresh():
        await pilot.press("r")
        return await _render_pull_request_diff(pilot)

    scenario_state["pr_diff_screen"] = scenario_state["runner"].run(refresh())


async def _render_pull_request_diff(pilot):
    if worker := pilot.app.screen._context_worker:
        await worker.wait()
    await pilot.pause()
    return _screen_text(pilot.app)


@then("the new diff pane shows the release renderer and the proposed renderer side by side")
def _see_pull_request_diff(scenario_state):
    screen = scenario_state["pr_diff_screen"]
    assert "renderer.txt" in screen
    assert any(
        "release renderer" in row and "new renderer" in row for row in screen.splitlines()
    ), screen
    assert "old renderer" not in screen


@then("the header shows passing CI and approval for pull request #9 from the base repository")
def _see_fork_pull_request(scenario_state):
    screen = scenario_state["pr_diff_screen"]
    assert "PR #9 OPEN ✓✓ Update renderer https://github.com/owner/repo/pull/9" in screen, screen


@then(
    "the header shows the new title, failing CI, and changes requested "
    "for pull request #9 from the base repository"
)
def _see_refreshed_fork_pull_request(scenario_state):
    screen = scenario_state["pr_diff_screen"]
    assert "PR #9 OPEN ✗✗ Refreshed title https://github.com/owner/repo/pull/9" in screen, screen


@then(
    "the header reports that the selected pull request is unavailable "
    "instead of showing the fork's pull request"
)
def _see_unavailable_fork_pull_request(scenario_state):
    screen = scenario_state["pr_diff_screen"]
    assert "PR: unknown (" in screen, screen
    assert "no pull requests found" in screen
    assert "PR #10" not in screen


# -- Fixtures ---------------------------------------------------------------


@pytest.fixture
def scenario_state() -> dict[str, Any]:
    """Generic bucket for per-scenario state across step functions."""
    return {}


# -- Git repository helpers -------------------------------------------------


def _create_git_repo(tmp_path: Path, initial_commit: bool = True) -> Path:
    """Create a git repository at the given path."""
    repo_path = tmp_path / "test_repo"
    repo_path.mkdir(parents=True, exist_ok=True)

    # Set up minimal repository for diff testing
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )

    if initial_commit:
        # Establish initial commit as baseline for comparison
        (repo_path / "README.md").write_text("# Initial content\n")
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Initial commit"],
            cwd=repo_path,
            check=True,
            capture_output=True,
        )

    return repo_path


@given("origin is the base repository and my branch tracks the fork")
def _origin_base_fork_tracking():
    subprocess.run(["git", "remote", "rename", "origin", "fork"], check=True)
    subprocess.run(["git", "remote", "rename", "upstream", "origin"], check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/fork/feature", "HEAD"], check=True)
    subprocess.run(["git", "branch", "--set-upstream-to=fork/feature"], check=True)


@given("my branch has an open pull request targeting release instead of main")
def _release_only_pr(scenario_state, tmp_path, monkeypatch):
    _header_repo_with_origin(scenario_state, tmp_path, monkeypatch)
    _fake_gh(
        monkeypatch,
        pulls=[
            {
                "number": 7,
                "title": "Release",
                "html_url": "https://github.com/owner/repo/pull/7",
                "state": "open",
                "draft": False,
                "head": {"label": "owner:feature"},
                "base": {"ref": "release"},
            }
        ],
        graphql_payload={
            "data": {
                "repository": {
                    "pullRequest": {
                        "commits": {
                            "nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]
                        },
                        "reviewRequests": {"totalCount": 0},
                        "closingIssuesReferences": {"nodes": []},
                    }
                }
            }
        },
    )


@given("the diff viewer is open on a changed file")
def _note_diff(scenario_state, tmp_path):
    repo = _create_git_repo(tmp_path)
    path = repo / "README.md"
    path.write_text("first\n  changed\n  kept\nlast\n")
    scenario_state.update(note_repo=repo, note_file=path)


@given("the diff viewer is open on a changed file with an indented line farther down")
def _long_indented_diff(scenario_state, tmp_path):
    _note_diff(scenario_state, tmp_path)
    lines = ["start of file\n", *(f"  changed {i}\n" for i in range(1, 80))]
    scenario_state["note_lines"] = lines
    scenario_state["note_file"].write_text("".join(lines))


@when(parsers.re(r"I press Space then Down to select the indented line and press (?P<key>[ie])"))
def _open_note_editor(scenario_state, request, key):
    runner = asyncio.Runner()
    viewer = AsyncExitStack()
    request.addfinalizer(runner.close)
    request.addfinalizer(lambda: runner.run(viewer.aclose()))

    async def open_editor():
        app = branchdiff_module.BranchDiffApp(["README.md"], scenario_state["note_repo"], "main")
        pilot = await viewer.enter_async_context(app.run_test(size=(100, 25)))
        await pilot.press("space", "down")
        screen = _screen_text(app)
        assert "start of file" not in screen
        row, line = _selected_diff_row(screen)
        await pilot.press(key)
        return pilot, row, line

    pilot, row, line = runner.run(open_editor())
    scenario_state.update(note_runner=runner, note_pilot=pilot, target_row=row, target_line=line)


@then("the editor opens blank with the cursor at the start of the first line")
def _blank_note_editor(scenario_state):
    editor = scenario_state["note_pilot"].app.screen.query_one("#insert-editor", TextArea)
    assert editor.text == ""
    assert editor.cursor_location == (0, 0)


@when("I type a first line, press Shift+Enter, indent a second line, and press Enter")
def _write_note(scenario_state, monkeypatch):
    async def write():
        pilot = scenario_state["note_pilot"]
        await pilot.press(*"first note", "shift+enter", "space", "space", *"second")
        return await _first_edited_frame(pilot, scenario_state["note_lines"], monkeypatch, "enter")

    scenario_state["note_screen"] = scenario_state["note_runner"].run(write())


@when("I press i, start writing, and press Escape")
def _cancel_note(scenario_state):
    async def run():
        app = branchdiff_module.BranchDiffApp(["README.md"], scenario_state["note_repo"], "main")
        async with app.run_test(size=(100, 25)) as pilot:
            await pilot.press("i")
            assert app.screen.query_one("#insert-editor", TextArea)
            await pilot.press("x")
            assert app.screen.query_one("#insert-editor", TextArea).text == "x"
            await pilot.press("escape")
            assert not app.screen.query("#insert-editor")

    asyncio.run(run())


@then(
    "both lines are inserted above the target with its indentation and the second line's extra indentation is preserved"
)
def _note_inserted(scenario_state):
    lines = scenario_state["note_lines"].copy()
    target = scenario_state["target_line"] - 1
    lines[target:target] = ["  first note\n", "    second\n"]
    assert scenario_state["note_file"].read_text() == "".join(lines)


@then(
    "the first inserted line is selected at the target's previous screen row without a jump to the top"
)
def _first_note_selected(scenario_state):
    screen = scenario_state["note_screen"]
    assert "start of file" not in screen, screen
    assert _selected_diff_row(screen) == (
        scenario_state["target_row"],
        scenario_state["target_line"],
    )
    assert "first note" in screen.splitlines()[scenario_state["target_row"]]


@then("the editor opens with the selected line's text flush left")
def _prefilled_editor(scenario_state):
    editor = scenario_state["note_pilot"].app.screen.query_one("#insert-editor", TextArea)
    assert editor.text == f"changed {scenario_state['target_line'] - 1}"


@when("I append to the text, press Shift+Enter, type a second line, and press Enter")
def _replace_note_line(scenario_state, monkeypatch):
    async def write():
        pilot = scenario_state["note_pilot"]
        await pilot.press("end", *" updated", "shift+enter", *"second")
        return await _first_edited_frame(pilot, scenario_state["note_lines"], monkeypatch, "enter")

    scenario_state["note_screen"] = scenario_state["note_runner"].run(write())


@then("the new text replaces the selected line and inherits its indentation")
def _line_replaced(scenario_state):
    lines = scenario_state["note_lines"].copy()
    target = scenario_state["target_line"] - 1
    lines[target : target + 1] = [f"  changed {target} updated\n", "  second\n"]
    assert scenario_state["note_file"].read_text() == "".join(lines)


@then(
    "the first replacement line is selected at the target's previous screen row without a jump to the top"
)
def _replacement_selected(scenario_state):
    screen = scenario_state["note_screen"]
    row = scenario_state["target_row"]
    assert "start of file" not in screen, screen
    assert _selected_diff_row(screen) == (row, scenario_state["target_line"])
    assert "updated" in screen.splitlines()[row]


@when("I change the text and press Escape")
def _cancel_line_edit(scenario_state):
    pilot = scenario_state["note_pilot"]
    assert pilot.app.screen.query_one("#insert-editor", TextArea)
    scenario_state["note_runner"].run(pilot.press("x", "escape"))


@then("the editor closes and the selected line remains unchanged")
def _line_edit_cancelled(scenario_state):
    assert not scenario_state["note_pilot"].app.screen.query("#insert-editor")
    assert scenario_state["note_file"].read_text() == "".join(scenario_state["note_lines"])


@when("I clear the text and press Enter")
def _blank_line(scenario_state):
    scenario_state["note_runner"].run(
        scenario_state["note_pilot"].press("f7", "backspace", "enter")
    )


@then("the selected line is blank and the following line has not moved")
def _line_blanked(scenario_state):
    lines = scenario_state["note_lines"].copy()
    lines[scenario_state["target_line"] - 1] = "\n"
    assert scenario_state["note_file"].read_text() == "".join(lines)


@when("I press Space then Down to select the indented line and press d")
def _delete_note_line(scenario_state, monkeypatch):
    async def run():
        app = branchdiff_module.BranchDiffApp(["README.md"], scenario_state["note_repo"], "main")
        async with app.run_test(size=(100, 25)) as pilot:
            await pilot.press("space", "down")
            screen = _screen_text(app)
            assert "start of file" not in screen
            row, line = _selected_diff_row(screen)
            scenario_state.update(target_row=row, target_line=line)
            scenario_state["note_screen"] = await _first_edited_frame(
                pilot, scenario_state["note_lines"], monkeypatch, "d"
            )

    asyncio.run(run())


@then(
    "that line is removed from the file and its successor is selected at the same screen row without a jump to the top"
)
def _note_line_deleted(scenario_state):
    lines = scenario_state["note_lines"].copy()
    row, line = scenario_state["target_row"], scenario_state["target_line"]
    del lines[line - 1]
    assert scenario_state["note_file"].read_text() == "".join(lines)
    screen = scenario_state["note_screen"]
    assert "start of file" not in screen, screen
    assert _selected_diff_row(screen) == (row, line)
    assert lines[line - 1].strip() in screen.splitlines()[row]


async def _first_edited_frame(pilot, original_lines, monkeypatch, key):
    app = pilot.app
    original = "".join(original_lines)
    display = app._display
    frame = None

    def capture_paint(screen, update):
        nonlocal frame
        if frame is None and update is not None and not app._batch_count:
            diff = next(iter(screen.query(branchdiff_module.WorkdashDiffView)), None)
            if diff is not None and diff in screen._compositor and diff.code_modified != original:
                frame = _screen_text(app)
        display(screen, update)

    with monkeypatch.context() as patch:
        patch.setattr(app, "_display", capture_paint)
        await pilot.press(key)
    assert frame is not None, "The edited diff was not painted"
    return frame


@then("the editor closes and the file remains unchanged")
def _note_cancelled(scenario_state):
    assert scenario_state["note_file"].read_text() == "first\n  changed\n  kept\nlast\n"


@given("the diff viewer is open on a file with many changed lines")
def _long_diff(scenario_state, tmp_path):
    _note_diff(scenario_state, tmp_path)
    scenario_state["note_file"].write_text("".join(f"changed {i}\n" for i in range(80)))


@when("I press Space from the grouped Scroll hint")
def _page_down(scenario_state, request):
    runner = asyncio.Runner()
    viewer = AsyncExitStack()
    request.addfinalizer(runner.close)
    request.addfinalizer(lambda: runner.run(viewer.aclose()))

    async def page():
        app = branchdiff_module.BranchDiffApp(["README.md"], scenario_state["note_repo"], "main")
        pilot = await viewer.enter_async_context(app.run_test(size=(100, 25)))
        await pilot.press("down", "down", "down")
        before = _screen_text(app)
        await pilot.press("space")
        return pilot, before, _screen_text(app)

    pilot, before, after = runner.run(page())
    scenario_state.update(
        note_runner=runner, note_pilot=pilot, before_page=before, after_page=after
    )


@then("the diff shows later changes with a working-tree line selected near the previous screen row")
def _see_paged_selection(scenario_state):
    before, after = scenario_state["before_page"], scenario_state["after_page"]
    old_row, old_line = _selected_diff_row(before)
    row, line = _selected_diff_row(after)
    assert line > old_line + 10
    assert abs(row - old_row) <= 1
    footer = after.splitlines()[-1]
    assert re.search(r"↑↓←→\s*/space Scroll", footer), footer
    scenario_state["paged_line"] = line


@when("I press Down and then d")
def _delete_paged_line(scenario_state):
    scenario_state["note_runner"].run(scenario_state["note_pilot"].press("down", "d"))


@then("the next working-tree line on that page is removed from the file")
def _see_paged_line_deleted(scenario_state):
    deleted = scenario_state["paged_line"]
    assert scenario_state["note_file"].read_text().splitlines() == [
        f"changed {i}" for i in range(80) if i != deleted
    ]


def _selected_diff_row(screen):
    for row, text in enumerate(screen.splitlines()):
        if match := re.search(r"▶\s*(\d+)", text):
            return row, int(match[1])
    pytest.fail(f"No selected line on screen:\n{screen}", pytrace=False)
