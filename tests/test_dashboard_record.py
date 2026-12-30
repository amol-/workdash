"""Per-session dashboard records."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from workdash.dashboard_record import DashboardRecord, DashboardRecords


@pytest.fixture(autouse=True)
def _default_socket_namespace(monkeypatch):
    monkeypatch.delenv("ZELLIJ_SOCKET_DIR", raising=False)
    monkeypatch.delenv("TMPDIR", raising=False)
    if sys.platform == "linux":
        monkeypatch.setenv("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")


@pytest.fixture
def sessions_dir(tmp_path):
    """The unscoped record directory the shared config-read seam derives."""

    return tmp_path / "data" / "sessions"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux runtime socket selection")
def test_tmp_socket_keeps_its_address_when_user_runtime_directory_appears() -> None:
    runtime = Path(f"/run/user/{os.getuid()}")
    saved = DashboardRecord("project", None, "127.0.0.1:9432")
    # Before login there is no XDG_RUNTIME_DIR, so Zellij uses its per-user temp socket.
    records = DashboardRecords(environ={})
    with records.dashboard_registration(saved, previous=None):
        pass

    # Login adds XDG_RUNTIME_DIR; the temp-socket record keeps its own namespace.
    assert DashboardRecords(environ={}).load(saved.session) == saved
    assert (
        DashboardRecords(environ={"ZELLIJ_SOCKET_DIR": f"/tmp/zellij-{os.getuid()}"}).load(
            saved.session
        )
        == saved
    )
    assert DashboardRecords(environ={"XDG_RUNTIME_DIR": str(runtime)}).load(saved.session) is None


def test_the_store_publishes_the_approved_address_without_consulting_the_environment(
    monkeypatch, sessions_dir
):
    monkeypatch.setenv("WORKDASH_SESSION_ADDRESS", "other:1")
    records = DashboardRecords()
    with records.dashboard_registration(
        DashboardRecord("work/dash", os.getpid(), "a:1"), previous=None
    ):
        pass

    assert records.load("work/dash") == DashboardRecord(
        session="work/dash", pid=None, address="a:1"
    )
    assert records.load("work_dash") is None
    assert (sessions_dir / "work%2Fdash.json").exists()


def test_changed_record_cannot_be_overwritten_or_cleared(sessions_dir) -> None:
    records = DashboardRecords()
    with records.dashboard_registration(
        DashboardRecord("project", os.getpid(), "127.0.0.1:9432", "3"), previous=None
    ):
        original = records.load("project")
        registration = records.dashboard_registration(original, previous=original)
        path = sessions_dir / "project.json"
        raw = json.loads(path.read_text())
        raw["dashboard"]["pane_id"] = "4"
        path.write_text(json.dumps(raw))

        with (
            pytest.raises(RuntimeError, match="address record.*changed under you; retry"),
            registration,
        ):
            pytest.fail("overwrote a changed record")
    assert records.load("project") == DashboardRecord(
        "project", original.pid, original.address, "4"
    )


def test_a_failed_quit_time_cleanup_leaves_the_record_without_raising(monkeypatch) -> None:
    records = DashboardRecords()
    record = DashboardRecord("project", os.getpid(), "127.0.0.1:9432")
    with records.dashboard_registration(record, previous=None):
        monkeypatch.setattr(records, "_save", Mock(side_effect=PermissionError("denied")))
    assert records.load("project") == record


@pytest.mark.parametrize("unlink_fails", [False, True], ids=["removed", "denied"])
def test_discarding_an_unchanged_record_preserves_unlink_errors(monkeypatch, unlink_fails) -> None:
    records = DashboardRecords()
    stale = DashboardRecord("project", None, "127.0.0.1:9432")
    with records.dashboard_registration(stale, previous=None):
        pass

    if unlink_fails:
        error = PermissionError("permission denied")
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", Mock(side_effect=error))
            with pytest.raises(RuntimeError, match="stale Workdash address record.*project") as exc:
                records.discard_if_unchanged(stale.session, stale)
        assert exc.value.__cause__ is error
        assert records.load("project") == stale
    else:
        records.discard_if_unchanged(stale.session, stale)
        assert records.load("project") is None


@pytest.mark.parametrize(
    "document",
    [
        "not json",
        json.dumps([1, 2]),
        json.dumps({"session": "project", "dashboard": {"pid": 1, "address": "a:1"}}),
        json.dumps(
            {"schema_version": 2, "session": "project", "dashboard": {"pid": 1, "address": "a:1"}}
        ),
        json.dumps(
            {"schema_version": 1, "session": "other", "dashboard": {"pid": 1, "address": "a:1"}}
        ),
        json.dumps({"schema_version": 1, "session": "project", "dashboard": "nope"}),
        json.dumps(
            {"schema_version": 1, "session": "project", "dashboard": {"pid": "1", "address": "a:1"}}
        ),
        json.dumps(
            {"schema_version": 1, "session": "project", "dashboard": {"pid": 0, "address": "a:1"}}
        ),
        json.dumps(
            {"schema_version": 1, "session": "project", "dashboard": {"pid": 1, "address": ""}}
        ),
    ],
)
def test_a_malformed_record_loads_as_no_record(document, sessions_dir) -> None:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "project.json").write_text(document, encoding="utf-8")

    assert DashboardRecords().load("project") is None


def test_session_names_that_differ_only_in_separators_keep_their_own_records() -> None:
    records = DashboardRecords()
    with (
        records.dashboard_registration(DashboardRecord("foo", os.getpid(), "a:1"), previous=None),
        records.dashboard_registration(DashboardRecord("foo-", os.getpid(), "a:2"), previous=None),
    ):
        assert records.load("foo") == DashboardRecord(session="foo", pid=os.getpid(), address="a:1")
        assert records.load("foo-") == DashboardRecord(
            session="foo-", pid=os.getpid(), address="a:2"
        )


def test_pane_id_round_trips_and_old_records_remain_usable(sessions_dir):
    records = DashboardRecords()
    with records.dashboard_registration(
        DashboardRecord("project", os.getpid(), "a:1", "3"), previous=None
    ):
        assert records.load("project").pane_id == "3"
        path = sessions_dir / "project.json"
        raw = json.loads(path.read_text())
        del raw["dashboard"]["pane_id"]
        path.write_text(json.dumps(raw))
        assert records.load("project").pane_id is None


def test_dashboard_records_without_a_workdir_have_no_directory(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}")
    monkeypatch.setattr("workdash.dashboard_record.CONFIG_PATH", config_path)

    records = DashboardRecords()

    assert records.load("workdash-8765") is None
    with pytest.raises(RuntimeError, match="no workdir is configured"):
        with records.dashboard_registration(
            DashboardRecord("workdash-8765", None, "127.0.0.1:8765"), previous=None
        ):
            pass


def test_dashboard_records_tolerate_a_corrupt_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{not json")
    monkeypatch.setattr("workdash.dashboard_record.CONFIG_PATH", config_path)

    records = DashboardRecords()

    assert records.load("workdash-8765") is None


def test_dashboard_records_tolerate_an_unresolvable_workdir(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"workdir": "~nonexistent-user-xyz/wrk"}))
    monkeypatch.setattr("workdash.dashboard_record.CONFIG_PATH", config_path)

    records = DashboardRecords()

    assert records.load("workdash-8765") is None
    with pytest.raises(RuntimeError, match="no workdir is configured"):
        with records.dashboard_registration(
            DashboardRecord("workdash-8765", None, "127.0.0.1:8765"), previous=None
        ):
            pass


def test_assistant_records_tolerate_an_unresolvable_workdir(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"workdir": "~nonexistent-user-xyz/wrk"}))
    monkeypatch.setattr("workdash.dashboard_record.CONFIG_PATH", config_path)

    records = DashboardRecords()

    assert records.load("workdash-8765") is None
    assert records.load_assistant("workdash-8765") is None
    with pytest.raises(RuntimeError, match="no workdir is configured"):
        records.save_assistant("workdash-8765", "tag", "terminal_1")


def test_a_record_in_the_legacy_config_dir_is_neither_read_nor_moved(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"workdir": str(tmp_path / "wrk")}))
    monkeypatch.setattr("workdash.dashboard_record.CONFIG_PATH", config_path)
    document = {
        "schema_version": 1,
        "session": "workdash-8765",
        "dashboard": {"pid": 4242, "address": "127.0.0.1:8765", "pane_id": "3"},
    }
    content = json.dumps(document)
    legacy_record = tmp_path / "sessions" / "workdash-8765.json"
    legacy_record.parent.mkdir(parents=True)
    legacy_record.write_text(content)

    records = DashboardRecords()

    assert records.load("workdash-8765") is None
    assert legacy_record.read_text() == content
