"""The birdview page renders the JSON API snapshot in a real browser."""

import json
import os
import shutil
import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bdd.steps.common import NOW_UTC, make_valid_config, make_work_item
from workdash.control.httpserver.app import WorkdashControlServer
from workdash.control.session import WorkdashSession


@pytest.mark.browser
def test_birdview_page_renders_the_snapshot_and_its_error_state(tmp_path, monkeypatch):
    browser = (
        os.environ.get("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
    )
    node = shutil.which("node")
    if not browser or not node:
        pytest.fail("Chromium and Node.js with built-in WebSocket are required")
    if subprocess.run(
        [node, "-e", "process.exit(typeof WebSocket === 'function' ? 0 : 1)"], check=False
    ).returncode:
        pytest.fail("Node.js with built-in WebSocket is required")

    items = [
        make_work_item(
            number=n,
            title=f"Issue {n}",
            url=f"https://github.com/owner/repo/issues/{n}",
            updated_at=NOW_UTC - timedelta(minutes=n),
        )
        for n in range(1, 13)
    ]
    # GitHub titles are external data: the page must render them as text, never as markup.
    items[1] = replace(items[1], title='<img src=x onerror="window.pwned = true">')
    session = WorkdashSession(
        config=replace(make_valid_config(), workdir=str(tmp_path)),
        backend=SimpleNamespace(github_client=MagicMock()),
        work_items=items,
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 0),
    )
    session.tmpdir_cleaner = None
    monkeypatch.setattr(
        session,
        "autodispatch_sessions",
        lambda: [
            {
                "status": "running",
                "scope": items[0].url,
                "current_item": "owner/repo#ISSUE-1",
                "pane_id": "terminal_3",
                "stage": "developing",
                "agent": "claude",
                "iteration": 2,
            }
        ],
    )
    monkeypatch.setattr(
        "workdash.control.session.launcher.zellij.list_workdash_panes", lambda _: []
    )
    monkeypatch.setattr(
        "workdash.control.session.existing_worktree_path", lambda *args, **kwargs: None
    )
    server = WorkdashControlServer(session)
    helper = Path(__file__).with_name("browser_birdview.mjs")

    def load_page(profile, url):
        result = subprocess.run(
            [node, str(helper), browser, str(tmp_path / profile), url],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return json.loads(result.stdout)

    try:
        server.start()
        url = f"http://127.0.0.1:{server._httpds[0].server_port}/birdview"
        state = load_page("profile-content", url)
        assert "error" not in state, state
        assert any(
            "owner/repo#ISSUE-1" in text and "developing" in text and "terminal_3" in text
            for text in state["autodispatch"]
        ), state
        recent = state["recent"]
        # The page asks for top: 10: twelve items yield ten rows and an omission note.
        assert len(recent) == 10
        assert state["notes"] == ["… and 2 more"]
        assert any(
            item["href"] == "https://github.com/owner/repo/issues/1" and "Issue 1" in item["text"]
            for item in recent
        )
        assert any("<img src=x" in item["text"] for item in recent)
        assert state["images"] == 0
        assert state["pwned"] is False

        # Without a Zellij session the API call fails; the page must show its error state.
        session.zellij_session = None
        state = load_page("profile-error", url)
        assert state["error"].startswith("Could not load the birdview"), state
    finally:
        server.stop()
