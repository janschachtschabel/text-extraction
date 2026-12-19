"""``/v1/admin/keys`` (package 27): admins list, create and revoke API keys at runtime.

The keys live in Valkey (``managed_keys.ManagedKeyStore``); the router is included only while
``app.state.managed_keys`` is a store. Keys of ``API_KEYS`` / ``API_KEYS_FILE`` are listed too
(``source: config``) but cannot be revoked here. The raw key of a new key is in the answer to
``POST`` once and nowhere else; every answer of these routes says ``Cache-Control: no-store``
and no log line carries a body.
"""

from typing import Annotated, Any, Final, Literal

import structlog
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError

from text_extraction.auth import Principal, require_role
from text_extraction.envelope import Envelope, ErrorCode, ErrorInfo
from text_extraction.errors import ServiceError, failed_response
from text_extraction.managed_keys import (
    KeyExistsError,
    KeyLimitError,
    KeyNameError,
    KeyNameRevokedError,
    ManagedKey,
    ManagedKeyStore,
)
from text_extraction.ratelimit import rate_limited

__all__ = [
    "NAME_REVOKED_TYPE",
    "PATH",
    "KeyCreate",
    "KeyCreated",
    "KeyInfo",
    "KeyRevoked",
    "KeysList",
    "listed_keys",
    "router",
]

PATH = "/v1/admin/keys"
# The ``type`` of a 422 detail for a name whose key was revoked less than JOB_TTL_SECONDS ago.
NAME_REVOKED_TYPE: Final = "name_revoked"
_log = structlog.get_logger(__name__)
_NO_STORE: Final = {"Cache-Control": "no-store"}


async def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    dependencies=[Depends(require_role("admin")), Depends(rate_limited), Depends(_no_store)],
    tags=["keys"],
)


class KeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        description="Letters, digits, `.`, `_` and `-`, at most 64, starting with a letter or "
        "digit. Not `admin` and not the name of a key from `API_KEYS`."
    )
    role: Literal["user", "admin"] = "user"
    rate_limit_per_minute: int | None = Field(
        default=None, ge=1, description="Calls per minute; the service default when left out."
    )


class KeyInfo(BaseModel):
    name: str
    role: Literal["user", "admin"]
    source: Literal["config", "managed"] = Field(
        description="`config`: set in `API_KEYS`; `managed`: created through this API."
    )
    rate_limit_per_minute: int | None
    created_at: str | None = None
    created_by: str | None = None
    last_used_at: str | None = None
    shadowed: bool = Field(
        default=False,
        description="A managed key whose name is also set in `API_KEYS`: the configured key "
        "wins, so this one does not work. Revoke it here.",
    )


class KeyCreated(KeyInfo):
    key: str = Field(description="The raw key. It is shown only in this answer.")


class KeysList(BaseModel):
    keys: list[KeyInfo]


class KeyRevoked(BaseModel):
    name: str
    revoked: bool


def _error(code: ErrorCode, message: str, status: int, retryable: bool = False) -> ServiceError:
    return ServiceError(code, message, status, retryable, headers=_NO_STORE)


def _unavailable() -> ServiceError:
    return _error(
        ErrorCode.INTERNAL_ERROR, "The key store is unavailable. Try again later.", 503, True
    )


def _store(request: Request) -> ManagedKeyStore:
    store: ManagedKeyStore = request.app.state.managed_keys
    return store


def _info(key: ManagedKey, shadowed: bool = False) -> KeyInfo:
    return KeyInfo(
        name=key.name,
        role=key.role,
        source="managed",
        rate_limit_per_minute=key.rate_limit_per_minute,
        created_at=key.created_at,
        created_by=key.created_by,
        last_used_at=key.last_used_at,
        shadowed=shadowed,
    )


def _log_failure(error: Exception) -> None:
    # Type only: the text of a Valkey error may name the server.
    _log.warning("key_store_unavailable", error_type=type(error).__name__)


@router.get(PATH, summary="List API keys", name="list_keys")
async def list_keys(request: Request) -> Envelope[KeysList]:
    """List the keys of `API_KEYS` (`source: config`; name, role and rate limit only) first,
    then the keys created through this API by name (`shadowed: true` when the name is also set
    in `API_KEYS`, so the key does not work). Hashes and raw keys are never listed.

    Admin only. 503 while the key store (Valkey) is unavailable."""
    return Envelope(status="success", data=KeysList(keys=await listed_keys(request.app.state)))


async def listed_keys(state: Any) -> list[KeyInfo]:
    """The keys ``GET /v1/admin/keys`` lists, read from the app state ``state`` (its settings
    and its key store): the core the route and the playground's "Access" tab share. It checks
    neither the key nor the rate limit; 503 `ServiceError` while the key store is
    unavailable."""
    configured = state.settings.api_keys
    store: ManagedKeyStore = state.managed_keys
    try:
        managed = await store.list()
    except (RedisError, OSError) as error:
        _log_failure(error)
        raise _unavailable() from None
    names = {key.name for key in configured}
    keys = [
        KeyInfo(
            name=key.name,
            role=key.role,
            source="config",
            rate_limit_per_minute=key.rate_limit_per_minute,
        )
        for key in configured
    ]
    keys += [_info(key, key.name in names) for key in managed]
    return keys


@router.post(
    PATH,
    summary="Create an API key",
    name="create_key",
    status_code=201,
    response_model=Envelope[KeyCreated],
)
async def create_key(
    body: KeyCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_role("admin"))],
) -> Envelope[KeyCreated] | JSONResponse:
    """Create a key. The answer (201) carries the raw key in `data.key`: **it is shown only
    once**, store it now. The service keeps only its SHA-256. A new key works within
    `API_KEYS_REFRESH_SECONDS` on every pod (at once on the pod that answered).

    Admin only. 422 for a malformed or reserved name, or a name whose key was revoked less
    than `JOB_TTL_SECONDS` ago (detail `type: name_revoked`: that key's jobs, owned by the name,
    may still exist), 409 (`conflict`) when the name is taken
    or `API_KEYS_MANAGED_MAX` keys exist, 503 while the key store is unavailable."""
    try:
        key, raw = await _store(request).create(
            body.name, body.role, body.rate_limit_per_minute, principal.name
        )
    except KeyNameError as error:
        # The 422 of the body validation, with the no-store header (the generic handler adds none).
        detail: dict[str, Any] = {"loc": ["body", "name"], "msg": str(error)}
        if isinstance(error, KeyNameRevokedError):
            detail["type"] = NAME_REVOKED_TYPE
        info = ErrorInfo(
            code=ErrorCode.INVALID_REQUEST,
            message="The request is invalid.",
            details=[detail],
        )
        return failed_response(request, 422, info, _NO_STORE)
    except KeyExistsError:
        raise _error(ErrorCode.CONFLICT, f"A key named {body.name!r} exists.", 409) from None
    except KeyLimitError as error:
        raise _error(ErrorCode.CONFLICT, str(error), 409) from None
    except (RedisError, OSError) as error:
        _log_failure(error)
        raise _unavailable() from None
    data = KeyCreated(**_info(key).model_dump(), key=raw)
    return Envelope(status="success", data=data)


@router.delete(PATH + "/{name}", summary="Revoke an API key", name="revoke_key")
async def revoke_key(name: str, request: Request) -> Envelope[KeyRevoked]:
    """Revoke a key created through this API; it stops working within
    `API_KEYS_REFRESH_SECONDS` on every pod (at once on the pod that answered). Its name cannot
    be given to a new key for `JOB_TTL_SECONDS`, while its jobs may live.

    Admin only. 404 for an unknown name, 409 (`conflict`) for a key set in `API_KEYS` (remove
    it there), 503 while the key store is unavailable."""
    try:
        removed = await _store(request).revoke(name)
    except (RedisError, OSError) as error:
        _log_failure(error)
        raise _unavailable() from None
    if removed:
        return Envelope(status="success", data=KeyRevoked(name=name, revoked=True))
    if any(key.name == name for key in request.app.state.settings.api_keys):
        raise _error(ErrorCode.CONFLICT, f"Key {name!r} is set in API_KEYS; remove it there.", 409)
    raise _error(ErrorCode.NOT_FOUND, f"No managed key named {name!r}.", 404)
