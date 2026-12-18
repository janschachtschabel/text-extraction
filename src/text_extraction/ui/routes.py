"""The UI's routes (rulings P10-S12 to P10-S20): the page ``GET /ui``, the login
``POST /ui/run/login``, the single operations ``POST /ui/run/<op>`` (each forwards one REST
call and shows its answer), the previews ``POST /ui/run/images``, the job views
(``job_views.py``), the Access tab (``keys_views.py``), the first-admin setup
(``setup_views.py``) and the guard of every ``/ui/run`` route. None is in the OpenAPI spec."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Final, cast, get_args

from fastapi import APIRouter, Depends
from prometheus_client import Counter
from starlette.datastructures import FormData, UploadFile
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from text_extraction.auth import authenticate, principal_for
from text_extraction.compliance import ComplianceMode, resolve_mode
from text_extraction.errors import ServiceError
from text_extraction.file_models import FILE_PART
from text_extraction.ratelimit import check_rate_left, count_used
from text_extraction.search.types import MAX_PAGE
from text_extraction.settings import Settings
from text_extraction.ui.answers import (
    envelope_error,
    options_error,
    raw_text,
    read_form,
    refusal,
    screenshot_of,
    sent_keys,
    text_fields,
)
from text_extraction.ui.forms import (
    DEFAULT_SEARCH_PAGE,
    DEFAULT_SEARCH_RESULTS,
    OPERATIONS,
    REPEATED_FIELDS,
    SEARCH_LANGUAGE_CHOICES,
    SINGLE_OPERATIONS,
    TIME_RANGE_CHOICES,
    FeatureOffer,
    OptionsError,
    access_offer,
    build_body,
    feature_offer,
    multipart_fields,
)
from text_extraction.ui.forward import Forwarded, forward
from text_extraction.ui.i18n import (
    STATE_KEY,
    Language,
    Message,
    help_url,
    page_language,
    run_language,
)
from text_extraction.ui.job_views import add_job_routes
from text_extraction.ui.keys_views import add_key_routes, managed_keys_offered
from text_extraction.ui.previews import FAILED, SHOWN, SKIP_REASONS, load_previews
from text_extraction.ui.results import curl_line, render_result
from text_extraction.ui.security import (
    PREFIX,
    RUN_PREFIX,
    form_part_limit,
    require_htmx,
    ui_principal,
)
from text_extraction.ui.setup_views import add_setup_routes, page_setup_context
from text_extraction.ui.templating import request_language, templates
from text_extraction.ui.timeline import RequestedMode
from text_extraction.vision.fetch import ImageFetcher

STATIC_DIR: Final = Path(__file__).parent / "static"

BANNER: Final = Message("shell.banner")
NOT_VALID: Final = Message("login.not_valid")
# Sent with a refused key: ui.js drops the stored keys (P10-S13).
LOGIN_FAILED_EVENT: Final = "ui-login-failed"


@dataclass(frozen=True)
class Tab:
    """One tab of the application: its name, the catalogue keys of its label and its intro, the
    template of its form and the user guide's page its help link opens (ruling P12-S10)."""

    name: str
    label_key: str
    intro_key: str
    template: str
    help_page: str


# The application's tabs, in order.
TABS: Final[tuple[Tab, ...]] = (
    Tab("extract", "tab.extract", "help.extract.intro", OPERATIONS["extract"].form, "single-url"),
    Tab("file", "tab.file", "help.file.intro", OPERATIONS["file"].form, "usage"),
    Tab(
        "screenshot",
        "tab.screenshot",
        "help.screenshot.intro",
        OPERATIONS["screenshot"].form,
        "usage",
    ),
    Tab(
        "structured",
        "tab.structured",
        "help.structured.intro",
        OPERATIONS["structured"].form,
        "structured-data",
    ),
    Tab("chunk", "tab.chunk", "help.chunk.intro", OPERATIONS["chunk"].form, "structured-data"),
    Tab("batch", "tab.batch", "help.batch.intro", OPERATIONS["batch"].form, "part-of-a-site"),
    Tab(
        "batch-file",
        "tab.batch_file",
        "help.batch_file.intro",
        "forms/batch_file.html",
        "part-of-a-site",
    ),
    Tab(
        "site-structure",
        "tab.site_structure",
        "help.site_structure.intro",
        OPERATIONS["site-structure"].form,
        "whole-site-and-metadata",
    ),
    Tab("info", "tab.info", "help.info.intro", OPERATIONS["info"].form, "usage"),
)
# The "Search" tab (package 25): shown before Info, only to a key that can search.
SEARCH_TAB: Final = Tab(
    "search", "tab.search", "help.search.intro", OPERATIONS["search"].form, "search"
)


# The "Access" tab (package 27): shown last, only to an admin key while the service has the
# managed-key routes (`managed_keys_offered`).
ACCESS_TAB: Final = Tab(
    "access", "tab.access", "help.access.intro", "forms/keys.html", "installation"
)


def shown_tabs(features: FeatureOffer, *, keys: bool = False) -> tuple[Tab, ...]:
    """The tabs a caller sees: ``TABS``, with the Search tab before Info while its key can search
    (``features.search``) and the Access tab after Info with ``keys`` (an admin key while the
    service has managed keys)."""
    tabs = TABS if not features.search else (*TABS[:-1], SEARCH_TAB, TABS[-1])
    return (*tabs, ACCESS_TAB) if keys else tabs


NO_FILE: Final = Message("form.no_file")
_MODES: Final = frozenset(get_args(RequestedMode))
_COMPLIANCE_MODES: Final = frozenset(get_args(ComplianceMode))


def _app_context(settings: Settings, name: str, role: str) -> dict[str, Any]:
    features = feature_offer(role, settings)
    return {
        "principal_name": name,
        "role": role,
        "auth_none": settings.auth_mode == "none",
        "banner": BANNER,
        "tabs": shown_tabs(features, keys=role == "admin" and managed_keys_offered(settings)),
        "rate_limit_default": settings.rate_limit_per_minute,
        "help_url": partial(help_url, settings),
        "access": access_offer(role, settings),
        "browser_enabled": settings.browser_enabled,
        "features": features,
        "search_sources": settings.search_sources,
        "search_max_results": settings.search_max_results,
        # The form's presets: never more hits than SEARCH_MAX_RESULTS allows.
        "search_results_preset": min(DEFAULT_SEARCH_RESULTS, settings.search_max_results),
        "search_languages": SEARCH_LANGUAGE_CHOICES,
        "search_time_ranges": TIME_RANGE_CHOICES,
        "search_first_page": DEFAULT_SEARCH_PAGE,
        "search_max_page": MAX_PAGE,
    }


def _result_extra(op: str, role: str, settings: Settings) -> dict[str, Any] | None:
    """What the result of ``op`` needs besides the answer: a search's hits form has the batch
    options, offered as to the caller of ``role``."""
    if op != "search":
        return None
    return {
        "access": access_offer(role, settings),
        "features": feature_offer(role, settings),
        "browser_enabled": settings.browser_enabled,
    }


async def _forward_single(
    request: Request, op: str, body: dict[str, Any], form: FormData
) -> tuple[Forwarded, str] | Message:
    """Forward the body of ``op`` and return the answer with its curl line, or the message of a
    form that cannot be sent."""
    operation = OPERATIONS[op]
    keys = sent_keys(request)
    base = str(request.base_url)
    if op == "file":
        upload = form.get(FILE_PART)
        if not isinstance(upload, UploadFile):
            return NO_FILE
        fields = multipart_fields(body)
        name = upload.filename or "file"
        files = {FILE_PART: (name, upload.file, upload.content_type or "application/octet-stream")}
        answer = await forward(request, "POST", operation.path, data=fields, files=files)
        curl = curl_line(base, "POST", operation.path, headers=keys, form=fields, file_name=name)
    elif operation.method == "GET":
        answer = await forward(request, "GET", operation.path)
        curl = curl_line(base, "GET", operation.path, headers=keys)
    else:
        answer = await forward(request, "POST", operation.path, json=body)
        curl = curl_line(base, "POST", operation.path, headers=keys, json_body=body)
    return answer, curl


def _single_view(op: str, settings: Settings) -> Callable[[Request], Awaitable[Response]]:
    part_limit = form_part_limit(settings, f"{RUN_PREFIX}/{op}")
    max_files = 1 if op == "file" else 0

    async def view(request: Request) -> Response:
        """Build the REST body of the form, forward it and show the answer (always 200, so htmx
        swaps it). A form that cannot become a body is answered with its message, and nothing
        is forwarded.

        The key and the rate limit are checked first, as REST checks them (R16), so the form of
        a caller without a valid key, or over its limit, is never read. The rate check does not
        count: the forwarded call counts the view's one hit."""
        try:
            principal = await authenticate(request)
            await check_rate_left(request.app.state, principal)
        except ServiceError as error:
            return refusal(error, request_language(request))
        form = await read_form(request, max_part_size=part_limit, max_files=max_files)
        if isinstance(form, Message):
            return templates.TemplateResponse(request, "form_error.html", {"message": form})
        fields = text_fields(form)
        for name in REPEATED_FIELDS.get(op, ()):
            values = form.getlist(name)
            fields[name] = "\n".join(value for value in values if isinstance(value, str))
        try:
            body = build_body(op, fields)
        except OptionsError as error:
            await form.close()
            context = options_error(error, request)
            return templates.TemplateResponse(request, "form_error.html", context)
        try:
            forwarded = await _forward_single(request, op, body, form)
        finally:
            await form.close()  # an upload's spooled file
        if isinstance(forwarded, Message):
            return templates.TemplateResponse(request, "form_error.html", {"message": forwarded})
        answer, curl = forwarded
        mode = body.get("mode")
        screenshot, screenshot_note, screenshot_detail = await screenshot_of(request, answer.body)
        # In a thread: a long content's Markdown takes a while to render.
        html = await asyncio.to_thread(
            render_result,
            op=op,
            http_status=answer.status,
            envelope=answer.body,
            raw=raw_text(answer),
            curl=curl,
            requested_mode=mode if mode in _MODES else None,
            screenshot=screenshot,
            screenshot_note=screenshot_note,
            screenshot_detail=screenshot_detail,
            form=fields,
            language=request_language(request),
            extra=_result_extra(op, principal.role, settings),
        )
        return HTMLResponse(html)

    view.__name__ = f"run_{op}"
    return view


async def _preview_view(request: Request, settings: Settings) -> Response:
    """Fetch the posted image URLs (``url``, with their ``alt`` texts) through the UI's
    ``ImageFetcher`` with the caller's resolved compliance mode (``compliance``) and show them
    as ``data:`` images (P10-S16). One rate-limit hit per image (M4): the view's own, and one
    more for each further image, counted once they are fetched."""
    try:
        principal = await ui_principal(request)
        form = await read_form(request, max_files=0)
        if isinstance(form, Message):
            return templates.TemplateResponse(request, "form_error.html", {"message": form})
        requested = form.get("compliance")
        chosen = cast(ComplianceMode, requested) if requested in _COMPLIANCE_MODES else None
        mode = resolve_mode(chosen, principal, settings)
    except ServiceError as error:
        return refusal(error, request_language(request))
    urls = [value for value in form.getlist("url") if isinstance(value, str)]
    alts = [value for value in form.getlist("alt") if isinstance(value, str)]
    alt_of: dict[str, str] = {}
    for url, alt in zip(urls, alts, strict=False):
        alt_of.setdefault(url, alt)
    fetcher: ImageFetcher = request.app.state.ui_images
    counter: Counter = request.app.state.ui_image_previews
    previews = await load_previews(
        urls, fetcher=fetcher, mode=mode, max_bytes=settings.ui_image_max_bytes
    )
    await count_used(request.app.state, principal, len(previews) - 1)
    entries = []
    for preview in previews:
        counter.labels(preview.skipped or SHOWN).inc()
        entries.append(
            {
                "url": preview.url,
                "data_uri": preview.data_uri,
                "skipped": preview.skipped,
                "reason": (
                    SKIP_REASONS.get(preview.skipped, SKIP_REASONS[FAILED])
                    if preview.skipped
                    else None
                ),
                "alt": alt_of.get(preview.url, ""),
            }
        )
    return templates.TemplateResponse(request, "images.html", {"previews": entries})


def _language_dependency(
    choose: Callable[[Request, Settings], Language], settings: Settings
) -> Callable[[Request], Awaitable[None]]:
    """A dependency that sets ``request.state.ui_language`` to ``choose``'s language: the
    templates render in it, and `UiHeadersMiddleware` sends it as ``Content-Language``."""

    async def set_language(request: Request) -> None:
        setattr(request.state, STATE_KEY, choose(request, settings))

    return set_language


def create_ui_router(settings: Settings) -> APIRouter:
    """The UI's routes: ``GET /ui`` (no key needed: the page holds nothing but forms) and the
    ``/ui/run`` routes behind `require_htmx`. The page takes its language from `page_language`,
    the ``/ui/run`` fragments from `run_language` (P12-S6)."""
    router = APIRouter(include_in_schema=False)

    @router.get(PREFIX, dependencies=[Depends(_language_dependency(page_language, settings))])
    async def page(request: Request) -> Response:
        """Under ``AUTH_MODE=api_key`` the login box only (the first-admin setup's box in its
        place while the setup is open); under ``none`` the application, under the banner."""
        context: dict[str, Any] = {"login": settings.auth_mode == "api_key"}
        if context["login"]:
            context.update(await page_setup_context(request, settings))
        else:
            anonymous = principal_for(settings, None)
            context.update(_app_context(settings, anonymous.name, anonymous.role))
        return templates.TemplateResponse(request, "index.html", context)

    run = APIRouter(
        prefix=RUN_PREFIX,
        dependencies=[
            Depends(require_htmx),
            Depends(_language_dependency(run_language, settings)),
        ],
    )

    @run.post("/login")
    async def login(request: Request) -> Response:
        """Forward ``GET /v1/info`` with the browser's key: 200 renders the application, 401 the
        login box with "This key is not valid." and nothing else, any other answer the login box
        with the text of its error code and the API's English message (the stored key is kept:
        a 429 or 503 says nothing about it)."""
        answer = await forward(request, "GET", "/v1/info")
        data = (answer.body or {}).get("data")
        if answer.status == 200 and isinstance(data, dict):
            context = _app_context(settings, str(data.get("principal")), str(data.get("role")))
            context["session_oob"] = True  # the session line goes into the masthead's slot
            return templates.TemplateResponse(request, "app.html", context)
        if answer.status == 401:
            return templates.TemplateResponse(
                request,
                "login.html",
                {"error": NOT_VALID},
                headers={"HX-Trigger": LOGIN_FAILED_EVENT},
            )
        message, detail = envelope_error(answer.body, answer.status)
        context = {"error": message, "error_detail": detail}
        return templates.TemplateResponse(request, "login.html", context)

    for op in SINGLE_OPERATIONS:
        run.add_api_route(f"/{op}", _single_view(op, settings), methods=["POST"])

    @run.post("/images")
    async def images(request: Request) -> Response:
        """Previews of a result's images (P10-S16, D7 a)."""
        return await _preview_view(request, settings)

    add_job_routes(run, settings)
    add_key_routes(run, settings)
    add_setup_routes(run, settings)

    router.include_router(run)
    return router
