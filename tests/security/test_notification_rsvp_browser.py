"""Click Attending in the real notification drawer (real browser)."""

import pytest
from playwright.sync_api import expect

from tests.security.test_browser import live_browser, sign_in  # noqa: F401
from tests.security.test_notification_rsvp import scheduled_plan_with_notification

pytestmark = [pytest.mark.security, pytest.mark.browser]


def test_attending_from_the_drawer_saves_without_an_error(live_browser):  # noqa: F811
    page, base, db, ids, password = live_browser
    note = scheduled_plan_with_notification(db, ids)
    sign_in(page, base, "member", password)
    page.locator("[data-notification-open]").first.click()
    card = page.locator(".notification-item", has_text="Private audit plan")
    card.get_by_role("button", name="Attending").click()
    expect(card).to_have_count(0)
    assert db.plans.find_one({"_id": ids["plan"]})["rsvps"][str(ids["member"])]["status"] == "attending"
    assert db.notifications.find_one({"_id": note})["status"] == "resolved"


def test_a_stale_drawer_button_shows_a_readable_message(live_browser):  # noqa: F811
    page, base, db, ids, password = live_browser
    note = scheduled_plan_with_notification(db, ids)
    sign_in(page, base, "member", password)
    page.locator("[data-notification-open]").first.click()
    card = page.locator(".notification-item", has_text="Private audit plan")
    card.get_by_role("button", name="Attending").wait_for()
    # Answered somewhere else while the drawer stayed open.
    db.notifications.update_one({"_id": note}, {"$set": {"status": "resolved"}})
    card.get_by_role("button", name="Not Going").click()
    expect(card.locator(".notification-inline-error")).to_contain_text("already responded")
    assert "doctype" not in card.inner_text().lower()
