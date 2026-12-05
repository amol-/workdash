import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "video/generate.py"


def test_offline_edit_persists_measured_mapping_and_detects_tampering(tmp_path):
    run = tmp_path / "run"
    raw = run / "raw"
    raw.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps(
            {"version": 1, "status": "captured", "mode": "rehearsal", "label": "TEST/REHEARSAL"}
        )
    )
    (raw / "session-01.cast").write_text(
        "\n".join(map(json.dumps, [{"version": 2}, [1, "m", "start"], [11, "m", "end"]])) + "\n"
    )
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 11, "kind": "capture_end"}) + "\n")
    (raw / "evidence.jsonl").write_text(
        json.dumps({"t": 1, "kind": "probe", "probe": "native_children", "count": 1}) + "\n"
    )
    files = [
        raw / "session-01.cast",
        raw / "timeline.jsonl",
        raw / "evidence.jsonl",
        run / "manifest.json",
    ]
    sums = "".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {'../manifest.json' if p.parent == run else p.name}\n"
        for p in files
    )
    (raw / "sha256sums.txt").write_text(sums)
    edl = {
        "version": 1,
        "reviewed": True,
        "beats": [
            {
                "id": "one",
                "source": "session-01",
                "in": {"marker": "start", "offset": 0},
                "out": {"marker": "end", "offset": 0},
                "speed": 2,
                "hold": 1,
                "narration": {"observation": 1},
                "evidence": [1],
                "preview": False,
            }
        ],
    }
    path = tmp_path / "edl.json"
    path.write_text(json.dumps(edl))
    command = [sys.executable, str(SCRIPT), "edit", str(path), "--run-dir", str(run)]
    edl["beats"][0]["narration"] = "There are no native children."
    path.write_text(json.dumps(edl))
    rejected = subprocess.run(command, capture_output=True, text=True)
    assert rejected.returncode != 0
    edl["beats"][0]["narration"] = {"observation": 1, "text": "The probe found one child."}
    for invalid_id in ("one\n\nInjected prose", "one\n", "two words", "#heading", "One", "1one"):
        edl["beats"][0]["id"] = invalid_id
        path.write_text(json.dumps(edl))
        rejected = subprocess.run(command, capture_output=True, text=True)
        assert rejected.returncode != 0
        assert "invalid beat" in rejected.stdout
        assert not (run / "edit").exists()
    edl["beats"][0]["id"] = "beat_1"
    path.write_text(json.dumps(edl))
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "references and director review do not validate claim truth" in result.stdout
    timeline = json.loads((run / "edit/timeline.json").read_text())
    beat = timeline["beats"][0]
    assert (beat["source_start"], beat["source_end"], beat["output_end"]) == (1, 11, 6)
    assert beat["elapsed_label"] == "10 seconds elapsed • edited"
    assert timeline["mode"] == "rehearsal"
    narration = (run / "edit/narration.md").read_text()
    assert narration == "## beat_1\n\nThe probe found one child.\n"
    assert beat["narration"] == "The probe found one child."
    assert (raw / "sha256sums.txt").read_text() == sums
    tampered_run = tmp_path / "tampered-run"
    shutil.copytree(run, tampered_run, ignore=shutil.ignore_patterns("edit"))
    (tampered_run / "raw/evidence.jsonl").write_text("{}\n")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(path), "--run-dir", str(tampered_run)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "capture checksum mismatch" in result.stdout


def test_edit_rejects_missing_observation_and_unreviewed_content(tmp_path):
    run = tmp_path / "run"
    raw = run / "raw"
    raw.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live"})
    )
    (raw / "session-01.cast").write_text(
        "\n".join(map(json.dumps, [{"version": 2}, [1, "m", "a"], [3, "m", "b"], [5, "m", "c"]]))
        + "\n"
    )
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 4, "kind": "interruption"}) + "\n")
    (raw / "evidence.jsonl").write_text(json.dumps({"t": 1, "kind": "marker"}) + "\n")
    files = [
        raw / "session-01.cast",
        raw / "timeline.jsonl",
        raw / "evidence.jsonl",
        run / "manifest.json",
    ]
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {'../manifest.json' if p.parent == run else p.name}\n"
            for p in files
        )
    )
    beat = {
        "id": "one",
        "source": "session-01",
        "in": {"marker": "a", "offset": 0},
        "out": {"marker": "b", "offset": 0},
        "speed": 1,
        "hold": 0,
        "narration": "",
        "evidence": [],
        "preview": False,
    }
    edl = {"version": 1, "reviewed": True, "beats": [beat]}
    path = tmp_path / "edl.json"

    def run_edit():
        path.write_text(json.dumps(edl))
        return subprocess.run(
            [sys.executable, str(SCRIPT), "edit", str(path), "--run-dir", str(run)],
            capture_output=True,
            text=True,
        )

    result = run_edit()
    assert result.returncode != 0
    assert "recorded failure or partial capture" in result.stdout
    assert not (run / "edit").exists()
    beat["out"]["marker"] = "c"
    assert "recorded failure" in run_edit().stdout
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 5, "kind": "capture_end"}) + "\n")
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {'../manifest.json' if p.parent == run else p.name}\n"
            for p in files
        )
    )
    edl["reviewed"] = False
    assert run_edit().returncode != 0
    edl["reviewed"] = True

    beat["in"]["marker"] = "missing"
    result = run_edit()
    assert result.returncode != 0
    assert "invalid marker range" in result.stdout
    beat["in"]["marker"] = "a"

    beat["evidence"] = [2]
    result = run_edit()
    assert result.returncode != 0
    assert "invalid evidence references" in result.stdout
    beat["evidence"] = []

    beat["in"]["marker"] = "b"
    preview = {
        **beat,
        "id": "preview",
        "in": {"marker": "a", "offset": 0},
        "out": {"marker": "b", "offset": 0},
    }
    edl["beats"].append(preview)
    result = run_edit()
    assert result.returncode != 0
    assert "invalid or unmarked reordered range" in result.stdout

    preview["preview"] = True
    result = run_edit()
    assert result.returncode != 0
    assert "invalid or unmarked reordered range" in result.stdout

    beat["preview"] = True
    preview["preview"] = False
    edl["beats"].append(
        {
            **preview,
            "id": "overlap",
            "preview": True,
            "in": {"marker": "b", "offset": 0},
            "out": {"marker": "c", "offset": 0},
        }
    )
    result = run_edit()
    assert result.returncode == 0, result.stdout + result.stderr
    timeline = json.loads((run / "edit/timeline.json").read_text())
    assert [(b["source_start"], b["source_end"], b["preview"]) for b in timeline["beats"]] == [
        (3, 5, True),
        (1, 3, False),
        (3, 5, True),
    ]
    assert timeline["cuts"] == [{"source_start": 0, "source_end": 1}]


@pytest.fixture
def visual_edit(tmp_path):
    run = tmp_path / "run"
    raw = run / "raw"
    raw.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live"})
    )
    (raw / "session-01.cast").write_text(
        "\n".join(
            map(
                json.dumps,
                [{"version": 2, "width": 80, "height": 24}, [0, "m", "a"], [10, "m", "b"]],
            )
        )
        + "\n"
    )
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 10, "kind": "capture_end"}) + "\n")
    (raw / "evidence.jsonl").write_text(
        "\n".join(
            map(
                json.dumps,
                [
                    {"t": 0, "kind": "marker"},
                    {"t": 1, "kind": "checkpoint"},
                    {"t": 2, "kind": "probe", "count": 1},
                ],
            )
        )
        + "\n"
    )
    files = [
        raw / "session-01.cast",
        raw / "timeline.jsonl",
        raw / "evidence.jsonl",
        run / "manifest.json",
    ]
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {'../manifest.json' if p.parent == run else p.name}\n"
            for p in files
        )
    )
    beat = {
        "id": "one",
        "source": "session-01",
        "in": {"marker": "a", "offset": 0},
        "out": {"marker": "b", "offset": 0},
        "speed": 1,
        "hold": 0,
        "narration": {"observation": 3, "text": "A child was found."},
        "evidence": [3],
        "preview": False,
        "crop": {"x": 0, "y": 0, "width": 1, "height": 1},
        "overlays": [
            {
                "type": "lower-third",
                "observation": 3,
                "text": "One child found",
                "start": 0,
                "end": 3,
                "x": 0.1,
                "y": 0.1,
                "width": 0.8,
                "height": 0.2,
            }
        ],
    }
    path = tmp_path / "edl.json"

    def run_edit(reviewed=True, beats=None):
        path.write_text(json.dumps({"version": 1, "reviewed": reviewed, "beats": beats or [beat]}))
        return subprocess.run(
            [sys.executable, str(SCRIPT), "edit", str(path), "--run-dir", str(run)],
            capture_output=True,
            text=True,
        )

    return beat, run_edit, run, path


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("speed", 0.5, "invalid pacing"),
        ("hold", -1, "invalid pacing"),
        ("in", {"marker": "a", "offset": -1}, "invalid or unmarked reordered range"),
        ("out", {"marker": "b", "offset": 1}, "invalid or unmarked reordered range"),
    ],
)
def test_edit_rejects_invalid_pacing_and_marker_offsets(visual_edit, field, value, error):
    beat, run_edit, run, _ = visual_edit
    beat[field] = value
    result = run_edit()
    assert result.returncode != 0
    assert error in result.stdout
    assert not (run / "edit").exists()


def test_edit_maps_sequential_beats_and_source_gap(visual_edit):
    beat, run_edit, run, _ = visual_edit
    first = {
        **beat,
        "out": {"marker": "a", "offset": 4},
        "speed": 2,
        "hold": 1,
        "overlays": [],
    }
    second = {
        **beat,
        "id": "two",
        "in": {"marker": "a", "offset": 6},
        "speed": 4,
        "hold": 2,
        "overlays": [],
    }
    result = run_edit(beats=[first, second])
    assert result.returncode == 0, result.stdout + result.stderr
    timeline = json.loads((run / "edit/timeline.json").read_text())
    assert [
        (b["source_start"], b["source_end"], b["output_start"], b["motion_end"], b["output_end"])
        for b in timeline["beats"]
    ] == [(0, 4, 0, 2, 3), (6, 10, 3, 4, 6)]
    assert timeline["cuts"] == [{"source_start": 4, "source_end": 6}]


def test_edit_resolves_nonzero_marker_offsets(visual_edit):
    beat, run_edit, run, _ = visual_edit
    beat["in"]["offset"] = 2
    beat["out"]["offset"] = -1
    result = run_edit()
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads((run / "edit/timeline.json").read_text())["beats"][0]
    assert (plan["source_start"], plan["source_end"], plan["output_end"]) == (2, 9, 7)


def test_section_transition_fade_is_explicit_and_bounded(visual_edit):
    beat, run_edit, run, path = visual_edit
    first = {**beat, "out": {"marker": "a", "offset": 5}, "overlays": []}
    second = {**beat, "id": "two", "in": {"marker": "a", "offset": 5}, "speed": 10, "overlays": []}
    for invalid in (
        None,
        {},
        {"fade": 0},
        {"fade": -0.1},
        {"fade": True},
        {"fade": 1.1},
        {"fade": 0.6},
        {"fade": 0.2, "extra": 1},
    ):
        second["section_transition"] = invalid
        assert run_edit(beats=[first, second]).returncode != 0
        assert not (run / "edit").exists()
    first["section_transition"] = {"fade": 0.2}
    second["section_transition"] = {"fade": 0.5}
    assert run_edit(beats=[first, second]).returncode != 0
    del first["section_transition"]
    result = run_edit(beats=[first, second])
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads((run / "edit/timeline.json").read_text())["beats"]
    assert plan[0]["section_transition"] is None
    assert plan[1]["section_transition"] == {"fade": 0.5}
    assert (run / "edit/edl.json").read_bytes() == path.read_bytes()
    original = {
        p.relative_to(run / "edit"): p.read_bytes()
        for p in (run / "edit").rglob("*")
        if p.is_file()
    }
    assert run_edit(beats=[first, second]).returncode != 0
    assert {
        p.relative_to(run / "edit"): p.read_bytes()
        for p in (run / "edit").rglob("*")
        if p.is_file()
    } == original


@pytest.mark.parametrize("problem", ["missing", "duplicate", "unexpected"])
def test_edit_rejects_invalid_checksum_list(visual_edit, problem):
    _, run_edit, run, _ = visual_edit
    sums = run / "raw/sha256sums.txt"
    lines = sums.read_text().splitlines()
    if problem == "missing":
        lines.pop()
    elif problem == "duplicate":
        lines.append(lines[0])
    else:
        lines.append(f"{'0' * 64}  unexpected.txt")
    sums.write_text("\n".join(lines) + "\n")

    result = run_edit()
    assert result.returncode != 0
    assert "checksum list" in result.stdout
    assert not (run / "edit").exists()


def test_edit_requires_observation_for_factual_narration(visual_edit):
    beat, run_edit, _, _ = visual_edit
    beat["evidence"] = [1, 2]
    assert "observation" in run_edit().stdout
    beat["evidence"] = [3]
    for narration in (
        {"commentary": "What an interesting result."},
        {"observation": 2, "text": "A child was found."},
        {"observation": 3, "text": "  "},
    ):
        beat["narration"] = narration
        assert run_edit().returncode != 0


def test_edit_validates_overlay_evidence_and_text(visual_edit):
    beat, run_edit, _, _ = visual_edit
    beat["narration"] = ""
    for evidence in ([1, 2], []):
        beat["evidence"] = evidence
        assert "invalid overlay" in run_edit().stdout
    beat["evidence"] = [3]
    overlay = beat["overlays"][0]
    for text in ("", "  ", 42, None):
        overlay["text"] = text
        assert "invalid overlay" in run_edit().stdout
    overlay["text"] = "One child found"
    overlay["extra"] = True
    assert "invalid overlay" in run_edit().stdout
    del overlay["extra"]
    overlay["observation"] = 2
    assert "invalid overlay" in run_edit().stdout
    overlay["observation"] = 3
    overlay["end"] = 11
    assert run_edit().returncode != 0


def test_edit_validates_crop_highlights_and_pan_zoom(visual_edit):
    beat, run_edit, _, _ = visual_edit
    beat["narration"] = ""
    beat["crop"]["width"] = 2
    assert run_edit().returncode != 0
    beat["crop"]["width"] = 1
    beat["highlights"] = [{"start": 1, "end": 3, "column": 78, "row": 23, "width": 2, "height": 1}]
    beat["pan_zoom"] = {
        "start": 0,
        "end": 5,
        "from": {"x": 0, "y": 0, "width": 1, "height": 1},
        "to": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8},
    }
    for key, invalid in (
        ("column", True),
        ("row", -1),
        ("height", 2),
        ("start", -1),
        ("end", 11),
        ("extra", 1),
        ("width", 3),
    ):
        highlight = beat["highlights"][0]
        previous = highlight.get(key)
        highlight[key] = invalid
        assert run_edit().returncode != 0
        if key == "extra":
            del highlight[key]
        else:
            highlight[key] = previous
    valid_pan_zoom = beat["pan_zoom"]
    for invalid in (None, {}, {**valid_pan_zoom, "end": 11}, {**valid_pan_zoom, "extra": 1}):
        beat["pan_zoom"] = invalid
        assert run_edit().returncode != 0
    beat["pan_zoom"] = valid_pan_zoom
    beat["pan_zoom"]["to"]["width"] = 1
    assert run_edit().returncode != 0


def test_edit_persists_factual_visual_plan(visual_edit):
    beat, run_edit, run, _ = visual_edit
    beat["narration"] = {"observation": 3, "text": "A child was found."}
    beat["overlays"] = [
        {**beat["overlays"][0], "type": kind, "text": text}
        for kind, text in (
            ("title", "Native children"),
            ("key", "n"),
            ("lower-third", "One child found"),
            ("callout", "Child count: 1"),
        )
    ]
    beat["highlights"] = [{"start": 1, "end": 3, "column": 78, "row": 23, "width": 2, "height": 1}]
    beat["pan_zoom"] = {
        "start": 0,
        "end": 5,
        "from": {"x": 0, "y": 0, "width": 1, "height": 1},
        "to": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8},
    }
    result = run_edit()
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads((run / "edit/timeline.json").read_text())["beats"][0]
    assert plan["highlights"] == beat["highlights"]
    assert plan["pan_zoom"] == beat["pan_zoom"]
    assert "A child was found." in (run / "edit/narration.md").read_text()
    assert plan["crop"] == beat["crop"]
    assert [(o["type"], o["text"], o["observation"]) for o in plan["overlays"]] == [
        ("title", "Native children", 3),
        ("key", "n", 3),
        ("lower-third", "One child found", 3),
        ("callout", "Child count: 1", 3),
    ]


def test_edit_persists_reviewed_nonfactual_content(visual_edit):
    beat, run_edit, run, path = visual_edit
    beat["evidence"] = []
    beat["narration"] = {"nonfactual": True, "text": "Let's take a look."}
    beat["overlays"] = [
        {k: v for k, v in beat["overlays"][0].items() if k != "observation"}
        | {"nonfactual": True, "type": kind, "text": text}
        for kind, text in (("title", "Native children"), ("key", "n"))
    ]
    assert "invalid edit declaration" in run_edit(reviewed=False).stdout
    result = run_edit()
    assert result.returncode == 0, result.stdout + result.stderr
    timeline = json.loads((run / "edit/timeline.json").read_text())
    assert timeline["edl_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert timeline["beats"][0]["narration"] == "Let's take a look."
    assert [o["text"] for o in timeline["beats"][0]["overlays"]] == ["Native children", "n"]


def test_edit_rejects_invalid_nonfactual_declarations(visual_edit):
    beat, run_edit, _, _ = visual_edit
    beat["evidence"] = []
    beat["narration"] = {"nonfactual": True, "text": "Let's take a look."}
    overlay = beat["overlays"][0]
    del overlay["observation"]
    overlay["nonfactual"] = True
    for invalid in (False, 1, None):
        beat["narration"]["nonfactual"] = invalid
        assert run_edit().returncode != 0
    beat["narration"]["nonfactual"] = True
    beat["narration"]["observation"] = 3
    assert run_edit().returncode != 0
    del beat["narration"]["observation"]
    for invalid in (False, 1, None):
        overlay["nonfactual"] = invalid
        assert run_edit().returncode != 0
    overlay["nonfactual"] = True
    del overlay["text"]
    assert run_edit().returncode != 0


@pytest.mark.parametrize("failure", ["partial", "timeout", "cli_output", "attributed_write"])
def test_edit_rejects_failed_capture_with_valid_checksums(visual_edit, failure):
    _, run_edit, run, _ = visual_edit
    raw = run / "raw"
    if failure == "partial":
        manifest = json.loads((run / "manifest.json").read_text())
        manifest["status"] = "partial"
        (run / "manifest.json").write_text(json.dumps(manifest))
    elif failure == "timeout":
        with (raw / "timeline.jsonl").open("a") as f:
            f.write(json.dumps({"t": 5, "kind": "timeout"}) + "\n")
    else:
        with (raw / "evidence.jsonl").open("a") as f:
            f.write(json.dumps({"t": 5, "kind": failure, "returncode": 1}) + "\n")
    files = [
        raw / "session-01.cast",
        raw / "timeline.jsonl",
        raw / "evidence.jsonl",
        run / "manifest.json",
    ]
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {'../manifest.json' if p.parent == run else p.name}\n"
            for p in files
        )
    )
    result = run_edit()
    assert result.returncode != 0
    assert "recorded failure or partial capture" in result.stdout
    assert not (run / "edit").exists()


def test_edit_rejects_duplicate_marker_ids(visual_edit):
    _, run_edit, run, _ = visual_edit
    raw = run / "raw"
    cast = raw / "session-01.cast"
    with cast.open("a") as f:
        f.write(json.dumps([11, "m", "a"]) + "\n")
    sums = raw / "sha256sums.txt"
    lines = sums.read_text().splitlines()
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(cast.read_bytes()).hexdigest()}  session-01.cast"
            if line.endswith("  session-01.cast")
            else line
            for line in lines
        )
        + "\n"
    )
    result = run_edit()
    assert result.returncode != 0
    assert "ambiguous marker" in result.stdout
    assert not (run / "edit").exists()
