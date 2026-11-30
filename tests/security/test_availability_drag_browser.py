"""Drag a rectangle on the weekly chart, then grow it with edge handles (real browser, real mouse)."""

import pytest

from tests.security.test_browser import live_browser, sign_in  # noqa: F401

pytestmark = [pytest.mark.security, pytest.mark.browser]


def open_chart(page, base, ids, password):
    sign_in(page, base, "owner", password)
    page.goto(f"{base}/users/{ids['owner']}/availability")
    page.wait_for_selector(".weekly-calendar")
    page.evaluate("window.scrollTo(0, document.querySelector('.weekly-calendar').getBoundingClientRect().top + window.scrollY - 40)")
    page.evaluate("document.querySelector('.weekly-calendar').scrollTop = 960")
    page.wait_for_timeout(300)
    tracks = page.locator(".calendar-day-track")
    boxes = [tracks.nth(index).bounding_box() for index in range(7)]
    return (
        lambda index: boxes[index]["x"] + boxes[index]["width"] / 2,
        lambda minute: boxes[0]["y"] + minute / 1440 * boxes[0]["height"],
    )


def picked_days(page):
    return page.locator("[data-availability-days] input:checked").evaluate_all("boxes => boxes.map(box => box.value)")


def times(page):
    return page.input_value("input[name=start_time]"), page.input_value("input[name=end_time]")


def drag(page, start, end, steps=8):
    page.mouse.move(*start)
    page.mouse.down()
    page.mouse.move(*end, steps=steps)
    page.mouse.up()


def handle_center(page, edge):
    box = page.locator(f".draft-handle[data-edge={edge}]").first.bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def test_drag_across_days_then_grow_with_handles_and_save(live_browser):  # noqa: F811
    page, base, db, ids, password = live_browser
    column_x, minute_y = open_chart(page, base, ids, password)
    drag(page, (column_x(1), minute_y(1080)), (column_x(3), minute_y(1260)))
    assert page.locator("[data-availability-popover]").evaluate("popup => popup.open")
    assert picked_days(page) == ["Tuesday", "Wednesday", "Thursday"]
    assert times(page) == ("6:00 PM", "9:00 PM")
    assert page.locator(".calendar-draft-window").count() == 3

    # Bottom and top edges change the time; the popup stays open and follows.
    x, y = handle_center(page, "bottom")
    drag(page, (x, y), (x, minute_y(1320)), steps=6)
    x, y = handle_center(page, "top")
    drag(page, (x, y), (x, minute_y(1020)), steps=6)
    assert times(page) == ("5:00 PM", "10:00 PM")
    assert page.locator("[data-availability-popover]").evaluate("popup => popup.open")

    # The outer side edges add days; dragging one back removes them again.
    x, y = handle_center(page, "right")
    drag(page, (x, y), (column_x(4), y), steps=6)
    x, y = handle_center(page, "left")
    drag(page, (x, y), (column_x(0), y), steps=6)
    assert picked_days(page) == ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
    x, y = handle_center(page, "right")
    drag(page, (x, y), (column_x(2), y), steps=6)
    assert picked_days(page) == ["Monday", "Tuesday", "Wednesday"]
    assert "3 days" in page.locator("[data-availability-date]").inner_text()

    page.click("[data-availability-window-form] button[type=submit]")
    page.locator("[data-availability-popover]:not([open])").wait_for(state="attached")
    saved = {
        (window["day"], window["start_time"], window["end_time"])
        for window in db.availability.find({"user_id": ids["owner"]})
    }
    assert {("Monday", "17:00", "22:00"), ("Tuesday", "17:00", "22:00"), ("Wednesday", "17:00", "22:00")} <= saved
    assert not {day for day, _start, _end in saved} & {"Thursday", "Friday"}


def test_escape_cancels_a_drag_and_a_plain_click_still_adds_one_day(live_browser):  # noqa: F811
    page, base, db, ids, password = live_browser
    column_x, minute_y = open_chart(page, base, ids, password)
    before = db.availability.count_documents({})
    page.mouse.move(column_x(1), minute_y(1100))
    page.mouse.down()
    page.mouse.move(column_x(3), minute_y(1200), steps=6)
    page.keyboard.press("Escape")
    page.mouse.up()
    page.wait_for_timeout(200)
    assert not page.locator("[data-availability-popover]").evaluate("popup => popup.open")
    assert page.locator(".calendar-draft-window").count() == 0

    page.mouse.click(column_x(2), minute_y(1000))
    page.wait_for_timeout(200)
    assert page.locator("[data-availability-popover]").evaluate("popup => popup.open")
    assert picked_days(page) == ["Wednesday"]
    assert db.availability.count_documents({}) == before
