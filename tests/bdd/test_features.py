"""Auto-generate one pytest test per scenario under ``features/``.

Every ``Scenario`` in every ``.feature`` file becomes a pytest test via
``pytest_bdd.scenarios``. Tests whose steps are not yet implemented fail
with ``StepDefinitionNotFoundError`` — the intended signal to drive
implementation from the spec.
"""

from __future__ import annotations

from pathlib import Path

from pytest_bdd import given, scenarios, then, when

scenarios(str(Path(__file__).resolve().parents[2] / "features"))


@given('a reviewed video edit with narration "Echo"', target_fixture="video_run")
def video_run(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from test_video_narration import _build_run

    return _build_run(tmp_path, narration_text="Echo")


@given('a narration phrase with caption "Echo" and phonetic spoken input "ˈɛkoʊ"')
def phonetic_phrase(tmp_path):
    import json

    (tmp_path / "narration.json").write_text(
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
                            }
                        ],
                    }
                ],
            }
        )
    )


@when("the director prepares offline narration")
def prepare_narration(video_run, tmp_path, monkeypatch):
    import sys
    from unittest.mock import MagicMock

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "video"))
    import narration

    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / narration.KOKORO_MODEL_FILE).touch()
    (cache / narration.KOKORO_VOICES_FILE).touch()
    engine = MagicMock()
    engine.create.side_effect = lambda spoken, voice, speed, is_phonemes: (
        [0.5, -0.5] if spoken == "ˈɛkoʊ" and is_phonemes else [0.0, 0.0],
        1000,
    )
    monkeypatch.setattr(narration.importlib.metadata, "version", lambda _: "0.4.9")
    monkeypatch.setitem(
        sys.modules, "kokoro_onnx", MagicMock(Kokoro=MagicMock(return_value=engine))
    )
    narration.narrate_recording(video_run, tmp_path / "narration.json", cache_dir=cache)


@then("the speech uses the supplied phonetic pronunciation")
def phonetic_speech(video_run):
    import json
    import struct
    import wave

    phrases = json.loads((video_run / "edit/narration/phrases.json").read_text())
    clip = phrases["beats"][0]["phrases"][0]["clip"]
    with wave.open(clip, "rb") as audio:
        assert struct.unpack("<2h", audio.readframes(2)) == (16384, -16384)


@then('the caption remains "Echo"')
def caption_unchanged(video_run):
    assert (video_run / "edit/narration/captions.srt").read_text().endswith("Echo\n")
