"""The one-time first-admin setup (package 27, ``managed_keys.py``): its state (open, closed,
expired), the window that each start of the API reopens, the optional ``SETUP_CODE`` with its
limit of failed attempts, and the one admin key it creates."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from fakeredis import FakeAsyncRedis
from structlog.testing import capture_logs

from tests.test_worker import scenario
from text_extraction.managed_keys import (
    KEYS_HASH,
    SETUP_DONE,
    SETUP_STARTED,
    USED_HASH,
    KeyExistsError,
    KeyNameError,
    ManagedKeyStore,
    SetupClosedError,
    SetupCodeError,
    SetupLimitError,
)
from text_extraction.settings import ConfigError, Settings, load_settings

CODE = "setup-code-0123456789"
CONFIGURED = {
    "name": "anna",
    "role": "user",
    "sha256": hashlib.sha256(b"configured-key").hexdigest(),
}


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "auth_mode": "api_key",
        "api_keys": [CONFIGURED],
        "setup_enabled": True,
    }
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
def clock() -> Clock:
    return Clock()


def store_of(client: FakeAsyncRedis, clock: Clock, **overrides: object) -> ManagedKeyStore:
    return ManagedKeyStore(client, make_settings(**overrides), clock)


# --- settings ----------------------------------------------------------------------------------


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SETUP_ENABLED", "SETUP_WINDOW_MINUTES", "SETUP_CODE"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(auth_mode="none")
    assert settings.setup_enabled is True
    assert settings.setup_window_minutes == 60
    assert settings.setup_code is None


@pytest.mark.parametrize("minutes", [-1, 10081])
def test_window_bounds(minutes: int) -> None:
    with pytest.raises(ValueError, match="validation error"):
        Settings(auth_mode="none", setup_window_minutes=minutes)


@pytest.mark.parametrize("minutes", [0, 1, 10080])
def test_window_accepts(minutes: int) -> None:
    assert Settings(auth_mode="none", setup_window_minutes=minutes).setup_window_minutes == minutes


def test_short_code_is_refused_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "none")
    monkeypatch.setenv("SETUP_CODE", "only-11-chr")
    with pytest.raises(ConfigError, match="setup_code") as raised:
        load_settings()
    assert "only-11-chr" not in str(raised.value)


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_code_means_unset(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("AUTH_MODE", "none")
    monkeypatch.setenv("SETUP_CODE", value)
    assert load_settings().setup_code is None


def test_code_is_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "none")
    monkeypatch.setenv("SETUP_CODE", f"  {CODE} ")
    settings = load_settings()
    assert settings.setup_code is not None
    assert settings.setup_code.get_secret_value() == CODE  # trimmed
    assert CODE not in repr(settings)


# --- state -------------------------------------------------------------------------------------


@scenario
async def test_open_after_start(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    assert await store.setup_state() == "open"
    clock.now += timedelta(minutes=59, seconds=59)
    assert await store.setup_state() == "open"


@scenario
async def test_expired_once_the_window_passed(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    clock.now += timedelta(minutes=60)
    assert await store.setup_state() == "expired"


@scenario
async def test_expired_without_a_start_stamp(client: FakeAsyncRedis, clock: Clock) -> None:
    """Valkey failed at start (no stamp): the window cannot be known, so it is not open."""
    assert await store_of(client, clock).setup_state() == "expired"


@scenario
async def test_window_zero_has_no_time_limit(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock, setup_window_minutes=0)
    assert await store.setup_state() == "open"  # not even a start stamp is needed
    await store.mark_started()
    clock.now += timedelta(days=400)
    assert await store.setup_state() == "open"


@scenario
async def test_closed_when_switched_off(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock, setup_enabled=False)
    await store.mark_started()
    assert await store.setup_state() == "closed"
    assert await client.exists(SETUP_STARTED) == 0  # nothing written


@scenario
async def test_closed_without_api_keys(client: FakeAsyncRedis, clock: Clock) -> None:
    store = ManagedKeyStore(client, Settings(auth_mode="none", setup_enabled=True), clock)
    await store.mark_started()
    assert await store.setup_state() == "closed"


@scenario
async def test_closed_once_done(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock, setup_window_minutes=0)
    await client.set(SETUP_DONE, "2026-12-18T09:00:00+00:00")
    assert await store.setup_state() == "closed"


@scenario
async def test_a_start_reopens_the_window(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    clock.now += timedelta(hours=5)
    assert await store.setup_state() == "expired"
    await store.mark_started()  # a redeploy or restart
    assert await store.setup_state() == "open"


@scenario
async def test_a_start_after_setup_does_nothing(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    await store.complete_setup("jan", None)
    stamp = await client.get(SETUP_STARTED)
    clock.now += timedelta(hours=5)
    await store.mark_started()
    assert await client.get(SETUP_STARTED) == stamp
    assert await store.setup_state() == "closed"


# --- complete_setup ----------------------------------------------------------------------------


@scenario
async def test_setup_without_code_creates_one_admin(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    key, raw = await store.complete_setup("jan", None)
    assert (key.name, key.role, key.created_by) == ("jan", "admin", "setup")
    assert hashlib.sha256(raw.encode()).hexdigest() == key.sha256
    assert [k.name for k in store.current()] == ["jan"]  # valid on this pod at once
    assert await store.setup_state() == "closed"
    with pytest.raises(SetupClosedError):
        await store.complete_setup("eve", None)
    assert [k.name for k in await store.list()] == ["jan"]


@scenario
async def test_a_code_given_without_one_configured_is_ignored(
    client: FakeAsyncRedis, clock: Clock
) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    key, _ = await store.complete_setup("jan", "anything")
    assert key.role == "admin"


@scenario
async def test_setup_with_the_right_code(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock, setup_code=CODE)
    await store.mark_started()
    key, _ = await store.complete_setup("jan", f" {CODE}\n")  # pasted with spaces
    assert key.role == "admin"
    assert await store.setup_state() == "closed"


@pytest.mark.parametrize("code", [None, "", "wrong-code-0123456789", "ümlaut-code-wrong"])
@scenario
async def test_a_wrong_code_is_refused(
    client: FakeAsyncRedis, clock: Clock, code: str | None
) -> None:
    store = store_of(client, clock, setup_code=CODE)
    await store.mark_started()
    with pytest.raises(SetupCodeError):
        await store.complete_setup("jan", code)
    assert await store.setup_state() == "open"
    assert await store.list() == []


@scenario
async def test_the_eleventh_failure_in_an_hour_is_limited(
    client: FakeAsyncRedis, clock: Clock
) -> None:
    store = store_of(client, clock, setup_code=CODE, setup_window_minutes=0)
    for _ in range(10):
        with pytest.raises(SetupCodeError):
            await store.complete_setup("jan", "wrong-code-0123456789")
    with pytest.raises(SetupLimitError):
        await store.complete_setup("jan", "wrong-code-0123456789")
    with pytest.raises(SetupLimitError):  # the right code too, until the hour is over
        await store.complete_setup("jan", CODE)
    clock.now += timedelta(hours=1)
    key, _ = await store.complete_setup("jan", CODE)
    assert key.role == "admin"


@scenario
async def test_parallel_failures_stay_within_the_limit(
    client: FakeAsyncRedis, clock: Clock
) -> None:
    store = store_of(client, clock, setup_code=CODE, setup_window_minutes=0)
    results = await asyncio.gather(
        *(store.complete_setup("jan", "wrong-code-0123456789") for _ in range(30)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, SetupCodeError) for r in results) == 10
    assert sum(isinstance(r, SetupLimitError) for r in results) == 20


@scenario
async def test_bad_names_are_no_failures(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock, setup_code=CODE)
    await store.mark_started()
    for name in ["", "admin", "anna", "a/b", "-x", "x" * 65] * 3:
        with pytest.raises(KeyNameError):
            await store.complete_setup(name, CODE)
    assert await store.setup_state() == "open"  # a bad name does not use the setup up
    key, _ = await store.complete_setup("jan", CODE)
    assert key.name == "jan"


@scenario
async def test_a_failed_create_keeps_setup_open(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    await store.create("jan", "user", None, "someone")
    with pytest.raises(KeyExistsError):
        await store.complete_setup("jan", None)
    assert await store.setup_state() == "open"
    key, _ = await store.complete_setup("jan-admin", None)
    assert key.role == "admin"


@scenario
async def test_parallel_setups_give_exactly_one_admin(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    results = await asyncio.gather(
        *(store.complete_setup(f"admin-{n}", None) for n in range(8)), return_exceptions=True
    )
    created = [r for r in results if isinstance(r, tuple)]
    assert len(created) == 1
    assert all(isinstance(r, SetupClosedError) for r in results if not isinstance(r, tuple))
    assert len(await store.list()) == 1


@scenario
async def test_expired_setup_is_closed_for_complete(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    clock.now += timedelta(hours=2)
    with pytest.raises(SetupClosedError):
        await store.complete_setup("jan", None)
    assert await store.list() == []


@scenario
async def test_switched_off_setup_is_closed_for_complete(
    client: FakeAsyncRedis, clock: Clock
) -> None:
    store = store_of(client, clock, setup_enabled=False)
    with pytest.raises(SetupClosedError):
        await store.complete_setup("jan", None)


@scenario
async def test_neither_code_nor_key_is_logged(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock, setup_code=CODE)
    with capture_logs() as logs:
        await store.mark_started()
        with pytest.raises(SetupCodeError):
            await store.complete_setup("jan", "wrong-code-0123456789")
        key, raw = await store.complete_setup("jan", CODE)
    text = repr(logs)
    assert CODE not in text
    assert "wrong-code-0123456789" not in text
    assert raw not in text
    assert key.sha256 not in text
    events = [entry["event"] for entry in logs]
    assert "setup_code_wrong" in events
    assert "setup_completed" in events


@scenario
async def test_failure_after_the_write_reopens_setup_and_frees_the_name(
    client: FakeAsyncRedis, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``create`` fails after it wrote the key: no orphan admin key stays, the name is free and
    the setup is open again, so a retry works."""
    store = store_of(client, clock)
    await store.mark_started()
    real_hdel = client.hdel
    failing = True

    async def hdel(name: str, *names: str) -> int:
        if failing and name == USED_HASH:
            raise ConnectionError("valkey went away")
        return int(await real_hdel(name, *names))

    monkeypatch.setattr(client, "hdel", hdel)
    with pytest.raises(ConnectionError):
        await store.complete_setup("jan", None)
    failing = False
    assert await store.setup_state() == "open"
    assert await client.hexists(KEYS_HASH, "jan") == 0
    key, _ = await store.complete_setup("jan", None)
    assert key.role == "admin"
    assert await store.setup_state() == "closed"


# --- close_setup: the first admin login closes it (an install whose admin uses the init key) ----


@scenario
async def test_close_setup_closes_an_open_setup_for_good(
    client: FakeAsyncRedis, clock: Clock
) -> None:
    store = store_of(client, clock)
    await store.mark_started()
    assert await store.setup_state() == "open"
    await store.close_setup()
    assert await store.setup_state() == "closed"
    clock.now += timedelta(hours=5)
    await store.mark_started()  # the next restart does not reopen it
    assert await store.setup_state() == "closed"


@scenario
async def test_close_setup_keeps_an_existing_stamp(client: FakeAsyncRedis, clock: Clock) -> None:
    store = store_of(client, clock)
    await client.set(SETUP_DONE, "2026-12-01T00:00:00+00:00")
    await store.close_setup()
    assert await client.get(SETUP_DONE) == "2026-12-01T00:00:00+00:00"  # SET NX


@scenario
async def test_close_setup_writes_at_most_once_per_pod(
    client: FakeAsyncRedis, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_of(client, clock)
    writes: list[str] = []
    real_set = client.set

    async def counted(name: str, *args: object, **kwargs: object) -> object:
        writes.append(name)
        return await real_set(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(client, "set", counted)
    await store.close_setup()
    await client.delete(SETUP_DONE)
    await store.close_setup()
    await store.close_setup()
    assert writes == [SETUP_DONE]
    assert await client.exists(SETUP_DONE) == 0  # the flag kept the later calls off Valkey


@scenario
async def test_close_setup_swallows_errors_and_tries_again(
    client: FakeAsyncRedis, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = store_of(client, clock)
    real_set = client.set

    async def broken(*args: object, **kwargs: object) -> object:
        raise ConnectionError("valkey at secret-host:6379 went away")

    monkeypatch.setattr(client, "set", broken)
    with capture_logs() as logs:
        await store.close_setup()
    assert [entry["event"] for entry in logs] == ["setup_close_failed"]
    assert "secret-host" not in repr(logs)
    monkeypatch.setattr(client, "set", real_set)
    await store.close_setup()  # a failed write does not count: the next admin call tries again
    assert await client.exists(SETUP_DONE) == 1
