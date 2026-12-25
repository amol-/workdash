"""Execution of configured Workdash agents."""

import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import psutil

from . import launcher
from .models import WorkItem


def _kill_pane_process_tree(pid_path: Path) -> None:
    """Kill the process tree of a pane whose Zellij client exited early.

    The pane writes its session leader's PID to ``pid_path`` before running its
    command, and every process of the pane stays in that session — including
    agents that job control moved into their own process group, which closing
    the pane alone would leave running. Best effort: a pane that already
    exited leaves nothing behind, and a PID reused by an unrelated process is
    left alone.
    """
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    try:
        sid = os.getsid(pid)
    except ProcessLookupError:
        # The leader is gone; its session keeps the leader's PID as its ID.
        sid = pid
    if sid != pid:
        # The PID was reused by an unrelated process; it is not a pane leader.
        return
    try:
        create_time = psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        # The leader exited after the getsid check; its session keeps its PID.
        pass
    else:
        # The pane wrote the file after its leader started, so a session leader
        # created later than the file holds a recycled PID, not the pane's.
        if create_time > pid_path.stat().st_mtime:
            return
    processes = []
    for process in psutil.process_iter():
        try:
            if os.getsid(process.pid) == sid:
                processes.append(process)
        except OSError:
            continue
    for process in processes:
        with suppress(psutil.Error):
            process.terminate()
    _, alive = psutil.wait_procs(processes, timeout=3)
    for process in alive:
        with suppress(psutil.Error):
            process.kill()


class AgentExecution:
    """Execute agents; all agent execution must go through this object."""

    def launch(
        self,
        repo_path: str,
        prompt: str,
        agent_command_tokens: list[str],
        *,
        zellij_session: str | None = None,
        group: str | None = None,
        authorize_replacement: Callable[[list[dict[str, object]]], list[str]] | None = None,
    ) -> launcher.ZellijPaneLaunch:
        if not isinstance(repo_path, str) or not repo_path.strip():
            raise ValueError("Repository path must be a non-empty string.")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must be a non-empty string.")

        if not agent_command_tokens or any(
            not isinstance(token, str) or not token.strip() for token in agent_command_tokens
        ):
            raise ValueError("Agent command tokens must be a non-empty list of non-empty strings.")
        shell_argv = [
            os.environ.get("SHELL", "/bin/sh"),
            "-ic",
            launcher.build_agent_command_line([*agent_command_tokens, prompt]),
        ]
        if authorize_replacement is not None:
            return launcher.zellij.launch_replacement_pane(
                repo_path,
                shell_argv,
                zellij_session=zellij_session,
                group=group,
                authorize=authorize_replacement,
            )
        return launcher.zellij.launch_pane(
            repo_path,
            shell_argv,
            context="Failed to launch coding agent in zellij",
            work_action="code",
            zellij_session=zellij_session,
            group=group,
        )

    def launch_editor(self, command_tokens: list[str], *, cwd: str | None = None) -> None:
        """Launch a non-pane editor directly, without a Zellij pane.

        The editor is spawned detached with its stdio redirected to /dev/null, so a
        foreground editor (e.g. ``vim``) never blocks the caller until it exits.
        """
        if not command_tokens or any(
            not isinstance(token, str) or not token.strip() for token in command_tokens
        ):
            raise ValueError("Editor command tokens must be a non-empty list of non-empty strings.")
        try:
            subprocess.Popen(
                command_tokens,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except FileNotFoundError as error:
            raise RuntimeError(
                f"Failed to launch editor: required command '{command_tokens[0]}' is not on PATH."
            ) from error
        except OSError as error:
            raise RuntimeError(f"Failed to launch editor: {error}") from error

    def run_in_pane(
        self,
        *,
        item: WorkItem,
        prompt: str,
        command_tokens: list[str],
        cwd: str,
        work_action: str,
        zellij_session: str,
        group: str | None,
        pane_callback=None,
    ) -> str:
        """Run a one-shot agent in a Zellij pane and return what it printed.

        The agent's stdout is teed so the user watches it in the pane while the
        caller reads the same text back.
        """
        user_shell = os.environ.get("SHELL", "/bin/sh")
        context = (
            f"Failed to generate analysis for {item.item_type.value} {item.repo}#{item.number}"
        )
        # Zellij never reports back when the pane command cannot be started, so an
        # unusable shell must fail here instead of blocking the caller forever.
        if shutil.which(user_shell) is None:
            raise RuntimeError(f"{context}: shell '{user_shell}' not found.")
        with tempfile.TemporaryDirectory(prefix="workdash-agent-") as temp_dir:
            stdout_path = Path(temp_dir) / "stdout"
            stderr_path = Path(temp_dir) / "stderr"
            status_path = Path(temp_dir) / "status"
            pid_path = Path(temp_dir) / "pid"
            # The agent runs under the user's $SHELL so aliases work, but the pipeline
            # around it needs a POSIX shell: fish and csh cannot parse brace groups.
            # The braces keep the agent's status out of the pipeline's status, tee's.
            # The pane's stdin is a terminal that never sends EOF, so an agent that
            # reads stdin would hang; /dev/null makes it read EOF instead. The PID
            # file records the pane's session leader, so an orphaned pane can be
            # killed when its Zellij client exits early.
            agent_command = shlex.join(
                [user_shell, "-ic", launcher.build_agent_command_line([*command_tokens, prompt])]
            )
            shell_command = (
                f"echo $$ > {shlex.quote(str(pid_path))}; "
                f"{{ {agent_command} < /dev/null"
                f" 2> {shlex.quote(str(stderr_path))};"
                f" echo $? > {shlex.quote(str(status_path))}; }}"
                f" | tee {shlex.quote(str(stdout_path))}"
            )
            pane_id = launcher.zellij.launch_pane_and_wait(
                cwd,
                ["/bin/sh", "-c", shell_command],
                context=context,
                work_action=work_action,
                zellij_session=zellij_session,
                group=group,
                **({"pane_callback": pane_callback} if pane_callback else {}),
            )
            # Zellij can exit zero without running the pane at all, so the files the
            # pane writes are the proof that it ran.
            if not status_path.exists() or not stdout_path.exists():
                # The pane never ran, or its Zellij client exited early while the
                # pane kept running: kill the orphaned process tree and close the
                # pane before raising, so a retry starts from a clean slate.
                _kill_pane_process_tree(pid_path)
                if pane_id:
                    with suppress(RuntimeError):
                        launcher.zellij.close_zellij_pane(zellij_session, pane_id)
                raise RuntimeError(f"{context}: the Zellij pane never ran")
            exit_code = int(status_path.read_text(encoding="utf-8").strip())
            if exit_code != 0:
                stderr = stderr_path.read_text(encoding="utf-8").strip()
                raise RuntimeError(
                    f"{context}: {stderr or f'process exited with code {exit_code}'}"
                )
            return stdout_path.read_text(encoding="utf-8")


executor = AgentExecution()
