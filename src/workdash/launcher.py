"""External launcher helpers."""

import html
import json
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
from typing import Any, Never

import markdown
import nh3

from .agent_context import render_github_context
from .config import LOCAL_BIN_PATH, WorkdashConfig
from .dashboard_address import recorded_dashboard_address
from .github_client import GitHubClient
from .models import REVIEW_KINDS, WorkItem, WorkItemKind, WorkItemType, display_repo
from .prompt_templates import render_prompt
from .work_instruction import work_prompt_fields
from .work_state import PullRequestWorkState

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
# A pane launch proves itself only once the pane writes its own ID, so a launch is
# retried up to three times, waiting up to five seconds per attempt for that proof.
_ZELLIJ_PANE_LAUNCH_ATTEMPTS = 3
_ZELLIJ_PANE_MARKER_POLL_SECONDS = 0.2
_ZELLIJ_PANE_MARKER_TIMEOUT_SECONDS = 5.0
_PANE_WRAPPER_NAME = "workdash-pane"
_ITEM_VIEW_WRAPPER_NAME = "workdash-view"
# Terminal control sequences in text captured from a pane or an error message.
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
# Concurrent launches for one group must not each create their own tab.
_GROUP_TAB_LOCK = threading.Lock()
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
_DASHBOARD_SPLIT_LAYOUT = "workdash-dashboard"
_DASHBOARD_NEW_TAB_LAYOUT = (
    "layout {\n"
    + _DASHBOARD_TAB_TEMPLATE
    + '    tab name="dashboard" { pane name="workdash tui"; }\n'
    + f'    swap_tiled_layout name="{_DASHBOARD_SPLIT_LAYOUT}" {{\n'
    + """\
        tab exact_panes=4 {
            pane split_direction="horizontal" {
                pane size="75%"
                pane size="25%"
            }
        }
    }
}
"""
)


class ZellijBinaryUnavailableError(RuntimeError):
    """No executable Zellij client was found on PATH or in Workdash's bin directory."""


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
    zellij = shutil.which("zellij")
    if zellij is None:
        raise ZellijBinaryUnavailableError(
            "zellij is not installed or not configured. Run 'workdash --configure' to set it up."
        )
    return zellij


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


def _write_zellij_startup_layout(
    workdash_command: Sequence[str],
    *,
    session_name: str,
    config: WorkdashConfig,
) -> str:
    if not workdash_command:
        raise ValueError("Workdash command must not be empty.")
    if not session_name:
        raise ValueError("Zellij session name must not be empty.")

    command = _quote_kdl_string(workdash_command[0])
    args = " ".join(_quote_kdl_string(argument) for argument in workdash_command[1:])
    agent_command, workdir = _configured_assistant_launch(config)
    agent_args = " ".join(_quote_kdl_string(argument) for argument in agent_command[1:])
    layout = (
        f"session_name {_quote_kdl_string(session_name)}\n"
        'on_force_close "detach"\n'
        "session_serialization true\n"
        "disable_session_metadata false\n"
        "show_startup_tips false\n"
        "attach_to_session false\n"
        "layout {\n"
        f"{_DASHBOARD_TAB_TEMPLATE}"
        '    tab name="dashboard" {\n'
        '        pane split_direction="horizontal" {\n'
        f'            pane name="workdash tui" command={command} size="75%" close_on_exit=true {{\n'
        f"                args {args}\n"
        "            }\n"
        f'            pane name="workdash assistant" size="25%" cwd={_quote_kdl_string(workdir)} command={_quote_kdl_string(agent_command[0])} {{\n'
        f"                args {agent_args}\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        prefix="workdash-zellij-",
        suffix=".kdl",
        delete=False,
    ) as layout_file:
        layout_file.write(layout)
        return layout_file.name


def _configured_assistant_launch(
    config: WorkdashConfig, *, address: str | None = None
) -> tuple[list[str], str]:
    workdir = Path(config.workdir).expanduser()
    prompt = render_prompt(
        "conversational_agent.txt",
        skill_path=workdir / ".agents/skills/workdash-control/SKILL.md",
    ).strip()
    command = build_agent_command_line(
        config.code_agent_launch_command_tokens(config.conversational_agent), prompt
    )
    if address is not None:
        # Interactive shell startup files can override the inherited address.
        command = f"export WORKDASH_HOST={shlex.quote(address)}; {command}"
    return [os.environ.get("SHELL", "/bin/sh"), "-ic", command], str(workdir)


def _launch_zellij_pane(
    command: list[str],
    *,
    context: str = "",
    zellij_session: str | None = None,
    cwd: str | None = None,
    name: str | None = None,
    tab_id: object = None,
    new_tab_layout: str | None = None,
    direction: str | None = None,
    floating: bool = False,
    blocking: bool = False,
    pane_callback: Callable[[str | None], None] | None = None,
    checked_executable: str | None = None,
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
        if new_tab_layout is not None:
            action = ["new-tab", "--layout-string", new_tab_layout]
        else:
            action = [
                "new-pane",
                *(
                    ["-f", "-x", "0", "-y", "0", "--width", "100%", "--height", "100%"]
                    if floating
                    else []
                ),
                *(["--tab-id", str(tab_id)] if tab_id is not None else []),
                *(["--direction", direction] if direction else []),
                *(["--name", name] if name is not None else []),
            ]
        argv = [
            zellij,
            *session_args,
            "action",
            *action,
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
            '&& [ "$claim" != missing ] || exit 1; shift 2; exec "$@"',
            _PANE_WRAPPER_NAME,
        ]
        last_timeout = None
        prefix = f"{context}: " if context else ""
        # A tab can be created even if its initial pane never claims startup.
        attempts = 1 if new_tab_layout is not None else _ZELLIJ_PANE_LAUNCH_ATTEMPTS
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
                                        timeout=max(
                                            0, min(remaining, _ZELLIJ_PANE_MARKER_POLL_SECONDS)
                                        )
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
                                time.sleep(_ZELLIJ_PANE_MARKER_POLL_SECONDS)
                    except (RuntimeError, OSError, subprocess.TimeoutExpired) as launch_error:
                        error = launch_error

                    if pane_id := _cancel_or_find_pane(marker):
                        if pane_id == "missing":
                            raise RuntimeError(
                                f"{prefix}Executable {checked_executable!r} is not available in the Zellij pane."
                            )
                        pane_id = _format_zellij_pane_id(pane_id)
                        if client is not None:
                            try:
                                if pane_callback is not None:
                                    pane_callback(pane_id)
                                client.communicate()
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


def _read_zellij_panes(session: str) -> list[dict[str, object]]:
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
            timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.CalledProcessError as error:
        details = (error.stderr or "").strip() or (error.stdout or "").strip()
        raise RuntimeError(
            f"Failed to list Zellij panes for {session}: {details or error.returncode}"
        ) from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"Failed to list Zellij panes for {session}: no answer within "
            f"{_ZELLIJ_COMMAND_TIMEOUT_SECONDS:.0f}s"
        ) from error
    try:
        panes = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"Failed to parse Zellij pane JSON: {error.msg}") from error
    if not isinstance(panes, list):
        raise RuntimeError("Zellij pane JSON must be a list.")
    return [pane for pane in panes if isinstance(pane, dict)]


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

    def exec_zellij_wrapped_workdash(
        self,
        argv: Sequence[str] | None,
        preflight: Callable[[], WorkdashConfig | None] = lambda: None,
        *,
        attach_only: bool = False,
        current_session: str | None = None,
        bind_address: tuple[str, int] | None = None,
    ) -> bool:
        """Attach to a live dashboard, or start one unless setup is still needed.

        Return whether startup was handled if control stays with the caller.
        Attach-only calls do not run preflight.
        """
        zellij = _resolve_zellij_binary()

        # The control API speaks to this module, so these imports arrive late.
        from .control.client import probe_dashboard_session
        from .control.session import (
            WorkdashControlError,
            is_workdash_session_name,
            server_address,
            session_name_for_address,
        )

        original_args = list(argv) if argv is not None else sys.argv[1:]
        # Managed sessions bind using Zellij's inherited environment.
        workdash_args = []
        skip_host_value = False
        for arg in original_args:
            if skip_host_value:
                skip_host_value = False
            elif arg == "--host":
                skip_host_value = True
            elif not arg.startswith("--host="):
                workdash_args.append(arg)
        host, port = bind_address or server_address()
        address = f"{host}:{port}"
        session_name = current_session or session_name_for_address(host, port)
        managed_session = is_workdash_session_name(session_name)
        if not managed_session:
            workdash_args.extend(["--host", address])
        workdash_command = _build_direct_workdash_command(["--persistent-pane", *workdash_args])
        try:
            result = subprocess.run(
                [zellij, "list-sessions", "--no-formatting"],
                capture_output=True,
                text=True,
                check=True,
            )
            sessions = {
                line.split(" [Created ", 1)[0]: "(EXITED" in line
                for line in result.stdout.splitlines()
            }
        except OSError as error:
            raise RuntimeError(f"Failed to list Zellij sessions: {error}") from error
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            if "no active zellij sessions found" not in details.lower():
                raise RuntimeError(
                    f"Failed to list Zellij sessions: {details or error.returncode}"
                ) from error
            sessions = {}

        if attach_only and sessions.get(session_name, True):
            return False
        reuse_pane_id = None
        recorded = (
            recorded_dashboard_address(session_name)
            if current_session or sessions.get(session_name) is False
            else None
        )
        hint = recorded.address if recorded else None
        candidates = (address,)
        if hint and hint != address:
            candidates = (hint, address) if current_session else (address, hint)
        hint_problem = None
        for candidate in candidates:
            try:
                identity = probe_dashboard_session(candidate)
            except WorkdashControlError as error:
                if candidate != address:
                    hint_problem = f"Probe failed: {error}"
                    continue
                if error.code == "version_mismatch":
                    raise
                raise RuntimeError(
                    f"Cannot tell whether a Workdash dashboard is running at {address}: {error}"
                ) from error
            if identity is None:
                continue
            reported_session, reported_pane_id = identity
            if reported_session != session_name:
                if candidate != address:
                    hint_problem = f"The responder reported Zellij session {reported_session!r}."
                continue
            if reported_pane_id is None:
                print(
                    "Warning: Dashboard reconciliation skipped: the running Workdash did not "
                    "report its TUI pane ID; new options are ignored.",
                    file=sys.stderr,
                    flush=True,
                )
                if current_session:
                    return True
                try:
                    os.execvp(zellij, [zellij, "attach", session_name])
                except OSError as error:
                    raise RuntimeError(
                        f"Failed to attach to Zellij session {session_name}: {error}"
                    ) from error
            reuse_pane_id = reported_pane_id
            address = candidate
            break
        else:
            if recorded and recorded.process_is_alive():
                if hint_problem:
                    raise RuntimeError(
                        f"Cannot confirm a dashboard for Zellij session {session_name} at its "
                        f"recorded address {hint}. {hint_problem} Retry in a moment, or restart "
                        "the dashboard in this session if it is stuck."
                    )
                raise RuntimeError(
                    f"Workdash startup is in progress in Zellij session {session_name} "
                    f"at {hint}. Retry in a moment."
                )
        if attach_only and reuse_pane_id is None:
            return False
        if reuse_pane_id is not None or session_name in sessions:
            config = None
            if reuse_pane_id is None:
                if sessions[session_name]:
                    try:
                        # Attach's boolean options can toggle twice; layout options override config.
                        subprocess.run(
                            [
                                zellij,
                                "--layout-string",
                                "session_serialization true\ndisable_session_metadata false\nlayout {}",
                                "attach",
                                "-b",
                                session_name,
                            ],
                            check=True,
                            capture_output=True,
                            text=True,
                            env={**os.environ, "WORKDASH_HOST": address},
                        )
                    except OSError as error:
                        raise RuntimeError(f"Failed to recover Zellij session: {error}") from error
                    except subprocess.CalledProcessError as error:
                        details = (error.stderr or "").strip() or (error.stdout or "").strip()
                        raise RuntimeError(
                            f"Failed to recover Zellij session: {details or error.returncode}"
                        ) from error
                config = preflight()
                if config is None:
                    return False
            if reuse_pane_id is not None:
                message = "Workdash is already running; new options are ignored."
                print(message if current_session else f"{message} Attaching...", flush=True)
                if not current_session:
                    time.sleep(1)

            # Use Zellij's inherited address when the managed TUI is not running yet.
            assistant_address = address if reuse_pane_id or not managed_session else None
            if current_session:
                pane_id, _ = self._reconcile_dashboard(
                    zellij, session_name, workdash_command, config, assistant_address, reuse_pane_id
                )
                self.focus_zellij_pane(session_name, pane_id)
                return True
            self._attach_and_focus_dashboard(
                zellij, session_name, workdash_command, config, assistant_address, reuse_pane_id
            )
        config = preflight()
        if config is None:
            return False
        layout_path = _write_zellij_startup_layout(
            workdash_command,
            session_name=session_name,
            config=config,
        )
        try:
            os.execvpe(
                zellij, [zellij, "--layout", layout_path], {**os.environ, "WORKDASH_HOST": address}
            )
        except OSError as error:
            raise RuntimeError(f"failed to start zellij: {error}") from error
        raise AssertionError("os.execvpe returned unexpectedly")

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
    ) -> None:
        """Run a command in a new Zellij pane and wait for it to exit."""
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
        )
        if pane_id is None:
            raise RuntimeError(f"{context}: the Zellij pane never ran")

    @staticmethod
    def focus_zellij_pane(session: str, pane_id: str) -> None:
        """Focus a Zellij pane by its ID, succeeding if it already has focus."""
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
                timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"Timed out focusing Zellij pane {pane_id} in {session}") from error
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip() or (error.stdout or "").strip()
            if details == f"Pane Terminal({pane_id.removeprefix('terminal_')}) is already focused":
                return
            raise RuntimeError(
                f"Failed to focus Zellij pane {pane_id} in {session}: {details or error.returncode}"
            ) from error
        except OSError as error:
            raise RuntimeError(
                f"Failed to focus Zellij pane {pane_id} in {session}: {error}"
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

    def move_live_panes_to_group_tab(
        self,
        session: str,
        pane_ids: Sequence[object],
        group: str,
        *,
        context: str,
    ) -> dict[str, object]:
        """Move existing live panes into a named tab without restarting them."""

        if not isinstance(group, str) or not group:
            raise RuntimeError(f"{context}: moving panes requires a target tab name.")
        return self._move_live_panes_to_tab(session, pane_ids, group, context=context)

    def _move_live_panes_to_tab(
        self,
        session: str,
        pane_ids: Sequence[object],
        destination: str | tuple[str, str],
        *,
        context: str,
    ) -> dict[str, object]:
        if not session:
            raise RuntimeError(f"{context}: moving panes requires a selected Zellij session.")

        requested = [_format_zellij_pane_id(pane_id) for pane_id in pane_ids]
        if not requested or any(pane_id is None for pane_id in requested):
            raise RuntimeError(f"{context}: moving panes requires at least one valid pane id.")
        requested = [pane_id for pane_id in requested if pane_id is not None]

        zellij = _resolve_zellij_binary()
        plugin_path = Path(__file__).with_name("plugins") / "move_panes.wasm"
        if not plugin_path.is_file():
            raise RuntimeError(f"{context}: missing required Zellij move plugin {plugin_path}.")

        panes = self.load_zellij_panes(session)
        live_panes: list[dict[str, object]] = []
        for pane_id in requested:
            pane = find_zellij_pane(panes, pane_id)
            if pane is None or not (
                is_live_zellij_pane(pane)
                or (pane.get("is_plugin") is True and pane.get("exited") is not True)
            ):
                raise RuntimeError(f"{context}: pane {pane_id} is not a live pane.")
            live_panes.append(pane)

        if isinstance(destination, str):
            group = destination
            target_tab_id = self._group_tab_id(zellij, session, group, context=context)
            assert target_tab_id is not None
        else:
            target_tab_id, group = destination
        # The move plugin consumes Zellij's tab identifier from list-panes.
        # tab_position can differ after tab closes, so do not derive one from the other.
        if all(str(pane.get("tab_id")) == target_tab_id for pane in live_panes):
            return {"pane_ids": requested, "tab_name": group, "tab_id": target_tab_id}

        def start_plugin(panes_to_move: Sequence[str], status_file: Path, status_dir: str) -> str:
            status_file.unlink(missing_ok=True)
            pane_numbers = []
            for pane_id in panes_to_move:
                prefix, _, suffix = pane_id.partition("_")
                if prefix not in ("terminal", "plugin") or not suffix.isdecimal():
                    raise RuntimeError(f"{context}: Invalid Zellij pane id {pane_id!r}.")
                pane_numbers.append(pane_id)
            try:
                plugin_launch = subprocess.run(
                    [
                        zellij,
                        "--session",
                        session,
                        "action",
                        "new-pane",
                        "--plugin",
                        f"file:{plugin_path}",
                        "--floating",
                        "--name",
                        "workdash-move-panes",
                        "--cwd",
                        status_dir,
                        "--skip-plugin-cache",
                        "--configuration",
                        "pane_ids=" + "|".join(pane_numbers) + f",target_tab_id={target_tab_id}",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as error:
                details = (error.stderr or "").strip() or (error.stdout or "").strip()
                raise RuntimeError(
                    f"{context}: failed to start the Zellij move plugin: {details or error.returncode}"
                ) from error
            launch_output = f"{plugin_launch.stdout}\n{plugin_launch.stderr}"
            plugin_match = re.search(r"\bplugin_\d+\b", launch_output)
            if plugin_match is not None:
                return plugin_match.group(0)
            numeric_match = re.search(r"\b\d+\b", launch_output)
            if numeric_match is not None:
                return f"plugin_{numeric_match.group(0)}"
            return ""

        def plugin_status(status_file: Path) -> str:
            with suppress(OSError):
                status = status_file.read_text(encoding="utf-8").strip().lower()
                if status in {
                    "permission_refused",
                    "permission_granted",
                    "waiting_permission",
                    "target_missing",
                    "target_diverged",
                }:
                    return status
            return "waiting_permission"

        with tempfile.TemporaryDirectory(prefix="workdash-move-status-") as status_dir:
            status_file = Path(status_dir) / "status"

            permission_plugin = ""
            try:
                permission_plugin = start_plugin([], status_file, status_dir)
                deadline = time.monotonic() + _MOVE_PANES_TIMEOUT_SECONDS
                while True:
                    status = plugin_status(status_file)
                    if status == "permission_granted":
                        break
                    if status == "permission_refused":
                        raise RuntimeError(
                            f"{context}: Zellij permission was refused; panes were not moved."
                        )
                    if time.monotonic() >= deadline:
                        raise RuntimeError(
                            f"{context}: Zellij timed out waiting for plugin permission approval; "
                            "retry and respond to the new plugin permission prompt in the session."
                        )
                    time.sleep(_MOVE_PANES_POLL_SECONDS)
            finally:
                if permission_plugin:
                    with suppress(RuntimeError):
                        self.close_zellij_pane(session, permission_plugin)

            move_plugin = ""
            try:
                move_plugin = start_plugin(requested, status_file, status_dir)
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
                            or (pane.get("is_plugin") is True and pane.get("exited") is not True)
                        )
                    ]
                    if len(moved_panes) != len(requested):
                        raise RuntimeError(
                            f"{context}: a pane disappeared while Workdash was moving it."
                        )
                    if all(str(pane.get("tab_id")) == target_tab_id for pane in moved_panes):
                        return {
                            "pane_ids": requested,
                            "tab_name": group,
                            "tab_id": target_tab_id,
                        }
                    status = plugin_status(status_file)
                    if status == "permission_refused":
                        raise RuntimeError(
                            f"{context}: Zellij permission was refused; panes were not moved."
                        )
                    if status == "target_missing":
                        raise RuntimeError(f"{context}: target tab {group!r} no longer exists.")
                    if status == "target_diverged":
                        raise RuntimeError(
                            f"{context}: cannot move panes to tab {group!r}: Zellij tab ID differs from its position; panes were not moved."
                        )
                    time.sleep(_MOVE_PANES_POLL_SECONDS)
            finally:
                if move_plugin:
                    with suppress(RuntimeError):
                        self.close_zellij_pane(session, move_plugin)

            raise RuntimeError(
                f"{context}: Zellij approved plugin permission, but panes were not moved "
                f"to tab {group!r}."
            )

    def _start_dashboard_tui(
        self,
        session_name: str,
        dashboard_command: list[str],
        panes: list[dict[str, object]],
    ) -> tuple[str, object]:
        tab = next(
            (pane.get("tab_id") for pane in panes if pane.get("tab_name") == "dashboard"), None
        )
        pane_id = _launch_zellij_pane(
            dashboard_command,
            context="Failed to start dashboard in Zellij",
            zellij_session=session_name,
            tab_id=tab,
            new_tab_layout=_DASHBOARD_NEW_TAB_LAYOUT if tab is None else None,
            name="workdash tui",
        )
        if pane_id is None:
            raise RuntimeError("Failed to start dashboard in Zellij: the pane never ran")
        if tab is None:
            pane = find_zellij_pane(self.load_zellij_panes(session_name), pane_id)
            if pane is None or (tab := pane.get("tab_id")) is None:
                raise RuntimeError("Failed to find the newly started dashboard pane in Zellij")
        return pane_id, tab

    def _reconcile_dashboard(
        self,
        binary: str,
        session: str,
        dashboard_command: list[str],
        config: WorkdashConfig | None,
        assistant_address: str | None,
        reuse_pane_id: str | None,
    ) -> tuple[str, object]:
        panes = self.load_zellij_panes(session)
        roles = {
            "workdash tui": "tui",
            "workdash assistant": "assistant",
            "workdash agent": "assistant",
        }
        assistant_id = None
        exited_ids = []
        for pane in panes:
            role = roles.get(pane.get("title"))
            if (
                role is None
                or pane.get("is_plugin") is True
                or _format_zellij_pane_id(pane.get("id")) == reuse_pane_id
            ):
                continue
            if not is_live_zellij_pane(pane):
                if (exited_id := _format_zellij_pane_id(pane.get("id"))) is not None:
                    exited_ids.append(exited_id)
            elif role == "assistant" and assistant_id is None:
                assistant_id = f"terminal_{pane['id']}"

        if reuse_pane_id is None:
            pane_id, tab_id = self._start_dashboard_tui(session, dashboard_command, panes)
        else:
            pane_id = reuse_pane_id
            tui = find_zellij_pane(panes, pane_id)
            if tui is None or not is_live_zellij_pane(tui):
                raise RuntimeError(
                    "Workdash is running but its TUI pane is missing; cannot start a second server"
                )
            tab_id = tui.get("tab_id") if tui.get("tab_name") == "dashboard" else None
        for exited_id in exited_ids:
            self.close_zellij_pane(session, exited_id)

        if tab_id is None:
            moved = self.move_live_panes_to_group_tab(
                session, [pane_id], "dashboard", context="Failed to restore dashboard TUI"
            )
            tab_id = moved["tab_id"]
        prefix = [binary, "--session", session, "action"]
        dashboard_ids = {pane_id, assistant_id}
        if not self._move_unrelated_dashboard_panes(session, tab_id, dashboard_ids):
            # With unrelated panes still present, leave their layout alone.
            try:
                panes = self._leave_dashboard_fullscreen(prefix, session, tab_id, dashboard_ids)
                if assistant_id is None:
                    tiled = [
                        pane
                        for pane in panes
                        if str(pane.get("tab_id")) == str(tab_id)
                        and not pane.get("is_floating")
                        and not pane.get("is_suppressed")
                        and not (pane.get("is_plugin") and pane.get("is_selectable") is False)
                    ]
                    if len(tiled) == 1 and find_zellij_pane(tiled, pane_id) is not None:
                        self._start_dashboard_assistant(
                            session, tab_id, config, assistant_address, split_from=pane_id
                        )
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Warning: {error}", file=sys.stderr, flush=True)
            return pane_id, tab_id

        panes = self._leave_dashboard_fullscreen(prefix, session, tab_id, dashboard_ids)
        if assistant_id is None:
            self._tile_dashboard_tui(prefix, session, panes, pane_id)
            self._start_dashboard_assistant(session, tab_id, config, assistant_address)
        else:
            self._repair_dashboard_split(prefix, session, panes, tab_id, pane_id, assistant_id)
        return pane_id, tab_id

    def _move_unrelated_dashboard_panes(
        self, session: str, tab_id: object, dashboard_ids: set[str | None]
    ) -> bool:
        pane_ids = []
        for pane in self.load_zellij_panes(session):
            if (
                pane.get("tab_name") != "dashboard"
                or str(pane.get("tab_id")) != str(tab_id)
                or pane.get("id") is None
            ):
                continue
            if pane.get("is_plugin") is True:
                if (
                    pane.get("is_selectable") is not False
                    and pane.get("is_suppressed") is not True
                    and pane.get("exited") is not True
                ):
                    pane_ids.append(f"plugin_{pane['id']}")
            elif is_live_zellij_pane(pane):
                pane_id = f"terminal_{pane['id']}"
                if pane_id not in dashboard_ids:
                    pane_ids.append(pane_id)
        if pane_ids:
            try:
                self.move_live_panes_to_group_tab(
                    session, pane_ids, "user", context="Failed to move unrelated dashboard panes"
                )
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Warning: Dashboard cleanup skipped: {error}", file=sys.stderr, flush=True)
                return False
        return True

    def _leave_dashboard_fullscreen(
        self, prefix: list[str], session: str, tab_id: object, dashboard_ids: set[str | None]
    ) -> list[dict[str, object]]:
        for pane in self.load_zellij_panes(session):
            if not pane.get("is_fullscreen") or str(pane.get("tab_id")) != str(tab_id):
                continue
            fullscreen_id = _format_zellij_pane_id(pane.get("id"))
            if (
                pane.get("is_plugin") is not True
                and fullscreen_id is not None
                and fullscreen_id in dashboard_ids
            ):
                _run_launch_command(
                    [*prefix, "toggle-fullscreen", "--pane-id", fullscreen_id],
                    context="Failed to restore dashboard layout",
                )
            break
        return self.load_zellij_panes(session)

    def _repair_dashboard_split(
        self,
        prefix: list[str],
        session: str,
        panes: list[dict[str, object]],
        tab_id: object,
        tui_id: str,
        assistant_id: str,
    ) -> None:
        def toggle_assistant_floating() -> None:
            _run_launch_command(
                [*prefix, "toggle-pane-embed-or-floating", "--pane-id", assistant_id],
                context="Failed to restore dashboard layout",
            )

        assistant = find_zellij_pane(panes, assistant_id)
        if assistant is None or not is_live_zellij_pane(assistant):
            raise RuntimeError(f"Failed to restore dashboard assistant: {assistant_id} is not live")
        if assistant.get("title") == "workdash agent":
            _run_launch_command(
                [*prefix, "rename-pane", "-p", assistant_id, "workdash assistant"],
                context="Failed to rename dashboard assistant",
            )
        if str(assistant.get("tab_id")) != str(tab_id):
            self._move_live_panes_to_tab(
                session,
                [assistant_id],
                (str(tab_id), "dashboard"),
                context="Failed to restore dashboard assistant",
            )
            panes = self.load_zellij_panes(session)

        panes = self._tile_dashboard_tui(prefix, session, panes, tui_id)

        def is_dashboard_split() -> bool:
            top = find_zellij_pane(panes, tui_id)
            bottom = find_zellij_pane(panes, assistant_id)
            return bool(
                top
                and bottom
                and all(
                    is_live_zellij_pane(p)
                    and str(p.get("tab_id")) == str(tab_id)
                    and not p.get("is_floating")
                    and not p.get("is_fullscreen")
                    for p in (top, bottom)
                )
                and top.get("pane_x") == bottom.get("pane_x")
                and top.get("pane_columns") == bottom.get("pane_columns")
                and top.get("pane_y", 0) < bottom.get("pane_y", 0)
            )

        if not is_dashboard_split():
            assistant = find_zellij_pane(panes, assistant_id)
            if assistant is None:
                raise RuntimeError("Failed to restore dashboard layout: assistant pane is missing")
            # Zellij chooses the split direction when re-embedding.
            if not assistant.get("is_floating"):
                toggle_assistant_floating()
            toggle_assistant_floating()
            panes = self.load_zellij_panes(session)
        if not is_dashboard_split():
            # A dashboard added to an existing session starts with just one pane,
            # so its BASE layout cannot restore a two-pane split.
            for layout in (_DASHBOARD_SPLIT_LAYOUT, "BASE"):
                try:
                    _run_launch_command(
                        [*prefix, "apply-tiled-swap-layout", "--tab-id", str(tab_id), layout],
                        context="Failed to restore dashboard layout",
                    )
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    if f"Tiled swap layout not found or incompatible: {layout}" in str(error):
                        continue
                    print(
                        f"Warning: TUI is not above the assistant; {error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    return
                else:
                    panes = self.load_zellij_panes(session)
                    break
        if not is_dashboard_split():
            print(
                "Warning: TUI is not above the assistant; "
                "Zellij could not restore the dashboard split.",
                file=sys.stderr,
                flush=True,
            )

    def _tile_dashboard_tui(
        self, prefix: list[str], session: str, panes: list[dict[str, object]], tui_id: str
    ) -> list[dict[str, object]]:
        tui = find_zellij_pane(panes, tui_id)
        if tui is not None and tui.get("is_floating"):
            _run_launch_command(
                [*prefix, "toggle-pane-embed-or-floating", "--pane-id", tui_id],
                context="Failed to restore dashboard layout",
            )
            return self.load_zellij_panes(session)
        return panes

    def _start_dashboard_assistant(
        self,
        session: str,
        tab_id: object,
        config: WorkdashConfig | None,
        address: str | None,
        *,
        split_from: str | None = None,
    ) -> None:
        if config is None:
            from .config import load_config

            config = load_config().require_valid()
        command, workdir = _configured_assistant_launch(config, address=address)
        if split_from is not None:
            # The split needs the tiled TUI focused, not a remaining floating pane.
            self.focus_zellij_pane(session, split_from)
        pane_id = _launch_zellij_pane(
            command,
            context="Failed to restore dashboard assistant",
            zellij_session=session,
            cwd=workdir,
            tab_id=tab_id,
            direction="down",
            name="workdash assistant",
        )
        if pane_id is None:
            raise RuntimeError("Failed to restore dashboard assistant: the pane never ran")

    def _attach_and_focus_dashboard(
        self,
        binary: str,
        session: str,
        dashboard_command: list[str],
        config: WorkdashConfig | None,
        assistant_address: str | None,
        reuse_pane_id: str | None,
    ) -> Never:
        prefix = [binary, "--session", session, "action"]

        def action(*args: str) -> subprocess.CompletedProcess:
            context = f"Failed to run Zellij {args[0]} in {session}"
            try:
                return _run_launch_command(
                    [*prefix, *args], context=context, timeout=_ZELLIJ_COMMAND_TIMEOUT_SECONDS
                )
            except OSError as error:
                raise RuntimeError(f"{context}: {error}") from error

        def clients() -> list[list[str]]:
            return [
                line.split()
                for line in action("list-clients").stdout.splitlines()[1:]
                if line.strip()
            ]

        existing_clients = {row[0] for row in clients()}
        try:
            client = subprocess.Popen([binary, "attach", session])
        except OSError as error:
            raise RuntimeError(f"Failed to attach to Zellij session {session}: {error}") from error
        previous = {
            sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGQUIT)
        }
        try:
            try:
                # Pane moves need an attached client to approve plugin permissions.
                for _ in range(20):
                    if any(row[0] not in existing_clients for row in clients()):
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError(f"Timed out waiting for a Zellij client in {session}")
                pane_id, tab_id = self._reconcile_dashboard(
                    binary, session, dashboard_command, config, assistant_address, reuse_pane_id
                )
                action("go-to-tab-by-id", str(tab_id))
                self.focus_zellij_pane(session, pane_id)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                client.terminate()
                client.wait()
                raise

            # Zellij may ignore pane-ID focus until a reattached client sends input.
            if not existing_clients:
                with suppress(OSError, RuntimeError, subprocess.SubprocessError):
                    tab_panes = {
                        f"{'plugin' if pane.get('is_plugin') else 'terminal'}_{pane['id']}"
                        for pane in self.load_zellij_panes(session)
                        if str(pane.get("tab_id")) == str(tab_id) and pane.get("id") is not None
                    }
                    for _ in range(len(tab_panes)):
                        rows = clients()
                        if len(rows) != 1 or len(rows[0]) < 2:
                            break
                        focused = rows[0][1]
                        if focused == pane_id or focused not in tab_panes:
                            break
                        action("focus-next-pane")
            raise SystemExit(client.wait())
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def _group_tab_id(
        self, zellij: str, session: str, group: str | None, *, context: str
    ) -> str | None:
        """Return the tab ID named ``group``, creating that tab when it does not exist."""

        if group is None:
            return None
        if not session:
            raise RuntimeError(f"{context}: grouping requires a selected Zellij session.")
        with _GROUP_TAB_LOCK:
            tab_id = next(
                (
                    pane.get("tab_id")
                    for pane in self.load_zellij_panes(session)
                    if pane.get("tab_name") == group
                ),
                None,
            )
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
