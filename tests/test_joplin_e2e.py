"""Real Joplin sync; set JOPLIN_CLI to an installed Joplin terminal client."""

import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
from wsgiref.simple_server import make_server

import pytest

from workdash.control.httpserver.app import make_control_app


def test_joplin_syncs_analysis_and_notes(tmp_path):
    cli = os.environ.get("JOPLIN_CLI")
    if not cli:
        pytest.skip("set JOPLIN_CLI to run the real Joplin sync test")
    analyses = tmp_path / "cache/analyses"
    analyses.mkdir(parents=True)
    (analyses / "owner_repo_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "owner_repo_ISSUE-1.md").write_text("Analysis for the coding agent")
    notes = tmp_path / "notes/owner/repo"
    memory = tmp_path / "memory/owner/repo"
    notes.mkdir(parents=True)
    memory.mkdir(parents=True)
    local_note = notes / "local.md"
    local_memory = memory / "memory.md"
    local_note.write_text("# Local note\n\nLocal note content")
    local_memory.write_text("# Local memory\n\nLocal memory content")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session, server_version="test")
    downloaded = []
    underlying_app = app

    def app(environ, start_response):
        if environ["REQUEST_METHOD"] == "GET" and re.fullmatch(
            r"/webdav/[0-9a-f]{32}\.md", environ.get("PATH_INFO", "")
        ):
            downloaded.append(environ["PATH_INFO"])
        return underlying_app(environ, start_response)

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
        joplin("sync")
        server.shutdown()
        thread.join()
        port = server.server_port
        server.server_close()
        server = make_server("127.0.0.1", port, app)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        joplin("sync")
        downloaded.clear()
        joplin("sync")
        assert downloaded == []
        assert "false" in joplin("config", "revisionService.enabled").lower()
        assert not (tmp_path / "cache/joplin-info.json").exists()
        tree = joplin("ls", "-l", "/")
        assert "Workdash" in tree
        assert "owner__repo" in tree
        with sqlite3.connect(tmp_path / "profile/database.sqlite") as db:
            folders = dict(db.execute("SELECT title, parent_id FROM folders"))
            root_id = db.execute("SELECT id FROM folders WHERE title = 'Workdash'").fetchone()[0]
            assert folders["owner__repo"] == root_id
        joplin("use", "analyses")
        assert "Analysis for the coding agent" in joplin("cat", "ISSUE-1")
        joplin("use", "notes")
        assert "Local note content" in joplin("cat", "Local note")
        joplin("use", "memory")
        assert "Local memory content" in joplin("cat", "Local memory")
        time.sleep(2)
        local_note.write_text("# Local note\n\nUpdated local note")
        local_memory.write_text("# Local memory\n\nUpdated local memory")
        joplin("sync")
        assert "Updated local memory" in joplin("cat", "Local memory")
        joplin("use", "notes")
        assert "Updated local note" in joplin("cat", "Local note")
        joplin("use", "memory")
        joplin("set", "Local memory", "body", "Edited in Joplin")
        joplin("sync")
        assert "Edited in Joplin" in local_memory.read_text()
        joplin("use", "notes")
        joplin("mknote", "My note")
        joplin("set", "My note", "body", "# Architecture\n\nUseful context")
        joplin("sync")
        (note,) = (path for path in notes.glob("*.md") if path != local_note)
        assert "# Architecture\n\nUseful context" in note.read_text()
        second = tmp_path / "second-profile"

        def other(*args):
            return subprocess.run(
                [cli, "--profile", str(second), *args],
                capture_output=True,
                text=True,
                check=True,
                timeout=90,
            ).stdout

        other("config", "revisionService.enabled", "false")
        other("config", "sync.target", "5")
        other("config", "sync.5.path", f"http://127.0.0.1:{server.server_port}/webdav/")
        other("sync")
        other("use", "notes")
        assert other("cat", "My note").strip() == "My note\n\n# Architecture\n\nUseful context"
        joplin("set", "My note", "body", "Updated context")
        joplin("sync")
        assert "Updated context" in note.read_text()
        other("sync")
        assert other("cat", "My note").strip() == "My note\n\nUpdated context"
        base = int(time.time()) - 20
        local_note = notes / "same-second.md"
        local_note.write_text("# Same-second note\n\nFirst same-second version")
        os.utime(local_note, (base + 0.1, base + 0.1))
        local_memory.write_text("# Local memory\n\nNewer unrelated item")
        os.utime(local_memory, (base + 10, base + 10))
        joplin("sync")
        other("sync")
        other("use", "notes")
        assert "First same-second version" in other("cat", "Same-second note")
        local_note.write_text("# Same-second note\n\nSecond same-second version")
        os.utime(local_note, (base + 0.1, base + 0.1))
        underlying_app = make_control_app(session, server_version="test")
        joplin("sync")
        other("sync")
        joplin("use", "notes")
        assert "Second same-second version" in joplin("cat", "Same-second note")
        assert "Second same-second version" in other("cat", "Same-second note")

        session.work_items = [SimpleNamespace(repo="owner/new-repo", todo_target=None)]
        joplin("sync")
        assert "owner__new-repo" in joplin("ls", "-l", "/")
        downloaded.clear()
        joplin("sync")
        assert downloaded == []
        with sqlite3.connect(tmp_path / "profile/database.sqlite") as db:
            assert db.execute(
                "SELECT COUNT(*) FROM folders child JOIN folders repo ON child.parent_id = repo.id "
                "WHERE child.title = 'notes' AND repo.title = 'owner__new-repo'"
            ).fetchone() == (1,)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_joplin_syncs_newly_visible_memory_after_analysis_is_removed(tmp_path):
    cli = os.environ.get("JOPLIN_CLI")
    if not cli:
        pytest.skip("set JOPLIN_CLI to run the real Joplin sync test")
    cache = tmp_path / "cache"
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "Team_Project_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "Team/Project", "number": 1, "item_type": "issue"}})
    )
    analysis = analyses / "Team_Project_ISSUE-1.md"
    analysis.write_text("Original analysis")
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[todo])
    server = make_server("127.0.0.1", 0, make_control_app(session))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    profile = tmp_path / "profile"

    def joplin(*args):
        return subprocess.run(
            [cli, "--profile", str(profile), *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=90,
        ).stdout

    try:
        joplin("config", "revisionService.enabled", "false")
        joplin("config", "sync.target", "5")
        joplin("config", "sync.5.path", f"http://127.0.0.1:{server.server_port}/webdav/")
        joplin("sync")
        with sqlite3.connect(profile / "database.sqlite") as db:
            repo_id = db.execute("SELECT id FROM folders WHERE title = 'Team__Project'").fetchone()[
                0
            ]
            notes_id = db.execute(
                "SELECT id FROM folders WHERE title = 'notes' AND parent_id = ?", (repo_id,)
            ).fetchone()[0]

        analysis.unlink()
        memory = tmp_path / "memory/Team/Project"
        memory.mkdir(parents=True)
        (memory / "guide.md").write_text("# Guide\n\nOriginal memory body")
        session.work_items.append(SimpleNamespace(repo="owner/another", todo_target=None))
        joplin("sync")
        with sqlite3.connect(profile / "database.sqlite") as db:
            assert db.execute("SELECT 1 FROM folders WHERE title = 'owner__another'").fetchone()
            assert not db.execute("SELECT 1 FROM folders WHERE title = 'memory'").fetchone()

        joplin("use", notes_id)
        joplin("mknote", "First note")
        joplin("sync")
        assert list((tmp_path / "notes/Team/Project").glob("*.md"))
        joplin("use", "memory")
        assert "Original memory body" in joplin("cat", "Guide")
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
