"""The birdview web page serves a browser client of the existing birdview JSON API."""

import json
from dataclasses import replace
from html.parser import HTMLParser
from importlib.metadata import version
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from webob import Request

from bdd.steps.common import make_valid_config
from workdash.control.httpserver.app import make_control_app
from workdash.control.session import WorkdashSession

VERSION = version("workdash")


def make_app(tmp_path):
    session = WorkdashSession(
        config=replace(make_valid_config(), workdir=str(tmp_path)),
        backend=SimpleNamespace(github_client=MagicMock()),
        work_items=[],
        suggestion_markers={},
        zellij_session="test",
        primary_address=("127.0.0.1", 18765),
    )
    return make_control_app(session)


def call(app, path, *, method="GET", headers=None, payload=None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request.blank(path, method=method, body=body)
    request.environ["REMOTE_ADDR"] = "127.0.0.1"
    for name, value in (headers or {}).items():
        request.headers[name] = value
    return request.get_response(app)


def api_call(app, payload):
    return call(
        app,
        "/api/v0/birdview",
        method="POST",
        headers={"X-Workdash": VERSION, "Content-Type": "application/json"},
        payload=payload,
    )


def test_page_served_to_a_browser_without_a_client_version(tmp_path):
    app = make_app(tmp_path)
    response = call(app, "/birdview")
    assert response.status_int == 200
    assert response.content_type == "text/html"
    assert 'fetch("/api/v0/birdview"' in response.text
    assert 'body: JSON.stringify({ top: 10, format: "json" })' in response.text
    assert f'const version = "{VERSION}";' in response.text
    assert "__WORKDASH_SERVER_VERSION__" not in response.text


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_page_rejects_non_get_methods(tmp_path, method):
    app = make_app(tmp_path)
    response = call(app, "/birdview", method=method, headers={"X-Workdash": VERSION})
    assert response.status_int == 405
    assert response.json == {
        "ok": False,
        "error": {"code": "method_not_allowed", "message": "Only GET is supported."},
    }


def test_page_unknown_remainder_keeps_the_strict_version_check(tmp_path):
    app = make_app(tmp_path)
    response = call(app, "/birdview/extra")
    assert response.status_int == 403
    assert response.json["error"]["code"] == "version_mismatch"
    response = call(app, "/birdview/extra", headers={"X-Workdash": VERSION})
    assert response.status_int == 404
    assert response.json == {
        "ok": False,
        "error": {"code": "not_found", "message": "Unknown endpoint."},
    }


def test_page_head_carries_a_restrictive_csp_before_any_content(tmp_path):
    app = make_app(tmp_path)
    response = call(app, "/birdview")

    class Tags(HTMLParser):
        def __init__(self):
            super().__init__()
            self.events = []

        def handle_starttag(self, tag, attrs):
            self.events.append((tag, dict(attrs)))

        def handle_endtag(self, tag):
            self.events.append((f"/{tag}", {}))

    parser = Tags()
    parser.feed(response.text)
    events = parser.events
    head = next(i for i, (tag, _) in enumerate(events) if tag == "head")
    end_head = next(i for i, (tag, _) in enumerate(events) if tag == "/head")
    csp = next(
        i
        for i, (tag, attrs) in enumerate(events)
        if tag == "meta" and attrs.get("http-equiv", "").lower() == "content-security-policy"
    )
    assert head < csp < end_head
    assert all(tag not in {"style", "link", "script", "img"} for tag, _ in events[:csp])
    assert any(tag == "script" for tag, _ in events)
    viewport = next(
        attrs for tag, attrs in events if tag == "meta" and attrs.get("name") == "viewport"
    )
    assert "width=device-width" in viewport["content"]
    directives = {}
    for directive in events[csp][1]["content"].split(";"):
        words = directive.split()
        if words:
            directives.setdefault(words[0].lower(), words[1:])
    assert directives["default-src"] == ["'none'"]
    assert directives["script-src"] == ["'unsafe-inline'"]
    assert directives["style-src"] == ["'unsafe-inline'"]
    assert directives["connect-src"] == ["'self'"]
    assert directives["base-uri"] == ["'none'"]
    assert directives["form-action"] == ["'none'"]


@pytest.mark.parametrize(
    "payload",
    [{"top": 0, "format": "json"}, {"top": 10, "format": "html"}],
)
def test_page_api_errors_return_the_error_envelope(tmp_path, payload):
    app = make_app(tmp_path)
    response = api_call(app, payload)
    assert response.status_int == 400
    body = response.json
    assert body["ok"] is False
    assert body["error"]["code"] == "bad_request"
    assert body["error"]["message"]
