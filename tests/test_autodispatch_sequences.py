"""Bounded traces through the autodispatch worker, with no background services."""

import subprocess
from dataclasses import dataclass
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
    ],
)
@settings(derandomize=True, database=None, deadline=None)
@given(pending_polls=st.integers(min_value=1, max_value=4))
def test_merge_rechecks_readiness(prior_approval, release, pending_polls):
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch)
        issue = worker.github.add_issue("owner/repo#1")
        worker.github.ruleset_checks["owner/repo", "main"] = "unreadable"
        pr = worker.github.add_pull_request(
            "owner/repo#10",
            closes=("owner/repo#1",),
            review_decision="APPROVED" if prior_approval else None,
        )
        waiting = {"stage": "waiting", "status": "running", "current_item": "owner/repo#ISSUE-1"}
        if release == "green":
            merges = worker.expect_merge(patch, issue, pr, prior_approval=prior_approval)

        def trace():
            yield _Expectation(waiting, interim={"stage": "checking", "status": "running"})
            pr["checks"][HEAD_SHA] = [check_run("tests", None, "IN_PROGRESS")]
            for _ in range(pending_polls):
                yield _Expectation(waiting)

            if release == "new head with approval":
                pr["head"] = "c0ffee"
            elif release == "same head without approval":
                pr["review_decision"] = "REVIEW_REQUIRED"
            pr["checks"][pr["head"]] = [check_run("tests")]

            if release == "stop":
                worker.stop()
                yield _Expectation({"status": "stopped"}, terminal=True)
            elif release in {"green", "disable automerge"}:
                if release == "disable automerge":
                    assert not worker.session.toggle_automerge(worker.entry.id)
                yield _Expectation(
                    {"status": "finished", "stage": "checking"}, terminal=True, interim=waiting
                )
            else:
                yield _Expectation(
                    {"status": "failed", "error": "Pull request approval changed before merge."},
                    terminal=True,
                )

        worker.follow(trace())
        assert not worker.launches
        assert worker.reviews == (
            [] if prior_approval else [("owner/repo#PR-10", HEAD_SHA, "reviewing")]
        )
        if release == "green":
            assert merges == [HEAD_SHA]
        assert issue["state"] == ("CLOSED" if release == "green" else "OPEN")


def test_parent_after_last_child():
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch)
        worker.github.add_issue("owner/repo#1")
        child = worker.github.add_issue("owner/repo#2", parent="owner/repo#1")
        pr = worker.github.add_pull_request(
            "owner/repo#10", closes=("owner/repo#2",), review_decision="APPROVED"
        )
        merges = []

        def merge(repo, number, head):
            merges.append((repo, number, head))
            pr["state"] = "MERGED"
            child["state"] = "CLOSED"

        def wait(snap):
            if not merges:
                assert snap["stage"] in {"checking", "waiting"}, snap
                return
            assert (snap["stage"], snap["current_item"]) == ("developing", "owner/repo#ISSUE-1")
            worker.stop()

        patch.setattr(worker.session.backend.github_client, "merge_pull_request", merge)
        result = worker.run(wait)
        assert not worker.reviews
        assert merges == [("owner/repo", 10, HEAD_SHA)]
        assert worker.launches == ["owner/repo#ISSUE-1"], (
            f"After merging the last child, the worker ended {result['status']} "
            f"in {result['stage']} without dispatching the parent"
        )
        assert result["status"] == "stopped", result


def test_replacement_review_displays_reviewing():
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch)
        issue = worker.github.add_issue("owner/repo#1")
        worker.github.ruleset_checks["owner/repo", "main"] = ["tests"]
        pr = worker.github.add_pull_request("owner/repo#10", closes=("owner/repo#1",))
        replacement = "c0ffee"
        pr_id = "owner/repo#PR-10"
        merges = []

        def after_review(head):
            if head == HEAD_SHA:
                pr["checks"][head] = [check_run("tests", None, "IN_PROGRESS")]

        def wait(snap):
            if not worker.reviews:
                assert snap["stage"] == "checking", snap
                return
            assert snap["stage"] == "waiting", snap
            if pr["head"] == HEAD_SHA:
                pr["head"] = replacement
                pr["checks"][replacement] = [check_run("tests")]

        def merge(repo, number, head):
            if [(item, sha) for item, sha, _ in worker.reviews] != [
                (pr_id, HEAD_SHA),
                (pr_id, replacement),
            ]:
                pytest.fail(f"Merge before reviewing the replacement head: {worker.reviews!r}")
            merges.append((repo, number, head))
            pr["state"] = "MERGED"
            issue["state"] = "CLOSED"

        worker.after_review = after_review
        patch.setattr(worker.session.backend.github_client, "merge_pull_request", merge)
        result = worker.run(wait)
        assert result["status"] == "finished", result
        assert not worker.launches
        assert merges == [("owner/repo", 10, replacement)]
        assert worker.reviews == [(pr_id, HEAD_SHA, "reviewing"), (pr_id, replacement, "reviewing")]


@settings(derandomize=True, database=None, deadline=None)
@given(
    pane_events=st.lists(st.sampled_from(["transient gap", "activity", "idle"]), max_size=6),
    new_dependency=st.booleans(),
)
@example(pane_events=["transient gap"], new_dependency=False)
@example(pane_events=["idle"], new_dependency=False)
def test_development_survives_transient_listings_and_blocked_polls(pane_events, new_dependency):
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch, automerge=False)
        root = worker.github.add_issue("owner/repo#1")
        worker.github.add_issue("owner/repo#2")
        blocked_at = None
        listings = Mock(side_effect=lambda _: worker.panes)

        patch.setattr(autodispatch.launcher.zellij, "list_workdash_panes", listings)
        patch.setattr(worker.session.autoclose, "blocked", lambda *args: blocked_at is not None)
        patch.setattr(worker.session.autoclose, "blocked_reason", lambda *args: "agent idle")

        def trace():
            nonlocal blocked_at
            running = {"stage": "developing", "status": "running"}
            yield _Expectation(running)
            worker.github.add_pull_request("owner/repo#10", closes=("owner/repo#1",))
            for action in pane_events:
                if action == "transient gap":
                    worker.panes.clear()
                    yield _Expectation(running)
                elif action == "idle":
                    blocked_at = listings.call_count
                    worker.panes.clear()
                    yield _Expectation({"stage": "developing", "status": "blocked"})
                    assert listings.call_count == blocked_at
                    blocked_at = None
                worker.panes[:] = [{"id": 1}]
                yield _Expectation(running)
            assert not worker.reviews
            worker.panes.clear()
            if new_dependency:
                root["blocked_by"] = ("owner/repo#2",)
            yield _Expectation(
                {
                    "status": "finished",
                    "stage": "checking",
                    "outcome": "blocked by owner/repo#2" if new_dependency else None,
                },
                terminal=True,
                interim=running,
            )

        worker.follow(trace())
        assert worker.launches == ["owner/repo#ISSUE-1"]
        assert root["state"] == "OPEN"
        assert worker.reviews == (
            [] if new_dependency else [("owner/repo#PR-10", HEAD_SHA, "reviewing")]
        )


@settings(derandomize=True, database=None, deadline=None, max_examples=120)
@given(
    queue_events=st.lists(
        st.sampled_from(["hold", "release", "stop", "error"]), min_size=3, max_size=3
    ),
    ci_holds=st.integers(min_value=0, max_value=2),
    pane_events=st.lists(st.sampled_from(["transient gap", "visible", "stop"]), max_size=3),
    new_dependency=st.booleans(),
    ci_regresses=st.booleans(),
)
@example(
    queue_events=["hold", "release", "hold"],
    ci_holds=1,
    pane_events=["transient gap"],
    new_dependency=False,
    ci_regresses=False,
)
@example(
    queue_events=["hold", "hold", "release"],
    ci_holds=0,
    pane_events=[],
    new_dependency=True,
    ci_regresses=True,
)
@example(
    queue_events=["release", "hold", "hold"],
    ci_holds=0,
    pane_events=["stop"],
    new_dependency=False,
    ci_regresses=False,
)
def test_queue_and_claimed_pane_return_to_checking(
    queue_events, ci_holds, pane_events, new_dependency, ci_regresses
):
    with pytest.MonkeyPatch.context() as patch:
        worker = _Worker(patch)
        worker.github.add_issue("owner/repo#1")
        child = worker.github.add_issue("owner/repo#2", parent="owner/repo#1")
        worker.github.add_issue("owner/repo#3", parent="owner/repo#1", blocked_by=("owner/repo#2",))
        child_id = "owner/repo#ISSUE-2"
        peer = _AutodispatchSession(worker.session, child_id, None, "pi")
        peer.awaiting_item = child_id
        worker.session._autodispatch[peer.id] = peer
        worker.github.ruleset_checks["owner/repo", "main"] = "unreadable"
        queue_limit = 3
        patch.setattr(autodispatch, "_QUEUED_POLL_LIMIT", queue_limit)

        pending = check_run("tests", None, "IN_PROGRESS")
        pr = None

        def code(**kwargs):
            if kwargs["target"] == child_id and pr is None:
                return {"status": "already_running"}
            return worker._launch(**kwargs)

        patch.setattr(worker.session, "code", code)
        checkout_path = Path("/dev/null/pr-checkout")
        claimed = checkout_path.with_name("issue-checkout")
        pane = {"id": 41, "title": "code_issue-checkout", "pane_cwd": str(claimed)}
        worker.panes[:] = [{**pane, "id": 42, "title": "code_other-checkout"}]
        checkout = SimpleNamespace(path=checkout_path, claim_paths=(claimed,))
        patch.setattr(worker.session, "_select_resumed_checkout", lambda _: checkout)

        def trace():
            nonlocal pr
            stopped = _Expectation({"status": "stopped"}, terminal=True)
            queued = dict(stage="queued", status="queued", current_item=None, awaiting_item=None)
            for poll, action in enumerate(queue_events):
                yield _Expectation(dict(queued, queued_behind=child_id))
                if poll == 0:
                    pr = worker.github.add_pull_request(
                        "owner/repo#10",
                        closes=("owner/repo#2",),
                        checks={HEAD_SHA: [pending]},
                        review_decision="APPROVED",
                    )
                if action == "release":
                    peer.stop()
                    break
                if action == "stop":
                    worker.stop()
                    yield stopped
                    return
                if action == "error":
                    error = "injected lookup error"
                    worker.github.failures["ReadyIssueTree"] = failure(error)
                    yield _Expectation({"status": "failed", "error": error}, terminal=True)
                    return
            else:
                yield _Expectation(
                    {"status": "finished", "outcome": f"gave up waiting behind {child_id}"},
                    terminal=True,
                )
                return

            ci_wait = dict(
                stage="checking", status="running", awaiting_item=child_id, queued_behind=None
            )
            for _ in range(ci_holds + 1):
                yield _Expectation(ci_wait)
            if new_dependency:
                dependency = worker.github.add_issue("owner/repo#4")
                child["blocked_by"] = ("owner/repo#4",)
                blocker_id = "owner/repo#ISSUE-4"
                blocker = _AutodispatchSession(worker.session, blocker_id, None, "pi")
                blocker.awaiting_item = blocker_id
                worker.session._autodispatch[blocker.id] = blocker
                for _ in range(queue_limit):
                    yield _Expectation(dict(queued, queued_behind=blocker_id))
                dependency["state"] = "CLOSED"
                blocker.stop()
                yield _Expectation(ci_wait)
            pr["checks"][HEAD_SHA] = [check_run("tests")]
            worker.panes.append(pane)

            claimed_pane_wait = dict(
                stage="developing", status="running", current_item=child_id, pane_id=None
            )
            yield _Expectation(claimed_pane_wait, interim=ci_wait)
            for action in pane_events:
                if action == "stop":
                    worker.session.take_completed_autodispatch_items()
                    worker.stop()
                    assert worker.session.take_completed_autodispatch_items() == {child_id}
                    yield stopped
                    return
                if action == "transient gap":
                    del worker.panes[1:]
                    yield _Expectation(claimed_pane_wait)
                    worker.panes.append(pane)
                yield _Expectation(claimed_pane_wait)
            assert not worker.reviews and not worker.launches
            del worker.panes[1:]
            pr["checks"][HEAD_SHA] = [pending]
            yield _Expectation(ci_wait, interim=claimed_pane_wait)
            assert not worker.reviews and not worker.launches
            pr["checks"][HEAD_SHA] = [check_run("tests")]

            merge_wait = dict(stage="waiting", status="running", current_item=child_id)
            merges = worker.expect_merge(patch, child, pr, prior_approval=True)
            yield _Expectation(merge_wait, interim=ci_wait)
            if ci_regresses:
                pr["checks"][HEAD_SHA] = [pending]
                yield _Expectation(merge_wait)
                pr["checks"][HEAD_SHA] = [check_run("tests")]
                yield _Expectation(merge_wait)
            # Discard earlier refreshes so they cannot mask a missing merge refresh.
            worker.session.take_completed_autodispatch_items()
            next_child = dict(
                stage="developing", status="running", current_item="owner/repo#ISSUE-3"
            )
            yield _Expectation(next_child, interim=merge_wait)
            assert merges == [pr["head"]]
            assert worker.session.take_completed_autodispatch_items() == {child_id}
            worker.stop()
            yield stopped

        worker.follow(trace())
        assert not worker.reviews
        assert worker.launches == (["owner/repo#ISSUE-3"] if child["state"] == "CLOSED" else [])
        if worker.launches:
            assert worker.session.take_completed_autodispatch_items() == {"owner/repo#ISSUE-3"}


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
        self.clock = 100.0
        self.polls = 0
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
            zellij_session="test-session",
        )
        self.session.autodispatch_completed_callback = self.completions.append
        for module in (autodispatch, github_client, control):
            patch.setattr(
                module, "time", SimpleNamespace(monotonic=lambda: self.clock, sleep=_unexpected)
            )
        patch.setattr(subprocess, "run", self._gh)
        patch.setattr(control, "existing_worktree_path", lambda *args, **kwargs: None)
        patch.setattr(
            self.session,
            "_select_resumed_checkout",
            lambda target: SimpleNamespace(path=Path("/dev/null/checkout"), claim_paths=()),
        )
        patch.setattr(self.session, "code", self._launch)
        patch.setattr(self.session, "_review", self._review)
        patch.setattr(client, "merge_pull_request", _unexpected)
        patch.setattr(
            autodispatch.launcher.zellij, "list_workdash_panes", lambda session: self.panes
        )
        self.entry = _AutodispatchSession(
            self.session, "owner/repo#ISSUE-1", None, "pi", automerge=automerge
        )
        self.session._autodispatch[self.entry.id] = self.entry
        patch.setattr(self.entry.stop_event, "wait", self._wait)

    def run(self, on_wait):
        self.on_wait = on_wait
        self.entry.run()
        return self.entry.snapshot()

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

        result = self.run(on_wait)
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

    def expect_merge(self, patch, issue, pr, *, prior_approval):
        merges = []

        def merge(repo, number, head):
            snap = self.entry.snapshot()
            stage = "awaiting_merge" if prior_approval else "reviewing"
            authorized = (
                pr["review_decision"] == "APPROVED"
                if prior_approval
                else self.reviews == [("owner/repo#PR-10", head, "reviewing")]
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

    def _wait(self, seconds):
        self.polls += 1
        snap = self.entry.snapshot()
        if self.polls > 30:
            pytest.fail(f"Worker exceeded its wait budget: {snap!r}")
        self.clock += seconds
        try:
            self.on_wait(snap)
        except AssertionError as error:
            pytest.fail(str(error))
        return self.entry.stop_event.is_set()

    def _gh(self, command, *args, **kwargs):
        self.requests += 1
        if self.requests > 400:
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
        if state is None or state.state != "OPEN" or not state.head_sha:
            pytest.fail(f"Review requested without an open PR head: {item_id}")
        self.reviews.append((item_id, state.head_sha, self.entry.snapshot()["stage"]))
        if self.after_review is not None:
            self.after_review(state.head_sha)
        return {"status": "reviewed", "item_id": item_id, "head_sha": state.head_sha}

    def _launch(self, *, target, before_launch, **kwargs):
        before_launch()
        self.launches.append(target)
        self.panes[:] = [{"id": 1, "title": "coding agent"}]
        return {
            "status": "launched",
            "item_id": target,
            "pane_id": "terminal_1",
            "session": "test-session",
        }


def _unexpected(*args, **kwargs):
    pytest.fail(f"Unexpected boundary call: {args!r} {kwargs!r}")
