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
