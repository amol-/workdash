"""Server-owned autoclose supervision: what it sends into a pane and when it closes it."""

from __future__ import annotations

import logging
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import workdash.autoclose as autoclose_module
import workdash.control.session as control_module
from conftest import stub_session_dispatch
from gh_work_state_fake import (
    AFTER_PUSH,
    HEAD_SHA,
    OLD_HEAD_SHA,
    check_run,
    comment,
    failure,
    install_fake_github,
    review,
    thread,
)
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.session import WorkdashSession
from workdash.github_client import GitHubClient
from workdash.models import WorkItem, WorkItemKind, WorkItemType

# The fake clock steps a minute at a time.
IDLE_MINUTES = int(autoclose_module.IDLE_SECONDS // 60)
RESOLVE_MINUTES = int(autoclose_module.RESOLVE_SECONDS // 60)
# Three reminders, the first after an idle wait and each next one a re-resolution later,
# then the check that blocks the pane.
BLOCKED_MINUTES = IDLE_MINUTES + 3 * RESOLVE_MINUTES


class Supervision:
    """A real session with an autoclosed launch, its fake clock, and recorded pane actions."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.github = install_fake_github(monkeypatch)
        self.github.add_issue("owner/repo#42")
        # The launched pane exists because its pull request has work to do.
        self.github.add_pull_request(
            "owner/repo#51",
            closes=("owner/repo#42",),
            checks={HEAD_SHA: [check_run("tests", "FAILURE")]},
        )
        self.worktree = tmp_path / "worktrees" / "owner_repo_42"
        self.worktree.mkdir(parents=True)
        self.now = 0.0
        self.screen = "idle\n"
        self.sequence: list[str] = []
        self.writing = False
        self.local_work = False
        self.sent: list[tuple[str, str]] = []
        self.enters: list[str] = []
        self.enter_fails = False
        self.closed: list[str] = []
        self.panes: list[dict[str, object]] = []
        self.pane_leaves_at_decision = False
        self.unpublished_checks: list[tuple[str, str]] = []

        def unpublished(worktree: str, head_sha: str) -> bool:
            self.unpublished_checks.append((worktree, head_sha))
            return self.local_work

        monkeypatch.setattr(autoclose_module.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(
            autoclose_module.launcher.zellij,
            "load_zellij_panes",
            lambda _session: [dict(p) for p in self.panes],
        )
        monkeypatch.setattr(autoclose_module.launcher.zellij, "dump_zellij_pane", self._dump)
        monkeypatch.setattr(autoclose_module.launcher.zellij, "send_zellij_pane_input", self._type)
        monkeypatch.setattr(
            autoclose_module.launcher.zellij, "press_zellij_pane_enter", self._press_enter
        )
        monkeypatch.setattr(autoclose_module.launcher.zellij, "close_zellij_pane", self._close)
        self._answer_work_state = GitHubClient().work_pull_request

        monkeypatch.setattr(
            control_module.launcher.zellij, "load_zellij_panes", lambda _session: list(self.panes)
        )
        monkeypatch.setattr(
            control_module, "existing_worktree_path", lambda _wd, _item, **kwargs: None
        )
        monkeypatch.setattr(
            control_module, "ensure_worktree", lambda *_args, **_kwargs: str(self.worktree)
        )
        monkeypatch.setattr(
            "workdash.github_client.GitHubClient.fetch_worktree_head",
            lambda self, item: ("pr-branch", item.repo),
        )
        monkeypatch.setattr(
            control_module,
            "GitHelper",
            lambda: SimpleNamespace(
                branch_tracks_repository=lambda *_: True,
                find_worktree_for_branch=lambda *_: None,
                has_unpublished_work=unpublished,
            ),
        )
        monkeypatch.setattr(control_module, "get_merge_base", lambda _path, **kwargs: None)
        self.prepare = MagicMock(return_value="PROMPT")
        monkeypatch.setattr(control_module, "prepare_launch_agent_prompt", self.prepare)
        monkeypatch.setattr(control_module.agent_execution.executor, "launch", self._launch)
        monkeypatch.setattr(control_module, "_LAUNCH_VISIBILITY_INTERVAL_SECONDS", 0)

        self.session = WorkdashSession(
            config=WorkdashConfig(
                github_username="testuser",
                agents={"pi": AgentConfig(launch="pi")},
                workdir=str(tmp_path),
                todo_repository="testuser/todos",
            ),
            backend=MagicMock(github_client=GitHubClient()),
            work_items=[
                _item(WorkItemKind.ASSIGNED_ISSUE, WorkItemType.ISSUE, 42),
                _item(WorkItemKind.TRACKED_PR, WorkItemType.PR, 52),
            ],
            suggestion_markers={},
            zellij_session="workdash-main",
            primary_address=("127.0.0.1", 18765),
        )

        monkeypatch.setattr(
            self.session.backend.github_client, "work_pull_request", self._work_state
        )

    def launch(self, target: str = "owner/repo#ISSUE-42", **flags: bool) -> dict[str, object]:
        return self.session.code(target=target, agent="pi", autostart=True, **flags)

    def poll(self, minutes: int = 1) -> None:
        """Advance the fake clock a minute at a time, checking the panes after each."""

        for _ in range(minutes):
            self.now += 60.0
            self.session.autoclose.poll_once()

    def _create_agent_pane(self, repo_path: str) -> None:
        self.panes.append(
            {"id": 21, "title": f"code_{Path(repo_path).name}", "pane_cwd": repo_path}
        )

    def _launch(
        self, repo_path, _prompt, agent_command_tokens=None, *, zellij_session=None, group=None
    ):
        self._create_agent_pane(repo_path)
        return SimpleNamespace(
            session=zellij_session,
            pane_id="terminal_21",
            pane_title=f"code_{Path(repo_path).name}",
            cwd=repo_path,
        )

    def _dump(self, _session: str, _pane_id: str, *, full: bool = False) -> str:
        if self.sequence:
            return self.sequence.pop(0)
        return f"working at {self.now}\n" if self.writing else self.screen

    def _type(self, _session: str, pane_id: str, data: str, *, raw: bool = False) -> None:
        self.sent.append((pane_id, data))
        self.screen += data

    def _press_enter(self, _session: str, pane_id: str) -> None:
        self.enters.append(pane_id)
        if self.enter_fails:
            raise RuntimeError("Zellij is unavailable")

    def _close(self, _session: str, pane_id: str) -> None:
        self.closed.append(pane_id)
        self.panes = [pane for pane in self.panes if f"terminal_{pane['id']}" != pane_id]

    def _work_state(self, *args, **kwargs):
        state = self._answer_work_state(*args, **kwargs)
        if self.pane_leaves_at_decision and self.now >= autoclose_module.IDLE_SECONDS:
            # The pane is gone between the check that decided and the action itself.
            self.pane_leaves_at_decision = False
            self.panes = []
        return state


def _item(kind: WorkItemKind, item_type: WorkItemType, number: int) -> WorkItem:
    created_at = datetime(2026, 2, 1, tzinfo=UTC)
    return WorkItem(
        kind=kind,
        item_type=item_type,
        repo="owner/repo",
        number=number,
        title=f"Work {number}",
        created_at=created_at,
        updated_at=created_at,
        url=f"https://github.com/owner/repo/{'pull' if item_type is WorkItemType.PR else 'issues'}/{number}",
    )


def failing_head(supervision: Supervision, head: str = HEAD_SHA) -> None:
    """Make the supervised pull request fail its `tests` check on ``head``."""

    supervision.github.pull_requests["owner/repo#51"].update(
        {"head": head, "checks": {head: [check_run("tests", "FAILURE")]}}
    )


def finished_work(supervision: Supervision) -> None:
    """Let the supervised pull request pass its `tests` check, so only review waits."""

    supervision.github.pull_requests["owner/repo#51"].update(
        {"checks": {HEAD_SHA: [check_run("tests")]}}
    )


@pytest.mark.parametrize("already_running", [False, True], ids=["new-pane", "running-pane"])
def test_code_does_not_supervise_without_a_new_autoclosed_pane(
    monkeypatch, tmp_path, already_running
):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    if already_running:
        supervision._create_agent_pane(str(supervision.worktree))
        monkeypatch.setattr(
            control_module, "existing_worktree_path", lambda *_, **_kwargs: supervision.worktree
        )
        result = supervision.launch(autoclose=True)
        assert result["status"] == "already_running"
        assert result["autoclose_enabled"] is False
    else:
        result = supervision.launch()
        assert result["status"] == "launched"
        assert "autoclose_enabled" not in result

    supervision.poll(IDLE_MINUTES)

    assert supervision.sent == []
    assert supervision.closed == []


def test_plugin_with_same_id_does_not_stop_supervision(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.panes.insert(0, {"id": 21, "title": "status", "is_plugin": True})

    supervision.poll(IDLE_MINUTES)

    assert supervision.sent[-1][0] == "terminal_21"


def test_awaiting_launch_carries_publishing_rules_and_a_failing_ci_nudges_it(
    monkeypatch, tmp_path
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests["owner/repo#51"]["checks"] = {
        HEAD_SHA: [check_run("tests", None, status="IN_PROGRESS")]
    }
    launch = MagicMock(side_effect=supervision._launch)
    monkeypatch.setattr(control_module.agent_execution.executor, "launch", launch)

    supervision.launch(autoclose=True)
    assert supervision.prepare.call_args.kwargs["work_action"] == "awaiting_ci"
    supervision.poll(IDLE_MINUTES)
    assert not supervision.sent

    failing_head(supervision)
    supervision.poll(RESOLVE_MINUTES)
    instruction = supervision.sent[-1][1]
    assert "has failing checks: tests" in instruction
    assert "Commit and push are explicitly requested and permitted" in instruction
    assert "--add-assignee" not in instruction
    assert "Make reasonable engineering decisions and continue" in instruction
    assert "make the decision yourself" in instruction
    assert "satisfies the requirements" in instruction
    assert "Prefer simple, robust solutions over perfect ones" in instruction


def test_the_worker_waits_30_seconds_between_checks(monkeypatch) -> None:
    supervisor = autoclose_module.AutocloseSupervisor(
        config=WorkdashConfig(), lock=threading.RLock(), git=MagicMock()
    )
    waits: list[float] = []
    checks: list[bool] = []

    class StopsOnItsThirdWait:
        def wait(self, timeout: float) -> bool:
            waits.append(timeout)
            return len(waits) == 3

    monkeypatch.setattr(supervisor, "_stopped", StopsOnItsThirdWait())
    monkeypatch.setattr(supervisor, "poll_once", lambda: checks.append(True))

    supervisor._run()

    assert waits == [30.0, 30.0, 30.0]
    assert checks == [True, True]


def test_finding_the_pull_request_of_work_without_one_runs_every_five_minutes(
    monkeypatch, tmp_path
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.writing = True

    supervision.poll()
    supervision.github.operations.clear()
    supervision.poll(RESOLVE_MINUTES - 1)
    assert supervision.github.operations == []

    supervision.poll()
    assert supervision.github.operations


def test_discovery_remains_five_minutes_with_30_second_polls(monkeypatch, tmp_path) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.writing = True
    supervision.now = 30
    supervision.session.autoclose.poll_once()
    supervision.github.operations.clear()
    for _ in range(int(autoclose_module.RESOLVE_SECONDS // 30) - 1):
        supervision.now += 30
        supervision.session.autoclose.poll_once()
    assert supervision.github.operations == []
    supervision.now += 30
    supervision.session.autoclose.poll_once()
    assert supervision.github.operations


def test_a_known_pull_request_is_only_asked_for_its_state_on_each_check(
    monkeypatch, tmp_path
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.writing = True
    supervision.poll()

    supervision.github.operations.clear()
    supervision.poll(5)
    assert supervision.github.operations == ["PullRequestStates"] * 5


def test_replacing_session_git_changes_the_unpublished_work_check(monkeypatch, tmp_path) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    finished_work(supervision)
    replacement = MagicMock()
    replacement.has_unpublished_work.return_value = True
    supervision.session.git = replacement
    assert supervision.session.__dict__["_git"] is replacement

    supervision.poll(IDLE_MINUTES)

    replacement.has_unpublished_work.assert_called_once_with(str(supervision.worktree), HEAD_SHA)
    assert supervision.closed == []


def test_an_idle_pane_resolves_its_work_state_every_five_minutes(
    monkeypatch, tmp_path, caplog
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.local_work = True
    caplog.set_level(logging.INFO, logger=autoclose_module.logger.name)
    supervision.launch(autoclose=True)
    finished_work(supervision)

    # Finished work held open by unpublished files is decided again every five minutes, so
    # the checks between them only ask the known pull request for its state.
    supervision.poll(IDLE_MINUTES)
    # The worktree and the head GitHub reported are what the unpublished work is judged against.
    assert supervision.unpublished_checks == [(str(supervision.worktree), HEAD_SHA)]
    assert len(supervision.sent) == 1
    assert supervision.closed == []
    assert "unpublished work" in caplog.text
    supervision.github.operations.clear()
    supervision.poll(RESOLVE_MINUTES - 1)
    assert supervision.github.operations == ["PullRequestStates"] * (RESOLVE_MINUTES - 1)

    supervision.poll()
    assert "ReadyPullRequests" in supervision.github.operations


def test_issue_with_someone_elses_new_pull_request_is_not_reminded_or_blocked(
    monkeypatch, tmp_path
):
    supervision = Supervision(monkeypatch, tmp_path)
    del supervision.github.pull_requests["owner/repo#51"]
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES)
    assert len(supervision.sent) == 1

    supervision.github.add_pull_request("owner/repo#52", closes=("owner/repo#42",), author="other")
    supervision.poll(BLOCKED_MINUTES)
    assert len(supervision.sent) == 1
    assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    assert not supervision.closed


def test_someone_elses_pull_request_is_only_closed_on_merge(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    pull_request = supervision.github.add_pull_request(
        "owner/repo#52", author="other", checks={HEAD_SHA: [check_run("tests", "FAILURE")]}
    )
    supervision.launch("owner/repo#CHECK-52", autoclose=True)
    supervision.poll(IDLE_MINUTES)
    assert not supervision.sent
    assert not supervision.closed

    pull_request.update(state="MERGED", merged=datetime.now(UTC).isoformat())
    supervision.poll()
    assert supervision.closed == ["terminal_21"]
    assert not supervision.sent


def test_a_pull_request_that_merged_before_the_launch_does_not_close_the_pane(
    monkeypatch, tmp_path
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    merged_at = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    # The issue already has the user's merged pull request, which is not this pane's work.
    supervision.github.pull_requests["owner/repo#51"].update(
        {"state": "MERGED", "merged": merged_at}
    )
    supervision.launch(autoclose=True)
    # A comment after the launch makes the pull request look newer, but it merged long before.
    supervision.github.pull_requests["owner/repo#51"]["updated"] = datetime.now(UTC).isoformat()

    for attempt in range(3):
        supervision.poll(RESOLVE_MINUTES)
        assert len(supervision.sent) == attempt + 1
        assert "Continue the assigned issue" in supervision.sent[-1][1]
        assert supervision.enters == ["terminal_21"] * (attempt + 1)
        assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 3
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    assert not supervision.closed


@pytest.mark.parametrize("target", ["owner/repo#ISSUE-42", "owner/repo#PR-51"])
@pytest.mark.parametrize("seconds_after_launch", [-1, 0, 1])
@pytest.mark.parametrize("known_before_merge", [False, True])
def test_merge_second_relative_to_launch(
    monkeypatch, tmp_path, target, seconds_after_launch, known_before_merge
):
    launched_at = datetime(2025, 1, 1, 12, 0, 0, 500000, tzinfo=UTC)

    class LaunchClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return launched_at

    monkeypatch.setattr(control_module, "datetime", LaunchClock)
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(target, autoclose=True)
    if known_before_merge:
        supervision.poll()
    merged_at = launched_at.replace(microsecond=0) + timedelta(seconds=seconds_after_launch)
    supervision.github.pull_requests["owner/repo#51"].update(
        state="MERGED", merged=merged_at.isoformat().replace("+00:00", "Z")
    )

    supervision.poll()

    assert supervision.closed == (["terminal_21"] if seconds_after_launch > 0 else [])


@pytest.mark.parametrize("target", ["owner/repo#ISSUE-42", "owner/repo#PR-51"])
def test_merge_during_pane_startup_closes_pane(monkeypatch, tmp_path, target):
    now = [datetime(2025, 1, 1, 12, 0, tzinfo=UTC)]

    class LaunchClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(control_module, "datetime", LaunchClock)
    supervision = Supervision(monkeypatch, tmp_path)
    launch = supervision._launch

    def launch_during_merge(*args, **kwargs):
        result = launch(*args, **kwargs)
        now[0] += timedelta(seconds=1)
        supervision.github.pull_requests["owner/repo#51"].update(
            state="MERGED", merged=now[0].isoformat()
        )
        now[0] += timedelta(seconds=1)
        return result

    monkeypatch.setattr(control_module.agent_execution.executor, "launch", launch_during_merge)
    supervision.launch(target, autoclose=True)
    supervision.poll()

    assert supervision.closed == ["terminal_21"]


def test_explicit_pull_request_merge_closes_without_detailed_lookup(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch("owner/repo#PR-51", autoclose=True)
    supervision.github.pull_requests["owner/repo#51"].update(
        state="MERGED", merged=datetime.now(UTC).isoformat()
    )
    monkeypatch.setattr(
        supervision.session.backend.github_client,
        "work_pull_request",
        MagicMock(side_effect=RuntimeError("work lookup unavailable")),
    )

    supervision.poll()

    assert supervision.closed == ["terminal_21"]


@pytest.mark.parametrize("old_merge", [False, True], ids=["no-previous-pr", "reopened-issue"])
def test_work_that_merges_inside_the_discovery_gap_closes_its_pane(
    monkeypatch, tmp_path, old_merge
):
    supervision = Supervision(monkeypatch, tmp_path)
    if old_merge:
        supervision.github.pull_requests["owner/repo#51"].update(
            state="MERGED", merged=(datetime.now(UTC) - timedelta(hours=1)).isoformat()
        )
    else:
        supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)

    # The first check finds no current pull request; discovery waits five minutes.
    supervision.poll()
    assert not supervision.closed
    supervision.github.add_pull_request(
        "owner/repo#52" if old_merge else "owner/repo#51",
        closes=("owner/repo#42",),
        state="MERGED",
        merged=datetime.now(UTC).isoformat(),
    )
    supervision.poll(RESOLVE_MINUTES)

    assert supervision.closed == ["terminal_21"]
    assert supervision.sent == []


def test_a_message_resets_the_timer_and_unchanged_work_is_never_messaged_twice(
    monkeypatch, tmp_path
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES - 1)
    assert supervision.sent == []

    supervision.poll()
    [(pane_id, _)] = supervision.sent
    assert pane_id == "terminal_21"
    assert supervision.enters == [pane_id]

    # A new head a minute later is new work, but the message restarted the wait: it is
    # instructed only once the work state is resolved again, five minutes after that message.
    failing_head(supervision, head=OLD_HEAD_SHA)
    supervision.poll()
    assert len(supervision.sent) == 1
    supervision.poll(RESOLVE_MINUTES - 2)
    assert len(supervision.sent) == 1
    supervision.poll()
    assert len(supervision.sent) == 2
    assert OLD_HEAD_SHA in supervision.sent[1][1]

    # The same work is never messaged twice, however long the pane stays idle.
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 2


def test_a_new_failing_check_or_another_review_is_messaged_again(monkeypatch, tmp_path) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES)
    assert len(supervision.sent) == 1

    # A check that newly failed keeps the action at fix_ci but is a new state.
    supervision.github.pull_requests["owner/repo#51"]["checks"][HEAD_SHA].append(
        check_run("lint", "FAILURE")
    )
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 2
    assert "lint" in supervision.sent[1][1]

    # So is a review joining the feedback the pane was already told to address.
    supervision.github.pull_requests["owner/repo#51"]["reviews"].append(
        review("reviewer", "CHANGES_REQUESTED", created=AFTER_PUSH)
    )
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 3
    supervision.github.pull_requests["owner/repo#51"]["threads"].append(
        thread(comment("reviewer", created=AFTER_PUSH))
    )
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 4


def test_an_idle_pane_is_told_to_resolve_merge_conflicts(monkeypatch, tmp_path, caplog):
    supervision = Supervision(monkeypatch, tmp_path)
    caplog.set_level(logging.INFO, logger=autoclose_module.logger.name)
    supervision.github.pull_requests["owner/repo#51"]["mergeable"] = "CONFLICTING"
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES)

    [(pane_id, instruction)] = supervision.sent
    assert pane_id == "terminal_21"
    assert "cannot merge cleanly into main" in instruction
    assert supervision.enters == [pane_id]
    assert (
        "Sent the autoclose instruction to pane terminal_21: action=fix_merge_conflicts"
        in caplog.text
    )


def test_base_and_mergeability_changes_prompt_another_instruction(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    pull_request = supervision.github.pull_requests["owner/repo#51"]
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES)
    [(pane_id, instruction)] = supervision.sent
    assert pane_id == "terminal_21"
    assert "has failing checks: tests" in instruction
    assert "fix the underlying problems" in instruction

    pull_request["base_sha"] = "base2"
    supervision.poll(RESOLVE_MINUTES)
    assert supervision.sent == [(pane_id, instruction)] * 2

    pull_request["mergeable"] = "UNKNOWN"
    supervision.poll(RESOLVE_MINUTES)
    assert supervision.sent == [(pane_id, instruction)] * 3

    pull_request["mergeable"] = "CONFLICTING"
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 4
    assert supervision.sent[-1][0] == pane_id
    assert supervision.sent[-1][1] != instruction
    assert "cannot merge cleanly into main" in supervision.sent[-1][1]
    assert "resolve the conflicting files" in supervision.sent[-1][1]
    assert supervision.enters == [pane_id] * 4


def test_pane_content_change_restarts_the_idle_window(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES - 1)

    supervision.screen += " "
    supervision.poll()
    assert supervision.sent == []
    supervision.poll(IDLE_MINUTES - 1)
    assert supervision.sent == []

    supervision.poll()
    [(pane_id, instruction)] = supervision.sent
    assert pane_id == "terminal_21"
    assert "has failing checks: tests" in instruction
    assert "fix the underlying problems" in instruction
    assert supervision.enters == [pane_id]


def test_a_screen_that_changes_after_the_idle_check_cancels_the_message(
    monkeypatch, tmp_path, caplog
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    caplog.set_level(logging.INFO, logger=autoclose_module.logger.name)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES - 1)

    # The recheck immediately before sending sees the agent writing again.
    supervision.sequence = ["idle\n", "a new line\n"]
    supervision.poll()
    assert supervision.sent == []
    assert "Postponed the autoclose instruction for pane terminal_21" in caplog.text

    supervision.screen = "a new line\n"  # the agent goes quiet on what it printed
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 1


@pytest.mark.parametrize("unfinished", ["running-checks", "unknown-mergeability"])
def test_unfinished_pull_request_leaves_its_pane_open(monkeypatch, tmp_path, unfinished):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    # The launched work is done, but GitHub cannot yet confirm it as finished.
    finished_work(supervision)
    pull_request = supervision.github.pull_requests["owner/repo#51"]
    if unfinished == "running-checks":
        pull_request["checks"] = {HEAD_SHA: [check_run("tests", None, status="IN_PROGRESS")]}
    else:
        pull_request["mergeable"] = "UNKNOWN"

    supervision.poll(IDLE_MINUTES)

    assert supervision.sent == []
    assert supervision.closed == []


def test_finished_work_without_checks_closes_its_pane(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.github.pull_requests["owner/repo#51"]["checks"] = {}
    supervision.poll(IDLE_MINUTES - 1)
    assert not supervision.closed
    supervision.poll()
    assert not supervision.closed
    supervision.poll()
    assert supervision.closed == ["terminal_21"]


def test_finished_work_is_not_closed_while_its_screen_changes(monkeypatch, tmp_path) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    finished_work(supervision)
    supervision.poll(IDLE_MINUTES - 1)

    # The recheck immediately before closing sees the agent writing again.
    supervision.sequence = ["idle\n", "still working\n"]
    supervision.poll()
    assert supervision.closed == []

    supervision.screen = "still working\n"  # the agent goes quiet on what it printed
    supervision.poll(RESOLVE_MINUTES)
    assert supervision.closed == ["terminal_21"]


def test_a_pane_is_dropped_even_if_its_original_identity_returns(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    [pane] = supervision.panes
    original_title = pane["title"]
    pane["title"] = "another program"
    supervision.poll(IDLE_MINUTES)
    assert not supervision.sent
    assert not supervision.closed

    pane["title"] = original_title
    supervision.poll(IDLE_MINUTES)
    assert not supervision.sent
    assert not supervision.closed


def test_a_pull_request_closed_without_merging_leaves_its_pane_for_review(
    monkeypatch, tmp_path, caplog
):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.github.pull_requests["owner/repo#51"]["state"] = "CLOSED"
    with caplog.at_level(logging.INFO, logger=autoclose_module.logger.name):
        supervision.poll(IDLE_MINUTES)
    assert not supervision.sent
    assert not supervision.closed
    assert (
        "Pane terminal_21 needs review: its pull request was closed without merging" in caplog.text
    )


def test_a_taking_over_launch_respects_a_pane_released_for_review(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.github.pull_requests["owner/repo#51"]["state"] = "CLOSED"
    supervision.poll(IDLE_MINUTES)
    assert not supervision.closed

    result = supervision.launch(autoclose=True, take_over=True)

    assert (result["status"], result["pane_id"]) == ("already_running", "terminal_21")
    assert supervision.closed == []
    assert [pane["id"] for pane in supervision.panes] == [21]


def test_an_instruction_is_not_typed_into_a_pane_that_left_before_the_action(
    monkeypatch, tmp_path
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    supervision.pane_leaves_at_decision = True

    supervision.poll(IDLE_MINUTES)

    assert (supervision.sent, supervision.enters, supervision.closed) == ([], [], [])


def test_finished_work_is_not_closed_when_the_pane_left_before_the_action(
    monkeypatch, tmp_path
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    finished_work(supervision)
    supervision.pane_leaves_at_decision = True

    supervision.poll(IDLE_MINUTES)

    assert (supervision.sent, supervision.enters, supervision.closed) == ([], [], [])


def test_an_instruction_whose_enter_failed_is_not_typed_again(
    monkeypatch, tmp_path, caplog
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    caplog.set_level(logging.INFO, logger=autoclose_module.logger.name)
    failing_head(supervision)
    supervision.enter_fails = True
    supervision.launch(autoclose=True)

    supervision.poll(IDLE_MINUTES)
    assert len(supervision.sent) == 1
    assert "Sent the autoclose instruction to pane terminal_21: action=fix_ci" in caplog.text

    # The text reached the pane, so the next check only submits it.
    supervision.enter_fails = False
    supervision.poll(3)
    assert (len(supervision.sent), supervision.enters) == (1, ["terminal_21"] * 2)
    assert "Submitted the autoclose instruction for pane terminal_21: action=fix_ci" in caplog.text


def test_a_submit_is_not_repeated_into_a_prompt_that_since_appeared(
    monkeypatch, tmp_path, caplog
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    caplog.set_level(logging.INFO, logger=autoclose_module.logger.name)
    failing_head(supervision)
    supervision.enter_fails = True
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES)

    # The agent answered on its own, so its Enter would land on whatever it now asks.
    supervision.enter_fails = False
    supervision.screen = "Overwrite the branch? [y/N]"
    supervision.poll()
    assert supervision.enters == ["terminal_21"]

    # The abandoned instruction is not typed again either.
    supervision.poll(RESOLVE_MINUTES)
    assert (len(supervision.sent), len(supervision.enters)) == (1, 1)
    assert "Dropped the autoclose instruction for pane terminal_21" in caplog.text


def test_a_failed_github_lookup_backs_off_and_never_touches_the_pane(monkeypatch, tmp_path) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    supervision.github.failures["PullRequestStates"] = failure("HTTP 502: Bad Gateway")

    supervision.poll()
    assert (supervision.sent, supervision.closed) == ([], [])

    # Two minutes of backoff after the first failure, then five after the second.
    supervision.github.operations.clear()
    supervision.poll()
    assert supervision.github.operations == []
    supervision.poll()
    supervision.github.operations.clear()
    supervision.poll(4)
    assert supervision.github.operations == []

    del supervision.github.failures["PullRequestStates"]
    supervision.poll(8)
    assert len(supervision.sent) == 1


def test_a_stall_is_reported_once_and_a_new_one_after_a_recovery(
    monkeypatch, tmp_path, caplog
) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    supervision.github.failures["PullRequestStates"] = failure("HTTP 502: Bad Gateway")
    caplog.set_level(logging.WARNING, logger=autoclose_module.logger.name)

    # An hour of failures reaches the longest retry and keeps failing there.
    supervision.poll(60)
    assert caplog.text.count("is stalled") == 1

    # A check that succeeds ends the outage, so the next one is reported on its own.
    del supervision.github.failures["PullRequestStates"]
    supervision.poll(30)
    supervision.github.failures["PullRequestStates"] = failure("HTTP 502: Bad Gateway")
    supervision.poll(60)

    assert caplog.text.count("is stalled") == 2


def test_a_stopped_supervisor_acts_on_no_pane(monkeypatch, tmp_path) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)

    # The control server stops the worker when it shuts down.
    supervision.session.autoclose.stop()
    supervision.poll(IDLE_MINUTES)

    assert (supervision.sent, supervision.closed) == ([], [])


def test_github_is_read_outside_the_session_lock(monkeypatch, tmp_path) -> None:
    supervision = Supervision(monkeypatch, tmp_path)
    failing_head(supervision)
    supervision.launch(autoclose=True)
    lock_states: list[bool] = []
    run_github = supervision.github.run

    def spy(command, *args, **kwargs):
        lock_states.append(supervision.session._lock._is_owned())
        return run_github(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    supervision.poll(IDLE_MINUTES)

    assert lock_states and not any(lock_states)


@pytest.mark.parametrize("change", [" ", "\n", "\x1b[32m"])
def test_blocked_pane_content_change_resumes_supervision(monkeypatch, tmp_path, change):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")

    supervision.screen += change
    supervision.poll()
    assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 4


def test_blocked_pane_recovers_during_github_backoff(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")

    lookup = MagicMock(side_effect=RuntimeError("GitHub unavailable"))
    monkeypatch.setattr(supervision.session.backend.github_client, "work_pull_request", lookup)
    # A blocked pane is still asked about, so its next discovery meets the failing lookup.
    supervision.poll(RESOLVE_MINUTES)
    assert lookup.call_count == 1
    supervision.screen += "resumed"
    supervision.poll()
    assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    assert lookup.call_count == 1
    assert len(supervision.sent) == 3
    assert not supervision.closed

    monkeypatch.setattr(
        supervision.session.backend.github_client, "work_pull_request", supervision._work_state
    )
    supervision.poll(IDLE_MINUTES - 1)
    assert len(supervision.sent) == 3
    supervision.poll()
    assert len(supervision.sent) == 4


def test_stop_during_blocked_pane_recovery_keeps_pane_open(monkeypatch, tmp_path):
    from workdash.autodispatch import _AutodispatchSession

    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    activity = _AutodispatchSession(supervision.session, "owner/repo", None, "pi")
    activity.pane = ("workdash-main", "terminal_21")
    supervision.session._autodispatch[activity.id] = activity
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autoclose.blocked(*activity.pane)
    supervision.screen += "resumed"

    observed = threading.Event()
    resume = threading.Event()
    stopped = threading.Event()

    def dump(*args, **kwargs):
        screen = supervision._dump(*args, **kwargs)
        observed.set()
        assert resume.wait(2)
        return screen

    monkeypatch.setattr(autoclose_module.launcher.zellij, "dump_zellij_pane", dump)

    def stop():
        supervision.session.stop_autodispatch(activity.id)
        stopped.set()

    polling = threading.Thread(target=supervision.poll)
    stopping = threading.Thread(target=stop)
    polling.start()
    try:
        assert observed.wait(2)
        stopping.start()
        assert not stopped.wait(0.2)
    finally:
        resume.set()
        polling.join(2)
        if stopping.ident is not None:
            stopping.join(2)
    assert stopped.is_set()
    assert not supervision.closed
    assert not supervision.session.autoclose.blocked(*activity.pane)


def test_no_pull_request_blocks_after_three_full_windows_and_input_resumes(monkeypatch, tmp_path):
    from workdash.autodispatch import _AutodispatchSession

    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    launch = MagicMock(side_effect=supervision._launch)
    monkeypatch.setattr(control_module.agent_execution.executor, "launch", launch)
    supervision.launch(autoclose=True)
    activity = _AutodispatchSession(supervision.session, "owner/repo", None, "pi")
    activity.pane = ("workdash-main", "terminal_21")
    supervision.session._autodispatch[activity.id] = activity

    from workdash.work_instruction import render_autonomous_work_instruction

    instruction = render_autonomous_work_instruction("implement", supervision.session.work_items[0])
    assert "AUTOSTART: ACT, PUBLISH AND VERIFY" in instruction
    assert "Make reasonable engineering decisions and continue" in instruction
    assert "make the decision yourself" in instruction
    assert "satisfies the requirements" in instruction
    assert "Prefer simple, robust solutions over perfect ones" in instruction
    reminder = ("terminal_21", instruction)
    for attempt in range(3):
        supervision.poll((IDLE_MINUTES if attempt == 0 else RESOLVE_MINUTES) - 1)
        assert supervision.sent == [reminder] * attempt
        supervision.poll()
        assert supervision.sent == [reminder] * (attempt + 1)
        assert supervision.enters == ["terminal_21"] * (attempt + 1)
    supervision.poll(RESOLVE_MINUTES - 1)
    assert supervision.session.autodispatch_sessions()[0]["status"] == "running"
    supervision.poll()
    assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"
    assert supervision.sent == [reminder] * 3
    assert not supervision.closed

    supervision.session.pane_send(pane_id="terminal_21", data="continue")
    supervision.poll()
    assert supervision.session.autodispatch_sessions()[0]["status"] == "running"
    sent_after_input = [reminder] * 3 + [("terminal_21", "continue")]
    assert supervision.sent == sent_after_input
    supervision.poll(RESOLVE_MINUTES - 2)
    assert supervision.sent == sent_after_input
    supervision.poll()
    assert supervision.sent == sent_after_input + [reminder]
    assert supervision.enters == ["terminal_21"] * 4
    supervision.poll(3 * RESOLVE_MINUTES)
    assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"
    supervision.screen = "new agent output"
    supervision.poll()
    assert supervision.session.autodispatch_sessions()[0]["status"] == "running"
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 8
    supervision.poll(3 * RESOLVE_MINUTES)
    assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"


@pytest.mark.parametrize("raw", [True, False])
@pytest.mark.parametrize("fails", [True, False])
def test_blocked_input_with_unchanged_screen(monkeypatch, tmp_path, raw, fails):
    from workdash.autodispatch import _AutodispatchSession

    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    activity = _AutodispatchSession(supervision.session, "owner/repo", None, "pi")
    activity.pane = ("workdash-main", "terminal_21")
    supervision.session._autodispatch[activity.id] = activity
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"

    send = MagicMock(side_effect=RuntimeError("send failed") if fails else None)
    monkeypatch.setattr(control_module.launcher.zellij, "send_zellij_pane_input", send)
    if fails:
        with pytest.raises(RuntimeError, match="send failed"):
            supervision.session.pane_send(pane_id="terminal_21", data="continue", raw=raw)
        assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"
    else:
        supervision.session.pane_send(pane_id="terminal_21", data="continue", raw=raw)
        assert supervision.session.autodispatch_sessions()[0]["status"] == "running"
        supervision.poll(RESOLVE_MINUTES - 1)
        assert send.call_count == 1
        supervision.poll()
        assert send.call_count == 2
        supervision.poll(3 * RESOLVE_MINUTES)
        assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"


def test_delayed_reminder_redraw_does_not_reset_retry_limit(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    monkeypatch.setattr(
        autoclose_module.launcher.zellij,
        "send_zellij_pane_input",
        lambda _session, pane_id, data, **_kwargs: supervision.sent.append((pane_id, data)),
    )

    for attempt in range(3):
        supervision.poll(RESOLVE_MINUTES)
        assert len(supervision.sent) == attempt + 1
        supervision.screen += supervision.sent[-1][1]
        supervision.poll()
        assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 3
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")


def test_output_between_reminders_postpones_blocking(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.poll(IDLE_MINUTES + RESOLVE_MINUTES)
    assert len(supervision.sent) == 2

    # The agent resumes just before the next reminder is due, so it waits for a new idle period.
    supervision.poll(RESOLVE_MINUTES - 1)
    supervision.screen = "agent resumed on its own"
    supervision.poll()
    supervision.poll(IDLE_MINUTES - 1)
    assert len(supervision.sent) == 2
    supervision.poll()
    assert len(supervision.sent) == 3
    supervision.poll(RESOLVE_MINUTES)
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")


def test_input_during_block_decision_restarts_reminders(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.poll(BLOCKED_MINUTES - 1)
    assert len(supervision.sent) == 3

    lookup = supervision.session.backend.github_client.work_pull_request
    calls = 0

    def input_during_decision(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            supervision.session.pane_send(pane_id="terminal_21", data="continue", raw=True)
        return lookup(*args, **kwargs)

    monkeypatch.setattr(
        supervision.session.backend.github_client, "work_pull_request", input_during_decision
    )
    supervision.poll()
    assert calls == 1
    assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    assert len(supervision.sent) == 4  # three reminders and human input
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 4
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")


@pytest.mark.parametrize("change", ["output", "identity"])
def test_pane_changes_during_block_decision(monkeypatch, tmp_path, change):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.poll(BLOCKED_MINUTES - 1)
    assert len(supervision.sent) == 3

    lookup = supervision.session.backend.github_client.work_pull_request

    def change_during_decision(*args, **kwargs):
        result = lookup(*args, **kwargs)
        monkeypatch.setattr(supervision.session.backend.github_client, "work_pull_request", lookup)
        if change == "output":
            supervision.screen = "agent is working"
        else:
            supervision.panes[0]["title"] = "another pane"
        return result

    monkeypatch.setattr(
        supervision.session.backend.github_client, "work_pull_request", change_during_decision
    )
    supervision.poll()
    assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    supervision.poll(RESOLVE_MINUTES - 1)
    assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    if change == "output":
        supervision.poll()
        assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    assert not supervision.closed


def test_stopping_blocked_autodispatch_closes_pane_without_touching_worktree(monkeypatch, tmp_path):
    from workdash.autodispatch import _AutodispatchSession

    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    activity = _AutodispatchSession(supervision.session, "owner/repo", None, "pi")
    activity.pane = ("workdash-main", "terminal_21")
    supervision.session._autodispatch[activity.id] = activity
    work = supervision.worktree / "unpublished.txt"
    work.write_text("keep this")
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"
    assert supervision.session.stop_autodispatch(activity.id)["status"] == "stopped"
    assert supervision.closed == ["terminal_21"]
    assert work.read_text() == "keep this"


def test_blocked_pane_discovers_later_merge_without_reminders(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    supervision.github.add_pull_request(
        "owner/repo#51",
        closes=("owner/repo#42",),
        state="MERGED",
        merged=datetime.now(UTC).isoformat(),
    )
    supervision.poll(RESOLVE_MINUTES)
    assert supervision.closed == ["terminal_21"]
    assert len(supervision.sent) == 3


def test_replacing_blocked_autodispatch_closes_old_pane(monkeypatch, tmp_path):
    from workdash.autodispatch import _AutodispatchSession

    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    activity = _AutodispatchSession(supervision.session, "owner/repo", None, "pi")
    activity.pane = ("workdash-main", "terminal_21")
    supervision.session._autodispatch[activity.id] = activity
    work = supervision.worktree / "unpublished.txt"
    work.write_text("keep this")
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"
    supervision.session.start_autodispatch(scope="owner/repo")
    assert supervision.closed == ["terminal_21"]
    assert work.read_text() == "keep this"


@pytest.mark.parametrize("action", ["stop", "replace"])
@pytest.mark.parametrize("change", ["agent resumed", " ", "\n", "\x1b[32m"])
def test_changed_blocked_pane_stays_open_when_session_stops(monkeypatch, tmp_path, action, change):
    from workdash.autodispatch import _AutodispatchSession

    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    activity = _AutodispatchSession(supervision.session, "owner/repo", None, "pi")
    activity.pane = ("workdash-main", "terminal_21")
    supervision.session._autodispatch[activity.id] = activity
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autodispatch_sessions()[0]["status"] == "blocked"

    supervision.screen += change
    if action == "stop":
        assert supervision.session.stop_autodispatch(activity.id)["status"] == "stopped"
    else:
        supervision.session.start_autodispatch(scope="owner/repo")
        assert activity.status == activity.Status.STOPPED
    assert not supervision.closed
    assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    supervision.poll(RESOLVE_MINUTES - 1)
    assert len(supervision.sent) == 3
    supervision.poll()
    assert len(supervision.sent) == 4


def test_blocked_autodispatch_advances_after_later_merge(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.session.config.agents["pi"] = AgentConfig(launch="pi", analyze="pi -p")
    monkeypatch.setattr(supervision.session, "prepare_autodispatch", lambda _: None)
    monkeypatch.setattr("workdash.autodispatch._AUTODISPATCH_POLL_SECONDS", 0.01)
    launched = threading.Event()
    selected_next = threading.Event()
    calls = []

    def dispatch(**kwargs):
        calls.append("dispatch")
        if len(calls) > 1:
            selected_next.set()
            return {"status": "no_ready_task"}
        supervision.launch(autoclose=True)
        launched.set()
        return {
            "status": "launched",
            "item_id": "owner/repo#ISSUE-42",
            "pane_id": "terminal_21",
            "session": "workdash-main",
        }

    def review(**kwargs):
        calls.append("review")
        return {"status": "nothing_to_review"}

    monkeypatch.setattr(supervision.session, "dispatch_once", dispatch)
    stub_session_dispatch(monkeypatch, supervision.session)
    monkeypatch.setattr(supervision.session, "review", review)
    started = supervision.session.start_autodispatch(scope="owner/repo")
    try:
        assert launched.wait(2)
        for _ in range(200):
            if supervision.session.autodispatch_sessions()[0]["current_item"]:
                break
            threading.Event().wait(0.01)
        assert (
            supervision.session.autodispatch_sessions()[0]["current_item"] == "owner/repo#ISSUE-42"
        )
        supervision.poll(BLOCKED_MINUTES)
        assert supervision.session.info()["autodispatch_sessions"][0]["status"] == "blocked"
        supervision.github.add_pull_request(
            "owner/repo#51",
            closes=("owner/repo#42",),
            state="MERGED",
            merged=datetime.now(UTC).isoformat(),
        )
        supervision.poll(RESOLVE_MINUTES)
        assert supervision.closed == ["terminal_21"]
        assert selected_next.wait(2)
        assert calls == ["dispatch", "review", "dispatch"]
    finally:
        supervision.session.stop_autodispatch(started["id"])
        supervision.session._autodispatch[started["id"]].thread.join(timeout=2)


@pytest.mark.parametrize(
    "defer",
    [
        pytest.param(
            lambda gh: gh.add_issue("owner/repo#43", parent="owner/repo#42"), id="sub-issue"
        ),
        pytest.param(
            lambda gh: (
                gh.add_issue("owner/repo#44"),
                gh.issues["owner/repo#42"].update(blocked_by=("owner/repo#44",)),
            ),
            id="blocker",
        ),
    ],
)
def test_idle_pane_on_an_issue_deferred_to_open_dependencies_is_closed_without_a_nudge(
    monkeypatch, tmp_path, defer
):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    defer(supervision.github)

    supervision.poll(IDLE_MINUTES)
    assert supervision.closed == ["terminal_21"]
    assert supervision.sent == []
    assert supervision.enters == []


def test_idle_pane_on_an_issue_without_dependencies_is_still_nudged(monkeypatch, tmp_path, caplog):
    supervision = Supervision(monkeypatch, tmp_path)
    caplog.set_level(logging.INFO, logger=autoclose_module.logger.name)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)

    supervision.poll(IDLE_MINUTES)
    assert not supervision.closed
    assert len(supervision.sent) == 1
    assert supervision.enters == ["terminal_21"]
    assert "action=no_pull_request" in caplog.text


def test_closing_a_deferred_pane_is_postponed_while_its_screen_changes(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests.clear()
    supervision.launch(autoclose=True)
    supervision.github.add_issue("owner/repo#43", parent="owner/repo#42")
    supervision.poll(IDLE_MINUTES - 1)

    # The screen changes between the idle check and the close decision.
    supervision.sequence = ["idle\n", "agent typing\n"]
    supervision.poll()
    assert not supervision.closed
    assert supervision.sent == []


def test_idle_pane_repairs_failing_checks_with_unavailable_rules(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    supervision.poll(IDLE_MINUTES)
    assert not supervision.closed
    assert "failing checks: tests" in supervision.sent[-1][1]
    supervision.github.pull_requests["owner/repo#51"]["checks"] = {HEAD_SHA: [check_run("tests")]}
    supervision.poll(RESOLVE_MINUTES)
    supervision.now += 29
    supervision.session.autoclose.poll_once()
    assert not supervision.closed
    supervision.now += 1
    supervision.session.autoclose.poll_once()
    assert supervision.closed == ["terminal_21"]


def test_idle_pane_confirms_unavailable_rules_and_new_checks(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    supervision.launch(autoclose=True)
    finished_work(supervision)
    supervision.poll(IDLE_MINUTES)
    assert not supervision.closed
    supervision.now += 29
    supervision.session.autoclose.poll_once()
    assert not supervision.closed
    supervision.github.pull_requests["owner/repo#51"]["checks"][HEAD_SHA].append(check_run("lint"))
    supervision.now += 1
    supervision.session.autoclose.poll_once()
    assert not supervision.closed
    supervision.now += 29
    supervision.session.autoclose.poll_once()
    assert not supervision.closed
    supervision.now += 1
    supervision.session.autoclose.poll_once()
    assert supervision.closed == ["terminal_21"]


@pytest.mark.parametrize("rules_unavailable", [False, True])
def test_idle_pane_waits_for_initially_absent_checks(monkeypatch, tmp_path, rules_unavailable):
    supervision = Supervision(monkeypatch, tmp_path)
    if rules_unavailable:
        supervision.github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    supervision.launch(autoclose=True)
    supervision.github.pull_requests["owner/repo#51"]["checks"] = {}
    supervision.poll(IDLE_MINUTES)
    assert not supervision.closed
    supervision.now += 29
    supervision.session.autoclose.poll_once()
    assert not supervision.closed
    supervision.now += 1
    supervision.session.autoclose.poll_once()
    assert supervision.closed == ["terminal_21"]


def test_fallback_repairs_a_check_that_fails_during_confirmation(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    supervision.launch(autoclose=True)
    finished_work(supervision)
    supervision.poll(IDLE_MINUTES)
    assert not supervision.closed and not supervision.sent

    supervision.github.pull_requests["owner/repo#51"]["checks"] = {
        HEAD_SHA: [check_run("tests", "FAILURE")]
    }
    supervision.now += 30
    supervision.session.autoclose.poll_once()
    assert not supervision.closed
    assert "failing checks: tests" in supervision.sent[-1][1]


def test_fallback_waits_for_pending_then_repairs_failures(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    pr = supervision.github.pull_requests["owner/repo#51"]
    pr["checks"] = {HEAD_SHA: [check_run("tests", None, status="IN_PROGRESS")]}
    supervision.poll(IDLE_MINUTES)
    assert not supervision.closed and not supervision.sent
    pr["checks"][HEAD_SHA].append(check_run("lint", "FAILURE"))
    supervision.poll(RESOLVE_MINUTES)
    assert not supervision.closed
    assert "failing checks: lint" in supervision.sent[-1][1]


def test_confirmation_restarts_when_checks_start(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.github.pull_requests["owner/repo#51"]["checks"] = {}
    supervision.poll(IDLE_MINUTES)
    supervision.github.pull_requests["owner/repo#51"]["checks"] = {
        HEAD_SHA: [check_run("tests", None, status="QUEUED")]
    }
    supervision.poll(1)
    assert not supervision.closed
    finished_work(supervision)
    supervision.poll(RESOLVE_MINUTES)
    assert not supervision.closed
    supervision.poll(1)
    assert supervision.closed == ["terminal_21"]


def test_invalid_branch_rules_do_not_assume_checks_are_sufficient(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.github.protection_checks[("owner/repo", "main")] = "unreadable"
    finished_work(supervision)
    supervision.poll(IDLE_MINUTES + RESOLVE_MINUTES)
    assert not supervision.closed


def test_fallback_reads_all_check_pages_and_logs_failures(monkeypatch, tmp_path, caplog):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.launch(autoclose=True)
    supervision.github.page_size = 1
    supervision.github.ruleset_checks[("owner/repo", "main")] = "unreadable"
    supervision.github.pull_requests["owner/repo#51"]["checks"] = {
        HEAD_SHA: [check_run("tests"), check_run("lint", "FAILURE")]
    }
    with caplog.at_level(logging.INFO):
        supervision.poll(IDLE_MINUTES)
    assert not supervision.closed
    assert "failing checks: lint" in supervision.sent[-1][1]
    assert "branch rules unavailable" in caplog.text.lower()
    assert "failed checks: lint" in caplog.text


def test_required_check_appearing_after_no_jobs_needs_confirmation(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.ruleset_checks[("owner/repo", "main")] = ["tests"]
    supervision.launch(autoclose=True)
    supervision.github.pull_requests["owner/repo#51"]["checks"] = {}
    supervision.poll(IDLE_MINUTES)
    assert not supervision.closed
    finished_work(supervision)
    supervision.poll(RESOLVE_MINUTES)
    assert not supervision.closed
    supervision.poll(1)
    assert supervision.closed == ["terminal_21"]


def test_unlinked_issue_blocked_reason_is_actionable(monkeypatch, tmp_path):
    from workdash.autodispatch import _AutodispatchSession

    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests["owner/repo#51"].update(state="MERGED")
    supervision.launch(autoclose=True)
    activity = _AutodispatchSession(supervision.session, "owner/repo", None, "pi")
    activity.pane = ("workdash-main", "terminal_21")
    for _ in range(3):
        supervision.poll(RESOLVE_MINUTES)
    assert "no linked pull request" not in supervision.sent[-1][1].lower()
    supervision.poll(RESOLVE_MINUTES)
    error = activity.snapshot()["error"]
    assert "no linked pull request" in error.lower()
    assert "default branch" in error
    assert "existing" in error.lower() and "base" in error.lower()


def test_standalone_blocked_pane_reason_visible_in_info(monkeypatch, tmp_path, capsys):
    from workdash.workdash import _print_pane_info

    supervision = Supervision(monkeypatch, tmp_path)
    supervision.github.pull_requests["owner/repo#51"].update(state="MERGED")
    supervision.launch(autoclose=True)
    supervision.poll(BLOCKED_MINUTES + RESOLVE_MINUTES)
    info = supervision.session.info()
    _print_pane_info(info)
    assert "no linked pull request" in capsys.readouterr().out.lower()
    assert "default branch" in info["panes"][0]["blocked_reason"]
    assert (
        "no linked pull request"
        in supervision.session.autoclose.blocked_panes()[0]["error"].lower()
    )


def test_unpublished_work_reminders_block_and_recover(monkeypatch, tmp_path, caplog):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.local_work = True
    supervision.launch(autoclose=True)
    finished_work(supervision)
    from workdash.autodispatch import _AutodispatchSession

    activity = _AutodispatchSession(supervision.session, "owner/repo", None, "pi")
    activity.pane = ("workdash-main", "terminal_21")
    supervision.session._autodispatch[activity.id] = activity
    with caplog.at_level(logging.INFO, logger=autoclose_module.logger.name):
        supervision.poll(BLOCKED_MINUTES)
    status = supervision.session.autodispatch_sessions()[0]
    assert status["status"] == "blocked"
    assert "unpublished work" in status["error"]
    assert len(supervision.sent) == 3
    assert len(supervision.enters) == 3
    for _, text in supervision.sent:
        instruction = text.lower()
        assert "validate, commit and push" in instruction
        assert "belong to the pull request" in instruction
        assert "generated or temporary artifacts" in instruction
        assert "repository's conventions" in instruction
        assert "preserve unrelated user work" in instruction
        assert "intent is unclear" in instruction
        assert "report a blocker" in instruction
        assert "leave it intact" in instruction
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    assert "unpublished work" in caplog.text
    assert not supervision.closed

    supervision.screen = "new agent output"
    supervision.poll()
    assert supervision.session.autodispatch_sessions()[0]["status"] == "running"
    assert not supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    supervision.poll(RESOLVE_MINUTES - 2)
    assert len(supervision.sent) == 3
    supervision.poll()
    assert len(supervision.sent) == 4
    supervision.poll(3 * RESOLVE_MINUTES)
    status = supervision.session.autodispatch_sessions()[0]
    assert status["status"] == "blocked"
    assert "unpublished work" in status["error"]
    assert len(supervision.sent) == 6
    assert not supervision.closed

    supervision.local_work = False
    supervision.screen = "resolved"
    supervision.poll(RESOLVE_MINUTES + IDLE_MINUTES)
    assert supervision.closed == ["terminal_21"]


def test_blocked_unpublished_work_recovers_without_pane_activity(monkeypatch, tmp_path):
    supervision = Supervision(monkeypatch, tmp_path)
    supervision.local_work = True
    supervision.launch(autoclose=True)
    finished_work(supervision)
    supervision.poll(BLOCKED_MINUTES)
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 3
    assert not supervision.closed
    failing_head(supervision)
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 4
    assert "failing checks" in supervision.sent[-1][1]
    supervision.poll(RESOLVE_MINUTES)
    assert len(supervision.sent) == 4
    finished_work(supervision)
    supervision.poll(RESOLVE_MINUTES)
    assert supervision.session.autoclose.blocked("workdash-main", "terminal_21")
    assert len(supervision.sent) == 4

    supervision.local_work = False
    supervision.poll(RESOLVE_MINUTES)
    assert supervision.closed == ["terminal_21"]
    assert len(supervision.sent) == 4
