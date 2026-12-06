import hashlib
import json
import os
import re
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
def render_capture(tmp_path, monkeypatch):
    if not AGG.exists() or not shutil.which("ffmpeg"):
        pytest.skip("rendering tools unavailable")
    bin_dir = tmp_path / "fake-ocr"
    bin_dir.mkdir()
    scanner = bin_dir / "tesseract"
    scanner.write_text("#!/bin/sh\nexit 0\n")
    scanner.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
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
    stream = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,avg_frame_rate",
                "-of",
                "json",
                str(outputs[0]),
            ]
        )
    )["streams"][0]
    assert (stream["width"], stream["height"], stream["avg_frame_rate"]) == (1280, 720, "30/1")
    frames = [line for line in decode(outputs[0]).splitlines() if not line.startswith(b"#")]
    assert len(frames) == 42
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(outputs[0]),
            "-vf",
            "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "frame-%02d.png"),
        ],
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
        < 16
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


def test_render_timed_overlays(tmp_path, render_capture):
    run, raw, events, beat, second, edl = render_capture
    observation = {"t": 0.1, "kind": "probe", "value": "Observed"}
    evidence = raw / "evidence.jsonl"
    evidence.write_text(json.dumps(observation) + "\n")
    sums = raw / "sha256sums.txt"
    lines = sums.read_text().splitlines()
    lines[2] = f"{hashlib.sha256(evidence.read_bytes()).hexdigest()}  evidence.jsonl"
    sums.write_text("\n".join(lines) + "\n")
    beat["evidence"] = [1]
    beat["crop"] = {"x": 0, "y": 0, "width": 0.5, "height": 0.5}
    beat["overlays"] = [
        {
            "type": kind,
            "text": kind,
            "nonfactual": True,
            "start": start,
            "end": end,
            "x": 0.05,
            "y": 0.5,
            "width": 0.9,
            "height": 0.4,
        }
        for kind, start, end in [
            ("title", 0.1, 0.3),
            ("lower-third", 0.3, 0.5),
            ("callout", 0.5, 0.7),
        ]
    ] + [
        {
            "type": "key",
            "observation": 1,
            "text": "K  spaced",
            "start": 0.7,
            "end": 0.9,
            "x": 0.05,
            "y": 0.5,
            "width": 0.9,
            "height": 0.4,
        }
    ]
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
    edit = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert edit.returncode == 0, edit.stdout + edit.stderr
    output = tmp_path / "overlays.mp4"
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
    )
    assert result.returncode == 0, result.stdout + result.stderr
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "overlay-%02d.png"),
        ],
        check=True,
    )
    frames = [Image.open(tmp_path / f"overlay-{n:02d}.png").convert("RGB") for n in range(1, 11)]
    beat["overlays"] = []
    shutil.rmtree(run / "edit")
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        check=True,
        capture_output=True,
    )
    baseline = tmp_path / "baseline.mp4"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "render",
            "--run-dir",
            str(run),
            "--output",
            str(baseline),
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
            str(baseline),
            "-vf",
            "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "baseline-%02d.png"),
        ],
        check=True,
    )
    font = ImageFont.load_default(size=18)
    subprocess.run(
        [str(AGG), str(raw / "session-01.cast"), str(tmp_path / "size.gif")],
        check=True,
        capture_output=True,
    )
    width = Image.open(tmp_path / "size.gif").width
    height = frames[0].height
    x, y = round(0.05 * width), 60 + round(0.5 * (height - 60))
    w, h = round(0.9 * width), round(0.4 * (height - 60))
    texts = [
        None,
        "title",
        "title",
        "lower-third",
        "lower-third",
        "callout",
        "callout",
        "Recorded observation: K  spaced",
        "Recorded observation: K  spaced",
        None,
    ]
    for n, (frame, text) in enumerate(zip(frames, texts), 1):
        actual = frame.crop((x, y, x + w + 1, y + h + 1))
        if text is None:
            expected = (
                Image.open(tmp_path / f"baseline-{n:02d}.png")
                .convert("RGB")
                .crop((x, y, x + w + 1, y + h + 1))
            )
        else:
            expected = Image.new("RGB", (w + 1, h + 1), "black")
            draw = ImageDraw.Draw(expected)
            draw.rectangle((0, 0, w, h), outline="white")
            draw.text((6, 6), text, font=font, fill="white")
            text_box = (
                6,
                6,
                6 + round(draw.textlength("Recorded observation: K  spaced", font=font)),
                30,
            )
            assert (
                sum(
                    ImageStat.Stat(
                        ImageChops.difference(actual.crop(text_box), expected.crop(text_box))
                    ).mean
                )
                / 3
                < 8
            )
        assert sum(ImageStat.Stat(ImageChops.difference(actual, expected)).mean) / 3 < (
            2 if text is None else 8
        )


@pytest.mark.parametrize(
    "case",
    [
        "raw tamper",
        "plan tamper",
        "unsampled",
        "crop and pan",
        "framing and highlight",
        "pan and highlight",
        "subpixel crop",
        "subpixel pan",
        "overlay overflow",
        "unsupported glyph",
        "overlay unsampled",
        "overlay ending at beat boundary",
        "overlap",
        "highlight unsampled",
        "highlight overlap",
        "highlight observation overlap",
        "pan unsampled",
        "fade unsampled",
        "fade ending at beat boundary",
        "resize",
    ],
)
def test_render_rejects_unrenderable_edits(tmp_path, render_capture, case):
    run, raw, events, beat, second, edl = render_capture
    beats = [beat, second]
    if case == "unsampled":
        beats = [{**beat, "hold": 0.55}, {**beat, "id": "short", "hold": 0, "speed": 100}, second]
    elif case in ("crop and pan", "framing and highlight", "pan and highlight"):
        rect = {"x": 0, "y": 0, "width": 1, "height": 1}
        if case != "pan and highlight":
            beat["crop"] = rect
        if case != "framing and highlight":
            beat["pan_zoom"] = {"start": 0, "end": 0.5, "from": rect, "to": rect}
        if case != "crop and pan":
            beat["highlights"] = [
                {"start": 0, "end": 0.5, "column": 1, "row": 1, "width": 2, "height": 1}
            ]
    elif case in ("subpixel crop", "subpixel pan"):
        rect = {"x": 0, "y": 0, "width": 0.0001, "height": 1}
        if case == "subpixel crop":
            beat["crop"] = rect
        else:
            beat["pan_zoom"] = {
                "start": 0,
                "end": 0.5,
                "from": {"x": 0, "y": 0, "width": 1, "height": 1},
                "to": rect,
            }
    elif case in ("overlay overflow", "unsupported glyph", "overlay unsampled", "overlap"):
        overlay = {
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
        if case == "overlay overflow":
            overlay["text"] = "unreasonablylongword" * 10
        elif case == "unsupported glyph":
            overlay["text"] = "Hello 你好"
        elif case == "overlay unsampled":
            overlay.update(start=0.01, end=0.02)
        beat["overlays"] = [overlay, dict(overlay)] if case == "overlap" else [overlay]
    elif case == "overlay ending at beat boundary":
        beat.update(speed=10, hold=0)
        middle = {**beat, "id": "middle", "speed": 5}
        middle["overlays"] = [
            {
                "type": "title",
                "text": "Title",
                "nonfactual": True,
                "start": 0.19,
                "end": 0.2,
                "x": 0.1,
                "y": 0.1,
                "width": 0.8,
                "height": 0.2,
            }
        ]
        beats = [beat, middle, second]
    elif case == "highlight unsampled":
        beat["highlights"] = [
            {"start": 0.01, "end": 0.02, "column": 0, "row": 0, "width": 2, "height": 1}
        ]
    elif case == "highlight overlap":
        beat["highlights"] = [
            {"start": 0, "end": 0.5, "column": 1, "row": 1, "width": 2, "height": 1},
            {"start": 0, "end": 0.5, "column": 2, "row": 1, "width": 2, "height": 1},
        ]
    elif case == "highlight observation overlap":
        evidence = raw / "evidence.jsonl"
        evidence.write_text(json.dumps({"t": 0.1, "kind": "probe", "value": "Observed"}) + "\n")
        sums = raw / "sha256sums.txt"
        lines = sums.read_text().splitlines()
        lines[2] = f"{hashlib.sha256(evidence.read_bytes()).hexdigest()}  evidence.jsonl"
        sums.write_text("\n".join(lines) + "\n")
        beat["evidence"] = [1]
        beat["highlights"] = [
            {"start": 0, "end": 0.5, "column": 2, "row": 1, "width": 8, "height": 2}
        ]
        beat["overlays"] = [
            {
                "type": "callout",
                "observation": 1,
                "text": "Observed",
                "start": 0,
                "end": 0.5,
                "x": 0.05,
                "y": 0.1,
                "width": 0.9,
                "height": 0.4,
            }
        ]
    elif case == "pan unsampled":
        rect = {"x": 0, "y": 0, "width": 1, "height": 1}
        beat["pan_zoom"] = {"start": 0.01, "end": 0.02, "from": rect, "to": rect}
    elif case == "fade unsampled":
        second["section_transition"] = {"fade": 0.01}
    elif case == "fade ending at beat boundary":
        beat.update(speed=10, hold=0)
        middle = {**beat, "id": "middle"}
        middle.update(speed=30)
        middle["section_transition"] = {"fade": 1 / 30}
        beats = [beat, middle, second]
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
        "unsampled": "30 fps",
        "resize": "cast resize",
        "pan unsampled": "no sample",
        "fade unsampled": "fade has no intermediate sample",
        "fade ending at beat boundary": "fade has no intermediate sample",
        "subpixel crop": "framing is smaller than one pixel",
        "subpixel pan": "framing is smaller than one pixel",
        "overlay overflow": "does not fit",
        "unsupported glyph": "unsupported",
        "overlay unsampled": "no sample",
        "overlay ending at beat boundary": "no sample",
        "overlap": "overlapping overlays",
        "highlight unsampled": "no sample",
        "highlight overlap": "overlapping highlights",
        "highlight observation overlap": "overlapping highlights",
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
            "select='eq(n,0)+eq(n,1020)+eq(n,1047)+eq(n,1050)'",
            "-vsync",
            "0",
            str(tmp_path / "gap-%d.png"),
        ],
        check=True,
    )
    frames = [Image.open(tmp_path / f"gap-{i}.png").convert("RGB") for i in range(1, 5)]

    def difference(a, b):
        return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean)

    assert difference(frames[0], frames[1]) < 1
    assert difference(frames[0], frames[2]) < 1
    assert difference(frames[2], frames[3]) > 0.3


def test_render_later_beat_overlay_at_sample_boundary(tmp_path, render_capture):
    run, raw, _, beat, second, edl = render_capture
    beat.update(speed=10, hold=0)
    second["overlays"] = [
        {
            "type": "title",
            "text": "Boundary",
            "nonfactual": True,
            "start": 0.2,
            "end": 0.21,
            "x": 0.05,
            "y": 0.5,
            "width": 0.9,
            "height": 0.4,
        }
    ]
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        check=True,
        capture_output=True,
    )
    output = tmp_path / "boundary.mp4"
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
            "select='between(n,8,10)',format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "boundary-%02d.png"),
        ],
        check=True,
    )
    frames = [Image.open(tmp_path / f"boundary-{n:02d}.png").convert("RGB") for n in range(1, 4)]
    frame = frames[1]
    subprocess.run(
        [str(AGG), str(raw / "session-01.cast"), str(tmp_path / "size.gif")],
        check=True,
        capture_output=True,
    )
    width = Image.open(tmp_path / "size.gif").width
    height = frame.height
    x, y = round(0.05 * width), 60 + round(0.5 * (height - 60))
    w, h = round(0.9 * width), round(0.4 * (height - 60))
    expected = Image.new("RGB", (w + 1, h + 1), "black")
    draw = ImageDraw.Draw(expected)
    draw.rectangle((0, 0, w, h), outline="white")
    draw.text((6, 6), "Boundary", font=ImageFont.load_default(size=18), fill="white")
    differences = [
        sum(
            ImageStat.Stat(
                ImageChops.difference(f.crop((x, y, x + w + 1, y + h + 1)), expected)
            ).mean
        )
        / 3
        for f in frames
    ]
    assert differences[0] > 8
    assert differences[1] < 8
    assert differences[2] > 8


def test_offline_edit_and_render_recorded_clip(tmp_path, render_capture):
    run, raw, _, beat, second, edl = render_capture
    cast = raw / "session-01.cast"
    shutil.copyfile(Path(__file__).parent / "fixtures/video/terminal.cast", cast)
    sums = raw / "sha256sums.txt"
    lines = sums.read_text().splitlines()
    lines[0] = f"{hashlib.sha256(cast.read_bytes()).hexdigest()}  session-01.cast"
    sums.write_text("\n".join(lines) + "\n")
    beat.update(speed=1, hold=0.4, preview=True)
    second.update(
        **{"in": {"marker": "a", "offset": 0}, "out": {"marker": "b", "offset": 0}},
        speed=1,
    )
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
    trace = tmp_path / "offline.trace"
    tracer = shutil.which("strace")
    tracing = (
        tracer
        and subprocess.run([tracer, "-o", str(trace), "true"], capture_output=True).returncode == 0
    )
    if not tracing:
        assert not os.environ.get("CI"), "strace is required and must be usable in CI"
    outputs = [tmp_path / "first.mp4", tmp_path / "repeat.mp4"]
    commands = [
        ["edit", str(edl), "--run-dir", str(run)],
        *[
            ["render", "--run-dir", str(run), "--output", str(output), "--agg", str(AGG)]
            for output in outputs
        ],
    ]
    for command in commands:
        prefix = [tracer, "-f", "-e", "trace=network,execve", "-o", str(trace)] if tracing else []
        subprocess.run([*prefix, sys.executable, str(SCRIPT), *command], check=True)
        if tracing:
            calls = trace.read_text()
            assert not re.search(r"\bAF_INET6?\b", calls), calls
            executables = re.findall(r'execve\("([^"\n]+)"', calls)
            assert not {Path(name).name for name in executables} & {
                "workdash",
                "gh",
                "claude",
                "codex",
                "pi",
                "vibe",
            }
    decoded = [
        subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-f", "framemd5", "-"])
        for path in outputs
    ]
    assert decoded[0] == decoded[1]
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(outputs[0]),
            "-vf",
            "select='eq(n,0)+eq(n,24)+eq(n,36)',format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "clip-%d.png"),
        ],
        check=True,
    )
    subprocess.run(
        [str(AGG), str(cast), str(tmp_path / "reference.gif")], check=True, capture_output=True
    )
    reference = Image.open(tmp_path / "reference.gif")
    references = []
    for index in range(reference.n_frames):
        reference.seek(index)
        references.append(reference.convert("RGB"))
    for number, expected in enumerate((1, 2, 0), start=1):
        frame = Image.open(tmp_path / f"clip-{number}.png").convert("RGB")
        width, height = references[0].size
        terminal = frame.crop((0, 60, width, 60 + height))
        errors = [
            sum(ImageStat.Stat(ImageChops.difference(terminal, ref)).mean) for ref in references
        ]
        assert errors[expected] < 15
        assert errors[expected] == min(errors)


def test_render_decodes_recorded_terminal_frames(tmp_path, render_capture):
    run, raw, _, beat, _, edl = render_capture
    cast = raw / "session-01.cast"
    shutil.copyfile(Path(__file__).parent / "fixtures/video/terminal.cast", cast)
    sums = raw / "sha256sums.txt"
    lines = sums.read_text().splitlines()
    lines[0] = f"{hashlib.sha256(cast.read_bytes()).hexdigest()}  session-01.cast"
    evidence = raw / "evidence.jsonl"
    evidence.write_text(json.dumps({"t": 0.1, "kind": "probe", "value": "Observed"}) + "\n")
    lines[2] = f"{hashlib.sha256(evidence.read_bytes()).hexdigest()}  evidence.jsonl"
    sums.write_text("\n".join(lines) + "\n")
    beat.update(
        **{"in": {"marker": "b", "offset": 0}, "out": {"marker": "c", "offset": 0}},
        speed=1,
        hold=0.4,
        preview=False,
        evidence=[1],
        highlights=[{"start": 0.2, "end": 0.5, "column": 2, "row": 1, "width": 8, "height": 1}],
        overlays=[
            {
                "type": "callout",
                "observation": 1,
                "text": "Observed",
                "start": 0.2,
                "end": 0.5,
                "x": 0.05,
                "y": 0.5,
                "width": 0.9,
                "height": 0.4,
            }
        ],
    )
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat]}))
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        check=True,
        capture_output=True,
    )
    output = tmp_path / "recorded.mp4"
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
    repeated = tmp_path / "recorded-repeat.mp4"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "render",
            "--run-dir",
            str(run),
            "--output",
            str(repeated),
            "--agg",
            str(AGG),
        ],
        check=True,
        capture_output=True,
    )
    decoded = [
        subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-f", "framemd5", "-"])
        for path in (output, repeated)
    ]
    assert decoded[0] == decoded[1]
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "recorded-%02d.png"),
        ],
        check=True,
    )
    subprocess.run(
        [str(AGG), str(cast), str(tmp_path / "recorded.gif")], check=True, capture_output=True
    )
    reference = Image.open(tmp_path / "recorded.gif")
    reference.seek(1)
    before = reference.convert("RGB")
    reference.seek(reference.n_frames - 1)
    after = reference.convert("RGB")
    first = (
        Image.open(tmp_path / "recorded-01.png")
        .convert("RGB")
        .crop((0, 60, before.width, 60 + before.height))
    )
    last = (
        Image.open(sorted(tmp_path.glob("recorded-*.png"))[-1])
        .convert("RGB")
        .crop((0, 60, after.width, 60 + after.height))
    )

    def difference(a, b):
        return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean)

    assert difference(first, before) < difference(first, after)
    assert difference(last, after) < difference(last, before)

    x, y = round(0.05 * before.width), round(0.5 * before.height)
    w, h = round(0.9 * before.width), round(0.4 * before.height)
    expected = Image.new("RGB", (w + 1, h + 1), "black")
    draw = ImageDraw.Draw(expected)
    draw.rectangle((0, 0, w, h), outline="white")
    draw.text(
        (6, 6), "Recorded observation: Observed", font=ImageFont.load_default(size=18), fill="white"
    )
    for number in (2, 3, 5, 6):
        frame = Image.open(tmp_path / f"recorded-{number:02d}.png").convert("RGB")
        actual = frame.crop((x, 60 + y, x + w + 1, 60 + y + h + 1))
        if number in (3, 5):
            assert difference(actual, expected) / 3 < 8
        else:
            assert difference(actual, before.crop((x, y, x + w + 1, y + h + 1))) / 3 < 8


@pytest.mark.parametrize("yellow_background", [False, True])
@pytest.mark.parametrize(
    "start,end,numbers", [(0.2, 0.5, (2, 3, 5, 6)), (0.8, 1.1, (8, 9, 11, 12))]
)
def test_render_highlight_recorded_cells(
    tmp_path, render_capture, yellow_background, start, end, numbers
):
    run, raw, _, beat, _, edl = render_capture
    cast = raw / "session-01.cast"
    shutil.copyfile(Path(__file__).parent / "fixtures/video/terminal.cast", cast)
    if yellow_background:
        events = [json.loads(line) for line in cast.read_text().splitlines()]
        events.insert(
            1, [0, "o", "\u001b[103m\u001b[2;1H  CONTENT" + " " * 31 + "\u001b[1;1H\u001b[0m"]
        )
        cast.write_text("\n".join(map(json.dumps, events)) + "\n")
    sums = raw / "sha256sums.txt"
    lines = sums.read_text().splitlines()
    lines[0] = f"{hashlib.sha256(cast.read_bytes()).hexdigest()}  session-01.cast"
    sums.write_text("\n".join(lines) + "\n")
    beat.update(
        speed=1,
        hold=0.4,
        highlights=[{"start": start, "end": end, "column": 2, "row": 1, "width": 8, "height": 1}],
    )
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat]}))
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    output = tmp_path / "highlight.mp4"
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
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "highlight-%02d.png"),
        ],
        check=True,
    )
    beat["highlights"] = []
    shutil.rmtree(run / "edit")
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat]}))
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    baseline = tmp_path / "baseline.mp4"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "render",
            "--run-dir",
            str(run),
            "--output",
            str(baseline),
            "--agg",
            str(AGG),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(baseline),
            "-vf",
            "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "baseline-%02d.png"),
        ],
        check=True,
    )
    # This fixture uses agg's 8.4x19.6 cell raster with its measured padding.
    rect = (25, 89, 91, 108)
    for number in numbers:
        frame = Image.open(tmp_path / f"highlight-{number:02d}.png").convert("RGB")
        baseline_frame = Image.open(tmp_path / f"baseline-{number:02d}.png").convert("RGB")
        expected = baseline_frame.copy()
        if number in numbers[1:3]:
            draw = ImageDraw.Draw(expected)
            draw.rectangle(rect, outline="black", width=2)
            draw.rectangle((26, 90, 90, 107), outline="yellow")
        regions = [
            (25, 89, 92, 91),
            (25, 107, 92, 109),
            (25, 91, 27, 107),
            (90, 91, 92, 107),
            (28, 92, 89, 106),
            (0, 0, frame.width, 84),
            (0, 112, frame.width, frame.height),
            (0, 84, 21, 112),
            (96, 84, frame.width, 112),
        ]
        for region in regions:
            error = ImageStat.Stat(
                ImageChops.difference(frame.crop(region), expected.crop(region))
            ).mean
            assert sum(error) / 3 < 40


@pytest.mark.parametrize("framing", ["crop", "pan_zoom"])
def test_render_recorded_framing(tmp_path, render_capture, framing):
    run, raw, _, beat, _, edl = render_capture
    cast = raw / "session-01.cast"
    shutil.copyfile(Path(__file__).parent / "fixtures/video/terminal.cast", cast)
    sums = raw / "sha256sums.txt"
    lines = sums.read_text().splitlines()
    lines[0] = f"{hashlib.sha256(cast.read_bytes()).hexdigest()}  session-01.cast"
    sums.write_text("\n".join(lines) + "\n")
    full = {"x": 0.05, "y": 0.1, "width": 0.8, "height": 0.8}
    crop = {"x": 0.25, "y": 0.2, "width": 0.5, "height": 0.5}
    beat.update(speed=1, hold=0.8)
    beat[framing] = (
        crop if framing == "crop" else {"start": 0.2, "end": 1.0, "from": full, "to": crop}
    )
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat]}))
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    if framing == "pan_zoom":
        planned = json.loads((run / "edit/timeline.json").read_text())["beats"][0]
        assert planned["motion_end"] < beat["pan_zoom"]["end"] < planned["output_end"]
    output = tmp_path / "framed.mp4"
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
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "framed-%02d.png"),
        ],
        check=True,
    )
    del beat[framing]
    shutil.rmtree(run / "edit")
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat]}))
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "render",
            "--run-dir",
            str(run),
            "--output",
            str(tmp_path / "base.mp4"),
            "--agg",
            str(AGG),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(tmp_path / "base.mp4"),
            "-vf",
            "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
            "-fps_mode",
            "vfr",
            str(tmp_path / "base-%02d.png"),
        ],
        check=True,
    )
    subprocess.run(
        [str(AGG), str(cast), str(tmp_path / "size.gif")], check=True, capture_output=True
    )
    w, h = Image.open(tmp_path / "size.gif").size
    for n in (1, 3, 6, 9, 11, 12, 13, 14):
        base = Image.open(tmp_path / f"base-{n:02d}.png").convert("RGB")
        actual = Image.open(tmp_path / f"framed-{n:02d}.png").convert("RGB")
        fraction = 1 if framing == "crop" else max(0, min(1, ((n - 1) / 10 - 0.2) / 0.8))
        expected = base.crop(
            (
                round(w * (0.05 + 0.2 * fraction)),
                60 + round(h * (0.1 + 0.1 * fraction)),
                round(w * (0.85 - 0.1 * fraction)),
                60 + round(h * (0.9 - 0.2 * fraction)),
            )
        ).resize((w, h), Image.Resampling.LANCZOS)
        error = ImageStat.Stat(
            ImageChops.difference(actual.crop((0, 60, w, 60 + h)), expected)
        ).mean
        assert sum(error) / 3 < 8
        assert (
            sum(
                ImageStat.Stat(
                    ImageChops.difference(actual.crop((0, 0, w, 60)), base.crop((0, 0, w, 60)))
                ).mean
            )
            / 3
            < 3
        )


def test_render_section_fade_on_recorded_frames(tmp_path, render_capture):
    run, raw, _, beat, second, edl = render_capture
    cast = raw / "session-01.cast"
    shutil.copyfile(Path(__file__).parent / "fixtures/video/terminal.cast", cast)
    sums = raw / "sha256sums.txt"
    lines = sums.read_text().splitlines()
    lines[0] = f"{hashlib.sha256(cast.read_bytes()).hexdigest()}  session-01.cast"
    evidence = raw / "evidence.jsonl"
    evidence.write_text(json.dumps({"t": 0.1, "kind": "probe", "value": "Observed"}) + "\n")
    lines[2] = f"{hashlib.sha256(evidence.read_bytes()).hexdigest()}  evidence.jsonl"
    sums.write_text("\n".join(lines) + "\n")
    beat.update(
        speed=1,
        hold=0.298,
        highlights=[{"start": 0.2, "end": 0.5, "column": 2, "row": 1, "width": 8, "height": 1}],
    )
    second["hold"] = 0.4
    second["crop"] = {"x": 0.25, "y": 0.2, "width": 0.5, "height": 0.5}
    second["evidence"] = [1]
    second["overlays"] = [
        {
            "type": "callout",
            "observation": 1,
            "text": "Observed",
            "start": 0,
            "end": 0.4,
            "x": 0.05,
            "y": 0.5,
            "width": 0.9,
            "height": 0.4,
        }
    ]
    second["section_transition"] = {"fade": 0.3}
    for name in ("fade", "cut", "baseline"):
        edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
        subprocess.run(
            [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
        )
        subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "render",
                "--run-dir",
                str(run),
                "--output",
                str(tmp_path / f"{name}.mp4"),
                "--agg",
                str(AGG),
            ],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(tmp_path / f"{name}.mp4"),
                "-vf",
                "select=not(mod(n\\,3)),format=rgb24,crop=1280:629:0:44,scale=480:236",
                "-fps_mode",
                "vfr",
                str(tmp_path / f"{name}-%02d.png"),
            ],
            check=True,
        )
        shutil.rmtree(run / "edit")
        second.pop("section_transition", None)
        if name == "cut":
            del beat["highlights"]
            del second["crop"]
            del second["overlays"]
    for number in (2, 3, 5, 6):
        actual = Image.open(tmp_path / f"cut-{number:02d}.png").convert("RGB")
        baseline = Image.open(tmp_path / f"baseline-{number:02d}.png").convert("RGB")
        expected = baseline.copy()
        if number in (3, 5):
            draw = ImageDraw.Draw(expected)
            draw.rectangle((25, 89, 91, 108), outline="black", width=2)
            draw.rectangle((26, 90, 90, 107), outline="yellow")
        for region in (
            (25, 89, 92, 91),
            (25, 107, 92, 109),
            (25, 91, 27, 107),
            (90, 91, 92, 107),
            (28, 92, 89, 106),
        ):
            error = ImageStat.Stat(
                ImageChops.difference(actual.crop(region), expected.crop(region))
            ).mean
            assert sum(error) / 3 < 40

    framed = Image.open(tmp_path / "cut-14.png").convert("RGB")
    baseline = Image.open(tmp_path / "baseline-14.png").convert("RGB")
    subprocess.run(
        [str(AGG), str(cast), str(tmp_path / "size.gif")], check=True, capture_output=True
    )
    w, h = Image.open(tmp_path / "size.gif").size
    expected = baseline.crop(
        (round(w * 0.25), 60 + round(h * 0.2), round(w * 0.75), 60 + round(h * 0.7))
    ).resize((w, h), Image.Resampling.LANCZOS)
    region = (0, 0, w, round(h * 0.4))
    error = ImageStat.Stat(
        ImageChops.difference(framed.crop((0, 60, w, 60 + region[3])), expected.crop(region))
    ).mean
    assert sum(error) / 3 < 8
    for number, fraction in ((10, 1), (11, 0), (12, 1 / 3), (13, 2 / 3), (14, 1)):
        faded = Image.open(tmp_path / f"fade-{number:02d}.png").convert("RGB")
        cut = Image.open(tmp_path / f"cut-{number:02d}.png").convert("RGB")
        expected = Image.blend(Image.new("RGB", cut.size, "black"), cut, fraction)
        region = (0, 60, cut.width, 120)
        error = ImageStat.Stat(
            ImageChops.difference(faded.crop(region), expected.crop(region))
        ).mean
        assert sum(error) / 3 < 5
        assert (
            sum(
                ImageStat.Stat(
                    ImageChops.difference(
                        faded.crop((0, 0, cut.width, 60)), cut.crop((0, 0, cut.width, 60))
                    )
                ).mean
            )
            / 3
            < 5
        )
    # Observation text stays legible even at the fully black transition boundary.
    frame = Image.open(tmp_path / "fade-11.png").convert("RGB")
    cut = Image.open(tmp_path / "cut-11.png").convert("RGB")
    label = Image.new("RGB", frame.size, "black")
    ImageDraw.Draw(label).text(
        (round(0.05 * w) + 6, 60 + round(0.5 * h) + 6),
        "Recorded observation: Observed",
        font=ImageFont.load_default(size=18),
        fill="white",
    )
    region = (25, 155, 310, 185)
    assert (
        sum(ImageStat.Stat(ImageChops.difference(frame.crop(region), label.crop(region))).mean) / 3
        < 8
    )
    assert (
        sum(ImageStat.Stat(ImageChops.difference(frame.crop(region), cut.crop(region))).mean) / 3
        < 5
    )


def test_production_export_requires_live_and_privacy_attestation(tmp_path, render_capture):
    run, raw, events, beat, second, edl = render_capture

    def command(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True
        )

    assert command("edit", edl, "--run-dir", run).returncode == 0
    result = command(
        "inspect", "--run-dir", run, "--output", tmp_path / "inspection.mp4", "--agg", AGG
    )
    assert result.returncode != 0
    assert "production export requires an unlabelled live capture" in result.stdout
    output = tmp_path / "production.mp4"
    args = ("export", "--run-dir", run, "--output", output, "--agg", AGG)
    for extra in ((), ("--privacy-reviewed",)):
        result = command(*args, *extra)
        assert result.returncode != 0
        assert "production export requires an unlabelled live capture" in result.stdout
    assert not output.exists()
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": "TEST/REHEARSAL"})
    )
    sums = raw / "sha256sums.txt"
    lines = sums.read_text().splitlines()
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(manifest.read_bytes()).hexdigest()}  ../manifest.json"
            if line.endswith("../manifest.json")
            else line
            for line in lines
        )
        + "\n"
    )
    shutil.rmtree(run / "edit")
    assert command("edit", edl, "--run-dir", run).returncode == 0
    inspection = tmp_path / "inspection.mp4"
    for arguments, path in (
        (("inspect", "--run-dir", run, "--output", inspection, "--agg", AGG), inspection),
        ((*args, "--privacy-reviewed"), output),
    ):
        result = command(*arguments)
        assert result.returncode != 0
        assert "production export requires an unlabelled live capture" in result.stdout
        assert not path.exists()
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    lines = sums.read_text().splitlines()
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(manifest.read_bytes()).hexdigest()}  ../manifest.json"
            if line.endswith("../manifest.json")
            else line
            for line in lines
        )
        + "\n"
    )
    shutil.rmtree(run / "edit")
    beat["highlights"] = [
        {"start": 0.44, "end": 0.56, "column": 2, "row": 1, "width": 8, "height": 1}
    ]
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
    assert command("edit", edl, "--run-dir", run).returncode == 0
    result = command(*args)
    assert result.returncode != 0
    assert "human visual and audio privacy inspection is required" in result.stdout
    assert not output.exists()
    for path, replacement, expected in (
        (raw / "session-01.cast", "tampered", "checksum"),
        (run / "edit/timeline.json", "{}", "provenance"),
    ):
        original = path.read_bytes()
        path.write_text(replacement)
        result = command(*args, "--privacy-reviewed")
        assert result.returncode != 0
        assert expected in result.stdout
        assert not output.exists()
        path.write_bytes(original)
    trace = tmp_path / "export.trace"
    tracer = shutil.which("strace")
    if (
        tracer
        and subprocess.run([tracer, "-o", str(trace), "true"], capture_output=True).returncode == 0
    ):
        result = subprocess.run(
            [
                tracer,
                "-f",
                "-e",
                "trace=network,execve",
                "-o",
                str(trace),
                sys.executable,
                str(SCRIPT),
                *map(str, args),
                "--privacy-reviewed",
            ],
            capture_output=True,
            text=True,
        )
        calls = trace.read_text()
        assert not re.search(r"\bAF_INET6?\b", calls), calls
        executables = re.findall(r'execve\("([^"\n]+)"', calls)
        assert not {Path(name).name for name in executables} & {
            "workdash",
            "gh",
            "claude",
            "codex",
            "pi",
            "vibe",
        }
    else:
        assert not os.environ.get("CI"), "strace is required and must be usable in CI"
        result = command(*args, "--privacy-reviewed")
    assert result.returncode == 0, result.stdout + result.stderr
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(output)],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(probe.stdout)
    assert [stream["codec_type"] for stream in info["streams"]] == ["video", "audio"]
    stream = info["streams"][0]
    assert stream["codec_name"] == "h264"
    assert (stream["width"], stream["height"], stream["avg_frame_rate"]) == (1920, 1080, "30/1")
    assert abs(float(stream["duration"]) - 1.4) <= 1 / 30
    assert info["format"]["tags"]["comment"] == (
        "Production; capture checksum list SHA256 "
        + hashlib.sha256(sums.read_bytes()).hexdigest()
        + "; EDL SHA256 "
        + hashlib.sha256(edl.read_bytes()).hexdigest()
    )
    frames = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=best_effort_timestamp_time",
            "-of",
            "csv=p=0",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    times = [
        float(line.strip().rstrip(","))
        for line in frames.stdout.splitlines()
        if line.strip().rstrip(",")
    ]
    assert len(times) == 42
    assert all(abs((b - a) - 1 / 30) < 0.00001 for a, b in zip(times, times[1:]))
    references = []
    for i, text in enumerate(("PREFIX", "PREFIX SECOND", "PREFIX SECOND THIRD")):
        cast = tmp_path / f"reference-{i}.cast"
        cast.write_text("\n".join(map(json.dumps, [events[0], [0, "o", text]])) + "\n")
        gif = tmp_path / f"reference-{i}.gif"
        subprocess.run([str(AGG), str(cast), str(gif)], check=True, capture_output=True)
        references.append(Image.open(gif).convert("RGB"))
    width, height = references[0].size
    canvas_width = max(480, width)
    canvas_width += canvas_width % 2
    canvas_height = height + 60
    canvas_height += canvas_height % 2
    scale = min(1920 / canvas_width, 1080 / canvas_height)
    scaled_width = round(canvas_width * scale)
    scaled_height = round(canvas_height * scale)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select=eq(n\\,0)+eq(n\\,3)+eq(n\\,30)",
            "-vsync",
            "0",
            str(tmp_path / "production-%d.png"),
        ],
        check=True,
    )
    for frame, expected in enumerate((1, 2, 0), start=1):
        image = Image.open(tmp_path / f"production-{frame}.png").convert("RGB")
        canvas = image.crop(
            (
                (1920 - scaled_width) // 2,
                (1080 - scaled_height) // 2,
                (1920 + scaled_width) // 2,
                (1080 + scaled_height) // 2,
            )
        ).resize((canvas_width, canvas_height), Image.Resampling.LANCZOS)
        terminal = canvas.crop((0, 60, width, 60 + height))
        errors = [
            sum(ImageStat.Stat(ImageChops.difference(terminal, ref)).mean) for ref in references
        ]
        assert errors[expected] < 15
        assert errors[expected] == min(errors)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select=eq(n\\,13)+eq(n\\,14)+eq(n\\,16)+eq(n\\,17)",
            "-fps_mode",
            "vfr",
            str(tmp_path / "timed-%d.png"),
        ],
        check=True,
    )
    for number, present in enumerate((False, True, True, False), start=1):
        image = Image.open(tmp_path / f"timed-{number}.png").convert("RGB")
        yellow = sum(1 for r, g, b in image.getdata() if r > 180 and g > 180 and b < 80)
        assert (yellow > 100) == present
    original = output.read_bytes()
    result = command(*args, "--privacy-reviewed")
    assert result.returncode != 0
    assert "output already exists" in result.stdout
    assert output.read_bytes() == original


def test_privacy_inspection_matches_production_sampling(tmp_path, render_capture):
    run, raw, events, beat, second, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    events = [
        events[0],
        [0, "m", "a"],
        [0.04, "o", "SECRET"],
        [0.08, "o", "\r\u001b[2K"],
        [0.2, "m", "b"],
    ]
    cast = raw / "session-01.cast"
    cast.write_text("\n".join(map(json.dumps, events)) + "\n")
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {name}\n"
            for p, name in [
                (cast, cast.name),
                (raw / "timeline.jsonl", "timeline.jsonl"),
                (raw / "evidence.jsonl", "evidence.jsonl"),
                (manifest, "../manifest.json"),
            ]
        )
    )
    edl.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed": True,
                "beats": [
                    {
                        **beat,
                        "in": {"marker": "a", "offset": 0},
                        "out": {"marker": "b", "offset": 0},
                        "speed": 1,
                        "hold": 0,
                        "preview": False,
                    }
                ],
            }
        )
    )

    host_fonts = tmp_path / "host-fonts.conf"
    host_fonts.write_text("<fontconfig><dir>/usr/share/fonts/truetype/dejavu</dir></fontconfig>")

    def command(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)],
            capture_output=True,
            text=True,
            env={**os.environ, "FONTCONFIG_FILE": str(host_fonts)} if args[0] == "export" else None,
            preexec_fn=lambda: os.umask(0),
        )

    assert command("edit", edl, "--run-dir", run).returncode == 0
    paths = [tmp_path / f"{name}.mp4" for name in ("preview", "inspection", "production")]
    for action, path in zip(("render", "inspect", "export"), paths, strict=True):
        result = command(
            action,
            "--run-dir",
            run,
            "--output",
            path,
            "--agg",
            AGG,
            *(["--privacy-reviewed"] if action == "export" else []),
        )
        assert result.returncode == 0, result.stdout + result.stderr

    assert paths[1].stat().st_mode & 0o777 == 0o600
    for path in paths[1:]:
        streams = json.loads(
            subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)]
            )
        )["streams"]
        audio = next(s for s in streams if s["codec_type"] == "audio")
        assert audio["codec_name"] == "aac" and audio["sample_rate"] == "48000"
        assert abs(float(audio["duration"]) - 0.2) < 0.1
        pcm = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a", "-f", "s16le", "-"]
        )
        assert pcm and not any(pcm)

    def frames(path):
        output = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-f", "framemd5", "-"]
        )
        return [
            line.rsplit(b",", 1)[-1].strip()
            for line in output.splitlines()
            if not line.startswith(b"#")
        ]

    preview, inspection, production = map(frames, paths)
    assert len(preview) == 6 and len(inspection) == 6
    for path in paths[:2]:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), str(tmp_path / f"{path.stem}-%d.png")],
            check=True,
        )

    def difference(a, b):
        return sum(ImageStat.Stat(ImageChops.difference(Image.open(a), Image.open(b))).mean)

    # The 40 ms event first appears at 2/30 s and disappears at 3/30 s.
    assert difference(tmp_path / "preview-1.png", tmp_path / "preview-2.png") < 0.1
    assert difference(tmp_path / "preview-1.png", tmp_path / "preview-3.png") > 1
    assert difference(tmp_path / "preview-1.png", tmp_path / "preview-4.png") < 0.1
    assert difference(tmp_path / "inspection-1.png", tmp_path / "inspection-3.png") > 1
    assert inspection == production
    info = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_format", "-of", "json", str(paths[1])]
        )
    )
    assert info["format"]["tags"]["comment"].startswith("Private inspection; not for publication;")


def test_production_rejects_unpinned_renderer(tmp_path, render_capture):
    run, raw, _, _, _, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(manifest.read_bytes()).hexdigest()}  ../manifest.json"
            if line.endswith("../manifest.json")
            else line
            for line in sums.read_text().splitlines()
        )
        + "\n"
    )
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    fake = tmp_path / "agg"
    fake.write_bytes(AGG.read_bytes() + b"modified")
    fake.chmod(0o755)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "inspect",
            "--run-dir",
            str(run),
            "--output",
            str(tmp_path / "out.mp4"),
            "--agg",
            str(fake),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "renderer checksum" in result.stdout


def test_production_rejects_unpinned_font(tmp_path, render_capture, monkeypatch):
    run, raw, _, _, _, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(manifest.read_bytes()).hexdigest()}  ../manifest.json"
            if line.endswith("../manifest.json")
            else line
            for line in sums.read_text().splitlines()
        )
        + "\n"
    )
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    from render import render_recording

    read_bytes = Path.read_bytes
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
    monkeypatch.setattr(
        Path, "read_bytes", lambda path: b"modified" if path == font else read_bytes(path)
    )
    output = tmp_path / "production.mp4"
    with pytest.raises(ValueError, match="production font checksum mismatch"):
        render_recording(run, output, AGG, production=True, privacy_reviewed=True)
    assert not output.exists()


def test_render_many_beats_with_limited_file_descriptors(tmp_path, render_capture):
    import resource

    run, _, _, beat, _, edl = render_capture
    beat.update(speed=10, hold=0.1)
    edl.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed": True,
                "beats": [{**beat, "id": f"beat_{i}"} for i in range(30)],
            }
        )
    )
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "render",
            "--run-dir",
            str(run),
            "--output",
            str(tmp_path / "out.mp4"),
            "--agg",
            str(AGG),
        ],
        capture_output=True,
        text=True,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (24, 24)),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_production_rejects_unsupported_terminal_text(tmp_path, render_capture):
    run, raw, events, _, _, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    events[1][2] = "Issue: 漢字"
    cast = raw / "session-01.cast"
    cast.write_text("\n".join(map(json.dumps, events)) + "\n")
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {name}\n"
            for p, name in [
                (cast, cast.name),
                (raw / "timeline.jsonl", "timeline.jsonl"),
                (raw / "evidence.jsonl", "evidence.jsonl"),
                (manifest, "../manifest.json"),
            ]
        )
    )
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    for action in ("inspect", "export"):
        output = tmp_path / f"{action}.mp4"
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                action,
                "--run-dir",
                str(run),
                "--output",
                str(output),
                "--agg",
                str(AGG),
                *(["--privacy-reviewed"] if action == "export" else []),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "terminal text contains unsupported glyphs" in result.stdout
        assert not output.exists()

    events[1][2] = "Issue: café \u001b[31mred\u001b[0m"
    cast.write_text("\n".join(map(json.dumps, events)) + "\n")
    sums.write_text(
        sums.read_text().replace(
            next(line for line in sums.read_text().splitlines() if line.endswith(cast.name)),
            f"{hashlib.sha256(cast.read_bytes()).hexdigest()}  {cast.name}",
        )
    )
    shutil.rmtree(run / "edit")
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "inspect",
            "--run-dir",
            str(run),
            "--output",
            str(tmp_path / "supported.mp4"),
            "--agg",
            str(AGG),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def assert_production_terminal_frames(tmp_path, header, frames, texts, expected):
    references = []
    for i, text in enumerate(texts):
        cast = tmp_path / f"oracle-{i}.cast"
        cast.write_text("\n".join(map(json.dumps, [header, [0, "o", text]])) + "\n")
        gif = tmp_path / f"oracle-{i}.gif"
        subprocess.run(
            [str(AGG), "--font-family", "DejaVu Sans Mono", str(cast), str(gif)],
            check=True,
            capture_output=True,
        )
        references.append(Image.open(gif).convert("RGB"))
    width, height = references[0].size
    canvas_width = max(480, width) + max(480, width) % 2
    canvas_height = height + 60 + (height + 60) % 2
    scale = min(1920 / canvas_width, 1080 / canvas_height)
    scaled_width, scaled_height = round(canvas_width * scale), round(canvas_height * scale)
    for frame, index in zip(frames, expected, strict=True):
        image = Image.open(frame).convert("RGB")
        canvas = image.crop(
            (
                (1920 - scaled_width) // 2,
                (1080 - scaled_height) // 2,
                (1920 + scaled_width) // 2,
                (1080 + scaled_height) // 2,
            )
        ).resize((canvas_width, canvas_height), Image.Resampling.LANCZOS)
        terminal = canvas.crop((0, 60, width, 60 + height))
        errors = [
            sum(ImageStat.Stat(ImageChops.difference(terminal, ref)).mean) for ref in references
        ]
        assert errors[index] < 15
        assert errors[index] < min(error for i, error in enumerate(errors) if i != index)


def test_production_export_uses_consistent_frame_boundaries(tmp_path, render_capture):
    run, raw, events, beat, second, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(manifest.read_bytes()).hexdigest()}  ../manifest.json"
            if line.endswith("../manifest.json")
            else line
            for line in sums.read_text().splitlines()
        )
        + "\n"
    )
    beat["hold"] = 7.8
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
    edit = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert edit.returncode == 0, edit.stdout + edit.stderr
    output = tmp_path / "production.mp4"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "export",
            "--run-dir",
            str(run),
            "--output",
            str(output),
            "--agg",
            str(AGG),
            "--privacy-reviewed",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select='between(n,248,250)'",
            "-fps_mode",
            "vfr",
            str(tmp_path / "boundary-%d.png"),
        ],
        check=True,
    )
    assert_production_terminal_frames(
        tmp_path,
        events[0],
        [tmp_path / f"boundary-{i}.png" for i in range(1, 4)],
        ["PREFIX SECOND THIRD", "PREFIX"],
        [0, 1, 1],
    )


def test_production_event_on_source_frame_boundary(tmp_path, render_capture):
    run, raw, events, beat, second, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    events.insert(-1, [1.3, "o", " BOUNDARY EVENT"])
    cast = raw / "session-01.cast"
    cast.write_text("\n".join(map(json.dumps, events)) + "\n")
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256((manifest if name == '../manifest.json' else raw / name).read_bytes()).hexdigest()}  {name}"
            for _, name in (line.split("  ", 1) for line in sums.read_text().splitlines())
        )
        + "\n"
    )
    beat.update(
        {
            "in": {"marker": "a", "offset": 0},
            "out": {"marker": "a", "offset": 0.2},
            "speed": 1,
            "hold": 0,
        }
    )
    second.update(
        {"in": {"marker": "b", "offset": 0}, "out": {"marker": "c", "offset": 0}, "speed": 1}
    )
    edl.write_text(json.dumps({"version": 1, "reviewed": True, "beats": [beat, second]}))
    edit = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert edit.returncode == 0, edit.stdout + edit.stderr
    output = tmp_path / "production.mp4"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "export",
            "--run-dir",
            str(run),
            "--output",
            str(output),
            "--agg",
            str(AGG),
            "--privacy-reviewed",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "select='between(n,8,10)'",
            "-fps_mode",
            "vfr",
            str(tmp_path / "sample-%d.png"),
        ],
        check=True,
    )
    assert_production_terminal_frames(
        tmp_path,
        events[0],
        [tmp_path / f"sample-{i}.png" for i in range(1, 4)],
        ["PREFIX SECOND THIRD", "PREFIX SECOND THIRD BOUNDARY EVENT"],
        [0, 1, 1],
    )


def test_production_composes_measured_narration(tmp_path, render_capture):
    import cmath
    import math
    import struct
    import wave

    run, raw, _, beat, second, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {name}\n"
            for p, name in [
                (raw / "session-01.cast", "session-01.cast"),
                (raw / "timeline.jsonl", "timeline.jsonl"),
                (raw / "evidence.jsonl", "evidence.jsonl"),
                (manifest, "../manifest.json"),
            ]
        )
    )
    edl.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed": True,
                "beats": [
                    {**beat, "narration": {"nonfactual": True, "text": "A phrase."}},
                    {**second, "narration": {"nonfactual": True, "text": "Next."}},
                ],
            }
        )
    )
    clip = tmp_path / "voice.wav"
    with wave.open(str(clip), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(
            b"".join(
                struct.pack("<h", int(4000 * math.sin(2 * math.pi * 440 * i / 24000)))
                for i in range(12000)
            )
        )
    second_clip = tmp_path / "next.wav"
    with wave.open(str(second_clip), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(
            b"".join(
                struct.pack("<h", int(4000 * math.sin(2 * math.pi * 880 * i / 24000)))
                for i in range(4800)
            )
        )
    contract = tmp_path / "speech.json"
    contract.write_text(
        json.dumps(
            {
                "version": 1,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {
                                "caption": "A phrase.",
                                "spoken": "A phrase.",
                                "clip": {"wav": clip.name},
                            }
                        ],
                    },
                    {
                        "id": "two",
                        "phrases": [
                            {
                                "caption": "Next.",
                                "spoken": "Next.",
                                "clip": {"wav": second_clip.name},
                            }
                        ],
                    },
                ],
            }
        )
    )

    def command(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True
        )

    result = command("edit", edl, "--run-dir", run)
    assert result.returncode == 0, result.stdout + result.stderr
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "narrate", contract.name, "--run-dir", run.name],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    audio_outputs = []
    for action in ("inspect", "export"):
        output = tmp_path / f"{action}.mp4"
        result = command(
            action,
            "--run-dir",
            run,
            "--output",
            output,
            "--agg",
            AGG,
            *(["--privacy-reviewed"] if action == "export" else []),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        streams = json.loads(
            subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)]
            )
        )["streams"]
        video = next(s for s in streams if s["codec_type"] == "video")
        audio = next(s for s in streams if s["codec_type"] == "audio")
        assert video["codec_name"] == "h264" and video["r_frame_rate"] == "30/1"
        assert audio["codec_name"] == "aac" and audio["sample_rate"] == "48000"
        assert abs(float(video["duration"]) - 1.4) < 0.1
        assert abs(float(audio["duration"]) - 1.4) < 0.1
        analysis = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-i",
                str(output),
                "-af",
                "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stderr
        levels = json.loads(analysis[analysis.rfind("{") : analysis.rfind("}") + 1])
        assert -17 <= float(levels["input_i"]) <= -15
        assert float(levels["input_tp"]) <= -1.5
        pcm = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(output),
                "-map",
                "0:a",
                "-f",
                "s16le",
                "-ac",
                "1",
                "-ar",
                "48000",
                "-",
            ]
        )
        audio_outputs.append(pcm)
        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        assert max(map(abs, samples[30000:45000])) < 50
        for window, expected in ((samples[:20000], 440), (samples[50000:56000], 880)):
            powers = {
                frequency: abs(
                    sum(
                        sample * cmath.exp(-2j * math.pi * frequency * i / 48000)
                        for i, sample in enumerate(window)
                    )
                )
                for frequency in (440, 880)
            }
            assert powers[expected] > 1000 * len(window)
            assert powers[expected] > 10 * powers[1320 - expected]
    assert audio_outputs[0] == audio_outputs[1]


def test_production_rejects_stale_narration_timing(tmp_path, render_capture):
    import wave

    run, raw, _, beat, _, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {name}\n"
            for p, name in [
                (raw / "session-01.cast", "session-01.cast"),
                (raw / "timeline.jsonl", "timeline.jsonl"),
                (raw / "evidence.jsonl", "evidence.jsonl"),
                (manifest, "../manifest.json"),
            ]
        )
    )
    edl.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed": True,
                "beats": [{**beat, "narration": {"nonfactual": True, "text": "Hello."}}],
            }
        )
    )
    clip = tmp_path / "voice.wav"

    def write_clip(frames):
        with wave.open(str(clip), "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\0\0" * frames)

    write_clip(12000)
    contract = tmp_path / "speech.json"
    contract.write_text(
        json.dumps(
            {
                "version": 1,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {"caption": "Hello.", "spoken": "Hello.", "clip": {"wav": str(clip)}}
                        ],
                    }
                ],
            }
        )
    )

    def command(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True
        )

    for args in [("edit", edl, "--run-dir", run), ("narrate", contract, "--run-dir", run)]:
        result = command(*args)
        assert result.returncode == 0, result.stdout + result.stderr
    write_clip(6000)
    output = tmp_path / "inspection.mp4"
    result = command("inspect", "--run-dir", run, "--output", output, "--agg", AGG)
    assert result.returncode != 0 and "narration timing mismatch" in result.stdout
    assert not output.exists()


@pytest.mark.parametrize("bad_stream", [None, "audio", "video"])
def test_production_checks_stream_durations_and_passes_loudness_measurements(
    tmp_path, render_capture, monkeypatch, bad_stream
):
    import struct
    import wave

    run, raw, _, _, _, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(manifest.read_bytes()).hexdigest()}  ../manifest.json"
            if line.endswith("../manifest.json")
            else line
            for line in sums.read_text().splitlines()
        )
        + "\n"
    )
    subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    clip = tmp_path / "voice.wav"
    with wave.open(str(clip), "wb") as wav:
        wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack("<h", 1000) * 4800)

    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import narration
    from render import render_recording

    monkeypatch.setattr(narration, "prepared_narration_clips", lambda run_dir, plan: [(clip, 0)])
    real_run = subprocess.run
    measurements = {
        "input_i": "-22.1",
        "input_tp": "-4.2",
        "input_lra": "3.3",
        "input_thresh": "-32.4",
        "target_offset": "0.5",
    }
    second_pass = []

    def run_process(args, **kwargs):
        if args[0] == "ffmpeg" and "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json" in args:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr=json.dumps(measurements))
        if args[0] == "ffmpeg" and "-af" in args:
            second_pass.append(args[args.index("-af") + 1])
        result = real_run(args, **kwargs)
        if args[0] == "ffprobe" and bad_stream:
            probe = json.loads(result.stdout)
            stream = next(s for s in probe["streams"] if s["codec_type"] == bad_stream)
            stream["duration"] = str(float(stream["duration"]) + 0.2)
            result.stdout = json.dumps(probe)
        return result

    monkeypatch.setattr(subprocess, "run", run_process)
    output = tmp_path / "production.mp4"
    if bad_stream:
        with pytest.raises(
            ValueError, match=f"{bad_stream} duration does not match planned timeline"
        ):
            render_recording(run, output, AGG, production=True, privacy_reviewed=True)
        assert not output.exists()
    else:
        render_recording(run, output, AGG, production=True, privacy_reviewed=True)
        assert output.exists()
    assert second_pass == [
        "loudnorm=I=-16:TP=-1.5:LRA=11:measured_I=-22.1:measured_TP=-4.2"
        ":measured_LRA=3.3:measured_thresh=-32.4:offset=0.5:linear=true"
    ]


def test_rehearsal_renders_prepared_wav_audio(tmp_path, render_capture):
    import struct
    import wave

    run, _, _, beat, _, edl = render_capture
    edl.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed": True,
                "beats": [{**beat, "narration": {"nonfactual": True, "text": "Hello."}}],
            }
        )
    )
    with wave.open(str(tmp_path / "voice.wav"), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(
            b"".join(struct.pack("<h", 4000 if i % 40 < 20 else -4000) for i in range(12000))
        )
    contract = tmp_path / "narration.json"
    contract.write_text(
        json.dumps(
            {
                "version": 1,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {"caption": "Hello.", "spoken": "Hello.", "clip": {"wav": "voice.wav"}}
                        ],
                    }
                ],
            }
        )
    )
    for args in [
        ("edit", edl),
        ("narrate", contract),
        ("render", "--output", tmp_path / "preview.mp4", "--agg", AGG),
    ]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args), "--run-dir", str(run)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    audio = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(tmp_path / "preview.mp4"),
            "-map",
            "0:a",
            "-f",
            "s16le",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    assert max(abs(x[0]) for x in struct.iter_unpack("<h", audio)) > 100


def test_export_rejects_private_capture_without_linking_output(tmp_path, render_capture):
    run, raw, events, beat, second, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    events[1][2] = "Contact person@example.org"
    (raw / "session-01.cast").write_text("\n".join(map(json.dumps, events)) + "\n")
    files = [raw / "session-01.cast", raw / "timeline.jsonl", raw / "evidence.jsonl", manifest]
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {'../manifest.json' if p == manifest else p.name}\n"
            for p in files
        )
    )
    edit = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert edit.returncode == 0, edit.stdout + edit.stderr
    output = tmp_path / "production.mp4"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "export",
            "--run-dir",
            str(run),
            "--output",
            str(output),
            "--agg",
            str(AGG),
            "--privacy-reviewed",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "privacy scan found" in result.stdout
    assert "person@example.org" not in result.stdout + result.stderr
    assert not output.exists()


@pytest.mark.parametrize("ocr_result", ["clean", "unavailable", "private"])
def test_export_privacy_scan_gate(tmp_path, render_capture, ocr_result):
    run, raw, events, beat, second, edl = render_capture
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live", "label": None})
    )
    sums = raw / "sha256sums.txt"
    sums.write_text(
        "\n".join(
            f"{hashlib.sha256(manifest.read_bytes()).hexdigest()}  ../manifest.json"
            if line.endswith("../manifest.json")
            else line
            for line in sums.read_text().splitlines()
        )
        + "\n"
    )
    edit = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert edit.returncode == 0, edit.stdout + edit.stderr
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "ocr-called"
    scanner = bin_dir / "tesseract"
    scanner.write_text(
        f"#!/bin/sh\necho called >> '{marker}'\n"
        + ("echo 'password=hunter22'\n" if ocr_result == "private" else "")
        + f"exit {1 if ocr_result == 'unavailable' else 0}\n"
    )
    scanner.chmod(0o755)
    output = tmp_path / "production.mp4"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "export",
            "--run-dir",
            str(run),
            "--output",
            str(output),
            "--agg",
            str(AGG),
            "--privacy-reviewed",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert marker.exists(), result.stdout + result.stderr
    if ocr_result == "clean":
        assert result.returncode == 0, result.stdout + result.stderr
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert [stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]] == [
            "video",
            "audio",
        ]
    else:
        assert result.returncode != 0
        assert (
            f"privacy scan {'unavailable' if ocr_result == 'unavailable' else 'found'}"
            in result.stdout
        )
        assert "hunter22" not in result.stdout + result.stderr
        assert not output.exists()
