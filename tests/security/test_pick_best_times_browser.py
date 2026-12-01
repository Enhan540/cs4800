"""From the group's best availability to a scheduled plan in two clicks (real browser)."""

import pytest

from tests.security.test_browser import live_browser, sign_in  # noqa: F401

pytestmark = [pytest.mark.security, pytest.mark.browser]


def test_plan_this_time_then_schedule_a_previewed_time(live_browser):  # noqa: F811
    page, base, db, ids, password = live_browser
    db.calendar_connections.delete_many({})
    db.availability.delete_many({})
    for name in ("owner", "admin", "member"):
        for order, day in enumerate(("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")):
            db.availability.insert_one({"user_id": ids[name], "day": day, "day_order": order,
                                        "start_time": "09:00", "end_time": "12:00", "status": "available"})
    sign_in(page, base, "owner", password)
    page.goto(f"{base}/groups/{ids['group']}")
    page.locator(".best-availability-plan").first.click()
    page.wait_for_url("**/plans/create**")
    assert page.input_value("input[name=earliest_time]") == "09:00"
    assert page.input_value("input[name=latest_time]") == "12:00"

    # Leaving the title empty keeps the browser from submitting.
    page.locator(".preview-choose").first.wait_for()
    page.locator(".preview-choose").first.click()
    assert "/plans/create" in page.url and db.plans.find_one({"title": "Brunch"}) is None

    page.fill("input[name=title]", "Brunch")
    page.locator(".preview-choose").first.click()
    page.wait_for_url("**/plans/*")
    plan = db.plans.find_one({"title": "Brunch"})
    assert plan["status"] == "scheduled" and plan["scheduled_start"].hour == 9
