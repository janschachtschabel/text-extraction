"""Managed API keys in Valkey (``managed_keys.py``): create, list, revoke, the snapshot that
auth reads, and the last-use stamp."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakeredis import FakeAsyncRedis
from structlog.testing import capture_logs

from tests.test_worker import scenario
from text_extraction.managed_keys import (
    KeyExistsError,
    KeyLimitError,
    KeyNameError,
    KeyNameRevokedError,
    ManagedKeyStore,
)
from text_extraction.settings import Settings

CONFIGURED = {
    "name": "anna",
    "role": "user",
    "sha256": hashlib.sha256(b"configured-key").hexdigest(),
}


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"auth_mode": "api_key", "api_keys": [CONFIGURED]}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def client() -> FakeAsyncRedis:
    return FakeAsyncRedis(decode_responses=True)


@pytest.fixture
def store(client: FakeAsyncRedis) -> ManagedKeyStore:
    return ManagedKeyStore(client, make_settings())


def test_settings_defaults() -> None:
    settings = Settings(auth_mode="none")
    assert settings.api_keys_managed_enabled is True
    assert settings.api_keys_refresh_seconds == 5
    assert settings.api_keys_managed_max == 1000


@pytest.mark.parametrize(
    "overrides",
    [
        {"api_keys_refresh_seconds": 0.5},
        {"api_keys_refresh_seconds": 61},
        {"api_keys_managed_max": 0},
        {"api_keys_managed_max": 100001},
    ],
)
def test_settings_bounds(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        Settings(auth_mode="none", **overrides)


@scenario
async def test_create_returns_key_once_and_stores_only_hash(
    store: ManagedKeyStore, client: FakeAsyncRedis
) -> None:
    key, raw = await store.create("bob", "user", None, "jan")
    assert len(raw) == 64
    assert hashlib.sha256(raw.encode()).hexdigest() == key.sha256
    assert key.name == "bob"
    assert key.created_by == "jan"
    assert key.last_used_at is None
    assert raw not in str(await client.hgetall("apikeys"))
    assert [k.name for k in await store.list()] == ["bob"]
    assert [k.name for k in store.current()] == ["bob"]


@scenario
async def test_create_refuses_reserved_and_configured_names(store: ManagedKeyStore) -> None:
    for bad in ["admin", "anna", "bad name", "", "x" * 65, "-lead", "Anna é"]:
        with pytest.raises(KeyNameError):
            await store.create(bad, "user", None, "jan")
    await store.create("Anna", "user", None, "jan")  # case-sensitive
    await store.create("x" * 64, "user", None, "jan")


@scenario
async def test_create_same_name_twice_raises_exists(store: ManagedKeyStore) -> None:
    await store.create("bob", "user", None, "jan")
    with pytest.raises(KeyExistsError):
        await store.create("bob", "admin", None, "jan")


@scenario
async def test_create_same_name_concurrently_one_wins(client: FakeAsyncRedis) -> None:
    stores = [ManagedKeyStore(client, make_settings()) for _ in range(2)]
    results = await asyncio.gather(
        *(s.create("bob", "user", None, "jan") for s in stores), return_exceptions=True
    )
    assert sum(isinstance(r, tuple) for r in results) == 1
    assert sum(isinstance(r, KeyExistsError) for r in results) == 1


@scenario
async def test_create_over_max_raises_limit(client: FakeAsyncRedis) -> None:
    store = ManagedKeyStore(client, make_settings(api_keys_managed_max=1))
    await store.create("one", "user", None, "jan")
    with pytest.raises(KeyLimitError):
        await store.create("two", "user", None, "jan")


@scenario
async def test_rate_limit_is_kept(store: ManagedKeyStore) -> None:
    await store.create("bob", "user", 7, "jan")
    assert store.current()[0].rate_limit_per_minute == 7
    assert (await store.list())[0].rate_limit_per_minute == 7


@scenario
async def test_revoke_removes_key_and_last_used(
    store: ManagedKeyStore, client: FakeAsyncRedis
) -> None:
    await store.create("bob", "user", None, "jan")
    await store.touch("bob")
    assert await client.hget("apikeys:used", "bob") is not None
    assert await store.revoke("bob") is True
    assert await client.hlen("apikeys") == 0
    assert await client.hlen("apikeys:used") == 0
    assert store.current() == ()
    assert await store.revoke("nobody") is False


@scenario
async def test_list_has_last_used_at(client: FakeAsyncRedis) -> None:
    clock = Clock()
    store = ManagedKeyStore(client, make_settings(), clock)
    await store.create("bob", "user", None, "jan")
    await store.touch("bob")
    assert (await store.list())[0].last_used_at == clock.now.isoformat()


@scenario
async def test_snapshot_follows_refresh(client: FakeAsyncRedis) -> None:
    mine = ManagedKeyStore(client, make_settings())
    other = ManagedKeyStore(client, make_settings())
    _, raw = await other.create("bob", "admin", None, "jan")
    assert mine.current() == ()
    await mine.refresh()
    [entry] = mine.current()
    assert entry.name == "bob"
    assert entry.role == "admin"
    assert entry.sha256 == hashlib.sha256(raw.encode()).hexdigest()
    await other.revoke("bob")
    assert [k.name for k in mine.current()] == ["bob"]
    await mine.refresh()
    assert mine.current() == ()


@scenario
async def test_snapshot_drops_shadowed_names(client: FakeAsyncRedis) -> None:
    await ManagedKeyStore(client, make_settings(auth_mode="none", api_keys=[])).create(
        "anna", "user", None, "jan"
    )
    store = ManagedKeyStore(client, make_settings())
    with capture_logs() as logs:
        await store.refresh()
        await store.refresh()
    assert store.current() == ()
    shadowed = [e for e in logs if e["event"] == "managed_key_shadowed"]
    assert [e["name"] for e in shadowed] == ["anna"]


@scenario
async def test_stale_refresh_cannot_overwrite_a_newer_snapshot(client: FakeAsyncRedis) -> None:
    store = ManagedKeyStore(client, make_settings())
    await store.create("bob", "user", None, "jan")
    original = store._read
    gate = asyncio.Event()
    calls = 0

    async def slow_first_read() -> Any:
        nonlocal calls
        calls += 1
        result = await original()
        if calls == 1:
            await gate.wait()
        return result

    store._read = slow_first_read  # type: ignore[method-assign]
    stale = asyncio.create_task(store.refresh())
    await asyncio.sleep(0.05)
    revoked = asyncio.create_task(store.revoke("bob"))
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(stale, revoked)
    assert store.current() == ()


@scenario
async def test_create_clears_a_stale_last_used_field(
    store: ManagedKeyStore, client: FakeAsyncRedis
) -> None:
    await client.hset("apikeys:used", "bob", "2020-01-01T00:00:00+00:00")
    await store.create("bob", "user", None, "jan")
    assert await client.hget("apikeys:used", "bob") is None
    assert (await store.list())[0].last_used_at is None


@scenario
async def test_refresh_keeps_snapshot_when_valkey_fails(store: ManagedKeyStore) -> None:
    await store.create("bob", "user", None, "jan")

    class Broken:
        async def hgetall(self, name: str) -> dict[str, str]:
            raise ConnectionError("down")

    store._client = Broken()  # type: ignore[assignment]
    await store.refresh()
    assert [k.name for k in store.current()] == ["bob"]


@scenario
async def test_refresh_skips_a_malformed_entry(client: FakeAsyncRedis) -> None:
    await client.hset("apikeys", "broken", "not json")
    store = ManagedKeyStore(client, make_settings())
    await store.create("bob", "user", None, "jan")
    await store.refresh()
    assert [k.name for k in store.current()] == ["bob"]


@scenario
async def test_touch_writes_at_most_once_per_minute(
    client: FakeAsyncRedis,
) -> None:
    clock = Clock()
    store = ManagedKeyStore(client, make_settings(), clock)
    await store.touch("bob")
    first = await client.hget("apikeys:used", "bob")
    clock.now += timedelta(seconds=30)
    await store.touch("bob")
    assert await client.hget("apikeys:used", "bob") == first
    clock.now += timedelta(seconds=31)
    await store.touch("bob")
    assert await client.hget("apikeys:used", "bob") == clock.now.isoformat()


@scenario
async def test_touch_swallows_errors(store: ManagedKeyStore) -> None:
    class Broken:
        async def hset(self, *args: object, **kwargs: object) -> int:
            raise ConnectionError("down")

    store._client = Broken()  # type: ignore[assignment]
    await store.touch("bob")


@scenario
async def test_run_refreshes_until_stop_and_survives_errors(client: FakeAsyncRedis) -> None:
    store = ManagedKeyStore(client, make_settings())
    calls = 0

    async def refresh() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")

    store.refresh = refresh  # type: ignore[method-assign]
    store._refresh_seconds = 0.01
    stop = asyncio.Event()
    task = asyncio.create_task(store.run(stop))
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(task, 1)
    assert calls >= 2


# --- a revoked name stays blocked while its jobs live (jobs are owned by the key's name) -------


@scenario
async def test_revoked_name_is_blocked_for_the_job_ttl(client: FakeAsyncRedis) -> None:
    store = ManagedKeyStore(client, make_settings(job_ttl_seconds=3600))
    await store.create("bob", "user", None, "jan")
    assert await store.revoke("bob") is True
    assert 3590 <= await client.ttl("apikeys:revoked:bob") <= 3600
    with pytest.raises(KeyNameRevokedError):
        await store.create("bob", "admin", None, "jan")
    assert issubclass(KeyNameRevokedError, KeyNameError)
    await store.create("carl", "user", None, "jan")  # other names are free
    await client.delete("apikeys:revoked:bob")  # the TTL ran out
    key, _ = await store.create("bob", "user", None, "jan")
    assert key.name == "bob"


@scenario
async def test_revoking_an_unknown_name_blocks_nothing(store: ManagedKeyStore) -> None:
    assert await store.revoke("nobody") is False
    key, _ = await store.create("nobody", "user", None, "jan")
    assert key.name == "nobody"
