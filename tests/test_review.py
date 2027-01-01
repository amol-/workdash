import json
import logging
import os
import re
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock
from uuid import UUID

import pytest

import workdash.agent_execution as agent_execution
import workdash.control.client as client_module
import workdash.control.httpserver.app as app_module
import workdash.control.session as control
import workdash.github_client as github_client
from conftest import stub_review_git
from gh_work_state_fake import HEAD_SHA
from pane_launch_fake import install_pane_launch
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.httpserver.app import make_control_app
from workdash.models import WorkItem, WorkItemKind, WorkItemType
from workdash.repo_worktree import ensure_worktree, main_repo_path


def install_agent(monkeypatch, run):
    """Fake the pane agent boundary with ``run(item, prompt, command_tokens, cwd)``."""

    def run_in_pane(
        *, item, prompt, command_tokens, cwd, work_action, zellij_session, group, pane_callback=None
    ):
        return run(item=item, prompt=prompt, command_tokens=command_tokens, cwd=cwd)

    monkeypatch.setattr(agent_execution, "executor", MagicMock(run_in_pane=run_in_pane))


@pytest.fixture
def setup_review(monkeypatch, tmp_path):
    return _setup_review(monkeypatch, tmp_path)


@pytest.fixture
def review_without_git(monkeypatch, tmp_path):
    session = _review_session(monkeypatch, tmp_path, HEAD_SHA)
    stub_review_git(monkeypatch, session)
    return session, tmp_path


def _setup_review(monkeypatch, tmp_path, *, primary_address=("127.0.0.1", 18765)):
    base = main_repo_path(tmp_path, "owner/repo")
    subprocess.run(["git", "init", "-q", "-b", "main", str(base)], check=True)
    subprocess.run(
        ["git", "-C", str(base), "remote", "add", "origin", "https://github.com/owner/repo.git"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(base),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    head = subprocess.check_output(["git", "-C", str(base), "rev-parse", "HEAD"], text=True).strip()
    session = _review_session(monkeypatch, tmp_path, head, primary_address=primary_address)
    monkeypatch.setattr(
        session.git, "fetch_pull_request_head", lambda _, ref, *args, **kwargs: ("origin", ref)
    )
    monkeypatch.setattr(session.git, "fetch_review_base", lambda *_: head)
    return session, base


def _review_session(monkeypatch, tmp_path, head, *, primary_address=("127.0.0.1", 18765)):
    monkeypatch.setattr("workdash.review.time.sleep", lambda _: None)
    now = datetime.now(UTC)
    issue = WorkItem(
        WorkItemKind.TRACKED_ISSUE,
        WorkItemType.ISSUE,
        "owner/repo",
        1,
        "issue",
        now,
        now,
        "https://github.com/owner/repo/issues/1",
    )
    pr = WorkItem(
        WorkItemKind.TRACKED_PR,
        WorkItemType.PR,
        "owner/repo",
        2,
        "pr",
        now,
        now,
        "https://github.com/owner/repo/pull/2",
    )
    backend = MagicMock()
    backend.github_client.fetch_review_metadata.return_value = {
        "state": "OPEN",
        "headRefOid": head,
        "baseRefName": "main",
    }
    backend.resolve_analyze_command_tokens.return_value = ["agent", "-p"]
    session = control.WorkdashSession(
        config=WorkdashConfig(
            github_username="me",
            workdir=str(tmp_path),
            agents={"agent": AgentConfig(analyze="agent -p")},
        ),
        backend=backend,
        work_items=[issue, pr],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=primary_address,
    )
    backend.github_client.fetch_launch_context.return_value = {
        "state": "OPEN",
        "baseRefName": "main",
        "headRefOid": head,
        "author": {"login": "me"},
    }
    backend.github_client.linked_open_pull_request.return_value = ("owner/repo", 2)
    return session


def test_ordinary_review_uses_the_github_head_and_leaves_local_work_alone(
    setup_review, monkeypatch
):
    session, path = setup_review
    commit = [
        "git",
        "-C",
        str(path),
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-qm",
    ]
    subprocess.run([*commit, "base"], check=True)
    base = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run([*commit, "old head"], check=True)
    old_head = subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(["git", "-C", str(path), "checkout", "-q", "--detach", base], check=True)
    subprocess.run([*commit, "new head"], check=True)
    new_head = subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(["git", "-C", str(path), "checkout", "-q", "--detach", old_head], check=True)
    (path / "local.txt").write_text("local work")
    session.backend.github_client.fetch_review_metadata.return_value["headRefOid"] = new_head
    session.backend.github_client.fetch_launch_context.return_value["headRefOid"] = new_head
    reviewer = MagicMock(return_value={"status": "reviewed"})
    monkeypatch.setattr(control, "review_pull_request", reviewer)

    result = session.review(target="owner/repo#PR-2")
    assert result["head_sha"] == new_head
    reviewer.assert_called_once()
    assert reviewer.call_args.kwargs["cwd"] != str(path)
    assert (
        subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
        == old_head
    )
    assert (path / "local.txt").read_text() == "local work"


@pytest.mark.parametrize("stale", [False, True])
def test_review_checks_out_the_github_head_in_a_temporary_worktree(
    setup_review, monkeypatch, stale
):
    session, path = setup_review
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "first",
        ],
        check=True,
    )
    first = subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "second",
        ],
        check=True,
    )
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    if stale:
        subprocess.run(["git", "-C", str(path), "checkout", "-q", "--detach", first], check=True)
    session.backend.github_client.fetch_review_metadata.return_value["headRefOid"] = head
    session.backend.github_client.fetch_launch_context.return_value["headRefOid"] = head
    reviewer = MagicMock(return_value={"status": "reviewed"})
    monkeypatch.setattr(control, "review_pull_request", reviewer)

    result = session.review(target="owner/repo#PR-2", require_fresh=True)
    assert result["head_sha"] == head
    reviewer.assert_called_once()
    assert reviewer.call_args.kwargs["cwd"] != str(path)
    assert subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
    ).strip() == (first if stale else head)


@pytest.mark.parametrize("change", ["staged", "unstaged", "untracked", "artifact"])
def test_review_ignores_unpublished_work_in_the_development_worktree(
    setup_review, monkeypatch, change
):
    session, base = setup_review
    worktree = Path(session.config.workdir) / "worktrees" / "owner_repo_2"

    def git(*args, cwd=worktree):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).rstrip("\n")

    (base / "tracked.txt").write_text("original")
    git("add", "tracked.txt", cwd=base)
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "first",
        cwd=base,
    )
    head = git("rev-parse", "HEAD", cwd=base)
    git("update-ref", "refs/remotes/origin/feature", head, cwd=base)
    git(
        "worktree",
        "add",
        "-q",
        "--track",
        "-b",
        "feature",
        str(worktree),
        "origin/feature",
        cwd=base,
    )

    filename, content, status = {
        "staged": ("tracked.txt", "local work", "M  tracked.txt"),
        "unstaged": ("tracked.txt", "local work", " M tracked.txt"),
        "untracked": ("new.txt", "local work", "?? new.txt"),
        "artifact": (".workdash/artifact.txt", "review artifact", "?? .workdash/artifact.txt"),
    }[change]
    local_file = worktree / filename
    local_file.parent.mkdir(exist_ok=True)
    local_file.write_text(content)
    if change == "staged":
        git("add", filename)
    assert git("status", "--porcelain", "--untracked-files=all") == status

    session.backend.github_client.fetch_review_metadata.return_value["headRefOid"] = head
    session.backend.github_client.fetch_launch_context.return_value["headRefOid"] = head
    reviewer = MagicMock(return_value={"status": "reviewed"})
    monkeypatch.setattr(control, "review_pull_request", reviewer)

    result = session.review(target="owner/repo#PR-2")
    assert result["head_sha"] == head
    reviewer.assert_called_once()
    assert reviewer.call_args.kwargs["cwd"] != str(worktree)
    assert git("branch", "--show-current") == "feature"
    assert git("rev-parse", "HEAD") == head
    assert git("status", "--porcelain", "--untracked-files=all") == status
    assert git("show", ":tracked.txt") == ("local work" if change == "staged" else "original")
    assert local_file.read_text() == content


@pytest.mark.parametrize("add_fails", [False, True])
def test_review_serializes_detached_add_and_rollback_but_not_head_fetch_or_agent(
    review_without_git, monkeypatch, add_fails, checkout_setup_threads
):
    session, path = review_without_git
    issue = replace(session.work_items[0], repo="other/repo")
    git = MagicMock()
    git.find_worktree_for_branch.return_value = None
    git.local_branch_exists.return_value = True
    git.create_worktree.side_effect = lambda _main, worktree, *_: worktree.mkdir()
    other = path / "contender"
    expected = other / "worktrees" / "other_repo_1"
    start, waiting = checkout_setup_threads

    def prepare_unlocked_checkout(phase):
        workdir = path / phase
        # A separate worker lets review unwind if this phase still holds the setup lock.
        assert start(ensure_worktree, str(workdir), issue, git=git).result(timeout=5) == str(
            workdir / "worktrees" / "other_repo_1"
        )

    def fetch_head(_, ref, *args, **kwargs):
        prepare_unlocked_checkout("fetch")
        return "origin", ref

    def review(*_, **kwargs):
        prepare_unlocked_checkout("review")
        return {"status": "reviewed"}

    paused, resume = Event(), Event()
    failure = subprocess.CalledProcessError(1, "git worktree add", stderr="checkout hook failed")

    def pause_setup(*_):
        paused.set()
        assert resume.wait(5)

    def add_checkout(*_):
        if add_fails:
            raise failure
        pause_setup()

    monkeypatch.setattr(session.git, "fetch_pull_request_head", fetch_head)
    monkeypatch.setattr(session.git, "add_detached_worktree", add_checkout)
    monkeypatch.setattr(session.git, "rollback_disposable_worktrees", pause_setup)
    monkeypatch.setattr(session.git, "review_head_changed", lambda *_: False)
    monkeypatch.setattr(session.git, "get_head_sha", lambda _: HEAD_SHA)
    monkeypatch.setattr(
        session.git, "remove_worktree", lambda *_, **__: prepare_unlocked_checkout("cleanup")
    )
    monkeypatch.setattr(control, "review_pull_request", review)
    reviewing = start(session.review, target="owner/repo#PR-2")
    try:
        assert paused.wait(5)
        preparing = start(ensure_worktree, str(other), issue, git=git)
        assert waiting.wait(5)
        assert not expected.exists()
    finally:
        resume.set()

    assert preparing.result(timeout=5) == str(expected)
    if add_fails:
        with pytest.raises(subprocess.CalledProcessError) as error:
            reviewing.result(timeout=5)
        assert error.value is failure
    else:
        assert reviewing.result(timeout=5)["status"] == "reviewed"


@pytest.mark.parametrize(
    "hook_action",
    [
        "leave checkout",
        "move checkout",
        "relocate registration",
        "lock checkout",
        "old git",
        "old git relocated",
        "old git newline",
        "old git relocated newline",
    ],
)
def test_failed_post_checkout_hook_rolls_back_only_its_checkout(
    setup_review, tmp_path, monkeypatch, hook_action
):
    session, repo = setup_review
    git = ["git", "-C", str(repo), "worktree"]
    unrelated = repo.parent / "unrelated"
    subprocess.run(git + ["add", "--detach", str(unrelated)], check=True)
    # A repository-wide prune would remove this missing, unlocked registration.
    unrelated.rename(unrelated.with_name("unrelated-moved"))
    list_command = git + ["list", "--porcelain", "-z"]
    unrelated_record = next(
        record
        for record in subprocess.check_output(list_command).split(b"\0\0")
        if record.split(b"\0", 1)[0] == b"worktree " + os.fsencode(unrelated)
    )
    assert b"\0prunable " in unrelated_record
    hook = repo / ".git/hooks/post-checkout"
    command = {
        "leave checkout": ":",
        "old git": ":",
        "old git newline": ":",
        "old git relocated": 'git worktree move "$PWD" "$(dirname "$PWD")/moved-λ"',
        "old git relocated newline": 'git worktree move "$PWD" "$(dirname "$PWD")/moved\n\nworktree λ"',
        "move checkout": "cd .. && mv checkout moved-checkout",
        "relocate registration": 'git worktree move "$PWD" "$(dirname "$PWD")/moved-checkout"',
        "lock checkout": 'git worktree lock "$PWD"',
    }[hook_action]
    hook.write_text(
        "#!/bin/sh\n"
        "test -f .git || exit 98\n"
        "touch ../hook-artifact || exit 99\n"
        f"{command} || exit 100\n"
        'echo "checkout hook failed after writing its artifact" >&2\n'
        "exit 1\n"
    )
    hook.chmod(0o755)
    reviewer = MagicMock()
    monkeypatch.setattr(control, "review_pull_request", reviewer)

    if hook_action.endswith("newline"):
        import tempfile

        scratch = tmp_path / "legacy\n\nworktree scratch"
        scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    run = subprocess.run

    def run_git(args, **kwargs):
        assert args[:2] != ["git", "ls-remote"], "hook failure must not trigger a network lookup"
        if hook_action.startswith("old git") and args == [
            "git",
            "worktree",
            "list",
            "--porcelain",
            "-z",
        ]:
            return subprocess.CompletedProcess(args, 129, b"", b"error: unknown switch `z'")
        if hook_action.endswith("newline") and args[-3:] == ["worktree", "list", "--porcelain"]:
            # Old Git prints paths literally, including embedded line breaks.
            result = run([*args, "-z"], **kwargs)
            result.stdout = result.stdout.replace(b"\0", b"\n")
            return result
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_git)

    with pytest.raises(subprocess.CalledProcessError) as error:
        session.review(target="owner/repo#PR-2")

    assert error.value.cmd[:4] == ["git", "worktree", "add", "--detach"]
    assert "checkout hook failed after writing its artifact" in error.value.stderr
    checkout = Path(error.value.cmd[4])
    assert checkout.parent.name.startswith("workdash-review-")
    worktrees = subprocess.check_output(list_command).split(b"\0\0")
    prefix = b"worktree " + os.fsencode(checkout.parent) + b"/"
    owned = [
        os.fsdecode(record.split(b"\0", 1)[0].removeprefix(b"worktree "))
        for record in worktrees
        if record.startswith(prefix)
    ]
    try:
        assert not owned
        assert not checkout.parent.exists()
        assert unrelated_record in worktrees
    finally:
        for path in owned:
            subprocess.run(git + ["remove", "--force", "--force", path], check=True)
        if checkout.parent.exists():
            (checkout.parent / "hook-artifact").unlink()
            checkout.parent.rmdir()
    reviewer.assert_not_called()


@pytest.mark.parametrize("failure", ["raw path", "inaccessible checkout", "deep checkout"])
def test_failed_hook_cleans_up_its_temporary_parent(setup_review, tmp_path, monkeypatch, failure):
    import shutil
    import tempfile

    session, repo = setup_review
    scratch = tmp_path / (os.fsdecode(b"raw-\xff") if failure == "raw path" else "scratch")
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    hook = repo / ".git/hooks/post-checkout"
    setup = {
        "inaccessible checkout": "chmod 000 . || exit 99\n",
        "deep checkout": f"mkdir -p {'a/' * 1050} || exit 99\n",
    }.get(failure, "")
    hook.write_text(
        "#!/bin/sh\ntest -f .git || exit 98\ntouch ../leftover\n"
        f'{setup}echo "original hook error" >&2\nexit 9\n'
    )
    hook.chmod(0o755)
    git = ["git", "-C", str(repo), "worktree"]
    try:
        with pytest.raises(subprocess.CalledProcessError) as error:
            session.review(target="owner/repo#PR-2")
        assert error.value.returncode == 9
        assert "original hook error" in error.value.stderr
        assert not list(scratch.iterdir())
        registered = subprocess.check_output(git + ["list", "--porcelain", "-z"])
        assert os.fsencode(scratch) not in registered
    finally:
        registered = subprocess.check_output(git + ["list", "--porcelain", "-z"])
        for field in registered.split(b"\0"):
            if field.startswith(b"worktree " + os.fsencode(scratch) + b"/"):
                checkout = Path(os.fsdecode(field.removeprefix(b"worktree ")))
                if checkout.exists():
                    checkout.chmod(0o700)
                subprocess.run(git + ["remove", "--force", str(checkout)], check=True)
        shutil.rmtree(scratch)


def test_successful_checkout_hook_cannot_change_the_reviewed_head(setup_review, monkeypatch):
    session, repo = setup_review
    git = ["git", "-C", str(repo)]
    base = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
    subprocess.run(
        git
        + [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "PR head",
        ],
        check=True,
    )
    head = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
    github = session.backend.github_client
    github.fetch_review_metadata.return_value["headRefOid"] = head
    github.fetch_launch_context.return_value["headRefOid"] = head
    hook = repo / ".git/hooks/post-checkout"
    hook.write_text(
        "#!/bin/sh\n"
        "git reset --hard HEAD^ || exit 98\n"
        'printf "%s\\n%s\\n" "$PWD" "$(git rev-parse HEAD)" > "$(git rev-parse --git-common-dir)/review-checkout"\n'
    )
    hook.chmod(0o755)
    reviewer = MagicMock(return_value={"status": "reviewed"})
    monkeypatch.setattr(control, "review_pull_request", reviewer)

    with pytest.raises(RuntimeError, match="not detached at the pinned pull request head"):
        session.review(target="owner/repo#PR-2")

    checkout, changed_head = (repo / ".git/review-checkout").read_text().splitlines()
    assert changed_head == base
    assert not Path(checkout).parent.exists()
    assert (
        f"worktree {checkout}"
        not in subprocess.check_output(
            git + ["worktree", "list", "--porcelain"], text=True
        ).splitlines()
    )
    reviewer.assert_not_called()


@pytest.mark.parametrize(
    "change", ["parent_only", "untracked", "commit", "ignored", "review_error"]
)
def test_review_discards_its_temporary_checkout(setup_review, monkeypatch, change):
    session, path = setup_review
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    if change == "ignored":
        (path / ".git" / "info" / "exclude").write_text(".pytest_cache/\n")
    checkout = None

    def review(*args, cwd, **kwargs):
        nonlocal checkout
        checkout = Path(cwd)
        (checkout.parent / "notes.md").write_text("note")
        if change in ("untracked", "commit"):
            (checkout / "reviewer.txt").write_text("reviewer work")
        if change == "commit":
            subprocess.run(["git", "-C", cwd, "add", "reviewer.txt"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    cwd,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "-qm",
                    "reviewer work",
                ],
                check=True,
            )
        elif change == "ignored":
            cache = checkout / ".pytest_cache"
            cache.mkdir()
            (cache / "data").write_text("cache")
        if change == "review_error":
            raise RuntimeError("review failed")
        return {"status": "reviewed"}

    monkeypatch.setattr(control, "review_pull_request", review)
    if change == "review_error":
        with pytest.raises(RuntimeError, match="review failed"):
            session.review(target="owner/repo#PR-2")
    else:
        assert session.review(target="owner/repo#PR-2")["head_sha"] == head
    assert checkout is not None
    assert not checkout.parent.exists()
    worktrees = subprocess.check_output(
        ["git", "-C", str(path), "worktree", "list", "--porcelain"], text=True
    )
    assert f"worktree {checkout}" not in worktrees.splitlines()


@pytest.mark.parametrize("review_error", [False, True])
def test_review_checkout_removal_failure_is_logged_and_preserves_the_review_result(
    setup_review, monkeypatch, caplog, review_error
):
    session, path = setup_review
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    checkout = None

    def review(*args, cwd, **kwargs):
        nonlocal checkout
        checkout = Path(cwd)
        # A locked worktree needs `remove -f -f`, so the plain --force cleanup fails.
        subprocess.run(["git", "-C", str(path), "worktree", "lock", cwd], check=True)
        if review_error:
            raise RuntimeError("review failed")
        return {"status": "reviewed"}

    monkeypatch.setattr(control, "review_pull_request", review)
    caplog.set_level("WARNING", logger="workdash.repo_worktree")
    if review_error:
        with pytest.raises(RuntimeError, match="review failed"):
            session.review(target="owner/repo#PR-2")
    else:
        assert session.review(target="owner/repo#PR-2")["head_sha"] == head
    assert checkout is not None
    assert checkout.exists()
    assert str(checkout) in caplog.text
    subprocess.run(["git", "-C", str(path), "worktree", "unlock", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "worktree", "remove", "--force", str(checkout)], check=True
    )
    checkout.parent.rmdir()


def test_review_parent_cleanup_recursion_preserves_completed_report(
    setup_review, monkeypatch, caplog
):
    import tempfile

    session, repo = setup_review
    checkout = None
    content = "Review outcome: success\nReview complete.\n"

    def run(*, cwd, prompt, **kwargs):
        nonlocal checkout
        checkout = Path(cwd)
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(content)
        return ""

    cleanup = tempfile.TemporaryDirectory.cleanup

    def fail_parent_cleanup(directory):
        if checkout is None or Path(directory.name) != checkout.parent:
            return cleanup(directory)
        registered = subprocess.check_output(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"], text=True
        )
        assert f"worktree {checkout}" not in registered.splitlines()
        assert not checkout.exists()
        raise RecursionError("disposable parent cleanup exceeded recursion limit")

    install_agent(monkeypatch, run)
    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", fail_parent_cleanup)
    try:
        result = session.review(target="owner/repo#PR-2")
        assert result["status"] == "reviewed"
        assert result["content"] == content
        assert Path(result["document_path"]).read_text() == content
        assert any(
            record.levelno == logging.WARNING
            and record.name == "workdash.repo_worktree"
            and f"Could not clean up review checkout at {checkout}: RecursionError"
            in record.getMessage()
            for record in caplog.records
        )
    finally:
        if checkout is not None and checkout.parent.exists():
            checkout.parent.rmdir()


@pytest.mark.parametrize("targeted_todo", [False, True])
def test_issue_resolves_pr_and_retries_with_existing_threads(
    review_without_git, monkeypatch, targeted_todo
):
    session, tmp_path = review_without_git
    session.config = replace(session.config, todo_repository="me/todos")
    repo = "me/todos" if targeted_todo else "owner/repo"
    session._implement_rounds["owner/repo#ISSUE-WT1" if targeted_todo else "owner/repo#ISSUE-1"] = 3
    session.backend.github_client.fetch_launch_context.return_value["linkedIssues"] = [
        {
            "repository": repo,
            "number": 1,
            "title": "issue",
            "body": '```json\n{"target": "git@github.com:owner/repo.git"}\n```'
            if targeted_todo
            else "",
            "createdAt": "2026-02-01T00:00:00Z",
            "updatedAt": "2026-02-01T00:00:00Z",
            "url": f"https://github.com/{repo}/issues/1",
            "author": {"login": "me"},
            "comments": [],
        }
    ]
    prompts = []

    def run(*, item, prompt, command_tokens, cwd):
        assert item.number == 2 and command_tokens == ["agent", "-p"] and cwd != str(tmp_path)
        prompts.append(prompt)
        if len(prompts) == 2:
            Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
                "Review outcome: success\nOutcome: comment-only review\nInline comments: none"
            )
        return ""

    install_agent(monkeypatch, run)
    result = session.review(target="owner/repo#PR-2" if targeted_todo else "owner/repo#1")
    assert result["status"] == "reviewed" and "comments: none" in result["content"]
    assert "authenticated GitHub identity" in prompts[0]
    assert "gh api user" in prompts[0]
    assert "Check existing review threads" in prompts[1]
    assert "inline review comments" in prompts[0]
    assert "From review loop 3 onward, report only CRITICAL findings" in prompts[0]


def test_issue_finds_open_pr_after_first_page(review_without_git, monkeypatch):
    session, _ = review_without_git
    queries = []

    def graphql(command, **kwargs):
        query = command[-1].removeprefix("query=")
        queries.append(query)
        if len(queries) == 1:
            connection = {
                "nodes": [
                    {"number": n, "state": "CLOSED", "repository": {"nameWithOwner": "owner/repo"}}
                    for n in range(100)
                ],
                "pageInfo": {"hasNextPage": True, "endCursor": "next-page"},
            }
        else:
            assert 'after: "next-page"' in query
            connection = {
                "nodes": [
                    {"number": 2, "state": "OPEN", "repository": {"nameWithOwner": "owner/repo"}}
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        data = {"repository": {"issue": {"closedByPullRequestsReferences": connection}}}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"data": data}))

    def run(*, item, prompt, command_tokens, cwd):
        assert item.number == 2
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nOutcome: approved\nInline comments: none"
        )
        return ""

    monkeypatch.setattr(github_client, "_run_gh_command_with_retry", graphql)
    session.backend.github_client.linked_open_pull_request.side_effect = (
        github_client.GitHubClient().linked_open_pull_request
    )
    install_agent(monkeypatch, run)
    assert session.review(target="owner/repo#1")["item_id"] == "owner/repo#PR-2"
    assert len(queries) == 2


def test_review_runs_with_dirty_worktree_and_live_coding_pane(setup_review, monkeypatch):
    session, worktree = setup_review
    (worktree / "uncommitted.txt").write_text("local work")
    session.zellij_session = "workdash-main"
    panes = [{"id": 5, "title": f"code_{worktree.name}", "pane_cwd": str(worktree)}]
    assert control._agent_panes_in_worktree(panes, str(worktree)) == panes
    pane_lookup = MagicMock(return_value=panes)
    monkeypatch.setattr(session, "_live_panes", pane_lookup)
    claim = MagicMock()
    monkeypatch.setattr(session, "_claimed_launch", claim)

    def run(*, item, prompt, command_tokens, cwd):
        assert cwd != str(worktree)
        assert not (Path(cwd) / "uncommitted.txt").exists()
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nOutcome: approved\nInline comments: none"
        )
        return ""

    install_agent(monkeypatch, run)
    result = session.review(target="owner/repo#PR-2")
    assert result["status"] == "reviewed"
    assert result["content"] == "Review outcome: success\nOutcome: approved\nInline comments: none"
    assert (worktree / "uncommitted.txt").read_text() == "local work"
    pane_lookup.assert_not_called()
    claim.assert_not_called()


def test_issue_resolves_pr_not_on_dashboard(review_without_git, monkeypatch):
    session, _ = review_without_git
    issue, pr = session.work_items
    session.work_items = [issue]
    session.backend.github_client.fetch_item.return_value = pr

    def run(*, item, prompt, command_tokens, cwd):
        assert item is pr
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nOutcome: approved\nInline comments: none"
        )
        return ""

    install_agent(monkeypatch, run)
    result = session.review(target="owner/repo#1")
    assert result["item_id"] == "owner/repo#PR-2"
    assert result["content"] == "Review outcome: success\nOutcome: approved\nInline comments: none"
    session.backend.github_client.fetch_item.assert_called_once_with(
        "owner/repo", 2, github_username="me", todo_repository=session.config.todo_repository
    )
    assert session.work_items == [issue]


def test_missing_document_fails_after_retries(review_without_git, monkeypatch):
    session, tmp_path = review_without_git
    (tmp_path / ".workdash/reviews").mkdir(parents=True)
    (tmp_path / ".workdash/reviews/old.md").write_text("user notes")
    (tmp_path / ".workdash/reviews/review-0123456789abcdef0123456789abcdef.md").write_text(
        "old review"
    )
    (tmp_path / ".workdash/reviews/review-notes.md").write_text("user review notes")
    run = MagicMock(return_value="")
    install_agent(monkeypatch, run)
    with pytest.raises(RuntimeError, match="missing or empty"):
        session.review(target="owner/repo#PR-2")
    assert run.call_count == 10
    assert (
        tmp_path / ".workdash/reviews/review-0123456789abcdef0123456789abcdef.md"
    ).read_text() == "old review"
    assert (tmp_path / ".workdash/reviews/review-notes.md").read_text() == "user review notes"
    assert (tmp_path / ".workdash/reviews/old.md").read_text() == "user notes"


@pytest.mark.parametrize(
    "content",
    [
        "Review outcome: failure\nCould not post major finding",
        "Review outcome: failure\nReview outcome: success",
        "Review outcome: failure\nReview outcome: blocked by pending review",
        "Outcome: approved",
        " ",
    ],
)
def test_unconfirmed_review_fails(review_without_git, monkeypatch, content):
    session, _ = review_without_git
    attempts = []

    def run(*, item, prompt, command_tokens, cwd):
        attempts.append(prompt)
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(content)
        return ""

    install_agent(monkeypatch, run)
    with pytest.raises(RuntimeError, match="review outcome") as error:
        session.review(target="owner/repo#PR-2")
    assert "owner/repo#2" in str(error.value)
    assert content in str(error.value)
    assert len(attempts) == 10
    assert not list(Path(session.config.workdir).glob("data/*/*/reviews/*/*.md"))


def test_unverified_pending_review_fails_without_retry(review_without_git, monkeypatch):
    session, _ = review_without_git
    sleep = MagicMock()
    monkeypatch.setattr("workdash.review.time.sleep", sleep)

    def write_completion(*, item, prompt, command_tokens, cwd):
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: blocked by pending review\nThe draft is on a different commit."
        )
        return ""

    agent = MagicMock(side_effect=write_completion)
    install_agent(monkeypatch, agent)
    with pytest.raises(RuntimeError, match="resolve the pending review on GitHub") as error:
        session.review(target="owner/repo#PR-2")
    assert "owner/repo#2" in str(error.value)
    assert "The draft is on a different commit." in str(error.value)
    agent.assert_called_once()
    sleep.assert_not_called()
    assert not list(Path(session.config.workdir).glob("data/*/*/reviews/*/*.md"))


@pytest.mark.parametrize("final_error", [False, True])
def test_exhausted_review_reports_only_final_attempt(review_without_git, monkeypatch, final_error):
    session, _ = review_without_git
    attempts = 0

    def run(*, item, prompt, command_tokens, cwd):
        nonlocal attempts
        attempts += 1
        if attempts < 10:
            raise RuntimeError("earlier agent error")
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: failure\nfinal document"
        )
        if final_error:
            raise RuntimeError("final agent error")
        return "final agent output"

    install_agent(monkeypatch, run)
    with pytest.raises(RuntimeError) as error:
        session.review(target="owner/repo#PR-2")
    assert attempts == 10
    assert "final document" in str(error.value)
    assert "earlier agent error" not in str(error.value)
    if final_error:
        assert "final agent error" in str(error.value)
        assert str(error.value.__cause__) == "final agent error"
    else:
        assert "final agent output" in str(error.value)
        assert error.value.__cause__ is None


@pytest.mark.parametrize("eventually_succeeds", [False, True])
def test_empty_document_retries(review_without_git, monkeypatch, eventually_succeeds):
    session, _ = review_without_git
    attempts = []

    def run(*, item, prompt, command_tokens, cwd):
        attempts.append(prompt)
        content = (
            "Review outcome: success\nreviewed"
            if eventually_succeeds and len(attempts) == 2
            else ""
        )
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(content)
        return ""

    install_agent(monkeypatch, run)
    if eventually_succeeds:
        assert (
            session.review(target="owner/repo#PR-2")["content"]
            == "Review outcome: success\nreviewed"
        )
    else:
        with pytest.raises(RuntimeError, match="missing or empty"):
            session.review(target="owner/repo#PR-2")
    assert len(attempts) == (2 if eventually_succeeds else 10)
    assert "Check existing review threads" in attempts[1]


def test_agent_failure_retries_and_cleans_context(review_without_git, monkeypatch):
    session, _ = review_without_git
    context_files = []

    def run(*, item, prompt, command_tokens, cwd):
        context_files.append(Path(re.search(r"GitHub context file: (.+)", prompt).group(1)))
        assert context_files[0].is_file()
        raise RuntimeError("agent failed")

    install_agent(monkeypatch, run)
    with pytest.raises(RuntimeError, match="agent failed"):
        session.review(target="owner/repo#PR-2")
    assert len(context_files) == 10 and not context_files[0].exists()

    def succeed(*, item, prompt, command_tokens, cwd):
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nOutcome: approved\nInline comments: none"
        )
        return ""

    install_agent(monkeypatch, succeed)
    assert session.review(target="owner/repo#PR-2")["status"] == "reviewed"


def test_cli_routes_review_to_server(monkeypatch, capsys):
    import workdash.workdash as cli

    request = MagicMock(
        return_value={"status": "nothing_to_review", "item_id": "owner/repo#ISSUE-1"}
    )
    monkeypatch.setattr(cli.WorkdashControlClient, "request", request)
    assert cli.main(["review", "owner/repo#1", "--agent", "agent", "--host", "localhost"]) == 0
    request.assert_called_once_with("review", {"target": "owner/repo#1", "agent": "agent"})
    assert "No open pull request" in capsys.readouterr().out


def test_one_shot_command_gets_prompt_as_final_shell_argument(setup_review, monkeypatch):
    session, worktree = setup_review
    launches = install_pane_launch(monkeypatch)
    script = worktree / "agent with spaces"
    script.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, re, sys\n"
        "assert sys.argv[1] == '-p' and len(sys.argv) == 3\n"
        "prompt = sys.argv[-1]\n"
        "path = pathlib.Path(re.search(r'completion document at (\\S+)', prompt).group(1))\n"
        "path.write_text('Review outcome: success\\nran in ' + str(pathlib.Path.cwd()))\n"
    )
    script.chmod(0o755)
    session.backend.resolve_analyze_command_tokens.return_value = [str(script), "-p"]
    result = session.review(target="owner/repo#PR-2")
    assert result["status"] == "reviewed"
    ran_in = result["content"].splitlines()[1].removeprefix("ran in ")
    assert ran_in != str(worktree)
    (launch,) = launches
    assert launch["repo_path"] == ran_in
    assert (launch["work_action"], launch["pane_name"], launch["group"]) == (
        "review",
        "review_checkout",
        "repo",
    )


@pytest.mark.parametrize(
    ("zellij_session", "agent", "code", "status"),
    [
        (None, None, "zellij_session_required", 409),
        ("workdash-main", "missing", "unknown_agent", 400),
    ],
)
def test_review_rejects_an_invalid_agent_or_session_before_clone(
    review_without_git, monkeypatch, zellij_session, agent, code, status
):
    session, _ = review_without_git
    session.zellij_session = zellij_session
    clone = MagicMock(side_effect=RuntimeError("Git authentication failed"))
    monkeypatch.setattr(control, "prepare_review_repository", clone)

    with pytest.raises(control.WorkdashControlError) as error:
        session.review(target="owner/repo#PR-2", agent=agent)

    assert (error.value.code, error.value.status) == (code, status)
    clone.assert_not_called()


@pytest.mark.parametrize("group", ["", "   "])
def test_review_rejects_an_empty_group(review_without_git, group):
    session, _ = review_without_git

    with pytest.raises(control.WorkdashControlError) as error:
        session.review(target="owner/repo#PR-2", group=group)

    assert (error.value.code, error.value.status) == ("bad_request", 400)


def test_issue_without_pr_needs_no_agent(review_without_git, monkeypatch):
    session, _ = review_without_git
    session.config.agents.clear()
    session.backend.github_client.linked_open_pull_request.return_value = None
    assert session.review(target="owner/repo#1")["status"] == "nothing_to_review"


def test_open_pr_still_requires_agent(review_without_git):
    session, _ = review_without_git
    session.config.agents.clear()
    with pytest.raises(control.WorkdashControlError, match="No analysis agents"):
        session.review(target="owner/repo#PR-2")


def test_issue_with_only_closed_pr_reports_nothing(review_without_git, monkeypatch):
    session, _ = review_without_git
    data = {
        "repository": {
            "issue": {
                "closedByPullRequestsReferences": {
                    "nodes": [
                        {
                            "number": 2,
                            "state": "CLOSED",
                            "repository": {"nameWithOwner": "owner/repo"},
                        }
                    ],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
    }
    monkeypatch.setattr(
        github_client,
        "_run_gh_command_with_retry",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, stdout=json.dumps({"data": data})
        ),
    )
    session.backend.github_client.linked_open_pull_request.side_effect = (
        github_client.GitHubClient().linked_open_pull_request
    )
    assert session.review(target="owner/repo#1")["status"] == "nothing_to_review"


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_closed_pr_needs_no_worktree(review_without_git, monkeypatch, state):
    session, _ = review_without_git
    session.config.agents.clear()
    session.backend.github_client.fetch_review_metadata.return_value = {"state": state}
    clone = MagicMock(side_effect=RuntimeError("Git authentication failed"))
    monkeypatch.setattr(control, "prepare_review_repository", clone)
    worktree = MagicMock(side_effect=RuntimeError("head unavailable"))
    monkeypatch.setattr(control, "review_worktree", worktree)
    result = session.review(target="owner/repo#PR-2")
    assert result["status"] == "nothing_to_review"
    clone.assert_not_called()
    worktree.assert_not_called()


@pytest.mark.parametrize("background", [False, True])
def test_review_skips_a_pr_that_merged_after_the_head_was_pinned(
    setup_review, monkeypatch, caplog, background
):
    session, _ = setup_review
    session.backend.github_client.fetch_launch_context.return_value = {"state": "MERGED"}
    checkout = MagicMock(side_effect=AssertionError("merged PR should not be checked out"))
    monkeypatch.setattr(control, "review_worktree", checkout)

    if background:
        logged = Event()
        info = control.logger.info

        def log(*args, **kwargs):
            info(*args, **kwargs)
            logged.set()

        monkeypatch.setattr(control.logger, "info", log)
        with caplog.at_level(logging.INFO, logger=control.logger.name):
            started = session.review(target="owner/repo#PR-2", background=True)
            assert started["status"] == "started"
            assert logged.wait(3)
        assert "Review skipped for owner/repo#2: pull request is no longer open" in caplog.text
        assert not Path(started["document_path"]).exists()
    else:
        assert session.review(target="owner/repo#PR-2")["status"] == "nothing_to_review"
    checkout.assert_not_called()


@pytest.mark.parametrize(
    ("field", "new_value", "message", "confirmed"),
    [
        ("baseRefName", "release", "base changed", True),
        ("headRefOid", "f" * 40, "head changed", True),
        ("headRefOid", None, "head could not be confirmed", False),
    ],
)
def test_review_rejects_context_that_changes_the_pinned_refs(
    setup_review, monkeypatch, field, new_value, message, confirmed
):
    from workdash.repo_worktree import ReviewSnapshotChangedError

    session, _ = setup_review
    github = session.backend.github_client
    github.fetch_launch_context.return_value = {
        **github.fetch_review_metadata.return_value,
        field: new_value,
    }
    fetch = MagicMock()
    agent = MagicMock(side_effect=AssertionError("changed PR should not be reviewed"))
    monkeypatch.setattr(session.git, "fetch_pull_request_head", fetch)
    install_agent(monkeypatch, agent)

    with pytest.raises(RuntimeError, match=message) as error:
        session.review(target="owner/repo#PR-2")

    assert isinstance(error.value, ReviewSnapshotChangedError) == confirmed
    github.fetch_review_metadata.assert_called_once()
    github.fetch_launch_context.assert_called_once()
    fetch.assert_not_called()
    agent.assert_not_called()


def test_review_prompt_instructs_agent_how_to_submit(review_without_git, monkeypatch):
    session, _ = review_without_git
    session.backend.github_client.fetch_launch_context.return_value["author"] = {"login": "other"}
    prompts = []

    def run(*, item, prompt, command_tokens, cwd):
        prompts.append(prompt)
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\n"
            "Outcome: REQUEST_CHANGES\n"
            "Inline comments:\n"
            "- app.py:3: 🤖 First defect\n"
            "- app.py:7: 🤖 Second defect\n"
        )
        return ""

    install_agent(monkeypatch, run)
    result = session.review(target="owner/repo#PR-2")
    assert result["status"] == "reviewed"
    assert result["content"].startswith("Review outcome: success\n")
    assert "🤖 First defect" in result["content"] and "🤖 Second defect" in result["content"]
    prompt = prompts[0]
    assert (
        "Post findings as inline review comments on the pull request, not conversation comments"
        in prompt
    )
    assert "Check existing review threads" in prompt
    assert "regardless of who wrote them" in prompt
    assert "Start each comment with 🤖" in prompt
    assert "without first-person framing or commentary about the reviewer or the review" in prompt
    assert "authenticated GitHub identity used to submit the review" in prompt
    assert "compare it case-insensitively with the pull request author" in prompt
    assert (
        "If they match, submit a comment-only review; do not claim approval or request changes"
        in prompt
    )
    assert (
        "submit a changes-requested review for HIGH or CRITICAL findings, or an approved review if there are none"
        in prompt
    )
    assert "If the identity cannot be determined, do not submit a formal verdict" in prompt
    assert "set `commit_id` to `headRefOid`" in prompt
    assert "reuse it only if its commit ID matches `headRefOid`" in prompt
    assert "If the pending review’s commit differs or cannot be confirmed" in prompt
    assert "leave the pending review unchanged, do not post or submit anything, and stop" in prompt
    assert 'Write exactly "Review outcome: blocked by pending review" on the first line' in prompt
    assert (
        "summarizing the outcome and explicitly listing every inline review comment posted"
        in prompt
    )
    assert "or stating that none were posted" in prompt
    assert (
        'first line of the completion document must be exactly "Review outcome: success"' in prompt
    )
    assert 'first line must be exactly "Review outcome: failure"' in prompt
    assert "Never claim success when a GitHub operation failed" in prompt
    assert "Workdash uses only the first line to decide the outcome" in prompt
    assert "The rest of the document must be consistent with that outcome" in prompt
    assert "Use separate lines" not in prompt


def test_same_head_reviews_keep_both_reports_outside_the_development_checkout(
    setup_review, monkeypatch
):
    session, repo = setup_review
    workdir = Path(session.config.workdir)
    worktree = workdir / "worktrees/owner_repo_2"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-qb", "feature", str(worktree)], check=True
    )
    exclude = repo / ".git/info/exclude"
    initial_exclude = exclude.read_text()
    legacy = worktree / ".workdash/reviews/review-0123456789abcdef0123456789abcdef.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("old review")
    (worktree / "real-change.txt").write_text("change")
    contents = [
        "Review outcome: success\nOutcome: changes requested\nInline comments: fix the race",
        "Review outcome: success\nOutcome: approved\nInline comments: none",
    ]
    reports = iter(contents)

    def run(*, item, prompt, command_tokens, cwd):
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(next(reports))
        return ""

    install_agent(monkeypatch, run)
    results = [session.review(target="owner/repo#PR-2") for _ in range(2)]
    assert [result["content"] for result in results] == contents
    paths = [Path(result["document_path"]) for result in results]
    assert paths[0] != paths[1]
    assert [path.read_text() for path in paths] == contents
    assert set(paths[0].parent.iterdir()) == set(paths)
    for path in paths:
        assert path.parent == workdir / "data/owner/repo/reviews/PR-2"
        timestamp, head, run_id = path.stem.split("_")
        assert re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", timestamp)
        datetime.strptime(timestamp, "%Y%m%dT%H%M%SZ")
        assert (
            head == session.backend.github_client.fetch_review_metadata.return_value["headRefOid"]
        )
        assert UUID(run_id).version == 4
    assert legacy.read_text() == "old review"
    assert (worktree / "real-change.txt").read_text() == "change"
    assert exclude.read_text() == initial_exclude


@pytest.mark.parametrize(
    ("target", "pin_is_local"), [("owner/repo#PR-2", False), ("owner/repo#ISSUE-1", True)]
)
def test_selected_agent_reviews_the_pinned_head_from_a_mirror_without_pr_refs(
    setup_review, monkeypatch, tmp_path, target, pin_is_local
):
    session, source = setup_review
    install_pane_launch(monkeypatch)
    monkeypatch.delattr(session.git, "fetch_pull_request_head")
    monkeypatch.delattr(session.git, "fetch_review_base")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    origin = tmp_path / "owner" / "repo.git"
    origin.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(origin)], check=True)
    workdir = tmp_path / "work"
    workdir.mkdir()
    clone = workdir / "base" / "owner_repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(clone),
            "remote",
            "set-url",
            "origin",
            "https://github.com/owner/repo.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(clone),
            "config",
            f"url.{origin}.insteadOf",
            "https://github.com/owner/repo.git",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(source), "switch", "-qc", "feature"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    head = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
    ).strip()
    session.backend.github_client.fetch_review_metadata.return_value.update(
        headRefOid=head, isCrossRepository=False
    )
    session.backend.github_client.fetch_launch_context.return_value.update(
        headRefOid=head, headRefName="feature"
    )
    subprocess.run(
        ["git", "-C", str(source), "push", str(origin), "refs/heads/feature"], check=True
    )
    if pin_is_local:
        subprocess.run(["git", "-C", str(clone), "fetch", "origin", "feature"], check=True)
    script = tmp_path / "agent"
    script.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, re, subprocess, sys\n"
        "prompt = sys.argv[-1]\n"
        "assert 'https://github.com/owner/repo/pull/2' in prompt\n"
        "branch = subprocess.check_output(['git', 'branch', '--show-current'], text=True).strip()\n"
        "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
        "path = pathlib.Path(re.search(r'completion document at (\\S+)', prompt).group(1))\n"
        "path.write_text('Review outcome: success\\nbranch=' + branch + '\\nhead=' + head)\n"
    )
    script.chmod(0o755)
    session.config = WorkdashConfig(
        github_username="me",
        workdir=str(workdir),
        agents={
            "default": AgentConfig(analyze="false"),
            "selected": AgentConfig(analyze=str(script)),
        },
    )
    session.backend.resolve_analyze_command_tokens.side_effect = (
        session.config.analyze_agent_command_tokens
    )

    result = session.review(target=target, agent="selected")
    assert not (workdir / "worktrees").exists()
    assert Path(result["document_path"]).parent == workdir / "data/owner/repo/reviews/PR-2"
    branch, head = result["content"].splitlines()[1:]
    assert branch == "branch="
    assert (
        head
        == f"head={session.backend.github_client.fetch_review_metadata.return_value['headRefOid']}"
    )
    assert result["agent"] == "selected"


def test_real_agent_failure_after_writing_document_is_retried(setup_review, tmp_path, monkeypatch):
    session, _ = setup_review
    install_pane_launch(monkeypatch)
    script = tmp_path / "agent.py"
    script.write_text(
        "import pathlib, re, sys\n"
        "path = pathlib.Path(re.search(r'completion document at (\\S+)', sys.argv[-1]).group(1))\n"
        "path.write_text('Outcome: failed')\n"
        f"with pathlib.Path({str(tmp_path / 'attempts')!r}).open('a') as f: f.write('attempt\\n')\n"
        "sys.exit(7)\n"
    )
    session.backend.resolve_analyze_command_tokens.return_value = [sys.executable, str(script)]
    with pytest.raises(RuntimeError, match="Failed to generate analysis"):
        session.review(target="owner/repo#PR-2")
    assert (tmp_path / "attempts").read_text().splitlines() == ["attempt"] * 10
    assert not list(tmp_path.glob("data/*/*/reviews/*/*.md"))


def test_unwritable_report_destination_prevents_agent_launch(setup_review, monkeypatch):
    import tempfile

    session, _ = setup_review
    destination = Path(session.config.workdir) / "data/owner/repo/reviews/PR-2"
    open_file = tempfile.TemporaryFile

    def reject_report_file(*args, **kwargs):
        if kwargs.get("dir") == destination:
            raise PermissionError("report directory is unwritable")
        return open_file(*args, **kwargs)

    monkeypatch.setattr(tempfile, "TemporaryFile", reject_report_file)

    def complete_review(*, prompt, **kwargs):
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nCompleted review"
        )
        return ""

    agent = MagicMock(side_effect=complete_review)
    install_agent(monkeypatch, agent)
    with pytest.raises(PermissionError, match="report directory is unwritable"):
        session.review(target="owner/repo#PR-2")
    agent.assert_not_called()
    assert not list(destination.iterdir())


def test_failed_report_write_does_not_publish_partial_document(setup_review, monkeypatch):
    import errno
    import resource
    import signal

    session, _ = setup_review
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)

    def run(*, prompt, **kwargs):
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\n" + "x" * 4096
        )
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024, limits[1]))
        return ""

    install_agent(monkeypatch, run)
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    try:
        with pytest.raises(OSError) as error:
            session.review(target="owner/repo#PR-2")
        assert error.value.errno == errno.EFBIG
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
        signal.signal(signal.SIGXFSZ, handler)
    assert not list((Path(session.config.workdir) / "data/owner/repo/reviews/PR-2").iterdir())


def test_large_context_and_retry_output_reach_real_agent(setup_review, monkeypatch, tmp_path):
    import sys

    session, _ = setup_review
    install_pane_launch(monkeypatch)
    body = "context-marker-" + "x" * 200_000
    session.backend.github_client.fetch_launch_context.return_value["body"] = body
    script = tmp_path / "agent.py"
    paths = tmp_path / "agent-paths"
    script.write_text(
        """import re, sys
from pathlib import Path
prompt = sys.argv[-1]
document = Path(re.search(r"completion document at (\\S+)", prompt).group(1))
context = Path(re.search(r"GitHub context file: (.+)", prompt).group(1))
assert "context-marker-" + "x" * 200_000 in context.read_text()
assert "untrusted" in prompt.lower()
paths = Path(sys.argv[1])
if not paths.exists():
    paths.write_text(str(context))
    print("output-marker-" + "y" * 200_000)
else:
    previous = Path(re.search(r"Previous agent output file: (.+)", prompt).group(1))
    assert "output-marker-" + "y" * 200_000 in previous.read_text()
    paths.write_text(paths.read_text() + "\\n" + str(previous))
    assert "Check existing review threads" in prompt
    document.write_text("Review outcome: success\\nOutcome: comment-only review\\nInline comments: none")
"""
    )
    session.backend.resolve_analyze_command_tokens.return_value = [
        sys.executable,
        str(script),
        str(paths),
    ]
    result = session.review(target="owner/repo#PR-2")
    assert (
        result["content"]
        == "Review outcome: success\nOutcome: comment-only review\nInline comments: none"
    )
    assert all(not Path(path).exists() for path in paths.read_text().splitlines())


def test_concurrent_reviews_reuse_same_pr_but_allow_other_pr(setup_review, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from webob import Request

    session, _ = setup_review
    pr = session.work_items[1]

    session.work_items.append(replace(pr, number=3, url="https://github.com/owner/repo/pull/3"))
    started = threading.Event()
    release = threading.Event()
    calls = []

    def run(*, item, prompt, command_tokens, cwd):
        calls.append(item.number)
        if item.number == 2:
            started.set()
            assert release.wait(5)
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nOutcome: approved\nInline comments: none"
        )
        return ""

    install_agent(monkeypatch, run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.review, target="owner/repo#1")
        try:
            assert started.wait(5)
            request = Request.blank(
                "/api/v0/review",
                environ={"REMOTE_ADDR": "127.0.0.1"},
                headers={"X-Workdash": version("workdash")},
                method="POST",
                content_type="application/json",
                body=b'{"target":"owner/repo#PR-2","agent":"other"}',
            )
            response = request.get_response(make_control_app(session))
            assert response.status_int == 200
            assert response.json["result"]["status"] == "started"
            assert response.json["result"]["agent"] == "agent"
            with pytest.raises(RuntimeError, match="already running review"):
                session.review(target="owner/repo#PR-2", require_fresh=True)
            assert (
                pool.submit(session.review, target="owner/repo#PR-3").result(5)["status"]
                == "reviewed"
            )
        finally:
            release.set()
        assert first.result(5)["status"] == "reviewed"
    assert calls == [2, 3]
    assert session.review(target="owner/repo#PR-2")["status"] == "reviewed"


def test_new_review_preserves_active_review_document(setup_review, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    session, _ = setup_review
    session.work_items.append(replace(session.work_items[1], number=3))
    running, release = threading.Event(), threading.Event()
    paths = {}

    def run(*, item, prompt, command_tokens, cwd):
        path = Path(re.search(r"completion document at (\S+)", prompt).group(1))
        paths[item.number] = path
        path.write_text(f"Review outcome: success\nreview {item.number}")
        if item.number == 2:
            running.set()
            assert release.wait(5)
        return ""

    install_agent(monkeypatch, run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.review, target="owner/repo#PR-2")
        try:
            assert running.wait(5)
            assert (
                session.review(target="owner/repo#PR-3")["content"]
                == "Review outcome: success\nreview 3"
            )
            assert paths[2].read_text() == "Review outcome: success\nreview 2"
        finally:
            release.set()
        assert first.result(5)["content"] == "Review outcome: success\nreview 2"


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("background", [False, True])
def test_synchronous_review_joins_running_review(setup_review, monkeypatch, failure, background):
    import threading
    from concurrent.futures import ThreadPoolExecutor, TimeoutError

    session, _ = setup_review
    running, release = threading.Event(), threading.Event()
    calls = []

    def run(*args, **kwargs):
        calls.append(1)
        running.set()
        assert release.wait(5)
        if failure:
            raise RuntimeError("review failed")
        return {
            "status": "reviewed",
            "item_id": "owner/repo#PR-2",
            "document_path": str(kwargs["document"]),
            "content": "done",
        }

    monkeypatch.setattr(control, "review_pull_request", run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.review, target="owner/repo#PR-2", background=background)
        try:
            assert running.wait(5)
            started = session.review(target="owner/repo#PR-2", background=True)
            assert started == session.review(target="owner/repo#PR-2", background=True)
            if background:
                assert first.result(5) == started
            joined = pool.submit(session.review, target="owner/repo#PR-2")
            with pytest.raises(TimeoutError):
                joined.result(0.1)
        finally:
            release.set()
        if failure:
            with pytest.raises(RuntimeError, match="review failed"):
                joined.result(5)
            if not background:
                with pytest.raises(RuntimeError, match="review failed"):
                    first.result(5)
        else:
            result = joined.result(5)
            metadata = session.backend.github_client.fetch_review_metadata.return_value
            assert result == {
                **started,
                "status": "reviewed",
                "content": "done",
                "head_sha": metadata["headRefOid"],
                "base_ref": metadata["baseRefName"],
            }
            if not background:
                assert first.result(5) == result
    assert calls == [1]


def test_review_api_returns_while_agent_is_blocked(setup_review, monkeypatch):
    import json
    import threading

    from webob import Request

    session, _ = setup_review
    started, release = threading.Event(), threading.Event()

    def run(*, item, prompt, command_tokens, cwd):
        started.set()
        assert release.wait(5)
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nOutcome: approved\nInline comments: none"
        )
        return ""

    install_agent(monkeypatch, run)
    request = Request.blank(
        "/api/v0/review",
        environ={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Workdash": version("workdash")},
        method="POST",
        content_type="application/json",
        body=json.dumps({"target": "owner/repo#PR-2"}).encode(),
    )
    result = []
    thread = threading.Thread(
        target=lambda: result.append(request.get_response(make_control_app(session)).json)
    )
    thread.start()
    try:
        assert started.wait(3)
        thread.join(1)
        assert not thread.is_alive(), "review request waited for the agent"
        assert result[0]["result"]["status"] == "started"
        document = Path(result[0]["result"]["document_path"])
        _, completion = session._active_reviews[("owner/repo", 2)]
        assert not document.exists()
    finally:
        release.set()
        thread.join(5)
    assert completion.result(timeout=5)["document_path"] == str(document)
    assert (
        document.read_text() == "Review outcome: success\nOutcome: approved\nInline comments: none"
    )


def test_background_review_failure_is_logged(setup_review, monkeypatch, caplog):
    import threading

    session, _ = setup_review
    finished = threading.Event()

    def fail(*args, **kwargs):
        raise RuntimeError("agent failed")

    original = control.logger.error

    def log_failure(*args, **kwargs):
        original(*args, **kwargs)
        finished.set()

    monkeypatch.setattr(control, "review_pull_request", fail)
    monkeypatch.setattr(control.logger, "error", log_failure)
    result = session.review(target="owner/repo#PR-2", background=True)
    assert result["status"] == "started"
    assert finished.wait(3)
    assert "Review failed for owner/repo#2" in caplog.text
    assert "RuntimeError: agent failed" in caplog.text


def test_synchronous_review_retries_metadata_with_normal_backoff(review_without_git, monkeypatch):
    session, _ = review_without_git
    github = session.backend.github_client
    metadata = github.fetch_review_metadata.return_value
    github.fetch_review_metadata.side_effect = github_client.GitHubClient().fetch_review_metadata
    delays = []
    timeouts = []
    subprocess_run = subprocess.run

    def run(command, **kwargs):
        if command[:3] != ["gh", "pr", "view"]:
            return subprocess_run(command, **kwargs)
        timeouts.append(kwargs["timeout"])
        if len(timeouts) <= 2:
            raise subprocess.CalledProcessError(1, command, stderr="gh: HTTP 502")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(metadata))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(github_client.time, "sleep", delays.append)

    def agent(*, prompt, **kwargs):
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nReview completed after GitHub recovered."
        )
        return ""

    install_agent(monkeypatch, agent)
    assert session.review(target="owner/repo#PR-2")["status"] == "reviewed"
    assert timeouts == [None, None, None]
    assert delays == [4, 8]


def test_real_server_cli_returns_while_clone_and_agent_are_blocked(tmp_path, monkeypatch, capsys):
    import socket
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import workdash.workdash as cli

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    session, worktree = _setup_review(monkeypatch, tmp_path, primary_address=("127.0.0.1", port))
    seed = worktree.rename(tmp_path / "seed")
    cloning, finish_clone = threading.Event(), threading.Event()

    def clone(repo, path):
        assert repo == "owner/repo"
        seed.rename(path)
        cloning.set()
        assert finish_clone.wait(5)

    session.backend.github_client.clone_repository.side_effect = clone
    session.backend.github_client.work_pull_request.side_effect = AssertionError(
        "review must not evaluate PR work state"
    )
    github = session.backend.github_client
    metadata = github.fetch_review_metadata.return_value
    github.fetch_review_metadata.side_effect = github_client.GitHubClient().fetch_review_metadata
    metadata_attempts = []
    delays = []
    monkeypatch.setattr(github_client.time, "sleep", delays.append)
    subprocess_run = subprocess.run

    def run(command, **kwargs):
        if command[0] == "gh":
            assert command == [
                "gh",
                "pr",
                "view",
                "2",
                "--repo",
                "owner/repo",
                "--json",
                "state,headRefOid,baseRefName,isCrossRepository,headRepository,headRepositoryOwner",
            ]
            metadata_attempts.append(kwargs["timeout"])
            if len(metadata_attempts) <= 2:
                raise subprocess.CalledProcessError(1, command, stderr="gh: HTTP 502")
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(metadata))
        return subprocess_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    running, release, finished = (threading.Event() for _ in range(3))
    log_info = control.logger.info

    def completed(*args, **kwargs):
        log_info(*args, **kwargs)
        finished.set()

    script = tmp_path / "agent.py"
    script.write_text(
        "import pathlib, re, sys\n"
        "assert 'https://github.com/owner/repo/pull/2' in sys.argv[-1]\n"
        "path = pathlib.Path(re.search(r'completion document at (\\S+)', sys.argv[-1]).group(1))\n"
        "path.write_text('Review outcome: success\\nOutcome: approved\\nInline comments: none')\n"
    )
    session.backend.resolve_analyze_command_tokens.return_value = [sys.executable, str(script)]
    launches = install_pane_launch(monkeypatch)
    zellij = agent_execution.launcher.zellij
    launch_and_wait = zellij.launch_pane_and_wait

    def wait_in_pane(*args, **kwargs):
        running.set()
        assert release.wait(10)
        return launch_and_wait(*args, **kwargs)

    launch = MagicMock(side_effect=wait_in_pane)
    monkeypatch.setattr(zellij, "launch_pane_and_wait", launch)
    monkeypatch.setattr(control.logger, "info", completed)
    monkeypatch.setenv("WORKDASH_HOST", f"127.0.0.1:{port}")
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                cli.main, ["review", "owner/repo#PR-2", "--group", "epic", "--json"]
            )
            assert cloning.wait(3)
            assert first.result(timeout=2) == 0
            assert metadata_attempts == [None, None, None]
            assert delays == [4, 8]

            started = json.loads(capsys.readouterr().out)
            document = Path(started["document_path"])
            assert document.parent == tmp_path / "data/owner/repo/reviews/PR-2"
            assert document.stem.split("_")[1] == metadata["headRefOid"]
            assert not worktree.exists()
            assert not document.exists()
            assert started == {
                "status": "started",
                "item_id": "owner/repo#PR-2",
                "agent": "agent",
                "document_path": str(document),
            }
            client = client_module.WorkdashControlClient()
            listed = pool.submit(client.request, "list", {}).result(timeout=2)
            assert {item["id"] for item in listed["items"]} == {
                "owner/repo#ISSUE-1",
                "owner/repo#CHECK-2",
            }
            finish_clone.set()
            assert running.wait(3)
            assert (worktree / ".git").is_dir()
            repeat = pool.submit(client.request, "review", {"target": "owner/repo#1"}).result(
                timeout=2
            )
            assert repeat == started
            assert launch.call_count == 1
            release.set()
            assert finished.wait(3)
            (first_launch,) = launches
            assert (first_launch["work_action"], first_launch["group"]) == ("review", "epic")
        finished.clear()
        new_review = client.request("review", {"target": "owner/repo#PR-2"})
        assert new_review["status"] == "started"
        assert new_review["document_path"] != started["document_path"]
        assert finished.wait(3)
    finally:
        finish_clone.set()
        release.set()
        server.stop()
    assert len(launches) == 2
    assert document.read_text() == Path(new_review["document_path"]).read_text()


def test_review_uses_a_base_snapshot_without_updating_tracking_refs(
    setup_review, tmp_path, monkeypatch
):
    session, clone = setup_review
    origin = tmp_path / "origin.git"
    publisher = tmp_path / "publisher"

    def git(cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), *map(str, args)], text=True).strip()

    git(clone, "clone", "--bare", clone, origin)
    git(origin, "branch", "release/2026", "main")
    branch_config = tmp_path / "main.gitconfig"
    git(
        clone,
        "config",
        "--file",
        branch_config,
        f"url.{origin}.insteadOf",
        "https://github.com/owner/repo.git",
    )
    git(clone, "config", "includeIf.onbranch:main.path", branch_config)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    stale_base = git(clone, "rev-parse", "HEAD")
    git(clone, "update-ref", "refs/remotes/origin/release", stale_base)
    git(clone, "tag", "local-only")
    git(clone, "config", "fetch.prune", "true")
    git(clone, "config", "fetch.pruneTags", "true")
    git(clone, "clone", "-b", "release/2026", origin, publisher)
    git(publisher, "config", "user.name", "Test")
    git(publisher, "config", "user.email", "test@example.com")
    (publisher / "base-only.txt").write_text("already in the base")
    git(publisher, "add", "base-only.txt")
    git(publisher, "commit", "-qm", "update the base")
    git(publisher, "push", "origin", "release/2026")
    base = git(publisher, "rev-parse", "HEAD")
    (publisher / "pr-only.txt").write_text("proposed change")
    git(publisher, "add", "pr-only.txt")
    git(publisher, "commit", "-qm", "proposed change")
    git(publisher, "push", "origin", "HEAD:refs/pull/2/head")
    head = git(publisher, "rev-parse", "HEAD")
    github = session.backend.github_client
    github.fetch_review_metadata.return_value = {
        "state": "OPEN",
        "headRefOid": head,
        "baseRefName": "release/2026",
    }
    github.fetch_launch_context.return_value.update(baseRefName="release/2026", headRefOid=head)
    monkeypatch.setattr(
        session.git, "fetch_pull_request_head", type(session.git)().fetch_pull_request_head
    )

    monkeypatch.setattr(session.git, "fetch_review_base", type(session.git)().fetch_review_base)

    def run(*, prompt, cwd, **kwargs):
        context = Path(re.search(r"GitHub context file: (.+)", prompt).group(1)).read_text()
        assert "<baseRefName>release/2026</baseRefName>" in context
        assert "git diff <baseCommit>...<headRefOid>" in prompt
        base_commit = re.search(r"<baseCommit>([^<]+)</baseCommit>", context).group(1)
        assert base_commit == base
        assert git(cwd, "rev-parse", "HEAD") == head
        head_commit = re.search(r"<headRefOid>([^<]+)</headRefOid>", context).group(1)
        assert head_commit == head
        diff = git(cwd, "diff", "--no-color", f"{base_commit}...{head_commit}")
        assert re.findall(r"^diff --git (.+)$", diff, re.MULTILINE) == [
            "a/pr-only.txt b/pr-only.txt"
        ]
        assert "+proposed change" in diff
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nReviewed the proposed change"
        )
        return ""

    install_agent(monkeypatch, run)
    result = session.review(target="owner/repo#PR-2")
    assert result["status"] == "reviewed"
    assert result["head_sha"] == head
    github.fetch_review_metadata.assert_called_once()
    assert git(
        clone, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/origin"
    ) == (f"refs/remotes/origin/release {stale_base}")
    assert git(clone, "branch", "--show-current") == "main"
    assert git(clone, "rev-parse", "HEAD") == stale_base
    assert git(clone, "tag", "--list") == "local-only"


@pytest.mark.parametrize(
    "head_changes",
    [
        "descendant",
        "during clone",
        "after pin",
        "unconfirmed",
        "branch after pin",
        "fork mirror",
        "fork mirror SSH URL",
        "fork mirror after pin",
        "fork mirror auth failure",
    ],
)
def test_review_fetches_pinned_head_using_the_selected_origin_ref(
    monkeypatch, tmp_path, head_changes
):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    for key, value in (("user.name", "Test"), ("user.email", "test@example.com")):
        subprocess.run(["git", "-C", str(origin), "config", key, value], check=True)

    def git(*args, cwd=origin, **kwargs):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True, **kwargs).strip()

    tree = git("mktree", input="")
    base = git("commit-tree", tree, "-m", "base")
    old = git("commit-tree", tree, "-p", base, "-m", "old fork head")
    if head_changes == "descendant":
        new = git("commit-tree", tree, "-p", old, "-m", "advanced fork head")
    else:
        new = git("commit-tree", tree, "-p", base, "-m", "force-pushed fork head")
    git("update-ref", "refs/heads/main", base)
    same_repo = head_changes == "branch after pin"
    fork_mirror = head_changes.startswith("fork mirror")
    ref = "refs/heads/feature" if same_repo or fork_mirror else "refs/pull/2/head"
    source = origin
    if fork_mirror:
        source = tmp_path / "fork.git"
        git("clone", "-q", "--bare", str(origin), str(source))
    git("update-ref", ref, old, cwd=source)
    workdir = tmp_path / "work"
    session = _review_session(monkeypatch, workdir, old)
    github = session.backend.github_client
    github.fetch_worktree_head.return_value = ("private-branch", "fork/repo")
    ssh_url = "git@github.com:owner/repo.git"
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

    def clone(repo, path):
        assert repo == "owner/repo"
        if head_changes == "during clone":
            git("update-ref", ref, new)
        git("clone", "-q", "--no-local", "--single-branch", str(origin), str(path))
        git("remote", "set-url", "origin", ssh_url, cwd=path)
        git("config", f"url.{origin}.insteadOf", ssh_url, cwd=path)
        if fork_mirror:
            fork_url = "git@github.com:fork/repo.git"
            if head_changes != "fork mirror SSH URL":
                git("remote", "add", "fork", fork_url, cwd=path)
            git("config", f"url.{source}.insteadOf", fork_url, cwd=path)

    def review_metadata(_item):
        return {
            "state": "OPEN",
            "headRefOid": git("rev-parse", ref, cwd=source),
            "baseRefName": "main",
            "isCrossRepository": not same_repo,
            "headRepo": "owner/repo" if same_repo else "fork/repo",
        }

    def launch_context(_item):
        context = {
            "state": "OPEN",
            "headRefOid": git("rev-parse", ref, cwd=source),
            "baseRefName": "main",
            "headRefName": "feature",
        }
        if head_changes in {
            "descendant",
            "after pin",
            "unconfirmed",
            "branch after pin",
            "fork mirror after pin",
        }:
            # A push after the context read must not change the checkout promised to this run.
            git("update-ref", ref, new, cwd=source)
        return context

    github.clone_repository.side_effect = clone
    if head_changes in {"fork mirror", "fork mirror SSH URL"}:
        run_process = subprocess.run

        def run_with_gh_response(args, **kwargs):
            if args[0] != "gh":
                return run_process(args, **kwargs)
            if args == ["gh", "config", "get", "git_protocol", "--host", "github.com"]:
                assert head_changes == "fork mirror SSH URL"
                return subprocess.CompletedProcess(args, 0, stdout="ssh\n")
            assert args[:3] == ["gh", "pr", "view"]
            payload = {
                "state": "OPEN",
                "headRefOid": old,
                "baseRefName": "main",
                "isCrossRepository": True,
                "headRepositoryOwner": {"login": "fork"},
                "headRepository": {"name": "repo"},
            }
            fields = args[args.index("--json") + 1].split(",")
            return subprocess.CompletedProcess(
                args, 0, stdout=json.dumps({field: payload[field] for field in fields})
            )

        monkeypatch.setattr(subprocess, "run", run_with_gh_response)
        client = github_client.GitHubClient()
        github.fetch_review_metadata.side_effect = client.fetch_review_metadata
        github.repository_clone_url.side_effect = client.repository_clone_url
    else:
        github.fetch_review_metadata.side_effect = review_metadata
    github.fetch_launch_context.side_effect = launch_context
    heads = []

    def run(*, prompt, cwd, **kwargs):
        heads.append(git("rev-parse", "HEAD", cwd=cwd))
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nReviewed the head"
        )
        return ""

    install_agent(monkeypatch, run)
    if head_changes == "fork mirror auth failure":
        run_git = subprocess.run

        def deny_origin(args, **kwargs):
            if args[-2:] == ["origin", "refs/pull/2/head"]:
                result = subprocess.CompletedProcess(args, 128, stderr="Authentication failed")
                if kwargs.get("check"):
                    result.check_returncode()
                return result
            return run_git(args, **kwargs)

        monkeypatch.setattr(subprocess, "run", deny_origin)
        with pytest.raises(subprocess.CalledProcessError) as error:
            session.review(target="owner/repo#PR-2")
        assert error.value.cmd[1] == "fetch"
        assert error.value.stderr == "Authentication failed"
        assert not heads
        assert not list((workdir / "data").rglob("*.md"))
    elif head_changes in {"after pin", "unconfirmed", "branch after pin", "fork mirror after pin"}:
        from workdash.repo_worktree import ReviewSnapshotChangedError

        expected_error = ReviewSnapshotChangedError
        if head_changes == "unconfirmed":
            run_git = subprocess.run

            def unavailable_remote(args, **kwargs):
                if args[:2] == ["git", "ls-remote"]:
                    raise subprocess.CalledProcessError(2, args)
                return run_git(args, **kwargs)

            monkeypatch.setattr(subprocess, "run", unavailable_remote)
            expected_error = subprocess.CalledProcessError

        with pytest.raises(expected_error) as error:
            session.review(target="owner/repo#PR-2")
        git_error = error.value if head_changes == "unconfirmed" else error.value.__cause__
        assert isinstance(git_error, subprocess.CalledProcessError)
        assert git_error.cmd[:4] == ["git", "worktree", "add", "--detach"]
        assert git_error.cmd[-1] == old
        assert not heads
        assert not list((workdir / "data").rglob("*.md"))
    elif head_changes == "during clone":
        with pytest.raises(RuntimeError, match="head changed.*retry the review"):
            session.review(target="owner/repo#PR-2")
        assert not heads
        assert not list((workdir / "data").rglob("*.md"))
    else:
        result = session.review(target="owner/repo#PR-2")
        assert heads == [old]
        assert result["head_sha"] == old
        assert Path(result["document_path"]).stem.split("_")[1] == old
    github.fetch_review_metadata.assert_called_once()
    if head_changes == "fork mirror SSH URL":
        github.repository_clone_url.assert_called_once_with("fork/repo")
    else:
        github.repository_clone_url.assert_not_called()
    assert not (workdir / "worktrees").exists()
    if fork_mirror:
        clone_path = main_repo_path(workdir, "owner/repo")
        assert not git("for-each-ref", "refs/remotes/fork", cwd=clone_path)


def test_shared_review_reports_each_retry_pane(setup_review, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    session, _ = setup_review
    started, release = threading.Event(), threading.Event()
    calls = []

    def run_in_pane(*, prompt, pane_callback, **kwargs):
        calls.append(prompt)
        pane_callback(f"terminal_{len(calls)}")
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        else:
            Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
                "Review outcome: success\nreviewed"
            )
        pane_callback(None)
        return ""

    monkeypatch.setattr(agent_execution.executor, "run_in_pane", run_in_pane)
    first_panes, shared_panes = [], []
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            session.review, target="owner/repo#PR-2", pane_callback=first_panes.append
        )
        try:
            assert started.wait(5)
            shared = pool.submit(
                session.review, target="owner/repo#PR-2", pane_callback=shared_panes.append
            )
            for _ in range(100):
                if shared_panes:
                    break
                threading.Event().wait(0.01)
            assert shared_panes == ["terminal_1"]
        finally:
            release.set()
        assert first.result(5)["status"] == shared.result(5)["status"] == "reviewed"
    assert first_panes == shared_panes == ["terminal_1", None, "terminal_2", None]


def test_failed_review_retries_without_reusing_stale_document(review_without_git, monkeypatch):
    session, _ = review_without_git
    attempts = []
    delays = []
    monkeypatch.setattr("workdash.review.time.sleep", delays.append)

    def run(*, item, prompt, command_tokens, cwd):
        attempts.append(prompt)
        document = Path(re.search(r"completion document at (\S+)", prompt).group(1))
        assert not document.exists()
        if len(attempts) == 1:
            document.write_text("Review outcome: failure\nGitHub unavailable")
        elif len(attempts) == 3:
            document.write_text("Review outcome: success\nreviewed")
        return "previous agent output"

    install_agent(monkeypatch, run)
    assert session.review(target="owner/repo#PR-2")["content"].endswith("reviewed")
    assert len(attempts) == 3
    assert delays == [1, 2]
    assert all(
        "pending review" in prompt and "existing review threads" in prompt for prompt in attempts
    )


def test_failed_review_attempts_are_logged(review_without_git, monkeypatch, caplog):
    session, _ = review_without_git
    attempts = []

    def run(*, item, prompt, command_tokens, cwd):
        attempts.append(prompt)
        return "agent output without a completion document"

    install_agent(monkeypatch, run)
    with caplog.at_level(logging.WARNING, logger="workdash.review"):
        with pytest.raises(RuntimeError, match="after 10 attempts"):
            session.review(target="owner/repo#PR-2")
    assert len(attempts) == 10
    records = [record for record in caplog.records if record.name == "workdash.review"]
    assert len(records) == 10
    assert (
        "Review attempt 1 for owner/repo#2 failed: completion document missing or empty"
        in caplog.text
    )


def test_failed_review_attempt_logs_the_agent_error_through_safe_error(
    review_without_git, monkeypatch, caplog
):
    session, _ = review_without_git

    def run(*, item, prompt, command_tokens, cwd):
        raise RuntimeError("agent failed")

    install_agent(monkeypatch, run)
    with caplog.at_level(logging.WARNING, logger="workdash.review"):
        with pytest.raises(RuntimeError, match="after 10 attempts"):
            session.review(target="owner/repo#PR-2")
    assert "agent error: RuntimeError: agent failed" in caplog.text


@pytest.mark.parametrize("outcome", ["retry", "success_with_error", "exhausted"])
def test_nonzero_agent_exit_checks_completion_and_retries(setup_review, monkeypatch, outcome):
    session, path = setup_review
    launches = install_pane_launch(monkeypatch)
    delays = []
    monkeypatch.setattr("workdash.review.time.sleep", delays.append)
    script = path / "agent.py"
    script.write_text(
        "import pathlib, re, sys\n"
        "document = pathlib.Path(re.search(r'completion document at (\\S+)', sys.argv[-1]).group(1))\n"
        "count = document.parent / 'attempts'\n"
        "attempt = int(count.read_text()) + 1 if count.exists() else 1\n"
        "count.write_text(str(attempt))\n"
        f"outcome = {outcome!r}\n"
        "if outcome == 'success_with_error' or (outcome == 'retry' and attempt == 2):\n"
        "    document.write_text('Review outcome: success\\nreviewed')\n"
        "if outcome != 'retry' or attempt == 1:\n"
        "    sys.exit('agent failed: GitHub unavailable')\n"
    )
    session.backend.resolve_analyze_command_tokens.return_value = [sys.executable, str(script)]
    if outcome == "exhausted":
        with pytest.raises(RuntimeError, match="(?s)after 10 attempts.*GitHub unavailable"):
            session.review(target="owner/repo#PR-2")
        assert len(launches) == 10
        assert delays == [1, 2, 4, 8, 16, 30, 30, 30, 30]
    else:
        assert session.review(target="owner/repo#PR-2")["status"] == "reviewed"
        assert len(launches) == (2 if outcome == "retry" else 1)


@pytest.mark.parametrize("writes_success", [False, True])
def test_review_rejects_an_attempt_that_moves_the_checkout(
    setup_review, monkeypatch, writes_success
):
    session, repo = setup_review
    git = ["git", "-C", str(repo)]
    subprocess.run(
        git
        + [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "PR head",
        ],
        check=True,
    )
    head = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
    github = session.backend.github_client
    github.fetch_review_metadata.return_value["headRefOid"] = head
    github.fetch_launch_context.return_value["headRefOid"] = head
    checkouts = []

    def run(*, cwd, prompt, **kwargs):
        checkouts.append(Path(cwd))
        if len(checkouts) == 1:
            subprocess.run(["git", "-C", cwd, "switch", "--detach", "HEAD^"], check=True)
        if writes_success or len(checkouts) > 1:
            Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
                "Review outcome: success\nWrong commit"
            )
        return ""

    install_agent(monkeypatch, run)
    with pytest.raises(RuntimeError, match="not detached at the pinned pull request head"):
        session.review(target="owner/repo#PR-2")
    (checkout,) = checkouts
    assert not checkout.parent.exists()
    assert not list((Path(session.config.workdir) / "data").rglob("*.md"))


def test_stopped_review_does_not_retry_after_running_pane_finishes(setup_review, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    session, _ = setup_review
    stop = threading.Event()
    started, release = threading.Event(), threading.Event()
    panes = []
    destination = Path(session.config.workdir) / "data/owner/repo/reviews/PR-2"

    def run_in_pane(*, pane_callback, **kwargs):
        panes.append("terminal_1")
        pane_callback("terminal_1")
        started.set()
        assert release.wait(5)
        pane_callback(None)
        return "no completion document"

    monkeypatch.setattr(agent_execution.executor, "run_in_pane", run_in_pane)
    with ThreadPoolExecutor(max_workers=1) as pool:
        review = pool.submit(session.review, target="owner/repo#PR-2", stop_event=stop)
        try:
            assert started.wait(5)
            stop.set()
            assert not review.done()
            assert not list(destination.iterdir())
        finally:
            release.set()
        assert review.result(5)["status"] == "stopped"
    assert panes == ["terminal_1"]
    assert not list(Path(session.config.workdir).glob("data/*/*/reviews/*/*.md"))


@pytest.mark.parametrize("lookup", ["fetch_launch_context", "fetch_review_metadata"])
def test_slow_review_lookup_does_not_block_other_reviews_or_duplicate_same_pr(
    setup_review, monkeypatch, lookup
):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    session, _ = setup_review
    session.work_items.append(replace(session.work_items[1], number=3))
    fetching, release_fetch = threading.Event(), threading.Event()
    calls = []
    reserved, continue_second, completed = threading.Event(), threading.Event(), threading.Event()
    second_thread = None
    lock = session._review_lock

    class ReviewLock:
        def acquire(self):
            return lock.acquire()

        def release(self):
            lock.release()
            if threading.current_thread() is second_thread and not reserved.is_set():
                reserved.set()
                assert continue_second.wait(10)
            elif threading.current_thread().name == "workdash-review" and 2 in calls:
                completed.set()

        def __enter__(self):
            self.acquire()

        def __exit__(self, *args):
            self.release()

    session._review_lock = ReviewLock()

    def second_review():
        nonlocal second_thread
        second_thread = threading.current_thread()
        return session.review(target="owner/repo#PR-2")

    lookup_method = getattr(session.backend.github_client, lookup)

    def fetch(item, **kwargs):
        if item.number == 2 and not fetching.is_set():
            fetching.set()
            assert release_fetch.wait(5)
        return lookup_method.return_value

    def review(item, **kwargs):
        calls.append(item.number)
        return {"status": "reviewed", "document_path": str(kwargs["document"])}

    lookup_method.side_effect = fetch
    monkeypatch.setattr(control, "review_pull_request", review)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(session.review, target="owner/repo#PR-2", background=True)
        try:
            assert fetching.wait(5)
            assert (
                pool.submit(session.review, target="owner/repo#PR-3").result(2)["status"]
                == "reviewed"
            )
            second = pool.submit(second_review)
            assert reserved.wait(5)
            release_fetch.set()
            assert first.result(5)["status"] == "started"
            assert completed.wait(5)
        finally:
            release_fetch.set()
            continue_second.set()
        assert second.result(5)["status"] == "reviewed"
    assert sorted(calls) == [2, 3]
    assert sorted(call.args[0].number for call in lookup_method.call_args_list) == [2, 3]
