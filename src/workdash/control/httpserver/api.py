"""JSON API controllers for the Workdash control HTTP surface."""

from __future__ import annotations

import json
import logging
import re
import urllib.parse

from tg import TGController, expose, request
from webob.exc import HTTPBadRequest, HTTPMethodNotAllowed, HTTPNotFound

from ...birdview import DEFAULT_TOP, FORMATS
from ...log_diagnostics import safe_error
from ..session import WorkdashControlError, WorkdashSession
from .middleware import require_client_version, validate_query

logger = logging.getLogger("workdash.control")


def json_action(func):
    """Expose a POST JSON action and wrap its successful result."""

    @expose("json")
    def action(self, *args):
        if args:
            raise HTTPNotFound(detail="Unknown Workdash API endpoint.")
        if request.method != "POST":
            raise HTTPMethodNotAllowed(detail="Workdash API endpoints accept POST JSON only.")
        try:
            payload = json.loads((request.body or b"{}").decode("utf-8"))
            if not isinstance(payload, dict):
                raise WorkdashControlError(
                    "invalid_json", "Request JSON body must be an object.", status=400
                )
            return {"ok": True, "result": func(self, payload)}
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            logger.warning("Invalid request JSON: %s", safe_error(error))
            raise WorkdashControlError(
                "invalid_json", f"Request body is not valid JSON: {error}", status=400
            ) from error

    return action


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
            raise HTTPBadRequest(detail="top must be a positive integer.")
        if output_format not in FORMATS:
            raise HTTPBadRequest(detail="Invalid birdview format.")
        return self._session.birdview(top=top, format=output_format)

    @json_action
    def analyze(self, payload):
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
            raise HTTPBadRequest(detail="Invalid request host.")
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
        return self._session.terminal(
            target=_required_text(payload, "target"),
            **({"group": _required_text(payload, "group")} if "group" in payload else {}),
        )

    @json_action
    def chat(self, payload):
        if "job_id" in payload:
            return self._session.poll_chat(_required_text(payload, "job_id"))
        return self._session.start_chat(
            project=_required_text(payload, "project"),
            agent=_optional_text(payload, "agent"),
            **({"group": _required_text(payload, "group")} if "group" in payload else {}),
        )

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

    def _visit(self, *remainder, **params):
        require_client_version()
        validate_query()

    @expose()
    def _default(self, *path):
        raise HTTPNotFound(detail="Unknown Workdash API endpoint.")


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


def _required_text(payload: dict[str, object], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value:
        raise HTTPBadRequest(detail=f"Missing required string field {field!r}.")
    return value


def _optional_text(payload: dict[str, object], field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise HTTPBadRequest(detail=f"Optional field {field!r} must be a non-empty string.")
    return value


def _optional_bool(payload: dict[str, object], field: str) -> bool:
    value = payload.get(field)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise HTTPBadRequest(detail=f"Optional field {field!r} must be a boolean.")
    return value
