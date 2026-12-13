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
from unittest.mock import MagicMock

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
    stub_json.write_text(f'#!{sys.executable}\nprint(\'{{"id": "abc123"}}\')\n')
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


def test_unexpected_failure_still_marks_partial(tmp_path, monkeypatch):
    recipe = _recipe([{"type": "wait_ready", "timeout": 30}])
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        monkeypatch.setattr(recorder.Recorder, "wait_dashboard", MagicMock(side_effect=ValueError))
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
        fake_workdash.write_text(f'#!{sys.executable}\nprint(\'{{"id": "abc123"}}\')\n')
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


@pytest.fixture
def failing_close_recorder(monkeypatch):
    fake = MagicMock()
    fake.close.side_effect = RuntimeError("teardown unverified")
    monkeypatch.setattr(recorder, "Recorder", MagicMock(return_value=fake))
    return fake


def test_journal_finalized_when_teardown_fails(tmp_path, failing_close_recorder):
    recipe = _recipe([{"type": "wait_ready", "timeout": 30}])
    run_dir = tmp_path / "run"
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_text(json.dumps(recipe))
    with pytest.raises(RuntimeError, match="teardown unverified"):
        recorder.run_capture(recipe, recipe_path, run_dir, mode="live", env={}, variables={})
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["status"] == "captured"
    assert "finished_utc" in manifest
    assert (run_dir / "raw/sha256sums.txt").exists()


def test_teardown_failure_does_not_mask_step_error(tmp_path, failing_close_recorder):
    failing_close_recorder.wait_visible.side_effect = recorder.CaptureError("NEVER-APPEARS")
    recipe = _recipe(
        [
            {"type": "wait_ready", "timeout": 30},
            {"type": "wait_screen", "contains": "NEVER-APPEARS", "timeout": 3},
        ]
    )
    run_dir = tmp_path / "run"
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_text(json.dumps(recipe))
    with pytest.raises(recorder.CaptureError, match="NEVER-APPEARS") as excinfo:
        recorder.run_capture(recipe, recipe_path, run_dir, mode="live", env={}, variables={})
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert str(excinfo.value.__cause__) == "teardown unverified"
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["status"] == "partial"
    assert "finished_utc" in manifest
    assert (run_dir / "raw/sha256sums.txt").exists()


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


def test_focus_pane_routes_recorded_client_keys(tmp_path):
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    client = None
    try:
        env = _stub_env(work)
        (work / "config.kdl").write_text(ZELLIJ_CONFIG + "mouse_mode false\n")
        client = recorder.Recorder(env, (80, 24), MagicMock())
        client.wait_visible("STUB-READY", 30)
        result = client._zellij("rename-pane", "workdash dashboard")
        assert result.returncode == 0
        with pytest.raises(recorder.CaptureError, match="no agent pane found"):
            client.focus_pane("agent", time.monotonic() + 10)
        result = client._zellij("new-pane", "--name", "unrelated shell", "--", env["SHELL"])
        assert result.returncode == 0
        layout = work / "agent.kdl"
        layout.write_text(f'layout {{ pane name="code_workdash_123" command="{env["SHELL"]}"; }}')
        result = client._zellij("new-tab", "--name", "group", "--no-focus", "--layout", str(layout))
        assert result.returncode == 0
        client.drain(1)
        for kind, key in [("dashboard", "d"), ("dashboard", "e"), ("agent", "a")]:
            client.focus_pane(kind, time.monotonic() + 10)
            client.send_keys(key)
            client.drain(0.5)
            panes = json.loads(client._zellij("list-panes", "-aj").stdout)
            target = next(
                p
                for p in panes
                if p.get("title")
                == ("code_workdash_123" if kind == "agent" else "workdash dashboard")
            )
            screen = client._zellij("dump-screen", "--pane-id", str(target["id"]))
            assert f"ECHO:{key}" in screen.stdout
        assert client.agent_pane(time.monotonic() + 10)["id"] == target["id"]
        assert (
            client._zellij("new-pane", "--name", "code_other", "--", env["SHELL"]).returncode == 0
        )
        client.focus_pane("agent", time.monotonic() + 10, pane_title="code_workdash_123")
        client.send_keys("x")
        client.drain(0.5)
        assert "ECHO:x" in client._zellij("dump-screen", "--pane-id", str(target["id"])).stdout
        with pytest.raises(recorder.CaptureError, match="no agent pane"):
            client.focus_pane("agent", time.monotonic() + 10, pane_title="code_missing")
        with pytest.raises(recorder.CaptureError, match="ambiguous agent"):
            client.focus_pane("agent", time.monotonic() + 10)
        with pytest.raises(recorder.CaptureError, match="ambiguous agent"):
            client.agent_pane(time.monotonic() + 10)
    finally:
        if client:
            client.close()
        shutil.rmtree(work, ignore_errors=True)


def test_dashboard_session_mismatch_is_rejected(monkeypatch):
    client = recorder.Recorder.__new__(recorder.Recorder)
    client.env = {"WORKDASH_HOST": "127.0.0.1:12345"}
    client.name = "recorded-session"
    client.pump = MagicMock()
    dashboard = MagicMock()
    dashboard.dashboard_session.return_value = "other-session"
    monkeypatch.setattr(recorder, "WorkdashControlClient", lambda host: dashboard)
    with pytest.raises(recorder.CaptureError, match="session"):
        client.wait_dashboard(2)
    dashboard.dashboard_session.return_value = "recorded-session"
    client.wait_dashboard(2)


def test_attributed_write_selects_owned_agent(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "info":
            return MagicMock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "session": "recorded",
                        "panes": [
                            {"kind": "unknown", "pane_id": "terminal_1", "title": "shell"},
                            {"kind": "agent", "pane_id": "terminal_2", "title": "code_demo"},
                        ],
                    }
                ),
            )
        return MagicMock(returncode=0)

    monkeypatch.setattr(recorder.subprocess, "run", run)
    client = MagicMock(name="client")
    client.name = "recorded"
    client.pump.return_value = False
    client.agent_pane.return_value = {"id": 2}
    recorder._workdash_write(
        {"message": "hello", "attribution": "operator"},
        client,
        MagicMock(),
        {},
        time.monotonic() + 10,
    )
    assert calls[-1] == ["workdash", "write", "terminal_2", "hello"]
    calls.clear()
    recorder._workdash_write(
        {"message": "targeted", "attribution": "human", "pane_title": "code_demo"},
        client,
        MagicMock(),
        {},
        time.monotonic() + 10,
    )
    client.agent_pane.assert_called_with(pytest.approx(time.monotonic() + 10, abs=1), "code_demo")
    assert calls[-1] == ["workdash", "write", "terminal_2", "targeted"]
    calls.clear()
    client.agent_pane.return_value = {"id": 99}
    with pytest.raises(recorder.CaptureError, match="no owned agent"):
        recorder._workdash_write(
            {"message": "hello", "attribution": "human", "pane_title": "code_other"},
            client,
            MagicMock(),
            {},
            time.monotonic() + 10,
        )
    assert [call[1] for call in calls] == ["info"]
    calls.clear()
    client.agent_pane.side_effect = recorder.CaptureError("ambiguous agent panes")
    with pytest.raises(recorder.CaptureError, match="ambiguous agent"):
        recorder._workdash_write(
            {"message": "hello", "attribution": "operator"},
            client,
            MagicMock(),
            {},
            time.monotonic() + 10,
        )
    assert [call[1] for call in calls] == ["info"]


def test_live_capture_rejects_other_dashboard_before_actions(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    requests = []
    unrelated = None

    class Dashboard(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            body = json.dumps({"ok": True, "result": {"session": unrelated.name}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Dashboard)
    thread = Thread(target=server.serve_forever)
    thread.start()
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        other_socket_dir = work / "other-sockets"
        other_socket_dir.mkdir()
        unrelated = recorder.Recorder(
            {**env, "ZELLIJ_SOCKET_DIR": str(other_socket_dir)}, (80, 24), MagicMock()
        )
        unrelated.wait_visible("STUB-READY", 30)
        unrelated.send_keys("u")
        unrelated.wait_visible("ECHO:u", 10)
        env["WORKDASH_HOST"] = f"127.0.0.1:{server.server_port}"
        recipe = _recipe(
            [
                {"type": "keys", "value": "X"},
                {"type": "cli", "argv": ["touch", str(tmp_path / "ran")]},
            ]
        )
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        with pytest.raises(recorder.CaptureError, match="different Zellij session"):
            recorder.run_capture(
                recipe, recipe_path, tmp_path / "run", mode="live", env=env, variables={}
            )
        assert requests == ["/api/v0/info"]
        assert not (tmp_path / "ran").exists()
        assert json.loads((tmp_path / "run/manifest.json").read_text())["status"] == "partial"
        unrelated.send_keys("v")
        unrelated.wait_visible("ECHO:v", 10)
        screen = unrelated._zellij("dump-screen").stdout
        assert "ECHO:u" in screen and "ECHO:v" in screen
        assert "ECHO:X" not in screen
    finally:
        if unrelated:
            unrelated.close()
        server.shutdown()
        thread.join()
        server.server_close()
        shutil.rmtree(work, ignore_errors=True)


def test_live_capture_starts_dashboard_in_owned_session(tmp_path):
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        shutil.copy(ROOT / "site/capture/gh", work / "gh")
        shutil.copy(ROOT / "site/capture/fixtures.json", work / "fixtures.json")
        config = Path(env["XDG_CONFIG_HOME"]) / "workdash/config.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps(
                {
                    "github_username": "demo",
                    "repositories": ["demo/project"],
                    "todo_repository": "demo/todos",
                    "workdir": str(work / "repos"),
                    "open": "xdg-open",
                    "analysis_viewer": {
                        "command": "workdash view",
                        "format": "markdown",
                        "needs_pane": True,
                    },
                    "agents": {"claude": {"analyze": "agent", "launch": "agent"}},
                    "listens": [],
                }
            )
        )
        env["PATH"] = f"{work}:{Path(sys.executable).parent}:{os.environ['PATH']}"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            env["WORKDASH_HOST"] = f"127.0.0.1:{sock.getsockname()[1]}"
        recipe = _recipe([{"type": "wait_ready", "timeout": 30}])
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        recorder.run_capture(
            recipe, recipe_path, tmp_path / "run", mode="live", env=env, variables={}
        )
        assert json.loads((tmp_path / "run/manifest.json").read_text())["status"] == "captured"
        assert any(event["kind"] == "step_finished" for event in _timeline(tmp_path / "run"))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_capture_routes_keys_and_attributed_write_to_workdash_agent(tmp_path):
    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        (work / "config.kdl").write_text(ZELLIJ_CONFIG + "mouse_mode false\n")
        shutil.copy(ROOT / "site/capture/gh", work / "gh")
        shutil.copy(ROOT / "site/capture/fixtures.json", work / "fixtures.json")
        config = Path(env["XDG_CONFIG_HOME"]) / "workdash/config.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps(
                {
                    "github_username": "demo",
                    "repositories": ["demo/project"],
                    "todo_repository": "demo/todos",
                    "workdir": str(work / "repos"),
                    "open": "xdg-open",
                    "analysis_viewer": {
                        "command": "workdash view",
                        "format": "markdown",
                        "needs_pane": True,
                    },
                    "agents": {"claude": {"analyze": "agent", "launch": "agent"}},
                    "listens": [],
                }
            )
        )
        env["PATH"] = f"{work}:{Path(sys.executable).parent}:{os.environ['PATH']}"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            env["WORKDASH_HOST"] = f"127.0.0.1:{sock.getsockname()[1]}"
        listener = work / "listener.py"
        listener.write_text(
            "import os, sys, tty\n"
            "tty.setraw(0)\n"
            "open(sys.argv[1], 'wb').close()\n"
            "while True:\n"
            "    data = os.read(0, 1)\n"
            "    if not data: break\n"
            "    with open(sys.argv[1], 'ab') as f: f.write(data)\n"
        )
        setup = work / "setup.py"
        setup.write_text(
            "import json, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "from workdash.launcher import Zellij\n"
            "work = Path(sys.argv[1])\n"
            "info = json.loads(subprocess.check_output(['workdash', 'info', '--json']))\n"
            "session = info['session']\n"
            "subprocess.run(['zellij', '--session', session, 'action', 'new-pane', "
            "'--name', 'unrelated', '--', sys.executable, str(work / 'listener.py'), "
            "str(work / 'unrelated')], check=True)\n"
            "Zellij().launch_pane(str(work), [sys.executable, str(work / 'listener.py'), "
            "str(work / 'agent')], context='test', work_action='code', zellij_session=session, group='project')\n"
            "deadline = time.monotonic() + 10\n"
            "while not all((work / p).exists() for p in ('agent', 'unrelated')):\n"
            "    assert time.monotonic() < deadline\n"
            "    time.sleep(0.05)\n"
        )
        verify = work / "verify.py"
        verify.write_text(
            "import sys, time\nfrom pathlib import Path\n"
            "work = Path(sys.argv[1])\n"
            "deadline = time.monotonic() + 10\n"
            "while b'Xhello' not in (work / 'agent').read_bytes():\n"
            "    assert time.monotonic() < deadline, (work / 'agent').read_bytes()\n"
            "    time.sleep(0.05)\n"
            "assert (work / 'unrelated').read_bytes() == b''\n"
        )
        recipe = _recipe(
            [
                {"type": "wait_ready", "timeout": 30},
                {"type": "cli", "argv": [sys.executable, str(setup), str(work)]},
                {"type": "focus_pane", "pane": "agent"},
                {"type": "keys", "value": "X"},
                {
                    "type": "workdash_write",
                    "pane": "agent",
                    "message": "hello",
                    "attribution": "scripted operator",
                },
                {"type": "cli", "argv": [sys.executable, str(verify), str(work)]},
            ]
        )
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        run_dir = tmp_path / "run"
        recorder.run_capture(recipe, recipe_path, run_dir, mode="live", env=env, variables={})
        writes = [e for e in _evidence(run_dir) if e["kind"] == "attributed_write"]
        assert len(writes) == 1 and writes[0]["attribution"] == "scripted operator"
        assert writes[0]["returncode"] == 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_autodispatch_capture_focuses_and_writes_to_grouped_agent(tmp_path):
    import subprocess

    work = Path(tempfile.mkdtemp(prefix="wdv-"))
    try:
        env = _stub_env(work)
        (work / "config.kdl").write_text(ZELLIJ_CONFIG + "mouse_mode false\n")
        shutil.copy(ROOT / "site/capture/gh", work / "gh")
        shutil.copy(ROOT / "site/capture/fixtures.json", work / "fixtures.json")
        env.update(
            PATH=f"{work}:{Path(sys.executable).parent}:{os.environ['PATH']}",
            SHELL="/bin/sh",
            GIT_CONFIG_GLOBAL=str(work / "gitconfig"),
            GIT_AUTHOR_NAME="Demo",
            GIT_AUTHOR_EMAIL="demo@example.com",
            GIT_COMMITTER_NAME="Demo",
            GIT_COMMITTER_EMAIL="demo@example.com",
        )
        repo = work / "origin.git"
        checkout = work / "repos/demo_project"
        checkout.parent.mkdir()

        def git(*args):
            subprocess.run(["git", *map(str, args)], env=env, check=True, capture_output=True)

        git("init", "--bare", "--initial-branch=main", repo)
        git("clone", repo, checkout)
        (checkout / "README.md").write_text("Demo\n")
        git("-C", checkout, "add", "README.md")
        git("-C", checkout, "commit", "-m", "Initial")
        git("-C", checkout, "push", "-u", "origin", "main")
        git("-C", checkout, "push", "origin", "main:issue-42")
        git("-C", checkout, "remote", "set-url", "origin", "https://github.com/demo/project.git")
        git("config", "--global", f"url.{repo}.insteadOf", "https://github.com/demo/project.git")
        agent = work / "agent"
        agent.write_text(
            f"#!{sys.executable}\n"
            "import os, tty\n"
            "tty.setraw(0)\n"
            f"path = {str(work / 'received')!r}\n"
            "open(path, 'wb').close()\n"
            "while True:\n"
            "    data = os.read(0, 1)\n"
            "    if not data: break\n"
            "    with open(path, 'ab') as f: f.write(data)\n"
        )
        agent.chmod(0o755)
        config = Path(env["XDG_CONFIG_HOME"]) / "workdash/config.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps(
                {
                    "github_username": "demo",
                    "repositories": ["demo/project"],
                    "todo_repository": "demo/todos",
                    "workdir": str(work / "repos"),
                    "open": "xdg-open",
                    "analysis_viewer": {
                        "command": "workdash view",
                        "format": "markdown",
                        "needs_pane": True,
                    },
                    "agents": {"claude": {"analyze": "agent", "launch": "agent"}},
                    "listens": [],
                }
            )
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            env["WORKDASH_HOST"] = f"127.0.0.1:{sock.getsockname()[1]}"
        verify = work / "verify.py"
        verify.write_text(
            "import sys, time\nfrom pathlib import Path\n"
            "path = Path(sys.argv[1])\n"
            "deadline = time.monotonic() + 20\n"
            "while not path.exists() or b'Xhello' not in path.read_bytes():\n"
            "    assert time.monotonic() < deadline\n"
            "    time.sleep(0.05)\n"
        )
        wait = work / "wait.py"
        wait.write_text(
            "import json, subprocess, sys, time\nfrom pathlib import Path\n"
            "deadline = time.monotonic() + 30\n"
            "while not Path(sys.argv[1]).exists():\n"
            "    assert time.monotonic() < deadline\n"
            "    time.sleep(0.05)\n"
            "info = json.loads(subprocess.check_output(['workdash', 'info', '--json', '--all']))\n"
            "assert any(p['kind'] == 'agent' and p['tab_name'] == 'project' for p in info['panes'])\n"
        )
        recipe = _recipe(
            [
                {"type": "wait_ready", "timeout": 30},
                {
                    "type": "cli",
                    "argv": [
                        "workdash",
                        "autodispatch",
                        "demo/project#42",
                        "--group",
                        "project",
                        "--agent",
                        "claude",
                        "--json",
                    ],
                    "bind": "session",
                },
                {
                    "type": "wait_evidence",
                    "probe": "autodispatch_session",
                    "subject": "${session.id}",
                    "timeout": 10,
                },
                {"type": "cli", "argv": [sys.executable, str(wait), str(work / "received")]},
                {"type": "focus_pane", "pane": "agent"},
                {"type": "keys", "value": "X"},
                {
                    "type": "workdash_write",
                    "pane": "agent",
                    "message": "hello",
                    "attribution": "scripted operator",
                },
                {"type": "cli", "argv": [sys.executable, str(verify), str(work / "received")]},
            ]
        )
        recipe_path = tmp_path / "recipe.json"
        recipe_path.write_text(json.dumps(recipe))
        run_dir = tmp_path / "run"
        recorder.run_capture(recipe, recipe_path, run_dir, mode="live", env=env, variables={})
        evidence = _evidence(run_dir)
        launch = next(
            e for e in evidence if e["kind"] == "cli_output" and e["argv"][1] == "autodispatch"
        )
        probe = next(e for e in evidence if e["kind"] == "probe")
        assert probe["subject"] == probe["session"]["id"] == json.loads(launch["excerpt"])["id"]
        writes = [e for e in evidence if e["kind"] == "attributed_write"]
        assert len(writes) == 1 and writes[0]["returncode"] == 0
    finally:
        shutil.rmtree(work, ignore_errors=True)
