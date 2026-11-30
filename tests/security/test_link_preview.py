"""Shared links get a title and description (Discord, Slack, search) on public and signed-in pages."""

import pytest

from tests.security.conftest import login

pytestmark = pytest.mark.security


@pytest.mark.parametrize("path", ["/", "/login", "/register", "/privacy", "/feedback"])
def test_public_pages_carry_the_link_preview_tags(secured, path):
    app, _db, _ids, _password = secured
    page = app.test_client().get(path).get_data(as_text=True)
    assert '<meta property="og:title" content="Group Planner · Find time together">' in page
    assert '<meta property="og:description" content="Plan events with your group' in page
    assert '<meta name="description" content="Plan events with your group' in page
    assert '<meta property="og:site_name" content="Group Planner">' in page


def test_preview_tags_hold_no_account_or_link_data(secured):
    app, _db, _ids, password = secured
    client = app.test_client()
    client.get("/?ref=canarylabel")
    page = client.get("/").get_data(as_text=True)
    head = page.split("</head>", 1)[0]
    assert "canarylabel" not in head
    login(client, "owner", password)
    head = client.get("/dashboard").get_data(as_text=True).split("</head>", 1)[0]
    assert "owner" not in head.split('property="og:title"', 1)[1].split("\n", 1)[0]
