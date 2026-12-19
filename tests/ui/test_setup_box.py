"""The first-admin setup box (package 27): ``GET /ui`` shows it in place of the login box while
the setup is open; ``POST /ui/run/setup`` creates the first admin key and shows it once, with a
copy button and "Log in now". While the setup's window has passed the login box carries the
hint how to reopen it; once done (or switched off) the login box is as before. Errors show in
the setup box: 403 wrong code, 404 closed, 429 too many wrong codes, 422 bad name."""

import contextlib
import hashlib
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import lxml.html
import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry
from structlog.testing import capture_logs

from tests.ui.conftest import HX, make_settings
from tests.ui.test_a11y_markup import _described, _ids, _labelled
from text_extraction.app import create_public_app
from text_extraction.managed_keys import SETUP_DONE, SETUP_STARTED
from text_extraction.ui.i18n import LANGUAGE_HEADER, LANGUAGES, Language, translate

ROOT_KEY = "setup-root-key-0123456789-secret"
CODE = "setup-code-0123456789"
RAW_KEY = re.compile(r"[0-9a-f]{64}")
KEYS = [{"name": "root", "role": "admin", "sha256": hashlib.sha256(ROOT_KEY.encode()).hexdigest()}]
CONTROLS = ".//input[not(@type='hidden')] | .//select | .//textarea"


@contextlib.contextmanager
def running(**overrides: Any) -> Iterator[tuple[TestClient, FakeRedis]]:
    """The public app with the UI and the setup on (started: its window is open), and a
    synchronous client of the same Valkey."""
    server = FakeServer()
    settings = make_settings(**{"api_keys": KEYS, "setup_enabled": True, **overrides})
    app = create_public_app(settings, FakeAsyncRedis(server=server), CollectorRegistry())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, FakeRedis(server=server, decode_responses=True)


def page(client: TestClient, language: Language = "en") -> Any:
    response = client.get(f"/ui?lang={language}")
    assert response.status_code == 200
    return lxml.html.document_fromstring(response.text)


def fragment(html: str) -> Any:
    return lxml.html.fragment_fromstring(html, create_parent="div")


def text(node: Any) -> str:
    return " ".join(node.text_content().split())


def setup(client: TestClient, language: Language = "en", **fields: str) -> Any:
    response = client.post("/ui/run/setup", data=fields, headers={**HX, LANGUAGE_HEADER: language})
    assert response.status_code == 200
    return fragment(response.text)


def error_of(root: Any) -> tuple[str, str, str, str | None]:
    """The setup box's error: its HTTP status, code, text and field."""
    (error,) = root.xpath("//*[@id='setup-error'][@role='alert']")
    return (
        error.get("data-status"),
        error.get("data-code"),
        text(error),
        error.get("data-error-for"),
    )


def make_expired(valkey: FakeRedis) -> None:
    valkey.set(SETUP_STARTED, (datetime.now(UTC) - timedelta(hours=2)).isoformat())


# --- the page ----------------------------------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_open_setup_shows_the_setup_box(language: Language) -> None:
    with running() as (client, _):
        root = page(client, language)

    (box,) = root.xpath("//main[@id='app']/section[@id='setup']")
    (form,) = box.xpath(".//form[@id='setup-form']")
    assert (form.get("hx-post"), form.get("hx-target")) == ("/ui/run/setup", "#app")
    (title,) = box.xpath(".//h2")
    assert text(title) == translate(language, "setup.title")
    intros = [text(p) for p in box.xpath(".//p")]
    assert translate(language, "setup.intro") in intros
    assert translate(language, "setup.window", minutes=60) in intros
    (name,) = form.xpath(".//input[@name='name']")
    assert name.get("value") in (None, "")  # no default name
    assert name.get("required") is not None
    assert re.fullmatch(name.get("pattern"), "jan.s_1-x")
    assert form.xpath(".//input[@name='code']") == []  # no SETUP_CODE: no code field
    assert form.xpath(".//*[@name='role']") == []  # always admin
    controls = form.xpath(CONTROLS)
    assert [c.get("id") for c in controls if not _labelled(c, root)] == []
    assert [c.get("id") for c in controls if not _described(c, root)] == []
    ids = _ids(root)
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("language", LANGUAGES)
def test_open_setup_offers_the_login_below(language: Language) -> None:
    """An admin who has a key (the init key, or one created earlier) logs in from the setup
    page: the login form is folded below the setup form."""
    with running() as (client, _):
        root = page(client, language)

    (box,) = root.xpath("//main[@id='app']/section[@id='setup']")
    (fold,) = box.xpath(".//details[@id='setup-login']")
    assert fold.get("open") is None  # folded: the setup comes first
    (summary,) = fold.xpath("./summary")
    assert text(summary) == translate(language, "setup.have_key")
    (form,) = fold.xpath(".//form[@id='login-form']")
    assert form.xpath(".//h2") == []  # the summary is its heading
    assert form.xpath(".//input[@id='login-api-key'][@type='password']")
    setup_form = box.xpath(".//form[@id='setup-form']")[0]
    assert list(box.iter()).index(setup_form) < list(box.iter()).index(fold)
    controls = form.xpath(CONTROLS)
    assert [c.get("id") for c in controls if not _labelled(c, root)] == []
    assert [c.get("id") for c in controls if not _described(c, root)] == []
    ids = _ids(root)
    assert len(ids) == len(set(ids))


def test_a_setup_error_keeps_the_login_below() -> None:
    with running() as (client, _):
        box = setup(client, name="a/b")
    assert error_of(box)[0] == "422"
    assert box.xpath("//details[@id='setup-login']//form[@id='login-form']")


def test_have_key_texts() -> None:
    assert translate("en", "setup.have_key") == "Already have a key? Log in"
    assert translate("de", "setup.have_key") == "Sie haben schon einen Schlüssel? Anmelden"


def test_code_field_only_with_a_setup_code() -> None:
    with running(setup_code=CODE) as (client, _):
        root = page(client)

    (code,) = root.xpath("//form[@id='setup-form']//input[@name='code']")
    assert code.get("type") == "password"
    assert code.get("required") is not None
    assert _labelled(code, root)
    assert _described(code, root)
    assert CODE not in lxml.html.tostring(root, encoding="unicode")


def test_window_zero_says_no_time() -> None:
    with running(setup_window_minutes=0) as (client, _):
        root = page(client)

    (box,) = root.xpath("//section[@id='setup']")
    assert translate("en", "setup.window", minutes=0) not in text(box)


@pytest.mark.parametrize("language", LANGUAGES)
def test_expired_setup_shows_the_login_box_with_the_hint(language: Language) -> None:
    with running() as (client, valkey):
        make_expired(valkey)
        root = page(client, language)

    assert root.xpath("//section[@id='setup']") == []
    (login,) = root.xpath("//main[@id='app']/section[contains(@class, 'login')]")
    (hint,) = login.xpath(".//*[@id='setup-expired']")
    assert text(hint) == translate(language, "setup.expired", minutes=60)
    assert login.xpath(".//form[@id='login-form']")


def test_expired_text_in_english() -> None:
    assert translate("en", "setup.expired", minutes=60) == (
        "Setup time is over. Deploy or restart the service again to reopen it for 60 minutes, "
        "or log in with the admin key from the init log."
    )


@pytest.mark.parametrize(
    "overrides", [{"setup_enabled": False}, {"api_keys_managed_enabled": False}]
)
def test_switched_off_shows_the_plain_login_box(overrides: dict[str, Any]) -> None:
    with running(**overrides) as (client, _):
        root = page(client)
        refused = client.post("/ui/run/setup", data={"name": "jan"}, headers=HX)

    assert root.xpath("//form[@id='login-form']")
    assert root.xpath("//section[@id='setup'] | //*[@id='setup-expired']") == []
    assert refused.status_code == 404  # no such route


def test_done_shows_the_plain_login_box() -> None:
    with running() as (client, valkey):
        valkey.set(SETUP_DONE, "2026-12-18T09:00:00+00:00")
        root = page(client)

    assert root.xpath("//form[@id='login-form']")
    assert root.xpath("//section[@id='setup'] | //*[@id='setup-expired']") == []


def test_valkey_down_shows_the_login_box() -> None:
    with running() as (client, _):

        async def broken() -> str:
            raise ConnectionError("valkey down")

        client.app.state.managed_keys.setup_state = broken  # type: ignore[attr-defined]
        with capture_logs() as logs:
            root = page(client)

    assert root.xpath("//form[@id='login-form']")
    assert root.xpath("//section[@id='setup']") == []
    assert "setup_state_failed" in [entry["event"] for entry in logs]


def test_auth_none_shows_the_application() -> None:
    with running(auth_mode="none") as (client, _):
        root = page(client)

    assert root.xpath("//section[@id='setup'] | //form[@id='login-form']") == []
    assert root.xpath("//*[@id='app-shell']")


# --- POST /ui/run/setup ------------------------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_setup_creates_the_admin_once_and_closes(language: Language) -> None:
    with running() as (client, _):
        box = setup(client, language, name="jan")
        (field,) = box.xpath("//input[@id='setup-key']")
        key = field.get("value")
        assert RAW_KEY.fullmatch(key)
        assert field.get("readonly") is not None
        (once,) = box.xpath("//*[@id='setup-key-once']")
        assert text(once) == translate(language, "apikeys.once")
        assert "setup-key-once" in field.get("aria-describedby").split()
        (copy,) = box.xpath("//button[@data-action='copy']")
        assert (copy.get("data-copy-from"), text(copy)) == (
            "setup-key",
            translate(language, "apikeys.copy_key"),
        )
        (now,) = box.xpath("//button[@data-action='setup-login']")
        assert (now.get("data-key-from"), text(now)) == (
            "setup-key",
            translate(language, "setup.login"),
        )
        (title,) = box.xpath("//h2")
        assert text(title) == translate(language, "setup.created", name="jan")

        # The page is the plain login box now, and the key logs in as an admin.
        after = page(client, language)
        assert after.xpath("//form[@id='login-form']")
        assert after.xpath("//section[@id='setup'] | //*[@id='setup-expired']") == []
        login = client.post(
            "/ui/run/login",
            headers={**HX, "Authorization": f"Bearer {key}", LANGUAGE_HEADER: language},
        )
        app = fragment(login.text)
        assert app.xpath("//*[@data-tab='access']")
        assert text(app.xpath("//*[@id='session']")[0]).count("jan") >= 1
        stored = client.get("/v1/admin/keys", headers={"Authorization": f"Bearer {key}"})
        (entry,) = [k for k in stored.json()["data"]["keys"] if k["name"] == "jan"]
        assert (entry["role"], entry["created_by"]) == ("admin", "setup")

        # A second setup is refused: 404 in the setup box.
        again = setup(client, language, name="eve")
        assert error_of(again)[:3] == ("404", "not_found", translate(language, "setup.closed"))
        assert again.xpath("//input[@id='setup-key']") == []


def test_expired_setup_answers_404() -> None:
    with running() as (client, valkey):
        make_expired(valkey)
        box = setup(client, name="jan")
    assert error_of(box)[:3] == ("404", "not_found", translate("en", "setup.closed"))


def test_wrong_codes_answer_403_then_429() -> None:
    with running(setup_code=CODE) as (client, _):
        for _ in range(10):
            box = setup(client, name="jan", code="wrong-code-0123456789")
            assert error_of(box) == (
                "403",
                "forbidden",
                translate("en", "setup.code_wrong"),
                "setup-code",
            )
            (name,) = box.xpath("//input[@id='setup-name']")
            assert name.get("value") == "jan"  # kept
            (code,) = box.xpath("//input[@id='setup-code']")
            assert code.get("value") in (None, "")  # never sent back
        limited = setup(client, name="jan", code=CODE)
        assert error_of(limited)[:3] == (
            "429",
            "rate_limited",
            translate("en", "setup.too_many"),
        )


def test_right_code_creates_the_admin() -> None:
    with running(setup_code=CODE) as (client, _):
        box = setup(client, name="jan", code=CODE)
    assert box.xpath("//input[@id='setup-key']")


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("", "apikeys.name_invalid"),
        ("a/b", "apikeys.name_invalid"),
        ("admin", "setup.name_taken"),
        ("root", "setup.name_taken"),
    ],
)
def test_a_bad_name_answers_422_and_keeps_the_setup_open(name: str, message: str) -> None:
    with running() as (client, _):
        box = setup(client, "de", name=name)
        assert error_of(box) == ("422", "invalid_request", translate("de", message), "setup-name")
        (box_title,) = box.xpath("//h2")
        assert text(box_title) == translate("de", "setup.title")
        assert page(client).xpath("//section[@id='setup']")  # still open


def test_a_recently_revoked_name_answers_422() -> None:
    with running() as (client, valkey):
        valkey.set("apikeys:revoked:jan", "1", ex=60)
        box = setup(client, "de", name="jan")
        assert error_of(box) == (
            "422",
            "invalid_request",
            translate("de", "apikeys.name_revoked"),
            "setup-name",
        )
        assert page(client).xpath("//section[@id='setup']")  # still open


def test_setup_route_needs_the_page() -> None:
    with running() as (client, _):
        refused = client.post("/ui/run/setup", data={"name": "jan"})
        root = page(client)
    assert refused.status_code == 403
    assert root.xpath("//section[@id='setup']")  # nothing was created


def test_setup_route_is_not_in_the_openapi_spec() -> None:
    with running() as (client, _):
        paths = client.get("/openapi.json").json()["paths"]
    assert not [path for path in paths if "setup" in path]


def test_neither_code_nor_key_is_logged() -> None:
    with running(setup_code=CODE) as (client, _), capture_logs() as logs:
        setup(client, name="jan", code="wrong-code-0123456789")
        box = setup(client, name="jan", code=CODE)
        key = box.xpath("//input[@id='setup-key']")[0].get("value")
    logged = repr(logs)
    assert CODE not in logged
    assert "wrong-code-0123456789" not in logged
    assert key not in logged
    assert hashlib.sha256(key.encode()).hexdigest() not in logged


# --- an admin's first authentication closes the setup (installs that use the init key) ---------

USER_KEY = "setup-user-key-0123456789-secret"
WITH_USER = [
    *KEYS,
    {"name": "anna", "role": "user", "sha256": hashlib.sha256(USER_KEY.encode()).hexdigest()},
]


def closed_soon(valkey: FakeRedis) -> bool:
    """Whether ``apikeys:setup-done`` is set within two seconds (the write is off the request
    path)."""
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if valkey.exists(SETUP_DONE):
            return True
        time.sleep(0.02)
    return False


def test_an_admin_call_closes_the_open_setup() -> None:
    with running() as (client, valkey):
        assert page(client).xpath("//section[@id='setup']")
        info = client.get("/v1/info", headers={"Authorization": f"Bearer {ROOT_KEY}"})
        assert info.status_code == 200
        assert closed_soon(valkey)
        root = page(client)

    assert root.xpath("//section[@id='setup'] | //*[@id='setup-expired']") == []
    assert root.xpath(
        "//main[@id='app']/section[contains(@class, 'login')]//form[@id='login-form']"
    )


def test_the_ui_login_of_an_admin_closes_the_setup() -> None:
    with running() as (client, valkey):
        login = client.post("/ui/run/login", headers={**HX, "Authorization": f"Bearer {ROOT_KEY}"})
        assert fragment(login.text).xpath("//*[@id='app-shell']")
        assert closed_soon(valkey)
        refused = setup(client, name="eve")

    assert error_of(refused)[:2] == ("404", "not_found")


def test_a_user_call_keeps_the_setup_open() -> None:
    with running(api_keys=WITH_USER) as (client, valkey):
        info = client.get("/v1/info", headers={"Authorization": f"Bearer {USER_KEY}"})
        assert info.status_code == 200
        assert not closed_soon(valkey)
        root = page(client)

    assert root.xpath("//section[@id='setup']")
