"""Tests for workdash.repo_worktree — worktree management for work items."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from select import select
from threading import Event
from unittest.mock import MagicMock

import pytest

from workdash.control.httpserver.app import make_control_app
from workdash.editors import EditorConfig
from workdash.git import GitHelper
from workdash.github_client import GitHubClient, todo_target_from_body
from workdash.models import WorkItem, WorkItemKind, WorkItemType, display_repo
from workdash.repo_worktree import (
    CheckoutCloneInProgress,
    ensure_project_checkout,
    ensure_worktree,
    existing_worktree_for_branch,
    existing_worktree_path,
    main_repo_path,
    select_pull_request_checkout,
    worktree_path,
)

_SAME_REPO_HEAD_INFO = json.dumps(
    {
        "headRefName": "feature-branch",
        "headRepository": {"name": "repo"},
        "headRepositoryOwner": {"login": "owner"},
    }
)

_FORK_HEAD_INFO = json.dumps(
    {
        "headRefName": "feature-branch",
        "headRepository": {"name": "repo"},
        "headRepositoryOwner": {"login": "contributor"},
    }
)


def make_pr(number: int = 42, repo: str = "owner/repo") -> WorkItem:
    return WorkItem(
        kind=WorkItemKind.AUTHORED_PR,
        item_type=WorkItemType.PR,
        repo=repo,
        number=number,
        title="Test PR",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
        url=f"https://github.com/{repo}/pull/{number}",
    )


def make_issue(number: int = 42, repo: str = "owner/repo") -> WorkItem:
    return WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo=repo,
        number=number,
        title="Test Issue",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
        url=f"https://github.com/{repo}/issues/{number}",
    )


def make_linked_pr(
    number: int = 42149,
    issue_number: int = 41830,
    *,
    kind: WorkItemKind = WorkItemKind.AUTHORED_PR,
    repo: str = "owner/repo",
) -> WorkItem:
    item = make_pr(number, repo)
    item.kind = kind
    item.closing_issue_numbers = (issue_number,)
    return item


def make_targeted_todo(number: int = 110, target: str = "owner/repo") -> WorkItem:
    return WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="testuser/todos",
        number=number,
        title="Test todo",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
        url=f"https://github.com/testuser/todos/issues/{number}",
        todo_target=target,
    )


def _git_show_toplevel(cmd: list[str], cwd: Path | str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, 0, stdout=f"{Path(cwd).resolve()}\n", stderr="")


# --- Pure path tests (no mocking) ---


@pytest.mark.parametrize(
    "repo, name",
    [
        ("owner/repo", "owner_repo"),
        ("Acme/2025", "Acme_2025"),
        ("Acme/Project_042", "Acme_Project_042"),
        ("https://github.com/Acme/Project.git", "acme_project"),
    ],
)
def test_main_repo_path_uses_owner_underscore_repo(repo: str, name: str) -> None:
    assert main_repo_path("~/wrk", repo) == Path("~/wrk").expanduser() / name


@pytest.mark.parametrize("repo", ["badformat", "http://forge.example/owner/repo"])
def test_main_repo_path_rejects_invalid_repo(repo: str) -> None:
    with pytest.raises(ValueError, match="Invalid repo format"):
        main_repo_path("~/wrk", repo)


def test_worktree_path_appends_number() -> None:
    result = worktree_path("~/wrk", "owner/repo", 42)
    assert result == Path("~/wrk").expanduser() / "owner_repo_42"


# --- ensure_worktree tests (mock subprocess.run) ---


@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "closes-issue"])
def test_ensure_worktree_clones_fetches_and_creates_for_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    """Main repo missing, worktree missing, same-repo PR: gh pr view, clone, fetch, worktree add."""
    calls: list[list[str]] = []
    expected = tmp_path / ("owner_repo_41830" if linked else "owner_repo_42")

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd[0] == "gh" and cmd[1] == "pr" and cmd[2] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=_SAME_REPO_HEAD_INFO, stderr="")
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            (tmp_path / "owner_repo").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            Path(cmd[cmd.index("-b") + 2]).mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "list":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_linked_pr() if linked else make_pr())

    assert result == str(expected)
    assert calls[0][:3] == ["gh", "pr", "view"]
    assert calls[1][:3] == ["gh", "repo", "clone"]
    assert calls[2] == ["git", "fetch", "--prune", "origin"]
    wt_add = [c for c in calls if c[0] == "git" and c[1] == "worktree" and c[2] == "add"][0]
    assert (
        calls.index(["git", "fetch", "--prune", "origin"])
        < calls.index(["git", "merge", "--ff-only", "origin/HEAD"])
        < calls.index(wt_add)
    )
    assert wt_add[3:] == ["-b", "feature-branch", result, "origin/feature-branch"]
    config_cmds = [c for c in calls if c[0] == "git" and c[1] == "config"]
    assert ["git", "config", "branch.feature-branch.remote", "origin"] in config_cmds
    assert [
        "git",
        "config",
        "branch.feature-branch.merge",
        "refs/heads/feature-branch",
    ] in config_cmds


@pytest.mark.parametrize("fork_name", ["repo", "forked-repo"])
def test_ensure_worktree_fork_pr_clones_from_fork_and_fetches_upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fork_name: str
) -> None:
    """Fork PR: clone from fork repo and fetch the base repo as upstream."""
    calls: list[list[str]] = []
    clone = tmp_path / f"contributor_{fork_name}"
    expected = clone.with_name(f"{clone.name}_42")
    head_info = json.loads(_FORK_HEAD_INFO)
    head_info["headRepository"]["name"] = fork_name

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd[0] == "gh" and cmd[1] == "pr" and cmd[2] == "view":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(head_info),
                stderr="",
            )
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            Path(cmd[-1]).mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "rev-parse", "--symbolic-full-name", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "remote", "get-url", "upstream"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd == ["git", "remote", "add", "upstream", "https://github.com/owner/repo.git"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            Path(cmd[cmd.index("-b") + 2]).mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "list":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(expected)
    assert expected.is_dir()
    clone_cmd = [c for c in calls if c[0] == "gh" and c[1] == "repo" and c[2] == "clone"][0]
    assert clone_cmd[3:] == [f"contributor/{fork_name}", str(clone)]
    wt_add = next(cmd for cmd in calls if cmd[:3] == ["git", "worktree", "add"])
    assert wt_add[3:] == ["-b", "feature-branch", str(expected), "origin/feature-branch"]
    assert ["git", "remote", "add", "upstream", "https://github.com/owner/repo.git"] in calls
    assert ["git", "fetch", "--prune", "upstream"] in calls


@pytest.mark.parametrize("can_link", [True, False], ids=["linked", "local-fallback"])
def test_ensure_worktree_clones_and_creates_for_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, can_link: bool
) -> None:
    """Clone, fetch, and prepare a linked or local issue branch on first use."""
    calls: list[list[str]] = []
    linked = False

    def fake_run(*args, **kwargs):
        nonlocal linked
        cmd = args[0]
        calls.append(cmd)
        if cmd[:3] == ["gh", "issue", "develop"]:
            if not can_link:
                raise subprocess.CalledProcessError(1, cmd)
            linked = True
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "ls-remote", "--symref", "origin", "HEAD"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="ref: refs/heads/main\tHEAD\n", stderr=""
            )
        if cmd == ["git", "remote", "set-head", "origin", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(cmd, 0 if linked else 2, stdout="", stderr="")
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            Path(cmd[-1]).mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            Path(cmd[cmd.index("-b") + 2]).mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "list":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_issue())

    assert result == str(tmp_path / "owner_repo_42")
    assert Path(result).is_dir()
    assert (tmp_path / "owner_repo").is_dir()
    assert ["gh", "issue", "develop", "42", "--repo", "owner/repo", "--name", "issue-42"] in calls
    assert not any(c[0] == "gh" and c[1] == "pr" for c in calls)
    wt_add = [c for c in calls if c[0] == "git" and c[1] == "worktree" and c[2] == "add"][0]
    assert "-b" in wt_add
    assert "issue-42" in wt_add
    assert wt_add[-1] == ("origin/issue-42" if can_link else "origin/HEAD")
    assert calls.index(["git", "fetch", "--prune", "origin"]) < calls.index(wt_add)
    if can_link:
        config_cmds = [c for c in calls if c[:2] == ["git", "config"]]
        assert ["git", "config", "branch.issue-42.remote", "origin"] in config_cmds
        assert ["git", "config", "branch.issue-42.merge", "refs/heads/issue-42"] in config_cmds


def test_ensure_worktree_fetches_existing_main_for_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main repo exists, worktree missing, PR: skip clone, fetch then worktree add."""
    (tmp_path / "owner_repo").mkdir()
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git", stderr=""
            )
        if cmd[0] == "gh" and cmd[1] == "pr" and cmd[2] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=_SAME_REPO_HEAD_INFO, stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            (tmp_path / "owner_repo_42").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "list":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(tmp_path / "owner_repo_42")
    assert not any(c[0] == "gh" and c[1] == "repo" and c[2] == "clone" for c in calls)
    fetch_cmds = [c for c in calls if c[0] == "git" and c[1] == "fetch"]
    assert fetch_cmds == [["git", "fetch", "--prune", "origin"]]


def test_ensure_worktree_fetches_existing_main_for_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main repo exists, worktree missing, issue: skip clone, fetch then worktree add."""
    monkeypatch.setattr("workdash.repo_worktree._refresh_origin_head", lambda *args, **kwargs: None)
    monkeypatch.setattr(GitHelper, "fetch_origin_branch", lambda *args, **kwargs: True)
    (tmp_path / "owner_repo").mkdir()
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd[:3] == ["gh", "issue", "develop"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git", stderr=""
            )
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            (tmp_path / "owner_repo_42").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "list":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_issue())

    assert result == str(tmp_path / "owner_repo_42")
    assert not any(c[0] == "gh" and c[1] == "repo" for c in calls)
    wt_add = [c for c in calls if c[0] == "git" and c[1] == "worktree" and c[2] == "add"][0]
    assert "issue-42" in wt_add
    assert "origin/issue-42" in wt_add


def test_existing_worktree_path_finds_the_targeted_todo_worktree_of_the_target_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The target repository's own issue-110 worktree must not be mistaken for
    # the todo's worktree even though both end with the same number.
    todo_worktree = tmp_path / "owner_repo_todo_110"
    todo_worktree.mkdir()
    (tmp_path / "owner_repo_110").mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_targeted_todo()) == todo_worktree
    assert existing_worktree_path(str(tmp_path), make_issue(110)) == tmp_path / "owner_repo_110"


@pytest.mark.parametrize(
    ("target", "clone_command"),
    [
        ("owner/repo", ["gh", "repo", "clone"]),
        ("https://gitlab.com/owner/repo.git", ["git", "clone"]),
        ("https://codeberg.org/owner/repo.git", ["git", "clone"]),
    ],
)
def test_ensure_worktree_creates_a_target_clone_branch_for_a_targeted_todo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, clone_command: list[str]
) -> None:
    monkeypatch.setattr("workdash.repo_worktree._refresh_origin_head", lambda *args, **kwargs: None)
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(list(cmd))
        if cmd[: len(clone_command)] == clone_command:
            Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd[:3] == ["git", "worktree", "add"]:
            Path(cmd[cmd.index("-b") + 2]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "show-ref"] or cmd[:3] == ["git", "worktree", "list"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[:2] != ["git", "clone"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_targeted_todo(target=target))

    assert result == str(tmp_path / "owner_repo_todo_110")
    clone = Path(next(cmd[-1] for cmd in calls if cmd[:-1] == [*clone_command, target]))
    assert not any(cmd[:3] == ["gh", "issue", "view"] for cmd in calls)
    assert clone == tmp_path / "owner_repo"
    if clone_command[0] == "git":
        assert not any(cmd[0] == "gh" for cmd in calls)
    wt_add = next(cmd for cmd in calls if cmd[:3] == ["git", "worktree", "add"])
    assert "wt-110" in wt_add
    assert "origin/HEAD" in wt_add
    assert calls.index(["git", "fetch", "--prune", "origin"]) < calls.index(wt_add)


def test_existing_worktree_path_finds_direct_worktree_when_origin_matches_item_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "owner_repo_42"
    candidate.mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) == candidate


def test_existing_worktree_path_finds_the_linked_issue_worktree_for_an_authored_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pane and terminal actions of an authored pull request must land in the
    # checkout the user already opened from the issue it closes.
    issue_worktree = tmp_path / "owner_repo_41830"
    issue_worktree.mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_linked_pr()) == issue_worktree
    # A pull request the user only reviews keeps its own directory, so the
    # issue's checkout is not offered for somebody else's branch.
    assert (
        existing_worktree_path(
            str(tmp_path),
            make_linked_pr(kind=WorkItemKind.REVIEW_REQUESTED_PR),
        )
        is None
    )
    # An issue closed in another repository never becomes a closing issue
    # number, so the pull request keeps its own PR-numbered worktree.
    cross_repo_pr = make_pr()
    assert existing_worktree_path(str(tmp_path), cross_repo_pr) is None


def test_existing_worktree_path_finds_the_worktree_of_a_non_lowest_closing_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A pull request closing several issues in its own repository shares one
    # checkout with all of them, so the worktree opened from a non-lowest
    # closing issue must be found too, not just the lowest-numbered one.
    item = make_pr()
    item.closing_issue_numbers = (41830, 41999)
    non_lowest_worktree = tmp_path / "owner_repo_41999"
    non_lowest_worktree.mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        if cmd == ["git", "pull", "--ff-only"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), item) == non_lowest_worktree
    assert ensure_worktree(str(tmp_path), item) == str(non_lowest_worktree)


def test_existing_worktree_path_still_finds_a_pr_numbered_worktree_for_a_linked_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Checkouts opened before the pull request linked to its issue keep their own
    # number, and their panes and terminals must stay mapped to the pull request.
    pr_worktree = tmp_path / "owner_repo_42149"
    pr_worktree.mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_linked_pr()) == pr_worktree


def test_existing_worktree_path_prefers_the_pr_numbered_worktree_over_the_issue_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both checkouts prove the pull request; the one named after the pull request
    # itself is the one its panes and terminals belong to.
    (tmp_path / "owner_repo_41830").mkdir()
    pr_worktree = tmp_path / "owner_repo_42149"
    pr_worktree.mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_linked_pr()) == pr_worktree


def test_ensure_worktree_reuses_a_linked_issue_worktree_whatever_branch_it_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The checkout was opened for this work, so it is trusted to be configured
    # for it: the pull request's branch name is never looked up, and no second,
    # PR-numbered checkout of the same work is opened. The fake raises on any
    # branch inspection or gh call, so a regression to either fails here.
    (tmp_path / "owner_repo").mkdir()
    issue_worktree = tmp_path / "owner_repo_41830"
    issue_worktree.mkdir()
    (issue_worktree / "work.txt").write_text("work in progress", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        if cmd[:2] == ["git", "pull"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_linked_pr())

    assert result == str(issue_worktree)
    assert not (tmp_path / "owner_repo_42149").exists()
    assert ["git", "pull", "--ff-only"] in calls
    assert (issue_worktree / "work.txt").read_text() == "work in progress"


def test_ensure_worktree_adopts_a_linked_prs_own_pr_numbered_worktree_as_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A checkout named after the pull request itself is this pull request's own
    # work whatever it is checked out on, so it is used directly: no branch
    # lookup on GitHub and no upstream fetch in a checkout that has no fork.
    (tmp_path / "owner_repo").mkdir()
    (tmp_path / "owner_repo_42149").mkdir()
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        if cmd == ["git", "pull", "--ff-only"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_linked_pr())

    assert result == str(tmp_path / "owner_repo_42149")
    assert ["git", "pull", "--ff-only"] in calls


def test_ensure_worktree_names_a_fork_pr_worktree_after_the_fork_and_the_linked_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=_FORK_HEAD_INFO, stderr="")
        if cmd[:3] == ["gh", "repo", "clone"]:
            (tmp_path / "contributor_repo").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd[:2] == ["git", "show-ref"] or cmd[:3] == ["git", "worktree", "list"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_linked_pr())

    # The directory names the checkout's own repository (the fork) and the issue
    # the work implements, which lives in the upstream repository.
    assert result == str(tmp_path / "contributor_repo_41830")


def test_existing_worktree_path_returns_none_when_workdir_is_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir = tmp_path / "workdir"
    workdir.write_text("not a directory", encoding="utf-8")

    def fake_run(*args, **kwargs):
        raise AssertionError(f"Unexpected command: {args[0]}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(workdir), make_pr()) is None


def test_existing_worktree_path_ignores_global_remote_in_plain_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "owner_repo_42"
    candidate.mkdir()
    subprocess.run(["git", "init"], cwd=candidate, check=True, capture_output=True, text=True)
    global_config = tmp_path / "global-gitconfig"
    global_config.write_text(
        '[remote "origin"]\n\turl = https://github.com/owner/repo.git\n',
        encoding="utf-8",
    )
    (tmp_path / "home").mkdir()
    (tmp_path / "xdg").mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    inherited = subprocess.run(
        ["git", "config", "--get", "remote.origin.url"],
        cwd=candidate,
        capture_output=True,
        text=True,
    )
    local = subprocess.run(
        ["git", "config", "--local", "--get", "remote.origin.url"],
        cwd=candidate,
        capture_output=True,
        text=True,
    )

    assert inherited.returncode == 0
    assert inherited.stdout.strip() == "https://github.com/owner/repo.git"
    assert local.returncode != 0
    assert existing_worktree_path(str(tmp_path), make_pr()) is None


def test_existing_worktree_path_ignores_plain_subdir_in_matching_parent_repo(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    subprocess.run(["git", "init"], cwd=parent, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        cwd=parent,
        check=True,
        capture_output=True,
        text=True,
    )
    (parent / "owner_repo_42").mkdir()

    assert existing_worktree_path(str(parent), make_pr()) is None


def test_existing_worktree_path_ignores_direct_worktree_without_matching_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "owner_repo_42").mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/other/repo.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) is None


def test_existing_worktree_path_ignores_manually_renamed_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "custom_name_42").mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/contributor/repo.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) is None


def test_existing_worktree_path_finds_workdash_shaped_fork_pr_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "contributor_repo-fork_42"
    candidate.mkdir()
    (candidate / ".git").touch()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/contributor/repo-fork.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) == candidate


def test_existing_worktree_path_ignores_unrelated_renamed_fork_like_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "other_repo-fork_42").mkdir()
    (tmp_path / "other_repo-fork_42" / ".git").touch()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/other/repo-fork.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) is None


def test_existing_worktree_path_ignores_unrelated_same_name_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "other_repo_42").mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/other/repo.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) is None


def test_existing_worktree_path_returns_none_for_ambiguous_number_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("contributor_repo-fork_42", "other_repo-fork_42"):
        candidate = tmp_path / name
        candidate.mkdir()
        (candidate / ".git").touch()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        cwd = kwargs["cwd"]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, cwd)
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            repo = (
                "contributor/repo-fork"
                if cwd.name.startswith("contributor_")
                else "other/repo-fork"
            )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"https://github.com/{repo}.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) is None


def test_existing_worktree_path_ignores_unrelated_number_suffix_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "scratch_42").mkdir()

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/other/scratch.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) is None


def test_ensure_worktree_does_not_pull_unrelated_direct_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "owner_repo_42").mkdir()
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/other/repo.git\n", stderr=""
            )
        if cmd[0] == "gh" and cmd[1] == "pr" and cmd[2] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=_SAME_REPO_HEAD_INFO, stderr="")
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            (tmp_path / "owner_repo").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            raise subprocess.CalledProcessError(1, cmd, stderr="path already exists")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        ensure_worktree(str(tmp_path), make_pr())

    assert ["git", "pull", "--ff-only"] not in calls
    assert not any(c[0] == "git" and c[1] == "worktree" and c[2] == "add" for c in calls)


def test_ensure_worktree_does_not_pull_unrelated_number_suffix_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "scratch_42").mkdir()
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/other/scratch.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "gh" and cmd[1] == "pr" and cmd[2] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=_SAME_REPO_HEAD_INFO, stderr="")
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            (tmp_path / "owner_repo").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            (tmp_path / "owner_repo_42").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(tmp_path / "owner_repo_42")
    assert ["git", "pull", "--ff-only"] not in calls


def test_ensure_worktree_pulls_existing_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worktree exists: pull ff-only, no gh call, no clone/fetch/worktree add."""
    (tmp_path / "owner_repo").mkdir()
    (tmp_path / "owner_repo_42").mkdir()
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(tmp_path / "owner_repo_42")
    assert calls == [
        ["git", "rev-parse", "--show-toplevel"],
        ["git", "config", "--local", "--get", "remote.origin.url"],
        ["git", "pull", "--ff-only"],
        ["git", "rev-parse", "--show-toplevel"],
        ["git", "config", "--local", "--get", "remote.origin.url"],
    ]


def test_ensure_worktree_finds_fork_worktree_with_upstream_without_gh_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Existing fork worktree is found only when upstream proves the base repo."""
    (tmp_path / "contributor_repo_42").mkdir()
    (tmp_path / "contributor_repo_42" / ".git").touch()
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/contributor/repo.git\n", stderr=""
            )
        if cmd == ["git", "config", "--local", "--get", "remote.upstream.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        if cmd == ["git", "pull", "--ff-only"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "fetch", "--prune", "upstream"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(tmp_path / "contributor_repo_42")
    assert calls == [
        ["git", "rev-parse", "--show-toplevel"],
        ["git", "config", "--local", "--get", "remote.origin.url"],
        ["git", "config", "--local", "--get", "remote.upstream.url"],
        ["git", "pull", "--ff-only"],
        ["git", "rev-parse", "--show-toplevel"],
        ["git", "config", "--local", "--get", "remote.origin.url"],
        ["git", "fetch", "--prune", "upstream"],
    ]


def test_ensure_worktree_pull_failure_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A divergent pull leaves the existing PR checkout and its local work intact."""
    (tmp_path / "owner_repo").mkdir()
    worktree = tmp_path / "owner_repo_42"
    worktree.mkdir()
    local_file = worktree / "notes.txt"
    local_file.write_text("local changes")
    pull_attempted = False

    def fake_run(*args, **kwargs):
        nonlocal pull_attempted
        cmd = args[0]
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git\n", stderr=""
            )
        if cmd == ["git", "pull", "--ff-only"] and not pull_attempted:
            assert kwargs["cwd"] == worktree
            pull_attempted = True
            raise subprocess.CalledProcessError(128, cmd, stderr="Not possible to fast-forward")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert pull_attempted
    assert result == str(worktree)
    assert local_file.read_text() == "local changes"


def test_ensure_worktree_pr_with_existing_local_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR's existing local branch is checked out without resetting it."""
    (tmp_path / "owner_repo").mkdir()
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git", stderr=""
            )
        if cmd[0] == "gh" and cmd[1] == "pr" and cmd[2] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=_SAME_REPO_HEAD_INFO, stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd in (
            ["git", "merge", "--ff-only", "origin/HEAD"],
            ["git", "merge", "--ff-only", "origin/feature-branch"],
        ):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "branch" and cmd[2] == "-f":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            (tmp_path / "owner_repo_42").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "list":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(tmp_path / "owner_repo_42")
    branch_cmds = [c for c in calls if c[0] == "git" and c[1] == "branch" and c[2] == "-f"]
    assert not branch_cmds
    wt_add = [c for c in calls if c[0] == "git" and c[1] == "worktree" and c[2] == "add"][0]
    assert "-b" not in wt_add
    assert "feature-branch" in wt_add
    config_cmds = [c for c in calls if c[0] == "git" and c[1] == "config"]
    assert ["git", "config", "branch.feature-branch.remote", "origin"] in config_cmds
    assert [
        "git",
        "config",
        "branch.feature-branch.merge",
        "refs/heads/feature-branch",
    ] in config_cmds


def test_ensure_worktree_clone_failure_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clone failure should propagate as RuntimeError."""

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd[0] == "gh" and cmd[1] == "pr" and cmd[2] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=_SAME_REPO_HEAD_INFO, stderr="")
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            raise subprocess.CalledProcessError(1, cmd, stderr="auth required")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Failed to clone"):
        ensure_worktree(str(tmp_path), make_pr())


def test_fetch_worktree_head_missing_gh_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """When gh CLI is not installed, GitHubClient raises RuntimeError."""

    def fake_run(*args, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="gh CLI"):
        GitHubClient().fetch_worktree_head(make_pr())


def test_ensure_worktree_creates_workdir_if_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workdir base directory is created automatically if it doesn't exist."""
    monkeypatch.setattr("workdash.repo_worktree._refresh_origin_head", lambda *args, **kwargs: None)
    monkeypatch.setattr(GitHelper, "fetch_origin_branch", lambda *args, **kwargs: True)
    nested_workdir = str(tmp_path / "deep" / "wrk")

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd[:3] == ["gh", "issue", "develop"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            Path(nested_workdir, "owner_repo").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "prune":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            Path(nested_workdir, "owner_repo_42").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "list":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(nested_workdir, make_issue())

    assert result == str(Path(nested_workdir) / "owner_repo_42")
    assert Path(nested_workdir).exists()


def test_ensure_worktree_found_by_git_worktree_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TUI worktree preparation still reuses a git-tracked target branch."""
    (tmp_path / "owner_repo").mkdir()
    unexpected_wt = tmp_path / "custom_name"
    unexpected_wt.mkdir()
    calls: list[list[str]] = []

    porcelain_output = (
        f"worktree {tmp_path / 'owner_repo'}\n"
        "HEAD abc123\n"
        "branch refs/heads/main\n"
        "\n"
        f"worktree {unexpected_wt}\n"
        "HEAD def456\n"
        "branch refs/heads/feature-branch\n"
        "\n"
    )

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(cmd)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(cmd, kwargs["cwd"])
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/owner/repo.git", stderr=""
            )
        if cmd[0] == "gh" and cmd[1] == "pr" and cmd[2] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=_SAME_REPO_HEAD_INFO, stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "list":
            return subprocess.CompletedProcess(cmd, 0, stdout=porcelain_output, stderr="")
        if cmd[0] == "git" and cmd[1] == "pull":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(unexpected_wt)
    # Should not attempt to clone, fetch, or create a worktree
    assert not any(c[0] == "gh" and c[1] == "repo" for c in calls)
    assert not any(c[0] == "git" and c[1] == "fetch" for c in calls)
    assert not any(c[0] == "git" and c[1] == "worktree" and c[2] == "add" for c in calls)
    # Should have pulled in the found worktree
    pull_cmds = [c for c in calls if c[0] == "git" and c[1] == "pull"]
    assert len(pull_cmds) == 1


def test_find_worktree_for_branch_returns_none_when_no_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No worktree checked out on the target branch: returns None."""
    (tmp_path / "repo").mkdir()
    porcelain_output = f"worktree {tmp_path / 'repo'}\nHEAD abc123\nbranch refs/heads/main\n\n"

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=porcelain_output, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = GitHelper().find_worktree_for_branch(tmp_path / "repo", "feature-branch")
    assert result is None


def test_find_worktree_for_branch_returns_none_when_main_missing() -> None:
    """If the main repo directory doesn't exist, returns None without running git."""
    result = GitHelper().find_worktree_for_branch(Path("/nonexistent"), "feature-branch")
    assert result is None


def test_ensure_new_issue_worktree_fast_forwards_parent_and_child_to_origin_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh issue worktree and its reserved clone use the fetched default commit."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    workdir = tmp_path / "workdir"
    main = workdir / "owner_repo"

    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=seed, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=seed, check=True)
    (seed / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=seed, check=True)
    subprocess.run(
        ["git", "push", "-u", "origin", "main"], cwd=seed, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
        cwd=origin,
        check=True,
    )
    workdir.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    subprocess.run(
        ["git", "clone", "https://github.com/owner/repo.git", str(main)],
        check=True,
        capture_output=True,
    )

    github = MagicMock()
    github.create_issue_branch.side_effect = RuntimeError("link unavailable")
    siblings = {}
    for number in (1, 2):
        path = Path(ensure_worktree(str(workdir), make_issue(number), github_client=github))
        (path / "notes.txt").write_text(f"notes for issue {number}")
        siblings[path] = f"notes for issue {number}"

    (seed / "README.md").write_text("updated\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "updated"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "push"], cwd=seed, check=True, capture_output=True)
    latest = subprocess.run(
        ["git", "rev-parse", "main"], cwd=origin, check=True, capture_output=True, text=True
    ).stdout.strip()

    child = Path(ensure_worktree(str(workdir), make_issue(), github_client=github))

    parent_ref = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=main, check=True, capture_output=True, text=True
    ).stdout.strip()
    child_ref = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=child, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert parent_ref == latest
    assert child_ref == latest
    for path, notes in siblings.items():
        assert (path / "README.md").read_text() == "initial\n"
        assert (path / "notes.txt").read_text() == notes


@pytest.mark.parametrize(
    ("target", "origin", "matches"),
    [
        ("https://codeberg.org/owner/repo.git", "git@codeberg.org:owner/repo", True),
        ("https://gitlab.com/group/owner/repo.git", "https://gitlab.com/group/owner/repo", True),
        ("ssh://git@gitlab.com/group/owner/repo", "git://gitlab.com/group/owner/repo.git", True),
        ("https://codeberg.org/owner/repo", "https://github.com/owner/repo", False),
        ("owner/repo", "https://codeberg.org/owner/repo", False),
        ("owner/repo", "git@github.com:owner/repo.git", True),
        ("owner/repo", "git@github.com:Owner/Repo.git", True),
        ("https://github.com/owner/repo", "git@github.com:Owner/Repo.git", True),
        ("https://codeberg.org/owner/repo", "git@codeberg.org:Owner/Repo.git", False),
        ("https://gitlab.com/group/owner/repo", "https://gitlab.com/other/owner/repo", False),
        ("https://forge.example/owner/repo.git", "git@forge.example:owner/repo.git", True),
        (
            "https://forge.example:2222/owner/repo.git",
            "ssh://git@forge.example:2222/owner/repo",
            True,
        ),
        ("https://forge.example/owner/repo.git", "ssh://git@forge.example:2222/owner/repo", False),
        ("alice@forge.example:owner/repo.git", "bob@forge.example:owner/repo.git", False),
        (
            "https://alice@forge.example/owner/repo.git",
            "ssh://bob@forge.example/owner/repo",
            False,
        ),
        ("https://forge.example/owner/repo.git", "alice@forge.example:owner/repo", False),
        ("alice@gitlab.com:owner/repo.git", "bob@gitlab.com:owner/repo", True),
        ("https://forge.example//owner/repo.git", "git@forge.example:owner/repo", False),
    ],
)
def test_targeted_todo_discovery_accepts_exact_or_compatible_remotes(
    tmp_path, monkeypatch, target, origin, matches
):
    candidate = tmp_path / "owner_repo_todo_110"
    candidate.mkdir()
    item = make_targeted_todo()
    item.todo_target = target

    def fake_run(command, **kwargs):
        if command == ["git", "rev-parse", "--show-toplevel"]:
            return _git_show_toplevel(command, kwargs["cwd"])
        assert command == ["git", "config", "--local", "--get", "remote.origin.url"]
        return subprocess.CompletedProcess(command, 0, stdout=origin, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert existing_worktree_path(str(tmp_path), item) == (candidate if matches else None)


@pytest.mark.parametrize("existing", ["main", "worktree"])
def test_github_issue_reuses_repository_with_differently_cased_origin(
    tmp_path, monkeypatch, existing
):
    monkeypatch.setattr("workdash.repo_worktree._refresh_origin_head", lambda *args, **kwargs: None)
    path = tmp_path / ("Owner_Repo" if existing == "main" else "Owner_Repo_42")
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:owner/repo.git"], cwd=path, check=True
    )
    item = make_issue(repo="Owner/Repo")
    if existing == "worktree":
        monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: None)
        assert ensure_worktree(str(tmp_path), item) == str(path)
    else:
        monkeypatch.setattr(GitHelper, "find_worktree_for_branch", lambda self, path, branch: None)
        monkeypatch.setattr(GitHelper, "fetch_remote", lambda self, path, remote: None)
        monkeypatch.setattr(GitHelper, "fast_forward_default_branch", lambda self, path: None)
        monkeypatch.setattr(GitHelper, "fetch_origin_branch", lambda *args, **kwargs: True)
        monkeypatch.setattr(GitHelper, "create_worktree", lambda self, *args: None)
        assert ensure_worktree(str(tmp_path), item, github_client=MagicMock()) == str(
            tmp_path / "Owner_Repo_42"
        )


def test_same_repo_pr_reused_with_differently_cased_directory(tmp_path, monkeypatch):
    path = tmp_path / "owner_repo_42"
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:owner/repo.git"], cwd=path, check=True
    )
    subprocess.run(
        ["git", "remote", "add", "upstream", "git@github.com:other/repo.git"], cwd=path, check=True
    )
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: None)
    fetches = []
    monkeypatch.setattr(
        GitHelper, "fetch_remote", lambda self, path, remote: fetches.append((path, remote))
    )
    monkeypatch.setattr(
        GitHubClient, "fetch_worktree_head", lambda *args: pytest.fail("unexpected lookup")
    )

    assert ensure_worktree(str(tmp_path), make_pr(repo="Owner/Repo")) == str(path)
    assert fetches == []


@pytest.mark.parametrize(
    "upstream", ["git@github.com:Owner/Repo.git", "ssh://git@ssh.github.com:443/Owner/Repo.git"]
)
def test_fork_worktree_reused_with_differently_cased_upstream(
    tmp_path, monkeypatch, fork_remotes, upstream
):
    _, _, shared = fork_remotes
    path = tmp_path / "fork_repo_42"
    _run_git(shared, "worktree", "add", "--track", "-b", "feature", str(path), "origin/feature")
    _run_git(shared, "remote", "add", "upstream", upstream)
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: None)
    fetches = []
    monkeypatch.setattr(
        GitHelper, "fetch_remote", lambda self, path, remote: fetches.append((path, remote))
    )
    monkeypatch.setattr(
        GitHubClient, "fetch_worktree_head", lambda *args: pytest.fail("unexpected lookup")
    )

    assert ensure_worktree(str(tmp_path), make_pr(repo="owner/repo")) == str(path)
    assert fetches == [(path, "upstream")]


def test_github_issue_reuses_worktree_with_mixed_casing(tmp_path, monkeypatch):
    path = tmp_path / "Owner_Repo_42"
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:owner/repo.git"], cwd=path, check=True
    )
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: None)
    monkeypatch.setattr(
        GitHelper,
        "clone_github_repository",
        lambda *args, **kwargs: pytest.fail("unexpected clone"),
    )
    assert ensure_worktree(str(tmp_path), make_issue(repo="OWNER/REPO")) == str(path)


@pytest.mark.parametrize(
    ("target", "origin", "reused"),
    [
        ("https://github.com/OWNER/REPO.git", "git@github.com:owner/repo.git", True),
        ("https://github.com/Owner/Repo.git", "ssh://git@ssh.github.com:443/Owner/Repo.git", True),
        ("ssh://git@ssh.github.com:443/owner/repo.git", "https://github.com/Owner/Repo.git", True),
        (
            "https://github.com/Owner/Repo.git",
            "ssh://user@ssh.github.com:443/Owner/Repo.git",
            False,
        ),
        ("https://codeberg.org/owner/repo.git", "git@codeberg.org:owner/repo.git", False),
        ("https://codeberg.org/Owner/Repo.git", "git@codeberg.org:owner/repo.git", False),
        ("https://github.com/Owner/Repo.git", "git@codeberg.org:owner/repo.git", False),
    ],
)
def test_targeted_todo_worktree_casing_depends_on_host(
    tmp_path, monkeypatch, target, origin, reused
):
    path = tmp_path / "Owner_Repo_todo_110"
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", origin], cwd=path, check=True)
    (path / "work.txt").write_text("todo work")
    item = make_targeted_todo(target=target)
    assert existing_worktree_path(str(tmp_path), item) == (path if reused else None)
    with ExitStack() as pinned:
        result = existing_worktree_path(str(tmp_path), item, pinned=pinned)
        assert (result[0] if result else None) == (path if reused else None)
        if reused:
            _, fd = result
            assert os.path.samestat(os.fstat(fd), path.stat())
            file_fd = os.open("work.txt", os.O_RDONLY, dir_fd=fd)
            try:
                assert os.read(file_fd, 100) == b"todo work"
            finally:
                os.close(file_fd)
    if reused:
        pulls = []
        monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: pulls.append(path))
        assert ensure_worktree(str(tmp_path), item) == str(path)
        assert pulls == [path]


@pytest.fixture
def clone_seed(tmp_path, monkeypatch):
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-qb", "main", str(seed)], check=True)
    (seed / "README.md").write_text("project files")
    subprocess.run(["git", "add", "README.md"], cwd=seed, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "seed",
        ],
        cwd=seed,
        check=True,
    )
    subprocess.run(["git", "branch", "issue-1"], cwd=seed, check=True)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{seed}.insteadOf")
    return seed


@pytest.mark.parametrize(
    "project,origin",
    [
        ("https://codeberg.org/owner/repo.git", "https://codeberg.org/owner/repo.git"),
        ("owner/repo", "https://github.com/owner/repo.git"),
    ],
    ids=["url", "github-shorthand"],
)
def test_first_chat_clone_honors_git_config_scoped_to_the_shared_checkout(
    tmp_path, monkeypatch, clone_seed, project, origin
):
    workdir = str(tmp_path / "work")
    git = GitHelper()
    target = git.resolve_repository(project)
    assert target is not None
    if target.shorthand:
        gh = tmp_path / "gh"
        gh.write_text(
            '#!/bin/sh\nset -eu\n[ "$1" = repo ] && [ "$2" = clone ] || exit 2\n'
            'origin="https://$3.git"\ndestination="$4"\nshift 4\n'
            'if [ "${1-}" = -- ]; then shift; fi\n'
            'exec git clone "$@" "$origin" "$destination"\n'
        )
        gh.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    cache = Path(workdir) / ".workdash-chat"
    config = tmp_path / "gitconfig"
    config.write_text(f'[includeIf "gitdir:{cache.resolve()}/"]\n\tpath = checkout.gitconfig\n')
    (tmp_path / "checkout.gitconfig").write_text(
        f'[url "{clone_seed.as_uri()}"]\n\tinsteadOf = {origin}\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.delenv("GIT_CONFIG_COUNT")

    checkout = ensure_project_checkout(
        workdir, target, git=git, github_client=GitHubClient(), unattended=Event()
    )
    assert checkout.is_relative_to(cache)
    assert (checkout / "README.md").read_text() == "project files"
    assert git.remote_url(checkout, "origin") == origin


def test_numbered_coding_base_leaves_another_issues_worktree_path_free(
    tmp_path, monkeypatch, clone_seed
):
    if clone_seed.with_name("SEED").exists():
        pytest.skip("Requires case-sensitive checkout paths")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/Acme/Project_42.git")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{clone_seed}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "https://github.com/Acme/Project.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    subprocess.run(["git", "branch", "issue-42"], cwd=clone_seed, check=True)
    git = GitHelper()
    github = MagicMock(spec=GitHubClient)
    github.clone_repository.side_effect = lambda repo, dest: git.clone_repository(
        f"https://github.com/{repo}.git", dest
    )
    workdir = tmp_path / "work"

    first = Path(
        ensure_worktree(
            str(workdir), make_issue(1, "Acme/Project_42"), git=git, github_client=github
        )
    )
    second = Path(
        ensure_worktree(str(workdir), make_issue(42, "Acme/Project"), git=git, github_client=github)
    )

    assert second == workdir / "Acme_Project_42"
    assert git.branch_tracks_repository(first, "issue-1", "Acme/Project_42")
    assert git.branch_tracks_repository(second, "issue-42", "Acme/Project")


def test_targeted_todos_with_different_ssh_logins_use_separate_bases(
    tmp_path, monkeypatch, clone_seed
):
    alice_origin = "alice@forge.example:team/project.git"
    bob_origin = "bob@forge.example:team/project.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", alice_origin)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{clone_seed}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", bob_origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    workdir = str(tmp_path / "work")
    git = GitHelper()

    alice = Path(ensure_worktree(workdir, make_targeted_todo(target=alice_origin), git=git))
    bob = Path(ensure_worktree(workdir, make_targeted_todo(111, target=bob_origin), git=git))

    assert git.remote_url(alice, "origin") == alice_origin
    assert git.remote_url(bob, "origin") == bob_origin
    assert (bob / "README.md").read_text() == "project files"


def test_cold_chats_with_different_ssh_logins_can_clone_concurrently(tmp_path, monkeypatch):
    alice = "alice@forge.example:team/project.git"
    bob = "bob@forge.example:team/project.git"
    started, release = Event(), Event()
    git = GitHelper()
    github = MagicMock(spec=GitHubClient)

    def clone(url, path, **kwargs):
        subprocess.run(["git", "init", "-q", path], check=True)
        subprocess.run(["git", "remote", "add", "origin", url], cwd=path, check=True)
        if url == alice:
            started.set()
            assert release.wait(5)

    def chat(url):
        return ensure_project_checkout(
            str(tmp_path),
            git.resolve_repository(url),
            git=git,
            github_client=github,
            unattended=Event(),
        )

    monkeypatch.setattr(git, "clone_repository", clone)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(chat, alice)
        try:
            assert started.wait(5)
            bob_path = pool.submit(chat, bob).result(timeout=2)
            assert git.remote_url(bob_path, "origin") == bob
        finally:
            release.set()
        assert git.remote_url(first.result(timeout=5), "origin") == alice


@pytest.mark.parametrize("todo", [False, True], ids=["issue", "targeted-todo"])
def test_url_todo_base_does_not_take_a_future_item_worktree_path(
    tmp_path, monkeypatch, clone_seed, todo
):
    suffix = "_todo_42" if todo else "_42"
    url = f"https://gitlab.com/team/tools{suffix}.git"
    github_origin = "https://github.com/team/tools.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{clone_seed}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", github_origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    subprocess.run(["git", "-C", str(clone_seed), "branch", "issue-42"], check=True)
    git = GitHelper()
    github = MagicMock(spec=GitHubClient)
    github.clone_repository.side_effect = lambda _, dest: git.clone_repository(github_origin, dest)
    workdir = str(tmp_path / "work")

    first = Path(ensure_worktree(workdir, make_targeted_todo(target=url), git=git))
    (first / "draft.md").write_text("Todo work")
    item = make_targeted_todo(42, "team/tools") if todo else make_issue(42, "team/tools")
    second = Path(ensure_worktree(workdir, item, git=git, github_client=github))

    assert second.name == f"team_tools{suffix}"
    assert git.remote_url(first, "origin") == url
    assert git.remote_url(second, "origin") == github_origin
    assert (first / "draft.md").read_text() == "Todo work"
    assert (second / "README.md").read_text() == "project files"


def test_chat_does_not_clone_into_a_linked_worktree_being_created(
    tmp_path, monkeypatch, clone_seed
):
    origin = "https://github.com/owner/Tools.git"
    chat_origin = "https://github.com/owner/tools_42.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{clone_seed}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", chat_origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    subprocess.run(["git", "-C", str(clone_seed), "branch", "issue-42"], check=True)
    git = GitHelper()
    git.clone_repository(origin, tmp_path / "owner_tools")
    target = git.resolve_repository("owner/tools_42")
    assert target is not None
    checkout = tmp_path / "owner_Tools_42"
    started, release_worktree, stop_chat = Event(), Event(), Event()
    create_worktree = git.create_worktree

    def add_worktree(*args):
        started.set()
        assert release_worktree.wait(5)
        create_worktree(*args)
        (checkout / "draft.md").write_text("uncommitted work")

    monkeypatch.setattr(git, "create_worktree", add_worktree)
    github = MagicMock(spec=GitHubClient)
    github.clone_repository.side_effect = lambda _, dest, **kw: git.clone_repository(
        chat_origin, dest, **kw
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        coding = pool.submit(ensure_worktree, str(tmp_path), make_issue(42, "owner/Tools"), git=git)
        try:
            assert started.wait(5)
            chat = pool.submit(
                ensure_project_checkout,
                str(tmp_path),
                target,
                git=git,
                github_client=github,
                unattended=stop_chat,
            )
            chat_checkout = chat.result(timeout=2)
            assert chat_checkout != checkout
            assert git.remote_url(chat_checkout, "origin") == chat_origin
            github.clone_repository.assert_called_once()
            release_worktree.set()
            assert coding.result(timeout=5) == str(checkout)
        finally:
            release_worktree.set()
            stop_chat.set()

    assert (checkout / "draft.md").read_text() == "uncommitted work"
    assert git.branch_tracks_repository(checkout, "issue-42", "owner/Tools")


def test_chat_does_not_reuse_a_linked_worktree_with_the_matching_origin(
    tmp_path, monkeypatch, clone_seed
):
    origin = "https://codeberg.org/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git = GitHelper()
    checkout = tmp_path / "base"
    git.clone_repository(origin, checkout)
    linked = tmp_path / "owner_repo"
    subprocess.run(["git", "worktree", "add", "-b", "draft", str(linked)], cwd=checkout, check=True)
    (linked / "README.md").write_text("unpublished work")

    shared = ensure_project_checkout(
        str(tmp_path),
        git.resolve_repository(origin),
        git=git,
        github_client=MagicMock(spec=GitHubClient),
        unattended=Event(),
    )

    assert shared != linked
    assert (shared / "README.md").read_text() == "project files"
    assert (linked / "README.md").read_text() == "unpublished work"


@pytest.mark.parametrize("locked_before", [False, True])
def test_chat_reuses_a_checkout_in_a_read_only_work_directory(
    tmp_path, monkeypatch, clone_seed, locked_before
):
    if os.geteuid() == 0:
        pytest.skip("root can write through filesystem permission bits")
    origin = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git = GitHelper()
    target = git.resolve_repository("owner/repo")
    assert target is not None
    workdir = tmp_path / "work"
    workdir.mkdir()
    shared = workdir / "owner_repo"
    github = MagicMock(spec=GitHubClient)
    github.clone_repository.side_effect = lambda _, dest, **kw: git.clone_repository(
        origin, dest, **kw
    )
    if locked_before:
        shared = ensure_project_checkout(
            str(workdir), target, git=git, github_client=github, unattended=Event()
        )
        github.reset_mock()
    else:
        git.clone_repository(origin, shared)

    with ExitStack() as permissions:
        for path in [*workdir.rglob("*"), workdir]:
            mode = path.stat().st_mode
            permissions.callback(path.chmod, mode)
            path.chmod(mode & ~0o222)
        assert (
            ensure_project_checkout(
                str(workdir), target, git=git, github_client=github, unattended=Event()
            )
            == shared
        )
    github.clone_repository.assert_not_called()


def test_chat_preserves_a_checkout_created_by_another_git_clone(tmp_path, monkeypatch, clone_seed):
    origin = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git = GitHelper()
    target = git.resolve_repository("owner/repo")
    assert target is not None
    github = MagicMock(spec=GitHubClient)

    def clone(_repo, destination, **kwargs):
        git.clone_repository(origin, destination)
        (destination / "draft.md").write_text("unpublished work")
        git.clone_repository(origin, destination, **kwargs)

    github.clone_repository.side_effect = clone
    with pytest.raises(RuntimeError, match="not an empty directory") as error:
        ensure_project_checkout(
            str(tmp_path), target, git=git, github_client=github, unattended=Event()
        )
    checkout = github.clone_repository.call_args.args[1]
    assert f"Inspect {checkout} and move it aside before retrying" in str(error.value)
    assert git.repository_matches(checkout, target)
    assert (checkout / "draft.md").read_text() == "unpublished work"


def test_chat_does_not_reuse_a_checkout_about_to_be_removed_by_cancelled_clone(
    tmp_path, monkeypatch, clone_seed
):
    origin = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    writer_git, reader_git = GitHelper(), GitHelper()
    target = writer_git.resolve_repository("owner/repo")
    assert target is not None
    github = MagicMock(spec=GitHubClient)
    cloned, cancel = Event(), Event()

    def clone(_repo, path, **kwargs):
        writer_git.clone_repository(origin, path, **kwargs)
        cloned.set()
        assert cancel.wait(10)

    github.clone_repository.side_effect = clone
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(
            ensure_project_checkout,
            str(tmp_path),
            target,
            git=writer_git,
            github_client=github,
            unattended=cancel,
        )
        matches = reader_git.repository_matches

        def cancel_after_origin_proof(path, expected):
            result = matches(path, expected)
            if result:
                cancel.set()
                with pytest.raises(RuntimeError, match="server is stopping"):
                    writer.result(timeout=5)
                assert not path.exists()
            return result

        monkeypatch.setattr(reader_git, "repository_matches", cancel_after_origin_proof)
        try:
            assert cloned.wait(5)
            with pytest.raises(RuntimeError, match="owner/repo is busy; retry"):
                ensure_project_checkout(
                    str(tmp_path), target, git=reader_git, github_client=github, unattended=Event()
                )
        finally:
            cancel.set()
        with pytest.raises(RuntimeError, match="server is stopping"):
            writer.result(timeout=5)

    assert not github.clone_repository.call_args.args[1].exists()
    github.clone_repository.assert_called_once()


@pytest.mark.parametrize("coding", [False, True], ids=["chat", "coding"])
def test_chat_and_coding_refuse_a_checkout_left_by_an_interrupted_clone(
    tmp_path, monkeypatch, clone_seed, coding
):
    origin = "https://github.com/owner/tools_42.git"
    coding_origin = "https://github.com/owner/Tools.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{clone_seed}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", coding_origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    child_code = """
import os
import subprocess
import sys
from threading import Event
from workdash.git import GitHelper
from workdash.github_client import GitHubClient
from test_repo_worktree import make_issue
from workdash.repo_worktree import ensure_project_checkout, ensure_worktree

workdir, origin, mode = sys.argv[1:]
git, github = GitHelper(), GitHubClient()
def clone(repo, destination, *, unattended=None, config=None):
    subprocess.run(['git', 'clone', '--no-checkout', origin, str(destination)], check=True)
    print(destination, flush=True)
    os._exit(23)

github.clone_repository = clone
if mode == 'coding':
    ensure_worktree(workdir, make_issue(1, 'owner/tools_42'), git=git, github_client=github)
else:
    ensure_project_checkout(workdir, git.resolve_repository('owner/tools_42'), git=git,
                            github_client=github, unattended=Event())
"""
    stopped = subprocess.run(
        [sys.executable, "-c", child_code, str(tmp_path), origin, "coding" if coding else "chat"],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert stopped.returncode == 23, stopped.stderr
    git = GitHelper()
    target = git.resolve_repository("owner/tools_42")
    assert target is not None
    checkout = Path(stopped.stdout.strip())
    assert git.repository_matches(checkout, target)
    assert not (checkout / "README.md").exists()

    github = MagicMock(spec=GitHubClient)
    with pytest.raises(RuntimeError, match="incomplete checkout"):
        ensure_project_checkout(
            str(tmp_path), target, git=git, github_client=github, unattended=Event()
        )
    with pytest.raises(RuntimeError, match="incomplete checkout"):
        ensure_worktree(
            str(tmp_path), make_issue(1, "owner/tools_42"), git=git, github_client=github
        )
    github.clone_repository.assert_not_called()
    alias = tmp_path / "owner_Tools_42"
    if not coding and not alias.exists():
        subprocess.run(["git", "-C", str(clone_seed), "branch", "issue-42"], check=True)
        git.clone_repository(coding_origin, tmp_path / "owner_tools")
        assert ensure_worktree(str(tmp_path), make_issue(42, "owner/Tools"), git=git) == str(alias)
        with pytest.raises(RuntimeError, match="incomplete checkout"):
            ensure_project_checkout(
                str(tmp_path), target, git=git, github_client=github, unattended=Event()
            )
    assert git.repository_matches(checkout, target)
    assert not (checkout / "README.md").exists()

    checkout.rename(tmp_path / "interrupted")
    github.clone_repository.side_effect = lambda _, dest: git.clone_repository(origin, dest)
    worktree = Path(
        ensure_worktree(
            str(tmp_path), make_issue(1, "owner/tools_42"), git=git, github_client=github
        )
    )
    assert (worktree / "README.md").read_text() == "project files"
    assert (
        ensure_project_checkout(
            str(tmp_path), target, git=git, github_client=github, unattended=Event()
        )
        == tmp_path / "owner_tools_42"
    )


def test_chat_can_retry_an_external_clone_and_preserve_its_linked_worktree(
    tmp_path, monkeypatch, clone_seed
):
    origin = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    workdir = str(tmp_path / "work")
    child_code = """
import subprocess
import sys
from test_repo_worktree import make_issue
from workdash.git import GitHelper
from workdash.github_client import GitHubClient
from workdash.repo_worktree import ensure_worktree

workdir, origin = sys.argv[1:]
git, github = GitHelper(), GitHubClient()
def clone(repo, destination):
    print('clone reserved', flush=True)
    assert sys.stdin.readline() == 'release\\n'
    git.clone_repository(origin, destination)

github.clone_repository = clone
worktree = ensure_worktree(workdir, make_issue(1), git=git, github_client=github)
subprocess.run(['git', '-C', worktree, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                'commit', '--allow-empty', '-qm', 'unpublished'], check=True)
"""
    git, github = GitHelper(), GitHubClient()
    target = git.resolve_repository("owner/repo")
    assert target is not None
    clone = MagicMock(side_effect=AssertionError("chat must reuse the other dashboard's clone"))
    monkeypatch.setattr(github, "clone_repository", clone)
    stop = Event()
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        subprocess.Popen(
            [sys.executable, "-c", child_code, workdir, origin],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as child,
    ):
        try:
            assert select([child.stdout], [], [], 5)[0], "child did not reach the clone"
            assert child.stdout.readline().strip() == "clone reserved"
            chat = pool.submit(
                ensure_project_checkout,
                workdir,
                target,
                git=git,
                github_client=github,
                unattended=stop,
            )
            with pytest.raises(RuntimeError, match="owner/repo is busy; retry"):
                chat.result(timeout=2)
            assert not (Path(workdir) / ".workdash-chat").exists()
            _, stderr = child.communicate("release\n", timeout=5)
            assert child.returncode == 0, stderr
            assert (
                ensure_project_checkout(
                    workdir, target, git=git, github_client=github, unattended=stop
                )
                == Path(workdir) / "owner_repo"
            )
        finally:
            stop.set()
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    clone.assert_not_called()
    assert (
        subprocess.check_output(
            ["git", "-C", str(Path(workdir) / "owner_repo_1"), "log", "-1", "--format=%s"],
            text=True,
        ).strip()
        == "unpublished"
    )


def test_branch_lookup_excludes_the_shared_checkout(tmp_path, monkeypatch, clone_seed):
    origin = "https://github.com/fork/repo"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    shared = tmp_path / "fork_repo"
    subprocess.run(["git", "clone", "-q", origin, str(shared)], check=True)

    git = GitHelper()
    assert git.branch_tracks_repository(shared, "main", "fork/repo")
    assert existing_worktree_for_branch(str(tmp_path), "fork/repo", "main", git=git) is None


@pytest.mark.parametrize(
    ("branch", "shared_branch"),
    [("main", "main"), ("main", "shared-work"), ("feature", "shared-work")],
)
def test_fork_pr_only_isolates_the_default_branch(
    tmp_path, clone_seed, fork_remotes, monkeypatch, branch, shared_branch
):
    origin, _, shared = fork_remotes
    if shared_branch == "feature":
        _run_git(shared, "switch", "feature")
    elif shared_branch == "shared-work":
        _run_git(shared, "switch", "-c", shared_branch)
    if branch == "main":
        _run_git(shared, "commit", "--allow-empty", "-m", "unpublished")
    draft = shared / "draft.txt"
    draft.write_text("local work")

    git = GitHelper()
    shared_head = git.get_head_sha(shared)
    shared_refs = _run_git(shared, "for-each-ref")
    _run_git(clone_seed, "switch", branch)
    _run_git(clone_seed, "commit", "--allow-empty", "-m", "published PR update")
    _run_git(clone_seed, "push", str(origin), branch)
    published = _run_git(origin, "rev-parse", branch)
    pr = make_linked_pr(50, 42)
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = (branch, "fork/repo")

    if branch == "feature":
        real_run = subprocess.run

        def run_without_head_query(command, *args, **kwargs):
            assert command != ["git", "ls-remote", "--symref", "origin", "HEAD"]
            return real_run(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run_without_head_query)

    path = Path(ensure_worktree(str(tmp_path), pr, git=git, github_client=github))

    assert path == (
        tmp_path / ".workdash-pr" / "owner_repo_50"
        if branch == "main"
        else worktree_path(str(tmp_path), "fork/repo", 42)
    )
    common_dir = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    assert (_run_git(path, *common_dir) == _run_git(shared, *common_dir)) == (branch == "feature")
    assert git.get_current_branch(path) == branch
    assert git.get_head_sha(path) == published != shared_head
    assert git.get_current_branch(shared) == ("main" if branch == "feature" else shared_branch)
    assert draft.read_text() == "local work"
    if branch == "main":
        assert git.get_head_sha(shared) == shared_head
        assert _run_git(shared, "for-each-ref") == shared_refs
    if shared_branch == "shared-work":
        _run_git(shared, "switch", "main")


def test_fork_pr_clones_and_fetches_with_checkout_scoped_config(tmp_path, fork_remotes):
    origin, upstream, shared = fork_remotes
    checkout = tmp_path / ".workdash-pr" / "owner_repo_50"
    config = tmp_path / "gitconfig"
    scoped = tmp_path / "upstream-config"
    for remote, url in (
        (origin, GitHelper().remote_url(shared, "origin")),
        (upstream, "https://github.com/owner/repo.git"),
    ):
        rewrite = f"url.{remote}.insteadOf"
        _run_git(tmp_path, "config", "--file", str(config), "--unset", rewrite)
        _run_git(tmp_path, "config", "--file", str(scoped), "--add", rewrite, url)
    _run_git(
        tmp_path, "config", "--file", str(config), f"includeIf.gitdir:{checkout}/.path", str(scoped)
    )
    pr = make_linked_pr(50, 42)
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("main", "fork/repo")

    assert ensure_worktree(str(tmp_path), pr, github_client=github) == str(checkout)
    assert _run_git(checkout, "rev-parse", "upstream/main") == _run_git(
        upstream, "rev-parse", "main"
    )


@pytest.mark.parametrize("fail", [False, True])
def test_fork_pr_readers_refuse_a_clone_before_it_is_ready(tmp_path, fork_remotes, fail):
    git = GitHelper()
    issue, pr, head = make_issue(), make_linked_pr(50, 42), ("main", "fork/repo")
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = head
    checkout = tmp_path / ".workdash-pr" / "owner_repo_50"
    fetch = git.fetch_remote

    def fetch_upstream(path, remote):
        assert path == checkout and remote == "upstream"
        assert git.branch_tracks_repository(path, *head)
        with pytest.raises(CheckoutCloneInProgress):
            existing_worktree_path(str(tmp_path), pr, git=git)
        with pytest.raises(CheckoutCloneInProgress):
            select_pull_request_checkout(str(tmp_path), issue, pr, head, explicit=True, git=git)
        if fail:
            # Simulate the clone no longer being owned by this attempt at cleanup time.
            _run_git(path, "config", "--unset", "workdash.cloneAttempt")
            raise RuntimeError("upstream failed")
        fetch(path, remote)

    git.fetch_remote = fetch_upstream
    if fail:
        with pytest.raises(RuntimeError, match="upstream failed"):
            ensure_worktree(str(tmp_path), pr, git=git, github_client=github)
        assert git.branch_tracks_repository(checkout, *head)
        with pytest.raises(RuntimeError, match="incomplete checkout"):
            existing_worktree_path(str(tmp_path), pr, git=git)
        with pytest.raises(RuntimeError, match="incomplete checkout"):
            select_pull_request_checkout(str(tmp_path), issue, pr, head, explicit=True, git=git)
    else:
        assert ensure_worktree(str(tmp_path), pr, git=git, github_client=github) == str(checkout)
        assert existing_worktree_path(str(tmp_path), pr, git=git) == checkout


def test_standalone_fork_pr_checkout_publishes_pulls_and_reopens(tmp_path, fork_remotes):
    origin, upstream, shared = fork_remotes
    git = GitHelper()
    upstream_head = git.get_head_sha(upstream)
    issue, pr, head = make_issue(), make_linked_pr(50, 42), ("main", "fork/repo")
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = head

    path = Path(ensure_worktree(str(tmp_path), pr, git=git, github_client=github))
    published = git.get_head_sha(path)
    assert git.get_upstream(path) == "origin/main"
    assert git.remote_url(path, "origin") == git.remote_url(shared, "origin")
    assert git.remote_repo(path, "upstream") == "owner/repo"

    _run_git(path, "commit", "--allow-empty", "-m", "PR work")
    pushed = git.get_head_sha(path)
    _run_git(path, "push")
    assert git.get_head_sha(origin) == pushed
    assert git.get_head_sha(upstream) == upstream_head
    _run_git(path, "reset", "--hard", published)
    _run_git(path, "pull", "--ff-only")
    assert git.get_head_sha(path) == pushed

    assert existing_worktree_path(str(tmp_path), pr, git=git) == path
    fork_issue = make_issue(42, "fork/repo")
    assert existing_worktree_path(str(tmp_path), fork_issue, git=git) is None
    _run_git(origin, "branch", "issue-42")
    issue_checkout = Path(ensure_worktree(str(tmp_path), fork_issue, git=git, github_client=github))
    assert issue_checkout != path
    assert git.branch_tracks_repository(issue_checkout, "issue-42", "fork/repo")
    resumed = select_pull_request_checkout(str(tmp_path), issue, pr, head, explicit=True, git=git)
    assert resumed.prepare(github_client=github) == str(path)
    with ExitStack() as pinned:
        candidate, fd = existing_worktree_path(str(tmp_path), pr, pinned=pinned, git=git)
        assert candidate == path
        assert Path(f"/dev/fd/{fd}").samefile(path)
    _run_git(path, "branch", "--unset-upstream")
    assert existing_worktree_path(str(tmp_path), pr, git=git) is None


def test_resumed_default_fork_checkout_leaves_issue_path_available(tmp_path, fork_remotes):
    _, upstream, _ = fork_remotes
    git = GitHelper()
    issue, pr, head = make_issue(), make_linked_pr(50, 42), ("main", "fork/repo")
    github = MagicMock(spec=GitHubClient)
    canonical = worktree_path(str(tmp_path), issue.repo, issue.number)
    fork_path = tmp_path / ".workdash-pr" / "owner_repo_50"

    resumed = select_pull_request_checkout(str(tmp_path), issue, pr, head, explicit=True, git=git)
    assert resumed.path == canonical
    assert resumed.claim_paths == (canonical, fork_path)
    assert resumed.prepare(github_client=github) == str(fork_path)
    resumed.verify()
    assert resumed.path == fork_path
    assert not canonical.exists()
    published = git.get_head_sha(fork_path)
    assert not resumed.has_unpublished_work(published, allow_behind=False)
    (fork_path / "draft.txt").write_text("unpublished work")
    assert resumed.has_unpublished_work(published, allow_behind=False)

    # Normal review and terminal both prepare the PR through ensure_worktree.
    assert (
        existing_worktree_path(str(tmp_path), make_pr(pr.number, "Owner/Repo"), git=git)
        == fork_path
    )
    assert ensure_worktree(str(tmp_path), pr, git=git, github_client=github) == str(fork_path)
    assert fork_path in resumed.claim_paths

    replacement = make_linked_pr(51, 42)
    different_fork_head = ("feature", "fork/repo")
    selection = select_pull_request_checkout(
        str(tmp_path), issue, replacement, different_fork_head, explicit=True, git=git
    )
    assert selection.path == canonical

    _run_git(upstream, "branch", "issue-42")
    _run_git(tmp_path, "clone", "https://github.com/owner/repo.git", str(tmp_path / "owner_repo"))
    assert ensure_worktree(str(tmp_path), issue, git=git, github_client=github) == str(canonical)
    assert existing_worktree_path(str(tmp_path), pr, git=git) == fork_path
    assert ensure_worktree(str(tmp_path), pr, git=git, github_client=github) == str(fork_path)
    with ExitStack() as pinned:
        candidate, fd = existing_worktree_path(str(tmp_path), pr, pinned=pinned, git=git)
        assert candidate == fork_path
        assert Path(f"/dev/fd/{fd}").samefile(fork_path)

    selection = select_pull_request_checkout(
        str(tmp_path), issue, replacement, ("issue-42", "owner/repo"), explicit=True, git=git
    )
    assert selection.prepare(github_client=github) == str(canonical)
    resumed = select_pull_request_checkout(str(tmp_path), issue, pr, head, explicit=True, git=git)
    assert resumed.path == fork_path
    assert resumed.prepare(github_client=github) == str(fork_path)
    assert (fork_path / "draft.txt").read_text() == "unpublished work"

    _run_git(canonical, "remote", "add", "fork", "ssh://git@ssh.github.com:443/Fork/Repo.git")
    _run_git(canonical, "fetch", "fork")
    _run_git(canonical, "branch", "--set-upstream-to=fork/main")
    resumed = select_pull_request_checkout(str(tmp_path), issue, pr, head, explicit=True, git=git)
    assert resumed.path == canonical
    assert resumed.claim_paths == (canonical, fork_path)

    pr_worktree = worktree_path(str(tmp_path), pr.repo, pr.number)
    _run_git(
        canonical, "worktree", "add", "--track", "-b", "feature", str(pr_worktree), "origin/feature"
    )
    assert existing_worktree_path(str(tmp_path), pr, git=git) == pr_worktree
    assert ensure_worktree(str(tmp_path), pr, git=git, github_client=github) == str(pr_worktree)
    _run_git(canonical, "worktree", "remove", str(pr_worktree))
    assert existing_worktree_path(str(tmp_path), pr, git=git) == fork_path
    _run_git(fork_path, "branch", "--unset-upstream")
    assert existing_worktree_path(str(tmp_path), pr, git=git) == canonical


def test_fork_pr_does_not_infer_pr_ownership_from_a_fork_checkout(tmp_path, fork_remotes):
    _, _, shared = fork_remotes
    issue, pr, head = make_issue(), make_linked_pr(50, 42), ("main", "fork/repo")
    git = GitHelper()
    checkout = worktree_path(str(tmp_path), "fork/repo", pr.number)
    _run_git(tmp_path, "clone", git.remote_url(shared, "origin"), str(checkout))
    git.ensure_upstream_remote(checkout, pr.repo)

    assert existing_worktree_path(str(tmp_path), pr, git=git) is None
    resumed = select_pull_request_checkout(str(tmp_path), issue, pr, head, explicit=True, git=git)
    assert resumed.path == worktree_path(str(tmp_path), issue.repo, issue.number)
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = head
    assert ensure_worktree(str(tmp_path), pr, git=git, github_client=github) == str(
        tmp_path / ".workdash-pr" / "owner_repo_50"
    )
    assert git.branch_tracks_repository(checkout, *head)


@pytest.mark.parametrize("resume", [False, True], ids=["ensure", "resume"])
def test_fork_pr_rejects_occupied_linked_path_before_fetching(tmp_path, fork_remotes, resume):
    origin, _, shared = fork_remotes
    _run_git(origin, "branch", "newly-published")
    refs = _run_git(shared, "for-each-ref")
    git = GitHelper()
    issue, pr, head = make_issue(), make_linked_pr(50, 42), ("feature", "fork/repo")
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = head
    workdir = str(tmp_path)
    checkout = worktree_path(workdir, issue.repo if resume else head[1], issue.number)
    checkout.symlink_to(tmp_path / "missing")

    with pytest.raises(RuntimeError, match="belongs to a different repository") as error:
        if resume:
            selection = select_pull_request_checkout(
                workdir, issue, pr, head, explicit=True, git=git
            )
            selection.prepare(github_client=github)
        else:
            ensure_worktree(workdir, pr, git=git, github_client=github)

    assert str(checkout) in str(error.value)
    assert _run_git(shared, "for-each-ref") == refs


def test_fork_pr_isolates_new_default_already_checked_out_when_old_default_still_exists(
    tmp_path, fork_remotes
):
    origin, _, shared = fork_remotes
    _run_git(origin, "symbolic-ref", "HEAD", "refs/heads/feature")
    _run_git(shared, "switch", "feature")
    assert _run_git(shared, "rev-parse", "--abbrev-ref", "origin/HEAD") == "origin/main"
    _run_git(shared, "commit", "--allow-empty", "-m", "local work")
    git = GitHelper()
    shared_head = git.get_head_sha(shared)
    pr = make_linked_pr(50, 42)
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = ("feature", "fork/repo")

    checkout = Path(ensure_worktree(str(tmp_path), pr, git=git, github_client=github))

    assert checkout == tmp_path / ".workdash-pr" / "owner_repo_50"
    assert git.branch_tracks_repository(checkout, "feature", "fork/repo")
    assert git.get_head_sha(checkout) == _run_git(origin, "rev-parse", "feature")
    assert git.get_current_branch(shared) == "feature"
    assert git.get_head_sha(shared) == shared_head


@pytest.mark.parametrize(
    ("cached_head", "branch"), [("missing", "feature"), ("stale", "feature"), ("stale", "main")]
)
def test_fork_pr_isolates_either_default(tmp_path, fork_remotes, cached_head, branch):
    origin, _, shared = fork_remotes
    _run_git(origin, "symbolic-ref", "HEAD", "refs/heads/feature")
    _run_git(shared, "branch", "feature", "origin/feature")
    _run_git(shared, "update-ref", "-d", "refs/remotes/origin/feature")
    if cached_head == "missing":
        _run_git(shared, "remote", "set-head", "origin", "--delete")
    elif branch == "feature":
        _run_git(origin, "update-ref", "-d", "refs/heads/main")
        assert _run_git(shared, "rev-parse", "--abbrev-ref", "origin/HEAD") == "origin/main"
    git = GitHelper()
    shared_head = git.get_head_sha(shared)
    shared_refs = _run_git(shared, "for-each-ref")
    pr = make_pr(50)
    github = MagicMock(spec=GitHubClient)
    github.fetch_worktree_head.return_value = (branch, "fork/repo")

    path = Path(ensure_worktree(str(tmp_path), pr, git=git, github_client=github))

    assert git.branch_tracks_repository(path, branch, "fork/repo")
    assert (path / ".git").is_dir()
    assert git.get_current_branch(shared) == "main"
    assert git.get_head_sha(shared) == shared_head
    if (cached_head, branch) == ("stale", "feature"):
        assert _run_git(shared, "for-each-ref", "refs/remotes/origin/main") == ""
        assert _run_git(shared, "rev-parse", "origin/feature") == git.get_head_sha(origin)
    else:
        assert _run_git(shared, "for-each-ref") == shared_refs


@pytest.fixture
def fork_remotes(tmp_path, monkeypatch, clone_seed):
    origin, upstream, shared = (
        tmp_path / name for name in ("fork.git", "upstream.git", "fork_repo")
    )
    url = "ssh://git@ssh.github.com:443/Fork/Repo.git"
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[url "{origin}"]\n\tinsteadOf = {url}\n'
        f'[url "{upstream}"]\n\tinsteadOf = https://github.com/owner/repo.git\n'
        "[user]\n\tname = Test\n\temail = test@example.com\n"
    )
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    _run_git(clone_seed, "branch", "feature")
    for remote in (origin, upstream):
        _run_git(tmp_path, "clone", "--bare", str(clone_seed), str(remote))
    _run_git(tmp_path, "clone", url, str(shared))
    return origin, upstream, shared


def _run_git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.parametrize(
    "origin, edited_origin",
    [
        (
            "https://alice@git.example:8443/group/owner/repo.git",
            "ssh://git@git.example:8443/group/owner/repo",
        ),
        (
            "ssh://git@git.example:8443/group/owner/repo.git",
            "https://git.example:8443/group/owner/repo",
        ),
        (
            "https://oauth2@git.example:8443/group/owner/repo.git",
            "https://git.example:8443/group/owner/repo.git",
        ),
    ],
    ids=["authenticated-https-to-ssh", "ssh-to-https", "https-to-credential-helper"],
)
def test_only_existing_todo_reuses_a_cached_checkout_after_an_origin_edit(
    tmp_path, monkeypatch, clone_seed, origin, edited_origin
):
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    workdir = str(tmp_path / "work")
    git = GitHelper()
    target = git.resolve_repository(origin)
    assert target is not None
    github = MagicMock(spec=GitHubClient)

    assert existing_worktree_for_branch(workdir, origin, "draft", git=git) is None
    assert not Path(workdir).exists()
    shared = ensure_project_checkout(
        workdir, target, git=git, github_client=github, unattended=Event()
    )
    linked = Path(workdir) / "owner_repo_todo_110"
    subprocess.run(["git", "worktree", "add", "-qb", "draft", str(linked)], cwd=shared, check=True)
    assert existing_worktree_for_branch(workdir, origin, "draft", git=git) == linked
    subprocess.run(["git", "remote", "set-url", "origin", edited_origin], cwd=shared, check=True)

    assert existing_worktree_for_branch(workdir, origin, "draft", git=git) is None
    (linked / "draft.md").write_text("unpublished Todo work")
    todo = make_targeted_todo(target=origin)
    assert ensure_worktree(workdir, todo, git=git, github_client=github) == str(linked)
    assert (linked / "draft.md").read_text() == "unpublished Todo work"
    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        ensure_project_checkout(workdir, target, git=git, github_client=github, unattended=Event())


@pytest.mark.parametrize(
    "edited_origin",
    [
        "https://git.example/team/repo",
        "https://git.example:443/team/repo.git",
    ],
    ids=["distinct-literal-path", "distinct-explicit-port"],
)
def test_retargeted_todo_does_not_reuse_distinct_self_hosted_https_coordinates(
    tmp_path, monkeypatch, clone_seed, edited_origin
):
    origin = "https://oauth2@git.example/team/repo.git"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git = GitHelper()
    todo = make_targeted_todo(target=origin)
    worktree = Path(ensure_worktree(str(tmp_path), todo, git=git))
    (worktree / "draft.md").write_text("unpublished Todo work")

    todo.todo_target = edited_origin
    assert existing_worktree_path(str(tmp_path), todo, git=git) is None
    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        ensure_worktree(str(tmp_path), todo, git=git)
    assert git.remote_url(worktree, "origin") == origin
    assert (worktree / "draft.md").read_text() == "unpublished Todo work"


@pytest.mark.parametrize(
    "legacy_repo",
    [None, "Owner/Repo", "other/repo"],
    ids=["new-checkout", "mixed-case-legacy", "mixed-case-other-repo"],
)
def test_github_case_variants_share_chat_and_coding_checkout(
    tmp_path, monkeypatch, clone_seed, legacy_repo
):
    workdir = str(tmp_path / "work")
    origin = "https://github.com/Owner/Repo"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    legacy = Path(workdir) / "Owner_Repo"
    git = GitHelper()
    github = MagicMock(spec=GitHubClient)

    def clone(_repo, path, **kwargs):
        git.clone_repository(origin, path, **kwargs)

    github.clone_repository.side_effect = clone
    if legacy_repo is not None:
        clone(None, legacy)
        subprocess.run(
            ["git", "remote", "set-url", "origin", f"https://github.com/{legacy_repo}"],
            cwd=legacy,
            check=True,
        )
        (legacy / "notes.txt").write_text("local notes")

    checkouts = [
        ensure_project_checkout(
            workdir,
            git.resolve_repository(project),
            git=git,
            github_client=github,
            unattended=Event(),
        )
        for project in ("OWNER/Repo", "owner/repo")
    ]
    assert checkouts[0] == checkouts[1]
    if legacy_repo == "Owner/Repo":
        assert checkouts[0] == legacy
    else:
        assert checkouts[0].is_relative_to(Path(workdir) / ".workdash-chat")
        assert checkouts[0].name == "owner_repo"

    worktree = Path(ensure_worktree(workdir, make_issue(1), git=git, github_client=github))
    assert git.branch_tracks_repository(worktree, "issue-1", "owner/repo")
    assert existing_worktree_for_branch(workdir, "Owner/REPO", "issue-1", git=git) == worktree
    assert github.clone_repository.call_count == (0 if legacy_repo == "Owner/Repo" else 1)
    if legacy_repo is not None:
        assert (legacy / "notes.txt").read_text() == "local notes"
        assert (
            subprocess.check_output(
                ["git", "config", "--local", "--get", "remote.origin.url"], cwd=legacy, text=True
            ).strip()
            == f"https://github.com/{legacy_repo}"
        )


@pytest.mark.parametrize(
    "coding_first, mirror",
    [
        pytest.param(True, False, id="coding-first"),
        pytest.param(False, False, id="chat-first"),
        pytest.param(True, True, id="mirror-todo-first"),
        pytest.param(False, True, id="mirror-chat-first"),
    ],
)
def test_chat_reuses_the_ordinary_checkout_without_blocking_ordinary_work(
    tmp_path, monkeypatch, clone_seed, coding_first, mirror
):
    workdir = str(tmp_path / "work")
    project = "https://codeberg.org/owner/repo.git" if mirror else "owner/repo"
    origin = project if mirror else "https://github.com/owner/repo"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    git = GitHelper()
    github = GitHubClient()
    first_clone_started, finish_first_clone = Event(), Event()
    chat_stop = Event()
    clones = []

    def clone(repo, target, *, unattended=None, config=None):
        coding = unattended is None
        clones.append("coding" if coding else "chat")
        subprocess.run(
            ["git", "clone", "-q", *(["--config", config] if config else []), origin, str(target)],
            check=True,
        )
        if coding == coding_first:
            first_clone_started.set()
            assert finish_first_clone.wait(10)
        (target / "local.md").write_text("coding" if coding else "chat")

    monkeypatch.setattr(git if mirror else github, "clone_repository", clone)
    target = git.resolve_repository(project)
    assert target is not None

    def prepare_chat():
        return ensure_project_checkout(
            workdir,
            target,
            git=git,
            github_client=github,
            unattended=chat_stop,
        )

    item = make_targeted_todo(target=project) if mirror else make_issue(1)

    def prepare_code():
        return Path(ensure_worktree(workdir, item, git=git, github_client=github))

    first, second = (prepare_code, prepare_chat) if coding_first else (prepare_chat, prepare_code)
    with ThreadPoolExecutor(max_workers=2) as pool:
        blocked = pool.submit(first)
        try:
            assert first_clone_started.wait(5)
            overlapping = pool.submit(second)
            with pytest.raises(RuntimeError, match="(busy|in progress).*retry"):
                overlapping.result(timeout=2)
            finish_first_clone.set()
            if coding_first:
                worktree = blocked.result(timeout=5)
                base = prepare_chat()
            else:
                base = blocked.result(timeout=5)
                worktree = prepare_code()
        finally:
            finish_first_clone.set()
            chat_stop.set()

    assert clones == (["coding"] if coding_first else ["chat"])
    legacy = Path(workdir) / "owner_repo"
    if coding_first:
        assert base == legacy
    else:
        assert not legacy.exists()
        assert base.is_relative_to(Path(workdir) / ".workdash-chat")
    assert git.repository_matches(base, project)
    assert (base / "local.md").read_text() == ("coding" if coding_first else "chat")
    assert (worktree / "README.md").read_text() == "project files"
    assert (
        existing_worktree_for_branch(
            workdir, project, f"wt-{item.number}" if mirror else "issue-1", git=git
        )
        == worktree
    )


@pytest.mark.parametrize("warm", [True, False], ids=["cached-chat", "cold-chat"])
def test_chat_can_open_while_another_host_downloads_a_same_named_repo(
    tmp_path, monkeypatch, clone_seed, warm
):
    codeberg = "https://codeberg.org/owner/repo.git"
    gitlab = "https://gitlab.com/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", codeberg)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{clone_seed}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", gitlab)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git = GitHelper()
    github = MagicMock(spec=GitHubClient)
    workdir = str(tmp_path / "work")
    started, release = Event(), Event()
    real_clone = git.clone_repository

    def clone(url, destination, **kwargs):
        real_clone(url, destination, **kwargs)
        if url == gitlab:
            started.set()
            assert release.wait(5)

    def chat(url):
        return ensure_project_checkout(
            workdir, git.resolve_repository(url), git=git, github_client=github, unattended=Event()
        )

    cached = chat(codeberg) if warm else None
    if cached is not None:
        (cached / "draft.md").write_text("Chat work")
    monkeypatch.setattr(git, "clone_repository", clone)
    with ThreadPoolExecutor(max_workers=2) as pool:
        coding = pool.submit(ensure_worktree, workdir, make_targeted_todo(target=gitlab), git=git)
        try:
            assert started.wait(5)
            with pytest.raises(RuntimeError, match="busy.*retry"):
                pool.submit(chat, gitlab).result(timeout=2)
            checkout = pool.submit(chat, codeberg).result(timeout=2)
            assert git.remote_url(checkout, "origin") == codeberg
            if cached is not None:
                assert checkout == cached
                assert (checkout / "draft.md").read_text() == "Chat work"
            assert not coding.done()
        finally:
            release.set()
        worktree = Path(coding.result(timeout=5))

    assert chat(codeberg) == checkout
    assert git.remote_url(chat(gitlab), "origin") == git.remote_url(worktree, "origin") == gitlab


def test_ordinary_work_can_reuse_a_checkout_while_chat_verifies_it(
    tmp_path, monkeypatch, clone_seed
):
    origin = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", origin)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    shared = tmp_path / "owner_repo"
    subprocess.run(["git", "clone", "-q", origin, str(shared)], check=True)
    git = GitHelper()
    github = MagicMock(spec=GitHubClient)
    target = git.resolve_repository("owner/repo")
    assert target is not None
    verifying, finish_verification = Event(), Event()
    remote_url = git.remote_url

    def verify(path, remote):
        verifying.set()
        assert finish_verification.wait(5)
        return remote_url(path, remote)

    monkeypatch.setattr(git, "remote_url", verify)
    with ThreadPoolExecutor(max_workers=2) as pool:
        chat = pool.submit(
            ensure_project_checkout,
            str(tmp_path),
            target,
            git=git,
            github_client=github,
            unattended=Event(),
        )
        try:
            assert verifying.wait(5)
            coding = pool.submit(
                ensure_worktree, str(tmp_path), make_issue(1), github_client=github
            )
            worktree = Path(coding.result(timeout=3))
            assert GitHelper().branch_tracks_repository(worktree, "issue-1", target.reference)
            assert not chat.done()
        finally:
            finish_verification.set()
        assert chat.result(timeout=5) == shared
    github.clone_repository.assert_not_called()


@pytest.mark.parametrize("occupied", ["main", "worktree", "branch"])
def test_targeted_todo_conflicts_never_mutate_another_repository(tmp_path, monkeypatch, occupied):
    main = tmp_path / "owner_repo"
    main.mkdir()
    main_marker = main / "work.txt"
    main_marker.write_text("another repository's work")
    candidate = tmp_path / ("owner_repo_todo_110" if occupied == "worktree" else "custom")
    candidate.mkdir()
    marker = candidate / "work.txt"
    marker.write_text("uncommitted work")
    item = make_targeted_todo()
    if occupied != "main":
        item.todo_target = "https://codeberg.org/owner/repo.git"
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command == ["git", "config", "--local", "--get", "remote.origin.url"]:
            wrong = kwargs["cwd"] == (main if occupied == "main" else candidate)
            origin = "https://gitlab.com/owner/repo" if wrong else item.todo_target
            return subprocess.CompletedProcess(command, 0, stdout=origin, stderr="")
        if command == ["git", "rev-parse", "--show-toplevel"]:
            if occupied == "main":
                return subprocess.CompletedProcess(command, 128, stdout="")
            return _git_show_toplevel(command, kwargs["cwd"])
        if command == ["git", "worktree", "list", "--porcelain"]:
            return subprocess.CompletedProcess(
                command, 0, stdout=f"worktree {candidate}\nbranch refs/heads/wt-110\n", stderr=""
            )
        raise AssertionError(f"Unexpected mutation: {command}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        ensure_worktree(str(tmp_path), item)
    assert marker.read_text() == "uncommitted work"
    assert main_marker.read_text() == "another repository's work"
    assert all(command[0] == "git" for command in calls)


@pytest.mark.parametrize(
    "repo,legacy",
    [("repo", False), ("repo", True), ("repo_42", True)],
    ids=["new-legacy-base", "existing-legacy-base", "existing-item-shaped-legacy-base"],
)
def test_url_target_clone_worktree_reuse_and_missing_default_head(
    tmp_path, monkeypatch, repo, legacy
):
    # Only the final checkout directory opts into the local transport rewrite.
    workdir = tmp_path / "workdir"
    main = workdir / f"owner_{repo}"
    config = tmp_path / "gitconfig"
    rewrite = tmp_path / "rewrite.gitconfig"
    config.write_text(f'[includeIf "gitdir:{main}/.git"]\n    path = {rewrite}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=origin, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=origin, check=True)
    (origin / "source.py").write_text("value = 42\n")
    subprocess.run(["git", "add", "."], cwd=origin, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=origin, check=True, capture_output=True)
    target = f"https://gitlab.com/group/owner/{repo}.git"
    ssh = f"git@gitlab.com:group/owner/{repo}.git"
    rewrite.write_text(f'[url "{origin}"]\n    insteadOf = {target}\n    insteadOf = {ssh}\n')
    real_run = subprocess.run
    issue_bodies = []

    def run(command, **kwargs):
        if command[:3] == ["gh", "label", "create"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if command[:3] == ["gh", "issue", "create"]:
            issue_bodies.append(command[command.index("--body") + 1])
            return subprocess.CompletedProcess(
                command, 0, stdout="https://github.com/testuser/todos/issues/110\n", stderr=""
            )
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    item = GitHubClient().create_todo(
        todo_repository="testuser/todos", text="Test todo", target=target
    )
    item.todo_target = todo_target_from_body(issue_bodies[0])
    assert item.todo_target == target
    assert display_repo(item) == f"owner/{repo}"
    if legacy:
        workdir.mkdir()
        subprocess.run(["git", "clone", "-q", ssh, str(main)], check=True)

    worktree = Path(ensure_worktree(str(workdir), item))

    assert worktree.name == f"owner_{repo}_todo_110"
    assert GitHelper().remote_url(worktree, "origin") == (ssh if legacy else target)
    assert (worktree / "source.py").read_text() == "value = 42\n"
    assert existing_worktree_path(str(workdir), item) == worktree
    assert ensure_worktree(str(workdir), item) == str(worktree)
    item.todo_target = f"https://gitlab.com/other-group/owner/{repo}.git"
    assert existing_worktree_path(str(workdir), item) is None
    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        ensure_worktree(str(workdir), item)
    assert (worktree / "source.py").read_text() == "value = 42\n"
    item.todo_target = target
    subprocess.run(
        ["git", "symbolic-ref", "--delete", "refs/remotes/origin/HEAD"], cwd=main, check=True
    )
    item.number = 111
    next_worktree = Path(ensure_worktree(str(workdir), item))
    assert (next_worktree / "source.py").read_text() == "value = 42\n"
    branch = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=next_worktree,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch.stdout.strip() == "wt-111"


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError("git"),
        subprocess.CalledProcessError(128, ["git", "clone"], stderr="repository not found"),
    ],
)
def test_url_clone_failures_have_context_and_preserve_cause(tmp_path, monkeypatch, failure):
    item = make_targeted_todo()
    item.todo_target = "https://forge.example/owner/repo.git"

    def fake_run(command, **kwargs):
        assert command[:-1] == ["git", "clone", item.todo_target]
        assert Path(command[-1]) == tmp_path / "owner_repo"
        raise failure

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(
        RuntimeError, match="Failed to clone https://forge.example/owner/repo.git"
    ) as error:
        ensure_worktree(str(tmp_path), item)
    assert error.value.__cause__ is failure
    assert not (tmp_path / ".workdash-chat").exists()


def test_github_issue_rejects_same_named_item_worktree_on_another_host(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    candidate = tmp_path / "owner_repo_42"
    subprocess.run(["git", "init", str(candidate)], check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://codeberg.org/owner/repo.git"],
        cwd=candidate,
        check=True,
    )
    (candidate / "work.txt").write_text("local work")
    real_run = subprocess.run

    def read_only_run(command, **kwargs):
        assert command == ["git", "rev-parse", "--show-toplevel"] or command == [
            "git",
            "config",
            "--local",
            "--get",
            "remote.origin.url",
        ]
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", read_only_run)
    assert existing_worktree_path(str(tmp_path), make_issue()) is None
    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        ensure_worktree(str(tmp_path), make_issue())
    assert (candidate / "work.txt").read_text() == "local work"


@pytest.mark.parametrize("existing_branch", [False, True])
def test_same_repo_pr_head_casing_does_not_configure_fork_upstream(
    tmp_path, monkeypatch, existing_branch
):
    main = tmp_path / "owner_repo"
    subprocess.run(["git", "init", str(main)], check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:owner/repo.git"], cwd=main, check=True
    )
    branch_worktree = tmp_path / "other-worktree"
    monkeypatch.setattr(
        GitHubClient, "fetch_worktree_head", lambda self, item: ("feature", "owner/repo")
    )
    monkeypatch.setattr(
        GitHelper,
        "find_worktree_for_branch",
        lambda self, path, branch: branch_worktree if existing_branch else None,
    )
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: None)
    fetches = []
    monkeypatch.setattr(
        GitHelper, "fetch_remote", lambda self, path, remote: fetches.append(remote)
    )
    monkeypatch.setattr(GitHelper, "fast_forward_default_branch", lambda self, path: None)
    monkeypatch.setattr(
        GitHelper, "ensure_upstream_remote", lambda *args: pytest.fail("unexpected fork upstream")
    )
    created = []
    monkeypatch.setattr(GitHelper, "create_worktree", lambda self, *args: created.append(args))

    result = ensure_worktree(str(tmp_path), make_pr(repo="Owner/Repo"))

    if existing_branch:
        assert result == str(branch_worktree)
        assert fetches == []
        assert created == []
    else:
        assert result == str(tmp_path / "owner_repo_42")
        assert fetches == ["origin"]
        assert created == [(main, tmp_path / "owner_repo_42", "feature", "origin/feature")]


def test_fake_git_prepares_and_reuses_review_worktree_with_merge_base(monkeypatch, tmp_path):
    from webob import Request

    from workdash import launcher
    from workdash.config import AgentConfig, WorkdashConfig
    from workdash.control import session as control

    class FakeGit:
        def __init__(self):
            self.worktrees = {}
            self.fetches = []
            self.pulls = []
            self.clones = []

        def __bool__(self):
            return False

        def worktree_proves_item(self, candidate, item, *, directory=None):
            return candidate in self.worktrees and item.number == 42

        def find_worktree_for_branch(self, main, branch):
            return next((path for path, ref in self.worktrees.items() if ref == branch), None)

        def clone_github_repository(self, repo, path, *, github_client):
            self.clones.append((repo, path))
            path.mkdir()

        def fetch_remote(self, main, remote):
            self.fetches.append(remote)

        def resolve_origin_head(self, main, *, refresh=True):
            return "origin/main"

        def get_current_branch(self, main):
            return "main"

        def fast_forward_default_branch(self, main):
            pass

        def ensure_upstream_remote(self, main, repo):
            assert repo == "owner/repo"

        def local_branch_exists(self, main, branch):
            return False

        def create_worktree(self, main, path, branch, start):
            assert branch == "feature"
            assert start == "origin/feature"
            path.mkdir()
            self.worktrees[path] = branch

        def pull_ff_only(self, path):
            self.pulls.append(path)

        def repository_matches(self, path, repo):
            return repo == "fork/repo"

        def merge_base_with_origin_default(self, path):
            assert Path(path) in self.worktrees
            return "base123"

    git = FakeGit()
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("feature", "fork/repo")
    github.fetch_launch_context.return_value = {}
    git_factory = MagicMock(return_value=git)
    monkeypatch.setattr(control, "GitHelper", git_factory)
    monkeypatch.setattr(launcher, "collect_launch_github_context", lambda item: {})
    launch = MagicMock()
    monkeypatch.setattr(control.agent_execution.executor, "launch_editor", launch)
    item = make_pr()
    item.kind = WorkItemKind.TRACKED_PR
    analysis_file = tmp_path / "analysis.md"
    analysis_file.write_text("Analysis findings")
    backend = MagicMock()
    backend.github_client = github
    backend.analyze_item.return_value = str(analysis_file)
    session = control.WorkdashSession(
        config=WorkdashConfig(
            workdir=str(tmp_path),
            agents={"pi": AgentConfig(analyze="pi")},
            editors={"code": EditorConfig(command="code --new-window {worktree}")},
        ),
        backend=backend,
        work_items=[item],
        suggestion_markers={},
        zellij_session=None,
        primary_address=("127.0.0.1", 18765),
    )

    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected process")
    )
    result = session.edit(target="owner/repo#CHECK-42", editor="code")
    path = result["cwd"]
    assert result["status"] == "launched"
    assert git.clones == [("fork/repo", tmp_path / "fork_repo")]
    assert launch.call_args.args[0] == ["code", "--new-window", str(path)]
    assert launch.call_args.kwargs["cwd"] == str(path)
    assert git.fetches == ["origin", "upstream"]
    session.zellij_session = "workdash-main"
    analysis = session.analyze(target="owner/repo#CHECK-42", agent="pi", prefer_cache=False)
    assert analysis["status"] == "generated"
    assert backend.analyze_item.call_args.kwargs == {
        "tool": "pi",
        "cwd": path,
        "zellij_session": "workdash-main",
        "group": "repo",
    }
    assert git.pulls == [Path(path)]
    assert git.fetches == ["origin", "upstream", "upstream"]
    artifacts = Path(path) / ".workdash"
    artifacts.mkdir()
    (artifacts / "PR_REVIEW.md").write_text("Review findings")
    app = make_control_app(session)
    response = Request.blank(
        "/api/items/owner/repo%23CHECK-42/files/.workdash/PR_REVIEW.md",
        environ={"REMOTE_ADDR": "127.0.0.1"},
    ).get_response(app)
    assert response.status_int == 200
    assert response.text == "Review findings"
    git_factory.assert_called_once_with()


def test_existing_local_branch_and_upstream_are_preserved(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("commit", "--allow-empty", "-m", "base")
    git("branch", "issue-42")
    git("config", "branch.issue-42.remote", "custom")
    git("config", "branch.issue-42.merge", "refs/heads/custom-branch")
    git("commit", "--allow-empty", "-m", "new default")
    original = git("rev-parse", "issue-42")

    GitHelper().create_worktree(tmp_path, tmp_path / "checkout", "issue-42", "HEAD")

    assert git("rev-parse", "issue-42") == original
    assert git("config", "branch.issue-42.remote") == "custom"
    assert git("config", "branch.issue-42.merge") == "refs/heads/custom-branch"


@pytest.mark.parametrize(
    "case",
    [
        "local",
        "local_offline",
        "remote",
        "linked",
        "fallback",
        "fallback_no_refresh",
        "fallback_offline",
        "race",
        "single_fallback",
        "single_remote",
        "single_linked",
        "single_retry",
        "stale_remote",
    ],
)
def test_issue_branch_selection_with_real_git(tmp_path, monkeypatch, case):
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    workdir = tmp_path / "work"
    main = workdir / "owner_repo"

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    git(tmp_path, "init", "--bare", str(origin))
    git(tmp_path, "init", "-b", "main", str(seed))
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.com")
    git(seed, "commit", "--allow-empty", "-m", "base")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "origin", "main")
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    workdir.mkdir()
    git(
        workdir,
        "clone",
        *(["--single-branch"] if case.startswith("single_") else []),
        str(origin),
        str(main),
    )
    git(main, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    expected = git(seed, "rev-parse", "HEAD")
    if case in {"local", "local_offline"}:
        git(main, "config", "user.name", "Test")
        git(main, "config", "user.email", "test@example.com")
        git(main, "switch", "-c", "issue-42")
        git(main, "commit", "--allow-empty", "-m", "local work")
        expected = git(main, "rev-parse", "HEAD")
        git(main, "switch", "main")
        git(main, "config", "branch.issue-42.remote", "custom")
        git(main, "config", "branch.issue-42.merge", "refs/heads/custom")
        if case == "local_offline":
            origin.rename(tmp_path / "unavailable.git")
    if case in {"remote", "single_remote"}:
        git(seed, "switch", "-c", "issue-42")
        git(seed, "commit", "--allow-empty", "-m", "remote work")
        expected = git(seed, "rev-parse", "HEAD")
        git(seed, "push", "origin", "issue-42")
    if case == "stale_remote":
        git(seed, "switch", "-c", "issue-42")
        git(seed, "commit", "--allow-empty", "-m", "deleted remote work")
        git(seed, "push", "origin", "issue-42")
        git(main, "fetch", "origin", "refs/heads/issue-42:refs/remotes/origin/issue-42")
        git(seed, "push", "origin", "--delete", "issue-42")
        git(main, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
        assert git(main, "rev-parse", "origin/issue-42") != expected
    github = MagicMock()
    if case == "race":
        git(seed, "switch", "-c", "issue-42")
        git(seed, "commit", "--allow-empty", "-m", "concurrent work")
        expected = git(seed, "rev-parse", "HEAD")

        def create_then_fail(*args):
            git(seed, "push", "origin", "issue-42")
            raise RuntimeError("link failed")

        github.create_issue_branch.side_effect = create_then_fail
    elif case == "fallback_offline":

        def go_offline(*args):
            origin.rename(tmp_path / "unavailable.git")
            raise RuntimeError("link failed")

        github.create_issue_branch.side_effect = go_offline
    elif case in {"linked", "single_linked", "single_retry", "stale_remote"}:
        github.create_issue_branch.side_effect = lambda *args: git(
            seed, "push", "origin", "main:issue-42"
        )
    elif case in {"fallback", "single_fallback"}:
        git(seed, "switch", "-c", "new-default")
        git(seed, "commit", "--allow-empty", "-m", "new default")
        expected = git(seed, "rev-parse", "HEAD")
        git(seed, "push", "origin", "new-default")
        git(origin, "symbolic-ref", "HEAD", "refs/heads/new-default")
        github.create_issue_branch.side_effect = RuntimeError("link failed")
    elif case == "fallback_no_refresh":
        git(origin, "symbolic-ref", "HEAD", "refs/heads/missing")
        assert (
            subprocess.run(
                ["git", "remote", "set-head", "origin", "--auto"],
                cwd=main,
                capture_output=True,
                text=True,
            ).returncode
            != 0
        )
        github.create_issue_branch.side_effect = RuntimeError("link failed")

    if case == "single_retry":
        with monkeypatch.context() as patch:
            patch.setattr(
                GitHelper, "create_worktree", MagicMock(side_effect=RuntimeError("setup failed"))
            )
            with pytest.raises(RuntimeError, match="setup failed"):
                ensure_worktree(str(workdir), make_issue(), github_client=github)
        git(seed, "switch", "issue-42")
        git(seed, "commit", "--allow-empty", "-m", "work after setup failed")
        git(seed, "push", "origin", "issue-42")
        expected = git(seed, "rev-parse", "HEAD")

    if case == "fallback_no_refresh":
        with pytest.raises(RuntimeError, match="Cannot determine the remote default branch"):
            ensure_worktree(str(workdir), make_issue(), github_client=github)
        return

    worktree = Path(ensure_worktree(str(workdir), make_issue(), github_client=github))
    assert git(worktree, "branch", "--show-current") == "issue-42"
    assert git(worktree, "rev-parse", "HEAD") == expected
    if case in {"local", "local_offline"}:
        assert git(main, "config", "branch.issue-42.remote") == "custom"
        assert git(main, "config", "branch.issue-42.merge") == "refs/heads/custom"
    elif case in {
        "remote",
        "linked",
        "race",
        "single_remote",
        "single_linked",
        "single_retry",
        "stale_remote",
    }:
        assert git(worktree, "config", "branch.issue-42.remote") == "origin"
        assert git(worktree, "config", "branch.issue-42.merge") == "refs/heads/issue-42"
        assert git(worktree, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-42"
    if case in {"fallback", "fallback_no_refresh", "fallback_offline", "single_fallback"}:
        assert (
            subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "@{upstream}"],
                cwd=worktree,
                capture_output=True,
            ).returncode
            != 0
        )
    if case in {"local", "local_offline", "remote", "single_remote"}:
        github.create_issue_branch.assert_not_called()
    else:
        github.create_issue_branch.assert_called_once_with("owner/repo", 42, "issue-42")
    if case == "single_fallback":
        git(seed, "commit", "--allow-empty", "-m", "later default work")
        git(seed, "push", "origin", "new-default")
        next_worktree = Path(ensure_worktree(str(workdir), make_issue(43), github_client=github))
        assert git(next_worktree, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")
        assert git(worktree, "rev-parse", "HEAD") == expected
        git(seed, "switch", "-c", "latest-default")
        git(seed, "commit", "--allow-empty", "-m", "latest default")
        git(seed, "push", "origin", "latest-default")
        git(origin, "symbolic-ref", "HEAD", "refs/heads/latest-default")
        git(seed, "push", "origin", "--delete", "new-default")
        git(main, "fetch", "origin")
        latest_worktree = Path(ensure_worktree(str(workdir), make_issue(44), github_client=github))
        assert git(latest_worktree, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")
    if case in {"remote", "linked", "single_remote", "single_linked", "single_retry"}:
        git(seed, "push", "origin", "--delete", "issue-42")
        git(main, "fetch", "--prune", "origin")
        assert git(worktree, "rev-parse", "HEAD") == expected


def test_origin_branch_lookup_does_not_treat_remote_failure_as_missing(tmp_path, monkeypatch):
    def fail(command, **kwargs):
        return subprocess.CompletedProcess(command, 128, stdout="", stderr="access denied")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="access denied"):
        GitHelper().fetch_origin_branch(tmp_path, "issue-42", missing_ok=True)


@pytest.mark.parametrize("divergent", [False, True])
def test_existing_pr_branch_fast_forwards_without_losing_local_work(
    tmp_path, monkeypatch, divergent
):
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    workdir = tmp_path / "work"
    main = workdir / "owner_repo"

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    git(tmp_path, "init", "--bare", str(origin))
    git(tmp_path, "init", "-b", "main", str(seed))
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.com")
    git(seed, "commit", "--allow-empty", "-m", "base")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "origin", "main")
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    git(seed, "switch", "-c", "feature")
    git(seed, "push", "origin", "feature")
    workdir.mkdir()
    git(workdir, "clone", str(origin), str(main))
    git(main, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    git(main, "switch", "-c", "feature")
    if divergent:
        git(main, "commit", "--allow-empty", "-m", "local work")
    local = git(main, "rev-parse", "HEAD")
    git(main, "switch", "main")
    git(main, "config", "branch.feature.remote", "custom")
    git(main, "config", "branch.feature.merge", "refs/heads/custom")
    git(seed, "commit", "--allow-empty", "-m", "remote work")
    git(seed, "push", "origin", "feature")
    remote = git(seed, "rev-parse", "HEAD")
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")

    if divergent:
        for _ in range(2):
            with pytest.raises(RuntimeError, match=r"feature.*origin/feature"):
                ensure_worktree(str(workdir), make_pr(), github_client=github)
            assert git(main, "rev-parse", "feature") == local
            assert not (workdir / "owner_repo_42").exists()
        return

    worktree = Path(ensure_worktree(str(workdir), make_pr(), github_client=github))
    assert git(worktree, "rev-parse", "HEAD") == remote
    assert git(main, "config", "branch.feature.remote") == "origin"
    assert git(main, "config", "branch.feature.merge") == "refs/heads/feature"


def test_analysis_existing_clone_without_origin_head(tmp_path, monkeypatch):
    from workdash.repo_worktree import analysis_worktree

    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    workdir = tmp_path / "work"
    main = workdir / "owner_repo"

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    git(tmp_path, "init", "--bare", str(origin))
    git(tmp_path, "init", "-b", "main", str(seed))
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.com")
    (seed / "source.py").write_text("latest source\n")
    git(seed, "add", "source.py")
    git(seed, "commit", "-m", "base")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "origin", "main")
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    workdir.mkdir()
    git(workdir, "clone", str(origin), str(main))
    git(main, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    git(main, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    (seed / "source.py").write_text("updated source\n")
    git(seed, "commit", "-am", "update")
    git(seed, "push", "origin", "main")
    github = MagicMock()

    with analysis_worktree(
        str(workdir), make_issue(), git=GitHelper(), github_client=github
    ) as path:
        assert (Path(path) / "source.py").read_text() == "updated source\n"
        assert git(path, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")
        assert git(path, "branch", "--show-current") == ""
    assert not Path(path).exists()
    github.create_issue_branch.assert_not_called()


@pytest.mark.parametrize("single_branch", [False, True])
def test_analysis_refreshes_changed_remote_default(tmp_path, monkeypatch, single_branch):
    from workdash.repo_worktree import analysis_worktree

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    origin, seed, workdir = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "work"
    git(tmp_path, "init", "--bare", str(origin))
    git(tmp_path, "init", "-b", "main", str(seed))
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.com")
    (seed / "source").write_text("old default")
    git(seed, "add", "source")
    git(seed, "commit", "-m", "old")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "origin", "main")
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    workdir.mkdir()
    main = workdir / "owner_repo"
    git(workdir, "clone", *(["--single-branch"] if single_branch else []), str(origin), str(main))
    git(main, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    fetch_config = git(main, "config", "--get-all", "remote.origin.fetch")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    git(seed, "switch", "-c", "new-default")
    (seed / "source").write_text("new default")
    git(seed, "commit", "-am", "new")
    git(seed, "push", "origin", "new-default")
    git(origin, "symbolic-ref", "HEAD", "refs/heads/new-default")

    with analysis_worktree(
        str(workdir), make_issue(), git=GitHelper(), github_client=MagicMock()
    ) as path:
        assert (Path(path) / "source").read_text() == "new default"
        assert git(path, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")
    assert git(main, "config", "--get-all", "remote.origin.fetch") == fetch_config
    if single_branch:
        git(main, "config", "--add", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        fetch_config = git(main, "config", "--get-all", "remote.origin.fetch")

    git(seed, "push", "origin", "--delete", "main")
    (seed / "source").write_text("later default")
    git(seed, "commit", "-am", "later")
    git(seed, "push", "origin", "new-default")
    with analysis_worktree(
        str(workdir), make_issue(), git=GitHelper(), github_client=MagicMock()
    ) as path:
        assert (Path(path) / "source").read_text() == "later default"
    assert git(main, "config", "--get-all", "remote.origin.fetch") == fetch_config
    assert git(main, "rev-parse", "main") != git(seed, "rev-parse", "HEAD")


@pytest.mark.parametrize("case", ["fast-forward", "divergent-branch", "divergent-worktree"])
def test_local_issue_branch_updates_from_its_upstream(tmp_path, monkeypatch, case):
    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    origin, seed, workdir = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "work"
    git(tmp_path, "init", "--bare", str(origin))
    git(tmp_path, "init", "-b", "main", str(seed))
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.com")
    git(seed, "commit", "--allow-empty", "-m", "base")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "origin", "main")
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    git(seed, "switch", "-c", "shared")
    git(seed, "push", "origin", "shared")
    workdir.mkdir()
    main = workdir / "owner_repo"
    git(workdir, "clone", str(origin), str(main))
    git(main, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    git(main, "switch", "-c", "issue-42", "--track", "origin/shared")
    if case != "fast-forward":
        git(main, "commit", "--allow-empty", "-m", "local")
    local = git(main, "rev-parse", "HEAD")
    git(main, "switch", "main")
    github = MagicMock()
    if case == "divergent-worktree":
        original = Path(ensure_worktree(str(workdir), make_issue(), github_client=github))
        (original / "notes.txt").write_text("local changes")

    git(seed, "commit", "--allow-empty", "-m", "remote")
    git(seed, "push", "origin", "shared")
    remote = git(seed, "rev-parse", "HEAD")

    worktree = Path(ensure_worktree(str(workdir), make_issue(), github_client=github))
    assert git(worktree, "rev-parse", "HEAD") == (remote if case == "fast-forward" else local)
    assert git(worktree, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/shared"
    if case == "divergent-worktree":
        assert worktree == original
        assert (worktree / "notes.txt").read_text() == "local changes"
    github.create_issue_branch.assert_not_called()


@pytest.mark.parametrize("target", [None, "owner/repo"])
def test_todo_worktrees_never_create_github_issue_branches(tmp_path, target, monkeypatch):
    monkeypatch.setattr("workdash.repo_worktree._refresh_origin_head", lambda *args, **kwargs: None)
    item = make_targeted_todo()
    item.todo_target = target
    git = MagicMock(spec=GitHelper)
    git.find_worktree_for_branch.return_value = None
    git.local_branch_exists.return_value = False
    git.fetch_origin_branch.return_value = False
    github = MagicMock(spec=GitHubClient)
    repo = target or item.repo
    main = main_repo_path(str(tmp_path), repo)
    main.mkdir()

    result = ensure_worktree(
        str(tmp_path), item, git=git, github_client=github, todo_repository="TESTUSER/TODOS"
    )

    branch = "wt-110" if target else "issue-110"
    expected = worktree_path(str(tmp_path), repo, 110, todo=target is not None)
    assert result == str(expected)
    github.create_issue_branch.assert_not_called()
    git.create_worktree.assert_called_once_with(main, expected, branch, "origin/HEAD")


@pytest.mark.parametrize("default,head", [("development", "stale"), ("trunk", "missing")])
def test_new_issue_uses_remote_default_with_stale_or_missing_head(tmp_path, default, head):
    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    origin, seed, workdir = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "work"
    git(tmp_path, "init", "--bare", str(origin))
    git(tmp_path, "init", "-b", "master", str(seed))
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.com")
    git(seed, "commit", "--allow-empty", "-m", "old")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "origin", "master")
    git(origin, "symbolic-ref", "HEAD", "refs/heads/master")
    workdir.mkdir()
    git(workdir, "clone", str(origin), "owner_repo")
    main = workdir / "owner_repo"
    git(seed, "switch", "-c", default)
    git(seed, "commit", "--allow-empty", "-m", "new default")
    git(seed, "push", "origin", default)
    git(origin, "symbolic-ref", "HEAD", f"refs/heads/{default}")
    if head == "missing":
        git(main, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    github = MagicMock()

    def create_issue_branch(*args):
        assert (
            git(main, "symbolic-ref", "refs/remotes/origin/HEAD")
            == f"refs/remotes/origin/{default}"
        )
        raise RuntimeError("unavailable")

    github.create_issue_branch.side_effect = create_issue_branch
    # The origin URL must still identify the GitHub repository to Workdash.
    git(main, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GIT_CONFIG_COUNT", "1")
        patch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
        patch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
        worktree = ensure_worktree(str(workdir), make_issue(), github_client=github)
    assert git(worktree, "merge-base", "HEAD", f"origin/{default}") == git(
        seed, "rev-parse", default
    )
