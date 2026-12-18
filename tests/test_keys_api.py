"""``/v1/admin/keys`` (package 27): list, create and revoke API keys through the REST API."""

import hashlib
from collections.abc import Iterator
from typing import Any

import pytest
from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry
from redis.exceptions import ConnectionError as RedisConnectionError
from structlog.testing import capture_logs

from text_extraction.app import create_public_app
from text_extraction.settings import Settings

ADMIN_KEY = "admin-key-0123456789-raw-secret"
USER_KEY = "user-key-0123456789-raw-secret"
PATH = "/v1/admin/keys"


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "auth_mode": "api_key",
        "api_keys": [
            {
                "name": "root",
                "role": "admin",
                "sha256": sha(ADMIN_KEY),
                "rate_limit_per_minute": 99,
            },
            {"name": "anna", "role": "user", "sha256": sha(USER_KEY)},
        ],
    }
    values.update(overrides)
    return Settings(**values)


def admin() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN_KEY}"}


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = create_public_app(
        make_settings(), FakeAsyncRedis(decode_responses=True), CollectorRegistry()
    )
    with TestClient(app) as test_client:
        yield test_client


def create(client: TestClient, **body: Any) -> Any:
    return client.post(PATH, json=body, headers=admin())


def assert_failed(response: Any, status: int, code: str) -> None:
    assert response.status_code == status
    body = response.json()
    assert body["status"] == "failed"
    assert body["error"]["code"] == code


def test_create_returns_the_raw_key_once(client: TestClient) -> None:
    response = create(client, name="bob", role="admin", rate_limit_per_minute=5)

    assert response.status_code == 201
    data = response.json()["data"]
    assert response.json()["status"] == "success"
    assert data["name"] == "bob"
    assert data["role"] == "admin"
    assert data["source"] == "managed"
    assert data["rate_limit_per_minute"] == 5
    assert data["created_by"] == "root"
    assert data["last_used_at"] is None
    assert data["created_at"]
    assert hashlib.sha256(data["key"].encode()).hexdigest()
    listed = client.get(PATH, headers=admin()).json()["data"]["keys"]
    assert all("key" not in item and "sha256" not in item for item in listed)


def test_created_key_authenticates(client: TestClient) -> None:
    raw = create(client, name="bob").json()["data"]["key"]

    response = client.get("/v1/info", headers={"Authorization": f"Bearer {raw}"})

    assert response.status_code == 200
    assert response.json()["data"]["principal"] == "bob"
    assert response.json()["data"]["role"] == "user"


def test_role_defaults_to_user(client: TestClient) -> None:
    assert create(client, name="bob").json()["data"]["role"] == "user"


def test_list_has_config_keys_first_then_managed_by_name(client: TestClient) -> None:
    create(client, name="zed")
    create(client, name="amy")

    keys = client.get(PATH, headers=admin()).json()["data"]["keys"]

    assert [(k["name"], k["source"]) for k in keys] == [
        ("root", "config"),
        ("anna", "config"),
        ("amy", "managed"),
        ("zed", "managed"),
    ]
    assert keys[0] == {
        "name": "root",
        "role": "admin",
        "source": "config",
        "rate_limit_per_minute": 99,
        "created_at": None,
        "created_by": None,
        "last_used_at": None,
    }
    assert keys[2]["created_by"] == "root"


def test_revoke_removes_the_key(client: TestClient) -> None:
    raw = create(client, name="bob").json()["data"]["key"]

    response = client.delete(f"{PATH}/bob", headers=admin())

    assert response.status_code == 200
    assert response.json()["data"] == {"name": "bob", "revoked": True}
    assert client.get("/v1/info", headers={"Authorization": f"Bearer {raw}"}).status_code == 401
    assert [k["name"] for k in client.get(PATH, headers=admin()).json()["data"]["keys"]] == [
        "root",
        "anna",
    ]


def test_revoke_unknown_is_404(client: TestClient) -> None:
    assert_failed(client.delete(f"{PATH}/nobody", headers=admin()), 404, "not_found")


def test_revoke_config_key_is_409(client: TestClient) -> None:
    response = client.delete(f"{PATH}/anna", headers=admin())

    assert_failed(response, 409, "conflict")
    assert "API_KEYS" in response.json()["error"]["message"]


@pytest.mark.parametrize("name", ["", "-x", "a b", "x" * 65, "admin", "anna"])
def test_bad_or_reserved_name_is_422(client: TestClient, name: str) -> None:
    assert_failed(create(client, name=name), 422, "invalid_request")


@pytest.mark.parametrize(
    "body",
    [{}, {"name": "x", "role": "root"}, {"name": "x", "rate_limit_per_minute": 0}],
)
def test_invalid_body_is_422(client: TestClient, body: dict[str, Any]) -> None:
    assert_failed(client.post(PATH, json=body, headers=admin()), 422, "invalid_request")


def test_existing_name_is_409(client: TestClient) -> None:
    create(client, name="bob")

    assert_failed(create(client, name="bob"), 409, "conflict")


def test_key_limit_is_409() -> None:
    app = create_public_app(
        make_settings(api_keys_managed_max=1),
        FakeAsyncRedis(decode_responses=True),
        CollectorRegistry(),
    )
    with TestClient(app) as client:
        create(client, name="one")
        assert_failed(create(client, name="two"), 409, "conflict")


def test_user_key_is_403(client: TestClient) -> None:
    user = {"Authorization": f"Bearer {USER_KEY}"}

    assert_failed(client.get(PATH, headers=user), 403, "forbidden")
    assert_failed(client.post(PATH, json={"name": "x"}, headers=user), 403, "forbidden")
    assert_failed(client.delete(f"{PATH}/x", headers=user), 403, "forbidden")


def test_no_key_is_401(client: TestClient) -> None:
    assert_failed(client.get(PATH), 401, "unauthorized")


def test_valkey_down_is_503_retryable(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    store = client.app.state.managed_keys  # type: ignore[attr-defined]

    async def down(*_args: Any, **_kwargs: Any) -> Any:
        raise RedisConnectionError("valkey:6379 is gone")

    for method in ("list", "create", "revoke"):
        monkeypatch.setattr(store, method, down)

    responses = [
        client.get(PATH, headers=admin()),
        client.post(PATH, json={"name": "x"}, headers=admin()),
        client.delete(f"{PATH}/x", headers=admin()),
    ]

    for response in responses:
        assert_failed(response, 503, "internal_error")
        assert response.json()["error"]["retryable"] is True


def test_post_answer_has_no_store_headers(client: TestClient) -> None:
    responses = [
        create(client, name="bob"),
        create(client, name="bob"),  # 409
        create(client, name=""),  # 422 from the store
        client.get(PATH, headers=admin()),
        client.delete(f"{PATH}/bob", headers=admin()),
        client.delete(f"{PATH}/bob", headers=admin()),  # 404
    ]

    for response in responses:
        assert response.headers["cache-control"] == "no-store", response.status_code


def test_created_key_not_logged(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    with capture_logs() as logs:
        response = create(client, name="bob")
        client.get(PATH, headers=admin())
    raw = response.json()["data"]["key"]

    assert raw not in repr(logs)
    captured = capsys.readouterr()
    assert raw not in captured.out + captured.err


def test_routes_are_in_openapi(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()

    assert set(spec["paths"][PATH]) == {"get", "post"}
    assert "delete" in spec["paths"][f"{PATH}/{{name}}"]
    assert spec["paths"][PATH]["post"]["operationId"] == "create_key"
    assert spec["paths"][PATH]["post"]["tags"] == ["keys"]
    assert "201" in spec["paths"][PATH]["post"]["responses"]
    assert {"401", "403", "409", "422", "503"} <= set(spec["paths"][PATH]["post"]["responses"])


def test_no_routes_when_managed_keys_are_off() -> None:
    app = create_public_app(
        make_settings(api_keys_managed_enabled=False), FakeAsyncRedis(), CollectorRegistry()
    )
    with TestClient(app) as client:
        assert client.get(PATH, headers=admin()).status_code == 404
        assert PATH not in client.get("/openapi.json").json()["paths"]
