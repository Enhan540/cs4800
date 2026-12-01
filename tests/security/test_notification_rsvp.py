"""RSVP buttons in the notification drawer answer in JSON and stay in step with the plan page."""

from datetime import datetime

import pytest
from bson import ObjectId

from app import utc_now
from tests.security.conftest import login

pytestmark = pytest.mark.security

FETCH = {"X-Requested-With": "fetch", "Accept": "application/json"}


def scheduled_plan_with_notification(db, ids):
    db.plans.update_one({"_id": ids["plan"]}, {"$set": {
        "status": "scheduled", "scheduled_start": datetime(2027, 1, 4, 9), "scheduled_end": datetime(2027, 1, 4, 10)}})
    note = ObjectId()
    db.notifications.insert_one({"_id": note, "recipient_user_id": ids["member"], "type": "PLAN_SCHEDULED", "status": "unresolved",
                                 "plan_id": ids["plan"], "group_id": ids["group"], "created_at": utc_now(), "read_at": None,
                                 "metadata": {"plan_title": "Private audit plan", "scheduled_start": "2027-01-04T09:00:00",
                                              "scheduled_end": "2027-01-04T10:00:00"}})
    return note


def member_client(app, password):
    client = app.test_client()
    return client, {"X-CSRF-Token": login(client, "member", password)}


def test_the_drawer_gets_json_and_the_notification_is_settled(secured):
    app, db, ids, password = secured
    note = scheduled_plan_with_notification(db, ids)
    client, headers = member_client(app, password)
    response = client.post(f"/notifications/{note}/rsvp", headers={**headers, **FETCH}, data={"status": "attending"})
    assert response.status_code == 200 and response.is_json
    body = response.get_json()
    assert body["ok"] is True and body["status"] == "attending" and "unread_count" in body
    assert db.plans.find_one({"_id": ids["plan"]})["rsvps"][str(ids["member"])]["status"] == "attending"
    assert db.notifications.find_one({"_id": note})["status"] == "resolved"


def test_answering_again_from_a_stale_notification_gives_a_json_message_not_a_web_page(secured):
    app, db, ids, password = secured
    note = scheduled_plan_with_notification(db, ids)
    client, headers = member_client(app, password)
    client.post(f"/notifications/{note}/rsvp", headers={**headers, **FETCH}, data={"status": "attending"})
    again = client.post(f"/notifications/{note}/rsvp", headers={**headers, **FETCH}, data={"status": "not_attending"})
    assert again.status_code == 409 and again.is_json and again.get_json()["ok"] is False
    assert db.plans.find_one({"_id": ids["plan"]})["rsvps"][str(ids["member"])]["status"] == "attending"


def test_plain_form_posts_still_redirect(secured):
    app, db, ids, password = secured
    note = scheduled_plan_with_notification(db, ids)
    client, headers = member_client(app, password)
    response = client.post(f"/notifications/{note}/rsvp", headers=headers, data={"status": "not_attending"})
    assert response.status_code == 302 and response.headers["Location"].endswith("/dashboard")


def test_answering_on_the_plan_page_settles_the_notification(secured):
    app, db, ids, password = secured
    note = scheduled_plan_with_notification(db, ids)
    client, headers = member_client(app, password)
    assert client.post(f"/plans/{ids['plan']}/rsvp", headers=headers, data={"member_id": str(ids["member"]), "status": "attending"}).status_code == 302
    assert db.notifications.find_one({"_id": note})["status"] == "resolved"
    stale = client.post(f"/notifications/{note}/rsvp", headers={**headers, **FETCH}, data={"status": "not_attending"})
    assert stale.status_code == 409 and stale.is_json
    assert db.plans.find_one({"_id": ids["plan"]})["rsvps"][str(ids["member"])]["status"] == "attending"


def test_a_pending_answer_keeps_the_notification_open(secured):
    app, db, ids, password = secured
    note = scheduled_plan_with_notification(db, ids)
    client, headers = member_client(app, password)
    client.post(f"/plans/{ids['plan']}/rsvp", headers=headers, data={"member_id": str(ids["member"]), "status": "pending"})
    assert db.notifications.find_one({"_id": note})["status"] == "unresolved"


def test_nobody_can_answer_through_someone_elses_notification(secured):
    app, db, ids, password = secured
    note = scheduled_plan_with_notification(db, ids)
    owner = app.test_client()
    headers = {"X-CSRF-Token": login(owner, "owner", password)}
    response = owner.post(f"/notifications/{note}/rsvp", headers={**headers, **FETCH}, data={"status": "attending"})
    assert response.status_code == 409
    assert str(ids["member"]) not in db.plans.find_one({"_id": ids["plan"]}).get("rsvps", {})
    assert db.notifications.find_one({"_id": note})["status"] == "unresolved"


def test_an_unknown_status_is_refused(secured):
    app, db, ids, password = secured
    note = scheduled_plan_with_notification(db, ids)
    client, headers = member_client(app, password)
    assert client.post(f"/notifications/{note}/rsvp", headers={**headers, **FETCH}, data={"status": "maybe"}).status_code == 400
    assert db.notifications.find_one({"_id": note})["status"] == "unresolved"
