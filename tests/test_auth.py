import hashlib
import json
from collections.abc import Iterator
from typing import Annotated, Any

import pytest
import structlog
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry
from structlog.testing import capture_logs

from text_extraction.auth import Principal, require_role
from text_extraction.errors import install_error_handlers
from text_extraction.logging import configure_logging
from text_extraction.settings import Settings
from text_extraction.tracing import TraceMiddleware

USER_KEY = "user-key-0123456789-raw-secret"
ADMIN_KEY = "admin-key-9876543210-raw-secret"
OTHER_KEY = "not-configured-key-raw-secret"


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def make_settings(auth_mode: str = "api_key") -> Settings:
    return Settings(
        auth_mode=auth_mode,  # type: ignore[arg-type]
        api_keys=[
            {"name": "alice", "role": "user", "sha256": sha256_hex(USER_KEY)},  # type: ignore[list-item]
            {
                "name": "ops",
                "role": "admin",
                "sha256": sha256_hex(ADMIN_KEY),
                "rate_limit_per_minute": 600,
            },  # type: ignore[list-item]
        ],
    )


UserPrincipal = Annotated[Principal, Depends(require_role("user"))]
AdminPrincipal = Annotated[Principal, Depends(require_role("admin"))]


def build_app(settings: Settings) -> FastAPI:
    app = FastAPI()
    app.state.settings = settings
    install_error_handlers(app)
    app.add_middleware(TraceMiddleware)

    @app.get("/user")
    async def user_route(principal: UserPrincipal) -> dict[str, Any]:
        structlog.get_logger("test").info("inside_route")
        return {
            "name": principal.name,
            "role": principal.role,
            "rate_limit_per_minute": principal.rate_limit_per_minute,
            "bound": structlog.contextvars.get_contextvars().get("principal"),
        }

    @app.get("/admin")
    async def admin_route(principal: AdminPrincipal) -> dict[str, Any]:
        return {"name": principal.name, "role": principal.role}

    return app


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(build_app(make_settings())) as test_client:
        yield test_client


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def assert_failed_envelope(response: Any, status: int, code: str) -> None:
    assert response.status_code == status
    body = response.json()
    assert body["status"] == "failed"
    assert body["error"]["code"] == code
    assert body["error"]["retryable"] is False


def test_missing_header_401(client: TestClient) -> None:
    response = client.get("/user")

    assert_failed_envelope(response, 401, "unauthorized")
    assert response.headers["www-authenticate"] == "Bearer"


def test_wrong_scheme_401(client: TestClient) -> None:
    response = client.get("/user", headers={"Authorization": f"Basic {USER_KEY}"})

    assert_failed_envelope(response, 401, "unauthorized")
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("value", ["Bearer", "Bearer ", "Bearer   ", f"Token {USER_KEY}", ""])
def test_malformed_header_401(client: TestClient, value: str) -> None:
    response = client.get("/user", headers={"Authorization": value})

    assert_failed_envelope(response, 401, "unauthorized")


def test_unknown_key_401(client: TestClient) -> None:
    response = client.get("/user", headers=bearer(OTHER_KEY))

    assert_failed_envelope(response, 401, "unauthorized")
    assert response.headers["www-authenticate"] == "Bearer"


def test_non_ascii_key_401(client: TestClient) -> None:
    response = client.get("/user", headers={b"authorization": b"Bearer caf\xe9"})

    assert_failed_envelope(response, 401, "unauthorized")


def test_user_key_ok(client: TestClient) -> None:
    response = client.get("/user", headers=bearer(USER_KEY))

    assert response.status_code == 200
    assert response.json() == {
        "name": "alice",
        "role": "user",
        "rate_limit_per_minute": None,
        "bound": "alice",
    }


def test_scheme_is_case_insensitive(client: TestClient) -> None:
    response = client.get("/user", headers={"Authorization": f"bearer {USER_KEY}"})

    assert response.status_code == 200


def test_user_key_on_admin_route_403(client: TestClient) -> None:
    response = client.get("/admin", headers=bearer(USER_KEY))

    assert_failed_envelope(response, 403, "forbidden")
    assert "www-authenticate" not in response.headers


def test_admin_key_on_admin_route_ok(client: TestClient) -> None:
    response = client.get("/admin", headers=bearer(ADMIN_KEY))

    assert response.status_code == 200
    assert response.json() == {"name": "ops", "role": "admin"}


def test_admin_key_on_user_route_ok(client: TestClient) -> None:
    response = client.get("/user", headers=bearer(ADMIN_KEY))

    assert response.status_code == 200
    assert response.json()["role"] == "admin"
    assert response.json()["rate_limit_per_minute"] == 600


def test_admin_route_without_key_is_401_not_403(client: TestClient) -> None:
    assert_failed_envelope(client.get("/admin"), 401, "unauthorized")


def test_auth_none_allows_all() -> None:
    with TestClient(build_app(make_settings("none"))) as client:
        user = client.get("/user")
        admin = client.get("/admin")
        with_key = client.get("/admin", headers=bearer(OTHER_KEY))

    assert user.status_code == 200
    assert user.json() == {
        "name": "anonymous",
        "role": "admin",
        "rate_limit_per_minute": None,
        "bound": "anonymous",
    }
    assert admin.status_code == 200
    assert with_key.status_code == 200


def test_authenticate_reads_settings_from_app_state() -> None:
    # No cached get_settings(): a second app with other settings behaves differently.
    with (
        TestClient(build_app(make_settings())) as strict,
        TestClient(build_app(make_settings("none"))) as open_,
    ):
        assert strict.get("/user").status_code == 401
        assert open_.get("/user").status_code == 200


def test_principal_is_frozen() -> None:
    principal = Principal(name="a", role="user", rate_limit_per_minute=None)

    with pytest.raises(AttributeError):
        principal.name = "b"  # type: ignore[misc]


def test_error_envelopes_carry_trace_id(client: TestClient) -> None:
    response = client.get("/user", headers={"x-client-trace-id": "trace-401"})

    assert response.json()["trace_id"] == "trace-401"


def access_line(logs: list[Any]) -> Any:
    (line,) = [entry for entry in logs if entry["event"] == "request"]
    return line


def test_principal_name_on_access_line(client: TestClient) -> None:
    # capture_logs bypasses merge_contextvars, so only the explicit field can satisfy this:
    # the middleware reads the name from the ASGI scope state.
    with capture_logs() as logs:
        client.get("/user", headers=bearer(USER_KEY))
        client.get("/admin", headers=bearer(ADMIN_KEY))

    first, second = [entry for entry in logs if entry["event"] == "request"]
    assert first["principal"] == "alice"
    assert second["principal"] == "ops"


def test_failed_request_has_no_principal_on_access_line(client: TestClient) -> None:
    with capture_logs() as logs:
        client.get("/user", headers=bearer(OTHER_KEY))

    assert "principal" not in access_line(logs)


def test_forbidden_request_still_names_the_principal(client: TestClient) -> None:
    with capture_logs() as logs:
        client.get("/admin", headers=bearer(USER_KEY))

    line = access_line(logs)
    assert line["status"] == 403
    assert line["principal"] == "alice"


def test_principal_bound_to_log_context_and_released(client: TestClient) -> None:
    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        client.get("/user", headers=bearer(USER_KEY))

    (inside,) = [entry for entry in logs if entry["event"] == "inside_route"]
    assert inside["principal"] == "alice"
    assert "principal" not in structlog.contextvars.get_contextvars()


def test_principal_on_access_line_with_real_json_logging(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging("INFO", "json")
    try:
        client.get("/user", headers=bearer(USER_KEY))
    finally:
        structlog.reset_defaults()

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    inside = next(line for line in lines if line["event"] == "inside_route")
    access = next(line for line in lines if line["event"] == "request")
    assert inside["principal"] == "alice"
    assert access["principal"] == "alice"
    assert access["status"] == 200


def test_key_not_in_logs(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG", "json")
    try:
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as captured:
            ok = client.get("/user", headers=bearer(USER_KEY))
            bad = client.get("/user", headers=bearer(OTHER_KEY))
            denied = client.get("/admin", headers=bearer(USER_KEY))
        client.get("/user", headers=bearer(USER_KEY))
        client.get("/user", headers=bearer(OTHER_KEY))
    finally:
        structlog.reset_defaults()

    assert (ok.status_code, bad.status_code, denied.status_code) == (200, 401, 403)
    output = capsys.readouterr().out
    assert output.strip(), "expected log output to check"
    for secret in (USER_KEY, OTHER_KEY, ADMIN_KEY):
        assert secret not in output
        assert secret not in repr(captured)
        assert secret not in bad.text
        assert secret not in denied.text
        assert secret not in repr(bad.headers)
    # The digest is not a key, but it is just as pointless in a log line.
    assert sha256_hex(USER_KEY) not in output


# --- managed keys (package 27, task 2) ---------------------------------------------------------

MANAGED_KEY = "managed-key-0123456789-raw-secret"


def managed_entry(sha256: str, role: str = "user") -> str:
    return json.dumps(
        {
            "role": role,
            "sha256": sha256,
            "rate_limit_per_minute": 7,
            "created_at": "2026-12-18T10:00:00+00:00",
            "created_by": "ops",
        }
    )


async def seed(valkey: Any, key: str, mapping: dict[str, str]) -> None:
    await valkey.hset(key, mapping=mapping)


async def seeded_store(settings: Settings, entries: dict[str, str]) -> Any:
    from fakeredis import FakeAsyncRedis

    from text_extraction.managed_keys import KEYS_HASH, ManagedKeyStore

    valkey = FakeAsyncRedis(decode_responses=True)
    if entries:
        await valkey.hset(KEYS_HASH, mapping=entries)  # type: ignore[arg-type]
    store = ManagedKeyStore(valkey, settings)
    await store.refresh()
    return valkey, store


def test_managed_key_authenticates_with_its_role() -> None:
    import asyncio

    settings = make_settings()
    _, store = asyncio.run(
        seeded_store(settings, {"bob": managed_entry(sha256_hex(MANAGED_KEY), "admin")})
    )
    app = build_app(settings)
    app.state.managed_keys = store

    with TestClient(app) as client:
        response = client.get("/admin", headers=bearer(MANAGED_KEY))

    assert response.status_code == 200
    assert response.json() == {"name": "bob", "role": "admin"}


def test_managed_key_carries_its_rate_limit() -> None:
    import asyncio

    from text_extraction.auth import principal_for

    settings = make_settings()
    _, store = asyncio.run(seeded_store(settings, {"bob": managed_entry(sha256_hex(MANAGED_KEY))}))

    principal = principal_for(settings, f"Bearer {MANAGED_KEY}", store.current())

    assert principal == Principal("bob", "user", 7)
    with pytest.raises(Exception, match="valid API key"):
        principal_for(settings, f"Bearer {MANAGED_KEY}")


def test_configured_key_wins_on_same_hash() -> None:
    import asyncio

    from text_extraction.auth import principal_for

    settings = make_settings()
    # A managed key with another name but the hash of the configured admin key.
    _, store = asyncio.run(seeded_store(settings, {"bob": managed_entry(sha256_hex(ADMIN_KEY))}))

    principal = principal_for(settings, f"Bearer {ADMIN_KEY}", store.current())

    assert principal.name == "ops"
    assert principal.role == "admin"


def test_revoked_managed_key_is_refused_after_refresh() -> None:
    import asyncio

    settings = make_settings()
    _valkey, store = asyncio.run(
        seeded_store(settings, {"bob": managed_entry(sha256_hex(MANAGED_KEY))})
    )
    app = build_app(settings)
    app.state.managed_keys = store

    with TestClient(app) as client:
        assert client.get("/user", headers=bearer(MANAGED_KEY)).status_code == 200
        assert asyncio.run(store.revoke("bob")) is True
        response = client.get("/user", headers=bearer(MANAGED_KEY))

    assert_failed_envelope(response, 401, "unauthorized")


def test_managed_use_schedules_a_touch_and_configured_use_does_not() -> None:
    import asyncio

    settings = make_settings()
    touched: list[str] = []

    class Spy:
        def __init__(self, store: Any) -> None:
            self._store = store

        def current(self) -> Any:
            return self._store.current()

        async def touch(self, name: str) -> None:
            touched.append(name)

    _, store = asyncio.run(seeded_store(settings, {"bob": managed_entry(sha256_hex(MANAGED_KEY))}))
    app = build_app(settings)
    app.state.managed_keys = Spy(store)

    with TestClient(app) as client:
        assert client.get("/user", headers=bearer(USER_KEY)).status_code == 200
        assert client.get("/user", headers=bearer(MANAGED_KEY)).status_code == 200

    assert touched == ["bob"]


def test_disabled_store_ignores_valkey_keys() -> None:
    import asyncio

    from text_extraction.app import create_public_app

    settings = Settings(
        auth_mode="api_key",
        api_keys_managed_enabled=False,
        api_keys=[{"name": "alice", "role": "user", "sha256": sha256_hex(USER_KEY)}],  # type: ignore[list-item]
    )
    valkey, _ = asyncio.run(seeded_store(settings, {"bob": managed_entry(sha256_hex(MANAGED_KEY))}))
    app = create_public_app(settings, valkey, CollectorRegistry())

    assert app.state.managed_keys is None
    with TestClient(app) as client:
        response = client.get("/v1/jobs/none", headers=bearer(MANAGED_KEY))

    assert response.status_code == 401


def test_app_starts_the_store_and_reads_keys_at_startup() -> None:
    import asyncio

    from fakeredis import FakeAsyncRedis

    from text_extraction.app import create_public_app
    from text_extraction.managed_keys import KEYS_HASH, ManagedKeyStore

    settings = make_settings()
    valkey = FakeAsyncRedis(decode_responses=True)
    asyncio.run(seed(valkey, KEYS_HASH, {"bob": managed_entry(sha256_hex(MANAGED_KEY))}))
    app = create_public_app(settings, valkey, CollectorRegistry())

    assert isinstance(app.state.managed_keys, ManagedKeyStore)
    with TestClient(app):
        assert [key.name for key in app.state.managed_keys.current()] == ["bob"]


# --- the first admin authentication closes the first-admin setup (package 27, I2) --------------


class SetupSpy:
    """A store that records `close_setup` calls (and touches nothing)."""

    def __init__(self, store: Any = None, closed_here: bool = False) -> None:
        self._store = store
        self.closed: list[str] = []
        self.setup_closed_here = closed_here

    def current(self) -> Any:
        return self._store.current() if self._store is not None else ()

    async def touch(self, name: str) -> None:
        pass

    async def close_setup(self) -> None:
        self.closed.append("closed")


def test_admin_use_closes_the_setup_and_user_use_does_not() -> None:
    import asyncio

    settings = make_settings()
    _, store = asyncio.run(
        seeded_store(settings, {"bob": managed_entry(sha256_hex(MANAGED_KEY), "admin")})
    )
    spy = SetupSpy(store)
    app = build_app(settings)
    app.state.managed_keys = spy

    with TestClient(app) as client:
        assert client.get("/user", headers=bearer(USER_KEY)).status_code == 200
        assert spy.closed == []
        assert client.get("/user", headers=bearer(ADMIN_KEY)).status_code == 200  # configured
        assert client.get("/admin", headers=bearer(MANAGED_KEY)).status_code == 200  # managed

    assert spy.closed == ["closed", "closed"]


def test_no_close_once_this_pod_closed_the_setup() -> None:
    spy = SetupSpy(closed_here=True)
    app = build_app(make_settings())
    app.state.managed_keys = spy

    with TestClient(app) as client:
        assert client.get("/admin", headers=bearer(ADMIN_KEY)).status_code == 200

    assert spy.closed == []


def test_auth_none_never_closes_the_setup() -> None:
    spy = SetupSpy()
    app = build_app(make_settings("none"))
    app.state.managed_keys = spy

    with TestClient(app) as client:
        assert client.get("/admin").status_code == 200

    assert spy.closed == []
