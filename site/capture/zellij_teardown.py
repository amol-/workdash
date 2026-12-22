"""Clean up a checkout-owned Zellij socket directory before discarding it."""

import logging
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple


class ZellijTeardownError(RuntimeError):
    """The scratch directory must be kept because teardown could not be verified."""


def teardown_zellij(zellij, env):
    """Delete sessions in the private directory, then stop verified survivors."""
    teardown_zellij_directory(zellij, env)


def teardown_zellij_directory(zellij, env, *, record_ownership=None):
    """Tear down a private directory, optionally recording ownership before orphaning panes."""
    socket_dir = Path(env["ZELLIJ_SOCKET_DIR"]).resolve()
    pane_group_leaders = set()
    contract_dir = socket_dir / "contract_version_1"
    try:
        # Record identities before deletion can orphan the panes.
        sessions, recorded, owned, _ = _directory_processes(zellij, socket_dir, pane_group_leaders)
        if record_ownership is not None and sessions and owned:
            record_ownership(owned, pane_group_leaders)
        if (
            sessions
            and contract_dir.is_dir()
            and not contract_dir.is_symlink()
            and not any(path.is_symlink() for path in contract_dir.iterdir())
        ):
            # Capture can resolve opaque socket IDs through its own cache.
            with suppress(OSError, subprocess.TimeoutExpired):
                listing = subprocess.run(
                    [zellij or "zellij", "list-sessions", "--short"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    start_new_session=True,
                )
                if listing.returncode == 0 and listing.stdout.strip():
                    sessions = set(listing.stdout.splitlines())
        for name in sorted(sessions):
            try:
                result = subprocess.run(
                    [zellij or "zellij", "delete-session", "--force", name],
                    env=env,
                    capture_output=True,
                    timeout=5,
                    start_new_session=True,
                )
                if result.returncode:
                    logging.warning("Zellij delete %r failed: %r", name, result.stderr)
            except (OSError, subprocess.TimeoutExpired) as error:
                logging.warning("Zellij delete %r failed: %s", name, error)

        # A zero exit code is not enough if any of the recorded processes survive.
        attempted = set()
        retried_discovery = False
        deadline = None
        while True:
            try:
                # Keep late discoveries before killing a server can orphan its panes.
                _, observed, verified, live = _directory_processes(
                    zellij, socket_dir, pane_group_leaders
                )
            except subprocess.TimeoutExpired:
                if retried_discovery:
                    raise
                retried_discovery = True
                # Recheck known targets now, but require a complete scan to declare success.
                targets = owned
            else:
                recorded.update(observed)
                owned.update(verified)
                matching, group_members = zellij_survivors(live, recorded, pane_group_leaders)
                survivors = matching | group_members.keys()
                if not survivors:
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    pids = ", ".join(str(pid) for pid, _ in sorted(survivors))
                    raise ZellijTeardownError(
                        f"Cannot verify Zellij teardown in {socket_dir}: surviving PIDs: {pids}"
                    )
                # Even a slow first scan must give survivors a chance to be stopped.
                if deadline is None:
                    deadline = time.monotonic() + 5
                targets = (matching & owned) | group_members.keys()
            if record_ownership is not None and targets - attempted:
                record_ownership(owned, pane_group_leaders)
            for pid, start in targets - attempted:
                kill_zellij_survivor(pid, start)
            attempted.update(targets)
            time.sleep(0.05)
    except (KeyboardInterrupt, OSError, subprocess.SubprocessError) as error:
        raise ZellijTeardownError(
            f"Cannot verify Zellij teardown in {socket_dir}: {error}"
        ) from error


def zellij_survivors(live, recorded, pane_group_leaders):
    """Find matching identities and map surviving pane members to their recorded leaders."""
    # Keep tracking orphans unless a different live leader reused the group ID.
    groups = {
        pgid: (pgid, start)
        for pgid, start in pane_group_leaders
        if pgid not in live or live[pgid].started == start
    }
    return (
        {(pid, start) for pid, start in recorded if pid in live and live[pid].started == start},
        {
            (pid, process.started): groups[process.pgid]
            for pid, process in live.items()
            if process.pgid in groups
        },
    )


def kill_zellij_survivor(pid, start, *, timeout=5):
    """Recheck an owned process's identity immediately before signaling it."""
    # Numeric PIDs cannot make the check and signal atomic.
    process = (
        read_linux_process(Path(f"/proc/{pid}"))
        if sys.platform == "linux"
        else _ps_processes(pid, timeout=timeout).get(pid)
    )
    if process is not None and process.started == start:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def read_linux_process(proc):
    """Read the kernel identity and lineage of a live process."""
    with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
        # comm can contain spaces and parentheses; starttime is field 22.
        fields = (proc / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()
        if fields[0] != "Z":
            return _LiveProcess(int(fields[1]), int(fields[19]), int(fields[2]))


class _LiveProcess(NamedTuple):
    parent: int
    started: int | tuple[str, ...]
    pgid: int


def _directory_processes(zellij, socket_dir, pane_group_leaders):
    listing = subprocess.run(
        ["ps", "-ww", "-U", str(os.getuid()), "-o", "pid=", "-o", "args="],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
        timeout=5,
        start_new_session=True,
    ).stdout
    linux = sys.platform == "linux"
    candidates = set()
    for line in listing.splitlines():
        fields = line.split(maxsplit=1)
        if (
            len(fields) == 2
            and fields[0].isdecimal()
            and " --server " in fields[1]
            and (linux or f"/{socket_dir.name}/" in fields[1])
        ):
            candidates.add(int(fields[0]))
    live = (
        {
            int(proc.name): process
            for proc in Path("/proc").iterdir()
            if proc.name.isdecimal() and (process := read_linux_process(proc)) is not None
        }
        if linux
        else _ps_processes()
    )
    contract_dir = socket_dir / "contract_version_1"
    executable = Path(zellij).stat() if linux and zellij else None
    roots, verified, sessions = set(), set(), set()
    for pid in candidates:
        if pid not in live:
            continue
        matches_binary = False
        if linux:
            # ps flattens argv; only /proc can establish the actual server argument.
            proc = Path(f"/proc/{pid}")
            try:
                argv = (proc / "cmdline").read_bytes().split(b"\0")
                if len(argv) < 3 or argv[1] != b"--server":
                    continue
                path = Path(os.fsdecode(argv[2]))
                if executable is not None:
                    with suppress(PermissionError):
                        matches_binary = os.path.samestat((proc / "exe").stat(), executable)
                if read_linux_process(proc) != live[pid]:
                    continue
            except (FileNotFoundError, ProcessLookupError):
                continue
        else:
            # Re-read by PID: multiline arguments can mimic rows in the bulk listing.
            args = (
                subprocess.run(
                    ["ps", "-ww", "-p", str(pid), "-o", "ucomm=", "-o", "args="],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=5,
                    start_new_session=True,
                )
                .stdout.strip()
                .split(maxsplit=1)
            )
            if len(args) != 2:
                continue
            command, argv = args
            binary, flag, socket_arg = argv.partition(" --server ")
            if not flag:
                continue
            path = Path(socket_arg.removesuffix(" --debug"))
            matches_binary = (
                zellij is not None
                and command == Path(zellij).resolve().name
                and binary in {os.path.abspath(zellij), os.path.realpath(zellij)}
            )

        if not path.is_absolute() or path.resolve() != contract_dir / path.name:
            continue
        roots.add(pid)
        if matches_binary:
            verified.add(pid)
        if matches_binary or path.is_socket():
            sessions.add(path.name)

    observed = roots.copy()
    while children := {
        pid: process.parent
        for pid, process in live.items()
        if pid not in observed
        and process.parent in observed
        and (not linux or process.started >= live[process.parent].started)
    }:
        verified.update(pid for pid, parent in children.items() if parent in verified)
        observed.update(children)
    pane_group_leaders.update(
        (pid, live[pid].started) for pid in verified - roots if live[pid].pgid == pid
    )
    return (
        sessions,
        {(pid, live[pid].started) for pid in observed},
        {(pid, live[pid].started) for pid in verified},
        live,
    )


def _ps_processes(pid=None, *, timeout=5):
    selection = ["-U", str(os.getuid())] if pid is None else ["-p", str(pid)]
    result = subprocess.run(
        [
            "ps",
            *selection,
            "-o",
            "pid=",
            "-o",
            "ppid=",
            "-o",
            "pgid=",
            "-o",
            "stat=",
            "-o",
            "lstart=",
        ],
        env={**os.environ, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        start_new_session=True,
    )
    if pid is not None and result.returncode == 1 and not (result.stdout or result.stderr):
        return {}  # The target exited before the recheck.
    result.check_returncode()
    processes = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 9 and all(field.isdigit() for field in fields[:3]):
            target, parent, pgid, state, *started = fields
            if not state.startswith("Z"):
                processes[int(target)] = _LiveProcess(int(parent), tuple(started), int(pgid))
    return processes
