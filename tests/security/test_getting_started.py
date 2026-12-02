"""The getting-started checklist ticks itself from real data and can be hidden and restored."""

import re
import copy

import pytest
from bson import ObjectId

from tests.security.conftest import login
from tests.security.test_authorization import snapshot

pytestmark = pytest.mark.security


def fresh_account(app, db, password, name="newcomer"):
    """A signed-in account with no groups, availability or plans."""
    account = ObjectId()
    db.accounts.insert_one({"_id": account, "username": f"audit-{name}", "normalized_username": f"audit-{name}",
                            "password_hash": db.accounts.find_one({"normalized_username": "audit-owner"})["password_hash"],
                            "auth_methods": ["password"]})
    db.users.insert_one({"_id": account, "account_id": account, "linked_account_id": account,
                         "display_name": f"audit-{name}", "normalized_name": f"audit-{name}"})
    client = app.test_client()
    proof = login(client, name, password)
    return client, {"X-CSRF-Token": proof}, account


def card(client):
    page = client.get("/dashboard").get_data(as_text=True)
    return page, "Getting started" in page and "steps done" in page


def test_new_account_sees_the_checklist_with_nothing_done(secured):
    app, db, _ids, password = secured
    client, _headers, _account = fresh_account(app, db, password)
    page, shown = card(client)
    assert shown and "0 of 4 steps done" in page
    for title in ("Add your weekly availability", "Try a demo group", "Create a plan and find a time",
                  "Invite people, or add members without accounts"):
        assert title in page
    assert 'action="/groups/demo"' in page and 'href="/account/availability"' in page


def test_steps_tick_from_real_data(secured):
    app, db, _ids, password = secured
    client, headers, account = fresh_account(app, db, password)
    db.availability.insert_one({"user_id": account, "day": "Monday", "day_order": 0, "start_time": "09:00", "end_time": "10:00"})
    assert "1 of 4 steps done" in card(client)[0]
    client.post("/groups/demo", headers=headers)
    page = card(client)[0]
    assert "2 of 4 steps done" in page and '<span data-gs-sr class="visually-hidden">Done: </span>' in page
    demo = db.groups.find_one({"is_demo": True, "owner_account_id": account})
    db.plans.insert_one({"group_id": demo["_id"], "title": "Practice", "status": "planning"})
    assert "3 of 4 steps done" in card(client)[0]
    # Fake demo members don't count as inviting people.
    assert "Invite people, or add members without accounts" in card(client)[0]


def test_inviting_or_adding_a_member_without_an_account_completes_the_last_step(secured):
    app, db, _ids, password = secured
    client, headers, account = fresh_account(app, db, password)
    client.post("/groups/create", headers=headers, data={"name": "Real group"})
    real = db.groups.find_one({"owner_account_id": account, "is_demo": {"$ne": True}})
    assert client.post(f"/groups/{real['_id']}/managed-members", headers=headers, data={"display_name": "Grandma"}).status_code == 302
    page = card(client)[0]
    assert "2 of 4 steps done" in page  # a real group counts for step 2; Grandma for step 4


def test_finished_checklist_shows_four_of_four_so_the_page_can_celebrate(secured):
    app, db, ids, password = secured
    # The seeded owner has availability, a shared group and a plan: every step is done.
    client = app.test_client()
    login(client, "owner", password)
    page, shown = card(client)
    assert shown and "4 of 4 steps done" in page and 'data-complete="true"' in page
    assert "All set!" in page and "<span data-gs-note> · All set!</span>" in page  # visible, not hidden
    assert page.count("data-gs-action hidden") == 4  # every action button is already hidden


def test_hide_and_show_only_change_the_own_flag(secured):
    app, db, ids, password = secured
    client, headers, account = fresh_account(app, db, password)
    others = copy.deepcopy(snapshot(db))
    assert client.post("/account/getting-started/hide", headers=headers).status_code == 302
    assert db.accounts.find_one({"_id": account})["getting_started_hidden"] is True
    assert card(client)[1] is False
    assert "Show the checklist" in client.get("/account").get_data(as_text=True)
    assert client.post("/account/getting-started/show", headers=headers).status_code == 302
    assert "getting_started_hidden" not in db.accounts.find_one({"_id": account})
    assert card(client)[1] is True
    # No other account or record changed.
    assert snapshot(db) == others


@pytest.mark.parametrize("path", ["/account/getting-started/hide", "/account/getting-started/show"])
def test_toggles_need_login_and_csrf(secured, path):
    app, db, ids, password = secured
    anonymous = app.test_client()
    assert anonymous.post(path).status_code in {302, 400, 401}
    client, _headers, account = fresh_account(app, db, password)
    assert client.post(path).status_code == 400
    assert "getting_started_hidden" not in db.accounts.find_one({"_id": account})


def test_other_accounts_checklists_are_independent(secured):
    app, db, ids, password = secured
    hider, hider_headers, _account = fresh_account(app, db, password, "hider")
    seer, _headers, _other = fresh_account(app, db, password, "seer")
    hider.post("/account/getting-started/hide", headers=hider_headers)
    assert card(hider)[1] is False and card(seer)[1] is True


def popup(client, path):
    return 'class="getting-started-popup"' in client.get(path).get_data(as_text=True)


@pytest.mark.parametrize("path", ["/groups", "/account", "/groups/create"])
def test_corner_popup_appears_on_other_pages_but_not_the_dashboard(secured, path):
    app, db, _ids, password = secured
    client, _headers, _account = fresh_account(app, db, password)
    assert popup(client, path)
    assert not popup(client, "/dashboard") and card(client)[1]
    page = client.get(path).get_data(as_text=True)
    assert "Getting started · 0/4" in page and "Try a demo group" in page and 'action="/account/getting-started/hide"' in page


def test_popup_follows_progress_and_disappears_when_hidden_or_done(secured):
    app, db, ids, password = secured
    client, headers, account = fresh_account(app, db, password)
    db.availability.insert_one({"user_id": account, "day": "Monday", "day_order": 0, "start_time": "09:00", "end_time": "10:00"})
    assert "Getting started · 1/4" in client.get("/groups").get_data(as_text=True)
    client.post("/account/getting-started/hide", headers=headers)
    assert not popup(client, "/groups")
    done = app.test_client()
    login(done, "owner", password)
    finished = done.get("/groups").get_data(as_text=True)
    assert 'class="getting-started-popup"' in finished and 'data-complete="true"' in finished
    assert "Getting started · 4/4" in finished


def test_popup_never_shows_to_signed_out_visitors(secured):
    app, _db, _ids, _password = secured
    anonymous = app.test_client()
    for path in ("/", "/login", "/privacy", "/feedback"):
        assert not popup(anonymous, path)


def test_dashboard_card_has_space_below_it(secured):
    app, db, _ids, password = secured
    client, _headers, _account = fresh_account(app, db, password)
    page = client.get("/dashboard").get_data(as_text=True)
    assert 'aria-labelledby="getting-started-heading" style="margin-bottom: 2rem;"' in page


def test_status_endpoint_reports_progress_for_the_signed_in_account_only(secured):
    app, db, ids, password = secured
    client, headers, account = fresh_account(app, db, password)
    other, _other_headers, _other_account = fresh_account(app, db, password, "other")
    response = client.get("/account/getting-started/status")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    status = response.get_json()
    assert status["hidden"] is False and status["complete"] is False and status["done_count"] == 0 and status["total"] == 4
    assert [step["key"] for step in status["steps"]] == ["availability", "demo", "plan", "people"]
    assert not any(step["done"] for step in status["steps"])
    db.availability.insert_one({"user_id": account, "day": "Monday", "day_order": 0, "start_time": "09:00", "end_time": "10:00"})
    status = client.get("/account/getting-started/status").get_json()
    assert status["done_count"] == 1 and status["steps"][0] == {"key": "availability", "done": True}
    assert other.get("/account/getting-started/status").get_json()["done_count"] == 0
    assert set(status) == {"hidden", "complete", "done_count", "total", "steps"}  # nothing else is exposed


def test_status_reports_complete_and_hidden(secured):
    app, db, ids, password = secured
    owner = app.test_client()
    proof = login(owner, "owner", password)
    assert owner.get("/account/getting-started/status").get_json()["complete"] is True
    owner.post("/account/getting-started/hide", headers={"X-CSRF-Token": proof})
    assert owner.get("/account/getting-started/status").get_json() == {"hidden": True}


def test_status_needs_login(secured):
    app, _db, _ids, _password = secured
    response = app.test_client().get("/account/getting-started/status")
    assert response.status_code in {302, 401}


def test_script_hides_quietly_without_a_message_on_the_next_page(secured):
    app, db, ids, password = secured
    client, headers, account = fresh_account(app, db, password)
    response = client.post("/account/getting-started/hide",
                           headers={**headers, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"})
    assert response.status_code == 200 and response.get_json() == {"ok": True}
    assert db.accounts.find_one({"_id": account})["getting_started_hidden"] is True
    assert "checklist is hidden" not in client.get("/groups").get_data(as_text=True)


def test_markup_hooks_and_script_are_wired_for_signed_in_pages_only(secured):
    app, db, ids, password = secured
    client, _headers, _account = fresh_account(app, db, password)
    dashboard = client.get("/dashboard").get_data(as_text=True)
    for hook in ('data-getting-started data-complete="false"', 'data-step="availability"', "data-gs-mark", "data-gs-sr",
                 "data-gs-action", 'data-gs-summary="card"', "data-gs-note hidden"):
        assert hook in dashboard, hook
    assert 'data-gs-summary="popup"' in client.get("/groups").get_data(as_text=True)
    assert re.search(r'<script src="/static/js/getting-started\.js\?v=[0-9a-f]{12}" data-status-url="/account/getting-started/status" defer></script>', dashboard)
    script = client.get("/static/js/getting-started.js")
    assert script.status_code == 200 and b"prefers-reduced-motion" in script.data and b"container.animate" in script.data
    assert "getting-started.js" not in app.test_client().get("/login").get_data(as_text=True)


def test_availability_is_explained_in_plain_words_where_people_meet_it(secured):
    app, db, ids, password = secured
    anonymous = app.test_client().get("/").get_data(as_text=True)
    assert "Set your usual weekly hours once. No grid to fill in for every event." in anonymous
    client, _headers, account = fresh_account(app, db, password)
    page = client.get(f"/users/{account}/availability").get_data(as_text=True)
    assert "What is availability?" in page and "not tied to one event" in page and "repeats every week" in page
    assert "Set your usual weekly hours once. They repeat every week and work for every group." in client.get("/dashboard").get_data(as_text=True)
