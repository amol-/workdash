"""Prepare offline narration clips and phrase captions for a reviewed edit plan."""

import hashlib
import importlib.metadata
import json
import math
import struct
import wave
from pathlib import Path

from editor import validated_edit_plan

KOKORO_MODEL_REPO = "thewh1teagle/kokoro-onnx"
KOKORO_MODEL_REVISION = "model-files-v1.0"
KOKORO_MODEL_FILE = "kokoro-v1.0.onnx"
KOKORO_VOICES_FILE = "voices-v1.0.bin"
KOKORO_MODEL_DOWNLOAD = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/"
    f"{KOKORO_MODEL_REVISION}/{KOKORO_MODEL_FILE}"
)
KOKORO_VOICES_DOWNLOAD = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/"
    f"{KOKORO_MODEL_REVISION}/{KOKORO_VOICES_FILE}"
)
KOKORO_DEPENDENCIES = {
    "kokoro-onnx": "0.4.9",
}


def narrate_recording(run_dir, narration_path, *, cache_dir=None):
    """Validate narration clips against beat timing and write phrase-level captions."""
    plan, _ = validated_edit_plan(run_dir, run_dir / "edit/edl.json")
    if json.loads((run_dir / "edit/timeline.json").read_text()) != plan:
        raise ValueError("edit provenance or timing plan mismatch")
    narration = json.loads(narration_path.read_text())
    beats = _validate_narration_contract(plan, narration)
    contract_dir = narration_path.parent
    cache_root = run_dir / "edit" / "speech-cache" if cache_dir is None else Path(cache_dir)
    captions = []
    phrase_plan = []
    index = 1
    for beat_plan, beat_contract in zip(plan["beats"], beats, strict=True):
        phrases = []
        beat_start = beat_plan["output_start"]
        beat_end = beat_plan["output_end"]
        t = beat_start
        for phrase in beat_contract["phrases"]:
            clip = _resolve_clip(phrase["clip"], phrase["spoken"], contract_dir, cache_root)
            duration = _measure_wav_seconds(clip)
            if t + duration > beat_end + 1e-9:
                raise ValueError(
                    f"narration for beat {beat_plan['id']} exceeds beat duration {beat_end - beat_start:g}s"
                )
            end = t + duration
            entry = {
                "index": index,
                "beat": beat_plan["id"],
                "start": t,
                "end": end,
                "duration": duration,
                "caption": phrase["caption"],
                "spoken": phrase["spoken"],
                "clip": str(clip.resolve()),
            }
            captions.append(entry)
            phrases.append({k: v for k, v in entry.items() if k != "index"})
            t = end
            index += 1
        phrase_plan.append(
            {
                "id": beat_plan["id"],
                "output_start": beat_start,
                "output_end": beat_end,
                "phrases": phrases,
            }
        )
    destination = run_dir / "edit" / "narration"
    destination.mkdir(exist_ok=False)
    (destination / "phrases.json").write_text(
        json.dumps(
            {
                "version": 1,
                "model": {
                    "repo": KOKORO_MODEL_REPO,
                    "revision": KOKORO_MODEL_REVISION,
                    "dependencies": KOKORO_DEPENDENCIES,
                },
                "beats": phrase_plan,
            },
            indent=2,
        )
        + "\n"
    )
    (destination / "captions.srt").write_text(_format_srt(captions))


def prepared_narration_clips(run_dir, plan):
    """Load and validate prepared narration for production composition."""
    path = run_dir / "edit/narration/phrases.json"
    if not path.exists() and any(beat["narration"] for beat in plan["beats"]):
        raise ValueError("prepared narration is required for production")
    narration = (
        json.loads(path.read_text())
        if path.exists()
        else {
            "version": 1,
            "beats": [{**beat, "phrases": []} for beat in plan["beats"]],
        }
    )
    if narration["version"] != 1 or len(narration["beats"]) != len(plan["beats"]):
        raise ValueError("narration plan mismatch")
    clips = []
    for beat, speech in zip(plan["beats"], narration["beats"], strict=True):
        if (speech["id"], speech["output_start"], speech["output_end"]) != (
            beat["id"],
            beat["output_start"],
            beat["output_end"],
        ):
            raise ValueError("narration plan mismatch")
        phrases = speech["phrases"]
        captions = [phrase["caption"] for phrase in phrases]
        if beat["narration"] not in ("".join(captions), " ".join(c.strip() for c in captions)):
            raise ValueError("narration captions do not match reviewed edit")
        end = beat["output_start"]
        for phrase in phrases:
            clip = Path(phrase["clip"])
            measured = _measure_wav_seconds(clip)
            if (
                not math.isclose(phrase["start"], end, abs_tol=1e-8)
                or not math.isclose(phrase["duration"], measured, abs_tol=1e-8)
                or not math.isclose(phrase["end"], end + measured, abs_tol=1e-8)
                or phrase["end"] > beat["output_end"] + 1e-8
            ):
                raise ValueError("narration timing mismatch")
            clips.append((clip, end))
            end = phrase["end"]
    return clips


def _validate_narration_contract(plan, narration):
    if (
        not isinstance(narration, dict)
        or set(narration) != {"version", "beats"}
        or type(narration["version"]) is not int
        or narration["version"] != 1
        or not isinstance(narration["beats"], list)
        or len(narration["beats"]) != len(plan["beats"])
    ):
        raise ValueError("invalid narration contract")
    for beat_plan, beat_contract in zip(plan["beats"], narration["beats"], strict=True):
        if (
            not isinstance(beat_contract, dict)
            or set(beat_contract) != {"id", "phrases"}
            or beat_contract["id"] != beat_plan["id"]
            or not isinstance(beat_contract["phrases"], list)
        ):
            raise ValueError("invalid narration beat")
        for phrase in beat_contract["phrases"]:
            if (
                not isinstance(phrase, dict)
                or set(phrase) != {"caption", "spoken", "clip"}
                or not isinstance(phrase["caption"], str)
                or not phrase["caption"].strip()
                or not isinstance(phrase["spoken"], str)
                or not phrase["spoken"].strip()
                or not isinstance(phrase["clip"], dict)
                or set(phrase["clip"]) not in ({"wav"}, {"kokoro"})
            ):
                raise ValueError("invalid narration phrase")
            if "wav" in phrase["clip"] and not isinstance(phrase["clip"]["wav"], str):
                raise ValueError("invalid narration phrase")
            if "kokoro" in phrase["clip"] and not _kokoro_request(phrase["clip"]["kokoro"]):
                raise ValueError("invalid kokoro speech request")
        exact_caption = "".join(p["caption"] for p in beat_contract["phrases"])
        phrase_split_caption = " ".join(p["caption"].strip() for p in beat_contract["phrases"])
        if beat_plan["narration"] not in (exact_caption, phrase_split_caption):
            raise ValueError(f"captions for beat {beat_plan['id']} do not match reviewed narration")
    return narration["beats"]


def _kokoro_request(value):
    return (
        isinstance(value, dict)
        and set(value) in ({"voice", "speed"}, {"voice", "speed", "is_phonemes"})
        and type(value.get("is_phonemes", False)) is bool
        and isinstance(value["voice"], str)
        and value["voice"].strip()
        and type(value["speed"]) in (int, float)
        and math.isfinite(value["speed"])
        and value["speed"] > 0
    )


def _resolve_clip(clip, spoken, contract_dir, cache_root):
    if "wav" in clip:
        wav = contract_dir / clip["wav"]
        if not wav.is_file():
            raise ValueError(f"narration clip is missing: {clip['wav']}")
        return wav
    request = clip["kokoro"]
    speed = float(request["speed"])
    key = hashlib.sha256(
        json.dumps(
            {
                "spoken": spoken,
                **({"is_phonemes": True} if request.get("is_phonemes", False) else {}),
                "voice": request["voice"],
                "speed": format(speed, ".15g"),
                "model_repo": KOKORO_MODEL_REPO,
                "model_revision": KOKORO_MODEL_REVISION,
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    cache_root.mkdir(parents=True, exist_ok=True)
    target = cache_root / f"kokoro-{key}.wav"
    if target.exists():
        return target
    _synthesize_kokoro(
        target, spoken, request["voice"], speed, cache_root, request.get("is_phonemes", False)
    )
    return target


def _synthesize_kokoro(path, spoken, voice, speed, cache_root, is_phonemes):
    _require_pinned_kokoro_dependencies()
    try:
        from kokoro_onnx import Kokoro
    except ImportError as exc:
        raise ValueError("kokoro speech requires pinned narration dependencies") from exc
    model = _required_kokoro_asset(cache_root, KOKORO_MODEL_FILE, KOKORO_MODEL_DOWNLOAD)
    voices = _required_kokoro_asset(cache_root, KOKORO_VOICES_FILE, KOKORO_VOICES_DOWNLOAD)
    try:
        engine = Kokoro(str(model), str(voices))
        audio, sample_rate = engine.create(
            spoken, voice=voice, speed=float(speed), is_phonemes=is_phonemes
        )
    except Exception as exc:
        raise ValueError(f"kokoro speech synthesis failed: {exc}") from exc
    _write_wav(path, audio, sample_rate)


def _required_kokoro_asset(cache_root, filename, download_url):
    file_path = cache_root / filename
    if not file_path.is_file():
        raise ValueError(
            f"kokoro model asset is missing: {file_path}; "
            f"download {download_url} before offline narration"
        )
    return file_path


def _require_pinned_kokoro_dependencies():
    for dist, pinned in KOKORO_DEPENDENCIES.items():
        try:
            actual = importlib.metadata.version(dist)
        except importlib.metadata.PackageNotFoundError as exc:
            raise ValueError(f"missing narration dependency: {dist}=={pinned}") from exc
        if actual != pinned:
            raise ValueError(
                f"unsupported narration dependency: {dist}=={actual}; expected {pinned}"
            )


def _write_wav(path, samples, sample_rate):
    if type(sample_rate) is not int or sample_rate <= 0:
        raise ValueError("kokoro speech synthesis returned an invalid sample rate")
    frames = bytearray()
    for sample in samples:
        value = float(sample[0] if isinstance(sample, (tuple, list)) else sample)
        value = max(-1.0, min(1.0, value))
        frames.extend(struct.pack("<h", int(round(value * 32767))))
    with wave.open(str(path), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(sample_rate)
        clip.writeframes(frames)


def _measure_wav_seconds(path):
    try:
        with wave.open(str(path), "rb") as clip:
            frames = clip.getnframes()
            rate = clip.getframerate()
    except (wave.Error, OSError) as exc:
        raise ValueError(f"invalid wav narration clip: {path}") from exc
    if rate <= 0:
        raise ValueError(f"invalid wav narration clip: {path}")
    return frames / rate


def _format_srt(entries):
    lines = []
    for item in entries:
        lines.extend(
            [
                str(item["index"]),
                f"{_srt_time(item['start'])} --> {_srt_time(item['end'])}",
                item["caption"],
                "",
            ]
        )
    return "\n".join(lines)


def _srt_time(seconds):
    total_ms = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"
