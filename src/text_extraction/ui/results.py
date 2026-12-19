"""The UI's result view (rulings P10-S14 to P10-S17, P15-R1, P15-S3 to P15-S9): every forwarded
answer becomes one fragment with the HTTP status, the envelope's status and error (with the 422
``details``), the result's content (as source, rendered Markdown and a download), the whole answer
as a JSON download, its title, language, word count, page type, time, metadata, structured
values, chunks, images, links and timeline, the raw JSON and the curl line of the request with
``$API_KEY`` in place of the key.

Everything is rendered by autoescaping templates: no field of a result reaches the page as HTML,
except the Markdown rendering of `render_markdown`, which escapes it itself."""

import base64
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlencode

from pydantic import ValidationError

from text_extraction.browser_models import ScreenshotResult
from text_extraction.envelope import ErrorInfo
from text_extraction.extract_models import ExtractResult
from text_extraction.job_models import JobItem
from text_extraction.ui.forms import rest_error_control
from text_extraction.ui.i18n import Language, Message, count_message
from text_extraction.ui.markdown import is_http, render_markdown
from text_extraction.ui.security import RUN_PREFIX
from text_extraction.ui.templating import language_context, templates
from text_extraction.ui.texts import error_text, warning_message
from text_extraction.ui.timeline import RequestedMode, TimelineStep, timeline

DOWNLOADS: Final = {
    "markdown": ("text/markdown", ".md"),
    "text": ("text/plain", ".txt"),
    # Never an HTML media type: the page's own markup is saved, never shown.
    "html": ("text/plain", ".html"),
}
DOWNLOAD_NAME: Final = "result"
UNPROCESSABLE: Final = 422
# Each copy of a large content in one fragment is bounded: the source shown, the raw JSON and the
# chunks show at most SHOWN_MAX_CHARS (and only such a content is rendered as Markdown); the
# download is the full copy, up to DOWNLOAD_MAX_CHARS.
SHOWN_MAX_CHARS: Final = 200_000
DOWNLOAD_MAX_CHARS: Final = 10_000_000
# The headers a curl line names, with the shell variable that stands for each value.
_CURL_HEADERS: Final = (
    ("authorization", "Authorization: Bearer $API_KEY"),
    ("x-llm-api-key", "X-LLM-Api-Key: $LLM_API_KEY"),
    ("x-asr-api-key", "X-ASR-Api-Key: $ASR_API_KEY"),
)


def _quoted(text: str) -> str:
    """``text`` in single quotes for a POSIX shell."""
    return "'" + text.replace("'", "'\\''") + "'"


def curl_line(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: Sequence[str],
    json_body: Mapping[str, Any] | None = None,
    form: Mapping[str, str] | None = None,
    file_name: str | None = None,
) -> str:
    """The curl command of a forwarded request. ``headers`` are the lower-case names of the
    key headers the request carried; each is written with a shell variable (``$API_KEY``,
    ``$LLM_API_KEY``, ``$ASR_API_KEY``), never with its value."""
    parts = ["curl", "-X", method, _quoted(base_url.rstrip("/") + path)]
    for name, line in _CURL_HEADERS:
        if name in headers:
            parts.extend(["-H", f'"{line}"'])
    if json_body is not None:
        parts.extend(["-H", _quoted("Content-Type: application/json")])
        parts.extend(["-d", _quoted(json.dumps(json_body))])
    if file_name is not None:
        parts.extend(["-F", _quoted(f"file=@{file_name}")])
    for name, value in (form or {}).items():
        parts.extend(["-F", _quoted(f"{name}={value}")])
    return " ".join(parts)


@dataclass(frozen=True)
class Licence:
    """A licence as a metadata row shows it: its id, label and URL, and where it was found."""

    text: str
    source: str | None


@dataclass(frozen=True)
class Row:
    """A label and its text in a definition list; ``link`` when the text is an http(s) URL;
    ``licences`` instead of a text for the licence rows."""

    label: Message
    text: str = ""
    link: bool = False
    licences: tuple[Licence, ...] = ()


def _shown(value: Any) -> str:
    """A value as text: a string as it is, anything else as its JSON."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _licence(licence: Mapping[str, Any]) -> Licence:
    parts = [str(licence[name]) for name in ("id", "label", "url") if licence.get(name)]
    source = licence.get("source")
    return Licence(" ".join(parts), str(source) if source else None)


def _place_text(place: Mapping[str, Any]) -> str:
    """A place in one line: name, street, postal code and locality, region, country and
    coordinates; parts the page does not give are skipped."""
    town = " ".join(str(place[name]) for name in ("postal_code", "locality") if place.get(name))
    latitude, longitude = place.get("latitude"), place.get("longitude")
    coordinates = f"{latitude}, {longitude}" if None not in (latitude, longitude) else ""
    parts = [
        place.get("name"),
        place.get("street"),
        town,
        place.get("region"),
        place.get("country"),
    ]
    return ", ".join([str(part) for part in (*parts, coordinates) if part])


def _metadata_rows(metadata: Mapping[str, Any]) -> list[Row]:
    rows: list[Row] = []
    for label, name in (
        (Message("result.meta.description"), "description"),
        (Message("result.meta.published"), "published"),
        (Message("result.meta.modified"), "modified"),
        (Message("result.meta.site"), "site_name"),
        (Message("result.meta.language"), "language"),
    ):
        if metadata.get(name):
            rows.append(Row(label, _shown(metadata[name])))
    if metadata.get("authors"):
        authors = ", ".join(map(_shown, metadata["authors"]))
        rows.append(Row(Message("result.meta.authors"), authors))
    if metadata.get("keywords"):
        keywords = ", ".join(map(_shown, metadata["keywords"]))
        rows.append(Row(Message("result.meta.keywords"), keywords))
    for place in metadata.get("places") or []:
        if isinstance(place, Mapping) and (text := _place_text(place)):
            rows.append(Row(Message("result.meta.place"), text))
    canonical = metadata.get("canonical_url")
    if canonical:
        label = Message("result.meta.canonical")
        rows.append(Row(label, _shown(canonical), link=is_http(canonical)))
    licence = metadata.get("license")
    if isinstance(licence, Mapping):
        rows.append(Row(Message("result.meta.licence"), licences=(_licence(licence),)))
    others = [item for item in metadata.get("licenses") or [] if isinstance(item, Mapping)]
    if len(others) > 1:
        found = tuple(_licence(item) for item in others)
        rows.append(Row(Message("result.meta.licences_found"), licences=found))
    if metadata.get("lrmi"):
        rows.append(Row(Message("result.meta.lrmi"), _shown(metadata["lrmi"])))
    return rows


def _typed_result(data: Mapping[str, Any]) -> ExtractResult | ScreenshotResult | None:
    """The result as its model, for the timeline; None for data of another shape."""
    for model in (ExtractResult, ScreenshotResult):
        try:
            return model.model_validate(data)
        except ValidationError:
            continue
    return None


def _error_of(envelope: Mapping[str, Any]) -> ErrorInfo | None:
    error = envelope.get("error")
    if not isinstance(error, Mapping):
        return None
    try:
        return ErrorInfo.model_validate(error)
    except ValidationError:
        return None


def error_details(error: Mapping[str, Any]) -> list[str]:
    """The lines of an error's ``details``: ``<loc>: <msg>`` of a 422, ``<source>: <reason>`` of a
    source that did not answer."""
    lines: list[str] = []
    for detail in error.get("details") or []:
        if not isinstance(detail, Mapping):
            continue
        if "msg" not in detail and "source" in detail:
            # A failed search's sources that did not answer: {"source", "reason"}.
            lines.append(f"{detail['source']}: {detail.get('reason', '')}")
            continue
        loc = ".".join(str(part) for part in detail.get("loc") or [])
        lines.append(f"{loc}: {detail.get('msg', '')}" if loc else str(detail.get("msg", "")))
    return lines


@dataclass(frozen=True)
class Download:
    """The content as a ``data:`` URI to save, its file name, its suffix and, when the content
    was cut to ``DOWNLOAD_MAX_CHARS``, the note that says so."""

    href: str
    name: str
    suffix: str
    note: Message | None = None


def _download(data: Mapping[str, Any]) -> Download | None:
    content = data.get("content")
    media = DOWNLOADS.get(str(data.get("format")))
    if not isinstance(content, str) or media is None:
        return None
    media_type, suffix = media
    note = None
    if len(content) > DOWNLOAD_MAX_CHARS:
        note = Message("result.download_cut", {"max": DOWNLOAD_MAX_CHARS, "total": len(content)})
        content = content[:DOWNLOAD_MAX_CHARS]
    encoded = base64.b64encode(content.encode()).decode("ascii")
    href = f"data:{media_type};charset=utf-8;base64,{encoded}"
    return Download(href=href, name=f"{DOWNLOAD_NAME}{suffix}", suffix=suffix, note=note)


RESPONSE_NAME: Final = "response.json"


def _response_download(text: str) -> Download | None:
    """The whole answer (its JSON ``text``) as a file to save (ruling P15-R1), or None when the
    JSON is longer than ``DOWNLOAD_MAX_CHARS``: a cut JSON file would be no JSON."""
    if len(text) > DOWNLOAD_MAX_CHARS:
        return None
    encoded = base64.b64encode(text.encode()).decode("ascii")
    href = f"data:application/json;charset=utf-8;base64,{encoded}"
    return Download(href=href, name=RESPONSE_NAME, suffix=".json")


# A BCP 47 language tag: a primary subtag of two or three letters, then subtags of one to eight
# letters or digits.
_LANGUAGE_TAG: Final = re.compile(r"([A-Za-z]{2,3})(?:-[A-Za-z0-9]{1,8})*")


def _content_language(value: object) -> str | None:
    """The ``lang`` of the extracted content: the primary subtag (lower case) of the result's
    ``language``; None without one, or for a value that is no BCP 47 tag."""
    match = _LANGUAGE_TAG.fullmatch(value) if isinstance(value, str) else None
    return match.group(1).lower() if match else None


def _page_type(data: Mapping[str, Any]) -> str | None:
    """The result's page type (package 14); None for a result without one, such as one cached
    before package 14."""
    page_type = data.get("page_type")
    kind = page_type.get("type") if isinstance(page_type, Mapping) else None
    return kind if isinstance(kind, str) else None


def _content_note(content: str) -> Message | None:
    if len(content) <= SHOWN_MAX_CHARS:
        return None
    params = {"shown": SHOWN_MAX_CHARS, "total": len(content)}
    if len(content) <= DOWNLOAD_MAX_CHARS:
        return Message("result.content_cut_all", params)
    return Message("result.content_cut_part", {**params, "max": DOWNLOAD_MAX_CHARS})


def _chunks(data: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], Message | None]:
    """The chunks whose texts fit ``SHOWN_MAX_CHARS`` together, and a note on the rest."""
    chunks = [chunk for chunk in data.get("chunks") or [] if isinstance(chunk, Mapping)]
    shown: list[Mapping[str, Any]] = []
    budget = SHOWN_MAX_CHARS
    for chunk in chunks:
        budget -= len(_shown(chunk.get("text") or ""))
        if budget < 0:
            break
        shown.append(chunk)
    rest = len(chunks) - len(shown)
    return shown, (count_message("result.chunks_more", rest) if rest else None)


def _raw_json(text: str) -> tuple[str, Message | None]:
    """The answer's JSON ``text`` as far as it is shown, and a note when it is cut."""
    if len(text) <= SHOWN_MAX_CHARS:
        return text, None
    note = Message("result.raw_cut", {"max": SHOWN_MAX_CHARS, "total": len(text)})
    return text[:SHOWN_MAX_CHARS], note


def _images(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    metadata = data.get("metadata")
    images = metadata.get("images") if isinstance(metadata, Mapping) else None
    return [
        {
            "url": image.get("url"),
            "http": is_http(image.get("url")),
            "alt": _shown(image.get("alt") or ""),
            "description": image.get("description"),
        }
        for image in images or []
        if isinstance(image, Mapping)
    ]


def _links(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "url": _shown(link.get("url")),
            "http": is_http(link.get("url")),
            "text": _shown(link.get("text") or ""),
            "kind": link.get("kind"),
        }
        for link in data.get("links") or []
        if isinstance(link, Mapping)
    ]


def _structured(data: Mapping[str, Any]) -> dict[str, Any] | None:
    structured = data.get("structured")
    if not isinstance(structured, Mapping):
        return None
    sources = structured.get("sources") or {}
    values = structured.get("values") or {}
    missing = [_shown(name) for name in structured.get("missing") or []]
    # A field without a value (null, or an empty text or list) is listed under missing.
    empty = [name for name, value in values.items() if value in (None, "", [], {})]
    return {
        "values": [
            {"name": name, "value": _shown(value), "source": sources.get(name, "")}
            for name, value in values.items()
            if name not in empty
        ],
        "missing": missing + [name for name in empty if name not in missing],
        "tables": len(structured.get("tables") or []),
    }


def _warnings(data: Mapping[str, Any]) -> list[tuple[str, Message | None]]:
    return [(_shown(name), warning_message(_shown(name))) for name in data.get("warnings") or []]


def _search(data: Mapping[str, Any]) -> dict[str, Any]:
    """A web search's hits (package 25), each with ``http`` (only an http(s) URL becomes a link
    or a box), its sources and its date; the sources that failed and the suggestions."""
    hits = [
        {
            "url": _shown(hit.get("url")),
            "http": is_http(hit.get("url")),
            "title": _shown(hit.get("title") or ""),
            "snippet": _shown(hit.get("snippet") or ""),
            "sources": [_shown(name) for name in hit.get("sources") or []],
            "published": _shown(hit.get("published") or ""),
        }
        for hit in data.get("results") or []
        if isinstance(hit, Mapping)
    ]
    failed = [
        {"source": _shown(item.get("source")), "reason": _shown(item.get("reason") or "")}
        for item in data.get("sources_failed") or []
        if isinstance(item, Mapping)
    ]
    suggestions = [_shown(text) for text in data.get("suggestions") or []]
    return {"hits": hits, "sources_failed": failed, "suggestions": suggestions}


def result_context(
    *,
    op: str,
    http_status: int,
    envelope: Mapping[str, Any] | None,
    raw: str = "",
    curl: str | None = None,
    requested_mode: RequestedMode | None = None,
    screenshot: str | None = None,
    screenshot_note: Message | None = None,
    screenshot_detail: str | None = None,
    retry_after: str | None = None,
    item: JobItem | None = None,
    form: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The context of ``result.html`` for one REST answer: ``envelope`` is its JSON object (None
    for another body, then ``raw`` is shown), ``screenshot`` the ``data:`` URI of its image (or
    ``screenshot_note`` why it could not be read, with the API's English
    ``screenshot_detail``), ``retry_after`` the seconds of a 429, ``form`` the text fields of the
    form that was sent (a 422 is tied to its control by them, `rest_error_control`). An
    error is shown as the text of its code (``error_text``) with the API's English message and
    ``details`` below it."""
    envelope = envelope or {}
    data = envelope.get("data")
    data = data if isinstance(data, Mapping) else None
    error = envelope.get("error")
    envelope_json = json.dumps(envelope, indent=2, ensure_ascii=False)  # serialised once
    raw_json, raw_note = _raw_json(envelope_json) if envelope else (raw, None)
    context: dict[str, Any] = {
        "op": op,
        "http_status": http_status,
        "status": envelope.get("status"),
        "error": error if isinstance(error, Mapping) else None,
        "error_text": (
            error_text(error.get("code"), http_status, error.get("message"))
            if isinstance(error, Mapping)
            else None
        ),
        "details": error_details(error) if isinstance(error, Mapping) else [],
        "error_for": (
            rest_error_control(op, error.get("details"), form or {})
            if http_status == UNPROCESSABLE and isinstance(error, Mapping)
            else None
        ),
        "retry_after": retry_after,
        "raw_json": raw_json,
        "raw_note": raw_note,
        "curl": curl,
        "screenshot": screenshot,
        "screenshot_note": screenshot_note,
        "screenshot_detail": screenshot_detail,
        "job": None,
        "info": None,
        "data": None,
    }
    if data is None:
        return context
    if http_status == 202 and "status_url" in data:
        context["job"] = data
        query = [("id", str(data.get("id")))] + (
            [("mode", requested_mode)] if requested_mode else []
        )
        context["progress_url"] = f"{RUN_PREFIX}/progress?{urlencode(query)}"
        return context
    if op in ("info", "login"):
        context["info"] = data
        return context
    context["data"] = data
    context["download"] = _download(data)
    context["response_download"] = _response_download(envelope_json)
    context["response_too_large"] = context["response_download"] is None
    if op == "search":
        context.update(_search(data))
        return context
    context["page_type"] = _page_type(data)
    content = data.get("content")
    context["content_lang"] = _content_language(data.get("language"))
    if isinstance(content, str):
        context["shown_content"] = content[:SHOWN_MAX_CHARS]
        context["content_note"] = _content_note(content)
    markdown = (
        data.get("format") == "markdown"
        and isinstance(content, str)
        and 0 < len(content) <= SHOWN_MAX_CHARS
    )
    context["markdown"] = render_markdown(content) if markdown and content else None
    metadata = data.get("metadata")
    context["metadata"] = _metadata_rows(metadata) if isinstance(metadata, Mapping) else []
    context["structured"] = _structured(data)
    context["chunks"], context["chunks_note"] = _chunks(data)
    context["images"] = _images(data)
    compliance = data.get("compliance")
    context["compliance_mode"] = compliance.get("mode") if isinstance(compliance, Mapping) else None
    context["unblocked"] = data.get("unblocked") is True
    context["image_report"] = data.get("image_descriptions")
    context["links"] = _links(data)
    context["warnings"] = _warnings(data)
    typed = _typed_result(data)
    steps: list[TimelineStep] = []
    if typed is not None:
        steps = timeline(
            item,
            typed,
            status=str(envelope.get("status") or "") or None,
            error=_error_of(envelope),
            requested_mode=requested_mode,
        )
    context["steps"] = steps
    return context


def render_result(
    *,
    op: str,
    http_status: int,
    envelope: Mapping[str, Any] | None,
    raw: str = "",
    curl: str | None = None,
    requested_mode: RequestedMode | None = None,
    screenshot: str | None = None,
    screenshot_note: Message | None = None,
    screenshot_detail: str | None = None,
    retry_after: str | None = None,
    item: JobItem | None = None,
    form: Mapping[str, str] | None = None,
    language: Language = "en",
    extra: Mapping[str, Any] | None = None,
) -> str:
    """``result.html`` rendered in ``language`` with `result_context` of the other
    arguments, and ``extra`` (what an operation's view adds, such as a search's batch
    options)."""
    context = result_context(
        op=op,
        http_status=http_status,
        envelope=envelope,
        raw=raw,
        curl=curl,
        requested_mode=requested_mode,
        screenshot=screenshot,
        screenshot_note=screenshot_note,
        screenshot_detail=screenshot_detail,
        retry_after=retry_after,
        item=item,
        form=form,
    )
    return templates.get_template("result.html").render(
        {**language_context(language), **(extra or {}), **context}
    )
