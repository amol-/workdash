"""Deterministic capture tests against a real isolated Zellij session."""

import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "video"))

import editor  # noqa: E402
import recorder  # noqa: E402

pytestmark = pytest.mark.private_zellij_server

ZELLIJ_CONFIG = (
    "show_setup_screen false\nshow_startup_tips false\nshow_release_notes false\n"
    "simplified_ui true\nauto_layout false\n"
)


def _stub_env(work: Path) -> dict:
    if shutil.which("zellij") is None:
        pytest.skip("Zellij is not installed")
    home = work / "home"
    (home / ".config/zellij").mkdir(parents=True)
    (work / "config.kdl").write_text(ZELLIJ_CONFIG)
    (work / "sockets").mkdir()
    stub = work / "stub-shell"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, tty\n"
        "tty.setraw(sys.stdin.fileno())\n"
        "print('STUB-READY', flush=True)\n"
        "while True:\n"
        "    ch = os.read(0, 1)\n"
        "    if not ch:\n"
        "        break\n"
        "    print('ECHO:' + ch.decode(), flush=True)\n"
    )
    stub.chmod(0o755)
    fake_gh = work / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if 'sub_issues' in ' '.join(sys.argv):\n"
        "    print(json.dumps([\n"
        "        {'number': 46, 'title': 'Child A', 'state': 'OPEN', 'url': 'https://example/46'},\n"
        "        {'number': 47, 'title': 'Child B', 'state': 'OPEN', 'url': 'https://example/47'},\n"
        "    ]))\n"
        "else:\n"
        "    print('[]')\n"
    )
    fake_gh.chmod(0o755)
    stub_json = work / "stubjson"
    stub_json.write_text(f'#!{sys.executable}\nprint(\'{{"session": "abc123"}}\')\n')
    stub_json.chmod(0o755)
    env = os.environ.copy()
    for key in (
        "ZELLIJ",
        "ZELLIJ_SESSION_NAME",
        "ZELLIJ_PANE_ID",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "WORKDASH_HOST",
    ):
        env.pop(key, None)
    env.update(
        HOME=str(home),
        XDG_CACHE_HOME=str(work / "cache"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"),
        XDG_STATE_HOME=str(home / ".local/state"),
        GIT_TERMINAL_PROMPT="0",
        ZELLIJ_CONFIG_FILE=str(work / "config.kdl"),
        ZELLIJ_SOCKET_DIR=str(work / "sockets"),
        TERM="xterm-256color",
        SHELL=str(stub),
        PATH=f"{work}:{os.environ['PATH']}",
    )
    return env


def _recipe(steps):
    return {
        "version": 1,
        "name": "stub",
        "terminal": {"cols": 80, "rows": 24},
        "limits": {"run_seconds": 120, "step_seconds": 30, "max_agent_sessions": 1},
        "tools": ["zellij"],
        "scenes": [{"id": "scene", "steps": steps}],
    }


def _run(tmp_path, recipe, steps_env=None, mode="live", label=None):
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        recorder.run_capture(
            recipe,
            recipe_path,
            run_dir,
            mode=mode,
            env=env,
            variables={"${parent_issue}": "demo/project#42"},
            label=label,
        )
        return run_dir
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _read_cast(run_dir):
    lines = (run_dir / "raw/session-01.cast").read_text().splitlines()
    return json.loads(lines[0]), [json.loads(line) for line in lines[1:]]


def _timeline(run_dir):
    return [json.loads(line) for line in (run_dir / "raw/timeline.jsonl").read_text().splitlines()]


def _evidence(run_dir):
    return [json.loads(line) for line in (run_dir / "raw/evidence.jsonl").read_text().splitlines()]


def test_capture_records_persistent_session_with_journals(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "marker", "id": "ready"},
            {"type": "wait_screen", "contains": "STUB-READY", "timeout": 30},
            {"type": "keys", "value": "x"},
            {"type": "wait_screen", "contains": "ECHO:x", "timeout": 15},
            {"type": "hold", "seconds": 1},
            {
                "type": "checkpoint",
                "id": "review",
                "requirements": [{"id": "r", "condition": "Review the pane."}],
            },
            {"type": "cli", "argv": ["printf", "cli-line\n"]},
            {"type": "cli", "argv": ["stubjson"], "bind": "session"},
            {
                "type": "wait_evidence",
                "probe": "native_children",
                "subject": "${parent_issue}",
                "min_count": 2,
                "timeout": 15,
            },
        ]
    )
    run_dir = _run(tmp_path, recipe)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["status"] == "captured"
    assert manifest["mode"] == "live"
    header, events = _read_cast(run_dir)
    assert header["version"] == 2 and header["width"] == 80 and header["height"] == 24
    output = "".join(event[2] for event in events if event[1] == "o")
    assert "STUB-READY" in output and "ECHO:x" in output
    assert ["ready"] == [event[2] for event in events if event[1] == "m"]
    kinds = [event["kind"] for event in _timeline(run_dir)]
    assert kinds[0] == "start" and kinds[-1] == "capture_end"
    assert "marker" in kinds and "hold_end" in kinds and "checkpoint" in kinds
    assert all("t" in event and "utc" in event for event in _timeline(run_dir))
    evidence_kinds = [event["kind"] for event in _evidence(run_dir)]
    assert "marker" in evidence_kinds and "probe" in evidence_kinds
    probe = next(event for event in _evidence(run_dir) if event["kind"] == "probe")
    assert probe["count"] == 2 and probe["subject"] == "demo/project#42"
    sums = (run_dir / "raw/sha256sums.txt").read_text()
    assert "session-01.cast" in sums and "timeline.jsonl" in sums and "evidence.jsonl" in sums
    assert "../manifest.json" in sums


def test_recorded_markers_and_evidence_drive_offline_edit(tmp_path, monkeypatch):
    run_dir = _run(
        tmp_path,
        _recipe(
            [
                {"type": "wait_ready", "timeout": 30},
                {"type": "marker", "id": "start"},
                {
                    "type": "wait_evidence",
                    "probe": "native_children",
                    "subject": "${parent_issue}",
                    "min_count": 2,
                    "timeout": 15,
                },
                {"type": "hold", "seconds": 1},
                {"type": "marker", "id": "end"},
            ]
        ),
        mode="rehearsal",
        label=recorder.REHEARSAL_LABEL,
    )
    _, events = _read_cast(run_dir)
    markers = {event[2]: event[0] for event in events if event[1] == "m"}
    evidence = _evidence(run_dir)
    reference = next(i for i, event in enumerate(evidence, 1) if event["kind"] == "probe")
    assert evidence[reference - 1]["count"] == 2
    raw = run_dir / "raw"
    original = {path.name: path.read_bytes() for path in raw.iterdir()}
    manifest = (run_dir / "manifest.json").read_bytes()
    edl = {
        "version": 1,
        "reviewed": True,
        "beats": [
            {
                "id": "observed",
                "source": "session-01",
                "in": {"marker": "start", "offset": 0},
                "out": {"marker": "end", "offset": 0},
                "speed": 2,
                "hold": 1,
                "narration": {"observation": reference},
                "evidence": [reference],
                "preview": False,
            }
        ],
    }
    edl_path = tmp_path / "edl.json"
    edl_path.write_text(json.dumps(edl))
    monkeypatch.setattr(socket, "socket", lambda *args, **kwargs: pytest.fail("network access"))
    editor.edit_recording(run_dir, edl_path)

    plan = json.loads((run_dir / "edit/timeline.json").read_text())
    beat = plan["beats"][0]
    assert (beat["source_start"], beat["source_end"]) == (markers["start"], markers["end"])
    assert beat["motion_end"] == pytest.approx((markers["end"] - markers["start"]) / 2)
    assert beat["output_end"] == pytest.approx(beat["motion_end"] + 1)
    assert beat["evidence"] == [reference]
    assert (plan["mode"], plan["label"]) == ("rehearsal", recorder.REHEARSAL_LABEL)
    assert (
        plan["source_sha256"]["evidence.jsonl"]
        == hashlib.sha256(original["evidence.jsonl"]).hexdigest()
    )
    assert plan["checksum_sha256"] == hashlib.sha256(original["sha256sums.txt"]).hexdigest()
    assert plan["edl_sha256"] == hashlib.sha256(edl_path.read_bytes()).hexdigest()
    assert (run_dir / "edit/edl.json").read_bytes() == edl_path.read_bytes()
    assert '"count": 2' in (run_dir / "edit/narration.md").read_text()
    assert {path.name: path.read_bytes() for path in raw.iterdir()} == original
    assert (run_dir / "manifest.json").read_bytes() == manifest


def test_rehearsal_capture_is_labelled_so_it_cannot_pass_as_live(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "marker", "id": "ready"},
        ]
    )
    run_dir = _run(tmp_path, recipe, mode="rehearsal", label=recorder.REHEARSAL_LABEL)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["mode"] == "rehearsal"
    assert manifest["status"] == "captured"
    assert "TEST/REHEARSAL" in manifest["label"]
    header, events = _read_cast(run_dir)
    assert "TEST/REHEARSAL" in header["title"]
    assert any("TEST/REHEARSAL" in event[2] for event in events)
    timeline = _timeline(run_dir)
    assert timeline[0]["kind"] == "start" and "t" in timeline[0] and "utc" in timeline[0]
    assert timeline[-1]["kind"] == "capture_end"
    evidence_kinds = [event["kind"] for event in _evidence(run_dir)]
    assert "marker" in evidence_kinds


def test_failed_step_preserves_valid_partial_recording(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "marker", "id": "ready"},
            {"type": "wait_screen", "contains": "NEVER-APPEARS", "timeout": 3},
        ]
    )
    with pytest.raises(recorder.CaptureError, match="NEVER-APPEARS"):
        _run(tmp_path, recipe)
    run_dir = tmp_path / "run"
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["status"] == "partial"
    header, events = _read_cast(run_dir)
    assert header["version"] == 2
    assert any(event[1] == "o" for event in events)
    kinds = [event["kind"] for event in _timeline(run_dir)]
    assert "timeout" in kinds and "capture_end" not in kinds
    assert (run_dir / "raw/sha256sums.txt").exists()


def test_operator_pause_requires_input(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "operator_pause", "prompt": "Review now"},
        ]
    )
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        import io

        with pytest.raises(recorder.CaptureError, match="operator input required"):
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={},
                stdin=io.StringIO(""),
            )
        assert json.loads((run_dir / "manifest.json").read_text())["status"] == "partial"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_unexpected_failure_still_marks_partial(tmp_path):
    recipe = _recipe([{"type": "wait_ready", "timeout": 30}])
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        # A host without a port makes wait_ready raise ValueError, not CaptureError.
        env["WORKDASH_HOST"] = "127.0.0.1"
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        with pytest.raises(ValueError):
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={},
            )
        manifest = json.loads((run_dir / "manifest.json").read_text())
        assert manifest["status"] == "partial"
        kinds = [event["kind"] for event in _timeline(run_dir)]
        assert "interruption" in kinds and "capture_end" not in kinds
        assert (run_dir / "raw/sha256sums.txt").exists()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_run_seconds_clamps_step_timeouts(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "cli", "argv": ["sleep", "30"]},
        ]
    )
    recipe["limits"] = {"run_seconds": 2, "step_seconds": 30, "max_agent_sessions": 1}
    start = time.monotonic()
    with pytest.raises(recorder.CaptureError):
        _run(tmp_path, recipe)
    assert time.monotonic() - start < 30
    manifest = json.loads((tmp_path / "run" / "manifest.json").read_text())
    assert manifest["status"] == "partial"


def test_live_boundaries_reject_unapproved_runs(tmp_path):
    with pytest.raises(recorder.CaptureError, match="manifest output directory"):
        recorder.check_run_dir(tmp_path / "run", live=True, host="127.0.0.1:8000")
    with pytest.raises(recorder.CaptureError, match="outside the approved output directory"):
        recorder.check_run_dir(
            tmp_path / "elsewhere" / "run",
            live=True,
            output_dir=str(tmp_path / "approved"),
            host="127.0.0.1:8000",
        )
    with pytest.raises(recorder.CaptureError, match="loopback"):
        recorder.check_run_dir(
            tmp_path / "approved" / "run",
            live=True,
            output_dir=str(tmp_path / "approved"),
            host="0.0.0.0:8000",
        )
    for bad_host in ("127.0.0.1", "127.0.0.1:0", "127.0.0.1:65536", "localhost:99999"):
        with pytest.raises(recorder.CaptureError, match="loopback"):
            recorder.check_run_dir(
                tmp_path / "approved" / "run",
                live=True,
                output_dir=str(tmp_path / "approved"),
                host=bad_host,
            )
    recorder.check_run_dir(
        tmp_path / "approved" / "run",
        live=True,
        output_dir=str(tmp_path / "approved"),
        host="localhost:65535",
    )
    rehearsal = tmp_path / "rehearsal-run"
    rehearsal.mkdir()
    (rehearsal / "manifest.json").write_text(json.dumps({"mode": "rehearsal"}))
    with pytest.raises(recorder.CaptureError, match="rehearsal"):
        recorder.check_run_dir(
            rehearsal, live=True, output_dir=str(tmp_path), host="127.0.0.1:8000"
        )
    with pytest.raises(recorder.CaptureError, match="already exists"):
        recorder.check_run_dir(rehearsal, live=False)
    existing = tmp_path / "existing-without-manifest"
    existing.mkdir()
    with pytest.raises(recorder.CaptureError, match="already exists"):
        recorder.check_run_dir(existing, live=False)
    recorder.check_run_dir(tmp_path / "fresh", live=False)


def test_max_agent_sessions_limit_is_enforced(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {
                "type": "cli",
                "argv": [
                    "workdash",
                    "autodispatch",
                    "${parent_issue}",
                    "--agent",
                    "claude",
                    "--json",
                ],
                "bind": "first",
            },
            {
                "type": "cli",
                "argv": [
                    "workdash",
                    "autodispatch",
                    "${parent_issue}",
                    "--agent",
                    "claude",
                    "--json",
                ],
                "bind": "second",
            },
        ]
    )
    recipe["limits"]["max_agent_sessions"] = 1
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        fake_workdash = work / "workdash"
        fake_workdash.write_text(f'#!{sys.executable}\nprint(\'{{"session": "abc123"}}\')\n')
        fake_workdash.chmod(0o755)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        with pytest.raises(recorder.CaptureError, match="agent session limit exceeded"):
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={"${parent_issue}": "demo/project#42"},
            )
        manifest = json.loads((run_dir / "manifest.json").read_text())
        assert manifest["status"] == "partial"
        # The second autodispatch was journaled but never executed.
        assert len([e for e in _timeline(run_dir) if e["kind"] == "cli"]) == 2
        assert len([e for e in _evidence(run_dir) if e["kind"] == "cli_output"]) == 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_journal_finalized_when_teardown_fails(tmp_path, monkeypatch):
    def fail_teardown(*args, **kwargs):
        raise RuntimeError("teardown unverified")

    monkeypatch.setattr(recorder, "teardown_zellij", fail_teardown)
    recipe = _recipe([{"type": "wait_ready", "timeout": 30}])
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        with pytest.raises(RuntimeError, match="teardown unverified"):
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={},
            )
        manifest = json.loads((run_dir / "manifest.json").read_text())
        assert manifest["status"] == "captured"
        assert "finished_utc" in manifest
        assert (run_dir / "raw/sha256sums.txt").exists()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_teardown_failure_does_not_mask_step_error(tmp_path, monkeypatch):
    def fail_teardown(*args, **kwargs):
        raise RuntimeError("teardown unverified")

    monkeypatch.setattr(recorder, "teardown_zellij", fail_teardown)
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "wait_screen", "contains": "NEVER-APPEARS", "timeout": 3},
        ]
    )
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        with pytest.raises(recorder.CaptureError, match="NEVER-APPEARS") as excinfo:
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={},
            )
        assert isinstance(excinfo.value.__cause__, RuntimeError)
        manifest = json.loads((run_dir / "manifest.json").read_text())
        assert manifest["status"] == "partial"
        assert "finished_utc" in manifest
        assert (run_dir / "raw/sha256sums.txt").exists()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_run_seconds_caps_workdash_write(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {
                "type": "workdash_write",
                "pane": "agent",
                "message": "hello",
                "attribution": "scripted operator",
            },
        ]
    )
    recipe["limits"] = {"run_seconds": 3, "step_seconds": 30, "max_agent_sessions": 1}
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        hanging_workdash = work / "workdash"
        hanging_workdash.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
        hanging_workdash.chmod(0o755)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        start = time.monotonic()
        with pytest.raises(recorder.CaptureError):
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={},
            )
        # The hanging workdash info is clamped to the run deadline instead of
        # its hardcoded 30s timeout.
        assert time.monotonic() - start < 30
        manifest = json.loads((run_dir / "manifest.json").read_text())
        assert manifest["status"] == "partial"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_operator_pause_is_bounded_by_run_seconds(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "operator_pause", "prompt": "Review now"},
        ]
    )
    recipe["limits"] = {"run_seconds": 3, "step_seconds": 30, "max_agent_sessions": 1}
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    read_fd, write_fd = os.pipe()
    try:
        env = _stub_env(work)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        start = time.monotonic()
        with pytest.raises(recorder.CaptureError, match="run time limit exceeded"):
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={},
                stdin=os.fdopen(read_fd, "r"),
            )
        assert time.monotonic() - start < 30
        manifest = json.loads((run_dir / "manifest.json").read_text())
        assert manifest["status"] == "partial"
    finally:
        os.close(write_fd)
        shutil.rmtree(work, ignore_errors=True)


def test_startup_failure_still_finalizes_journal_and_tears_down(tmp_path, monkeypatch):
    def fail_cast_header(self, *args, **kwargs):
        raise OSError("cast unavailable")

    monkeypatch.setattr(recorder.Journal, "cast_header", fail_cast_header)
    recipe = _recipe([{"type": "wait_ready", "timeout": 30}])
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        with pytest.raises(recorder.CaptureError, match="capture startup failed"):
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={},
            )
        manifest = json.loads((run_dir / "manifest.json").read_text())
        assert manifest["status"] == "partial"
        assert "finished_utc" in manifest
        assert (run_dir / "raw/sha256sums.txt").exists()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_baseline_cli_runs_the_verified_venv_executable(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "cli", "argv": ["stubproof", "list", "examples"]},
        ]
    )
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        baseline = work / "baseline"
        venv_bin = baseline / ".venv/bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "stubproof").write_text(
            f"#!{sys.executable}\nimport os\nprint('VENV-PROOF cwd=' + os.getcwd())\n"
        )
        (venv_bin / "stubproof").chmod(0o755)
        # An ambient stubproof on PATH must not be the one that runs.
        ambient = work / "stubproof"
        ambient.write_text(f"#!{sys.executable}\nprint('AMBIENT-PROOF')\n")
        ambient.chmod(0o755)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        recorder.run_capture(
            recipe,
            recipe_path,
            run_dir,
            mode="live",
            env=env,
            variables={},
            cli_baseline={
                "dir": baseline,
                "command": ["stubproof", "list", "examples"],
                "env": {"PATH": os.environ["PATH"], "HOME": str(work / "home")},
            },
        )
        cli_output = next(e for e in _evidence(run_dir) if e["kind"] == "cli_output")
        assert "VENV-PROOF" in cli_output["excerpt"]
        assert "AMBIENT-PROOF" not in cli_output["excerpt"]
        assert f"cwd={baseline}" in cli_output["excerpt"]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_wait_evidence_timeout_fires_near_declared_limit(tmp_path):
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {
                "type": "wait_evidence",
                "probe": "native_children",
                "subject": "${parent_issue}",
                "min_count": 2,
                "timeout": 3,
            },
        ]
    )
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        hanging_gh = work / "gh"
        hanging_gh.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
        hanging_gh.chmod(0o755)
        run_dir = tmp_path / "run"
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        start = time.monotonic()
        with pytest.raises(recorder.CaptureError, match="timed out waiting for evidence"):
            recorder.run_capture(
                recipe,
                recipe_path,
                run_dir,
                mode="live",
                env=env,
                variables={"${parent_issue}": "demo/project#42"},
            )
        elapsed = time.monotonic() - start
        # The hanging gh probe is clamped to the 3s step deadline instead of
        # blocking for its full timeout plus the probe-interval sleep.
        assert 2 <= elapsed < 15
        kinds = [event["kind"] for event in _timeline(run_dir)]
        assert "timeout" in kinds
        manifest = json.loads((run_dir / "manifest.json").read_text())
        assert manifest["status"] == "partial"
    finally:
        shutil.rmtree(work, ignore_errors=True)
