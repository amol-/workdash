"""Per-session dashboard records."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest

from workdash import dashboard_record
from workdash.dashboard_record import DashboardRecord, DashboardRecords


@pytest.fixture(autouse=True)
def _default_socket_namespace(monkeypatch):
    monkeypatch.delenv("ZELLIJ_SOCKET_DIR", raising=False)
    monkeypatch.delenv("TMPDIR", raising=False)
    if sys.platform == "linux":
        monkeypatch.setenv("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")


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


def test_tab_ownership_survives_reopen_but_not_fresh_start_or_socket_change(tmp_path) -> None:
    session = "workdash-9432"
    env = {"ZELLIJ_SOCKET_DIR": str(tmp_path / "sockets")}
    records = DashboardRecords(environ=env)
    token = records.tab_owner_token(session, create=True)
    assert token
    assert DashboardRecords(environ=env).tab_owner_token(session) == token
    other = DashboardRecords(environ={"ZELLIJ_SOCKET_DIR": str(tmp_path / "other-sockets")})
    assert other.tab_owner_token(session) is None

    records.discard_if_unchanged(session, None)
    assert records.tab_owner_token(session) is None
    assert records.tab_owner_token(session, create=True) != token


def test_tab_ownership_is_separate_for_sessions_in_the_same_socket_directory(tmp_path):
    records = DashboardRecords(environ={"ZELLIJ_SOCKET_DIR": str(tmp_path / "sockets")})
    first, second = "workdash-9432", "workdash-9433"
    assert records.tab_owner_token(first) is None
    assert records.tab_owner_token(second) is None

    first_token = records.tab_owner_token(first, create=True)
    second_token = records.tab_owner_token(second, create=True)
    assert first_token and second_token and first_token != second_token

    records.discard_if_unchanged(first, None)
    assert records.tab_owner_token(first) is None
    assert records.tab_owner_token(second) == second_token


def test_concurrent_first_creators_use_the_same_tab_ownership_token(tmp_path, monkeypatch):
    env = {"ZELLIJ_SOCKET_DIR": str(tmp_path / "sockets")}
    session = "workdash-9432"
    ready = Barrier(2, timeout=5)
    generate_token = dashboard_record.secrets.token_hex

    def generate_after_both_miss(size):
        ready.wait()
        return generate_token(size)

    monkeypatch.setattr(dashboard_record.secrets, "token_hex", generate_after_both_miss)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(DashboardRecords(environ=env).tab_owner_token, session, create=True)
        second = pool.submit(DashboardRecords(environ=env).tab_owner_token, session, create=True)
        token = first.result()
        assert token and second.result() == token
    assert DashboardRecords(environ=env).tab_owner_token(session) == token


def test_the_store_publishes_the_approved_address_without_consulting_the_environment(
    monkeypatch,
) -> None:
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
    assert (dashboard_record.SESSIONS_DIR / "work%2Fdash.json").exists()


def test_changed_record_cannot_be_overwritten_or_cleared() -> None:
    records = DashboardRecords()
    original = DashboardRecord("project", os.getpid(), "127.0.0.1:9432")
    replacement = DashboardRecord("project", os.getpid() + 1, original.address)
    with records.dashboard_registration(original, previous=None):
        registration = records.dashboard_registration(original, previous=original)
        path = dashboard_record.SESSIONS_DIR / "project.json"
        raw = json.loads(path.read_text())
        raw["dashboard"]["pid"] = replacement.pid
        path.write_text(json.dumps(raw))

        with (
            pytest.raises(RuntimeError, match="address record.*changed under you; retry"),
            registration,
        ):
            pytest.fail("overwrote a changed record")
    assert records.load("project") == replacement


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
def test_a_malformed_record_loads_as_no_record(document) -> None:
    dashboard_record.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    (dashboard_record.SESSIONS_DIR / "project.json").write_text(document, encoding="utf-8")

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


def test_legacy_record_with_a_pane_id_still_supplies_the_address():
    records = DashboardRecords()
    record = DashboardRecord("project", os.getpid(), "a:1")
    with records.dashboard_registration(record, previous=None):
        path = dashboard_record.SESSIONS_DIR / "project.json"
        raw = json.loads(path.read_text())
        assert "pane_id" not in raw["dashboard"]
        raw["dashboard"]["pane_id"] = "3"
        path.write_text(json.dumps(raw))
        assert records.load("project") == record
    assert records.load("project") == DashboardRecord("project", None, record.address)
