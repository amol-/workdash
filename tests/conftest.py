"""Shared fixtures for the whole test suite."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from wsgiref.simple_server import WSGIServer

import pytest
from capture.zellij_teardown import teardown_zellij


@pytest.fixture(autouse=True)
def _fast_http_server_shutdown(monkeypatch):
    """Avoid waiting up to half a second for idle test servers to stop."""
    serve_forever = WSGIServer.serve_forever

    def serve_with_short_poll(server, poll_interval=0.01):
        return serve_forever(server, poll_interval=poll_interval)

    monkeypatch.setattr(WSGIServer, "serve_forever", serve_with_short_poll)


@pytest.fixture(scope="session", autouse=True)
def shared_zellij_server():
    """One Zellij socket dir for the whole pytest session, with a single server.

    The directory name embeds the pid and, under pytest-xdist, the worker id, so
    every worker process automatically gets its own server without the suite
    depending on the xdist plugin. Each test keeps its own uniquely-named Zellij
    session inside the shared dir and cleans up only its own sessions; teardown
    here deletes leftover sessions and kills the server under this dir.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    prefix = f"wd-z{os.getpid()}-" + (f"{worker}-" if worker else "")
    socket_dir = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    previous_socket_dir = os.environ.get("ZELLIJ_SOCKET_DIR")
    removed = {
        key: os.environ.pop(key)
        for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID")
        if key in os.environ
    }
    os.environ["ZELLIJ_SOCKET_DIR"] = socket_dir
    try:
        yield socket_dir
    finally:
        os.environ.pop("ZELLIJ_SOCKET_DIR", None)
        if previous_socket_dir is not None:
            os.environ["ZELLIJ_SOCKET_DIR"] = previous_socket_dir
        os.environ.update(removed)
        _teardown_shared_zellij_server(socket_dir)


def _teardown_shared_zellij_server(socket_dir):
    # Worker sessions do not share a cache; never delete from the user's cache.
    env = {
        **os.environ,
        "ZELLIJ_SOCKET_DIR": socket_dir,
        "XDG_CACHE_HOME": str(Path(socket_dir) / "cleanup-cache"),
    }
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        env.pop(key, None)
    teardown_zellij(shutil.which("zellij"), env)
    shutil.rmtree(socket_dir)


@pytest.fixture(autouse=True)
def _server_log_in_tmp_path(tmp_path, monkeypatch):
    """Keep server starts in tests away from the developer's own diagnostic log."""

    monkeypatch.setattr("workdash.control.SERVER_LOG_PATH", tmp_path / "workdash.log")


@pytest.fixture(autouse=True)
def _not_inside_zellij(monkeypatch):
    """Keep the suite independent of the Zellij pane pytest itself runs in."""

    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        monkeypatch.delenv(key, raising=False)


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
def _dashboard_records_in_tmp_path(tmp_path, monkeypatch):
    """Keep dashboard session records away from the developer's own config directory."""

    monkeypatch.setattr("workdash.dashboard_record.SESSIONS_DIR", tmp_path / "sessions")


@pytest.fixture(autouse=True)
def _no_answering_dashboard(monkeypatch):
    """Keep dashboard startup from probing a dashboard that may run on this machine."""

    monkeypatch.setattr("workdash.control.probe_dashboard_session", lambda address, **_kwargs: None)
