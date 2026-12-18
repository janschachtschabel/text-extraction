"""The Access tab in a real Chromium (package 27; ``pytest -m browser``): reached and used with
the keyboard only. The list loads with the application; a new key appears once in its box, both
copy buttons put their text on the clipboard, the list grows; the same name again answers the
form error on the name field; a revoke (confirmed) shrinks the list and keeps the focus on it.
axe finds nothing on the tab and on the new key's box."""

import hashlib
import re
from collections.abc import Iterator

import pytest
from playwright.sync_api import expect

from tests.ui.test_a11y_browser import _axe
from tests.ui.test_login_browser import serving
from tests.ui.test_playground_browser import log_in
from tests.ui.test_toolbar_browser import opened
from text_extraction.settings import ApiKey, Settings
from text_extraction.ui.i18n import translate

pytestmark = pytest.mark.browser

ADMIN_KEY = "access-admin-key-0123456789-secret"


@pytest.fixture
def access_ui() -> Iterator[str]:
    """The /ui URL of a service with one admin key of API_KEYS and managed keys on."""
    settings = Settings(
        auth_mode="api_key",
        ui_enabled=True,
        rate_limit_per_minute=10_000,
        api_keys=[
            ApiKey(name="root", role="admin", sha256=hashlib.sha256(ADMIN_KEY.encode()).hexdigest())
        ],
    )
    with serving(settings) as url:
        yield url


def test_access_tab_by_keyboard(access_ui: str) -> None:
    found: list[str] = []
    with opened(access_ui) as (page, console):
        page.on("dialog", lambda dialog: dialog.accept())
        log_in(page, ADMIN_KEY)
        page.wait_for_selector("#app-shell")

        # The tabs: End goes to Access, the last one.
        page.focus("#tab-extract")
        page.keyboard.press("End")
        expect(page.locator("#tab-access")).to_be_focused()
        expect(page.locator("#panel-access")).to_be_visible()
        entries = page.locator("#apikeys-list li.key-entry")
        expect(entries).to_have_count(1)
        expect(entries.first).to_have_attribute("data-source", "config")
        found += _axe(page, "access tab")

        page.focus("#apikeys-name")
        page.keyboard.type("bob")
        page.keyboard.press("Enter")
        field = page.locator("#apikeys-created-key")
        expect(field).to_have_value(re.compile(r"^[0-9a-f]{64}$"))
        expect(entries).to_have_count(2)
        status = page.locator("#ui-status")
        created = translate("en", "apikeys.created", name="bob")
        expect(status).to_have_text(f"{created} {translate('en', 'apikeys.once')}")
        found += _axe(page, "key created")
        key = field.input_value()

        page.locator("[data-copy-from=apikeys-created-key]").press("Enter")
        expect(status).to_have_text(translate("en", "status.copied"))
        assert page.evaluate("navigator.clipboard.readText()") == key
        page.locator("[data-copy-from=apikeys-handover]").press("Enter")
        expect(status).to_have_text(translate("en", "status.copied"))
        handover = page.evaluate("navigator.clipboard.readText()")
        assert handover == f"Open {access_ui} and log in with this key: {key}"

        # The same name again: the form error names the field and moves the focus there.
        page.focus("#apikeys-form button[type=submit]")
        page.keyboard.press("Enter")
        expect(page.locator("#result [role=alert]")).to_contain_text(
            translate("en", "error.conflict")
        )
        expect(page.locator("#apikeys-name")).to_have_attribute("aria-invalid", "true")
        expect(page.locator("#apikeys-name")).to_be_focused()

        page.locator("#apikeys-list li[data-name=bob] button").press("Enter")
        expect(entries).to_have_count(1)
        expect(status).to_have_text(translate("en", "apikeys.revoked", name="bob"))
        expect(page.locator("#apikeys-list")).to_be_focused()
        assert key not in page.content()  # the box is gone with the revoke's answer
    assert found == []
    assert console == []
