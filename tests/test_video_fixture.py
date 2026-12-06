"""Exercise the complete offline rehearsal using real capture and rendering tools."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGG = Path.home() / ".cache/workdash-site-capture/agg-1.5.0"


def test_offline_fixture_pipeline(tmp_path):
    if not all(shutil.which(x) for x in ("zellij", "ffmpeg", "ffprobe", "uv")) or not AGG.is_file():
        pytest.skip("rehearsal tools are not installed")
    run = tmp_path / "run"
    uv_log = tmp_path / "uv.jsonl"
    uv = tmp_path / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(uv_log)!r}, 'a') as log:\n"
        "    log.write(json.dumps({'args': sys.argv[1:], 'offline': os.getenv('UV_OFFLINE')}) + '\\n')\n"
        f"os.execv({shutil.which('uv')!r}, [{shutil.which('uv')!r}, *sys.argv[1:]])\n"
    )
    uv.chmod(0o755)
    env = {
        **os.environ,
        "UV_OFFLINE": "0",
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
    }
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "fixture",
            "--run-dir",
            str(run),
            "--agg",
            str(AGG),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    uv_calls = [json.loads(line) for line in uv_log.read_text().splitlines()]
    installs = [call for call in uv_calls if call["args"][:2] == ["pip", "install"]]
    assert len(installs) == 2
    assert all(call["offline"] == "1" for call in installs)
    qc = json.loads((run / "review/qc.json").read_text())
    assert qc["manual_review"] == {"privacy": "pending", "audiovisual": "pending"}
    assert qc["video_sha256"] == hashlib.sha256((run / "rehearsal.mp4").read_bytes()).hexdigest()
    assert qc["checks"]["decode"]["passed"]
    assert qc["checks"]["dimensions"]["passed"]
    assert "passed" in qc["checks"]["timing"]
    assert json.loads((run / "manifest.json").read_text())["mode"] == "rehearsal"
    assert "rehearsal" in (run / "edit/narration/captions.srt").read_text().lower()
    assert (run / "review/contact-sheet.jpg").is_file()
    video = run / "rehearsal.mp4"
    streams = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(video)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert {s["codec_type"] for s in json.loads(streams.stdout)["streams"]} == {"video", "audio"}
    audio = subprocess.run(
        ["ffmpeg", "-i", str(video), "-af", "volumedetect", "-f", "null", "-"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "max_volume: -inf" not in audio.stderr
    from PIL import Image, ImageDraw, ImageFont

    frame = tmp_path / "frame.png"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video), "-frames:v", "1", str(frame)], check=True
    )
    expected = Image.new("L", (200, 30))
    ImageDraw.Draw(expected).text(
        (4, 2), "TEST/REHEARSAL", font=ImageFont.load_default(size=18), fill=255
    )
    actual = Image.open(frame).convert("L")
    points = [(x, y) for y in range(30) for x in range(200) if expected.getpixel((x, y)) > 200]
    assert (
        max(
            sum(actual.getpixel((x + offset, y)) > 160 for x, y in points)
            for offset in range(actual.width - expected.width)
        )
        > len(points) * 0.65
    )
    rejected = subprocess.run(
        [
            sys.executable,
            str(ROOT / "video/generate.py"),
            "export",
            "--run-dir",
            str(run),
            "--output",
            str(tmp_path / "live.mp4"),
            "--agg",
            str(AGG),
            "--privacy-reviewed",
        ],
        capture_output=True,
        text=True,
    )
    assert rejected.returncode != 0
    assert "live capture" in rejected.stdout
    assert not (tmp_path / "live.mp4").exists()
