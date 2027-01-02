import hashlib
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from webob import Request

from workdash.control.httpserver.app import make_control_app
from workdash.models import WorkItemType


def test_dashboard_repositories_sync_alongside_disk_knowledge(tmp_path):
    disk_repo = tmp_path / "owner" / "disk"
    (disk_repo / "notes").mkdir(parents=True)
    (disk_repo / "notes" / "local.md").write_text("# Local note\n\nLocal context")
    (disk_repo / "analyses").mkdir()
    (disk_repo / "analyses" / "ISSUE-1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/disk", "number": 1, "item_type": "issue"}})
    )
    (disk_repo / "analyses" / "ISSUE-1.md").write_text("Local analysis")
    (disk_repo / "memory").mkdir()
    (disk_repo / "memory" / "local.md").write_text("# Local memory\n\nMemory context")
    row = SimpleNamespace(repo="Other/Empty", item_type=WorkItemType.ISSUE)
    targeted = SimpleNamespace(
        repo="owner/todos", item_type=WorkItemType.ISSUE, todo_target="owner/target"
    )
    untargeted = SimpleNamespace(repo="owner/todos", item_type=WorkItemType.ISSUE, todo_target=None)
    session = SimpleNamespace(
        webdav_cache_root=tmp_path,
        config=SimpleNamespace(todo_repository="Owner/Todos"),
        work_items=[targeted, untargeted],
    )
    app = make_control_app(session)

    def request(path="", method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    def listing():
        nodes = ElementTree.fromstring(request(method="PROPFIND").body)
        hrefs = [node.text for node in nodes.iter("{DAV:}href")]
        assert len(hrefs) == len(set(hrefs))
        return nodes, hrefs

    def item_file(prefix, repo):
        return hashlib.md5(f"{prefix}:{repo}".encode(), usedforsecurity=False).hexdigest() + ".md"

    def timestamp(nodes, item):
        return next(
            node.findtext(".//{DAV:}getlastmodified")
            for node in nodes
            if node.findtext("{DAV:}href") == f"/webdav/{item}"
        )

    initial, hrefs = listing()
    assert {href for href in hrefs if "__" in href} == {"/webdav/owner__disk/"}
    disk_file = item_file("repo", "owner/disk")
    baseline = set(hrefs)
    disk_contents = {
        item_file("notes", "owner/disk:local.md"): "Local context",
        item_file("analysis", "owner/disk:ISSUE:1"): "Local analysis",
        item_file("memory", "owner/disk:local.md"): "Memory context",
    }
    assert {f"/webdav/{path}" for path in disk_contents} <= baseline

    session.work_items.extend(
        [row, row, SimpleNamespace(repo="owner/disk", item_type=WorkItemType.ISSUE)]
    )
    refreshed, hrefs = listing()
    assert {href for href in hrefs if "__" in href} == {
        "/webdav/owner__disk/",
        "/webdav/Other__Empty/",
    }
    repo_file = item_file("repo", row.repo)
    notes_file = item_file("notes", row.repo)
    assert set(hrefs) == baseline | {
        f"/webdav/{repo_file}",
        f"/webdav/{notes_file}",
        "/webdav/Other__Empty/",
    }
    for path, content in disk_contents.items():
        assert content in request(path).text
    assert timestamp(refreshed, repo_file) > timestamp(initial, disk_file)
    assert timestamp(refreshed, notes_file) > timestamp(initial, disk_file)
    assert timestamp(refreshed, disk_file) == timestamp(initial, disk_file)
    assert request(repo_file).text.startswith("Other__Empty\n\n")
    repeated, repeated_hrefs = listing()
    assert repeated_hrefs == hrefs
    assert timestamp(repeated, notes_file) == timestamp(refreshed, notes_file)

    session.work_items.remove(row)
    session.work_items.remove(row)
    assert request(notes_file).status_int == 404
    session.work_items.append(row)

    app = make_control_app(session)
    _, restart_hrefs = listing()
    assert {f"/webdav/{repo_file}", f"/webdav/{notes_file}"} <= set(restart_hrefs)
    assert f"parent_id: {repo_file[:-3]}" in request(notes_file).text.splitlines()
    assert not (tmp_path / "Other").exists()

    note_id = "a" * 32
    note = f"First note\n\nOriginal text\n\nid: {note_id}\nparent_id: {notes_file[:-3]}\ntype_: 1"
    for todo_repo in (targeted.repo, targeted.todo_target):
        todo_notes_id = item_file("notes", todo_repo)[:-3]
        todo_note = note.replace(f"parent_id: {notes_file[:-3]}", f"parent_id: {todo_notes_id}")
        assert request(f"{note_id}.md", "PUT", todo_note.encode()).status_int == 204
        assert not (tmp_path / todo_repo / "notes").exists()
    assert request(f"{note_id}.md", "PUT", note.encode()).status_int == 201
    assert "First note\n\nOriginal text" in request(f"{note_id}.md").text
    assert (
        request(f"{note_id}.md", "PUT", note.replace("Original", "Edited").encode()).status_int
        == 204
    )
    session.work_items.clear()
    assert "First note\n\nEdited text" in request(f"{note_id}.md").text
    assert f"/webdav/{notes_file}" in listing()[1]
    (saved_note,) = (tmp_path / "Other" / "Empty" / "notes").glob("*.md")
    assert "Edited text" in saved_note.read_text()


@pytest.mark.parametrize(
    ("disk_name", "dashboard_repo", "aliased_component"),
    [
        ("Repo", "Owner/repo", "Owner/repo"),
        ("Other", "owner/repo", "owner"),
        ("Other", "owner/repo", None),
    ],
    ids=["repo-alias", "owner-alias-before-first-note", "distinct-owner"],
)
def test_dashboard_projection_requires_exact_existing_directory_names(
    tmp_path, monkeypatch, disk_name, dashboard_repo, aliased_component
):
    disk_repo = tmp_path / "Owner" / disk_name
    note = disk_repo / "notes" / "local.md"
    note.parent.mkdir(parents=True)
    note.write_text("# Local note\n\nOriginal text")
    if aliased_component is None:
        if (tmp_path / "owner").exists():
            pytest.skip("filesystem cannot store differently cased directory names")
        (tmp_path / dashboard_repo).mkdir(parents=True)
    elif not (tmp_path / aliased_component).exists():
        is_dir = Path.is_dir
        monkeypatch.setattr(
            Path, "is_dir", lambda path: path == tmp_path / aliased_component or is_dir(path)
        )

    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=[])
    app = make_control_app(session)

    def request(path="", method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    def hrefs():
        listing = request(method="PROPFIND")
        assert listing.status_int == 207
        return [node.text for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")]

    initial = hrefs()
    assert f"/webdav/Owner__{disk_name}/" in initial
    session.work_items.append(SimpleNamespace(repo=dashboard_repo, item_type=WorkItemType.PR))
    if aliased_component is None:
        assert "/webdav/owner__repo/" in hrefs()
    else:
        assert hrefs() == initial
        notes_id = hashlib.md5(
            f"notes:{dashboard_repo}".encode(), usedforsecurity=False
        ).hexdigest()
        new_id = "a" * 32
        body = f"First note\n\nNew text\n\nid: {new_id}\nparent_id: {notes_id}\ntype_: 1"
        assert request(f"{new_id}.md", "PUT", body.encode()).status_int == 204
        if aliased_component == "owner":
            assert not (tmp_path / dashboard_repo).exists()
    note_id = hashlib.md5(
        f"notes:Owner/{disk_name}:local.md".encode(), usedforsecurity=False
    ).hexdigest()
    assert f"/webdav/{note_id}.md" in initial
    assert "Original text" in request(f"{note_id}.md").text
    assert note.read_text() == "# Local note\n\nOriginal text"


@pytest.mark.parametrize("disk_backed", [False, True], ids=["dashboard-notes", "disk-memory"])
@pytest.mark.parametrize("direct", [False, True], ids=["joplin", "direct"])
def test_first_note_spelling_check_only_applies_to_dashboard_seeds(
    tmp_path, monkeypatch, direct, disk_backed
):
    owner = tmp_path / "Owner"
    alias = tmp_path / "owner"
    category = "memory" if disk_backed else "notes"
    destination = alias / "repo" / category
    if disk_backed:
        analyses = owner / "repo" / "analyses"
        analyses.mkdir(parents=True)
        (analyses / "ISSUE-1.json").write_text(
            json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
        )
        (analyses / "ISSUE-1.md").write_text("Existing analysis")
        destination.mkdir(parents=True)
    iterdir = Path.iterdir

    def list_case_insensitive_directory(path):
        return (entry for entry in iterdir(path) if path != tmp_path or entry != alias)

    class Upload(BytesIO):
        def read(self, *args):
            owner.mkdir(exist_ok=True)
            if disk_backed or not alias.exists():
                # A case-insensitive volume enumerates only the actual directory spelling.
                monkeypatch.setattr(Path, "iterdir", list_case_insensitive_directory)
            return super().read(*args)

    session = SimpleNamespace(
        webdav_cache_root=tmp_path,
        work_items=[SimpleNamespace(repo="owner/repo", item_type=WorkItemType.PR)],
    )
    app = make_control_app(session)
    if direct:
        path = f"owner__repo/{category}/first.md"
        body = b"New text"
    else:
        notes_id = hashlib.md5(f"{category}:owner/repo".encode(), usedforsecurity=False).hexdigest()
        note_id = "a" * 32
        path = f"{note_id}.md"
        body = f"First note\n\nNew text\n\nid: {note_id}\nparent_id: {notes_id}\ntype_: 1".encode()
    request = Request.blank(f"/webdav/{path}", method="PUT", environ={"REMOTE_ADDR": "127.0.0.1"})
    request.body_file_raw = Upload(body)
    request.content_length = len(body)
    assert request.get_response(app).status_int == (201 if disk_backed else 403)
    assert owner.is_dir()
    if disk_backed:
        (saved_note,) = destination.glob("*.md")
        assert "New text" in saved_note.read_text()
    else:
        assert not list(destination.glob("*.md"))


@pytest.mark.parametrize("boundary", ["owner", "repo", "notes"])
def test_dashboard_projection_does_not_follow_symlinks(tmp_path, boundary):
    data = tmp_path / "data"
    owner = data / "owner"
    repo = owner / "repo"
    notes = repo / "notes"
    link = {"owner": owner, "repo": repo, "notes": notes}[boundary]
    outside = tmp_path / "outside"
    outside_notes = outside / notes.relative_to(link)
    outside_notes.mkdir(parents=True)
    (outside_notes / "local.md").write_text("Private")
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)
    session = SimpleNamespace(
        webdav_cache_root=data,
        work_items=[SimpleNamespace(repo="owner/repo", item_type=WorkItemType.PR)],
    )
    app = make_control_app(session)

    def request(path, method="GET", body=None):
        return Request.blank(
            f"/webdav/{path}", method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    notes_id = hashlib.md5(b"notes:owner/repo", usedforsecurity=False).hexdigest()
    assert request(f"{notes_id}.md").text.startswith("notes\n\n")
    assert request("owner__repo/notes/local.md").status_int == 404
    note_id = "a" * 32
    body = f"New note\n\nNew body\n\nid: {note_id}\nparent_id: {notes_id}\ntype_: 1"
    assert request(f"{note_id}.md", "PUT", body.encode()).status_int == 204
    assert request("owner__repo/notes/new.md", "PUT", b"New body").status_int == 204
    assert list(outside_notes.iterdir()) == [outside_notes / "local.md"]


def test_joplin_can_read_analyses_without_access_to_control_state(tmp_path):
    analyses = tmp_path / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    metadata = {"work_item": {"repo": "owner/repo", "number": 42, "item_type": "issue"}}
    (analyses / "ISSUE-42.json").write_text(json.dumps(metadata))
    analysis = analyses / "ISSUE-42.md"
    analysis.write_text("The analysis body")
    (analyses / "ISSUE-43.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 43, "item_type": "issue"}})
    )
    (analyses / "ISSUE43.md").write_text("legacy ignored")
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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
    assert request(items[0], "PUT").status_int == 204
    assert request("/webdav/owner__repo/analyses/ISSUE-42.json").status_int == 404
    assert request("/api/v0/info").status_int == 403


def test_webdav_applies_browser_guards_before_dispatch(tmp_path):
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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
    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    existing = notes / "ideas.md"
    existing.write_text("# Ideas\n\nOriginal body\n")
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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


def test_joplin_ignores_writes_outside_known_notes(tmp_path):
    analyses = tmp_path / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "ISSUE-1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    analysis = analyses / "ISSUE-1.md"
    analysis.write_text("Protected analysis")
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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
        next((tmp_path / "owner/repo/notes").glob(f"{note_id}--*.md"))
    ).read_text() == '<!-- workdash-title: "Title" -->\nBody'
    assert request(analysis_path, "DELETE").status_int == 204
    assert request(analysis_path, "PUT", body).status_int == 204
    assert analysis.read_text() == "Protected analysis"
    assert (
        request(
            f"/webdav/{'c' * 32}.md", "PUT", body.replace(folder_id.encode(), b"0" * 32)
        ).status_int
        == 204
    )


def test_joplin_ignores_writes_to_read_only_items(tmp_path):
    analyses = tmp_path / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "ISSUE-1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    analysis = analyses / "ISSUE-1.md"
    analysis.write_text("Protected analysis")
    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir()
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()), server_version="test"
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND")
    items = {
        node.text: request(node.text).text
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md")
    }
    analysis_path, analysis_item = next(
        (path, content) for path, content in items.items() if content.startswith("ISSUE-1\n")
    )

    # Read-only items are acknowledged and ignored, never modified or deleted.
    assert request(analysis_path, "DELETE").status_int == 204
    assert request(analysis_path, "PUT", analysis_item.encode()).status_int == 204
    trashed = analysis_item + "\ndeleted_time: 123"
    assert request(analysis_path, "PUT", trashed.encode()).status_int == 204
    assert analysis.read_text() == "Protected analysis"
    assert request(f"/webdav/{'d' * 32}.md", "DELETE").status_int == 404

    # Creates into read-only notebooks and attachment uploads are ignored too.
    analyses_folder_id = next(
        path.rsplit("/", 1)[1][:-3]
        for path, content in items.items()
        if content.startswith("analyses\n")
    )
    note_id = "e" * 32
    body = f"Title\n\nBody\n\nid: {note_id}\nparent_id: {analyses_folder_id}\ntype_: 1".encode()
    assert request(f"/webdav/{note_id}.md", "PUT", body).status_int == 204
    assert request("/webdav/.resource/attachment", "PUT", b"blob").status_int == 204
    assert analysis.read_text() == "Protected analysis"
    assert not list(notes.iterdir())
    assert not (tmp_path / ".resource").exists()

    # Writable notes still sync after the ignored writes.
    notes_folder_id = next(
        path.rsplit("/", 1)[1][:-3]
        for path, content in items.items()
        if content.startswith("notes\n")
    )
    body = f"Title\n\nBody\n\nid: {note_id}\nparent_id: {notes_folder_id}\ntype_: 1".encode()
    assert request(f"/webdav/{note_id}.md", "PUT", body).status_int == 201
    assert request(f"/webdav/{note_id}.md").status_int == 200
    assert request(f"/webdav/{note_id}.md", "DELETE").status_int == 204
    assert not list(notes.iterdir())


@pytest.mark.parametrize("category", ["notes", "memory"])
@pytest.mark.parametrize("target_kind", ["other_repository", "same_repository", "missing"])
def test_joplin_rejects_symlink_note_destination(tmp_path, category, target_kind):
    (tmp_path / "owner" / "first" / "notes").mkdir(parents=True)
    root = tmp_path / "owner" / "first" / category
    root.mkdir(parents=True, exist_ok=True)
    other = tmp_path / "owner" / "second" / category
    other.mkdir(parents=True)
    target = (other if target_kind == "other_repository" else root) / "protected.md"
    if target_kind != "missing":
        target.write_text("Protected content")
    note_id = "a" * 32
    origin = hashlib.md5(
        f"{category}/owner/first:{note_id}.md".encode(), usedforsecurity=False
    ).hexdigest()
    destination = root / f"{note_id}--{origin}.md"
    destination.symlink_to(target)
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path, work_items=()))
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


def test_joplin_can_create_an_empty_note(tmp_path):
    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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
    folder_id = folder.rsplit("/", 1)[1][:-3]
    note_id = "e" * 32
    body = f"Empty\n\nid: {note_id}\nparent_id: {folder_id}\ntype_: 1".encode()
    response = Request.blank(
        f"/webdav/{note_id}.md", method="PUT", body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 201
    assert next(notes.glob(f"{note_id}--*.md")).read_text() == '<!-- workdash-title: "Empty" -->\n'


@pytest.mark.parametrize("setting", ["encryption_applied: 1", "markup_language: 2", "is_todo: 1"])
def test_joplin_rejects_unsupported_notes(tmp_path, setting):
    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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
    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    note_id = "e" * 32
    note = notes / f"{note_id}.md"
    note.write_text("# Existing\n\nKeep this")
    note_id = hashlib.md5(
        f"notes:owner/repo:{note.name}".encode(), usedforsecurity=False
    ).hexdigest()
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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
    analyses = tmp_path / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "ISSUE-1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "ISSUE-1.md").write_text("Read only")
    memory = tmp_path / "owner" / "repo" / "memory"
    memory.mkdir(parents=True)
    (memory / "guide.md").write_text("# Guide\n\nMemory")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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
        file = next((tmp_path / "owner" / "repo" / name).glob(f"{note_id}--*.md"))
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
        request(analysis_path, "PUT", (analysis + "\ndeleted_time: 123").encode()).status_int == 204
    )
    assert (analyses / "ISSUE-1.md").read_text() == "Read only"
    memory.rename(tmp_path / "owner" / "repo" / "removed-memory")
    listing = request("/webdav/", "PROPFIND")
    assert not any(
        request(n.text).text.startswith("memory\n")
        for n in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if n.text.endswith(".md")
    )


def test_joplin_preserves_body_headings_and_text(tmp_path):
    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    note_id = "a" * 32
    note = notes / f"{note_id}.md"
    note.write_text("# Old title\n\nOriginal")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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

    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    for i in range(20):
        (notes / f"{i:032x}.md").write_text(f"# Note {i}\n\nContent")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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
    analyses = tmp_path / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "ISSUE-1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "ISSUE-1.md").write_text("Analysis")
    memory = tmp_path / "owner" / "repo" / "memory"
    memory.mkdir(parents=True)
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
        server_version="test",
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    assert request("/webdav/owner__repo/", "PROPFIND").status_int == 207
    analysis = "/webdav/owner__repo/analyses/ISSUE-1.md"
    assert request(analysis).text == "Analysis"
    assert request(analysis, "PUT", b"bad").status_int == 204
    for category in ("notes", "memory"):
        path = f"/webdav/owner__repo/{category}/test.md"
        file = tmp_path / "owner" / "repo" / category / "test.md"
        assert request(path, "PUT", b"# Document").status_int == 201
        assert file.read_bytes() == b"# Document"
        assert request(path).text == "# Document"
        assert request(path, "DELETE").status_int == 204
        assert not file.exists()
        assert request(path).status_int == 404
    assert request("/webdav/owner__repo/analyses/ISSUE-1.json").status_int == 404


def test_webdav_listing_hrefs_can_be_followed_with_reserved_characters(tmp_path):
    notes = tmp_path / "owner" / "repo" / "notes"
    directory = notes / "plans #1?"
    directory.mkdir(parents=True)
    (directory / "a#b?.md").write_text("Reserved characters")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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
    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    memory = tmp_path / "owner" / "repo" / "memory"
    memory.mkdir(parents=True)
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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
    assert not list(tmp_path.rglob("joplin-info.json"))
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
    assert request("/webdav/owner__repo/analyses/nested", "MKCOL").status_int == 204
    assert request("/webdav/unknown__repo/notes/nested", "MKCOL").status_int == 204
    (notes / "link").symlink_to(tmp_path, target_is_directory=True)
    assert request("/webdav/owner__repo/notes/link/escape", "MKCOL").status_int == 403


@pytest.mark.parametrize("category", ["notes", "memory"])
@pytest.mark.parametrize("link_kind", ["file", "directory"])
def test_virtual_paths_do_not_follow_symlinks_outside_repository(tmp_path, category, link_kind):
    root = tmp_path / "owner" / "repo" / category
    root.mkdir(parents=True)
    # Memory is only projected for repositories discovered through their notes directory.
    (root.parent / "notes").mkdir(exist_ok=True)
    outside = tmp_path / "state.md"
    outside.write_text("private Workdash state")
    if link_kind == "file":
        (root / "link.md").symlink_to(outside)
        suffix = "link.md"
    else:
        (root / "link").symlink_to(outside.parent, target_is_directory=True)
        suffix = "link/state.md"
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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
    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    existing = notes / ("a" * 32 + ".md")
    existing.write_text("original body")
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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
    analyses = tmp_path / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "invalid.json").write_text(
        json.dumps({"work_item": {"repo": None, "number": 1, "item_type": "issue"}})
    )
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
    app = make_control_app(session, server_version="test")
    response = Request.blank(
        "/webdav/", method="PROPFIND", environ={"REMOTE_ADDR": "127.0.0.1"}
    ).get_response(app)
    assert response.status_int == 207


@pytest.mark.parametrize("category", ["notes", "memory"])
def test_literal_files_are_not_projected_as_notes(tmp_path, category):
    for name in ("notes", "memory"):
        (tmp_path / "owner" / "repo" / name).mkdir(parents=True)
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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
        target = tmp_path / "owner" / "repo" / "notes" / "note.md"
        target.parent.mkdir(parents=True)
        (target.parent / "readable.md").write_text("readable content")
        unreadable_key, readable_key = "notes:owner/repo:note.md", "notes:owner/repo:readable.md"
    else:
        target = tmp_path / "owner" / "repo" / "analyses" / "ISSUE-1.md"
        target.parent.mkdir(parents=True)
        for number in (1, 2):
            (target.parent / f"ISSUE-{number}.json").write_text(
                json.dumps(
                    {"work_item": {"repo": "owner/repo", "number": number, "item_type": "issue"}}
                )
            )
        (target.parent / "ISSUE-2.md").write_text("readable content")
        unreadable_key, readable_key = "analysis:owner/repo:ISSUE:1", "analysis:owner/repo:ISSUE:2"
    target.write_text("content")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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
            path = tmp_path / "owner" / repo / category / f"{category}.md"
            path.parent.mkdir(parents=True)
            path.write_text(f"# {repo} {category}\n\nOriginal {repo} {category}")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()),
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
                in (tmp_path / "owner" / repo / category / f"{category}.md").read_text()
            )
            other = "second" if repo == "first" else "first"
            other_text = (tmp_path / "owner" / other / category / f"{category}.md").read_text()
            assert f"{other} {category}" in other_text
            assert f"Edited {repo} {category}" not in other_text


def test_webdav_does_not_expose_or_modify_workdash_state(tmp_path):
    state = {
        "config.json": '{"github_username": "private-user"}',
        "workdash.log": "private log entry",
        "data/sessions/namespace/session.json": '{"session": "private-session"}',
        "data/owner/repo/analyses/ISSUE-1.json": json.dumps(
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
    (tmp_path / "data/owner/repo/analyses/ISSUE-1.md").write_text("Public analysis")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path / "data", work_items=()),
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
            assert request(path, "PUT", b"replacement").status_int in (204, 403, 404, 405)
            assert request(path, "DELETE").status_int in (204, 403, 404, 405)
        assert (tmp_path / name).read_text() == content


def test_listings_only_read_requested_items_and_isolate_invalid_markdown(tmp_path, monkeypatch):
    from pathlib import Path

    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    good = notes / "good.md"
    bad = notes / "bad.md"
    good.write_text("# Good\nContent")
    bad.write_bytes(b"\xff")
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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

    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    note = notes / "note.md"
    note.write_text("# Note\nFirst")
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path, work_items=()))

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

    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    note = notes / "note.md"
    note.write_text("First")
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())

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

    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    note = notes / "note.md"
    note.write_text("First")
    future = time.time() + 86400
    os.utime(note, (future, future))
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path, work_items=()))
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


def test_joplin_downloads_listed_notes_and_analyses_without_rediscovery(tmp_path):
    import hashlib
    from unittest.mock import patch

    from workdash.control.httpserver import webdav

    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    for name in ("one", "two"):
        (notes / f"{name}.md").write_text(f"Note {name}")
    analyses = tmp_path / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    for number in (1, 2):
        (analyses / f"ISSUE-{number}.json").write_text(
            json.dumps(
                {"work_item": {"repo": "owner/repo", "number": number, "item_type": "issue"}}
            )
        )
        (analyses / f"ISSUE-{number}.md").write_text(f"Analysis {number}")
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path, work_items=()))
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

    notes = tmp_path / "owner" / "repo" / "notes"
    notes.mkdir(parents=True)
    (notes / "note.md").write_text("My note")
    unrelated = []
    for number in range(20):
        directory = notes / f"other{number}"
        directory.mkdir()
        unrelated.append(directory)
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path, work_items=()))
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

    analyses = tmp_path / "owner" / "repo" / "analyses"
    analyses.mkdir(parents=True)
    metadata = analyses / "ISSUE-1.json"
    metadata.write_text(
        json.dumps({"work_item": {"repo": "owner/repo", "number": 1, "item_type": "issue"}})
    )
    (analyses / "ISSUE-1.md").write_text("analysis")
    app = make_control_app(SimpleNamespace(webdav_cache_root=tmp_path, work_items=()))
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

    note = tmp_path / "owner" / "repo" / "notes" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("First")
    future = time.time() + 86400
    os.utime(note, (future, future))
    session = SimpleNamespace(webdav_cache_root=tmp_path, work_items=())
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


def test_dotfile_repository_projects_one_notebook_with_base_identity(tmp_path):
    """A sanitization-altered name keeps one notebook and the base-revision IDs."""

    analyses = tmp_path / "owner" / ".github" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "ISSUE-1.json").write_text(
        json.dumps({"work_item": {"repo": "owner/.github", "number": 1, "item_type": "issue"}})
    )
    (analyses / "ISSUE-1.md").write_text("The analysis body")
    notes = tmp_path / "owner" / ".github" / "notes"
    notes.mkdir(parents=True)
    (notes / "idea.md").write_text("# Idea\n\nBody")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()), server_version="test"
    )

    def request(path, method="GET", body=None, **headers):
        return Request.blank(
            path,
            method=method,
            body=body,
            headers=headers,
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)

    def md5(text):
        return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()

    listing = request("/webdav/", "PROPFIND", Depth="1")
    items = {
        node.text: request(node.text).text
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md")
    }
    folders = {
        value.splitlines()[0]: (path, value) for path, value in items.items() if "type_: 2" in value
    }

    # One repository notebook keyed by the raw repo string, as on the base
    # revision; the sanitized "owner__github" notebook must not appear.
    assert set(folders) == {"Workdash", "owner__.github", "analyses", "notes"}
    repo_id = md5("repo:owner/.github")
    assert folders["owner__.github"][0] == f"/webdav/{repo_id}.md"
    for category in ("analyses", "notes"):
        child_id = md5(f"{category}:owner/.github")
        assert folders[category][0] == f"/webdav/{child_id}.md"
        assert f"parent_id: {repo_id}" in folders[category][1]
    assert f"/webdav/{md5('analysis:owner/.github:ISSUE:1')}.md" in items
    assert f"/webdav/{md5('notes:owner/.github:idea.md')}.md" in items

    # Virtual paths keep the raw repository name and read the projected files.
    assert request("/webdav/owner__.github/analyses/ISSUE-1.md").text == "The analysis body"
    assert request("/webdav/owner__.github/notes/idea.md").text == "# Idea\n\nBody"

    # Direct writes through the virtual path land in the raw-named directory.
    assert request("/webdav/owner__.github/notes/new.md", "PUT", b"# New").status_int == 201
    assert (notes / "new.md").read_bytes() == b"# New"


def test_notes_only_dotfile_repository_keeps_base_identity(tmp_path):
    notes = tmp_path / "owner" / ".github" / "notes"
    notes.mkdir(parents=True)
    (notes / "idea.md").write_text("# Idea\n\nBody")
    app = make_control_app(
        SimpleNamespace(webdav_cache_root=tmp_path, work_items=()), server_version="test"
    )

    def request(path, method="GET", body=None, **headers):
        return Request.blank(
            path,
            method=method,
            body=body,
            headers=headers,
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)

    def md5(text):
        return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()

    listing = request("/webdav/", "PROPFIND", Depth="1")
    items = {
        node.text: request(node.text).text
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md")
    }
    folders = {
        value.splitlines()[0]: (path, value) for path, value in items.items() if "type_: 2" in value
    }

    # No sanitized "owner__github" duplicate notebook; the child folders are
    # keyed by the raw repo string exactly as on the base revision.
    assert "owner__github" not in folders
    repo_id = md5("repo:owner/.github")
    notes_id = md5("notes:owner/.github")
    assert folders["owner__.github"][0] == f"/webdav/{repo_id}.md"
    assert folders["notes"][0] == f"/webdav/{notes_id}.md"
    assert f"parent_id: {repo_id}" in folders["notes"][1]
    assert f"/webdav/{md5('notes:owner/.github:idea.md')}.md" in items

    # A Joplin-created note is keyed by the logical origin prefix, so its file
    # name matches the base revision byte for byte.
    new_id = "b" * 32
    body = f"New note\n\nNew body\n\nid: {new_id}\nparent_id: {notes_id}\ntype_: 1".encode()
    assert request(f"/webdav/{new_id}.md", "PUT", body).status_int == 201
    origin = md5(f"notes/owner/.github:{new_id}.md")
    assert (notes / f"{new_id}--{origin}.md").is_file()
