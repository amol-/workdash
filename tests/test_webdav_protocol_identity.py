import json
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from webob import Request

from workdash.control import _make_turbogears_app, _source_and_header_guarded_wsgi_app


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("e2ee", {"value": True, "updatedTime": 1}),
        ("masterKeys", [{"id": "key"}]),
        ("activeMasterKeyId", {"value": "key", "updatedTime": 1}),
        ("ppk", {"value": {"publicKey": "key"}, "updatedTime": 1}),
        ("noteLockKey", "key"),
    ],
)
def test_unsupported_sync_settings_are_rejected_without_persistence(tmp_path, field, value):
    session = SimpleNamespace(
        backend=SimpleNamespace(analysis_cache=SimpleNamespace(root=tmp_path / "cache"))
    )
    app = _source_and_header_guarded_wsgi_app(_make_turbogears_app(session), server_version="test")

    def request(method, body=None):
        return Request.blank(
            "/webdav/info.json",
            method=method,
            body=body,
            environ={"REMOTE_ADDR": "127.0.0.1"},
        ).get_response(app)

    original = json.loads(request("GET").text)
    changed = {**original, field: value}
    assert request("PUT", json.dumps(changed).encode()).status_int == 403
    assert json.loads(request("GET").text) == original
    assert list(tmp_path.rglob("*")) == []


def test_path_derived_note_id_survives_content_edit_and_restart(tmp_path):
    notes = tmp_path / "notes/owner/repo"
    notes.mkdir(parents=True)
    first = notes / "first.md"
    second = notes / "second.md"
    first.write_text("# Same\n\nOriginal")
    second.write_text("# Same\n\nOriginal")
    session = SimpleNamespace(
        backend=SimpleNamespace(analysis_cache=SimpleNamespace(root=tmp_path / "cache"))
    )

    def projected_notes(app):
        def request(path, method="GET"):
            return Request.blank(
                path, method=method, environ={"REMOTE_ADDR": "127.0.0.1"}
            ).get_response(app)

        listing = request("/webdav/", "PROPFIND")
        assert listing.status_int == 207
        return {
            node.text: request(node.text).text
            for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
            if node.text.endswith(".md") and "type_: 1" in request(node.text).text
        }

    app = _source_and_header_guarded_wsgi_app(_make_turbogears_app(session), server_version="test")
    before = projected_notes(app)
    assert len(before) == 2
    first.write_text("# Changed\n\nEdited content")
    after = projected_notes(app)
    assert set(after) == set(before)
    changed_path = next(path for path, content in after.items() if "Edited content" in content)
    assert "Original" in before[changed_path]
    assert sum("Original" in content for content in after.values()) == 1
    restarted = _source_and_header_guarded_wsgi_app(
        _make_turbogears_app(session), server_version="test"
    )
    assert projected_notes(restarted) == after


def test_client_note_identity_stays_with_original_when_copied(tmp_path):
    import hashlib
    import shutil

    original_dir = tmp_path / "notes/owner/zrepo"
    original_dir.mkdir(parents=True)
    session = SimpleNamespace(
        backend=SimpleNamespace(analysis_cache=SimpleNamespace(root=tmp_path / "cache"))
    )
    app = _source_and_header_guarded_wsgi_app(_make_turbogears_app(session), server_version="test")

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    note_id = "a" * 32
    parent = hashlib.md5(b"notes:owner/zrepo", usedforsecurity=False).hexdigest()
    body = f"Title\n\nOriginal\n\nid: {note_id}\nparent_id: {parent}\ntype_: 1".encode()
    assert request(f"/webdav/{note_id}.md", "PUT", body).status_int == 201
    original = next(original_dir.glob("*.md"))
    copy = tmp_path / "notes/owner/arepo" / original.name
    copy.parent.mkdir(parents=True)
    shutil.copyfile(original, copy)
    listing = request("/webdav/", "PROPFIND")
    notes = {
        n.text: request(n.text).text
        for n in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if n.text.endswith(".md") and "type_: 1" in request(n.text).text
    }
    assert len(notes) == 2
    assert f"/webdav/{note_id}.md" in notes
    assert (
        request(f"/webdav/{note_id}.md", "PUT", body.replace(b"Original", b"Edited")).status_int
        == 204
    )
    assert "Edited" in original.read_text()
    assert "Original" in copy.read_text()
    app = _source_and_header_guarded_wsgi_app(_make_turbogears_app(session), server_version="test")
    copy_href = next(href for href in notes if note_id not in href)
    assert "Edited" in request(f"/webdav/{note_id}.md").text
    assert "Original" in request(copy_href).text
    original.unlink()
    assert request(f"/webdav/{note_id}.md").status_int == 404
    assert request(copy_href, "GET").status_int == 200
    assert request(copy_href, "DELETE").status_int == 204
    assert not copy.exists()


def test_legacy_note_copies_keep_path_identities(tmp_path):
    import hashlib
    import shutil

    original = tmp_path / "notes/owner/zrepo" / ("b" * 32 + ".md")
    original.parent.mkdir(parents=True)
    original.write_text("original")
    app = _make_turbogears_app(
        SimpleNamespace(
            backend=SimpleNamespace(analysis_cache=SimpleNamespace(root=tmp_path / "cache"))
        )
    )
    original_id = hashlib.md5(
        f"notes:owner/zrepo:{original.name}".encode(), usedforsecurity=False
    ).hexdigest()
    copy_id = hashlib.md5(
        f"notes:owner/arepo:{original.name}".encode(), usedforsecurity=False
    ).hexdigest()
    original_href = f"/webdav/{original_id}.md"
    copy_href = f"/webdav/{copy_id}.md"
    assert Request.blank(original_href).get_response(app).status_int == 200
    copy = tmp_path / "notes/owner/arepo" / original.name
    copy.parent.mkdir(parents=True)
    shutil.copyfile(original, copy)
    assert Request.blank(original_href).get_response(app).status_int == 200
    assert Request.blank(copy_href).get_response(app).status_int == 200
    original.unlink()
    assert Request.blank(original_href).get_response(app).status_int == 404
    assert Request.blank(copy_href, method="DELETE").get_response(app).status_int == 204
    assert not copy.exists()


def test_client_note_copy_to_another_category_can_be_edited_independently(tmp_path):
    import shutil

    notes = tmp_path / "notes/owner/repo"
    memory = tmp_path / "memory/owner/repo"
    notes.mkdir(parents=True)
    memory.mkdir(parents=True)
    app = _source_and_header_guarded_wsgi_app(
        _make_turbogears_app(
            SimpleNamespace(
                backend=SimpleNamespace(analysis_cache=SimpleNamespace(root=tmp_path / "cache"))
            )
        ),
        server_version="test",
    )

    def request(path, method="GET", body=None):
        return Request.blank(
            path, method=method, body=body, environ={"REMOTE_ADDR": "127.0.0.1"}
        ).get_response(app)

    listing = request("/webdav/", "PROPFIND")
    assert listing.status_int == 207
    folders = {
        request(node.text).text.splitlines()[0]: node.text.rsplit("/", 1)[1][:-3]
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md")
        and request(node.text).text.splitlines()[0] in ("notes", "memory")
    }
    note_id = "c" * 32
    body = f"Title\n\nOriginal body\n\nid: {note_id}\nparent_id: {folders['notes']}\ntype_: 1"
    assert request(f"/webdav/{note_id}.md", "PUT", body.encode()).status_int == 201
    original = next(notes.glob("*.md"))
    copy = memory / original.name
    shutil.copyfile(original, copy)

    listing = request("/webdav/", "PROPFIND")
    assert listing.status_int == 207
    projected = {
        node.text: request(node.text).text
        for node in ElementTree.fromstring(listing.body).iter("{DAV:}href")
        if node.text.endswith(".md") and "type_: 1" in request(node.text).text
    }
    assert len(projected) == 2
    original_href = f"/webdav/{note_id}.md"
    assert original_href in projected
    copy_href = next(href for href in projected if href != original_href)
    assert all("Original body" in content for content in projected.values())
    assert f"parent_id: {folders['notes']}" in projected[original_href]
    assert f"parent_id: {folders['memory']}" in projected[copy_href]
    updated = projected[copy_href].replace("Original body", "Edited copy")
    assert request(copy_href, "PUT", updated.encode()).status_int == 204
    assert "Original body" in original.read_text()
    assert "Edited copy" not in original.read_text()
    assert "Edited copy" in copy.read_text()
    assert "Original body" not in copy.read_text()
    original_response = request(original_href)
    copy_response = request(copy_href)
    assert original_response.status_int == copy_response.status_int == 200
    assert "Original body" in original_response.text
    assert "Edited copy" in copy_response.text
