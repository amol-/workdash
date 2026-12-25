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


@given(
    "the dashboard shows only a todo targeting a different repository",
    target_fixture="knowledge_items",
)
def targeted_todo():
    item = make_work_item(repo="owner/todos")
    item.todo_target = "git@github.com:owner/repo.git"
    return [item]


@given(
    "the dashboard shows a repository with memory but no notes or analyses",
    target_fixture="knowledge_items",
)
def repository_with_memory(knowledge_root):
    memory = knowledge_root / "memory/owner/repo"
    memory.mkdir(parents=True)
    (memory / "guide.md").write_text("# Guide\n\nOriginal memory body")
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
        yield {"root": knowledge_root, "joplin": joplin, "server": server}
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@when("I sync Joplin with the running Workdash dashboard")
def sync(knowledge):
    assert "fail-safe" not in knowledge["joplin"]("sync").lower()


@then("I can read the analysis in the repository analyses notebook")
def read_analysis(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", repository_notebooks(knowledge)["analyses"])
    assert "Analysis for the coding agent" in joplin("cat", "ISSUE-1")


@then("the repository has an empty notes notebook in Joplin")
def empty_notes(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", repository_notebooks(knowledge)["notes"])
    assert not joplin("ls").strip()


@when("a dashboard refresh replaces that repository with another")
def refresh_dashboard(knowledge_items):
    knowledge_items[:] = [make_work_item(repo="owner/new-repo")]


@when("I restart Workdash")
@when("I restart Workdash with only the replacement repository on the dashboard")
def restart(knowledge, knowledge_items):
    session = SimpleNamespace(
        webdav_cache_root=knowledge["root"] / "cache", work_items=knowledge_items
    )
    knowledge["server"].set_app(make_control_app(session, server_version="test"))


@then("both repositories have notes notebooks in Joplin")
def both_repositories(knowledge):
    children = notebook_children(knowledge)
    repos = children[children[""]["Workdash"]]
    assert all("notes" in children[repos[repo]] for repo in ("owner__repo", "owner__new-repo"))


@then("Joplin offers a notes notebook for the target but not the todo repository")
def todo_notebook(knowledge):
    children = notebook_children(knowledge)
    repos = children[children[""]["Workdash"]]
    assert "notes" in children[repos["owner__repo"]]
    assert "owner__todos" not in repos


@then("the repository memory is not yet visible in Joplin")
def memory_hidden(knowledge):
    assert "memory" not in repository_notebooks(knowledge)


@then("I can read the original memory in the repository memory notebook")
def memory_available(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", repository_notebooks(knowledge)["memory"])
    assert "Original memory body" in joplin("cat", "Guide")


@when("I add a note to the repository notes notebook and sync")
@when("I add a note to the original repository notes notebook and sync")
def add_note(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", repository_notebooks(knowledge)["notes"])
    joplin("mknote", "My note")
    joplin("set", "My note", "body", "Useful context")
    sync(knowledge)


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


def notebook_children(knowledge):
    children = {}
    for notebook in json.loads(knowledge["joplin"]("ls", "/", "--format", "json")):
        children.setdefault(notebook["parent_id"], {})[notebook["title"]] = notebook["id"]
    return children


def repository_notebooks(knowledge):
    children = notebook_children(knowledge)
    return children[children[children[""]["Workdash"]]["owner__repo"]]
