"""Top-level app entrypoint."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from . import __version__, launcher
from .backend import SuggestionMarkers, WorkdashBackend
from .birdview import DEFAULT_TOP, FORMATS
from .config import (
    CONFIG_PATH,
    ZELLIJ_VERSION,
    WorkdashConfig,
    WorkdashConfigValidationError,
    configure,
    install_dependencies,
    load_config,
)
from .control.client import WorkdashControlClient
from .control.session import (
    WorkdashControlError,
    WorkdashSession,
    format_short_item_label,
    format_work_item_id,
    parse_item_target,
    server_address,
    session_name_for_address,
    show_config_payload,
)
from .dashboard_record import DashboardRecord, DashboardRecords
from .github_client import GitHubClient
from .launcher import (
    inject_workdash_local_bin_into_path,
    open_in_browser,
    open_item_document,
    open_markdown,
)
from .models import WorkItem, WorkItemType, format_type_label
from .repo_worktree import ensure_worktree
from .tui.app import WorkdashApp


def main(argv: Sequence[str] | None = None) -> int:
    """Run the app entrypoint with backend data orchestration."""

    options = _parse_args(argv)
    if options.debug:
        logging.basicConfig(level=logging.DEBUG)

    if options.dependencies:
        try:
            install_dependencies(CONFIG_PATH)
        except KeyboardInterrupt:
            print("Dependency installation cancelled.", file=sys.stderr, flush=True)
            return 130
        except (RuntimeError, OSError, EOFError) as error:
            # Keep the log readable when stdout is block-buffered: the progress
            # prints must precede the error, not trail it.
            sys.stdout.flush()
            print(f"Error: {error}", file=sys.stderr, flush=True)
            return 1
        return 0
    if options.configure:
        return _run_configure()

    if options.command in {
        "list",
        "info",
        "birdview",
        "ready",
        "dispatch",
        "autodispatch",
        "autodispatch-stop",
        "analyze",
        "review",
        "chat",
        "code",
        "edit",
        "read",
        "write",
        "todo",
        "close",
        "terminal",
        "create",
        "block",
    }:
        return _run_server_backed_command(WorkdashCommands(host=options.host), options)
    if options.command == "view":
        from .view import run_view

        inject_workdash_local_bin_into_path()
        return run_view(options.target, item_target=options.view_target)
    if options.command == "branchdiff":
        from .branchdiff import run_branchdiff

        inject_workdash_local_bin_into_path()
        return run_branchdiff(target=options.target, pull_request_ref=options.pull_request_ref)
    if options.command == "branchinfo":
        from .branchinfo import run_branchinfo

        return run_branchinfo()
    control_address = options.control_address
    assert control_address is not None
    if options.command == "show-config":
        return WorkdashCommands().show_config(
            address=control_address, json_output=options.json_output
        )

    if options.persistent_pane or os.getenv("ZELLIJ"):
        return _run_dashboard_tui(options, control_address)
    return _launch_dashboard(options, control_address)


@dataclass(frozen=True)
class CLIOptions:
    """CLI configuration available during plumbing phases."""

    debug: bool
    refresh: bool
    configure: bool
    dependencies: bool
    json_output: bool
    persistent_pane: bool = False
    command: str | None = None
    target: str | None = None
    view_target: str | None = None
    pull_request_ref: tuple[str, int] | None = None
    agent: str | None = None
    editor: str | None = None
    group: str | None = None
    include_all_panes: bool = False
    pane_id: str | None = None
    text: str | None = None
    body: str | None = None
    parent: str | None = None
    repo: str | None = None
    title: str | None = None
    body_file: str | None = None
    blocked_by: str | None = None
    close_todo: str | None = None
    full: bool = False
    raw: bool = False
    autostart: bool = False
    autoclose: bool = False
    automerge: bool = False
    host: str = "127.0.0.1"
    control_address: tuple[str, int] | None = None
    top: int = DEFAULT_TOP
    summarize: bool = False
    output_format: str = "telegram"


class WorkdashCommands:
    """Commands that share Workdash config, backend, and server-backed clients."""

    def __init__(self, *, host: str = "127.0.0.1") -> None:
        self._config: WorkdashConfig | None = None
        self._backend: WorkdashBackend | None = None
        self._github_client: GitHubClient | None = None
        self._client = WorkdashControlClient(host)

    def list_items(self, *, json_output: bool, refresh: bool = False) -> int:
        """List work items through the local Workdash server."""

        try:
            result = self._client.request("list", {"refresh": refresh})
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_work_items_result(result)
        return 0

    def info(self, *, json_output: bool, include_all_panes: bool) -> int:
        """Report live panes through the local Workdash server."""

        try:
            result = self._client.request("info", {"panes": "all" if include_all_panes else "work"})
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_pane_info(result)
        return 0

    def birdview(self, *, top: int, output_format: str) -> int:
        try:
            result = self._client.request("birdview", {"top": top, "format": output_format})
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        print(
            json.dumps(result, ensure_ascii=False, indent=2)
            if output_format == "json"
            else result["text"]
        )
        return 0

    def analyze_cli(
        self, *, target: str, agent: str | None, group: str | None, json_output: bool
    ) -> int:
        """Analyze a current work item through the local Workdash server."""

        payload: dict[str, object] = {"target": target, "agent": agent}
        if group is not None:
            payload["group"] = group
        try:
            result = self._client.request("analyze", payload)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        try:
            result = _with_analysis_url(result)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_analysis_result(result)
        return 0

    def review_cli(
        self, *, target: str, agent: str | None, group: str | None, json_output: bool
    ) -> int:
        """Review a pull request through the local Workdash server."""
        payload: dict[str, object] = {"target": target, "agent": agent}
        if group is not None:
            payload["group"] = group
        try:
            result = self._client.request("review", payload)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        elif result["status"] == "nothing_to_review":
            print("No open pull request to review.")
        else:
            print(
                f"Review started: {result['item_id']}\nAgent: {result['agent']}"
                f"\nDocument (on server): {result['document_path']}"
            )
        return 0

    def chat_cli(
        self, *, project: str, agent: str | None, group: str | None, json_output: bool
    ) -> int:
        """Open or reuse a read-only project chat through the Workdash server."""
        payload: dict[str, object] = {"project": project, "agent": agent}
        if group is not None:
            payload["group"] = group
        try:
            result = self._client.request("chat", payload)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            message = (
                "Chat already running"
                if result["status"] == "already_running"
                else "Read-only chat opened"
            )
            print(f"{message} for {result['project']}: {result['pane_id']}")
        return 0

    def code_cli(
        self,
        *,
        target: str,
        agent: str | None,
        group: str | None,
        json_output: bool,
        autostart: bool = False,
        autoclose: bool = False,
    ) -> int:
        """Launch a coding agent through the local Workdash server."""

        payload: dict[str, object] = {"target": target, "agent": agent}
        if autostart or autoclose:
            payload["autostart"] = True
        if group is not None:
            payload["group"] = group
        if autoclose:
            payload["autoclose"] = True
        try:
            result = self._client.request("code", payload)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_code_result(result)
        return 0

    def edit_cli(self, *, target: str, editor: str | None, json_output: bool) -> int:
        """Open a configured editor through the local Workdash server."""

        payload: dict[str, object] = {"target": target, "editor": editor}
        try:
            result = self._client.request("edit", payload)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_edit_result(result)
        return 0

    def terminal_cli(self, *, target: str, group: str | None, json_output: bool) -> int:
        """Launch a terminal through the local Workdash server."""

        payload: dict[str, object] = {"target": target}
        if group is not None:
            payload["group"] = group
        try:
            result = self._client.request("terminal", payload)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_terminal_result(result)
        return 0

    def ready_cli(self, *, scope: str, json_output: bool) -> int:
        """Report the ready work of a scope through the local Workdash server."""

        try:
            result = self._client.request("ready", {"scope": scope})
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_ready_result(result)
        return 0

    def dispatch_cli(
        self, *, scope: str, agent: str | None, group: str | None, json_output: bool
    ) -> int:
        """Dispatch one ready issue through the Workdash server."""
        payload = {"scope": scope, "agent": agent}
        if group is not None:
            payload["group"] = group
        try:
            result = self._client.request("dispatch", payload)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        elif result["status"] == "no_ready_task":
            print("No ready work found.")
            _print_blockers(result)
        else:
            _print_code_result(result)
            print(f"Action: {result['action']}")
            print(f"Reasons: {', '.join(result['reasons'])}")
        return 0

    def autodispatch_cli(
        self,
        *,
        target: str,
        agent: str | None,
        group: str | None,
        stop: bool,
        json_output: bool,
        automerge: bool = False,
    ) -> int:
        try:
            result = (
                self._client.request("autodispatch_stop", {"id": target})
                if stop
                else self._client.start_autodispatch(
                    target, agent=agent, group=group, automerge=automerge
                )
            )
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if result is None:
            print("Autodispatch session was replaced or removed.", file=sys.stderr)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            print(
                f"Autodispatch {result['id']}: {result['status']} ({result['scope']}, {result['group'] or 'automatic'})"
            )
            if result.get("outcome"):
                print(result["outcome"])
            if result.get("error"):
                print(f"Error: {result['error']}", file=sys.stderr, flush=True)
        return 1 if not stop and result["status"] == "failed" else 0

    def todo_cli(
        self,
        *,
        text: str,
        target: str | None,
        json_output: bool,
        body: str | None = None,
        close: str | None = None,
    ) -> int:
        """Capture a todo through the local Workdash server."""

        payload = {"text": text, "target": target}
        if body is not None:
            payload["body"] = body
        try:
            result = (
                self._client.request("todo_close", {"item": close})
                if close is not None
                else self._client.request("todo", payload)
            )
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        elif close is not None:
            print(f"Closed {result['item_id']}: {result['url']}")
        else:
            _print_todo_result(result)
        return 0

    def create_cli(
        self, *, parent: str, repo: str, title: str, body_file: str, json_output: bool
    ) -> int:
        """Create a GitHub issue through the Workdash server.

        The Markdown body is read here on the client machine; the server only
        receives the body text.
        """

        if not title.strip():
            print("Error: --title must not be empty.", file=sys.stderr, flush=True)
            return 1
        try:
            body = (
                sys.stdin.read()
                if body_file == "-"
                else Path(body_file).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError) as error:
            print(
                f"Error: Cannot read the body file {body_file!r}: {error}",
                file=sys.stderr,
                flush=True,
            )
            return 1
        if not body.strip():
            print("Error: The body file content must not be empty.", file=sys.stderr, flush=True)
            return 1
        payload = {"parent": parent, "repo": repo, "title": title, "body": body}
        try:
            result = self._client.request("create", payload)
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_create_result(result)
        return 0

    def block_cli(self, *, issue: str, blocked_by: str, json_output: bool) -> int:
        """Record an issue prerequisite through the Workdash server."""

        try:
            result = self._client.request("block", {"issue": issue, "blocked_by": blocked_by})
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            issue_label = format_short_item_label(result["issue"]["url"])
            blocker_label = format_short_item_label(result["blocked_by"]["url"])
            suffix = " (already exists)" if result["status"] == "already_exists" else ""
            print(f"{issue_label} is blocked by {blocker_label}{suffix}")
        return 0

    def read_pane(self, *, pane_id: str, full: bool, json_output: bool) -> int:
        """Read pane content through the local Workdash server."""

        try:
            result = self._client.request("pane/content", {"pane_id": pane_id, "full": full})
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            content = str(result.get("content") or "")
            print(content, end="" if content.endswith("\n") else "\n")
        return 0

    def write_pane(self, *, pane_id: str, text: str, raw: bool, json_output: bool) -> int:
        """Send pane input through the local Workdash server."""

        try:
            result = self._client.request(
                "pane/send", {"pane_id": pane_id, "data": text, "raw": raw}
            )
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            print(
                f"Accepted input for {result['pane_id']} (raw: {'yes' if result['raw'] else 'no'})."
            )
        return 0

    def close_pane(self, *, pane_id: str, json_output: bool) -> int:
        """Close a pane through the local Workdash server."""

        try:
            result = self._client.request("pane/close", {"pane_id": pane_id})
        except WorkdashControlError as error:
            _print_control_error(error)
            return 1
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            print(f"Accepted close for {result['pane_id']}.")
        return 0

    def show_config(self, *, address: tuple[str, int], json_output: bool) -> int:
        """Show configured automation choices without requiring the server."""

        try:
            config = load_config().require_valid()
        except WorkdashConfigValidationError as error:
            _print_config_validation_error(error)
            return 1
        result = show_config_payload(config, address=address)
        if json_output:
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            _print_show_config(result)
        return 0

    def preload_config(self) -> WorkdashConfig | None:
        """Validate startup config before any Zellij wrapping."""

        if self._config is not None:
            return self._config
        try:
            self._config = load_config().require_valid()
        except WorkdashConfigValidationError as error:
            _print_config_validation_error(error)
            return None
        except RuntimeError as error:
            print(f"Error: {error}", file=sys.stderr, flush=True)
            return None
        return self._config

    def _run_dashboard(
        self,
        control_address: tuple[str, int],
        zellij_session: str,
        *,
        records: DashboardRecords,
        previous: DashboardRecord | None,
    ) -> int:
        loaded = self._load_config_and_backend()
        if loaded is None:
            return 1
        config, backend = loaded
        pane_id = os.getenv("ZELLIJ_PANE_ID")
        session_id = os.getenv("ZELLIJ_SESSION_ID")
        print("Loading work items from GitHub...", flush=True)
        work_items, suggestion_markers = backend.load_items(
            progress_callback=lambda message: print(message, flush=True)
        )
        session = WorkdashSession(
            config=config,
            backend=backend,
            work_items=work_items,
            suggestion_markers=suggestion_markers,
            zellij_session=zellij_session,
            primary_address=control_address,
            zellij_session_id=session_id,
            dashboard_pane_id=pane_id,
            zellij_socket_namespace=records.socket_namespace,
        )
        app = WorkdashApp(
            work_items=session.work_items,
            suggestion_markers=session.suggestion_markers,
            open_callback=lambda item: open_in_browser(
                item.url,
                config.open_command,
                needs_pane=config.open_needs_pane,
                zellij_session=zellij_session,
            ),
            view_callback=lambda item: open_item_document(item.url, zellij_session=zellij_session),
            open_markdown_callback=lambda path, item_target: open_markdown(
                path,
                config.analysis_viewer["command"],
                format=config.analysis_viewer["format"],
                needs_pane=config.analysis_viewer["needs_pane"],
                zellij_session=zellij_session,
                focus=True,
                item_target=item_target,
            ),
            refresh_callback=lambda: (
                session.list_items(refresh=True)
                and (session.work_items, session.suggestion_markers)
            ),
            worktree_callback=lambda item: ensure_worktree(
                config.workdir,
                item,
                git=session.git,
                github_client=backend.github_client,
                todo_repository=config.todo_repository,
            ),
            analyze_callback=lambda item, tool: session.analyze(
                target=format_work_item_id(item), agent=tool, prefer_cache=(tool == "cached")
            )["path"],
            open_url_callback=lambda url: open_in_browser(
                url,
                config.open_command,
                needs_pane=config.open_needs_pane,
                zellij_session=zellij_session,
            ),
            launch_callback=lambda item, tool, autostart: session.code(
                target=format_work_item_id(item),
                agent=tool,
                autostart=autostart,
                autoclose=False,
            ),
            edit_callback=lambda item, editor: session.edit(
                target=format_work_item_id(item),
                editor=editor,
            ),
            review_callback=lambda item, tool: session.review(
                target=format_work_item_id(item), agent=tool, background=False
            ),
            analyze_choices=config.tui_analyze_choices(),
            code_choices=config.tui_code_choices(),
            edit_choices=config.tui_edit_choices(),
            terminal_callback=lambda item: session.terminal(target=format_work_item_id(item)),
            include_callback=lambda url, _identities: session.include_item_by_url(url),
            todo_callback=lambda text, target, body: session.todo(
                text=text, target=target, body=body
            ),
            pin_callback=backend.toggle_pin,
            focus_callback=session.focus_pane,
            session=session,
        )

        def refresh_tui_from_session() -> None:
            if not app.is_running:
                return
            try:
                app.call_from_thread(app.refresh_from_session)
            except RuntimeError as error:
                if str(error) != "App is not running":
                    raise

        session.items_changed_callback = refresh_tui_from_session
        # The server module loads TurboGears, so it arrives only when a server starts.
        from .control.httpserver.app import WorkdashControlServer

        control_server = WorkdashControlServer(session)
        with ExitStack() as lifetime:
            try:
                control_server.start()
                lifetime.callback(control_server.stop)
                host, port = control_address
                lifetime.enter_context(
                    records.dashboard_registration(
                        DashboardRecord(
                            zellij_session,
                            os.getpid(),
                            f"{host}:{port}",
                            pane_id,
                        ),
                        previous=previous,
                    )
                )
            except RuntimeError as error:
                print(f"Error: {error}", file=sys.stderr, flush=True)
                return 1

            def warn(message: str) -> None:
                app.call_after_refresh(app.notify, message, severity="warning", markup=False)

            if pane_id and config.conversational_agent:
                try:
                    if launcher.zellij.dashboard_assistant_id(zellij_session) is None:
                        command = config.resolve_conversational_agent_command()
                        if not command:
                            raise RuntimeError(
                                "The conversational agent needs an executable, not a shell alias or function. "
                                "Set an executable launch command in 'agents' and run 'workdash --configure'."
                            )
                        launcher.zellij.start_dashboard_assistant(
                            zellij_session, pane_id, command, config.workdir, warn=warn
                        )
                except (OSError, RuntimeError) as error:
                    warn(f"Assistant could not start: {error}")
            # Keyboard-only dashboard: preserve native terminal mouse behavior.
            app.run(mouse=False)
        return 0

    def _preflight_dashboard(self) -> WorkdashConfig | None:
        self._github_client = GitHubClient()
        inject_workdash_local_bin_into_path()
        gh_error = self._github_client.check_authentication()
        if gh_error:
            print(f"Error: {gh_error}", file=sys.stderr, flush=True)
            return None
        return self.preload_config()

    def _load_config_and_backend(self) -> tuple[WorkdashConfig, WorkdashBackend] | None:
        if self._config is not None and self._backend is not None:
            return self._config, self._backend
        if self._config is None and self.preload_config() is None:
            return None
        config = self._config
        assert config is not None
        backend = WorkdashBackend(config=config, github_client=self._github_client)
        self._backend = backend
        return config, backend


def _launch_dashboard(options: CLIOptions, control_address: tuple[str, int]) -> int:
    pane_args = [
        flag
        for flag, enabled in (
            ("--debug", options.debug),
            ("--refresh", options.refresh),
            ("--json", options.json_output),
        )
        if enabled
    ]
    config_access_error = None
    try:
        CONFIG_PATH.lstat()
    except FileNotFoundError:
        original_path = os.environ.get("PATH")
        try:
            if launcher.zellij.exec_zellij_wrapped_workdash(
                pane_args, control_address=control_address, attach_only=True
            ):
                return 0
        except launcher.ZellijBinaryUnavailableError:
            # First-time setup can install the Zellij binary.
            pass
        except RuntimeError as error:
            print(f"Error: {error}", file=sys.stderr, flush=True)
            return 1
        finally:
            # The probe can use private binaries, but the wizard must detect system tools.
            if original_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = original_path
        return _run_configure(create_only=True)
    except OSError as error:
        # Attaching to a running dashboard does not need local configuration.
        config_access_error = f"Cannot inspect configuration at {CONFIG_PATH}: {error}"

    def preflight() -> WorkdashConfig | None:
        if config_access_error is not None:
            print(f"Error: {config_access_error}", file=sys.stderr, flush=True)
            return None
        return WorkdashCommands()._preflight_dashboard()

    try:
        if launcher.zellij.exec_zellij_wrapped_workdash(
            pane_args, preflight, control_address=control_address
        ):
            return 0
    except (launcher.ZellijBinaryUnavailableError, launcher.ZellijVersionError) as error:
        # Zellij cannot launch the dashboard. A broken config needs --configure,
        # which also installs the pinned Zellij; --dependencies cannot fix it, so
        # surface the config error first and suggest --dependencies only when the
        # config validates. A running dashboard still attaches without any config
        # check: this handler runs only after the launch already failed.
        if config_access_error is not None:
            print(f"Error: {config_access_error}", file=sys.stderr, flush=True)
        elif WorkdashCommands().preload_config() is not None:
            print(f"Error: {error}", file=sys.stderr, flush=True)
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
    return 1


def _run_dashboard_tui(options: CLIOptions, control_address: tuple[str, int]) -> int:
    session = os.getenv("ZELLIJ_SESSION_NAME")
    if not session:
        print("Error: Cannot determine the current Zellij session.", file=sys.stderr, flush=True)
        return 1
    session_id = os.getenv("ZELLIJ_SESSION_ID")
    host, port = control_address
    address = f"{host}:{port}"

    try:
        records = DashboardRecords()
        previous = records.load(session)
        original = os.getenv("WORKDASH_SESSION_ADDRESS")
        if original is not None:
            try:
                original_host, original_port = server_address(original, bind=True)
            except ValueError as error:
                raise RuntimeError(
                    f"Invalid WORKDASH_SESSION_ADDRESS {original!r} for Zellij session {session!r}: "
                    "expected a non-wildcard IPv4 address with an optional port."
                ) from error
            original = f"{original_host}:{original_port}"
        elif previous is not None:
            original = previous.address
        launcher.require_session_address(session, address, original)
        if session != session_name_for_address(host, port):
            raise RuntimeError(
                f"Zellij session {session!r} is not the Workdash session for {address}; "
                "run 'workdash' outside Zellij."
            )
        if not session_id:
            raise RuntimeError(
                f"Workdash requires Zellij {ZELLIJ_VERSION} or later; session {session!r} was "
                "created by an older Zellij. Run 'workdash --dependencies' to update the "
                "managed Zellij, then run 'workdash' outside Zellij to start a new session."
            )
        if launcher.dashboard_is_running(
            session, control_address=control_address, session_id=session_id
        ):
            if not options.persistent_pane:
                return _launch_dashboard(options, control_address)
            launcher.restore_running_dashboard(session, address, session_id)
            print("Workdash is already running; new options are ignored.", flush=True)
            return 0
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1

    try:
        CONFIG_PATH.lstat()
    except FileNotFoundError:
        if options.persistent_pane:
            print(
                f"Error: Configuration file not found at {CONFIG_PATH}.",
                file=sys.stderr,
                flush=True,
            )
            return 1
        return _run_configure(create_only=True)
    except OSError as error:
        print(
            f"Error: Cannot inspect configuration at {CONFIG_PATH}: {error}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    commands = WorkdashCommands()
    if commands._preflight_dashboard() is None:
        return 1

    try:
        if launcher.dashboard_is_running(
            session, control_address=control_address, session_id=session_id
        ):
            if not options.persistent_pane:
                return _launch_dashboard(options, control_address)
            launcher.restore_running_dashboard(session, address, session_id)
            print(f"Workdash is already running at {address}; use that dashboard.", flush=True)
            return 0
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1

    # Run in place so quitting reveals the invoking shell without a layout repair.
    result = commands._run_dashboard(control_address, session, records=records, previous=previous)
    if result == 0:
        if not options.persistent_pane:
            print(
                "Dashboard exited. Ctrl+Q quits the entire Zellij session and all its panes.",
                flush=True,
            )
        elif pane_id := os.getenv("ZELLIJ_PANE_ID"):
            try:
                floating = launcher.zellij.dashboard_is_floating(session, pane_id)
            except RuntimeError as error:
                print(f"Warning: cannot check the Zellij layout: {error}", flush=True)
                floating = False
            if not floating:
                print("Dashboard exited. Returning to a shell in the tiled pane.", flush=True)
                shell = os.environ.get("SHELL") or "/bin/sh"
                os.execvp(shell, [shell, "-i"])
    return result


def _run_server_backed_command(commands: WorkdashCommands, options: CLIOptions) -> int:
    if options.command == "list":
        return commands.list_items(json_output=options.json_output, refresh=options.refresh)
    if options.command == "info":
        return commands.info(
            json_output=options.json_output,
            include_all_panes=options.include_all_panes,
        )
    if options.command == "birdview":
        return commands.birdview(top=options.top, output_format=options.output_format)
    if options.command == "ready":
        return commands.ready_cli(scope=options.target or "", json_output=options.json_output)
    if options.command == "dispatch":
        return commands.dispatch_cli(
            scope=options.target or "",
            agent=options.agent,
            group=options.group,
            json_output=options.json_output,
        )
    if options.command in {"autodispatch", "autodispatch-stop"}:
        return commands.autodispatch_cli(
            target=options.target or "",
            agent=options.agent,
            group=options.group,
            stop=options.command == "autodispatch-stop",
            automerge=options.automerge,
            json_output=options.json_output,
        )
    if options.command == "analyze":
        return commands.analyze_cli(
            target=options.target or "",
            agent=options.agent,
            group=options.group,
            json_output=options.json_output,
        )
    if options.command == "review":
        return commands.review_cli(
            target=options.target or "",
            agent=options.agent,
            group=options.group,
            json_output=options.json_output,
        )
    if options.command == "chat":
        return commands.chat_cli(
            project=options.target or "",
            agent=options.agent,
            group=options.group,
            json_output=options.json_output,
        )
    if options.command == "code":
        return commands.code_cli(
            target=options.target or "",
            agent=options.agent,
            group=options.group,
            json_output=options.json_output,
            autostart=options.autostart,
            autoclose=options.autoclose,
        )
    if options.command == "edit":
        return commands.edit_cli(
            target=options.target or "",
            editor=options.editor,
            json_output=options.json_output,
        )
    if options.command == "terminal":
        return commands.terminal_cli(
            target=options.target or "",
            group=options.group,
            json_output=options.json_output,
        )
    if options.command == "todo":
        return commands.todo_cli(
            text=options.text or "",
            target=options.target,
            body=options.body,
            close=options.close_todo,
            json_output=options.json_output,
        )
    if options.command == "read":
        return commands.read_pane(
            pane_id=options.pane_id or "",
            full=options.full,
            json_output=options.json_output,
        )
    if options.command == "write":
        return commands.write_pane(
            pane_id=options.pane_id or "",
            text=options.text or "",
            raw=options.raw,
            json_output=options.json_output,
        )
    if options.command == "close":
        return commands.close_pane(
            pane_id=options.pane_id or "",
            json_output=options.json_output,
        )
    if options.command == "create":
        return commands.create_cli(
            parent=options.parent or "",
            repo=options.repo or "",
            title=options.title or "",
            body_file=options.body_file or "",
            json_output=options.json_output,
        )
    if options.command == "block":
        return commands.block_cli(
            issue=options.target or "",
            blocked_by=options.blocked_by or "",
            json_output=options.json_output,
        )
    raise AssertionError(f"Unsupported server-backed command: {options.command}")


def _run_configure(*, create_only: bool = False) -> int:
    """Run the setup wizard and report cancellation or failure."""

    try:
        configure(github_client=GitHubClient(), create_only=create_only)
    except KeyboardInterrupt:
        print("Configuration cancelled.", file=sys.stderr, flush=True)
        return 130
    except WorkdashConfigValidationError as error:
        _print_config_validation_error(error)
        return 1
    except (RuntimeError, OSError, EOFError) as error:
        print(f"Error: {error}", file=sys.stderr, flush=True)
        return 1
    if create_only:
        print()
        print("Configuration complete.")
        print("Run 'workdash' again to start the dashboard.")
        print()
    return 0


def _print_config_validation_error(error: WorkdashConfigValidationError) -> None:
    print(f"Error: {error}", file=sys.stderr, flush=True)
    print(
        "Run 'workdash --configure' to set up your configuration.",
        file=sys.stderr,
        flush=True,
    )


def _parse_args(argv: Sequence[str] | None = None) -> CLIOptions:
    """Parse CLI flags introduced in Phase 1 task 2."""

    parser = argparse.ArgumentParser(
        prog="workdash",
        description="GitHub work triage dashboard.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose logging.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Force a data refresh from GitHub sources.",
    )
    parser.add_argument(
        "--configure",
        action="store_true",
        help="Interactively set up or update the configuration file.",
    )
    parser.add_argument(
        "--dependencies",
        action="store_true",
        help="Install the pinned Zellij if missing or outdated, and GitHub CLI if missing, without running setup.",
    )
    parser.add_argument("--persistent-pane", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--host",
        default=argparse.SUPPRESS,
        help="Workdash server HOST[:PORT] for client commands or for launching outside Zellij.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit machine-readable JSON for commands that return information.",
    )
    subparsers = parser.add_subparsers(dest="command")
    list_parser = subparsers.add_parser(
        "list",
        help="List current Workdash items without launching the TUI.",
    )
    list_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    list_parser.add_argument(
        "--refresh",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Ask the running Workdash server to refresh items before listing.",
    )
    info_parser = subparsers.add_parser(
        "info",
        help="Report live Workdash-owned Zellij panes.",
    )
    info_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    info_parser.add_argument(
        "--all",
        dest="include_all_panes",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Include live non-plugin panes whose titles do not prove Workdash launched them.",
    )
    birdview_parser = subparsers.add_parser("birdview", help="Share a snapshot of active work.")
    birdview_parser.add_argument(
        "--top", type=int, default=DEFAULT_TOP, help="Maximum entries per section (default: 5)."
    )
    birdview_parser.add_argument(
        "--format", dest="output_format", choices=FORMATS, default="telegram"
    )
    analyze_parser = subparsers.add_parser(
        "analyze",
        help="Analyze a Workdash item.",
    )
    analyze_parser.add_argument(
        "target", metavar="ITEM", help="Workdash item ID, owner/repo#NUMBER issue, or GitHub URL."
    )
    analyze_parser.add_argument(
        "--agent",
        help="Configured analysis agent to run when no fresh cache exists.",
    )
    analyze_parser.add_argument("--group", help="Zellij tab for the analysis pane.")
    analyze_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    review_parser = subparsers.add_parser("review", help="Review an open pull request.")
    review_parser.add_argument("target", metavar="ITEM", help="Pull request or linked issue.")
    review_parser.add_argument("--agent", help="Configured analysis agent to run.")
    review_parser.add_argument("--group", help="Zellij tab for the review pane.")
    review_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    chat_parser = subparsers.add_parser(
        "chat", help="Open or reuse a read-only project conversation."
    )
    chat_parser.add_argument("target", metavar="PROJECT", help="GitHub owner/repo or Git URL.")
    chat_parser.add_argument("--agent", help="Configured agent to launch.")
    chat_parser.add_argument("--group", help="Zellij tab for the new chat pane.")
    chat_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    code_parser = subparsers.add_parser(
        "code",
        help="Launch a coding agent for a Workdash item, or report the one already running.",
    )
    code_parser.add_argument(
        "target", metavar="ITEM", help="Workdash item ID, owner/repo#NUMBER issue, or GitHub URL."
    )
    code_parser.add_argument(
        "--agent",
        help="Configured coding agent to launch.",
    )
    code_parser.add_argument("--group", help="Zellij tab for the agent pane.")
    code_parser.add_argument(
        "--autostart",
        action="store_true",
        help="Start work autonomously instead of waiting for plan approval.",
    )
    code_parser.add_argument(
        "--autoclose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Let the server supervise and close the new agent pane (implies --autostart).",
    )
    code_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    edit_parser = subparsers.add_parser(
        "edit",
        help="Open a configured editor for a Workdash item.",
    )
    edit_parser.add_argument(
        "target", metavar="ITEM", help="Workdash item ID, owner/repo#NUMBER issue, or GitHub URL."
    )
    edit_parser.add_argument(
        "--editor",
        help="Configured editor to launch.",
    )
    edit_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    terminal_parser = subparsers.add_parser(
        "terminal",
        help="Open a plain terminal in a Workdash item's worktree.",
    )
    terminal_parser.add_argument(
        "target", metavar="ITEM", help="Workdash item ID, owner/repo#NUMBER issue, or GitHub URL."
    )
    terminal_parser.add_argument("--group", help="Zellij tab for the terminal pane.")
    terminal_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    ready_parser = subparsers.add_parser(
        "ready",
        help="List the GitHub issues and pull requests ready to be worked on next.",
    )
    ready_parser.add_argument(
        "target",
        metavar="SCOPE",
        help="owner/repo, an issue (owner/repo#NUMBER, item ID, or URL), todo, or any.",
    )
    ready_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    dispatch_parser = subparsers.add_parser("dispatch", help="Launch one ready issue.")
    dispatch_parser.add_argument("target", metavar="SCOPE", help="Repository or issue scope.")
    dispatch_parser.add_argument("--agent", help="Coding agent to launch.")
    dispatch_parser.add_argument("--group", help="Zellij tab for the coding agent.")
    dispatch_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    autodispatch_parser = subparsers.add_parser(
        "autodispatch", help="Start a sequence of ready work."
    )
    autodispatch_parser.add_argument("target", metavar="SCOPE")
    autodispatch_parser.add_argument("--group", help="Zellij tab for agents.")
    autodispatch_parser.add_argument("--agent", help="Coding agent to launch.")
    autodispatch_parser.add_argument(
        "--automerge", action="store_true", help="Merge completed pull requests."
    )
    autodispatch_stop_parser = subparsers.add_parser(
        "autodispatch-stop", help="Stop an autodispatch session."
    )
    autodispatch_stop_parser.add_argument("target", metavar="SESSION_ID")
    for session_parser in (autodispatch_parser, autodispatch_stop_parser):
        session_parser.add_argument(
            "--json", dest="json_output", action="store_true", default=argparse.SUPPRESS
        )
    todo_parser = subparsers.add_parser(
        "todo",
        help="Capture a todo in the configured todo repository.",
    )
    todo_parser.add_argument(
        "text", nargs="?", metavar="TEXT", help="Todo text used as the issue title."
    )
    todo_parser.add_argument(
        "--close", dest="close_todo", metavar="ITEM", help="Close a todo issue."
    )
    todo_parser.add_argument(
        "--target",
        default=argparse.SUPPRESS,
        help="Repository the todo is about: GitHub owner/repo or git URL.",
    )
    todo_parser.add_argument(
        "--body",
        help="Extra issue body content appended after the todo metadata.",
    )
    todo_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    create_parser = subparsers.add_parser(
        "create",
        help="Create a GitHub issue, optionally as a sub-issue of a parent issue.",
    )
    create_parser.add_argument(
        "parent",
        metavar="PARENT",
        help="Parent issue `owner/repo#NUMBER`, or `none` to create a root issue.",
    )
    create_parser.add_argument(
        "--repo",
        required=True,
        help="Destination repository `owner/repo` for the new issue, or `todo`.",
    )
    create_parser.add_argument("--title", required=True, help="Issue title.")
    create_parser.add_argument(
        "--body-file",
        dest="body_file",
        required=True,
        metavar="PATH",
        help="File with the Markdown issue body, or `-` to read it from stdin.",
    )
    create_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    block_parser = subparsers.add_parser("block", help="Record a native GitHub issue prerequisite.")
    block_parser.add_argument("target", metavar="ISSUE", help="Issue that becomes blocked.")
    block_parser.add_argument(
        "--by", dest="blocked_by", metavar="BLOCKER", required=True, help="Prerequisite issue."
    )
    block_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    read_parser = subparsers.add_parser(
        "read",
        help="Read text from a live pane.",
    )
    read_parser.add_argument("pane_id", metavar="PANE_ID", help="Pane ID from workdash info.")
    read_parser.add_argument(
        "--full",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Read full scrollback instead of the visible viewport.",
    )
    read_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    write_parser = subparsers.add_parser(
        "write",
        help="Send text to a live pane.",
    )
    write_parser.add_argument("pane_id", metavar="PANE_ID", help="Pane ID from workdash info.")
    write_parser.add_argument("text", metavar="TEXT", help="Text to send to the pane.")
    write_parser.add_argument(
        "--raw",
        "--no-enter",
        dest="raw",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Send raw text without the default trailing Enter.",
    )
    write_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    close_parser = subparsers.add_parser(
        "close",
        help="Close a live pane.",
    )
    close_parser.add_argument("pane_id", metavar="PANE_ID", help="Pane ID from workdash info.")
    close_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    for client_parser in (
        list_parser,
        info_parser,
        birdview_parser,
        ready_parser,
        dispatch_parser,
        autodispatch_parser,
        autodispatch_stop_parser,
        analyze_parser,
        review_parser,
        chat_parser,
        code_parser,
        edit_parser,
        terminal_parser,
        todo_parser,
        create_parser,
        block_parser,
        read_parser,
        write_parser,
        close_parser,
    ):
        client_parser.add_argument(
            "--host", default=argparse.SUPPRESS, help="Workdash server HOST[:PORT]."
        )
    show_config_parser = subparsers.add_parser(
        "show-config",
        help="Show configured agents and the selected server address.",
    )
    show_config_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON.",
    )
    view_parser = subparsers.add_parser(
        "view",
        help="View a document: a GitHub issue or pull request, a local path, or a URL.",
    )
    view_parser.add_argument(
        "target",
        metavar="DOCUMENT",
        help="GitHub item URL or ID, an item number, a local path, a file URL, or an HTTP(S) URL.",
    )
    view_parser.add_argument(
        "--target", dest="view_target", metavar="ITEM", help="GitHub item the document is about."
    )
    branchdiff_parser = subparsers.add_parser(
        "branchdiff",
        help="Show side-by-side diff of current branch vs upstream.",
    )
    branchdiff_parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Branch to compare against (default: upstream).",
    )
    branchdiff_parser.add_argument(
        "--pull-request", metavar="OWNER/REPO#NUMBER", help=argparse.SUPPRESS
    )
    subparsers.add_parser(
        "branchinfo",
        help="Show the open pull request and issue for the current branch.",
    )
    namespace = parser.parse_args(argv) if argv is not None else parser.parse_args()
    pull_request_ref = None
    if (pr_target := getattr(namespace, "pull_request", None)) is not None:
        parsed = parse_item_target(pr_target)
        if parsed is None or parsed[2] == WorkItemType.ISSUE or parsed[1] < 1:
            branchdiff_parser.error(
                "--pull-request expects a pull request reference (owner/repo#NUMBER)"
            )
        pull_request_ref = parsed[:2]
    if namespace.command == "birdview" and namespace.top < 1:
        birdview_parser.error("--top must be a positive integer")
    if namespace.command == "todo" and (
        (namespace.text is None) == (namespace.close_todo is None)
        or (
            namespace.close_todo is not None
            and (getattr(namespace, "target", None) is not None or namespace.body is not None)
        )
    ):
        parser.error("todo requires TEXT or --close ITEM; --target and --body are only for capture")
    host = getattr(namespace, "host", None)
    client_commands = {
        "list",
        "info",
        "birdview",
        "ready",
        "dispatch",
        "autodispatch",
        "autodispatch-stop",
        "analyze",
        "review",
        "chat",
        "code",
        "edit",
        "terminal",
        "todo",
        "create",
        "block",
        "read",
        "write",
        "close",
    }
    if namespace.dependencies and (
        namespace.configure or namespace.command is not None or host is not None
    ):
        parser.error("--dependencies cannot be combined with --configure, a subcommand, or --host")
    if host is not None and (
        namespace.command not in client_commands | {None} or namespace.configure
    ):
        parser.error("--host is only supported by server-backed client commands and a plain start")
    control_address = None
    client_host = None
    if not (namespace.configure or namespace.dependencies):
        try:
            if namespace.command is None:
                in_zellij = bool(os.getenv("ZELLIJ"))
                is_tui = namespace.persistent_pane or in_zellij
                inherited_host = os.getenv("WORKDASH_HOST")
                tui_guidance = "--host is not a TUI option; run 'workdash' outside Zellij to select the address"
                if host is not None and inherited_host is not None:
                    conflict = (
                        f"--host {host!r} cannot be combined with WORKDASH_HOST={inherited_host!r}; "
                        "the environment already fixes the session address"
                    )
                    parser.error(f"{conflict}; {tui_guidance}" if is_tui else conflict)
                if is_tui:
                    if host is not None:
                        parser.error(tui_guidance)
                    if inherited_host is None or not in_zellij:
                        parser.error(
                            "The TUI requires a Workdash Zellij session with WORKDASH_HOST; run 'workdash' outside Zellij to launch it"
                        )
                    control_address = server_address(bind=True)
                else:
                    control_address = server_address(host, bind=True)
            elif namespace.command in client_commands:
                server_address(host)
                client_host = host if host is not None else os.getenv("WORKDASH_HOST")
            elif namespace.command == "show-config":
                control_address = server_address()
        except ValueError as error:
            parser.error(str(error))
    return CLIOptions(
        debug=namespace.debug,
        refresh=namespace.refresh,
        configure=namespace.configure,
        dependencies=namespace.dependencies,
        json_output=namespace.json_output,
        persistent_pane=namespace.persistent_pane,
        command=namespace.command,
        target=getattr(namespace, "target", None),
        view_target=getattr(namespace, "view_target", None),
        pull_request_ref=pull_request_ref,
        agent=getattr(namespace, "agent", None),
        editor=getattr(namespace, "editor", None),
        group=getattr(namespace, "group", None),
        include_all_panes=getattr(namespace, "include_all_panes", False),
        pane_id=getattr(namespace, "pane_id", None),
        text=getattr(namespace, "text", None),
        body=getattr(namespace, "body", None),
        parent=getattr(namespace, "parent", None),
        repo=getattr(namespace, "repo", None),
        title=getattr(namespace, "title", None),
        body_file=getattr(namespace, "body_file", None),
        blocked_by=getattr(namespace, "blocked_by", None),
        close_todo=getattr(namespace, "close_todo", None),
        full=getattr(namespace, "full", False),
        raw=getattr(namespace, "raw", False),
        autostart=getattr(namespace, "autostart", False),
        autoclose=getattr(namespace, "autoclose", False),
        automerge=getattr(namespace, "automerge", False),
        host=client_host or "127.0.0.1",
        control_address=control_address,
        top=getattr(namespace, "top", DEFAULT_TOP),
        summarize=getattr(namespace, "summarize", False),
        output_format=getattr(namespace, "output_format", "telegram"),
    )


def _print_work_items(
    work_items: Sequence[WorkItem], suggestion_markers: SuggestionMarkers
) -> None:
    if not work_items:
        print("No work items found.")
        return
    for item in sorted(work_items, key=lambda entry: entry.updated_at, reverse=True):
        suggestion_marker = suggestion_markers.get((item.item_type, item.repo, item.number), "")
        print(
            f"{format_type_label(item):7} "
            f"{format_work_item_id(item):24} "
            f"{item.created_at.date().isoformat()} "
            f"{f'* {item.title}' if suggestion_marker else item.title}"
        )


def _print_work_items_json(
    work_items: Sequence[WorkItem], suggestion_markers: SuggestionMarkers
) -> None:
    items = []
    for item in sorted(work_items, key=lambda entry: entry.updated_at, reverse=True):
        items.append(
            {
                "id": format_work_item_id(item),
                "type": item.item_type.value,
                "kind": item.kind.value,
                "repo": item.repo,
                "number": item.number,
                "title": item.title,
                "url": item.url,
                "created_at": item.created_at.isoformat(),
                "updated_at": item.updated_at.isoformat(),
                "suggested": bool(
                    suggestion_markers.get((item.item_type, item.repo, item.number), "")
                ),
            }
        )
    print(json.dumps({"items": items}, ensure_ascii=True, indent=2))


def _print_work_items_result(result: dict[str, object]) -> None:
    items = result.get("items")
    if not items:
        print("No work items found.")
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        title = f"* {item['title']}" if item.get("suggested") else item["title"]
        display_type = item.get("display_type")
        if display_type is None:
            display_type = str(item["id"]).split("#", maxsplit=1)[1].split("-", maxsplit=1)[0]
        print(f"{display_type:7} {item['id']:24} {str(item['updated_at'])[:10]} {title}")


def _print_blockers(result: dict[str, object]) -> None:
    """Name the open blockers that left an issue scope without ready work."""
    for entry in result.get("blockers") or []:
        print(f"{entry['issue']} is blocked by {', '.join(entry['blocked_by'])}")


def _print_ready_result(result: dict[str, object]) -> None:
    items = result["items"]
    if not items:
        print("No ready work found.")
        _print_blockers(result)
        return
    for item in items:
        issue = f" (issue {item['issue_id']})" if item["type"] == "pr" and item["issue_id"] else ""
        print(
            f"{item['type'].upper():5} {item['id']:28} {item['action']:20} "
            f"{item['title']} {item['url']} [{','.join(item['reasons'])}]{issue}"
        )


def _with_analysis_url(result: dict[str, object]) -> dict[str, object]:
    """Replace the server file fields of an analysis response with its URL."""

    cli_result = dict(result)
    cli_result.pop("file_content", None)
    cli_result.pop("file_name", None)
    cli_result.pop("content_type", None)
    cli_result.pop("path", None)
    url = cli_result.get("url")
    if not isinstance(url, str) or not url:
        raise WorkdashControlError(
            "invalid_response",
            "Workdash server analysis response is missing the analysis url.",
        )
    return cli_result


def _print_analysis_result(result: dict[str, object]) -> None:
    print(f"Item: {result['item_id']}")
    print(f"Agent: {result['agent']}")
    print(f"Status: {result['status']}")
    print(f"Analysis URL: {result['url']}")


def _print_todo_result(result: dict[str, object]) -> None:
    print(f"Item: {result['item_id']}")
    print(f"Todo repository: {result['todo_repository']}")
    print(f"Target: {result['target'] or '-'}")
    print(f"Issue: {result['url']}")


def _print_create_result(result: dict[str, object]) -> None:
    print(f"Item: {result['id']}")
    print(f"Repo: {result['repo']}")
    print(f"Title: {result['title']}")
    print(f"Parent: {result['parent'] or '-'}")
    print(f"Issue: {result['url']}")


def _print_code_result(result: dict[str, object]) -> None:
    print(f"Status: {result['status']}")
    print(f"Item: {result['item_id']}")
    print(f"Agent: {result['agent'] or '-'}")
    print(f"Session: {result['session']}")
    print(f"Tab: {result.get('tab_name') or '-'}")
    print(f"Cwd: {result['cwd']}")
    print(f"Pane title: {result['pane_title'] or '-'}")
    print(f"Pane id: {result['pane_id'] or '-'}")
    if "autoclose_enabled" in result:
        print(f"Autoclose: {'enabled' if result['autoclose_enabled'] else 'not enabled'}")


def _print_edit_result(result: dict[str, object]) -> None:
    print(f"Status: {result['status']}")
    print(f"Item: {result['item_id']}")
    print(f"Editor: {result['editor'] or '-'}")
    print(f"Session: {result['session']}")
    print(f"Cwd: {result['cwd']}")
    print(f"Pane title: {result['pane_title'] or '-'}")
    print(f"Pane id: {result['pane_id'] or '-'}")


def _print_terminal_result(result: dict[str, object]) -> None:
    print(f"Item: {result['item_id']}")
    print(f"Session: {result['session']}")
    print(f"Cwd: {result['cwd']}")
    print(f"Pane title: {result['pane_title'] or '-'}")
    print(f"Pane id: {result['pane_id'] or '-'}")


def _print_pane_info(info: dict[str, object]) -> None:
    print(f"Session: {info['session']}")
    panes = info["panes"]
    for entry in info.get("autodispatch_sessions", []):
        scope = format_short_item_label(entry["scope"])
        item = format_short_item_label(entry["current_item"]) if entry["current_item"] else None
        target = f"scope={scope}"
        if item and item.lower() != scope.lower() and not entry.get("scope_is_current_item"):
            target += f" item={item}"
        reason = (
            f" ({entry['launch_reason'].replace('_', ' ')})"
            if entry["stage"] == "developing" and entry["launch_reason"]
            else ""
        )
        print(
            f"Autodispatch {entry['id']} {entry['status']} "
            f"group={entry['selected_group'] or 'automatic'} {target} "
            f"stage={entry['stage']}{reason} iteration={entry['iteration']} "
            f"elapsed={entry['elapsed_seconds']}s"
        )
        if entry.get("queued_behind"):
            print(f"  behind {entry['queued_behind']}")
        if entry.get("error"):
            print(f"  Error: {entry['error']}")
        if entry.get("outcome"):
            print(f"  {entry['outcome']}")
    if not panes:
        print("No Workdash-owned panes found.")
        return
    for pane in panes:
        print(
            f"{pane['kind']:8} {pane['pane_id']} {pane['title']} "
            f"cwd={pane.get('cwd') or '-'} command={pane.get('command') or '-'} "
            f"tab={pane.get('tab_name') or pane.get('tab_id') or '-'} "
            f"state={pane.get('state') or '-'} item={pane['item']}"
        )
        if pane.get("blocked_reason"):
            print(f"  Blocked: {pane['blocked_reason']}")


def _print_show_config(result: dict[str, object]) -> None:
    agents = result["agents"]
    server = result["server"]
    print("Analysis agents: " + ", ".join(agents["analyze"] or ["-"]))
    print("Code agents: " + ", ".join(agents["code"] or ["-"]))
    print("Editors: " + ", ".join(result["editors"] or ["-"]))
    print(f"Server: {server['host']}:{server['port']}")


def _print_control_error(error: WorkdashControlError) -> None:
    print(f"Error: {error}", file=sys.stderr, flush=True)
