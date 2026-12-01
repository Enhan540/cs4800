"""Privacy policy and Terms of Service: public, linked, complete, and free of private data."""

import pytest

from tests.security.conftest import login

pytestmark = pytest.mark.security


@pytest.mark.parametrize("path", ["/privacy", "/terms"])
def test_legal_pages_are_public_dated_and_link_to_each_other(secured, path):
    app, _db, _ids, _password = secured
    page = app.test_client().get(path).get_data(as_text=True)
    assert "Last updated November 30, 2026" in page
    assert 'href="/terms"' in page and 'href="/privacy"' in page
    assert 'href="/feedback?type=suggestion&amp;from=' in page


@pytest.mark.parametrize("path", ["/privacy", "/terms"])
def test_legal_pages_never_show_the_developer_address(secured, path):
    app, _db, _ids, _password = secured
    app.config.update(SUPPORT_EMAIL="support-canary@example.invalid", FEEDBACK_EMAIL="feedback-canary@example.invalid")
    page = app.test_client().get(path).get_data(as_text=True)
    assert "canary@example.invalid" not in page and "mailto:" not in page


def test_privacy_policy_covers_what_the_app_collects_and_who_handles_it(secured):
    app, _db, _ids, _password = secured
    page = app.test_client().get("/privacy").get_data(as_text=True)
    for phrase in (
        "one-way hash of your password", "Vercel", "MongoDB Atlas", "Resend", "Google",
        "only the cookies it needs", "no cookie banner", "under 13", "do not sell your information",
        "Limited Use requirements", "do not use it to train", "doesn't have an account",
        "Deleting your account", "can't be undone", "180 days", "Changes to this policy",
    ):
        assert phrase in page, phrase


def test_terms_cover_the_basics(secured):
    app, _db, _ids, _password = secured
    page = app.test_client().get("/terms").get_data(as_text=True)
    for phrase in (
        "as is", "No warranty", "at least 13 years old", "Using the app responsibly",
        "Delete account", "Changes to these terms", "student software project",
    ):
        assert phrase in page, phrase


def test_footer_and_signup_link_to_the_terms(secured):
    app, _db, _ids, password = secured
    anonymous = app.test_client()
    assert 'href="/terms">Terms</a>' in anonymous.get("/login").get_data(as_text=True)
    signup = anonymous.get("/register").get_data(as_text=True)
    assert "you agree to the" in signup and 'href="/terms"' in signup and 'href="/privacy"' in signup
    signed_in = app.test_client()
    login(signed_in, "owner", password)
    assert 'href="/terms">Terms</a>' in signed_in.get("/dashboard").get_data(as_text=True)


def test_the_pages_stay_readable_before_account_setup_is_finished(secured):
    app, db, ids, password = secured
    client = app.test_client()
    login(client, "owner", password)
    db.accounts.update_one({"_id": ids["owner"]}, {"$set": {"username": "x"}})  # fails username rules
    for path in ("/privacy", "/terms"):
        assert client.get(path).status_code == 200, path
