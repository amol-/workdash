"""Per-session dashboard records."""

import json

import pytest

from workdash import dashboard_record


def test_a_saved_record_answers_for_its_session_only() -> None:
    records = dashboard_record.DashboardRecords()
    records.register_dashboard(
        dashboard_record.DashboardRecord(session="work/dash", pid=42, address="a:1")
    )

    assert records.load("work/dash") == dashboard_record.DashboardRecord(
        session="work/dash", pid=42, address="a:1"
    )
    assert records.load("work_dash") is None
    assert (dashboard_record.SESSIONS_DIR / "work%2Fdash.json").exists()


def test_registering_a_dashboard_at_another_address_preserves_the_existing_record() -> None:
    records = dashboard_record.DashboardRecords()
    original = dashboard_record.DashboardRecord("project", 42, "127.0.0.1:9432", "3")
    records.register_dashboard(original)

    with pytest.raises(RuntimeError, match="already uses Workdash address"):
        records.register_dashboard(
            dashboard_record.DashboardRecord("project", 43, "127.0.0.2:9432", "4")
        )

    assert records.load("project") == original


def test_clearing_identity_by_stale_pid_preserves_the_current_dashboard() -> None:
    records = dashboard_record.DashboardRecords()
    records.register_dashboard(dashboard_record.DashboardRecord("project", 42, "a:1", "3"))
    replacement = dashboard_record.DashboardRecord("project", 43, "a:1", "4")
    records.register_dashboard(replacement)

    records.clear_owned_identity("project", pid=42)

    assert records.load("project") == replacement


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

    assert dashboard_record.DashboardRecords().load("project") is None


def test_session_names_that_differ_only_in_separators_keep_their_own_records() -> None:
    records = dashboard_record.DashboardRecords()
    records.register_dashboard(
        dashboard_record.DashboardRecord(session="foo", pid=1, address="a:1")
    )
    records.register_dashboard(
        dashboard_record.DashboardRecord(session="foo-", pid=2, address="a:2")
    )

    assert records.load("foo") == dashboard_record.DashboardRecord(
        session="foo", pid=1, address="a:1"
    )
    assert records.load("foo-") == dashboard_record.DashboardRecord(
        session="foo-", pid=2, address="a:2"
    )


def test_pane_id_round_trips_and_old_records_remain_usable():
    records = dashboard_record.DashboardRecords()
    records.register_dashboard(
        dashboard_record.DashboardRecord(session="project", pid=42, address="a:1", pane_id="3")
    )
    assert records.load("project").pane_id == "3"
    path = dashboard_record.SESSIONS_DIR / "project.json"
    raw = json.loads(path.read_text())
    del raw["dashboard"]["pane_id"]
    path.write_text(json.dumps(raw))
    assert records.load("project").pane_id is None
