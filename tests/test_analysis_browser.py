import base64
import gzip
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from unittest.mock import MagicMock
from urllib.request import Request, urlopen

import pytest

from workdash import launcher
from workdash.control.httpserver import app as control_app


@pytest.mark.browser
def test_analysis_images_and_control_security_in_browser(tmp_path, monkeypatch):
    browser = (
        os.environ.get("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
    )
    node = shutil.which("node")
    if not browser or not node:
        pytest.fail("Chromium and Node.js with built-in WebSocket are required")
    if subprocess.run(
        [node, "-e", "process.exit(typeof WebSocket === 'function' ? 0 : 1)"], check=False
    ).returncode:
        pytest.fail("Node.js with built-in WebSocket is required")

    image_requests = []

    class Images(BaseHTTPRequestHandler):
        def do_GET(self):
            image_requests.append(self.path)
            image = b'<svg xmlns="http://www.w3.org/2000/svg" width="7" height="7"></svg>'
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.end_headers()
            self.wfile.write(image)

        def log_message(self, *args):
            pass

    images = ThreadingHTTPServer(("127.0.0.1", 0), Images)
    thread = threading.Thread(target=images.serve_forever, daemon=True)
    thread.start()
    session = MagicMock(version=version("workdash"))
    session.show_config.return_value = {"ok": True}
    monkeypatch.setattr(control_app, "server_address", lambda: ("127.0.0.1", 0))
    requests = []
    make_app = control_app.make_control_app

    def observe(*args, **kwargs):
        app = make_app(*args, **kwargs)

        def observed(environ, start_response):
            def record(status, headers, *args):
                requests.append((environ["REQUEST_METHOD"], environ["PATH_INFO"], status))
                return start_response(status, headers, *args)

            return app(environ, record)

        return observed

    monkeypatch.setattr(control_app, "make_control_app", observe)
    worktree = tmp_path / "checkout"
    artifacts = worktree / ".workdash"
    artifacts.mkdir(parents=True)
    (artifacts / "image.png").write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+nmZkAAAAASUVORK5CYII="
        )
    )
    (artifacts / "image.svgz").write_bytes(
        gzip.compress(b'<svg xmlns="http://www.w3.org/2000/svg" width="7" height="7"></svg>')
    )

    def pin_worktree(item, stack):
        fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        return worktree, fd

    session.pin_item_worktree.side_effect = pin_worktree
    server = control_app.WorkdashControlServer(session)
    try:
        server.start()
        base = f"http://127.0.0.1:{server._httpds[0].server_port}"
        action = f"{base}/api/v0/show-config"
        payload = (
            "window.pwned = true; "
            f"fetch('{action}', {{method: 'POST', headers: {{'X-Workdash': '{version('workdash')}'}}}}); "
            "document.forms[0].submit()"
        )
        (artifacts / "active.html").write_text(
            f'<form method="post" action="{action}"></form><script>{payload}</script>'
        )
        (artifacts / "active.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg">'
            f'<foreignObject><form xmlns="http://www.w3.org/1999/xhtml" method="post" '
            f'action="{action}"/></foreignObject><script>{payload}</script></svg>'
        )
        artifact = f"{base}/api/items/owner/repo%23ISSUE-1/files/.workdash"
        markdown = (
            f"![image](http://127.0.0.1:{images.server_port}/image.svg)\n\n"
            f"![png]({artifact}/image.png)\n\n![svgz]({artifact}/image.svgz)\n\n"
            f"![attack]({action})"
        )
        session.load_cached_analysis.return_value = markdown
        local = tmp_path / "analysis.html"
        local.write_text(launcher.render_analysis_html(markdown))
        for index, url in enumerate(
            (local.as_uri(), f"{base}/api/items/owner/repo%23ISSUE-1/analysis/html")
        ):
            result = subprocess.run(
                [
                    node,
                    str(Path(__file__).with_name("browser_analysis.mjs")),
                    browser,
                    str(tmp_path / f"profile-{index}"),
                    url,
                    action,
                    f"http://127.0.0.1:{images.server_port}/attacker",
                    version("workdash"),
                    f"{artifact}/active.html",
                    f"{artifact}/active.svg",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            assert json.loads(result.stdout) == {
                "images": [7, 1, 7, 0],
                "attack": "blocked",
                "active": [False, False],
            }
        assert image_requests.count("/image.svg") == 2
        assert [entry for entry in requests if entry[1] == "/api/v0/show-config"] == [
            ("GET", "/api/v0/show-config", "403 Forbidden"),
            ("OPTIONS", "/api/v0/show-config", "403 Forbidden"),
        ] * 2
        session.show_config.assert_not_called()
        request = Request(
            action,
            data=b"{}",
            headers={"X-Workdash": version("workdash"), "Content-Type": "application/json"},
        )
        with urlopen(request) as response:
            assert response.status == 200
        session.show_config.assert_called_once()
    finally:
        server.stop()
        images.shutdown()
        images.server_close()
        thread.join()
