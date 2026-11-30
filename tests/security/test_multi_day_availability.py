"""One window can be created on several days at once (a drag across the weekly chart)."""

import pytest

from tests.security.conftest import login

pytestmark = pytest.mark.security


def create(client, csrf, user_id, days, start="6:00 PM", end="9:00 PM"):
    data = {"start_time": start, "end_time": end, "day": days}
    return client.post(
        f"/users/{user_id}/availability", data=data,
        headers={"X-CSRF-Token": csrf, "Accept": "application/json"},
    )


def windows(db, user_id):
    return sorted((w["day"], w["start_time"], w["end_time"]) for w in db.availability.find({"user_id": user_id}))


def test_one_window_is_saved_on_every_chosen_day(secured):
    app, db, ids, password = secured
    client = app.test_client()
    csrf = login(client, "owner", password)
    before = len(windows(db, ids["owner"]))
    response = create(client, csrf, ids["owner"], ["Tuesday", "Wednesday", "Thursday"])
    assert response.status_code == 200
    payload = response.get_json()
    assert [entry["day"] for entry in payload["entries"]] == ["Tuesday", "Wednesday", "Thursday"]
    assert payload["entry"] == payload["entries"][0]
    saved = windows(db, ids["owner"])
    assert len(saved) == before + 3
    assert {("Tuesday", "18:00", "21:00"), ("Wednesday", "18:00", "21:00"), ("Thursday", "18:00", "21:00")} <= set(saved)
    assert all(db.availability.find_one({"_id": __import__("bson").ObjectId(e["id"])})["day_order"] >= 0 for e in payload["entries"])


def test_a_single_day_still_works_as_before(secured):
    app, db, ids, password = secured
    client = app.test_client()
    csrf = login(client, "owner", password)
    response = create(client, csrf, ids["owner"], "Friday")
    assert response.status_code == 200 and len(response.get_json()["entries"]) == 1
    assert ("Friday", "18:00", "21:00") in windows(db, ids["owner"])


def test_repeated_days_are_saved_once(secured):
    app, db, ids, password = secured
    client = app.test_client()
    csrf = login(client, "owner", password)
    assert len(create(client, csrf, ids["owner"], ["Friday", "Friday", " Friday "]).get_json()["entries"]) == 1


@pytest.mark.parametrize("days", [["Tuesday", "Funday"], ["Funday"], [], [""]])
def test_one_bad_day_saves_nothing(secured, days):
    app, db, ids, password = secured
    client = app.test_client()
    csrf = login(client, "owner", password)
    before = windows(db, ids["owner"])
    response = create(client, csrf, ids["owner"], days)
    assert response.status_code == 400 and response.get_json()["error"]
    assert windows(db, ids["owner"]) == before


def test_a_bad_time_saves_nothing_on_any_day(secured):
    app, db, ids, password = secured
    client = app.test_client()
    csrf = login(client, "owner", password)
    before = windows(db, ids["owner"])
    assert create(client, csrf, ids["owner"], ["Monday", "Tuesday"], start="9:00 PM", end="6:00 PM").status_code == 400
    assert windows(db, ids["owner"]) == before


def test_multi_day_create_keeps_the_permission_checks(secured):
    app, db, ids, password = secured
    before = windows(db, ids["owner"])
    anonymous = app.test_client()
    assert create(anonymous, "", ids["owner"], ["Monday", "Tuesday"]).status_code in (302, 400, 401, 403)
    outsider = app.test_client()
    csrf = login(outsider, "outsider", password)
    assert create(outsider, csrf, ids["owner"], ["Monday", "Tuesday"]).status_code in (403, 404)
    member = app.test_client()
    csrf = login(member, "member", password)
    assert create(member, csrf, ids["owner"], ["Monday", "Tuesday"]).status_code in (403, 404)
    assert windows(db, ids["owner"]) == before


def test_csrf_is_still_required(secured):
    app, db, ids, password = secured
    client = app.test_client()
    login(client, "owner", password)
    before = windows(db, ids["owner"])
    assert create(client, "wrong-token", ids["owner"], ["Monday", "Tuesday"]).status_code == 400
    assert windows(db, ids["owner"]) == before


def test_the_popup_offers_the_day_picker_and_the_page_explains_dragging(secured):
    app, _db, ids, password = secured
    client = app.test_client()
    login(client, "owner", password)
    page = client.get(f"/users/{ids['owner']}/availability").get_data(as_text=True)
    assert "data-availability-days" in page
    assert page.count('name="day_choice"') == 7
    assert "drag on the chart: down sets the time, sideways repeats it on other days" in page
