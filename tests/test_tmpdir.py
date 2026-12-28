"""Tests for per-pane TMPDIR cleanup."""

from __future__ import annotations

import os
import time

from workdash import tmpdir


def test_tmpdir_root_uses_session_name(tmp_path, monkeypatch):
    monkeypatch.setattr(tmpdir, "Path", lambda p: tmp_path / p.lstrip("/"))
    assert tmpdir.tmpdir_root("workdash-8765") == tmp_path / "tmp/workdash-8765"


def test_cleanup_removes_orphaned_directories(tmp_path, monkeypatch):
    root = tmp_path / "workdash-8765"
    root.mkdir()
    # An orphaned directory older than the grace period
    orphan = root / "99"
    orphan.mkdir()
    old_time = time.time() - tmpdir.GRACE_PERIOD_SECONDS - 60
    os.utime(orphan, (old_time, old_time))
    # An active pane's directory
    active = root / "42"
    active.mkdir()
    # A young orphaned directory (within grace period)
    young = root / "100"
    young.mkdir()

    monkeypatch.setattr(tmpdir, "tmpdir_root", lambda _: root)
    monkeypatch.setattr(
        tmpdir.launcher.Zellij,
        "load_zellij_panes",
        lambda _: [{"id": 42, "is_plugin": False}],
    )

    tmpdir.cleanup_orphaned_tmpdirs("workdash-8765")

    assert not orphan.exists()
    assert active.exists()
    assert young.exists()


def test_cleanup_keeps_active_pane_directories(tmp_path, monkeypatch):
    root = tmp_path / "workdash-8765"
    root.mkdir()
    active = root / "42"
    active.mkdir()
    old_time = time.time() - tmpdir.GRACE_PERIOD_SECONDS - 60
    os.utime(active, (old_time, old_time))

    monkeypatch.setattr(tmpdir, "tmpdir_root", lambda _: root)
    monkeypatch.setattr(
        tmpdir.launcher.Zellij,
        "load_zellij_panes",
        lambda _: [{"id": 42, "is_plugin": False}],
    )

    tmpdir.cleanup_orphaned_tmpdirs("workdash-8765")
    assert active.exists()


def test_cleanup_ignores_plugin_panes(tmp_path, monkeypatch):
    root = tmp_path / "workdash-8765"
    root.mkdir()
    # A directory whose ID matches a plugin pane should be removed
    plugin_dir = root / "7"
    plugin_dir.mkdir()
    old_time = time.time() - tmpdir.GRACE_PERIOD_SECONDS - 60
    os.utime(plugin_dir, (old_time, old_time))

    monkeypatch.setattr(tmpdir, "tmpdir_root", lambda _: root)
    monkeypatch.setattr(
        tmpdir.launcher.Zellij,
        "load_zellij_panes",
        lambda _: [{"id": 7, "is_plugin": True}],
    )

    tmpdir.cleanup_orphaned_tmpdirs("workdash-8765")
    assert not plugin_dir.exists()


def test_cleanup_handles_missing_root(tmp_path, monkeypatch):
    monkeypatch.setattr(tmpdir, "tmpdir_root", lambda _: tmp_path / "nonexistent")
    # Should not raise
    tmpdir.cleanup_orphaned_tmpdirs("workdash-8765")


def test_tmpdir_cleaner_start_stop(monkeypatch):
    calls = []

    def fake_cleanup(session_name):
        calls.append(session_name)

    monkeypatch.setattr(tmpdir, "cleanup_orphaned_tmpdirs", fake_cleanup)
    monkeypatch.setattr(tmpdir, "CLEANUP_INTERVAL_SECONDS", 0.01)

    cleaner = tmpdir.TmpdirCleaner("workdash-8765")
    cleaner.start()
    time.sleep(0.05)
    cleaner.stop()
    time.sleep(0.02)
    assert len(calls) >= 1
    assert all(c == "workdash-8765" for c in calls)

    # After stop, no more calls
    call_count = len(calls)
    time.sleep(0.05)
    assert len(calls) == call_count
