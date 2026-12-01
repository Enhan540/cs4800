"""Make an invite link, copy it, then sign up through it in a second browser (real browser)."""

import pytest
from playwright.sync_api import expect

from tests.security.test_browser import live_browser, sign_in  # noqa: F401

pytestmark = [pytest.mark.security, pytest.mark.browser]


def test_make_copy_and_join_through_a_link(live_browser):  # noqa: F811
    page, base, db, ids, password = live_browser
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
    sign_in(page, base, "owner", password)
    page.goto(f"{base}/groups/{ids['group']}")
    page.locator('[data-dialog-open="invite-dialog"]').click()
    panel = page.locator(".join-link-panel")
    panel.get_by_role("button", name="Create link").click()
    page.wait_for_url(f"**/groups/{ids['group']}")
    page.locator('[data-dialog-open="invite-dialog"]').click()
    field = page.locator("[data-join-link-field]")
    link = field.input_value()
    assert "/join/" in link
    page.locator("[data-copy-target]").click()
    expect(page.locator("[data-copy-target]")).to_have_text("Copied")
    assert page.evaluate("navigator.clipboard.readText()") == link

    # A brand-new visitor: sees only the group name, signs up, comes back, confirms.
    visitor = page.context.browser.new_context().new_page()
    visitor.goto(link)
    assert "Join Private audit group" in visitor.locator("h1").inner_text()
    assert "audit-owner" not in visitor.content() and "Private audit plan" not in visitor.content()
    visitor.get_by_role("link", name="Create an account").click()
    visitor.locator("#username").fill("link-newcomer")
    visitor.locator("#password").fill(password)
    visitor.locator("#confirm_password").fill(password)
    visitor.get_by_role("button", name="Create Account").click()
    visitor.wait_for_url("**/join/**")
    assert db.groups.find_one({"_id": ids["group"]})["account_ids"] == [ids["owner"], ids["admin"], ids["member"]]
    visitor.get_by_role("button", name="Join Private audit group").click()
    visitor.wait_for_url(f"**/groups/{ids['group']}")
    newcomer = db.accounts.find_one({"normalized_username": "link-newcomer"})
    group = db.groups.find_one({"_id": ids["group"]})
    assert newcomer["_id"] in group["account_ids"]
    assert group["account_roles"][str(newcomer["_id"])] == "member"
    assert "Or share a link" not in visitor.content()
