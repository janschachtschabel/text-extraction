"""API keys that admins create and revoke at runtime, stored in Valkey.

Hash ``apikeys``: field = key name, value = JSON ``{role, sha256, rate_limit_per_minute,
created_at, created_by}``. Hash ``apikeys:used``: field = key name, value = ISO time of the last
use. ``apikeys:revoked:<name>`` marks a name revoked less than ``JOB_TTL_SECONDS`` ago: jobs are
owned by the key's name, so a new key of that name could read them, and ``create`` refuses it.
Only the SHA-256 of a key is stored; the raw key is returned once by ``create`` and never
logged. Each pod keeps a snapshot (``current``) that ``run`` refreshes every
``API_KEYS_REFRESH_SECONDS``; keys of ``API_KEYS`` / ``API_KEYS_FILE`` win on a name clash.

The one-time first-admin setup (``SETUP_ENABLED``): ``apikeys:setup-started`` holds the time of
the last start of an API process (``mark_started``), ``apikeys:setup-done`` the time the setup
created its admin key or an admin first authenticated (``close_setup``; both claim it with SET
NX, so it happens once), ``apikeys:setup-fail:<hour>``
the attempts with a wrong ``SETUP_CODE`` in that UTC hour. Neither the code nor the key is
logged.
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from pydantic import ValidationError
from redis.asyncio import Redis

from text_extraction.settings import ApiKey, Settings

_log = structlog.get_logger(__name__)

KEYS_HASH = "apikeys"
USED_HASH = "apikeys:used"
REVOKED_PREFIX = "apikeys:revoked:"
# The rule of a key name. It starts with a letter or digit and holds no "/", so a name is a safe
# URL path segment (never "." or "..").
KEY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TOUCH_INTERVAL_SECONDS = 60
SETUP_STARTED = "apikeys:setup-started"
SETUP_DONE = "apikeys:setup-done"
SETUP_FAIL_PREFIX = "apikeys:setup-fail:"
# Attempts with a wrong setup code per UTC hour, over every pod; one more answers 429.
SETUP_MAX_FAILURES = 10
_SETUP_FAIL_TTL_SECONDS = 7200

Role = Literal["user", "admin"]
# open: the setup page creates the first admin key; closed: switched off, no API keys or done;
# expired: not done, but the window after the last start has passed.
SetupState = Literal["open", "closed", "expired"]


def utc_now() -> datetime:
    return datetime.now(UTC)


class KeyNameError(ValueError):
    """The name is malformed or reserved (``admin`` or the name of a configured key)."""


class KeyNameRevokedError(KeyNameError):
    """A key of this name was revoked less than ``JOB_TTL_SECONDS`` ago: its jobs, owned by the
    name, may still exist, so the name is not given again until they expire."""


class KeyExistsError(Exception):
    """A managed key of this name exists."""


class KeyLimitError(Exception):
    """``API_KEYS_MANAGED_MAX`` keys exist already."""


class SetupClosedError(Exception):
    """The setup is not open (switched off, done, or its window passed): 404 ``not_found``."""


class SetupCodeError(Exception):
    """``SETUP_CODE`` is set and the given code does not match: 403 ``forbidden``."""


class SetupLimitError(Exception):
    """After ``SETUP_MAX_FAILURES`` wrong codes this hour every further attempt, even with the
    right code, is refused until the next full hour: 429 ``rate_limited``."""


@dataclass(frozen=True)
class ManagedKey:
    name: str
    role: Role
    sha256: str
    rate_limit_per_minute: int | None
    created_at: str
    created_by: str
    last_used_at: str | None


def _parse(name: str, text: str, used: str | None) -> ManagedKey | None:
    try:
        data = json.loads(text)
        ApiKey(
            name=name,
            role=data["role"],
            sha256=data["sha256"],
            rate_limit_per_minute=data.get("rate_limit_per_minute"),
        )
        return ManagedKey(
            name=name,
            role=data["role"],
            sha256=data["sha256"],
            rate_limit_per_minute=data.get("rate_limit_per_minute"),
            created_at=str(data["created_at"]),
            created_by=str(data["created_by"]),
            last_used_at=used,
        )
    except (ValueError, KeyError, TypeError, ValidationError):
        _log.warning("managed_key_malformed", name=name)
        return None


class ManagedKeyStore:
    def __init__(
        self,
        client: Redis,
        settings: Settings,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._client = client
        self._clock = clock
        self._max = settings.api_keys_managed_max
        self._refresh_seconds = settings.api_keys_refresh_seconds
        self._reserved = frozenset({k.name for k in settings.api_keys} | {"admin"})
        self._snapshot: tuple[ApiKey, ...] = ()
        self._touched: dict[str, datetime] = {}
        self._lock = asyncio.Lock()
        self._shadowed: frozenset[str] = frozenset()
        self._revoked_seconds = settings.job_ttl_seconds
        self._setup_closed = False  # this pod closed the setup (`close_setup`)
        self._setup_enabled = settings.setup_enabled and settings.auth_mode == "api_key"
        self._setup_window = timedelta(minutes=settings.setup_window_minutes)
        code = settings.setup_code
        self._setup_code = code.get_secret_value().encode() if code is not None else None

    def current(self) -> tuple[ApiKey, ...]:
        return self._snapshot

    async def _read(self) -> list[ManagedKey]:
        entries = await self._client.hgetall(KEYS_HASH)
        used = await self._client.hgetall(USED_HASH)
        keys = (_parse(_text(n), _text(v), _opt(used.get(n))) for n, v in entries.items())
        return sorted((k for k in keys if k is not None), key=lambda k: k.name)

    def _set_snapshot(self, keys: list[ManagedKey]) -> None:
        shadowed = frozenset(k.name for k in keys if k.name in self._reserved)
        for name in sorted(shadowed - self._shadowed):
            _log.warning("managed_key_shadowed", name=name)
        self._shadowed = shadowed
        self._snapshot = tuple(
            ApiKey(
                name=k.name,
                role=k.role,
                sha256=k.sha256,
                rate_limit_per_minute=k.rate_limit_per_minute,
            )
            for k in keys
            if k.name not in self._reserved
        )

    async def refresh(self) -> None:
        async with self._lock:  # a read that began before a write cannot install after a newer one
            try:
                keys = await self._read()
            except Exception as error:
                _log.warning("managed_keys_refresh_failed", error=type(error).__name__)
                return
            self._set_snapshot(keys)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.refresh()
            except Exception as error:
                _log.warning("managed_keys_refresh_failed", error=type(error).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self._refresh_seconds)

    async def list(self) -> list[ManagedKey]:
        return await self._read()

    async def create(
        self, name: str, role: Role, rate_limit_per_minute: int | None, created_by: str
    ) -> tuple[ManagedKey, str]:
        if not KEY_NAME.fullmatch(name) or name in self._reserved:
            raise KeyNameError("invalid or reserved key name")
        if await self._client.exists(REVOKED_PREFIX + name):
            raise KeyNameRevokedError("a key of this name was revoked recently; its jobs may exist")
        if await self._client.hlen(KEYS_HASH) >= self._max:
            raise KeyLimitError(f"at most {self._max} managed keys")
        raw = secrets.token_hex(32)
        sha256 = hashlib.sha256(raw.encode()).hexdigest()
        created_at = self._clock().isoformat()
        value = json.dumps(
            {
                "role": role,
                "sha256": sha256,
                "rate_limit_per_minute": rate_limit_per_minute,
                "created_at": created_at,
                "created_by": created_by,
            },
            separators=(",", ":"),
        )
        if not await self._client.hsetnx(KEYS_HASH, name, value):
            raise KeyExistsError(name)
        await self._client.hdel(USED_HASH, name)  # drop a stale field left by a late touch
        if await self._client.hlen(KEYS_HASH) > self._max:  # lost a race for the last slot
            await self._client.hdel(KEYS_HASH, name)
            raise KeyLimitError(f"at most {self._max} managed keys")
        key = ManagedKey(name, role, sha256, rate_limit_per_minute, created_at, created_by, None)
        await self.refresh()
        return key, raw

    async def revoke(self, name: str) -> bool:
        """Remove the managed key ``name`` (False when there is none). Its name stays blocked
        for ``JOB_TTL_SECONDS``, as long as the jobs it owns may live."""
        removed = await self._client.hdel(KEYS_HASH, name)
        if removed:
            await self._client.set(REVOKED_PREFIX + name, "1", ex=self._revoked_seconds)
        await self._client.hdel(USED_HASH, name)
        self._touched.pop(name, None)
        await self.refresh()
        return bool(removed)

    async def touch(self, name: str) -> None:
        now = self._clock()
        last = self._touched.get(name)
        if last is not None and (now - last).total_seconds() < _TOUCH_INTERVAL_SECONDS:
            return
        self._touched[name] = now
        try:
            await self._client.hset(USED_HASH, name, now.isoformat())
        except Exception as error:
            _log.debug("managed_key_touch_failed", error=type(error).__name__)

    @property
    def setup_closed_here(self) -> bool:
        """Whether this pod has closed the setup already (`close_setup` needs no call then)."""
        return self._setup_closed

    async def close_setup(self) -> None:
        """Close the setup for good, as an admin has authenticated: an install whose admin uses
        a key of ``API_KEYS`` (the init key) needs no setup, and without this each restart would
        reopen its window. SET NX keeps the time the setup was done; this pod writes at most
        once (a failed write is logged by its type only and tried again on the next call)."""
        if self._setup_closed:
            return
        self._setup_closed = True
        try:
            await self._client.set(SETUP_DONE, self._clock().isoformat(), nx=True)
        except Exception as error:
            self._setup_closed = False
            _log.warning("setup_close_failed", error=type(error).__name__)

    @property
    def setup_code_required(self) -> bool:
        return self._setup_code is not None

    @property
    def setup_window_minutes(self) -> int:
        return int(self._setup_window.total_seconds() // 60)

    async def mark_started(self) -> None:
        """Stamp this start of the API, which (re)opens the setup's window, unless the setup is
        switched off or done."""
        if not self._setup_enabled or await self._client.exists(SETUP_DONE):
            return
        await self._client.set(SETUP_STARTED, self._clock().isoformat())

    async def setup_state(self) -> SetupState:
        if not self._setup_enabled or await self._client.exists(SETUP_DONE):
            return "closed"
        if not self._setup_window:
            return "open"
        stamp = await self._client.get(SETUP_STARTED)
        try:
            started = datetime.fromisoformat(_text(stamp)) if stamp is not None else None
        except ValueError:
            started = None
        # Without a stamp (Valkey failed at start) the window is unknown: not open.
        if started is None or self._clock() >= started + self._setup_window:
            return "expired"
        return "open"

    async def complete_setup(self, name: str, code: str | None) -> tuple[ManagedKey, str]:
        """Create the first admin key (``created_by: "setup"``) and close the setup for good;
        returns the key and its raw value. Raises `SetupClosedError` unless the setup is open,
        `SetupLimitError` after too many wrong codes this hour, `SetupCodeError` for a wrong
        code (only while ``SETUP_CODE`` is set), and `KeyNameError`, `KeyExistsError` or
        `KeyLimitError` as `create` does; after these three the setup stays open."""
        if await self.setup_state() != "open":
            raise SetupClosedError
        if self._setup_code is not None:
            await self._check_code(code, self._setup_code)
        if not KEY_NAME.fullmatch(name) or name in self._reserved:
            raise KeyNameError("invalid or reserved key name")
        if not await self._client.set(SETUP_DONE, self._clock().isoformat(), nx=True):
            raise SetupClosedError  # another request created the admin a moment ago
        try:
            key, raw = await self.create(name, "admin", None, "setup")
        except (KeyNameError, KeyExistsError, KeyLimitError):
            await self._client.delete(SETUP_DONE)  # nothing of ours was written
            raise
        except BaseException:
            # `create` may have failed after its `hsetnx`: take back the entry it wrote (an
            # entry "created_by: setup" under this name can only be ours, as the setup runs
            # once), so the name is free again, then reopen the setup for a retry.
            with contextlib.suppress(Exception):
                raw_entry = await self._client.hget(KEYS_HASH, name)
                if raw_entry is not None and json.loads(raw_entry).get("created_by") == "setup":
                    await self._client.hdel(KEYS_HASH, name)
            await self._client.delete(SETUP_DONE)
            raise
        _log.info("setup_completed", name=name)
        return key, raw

    async def _check_code(self, code: str | None, expected: bytes) -> None:
        """Count the attempt first (so parallel guesses cannot pass the limit), then compare in
        constant time; a right code takes its count back."""
        counter = SETUP_FAIL_PREFIX + self._clock().strftime("%Y%m%d%H")
        attempts = await self._client.incr(counter)
        await self._client.expire(counter, _SETUP_FAIL_TTL_SECONDS)
        if attempts > SETUP_MAX_FAILURES:
            _log.warning("setup_attempts_limited", limit=SETUP_MAX_FAILURES)
            raise SetupLimitError
        given = (code or "").strip().encode()
        if not hmac.compare_digest(given, expected):
            _log.warning("setup_code_wrong", attempt=attempts, limit=SETUP_MAX_FAILURES)
            raise SetupCodeError
        await self._client.decr(counter)


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _opt(value: str | bytes | None) -> str | None:
    return None if value is None else _text(value)
