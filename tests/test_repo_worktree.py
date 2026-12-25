"""Tests for workdash.repo_worktree — worktree management for work items."""

import json
import os
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from workdash.control.httpserver.app import make_control_app
from workdash.editors import EditorConfig
from workdash.git import GitHelper
from workdash.github_client import GitHubClient, todo_target_from_body
from workdash.models import WorkItem, WorkItemKind, WorkItemType, display_repo
from workdash.repo_worktree import (
    ensure_worktree,
    existing_worktree_for_branch,
    existing_worktree_path,
    main_repo_path,
    prepare_worktree,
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


def test_main_repo_path_uses_owner_underscore_repo() -> None:
    result = main_repo_path("~/wrk", "owner/repo")
    assert result == Path("~/wrk").expanduser() / "owner_repo"


def test_main_repo_path_rejects_invalid_repo() -> None:
    with pytest.raises(ValueError, match="Invalid repo format"):
        main_repo_path("~/wrk", "badformat")


def test_worktree_path_appends_number() -> None:
    result = worktree_path("~/wrk", "owner/repo", 42)
    assert result == Path("~/wrk").expanduser() / "owner_repo_42"


# --- ensure_worktree tests (mock subprocess.run) ---


@pytest.fixture
def stub_pr_tracking(monkeypatch):
    monkeypatch.setattr(GitHelper, "branch_tracks_repository", MagicMock(return_value=True))


@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "closes-issue"])
@pytest.mark.usefixtures("stub_pr_tracking")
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
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="same-commit\nsame-commit\n", stderr=""
            )
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            Path(cmd[3]).mkdir(exist_ok=True)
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
    assert ["git", "fetch", "--prune", "--no-write-fetch-head", "origin"] in calls
    wt_add = [c for c in calls if c[0] == "git" and c[1] == "worktree" and c[2] == "add"][0]
    assert calls.index(
        ["git", "fetch", "--prune", "--no-write-fetch-head", "origin"]
    ) < calls.index(wt_add)
    assert ["git", "branch", "feature-branch", "origin/feature-branch"] in calls
    assert wt_add[3:] == [result, "feature-branch"]
    config_cmds = [c for c in calls if c[0] == "git" and c[1] == "config"]
    assert ["git", "config", "branch.feature-branch.remote", "origin"] in config_cmds
    assert [
        "git",
        "config",
        "branch.feature-branch.merge",
        "refs/heads/feature-branch",
    ] in config_cmds


@pytest.mark.parametrize("fork_name", ["repo", "forked-repo"])
@pytest.mark.usefixtures("stub_pr_tracking")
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
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="same-commit\nsame-commit\n", stderr=""
            )
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd == ["git", "remote", "get-url", "upstream"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd == ["git", "remote", "add", "upstream", "https://github.com/owner/repo.git"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            Path(cmd[3]).mkdir(exist_ok=True)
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
    assert ["git", "branch", "feature-branch", "origin/feature-branch"] in calls
    assert wt_add[3:] == [str(expected), "feature-branch"]
    assert ["git", "remote", "add", "upstream", "https://github.com/owner/repo.git"] in calls
    assert ["git", "fetch", "--prune", "--no-write-fetch-head", "upstream"] in calls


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
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="same-commit\nsame-commit\n", stderr=""
            )
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            Path(cmd[3]).mkdir(exist_ok=True)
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
    start = "origin/issue-42" if can_link else "origin/HEAD"
    assert ["git", "branch", "issue-42", start] in calls
    assert wt_add[3:] == [result, "issue-42"]
    assert calls.index(
        ["git", "fetch", "--prune", "--no-write-fetch-head", "origin"]
    ) < calls.index(wt_add)
    if can_link:
        config_cmds = [c for c in calls if c[:2] == ["git", "config"]]
        assert ["git", "config", "branch.issue-42.remote", "origin"] in config_cmds
        assert ["git", "config", "branch.issue-42.merge", "refs/heads/issue-42"] in config_cmds


@pytest.mark.usefixtures("stub_pr_tracking")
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
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="same-commit\nsame-commit\n", stderr=""
            )
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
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
    assert not any(c[0] == "gh" and c[1] == "repo" and c[2] == "clone" for c in calls)
    fetch_cmds = [c for c in calls if c[0] == "git" and c[1] == "fetch"]
    assert fetch_cmds == [["git", "fetch", "--prune", "--no-write-fetch-head", "origin"]]


def test_ensure_worktree_fetches_existing_main_for_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main repo exists, worktree missing, issue: skip clone, fetch then worktree add."""
    monkeypatch.setattr(GitHelper, "refresh_origin_head", lambda *args, **kwargs: None)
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
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="same-commit\nsame-commit\n", stderr=""
            )
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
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

    result = ensure_worktree(str(tmp_path), make_issue())

    assert result == str(tmp_path / "owner_repo_42")
    assert not any(c[0] == "gh" and c[1] == "repo" for c in calls)
    wt_add = [c for c in calls if c[0] == "git" and c[1] == "worktree" and c[2] == "add"][0]
    assert ["git", "branch", "issue-42", "origin/issue-42"] in calls
    assert wt_add[3:] == [result, "issue-42"]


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
    monkeypatch.setattr(GitHelper, "refresh_origin_head", lambda *args, **kwargs: None)
    calls: list[list[str]] = []

    def fake_run(*args, **kwargs):
        cmd = args[0]
        calls.append(list(cmd))
        if cmd[: len(clone_command)] == clone_command:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd[:3] == ["git", "worktree", "add"]:
            Path(cmd[3]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "show-ref"] or cmd[:3] == ["git", "worktree", "list"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[:2] != ["git", "clone"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_targeted_todo(target=target))

    assert result == str(tmp_path / "owner_repo_todo_110")
    assert [*clone_command, target, str(tmp_path / "owner_repo")] in calls
    assert not any(cmd[:3] == ["gh", "issue", "view"] for cmd in calls)
    if clone_command[0] == "git":
        assert not any(cmd[0] == "gh" for cmd in calls)
    wt_add = next(cmd for cmd in calls if cmd[:3] == ["git", "worktree", "add"])
    assert ["git", "branch", "wt-110", "origin/HEAD"] in calls
    assert wt_add[3:] == [result, "wt-110"]
    assert calls.index(
        ["git", "fetch", "--prune", "--no-write-fetch-head", "origin"]
    ) < calls.index(wt_add)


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
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), item) == non_lowest_worktree
    assert prepare_worktree(str(tmp_path), item).path == non_lowest_worktree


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
    # PR-numbered checkout of the same work is opened.
    (tmp_path / "owner_repo").mkdir()
    issue_worktree = tmp_path / "owner_repo_41830"
    issue_worktree.mkdir()
    (issue_worktree / "work.txt").write_text("work in progress", encoding="utf-8")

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
    pull = MagicMock()
    monkeypatch.setattr(GitHelper, "pull_ff_only", pull)

    result = ensure_worktree(str(tmp_path), make_linked_pr())

    assert result == str(issue_worktree)
    assert not (tmp_path / "owner_repo_42149").exists()
    pull.assert_called_once_with(issue_worktree)
    assert (issue_worktree / "work.txt").read_text() == "work in progress"


def test_ensure_worktree_adopts_a_linked_prs_own_pr_numbered_worktree_as_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A checkout named after the pull request itself is this pull request's own
    # work whatever it is checked out on, so it is used directly: no branch
    # lookup on GitHub and no upstream fetch in a checkout that has no fork.
    (tmp_path / "owner_repo").mkdir()
    (tmp_path / "owner_repo_42149").mkdir()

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
    pull = MagicMock()
    monkeypatch.setattr(GitHelper, "pull_ff_only", pull)

    result = ensure_worktree(str(tmp_path), make_linked_pr())

    assert result == str(tmp_path / "owner_repo_42149")
    pull.assert_called_once_with(tmp_path / "owner_repo_42149")


@pytest.mark.usefixtures("stub_pr_tracking")
def test_ensure_worktree_names_a_fork_pr_worktree_after_the_fork_and_the_linked_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=_FORK_HEAD_INFO, stderr="")
        if cmd[:3] == ["gh", "repo", "clone"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if (
            cmd == ["git", "remote", "get-url", "upstream"]
            or cmd[:2] == ["git", "show-ref"]
            or cmd[:3] == ["git", "worktree", "list"]
        ):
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
    (tmp_path / "contributor_repo-fork_42").mkdir()
    (tmp_path / "other_repo-fork_42").mkdir()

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
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "switch", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "merge", "--ff-only", "origin/main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            raise subprocess.CalledProcessError(1, cmd, stderr="path already exists")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        ensure_worktree(str(tmp_path), make_pr())

    assert ["git", "fetch"] not in calls
    assert not any(c[0] == "git" and c[1] == "worktree" and c[2] == "add" for c in calls)


@pytest.mark.usefixtures("stub_pr_tracking")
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
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="same-commit\nsame-commit\n", stderr=""
            )
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "worktree" and cmd[2] == "add":
            (tmp_path / "owner_repo_42").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "worktree", "list", "--porcelain"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "config":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(tmp_path / "owner_repo_42")
    assert ["git", "fetch"] not in calls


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
    pull = MagicMock()
    monkeypatch.setattr(GitHelper, "pull_ff_only", pull)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(tmp_path / "owner_repo_42")
    pull.assert_called_once_with(tmp_path / "owner_repo_42")
    assert not any(cmd[1] in {"fetch", "worktree", "repo"} for cmd in calls)


def test_ensure_worktree_finds_fork_worktree_with_upstream_without_gh_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Existing fork worktree is found only when upstream proves the base repo."""
    (tmp_path / "contributor_repo_42").mkdir()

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
    pull = MagicMock()
    monkeypatch.setattr(GitHelper, "pull_ff_only", pull)

    fetch = MagicMock()
    monkeypatch.setattr(GitHelper, "fetch_configured_upstream", fetch)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(tmp_path / "contributor_repo_42")
    pull.assert_called_once_with(tmp_path / "contributor_repo_42")
    fetch.assert_called_once_with(tmp_path / "contributor_repo_42", "owner/repo")


def test_ensure_worktree_pull_failure_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A divergent pull leaves the existing PR checkout and its local work intact."""
    (tmp_path / "owner_repo").mkdir()
    worktree = tmp_path / "owner_repo_42"
    worktree.mkdir()
    local_file = worktree / "notes.txt"
    local_file.write_text("local changes")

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
    pull = MagicMock(
        side_effect=subprocess.CalledProcessError(
            128, "git pull", stderr="Not possible to fast-forward"
        )
    )
    monkeypatch.setattr(GitHelper, "pull_ff_only", pull)

    result = ensure_worktree(str(tmp_path), make_pr())

    pull.assert_called_once_with(worktree)
    assert result == str(worktree)
    assert local_file.read_text() == "local changes"


@pytest.mark.usefixtures("stub_pr_tracking")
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
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="same-commit\nsame-commit\n", stderr=""
            )
        if cmd == ["git", "merge", "--ff-only", "origin/feature-branch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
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
    monkeypatch.setattr(GitHelper, "refresh_origin_head", lambda *args, **kwargs: None)
    monkeypatch.setattr(GitHelper, "fetch_origin_branch", lambda *args, **kwargs: True)
    nested_workdir = str(tmp_path / "deep" / "wrk")

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if cmd[:3] == ["gh", "issue", "develop"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "gh" and cmd[1] == "repo" and cmd[2] == "clone":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git" and cmd[1] == "fetch":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="refs/heads/main\n", stderr="")
        if cmd == [
            "git",
            "show-ref",
            "--hash",
            "--verify",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="same-commit\nsame-commit\n", stderr=""
            )
        if cmd == ["git", "rev-parse", "--path-format=absolute", "--git-path", "config"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git/config"))
        if cmd[0] == "git" and cmd[1] == "show-ref":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:2] == ["git", "branch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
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
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    pull = MagicMock()
    monkeypatch.setattr(GitHelper, "pull_ff_only", pull)

    result = ensure_worktree(str(tmp_path), make_pr())

    assert result == str(unexpected_wt)
    # Should not attempt to clone, fetch, or create a worktree
    assert not any(c[0] == "gh" and c[1] == "repo" for c in calls)
    assert not any(c[0] == "git" and c[1] == "fetch" for c in calls)
    assert not any(c[0] == "git" and c[1] == "worktree" and c[2] == "add" for c in calls)
    pull.assert_called_once_with(unexpected_wt)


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
        ("ssh://git@gitlab.com/group/owner/repo", "git://gitlab.com/group/owner/repo.git", True),
        ("https://codeberg.org/owner/repo", "https://github.com/owner/repo", False),
        ("owner/repo", "https://codeberg.org/owner/repo", False),
        ("owner/repo", "git@github.com:owner/repo.git", True),
        ("owner/repo", "git@github.com:Owner/Repo.git", True),
        ("https://github.com/owner/repo", "git@github.com:Owner/Repo.git", True),
        ("https://codeberg.org/owner/repo", "git@codeberg.org:Owner/Repo.git", False),
        ("https://gitlab.com/group/owner/repo", "https://gitlab.com/other/owner/repo", False),
    ],
)
def test_targeted_todo_discovery_requires_host_and_full_path(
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
    monkeypatch.setattr(GitHelper, "refresh_origin_head", lambda *args, **kwargs: None)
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
        monkeypatch.setattr(
            GitHelper, "create_worktree", lambda self, main, path, *args, **kwargs: path.mkdir()
        )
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


def test_fork_worktree_reused_with_differently_cased_upstream(tmp_path, monkeypatch):
    path = tmp_path / "contributor_repo_42"
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:contributor/repo.git"],
        cwd=path,
        check=True,
    )
    subprocess.run(
        ["git", "remote", "add", "upstream", "git@github.com:Owner/Repo.git"], cwd=path, check=True
    )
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
    item.todo_target = "https://codeberg.org/owner/repo.git"
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command == ["git", "config", "--local", "--get", "remote.origin.url"]:
            wrong = kwargs["cwd"] == (main if occupied == "main" else candidate)
            origin = "https://github.com/owner/repo" if wrong else item.todo_target
            return subprocess.CompletedProcess(command, 0, stdout=origin, stderr="")
        if command == ["git", "rev-parse", "--show-toplevel"]:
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


def test_url_target_clone_worktree_reuse_and_missing_default_head(tmp_path, monkeypatch):
    # Redirect Git transport to a disposable local origin; no forge is contacted.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=origin, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=origin, check=True)
    (origin / "source.py").write_text("value = 42\n")
    subprocess.run(["git", "add", "."], cwd=origin, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=origin, check=True, capture_output=True)
    target = "https://gitlab.com/group/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", target)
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
    assert display_repo(item) == "owner/repo"
    workdir = tmp_path / "workdir"

    worktree = Path(ensure_worktree(str(workdir), item))

    assert worktree.name == "owner_repo_todo_110"
    assert (worktree / "source.py").read_text() == "value = 42\n"
    assert existing_worktree_path(str(workdir), item) == worktree
    assert ensure_worktree(str(workdir), item) == str(worktree)
    item.todo_target = "https://github.com/group/owner/repo.git"
    assert existing_worktree_path(str(workdir), item) is None
    with pytest.raises(RuntimeError, match="belongs to a different repository"):
        ensure_worktree(str(workdir), item)
    assert (worktree / "source.py").read_text() == "value = 42\n"
    item.todo_target = target
    main = workdir / "owner_repo"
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
        assert command == ["git", "clone", item.todo_target, str(tmp_path / "owner_repo")]
        raise failure

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(
        RuntimeError, match="Failed to clone https://forge.example/owner/repo.git"
    ) as error:
        ensure_worktree(str(tmp_path), item)
    assert error.value.__cause__ is failure


@pytest.mark.parametrize("occupied", ["owner_repo", "owner_repo_42"])
def test_github_issue_rejects_same_named_clone_or_worktree_on_another_host(
    tmp_path, monkeypatch, occupied
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    candidate = tmp_path / occupied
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
@pytest.mark.usefixtures("stub_pr_tracking")
def test_same_repo_pr_head_casing_does_not_configure_fork_upstream(
    tmp_path, monkeypatch, existing_branch
):
    main = tmp_path / "owner_repo"
    subprocess.run(["git", "init", str(main)], check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:owner/repo.git"], cwd=main, check=True
    )
    branch_worktree = tmp_path / "other-worktree"
    if existing_branch:
        subprocess.run(["git", "init", str(branch_worktree)], check=True, capture_output=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "git@github.com:owner/repo.git"],
            cwd=branch_worktree,
            check=True,
        )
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
        GitHelper, "prepared_upstream", lambda *args: pytest.fail("unexpected fork upstream")
    )

    def create(self, _main, path, branch, _start, **_kwargs):
        path.mkdir()
        (path / "branch").write_text(branch)

    monkeypatch.setattr(GitHelper, "create_worktree", create)

    result = ensure_worktree(str(tmp_path), make_pr(repo="Owner/Repo"))

    if existing_branch:
        assert result == str(branch_worktree)
        assert fetches == []
        assert not (tmp_path / "owner_repo_42").exists()
    else:
        assert result == str(tmp_path / "owner_repo_42")
        assert fetches == ["origin"]
        assert (Path(result) / "branch").read_text() == "feature"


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

        def fetch_remote(self, main, remote):
            self.fetches.append(remote)

        def fast_forward_default_branch(self, main):
            pass

        @contextmanager
        def prepared_upstream(self, main, repo):
            assert repo == "owner/repo"
            self.fetches.append("upstream")
            yield

        def fetch_configured_upstream(self, checkout, repo):
            assert checkout in self.worktrees and repo == "owner/repo"
            self.fetches.append("upstream")

        def local_branch_exists(self, main, branch):
            return False

        def create_worktree(self, main, path, branch, start, *, pr_head_repo, pull_existing):
            assert branch == "feature"
            assert start == "origin/feature"
            path.mkdir()
            self.worktrees[path] = branch

        def branch_tracks_repository(self, path, branch, repo):
            return self.worktrees.get(path) == branch and repo == "fork/repo"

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


@pytest.mark.parametrize("start_ref", [None, "HEAD"])
def test_existing_local_branch_and_upstream_are_preserved(
    tmp_path: Path, start_ref: str | None
) -> None:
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

    checkout = tmp_path / "checkout"
    if start_ref is None:
        hook = tmp_path / ".git/hooks/post-checkout"
        hook.write_text("#!/bin/sh\necho 'checkout setup failed' >&2\nexit 1\n")
        hook.chmod(0o755)
        git("config", "--local", "core.hooksPath", str(hook.parent))
    with pytest.raises(
        RuntimeError, match="checkout setup failed" if start_ref is None else "already exists"
    ):
        GitHelper().create_worktree(tmp_path, checkout, "issue-42", start_ref)

    assert not checkout.exists()
    assert f"worktree {checkout}" not in git("worktree", "list", "--porcelain").splitlines()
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

        def fail_checkout(self, main, path, branch, start, **_kwargs):
            assert start == "origin/issue-42"
            raise RuntimeError("setup failed")

        with monkeypatch.context() as patch:
            patch.setattr(GitHelper, "create_worktree", fail_checkout)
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
    monkeypatch.setattr(GitHelper, "refresh_origin_head", lambda *args, **kwargs: None)
    item = make_targeted_todo()
    item.todo_target = target
    git = MagicMock(spec=GitHelper)
    git.find_worktree_for_branch.return_value = None
    git.fetch_origin_branch.return_value = False
    git.local_branch_exists.return_value = False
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
    git.create_worktree.assert_called_once_with(
        main, expected, branch, "origin/HEAD", pr_head_repo=None, pull_existing=target is None
    )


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


@pytest.fixture
def checkout_clone(tmp_path):
    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    main = tmp_path / "owner_repo"
    git(tmp_path, "init", "-b", "main", str(main))
    git(
        main,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    git(main, "remote", "add", "origin", "https://github.com/owner/repo.git")
    git(main, "update-ref", "refs/remotes/origin/issue-42", "HEAD")
    git(main, "branch", "issue-42")
    git(main, "branch", "--set-upstream-to=origin/issue-42", "issue-42")
    git(main, "update-ref", "refs/remotes/origin/issue-43", "HEAD")
    git(main, "branch", "--track", "issue-43", "origin/issue-43")
    return main, git


def test_case_probe_does_not_block_unrelated_checkout_selection(
    tmp_path, monkeypatch, checkout_clone
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import select_pull_request_checkout

    probing, release = Event(), Event()
    exists = Path.exists

    def pause_probe(path):
        if path.parent == tmp_path and path.name.startswith(".WORKDASH-CASE-"):
            probing.set()
            assert release.wait(5)
        return exists(path)

    monkeypatch.setattr(Path, "exists", pause_probe)
    other = tmp_path / "other"
    with ThreadPoolExecutor(max_workers=2) as pool:
        preparing = pool.submit(prepare_worktree, str(tmp_path), make_issue())
        try:
            assert probing.wait(5)
            selecting = pool.submit(
                select_pull_request_checkout,
                str(other),
                make_issue(),
                make_pr(99),
                ("issue-42", "owner/repo"),
                explicit=True,
                git=GitHelper(),
                wait_for_creation=False,
            )
            selection = selecting.result(2)
            assert selection is not None
            assert selection.claimable_paths() == (other / "owner_repo_42",)
        finally:
            release.set()
        assert preparing.result(5).path == tmp_path / "owner_repo_42"


@pytest.mark.parametrize(
    "outcome",
    ["same-path", "different-path", "fresh-selection", "failure", "case-alias", "fresh-case-alias"],
)
def test_same_branch_waits_for_publication(
    tmp_path, monkeypatch, checkout_clone, case_insensitive_lookup, outcome
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import existing_worktree_for_branch, select_pull_request_checkout

    main, git = checkout_clone
    helper = GitHelper()
    issue, pr = make_issue(), make_pr(99)
    head = ("issue-42", "owner/repo")
    if outcome.endswith("case-alias"):
        alias = tmp_path / "Owner_Repo"
        case_insensitive_lookup(alias, main)
        head = (head[0], "Owner/Repo")
        origin = tmp_path / "origin.git"
        git(tmp_path, "clone", "--bare", str(main), str(origin))
        git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
        git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
        stat, is_dir = Path.stat, Path.is_dir
        monkeypatch.setattr(
            Path, "stat", lambda path, **kwargs: stat(main if path == alias else path, **kwargs)
        )
        monkeypatch.setattr(Path, "is_dir", lambda path: is_dir(main if path == alias else path))
        run = subprocess.run

        def run_git(command, **kwargs):
            if kwargs.get("cwd") == alias:
                kwargs["cwd"] = main
            return run(command, **kwargs)

        monkeypatch.setattr(subprocess, "run", run_git)

    def select():
        return select_pull_request_checkout(
            str(tmp_path),
            issue if outcome == "same-path" else make_issue(11),
            pr,
            head,
            explicit=False,
            git=helper,
        )

    checkout = None if outcome.startswith("fresh-") else select()
    expected = tmp_path / "owner_repo_42"
    github = MagicMock()
    pulling, release, following = Event(), Event(), Event()

    def pull(path):
        if path != expected:
            return
        pulling.set()
        assert release.wait(5)
        if outcome == "failure":
            raise RuntimeError("checkout setup failed")

    def prepare_pr():
        following.set()
        selection = checkout or select()
        prepared = selection.resolve(github_client=github)
        if checkout is None:
            assert selection.path == prepared.path
            assert selection.claim_paths == prepared.claim_paths
        prepared.refresh()
        return prepared

    monkeypatch.setattr(helper, "pull_ff_only", pull)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(
            ensure_worktree, str(tmp_path), issue, git=helper, github_client=github
        )
        try:
            assert pulling.wait(5)
            assert existing_worktree_path(str(tmp_path), issue, git=helper) is None
            assert (
                existing_worktree_for_branch(str(tmp_path), issue.repo, head[0], git=helper) is None
            )
            follower = pool.submit(prepare_pr)
            assert following.wait(5)
            with pytest.raises(TimeoutError):
                follower.result(0.2)
        finally:
            release.set()
        if outcome == "failure":
            for call in (creator, follower):
                with pytest.raises(RuntimeError, match="checkout setup failed"):
                    call.result(5)
            assert not expected.exists()
            assert expected.name not in git(main, "worktree", "list", "--porcelain")
            assert git(main, "rev-parse", "issue-42") == git(main, "rev-parse", "main")
        else:
            assert creator.result(5) == str(expected)
            prepared = follower.result(5)
            assert prepared.path == expected
            assert prepared.claim_paths == (
                (expected,) if outcome == "same-path" else (tmp_path / "owner_repo_11", expected)
            )
            assert helper.branch_tracks_repository(expected, *head)


def test_analysis_uses_disposable_checkout_while_issue_checkout_is_unpublished(
    tmp_path, monkeypatch, checkout_clone
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import analysis_worktree

    main, git = checkout_clone
    git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    helper = GitHelper()
    github = MagicMock()
    issue = make_issue()
    expected = tmp_path / "owner_repo_42"
    pulling, release = Event(), Event()

    def pull(path):
        assert path == expected
        pulling.set()
        assert release.wait(5)

    def analyze():
        with analysis_worktree(str(tmp_path), issue, git=helper, github_client=github) as path:
            assert Path(path) != expected
            assert git(path, "branch", "--show-current") == ""
            assert git(path, "rev-parse", "HEAD") == git(main, "rev-parse", "main")
        assert not Path(path).exists()

    monkeypatch.setattr(helper, "pull_ff_only", pull)
    monkeypatch.setattr(helper, "refresh_origin_head", MagicMock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(
            ensure_worktree, str(tmp_path), issue, git=helper, github_client=github
        )
        try:
            assert pulling.wait(5)
            assert expected.is_dir()
            pool.submit(analyze).result(2)
        finally:
            release.set()
        assert creator.result(5) == str(expected)
    github.create_issue_branch.assert_not_called()


def test_analysis_uses_disposable_checkout_when_discovered_worktree_rolls_back(
    tmp_path, monkeypatch, checkout_clone
):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    from workdash.repo_worktree import analysis_worktree

    main, git = checkout_clone
    git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    hook = main / ".git/hooks/post-checkout"
    started, release = hook.with_suffix(".started"), hook.with_suffix(".release")
    expected = tmp_path / "owner_repo_42"
    hook.write_text(
        f'#!/bin/sh\n[ "$PWD" = "{expected}" ] || exit 0\n'
        'touch "$0.started"\n'
        'while [ ! -f "$0.release" ]; do sleep 0.02; done\n'
        "exit 1\n"
    )
    hook.chmod(0o755)
    git(main, "config", "core.hooksPath", str(hook.parent))
    helper = GitHelper()
    issue, github = make_issue(), MagicMock()
    find = helper.find_worktree_for_branch
    monkeypatch.setattr(helper, "refresh_origin_head", MagicMock())

    with ThreadPoolExecutor(max_workers=1) as pool:
        creator = pool.submit(
            ensure_worktree, str(tmp_path), issue, git=helper, github_client=github
        )

        def find_then_rollback(repo, branch):
            path = find(repo, branch)
            assert path == expected
            release.touch()
            with pytest.raises(RuntimeError, match="Failed to create worktree for branch issue-42"):
                creator.result(5)
            return path

        try:
            deadline = monotonic() + 5
            while not started.exists() and monotonic() < deadline:
                sleep(0.02)
            assert started.exists(), "the issue checkout hook did not start"
            monkeypatch.setattr(helper, "find_worktree_for_branch", find_then_rollback)
            with analysis_worktree(str(tmp_path), issue, git=helper, github_client=github) as path:
                assert Path(path) != expected
                assert git(path, "branch", "--show-current") == ""
                assert git(path, "rev-parse", "HEAD") == git(main, "rev-parse", "main")
        finally:
            release.touch()


@pytest.mark.parametrize("resumed", [False, True], ids=["branch-reuse", "resumed-pr"])
def test_refresh_of_published_worktree_does_not_hold_creation_reservation(
    tmp_path, monkeypatch, checkout_clone, resumed
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import select_pull_request_checkout

    helper = GitHelper()
    github = MagicMock()
    head = ("issue-42", "owner/repo")
    github.fetch_worktree_head.return_value = head
    monkeypatch.setattr(helper, "pull_ff_only", MagicMock())
    expected = ensure_worktree(str(tmp_path), make_issue(), git=helper, github_client=github)
    pr = make_pr(99)
    checkout = select_pull_request_checkout(
        str(tmp_path), make_issue(), pr, head, explicit=False, git=helper
    )
    assert existing_worktree_path(str(tmp_path), pr, git=helper) is None
    refreshing, release = Event(), Event()

    def pull(path, *, expected_head=None):
        assert path == Path(expected)
        if not refreshing.is_set():
            refreshing.set()
            assert release.wait(5)

    def prepare():
        if resumed:
            return checkout.prepare(github_client=github)
        return ensure_worktree(str(tmp_path), pr, git=helper, github_client=github)

    monkeypatch.setattr(helper, "pull_ff_only", MagicMock(side_effect=pull))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(prepare)
        try:
            assert refreshing.wait(5)
            assert pool.submit(prepare).result(2) == expected
        finally:
            release.set()
        assert first.result(5) == expected
    assert helper.pull_ff_only.call_count == 2


@pytest.mark.parametrize("failure", ["add", "tracking"])
def test_failed_worktree_creation_discards_new_branch(
    tmp_path, monkeypatch, checkout_clone, failure
):
    main, git = checkout_clone
    helper = GitHelper()
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")
    expected = tmp_path / "owner_repo_42"
    git(main, "update-ref", "refs/remotes/origin/feature", "HEAD")
    assert not git(main, "branch", "--list", "feature")
    run = subprocess.run

    def fail_after_add(command, **kwargs):
        result = run(command, **kwargs)
        if command[:3] == ["git", "worktree", "add"]:
            assert git(expected, "branch", "--show-current") == "feature"
            if failure == "add":
                raise subprocess.CalledProcessError(1, command, stderr="checkout setup failed")
        return result

    monkeypatch.setattr(helper, "fetch_remote", MagicMock())
    monkeypatch.setattr(helper, "fast_forward_default_branch", MagicMock())
    if failure == "tracking":
        git(main, "config", "--unset-all", "remote.origin.fetch")
    message = "checkout setup failed" if failure == "add" else "Cannot verify worktree"
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", fail_after_add)
        with pytest.raises(RuntimeError, match=message):
            ensure_worktree(str(tmp_path), make_pr(), git=helper, github_client=github)

    assert not expected.exists()
    assert f"worktree {expected}" not in git(main, "worktree", "list", "--porcelain").splitlines()
    assert not git(main, "branch", "--list", "feature")

    if failure == "add":
        checkout = ensure_worktree(str(tmp_path), make_pr(), git=helper, github_client=github)
        assert checkout == str(expected)
        assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/feature"


def test_worktree_does_not_wait_for_unrelated_alias(tmp_path, monkeypatch, checkout_clone):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    main, git = checkout_clone
    git(main, "branch", "-D", "issue-43")
    git(main, "update-ref", "refs/remotes/origin/feature", "HEAD")
    git(main, "config", "branch.autoSetupRebase", "remote")
    helper = GitHelper()
    github = MagicMock()
    pr = make_linked_pr(99, 41, repo="upstream/repo")
    pr.closing_issue_numbers = (41, 43)
    started, release = Event(), Event()
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")
    alias = tmp_path / "owner_repo_43"

    run = subprocess.run

    def hold_add(cmd, **kwargs):
        result = run(cmd, **kwargs)
        if cmd[:3] == ["git", "worktree", "add"] and str(alias) in cmd:
            started.set()
            assert release.wait(5)
        return result

    monkeypatch.setattr(subprocess, "run", hold_add)
    monkeypatch.setattr(helper, "refresh_origin_head", MagicMock())
    monkeypatch.setattr(helper, "fetch_origin_branch", MagicMock(return_value=True))
    monkeypatch.setattr(helper, "fetch_remote", MagicMock())
    monkeypatch.setattr(helper, "fast_forward_default_branch", MagicMock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(
            ensure_worktree, str(tmp_path), make_issue(43), git=helper, github_client=github
        )
        try:
            assert started.wait(5)
            assert not helper.worktree_proves_item(alias, pr)
            follower = pool.submit(
                ensure_worktree, str(tmp_path), pr, git=helper, github_client=github
            )
            selected = Path(follower.result(2))
        finally:
            release.set()
        assert creator.result(5) == str(alias)
    assert selected == tmp_path / "owner_repo_41"
    assert git(alias, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-43"
    assert git(selected, "config", "--bool", "branch.feature.rebase") == "true"
    assert helper.branch_tracks_repository(selected, "feature", "owner/repo")
    assert helper.worktree_proves_item(selected, pr)


@pytest.mark.parametrize("warn_only", [False, True], ids=["analysis", "review"])
def test_failed_detached_checkout_removes_git_registration_and_parent(
    tmp_path, monkeypatch, checkout_clone, warn_only
):
    main, git = checkout_clone
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    # Git registers the checkout before running this hook.
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    git(main, "config", "core.hooksPath", str(hooks))
    before = git(main, "worktree", "list", "--porcelain")

    with (
        pytest.raises(subprocess.CalledProcessError),
        GitHelper().detached_worktree(
            main, "HEAD", prefix="detached-", name="checkout", warn_on_cleanup_failure=warn_only
        ),
    ):
        pytest.fail("a failed checkout must not be used")

    assert git(main, "worktree", "list", "--porcelain") == before
    assert not list(tmp_path.glob("detached-*"))


def test_analysis_cleans_up_temporary_directory_when_git_remove_fails(
    tmp_path, monkeypatch, checkout_clone
):
    main, git = checkout_clone
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    run = subprocess.run

    def fail_remove(command, **kwargs):
        if command[:3] == ["git", "worktree", "remove"]:
            raise subprocess.CalledProcessError(1, command)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_remove)
    with (
        pytest.raises(subprocess.CalledProcessError, match="worktree.*remove"),
        GitHelper().detached_worktree(main, "HEAD", prefix="detached-", name="checkout") as path,
    ):
        assert git(path, "rev-parse", "HEAD") == git(main, "rev-parse", "HEAD")

    assert not path.parent.exists()


def test_review_fetch_does_not_block_independent_worktree_creation(
    tmp_path, monkeypatch, checkout_clone
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import review_worktree

    main, git = checkout_clone
    helper = GitHelper()
    started, release = Event(), Event()
    head = ("issue-42", "owner/repo")
    sha = git(main, "rev-parse", "issue-42")

    run = subprocess.run

    def hold_fetch(cmd, **kwargs):
        if cmd[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "fetch"] and cmd[-2] == "origin":
            started.set()
            assert release.wait(5)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return run(cmd, **kwargs)

    def review():
        with review_worktree(main, "owner/repo", head, sha, git=helper) as path:
            assert git(path, "rev-parse", "HEAD") == sha
        assert not Path(path).exists()

    monkeypatch.setattr(subprocess, "run", hold_fetch)
    monkeypatch.setattr(helper, "pull_ff_only", MagicMock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        reviewing = pool.submit(review)
        try:
            assert started.wait(5)
            creating = pool.submit(
                ensure_worktree,
                str(tmp_path),
                make_issue(43),
                git=helper,
                github_client=MagicMock(),
            )
            path = Path(creating.result(2))
            assert helper.branch_tracks_repository(path, "issue-43", "owner/repo")
        finally:
            release.set()
        reviewing.result(5)


def test_review_checkout_can_finish_during_root_checkout_hook(tmp_path, checkout_clone):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    from workdash.repo_worktree import review_worktree

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "remote", "set-url", "origin", str(origin))
    git(main, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    git(main, "fetch", "origin")
    git(main, "remote", "set-head", "origin", "main")
    git(main, "switch", "-c", "previous-default")
    sha = git(main, "rev-parse", "issue-42")
    fetch_head = main / ".git/FETCH_HEAD"
    previous_fetch = fetch_head.read_bytes()

    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    hook.write_text(
        "#!/bin/sh\n"
        '[ "${PWD##*/}" = owner_repo ] || exit 0\n'
        'touch "$0.started"\n'
        'while [ ! -f "$0.release" ]; do sleep 0.02; done\n'
    )
    hook.chmod(0o755)
    git(main, "config", "core.hooksPath", str(hooks))
    started = hooks / "post-checkout.started"
    release = hooks / "post-checkout.release"
    git(origin, "branch", "issue-44")

    def review():
        with review_worktree(
            main, "owner/repo", ("issue-42", "owner/repo"), sha, git=GitHelper()
        ) as path:
            assert git(path, "rev-parse", "HEAD") == sha
            assert git(path, "branch", "--show-current") == ""
        assert not Path(path).exists()

    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshing = pool.submit(GitHelper().fast_forward_default_branch, main)
        try:
            deadline = monotonic() + 5
            while not started.exists() and monotonic() < deadline:
                sleep(0.02)
            assert started.exists(), "the root checkout hook did not start"
            pool.submit(review).result(3)
            pool.submit(GitHelper().fetch_remote, main, "origin").result(3)
            assert git(main, "rev-parse", "origin/issue-44") == git(origin, "rev-parse", "issue-44")
            assert fetch_head.read_bytes() == previous_fetch
            assert not refreshing.done()
        finally:
            release.touch()
        refreshing.result(5)

    assert git(main, "branch", "--show-current") == "main"
    assert (
        "+refs/heads/issue-*:refs/remotes/origin/issue-*"
        in git(main, "config", "--get-all", "remote.origin.fetch").splitlines()
    )


def test_current_default_does_not_block_independent_issue_checkouts(
    tmp_path, monkeypatch, checkout_clone
):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for number in (42, 43):
        git(main, "branch", "-D", f"issue-{number}")
    hook = main / ".git/hooks/post-checkout"
    hook.write_text(
        "#!/bin/sh\n"
        'case "${PWD##*/}" in owner_repo|owner_repo_42) ;; *) exit 0;; esac\n'
        f'echo "$PWD" > "{hook}.started"\n'
        f'while [ ! -f "{hook}.release" ]; do sleep 0.02; done\n'
    )
    hook.chmod(0o755)
    git(main, "config", "core.hooksPath", str(hook.parent))
    started = hook.with_suffix(".started")
    release = hook.with_suffix(".release")
    first_path, second_path = (tmp_path / f"owner_repo_{number}" for number in (42, 43))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(prepare_worktree, str(tmp_path), make_issue(42))
        try:
            deadline = monotonic() + 5
            while not started.exists() and not first.done() and monotonic() < deadline:
                sleep(0.02)
            assert started.exists(), "first checkout did not reach the hook"
            assert started.read_text().strip() == str(first_path)
            second = pool.submit(prepare_worktree, str(tmp_path), make_issue(43))
            assert second.result(3).path == second_path
        finally:
            release.touch()
        assert first.result(5).path == first_path


def test_retry_issue_checkout_after_empty_origin_gets_first_commit(
    tmp_path, monkeypatch, checkout_clone
):
    seed, git = checkout_clone
    origin, workdir = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    url = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    github = MagicMock()
    github.clone_repository.side_effect = lambda repo, path: git(tmp_path, "clone", url, str(path))
    github.create_issue_branch.side_effect = RuntimeError("unavailable")

    with pytest.raises(RuntimeError, match="Cannot determine the remote default branch"):
        ensure_worktree(str(workdir), make_issue(), github_client=github)

    git(origin, "fetch", str(seed), "main:main")
    worktree = ensure_worktree(str(workdir), make_issue(), github_client=github)

    main = workdir / "owner_repo"
    github.clone_repository.assert_called_once_with("owner/repo", main)
    assert git(main, "branch", "--show-current") == "main"
    assert (
        git(main, "rev-parse", "HEAD")
        == git(worktree, "rev-parse", "HEAD")
        == git(seed, "rev-parse", "HEAD")
    )


def test_default_branch_refresh_preserves_staged_revert_resolution(checkout_clone):
    main, git = checkout_clone
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    notes = main / "notes"
    notes.write_text("first\n")
    git(main, "add", "notes")
    git(main, "commit", "-m", "Add notes")
    reverted = git(main, "rev-parse", "HEAD")
    notes.write_text("second\n")
    git(main, "commit", "-am", "Edit notes")
    head = git(main, "rev-parse", "HEAD")
    fetched = git(main, "commit-tree", "HEAD^{tree}", "-p", head, "-m", "Update upstream")
    git(main, "update-ref", "refs/remotes/origin/main", fetched)
    git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    with pytest.raises(subprocess.CalledProcessError):
        git(main, "revert", "--no-edit", reverted)
    notes.write_text("resolved\n")
    git(main, "add", "notes")

    with pytest.raises(RuntimeError, match=r"Failed to fast-forward the default branch:.*revert"):
        GitHelper().fast_forward_default_branch(main)

    assert git(main, "rev-parse", "HEAD") == head
    assert git(main, "rev-parse", "REVERT_HEAD") == reverted
    assert git(main, "show", ":notes") == "resolved"


def test_clone_runs_checkout_hook_from_gitdir_include(tmp_path, monkeypatch, checkout_clone):
    origin, git = checkout_clone
    workdir = tmp_path / "work"
    main = workdir / "owner_repo"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    hook.write_text(
        '#!/bin/sh\ncase "$1" in *[!0]*) exit 0;; esac\n[ ! -d .git ] || pwd > .git/cloned-from\n'
    )
    hook.chmod(0o755)
    included = tmp_path / "included.gitconfig"
    included.write_text(f'[core]\n\thooksPath = "{hooks}"\n')
    global_config = tmp_path / "global.gitconfig"
    target = "https://forge.example/owner/repo.git"
    global_config.write_text(
        f'[includeIf "gitdir:{main}/.git"]\n\tpath = "{included}"\n'
        f'[url "{origin}"]\n\tinsteadOf = {target}\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    item = make_targeted_todo()
    item.todo_target = target

    checkout = Path(ensure_worktree(str(workdir), item))

    assert git(checkout, "branch", "--show-current") == f"wt-{item.number}"
    assert (main / ".git" / "cloned-from").read_text().strip() == str(main.resolve())


@pytest.fixture
def case_insensitive_lookup(monkeypatch, tmp_path):
    exists = Path.exists

    def alias(spelling, actual):
        def case_insensitive_exists(path):
            if path.parent == tmp_path and path.name.startswith(".WORKDASH-CASE-"):
                return exists(path.with_name(path.name.lower()))
            return exists(actual if path == spelling else path)

        monkeypatch.setattr(Path, "exists", case_insensitive_exists)

    return alias


@pytest.mark.parametrize("fail", [False, True], ids=["success", "failure"])
@pytest.mark.parametrize("repo", ["owner/repo", "Owner/Repo"])
def test_distinct_worktrees_wait_for_the_same_incomplete_clone(
    tmp_path, case_insensitive_lookup, fail, repo
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release, following = Event(), Event(), Event()
    helper = MagicMock(spec=GitHelper)
    helper.find_worktree_for_branch.return_value = None
    helper.worktree_proves_item.return_value = False
    main = tmp_path / "owner_repo"
    ready = main / "cloned"
    case_insensitive_lookup(tmp_path / "Owner_Repo", main)

    def clone(_repo, path, **_kwargs):
        (path / "partial").write_text("checkout in progress")
        started.set()
        assert release.wait(5)
        if fail:
            raise RuntimeError("clone setup failed")
        (path / "cloned").write_text("HEAD")

    def create(_main, path, _branch, source, **_kwargs):
        path.write_text(f"{source} at {ready.read_text()}")

    helper.local_branch_exists.return_value = False
    helper.clone_github_repository.side_effect = clone
    helper.create_worktree.side_effect = create
    github = MagicMock()
    github.fetch_worktree_head.side_effect = lambda item: (f"feature-{item.number}", item.repo)

    def prepare(number):
        if number == 43:
            following.set()
        item = make_pr(number, repo=repo if number == 43 else "owner/repo")
        return Path(ensure_worktree(str(tmp_path), item, git=helper, github_client=github))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(prepare, 42)
        try:
            assert started.wait(5)
            assert (main / "partial").read_text() == "checkout in progress"
            assert (
                existing_worktree_for_branch(str(tmp_path), repo, "feature-42", git=helper) is None
            )
            helper.find_worktree_for_branch.assert_not_called()
            second = pool.submit(prepare, 43)
            assert following.wait(5)
            with pytest.raises(TimeoutError):
                second.result(0.2)
        finally:
            release.set()
        if fail:
            for call in (first, second):
                with pytest.raises(RuntimeError, match="clone setup failed"):
                    call.result(5)
            assert not main.exists()
            assert not (tmp_path / "owner_repo_42").exists()
            assert list(tmp_path.iterdir()) == []
            helper.create_worktree.assert_not_called()
        else:
            assert first.result(5).read_text() == "origin/feature-42 at HEAD"
            second_path = second.result(5)
            assert second_path.name == f"{repo.replace('/', '_')}_43"
            assert second_path.read_text() == "origin/feature-43 at HEAD"
    helper.clone_github_repository.assert_called_once_with("owner/repo", main, github_client=github)


@pytest.mark.parametrize("repo", ["owner/repo_42", "owner/Repo_42"])
def test_clone_cannot_take_a_path_reserved_for_worktree_creation(
    tmp_path, case_insensitive_lookup, repo
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()
    main = tmp_path / "owner_repo"
    main.mkdir()
    path = tmp_path / "owner_repo_42"
    case_insensitive_lookup(main_repo_path(str(tmp_path), repo), path)
    helper = MagicMock(spec=GitHelper)
    helper.worktree_proves_item.return_value = False
    helper.find_worktree_for_branch.return_value = None
    helper.repository_matches.side_effect = lambda candidate, repo: (
        (candidate, repo) == (main, "owner/repo")
    )
    github = MagicMock()
    github.fetch_worktree_head.side_effect = lambda item: (f"feature-{item.number}", item.repo)

    def create(_main, destination, *_args, **_kwargs):
        assert destination == path
        started.set()
        assert release.wait(5)
        destination.mkdir()
        (destination / "notes").write_text("checkout contents")

    helper.create_worktree.side_effect = create

    def prepare(item):
        return ensure_worktree(str(tmp_path), item, git=helper, github_client=github)

    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(prepare, make_pr(42))
        try:
            assert started.wait(5)
            competitor = pool.submit(prepare, make_pr(43, repo=repo))
            with pytest.raises(TimeoutError):
                competitor.result(0.2)
        finally:
            release.set()
        assert creator.result(5) == str(path)
        with pytest.raises(RuntimeError, match="belongs to a different repository"):
            competitor.result(5)

    helper.clone_github_repository.assert_not_called()
    assert (path / "notes").read_text() == "checkout contents"


def test_explicit_pr_lookup_does_not_reserve_worktree_creation(
    tmp_path, monkeypatch, checkout_clone
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import select_pull_request_checkout

    helper = GitHelper()
    issue, pr = make_issue(), make_pr(99)
    looking, release = Event(), Event()
    find = helper.find_worktree_for_branch

    def find_branch(main, branch):
        if branch == "issue-43":
            looking.set()
            assert release.wait(5)
        return find(main, branch)

    monkeypatch.setattr(helper, "find_worktree_for_branch", find_branch)
    monkeypatch.setattr(helper, "pull_ff_only", MagicMock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        selecting = pool.submit(
            select_pull_request_checkout,
            str(tmp_path),
            issue,
            pr,
            ("issue-43", pr.repo),
            explicit=True,
            git=helper,
        )
        try:
            assert looking.wait(5)
            creating = pool.submit(ensure_worktree, str(tmp_path), issue, git=helper)
            assert Path(creating.result(2)).name == "owner_repo_42"
        finally:
            release.set()
        assert selecting.result(5) is not None


def test_explicit_resume_does_not_wait_for_unused_fallback(tmp_path, monkeypatch, checkout_clone):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import select_pull_request_checkout

    main, git = checkout_clone
    helper = GitHelper()
    issue, pr = make_issue(), make_pr(43)
    expected = tmp_path / "owner_repo_42"
    git(main, "worktree", "add", str(expected), "issue-42")
    started, release = Event(), Event()

    def fail_pull(path):
        assert path == tmp_path / "owner_repo_43"
        started.set()
        assert release.wait(5)
        raise RuntimeError("unrelated checkout failed")

    monkeypatch.setattr(helper, "pull_ff_only", fail_pull)
    with ThreadPoolExecutor(max_workers=2) as pool:
        fallback = pool.submit(prepare_worktree, str(tmp_path), make_issue(43), git=helper)
        try:
            assert started.wait(5)
            selecting = pool.submit(
                select_pull_request_checkout,
                str(tmp_path),
                issue,
                pr,
                ("issue-42", pr.repo),
                explicit=True,
                git=helper,
            )
            selection = selecting.result(2)
            assert selection.path == expected
            assert selection.claim_paths == (expected,)
            assert selection.resolve(github_client=MagicMock()).path == expected
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="unrelated checkout failed"):
            fallback.result(5)


def test_explicit_resume_fallbacks_do_not_share_failure(tmp_path, monkeypatch, checkout_clone):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import select_pull_request_checkout

    main, git = checkout_clone
    helper = GitHelper()
    canonical = tmp_path / "owner_repo_42"
    git(main, "worktree", "add", str(canonical), "issue-42")
    heads = (("feature-a", "first/repo"), ("feature-b", "second/repo"))
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{main}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")
    for i, (branch, repo) in enumerate(heads, 1):
        remote = tmp_path / f"{branch}.git"
        git(tmp_path, "clone", "--bare", str(main), str(remote))
        git(remote, "branch", branch)
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", f"url.{remote}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", f"https://github.com/{repo}.git")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    github = MagicMock()
    github.clone_repository.side_effect = lambda repo, path: git(
        tmp_path, "clone", f"https://github.com/{repo}.git", str(path)
    )
    started, release = Event(), Event()
    create = helper.create_worktree

    def create_worktree(main, path, branch, *args, **kwargs):
        if branch == heads[0][0]:
            started.set()
            assert release.wait(10)
            raise RuntimeError("first fallback failed")
        return create(main, path, branch, *args, **kwargs)

    def prepare(number, head):
        selection = select_pull_request_checkout(
            str(tmp_path), make_issue(), make_pr(number), head, explicit=True, git=helper
        )
        checkout = selection.resolve(github_client=github)
        assert checkout.claim_paths == (canonical, checkout.path)
        checkout.refresh()
        return checkout.path

    monkeypatch.setattr(helper, "create_worktree", create_worktree)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(prepare, 98, heads[0])
        try:
            assert started.wait(5)
            second = pool.submit(prepare, 99, heads[1])
            path = second.result(5)
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="first fallback failed"):
            first.result(5)

    assert path == tmp_path / "second_repo_99"
    assert helper.branch_tracks_repository(path, *heads[1])
    assert helper.branch_tracks_repository(canonical, "issue-42", "owner/repo")
    assert not (tmp_path / "first_repo_98").exists()


def test_explicit_resume_does_not_replace_an_exact_checkout(tmp_path, checkout_clone):
    from workdash.repo_worktree import select_pull_request_checkout

    main, git = checkout_clone
    helper = GitHelper()
    issue, pr = make_issue(), make_pr(99)
    head = ("issue-42", pr.repo)
    canonical, fallback = tmp_path / "owner_repo_42", tmp_path / "owner_repo_99"
    git(main, "worktree", "add", str(canonical), head[0])
    selection = select_pull_request_checkout(
        str(tmp_path), issue, pr, head, explicit=True, git=helper
    )
    assert selection.path == canonical

    git(canonical, "switch", "issue-43")
    git(main, "worktree", "add", str(fallback), head[0])
    with pytest.raises(RuntimeError, match=r"Cannot verify worktree .*owner_repo_42"):
        selection.prepare(github_client=MagicMock())
    assert helper.branch_tracks_repository(fallback, *head)


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_fork_pr_on_default_branch(tmp_path, monkeypatch, checkout_clone, warm):
    main, git = checkout_clone
    fork = tmp_path / "fork.git"
    git(tmp_path, "clone", "--bare", str(main), str(fork))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for i, (origin, repo) in enumerate(((main, "owner/repo"), (fork, "fork/repo"))):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", f"url.{origin}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", f"https://github.com/{repo}.git")
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("main", "fork/repo")
    github.clone_repository.side_effect = lambda repo, path: git(
        tmp_path, "clone", f"https://github.com/{repo}.git", str(path)
    )
    workdir = str(tmp_path)
    pr = make_pr(99)
    clone = tmp_path / "fork_repo"
    if warm:
        git(tmp_path, "clone", "https://github.com/fork/repo.git", str(clone))
        assert Path(ensure_worktree(workdir, pr, github_client=github)) == clone
        github.clone_repository.assert_not_called()
    else:
        with pytest.raises(
            RuntimeError, match=r"(?s)Failed to create worktree for branch main:.*fork_repo"
        ):
            ensure_worktree(workdir, pr, github_client=github)
        assert existing_worktree_path(workdir, pr) is None
    assert GitHelper().branch_tracks_repository(clone, "main", "fork/repo")
    assert git(clone, "rev-parse", "HEAD") == git(fork, "rev-parse", "HEAD")


def test_merge_defers_while_fork_default_checkout_is_being_cloned(
    tmp_path, monkeypatch, checkout_clone
):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    from workdash.repo_worktree import analysis_worktree, select_pull_request_checkout

    main, git = checkout_clone
    origin = tmp_path / "fork.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    clone = tmp_path / "fork_repo"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    started, release = hook.with_suffix(".started"), hook.with_suffix(".release")
    hook.write_text(
        f'#!/bin/sh\n[ "$PWD" = "{clone}" ] || exit 0\n'
        'touch unpublished "$0.started"\n'
        'while [ ! -f "$0.release" ]; do sleep 0.02; done\n'
    )
    hook.chmod(0o755)
    url = "https://github.com/fork/repo.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", str(hooks))
    helper = GitHelper()
    github = MagicMock()
    github.clone_repository.side_effect = lambda repo, path: git(
        tmp_path, "clone", f"https://github.com/{repo}.git", str(path)
    )
    issue, pr = make_issue(), make_pr(99)
    sha = git(origin, "rev-parse", "main")

    def select():
        return select_pull_request_checkout(
            str(tmp_path),
            issue,
            pr,
            ("main", "fork/repo"),
            explicit=True,
            git=helper,
            wait_for_creation=False,
        )

    def merge_status(checkout):
        if checkout is None:
            return "defer"
        with checkout.protect_merge(sha, is_unclaimed=lambda: True) as status:
            return status

    def analyze():
        with analysis_worktree(
            str(tmp_path), make_issue(43, "fork/repo"), git=helper, github_client=github
        ) as path:
            assert git(path, "rev-parse", "HEAD") == sha

    before_clone = select()
    assert before_clone is not None
    with ThreadPoolExecutor(max_workers=1) as pool:
        analysis = pool.submit(analyze)
        try:
            deadline = monotonic() + 5
            while not started.exists() and monotonic() < deadline:
                sleep(0.02)
            assert started.exists(), "the clone checkout hook did not start"
            assert merge_status(select()) == "defer"
        finally:
            release.touch()
        analysis.result(5)

    assert merge_status(before_clone) == "defer"
    checkout = select()
    assert checkout is not None and checkout.path == clone
    assert merge_status(checkout) == "unpublished"


def test_fork_default_checkout_cannot_fast_forward_during_merge(
    tmp_path, monkeypatch, checkout_clone
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import select_pull_request_checkout

    main, git = checkout_clone
    fork = tmp_path / "fork.git"
    git(tmp_path, "clone", "--bare", str(main), str(fork))
    clone = tmp_path / "fork_repo"
    git(tmp_path, "clone", str(fork), str(clone))
    git(clone, "config", f"url.{fork}.insteadOf", "https://github.com/fork/repo.git")
    git(clone, "remote", "set-url", "origin", "https://github.com/fork/repo.git")
    old_head = git(clone, "rev-parse", "HEAD")
    advanced = git(
        fork,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        "main^{tree}",
        "-p",
        "main",
        "-m",
        "advance default branch",
    )
    git(fork, "update-ref", "refs/heads/main", advanced)
    hook = clone / ".git/hooks/post-merge"
    hook.write_text('#!/bin/sh\n[ "${PWD##*/}" != fork_repo ] || touch unpublished\n')
    hook.chmod(0o755)
    git(clone, "config", "--local", "core.hooksPath", str(hook.parent))

    helper = GitHelper()
    fetched, switch = Event(), Event()
    fast_forward = helper.fast_forward_default_branch

    def pause_after_fetch(path):
        fetched.set()
        assert switch.wait(5)
        fast_forward(path)

    monkeypatch.setattr(helper, "fast_forward_default_branch", pause_after_fetch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        creating = pool.submit(
            ensure_worktree, str(tmp_path), make_issue(43, "fork/repo"), git=helper
        )
        try:
            assert fetched.wait(5)
            checkout = select_pull_request_checkout(
                str(tmp_path),
                make_issue(),
                make_pr(99),
                ("main", "fork/repo"),
                explicit=True,
                git=helper,
                wait_for_creation=False,
            )
            assert checkout is not None and checkout.path == clone
            with checkout.protect_merge(old_head, is_unclaimed=lambda: True) as status:
                assert status == "authorized"
                switch.set()
                with pytest.raises(TimeoutError):
                    creating.result(0.5)
                assert git(clone, "rev-parse", "HEAD") == old_head
                assert git(clone, "status", "--porcelain") == ""
        finally:
            switch.set()
        assert creating.result(5) == str(tmp_path / "fork_repo_43")
    assert git(clone, "rev-parse", "HEAD") == advanced
    assert git(clone, "status", "--porcelain") == "?? unpublished"


@pytest.mark.parametrize("before_creation", [False, True])
def test_explicit_pr_selection_waits_for_issue_checkout(
    tmp_path, monkeypatch, checkout_clone, before_creation
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.repo_worktree import select_pull_request_checkout

    main, git = checkout_clone
    helper = GitHelper()
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    issue, pr = make_issue(), make_pr(99)
    started, release = Event(), Event()
    github = MagicMock()

    def pull(path):
        started.set()
        assert release.wait(5)

    def select():
        return select_pull_request_checkout(
            str(tmp_path), issue, pr, ("issue-43", pr.repo), explicit=True, git=helper
        )

    initial = select() if before_creation else None

    def prepare_pr():
        return (initial or select()).prepare(github_client=github)

    monkeypatch.setattr(helper, "pull_ff_only", pull)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creating_issue = pool.submit(
            ensure_worktree, str(tmp_path), issue, git=helper, github_client=github
        )
        try:
            assert started.wait(5)
            preparing_pr = pool.submit(prepare_pr)
            with pytest.raises(TimeoutError):
                preparing_pr.result(0.2)
        finally:
            release.set()
        assert Path(creating_issue.result(5)).name == "owner_repo_42"
        prepared = Path(preparing_pr.result(5))
    assert prepared.name == "owner_repo_99"
    assert git(prepared, "branch", "--show-current") == "issue-43"


@pytest.mark.parametrize("tracking_remote", ["origin", "upstream"])
def test_other_checkout_creation_finishes_during_post_merge_hook(
    tmp_path, monkeypatch, checkout_clone, tracking_remote
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic, sleep

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("issue-43", "owner/repo")
    contender = make_issue(43)
    if tracking_remote == "upstream":
        for owner in ("previous", "base"):
            url = f"https://github.com/{owner}/repo.git"
            git(main, "config", "--add", f"url.{remote}.insteadOf", url)
        git(main, "remote", "add", "upstream", "https://github.com/previous/repo.git")
        git(main, "fetch", "upstream")
        git(main, "branch", "--set-upstream-to=upstream/issue-42", "issue-42")
        contender = make_pr(43, repo="base/repo")
    existing = tmp_path / "owner_repo_42"
    git(main, "worktree", "add", str(existing), "issue-42")
    old = git(existing, "rev-parse", "HEAD")
    new = git(
        remote,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        f"{old}^{{tree}}",
        "-p",
        old,
        "-m",
        "advance issue-42",
    )
    git(remote, "update-ref", "refs/heads/issue-42", new)
    git(main, "branch", "-D", "issue-43")
    hook = main / ".git/hooks/post-merge"
    merged, release = tmp_path / "merged", tmp_path / "release"
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ "$PWD" = "{existing}" ]; then\n'
        f'  touch "{merged}"\n'
        f'  while [ ! -f "{release}" ]; do sleep 0.02; done\n'
        "fi\n"
    )
    hook.chmod(0o755)
    git(main, "config", "--local", "core.hooksPath", str(hook.parent))
    helper = GitHelper()
    fetch_waiting = Event()
    fetch_head_lock = helper.checkout_refresh_lock

    def observe_fetch_head(path):
        if path == existing and merged.exists():
            fetch_waiting.set()
        return fetch_head_lock(path)

    def refresh():
        ensure_worktree(str(tmp_path), make_issue(42), git=helper)

    monkeypatch.setattr(helper, "checkout_refresh_lock", observe_fetch_head)
    with ThreadPoolExecutor(max_workers=3) as pool:
        refreshing = pool.submit(refresh)
        try:
            deadline = monotonic() + 5
            while not merged.exists() and monotonic() < deadline:
                sleep(0.02)
            assert merged.exists(), "refresh did not reach the post-merge hook"
            assert git(existing, "rev-parse", "HEAD") == new
            waiting = pool.submit(refresh)
            assert fetch_waiting.wait(5)
            creating = pool.submit(ensure_worktree, str(tmp_path), contender, github_client=github)
            checkout = Path(creating.result(3))
            assert git(checkout, "rev-parse", "HEAD") == git(remote, "rev-parse", "issue-43")
            assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-43"
            assert not refreshing.done()
        finally:
            release.touch()
        refreshing.result(5)
        waiting.result(5)


def test_failed_tracking_config_leaves_issue_checkout_retryable(tmp_path, checkout_clone):
    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "branch", "-D", "issue-42")
    checkout = tmp_path / "owner_repo_42"
    lock = main / ".git/config.lock"
    lock.touch()
    try:
        with pytest.raises(
            RuntimeError, match=r"Failed to create worktree for branch issue-42:.*config"
        ):
            ensure_worktree(str(tmp_path), make_issue(42))
        assert not GitHelper().local_branch_exists(main, "issue-42")
        assert not checkout.exists()
        assert (
            f"worktree {checkout}" not in git(main, "worktree", "list", "--porcelain").splitlines()
        )
    finally:
        lock.unlink()
    new = git(
        remote,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        "issue-42^{tree}",
        "-p",
        "issue-42",
        "-m",
        "advance before retry",
    )
    git(remote, "update-ref", "refs/heads/issue-42", new)
    assert ensure_worktree(str(tmp_path), make_issue(42)) == str(checkout)
    assert git(checkout, "rev-parse", "HEAD") == new
    assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-42"


@pytest.mark.parametrize("configuration", ["matching_remote", "matching_merge", "wrong_fetch_url"])
def test_new_pr_checkout_uses_effective_upstream_with_matching_global_remote(
    tmp_path, monkeypatch, checkout_clone, configuration
):
    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(main, "branch", "feature")
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "branch", "-D", "feature")
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    git(main, "config", "--global", "branch.feature.remote", "origin")
    if configuration == "matching_merge":
        git(main, "config", "--global", "branch.feature.merge", "refs/heads/feature")
    elif configuration == "wrong_fetch_url":
        other = tmp_path / "other.git"
        git(tmp_path, "clone", "--bare", str(remote), str(other))
        wrong_tip = git(
            other,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit-tree",
            "feature^{tree}",
            "-p",
            "feature",
            "-m",
            "different repository's feature",
        )
        git(other, "update-ref", "refs/heads/feature", wrong_tip)
        other_url = "https://github.com/other/repo.git"
        git(main, "config", f"url.{other}.insteadOf", other_url)
        git(main, "config", "--global", "remote.origin.url", other_url)
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")

    if configuration == "wrong_fetch_url":
        with pytest.raises(RuntimeError, match="Cannot verify worktree.*owner/repo.*feature"):
            ensure_worktree(str(tmp_path), make_pr(42), github_client=github)
        assert git(main, "rev-parse", "origin/feature") == wrong_tip
        assert existing_worktree_path(str(tmp_path), make_pr(42)) is None
        return

    checkout = Path(ensure_worktree(str(tmp_path), make_pr(42), github_client=github))

    assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/feature"
    assert git(checkout, "rev-parse", "HEAD") == git(remote, "rev-parse", "feature")
    assert git(checkout, "config", "--get-all", "branch.feature.remote").splitlines() == [
        "origin",
        "origin",
    ]


@pytest.mark.parametrize("tracking_remote", ["alternate", "origin"])
def test_pr_creation_coordinates_pull_from_same_remote(tmp_path, checkout_clone, tracking_remote):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "remote.origin.tagOpt", "--no-tags")
    git(main, "remote", "add", "alternate", str(remote))
    git(main, "fetch", tracking_remote)
    git(main, "config", "branch.issue-42.remote", tracking_remote)
    existing = tmp_path / "owner_repo_42"
    git(main, "worktree", "add", str(existing), "issue-42")
    old = git(existing, "rev-parse", "HEAD")
    new = git(
        remote,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        f"{old}^{{tree}}",
        "-p",
        old,
        "-m",
        "advance alternate",
    )
    git(remote, "update-ref", "refs/heads/issue-42", new)
    hook = main / ".git/hooks/reference-transaction"
    fetching, release = tmp_path / "fetching", tmp_path / "release"
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = prepared ] && grep -q "refs/remotes/{tracking_remote}/issue-42" && mkdir "{fetching}" 2>/dev/null; then\n'
        f'  while [ ! -f "{release}" ]; do sleep 0.02; done\n'
        "fi\n"
    )
    hook.chmod(0o755)
    git(main, "config", "--local", "core.hooksPath", str(hook.parent))
    git(main, "update-ref", "refs/remotes/origin/main", old)
    git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("issue-43", "owner/repo")

    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshing = pool.submit(ensure_worktree, str(tmp_path), make_issue(42))
        try:
            deadline = monotonic() + 5
            while not fetching.exists() and monotonic() < deadline:
                sleep(0.02)
            assert fetching.exists(), "refresh did not use the configured tracking remote"
            creating = pool.submit(
                ensure_worktree, str(tmp_path), make_pr(43), github_client=github
            )
            if tracking_remote == "origin":
                with pytest.raises(TimeoutError):
                    creating.result(0.3)
            else:
                assert Path(creating.result(3)).name == "owner_repo_43"
                assert not refreshing.done()
        finally:
            release.touch()
        assert refreshing.result(5) == str(existing)
        checkout = Path(creating.result(5))
    assert git(checkout, "branch", "--show-current") == "issue-43"
    assert git(existing, "rev-parse", "HEAD") == new


@pytest.mark.parametrize("review_remote", ["private-fork", "origin"])
def test_pr_creation_coordinates_review_fetch_for_same_remote(
    tmp_path, checkout_clone, review_remote
):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "remote.origin.tagOpt", "--no-tags")
    git(main, "remote", "add", "private-fork", "https://github.com/fork/repo.git")
    git(main, "config", "--add", f"url.{origin}.insteadOf", "https://github.com/fork/repo.git")
    review_source = tmp_path / "review-source"
    git(main, "worktree", "add", "--detach", str(review_source), "HEAD")
    old = git(main, "rev-parse", "HEAD")
    git(main, "update-ref", "refs/remotes/origin/main", old)
    new = git(
        origin,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        f"{old}^{{tree}}",
        "-p",
        old,
        "-m",
        "advance default and review branch",
    )
    git(origin, "update-ref", "refs/heads/main", new)
    git(origin, "update-ref", "refs/heads/issue-43", new)
    hook = main / ".git/hooks/reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = prepared ] && grep -q "refs/remotes/origin/main" && mkdir "{tmp_path}/fetching" 2>/dev/null; then\n'
        f'  while [ ! -f "{tmp_path}/release" ]; do sleep 0.02; done\n'
        "fi\n"
    )
    hook.chmod(0o755)
    git(main, "config", "--local", "core.hooksPath", str(hook.parent))
    github = MagicMock()
    github.fetch_worktree_head.side_effect = lambda item: (f"issue-{item.number}", item.repo)

    def prepare(number):
        return ensure_worktree(str(tmp_path), make_pr(number), github_client=github)

    def fetch_review_head():
        head_repo = "owner/repo" if review_remote == "origin" else "fork/repo"
        GitHelper().fetch_pull_request_head(review_source, "owner/repo", ("issue-43", head_repo))

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(prepare, 42)
        try:
            deadline = monotonic() + 5
            while not (tmp_path / "fetching").exists() and monotonic() < deadline:
                sleep(0.02)
            assert (tmp_path / "fetching").is_dir()
            second = pool.submit(prepare, 43)
            reviewing = pool.submit(fetch_review_head)
            if review_remote == "origin":
                with pytest.raises(TimeoutError):
                    reviewing.result(0.3)
            else:
                reviewing.result(3)
                assert not first.done()
            with pytest.raises(TimeoutError):
                second.result(0.3)
        finally:
            (tmp_path / "release").touch()
        reviewing.result(5)
        assert {Path(call.result(5)).name for call in (first, second)} == {
            "owner_repo_42",
            "owner_repo_43",
        }
    assert git(main, "rev-parse", "origin/main") == new
    assert git(main, "rev-parse", f"refs/remotes/{review_remote}/issue-43") == new


def test_fork_pr_keeps_its_upstream_until_publication(tmp_path, monkeypatch, checkout_clone):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    main, git = checkout_clone
    for repo in ("owner/repo", "first/repo", "second/repo"):
        remote = tmp_path / f"{repo.split('/')[0]}.git"
        git(tmp_path, "clone", "--bare", str(main), str(remote))
        git(main, "config", f"url.{remote}.insteadOf", f"https://github.com/{repo}.git")
        if repo != "owner/repo":
            git(remote, "branch", "-m", "main", f"{remote.stem}-base")
    git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(main, "branch", "issue-44")
    git(main, "branch", "--set-upstream-to=origin/main", "issue-44")
    github = MagicMock()
    github.fetch_worktree_head.side_effect = lambda item: (f"issue-{item.number}", "owner/repo")
    first_pr = make_pr(42, repo="first/repo")
    first_path = tmp_path / "owner_repo_42"
    adding, release, following, retargeting = Event(), Event(), Event(), Event()
    published_before_retarget = []
    run = subprocess.run

    def run_git(command, **kwargs):
        if command == ["git", "fetch"]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if command[:4] == ["git", "remote", "set-url", "upstream"]:
            published_before_retarget.append(existing_worktree_path(str(tmp_path), first_pr))
            retargeting.set()
        result = run(command, **kwargs)
        if command == ["git", "worktree", "add", str(first_path), "issue-42"]:
            adding.set()
            assert release.wait(5)
        return result

    def prepare(item):
        if item.number == 43:
            following.set()
        return ensure_worktree(str(tmp_path), item, github_client=github)

    monkeypatch.setattr(subprocess, "run", run_git)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(prepare, first_pr)
        try:
            assert adding.wait(5)
            assert existing_worktree_path(str(tmp_path), first_pr) is None
            second = pool.submit(prepare, make_pr(43, repo="second/repo"))
            assert following.wait(5)
            unrelated = pool.submit(prepare, make_issue(44))
            assert unrelated.result(3) == str(tmp_path / "owner_repo_44")
            assert not retargeting.wait(0.2)
        finally:
            release.set()
        assert first.result(5) == str(first_path)
        assert second.result(5) == str(tmp_path / "owner_repo_43")
    assert published_before_retarget == [first_path]
    assert git(main, "branch", "-r", "--list", "upstream/*-base") == "upstream/second-base"


@pytest.mark.parametrize("action", ["refresh", "review"])
def test_pr_uses_configured_upstream_before_it_is_retargeted(
    tmp_path, monkeypatch, checkout_clone, action
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from workdash.config import AgentConfig, WorkdashConfig
    from workdash.control import session as control

    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    main, git = checkout_clone
    base, other = tmp_path / "base.git", tmp_path / "other.git"
    for remote in (base, other):
        git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(other, "branch", "-m", "main", "other-base")
    git(main, "config", f"url.{base}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "--add", f"url.{base}.insteadOf", "git@github.com:base/repo.git")
    git(main, "config", f"url.{other}.insteadOf", "https://github.com/other/repo.git")
    git(main, "remote", "add", "upstream", "git@github.com:base/repo.git")
    checkout = tmp_path / "owner_repo_42"
    git(main, "worktree", "add", str(checkout), "issue-42")
    fetch = ["git", "fetch", "--prune", "--no-write-fetch-head", "upstream"]
    if action == "review":
        git(
            main,
            "config",
            "remote.origin.fetch",
            "+refs/heads/issue-42:refs/remotes/origin/issue-42",
        )
        head = git(
            base,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit-tree",
            "HEAD^{tree}",
            "-p",
            "HEAD",
            "-m",
            "review head",
        )
        git(base, "update-ref", "refs/heads/review-head", head)
        git(other, "update-ref", "refs/heads/review-head", "HEAD")
        fetch = ["git", "fetch", "--no-write-fetch-head", "upstream", "refs/heads/review-head"]
        pr = make_pr()
        backend = MagicMock()
        backend.github_client.fetch_launch_context.return_value = {"state": "OPEN"}
        backend.github_client.work_pull_request.return_value.state = "OPEN"
        backend.github_client.work_pull_request.return_value.head_sha = head
        backend.github_client.fetch_worktree_head.return_value = ("review-head", "base/repo")
        session = control.WorkdashSession(
            config=WorkdashConfig(
                workdir=str(tmp_path), agents={"agent": AgentConfig(analyze="agent -p")}
            ),
            backend=backend,
            work_items=[pr],
            suggestion_markers={},
            zellij_session="test-review",
            primary_address=("127.0.0.1", 18765),
        )

        def review_agent(*args, cwd, **kwargs):
            assert git(cwd, "rev-parse", "HEAD") == head
            return {"status": "reviewed"}

        monkeypatch.setattr(control, "review_pull_request", review_agent)

    fetching, release, retargeted = Event(), Event(), Event()
    run = subprocess.run
    fetched = []

    def observe_fetch(command, **kwargs):
        if command == fetch and kwargs["cwd"] == checkout:
            fetching.set()
            assert release.wait(5)
            result = run(command, **kwargs)
            if action == "refresh":
                fetched.append(
                    git(checkout, "branch", "-r", "--list", "upstream/main", "upstream/other-base")
                )
            return result
        result = run(command, **kwargs)
        if command[:4] == ["git", "remote", "set-url", "upstream"]:
            retargeted.set()
        return result

    monkeypatch.setattr(subprocess, "run", observe_fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        if action == "review":
            first = pool.submit(session.review, target="owner/repo#PR-42")
        else:
            first = pool.submit(ensure_worktree, str(tmp_path), make_pr(repo="base/repo"))
        try:
            assert fetching.wait(5), "PR did not fetch from its configured upstream"
            other_fetch = pool.submit(GitHelper().fetch_upstream, main, "other/repo")
            retargeted.wait(1)
        finally:
            release.set()
        if action == "review":
            assert first.result(5)["status"] == "reviewed"
        else:
            assert first.result(5) == str(checkout)
            assert fetched == ["upstream/main"]
        other_fetch.result(5)

    assert git(main, "rev-parse", "upstream/other-base") == git(other, "rev-parse", "HEAD")


def test_sha_inspection_does_not_wait_for_tracking_fetch(tmp_path, monkeypatch, checkout_clone):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "fetch.prune", "true")
    git(main, "config", "fetch.pruneTags", "true")
    git(main, "config", "remote.origin.tagOpt", "--no-tags")
    git(main, "tag", "local-only")
    checkout = tmp_path / "inspection"
    git(main, "worktree", "add", "--detach", str(checkout), "HEAD")
    git(checkout, "fetch", "--no-prune", "--no-prune-tags", "origin", "main")
    fetch_head = GitHelper().get_git_path("FETCH_HEAD", checkout)
    previous_fetch = fetch_head.read_bytes()
    old = git(main, "rev-parse", "HEAD")
    head = git(
        origin,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        f"{old}^{{tree}}",
        "-p",
        old,
        "-m",
        "published work",
    )
    git(origin, "update-ref", "refs/heads/issue-43", head)

    fetching, release = Event(), Event()
    run = subprocess.run

    def pause_branch_fetch(command, *args, **kwargs):
        if command == [
            "git",
            "fetch",
            "--no-write-fetch-head",
            "origin",
            "+refs/heads/main:refs/remotes/origin/main",
        ]:
            fetching.set()
            assert release.wait(5)
        return run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", pause_branch_fetch)
    helper = GitHelper()
    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshing = pool.submit(helper.fetch_origin_branch, main, "main")
        try:
            assert fetching.wait(5)
            inspecting = pool.submit(
                helper.has_unpublished_work, checkout, head, published_repo="owner/repo"
            )
            assert inspecting.result(2) is False
        finally:
            release.set()
        assert refreshing.result(5)
        assert inspecting.result(5) is False
    assert git(checkout, "rev-parse", "HEAD") == old
    assert fetch_head.read_bytes() == previous_fetch
    assert git(checkout, "tag") == "local-only"


@pytest.mark.parametrize("paused_at", ["clone", "worktree"])
def test_case_distinct_forge_checkouts_do_not_wait_or_share_failure(
    tmp_path, monkeypatch, checkout_clone, paused_at
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    origin, git = checkout_clone
    workdir = tmp_path / "work"
    workdir.mkdir()
    probe = workdir / "probe"
    probe.touch()
    if (workdir / "PROBE").exists():
        pytest.skip("requires a case-sensitive workdir")
    probe.unlink()
    upper = "https://forge.example/owner/Project.git"
    lower = "https://forge.example/owner/project.git"
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text(f'[url "{origin}"]\n\tinsteadOf = {upper}\n\tinsteadOf = {lower}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    helper = GitHelper()
    clone, create = helper.clone_repository, helper.create_worktree
    started, release = Event(), Event()

    def fail_clone(url, main):
        if url == upper and paused_at == "clone":
            started.set()
            assert release.wait(5)
            raise RuntimeError("uppercase checkout failed")
        clone(url, main)

    def fail_worktree(main, path, *args, **kwargs):
        if main.name == "owner_Project" and paused_at == "worktree":
            started.set()
            assert release.wait(5)
            raise RuntimeError("uppercase checkout failed")
        create(main, path, *args, **kwargs)

    monkeypatch.setattr(helper, "clone_repository", fail_clone)
    monkeypatch.setattr(helper, "create_worktree", fail_worktree)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            ensure_worktree, str(workdir), make_targeted_todo(target=upper), git=helper
        )
        try:
            assert started.wait(5)
            second = pool.submit(
                ensure_worktree, str(workdir), make_targeted_todo(target=lower), git=helper
            )
            checkout = Path(second.result(2))
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="uppercase checkout failed"):
            first.result(5)

    assert helper.repository_matches(checkout, lower)
    assert git(checkout, "branch", "--show-current") == "wt-110"
    assert not (workdir / "owner_Project_todo_110").exists()


@pytest.mark.parametrize("phase", ["before_fetch", "post_merge"])
def test_resumed_pr_refresh_checks_identity_when_upstream_can_be_retargeted(
    tmp_path, monkeypatch, checkout_clone, phase
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic, sleep

    from workdash.repo_worktree import select_pull_request_checkout

    main, git = checkout_clone
    for owner in ("fork", "other"):
        remote = tmp_path / owner
        git(tmp_path, "clone", "--bare", str(main), str(remote))
        url = f"https://github.com/{owner}/repo.git"
        git(main, "config", f"url.{remote}.insteadOf", url)
        commit = git(
            remote,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit-tree",
            "HEAD^{tree}",
            "-p",
            "HEAD",
            "-m",
            owner,
        )
        git(remote, "update-ref", "refs/heads/issue-42", commit)
    expected = git(tmp_path / "fork", "rev-parse", "issue-42")
    git(main, "remote", "add", "upstream", "https://github.com/fork/repo.git")
    git(main, "fetch", "upstream")
    git(main, "branch", "--set-upstream-to=upstream/issue-42", "issue-42")
    path = tmp_path / "owner_repo_42"
    git(main, "worktree", "add", str(path), "issue-42")
    helper = GitHelper()
    selection = select_pull_request_checkout(
        str(tmp_path),
        make_issue(),
        make_pr(99),
        ("issue-42", "fork/repo"),
        explicit=True,
        git=helper,
    )
    checkout = selection.resolve(github_client=MagicMock())
    assert checkout.path == path
    verified, release, retargeting = Event(), Event(), Event()
    tracks_repository = helper.branch_tracks_repository

    def pause_after_verification(*args):
        matches = tracks_repository(*args)
        if not verified.is_set():
            verified.set()
            assert release.wait(5)
        return matches

    def retarget():
        retargeting.set()
        GitHelper().fetch_upstream(main, "other/repo")

    merged, release_hook = tmp_path / "merged", tmp_path / "release-hook"
    if phase == "before_fetch":
        monkeypatch.setattr(helper, "branch_tracks_repository", pause_after_verification)
    else:
        hook = main / ".git/hooks/post-merge"
        hook.write_text(
            f'#!/bin/sh\ntouch "{merged}"\nwhile [ ! -f "{release_hook}" ]; do sleep 0.02; done\n'
        )
        hook.chmod(0o755)
        git(main, "config", "--local", "core.hooksPath", str(hook.parent))
    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshing = pool.submit(checkout.refresh)
        try:
            if phase == "before_fetch":
                assert verified.wait(5)
            else:
                deadline = monotonic() + 5
                while not merged.exists() and monotonic() < deadline:
                    sleep(0.02)
                assert merged.exists(), "refresh did not reach post-merge"
                assert git(path, "rev-parse", "HEAD") == expected
            changing = pool.submit(retarget)
            assert retargeting.wait(5)
            if phase == "before_fetch":
                with pytest.raises(TimeoutError):
                    changing.result(0.5)
            else:
                changing.result(3)
                assert not refreshing.done()
        finally:
            release.set()
            release_hook.touch()
        changing.result(5)
        error = refreshing.exception(5)
        # After fetch, either the final check or the retarget can win the URL lock.
        if phase == "post_merge" or error is not None:
            assert isinstance(error, RuntimeError)
            assert "Cannot verify worktree" in str(error)

    assert git(path, "rev-parse", "HEAD") == expected
    git(path, "reset", "--hard", "main")
    with pytest.raises(RuntimeError, match="Cannot verify worktree"):
        checkout.refresh()
    assert git(path, "rev-parse", "HEAD") == git(main, "rev-parse", "main")


def test_analysis_reports_git_refresh_failure(tmp_path, monkeypatch, checkout_clone):
    from workdash.repo_worktree import analysis_worktree

    main, _ = checkout_clone
    helper = GitHelper()
    error = "fatal: failed to read .git/worktrees/linked/commondir: Success"
    refresh = MagicMock(side_effect=subprocess.CalledProcessError(1, "git fetch", stderr=error))
    monkeypatch.setattr(helper, "refresh_origin_head", refresh)
    with (
        pytest.raises(RuntimeError, match=r"Failed to refresh origin/HEAD.*commondir"),
        analysis_worktree(str(tmp_path), make_issue(), git=helper, github_client=MagicMock()),
    ):
        pytest.fail("analysis must not run with an unrefreshed checkout")
    refresh.assert_called_once_with(main, configure_fetch=False)
