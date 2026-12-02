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
    # One click, a name, confirm: scheduled without visiting the create page.
    page.locator(".best-availability-plan").first.click()
    dialog = page.locator("#quick-plan-dialog")
    dialog.wait_for(state="visible")
    dialog.get_by_role("button", name="Confirm plan").click()
    assert db.plans.find_one({"title": "Quick"}) is None  # a name is required
    dialog.locator("input[name=title]").fill("Quick")
    dialog.get_by_role("button", name="Confirm plan").click()
    page.wait_for_url("**/plans/*")
    quick = db.plans.find_one({"title": "Quick"})
    assert quick["status"] == "scheduled" and quick["scheduled_start"].hour == 9

    # The create page still schedules a previewed time from a prefilled link.
    page.goto(f"{base}/groups/{ids['group']}/plans/create?date={quick['start_date']}&start=09:00&end=12:00&attending=3")
    assert page.input_value("input[name=earliest_time]") == "09:00"
    assert page.input_value("input[name=latest_time]") == "12:00"
    assert page.locator(".preview-results").evaluate("el => getComputedStyle(el).overflowY") == "auto"

    # Leaving the title empty keeps the browser from submitting.
    page.locator(".preview-choose").first.wait_for()
    page.locator(".preview-choose").first.click()
    assert "/plans/create" in page.url and db.plans.find_one({"title": "Brunch"}) is None

    page.fill("input[name=title]", "Brunch")
    page.locator(".preview-choose").first.click()
    page.wait_for_url("**/plans/*")
    plan = db.plans.find_one({"title": "Brunch"})
    # 09:00-11:00 is now taken by the quick plan, so the first free time starts at 11:00.
    assert plan["status"] == "scheduled" and plan["scheduled_start"].hour == 11
