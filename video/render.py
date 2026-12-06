"""Render a verified edit as an offline rehearsal preview."""

import json
import math
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

from editor import validated_edit_plan
from PIL import Image, ImageDraw, ImageFont


def render_recording(run_dir, output, agg):
    plan, _ = validated_edit_plan(run_dir, run_dir / "edit/edl.json")
    if json.loads((run_dir / "edit/timeline.json").read_text()) != plan:
        raise ValueError("edit provenance or timing plan mismatch")
    beats = [
        {
            **beat,
            "output_start": round(beat["output_start"], 9),
            "output_end": round(beat["output_end"], 9),
        }
        for beat in plan["beats"]
    ]
    frame_count = math.ceil(beats[-1]["output_end"] * 10 - 1e-9)
    for beat in beats:
        frame = math.ceil(beat["output_start"] * 10)
        if frame >= frame_count or frame / 10 >= beat["output_end"]:
            raise ValueError(f"beat {beat['id']} has no sample at 10 fps; extend its duration")
    for beat in beats:
        if beat["section_transition"] is not None:
            start = Decimal(str(beat["output_start"]))
            end = start + Decimal(str(beat["section_transition"]["fade"]))
            if math.floor(start * 10) + 1 >= min(
                math.ceil(end * 10), math.ceil(beat["output_end"] * 10), frame_count
            ):
                raise ValueError("fade has no intermediate sample at 10 fps; extend its duration")
        if beat["crop"] and beat["pan_zoom"]:
            raise ValueError("unsupported visual edit: crop with pan/zoom")
        if (beat["crop"] or beat["pan_zoom"]) and beat["highlights"]:
            raise ValueError("unsupported visual edit: framing with highlights")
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
        terminal_width, terminal_height = images[0][0].size
        for beat in beats:
            for rect in ([beat["crop"]] if beat["crop"] else []) + (
                [beat["pan_zoom"]["from"], beat["pan_zoom"]["to"]] if beat["pan_zoom"] else []
            ):
                if round((rect["x"] + rect["width"]) * terminal_width) <= round(
                    rect["x"] * terminal_width
                ) or round((rect["y"] + rect["height"]) * terminal_height) <= round(
                    rect["y"] * terminal_height
                ):
                    raise ValueError("unsupported visual edit: framing is smaller than one pixel")
            if beat["pan_zoom"]:
                pan = beat["pan_zoom"]
                start = Decimal(str(beat["output_start"]))
                if math.ceil((start + Decimal(str(pan["start"]))) * 10) >= math.ceil(
                    (start + Decimal(str(pan["end"]))) * 10
                ):
                    raise ValueError("pan/zoom has no sample at 10 fps; extend its duration")
        height = terminal_height + 60
        width = max(480, terminal_width)
        width += width % 2
        height += height % 2
        rendered_highlights = []
        if any(beat["highlights"] for beat in beats):
            sizes = []
            for cols, rows in ((100, 10), (200, 20)):
                probe = temp / f"geometry-{cols}.gif"
                subprocess.run(
                    [str(agg), "--cols", str(cols), "--rows", str(rows), str(source), str(probe)],
                    check=True,
                    capture_output=True,
                )
                sizes.append(Image.open(probe).size)
            cell_width = (sizes[1][0] - sizes[0][0]) / 100
            cell_height = (sizes[1][1] - sizes[0][1]) / 10
            padding_x = (sizes[0][0] - 100 * cell_width) / 2
            padding_y = (sizes[0][1] - 10 * cell_height) / 2
            for beat in beats:
                items = []
                for highlight in beat["highlights"]:
                    start = Decimal(str(beat["output_start"]))
                    first = math.ceil((start + Decimal(str(highlight["start"]))) * 10)
                    end = math.ceil((start + Decimal(str(highlight["end"]))) * 10)
                    if max(first, math.ceil(beat["output_start"] * 10)) >= min(
                        end, frame_count, math.ceil(beat["output_end"] * 10)
                    ):
                        raise ValueError("highlight has no sample at 10 fps; extend its duration")
                    col, row = highlight["column"], highlight["row"]
                    rect = (
                        round(padding_x + col * cell_width),
                        60 + round(padding_y + row * cell_height),
                        round(padding_x + (col + highlight["width"]) * cell_width) - 1,
                        60 + round(padding_y + (row + highlight["height"]) * cell_height) - 1,
                    )
                    items.append((first, end, rect))
                rendered_highlights.append(items)
        else:
            rendered_highlights = [[] for beat in beats]
        rendered_overlays = []
        for beat in beats:
            items = []
            for overlay in beat["overlays"]:
                start = Decimal(str(beat["output_start"]))
                first = math.ceil((start + Decimal(str(overlay["start"]))) * 10)
                end = math.ceil((start + Decimal(str(overlay["end"]))) * 10)
                if max(first, math.ceil(beat["output_start"] * 10)) >= min(
                    end, frame_count, math.ceil(beat["output_end"] * 10)
                ):
                    raise ValueError("overlay has no sample at 10 fps; extend its duration")
                for previous in beat["overlays"][: len(items)]:
                    if (
                        overlay["start"] < previous["end"]
                        and previous["start"] < overlay["end"]
                        and overlay["x"] < previous["x"] + previous["width"]
                        and previous["x"] < overlay["x"] + overlay["width"]
                        and overlay["y"] < previous["y"] + previous["height"]
                        and previous["y"] < overlay["y"] + overlay["height"]
                    ):
                        raise ValueError("overlapping overlays are not supported")
                x = round(overlay["x"] * terminal_width)
                y = 60 + round(overlay["y"] * terminal_height)
                w = round(overlay["width"] * terminal_width)
                h = round(overlay["height"] * terminal_height)
                text = overlay["text"]
                if "observation" in overlay and not text.startswith("Recorded observation: "):
                    text = "Recorded observation: " + text
                missing = font.getmask("\U0010ffff")
                if any(
                    font.getmask(char).size == missing.size
                    and bytes(font.getmask(char)) == bytes(missing)
                    for char in text
                    if char != "\n"
                ):
                    raise ValueError("overlay text contains unsupported glyphs")
                if any(font.getlength(line) > w - 12 for line in text.split("\n")):
                    raise ValueError("overlay text does not fit its rectangle")
                bounds = ImageDraw.Draw(Image.new("RGB", (1, 1))).multiline_textbbox(
                    (0, 0), text, font=font, spacing=4
                )
                if bounds[3] - min(bounds[1], 0) > h - 12:
                    raise ValueError("overlay text does not fit its rectangle")
                items.append((first, end, (x, y, x + w, y + h), text))
            rendered_overlays.append(items)
        for highlights, overlays in zip(rendered_highlights, rendered_overlays, strict=True):
            for i, (first, end, rect) in enumerate(highlights):
                for other_first, other_end, other_rect, *_ in [*highlights[:i], *overlays]:
                    if (
                        first < other_end
                        and other_first < end
                        and rect[0] <= other_rect[2]
                        and other_rect[0] <= rect[2]
                        and rect[1] <= other_rect[3]
                        and other_rect[1] <= rect[3]
                    ):
                        raise ValueError("overlapping highlights or overlays are not supported")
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
                terminal = gif.convert("RGB")
                rect = beat["crop"]
                if beat["pan_zoom"]:
                    pan = beat["pan_zoom"]
                    fraction = max(
                        0,
                        min(
                            1,
                            (t - beat["output_start"] - pan["start"]) / (pan["end"] - pan["start"]),
                        ),
                    )
                    rect = {
                        key: pan["from"][key] + fraction * (pan["to"][key] - pan["from"][key])
                        for key in ("x", "y", "width", "height")
                    }
                if rect:
                    box = (
                        round(rect["x"] * terminal_width),
                        round(rect["y"] * terminal_height),
                        round((rect["x"] + rect["width"]) * terminal_width),
                        round((rect["y"] + rect["height"]) * terminal_height),
                    )
                    if box[0] >= box[2] or box[1] >= box[3]:
                        raise ValueError(
                            "unsupported visual edit: framing is smaller than one pixel"
                        )
                    terminal = terminal.crop(box).resize(
                        (terminal_width, terminal_height), Image.Resampling.LANCZOS
                    )
                if beat["section_transition"] is not None:
                    fraction = min(
                        1, max(0, (t - beat["output_start"]) / beat["section_transition"]["fade"])
                    )
                    terminal = Image.blend(
                        Image.new("RGB", terminal.size, "black"), terminal, fraction
                    )
                image = Image.new("RGB", (width, height), "black")
                image.paste(terminal, (0, 60))
                draw = ImageDraw.Draw(image)
                label = "TEST/REHEARSAL" + ("  PREVIEW" if beat["preview"] else "")
                draw.text((4, 2), label, font=font, fill="white")
                if beat["elapsed_label"]:
                    draw.text((4, 30), beat["elapsed_label"], font=font, fill="white")
                for first, end, rect in rendered_highlights[index]:
                    if first <= frame < end:
                        draw.rectangle(rect, outline="black", width=2)
                        draw.rectangle(
                            (rect[0] + 1, rect[1] + 1, rect[2] - 1, rect[3] - 1), outline="yellow"
                        )
                for first, end, rect, text in rendered_overlays[index]:
                    if first <= frame < end:
                        draw.rectangle(rect, fill="black", outline="white")
                        draw.multiline_text(
                            (rect[0] + 6, rect[1] + 6), text, font=font, fill="white", spacing=4
                        )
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
