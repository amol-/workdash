import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from webob import Request

from workdash.control.httpserver.app import make_control_app


def test_joplin_can_read_analyses_without_access_to_control_state(tmp_path):
    analyses = tmp_path / "analyses"
    analyses.mkdir()
    metadata = {"work_item": {"repo": "owner/repo", "number": 42, "item_type": "issue"}}
    (analyses / "owner_repo_ISSUE42.json").write_text(json.dumps(metadata))
    analysis = analyses / "owner_repo_ISSUE-42.md"
    analysis.write_text("The analysis body")
    (analyses / "owner_repo_ISSUE43.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 43, "item_type": "issue"}})
    )
    (analyses / "owner_repo_ISSUE43.md").write_text("legacy ignored")
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=[])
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


@pytest.mark.parametrize("repo", ["owner/repo/extra", "owner/."])
def test_invalid_notebook_name_is_not_published(tmp_path, repo):
    for items in ([SimpleNamespace(repo=repo, todo_target=None)], []):
        session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=items)
        listing = Request.blank(
            "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(make_control_app(session))

        assert listing.status_int == 207
        assert f"/webdav/{repo.replace('/', '__')}/" not in listing.text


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


@pytest.mark.parametrize("link", ["owner", "owner/repo"])
def test_notebook_restoration_skips_symlink_directories(tmp_path, link):
    marker = tmp_path / "outside/owner/repo/notes"
    marker.parent.mkdir(parents=True)
    marker.touch()
    alias = tmp_path / ".joplin-notebooks" / link
    alias.parent.mkdir(parents=True)
    alias.symlink_to(tmp_path / "outside" / link, target_is_directory=True)
    session = SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[])

    listing = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(make_control_app(session))

    assert listing.status_int == 207
    assert "/webdav/owner__repo/" not in listing.text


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


@pytest.mark.parametrize("repo", ["owner/repo", f"{'o' * 125}/{'r' * 125}"])
def test_first_note_publishes_memory_after_restart_and_direct_download(tmp_path, repo):
    memory = tmp_path / "memory" / repo
    memory.mkdir(parents=True)
    guide = memory / "guide.md"
    guide.write_text("Original memory body")
    session = SimpleNamespace(
        webdav_cache_root=tmp_path / "cache",
        work_items=[SimpleNamespace(repo=repo, todo_target=None)],
    )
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
    ctime = datetime.fromtimestamp(later.stat().st_ctime, UTC).isoformat(timespec="milliseconds")
    assert timestamps()[item_href(f"memory:{repo}:later.md")] == ctime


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

    from workdash.control.httpserver import webdav

    # Keep the listing clock ahead of the filesystem, as in two adjacent syncs.
    now_ms = time.time_ns() // 1_000_000 + 60_000
    monkeypatch.setattr(webdav, "time", SimpleNamespace(time_ns=lambda: now_ms * 1_000_000))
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
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path / "cache", work_items=[]))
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
        patch.object(
            webdav, "_discover_analyses", wraps=webdav._discover_analyses
        ) as analysis_scan,
    ):
        for item, body in zip(
            ids, ("Note one", "Note two", "Analysis 1", "Analysis 2"), strict=True
        ):
            path = f"/webdav/{hashlib.md5(item.encode(), usedforsecurity=False).hexdigest()}.md"
            response = Request.blank(path, environ={"REMOTE_ADDR": "127.0.0.1"}).get_response(app)
            assert response.status_int == 200 and body in response.text
        assert note_scan.call_count == analysis_scan.call_count == 0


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
