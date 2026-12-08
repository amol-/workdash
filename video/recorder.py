"""Record a persistent real Zellij session with a timestamped evidence journal."""

import codecs
import fcntl
import hashlib
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import termios
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

_SITE = Path(__file__).resolve().parent.parent / "site"
if str(_SITE) not in sys.path:
    sys.path.insert(0, str(_SITE))

from capture.zellij_teardown import teardown_zellij  # noqa: E402

from workdash.control import WorkdashControlClient, WorkdashControlError  # noqa: E402

REHEARSAL_LABEL = "TEST/REHEARSAL - offline fixture, not a live recording"
POLL_INTERVAL = 0.1
PROBE_INTERVAL = 2.0
SCREEN_POLL = 0.5
EXCERPT_LIMIT = 2000


class CaptureError(RuntimeError):
    """A capture step failed; the partial recording is preserved."""


def check_run_dir(run_dir, *, live, output_dir=None, host=None):
    """Enforce fresh, approved run directories and the rehearsal/live boundary."""
    run_dir = Path(run_dir)
    manifest_path = run_dir / "manifest.json"
    if run_dir.exists():
        try:
            mode = json.loads(manifest_path.read_text()).get("mode")
        except (OSError, ValueError):
            mode = None
        if live and mode == "rehearsal":
            raise CaptureError("a rehearsal recording cannot be exported as a live run")
        raise CaptureError("run directory already exists; re-run capture in a new run directory")
    if live:
        if not output_dir:
            raise CaptureError("live capture requires the manifest output directory")
        output = Path(output_dir)
        if (
            run_dir.resolve() != output.resolve()
            and output.resolve() not in run_dir.resolve().parents
        ):
            raise CaptureError("run directory is outside the approved output directory")
        match = re.fullmatch(r"(127\.0\.0\.1|localhost):([0-9]{1,5})", host or "")
        if not match or not 1 <= int(match.group(2)) <= 65535:
            raise CaptureError("live capture requires a loopback Workdash control address")


class Journal:
    """Incrementally stream the cast, timeline and evidence journals to disk."""

    def __init__(self, run_dir, *, mode, recipe_path, label=None):
        self.run_dir = Path(run_dir)
        raw = self.run_dir / "raw"
        raw.mkdir(parents=True, exist_ok=False)
        self.cast_path = raw / "session-01.cast"
        self._cast = (raw / "session-01.cast").open("w", encoding="utf-8")
        self._timeline = (raw / "timeline.jsonl").open("w", encoding="utf-8")
        self._evidence = (raw / "evidence.jsonl").open("w", encoding="utf-8")
        self._start = time.monotonic()
        self._recipe_sha = hashlib.sha256(Path(recipe_path).read_bytes()).hexdigest()
        self._manifest = {
            "version": 1,
            "status": "partial",
            "mode": mode,
            "recipe_sha256": self._recipe_sha,
            "label": label,
            "started_utc": datetime.now(UTC).isoformat(),
        }
        self._write_manifest()

    def _write_manifest(self):
        (self.run_dir / "manifest.json").write_text(json.dumps(self._manifest, indent=2) + "\n")

    def _stamp(self):
        now = time.monotonic()
        return {"t": round(now - self._start, 3), "utc": datetime.now(UTC).isoformat()}

    def _line(self, handle, kind, **fields):
        handle.write(json.dumps({**self._stamp(), "kind": kind, **fields}) + "\n")
        handle.flush()

    def event(self, kind, **fields):
        self._line(self._timeline, kind, **fields)

    def evidence(self, kind, **fields):
        self._line(self._evidence, kind, **fields)

    def cast_header(self, size, title):
        self._cast.write(
            json.dumps(
                {
                    "version": 2,
                    "width": size[0],
                    "height": size[1],
                    "timestamp": int(datetime.now(UTC).timestamp()),
                    "title": title,
                }
            )
            + "\n"
        )
        self._cast.flush()

    def output(self, text):
        if text:
            self._cast.write(
                json.dumps([round(time.monotonic() - self._start, 3), "o", text]) + "\n"
            )
            self._cast.flush()

    def marker(self, marker_id):
        self._cast.write(
            json.dumps([round(time.monotonic() - self._start, 3), "m", marker_id]) + "\n"
        )
        self._cast.flush()
        self.event("marker", id=marker_id)
        self.evidence("marker", id=marker_id)

    def finish(self, status):
        self._manifest["status"] = status
        self._manifest["finished_utc"] = datetime.now(UTC).isoformat()
        self._write_manifest()
        for handle in (self._cast, self._timeline, self._evidence):
            handle.close()
        sums = self.run_dir / "raw" / "sha256sums.txt"
        lines = []
        for path in sorted((self.run_dir / "raw").iterdir()):
            if path.name == "sha256sums.txt":
                continue
            lines.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}")
        manifest_hash = hashlib.sha256((self.run_dir / "manifest.json").read_bytes()).hexdigest()
        lines.append(f"{manifest_hash}  ../manifest.json")
        sums.write_text("\n".join(lines) + "\n")


class Recorder:
    """A single persistent Zellij client on a PTY, drained continuously."""

    def __init__(self, env, size, journal, run_deadline=None, *, dashboard=False):
        self.env = {**env, "ZELLIJ_SOCKET_DIR": os.path.realpath(env["ZELLIJ_SOCKET_DIR"])}
        socket_dir = Path(self.env["ZELLIJ_SOCKET_DIR"])
        socket_dir.mkdir(mode=0o700, exist_ok=True)
        config = socket_dir / "recorder.kdl"
        config.write_text(
            "mouse_mode true\nshow_setup_screen false\nshow_startup_tips false\nshow_release_notes false\nauto_layout false\n"
        )
        self.env["ZELLIJ_CONFIG_FILE"] = str(config)
        self.name = "wdv-" + uuid.uuid4().hex[:8]
        self.journal = journal
        self.run_deadline = run_deadline
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        args = ["zellij", "--session", self.name]
        if dashboard:
            layout = socket_dir / "dashboard.kdl"
            layout.write_text('layout { pane command="workdash"; }')
            args += ["--new-session-with-layout", str(layout)]
        pid, fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))
            os.execvpe("zellij", args, self.env)
        self.pid, self.fd = pid, fd

    def _zellij(self, *args, timeout=10):
        return subprocess.run(
            ["zellij", "--session", self.name, "action", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def pump(self, timeout=POLL_INTERVAL):
        """Drain pending PTY output into the cast; return True if any arrived."""
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return False
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            raise CaptureError("the Zellij client exited during capture") from None
        if not data:
            raise CaptureError("the Zellij client exited during capture")
        self.journal.output(self._decoder.decode(data))
        return True

    def drain(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.pump(min(POLL_INTERVAL, max(0.0, deadline - time.monotonic())))

    def send_keys(self, value):
        os.write(self.fd, value.encode())

    def visible_screen(self):
        # The server can still be starting, so a failed dump just means no
        # visible content yet; the surrounding wait enforces the deadline.
        timeout = 5.0
        if self.run_deadline is not None:
            timeout = min(timeout, max(0.1, self.run_deadline - time.monotonic()))
        try:
            result = self._zellij("dump-screen", timeout=timeout)
        except subprocess.TimeoutExpired:
            return ""
        return result.stdout if result.returncode == 0 else ""

    def wait_visible(self, needle, timeout):
        deadline = time.monotonic() + timeout
        next_screen = 0.0
        while time.monotonic() < deadline:
            self.pump()
            if time.monotonic() >= next_screen:
                next_screen = time.monotonic() + SCREEN_POLL
                if needle in self.visible_screen():
                    return
        raise CaptureError(f"timed out waiting for {needle!r} on the visible screen")

    def wait_dashboard(self, timeout):
        deadline = time.monotonic() + timeout
        host = self.env.get("WORKDASH_HOST", "")
        while time.monotonic() < deadline:
            self.pump()
            if host:
                try:
                    session = WorkdashControlClient(host).dashboard_session(
                        timeout=min(0.5, max(0.1, deadline - time.monotonic()))
                    )
                except WorkdashControlError:
                    continue
                if session != self.name:
                    raise CaptureError("dashboard belongs to a different Zellij session")
                return
            elif self.visible_screen().strip():
                return
        raise CaptureError("timed out waiting for the dashboard to become ready")

    def agent_pane(self, deadline, pane_title=None):
        panes = json.loads(
            self._zellij("list-panes", "-aj", timeout=min(10, _remaining(deadline))).stdout
        )
        candidates = [
            p
            for p in panes
            if not p["is_plugin"]
            and p.get("title", "").startswith("code_")
            and not p.get("exited")
            and (pane_title is None or p.get("title") == pane_title)
        ]
        if not candidates:
            raise CaptureError("no agent pane found")
        if len(candidates) != 1:
            raise CaptureError("ambiguous agent panes")
        return candidates[0]

    def focus_pane(self, kind, deadline, pane_title=None):
        if kind == "agent":
            match = (
                self.agent_pane(deadline, pane_title) if pane_title else self.agent_pane(deadline)
            )
        else:
            panes = json.loads(
                self._zellij("list-panes", "-aj", timeout=min(10, _remaining(deadline))).stdout
            )
            candidates = [
                p
                for p in panes
                if not p["is_plugin"]
                and not p.get("title", "").startswith("code_")
                and "workdash" in p.get("title", "").lower()
            ]
            if len(candidates) != 1:
                raise CaptureError("no unique dashboard pane found")
            match = candidates[0]
        tabs = json.loads(
            self._zellij("list-tabs", "-sj", timeout=min(10, _remaining(deadline))).stdout
        )
        tab = next(t for t in tabs if t["tab_id"] == match["tab_id"])
        position = tab["position"] + 1
        if not 1 <= position <= 9:
            raise CaptureError("cannot focus a pane beyond the ninth tab")
        if not tab["active"]:
            self.send_keys(f"\x14{position}")
            while time.monotonic() < deadline:
                self.pump(min(POLL_INTERVAL, _remaining(deadline)))
                tabs = json.loads(
                    self._zellij("list-tabs", "-sj", timeout=min(10, _remaining(deadline))).stdout
                )
                if any(t["tab_id"] == match["tab_id"] and t["active"] for t in tabs):
                    break
            else:
                raise CaptureError(f"could not focus the {kind} tab")
        x, y = match["pane_x"] + 1, match["pane_y"] + 1
        self.send_keys(f"\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m")
        while time.monotonic() < deadline:
            self.pump(min(POLL_INTERVAL, _remaining(deadline)))
            panes = json.loads(
                self._zellij("list-panes", "-aj", timeout=min(10, _remaining(deadline))).stdout
            )
            tabs = json.loads(
                self._zellij("list-tabs", "-sj", timeout=min(10, _remaining(deadline))).stdout
            )
            if any(
                p["id"] == match["id"]
                and not p["is_plugin"]
                and p["is_focused"]
                and any(t["tab_id"] == p["tab_id"] and t["active"] for t in tabs)
                for p in panes
            ):
                return
        raise CaptureError(f"could not focus the {kind} pane")

    def close(self):
        try:
            with suppress(ProcessLookupError):
                os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
            teardown_zellij(shutil.which("zellij", path=self.env["PATH"]), self.env)
        finally:
            os.close(self.fd)


def run_capture(
    recipe, recipe_path, run_dir, *, mode, env, variables, label=None, stdin=None, cli_baseline=None
):
    """Run all scenes in one persistent session; preserve partial output on failure."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=False)
    journal = Journal(run_dir, mode=mode, recipe_path=recipe_path, label=label)
    size = (recipe["terminal"]["cols"], recipe["terminal"]["rows"])
    title = REHEARSAL_LABEL if mode == "rehearsal" else recipe["name"]
    limits = recipe["limits"]
    deadline = time.monotonic() + limits["run_seconds"]
    recorder = None
    error = None
    status = "captured"
    sessions = {"agent_sessions": 0}
    try:
        try:
            recorder = Recorder(
                env,
                size,
                journal,
                run_deadline=deadline,
                dashboard=mode == "live" and bool(env.get("WORKDASH_HOST")),
            )
            journal.cast_header(size, title)
            if mode == "rehearsal":
                journal.output(REHEARSAL_LABEL + "\n")
            journal.event("start", mode=mode, recipe=recipe["name"])
        except OSError as exc:
            raise CaptureError(f"capture startup failed: {exc}") from None
        for scene in recipe["scenes"]:
            for index, step in enumerate(scene["steps"]):
                journal.event("step_started", scene=scene["id"], step=index, type=step["type"])
                if mode == "live" and env.get("WORKDASH_HOST"):
                    recorder.wait_dashboard(min(limits["step_seconds"], _remaining(deadline)))
                _run_step(
                    step,
                    recorder,
                    journal,
                    env,
                    variables,
                    stdin,
                    deadline,
                    limits,
                    sessions,
                    cli_baseline,
                )
                journal.event("step_finished", scene=scene["id"], step=index, type=step["type"])
        journal.event("capture_end")
    except CaptureError as exc:
        error = exc
        status = "partial"
        kind = "timeout" if str(exc).startswith("timed out") else "interruption"
        journal.event(kind, reason=str(exc))
    except BaseException as exc:
        # Any other failure still leaves a partial manifest, not a captured one.
        status = "partial"
        journal.event("interruption", reason=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        close_error = None
        if recorder is not None:
            try:
                recorder.close()
            except BaseException as exc:
                close_error = exc
        journal.finish(status)
        if close_error is not None:
            # A teardown failure must not mask the step error that caused it.
            if error is not None:
                raise error from close_error
            raise close_error
    if error:
        raise error


def _run_step(
    step, recorder, journal, env, variables, stdin, deadline, limits, sessions, cli_baseline
):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CaptureError("run time limit exceeded")
    kind = step["type"]
    if kind == "wait_ready":
        recorder.wait_dashboard(min(step["timeout"], remaining))
    elif kind == "marker":
        journal.marker(step["id"])
    elif kind == "checkpoint":
        journal.event("checkpoint", id=step["id"], requirements=step["requirements"])
        journal.evidence("checkpoint", id=step["id"], operator_review_required=True)
    elif kind == "keys":
        recorder.send_keys(step["value"])
        recorder.drain(min(0.2, remaining))
    elif kind == "wait_screen":
        recorder.wait_visible(step["contains"], min(step["timeout"], remaining))
    elif kind == "wait_evidence":
        _wait_evidence(step, recorder, journal, env, variables, remaining)
    elif kind == "focus_pane":
        recorder.focus_pane(
            step["pane"],
            deadline,
            **({"pane_title": step["pane_title"]} if "pane_title" in step else {}),
        )
    elif kind == "hold":
        seconds = min(step["seconds"], remaining)
        recorder.drain(seconds)
        journal.event("hold_end", seconds=seconds)
    elif kind == "operator_pause":
        journal.event("operator_pause", prompt=step["prompt"])
        answer = _read_operator_line(stdin, remaining)
        if not answer:
            raise CaptureError(f"operator input required: {step['prompt']}")
        journal.event("operator_input", prompt=step["prompt"])
    elif kind == "workdash_write":
        _workdash_write(step, recorder, journal, env, deadline)
    elif kind == "cli":
        _run_cli(step, recorder, journal, env, variables, remaining, limits, sessions, cli_baseline)
    else:
        raise CaptureError(f"unsupported step type: {kind}")


def _read_operator_line(stdin, remaining):
    if stdin is None:
        return ""
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, ValueError):
        # In-memory streams cannot be polled; read them directly.
        return stdin.readline()
    ready, _, _ = select.select([fd], [], [], max(0.0, remaining))
    if not ready:
        raise CaptureError("run time limit exceeded")
    return stdin.readline()


def _resolve(value, variables):
    return variables.get(value, value) if value.startswith("${") else value


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise CaptureError("run time limit exceeded")
    return left


def _run_cli(step, recorder, journal, env, variables, remaining, limits, sessions, cli_baseline):
    argv = [_resolve(arg, variables) for arg in step["argv"]]
    journal.event("cli", argv=argv)
    if argv[:2] == ["workdash", "autodispatch"]:
        sessions["agent_sessions"] += 1
        if sessions["agent_sessions"] > limits["max_agent_sessions"]:
            raise CaptureError(f"agent session limit exceeded: {limits['max_agent_sessions']}")
    while recorder.pump(0):
        pass
    run_argv, run_env, run_cwd = argv, env, None
    if cli_baseline is not None and argv == cli_baseline["command"]:
        # Baseline steps run the preflight-verified executable, not ambient PATH.
        run_argv = [str(Path(cli_baseline["dir"]) / ".venv/bin" / argv[0]), *argv[1:]]
        run_env = cli_baseline["env"]
        run_cwd = cli_baseline["dir"]
    try:
        result = subprocess.run(
            run_argv, env=run_env, cwd=run_cwd, capture_output=True, text=True, timeout=remaining
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CaptureError(f"command failed: {shlex.join(argv)}: {exc}") from None
    excerpt = (result.stdout or result.stderr)[-EXCERPT_LIMIT:]
    journal.evidence("cli_output", argv=argv, returncode=result.returncode, excerpt=excerpt.strip())
    if result.returncode:
        raise CaptureError(f"command exited {result.returncode}: {shlex.join(argv)}")
    if "bind" in step:
        try:
            payload = json.loads(result.stdout)
            variables[f"${{{step['bind']}.id}}"] = payload["id"]
        except (ValueError, KeyError, TypeError):
            raise CaptureError("bound command did not return a session id") from None


def _wait_evidence(step, recorder, journal, env, variables, remaining):
    subject = _resolve(step["subject"], variables)
    deadline = time.monotonic() + min(step["timeout"], remaining)
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        recorder.drain(min(POLL_INTERVAL, left))
        left = deadline - time.monotonic()
        observation = _probe(step["probe"], subject, env, max(0.1, left))
        if observation is not None and _satisfied(step, observation):
            journal.evidence("probe", probe=step["probe"], subject=subject, **observation)
            return
        left = deadline - time.monotonic()
        if left > 0:
            time.sleep(min(PROBE_INTERVAL, left))
    raise CaptureError(f"timed out waiting for evidence {step['probe']} on {subject!r}")


def _probe(probe, subject, env, timeout):
    if probe == "native_children":
        repo, _, number = subject.partition("#")
        try:
            result = subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{repo}/issues/{number}/sub_issues?per_page=100",
                    "--paginate",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode:
            return None
        try:
            children = json.loads(result.stdout)
        except ValueError:
            return None
        return {
            "count": len(children),
            "children": [
                {
                    "number": child.get("number"),
                    "title": child.get("title"),
                    "state": child.get("state"),
                    "url": child.get("url"),
                }
                for child in children
                if isinstance(child, dict)
            ],
        }
    if probe == "autodispatch_session":
        host = env.get("WORKDASH_HOST", "")
        if not host:
            return None
        try:
            return WorkdashControlClient(host).request(
                "autodispatch_status", {"id": subject}, timeout=min(5, timeout)
            )
        except WorkdashControlError:
            return None
    raise CaptureError(f"unsupported probe: {probe}")


def _satisfied(step, observation):
    if step["probe"] == "native_children":
        return observation["count"] >= step["min_count"]
    return observation.get("session") is not None


def _workdash_write(step, recorder, journal, env, deadline):
    while recorder.pump(0):
        pass
    try:
        info = subprocess.run(
            ["workdash", "info", "--json", "--all"],
            env=env,
            capture_output=True,
            text=True,
            timeout=min(30, _remaining(deadline)),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CaptureError(f"could not list live panes for the attributed write: {exc}") from None
    if info.returncode:
        raise CaptureError("could not list live panes for the attributed write")
    try:
        payload = json.loads(info.stdout)
        panes = payload["panes"]
    except (ValueError, KeyError, TypeError):
        raise CaptureError("could not parse live pane state") from None
    if payload.get("session") != recorder.name:
        raise CaptureError("dashboard belongs to a different Zellij session")
    selected = (
        recorder.agent_pane(deadline, step["pane_title"])
        if "pane_title" in step
        else recorder.agent_pane(deadline)
    )
    pane_id = f"terminal_{selected['id']}"
    if not any(
        p.get("kind") == "agent" and p.get("state") != "exited" and p.get("pane_id") == pane_id
        for p in panes
        if isinstance(p, dict)
    ):
        raise CaptureError("no owned agent pane is accepting input")
    try:
        result = subprocess.run(
            ["workdash", "write", pane_id, step["message"]],
            env=env,
            capture_output=True,
            text=True,
            timeout=min(30, _remaining(deadline)),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CaptureError(f"the attributed write did not finish: {exc}") from None
    journal.evidence(
        "attributed_write",
        pane=pane_id,
        attribution=step["attribution"],
        returncode=result.returncode,
    )
    if result.returncode:
        raise CaptureError("the attributed write failed")
