import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PIL")
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

SCRIPT = Path(__file__).resolve().parents[1] / "video/generate.py"
AGG = Path.home() / ".cache/workdash-site-capture/agg-1.5.0"


@pytest.fixture
def render_capture(tmp_path):
    if not AGG.exists() or not shutil.which("ffmpeg"):
        pytest.skip("rendering tools unavailable")
    run = tmp_path / "run"
    raw = run / "raw"
    raw.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps(
            {"version": 1, "status": "captured", "mode": "rehearsal", "label": "TEST/REHEARSAL"}
        )
    )
    events = [
        {"version": 2, "width": 40, "height": 8},
        [0, "o", "PREFIX"],
        [0.2, "m", "a"],
        [0.5, "o", " SECOND"],
        [1.2, "m", "b"],
        [1.24, "o", " THIRD"],
        [2.2, "m", "c"],
    ]
    (raw / "session-01.cast").write_text("\n".join(map(json.dumps, events)) + "\n")
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 2.2, "kind": "capture_end"}) + "\n")
    (raw / "evidence.jsonl").write_text("")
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
        "in": {"marker": "b", "offset": 0},
        "out": {"marker": "c", "offset": 0},
        "speed": 2,
        "hold": 0.5,
        "narration": "",
        "evidence": [],
        "preview": True,
    }
    edl = tmp_path / "edl.json"
    second = {
        **beat,
        "id": "two",
        "in": {"marker": "a", "offset": 0.2},
        "out": {"marker": "b", "offset": 0},
        "speed": 2,
        "hold": 0,
        "preview": False,
    }
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
    return run, raw, events, beat, second, edl


def test_render_replays_prefix_and_is_repeatable(tmp_path, render_capture):
    run, raw, events, beat, second, edl = render_capture
    env = os.environ.copy()
    edit = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert edit.returncode == 0, edit.stdout + edit.stderr
    outputs = [tmp_path / "one.mp4", tmp_path / "two.mp4"]
    for output in outputs:
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "render",
                "--run-dir",
                str(run),
                "--output",
                str(output),
                "--agg",
                str(AGG),
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def decode(path):
        return subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", str(path), "-f", "framemd5", "-"], env=env
        )

    assert decode(outputs[0]) == decode(outputs[1])
    frames = [line for line in decode(outputs[0]).splitlines() if not line.startswith(b"#")]
    assert len(frames) == 14
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(outputs[0]), str(tmp_path / "frame-%02d.png")],
        check=True,
        env=env,
    )
    first = Image.open(tmp_path / "frame-01.png").convert("RGB")
    final = Image.open(tmp_path / "frame-10.png").convert("RGB")
    labels = Image.new("RGB", (first.width, 60), "black")
    draw = ImageDraw.Draw(labels)
    font = ImageFont.load_default(size=18)
    draw.text((4, 2), "TEST/REHEARSAL  PREVIEW", font=font, fill="white")
    draw.text((4, 30), "1 seconds elapsed • edited", font=font, fill="white")
    assert (
        sum(ImageStat.Stat(ImageChops.difference(first.crop((0, 0, first.width, 60)), labels)).mean)
        / 3
        < 5
    )
    preview_box = draw.textbbox(
        (4 + draw.textlength("TEST/REHEARSAL  ", font=font), 2), "PREVIEW", font=font
    )
    assert (
        sum(
            ImageStat.Stat(
                ImageChops.difference(first.crop(preview_box), labels.crop(preview_box))
            ).mean
        )
        / 3
        < 5
    )
    metadata = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format_tags=comment",
                "-of",
                "json",
                str(outputs[0]),
            ],
            env=env,
        )
    )
    assert metadata["format"]["tags"]["comment"] == (
        "Rehearsal; capture checksum list SHA256 "
        + hashlib.sha256((raw / "sha256sums.txt").read_bytes()).hexdigest()
        + "; EDL SHA256 "
        + hashlib.sha256(edl.read_bytes()).hexdigest()
    )
    assert ImageChops.difference(
        first.crop((0, 60, first.width, first.height)),
        final.crop((0, 60, final.width, final.height)),
    ).getbbox()
    cut = Image.open(tmp_path / "frame-11.png").convert("RGB")
    assert ImageChops.difference(final, cut).getbbox()
    cut_labels = Image.new("RGB", (cut.width, 60), "black")
    draw = ImageDraw.Draw(cut_labels)
    draw.text((4, 2), "TEST/REHEARSAL", font=font, fill="white")
    draw.text((4, 30), "0.8 seconds elapsed • edited", font=font, fill="white")
    assert (
        sum(ImageStat.Stat(ImageChops.difference(cut.crop((0, 0, cut.width, 60)), cut_labels)).mean)
        / 3
        < 5
    )
    reference = tmp_path / "prefix.cast"
    reference.write_text("\n".join(map(json.dumps, [events[0], [0, "o", "PREFIX SECOND"]])) + "\n")
    subprocess.run(
        [str(AGG), str(reference), str(tmp_path / "prefix.gif")], check=True, capture_output=True
    )
    expected = Image.open(tmp_path / "prefix.gif").convert("RGB")
    actual = first.crop((0, 60, expected.width, 60 + expected.height))
    future = tmp_path / "future.cast"
    future.write_text(
        "\n".join(map(json.dumps, [events[0], [0, "o", "PREFIX SECOND THIRD"]])) + "\n"
    )
    subprocess.run(
        [str(AGG), str(future), str(tmp_path / "future.gif")], check=True, capture_output=True
    )
    future_image = Image.open(tmp_path / "future.gif").convert("RGB")
    boundary = tmp_path / "boundary.cast"
    boundary.write_text("\n".join(map(json.dumps, [events[0], [0, "o", "PREFIX"]])) + "\n")
    subprocess.run(
        [str(AGG), str(boundary), str(tmp_path / "boundary.gif")], check=True, capture_output=True
    )
    boundary_image = Image.open(tmp_path / "boundary.gif").convert("RGB")
    cut_terminal = cut.crop((0, 60, boundary_image.width, 60 + boundary_image.height))
    boundary_error = sum(ImageStat.Stat(ImageChops.difference(cut_terminal, boundary_image)).mean)
    assert boundary_error < 15
    assert boundary_error < sum(ImageStat.Stat(ImageChops.difference(cut_terminal, expected)).mean)
    error = sum(ImageStat.Stat(ImageChops.difference(actual, expected)).mean)
    future_error = sum(ImageStat.Stat(ImageChops.difference(actual, future_image)).mean)
    assert error < future_error
    next_frame = Image.open(tmp_path / "frame-02.png").convert("RGB")
    next_terminal = next_frame.crop((0, 60, expected.width, 60 + expected.height))
    assert sum(ImageStat.Stat(ImageChops.difference(next_terminal, future_image)).mean) < sum(
        ImageStat.Stat(ImageChops.difference(next_terminal, expected)).mean
    )
    assert (
        sum(
            ImageStat.Stat(
                ImageChops.difference(Image.open(tmp_path / "frame-08.png").convert("RGB"), final)
            ).mean
        )
        / 3
        < 0.1
    )


@pytest.mark.parametrize(
    "case",
    [
        "raw tamper",
        "plan tamper",
        "unsampled",
        "crop",
        "overlay",
        "highlight",
        "pan_zoom",
        "fade",
        "resize",
    ],
)
def test_render_rejects_unrenderable_edits(tmp_path, render_capture, case):
    run, raw, events, beat, second, edl = render_capture
    beats = [beat, second]
    if case == "unsampled":
        beats = [{**beat, "hold": 0.55}, {**beat, "id": "short", "hold": 0, "speed": 100}, second]
    elif case == "crop":
        beat["crop"] = {"x": 0, "y": 0, "width": 1, "height": 1}
    elif case == "overlay":
        beat["overlays"] = [
            {
                "type": "title",
                "text": "Title",
                "nonfactual": True,
                "start": 0,
                "end": 0.5,
                "x": 0.1,
                "y": 0.1,
                "width": 0.8,
                "height": 0.2,
            }
        ]
    elif case == "highlight":
        beat["highlights"] = [
            {"start": 0, "end": 0.5, "column": 0, "row": 0, "width": 2, "height": 1}
        ]
    elif case == "pan_zoom":
        rect = {"x": 0, "y": 0, "width": 1, "height": 1}
        beat["pan_zoom"] = {"start": 0, "end": 0.5, "from": rect, "to": rect}
    elif case == "fade":
        second["section_transition"] = {"fade": 0.2}
    elif case == "resize":
        events.insert(2, [0.1, "r", "80x24"])
        cast = raw / "session-01.cast"
        cast.write_text("\n".join(map(json.dumps, events)) + "\n")
        sums = raw / "sha256sums.txt"
        lines = sums.read_text().splitlines()
        lines[0] = f"{hashlib.sha256(cast.read_bytes()).hexdigest()}  session-01.cast"
        sums.write_text("\n".join(lines) + "\n")
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": beats}))
    edit = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert edit.returncode == 0, edit.stdout + edit.stderr
    if case == "raw tamper":
        (raw / "session-01.cast").write_text("tampered")
    elif case == "plan tamper":
        plan_path = run / "edit/timeline.json"
        plan = json.loads(plan_path.read_text())
        plan["beats"][0]["speed"] = 1
        plan_path.write_text(json.dumps(plan))
    output = tmp_path / "bad.mp4"
    rejected = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "render",
            "--run-dir",
            str(run),
            "--output",
            str(output),
            "--agg",
            str(AGG),
        ],
        capture_output=True,
        text=True,
    )
    assert rejected.returncode != 0
    expected = {
        "raw tamper": "checksum",
        "plan tamper": "provenance",
        "unsampled": "10 fps",
        "resize": "cast resize",
    }.get(case, "unsupported visual edit")
    assert expected in rejected.stdout
    assert not output.exists()


def test_render_preserves_long_quiet_gap(tmp_path):
    if not AGG.exists() or not shutil.which("ffmpeg"):
        pytest.skip("rendering tools unavailable")
    run = tmp_path / "run"
    raw = run / "raw"
    raw.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps(
            {"version": 1, "status": "captured", "mode": "rehearsal", "label": "TEST/REHEARSAL"}
        )
    )
    events = [
        {"version": 2, "width": 40, "height": 8},
        [0, "m", "a"],
        [0, "o", "BEFORE"],
        [35, "o", " AFTER"],
        [36, "m", "b"],
    ]
    (raw / "session-01.cast").write_text("\n".join(map(json.dumps, events)) + "\n")
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 36, "kind": "capture_end"}) + "\n")
    (raw / "evidence.jsonl").write_text("")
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
    edl = tmp_path / "edl.json"
    edl.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed": True,
                "beats": [
                    {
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
                ],
            }
        )
    )
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        check=True,
        capture_output=True,
    )
    output = tmp_path / "preview.mp4"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "render",
            "--run-dir",
            str(run),
            "--output",
            str(output),
            "--agg",
            str(AGG),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select='eq(n,0)+eq(n,340)+eq(n,349)+eq(n,350)'",
            "-vsync",
            "0",
            str(tmp_path / "gap-%d.png"),
        ],
        check=True,
    )
    frames = [Image.open(tmp_path / f"gap-{i}.png").convert("RGB") for i in range(1, 5)]

    def difference(a, b):
        return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean)

    assert difference(frames[0], frames[1]) < 0.3
    assert difference(frames[0], frames[2]) < 0.3
    assert difference(frames[2], frames[3]) > 0.3
