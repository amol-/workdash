"""Reap run-owned Zellij processes even if the pytest controller is killed."""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NamedTuple

from capture.zellij_teardown import (
    kill_zellij_survivor,
    read_linux_process,
    teardown_zellij,
    zellij_survivors,
)

_RUN_ROOT = "WORKDASH_TEST_ROOT"


def watch_zellij_run():
    """Publish the run root and start a detached reaper that waits for controller EOF."""
    root = Path(tempfile.mkdtemp(prefix="wd-z", dir="/tmp"))
    with (root / "cleanup.log").open("w") as log:
        cleanup = subprocess.Popen(
            [sys.executable, __file__, root],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "site")},
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log,
            start_new_session=True,
        )
    previous_root = os.environ.get(_RUN_ROOT)
    os.environ[_RUN_ROOT] = str(root)

    def finish():
        if previous_root is None:
            del os.environ[_RUN_ROOT]
        else:
            os.environ[_RUN_ROOT] = previous_root
        cleanup.communicate()
        if cleanup.returncode:
            raise RuntimeError((root / "cleanup.log").read_text())

    return finish


@contextmanager
def shared_zellij_socket_dir():
    """Hold the run open while a worker can still create Zellij sessions."""
    root = Path(os.environ[_RUN_ROOT])
    with (root / "workers").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        yield tempfile.mkdtemp(prefix="s-", dir=root)


@contextmanager
def private_zellij_socket_dir():
    """Allocate a private server directory with the run reaper as fallback."""
    sockets = tempfile.mkdtemp(prefix="s-", dir=os.environ[_RUN_ROOT])
    try:
        # The detached reaper does not inherit test-specific PATH overrides.
        if zellij := shutil.which("zellij"):
            Path(sockets, "executable").symlink_to(os.path.abspath(zellij))
        yield sockets
    finally:
        if Path(sockets).exists():
            teardown_test_socket_dir(sockets)


def zellij_cache_dir():
    """Allocate a per-test cache that the run reaper can remove."""
    return tempfile.TemporaryDirectory(prefix="c-", dir=os.environ[_RUN_ROOT])


def teardown_test_socket_dir(socket_dir):
    socket_dir = Path(socket_dir)
    # Worker sessions do not share a cache; never delete from the user's cache.
    env = {**os.environ, "XDG_CACHE_HOME": str(socket_dir / "cleanup-cache")}
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "ZELLIJ_SESSION_ID"):
        env.pop(key, None)
    executable = socket_dir / "executable"
    zellij = str(executable.readlink()) if executable.is_symlink() else shutil.which("zellij")
    for sockets in (socket_dir, socket_dir / "zellij"):
        if sockets.is_symlink() or not sockets.is_dir():
            continue
        teardown_observed_zellij(zellij, {**env, "ZELLIJ_SOCKET_DIR": str(sockets)})
    shutil.rmtree(socket_dir)


def teardown_observed_zellij(zellij, env):
    """Keep the reaper informed if a test dies during directory teardown."""
    sockets = Path(env["ZELLIJ_SOCKET_DIR"])
    snapshot = None

    def record(owned, pane_groups):
        nonlocal snapshot
        snapshot = _write_orphan_snapshot(
            sockets,
            ((identity, sockets.name) for identity in owned),
            ((identity, sockets.name) for identity in pane_groups),
            replace=snapshot,
        )

    teardown_zellij(zellij, env, before_orphaning=record)
    if snapshot is not None:
        snapshot.unlink()


def teardown_zellij_sessions(zellij, env, clients, *, previously_owned=None):
    """Delete sessions and verify that their clients, servers and panes have exited."""
    by_name = {}
    for name, pid in clients:
        by_name.setdefault(name, set()).add(pid)
    owned = dict(previously_owned or {})
    pane_groups = {}
    snapshot = None
    try:
        # Record descendants before Zellij can hang them up and orphan them.
        discovery_deadline = time.monotonic() + 5
        while True:
            try:
                current = zellij_session_processes(
                    zellij,
                    env,
                    by_name,
                    pane_groups=pane_groups,
                    deadline=discovery_deadline,
                    previously_owned=previously_owned,
                )
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= discovery_deadline:
                    raise
        owned.update(current)
        # Stop startup/attach clients so they cannot launch a server during deletion.
        for (pid, _), name in current.items():
            if pid in by_name[name]:
                with suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
        owned.update(
            zellij_session_processes(
                zellij, env, by_name, pane_groups=pane_groups, previously_owned=previously_owned
            )
        )
        sockets = env.get("ZELLIJ_SOCKET_DIR") or Path(env["XDG_RUNTIME_DIR"]) / "zellij"
        snapshot = _write_orphan_snapshot(sockets, owned.items(), pane_groups.items())
        for name in by_name:
            with suppress(subprocess.TimeoutExpired):
                subprocess.run(
                    [zellij, "delete-session", "--force", name],
                    env=env,
                    capture_output=True,
                    timeout=5,
                    start_new_session=True,
                )
        owned.update(
            zellij_session_processes(zellij, env, by_name, previously_owned=previously_owned)
        )
    finally:
        reap_owned_zellij_processes(owned, pane_groups)
        if snapshot is not None:
            snapshot.unlink()


def stop_zellij_session_for_resurrection(
    zellij, env, name, clients, previously_owned, *, save=True, pane_pid=None
):
    """Stop a session without losing track of any panes that survive it."""
    if pane_pid is not None:
        # An opaque socket ID can hide the server from session-name discovery.
        previously_owned[pane_pid, live_processes()[pane_pid].started] = name
    previously_owned.update(
        zellij_session_processes(zellij, env, {name: clients}, previously_owned=previously_owned)
    )
    if save:
        subprocess.run(
            [zellij, "--session", name, "action", "save-session"],
            env=env,
            capture_output=True,
            check=True,
            timeout=5,
        )
    _write_orphan_snapshot(env["ZELLIJ_SOCKET_DIR"], previously_owned.items(), ())
    subprocess.run(
        [zellij, "kill-session", name], env=env, capture_output=True, check=True, timeout=5
    )


def zellij_session_processes(
    zellij, env, sessions, *, pane_groups=None, deadline=None, previously_owned=None
):
    """Find the server by its private socket path, even if Workdash started it."""

    def ps_timeout():
        if deadline is None:
            return 5
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("Zellij process discovery", 5)
        return min(0.3, remaining)

    live = live_processes(timeout=ps_timeout())
    socket_dir = (
        Path(env["ZELLIJ_SOCKET_DIR"])
        if "ZELLIJ_SOCKET_DIR" in env
        else Path(env["XDG_RUNTIME_DIR"]) / "zellij"
    ).resolve()
    listing = subprocess.run(
        ["ps", "-ww", "-U", str(os.getuid()), "-o", "pid=", "-o", "args="],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
        timeout=ps_timeout(),
        start_new_session=True,
    ).stdout
    candidates = set()
    for line in listing.splitlines():
        if " --server " in line and f"/{socket_dir.name}/" in line:
            pid = line.split(maxsplit=1)[0]
            if pid.isdecimal() and int(pid) in live:
                candidates.add(int(pid))

    servers = {}
    for pid in candidates:
        # Re-read candidates by PID: multiline arguments can look like rows in the bulk listing.
        if sys.platform == "linux":
            # ps can rewrite non-ASCII paths and lose argument boundaries.
            try:
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().removesuffix(b"\0").split(b"\0")
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if len(argv) < 3 or argv[1] != b"--server" or not os.path.isabs(argv[0]):
                continue
            socket_arg = os.fsdecode(argv[2])
        else:
            args = subprocess.run(
                ["ps", "-ww", "-p", str(pid), "-o", "args="],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=ps_timeout(),
                start_new_session=True,
            ).stdout.strip()
            executable, flag, socket_arg = args.partition(" --server ")
            # With flattened argv, require the known binary to reject embedded matches.
            if not flag or executable not in {os.path.abspath(zellij), os.path.realpath(zellij)}:
                continue
        socket = Path(socket_arg)
        if not socket.is_absolute() or not socket.resolve().parent.is_relative_to(socket_dir):
            continue
        name = socket.name
        if name not in sessions and sys.platform == "linux":
            # Newer Zellij names sockets by an opaque ID, but starts each server
            # with ZELLIJ_SESSION_NAME set to the name used by its client.
            with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
                server_env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                name = next(
                    (
                        session
                        for session in sessions
                        if b"ZELLIJ_SESSION_NAME=" + os.fsencode(session) in server_env
                    ),
                    name,
                )
        if name in sessions:
            servers[name] = pid

    owned = {}
    for name, clients in sessions.items():
        roots = {pid for pid in clients if pid in live and live[pid].parent == os.getpid()}
        roots.update(
            pid
            for (pid, started), owner in (previously_owned or {}).items()
            if owner == name and pid in live and live[pid].started == started
        )
        if name in servers:
            roots.add(servers[name])
        pids = roots.copy()
        while descendants := {pid for pid, proc in live.items() if proc.parent in pids} - pids:
            pids.update(descendants)
        owned.update({(pid, live[pid].started): name for pid in pids})
        if pane_groups is not None:
            # Only follow groups led by owned descendants, not the client's or server's group.
            pane_groups.update(
                {(pid, live[pid].started): name for pid in pids - roots if live[pid].pgid == pid}
            )
    return owned


def reap_owned_zellij_processes(owned, pane_groups=None):
    deadline = time.monotonic() + 5
    signaled = set()
    remaining = 5
    survivors = {}
    pane_groups = pane_groups or {}
    while True:
        try:
            live = live_processes(timeout=min(0.5, remaining))
            matching, group_members = zellij_survivors(live, owned, pane_groups)
            survivors = {
                identity: pane_groups[leader] for identity, leader in group_members.items()
            }
            survivors.update((identity, owned[identity]) for identity in matching)
            if not survivors:
                return
            for pid, started in survivors.keys() - signaled:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                with suppress(PermissionError):
                    kill_zellij_survivor(pid, started, timeout=min(0.5, remaining))
                signaled.add((pid, started))
        except subprocess.TimeoutExpired as error:
            timeout = error
        else:
            timeout = None
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.05, remaining))
            remaining = deadline - time.monotonic()
        if remaining <= 0:
            if survivors:
                raise AssertionError(
                    "Zellij cleanup left live processes: "
                    + "; ".join(
                        f"{name}: PID {pid} ({live[pid].command})"
                        for (pid, _), name in survivors.items()
                    )
                ) from timeout
            raise timeout


def live_processes(*, timeout=5):
    # Start times keep snapshots taken before a mid-test kill from targeting reused PIDs.
    result = subprocess.run(
        [
            "ps",
            "-U",
            str(os.getuid()),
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
            "-o",
            "ucomm=",
        ],
        env={**os.environ, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
        timeout=timeout,
        start_new_session=True,
    )
    processes = {}
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=9)
        if len(fields) >= 9 and all(field.isdigit() for field in fields[:3]):
            pid, parent, pgid, state, *started = fields[:9]
            if state.startswith("Z"):
                continue
            if sys.platform == "linux":
                # Match the kernel start-time identity used for directory teardown.
                process = read_linux_process(Path(f"/proc/{pid}"))
                if process is None or (process.parent, process.pgid) != (int(parent), int(pgid)):
                    continue
                started = process.started
            else:
                started = tuple(started)
            processes[int(pid)] = _LiveProcess(
                int(parent), started, fields[9] if len(fields) == 10 else "", int(pgid)
            )
    return processes


def _write_orphan_snapshot(sockets, owned, pane_groups, *, replace=None):
    root = os.environ.get(_RUN_ROOT)
    if not root or not Path(sockets).resolve().is_relative_to(Path(root).resolve()):
        return None
    owned = list(owned)
    if not owned:
        return None
    with tempfile.NamedTemporaryFile(mode="w", dir=root, prefix="orphans-", delete=False) as file:
        json.dump((owned, list(pane_groups)), file)
    pending = Path(file.name)
    return pending.replace(replace if replace is not None else pending.with_suffix(".json"))


def _reap_zellij_run(root):
    sys.stdin.buffer.read()
    with (root / "workers").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        failures = []
        for sockets in root.glob("s-*"):
            if sockets.is_symlink():
                continue
            try:
                teardown_test_socket_dir(str(sockets))
            except Exception as error:
                failures.append(error)
        orphans, groups = {}, {}
        for snapshot in root.glob("orphans-*.json"):
            for identities, destination in zip(json.loads(snapshot.read_text()), (orphans, groups)):
                destination.update(
                    ((pid, tuple(start) if isinstance(start, list) else start), name)
                    for (pid, start), name in identities
                )
        if orphans:
            reap_owned_zellij_processes(orphans, groups)
        if failures:
            raise ExceptionGroup("Zellij teardown failed", failures)
    shutil.rmtree(root)


class _LiveProcess(NamedTuple):
    parent: int
    started: int | tuple[str, ...]
    command: str
    pgid: int


if __name__ == "__main__":
    _reap_zellij_run(Path(sys.argv[1]))
