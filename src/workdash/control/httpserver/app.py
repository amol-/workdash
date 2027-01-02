"""WSGI application and HTTP listeners for the Workdash control surface."""

from __future__ import annotations

import logging
import threading
from collections.abc import Collection
from importlib.metadata import version
from ipaddress import ip_address
from pathlib import Path
from socketserver import BaseServer
from wsgiref.simple_server import make_server

from tg import MinimalApplicationConfigurator, TGController, expose
from webob.exc import HTTPNotFound

from ..session import WorkdashSession
from .api import V0Controller
from .birdview_page import BirdviewPageController
from .items import ItemsController
from .middleware import (
    ErrorEnvelopeWrapper,
    RequestGuardWrapper,
    WebDAVRoute,
    require_client_version,
    validate_query,
)

# Every successful server start appends to this diagnostic log.
SERVER_LOG_PATH = Path.home() / ".config" / "workdash" / "workdash.log"
# These loggers explain background supervision, so the server records them at INFO.
_LOGGED_LOGGERS = (
    "workdash.autodispatch",
    "workdash.control",
    "workdash.autoclose",
    "workdash.github_client",
    "workdash.launcher",
    "workdash.repo_worktree",
    "workdash.review",
    "workdash.tmpdir",
)


def make_control_app(
    session: WorkdashSession,
    accepted_ips: Collection[str] = (),
    *,
    server_version: str | None = None,
):
    """Build the shared control and DAV application for the dashboard's listeners."""
    if server_version is None:
        server_version = version("workdash")
    config = MinimalApplicationConfigurator()
    config.update_blueprint(
        {
            "root_controller": RootController(session),
            "workdash.accepted_ips": accepted_ips,
            "workdash.server_version": server_version,
            # Artifact file names are route parameters and keep their extensions.
            "disable_request_extensions": True,
            # Responses are rendered before the body is sent.
            "registry_streaming": False,
            "renderers": ["kajiki"],
            "paths": {"templates": [str(Path(__file__).parent / "templates")]},
        }
    )
    config.register_application_wrapper(ErrorEnvelopeWrapper)
    config.register_application_wrapper(RequestGuardWrapper, after=ErrorEnvelopeWrapper)
    return config.make_wsgi_app()


class RootController(TGController):
    def __init__(self, workdash_session: WorkdashSession) -> None:
        self.api = ApiController(workdash_session)
        self.birdview = BirdviewPageController()
        self._webdav = WebDAVRoute(workdash_session)

    def __call__(self, environ, context):
        if self._webdav.matches(environ):
            return self._webdav(context.request)
        # Dispatch uses only the URL path; CLI actions decode their own JSON body.
        context.request.args_params = {}
        return super().__call__(environ, context)

    @expose()
    def _default(self, *path):
        require_client_version()
        validate_query()
        raise HTTPNotFound()


class ApiController(TGController):
    def __init__(self, workdash_session: WorkdashSession) -> None:
        self.v0 = V0Controller(workdash_session)
        self.items = ItemsController(workdash_session)


class WorkdashControlServer:
    """Background HTTP listeners for a server-backed Workdash session."""

    def __init__(self, session: WorkdashSession) -> None:
        self._session = session
        self._httpds: list[BaseServer] = []
        self._threads: list[threading.Thread] = []
        self._log_handler: logging.Handler | None = None
        self._log_levels: dict[str, int] = {}

    def start(self) -> None:
        """Bind every listener before serving the shared JSON API."""

        primary_host, port = self._session.primary_address
        listeners = self._session.listeners
        accepted_ips = {
            "127.0.0.1",
            primary_host,
            *(ip for _host, ips in listeners for ip in ips),
        }
        host = primary_host
        try:
            app = make_control_app(
                self._session, accepted_ips, server_version=self._session.version
            )
            for host in [
                primary_host,
                *(host for host, _ips in listeners if host != primary_host),
            ]:
                httpd = make_server(host, port, app)
                self._httpds.append(httpd)
                if ip_address(httpd.server_address[0]).is_unspecified:
                    raise OSError("Wildcard listener binds are not allowed")
        except OSError as error:
            self.stop()
            raise RuntimeError(
                f"Cannot bind Workdash server at {host}:{port}: {error}. "
                "Check for another Workdash server or change WORKDASH_HOST."
            ) from error
        log_path = SERVER_LOG_PATH
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
            self._log_handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
            for name in _LOGGED_LOGGERS:
                logged = logging.getLogger(name)
                self._log_levels[name] = logged.level
                logged.setLevel(logging.INFO)
                logged.addHandler(self._log_handler)
        except OSError as error:
            self.stop()
            raise RuntimeError(
                f"Cannot write the Workdash server log at {log_path}: {error}. "
                "Check that the directory is writable."
            ) from error
        for httpd in self._httpds:
            thread = threading.Thread(
                target=httpd.serve_forever,
                name="workdash-control-server",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        self._session.autoclose.start()
        if self._session.tmpdir_cleaner is not None:
            self._session.tmpdir_cleaner.start()

    def stop(self) -> None:
        self._session.autoclose.stop()
        if self._session.tmpdir_cleaner is not None:
            self._session.tmpdir_cleaner.stop()
        for httpd in self._httpds[: len(self._threads)]:
            httpd.shutdown()
        self._session.stop_autodispatch_sessions()
        if self._log_handler is not None:
            for name in _LOGGED_LOGGERS:
                logged = logging.getLogger(name)
                logged.removeHandler(self._log_handler)
                logged.setLevel(self._log_levels.get(name, logging.NOTSET))
            self._log_levels.clear()
            self._log_handler.close()
            self._log_handler = None
        for httpd in self._httpds:
            httpd.server_close()
        for thread in self._threads:
            thread.join()
        self._httpds.clear()
        self._threads.clear()
