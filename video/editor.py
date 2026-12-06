"""Prepare an offline edit plan from a checksum-verified capture."""

import hashlib
import json
import math
import re
from fractions import Fraction


def edit_recording(run_dir, edl_path):
    """Validate director declarations and preserve an auditable timing plan."""
    result, edl_bytes = validated_edit_plan(run_dir, edl_path)
    dest = run_dir / "edit"
    dest.mkdir(exist_ok=False)
    (dest / "edl.json").write_bytes(edl_bytes)
    (dest / "timeline.json").write_text(json.dumps(result, indent=2) + "\n")
    (dest / "narration.md").write_text(
        "\n\n".join(f"## {b['id']}\n\n{b['narration']}" for b in result["beats"]) + "\n"
    )


def validated_edit_plan(run_dir, edl_path, *, precise_timing=False):
    """Build the timing plan from verified capture and reviewed EDL inputs."""
    manifest, hashes, sums_bytes = _verify_capture(run_dir)
    edl, edl_bytes = _load_edl(edl_path)
    markers, end, evidence, geometry = _load_capture(run_dir, manifest)
    beats, cuts, precise = _plan_beats(edl, markers, end, evidence, geometry)
    result = {
        "version": 1,
        "mode": manifest["mode"],
        "label": manifest.get("label"),
        "status": manifest["status"],
        "started_utc": manifest.get("started_utc"),
        "cuts": cuts,
        "source_sha256": hashes,
        "checksum_sha256": hashlib.sha256(sums_bytes).hexdigest(),
        "edl_sha256": hashlib.sha256(edl_bytes).hexdigest(),
        "director_reviewed": True,
        "beats": beats,
    }
    if precise_timing:
        return result, edl_bytes, precise
    return result, edl_bytes


def _verify_capture(run_dir):
    raw = run_dir / "raw"
    names = {"session-01.cast", "timeline.jsonl", "evidence.jsonl", "../manifest.json"}
    sums_bytes = (raw / "sha256sums.txt").read_bytes()
    hashes = {}
    for line in sums_bytes.decode().splitlines():
        digest, name = line.split("  ", 1)
        if name not in names or name in hashes:
            raise ValueError("invalid capture checksum list")
        data = (raw / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("capture checksum mismatch")
        hashes[name] = digest
    if set(hashes) != names:
        raise ValueError("incomplete capture checksum list")
    manifest = json.loads((run_dir / "manifest.json").read_text())
    if (
        manifest.get("version") != 1
        or manifest.get("mode") not in ("live", "rehearsal")
        or manifest.get("status") not in ("captured", "partial")
    ):
        raise ValueError("invalid capture manifest")
    return manifest, hashes, sums_bytes


def _load_edl(edl_path):
    edl_bytes = edl_path.read_bytes()
    edl = json.loads(edl_bytes)
    if (
        not isinstance(edl, dict)
        or set(edl) != {"version", "reviewed", "beats"}
        or type(edl["version"]) is not int
        or edl["version"] != 1
        or edl["reviewed"] is not True
        or not isinstance(edl["beats"], list)
        or not edl["beats"]
    ):
        raise ValueError("invalid edit declaration")
    return edl, edl_bytes


def _load_capture(run_dir, manifest):
    raw = run_dir / "raw"
    cast = [json.loads(line) for line in (raw / "session-01.cast").read_text().splitlines()]
    if not cast or not isinstance(cast[0], dict) or cast[0].get("version") != 2:
        raise ValueError("invalid cast")
    markers = {}
    end = 0
    for event in cast[1:]:
        if (
            not isinstance(event, list)
            or len(event) != 3
            or not _number(event[0])
            or event[0] < end
        ):
            raise ValueError("invalid cast event")
        end = event[0]
        if event[1] == "m":
            if not isinstance(event[2], str) or event[2] in markers:
                raise ValueError("ambiguous marker")
            markers[event[2]] = event[0]
    timeline = [json.loads(line) for line in (raw / "timeline.jsonl").read_text().splitlines()]
    evidence = [json.loads(line) for line in (raw / "evidence.jsonl").read_text().splitlines()]
    end = max([end] + [e["t"] for e in timeline] + [e["t"] for e in evidence])
    failures = [e["t"] for e in timeline if e.get("kind") in ("timeout", "interruption")]
    failures += [
        e["t"]
        for e in evidence
        if e.get("kind") in ("cli_output", "attributed_write") and e.get("returncode") != 0
    ]
    if failures or manifest["status"] == "partial":
        raise ValueError("recorded failure or partial capture cannot be edited")
    geometry = (cast[0].get("width"), cast[0].get("height"))
    if any(event[1] == "r" for event in cast[1:]):
        geometry = (None, None)
    return markers, end, evidence, geometry


def _plan_beats(edl, markers, end, evidence, geometry):
    beats = []
    cuts = []
    # Keep the saved float timing map compatible while rendering uses exact boundaries.
    precise = []
    precise_output = Fraction(0)
    output = 0
    last = 0
    ids = set()
    for beat in edl["beats"]:
        fields = {"id", "source", "in", "out", "speed", "hold", "narration", "evidence", "preview"}
        if (
            not isinstance(beat, dict)
            or not fields
            <= set(beat)
            <= fields | {"crop", "overlays", "highlights", "pan_zoom", "section_transition"}
            or beat["source"] != "session-01"
            or not isinstance(beat["id"], str)
            or not re.fullmatch(r"[a-z][a-z0-9_]*", beat["id"])
            or beat["id"] in ids
            or type(beat["preview"]) is not bool
        ):
            raise ValueError("invalid beat")
        ids.add(beat["id"])
        points = []
        precise_points = []
        for key in ("in", "out"):
            point = beat[key]
            if (
                not isinstance(point, dict)
                or set(point) != {"marker", "offset"}
                or not isinstance(point["marker"], str)
                or point["marker"] not in markers
                or not _number(point["offset"])
            ):
                raise ValueError("invalid marker range")
            points.append(markers[point["marker"]] + point["offset"])
            precise_points.append(
                Fraction(str(markers[point["marker"]])) + Fraction(str(point["offset"]))
            )
        start, stop = points
        if not 0 <= start < stop <= end or (start < last and not beat["preview"]):
            raise ValueError("invalid or unmarked reordered range")
        if (
            not _number(beat["speed"])
            or beat["speed"] < 1
            or not _number(beat["hold"])
            or beat["hold"] < 0
        ):
            raise ValueError("invalid pacing")
        refs, observations, narration_text = _plan_narration(beat, evidence)
        duration = (stop - start) / beat["speed"]
        transition = beat.get("section_transition")
        if "section_transition" in beat and (
            not beats
            or not isinstance(transition, dict)
            or set(transition) != {"fade"}
            or not _number(transition["fade"])
            or not 0 < transition["fade"] <= min(1, duration + beat["hold"])
        ):
            raise ValueError("invalid section transition")
        crop, overlays = _plan_visuals(beat, observations, duration)
        highlights = beat.get("highlights", [])
        pan_zoom = beat.get("pan_zoom")
        if not isinstance(highlights, list):
            raise ValueError("invalid highlights")
        for highlight in highlights:
            if (
                not isinstance(highlight, dict)
                or set(highlight) != {"start", "end", "column", "row", "width", "height"}
                or any(type(highlight[k]) is not int for k in ("column", "row", "width", "height"))
                or any(type(n) is not int or n <= 0 for n in geometry)
                or highlight["column"] < 0
                or highlight["row"] < 0
                or highlight["width"] <= 0
                or highlight["height"] <= 0
                or highlight["column"] + highlight["width"] > geometry[0]
                or highlight["row"] + highlight["height"] > geometry[1]
                or not _visual_time(highlight, duration + beat["hold"])
            ):
                raise ValueError("invalid highlight")
        if "pan_zoom" in beat and (
            not isinstance(pan_zoom, dict)
            or set(pan_zoom) != {"start", "end", "from", "to"}
            or not _visual_time(pan_zoom, duration + beat["hold"])
            or not _bounds(pan_zoom["from"])
            or not _bounds(pan_zoom["to"])
        ):
            raise ValueError("invalid pan/zoom")
        beats.append(
            {
                "id": beat["id"],
                "source": beat["source"],
                "source_start": start,
                "source_end": stop,
                "output_start": output,
                "motion_end": output + duration,
                "output_end": output + duration + beat["hold"],
                "speed": beat["speed"],
                "hold": beat["hold"],
                "preview": beat["preview"],
                "section_transition": transition,
                "evidence": refs,
                "crop": crop,
                "highlights": highlights,
                "pan_zoom": pan_zoom,
                "overlays": overlays,
                "narration": narration_text,
                "elapsed_label": f"{stop - start:g} seconds elapsed • edited"
                if beat["speed"] > 1
                else None,
            }
        )
        precise_start, precise_stop = precise_points
        speed = Fraction(str(beat["speed"]))
        precise_end = (
            precise_output + (precise_stop - precise_start) / speed + Fraction(str(beat["hold"]))
        )
        precise.append(
            {
                "source_start": precise_start,
                "source_end": precise_stop,
                "speed": speed,
                "output_start": precise_output,
                "output_end": precise_end,
            }
        )
        precise_output = precise_end
        output += duration + beat["hold"]
        if not beat["preview"]:
            last = stop
    earliest = end
    for beat in reversed(beats):
        if not beat["preview"] and beat["source_end"] > earliest:
            raise ValueError("invalid or unmarked reordered range")
        earliest = min(earliest, beat["source_start"])
    covered = 0
    for beat in sorted(beats, key=lambda b: b["source_start"]):
        if beat["source_start"] > covered:
            cuts.append({"source_start": covered, "source_end": beat["source_start"]})
        covered = max(covered, beat["source_end"])
    if covered < end:
        cuts.append({"source_start": covered, "source_end": end})
    return beats, cuts, precise


def _plan_narration(beat, evidence):
    refs = beat["evidence"]
    if not isinstance(refs, list) or any(
        type(i) is not int or not 1 <= i <= len(evidence) for i in refs
    ):
        raise ValueError("invalid evidence references")
    observations = {
        i: json.dumps(evidence[i - 1], sort_keys=True, ensure_ascii=False)
        for i in refs
        if evidence[i - 1].get("kind") in ("probe", "cli_output", "attributed_write")
    }
    narration = beat["narration"]
    if narration == "":
        narration_text = ""
    elif (
        isinstance(narration, dict)
        and set(narration) == {"nonfactual", "text"}
        and narration["nonfactual"] is True
        and isinstance(narration["text"], str)
        and narration["text"].strip()
    ):
        narration_text = narration["text"]
    elif isinstance(narration, dict) and set(narration) in (
        {"observation"},
        {"observation", "text"},
    ):
        ref = narration["observation"]
        if type(ref) is not int or ref not in observations:
            raise ValueError("narration requires a referenced observation")
        if "text" in narration:
            if not isinstance(narration["text"], str) or not narration["text"].strip():
                raise ValueError("invalid narration")
            narration_text = narration["text"]
        else:
            narration_text = "Recorded observation: " + observations[ref]
    else:
        raise ValueError("invalid narration")
    return refs, observations, narration_text


def _plan_visuals(beat, observations, duration):
    crop = beat.get("crop")
    overlays = beat.get("overlays", [])
    if crop is not None and not _bounds(crop):
        raise ValueError("invalid crop bounds")
    if not isinstance(overlays, list):
        raise ValueError("invalid overlays")
    for overlay in overlays:
        if (
            not isinstance(overlay, dict)
            or set(overlay) - {"type", "start", "end", "x", "y", "width", "height"}
            not in ({"observation"}, {"observation", "text"}, {"nonfactual", "text"})
            or not {"type", "start", "end", "x", "y", "width", "height"} <= set(overlay)
            or (
                "text" in overlay
                and (not isinstance(overlay["text"], str) or not overlay["text"].strip())
            )
            or overlay["type"] not in ("key", "title", "lower-third", "callout")
        ):
            raise ValueError("invalid overlay")
        if "observation" in overlay:
            if (
                type(overlay["observation"]) is not int
                or overlay["observation"] not in observations
            ):
                raise ValueError("invalid overlay")
        elif overlay["nonfactual"] is not True:
            raise ValueError("invalid overlay")
        if (
            not _number(overlay["start"])
            or not _number(overlay["end"])
            or not 0 <= overlay["start"] < overlay["end"] <= duration + beat["hold"]
        ):
            raise ValueError("invalid overlay")
        if not _bounds({k: overlay[k] for k in ("x", "y", "width", "height")}):
            raise ValueError("invalid overlay")
    return crop, [
        {
            **o,
            "text": o["text"]
            if "text" in o
            else "Recorded observation: " + observations[o["observation"]],
        }
        for o in overlays
    ]


def _visual_time(item, limit):
    return (
        _number(item["start"])
        and _number(item["end"])
        and 0 <= item["start"] < item["end"] <= limit
    )


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _bounds(rect):
    return (
        isinstance(rect, dict)
        and set(rect) == {"x", "y", "width", "height"}
        and all(_number(v) for v in rect.values())
        and rect["x"] >= 0
        and rect["y"] >= 0
        and rect["width"] > 0
        and rect["height"] > 0
        and rect["x"] + rect["width"] <= 1
        and rect["y"] + rect["height"] <= 1
    )
