import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PIL")
from PIL import Image

SCRIPT = Path(__file__).resolve().parents[1] / "video/generate.py"


def test_private_review_uses_output_frames_and_sanitizes_summary(tmp_path):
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
