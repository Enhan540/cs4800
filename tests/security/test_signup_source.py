"""A link's ?ref= label is kept until sign-up, validated, and never shown."""

import os

import pytest

from tests.security.conftest import login, token
from tests.test_auth import auth_app_and_db, configured_google_client, start_google_login  # noqa: F401

pytestmark = pytest.mark.security


def signup(client, username):
    password = os.urandom(24).hex()
    return client.post("/register", data={
        "username": username, "email": "", "password": password,
        "confirm_password": password, "csrf_token": token(client),
    })


def source_of(db, username):
    return db.accounts.find_one({"normalized_username": username}).get("signup_source")


@pytest.mark.parametrize("path,expected", [
    ("/?ref=discord", "discord"),
    ("/?ref=Reddit-CS4800", "reddit-cs4800"),
    ("/login?ref=qr_flyer", "qr_flyer"),
    ("/privacy?ref=  friends ", "friends"),
])
def test_label_is_saved_on_the_account_at_signup(secured, path, expected):
    app, db, _ids, _password = secured
    client = app.test_client()
    assert client.get(path).status_code == 200
    assert signup(client, "ref-user").status_code == 302
    assert source_of(db, "ref-user") == expected
    with client.session_transaction() as state:
        assert "signup_ref" not in state  # used once


def test_no_label_means_no_field(secured):
    app, db, _ids, _password = secured
    client = app.test_client()
    client.get("/")
    signup(client, "plain-user")
    assert "signup_source" not in db.accounts.find_one({"normalized_username": "plain-user"})


@pytest.mark.parametrize("label", [
    "<script>alert(1)</script>", "has space", "x" * 33, "-leading", "", "caf%C3%A9", "a.b", "emoji%F0%9F%98%80",
])
def test_invalid_labels_are_ignored(secured, label):
    app, db, _ids, _password = secured
    client = app.test_client()
    client.get(f"/?ref={label}")
    signup(client, "odd-ref-user")
    assert "signup_source" not in db.accounts.find_one({"normalized_username": "odd-ref-user"})


def test_the_first_link_wins(secured):
    app, db, _ids, _password = secured
    client = app.test_client()
    client.get("/?ref=discord")
    client.get("/?ref=reddit")
    signup(client, "first-touch")
    assert source_of(db, "first-touch") == "discord"


def test_label_is_never_shown_or_echoed(secured):
    app, _db, _ids, _password = secured
    client = app.test_client()
    for path in ("/?ref=canarylabel", "/register", "/login", "/privacy", "/feedback"):
        assert "canarylabel" not in client.get(path).get_data(as_text=True), path


def test_signed_in_visitors_and_other_methods_do_not_set_it(secured):
    app, db, _ids, password = secured
    client = app.test_client()
    login(client, "owner", password)
    client.get("/dashboard?ref=discord")
    with client.session_transaction() as state:
        assert "signup_ref" not in state
    posting = app.test_client()
    posting.post("/login?ref=discord", data={"username": "x", "password": "y", "csrf_token": token(posting)})
    with posting.session_transaction() as state:
        assert "signup_ref" not in state


def test_a_failed_signup_keeps_the_label_for_the_retry(secured):
    app, db, _ids, _password = secured
    client = app.test_client()
    client.get("/?ref=discord")
    assert client.post("/register", data={"username": "ab", "email": "", "password": "x", "confirm_password": "y",
                                          "csrf_token": token(client)}).status_code == 400
    signup(client, "retry-user")
    assert source_of(db, "retry-user") == "discord"


def test_google_signup_records_the_label(auth_app_and_db):  # noqa: F811
    app, database = auth_app_and_db
    configured_google_client(app)
    client = app.test_client()
    client.get("/?ref=instagram")
    _response, state = start_google_login(client)
    assert client.get(f"/auth/google/callback?state={state}").status_code == 302
    assert database.accounts.find_one({"google_sub": "google-user-123"})["signup_source"] == "instagram"


def test_privacy_policy_explains_the_label(secured):
    app, _db, _ids, _password = secured
    page = app.test_client().get("/privacy").get_data(as_text=True)
    assert "Which link you came from" in page and "doesn't identify you" in page
