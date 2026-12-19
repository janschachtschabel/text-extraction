"""API key authentication and roles.

Keys arrive as ``Authorization: Bearer <key>``. Only their SHA-256 is configured, and the
raw key is never stored, logged or echoed.
"""

import asyncio
import hashlib
import hmac
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import structlog
from fastapi import Depends, Request

from text_extraction.envelope import ErrorCode
from text_extraction.errors import ServiceError
from text_extraction.managed_keys import ManagedKeyStore
from text_extraction.settings import ApiKey, Settings

Role = Literal["user", "admin"]

_BEARER_PREFIX = "bearer "
_UNAUTHORIZED_HEADERS = {"WWW-Authenticate": "Bearer"}

# Strong references to the writes off the request path ("last used", closing the setup), so a
# task is not collected before it ends.
_touches: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class Principal:
    """Who is calling: the configured key name, its role and its own rate limit."""

    name: str
    role: Role
    rate_limit_per_minute: int | None


_ANONYMOUS = Principal(name="anonymous", role="admin", rate_limit_per_minute=None)


def _unauthorized() -> ServiceError:
    # One message for every failure, so a caller learns nothing about why the key was refused.
    return ServiceError(
        ErrorCode.UNAUTHORIZED,
        "A valid API key is required.",
        401,
        headers=_UNAUTHORIZED_HEADERS,
    )


def _bearer_token(header: str | None) -> str | None:
    if header is None or header[: len(_BEARER_PREFIX)].lower() != _BEARER_PREFIX:
        return None
    return header[len(_BEARER_PREFIX) :].strip() or None


def _find_principal(
    settings: Settings, token: str, managed: Sequence[ApiKey] = ()
) -> tuple[Principal, bool] | None:
    """The principal of ``token`` and whether its key is a managed one. A configured key wins
    over a managed key of the same hash."""
    digest = hashlib.sha256(token.encode()).hexdigest()
    found: tuple[Principal, bool] | None = None
    # Compare against every hash, so timing does not reveal which one matched.
    for keys, is_managed in ((settings.api_keys, False), (managed, True)):
        for key in keys:
            if hmac.compare_digest(digest, key.sha256) and found is None:
                found = (Principal(key.name, key.role, key.rate_limit_per_minute), is_managed)
    return found


def _record_principal(request: Request, principal: Principal) -> None:
    """Make the principal's name visible in the log context and on the access line."""
    structlog.contextvars.bind_contextvars(principal=principal.name)
    # `TraceMiddleware` writes the access line after the request context may have changed,
    # so it reads the name from the ASGI scope state.
    request.scope.setdefault("state", {})["principal"] = principal.name


def _principal_for(
    settings: Settings, authorization: str | None, managed: Sequence[ApiKey]
) -> tuple[Principal, bool]:
    if settings.auth_mode == "none":
        # Behind the B-API gateway, which authorises the caller.
        return _ANONYMOUS, False
    token = _bearer_token(authorization)
    if token is None:
        raise _unauthorized()
    found = _find_principal(settings, token, managed)
    if found is None:
        raise _unauthorized()
    return found


def principal_for(
    settings: Settings, authorization: str | None, managed: Sequence[ApiKey] = ()
) -> Principal:
    """The caller of a request whose ``Authorization`` header is ``authorization`` (None
    without one), or a 401 `ServiceError`. Under ``AUTH_MODE=none`` every caller is the
    anonymous admin. ``managed`` are the keys admins created at runtime (the pod's snapshot),
    tried after the configured ones.

    It checks the key only: the caller checks the role a door needs (every key has ``user``;
    ``admin`` routes need ``principal.role == "admin"``), counts the call with ``check_rate``,
    and binds the name to the log context and the access line (as ``authenticate`` does)."""
    return _principal_for(settings, authorization, managed)[0]


def _in_background(write: Coroutine[Any, Any, None]) -> None:
    """Run ``write`` off the request path: it never delays or fails a call."""
    task = asyncio.create_task(write)
    _touches.add(task)
    task.add_done_callback(_touches.discard)


def close_setup_after(
    settings: Settings, store: ManagedKeyStore | None, principal: Principal
) -> None:
    """After a successful authentication: an admin key (configured or managed) closes the
    first-admin setup for good, off the request path (`ManagedKeyStore.close_setup`), so an
    install whose admin uses the init key does not reopen the setup at every start. Nothing
    under ``AUTH_MODE=none`` (every caller is the anonymous admin) or once this pod closed it."""
    if (
        settings.auth_mode != "api_key"
        or store is None
        or principal.role != "admin"
        or store.setup_closed_here
    ):
        return
    _in_background(store.close_setup())


async def authenticate(request: Request) -> Principal:
    """FastAPI dependency: the caller's `Principal`, or a 401 `ServiceError`."""
    settings: Settings = request.app.state.settings
    store: ManagedKeyStore | None = getattr(request.app.state, "managed_keys", None)
    managed = store.current() if store is not None else ()
    principal, from_store = _principal_for(settings, request.headers.get("authorization"), managed)
    if store is not None and from_store:
        _in_background(store.touch(principal.name))  # the "last used" stamp
    close_setup_after(settings, store, principal)
    _record_principal(request, principal)
    return principal


def require_role(role: Role) -> Callable[..., Awaitable[Principal]]:
    """Dependency factory: admin passes everywhere, a user only on user routes."""

    async def dependency(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
        if role == "admin" and principal.role != "admin":
            raise ServiceError(ErrorCode.FORBIDDEN, "This endpoint requires the admin role.", 403)
        return principal

    return dependency
