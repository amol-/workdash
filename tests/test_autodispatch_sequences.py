"""Bounded traces through the autodispatch worker, with no background services."""

import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from gh_work_state_fake import HEAD_SHA, FakeGitHub, check_run, failure
from workdash import autodispatch, github_client
from workdash.autodispatch import AutodispatchCompletion, _AutodispatchSession
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control import session as control
from workdash.github_client import GitHubClient
from workdash.models import WorkItemType


@pytest.mark.parametrize(
    ("prior_approval", "release"),
    [
        (True, "green"),
        (False, "green"),
        (True, "stop"),
        (False, "disable automerge"),
        (True, "new head with approval"),
        (True, "same head without approval"),
        (False, "new head"),
        (False, "new base"),
    ],
)
@settings(derandomize=True, database=None, deadline=None)
@given(pending_seconds=st.sampled_from([30, 60, 120]))
def test_merge_rechecks_readiness(prior_approval, release, pending_seconds):
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch)
        issue = worker.github.add_issue("owner/repo#1")
        worker.github.ruleset_checks["owner/repo", "main"] = (
            "unreadable" if prior_approval else ["tests"]
        )
        worker.github.ruleset_checks["owner/repo", "release"] = ["tests"]
        pr = worker.github.add_pull_request(
            "owner/repo#10",
            closes=("owner/repo#1",),
            review_decision="APPROVED" if prior_approval else None,
        )
        waiting = {"stage": "waiting", "status": "running", "current_item": "owner/repo#ISSUE-1"}
        pending = check_run("tests", None, "IN_PROGRESS")
        if not prior_approval:
            worker.after_review = lambda: pr["checks"].update({HEAD_SHA: [pending]})

        expected_reviews = (
            [] if prior_approval else [("owner/repo#PR-10", HEAD_SHA, "main", "reviewing")]
        )
        if release == "new head":
            expected_reviews.append(("owner/repo#PR-10", "c0ffee3", "main", "reviewing"))
        elif release == "new base":
            expected_reviews.append(("owner/repo#PR-10", HEAD_SHA, "release", "reviewing"))
        if release in {"green", "new head", "new base"}:
            merges = worker.expect_merge(patch, issue, pr, expected_reviews=expected_reviews)
        else:
            merges = []

        def trace():
            yield _Expectation(waiting, interim={"stage": "checking", "status": "running"})
            pr["checks"][HEAD_SHA] = [pending]
            release_at = worker.clock + pending_seconds
            while worker.clock < release_at:
                yield _Expectation(waiting)

            if release in {"new head", "new head with approval"}:
                pr["head"] = "c0ffee3"
            elif release == "new base":
                pr["base_ref"] = "release"
            elif release == "same head without approval":
                pr["review_decision"] = "REVIEW_REQUIRED"
            pr["checks"][pr["head"]] = [check_run("tests")]
            worker.after_review = None

            if release == "stop":
                worker.stop()
                yield _Expectation({"status": "stopped"}, terminal=True)
            elif release in {"new head with approval", "same head without approval"}:
                yield _Expectation(
                    {"status": "failed", "error": "Pull request approval changed before merge."},
                    terminal=True,
                )
            else:
                if release == "disable automerge":
                    assert not worker.session.toggle_automerge(worker.entry.id)
                yield _Expectation(
                    {"status": "finished", "stage": "checking"}, terminal=True, interim=waiting
                )

        worker.follow(trace())
        assert not worker.launches
        assert worker.reviews == expected_reviews
        assert merges == ([pr["head"]] if release in {"green", "new head", "new base"} else [])
        assert issue["state"] == ("CLOSED" if merges else "OPEN")


@settings(derandomize=True, database=None, deadline=None, max_examples=40)
@given(
    pane_events=st.lists(st.sampled_from(["transient gap", "blocked"]), max_size=5),
    new_dependency=st.booleans(),
)
@example(pane_events=["transient gap", "blocked"], new_dependency=False)
def test_development_survives_transient_listings_and_blocked_polls(pane_events, new_dependency):
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch, automerge=False)
        root = worker.github.add_issue("owner/repo#1")
        listings = Mock(side_effect=worker._list_panes)
        patch.setattr(autodispatch.launcher.zellij, "list_workdash_panes", listings)

        def trace():
            running = dict(stage="developing", status="running", current_item="owner/repo#ISSUE-1")
            yield _Expectation(running)
            (pane,) = worker.panes
            worker.github.add_pull_request("owner/repo#10", closes=("owner/repo#1",))
            for action in pane_events:
                worker.panes.remove(pane)
                if action == "transient gap":
                    yield _Expectation(running)
                else:
                    autoclose = worker.session.autoclose
                    pane_key = (worker.session.zellij_session, "terminal_1")
                    # The supervisor's idle detection is tested separately; use its actual
                    # registration so status and recovery still go through the supervisor.
                    autoclose._panes[pane_key].blocked = True
                    reads = listings.call_count
                    yield _Expectation(dict(running, status="blocked"))
                    assert listings.call_count == reads
                    autoclose.pane_input(*pane_key)
                worker.panes.append(pane)
                yield _Expectation(running)
            assert not worker.reviews
            worker.panes.remove(pane)
            # The first permanent miss must not advance; the second must.
            yield _Expectation(running)
            if new_dependency:
                worker.github.add_issue("owner/repo#2")
                root["blocked_by"] = ("owner/repo#2",)
                yield _Expectation(dict(running, current_item="owner/repo#ISSUE-2"))
                worker.stop()
                yield _Expectation({"status": "stopped"}, terminal=True)
            else:
                yield _Expectation({"status": "finished", "stage": "checking"}, terminal=True)

        worker.follow(trace())
        assert worker.launches == (
            ["owner/repo#ISSUE-1", "owner/repo#ISSUE-2"]
            if new_dependency
            else ["owner/repo#ISSUE-1"]
        )
        assert root["state"] == "OPEN"
        assert worker.reviews == (
            [] if new_dependency else [("owner/repo#PR-10", HEAD_SHA, "main", "reviewing")]
        )


@settings(derandomize=True, database=None, deadline=None, max_examples=40)
@given(
    release_after=st.sampled_from([300, 3600, 4 * 3600, 22 * 3600]),
    ci_delay=st.sampled_from([30, 60, 90]),
    pane_event=st.sampled_from(["close", "transient gap", "stop"]),
    new_dependency=st.booleans(),
    initially_approved=st.booleans(),
)
@example(
    release_after=3600,
    ci_delay=60,
    pane_event="transient gap",
    new_dependency=True,
    initially_approved=False,
)
@example(
    release_after=300,
    ci_delay=30,
    pane_event="stop",
    new_dependency=False,
    initially_approved=True,
)
def test_queue_and_claimed_pane_return_to_checking(
    release_after, ci_delay, pane_event, new_dependency, initially_approved
):
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch)
        worker.github.add_issue("owner/repo#1")
        child = worker.github.add_issue("owner/repo#2", parent="owner/repo#1")
        worker.github.add_issue("owner/repo#3", parent="owner/repo#1", blocked_by=("owner/repo#2",))
        child_id = "owner/repo#ISSUE-2"
        worker.github.ruleset_checks["owner/repo", "main"] = "unreadable"

        issue_path = worker.checkout.path.with_name("issue-checkout")
        worktrees = {2: issue_path}
        patch.setattr(
            control, "existing_worktree_path", lambda _, item, **kw: worktrees.get(item.number)
        )
        worker.checkout.claim_paths = (worker.checkout.path, issue_path)
        peer, issue_pane = worker.peer_working(child_id, issue_path, pane_id=40)
        claim = {"id": 41, "title": "code_pr-checkout", "pane_cwd": str(worker.checkout.path)}
        decoy = {**claim, "id": 42, "title": "code_other-checkout"}
        orphan = {**claim, "id": 43}
        closed = []

        def close_pane(session, pane_id):
            if (session, pane_id) != (worker.session.zellij_session, "terminal_43"):
                _unexpected(session, pane_id)
            worker.panes.remove(orphan)
            closed.append(pane_id)

        patch.setattr(autodispatch.launcher.zellij, "close_zellij_pane", close_pane)
        pending = check_run("tests", None, "IN_PROGRESS")

        def trace():
            stopped = _Expectation({"status": "stopped"}, terminal=True)
            queued = dict(stage="queued", status="queued", current_item=None, awaiting_item=None)
            behind_child = _Expectation(dict(queued, queued_behind=child_id))
            yield behind_child
            pr = worker.github.add_pull_request(
                "owner/repo#10",
                closes=("owner/repo#2",),
                checks={HEAD_SHA: [pending]},
                review_decision="APPROVED" if initially_approved else None,
            )
            worker.panes.remove(issue_pane)
            while worker.clock < release_after:
                yield behind_child
            assert worker.clock == release_after
            assert not worker.launches and not worker.reviews
            peer.stop()

            ci_wait = dict(
                stage="checking",
                status="running",
                awaiting_item=child_id,
                queued_behind=None,
                outcome=None,
            )
            yield _Expectation(ci_wait)
            ci_ready_at = worker.clock + ci_delay
            while worker.clock < ci_ready_at:
                yield _Expectation(ci_wait)
            if new_dependency:
                dependency = worker.github.add_issue("owner/repo#4")
                child["blocked_by"] = ("owner/repo#4",)
                blocker_id = "owner/repo#ISSUE-4"
                worktrees[4] = issue_path.with_name("blocker-checkout")
                blocker, blocker_pane = worker.peer_working(blocker_id, worktrees[4], pane_id=44)
                yield _Expectation(dict(queued, queued_behind=blocker_id))
                dependency["state"] = "CLOSED"
                blocker.stop()
                worker.panes.remove(blocker_pane)
                yield _Expectation(ci_wait)
            pr["review_decision"] = "APPROVED"
            pr["checks"][HEAD_SHA] = [check_run("tests")]
            worker.panes.extend([claim, decoy])
            worker.supervise(claim, child_id)

            claim_wait = dict(
                stage="developing", status="running", current_item=child_id, pane_id=None
            )
            yield _Expectation(claim_wait, interim=ci_wait)
            if pane_event == "stop":
                worker.session.take_completed_autodispatch_items()
                worker.stop()
                assert worker.session.take_completed_autodispatch_items() == {child_id}
                yield stopped
                return
            if pane_event == "transient gap":
                worker.panes.remove(claim)
                yield _Expectation(claim_wait)
                worker.panes.append(claim)
                yield _Expectation(claim_wait)
            assert not worker.reviews and not worker.launches
            assert not closed
            worker.panes.remove(claim)
            worker.panes.append(orphan)
            pr["checks"][HEAD_SHA] = [pending]
            yield _Expectation(ci_wait, interim=claim_wait)
            assert not worker.reviews and not worker.launches
            pr["checks"][HEAD_SHA] = [check_run("tests")]

            merges = worker.expect_merge(patch, child, pr)
            waiting = dict(stage="waiting", status="running", current_item=child_id)
            yield _Expectation(waiting, interim=ci_wait)
            assert closed == ["terminal_43"] and decoy in worker.panes
            # Discard earlier refreshes so they cannot mask a missing merge refresh.
            worker.session.take_completed_autodispatch_items()
            yield _Expectation(
                dict(stage="developing", status="running", current_item="owner/repo#ISSUE-3"),
                interim=waiting,
            )
            assert merges == [HEAD_SHA]
            assert worker.session.take_completed_autodispatch_items() == {child_id}
            worker.stop()
            yield stopped

        worker.follow(trace())
        assert not worker.reviews
        if pane_event == "stop":
            assert not worker.launches
            assert not closed and claim in worker.panes
            assert child["state"] == worker.github.pull_requests["owner/repo#10"]["state"] == "OPEN"
        else:
            assert worker.launches == ["owner/repo#ISSUE-3"]
            assert worker.session.take_completed_autodispatch_items() == {"owner/repo#ISSUE-3"}


def test_queued_session_fails_on_github_readiness_error():
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch)
        worker.github.add_issue("owner/repo#1")
        worker.github.add_issue("owner/repo#2", parent="owner/repo#1")
        child_id = "owner/repo#ISSUE-2"
        path = worker.checkout.path.with_name("issue-checkout")
        patch.setattr(
            control,
            "existing_worktree_path",
            lambda _, item, **kw: path if item.number == 2 else None,
        )
        worker.peer_working(child_id, path, pane_id=40)

        def trace():
            yield _Expectation(dict(stage="queued", status="queued", queued_behind=child_id))
            # A failed readiness refresh must not be mistaken for an empty queue.
            error = "injected lookup error"
            worker.github.failures["ReadyIssueTree"] = failure(error)
            yield _Expectation({"status": "failed", "error": error}, terminal=True)

        worker.follow(trace())
        assert not worker.launches and not worker.reviews


@pytest.fixture(scope="session", autouse=True)
def shared_zellij_server():
    """The worker tests never use the shared Zellij server or its teardown."""


@dataclass(frozen=True)
class _Expectation:
    state: dict[str, object]
    terminal: bool = False
    interim: dict[str, object] | None = None


class _Worker:
    def __init__(self, patch, *, automerge=True):
        self.clock = 0.0
        self.completions: list[AutodispatchCompletion] = []
        self.panes = []
        self.launches = []
        self.reviews = []
        self.after_review = None
        self.github = FakeGitHub(_unexpected)
        self.requests = 0
        client = GitHubClient()
        patch.delenv("WORKDASH_HOST", raising=False)
        self.session = control.WorkdashSession(
            config=WorkdashConfig(
                github_username="testuser",
                agents={"pi": AgentConfig(launch="pi", analyze="pi -p")},
            ),
            backend=SimpleNamespace(github_client=client, analysis_cache=Mock()),
            work_items=[],
            suggestion_markers={},
            zellij_session="workdash-18765",
            primary_address=("127.0.0.1", 18765),
        )
        self.session.autodispatch_completed_callback = self.completions.append
        for module in (autodispatch, github_client, control):
            patch.setattr(
                module, "time", SimpleNamespace(monotonic=lambda: self.clock, sleep=_unexpected)
            )
        patch.setattr(subprocess, "run", self._gh)
        patch.setattr(subprocess, "Popen", _unexpected)
        patch.setattr(control, "existing_worktree_path", lambda *args, **kwargs: None)
        self.checkout = SimpleNamespace(path=Path("/dev/null/pr-checkout"), claim_paths=())
        patch.setattr(control, "select_pull_request_checkout", lambda *a, **kw: self.checkout)
        patch.setattr(
            control,
            "select_existing_pull_request_checkout",
            lambda *a, **kw: (self.checkout, False),
        )
        patch.setattr(self.session, "code", self._launch)
        patch.setattr(self.session, "_review", self._review)
        patch.setattr(client, "merge_pull_request", _unexpected)
        patch.setattr(autodispatch.launcher.zellij, "close_zellij_pane", _unexpected)
        patch.setattr(autodispatch.launcher.zellij, "list_workdash_panes", self._list_panes)
        self.entry = _AutodispatchSession(
            self.session, "owner/repo#ISSUE-1", None, "pi", automerge=automerge
        )
        self.session._autodispatch[self.entry.id] = self.entry
        patch.setattr(self.entry.stop_event, "wait", self._wait)

    def follow(self, trace):
        """Advance the trace only when the worker reaches the expected state."""
        expectation = next(trace)

        def on_wait(snap):
            nonlocal expectation
            if not expectation.terminal and all(
                snap[key] == value for key, value in expectation.state.items()
            ):
                expectation = next(trace, None)
                assert expectation is not None, "Trace must end with a terminal expectation"
                return
            if expectation.interim is not None and all(
                snap[key] == value for key, value in expectation.interim.items()
            ):
                return
            pytest.fail(f"Expected {expectation!r}, got wait at {snap!r}")

        self.on_wait = on_wait
        self.entry.run()
        result = self.entry.snapshot()
        assert expectation.terminal, f"Ended at {result!r}; expected {expectation!r}"
        expected = {"outcome": None, **expectation.state}
        error = expected.pop("error", None)
        assert {key: result[key] for key in expected} == expected, result
        if error is None:
            assert result["error"] is None, result
        else:
            assert error in (result["error"] or ""), result
        if result["status"] == "stopped":
            assert not self.completions
        else:
            (completion,) = self.completions
            assert (completion.error, completion.outcome) == (result["error"], result["outcome"])

    def stop(self):
        self.session.stop_autodispatch(self.entry.id)

    def expect_merge(self, patch, issue, pr, *, expected_reviews=()):
        merges = []

        def merge(repo, number, head):
            snap = self.entry.snapshot()
            stage = "reviewing" if expected_reviews else "awaiting_merge"
            authorized = self.reviews == list(expected_reviews) and (
                bool(expected_reviews) or pr["review_decision"] == "APPROVED"
            )
            if (
                (repo, number, head) != ("owner/repo", 10, pr["head"])
                or (snap["stage"], snap["automerge"]) != (stage, True)
                or pr["checks"][head][0]["conclusion"] != "SUCCESS"
                or not authorized
                or merges
            ):
                pytest.fail(f"Unauthorized merge of {repo}#{number} at {head}: {snap!r}")
            merges.append(head)
            pr["state"] = "MERGED"
            issue["state"] = "CLOSED"

        patch.setattr(self.session.backend.github_client, "merge_pull_request", merge)
        return merges

    def peer_working(self, item_id, path, *, pane_id):
        peer = _AutodispatchSession(self.session, item_id, None, "pi")
        peer.current_item = item_id
        self.session._autodispatch[peer.id] = peer
        pane = {"id": pane_id, "title": f"code_{path.name}", "pane_cwd": str(path)}
        self.panes.append(pane)
        self.supervise(pane, item_id)
        return peer, pane

    def supervise(self, pane, target):
        self.session.autoclose.supervise(
            session=self.session.zellij_session,
            pane_id=f"terminal_{pane['id']}",
            pane_title=pane["title"],
            item=self.session.require_item(target),
            repo_path=pane["pane_cwd"],
            launched_at=datetime.now(UTC),
        )

    def _wait(self, seconds):
        snap = self.entry.snapshot()
        if seconds <= 0 or self.clock + seconds > 25 * 3600:
            pytest.fail(f"Worker exceeded its fake time budget: {snap!r}")
        try:
            self.on_wait(snap)
        except AssertionError as error:
            pytest.fail(str(error))
        if self.entry.stop_event.is_set():
            return True
        self.clock += seconds
        return False

    def _list_panes(self, session):
        if session != self.session.zellij_session:
            _unexpected(session)
        return self.panes

    def _gh(self, command, *args, **kwargs):
        self.requests += 1
        if self.requests > 2000:
            pytest.fail(f"Worker exceeded its GitHub request budget: {command!r}")
        try:
            return self.github.run(command, *args, **kwargs)
        except AssertionError as error:
            pytest.fail(str(error))

    def _review(self, *, target, **kwargs):
        """Resolve the actual PR and head without preparing an agent checkout."""
        github = self.session.backend.github_client
        item = self.session.require_item(target) if isinstance(target, str) else target.pr
        if item.item_type == WorkItemType.ISSUE:
            linked = github.linked_open_pull_request(item)
            if linked is None:
                return {"status": "nothing_to_review", "item_id": control.format_work_item_id(item)}
            item = self.session.require_item(f"{linked[0]}#PR-{linked[1]}")
        state = github.work_pull_request(
            item,
            github_username=self.session.config.github_username,
            todo_repository=self.session.config.todo_repository,
        )
        item_id = control.format_work_item_id(item)
        if state is None or state.state != "OPEN" or not state.head_sha or not state.base_ref:
            pytest.fail(f"Review requested without an open PR snapshot: {item_id}")
        self.reviews.append(
            (item_id, state.head_sha, state.base_ref, self.entry.snapshot()["stage"])
        )
        if self.after_review is not None:
            self.after_review()
        return {
            "status": "reviewed",
            "item_id": item_id,
            "head_sha": state.head_sha,
            "base_ref": state.base_ref,
        }

    def _launch(self, *, target, before_launch, **kwargs):
        before_launch()
        self.launches.append(target)
        path = self.checkout.path.with_name(target.split("#")[1])
        pane = {"id": len(self.launches), "title": f"code_{path.name}", "pane_cwd": str(path)}
        self.panes.append(pane)
        self.supervise(pane, target)
        return {
            "status": "launched",
            "item_id": target,
            "pane_id": f"terminal_{pane['id']}",
            "session": self.session.zellij_session,
        }


def _unexpected(*args, **kwargs):
    pytest.fail(f"Unexpected boundary call: {args!r} {kwargs!r}")
