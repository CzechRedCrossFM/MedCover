"""Tests for scripts/seed_dev.py: relative dates, status/date consistency, idempotency."""

import importlib.util
import random
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.extensions import db
from app.models.assignment import Assignment, DebriefingRecord
from app.models.equipment import EquipmentItem, EquipmentType
from app.models.event import Event, EventSpot, EventStatus, EventTemplate, EventType, StaffingMode
from app.models.master_event import MasterEvent
from app.models.qualification import Qualification
from app.models.role import ROLE_PERMISSIONS, Role
from app.models.settings import AppSettings
from app.models.user import UserAccount
from app.routes.dev import DEV_ACCOUNTS
from app.staffing import evaluate_staffing, validate_condition_plan

_spec = importlib.util.spec_from_file_location("seed_dev", Path(__file__).parent.parent / "scripts" / "seed_dev.py")
assert _spec and _spec.loader
seed_dev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_dev)

TODAY = date(2026, 10, 28)
ANCHORS = [TODAY + timedelta(days=d) for d in range(7)] + [TODAY + timedelta(days=365)]
FUTURE_STATUSES = {
    EventStatus.DRAFT,
    EventStatus.PUBLISHED,
    EventStatus.ASSIGNMENTS_OPEN,
    EventStatus.ASSIGNMENTS_CLOSED,
}


def test_reseed_forces_email_block_on(app):
    with app.app_context():
        settings = db.session.get(AppSettings, 1)
        settings.setup_complete = True
        settings.dev_email_block = False
        db.session.commit()

        seed_dev.seed_reference()
        assert db.session.get(AppSettings, 1).dev_email_block is True


@pytest.mark.parametrize("days_later", [1, 365])
def test_reseed_adds_fresh_events_and_preserves_existing_data(app, days_later):
    with app.app_context():
        seed_dev.seed_db(today=TODAY)
        original = db.session.execute(
            db.select(Event.id, Event.name, Event.start_datetime, Event.end_datetime, Event.status)
        ).all()
        original_ids = [row.id for row in original]
        existing_keys = {(row.name, row.start_datetime) for row in original}
        original_assignments = set(db.session.scalars(db.select(Assignment.id)))
        original_debriefings = set(db.session.scalars(db.select(DebriefingRecord.id)))
        reused_models = (UserAccount, MasterEvent, Qualification, EquipmentType, EquipmentItem, EventTemplate)
        reused_counts = {model: db.session.query(model).count() for model in reused_models}
        later = TODAY + timedelta(days=days_later)
        missing = [
            p
            for p in seed_dev.plan_events(later, random.Random(seed_dev.SEED))
            if (p["name"], p["start"]) not in existing_keys
        ]
        assert missing

        seed_dev.seed_db(today=later)

        assert db.session.query(Event).count() == len(original) + len(missing)
        assert set(original) == set(
            db.session.execute(
                db.select(Event.id, Event.name, Event.start_datetime, Event.end_datetime, Event.status).where(
                    Event.id.in_(original_ids)
                )
            ).all()
        )
        assert original_assignments <= set(db.session.scalars(db.select(Assignment.id)))
        assert original_debriefings <= set(db.session.scalars(db.select(DebriefingRecord.id)))
        assert reused_counts == {model: db.session.query(model).count() for model in reused_models}
        event_keys = set(db.session.execute(db.select(Event.name, Event.start_datetime)).all())
        assert all((p["name"], p["start"]) in event_keys for p in missing)
        assert any(p["start"] > seed_dev._anchor_dt(later) for p in missing)

        counts = {model: db.session.query(model).count() for model in (Event, Assignment, DebriefingRecord)}
        seed_dev.seed_db(today=later)
        assert counts == {model: db.session.query(model).count() for model in counts}
        assert reused_counts == {model: db.session.query(model).count() for model in reused_models}


def test_reseed_preserves_inactive_and_archived_accounts(app):
    with app.app_context():
        seed_dev.seed_db(today=TODAY)
        seed_dev._dev_user("coordinator").is_active = False
        doctor = db.session.scalar(db.select(UserAccount).where(UserAccount.email == "lucie.hajkova@medcover.local"))
        doctor.is_archived = True
        db.session.commit()
        states = set(db.session.execute(db.select(UserAccount.id, UserAccount.is_active, UserAccount.is_archived)))
        original_ids = set(db.session.scalars(db.select(Event.id)))

        seed_dev.seed_db(today=TODAY + timedelta(days=1))

        assert states == set(
            db.session.execute(db.select(UserAccount.id, UserAccount.is_active, UserAccount.is_archived))
        )
        new_events = db.session.scalars(db.select(Event).where(Event.id.not_in(original_ids))).all()
        assert new_events
        unavailable = {user_id for user_id, active, archived in states if not active or archived}
        for event in new_events:
            assert not unavailable.intersection(a.user_id for a in event.assignments)
            if event.status in (EventStatus.ASSIGNMENTS_CLOSED, EventStatus.COMPLETED):
                assert evaluate_staffing(event).is_staffing_sufficient


@pytest.mark.parametrize("status", [EventStatus.ASSIGNMENTS_CLOSED, EventStatus.COMPLETED])
@pytest.mark.parametrize("shortage", ["inactive", "archived", "responsible_person"])
def test_reseed_skips_understaffed_events_and_saves_other_data(app, monkeypatch, capsys, status, shortage):
    with app.app_context():
        seed_dev.seed_db(today=TODAY)
        lecturer = db.session.scalar(db.select(UserAccount).where(UserAccount.email == "adam.fiala@medcover.local"))
        if shortage == "inactive":
            lecturer.is_active = False
        elif shortage == "archived":
            lecturer.is_archived = True
        else:
            viewer = db.session.scalar(db.select(Role).where(Role.name == Role.VIEWER))
            for user in db.session.scalars(db.select(UserAccount)):
                user.roles = [viewer]
        db.session.commit()
        lecturer_id = lecturer.id
        models = (UserAccount, MasterEvent, EquipmentItem, EventTemplate, Event, Assignment, DebriefingRecord)
        original_counts = {model: db.session.query(model).count() for model in models}
        later = TODAY + timedelta(days=365)
        generated = seed_dev.plan_events(later, random.Random(seed_dev.SEED))
        training = next(
            p
            for p in generated
            if p["event_type"] is EventType.TRAINING
            and p["status"] is (EventStatus.DRAFT if status is EventStatus.ASSIGNMENTS_CLOSED else status)
        )
        understaffed = [dict(training, name=f"Understaffed training {i}", status=status) for i in range(2)]
        draft = next(p for p in generated if p["status"] is EventStatus.DRAFT)
        plans = [understaffed[0], dict(draft, name="Usable new event"), understaffed[1]]
        monkeypatch.setattr(seed_dev, "plan_events", lambda *_args: plans)

        seed_dev.seed_db(today=later)

        output = capsys.readouterr().out
        assert all(f"Skipping {p['name']}" in output for p in understaffed)
        if shortage == "responsible_person":
            assert "eligible responsible person" in output
        else:
            assert "1 × Lektor" in output
        assert db.session.scalar(db.select(Event).where(Event.name == "Usable new event")) is not None
        assert not db.session.scalars(db.select(Event).where(Event.name.like("Understaffed training%"))).all()
        original_counts[Event] += 1
        assert original_counts == {model: db.session.query(model).count() for model in models}
        lecturer = db.session.get(UserAccount, lecturer_id)
        assert lecturer.is_active == (shortage != "inactive")
        assert lecturer.is_archived == (shortage == "archived")
        if shortage == "responsible_person":
            assert [r.name for r in lecturer.roles] == [Role.VIEWER]

        seed_dev.seed_db(today=later)
        assert original_counts == {model: db.session.query(model).count() for model in models}


def test_staffing_prefers_rp_and_allows_unqualified_headcount(app):
    with app.app_context():
        seed_dev.seed_reference()
        coordinator = seed_dev._dev_user("coordinator")
        coordinator.roles = [db.session.scalar(db.select(Role).where(Role.name == Role.VIEWER))]
        member = seed_dev._dev_user("member")
        admin = seed_dev._dev_user("admin")
        db.session.commit()
        quals = seed_dev._qualifications()
        staffing = seed_dev._Staffing(random.Random(seed_dev.SEED), [coordinator, member, admin], [], quals)
        taken = set()

        assert staffing.pick(quals["Zdravotník"], taken, prefer_rp=True) is member
        taken.add(coordinator.id)
        assert staffing.pick(None, taken) is admin


def test_closed_event_adds_rp_when_required_assignee_cannot_be_rp(app, monkeypatch):
    with app.app_context():
        seed_dev.seed_db(today=TODAY)
        lecturer = db.session.scalar(db.select(UserAccount).where(UserAccount.email == "adam.fiala@medcover.local"))
        member = seed_dev._dev_user("member")
        viewer = db.session.scalar(db.select(Role).where(Role.name == Role.VIEWER))
        for user in db.session.scalars(db.select(UserAccount)):
            user.is_active = user.id in (lecturer.id, member.id)
        lecturer.roles = [viewer]
        db.session.commit()
        later = TODAY + timedelta(days=365)
        training = next(
            p
            for p in seed_dev.plan_events(later, random.Random(seed_dev.SEED))
            if p["event_type"] is EventType.TRAINING
        )
        plan = dict(training, name="Training with separate RP", status=EventStatus.ASSIGNMENTS_CLOSED)
        monkeypatch.setattr(seed_dev, "plan_events", lambda *_args: [plan])
        original_randint = random.Random.randint

        def staffing_capacity(rng, lower, upper):
            if (lower, upper) == (0, 1):
                return 0  # one required lecturer
            if (lower, upper) == (1, 3):
                return 2  # room for a separate RP
            return original_randint(rng, lower, upper)

        monkeypatch.setattr(random.Random, "randint", staffing_capacity)

        seed_dev.seed_db(today=later)

        event = db.session.scalar(db.select(Event).where(Event.name == plan["name"]))
        assert event is not None
        assert event.minimum_participants == 1 and event.maximum_participants == 2
        assert {a.user_id for a in event.assignments} == {lecturer.id, member.id}
        assert event.responsible_person_id == member.id
        assert evaluate_staffing(event).is_staffing_sufficient


def test_reseed_skips_deleted_qualification_plans(app, monkeypatch, capsys):
    with app.app_context():
        seed_dev.seed_db(today=TODAY)
        seed_dev._qualifications()["Lektor"].soft_delete()
        template = db.session.scalar(db.select(EventTemplate).where(EventTemplate.name == "Školení první pomoci"))
        db.session.delete(template)
        db.session.commit()
        later = TODAY + timedelta(days=365)
        generated = seed_dev.plan_events(later, random.Random(seed_dev.SEED))
        training = next(p for p in generated if p["event_type"] is EventType.TRAINING)
        medical = next(p for p in generated if p["event_type"] is EventType.MEDICAL_COVER)
        plans = [
            dict(training, name="Invalid qualification plan", status=EventStatus.DRAFT),
            dict(medical, name="Valid qualification plan", status=EventStatus.DRAFT),
        ]
        monkeypatch.setattr(seed_dev, "plan_events", lambda *_args: plans)

        seed_dev.seed_db(today=later)

        assert db.session.scalar(db.select(Event).where(Event.name == "Invalid qualification plan")) is None
        assert db.session.scalar(db.select(Event).where(Event.name == "Valid qualification plan")) is not None
        assert db.session.scalar(db.select(EventTemplate).where(EventTemplate.name == "Školení první pomoci")) is None
        output = capsys.readouterr().out
        assert "Skipping Invalid qualification plan" in output
        assert "Skipping template Školení první pomoci" in output


@pytest.mark.parametrize("today", ANCHORS)
def test_plan_is_relative_to_the_anchor(today):
    plan = seed_dev.plan_events(today, random.Random(seed_dev.SEED))
    anchor = seed_dev._anchor_dt(today)
    past = sum(1 for p in plan if p["start"] < anchor)
    assert 150 <= len(plan) <= 260
    assert 0.15 <= past / len(plan) <= 0.40


@pytest.mark.parametrize("today", ANCHORS)
def test_plan_status_matches_dates(today):
    plan = seed_dev.plan_events(today, random.Random(seed_dev.SEED))
    anchor = seed_dev._anchor_dt(today)
    for p in plan:
        assert p["end"] > p["start"]
        if p["status"] is EventStatus.COMPLETED:
            assert p["end"] <= anchor
        elif p["status"] in FUTURE_STATUSES:
            assert p["start"] > anchor
    assert {p["status"] for p in plan} == set(EventStatus)
    assert sum(p["archived"] for p in plan) == 3


def test_seed_is_idempotent_and_consistent(app):
    with app.app_context():
        settings = db.session.get(AppSettings, 1)
        db.session.delete(settings)
        db.session.commit()

        seed_dev.seed_db(today=TODAY)
        anchor = seed_dev._anchor_dt(TODAY)
        counts = {m: db.session.query(m).count() for m in (UserAccount, Event, Assignment, DebriefingRecord)}
        assert counts[Event] >= 150
        assert counts[Assignment] > 0
        assert counts[DebriefingRecord] > 0

        seed_dev.seed_db(today=TODAY)
        assert counts == {m: db.session.query(m).count() for m in counts}

        assert db.session.get(AppSettings, 1).dev_email_block is True
        events = db.session.scalars(db.select(Event)).all()
        assert Counter(e.status for e in events).keys() == set(EventStatus)
        for e in events:
            if e.status is EventStatus.COMPLETED:
                assert e.end_datetime <= anchor
            elif e.status in FUTURE_STATUSES:
                assert e.start_datetime > anchor
        for a in db.session.scalars(db.select(Assignment)):
            assert a.assigned_at <= anchor
            if a.debriefing:
                assert a.event.status is EventStatus.COMPLETED
                assert a.debriefing.submitted_at <= anchor

        users = db.session.scalars(db.select(UserAccount)).all()
        assert all(u.email.endswith("@medcover.local") for u in users)
        for account in DEV_ACCOUNTS:
            user = db.session.scalar(db.select(UserAccount).where(UserAccount.email == account["email"]))
            assert user and user.check_password("devpassword")
        assert len(users) <= 12
        assert {r.name for u in users for r in u.roles} == set(ROLE_PERMISSIONS)
        held = {q.id for u in users for q in u.qualifications}
        assert held == {q.id for q in db.session.scalars(db.select(Qualification))}
        assert {e.staffing_mode for e in events} == {StaffingMode.CONDITIONS}
        assert db.session.query(EventSpot).count() == 0
        for e in events:
            assert len({a.user_id for a in e.assignments}) == len(e.assignments)
            assert len(e.assignments) <= e.maximum_participants
        synthetic = next(u for u in users if u.email not in {a["email"] for a in DEV_ACCOUNTS})
        assert synthetic.check_password("devpassword")

        templates = db.session.scalars(db.select(EventTemplate)).all()
        assert templates
        for t in templates:
            reqs = [(r.qualification_id, r.minimum_count) for r in t.qualification_requirements]
            validate_condition_plan(t.minimum_participants, t.maximum_participants, reqs)
        for e in events:
            reqs = [(r.qualification_id, r.minimum_count) for r in e.qualification_requirements]
            validate_condition_plan(
                e.minimum_participants, e.maximum_participants, reqs, participant_count=len(e.assignments)
            )
            summary = evaluate_staffing(e)
            if e.responsible_person_id:
                assert summary.rp_valid, e.name
            if e.status in (EventStatus.ASSIGNMENTS_CLOSED, EventStatus.COMPLETED):
                assert summary.is_staffing_sufficient, e.name
