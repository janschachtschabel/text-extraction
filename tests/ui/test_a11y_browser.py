"""The playground's accessibility in a real Chromium (rulings P12-S8, P12-S9; marker
``browser``): axe-core finds no WCAG 2.2 A or AA violation in any state of the UI in either
language; the tabs follow the WAI-ARIA keyboard pattern; focus is visible; the 3 s progress
refresh keeps focus and announces each state once; ``#ui-status`` says when a request runs and
how it ended; a form error is tied to its field; the language switch keeps the login.

axe-core is the vendored, pinned release (``tests/ui/vendor``), injected with ``page.evaluate``
so the page's CSP stays as it is. No rule and no element is excluded."""

import hashlib
import re
import time
from collections.abc import Iterator
from typing import Any, Final

import httpx
import pytest
from playwright.sync_api import Page, expect
from pytest_httpserver import HTTPServer
from werkzeug import Request, Response

from tests.ui.test_a11y_markup import AXE_FILE
from tests.ui.test_playground_browser import PAGES, _page, browsing, serving
from text_extraction.settings import ApiKey, Settings
from text_extraction.ui.i18n import LANGUAGES, Language, translate
from text_extraction.ui.routes import ACCESS_TAB, TABS

pytestmark = pytest.mark.browser
expect.set_options(timeout=45_000)  # a job's view refreshes every 3 s

ADMIN_KEY = "admin-key-0123456789-raw-secret"
# The tabs an admin key sees while managed keys are on (the default): the Access tab last.
ADMIN_TABS: Final = (*TABS, ACCESS_TAB)
# The WCAG levels the playground meets (Global Constraints: WCAG 2.2 A and AA).
AXE_TAGS: Final = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]
# A page that answers after this many seconds, so a request or a job stays visibly running.
SLOW_PATH = "/slow.html"
SLOW_SECONDS = 10.0
_AXE_RUN: Final = (
    "async tags => { const result = await axe.run(document, {runOnly: {type: 'tag', values:"
    " tags}, resultTypes: ['violations']}); return result.violations.map(violation => ({id:"
    " violation.id, help: violation.help, targets: violation.nodes.map(node =>"
    " node.target.join(' '))})); }"
)
# Records every text #ui-status shows, in order.
_RECORD_STATUS: Final = (
    "() => { window.uiStatusTexts = []; const status = document.getElementById('ui-status');"
    " new MutationObserver(() => window.uiStatusTexts.push(status.textContent)).observe(status,"
    " {childList: true, characterData: true, subtree: true}); }"
)


ROBOTS: Final = "User-agent: *\nDisallow: /impressum.html\n"
# The site of ``PAGES`` with a social network link on the start page and a link one level too
# deep from /docs/a.html: its tree has a folded section, a "type open" leaf and a social link.
SOCIAL: Final = "https://www.youtube.com/@example"
SITE: Final = {
    **PAGES,
    "/": (PAGES["/"][0], [*PAGES["/"][1], SOCIAL]),
    "/docs/a.html": (PAGES["/docs/a.html"][0], ["/docs/12345"]),
}
TREE_URLS: Final = 6  # the five pages and /docs/12345, linked only


def _serve(httpserver: HTTPServer) -> str:
    def handle(request: Request) -> Response:
        if request.path == SLOW_PATH:
            time.sleep(SLOW_SECONDS)
            return Response(_page("Slow page", []), content_type="text/html; charset=utf-8")
        if request.path == "/robots.txt":  # one crawled-page link is blocked (package 16)
            return Response(ROBOTS, content_type="text/plain")
        found = SITE.get(request.path)
        if found is None:
            return Response("Not found", status=404, content_type="text/plain")
        return Response(_page(*found), content_type="text/html; charset=utf-8")

    httpserver.expect_request(re.compile(".*")).respond_with_handler(handle)
    return httpserver.url_for("/").rstrip("/")


def _tree(page: Page, origin: str, state: str) -> list[str]:
    """Read the local site's structure from its tab and show its tree; the axe violations of the
    tree as it opens (its sections folded) and with every node unfolded."""
    page.click("#tab-site-structure")
    page.fill("#site-url", f"{origin}/")
    page.fill("#site-depth", "1")
    _submit(page, "site-structure")
    site = page.locator("#result .tree-view")
    expect(site.locator(".tree-head-line .state")).to_have_attribute("data-value", "completed")
    view = page.locator("#result .tree-view")
    expect(view.locator("input[name=url]")).to_have_count(TREE_URLS)
    blocked = view.locator("input[data-blocked=robots]")
    expect(blocked).to_have_count(1)  # the imprint, disabled, with its badge in the label
    expect(blocked).to_be_disabled()
    expect(view.locator("button.fold[aria-expanded=false]")).to_have_count(1)  # docs/
    expect(view.locator(".tree-social a")).to_have_attribute("href", SOCIAL)
    found = _axe(page, f"{state}, folded")
    view.locator("[data-action=tree-unfold-all]").click()
    expect(view.locator(".type-open")).to_be_visible()  # /docs/12345
    found += _axe(page, f"{state}, unfolded")
    return found


@pytest.fixture
def ui(httpserver: HTTPServer) -> Iterator[tuple[str, str]]:
    """The /ui URL of a service with one admin key (so the forms show "Site rules", disabled
    here: no browser) and the local site's origin."""
    origin = _serve(httpserver)
    settings = Settings(
        auth_mode="api_key",
        ui_enabled=True,
        rate_limit_per_minute=10_000,
        fetch_allow_private_networks=True,
        outbound_min_delay_ms=0,
        api_keys=[
            ApiKey(name="root", role="admin", sha256=hashlib.sha256(ADMIN_KEY.encode()).hexdigest())
        ],
    )
    with serving(settings) as url:
        yield url, origin


@pytest.fixture
def ui_unblock() -> Iterator[str]:
    """The /ui URL of a service with one admin key and ``BROWSER_ENABLED`` and
    ``BROWSER_UNBLOCK_ENABLED`` on, so the forms offer "Site rules" enabled (ruling R-P12-6).
    Nothing is rendered: the app needs no browser worker to show its forms."""
    settings = Settings(
        auth_mode="api_key",
        ui_enabled=True,
        rate_limit_per_minute=10_000,
        browser_enabled=True,
        browser_unblock_enabled=True,
        api_keys=[
            ApiKey(name="root", role="admin", sha256=hashlib.sha256(ADMIN_KEY.encode()).hexdigest())
        ],
    )
    with serving(settings) as url:
        yield url


def _axe(page: Page, state: str) -> list[str]:
    """The axe violations of ``page`` as "<state>: <rule> <target>: <help>" lines."""
    if not page.evaluate("typeof window.axe !== 'undefined'"):
        page.evaluate(AXE_FILE.read_text(encoding="utf-8"))
    violations: list[dict[str, Any]] = page.evaluate(_AXE_RUN, AXE_TAGS)
    return [
        f"{state}: {violation['id']} {target}: {violation['help']}"
        for violation in violations
        for target in violation["targets"]
    ]


def _log_in(page: Page, key: str = ADMIN_KEY) -> None:
    page.fill("#login-api-key", key)
    page.click("#login-form button[type=submit]")


def _submit(page: Page, tab: str) -> None:
    page.locator(f"#panel-{tab} button[type=submit]").click()


def _form_error(page: Page) -> list[str]:
    """Send invalid options from the extract tab (its Advanced section opened here, whatever
    came before) and check the form error; the field is emptied again."""
    page.click("#tab-extract")
    section = page.locator("#panel-extract details.advanced")
    if section.get_attribute("open") is None:
        section.locator("summary").click()
    page.fill("#extract-options", "{")
    _submit(page, "extract")
    expect(page.locator("#result [data-error-for]")).to_be_visible()
    found = _axe(page, "form error")
    page.fill("#extract-options", "")
    return found


def test_axe_reports_a_violation() -> None:
    """The harness itself: the injected axe-core is 4.14.0 and reports a known violation."""
    with browsing("about:blank") as (page, console):
        page.set_content(
            "<html lang='en'><head><title>Probe</title></head>"
            "<body><main><img src='x.png'></main></body></html>"
        )
        found = _axe(page, "probe")
        version = page.evaluate("axe.version")
    assert version == "4.14.0"
    assert [line.split(" ")[1] for line in found] == ["image-alt"]
    assert [line for line in console if "x.png" not in line] == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_axe_finds_no_violations(ui: tuple[str, str], language: Language) -> None:
    url, origin = ui
    found: list[str] = []
    with browsing(f"{url}?lang={language}") as (page, console):
        found += _axe(page, "login")
        _log_in(page, "wrong-key-0123456789")
        expect(page.locator("#login-form .error")).to_be_visible()
        found += _axe(page, "login with an error")

        _log_in(page)
        page.wait_for_selector("#app-shell")
        expect(page.locator("#result .result-empty")).to_be_visible()
        found += _axe(page, "empty result card")
        for tab in ADMIN_TABS:
            page.click(f"#tab-{tab.name}")
            expect(page.locator(f"#panel-{tab.name}")).to_be_visible()
            for summary in page.locator(f"#panel-{tab.name} details.advanced > summary").all():
                summary.click()
            found += _axe(page, f"tab {tab.name}")

        page.click("#tab-extract")
        page.fill("#extract-url", f"{origin}/docs/a.html")
        _submit(page, "extract")
        expect(page.locator("#result h3.title")).to_have_text("Docs A")
        found += _axe(page, "extract result")
        page.evaluate(
            "document.querySelectorAll('#result details').forEach(d => { d.open = true; })"
        )
        expect(page.locator("#result button[data-action=copy]")).to_be_visible()
        found += _axe(page, "extract result, expanded")

        found += _form_error(page)

        page.click("#tab-batch")
        page.fill("#batch-urls", f"{origin}{SLOW_PATH}")
        _submit(page, "batch")
        job = page.locator("#result section.job")
        expect(job.locator(".state")).to_have_attribute("data-value", re.compile("queued|running"))
        found += _axe(page, "running progress")
        expect(job.locator(".state")).to_have_attribute("data-value", "completed")
        found += _axe(page, "completed progress")

        page.click("#tab-batch-file")
        page.locator("#panel-batch-file input[type=file]").set_input_files(
            {
                "name": "urls.csv",
                "mimeType": "text/csv",
                "buffer": f"url\n{origin}/docs/a.html\njavascript:alert(1)\n".encode(),
            }
        )
        _submit(page, "batch-file")
        expect(page.locator("#result section.batch-preview")).to_be_visible()
        found += _axe(page, "batch preview")

        found += _tree(page, origin, "site tree")

    assert found == [], "\n".join(found)
    assert console == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_chunk_result_adds_no_tab_stops_per_chunk(ui: tuple[str, str], language: Language) -> None:
    """A chunk result with many chunks: no chunk takes the focus (P15-R8), and axe is clean with
    every section open."""
    url, _origin = ui
    text = "\n\n".join(
        f"Paragraph {n} says something about chunking in the playground." for n in range(60)
    )
    with browsing(f"{url}?lang={language}") as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.click("#tab-chunk")
        page.fill("#chunk-text", text)
        page.fill("#chunk-chunking", '{"strategy": "recursive", "size": 200}')
        _submit(page, "chunk")
        expect(page.locator("#result ol.chunks")).to_be_visible()
        assert page.locator("#result ol.chunks > li").count() > 10
        assert page.locator("#result ol.chunks pre[tabindex]").count() == 0
        page.evaluate(
            "document.querySelectorAll('#result details').forEach(d => { d.open = true; })"
        )
        found = _axe(page, "chunk result, expanded")
    assert found == [], "\n".join(found)
    assert console == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_axe_finds_no_violations_on_a_phone(ui: tuple[str, str], language: Language) -> None:
    """The login, every tab with its Advanced section open, an extract result with every
    details element open, a form error and the site tree (folded and unfolded), at 390 x 844."""
    url, origin = ui
    found: list[str] = []
    with browsing(f"{url}?lang={language}") as (page, console):
        page.set_viewport_size({"width": 390, "height": 844})
        found += _axe(page, "phone login")
        _log_in(page)
        page.wait_for_selector("#app-shell")
        expect(page.locator("#result .result-empty")).to_be_visible()
        found += _axe(page, "phone empty result card")
        for tab in ADMIN_TABS:
            page.click(f"#tab-{tab.name}")
            expect(page.locator(f"#panel-{tab.name}")).to_be_visible()
            for summary in page.locator(f"#panel-{tab.name} details.advanced > summary").all():
                if summary.evaluate("s => !s.parentElement.open"):
                    summary.click()
            found += _axe(page, f"phone tab {tab.name}")

        page.click("#tab-extract")
        page.fill("#extract-url", f"{origin}/docs/a.html")
        _submit(page, "extract")
        expect(page.locator("#result h3.title")).to_have_text("Docs A")
        page.evaluate(
            "document.querySelectorAll('#result details').forEach(d => { d.open = true; })"
        )
        expect(page.locator("#result button[data-action=copy]")).to_be_visible()
        found += _axe(page, "phone extract result, expanded")
        found += _form_error(page)

        page.click("#tab-batch")
        page.fill("#batch-urls", f"{origin}/docs/a.html\n{origin}/docs/b.html")
        _submit(page, "batch")
        job = page.locator("#result section.job")
        expect(job.locator(".state")).to_have_attribute("data-value", "completed")
        found += _axe(page, "phone completed progress (scrolling items table)")

        found += _tree(page, origin, "phone site tree")

    assert found == [], "\n".join(found)
    assert console == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_axe_finds_no_violations_with_maximum_extraction_on(
    ui_unblock: str, language: Language
) -> None:
    with browsing(f"{ui_unblock}?lang={language}") as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        expect(page.locator("#panel-extract")).to_be_visible()
        expect(page.locator("#extract-access-ignore")).to_be_enabled()
        expect(page.locator("#extract-mode-fast-hint")).to_be_visible()
        found = _axe(page, "extract tab, maximum extraction on")
        # The "Unblock browser" box (package 22) shows under "ignore" only, ticked, and the
        # keyboard reaches and toggles it.
        box = page.locator("#extract-unblock")
        expect(box).to_be_hidden()
        page.locator("#extract-access-ignore").check()
        expect(box).to_be_visible()
        expect(box).to_be_checked()
        expect(page.locator("label[for=extract-unblock]")).to_have_text(
            translate(language, "access.unblock_box")
        )
        box.focus()
        page.keyboard.press("Space")
        expect(box).not_to_be_checked()
        found += _axe(page, "extract tab, unblock box shown")
        page.locator("#extract-access-report").check()
        expect(box).to_be_hidden()

    assert found == [], "\n".join(found)
    assert console == []


def test_tabs_follow_the_aria_keyboard_pattern(ui: tuple[str, str]) -> None:
    url, _ = ui
    names = [tab.name for tab in ADMIN_TABS]

    def selected(page: Page) -> list[Any]:
        state: list[Any] = page.evaluate(
            "() => [document.activeElement.id,"
            " document.querySelector('[role=tab][aria-selected=true]').id,"
            " [...document.querySelectorAll('[role=tabpanel]:not([hidden])')].map(p => p.id)]"
        )
        return state

    def at(name: str) -> list[Any]:
        return [f"tab-{name}", f"tab-{name}", [f"panel-{name}"]]

    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.focus("#tab-extract")
        page.keyboard.press("ArrowRight")
        assert selected(page) == at(names[1])
        page.keyboard.press("ArrowLeft")
        assert selected(page) == at(names[0])
        page.keyboard.press("ArrowLeft")  # wraps around
        assert selected(page) == at(names[-1])
        page.keyboard.press("Home")
        assert selected(page) == at(names[0])
        page.keyboard.press("End")
        assert selected(page) == at(names[-1])
        page.keyboard.press("ArrowRight")  # wraps around
        assert selected(page) == at(names[0])
        tabindex = page.evaluate(
            "() => [...document.querySelectorAll('[role=tab]')].map(t => t.tabIndex)"
        )
        assert tabindex == [0] + [-1] * (len(names) - 1)
        page.keyboard.press("Tab")  # out of the tab list, into the panel
        assert page.evaluate("document.activeElement.id") == "panel-extract"
    assert console == []


def test_focus_is_visible(ui: tuple[str, str]) -> None:
    url, _ = ui
    with browsing(url) as (page, console):
        page.keyboard.press("Tab")
        skip = page.evaluate(
            "() => { const link = document.activeElement; const box ="
            " link.getBoundingClientRect(); return [link.getAttribute('href'), box.top >= 0 &&"
            " box.width > 1 && box.height > 1]; }"
        )
        assert skip == ["#app", True]
        for _ in range(10):
            page.keyboard.press("Tab")
            if page.evaluate("document.activeElement.tagName") == "BUTTON":
                break
        outline = page.evaluate(
            "() => { const style = getComputedStyle(document.activeElement);"
            " return [style.outlineStyle, parseFloat(style.outlineWidth)]; }"
        )
        assert outline[0] != "none"
        assert outline[1] >= 2
    assert console == []


def test_progress_refresh_keeps_focus_and_announces_once(ui: tuple[str, str]) -> None:
    url, origin = ui
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.evaluate(_RECORD_STATUS)
        page.click("#tab-batch")
        page.fill("#batch-urls", f"{origin}{SLOW_PATH}")
        _submit(page, "batch")
        job = page.locator("#result section.job")
        job_id = job.get_attribute("data-job")
        cancel = f"job-{job_id}-cancel"
        page.focus(f"[id='{cancel}']")
        for _ in range(2):  # two refreshes while the job runs
            with page.expect_response(lambda response: "/ui/run/progress" in response.url):
                pass
            page.wait_for_timeout(200)  # the swap settles
            assert page.evaluate("document.activeElement.id") == cancel
        expect(job.locator(".state")).to_have_attribute("data-value", "completed")
        page.wait_for_timeout(200)
        texts: list[str] = page.evaluate("window.uiStatusTexts")

    sending = translate("en", "status.sending")
    announced = [text for text in texts if text != sending]
    states = [
        translate("en", "status.job", id=job_id, state=translate("en", f"job_state.{state}"))
        for state in ("queued", "running", "completed")
    ]
    assert texts.count(sending) == 1  # the refresh is no request of the user's
    assert announced[0] == states[0]
    assert announced[-1] == states[-1]
    assert set(announced) <= set(states)
    assert len(announced) == len(set(announced))  # each state once
    assert console == []


def test_busy_status_while_a_request_runs(ui: tuple[str, str]) -> None:
    url, origin = ui
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        status = page.locator("#ui-status[role=status][aria-live=polite]")
        page.fill("#extract-url", f"{origin}{SLOW_PATH}")
        _submit(page, "extract")
        expect(status).to_have_text(translate("en", "status.sending"))
        expect(page.locator("#result")).to_have_attribute("aria-busy", "true")
        expect(status).to_have_text(re.compile(r"^Result: success, \d+\.\d\d s$"))
        expect(page.locator("#result")).not_to_have_attribute("aria-busy", "true")
    assert console == []


def test_error_is_associated_with_its_field(ui: tuple[str, str]) -> None:
    url, origin = ui
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        options = page.locator("#extract-options")
        hint = options.get_attribute("aria-describedby")
        page.fill("#extract-url", f"{origin}/docs/a.html")
        page.click("#panel-extract details.advanced > summary")
        page.fill("#extract-options", "{")
        _submit(page, "extract")
        error = page.locator("#result [data-error-for=extract-options]")
        expect(error).to_have_attribute("role", "alert")
        expect(options).to_have_attribute("aria-invalid", "true")
        expect(options).to_have_attribute("aria-describedby", f"{hint} extract-options-error")
        assert page.evaluate("document.activeElement.id") == "extract-options"

        page.fill("#extract-options", "")
        _submit(page, "extract")
        expect(page.locator("#result h3.title")).to_have_text("Docs A")
        expect(options).not_to_have_attribute("aria-invalid", "true")
        expect(options).to_have_attribute("aria-describedby", str(hint))
    assert console == []


def test_screenshot_custom_fields_follow_the_preset(ui: tuple[str, str]) -> None:
    """The custom fields are enabled only with the preset "custom"; a 422 of one of them is tied
    to its control like any form error, and axe finds nothing in either state."""
    url, origin = ui
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.click("#tab-screenshot")
        quality = page.locator("#screenshot-quality")
        expect(quality).to_be_disabled()
        found = _axe(page, "screenshot, preset page")

        page.select_option("#screenshot-preset", "social")
        expect(quality).to_be_disabled()
        page.select_option("#screenshot-preset", "custom")
        expect(quality).to_be_enabled()
        found += _axe(page, "screenshot, preset custom")

        page.fill("#screenshot-url", f"{origin}/docs/a.html")
        page.fill("#screenshot-quality", "50")
        _submit(page, "screenshot")
        error = page.locator("#result [data-error-for=screenshot-quality]")
        expect(error).to_have_attribute("role", "alert")
        expect(error).to_contain_text("quality needs format jpeg or webp")
        expect(quality).to_have_attribute("aria-invalid", "true")
        assert "screenshot-quality-error" in str(quality.get_attribute("aria-describedby"))
        assert page.evaluate("document.activeElement.id") == "screenshot-quality"
        found += _axe(page, "screenshot, error at the quality")

        page.select_option("#screenshot-preset", "page")
        expect(quality).to_be_disabled()
    assert found == [], "\n".join(found)
    assert console == []


def test_an_error_that_replaces_its_target_is_not_announced_as_done(
    ui: tuple[str, str],
) -> None:
    """The batch preview's form swaps its answer over the preview itself (outerHTML): a form
    error then is the swapped root, and #ui-status must not say "Done." beside it."""
    url, origin = ui
    csv_file = f"url\n{origin}/docs/a.html\n".encode()
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.click("#tab-batch-file")
        panel = page.locator("#panel-batch-file")
        panel.locator("input[type=file]").set_input_files(
            {"name": "urls.csv", "mimeType": "text/csv", "buffer": csv_file}
        )
        _submit(page, "batch-file")
        page.wait_for_selector("#result .batch-preview #preview-options", state="attached")
        page.evaluate(_RECORD_STATUS)
        page.click("#result .batch-preview details.advanced > summary")
        page.fill("#preview-options", "{")
        page.locator("#preview-form button[type=submit]").click()
        expect(page.locator("#result > [role=alert]")).to_have_count(1)
        page.wait_for_timeout(200)  # the swap settles
        texts: list[str] = page.evaluate("window.uiStatusTexts")
        status = page.locator("#ui-status").text_content()

    assert translate("en", "status.sending") in texts
    assert translate("en", "status.done") not in texts
    assert status == ""
    assert console == []


def test_error_in_a_closed_section_opens_it(ui: tuple[str, str]) -> None:
    url, origin = ui
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.evaluate("document.getElementById('extract-options').value = '{'")
        page.fill("#extract-url", f"{origin}/docs/a.html")
        _submit(page, "extract")
        expect(page.locator("#panel-extract details.advanced")).to_have_attribute("open", "")
        assert page.evaluate("document.activeElement.id") == "extract-options"
        field = page.locator("#extract-options")
        expect(field).to_have_attribute("aria-invalid", "true")
        error_id = page.locator("#result [data-error-for=extract-options]").get_attribute("id")
        assert error_id == "extract-options-error"
        assert error_id in (field.get_attribute("aria-describedby") or "").split()
    assert console == []


def test_invalid_value_in_a_closed_section_opens_it(ui: tuple[str, str]) -> None:
    url, origin = ui
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.fill("#extract-url", f"{origin}/docs/a.html")
        page.evaluate("document.getElementById('extract-wait-seconds').value = '99'")
        page.evaluate("document.querySelector('#panel-extract details.advanced').open = false")
        _submit(page, "extract")
        expect(page.locator("#panel-extract details.advanced")).to_have_attribute("open", "")
    assert console == []


def _active(page: Page) -> list[Any]:
    """The focused element: its tag, id and whether it shows its focus ring."""
    active: list[Any] = page.evaluate(
        "() => { const e = document.activeElement;"
        " return [e.tagName, e.id, e.matches(':focus-visible')]; }"
    )
    return active


def test_login_moves_focus_into_the_app(ui: tuple[str, str]) -> None:
    """After a login the selected tab has the focus, so a keyboard user starts in the tab list;
    after a refused key the key field keeps it (ruling R-P12-9 a)."""
    url, _ = ui
    with browsing(url) as (page, console):
        page.fill("#login-api-key", "wrong-key-0123456789")
        page.keyboard.press("Enter")
        expect(page.locator("#login-form .error")).to_be_visible()
        assert _active(page)[:2] == ["INPUT", "login-api-key"]

        page.fill("#login-api-key", ADMIN_KEY)
        page.keyboard.press("Enter")
        page.wait_for_selector("#app-shell")
        expect(page.locator("#tab-extract")).to_be_focused()
        assert _active(page) == ["BUTTON", "tab-extract", True]

        page.reload()  # the stored key logs in again
        page.wait_for_selector("#app-shell")
        expect(page.locator("#tab-extract")).to_be_focused()
    assert console == []


def _open_tree(page: Page, origin: str) -> str:
    """Log in, read the local site's structure and show its tree; the site job's id."""
    _log_in(page)
    page.wait_for_selector("#app-shell")
    page.click("#tab-site-structure")
    page.fill("#site-url", f"{origin}/")
    page.fill("#site-depth", "1")
    _submit(page, "site-structure")
    site = page.locator("#result .tree-view")
    expect(site.locator(".tree-head-line .state")).to_have_attribute("data-value", "completed")
    expect(page.locator("#result .tree-view input[name=url]")).to_have_count(TREE_URLS)
    fetches = page.locator("#result .tree-fetches").get_attribute("id") or ""
    return fetches.removeprefix("tree-").removesuffix("-fetches")


def test_tree_actions_are_reachable_from_the_start_of_the_tree(ui: tuple[str, str]) -> None:
    """From the tree's first control (its host's fold button), "Extract selected" is a few key
    presses away, however many URLs the tree lists: Shift+Tab reaches the link before the tree,
    which leads to the actions after it (ruling R-P12-9 b)."""
    url, origin = ui
    with browsing(url) as (page, console):
        job_id = _open_tree(page, origin)
        page.locator("#result ul.tree button.fold").first.focus()
        page.keyboard.press("Shift+Tab")
        expect(page.locator("#result .tree-view a.skip-to-actions")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator(f"[id='tree-{job_id}-actions']")).to_be_focused()
        submit = page.locator("#result .tree-view button[type=submit]")
        presses = 0
        while not submit.evaluate("button => button === document.activeElement"):
            assert presses < 8, _active(page)
            page.keyboard.press("Tab")
            presses += 1
        assert _active(page)[2] is True  # the ring shows
    assert console == []


def test_refresh_that_removes_the_focused_button_keeps_focus_in_the_view(
    ui: tuple[str, str],
) -> None:
    """A refresh whose view no longer has the focused button (here: the job was deleted, so the
    view shows its error) moves focus to the progress view itself, never to a tab or the page
    (ruling R-P12-9 c)."""
    url, origin = ui
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.click("#tab-batch")
        page.fill("#batch-urls", f"{origin}{SLOW_PATH}")
        _submit(page, "batch")
        job = page.locator("#result section.job")
        job_id = job.get_attribute("data-job")
        button = f"job-{job_id}-cancel"
        page.focus(f"[id='{button}']")
        page.keyboard.press("Shift+Tab")  # a keyboard user's focus, with its ring
        page.keyboard.press("Tab")
        assert _active(page) == ["BUTTON", button, True]
        deleted = httpx.delete(
            url.replace("/ui", f"/v1/jobs/{job_id}"),
            headers={"Authorization": f"Bearer {ADMIN_KEY}"},
        )
        assert deleted.status_code == 200, deleted.text
        expect(job.locator(".job-error")).to_be_visible()
        expect(page.locator(f"[id='{button}']")).to_have_count(0)
        view = page.locator("#result section.jobs-view")
        expect(view).to_be_focused()
        assert page.evaluate("document.activeElement.closest('[role=tablist]')") is None
    assert console == []


def test_language_switch_keeps_the_login(ui: tuple[str, str]) -> None:
    url, _ = ui
    with browsing(url) as (page, console):
        _log_in(page)
        page.wait_for_selector("#app-shell")
        page.click(".language-switch a[hreflang=de]")
        page.wait_for_url("**/ui?lang=de")
        page.wait_for_selector("#app-shell")  # logged in again with the stored key
        assert page.evaluate("document.documentElement.lang") == "de"
        assert page.inner_text("#tab-extract") == translate("de", "tab.extract")
        assert page.inner_text("#panel-extract h2") == translate("de", "tab.extract")
    assert console == []
