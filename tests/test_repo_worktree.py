"""Tests for workdash.repo_worktree — worktree management for work items."""

import json
import os
import subprocess
import tempfile
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from unittest.mock import ANY, MagicMock

import pytest

import workdash.git as git_module
import workdash.repo_worktree as worktree_module
from workdash.control.httpserver.app import make_control_app
from workdash.editors import EditorConfig
from workdash.git import GitHelper
from workdash.github_client import GitHubClient, todo_target_from_body
from workdash.models import WorkItem, WorkItemKind, WorkItemType, display_repo
from workdash.repo_worktree import (
    ReviewCheckout,
    ensure_worktree,
    existing_terminal_worktree,
    existing_worktree_for_branch,
    existing_worktree_path,
    main_repo_path,
    prepare_branch_diff,
    prepare_review_checkout,
    prepare_worktree,
    select_pull_request_checkout,
    worktree_path,
)

_FETCH = ["git", "-c", "fetch.hideRefs=worktrees/", "fetch"]

_SAME_REPO_HEAD_INFO = json.dumps(
    {
        "headRefName": "feature-branch",
        "headRepository": {"name": "repo"},
        "headRepositoryOwner": {"login": "owner"},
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


def _simulate_checkout_git(cmd, cwd, origin="https://github.com/owner/repo.git"):
    if cmd[:4] == ["git", "rev-parse", "--path-format=absolute", "--git-path"]:
        return subprocess.CompletedProcess(cmd, 0, stdout=str(cwd / ".git" / cmd[-1]))
    if cmd == ["git", "rev-parse", "--verify", "HEAD"]:
        return subprocess.CompletedProcess(cmd, 0, stdout=b"a" * 40 + b"\n", stderr=b"")
    if cmd == ["git", "rev-parse", "--verify", "origin/main^{commit}"]:
        return subprocess.CompletedProcess(cmd, 0, stdout="a" * 40 + "\n", stderr="")
    if cmd[:5] == ["git", "diff", "--name-only", "--no-renames", "-z"]:
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
    if cmd == ["git", "reset", "--hard", "--no-recurse-submodules"]:
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    if cmd[:4] == ["git", "config", "--null", "--get-regexp"] or cmd[:7] == [
        "git",
        "config",
        "--includes",
        "--type=path",
        "--null",
        "--show-origin",
        "--get-regexp",
    ]:
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")
    if cmd == ["git", "rev-parse", "--show-toplevel"] and cwd.name == "owner_repo":
        return _git_show_toplevel(cmd, cwd)
    if (
        cmd == ["git", "config", "--local", "--get", "remote.origin.url"]
        and cwd.name == "owner_repo"
    ):
        return subprocess.CompletedProcess(cmd, 0, stdout=origin, stderr="")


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
def test_ensure_worktree_clones_fetches_and_creates_for_pr(tmp_path, local_origin, linked):
    origin, git, github = local_origin
    item = make_linked_pr() if linked else make_pr()
    workdir = tmp_path / "work"
    checkout = Path(ensure_worktree(str(workdir), item, github_client=github))

    assert checkout == workdir / ("owner_repo_41830" if linked else "owner_repo_42")
    assert git(checkout, "rev-parse", "HEAD") == git(origin, "rev-parse", "feature-branch")
    assert GitHelper().branch_tracks_repository(checkout, "feature-branch", "owner/repo")
    github.clone_repository.assert_called_once_with("owner/repo", workdir / "owner_repo")


@pytest.mark.parametrize("linked", [False, True])
def test_ensure_worktree_fork_pr_clones_from_fork_and_fetches_upstream(
    tmp_path, fork_comparison, linked
):
    main, fork, git, github = fork_comparison
    pr = make_linked_pr(99, 42) if linked else make_pr(99)
    checkout = Path(ensure_worktree(str(tmp_path), pr, github_client=github))
    assert checkout.name == ("fork_repo_42" if linked else "fork_repo_99")
    assert git(checkout, "rev-parse", "HEAD") == git(fork, "rev-parse", "issue-42")
    assert git(checkout, "rev-parse", "upstream/main") == git(main, "rev-parse", "main")
    assert GitHelper().branch_tracks_repository(checkout, "issue-42", "fork/repo")
    github.clone_repository.assert_called_once_with("fork/repo", tmp_path / "fork_repo")
    github.fetch_worktree_head.reset_mock()
    assert ensure_worktree(str(tmp_path), pr, github_client=github) == str(checkout)
    github.fetch_worktree_head.assert_not_called()


@pytest.mark.parametrize("can_link", [True, False], ids=["linked", "local-fallback"])
def test_ensure_worktree_clones_and_creates_for_issue(tmp_path, local_origin, can_link):
    origin, git, github = local_origin
    git(origin, "branch", "-D", "issue-42")

    def link(repo, number, branch):
        if not can_link:
            raise RuntimeError("Cannot link branch")
        git(origin, "branch", branch)

    github.create_issue_branch.side_effect = link
    workdir = tmp_path / "work"
    checkout = Path(ensure_worktree(str(workdir), make_issue(), github_client=github))

    assert checkout == workdir / "owner_repo_42"
    assert git(checkout, "branch", "--show-current") == "issue-42"
    assert git(checkout, "rev-parse", "HEAD") == git(origin, "rev-parse", "main")
    assert GitHelper().remote_branch_exists(checkout, "issue-42") is can_link
    github.clone_repository.assert_called_once_with("owner/repo", workdir / "owner_repo")
    github.create_issue_branch.assert_called_once_with("owner/repo", 42, "issue-42")
    github.fetch_worktree_head.assert_not_called()


def test_ensure_worktree_fetches_existing_main_for_pr(tmp_path, local_origin):
    origin, git, github = local_origin
    workdir = tmp_path / "work"
    git(tmp_path, "clone", "https://github.com/owner/repo.git", str(workdir / "owner_repo"))
    git(origin, "switch", "feature-branch")
    git(origin, "commit", "--allow-empty", "-m", "New PR commit")
    git(origin, "switch", "main")

    checkout = Path(ensure_worktree(str(workdir), make_pr(), github_client=github))
    assert checkout == workdir / "owner_repo_42"
    assert git(checkout, "rev-parse", "HEAD") == git(origin, "rev-parse", "feature-branch")
    assert GitHelper().branch_tracks_repository(checkout, "feature-branch", "owner/repo")
    github.clone_repository.assert_not_called()


def test_ensure_worktree_fetches_existing_main_for_issue(tmp_path, local_origin):
    origin, git, github = local_origin
    workdir = tmp_path / "work"
    main = workdir / "owner_repo"
    git(tmp_path, "clone", "https://github.com/owner/repo.git", str(main))
    git(origin, "commit", "--allow-empty", "-m", "New default branch commit")
    git(origin, "branch", "-f", "issue-42", "HEAD")

    checkout = Path(ensure_worktree(str(workdir), make_issue(), github_client=github))
    assert checkout == workdir / "owner_repo_42"
    assert (
        git(checkout, "rev-parse", "HEAD")
        == git(main, "rev-parse", "HEAD")
        == git(origin, "rev-parse", "HEAD")
    )
    assert GitHelper().branch_tracks_repository(checkout, "issue-42", "owner/repo")
    github.clone_repository.assert_not_called()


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
        origin = target if ":" in target else "https://github.com/owner/repo.git"
        if result := _simulate_checkout_git(cmd, kwargs.get("cwd"), origin):
            return result
        calls.append(list(cmd))
        if cmd[: len(clone_command)] == clone_command:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd == ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin/main\n", stderr="")
        if cmd[:3] == ["git", "worktree", "add"]:
            Path(cmd[-2]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["git", "show-ref"] or cmd[:3] == ["git", "worktree", "list"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[0] == "git" and cmd[:2] != ["git", "clone"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = ensure_worktree(str(tmp_path), make_targeted_todo(target=target))

    assert result == str(tmp_path / "owner_repo_todo_110")
    assert [
        *clone_command,
        target,
        str(tmp_path / "owner_repo"),
    ] in calls
    assert not any(cmd[:3] == ["gh", "issue", "view"] for cmd in calls)
    if clone_command[0] == "git":
        assert not any(cmd[0] == "gh" for cmd in calls)
    wt_add = next(cmd for cmd in calls if cmd[:3] == ["git", "worktree", "add"])
    assert ["git", "branch", "wt-110", "origin/HEAD"] in calls
    assert wt_add[4:] == [result, "wt-110"]
    assert calls.index(
        [*_FETCH, "--atomic", "--prune", "--no-write-fetch-head", "origin"]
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
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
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
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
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
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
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
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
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
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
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
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) == candidate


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
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert existing_worktree_path(str(tmp_path), make_pr()) is None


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
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path, **kwargs: None)
    fetches = []
    monkeypatch.setattr(
        GitHelper,
        "fetch_upstream",
        lambda self, path: fetches.append(path),
    )
    monkeypatch.setattr(
        GitHubClient, "fetch_worktree_head", lambda *args: pytest.fail("unexpected lookup")
    )

    assert ensure_worktree(str(tmp_path), make_pr(repo="owner/repo")) == str(path)
    assert fetches == [path]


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
        if cmd[-1] == "remote.upstream.url":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:4] == ["git", "rev-parse", "--path-format=absolute", "--git-path"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git" / cmd[-1]))
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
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
        if cmd[-1] == "remote.upstream.url":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd[:4] == ["git", "rev-parse", "--path-format=absolute", "--git-path"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=str(kwargs["cwd"] / ".git" / cmd[-1]))
        if cmd[:2] == ["git", "for-each-ref"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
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
        if cmd[:4] == _FETCH:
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

    assert not any(cmd[:4] == _FETCH for cmd in calls)
    assert not any(c[0] == "git" and c[1] == "worktree" and c[2] == "add" for c in calls)


def test_ensure_worktree_does_not_pull_unrelated_number_suffix_dir(tmp_path, local_origin):
    _, git, github = local_origin
    workdir = tmp_path / "work"
    workdir.mkdir()
    scratch = workdir / "other_scratch_42"
    git(workdir, "init", str(scratch))
    git(scratch, "remote", "add", "origin", "https://github.com/other/scratch.git")
    (scratch / "draft.txt").write_text("unrelated work")

    checkout = ensure_worktree(str(workdir), make_pr(), github_client=github)
    assert Path(checkout).name == "owner_repo_42"
    assert git(scratch, "status", "--porcelain") == "?? draft.txt"
    assert (scratch / "draft.txt").read_text() == "unrelated work"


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
    assert not any(cmd[:4] == _FETCH or cmd[1] in {"worktree", "repo"} for cmd in calls)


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


@pytest.mark.parametrize("hook_fails", [False, True], ids=["checkout", "rollback"])
def test_pr_reuses_local_branch_created_by_fetch(tmp_path, local_origin, hook_fails):
    origin, git, github = local_origin
    main = tmp_path / "work/owner_repo"
    github.clone_repository("owner/repo", main)
    branch = "feature-branch"
    git(main, "config", "--add", "remote.origin.fetch", f"+refs/heads/{branch}:refs/heads/{branch}")
    helper = GitHelper()
    assert not helper.local_branch_exists(main, branch)
    if hook_fails:
        hook = main / ".git/hooks/post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with pytest.raises(RuntimeError, match=r"Failed to create worktree.*exit 1\)"):
            ensure_worktree(str(main.parent), make_pr(), github_client=github)
        assert not (main.parent / "owner_repo_42").exists()
    else:
        checkout = Path(ensure_worktree(str(main.parent), make_pr(), github_client=github))
        assert helper.branch_tracks_repository(checkout, branch, "owner/repo")
        assert git(checkout, "rev-parse", "HEAD") == git(origin, "rev-parse", branch)
    assert git(main, "rev-parse", f"refs/heads/{branch}") == git(origin, "rev-parse", branch)


def test_ensure_worktree_clone_failure_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = "auth required"

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=_SAME_REPO_HEAD_INFO, stderr="")
        if cmd[:3] == ["gh", "repo", "clone"]:
            raise subprocess.CalledProcessError(1, cmd, stderr=stderr)
        raise AssertionError(f"Unexpected command: {cmd}")

    run = MagicMock(side_effect=fake_run)
    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError, match="Failed to clone owner/repo") as error:
        ensure_worktree(str(tmp_path), make_pr())

    assert stderr in str(error.value)
    assert run.call_count == 2  # PR metadata and one clone attempt.
    assert not (tmp_path / "owner_repo").exists()


def test_fetch_worktree_head_missing_gh_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """When gh CLI is not installed, GitHubClient raises RuntimeError."""

    def fake_run(*args, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="gh CLI"):
        GitHubClient().fetch_worktree_head(make_pr())


def test_ensure_worktree_creates_workdir_if_missing(tmp_path, local_origin):
    origin, git, github = local_origin
    workdir = tmp_path / "deep" / "work"
    checkout = Path(ensure_worktree(str(workdir), make_issue(), github_client=github))
    assert checkout == workdir / "owner_repo_42"
    assert git(checkout, "rev-parse", "HEAD") == git(origin, "rev-parse", "issue-42")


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
        if result := _simulate_checkout_git(cmd, kwargs.get("cwd")):
            return result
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
    assert not any(c[:4] == _FETCH for c in calls)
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
        monkeypatch.setattr(GitHelper, "fetch_origin", lambda self, path: None)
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
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: None)
    fetches = []
    monkeypatch.setattr(GitHelper, "fetch_origin", lambda self, path: fetches.append(path))
    monkeypatch.setattr(
        GitHubClient, "fetch_worktree_head", lambda *args: pytest.fail("unexpected lookup")
    )

    assert ensure_worktree(str(tmp_path), make_pr(repo="Owner/Repo")) == str(path)
    assert fetches == []


def test_github_issue_reuses_worktree_with_mixed_casing(tmp_path, monkeypatch):
    path = tmp_path / "Owner_Repo_42"
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:owner/repo.git"], cwd=path, check=True
    )
    monkeypatch.setattr(GitHelper, "pull_ff_only", lambda self, path: None)
    monkeypatch.setattr(
        GitHubClient,
        "clone_repository",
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
        if command[:4] == ["git", "rev-parse", "--path-format=absolute", "--git-path"]:
            return subprocess.CompletedProcess(
                command, 0, stdout=str(kwargs["cwd"] / ".git" / command[-1])
            )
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
def test_same_repo_pr_head_casing_reuses_the_clone(tmp_path, monkeypatch, existing_branch):
    main = tmp_path / "owner_repo"
    origin = "git@github.com:owner/repo.git"
    subprocess.run(["git", "init", str(main)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", origin], cwd=main, check=True)
    branch_worktree = tmp_path / "other-worktree"
    if existing_branch:
        subprocess.run(["git", "init", str(branch_worktree)], check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", origin], cwd=branch_worktree, check=True)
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
    monkeypatch.setattr(GitHelper, "fetch_origin", lambda self, path: fetches.append(path))
    monkeypatch.setattr(GitHelper, "fast_forward_default_branch", lambda self, path: None)

    monkeypatch.setattr(
        GitHelper, "fetch_upstream", lambda *args: pytest.fail("unexpected fork upstream")
    )

    def create(self, _main, path, branch, _start, **_kwargs):
        # Keep Git's repository identity check real even though branch creation is stubbed.
        subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", origin], cwd=path, check=True)
        (path / "branch").write_text(branch)

    monkeypatch.setattr(GitHelper, "create_worktree", create)

    result = ensure_worktree(str(tmp_path), make_pr(repo="Owner/Repo"))

    if existing_branch:
        assert result == str(branch_worktree)
        assert fetches == []
        assert not (tmp_path / "owner_repo_42").exists()
    else:
        assert result == str(tmp_path / "owner_repo_42")
        assert fetches == [main]
        assert (Path(result) / "branch").read_text() == "feature"


def test_fake_git_prepares_and_reuses_review_worktree_with_merge_base(monkeypatch, tmp_path):
    from webob import Request

    from workdash.config import AgentConfig, WorkdashConfig
    from workdash.control import session as control

    class FakeGit:
        def __init__(self):
            self.worktrees = {}
            self.fetches = []
            self.pulls = []

        def __bool__(self):
            return False

        def worktree_proves_item(self, candidate, item, **kwargs):
            return candidate in self.worktrees and item.number == 42

        def find_worktree_for_branch(self, main, branch):
            return next((path for path, ref in self.worktrees.items() if ref == branch), None)

        def fetch_origin(self, main):
            self.fetches.append(main)

        def cache_cloned_upstream(self, main):
            pass

        def fast_forward_default_branch(self, main):
            pass

        def local_branch_exists(self, main, branch):
            return False

        def create_worktree(
            self, main, path, branch, start, *, pr_head_repo, pull_existing, publication
        ):
            assert branch == "feature"
            assert start == "origin/feature"
            with publication:
                path.mkdir()
                self.worktrees[path] = branch

        def branch_tracks_repository(self, path, branch, repo):
            return self.worktrees.get(path) == branch and repo == "owner/repo"

        def pull_ff_only(self, path):
            self.pulls.append(path)

        def repository_matches(self, path, repo):
            return repo == "owner/repo"

        def merge_base_with_origin_default(self, path):
            assert Path(path) in self.worktrees
            return "base123"

    git = FakeGit()
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")
    github.fetch_launch_context.return_value = {}
    git_factory = MagicMock(return_value=git)
    monkeypatch.setattr(control, "GitHelper", git_factory)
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
    github.clone_repository.assert_called_once_with("owner/repo", tmp_path / "owner_repo")
    assert launch.call_args.args[0] == ["code", "--new-window", str(path)]
    assert launch.call_args.kwargs["cwd"] == str(path)
    assert git.fetches == [tmp_path / "owner_repo"]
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
    assert git.fetches == [tmp_path / "owner_repo"]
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
    hook = tmp_path / ".git/hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    git("config", "--local", "core.hooksPath", str(hook.parent))
    with pytest.raises(
        RuntimeError, match=r"Failed to create worktree for branch issue-42.*exit 1\)"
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


def test_origin_branch_lookup_does_not_treat_remote_failure_as_missing(checkout_clone, monkeypatch):
    main, _ = checkout_clone
    run = subprocess.run

    def fail_lookup(command, **kwargs):
        if command[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(command, 128, stdout="", stderr="access denied")
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_lookup)
    with pytest.raises(RuntimeError, match="Failed to find origin/issue-42: access denied"):
        GitHelper().fetch_origin_branch(main, "issue-42", missing_ok=True)


@pytest.mark.parametrize(
    "state,selected",
    [
        ("behind", False),
        ("divergent", False),
        ("divergent", True),
        ("concurrent-fetch", True),
        ("failed-update", False),
    ],
)
def test_existing_pr_branch_fast_forwards_without_losing_local_work(
    tmp_path, monkeypatch, state, selected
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
    if state in {"divergent", "concurrent-fetch"}:
        git(main, "commit", "--allow-empty", "-m", "local work")
    local = git(main, "rev-parse", "HEAD")
    git(main, "switch", "main")
    git(main, "config", "branch.feature.remote", "custom")
    git(main, "config", "branch.feature.merge", "refs/heads/custom")
    git(seed, "commit", "--allow-empty", "-m", "remote work")
    if state != "concurrent-fetch":
        git(seed, "push", "origin", "feature")
    remote = git(seed, "rev-parse", "HEAD")
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")

    pr = make_pr()
    helper = GitHelper()
    expected = workdir / "owner_repo_42"

    def prepare():
        if selected:
            checkout = select_pull_request_checkout(
                str(workdir), make_issue(), pr, ("feature", "owner/repo"), explicit=True, git=helper
            )
            return checkout.prepare(github_client=github)
        return ensure_worktree(str(workdir), pr, git=helper, github_client=github)

    if state == "concurrent-fetch":
        count_commits = helper.get_ahead_behind

        def advance_after_count(ref, path):
            counts = count_commits(ref, path)
            assert counts == (1, 0)
            git(seed, "push", "origin", "feature")
            git(main, "fetch", "origin")
            return counts

        monkeypatch.setattr(helper, "get_ahead_behind", advance_after_count)
        assert prepare() == str(expected)
        assert git(expected, "rev-parse", "HEAD") == local
        assert git(expected, "rev-parse", "@{upstream}") == remote
        assert count_commits(remote, expected) == (1, 1)
        return

    if state == "divergent":
        with pytest.raises(RuntimeError, match="reconcile the local branch"):
            prepare()
        assert git(expected, "rev-parse", "HEAD") == local
        assert git(expected, "rev-parse", "@{upstream}") == remote
        assert prepare() == str(expected)
        assert git(expected, "rev-parse", "HEAD") == local
        git(expected, "merge", "--no-edit", "origin/feature")
        assert prepare() == str(expected)
        git(expected, "merge-base", "--is-ancestor", local, "HEAD")
        git(expected, "merge-base", "--is-ancestor", remote, "HEAD")
        return

    if state == "failed-update":
        run = subprocess.run

        def fail_merge(command, **kwargs):
            if command[:3] == ["git", "merge", "--ff-only"]:
                raise subprocess.CalledProcessError(1, command, stderr="merge setup failed")
            return run(command, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "run", fail_merge)
            with pytest.raises(RuntimeError, match="Failed to update feature") as failure:
                prepare()
        assert f"from origin/feature in {expected}" in str(failure.value)
        assert "merge setup failed" not in str(failure.value)
        assert isinstance(failure.value.__cause__, subprocess.CalledProcessError)
        assert not expected.exists()
        assert git(main, "rev-parse", "feature") == local
        assert git(main, "config", "--local", "branch.feature.remote") == "custom"
        assert git(main, "config", "--local", "branch.feature.merge") == "refs/heads/custom"

    worktree = Path(prepare())
    assert git(worktree, "rev-parse", "HEAD") == remote
    assert git(main, "config", "branch.feature.remote") == "origin"
    assert git(main, "config", "branch.feature.merge") == "refs/heads/feature"


@pytest.fixture
def pr_ready_to_fast_forward(tmp_path, local_origin):
    origin, git, github = local_origin
    workdir = tmp_path / "work"
    workdir.mkdir()
    main = workdir / "owner_repo"
    github.clone_repository("owner/repo", main)
    git(main, "branch", "--track", "feature-branch", "origin/feature-branch")
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    git(origin, "switch", "feature-branch")
    git(origin, "commit", "--allow-empty", "-m", "Advance PR head")
    git(origin, "switch", "main")
    return main, git, github, git(origin, "rev-parse", "feature-branch")


def test_pr_fast_forward_accepts_non_utf8_post_merge_output(pr_ready_to_fast_forward):
    main, git, github, remote_tip = pr_ready_to_fast_forward
    hook = main / ".git/hooks/post-merge"
    hook.write_text("#!/bin/sh\nprintf '\\377'\n")
    hook.chmod(0o755)

    checkout = Path(ensure_worktree(str(main.parent), make_pr(), github_client=github))

    assert git(checkout, "rev-parse", "HEAD") == remote_tip
    assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/feature-branch"


def test_pr_fast_forward_rolls_back_when_post_merge_hook_changes_tracking(pr_ready_to_fast_forward):
    main, git, github, _ = pr_ready_to_fast_forward
    old_tip = git(main, "rev-parse", "feature-branch")
    hook = main / ".git/hooks/post-merge"
    hook.write_text("#!/bin/sh\ngit branch -u origin/main feature-branch\n")
    hook.chmod(0o755)

    with pytest.raises(RuntimeError, match="Cannot verify worktree"):
        ensure_worktree(str(main.parent), make_pr(), github_client=github)

    assert not (main.parent / "owner_repo_42").exists()
    assert git(main, "rev-parse", "feature-branch") == old_tip
    assert git(main, "config", "--local", "branch.feature-branch.remote") == "origin"
    assert (
        git(main, "config", "--local", "branch.feature-branch.merge") == "refs/heads/feature-branch"
    )


def test_pr_fast_forward_rollback_keeps_commit_made_by_post_merge_hook(pr_ready_to_fast_forward):
    main, git, github, remote_tip = pr_ready_to_fast_forward
    git(main, "config", "branch.feature-branch.remote", "custom")
    git(main, "config", "branch.feature-branch.merge", "refs/heads/custom")
    hook = main / ".git/hooks/post-merge"
    hook.write_text(
        "#!/bin/sh\nset -e\ngit commit --allow-empty -m 'hook commit'\n"
        "git branch -u origin/main feature-branch\n"
    )
    hook.chmod(0o755)

    with pytest.raises(RuntimeError, match="Cannot verify worktree"):
        ensure_worktree(str(main.parent), make_pr(), github_client=github)

    assert not (main.parent / "owner_repo_42").exists()
    assert git(main, "rev-parse", "feature-branch^") == remote_tip
    assert git(main, "log", "-1", "--format=%s", "feature-branch") == "hook commit"
    assert git(main, "config", "--local", "branch.feature-branch.remote") == "custom"
    assert git(main, "config", "--local", "branch.feature-branch.merge") == "refs/heads/custom"


def test_pr_fast_forward_rollback_does_not_override_included_remote(
    pr_ready_to_fast_forward, caplog
):
    main, git, github, _ = pr_ready_to_fast_forward
    old_tip = git(main, "rev-parse", "feature-branch")
    git(main, "remote", "add", "backup", str(main.parent / "backup.git"))
    git(main, "config", "branch.feature-branch.remote", "backup")
    include = main.parent / "tracking.config"
    include.write_text('[branch "feature-branch"]\n\tremote = origin\n')
    git(main, "config", "--local", "--add", "include.path", str(include))
    assert git(main, "config", "--get", "branch.feature-branch.remote") == "origin"
    hook = main / ".git/hooks/post-merge"
    hook.write_text(
        "#!/bin/sh\nset -e\ngit config --local --unset-all branch.feature-branch.remote\n"
        "git config --local branch.feature-branch.merge refs/heads/main\n"
    )
    hook.chmod(0o755)

    with pytest.raises(RuntimeError, match="Cannot verify worktree"):
        ensure_worktree(str(main.parent), make_pr(), github_client=github)

    assert not (main.parent / "owner_repo_42").exists()
    assert git(main, "rev-parse", "feature-branch") == old_tip
    assert git(main, "config", "--get", "branch.feature-branch.remote") == "origin"
    result = subprocess.run(
        ["git", "config", "--local", "--get", "branch.feature-branch.remote"],
        cwd=main,
        capture_output=True,
    )
    assert result.returncode == 1
    assert (
        git(main, "config", "--local", "branch.feature-branch.merge") == "refs/heads/feature-branch"
    )
    assert "branch.feature-branch.remote was removed during checkout setup" in caplog.text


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
    git.create_worktree.return_value = False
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
        main,
        expected,
        branch,
        "origin/HEAD",
        pr_head_repo=None,
        pull_existing=target is None,
        publication=ANY,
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


@pytest.fixture
def local_origin(tmp_path, monkeypatch, checkout_clone):
    origin, git = checkout_clone
    url = "https://github.com/owner/repo.git"
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    git(origin, "config", "user.name", "Test")
    git(origin, "config", "user.email", "test@example.com")
    git(origin, "branch", "feature-branch")
    github = MagicMock()
    github.clone_repository.side_effect = lambda repo, dest: git(
        tmp_path, "clone", f"https://github.com/{repo}.git", str(dest)
    )
    github.fetch_worktree_head.return_value = ("feature-branch", "owner/repo")
    return origin, git, github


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
            )
            selection = selecting.result(2)
            assert selection.claim_paths == (other / "owner_repo_42",)
        finally:
            release.set()
        assert preparing.result(5).path == tmp_path / "owner_repo_42"


def test_issue_request_joins_creator_that_registers_after_its_initial_lookup(
    tmp_path, monkeypatch, checkout_clone, observe_checkout_wait, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import current_thread

    main, git = checkout_clone
    path = tmp_path / "owner_repo_42"
    git(main, "branch", "--set-upstream-to=main", "issue-42")
    gate, wait_for_hook = pause_git_hook
    hook = main / ".git/hooks/post-checkout"
    hook.write_text(f"#!/bin/sh\necho ready > hook-result\nexec {gate}\n")
    hook.chmod(0o755)
    looking, resume = Event(), Event()
    follower_thread = None
    is_published, checkout_keys = worktree_module._is_published, worktree_module._checkout_keys

    # Stop before the follower claims the destination, even if it already sampled publication.
    def pause_follower(candidate):
        if candidate == path and current_thread() is follower_thread and not looking.is_set():
            looking.set()
            assert resume.wait(10)

    def observe_publication(candidate):
        published = is_published(candidate)
        pause_follower(candidate)
        return published

    def observe_reservation(candidate, repo):
        pause_follower(candidate)
        return checkout_keys(candidate, repo)

    monkeypatch.setattr(worktree_module, "_is_published", observe_publication)
    monkeypatch.setattr(worktree_module, "_checkout_keys", observe_reservation)

    def prepare():
        return ensure_worktree(
            str(tmp_path), make_issue(), git=GitHelper(), github_client=MagicMock()
        )

    def follow():
        nonlocal follower_thread
        follower_thread = current_thread()
        return prepare()

    with ThreadPoolExecutor(max_workers=2) as pool:
        follower = pool.submit(follow)
        try:
            assert looking.wait(5)
            assert not path.exists()
            creator = pool.submit(prepare)
            with wait_for_hook("creator did not register the worktree", worker=creator):
                assert path.is_dir()
                resume.set()
                assert observe_checkout_wait.wait(3), "follower did not join the creator"
        finally:
            resume.set()
        assert creator.result(5) == follower.result(5) == str(path)

    assert (path / "hook-result").read_text() == "ready\n"
    assert git(path, "branch", "--show-current") == "issue-42"
    assert git(main, "worktree", "list", "--porcelain").splitlines().count(f"worktree {path}") == 1


def test_resume_waits_when_checkout_appears_after_publication_probe(
    tmp_path, monkeypatch, local_origin, observe_checkout_wait, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import current_thread

    main, _, github = local_origin
    path = tmp_path / "owner_repo_42"
    gate, wait_for_hook = pause_git_hook
    hook = main / ".git/hooks/post-checkout"
    hook.write_text(f"#!/bin/sh\n{gate}\nexit 1\n")
    hook.chmod(0o755)
    observed, resume = Event(), Event()
    lock = worktree_module._creation_lock
    follower_thread = None
    pause_on_release = False
    git = GitHelper()
    find = git.find_worktree_for_branch

    def find_fallback(main, branch):
        nonlocal pause_on_release
        worktree = find(main, branch)
        if current_thread() is follower_thread and worktree is None:
            pause_on_release = True
        return worktree

    class PauseAfterObservation:
        def __enter__(self):
            lock.acquire()

        def __exit__(self, *_):
            lock.release()
            # Let the creator register only after resume's post-fallback observation.
            if current_thread() is follower_thread and pause_on_release and not observed.is_set():
                observed.set()
                assert resume.wait(10)

    monkeypatch.setattr(worktree_module, "_creation_lock", PauseAfterObservation())
    monkeypatch.setattr(git, "find_worktree_for_branch", find_fallback)
    issue, pr = make_issue(), make_pr(99)

    def select():
        return select_pull_request_checkout(
            str(tmp_path), issue, pr, ("issue-42", issue.repo), explicit=False, git=git
        )

    def follow():
        nonlocal follower_thread
        follower_thread = current_thread()
        selection = select()
        assert not selection.exists(), "resume exposed the checkout while its hook was running"
        return selection.resolve(github_client=github)

    with ThreadPoolExecutor(max_workers=2) as pool:
        follower = pool.submit(follow)
        try:
            assert observed.wait(5)
            assert not path.exists()
            creator = pool.submit(
                ensure_worktree, str(tmp_path), issue, git=git, github_client=github
            )
            with wait_for_hook("creator did not register the worktree", worker=creator):
                assert path.is_dir()
                resume.set()
                assert observe_checkout_wait.wait(3), "resume did not join the creator"
                assert not follower.done()
        finally:
            resume.set()
        for worker in (creator, follower):
            with pytest.raises(RuntimeError, match="Failed to create worktree"):
                worker.result(5)
    assert not path.exists()

    hook.unlink()
    assert select().resolve(github_client=github).path == path
    assert select().exists()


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
    pulling, release = Event(), Event()
    waiting = _observe_checkout_wait(monkeypatch)

    def pull(path, **_kwargs):
        if path != expected:
            return
        pulling.set()
        assert release.wait(5)
        if outcome == "failure":
            raise RuntimeError("checkout setup failed")

    def prepare_pr():
        selection = checkout or select()
        prepared = selection.resolve(github_client=github)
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
            assert waiting.wait(5), "follower did not reach the worktree reservation"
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


def test_divergent_worktree_is_published_to_waiter(tmp_path, monkeypatch, checkout_clone):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event

    main, git = checkout_clone
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    local = git(main, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "local work")
    remote = git(main, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "remote work")
    git(main, "update-ref", "refs/heads/issue-42", local)
    git(main, "update-ref", "refs/remotes/origin/issue-42", remote)
    workdir = str(tmp_path)
    expected = tmp_path / "owner_repo_42"
    issue, pr = make_issue(), make_linked_pr(99, 42)
    head = ("issue-42", "owner/repo")
    github, helper = MagicMock(), GitHelper()
    github.fetch_worktree_head.return_value = head
    checking, waiting, release = Event(), Event(), Event()
    ahead_behind = helper.get_ahead_behind

    def pause_divergence_check(ref, path):
        checking.set()
        assert release.wait(5)
        return ahead_behind(ref, path)

    class ObservedReservation(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout)

    def follow():
        selection = select_pull_request_checkout(
            workdir, issue, pr, head, explicit=True, git=helper
        )
        assert selection is not None
        return selection.prepare(github_client=github)

    monkeypatch.setattr("workdash.repo_worktree.Future", ObservedReservation)
    monkeypatch.setattr(helper, "get_ahead_behind", pause_divergence_check)
    monkeypatch.setattr(helper, "fetch_origin", MagicMock())
    monkeypatch.setattr(helper, "fast_forward_default_branch", MagicMock())
    monkeypatch.setattr(helper, "refresh_pr_head", MagicMock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(ensure_worktree, workdir, pr, git=helper, github_client=github)
        try:
            assert checking.wait(5)
            waiter = pool.submit(follow)
            assert waiting.wait(5)
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="reconcile the local branch"):
            creator.result(5)
        assert waiter.result(5) == str(expected)

    helper.refresh_pr_head.assert_not_called()
    assert git(expected, "rev-parse", "HEAD") == local
    assert git(expected, "rev-parse", "@{upstream}") == remote


@pytest.mark.parametrize("hook_exit", [0, 1], ids=["published", "rolled-back"])
def test_analysis_joins_issue_checkout_publication(
    tmp_path, monkeypatch, checkout_clone, pause_git_hook, observe_checkout_wait, hook_exit
):
    from concurrent.futures import ThreadPoolExecutor

    from workdash.repo_worktree import analysis_worktree

    main, git = checkout_clone
    git(main, "switch", "issue-42")
    (main / "source").write_text("issue work\n")
    git(main, "add", "source")
    git(
        main,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "Issue work",
    )
    git(main, "switch", "main")
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "fetch", "origin")
    expected = tmp_path / "owner_repo_42"
    gate, wait_for_hook = pause_git_hook
    hook = main / ".git/hooks/post-checkout"
    hook.write_text(f'#!/bin/sh\n[ "$PWD" = "{expected}" ] || exit 0\n{gate}\nexit {hook_exit}\n')
    hook.chmod(0o755)
    helper, github, issue = GitHelper(), MagicMock(), make_issue()
    refreshing, release = Event(), Event()
    pull = helper.pull_ff_only

    def refresh(path):
        refreshing.set()
        assert release.wait(5)
        return pull(path)

    monkeypatch.setattr(helper, "pull_ff_only", refresh)

    def analyze(item):
        with analysis_worktree(str(tmp_path), item, git=helper, github_client=github) as path:
            source = Path(path) / "source"
            return (
                Path(path),
                git(path, "branch", "--show-current"),
                (source.read_text() if source.exists() else None),
            )

    with ThreadPoolExecutor(max_workers=3) as pool:
        creator = pool.submit(ensure_worktree, str(tmp_path), issue, github_client=github)
        try:
            with wait_for_hook("the issue checkout hook did not start", worker=creator):
                analysis = pool.submit(analyze, issue)
                assert observe_checkout_wait.wait(5), "analysis did not wait for publication"
                assert not analysis.done()
                disposable, branch, content = pool.submit(analyze, make_issue(43)).result(3)
                assert (branch, content) == ("", None)
                assert not disposable.exists()
            if hook_exit:
                for worker in (creator, analysis):
                    with pytest.raises(
                        RuntimeError, match="Failed to create worktree for branch issue-42"
                    ):
                        worker.result(5)
                assert not expected.exists()
                return
            assert creator.result(5) == str(expected)
            assert refreshing.wait(5)
            reopened = pool.submit(prepare_worktree, str(tmp_path), issue, github_client=github)
            assert reopened.result(3).path == expected
        finally:
            release.set()
        assert analysis.result(5) == (expected, "issue-42", "issue work\n")
    github.create_issue_branch.assert_not_called()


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

    monkeypatch.setattr(helper, "fetch_origin", MagicMock())
    monkeypatch.setattr(helper, "fast_forward_default_branch", MagicMock())
    if failure == "tracking":
        git(main, "config", "--unset-all", "remote.origin.fetch")
    message = (
        "Failed to create worktree for branch feature"
        if failure == "add"
        else "Cannot verify worktree"
    )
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


@pytest.mark.parametrize("tracking", ["backup", "absent", "included", "multiple-merge"])
def test_failed_pr_tracking_verification_preserves_existing_branch(
    tmp_path, monkeypatch, local_origin, tracking
):
    origin, git, github = local_origin
    # Use a separate clone so normal PR creation fetches the new origin tip.
    workdir = tmp_path / "work"
    workdir.mkdir()
    clone = workdir / "owner_repo"
    github.clone_repository("owner/repo", clone)
    branch = "feature-branch"
    git(clone, "branch", "--no-track", branch, "HEAD")
    original_tip = git(clone, "rev-parse", branch)
    git(clone, "remote", "add", "backup", str(origin))
    git(clone, "update-ref", "refs/remotes/backup/other", original_tip)
    if tracking in {"backup", "multiple-merge"}:
        git(clone, "branch", "--set-upstream-to=backup/other", branch)
        if tracking == "multiple-merge":
            git(clone, "config", "--local", "--add", f"branch.{branch}.merge", "refs/heads/main")
    elif tracking == "included":
        git(clone, "remote", "add", "mirror", str(origin))
        git(clone, "update-ref", "refs/remotes/mirror/other", original_tip)
        (tmp_path / "mirror.config").write_text(f'[branch "{branch}"]\n\tremote = mirror\n')
        # The included remote wins over the earlier local key, not the later branch section.
        with (clone / ".git/config").open("a") as config:
            config.write(
                f'[branch "{branch}"]\n\tremote = backup\n'
                f'[include]\n\tpath = "{tmp_path / "mirror.config"}"\n'
                f'[branch "{branch}"]\n\tmerge = refs/heads/other\n'
            )
        assert git(clone, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}") == "mirror/other"
    git(origin, "switch", branch)
    git(origin, "commit", "--allow-empty", "-m", "Advance PR head")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    git(clone, "config", "--global", f"branch.{branch}.merge", "refs/heads/other")
    marker = tmp_path / "post-merge-ran"
    if tracking == "backup":
        monkeypatch.setenv("POST_MERGE_MARKER", str(marker))
        hook = clone / ".git/hooks/post-merge"
        hook.write_text('#!/bin/sh\ntouch "$POST_MERGE_MARKER"\n')
        hook.chmod(0o755)

    error = (
        "Failed to configure tracking" if tracking == "multiple-merge" else "Cannot verify worktree"
    )
    with pytest.raises(RuntimeError, match=error):
        prepare_worktree(str(workdir), make_pr(), github_client=github)

    if tracking == "backup":
        assert not marker.exists()
    assert git(clone, "rev-parse", f"origin/{branch}") == git(origin, "rev-parse", branch)
    assert git(clone, "rev-parse", branch) == original_tip
    assert not (workdir / "owner_repo_42").exists()
    expected_merge = "refs/heads/other"
    if tracking == "multiple-merge":
        expected_merge += "\nrefs/heads/main"
    for key, expected in (("remote", "backup"), ("merge", expected_merge)):
        setting = f"branch.{branch}.{key}"
        if tracking != "absent":
            assert git(clone, "config", "--local", "--get-all", setting) == expected
        else:
            result = subprocess.run(["git", "config", "--local", "--get-all", setting], cwd=clone)
            assert result.returncode == 1
    assert git(clone, "config", "--global", f"branch.{branch}.merge") == "refs/heads/other"
    if tracking == "included":
        assert git(clone, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}") == "mirror/other"


def test_worktree_does_not_wait_for_unrelated_alias(tmp_path, monkeypatch, checkout_clone):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    main, git = checkout_clone
    git(main, "update-ref", "refs/remotes/origin/feature", "HEAD")
    git(main, "config", "branch.autoSetupRebase", "remote")
    helper = GitHelper()
    github = MagicMock()
    pr = make_linked_pr(99, 41)
    pr.closing_issue_numbers = (41, 43)
    started, release = Event(), Event()
    github.fetch_worktree_head.return_value = ("feature", "owner/repo")
    alias = tmp_path / "owner_repo_43"

    def hold_clone(repo, path):
        assert path == alias
        started.set()
        assert release.wait(5)
        git(tmp_path, "clone", str(main), str(path))
        git(path, "remote", "set-url", "origin", f"https://github.com/{repo}.git")

    github.clone_repository.side_effect = hold_clone
    monkeypatch.setattr(helper, "refresh_origin_head", MagicMock())
    monkeypatch.setattr(helper, "fetch_origin_branch", MagicMock(return_value=True))
    monkeypatch.setattr(helper, "fetch_origin", MagicMock())
    monkeypatch.setattr(helper, "fast_forward_default_branch", MagicMock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(
            prepare_worktree,
            str(tmp_path),
            make_issue(43, "owner/repo_43"),
            git=helper,
            github_client=github,
        )
        try:
            assert started.wait(5)
            assert existing_worktree_path(str(tmp_path), pr, git=helper) is None
            follower = pool.submit(
                ensure_worktree, str(tmp_path), pr, git=helper, github_client=github
            )
            selected = Path(follower.result(2))
        finally:
            release.set()
        unrelated = creator.result(5).path
    assert selected == tmp_path / "owner_repo_41"
    assert helper.repository_matches(alias, "owner/repo_43")
    assert git(unrelated, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-43"
    assert git(selected, "config", "--bool", "branch.feature.rebase") == "true"
    assert helper.branch_tracks_repository(selected, "feature", "owner/repo")
    assert helper.worktree_proves_item(selected, pr)


@pytest.mark.parametrize("operation", ["review", "analysis"])
def test_parallel_detached_checkouts_leave_no_git_registrations(
    tmp_path, checkout_clone, operation
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from workdash.repo_worktree import analysis_worktree

    main, git = checkout_clone
    remote = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    initial = git(main, "worktree", "list", "--porcelain")
    head = git(main, "rev-parse", "HEAD")
    barrier = Barrier(10, timeout=10)

    def run(number):
        helper = GitHelper()
        if operation == "review":
            helper.fetch_origin_branch = MagicMock(return_value=True)
            checkout = ReviewCheckout(main, "main", "origin", helper).detached(head)
        else:
            checkout = analysis_worktree(
                str(tmp_path), make_issue(number), git=helper, github_client=MagicMock()
            )
        with checkout as path:
            assert git(Path(path), "rev-parse", "HEAD") == head
            assert git(Path(path), "status", "--porcelain") == ""
            barrier.wait()
        assert not Path(path).exists()

    with ThreadPoolExecutor(max_workers=10) as pool:
        for _ in range(3):
            list(pool.map(run, range(1, 11)))
            assert git(main, "worktree", "list", "--porcelain") == initial


@pytest.mark.parametrize(
    "hook_kind",
    [
        "shebang",
        "shell-fallback",
        "configured",
        "configured-parallel",
        "source-include",
        "configured-without-file",
        "destination-only",
        "unrelated-configured-event",
    ],
)
def test_split_checkout_hook_matches_native_checkout(
    tmp_path, monkeypatch, checkout_clone, hook_kind
):
    main, git = checkout_clone
    configured_hooks = ("setup", "check") if hook_kind.startswith("configured") else ()
    if configured_hooks or hook_kind == "destination-only":
        version = git(main, "version").split()[2]
        minimum = (2, 55) if hook_kind == "configured-parallel" else (2, 54)
        if tuple(map(int, version.split(".")[:2])) < minimum:
            pytest.skip(f"requires Git {'.'.join(map(str, minimum))} hook support")
    (main / "tracked").write_text("populated\n")
    git(main, "add", "tracked")
    git(main, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "files")
    other = tmp_path / "other"
    git(tmp_path, "clone", str(main), str(other))
    git(
        other,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "other repo",
    )
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    shebang = "" if hook_kind == "shell-fallback" else "#!/bin/sh\n"
    foreign_git = f'git -C "{other}" log -1 --format=%s'
    if configured_hooks:
        foreign_git = f"(unset $(git rev-parse --local-env-vars); {foreign_git})"
    shell_setup = ""
    if not configured_hooks:
        shadow = tmp_path / "shadow"
        shadow.mkdir()
        (shadow / "git-sh-setup").write_text("exit 42\n")
        monkeypatch.setenv("PATH", f"{shadow}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.delenv("GIT_EXEC_PATH", raising=False)
        shell_setup = (
            'test -r "${GIT_EXEC_PATH:?missing Git exec path}/git-sh-setup"\n'
            ". git-sh-setup\nif read -r unexpected; then exit 43; fi\n"
        )
    hook.write_text(
        f"{shebang}"
        "set -e\n"
        f"{shell_setup}"
        "set -u\n"
        'printf "%s\n" "$@" >> invocation\n'
        "cat tracked >> invocation\n"
        'test "$(git rev-parse --show-toplevel)" = "$(pwd -P)"\n'
        "git status --porcelain --untracked-files=no >> invocation\n"
        f"{foreign_git} >> invocation\n"
    )
    if hook_kind != "configured-without-file":
        hook.chmod(0o755)
    if hook_kind in {"source-include", "configured-without-file"}:
        global_config = tmp_path / "gitconfig"
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
        source_config = tmp_path / "source.gitconfig"
        git(main, "config", "--file", str(source_config), "core.hooksPath", "../hooks")
        git(main, "config", "--global", f"includeIf.gitdir:{main}/.git.path", str(source_config))
    else:
        git(main, "config", "core.hooksPath", str(hooks))
    head = git(main, "rev-parse", "HEAD")
    args = ["0" * len(head), head, "1"]
    for name in configured_hooks:
        git(main, "config", "--add", f"hook.{name}.event", "pre-commit")
        git(main, "config", "--add", f"hook.{name}.event", "post-checkout")
        command = f"true\necho {name} >> invocation"
        if name == "setup":
            command = (
                "git rev-parse --path-format=absolute --git-path hooks > hook-config\n"
                "git config --get hook.post-checkout.jobs >> hook-config\n"
                f"{command}"
            )
            git(main, "config", "hook.post-checkout.jobs", "2")
        if hook_kind == "configured-parallel":
            git(main, "config", f"hook.{name}.parallel", "true")
            if name == "check":
                command = f"test -s invocation || exit 1\n{command}"
        git(main, "config", f"hook.{name}.command", command)
    if hook_kind in {"configured-without-file", "unrelated-configured-event", "destination-only"}:
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
        if hook_kind == "unrelated-configured-event":
            include = f"includeIf.gitdir:{main}/.git.path"
        else:
            include = f"includeIf.gitdir:{main}/.git/worktrees/.path"
        extra_config = tmp_path / "extra.gitconfig"
        git(main, "config", "--global", "--add", include, str(extra_config))
        event = "post-checkout" if hook_kind == "destination-only" else "pre-commit"
        git(main, "config", "--file", str(extra_config), "hook.extra.event", event)
        git(main, "config", "--file", str(extra_config), "hook.extra.command", "exit 1")
    expected = [" ".join([name, *args]) for name in configured_hooks]
    if hook_kind != "configured-without-file":
        expected.extend([*args, "populated", "other repo"])
    expected_hooks = main / ".git/hooks" if hook_kind == "configured-without-file" else hooks

    native = tmp_path / "native"
    stdin = os.dup(0)
    with tempfile.TemporaryFile() as dashboard_input:
        dashboard_input.write(b"dashboard input\n")
        dashboard_input.seek(0)
        os.dup2(dashboard_input.fileno(), 0)
    try:
        git(main, "worktree", "add", "--detach", str(native), "HEAD")
        if hook_kind == "destination-only":
            assert git(native, "config", "--get", "hook.extra.event") == "post-checkout"
        assert (native / "invocation").read_text().splitlines() == expected
        with GitHelper().detached_worktree(main, "HEAD", prefix="split-", name="checkout") as split:
            assert (split / "invocation").read_text().splitlines() == expected
            if configured_hooks:
                assert (native / "hook-config").read_text().splitlines() == [
                    str(expected_hooks),
                    "2",
                ]
                assert (split / "hook-config").read_text() == (native / "hook-config").read_text()
        assert os.read(0, 100) == b"dashboard input\n"
    finally:
        os.dup2(stdin, 0)
        os.close(stdin)
        if native.exists():
            git(main, "worktree", "remove", "--force", str(native))


def test_failed_shared_configured_checkout_hook_rolls_back(tmp_path, monkeypatch, checkout_clone):
    main, git = checkout_clone
    version = git(main, "version").split()[2]
    if tuple(map(int, version.split(".")[:2])) < (2, 54):
        pytest.skip("requires Git 2.54 configured hooks")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    git(main, "config", "core.hooksPath", str(tmp_path / "no-file-hooks"))
    git(main, "config", "hook.fail.event", "post-checkout")
    git(main, "config", "hook.fail.command", "echo configured-hook-failed >&2; exit 1")
    before = git(main, "worktree", "list", "--porcelain")

    native = tmp_path / "native"
    try:
        with pytest.raises(subprocess.CalledProcessError) as native_error:
            subprocess.run(
                ["git", "worktree", "add", "--detach", str(native), "HEAD"],
                cwd=main,
                capture_output=True,
                text=True,
                check=True,
            )
        assert "configured-hook-failed" in native_error.value.stderr
    finally:
        git(main, "worktree", "remove", "--force", str(native))

    with (
        pytest.raises(subprocess.CalledProcessError) as split_error,
        GitHelper().detached_worktree(main, "HEAD", prefix="split-", name="checkout"),
    ):
        pytest.fail("a failed checkout must not be used")

    assert split_error.value.returncode == native_error.value.returncode
    assert "configured-hook-failed" in split_error.value.stderr
    assert "configured-hook-failed" not in str(split_error.value)
    assert git(main, "worktree", "list", "--porcelain") == before
    assert not list(tmp_path.glob("split-*"))


@pytest.mark.parametrize(
    "source_only", ["configured", "file", "relative-path", "reset", "versioned-file"]
)
def test_source_only_checkout_hook_matches_native(
    tmp_path, monkeypatch, checkout_clone, source_only
):
    main, git = checkout_clone
    version = git(main, "version").split()[2]
    if tuple(map(int, version.split(".")[:2])) < (2, 54):
        pytest.skip("requires Git 2.54 configured hooks")
    source_config = tmp_path / "source.gitconfig"
    command = "echo configured-hook-ran >> configured-runs\n:"
    if source_only not in {"relative-path", "versioned-file"}:
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
        if source_only == "reset":
            git(main, "config", "--global", "hook.setup.event", "post-checkout")
            git(main, "config", "--global", "hook.setup.command", command)
        git(main, "config", "--global", f"includeIf.gitdir:{main}/.git.path", str(source_config))
    if source_only == "reset":
        git(main, "config", "--file", str(source_config), "hook.setup.event", "")
    elif source_only == "configured":
        git(main, "config", "--file", str(source_config), "hook.setup.event", "post-checkout")
        git(main, "config", "--file", str(source_config), "hook.setup.command", command)
    else:
        git(main, "config", "hook.setup.event", "post-checkout")
        git(main, "config", "hook.setup.command", command)
        hooks = main / "hooks"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        hook.write_text("#!/bin/sh\necho file-hook-ran >> file-runs\n")
        hook.chmod(0o755)
        if source_only in {"relative-path", "versioned-file"}:
            git(main, "config", "core.hooksPath", "hooks")
            if source_only == "versioned-file":
                git(main, "add", "hooks/post-checkout")
                git(
                    main,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "-m",
                    "Add versioned hook",
                )
                hook.unlink()
        else:
            git(main, "config", "--file", str(source_config), "core.hooksPath", str(hooks))
    git(main, "config", "hook.unrelated.event", "pre-commit")
    git(main, "config", "hook.unrelated.command", "exit 1")
    native = tmp_path / "native"
    git(main, "worktree", "add", "--detach", str(native), "HEAD")
    checkout = tmp_path / "owner_repo_42"
    GitHelper().create_worktree(main, checkout, "new-branch", "HEAD")

    for path in (native, checkout):
        if source_only == "reset":
            assert not (path / "configured-runs").exists()
        else:
            assert (path / "configured-runs").read_text() == "configured-hook-ran\n"
        if source_only in {"file", "relative-path"}:
            assert (path / "file-runs").read_text() == "file-hook-ran\n"
        else:
            assert not (path / "file-runs").exists()
    assert git(checkout, "branch", "--show-current") == "new-branch"


def test_tracked_hook_config_include_matches_native_checkout(tmp_path, monkeypatch, checkout_clone):
    main, git = checkout_clone
    version = git(main, "version").split()[2]
    if tuple(map(int, version.split(".")[:2])) < (2, 54):
        pytest.skip("requires Git 2.54 configured hooks")
    path = tmp_path / "checkout"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    git(main, "config", "--global", "hook.setup.event", "post-checkout")
    git(main, "config", "--global", "hook.setup.command", "echo source >> hook-runs\n:")
    git(
        main,
        "config",
        "--global",
        f"includeIf.gitdir:{main}/.git/worktrees/{path.name}.path",
        str(path / "hook.gitconfig"),
    )
    git(
        main,
        "config",
        "--file",
        str(main / "hook.gitconfig"),
        "hook.setup.command",
        "echo linked >> hook-runs\n:",
    )
    git(main, "add", "hook.gitconfig")
    git(
        main,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "Add linked hook config",
    )

    git(main, "worktree", "add", "--detach", str(path), "HEAD")
    assert (path / "hook-runs").read_text() == "source\n"
    git(main, "worktree", "remove", "--force", str(path))

    GitHelper().create_worktree(main, path, "new-branch", "HEAD")
    assert "echo linked" in git(path, "config", "--get", "hook.setup.command")
    assert (path / "hook-runs").read_text() == "source\n"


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


def test_pr_fetch_does_not_block_independent_worktree_creation(
    tmp_path, monkeypatch, checkout_clone, pause_first_fetch
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    issue_head = git(main, "rev-parse", "issue-43")
    upstream_head = git(
        origin,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        "issue-43^{tree}",
        "-p",
        issue_head,
        "-m",
        "upstream update",
    )
    git(origin, "update-ref", "refs/heads/issue-43", upstream_head)
    git(main, "config", f"url.{origin.as_uri()}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    helper = GitHelper()
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("issue-42", "owner/repo")
    with ThreadPoolExecutor(max_workers=2) as pool:
        opening_pr = pool.submit(
            ensure_worktree, str(tmp_path), make_pr(), git=helper, github_client=github
        )
        with pause_first_fetch():
            creating = pool.submit(
                ensure_worktree, str(tmp_path), make_issue(43), git=helper, github_client=github
            )
            path = Path(creating.result(2))
            assert path == tmp_path / "owner_repo_43"
            assert helper.branch_tracks_repository(path, "issue-43", "owner/repo")
            assert git(path, "rev-parse", "HEAD") == issue_head
            assert git(path, "rev-parse", "origin/issue-43") == issue_head
            assert not opening_pr.done()
        assert Path(opening_pr.result(5)) == tmp_path / "owner_repo_42"
    assert git(main, "rev-parse", "origin/issue-43") == upstream_head


@pytest.mark.parametrize("local_mapping", [False, True], ids=["tracking", "local-ref"])
def test_uncontended_local_issue_worktree_refreshes_before_returning(
    tmp_path, monkeypatch, checkout_clone, local_mapping
):
    main, git = checkout_clone
    origin = tmp_path / "origin"
    git(tmp_path, "clone", str(main), str(origin))
    git(origin, "switch", "issue-43")
    (origin / "remote.txt").write_text("upstream change\n")
    git(origin, "add", "remote.txt")
    git(
        origin,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "update",
    )
    git(main, "config", f"url.{origin.as_uri()}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    if local_mapping:
        git(
            main,
            "config",
            "--add",
            "remote.origin.fetch",
            "+refs/heads/issue-43:refs/heads/issue-43",
        )

    path = ensure_worktree(str(tmp_path), make_issue(43), github_client=MagicMock())

    assert git(path, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD")
    assert (Path(path) / "remote.txt").read_text() == "upstream change\n"


def test_review_and_issue_checkouts_can_finish_during_root_checkout_hook(
    tmp_path, checkout_clone, monkeypatch, observe_lock_contention, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    git(main, "fetch", "origin")
    git(main, "remote", "set-head", "origin", "main")
    git(main, "switch", "-c", "previous-default")
    conditional = tmp_path / "on-main.gitconfig"
    git(tmp_path, "config", "--file", str(conditional), "remote.origin.tagOpt", "--no-tags")
    git(main, "config", "includeIf.onbranch:main.path", str(conditional))
    sha = git(main, "rev-parse", "issue-42")
    fetch_head = main / ".git/FETCH_HEAD"
    previous_fetch = fetch_head.read_bytes()

    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    gate, wait_for_hook = pause_git_hook
    hook.write_text(f'#!/bin/sh\n[ "${{PWD##*/}}" = owner_repo ] || exit 0\nexec {gate}\n')
    hook.chmod(0o755)
    git(main, "config", "core.hooksPath", str(hooks))
    git(origin, "branch", "issue-44")

    def review():
        with ReviewCheckout(main, "issue-42", "origin", GitHelper()).detached(sha) as path:
            assert git(path, "rev-parse", "HEAD") == sha
            assert git(path, "branch", "--show-current") == ""
        assert not Path(path).exists()

    switching, resume = Event(), Event()
    run = subprocess.run

    def pause_switch(command, **kwargs):
        if command == ["git", "switch", "main"] and kwargs.get("cwd") == main:
            switching.set()
            assert resume.wait(10)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", pause_switch)
    wait_for_fetch = observe_lock_contention(git_module._repository_locks, (main, "FETCH_HEAD"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshing = pool.submit(GitHelper().fast_forward_default_branch, main)
        try:
            assert switching.wait(5)
            opening = pool.submit(ensure_worktree, str(tmp_path), make_issue(44))
            assert wait_for_fetch(), "the issue fetch did not wait for the root switch"
            assert git(main, "branch", "--show-current") == "previous-default"
        finally:
            resume.set()
        with wait_for_hook("the root checkout hook did not start", worker=refreshing):
            assert git(main, "branch", "--show-current") == "main"
            assert git(main, "config", "remote.origin.tagOpt") == "--no-tags"
            issue = opening.result(3)
            assert Path(issue) == tmp_path / "owner_repo_44"
            assert git(issue, "rev-parse", "HEAD") == git(origin, "rev-parse", "issue-44")
            pool.submit(review).result(3)
            assert fetch_head.read_bytes() == previous_fetch
            assert not refreshing.done()
        refreshing.result(5)

    assert git(main, "branch", "--show-current") == "main"
    assert (
        "+refs/heads/issue-*:refs/remotes/origin/issue-*"
        in git(main, "config", "--get-all", "remote.origin.fetch").splitlines()
    )


@pytest.mark.parametrize(
    "key, value, merging",
    [
        ("user.email", "root@example.com", False),
        ("remote.upstream.tagOpt", "--no-tags", False),
        ("remote.origin.tagOpt", "--no-tags", False),
        ("user.email", "root@example.com", True),
    ],
    ids=["identity-only", "upstream-only", "origin-only", "unchanged-tracked-include"],
)
def test_unrelated_branch_include_does_not_block_fetch_during_root_switch(
    tmp_path, checkout_clone, monkeypatch, pause_git_hook, key, value, merging
):
    from concurrent.futures import ThreadPoolExecutor

    from workdash.repo_worktree import analysis_worktree

    main, git = checkout_clone
    conditional = main / ("shared.gitconfig" if merging else ".git/on-main.gitconfig")
    git(main, "config", "--file", str(conditional), key, value)
    if merging:
        git(main, "add", conditional.name)
        git(
            main,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "Add include",
        )
    git(main, "branch", "previous-default")
    (main / ".gitattributes").write_text("published.txt filter=pause-switch\n")
    (main / "published.txt").write_text("upstream change\n")
    git(main, "add", ".gitattributes", "published.txt")
    git(
        main,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "Publish file",
    )
    published = git(main, "rev-parse", "HEAD")
    advanced = published
    if merging:
        git(main, "config", "--file", str(conditional), key, "advanced@example.com")
        git(
            main,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-am",
            "Change shared include",
        )
        advanced = git(main, "rev-parse", "HEAD")
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    if merging:
        git(origin, "update-ref", "refs/heads/main", published)
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git(main, "fetch", "origin")
    git(main, "remote", "set-head", "origin", "main")
    if merging:
        git(main, "reset", "--hard", "previous-default")
        git(main, "config", "include.path", str(conditional))
    else:
        git(main, "switch", "previous-default")
        git(main, "config", "includeIf.onbranch:main.path", conditional.name)
    before = git(main, "rev-parse", "HEAD")
    gate, wait_for_hook = pause_git_hook
    git(
        main,
        "config",
        "filter.pause-switch.smudge",
        f'[ "${{PWD##*/}}" != owner_repo ] || {gate}; cat',
    )
    git(main, "config", "filter.pause-switch.required", "true")
    helper = GitHelper()

    def fetch_unrelated():
        if key == "remote.origin.tagOpt":
            helper.fetch_upstream(main, "parent/repo")
            assert (
                git(main, "config", "remote.upstream.url") == "https://github.com/parent/repo.git"
            )
            assert git(main, "rev-parse", "upstream/main") == published
            return
        with analysis_worktree(
            str(tmp_path), make_issue(43), git=helper, github_client=MagicMock()
        ) as path:
            assert git(path, "branch", "--show-current") == ""
            assert git(path, "rev-parse", "HEAD") == advanced
            assert (Path(path) / "published.txt").read_text() == "upstream change\n"
        assert not Path(path).exists()

    if merging:
        run = subprocess.run

        def advance_origin_before_merge(command, **kwargs):
            if command[:3] == ["git", "merge", "--ff-only"] and kwargs.get("cwd") == main:
                git(origin, "update-ref", "refs/heads/main", advanced)
                git(main, "update-ref", "refs/remotes/origin/main", advanced)
            return run(command, **kwargs)

        monkeypatch.setattr(subprocess, "run", advance_origin_before_merge)
    if key == "remote.origin.tagOpt":
        git(
            main, "config", "--add", f"url.{origin}.insteadOf", "https://github.com/parent/repo.git"
        )
    with ThreadPoolExecutor(max_workers=2) as pool:
        switching = pool.submit(helper.fast_forward_default_branch, main)
        with wait_for_hook("Git switch did not reach the checkout filter", worker=switching):
            pool.submit(fetch_unrelated).result(3)
            assert git(main, "rev-parse", "HEAD") == before
        switching.result(5)

    assert git(main, "branch", "--show-current") == "main"
    assert git(main, "rev-parse", "HEAD") == published
    assert git(main, "rev-parse", "origin/main") == advanced
    assert git(main, "config", "--get", key) == value


@pytest.mark.parametrize("action", ["terminal", "analysis", "branch-diff"])
@pytest.mark.parametrize("head_repo", ["owner/repo", "fork/repo"])
def test_pr_action_reselects_checkout_when_root_leaves_head_branch(
    tmp_path,
    monkeypatch,
    checkout_clone,
    pause_git_hook,
    observe_lock_contention,
    action,
    head_repo,
):
    from concurrent.futures import ThreadPoolExecutor

    from workdash.repo_worktree import analysis_worktree

    main, git = checkout_clone
    branch = (
        "main\N{NO-BREAK SPACE}" if (action, head_repo) == ("terminal", "owner/repo") else "main"
    )
    git(main, "branch", "-m", branch)
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    (main / "published.txt").write_text("PR contents\n")
    git(main, "add", "published.txt")
    git(main, "commit", "-m", "PR head")
    if head_repo != "owner/repo":
        parent = tmp_path / "parent.git"
        git(tmp_path, "clone", "--bare", str(main), str(parent))
        main = main.rename(tmp_path / "fork_repo")
        git(main, "remote", "set-url", "origin", f"https://github.com/{head_repo}.git")
        git(main, "remote", "add", "upstream", "https://github.com/owner/repo.git")
        git(main, "config", f"url.{parent}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "switch", "-c", "next")
    (main / ".gitattributes").write_text("published.txt filter=pause-switch\n")
    (main / "published.txt").write_text("next default\n")
    git(main, "add", ".gitattributes", "published.txt")
    git(main, "commit", "-m", "Next")
    git(main, "switch", branch)
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", f"https://github.com/{head_repo}.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git(main, "fetch", "origin")
    git(main, "remote", "set-head", "origin", branch)
    git(main, "branch", f"--set-upstream-to=origin/{branch}", branch)
    github = MagicMock()
    github.fetch_worktree_head.return_value = (branch, head_repo)
    github.fetch_branchdiff_comparison.return_value = ("main", (branch, head_repo), None)
    git(origin, "branch", "issue-44", "next")
    workdir = str(tmp_path)
    pr = make_pr()
    helper = GitHelper()

    def open_pr():
        if action == "analysis":
            with analysis_worktree(workdir, pr, git=helper, github_client=github) as path:
                return Path(path), (Path(path) / "published.txt").read_text()
        if action == "branch-diff":
            path, comparison = prepare_branch_diff(
                workdir, pr, git=helper, github_client=github, refresh_existing_upstream=True
            )
            assert git(path, "rev-parse", comparison) == git(origin, "rev-parse", "main")
        else:
            path = Path(ensure_worktree(workdir, pr, github_client=github, for_terminal=True))
        return path, (path / "published.txt").read_text()

    assert open_pr() == (main, "PR contents\n")
    github.reset_mock()
    git(origin, "symbolic-ref", "HEAD", "refs/heads/next")
    gate, wait_for_filter = pause_git_hook
    git(
        main,
        "config",
        "filter.pause-switch.smudge",
        f'[ "${{PWD##*/}}" != {main.name} ] || {gate}; cat',
    )
    git(main, "config", "filter.pause-switch.required", "true")
    wait_for_refresh = observe_lock_contention(git_module._repository_locks, (main, "FETCH_HEAD"))
    issue_item = make_issue(44)
    issue_item.repo = head_repo
    with ThreadPoolExecutor(max_workers=2) as pool:
        issue = pool.submit(prepare_worktree, workdir, issue_item, github_client=github)
        with wait_for_filter("Git did not reach the root checkout filter", worker=issue):
            assert helper.get_current_branch(main) == branch
            opening = pool.submit(open_pr)
            assert wait_for_refresh(), f"{action} did not wait for the root refresh"
        assert issue.result(5).path == tmp_path / f"{main.name}_44"
        checkout, contents = opening.result(5)

    assert git(main, "branch", "--show-current") == "next"
    assert checkout == tmp_path / f"{main.name}_42"
    assert helper.get_current_branch(checkout) == branch
    assert contents == "PR contents\n"
    if action == "branch-diff":
        github.fetch_branchdiff_comparison.assert_called_once_with(pr)
    else:
        github.fetch_worktree_head.assert_called_once_with(pr)


def test_pr_terminal_reuses_root_that_claims_head_before_registration(
    tmp_path, monkeypatch, local_origin
):
    from concurrent.futures import ThreadPoolExecutor

    origin, git, github = local_origin
    git(origin, "switch", "feature-branch")
    (origin / "proposal.txt").write_text("PR contents\n")
    git(origin, "add", "proposal.txt")
    git(origin, "commit", "-m", "PR head")
    git(origin, "branch", "issue-44")
    git(origin, "switch", "main")
    workdir = tmp_path / "work"
    main = workdir / "owner_repo"
    git(tmp_path, "clone", "https://github.com/owner/repo.git", str(main))
    helper = GitHelper()
    branch_lock = helper.branch_checkout_lock
    registering, release = Event(), Event()

    def pause_before_branch_lock(path, branch):
        registering.set()
        assert release.wait(5)
        return branch_lock(path, branch)

    monkeypatch.setattr(helper, "branch_checkout_lock", pause_before_branch_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        opening = pool.submit(
            ensure_worktree,
            str(workdir),
            make_pr(),
            git=helper,
            github_client=github,
            for_terminal=True,
        )
        try:
            assert registering.wait(5), "the PR did not reach registration"
            assert git(main, "branch", "--show-current") == "main"
            git(origin, "switch", "feature-branch")
            issue = ensure_worktree(str(workdir), make_issue(44), github_client=github)
            assert git(issue, "branch", "--show-current") == "issue-44"
            assert git(main, "branch", "--show-current") == "feature-branch"
        finally:
            release.set()
        checkout = Path(opening.result(5))

    assert checkout == main
    assert (checkout / "proposal.txt").read_text() == "PR contents\n"
    assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/feature-branch"
    assert not (workdir / "owner_repo_42").exists()


@pytest.mark.parametrize("blocked", ["current", "behind", "root-merge"])
def test_current_default_does_not_block_independent_issue_checkouts(
    tmp_path, monkeypatch, checkout_clone, pause_git_hook, blocked
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    old_head = git(main, "rev-parse", "HEAD")
    behind = blocked != "current"
    if behind:
        (main / "published").write_text("remote update\n")
        git(main, "add", "published")
        if blocked == "root-merge":
            (main / "shared.gitconfig").write_text("[user]\n\temail = merged@example.com\n")
            git(main, "add", "shared.gitconfig")
        git(
            main,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "Update",
        )
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    if behind:
        git(main, "reset", "--hard", old_head)
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for number in (42, 43):
        git(main, "branch", "-D", f"issue-{number}")
    if blocked == "root-merge":
        git(main, "config", "include.path", str(main / "shared.gitconfig"))
        git(main, "fetch", "origin")
        assert git(main, "rev-parse", "origin/issue-43") == git(origin, "rev-parse", "issue-43")
    hook = main / ".git/hooks" / ("post-merge" if blocked == "root-merge" else "post-checkout")
    gate, wait_for_hook = pause_git_hook
    hook_cwd = hook.with_suffix(".cwd")
    hook.write_text(
        "#!/bin/sh\n"
        'case "${PWD##*/}" in owner_repo|owner_repo_42) ;; *) exit 0;; esac\n'
        f'echo "$PWD" > "{hook_cwd}"\n'
        f"exec {gate}\n"
    )
    hook.chmod(0o755)
    git(main, "config", "core.hooksPath", str(hook.parent))
    first_path, second_path = (tmp_path / f"owner_repo_{number}" for number in (42, 43))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(prepare_worktree, str(tmp_path), make_issue(42))
        with wait_for_hook("first checkout did not reach the hook", worker=first):
            assert hook_cwd.read_text().strip() == str(
                main if blocked == "root-merge" else first_path
            )
            assert git(main, "rev-parse", "HEAD") == git(origin, "rev-parse", "main")
            second = pool.submit(prepare_worktree, str(tmp_path), make_issue(43))
            assert second.result(3).path == second_path
            assert git(second_path, "rev-parse", "HEAD") == git(origin, "rev-parse", "issue-43")
            assert not first.done()
        assert first.result(5).path == first_path
    assert git(main, "rev-parse", "HEAD") == git(origin, "rev-parse", "main")
    if behind:
        assert (main / "published").read_text() == "remote update\n"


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

    with pytest.raises(RuntimeError, match="Failed to fast-forward the default branch"):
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
    tmp_path, monkeypatch, case_insensitive_lookup, fail, repo
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()
    waiting = _observe_checkout_wait(monkeypatch)
    helper = MagicMock(spec=GitHelper)
    helper.find_worktree_for_branch.return_value = None
    helper.worktree_proves_item.return_value = False
    main = tmp_path / "owner_repo"
    ready = main / "cloned"
    case_insensitive_lookup(tmp_path / "Owner_Repo", main)

    def clone(_repo, path):
        (path / "partial").write_text("checkout in progress")
        started.set()
        assert release.wait(5)
        if fail:
            raise RuntimeError("clone setup failed")
        (path / "cloned").write_text("HEAD")

    def create(_main, path, _branch, source, **_kwargs):
        path.write_text(f"{source} at {ready.read_text()}")

    helper.local_branch_exists.return_value = False
    helper.create_worktree.side_effect = create
    github = MagicMock()
    github.clone_repository.side_effect = clone
    github.fetch_worktree_head.side_effect = lambda item: (f"feature-{item.number}", item.repo)

    def prepare(number):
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
            assert waiting.wait(5), "follower did not reach the clone reservation"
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
    github.clone_repository.assert_called_once_with("owner/repo", main)


def test_clone_follower_rechecks_after_rollback(tmp_path, monkeypatch, local_origin):
    from concurrent.futures import ThreadPoolExecutor

    origin, git, github = local_origin
    workdir = tmp_path / "work"
    main = workdir / "owner_repo"
    cloned, sampled, fail, resume = Event(), Event(), Event(), Event()
    clone = github.clone_repository.side_effect
    is_dir = Path.is_dir

    def fail_first_clone(repo, path):
        clone(repo, path)
        if not cloned.is_set():
            cloned.set()
            assert fail.wait(5)
            raise RuntimeError("clone setup failed")

    def sample_clone(path):
        ready = is_dir(path)
        if path == main and ready and cloned.is_set() and not sampled.is_set():
            sampled.set()
            assert resume.wait(5)
        return ready

    github.clone_repository.side_effect = fail_first_clone
    monkeypatch.setattr(Path, "is_dir", sample_clone)

    def ensure_clone():
        worktree_module._ensure_clone(main, "owner/repo", None, git=GitHelper(), github=github)
        return git(main, "rev-parse", "HEAD")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ensure_clone)
        try:
            assert cloned.wait(5)
            follower = pool.submit(ensure_clone)
            assert sampled.wait(5), "follower did not see the private clone"
            fail.set()
            with pytest.raises(RuntimeError, match="clone setup failed"):
                first.result(5)
            assert not main.exists()
        finally:
            fail.set()
            resume.set()
        assert follower.result(5) == git(origin, "rev-parse", "HEAD")
    assert github.clone_repository.call_count == 2


def test_clone_cannot_take_a_path_reserved_for_worktree_creation(
    tmp_path, monkeypatch, checkout_clone, case_insensitive_lookup
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    path = tmp_path / "owner_repo_42"
    target = "https://forge.example/owner/Repo_42.git"
    alias = main_repo_path(str(tmp_path), target)
    # Model the volume's alias without changing the spelling used for reservations.
    case_insensitive_lookup(alias, path)
    stat, is_dir, run = Path.stat, Path.is_dir, subprocess.run
    monkeypatch.setattr(
        Path, "is_dir", lambda candidate: is_dir(path if candidate == alias else candidate)
    )
    monkeypatch.setattr(
        Path,
        "stat",
        lambda candidate, **kwargs: stat(path if candidate == alias else candidate, **kwargs),
    )

    def run_git(command, **kwargs):
        if kwargs.get("cwd") == alias:
            kwargs["cwd"] = path
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_git)
    started, release = Event(), Event()
    waiting = _observe_checkout_wait(monkeypatch)
    worktree_git, clone_git = GitHelper(), GitHelper()

    def hold_publication(checkout, **_kwargs):
        (checkout / "notes").write_text("checkout contents")
        started.set()
        assert release.wait(10)

    monkeypatch.setattr(worktree_git, "pull_ff_only", hold_publication)
    clone = MagicMock(side_effect=AssertionError("must not clone over the worktree"))
    monkeypatch.setattr(clone_git, "clone_repository", clone)

    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(ensure_worktree, str(tmp_path), make_issue(), git=worktree_git)
        try:
            assert started.wait(5)
            competitor = pool.submit(
                ensure_worktree, str(tmp_path), make_targeted_todo(43, target), git=clone_git
            )
            assert waiting.wait(5), "clone did not wait for the aliased worktree reservation"
            assert not competitor.done()
        finally:
            release.set()
        assert creator.result(5) == str(path)
        with pytest.raises(RuntimeError, match="belongs to a different repository"):
            competitor.result(5)

    clone.assert_not_called()
    assert (path / "notes").read_text() == "checkout contents"
    assert git(path, "branch", "--show-current") == "issue-42"
    assert worktree_git.branch_tracks_repository(path, "issue-42", "owner/repo")
    assert [
        line
        for line in git(main, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ] == [f"worktree {main.resolve()}", f"worktree {path.resolve()}"]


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

    def fail_pull(path, **_kwargs):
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
    heads = (("feature-a", "owner/repo"), ("feature-b", "owner/repo"))
    remote = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    for branch, _ in heads:
        git(remote, "branch", branch)
    github = MagicMock()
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

    assert path == tmp_path / "owner_repo_99"
    assert helper.branch_tracks_repository(path, *heads[1])
    assert helper.branch_tracks_repository(canonical, "issue-42", "owner/repo")
    assert not (tmp_path / "owner_repo_98").exists()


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
    pr = make_pr(99, "fork/repo")
    clone = tmp_path / "fork_repo"
    if warm:
        git(tmp_path, "clone", "https://github.com/fork/repo.git", str(clone))
        assert Path(ensure_worktree(workdir, pr, github_client=github)) == clone
        github.clone_repository.assert_not_called()
    else:
        assert Path(ensure_worktree(workdir, pr, github_client=github)) == clone
    assert GitHelper().branch_tracks_repository(clone, "main", "fork/repo")
    assert git(clone, "rev-parse", "HEAD") == git(fork, "rev-parse", "HEAD")


def test_merge_defers_while_fork_default_checkout_is_being_cloned(
    tmp_path, monkeypatch, checkout_clone, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    from workdash.repo_worktree import analysis_worktree, select_pull_request_checkout

    main, git = checkout_clone
    origin = tmp_path / "fork.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    clone = tmp_path / "fork_repo"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    gate, wait_for_hook = pause_git_hook
    hook.write_text(
        f'#!/bin/sh\n[ "$PWD" = "{clone}" ] || exit 0\ntouch unpublished\nexec {gate}\n'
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
    issue, pr = make_issue(42, "fork/repo"), make_pr(99, "fork/repo")
    sha = git(origin, "rev-parse", "main")

    def select():
        return select_pull_request_checkout(
            str(tmp_path),
            issue,
            pr,
            ("main", "fork/repo"),
            explicit=True,
            git=helper,
        )

    def merge_status(checkout):
        with checkout.protect_merge(sha) as status:
            return status

    def analyze():
        with analysis_worktree(
            str(tmp_path), make_issue(43, "fork/repo"), git=helper, github_client=github
        ) as path:
            assert git(path, "rev-parse", "HEAD") == sha

    before_clone = select()
    with ThreadPoolExecutor(max_workers=1) as pool:
        analysis = pool.submit(analyze)
        with wait_for_hook("the clone checkout hook did not start"):
            assert merge_status(select()) == "defer"
        analysis.result(5)

    assert merge_status(before_clone) == "defer"
    checkout = select()
    assert checkout.path == clone
    assert merge_status(checkout) == "unpublished"


def test_root_switch_to_pr_branch_waits_until_merge_finishes(
    tmp_path, checkout_clone, observe_lock_contention
):
    from concurrent.futures import ThreadPoolExecutor

    from workdash.repo_worktree import select_pull_request_checkout

    main, git = checkout_clone
    remote = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(remote, "branch", "feature")
    git(remote, "branch", "issue-44")
    git(remote, "symbolic-ref", "HEAD", "refs/heads/feature")
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    hook = main / ".git/hooks/post-checkout"
    hook.write_text('#!/bin/sh\n[ "${PWD##*/}" != owner_repo ] || touch unpublished\n')
    hook.chmod(0o755)
    helper = GitHelper()
    issue, pr = make_issue(), make_pr(99)
    head = ("feature", pr.repo)
    sha = git(remote, "rev-parse", "feature")
    wait_for_switch = observe_lock_contention(
        git_module._repository_locks, (main / ".git", "refs/heads/feature")
    )

    def select():
        return select_pull_request_checkout(
            str(tmp_path), issue, pr, head, explicit=True, git=helper
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        checkout = select()
        assert not checkout.exists()
        with checkout.protect_merge(sha) as status:
            assert status == "authorized"
            creating = pool.submit(ensure_worktree, str(tmp_path), make_issue(44), git=helper)
            assert wait_for_switch(), "the root switch did not wait for the merge"
            assert git(main, "branch", "--show-current") == "main"
            assert not (main / "unpublished").exists()
        assert creating.result(5) == str(tmp_path / "owner_repo_44")

    checkout = select()
    assert checkout.path == main
    with checkout.protect_merge(sha) as status:
        assert status == "unpublished"


def test_fork_default_checkout_cannot_fast_forward_during_merge(
    tmp_path, monkeypatch, checkout_clone, observe_lock_contention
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
    wait_for_refresh = observe_lock_contention(
        git_module._repository_locks, (clone.resolve(), "FETCH_HEAD")
    )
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
                make_pr(99, "fork/repo"),
                ("main", "fork/repo"),
                explicit=True,
                git=helper,
            )
            assert checkout.path == clone
            with checkout.protect_merge(old_head) as status:
                assert status == "authorized"
                switch.set()
                assert wait_for_refresh(), "default checkout refresh did not contend with merge"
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
    waiting = _observe_checkout_wait(monkeypatch)
    github = MagicMock()

    def pull(path, **_kwargs):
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
            assert waiting.wait(5)
            assert not preparing_pr.done()
        finally:
            release.set()
        assert Path(creating_issue.result(5)).name == "owner_repo_42"
        prepared = Path(preparing_pr.result(5))
    assert prepared.name == "owner_repo_99"
    assert git(prepared, "branch", "--show-current") == "issue-43"


def test_other_checkout_creation_finishes_during_post_merge_hook(
    tmp_path, checkout_clone, observe_lock_contention, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    github = MagicMock()
    contender = make_issue(43)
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
    gate, wait_for_hook = pause_git_hook
    hook.write_text(f'#!/bin/sh\nif [ "$PWD" = "{existing}" ]; then\n  exec {gate}\nfi\n')
    hook.chmod(0o755)
    git(main, "config", "--local", "core.hooksPath", str(hook.parent))
    helper = GitHelper()
    wait_for_refresh = observe_lock_contention(
        git_module._repository_locks, (existing.resolve(), "FETCH_HEAD")
    )

    def refresh():
        ensure_worktree(str(tmp_path), make_issue(42), git=helper)

    with ThreadPoolExecutor(max_workers=3) as pool:
        refreshing = pool.submit(refresh)
        with wait_for_hook("refresh did not reach the post-merge hook"):
            assert git(existing, "rev-parse", "HEAD") == new
            waiting = pool.submit(refresh)
            assert wait_for_refresh(), "same-checkout refresh did not wait for the merge hook"
            creating = pool.submit(ensure_worktree, str(tmp_path), contender, github_client=github)
            checkout = Path(creating.result(3))
            assert git(checkout, "rev-parse", "HEAD") == git(remote, "rev-parse", "issue-43")
            assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-43"
            assert not refreshing.done()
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
            RuntimeError, match=r"Failed to create worktree for branch issue-42:.*exit 1"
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


def test_pr_creation_coordinates_pull_from_origin(
    tmp_path, checkout_clone, observe_lock_contention, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "remote.origin.tagOpt", "--no-tags")
    git(main, "fetch", "origin")
    git(main, "config", "branch.issue-42.remote", "origin")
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
        "advance origin",
    )
    git(remote, "update-ref", "refs/heads/issue-42", new)
    hook = main / ".git/hooks/reference-transaction"
    fetching = tmp_path / "fetching"
    gate, wait_for_hook = pause_git_hook
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = prepared ] && grep -q "refs/remotes/origin/issue-42" && mkdir "{fetching}" 2>/dev/null; then\n'
        f"  exec {gate}\n"
        "fi\n"
    )
    hook.chmod(0o755)
    git(main, "config", "--local", "core.hooksPath", str(hook.parent))
    git(main, "update-ref", "refs/remotes/origin/main", old)
    git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("issue-43", "owner/repo")
    wait_for_write = observe_lock_contention(git_module._repository_locks, main / ".git")

    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshing = pool.submit(ensure_worktree, str(tmp_path), make_issue(42))
        with wait_for_hook("refresh did not use the configured tracking remote"):
            creating = pool.submit(
                ensure_worktree, str(tmp_path), make_pr(43), github_client=github
            )
            assert wait_for_write(), "PR creation did not contend with the tracking pull"
        assert refreshing.result(5) == str(existing)
        checkout = Path(creating.result(5))
    assert git(checkout, "branch", "--show-current") == "issue-43"
    assert git(existing, "rev-parse", "HEAD") == new


@pytest.mark.parametrize(
    ("fetch", "source", "name", "wildcard"),
    [
        pytest.param("pull", "refs/heads/incoming-", b"43", False, id="pull-exact"),
        pytest.param("pull", "refs/heads/incoming-", b"43", True, id="pull-wildcard"),
        pytest.param("review", "refs/heads/in\u2028coming-", b"43", True, id="review-unicode"),
        pytest.param("review", "refs/incoming-", b"43", False, id="review-shorthand"),
        pytest.param("default", "refs/heads/incoming-", b"43", True, id="default"),
        pytest.param("origin", "refs/heads/incoming-", b"\xff", False, id="origin-non-utf8-exact"),
        pytest.param(
            "origin", "refs/heads/incoming-", b"\xff", True, id="origin-non-utf8-wildcard"
        ),
    ],
)
def test_checkout_waits_for_fetch_writing_its_local_branch(
    tmp_path, checkout_clone, observe_lock_contention, pause_git_hook, fetch, source, name, wildcard
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "fetch", "origin")
    git(main, "worktree", "add", str(tmp_path / "owner_repo_42"), "issue-42")
    git(main, "branch", "unrelated")
    old = git(remote, "rev-parse", "main")
    advanced = git(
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
        "advance issue 43",
    )
    suffix = os.fsdecode(name)
    branch = f"issue-{suffix}"
    remote_branch = f"{source}{suffix}".removeprefix("refs/heads/")
    ref = f"refs/heads/{branch}"
    remote_ref = f"refs/heads/{remote_branch}"
    pattern = "*" if wildcard else suffix
    git(main, "update-ref", ref, old)
    git(remote, "update-ref", remote_ref, advanced)
    if fetch == "default":
        git(remote, "symbolic-ref", "HEAD", remote_ref)
    git(
        main,
        "config",
        "--add",
        "remote.origin.fetch",
        f"+{source}{pattern}:refs/heads/issue-{pattern}",
    )
    if fetch in {"review", "default"}:
        git(main, "config", "--add", "remote.origin.fetch", f"^{remote_ref}")
    gate, wait_for_hook = pause_git_hook
    paused = tmp_path / "paused"
    hook = main / ".git/hooks/reference-transaction"
    hook.write_bytes(
        os.fsencode(
            "#!/bin/sh\n"
            f'if [ "$1" = prepared ] && LC_ALL=C grep -aFxq "{old} {advanced} {ref}" && '
            f'mkdir "{paused}" 2>/dev/null; then\n'
            f"  exec {gate}\n"
            "fi\n"
        )
    )
    hook.chmod(0o755)
    wait_for_branch = observe_lock_contention(
        git_module._repository_locks, (main / ".git", f"branch-ref:{ref}")
    )
    checkout = tmp_path / "owner_repo_43"

    with ThreadPoolExecutor(max_workers=3) as pool:
        if fetch == "review":
            fetching = pool.submit(GitHelper().fetch_origin_branch, main, remote_branch)
        elif fetch == "default":
            fetching = pool.submit(GitHelper().refresh_origin_head, main)
        elif fetch == "origin":
            fetching = pool.submit(GitHelper().fetch_origin, main)
        else:
            fetching = pool.submit(ensure_worktree, str(tmp_path), make_issue(42))
        with wait_for_hook(f"fetch did not start updating {ref!r}", worker=fetching):
            if fetch == "origin":
                # Issue checkouts derive their branch names from the issue number.
                creating = pool.submit(GitHelper().create_worktree, main, checkout, branch, None)
            else:
                creating = pool.submit(ensure_worktree, str(tmp_path), make_issue(43))
            assert wait_for_branch(), "checkout setup did not wait for the fetch's branch update"
            assert git(main, "rev-parse", ref) == old
            unrelated = tmp_path / "unrelated"
            pool.submit(GitHelper().create_worktree, main, unrelated, "unrelated", None).result(5)
            assert git(unrelated, "branch", "--show-current") == "unrelated"
        fetching.result(5)
        creating.result(5)
    assert subprocess.check_output(["git", "symbolic-ref", "HEAD"], cwd=checkout) == (
        b"refs/heads/issue-" + name + b"\n"
    )
    assert git(checkout, "rev-parse", "HEAD") == advanced != old


def test_fetch_waiting_for_checkout_does_not_block_unrelated_checkout(
    tmp_path, checkout_clone, monkeypatch, observe_lock_contention
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(main, "branch", "issue-44")
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "branch", "-D", "issue-44")
    old = git(remote, "rev-parse", "issue-43")
    advanced = git(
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
        "advance issue 43",
    )
    source = "refs/heads/issue-43"
    target = "refs/heads/fetch-target"
    git(remote, "update-ref", source, advanced)
    git(main, "update-ref", target, old)
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "fetch", "origin")
    existing = tmp_path / "owner_repo_42"
    checkout = tmp_path / "owner_repo_43"
    git(main, "worktree", "add", str(existing), "issue-42")
    git(main, "config", "extensions.worktreeConfig", "true")
    git(
        existing,
        "config",
        "--worktree",
        "--add",
        "remote.origin.fetch",
        f"+{source}:{source}",
    )
    resetting, resume = Event(), Event()
    run = subprocess.run

    def pause_checkout(command, **kwargs):
        if command[:3] == ["git", "reset", "--hard"] and kwargs.get("cwd") == checkout:
            resetting.set()
            assert resume.wait(15)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", pause_checkout)
    wait_for_branch = observe_lock_contention(
        git_module._repository_locks, (main / ".git", f"branch-ref:{source}")
    )
    target_key = (main / ".git", f"branch-ref:{target}")
    wait_for_target = observe_lock_contention(git_module._repository_locks, target_key)
    with ThreadPoolExecutor(max_workers=3) as pool:
        # Hold the new target's guard without starting a second checkout.
        with git_module._repository_locks[target_key]:
            creating = pool.submit(ensure_worktree, str(tmp_path), make_issue(43))
            try:
                assert resetting.wait(5)
                refreshing = pool.submit(ensure_worktree, str(tmp_path), make_issue(42))
                assert wait_for_branch(), "refresh did not wait for the pending checkout"
                unrelated = pool.submit(ensure_worktree, str(tmp_path), make_issue(44))
                assert Path(unrelated.result(5)) == tmp_path / "owner_repo_44"
                assert not refreshing.done()
                git(existing, "config", "--worktree", "remote.origin.fetch", f"+{source}:{target}")
            finally:
                resume.set()
            assert wait_for_target(), "refresh did not wait for the newly configured destination"
            assert git(main, "rev-parse", target) == old
        assert creating.result(5) == str(checkout)
        assert refreshing.result(5) == str(existing)
    assert git(main, "rev-parse", target) == advanced
    assert git(tmp_path / "owner_repo_44", "rev-parse", "HEAD") == git(
        remote, "rev-parse", "issue-44"
    )


@pytest.fixture
def prune_checkout_clone(tmp_path, checkout_clone, monkeypatch):
    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(remote, "branch", "-D", "issue-43")
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "--add", "remote.origin.fetch", "+refs/heads/incoming-*:refs/heads/issue-*")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    return main, git


@pytest.mark.parametrize("pause_at", ["post-checkout", "publication"])
def test_fetch_prune_waits_until_named_worktree_is_published(
    tmp_path, prune_checkout_clone, monkeypatch, observe_lock_contention, pause_git_hook, pause_at
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = prune_checkout_clone
    git(main, "config", "fetch.prune", "false")
    checkout = tmp_path / "owner_repo_43"
    head = git(main, "rev-parse", "issue-43")
    if pause_at == "post-checkout":
        gate, wait_for_hook = pause_git_hook
        hook = main / ".git/hooks/post-checkout"
        hook.write_text(f'#!/bin/sh\nif [ "$PWD" = "{checkout}" ]; then exec {gate}; fi\n')
        hook.chmod(0o755)
    else:
        ready, publish = Event(), Event()
        unpublished_path = worktree_module._unpublished_path

        @contextmanager
        def pause_publication(path, key):
            with unpublished_path(path, key):
                yield
                ready.set()
                assert publish.wait(10)

        monkeypatch.setattr(worktree_module, "_unpublished_path", pause_publication)
    wait_for_branch = observe_lock_contention(
        git_module._repository_locks, (main / ".git", "branch-ref:refs/heads/issue-43")
    )
    pruning, resume = Event(), Event()
    run = subprocess.run

    def pause_prune(command, **kwargs):
        if command != [*_FETCH, "--atomic", "--prune", "--no-write-fetch-head", "origin"]:
            return run(command, **kwargs)
        published = worktree_module._is_published(checkout)
        pruning.set()
        if published:
            assert resume.wait(10)
        result = run(command, **kwargs)
        assert published, "fetch reached Git before the worktree was published"
        return result

    monkeypatch.setattr(subprocess, "run", pause_prune)
    helper = GitHelper()
    with ThreadPoolExecutor(max_workers=3) as pool:
        creating = pool.submit(ensure_worktree, str(tmp_path), make_issue(43), git=helper)
        try:
            with ExitStack() as pause:
                if pause_at == "post-checkout":
                    pause.enter_context(
                        wait_for_hook("worktree did not reach post-checkout", worker=creating)
                    )
                else:
                    pause.callback(publish.set)
                    assert ready.wait(5), "worktree did not reach publication"
                assert not worktree_module._is_published(checkout)
                fetching = pool.submit(helper.fetch_origin, main)
                assert wait_for_branch(), "pruning fetch did not wait for the private worktree"
                unrelated = tmp_path / "unrelated"
                pool.submit(helper.create_worktree, main, unrelated, "unrelated", "HEAD").result(5)
                assert not pruning.is_set()
            assert creating.result(5) == str(checkout)
            assert pruning.wait(5)
            assert git(checkout, "rev-parse", "--verify", "HEAD") == head
        finally:
            resume.set()
        fetching.result(5)
    assert not git(main, "branch", "--list", "issue-43")


def test_issue_checkout_reselects_start_point_after_waiting_for_prune(
    tmp_path, prune_checkout_clone, observe_lock_contention, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = prune_checkout_clone
    remote = tmp_path / "remote.git"
    ref = "refs/heads/issue-43"
    old = git(main, "rev-parse", ref)
    remote_tip = git(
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
        "advance remote issue 43",
    )
    git(remote, "update-ref", ref, remote_tip)
    # The pruning fetch must not also give native worktree add a tracking ref to guess.
    git(
        main,
        "config",
        "--fixed-value",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/main:refs/remotes/origin/main",
        "+refs/heads/*:refs/remotes/origin/*",
    )
    git(main, "update-ref", "-d", "refs/remotes/origin/issue-43")
    gate, wait_for_hook = pause_git_hook
    hook = main / ".git/hooks/reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = prepared ] && grep -q " {"0" * len(old)} {ref}$"; then\n'
        f"  exec {gate}\n"
        "fi\n"
    )
    hook.chmod(0o755)
    wait_for_branch = observe_lock_contention(
        git_module._repository_locks, (main / ".git", f"branch-ref:{ref}")
    )
    checkout = tmp_path / "owner_repo_43"

    with ThreadPoolExecutor(max_workers=2) as pool:
        fetching = pool.submit(GitHelper().fetch_origin, main)
        with wait_for_hook("fetch did not begin pruning the local issue branch", worker=fetching):
            creating = pool.submit(ensure_worktree, str(tmp_path), make_issue(43))
            assert wait_for_branch(), "issue checkout did not wait for the pruning fetch"
            assert git(main, "rev-parse", ref) == old
        fetching.result(5)
        assert creating.result(5) == str(checkout)
    assert git(checkout, "branch", "--show-current") == "issue-43"
    assert git(checkout, "rev-parse", "HEAD") == remote_tip
    assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-43"


def test_creation_refresh_pruning_its_own_branch_rolls_back(tmp_path, prune_checkout_clone):
    main, git = prune_checkout_clone
    git(main, "config", "fetch.prune", "true")
    checkout = tmp_path / "owner_repo_43"

    with pytest.raises(RuntimeError, match="issue-43 has no valid HEAD after refresh"):
        ensure_worktree(str(tmp_path), make_issue(43))

    assert worktree_module._checkout_presence(checkout) == "absent"
    assert f"worktree {checkout}" not in git(main, "worktree", "list", "--porcelain").splitlines()


@pytest.mark.parametrize(
    "lookup_args",
    [["--symref", "origin", "HEAD"], ["--exit-code", "--heads", "origin", "refs/heads/issue-43"]],
    ids=["default", "named"],
)
def test_origin_discovery_does_not_block_unrelated_checkout(
    tmp_path, checkout_clone, monkeypatch, lookup_args
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(main, "branch", "issue-44")
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "branch", "-D", "issue-43", "issue-44")
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    discovering, resume = Event(), Event()
    run = subprocess.run

    def pause_lookup(command, **kwargs):
        if command == ["git", "ls-remote", *lookup_args] and not discovering.is_set():
            discovering.set()
            assert resume.wait(15)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", pause_lookup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creating = pool.submit(ensure_worktree, str(tmp_path), make_issue(43))
        try:
            assert discovering.wait(5), "issue 43 did not start remote discovery"
            unrelated = pool.submit(ensure_worktree, str(tmp_path), make_issue(44)).result(5)
            assert git(unrelated, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-44"
            assert git(unrelated, "rev-parse", "HEAD") == git(remote, "rev-parse", "issue-44")
            assert not creating.done()
        finally:
            resume.set()
        checkout = creating.result(5)
    assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/issue-43"


def test_origin_discovery_accepts_rewritten_local_path_with_non_utf8_bytes(
    tmp_path, checkout_clone, monkeypatch
):
    main, git = checkout_clone
    mirror = tmp_path / os.fsdecode(b"mirror-\xff.git")
    git(tmp_path, "clone", "--bare", str(main), str(mirror))
    git(mirror, "branch", "-m", "main", "mirror-default")
    git(main, "update-ref", "-d", "refs/remotes/origin/issue-43")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{mirror}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repo.git")

    helper = GitHelper()
    helper.refresh_origin_head(main)
    assert git(main, "symbolic-ref", "refs/remotes/origin/HEAD") == (
        "refs/remotes/origin/mirror-default"
    )
    assert git(main, "rev-parse", "origin/HEAD") == git(mirror, "rev-parse", "HEAD")
    assert helper.fetch_origin_branch(main, "issue-43")
    assert git(main, "rev-parse", "origin/issue-43") == git(mirror, "rev-parse", "issue-43")


def test_upstream_fetch_reselects_requested_parent_after_waiting(
    tmp_path, checkout_clone, monkeypatch, observe_lock_contention
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for parent in ("first", "second"):
        remote = tmp_path / f"{parent}.git"
        git(tmp_path, "clone", "--bare", str(main), str(remote))
        git(main, "config", f"url.{remote}.insteadOf", f"https://github.com/{parent}/repo.git")
    requested = tmp_path / "first.git"
    expected = git(
        requested,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        "HEAD^{tree}",
        "-p",
        "HEAD",
        "-m",
        "Advance the requested parent",
    )
    git(requested, "update-ref", "refs/heads/main", expected)
    git(main, "remote", "add", "upstream", "https://github.com/original/repo.git")
    git(main, "config", "--add", "remote.upstream.fetch", "+refs/heads/main:refs/heads/busy")
    busy = (main.resolve() / ".git", "branch-ref:refs/heads/busy")
    wait_for_fetch = observe_lock_contention(git_module._repository_locks, busy)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with git_module._repository_locks[busy]:
            fetching = pool.submit(GitHelper().fetch_upstream, main, "first/repo")
            assert wait_for_fetch()
            assert git(main, "config", "remote.upstream.url") == "https://github.com/first/repo.git"
            git(main, "remote", "set-url", "upstream", "https://github.com/second/repo.git")
        fetching.result(5)
    assert git(main, "rev-parse", "upstream/main") == expected


@pytest.mark.parametrize("first", ["fetch", "refresh"])
@pytest.mark.parametrize(
    "include_location",
    ["external", "tracked", "tracked-shared", "tracked-fast-forward", "worktree-fast-forward"],
)
def test_fetch_uses_one_included_config_during_root_refresh(
    tmp_path, checkout_clone, monkeypatch, observe_lock_contention, first, include_location
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    tracked = include_location != "external"
    conditional = (main if tracked else tmp_path) / "on-main.gitconfig"
    git(
        tmp_path,
        "config",
        "--file",
        str(conditional),
        "remote.origin.fetch",
        "+refs/heads/main:refs/heads/only-on-main",
    )
    if tracked:
        git(main, "config", "user.name", "Test")
        git(main, "config", "user.email", "test@example.com")
        git(main, "add", conditional.name)
        git(main, "commit", "-m", "Map a local branch on main")
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "fetch", "origin")
    git(main, "remote", "set-head", "origin", "main")
    merging = include_location.endswith("-fast-forward")
    if merging:
        git(main, "reset", "--hard", "HEAD^")
    else:
        git(main, "switch", "-c", "previous-default")
        if tracked:
            conditional.write_text("[user]\n\temail = previous@example.com\n")
            git(main, "commit", "-am", "Keep only identity on previous default")
    before = git(main, "rev-parse", "HEAD")
    fetch_path = main
    if include_location == "tracked-shared" or merging:
        fetch_path = tmp_path / "owner_repo_42"
        git(main, "worktree", "add", str(fetch_path), "issue-42")
        if include_location == "worktree-fast-forward":
            git(main, "config", "extensions.worktreeConfig", "true")
            git(fetch_path, "config", "--worktree", "include.path", str(conditional))
        else:
            git(main, "config", "include.path", str(conditional))
    else:
        git(main, "config", "includeIf.onbranch:main.path", str(conditional))
    paused, resume = Event(), Event()
    run = subprocess.run
    helper = GitHelper()

    def fetch():
        helper.fetch_origin(fetch_path)

    def refresh():
        helper.fast_forward_default_branch(main)

    if first == "fetch":
        first_op, second_op = fetch, refresh
        paused_command = [*_FETCH, "--atomic", "--prune", "--no-write-fetch-head", "origin"]
        wait_key = main.resolve() / ".git"
    else:
        first_op, second_op = refresh, fetch
        paused_command = ["git", "merge", "--ff-only"] if merging else ["git", "switch", "main"]
        wait_key = (main.resolve(), "FETCH_HEAD")

    def pause_git(command, **kwargs):
        if command[: len(paused_command)] == paused_command:
            paused.set()
            assert resume.wait(15)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", pause_git)
    wait_for_second = observe_lock_contention(git_module._repository_locks, wait_key)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_task = pool.submit(first_op)
        try:
            assert paused.wait(5)
            second_task = pool.submit(second_op)
            assert wait_for_second(), f"the second operation did not wait for the {first}"
            assert git(main, "rev-parse", "HEAD") == before
            assert git(main, "branch", "--show-current") == (
                "main" if merging else "previous-default"
            )
        finally:
            resume.set()
        first_task.result(5)
        second_task.result(5)
    assert git(main, "branch", "--show-current") == "main"
    if first == "fetch":
        assert not git(main, "branch", "--list", "only-on-main")
    else:
        assert git(main, "rev-parse", "only-on-main") == git(remote, "rev-parse", "main")


@pytest.mark.parametrize(
    "case", ["default-url-change", "review-url-change", "review-missing", "default-same-url"]
)
def test_explicit_origin_fetch_uses_one_remote_during_root_switch(
    tmp_path, checkout_clone, monkeypatch, observe_lock_contention, case
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    primary = tmp_path / "primary.git"
    mirror = tmp_path / "mirror.git"
    git(tmp_path, "clone", "--bare", str(main), str(primary))
    if case == "default-same-url":
        git(main, "remote", "set-url", "origin", str(primary))
    else:
        git(tmp_path, "clone", "--bare", str(primary), str(mirror))
        git(mirror, "branch", "-m", "main", "mirror-default")
        git(main, "remote", "set-url", "origin", str(mirror))
        conditional = tmp_path / "on-previous-default.gitconfig"
        git(main, "config", "--file", str(conditional), f"url.{primary}.insteadOf", str(mirror))
        git(main, "config", "includeIf.onbranch:previous-default.path", str(conditional))
    git(main, "switch", "-c", "previous-default")
    git(main, "fetch", "origin")
    git(main, "remote", "set-head", "origin", "main")
    review_branch = "mirror-default" if case == "review-missing" else "main"
    git(
        main,
        "config",
        "--add",
        "remote.origin.fetch",
        f"+refs/heads/{review_branch}:refs/heads/busy",
    )

    run = subprocess.run
    default_lookups = []
    review_lookups = []

    def record_lookup(command, **kwargs):
        result = run(command, **kwargs)
        if command[:3] == ["git", "ls-remote", "--symref"]:
            default_lookups.append(result.stdout)
        elif command[:3] == ["git", "ls-remote", "--exit-code"]:
            review_lookups.append(result.returncode)
        return result

    monkeypatch.setattr(subprocess, "run", record_lookup)
    helper = GitHelper()
    busy = (main.resolve() / ".git", "branch-ref:refs/heads/busy")
    wait_for_fetch = observe_lock_contention(git_module._repository_locks, busy)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with git_module._repository_locks[busy]:
            if case.startswith("review-"):
                refreshing = pool.submit(
                    helper.fetch_origin_branch, main, review_branch, missing_ok=True
                )
            else:
                refreshing = pool.submit(helper.refresh_origin_head, main)
            assert wait_for_fetch(), "refresh did not wait for the primary's local destination"
            pool.submit(helper.fast_forward_default_branch, main).result(5)
        result = refreshing.result(5)

    assert git(main, "branch", "--show-current") == "main"
    if case == "review-url-change":
        assert result is False
        assert review_lookups == [0, 2]
    elif case == "review-missing":
        assert result is True
        assert review_lookups == [2, 0]
        assert git(main, "rev-parse", "origin/mirror-default") == git(mirror, "rev-parse", "HEAD")
    elif case == "default-url-change":
        assert git(main, "symbolic-ref", "refs/remotes/origin/HEAD") == (
            "refs/remotes/origin/mirror-default"
        )
        assert git(main, "rev-parse", "origin/HEAD") == git(mirror, "rev-parse", "HEAD")
    else:
        assert len(default_lookups) == 1
        assert git(main, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/main"
        assert git(main, "rev-parse", "refs/heads/busy") == git(primary, "rev-parse", "HEAD")


def test_excluded_fetch_mapping_does_not_delay_unrelated_checkout(
    tmp_path, checkout_clone, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(main, "branch", "issue-44")
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(main, "branch", "-D", "issue-44")
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(remote, "branch", "incoming-43")
    git(main, "config", "--add", "remote.origin.fetch", "+refs/heads/incoming-*:refs/heads/issue-*")
    git(main, "config", "--add", "remote.origin.fetch", "^refs/heads/incoming-43")
    checkout = tmp_path / "owner_repo_43"
    resetting, resume = Event(), Event()
    run = subprocess.run

    def pause_checkout(command, **kwargs):
        if command[:3] == ["git", "reset", "--hard"] and kwargs.get("cwd") == checkout:
            resetting.set()
            assert resume.wait(10)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", pause_checkout)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creating = pool.submit(ensure_worktree, str(tmp_path), make_issue(43))
        try:
            assert resetting.wait(5)
            unrelated = pool.submit(ensure_worktree, str(tmp_path), make_issue(44)).result(5)
            assert git(unrelated, "rev-parse", "HEAD") == git(remote, "rev-parse", "issue-44")
        finally:
            resume.set()
        assert creating.result(5) == str(checkout)
    assert git(checkout, "rev-parse", "HEAD") == git(remote, "rev-parse", "issue-43")


@pytest.mark.parametrize(
    ("default_branch", "extra_mapping"),
    [
        pytest.param(False, None, id="review"),
        pytest.param(True, None, id="default"),
        pytest.param(False, "+issue-43:refs/heads/issue-43", id="review-shorthand"),
    ],
)
def test_explicit_fetch_does_not_wait_for_an_unrelated_local_branch(
    tmp_path, checkout_clone, monkeypatch, default_branch, extra_mapping
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    main, git = checkout_clone
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(main), str(remote))
    git(remote, "branch", "review-head")
    git(remote, "symbolic-ref", "HEAD", "refs/heads/review-head")
    git(main, "config", f"url.{remote}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "--add", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
    if extra_mapping:
        git(main, "config", "--add", "remote.origin.fetch", extra_mapping)
    checkout = tmp_path / "issue-43"
    resetting, resume = Event(), Event()
    run = subprocess.run

    def pause_checkout(command, **kwargs):
        if command[:3] == ["git", "reset", "--hard"] and kwargs.get("cwd") == checkout:
            resetting.set()
            assert resume.wait(10)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", pause_checkout)
    helper = GitHelper()
    with ThreadPoolExecutor(max_workers=2) as pool:
        creating = pool.submit(helper.create_worktree, main, checkout, "issue-43", None)
        try:
            assert resetting.wait(5)
            if default_branch:
                fetching = pool.submit(helper.refresh_origin_head, main)
            else:
                fetching = pool.submit(helper.fetch_origin_branch, main, "review-head")
            fetching.result(5)
        finally:
            resume.set()
        creating.result(5)

    sha = git(remote, "rev-parse", "review-head")
    assert git(main, "rev-parse", "refs/remotes/origin/review-head") == sha
    assert git(main, "rev-parse", "refs/heads/review-head") == sha


def test_review_fetch_coordinates_tracking_ref_updates(
    tmp_path, checkout_clone, observe_lock_contention, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    git(main, "config", "remote.origin.tagOpt", "--no-tags")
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
    git(origin, "update-ref", "refs/heads/review-head", new)
    hook = main / ".git/hooks/reference-transaction"
    gate, wait_for_hook = pause_git_hook
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = prepared ] && grep -q "refs/remotes/origin/main" && mkdir "{tmp_path}/fetching" 2>/dev/null; then\n'
        f"  exec {gate}\n"
        "fi\n"
    )
    hook.chmod(0o755)
    git(main, "config", "--local", "core.hooksPath", str(hook.parent))
    github = MagicMock()
    github.fetch_worktree_head.side_effect = lambda item: (f"issue-{item.number}", item.repo)
    wait_for_write = observe_lock_contention(git_module._repository_locks, main / ".git")

    def prepare(number):
        return ensure_worktree(str(tmp_path), make_pr(number), github_client=github)

    def fetch_review_head():
        GitHelper().fetch_origin_branch(review_source, "review-head")

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(prepare, 42)
        with wait_for_hook("PR creation did not update the tracking ref"):
            second = pool.submit(prepare, 43)
            reviewing = pool.submit(fetch_review_head)
            for _ in range(2):
                assert wait_for_write(), "both followers must contend on the shared write guard"
            assert not first.done()
        reviewing.result(5)
        assert {Path(call.result(5)).name for call in (first, second)} == {
            "owner_repo_42",
            "owner_repo_43",
        }
    assert git(main, "rev-parse", "origin/main") == new
    assert git(main, "rev-parse", "origin/review-head") == new


def test_sha_inspection_does_not_wait_for_tracking_fetch(
    tmp_path, monkeypatch, checkout_clone, pause_first_fetch
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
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
    git(origin, "update-ref", "refs/heads/main", head)

    helper = GitHelper()
    with ThreadPoolExecutor(max_workers=2) as pool:
        refreshing = pool.submit(helper.fetch_origin_branch, main, "main")
        with pause_first_fetch():
            inspecting = pool.submit(helper.has_unpublished_work, checkout, head, allow_behind=True)
            assert inspecting.result(2) is False
            assert not refreshing.done()
        assert refreshing.result(5)
    assert git(main, "rev-parse", "origin/main") == head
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


def test_analysis_reports_git_refresh_failure(tmp_path, monkeypatch, checkout_clone):
    from workdash.repo_worktree import analysis_worktree

    main, _ = checkout_clone
    helper = GitHelper()
    error = "fatal: failed to read .git/worktrees/linked/commondir: Success"
    refresh = MagicMock(side_effect=subprocess.CalledProcessError(1, "git fetch", stderr=error))
    monkeypatch.setattr(helper, "refresh_origin_head", refresh)
    with (
        pytest.raises(RuntimeError, match=r"Failed to refresh origin/HEAD.*exit 1"),
        analysis_worktree(str(tmp_path), make_issue(), git=helper, github_client=MagicMock()),
    ):
        pytest.fail("analysis must not run with an unrefreshed checkout")
    refresh.assert_called_once_with(main, configure_fetch=False)


def test_registration_hook_only_delays_worktrees_in_its_clone(
    tmp_path, checkout_clone, observe_lock_contention, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    main, git = checkout_clone
    other = tmp_path / "other"
    git(tmp_path, "clone", str(main), str(other))
    git(other, "branch", "issue-42", "origin/issue-42")
    hook = main / ".git/hooks/reference-transaction"
    gate, wait_for_hook = pause_git_hook
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = prepared ] && grep -q " HEAD$" && mkdir "{tmp_path}/registered" 2>/dev/null; then\n'
        f"  exec {gate}\n"
        "fi\n"
    )
    hook.chmod(0o755)
    git(main, "config", "core.hooksPath", str(hook.parent))
    wait_for_registration = observe_lock_contention(
        git_module._repository_locks, (main / ".git", "worktree")
    )
    named = tmp_path / "named"
    unrelated = tmp_path / "unrelated"

    def detached():
        with GitHelper().detached_worktree(
            main, "HEAD", prefix="register-", name="checkout"
        ) as path:
            assert git(path, "rev-parse", "HEAD") == git(main, "rev-parse", "HEAD")

    with ThreadPoolExecutor(max_workers=3) as pool:
        review = pool.submit(detached)
        with wait_for_hook("Git did not reach its registration hook", worker=review):
            same = pool.submit(GitHelper().create_worktree, main, named, "issue-42", None)
            assert wait_for_registration()
            pool.submit(GitHelper().create_worktree, other, unrelated, "issue-42", None).result(5)
            assert git(unrelated, "branch", "--show-current") == "issue-42"
            assert not named.exists()
        review.result(5)
        same.result(5)
    assert git(named, "branch", "--show-current") == "issue-42"
    assert git(main, "worktree", "list", "--porcelain").count("worktree ") == 2


@pytest.mark.parametrize(
    "checkout_kind", ["named", "detached", "configured", "unrelated-include", "missing-file"]
)
def test_checkout_progress_during_another_native_worktree_add(
    tmp_path, monkeypatch, checkout_clone, checkout_kind, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    from workdash.repo_worktree import analysis_worktree

    main, git = checkout_clone
    if checkout_kind in {"configured", "missing-file"}:
        version = git(main, "version").split()[2]
        if tuple(map(int, version.split(".")[:2])) < (2, 54):
            pytest.skip("requires Git 2.54 configured hooks")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin.as_uri()}.insteadOf", "https://github.com/owner/repo.git")
    sha = git(main, "rev-parse", "HEAD")
    if checkout_kind == "unrelated-include":
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
        include = tmp_path / "identity.gitconfig"
        git(main, "config", "--file", str(include), "user.name", "Checkout Author")
        git(main, "config", "--global", f"includeIf.gitdir:{main}/.git.path", str(include))
    gate, wait_for_hook = pause_git_hook
    command = f'[ "${{PWD##*/}}" != owner_repo_42 ] || exec {gate}'
    if checkout_kind in {"configured", "missing-file"}:
        if checkout_kind == "missing-file":
            git(main, "config", "core.hooksPath", "hooks")
        git(main, "config", "hook.setup.event", "post-checkout")
        git(main, "config", "hook.setup.command", f"{command}\n:")
        git(main, "config", "hook.unrelated.event", "pre-commit")
        git(main, "config", "hook.unrelated.command", "exit 1")
    else:
        hook = main / ".git/hooks/post-checkout"
        shebang = "#!/bin/sh\n" if checkout_kind == "detached" else ""
        hook.write_text(f"{shebang}{command}\n")
        hook.chmod(0o755)
        git(main, "config", "core.hooksPath", str(hook.parent))
    github = MagicMock()
    github.fetch_worktree_head.side_effect = lambda item: (f"issue-{item.number}", "owner/repo")

    def analyze(number):
        with analysis_worktree(
            str(tmp_path), make_issue(number), git=GitHelper(), github_client=github
        ) as path:
            assert git(path, "rev-parse", "HEAD") == sha
            assert git(path, "branch", "--show-current") == ""
        assert not Path(path).exists()
        assert f"worktree {path}" not in git(main, "worktree", "list", "--porcelain").splitlines()

    def open_pr():
        path = ensure_worktree(str(tmp_path), make_pr(), github_client=github)
        assert git(path, "branch", "--show-current") == "issue-42"

    with ThreadPoolExecutor(max_workers=2) as pool:
        adding = pool.submit(analyze, 42) if checkout_kind == "detached" else pool.submit(open_pr)

        with wait_for_hook("checkout hook did not start", worker=adding):
            if checkout_kind != "detached":
                assert existing_worktree_path(str(tmp_path), make_pr()) is None
            pool.submit(analyze, 43).result(3)
            assert not adding.done()
        adding.result(5)
    if checkout_kind != "detached":
        assert existing_worktree_path(str(tmp_path), make_pr()) == tmp_path / "owner_repo_42"


def test_analysis_fetch_ignores_temporary_worktree_head(tmp_path, monkeypatch, checkout_clone):
    main, git = checkout_clone
    version = git(main, "version").split()[2].split(".")
    if tuple(map(int, version[:2])) < (2, 41):
        pytest.skip("requires Git fetch connectivity checks to honor fetch.hideRefs")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "remote", "set-url", "origin", str(origin))
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "--detach", str(linked))

    helper = GitHelper()
    head = helper.get_git_path("HEAD", linked)
    saved_head = head.read_bytes()
    sha = git(origin, "rev-parse", "HEAD")
    # Model Git's temporary HEAD without depending on the timing of registration.
    head.write_text("0" * len(sha) + "\n")
    try:
        helper.refresh_origin_head(main, configure_fetch=False)
        assert git(main, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/main"
        assert git(main, "rev-parse", "origin/HEAD") == sha
    finally:
        head.write_bytes(saved_head)


@pytest.mark.parametrize("item_type", ["pr", "issue"])
@pytest.mark.parametrize(
    ("working_remote", "excluded"),
    [(".", False), ("team", False), ("origin", False), ("origin", True), ("team", True)],
)
def test_dashboard_diff_refreshes_comparison_base_and_working_upstream(
    tmp_path, monkeypatch, checkout_clone, item_type, working_remote, excluded
):
    main, git = checkout_clone
    helper = GitHelper()
    checkout = worktree_path(str(tmp_path), "owner/repo", 42)
    git(main, "worktree", "add", str(checkout), "issue-42")
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    git(main, "branch", "release/2026")
    (checkout / "renderer.txt").write_text("proposed renderer\n")
    git(checkout, "add", "renderer.txt")
    git(checkout, "commit", "-m", "Update renderer")
    git(main, "switch", "-c", "team-base", "issue-42")
    git(checkout, "branch", "--set-upstream-to=team-base")

    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(main), str(origin))
    git(main, "config", f"url.{origin.as_uri()}.insteadOf", "https://github.com/owner/repo.git")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    default = "main" if item_type == "pr" else "release/2026"
    git(origin, "symbolic-ref", "HEAD", f"refs/heads/{default}")
    git(main, "fetch", "origin")
    git(main, "remote", "set-head", "origin", default)
    github = MagicMock()
    github.fetch_branchdiff_comparison.return_value = (
        "release/2026",
        ("issue-43", "owner/repo"),
        None,
    )
    item = make_linked_pr(99, 42) if item_type == "pr" else make_issue(42)

    offline = origin.rename(tmp_path / "offline.git")
    path, base = prepare_branch_diff(
        str(tmp_path), item, git=helper, github_client=github, refresh_existing_upstream=True
    )
    assert path == checkout
    assert helper.get_changed_files(base, path) == ["renderer.txt"]

    offline.rename(origin)
    git(origin, "update-ref", "refs/heads/release/2026", "refs/heads/issue-42")
    if working_remote == "team":
        team = tmp_path / "team.git"
        git(tmp_path, "clone", "--bare", str(main), str(team))
        git(main, "remote", "add", "team", str(team))
        git(main, "fetch", "team")
    if working_remote != ".":
        git(checkout, "branch", f"--set-upstream-to={working_remote}/team-base")
    if excluded:
        git(main, "config", "--add", "remote.origin.fetch", "^refs/heads/release/2026")
    cached_base = git(main, "rev-parse", "origin/release/2026")
    (main / "notes.txt").write_text("working upstream update\n")
    git(main, "add", "notes.txt")
    git(main, "commit", "-m", "Continue upstream work")
    if working_remote != ".":
        git(main, "push", working_remote, "team-base")

    with monkeypatch.context() as patch:
        run = MagicMock(wraps=subprocess.run)
        patch.setattr(git_module.subprocess, "run", run)
        path, base = prepare_branch_diff(
            str(tmp_path), item, git=helper, github_client=github, refresh_existing_upstream=True
        )
    assert path == checkout
    assert git(path, "rev-parse", "HEAD") == git(main, "rev-parse", "team-base")
    assert git(path, "rev-parse", "origin/release/2026") == (
        cached_base if excluded else git(origin, "rev-parse", "release/2026")
    )
    assert helper.get_changed_files(base, path) == (
        ["notes.txt", "renderer.txt"] if excluded else ["notes.txt"]
    )
    fetches = [cmd for call in run.call_args_list if "fetch" in (cmd := call.args[0])]
    assert [cmd[-1] for cmd in fetches] == (
        ["origin"] if working_remote == "origin" else [working_remote, "origin"]
    )


@pytest.fixture
def fork_comparison(tmp_path, monkeypatch, checkout_clone):
    main, git = checkout_clone
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    git(main, "switch", "issue-42")
    (main / "proposal.txt").write_text("fork proposal\n")
    git(main, "add", "proposal.txt")
    git(main, "commit", "-m", "Propose fork change")
    git(main, "switch", "main")
    fork = tmp_path / "fork.git"
    git(tmp_path, "clone", "--bare", str(main), str(fork))
    (main / "parent.txt").write_text("parent update\n")
    git(main, "add", "parent.txt")
    git(main, "commit", "-m", "Advance parent base")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/fork/repo.git")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{main}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "https://github.com/owner/repo.git")
    github = MagicMock()
    github.fetch_worktree_head.return_value = ("issue-42", "fork/repo")
    github.fetch_branchdiff_comparison.return_value = ("main", ("issue-42", "fork/repo"), None)
    github.clone_repository.side_effect = lambda repo, path, branch=None: git(
        tmp_path,
        "clone",
        *(["--branch", branch] if branch is not None else []),
        f"https://github.com/{repo}.git",
        str(path),
    )
    return main, fork, git, github


@pytest.mark.parametrize(
    "parent_state",
    [
        "offline",
        "repointed",
        "wrong-tip",
        "no-live-base",
        "deleted",
        "cache-write-rejected",
        "parent-merged-proposal",
    ],
)
def test_fork_diff_after_upgrade_requires_the_legacy_ref_to_match_github(
    tmp_path, monkeypatch, fork_comparison, parent_state
):
    parent, _, git, github = fork_comparison
    git(parent, "branch", "release", "main")
    base_sha = git(parent, "rev-parse", "release")
    historical_sha = git(parent, "rev-parse", "release^")
    # Recreate the checkout left by a version that only saved upstream tracking refs.
    clone = tmp_path / "fork_repo"
    github.clone_repository("fork/repo", clone)
    git(clone, "remote", "add", "-f", "upstream", "https://github.com/owner/repo.git")
    checkout = tmp_path / "fork_repo_42"
    git(clone, "worktree", "add", "--track", "-b", "issue-42", str(checkout), "origin/issue-42")
    assert git(checkout, "rev-parse", "upstream/release") == base_sha
    assert not git(checkout, "for-each-ref", "refs/workdash/branchdiff/")
    (checkout / "proposal.txt").write_text("local proposal edit\n")
    if parent_state in {"cache-write-rejected", "parent-merged-proposal"}:
        historical_sha = base_sha
        git(parent, "switch", "release")
        if parent_state == "parent-merged-proposal":
            git(parent, "merge", "--no-edit", "issue-42")
        else:
            git(parent, "commit", "--allow-empty", "-m", "Advance parent after the last fetch")
    if parent_state == "wrong-tip":
        # The URL may point at the right parent while the ref still reflects an earlier remote.
        git(clone, "update-ref", "refs/remotes/upstream/release", "origin/issue-42")
    if parent_state == "repointed":
        git(clone, "remote", "set-url", "upstream", "https://github.com/sibling/repo.git")
    if parent_state == "deleted":
        git(parent, "branch", "-D", "release")
    elif parent_state != "parent-merged-proposal":
        monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{tmp_path / 'unavailable.git'}.insteadOf")
    live_sha = (
        None if parent_state in {"deleted", "no-live-base"} else git(parent, "rev-parse", "release")
    )
    if parent_state == "cache-write-rejected":
        hook = clone / ".git/hooks/reference-transaction"
        hook.write_text(
            '#!/bin/sh\nif [ "$1" = prepared ] && grep -q " refs/workdash/"; then exit 1; fi\n'
        )
        hook.chmod(0o755)
    run = subprocess.run

    def gh_metadata(command, **kwargs):
        if command[0] != "gh":
            return run(command, **kwargs)
        assert command[:4] == ["gh", "api", "graphql", "-f"]
        assert command[-2:] == ["--jq", ".data.repository.pullRequest"]
        payload = {
            "baseRefName": "release",
            "baseRefOid": base_sha if live_sha is None else historical_sha,
            "baseRef": {"target": {"oid": live_sha}} if live_sha else None,
            "headRefName": "issue-42",
            "headRepository": {"name": "repo"},
            "headRepositoryOwner": {"login": "fork"},
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload))

    monkeypatch.setattr(subprocess, "run", gh_metadata)

    def open_diff(*, dashboard=False):
        return prepare_branch_diff(
            str(tmp_path),
            make_pr(),
            git=GitHelper(),
            github_client=GitHubClient(),
            refresh_existing_upstream=dashboard,
        )

    if parent_state in {"offline", "repointed", "cache-write-rejected", "parent-merged-proposal"}:
        if parent_state == "offline":
            with pytest.raises(
                RuntimeError, match="Cannot fetch Branch Diff base owner/repo:release"
            ):
                open_diff(dashboard=True)
        path, comparison = open_diff()
        assert path == checkout
        diff = git(checkout, "diff", comparison, "--", "proposal.txt")
        assert "+local proposal edit" in diff
        if parent_state == "parent-merged-proposal":
            assert "-fork proposal" not in diff
        assert git(checkout, "rev-parse", comparison) == base_sha
        assert git(checkout, "rev-parse", "upstream/release") == base_sha
        if parent_state == "cache-write-rejected":
            assert comparison == base_sha
            assert not git(checkout, "for-each-ref", "refs/workdash/branchdiff/")
        if parent_state == "offline":
            monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{parent}.insteadOf")
            git(parent, "switch", "release")
            git(parent, "merge", "--no-edit", "issue-42")
        if parent_state in {"offline", "parent-merged-proposal"}:
            assert open_diff(dashboard=True) == (checkout, comparison)
            assert git(checkout, "rev-parse", comparison) == git(parent, "rev-parse", "release")
            assert "-fork proposal" in git(checkout, "diff", comparison, "--", "proposal.txt")
        if parent_state == "repointed":
            assert git(checkout, "config", "remote.upstream.url") == (
                "https://github.com/sibling/repo.git"
            )
            assert open_diff(dashboard=True) == (checkout, comparison)
            assert git(checkout, "config", "remote.upstream.url") == (
                "https://github.com/sibling/repo.git"
            )
    else:
        with pytest.raises(RuntimeError, match="Branch Diff base owner/repo:release"):
            open_diff()
        scoped_refs = git(
            checkout, "for-each-ref", "--format=%(refname)", "refs/workdash/branchdiff/"
        )
        assert not any(ref.endswith("/release") for ref in scoped_refs.splitlines())


def test_new_fork_pr_uses_the_clones_shared_upstream(tmp_path, monkeypatch, fork_comparison):
    main, fork, git, github = fork_comparison
    first_pr = make_pr()
    first = Path(ensure_worktree(str(tmp_path), first_pr, github_client=github))
    (first / "proposal.txt").write_text("uncommitted proposal\n")
    assert existing_worktree_path(str(tmp_path), first_pr) == first

    sibling = tmp_path / "sibling.git"
    git(tmp_path, "clone", "--bare", str(fork), str(sibling))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{sibling}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    git(fork, "update-ref", "refs/heads/issue-43", "refs/heads/issue-42")
    github.fetch_worktree_head.return_value = ("issue-43", "fork/repo")
    pr = make_pr(43, "sibling/repo")

    second = Path(ensure_worktree(str(tmp_path), pr, github_client=github))

    assert second == tmp_path / "fork_repo_43"
    assert (second / "proposal.txt").read_text() == "fork proposal\n"
    assert existing_worktree_path(str(tmp_path), pr) == second
    assert existing_worktree_path(str(tmp_path), first_pr) is None
    assert git(first, "rev-parse", "upstream/main") == git(sibling, "rev-parse", "main")
    assert git(first, "rev-parse", "upstream/main") != git(main, "rev-parse", "main")
    assert (first / "proposal.txt").read_text() == "uncommitted proposal\n"


def test_alternate_upstream_url_does_not_match_an_unrelated_forks_checkout(
    tmp_path, monkeypatch, fork_comparison
):
    _, fork, git, github = fork_comparison
    other_fork = tmp_path / "other-fork.git"
    git(tmp_path, "clone", "--bare", str(fork), str(other_fork))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{other_fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/fork-b/repo.git")
    helper = GitHelper()
    unrelated = ensure_worktree(
        str(tmp_path), make_issue(42, "fork/repo"), git=helper, github_client=github
    )
    git(unrelated, "remote", "add", "upstream", "ssh://git@ssh.github.com:443/owner/repo.git")
    actual = Path(
        ensure_worktree(
            str(tmp_path), make_issue(43, "fork-b/repo"), git=helper, github_client=github
        )
    )
    github.fetch_worktree_head.return_value = ("issue-43", "fork-b/repo")
    pr = make_pr(42)

    assert existing_terminal_worktree(str(tmp_path), pr, git=helper, github_client=github) == actual
    assert prepare_worktree(str(tmp_path), pr, git=helper, github_client=github).path == actual


def test_fork_diff_comparison_survives_another_parents_checkout(
    tmp_path, monkeypatch, fork_comparison, pause_git_hook
):
    from concurrent.futures import ThreadPoolExecutor

    main, fork, git, github = fork_comparison
    sibling = tmp_path / "sibling.git"
    git(tmp_path, "clone", "--bare", str(fork), str(sibling))
    # The other parent has already merged the proposal; only the first diff should show it.
    git(sibling, "update-ref", "refs/heads/main", "refs/heads/issue-42")
    git(fork, "update-ref", "refs/heads/issue-43", "refs/heads/issue-42")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "4")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{sibling}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    monkeypatch.setenv("GIT_CONFIG_KEY_3", f"url.{main}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_3", "https://github.com/owner/.github.git")
    github.fetch_branchdiff_comparison.side_effect = lambda item: (
        "main",
        (f"issue-{item.number}", "fork/repo"),
        None,
    )
    clone = tmp_path / "fork_repo"
    github.clone_repository("fork/repo", clone)
    gate, wait_for_hook = pause_git_hook
    hook = clone / ".git/hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\n[ "${{PWD##*/}}" != fork_repo_42 ] || exec {gate}\n')
    hook.chmod(0o755)
    helper = GitHelper()
    first_pr = make_pr(42, "owner/.github")
    second_pr = make_pr(43, "sibling/repo")

    def open_diff(item, dashboard=False):
        return prepare_branch_diff(
            str(tmp_path),
            item,
            git=helper,
            github_client=github,
            refresh_existing_upstream=dashboard,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        preparing = pool.submit(open_diff, first_pr)
        with wait_for_hook("first fork checkout did not reach its hook", worker=preparing):
            second, second_base = pool.submit(open_diff, second_pr, True).result(3)
            assert not preparing.done()
        first, first_base = preparing.result(5)

    assert git(first, "rev-parse", first_base) == git(main, "rev-parse", "main")
    assert helper.get_changed_files(first_base, first) == ["proposal.txt"]
    assert git(second, "rev-parse", second_base) == git(sibling, "rev-parse", "main")
    assert helper.get_changed_files(second_base, second) == []
    assert git(first, "rev-parse", "upstream/main") == git(sibling, "rev-parse", "main")
    with monkeypatch.context() as offline:
        offline.setenv("GIT_CONFIG_KEY_3", f"url.{tmp_path / 'offline-parent'}.insteadOf")
        for dashboard in (False, True):
            assert open_diff(first_pr, dashboard=dashboard) == (first, first_base)
            assert helper.get_changed_files(first_base, first) == ["proposal.txt"]
            assert helper.remote_repo(first, "upstream") == "sibling/repo"
    assert open_diff(first_pr) == (first, first_base)
    assert existing_worktree_path(str(tmp_path), first_pr, git=helper) is None
    with ExitStack() as pinned:
        path, fd = existing_worktree_path(
            str(tmp_path), first_pr, pinned=pinned, git=helper, include_diff_marker=True
        )
        assert path == first and os.path.samestat(os.fstat(fd), first.stat())
    git(main, "merge", "--no-edit", "issue-42")
    assert helper.fork_diff_base(first, first_pr.repo, "main", refresh=True) == first_base
    assert helper.get_changed_files(first_base, first) == []
    assert helper.remote_repo(second, "upstream") == "sibling/repo"
    assert git(first, "rev-parse", "upstream/main") == git(sibling, "rev-parse", "main")
    with monkeypatch.context() as offline:
        offline.setenv("GIT_ALLOW_PROTOCOL", "")
        assert open_diff(second_pr) == (second, second_base)
    assert git(first, "rev-parse", first_base) == git(main, "rev-parse", "main")
    assert git(second, "rev-parse", second_base) == git(sibling, "rev-parse", "main")

    hook.unlink()
    git(first, "switch", "-c", "local-draft")
    (first / "proposal.txt").write_text("local draft edit\n")
    helper = GitHelper()
    with ThreadPoolExecutor(max_workers=1) as pool, helper._registration_lock(first):
        lookup = pool.submit(
            existing_worktree_path, str(tmp_path), first_pr, git=helper, include_diff_marker=True
        )
        assert lookup.result(3) == first
    assert open_diff(make_pr(42, "Owner/.GitHub")) == (first, first_base)
    assert "+local draft edit" in git(first, "diff", first_base, "--", "proposal.txt")
    assert helper.remote_repo(first, "upstream") == "sibling/repo"
    with pytest.raises(RuntimeError, match="already occupied"):
        open_diff(make_pr(42, "other/repo"))


def test_dashboard_fork_diff_pulls_working_files_from_selected_parent(tmp_path, fork_comparison):
    main, _, git, github = fork_comparison
    helper = GitHelper()
    pr = make_pr()
    checkout, comparison = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    git(checkout, "branch", "--set-upstream-to=upstream/issue-42", "issue-42")
    git(main, "switch", "issue-42")
    (main / "published.txt").write_text("new working files\n")
    git(main, "add", "published.txt")
    git(main, "commit", "-m", "Advance the tracked branch")
    git(main, "switch", "main")

    assert prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=True
    ) == (checkout, comparison)
    assert git(checkout, "rev-parse", "HEAD") == git(main, "rev-parse", "issue-42")
    assert (checkout / "published.txt").read_text() == "new working files\n"


@pytest.mark.parametrize("rewrite", [False, True], ids=["repointed", "rewritten"])
def test_dashboard_fork_diff_does_not_pull_working_files_from_shared_upstream(
    tmp_path, monkeypatch, fork_comparison, caplog, rewrite
):
    main, fork, git, github = fork_comparison
    sibling = tmp_path / "sibling"
    git(tmp_path, "clone", "--branch", "issue-42", str(fork), str(sibling))
    git(sibling, "branch", "main", "origin/main")
    (sibling / "proposal.txt").write_text("sibling change\n")
    git(
        sibling,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-am",
        "Advance sibling",
    )
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{sibling}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    github.fetch_branchdiff_comparison.side_effect = lambda item: (
        "main",
        (f"issue-{item.number}", "fork/repo"),
        None,
    )
    helper = GitHelper()
    pr = make_pr(42)
    first, base = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    original = git(first, "rev-parse", "HEAD")
    git(first, "branch", "--set-upstream-to=upstream/issue-42", "issue-42")
    prepare_branch_diff(
        str(tmp_path),
        make_pr(43, "sibling/repo"),
        git=helper,
        github_client=github,
        refresh_existing_upstream=False,
    )
    assert git(first, "rev-parse", "@{upstream}") == git(sibling, "rev-parse", "issue-42")
    cached = git(first, "rev-parse", base)
    if rewrite:
        ssh = tmp_path / "ssh"
        ssh.write_text(f'#!/bin/sh\nexec git-upload-pack "{sibling}"\n')
        ssh.chmod(0o755)
        monkeypatch.setenv("GIT_SSH", str(ssh))
        monkeypatch.setenv("GIT_SSH_VARIANT", "simple")
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ssh")
        git(first, "remote", "set-url", "upstream", "https://github.com/owner/repo.git")
        git(
            first,
            "config",
            "url.ssh://git@github.com/sibling/repo.git.insteadOf",
            "https://github.com/owner/repo.git",
        )
        assert (
            git(first, "remote", "get-url", "upstream") == "ssh://git@github.com/sibling/repo.git"
        )
    git(main, "commit", "--allow-empty", "-m", "Advance the selected parent")

    assert prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=True
    ) == (first, base)
    assert git(first, "rev-parse", "HEAD") == original
    assert (first / "proposal.txt").read_text() == "fork proposal\n"
    assert git(first, "rev-parse", base) == (cached if rewrite else git(main, "rev-parse", "main"))
    assert helper.remote_repo(first, "upstream") == ("owner/repo" if rewrite else "sibling/repo")
    reason = (
        "Git rewrites upstream from owner/repo to sibling/repo."
        if rewrite
        else "upstream source sibling/repo is neither the selected fork nor its parent."
    )
    assert f"Skipped working-branch refresh in {first}: {reason}" in caplog.messages

    from workdash.repo_worktree import analysis_worktree

    with analysis_worktree(str(tmp_path), pr, git=helper, github_client=github) as selected:
        assert selected == str(first)
        assert git(first, "rev-parse", "HEAD") == original
        assert (first / "proposal.txt").read_text() == "fork proposal\n"


def test_cached_fork_diff_opens_when_checkout_marker_cannot_be_written(
    tmp_path, monkeypatch, fork_comparison, caplog
):
    import errno

    _, _, _, github = fork_comparison
    helper = GitHelper()
    pr = make_pr()

    def open_diff():
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
        )

    checkout, comparison = open_diff()
    touch = Path.touch

    def fail_marker_write(path, *args, **kwargs):
        if path.parent.name == "branchdiff-prs":
            raise OSError(errno.ENOSPC, "No space left on device")
        return touch(path, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", fail_marker_write)
    assert open_diff() == (checkout, comparison)
    assert helper.get_changed_files(comparison, checkout) == ["proposal.txt"]
    assert f"Could not record Branch Diff checkout in {checkout}" in caplog.text


@pytest.mark.parametrize("hook_changes_tracking", [False, True], ids=["preserve", "hook"])
def test_resumed_fork_checkout_keeps_its_tracking_remote(
    tmp_path, fork_comparison, hook_changes_tracking
):
    main, fork, git, github = fork_comparison
    git(main, "branch", "feature", "main")
    git(fork, "branch", "feature", "issue-42")
    helper = GitHelper()
    head = ("feature", "fork/repo")
    github.fetch_worktree_head.return_value = head
    pr = make_pr()
    path = Path(ensure_worktree(str(tmp_path), pr, git=helper, github_client=github))
    git(path, "remote", "set-url", "upstream", "https://github.com/fork/repo.git")
    git(path, "fetch", "upstream")
    git(path, "branch", "--set-upstream-to=upstream/feature", "feature")
    if hook_changes_tracking:
        git(fork, "update-ref", "refs/heads/feature", "refs/heads/main")
        hook = tmp_path / "fork_repo/.git/hooks/reference-transaction"
        hook.write_text(
            '#!/bin/sh\nif [ "$1" = prepared ] && grep -q " refs/remotes/upstream/feature$"; then\n'
            "    git config branch.feature.merge refs/heads/main\nfi\n"
        )
        hook.chmod(0o755)

    checkout = select_pull_request_checkout(
        str(tmp_path), make_issue(), pr, head, explicit=True, git=helper
    ).resolve(github_client=github)
    assert checkout.path == path
    if hook_changes_tracking:
        with pytest.raises(RuntimeError, match="Cannot verify worktree"):
            checkout.refresh()
        assert git(path, "config", "branch.feature.merge") == "refs/heads/main"
    else:
        checkout.refresh()
        assert git(path, "rev-parse", "--abbrev-ref", "@{upstream}") == "upstream/feature"
        assert git(path, "rev-parse", "@{upstream}") == git(fork, "rev-parse", "feature")
    assert helper.remote_repo(path, "upstream") == "fork/repo"


@pytest.mark.parametrize("offline", [False, True], ids=["online", "offline"])
def test_fork_branch_reuse_preserves_its_tracking_remote(tmp_path, fork_comparison, offline):
    from workdash.repo_worktree import analysis_worktree

    main, fork, git, github = fork_comparison
    git(main, "branch", "feature", "main")
    git(fork, "branch", "feature", "issue-42")
    head = ("feature", "fork/repo")
    github.fetch_worktree_head.return_value = head
    helper = GitHelper()
    pr = make_pr()
    path = Path(ensure_worktree(str(tmp_path), pr, git=helper, github_client=github))
    git(path, "remote", "set-url", "upstream", "https://github.com/fork/repo.git")
    git(path, "fetch", "upstream")
    git(path, "branch", "--set-upstream-to=upstream/feature", "feature")
    git(fork, "branch", "other-fork-change", "feature")
    assert existing_worktree_path(str(tmp_path), pr, git=helper) is None

    fork_tip = git(fork, "rev-parse", "feature")
    if offline:
        fork.rename(tmp_path / "offline-fork")
    with analysis_worktree(str(tmp_path), pr, git=helper, github_client=github) as selected:
        assert selected == str(path)
        assert helper.remote_repo(path, "upstream") == "fork/repo"
        assert git(path, "rev-parse", "--abbrev-ref", "@{upstream}") == "upstream/feature"
        assert git(path, "rev-parse", "@{upstream}") == fork_tip
        if not offline:
            assert git(path, "rev-parse", "upstream/other-fork-change") == fork_tip


def test_resumed_fork_refresh_preserves_a_peer_tracking_upstream(tmp_path, fork_comparison):
    _, fork, git, github = fork_comparison
    github.fetch_worktree_head.side_effect = lambda item: (f"issue-{item.number}", "fork/repo")
    helper = GitHelper()
    pr = make_pr(42)
    first = Path(ensure_worktree(str(tmp_path), pr, git=helper, github_client=github))
    peer = Path(ensure_worktree(str(tmp_path), make_pr(43), git=helper, github_client=github))
    git(peer, "remote", "set-url", "upstream", "https://github.com/fork/repo.git")
    git(peer, "fetch", "upstream")
    git(peer, "branch", "--set-upstream-to=upstream/issue-43", "issue-43")
    assert helper.branch_tracks_repository(peer, "issue-43", "fork/repo")
    git(fork, "branch", "new-fork-ref", "issue-43")

    checkout = select_pull_request_checkout(
        str(tmp_path), make_issue(), pr, ("issue-42", "fork/repo"), explicit=True, git=helper
    ).resolve(github_client=github)
    assert checkout.path == first
    checkout.refresh()

    assert helper.remote_repo(peer, "upstream") == "fork/repo"
    assert helper.branch_tracks_repository(peer, "issue-43", "fork/repo")
    assert git(peer, "rev-parse", "upstream/new-fork-ref") == git(fork, "rev-parse", "issue-43")


def test_ordinary_fork_branch_reuse_restores_the_selected_parent(
    tmp_path, monkeypatch, fork_comparison
):
    main, fork, git, github = fork_comparison
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    github.fetch_branchdiff_comparison.side_effect = lambda item: (
        "main",
        (f"issue-{item.number}", "fork/repo"),
        None,
    )
    helper = GitHelper()
    pr = make_pr(42)
    first, _ = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    prepare_branch_diff(
        str(tmp_path),
        make_pr(43, "sibling/repo"),
        git=helper,
        github_client=github,
        refresh_existing_upstream=False,
    )
    assert helper.remote_repo(first, "upstream") == "sibling/repo"
    assert git(first, "rev-parse", "upstream/main") == git(fork, "rev-parse", "main")
    hooks = tmp_path / "branch-hooks"
    hooks.mkdir()
    hook = hooks / "reference-transaction"
    hook.write_text(
        '#!/bin/sh\nif [ "$1" = prepared ] && grep -q " refs/remotes/upstream/main$"; then exit 1; fi\n'
    )
    hook.chmod(0o755)
    branch_config = tmp_path / "branch.config"
    git(tmp_path, "config", "--file", str(branch_config), "core.hooksPath", str(hooks))
    git(first, "config", "includeIf.onbranch:issue-42.path", str(branch_config))

    checkout = prepare_worktree(
        str(tmp_path), pr, git=helper, github_client=github, expected_head=("issue-42", "fork/repo")
    )
    assert checkout.path == first
    assert helper.remote_repo(first, "upstream") == "owner/repo"
    checkout.refresh()
    assert git(first, "rev-parse", "upstream/main") == git(main, "rev-parse", "main")


@pytest.mark.parametrize("head_available", [True, False], ids=["published-head", "draft-only"])
def test_fork_coding_and_analysis_do_not_use_a_marked_draft(
    tmp_path, monkeypatch, fork_comparison, head_available
):
    from workdash.config import AgentConfig, WorkdashConfig
    from workdash.control import session as control

    _, fork, git, github = fork_comparison
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    head = ("issue-42", "fork/repo")
    pr = make_pr(42)
    helper = GitHelper()
    draft, _ = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    git(draft, "switch", "-c", "local-draft")
    (draft / "proposal.txt").write_text("local draft edit\n")
    if not head_available:
        github.fetch_branchdiff_comparison.return_value = ("main", ("issue-43", "fork/repo"), None)
    current, _ = prepare_branch_diff(
        str(tmp_path),
        make_pr(43, "sibling/repo"),
        git=helper,
        github_client=github,
        refresh_existing_upstream=False,
    )
    assert current != draft
    github.fetch_worktree_head.return_value = head
    github.fetch_linked_issues_for_pull_request.return_value = ()
    github.fetch_launch_context.return_value = {}
    backend = MagicMock(github_client=github)
    report = tmp_path / "report.md"
    backend.analysis_cache.build_analysis_path.return_value = report

    def analyze(_item, *, cwd, **kwargs):
        report.write_text((Path(cwd) / "proposal.txt").read_text())
        return str(report)

    backend.analyze_item.side_effect = analyze
    session = control.WorkdashSession(
        config=WorkdashConfig(
            workdir=str(tmp_path), agents={"pi": AgentConfig(launch="pi", analyze="pi -p")}
        ),
        backend=backend,
        work_items=[pr],
        suggestion_markers={},
        zellij_session="test-session",
        primary_address=("127.0.0.1", 0),
    )
    panes = [
        {"id": i, "title": f"code_{path.name}", "pane_cwd": str(path)}
        for i, path in enumerate((draft, current), start=1)
    ]
    monkeypatch.setattr(control.launcher.zellij, "load_zellij_panes", lambda _: panes)
    target = "owner/repo#PR-42"
    if head_available:
        launched = session.code(target=target)
        session.analyze(target=target, prefer_cache=False)
        assert (launched["status"], launched["pane_id"]) == ("already_running", "terminal_2")
        assert report.read_text() == "fork proposal\n"
        git(current, "remote", "set-url", "upstream", "https://github.com/sibling/repo.git")
        assert (
            existing_terminal_worktree(str(tmp_path), pr, git=helper, github_client=github)
            == current
        )
        github.fetch_worktree_head.reset_mock()
        assert ensure_worktree(
            str(tmp_path), pr, git=helper, github_client=github, for_terminal=True
        ) == str(current)
        github.fetch_worktree_head.assert_called_once_with(pr)
        assert helper.remote_repo(current, "upstream") == pr.repo
    else:
        assert helper.find_worktree_for_branch(draft, head[0]) is None
        with pytest.raises(RuntimeError, match="already occupied"):
            session.code(target=target)
        with pytest.raises(RuntimeError, match="already occupied"):
            session.analyze(target=target, prefer_cache=False)
        backend.analyze_item.assert_not_called()
    assert git(draft, "branch", "--show-current") == "local-draft"


def test_fork_diff_does_not_remember_checkout_that_only_matches_shared_upstream(
    tmp_path, monkeypatch, fork_comparison
):
    _, fork, git, github = fork_comparison
    helper = GitHelper()
    first = Path(ensure_worktree(str(tmp_path), make_pr(), git=helper, github_client=github))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    github.fetch_worktree_head.return_value = ("issue-43", "fork/repo")
    second = Path(
        ensure_worktree(
            str(tmp_path), make_pr(43, "sibling/repo"), git=helper, github_client=github
        )
    )
    github.fetch_branchdiff_comparison.return_value = ("main", ("issue-43", "fork/repo"), None)
    pr = make_pr(42, "sibling/repo")

    def open_diff():
        return prepare_branch_diff(
            str(tmp_path),
            pr,
            git=GitHelper(),
            github_client=github,
            refresh_existing_upstream=False,
        )[0]

    # The legacy lookup initially finds the same-number checkout via shared upstream.
    assert open_diff() == first
    assert git(first, "branch", "--show-current") == "issue-42"
    git(fork, "branch", "issue-44", "issue-42")
    github.fetch_worktree_head.return_value = ("issue-44", "fork/repo")
    ensure_worktree(str(tmp_path), make_pr(44), git=helper, github_client=github)
    assert helper.remote_repo(first, "upstream") == "owner/repo"
    assert open_diff() == second
    assert git(second, "branch", "--show-current") == "issue-43"


def test_uncached_fork_diff_retarget_offline_does_not_repoint_upstream(
    tmp_path, monkeypatch, fork_comparison
):
    main, fork, git, github = fork_comparison
    helper = GitHelper()
    pr = make_pr()
    checkout, _ = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    git(main, "branch", "new-base")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    github.fetch_worktree_head.return_value = ("issue-43", "fork/repo")
    ensure_worktree(str(tmp_path), make_pr(43, "sibling/repo"), git=helper, github_client=github)
    main.rename(tmp_path / "offline-parent")
    github.fetch_branchdiff_comparison.return_value = ("new-base", ("issue-42", "fork/repo"), None)

    for dashboard in (False, True):
        with pytest.raises(RuntimeError) as error:
            prepare_branch_diff(
                str(tmp_path),
                pr,
                git=helper,
                github_client=github,
                refresh_existing_upstream=dashboard,
            )
        assert helper.remote_repo(checkout, "upstream") == "sibling/repo"
        assert "Cannot fetch Branch Diff base owner/repo:new-base" in str(error.value)
        assert git(checkout, "rev-parse", "upstream/main") == git(fork, "rev-parse", "main")


@pytest.mark.parametrize("dashboard", [False, True], ids=["checkout", "dashboard"])
def test_fork_upstream_refresh_fetches_initialized_submodules(tmp_path, fork_comparison, dashboard):
    main, fork, git, github = fork_comparison
    library = tmp_path / "library"
    git(tmp_path, "init", "-b", "main", str(library))
    git(library, "config", "user.name", "Test")
    git(library, "config", "user.email", "test@example.com")
    git(library, "commit", "--allow-empty", "-m", "Initial library")
    git(main, "submodule", "add", str(library), "lib")
    git(main, "commit", "-m", "Add submodule")
    git(fork, "fetch", str(main), "+refs/heads/main:refs/heads/main")
    if dashboard:
        git(fork, "update-ref", "refs/heads/issue-42", "main")
    checkout = tmp_path / "fork_repo"
    git(
        tmp_path, "clone", "--recurse-submodules", "https://github.com/fork/repo.git", str(checkout)
    )
    git(checkout, "remote", "add", "upstream", "https://github.com/owner/repo.git")
    git(checkout, "config", "fetch.recurseSubmodules", "on-demand")
    helper = GitHelper()
    if dashboard:
        checkout, _ = prepare_branch_diff(
            str(tmp_path),
            make_pr(),
            git=helper,
            github_client=github,
            refresh_existing_upstream=False,
        )
        git(checkout, "submodule", "update", "--init")

    git(library, "commit", "--allow-empty", "-m", "Advance library")
    new_submodule = git(library, "rev-parse", "HEAD")
    git(main, "update-index", "--cacheinfo", f"160000,{new_submodule},lib")
    git(main, "commit", "-m", "Advance parent gitlink")
    with pytest.raises(subprocess.CalledProcessError):
        git(checkout / "lib", "cat-file", "-e", f"{new_submodule}^{{commit}}")

    if dashboard:
        path, comparison = prepare_branch_diff(
            str(tmp_path),
            make_pr(),
            git=helper,
            github_client=github,
            refresh_existing_upstream=True,
        )
        assert path == checkout
        assert git(checkout, "rev-parse", comparison) == git(main, "rev-parse", "main")
    else:
        helper.fetch_upstream(checkout)

    assert git(checkout, "rev-parse", "upstream/main") == git(main, "rev-parse", "main")
    assert git(checkout / "lib", "cat-file", "-t", new_submodule) == "commit"


@pytest.mark.parametrize("preparation", ["fresh-clone", "upstream-fetch"])
def test_fork_checkout_succeeds_when_private_comparison_refs_are_rejected(
    tmp_path, monkeypatch, fork_comparison, preparation
):
    main, fork, git, github = fork_comparison
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    rejected = tmp_path / "rejected"
    hook = hooks / "reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = prepared ] && grep -q " refs/workdash/"; then\n'
        f'  echo rejected >> "{rejected}"\n'
        "  exit 1\n"
        "fi\n"
    )
    hook.chmod(0o755)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    git(main, "config", "--global", "core.hooksPath", str(hooks))
    pr = make_pr()
    if preparation == "fresh-clone":
        clone = github.clone_repository.side_effect

        def gh_clone(repo, path):
            clone(repo, path)
            git(path, "remote", "add", "-f", "upstream", "https://github.com/owner/repo.git")

        github.clone_repository.side_effect = gh_clone
        item = make_issue(repo="fork/repo")
    else:
        github.clone_repository("fork/repo", tmp_path / "fork_repo")
        item = pr

    helper = GitHelper()
    checkout = Path(ensure_worktree(str(tmp_path), item, git=helper, github_client=github))
    assert git(checkout, "rev-parse", "HEAD") == git(fork, "rev-parse", "issue-42")
    assert git(checkout, "rev-parse", "upstream/main") == git(main, "rev-parse", "main")
    assert rejected.read_text() == "rejected\n"
    main.rename(tmp_path / "offline-parent")
    with pytest.raises(RuntimeError, match="Cannot fetch Branch Diff base owner/repo:main"):
        prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
        )
    assert rejected.read_text() == "rejected\n"


@pytest.mark.parametrize("alternate_parent", [False, True], ids=["separate-cache", "scoped-fetch"])
def test_fork_diff_keeps_disk_base_when_comparison_update_is_rejected(
    tmp_path, monkeypatch, fork_comparison, alternate_parent
):
    main, fork, git, github = fork_comparison
    helper = GitHelper()
    pr = make_pr()

    def open_diff(git_helper, *, refresh=True):
        return prepare_branch_diff(
            str(tmp_path),
            pr,
            git=git_helper,
            github_client=github,
            refresh_existing_upstream=refresh,
        )

    checkout, cached_ref = open_diff(helper, refresh=False)
    old_base = git(checkout, "rev-parse", cached_ref)
    rejected = tmp_path / "rejected"
    hook = tmp_path / "fork_repo/.git/hooks/reference-transaction"
    hook.write_text(
        '#!/bin/sh\nif [ "$1" = prepared ] && grep -q " refs/workdash/"; then\n'
        f'  touch "{rejected}"\n  exit 1\nfi\n'
    )
    hook.chmod(0o755)
    if alternate_parent:
        monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
        monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{fork}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
        git(checkout, "remote", "set-url", "upstream", "https://github.com/sibling/repo.git")
        git(checkout, "fetch", "upstream")
    git(main, "merge", "--no-edit", "issue-42")

    if not alternate_parent:
        assert ensure_worktree(
            str(tmp_path), pr, git=helper, github_client=github, for_terminal=True
        ) == str(checkout)
        assert rejected.exists()
        rejected.unlink()
    assert open_diff(helper) == (checkout, cached_ref)
    assert rejected.exists()
    assert open_diff(GitHelper(), refresh=False) == (checkout, cached_ref)
    assert git(checkout, "rev-parse", cached_ref) == old_base
    assert helper.get_changed_files(cached_ref, checkout) == ["proposal.txt"]
    parent = fork if alternate_parent else main
    assert git(checkout, "rev-parse", "upstream/main") == git(parent, "rev-parse", "main")


@pytest.mark.parametrize("rewrite", [False, True], ids=["repointed", "rewritten"])
@pytest.mark.parametrize("dashboard", [False, True], ids=["terminal", "dashboard"])
def test_fork_diff_keeps_its_cache_when_native_fetch_hook_changes_upstream(
    tmp_path, monkeypatch, fork_comparison, rewrite, dashboard
):
    main, fork, git, github = fork_comparison
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    helper = GitHelper()
    pr = make_pr()

    def open_diff(refresh):
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=refresh
        )

    checkout, comparison = open_diff(False)
    verified = git(checkout, "rev-parse", comparison)
    git(main, "merge", "--no-edit", "issue-42")
    if rewrite:
        ssh = tmp_path / "ssh"
        ssh.write_text(f'#!/bin/sh\nexec git-upload-pack "{fork}"\n')
        ssh.chmod(0o755)
        monkeypatch.setenv("GIT_SSH", str(ssh))
        monkeypatch.setenv("GIT_SSH_VARIANT", "simple")
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ssh")
        change = (
            "url.ssh://git@github.com/sibling/repo.git.insteadOf https://github.com/owner/repo.git"
        )
    else:
        change = "remote.upstream.url https://github.com/sibling/repo.git"
    hook = tmp_path / "fork_repo/.git/hooks/reference-transaction"
    hook.write_text(
        '#!/bin/sh\nif [ "$1" = committed ] && grep -q " refs/remotes/upstream/main$"; then\n'
        f"    git config {change}\nfi\n"
    )
    hook.chmod(0o755)

    if dashboard:
        assert open_diff(True) == (checkout, comparison)
    else:
        assert ensure_worktree(
            str(tmp_path), pr, git=helper, github_client=github, for_terminal=True
        ) == str(checkout)
    assert helper.remote_repo(checkout, "upstream") == ("owner/repo" if rewrite else "sibling/repo")
    if rewrite:
        assert (
            git(checkout, "remote", "get-url", "upstream")
            == "ssh://git@github.com/sibling/repo.git"
        )
    assert git(checkout, "rev-parse", "upstream/main") == git(main, "rev-parse", "main")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    assert open_diff(False) == (checkout, comparison)
    assert git(checkout, "rev-parse", comparison) == verified


def test_alternate_parent_diff_updates_and_prunes_comparison_with_configured_refspecs(
    tmp_path, monkeypatch, fork_comparison
):
    main, fork, git, github = fork_comparison
    helper = GitHelper()
    pr = make_pr()

    def open_diff(refresh):
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=refresh
        )

    checkout, cached_ref = open_diff(False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    git(
        checkout, "config", "--global", "remote.upstream.url", "https://github.com/sibling/repo.git"
    )
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "https://github.com/sibling/repo.git")
    git(checkout, "fetch", "upstream")
    sibling_tip = git(fork, "rev-parse", "main")
    git(main, "merge", "--no-edit", "issue-42")
    git(main, "branch", "excluded-base")
    git(
        checkout,
        "config",
        "--global",
        "--add",
        "remote.upstream.fetch",
        "^refs/heads/excluded-base",
    )

    assert open_diff(True) == (checkout, cached_ref)
    assert git(checkout, "rev-parse", cached_ref) == git(main, "rev-parse", "main")
    assert helper.get_changed_files(cached_ref, checkout) == []
    github.fetch_branchdiff_comparison.return_value = (
        "excluded-base",
        ("issue-42", "fork/repo"),
        None,
    )
    with pytest.raises(
        RuntimeError, match=r"Branch Diff base owner/repo:excluded-base.*not available"
    ):
        open_diff(True)
    assert git(checkout, "remote", "get-url", "upstream") == str(fork)
    assert (
        git(checkout, "config", "--local", "--get", "remote.upstream.url")
        == "https://github.com/owner/repo.git"
    )
    assert git(checkout, "rev-parse", "upstream/main") == sibling_tip

    github.fetch_branchdiff_comparison.return_value = ("main", ("issue-42", "fork/repo"), None)
    git(main, "update-ref", "-d", "refs/heads/main")
    with pytest.raises(RuntimeError, match="Branch Diff base owner/repo:main.*not available"):
        open_diff(True)
    with pytest.raises(subprocess.CalledProcessError):
        git(checkout, "show-ref", "--verify", cached_ref)
    assert git(checkout, "rev-parse", "upstream/main") == sibling_tip


def test_fork_diff_prunes_deleted_base_after_a_rejected_cache_update(tmp_path, fork_comparison):
    main, _, git, github = fork_comparison
    git(main, "branch", "release", "main")
    github.fetch_branchdiff_comparison.return_value = ("release", ("issue-42", "fork/repo"), None)
    helper = GitHelper()

    def open_diff(refresh):
        return prepare_branch_diff(
            str(tmp_path),
            make_pr(),
            git=helper,
            github_client=github,
            refresh_existing_upstream=refresh,
        )

    checkout, comparison = open_diff(False)
    base = git(checkout, "rev-parse", comparison)
    git(main, "branch", "-D", "release")
    rejected = tmp_path / "rejected"
    hook = tmp_path / "fork_repo/.git/hooks/reference-transaction"
    hook.write_text(
        f'#!/bin/sh\nif [ "$1" = prepared ] && grep -Fq " {comparison}"; then\n'
        f'  touch "{rejected}"\n  exit 1\nfi\n'
    )
    hook.chmod(0o755)

    assert open_diff(True) == (checkout, comparison)
    assert rejected.exists()
    assert git(checkout, "rev-parse", comparison) == base
    assert not git(checkout, "branch", "-r", "--list", "upstream/release")
    hook.unlink()

    with pytest.raises(RuntimeError, match="Branch Diff base owner/repo:release.*not available"):
        open_diff(True)
    with pytest.raises(subprocess.CalledProcessError):
        git(checkout, "show-ref", "--verify", comparison)


def test_fork_comparison_accepts_unicode_whitespace_in_refs(tmp_path, fork_comparison):
    main, _, git, github = fork_comparison
    helper = GitHelper()
    branch = "release\u2028v1\u00a0notes"
    git(main, "branch", branch)
    github.fetch_branchdiff_comparison.return_value = (branch, ("issue-42", "fork/repo"), None)

    checkout, comparison = prepare_branch_diff(
        str(tmp_path), make_pr(), git=helper, github_client=github, refresh_existing_upstream=False
    )

    assert git(checkout, "rev-parse", comparison) == git(main, "rev-parse", branch)
    assert helper.get_changed_files(comparison, checkout) == ["proposal.txt"]


def test_failed_fork_base_setup_does_not_publish_checkout(tmp_path, monkeypatch, fork_comparison):
    _, _, git, github = fork_comparison
    clone = tmp_path / "fork_repo"
    path = tmp_path / "fork_repo_42"
    pr = make_pr()
    run = subprocess.run

    def fail_upstream_fetch(command, **kwargs):
        if command[:3] == _FETCH[:3] and "fetch" in command and command[-1] == "upstream":
            raise subprocess.CalledProcessError(128, command, stderr="fatal: access denied")
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_upstream_fetch)
    with pytest.raises(RuntimeError, match=r"Failed to fetch upstream in .*fork_repo: .*exit 128"):
        ensure_worktree(str(tmp_path), pr, github_client=github)

    assert existing_worktree_path(str(tmp_path), pr) is None
    assert not path.exists()
    assert f"worktree {path}" not in git(clone, "worktree", "list", "--porcelain").splitlines()
    assert not git(clone, "branch", "--list", "issue-42")


def test_independent_pr_checkout_progress_in_same_fork(tmp_path, fork_comparison, pause_git_hook):
    from concurrent.futures import ThreadPoolExecutor

    main, fork, git, github = fork_comparison
    git(main, "switch", "issue-43")
    (main / "source.py").write_text("Proposed changes for #43\n")
    git(main, "add", "source.py")
    git(main, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Change")
    git(main, "switch", "main")
    git(fork, "fetch", str(main), "+refs/heads/issue-43:refs/heads/issue-43")
    github.fetch_worktree_head.side_effect = lambda item: (f"issue-{item.number}", "fork/repo")
    clone = tmp_path / "fork_repo"
    github.clone_repository("fork/repo", clone)
    gate, wait_for_hook = pause_git_hook
    hook = clone / ".git/hooks/post-checkout"
    git(clone, "config", "core.hooksPath", str(hook.parent))
    hook.write_text(f'#!/bin/sh\n[ "${{PWD##*/}}" = fork_repo_42 ] || exit 0\nexec {gate}\n')
    hook.chmod(0o755)

    def open_pr(number):
        return Path(
            ensure_worktree(str(tmp_path), make_pr(number, "fork/repo"), github_client=github)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(open_pr, 42)
        with wait_for_hook("first PR checkout did not reach its hook", worker=first):
            second = pool.submit(open_pr, 43).result(3)
            assert git(second, "branch", "--show-current") == "issue-43"
            assert (second / "source.py").read_text() == "Proposed changes for #43\n"
            assert not first.done()
        assert git(first.result(5), "branch", "--show-current") == "issue-42"


def test_pr_inspection_resolves_head_once_for_a_new_checkout(tmp_path, fork_comparison):
    main, _, git, github = fork_comparison
    github.fetch_worktree_head.return_value = ("issue-42", "owner/repo")
    pr = make_pr(99)
    helper = GitHelper()

    checkout = Path(ensure_worktree(str(tmp_path), pr, git=helper, github_client=github))

    github.fetch_worktree_head.assert_called_once_with(pr)
    assert checkout == tmp_path / "owner_repo_99"
    assert git(checkout, "rev-parse", "HEAD") == git(main, "rev-parse", "issue-42")


@pytest.mark.parametrize("linked", [False, True])
def test_pr_inspection_refreshes_the_checkout_upstream(tmp_path, local_origin, linked):
    main, git, github = local_origin
    checkout = tmp_path / ("owner_repo_42" if linked else "owner_repo_99")
    git(main, "worktree", "add", str(checkout), "issue-42")
    git(checkout, "branch", "--set-upstream-to=main")
    git(
        main,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "Local update",
    )
    github.fetch_worktree_head.return_value = ("issue-43", "owner/repo")
    if not linked:
        github.fetch_worktree_head.side_effect = RuntimeError("GitHub unavailable")
    pr = make_linked_pr(99, 42) if linked else make_pr(99)
    helper = GitHelper()

    assert (
        existing_terminal_worktree(str(tmp_path), pr, git=helper, github_client=github) == checkout
    )
    assert git(checkout, "rev-parse", "HEAD") != git(main, "rev-parse", "main")
    assert ensure_worktree(str(tmp_path), pr, git=helper, github_client=github) == str(checkout)
    assert git(checkout, "rev-parse", "HEAD") == git(main, "rev-parse", "main")
    github.fetch_worktree_head.assert_not_called()


@pytest.mark.parametrize("action", ["branch-diff", "item-prep"])
def test_pr_reuses_second_linked_issue_during_publication(
    tmp_path, local_origin, pause_git_hook, observe_checkout_wait, action
):
    from concurrent.futures import ThreadPoolExecutor

    main, git, github = local_origin
    (main / "working.txt").write_text("committed content\n")
    git(main, "add", "working.txt")
    git(main, "commit", "-m", "Add working file")
    git(main, "branch", "-f", "issue-43", "main")
    github.fetch_branchdiff_comparison.return_value = (
        "main",
        ("feature-branch", "owner/repo"),
        None,
    )
    pr = make_linked_pr(99, 42)
    pr.closing_issue_numbers = (42, 43)
    gate, wait_for_hook = pause_git_hook
    hook = main / ".git/hooks/post-checkout"
    git(main, "config", "core.hooksPath", str(hook.parent))
    hook.write_text(
        '#!/bin/sh\n[ "${PWD##*/}" = owner_repo_43 ] || exit 0\n'
        "printf 'local edit\\n' > working.txt\n"
        "printf 'issue-43 checkout\\n' > checkout-marker\n"
        f"exec {gate}\n"
    )
    hook.chmod(0o755)
    workdir = str(tmp_path)
    helper = GitHelper()
    checkout = tmp_path / "owner_repo_43"

    def open_pr():
        if action == "branch-diff":
            path, base = prepare_branch_diff(
                workdir, pr, git=helper, github_client=github, refresh_existing_upstream=True
            )
            assert base == "origin/main"
            return path
        return prepare_worktree(workdir, pr, git=helper, github_client=github).path

    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(prepare_worktree, workdir, make_issue(43), github_client=github)
        with wait_for_hook("linked issue did not reach its hook", worker=creator):
            assert (checkout / "working.txt").read_text() == "local edit\n"
            assert existing_worktree_path(workdir, pr, git=helper) is None
            with ExitStack() as pinned:
                assert existing_worktree_path(workdir, pr, pinned=pinned, git=helper) is None
            waiter = pool.submit(open_pr)
            waiter.add_done_callback(lambda _: observe_checkout_wait.set())
            assert observe_checkout_wait.wait(5), "PR preparation neither joined nor finished"
            assert not waiter.done(), f"PR preparation returned early: {waiter.result()}"
        assert creator.result(5).path == waiter.result(5) == checkout

    assert open_pr() == checkout
    assert git(checkout, "branch", "--show-current") == "issue-43"
    assert (checkout / "working.txt").read_text() == "local edit\n"
    assert (checkout / "checkout-marker").read_text() == "issue-43 checkout\n"
    assert not (tmp_path / "owner_repo_42").exists()
    assert git(main, "worktree", "list", "--porcelain").count("worktree ") == 2


@pytest.mark.parametrize(
    "action",
    [
        "inspection",
        "branch-diff",
        "branch-diff-ready-head",
        "exact",
        "exact-ready-head",
        "exact-reserved-ready-head",
    ],
)
def test_pr_action_joins_linked_issue_creation(
    tmp_path, monkeypatch, local_origin, action, observe_checkout_wait
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    main, git, github = local_origin
    stale = git(main, "rev-parse", "main")
    (main / "working.txt").write_text("linked issue work\n")
    git(main, "add", "working.txt")
    git(main, "commit", "-m", "Prepare linked issue upstream")
    initial = git(main, "rev-parse", "HEAD")
    git(main, "branch", "--set-upstream-to=main", "issue-42")
    git(main, "switch", "-c", "release/2026", stale)
    (main / "release.txt").write_text("selected PR base\n")
    git(main, "add", "release.txt")
    git(main, "commit", "-m", "Advance selected PR base")
    base_commit = git(main, "rev-parse", "HEAD")
    git(main, "switch", "main")
    comparison = "origin/release/2026"
    git(main, "update-ref", f"refs/remotes/{comparison}", stale)
    helper = GitHelper()
    github.fetch_worktree_head.return_value = ("issue-43", "owner/repo")
    github.fetch_branchdiff_comparison.return_value = (
        "release/2026",
        ("issue-43", "owner/repo"),
        None,
    )
    paused, release = Event(), Event()
    pull = helper.pull_ff_only
    branch_exists = helper.local_branch_exists

    def pause_after_pull(path, **kwargs):
        pull(path, **kwargs)
        if path.name == "owner_repo_42":
            paused.set()
            assert release.wait(5)

    def pause_before_population(path, branch):
        if branch == "issue-42":
            paused.set()
            assert release.wait(5)
        return branch_exists(path, branch)

    reserved_only = action == "exact-reserved-ready-head"
    if reserved_only:
        monkeypatch.setattr(helper, "local_branch_exists", pause_before_population)
    else:
        monkeypatch.setattr(helper, "pull_ff_only", pause_after_pull)
    workdir = str(tmp_path)
    pr = make_linked_pr(99, 42)
    ready_exact = action.startswith("exact") and action.endswith("ready-head")
    if action.endswith("ready-head"):
        ready = 99 if ready_exact else 43
        git(main, "worktree", "add", str(tmp_path / f"owner_repo_{ready}"), "issue-43")

    def select_exact_resume():
        return select_pull_request_checkout(
            workdir, make_issue(), pr, ("issue-43", "owner/repo"), explicit=False, git=helper
        )

    def open_pr():
        if ready_exact:
            return select_exact_resume().prepare(github_client=github)
        if action.startswith("branch-diff"):
            return prepare_branch_diff(
                workdir, pr, git=helper, github_client=github, refresh_existing_upstream=True
            )
        return ensure_worktree(
            workdir,
            pr,
            git=helper,
            github_client=github,
            expected_head=("issue-43", "owner/repo") if action == "exact" else None,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(
            ensure_worktree, workdir, make_issue(), git=helper, github_client=github
        )
        try:
            assert paused.wait(5)
            if ready_exact:
                head_sha = git(main, "rev-parse", "issue-43")
                with select_exact_resume().protect_merge(head_sha) as status:
                    assert status == "defer"
            waiter = pool.submit(open_pr)
            assert observe_checkout_wait.wait(3), "PR action did not join the issue creator"
            assert not waiter.done()
            if not reserved_only and not action.startswith("branch-diff"):
                git(main, "commit", "--allow-empty", "-m", "Advance configured upstream")
        finally:
            release.set()
        checkout = tmp_path / "owner_repo_42"
        assert creator.result(5) == str(checkout)
        if action.startswith("exact"):
            with pytest.raises(
                RuntimeError, match=r"Cannot verify worktree .*owner_repo_42.*issue-43"
            ):
                waiter.result(5)
        elif action.startswith("branch-diff"):
            assert waiter.result(5) == (checkout, comparison)
            assert git(checkout, "rev-parse", comparison) == base_commit
        else:
            assert waiter.result(5) == str(checkout)

    assert git(checkout, "rev-parse", "HEAD") == initial
    assert (checkout / "working.txt").read_text() == "linked issue work\n"
    assert git(checkout, "rev-parse", "--abbrev-ref", "@{upstream}") == "main"
    assert git(checkout, "branch", "--show-current") == "issue-42"
    if action.startswith("exact"):
        with pytest.raises(RuntimeError, match=r"Cannot verify worktree .*owner_repo_42.*issue-43"):
            open_pr()
    elif action.startswith("branch-diff"):
        git(checkout, "update-ref", f"refs/remotes/{comparison}", stale)
        assert open_pr() == (checkout, comparison)
        assert git(checkout, "rev-parse", comparison) == base_commit
        assert git(checkout, "rev-parse", "HEAD") == initial
        assert (checkout / "working.txt").read_text() == "linked issue work\n"
    else:
        assert open_pr() == str(checkout)


@pytest.mark.parametrize("dashboard", [False, True], ids=["cli", "dashboard"])
def test_fork_branch_diff_does_not_reuse_a_linked_base_checkout(
    tmp_path, fork_comparison, dashboard
):
    main, fork, git, github = fork_comparison
    base = tmp_path / "owner_repo_42"
    git(main, "worktree", "add", str(base), "issue-42")
    pr = make_linked_pr(99, 42)
    helper = GitHelper()

    # Offline item discovery can prove the linked checkout without selecting PR working files.
    assert existing_worktree_path(str(tmp_path), pr, git=helper) == base
    assert github.mock_calls == []

    checkout, comparison = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=dashboard
    )
    assert checkout != base
    initial_head = git(fork, "rev-parse", "issue-42")
    assert git(checkout, "rev-parse", "HEAD") == initial_head
    initial_base = git(main, "rev-parse", "main")
    assert git(checkout, "rev-parse", comparison) == initial_base
    assert helper.branch_tracks_repository(checkout, "issue-42", "fork/repo")
    github.fetch_branchdiff_comparison.assert_called_once_with(pr)
    github.fetch_worktree_head.assert_not_called()
    github.fetch_linked_issues_for_pull_request.assert_not_called()
    github.create_issue_branch.assert_not_called()
    assert (
        existing_terminal_worktree(str(tmp_path), pr, git=helper, github_client=github) == checkout
    )

    # Make the next PR find the existing checkout by branch instead of item number.
    git(main, "switch", "issue-43")
    git(main, "merge", "--ff-only", "issue-42")
    (main / "fork-update.txt").write_text("updated fork proposal\n")
    git(main, "add", "fork-update.txt")
    git(main, "commit", "-m", "Advance fork")
    git(fork, "fetch", str(main), "+refs/heads/issue-43:refs/heads/issue-42")
    git(main, "switch", "main")
    git(main, "commit", "--allow-empty", "-m", "Advance parent")
    (checkout / "proposal.txt").write_text("local proposal edit\n")

    assert prepare_branch_diff(
        str(tmp_path),
        make_pr(100),
        git=helper,
        github_client=github,
        refresh_existing_upstream=dashboard,
    ) == (checkout, comparison)
    expected_base = git(main, "rev-parse", "main") if dashboard else initial_base
    assert git(checkout, "rev-parse", comparison) == expected_base
    expected_head = git(fork, "rev-parse", "issue-42") if dashboard else initial_head
    assert git(checkout, "rev-parse", "HEAD") == expected_head
    assert (checkout / "proposal.txt").read_text() == "local proposal edit\n"
    if dashboard:
        assert (checkout / "fork-update.txt").read_text() == "updated fork proposal\n"
    else:
        assert not (checkout / "fork-update.txt").exists()


@pytest.mark.parametrize("dashboard", [False, True], ids=["cli", "dashboard"])
@pytest.mark.parametrize("tracked", [False, True], ids=["untracked", "tracked"])
def test_fork_branch_diff_reopens_local_draft(tmp_path, fork_comparison, dashboard, tracked):
    main, fork, git, github = fork_comparison
    pr = make_pr(99)
    helper = GitHelper()

    def open_diff():
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=dashboard
        )

    checkout, comparison = open_diff()
    git(checkout, "switch", "-c", "local-draft")
    (checkout / "proposal.txt").write_text("local draft edit\n")
    if tracked:
        git(checkout, "push", "-u", "origin", "local-draft")
        assert git(fork, "rev-parse", "local-draft") == git(checkout, "rev-parse", "HEAD")
    git(main, "commit", "--allow-empty", "-m", "Advance parent after switching branches")

    assert open_diff() == (checkout, comparison)
    expected_base = "main" if dashboard else "main^"
    assert git(checkout, "rev-parse", comparison) == git(main, "rev-parse", expected_base)
    assert "+local draft edit" in git(checkout, "diff", comparison, "--", "proposal.txt")
    assert git(checkout, "branch", "--show-current") == "local-draft"
    assert helper.get_tracking_branch(checkout) == (("origin", "local-draft") if tracked else None)


@pytest.mark.parametrize("detached", [False, True], ids=["draft-branch", "detached"])
@pytest.mark.parametrize(
    "global_upstream",
    [None, "git@github.com:sibling/repo.git", "ssh://git@ssh.github.com:443/sibling/repo.git"],
    ids=["local-upstream", "global-upstream", "global-upstream-443"],
)
def test_sibling_fork_diff_reopens_a_reused_checkout_after_switching_to_a_draft(
    tmp_path, monkeypatch, fork_comparison, global_upstream, detached
):
    _, fork, git, github = fork_comparison
    sibling = tmp_path / "sibling.git"
    git(tmp_path, "clone", "--bare", str(fork), str(sibling))
    sibling_url = global_upstream or "https://github.com/sibling/repo.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{sibling}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", sibling_url)
    helper = GitHelper()
    checkout = Path(
        ensure_worktree(
            str(tmp_path), make_issue(repo="fork/repo"), git=helper, github_client=github
        )
    )
    if global_upstream:
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
        git(checkout, "config", "--global", "remote.upstream.url", sibling_url)
        git(
            checkout,
            "config",
            "--global",
            "remote.upstream.fetch",
            "+refs/heads/*:refs/remotes/upstream/*",
        )
    else:
        git(checkout, "remote", "add", "-f", "upstream", "https://github.com/owner/repo.git")
    pr = make_pr(42, "sibling/repo")

    def open_diff():
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
        )

    path, comparison = open_diff()
    assert path == checkout
    assert git(path, "rev-parse", comparison) == git(sibling, "rev-parse", "main")
    git(checkout, "switch", *(("--detach", "HEAD") if detached else ("-c", "local-draft")))
    (checkout / "proposal.txt").write_text("local draft edit\n")

    assert open_diff() == (checkout, comparison)
    assert (
        existing_terminal_worktree(str(tmp_path), pr, git=helper, github_client=github) == checkout
    )
    with ExitStack() as pinned:
        path, fd = existing_worktree_path(
            str(tmp_path), pr, pinned=pinned, git=helper, include_diff_marker=True
        )
        assert path == checkout and os.path.samestat(os.fstat(fd), checkout.stat())
    assert "+local draft edit" in git(checkout, "diff", comparison, "--", "proposal.txt")
    assert git(checkout, "branch", "--show-current") == ("" if detached else "local-draft")
    assert helper.remote_url(checkout, "upstream") == (
        None if global_upstream else "https://github.com/owner/repo.git"
    )
    if global_upstream:
        assert git(checkout, "config", "--get", "remote.upstream.url") == sibling_url
    assert ensure_worktree(
        str(tmp_path), pr, git=helper, github_client=github, for_terminal=True
    ) == str(checkout)
    assert (
        prepare_worktree(str(tmp_path), pr, git=helper, github_client=github, for_editor=True).path
        == checkout
    )

    unavailable = RuntimeError("GitHub head lookup unavailable")
    github.fetch_worktree_head.side_effect = unavailable
    assert (
        existing_terminal_worktree(str(tmp_path), pr, git=helper, github_client=github) == checkout
    )
    assert ensure_worktree(
        str(tmp_path), pr, git=helper, github_client=github, for_terminal=True
    ) == str(checkout)
    with pytest.raises(RuntimeError) as error:
        existing_terminal_worktree(str(tmp_path), make_pr(99), git=helper, github_client=github)
    assert error.value is unavailable
    with pytest.raises(RuntimeError) as error:
        ensure_worktree(
            str(tmp_path), make_pr(99), git=helper, github_client=github, for_terminal=True
        )
    assert error.value is unavailable


def test_fork_branch_diff_skips_ambiguous_linked_issue_checkouts(tmp_path, fork_comparison):
    main, fork, git, github = fork_comparison
    git(fork, "branch", "feature", "issue-42")
    github.fetch_branchdiff_comparison.return_value = ("main", ("feature", "fork/repo"), None)
    pr = make_linked_pr(99, 43)
    helper = GitHelper()
    checkout, comparison = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    assert checkout == tmp_path / "fork_repo_43"

    git(main, "worktree", "add", str(tmp_path / "owner_repo_42"), "issue-42")
    fork_issue = ensure_worktree(
        str(tmp_path), make_issue(42, "fork/repo"), git=helper, github_client=github
    )
    git(checkout, "switch", "-c", "local-draft")
    git(fork_issue, "switch", "feature")
    pr.closing_issue_numbers = (42, 43)
    (checkout / "proposal.txt").write_text("selected PR edit\n")

    path, base = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    assert (path, base) == (checkout, comparison)
    assert "+selected PR edit" in git(path, "diff", base, "--", "proposal.txt")


def test_new_dashboard_fork_diff_refreshes_warm_base_with_shorthand_mapping(
    tmp_path, fork_comparison
):
    main, fork, git, github = fork_comparison
    helper = GitHelper()
    clone = tmp_path / "fork_repo"
    github.clone_repository("fork/repo", clone)
    git(clone, "config", "remote.upstream.url", "https://github.com/owner/repo.git")
    git(clone, "config", "remote.upstream.fetch", "+refs/heads/main:remotes/upstream/main")

    checkout, base = prepare_branch_diff(
        str(tmp_path), make_pr(), git=helper, github_client=github, refresh_existing_upstream=True
    )
    assert helper.get_changed_files(base, checkout) == ["proposal.txt"]

    git(main, "merge", "--no-edit", "issue-42")
    git(fork, "update-ref", "refs/heads/issue-43", "issue-42")
    github.fetch_branchdiff_comparison.return_value = ("main", ("issue-43", "fork/repo"), None)
    new_checkout, new_base = prepare_branch_diff(
        str(tmp_path), make_pr(43), git=helper, github_client=github, refresh_existing_upstream=True
    )
    assert new_checkout == tmp_path / "fork_repo_43"
    assert git(new_checkout, "rev-parse", new_base) == git(main, "rev-parse", "main")
    assert helper.get_changed_files(new_base, new_checkout) == []


@pytest.mark.parametrize(
    "policy",
    [
        "terminal-then-cli",
        "terminal-tracks-upstream",
        "new-dashboard-checkout",
        "excluded-base",
        "narrow-base",
        "shorthand-base",
        "shorthand-pattern",
    ],
)
def test_fork_diff_uses_configured_parent_fetch(tmp_path, monkeypatch, fork_comparison, policy):
    main, fork, git, github = fork_comparison
    helper = GitHelper()
    pr = make_pr()
    if policy in {"narrow-base", "shorthand-base", "shorthand-pattern"}:
        clone = tmp_path / "fork_repo"
        github.clone_repository("fork/repo", clone)
        if policy == "shorthand-base":
            monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
            git(
                clone,
                "config",
                "--global",
                "remote.upstream.fetch",
                "+refs/heads/main:remotes/upstream/main",
            )
            git(clone, "config", "remote.upstream.url", "https://github.com/owner/repo.git")
        else:
            git(
                clone,
                "remote",
                "add",
                "-t",
                "main",
                "upstream",
                "https://github.com/owner/repo.git",
            )
        if policy == "shorthand-pattern":
            git(
                clone,
                "config",
                "--add",
                "remote.upstream.fetch",
                "+refs/heads/issue-*:remotes/upstream/issue-*",
            )
        checkout, base = prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
        )
        assert git(checkout, "rev-parse", base) == git(main, "rev-parse", "main")
        github.fetch_branchdiff_comparison.return_value = (
            "issue-43",
            ("issue-42", "fork/repo"),
            None,
        )
        with pytest.raises(
            RuntimeError, match=r"Branch Diff base owner/repo:issue-43.*not available"
        ):
            prepare_branch_diff(
                str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=True
            )
        return

    excluded = policy == "excluded-base"

    def terminal_checkout():
        return Path(
            ensure_worktree(str(tmp_path), pr, git=helper, github_client=github, for_terminal=True)
        )

    def open_diff(*, dashboard):
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=dashboard
        )

    run = MagicMock(wraps=subprocess.run)
    monkeypatch.setattr(git_module.subprocess, "run", run)
    checkout = terminal_checkout()
    initial_base = git(main, "rev-parse", "main")
    assert git(checkout, "rev-parse", "upstream/main") == initial_base
    git(main, "commit", "--allow-empty", "-m", "Advance parent before the first comparison")
    github.fetch_branchdiff_comparison.return_value = (
        "main",
        ("issue-42", "fork/repo"),
        (git(main, "rev-parse", "main"), git(main, "rev-parse", "main~2")),
    )
    with monkeypatch.context() as patch:
        patch.setenv("GIT_ALLOW_PROTOCOL", "")
        path, base = open_diff(dashboard=False)
    assert path == checkout
    assert git(checkout, "rev-parse", base) == initial_base
    assert helper.get_changed_files(base, checkout) == ["proposal.txt"]

    if policy == "terminal-tracks-upstream":
        git(checkout, "branch", "--set-upstream-to=upstream/issue-42")
    git(main, "merge", "--no-edit", "issue-42")
    new_base = git(main, "rev-parse", "main")
    if excluded:
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
        git(main, "config", "--global", "remote.upstream.fetch", "^refs/heads/main")
        assert open_diff(dashboard=True) == (checkout, base)
        assert git(checkout, "rev-parse", base) == initial_base
        assert helper.get_changed_files(base, checkout) == ["proposal.txt"]
        return

    if policy == "new-dashboard-checkout":
        git(fork, "update-ref", "refs/heads/issue-43", "issue-42")
        github.fetch_branchdiff_comparison.return_value = ("main", ("issue-43", "fork/repo"), None)
        pr = make_pr(43)

    if policy == "new-dashboard-checkout":
        checkout, comparison = open_diff(dashboard=True)
        assert checkout == tmp_path / "fork_repo_43"
        assert comparison == base
    else:
        assert terminal_checkout() == checkout
        git(main, "commit", "--allow-empty", "-m", "Advance parent after the terminal fetch")
        github.fetch_branchdiff_comparison.return_value = (
            "main",
            ("issue-42", "fork/repo"),
            (git(main, "rev-parse", "main"), initial_base),
        )
        main.rename(tmp_path / "offline-parent")
        assert open_diff(dashboard=False) == (checkout, base)
    fetches = [cmd for call in run.call_args_list if "fetch" in (cmd := call.args[0])]
    parent_fetches = [
        cmd for cmd in fetches if "upstream" in cmd or "https://github.com/owner/repo.git" in cmd
    ]
    tracking_fetches = [cmd for cmd in parent_fetches if "--refmap=" not in cmd]
    assert [cmd[-1] for cmd in tracking_fetches] == ["upstream"] * (
        3 if policy == "terminal-tracks-upstream" else 2
    )
    assert len(parent_fetches) == len(tracking_fetches) + (policy == "new-dashboard-checkout")
    assert git(checkout, "rev-parse", "upstream/main") == new_base
    assert git(checkout, "rev-parse", base) == new_base
    assert helper.get_changed_files(base, checkout) == []


def test_warm_fork_diff_uses_intermediate_base_with_multiple_tracked_branches(
    tmp_path, monkeypatch, fork_comparison
):
    main, _, git, github = fork_comparison
    helper = GitHelper()
    pr = make_pr()
    clone = tmp_path / "fork_repo"
    github.clone_repository("fork/repo", clone)
    git(clone, "remote", "add", "upstream", "https://github.com/owner/repo.git")
    historical_base = git(main, "rev-parse", "main")
    git(main, "branch", "release", "main^")
    git(main, "branch", "maintenance", "main^")
    maintenance_tip = git(main, "rev-parse", "maintenance")

    def open_diff():
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
        )

    checkout, comparison = open_diff()
    assert helper.get_changed_files(comparison, checkout) == ["proposal.txt"]
    github.fetch_branchdiff_comparison.return_value = (
        "maintenance",
        ("issue-42", "fork/repo"),
        None,
    )
    maintenance_checkout, maintenance_base = open_diff()
    assert maintenance_checkout == checkout
    assert git(maintenance_checkout, "rev-parse", maintenance_base) == maintenance_tip
    github.fetch_branchdiff_comparison.return_value = ("release", ("issue-42", "fork/repo"), None)
    release_checkout, release_base = open_diff()
    assert release_checkout == checkout
    assert git(release_checkout, "rev-parse", release_base) == git(main, "rev-parse", "release")

    git(clone, "remote", "set-branches", "upstream", "main", "release")
    # A missing ref outside the narrow mapping is not proof the parent branch was deleted.
    git(clone, "update-ref", "-d", "refs/remotes/upstream/maintenance")
    git(main, "branch", "-f", "release", historical_base)
    git(main, "merge", "--no-edit", "issue-42")
    fetched_base = git(main, "rev-parse", "main")
    with monkeypatch.context() as patch:
        run = MagicMock(wraps=subprocess.run)
        patch.setattr(git_module.subprocess, "run", run)
        assert ensure_worktree(
            str(tmp_path), pr, git=helper, github_client=github, for_terminal=True
        ) == str(checkout)
        git(main, "commit", "--allow-empty", "-m", "Advance parent after the terminal fetch")
        github.fetch_branchdiff_comparison.return_value = (
            "main",
            ("issue-42", "fork/repo"),
            (git(main, "rev-parse", "main"), historical_base),
        )
        main.rename(tmp_path / "offline-parent")
        path, base = open_diff()
        github.fetch_branchdiff_comparison.return_value = (
            "maintenance",
            ("issue-42", "fork/repo"),
            None,
        )
        maintenance_checkout, maintenance_base = open_diff()
        github.fetch_branchdiff_comparison.return_value = (
            "release",
            ("issue-42", "fork/repo"),
            None,
        )
        release_checkout, release_base = open_diff()
    parent_fetches = [
        cmd
        for call in run.call_args_list
        if "fetch" in (cmd := call.args[0])
        and ("upstream" in cmd or "https://github.com/owner/repo.git" in cmd)
    ]
    assert [cmd[-1] for cmd in parent_fetches] == ["upstream"]
    assert path == checkout
    assert git(path, "rev-parse", "upstream/main") == fetched_base
    assert git(path, "rev-parse", base) == fetched_base
    assert helper.get_changed_files(base, path) == []
    assert maintenance_checkout == checkout
    assert git(maintenance_checkout, "rev-parse", maintenance_base) == maintenance_tip
    assert release_checkout == checkout
    assert git(release_checkout, "rev-parse", release_base) == historical_base


def test_fork_terminal_prune_removes_a_warm_cli_comparison(tmp_path, fork_comparison):
    main, _, git, github = fork_comparison
    git(main, "branch", "release")
    github.fetch_branchdiff_comparison.return_value = ("release", ("issue-42", "fork/repo"), None)
    helper = GitHelper()
    pr = make_pr()

    def open_diff():
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
        )

    checkout, comparison = open_diff()
    assert git(checkout, "rev-parse", comparison) == git(main, "rev-parse", "release")
    assert git(checkout, "branch", "-r", "--list", "upstream/release")
    git(main, "branch", "-D", "release")

    assert ensure_worktree(
        str(tmp_path), pr, git=helper, github_client=github, for_terminal=True
    ) == str(checkout)
    assert not git(checkout, "branch", "-r", "--list", "upstream/release")
    with pytest.raises(RuntimeError, match="Branch Diff base owner/repo:release.*not available"):
        open_diff()


@pytest.mark.parametrize(
    "upstream_url",
    [
        "ssh://git@ssh.github.com:443/owner/repo.git",
        "ssh://git@ssh.github.com/owner/repo.git",
        "ssh://git@github.com:22/owner/repo.git",
        "https://github.com:443/owner/repo.git",
        "http://github.com/owner/repo.git",
        "github.com:owner/repo.git",
        "SSH.GitHub.COM.:owner/repo.git",
        "ssh://git@GitHub.COM./owner/repo.git",
    ],
    ids=[
        "alternate-port",
        "ssh-config-port",
        "explicit-ssh-port",
        "explicit-https-port",
        "http-rewrite",
        "scp-no-user",
        "scp-alternate-dns",
        "ssh-dns",
    ],
)
def test_dashboard_fork_diff_refreshes_through_configured_github_url(
    tmp_path, monkeypatch, fork_comparison, upstream_url
):
    main, _, git, github = fork_comparison
    helper = GitHelper()
    pr = make_pr()
    checkout, base = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    assert helper.get_changed_files(base, checkout) == ["proposal.txt"]
    git(main, "merge", "--no-edit", "issue-42")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    git(checkout, "config", "--global", "remote.upstream.url", upstream_url)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{tmp_path / 'offline-https'}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", f"url.{main}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", upstream_url)

    assert prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=True
    ) == (checkout, base)
    assert git(checkout, "rev-parse", base) == git(main, "rev-parse", "main")
    assert helper.get_changed_files(base, checkout) == []


def test_first_fork_checkout_is_published_with_non_utf8_parent_ref(tmp_path, fork_comparison):
    parent, fork, git, github = fork_comparison
    git(parent, "branch", b"topic-\xff")
    clone = github.clone_repository.side_effect

    def gh_clone(repo, path):
        clone(repo, path)
        git(path, "remote", "add", "-f", "upstream", "https://github.com/owner/repo.git")

    github.clone_repository.side_effect = gh_clone
    item = make_issue(repo="fork/repo")
    checkout = Path(ensure_worktree(str(tmp_path), item, github_client=github, for_terminal=True))

    assert git(checkout, "rev-parse", b"refs/remotes/upstream/topic-\xff") == git(
        parent, "rev-parse", "main"
    )
    assert git(checkout, "rev-parse", "HEAD") == git(fork, "rev-parse", "issue-42")
    assert existing_worktree_for_branch(str(tmp_path), item.repo, "issue-42") == checkout


@pytest.mark.parametrize(
    "extra_mapping",
    [
        None,
        "extra-origin",
        "extra-upstream",
        "redundant-upstream",
        "shorthand-upstream",
        "shorthand-origin",
        "unqualified-origin",
        "competing-origin",
    ],
)
def test_first_fork_cli_diff_uses_the_fresh_clones_parent_cache_offline(
    tmp_path, monkeypatch, fork_comparison, extra_mapping
):
    main, fork, git, github = fork_comparison
    competing = extra_mapping == "competing-origin"
    if extra_mapping:
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
        remote = extra_mapping.rsplit("-", 1)[-1]
        dest = {
            "redundant-upstream": "refs/remotes/upstream/main",
            "shorthand-upstream": "remotes/upstream/main",
            "shorthand-origin": "heads/mirror-main",
            "unqualified-origin": "mirror-main",
            "competing-origin": "refs/remotes/upstream/main",
        }.get(extra_mapping, "refs/custom/main")
        git(main, "config", "--global", f"remote.{remote}.fetch", f"+refs/heads/main:{dest}")
        if competing:
            git(main, "config", "--global", "remote.upstream.fetch", "^refs/heads/main")
    clone = github.clone_repository.side_effect

    def gh_clone(repo, path):
        clone(repo, path)
        git(path, "remote", "add", "-f", "upstream", "https://github.com/owner/repo.git")
        if competing:
            fork_tip = git(fork, "rev-parse", "main")
            assert git(path, "rev-parse", "upstream/main") == fork_tip
            assert fork_tip != git(main, "rev-parse", "main")

    github.clone_repository.side_effect = gh_clone
    helper = GitHelper()
    checkout = Path(
        ensure_worktree(
            str(tmp_path), make_issue(repo="fork/repo"), git=helper, github_client=github
        )
    )
    if extra_mapping in {"shorthand-origin", "unqualified-origin"}:
        assert git(checkout, "rev-parse", "refs/heads/mirror-main") == git(
            fork, "rev-parse", "main"
        )
    expected_base = git(main, "rev-parse", "main")
    main.rename(tmp_path / "offline-parent")

    def open_diff():
        return prepare_branch_diff(
            str(tmp_path),
            make_pr(),
            git=helper,
            github_client=github,
            refresh_existing_upstream=False,
        )

    if competing:
        assert git(checkout, "rev-parse", "upstream/main") == git(fork, "rev-parse", "main")
        with pytest.raises(RuntimeError, match="Cannot fetch Branch Diff base owner/repo:main"):
            open_diff()
    else:
        path, base = open_diff()
        assert path == checkout
        assert git(path, "rev-parse", base) == expected_base
        assert helper.get_changed_files(base, path) == ["proposal.txt"]


def test_warm_fork_cli_diff_uses_cached_comparison_when_parent_is_offline(
    tmp_path, fork_comparison
):
    main, fork, git, github = fork_comparison
    pr = make_pr()
    helper = GitHelper()
    checkout, comparison = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    original_head = git(checkout, "rev-parse", "HEAD")
    base = git(main, "rev-parse", "main")
    git(main, "switch", "issue-42")
    git(main, "commit", "--allow-empty", "-m", "Advance fork branch")
    git(fork, "fetch", str(main), "refs/heads/issue-42:refs/heads/issue-42")
    (checkout / "proposal.txt").write_text("local edits while offline\n")
    main.rename(tmp_path / "offline-parent")

    assert prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    ) == (checkout, comparison)
    assert git(checkout, "rev-parse", comparison) == base
    assert git(checkout, "rev-parse", "HEAD") == original_head
    assert (checkout / "proposal.txt").read_text() == "local edits while offline\n"

    assert prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=True
    ) == (checkout, comparison)
    assert git(checkout, "rev-parse", comparison) == base
    assert git(checkout, "rev-parse", "HEAD") == git(fork, "rev-parse", "issue-42")
    assert (checkout / "proposal.txt").read_text() == "local edits while offline\n"


@pytest.mark.parametrize("dashboard", [False, True], ids=["cli", "dashboard"])
@pytest.mark.parametrize("creator_is_pr", [True, False], ids=["fork-pr", "fork-issue"])
def test_fork_diff_uses_the_same_comparison_policy_after_joining_creation(
    tmp_path, monkeypatch, fork_comparison, creator_is_pr, dashboard
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    main, fork, git, github = fork_comparison
    clone = tmp_path / "fork_repo"
    github.clone_repository("fork/repo", clone)
    git(clone, "remote", "add", "upstream", "https://github.com/owner/repo.git")
    stale = git(fork, "rev-parse", "main")
    git(clone, "update-ref", "refs/remotes/upstream/main", stale)
    head = git(fork, "rev-parse", "issue-42")
    initial_parent = git(main, "rev-parse", "main")
    assert len({stale, initial_parent, head}) == 3
    helper = GitHelper()
    unpublished_path = worktree_module._unpublished_path
    preparing, release = Event(), Event()
    waiting = _observe_checkout_wait(monkeypatch)
    pr = make_pr()
    item = pr if creator_is_pr else make_issue(repo="fork/repo")

    @contextmanager
    def pause_publication(path, key):
        with unpublished_path(path, key):
            yield
            preparing.set()
            assert release.wait(5)

    def open_diff():
        return prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=dashboard
        )

    monkeypatch.setattr(worktree_module, "_unpublished_path", pause_publication)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creator = pool.submit(
            ensure_worktree, str(tmp_path), item, git=helper, github_client=github
        )
        try:
            assert preparing.wait(5)
            diff = pool.submit(open_diff)
            assert waiting.wait(5)
            assert not diff.done()
            git(main, "commit", "--allow-empty", "-m", "Advance parent during creation")
            base_commit = git(main, "rev-parse", "main")
        finally:
            release.set()
        checkout, comparison = diff.result(5)
        assert checkout == Path(creator.result(5))

    cached_base = initial_parent if creator_is_pr and not dashboard else base_commit
    assert git(checkout, "rev-parse", comparison) == cached_base
    if not dashboard:
        assert git(checkout, "rev-parse", "upstream/main") == (
            initial_parent if creator_is_pr else stale
        )
    assert git(checkout, "rev-parse", "HEAD") == head
    assert (checkout / "proposal.txt").read_text() == "fork proposal\n"

    git(main, "commit", "--allow-empty", "-m", "Advance parent after the first comparison")
    assert open_diff() == (checkout, comparison)
    assert git(checkout, "rev-parse", comparison) == (
        git(main, "rev-parse", "main") if dashboard else cached_base
    )
    assert git(checkout, "rev-parse", "HEAD") == head
    assert (checkout / "proposal.txt").read_text() == "fork proposal\n"


def test_fork_inspection_checkout_rolls_back_invalid_tracking(tmp_path, fork_comparison):
    _, _, git, github = fork_comparison
    configure = GitHelper._set_branch_upstream

    def wrong_upstream(self, main, path, branch, undo):
        configure(self, main, path, branch, undo)
        git(path, "branch", "--set-upstream-to=origin/main", branch)

    helper = GitHelper()
    pr = make_pr(99)
    path = tmp_path / "fork_repo_99"

    with (
        pytest.MonkeyPatch.context() as patch,
        pytest.raises(RuntimeError, match="Cannot verify worktree"),
    ):
        patch.setattr(GitHelper, "_set_branch_upstream", wrong_upstream)
        prepare_branch_diff(
            str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
        )
    assert not path.exists()

    checkout, _ = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    assert checkout == path
    assert git(checkout, "rev-parse", "--symbolic-full-name", "@{upstream}") == (
        "refs/remotes/origin/issue-42"
    )


def test_fork_branch_diff_shows_ordinary_checkout_edits_after_review(tmp_path, fork_comparison):
    _, fork, git, github = fork_comparison
    pr = make_linked_pr(99, 42)
    helper = GitHelper()
    review = prepare_review_checkout(str(tmp_path), pr, git=helper, github_client=github)
    head = git(fork, "rev-parse", "issue-42")
    with review.detached(head) as path:
        assert git(path, "rev-parse", "HEAD") == head
        assert git(path, "branch", "--show-current") == ""

    issue = make_issue(42, "fork/repo")
    issue_checkout = Path(ensure_worktree(str(tmp_path), issue, git=helper, github_client=github))
    helper.fetch_upstream(issue_checkout, pr.repo)
    git(issue_checkout, "branch", "-m", "local-proposal")
    (issue_checkout / "renderer.txt").write_text("local renderer edit\n")
    git(issue_checkout, "add", "renderer.txt")

    diff_checkout, base = prepare_branch_diff(
        str(tmp_path), pr, git=helper, github_client=github, refresh_existing_upstream=False
    )
    assert diff_checkout == issue_checkout
    assert "+local renderer edit" in git(diff_checkout, "diff", base, "--", "renderer.txt")


@pytest.mark.parametrize("issue_first", [False, True])
def test_fork_diff_and_issue_reuse_branch_without_changing_tracking(
    tmp_path, fork_comparison, issue_first
):
    main, fork, git, github = fork_comparison
    issue = make_issue(42, "fork/repo")

    if issue_first:
        issue_checkout = Path(ensure_worktree(str(tmp_path), issue, github_client=github))
        git(issue_checkout, "branch", "team-base")
        git(issue_checkout, "branch", "--set-upstream-to=team-base", "issue-42")
    pr = make_pr(99)
    git_helper = GitHelper()
    checkout, _ = prepare_branch_diff(
        str(tmp_path), pr, git=git_helper, github_client=github, refresh_existing_upstream=False
    )
    assert git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir") == str(
        tmp_path / "fork_repo" / ".git"
    )
    if not issue_first:
        issue_checkout = Path(ensure_worktree(str(tmp_path), issue, github_client=github))

    assert issue_checkout == checkout
    assert git(issue_checkout, "branch", "--show-current") == "issue-42"
    assert git(issue_checkout, "rev-parse", "--symbolic-full-name", "@{upstream}") == (
        "refs/heads/team-base" if issue_first else "refs/remotes/origin/issue-42"
    )
    assert git(checkout, "rev-parse", "HEAD") == git(fork, "rev-parse", "issue-42")
    assert git(checkout, "rev-parse", "--symbolic-full-name", "@{upstream}") == (
        "refs/heads/team-base" if issue_first else "refs/remotes/origin/issue-42"
    )

    initial = git(checkout, "rev-parse", "HEAD")
    updated = git(
        fork,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit-tree",
        "-p",
        initial,
        "-m",
        "update PR",
        f"{initial}^{{tree}}",
    )
    git(fork, "update-ref", "refs/heads/issue-42", updated)
    (checkout / "renderer.txt").write_text("local renderer edit\n")
    git(checkout, "add", "renderer.txt")
    pr.closing_issue_numbers = (42,)
    diff_checkout, base = prepare_branch_diff(
        str(tmp_path), pr, git=git_helper, github_client=github, refresh_existing_upstream=False
    )
    assert diff_checkout == checkout
    assert "+local renderer edit" in git(diff_checkout, "diff", base, "--", "renderer.txt")
    assert git(diff_checkout, "rev-parse", "HEAD") == initial
    diff_checkout, base = prepare_branch_diff(
        str(tmp_path), pr, git=git_helper, github_client=github, refresh_existing_upstream=True
    )
    assert diff_checkout == checkout
    assert git(checkout, "rev-parse", base) == git(main, "rev-parse", "main")
    assert git(checkout, "rev-parse", "HEAD") == (initial if issue_first else updated)


def test_same_repository_pr_in_fork_uses_ordinary_gh_clone(tmp_path, monkeypatch, checkout_clone):
    main, git = checkout_clone
    fork = tmp_path / "fork.git"
    git(tmp_path, "clone", "--bare", str(main), str(fork))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{fork}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/Fork/Repo.git")
    github = GitHubClient()
    monkeypatch.setattr(github, "fetch_worktree_head", lambda _: ("issue-42", "Fork/Repo"))
    run = subprocess.run
    clone = MagicMock()

    def run_with_gh_clone(command, **kwargs):
        if command[:3] != ["gh", "repo", "clone"]:
            return run(command, **kwargs)
        clone(command)
        _, _, _, repo, target = command
        return run(
            ["git", "clone", f"https://github.com/{repo}.git", target],
            **kwargs,
        )

    monkeypatch.setattr(subprocess, "run", run_with_gh_clone)
    pr = make_pr(99, "Fork/Repo")
    checkout = Path(ensure_worktree(str(tmp_path), pr, github_client=github))
    assert checkout.name == "Fork_Repo_99"
    assert existing_worktree_path(str(tmp_path), pr) == checkout
    assert ensure_worktree(str(tmp_path), pr, github_client=github) == str(checkout)
    clone.assert_called_once()
    assert git(checkout, "remote") == "origin"
    assert git(checkout, "config", "remote.origin.url") == "https://github.com/Fork/Repo.git"
    assert git(checkout, "rev-parse", "HEAD") == git(fork, "rev-parse", "issue-42")


def _observe_checkout_wait(monkeypatch):
    waiting = Event()

    class ObservedReservation(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout)

    monkeypatch.setattr("workdash.repo_worktree.Future", ObservedReservation)
    return waiting
