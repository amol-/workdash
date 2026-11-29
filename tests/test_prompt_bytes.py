"""The exact bytes of every prompt, which the golden comparison cannot see.

``test_prompts`` collapses whitespace, so a change to wrapping, blank lines or a
trailing newline reaches agents without failing there. Regenerate the recorded
fingerprints with ``WORKDASH_UPDATE_PROMPTS=1 pytest tests/test_prompt_bytes.py``.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from test_prompts import PROMPTS

FINGERPRINTS = Path(__file__).parent / "prompt_digests.txt"


def _read() -> dict[str, tuple[int, str]]:
    rows = (line.split() for line in FINGERPRINTS.read_text(encoding="utf-8").splitlines())
    return {name: (int(length), digest) for name, length, digest in rows}


def _fingerprint(text: str) -> tuple[int, str]:
    return len(text.encode("utf-8")), hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("name", sorted(PROMPTS))
def test_prompt_bytes_are_frozen(name: str) -> None:
    text = PROMPTS[name]()
    fingerprints = _read()
    if os.environ.get("WORKDASH_UPDATE_PROMPTS") == "1":
        fingerprints[name] = _fingerprint(text)
        FINGERPRINTS.write_text(
            "".join(
                f"{key} {length} {digest}\n"
                for key, (length, digest) in sorted(fingerprints.items())
            ),
            encoding="utf-8",
        )
        return

    length, digest = fingerprints[name]
    actual = _fingerprint(text)
    assert actual == (length, digest), (
        f"{name} renders {actual[0]} bytes instead of {length}. "
        "Refresh tests/prompt_digests.txt with "
        "WORKDASH_UPDATE_PROMPTS=1 pytest tests/test_prompt_bytes.py"
    )
