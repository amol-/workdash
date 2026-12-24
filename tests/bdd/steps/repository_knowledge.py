import json
import os
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from wsgiref.simple_server import make_server

import pytest
from pytest_bdd import given, then, when

from workdash.control.httpserver.app import make_control_app
from workdash.launcher import build_launch_agent_prompt
from workdash.models import WorkItem, WorkItemKind, WorkItemType

from .common import make_work_item


@pytest.fixture
def knowledge_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / ".config/workdash"


@given("Workdash has an analysis for a repository", target_fixture="knowledge_items")
def cached_analysis(knowledge_root):
    analyses = knowledge_root / "cache" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "owner_repo_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "owner_repo_ISSUE-1.md").write_text("Analysis for the coding agent")
    return []


@given(
    "the dashboard shows a repository with no existing notes or analyses",
    target_fixture="knowledge_items",
)
def empty_repository():
    return [make_work_item(repo="owner/repo")]


@pytest.fixture
def knowledge(tmp_path, knowledge_root, knowledge_items):
    cli = os.environ.get("JOPLIN_CLI")
    if not cli:
        pytest.skip("set JOPLIN_CLI to run real Joplin acceptance")
    session = SimpleNamespace(
        webdav_cache_root=knowledge_root / "cache", work_items=knowledge_items
    )
    app = make_control_app(session, server_version="test")
    server = make_server("127.0.0.1", 0, app)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()

    def joplin(*args):
        return subprocess.run(
            [cli, "--profile", str(tmp_path / "profile"), *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=90,
        ).stdout

    try:
        joplin("config", "revisionService.enabled", "false")
        joplin("config", "sync.target", "5")
        joplin("config", "sync.5.path", f"http://127.0.0.1:{server.server_port}/webdav/")
        yield {"root": knowledge_root, "joplin": joplin}
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@when("I sync Joplin with the running Workdash dashboard")
def sync(knowledge):
    knowledge["joplin"]("sync")


@then("I can read the analysis in the repository analyses notebook")
def read_analysis(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", "analyses")
    assert "Analysis for the coding agent" in joplin("cat", "ISSUE-1")


@then("the repository has an empty notes notebook in Joplin")
def empty_notes(knowledge):
    joplin = knowledge["joplin"]
    assert "owner__repo" in joplin("ls", "/")
    joplin("use", "notes")
    assert not joplin("ls").strip()


@when("I add a note to the repository notes notebook and sync")
def add_note(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", "notes")
    joplin("mknote", "My note")
    joplin("set", "My note", "body", "Useful context")
    joplin("sync")


@then("a coding agent can find the note in the repository notes directory")
def notes_available(knowledge):
    now = datetime.now(UTC)
    item = WorkItem(
        kind=WorkItemKind.ASSIGNED_ISSUE,
        item_type=WorkItemType.ISSUE,
        repo="owner/repo",
        number=1,
        title="Implement issue",
        created_at=now,
        updated_at=now,
        url="https://github.com/owner/repo/issues/1",
    )
    prompt = build_launch_agent_prompt(item=item, github_context={}, repo_path="/checkout")
    notes_line = next(
        line for line in prompt.splitlines() if line.startswith("- repository notes: ")
    )
    notes = Path(notes_line.removeprefix("- repository notes: "))
    assert notes == knowledge["root"] / "notes/owner/repo"
    (note,) = notes.glob("*.md")
    assert "Useful context" in note.read_text()
    assert "Useful context" not in prompt
