"""Auto-generate one pytest test per scenario under ``features/``.

Every ``Scenario`` in every ``.feature`` file becomes a pytest test via
``pytest_bdd.scenarios``. Tests whose steps are not yet implemented fail
with ``StepDefinitionNotFoundError`` — the intended signal to drive
implementation from the spec.
"""

from __future__ import annotations

from pathlib import Path

from pytest_bdd import given, scenarios, then, when

scenarios(str(Path(__file__).resolve().parents[2] / "features"))


@given("I am on the Workdash homepage", target_fixture="website_homepage")
def website_homepage():
    site = Path(__file__).resolve().parents[2] / "site"
    return site, (site / "index.html").read_text()


@when("I follow the link to Why Workdash", target_fixture="website_article")
def website_article(website_homepage):
    site, homepage = website_homepage
    filename = "news-2026-12-09-why-workdash.html"
    assert f'href="{filename}"' in homepage
    return (site / filename).read_text()


@then("I can read about the work-centric workflow and its limits")
def article_explains_workflow(website_article):
    assert "The work is the thing worth organizing" in website_article
    assert "not security sandboxes" in website_article


@then("I can play the embedded demonstration directly or open it on YouTube")
def article_has_demo(website_article):
    assert 'src="https://www.youtube-nocookie.com/embed/rKMsjjO_gmg"' in website_article
    assert 'href="https://www.youtube.com/watch?v=rKMsjjO_gmg"' in website_article


@given('a reviewed video edit with narration "Echo"', target_fixture="video_run")
def video_run(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from test_video_narration import _build_run

    return _build_run(tmp_path, narration_text="Echo")


@given('a narration phrase with caption "Echo" and phonetic spoken input "ˈɛkoʊ"')
def phonetic_phrase(tmp_path):
    import json

    (tmp_path / "narration.json").write_text(
        json.dumps(
            {
                "version": 1,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {
                                "caption": "Echo",
                                "spoken": "ˈɛkoʊ",
                                "clip": {
                                    "kokoro": {"voice": "af_heart", "speed": 1, "is_phonemes": True}
                                },
                            }
                        ],
                    }
                ],
            }
        )
    )


@when("the director prepares offline narration")
def prepare_narration(video_run, tmp_path, monkeypatch):
    import sys
    from unittest.mock import MagicMock

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "video"))
    import narration

    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / narration.KOKORO_MODEL_FILE).touch()
    (cache / narration.KOKORO_VOICES_FILE).touch()
    engine = MagicMock()
    engine.create.side_effect = lambda spoken, voice, speed, is_phonemes: (
        [0.5, -0.5] if spoken == "ˈɛkoʊ" and is_phonemes else [0.0, 0.0],
        1000,
    )
    monkeypatch.setattr(narration.importlib.metadata, "version", lambda _: "0.4.9")
    monkeypatch.setitem(
        sys.modules, "kokoro_onnx", MagicMock(Kokoro=MagicMock(return_value=engine))
    )
    narration.narrate_recording(video_run, tmp_path / "narration.json", cache_dir=cache)


@then("the speech uses the supplied phonetic pronunciation")
def phonetic_speech(video_run):
    import json
    import struct
    import wave

    phrases = json.loads((video_run / "edit/narration/phrases.json").read_text())
    clip = phrases["beats"][0]["phrases"][0]["clip"]
    with wave.open(clip, "rb") as audio:
        assert struct.unpack("<2h", audio.readframes(2)) == (16384, -16384)


@then('the caption remains "Echo"')
def caption_unchanged(video_run):
    assert (video_run / "edit/narration/captions.srt").read_text().endswith("Echo\n")


@given("a reviewed video edit with a rendered video", target_fixture="review_run")
def review_run(tmp_path):
    return _build_review_run(tmp_path)


def _build_review_run(tmp_path, *, size="1280x720", rate=30, duration=1.5):
    import hashlib
    import json
    import shutil
    import subprocess
    import sys

    import pytest

    pytest.importorskip("PIL")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe required")
    script = Path(__file__).resolve().parents[2] / "video/generate.py"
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
        "narration": {"nonfactual": True, "text": "PRIVATE SECRET"},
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
        [sys.executable, str(script), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert edit.returncode == 0, edit.stdout + edit.stderr
    video = tmp_path / "video.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s={size}:r={rate}:d={duration}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={duration}",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-shortest",
            str(video),
        ],
        check=True,
    )
    return run, video


@when("the director generates private review evidence and measures quality")
def build_review_package(review_run):
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[2] / "video/generate.py"
    run, video = review_run
    for action in ("review", "quality"):
        result = subprocess.run(
            [sys.executable, str(script), action, "--run-dir", str(run), "--video", str(video)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr


@then(
    "the review directory holds beat frames, cut frames, a contact sheet and real-frame thumbnails"
)
def review_package_contents(review_run, tmp_path):
    import subprocess

    from PIL import Image

    run, video = review_run
    review = run / "review"
    frames = {frame.stem: frame for frame in (review / "frames").glob("*.png")}
    # Frame indices follow from the fixture EDL: beat one spans output 0-0.5s
    # at 30 fps (frames 0-14), beat two spans 0.5-1.5s (frames 15-44).
    expected = {
        "beat-001-start": 0,
        "beat-001-middle": 7,
        "beat-001-end": 14,
        "beat-002-start": 15,
        "beat-002-middle": 29,
        "beat-002-end": 44,
        "cut-001-before": 14,
        "cut-001-after": 15,
    }
    assert set(frames) == set(expected)
    contents = {}
    for name, frame_number in expected.items():
        reference = tmp_path / f"expected-{name}.png"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(video),
                "-vf",
                f"select=eq(n\\,{frame_number})",
                "-frames:v",
                "1",
                str(reference),
            ],
            check=True,
            capture_output=True,
        )
        with Image.open(reference) as expected_image, Image.open(frames[name]) as frame:
            assert frame.size == expected_image.size
            contents[name] = frame.convert("RGB").tobytes()
            assert contents[name] == expected_image.convert("RGB").tobytes()
    assert len(set(contents.values())) > 1
    with Image.open(review / "contact-sheet.jpg") as sheet:
        sheet.verify()
    thumbnails = {1: "beat-001-start", 2: "beat-002-middle", 3: "cut-001-after"}
    for number, name in thumbnails.items():
        thumbnail = review / f"thumbnail-{number}.png"
        assert thumbnail.is_file()
        with Image.open(thumbnail) as image:
            assert image.size == (1280, 720)
            assert image.convert("RGB").tobytes() == _thumbnail_bytes(frames[name])


def _thumbnail_bytes(frame):
    from PIL import Image, ImageOps

    with Image.open(frame) as image:
        contained = ImageOps.contain(image.convert("RGB"), (1280, 720))
        canvas = Image.new("RGB", (1280, 720), "black")
        canvas.paste(contained, ((1280 - contained.width) // 2, (720 - contained.height) // 2))
        return canvas.tobytes()


@then("the quality report records measured checks and keeps manual review pending")
def review_report_status(review_run):
    import hashlib
    import json
    import math

    import pytest

    run, video = review_run
    report = json.loads((run / "review/qc.json").read_text())
    assert report["version"] == 1
    assert report["failures"] == []
    assert report["checks"]["decode"]["passed"] is True
    timing = report["checks"]["timing"]
    assert timing["passed"] is True
    assert timing["planned_seconds"] == 1.5
    assert timing["stream_seconds"]["video"] == pytest.approx(1.5, abs=0.1)
    assert timing["stream_seconds"]["audio"] == pytest.approx(1.5, abs=0.1)
    assert timing["stream_start_seconds"]["video"] == pytest.approx(0, abs=0.1)
    assert timing["stream_start_seconds"]["audio"] == pytest.approx(0, abs=0.1)
    assert timing["video_frame_rate"] == "30/1"
    assert timing["constant_30fps"] is True
    assert report["checks"]["dimensions"] == {"passed": True, "width": 1280, "height": 720}
    loudness = report["checks"]["loudness"]
    assert set(loudness) == {"input_i", "input_tp", "input_lra"}
    assert all(math.isfinite(float(value)) for value in loudness.values())
    assert report["candidates"]["black"] == []
    assert report["candidates"]["silence"] == []
    assert float(report["candidates"]["clipping"]) <= 0
    assert report["video_sha256"] == hashlib.sha256(video.read_bytes()).hexdigest()
    assert report["manual_review"] == {"privacy": "pending", "audiovisual": "pending"}


@then("the review package is private and cannot be overwritten")
def review_package_is_private(review_run):
    import stat
    import subprocess
    import sys

    run, video = review_run
    assert stat.S_IMODE((run / "review").stat().st_mode) == 0o700
    assert stat.S_IMODE((run / "review/qc.json").stat().st_mode) == 0o600
    script = Path(__file__).resolve().parents[2] / "video/generate.py"
    for action in ("review", "quality"):
        result = subprocess.run(
            [sys.executable, str(script), action, "--run-dir", str(run), "--video", str(video)],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0


@then("the sanitized evidence summary omits private evidence content")
def review_summary_is_sanitized(review_run):
    run, _ = review_run
    summary = (run / "review/evidence-summary.md").read_text()
    assert "PRIVATE SECRET" not in summary
    assert "SENSITIVE-SECRET" not in summary


@given("a reviewed video edit with a mismatched rendered video", target_fixture="mismatched_run")
def mismatched_run(tmp_path):
    return _build_review_run(tmp_path, rate=25)


@given(
    "a reviewed video edit with a wrong-duration rendered video", target_fixture="mismatched_run"
)
def wrong_duration_run(tmp_path):
    return _build_review_run(tmp_path, duration=1.0)


@given(
    "a reviewed video edit with a wrong-resolution rendered video", target_fixture="mismatched_run"
)
def wrong_resolution_run(tmp_path):
    return _build_review_run(tmp_path, size="128x72")


@when("the director measures quality of the mismatched video")
def measure_mismatched_quality(mismatched_run):
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[2] / "video/generate.py"
    run, video = mismatched_run
    result = subprocess.run(
        [sys.executable, str(script), "quality", "--run-dir", str(run), "--video", str(video)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@then("the quality report records failures and marks the timing check failed")
def mismatched_report_status(mismatched_run):
    import json

    run, _ = mismatched_run
    report = json.loads((run / "review/qc.json").read_text())
    assert report["failures"] != []
    assert report["checks"]["timing"]["passed"] is False
    assert report["checks"]["decode"]["passed"] is True
    assert report["checks"]["dimensions"]["passed"] is True


@then("the timing report records the mismatched frame rate")
def mismatched_report_frame_rate(mismatched_run):
    import json

    run, _ = mismatched_run
    timing = json.loads((run / "review/qc.json").read_text())["checks"]["timing"]
    assert timing["video_frame_rate"] == "25/1"
    assert timing["constant_30fps"] is False


@then("the timing report records the planned and measured durations")
def mismatched_report_durations(mismatched_run):
    import json

    import pytest

    run, _ = mismatched_run
    timing = json.loads((run / "review/qc.json").read_text())["checks"]["timing"]
    assert timing["planned_seconds"] == 1.5
    assert timing["stream_seconds"]["video"] == pytest.approx(1.0, abs=0.1)
    assert timing["video_frame_rate"] == "30/1"


@then("the quality report records failures and marks the dimensions check failed")
def mismatched_report_dimensions(mismatched_run):
    import json

    run, _ = mismatched_run
    report = json.loads((run / "review/qc.json").read_text())
    assert report["checks"]["timing"]["passed"] is True
    assert report["checks"]["dimensions"] == {"passed": False, "width": 128, "height": 72}
    assert "Video dimensions do not match a rendered edit" in report["failures"]
