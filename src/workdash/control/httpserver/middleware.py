"""Request policy wrappers and guards for the Workdash control HTTP surface."""

from __future__ import annotations

import json
import logging
from contextlib import suppress
from functools import partial
from ipaddress import ip_address, ip_network

from tg import config as tg_config
from tg import request
from tg.appwrappers.base import ApplicationWrapper
from webob import Response
from webob.exc import HTTPBadRequest, HTTPException, HTTPMethodNotAllowed

from ...log_diagnostics import safe_error
from ...models import WorkItemType
from ..session import WorkdashControlError, WorkdashSession

logger = logging.getLogger("workdash.control")


class WebDAVRoute:
    """Serve native DAV before controller dispatch and retain sync state across requests."""

    def __init__(self, workdash_session: WorkdashSession) -> None:
        self._session = workdash_session
        self._sync_state = {}

    @staticmethod
    def matches(environ):
        return environ.get("PATH_INFO", "").split("/")[1:2] == ["webdav"]

    def __call__(self, request):
        if request.headers.get("Origin"):
            require_client_version()

        from .webdav import serve_webdav

        return request.get_response(
            partial(
                serve_webdav,
                data_root=self._session.webdav_cache_root,
                dashboard_repositories=frozenset(
                    item.repo
                    for item in self._session.work_items
                    if not (
                        item.item_type == WorkItemType.ISSUE
                        and item.repo.lower() == self._session.config.todo_repository.lower()
                    )
                ),
                sync_state=self._sync_state,
            )
        )


class RequestGuardWrapper(ApplicationWrapper):
    """Enforce source and browser restrictions before dispatching control or DAV requests."""

    def __init__(self, handler, config):
        super().__init__(handler, config)
        self._allowed = {ip_network("127.0.0.1"), ip_network("::1")}
        for entry in config["workdash.accepted_ips"]:
            with suppress(ValueError):
                self._allowed.add(ip_network(entry, strict=False))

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

        request = context.request
        # Native DAV discovery uses OPTIONS without an Origin header.
        if request.method == "OPTIONS" and (
            request.headers.get("Origin") or not WebDAVRoute.matches(environ)
        ):
            return envelope_response(403, "forbidden", "Cross-origin preflights are denied.")
        return self.next_handler(controller, environ, context)


_STATUS_ERROR_CODES = {
    400: "bad_request",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    500: "server_error",
}


def envelope_response(status: int, code: str, message: str) -> Response:
    body = json.dumps({"ok": False, "error": {"code": code, "message": message}}).encode("utf-8")
    return Response(body, status=status, content_type="application/json")


class ErrorEnvelopeWrapper(ApplicationWrapper):
    """Render controller HTTP exceptions and action failures in the shared envelope."""

    def __call__(self, controller, environ, context):
        try:
            result = self.next_handler(controller, environ, context)
        except WorkdashControlError as error:
            if error.status >= 500:
                logger.error("Control request failed (%s): %s", error.code, safe_error(error))
            return envelope_response(error.status, error.code, str(error))
        except HTTPException as error:
            result = error
        except RuntimeError as error:
            logger.error("Control request failed: %s", safe_error(error))
            return envelope_response(500, "server_error", str(error))
        except Exception as error:
            logger.error("Unexpected control request failure: %s", safe_error(error))
            raise
        if isinstance(result, HTTPException):
            return envelope_response(
                result.code,
                _STATUS_ERROR_CODES.get(result.code, "error"),
                result.detail or result.explanation,
            )
        return result


def require_client_version():
    expected = tg_config["workdash.server_version"]
    client_version = request.headers.get("X-Workdash")
    if client_version != expected:
        raise WorkdashControlError(
            "version_mismatch", _version_mismatch_message(client_version, expected), status=403
        )


def require_get_method(*, browser_read=False):
    # Dispatch may skip empty path segments. Exempt only canonical browser reads.
    if not browser_read or request.method != "GET" or "//" in request.path_info.rstrip("/"):
        require_client_version()
    validate_query()
    if request.method != "GET":
        raise HTTPMethodNotAllowed(detail="Only GET is supported.")


def validate_query():
    try:
        _ = request.GET
    except UnicodeDecodeError:
        raise HTTPBadRequest(detail="Invalid request parameters") from None


def _version_mismatch_message(client_version: str | None, server_version: str) -> str:
    return (
        f"Workdash client version {client_version!r} does not match dashboard version "
        f"{server_version!r}; restart the dashboard."
    )
