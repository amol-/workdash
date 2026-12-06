"""Render a verified edit as an offline rehearsal preview."""

import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path
from xml.sax.saxutils import escape

from editor import validated_edit_plan
from PIL import Image, ImageDraw, ImageFont


def render_recording(
    run_dir, output, agg, *, production=False, privacy_reviewed=False, inspection=False
):
    plan, _, precise = validated_edit_plan(run_dir, run_dir / "edit/edl.json", precise_timing=True)
    if json.loads((run_dir / "edit/timeline.json").read_text()) != plan:
        raise ValueError("edit provenance or timing plan mismatch")
    if production and (
        plan["mode"] != "live" or plan["status"] != "captured" or plan["label"] is not None
    ):
        raise ValueError("production export requires an unlabelled live capture")
    if production and not inspection and not privacy_reviewed:
        raise ValueError("human visual and audio privacy inspection is required")
    font_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
    if production:
        if (
            hashlib.sha256(Path(agg).read_bytes()).hexdigest()
            != "59673469d625df6f55c72159c84ffbb7af1348ac379d0e79db43f4b80fb986a3"
        ):
            raise ValueError("renderer checksum mismatch; use the pinned agg 1.5.0")
        if (
            not font_path.is_file()
            or hashlib.sha256(font_path.read_bytes()).hexdigest()
            != "c805f9436dbc268644c1d9584f01a601a653e028e08fd74b9b949f6cf8304d88"
        ):
            raise ValueError(
                "production font checksum mismatch; install the required DejaVu Sans Mono"
            )
    fps = 30
    cast = [json.loads(line) for line in (run_dir / "raw/session-01.cast").read_text().splitlines()]
    beats = [{**beat, **timing} for beat, timing in zip(plan["beats"], precise, strict=True)]
    frame_count = math.ceil(beats[-1]["output_end"] * fps)
    for beat in beats:
        frame = math.ceil(beat["output_start"] * fps)
        if frame >= min(frame_count, math.ceil(beat["output_end"] * fps)):
            raise ValueError(f"beat {beat['id']} has no sample at {fps} fps; extend its duration")
    for beat in beats:
        if beat["section_transition"] is not None:
            start = beat["output_start"]
            end = start + Fraction(str(beat["section_transition"]["fade"]))
            if math.floor(start * fps) + 1 >= min(
                math.ceil(end * fps), math.ceil(beat["output_end"] * fps), frame_count
            ):
                raise ValueError(
                    f"fade has no intermediate sample at {fps} fps; extend its duration"
                )
        if beat["crop"] and beat["pan_zoom"]:
            raise ValueError("unsupported visual edit: crop with pan/zoom")
        if (beat["crop"] or beat["pan_zoom"]) and beat["highlights"]:
            raise ValueError("unsupported visual edit: framing with highlights")
    if output.exists():
        raise ValueError("output already exists")
    if any(e[1] == "r" for e in cast[1:]):
        raise ValueError("cast resize is not supported")
    if any(e[1] == "o" and not isinstance(e[2], str) for e in cast[1:]):
        raise ValueError("invalid cast output")
    font = (
        ImageFont.truetype(str(font_path), size=18)
        if production
        else ImageFont.load_default(size=18)
    )
    if production:
        missing = font.getmask("\U0010ffff")
        last_source_time = max(
            min(
                beat["source_start"]
                + (
                    Fraction(min(frame_count, math.ceil(beat["output_end"] * fps)) - 1, fps)
                    - beat["output_start"]
                )
                * beat["speed"],
                beat["source_end"],
            )
            for beat in beats
        )
        for event in cast[1:]:
            if event[1] == "o" and Fraction(str(event[0])) <= last_source_time:
                for char in set(event[2]):
                    if ord(char) >= 32 and not 127 <= ord(char) < 160:
                        glyph = font.getmask(char)
                        if glyph.size == missing.size and bytes(glyph) == bytes(missing):
                            raise ValueError("terminal text contains unsupported glyphs")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        temp = Path(temp)
        agg_env = None
        agg_options = []
        if production:
            fonts = temp / "fonts"
            fonts.mkdir()
            shutil.copyfile(font_path, fonts / font_path.name)
            config = temp / "fonts.conf"
            config.write_text(f"<fontconfig><dir>{escape(str(fonts))}</dir></fontconfig>")
            agg_env = {**os.environ, "FONTCONFIG_FILE": str(config)}
            agg_options = ["--font-family", "DejaVu Sans Mono"]
        images = []
        for i, beat in enumerate(beats):
            start, stop, speed = beat["source_start"], beat["source_end"], beat["speed"]
            first_frame = math.ceil(beat["output_start"] * fps)
            last_frame = min(frame_count, math.ceil(beat["output_end"] * fps))
            outputs = iter(e for e in cast[1:] if e[1] == "o")
            event = next(outputs, None)
            events = []
            for frame in range(first_frame, last_frame):
                source_time = min(
                    start + (Fraction(frame, fps) - beat["output_start"]) * speed, stop
                )
                text = ""
                while event is not None and Fraction(str(event[0])) <= source_time:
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
                        *agg_options,
                        "--idle-time-limit",
                        "999999",
                        "--last-frame-duration",
                        "200",
                        str(source),
                        str(gif),
                    ],
                    check=True,
                    capture_output=True,
                    env=agg_env,
                )
                segments.append(gif)
            images.append(segments)
        with Image.open(images[0][0]) as image:
            terminal_width, terminal_height = image.size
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
                start = beat["output_start"]
                if math.ceil((start + Fraction(str(pan["start"]))) * fps) >= math.ceil(
                    (start + Fraction(str(pan["end"]))) * fps
                ):
                    raise ValueError(f"pan/zoom has no sample at {fps} fps; extend its duration")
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
                    [
                        str(agg),
                        *agg_options,
                        "--cols",
                        str(cols),
                        "--rows",
                        str(rows),
                        str(source),
                        str(probe),
                    ],
                    check=True,
                    capture_output=True,
                    env=agg_env,
                )
                with Image.open(probe) as image:
                    sizes.append(image.size)
            cell_width = (sizes[1][0] - sizes[0][0]) / 100
            cell_height = (sizes[1][1] - sizes[0][1]) / 10
            padding_x = (sizes[0][0] - 100 * cell_width) / 2
            padding_y = (sizes[0][1] - 10 * cell_height) / 2
            for beat in beats:
                items = []
                for highlight in beat["highlights"]:
                    start = beat["output_start"]
                    first = math.ceil((start + Fraction(str(highlight["start"]))) * fps)
                    end = math.ceil((start + Fraction(str(highlight["end"]))) * fps)
                    if max(first, math.ceil(beat["output_start"] * fps)) >= min(
                        end, frame_count, math.ceil(beat["output_end"] * fps)
                    ):
                        raise ValueError(
                            f"highlight has no sample at {fps} fps; extend its duration"
                        )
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
                start = beat["output_start"]
                first = math.ceil((start + Fraction(str(overlay["start"]))) * fps)
                end = math.ceil((start + Fraction(str(overlay["end"]))) * fps)
                if max(first, math.ceil(beat["output_start"] * fps)) >= min(
                    end, frame_count, math.ceil(beat["output_end"] * fps)
                ):
                    raise ValueError(f"overlay has no sample at {fps} fps; extend its duration")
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
                str(fps),
                "-i",
                "-",
                "-an",
                "-vf",
                (
                    "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2"
                    if production
                    else "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2"
                ),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-metadata",
                f"comment={'Private inspection; not for publication' if inspection else 'Production' if production else 'Rehearsal'}; capture checksum list SHA256 {plan['checksum_sha256']}; EDL SHA256 {plan['edl_sha256']}",
                str(video),
            ],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            current_index = None
            gif = None
            for frame in range(frame_count):
                t = Fraction(frame, fps)
                index = next(
                    i for i, beat in enumerate(beats) if frame < math.ceil(beat["output_end"] * fps)
                )
                beat = beats[index]
                local = frame - math.ceil(beat["output_start"] * fps)
                segment, local = divmod(local, 200)
                if (index, segment) != current_index:
                    if gif is not None:
                        gif.close()
                    gif = Image.open(images[index][segment])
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
                            (t - beat["output_start"] - Fraction(str(pan["start"])))
                            / (Fraction(str(pan["end"])) - Fraction(str(pan["start"]))),
                        ),
                    )
                    rect = {
                        key: pan["from"][key]
                        + float(fraction) * (pan["to"][key] - pan["from"][key])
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
                        1,
                        max(
                            0,
                            (t - beat["output_start"])
                            / Fraction(str(beat["section_transition"]["fade"])),
                        ),
                    )
                    terminal = Image.blend(
                        Image.new("RGB", terminal.size, "black"), terminal, float(fraction)
                    )
                image = Image.new("RGB", (width, height), "black")
                image.paste(terminal, (0, 60))
                draw = ImageDraw.Draw(image)
                label = ("" if production else "TEST/REHEARSAL") + (
                    "  PREVIEW" if beat["preview"] else ""
                )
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
            if gif is not None:
                gif.close()
            if process.poll() is None:
                process.kill()
                process.wait()
        if production or (run_dir / "edit/narration/phrases.json").exists():
            video = _compose_narration(run_dir, plan, video, temp, frame_count / fps)
        if production and not inspection:
            from privacy import scan_privacy

            scan_privacy(run_dir, video, temp)
        if inspection:
            video.chmod(0o600)
        os.link(video, output)


def _compose_narration(run_dir, plan, video, temp, duration):
    from narration import prepared_narration_clips

    clips = prepared_narration_clips(run_dir, plan)
    inputs = ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=mono:d={duration:.9f}"]
    filters = []
    for i, (clip, start) in enumerate(clips, 1):
        inputs.extend(["-i", str(clip)])
        filters.append(f"[{i}:a]aresample=48000,adelay={round(start * 48000)}S:all=1[a{i}]")
    filters.append(
        "[0:a]"
        + "".join(f"[a{i}]" for i in range(1, len(clips) + 1))
        + f"amix=inputs={len(clips) + 1}:duration=first:normalize=0,atrim=duration={duration:.9f}[mix]"
    )
    mixed = temp / "narration.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            *inputs,
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[mix]",
            "-ar",
            "48000",
            str(mixed),
        ],
        check=True,
        capture_output=True,
    )
    loudnorm = "loudnorm=I=-16:TP=-1.5:LRA=11"
    if clips:
        analysis = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-i",
                str(mixed),
                "-af",
                loudnorm + ":print_format=json",
                "-f",
                "null",
                "-",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stderr
        stats = json.loads(analysis[analysis.rfind("{") : analysis.rfind("}") + 1])
        if all(
            math.isfinite(float(stats[k]))
            for k in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
        ):
            loudnorm += (
                f":measured_I={stats['input_i']}:measured_TP={stats['input_tp']}"
                f":measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}"
                f":offset={stats['target_offset']}:linear=true"
            )
    composed = temp / "composed.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(video),
            "-i",
            str(mixed),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            *(["-af", loudnorm] if clips else []),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-movflags",
            "+faststart",
            str(composed),
        ],
        check=True,
        capture_output=True,
    )
    probe = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(composed)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    for kind in ("audio", "video"):
        stream = next(s for s in probe["streams"] if s["codec_type"] == kind)
        if abs(float(stream["duration"]) - duration) > 0.1:
            raise ValueError(f"{kind} duration does not match planned timeline")
    return composed
