"""Render a verified edit as an offline rehearsal preview."""

import json
import math
import subprocess
import tempfile
from pathlib import Path

from editor import validated_edit_plan
from PIL import Image, ImageDraw, ImageFont


def render_recording(run_dir, output, agg):
    plan, _ = validated_edit_plan(run_dir, run_dir / "edit/edl.json")
    if json.loads((run_dir / "edit/timeline.json").read_text()) != plan:
        raise ValueError("edit provenance or timing plan mismatch")
    beats = plan["beats"]
    frame_count = math.ceil(beats[-1]["output_end"] * 10 - 1e-9)
    for beat in beats:
        frame = math.ceil(beat["output_start"] * 10)
        if frame >= frame_count or frame / 10 >= beat["output_end"]:
            raise ValueError(f"beat {beat['id']} has no sample at 10 fps; extend its duration")
    if any(
        b["crop"] is not None
        or b["overlays"]
        or b["highlights"]
        or b["pan_zoom"] is not None
        or b["section_transition"] is not None
        for b in beats
    ):
        raise ValueError("unsupported visual edit")
    if output.exists():
        raise ValueError("output already exists")
    cast = [json.loads(line) for line in (run_dir / "raw/session-01.cast").read_text().splitlines()]
    if any(e[1] == "r" for e in cast[1:]):
        raise ValueError("cast resize is not supported")
    if any(e[1] == "o" and not isinstance(e[2], str) for e in cast[1:]):
        raise ValueError("invalid cast output")
    font = ImageFont.load_default(size=18)
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        images = []
        for i, beat in enumerate(beats):
            start, stop, speed = beat["source_start"], beat["source_end"], beat["speed"]
            first_frame = math.ceil(beat["output_start"] * 10)
            last_frame = min(frame_count, math.ceil(beat["output_end"] * 10))
            outputs = iter(e for e in cast[1:] if e[1] == "o")
            event = next(outputs, None)
            events = []
            for frame in range(first_frame, last_frame):
                source_time = min(start + (frame / 10 - beat["output_start"]) * speed, stop)
                text = ""
                while event is not None and event[0] <= source_time:
                    text += event[2]
                    event = next(outputs, None)
                if text or not events:
                    events.append([frame - first_frame, "o", text])
            segments = []
            for segment_start in range(0, last_frame - first_frame, 200):
                prefix = "".join(
                    text for timestamp, _, text in events if timestamp <= segment_start
                )
                segment_events = [
                    [timestamp - segment_start, "o", text]
                    for timestamp, _, text in events
                    if segment_start < timestamp < segment_start + 200
                ]
                source = temp / f"{i}-{segment_start}.cast"
                source.write_text(
                    "\n".join(json.dumps(e) for e in [cast[0], [0, "o", prefix], *segment_events])
                    + "\n"
                )
                gif = temp / f"{i}-{segment_start}.gif"
                subprocess.run(
                    [
                        str(agg),
                        "--idle-time-limit",
                        "999999",
                        "--last-frame-duration",
                        "200",
                        str(source),
                        str(gif),
                    ],
                    check=True,
                    capture_output=True,
                )
                segments.append(Image.open(gif))
            images.append(segments)
        width, terminal_height = images[0][0].size
        height = terminal_height + 60
        width = max(480, width)
        width += width % 2
        height += height % 2
        video = temp / "preview.mp4"
        process = subprocess.Popen(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "rawvideo",
                "-pixel_format",
                "rgb24",
                "-video_size",
                f"{width}x{height}",
                "-framerate",
                "10",
                "-i",
                "-",
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-metadata",
                f"comment=Rehearsal; capture checksum list SHA256 {plan['checksum_sha256']}; EDL SHA256 {plan['edl_sha256']}",
                str(video),
            ],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            current_index = None
            for frame in range(frame_count):
                t = frame / 10
                index = next(i for i, beat in enumerate(beats) if t < beat["output_end"])
                beat = beats[index]
                local = frame - math.ceil(beat["output_start"] * 10)
                segment, local = divmod(local, 200)
                gif = images[index][segment]
                if (index, segment) != current_index:
                    current_index = (index, segment)
                    elapsed = 0
                    gif_frame = 0
                    duration = gif.info.get("duration", 100) / 1000
                while elapsed + duration <= local and gif_frame + 1 < gif.n_frames:
                    elapsed += duration
                    gif_frame += 1
                    gif.seek(gif_frame)
                    duration = gif.info.get("duration", 100) / 1000
                image = Image.new("RGB", (width, height), "black")
                image.paste(gif.convert("RGB"), (0, 60))
                draw = ImageDraw.Draw(image)
                label = "TEST/REHEARSAL" + ("  PREVIEW" if beat["preview"] else "")
                draw.text((4, 2), label, font=font, fill="white")
                if beat["elapsed_label"]:
                    draw.text((4, 30), beat["elapsed_label"], font=font, fill="white")
                process.stdin.write(image.tobytes())
            process.stdin.close()
            error = process.stderr.read()
            if process.wait():
                raise ValueError(f"video encoding failed: {error.decode(errors='replace')}")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        output.write_bytes(video.read_bytes())
