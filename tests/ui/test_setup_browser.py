"""The first-admin setup in a real Chromium (package 27; ``pytest -m browser``): the setup box
shows in place of the login box, a wrong code is tied to the code field, a name creates the
admin key, which is shown once and copied, and "Log in now" stores it and opens the application
with the Access tab, as the login box does. axe finds nothing on the box and on the key's box."""

import hashlib
import re
from collections.abc import Iterator

import pytest
from playwright.sync_api import expect
from pydantic import SecretStr

from tests.ui.test_a11y_browser import _axe
from tests.ui.test_login_browser import serving
from tests.ui.test_toolbar_browser import opened
from text_extraction.settings import ApiKey, Settings
from text_extraction.ui.i18n import translate

pytestmark = pytest.mark.browser

ROOT_KEY = "setup-root-key-0123456789-secret"
CODE = "setup-code-0123456789"


@pytest.fixture
def setup_ui() -> Iterator[str]:
    """The /ui URL of a fresh service with the setup on and a SETUP_CODE."""
    settings = Settings(
        auth_mode="api_key",
        ui_enabled=True,
        rate_limit_per_minute=10_000,
        setup_enabled=True,
        setup_code=SecretStr(CODE),
        api_keys=[
            ApiKey(name="root", role="admin", sha256=hashlib.sha256(ROOT_KEY.encode()).hexdigest())
        ],
    )
    with serving(settings) as url:
        yield url


def test_setup_then_log_in_now(setup_ui: str) -> None:
    found: list[str] = []
    with opened(setup_ui) as (page, console):
        expect(page.locator("#setup-form")).to_be_visible()
        expect(page.locator("#login-form")).to_be_hidden()  # folded below the setup form
        found += _axe(page, "setup box")

        # A wrong code: the error is tied to the code field, which gets the focus.
        page.fill("#setup-name", "jan")
        page.fill("#setup-code", "wrong-code-0123456789")
        page.locator("#setup-form button[type=submit]").press("Enter")
        expect(page.locator("#setup-error")).to_have_text(translate("en", "setup.code_wrong"))
        expect(page.locator("#setup-code")).to_have_attribute("aria-invalid", "true")
        expect(page.locator("#setup-code")).to_be_focused()
        expect(page.locator("#setup-name")).to_have_value("jan")
        found += _axe(page, "setup error")

        page.fill("#setup-code", CODE)
        page.keyboard.press("Enter")
        field = page.locator("#setup-key")
        expect(field).to_have_value(re.compile(r"^[0-9a-f]{64}$"))
        expect(field).to_be_focused()
        status = page.locator("#ui-status")
        created = translate("en", "setup.created", name="jan")
        expect(status).to_have_text(f"{created} {translate('en', 'apikeys.once')}")
        found += _axe(page, "setup key")
        key = field.input_value()

        page.locator("[data-copy-from=setup-key]").press("Enter")
        expect(status).to_have_text(translate("en", "status.copied"))
        assert page.evaluate("navigator.clipboard.readText()") == key

        page.locator("[data-action=setup-login]").press("Enter")
        page.wait_for_selector("#app-shell")
        expect(page.locator("#tab-access")).to_be_visible()
        assert page.evaluate("sessionStorage.getItem('te.apiKey')") == key
        assert key not in page.content()  # the key's box is gone with the login

        # A reload logs in again with the stored key; the setup is closed for good.
        page.reload()
        page.wait_for_selector("#app-shell")
        expect(page.locator("#setup-form")).to_have_count(0)
    assert found == []
    assert console == []


def test_an_admin_with_a_key_logs_in_from_the_setup_page(setup_ui: str) -> None:
    """The setup page holds the login form folded: an admin with the init key logs in there,
    which closes the setup; a reload with the stored key logs in again (also while the setup is
    still open in another browser)."""
    found: list[str] = []
    with opened(setup_ui) as (page, console):
        summary = page.locator("#setup-login > summary")
        expect(summary).to_have_text(translate("en", "setup.have_key"))
        summary.press("Enter")
        expect(page.locator("#login-api-key")).to_be_visible()
        found += _axe(page, "setup box with the login")
        page.fill("#login-api-key", ROOT_KEY)
        page.locator("#login-form button[type=submit]").press("Enter")
        page.wait_for_selector("#app-shell")
        expect(page.locator("#tab-access")).to_be_visible()

        # The admin's login closed the setup: a fresh tab gets the plain login box.
        page.evaluate("sessionStorage.clear()")
        page.reload()
        expect(page.locator("#login-form")).to_be_visible()
        expect(page.locator("#setup-form")).to_have_count(0)
    assert found == []
    assert console == []


def test_a_stored_key_logs_in_on_the_setup_page(setup_ui: str) -> None:
    with opened(setup_ui) as (page, console):
        expect(page.locator("#setup-form")).to_be_visible()
        page.evaluate(f"sessionStorage.setItem('te.apiKey', {ROOT_KEY!r})")
        page.reload()
        page.wait_for_selector("#app-shell")
        expect(page.locator("#tab-access")).to_be_visible()
    assert console == []
