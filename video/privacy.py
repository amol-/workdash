"""Supplementary offline privacy checks for production export."""

import json
import re
import subprocess
import tempfile
from pathlib import Path

# Indicators deliberately err on the side of requiring another human review.
_INDICATORS = re.compile(
    r"(?i)(?:[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[a-z0-9]{20,}\b|"
    r"\bgithub_pat_[a-z0-9_]{20,}\b|\bAKIA[0-9A-Z]{16}\b|"
    r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|"
    r"\b(?:password|passwd|secret|api[_ -]?key|access[_ -]?token)[\"']?\s*[:=]\s*[\"']?[^\s\"',}]{4,}|"
    r"https?://(?:localhost|127\.0\.0\.1|[^/\s]+\.(?:local|internal|corp))(?::\d+)?(?:/[^\s\"']*)?|"
    r"\b\d{3}-\d{2}-\d{4}\b|\b(?:\d[ -]*?){13,19}\b)"
)


def scan_privacy(run_dir, video, temp_dir):
    """Reject findings in raw journals, decoded JSON strings, or any composed frame."""

    def check(text):
        if _INDICATORS.search(text):
            raise ValueError("privacy scan found a possible secret or private information")

    def decoded(value):
        if isinstance(value, str):
            check(value)
        elif isinstance(value, list):
            for item in value:
                decoded(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                check(key)
                decoded(item)

    try:
        for name in ("session-01.cast", "timeline.jsonl", "evidence.jsonl"):
            text = (run_dir / "raw" / name).read_text()
            check(text)
            output = []
            for line in text.splitlines():
                value = json.loads(line)
                decoded(value)
                if (
                    name == "session-01.cast"
                    and isinstance(value, list)
                    and len(value) >= 3
                    and value[1] == "o"
                    and isinstance(value[2], str)
                ):
                    output.append(value[2])
            check("".join(output))
        with tempfile.TemporaryDirectory(dir=temp_dir) as directory:
            pattern = str(Path(directory) / "%08d.png")
            subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(video), "-vsync", "0", pattern],
                check=True,
                capture_output=True,
            )
            frames = sorted(Path(directory).glob("*.png"))
            if not frames:
                raise ValueError("privacy scan unavailable")
            for frame in frames:
                result = subprocess.run(
                    ["tesseract", str(frame), "stdout"], check=True, capture_output=True
                )
                check(result.stdout.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        raise ValueError("privacy scan unavailable") from exc
