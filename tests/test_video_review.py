import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "video/generate.py"


def test_private_review_uses_output_frames_and_sanitizes_summary(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe required")
    run = tmp_path / "run"
    raw = run / "raw"
    raw.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "rehearsal"})
    )
    (raw / "session-01.cast").write_text(
        "\n".join(map(json.dumps, [{"version": 2}, [0, "m", "a"], [1, "m", "b"], [2, "m", "c"]]))
        + "\n"
    )
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 2, "kind": "capture_end"}) + "\n")
    (raw / "evidence.jsonl").write_text(
        json.dumps({"t": 0, "kind": "probe", "secret": "SENSITIVE-SECRET"}) + "\n"
    )
    paths = [
        raw / "session-01.cast",
        raw / "timeline.jsonl",
        raw / "evidence.jsonl",
        run / "manifest.json",
    ]
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {'../manifest.json' if p.parent == run else p.name}\n"
            for p in paths
        )
    )
    beat = {
        "id": "one",
        "source": "session-01",
        "in": {"marker": "a", "offset": 0},
        "out": {"marker": "b", "offset": 0},
        "speed": 2,
        "hold": 0,
        "narration": "",
        "evidence": [1],
        "preview": False,
    }
    edl = tmp_path / "edl.json"
    edl.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed": True,
                "beats": [
                    beat,
                    {
                        **beat,
                        "id": "two",
                        "speed": 1,
                        "in": {"marker": "b", "offset": 0},
                        "out": {"marker": "c", "offset": 0},
                    },
                ],
            }
        )
    )
    edit = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert edit.returncode == 0, edit.stdout
    video = tmp_path / "video.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=black:s=64x36:r=30:d=1.5",
            "-vf",
            ",".join(
                f"drawbox=color={color}:t=fill:enable='between(n,{first},{last})'"
                for color, first, last in [
                    ("red", 0, 4),
                    ("lime", 5, 9),
                    ("yellow", 10, 14),
                    ("blue", 15, 24),
                    ("magenta", 25, 34),
                    ("cyan", 35, 44),
                ]
            )
            + ",noise=alls=5:allf=t",
            "-c:v",
            "libx264",
            "-g",
            "10",
            str(video),
        ],
        check=True,
    )
    command = [sys.executable, str(SCRIPT), "review", "--run-dir", str(run), "--video", str(video)]
    mismatched = tmp_path / "mismatched.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video), "-r", "25", str(mismatched)],
        check=True,
    )
    rejected = subprocess.run(command[:-1] + [str(mismatched)], capture_output=True, text=True)
    assert rejected.returncode != 0
    assert "frame rate or duration" in rejected.stdout + rejected.stderr
    assert not (run / "review").exists()

    timeline = run / "edit/timeline.json"
    original_timeline = timeline.read_text()
    modified = json.loads(original_timeline)
    modified["beats"][0]["output_end"] += 0.1
    timeline.write_text(json.dumps(modified))
    rejected = subprocess.run(command, capture_output=True, text=True)
    assert rejected.returncode != 0
    assert "timing plan mismatch" in rejected.stdout + rejected.stderr
    assert not (run / "review").exists()
    timeline.write_text(original_timeline)

    tools = tmp_path / "tools"
    tools.mkdir()
    log = tmp_path / "ffmpeg.jsonl"
    wrapper = tools / "ffmpeg"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(log)!r}, 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        f"os.execv({shutil.which('ffmpeg')!r}, [{shutil.which('ffmpeg')!r}, *sys.argv[1:]])\n"
    )
    wrapper.chmod(0o755)
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(command, capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert all(call.index("-ss") < call.index("-i") for call in calls)
    assert any(float(call[call.index("-ss") + 1]) > 0 for call in calls)
    frames = run / "review/frames"
    for name, frame in [
        ("beat-001-start", 0),
        ("beat-001-middle", 7),
        ("beat-001-end", 14),
        ("beat-002-start", 15),
        ("beat-002-middle", 29),
        ("beat-002-end", 44),
    ]:
        reference = tmp_path / "reference.png"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(video),
                "-vf",
                f"select=eq(n\\,{frame})",
                "-frames:v",
                "1",
                "-y",
                str(reference),
            ],
            check=True,
        )
        with Image.open(reference) as expected, Image.open(frames / f"{name}.png") as actual:
            assert actual.tobytes() == expected.tobytes()
    for name, expected in [
        ("beat-001-start", (1, 0, 0)),
        ("beat-001-middle", (0, 1, 0)),
        ("beat-001-end", (1, 1, 0)),
        ("beat-002-start", (0, 0, 1)),
        ("beat-002-middle", (1, 0, 1)),
        ("beat-002-end", (0, 1, 1)),
        ("cut-001-before", (1, 1, 0)),
        ("cut-001-after", (0, 0, 1)),
    ]:
        with Image.open(frames / f"{name}.png") as image:
            pixel = image.convert("RGB").getpixel((10, 10))
            assert all(value > 200 if on else value < 30 for value, on in zip(pixel, expected))
    summary = (run / "review/evidence-summary.md").read_text()
    assert "SENSITIVE-SECRET" not in summary
    assert "privacy inspection" in summary
    assert "evidence lines: 1" in summary
    assert "0.500" in summary
    for number, color in [(1, (1, 0, 0)), (2, (1, 0, 1)), (3, (0, 0, 1))]:
        with Image.open(run / f"review/thumbnail-{number}.png") as image:
            assert image.size == (1280, 720)
            pixel = image.convert("RGB").getpixel((640, 360))
            assert all(value > 200 if on else value < 30 for value, on in zip(pixel, color))
    with Image.open(run / "review/contact-sheet.jpg") as sheet:
        red = sheet.convert("RGB").getpixel((10, 10))
        blue = sheet.convert("RGB").getpixel((10, 210))
        assert red[0] > 200 and red[2] < 30
        assert blue[2] > 200 and blue[0] < 30
    assert subprocess.run(command, capture_output=True).returncode != 0


@pytest.fixture
def edited_run(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe required")
    run = tmp_path / "run"
    raw = run / "raw"
    raw.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "rehearsal"})
    )
    (raw / "session-01.cast").write_text(
        "\n".join(map(json.dumps, [{"version": 2}, [0, "m", "a"], [2, "m", "b"]])) + "\n"
    )
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 2, "kind": "capture_end"}) + "\n")
    (raw / "evidence.jsonl").write_text("")
    paths = [
        raw / "session-01.cast",
        raw / "timeline.jsonl",
        raw / "evidence.jsonl",
        run / "manifest.json",
    ]
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {'../manifest.json' if p.parent == run else p.name}\n"
            for p in paths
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
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)], check=True
    )
    video = tmp_path / "video.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=1280x720:r=30:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(video),
        ],
        check=True,
    )
    return run, video


def test_quality_black_and_silence(edited_run, tmp_path):
    run, video = edited_run
    video = tmp_path / "black.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=black:s=64x36:r=30:d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(video),
        ],
        check=True,
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((run / "review/qc.json").read_text())
    assert report["version"] == 1
    assert report["manual_review"] == {"privacy": "pending", "audiovisual": "pending"}
    assert report["checks"]["decode"]["passed"]
    assert not report["checks"]["timing"]["passed"]
    assert report["checks"]["timing"]["planned_seconds"] == 2
    black = report["candidates"]["black"]
    silence = report["candidates"]["silence"]
    assert len(black) == 1
    assert [float(value) for value in black[0]] == pytest.approx([0, 29 / 30], abs=1 / 30)
    assert [float(value) for value in silence] == pytest.approx([0, 1], abs=0.03)
    assert report["failures"]

    original = (run / "review/qc.json").read_bytes()
    assert (
        subprocess.run(
            [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)],
            capture_output=True,
        ).returncode
        != 0
    )
    assert (run / "review/qc.json").read_bytes() == original
    assert (run / "review/qc.json").stat().st_mode & 0o777 == 0o600


def test_quality_measures_tone(edited_run):
    run, video = edited_run
    command = [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "privacy and audiovisual review remain required before release" in result.stdout
    report = json.loads((run / "review/qc.json").read_text())
    assert report["video_sha256"] == hashlib.sha256(video.read_bytes()).hexdigest()
    assert report["checks"]["decode"]["passed"]
    assert report["checks"]["timing"]["passed"]
    assert report["failures"] == []
    assert report["manual_review"] == {"privacy": "pending", "audiovisual": "pending"}
    assert not report["candidates"]["black"]
    assert report["candidates"]["clipping"] == pytest.approx(-16.1, abs=0.5)
    assert float(report["checks"]["loudness"]["input_tp"]) == pytest.approx(-16.1, abs=0.5)
    assert float(report["checks"]["loudness"]["input_i"]) == pytest.approx(-21.8, abs=0.5)


def test_quality_rejects_timestamp_gap(edited_run, tmp_path):
    run, video = edited_run
    gap = tmp_path / "gap.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(video),
            "-vf",
            "select='not(between(n,20,25))'",
            "-fps_mode",
            "vfr",
            "-c:v",
            "libx264",
            "-c:a",
            "copy",
            str(gap),
        ],
        check=True,
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(gap)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((run / "review/qc.json").read_text())
    timing = report["checks"]["timing"]
    assert report["checks"]["decode"]["passed"]
    assert timing["stream_seconds"]["video"] == pytest.approx(2, abs=0.1)
    assert timing["stream_seconds"]["audio"] == pytest.approx(2, abs=0.1)
    assert not timing["constant_30fps"]
    assert not timing["passed"]
    assert "Media timing does not match the edit" in report["failures"]


def test_quality_rejects_audio_timestamp_gap(edited_run, tmp_path):
    run, video = edited_run
    gap = tmp_path / "audio-gap.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(video),
            "-c",
            "copy",
            "-bsf:a",
            "noise=drop='between(pts*tb,0.7,1.2)'",
            str(gap),
        ],
        check=True,
    )
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_frames",
            "-show_entries",
            "frame=best_effort_timestamp_time,nb_samples",
            "-of",
            "json",
            str(gap),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    frames = json.loads(probe.stdout)["frames"]
    assert any(
        float(b["best_effort_timestamp_time"])
        - float(a["best_effort_timestamp_time"])
        - int(a["nb_samples"]) / 48000
        > 0.3
        for a, b in zip(frames, frames[1:], strict=False)
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(gap)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((run / "review/qc.json").read_text())
    assert report["checks"]["decode"]["passed"]
    assert report["checks"]["timing"]["stream_seconds"]["audio"] == pytest.approx(2, abs=0.1)
    assert not report["checks"]["timing"]["passed"]
    assert "Media timing does not match the edit" in report["failures"]


def test_quality_rejects_shifted_audio(edited_run, tmp_path):
    run, video = edited_run
    command = [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)]
    shifted = tmp_path / "shifted.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(video),
            "-itsoffset",
            "0.5",
            "-i",
            str(video),
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-c",
            "copy",
            str(shifted),
        ],
        check=True,
    )
    assert subprocess.run(command[:-1] + [str(shifted)], capture_output=True).returncode == 0
    report = json.loads((run / "review/qc.json").read_text())
    assert not report["checks"]["timing"]["passed"]
    assert "Media timing does not match the edit" in report["failures"]


def test_quality_rejects_tampered_edit_provenance(edited_run):
    run, video = edited_run
    timeline = run / "edit/timeline.json"
    tampered = json.loads(timeline.read_text())
    tampered["beats"][0]["output_end"] += 0.1
    timeline.write_text(json.dumps(tampered))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "provenance or timing plan mismatch" in result.stdout + result.stderr
    assert not (run / "review/qc.json").exists()


@pytest.mark.parametrize("kind", ["a", "v"])
def test_quality_rejects_extra_streams(edited_run, tmp_path, kind):
    run, video = edited_run
    command = [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)]
    extra = tmp_path / f"extra-{kind}.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(video),
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-map",
            f"0:{kind}",
            "-c",
            "copy",
            str(extra),
        ],
        check=True,
    )
    assert subprocess.run(command[:-1] + [str(extra)], capture_output=True).returncode == 0
    report = json.loads((run / "review/qc.json").read_text())
    assert not report["checks"]["timing"]["passed"]
    assert not report["checks"]["decode"]["passed"]
    assert "Extra audio or video streams are not supported" in report["failures"]


def test_quality_reports_invalid_video(edited_run):
    run, video = edited_run
    video.write_bytes(b"not a video")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((run / "review/qc.json").read_text())
    assert not report["checks"]["decode"]["passed"]
    assert not report["checks"]["timing"]["passed"]
    assert "Full decode failed" in report["failures"]


def test_quality_reports_probeable_damaged_video(edited_run):
    run, video = edited_run
    data = bytearray(video.read_bytes())
    start = data.index(b"mdat") + 4
    size = int.from_bytes(data[start - 8 : start - 4], "big") - 8
    data[start : start + size] = bytes(size)
    video.write_bytes(data)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", str(video)], capture_output=True
    )
    assert probe.returncode == 0
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((run / "review/qc.json").read_text())
    assert not report["checks"]["decode"]["passed"]
    assert "Full decode failed" in report["failures"]
    assert "Media probing failed" not in report["failures"]


@pytest.mark.parametrize("review_first", [True, False])
def test_review_and_quality_preserve_reports(edited_run, review_first):
    pytest.importorskip("PIL")
    run, video = edited_run
    review = [sys.executable, str(SCRIPT), "review", "--run-dir", str(run), "--video", str(video)]
    quality = [sys.executable, str(SCRIPT), "quality", "--run-dir", str(run), "--video", str(video)]
    first, second = (review, quality) if review_first else (quality, review)
    assert subprocess.run(first, capture_output=True).returncode == 0
    before = {
        p.relative_to(run): p.read_bytes() for p in (run / "review").rglob("*") if p.is_file()
    }
    assert subprocess.run(second, capture_output=True).returncode == 0
    assert all((run / path).read_bytes() == contents for path, contents in before.items())
