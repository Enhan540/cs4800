"""Best-times ordering choices, the ready-made create form, and picking a time while editing a plan."""

import re
from datetime import date, timedelta

import pytest

from services.scheduling_service import find_matching_times
from tests.security.conftest import login
from tests.security.test_pick_best_times import everyone_free, plan_form, signed_in

pytestmark = pytest.mark.security


def record(user, day, start, end):
    return {"user_id": user, "day": day, "start_time": start, "end_time": end}


def search(sort):
    # Monday: all three free 09:00-10:00 (short). Tuesday: two free 09:00-12:00 (long window).
    records = [record(u, "Monday", "09:00", "10:00") for u in ("a", "b", "c")]
    records += [record(u, "Tuesday", "09:00", "12:00") for u in ("a", "b")]
    return find_matching_times(member_ids=["a", "b", "c"], availability_records=records,
                               start_date="2027-01-04", end_date="2027-01-05", duration_minutes=60,
                               minimum_attendance=2, sort=sort)


def test_most_people_comes_first_by_default():
    first = search("people")[0]
    assert (first["date"], first["attendance_count"]) == ("2027-01-04", 3)


def test_longest_window_prefers_the_time_that_stays_free_longest():
    first = search("longest")[0]
    assert first["date"] == "2027-01-05" and first["window_minutes"] == 180


def test_soonest_orders_by_date_and_time_and_unknown_choices_fall_back():
    assert [m["date"] for m in search("soonest")][0] == "2027-01-04"
    assert search("nonsense") == search("people")


def test_the_preview_accepts_a_sort_choice_and_ignores_junk(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    client, headers = signed_in(app, db, "owner", password)
    url = f"/groups/{ids['group']}/schedule-preview"
    data = {k: v for k, v in plan_form().items() if k != "title"}
    for sort in ("people", "longest", "soonest", "<script>"):
        response = client.post(url, headers=headers, data={**data, "sort": sort})
        assert response.status_code == 200 and response.get_json()["success"] is True
    assert "window_minutes" in client.post(url, headers=headers, data={**data, "sort": "longest"}).get_json()["results"][0]


def test_the_create_form_has_optional_dates_and_a_sort_choice(secured):
    app, db, ids, password = secured
    client, _ = signed_in(app, db, "owner", password)
    html = client.get(f"/groups/{ids['group']}/plans/create").get_data(as_text=True)
    assert 'name="sort"' in html
    for field in ("start_date", "end_date"):
        tag = re.search(rf'<input id="{field}"[^>]*>', html).group(0)
        assert "required" not in tag and 'value=""' in tag


def test_blank_dates_mean_from_today_onward_for_preview_and_create(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    client, headers = signed_in(app, db, "owner", password)
    data = plan_form(start_date="", end_date="")
    preview = client.post(f"/groups/{ids['group']}/schedule-preview", headers=headers,
                          data={k: v for k, v in data.items() if k != "title"}).get_json()
    assert preview["success"] is True and preview["results"]
    assert all(item["date"] >= date.today().isoformat() for item in preview["results"])
    assert client.post(f"/groups/{ids['group']}/plans/create", headers=headers, data=data).status_code == 302
    plan = db.plans.find_one({"title": "Picked plan"})
    assert plan["start_date"] == date.today().isoformat()
    assert plan["end_date"] == (date.today() + timedelta(days=90)).isoformat()


def test_a_bad_date_is_still_rejected(secured):
    app, db, ids, password = secured
    client, headers = signed_in(app, db, "owner", password)
    assert client.post(f"/groups/{ids['group']}/plans/create", headers=headers,
                       data=plan_form(start_date="nonsense")).status_code == 400


def test_plan_this_time_opens_a_name_and_confirm_dialog_for_planners_only(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    owner, headers = signed_in(app, db, "owner", password)
    html = owner.get(f"/groups/{ids['group']}").get_data(as_text=True)
    assert "data-quick-plan-form" in html and "data-quick-plan " in html and "Confirm plan" in html
    member, _ = signed_in(app, db, "member", password)
    body = member.get(f"/groups/{ids['group']}").get_data(as_text=True)
    assert "data-quick-plan" not in body and "quick-plan-dialog" not in body


def test_late_in_the_week_best_availability_skips_days_already_past(secured, monkeypatch):
    import app as app_module

    class Sunday(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 10)

    monkeypatch.setattr(app_module, "date", Sunday)
    app, db, ids, password = secured
    everyone_free(db, ids)
    owner, _ = signed_in(app, db, "owner", password)
    html = owner.get(f"/groups/{ids['group']}").get_data(as_text=True)
    best = html.split('aria-label="Best availability"', 1)[1].split('<div class="group-availability-layout"', 1)[0]
    assert "<strong>Sunday</strong>" in best and "<strong>Monday</strong>" not in best
    assert "data-quick-plan " in best
    # A past week still lists its best times, just without the button.
    past =owner.get(f"/groups/{ids['group']}?week_start=2026-12-28").get_data(as_text=True)
    best = past.split('aria-label="Best availability"', 1)[1].split('<div class="group-availability-layout"', 1)[0]
    assert "<strong>Monday</strong>" in best and "data-quick-plan " not in best


def test_picking_a_time_while_editing_saves_and_schedules(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    client, headers = signed_in(app, db, "owner", password)
    far = date.today() + timedelta(days=7)
    form = plan_form(start_date=far.isoformat(), end_date=far.isoformat())
    client.post(f"/groups/{ids['group']}/plans/create", headers=headers, data=form)
    plan = db.plans.find_one({"title": "Picked plan"})
    response = client.post(f"/plans/{plan['_id']}/edit", headers=headers, data={
        **form, "title": "Renamed", "plan_id": str(plan["_id"]),
        "pick_date": far.isoformat(), "pick_start": "09:00", "pick_end": "10:00"})
    assert response.status_code == 302
    saved = db.plans.find_one({"_id": plan["_id"]})
    assert saved["title"] == "Renamed" and saved["status"] == "scheduled"
    assert saved["scheduled_date"] == far.isoformat() if "scheduled_date" in saved else saved["scheduled_start"]


def test_editing_with_a_stale_pick_saves_but_does_not_schedule(secured):
    app, db, ids, password = secured
    everyone_free(db, ids)
    client, headers = signed_in(app, db, "owner", password)
    far = date.today() + timedelta(days=7)
    form = plan_form(start_date=far.isoformat(), end_date=far.isoformat())
    client.post(f"/groups/{ids['group']}/plans/create", headers=headers, data=form)
    plan = db.plans.find_one({"title": "Picked plan"})
    client.post(f"/plans/{plan['_id']}/edit", headers=headers, data={
        **form, "pick_date": far.isoformat(), "pick_start": "03:00", "pick_end": "04:00"})
    assert db.plans.find_one({"_id": plan["_id"]})["status"] != "scheduled"
