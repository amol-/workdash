"""Tests for per-pane TMPDIR cleanup."""

from __future__ import annotations

import os
import threading
import time

from workdash import tmpdir


def test_cleanup_removes_only_expired_orphaned_tmpdirs(tmp_path, monkeypatch):
    """One act verifies: old orphan removed, old active pane kept, plugin id removed, young kept."""
    root = tmp_path / "workdash-8765"
    root.mkdir()
    old = time.time() - tmpdir.GRACE_PERIOD_SECONDS - 60
    for name in ("99", "42", "7"):  # old orphan, old active pane, old plugin-pane id
        d = root / name
        d.mkdir()
        os.utime(d, (old, old))
    (root / "100").mkdir()  # young, within grace period
    monkeypatch.setattr(tmpdir, "tmpdir_root", lambda _: root)
    monkeypatch.setattr(
        tmpdir.launcher.Zellij,
        "load_zellij_panes",
        lambda _: [
            {"id": 42, "is_plugin": False},  # live agent pane protects its dir
            {"id": 7, "is_plugin": True},  # plugin pane does not
        ],
    )
    tmpdir.cleanup_orphaned_tmpdirs("workdash-8765")
    assert sorted(p.name for p in root.iterdir()) == ["100", "42"]


def test_cleanup_handles_missing_root(tmp_path, monkeypatch):
    monkeypatch.setattr(tmpdir, "tmpdir_root", lambda _: tmp_path / "nonexistent")
    # Should not raise
    tmpdir.cleanup_orphaned_tmpdirs("workdash-8765")


def test_tmpdir_cleaner_start_stop(monkeypatch):
    calls = []
    called = threading.Event()

    def fake_cleanup(session_name):
        calls.append(session_name)
        called.set()

    monkeypatch.setattr(tmpdir, "cleanup_orphaned_tmpdirs", fake_cleanup)
    monkeypatch.setattr(tmpdir, "CLEANUP_INTERVAL_SECONDS", 0.01)

    cleaner = tmpdir.TmpdirCleaner("workdash-8765")
    cleaner.start()
    assert called.wait(timeout=2), "cleanup was never called"
    cleaner.stop()
    cleaner._worker.join(timeout=2)
    assert all(c == "workdash-8765" for c in calls)

    # After stop and join, no more calls can happen
    call_count = len(calls)
    time.sleep(0.05)
    assert len(calls) == call_count


def test_tmpdir_cleaner_survives_cleanup_failure(monkeypatch):
    calls = []
    call_count = 0

    def flaky_cleanup(session_name):
        nonlocal call_count
        calls.append(session_name)
        call_count += 1
        if call_count == 1:
            raise RuntimeError("transient failure")

    monkeypatch.setattr(tmpdir, "cleanup_orphaned_tmpdirs", flaky_cleanup)
    monkeypatch.setattr(tmpdir, "CLEANUP_INTERVAL_SECONDS", 0.01)

    cleaner = tmpdir.TmpdirCleaner("workdash-8765")
    cleaner.start()
    # Wait until at least 2 calls have happened (first failed, second should succeed)
    deadline = time.monotonic() + 2
    while len(calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    cleaner.stop()
    cleaner._worker.join(timeout=2)
    assert len(calls) >= 2, "cleaner thread died after first failure"
