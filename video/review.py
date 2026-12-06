"""Generate private visual review material from an edited video."""

import json
import math
import subprocess
import tempfile
from pathlib import Path

from editor import validated_edit_plan
from PIL import Image, ImageDraw, ImageOps


def review_recording(run_dir, video):
    plan, _, timing = validated_edit_plan(run_dir, run_dir / "edit/edl.json", precise_timing=True)
    if json.loads((run_dir / "edit/timeline.json").read_text()) != plan:
        raise ValueError("edit provenance or timing plan mismatch")
    destination = run_dir / "review"
    if destination.exists() and any(p.name != "qc.json" for p in destination.iterdir()):
        raise ValueError("review output already exists")
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=avg_frame_rate,nb_read_frames",
            "-of",
            "json",
            str(video),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    count = math.ceil(timing[-1]["output_end"] * 30)
    if stream["avg_frame_rate"] != "30/1" or int(stream["nb_read_frames"]) != count:
        raise ValueError("video frame rate or duration does not match edit")
    samples = []
    for index, beat in enumerate(timing):
        first = math.ceil(beat["output_start"] * 30)
        last = math.ceil(beat["output_end"] * 30) - 1
        if first > last:
            raise ValueError("beat has no 30 fps sample")
        for name, frame in (("start", first), ("middle", (first + last) // 2), ("end", last)):
            samples.append((f"beat-{index + 1:03d}-{name}", frame))
        if index:
            samples.extend(
                ((f"cut-{index:03d}-before", first - 1), (f"cut-{index:03d}-after", first))
            )
    with tempfile.TemporaryDirectory(dir=run_dir, prefix=".review-") as temp:
        root = Path(temp)
        frames = root / "frames"
        frames.mkdir()
        for name, frame in samples:
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-ss",
                    f"{frame * 1_000_000 // 30 / 1_000_000:.6f}",
                    "-i",
                    str(video),
                    "-frames:v",
                    "1",
                    str(frames / f"{name}.png"),
                ],
                check=True,
                capture_output=True,
            )
        sheet = Image.new("RGB", (960, math.ceil(len(samples) / 3) * 200), "#202020")
        draw = ImageDraw.Draw(sheet)
        for i, (name, frame) in enumerate(samples):
            with Image.open(frames / f"{name}.png") as image:
                image.thumbnail((312, 170))
                x, y = (i % 3) * 320, (i // 3) * 200
                sheet.paste(image, (x, y))
                draw.text((x, y + 174), f"{name}  {frame / 30:.3f}s", fill="white")
        sheet.save(root / "contact-sheet.jpg")
        for i, (name, _) in enumerate((samples[0], samples[len(samples) // 2], samples[-1]), 1):
            with Image.open(frames / f"{name}.png") as image:
                image = ImageOps.contain(image, (1280, 720))
                thumbnail = Image.new("RGB", (1280, 720), "black")
                thumbnail.paste(image, ((1280 - image.width) // 2, (720 - image.height) // 2))
                thumbnail.save(root / f"thumbnail-{i}.png")
        lines = [
            "# Private visual review evidence",
            "",
            "Requires privacy inspection; not approved for publication.",
            "The selected video must be verified by the director as the matching edit.",
            "",
        ]
        for i, beat in enumerate(plan["beats"], 1):
            lines.append(
                f"- Beat {i}: {float(timing[i - 1]['output_start']):.3f}–"
                f"{float(timing[i - 1]['output_end']):.3f}s; evidence lines: "
                + (", ".join(str(n) for n in beat["evidence"]) or "none")
                + f"; [frames](frames/beat-{i:03d}-middle.png)"
            )
        (root / "evidence-summary.md").write_text("\n".join(lines) + "\n")
        if destination.exists():
            for path in root.iterdir():
                path.rename(destination / path.name)
        else:
            root.rename(destination)
