"""Read-only birdview web page backed by the existing birdview JSON API."""

from __future__ import annotations

from tg import TGController, expose
from tg import config as tg_config
from webob.exc import HTTPNotFound

from .middleware import require_get_method


class BirdviewPageController(TGController):
    """Serve the birdview page; the browser loads the snapshot from the JSON API."""

    @expose(template="birdview.xhtml", content_type="text/html")
    def _default(self, *path):
        if path:
            require_get_method()
            raise HTTPNotFound(detail="Unknown endpoint.")
        require_get_method(browser_read=True)
        # The page calls the version-checked JSON API, so it carries the server version.
        return {"server_version": tg_config["workdash.server_version"]}
