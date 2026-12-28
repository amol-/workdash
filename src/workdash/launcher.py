"""External launcher helpers."""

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
from typing import Any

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
# Each resize moves the shared border only ~5% of the tab dimension, so
# converging to 50/50 needs a bounded loop rather than a fixed call count.
_GEOMETRY_RESTORE_TIMEOUT_SECONDS = 15.0
_PANE_WRAPPER_NAME = "workdash-pane"
_ITEM_VIEW_WRAPPER_NAME = "workdash-view"
# Terminal control sequences in text captured from a pane or an error message.
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
# Concurrent launches for one group must not each create their own tab.
_GROUP_TAB_LOCK = threading.Lock()
_WORKDASH_PLUGIN_TIMEOUT_SECONDS = 20.0
_MOVE_PANES_TIMEOUT_SECONDS = 20.0
_MOVE_PANES_POLL_SECONDS = 0.2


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
            if built_in_viewer:
                if resolved := shutil.which(executable):
                    executable = command_tokens[0] = os.path.abspath(resolved)
                command_tokens = [
                    "/bin/sh",
                    "-c",
                    '"$@" || { printf "\\nPress Enter to close this pane.\\n"; read -r _; }',
                    _ITEM_VIEW_WRAPPER_NAME,
                    *command_tokens,
                ]
            pane_id = zellij.open_viewer(
                session, [*command_tokens, *arguments], executable=executable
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
    if not isinstance(command, str) or not command.strip():
        return False
    if command.startswith("/bin/sh -c ") and any(
        f" {wrapper} " in command for wrapper in (_PANE_WRAPPER_NAME, _ITEM_VIEW_WRAPPER_NAME)
    ):
        return False
    shells = {"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh"}
    shells.add(os.path.basename(os.environ.get("SHELL", "")))
    return os.path.basename(command.split(maxsplit=1)[0]) in shells


def dashboard_is_running(
    session: str, *, control_address: tuple[str, int], session_id: str
) -> bool:
    """Check whether a dashboard serves the selected address, rejecting ownership conflicts."""

    host, port = control_address
    address = f"{host}:{port}"
    dashboard = _dashboard_session_at(address, session)
    if dashboard is None:
        return False
    reported_id, _, _ = dashboard
    if reported_id != session_id:
        raise RuntimeError(_different_session_instance(address, session))
    return True


def restore_running_dashboard(session: str, address: str, session_id: str) -> None:
    """Restore the dashboard only after verifying its server-reported identity."""
    try:
        dashboard = _dashboard_session_at(address, session)
        if not dashboard or not dashboard[2] or dashboard[0] != session_id:
            raise RuntimeError("Cannot verify the running dashboard pane.")
        Zellij._restore_dashboard_assistant(session, address, dashboard[2])
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Warning: dashboard restoration failed: {error}", flush=True)


def require_session_address(session: str, address: str, original: str | None) -> None:
    """Reject attempts to relaunch a session at a different address."""
    if original is not None and original != address:
        raise RuntimeError(
            f"Zellij session {session!r} already uses Workdash address "
            f"{original}; cannot launch it at {address}."
        )


def _dashboard_session_at(address: str, session: str) -> tuple[str, str | None, str | None] | None:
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
    return session_id, reported["primary_address"], reported.get("pane_id")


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


def _split_agent_assignments(command_tokens: Sequence[str]) -> tuple[list[str], list[str]]:
    rest = list(command_tokens)
    assignments = []
    while rest and re.match(r"[A-Za-z_]\w*=", rest[0]):
        assignments.append(rest.pop(0))
    return assignments, rest


def build_agent_command_line(command_tokens: Sequence[str], prompt: str) -> str:
    """Shell line running an agent; leading NAME=value tokens become environment assignments."""
    assignments, rest = _split_agent_assignments(command_tokens)
    quoted = []
    for assignment in assignments:
        name, value = assignment.split("=", 1)
        quoted.append(f"{name}={shlex.quote(value)}")
    return " ".join([*quoted, shlex.join([*rest, prompt])])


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
    # Strip the template's trailing newline: KDL strings cannot hold raw newlines.
    prompt = render_prompt(
        "conversational_agent.txt",
        skill_path=Path(workdir).expanduser() / ".agents/skills/workdash-control/SKILL.md",
    ).strip()
    agent = build_agent_command_line(agent_command, prompt)
    plugin = _quote_kdl_string(_workdash_plugin_path("Failed to start Workdash").as_uri())
    return (
        f"session_name {_quote_kdl_string(session_name)}\n"
        'on_force_close "detach"\n'
        "session_serialization true\n"
        "disable_session_metadata false\n"
        "show_startup_tips false\n"
        "attach_to_session false\n"
        "layout {\n"
        "    default_tab_template {\n"
        "        pane size=1 borderless=true {\n"
        '            plugin location="zellij:tab-bar"\n'
        "        }\n"
        "        children\n"
        "        pane size=2 borderless=true {\n"
        '            plugin location="zellij:status-bar"\n'
        "        }\n"
        "    }\n"
        '    tab name="dashboard" {\n'
        "        floating_panes {\n"
        f"            pane {{ plugin location={plugin}; }}\n"
        "        }\n"
        '        pane split_direction="horizontal" {\n'
        f'            pane name="workdash tui" command={command} size="75%" close_on_exit=true {{\n'
        f"                args {args}\n"
        "            }\n"
        f'            pane name="workdash assistant" size="25%" cwd={_quote_kdl_string(str(Path(workdir).expanduser()))} command={_quote_kdl_string(os.environ.get("SHELL", "/bin/sh"))} {{\n'
        f'                args "-ic" {_quote_kdl_string(agent)}\n'
        "            }\n"
        "        }\n"
        "    }\n"
        '    swap_tiled_layout name="workdash-dashboard" {\n'
        '        tab max_panes=4 { pane split_direction="horizontal" { pane size="75%"; pane size="25%"; }; }\n'
        "    }\n"
        "}\n"
    )


def _launch_zellij_pane(
    command: list[str],
    *,
    context: str = "",
    zellij_session: str | None = None,
    cwd: str | None = None,
    name: str | None = None,
    tab_id: object = None,
    new_tab: str | None = None,
    floating: bool = False,
    direction: str | None = None,
    blocking: bool = False,
    pane_callback: Callable[[str | None], None] | None = None,
    checked_executable: str | None = None,
    tmpdir_prefix: str | None = None,
) -> str | None:
    """Launch one Zellij pane and return its ID once the pane proves it started.

    Zellij can accept a pane request, exit zero and never run the command, so the
    pane writes its own ``$ZELLIJ_PANE_ID`` to a private marker before exec.
    Workdash retries only while it has seen no marker, and returns ``None`` if
    no pane proved it started.
    """
    zellij = _resolve_zellij_binary()
    session_args = ["--session", zellij_session] if zellij_session is not None else []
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
        tmpdir_setup = ""
        if tmpdir_prefix is not None:
            tmpdir_setup = (
                f"TMPDIR_PREFIX={shlex.quote(tmpdir_prefix)}; "
                'TMPDIR="$TMPDIR_PREFIX/$ZELLIJ_PANE_ID"; '
                'rm -rf "$TMPDIR"; '
                'mkdir -p "$TMPDIR"; '
                "export TMPDIR; "
            )
        argv = [
            zellij,
            *session_args,
            "action",
            "new-tab" if new_tab else "new-pane",
            *(["--name", new_tab] if new_tab else []),
            *(
                ["-f", "-x", "0", "-y", "0", "--width", "100%", "--height", "100%"]
                if floating
                else []
            ),
            *(["--tab-id", str(tab_id)] if tab_id is not None else []),
            *(["--direction", direction] if direction else []),
            *(["--name", name] if name is not None and not new_tab else []),
            *(["--cwd", cwd] if cwd is not None else []),
            "--close-on-exit",
            *(["--block-until-exit"] if blocking else []),
            "--",
            "/bin/sh",
            "-c",
            'claim="$ZELLIJ_PANE_ID"; '
            + preflight
            # Find ln even under a restricted PATH, without changing the command's PATH.
            + '[ -n "$ZELLIJ_PANE_ID" ] && command -p ln -s "$claim" "$1" 2>/dev/null '
            '&& [ "$claim" != missing ] || exit 1; ' + tmpdir_setup + 'shift 2; exec "$@"',
            _PANE_WRAPPER_NAME,
        ]
        last_timeout = None
        prefix = f"{context}: " if context else ""
        try:
            for attempt in range(_ZELLIJ_PANE_LAUNCH_ATTEMPTS):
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
                        if new_tab and name:
                            _run_launch_command(
                                [
                                    zellij,
                                    *session_args,
                                    "action",
                                    "rename-pane",
                                    "-p",
                                    pane_id,
                                    name,
                                ],
                                context=context,
                            )
                        if client is not None:
                            try:
                                if pane_callback is not None:
                                    pane_callback(pane_id)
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
                                if pane_callback is not None:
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
        this work item, counting this one. From the second round the address_review
        briefing suggests simplifying the approach, most strongly every third round.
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


def _workdash_plugin_path(context: str) -> Path:
    path = Path(__file__).with_name("plugins") / "workdash.wasm"
    if not path.is_file():
        raise RuntimeError(f"{context}: missing required Zellij workdash plugin {path}.")
    if "$" in str(path):
        raise RuntimeError(
            f"{context}: Zellij expands '$' in plugin paths after URL decoding. "
            f"Cannot load {path}. Reinstall Workdash in a directory without '$' in its path."
        )
    if "#" not in str(path):
        return path

    # Zellij saves the decoded path, so a literal '#' would become a URL fragment on restore.
    # Keep Zellij's permission grants separate for each installed copy.
    install_key = hashlib.sha256(os.fsencode(path)).hexdigest()
    staged = CONFIG_PATH.parent / "plugins" / install_key / path.name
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


def _find_workdash_plugin(panes: list[dict[str, object]], path: Path) -> dict[str, object] | None:
    # Zellij lists local plugin locations as decoded paths with a file: prefix.
    location = f"file:{path}"
    return next(
        (pane for pane in panes if pane.get("is_plugin") and pane.get("plugin_url") == location),
        None,
    )


class Zellij:
    """All Zellij interactions must go through this object."""

    def open_viewer(self, session: str, command: list[str], *, executable: str) -> str:
        pane_id = _launch_zellij_pane(
            command,
            zellij_session=session,
            name=Path(command[0]).name,
            floating=True,
            checked_executable=executable,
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
    ) -> bool | None:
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

        dashboard_pane_id = None

        def local_dashboard_is_running(exited: bool | None) -> bool:
            nonlocal dashboard_pane_id
            dashboard = _dashboard_session_at(address, session_name)
            if dashboard is None:
                return False
            session_id, primary, dashboard_pane_id = dashboard
            if os.getenv("ZELLIJ") and session_id != os.getenv("ZELLIJ_SESSION_ID"):
                raise RuntimeError(_different_session_instance(address, session_name))
            if exited is not False:
                raise RuntimeError(_different_session_instance(address, session_name))
            if attach_only:
                _require_zellij_version(zellij)
            Zellij._verify_session_instance(zellij, session_name, address, session_id)
            if primary is None:
                raise RuntimeError(
                    f"Cannot verify the primary Workdash address for {session_name!r} at {address}."
                )
            require_session_address(session_name, address, primary)
            return True

        os.environ["WORKDASH_HOST"] = address
        exited = list_sessions().get(session_name)
        command = [zellij, "attach", session_name]
        in_session = bool(os.getenv("ZELLIJ"))
        if in_session:
            if os.getenv("ZELLIJ_SESSION_NAME") != session_name or not os.getenv(
                "ZELLIJ_SESSION_ID"
            ):
                raise RuntimeError(
                    f"Cannot start Workdash from a different Zellij session; expected {session_name!r}."
                )
            original = os.getenv("WORKDASH_SESSION_ADDRESS")
            if original is not None:
                from .control.session import server_address

                try:
                    original_host, original_port = server_address(original, bind=True)
                except ValueError as error:
                    raise RuntimeError(f"Invalid WORKDASH_SESSION_ADDRESS {original!r}.") from error
                require_session_address(session_name, address, f"{original_host}:{original_port}")
            if exited is None:
                raise RuntimeError(f"Cannot find the current Zellij session {session_name!r}.")
        if local_dashboard_is_running(exited):
            Zellij._attach_and_focus_dashboard(zellij, session_name, command, dashboard_pane_id)
            if in_session:
                return True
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
            if local_dashboard_is_running(current):
                Zellij._attach_and_focus_dashboard(zellij, session_name, command, dashboard_pane_id)
                if in_session:
                    return True
            elif current != exited:
                raise RuntimeError(
                    f"Zellij session {session_name!r} changed during startup; retry."
                )
            elif exited is not None:
                records.require_unchanged(session_name, previous)
                if previous is None and not in_session:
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
                Zellij._restart_dashboard_pane(
                    zellij, session_name, address, workdash_command, exited=exited
                )
                deadline = time.monotonic() + _WORKDASH_PLUGIN_TIMEOUT_SECONDS
                while not local_dashboard_is_running(False):
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Timed out waiting for the restarted dashboard.")
                    time.sleep(_ZELLIJ_PANE_POLL_SECONDS)
                Zellij._attach_and_focus_dashboard(zellij, session_name, command, dashboard_pane_id)
                if in_session:
                    return True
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
        tmpdir_prefix: str | None = None,
    ) -> ZellijPaneLaunch:
        target_session = (zellij_session or "").strip()
        if not target_session and not os.getenv("ZELLIJ", "").strip():
            raise RuntimeError(
                f"{context}: terminal-backed work actions require an active Zellij session. "
                "Start workdash normally, or run it inside Zellij."
            )
        pane_title = _zellij_pane_name_for_work_action(work_action, repo_path)
        pane_id = _launch_zellij_pane(
            command,
            context=context,
            zellij_session=target_session or None,
            cwd=repo_path,
            name=pane_title,
            checked_executable=command[0] if work_action in {"terminal", "diff", "edit"} else None,
            tab_id=self._group_tab_id(
                _resolve_zellij_binary(), target_session, group, context=context
            ),
            tmpdir_prefix=tmpdir_prefix,
        )
        if pane_id is None:
            raise RuntimeError(f"{context}: the Zellij pane never ran")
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
        tmpdir_prefix: str | None = None,
    ) -> str:
        """Run a command in a new Zellij pane, wait for it to exit, and return the pane ID."""
        target_session = (zellij_session or "").strip()
        if not target_session:
            raise RuntimeError(f"{context}: running an agent in a pane requires a Zellij session.")
        pane_id = _launch_zellij_pane(
            command,
            context=context,
            zellij_session=target_session,
            cwd=repo_path,
            name=_zellij_pane_name_for_work_action(work_action, repo_path),
            tab_id=self._group_tab_id(
                _resolve_zellij_binary(), target_session, group, context=context
            ),
            blocking=True,
            pane_callback=pane_callback,
            tmpdir_prefix=tmpdir_prefix,
        )
        if pane_id is None:
            raise RuntimeError(f"{context}: the Zellij pane never ran")
        return pane_id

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
    ) -> dict[str, object]:
        """Move existing live panes into a named tab without restarting them."""

        if not session:
            raise RuntimeError(f"{context}: moving panes requires a selected Zellij session.")
        if not group:
            raise RuntimeError(f"{context}: moving panes requires a target tab name.")

        requested = [_format_zellij_pane_id(pane_id) for pane_id in pane_ids]
        if not requested or any(pane_id is None for pane_id in requested):
            raise RuntimeError(f"{context}: moving panes requires at least one valid pane id.")
        requested = [pane_id for pane_id in requested if pane_id is not None]

        panes = self.load_zellij_panes(session)
        live_panes: list[dict[str, object]] = []
        for pane_id in requested:
            pane = find_zellij_pane(panes, pane_id)
            if pane is None or not (
                is_live_zellij_pane(pane)
                or pane.get("is_held") is True
                or (pane.get("is_plugin") is True and pane.get("exited") is not True)
            ):
                raise RuntimeError(f"{context}: pane {pane_id} is not a live pane.")
            live_panes.append(pane)

        plugin_path = _workdash_plugin_path(context)
        plugin = _find_workdash_plugin(panes, plugin_path)
        if plugin is None:
            raise RuntimeError(
                f"{context}: missing required Zellij workdash plugin in session {session!r}. "
                "Select the dashboard tab, press Space there, and retry. If the plugin is "
                "still missing, restart Workdash, select the dashboard tab, and press Space there."
            )
        target_tab_id = self._group_tab_id(
            _resolve_zellij_binary(), session, group, context=context
        )
        assert target_tab_id is not None
        result = {"pane_ids": requested, "tab_name": group, "tab_id": target_tab_id}
        if all(str(pane.get("tab_id")) == target_tab_id for pane in live_panes):
            return result

        # A newly created tab can reach the plugin after the CLI reports its ID.
        deadline = time.monotonic() + 1.0
        while True:
            rejection = self._move_panes_with_workdash_plugin(
                session,
                requested,
                target_tab_id,
                plugin_id=f"plugin_{plugin['id']}",
                context=context,
            )
            if rejection != "target_missing":
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{context}: target tab {group!r} no longer exists.")
            time.sleep(_MOVE_PANES_POLL_SECONDS)
        if rejection is not None:
            raise RuntimeError(
                f"{context}: the Zellij workdash plugin refused the move: {rejection}"
            )

        # The plugin reports the instruction result; verify the move actually happened.
        deadline = time.monotonic() + _MOVE_PANES_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            panes = self.load_zellij_panes(session)
            moved = [find_zellij_pane(panes, pane_id) for pane_id in requested]
            moved_panes = [
                pane
                for pane in moved
                if pane is not None
                and (
                    is_live_zellij_pane(pane)
                    or pane.get("is_held") is True
                    or (pane.get("is_plugin") is True and pane.get("exited") is not True)
                )
            ]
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
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    panes = _read_zellij_panes(session, timeout=remaining)
                except RuntimeError as error:
                    if isinstance(error.__cause__, subprocess.TimeoutExpired):
                        raise error.__cause__ from None
                    raise
                if find_zellij_pane(panes, plugin_id) is None:
                    raise RuntimeError(
                        f"{context}: the Zellij workdash plugin closed before permission was "
                        "approved. Quit the dashboard, leave its terminal attached, and restart "
                        "Workdash from outside Zellij in another terminal. Select the dashboard "
                        "tab, press Space there, and approve the prompt."
                    )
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
                raise RuntimeError(
                    f"{context}: timed out waiting for the Zellij workdash plugin. "
                    "Select the dashboard tab, press Space there, approve the prompt, "
                    "and retry the move."
                )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(
                f"{context}: timed out waiting for the Zellij workdash plugin. "
                "Check whether the panes moved before retrying. If permission is pending, "
                "select the dashboard tab, press Space there, approve the prompt, and retry."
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

    @staticmethod
    def _restart_dashboard_pane(
        zellij: str, session_name: str, address: str, workdash_command: list[str], *, exited: bool
    ) -> None:
        if exited:
            Zellij._start_detached_dashboard(zellij, session_name, address)
        panes = Zellij.load_zellij_panes(session_name)
        stale_ids = [
            pane_id
            for pane in _terminal_zellij_panes(panes)
            if pane.get("tab_name") == "dashboard"
            and pane.get("title") == "workdash tui"
            and (pane_id := _format_zellij_pane_id(pane.get("id"))) is not None
        ]
        try:
            # Never close a newly named pane based on an earlier absence of the API.
            if _dashboard_session_at(address, session_name) is not None:
                raise RuntimeError(f"A Workdash dashboard started in {session_name!r}; retry.")
            for pane_id in stale_ids:
                Zellij.close_zellij_pane(session_name, pane_id)
            # Closing a tab's last pane destroys the tab, so after a close the
            # dashboard tab must be re-resolved from fresh panes, re-creating it
            # if the close removed it.
            if stale_ids:
                panes = Zellij.load_zellij_panes(session_name)
            tab = next(
                (pane.get("tab_id") for pane in panes if pane.get("tab_name") == "dashboard"),
                None,
            )
            # Start directly in a new tab; a placeholder shell would be user work to preserve.
            pane_id = _launch_zellij_pane(
                [
                    "env",
                    f"WORKDASH_HOST={address}",
                    *workdash_command,
                ],
                context="Failed to start dashboard in Zellij",
                zellij_session=session_name,
                tab_id=tab,
                new_tab="dashboard" if tab is None else None,
                name="workdash tui",
            )
            if pane_id is None:
                raise RuntimeError("Failed to start dashboard in Zellij: the pane never ran")
        except OSError as error:
            raise RuntimeError(f"Failed to start dashboard in Zellij: {error}") from error
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            raise RuntimeError(
                f"Failed to start dashboard in Zellij: {details or error.returncode}"
            ) from error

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
    def _attach_and_focus_dashboard(
        zellij: str, session_name: str, command: list[str], pane_id: str | None
    ) -> None:
        def present_dashboard(*, wait_for_client: bool = False):
            panes = _read_zellij_panes(session_name)
            pane = find_zellij_pane(panes, pane_id)
            if pane is None or not is_live_zellij_pane(pane) or pane.get("tab_id") is None:
                return None
            if wait_for_client:
                for _ in range(20):
                    clients = subprocess.run(
                        [zellij, "--session", session_name, "action", "list-clients"],
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                    )
                    if any(
                        line.split() and line.split()[0] not in existing_clients
                        for line in clients.stdout.splitlines()[1:]
                    ):
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("Timed out waiting for Zellij client")
            subprocess.run(
                [
                    zellij,
                    "--session",
                    session_name,
                    "action",
                    "go-to-tab-by-id",
                    str(pane["tab_id"]),
                ],
                check=True,
                capture_output=True,
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )
            focus = subprocess.run(
                [
                    zellij,
                    "--session",
                    session_name,
                    "action",
                    "focus-pane-id",
                    f"terminal_{pane_id}",
                ],
                capture_output=True,
                text=True,
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )
            if (
                focus.returncode
                and f"Pane Terminal({pane_id}) is already focused" not in focus.stderr
            ):
                raise RuntimeError(f"Failed to focus dashboard: {focus.stderr.strip()}")
            return panes, pane

        if os.getenv("ZELLIJ"):
            if not pane_id:
                raise RuntimeError(
                    "The running Workdash server cannot report its pane ID. Preserve your work, "
                    "then stop Workdash normally and restart it with the upgraded version; "
                    "running panes will be preserved."
                )
            panes = _read_zellij_panes(session_name)
            pane = find_zellij_pane(panes, pane_id)
            if pane is None or not is_live_zellij_pane(pane):
                raise RuntimeError("Cannot verify the running dashboard pane.")
            Zellij._restore_dashboard_assistant(session_name, os.environ["WORKDASH_HOST"], pane_id)
            if present_dashboard() is None:
                raise RuntimeError("Cannot verify the running dashboard pane.")
            print("Workdash is already running; new options are ignored.", flush=True)
            return
        print("Workdash is already running; new options are ignored. Attaching...", flush=True)
        time.sleep(1)
        if not pane_id:
            print(
                "Warning: the running Workdash server cannot report its pane ID; dashboard "
                "restoration is unavailable. Preserve your work, then stop Workdash normally "
                "and restart it with the upgraded version; running panes will be preserved.",
                flush=True,
            )
        if pane_id:
            try:
                before = subprocess.run(
                    [zellij, "--session", session_name, "action", "list-clients"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                )
                existing_clients = {
                    line.split()[0] for line in before.stdout.splitlines()[1:] if line.split()
                }
            except (OSError, subprocess.SubprocessError):
                print(
                    "Warning: dashboard focus and restoration deferred; cannot inspect clients.",
                    flush=True,
                )
                return
            restored = False
            try:
                deadline = time.monotonic() + 0.5
                while (remaining := deadline - time.monotonic()) > 0:
                    panes = _read_zellij_panes(session_name, timeout=remaining)
                    plugin = _find_workdash_plugin(
                        panes, _workdash_plugin_path("Failed to restore dashboard")
                    )
                    if plugin is not None:
                        result = subprocess.run(
                            [
                                zellij,
                                "--session",
                                session_name,
                                "pipe",
                                "--name",
                                f"workdash:plugin_{plugin['id']}",
                                "--",
                                '{"command":"readiness"}\n',
                            ],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            check=True,
                            timeout=max(0.01, deadline - time.monotonic()),
                        )
                        if result.stdout and json.loads(result.stdout) == {"ok": True}:
                            Zellij._restore_dashboard_assistant(
                                session_name, os.environ["WORKDASH_HOST"], pane_id
                            )
                            restored = True
                            break
                    time.sleep(min(_ZELLIJ_PANE_POLL_SECONDS, max(0, deadline - time.monotonic())))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                print(f"Warning: dashboard restoration deferred: {error}", flush=True)
            if not restored:
                print(
                    "Warning: dashboard restoration deferred until after attach; "
                    "approve the plugin permission prompt if shown.",
                    flush=True,
                )
            if existing_clients:
                # Selecting before attach may change an existing client's tab, but preserves its work.
                with suppress(OSError, RuntimeError, subprocess.SubprocessError):
                    present_dashboard()
            try:
                client = subprocess.Popen(command)
            except OSError:
                pass
            else:
                previous = {
                    sig: signal.signal(sig, signal.SIG_IGN)
                    for sig in (signal.SIGINT, signal.SIGQUIT)
                }
                try:
                    try:
                        presented = present_dashboard(wait_for_client=True)
                        if presented:
                            panes, pane = presented
                            # Zellij may ignore pane-ID focus until a reattached client sends input.
                            if not existing_clients:
                                tab_panes = {
                                    f"{'plugin' if p.get('is_plugin') else 'terminal'}_{p['id']}"
                                    for p in panes
                                    if p.get("tab_id") == pane["tab_id"] and p.get("id") is not None
                                }
                                for _ in range(len(tab_panes)):
                                    clients = subprocess.run(
                                        [
                                            zellij,
                                            "--session",
                                            session_name,
                                            "action",
                                            "list-clients",
                                        ],
                                        check=True,
                                        capture_output=True,
                                        text=True,
                                        timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                                    )
                                    lines = [
                                        line.split() for line in clients.stdout.splitlines()[1:]
                                    ]
                                    if len(lines) != 1 or len(lines[0]) < 2:
                                        break
                                    focused = lines[0][1]
                                    if focused == f"terminal_{pane_id}" or focused not in tab_panes:
                                        break
                                    subprocess.run(
                                        [
                                            zellij,
                                            "--session",
                                            session_name,
                                            "action",
                                            "focus-next-pane",
                                        ],
                                        check=True,
                                        capture_output=True,
                                        timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                                    )
                            if not restored:
                                try:
                                    Zellij._restore_dashboard_assistant(
                                        session_name, os.environ["WORKDASH_HOST"], pane_id
                                    )
                                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                                    print(
                                        f"Warning: dashboard restoration failed: {error}",
                                        flush=True,
                                    )
                    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                        print(f"Warning: dashboard presentation failed: {error}", flush=True)
                    exit_code = client.wait()
                except BaseException:
                    client.terminate()
                    client.wait()
                    raise
                finally:
                    for sig, handler in previous.items():
                        signal.signal(sig, handler)
                raise SystemExit(exit_code)

    @staticmethod
    def _restore_dashboard_assistant(session: str, address: str, pane_id: str) -> None:
        from .control.client import WorkdashControlClient

        panes = Zellij.load_zellij_panes(session)
        dashboard = find_zellij_pane(panes, pane_id)
        if dashboard is None or not is_live_zellij_pane(dashboard):
            raise RuntimeError("Cannot restore assistant: dashboard pane is not running.")
        plugin = _find_workdash_plugin(panes, _workdash_plugin_path("Failed to restore dashboard"))
        config = WorkdashControlClient(address).request("show_config")
        if dashboard.get("tab_name") != "dashboard":
            # Only the server-identified pane is ours outside the reserved tab.
            zellij.move_live_panes_to_group_tab(
                session, [f"terminal_{pane_id}"], "dashboard", context="Failed to restore dashboard"
            )
            panes = Zellij.load_zellij_panes(session)
            dashboard = find_zellij_pane(panes, pane_id)
            if dashboard is None or dashboard.get("tab_name") != "dashboard":
                raise RuntimeError("Dashboard pane move could not be verified.")
            plugin = _find_workdash_plugin(
                panes, _workdash_plugin_path("Failed to restore dashboard")
            )
        tab_panes = [pane for pane in panes if pane.get("tab_id") == dashboard.get("tab_id")]
        moving, assistant_retained = Zellij._classify_and_close_stale_panes(
            session, tab_panes, dashboard, plugin
        )
        if moving:
            # The dashboard loads its plugin asynchronously after a client attaches.
            deadline = time.monotonic() + _WORKDASH_PLUGIN_TIMEOUT_SECONDS
            while plugin is None and time.monotonic() < deadline:
                time.sleep(_ZELLIJ_PANE_POLL_SECONDS)
                plugin = _find_workdash_plugin(
                    Zellij.load_zellij_panes(session),
                    _workdash_plugin_path("Failed to restore dashboard"),
                )
            zellij.move_live_panes_to_group_tab(
                session, moving, "user", context="Failed to restore dashboard"
            )
        if assistant_retained:
            Zellij._restore_dashboard_geometry(session, pane_id, assistant_retained)
            return
        workdir = str(Path(config["workdir"]).expanduser())
        prompt = render_prompt(
            "conversational_agent.txt",
            skill_path=Path(workdir) / ".agents/skills/workdash-control/SKILL.md",
        ).strip()
        agent = build_agent_command_line(config["conversational_agent_command"], prompt)
        # The permission prompt can steal focus; split the dashboard, not the prompt.
        try:
            _run_launch_command(
                [
                    _resolve_zellij_binary(),
                    "--session",
                    session,
                    "action",
                    "focus-pane-id",
                    f"terminal_{pane_id}",
                ],
                context="Failed to focus dashboard",
            )
        except RuntimeError as error:
            if f"Pane Terminal({pane_id}) is already focused" not in str(error):
                raise
        assistant_pane_id = _launch_zellij_pane(
            [os.environ.get("SHELL", "/bin/sh"), "-ic", agent],
            context="Failed to restore Workdash assistant",
            zellij_session=session,
            cwd=workdir,
            name="workdash assistant",
            tab_id=dashboard["tab_id"],
            direction="down",
        )
        if assistant_pane_id is None:
            raise RuntimeError("Failed to restore Workdash assistant: the pane never ran")
        # Reassert the reserved title; the agent may rename its own pane at startup.
        _run_launch_command(
            [
                _resolve_zellij_binary(),
                "--session",
                session,
                "action",
                "rename-pane",
                "-p",
                assistant_pane_id,
                "workdash assistant",
            ],
            context="Failed to rename Workdash assistant",
        )

    @staticmethod
    def _classify_and_close_stale_panes(session, tab_panes, dashboard, plugin):
        moving = []
        assistant_retained = None
        for pane in tab_panes:
            if (
                pane is dashboard
                or pane is plugin
                or pane.get("is_suppressed") is True
                or pane.get("plugin_url") in ("zellij:tab-bar", "zellij:status-bar")
            ):
                continue
            if pane.get("is_plugin") is not True and pane.get("title") == "workdash assistant":
                if pane.get("exited") is True or pane.get("is_held") is True:
                    Zellij.close_zellij_pane(session, f"terminal_{pane['id']}")
                    continue
                if is_live_zellij_pane(pane) and assistant_retained is None:
                    assistant_retained = pane
                    continue
            if (
                is_live_zellij_pane(pane)
                or pane.get("is_held") is True
                or (pane.get("is_plugin") is True and pane.get("exited") is not True)
            ):
                kind = "plugin" if pane.get("is_plugin") is True else "terminal"
                moving.append(f"{kind}_{pane['id']}")
        return moving, assistant_retained

    @staticmethod
    def _restore_dashboard_geometry(session, pane_id, assistant_retained):
        panes = Zellij.load_zellij_panes(session)
        dashboard = find_zellij_pane(panes, pane_id)
        assistant = find_zellij_pane(panes, str(assistant_retained["id"]))
        if dashboard and assistant:
            tiled = [
                pane
                for pane in panes
                if pane.get("tab_id") == dashboard.get("tab_id")
                and not pane.get("is_plugin")
                and not pane.get("is_floating")
                and not pane.get("is_suppressed")
            ]
            if (
                len(tiled) != 2
                or any(
                    p.get("is_floating") or p.get("is_fullscreen") for p in (dashboard, assistant)
                )
                or not isinstance(dashboard.get("pane_y"), int)
                or not isinstance(assistant.get("pane_y"), int)
            ):
                logger.warning(
                    "Cannot safely restore dashboard geometry; arrange the panes vertically"
                )
            elif (
                dashboard.get("pane_x") == assistant.get("pane_x")
                and dashboard.get("pane_columns") == assistant.get("pane_columns")
                and not (
                    isinstance(dashboard.get("pane_rows"), int)
                    and isinstance(assistant.get("pane_rows"), int)
                    and abs(dashboard["pane_rows"] - assistant["pane_rows"]) > 1
                )
            ):
                if dashboard["pane_y"] > assistant["pane_y"]:
                    _run_launch_command(
                        [
                            _resolve_zellij_binary(),
                            "--session",
                            session,
                            "action",
                            "move-pane",
                            "up",
                            "--pane-id",
                            f"terminal_{pane_id}",
                        ],
                        context="Failed to restore dashboard geometry",
                    )
            else:
                # Side-by-side layouts need the swap layout to change split
                # direction; vertical-but-imbalanced stacks are fixed by direct
                # resize alone, since old sessions serialize a stale swap layout.
                if dashboard.get("pane_x") != assistant.get("pane_x") or dashboard.get(
                    "pane_columns"
                ) != assistant.get("pane_columns"):
                    result = subprocess.run(
                        [
                            _resolve_zellij_binary(),
                            "--session",
                            session,
                            "action",
                            "apply-tiled-swap-layout",
                            "--tab-id",
                            str(dashboard["tab_id"]),
                            "workdash-dashboard",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                    )
                    if result.returncode:
                        logger.warning(
                            "Cannot restore dashboard geometry; arrange the panes vertically"
                        )
                        return
                    # Re-read after the swap before resizing.
                    panes = Zellij.load_zellij_panes(session)
                    dashboard = find_zellij_pane(panes, pane_id)
                    assistant = find_zellij_pane(panes, str(assistant_retained["id"]))
                    if not dashboard or not assistant:
                        logger.warning(
                            "Cannot restore dashboard geometry; arrange the panes vertically"
                        )
                        return

                # Converge to 50/50 by moving the shared border: each resize
                # shifts it only ~5%, so loop until balanced or the deadline.
                deadline = time.monotonic() + _GEOMETRY_RESTORE_TIMEOUT_SECONDS
                converged = False
                while time.monotonic() < deadline:
                    panes = Zellij.load_zellij_panes(session)
                    dashboard = find_zellij_pane(panes, pane_id)
                    assistant = find_zellij_pane(panes, str(assistant_retained["id"]))
                    if not dashboard or not assistant:
                        break
                    dashboard_rows = dashboard.get("pane_rows")
                    assistant_rows = assistant.get("pane_rows")
                    if not isinstance(dashboard_rows, int) or not isinstance(assistant_rows, int):
                        break
                    if abs(dashboard_rows - assistant_rows) <= 1:
                        converged = True
                        break
                    # Resize the top pane's shared (down) border toward balance.
                    if dashboard["pane_y"] < assistant["pane_y"]:
                        top_id = pane_id
                        top_rows, bottom_rows = dashboard_rows, assistant_rows
                    else:
                        top_id = assistant_retained["id"]
                        top_rows, bottom_rows = assistant_rows, dashboard_rows
                    if top_rows > bottom_rows:
                        resize = ["resize", "decrease", "down"]
                    else:
                        resize = ["resize", "increase", "down"]
                    result = subprocess.run(
                        [
                            _resolve_zellij_binary(),
                            "--session",
                            session,
                            "action",
                            *resize,
                            "--pane-id",
                            f"terminal_{top_id}",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                    )
                    if result.returncode:
                        logger.warning(
                            "Cannot restore dashboard geometry; arrange the panes vertically"
                        )
                        return
                    time.sleep(_ZELLIJ_PANE_POLL_SECONDS)
                if not converged:
                    logger.warning(
                        "Cannot restore dashboard geometry; arrange the panes vertically"
                    )
                    return

                # Fix ordering: dashboard above assistant.
                panes = Zellij.load_zellij_panes(session)
                dashboard = find_zellij_pane(panes, pane_id)
                assistant = find_zellij_pane(panes, str(assistant_retained["id"]))
                if dashboard and assistant and dashboard["pane_y"] > assistant["pane_y"]:
                    _run_launch_command(
                        [
                            _resolve_zellij_binary(),
                            "--session",
                            session,
                            "action",
                            "move-pane",
                            "up",
                            "--pane-id",
                            f"terminal_{pane_id}",
                        ],
                        context="Failed to restore dashboard geometry",
                    )

    def _group_tab_id(
        self, zellij: str, session: str, group: str | None, *, context: str
    ) -> str | None:
        """Return the tab ID named ``group``, creating that tab when it does not exist."""

        if group is None:
            return None
        if not session:
            raise RuntimeError(f"{context}: grouping requires a selected Zellij session.")
        with _GROUP_TAB_LOCK:

            def find_tab():
                result = _run_launch_command(
                    [zellij, "--session", session, "action", "list-tabs", "--json"],
                    context=context,
                    timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
                )
                return next(
                    (tab["tab_id"] for tab in json.loads(result.stdout) if tab["name"] == group),
                    None,
                )

            tab_id = find_tab()
            if tab_id is not None:
                return str(tab_id)
            try:
                result = subprocess.run(
                    [
                        zellij,
                        "--session",
                        session,
                        "action",
                        "new-tab",
                        f"--name={group}",
                        "--no-focus",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as error:
                raise RuntimeError(
                    f"{context}: {error.stderr.strip() or error.stdout.strip()}"
                ) from error
            tab_id = result.stdout.strip()
            if not tab_id:
                # Detached Zellij can create an empty tab without reporting its ID.
                tab_id = find_tab()
                if tab_id is None:
                    raise RuntimeError(f"{context}: Zellij did not report the new tab ID.")
                return str(tab_id)
            if not tab_id.isdigit():
                raise RuntimeError(f"{context}: Zellij did not report the new tab ID.")
            return tab_id

    def _find_zellij_pane(self, session: str, pane_id: str) -> dict[str, object] | None:
        """Return the identified pane's state, or None when it cannot be read."""

        try:
            return find_zellij_pane(self.list_workdash_panes(session), pane_id)
        except RuntimeError:
            return None


zellij = Zellij()
