"""API keys that admins create and revoke at runtime, stored in Valkey.

Hash ``apikeys``: field = key name, value = JSON ``{role, sha256, rate_limit_per_minute,
created_at, created_by}``. Hash ``apikeys:used``: field = key name, value = ISO time of the last
use. Only the SHA-256 of a key is stored; the raw key is returned once by ``create`` and never
logged. Each pod keeps a snapshot (``current``) that ``run`` refreshes every
``API_KEYS_REFRESH_SECONDS``; keys of ``API_KEYS`` / ``API_KEYS_FILE`` win on a name clash.
"""

import asyncio
import contextlib
import hashlib
import json
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import structlog
from pydantic import ValidationError
from redis.asyncio import Redis

from text_extraction.settings import ApiKey, Settings

_log = structlog.get_logger(__name__)

KEYS_HASH = "apikeys"
USED_HASH = "apikeys:used"
# The rule of a key name. It starts with a letter or digit and holds no "/", so a name is a safe
# URL path segment (never "." or "..").
KEY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TOUCH_INTERVAL_SECONDS = 60

Role = Literal["user", "admin"]


def utc_now() -> datetime:
    return datetime.now(UTC)


class KeyNameError(ValueError):
    """The name is malformed or reserved (``admin`` or the name of a configured key)."""


class KeyExistsError(Exception):
    """A managed key of this name exists."""


class KeyLimitError(Exception):
    """``API_KEYS_MANAGED_MAX`` keys exist already."""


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
        removed = await self._client.hdel(KEYS_HASH, name)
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


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _opt(value: str | bytes | None) -> str | None:
    return None if value is None else _text(value)
