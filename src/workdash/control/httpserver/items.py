"""Item routing controllers for the Workdash control HTTP surface."""

from __future__ import annotations

import urllib.request

from tg import TGController, expose
from webob.exc import HTTPNotFound

from ..session import WorkdashSession
from .middleware import require_get_method
from .static import AnalysisController, ArtifactController


class ItemsController(TGController):
    def __init__(self, workdash_session: WorkdashSession) -> None:
        self._session = workdash_session

    @expose()
    def _lookup(self, *args):
        # _lookup receives the still URL-encoded segments, while the dispatcher
        # decodes the remainder once more before calling the action. Forward the
        # remainder unchanged so artifact names are decoded exactly once, and
        # decode only the item id here.
        if len(args) >= 2:
            item_id = "/".join(urllib.request.url2pathname(arg) for arg in args[:2])
            return (
                ItemController(self._session, item_id),
                tuple(args[2:]),
            )
        require_get_method()
        raise HTTPNotFound(detail="Unknown endpoint.")


class ItemController(TGController):
    def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
        self.analysis = AnalysisController(workdash_session, item_id)
        self.files = ArtifactController(workdash_session, item_id)

    @expose()
    def _default(self, *path):
        require_get_method()
        raise HTTPNotFound(detail="Unknown endpoint.")
