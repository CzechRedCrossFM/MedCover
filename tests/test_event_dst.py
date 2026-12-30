"""Local calendar days in the table manager and the event form."""

from datetime import datetime

import pytest

from app.extensions import db
from app.models.audit import AuditLogEntry
from app.models.event import Event
from app.models.settings import get_settings
from app.routes.events._helpers import parse_event_form
from tests.conftest import _make_event_in_status, _make_master_event


@pytest.mark.parametrize(
    ("zone", "delta", "start", "end", "new_start", "new_end"),
    [
        # 08:00–16:00 local, crossing the spring and autumn transitions in both directions.
        ("Europe/Prague", "1", "2030-03-30T07:00Z", "2030-03-30T15:00Z", "2030-03-31T06:00Z", "2030-03-31T14:00Z"),
        ("Europe/Prague", "-1", "2030-03-31T06:00Z", "2030-03-31T14:00Z", "2030-03-30T07:00Z", "2030-03-30T15:00Z"),
        ("Europe/Prague", "1", "2030-10-26T06:00Z", "2030-10-26T14:00Z", "2030-10-27T07:00Z", "2030-10-27T15:00Z"),
        ("Europe/Prague", "-1", "2030-10-27T07:00Z", "2030-10-27T15:00Z", "2030-10-26T06:00Z", "2030-10-26T14:00Z"),
        # Only the end of this overnight event crosses the change in New York.
        ("America/New_York", "1", "2030-03-09T02:00Z", "2030-03-09T13:00Z", "2030-03-10T02:00Z", "2030-03-10T12:00Z"),
    ],
)
def test_shift_day_preserves_local_times(app, admin_client, zone, delta, start, end, new_start, new_end):
    with app.app_context():
        get_settings().timezone = zone
        db.session.commit()
    me_id = _make_master_event(app)
    event_id = _make_event_in_status(
        app, me_id=me_id, start=datetime.fromisoformat(start), end=datetime.fromisoformat(end)
    )

    response = admin_client.post(
        f"/master-events/{me_id}/table/event/{event_id}/update",
        data={"field": "shift_day", "value": delta},
    )

    assert response.status_code == 200
    assert response.get_json() == {"ok": True}
    with app.app_context():
        event = db.session.get(Event, event_id)
        assert event.start_datetime == datetime.fromisoformat(new_start)
        assert event.end_datetime == datetime.fromisoformat(new_end)
        assert event.version == 2


@pytest.mark.parametrize("end_utc", ["2030-03-30T02:15Z", "2030-03-30T02:30Z"])
def test_shift_day_rejects_nonpositive_interval_in_spring_gap(app, admin_client, end_utc):
    # A 02:30 local start normalises to 03:30, at or after the intended end.
    me_id = _make_master_event(app)
    start = datetime.fromisoformat("2030-03-30T01:30Z")
    end = datetime.fromisoformat(end_utc)
    event_id = _make_event_in_status(app, me_id=me_id, start=start, end=end)

    response = admin_client.post(
        f"/master-events/{me_id}/table/event/{event_id}/update",
        data={"field": "shift_day", "value": "1"},
    )

    assert response.status_code == 400
    assert response.get_json()["ok"] is False
    with app.app_context():
        event = db.session.get(Event, event_id)
        assert (event.start_datetime, event.end_datetime, event.version) == (start, end, 1)
        assert db.session.scalar(db.select(AuditLogEntry).where(AuditLogEntry.event_id == event_id)) is None


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        ("2030-03-31", "2030-03-31T01:30Z"),  # Missing 02:30 normalises to 03:30 CEST.
        ("2030-10-27", "2030-10-27T00:30Z"),  # Repeated 02:30 selects the first occurrence (CEST).
    ],
)
def test_event_form_normalises_prague_dst_gap_and_overlap(app, day, expected):
    form = {"name": "DST", "master_event_id": "1", "start_datetime": f"{day}T02:30", "end_datetime": f"{day}T05:00"}
    with app.app_context():
        event, error = parse_event_form(form, existing=Event())
        assert error is None
        assert event.start_datetime == datetime.fromisoformat(expected)
