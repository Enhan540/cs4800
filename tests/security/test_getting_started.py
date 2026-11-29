"""The getting-started checklist ticks itself from real data and can be hidden and restored."""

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
    assert "2 of 4 steps done" in page and '<span class="visually-hidden">Done: </span>' in page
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


def test_checklist_disappears_when_everything_is_done(secured):
    app, db, ids, password = secured
    # The seeded owner has a shared group and a plan; add availability.
    client, _headers = app.test_client(), {}
    login(client, "owner", password)
    assert card(client)[1] is False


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
    assert not popup(done, "/groups")  # every step is already done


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
