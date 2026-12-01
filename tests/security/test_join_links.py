"""Join-by-link invites: who can make and turn off a link, and what the link can and cannot do."""

import re
from datetime import timedelta

import pytest
from bson import ObjectId
from werkzeug.security import generate_password_hash

from app import utc_now
from tests.security.conftest import login, token

pytestmark = pytest.mark.security


def signed_in(app, name, password):
    client = app.test_client()
    return client, {"X-CSRF-Token": login(client, name, password)}


def make_link(client, headers, ids, days="7", uses="25"):
    return client.post(f"/groups/{ids['group']}/join-link", headers=headers, data={"expires_days": days, "max_uses": uses})


def link_token(client, ids):
    page = client.get(f"/groups/{ids['group']}").get_data(as_text=True)
    found = re.search(r"/join/([\w-]+)", page)
    assert found, "no invite link on the group page"
    return found.group(1)


def add_account(db, password, name):
    account_id = ObjectId()
    db.accounts.insert_one({"_id": account_id, "username": f"audit-{name}", "normalized_username": f"audit-{name}",
                            "password_hash": generate_password_hash(password, method="pbkdf2:sha256:1000"),
                            "auth_methods": ["password"]})
    return account_id


def test_owner_makes_a_link_and_only_a_hash_is_searchable(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    assert make_link(owner, headers, ids).status_code == 302
    value = link_token(owner, ids)
    stored = db.group_join_links.find_one({"group_id": ids["group"], "status": "active"})
    assert stored["max_uses"] == 25 and stored["uses"] == 0
    assert value not in str(stored) and stored["token_hash"] != value
    assert stored["expires_at"] - stored["created_at"] == timedelta(days=7)


def test_only_people_who_manage_members_can_make_or_turn_off_a_link(secured):
    app, db, ids, password = secured
    owner, owner_headers = signed_in(app, "owner", password)
    make_link(owner, owner_headers, ids)
    for name, expected in (("admin", 403), ("member", 403), ("outsider", 404)):
        client, headers = signed_in(app, name, password)
        assert make_link(client, headers, ids).status_code == expected
        assert client.post(f"/groups/{ids['group']}/join-link/revoke", headers=headers).status_code == expected
        assert "/join/" not in client.get(f"/groups/{ids['group']}").get_data(as_text=True)
    assert db.group_join_links.count_documents({"group_id": ids["group"], "status": "active"}) == 1


def test_an_admin_with_the_member_permission_can_make_a_link(secured):
    app, db, ids, password = secured
    db.groups.update_one({"_id": ids["group"]}, {"$set": {f"admin_permissions.{ids['admin']}": ["manage_members"]}})
    admin, headers = signed_in(app, "admin", password)
    assert make_link(admin, headers, ids).status_code == 302
    assert db.group_join_links.count_documents({"group_id": ids["group"], "status": "active"}) == 1


def test_link_choices_are_limited_and_demo_groups_have_no_links(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    for days, uses in (("0", "25"), ("365", "25"), ("7", "100000"), ("7", "abc"), ("x", "5")):
        assert make_link(owner, headers, ids, days, uses).status_code == 400
    assert db.group_join_links.count_documents({}) == 0
    db.groups.update_one({"_id": ids["group"]}, {"$set": {"is_demo": True, "demo_expires_at": utc_now() + timedelta(days=3)}})
    assert make_link(owner, headers, ids).status_code == 404


def test_opening_the_link_shows_only_the_group_name_and_does_not_join(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids)
    value = link_token(owner, ids)
    stranger = app.test_client()
    page = stranger.get(f"/join/{value}")
    html = page.get_data(as_text=True)
    assert page.status_code == 200 and "Private audit group" in html
    for secret in ("Private audit plan", "audit-owner", "audit-member", "PRIVATE-"):
        assert secret not in html
    assert db.groups.find_one({"_id": ids["group"]})["account_ids"] == [ids["owner"], ids["admin"], ids["member"]]
    assert db.group_join_links.find_one({"group_id": ids["group"]})["uses"] == 0


def test_joining_needs_a_signed_in_post_with_a_csrf_token(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids)
    value = link_token(owner, ids)
    stranger = app.test_client()
    assert stranger.post(f"/join/{value}").status_code == 400
    answer = stranger.post(f"/join/{value}", data={"csrf_token": token(stranger)})
    assert answer.status_code == 302 and "/login" in answer.headers["Location"]
    outsider, outsider_headers = signed_in(app, "outsider", password)
    assert outsider.post(f"/join/{value}").status_code == 400
    assert ids["outsider"] not in db.groups.find_one({"_id": ids["group"]})["account_ids"]


def test_someone_signed_in_joins_as_a_plain_member_and_a_repeat_costs_nothing(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids)
    value = link_token(owner, ids)
    outsider, outsider_headers = signed_in(app, "outsider", password)
    confirm = outsider.get(f"/join/{value}").get_data(as_text=True)
    assert "Join Private audit group" in confirm and "audit-outsider" in confirm
    assert outsider.post(f"/join/{value}", headers=outsider_headers).status_code == 302
    group = db.groups.find_one({"_id": ids["group"]})
    assert ids["outsider"] in group["account_ids"] and ids["outsider"] in group["member_ids"]
    assert group["account_roles"][str(ids["outsider"])] == "member"
    assert not group.get("admin_permissions", {}).get(str(ids["outsider"]))
    assert outsider.get(f"/groups/{ids['group']}").status_code == 200
    assert outsider.post(f"/join/{value}", headers=outsider_headers).status_code == 302
    assert db.group_join_links.find_one({"group_id": ids["group"]})["uses"] == 1
    assert len(db.groups.find_one({"_id": ids["group"]})["member_ids"]) == 4


def test_current_members_are_sent_to_the_group_without_using_the_link(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids)
    value = link_token(owner, ids)
    member, member_headers = signed_in(app, "member", password)
    assert member.get(f"/join/{value}").status_code == 302
    assert member.post(f"/join/{value}", headers=member_headers).status_code == 302
    assert db.group_join_links.find_one({"group_id": ids["group"]})["uses"] == 0


def test_a_link_stops_at_its_limit(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids, uses="1")
    value = link_token(owner, ids)
    other = add_account(db, password, "late")
    first, first_headers = signed_in(app, "outsider", password)
    assert first.post(f"/join/{value}", headers=first_headers).status_code == 302
    late, late_headers = signed_in(app, "late", password)
    assert late.get(f"/join/{value}").status_code == 404
    assert late.post(f"/join/{value}", headers=late_headers).status_code == 404
    assert other not in db.groups.find_one({"_id": ids["group"]})["account_ids"]
    assert db.group_join_links.find_one({"group_id": ids["group"]})["uses"] == 1


def test_expired_turned_off_and_replaced_links_stop_working(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    outsider, outsider_headers = signed_in(app, "outsider", password)
    make_link(owner, headers, ids)
    old = link_token(owner, ids)
    make_link(owner, headers, ids)
    new = link_token(owner, ids)
    assert old != new
    assert outsider.get(f"/join/{old}").status_code == 404
    assert outsider.post(f"/join/{old}", headers=outsider_headers).status_code == 404
    db.group_join_links.update_one({"status": "active"}, {"$set": {"expires_at": utc_now() - timedelta(seconds=1)}})
    assert outsider.get(f"/join/{new}").status_code == 404
    assert outsider.post(f"/join/{new}", headers=outsider_headers).status_code == 404
    make_link(owner, headers, ids)
    fresh = link_token(owner, ids)
    assert owner.post(f"/groups/{ids['group']}/join-link/revoke", headers=headers).status_code == 302
    assert outsider.post(f"/join/{fresh}", headers=outsider_headers).status_code == 404
    assert ids["outsider"] not in db.groups.find_one({"_id": ids["group"]})["account_ids"]
    assert db.group_join_links.count_documents({"group_id": ids["group"], "status": "active"}) == 0


def test_a_guessed_or_deleted_group_link_gives_the_same_answer(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids)
    value = link_token(owner, ids)
    stranger = app.test_client()
    guessed = stranger.get("/join/" + "a" * 32)
    assert guessed.status_code == 404
    db.groups.delete_one({"_id": ids["group"]})
    gone = stranger.get(f"/join/{value}")
    assert gone.status_code == 404
    assert gone.get_data(as_text=True) == guessed.get_data(as_text=True)


def test_signing_in_after_opening_the_link_returns_to_the_confirm_page_once(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids)
    value = link_token(owner, ids)
    guest = app.test_client()
    assert guest.get(f"/join/{value}").status_code == 200
    login(guest, "outsider", password)
    back = guest.get("/dashboard")
    assert back.status_code == 302 and back.headers["Location"].endswith(f"/join/{value}")
    assert guest.get("/dashboard").status_code == 200
    assert ids["outsider"] not in db.groups.find_one({"_id": ids["group"]})["account_ids"]


def test_the_group_page_never_shows_the_link_to_ordinary_members(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids)
    member, _ = signed_in(app, "member", password)
    body = member.get(f"/groups/{ids['group']}").get_data(as_text=True)
    assert "/join/" not in body and "Or share a link" not in body
    assert "Or share a link" in owner.get(f"/groups/{ids['group']}").get_data(as_text=True)


def test_deleting_the_account_that_made_a_link_turns_the_link_off(secured):
    app, db, ids, password = secured
    db.groups.update_one({"_id": ids["group"]}, {"$set": {f"admin_permissions.{ids['admin']}": ["manage_members"]}})
    admin, headers = signed_in(app, "admin", password)
    make_link(admin, headers, ids)
    value = link_token(admin, ids)
    response = admin.post("/account/delete", headers=headers, data={
        "confirm_username": "audit-admin", "confirm_permanent": "yes", "current_password": password})
    assert response.status_code == 302
    assert db.accounts.find_one({"_id": ids["admin"]}) is None
    outsider, _ = signed_in(app, "outsider", password)
    assert outsider.get(f"/join/{value}").status_code == 404
    assert db.group_join_links.count_documents({"group_id": ids["group"], "status": "active"}) == 0


def test_group_deletion_removes_its_links(secured):
    app, db, ids, password = secured
    owner, headers = signed_in(app, "owner", password)
    make_link(owner, headers, ids)
    db.groups.update_one({"_id": ids["group"]}, {"$set": {"account_ids": [ids["owner"]], "member_ids": [ids["owner"]]}})
    response = owner.post("/account/delete", headers=headers, data={
        "confirm_username": "audit-owner", "confirm_permanent": "yes", "current_password": password})
    assert response.status_code == 302
    assert db.group_join_links.count_documents({"group_id": ids["group"]}) == 0
