import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video"))
from privacy import scan_privacy


def test_scans_raw_decoded_and_ocr_without_disclosing_findings(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    cast = raw / "session-01.cast"
    cast.write_text(json.dumps([0, "o", "safe"]) + "\n")
    (raw / "timeline.jsonl").write_text("{}\n")
    (raw / "evidence.jsonl").write_text("{}\n")
    video = tmp_path / "video.mp4"
    video.touch()

    def run(args, **kwargs):
        if args[0] == "ffmpeg":
            Path(args[-1].replace("%08d", "00000001")).touch()
            return type("Result", (), {"stdout": b""})()
        return type("Result", (), {"stdout": b"safe"})()

    with patch("privacy.subprocess.run", side_effect=run):
        scan_privacy(tmp_path, video, tmp_path)
        for path, text in ((cast, '"person@example.org"'), (cast, '"person\\u0040example.org"')):
            path.write_text(text + "\n")
            with pytest.raises(ValueError, match="privacy scan found") as exc:
                scan_privacy(tmp_path, video, tmp_path)
            assert "example.org" not in str(exc.value)
        cast.write_text('"safe"\n')
        with patch("privacy.subprocess.run", side_effect=FileNotFoundError):
            with pytest.raises(ValueError, match="privacy scan unavailable"):
                scan_privacy(tmp_path, video, tmp_path)


def test_split_terminal_output_blocks_scan(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "session-01.cast").write_text(
        "\n".join(
            json.dumps(event)
            for event in [{"version": 2}, [0, "o", "person@"], [1, "o", "example.org"]]
        )
        + "\n"
    )
    for name in ("timeline.jsonl", "evidence.jsonl"):
        (raw / name).write_text("{}\n")

    def run(args, **kwargs):
        if args[0] == "ffmpeg":
            Path(args[-1].replace("%08d", "00000001")).touch()
        return type("Result", (), {"stdout": b"safe"})()

    with patch("privacy.subprocess.run", side_effect=run):
        with pytest.raises(ValueError, match="privacy scan found") as exc:
            scan_privacy(tmp_path, tmp_path / "video.mp4", tmp_path)
        assert "example.org" not in str(exc.value)


def test_ocr_findings_and_failed_scanner_block_privacy_scan(tmp_path):
    import subprocess

    raw = tmp_path / "raw"
    raw.mkdir()
    for name in ("session-01.cast", "timeline.jsonl", "evidence.jsonl"):
        (raw / name).write_text("{}\n")
    video = tmp_path / "video.mp4"
    video.touch()

    def run(args, **kwargs):
        if args[0] == "ffmpeg":
            Path(args[-1].replace("%08d", "00000001")).touch()
            Path(args[-1].replace("%08d", "00000002")).touch()
            return subprocess.CompletedProcess(args, 0, stdout=b"")
        if "00000002" in args[1]:
            return subprocess.CompletedProcess(args, 0, stdout=b"password=hunter22")
        return subprocess.CompletedProcess(args, 0, stdout=b"safe")

    with patch("privacy.subprocess.run", side_effect=run):
        with pytest.raises(ValueError, match="privacy scan found") as exc:
            scan_privacy(tmp_path, video, tmp_path)
        assert "hunter22" not in str(exc.value)
    with patch("privacy.subprocess.run", side_effect=subprocess.CalledProcessError(1, "scanner")):
        with pytest.raises(ValueError, match="privacy scan unavailable"):
            scan_privacy(tmp_path, video, tmp_path)


def test_real_ocr_scans_composed_video(tmp_path):
    import shutil
    import subprocess

    from PIL import Image, ImageDraw, ImageFont

    if not shutil.which("tesseract") or not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg and tesseract required")
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
    if not font.is_file():
        pytest.skip("DejaVu Sans Mono system font required")
    raw = tmp_path / "raw"
    raw.mkdir()
    for name in ("session-01.cast", "timeline.jsonl", "evidence.jsonl"):
        (raw / name).write_text("{}\n")
    image = Image.new("RGB", (1000, 200), "white")
    ImageDraw.Draw(image).text(
        (20, 40),
        "Contact person@example.org",
        fill="black",
        font=ImageFont.truetype(str(font), 40),
    )
    image.save(tmp_path / "frame.png")
    video = tmp_path / "composed.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-loop",
            "1",
            "-i",
            str(tmp_path / "frame.png"),
            "-frames:v",
            "1",
            str(video),
        ],
        check=True,
        capture_output=True,
    )
    with pytest.raises(ValueError, match="privacy scan found"):
        scan_privacy(tmp_path, video, tmp_path)


@pytest.mark.parametrize("journal", ["timeline.jsonl", "evidence.jsonl"])
@pytest.mark.parametrize("escaped", [False, True])
def test_journal_private_text_blocks_scan(tmp_path, journal, escaped):
    raw = tmp_path / "raw"
    raw.mkdir()
    for name in ("session-01.cast", "timeline.jsonl", "evidence.jsonl"):
        (raw / name).write_text("{}\n")
    email = "person@example.org"
    encoded = json.dumps({"nested": [{"message": email}]})
    if escaped:
        encoded = encoded.replace("@", "\\u0040")
    (raw / journal).write_text(encoded + "\n")

    with pytest.raises(ValueError, match="privacy scan found") as exc:
        scan_privacy(tmp_path, tmp_path / "video.mp4", tmp_path)
    assert email not in str(exc.value)


@pytest.mark.parametrize(
    "text",
    [
        "person@example.org",
        "ghp_abcdefghijklmnopqrstuvwxyz123456",
        "github_pat_abcdefghijklmnopqrstuvwxyz123456",
        "AKIA1234567890ABCDEF",
        "-----BEGIN RSA PRIVATE KEY-----",
        "access_token=examplevalue",
        "https://service.internal/path",
        "123-45-6789",
        "4111 1111 1111 1111",
    ],
)
def test_documented_indicators_block_scan(tmp_path, text):
    raw = tmp_path / "raw"
    raw.mkdir()
    for name in ("session-01.cast", "timeline.jsonl", "evidence.jsonl"):
        (raw / name).write_text(
            json.dumps({"message": text if name == "evidence.jsonl" else "safe"}) + "\n"
        )

    with pytest.raises(ValueError, match="privacy scan found") as exc:
        scan_privacy(tmp_path, tmp_path / "video.mp4", tmp_path)
    assert text not in str(exc.value)


def test_malformed_journal_and_no_frames_fail_closed(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    for name in ("session-01.cast", "timeline.jsonl", "evidence.jsonl"):
        (raw / name).write_text("{}\n")
    journal = raw / "timeline.jsonl"
    journal.write_text('{"message":\n')
    with pytest.raises(ValueError, match="privacy scan unavailable"):
        scan_privacy(tmp_path, tmp_path / "video.mp4", tmp_path)

    journal.write_text('{"message": "safe"}\n')
    with patch("privacy.subprocess.run") as run:
        with pytest.raises(ValueError, match="privacy scan unavailable"):
            scan_privacy(tmp_path, tmp_path / "video.mp4", tmp_path)
    assert run.call_count == 1
