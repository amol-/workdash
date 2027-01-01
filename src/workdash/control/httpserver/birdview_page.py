"""Read-only birdview web page backed by the existing birdview JSON API."""

from __future__ import annotations

from tg import TGController, expose
from tg import config as tg_config
from webob.exc import HTTPNotFound

from .middleware import require_get_method

_VERSION_PLACEHOLDER = "__WORKDASH_SERVER_VERSION__"


class BirdviewPageController(TGController):
    """Serve the birdview page; the browser loads the snapshot from the JSON API."""

    @expose(content_type="text/html")
    def _default(self, *path):
        if path:
            require_get_method()
            raise HTTPNotFound(detail="Unknown endpoint.")
        require_get_method(browser_read=True)
        # The page calls the version-checked JSON API, so it carries the server version.
        page = _PAGE.replace(_VERSION_PLACEHOLDER, tg_config["workdash.server_version"])
        return page.encode("utf-8")


_PAGE = """\
<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'">
<title>Workdash birdview</title>
<style>
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
       max-width: 52em; margin: 2em auto; padding: 0 1em; line-height: 1.6; color: #1f2328; }
h1 { font-size: 1.4em; }
h2 { font-size: 1.1em; margin-bottom: 0.4em; }
ul { padding-left: 1.4em; }
li { margin: 0.3em 0; overflow-wrap: anywhere; }
a { color: #0550ae; }
#error { color: #cf222e; }
@media (max-width: 1023px) {
  body { margin: 1em auto; padding: 0 0.75em; }
}
</style></head>
<body>
<h1>Workdash birdview</h1>
<p id="status">Loading…</p>
<p id="error" role="alert" hidden></p>
<h2>Autodispatch</h2>
<ul id="autodispatch"></ul>
<p id="autodispatch-omitted" hidden></p>
<h2>Recent items</h2>
<ul id="recent-items"></ul>
<p id="recent-omitted" hidden></p>
<script>
"use strict";
const version = "__WORKDASH_SERVER_VERSION__";
const statusLine = document.getElementById("status");
const errorLine = document.getElementById("error");

function showError(message) {
  statusLine.hidden = true;
  errorLine.textContent = "Could not load the birdview: " + message;
  errorLine.hidden = false;
}

function filled(value) {
  return value !== null && value !== undefined && value !== "";
}

function line(parts) {
  return parts.filter(filled).join(" · ");
}

function renderAutodispatch(entry) {
  const item = document.createElement("li");
  item.textContent = line([
    entry.scope,
    entry.title,
    entry.status,
    entry.stage !== entry.status ? entry.stage : null,
    filled(entry.iteration) ? "iteration " + entry.iteration : null,
    entry.sub_issue_total ? entry.sub_issue_total + " sub-issues" : null,
    filled(entry.current_item) ? "current " + entry.current_item : null,
    filled(entry.queued_behind) ? "behind " + entry.queued_behind : null,
    entry.agent,
    filled(entry.pane_id) ? "pane " + entry.pane_id : null,
  ]);
  return item;
}

function renderRecent(entry) {
  const item = document.createElement("li");
  const link = document.createElement("a");
  if (filled(entry.url)) link.href = entry.url;
  link.textContent = entry.id;
  item.appendChild(link);
  const details = line([entry.title, entry.display_type, entry.suggested ? "suggested" : null]);
  if (details) item.appendChild(document.createTextNode(" — " + details));
  return item;
}

function renderSection(listId, noteId, section, render) {
  const list = document.getElementById(listId);
  for (const entry of section.items) list.appendChild(render(entry));
  const note = document.getElementById(noteId);
  if (section.omitted) {
    note.textContent = "… and " + section.omitted + " more";
  } else if (!section.items.length) {
    note.textContent = "None";
  } else {
    return;
  }
  note.hidden = false;
}

fetch("/api/v0/birdview", {
  method: "POST",
  headers: { "X-Workdash": version, "Content-Type": "application/json" },
  body: JSON.stringify({ top: 10, format: "json" }),
})
  .then((response) => {
    if (!response.ok) throw new Error("the server answered HTTP " + response.status);
    return response.json();
  })
  .then((payload) => {
    if (!payload.ok) {
      throw new Error(payload.error ? payload.error.message : "the server returned an error");
    }
    statusLine.hidden = true;
    renderSection("autodispatch", "autodispatch-omitted", payload.result.autodispatch, renderAutodispatch);
    renderSection("recent-items", "recent-omitted", payload.result.recent_items, renderRecent);
  })
  .catch((error) => showError(error.message));
</script>
</body></html>
"""
