"""Turning a best-availability block or a previewed time into a plan."""

from datetime import datetime

import pytest

from tests.security.conftest import login

pytestmark = pytest.mark.security

MONDAY = "2027-01-04"


def signed_in(app, db, name, password):
    db.calendar_connections.delete_many({})
    client = app.test_client()
    return client, {"X-CSRF-Token": login(client, name, password)}


def everyone_free(db, ids, start="09:00", end="12:00"):
    db.availability.delete_many({})
    # Every day, so some block is always today or later, whatever day the tests run.
    for name in ("owner", "admin", "member"):
        for order, day in enumerate(("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")):
            db.availability.insert_one({"user_id": ids[name], "day": day, "day_order": order,
                                        "start_time": start, "end_time": end, "status": "available"})


def plan_form(**extra):
    return {"title": "Picked plan", "start_date": MONDAY, "end_date": MONDAY, "duration_minutes": "60",
            "minimum_attendance": "2", "earliest_time": "09:00", "latest_time": "12:00", **extra}


def create(client, headers, ids, **extra):
    return client.post(f"/groups/{ids['group']}/plans/create", headers=headers, data=plan_form(**extra))


def picked_plan(db):
    return db.plans.find_one({"title": "Picked plan"})


def test_the_create_form_opens_prefilled_from_a_best_time(secured):
    app, db, ids, password = secured
    owner, _ = signed_in(app, db, "owner", password)
    page = owner.get(f"/groups/{ids['group']}/plans/create?date={MONDAY}&start=09:00&end=10:30&attending=2")
    html = page.get_data(as_text=True)
    assert page.status_code == 200
    for expected in (f'value="{MONDAY}"', 'name="earliest_time" type="time" value="09:00"', 'value="10:30"', 'name="duration_minutes" type="number" min="1" required value="90"'):
        assert expected in html
    assert 'name="minimum_attendance"' in html and 'value="2"' in html


def test_long_blocks_default_to_two_hours_and_attendance_is_capped(secured):
    app, db, ids, password = secured
    owner, _ = signed_in(app, db, "owner", password)
    html = owner.get(f"/groups/{ids['group']}/plans/create?date={MONDAY}&start=08:00&end=18:00&attending=99").get_data(as_text=True)
    assert 'required value="120"' in html
    assert 'value="3"' in html and 'value="99"' not in html


@pytest.mark.parametrize("query", [
    "date=nope&start=09:00&end=10:00", f"date={MONDAY}&start=10:00&end=09:00", f"date={MONDAY}&start=x&end=y",
    'date="><script>alert(1)</script>&start=09:00&end=10:00', f"date={MONDAY}&start=09:00&end=10:00&attending=abc",
])
def test_bad_prefill_values_are_ignored_and_never_echoed_as_markup(secured, query):
    app, db, ids, password = secured
    owner, _ = signed_in(app, db, "owner", password)
    page = owner.get(f"/groups/{ids['group']}/plans/create?{query}")
    assert page.status_code == 200
    assert b"<script>alert(1)" not in page.data


def test_the_plan_this_time_link_is_only_for_people_who_can_make_plans(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    owner, _ = signed_in(app, db, "owner", password)
    member, _ = signed_in(app, db, "member", password)
    assert "Plan this time" in owner.get(f"/groups/{ids['group']}").get_data(as_text=True)
    ordinary = member.get(f"/groups/{ids['group']}").get_data(as_text=True)
    assert "Best availability" in ordinary and "Plan this time" not in ordinary


def test_picking_a_previewed_time_creates_and_schedules_the_plan(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    owner, headers = signed_in(app, db, "owner", password)
    response = create(owner, headers, ids, pick_date=MONDAY, pick_start="09:00", pick_end="10:00")
    assert response.status_code == 302
    plan = picked_plan(db)
    assert plan["status"] == "scheduled"
    assert plan["scheduled_start"] == datetime(2027, 1, 4, 9, 0) and plan["scheduled_end"] == datetime(2027, 1, 4, 10, 0)
    assert plan["scheduled_attendance_count"] == 3
    assert db.notifications.count_documents({"plan_id": plan["_id"], "type": "PLAN_SCHEDULED"}) >= 1


def test_without_a_picked_time_the_plan_stays_unscheduled(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    owner, headers = signed_in(app, db, "owner", password)
    assert create(owner, headers, ids).status_code == 302
    assert picked_plan(db)["status"] == "planning"
    db.plans.delete_many({"title": "Picked plan"})
    # A half-filled pick is ignored rather than guessed at.
    assert create(owner, headers, ids, pick_date=MONDAY, pick_start="09:00").status_code == 302
    assert picked_plan(db)["status"] == "planning"


def test_a_pick_that_is_not_one_of_the_matches_creates_the_plan_but_schedules_nothing(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    owner, headers = signed_in(app, db, "owner", password)
    for bad in ((MONDAY, "03:00", "04:00"), ("2027-02-01", "09:00", "10:00"), (MONDAY, "09:00", "13:00")):
        db.plans.delete_many({"title": "Picked plan"})
        assert create(owner, headers, ids, pick_date=bad[0], pick_start=bad[1], pick_end=bad[2]).status_code == 302
        assert picked_plan(db)["status"] == "planning" and not picked_plan(db).get("scheduled_start")


def test_a_shorter_time_needs_the_explicit_ok_to_be_scheduled(secured):
    app, db, ids, password = secured
    everyone_free(db, ids, "09:00", "09:30")
    owner, headers = signed_in(app, db, "owner", password)
    without = create(owner, headers, ids, minimum_attendance="1", pick_date=MONDAY, pick_start="09:00", pick_end="09:30")
    assert without.status_code == 302
    assert picked_plan(db)["status"] == "planning"
    db.plans.delete_many({"title": "Picked plan"})
    create(owner, headers, ids, minimum_attendance="1", pick_date=MONDAY, pick_start="09:00", pick_end="09:30", pick_shorter_ok="yes")
    plan = picked_plan(db)
    assert plan["status"] == "scheduled" and plan["scheduled_is_shorter"] is True


@pytest.mark.parametrize("name,expected", [("member", 403), ("outsider", 404)])
def test_people_who_cannot_make_plans_cannot_schedule_through_a_pick(secured, name, expected):
    app, db, ids, password = secured
    everyone_free(db, ids)
    client, headers = signed_in(app, db, name, password)
    assert create(client, headers, ids, pick_date=MONDAY, pick_start="09:00", pick_end="10:00").status_code == expected
    assert db.plans.count_documents({"title": "Picked plan"}) == 0


def test_the_scheduled_time_is_chosen_from_this_plans_own_matches_only(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    owner, headers = signed_in(app, db, "owner", password)
    other = db.plans.find_one({"_id": ids["plan"]})
    db.plans.update_one({"_id": ids["plan"]}, {"$set": {"matches": [{"date": MONDAY, "day": "Monday", "start_time": "03:00", "end_time": "04:00",
                                                                         "attendance_count": 3, "total_members": 3, "is_exact": True,
                                                                         "available_member_ids": [str(ids["owner"])]}]}})
    create(owner, headers, ids, pick_date=MONDAY, pick_start="03:00", pick_end="04:00")
    assert picked_plan(db)["status"] == "planning"
    assert db.plans.find_one({"_id": ids["plan"]})["status"] == other["status"]
