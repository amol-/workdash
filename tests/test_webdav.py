import builtins
import fcntl
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from io import BytesIO
from os import geteuid, utime
from threading import Event
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from webob import Request

from workdash.control.httpserver.app import make_control_app
from workdash.repository_knowledge import notebook_inventory, repository_notes_path


def test_joplin_can_read_analyses_without_access_to_control_state(tmp_path):
    cache = tmp_path / "cache"
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    metadata = {"work_item": {"repo": "owner/repo", "number": 42, "item_type": "issue"}}
    (analyses / "owner_repo_ISSUE42.json").write_text(json.dumps(metadata))
    analysis = analyses / "owner_repo_ISSUE-42.md"
    analysis.write_text("The analysis body")
    (analyses / "owner_repo_ISSUE43.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 43, "item_type": "issue"}})
    )
    (analyses / "owner_repo_ISSUE43.md").write_text("legacy ignored")
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[])
    app = make_control_app(session, server_version="test")

    def request(path, method="GET", **headers):
        return Request.blank(
            path, method=method, headers=headers, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND", Depth="1")
    assert listing.status_int == 207
    hrefs = [node.text for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")]
    items = [href for href in hrefs if href.endswith(".md")]
    assert len(items) == 5
    contents = [request(item).text for item in items]
    folder = next(item for item in contents if item.startswith("analyses\n"))
    note = next(item for item in contents if "type_: 1" in item)
    assert "ISSUE-42\n\nThe analysis body" in note
    assert all("legacy ignored" not in content for content in contents)
    assert request("/webdav/owner__repo/analyses/ISSUE-43.md").status_int == 404
    assert f"parent_id: {folder.split('id: ')[1].splitlines()[0]}" in note
    analysis.write_text("Updated analysis")
    assert "Updated analysis" in request(items[contents.index(note)]).text
    assert request(items[0], "PUT").status_int == 403
    assert request("/webdav/owner_repo_ISSUE42.json").status_int == 404
    assert request("/api/v0/info").status_int == 403
    assert not (tmp_path / ".joplin-notebooks").exists()


def test_webdav_applies_browser_guards_before_dispatch(tmp_path):
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=[])
    app = make_control_app(session, accepted_ips=("192.0.2.0/24",), server_version="test")

    def request(method, path="/webdav/", *, peer="127.0.0.1", **headers):
        return Request.blank(
            path, method=method, headers=headers, environ={"REMOTE_ADDR": peer}
        ).get_response(app)

    denied = request("PROPFIND", peer="198.51.100.10")
    assert denied.status_int == 403
    assert denied.json == {
        "ok": False,
        "error": {
            "code": "forbidden",
            "message": "Workdash server does not accept this source IP.",
        },
    }
    allowed = request("PROPFIND", peer="192.0.2.10")
    assert allowed.status_int == 207
    assert allowed.headers["DAV"] == "1"

    assert request("OPTIONS").headers["DAV"] == "1"
    assert request("OPTIONS", "/webdav-other/").json["error"]["code"] == "forbidden"
    origin = "https://example.com"
    version_header = {"X-Workdash": "test"}
    preflight = request("OPTIONS", Origin=origin, **version_header)
    assert preflight.status_int == 403
    assert preflight.json["error"]["message"] == "Cross-origin preflights are denied."
    mismatched = request("PROPFIND", Origin=origin, **{"X-Workdash": "wrong"})
    assert mismatched.json["error"]["code"] == "version_mismatch"
    assert request("PROPFIND", Origin=origin, **version_header).status_int == 207


def test_joplin_can_sync_repository_notes(tmp_path):
    notes = tmp_path / "notes" / "owner" / "repo"
    notes.mkdir(parents=True)
    existing = notes / "ideas.md"
    existing.write_text("# Ideas\n\nOriginal body\n")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session, server_version="test")

    def request(path, method="GET", body=None, **headers):
        return Request.blank(
            path,
            method=method,
            body=body,
            headers=headers,
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND", Depth="1")
    items = [
        node.text
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md")
    ]
    contents = {item: request(item).text for item in items}
    folder = next(value for value in contents.values() if value.startswith("notes\n"))
    note_path = next(path for path, value in contents.items() if "type_: 1" in value)
    folder_id = folder.split("id: ")[1].splitlines()[0]
    note_id = note_path.rsplit("/", 1)[1][:-3]
    assert contents[note_path].startswith("Ideas\n\n# Ideas\n\nOriginal body")
    updated = f"Renamed\n\nUpdated body\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1"
    assert request(note_path, "PUT", updated.encode()).status_int in (200, 201, 204)
    assert "Updated body" in existing.read_text()
    assert request(note_path).text.startswith("Renamed\n\n")
    new_id = "a" * 32
    new = f"New note\n\nNew body\n\nid: {new_id}\nparent_id: {folder_id}\ntype_: 1"
    assert request(f"/webdav/{new_id}.md", "PUT", new.encode()).status_int in (200, 201, 204)
    assert "New body" in next(notes.glob(f"{new_id}--*.md")).read_text()
    assert request(f"/webdav/{new_id}.md").text.startswith("New note\n\n")
    assert request(note_path, "DELETE").status_int in (200, 204)
    assert not existing.exists()
    assert request(note_path).status_int == 404


def test_joplin_rejects_writes_outside_known_notes(tmp_path):
    analyses = tmp_path / "cache" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "owner_repo_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    analysis = analyses / "owner_repo_ISSUE-1.md"
    analysis.write_text("Protected analysis")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session, server_version="test")

    def request(path, method="GET", body=None, **headers):
        return Request.blank(
            path, method=method, body=body, headers=headers, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND", Depth="1")
    items = [
        node.text
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md")
    ]
    contents = {path: request(path).text for path in items}
    folder = next(value for value in contents.values() if value.startswith("notes\n"))
    analysis_path = next(path for path, value in contents.items() if "type_: 1" in value)
    folder_id = folder.split("id: ")[1].splitlines()[0]
    note_id = "b" * 32
    body = f"Title\n\nBody\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1".encode()
    assert request(f"/webdav/{note_id}.md", "PUT", body).status_int == 201
    assert (
        next((tmp_path / "notes/owner/repo").glob(f"{note_id}--*.md"))
    ).read_text() == '<!-- workdash-title: "Title" -->\nBody'
    assert request(analysis_path, "DELETE").status_int == 403
    assert request(analysis_path, "PUT", body).status_int == 403
    assert analysis.read_text() == "Protected analysis"
    assert (
        request(
            f"/webdav/{'c' * 32}.md", "PUT", body.replace(folder_id.encode(), b"0" * 32)
        ).status_int
        == 403
    )


@pytest.mark.parametrize("category", ["notes", "memory"])
@pytest.mark.parametrize("target_kind", ["other_repository", "same_repository", "missing"])
def test_joplin_rejects_symlink_note_destination(tmp_path, category, target_kind):
    (tmp_path / "notes/owner/first").mkdir(parents=True)
    root = tmp_path / category / "owner/first"
    root.mkdir(parents=True, exist_ok=True)
    other = tmp_path / category / "owner/second"
    other.mkdir()
    target = (other if target_kind == "other_repository" else root) / "protected.md"
    if target_kind != "missing":
        target.write_text("Protected content")
    note_id = "a" * 32
    origin = hashlib.md5(
        f"{category}/owner/first:{note_id}.md".encode(), usedforsecurity=False
    ).hexdigest()
    destination = root / f"{note_id}--{origin}.md"
    destination.symlink_to(target)
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]))
    folder_id = hashlib.md5(f"{category}:owner/first".encode(), usedforsecurity=False).hexdigest()
    body = f"Title\n\nReplacement\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1".encode()
    response = Request.blank(
        f"/webdav/{note_id}.md", environ={"REMOTE_ADDR": "127.0.0.1"}, method="PUT", body=body
    ).get_response(app)
    assert response.status_int == 403
    assert response.headers["DAV"] == "1"
    assert destination.is_symlink()
    if target_kind == "missing":
        assert not target.exists()
    else:
        assert target.read_text() == "Protected content"


def test_joplin_can_create_and_edit_first_note(tmp_path):
    notes = tmp_path / "notes/owner/repo"
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[SimpleNamespace(repo="owner/repo", todo_target=None)],
    )
    app = make_control_app(session, server_version="test")

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND")
    assert listing.status_int == 207
    folders = {
        request(href.text).text.splitlines()[0]: href.text.rsplit("/", 1)[1][:-3]
        for href in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if href.text.endswith(".md")
    }
    assert f"parent_id: {folders['owner__repo']}" in request(f"/webdav/{folders['notes']}.md").text
    assert repository_notes_path(session.webdav_cache_root, session.work_items[0]) == notes
    assert not notes.exists()
    note_path = f"/webdav/{'e' * 32}.md"
    fields = f"id: {'e' * 32}\nparent_id: {folders['notes']}\ntype_: 1"
    assert request(note_path, "PUT", f"Empty\n\n{fields}".encode()).status_int == 201
    (note,) = notes.glob("*.md")
    assert note.read_text() == '<!-- workdash-title: "Empty" -->\n'
    assert (
        request(note_path, "PUT", f"First note\n\nUpdated body\n\n{fields}".encode()).status_int
        == 204
    )
    assert note.read_text() == '<!-- workdash-title: "First note" -->\nUpdated body'
    response = request(note_path)
    assert response.status_int == 200
    assert response.text.startswith("First note\n\nUpdated body\n\n")
    assert f"parent_id: {folders['notes']}" in response.text


def test_webdav_offers_notes_for_todo_target_not_todo_host(tmp_path):
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[
            SimpleNamespace(repo="owner/todos", todo_target="git@github.com:Owner/Project.git")
        ],
    )
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert request("/webdav/Owner__Project/notes/", "PROPFIND").status_int == 207
    assert request("/webdav/owner__project/notes/", "PROPFIND").status_int == 404
    assert request("/webdav/owner__todos/notes/", "PROPFIND").status_int == 404
    listing = request("/webdav/", "PROPFIND")
    assert listing.status_int == 207
    folders = {
        request(href.text).text.splitlines()[0]: href.text.rsplit("/", 1)[1][:-3]
        for href in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if href.text.endswith(".md")
    }
    assert folders.keys() == {"Workdash", "Owner__Project", "notes"}
    folder_id = folders["notes"]
    assert f"parent_id: {folders['Owner__Project']}" in request(f"/webdav/{folder_id}.md").text
    note_id = "a" * 32
    body = f"Todo note\n\nProject context\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1"
    assert request(f"/webdav/{note_id}.md", "PUT", body.encode()).status_int == 201

    notes = tmp_path / "notes"
    assert {path.relative_to(notes).as_posix() for path in notes.glob("*/*")} == {"Owner/Project"}
    (note,) = (notes / "Owner/Project").glob("*.md")
    assert "Project context" in note.read_text()


@pytest.mark.parametrize("blocker", ["file", "symlink", "analysis"])
def test_webdav_and_agent_lookup_choose_usable_fresh_notebook_spelling(tmp_path, blocker):
    blocked = tmp_path / "notes/team/project"
    blocked.parent.mkdir(parents=True)
    if (tmp_path / "notes/Team").exists():
        pytest.skip("independent paths require a case-sensitive filesystem")
    if blocker == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        blocked.symlink_to(outside, target_is_directory=True)
    else:
        blocked.touch()

    issue = SimpleNamespace(repo="team/project", todo_target=None)
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/Team/Project.git")
    cache = tmp_path / "cache"
    if blocker == "analysis":
        analyses = cache / "analyses"
        analyses.mkdir(parents=True)
        (analyses / "team_project_ISSUE1.json").write_text(
            json.dumps({"work_item": {"repo": issue.repo, "number": 1, "item_type": "issue"}})
        )
        (analyses / "team_project_ISSUE-1.md").write_text("Original analysis")
    items = [issue, todo]
    app = make_control_app(SimpleNamespace(webdav_cache_root=cache, work_items=items))
    notes = tmp_path / "notes/Team/Project"
    untracked_issue = SimpleNamespace(repo="TEAM/PROJECT", todo_target=None)
    (tmp_path / "memory/TEAM/PROJECT").mkdir(parents=True)
    for item in [*items, untracked_issue]:
        assert repository_notes_path(cache, item, items) == notes
    assert not (tmp_path / ".joplin-notebooks").exists()

    hrefs = _webdav_root_hrefs(app)
    repos = {"/webdav/Team__Project/"}
    if blocker == "analysis":
        repos.add("/webdav/team__project/")
    assert {href for href in hrefs if "__" in href} == repos
    response = Request.blank(
        "/webdav/Team__Project/notes/context.md",
        method="PUT",
        body=b"Shared context",
        environ={"REMOTE_ADDR": "127.0.0.1"},
    ).get_response(app)
    assert response.status_int == 201
    for item in [*items, untracked_issue]:
        directory = repository_notes_path(cache, item, items)
        assert directory == notes
        assert (directory / "context.md").read_bytes() == b"Shared context"


@pytest.mark.parametrize("backing", ["confirmed", "originless", "disk_only"])
def test_first_analysis_does_not_create_a_second_writable_notes_notebook(
    tmp_path, monkeypatch, backing
):
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
    cache = tmp_path / "cache"
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[issue, todo])
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    shared_repo = "TEAM/PROJECT" if backing == "originless" else "team/project"
    shared_notes = tmp_path / "notes" / shared_repo
    records_root = tmp_path / ".joplin-notebooks"
    marker = records_root / shared_repo / "notes"
    if backing == "originless":
        marker.parent.mkdir(parents=True)
        marker.touch()
    elif backing == "disk_only":
        shared_notes.mkdir(parents=True)
        (shared_notes / "context.md").write_text("Shared notes")
        mkdir = type(tmp_path).mkdir

        def read_only(path, *args, **kwargs):
            if path.is_relative_to(records_root):
                raise PermissionError(path)
            return mkdir(path, *args, **kwargs)

        monkeypatch.setattr(type(tmp_path), "mkdir", read_only)
    shared_collection = shared_repo.replace("/", "__")
    shared_path = f"{shared_collection}/notes/context.md"
    before = _webdav_root_hrefs(app)
    assert {href for href in before if "__" in href} == {f"/webdav/{shared_collection}/"}
    if (records_root / "Team/Project").exists() or (tmp_path / "notes/Team/Project").exists():
        pytest.skip("independent paths require a case-sensitive filesystem")
    if backing == "confirmed":
        assert request(shared_path, "PUT", b"Shared notes").status_int == 201

    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "Team_Project_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": issue.repo, "number": 1, "item_type": "issue"}})
    )
    (analyses / "Team_Project_ISSUE-1.md").write_text("Original analysis")

    notes_id = hashlib.md5(b"notes:Team/Project", usedforsecurity=False).hexdigest()
    repo_id = hashlib.md5(b"repo:Team/Project", usedforsecurity=False).hexdigest()
    note_id = "a" * 32
    body = f"Not shared\n\nContext\n\nid: {note_id}\nparent_id: {notes_id}\ntype_: 1".encode()
    for items, restart in (([issue, todo], False), ([], False), ([], True)):
        session.work_items = items
        if restart:
            app = make_control_app(session)
        assert before | {f"/webdav/{notes_id}.md"} <= _webdav_root_hrefs(app)
        assert f"parent_id: {repo_id}" in request(f"{notes_id}.md").text
        assert request("Team__Project/analyses/ISSUE-1.md").text == "Original analysis"
        direct = request("Team__Project/notes/other.md", "PUT", b"Not shared")
        joplin = request(f"{note_id}.md", "PUT", body)
        assert (direct.status_int, joplin.status_int) == (403, 403)
        assert not (tmp_path / "notes/Team/Project").exists()

    shared_write = request(shared_path, "PUT", b"Shared notes")
    assert shared_write.status_int == (201 if backing == "originless" else 204)
    assert request(shared_path).text == "Shared notes"
    session.work_items = [issue, todo]
    for item in session.work_items:
        directory = repository_notes_path(cache, item, session.work_items)
        assert directory == shared_notes
        assert (directory / "context.md").read_text() == "Shared notes"
    if backing == "originless":
        assert marker.read_bytes() == b""
    elif backing == "disk_only":
        assert not records_root.exists()


@pytest.mark.parametrize("backing", ["publication", "notes", "analysis", "legacy_marker"])
def test_webdav_retains_notebook_ids_when_dashboard_spelling_changes(tmp_path, backing):
    cache = tmp_path / "cache"
    if backing == "notes":
        (tmp_path / "notes/Team/Project").mkdir(parents=True)
    elif backing == "analysis":
        analyses = cache / "analyses"
        analyses.mkdir(parents=True)
        (analyses / "Team_Project_ISSUE1.json").write_text(
            json.dumps({"work_item": {"repo": "Team/Project", "number": 1, "item_type": "issue"}})
        )
        (analyses / "Team_Project_ISSUE-1.md").write_text("Original analysis")
    elif backing == "legacy_marker":
        marker = tmp_path / ".joplin-notebooks/Team/Project/notes"
        marker.parent.mkdir(parents=True)
        marker.touch()

    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
    session = SimpleNamespace(
        webdav_cache_root=cache, work_items=[] if backing == "legacy_marker" else [issue]
    )
    app = make_control_app(session)
    before = _webdav_root_hrefs(app)
    assert {href for href in before if "__" in href} == {"/webdav/Team__Project/"}
    for key in (b"repo:Team/Project", b"notes:Team/Project"):
        item_id = hashlib.md5(key, usedforsecurity=False).hexdigest()
        assert f"/webdav/{item_id}.md" in before

    session.work_items = [todo]
    assert _webdav_root_hrefs(app) == before
    assert _webdav_root_hrefs(make_control_app(session)) == before


def test_independent_legacy_notebooks_keep_separate_agent_notes_paths(tmp_path):
    repositories = ("Team/Project", "TEAM/PROJECT")
    for repo in repositories:
        marker = tmp_path / ".joplin-notebooks" / repo / "notes"
        if marker.exists():
            pytest.skip("independent legacy markers require a case-sensitive filesystem")
        marker.parent.mkdir(parents=True)
        marker.touch()
    cache = tmp_path / "cache"
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
    other_issue = SimpleNamespace(repo="TEAM/PROJECT", todo_target=None)
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[])
    app = make_control_app(session)
    original_hrefs = _webdav_root_hrefs(app)
    assert {href for href in original_hrefs if "__" in href} == {
        "/webdav/Team__Project/",
        "/webdav/TEAM__PROJECT/",
    }
    notes_ids = [
        hashlib.md5(f"notes:{repo}".encode(), usedforsecurity=False).hexdigest()
        for repo in repositories
    ]
    assert {f"/webdav/{folder_id}.md" for folder_id in notes_ids} <= original_hrefs

    session.work_items = [todo, issue]
    assert _webdav_root_hrefs(app) == original_hrefs
    notes = (("a" * 32, "Todo project context"), ("b" * 32, "Other project context"))
    for folder_id, (note_id, text) in zip(notes_ids, notes, strict=True):
        body = f"Context\n\n{text}\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1"
        response = Request.blank(
            f"/webdav/{note_id}.md",
            method="PUT",
            body=body.encode(),
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)
        assert response.status_int == 201

    for item, repo, (_, text) in zip((todo, other_issue), repositories, notes, strict=True):
        directory = repository_notes_path(cache, item, session.work_items)
        assert directory == tmp_path / "notes" / repo
        (note,) = directory.glob("*.md")
        assert text in note.read_text()


def test_ambiguous_disk_notes_keep_existing_ids_and_exact_agent_paths(tmp_path):
    cache = tmp_path / "cache"
    external_notes = tmp_path / "notes/TEAM/PROJECT"
    github_notes = tmp_path / "notes/team/project"
    external_notes.mkdir(parents=True)
    if github_notes.exists():
        pytest.skip("independent notes require a case-sensitive filesystem")
    github_notes.mkdir(parents=True)
    (external_notes / "context.md").write_text("External context")
    (github_notes / "context.md").write_text("GitHub context")
    external = SimpleNamespace(repo="owner/todos", todo_target="https://git.example/TEAM/PROJECT")
    exact = SimpleNamespace(repo="team/project", todo_target=None)
    alias = SimpleNamespace(repo="Team/Project", todo_target=None)
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[])
    app = make_control_app(session)
    before = _webdav_root_hrefs(app)
    assert {href for href in before if "__" in href} == {
        "/webdav/TEAM__PROJECT/",
        "/webdav/team__project/",
    }

    session.work_items = [alias]
    assert _webdav_root_hrefs(app) == before
    assert repository_notes_path(cache, alias, session.work_items) is None
    assert repository_notes_path(cache, alias) is None
    write = Request.blank(
        "/webdav/Team__Project/notes/context.md",
        method="PUT",
        body=b"New alias",
        environ={"REMOTE_ADDR": "127.0.0.1"},
    ).get_response(app)
    assert write.status_int == 403

    session.work_items = [exact, alias]
    assert _webdav_root_hrefs(app) == before
    assert repository_notes_path(cache, exact, session.work_items) == github_notes
    assert repository_notes_path(cache, alias, session.work_items) is None

    session.work_items = [external, alias]
    assert _webdav_root_hrefs(make_control_app(session)) == before
    assert repository_notes_path(cache, external, session.work_items) == external_notes
    assert (external_notes / "context.md").read_text() == "External context"
    assert (github_notes / "context.md").read_text() == "GitHub context"
    assert not (tmp_path / ".joplin-notebooks").exists()

    marker = tmp_path / ".joplin-notebooks/team/project/notes"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"IG\nteam/project")
    assert _webdav_root_hrefs(make_control_app(session)) == before
    assert repository_notes_path(cache, alias, session.work_items) == github_notes
    assert repository_notes_path(cache, external, session.work_items) == external_notes


def test_tracked_github_repo_confirms_legacy_notes_despite_different_analysis_spelling(tmp_path):
    cache = tmp_path / "cache"
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    metadata = analyses / "team_project_ISSUE1.json"
    metadata.write_text(
        json.dumps({"work_item": {"repo": "team/project", "number": 1, "item_type": "issue"}})
    )
    analysis = analyses / "team_project_ISSUE-1.md"
    analysis.write_text("Original analysis")
    marker = tmp_path / ".joplin-notebooks/Team/Project/notes"
    marker.parent.mkdir(parents=True)
    marker.touch()
    published_at = 1_700_000_000_000_000_000
    utime(marker, ns=(published_at, published_at))
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[todo, issue])
    app = make_control_app(session)

    def request(path, method="GET", body=None, **headers):
        return Request.blank(
            f"/webdav/{path}",
            method=method,
            body=body,
            headers=headers,
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)

    notes = tmp_path / "notes/Team/Project"
    assert repository_notes_path(cache, todo, session.work_items) == notes
    assert request("", "PROPFIND", Depth="0").status_int == 207
    assert marker.read_bytes() == b""

    assert request("", "PROPFIND").status_int == 207
    assert marker.read_bytes()
    assert marker.stat().st_mtime_ns == published_at
    assert request("team__project/analyses/ISSUE-1.md").text == "Original analysis"
    assert request("Team__Project/notes/context.md", "PUT", b"Shared notes").status_int == 201

    analysis.unlink()
    metadata.unlink()
    external = SimpleNamespace(repo="owner/todos", todo_target="https://git.example/Team/Project")
    session.work_items = [external]
    app = make_control_app(session)
    assert request("Team__Project/notes/context.md").body == b"Shared notes"
    assert repository_notes_path(cache, external, session.work_items) is None
    directory = repository_notes_path(cache, todo, session.work_items)
    assert directory == notes
    assert (directory / "context.md").read_bytes() == b"Shared notes"


def _webdav_root_hrefs(app):
    response = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 207
    return {href.text for href in ElementTree.fromstring(response.body).iter("{DAV:}href")}


def test_exact_notes_win_over_a_separate_confirmed_publication(tmp_path):
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
    cache = tmp_path / "cache"
    notes = tmp_path / "notes/Team/Project"
    notes.mkdir(parents=True)
    (notes / "existing.md").write_text("Existing issue notes")
    marker = tmp_path / ".joplin-notebooks/team/project/notes"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"G\nteam/project")
    if (tmp_path / "notes/team/project").exists():
        pytest.skip("independent notes require a case-sensitive filesystem")
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[issue, todo])
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert repository_notes_path(cache, issue, session.work_items) == notes
    assert repository_notes_path(cache, todo, session.work_items) == tmp_path / "notes/team/project"
    assert request("", "PROPFIND").status_int == 207
    assert request("Team__Project/notes/existing.md").text == "Existing issue notes"
    assert request("team__project/notes/existing.md").status_int == 404
    assert (
        request("Team__Project/notes/existing.md", "PUT", b"Updated issue notes").status_int == 204
    )
    assert (notes / "existing.md").read_text() == "Updated issue notes"
    app = make_control_app(session)
    assert repository_notes_path(cache, issue, session.work_items) == notes
    assert repository_notes_path(cache, todo, session.work_items) == tmp_path / "notes/team/project"


@pytest.mark.parametrize("legacy_confirmation", [False, True], ids=["new", "legacy"])
def test_notebook_ids_survive_case_insensitive_directory_discovery(
    tmp_path, monkeypatch, legacy_confirmation
):
    records = tmp_path / ".joplin-notebooks"
    notes = tmp_path / "notes"
    (records / ("team" if legacy_confirmation else "Team")).mkdir(parents=True)
    (notes / "Team").mkdir(parents=True)
    if not (notes / "team").is_dir():
        # On a case-sensitive filesystem, simulate readdir reporting the owner
        # as Team while both the writer and reader can open it as team.
        simulated_roots = (notes,) if legacy_confirmation else (records, notes)
        for root in simulated_roots:
            (root / "Team").rename(root / "team")
        path_type = type(tmp_path)
        iterdir = path_type.iterdir

        class OwnerDirectory(path_type):
            @property
            def name(self):
                return "Team" if self.parent in simulated_roots else super().name

        def case_preserving_iterdir(path):
            children = iterdir(path)
            if path in simulated_roots:
                return (OwnerDirectory(child) for child in children)
            return children

        monkeypatch.setattr(path_type, "iterdir", case_preserving_iterdir)
    issue = SimpleNamespace(repo="team/project", todo_target=None)
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[issue])
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    def listing():
        response = request("", "PROPFIND")
        assert response.status_int == 207
        return {href.text for href in ElementTree.fromstring(response.body).iter("{DAV:}href")}

    if legacy_confirmation:
        marker = records / "team/project/notes"
        marker.parent.mkdir()
        marker.touch()
        (notes / "team/project").mkdir()
        session.work_items = []
        before = listing()
        assert {href for href in before if "__" in href} == {
            "/webdav/Team__project/",
            "/webdav/team__project/",
        }

        alias = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/TEAM/PROJECT")
        session.work_items = [issue, alias]
        assert listing() == before
        assert marker.read_bytes()
        assert listing() == before
        return

    before = listing()
    (notebook,) = (href.removeprefix("/webdav/") for href in before if "__" in href)
    app = make_control_app(session)
    assert listing() == before
    assert request(f"{notebook}notes/first.md", "PUT", b"First note").status_int == 201
    assert {href for href in listing() if "__" in href} == {f"/webdav/{notebook}"}
    assert (
        repository_notes_path(session.webdav_cache_root, issue) / "first.md"
    ).read_bytes() == b"First note"


@pytest.mark.parametrize("failure", [None, "open", "utime"])
def test_webdav_keeps_synced_notes_when_analysis_and_dashboard_item_disappear(
    tmp_path, monkeypatch, failure
):
    cache = tmp_path / "cache"
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    metadata = analyses / "Team_Project_ISSUE1.json"
    metadata.write_text(
        json.dumps({"work_item": {"repo": "Team/Project", "number": 1, "item_type": "issue"}})
    )
    analysis = analyses / "Team_Project_ISSUE-1.md"
    analysis.write_text("Original analysis")
    session = SimpleNamespace(
        webdav_cache_root=cache,
        work_items=[
            SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
        ],
    )
    app = make_control_app(session)

    def request(path, method="GET"):
        return Request.blank(
            f"/webdav/{path}", method=method, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    def listing():
        response = request("", "PROPFIND")
        assert response.status_int == 207
        return {href.text for href in ElementTree.fromstring(response.body).iter("{DAV:}href")}

    root = hashlib.md5(b"workdash", usedforsecurity=False).hexdigest()
    root_before = request(f"{root}.md").text

    def notebook_hrefs(hrefs):
        return {
            title: href
            for href in hrefs
            if href.endswith(".md")
            and (title := request(href.removeprefix("/webdav/")).text.splitlines()[0])
            in {"Team__Project", "notes"}
        }

    before_removal = listing()
    assert "/webdav/Team__Project/" in before_removal
    original_notebooks = notebook_hrefs(before_removal)
    assert original_notebooks.keys() == {"Team__Project", "notes"}
    assert request("Team__Project/analyses/ISSUE-1.md").text == "Original analysis"
    analysis.unlink()
    metadata.unlink()
    session.work_items = []
    marker = tmp_path / ".joplin-notebooks/Team/Project/notes"
    utime(marker, (1_700_000_000, 1_700_000_000))
    original_bytes = marker.read_bytes()
    original_mtime = marker.stat().st_mtime_ns
    promotion_attempted = False
    open_marker = builtins.open

    def deny_open(path, mode="r", *args, **kwargs):
        nonlocal promotion_attempted
        if path == marker and mode == "r+b":
            promotion_attempted = True
            raise PermissionError(path)
        return open_marker(path, mode, *args, **kwargs)

    def deny_utime(fd, *, ns):
        nonlocal promotion_attempted
        promotion_attempted = True
        raise PermissionError(fd)

    with monkeypatch.context() as patch:
        if failure == "open":
            patch.setattr(builtins, "open", deny_open)
        elif failure == "utime":
            patch.setattr(os, "utime", deny_utime)

        after_removal = listing()
        assert promotion_attempted == (failure is not None)
        assert "/webdav/Team__Project/" in after_removal
        assert notebook_hrefs(after_removal) == original_notebooks
        assert request("Team__Project/analyses/", "PROPFIND").status_int == 404
        assert request("Team__Project/notes/", "PROPFIND").status_int == 207
        if failure is not None:
            assert marker.read_bytes() == original_bytes
            assert marker.stat().st_mtime_ns == original_mtime
            assert list(marker.parent.iterdir()) == [marker]

    assert listing() == after_removal
    assert marker.read_bytes() == original_bytes.removeprefix(b"I")
    assert marker.stat().st_mtime_ns > original_mtime
    app = make_control_app(session)
    after_restart = listing()
    assert after_restart == after_removal
    assert notebook_hrefs(after_restart) == original_notebooks
    assert request(f"{root}.md").text == root_before


@pytest.mark.parametrize("backing", ["notes", "analysis"])
def test_webdav_retains_independent_disk_notebooks_after_dashboard_discovery(tmp_path, backing):
    cache = tmp_path / "cache"
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "team_project_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "team/project", "number": 1, "item_type": "issue"}})
    )
    (analyses / "team_project_ISSUE-1.md").write_text("Original analysis")
    if backing == "notes":
        (tmp_path / "notes/Team/Project").mkdir(parents=True)
    else:
        (analyses / "Team_Project_ISSUE2.json").write_text(
            json.dumps({"work_item": {"repo": "Team/Project", "number": 2, "item_type": "issue"}})
        )
        (analyses / "Team_Project_ISSUE-2.md").write_text("Another original analysis")
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[])
    app = make_control_app(session)

    def request(path, method="GET"):
        return Request.blank(
            path, method=method, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    ids = {
        key: hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()
        for key in (
            "repo:Team/Project",
            "notes:Team/Project",
            "repo:team/project",
            "analyses:team/project",
            "analysis:team/project:ISSUE:1",
        )
    }

    def listing():
        response = request("/webdav/", "PROPFIND")
        assert response.status_int == 207
        hrefs = {node.text for node in ElementTree.fromstring(response.body).iter("{DAV:}href")}
        assert {f"/webdav/{item_id}.md" for item_id in ids.values()} <= hrefs
        analysis = request(f"/webdav/{ids['analysis:team/project:ISSUE:1']}.md")
        assert analysis.status_int == 200
        assert f"parent_id: {ids['analyses:team/project']}" in analysis.text.splitlines()
        assert request("/webdav/team__project/analyses/ISSUE-1.md").text == "Original analysis"
        assert request("/webdav/Team__Project/analyses/ISSUE-1.md").status_int == 404
        return hrefs

    before = listing()
    assert not (tmp_path / ".joplin-notebooks").exists()
    issue = SimpleNamespace(repo="team/project", todo_target=None)
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/Team/Project.git")
    session.work_items = [issue, todo]
    shared_repo = "Team/Project"
    for _ in range(2):
        for item in session.work_items:
            assert (
                repository_notes_path(cache, item, session.work_items)
                == tmp_path / "notes" / shared_repo
            )
        assert listing() == before
        app = make_control_app(session)
    markers = {
        path.relative_to(tmp_path).as_posix()
        for path in (tmp_path / ".joplin-notebooks").glob("*/*/notes")
    }
    assert markers == {f".joplin-notebooks/{shared_repo}/notes"}


def test_non_github_todo_targets_do_not_case_fold_with_github(tmp_path):
    github = SimpleNamespace(repo="Team/Project", todo_target=None)
    other = SimpleNamespace(
        repo="owner/todos", todo_target="https://git.example/group/TEAM/Project.git"
    )
    cache = tmp_path / "cache"
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[github, other])
    app = make_control_app(session)

    def repository_hrefs():
        request = Request.blank("/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"})
        listing = request.get_response(app)
        assert listing.status_int == 207
        return {
            node.text
            for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
            if "__" in node.text
        }

    expected = {"/webdav/Team__Project/", "/webdav/TEAM__Project/"}
    assert repository_hrefs() == expected
    saved = Request.blank(
        "/webdav/TEAM__Project/notes/context.md",
        method="PUT",
        body=b"External context",
        environ={"REMOTE_ADDR": "127.0.0.1"},
    ).get_response(app)
    assert saved.status_int == 201
    github.repo = "team/project"
    assert repository_hrefs() == expected
    directory = repository_notes_path(cache, other, session.work_items)
    assert directory == tmp_path / "notes/TEAM/Project"
    assert (directory / "context.md").read_bytes() == b"External context"
    assert (
        repository_notes_path(cache, github, session.work_items) == tmp_path / "notes/Team/Project"
    )


@pytest.mark.parametrize("backing", ["dashboard", "legacy_marker", "notes"])
def test_webdav_does_not_inherit_the_first_notebook_from_a_different_host(tmp_path, backing):
    external = SimpleNamespace(
        repo="owner/todos", todo_target="https://git.example/Team/Project.git"
    )
    github = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[external])
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    if backing == "legacy_marker":
        record = tmp_path / ".joplin-notebooks/Team/Project/notes"
        record.parent.mkdir(parents=True)
        record.touch()
    elif backing == "notes":
        (tmp_path / "notes/Team/Project").mkdir(parents=True)
    assert request("", "PROPFIND").status_int == 207
    assert request("Team__Project/notes/context.md", "PUT", b"External context").status_int == 201
    # An empty legacy marker carries no host provenance without the external target.
    session.work_items = [github, external] if backing == "legacy_marker" else [github]
    app = make_control_app(session)
    listing = request("", "PROPFIND")
    hrefs = {node.text for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")}
    assert {href for href in hrefs if "__" in href} == {
        "/webdav/Team__Project/",
        "/webdav/team__project/",
    }
    assert request("Team__Project/notes/context.md").body == b"External context"
    assert request("team__project/notes/context.md").status_int == 404


def test_historical_analysis_does_not_confirm_a_hostless_publication(tmp_path):
    cache = tmp_path / "cache"
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "Team_Project_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "Team/Project", "number": 1, "item_type": "issue"}})
    )
    analysis = analyses / "Team_Project_ISSUE-1.md"
    analysis.write_text("Historical analysis")
    marker = tmp_path / ".joplin-notebooks/Team/Project/notes"
    marker.parent.mkdir(parents=True)
    marker.touch()
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[todo])
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    repo_id = hashlib.md5(b"repo:Team/Project", usedforsecurity=False).hexdigest()
    notes_id = hashlib.md5(b"notes:Team/Project", usedforsecurity=False).hexdigest()
    notebook_hrefs = {f"/webdav/{repo_id}.md", f"/webdav/{notes_id}.md", "/webdav/Team__Project/"}

    def listing():
        response = request("", "PROPFIND")
        assert response.status_int == 207
        return {href.text for href in ElementTree.fromstring(response.body).iter("{DAV:}href")}

    assert notebook_hrefs <= listing()
    assert request("Team__Project/analyses/ISSUE-1.md").text == "Historical analysis"
    note_path = "Team__Project/notes/context.md"
    assert request(note_path, "PUT", b"Existing context").status_int == 201

    analysis.unlink()
    (analyses / "Team_Project_ISSUE1.json").unlink()
    external = SimpleNamespace(repo="owner/todos", todo_target="https://git.example/Team/Project")
    session.work_items = [external]
    app = make_control_app(session)
    after = listing()
    assert notebook_hrefs <= after
    assert {href for href in after if "__" in href} == {"/webdav/Team__Project/"}
    assert request("Team__Project/analyses/ISSUE-1.md").status_int == 404
    assert request(note_path).body == b"Existing context"
    directory = repository_notes_path(cache, external, session.work_items)
    assert directory == tmp_path / "notes/Team/Project"
    assert (directory / "context.md").read_bytes() == b"Existing context"
    assert marker.read_bytes() == b""

    if (tmp_path / "notes/team").exists():
        pytest.skip("independent notes require a case-sensitive filesystem")
    (analyses / "team_project_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "team/project", "number": 1, "item_type": "issue"}})
    )
    (analyses / "team_project_ISSUE-1.md").write_text("Separate GitHub analysis")
    assert notebook_hrefs | {"/webdav/team__project/"} <= listing()
    assert request("team__project/notes/context.md", "PUT", b"GitHub context").status_int == 201
    assert (tmp_path / "notes/team/project/context.md").read_bytes() == b"GitHub context"
    assert request(note_path).body == b"Existing context"


@pytest.mark.parametrize("other_host", ["github.com", "other.example"])
def test_a_second_host_cannot_claim_an_exact_external_notebook(tmp_path, other_host):
    external = SimpleNamespace(repo="owner/todos", todo_target="https://git.example/Team/Project")
    other = SimpleNamespace(repo="owner/todos", todo_target=f"https://{other_host}/Team/Project")
    cache = tmp_path / "cache"
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[external])
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert request("", "PROPFIND").status_int == 207
    assert request("Team__Project/notes/context.md", "PUT", b"External context").status_int == 201
    session.work_items = [other]
    app = make_control_app(session)
    assert request("", "PROPFIND").status_int == 207
    assert repository_notes_path(cache, other, session.work_items) is None
    assert request("Team__Project/notes/context.md").body == b"External context"
    directory = repository_notes_path(cache, external, session.work_items)
    assert directory is not None
    assert (directory / "context.md").read_bytes() == b"External context"

    if (tmp_path / "notes/team").exists():
        pytest.skip("independent notes require a case-sensitive filesystem")
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "team_project_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "team/project", "number": 1, "item_type": "issue"}})
    )
    (analyses / "team_project_ISSUE-1.md").write_text("Original analysis")
    session.work_items = []
    assert request("", "PROPFIND").status_int == 207
    app = make_control_app(session)

    analysis_id = hashlib.md5(b"analysis:team/project:ISSUE:1", usedforsecurity=False).hexdigest()
    parent_id = hashlib.md5(b"analyses:team/project", usedforsecurity=False).hexdigest()
    analysis = request(f"{analysis_id}.md")
    assert analysis.status_int == 200
    assert {f"id: {analysis_id}", f"parent_id: {parent_id}"} <= set(analysis.text.splitlines())
    assert request("team__project/notes/context.md", "PUT", b"Analysis context").status_int == 201
    assert (tmp_path / "notes/team/project/context.md").read_bytes() == b"Analysis context"
    assert (directory / "context.md").read_bytes() == b"External context"


def test_external_todo_cannot_claim_a_tracked_github_notebook(tmp_path):
    github = SimpleNamespace(repo="Team/Project", todo_target=None)
    external = SimpleNamespace(repo="owner/todos", todo_target="https://git.example/Team/Project")
    cache = tmp_path / "cache"
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[github])
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    before = request("", "PROPFIND")
    assert before.status_int == 207
    assert request("Team__Project/notes/context.md", "PUT", b"GitHub context").status_int == 201
    session.work_items = [external, github]
    app = make_control_app(session)
    after = request("", "PROPFIND")
    assert after.status_int == 207
    assert {
        href.text
        for href in ElementTree.fromstring(after.body).iter("{DAV:}href")
        if "__" in href.text
    } == {"/webdav/Team__Project/"}
    assert (
        repository_notes_path(cache, github, session.work_items) / "context.md"
    ).read_bytes() == b"GitHub context"
    assert repository_notes_path(cache, external, session.work_items) is None
    session.work_items = [external]
    assert repository_notes_path(cache, external, session.work_items) is None


@pytest.mark.parametrize("matching", [True, False])
def test_untracked_github_lookup_ignores_unrelated_notebook_groups(tmp_path, matching):
    requested = SimpleNamespace(repo="Team/Project", todo_target=None)
    unrelated = SimpleNamespace(repo="Other/Repo", todo_target=None)
    (tmp_path / "notes" / unrelated.repo).mkdir(parents=True)
    if matching:
        (tmp_path / "notes/team/project").mkdir(parents=True)

    expected = tmp_path / "notes" / ("team/project" if matching else requested.repo)
    assert repository_notes_path(tmp_path / "cache", requested, [unrelated]) == expected


def test_untracked_external_todo_cannot_claim_shared_github_notes(tmp_path):
    github = SimpleNamespace(repo="team/project", todo_target=None)
    external = SimpleNamespace(repo="owner/todos", todo_target="https://git.example/Team/Project")
    cache = tmp_path / "cache"
    notes = tmp_path / "notes/Team/Project"
    notes.mkdir(parents=True)
    (notes / "context.md").write_text("Shared GitHub context")
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[github])

    assert repository_notes_path(cache, github, session.work_items) == notes
    assert repository_notes_path(cache, external, session.work_items) is None
    assert not (tmp_path / ".joplin-notebooks").exists()

    app = make_control_app(session)
    assert {href for href in _webdav_root_hrefs(app) if "__" in href} == {"/webdav/Team__Project/"}
    response = Request.blank(
        "/webdav/Team__Project/notes/context.md", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.text == "Shared GitHub context"
    assert not (tmp_path / ".joplin-notebooks").exists()


def test_external_todo_cannot_claim_a_github_analysis_notebook(tmp_path):
    cache = tmp_path / "cache"
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "Team_Project_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "Team/Project", "number": 1, "item_type": "issue"}})
    )
    (analyses / "Team_Project_ISSUE-1.md").write_text("GitHub analysis")
    github = SimpleNamespace(repo="Team/Project", todo_target=None)
    external = SimpleNamespace(repo="owner/todos", todo_target="https://git.example/Team/Project")
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[external])
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert request("", "PROPFIND").status_int == 207
    assert request("Team__Project/analyses/ISSUE-1.md").text == "GitHub analysis"
    session.work_items = [github]
    app = make_control_app(session)
    assert request("", "PROPFIND").status_int == 207
    assert request("Team__Project/notes/context.md", "PUT", b"GitHub notes").status_int == 201
    directory = repository_notes_path(cache, github, session.work_items)
    assert directory is not None
    assert (directory / "context.md").read_bytes() == b"GitHub notes"
    assert repository_notes_path(cache, external, [external]) is None


def test_direct_dav_writes_split_repository_at_first_double_underscore(tmp_path):
    external_note = tmp_path / "notes/org__foo/bar/context.md"
    external_note.parent.mkdir(parents=True)
    external_note.write_bytes(b"External notes")
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[
            SimpleNamespace(repo="org/foo__bar", todo_target=None),
            SimpleNamespace(repo="org/todos", todo_target="https://git.example/org__foo/bar.git"),
        ],
    )
    app = make_control_app(session)

    def write(method, body=None):
        return Request.blank(
            "/webdav/org__foo__bar/notes/context.md",
            method=method,
            body=body,
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)

    github_note = tmp_path / "notes/org/foo__bar/context.md"
    assert write("PUT", b"GitHub notes").status_int == 201
    assert github_note.read_bytes() == b"GitHub notes"
    assert write("PUT", b"Updated GitHub notes").status_int == 204
    assert github_note.read_bytes() == b"Updated GitHub notes"
    assert write("DELETE").status_int == 204
    assert not github_note.exists()
    assert external_note.read_bytes() == b"External notes"


def test_notebook_inventory_supplies_safe_notes_destinations(tmp_path):
    cache = tmp_path / "cache"
    notes = tmp_path / "notes"
    existing = notes / "Disk/Repo"
    existing.mkdir(parents=True)
    utime(existing, (0, 0))
    missing = SimpleNamespace(repo="New/Repo", todo_target=None)
    blocked = SimpleNamespace(repo="Blocked/Repo", todo_target=None)
    (notes / "Blocked").touch()
    items = [missing, blocked]

    _, notebooks = notebook_inventory(cache, items, None)
    destinations = {notebook.spelling: notebook.notes_destination for notebook in notebooks}

    assert {notebook.spelling: notebook.disk_modified for notebook in notebooks} == {
        "Disk/Repo": 0,
        "New/Repo": None,
        "Blocked/Repo": None,
    }
    assert destinations == {
        "Disk/Repo": existing,
        "New/Repo": notes / "New/Repo",
        "Blocked/Repo": None,
    }
    assert repository_notes_path(cache, missing, items) == destinations["New/Repo"]
    assert repository_notes_path(cache, blocked, items) is None


def test_linked_notes_root_uses_the_same_notebook_for_joplin_and_agents(tmp_path):
    notes = tmp_path / "linked/Team/Project"
    notes.mkdir(parents=True)
    (tmp_path / "notes").symlink_to(tmp_path / "linked", target_is_directory=True)
    (notes / "original.md").write_text("Original note")
    issue = SimpleNamespace(repo="team/project", todo_target=None)
    cache = tmp_path / "cache"
    app = make_control_app(SimpleNamespace(webdav_cache_root=cache, work_items=[issue]))

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert request("", "PROPFIND").status_int == 207
    folder_id = hashlib.md5(b"notes:Team/Project", usedforsecurity=False).hexdigest()
    note_id = "a" * 32
    body = f"New note\n\nSynced context\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1"
    assert request(f"{note_id}.md", "PUT", body.encode()).status_int == 201
    directory = repository_notes_path(cache, issue)
    assert directory.samefile(notes)
    assert "Synced context" in next(directory.glob(f"{note_id}--*.md")).read_text()


def test_linked_notes_owner_is_not_used_by_joplin_or_agents(tmp_path):
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    cache = tmp_path / "cache"
    app = make_control_app(SimpleNamespace(webdav_cache_root=cache, work_items=[issue]))

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert request("", "PROPFIND").status_int == 207
    collection = "Team__Project/notes/"
    before = request(collection, "PROPFIND")
    assert before.status_int == 207

    outside = tmp_path / "outside/Project"
    outside.mkdir(parents=True)
    (outside / "private.md").write_text("Outside notes")
    utime(outside, (3_800_000_000, 3_800_000_000))
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes/Team").symlink_to(outside.parent, target_is_directory=True)

    # Keep the published notebook without projecting anything from the linked owner.
    after = request(collection, "PROPFIND")
    assert after.status_int == 207
    resources = ElementTree.fromstring(after.body)
    assert [href.text for href in resources.iter("{DAV:}href")] == [f"/webdav/{collection}"]
    assert resources.findtext(".//{DAV:}getlastmodified") == ElementTree.fromstring(
        before.body
    ).findtext(".//{DAV:}getlastmodified")
    folder_id = hashlib.md5(b"notes:Team/Project", usedforsecurity=False).hexdigest()
    note_id = "a" * 32
    body = f"New note\n\nContext\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1".encode()
    assert request(f"{note_id}.md", "PUT", body).status_int == 403
    assert repository_notes_path(cache, issue) is None


@pytest.mark.skipif(geteuid() == 0, reason="root can read search-only directories")
def test_dav_lists_existing_notes_when_config_root_is_search_only(tmp_path):
    config = tmp_path / "workdash"
    notes = config / "notes/Team/Project"
    notes.mkdir(parents=True)
    (notes / "context.md").write_text("Existing notes")
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    session = SimpleNamespace(webdav_cache_root=config / "cache", work_items=[issue])
    app = make_control_app(session)

    config.chmod(0o100)
    try:
        listing = _webdav_root_hrefs(app)
        note_id = hashlib.md5(b"notes:Team/Project:context.md", usedforsecurity=False).hexdigest()
        assert f"/webdav/{note_id}.md" in listing
        note = Request.blank(
            f"/webdav/{note_id}.md", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert note.status_int == 200
        assert "Existing notes" in note.text

        session.work_items.append(SimpleNamespace(repo="Team/New", todo_target=None))
        listing = Request.blank(
            "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert listing.status_int == 503
    finally:
        config.chmod(0o700)
    assert not (config / ".joplin-notebooks").exists()


@pytest.mark.skipif(geteuid() == 0, reason="root can list search-only directories")
@pytest.mark.parametrize("backing", ["local", "linked", "external"])
def test_agent_validates_exact_notes_behind_search_only_owners(tmp_path, backing):
    notes = tmp_path / "notes/Team/Project"
    record = tmp_path / ".joplin-notebooks/Team/Project/notes"
    record.parent.mkdir(parents=True)
    if backing == "external":
        record.write_bytes(b"X:git.example\nTeam/Project")
    if backing == "linked":
        outside = tmp_path / "outside"
        outside.mkdir()
        notes.parent.mkdir(parents=True)
        notes.symlink_to(outside, target_is_directory=True)
    else:
        notes.mkdir(parents=True)
    (notes / "context.md").write_text("Existing notes")
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    owners = (notes.parent, record.parent.parent)
    for owner in owners:
        owner.chmod(0o100)
    try:
        directory = repository_notes_path(tmp_path / "cache", issue, [issue])
        if backing == "local":
            assert directory == notes
            assert (directory / "context.md").read_text() == "Existing notes"
        else:
            assert directory is None
    finally:
        for owner in owners:
            owner.chmod(0o700)


@pytest.mark.parametrize(
    "failure", ["memory", "legacy_open", "legacy_update", "identity_write", "publication"]
)
def test_only_required_publication_io_can_block_readable_analyses(tmp_path, monkeypatch, failure):
    cache = tmp_path / "cache"
    analyses = cache / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "Team_Project_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "Team/Project", "number": 1, "item_type": "issue"}})
    )
    (analyses / "Team_Project_ISSUE-1.md").write_text("Local analysis")
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    session = SimpleNamespace(webdav_cache_root=cache, work_items=[issue])
    app = make_control_app(session)
    marker = tmp_path / ".joplin-notebooks/Other/Legacy/notes"
    permission_denied = False
    if failure == "memory":
        memory_root = tmp_path / "memory"
        (memory_root / "unrelated").mkdir(parents=True)
        iterdir = type(tmp_path).iterdir

        def inaccessible(path):
            assert path != memory_root, "must not scan for memory spellings"
            return iterdir(path)

        monkeypatch.setattr(type(tmp_path), "iterdir", inaccessible)
    elif failure == "legacy_open":
        import builtins

        marker.parent.mkdir(parents=True)
        marker.touch()
        original_open = builtins.open

        def unreadable(path, *args, **kwargs):
            if path == marker:
                raise PermissionError(path)
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", unreadable)
    elif failure == "legacy_update":
        import os

        session.work_items.append(
            SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
        )
        marker = tmp_path / ".joplin-notebooks/Team/Project/notes"
        marker.parent.mkdir(parents=True)
        marker.touch()
        utime(marker, (1_700_000_000, 1_700_000_000))

        def read_only(source, destination):
            nonlocal permission_denied
            assert destination == marker
            permission_denied = True
            raise PermissionError(destination)

        monkeypatch.setattr(os, "replace", read_only)
    else:
        if failure == "publication":
            issue.repo = "Team/Unpublished"
        mkdir = type(tmp_path).mkdir

        def read_only(path, *args, **kwargs):
            nonlocal permission_denied
            if path.is_relative_to(tmp_path / ".joplin-notebooks"):
                permission_denied = True
                raise PermissionError(path)
            return mkdir(path, *args, **kwargs)

        monkeypatch.setattr(type(tmp_path), "mkdir", read_only)

    def request(path, method="GET"):
        return Request.blank(
            f"/webdav/{path}", method=method, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("", "PROPFIND")
    assert listing.status_int == (503 if failure == "publication" else 207)
    if failure in {"legacy_update", "identity_write"}:
        assert permission_denied
    if failure == "legacy_open":
        assert "/webdav/Other__Legacy/" in listing.text
    elif failure == "legacy_update":
        assert "/webdav/Team__Project/" in listing.text
        assert marker.stat().st_mtime == 1_700_000_000
        assert marker.read_bytes() == b""
        assert list(marker.parent.iterdir()) == [marker]
    elif failure == "identity_write":
        assert not (tmp_path / ".joplin-notebooks/Team/Project/notes").exists()
    assert request("Team__Project/analyses/ISSUE-1.md").text == "Local analysis"


def test_joplin_notebooks_follow_dashboard_refresh_without_changing_ids(tmp_path):
    (tmp_path / "notes/owner/local").mkdir(parents=True)
    memory = tmp_path / "memory/owner/second"
    memory.mkdir(parents=True)
    first = SimpleNamespace(repo="owner/first", todo_target=None)
    second = SimpleNamespace(repo="owner/second", todo_target=None)
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        config=SimpleNamespace(repositories=["owner/*", "owner/unloaded"]),
        work_items=[first, first],
    )
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    def folders():
        listing = request("/webdav/", "PROPFIND")
        assert listing.status_int == 207
        found = {}
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href"):
            if node.text.endswith(".md"):
                item = request(node.text).text
                assert "type_: 2" in item
                parent_id = next(
                    line[11:] for line in item.splitlines() if line.startswith("parent_id: ")
                )
                key = (item.splitlines()[0], parent_id)
                assert key not in found and node.text not in found.values()
                found[key] = node.text
        return found

    before = folders()
    root_id = before[("Workdash", "")].rsplit("/", 1)[1][:-3]
    assert {title for title, parent in before if parent == root_id} == {
        "owner__first",
        "owner__local",
    }
    first_id = before[("owner__first", root_id)].rsplit("/", 1)[1][:-3]
    local_id = before[("owner__local", root_id)].rsplit("/", 1)[1][:-3]
    assert {title for title, parent in before if parent == first_id} == {"notes"}
    assert {title for title, parent in before if parent == local_id} == {"analyses", "notes"}
    assert folders() == before
    app = make_control_app(session)
    assert folders() == before
    first_notes = before[("notes", first_id)]
    published_at = next(
        line for line in request(first_notes).text.splitlines() if line.startswith("updated_time:")
    )

    session.work_items = [second]
    refreshed = folders()
    assert {title for title, parent in refreshed if parent == root_id} == {
        "owner__first",
        "owner__local",
        "owner__second",
    }
    second_id = refreshed[("owner__second", root_id)].rsplit("/", 1)[1][:-3]
    assert {title for title, parent in refreshed if parent == second_id} == {"notes"}
    assert before.items() <= refreshed.items()
    (memory / "guide.md").write_text("Local memory")
    assert request("/webdav/owner__second/memory/guide.md").status_int == 404
    assert folders() == refreshed

    session.work_items = [first]
    assert request(refreshed[("notes", second_id)]).status_int == 200
    assert folders() == refreshed
    assert request("/webdav/owner__second/memory/guide.md").status_int == 404

    session.work_items = [second]
    app = make_control_app(session)
    assert folders() == refreshed
    assert published_at in request(first_notes).text.splitlines()
    saved = request("/webdav/owner__first/notes/restart.md", "PUT", b"Saved after restart")
    assert saved.status_int == 201
    assert (tmp_path / "notes/owner/first/restart.md").read_text() == "Saved after restart"


def test_shared_dav_app_lists_notebooks_while_a_put_waits_for_its_body(tmp_path):
    issue = SimpleNamespace(repo="Team/Project", todo_target=None)
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[issue])
    app = make_control_app(session, accepted_ips=("192.0.2.10",))
    reading_body = Event()
    release_body = Event()
    note_id = "a" * 32
    notes_id = hashlib.md5(b"notes:Team/Project", usedforsecurity=False).hexdigest()
    body = f"Context\n\nProject notes\n\nid: {note_id}\nparent_id: {notes_id}\ntype_: 1".encode()

    class PausedBody(BytesIO):
        def read(self, size):
            reading_body.set()
            assert release_body.wait(10), "PUT body was not released"
            return super().read(size)

    upload = Request.blank(f"/webdav/{note_id}.md", method="PUT", body=body)
    upload.environ.update({"REMOTE_ADDR": "192.0.2.10", "wsgi.input": PausedBody(body)})
    listing = Request.blank("/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"})
    with ThreadPoolExecutor(max_workers=2) as requests:
        saved = requests.submit(upload.get_response, app)
        try:
            assert reading_body.wait(5), "PUT did not reach its body read"
            response = requests.submit(listing.get_response, app).result(timeout=5)
            assert response.status_int == 207
            assert f"/webdav/{notes_id}.md" in response.text
        finally:
            release_body.set()
        assert saved.result(timeout=5).status_int == 201

    (note,) = (tmp_path / "notes/Team/Project").glob("*.md")
    assert "Project notes" in note.read_text()


def test_shared_home_lists_notebooks_while_another_listing_reads_note_content(
    tmp_path, monkeypatch
):
    note = tmp_path / "notes/Team/Project/context.md"
    note.parent.mkdir(parents=True)
    note.write_text("Project context")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    first_app = make_control_app(session)
    second_app = make_control_app(session)
    reading = Event()
    release = Event()
    read_text = type(note).read_text

    def pause_first_read(path, *args, **kwargs):
        if path == note and not reading.is_set():
            reading.set()
            assert release.wait(10), "first note read was not released"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(type(note), "read_text", pause_first_read)
    note_id = hashlib.md5(b"notes:Team/Project:context.md", usedforsecurity=False).hexdigest()
    with ThreadPoolExecutor(max_workers=2) as requests:
        first = requests.submit(_webdav_root_hrefs, first_app)
        try:
            assert reading.wait(5), "first listing did not reach the note read"
            second = requests.submit(_webdav_root_hrefs, second_app).result(timeout=5)
            assert f"/webdav/{note_id}.md" in second
        finally:
            release.set()
        assert first.result(timeout=5) == second


@pytest.mark.parametrize("first_repo", ["Team/Project", "team/project"])
def test_overlapping_dav_root_listings_keep_first_notebook_publication(
    tmp_path, monkeypatch, first_repo
):
    marker = tmp_path / ".joplin-notebooks" / first_repo / "notes"
    publishing = Event()
    second_ready = Event()
    release = Event()
    original_open = builtins.open
    original_flock = fcntl.flock

    def pause_first_publication(path, mode="r", *args, **kwargs):
        if path == marker and mode == "xb":
            publishing.set()
            assert release.wait(10), "first publication was not released"
        return original_open(path, mode, *args, **kwargs)

    def observe_contention(fd, operation):
        if operation != fcntl.LOCK_EX:
            return original_flock(fd, operation)
        try:
            return original_flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            second_ready.set()
            return original_flock(fd, operation)

    monkeypatch.setattr(builtins, "open", pause_first_publication)
    monkeypatch.setattr(fcntl, "flock", observe_contention)
    second_repo = "team/project" if first_repo == "Team/Project" else "Team/Project"
    first_session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[SimpleNamespace(repo=first_repo, todo_target=None)],
    )
    linked_config = tmp_path / "links/workdash"
    linked_config.parent.mkdir()
    linked_config.symlink_to(tmp_path, target_is_directory=True)
    second_session = SimpleNamespace(
        webdav_cache_root=linked_config / "cache",
        work_items=[SimpleNamespace(repo=second_repo, todo_target=None)],
    )
    first_app = make_control_app(first_session)
    second_app = make_control_app(second_session)

    def listing(app):
        response = Request.blank(
            "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert response.status_int == 207
        items = {}
        for entry in ElementTree.fromstring(response.body).iter("{DAV:}response"):
            href = entry.findtext("{DAV:}href")
            if href.endswith(".md"):
                items[href] = entry.findtext(".//{DAV:}getlastmodified")
        return items

    with ThreadPoolExecutor(max_workers=2) as requests:
        first = requests.submit(listing, first_app)
        try:
            assert publishing.wait(5), "first listing did not reach publication"
            second = requests.submit(listing, second_app)
            # If it bypasses the held lock, compare the publication it returns instead.
            second.add_done_callback(lambda _: second_ready.set())
            assert second_ready.wait(5), "second listing neither contended nor completed"
        finally:
            release.set()
        original = first.result(timeout=5)
        overlapping = second.result(timeout=5)

    expected = {
        f"/webdav/{hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()}.md"
        for key in ("workdash", f"repo:{first_repo}", f"notes:{first_repo}")
    }
    restarted = listing(make_control_app(second_session))
    assert original.keys() == expected
    assert all(original.values())
    assert original == overlapping == restarted


def test_first_webdav_listing_publishes_to_a_missing_config_directory(tmp_path):
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / ".config/workdash/cache",
        work_items=[SimpleNamespace(repo="owner/repo", todo_target=None)],
    )
    before = _webdav_root_hrefs(make_control_app(session))
    assert "/webdav/owner__repo/" in before
    session.work_items = []
    assert _webdav_root_hrefs(make_control_app(session)) == before


def test_shared_home_retains_notebooks_published_by_both_dashboards(tmp_path):
    def items(name):
        return [SimpleNamespace(repo=f"owner/{name}", todo_target=None)]

    def listing(app):
        response = Request.blank(
            "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert response.status_int == 207
        return {node.text for node in ElementTree.fromstring(response.body).iter("{DAV:}href")}

    first_session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=items("alpha"))
    second_session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache", work_items=items("bravo")
    )
    first_app = make_control_app(first_session)
    second_app = make_control_app(second_session)
    alpha = listing(first_app)
    bravo = listing(second_app) - alpha
    assert "/webdav/owner__bravo/" in bravo
    first_session.work_items = items("charlie")
    assert "/webdav/owner__charlie/" in listing(first_app)
    second_session.work_items = items("delta")
    after_restart = listing(make_control_app(second_session))
    assert alpha | bravo | {"/webdav/owner__charlie/", "/webdav/owner__delta/"} <= after_restart


@pytest.mark.parametrize(
    "repo,todo_target",
    [
        ("owner/repo/extra", None),
        ("owner/.", None),
        ("owner/todos", "https://github.com/group/owner/repo.git"),
        ("owner/todos", "ftp://github.com/owner/repo.git"),
    ],
)
def test_invalid_notebook_name_is_not_published(tmp_path, repo, todo_target):
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[SimpleNamespace(repo=repo, todo_target=todo_target)],
    )
    listing = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(make_control_app(session))

    assert listing.status_int == 207
    assert not any(
        "__" in href.text for href in ElementTree.fromstring(listing.body).iter("{DAV:}href")
    )


def test_oversized_todo_target_does_not_block_valid_repository(tmp_path, caplog):
    (tmp_path / "notes/owner").mkdir(parents=True)
    oversized = "%E2%98%83" * 29
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[
            SimpleNamespace(
                repo="owner/todos", todo_target=f"https://github.com/owner/{oversized}.git"
            ),
            SimpleNamespace(repo="owner/project", todo_target=None),
        ],
    )

    app = make_control_app(session)

    def list_path(path):
        listing = Request.blank(
            path, method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert listing.status_int == 207
        return {node.text for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")}

    hrefs = list_path("/webdav/")
    assert {href for href in hrefs if href.startswith("/webdav/owner__")} == {
        "/webdav/owner__project/"
    }
    assert f"owner/{oversized}" in caplog.text
    assert list_path("/webdav/owner__project/notes/") == {"/webdav/owner__project/notes/"}


@pytest.mark.parametrize("link", ["owner", "owner/repo", "owner/repo/notes"])
def test_notebook_publication_skips_symlink_records(tmp_path, link):
    marker = tmp_path / "outside/owner/repo/notes"
    marker.parent.mkdir(parents=True)
    marker.touch()
    alias = tmp_path / ".joplin-notebooks" / link
    alias.parent.mkdir(parents=True)
    alias.symlink_to(tmp_path / "outside" / link, target_is_directory=not link.endswith("/notes"))
    issue = SimpleNamespace(repo="owner/repo", todo_target=None)
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[issue])
    app = make_control_app(session)

    def listing():
        response = Request.blank(
            "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert response.status_int == 207
        return response.text

    assert "/webdav/owner__repo/" in listing()
    session.work_items = []
    assert "/webdav/owner__repo/" not in listing()
    assert marker.read_bytes() == b""


def test_options_does_not_publish_dashboard_notebooks(tmp_path):
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[SimpleNamespace(repo="owner/unpublished", todo_target=None)],
    )
    app = make_control_app(session)

    def request(method):
        return Request.blank(
            "/webdav/", method=method, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert request("OPTIONS").status_int == 200
    session.work_items = []
    listing = request("PROPFIND")
    assert listing.status_int == 207
    assert "/webdav/owner__unpublished/" not in listing.text


def test_hidden_memory_cannot_supply_an_unknown_notebook_spelling(tmp_path):
    memory = tmp_path / "memory/TEAM/PROJECT"
    memory.mkdir(parents=True)
    (memory / "guide.md").write_text("Unlisted memory")
    if (tmp_path / "memory/Team/Project").exists():
        pytest.skip("independent memory paths require a case-sensitive filesystem")
    item = SimpleNamespace(repo="Team/Project", todo_target=None)
    cache = tmp_path / "cache"
    app = make_control_app(SimpleNamespace(webdav_cache_root=cache, work_items=[item]))
    listing = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)

    assert listing.status_int == 207
    hrefs = {node.text for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")}
    assert {href for href in hrefs if "__" in href} == {"/webdav/Team__Project/"}
    memory_id = hashlib.md5(b"memory:TEAM/PROJECT:guide.md", usedforsecurity=False).hexdigest()
    memory_href = f"/webdav/{memory_id}.md"
    assert memory_href not in hrefs
    assert (
        Request.blank(memory_href, environ={"REMOTE_ADDR": "127.0.0.1"})
        .get_response(app)
        .status_int
        == 404
    )
    assert repository_notes_path(cache, item) == tmp_path / "notes/Team/Project"


@pytest.mark.parametrize("repo", ["owner/repo", "Team/Project", f"{'o' * 125}/{'r' * 125}"])
def test_first_note_publishes_memory_after_restart_and_direct_download(tmp_path, repo):
    memory = tmp_path / "memory" / repo
    memory.mkdir(parents=True)
    guide = memory / "guide.md"
    guide.write_text("Original memory body")
    items = [SimpleNamespace(repo=repo, todo_target=None)]
    if repo == "Team/Project":
        items.append(
            SimpleNamespace(repo="owner/todos", todo_target="https://github.com/team/project.git")
        )
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=items)
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    def timestamps():
        listing = request("/webdav/", "PROPFIND")
        assert listing.status_int == 207
        return {
            node.findtext("{DAV:}href"): node.findtext(".//{DAV:}getlastmodified")
            for node in ElementTree.fromstring(listing.body)
        }

    def item_href(key):
        return f"/webdav/{hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()}.md"

    folder = item_href(f"memory:{repo}")
    item = item_href(f"memory:{repo}:guide.md")
    before = timestamps()
    assert item_href(f"notes:{repo}") in before
    assert folder not in before and item not in before
    assert request(item).status_int == 404
    session.work_items = []
    app = make_control_app(session)
    assert timestamps() == before
    notes = f"/webdav/{repo.replace('/', '__')}/notes"
    assert request(f"{notes}/first.md", "PUT", b"First note").status_int == 201
    assert "Original memory body" in request(item).text

    after = timestamps()
    assert after[item] > max(stamp for href, stamp in before.items() if href.endswith(".md"))
    assert after[folder] == after[item]
    assert f"updated_time: {after[item].replace('+00:00', 'Z')}" in request(item).text
    assert timestamps() == after
    app = make_control_app(session)
    restarted = timestamps()
    assert restarted[folder] == after[folder]
    assert restarted[item] == after[item]

    later = memory / "later.md"
    later.write_text("New memory")
    ctime_ms = later.stat().st_ctime_ns // 1_000_000
    ctime = datetime.fromtimestamp(ctime_ms / 1000, UTC).isoformat(timespec="milliseconds")
    assert timestamps()[item_href(f"memory:{repo}:later.md")] == ctime

    marker = tmp_path / ".joplin-notebooks" / repo / "memory"
    published_ms = marker.stat().st_mtime_ns // 1_000_000 + 2_000
    marker.write_bytes(b"I")
    published_ns = published_ms * 1_000_000
    utime(marker, ns=(published_ns, published_ns))
    app = make_control_app(session)
    restarted = timestamps()
    stamp = datetime.fromtimestamp(published_ms / 1000, UTC).isoformat(timespec="milliseconds")
    assert restarted[folder] == restarted[item] == stamp


def test_new_notes_and_newly_visible_memory_are_newer_than_sync_cursor(tmp_path, monkeypatch):
    import time

    from workdash import repository_knowledge
    from workdash.control.httpserver import webdav

    memory = tmp_path / "memory/owner/first"
    memory.mkdir(parents=True)
    (memory / "guide.md").write_text("Previously hidden memory")
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[SimpleNamespace(repo="owner/first", todo_target=None)],
    )
    app = make_control_app(session)

    def timestamps():
        listing = Request.blank(
            "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert listing.status_int == 207
        return {
            node.findtext("{DAV:}href"): node.findtext(".//{DAV:}getlastmodified")
            for node in ElementTree.fromstring(listing.body)
            if node.findtext("{DAV:}href").endswith(".md")
        }

    before = timestamps()
    notes = tmp_path / "notes/owner/first"
    notes.mkdir(parents=True)
    (notes / "first.md").write_text("First note")
    session.work_items.append(SimpleNamespace(repo="owner/second", todo_target=None))
    cursor = max(before.values())
    now_ms = time.time_ns() // 1_000_000
    clock = SimpleNamespace(time_ns=lambda: now_ms * 1_000_000)
    monkeypatch.setattr(webdav, "time", clock)
    monkeypatch.setattr(repository_knowledge, "time", clock)
    mkdir = type(tmp_path).mkdir
    records = tmp_path / ".joplin-notebooks/owner"
    write_times = {}

    def slow_marker_directory(path, *args, **kwargs):
        nonlocal now_ms
        if path.parent == records:
            now_ms += 60_000
            write_times[path.name] = datetime.fromtimestamp(now_ms / 1000, UTC).isoformat(
                timespec="milliseconds"
            )
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(type(tmp_path), "mkdir", slow_marker_directory)
    after = timestamps()
    for key, repo in (
        (b"notes:owner/second", "second"),
        (b"memory:owner/first", "first"),
        (b"memory:owner/first:guide.md", "first"),
    ):
        href = f"/webdav/{hashlib.md5(key, usedforsecurity=False).hexdigest()}.md"
        assert href not in before
        assert after[href] > cursor
        assert after[href] >= write_times[repo]


def test_dashboard_addition_does_not_republish_visible_memory(tmp_path):
    import time

    (tmp_path / "notes/owner/repo").mkdir(parents=True)
    memory = tmp_path / "memory/owner/repo"
    memory.mkdir(parents=True)
    (memory / "guide.md").write_text("Already visible memory")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session)

    def memory_timestamps():
        listing = Request.blank(
            "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert listing.status_int == 207
        stamps = {
            node.findtext("{DAV:}href"): node.findtext(".//{DAV:}getlastmodified")
            for node in ElementTree.fromstring(listing.body)
        }
        return [
            stamps[f"/webdav/{hashlib.md5(key, usedforsecurity=False).hexdigest()}.md"]
            for key in (b"memory:owner/repo", b"memory:owner/repo:guide.md")
        ]

    before = memory_timestamps()
    time.sleep(0.01)
    session.work_items = [SimpleNamespace(repo="owner/repo", todo_target=None)]
    assert memory_timestamps() == before
    app = make_control_app(session)
    assert memory_timestamps() == before


@pytest.mark.parametrize("setting", ["encryption_applied: 1", "markup_language: 2", "is_todo: 1"])
def test_joplin_rejects_unsupported_notes(tmp_path, setting):
    notes = tmp_path / "notes" / "owner" / "repo"
    notes.mkdir(parents=True)
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session, server_version="test")
    listing = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    folder = next(
        node.text
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md")
        and Request.blank(node.text, environ={"REMOTE_ADDR": "127.0.0.1"})
        .get_response(app)
        .text.startswith("notes\n")
    )
    note_id = "e" * 32
    body = f"Encrypted\n\nciphertext\n\nid: {note_id}\nparent_id: {folder.rsplit('/', 1)[1][:-3]}\n{setting}\ntype_: 1".encode()
    response = Request.blank(
        f"/webdav/{note_id}.md", method="PUT", body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 403
    assert not list(notes.iterdir())


def test_joplin_trash_deletes_source(tmp_path):
    notes = tmp_path / "notes" / "owner" / "repo"
    notes.mkdir(parents=True)
    note_id = "e" * 32
    note = notes / f"{note_id}.md"
    note.write_text("# Existing\n\nKeep this")
    note_id = hashlib.md5(
        f"notes:owner/repo:{note.name}".encode(), usedforsecurity=False
    ).hexdigest()
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session, server_version="test")
    listing = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    folder = next(
        node.text
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md")
        and Request.blank(node.text, environ={"REMOTE_ADDR": "127.0.0.1"})
        .get_response(app)
        .text.startswith("notes\n")
    )
    body = f"Existing\n\nKeep this\n\nid: {note_id}\nparent_id: {folder.rsplit('/', 1)[1][:-3]}\ndeleted_time: 123\ntype_: 1".encode()
    response = Request.blank(
        f"/webdav/{note_id}.md", method="PUT", body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 204
    assert not note.exists()


def test_repository_subnotebooks_and_trash(tmp_path):
    root = tmp_path / "cache"
    analyses = root / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "owner_repo_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "owner_repo_ISSUE-1.md").write_text("Read only")
    memory = tmp_path / "memory/owner/repo"
    memory.mkdir(parents=True)
    (memory / "guide.md").write_text("# Guide\n\nMemory")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=root, work_items=[]),
        server_version="test",
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND")
    items = {
        n.text: request(n.text).text
        for n in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if n.text.endswith(".md")
    }
    folders = {v.splitlines()[0]: (p, v) for p, v in items.items() if "type_: 2" in v}
    assert set(folders) == {"Workdash", "owner__repo", "analyses", "notes", "memory"}
    root_id = folders["Workdash"][0].split("/")[-1][:-3]
    assert f"parent_id: {root_id}" in folders["owner__repo"][1]
    repo_id = folders["owner__repo"][0].split("/")[-1][:-3]
    for name in ("analyses", "notes", "memory"):
        assert f"parent_id: {repo_id}" in folders[name][1]
    for name in ("notes", "memory"):
        folder_id = folders[name][0].split("/")[-1][:-3]
        note_id = ("a" if name == "notes" else "b") * 32
        body = f"Title\n\nBody\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1".encode()
        path = f"/webdav/{note_id}.md"
        assert request(path, "PUT", body).status_int == 201
        file = next((tmp_path / name / "owner/repo").glob(f"{note_id}--*.md"))
        assert "Body" in file.read_text()
        assert (
            request(
                path, "PUT", body.replace(b"type_: 1", b"deleted_time: 123\ntype_: 1")
            ).status_int
            == 204
        )
        assert not file.exists()
    analysis_path, analysis = next((p, v) for p, v in items.items() if v.startswith("ISSUE-1\n"))
    assert (
        request(analysis_path, "PUT", (analysis + "\ndeleted_time: 123").encode()).status_int == 403
    )
    assert (analyses / "owner_repo_ISSUE-1.md").read_text() == "Read only"
    memory.rename(tmp_path / "memory/owner/removed")
    listing = request("/webdav/", "PROPFIND")
    assert not any(
        request(n.text).text.startswith("memory\n")
        for n in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if n.text.endswith(".md")
    )


def test_joplin_preserves_body_headings_and_text(tmp_path):
    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    note_id = "a" * 32
    note = notes / f"{note_id}.md"
    note.write_text("# Old title\n\nOriginal")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )
    path = f"/webdav/{hashlib.md5(f'notes:owner/repo:{note.name}'.encode(), usedforsecurity=False).hexdigest()}.md"

    def request(method, body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    original = request("GET").text
    metadata = original.rsplit("\n\n", 1)[1]
    body = "# Architecture\n\nKeep all text\n"
    assert request("PUT", f"Title\n\n{body}\n\n{metadata}".encode()).status_int == 204
    assert body in note.read_text()
    assert request("GET").text.rsplit("\n\n", 1)[0] == f"Title\n\n{body}"


def test_individual_sync_requests_do_not_read_unrelated_notes(tmp_path, monkeypatch):
    from pathlib import Path

    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    for i in range(20):
        (notes / f"{i:032x}.md").write_text(f"# Note {i}\n\nContent")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )
    read_text = Path.read_text
    reads = []

    def tracked(path, *args, **kwargs):
        if path.suffix == ".md":
            reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", tracked)
    path = (
        "/webdav/"
        + hashlib.md5(f"notes:owner/repo:{0:032x}.md".encode(), usedforsecurity=False).hexdigest()
        + ".md"
    )
    response = Request.blank(path, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(app)
    assert response.status_int == 200
    assert reads == [notes / f"{0:032x}.md"]
    reads.clear()
    response = Request.blank(
        path, method="PUT", body=response.body, environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 204
    assert not reads


def test_virtual_repository_paths_are_readable_and_writable(tmp_path):
    root = tmp_path / "cache"
    analyses = root / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "owner_repo_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "owner_repo_ISSUE-1.md").write_text("Analysis")
    memory = tmp_path / "memory/owner/repo"
    memory.mkdir(parents=True)
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=root, work_items=[]),
        server_version="test",
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert request("/webdav/owner__repo/", "PROPFIND").status_int == 207
    analysis = "/webdav/owner__repo/analyses/ISSUE-1.md"
    assert request(analysis).text == "Analysis"
    assert request(analysis, "PUT", b"bad").status_int == 403
    for category in ("notes", "memory"):
        path = f"/webdav/owner__repo/{category}/test.md"
        file = tmp_path / category / "owner/repo/test.md"
        assert request(path, "PUT", b"# Document").status_int == 201
        assert file.read_bytes() == b"# Document"
        assert request(path).text == "# Document"
        assert request(path, "DELETE").status_int == 204
        assert not file.exists()
        assert request(path).status_int == 404
    assert request("/webdav/owner__repo/analyses/owner_repo_ISSUE1.json").status_int == 404


def test_webdav_listing_hrefs_can_be_followed_with_reserved_characters(tmp_path):
    notes = tmp_path / "notes/owner/repo"
    directory = notes / "plans #1?"
    directory.mkdir(parents=True)
    (directory / "a#b?.md").write_text("Reserved characters")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )

    def request(path, method="GET"):
        return Request.blank(
            path, method=method, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/owner__repo/notes/", "PROPFIND")
    hrefs = [node.text for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")]
    directory_href = next(href for href in hrefs if href != "/webdav/owner__repo/notes/")
    listing = request(directory_href, "PROPFIND")
    assert listing.status_int == 207
    hrefs = [node.text for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")]
    file_href = next(href for href in hrefs if href != directory_href)
    response = request(file_href)
    assert response.status_int == 200
    assert response.text == "Reserved characters"


def test_webdav_nested_directories_and_history_setting(tmp_path):
    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    memory = tmp_path / "memory/owner/repo"
    memory.mkdir(parents=True)
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    info = json.loads(request("/webdav/info.json").text)
    assert info["revisionServiceEnabled"]["value"] is False
    original = info.copy()
    info["syncMigrationId"] = "client-value"
    assert request("/webdav/info.json", "PUT", json.dumps(info).encode()).status_int == 204
    assert json.loads(request("/webdav/info.json").text) == original
    assert not (tmp_path / "cache/joplin-info.json").exists()
    info["revisionServiceEnabled"]["value"] = True
    assert request("/webdav/info.json", "PUT", json.dumps(info).encode()).status_int == 403
    assert json.loads(request("/webdav/info.json").text)["revisionServiceEnabled"]["value"] is False
    for category in ("notes", "memory"):
        base = f"/webdav/owner__repo/{category}"
        assert request(base + "/nested", "MKCOL").status_int == 201
        assert request(base + "/nested/deeper", "MKCOL").status_int == 201
        listing = request(base + "/nested", "PROPFIND")
        assert base + "/nested/deeper/" in listing.text
        path = base + "/nested/deeper/file.md"
        assert request(path, "PUT", b"nested note").status_int == 201
        assert request(path).text == "nested note"
        assert path in request(base + "/nested/deeper", "PROPFIND").text
        assert request(base + "/nested", "DELETE").status_int == 403
        assert request(path, "DELETE").status_int == 204
        assert request(path).status_int == 404
        assert request(base + "/nested/deeper", "DELETE").status_int == 204
        assert request(base + "/nested", "DELETE").status_int == 204
    assert request("/webdav/owner__repo/analyses/nested", "MKCOL").status_int == 403
    assert request("/webdav/unknown__repo/notes/nested", "MKCOL").status_int == 403
    (notes / "link").symlink_to(tmp_path, target_is_directory=True)
    assert request("/webdav/owner__repo/notes/link/escape", "MKCOL").status_int == 403


@pytest.mark.parametrize("category", ["notes", "memory"])
@pytest.mark.parametrize("link_kind", ["file", "directory"])
def test_virtual_paths_do_not_follow_symlinks_outside_repository(tmp_path, category, link_kind):
    root = tmp_path / category / "owner/repo"
    root.mkdir(parents=True)
    outside = tmp_path / "cache/state.md"
    outside.parent.mkdir()
    outside.write_text("private Workdash state")
    if link_kind == "file":
        (root / "link.md").symlink_to(outside)
        suffix = "link.md"
    else:
        (root / "link").symlink_to(outside.parent, target_is_directory=True)
        suffix = "link/state.md"
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )
    path = f"/webdav/owner__repo/{category}/{suffix}"
    for method in ("GET", "PUT", "DELETE"):
        response = Request.blank(
            path,
            method=method,
            body=b"replacement" if method == "PUT" else None,
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)
        assert response.status_int in (403, 404)
        assert b"private Workdash state" not in response.body
        assert outside.read_text() == "private Workdash state"


def test_individual_note_requests_reflect_external_changes(tmp_path):
    notes = tmp_path / "notes" / "owner" / "repo"
    notes.mkdir(parents=True)
    existing = notes / ("a" * 32 + ".md")
    existing.write_text("original body")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session, server_version="test")

    def request(path, method="GET"):
        return Request.blank(
            path, method=method, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    path = f"/webdav/{hashlib.md5(f'notes:owner/repo:{existing.name}'.encode(), usedforsecurity=False).hexdigest()}.md"
    assert "original body" in request(path).text
    existing.write_text("changed body")
    assert "changed body" in request(path).text
    new = notes / ("b" * 32 + ".md")
    new.write_text("new body")
    assert (
        "new body"
        in request(
            f"/webdav/{hashlib.md5(f'notes:owner/repo:{new.name}'.encode(), usedforsecurity=False).hexdigest()}.md"
        ).text
    )


def test_invalid_analysis_metadata_does_not_break_listing(tmp_path):
    analyses = tmp_path / "cache" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "invalid.json").write_text(
        json.dumps({"work_item": {"repo": None, "number": 1, "item_type": "issue"}})
    )
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session, server_version="test")
    response = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 207


@pytest.mark.parametrize("category", ["notes", "memory"])
def test_literal_files_are_not_projected_as_notes(tmp_path, category):
    for name in ("notes", "memory"):
        (tmp_path / name / "owner/repo").mkdir(parents=True)
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    path = f"/webdav/owner__repo/{category}/file.txt"
    assert request(path, "PUT", b"\x00arbitrary\xff").status_int == 201
    assert request(path).body == b"\x00arbitrary\xff"
    assert path in request(path.rpartition("/")[0], "PROPFIND").text
    listing = request("/webdav/", "PROPFIND")
    assert all(
        "type_: 1" not in request(n.text).text
        for n in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if n.text.endswith(".md")
    )
    assert request(path, "DELETE").status_int == 204
    assert request(path).status_int == 404


def test_unreadable_analysis_metadata_blocks_dav_but_not_agent_notes_lookup(tmp_path, monkeypatch):
    from pathlib import Path

    cache = tmp_path / "cache"
    metadata = cache / "analyses/owner_repo_ISSUE1.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    metadata.with_name("owner_repo_ISSUE-1.md").write_text("Analysis body")
    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    (notes / "context.md").write_text("Existing notes")
    original = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == metadata:
            raise PermissionError("unreadable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    issue = SimpleNamespace(repo="Owner/Repo", todo_target=None)
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=cache, work_items=[issue]), server_version="test"
    )
    response = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 503
    assert repository_notes_path(cache, issue) == notes


@pytest.mark.parametrize("kind", ["note", "analysis"])
def test_unreadable_content_does_not_block_listing(tmp_path, monkeypatch, kind):
    import hashlib
    from pathlib import Path

    if kind == "note":
        target = tmp_path / "notes/owner/repo/note.md"
        target.parent.mkdir(parents=True)
        (target.parent / "readable.md").write_text("readable content")
        unreadable_key, readable_key = "notes:owner/repo:note.md", "notes:owner/repo:readable.md"
    else:
        target = tmp_path / "cache/analyses/owner_repo_ISSUE-1.md"
        target.parent.mkdir(parents=True)
        for number in (1, 2):
            (target.parent / f"owner_repo_ISSUE{number}.json").write_text(
                json.dumps(
                    {"work_item": {"repo": "owner/repo", "number": number, "item_type": "issue"}}
                )
            )
        (target.parent / "owner_repo_ISSUE-2.md").write_text("readable content")
        unreadable_key, readable_key = "analysis:owner/repo:ISSUE:1", "analysis:owner/repo:ISSUE:2"
    target.write_text("content")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )
    original = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == target:
            raise PermissionError("unreadable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    response = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 207
    hrefs = {node.text for node in ElementTree.fromstring(response.body).iter("{DAV:}href")}
    unreadable_id = hashlib.md5(unreadable_key.encode(), usedforsecurity=False).hexdigest()
    readable_id = hashlib.md5(readable_key.encode(), usedforsecurity=False).hexdigest()
    assert f"/webdav/{readable_id}.md" in hrefs
    assert f"/webdav/{unreadable_id}.md" not in hrefs


def test_two_repositories_have_isolated_notebooks_and_edits(tmp_path):
    for repo in ("first", "second"):
        for category in ("notes", "memory"):
            path = tmp_path / category / "owner" / repo / f"{category}.md"
            path.parent.mkdir(parents=True)
            path.write_text(f"# {repo} {category}\n\nOriginal {repo} {category}")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND")
    items = {
        n.text: request(n.text).text
        for n in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if n.text.endswith(".md")
    }
    folders = {p.rsplit("/", 1)[1][:-3]: v for p, v in items.items() if "type_: 2" in v}
    root_id = next(i for i, v in folders.items() if v.startswith("Workdash\n"))
    for repo in ("first", "second"):
        repo_id = next(i for i, v in folders.items() if v.startswith(f"owner__{repo}\n"))
        assert f"parent_id: {root_id}" in folders[repo_id]
        for category in ("analyses", "notes", "memory"):
            folder_id = next(
                i
                for i, v in folders.items()
                if v.startswith(f"{category}\n") and f"parent_id: {repo_id}" in v
            )
            if category == "analyses":
                continue
            path, content = next(
                (p, v)
                for p, v in items.items()
                if v.startswith(f"{repo} {category}\n") and f"parent_id: {folder_id}" in v
            )
            updated = content.replace(f"Original {repo} {category}", f"Edited {repo} {category}")
            assert request(path, "PUT", updated.encode()).status_int == 204
            assert (
                f"Edited {repo} {category}"
                in (tmp_path / category / "owner" / repo / f"{category}.md").read_text()
            )
            other = "second" if repo == "first" else "first"
            other_text = (tmp_path / category / "owner" / other / f"{category}.md").read_text()
            assert f"{other} {category}" in other_text
            assert f"Edited {repo} {category}" not in other_text


def test_webdav_does_not_expose_or_modify_workdash_state(tmp_path):
    state = {
        "config.json": '{"github_username": "private-user"}',
        "workdash.log": "private log entry",
        "cache/session.json": '{"session": "private-session"}',
        "cache/analyses/owner_repo_ISSUE1.json": json.dumps(
            {
                "work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"},
                "private": "private analysis metadata",
            }
        ),
    }
    for name, content in state.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    (tmp_path / "cache/analyses/owner_repo_ISSUE-1.md").write_text("Public analysis")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]),
        server_version="test",
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND")
    assert listing.status_int == 207
    hrefs = [node.text for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")]
    contents = [request(href).text for href in hrefs if href.endswith(".md")]
    assert any("Public analysis" in content for content in contents)
    for secret in (
        "private-user",
        "private log entry",
        "private-session",
        "private analysis metadata",
    ):
        assert secret not in listing.text
        assert all(secret not in item for item in contents)
    for name, content in state.items():
        assert name not in listing.text
        for path in (f"/webdav/{name}", f"/webdav/{name.rsplit('/', 1)[-1]}"):
            assert request(path).status_int in (403, 404)
            assert request(path, "PUT", b"replacement").status_int in (403, 404, 405)
            assert request(path, "DELETE").status_int in (403, 404, 405)
        assert (tmp_path / name).read_text() == content


def test_listings_only_read_requested_items_and_isolate_invalid_markdown(tmp_path, monkeypatch):
    from pathlib import Path

    notes = tmp_path / "notes" / "owner" / "repo"
    notes.mkdir(parents=True)
    good = notes / "good.md"
    bad = notes / "bad.md"
    good.write_text("# Good\nContent")
    bad.write_bytes(b"\xff")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    app = make_control_app(session, server_version="test")
    reads = []
    read_bytes, read_text = Path.read_bytes, Path.read_text

    def tracked_bytes(path):
        reads.append(path)
        return read_bytes(path)

    def tracked_text(path, *args, **kwargs):
        reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", tracked_bytes)
    monkeypatch.setattr(Path, "read_text", tracked_text)

    def request(path, depth="1"):
        return Request.blank(
            path,
            method="PROPFIND",
            headers={"Depth": depth},
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)

    assert request("/webdav/owner__repo", "1").status_int == 207
    assert good not in reads and bad not in reads
    assert request("/webdav/owner__repo/notes/good.md", "0").status_int == 207
    assert good in reads and bad not in reads
    reads.clear()
    listing = request("/webdav/")
    assert listing.status_int == 207
    assert good in reads and bad in reads
    import hashlib

    good_id = hashlib.md5(b"notes:owner/repo:good.md", usedforsecurity=False).hexdigest()
    bad_id = hashlib.md5(b"notes:owner/repo:bad.md", usedforsecurity=False).hexdigest()
    assert f"/webdav/{good_id}.md" in listing.text
    assert f"/webdav/{bad_id}.md" not in listing.text
    reads.clear()
    assert request("/webdav/", "0").status_int == 207
    assert good not in reads and bad not in reads


def test_joplin_listing_is_incremental(tmp_path):
    import hashlib
    import os

    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    note = notes / "note.md"
    note.write_text("# Note\nFirst")
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]))

    def request(path, method="GET"):
        return Request.blank(
            path, environ={"REMOTE_ADDR": "127.0.0.1"}, method=method
        ).get_response(app)

    def modified():
        listing = ElementTree.fromstring(request("/webdav/", "PROPFIND").body)
        item = next(node for node in listing if node.find("{DAV:}href").text == href)
        return item.find(".//{DAV:}getlastmodified").text

    href = (
        "/webdav/"
        + hashlib.md5(b"notes:owner/repo:note.md", usedforsecurity=False).hexdigest()
        + ".md"
    )
    first = modified()
    assert modified() == first
    assert "First" in request(href).text
    stat = note.stat()
    note.write_text("# Note\nSecond")
    os.utime(note, ns=(stat.st_atime_ns, stat.st_mtime_ns - 1_000_000_000))
    body = request(href).text
    changed = modified()
    assert changed > first
    assert "Second" in body
    assert f"\nupdated_time: {changed.replace('+00:00', 'Z')}\n" in body
    assert request(href).text == body


def test_joplin_listing_survives_restart_and_detects_backdated_changes(tmp_path):
    import hashlib
    import os
    import time

    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    note = notes / "note.md"
    note.write_text("First")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])

    def listing(app):
        response = Request.blank(
            "/webdav/", environ={"REMOTE_ADDR": "127.0.0.1"}, method="PROPFIND"
        ).get_response(app)
        return {
            node.find("{DAV:}href").text: node.find(".//{DAV:}getlastmodified").text
            for node in ElementTree.fromstring(response.body)
        }

    app = make_control_app(session)
    first = listing(app)
    restarted = make_control_app(session)
    assert listing(restarted) == first
    href = (
        f"/webdav/{hashlib.md5(b'notes:owner/repo:note.md', usedforsecurity=False).hexdigest()}.md"
    )
    original_mtime = note.stat().st_mtime_ns
    time.sleep(0.01)
    note.write_text("Second\nupdated_time: body text")
    os.utime(note, ns=(original_mtime, original_mtime))
    changed = listing(app)
    body = Request.blank(href, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(app).text
    assert changed[href] > first[href]
    assert f"\nupdated_time: {changed[href].replace('+00:00', 'Z')}\n" in body
    assert "Second\nupdated_time: body text" in body
    restarted = make_control_app(session)
    body = Request.blank(href, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(restarted).text
    restarted_listing = listing(restarted)
    assert f"\nupdated_time: {restarted_listing[href].replace('+00:00', 'Z')}\n" in body
    assert restarted_listing[href] > first[href]


def test_joplin_listing_advances_past_future_mtime(tmp_path):
    import hashlib
    import os
    import time

    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    note = notes / "note.md"
    note.write_text("First")
    future = time.time() + 86400
    os.utime(note, (future, future))
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]))
    href = (
        f"/webdav/{hashlib.md5(b'notes:owner/repo:note.md', usedforsecurity=False).hexdigest()}.md"
    )

    def modified():
        listing = ElementTree.fromstring(
            Request.blank("/webdav/", environ={"REMOTE_ADDR": "127.0.0.1"}, method="PROPFIND")
            .get_response(app)
            .body
        )
        return next(
            node.find(".//{DAV:}getlastmodified").text
            for node in listing
            if node.find("{DAV:}href").text == href
        )

    first = modified()
    note.write_text("Second")
    assert modified() > first


def test_changed_notebooks_do_not_hide_new_dashboard_notebooks(tmp_path, monkeypatch):
    import os
    import time

    from workdash import repository_knowledge
    from workdash.control.httpserver import webdav

    # Keep the listing clock ahead of the filesystem, as in two adjacent syncs.
    now_ms = time.time_ns() // 1_000_000 + 60_000
    clock = SimpleNamespace(time_ns=lambda: now_ms * 1_000_000)
    monkeypatch.setattr(webdav, "time", clock)
    monkeypatch.setattr(repository_knowledge, "time", clock)
    analyses = tmp_path / "cache/analyses"
    analyses.mkdir(parents=True)
    (analyses / "owner_alpha_ISSUE1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/alpha", "number": 1, "item_type": "issue"}})
    )
    analysis = analyses / "owner_alpha_ISSUE-1.md"
    analysis.write_text("Analysis")
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[SimpleNamespace(repo="owner/alpha", todo_target=None)],
    )
    app = make_control_app(session)

    def modified_items():
        listing = Request.blank(
            "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)
        assert listing.status_int == 207
        return {
            node.findtext("{DAV:}href"): node.findtext(".//{DAV:}getlastmodified")
            for node in ElementTree.fromstring(listing.body)
            if node.findtext("{DAV:}href").endswith(".md")
        }

    future = time.time() + 86400
    os.utime(analysis, (future, future))
    before = modified_items()
    wall_clock = datetime.fromtimestamp(now_ms / 1000, UTC).isoformat(timespec="milliseconds")
    assert max(before.values()) <= wall_clock

    os.utime(analysis, (future + 1, future + 1))
    changed = modified_items()
    alpha = hashlib.md5(b"repo:owner/alpha", usedforsecurity=False).hexdigest()
    assert changed[f"/webdav/{alpha}.md"] > before[f"/webdav/{alpha}.md"]
    cursor = max(changed.values())
    assert cursor > wall_clock

    session.work_items = [SimpleNamespace(repo="owner/bravo", todo_target=None)]
    refreshed = modified_items()
    now_ms += 1000
    app = make_control_app(session)
    restarted = modified_items()
    for key in (b"repo:owner/bravo", b"notes:owner/bravo"):
        item = f"/webdav/{hashlib.md5(key, usedforsecurity=False).hexdigest()}.md"
        assert refreshed[item] > cursor
        assert restarted[item] == refreshed[item]


def test_joplin_downloads_listed_notes_and_analyses_without_rediscovery(tmp_path):
    import hashlib
    from unittest.mock import patch

    from workdash.control.httpserver import webdav

    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    for name in ("one", "two"):
        (notes / f"{name}.md").write_text(f"Note {name}")
    analyses = tmp_path / "cache/analyses"
    analyses.mkdir(parents=True)
    for number in (1, 2):
        (analyses / f"owner_repo_ISSUE{number}.json").write_text(
            json.dumps(
                {"work_item": {"repo": "owner/repo", "number": number, "item_type": "issue"}}
            )
        )
        (analyses / f"owner_repo_ISSUE-{number}.md").write_text(f"Analysis {number}")
    item = SimpleNamespace(repo="owner/repo", todo_target=None, pinned=False)
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[item]))
    assert (
        Request.blank("/webdav/", environ={"REMOTE_ADDR": "127.0.0.1"}, method="PROPFIND")
        .get_response(app)
        .status_int
        == 207
    )
    ids = [f"notes:owner/repo:{name}.md" for name in ("one", "two")]
    ids += [f"analysis:owner/repo:ISSUE:{number}" for number in (1, 2)]
    with (
        patch.object(webdav, "_discover_notes", wraps=webdav._discover_notes) as note_scan,
        patch.object(webdav, "notebook_inventory", wraps=webdav.notebook_inventory) as inventory,
    ):
        item.pinned = True
        for item_id, body in zip(
            ids, ("Note one", "Note two", "Analysis 1", "Analysis 2"), strict=True
        ):
            path = f"/webdav/{hashlib.md5(item_id.encode(), usedforsecurity=False).hexdigest()}.md"
            response = Request.blank(path, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(app)
            assert response.status_int == 200 and body in response.text
        assert note_scan.call_count == inventory.call_count == 0


def test_cached_notebook_disappears_when_todo_target_changes_in_place(tmp_path):
    todo = SimpleNamespace(repo="owner/todos", todo_target="https://github.com/owner/first.git")
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[todo])
    app = make_control_app(session)
    notebook_id = hashlib.md5(b"repo:owner/first", usedforsecurity=False).hexdigest()
    request = Request.blank(f"/webdav/{notebook_id}.md", environ={"REMOTE_ADDR": "127.0.0.1"})

    assert request.get_response(app).status_int == 200
    todo.todo_target = "https://github.com/owner/second.git"
    assert request.get_response(app).status_int == 404


def test_listed_download_does_not_check_unrelated_directories(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path

    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    (notes / "note.md").write_text("My note")
    unrelated = []
    for number in range(20):
        directory = notes / f"other{number}"
        directory.mkdir()
        unrelated.append(directory)
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]))
    assert (
        Request.blank("/webdav/", environ={"REMOTE_ADDR": "127.0.0.1"}, method="PROPFIND")
        .get_response(app)
        .status_int
        == 207
    )
    original = Path.lstat
    checked = []

    def tracked(path, *args, **kwargs):
        if path in unrelated:
            checked.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", tracked)
    note_id = hashlib.md5(b"notes:owner/repo:note.md", usedforsecurity=False).hexdigest()
    response = Request.blank(
        f"/webdav/{note_id}.md", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 200 and "My note" in response.text
    assert not checked


def test_cached_analysis_disappears_when_metadata_is_removed(tmp_path):
    import hashlib

    analyses = tmp_path / "cache/analyses"
    analyses.mkdir(parents=True)
    metadata = analyses / "owner_repo_ISSUE1.json"
    metadata.write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "owner_repo_ISSUE-1.md").write_text("analysis")
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]))
    href = f"/webdav/{hashlib.md5(b'analysis:owner/repo:ISSUE:1', usedforsecurity=False).hexdigest()}.md"
    Request.blank("/webdav/", environ={"REMOTE_ADDR": "127.0.0.1"}, method="PROPFIND").get_response(
        app
    )
    assert (
        Request.blank(href, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(app).status_int
        == 200
    )
    metadata.unlink()
    assert (
        Request.blank(href, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(app).status_int
        == 404
    )


def test_future_mtime_does_not_hide_edit_after_restart(tmp_path):
    import hashlib
    import os
    import time

    note = tmp_path / "notes/owner/repo/note.md"
    note.parent.mkdir(parents=True)
    note.write_text("First")
    future = time.time() + 86400
    os.utime(note, (future, future))
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])
    href = (
        f"/webdav/{hashlib.md5(b'notes:owner/repo:note.md', usedforsecurity=False).hexdigest()}.md"
    )

    def modified():
        listing = ElementTree.fromstring(
            Request.blank("/webdav/", environ={"REMOTE_ADDR": "127.0.0.1"}, method="PROPFIND")
            .get_response(make_control_app(session))
            .body
        )
        return next(
            node.find(".//{DAV:}getlastmodified").text
            for node in listing
            if node.find("{DAV:}href").text == href
        )

    first = modified()
    time.sleep(0.01)
    note.write_text("Second")
    os.utime(note, (future, future))
    assert modified() > first
