import hashlib
import json
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "video/generate.py"


def _write_silence(path, milliseconds, sample_rate=1000):
    frames = int(milliseconds * sample_rate / 1000)
    with wave.open(str(path), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(sample_rate)
        clip.writeframes(b"".join(struct.pack("<h", 0) for _ in range(frames)))


def _build_run(tmp_path, narration_text="First phrase. Second phrase."):
    run = tmp_path / "run"
    raw = run / "raw"
    raw.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps({"version": 1, "status": "captured", "mode": "live"})
    )
    (raw / "session-01.cast").write_text(
        "\n".join(
            map(
                json.dumps,
                [
                    {"version": 2},
                    [0, "m", "a"],
                    [1.2, "m", "b"],
                ],
            )
        )
        + "\n"
    )
    (raw / "timeline.jsonl").write_text(json.dumps({"t": 1.2, "kind": "capture_end"}) + "\n")
    (raw / "evidence.jsonl").write_text("")
    files = [
        raw / "session-01.cast",
        raw / "timeline.jsonl",
        raw / "evidence.jsonl",
        run / "manifest.json",
    ]
    (raw / "sha256sums.txt").write_text(
        "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {'../manifest.json' if path.parent == run else path.name}\n"
            for path in files
        )
    )
    edl = tmp_path / "edl.json"
    edl.write_text(
        json.dumps(
            {
                "version": 1,
                "reviewed": True,
                "beats": [
                    {
                        "id": "one",
                        "source": "session-01",
                        "in": {"marker": "a", "offset": 0},
                        "out": {"marker": "b", "offset": 0},
                        "speed": 1,
                        "hold": 0.5,
                        "narration": {"nonfactual": True, "text": narration_text},
                        "evidence": [],
                        "preview": False,
                    }
                ],
            }
        )
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "edit", str(edl), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return run


@pytest.mark.parametrize(
    ("narration_text", "spoken"),
    [
        (
            "First phrase. Second phrase.",
            ["fɝːst freɪz", "sɛkənd freɪz"],
        ),
        (
            "First phrase.Second phrase.",
            ["First phrase", "Second phrase"],
        ),
    ],
)
def test_narrate_with_wav_clips_writes_srt_and_phrase_plan(
    tmp_path, narration_text, spoken, monkeypatch
):
    run = _build_run(tmp_path, narration_text=narration_text)
    clips = tmp_path / "clips"
    clips.mkdir()
    _write_silence(clips / "first.wav", 600)
    _write_silence(clips / "second.wav", 500)
    contract = tmp_path / "narration.json"
    contract.write_text(
        json.dumps(
            {
                "version": 1,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {
                                "caption": "First phrase.",
                                "spoken": spoken[0],
                                "clip": {"wav": "clips/first.wav"},
                            },
                            {
                                "caption": "Second phrase.",
                                "spoken": spoken[1],
                                "clip": {"wav": "clips/second.wav"},
                            },
                        ],
                    }
                ],
            }
        )
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "narrate", str(contract), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "phrase-level captions" in result.stdout
    phrases = json.loads((run / "edit/narration/phrases.json").read_text())
    beat = phrases["beats"][0]
    assert [(item["start"], item["end"], item["caption"]) for item in beat["phrases"]] == [
        (0, 0.6, "First phrase."),
        (0.6, 1.1, "Second phrase."),
    ]
    assert [item["spoken"] for item in beat["phrases"]] == spoken
    monkeypatch.syspath_prepend(str(ROOT / "video"))
    from narration import prepared_narration_clips

    plan = json.loads((run / "edit/timeline.json").read_text())
    assert prepared_narration_clips(run, plan) == [
        (clips / "first.wav", 0),
        (clips / "second.wav", 0.6),
    ]
    _write_silence(clips / "first.wav", 700)
    with pytest.raises(ValueError, match="narration timing mismatch"):
        prepared_narration_clips(run, plan)
    assert (run / "edit/narration/captions.srt").read_text() == (
        "1\n"
        "00:00:00,000 --> 00:00:00,600\n"
        "First phrase.\n\n"
        "2\n"
        "00:00:00,600 --> 00:00:01,100\n"
        "Second phrase.\n"
    )


@pytest.mark.parametrize(
    ("contract", "error"),
    [
        (
            {
                "version": True,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {
                                "caption": "First phrase.",
                                "spoken": "First phrase",
                                "clip": {"wav": "clips/long.wav"},
                            },
                            {
                                "caption": "Second phrase.",
                                "spoken": "Second phrase",
                                "clip": {"wav": "clips/long.wav"},
                            },
                        ],
                    }
                ],
            },
            "invalid narration contract",
        ),
        (
            {
                "version": 1,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {
                                "caption": "Different",
                                "spoken": "Different",
                                "clip": {"wav": "clips/long.wav"},
                            }
                        ],
                    }
                ],
            },
            "do not match reviewed narration",
        ),
        (
            {
                "version": 1,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {
                                "caption": "First phrase.",
                                "spoken": "First phrase",
                                "clip": {"wav": "clips/long.wav"},
                            },
                            {
                                "caption": "Second phrase.",
                                "spoken": "Second phrase",
                                "clip": {"wav": "clips/long.wav"},
                            },
                        ],
                    }
                ],
            },
            "exceeds beat duration",
        ),
    ],
)
def test_narrate_rejects_mismatch_and_overflow(tmp_path, contract, error):
    run = _build_run(tmp_path)
    clips = tmp_path / "clips"
    clips.mkdir()
    _write_silence(clips / "long.wav", 900)
    path = tmp_path / "narration.json"
    path.write_text(json.dumps(contract))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "narrate", str(path), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert error in result.stdout
    assert not (run / "edit/narration").exists()


def test_narrate_revalidates_saved_plan(tmp_path):
    run = _build_run(tmp_path, narration_text="Only phrase.")
    clip = tmp_path / "clip.wav"
    _write_silence(clip, 500)
    contract = tmp_path / "narration.json"
    contract.write_text(
        json.dumps(
            {
                "version": 1,
                "beats": [
                    {
                        "id": "one",
                        "phrases": [
                            {
                                "caption": "Only phrase.",
                                "spoken": "Only phrase",
                                "clip": {"wav": "clip.wav"},
                            }
                        ],
                    }
                ],
            }
        )
    )
    timeline = run / "edit/timeline.json"
    data = json.loads(timeline.read_text())
    data["beats"][0]["hold"] = 1
    timeline.write_text(json.dumps(data))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "narrate", str(contract), "--run-dir", str(run)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "timing plan mismatch" in result.stdout


def test_kokoro_narrate_uses_local_assets_and_cache(tmp_path, monkeypatch):
    run = _build_run(tmp_path, narration_text="Echo Echo Echo")
    monkeypatch.syspath_prepend(str(ROOT / "video"))
    import narration

    cache = tmp_path / "cache"
    cache.mkdir()
    model = cache / narration.KOKORO_MODEL_FILE
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(b"onnx")
    voices = cache / narration.KOKORO_VOICES_FILE
    voices.parent.mkdir(parents=True, exist_ok=True)
    voices.write_bytes(b"voices")

    calls = {"versions": []}

    def fake_version(dist):
        calls["versions"].append(dist)
        return narration.KOKORO_DEPENDENCIES[dist]

    class FakeKokoro:
        def __init__(self, model_path, voices_path):
            calls["kokoro_init"] = (model_path, voices_path)

        def create(self, spoken, voice, speed, is_phonemes=False):
            calls.setdefault("kokoro_create", []).append((spoken, voice, speed, is_phonemes))
            return [0.0, 0.1], 1000

    monkeypatch.setattr(narration.importlib.metadata, "version", fake_version)
    monkeypatch.setitem(
        sys.modules, "kokoro_onnx", type("KokoroModule", (), {"Kokoro": FakeKokoro})
    )

    contract = tmp_path / "narration.json"
    contract.write_text(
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
                            },
                            {
                                "caption": "Echo",
                                "spoken": "ˈɛkoʊ",
                                "clip": {
                                    "kokoro": {
                                        "voice": "af_heart",
                                        "speed": 1.0,
                                        "is_phonemes": True,
                                    }
                                },
                            },
                            {
                                "caption": "Echo",
                                "spoken": "ˈɛkoʊ",
                                "clip": {"kokoro": {"voice": "af_heart", "speed": 1}},
                            },
                        ],
                    }
                ],
            }
        )
    )

    narration.narrate_recording(run, contract, cache_dir=cache)

    assert calls["versions"] == ["kokoro-onnx", "kokoro-onnx"]
    assert calls["kokoro_init"] == (str(model), str(voices))
    assert calls["kokoro_create"] == [
        ("ˈɛkoʊ", "af_heart", 1.0, True),
        ("ˈɛkoʊ", "af_heart", 1.0, False),
    ]
    phrases = json.loads((run / "edit/narration/phrases.json").read_text())["beats"][0]["phrases"]
    assert phrases[0]["clip"] == phrases[1]["clip"]
    assert phrases[0]["clip"] != phrases[2]["clip"]
    assert [phrase["caption"] for phrase in phrases] == ["Echo"] * 3
    assert (run / "edit/narration/captions.srt").read_text().count("Echo") == 3


def test_kokoro_narrate_requires_pinned_dependencies(tmp_path, monkeypatch):
    run = _build_run(tmp_path, narration_text="Echo")
    monkeypatch.syspath_prepend(str(ROOT / "video"))
    import narration

    monkeypatch.setattr(narration.importlib.metadata, "version", lambda _: "0.0.0")

    contract = tmp_path / "narration.json"
    contract.write_text(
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
                                "clip": {"kokoro": {"voice": "af_heart", "speed": 1}},
                            }
                        ],
                    }
                ],
            }
        )
    )

    with pytest.raises(ValueError, match="unsupported narration dependency"):
        narration.narrate_recording(run, contract, cache_dir=tmp_path / "cache")


def test_kokoro_narrate_fails_clearly_when_assets_are_missing(tmp_path, monkeypatch):
    run = _build_run(tmp_path, narration_text="Echo")
    monkeypatch.syspath_prepend(str(ROOT / "video"))
    import narration

    monkeypatch.setattr(
        narration.importlib.metadata,
        "version",
        lambda _: narration.KOKORO_DEPENDENCIES["kokoro-onnx"],
    )
    calls = {"kokoro_init": 0}

    class FakeKokoro:
        def __init__(self, model_path, voices_path):
            calls["kokoro_init"] += 1

    monkeypatch.setitem(
        sys.modules,
        "kokoro_onnx",
        type("KokoroModule", (), {"Kokoro": FakeKokoro}),
    )

    contract = tmp_path / "narration.json"
    contract.write_text(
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
                                "clip": {"kokoro": {"voice": "af_heart", "speed": 1}},
                            }
                        ],
                    }
                ],
            }
        )
    )

    with pytest.raises(ValueError, match="kokoro model asset is missing") as error:
        narration.narrate_recording(run, contract, cache_dir=tmp_path / "cache")

    message = str(error.value)
    assert narration.KOKORO_MODEL_FILE in message
    assert narration.KOKORO_MODEL_DOWNLOAD in message
    assert "before offline narration" in message
    assert calls["kokoro_init"] == 0


def test_narrate_cli_wires_cache_dir_to_narration(tmp_path, monkeypatch, capsys):
    import importlib.util
    import types

    spec = importlib.util.spec_from_file_location("video_generate", ROOT / "video/generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    calls = {}

    def fake_narrate_recording(run_dir, narration_path, *, cache_dir=None):
        calls["args"] = (run_dir, narration_path, cache_dir)

    fake_narration = types.ModuleType("narration")
    fake_narration.narrate_recording = fake_narrate_recording
    monkeypatch.setitem(sys.modules, "narration", fake_narration)

    run = tmp_path / "run"
    run.mkdir()
    contract = tmp_path / "narration.json"
    contract.write_text("{}")
    cache = tmp_path / "cache"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "generate.py",
            "narrate",
            str(contract),
            "--run-dir",
            str(run),
            "--cache-dir",
            str(cache),
        ],
    )

    assert module.main() == 0
    assert calls["args"] == (run, contract, cache)
    output = capsys.readouterr()
    assert (
        output.out
        == "Narration prepared offline with measured clip timing and phrase-level captions.\n"
    )
    assert output.err == ""
