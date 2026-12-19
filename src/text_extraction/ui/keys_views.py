"""The playground's "Access" tab (package 27): an admin creates, lists and revokes API keys.

Each view forwards one call of ``/v1/admin/keys`` in-process with the browser's key, as every
other tab does, so the admin role, the rate limit and the name rule are REST's own. After a
create or a revoke the list is read through the core (``keys_api.listed_keys``) without another
rate-limit hit (as M5) and sent along as an out-of-band swap of ``#apikeys-list``.

The raw key of a new key is in the HTML answer of ``POST /ui/run/keys`` only (``no-store``, as
every ``/ui`` answer): no view logs a body or a form."""

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from text_extraction.auth import authenticate, principal_for
from text_extraction.errors import ServiceError
from text_extraction.keys_api import NAME_REVOKED_TYPE, listed_keys
from text_extraction.managed_keys import KEY_NAME
from text_extraction.ratelimit import check_rate_left
from text_extraction.settings import Settings
from text_extraction.ui.answers import (
    envelope_error,
    raw_text,
    read_form,
    refusal,
    text_fields,
)
from text_extraction.ui.forms import OPERATIONS
from text_extraction.ui.forward import Forwarded, forward
from text_extraction.ui.i18n import Message
from text_extraction.ui.results import error_details, render_result
from text_extraction.ui.templating import request_language, templates

# The ids of the form's fields, by the REST body field a 422 names.
FIELD_IDS: Final[Mapping[str, str]] = {
    "name": "apikeys-name",
    "role": "apikeys-role",
    "rate_limit_per_minute": "apikeys-limit",
}
NAME_INVALID: Final = Message("apikeys.name_invalid")
NAME_REVOKED: Final = Message("apikeys.name_revoked")
OWN_REVOKED: Final = Message("apikeys.own_revoked")
LOGIN_FAILED_EVENT: Final = "ui-login-failed"
# The answers of create shown as a form error tied to a field; any other as a result.
_FORM_ERRORS: Final = frozenset({409, 422})


def managed_keys_offered(settings: Settings) -> bool:
    """Whether the service has the key routes (as ``app.state.managed_keys``)."""
    return settings.api_keys_managed_enabled and settings.auth_mode == "api_key"


def _time(value: object) -> dict[str, str] | None:
    """An ISO time of the store as ``{"iso", "shown"}`` (``YYYY-MM-DD HH:MM UTC``), or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return {"iso": value, "shown": value}
    return {"iso": value, "shown": moment.strftime("%Y-%m-%d %H:%M UTC")}


def _entries(keys: list[Any]) -> list[dict[str, Any]]:
    """The keys of a list answer (``KeyInfo`` objects) as the template shows them."""
    entries = []
    for key in keys:
        if not isinstance(key, Mapping):
            continue
        entries.append(
            {
                **key,
                "created": _time(key.get("created_at")),
                "last_used": _time(key.get("last_used_at")),
            }
        )
    return entries


async def _list_context(request: Request) -> dict[str, Any]:
    """The context of ``keys_list.html`` read through the core (no rate-limit hit: the view's
    forwarded call counted one)."""
    try:
        keys = await listed_keys(request.app.state)
    except ServiceError as error:
        body = {"error": {"code": str(error.code), "message": error.message}}
        message, detail = envelope_error(body, error.http_status)
        return {"list_error": message, "list_error_detail": detail}
    return {"keys": _entries([key.model_dump() for key in keys])}


def _own_name(request: Request) -> str | None:
    """The name of the caller's key (None when it is not valid), for the list to mark the
    caller's own key in its revoke confirmation."""
    store = getattr(request.app.state, "managed_keys", None)
    try:
        return principal_for(
            request.app.state.settings,
            request.headers.get("authorization"),
            store.current() if store is not None else (),
        ).name
    except ServiceError:
        return None


def _answer_context(request: Request, settings: Settings) -> dict[str, Any]:
    return {
        "own_name": _own_name(request),
        "rate_limit_default": settings.rate_limit_per_minute,
        "refresh_seconds": f"{settings.api_keys_refresh_seconds:g}",
        "base": str(request.base_url),
    }


def _result(request: Request, answer: Forwarded) -> Response:
    """A failed answer of the key routes as a result, as the other tabs show one."""
    html = render_result(
        op="keys",
        http_status=answer.status,
        envelope=answer.body,
        raw=raw_text(answer),
        language=request_language(request),
    )
    return HTMLResponse(html)


def _form_error(request: Request, answer: Forwarded) -> Response:
    """A 409 or 422 of create as the form's error, tied to the field it names (the name for a
    409: the name is taken, or the store is full). A name whose key was revoked recently has a
    text of its own."""
    message, detail = envelope_error(answer.body, answer.status)
    error = (answer.body or {}).get("error")
    error = error if isinstance(error, Mapping) else {}
    field = "name"
    for item in error.get("details") or []:
        location = item.get("loc") if isinstance(item, Mapping) else None
        if isinstance(location, list) and location and location[-1] in FIELD_IDS:
            field = location[-1]
            if item.get("type") == NAME_REVOKED_TYPE:
                message = NAME_REVOKED
            break
    context = {
        "message": message,
        "detail": detail,
        "detail_lines": error_details(error),
        "error_for": FIELD_IDS[field],
    }
    return templates.TemplateResponse(request, "form_error.html", context)


async def _caller_checked(request: Request) -> Response | None:
    """The refusal of a caller without a valid key or over its limit (checked before the form
    is read, as REST checks it; the forwarded call counts the hit), else None."""
    try:
        principal = await authenticate(request)
        await check_rate_left(request.app.state, principal)
    except ServiceError as error:
        return refusal(error, request_language(request))
    return None


def _create_body(fields: Mapping[str, str]) -> dict[str, Any]:
    """The REST body of the form: the name (trimmed), the role and the rate limit (left out
    when empty; a value that is no whole number goes as typed, and REST names it)."""
    body: dict[str, Any] = {"name": fields.get("name", "").strip()}
    if role := fields.get("role"):
        body["role"] = role
    limit = fields.get("rate_limit_per_minute", "").strip()
    if limit:
        try:
            body["rate_limit_per_minute"] = int(limit)
        except ValueError:
            body["rate_limit_per_minute"] = limit
    return body


def add_key_routes(run: APIRouter, settings: Settings) -> None:
    """``POST /ui/run/keys`` (create), ``/ui/run/keys/list`` and ``/ui/run/keys/revoke`` on the
    ``/ui/run`` router ``run``, only while the service has the key routes."""
    if not managed_keys_offered(settings):
        return

    @run.post("/keys")
    async def create_key(request: Request) -> Response:
        """Create a key: the answer shows the raw key once, the hand-over sentence and the
        list again (out of band)."""
        refused = await _caller_checked(request)
        if refused is not None:
            return refused
        form = await read_form(request, max_files=0)
        if isinstance(form, Message):
            return templates.TemplateResponse(request, "form_error.html", {"message": form})
        answer = await forward(
            request, "POST", OPERATIONS["keys"].path, json=_create_body(text_fields(form))
        )
        data = (answer.body or {}).get("data")
        if answer.status == 201 and isinstance(data, Mapping) and isinstance(data.get("key"), str):
            context = {
                "created": _entries([{k: v for k, v in data.items() if k != "key"}])[0],
                "key": data["key"],
                **_answer_context(request, settings),
                **await _list_context(request),
            }
            return templates.TemplateResponse(request, "key_created.html", context)
        if answer.status in _FORM_ERRORS:
            return _form_error(request, answer)
        return _result(request, answer)

    @run.post("/keys/list")
    async def list_keys(request: Request) -> Response:
        """The list of keys (forwards ``GET``), or its error, for ``#apikeys-list``."""
        answer = await forward(request, "GET", OPERATIONS["keys-list"].path)
        data = (answer.body or {}).get("data")
        keys = data.get("keys") if isinstance(data, Mapping) else None
        if answer.status == 200 and isinstance(keys, list):
            context: dict[str, Any] = {"keys": _entries(keys)}
        else:
            message, detail = envelope_error(answer.body, answer.status)
            context = {"list_error": message, "list_error_detail": detail}
        context.update(_answer_context(request, settings))
        return templates.TemplateResponse(request, "keys_list.html", context)

    @run.post("/keys/revoke")
    async def revoke_key(request: Request) -> Response:
        """Revoke the key of the form's ``name`` (forwards ``DELETE``); a name outside the
        name rule is answered with the form error and nothing is forwarded."""
        refused = await _caller_checked(request)
        if refused is not None:
            return refused
        form = await read_form(request, max_files=0)
        if isinstance(form, Message):
            return templates.TemplateResponse(request, "form_error.html", {"message": form})
        name = text_fields(form).get("name", "")
        if not KEY_NAME.fullmatch(name):
            return templates.TemplateResponse(request, "form_error.html", {"message": NAME_INVALID})
        own = _own_name(request)  # before the revoke: the snapshot may drop the key at once
        try:
            answer = await forward(
                request, "DELETE", OPERATIONS["keys-revoke"].path.format(name=name)
            )
        except ValueError:  # not a plain path: the name rule keeps this from happening
            return templates.TemplateResponse(request, "form_error.html", {"message": NAME_INVALID})
        if answer.status != 200:
            return _result(request, answer)
        # The caller revoked the managed key its own session uses (a key of API_KEYS with the
        # same name wins over a managed one, so that name is not the caller's managed key):
        # the browser drops its key and shows the login box, as after a refused login.
        if name == own and name not in {key.name for key in settings.api_keys}:
            return templates.TemplateResponse(
                request,
                "login.html",
                {"error": OWN_REVOKED},
                headers={
                    "HX-Trigger": LOGIN_FAILED_EVENT,
                    "HX-Retarget": "#app",
                    "HX-Reswap": "innerHTML",
                },
            )
        context = {
            "name": name,
            **_answer_context(request, settings),
            **await _list_context(request),
        }
        return templates.TemplateResponse(request, "key_revoked.html", context)
