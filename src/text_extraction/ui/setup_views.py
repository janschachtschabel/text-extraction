"""The one-time first-admin setup in the playground (package 27): while the setup is open
(``ManagedKeyStore.setup_state``) ``GET /ui`` shows the setup box in place of the login box (the
login form folded below it, for an admin who has a key), and
``POST /ui/run/setup`` (behind `require_htmx`, without an API key) creates the first admin key.

The answer shows the raw key once, with a copy button and "Log in now" (ui.js stores the key
and logs in as the login box does). An error re-renders the setup box with its message and the
HTTP status and code it stands for (``data-status``, ``data-code``); the answer itself is 200,
so htmx swaps it, as every refusal of the UI. No view logs the form: the code and the key stay
out of the logs."""

from typing import Any, Final

import structlog
from fastapi import APIRouter
from redis.exceptions import RedisError
from starlette.requests import Request
from starlette.responses import Response

from text_extraction.envelope import ErrorCode
from text_extraction.managed_keys import (
    KEY_NAME,
    KeyExistsError,
    KeyLimitError,
    KeyNameError,
    KeyNameRevokedError,
    ManagedKeyStore,
    SetupClosedError,
    SetupCodeError,
    SetupLimitError,
)
from text_extraction.settings import Settings
from text_extraction.ui.answers import read_form, text_fields
from text_extraction.ui.i18n import Message
from text_extraction.ui.keys_views import managed_keys_offered
from text_extraction.ui.templating import templates

_log = structlog.get_logger(__name__)

CLOSED: Final = Message("setup.closed")
CODE_WRONG: Final = Message("setup.code_wrong")
TOO_MANY: Final = Message("setup.too_many")
NAME_INVALID: Final = Message("apikeys.name_invalid")
NAME_REVOKED: Final = Message("apikeys.name_revoked")
NAME_TAKEN: Final = Message("setup.name_taken")
FULL: Final = Message("error.conflict")
UNAVAILABLE: Final = Message("setup.unavailable")
NAME_FIELD: Final = "setup-name"
CODE_FIELD: Final = "setup-code"


def setup_offered(settings: Settings) -> bool:
    """Whether the service has the setup at all (the store exists and ``SETUP_ENABLED``)."""
    return managed_keys_offered(settings) and settings.setup_enabled


def _store(request: Request) -> ManagedKeyStore | None:
    store: ManagedKeyStore | None = getattr(request.app.state, "managed_keys", None)
    return store


def _box_context(store: ManagedKeyStore) -> dict[str, Any]:
    return {
        "setup": True,
        "setup_code_required": store.setup_code_required,
        "setup_minutes": store.setup_window_minutes,
    }


async def page_setup_context(request: Request, settings: Settings) -> dict[str, Any]:
    """The setup part of ``GET /ui``'s context: ``setup`` while it is open (the box replaces the
    login box and holds the login form folded), ``setup_expired`` while its window has passed
    (the login box carries the hint), nothing while it is closed or Valkey cannot say (the plain
    login box)."""
    store = _store(request)
    if store is None or not setup_offered(settings):
        return {}
    try:
        state = await store.setup_state()
    except Exception as error:
        _log.warning("setup_state_failed", error=type(error).__name__)
        return {}
    if state == "open":
        return _box_context(store)
    if state == "expired":
        return {"setup_expired": True, "setup_minutes": store.setup_window_minutes}
    return {}


def _refused(
    request: Request,
    store: ManagedKeyStore,
    message: Message,
    status: int,
    code: ErrorCode,
    *,
    field: str | None = None,
    name: str = "",
) -> Response:
    context = {
        **_box_context(store),
        "error": message,
        "error_status": status,
        "error_code": str(code),
        "error_for": field,
        "name": name,
    }
    return templates.TemplateResponse(request, "setup.html", context)


def add_setup_routes(run: APIRouter, settings: Settings) -> None:
    """``POST /ui/run/setup`` on the ``/ui/run`` router ``run``, only while `setup_offered`."""
    if not setup_offered(settings):
        return

    @run.post("/setup")
    async def complete_setup(request: Request) -> Response:
        """Create the first admin key from the form's ``name`` (and ``code`` while
        ``SETUP_CODE`` is set): the answer shows the key once, or the setup box with the error."""
        store = _store(request)
        if store is None:  # the app builds the store with the same condition
            raise RuntimeError("managed keys are not set up")
        form = await read_form(request, max_files=0)
        if isinstance(form, Message):
            return _refused(request, store, form, 422, ErrorCode.INVALID_REQUEST)
        fields = text_fields(form)
        name = fields.get("name", "").strip()
        try:
            key, raw = await store.complete_setup(name, fields.get("code"))
        except SetupClosedError:
            return _refused(request, store, CLOSED, 404, ErrorCode.NOT_FOUND, name=name)
        except SetupLimitError:
            return _refused(request, store, TOO_MANY, 429, ErrorCode.RATE_LIMITED, name=name)
        except SetupCodeError:
            return _refused(
                request, store, CODE_WRONG, 403, ErrorCode.FORBIDDEN, field=CODE_FIELD, name=name
            )
        except KeyNameError as error:
            if isinstance(error, KeyNameRevokedError):
                message = NAME_REVOKED
            else:
                message = NAME_TAKEN if KEY_NAME.fullmatch(name) else NAME_INVALID
            return _refused(
                request, store, message, 422, ErrorCode.INVALID_REQUEST, field=NAME_FIELD, name=name
            )
        except KeyExistsError:
            return _refused(
                request,
                store,
                NAME_TAKEN,
                422,
                ErrorCode.INVALID_REQUEST,
                field=NAME_FIELD,
                name=name,
            )
        except KeyLimitError:
            return _refused(request, store, FULL, 409, ErrorCode.CONFLICT, name=name)
        except (RedisError, OSError) as error:
            _log.warning("setup_failed", error=type(error).__name__)
            return _refused(request, store, UNAVAILABLE, 503, ErrorCode.INTERNAL_ERROR, name=name)
        context = {"created_name": key.name, "key": raw}
        return templates.TemplateResponse(request, "setup_done.html", context)
