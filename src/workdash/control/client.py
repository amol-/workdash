"""HTTP client for the Workdash control API."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from importlib.metadata import version
from ipaddress import ip_address
from typing import TypedDict

from .session import WorkdashControlError, server_address

# A dashboard answers its info request quickly, and a probe runs before every
# dashboard start, so it retries once and never waits long.
_DASHBOARD_PROBE_ATTEMPTS = 2
_DASHBOARD_PROBE_RETRY_SECONDS = 0.5
_DASHBOARD_PROBE_TIMEOUT_SECONDS = 2.0


class WorkdashControlClient:
    """HTTP client used by thin CLI commands."""

    def __init__(self, host: str | None = None) -> None:
        selected_host, port = server_address(host)
        self._address = f"{selected_host}:{port}"

    def request(
        self,
        endpoint: str,
        payload: dict[str, object] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        return _dashboard_api_result(self._address, endpoint, payload, timeout=timeout)

    def dashboard_session(self, *, timeout: float | None = None) -> str:
        """Ask the dashboard at this address which Zellij session it serves."""
        session, _ = self._dashboard_info(timeout=timeout)
        return session

    def open_chat(
        self, project: str, *, agent: str | None = None, group: str | None = None
    ) -> dict[str, object]:
        """Prepare a project checkout and return the launched chat pane."""
        payload: dict[str, object] = {"project": project, "agent": agent}
        if group is not None:
            payload["group"] = group
        result = self.request("chat", payload)
        while "job_id" in result:
            time.sleep(0.1)
            result = self.request("chat", {"job_id": result["job_id"]})
        return result

    def start_autodispatch(
        self,
        scope: str,
        *,
        agent: str | None = None,
        group: str | None = None,
        automerge: bool = False,
    ) -> dict[str, object] | None:
        """Start a session and await an issue's first check, or None if it disappears."""
        payload: dict[str, object] = {"scope": scope, "agent": agent}
        if group is not None:
            payload["group"] = group
        if automerge:
            payload["automerge"] = True

        result = self.request("autodispatch", payload)
        if result.pop("issue_scope", False):
            session_id = result["id"]
            while not result["initial_check_complete"]:
                time.sleep(0.1)
                result = self.request("autodispatch_status", {"id": session_id})["session"]
                if result is None:
                    return None
        return result

    def _dashboard_info(self, *, timeout: float | None) -> tuple[str, dict[str, object]]:
        info = self.request("info", {"panes": "none"}, timeout=timeout)
        session = info.get("session")
        if not isinstance(session, str) or not session:
            raise WorkdashControlError(
                "invalid_response",
                f"Workdash server at {self._address} did not report a Zellij session.",
            )
        return session, info


class _DashboardIdentity(TypedDict):
    session: str
    session_id: str | None
    socket_namespace: str | None
    primary_address: str | None


def probe_dashboard_session(address: str) -> _DashboardIdentity | None:
    """Ask the server for its Zellij session identity and primary address.

    ``None`` means nothing listens at that address. An answer that is not a Workdash
    dashboard, or no answer at all, raises ``WorkdashControlError`` so callers never
    mistake an inconclusive probe for a missing dashboard.

    :param str address: ``HOST:PORT`` to ask.
    """

    client = WorkdashControlClient(address)
    for attempt in range(1, _DASHBOARD_PROBE_ATTEMPTS + 1):
        try:
            session, info = client._dashboard_info(timeout=_DASHBOARD_PROBE_TIMEOUT_SECONDS)
            session_id = info.get("session_id")
            namespace = info.get("socket_namespace")
            primary = info.get("primary_address")
            return {
                "session": session,
                "session_id": session_id if isinstance(session_id, str) and session_id else None,
                "socket_namespace": namespace if isinstance(namespace, str) and namespace else None,
                "primary_address": primary if isinstance(primary, str) and primary else None,
            }
        except WorkdashControlError as error:
            if error.code == "server_unreachable":
                return None
            if error.code == "version_mismatch":
                raise
            if attempt == _DASHBOARD_PROBE_ATTEMPTS:
                raise
            time.sleep(_DASHBOARD_PROBE_RETRY_SECONDS)


def _is_loopback_address(address: str) -> bool:
    """Return whether a ``HOST:PORT`` address names the local machine."""
    host = address.rsplit(":", 1)[0]
    if host in ("localhost", "::1"):
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _dashboard_api_result(
    address: str,
    endpoint: str,
    payload: dict[str, object] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, object]:
    """POST to a dashboard endpoint and return its envelope result.

    Transport, HTTP, and envelope failures become ``WorkdashControlError``, so no
    caller mistakes another server for a dashboard. Workdash is designed for
    localhost, LAN, or Tailscale use only — never through an internet proxy — so
    a request to a loopback address bypasses any environment proxy. A redirect
    is always an error: the dashboard API never redirects.
    """

    request = urllib.request.Request(
        f"http://{address}/api/v0/{endpoint}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Workdash": version("workdash"),
        },
        method="POST",
    )
    open_url = (
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        if _is_loopback_address(address)
        else urllib.request.urlopen
    )
    # A reply cut short is translated outermost, so it also covers an error reply that
    # is cut short while its own body is read.
    try:
        try:
            with open_url(request, timeout=timeout) as response:
                if response.geturl() != request.full_url:
                    raise WorkdashControlError(
                        "invalid_response", "Workdash server redirected the request."
                    )
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            with error:
                api_error = _client_error_from_body(error)
            raise WorkdashControlError(
                api_error.code,
                f"Workdash server at {address}: {api_error}",
                status=api_error.status,
            ) from error
    except http.client.HTTPException as error:
        raise WorkdashControlError(
            "invalid_response",
            f"Workdash server at {address} returned an incomplete or invalid HTTP reply.",
        ) from error
    except OSError as error:
        if isinstance(getattr(error, "reason", error), ConnectionRefusedError):
            raise WorkdashControlError(
                "server_unreachable",
                f"No Workdash server is reachable at {address}. Start one with `workdash`.",
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            ) from error
        # Anything short of a refusal may still be a dashboard that is slow to answer.
        raise WorkdashControlError(
            "server_unresponsive",
            f"The server at {address} did not answer.",
            status=HTTPStatus.SERVICE_UNAVAILABLE,
        ) from error
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as error:
        raise WorkdashControlError(
            "invalid_response", f"Workdash server at {address} returned invalid JSON: {error.msg}"
        ) from error
    if not isinstance(envelope, dict) or envelope.get("ok") is not True:
        raise WorkdashControlError(
            "invalid_response", f"Workdash server at {address} returned an invalid response."
        )
    result = envelope.get("result")
    if not isinstance(result, dict):
        raise WorkdashControlError(
            "invalid_response", f"Workdash server at {address} result was not an object."
        )
    return result


def _client_error_from_body(error: urllib.error.HTTPError) -> WorkdashControlError:
    raw = error.read().decode("utf-8", errors="replace")
    try:
        envelope = json.loads(raw)
        api_error = envelope.get("error") if isinstance(envelope, dict) else None
        if isinstance(api_error, dict):
            return WorkdashControlError(
                str(api_error.get("code") or "server_error"),
                str(api_error.get("message") or error.reason),
                status=error.code,
            )
    except json.JSONDecodeError:
        pass
    return WorkdashControlError("server_error", raw or str(error.reason), status=error.code)
