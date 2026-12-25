"""External launcher helpers."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import kdl
import markdown
import nh3

from .agent_context import render_github_context
from .config import CONFIG_PATH, LOCAL_BIN_PATH, ZELLIJ_VERSION, WorkdashConfig
from .dashboard_record import DashboardRecords
from .github_client import GitHubClient
from .models import REVIEW_KINDS, WorkItem, WorkItemKind, WorkItemType, display_repo
from .prompt_templates import render_prompt
from .work_instruction import work_prompt_fields
from .work_state import PullRequestWorkState

if TYPE_CHECKING:
    from .control.client import DashboardIdentity

logger = logging.getLogger(__name__)

_BROWSER_OPEN_COMMANDS = ("xdg-open", "open")
_ITEM_DOCUMENT_COMMAND = ("workdash", "view")
_BROWSER_OPEN_TIMEOUT_SECONDS = 4
_WORKDASH_LOCAL_BIN = LOCAL_BIN_PATH
# A busy Zellij server can take several seconds to answer a listing, so repeatable
# commands get a generous timeout. A pane listing is still attempted up to six
# times, ten seconds apart, before it counts as unavailable.
_ZELLIJ_PANE_READ_ATTEMPTS = 6
_ZELLIJ_PANE_READ_RETRY_SECONDS = 10.0
_ZELLIJ_COMMAND_TIMEOUT_SECONDS = 10.0
# Derived from the pinned version so a pin bump raises the accepted minimum too.
_MIN_ZELLIJ_VERSION = tuple(map(int, ZELLIJ_VERSION.split(".")))
# A pane launch proves itself only once the pane writes its own ID, so a launch is
# retried up to three times, waiting up to five seconds per attempt for that proof.
_ZELLIJ_PANE_LAUNCH_ATTEMPTS = 3
_ZELLIJ_PANE_POLL_SECONDS = 0.2
_ZELLIJ_PANE_MARKER_TIMEOUT_SECONDS = 5.0
_ZELLIJ_LAYOUT_READY_TIMEOUT_SECONDS = 5.0
# Initial GitHub loading precedes control API startup.
_DASHBOARD_READY_TIMEOUT_SECONDS = 180.0
_PANE_WRAPPER_NAME = "workdash-pane"
_WORK_GROUP_PANE_WRAPPER_NAME = "workdash-group-pane"
_LEGACY_DASHBOARD_GROUP_TAB = "group: dashboard"
_WORK_GROUP_TAB_PREFIX = "workdash group: "
_ITEM_VIEW_WRAPPER_NAME = "workdash-view"
_STANDALONE_VIEWER_ROLE = "workdash-viewer"
_DASHBOARD_TUI_ROLE = "workdash-dashboard"
_ITEM_VIEW_SCRIPT = '"$@" || { printf "\\nPress Enter to close this pane.\\n"; read -r _; }'
_DASHBOARD_TUI_SCRIPT = (
    '( . "$1" && command -p rm -f "$1" || exit 1; shift; exec "$@" ) '
    '|| exit "$?"; exec "${SHELL:-/bin/sh}" -i'
)
# Terminal control sequences in text captured from a pane or an error message.
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
# Concurrent launches for one group must not each create their own tab.
_GROUP_TAB_LOCK = threading.Lock()
_WORKDASH_PLUGIN_TIMEOUT_SECONDS = 20.0
_MOVE_PANES_TIMEOUT_SECONDS = 20.0
_MOVE_PANES_POLL_SECONDS = 0.2

_DASHBOARD_TAB_TEMPLATE = """\
    default_tab_template {
        pane size=1 borderless=true {
            plugin location="zellij:tab-bar"
        }
        children
        pane size=2 borderless=true {
            plugin location="zellij:status-bar"
        }
    }
"""
_ZELLIJ_TAB_CHROME = {"zellij:bars", "zellij:tab-bar", "zellij:status-bar", "zellij:compact-bar"}
_DASHBOARD_SPLIT_LAYOUT = "workdash-dashboard"
_DASHBOARD_ASSISTANT_ROLE = "workdash-assistant"
_LEGACY_DASHBOARD_ASSISTANT_PROMPT = (
    "Help manage Workdash projects as the conversational interface to Workdash. "
    "Use the workdash CLI and workdash-control skill."
)
_DASHBOARD_AUTH_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_HOST",
)
_DASHBOARD_AUTH_HANDOFF = "_WORKDASH_DASHBOARD_AUTH_HANDOFF"
_DASHBOARD_SWAP_LAYOUT = f'''\
    swap_tiled_layout name="{_DASHBOARD_SPLIT_LAYOUT}" {{
        tab exact_panes=4 {{
            pane split_direction="horizontal" {{
                pane size="75%"
                pane size="25%"
            }}
        }}
    }}
'''
_DASHBOARD_NEW_TAB_LAYOUT = (
    "layout {\n"
    + _DASHBOARD_TAB_TEMPLATE
    + '    tab name="dashboard" { pane name="workdash tui"; }\n'
    + _DASHBOARD_SWAP_LAYOUT
    + "}\n"
)


class ZellijBinaryUnavailableError(RuntimeError):
    """No executable Zellij client was found on PATH or in Workdash's bin directory."""


class ZellijVersionError(RuntimeError):
    """The available Zellij client is older than Workdash requires or cannot be checked."""


@dataclass(frozen=True)
class ZellijPaneLaunch:
    session: str | None
    pane_id: str | None
    pane_title: str
    cwd: str


def _resolve_browser_open_command() -> str:
    for command in _BROWSER_OPEN_COMMANDS:
        if shutil.which(command) is not None:
            return command
    raise RuntimeError("Neither xdg-open nor open is installed or on PATH.")


def _run_browser_open(
    target: str,
    *,
    command: str | None = None,
    kind: str,
    needs_pane: bool = False,
    zellij_session: str | None = None,
    direct_nonblocking: bool = False,
    focus: bool = False,
    item_target: str | None = None,
) -> str:
    try:
        command_tokens = (
            shlex.split(command) if command is not None else [_resolve_browser_open_command()]
        )
    except ValueError as error:
        raise RuntimeError(f"Failed to open {kind} via {command!r}: {error}") from error
    if not command_tokens:
        raise RuntimeError(f"Failed to open {kind}: command is empty.")
    command_name = command or command_tokens[0]
    # Only Workdash's own document viewer accepts the item the document is about.
    built_in_viewer = command_tokens[1:] == list(_ITEM_DOCUMENT_COMMAND[1:]) and (
        Path(command_tokens[0]).name == _ITEM_DOCUMENT_COMMAND[0]
    )
    arguments = [target]
    if built_in_viewer and item_target is not None:
        arguments += ["--target", item_target]
    if needs_pane:
        session = zellij_session or os.getenv("ZELLIJ_SESSION_NAME")
        if not session:
            raise RuntimeError(
                f"Failed to open {kind} via {command_name}: viewer requires an active Zellij session."
            )
        try:
            executable = command_tokens[0]
            if built_in_viewer and (resolved := shutil.which(executable)):
                executable = command_tokens[0] = os.path.abspath(resolved)
            pane_id = zellij.open_viewer(
                session,
                [*command_tokens, *arguments],
                executable=executable,
                built_in=built_in_viewer,
            )
            if focus:
                zellij.focus_zellij_pane(session, pane_id)
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            raise RuntimeError(
                f"Failed to open {kind} via {command_name}: {details or error}"
            ) from error
        except (OSError, RuntimeError) as error:
            raise RuntimeError(f"Failed to open {kind} via {command_name}: {error}") from error
        return command_name
    try:
        if direct_nonblocking:
            process = subprocess.Popen(
                [*command_tokens, *arguments],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                returncode = process.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                threading.Thread(target=process.wait, daemon=True).start()
            else:
                if returncode:
                    raise RuntimeError(
                        f"Failed to open {kind} via {command_name}: exit code {returncode}"
                    )
            return command_name
        subprocess.run(
            [*command_tokens, *arguments],
            check=True,
            capture_output=True,
            text=True,
            timeout=_BROWSER_OPEN_TIMEOUT_SECONDS,
        )
    except OSError as error:
        raise RuntimeError(f"Failed to open {kind} via {command_name}: {error}") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"Failed to open {kind} via {command_name}: command did not finish within "
            f"{_BROWSER_OPEN_TIMEOUT_SECONDS} seconds. Opening a browser may not be "
            "supported from this session."
        ) from error
    except subprocess.CalledProcessError as error:
        details = (error.stderr or "").strip() or (error.stdout or "").strip()
        if not details:
            details = f"exit code {error.returncode}"
        raise RuntimeError(f"Failed to open {kind} via {command_name}: {details}") from error
    return command_name


def open_in_browser(
    url: str,
    command: str | None = None,
    *,
    needs_pane: bool = False,
    zellij_session: str | None = None,
    direct_nonblocking: bool = False,
) -> str:
    """Open a URL, returning the name of the command that was used."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string.")
    return _run_browser_open(
        url,
        command=command,
        kind="URL",
        needs_pane=needs_pane,
        zellij_session=zellij_session,
        direct_nonblocking=direct_nonblocking,
    )


def open_item_document(url: str, *, zellij_session: str | None) -> str:
    """Show a GitHub issue or pull request as an item document in a full-size pane."""

    return _run_browser_open(
        url,
        command=" ".join(_ITEM_DOCUMENT_COMMAND),
        kind="URL",
        needs_pane=True,
        zellij_session=zellij_session,
    )


_HTML_TEMPLATE = """\
<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src http: https:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{title}</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
       max-width: 52em; margin: 2em auto; padding: 0 1em; line-height: 1.6; color: #1f2328; }}
pre {{ background: #f6f8fa; padding: 1em; overflow-x: auto; border-radius: 6px; }}
code {{ background: #f0f0f0; padding: 0.2em 0.4em; border-radius: 3px; font-size: 0.9em; }}
pre code {{ background: none; padding: 0; }}
blockquote {{ border-left: 4px solid #d0d7de; margin: 0; padding: 0.5em 1em; color: #656d76; }}
table {{ border-collapse: collapse; }} th, td {{ border: 1px solid #d0d7de; padding: 6px 13px; }}
@media (max-width: 1023px) {{
  body {{ margin: 1em auto; padding: 0 0.75em; overflow-wrap: anywhere; }}
  pre {{ padding: 0.75em; font-size: 0.85em; }}
  pre, table {{ max-width: 100%; overflow-x: auto; }}
  table {{ display: block; }}
  th, td {{ padding: 4px 8px; }}
  img {{ max-width: 100%; height: auto; }}
}}
</style></head>
<body>{body}</body></html>
"""


def render_analysis_html(content: str, title: str = "Analysis") -> str:
    body = markdown.markdown(content, extensions=["fenced_code", "tables", "codehilite"])
    return _HTML_TEMPLATE.format(title=html.escape(title), body=nh3.clean(body))


def open_markdown(
    path: str,
    command: str | None = None,
    *,
    needs_pane: bool = False,
    zellij_session: str | None = None,
    format: str = "html",
    focus: bool = False,
    item_target: str | None = None,
) -> None:
    """Open a local analysis with the viewer command, which also acts on the item the analysis is about."""

    if not isinstance(path, str) or not path.strip():
        raise ValueError("Path must be a non-empty string.")
    md_path = Path(path)
    if format == "html":
        md_content = md_path.read_text(encoding="utf-8")
        html = render_analysis_html(md_content, md_path.stem)
        html_path = md_path.with_suffix(".html")
        html_path.write_text(html, encoding="utf-8")
    else:
        html_path = md_path
    _run_browser_open(
        html_path.resolve().as_uri(),
        command=command,
        kind="file",
        direct_nonblocking=True,
        focus=focus,
        item_target=item_target,
        needs_pane=needs_pane,
        zellij_session=zellij_session,
    )


def _run_launch_command(
    command: list[str], *, context: str = "", timeout: float | None = None, cwd: str | None = None
) -> subprocess.CompletedProcess:
    prefix = f"{context}: " if context else ""
    try:
        return subprocess.run(
            command, check=True, capture_output=True, text=True, timeout=timeout, cwd=cwd
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{prefix}command timed out after {error.timeout:g}s") from error
    except FileNotFoundError as error:
        raise RuntimeError(f"{prefix}required command '{command[0]}' is not on PATH.") from error
    except subprocess.CalledProcessError as error:
        message = error.stderr.strip() or error.stdout.strip() or str(error)
        raise RuntimeError(f"{prefix}{message}") from error


def _path_with_workdash_local_bin(env_path: str | None = None) -> str:
    path = env_path if env_path is not None else os.environ.get("PATH", "")
    local_bin = str(_WORKDASH_LOCAL_BIN)
    if not path:
        return local_bin
    parts = path.split(os.pathsep)
    if local_bin in parts:
        return path
    return os.pathsep.join([path, local_bin])


def inject_workdash_local_bin_into_path() -> None:
    """Add workdash's local bin directory to PATH without displacing global tools."""

    os.environ["PATH"] = _path_with_workdash_local_bin()


def _resolve_zellij_binary() -> str:
    inject_workdash_local_bin_into_path()
    # The managed binary wins by explicit path, so PATH order cannot shadow it.
    managed = _WORKDASH_LOCAL_BIN / "zellij"
    if managed.exists():
        return str(managed)
    zellij = shutil.which("zellij")
    if zellij is None:
        raise ZellijBinaryUnavailableError(
            "zellij is not installed. Run 'workdash --dependencies' to install the pinned Zellij."
        )
    return zellij


def _require_zellij_version(zellij: str) -> None:
    minimum = ".".join(map(str, _MIN_ZELLIJ_VERSION))
    upgrade = (
        f"Workdash requires Zellij {minimum} or later. "
        "Run 'workdash --dependencies' to install the pinned Zellij, then retry Workdash."
    )
    try:
        version = subprocess.run(
            [zellij, "--version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise ZellijVersionError(
            f"Cannot check the version of {zellij}: {error}\n{upgrade}"
        ) from error
    release = re.fullmatch(r"zellij (\d+)\.(\d+)\.(\d+)", version)
    if release is None or tuple(map(int, release.groups())) < _MIN_ZELLIJ_VERSION:
        raise ZellijVersionError(f"Found {version!r} at {zellij}. {upgrade}")


def is_live_zellij_pane(pane: dict[str, object]) -> bool:
    """Whether a listed pane is a running, visible terminal pane rather than a plugin or exit."""

    return (
        pane.get("is_plugin") is not True
        and pane.get("exited") is not True
        and pane.get("is_held") is not True
    )


def is_zellij_shell_pane(pane: dict[str, object]) -> bool:
    """Whether Zellij lists a shell rather than a command launched through our wrapper."""
    command = pane.get("pane_command")
    if (
        not isinstance(command, str)
        or not command.strip()
        or _pane_launch_role(command) is not None
    ):
        return False
    shells = {"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh"}
    shells.add(os.path.basename(os.environ.get("SHELL", "")))
    return os.path.basename(command.split(maxsplit=1)[0]) in shells


def _pane_launch_role_prefix(role: str) -> str:
    return f"# {role}\n"


def _pane_launch_role(command: object) -> str | None:
    # Zellij flattens argv, so only markers at a known wrapper boundary count.
    prefix = "/bin/sh -c "
    if not isinstance(command, str) or not command.startswith(prefix):
        return None
    script = command[len(prefix) :]
    for role in (
        _WORK_GROUP_PANE_WRAPPER_NAME,
        _ITEM_VIEW_WRAPPER_NAME,
        _STANDALONE_VIEWER_ROLE,
        _DASHBOARD_TUI_ROLE,
        _DASHBOARD_ASSISTANT_ROLE,
    ):
        if script.startswith(_pane_launch_role_prefix(role)):
            return role
    if script.startswith('claim="$ZELLIJ_PANE_ID"; '):
        _, _, arguments = script.partition('shift 2; exec "$@" ')
        if arguments.startswith(f"{_PANE_WRAPPER_NAME} "):
            return _PANE_WRAPPER_NAME
    # The active command can be the inner wrapper after the launch handshake.
    for body, role in (
        (_ITEM_VIEW_SCRIPT, _ITEM_VIEW_WRAPPER_NAME),
        (_DASHBOARD_TUI_SCRIPT, _DASHBOARD_TUI_ROLE),
    ):
        if script.startswith(f"{body} {role} "):
            return role
    return None


def _work_group_alias(group: str | None) -> str | None:
    if group is not None and (
        group in {"dashboard", "user", _LEGACY_DASHBOARD_GROUP_TAB}
        or group.startswith(_WORK_GROUP_TAB_PREFIX)
    ):
        return _WORK_GROUP_TAB_PREFIX + group
    return None


def _tab_owner_title(tab_name: str, token: str) -> str:
    return f"Workdash tab owner {token}: {tab_name}"


def _owned_tab_ids(panes: Sequence[dict[str, object]], session: str) -> set[object]:
    token = DashboardRecords().tab_owner_token(session)
    if not token:
        return set()
    return {
        pane["tab_id"]
        for pane in _terminal_zellij_panes(panes)
        if isinstance(name := pane.get("tab_name"), str)
        and pane.get("title") == _tab_owner_title(name, token)
    }


def _is_protected_work_pane(pane: dict[str, object]) -> bool:
    # Legacy launches did not distinguish work groups from other pane commands.
    return _pane_launch_role(pane.get("terminal_command")) in {
        _PANE_WRAPPER_NAME,
        _WORK_GROUP_PANE_WRAPPER_NAME,
        _ITEM_VIEW_WRAPPER_NAME,
    }


def _has_protected_tiled_work(panes: list[dict[str, object]], tab: object) -> bool:
    return any(
        p.get("tab_id") == tab and not p.get("is_floating") and _is_protected_work_pane(p)
        for p in panes
    )


def _is_legacy_dashboard_assistant(pane: dict[str, object]) -> bool:
    command = str(pane.get("terminal_command", ""))
    return (
        command.split(maxsplit=2)[1:2] == ["-ic"]
        and f"'{_LEGACY_DASHBOARD_ASSISTANT_PROMPT}" in command
        and command.rstrip("'").endswith(
            "saying you are available and what you do; stay quiet otherwise."
        )
    )


def _original_dashboard_tab(
    panes: list[dict[str, object]], *, tui: dict[str, object] | None = None
) -> object:
    plugin_tab = (_find_workdash_plugin(panes) or {}).get("tab_id")
    source = tui.get("tab_id") if tui is not None else None
    if source is not None and source == plugin_tab:
        return source

    # The direct layout used by both current and older sessions has no wrapper.
    prior_launch = " ".join(_build_direct_workdash_command(["--persistent-pane"])) + " "
    candidates = []
    for assistant in _terminal_zellij_panes(panes):
        tab = assistant.get("tab_id")
        if tab is None or (tui is not None and tab != source) or not is_live_zellij_pane(assistant):
            continue
        if assistant is tui or not (
            _pane_launch_role(assistant.get("terminal_command")) == _DASHBOARD_ASSISTANT_ROLE
            or _is_legacy_dashboard_assistant(assistant)
        ):
            continue
        # A rehomed plugin alone proves nothing. Otherwise require a pair, optionally
        # with the previous TUI's shell, so unrelated projects are not renamed.
        if tab == plugin_tab:
            candidates.append(tab)
            continue
        siblings = [
            p
            for p in panes
            if p is not assistant
            and p is not tui
            and p.get("tab_id") == tab
            and p.get("plugin_url") not in _ZELLIJ_TAB_CHROME
        ]
        if not siblings and tui is not None and plugin_tab is None:
            candidates.append(tab)
        elif len(siblings) == 1:
            previous = siblings[0].get("terminal_command")
            if _pane_launch_role(previous) == _DASHBOARD_TUI_ROLE or f"{previous} ".startswith(
                prior_launch
            ):
                candidates.append(tab)
    return candidates[0] if len(candidates) == 1 else None


def _named_dashboard_tab(panes: list[dict[str, object]], source_tab: object) -> object:
    tab = next((p["tab_id"] for p in panes if p.get("tab_name") == "dashboard"), None)
    if (
        tab is not None
        and tab != source_tab
        and any(p.get("tab_id") == tab and _is_protected_work_pane(p) for p in panes)
    ):
        raise RuntimeError(
            "the `dashboard` tab contains a Workdash work group; leaving it unchanged"
        )
    return tab


def running_dashboard_in_session(
    session: str, *, control_address: tuple[str, int], session_id: str
) -> DashboardIdentity | None:
    """Identify the serving dashboard, rejecting ownership conflicts."""

    host, port = control_address
    address = f"{host}:{port}"
    dashboard = _dashboard_session_at(address, session)
    if dashboard is None:
        return None
    if dashboard["session_id"] != session_id:
        raise RuntimeError(_different_session_instance(address, session))
    return dashboard


def exec_dashboard_shell() -> None:
    """Leave the persistent dashboard pane open without GitHub settings scoped to its TUI."""
    if os.environ.get(_DASHBOARD_AUTH_HANDOFF):
        return  # The launching shell resumes with its original environment.
    shell = os.environ.get("SHELL") or "/bin/sh"
    os.execvp(shell, [shell, "-i"])


def require_session_address(session: str, address: str, original: str | None) -> None:
    """Reject attempts to relaunch a session at a different address."""
    if original is not None and original != address:
        raise RuntimeError(
            f"Zellij session {session!r} already uses Workdash address "
            f"{original}; cannot launch it at {address}."
        )


def _dashboard_session_at(address: str, session: str) -> DashboardIdentity | None:
    """Return the instance ID and primary address of a dashboard in the local namespace."""

    from .control.client import probe_dashboard_session
    from .control.session import WorkdashControlError

    try:
        reported = probe_dashboard_session(address)
    except WorkdashControlError as error:
        if error.code == "version_mismatch":
            raise RuntimeError(str(error)) from error
        raise RuntimeError(
            f"Cannot tell whether a Workdash dashboard is running at {address}: {error}"
        ) from error
    if reported is None:
        return None
    owner = reported["session"]
    if owner != session:
        raise RuntimeError(
            f"Zellij session {owner!r} already has a Workdash dashboard at {address}. "
            "Stop it or launch Workdash at a different address."
        )
    session_id = reported["session_id"]
    namespace = reported["socket_namespace"]
    if not session_id or not namespace:
        raise RuntimeError(
            f"Cannot verify the Zellij session instance for {session!r} at {address}."
        )
    # Restored legacy sessions can share a name-based ID across socket directories.
    if namespace != DashboardRecords().socket_namespace:
        raise RuntimeError(_different_session_instance(address, session))
    return reported


def _different_session_instance(address: str, session: str) -> str:
    return (
        f"Workdash at {address} for {session!r} serves a different Zellij session instance "
        "than the one in this terminal environment."
    )


def _pane_input_error(
    session: str, pane_id: str, error: subprocess.CalledProcessError
) -> RuntimeError:
    details = (error.stderr or "").strip() or (error.stdout or "").strip()
    return RuntimeError(
        f"Failed to send input to Zellij pane {pane_id} in {session}: {details or error.returncode}"
    )


def _build_direct_workdash_command(original_args: Sequence[str]) -> list[str]:
    current_entrypoint = Path(sys.argv[0])
    if current_entrypoint.name in {"__main__.py", "workdash.py"} and (
        current_entrypoint.parent.name == "workdash"
    ):
        return [sys.executable, "-m", "workdash", *original_args]
    return [sys.argv[0] or "workdash", *original_args]


def _quote_kdl_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_agent_command_line(command_tokens: Sequence[str], prompt: str) -> str:
    """Shell line running an agent; leading NAME=value tokens become environment assignments."""
    assignments: list[str] = []
    rest = list(command_tokens)
    while rest and re.match(r"[A-Za-z_]\w*=", rest[0]):
        name, value = rest.pop(0).split("=", 1)
        assignments.append(f"{name}={shlex.quote(value)}")
    return " ".join([*assignments, shlex.join([*rest, prompt])])


def _require_unreserved_zellij_config() -> None:
    """Keep the dashboard's address and socket namespace consistent with the launcher."""
    try:
        if config_file := os.getenv("ZELLIJ_CONFIG_FILE"):
            path = Path(config_file)
        elif config_dir := os.getenv("ZELLIJ_CONFIG_DIR"):
            path = Path(config_dir) / "config.kdl"
        else:
            home = Path.home()
            home_config = home / ".config/zellij"
            if sys.platform == "darwin":
                platform_config = (
                    home / "Library/Application Support/org.Zellij-Contributors.Zellij"
                )
            else:
                xdg = Path(os.getenv("XDG_CONFIG_HOME", ""))
                platform_config = xdg / "zellij" if xdg.is_absolute() else home_config
            # Zellij selects the first existing directory, even if it has no config.kdl.
            for directory in (home_config, platform_config, Path("/etc/zellij")):
                if directory.exists():
                    path = directory / "config.kdl"
                    break
            else:
                return
        source = path.read_text(encoding="utf-8")
        config = kdl.parse(
            source,
            kdl.ParseConfig(nativeUntaggedValues=False, nativeTaggedValues=False),
        )
    except FileNotFoundError:
        return
    except (OSError, UnicodeError, kdl.ParseError) as error:
        raise RuntimeError(f"Cannot check the Zellij configuration: {error}") from error
    for env in config.getAll("env"):
        for key in ("WORKDASH_HOST", "WORKDASH_SESSION_ADDRESS"):
            if env.get(key) is not None:
                raise RuntimeError(f"Remove {key} from {path}; Workdash sets it when launching.")
    if env := config.get("env"):
        socket_env = {}
        for variable in env.nodes:
            if variable.name not in {"ZELLIJ_SOCKET_DIR", "XDG_RUNTIME_DIR", "TMPDIR"}:
                continue
            entry = next(iter(variable.args or variable.props.values()), None)
            if not isinstance(entry, kdl.Stringish):
                raise RuntimeError(
                    f"Cannot check the Zellij configuration: {variable.name} in {path} "
                    "must be a quoted string."
                )
            socket_env[variable.name] = str(entry.value)
        override = socket_env.get("ZELLIJ_SOCKET_DIR")
        inherited = os.getenv("ZELLIJ_SOCKET_DIR")
        # Explicit paths must agree as spelled: Zellij uses them to resolve session names.
        changed_override = override is not None and (
            inherited is None or os.path.join(override, "") != os.path.join(inherited, "")
        )
        if changed_override or (
            socket_env
            and DashboardRecords(environ={**os.environ, **socket_env}).socket_namespace
            != DashboardRecords().socket_namespace
        ):
            raise RuntimeError(
                f"The env block in {path} changes the Zellij socket namespace for panes; "
                "set it in the launching terminal instead."
            )


def _zellij_startup_layout(
    workdash_command: Sequence[str],
    *,
    session_name: str,
    agent_command: Sequence[str],
    workdir: str,
) -> str:
    if not workdash_command:
        raise ValueError("Workdash command must not be empty.")
    if not session_name:
        raise ValueError("Zellij session name must not be empty.")

    command = _quote_kdl_string(workdash_command[0])
    args = " ".join(_quote_kdl_string(argument) for argument in workdash_command[1:])
    agent, workdir = _dashboard_assistant_command(agent_command, workdir)
    plugin = _quote_kdl_string(_workdash_plugin_path("Failed to start Workdash").as_uri())
    return (
        f"session_name {_quote_kdl_string(session_name)}\n"
        'on_force_close "detach"\n'
        "session_serialization true\n"
        "disable_session_metadata false\n"
        "show_startup_tips false\n"
        "attach_to_session false\n"
        "layout {\n"
        f"{_DASHBOARD_TAB_TEMPLATE}"
        '    tab name="dashboard" {\n'
        "        floating_panes {\n"
        f"            pane {{ plugin location={plugin}; }}\n"
        "        }\n"
        '        pane split_direction="horizontal" {\n'
        f'            pane name="workdash tui" command={command} size="75%" close_on_exit=true {{\n'
        f"                args {args}\n"
        "            }\n"
        f'            pane name="workdash assistant" size="25%" cwd={_quote_kdl_string(workdir)} command={_quote_kdl_string(agent[0])} {{\n'
        f"                args {' '.join(map(_quote_kdl_string, agent[1:]))}\n"
        "            }\n"
        "        }\n"
        "    }\n"
        f"{_DASHBOARD_SWAP_LAYOUT}"
        "}\n"
    )


def _dashboard_assistant_command(tokens: Sequence[str], workdir: str) -> tuple[list[str], str]:
    directory = Path(workdir).expanduser()
    prompt = render_prompt(
        "conversational_agent.txt",
        skill_path=directory / ".agents/skills/workdash-control/SKILL.md",
    ).strip()
    return [
        "/bin/sh",
        "-c",
        _pane_launch_role_prefix(_DASHBOARD_ASSISTANT_ROLE)
        + '"$@" || { status=$?; printf \'\nWorkdash assistant failed (exit %s).\n\' "$status" >&2; exit "$status"; }',
        _DASHBOARD_ASSISTANT_ROLE,
        os.environ.get("SHELL", "/bin/sh"),
        "-ic",
        build_agent_command_line(tokens, prompt),
    ], str(directory)


def _launch_zellij_pane(
    command: list[str],
    *,
    context: str = "",
    zellij_session: str | None = None,
    cwd: str | None = None,
    name: str | None = None,
    group_tab_id: str | None = None,
    floating: bool = False,
    blocking: bool = False,
    pane_callback: Callable[[str | None], None] | None = None,
    checked_executable: str | None = None,
    wrapper_name: str = _PANE_WRAPPER_NAME,
) -> str | None:
    """Launch a terminal pane and return its ID once the pane proves it started."""
    action = [
        _resolve_zellij_binary(),
        *(["--session", zellij_session] if zellij_session is not None else []),
        "action",
        "new-pane",
        *(["-f", "-x", "0", "-y", "0", "--width", "100%", "--height", "100%"] if floating else []),
        *(["--tab-id", group_tab_id] if group_tab_id is not None else []),
        *(["--name", name] if name is not None else []),
        *(["--cwd", cwd] if cwd is not None else []),
        "--close-on-exit",
    ]
    return _launch_zellij_command(
        action,
        command,
        context=context,
        blocking=blocking,
        pane_callback=pane_callback,
        checked_executable=checked_executable,
        wrapper_name=_WORK_GROUP_PANE_WRAPPER_NAME if group_tab_id is not None else wrapper_name,
    )


def _launch_zellij_command(
    action: list[str],
    command: list[str],
    *,
    context: str,
    blocking: bool = False,
    pane_callback: Callable[[str | None], None] | None = None,
    checked_executable: str | None = None,
    attempts: int = _ZELLIJ_PANE_LAUNCH_ATTEMPTS,
    wrapper_name: str = _PANE_WRAPPER_NAME,
) -> str | None:
    """Launch one Zellij pane and return its ID once the pane proves it started.

    Zellij can accept a pane request, exit zero and never run the command, so the
    pane writes its own ``$ZELLIJ_PANE_ID`` to a private marker before exec.
    Workdash retries only while it has seen no marker, and returns ``None`` if
    no pane proved it started.
    """
    with tempfile.TemporaryDirectory(prefix="workdash-pane-") as directory:
        claim_dir = Path(directory) / "launch"
        claim_dir.mkdir()
        # The pane may have a different PATH or cwd from the Zellij client.
        preflight = ""
        if checked_executable is not None:
            preflight = "cmd=$2; "
            if "/" not in checked_executable:
                # Search files, not shell builtins; empty entries mean the pane cwd.
                preflight = (
                    'path=$PATH:; while [ -n "$path" ]; do '
                    'dir=${path%%:*}; path=${path#*:}; cmd="${dir:-.}/$2"; '
                    '[ -f "$cmd" ] && [ -x "$cmd" ] && break; done; '
                )
            preflight += '[ -f "$cmd" ] && [ -x "$cmd" ] || claim=missing; '
        argv = [
            *action,
            *(["--block-until-exit"] if blocking else []),
            "--",
            "/bin/sh",
            "-c",
            (_pane_launch_role_prefix(wrapper_name) if wrapper_name != _PANE_WRAPPER_NAME else "")
            + 'claim="$ZELLIJ_PANE_ID"; '
            + preflight
            # Find ln even under a restricted PATH, without changing the command's PATH.
            + '[ -n "$ZELLIJ_PANE_ID" ] && command -p ln -s "$claim" "$1" 2>/dev/null '
            '&& [ "$claim" != missing ] || exit 1; shift 2; exec "$@"',
            wrapper_name,
        ]
        last_timeout = None
        prefix = f"{context}: " if context else ""
        try:
            for attempt in range(attempts):
                marker = claim_dir / f"pane-{attempt}"
                launch_argv = [*argv, str(marker), checked_executable or "", *command]
                error = None
                stderr = ""
                with ExitStack() as clients:
                    client = None
                    try:
                        if blocking:
                            client = clients.enter_context(
                                subprocess.Popen(
                                    launch_argv,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,
                                    text=True,
                                )
                            )
                            deadline = time.monotonic() + _ZELLIJ_PANE_MARKER_TIMEOUT_SECONDS
                            while not marker.is_symlink():
                                remaining = deadline - time.monotonic()
                                try:
                                    _, stderr = client.communicate(
                                        timeout=max(0, min(remaining, _ZELLIJ_PANE_POLL_SECONDS))
                                    )
                                    break
                                except subprocess.TimeoutExpired:
                                    if remaining <= 0:
                                        raise
                        else:
                            stderr = _run_launch_command(
                                launch_argv,
                                context=context,
                                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                            ).stderr
                            deadline = time.monotonic() + _ZELLIJ_PANE_MARKER_TIMEOUT_SECONDS
                            while not marker.is_symlink() and time.monotonic() < deadline:
                                time.sleep(_ZELLIJ_PANE_POLL_SECONDS)
                    except (RuntimeError, OSError, subprocess.TimeoutExpired) as launch_error:
                        error = launch_error

                    if pane_id := _cancel_or_find_pane(marker):
                        if pane_id == "missing":
                            raise RuntimeError(
                                f"{prefix}Executable {checked_executable!r} is not available in the Zellij pane."
                            )
                        pane_id = _format_zellij_pane_id(pane_id)
                        try:
                            if pane_callback is not None:
                                pane_callback(pane_id)
                            if client is not None:
                                _, wait_stderr = client.communicate()
                                # The client exits with the pane command's status, so a
                                # non-zero exit or a complaint means it died before the
                                # pane did. The pane may still be running; the caller
                                # cleans it up with the pane ID returned below. The
                                # client's stderr is external command output, so it stays
                                # out of the server log.
                                if client.returncode not in (0, None) or wait_stderr.strip():
                                    logger.warning(
                                        "%sthe Zellij client for pane %s exited before the pane"
                                        " command finished (exit code %s)",
                                        prefix,
                                        pane_id,
                                        client.returncode,
                                    )
                        finally:
                            if client is not None and pane_callback is not None:
                                pane_callback(None)
                        return pane_id
                    if client is not None and client.returncode is None:
                        client.kill()

                if isinstance(error, subprocess.TimeoutExpired) or (
                    error is not None and isinstance(error.__cause__, subprocess.TimeoutExpired)
                ):
                    last_timeout = error
                elif isinstance(error, OSError):
                    raise RuntimeError(f"{prefix}{error}") from error
                elif error is not None:
                    raise error
                elif details := stderr.strip():
                    # Zellij can exit zero even when it reports a launch error.
                    raise RuntimeError(f"{prefix}{details}")

            if isinstance(last_timeout, subprocess.TimeoutExpired):
                raise RuntimeError(
                    f"{prefix}the Zellij pane never ran (startup timed out)"
                ) from last_timeout
            if last_timeout is not None:
                raise last_timeout
            return None
        finally:
            # Remove the claim path atomically before cleanup unlinks its contents.
            claim_dir.rename(Path(directory) / "finished")


def _cancel_or_find_pane(marker: Path) -> str:
    # Cancellation and wrapper startup compete for the same atomic claim.
    try:
        marker.symlink_to("cancelled")
    except FileExistsError:
        return os.readlink(marker)
    return ""


def _zellij_pane_name_for_work_action(work_action: str, repo_path: str) -> str:
    return f"{work_action}_{Path(repo_path).name}"


def _format_zellij_pane_id(pane_id: object) -> str | None:
    if pane_id is None or pane_id == "":
        return None
    pane_id_text = str(pane_id)
    if pane_id_text.startswith(("terminal_", "plugin_")):
        return pane_id_text
    return f"terminal_{pane_id_text}"


def _terminal_zellij_panes(panes: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    return [pane for pane in panes if pane.get("is_plugin") is not True]


def find_zellij_pane(
    panes: Sequence[dict[str, object]], pane_id: object
) -> dict[str, object] | None:
    """Find a pane by its typed Zellij ID (untyped IDs refer to terminals)."""
    formatted = _format_zellij_pane_id(pane_id)
    if formatted is None:
        return None
    return next(
        (
            pane
            for pane in panes
            if (
                f"plugin_{str(pane.get('id')).removeprefix('plugin_')}"
                if pane.get("is_plugin") is True
                else _format_zellij_pane_id(pane.get("id"))
            )
            == formatted
        ),
        None,
    )


def collect_launch_github_context(item: WorkItem) -> dict[str, Any]:
    """Collect key GitHub context for launching an interactive Codex session."""

    return GitHubClient().fetch_launch_context(item)


# The TASK line and the sentence naming it, per work action. A launch without an
# action is interactive, so the template states that it plans instead.
_REPORT_STATUS = ("REPORT STATUS", "This pull request is waiting on others; report its state.")
_TASK_LINES = {
    "implement": ("IMPLEMENT", "You are implementing this GitHub work item."),
    "review": ("REVIEW", "You are reviewing this GitHub pull request; do not implement it."),
    "address_review": (
        "ADDRESS REVIEW",
        "You are addressing review feedback on this pull request.",
    ),
    "fix_ci": ("FIX CI", "You are fixing failing checks on this pull request."),
    "fix_merge_conflicts": (
        "RESOLVE MERGE CONFLICTS",
        "You are resolving merge conflicts on this pull request.",
    ),
    "awaiting_ci": _REPORT_STATUS,
    "awaiting_review": _REPORT_STATUS,
    "awaiting_merge": _REPORT_STATUS,
    "merged": ("REPORT STATUS", "This pull request is already merged; report its state."),
    "closed": ("REPORT STATUS", "This pull request is closed; report its state."),
}


def build_launch_agent_prompt(
    *,
    item: WorkItem,
    github_context: dict[str, Any],
    repo_path: str,
    analysis_path: str | None = None,
    merge_base: str | None = None,
    linked_pr_context: dict[str, Any] | None = None,
    work_action: str | None = None,
    work: WorkItem | PullRequestWorkState | None = None,
    todo: bool = False,
    decompose: bool = False,
    item_id: str = "",
    default_branch: str | None = None,
    review_round: int = 0,
) -> str:
    """Build the launch prompt for a coding agent.

    :param str work_action: The autonomous action the agent must carry out, which
        states the task in the header. ``None`` starts an interactive session that
        proposes a plan before changing code.
    :param work: The work whose fields the action paragraph reads. ``None`` starts a
        review, which the review template states instead.
    :param bool todo: Whether the work originates from a todo, which the prompt must
        not disclose in the pull request.
    :param bool decompose: Whether the agent is also briefed to split the issue into
        sub-issues.
    :param str item_id: The work item sub-issues are created for; only read when
        ``decompose`` is set.
    :param int review_round: How many implement actions Workdash has dispatched for
        this work item, counting this one. From the third round the address_review
        briefing suggests simplifying the approach, increasingly so as it grows.
    """

    if not isinstance(repo_path, str) or not repo_path.strip():
        raise ValueError("Repository path must be a non-empty string.")
    if not isinstance(github_context, dict):
        raise ValueError("GitHub context must be a JSON object.")

    # A coding session either implements the user's own work or reviews somebody
    # else's pull request, so the work kind picks between two briefings.
    template_name = "launch_review.txt" if item.kind in REVIEW_KINDS else "launch_issue.txt"
    interactive = work_action is None
    if interactive:
        work_action = "review" if item.kind in REVIEW_KINDS else "implement"
    task, purpose = _TASK_LINES[work_action]

    context = render_github_context(github_context, item.item_type)
    linked_pr = item.item_type == WorkItemType.ISSUE and linked_pr_context is not None
    if linked_pr:
        context += (
            "\n<linkedPullRequest>\n"
            f"{render_github_context(linked_pr_context, WorkItemType.PR)}\n"
            "</linkedPullRequest>"
        )

    values = {
        "task": task,
        "purpose": purpose,
        "interactive": interactive,
        "action": work_action,
        "autostart": not interactive,
        "item_type": item.item_type.value,
        "kind": item.kind.value,
        "repo": item.repo,
        # The checkout holds the code being worked on, which for a targeted todo
        # is the target and not the repository the todo issue itself lives in.
        "code_repo": display_repo(item),
        "notes_path": Path.home() / ".config" / "workdash" / "notes" / display_repo(item),
        "number": item.number,
        "title": item.title,
        "url": item.url,
        "repo_path": repo_path,
        "merge_base": merge_base,
        "linked_pr": linked_pr,
        "authored_pr": item.kind == WorkItemKind.AUTHORED_PR,
        "analysis_path": analysis_path,
        "todo": todo,
        "decompose": decompose,
        "item_id": item_id,
        "github_context": context,
        "default_branch": default_branch,
        "review_round": review_round,
    }
    # The action paragraph's url is the url of the work, which is the item's own.
    values.update(work_prompt_fields(work) if work is not None else {})
    return render_prompt(template_name, **values)


def prepare_launch_agent_prompt(
    item: WorkItem,
    repo_path: str,
    analysis_path: str | None = None,
    merge_base: str | None = None,
    github_client=None,
    *,
    linked_pr_context: dict[str, Any] | None = None,
    github_context: dict[str, Any] | None = None,
    work_action: str | None = None,
    work: WorkItem | PullRequestWorkState | None = None,
    todo: bool = False,
    decompose: bool = False,
    item_id: str = "",
    review_round: int = 0,
) -> str:
    """Collect GitHub context and return the launch prompt text for a coding agent."""

    default_branch = None
    if item.item_type == WorkItemType.ISSUE and linked_pr_context is None:
        with suppress(RuntimeError):
            default_branch = (github_client or GitHubClient()).default_branch(display_repo(item))

    return build_launch_agent_prompt(
        default_branch=default_branch,
        item=item,
        github_context=(
            github_context
            if github_context is not None
            else github_client.fetch_launch_context(item)
            if github_client is not None
            else collect_launch_github_context(item)
        ),
        repo_path=repo_path,
        analysis_path=analysis_path,
        merge_base=merge_base,
        linked_pr_context=linked_pr_context,
        work_action=work_action,
        work=work,
        todo=todo,
        decompose=decompose,
        item_id=item_id,
        review_round=review_round,
    )


def launch_terminal_context(
    repo_path: str, *, zellij_session: str | None = None, group: str | None = None
) -> ZellijPaneLaunch:
    """Open a terminal in zellij rooted at the given repository path."""

    if not isinstance(repo_path, str) or not repo_path.strip():
        raise ValueError("Repository path must be a non-empty string.")
    user_shell = os.environ.get("SHELL", "/bin/sh")
    shell_command = [user_shell, "-i"]
    return zellij.launch_pane(
        repo_path,
        shell_command,
        context="Failed to launch terminal in zellij",
        work_action="terminal",
        zellij_session=zellij_session,
        group=group,
    )


def launch_branchdiff_context(
    repo_path: str, item: WorkItem | None = None, *, github_client=None
) -> ZellijPaneLaunch:
    """Open branchdiff TUI in zellij rooted at the given repository path.

    This launches the `workdash branchdiff` command as a standalone subprocess
    in a new zellij pane. The command will display a side-by-side diff viewer
    for the git repository at repo_path.
    """
    if not isinstance(repo_path, str) or not repo_path.strip():
        raise ValueError("Repository path must be a non-empty string.")

    branchdiff_command = ["workdash", "branchdiff"]
    if item is not None and item.item_type == WorkItemType.PR:
        branchdiff_command.append(
            _resolve_branchdiff_pr_base_ref(item, github_client=github_client)
        )
        branchdiff_command.extend(["--pull-request", f"{item.repo}#{item.number}"])

    user_shell = os.environ.get("SHELL", "/bin/sh")
    command = [user_shell, "-ic", shlex.join(branchdiff_command)]
    return zellij.launch_pane(
        repo_path,
        command,
        context="Failed to launch branchdiff in zellij",
        work_action="diff",
    )


def _resolve_branchdiff_pr_base_ref(item: WorkItem, *, github_client=None) -> str:
    base_ref_name, head_repo = (
        github_client if github_client is not None else GitHubClient()
    ).fetch_branchdiff_base(item)
    remote = "origin" if head_repo == item.repo else "upstream"
    return f"{remote}/{base_ref_name}"


def _read_zellij_panes(
    session: str, *, timeout: float = _ZELLIJ_COMMAND_TIMEOUT_SECONDS
) -> list[dict[str, object]]:
    """Read one pane listing, reporting every unusable answer as ``RuntimeError``.

    Zellij exits 0 and prints its session list when the session is not available, so a
    listing that is not pane JSON is a failure like a failed or hung command.
    """

    command = [
        _resolve_zellij_binary(),
        "--session",
        session,
        "action",
        "list-panes",
        "--json",
        "--all",
        "--command",
        "--state",
        "--tab",
    ]
    try:
        completed = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.CalledProcessError as error:
        details = (error.stderr or "").strip() or (error.stdout or "").strip()
        raise RuntimeError(
            f"Failed to list Zellij panes for {session}: {details or error.returncode}"
        ) from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"Failed to list Zellij panes for {session}: no answer within {timeout:.1f}s"
        ) from error
    try:
        panes = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"Failed to parse Zellij pane JSON: {error.msg}") from error
    if not isinstance(panes, list):
        raise RuntimeError("Zellij pane JSON must be a list.")
    return [pane for pane in panes if isinstance(pane, dict)]


def _workdash_plugin_paths() -> tuple[Path, Path]:
    """Return the installed and Zellij-visible paths without accessing either."""
    installed = Path(__file__).with_name("plugins") / "workdash.wasm"
    if "#" not in str(installed):
        return installed, installed
    # Zellij saves the decoded path, so a literal '#' would become a URL fragment on restore.
    # Keep Zellij's permission grants separate for each installed copy.
    install_key = hashlib.sha256(os.fsencode(installed)).hexdigest()
    return installed, CONFIG_PATH.parent / "plugins" / install_key / installed.name


def _workdash_plugin_path(context: str) -> Path:
    path, staged = _workdash_plugin_paths()
    if not path.is_file():
        raise RuntimeError(f"{context}: missing required Zellij workdash plugin {path}.")
    if "$" in str(path):
        raise RuntimeError(
            f"{context}: Zellij expands '$' in plugin paths after URL decoding. "
            f"Cannot load {path}. Reinstall Workdash in a directory without '$' in its path."
        )
    if staged == path:
        return path
    if any(char in str(staged) for char in "#$"):
        raise RuntimeError(
            f"{context}: cannot save the Zellij plugin path {staged}; it contains '#' or '$'."
        )
    try:
        if not staged.is_symlink() or staged.readlink() != path:
            staged.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=staged.parent) as directory:
                link = Path(directory) / path.name
                link.symlink_to(path)
                link.replace(staged)
    except OSError as error:
        raise RuntimeError(
            f"{context}: cannot stage the Zellij plugin at {staged}: {error}"
        ) from error
    return staged


def _find_workdash_plugin(
    panes: list[dict[str, object]], path: Path | None = None
) -> dict[str, object] | None:
    if path is None:
        _, path = _workdash_plugin_paths()
    # Zellij lists local plugin locations as decoded paths with a file: prefix.
    location = f"file:{path}"
    return next(
        (pane for pane in panes if pane.get("is_plugin") and pane.get("plugin_url") == location),
        None,
    )


class Zellij:
    """All Zellij interactions must go through this object."""

    def open_viewer(
        self, session: str, command: list[str], *, executable: str, built_in: bool = False
    ) -> str:
        if built_in:
            command = [
                "/bin/sh",
                "-c",
                _ITEM_VIEW_SCRIPT,
                _ITEM_VIEW_WRAPPER_NAME,
                *command,
            ]
        pane_id = _launch_zellij_pane(
            command,
            zellij_session=session,
            name=Path(command[0]).name,
            floating=True,
            checked_executable=executable,
            wrapper_name=_ITEM_VIEW_WRAPPER_NAME if built_in else _STANDALONE_VIEWER_ROLE,
        )
        if pane_id is None:
            raise RuntimeError("Zellij did not return the viewer pane ID.")
        return pane_id

    @staticmethod
    def exec_zellij_wrapped_workdash(
        argv: Sequence[str] | None,
        preflight: Callable[[], WorkdashConfig | None] = lambda: None,
        *,
        control_address: tuple[str, int],
        attach_only: bool = False,
    ) -> None:
        """Attach to a live dashboard, or start one unless setup is still needed.

        preflight runs the caller's startup checks and returns the validated
        config, or None to abort the start; attach-only callers never run it.
        """
        zellij = _resolve_zellij_binary()
        if not attach_only:
            _require_zellij_version(zellij)

        # The control API speaks to this module, so the address arrives late.
        from .control.session import session_name_for_address

        workdash_command = _build_direct_workdash_command(["--persistent-pane", *(argv or ())])
        host, port = control_address
        address = f"{host}:{port}"
        session_name = session_name_for_address(host, port)

        def list_sessions() -> dict[str, bool]:
            try:
                result = subprocess.run(
                    [zellij, "list-sessions", "--no-formatting"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            except OSError as error:
                raise RuntimeError(f"Failed to list Zellij sessions: {error}") from error
            except subprocess.CalledProcessError as error:
                details = (error.stderr or "").strip() or (error.stdout or "").strip()
                if "no active zellij sessions found" in details.lower():
                    return {}
                raise RuntimeError(
                    f"Failed to list Zellij sessions: {details or error.returncode}"
                ) from error
            return {
                line.split(" [Created ", 1)[0]: "(EXITED" in line
                for line in result.stdout.splitlines()
            }

        def running_dashboard(exited: bool | None) -> DashboardIdentity | None:
            dashboard = _dashboard_session_at(address, session_name)
            if dashboard is None:
                return None
            if exited is not False:
                raise RuntimeError(_different_session_instance(address, session_name))
            if attach_only:
                _require_zellij_version(zellij)
            session_id = dashboard["session_id"]
            assert session_id is not None
            Zellij._verify_session_instance(zellij, session_name, address, session_id)
            primary = dashboard["primary_address"]
            if primary is None:
                raise RuntimeError(
                    f"Cannot verify the primary Workdash address for {session_name!r} at {address}."
                )
            require_session_address(session_name, address, primary)
            return dashboard

        exited = list_sessions().get(session_name)
        command = [zellij, "attach", session_name]
        if dashboard := running_dashboard(exited):
            Zellij()._attach_dashboard(zellij, session_name, command, dashboard.get("pane_id"))
        elif attach_only:
            return
        else:
            records = DashboardRecords()
            previous = records.load(session_name)
            if exited is not None and previous is not None:
                require_session_address(session_name, address, previous.address)
            config = preflight()
            if config is None:
                return
            current = list_sessions().get(session_name)
            if dashboard := running_dashboard(current):
                Zellij()._attach_dashboard(zellij, session_name, command, dashboard.get("pane_id"))
            elif current != exited:
                raise RuntimeError(
                    f"Zellij session {session_name!r} changed during startup; retry."
                )
            elif exited is not None:
                records.require_unchanged(session_name, previous)
                if previous is None:
                    guidance = (
                        "If you know the original address, restore with "
                        "`WORKDASH_HOST=<original-address> WORKDASH_SESSION_ADDRESS=<original-address> "
                        f"zellij --layout-string 'layout {{}}' attach {session_name}`. "
                        "Remove any conflicting address or socket settings from the Zellij config first. "
                        f"Or delete it with 'zellij delete-session {session_name}' before starting fresh. "
                        if exited
                        else ""
                    )
                    raise RuntimeError(
                        f"Cannot verify the Workdash address of Zellij session {session_name!r}. "
                        f"{guidance}Run 'workdash' from a pane in that session that inherited WORKDASH_HOST."
                    )
                if exited:
                    Zellij._start_detached_dashboard(zellij, session_name, address)
                instance = Zellij()
                instance._attach_dashboard(
                    zellij,
                    session_name,
                    [*command, "options", "--on-force-close", "detach"],
                    None,
                    config=config,
                    restart=lambda: instance._start_dashboard_tui(
                        session_name, address, workdash_command
                    ),
                )
            else:
                records.discard_if_unchanged(session_name, previous)
                Zellij._create_dashboard_session(
                    zellij, session_name, address, workdash_command, config
                )
                command.extend(["options", "--on-force-close", "detach"])
        os.environ["WORKDASH_HOST"] = address
        try:
            os.execvp(zellij, command)
        except OSError as error:
            raise RuntimeError(f"failed to start zellij: {error}") from error
        raise AssertionError("os.execvp returned unexpectedly")

    def start_dashboard_in_session(
        self, session: str, address: str, argv: Sequence[str], config: WorkdashConfig
    ) -> None:
        """Start the dashboard in its own tab without replacing the invoking shell."""
        pane_id = self._start_dashboard_tui(
            session,
            address,
            _build_direct_workdash_command(["--persistent-pane", *argv]),
        )
        self.restore_dashboard_layout(session, pane_id, config=config)

    def restore_dashboard_layout(
        self,
        session: str,
        pane_id: str | None,
        *,
        config: WorkdashConfig | None = None,
    ) -> None:
        """Restore the visible dashboard without replacing either live pane."""
        self._repair_dashboard_layout(session, pane_id, config=config)

    @staticmethod
    def list_workdash_sessions() -> list[str]:
        zellij = _resolve_zellij_binary()
        try:
            completed = subprocess.run(
                [zellij, "list-sessions", "--no-formatting"],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            if "no active zellij sessions found" in details.lower():
                return []
            raise RuntimeError(
                f"Failed to list Zellij sessions: {details or error.returncode}"
            ) from error

        from .control.session import is_workdash_session_name

        sessions = []
        for line in completed.stdout.splitlines():
            if "(EXITED" in line:
                continue
            session_name = line.split(" [Created ", maxsplit=1)[0].strip()
            if is_workdash_session_name(session_name):
                sessions.append(session_name)
        return sessions

    @staticmethod
    def load_zellij_panes(session: str) -> list[dict[str, object]]:
        """List a session's panes, retrying briefly while Zellij answers unusably."""

        for attempt in range(1, _ZELLIJ_PANE_READ_ATTEMPTS + 1):
            try:
                return _read_zellij_panes(session)
            except RuntimeError:
                if attempt == _ZELLIJ_PANE_READ_ATTEMPTS:
                    raise
                time.sleep(_ZELLIJ_PANE_READ_RETRY_SECONDS)
        raise AssertionError("unreachable: retry loop exited without return or raise")

    def list_workdash_panes(self, session: str) -> list[dict[str, object]]:
        """List terminal panes, including exited and held panes."""
        return _terminal_zellij_panes(self.load_zellij_panes(session))

    @contextmanager
    def zellij_fullscreen_pane(self) -> Iterator[None]:
        """Fill the surrounding Zellij pane while the block runs and restore its size afterwards.

        Restores the pane only while it still fills the tab, so a pane the user sized
        back during the block is left alone. Leaves the pane untouched when the caller
        is not inside a Zellij pane, is already fullscreen, cannot have its pane state
        read, or when filling the pane fails.
        """
        session = os.environ.get("ZELLIJ_SESSION_NAME", "").strip()
        pane_id = os.environ.get("ZELLIJ_PANE_ID", "").strip()
        pane = self._find_zellij_pane(session, pane_id) if session and pane_id else None
        if pane is None or pane.get("is_fullscreen"):
            yield
            return

        def toggle_fullscreen() -> None:
            zellij = _resolve_zellij_binary()
            try:
                subprocess.run(
                    [zellij, "--session", session, "action", "toggle-fullscreen", "-p", pane_id],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as error:
                details = (error.stderr or "").strip() or (error.stdout or "").strip()
                raise RuntimeError(
                    f"Failed to toggle fullscreen for Zellij pane {pane_id} in {session}: "
                    f"{details or error.returncode}"
                ) from error

        try:
            toggle_fullscreen()
        except RuntimeError:
            yield
            return

        try:
            yield
        finally:
            with suppress(RuntimeError):
                pane = self._find_zellij_pane(session, pane_id)
                if pane is not None and pane.get("is_fullscreen"):
                    toggle_fullscreen()

    @staticmethod
    def dump_zellij_pane(session: str, pane_id: str, *, full: bool = False) -> str:
        """Dump a Zellij pane viewport or scrollback."""

        zellij = _resolve_zellij_binary()
        command = [zellij, "--session", session, "action", "dump-screen", "--pane-id", pane_id]
        if full:
            command.append("--full")
        try:
            completed = subprocess.run(command, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            raise RuntimeError(
                f"Failed to dump Zellij pane {pane_id} in {session}: {details or error.returncode}"
            ) from error
        return completed.stdout

    def send_zellij_pane_input(
        self, session: str, pane_id: str, data: str, *, raw: bool = False
    ) -> None:
        """Send characters to a Zellij pane, optionally followed by Enter."""

        zellij = _resolve_zellij_binary()
        try:
            subprocess.run(
                [
                    zellij,
                    "--session",
                    session,
                    "action",
                    "write-chars",
                    "--pane-id",
                    pane_id,
                    "--",
                    data,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            if not raw:
                self.press_zellij_pane_enter(session, pane_id)
        except subprocess.CalledProcessError as error:
            raise _pane_input_error(session, pane_id, error) from error

    @staticmethod
    def press_zellij_pane_enter(session: str, pane_id: str) -> None:
        """Submit whatever the pane's input line already holds."""

        try:
            subprocess.run(
                [
                    _resolve_zellij_binary(),
                    "--session",
                    session,
                    "action",
                    "send-keys",
                    "--pane-id",
                    pane_id,
                    "Enter",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            raise _pane_input_error(session, pane_id, error) from error

    def launch_pane(
        self,
        repo_path: str,
        command: list[str],
        *,
        context: str,
        work_action: str,
        zellij_session: str | None = None,
        group: str | None = None,
    ) -> ZellijPaneLaunch:
        target_session = (zellij_session or "").strip()
        if not target_session and not os.getenv("ZELLIJ", "").strip():
            raise RuntimeError(
                f"{context}: terminal-backed work actions require an active Zellij session. "
                "Start workdash normally, or run it inside Zellij."
            )
        pane_title = _zellij_pane_name_for_work_action(work_action, repo_path)
        pane_id = self._launch_work_pane(
            command,
            context=context,
            session=target_session,
            cwd=repo_path,
            name=pane_title,
            group=group,
            checked_executable=command[0] if work_action in {"terminal", "diff", "edit"} else None,
        )
        return ZellijPaneLaunch(
            session=target_session or None,
            pane_id=pane_id,
            pane_title=pane_title,
            cwd=repo_path,
        )

    def launch_pane_and_wait(
        self,
        repo_path: str,
        command: list[str],
        *,
        context: str,
        work_action: str,
        zellij_session: str | None,
        group: str | None,
        pane_callback: Callable[[str | None], None] | None = None,
    ) -> str:
        """Run a command in a new Zellij pane, wait for it to exit, and return the pane ID."""
        target_session = (zellij_session or "").strip()
        if not target_session:
            raise RuntimeError(f"{context}: running an agent in a pane requires a Zellij session.")
        return self._launch_work_pane(
            command,
            context=context,
            session=target_session,
            cwd=repo_path,
            name=_zellij_pane_name_for_work_action(work_action, repo_path),
            group=group,
            blocking=True,
            pane_callback=pane_callback,
        )

    @staticmethod
    def focus_zellij_pane(session: str, pane_id: str) -> None:
        """Focus a Zellij pane by its ID using zellij action focus-pane-id.

        :param session: Zellij session name
        :param pane_id: Pane ID to focus
        :raises RuntimeError: If the focus command fails
        """
        zellij = _resolve_zellij_binary()
        try:
            subprocess.run(
                [
                    zellij,
                    "--session",
                    session,
                    "action",
                    "focus-pane-id",
                    pane_id,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            raise RuntimeError(
                f"Failed to focus Zellij pane {pane_id} in {session}: {details or error.returncode}"
            ) from error

    @staticmethod
    def close_zellij_pane(session: str, pane_id: str) -> None:
        """Close a Zellij pane by its ID using zellij action close-pane.

        :param session: Zellij session name
        :param pane_id: Pane ID to close
        :raises RuntimeError: If the close command fails
        """
        zellij = _resolve_zellij_binary()
        try:
            subprocess.run(
                [
                    zellij,
                    "--session",
                    session,
                    "action",
                    "close-pane",
                    "-p",
                    pane_id,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            raise RuntimeError(
                f"Failed to close Zellij pane {pane_id} in {session}: {details or error.returncode}"
            ) from error

    @contextmanager
    def prepare_dashboard_session(self, session: str) -> Iterator[None]:
        """Restore a missing plugin after attachment without delaying the dashboard."""
        stopped = threading.Event()

        def load() -> None:
            try:
                self._load_missing_workdash_plugin(session, stopped=stopped)
            except RuntimeError as error:
                logger.error("%s", error)

        worker = threading.Thread(target=load, daemon=True)
        worker.start()
        try:
            yield
        finally:
            stopped.set()
            worker.join()

    def move_live_panes_to_group_tab(
        self,
        session: str,
        pane_ids: Sequence[object],
        group: str,
        *,
        context: str,
        include_held: bool = False,
    ) -> dict[str, object]:
        """Move existing panes into a named tab without restarting them."""

        return self._move_live_panes_to_group_tab(
            session, pane_ids, group, context=context, include_held=include_held
        )

    def _move_live_panes_to_group_tab(
        self,
        session: str,
        pane_ids: Sequence[object],
        group: str,
        *,
        context: str,
        include_held: bool = False,
        before_dispatch: Callable[[], None] | None = None,
        target_tab_id: str | None = None,
    ) -> dict[str, object]:
        if not session:
            raise RuntimeError(f"{context}: moving panes requires a selected Zellij session.")
        if not group:
            raise RuntimeError(f"{context}: moving panes requires a target tab name.")

        requested = [_format_zellij_pane_id(pane_id) for pane_id in pane_ids]
        if not requested or any(pane_id is None for pane_id in requested):
            raise RuntimeError(f"{context}: moving panes requires at least one valid pane id.")
        requested = [pane_id for pane_id in requested if pane_id is not None]

        def movable(pane: dict[str, object]) -> bool:
            if pane.get("is_plugin") is True:
                return pane.get("exited") is not True
            return is_live_zellij_pane(pane) or (include_held and pane.get("is_held") is True)

        panes = self.load_zellij_panes(session)
        source_panes: list[dict[str, object]] = []
        for pane_id in requested:
            pane = find_zellij_pane(panes, pane_id)
            if pane is None or not movable(pane):
                raise RuntimeError(f"{context}: pane {pane_id} is not a live pane.")
            source_panes.append(pane)

        plugin_path = _workdash_plugin_path(context)
        plugin = _find_workdash_plugin(panes, plugin_path)
        if plugin is None:
            raise RuntimeError(
                f"{context}: missing required Zellij workdash plugin in session {session!r}. "
                "Select the dashboard tab, press Space there, and retry. If the plugin is "
                "still missing, restart Workdash, select the dashboard tab, and press Space there."
            )
        if target_tab_id is None:
            target_tab_id = self._group_tab_id(
                _resolve_zellij_binary(), session, group, context=context
            )
        assert target_tab_id is not None
        result = {"pane_ids": requested, "tab_name": group, "tab_id": target_tab_id}
        if all(str(pane.get("tab_id")) == target_tab_id for pane in source_panes):
            return result

        rejection = self._move_panes_with_workdash_plugin(
            session,
            requested,
            target_tab_id,
            plugin_id=f"plugin_{plugin['id']}",
            context=context,
            before_dispatch=before_dispatch,
        )
        if rejection == "target_missing":
            raise RuntimeError(f"{context}: target tab {group!r} no longer exists.")
        if rejection == "target_diverged":
            raise RuntimeError(
                f"{context}: cannot move panes to tab {group!r}: Zellij tab ID differs "
                "from its position; panes were not moved."
            )
        if rejection is not None:
            raise RuntimeError(
                f"{context}: the Zellij workdash plugin refused the move: {rejection}"
            )

        # The plugin reports the instruction result; verify the move actually happened.
        deadline = time.monotonic() + _MOVE_PANES_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            panes = self.load_zellij_panes(session)
            moved = [find_zellij_pane(panes, pane_id) for pane_id in requested]
            moved_panes = [pane for pane in moved if pane is not None and movable(pane)]
            if len(moved_panes) != len(requested):
                raise RuntimeError(f"{context}: a pane disappeared while Workdash was moving it.")
            if all(str(pane.get("tab_id")) == target_tab_id for pane in moved_panes):
                return result
            time.sleep(_MOVE_PANES_POLL_SECONDS)

        raise RuntimeError(
            f"{context}: the workdash plugin reported the move, but panes were not moved "
            f"to tab {group!r}."
        )

    def _load_missing_workdash_plugin(self, session: str, *, stopped: threading.Event) -> None:
        context = f"Failed to restart Workdash for {session!r}"
        path = _workdash_plugin_path(context)
        while not stopped.is_set():
            try:
                panes = _read_zellij_panes(session)
            except RuntimeError:
                stopped.wait(0.5)
            else:
                break
        else:
            return
        if _find_workdash_plugin(panes, path) is not None:
            return
        dashboard_pane_id = os.environ.get("ZELLIJ_PANE_ID")
        prefix = [_resolve_zellij_binary(), "--session", session, "action"]
        while not stopped.wait(0.5):
            try:
                current_tab = _run_launch_command(
                    [*prefix, "current-tab-info", "--json"],
                    context=context,
                    timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                )
            except RuntimeError as error:
                if not str(error).endswith("No active tab found for current client"):
                    raise
                tabs = _run_launch_command(
                    [*prefix, "list-tabs", "--json"],
                    context=context,
                    timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                )
                # With no last-input client, Zellij launches for the lowest attached client ID.
                _, active_tab = min(
                    (
                        (client, tab["tab_id"])
                        for tab in json.loads(tabs.stdout)
                        for client in tab["other_focused_clients"]
                    ),
                    default=(0, None),
                )
                if active_tab is None:
                    continue
            else:
                active_tab = json.loads(current_tab.stdout)["tab_id"]

            panes = _read_zellij_panes(session)
            dashboard_pane = find_zellij_pane(panes, dashboard_pane_id)
            if dashboard_pane is None or dashboard_pane.get("tab_id") is None:
                raise RuntimeError(
                    f"{context}: cannot load the Zellij workdash plugin without the dashboard pane's "
                    f"tab (ZELLIJ_PANE_ID={dashboard_pane_id!r})."
                )
            # Zellij 0.46.1 launches plugins in the client's tab even with --tab-id.
            if active_tab != dashboard_pane["tab_id"] or stopped.is_set():
                continue
            result = _run_launch_command(
                [*prefix, "launch-plugin", "--floating", "--no-focus", path.as_uri()],
                context=f"{context}: failed to load the Zellij workdash plugin",
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )
            pane_id = result.stdout.strip()
            if not pane_id:
                # Zellij can return success without launching if the last client detached.
                continue
            if not re.fullmatch(r"plugin_\d+", pane_id):
                raise RuntimeError(
                    f"{context}: the Zellij workdash plugin did not start: {pane_id}"
                )
            panes = _read_zellij_panes(session)
            plugin = find_zellij_pane(panes, pane_id)
            if plugin is None:
                continue
            dashboard_pane = find_zellij_pane(panes, dashboard_pane_id)
            if dashboard_pane is not None and plugin.get("tab_id") == dashboard_pane["tab_id"]:
                return
            _run_launch_command(
                [*prefix, "close-pane", "-p", pane_id],
                context=f"{context}: failed to remove workdash plugin {pane_id} from the wrong tab",
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )

    def _move_panes_with_workdash_plugin(
        self,
        session: str,
        pane_ids: list[str],
        target_tab_id: str,
        *,
        plugin_id: str,
        context: str,
        before_dispatch: Callable[[], None] | None = None,
    ) -> str | None:
        payload = {
            "command": "move_panes",
            "pane_ids": pane_ids,
            "target_tab_id": int(target_tab_id),
        }
        # A named broadcast cannot launch a replacement if the permission pane closes.
        command = [
            _resolve_zellij_binary(),
            "--session",
            session,
            "pipe",
            "--name",
            f"workdash:{plugin_id}",
            "--",
            json.dumps(payload) + "\n",
        ]
        deadline = time.monotonic() + _WORKDASH_PLUGIN_TIMEOUT_SECONDS
        permission_timeout = (
            f"{context}: timed out waiting for the Zellij workdash plugin. "
            "Select the dashboard tab, press Space there, approve the prompt, "
            "and retry the move."
        )
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    panes = _read_zellij_panes(session, timeout=remaining)
                except RuntimeError as error:
                    if not isinstance(error.__cause__, subprocess.TimeoutExpired):
                        raise
                    raise RuntimeError(permission_timeout) from error
                if find_zellij_pane(panes, plugin_id) is None:
                    raise RuntimeError(
                        f"{context}: the Zellij workdash plugin closed before permission was "
                        "approved. Quit the dashboard, leave its terminal attached, and restart "
                        "Workdash from outside Zellij in another terminal. Select the dashboard "
                        "tab, press Space there, and approve the prompt."
                    )
                if before_dispatch is not None:
                    before_dispatch()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    continue
                result = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=remaining,
                )
                if result.stdout:
                    break
                # Zellij completes the pipe without running the move while permission is pending.
                time.sleep(min(_ZELLIJ_PANE_POLL_SECONDS, max(0, deadline - time.monotonic())))
            else:
                raise RuntimeError(permission_timeout)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(
                f"{context}: timed out waiting for the Zellij workdash plugin. "
                "Check whether the panes moved before retrying."
            ) from error
        except subprocess.CalledProcessError as error:
            details = error.stderr.strip() or error.stdout.strip() or str(error.returncode)
            raise RuntimeError(
                f"{context}: the Zellij workdash plugin command failed: {details}"
            ) from error
        except OSError as error:
            raise RuntimeError(
                f"{context}: failed to run the Zellij workdash plugin: {error}"
            ) from error

        invalid_response = f"{context}: the Zellij workdash plugin gave an invalid response."
        line, newline, trailing = result.stdout.partition("\n")
        if not newline or trailing:
            raise RuntimeError(invalid_response)
        try:
            response = json.loads(line)
        except json.JSONDecodeError as error:
            raise RuntimeError(invalid_response) from error
        if not isinstance(response, dict) or type(response.get("ok")) is not bool:
            raise RuntimeError(invalid_response)
        if response["ok"]:
            return None
        rejection = response.get("error")
        if not isinstance(rejection, str):
            raise RuntimeError(invalid_response)
        return rejection

    @staticmethod
    def _verify_session_instance(
        zellij: str, session_name: str, address: str, session_id: str
    ) -> None:
        try:
            # An explicit --session would route by name instead of checking the instance ID.
            subprocess.run(
                [zellij, "action", "list-tabs"],
                env={
                    **os.environ,
                    "ZELLIJ_SESSION_NAME": session_name,
                    "ZELLIJ_SESSION_ID": session_id,
                },
                check=True,
                capture_output=True,
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(_different_session_instance(address, session_name)) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(
                f"Cannot verify the Zellij session instance for {session_name!r} at {address}: {error}"
            ) from error

    @staticmethod
    def _create_dashboard_session(
        zellij: str,
        session_name: str,
        address: str,
        workdash_command: list[str],
        config: WorkdashConfig,
    ) -> None:
        try:
            layout = _zellij_startup_layout(
                workdash_command,
                session_name=session_name,
                agent_command=config.code_agent_launch_command_tokens(config.conversational_agent),
                workdir=config.workdir,
            )
            Zellij._start_detached_dashboard(zellij, session_name, address, layout=layout)
        except OSError as error:
            raise RuntimeError(f"Failed to start Workdash for {session_name!r}: {error}") from error

    def _start_dashboard_tui(
        self,
        session: str,
        address: str,
        command: list[str],
    ) -> str:
        panes = self.load_zellij_panes(session)
        if _dashboard_session_at(address, session) is not None:
            raise RuntimeError(f"A Workdash dashboard started in {session!r}; retry.")
        original_tab = _original_dashboard_tab(panes)
        tab = _named_dashboard_tab(panes, original_tab)
        if tab is None:
            tab = original_tab
        if tab is not None and _has_protected_tiled_work(panes, tab):
            raise RuntimeError(
                "the dashboard tab contains protected tiled work; leaving it unchanged"
            )
        prefix = [_resolve_zellij_binary(), "--session", session, "action"]
        placement = (
            ["new-tab", "--layout-string", _DASHBOARD_NEW_TAB_LAYOUT]
            if tab is None
            else ["new-pane", "--tab-id", str(tab), "--name", "workdash tui"]
        )

        # Zellij saves pane commands; only the private auth file path may appear in argv.
        with tempfile.TemporaryDirectory(prefix="workdash-auth-") as directory:
            auth_path = Path(directory) / "github"
            fd = os.open(auth_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as auth:
                auth.write(f"unset {' '.join(_DASHBOARD_AUTH_KEYS)}\n")
                auth.write(f"export {_DASHBOARD_AUTH_HANDOFF}=1\n")
                # Use the same tool lookup as the command that passed preflight.
                for key in (*_DASHBOARD_AUTH_KEYS, "PATH"):
                    if key in os.environ:
                        auth.write(f"export {key}={shlex.quote(os.environ[key])}\n")
                # Preserve gh's profile without changing the TUI's XDG or home settings.
                profile = os.environ.get("GH_CONFIG_DIR") or (
                    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "gh"
                )
                auth.write(f"export GH_CONFIG_DIR={shlex.quote(os.path.abspath(profile))}\n")
            # Keep a failed pane's output available until the launcher can report it.
            pane_id = _launch_zellij_command(
                [*prefix, *placement, "--no-focus"],
                [
                    "env",
                    f"WORKDASH_HOST={address}",
                    "/bin/sh",
                    "-c",
                    _DASHBOARD_TUI_SCRIPT,
                    _DASHBOARD_TUI_ROLE,
                    str(auth_path),
                    *command,
                ],
                context="Failed to start dashboard in Zellij",
                wrapper_name=_DASHBOARD_TUI_ROLE,
                # Retrying new-tab could leave a second tab behind.
                attempts=1 if tab is None else _ZELLIJ_PANE_LAUNCH_ATTEMPTS,
            )
            if pane_id is None:
                raise RuntimeError("Failed to start dashboard in Zellij: the pane never ran")

            deadline = time.monotonic() + _DASHBOARD_READY_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                if dashboard := _dashboard_session_at(address, session):
                    if _format_zellij_pane_id(dashboard.get("pane_id")) != pane_id:
                        raise RuntimeError(f"Another dashboard started in {session!r}; retry.")
                    require_session_address(session, address, dashboard["primary_address"])
                    return pane_id
                pane = find_zellij_pane(_read_zellij_panes(session), pane_id)
                if pane is None or not is_live_zellij_pane(pane):
                    details = ""
                    if pane is not None:
                        with suppress(RuntimeError, OSError):
                            details = _run_launch_command(
                                [*prefix, "dump-screen", "--full", "--pane-id", pane_id],
                                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                            ).stdout.strip()
                        if details and pane.get("exited") is True:
                            with suppress(RuntimeError, OSError):
                                self.close_zellij_pane(session, pane_id)
                        elif not details:
                            details = f"Inspect Zellij pane {pane_id} in session {session!r}."
                    raise RuntimeError(
                        f"The dashboard pane exited before serving.\n{details}".rstrip()
                    )
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
            raise RuntimeError(
                f"The dashboard at {address} may still be starting. "
                "Its pane was left open; check it before retrying."
            )

    def _repair_dashboard_layout(
        self,
        session: str,
        pane_id: str | None,
        *,
        config: WorkdashConfig | None = None,
        focus_client: str | None = None,
        returning: bool = False,
    ) -> None:
        pane_id = _format_zellij_pane_id(pane_id)
        try:
            if pane_id is None:
                raise RuntimeError("the running dashboard did not report its TUI pane ID")
            if not returning:
                # An in-session command cannot tell which client invoked it.
                clients = self._dashboard_clients(_resolve_zellij_binary(), session)
                focus_client = next(iter(clients)) if len(clients) == 1 else None
            self._restore_dashboard_split(session, pane_id, config, focus_client=focus_client)
        except (OSError, RuntimeError, ValueError) as error:
            print(
                f"Warning: Failed to restore dashboard layout: {error}", file=sys.stderr, flush=True
            )
        if focus_client is not None and pane_id is not None:
            if returning:
                self._focus_dashboard(session, pane_id, focus_client, cycle=True)
            else:
                with suppress(RuntimeError):
                    self._focus_dashboard(session, pane_id, focus_client)

    def _restore_dashboard_split(
        self,
        session: str,
        tui_id: str,
        config: WorkdashConfig | None,
        *,
        focus_client: str | None,
    ) -> None:
        zellij = _resolve_zellij_binary()
        prefix = [zellij, "--session", session, "action"]

        panes = self.load_zellij_panes(session)
        tui = find_zellij_pane(panes, tui_id)
        if tui is None or not is_live_zellij_pane(tui):
            raise RuntimeError(f"TUI pane {tui_id} is not live")
        destination = _named_dashboard_tab(panes, tui.get("tab_id"))
        in_original_tab = _original_dashboard_tab(panes, tui=tui) is not None
        live = [p for p in panes if p is not tui and is_live_zellij_pane(p)]
        assistants = [
            p
            for p in live
            if _pane_launch_role(p.get("terminal_command")) == _DASHBOARD_ASSISTANT_ROLE
        ]
        if len(assistants) > 1:
            raise RuntimeError(
                "could not identify the dashboard assistant safely; its panes were left open"
            )
        assistant = next(iter(assistants), None)
        if assistant is None:
            source = tui.get("tab_id")
            legacy = [
                p for p in live if p.get("tab_id") is not None and _is_legacy_dashboard_assistant(p)
            ]
            if (
                tui.get("tab_name") != "dashboard"
                and not in_original_tab
                and any(p["tab_id"] == source for p in legacy)
            ):
                raise RuntimeError(
                    "could not identify the assistant outside the dashboard tab; its layout was left unchanged"
                )
            # Away from the dashboard, only the original title corroborates a move.
            identified = [
                p for p in legacy if p["tab_id"] == source or p.get("title") == "workdash agent"
            ]
            if legacy and len(identified) != 1:
                raise RuntimeError(
                    "could not identify the legacy assistant safely; existing panes were left open"
                )
            assistant = next(iter(identified), None)
        assistant_id = _format_zellij_pane_id(assistant["id"]) if assistant else None
        # The launch role can identify an exited assistant even after a pane rename.
        paired = assistant or next(
            (
                p
                for p in _terminal_zellij_panes(panes)
                if p.get("tab_id") == tui.get("tab_id")
                and p.get("exited") is True
                and _pane_launch_role(p.get("terminal_command")) == _DASHBOARD_ASSISTANT_ROLE
            ),
            None,
        )
        rename_dashboard = destination is None and in_original_tab

        def has_sole_client() -> bool:
            return focus_client is not None and self._dashboard_clients(zellij, session).keys() == {
                focus_client
            }

        for pane in _terminal_zellij_panes(panes):
            if (
                (
                    pane.get("tab_name") == "dashboard"
                    or (rename_dashboard and pane.get("tab_id") == tui.get("tab_id"))
                )
                and (pane.get("title") in {"workdash tui", "workdash assistant"} or pane is paired)
                and pane.get("exited") is True
            ):
                if not has_sole_client():
                    print(
                        "Warning: Dashboard cleanup deferred: reopen with only one terminal attached to close exited dashboard panes.",
                        file=sys.stderr,
                        flush=True,
                    )
                    break
                if not pane.get("is_floating") and _has_protected_tiled_work(
                    panes, pane.get("tab_id")
                ):
                    print(
                        "Warning: Dashboard cleanup deferred: closing an exited tiled pane would resize protected work.",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                self.close_zellij_pane(session, f"terminal_{pane['id']}")

        def require_sole_client() -> None:
            if not has_sole_client():
                raise RuntimeError(
                    "Dashboard cleanup deferred: reopen with only one terminal attached to move panes between tabs."
                )

        def move_to_dashboard(pane: dict[str, object], pane_id: str, role: str) -> None:
            require_sole_client()
            if not pane.get("is_floating") and _has_protected_tiled_work(panes, pane.get("tab_id")):
                raise RuntimeError(f"moving the dashboard {role} would resize protected work")
            self._wait_for_plugin_pane(session, tui_id, focus_client, require_sole_client)
            self._move_live_panes_to_group_tab(
                session,
                [pane_id],
                "dashboard",
                context=f"Failed to move the dashboard {role}",
                before_dispatch=require_sole_client,
            )

        if tui.get("tab_name") != "dashboard":
            if rename_dashboard:
                _run_launch_command(
                    [*prefix, "rename-tab", "--tab-id", str(tui["tab_id"]), "dashboard"],
                    context="Zellij rename-tab",
                    timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                )
            else:
                move_to_dashboard(tui, tui_id, "TUI")
        tab_id, remaining = self._clean_dashboard_tab(
            session, tui_id, assistant_id, focus_client, require_sole_client
        )

        # Keep the source tab occupied during cleanup: closing it can shift the user tab's position.
        if assistant_id and assistant and assistant.get("tab_id") != tab_id:
            if remaining:
                raise RuntimeError(
                    "cannot restore the dashboard assistant while other panes remain"
                )
            move_to_dashboard(assistant, assistant_id, "assistant")
        self._restore_dashboard_geometry(
            session,
            prefix,
            tab_id,
            tui_id,
            assistant_id,
            remaining,
            config,
            focus_client=focus_client,
        )

    def _clean_dashboard_tab(
        self,
        session: str,
        tui_id: str,
        assistant_id: str | None,
        focus_client: str | None,
        require_sole_client: Callable[[], None],
    ) -> tuple[object, list[dict[str, object]]]:
        panes = self.load_zellij_panes(session)
        tui = find_zellij_pane(panes, tui_id)
        if tui is None or tui.get("tab_id") is None:
            raise RuntimeError(f"cannot find the tab for TUI pane {tui_id}")
        tab_id = tui["tab_id"]
        plugin = _find_workdash_plugin(panes)
        candidates = [
            (f"plugin_{p['id']}" if p["is_plugin"] else f"terminal_{p['id']}", p)
            for p in panes
            if p.get("tab_id") == tab_id
            and p is not plugin
            and (
                is_live_zellij_pane(p)
                or (not p["is_plugin"] and p.get("is_held") is True)
                or (
                    p["is_plugin"]
                    and p.get("is_selectable") is not False
                    and p.get("plugin_url") not in _ZELLIJ_TAB_CHROME
                )
            )
        ]
        inventory = [(pid, p) for pid, p in candidates if pid not in {tui_id, assistant_id}]
        grouped = {pid for pid, p in inventory if _is_protected_work_pane(p)}
        if grouped:
            print(
                "Warning: Dashboard cleanup deferred: Workdash work group panes stay in the dashboard tab.",
                file=sys.stderr,
                flush=True,
            )
        grouped_tiled = any(pid in grouped and not p.get("is_floating") for pid, p in inventory)
        movable = {
            pid
            for pid, p in inventory
            if pid not in grouped and (not grouped_tiled or p.get("is_floating"))
        }
        if movable:

            def owned_user_tab() -> str | None:
                user_panes = [
                    p for p in self.load_zellij_panes(session) if p.get("tab_name") == "user"
                ]
                user_tabs = {p["tab_id"] for p in user_panes}
                if any(_is_protected_work_pane(p) for p in user_panes):
                    raise RuntimeError("the `user` tab may contain a Workdash work group")
                if user_tabs and (
                    len(user_tabs) != 1 or not user_tabs <= _owned_tab_ids(user_panes, session)
                ):
                    raise RuntimeError(
                        "cannot safely reuse the `user` tab: ownership is unconfirmed; "
                        "rename it before retrying"
                    )
                return str(user_tabs.pop()) if user_tabs else None

            try:
                require_sole_client()
                self._wait_for_plugin_pane(session, tui_id, focus_client, require_sole_client)
                user_tab = owned_user_tab()
                require_sole_client()
                if user_tab is None:
                    user_tab = self._new_group_tab(
                        _resolve_zellij_binary(),
                        session,
                        "user",
                        context="Failed to create the user tab",
                        marked=True,
                    )

                def require_owned_target() -> None:
                    require_sole_client()
                    if owned_user_tab() != user_tab:
                        raise RuntimeError("the selected `user` tab is no longer uniquely owned")

                self._move_live_panes_to_group_tab(
                    session,
                    [pid for pid, _ in inventory if pid in movable],
                    "user",
                    context="Failed to move extra panes",
                    include_held=True,
                    before_dispatch=require_owned_target,
                    target_tab_id=user_tab,
                )
                return tab_id, [p for pid, p in inventory if pid not in movable]
            except RuntimeError as error:
                print(f"Warning: Dashboard cleanup skipped: {error}", file=sys.stderr, flush=True)
        return tab_id, [p for _, p in inventory]

    def _wait_for_plugin_pane(
        self,
        session: str,
        tui_id: str,
        focus_client: str | None,
        require_sole_client: Callable[[], None],
    ) -> None:
        if _find_workdash_plugin(self.load_zellij_panes(session)) is not None:
            return
        if focus_client is not None:
            self._focus_dashboard(session, tui_id, focus_client)
        deadline = time.monotonic() + _ZELLIJ_LAYOUT_READY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            require_sole_client()
            if _find_workdash_plugin(self.load_zellij_panes(session)) is not None:
                return
            time.sleep(_ZELLIJ_PANE_POLL_SECONDS)
        raise RuntimeError(
            "the Workdash plugin did not start; press q to quit the dashboard and leave Zellij attached. "
            "Reopen Workdash at the same address from another terminal outside Zellij, then select "
            "the dashboard tab, press Space, and approve the prompt."
        )

    def _restore_dashboard_geometry(
        self,
        session: str,
        prefix: list[str],
        tab_id: object,
        tui_id: str,
        assistant_id: str | None,
        remaining: list[dict[str, object]],
        config: WorkdashConfig | None,
        *,
        focus_client: str | None,
    ) -> None:
        def action(*args: str) -> None:
            _run_launch_command(
                [*prefix, *args],
                context=f"Zellij {args[0]}",
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )

        panes = self.load_zellij_panes(session)
        for pid in (tui_id, assistant_id):
            pane = find_zellij_pane(panes, pid)
            if pane and pane.get("tab_id") == tab_id and pane.get("is_fullscreen"):
                action("toggle-fullscreen", "--pane-id", pid)
                panes = self.load_zellij_panes(session)
        if remaining and (
            any(not p.get("is_floating") for p in remaining)
            or (
                assistant_id is not None
                and (find_zellij_pane(panes, assistant_id) or {}).get("tab_id") != tab_id
            )
        ):
            if assistant_id is None:
                raise RuntimeError(
                    "cannot restore the dashboard assistant while other tiled panes remain"
                )
            # Never rearrange other tiled panes if they could not be moved.
            return
        for pid in (tui_id, assistant_id):
            pane = find_zellij_pane(panes, pid)
            if pane and pane.get("is_floating"):
                action("toggle-pane-embed-or-floating", "--pane-id", pid)
                panes = self.load_zellij_panes(session)
        if assistant_id is None:
            assistant_id = self._launch_dashboard_assistant(
                session,
                prefix,
                tab_id,
                tui_id,
                config,
                focus_client=focus_client if remaining else None,
            )
            panes = self.load_zellij_panes(session)
            if (pane := find_zellij_pane(panes, assistant_id)) and pane.get("is_held"):
                raise RuntimeError(
                    "the dashboard assistant exited during restoration; see its pane"
                )

        if not self._has_dashboard_split(panes, tui_id, assistant_id):
            try:
                action("apply-tiled-swap-layout", "--tab-id", str(tab_id), _DASHBOARD_SPLIT_LAYOUT)
            except RuntimeError as error:
                if "Tiled swap layout not found or incompatible" not in str(error):
                    raise
                # Zellij 0.46.1 cannot target a layout override by tab ID. Re-embedding
                # stays pane-targeted, but on a wide legacy tab it can split sideways.
                action("toggle-pane-embed-or-floating", "--pane-id", assistant_id)
                action("toggle-pane-embed-or-floating", "--pane-id", assistant_id)
            panes = self.load_zellij_panes(session)
            top = find_zellij_pane(panes, tui_id)
            bottom = find_zellij_pane(panes, assistant_id)
            if top and bottom and top["pane_y"] > bottom["pane_y"]:
                action("move-pane", "up", "--pane-id", tui_id)
                panes = self.load_zellij_panes(session)
        if not self._has_dashboard_split(panes, tui_id, assistant_id):
            raise RuntimeError("Zellij could not put the TUI above the assistant")

    def _launch_dashboard_assistant(
        self,
        session: str,
        prefix: list[str],
        tab_id: object,
        tui_id: str,
        config: WorkdashConfig | None,
        *,
        focus_client: str | None,
    ) -> str:
        try:
            if config is None:
                from .config import load_config

                config = load_config().require_valid()
            command, workdir = _dashboard_assistant_command(
                config.code_agent_launch_command_tokens(config.conversational_agent),
                config.workdir,
            )
            if focus_client is not None:
                self._focus_dashboard(session, tui_id, focus_client)
            assistant_id = _launch_zellij_command(
                [
                    *prefix,
                    "new-pane",
                    "--tab-id",
                    str(tab_id),
                    "--direction",
                    "down",
                    "--name",
                    "workdash assistant",
                    "--no-focus",
                    "--cwd",
                    workdir,
                ],
                command,
                context="Failed to restore dashboard assistant",
                wrapper_name=_DASHBOARD_ASSISTANT_ROLE,
            )
            if assistant_id is None:
                raise RuntimeError("the pane never ran")
            return assistant_id
        except (OSError, RuntimeError, ValueError) as error:
            raise RuntimeError(f"cannot restore the dashboard assistant: {error}") from error

    @staticmethod
    def _has_dashboard_split(
        panes: list[dict[str, object]], tui_id: str, assistant_id: str
    ) -> bool:
        tui = find_zellij_pane(panes, tui_id)
        assistant = find_zellij_pane(panes, assistant_id)
        return bool(
            tui
            and assistant
            and tui["tab_id"] == assistant["tab_id"]
            and all(
                is_live_zellij_pane(p) and not p["is_floating"] and not p["is_fullscreen"]
                for p in (tui, assistant)
            )
            and tui["pane_x"] == assistant["pane_x"]
            and tui["pane_columns"] == assistant["pane_columns"]
            and tui["pane_y"] + tui["pane_rows"] <= assistant["pane_y"]
        )

    def _focus_dashboard(
        self, session: str, pane_id: str, client_id: str, *, cycle: bool = False
    ) -> None:
        panes = self.load_zellij_panes(session)
        pane = find_zellij_pane(panes, pane_id)
        if pane is None or pane.get("tab_id") is None:
            return
        zellij = _resolve_zellij_binary()
        prefix = [zellij, "--session", session, "action"]
        try:
            if self._dashboard_clients(zellij, session).keys() != {client_id}:
                return
            _run_launch_command(
                [*prefix, "go-to-tab-by-id", str(pane["tab_id"])],
                context="Failed to select dashboard tab",
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )
            if self._dashboard_clients(zellij, session).keys() != {client_id}:
                return
            self.focus_zellij_pane(session, pane_id)
        except RuntimeError as error:
            if not cycle and not str(error).endswith("is already focused"):
                raise

        if not cycle:
            return
        # Pane-ID focus can be ignored before the newly attached client types.
        panes = self.load_zellij_panes(session)
        pane = find_zellij_pane(panes, pane_id)
        if not pane:
            return
        tab_panes = {
            f"{'plugin' if p['is_plugin'] else 'terminal'}_{p['id']}"
            for p in panes
            if p["tab_id"] == pane["tab_id"]
        }
        for _ in tab_panes:
            clients = self._dashboard_clients(zellij, session)
            if clients.keys() != {client_id} or clients[client_id] == pane_id:
                break
            if clients[client_id] not in tab_panes:
                break
            _run_launch_command(
                [*prefix, "focus-next-pane"],
                context="Failed to focus dashboard",
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )

    @staticmethod
    def _start_detached_dashboard(
        zellij: str, session_name: str, address: str, *, layout: str = "layout {}"
    ) -> None:
        _require_unreserved_zellij_config()
        # An inline layout bypasses Zellij's layout directory and its configured default.
        try:
            subprocess.run(
                [zellij, "--layout-string", layout, "attach", "-b", session_name],
                env={
                    **os.environ,
                    "WORKDASH_HOST": address,
                    "WORKDASH_SESSION_ADDRESS": address,
                },
                check=True,
                capture_output=True,
                text=True,
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            raise RuntimeError(
                f"Failed to start Zellij session {session_name!r}: {details or error.returncode}"
            ) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(
                f"Failed to start Zellij session {session_name!r}: {error}"
            ) from error

        # A pane response confirms the detached server has read the layout.
        deadline = time.monotonic() + _ZELLIJ_LAYOUT_READY_TIMEOUT_SECONDS
        last_error: RuntimeError | None = None
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                _read_zellij_panes(session_name, timeout=remaining)
                return
            except RuntimeError as error:
                last_error = error
                time.sleep(max(0, min(deadline - time.monotonic(), _ZELLIJ_PANE_POLL_SECONDS)))
        raise RuntimeError(f"Zellij session {session_name!r} did not become ready.") from last_error

    @staticmethod
    def _dashboard_clients(zellij: str, session: str) -> dict[str, str]:
        result = _run_launch_command(
            [zellij, "--session", session, "action", "list-clients"],
            context="Failed to list Zellij clients",
            timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
        )
        # A pane's command can span multiple lines in the client table.
        return {
            row[0]: row[1]
            for line in result.stdout.splitlines()[1:]
            if len(row := line.split()) >= 2 and row[0].isdigit()
        }

    def _attach_dashboard(
        self,
        zellij: str,
        session: str,
        command: list[str],
        pane_id: str | None,
        *,
        config: WorkdashConfig | None = None,
        restart: Callable[[], str] | None = None,
    ) -> None:
        if restart is None:
            print("Workdash is already running; new options are ignored. Attaching...", flush=True)
        if pane_id is None and restart is None:
            return  # Older dashboards can still be attached without layout repair.

        try:
            existing = self._dashboard_clients(zellij, session)
        except RuntimeError as error:
            if restart is not None:
                raise
            print(f"Warning: {error}", file=sys.stderr, flush=True)
            return
        try:
            client = subprocess.Popen(command)
        except OSError as error:
            raise RuntimeError(
                f"Failed to attach to Zellij session {session!r}: {error}"
            ) from error
        previous = {
            sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGQUIT)
        }
        try:
            try:
                deadline = time.monotonic() + _ZELLIJ_LAYOUT_READY_TIMEOUT_SECONDS
                while time.monotonic() < deadline:
                    attached = self._dashboard_clients(zellij, session)
                    if new_clients := attached.keys() - existing.keys():
                        break
                    if client.poll() is not None:
                        if restart is not None:
                            raise RuntimeError(
                                "The Zellij client exited before the dashboard started."
                            )
                        raise SystemExit(client.wait())
                    time.sleep(0.1)
                else:
                    raise RuntimeError(
                        f"Timed out waiting for a returning Zellij client in {session!r}."
                    )
                if restart is not None:
                    pane_id = restart()
            except (OSError, RuntimeError) as error:
                if restart is not None:
                    client.terminate()
                    client.wait()
                    if isinstance(error, RuntimeError):
                        raise
                    raise RuntimeError(f"Failed to start dashboard in Zellij: {error}") from error
                print(f"Warning: {error}", file=sys.stderr, flush=True)
            else:
                try:
                    # Session-scoped CLI focus addresses the last client that typed.
                    focus_client = (
                        next(iter(attached)) if not existing and len(attached) == 1 else None
                    )
                    if restart is not None:
                        if client.poll() is not None:
                            raise SystemExit(client.wait())
                        attached = self._dashboard_clients(zellij, session)
                        if not new_clients.intersection(attached):
                            raise SystemExit(client.wait())
                        if attached.keys() != {focus_client}:
                            focus_client = None
                    self._repair_dashboard_layout(
                        session,
                        pane_id,
                        config=config,
                        focus_client=focus_client,
                        returning=True,
                    )
                except (OSError, RuntimeError) as error:
                    print(f"Warning: {error}", file=sys.stderr, flush=True)
            raise SystemExit(client.wait())
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def _launch_work_pane(
        self,
        command: list[str],
        *,
        context: str,
        session: str,
        cwd: str,
        name: str,
        group: str | None,
        checked_executable: str | None = None,
        blocking: bool = False,
        pane_callback: Callable[[str | None], None] | None = None,
    ) -> str:
        zellij = _resolve_zellij_binary()
        tab_id = self._group_tab_id(zellij, session, group, context=context, work_group=True)
        pane_id = _launch_zellij_pane(
            command,
            context=context,
            zellij_session=session or None,
            cwd=cwd,
            name=name,
            group_tab_id=tab_id,
            checked_executable=checked_executable,
            blocking=blocking,
            pane_callback=pane_callback,
        )
        if pane_id is None:
            raise RuntimeError(f"{context}: the Zellij pane never ran")
        return pane_id

    def _group_tab_id(
        self,
        zellij: str,
        session: str,
        group: str | None,
        *,
        context: str,
        work_group: bool = False,
    ) -> str | None:
        """Find or create a tab by its serialized name."""
        if group is None:
            return None
        if not session:
            raise RuntimeError(f"{context}: grouping requires a selected Zellij session.")
        alias = _work_group_alias(group) if work_group else None
        tab_name = alias or group
        with _GROUP_TAB_LOCK:
            panes = self.load_zellij_panes(session)
            matches = dict.fromkeys(
                str(p["tab_id"]) for p in panes if p.get("tab_name") == tab_name
            )
            if work_group and len(matches) > 1:
                raise RuntimeError(
                    f"{context}: multiple Zellij tabs named {tab_name!r}; resolve the conflict before retrying."
                )
            if alias is not None:
                guarded_names = {alias}
                if group.startswith(_WORK_GROUP_TAB_PREFIX) or (group == "user" and not matches):
                    # Don't shadow an indistinguishable literal group from an older session.
                    guarded_names.add(group)
                owned_tabs = _owned_tab_ids(panes, session)
                for pane in panes:
                    name = pane.get("tab_name")
                    if name in guarded_names and pane["tab_id"] not in owned_tabs:
                        raise RuntimeError(
                            f"{context}: Zellij tab {name!r} is ambiguous: ownership is unconfirmed; "
                            "rename it before retrying."
                        )
            if matches:
                return next(iter(matches))
            # Older sessions used the literal spelling for either group.
            if (
                work_group
                and group in {"dashboard", _LEGACY_DASHBOARD_GROUP_TAB}
                and any(p.get("tab_name") == _LEGACY_DASHBOARD_GROUP_TAB for p in panes)
            ):
                raise RuntimeError(
                    f"{context}: Zellij tab {_LEGACY_DASHBOARD_GROUP_TAB!r} is ambiguous; "
                    "rename it before retrying."
                )
            return self._new_group_tab(
                zellij,
                session,
                tab_name,
                context=context,
                marked=alias is not None,
            )

    def _new_group_tab(
        self, zellij: str, session: str, group: str, *, context: str, marked: bool = False
    ) -> str:
        prefix = [zellij, "--session", session, "action"]
        token = DashboardRecords().tab_owner_token(session, create=True) if marked else None
        try:
            result = subprocess.run(
                [*prefix, "new-tab", f"--name={group}", "--no-focus"],
                check=True,
                capture_output=True,
                text=True,
            )
            tab_id = result.stdout.strip()
            if not tab_id.isdigit():
                raise RuntimeError(f"{context}: Zellij did not report the new tab ID.")
            if marked:
                starters = [
                    p
                    for p in self.list_workdash_panes(session)
                    if str(p.get("tab_id")) == tab_id and p.get("tab_name") == group
                ]
                if len(starters) != 1 or not token:
                    raise RuntimeError(
                        f"{context}: cannot mark ownership of the new {group!r} tab."
                    )
                # Zellij saves explicit names even when a foreground job replaces the shell command.
                subprocess.run(
                    [
                        *prefix,
                        "rename-pane",
                        "--pane-id",
                        f"terminal_{starters[0]['id']}",
                        _tab_owner_title(group, token),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            return tab_id
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                f"{context}: {error.stderr.strip() or error.stdout.strip()}"
            ) from error

    def _find_zellij_pane(self, session: str, pane_id: str) -> dict[str, object] | None:
        """Return the identified pane's state, or None when it cannot be read."""

        try:
            return find_zellij_pane(self.list_workdash_panes(session), pane_id)
        except RuntimeError:
            return None


zellij = Zellij()
