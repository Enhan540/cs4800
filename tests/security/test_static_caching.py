"""Static files: versioned URLs, long cache, and no account lookups."""

import re

import pytest

from tests.security.conftest import login

pytestmark = pytest.mark.security


def test_pages_link_static_files_with_a_content_version(secured):
    app, db, ids, password = secured
    html = app.test_client().get("/login").get_data(as_text=True)
    links = re.findall(r'(?:href|src)="(/static/[^"]+)"', html)
    assert links and all(re.search(r"\?v=[0-9a-f]{12}$", link) for link in links)


def test_a_versioned_file_is_cached_for_a_year_and_an_unversioned_one_is_not(secured):
    app, db, ids, password = secured
    client = app.test_client()
    versioned = client.get("/static/css/style.css?v=abc123")
    assert "immutable" in versioned.headers["Cache-Control"] and "max-age=31536000" in versioned.headers["Cache-Control"]
    assert "immutable" not in client.get("/static/css/style.css").headers.get("Cache-Control", "")


def test_pages_stay_uncacheable_and_missing_static_files_are_not_cached(secured):
    app, db, ids, password = secured
    client = app.test_client()
    assert client.get("/login").headers["Cache-Control"] == "no-store"
    missing = client.get("/static/css/nothing.css?v=abc")
    assert missing.status_code == 404 and "immutable" not in missing.headers.get("Cache-Control", "")


def test_a_signed_in_static_request_does_not_touch_the_account_database(secured):
    app, db, ids, password = secured
    client = app.test_client()
    login(client, "owner", password)
    calls = []
    from mongomock.collection import Collection
    original = Collection.find_one
    Collection.find_one = lambda self, *a, **k: (calls.append(self.name), original(self, *a, **k))[1]
    try:
        assert client.get("/static/css/style.css").status_code == 200
    finally:
        Collection.find_one = original
    assert "accounts" not in calls
