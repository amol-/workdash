import json
import logging
import re
import subprocess
import sys
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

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
from workdash.repo_worktree import ReviewCheckout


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
    stub_review_git(monkeypatch, session, tmp_path)
    return session, tmp_path


def _setup_review(monkeypatch, tmp_path, *, primary_address=("127.0.0.1", 18765)):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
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
    head = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    session = _review_session(monkeypatch, tmp_path, head, primary_address=primary_address)
    monkeypatch.setattr(session.git, "fetch_origin_branch", lambda *_: None)
    return session, tmp_path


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
    backend.github_client.work_pull_request.return_value.state = "OPEN"
    backend.github_client.work_pull_request.return_value.head_sha = head
    backend.github_client.work_pull_request.return_value.linked_issues = ()
    backend.github_client.fetch_worktree_head.return_value = ("main", "owner/repo")
    backend.resolve_analyze_command_tokens.return_value = ["agent", "-p"]
    session = control.WorkdashSession(
        config=WorkdashConfig(
            github_username="me", agents={"agent": AgentConfig(analyze="agent -p")}
        ),
        backend=backend,
        work_items=[issue, pr],
        suggestion_markers={},
        zellij_session="workdash-main",
        primary_address=primary_address,
    )
    monkeypatch.setattr(
        control,
        "prepare_review_checkout",
        lambda *a, **k: ReviewCheckout(tmp_path, "main", "origin", k["git"]),
    )
    backend.github_client.fetch_launch_context.return_value = {
        "state": "OPEN",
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
    session.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN", head_sha=new_head, linked_issues=()
    )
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


@pytest.mark.parametrize("staged", [False, True])
def test_ordinary_review_ignores_modified_tracked_files(setup_review, monkeypatch, staged):
    session, path = setup_review
    tracked = path / "tracked.txt"
    tracked.write_text("committed")
    subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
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
            "-qm",
            "tracked",
        ],
        check=True,
    )
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    session.backend.github_client.work_pull_request.return_value.head_sha = head
    tracked.write_text("local work")
    if staged:
        subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
    reviewer = MagicMock(return_value={"status": "reviewed"})
    monkeypatch.setattr(control, "review_pull_request", reviewer)

    result = session.review(target="owner/repo#PR-2")
    assert result["head_sha"] == head
    reviewer.assert_called_once()
    assert reviewer.call_args.kwargs["cwd"] != str(path)
    assert tracked.read_text() == "local work"
    assert (
        subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
        == head
    )
    status = subprocess.check_output(["git", "-C", str(path), "status", "--porcelain"], text=True)
    assert status == ("M  tracked.txt\n" if staged else " M tracked.txt\n")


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
    session.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN", head_sha=head, linked_issues=()
    )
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
    session, path = setup_review
    tracked = path / "tracked.txt"
    tracked.write_text("original")
    subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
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
            "-qm",
            "first",
        ],
        check=True,
    )
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    if change in ("staged", "unstaged"):
        tracked.write_text("local work")
        if change == "staged":
            subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
    elif change == "untracked":
        (path / "new.txt").write_text("local work")
    else:
        (path / ".workdash").mkdir()
        (path / ".workdash" / "artifact.txt").write_text("review artifact")
    session.backend.github_client.work_pull_request.return_value = SimpleNamespace(
        state="OPEN", head_sha=head, linked_issues=()
    )
    reviewer = MagicMock(return_value={"status": "reviewed"})
    monkeypatch.setattr(control, "review_pull_request", reviewer)

    result = session.review(target="owner/repo#PR-2")
    assert result["head_sha"] == head
    reviewer.assert_called_once()
    assert reviewer.call_args.kwargs["cwd"] != str(path)
    if change in ("staged", "unstaged"):
        assert tracked.read_text() == "local work"
    elif change == "untracked":
        assert (path / "new.txt").read_text() == "local work"
    else:
        assert (path / ".workdash" / "artifact.txt").read_text() == "review artifact"


@pytest.mark.parametrize("change", ["clean", "untracked", "commit", "ignored", "review_error"])
def test_review_checkout_is_removed_regardless_of_leftover_work(setup_review, monkeypatch, change):
    session, path = setup_review
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    if change == "ignored":
        (path / ".git" / "info" / "exclude").write_text(".pytest_cache/\n")
    checkout = None

    def review(*args, cwd, **kwargs):
        nonlocal checkout
        checkout = Path(cwd)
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
    assert str(checkout) not in worktrees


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
    caplog.set_level("WARNING", logger=control.logger.name)
    if review_error:
        with pytest.raises(RuntimeError, match="review failed"):
            session.review(target="owner/repo#PR-2")
    else:
        result = session.review(target="owner/repo#PR-2")
        assert result["status"] == "reviewed"
        assert result["head_sha"] == head
    assert checkout is not None
    assert checkout.exists()
    assert str(checkout) in caplog.text
    subprocess.run(["git", "-C", str(path), "worktree", "unlock", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "worktree", "remove", "--force", str(checkout)], check=True
    )
    checkout.parent.rmdir()


@pytest.mark.parametrize("review_error", [False, True])
def test_review_checkout_parent_dir_leftover_is_logged_and_preserves_the_review_result(
    setup_review, monkeypatch, caplog, review_error
):
    session, path = setup_review
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    checkout = None

    def review(*args, cwd, **kwargs):
        nonlocal checkout
        checkout = Path(cwd)
        # A file outside checkout/ keeps the temp parent dir non-empty, so
        # os.rmdir fails after the worktree removal succeeded.
        (checkout.parent / "notes.md").write_text("note")
        if review_error:
            raise RuntimeError("review failed")
        return {"status": "reviewed"}

    monkeypatch.setattr(control, "review_pull_request", review)
    caplog.set_level("WARNING", logger=control.logger.name)
    if review_error:
        with pytest.raises(RuntimeError, match="review failed"):
            session.review(target="owner/repo#PR-2")
    else:
        assert session.review(target="owner/repo#PR-2")["head_sha"] == head
    assert checkout is not None
    assert not checkout.exists()
    assert str(checkout) in caplog.text
    worktrees = subprocess.check_output(
        ["git", "-C", str(path), "worktree", "list", "--porcelain"], text=True
    )
    assert str(checkout) not in worktrees
    (checkout.parent / "notes.md").unlink()
    checkout.parent.rmdir()


def test_issue_resolves_pr_and_retries_with_existing_threads(review_without_git, monkeypatch):
    session, tmp_path = review_without_git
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
    result = session.review(target="owner/repo#1")
    assert result["status"] == "reviewed" and "comments: none" in result["content"]
    assert "authenticated GitHub identity" in prompts[0]
    assert "gh api user" in prompts[0]
    assert "Check existing review threads" in prompts[1]
    assert "inline review comments" in prompts[0]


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
    assert not (tmp_path / ".workdash/reviews/review-0123456789abcdef0123456789abcdef.md").exists()
    document = Path(re.search(r"completion document at (\S+)", run.call_args.kwargs["prompt"])[1])
    assert document.parent == tmp_path / ".workdash/reviews"
    assert re.fullmatch(r"review-[0-9a-f]{32}\.md", document.name)
    assert (tmp_path / ".workdash/reviews/review-notes.md").read_text() == "user review notes"
    assert (tmp_path / ".workdash/reviews/old.md").read_text() == "user notes"


@pytest.mark.parametrize(
    "content",
    [
        "Review outcome: failure\nCould not post major finding",
        "Review outcome: failure\nReview outcome: success",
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


def test_review_without_a_zellij_session_starts_no_agent(review_without_git, monkeypatch):
    session, _ = review_without_git
    session.zellij_session = None
    run = MagicMock()
    install_agent(monkeypatch, run)

    with pytest.raises(control.WorkdashControlError) as error:
        session.review(target="owner/repo#PR-2")

    assert (error.value.code, error.value.status) == ("zellij_session_required", 409)
    run.assert_not_called()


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
    session.backend.github_client.fetch_launch_context.return_value = {"state": state}
    worktree = MagicMock(side_effect=RuntimeError("head unavailable"))
    monkeypatch.setattr(control, "prepare_review_checkout", worktree)
    result = session.review(target="owner/repo#PR-2")
    assert result["status"] == "nothing_to_review"
    worktree.assert_not_called()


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
    assert "Workdash uses only the first line to decide whether the review succeeded" in prompt
    assert "The rest of the document must be consistent with that outcome" in prompt
    assert "Use separate lines" not in prompt


def test_review_documents_are_not_staged_in_linked_worktree(setup_review, monkeypatch, tmp_path):
    session, repo = setup_review
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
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
    session.backend.github_client.work_pull_request.return_value.head_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    worktree = tmp_path.parent / (tmp_path.name + "-worktree")
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-qb", "review", str(worktree)], check=True
    )
    monkeypatch.setattr(
        control,
        "prepare_review_checkout",
        lambda *a, **k: ReviewCheckout(worktree, "main", "origin", k["git"]),
    )
    (worktree / "real-change.txt").write_text("change")
    contents = [
        "Review outcome: success\nOutcome: changes requested\nInline comments: fix the race",
        "Review outcome: success\nOutcome: approved\nInline comments: none",
    ]
    paths = []

    def run(*, item, prompt, command_tokens, cwd):
        path = Path(re.search(r"completion document at (\S+)", prompt).group(1))
        paths.append(path)
        path.write_text(contents[len(paths) - 1])
        return ""

    install_agent(monkeypatch, run)
    results = [session.review(target="owner/repo#PR-2") for _ in range(2)]
    assert [result["content"] for result in results] == contents
    assert [result["document_path"] for result in results] == [str(path) for path in paths]
    assert paths[0] != paths[1] and not paths[0].exists() and paths[1].is_file()
    (worktree / ".workdash/reviews/notes.md").write_text("user notes")
    subprocess.run(["git", "-C", str(worktree), "add", "-A"], check=True)
    staged = subprocess.check_output(
        ["git", "-C", str(worktree), "diff", "--cached", "--name-only"], text=True
    ).splitlines()
    assert staged == [".workdash/reviews/notes.md", "real-change.txt"]


@pytest.mark.parametrize("configured_fork", [True, False])
def test_review_fetches_fork_head(setup_review, monkeypatch, configured_fork):
    from dataclasses import replace

    from workdash.repo_worktree import prepare_review_checkout

    session, parent = setup_review

    def git(cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()

    fork = parent / "fork"
    git(parent, "clone", str(parent), str(fork))
    git(fork, "switch", "-c", "feature")
    commit = (
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
    )
    git(fork, *commit, "Observed proposal")
    observed = git(fork, "rev-parse", "HEAD")
    git(fork, *commit, "Unobserved update")
    git(fork, "switch", "-")
    workdir = parent / "work"
    workdir.mkdir()
    session.config = replace(session.config, workdir=str(workdir))
    github = session.backend.github_client
    github.fetch_worktree_head.return_value = ("feature", "fork/repo")
    github.work_pull_request.return_value.head_sha = observed
    pr = session.work_items[1]
    session.work_items[1] = replace(
        pr,
        kind=WorkItemKind.AUTHORED_PR if configured_fork else pr.kind,
        closing_issue_numbers=(1,),
    )
    issue_checkout = workdir / "owner_repo_1"
    git(parent, "worktree", "add", "-b", "issue-1", str(issue_checkout))
    local = issue_checkout / "unpublished.txt"
    local.write_text("keep this")
    original_head = git(issue_checkout, "rev-parse", "HEAD")
    if configured_fork:
        report_checkout = issue_checkout
        url = "git@github.com:fork/repo.git"
        git(report_checkout, "remote", "add", "private-fork", url)
        git(report_checkout, "config", f"url.{fork}.insteadOf", url)
    else:
        report_checkout = workdir / "fork_repo_2"
        url = "https://github.com/fork/repo.git"
        monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{fork}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
        monkeypatch.setenv("GIT_CONFIG_KEY_1", f"url.{parent}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_1", "https://github.com/owner/repo.git")
        github.clone_repository.side_effect = lambda repo, dest: git(
            parent, "clone", f"https://github.com/{repo}.git", str(dest)
        )
    monkeypatch.delattr(session.git, "fetch_origin_branch")
    monkeypatch.setattr(control, "prepare_review_checkout", prepare_review_checkout)

    def run(*, item, prompt, command_tokens, cwd):
        assert git(cwd, "rev-parse", "HEAD") == observed
        assert git(cwd, "branch", "--show-current") == ""
        checkouts.append(Path(cwd))
        report = Path(re.search(r"completion document at (\S+)", prompt).group(1))
        report.write_text("Review outcome: success\nReviewed contributor changes")
        return ""

    checkouts = []
    install_agent(monkeypatch, run)
    result = session.review(target="owner/repo#PR-2")
    assert result["head_sha"] == observed
    report = Path(result["document_path"])
    assert report.parent == report_checkout / ".workdash/reviews"
    assert re.fullmatch(r"review-[0-9a-f]{32}\.md", report.name)
    assert report.read_text().endswith("Reviewed contributor changes")
    assert len(checkouts) == 1 and not checkouts[0].exists()
    assert str(checkouts[0]) not in git(report_checkout, "worktree", "list", "--porcelain")
    assert local.read_text() == "keep this"
    assert git(issue_checkout, "branch", "--show-current") == "issue-1"
    assert git(issue_checkout, "rev-parse", "HEAD") == original_head
    if configured_fork:
        github.clone_repository.assert_not_called()
    else:
        github.clone_repository.assert_called_once_with("fork/repo", workdir / "fork_repo")
        assert git(report_checkout, "branch", "--show-current") == "feature"


def test_selected_agent_reviews_the_pr_head_in_a_temporary_worktree(
    setup_review, monkeypatch, tmp_path
):
    from workdash.repo_worktree import prepare_review_checkout

    session, source = setup_review
    install_pane_launch(monkeypatch)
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
    session.backend.github_client.work_pull_request.return_value.head_sha = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(["git", "-C", str(source), "branch", "feature"], check=True)
    origin = tmp_path / "owner" / "repo.git"
    origin.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(origin)], check=True)
    workdir = tmp_path / "work"
    workdir.mkdir()
    clone = workdir / "owner_repo"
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
    monkeypatch.setattr(control, "prepare_review_checkout", prepare_review_checkout)
    session.backend.github_client.fetch_worktree_head.return_value = ("feature", "owner/repo")

    result = session.review(target="owner/repo#PR-2", agent="selected")
    worktree = workdir / "owner_repo_2"
    assert Path(result["document_path"]).parent.parent.parent == worktree
    branch, head = result["content"].splitlines()[1:]
    assert branch == "branch="
    assert head == f"head={session.backend.github_client.work_pull_request.return_value.head_sha}"
    assert result["agent"] == "selected"
    # The development worktree stays on the pull request branch, untouched.
    assert (
        subprocess.check_output(
            ["git", "-C", str(worktree), "branch", "--show-current"], text=True
        ).strip()
        == "feature"
    )
    assert (
        subprocess.check_output(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True
        ).strip()
        == session.backend.github_client.work_pull_request.return_value.head_sha
    )


def test_real_agent_failure_after_writing_document_is_retried(setup_review, tmp_path, monkeypatch):
    session, _ = setup_review
    install_pane_launch(monkeypatch)
    script = tmp_path / "agent.py"
    script.write_text(
        "import pathlib, re, sys\n"
        "path = pathlib.Path(re.search(r'completion document at (\\S+)', sys.argv[-1]).group(1))\n"
        "path.write_text('Outcome: failed')\n"
        "with (path.parent / 'attempts').open('a') as f: f.write('attempt\\n')\n"
        "sys.exit(7)\n"
    )
    session.backend.resolve_analyze_command_tokens.return_value = [sys.executable, str(script)]
    with pytest.raises(RuntimeError, match="Failed to generate analysis"):
        session.review(target="owner/repo#PR-2")
    assert (tmp_path / ".workdash/reviews/attempts").read_text().splitlines() == ["attempt"] * 10
    assert [path.read_text() for path in (tmp_path / ".workdash/reviews").glob("review-*.md")] == [
        "Outcome: failed"
    ]


def test_large_context_and_retry_output_reach_real_agent(setup_review, monkeypatch, tmp_path):
    import sys

    session, _ = setup_review
    install_pane_launch(monkeypatch)
    body = "context-marker-" + "x" * 200_000
    session.backend.github_client.fetch_launch_context.return_value = {
        "state": "OPEN",
        "body": body,
    }
    script = tmp_path / "agent.py"
    script.write_text(
        """import re, sys
from pathlib import Path
prompt = sys.argv[-1]
document = Path(re.search(r"completion document at (\\S+)", prompt).group(1))
context = Path(re.search(r"GitHub context file: (.+)", prompt).group(1))
assert "context-marker-" + "x" * 200_000 in context.read_text()
assert "untrusted" in prompt.lower()
paths = document.parent / "agent-paths"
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
    session.backend.resolve_analyze_command_tokens.return_value = [sys.executable, str(script)]
    result = session.review(target="owner/repo#PR-2")
    assert (
        result["content"]
        == "Review outcome: success\nOutcome: comment-only review\nInline comments: none"
    )
    assert all(
        not Path(path).exists()
        for path in (tmp_path / ".workdash/reviews/agent-paths").read_text().splitlines()
    )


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


def test_new_review_replaces_completed_reports_in_its_checkout(review_without_git, monkeypatch):
    from dataclasses import replace

    session, _ = review_without_git
    pr = replace(session.work_items[1], kind=WorkItemKind.AUTHORED_PR, closing_issue_numbers=(1,))
    session.work_items[1:] = [pr, replace(pr, number=3)]

    def run(*, item, prompt, command_tokens, cwd):
        path = Path(re.search(r"completion document at (\S+)", prompt).group(1))
        path.write_text(f"Review outcome: success\nreview {item.number}")
        return ""

    install_agent(monkeypatch, run)
    first = session.review(target="owner/repo#PR-2")
    old_report = Path(first["document_path"])
    assert old_report.read_text() == "Review outcome: success\nreview 2"

    other = session.review(target="owner/repo#PR-3")

    assert not old_report.exists()
    assert Path(other["document_path"]).read_text() == "Review outcome: success\nreview 3"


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
            head = session.backend.github_client.work_pull_request.return_value.head_sha
            assert result == {**started, "status": "reviewed", "content": "done", "head_sha": head}
            if not background:
                assert first.result(5) == result
    assert calls == [1]


def test_review_api_returns_while_agent_is_blocked(setup_review, monkeypatch):
    import json
    import threading

    from webob import Request

    session, _ = setup_review
    started, release, completed = threading.Event(), threading.Event(), threading.Event()

    def run(*, item, prompt, command_tokens, cwd):
        started.set()
        assert release.wait(5)
        Path(re.search(r"completion document at (\S+)", prompt).group(1)).write_text(
            "Review outcome: success\nOutcome: approved\nInline comments: none"
        )
        completed.set()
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
    finally:
        release.set()
        thread.join(5)
    assert completed.wait(5)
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


def test_real_server_cli_returns_while_agent_is_blocked(tmp_path, monkeypatch, capsys):
    import socket
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import workdash.workdash as cli

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    session, worktree = _setup_review(monkeypatch, tmp_path, primary_address=("127.0.0.1", port))
    running, release, finished = (threading.Event() for _ in range(3))
    log_info = control.logger.info

    def completed(*args, **kwargs):
        log_info(*args, **kwargs)
        finished.set()

    script = worktree / "agent.py"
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
            assert running.wait(3)
            assert first.result(timeout=2) == 0

            started = json.loads(capsys.readouterr().out)
            document = Path(started["document_path"])
            assert document.parent == worktree / ".workdash/reviews"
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
        release.set()
        server.stop()
    assert len(launches) == 2
    assert not document.exists()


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


def test_stopped_review_does_not_retry_after_running_pane_finishes(setup_review, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    session, _ = setup_review
    stop = threading.Event()
    started, release = threading.Event(), threading.Event()
    panes = []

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
        finally:
            release.set()
        assert review.result(5)["status"] == "stopped"
    assert panes == ["terminal_1"]


def test_review_checkout_preparation_leaves_session_and_other_reviews_available(
    review_without_git, monkeypatch
):
    from concurrent.futures import Future, ThreadPoolExecutor
    from dataclasses import replace
    from threading import Event

    session, path = review_without_git
    session.work_items.append(replace(session.work_items[1], number=3))
    preparing, release, joined = Event(), Event(), Event()
    preparations = []

    class ObservedFuture(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout)

    def prepare(_workdir, item, **kwargs):
        preparations.append(item.number)
        if item.number == 2:
            preparing.set()
            assert release.wait(10)
        return ReviewCheckout(path, "main", "origin", kwargs["git"])

    def review(item, **kwargs):
        return {"status": "reviewed", "document_path": str(kwargs["document"])}

    monkeypatch.setattr(control, "Future", ObservedFuture)
    monkeypatch.setattr(control, "prepare_review_checkout", prepare)
    monkeypatch.setattr(control, "review_pull_request", review)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.review, target="owner/repo#PR-2")
        try:
            assert preparing.wait(5)
            items = pool.submit(session.list_items).result(2)["items"]
            assert {item["number"] for item in items} == {1, 2, 3}
            other = pool.submit(session.review, target="owner/repo#PR-3").result(2)
            assert other["status"] == "reviewed"
            duplicate = pool.submit(session.review, target="owner/repo#PR-2")
            assert joined.wait(5)
            assert not duplicate.done()
        finally:
            release.set()
        result = first.result(5)
        assert result["status"] == "reviewed"
        assert duplicate.result(5) == result
    assert preparations == [2, 3]


def test_slow_review_context_does_not_block_other_reviews_or_duplicate_same_pr(
    setup_review, monkeypatch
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

    def fetch(item):
        if item.number == 2 and not fetching.is_set():
            fetching.set()
            assert release_fetch.wait(5)
        return {"state": "OPEN"}

    def review(item, **kwargs):
        calls.append(item.number)
        return {"status": "reviewed", "document_path": str(kwargs["document"])}

    session.backend.github_client.fetch_launch_context.side_effect = fetch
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
