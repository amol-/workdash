"""Server-only HTTP routes and request policy for Workdash."""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import stat
import urllib.parse
import urllib.request
from collections.abc import Collection
from contextlib import ExitStack, suppress
from functools import partial
from http import HTTPStatus
from importlib.metadata import version
from ipaddress import ip_address, ip_network
from pathlib import Path

from tg import MinimalApplicationConfigurator, TGController, expose, request, response
from tg import config as tg_config
from tg.appwrappers.base import ApplicationWrapper
from tg.decorators import before_call
from webob import Response
from webob.exc import HTTPException, status_map

from . import launcher
from .birdview import DEFAULT_TOP, FORMATS
from .control import WorkdashControlError, WorkdashSession
from .log_diagnostics import safe_error
from .webdav import serve_webdav

logger = logging.getLogger("workdash.control")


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
            "workdash.webdav_cache_root": session.webdav_cache_root,
            # Artifact file names are route parameters and keep their extensions.
            "disable_request_extensions": True,
            # Responses are rendered before the body is sent.
            "registry_streaming": False,
        }
    )
    config.register_application_wrapper(ErrorEnvelopeWrapper)
    config.register_application_wrapper(RequestGuardWrapper, after=ErrorEnvelopeWrapper)
    return config.make_wsgi_app()


class RequestGuardWrapper(ApplicationWrapper):
    """Enforce source and browser restrictions before dispatching control or DAV requests."""

    def __init__(self, handler, config):
        super().__init__(handler, config)
        self._allowed = {ip_network("127.0.0.1"), ip_network("::1")}
        for entry in config["workdash.accepted_ips"]:
            with suppress(ValueError):
                self._allowed.add(ip_network(entry, strict=False))
        self._version = config["workdash.server_version"]
        self._webdav = partial(
            serve_webdav, cache_root=config["workdash.webdav_cache_root"], sync_state={}
        )

    def __call__(self, controller, environ, context):
        try:
            remote = ip_address(environ.get("REMOTE_ADDR", ""))
            accepted = any(remote in net for net in self._allowed)
        except ValueError:
            accepted = False
        if not accepted:
            return envelope_response(
                403, "forbidden", "Workdash server does not accept this source IP."
            )

        webdav = environ.get("PATH_INFO", "").split("/")[1:2] == ["webdav"]
        request = context.request
        # Native DAV clients have no Origin and need neither the version header nor preflight denial.
        if not webdav or request.headers.get("Origin"):
            if request.method == "OPTIONS":
                return envelope_response(403, "forbidden", "Cross-origin preflights are denied.")
            if webdav:
                client_version = request.headers.get("X-Workdash")
                if client_version != self._version:
                    return envelope_response(
                        403,
                        "version_mismatch",
                        _version_mismatch_message(client_version, self._version),
                    )
        if webdav:
            return request.get_response(self._webdav)
        return self.next_handler(controller, environ, context)


_STATUS_ERROR_CODES = {
    400: "bad_request",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    500: "server_error",
}


def abort(status: int, code: str, message: str) -> HTTPException:
    """HTTP error that the registered error handler renders as the JSON envelope."""
    error = status_map[status](detail=message)
    error.error_code = code
    error.error_message = message
    return error


def envelope_response(status: int, code: str, message: str) -> Response:
    body = json.dumps(_error_envelope(code, message)).encode("utf-8")
    return Response(body, status=status, content_type="application/json")


def error_parts(error: HTTPException) -> tuple[int, str, str]:
    code = getattr(error, "error_code", _STATUS_ERROR_CODES.get(error.code, "error"))
    message = getattr(error, "error_message", error.detail or error.explanation)
    return error.code, code, message


class ErrorEnvelopeWrapper(ApplicationWrapper):
    """The single registered error handler for the HTTP surface.

    HTTP exceptions raised by controllers and control errors escaping them
    are rendered as the shared JSON error envelope.
    """

    def __call__(self, controller, environ, context):
        try:
            result = self.next_handler(controller, environ, context)
        except WorkdashControlError as error:
            return envelope_response(error.status, error.code, str(error))
        except HTTPException as error:
            return self._error_response(error)
        if isinstance(result, HTTPException):
            return self._error_response(result)
        return result

    def _error_response(self, error: HTTPException) -> Response:
        # Dispatcher-raised errors (unknown routes) never reach a
        # controller's before_call hooks, so the X-Workdash version check
        # runs here too when dispatch resolved no action.
        state = getattr(request, "dispatch_state", None)
        if getattr(state, "action", None) is None:
            try:
                require_client_version((), {})
            except HTTPException as version_error:
                return envelope_response(*error_parts(version_error))
        return envelope_response(*error_parts(error))


def require_client_version(remainder, params):
    """Enforce the X-Workdash header on routed requests.

    Routes that browsers fetch with a plain GET are marked @browser_read,
    so the exemption is declared where the route is declared.
    """
    expected = tg_config["workdash.server_version"]
    state = getattr(request, "dispatch_state", None)
    action = getattr(state, "action", None)
    # The dispatcher drops empty segments when resolving the action, so a
    # non-canonical path like //analysis still resolves to a browser-read
    # action; only canonical paths get the exemption.
    canonical = "" not in request.path_info.rstrip("/").split("/")[1:]
    if request.method == "GET" and canonical and getattr(action, "_browser_read", False):
        return
    client_version = request.headers.get("X-Workdash")
    if client_version != expected:
        raise abort(403, "version_mismatch", _version_mismatch_message(client_version, expected))


def browser_read(func):
    """Mark a route as readable by browsers without the X-Workdash header."""
    func._browser_read = True
    return func


def require_get_method():
    """Everything under /api/items is read-only; other methods get the 405 envelope."""
    if request.method != "GET":
        raise abort(405, "method_not_allowed", "Only GET is supported.")


def json_action(func):
    """Expose a POST JSON endpoint: method check, JSON decode, ok/error envelope."""

    @expose("json")
    @before_call(require_client_version)
    def action(self, *args, **kwargs):
        if args:
            raise abort(404, "not_found", "Unknown Workdash API endpoint.")
        return _handle_json_request(request, response, lambda payload: func(self, payload))

    return action


class PaneController(TGController):
    def __init__(self, workdash_session: WorkdashSession) -> None:
        self._session = workdash_session

    @json_action
    def content(self, payload):
        return self._session.pane_content(
            pane_id=_required_text(payload, "pane_id"),
            full=bool(payload.get("full", False)),
        )

    @json_action
    def send(self, payload):
        return self._session.pane_send(
            pane_id=_required_text(payload, "pane_id"),
            data=_required_text(payload, "data"),
            raw=bool(payload.get("raw", False)),
        )

    @json_action
    def close(self, payload):
        return self._session.pane_close(pane_id=_required_text(payload, "pane_id"))


class V0Controller(TGController):
    def __init__(self, workdash_session: WorkdashSession) -> None:
        self._session = workdash_session
        self.pane = PaneController(workdash_session)

    @json_action
    def list(self, payload):
        return self._session.list_items(refresh=bool(payload.get("refresh", False)))

    @json_action
    def info(self, payload):
        return self._session.info(panes=payload.get("panes", "work"))

    @json_action
    def birdview(self, payload):
        top = payload.get("top", DEFAULT_TOP)
        output_format = payload.get("format", "telegram")
        if type(top) is not int or top < 1:
            raise WorkdashControlError("bad_request", "top must be a positive integer.", status=400)
        if output_format not in FORMATS:
            raise WorkdashControlError("bad_request", "Invalid birdview format.", status=400)
        return self._session.birdview(top=top, format=output_format)

    @json_action
    def analyze(self, payload):
        return self._analyze(payload)

    def _analyze(self, payload):
        host = request.host
        match = re.fullmatch(r"([A-Za-z0-9._-]+)(?::([0-9]{1,5}))?", host)
        if (
            not match
            or len(match.group(1)) > 253
            or any(
                not re.fullmatch(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?", label)
                for label in match.group(1).removesuffix(".").split(".")
            )
            or (match.group(2) and not 1 <= int(match.group(2)) <= 65535)
        ):
            raise WorkdashControlError("bad_request", "Invalid request host.", status=400)
        result = self._session.analyze(
            target=_required_text(payload, "target"),
            agent=_optional_text(payload, "agent"),
            **({"group": _required_text(payload, "group")} if "group" in payload else {}),
        )
        path = urllib.parse.urlsplit(result["url"]).path
        result["url"] = f"http://{host}{path}"
        result["markdown_url"] = result["url"]
        result["html_url"] = result["url"] + "/html"
        return result

    @json_action
    def review(self, payload):
        return self._session.review(
            target=_required_text(payload, "target"),
            agent=_optional_text(payload, "agent"),
            background=True,
            **({"group": _required_text(payload, "group")} if "group" in payload else {}),
        )

    @json_action
    def code(self, payload):
        return self._session.code(
            target=_required_text(payload, "target"),
            agent=_optional_text(payload, "agent"),
            autostart=_optional_bool(payload, "autostart"),
            **({"group": _required_text(payload, "group")} if "group" in payload else {}),
            autoclose=_optional_bool(payload, "autoclose"),
        )

    @json_action
    def edit(self, payload):
        return self._session.edit(
            target=_required_text(payload, "target"),
            editor=_optional_text(payload, "editor"),
        )

    @json_action
    def terminal(self, payload):
        return self._session.terminal(target=_required_text(payload, "target"))

    @json_action
    def ready(self, payload):
        return self._session.ready(scope=_required_text(payload, "scope"))

    @json_action
    def dispatch(self, payload):
        return {
            key: value
            for key, value in self._session.dispatch_once(
                scope=_required_text(payload, "scope"),
                agent=_optional_text(payload, "agent"),
                **({"group": _required_text(payload, "group")} if "group" in payload else {}),
            ).items()
            if key != "blocked_issue"
        }

    @json_action
    def autodispatch(self, payload):
        return self._session.start_autodispatch(
            scope=_required_text(payload, "scope"),
            **({"group": _required_text(payload, "group")} if "group" in payload else {}),
            agent=_optional_text(payload, "agent"),
            automerge=_optional_bool(payload, "automerge"),
        )

    @json_action
    def autodispatch_status(self, payload):
        return self._session.autodispatch_status(_required_text(payload, "id"))

    @json_action
    def autodispatch_stop(self, payload):
        return self._session.stop_autodispatch(_required_text(payload, "id"))

    @json_action
    def todo(self, payload):
        return self._session.todo(
            text=_required_text(payload, "text"),
            target=_optional_text(payload, "target"),
            body=_optional_text(payload, "body"),
        )

    @json_action
    def todo_close(self, payload):
        return self._session.close_todo(item=_required_text(payload, "item"))

    @json_action
    def create(self, payload):
        return self._session.create_issue(
            parent=_required_text(payload, "parent"),
            repo=_required_text(payload, "repo"),
            title=_required_text(payload, "title"),
            body=_required_text(payload, "body"),
        )

    @json_action
    def block(self, payload):
        return self._session.block_issue(
            issue=_required_text(payload, "issue"),
            blocked_by=_required_text(payload, "blocked_by"),
        )

    @json_action
    def show_config(self, payload):
        return self._session.show_config()

    @expose("json")
    @before_call(require_client_version)
    def _default(self, *path):
        raise abort(404, "not_found", "Unknown Workdash API endpoint.")


class AnalysisController(TGController):
    """Serves the cached analysis of one item as markdown or rendered HTML."""

    def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
        self._session = workdash_session
        self._item_id = item_id

    @expose(content_type="text/markdown")
    @browser_read
    @before_call(require_client_version)
    def index(self):
        return self._serve(html=False)

    @expose(content_type="text/html")
    @browser_read
    @before_call(require_client_version)
    def html(self):
        return self._serve(html=True)

    @expose()
    @before_call(require_client_version)
    def _default(self, *path):
        require_get_method()
        raise abort(404, "not_found", "Unknown endpoint.")

    def _serve(self, *, html: bool) -> bytes:
        try:
            require_get_method()
            analysis = self._session.load_cached_analysis(self._item_id)
            if analysis is None:
                raise abort(404, "not_found", "No cached analysis for this item.")
            return (launcher.render_analysis_html(analysis) if html else analysis).encode("utf-8")
        except WorkdashControlError:
            raise
        except (OSError, ValueError, RuntimeError):
            raise abort(404, "not_found", "Artifact not found.") from None


class ArtifactController(TGController):
    """Serve per-item artifacts; static hosting would reopen paths instead of using pinned descriptors."""

    def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
        self._session = workdash_session
        self._item_id = item_id

    @expose()
    @browser_read
    @before_call(require_client_version)
    def _default(self, *path):
        try:
            require_get_method()
            item = self._session.require_item(self._item_id)
            parts = tuple(path)
            listing = not parts
            # The dispatcher strips trailing empty segments, so a trailing
            # slash on an artifact path is detected on the raw path instead.
            if request.path_info.endswith("/") and not request.path_info.endswith("/files/"):
                raise abort(404, "not_found", "Artifact not found.")
            if not listing and (
                parts[0] != ".workdash" or any(p in (".", "..", "") for p in parts)
            ):
                raise abort(404, "not_found", "Artifact not found.")
            with ExitStack() as stack:
                selected = self._session.pin_item_worktree(item, stack)
                if selected is None:
                    raise abort(404, "not_found", "Worktree not found.")
                worktree, fd = selected
                worktree = worktree.resolve(strict=True)
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                fd = os.open(".workdash", flags, dir_fd=fd)
                stack.callback(os.close, fd)
                root = worktree / ".workdash"
                if listing:
                    entries = []
                    for name in os.listdir(fd):
                        try:
                            with ExitStack() as entry_stack:
                                directories = [fd]
                                pending = [name]
                                links = 0
                                while pending:
                                    part = pending.pop(0)
                                    if part in ("", "."):
                                        continue
                                    if part == "..":
                                        if len(directories) == 1:
                                            raise ValueError("Symlink escapes artifact root")
                                        directories.pop()
                                        continue
                                    info = os.stat(
                                        part, dir_fd=directories[-1], follow_symlinks=False
                                    )
                                    if stat.S_ISLNK(info.st_mode):
                                        links += 1
                                        if links > 40:
                                            raise ValueError("Too many symlinks")
                                        target = os.readlink(part, dir_fd=directories[-1])
                                        if os.path.isabs(target):
                                            target = str(Path(target).relative_to(root))
                                            directories = directories[:1]
                                        pending = target.split("/") + pending
                                    elif pending:
                                        child = os.open(part, flags, dir_fd=directories[-1])
                                        entry_stack.callback(os.close, child)
                                        directories.append(child)
                        except (OSError, ValueError):
                            continue
                        entries.append(name)
                    entries.sort()
                    response.content_type = "application/json"
                    return json.dumps({"ok": True, "result": {"entries": entries}}).encode()
                if len(parts) < 2:
                    raise abort(404, "not_found", "Artifact not found.")
                # Resolve aliases first, then reopen only beneath the pinned root without links.
                resolved = (root.joinpath(*parts[1:])).resolve(strict=True).relative_to(root)
                if not resolved.parts:
                    raise abort(404, "not_found", "Artifact not found.")
                for part in resolved.parts[:-1]:
                    fd = os.open(part, flags, dir_fd=fd)
                    stack.callback(os.close, fd)
                fd = os.open(
                    resolved.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                )
                with os.fdopen(fd, "rb") as artifact:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise abort(404, "not_found", "Artifact not found.")
                    content = artifact.read()
                content_type, encoding = mimetypes.guess_type(parts[-1])
                if encoding == "gzip" and content_type == "image/svg+xml":
                    response.headers["Content-Encoding"] = encoding
                elif encoding == "bzip2":
                    content_type = "application/x-bzip2"
                elif encoding:
                    content_type = mimetypes.types_map.get(Path(parts[-1]).suffix.lower())
                response.content_type = content_type or "application/octet-stream"
                response.headers["Content-Security-Policy"] = (
                    "sandbox; default-src 'none'; img-src http: https: data:; "
                    "style-src 'unsafe-inline'"
                )
                response.headers["X-Content-Type-Options"] = "nosniff"
                return content
        except WorkdashControlError:
            raise
        except (OSError, ValueError, RuntimeError):
            raise abort(404, "not_found", "Artifact not found.") from None


class ItemController(TGController):
    def __init__(self, workdash_session: WorkdashSession, item_id: str) -> None:
        self.analysis = AnalysisController(workdash_session, item_id)
        self.files = ArtifactController(workdash_session, item_id)

    @expose()
    @before_call(require_client_version)
    def _default(self, *path):
        require_get_method()
        raise abort(404, "not_found", "Unknown endpoint.")


class UnknownEndpointController(TGController):
    @expose()
    @before_call(require_client_version)
    def _default(self, *path):
        require_get_method()
        raise abort(404, "not_found", "Unknown endpoint.")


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
        return UnknownEndpointController(), args


class ApiController(TGController):
    def __init__(self, workdash_session: WorkdashSession) -> None:
        self.v0 = V0Controller(workdash_session)
        self.items = ItemsController(workdash_session)


class RootController(TGController):
    def __init__(self, workdash_session: WorkdashSession) -> None:
        self.api = ApiController(workdash_session)


def _handle_json_request(request, response, action) -> dict[str, object]:
    if request.method != "POST":
        response.status_int = HTTPStatus.METHOD_NOT_ALLOWED
        return _error_envelope(
            "method_not_allowed", "Workdash API endpoints accept POST JSON only."
        )
    try:
        body = request.body or b"{}"
        if isinstance(body, str):
            body = body.encode("utf-8")
        payload = json.loads(body.decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise WorkdashControlError(
                "invalid_json",
                "Request JSON body must be an object.",
                status=HTTPStatus.BAD_REQUEST,
            )
        return {"ok": True, "result": action(payload)}
    except WorkdashControlError as error:
        if error.status >= 500:
            logger.error("Control request failed (%s): %s", error.code, safe_error(error))
        response.status_int = error.status
        return _error_envelope(error.code, str(error))
    except RuntimeError as error:
        logger.error("Control request failed: %s", safe_error(error))
        response.status_int = HTTPStatus.INTERNAL_SERVER_ERROR
        return _error_envelope("server_error", str(error))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        logger.warning("Invalid request JSON: %s", safe_error(error))
        response.status_int = HTTPStatus.BAD_REQUEST
        return _error_envelope("invalid_json", f"Request body is not valid JSON: {error}")
    except Exception as error:
        logger.error("Unexpected control request failure: %s", safe_error(error))
        raise


def _version_mismatch_message(client_version: str | None, server_version: str) -> str:
    return (
        f"Workdash client version {client_version!r} does not match dashboard version "
        f"{server_version!r}; restart the dashboard."
    )


def _error_envelope(code: str, message: str) -> dict[str, object]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _required_text(payload: dict[str, object], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value:
        raise WorkdashControlError(
            "bad_request",
            f"Missing required string field {field!r}.",
            status=HTTPStatus.BAD_REQUEST,
        )
    return value


def _optional_text(payload: dict[str, object], field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise WorkdashControlError(
            "bad_request",
            f"Optional field {field!r} must be a non-empty string.",
            status=HTTPStatus.BAD_REQUEST,
        )
    return value


def _optional_bool(payload: dict[str, object], field: str) -> bool:
    value = payload.get(field)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise WorkdashControlError(
            "bad_request",
            f"Optional field {field!r} must be a boolean.",
            status=HTTPStatus.BAD_REQUEST,
        )
    return value
