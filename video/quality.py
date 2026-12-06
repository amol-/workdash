"""Measure an edited video's quality without approving it for release."""

import hashlib
import json
import os
import re
import subprocess
from fractions import Fraction

from editor import validated_edit_plan


def measure_quality(run_dir, video):
    plan, _, timing = validated_edit_plan(run_dir, run_dir / "edit/edl.json", precise_timing=True)
    if json.loads((run_dir / "edit/timeline.json").read_text()) != plan:
        raise ValueError("edit provenance or timing plan mismatch")
    destination = run_dir / "review" / "qc.json"
    if destination.exists():
        raise ValueError("quality report already exists")
    planned = float(timing[-1]["output_end"])
    with video.open("rb") as source:
        video_hash = hashlib.file_digest(source, "sha256").hexdigest()
    report = {
        "version": 1,
        "video_sha256": video_hash,
        "edl_sha256": plan["edl_sha256"],
        "manual_review": {"privacy": "pending", "audiovisual": "pending"},
        "checks": {},
        "candidates": {"black": [], "silence": [], "clipping": None},
        "failures": [],
    }
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_frames",
            "-show_entries",
            "stream=codec_type,start_time,duration,avg_frame_rate,sample_rate,width,height:frame=media_type,best_effort_timestamp_time,nb_samples",
            "-of",
            "json",
            str(video),
        ],
        capture_output=True,
        text=True,
    )
    decode = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(video),
            "-map",
            "0:v?",
            "-map",
            "0:a?",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    report["checks"]["decode"] = {"passed": decode.returncode == 0}
    if decode.returncode:
        report["failures"].append("Full decode failed")
    if probe.returncode:
        report["failures"].append("Media probing failed")
        report["checks"]["timing"] = {"passed": False, "planned_seconds": planned}
        report["checks"]["dimensions"] = {"passed": False, "width": 0, "height": 0}
    else:
        data = json.loads(probe.stdout)
        media_streams = [
            s for s in data.get("streams", []) if s["codec_type"] in ("video", "audio")
        ]
        streams = {s["codec_type"]: s for s in media_streams}
        extra_streams = len(media_streams) != len(streams)
        width = int(streams.get("video", {}).get("width", 0))
        height = int(streams.get("video", {}).get("height", 0))
        dimensions_passed = (width, height) in ((1280, 720), (1920, 1080))
        report["checks"]["dimensions"] = {
            "passed": dimensions_passed,
            "width": width,
            "height": height,
        }
        if not dimensions_passed:
            report["failures"].append("Video dimensions do not match a rendered edit")
        if extra_streams:
            report["checks"]["decode"]["passed"] = False
            report["failures"].append("Extra audio or video streams are not supported")
        frames = [
            float(f["best_effort_timestamp_time"])
            for f in data.get("frames", [])
            if f["media_type"] == "video" and "best_effort_timestamp_time" in f
        ]
        durations = {
            kind: float(stream["duration"])
            for kind, stream in streams.items()
            if "duration" in stream
        }
        starts = {
            kind: float(stream["start_time"])
            for kind, stream in streams.items()
            if "start_time" in stream
        }
        rate = streams.get("video", {}).get("avg_frame_rate", "0/1")
        constant = len(frames) > 0 and all(
            abs((b - a) - 1 / 30) < 0.001 for a, b in zip(frames, frames[1:], strict=False)
        )
        audio_frames = [f for f in data.get("frames", []) if f["media_type"] == "audio"]
        sample_rate = int(streams.get("audio", {}).get("sample_rate", 0))
        audio_continuous = (
            sample_rate > 0
            and bool(audio_frames)
            and all(
                "best_effort_timestamp_time" in frame and "nb_samples" in frame
                for frame in audio_frames
            )
            and all(
                abs(
                    float(b["best_effort_timestamp_time"])
                    - float(a["best_effort_timestamp_time"])
                    - int(a["nb_samples"]) / sample_rate
                )
                < 0.001
                for a, b in zip(audio_frames, audio_frames[1:], strict=False)
            )
        )
        passed = (
            not extra_streams
            and audio_continuous
            and set(durations) == {"video", "audio"}
            and set(starts) == {"video", "audio"}
            and all(
                abs(starts[kind]) <= 0.1 and abs(starts[kind] + d - planned) <= 0.1
                for kind, d in durations.items()
            )
            and Fraction(rate) == 30
            and constant
            and abs(frames[0]) < 0.001
        )
        report["checks"]["timing"] = {
            "passed": passed,
            "planned_seconds": planned,
            "stream_seconds": durations,
            "stream_start_seconds": starts,
            "video_frame_rate": rate,
            "constant_30fps": constant,
            "video_frames": len(frames),
        }
        if not passed:
            report["failures"].append("Media timing does not match the edit")
        for kind, filter_name, pattern in (
            ("black", "blackdetect=d=0.1:pix_th=0.10", r"black_start:([\d.]+) black_end:([\d.]+)"),
            ("silence", "silencedetect=n=-50dB:d=0.1", r"silence_(?:start|end):\s*([\d.]+)"),
            ("clipping", "volumedetect", r"max_volume:\s*(-?[\d.]+) dB"),
        ):
            media = "v" if kind == "black" else "a"
            if extra_streams or ("video" if media == "v" else "audio") not in streams:
                continue
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-i",
                    str(video),
                    f"-{media}f",
                    filter_name,
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
            )
            if result.returncode:
                report["failures"].append(f"{kind} measurement failed")
            else:
                matches = re.findall(pattern, result.stderr)
                report["candidates"][kind] = (
                    float(matches[-1]) if kind == "clipping" and matches else matches
                )
        if not extra_streams and "audio" in streams:
            loudness = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-i",
                    str(video),
                    "-af",
                    "loudnorm=I=-16:TP=-1.5:print_format=json",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
            )
            match = re.search(r'{\s*"input_i".*?}', loudness.stderr, re.DOTALL)
            if loudness.returncode or not match:
                report["failures"].append("Loudness measurement failed")
            else:
                measured = json.loads(match.group())
                report["checks"]["loudness"] = {
                    key: measured[key] for key in ("input_i", "input_tp", "input_lra")
                }
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    with os.fdopen(
        os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as output:
        json.dump(report, output, indent=2)
        output.write("\n")
