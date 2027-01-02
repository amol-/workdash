import json
import os
import subprocess
import threading
from pathlib import Path
from wsgiref.simple_server import make_server

import pytest
from pytest_bdd import given, then, when

from workdash.control.httpserver.app import make_control_app
from workdash.launcher import build_launch_agent_prompt

from .common import ensure_api_session, make_work_item


@given("Workdash has an analysis for a repository", target_fixture="knowledge")
def knowledge(tmp_path):
    cli = os.environ.get("JOPLIN_CLI")
    if not cli:
        pytest.skip("set JOPLIN_CLI to run real Joplin acceptance")
    workdir = tmp_path / "wrk"
    data = workdir / "data"
    analyses = data / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "ISSUE-1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "ISSUE-1.md").write_text("Analysis for the coding agent")
    state = {"zellij_session": None}
    session = ensure_api_session(state, [make_work_item()], tmp_path)
    session.backend.analysis_cache.root = data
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
        yield {"workdir": workdir, "joplin": joplin, "state": state, "session": session}
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@when("I sync Joplin with the running Workdash dashboard")
@when("I sync Joplin again")
def sync(knowledge):
    knowledge["joplin"]("sync")


@then("I can read the analysis in the repository analyses notebook")
def read_analysis(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", "analyses")
    assert "Analysis for the coding agent" in joplin("cat", "ISSUE-1")


@when("I refresh Workdash and it shows work for another repository with no notes or analyses")
def refresh(knowledge):
    joplin = knowledge["joplin"]
    assert "owner__new" not in joplin("ls", "/")
    item = make_work_item(repo="owner/new")
    knowledge["item"] = item
    knowledge["state"]["refreshed_items"] = [*knowledge["session"].work_items, item]
    knowledge["session"].list_items(refresh=True)


@then("the newly listed repository has a notes notebook in Joplin")
def find_notes(knowledge):
    folders = json.loads(knowledge["joplin"]("ls", "/", "--format", "json"))
    (repo,) = (folder for folder in folders if folder["title"] == "owner__new")
    (notes,) = (
        folder
        for folder in folders
        if folder["title"] == "notes" and folder["parent_id"] == repo["id"]
    )
    knowledge["notes_id"] = notes["id"]


@when("I add a note to that notebook and sync")
def add_note(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", knowledge["notes_id"])
    joplin("mknote", "My note")
    joplin("set", "My note", "body", "Useful context")
    joplin("sync")


@then("a coding agent can find the note in the repository notes directory")
def notes_available(knowledge):
    prompt = build_launch_agent_prompt(
        item=knowledge["item"],
        github_context={},
        repo_path="/checkout",
        workdir=str(knowledge["workdir"]),
    )
    notes_line = next(
        line for line in prompt.splitlines() if line.startswith("- repository notes: ")
    )
    notes = Path(notes_line.removeprefix("- repository notes: "))
    assert notes == knowledge["workdir"] / "data" / "owner" / "new" / "notes"
    (note,) = notes.glob("*.md")
    assert "Useful context" in note.read_text()
    assert "Useful context" not in prompt


@when("I trash the analysis in Joplin and sync")
def trash_analysis(knowledge):
    joplin = knowledge["joplin"]
    joplin("use", "analyses")
    joplin("rmnote", "ISSUE-1", "-f")
    # The Joplin CLI exits zero even when sync reports errors, so check the output.
    assert "Last error" not in joplin("sync")


@then("the analysis file on disk is unchanged")
def analysis_unchanged(knowledge):
    analysis = knowledge["workdir"] / "data" / "owner" / "repo" / "analyses" / "ISSUE-1.md"
    assert analysis.read_text() == "Analysis for the coding agent"


@when("I add a note in Joplin and sync")
def add_note_and_sync(knowledge):
    joplin = knowledge["joplin"]
    folders = json.loads(joplin("ls", "/", "--format", "json"))
    (repo,) = (folder for folder in folders if folder["title"] == "owner__repo")
    (notes,) = (
        folder
        for folder in folders
        if folder["title"] == "notes" and folder["parent_id"] == repo["id"]
    )
    joplin("use", notes["id"])
    joplin("mknote", "Sync note")
    joplin("set", "Sync note", "body", "Still syncing")
    assert "Last error" not in joplin("sync")


@then("the note is stored in the repository notes directory")
def note_stored(knowledge):
    notes = knowledge["workdir"] / "data" / "owner" / "repo" / "notes"
    (note,) = notes.glob("*.md")
    assert "Still syncing" in note.read_text()
