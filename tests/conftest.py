"""Shared fixtures for the whole test suite."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import Future
from pathlib import Path
from threading import Event, Thread
from unittest.mock import AsyncMock, MagicMock, Mock
from wsgiref.simple_server import WSGIServer

import pytest

from zellij_test_teardown import shared_zellij_socket_dir, watch_zellij_run


@pytest.fixture(autouse=True)
def _fast_http_server_shutdown(monkeypatch):
    """Avoid waiting up to half a second for idle test servers to stop."""
    serve_forever = WSGIServer.serve_forever

    def serve_with_short_poll(server, poll_interval=0.01):
        return serve_forever(server, poll_interval=poll_interval)

    monkeypatch.setattr(WSGIServer, "serve_forever", serve_with_short_poll)


@pytest.fixture(autouse=True)
def _isolated_pin_store(monkeypatch, tmp_path):
    """Keep tests from reading or writing the real user config's stored pins."""

    import workdash.backend

    monkeypatch.setattr(workdash.backend, "CONFIG_PATH", tmp_path / "config.json")


@pytest.fixture(autouse=True)
def _isolated_workdash_local_bin(monkeypatch, tmp_path):
    """Keep Zellij resolution away from any managed binary installed on the host."""

    from workdash import launcher

    monkeypatch.setattr(launcher, "_WORKDASH_LOCAL_BIN", tmp_path / "bin")


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    """Only the controller holds the pipe open, even when timeout kills its process group."""
    if not hasattr(session.config, "workerinput"):
        session.config.add_cleanup(watch_zellij_run())


@pytest.fixture(scope="session", autouse=True)
def shared_zellij_server():
    """Each worker owns one socket directory for all its shared sessions."""
    with shared_zellij_socket_dir() as sockets, pytest.MonkeyPatch.context() as env:
        for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "ZELLIJ_SESSION_ID"):
            env.delenv(key, raising=False)
        env.setenv("ZELLIJ_SOCKET_DIR", sockets)
        yield sockets


@pytest.fixture(autouse=True)
def _server_log_in_tmp_path(tmp_path, monkeypatch):
    """Keep server starts in tests away from the developer's own diagnostic log."""

    monkeypatch.setattr(
        "workdash.control.httpserver.app.SERVER_LOG_PATH", tmp_path / "workdash.log"
    )


@pytest.fixture(autouse=True)
def _not_inside_zellij(monkeypatch):
    """Keep the suite independent of the Zellij pane pytest itself runs in."""

    for key in (
        "ZELLIJ",
        "ZELLIJ_SESSION_NAME",
        "ZELLIJ_PANE_ID",
        "ZELLIJ_SESSION_ID",
        "WORKDASH_SESSION_ADDRESS",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _isolated_zellij_config(tmp_path_factory, monkeypatch):
    """Keep Zellij config discovery away from the developer's own configuration.

    The file lives in the session base directory, not a test's tmp_path, so
    tests that enumerate their tmp_path contents are unaffected.
    """

    config = tmp_path_factory.getbasetemp() / "zellij-config.kdl"
    config.write_text("")
    monkeypatch.setenv("ZELLIJ_CONFIG_FILE", str(config))


@pytest.fixture(autouse=True)
def _restore_workdash_host():
    """Restore WORKDASH_HOST around every test.

    Startup writes the resolved address into os.environ directly (that is how the
    Zellij session and its panes inherit it), and monkeypatch records no undo for a
    key that is absent, so snapshot and restore it explicitly.
    """
    missing = object()
    original = os.environ.get("WORKDASH_HOST", missing)
    yield
    if original is missing:
        os.environ.pop("WORKDASH_HOST", None)
    else:
        os.environ["WORKDASH_HOST"] = original


@pytest.fixture(autouse=True)
def _dashboard_records_in_tmp_path(tmp_path, tmp_path_factory, monkeypatch):
    """Keep dashboard session records away from the developer's own config directory.

    The config-read seam points at a temporary config whose workdir is the
    test's tmp_path, so records land in ``tmp_path/data/sessions``. The config
    file itself lives in the session base directory, not tmp_path, so tests
    that enumerate their tmp_path contents are unaffected.
    """

    config_path = tmp_path_factory.getbasetemp() / "workdash-test-config.json"
    config_path.write_text(json.dumps({"workdir": str(tmp_path)}))
    monkeypatch.setattr("workdash.dashboard_record.CONFIG_PATH", config_path)


@pytest.fixture(autouse=True)
def _no_answering_dashboard(monkeypatch):
    """Keep dashboard startup from probing a dashboard that may run on this machine."""

    monkeypatch.setattr(
        "workdash.control.client.probe_dashboard_session", lambda address, **_kwargs: None
    )


@pytest.fixture
def checkout_setup_threads(monkeypatch):
    """Observe contention on the real setup lock and bound worker shutdown."""
    from workdash import repo_worktree

    lock = repo_worktree._SETUP_LOCK
    waiting = Event()

    def acquire(*, blocking=True):
        if lock.acquire(blocking=False):
            return True
        waiting.set()
        return blocking and lock.acquire()

    monkeypatch.setattr(
        repo_worktree,
        "_SETUP_LOCK",
        MagicMock(
            acquire=acquire,
            release=lock.release,
            __enter__=Mock(side_effect=acquire),
            __exit__=Mock(side_effect=lambda *_: lock.release()),
        ),
    )
    workers = []

    def start(action, *args, **kwargs):
        result = Future()

        def run():
            try:
                result.set_result(action(*args, **kwargs))
            except BaseException as error:
                result.set_exception(error)

        worker = Thread(target=run, daemon=True)
        worker.start()
        workers.append(worker)
        return result

    yield start, waiting
    for worker in workers:
        worker.join(timeout=5)
    assert not any(worker.is_alive() for worker in workers)


@pytest.fixture
def manual_autodispatch_poll(monkeypatch):
    """Drive real panel refreshes without racing the periodic refresh."""

    def disable_periodic_poll(app):
        panel = app.autodispatch_panel
        monkeypatch.setattr(panel, "set_interval", Mock())
        return panel._poll_autodispatch_progress

    return disable_periodic_poll


@pytest.fixture
def fake_branch_gh(monkeypatch):
    """Let branch lookups share a command stub with the synchronous gh calls in these tests."""

    async def spawn(*command, stdout, stderr, **kwargs):
        command = list(command)
        try:
            result = subprocess.run(command, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as error:
            result = error
        stdout.write((result.stdout or "").encode())
        stderr.write((result.stderr or "").encode())
        return Mock(wait=AsyncMock(return_value=result.returncode))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)


@pytest.fixture
def quit_branchdiff_in_zellij(tmp_path, monkeypatch):
    """Drive branchdiff in a private Zellij session with a slow GitHub lookup."""
    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")

    from test_zellij_integration import _SHELL_READY, private_live_zellij_session

    def quit_while_loading(repo, *, refresh=False):
        src = Path(__file__).resolve().parents[1] / "src"
        monkeypatch.setenv("PYTHONPATH", str(src))
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
        monkeypatch.setenv("COLORTERM", "truecolor")
        if refresh:
            lookup = [
                "pr",
                "view",
                "7",
                "--repo",
                "owner/repo",
                "--json",
                "number,title,url,state,isDraft",
            ]
        else:
            lookup = [
                "api",
                "-X",
                "GET",
                "repos/owner/repo/pulls",
                "-f",
                "state=open",
                "-f",
                "head=owner:feature",
                "-f",
                "base=main",
                "-F",
                "per_page=1",
                "--hostname",
                "github.com",
            ]
        graphql = ["api", "graphql"]
        if not refresh:
            graphql.extend(["--hostname", "github.com"])
        graphql.append("-f")
        slow_call = "metadata" if refresh else "graphql"
        pid_path = tmp_path / "slow-gh-pid"
        stall = tmp_path / "stall-gh"
        gh = bin_dir / "gh"
        gh.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\n"
            "from pathlib import Path\n"
            f"pid_path = Path({str(pid_path)!r})\n"
            f"stall = Path({str(stall)!r})\n"
            "args = sys.argv[1:]\n"
            f"if args == {lookup!r}:\n"
            "    call = 'metadata'\n"
            "    payload = dict(number=7, title='A long PR title ' * 10, state='OPEN', "
            "url='https://github.com/owner/repo/pull/7')\n"
            "    if args[0] == 'api':\n"
            "        payload['html_url'] = payload.pop('url')\n"
            "        payload['state'] = 'open'\n"
            "        payload = [payload]\n"
            f"elif args[:-1] == {graphql!r}:\n"
            '    assert \'owner: "owner", name: "repo"\' in args[-1], args\n'
            "    assert 'pullRequest(number: 7)' in args[-1], args\n"
            "    call = 'graphql'\n"
            "    payload = dict(data=dict(repository=dict(pullRequest="
            "dict(closingIssuesReferences=dict(nodes=[])))))\n"
            "else:\n"
            "    sys.exit(f'Unexpected gh invocation: {args}')\n"
            f"if call == {slow_call!r} and stall.exists():\n"
            "    ready = pid_path.with_suffix('.tmp')\n"
            "    ready.write_text(str(os.getpid()))\n"
            "    ready.replace(pid_path)\n"
            "    time.sleep(8)\n"
            "print(json.dumps(payload))\n"
        )
        gh.chmod(0o755)
        if not refresh:
            stall.touch()

        with private_live_zellij_session(monkeypatch, width=82) as name:

            def action(*args):
                return subprocess.run(
                    [zellij, "-s", name, "action", *args],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=3,
                ).stdout

            def wait_for(read, predicate, *, timeout=4):
                deadline = time.monotonic() + timeout
                while True:
                    value = read()
                    if predicate(value):
                        return value
                    assert time.monotonic() < deadline, value
                    time.sleep(0.05)

            action("new-pane", "--direction", "right", "--cwd", str(repo), "--", "/bin/sh")

            def dump():
                return action("dump-screen")

            def panes():
                return {
                    pane["id"]: pane["is_fullscreen"]
                    for pane in json.loads(action("list-panes", "--json"))
                    if not pane["is_plugin"]
                }

            wait_for(dump, lambda screen: _SHELL_READY.strip() in screen)
            tiled = panes()
            assert len(tiled) == 2 and not any(tiled.values()), tiled
            args = [sys.executable, "-m", "workdash", "branchdiff"]
            if refresh:
                args += ["main", "--pull-request", "owner/repo#7"]
            command = shlex.join(args)
            action("write-chars", f"{command} && printf 'returned-%s\\n' to-shell")
            action("write", "13")
            wait_for(dump, lambda screen: "new renderer" in screen)
            if refresh:
                screen = wait_for(
                    dump, lambda screen: "PR #7 OPEN" in screen and "Changed Files" in screen
                )
                rows = screen.splitlines()
                index = next(i for i, row in enumerate(rows) if "branch: feature" in row)
                assert "PR #7 OPEN" in rows[index + 1] and "…" in rows[index + 1]
                assert "Changed Files" in rows[index + 2], screen
                assert "https://github.com/owner/repo/pull/7" not in screen

                stall.touch()
                action("write-chars", "r")
            gh_pid = int(wait_for(lambda: pid_path.read_text() if pid_path.exists() else "", bool))
            screen = wait_for(dump, lambda screen: "PR: loading" in screen)
            assert "branch: feature" in screen and "HEAD:" in screen, screen
            assert "PR #7" not in screen, screen
            fullscreen = any(panes().values())
            os.kill(gh_pid, 0)
            started = time.monotonic()
            action("write-chars", "q")
            wait_for(dump, lambda screen: "returned-to-shell" in screen, timeout=2)
            assert time.monotonic() - started < 2, "branchdiff did not return promptly"
            with pytest.raises(ProcessLookupError):
                os.kill(gh_pid, 0)
            return fullscreen, panes() == tiled

    return quit_while_loading


def stub_review_git(monkeypatch, session):
    """Use distinct checkout directories when the test is not about Git worktrees."""
    monkeypatch.setattr(session.git, "repository_matches", lambda *_: True)
    monkeypatch.setattr(
        session.backend.github_client, "clone_repository", lambda _repo, path: path.mkdir()
    )
    monkeypatch.setattr(
        session.git, "fetch_pull_request_head", lambda _, ref, *args, **kwargs: ("origin", ref)
    )
    monkeypatch.setattr(session.git, "fetch_review_base", lambda *_: "test-base")
    add = MagicMock(side_effect=lambda _repo, path, _head: path.mkdir())
    monkeypatch.setattr(session.git, "add_detached_worktree", add)
    monkeypatch.setattr(session.git, "get_head_sha", lambda _: add.call_args.args[-1])
    monkeypatch.setattr(session.git, "get_current_branch", lambda _: "HEAD")
    monkeypatch.setattr(
        session.git, "remove_worktree", lambda _repo, path, **_: shutil.rmtree(path)
    )


def stub_session_dispatch(monkeypatch, session):
    """Keep session lifecycle tests at the dispatch boundary."""
    from workdash.control.session import WorkdashSession

    original = session._dispatch_once

    def dispatch(**kwargs):
        method = session.dispatch_once
        if getattr(method, "__func__", None) is WorkdashSession.dispatch_once:
            return original(**kwargs)
        for name in ("exclude_item_id", "resume_pull_request", "automerge", "take_over"):
            kwargs.pop(name, None)
        return method(**kwargs)

    monkeypatch.setattr(session, "_dispatch_once", dispatch)
