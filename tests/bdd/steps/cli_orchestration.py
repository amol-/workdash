"""Step definitions for CLI orchestration feature scenarios."""

from __future__ import annotations

import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from pytest_bdd import given, parsers, then, when
from webob import Request

import workdash.git as git_module
import workdash.github_client as github_client_module
from gh_work_state_fake import failure, install_fake_github
from workdash.backend import compute_suggestion_markers
from workdash.config import AgentConfig, WorkdashConfig
from workdash.control.client import WorkdashControlClient
from workdash.control.httpserver import app as app_module
from workdash.control.session import WorkdashControlError
from workdash.models import WorkItem, WorkItemKind, WorkItemType
from workdash.repo_worktree import ensure_project_checkout

from .common import NOW_UTC, ensure_api_session, install_zellij_agent_fakes, make_work_item


def _cli_config(workdir: str) -> WorkdashConfig:
    return WorkdashConfig(
        github_username="testuser",
        agents={
            "codex": AgentConfig(analyze="codex exec", launch="codex"),
            "claude": AgentConfig(analyze="claude -p", launch="claude"),
            "pi": AgentConfig(launch="pi"),
        },
        repositories=("owner/repo",),
        workdir=workdir,
        todo_repository="testuser/todos",
    )


def _run_workdash(
    argv: list[str],
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    real_worktree: bool = False,
    cli_control_app=None,
) -> None:
    import workdash.control.session as control_module
    import workdash.workdash as workdash_module

    workdir = scenario_state.get("workdir", "/tmp/workdash-bdd")
    config = _cli_config(workdir)
    items = list(scenario_state.get("work_items", []))
    markers = compute_suggestion_markers(items)
    real_backend_class = workdash_module.WorkdashBackend

    class FakeAnalyzer:
        def analyze(self, _item, command_tokens=None):  # pragma: no cover - should not run
            raise AssertionError("analyzer should not run with malformed command")

    class FakeBackend:
        def __init__(self, config=None, **kwargs) -> None:
            self.real = real_backend_class(config=config, analyzer=FakeAnalyzer())
            self.analysis_cache = self.real.analysis_cache

        def load_items(self, progress_callback=None):
            scenario_state["backend_loads"] = scenario_state.get("backend_loads", 0) + 1
            assert progress_callback is None
            return list(items), dict(markers)

        def resolve_analyze_command_tokens(self, tool="codex"):
            return self.real.resolve_analyze_command_tokens(tool)

        def analyze_item(self, item, tool="codex"):
            scenario_state.setdefault("analyze_calls", []).append((item, tool))
            if tool == "cached":
                return scenario_state.get("cached_analysis_path") if item.analysis else None
            if "analysis_path" not in scenario_state:
                raise AssertionError("scenario must set analysis_path from tmp_path")
            analysis_path = Path(scenario_state["analysis_path"])
            analysis_path.parent.mkdir(parents=True, exist_ok=True)
            analysis_path.write_text("analysis body\n", encoding="utf-8")
            return str(analysis_path)

    github_run = subprocess.run
    ensure_worktree = control_module.ensure_worktree

    def fake_run(*args, **kwargs):
        cmd = args[0]
        if real_worktree and cmd[0] == "git":
            return github_run(*args, **kwargs)
        if scenario_state.get("github_lookup_installed") and (
            cmd[:2] == ["gh", "api"] or cmd[:3] == ["gh", "issue", "edit"]
        ):
            return github_run(*args, **kwargs)
        if cmd[:3] == ["gh", "issue", "view"]:
            if scenario_state.get("real_launch_context"):
                return github_run(*args, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        if cmd[:3] == ["gh", "pr", "view"] and scenario_state.get("github_lookup_installed"):
            return github_run(*args, **kwargs)
        if cmd == ["git", "rev-parse", "--show-toplevel"]:
            cwd = Path(kwargs["cwd"]).resolve()
            if str(kwargs["cwd"]) in scenario_state.get("git_origins", {}):
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{cwd}\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if cmd == ["git", "config", "--local", "--get", "remote.origin.url"]:
            repo = scenario_state.get("git_origins", {}).get(str(kwargs.get("cwd")))
            if repo is not None:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"https://github.com/{repo}.git\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    if scenario_state.get("api_session") is not None:

        class FakeControlClient(WorkdashControlClient):
            def __init__(self, host="127.0.0.1") -> None:
                assert host == (argv[argv.index("--host") + 1] if "--host" in argv else "127.0.0.1")

            def request(
                self, endpoint: str, payload: dict[str, object] | None = None
            ) -> dict[str, object]:
                payload = payload or {}
                if cli_control_app is not None:
                    response = Request.blank(
                        f"/api/v0/{endpoint}",
                        environ={"REMOTE_ADDR": "127.0.0.1"},
                        headers={"X-Workdash": scenario_state["api_session"].version},
                        method="POST",
                        content_type="application/json",
                        body=json.dumps(payload).encode(),
                    ).get_response(cli_control_app)
                    if response.status_int != 200:
                        error = response.json["error"]
                        raise WorkdashControlError(
                            error["code"], error["message"], status=response.status_int
                        )
                    return response.json["result"]
                if endpoint == "info":
                    return scenario_state["api_session"].info(panes=payload.get("panes", "work"))
                if endpoint == "analyze":
                    return scenario_state["api_session"].analyze(
                        target=payload["target"],
                        agent=payload.get("agent"),
                        group=payload.get("group"),
                    )
                if endpoint == "code":
                    return scenario_state["api_session"].code(
                        target=payload["target"],
                        agent=payload.get("agent"),
                        autostart=payload.get("autostart", False),
                        group=payload.get("group"),
                        autoclose=payload.get("autoclose", False),
                    )
                if endpoint == "dispatch":
                    return scenario_state["api_session"].dispatch_once(
                        scope=payload["scope"],
                        agent=payload.get("agent"),
                        group=payload.get("group"),
                    )
                if endpoint == "edit":
                    return scenario_state["api_session"].edit(
                        target=payload["target"],
                        editor=payload.get("editor"),
                    )
                if endpoint == "terminal":
                    return scenario_state["api_session"].terminal(
                        target=payload["target"],
                        group=payload.get("group"),
                    )
                if endpoint == "ready":
                    return scenario_state["api_session"].ready(scope=payload["scope"])
                if endpoint == "block":
                    return scenario_state["api_session"].block_issue(**payload)
                if endpoint == "pane/content":
                    return scenario_state["api_session"].pane_content(
                        pane_id=payload["pane_id"],
                        full=bool(payload.get("full", False)),
                    )
                if endpoint == "pane/close":
                    return scenario_state["api_session"].pane_close(
                        pane_id=payload["pane_id"],
                    )
                raise AssertionError(f"Unexpected control endpoint: {endpoint}")

        monkeypatch.setattr(workdash_module, "WorkdashControlClient", FakeControlClient)
        install_zellij_agent_fakes(scenario_state, monkeypatch)
        if "known_worktree_path" in scenario_state:
            monkeypatch.setattr(
                control_module,
                "existing_worktree_path",
                lambda _workdir, _item, **kwargs: scenario_state["known_worktree_path"],
            )
        monkeypatch.setattr(control_module, "get_merge_base", lambda _path, **kwargs: None)
        if not scenario_state.get("real_launch_context"):
            monkeypatch.setattr(
                control_module,
                "prepare_launch_agent_prompt",
                lambda *args, **kwargs: "PROMPT",
            )
        monkeypatch.setattr(
            control_module,
            "launch_terminal_context",
            lambda repo_path, *, zellij_session=None, group=None: (
                scenario_state.setdefault("terminal_launch_calls", []).append(
                    (repo_path, zellij_session, group)
                )
                or SimpleNamespace(
                    session=zellij_session,
                    pane_id="terminal_23",
                    pane_title="terminal_owner_repo_1",
                    cwd=repo_path,
                )
            ),
        )
        if "pane_content" in scenario_state:

            def dump_pane(_session, pane_id, *, full=False):
                return scenario_state["pane_content"][pane_id]

            monkeypatch.setattr(control_module.launcher.zellij, "dump_zellij_pane", dump_pane)

        def close_pane(_session, pane_id):
            panes = scenario_state["panes"]
            panes.remove(next(pane for pane in panes if f"terminal_{pane['id']}" == pane_id))

        monkeypatch.setattr(control_module.launcher.zellij, "close_zellij_pane", close_pane)

    monkeypatch.setattr(github_client_module.subprocess, "run", fake_run)
    monkeypatch.setattr(workdash_module.GitHubClient, "check_authentication", lambda self: None)
    monkeypatch.setattr(workdash_module, "load_config", lambda: config)
    monkeypatch.setattr(workdash_module, "WorkdashBackend", FakeBackend)
    monkeypatch.setattr(
        workdash_module,
        "ensure_worktree",
        lambda workdir, item, **_kwargs: (
            scenario_state.setdefault("ensure_calls", []).append((workdir, item))
            or str(Path(workdir) / "owner_repo_1")
        ),
    )
    # Also mock repo_worktree.ensure_worktree for control.py which imports it directly
    import workdash.repo_worktree as repo_worktree_module

    monkeypatch.setattr(
        repo_worktree_module,
        "ensure_worktree",
        lambda workdir, item, **_kwargs: (
            scenario_state.setdefault("ensure_calls", []).append((workdir, item))
            or str(Path(workdir) / "owner_repo_1")
        ),
    )
    # Mock control_module.ensure_worktree since control.py imports it
    monkeypatch.setattr(
        "workdash.github_client.GitHubClient.fetch_worktree_head",
        lambda self, item: ("pr-branch", item.repo),
    )
    monkeypatch.setattr(
        control_module,
        "GitHelper",
        lambda: SimpleNamespace(
            worktree_proves_item=lambda path, item: (
                scenario_state.get("git_origins", {}).get(str(path)) == item.repo
            ),
            branch_tracks_repository=lambda path, branch, repo: (
                (str(path), branch, repo) in scenario_state["pr_worktrees"].values()
                if "pr_worktrees" in scenario_state
                else True
            ),
            find_worktree_for_branch=lambda *_: None,
        ),
    )
    if "api_session" in scenario_state and not real_worktree:
        scenario_state["api_session"].git = control_module.GitHelper()
    monkeypatch.setattr(
        control_module,
        "ensure_worktree",
        ensure_worktree
        if real_worktree
        else lambda workdir, item, **_kwargs: (
            scenario_state.setdefault("ensure_calls", []).append((workdir, item))
            or scenario_state.get("pr_worktree_paths", {}).get(
                item.number, str(Path(workdir) / "owner_repo_1")
            )
        ),
    )
    monkeypatch.setattr(
        control_module,
        "analysis_worktree",
        lambda *args, **kwargs: nullcontext(control_module.ensure_worktree(*args, **kwargs)),
    )
    monkeypatch.setattr(
        workdash_module.launcher.zellij,
        "list_workdash_sessions",
        lambda: list(scenario_state.get("sessions", [])),
    )

    scenario_state["exit_code"] = workdash_module.main(argv)
    captured = capsys.readouterr()
    scenario_state["stdout"] = captured.out
    scenario_state["stderr"] = captured.err
    scenario_state["output"] = captured.out + captured.err


@given("exactly one active Workdash-owned Zellij session exists")
def _one_workdash_session(scenario_state: dict[str, Any]) -> None:
    scenario_state["sessions"] = ["workdash-main"]


@given("multiple active Workdash-owned Zellij sessions exist")
def _multiple_workdash_sessions(scenario_state: dict[str, Any]) -> None:
    scenario_state["sessions"] = ["workdash-main", "workdash-alt"]


@given("no active Workdash-owned Zellij session exists")
def _no_workdash_sessions(scenario_state: dict[str, Any]) -> None:
    scenario_state["sessions"] = []


@given("an active Workdash-owned Zellij session exists")
def _a_workdash_session(scenario_state: dict[str, Any]) -> None:
    scenario_state["sessions"] = ["workdash-main"]


@given("that session has an agent and a terminal for `owner/repo#ISSUE-1`")
def _session_has_work_panes(scenario_state: dict[str, Any], tmp_path: Path) -> None:
    cwd = str(tmp_path / "wrk" / "owner_repo_1")
    scenario_state["known_worktree_path"] = cwd
    scenario_state["panes"] = [
        {"id": 1, "title": "code_owner_repo_1", "pane_cwd": cwd, "pane_command": "pi"},
        {"id": 2, "title": "terminal_owner_repo_1", "pane_cwd": cwd, "pane_command": "bash"},
    ]


@given("the user has an ordinary shell in the `scratch` tab")
def _session_has_ordinary_shell(scenario_state: dict[str, Any]) -> None:
    scenario_state["panes"].append(
        {"id": 11, "title": "shell", "tab_name": "scratch", "pane_command": "bash"}
    )


@given('a work terminal `terminal_23` displays "Local checks finished."')
def _work_terminal_has_output(scenario_state: dict[str, Any]) -> None:
    scenario_state["panes"] = [{"id": 23, "title": "terminal_owner_repo_1"}]
    scenario_state["pane_content"] = {"terminal_23": "Local checks finished.\n"}


@given("work terminals `terminal_26` and `terminal_27` are open")
def _work_terminals_are_open(scenario_state: dict[str, Any]) -> None:
    scenario_state["panes"] = [
        {"id": 26, "title": "terminal_owner_repo_1"},
        {"id": 27, "title": "terminal_owner_repo_2"},
    ]


@given("the current Workdash items include an assigned issue without cached analysis")
def _current_items_include_uncached_issue(
    scenario_state: dict[str, Any], work_items: list[WorkItem], tmp_path: Path
) -> None:
    scenario_state.setdefault("workdir", str(tmp_path / "wrk"))
    item = make_work_item(
        item_type=WorkItemType.ISSUE,
        kind=WorkItemKind.ASSIGNED_ISSUE,
        number=1,
        title="Fix the issue",
        created_at=NOW_UTC,
        updated_at=NOW_UTC,
    )
    work_items[:] = [item]
    scenario_state["work_items"] = list(work_items)
    scenario_state["analysis_path"] = str(tmp_path / "analysis.md")


@given("the current Workdash items include an assigned issue")
def _current_items_include_assigned_issue(
    scenario_state: dict[str, Any], work_items: list[WorkItem], tmp_path: Path
) -> None:
    _current_items_include_uncached_issue(scenario_state, work_items, tmp_path)


@when("the user runs `workdash info`")
def _run_info(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(["info"], scenario_state, monkeypatch, capsys)


@when("the user runs `workdash info --all`")
def _run_info_all(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(["info", "--all"], scenario_state, monkeypatch, capsys)


@when("the user starts `workdash` and retries `workdash info`")
def _retry_info_after_startup(
    scenario_state: dict[str, Any],
    work_items: list[WorkItem],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Model the dashboard becoming available; startup itself has its own journeys.
    ensure_api_session(scenario_state, work_items, tmp_path)
    _run_workdash(["info"], scenario_state, monkeypatch, capsys)


@when("the user runs `workdash analyze owner/repo#ISSUE-1 --agent codex`")
def _run_analyze(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(
        ["analyze", "owner/repo#ISSUE-1", "--agent", "codex"],
        scenario_state,
        monkeypatch,
        capsys,
    )


@when("the user runs `workdash analyze owner/repo#ISSUE-99 --agent codex --json`")
def _run_analyze_unknown_issue_json(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(
        ["analyze", "owner/repo#ISSUE-99", "--agent", "codex", "--json"],
        scenario_state,
        monkeypatch,
        capsys,
    )


@when(parsers.parse("the user runs `workdash {action:w} {target} --agent {agent:w}`"))
def _run_action_with_agent(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    target: str,
    agent: str,
) -> None:
    if action == "code" and scenario_state.get("github_lookup_installed"):
        scenario_state["real_launch_context"] = True
    _run_workdash(
        [action, target, "--agent", agent],
        scenario_state,
        monkeypatch,
        capsys,
        real_worktree=scenario_state.get("real_worktree", False),
    )


@given("the dashboard defaults to a GitHub Enterprise host")
def _github_enterprise_default(scenario_state, monkeypatch):
    monkeypatch.setenv("GH_HOST", "enterprise.example")
    clones = scenario_state["chat_clones"] = []

    def clone(args, **kwargs):
        ref, destination = args[3:5]
        if ref.count("/") == 1:
            ref = f"{os.environ['GH_HOST']}/{ref}"
        clones.append(ref)
        subprocess.run(["git", "init", "-q", destination], check=True)
        subprocess.run(
            ["git", "-C", destination, "remote", "add", "origin", f"https://{ref}"], check=True
        )

    monkeypatch.setattr(git_module, "run_repository_clone", clone)


@pytest.fixture
def cli_control_app(scenario_state):
    session = scenario_state["api_session"]
    try:
        yield app_module.make_control_app(session)
    finally:
        session.stop_chat_jobs()


@when(parsers.parse("the user runs `workdash chat {project}`"))
def _run_chat(scenario_state, monkeypatch, capsys, cli_control_app, project):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1")
    _run_workdash(
        ["chat", project],
        scenario_state,
        monkeypatch,
        capsys,
        real_worktree=True,
        cli_control_app=cli_control_app,
    )


def _seed_project(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    seed = tmp_path / "project"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "README.md").write_text("project files\n", encoding="utf-8")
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
    return seed


@given(
    "the dashboard's Git config supplies an askpass script for `https://git.example/owner/private.git`"
)
def _configure_private_git(monkeypatch, tmp_path):
    seed = _seed_project(tmp_path, monkeypatch)
    subprocess.run(["git", "update-server-info"], cwd=seed, check=True)

    class PrivateRepository(SimpleHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Authorization") == "Basic dXNlcjp0b2tlbg==":  # user:token
                super().do_GET()
            else:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="private repository"')
                self.send_header("Content-Length", "0")
                self.end_headers()

    askpass = tmp_path / "askpass"
    askpass.write_text(
        '#!/bin/sh\n[ "$GIT_TERMINAL_PROMPT" = 0 ] || exit 1\n'
        'case "$1" in Username*) echo user;; Password*) echo token;; esac\n'
    )
    askpass.chmod(0o755)
    config = tmp_path / "gitconfig"
    subprocess.run(
        ["git", "config", "--file", str(config), "core.askPass", str(askpass)], check=True
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "http")
    handler = partial(PrivateRepository, directory=seed)
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv(
            "GIT_CONFIG_KEY_0", f"url.http://127.0.0.1:{server.server_port}/.git.insteadOf"
        )
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://git.example/owner/private.git")
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield
        finally:
            server.shutdown()
            worker.join()


@then("the chat opens with the private project's files without asking the user to sign in")
def _chat_reads_private_project(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [(cwd, _, _, _)] = scenario_state["agent_launches"]
    assert f"Cwd: {cwd}" in scenario_state["stdout"].splitlines()
    assert (Path(cwd) / "README.md").read_text(encoding="utf-8") == "project files\n"


@given("`ssh://git@ssh.github.com:443/OWNER/REPO.git` is available")
def _github_ssh_over_https_port_is_available(monkeypatch, tmp_path):
    seed = _seed_project(tmp_path, monkeypatch)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{seed.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "ssh://git@ssh.github.com:443/OWNER/REPO.git")


@then(
    "the chat briefing explains how to hand off a change to a coding agent that opens a pull request"
)
def _chat_offers_github_handoff(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [(cwd, prompt, _, _)] = scenario_state["agent_launches"]
    url = "ssh://git@ssh.github.com:443/OWNER/REPO.git"
    assert (
        subprocess.check_output(
            ["git", "config", "--local", "--get", "remote.origin.url"], cwd=cwd, text=True
        ).rstrip("\n")
        == url
    )
    assert f"Repository URL: {url}" in prompt.splitlines()
    assert "workdash code <TODO_ID> --autostart --json" in prompt
    assert "opens a pull request" in prompt


@then("the HTTPS chat reuses the SSH checkout without changing its remote")
def _https_chat_reuses_ssh_checkout(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    first, second = scenario_state["agent_launches"]
    assert f"Cwd: {first[0]}" in scenario_state["stdout"].splitlines()
    assert first[0] == second[0]
    assert (
        subprocess.check_output(
            ["git", "config", "--local", "--get", "remote.origin.url"], cwd=first[0], text=True
        ).rstrip("\n")
        == "ssh://git@ssh.github.com:443/OWNER/REPO.git"
    )


@given(
    "the first checkout for `Acme/Project#ISSUE-42` needs Git settings scoped to `Acme_Project/`"
)
def _coding_git_access_is_scoped(scenario_state, monkeypatch, tmp_path):
    seed = _seed_project(tmp_path, monkeypatch)
    scenario_state["github"].add_issue("Acme/Project#42")
    scenario_state["real_worktree"] = True
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1")
    subprocess.run(["git", "branch", "issue-42"], cwd=seed, check=True)
    checkout = Path(scenario_state["api_session"].config.workdir).resolve() / "Acme_Project"
    config = tmp_path / "gitconfig"
    config.write_text(f'[includeIf "gitdir:{checkout}/"]\n\tpath = checkout.gitconfig\n')
    (tmp_path / "checkout.gitconfig").write_text(
        f'[url "{seed.as_uri()}"]\n\tinsteadOf = https://github.com/Acme/Project\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

    def clone(args, *, repository, unattended):
        assert args[:-1] == ["gh", "repo", "clone", "Acme/Project"]
        subprocess.run(["git", "clone", f"https://github.com/{repository}", args[-1]], check=True)

    monkeypatch.setattr(git_module, "run_repository_clone", clone)


@then("the coding agent opens in an issue worktree backed by the `Acme_Project` checkout")
def _code_uses_the_mixed_case_checkout(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [(cwd, _, _, _)] = scenario_state["agent_launches"]
    workdir = Path(scenario_state["api_session"].config.workdir)
    worktree = Path(cwd)
    assert f"Cwd: {worktree}" in scenario_state["stdout"].splitlines()
    assert (
        git_module.GitHelper().find_worktree_for_branch(workdir / "Acme_Project", "issue-42")
        == worktree
    )


@when("the user runs `workdash info` while `workdash chat owner/repo` is downloading the project")
def _inspect_during_chat(scenario_state, monkeypatch, capsys, tmp_path):
    from workdash.workdash import main

    session = scenario_state["api_session"]
    session.primary_address = ("127.0.0.1", 0)
    install_zellij_agent_fakes(scenario_state, monkeypatch)
    monkeypatch.setattr(app_module, "SERVER_LOG_PATH", tmp_path / "dashboard.log")
    clone_started, release_clone = Event(), Event()

    def clone(args, **kwargs):
        clone_started.set()
        assert release_clone.wait(5), "info did not respond while the download was in progress"
        destination = args[4]
        subprocess.run(["git", "init", "-q", destination], check=True)
        subprocess.run(
            ["git", "-C", destination, "remote", "add", "origin", "https://github.com/owner/repo"],
            check=True,
        )

    monkeypatch.setattr(git_module, "run_repository_clone", clone)
    server = app_module.WorkdashControlServer(session)
    server.start()
    try:
        _, port = server._httpds[0].server_address
        monkeypatch.setenv("WORKDASH_HOST", f"127.0.0.1:{port}")
        with ThreadPoolExecutor(max_workers=1) as pool:
            chat = pool.submit(main, ["chat", "owner/repo"])
            try:
                assert clone_started.wait(5), "the download did not start"
                assert main(["info"]) == 0
                scenario_state["info_output"] = capsys.readouterr().out
                assert not chat.done()
                assert not scenario_state.get("agent_launches")
            finally:
                release_clone.set()
            scenario_state["exit_code"] = chat.result(timeout=5)
            assert len(scenario_state.get("agent_launches", [])) == 1
        captured = capsys.readouterr()
        scenario_state.update(stdout=captured.out, stderr=captured.err)
    finally:
        server.stop()
        session.autoclose._worker.join(timeout=5)
        assert not session.autoclose._worker.is_alive()


@then("the listing reports the Workdash session before the download finishes")
def _info_responded_during_chat(scenario_state):
    assert "Session: workdash-main" in scenario_state["info_output"]


@given("the user has opened a chat about `owner/docs`", target_fixture="project_download_gate")
def _open_docs_chat(scenario_state, monkeypatch, capsys, cli_control_app):
    started, finish = Event(), Event()
    clones = scenario_state["chat_clones"] = []

    def clone(args, **kwargs):
        ref, destination = args[3:5]
        clones.append(ref)
        if ref == "github.com/owner/repo":
            started.set()
            assert finish.wait(5)
        subprocess.run(["git", "init", "-q", destination], check=True)
        subprocess.run(
            ["git", "-C", destination, "remote", "add", "origin", f"https://{ref}"], check=True
        )

    monkeypatch.setattr(git_module, "run_repository_clone", clone)
    _run_chat(scenario_state, monkeypatch, capsys, cli_control_app, "owner/docs")
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    checkout = Path(scenario_state["agent_launches"][-1][0])
    workdir = Path(scenario_state["api_session"].config.workdir)
    assert checkout.is_relative_to(workdir / ".workdash-chat")
    assert f"Cwd: {checkout}" in scenario_state["stdout"].splitlines()
    return started, finish


@when(
    "another dashboard starts downloading `owner/repo`", target_fixture="other_dashboard_download"
)
def _other_dashboard_is_downloading(scenario_state, project_download_gate):
    session = scenario_state["api_session"]
    started, finish = project_download_gate
    with ThreadPoolExecutor(max_workers=1) as pool:
        download = pool.submit(
            ensure_project_checkout,
            session.config.workdir,
            session.git.resolve_repository("owner/repo"),
            git=session.git,
            github_client=session.backend.github_client,
            unattended=Event(),
        )
        try:
            assert started.wait(5)
            yield finish, download
        finally:
            finish.set()


@then("the command says the project is busy and asks the user to retry")
def _retry_the_busy_project(scenario_state):
    assert scenario_state["exit_code"] != 0
    message = scenario_state["stderr"]
    assert "owner/repo" in message and "busy" in message and "retry" in message
    assert len(scenario_state["agent_launches"]) == 1


@then("the chat reopens in the same shared checkout without downloading it again")
def _cached_chat_is_available(scenario_state, other_dashboard_download):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    first, second = scenario_state["agent_launches"]
    assert first[0] == second[0]
    assert f"Cwd: {first[0]}" in scenario_state["stdout"].splitlines()
    assert scenario_state["chat_clones"] == ["github.com/owner/docs", "github.com/owner/repo"]
    assert not other_dashboard_download[1].done()


@when("the other dashboard finishes downloading the project")
def _other_dashboard_finishes(other_dashboard_download):
    finish, download = other_dashboard_download
    finish.set()
    download.result(timeout=5)


@given("the mirror and its GitHub counterpart are available", target_fixture="mirror_seed")
@given(parsers.parse("`{mirror}` and its GitHub counterpart are available"))
def _mirror_is_available(
    scenario_state, monkeypatch, tmp_path, mirror="https://codeberg.org/owner/repo.git"
):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1")
    scenario_state["mirror_url"] = mirror
    github_seed, mirror_seed = tmp_path / "github", tmp_path / "mirror"
    for seed in (github_seed, mirror_seed):
        subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
        if seed == mirror_seed:
            (seed / "mirror.txt").write_text("mirror project source\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "add", "mirror.txt"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(seed),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "seed",
            ],
            check=True,
        )

    subprocess.run(["git", "-C", str(github_seed), "branch", "issue-1"], check=True)

    run_clone = git_module.run_repository_clone

    def clone(args, *, repository, unattended):
        if args[0] == "gh":
            args = ["git", "clone", "https://github.com/owner/repo", args[4]]
        run_clone(args, repository=repository, unattended=unattended)

    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    for index, (origin, seed) in enumerate(
        (
            ("https://github.com/owner/repo", github_seed),
            (mirror, mirror_seed),
            ("git@git.example:group/owner/repo", mirror_seed),
        )
    ):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", f"url.{seed}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", origin)
    monkeypatch.setattr(git_module, "run_repository_clone", clone)
    scenario_state["real_worktree"] = True
    return mirror_seed


@given("Git is configured to access the mirror only for checkouts under `.workdash-chat/`")
def _mirror_access_is_scoped(scenario_state, monkeypatch, tmp_path, mirror_seed):
    scope = Path(scenario_state["api_session"].config.workdir).resolve() / ".workdash-chat"
    config = tmp_path / "gitconfig"
    config.write_text(f'[includeIf "gitdir:{scope}/"]\n\tpath = mirror.gitconfig\n')
    (tmp_path / "mirror.gitconfig").write_text(
        f'[url "{mirror_seed.as_uri()}"]\n\tinsteadOf = {scenario_state["mirror_url"]}\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.delenv("GIT_CONFIG_COUNT")


@given("todo #110 targets the mirror")
def _mirror_todo(scenario_state):
    target = json.dumps({"target": scenario_state["mirror_url"]})
    scenario_state["github"].add_issue(
        "testuser/todos#110",
        body=f"Update the mirror\n\n```json\n{target}\n```",
    )


@given("local notes occupy the mirror's usual checkout path")
def _mirror_checkout_path_has_notes(scenario_state):
    directory = Path(scenario_state["api_session"].config.workdir) / "owner_repo"
    directory.mkdir(parents=True)
    (directory / "notes.txt").write_text("local notes", encoding="utf-8")
    scenario_state["mirror_notes"] = directory / "notes.txt"


@given(
    "`https://codeberg.org/owner/repo.git` is already checked out locally but its host is offline"
)
def _existing_offline_mirror(scenario_state, monkeypatch):
    checkout = Path(scenario_state["api_session"].config.workdir) / "owner_repo"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "remote",
            "add",
            "origin",
            "https://codeberg.org/owner/repo.git",
        ],
        check=True,
    )

    def offline(*args, **kwargs):
        raise RuntimeError("The remote host is offline")

    monkeypatch.setattr(git_module, "run_repository_clone", offline)
    scenario_state["offline_checkout"] = checkout


@when("the user opens a chat about `https://codeberg.org/owner/repo.git`")
def _chat_about_mirror(scenario_state, monkeypatch, capsys, cli_control_app):
    mirror = "https://codeberg.org/owner/repo.git"
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1")
    _run_workdash(
        ["chat", mirror],
        scenario_state,
        monkeypatch,
        capsys,
        real_worktree=True,
        cli_control_app=cli_control_app,
    )
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert f"Project: {mirror}" in scenario_state["stdout"]
    if "mirror_checkout" not in scenario_state:
        scenario_state["mirror_checkout"] = Path(
            next(
                line.removeprefix("Cwd: ")
                for line in scenario_state["stdout"].splitlines()
                if line.startswith("Cwd: ")
            )
        )


@then("the issue opens in its GitHub worktree")
def _issue_uses_github_worktree(scenario_state):
    worktree = Path(scenario_state["api_session"].config.workdir) / "owner_repo_1"
    assert f"Cwd: {worktree}" in scenario_state["stdout"].splitlines()
    assert git_module.GitHelper().remote_url(worktree, "origin") == "https://github.com/owner/repo"


@then("the todo opens a worktree from the mirror checkout")
def _todo_uses_mirror_checkout(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    checkout = scenario_state["mirror_checkout"]
    worktree = Path(scenario_state["api_session"].config.workdir) / "owner_repo_todo_110"
    assert f"Cwd: {worktree}" in scenario_state["stdout"].splitlines()
    assert git_module.GitHelper().find_worktree_for_branch(checkout, "wt-110") == worktree


@then("the coding agent opens in a worktree for the mirror and the notes are unchanged")
def _mirror_todo_preserves_notes(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    worktree = Path(scenario_state["agent_launches"][-1][0])
    assert worktree == Path(scenario_state["api_session"].config.workdir) / "owner_repo_todo_110"
    assert f"Cwd: {worktree}" in scenario_state["stdout"].splitlines()
    assert git_module.GitHelper().remote_url(worktree, "origin") == scenario_state["mirror_url"]
    assert (worktree / "mirror.txt").read_text(encoding="utf-8") == "mirror project source\n"
    notes = scenario_state["mirror_notes"]
    assert notes.read_text(encoding="utf-8") == "local notes"
    assert list(notes.parent.iterdir()) == [notes]


@when(
    "the user saves a draft, closes the coding pane, and switches the Todo checkout's origin to SSH"
)
@when(
    parsers.parse(
        "the user saves a draft, closes the coding pane, and switches the Todo checkout's origin to `{origin}`"
    )
)
def _switch_todo_origin(scenario_state, origin="git@git.example:group/owner/repo"):
    checkout = Path(scenario_state["agent_launches"][-1][0])
    (checkout / "draft.txt").write_text("local work", encoding="utf-8")
    scenario_state["panes"].pop()
    subprocess.run(["git", "remote", "set-url", "origin", origin], cwd=checkout, check=True)
    scenario_state["todo_checkout"] = checkout


@then("the coding agent opens in the original Todo checkout with the draft intact")
def _todo_reopens_original_checkout(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    checkout = scenario_state["todo_checkout"]
    assert {"Status: launched", f"Cwd: {checkout}"} <= set(scenario_state["stdout"].splitlines())
    assert (checkout / "draft.txt").read_text(encoding="utf-8") == "local work"


@then("the chat reopens in the same mirror checkout")
def _chat_reuses_mirror_checkout(scenario_state):
    assert f"Cwd: {scenario_state['mirror_checkout']}" in scenario_state["stdout"].splitlines()


@then("the chat opens in the existing local checkout")
def _chat_reuses_offline_checkout(scenario_state):
    assert f"Cwd: {scenario_state['offline_checkout']}" in scenario_state["stdout"].splitlines()


@when("the user runs `workdash terminal owner/repo#ISSUE-1`")
def _run_terminal(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(
        ["terminal", "owner/repo#ISSUE-1"],
        scenario_state,
        monkeypatch,
        capsys,
    )


@when("the user runs `workdash terminal owner/repo#ISSUE-1 --group epic`")
def _run_grouped_terminal(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(
        ["terminal", "owner/repo#ISSUE-1", "--group", "epic"],
        scenario_state,
        monkeypatch,
        capsys,
    )


@when("the user runs `workdash read terminal_23`")
def _run_read(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(["read", "terminal_23"], scenario_state, monkeypatch, capsys)


@when("the user runs `workdash close terminal_26`")
def _run_close(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(["close", "terminal_26"], scenario_state, monkeypatch, capsys)


@then(
    "the listing identifies `terminal_1` as the agent and `terminal_2` as the terminal "
    "for `owner/repo#ISSUE-1`"
)
def _listing_identifies_work_panes(scenario_state: dict[str, Any]) -> None:
    lines = scenario_state["stdout"].splitlines()
    assert any(
        line.split()[:2] == ["agent", "terminal_1"] and "item=owner/repo#ISSUE-1" in line
        for line in lines
    )
    assert any(
        line.split()[:2] == ["terminal", "terminal_2"] and "item=owner/repo#ISSUE-1" in line
        for line in lines
    )


@given(
    "authored pull request `owner/repo#50` uses the `main` branch already open in the fork's local clone"
)
def _pr_on_shared_branch(scenario_state, monkeypatch, tmp_path):
    _unlinked_authored_pr(scenario_state, monkeypatch, tmp_path, head=("main", "fork/repo"))
    shared = Path(scenario_state["api_session"].config.workdir) / "fork_repo"
    subprocess.run(["git", "commit", "--allow-empty", "-qm", "unpublished"], cwd=shared, check=True)
    scenario_state["shared_head"] = git_module.GitHelper().get_head_sha(shared)
    scenario_state["shared_config"] = (shared / ".git/config").read_text()


@given("authored pull request `owner/repo#50` has a branch but no linked issue")
def _unlinked_authored_pr(scenario_state, monkeypatch, tmp_path, head=("pr-50", "owner/repo")):
    github = install_fake_github(monkeypatch)
    github.failures["ReadyPullRequests"] = failure("PR readiness unavailable")
    scenario_state["pull_request"] = github.add_pull_request("owner/repo#50")
    github.add_issue("owner/repo#1")
    session = scenario_state["api_session"]
    monkeypatch.setattr(
        session.backend.github_client,
        "fetch_worktree_head",
        lambda item: head,
    )

    _, repo = head
    main = Path(session.config.workdir) / repo.replace("/", "_")
    remote = tmp_path / "remote.git"
    main.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=main, check=True, capture_output=True)

    git("init", "-qb", "main")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-qm",
        "initial",
    )
    git("branch", "pr-50")
    git("branch", "issue-1")
    git("clone", "--bare", ".", str(remote))
    config = tmp_path / "gitconfig"
    rules = f'[url "{remote}"]\n\tinsteadOf = https://github.com/{repo}.git\n'
    if repo != "owner/repo":
        upstream = tmp_path / "upstream.git"
        git("clone", "--bare", ".", str(upstream))
        rules += f'[url "{upstream}"]\n\tinsteadOf = https://github.com/owner/repo.git\n'
    config.write_text(f"{rules}[user]\n\tname = Test\n\temail = test@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    git("remote", "add", "origin", f"https://github.com/{repo}.git")
    git("fetch", "origin")
    git("remote", "set-head", "origin", "main")
    git("branch", "--set-upstream-to=origin/main", "main")


@when("the user runs `workdash code https://github.com/owner/repo/pull/50`")
def _code_named_pr(scenario_state, monkeypatch, capsys, cli_control_app):
    monkeypatch.setenv("WORKDASH_HOST", "127.0.0.1")
    _run_workdash(
        ["code", "https://github.com/owner/repo/pull/50"],
        scenario_state,
        monkeypatch,
        capsys,
        real_worktree=True,
        cli_control_app=cli_control_app,
    )


@then(
    "coding opens on the fork's `main` in a separate checkout and leaves the local clone unchanged"
)
def _code_uses_separate_pr_checkout(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [(cwd, _, _, _)] = scenario_state["agent_launches"]
    assert f"Cwd: {cwd}" in scenario_state["stdout"].splitlines()
    session = scenario_state["api_session"]
    shared = Path(session.config.workdir) / "fork_repo"
    assert Path(cwd).resolve() != shared.resolve()
    assert session.git.get_current_branch(Path(cwd)) == "main"
    assert session.git.get_current_branch(shared) == "main"
    assert session.git.get_head_sha(shared) == scenario_state["shared_head"]
    assert (shared / ".git/config").read_text() == scenario_state["shared_config"]


@then(parsers.parse("code opens in the checkout for `{checkout}`"))
def _code_opens_in_checkout(checkout, scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert "Status: launched" in scenario_state["stdout"]
    path = Path(scenario_state["api_session"].config.workdir) / checkout
    assert f"Cwd: {path}\n" in scenario_state["stdout"]


@when("the author links pull request `owner/repo#50` to issue `owner/repo#1`")
def _link_pull_request(scenario_state):
    path = Path(scenario_state["agent_launches"][0][0]) / "draft.txt"
    path.write_text("local work", encoding="utf-8")
    scenario_state["pull_request"]["closes"] = ("owner/repo#1",)


@then("the original pull request checkout is left untouched")
def _old_checkout_left_untouched(scenario_state):
    path = Path(scenario_state["agent_launches"][0][0])
    assert (path / "draft.txt").read_text(encoding="utf-8") == "local work"
    assert (
        subprocess.check_output(["git", "branch", "--show-current"], cwd=path, text=True).strip()
        == "pr-50"
    )


@then("the command tells the user to start it with `workdash`")
def _info_guides_startup(scenario_state: dict[str, Any]) -> None:
    assert "Start one with `workdash`." in scenario_state["stderr"]


@then("the listing identifies the shell in `scratch` as `terminal_11`")
def _listing_identifies_shell(scenario_state: dict[str, Any]) -> None:
    assert any(
        "terminal_11 shell " in line and "tab=scratch" in line
        for line in scenario_state["stdout"].splitlines()
    )


@then(parsers.parse("the listing shows `{pane_id}`"))
def _listing_shows_pane(pane_id: str, scenario_state: dict[str, Any]) -> None:
    assert pane_id in scenario_state["stdout"].split()


@then(parsers.parse("the listing does not show `{pane_id}`"))
def _listing_does_not_show_pane(pane_id: str, scenario_state: dict[str, Any]) -> None:
    assert pane_id not in scenario_state["stdout"].split()


@then('the command displays "Local checks finished."')
def _displays_local_check_output(scenario_state: dict[str, Any]) -> None:
    assert "Local checks finished." in scenario_state["stdout"]


@then("the system reports the Workdash session name")
@then("the system reports the Workdash-owned session name")
def _reports_session_name(scenario_state: dict[str, Any]) -> None:
    assert "Session: workdash-main" in scenario_state["stdout"]


@then("the system does not choose a session")
def _does_not_choose_session(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] != 0
    assert "Session:" not in scenario_state["stdout"]


@then("the system lists the candidate Workdash-owned sessions")
def _lists_candidate_sessions(scenario_state: dict[str, Any]) -> None:
    output = scenario_state["output"]
    assert "workdash-main" in output
    assert "workdash-alt" in output


@then("the system analyzes the current item with the selected configured agent")
def _analyzes_with_selected_agent(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0, scenario_state
    item = scenario_state["work_items"][0]
    assert scenario_state["analyze_calls"] == [(item, "cached"), (item, "codex")]
    assert scenario_state["ensure_calls"] == [(scenario_state["workdir"], item)]


@then("the system launches code for the current item with the selected configured agent")
def _launches_code_with_selected_agent(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0, scenario_state
    item = scenario_state["work_items"][0]
    assert scenario_state["ensure_calls"] == [(scenario_state["workdir"], item)]
    assert scenario_state["agent_launches"] == [
        (
            str(Path(scenario_state["workdir"]) / "owner_repo_1"),
            "PROMPT",
            ["codex"],
            "workdash-main",
        )
    ]


@then("the command shows the Markdown report link for `owner/repo#ISSUE-1` from `codex`")
def _reports_markdown_link(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert {
        "Item: owner/repo#ISSUE-1",
        "Agent: codex",
        "Analysis URL: http://127.0.0.1:18765/api/items/owner/repo%23ISSUE-1/analysis",
    } <= set(scenario_state["stdout"].splitlines())


@then("the chat command identifies the new pane once the project is ready")
@then("the command identifies the new chat pane and shared checkout for `owner/repo`")
def _identifies_chat_and_checkout(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    checkout = scenario_state["agent_launches"][-1][0]
    pane = scenario_state["panes"][-1]
    assert {
        "Project: owner/repo",
        f"Cwd: {checkout}",
        "Pane title: chat_owner_repo",
        f"Pane id: terminal_{pane['id']}",
    } <= set(scenario_state["stdout"].splitlines())


@then("the checkout is for `https://github.com/owner/repo`")
def _chat_checks_out_github_com(scenario_state):
    checkout = Path(scenario_state["agent_launches"][-1][0])
    git = scenario_state["api_session"].git
    assert git.remote_url(checkout, "origin") == "https://github.com/owner/repo"


@then("the command reuses the same checkout")
def _chat_reuses_checkout(scenario_state):
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    first, second = scenario_state["agent_launches"]
    assert f"Cwd: {first[0]}" in scenario_state["stdout"].splitlines()
    assert first[0] == second[0]
    assert len(scenario_state["chat_clones"]) == 1


@then("the command identifies the new shell's pane and checkout for `owner/repo#ISSUE-1`")
def _identifies_shell_and_checkout(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert {
        "Item: owner/repo#ISSUE-1",
        f"Cwd: {Path(scenario_state['workdir']) / 'owner_repo_1'}",
        "Pane id: terminal_23",
    } <= set(scenario_state["stdout"].splitlines())


@then("the system reports that an active Workdash-owned Zellij session is required")
def _reports_session_required(scenario_state: dict[str, Any]) -> None:
    assert "active Workdash-owned Zellij session" in scenario_state["output"]
    assert "required" in scenario_state["output"]


@given("the current Workdash items do not include `owner/repo#ISSUE-99`")
def _current_items_do_not_include_issue_99(scenario_state: dict[str, Any]) -> None:
    assert all(item.number != 99 for item in scenario_state.get("work_items", []))


@given("pull request #51 has an existing worktree on branch `pr-branch`")
def _pr_worktree(scenario_state, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run = subprocess.run
    run(["git", "init", "-q", str(repo)], check=True)
    run(
        [
            "git",
            "-C",
            str(repo),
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
    path = str(Path(scenario_state["api_session"].config.workdir) / "owner_repo_51")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    run(["git", "-C", str(repo), "worktree", "add", "-qb", "pr-branch", path], check=True)
    scenario_state["pr_worktrees"] = {51: (path, "pr-branch", "owner/repo")}
    scenario_state["pr_worktree_paths"] = {51: path}


@given(parsers.parse("authored pull request `{pull_request}` is already merged"))
def _merged_authored_pull_request(pull_request: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["github"].add_pull_request(pull_request, state="MERGED")


@given(parsers.parse("authored pull request `{pull_request}` was closed without merging"))
def _closed_authored_pull_request(pull_request: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["github"].add_pull_request(pull_request, state="CLOSED")


@given(
    parsers.parse(
        "authored pull request `{pull_request}` is approved and waiting for a human to merge it"
    )
)
def _approved_authored_pull_request(pull_request: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["github"].add_pull_request(pull_request, review_decision="APPROVED")


@given(parsers.parse("authored pull request `{pull_request}` is waiting for review"))
def _reviewed_authored_pull_request(pull_request: str, scenario_state: dict[str, Any]) -> None:
    scenario_state["github"].add_pull_request(pull_request)


@when(parsers.parse("the user runs `workdash code {target} --agent pi --autostart`"))
def _start_autonomous_code(target, scenario_state, monkeypatch, capsys):
    scenario_state["real_launch_context"] = True
    _run_workdash(
        ["code", target, "--agent", "pi", "--autostart"], scenario_state, monkeypatch, capsys
    )


@then(parsers.parse("the command fails saying that pull request {outcome}"))
def _fails_saying_pull_request_outcome(outcome: str, scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 1
    assert outcome in scenario_state["stderr"]


@then("no coding agent is launched and no worktree is prepared")
def _nothing_launched_or_prepared(scenario_state: dict[str, Any]) -> None:
    assert scenario_state.get("agent_launches", []) == []
    assert scenario_state.get("ensure_calls", []) == []


@then(parsers.parse("the command reports that pi launched in a pane for `{item_id}`"))
def _reports_launched_agent(item_id: str, scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0
    lines = scenario_state["stdout"].splitlines()
    assert {"Status: launched", f"Item: {item_id}", "Agent: pi"} <= set(lines)
    assert any(line.startswith("Pane id: terminal_") for line in lines)


@then(
    parsers.parse("the command reports that pi launched in a pane for `{item_id}` in tab `{tab}`")
)
def _reports_launched_agent_in_tab(item_id: str, tab: str, scenario_state: dict[str, Any]) -> None:
    _reports_launched_agent(item_id, scenario_state)
    assert f"Tab: {tab}" in scenario_state["stdout"].splitlines()


@then(parsers.parse("the terminal opens in tab `{tab}`"))
def _terminal_opens_in_tab(tab: str, scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert scenario_state["terminal_launch_calls"][-1][2] == tab


@then("the command shows the existing pull request checkout as the pane's working directory")
def _reports_pull_request_checkout(scenario_state: dict[str, Any]) -> None:
    path, _branch, _repo = scenario_state["pr_worktrees"][51]
    assert f"Cwd: {path}" in scenario_state["stdout"].splitlines()


@then("the agent is asked to start implementing without routine confirmation")
def _starts_implementation(scenario_state):
    [(_, prompt, _, _)] = scenario_state["agent_launches"]
    assert "start working without asking for routine confirmation" in " ".join(prompt.split())


@then("the command confirms that it accepted the close")
def _confirms_pane_close_accepted(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["stdout"] == "Accepted close for terminal_26.\n"


@when("the user runs `workdash code owner/repo#99 --agent pi --host dashboard.lan`")
def _run_remote_code(
    scenario_state: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_workdash(
        ["code", "owner/repo#99", "--agent", "pi", "--host", "dashboard.lan"],
        scenario_state,
        monkeypatch,
        capsys,
    )


@then("the command shows the new pane for `owner/repo#ISSUE-99` running `pi`")
def _shows_new_pane_for_unlisted_issue(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    [launched_pane] = scenario_state["panes"]
    assert {
        "Status: launched",
        "Item: owner/repo#ISSUE-99",
        "Agent: pi",
        f"Pane id: terminal_{launched_pane['id']}",
    } <= set(scenario_state["stdout"].splitlines())


@then("the command shows that pane `terminal_7` is already running for `owner/repo#ISSUE-1`")
def _shows_running_pane(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert {
        "Status: already_running",
        "Item: owner/repo#ISSUE-1",
        "Pane id: terminal_7",
    } <= set(scenario_state["stdout"].splitlines())


@when("the user runs `workdash code owner/repo#ISSUE-1 --group epic --host dashboard.lan`")
def _run_grouped_code(scenario_state, monkeypatch, capsys):
    _run_workdash(
        ["code", "owner/repo#ISSUE-1", "--group", "epic", "--host", "dashboard.lan"],
        scenario_state,
        monkeypatch,
        capsys,
    )


@then("the command reports a new agent in tab `epic`")
def _reports_new_agent_in_tab(scenario_state: dict[str, Any]) -> None:
    assert scenario_state["exit_code"] == 0, scenario_state["stderr"]
    assert {"Status: launched", "Tab: epic"} <= set(scenario_state["stdout"].splitlines())
