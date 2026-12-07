"""Exercise the complete offline rehearsal using real capture and rendering tools."""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGG = Path.home() / ".cache/workdash-site-capture/agg-1.5.0"


def load_video_generate():
    # Load under a unique name: tests/site/test_site.py caches site/generate.py
    # as sys.modules["generate"], which would shadow this import in a shared worker.
    spec = importlib.util.spec_from_file_location("video_generate", ROOT / "video/generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Single source of truth: the stage table in video/generate.py's fixture branch.
FIXTURE_STAGES = [
    command[0]
    for command in load_video_generate().fixture_commands(Path("root"), Path("run"), "agg")
]


def test_offline_fixture_pipeline(tmp_path):
    if not all(shutil.which(x) for x in ("zellij", "ffmpeg", "ffprobe", "uv")) or not AGG.is_file():
        pytest.skip("rehearsal tools are not installed")
    run = tmp_path / "run"
    uv_log = tmp_path / "uv.jsonl"
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "uv").symlink_to(
        Path(
            os.environ.get("UV_CACHE_DIR")
            or Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "uv"
        )
    )
    uv = tmp_path / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(uv_log)!r}, 'a') as log:\n"
        "    log.write(json.dumps({'args': sys.argv[1:], 'offline': os.getenv('UV_OFFLINE'), "
        "'cache': os.getenv('UV_CACHE_DIR'), 'xdg': os.getenv('XDG_CACHE_HOME')}) + '\\n')\n"
        f"os.execv({shutil.which('uv')!r}, [{shutil.which('uv')!r}, *sys.argv[1:]])\n"
    )
    uv.chmod(0o755)
    env = {
        **os.environ,
        "UV_OFFLINE": "0",
        "XDG_CACHE_HOME": str(cache),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
    }
    env.pop("UV_CACHE_DIR", None)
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
    assert all(
        call["cache"] == str(cache / "uv") and call["xdg"] != str(cache) for call in installs
    )
    qc = json.loads((run / "review/qc.json").read_text())
    assert qc["manual_review"] == {"privacy": "pending", "audiovisual": "pending"}
    assert qc["video_sha256"] == hashlib.sha256((run / "rehearsal.mp4").read_bytes()).hexdigest()
    assert qc["checks"]["decode"]["passed"]
    assert qc["checks"]["dimensions"]["passed"]
    assert "passed" in qc["checks"]["timing"]
    assert json.loads((run / "manifest.json").read_text())["mode"] == "rehearsal"
    captions = (run / "edit/narration/captions.srt").read_text()
    match = re.fullmatch(
        r"1\n00:00:(\d\d),(\d{3}) --> 00:00:(\d\d),(\d{3})\n([^\n]+)\n",
        captions,
    )
    assert match, captions
    start, end = int(match[1]) + int(match[2]) / 1000, int(match[3]) + int(match[4]) / 1000
    edl = json.loads((run / "edit/edl.json").read_text())
    assert match[5] == edl["beats"][0]["narration"]["text"]
    summary = (run / "review/evidence-summary.md").read_text()
    reviewed = re.search(r"Beat 1: ([\d.]+)–([\d.]+)s", summary)
    assert reviewed, summary
    assert float(reviewed[1]) <= start < end <= float(reviewed[2])
    with wave.open(str(ROOT / "video/fixtures/rehearsal.wav"), "rb") as clip:
        duration = clip.getnframes() / clip.getframerate()
    assert start == pytest.approx(0, abs=0.001)
    assert end - start == pytest.approx(duration, abs=0.001)
    assert (run / "review/contact-sheet.jpg").is_file()
    video = run / "rehearsal.mp4"
    streams = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(video)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert {s["codec_type"] for s in json.loads(streams.stdout)["streams"]} == {"video", "audio"}
    decoded = []
    for source in (ROOT / "video/fixtures/rehearsal.wav", video):
        pcm = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(source),
                "-ac",
                "1",
                "-ar",
                "22050",
                "-f",
                "s16le",
                "-",
            ]
        )
        decoded.append([sample[0] for sample in struct.iter_unpack("<h", pcm)])
    original, rendered = decoded
    excerpt = rendered[round(start * 22050) : round(start * 22050) + len(original)]
    assert len(excerpt) == len(original)
    correlation = (
        sum(a * b for a, b in zip(original, excerpt, strict=True))
        / (sum(a * a for a in original) * sum(b * b for b in excerpt)) ** 0.5
    )
    assert correlation > 0.9
    outside = (
        rendered[: max(0, round((start - 0.05) * 22050))] + rendered[round((end + 0.05) * 22050) :]
    )
    assert sum(sample * sample for sample in outside) < 0.01 * sum(b * b for b in excerpt)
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


@pytest.mark.parametrize(
    "xdg,uv_cache,expected",
    [
        ("/custom/cache", None, "/custom/cache/uv"),
        ("/custom/cache", "/explicit/uv", "/explicit/uv"),
        (None, None, None),
    ],
)
def test_fixture_preserves_uv_cache_for_isolated_capture(
    tmp_path, monkeypatch, xdg, uv_cache, expected
):
    generate = load_video_generate()

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for key, value in (("XDG_CACHE_HOME", xdg), ("UV_CACHE_DIR", uv_cache)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    calls = []

    def run(command, *, env):
        calls.append((command, env.copy()))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(generate.subprocess, "run", run)
    monkeypatch.setattr(
        sys, "argv", ["generate.py", "fixture", "--run-dir", str(tmp_path / "run"), "--agg", "agg"]
    )
    assert generate.main() == 0
    assert calls[0][0][2] == "capture"
    for _, env in calls:
        assert env["UV_CACHE_DIR"] == (expected or str(tmp_path / "home/.cache/uv"))
        assert env["UV_OFFLINE"] == "1"


@pytest.mark.parametrize("failed", range(len(FIXTURE_STAGES)))
def test_fixture_stops_after_failed_stage(tmp_path, monkeypatch, failed):
    generate = load_video_generate()

    stages = FIXTURE_STAGES
    calls = []

    def run(command, *, env):
        calls.append(command[2])
        return subprocess.CompletedProcess(command, 7 if command[2] == stages[failed] else 0)

    monkeypatch.setattr(generate.subprocess, "run", run)
    monkeypatch.setattr(
        sys, "argv", ["generate.py", "fixture", "--run-dir", str(tmp_path / "run"), "--agg", "agg"]
    )
    assert generate.main() == 7
    assert calls == stages[: failed + 1]
