"""The playground's "Access" tab (package 27): shown last, only to an admin key while managed
keys are on (``API_KEYS_MANAGED_ENABLED`` and ``AUTH_MODE=api_key``). Its form creates a key
through ``POST /v1/admin/keys`` (in-process), the answer shows the raw key once with a copy
button and the hand-over sentence, and the list below the form (``/ui/run/keys/list``) is
rendered again after a create and after a revoke. Keys of ``API_KEYS`` have no revoke button."""

import contextlib
import hashlib
import re
from collections.abc import Iterator
from typing import Any

import lxml.html
import pytest
from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry
from structlog.testing import capture_logs

from tests.ui.conftest import HX, make_settings
from tests.ui.test_a11y_markup import _described, _ids, _labelled
from text_extraction.app import create_public_app
from text_extraction.ui.i18n import LANGUAGE_HEADER, LANGUAGES, Language, translate
from text_extraction.ui.routes import ACCESS_TAB

ADMIN_KEY = "keys-admin-key-0123456789-secret"
USER_KEY = "keys-user-key-0123456789-secret"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
USER = {"Authorization": f"Bearer {USER_KEY}"}
CONTROLS = (
    ".//input[not(@type='hidden') and not(@type='submit') and not(@type='button')]"
    " | .//select | .//textarea"
)
RAW_KEY = re.compile(r"\b[0-9a-f]{64}\b")


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


KEYS = [
    {"name": "root", "role": "admin", "sha256": sha(ADMIN_KEY)},
    {"name": "alice", "role": "user", "sha256": sha(USER_KEY), "rate_limit_per_minute": 30},
]


@contextlib.contextmanager
def running(redis: FakeAsyncRedis | None = None, **overrides: Any) -> Iterator[TestClient]:
    """The public app with the UI on, an admin and a user key of ``API_KEYS`` and managed keys
    on (the default), on ``redis``."""
    settings = make_settings(**{"api_keys": KEYS, **overrides})
    app = create_public_app(settings, redis or FakeAsyncRedis(), CollectorRegistry())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def fragment(html: str) -> Any:
    return lxml.html.fragment_fromstring(html, create_parent="div")


def texts(root: Any, xpath: str) -> list[str]:
    return [" ".join(node.text_content().split()) for node in root.xpath(xpath)]


def headers(key: dict[str, str] = ADMIN, language: Language = "en", **extra: str) -> dict[str, str]:
    return {**HX, **key, LANGUAGE_HEADER: language, **extra}


def login(client: TestClient, key: dict[str, str] = ADMIN, language: Language = "en") -> Any:
    response = client.post("/ui/run/login", headers=headers(key, language))
    assert response.status_code == 200
    return fragment(response.text)


def tab_names(root: Any) -> list[str]:
    return [tab.get("data-tab") for tab in root.xpath("//*[@role='tablist']/*[@role='tab']")]


def create(
    client: TestClient, key: dict[str, str] = ADMIN, language: Language = "en", **fields: str
) -> Any:
    sent = headers(key, language, **{"HX-Trigger": "apikeys-form"})
    return client.post("/ui/run/keys", data={"role": "user", **fields}, headers=sent)


def revoke(client: TestClient, name: str, language: Language = "en") -> Any:
    return client.post("/ui/run/keys/revoke", data={"name": name}, headers=headers(ADMIN, language))


def listing(client: TestClient, key: dict[str, str] = ADMIN, language: Language = "en") -> Any:
    return client.post("/ui/run/keys/list", headers=headers(key, language))


def oob_list(root: Any) -> Any:
    (found,) = root.xpath("//*[@id='apikeys-list'][@hx-swap-oob]")
    return found


def entries(root: Any) -> list[tuple[str, str]]:
    """The (name, source) of each entry of a list."""
    return [
        (item.get("data-name"), item.get("data-source"))
        for item in root.xpath(".//li[contains(@class, 'key-entry')]")
    ]


def raw_key(root: Any) -> str:
    (field,) = root.xpath("//input[@id='apikeys-created-key']")
    value: str = field.get("value")
    assert RAW_KEY.fullmatch(value)
    return value


# --- the tab ---------------------------------------------------------------------------------


def test_tab_is_last_and_only_for_an_admin() -> None:
    with running() as client:
        admin = login(client)
        user = login(client, USER)

    assert tab_names(admin)[-2:] == ["info", "access"]
    assert "access" not in tab_names(user)
    assert not user.xpath("//form[@id='apikeys-form']")
    (tab,) = admin.xpath("//*[@role='tab'][@data-tab='access']")
    assert " ".join(tab.text_content().split()) == "Access"
    assert ACCESS_TAB.label_key == "tab.access"


@pytest.mark.parametrize(
    "overrides", [{"api_keys_managed_enabled": False}, {"auth_mode": "none"}], ids=str
)
def test_tab_and_routes_are_absent_without_managed_keys(overrides: dict[str, Any]) -> None:
    with running(**overrides) as client:
        app = login(client)
        created = create(client, name="bob")
        listed = listing(client)

    assert "access" not in tab_names(app)
    assert not app.xpath("//form[@id='apikeys-form']")
    assert (created.status_code, listed.status_code) == (404, 404)


@pytest.mark.parametrize(("language", "label"), [("en", "Access"), ("de", "Zugänge")])
def test_tab_label_in_both_languages(language: Language, label: str) -> None:
    with running() as client:
        app = login(client, language=language)

    (tab,) = app.xpath("//*[@role='tab'][@data-tab='access']")
    assert " ".join(tab.text_content().split()) == label


def test_panel_holds_the_form_and_the_list_that_loads_with_it() -> None:
    with running() as client:
        app = login(client)

    (panel,) = app.xpath("//section[@id='panel-access']")
    (form,) = panel.xpath(".//form[@id='apikeys-form']")
    assert (form.get("hx-post"), form.get("hx-target")) == ("/ui/run/keys", "#result")
    (name,) = form.xpath(".//input[@name='name']")
    assert name.get("required") is not None
    assert name.get("maxlength") == "64"
    assert re.fullmatch(name.get("pattern"), "bob.smith_1-x")
    assert not re.fullmatch(name.get("pattern"), "-bob")
    assert [o.get("value") for o in form.xpath(".//select[@name='role']/option")] == [
        "user",
        "admin",
    ]
    assert form.xpath(".//select[@name='role']/option[@selected]")[0].get("value") == "user"
    (limit,) = form.xpath(".//input[@name='rate_limit_per_minute']")
    assert (limit.get("type"), limit.get("min"), limit.get("required")) == ("number", "1", None)
    (holder,) = panel.xpath(".//*[@id='apikeys-list']")
    assert holder.get("hx-post") == "/ui/run/keys/list"
    assert holder.get("hx-trigger") == "load"
    assert holder.get("data-refresh") is not None  # loading it is not announced
    (refresh,) = panel.xpath(".//button[@hx-post='/ui/run/keys/list']")
    assert refresh.get("hx-target") == "#apikeys-list"


@pytest.mark.parametrize("language", LANGUAGES)
def test_panel_controls_have_labels_and_hints(language: Language) -> None:
    with running() as client:
        app = login(client, language=language)

    (panel,) = app.xpath("//section[@id='panel-access']")
    controls = panel.xpath(CONTROLS)
    assert controls
    assert [c.get("name") for c in controls if not _labelled(c, app)] == []
    assert [c.get("name") for c in controls if not _described(c, app)] == []
    (intro,) = panel.xpath(".//p[@class='intro']")
    assert translate(language, "help.access.intro") in " ".join(intro.text_content().split())


# --- create ----------------------------------------------------------------------------------


def test_create_shows_the_key_once_and_the_list_without_it() -> None:
    with running() as client, capture_logs() as logs:
        response = create(client, name="bob", rate_limit_per_minute="12")
        root = fragment(response.text)
        key = raw_key(root)
        listed = listing(client)
        info = client.get("/v1/info", headers={"Authorization": f"Bearer {key}"})

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    (box,) = root.xpath("//article[contains(@class, 'key-created')]")
    assert box.get("data-announce") == "Key “bob” created. Shown only once."
    assert texts(box, ".//*[contains(@class, 'key-once')]") == ["Shown only once."]
    (handover,) = texts(box, ".//*[@id='apikeys-handover']")
    assert handover == f"Open http://testserver/ui and log in with this key: {key}"
    # ui.js replaces the server's fallback URL by the browser's own origin.
    (paragraph,) = box.xpath(".//*[@id='apikeys-handover']")
    assert paragraph.get("data-url") == "http://testserver/ui"
    copies = box.xpath(".//button[@data-action='copy']")
    assert [b.get("data-copy-from") for b in copies] == ["apikeys-created-key", "apikeys-handover"]
    assert all(b.get("hidden") is not None for b in copies)  # ui.js shows them with a clipboard
    (field,) = box.xpath(".//input[@id='apikeys-created-key']")
    assert field.get("readonly") is not None
    assert root.xpath(f"//label[@for='{field.get('id')}']")

    the_list = oob_list(root)
    assert the_list.get("hx-swap-oob") == "innerHTML"
    assert entries(the_list) == [("root", "config"), ("alice", "config"), ("bob", "managed")]
    assert key not in lxml.html.tostring(the_list, encoding="unicode")
    assert key not in listed.text
    assert not RAW_KEY.search(listed.text)
    assert info.status_code == 200
    assert info.json()["data"]["role"] == "user"
    assert key not in repr(logs)


def test_create_in_german() -> None:
    with running() as client:
        root = fragment(create(client, language="de", name="bob").text)

    key = raw_key(root)
    (box,) = root.xpath("//article[contains(@class, 'key-created')]")
    assert texts(box, ".//*[contains(@class, 'key-once')]") == ["Wird nur einmal angezeigt."]
    assert texts(box, ".//*[@id='apikeys-handover']") == [
        f"Öffnen Sie http://testserver/ui und melden Sie sich mit diesem Schlüssel an: {key}"
    ]


def test_create_an_admin_key() -> None:
    with running() as client:
        root = fragment(create(client, name="ops", role="admin").text)
        info = client.get("/v1/info", headers={"Authorization": f"Bearer {raw_key(root)}"})

    assert info.json()["data"]["role"] == "admin"


def test_list_shows_the_facts_and_revoke_only_for_managed_keys() -> None:
    with running() as client:
        create(client, name="bob", rate_limit_per_minute="12")
        root = fragment(listing(client).text)

    assert entries(root) == [("root", "config"), ("alice", "config"), ("bob", "managed")]
    (alice,) = root.xpath("//li[@data-name='alice']")
    (bob,) = root.xpath("//li[@data-name='bob']")
    assert not alice.xpath(".//form")
    assert not alice.xpath(".//button")
    assert root.xpath("//li[@data-name='root']//button") == []
    assert "30" in " ".join(texts(alice, ".//dl"))
    facts = " ".join(texts(bob, ".//dl"))
    assert "root" in facts  # created by
    assert "12" in facts
    assert "never" in facts  # not used yet
    (form,) = bob.xpath(".//form")
    assert (form.get("hx-post"), form.get("hx-target")) == ("/ui/run/keys/revoke", "#result")
    assert form.get("hx-confirm") == translate("en", "apikeys.revoke_confirm", name="bob")
    (hidden,) = form.xpath(".//input[@type='hidden'][@name='name']")
    assert hidden.get("value") == "bob"
    (button,) = form.xpath(".//button[@type='submit']")
    assert button.get("aria-label") == "Revoke key “bob”"
    assert button.get("data-refocus") == "apikeys-list"
    ids = _ids(root)
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("a b", "invalid_request"),
        ("admin", "invalid_request"),
        ("alice", "invalid_request"),
        ("bob", "conflict"),
    ],
)
def test_create_errors_render_the_form_error(name: str, code: str) -> None:
    with running() as client:
        create(client, name="bob")
        response = create(client, name=name)

    assert response.status_code == 200
    root = fragment(response.text)
    (error,) = root.xpath("//*[@role='alert']")
    assert error.get("data-error-for") == "apikeys-name"
    assert error.get("id") == "apikeys-name-error"
    assert translate("en", f"error.{code}") in " ".join(error.text_content().split())
    assert error.xpath(".//*[@class='api-detail']")
    assert not root.xpath("//*[@id='apikeys-list']")
    assert not RAW_KEY.search(response.text)


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_recently_revoked_name_has_its_own_error(language: Language) -> None:
    """Jobs are owned by the key's name: the name of a key revoked less than JOB_TTL_SECONDS ago
    is refused, with a text that says why."""
    with running() as client:
        create(client, name="bob")
        revoke(client, "bob")
        response = create(client, language=language, name="bob")

    root = fragment(response.text)
    (error,) = root.xpath("//*[@role='alert']")
    assert error.get("data-error-for") == "apikeys-name"
    assert texts(error, "./p")[0] == translate(language, "apikeys.name_revoked")
    assert not RAW_KEY.search(response.text)


def test_bad_rate_limit_names_its_field() -> None:
    with running() as client:
        root = fragment(create(client, name="bob", rate_limit_per_minute="0").text)

    (error,) = root.xpath("//*[@role='alert']")
    assert error.get("data-error-for") == "apikeys-limit"


def test_conflict_text_in_both_languages() -> None:
    with running() as client:
        create(client, name="bob")
        root = fragment(create(client, language="de", name="bob").text)

    (error,) = root.xpath("//*[@role='alert']")
    assert translate("de", "error.conflict") in " ".join(error.text_content().split())
    assert translate("de", "error.conflict") != translate("en", "error.conflict")


def test_a_user_key_is_refused() -> None:
    with running() as client:
        created = fragment(create(client, USER, name="bob").text)
        listed = fragment(listing(client, USER).text)

    assert texts(created, "//*[@class='error-code']") == ["forbidden"]
    assert not RAW_KEY.search(lxml.html.tostring(created, encoding="unicode"))
    assert listed.xpath("//*[@role='alert']")
    assert entries(listed) == []


# --- revoke ----------------------------------------------------------------------------------


def test_revoking_the_key_of_the_own_session_shows_the_login_box() -> None:
    with running() as client:
        key = raw_key(fragment(create(client, name="boss", role="admin").text))
        own = {"Authorization": f"Bearer {key}"}
        confirm = (
            fragment(listing(client, own).text)
            .xpath("//li[@data-name='boss']//form")[0]
            .get("hx-confirm")
        )
        response = client.post(
            "/ui/run/keys/revoke", data={"name": "boss"}, headers=headers(own, "en")
        )
        after = client.post("/ui/run/keys/list", headers=headers(own, "en"))
        run_call = client.post("/ui/run/keys/list", headers=headers(own, "en"))

    assert confirm == (
        "This is the admin key you are logged in with. You will be logged out; without another "
        "admin key only the key from the init log remains."
    )
    assert response.status_code == 200
    assert response.headers["hx-trigger"] == "ui-login-failed"
    assert response.headers["hx-retarget"] == "#app"
    assert response.headers["hx-reswap"] == "innerHTML"
    root = fragment(response.text)
    assert root.xpath("//form[@id='login-form']")
    assert texts(root, "//*[@role='alert']/p") == [translate("en", "apikeys.own_revoked")]
    assert "revoked" in " ".join(texts(root, "//*[@role='alert']")).lower()
    assert "api key is required" in after.text.lower() or "unauthorized" in after.text.lower()
    assert run_call.text == after.text


@pytest.mark.parametrize(
    ("role", "message"),
    [("admin", "apikeys.revoke_confirm_own_admin"), ("user", "apikeys.revoke_confirm_own")],
)
@pytest.mark.parametrize("language", LANGUAGES)
def test_own_key_confirm_warns_more_for_an_admin_key(
    role: str, message: str, language: Language
) -> None:
    """The list's confirm for the caller's own key: an admin key warns that only the init key
    may remain; any other keeps the plain text (rendered directly: only an admin sees the list)."""
    from text_extraction.ui.templating import language_context, templates

    key = {"name": "boss", "role": role, "source": "managed", "rate_limit_per_minute": None}
    html = templates.get_template("keys_list.html").render(
        **language_context(language), keys=[key], own_name="boss", rate_limit_default=60
    )
    (form,) = fragment(html).xpath("//li[@data-name='boss']//form")
    assert form.get("hx-confirm") == translate(language, message)


def test_revoking_another_key_does_not_log_out() -> None:
    with running() as client:
        create(client, name="bob")
        response = revoke(client, "bob")
    assert "hx-trigger" not in response.headers
    assert "hx-retarget" not in response.headers


def test_revoke_removes_the_row_and_the_key() -> None:
    with running() as client:
        key = raw_key(fragment(create(client, name="bob").text))
        response = revoke(client, "bob")
        info = client.get("/v1/info", headers={"Authorization": f"Bearer {key}"})

    assert response.status_code == 200
    root = fragment(response.text)
    (notice,) = root.xpath("//article[contains(@class, 'key-revoked')]")
    assert notice.get("data-announce") == "Key “bob” revoked."
    assert entries(oob_list(root)) == [("root", "config"), ("alice", "config")]
    assert info.status_code == 401


@pytest.mark.parametrize("name", ["../x", "a/b", "", ".", "x" * 65, "a b"])
def test_revoke_checks_the_name_before_it_forwards(name: str) -> None:
    with running() as client:
        response = revoke(client, name)

    root = fragment(response.text)
    (error,) = root.xpath("//*[@role='alert']")
    assert texts(error, "./p") == [translate("en", "apikeys.name_invalid")]
    assert not root.xpath("//*[@id='apikeys-list']")


@pytest.mark.parametrize(("name", "code"), [("alice", "conflict"), ("nobody", "not_found")])
def test_revoke_errors_show_the_api_error(name: str, code: str) -> None:
    with running() as client:
        root = fragment(revoke(client, name).text)

    assert texts(root, "//*[@class='error-code']") == [code]
    assert root.xpath("//*[@class='api-detail']")


def test_shadowed_entry_has_the_hint_and_its_revoke_button() -> None:
    redis = FakeAsyncRedis()
    with running(redis) as client:
        create(client, name="bob")
    shadowing = [*KEYS, {"name": "bob", "role": "user", "sha256": sha("bob-config-0123456789")}]
    with running(redis, api_keys=shadowing) as client:
        en = fragment(listing(client).text)
        de = fragment(listing(client, language="de").text)

    assert entries(en)[-2:] == [("bob", "config"), ("bob", "managed")]
    (managed,) = en.xpath("//li[@data-name='bob'][@data-source='managed']")
    (configured,) = en.xpath("//li[@data-name='bob'][@data-source='config']")
    assert texts(managed, ".//*[contains(@class, 'key-shadowed')]") == [
        "Not in use: API_KEYS has a key with this name."
    ]
    assert managed.xpath(".//form[@hx-post='/ui/run/keys/revoke']")
    assert not configured.xpath(".//form")
    assert texts(de, "//li[@data-source='managed']//*[contains(@class, 'key-shadowed')]") == [
        "Nicht in Gebrauch: API_KEYS enthält einen Schlüssel mit diesem Namen."
    ]
    ids = _ids(en)
    assert len(ids) == len(set(ids))


def test_the_list_without_htmx_is_refused() -> None:
    with running() as client:
        response = client.post("/ui/run/keys/list", headers=ADMIN)

    assert response.status_code == 403


# --- texts -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "en", "de"),
    [
        ("tab.access", "Access", "Zugänge"),
        ("apikeys.once", "Shown only once.", "Wird nur einmal angezeigt."),
        (
            "apikeys.handover",
            "Open {url} and log in with this key: {key}",
            "Öffnen Sie {url} und melden Sie sich mit diesem Schlüssel an: {key}",
        ),
        (
            "apikeys.revoke_confirm_own_admin",
            "This is the admin key you are logged in with. You will be logged out; without "
            "another admin key only the key from the init log remains.",
            "Mit diesem Admin-Schlüssel sind Sie angemeldet. Sie werden abgemeldet; ohne einen "
            "weiteren Admin-Schlüssel bleibt nur der Schlüssel aus dem Init-Log.",
        ),
        (
            "apikeys.shadowed",
            "Not in use: API_KEYS has a key with this name.",
            "Nicht in Gebrauch: API_KEYS enthält einen Schlüssel mit diesem Namen.",
        ),
    ],
)
def test_ruled_texts(key: str, en: str, de: str) -> None:
    from text_extraction.ui.i18n import CATALOGUES

    assert (CATALOGUES["en"][key], CATALOGUES["de"][key]) == (en, de)
