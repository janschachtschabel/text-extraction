"""The UI's single operations (rulings P10-S14, P10-S15, P10-S17): the forms' REST bodies, the
result view (content, downloads, metadata, structured values, images, links, the timeline), its
escaping, the shown REST answers and the curl line."""

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from xml.etree.ElementTree import Element, SubElement

import lxml.html
import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from tests.fakes import ARTICLE, PAGE, FakeFetcher, fetched
from tests.test_extract_api import BrowserCase
from tests.ui.conftest import USER_KEY, run, running
from text_extraction.envelope import ErrorCode, ErrorInfo
from text_extraction.errors import ServiceError
from text_extraction.extract_models import ExtractResult
from text_extraction.job_models import ItemRun, JobItem
from text_extraction.ratelimit import RateLimiter
from text_extraction.structured.types import StructuredOptions
from text_extraction.ui import markdown, results
from text_extraction.ui.answers import screenshot_failure
from text_extraction.ui.forms import (
    OPERATIONS,
    UI_METADATA_SCHEMA,
    OptionsError,
    build_body,
)
from text_extraction.ui.i18n import Language, text_of, translate
from text_extraction.ui.markdown import render_markdown
from text_extraction.ui.results import render_result
from text_extraction.ui.texts import warning_text
from text_extraction.ui.timeline import TimelineStep, timeline

SCRIPT = "<script>alert(1)</script>"
BREAKOUT = '"><img src=x onerror=alert(1)>'
PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 120
LLM_KEY = "llm-key-raw-secret-0123456789"
TEXT = (
    "# Plants\n\n"
    + "Leaves turn light into sugar. " * 40
    + "\n\n## Roots\n\n"
    + ("Roots take up water from the soil. " * 40)
)
JSON_LD_PAGE = (
    """<!doctype html>
<html lang="en"><head><title>Plants</title>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Article", "headline": "How leaves work",
 "datePublished": "2026-01-02"}
</script></head>
<body><article><h1>How leaves work</h1><p>"""
    + ("Leaves turn light into sugar. " * 60)
    + """
</p></article></body></html>
"""
)


def fields(**values: str) -> dict[str, Any]:
    """An extract form as the page posts it by default (Markdown, metadata on, wait 25)."""
    form: dict[str, Any] = {"url": PAGE, "format": "markdown", "mode": "auto", "metadata": "on"}
    form["wait_seconds"] = "25"
    form.update(values)
    return form


def tree(html: str) -> Any:
    return lxml.html.fragment_fromstring(html, create_parent="div")


def texts(root: Any, xpath: str) -> list[str]:
    return [" ".join(node.text_content().split()) for node in root.xpath(xpath)]


def pairs(root: Any, dl_class: str) -> dict[str, str]:
    """The terms and descriptions of the definition list of ``dl_class``."""
    terms = texts(root, f"//dl[@class='{dl_class}']//dt")
    return dict(zip(terms, texts(root, f"//dl[@class='{dl_class}']//dd"), strict=True))


def raw_json(html: str) -> dict[str, Any]:
    """The REST answer the fragment shows in its "Raw JSON" block."""
    found = tree(html).xpath("//details[@class='raw']/pre")
    assert found, html
    parsed: dict[str, Any] = json.loads(found[0].text_content())
    return parsed


def sent_body(html: str) -> dict[str, Any]:
    """The JSON body of the fragment's curl line."""
    line = tree(html).xpath("//pre[@class='curl']")[0].text_content()
    start = line.index("-d '") + 4
    parsed: dict[str, Any] = json.loads(line[start : line.rindex("'")])
    return parsed


def result_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "url": PAGE,
        "final_url": PAGE,
        "upstream_status": 200,
        "content_type": "text/html",
        "mode_used": "fast",
        "attempts": 1,
        "language": "en",
        "word_count": 3,
        "title": "Title",
        "format": "markdown",
        "content": "Some text.",
        "quality": None,
        "timings": {"total_ms": 40, "compliance_ms": 3, "fetch_ms": 20, "convert_ms": 10},
        "compliance": {"mode": "enforce", "decision": "allowed", "robots": "allowed"},
        "metadata": None,
        "links": None,
        "fingerprint": None,
        "cache": "miss",
        "warnings": [],
    }
    data.update(overrides)
    return data


def rendered(data: dict[str, Any], *, status: str = "success", **kwargs: Any) -> str:
    envelope = {"status": status, "data": data, "trace_id": "t"}
    return render_result(op="extract", http_status=200, envelope=envelope, **kwargs)


# --- the forms' bodies ---------------------------------------------------------------------------


def test_operations_name_their_rest_routes() -> None:
    assert {name: (op.method, op.path) for name, op in OPERATIONS.items()} == {
        "login": ("GET", "/v1/info"),
        "info": ("GET", "/v1/info"),
        "extract": ("POST", "/v1/extract"),
        "file": ("POST", "/v1/extract/file"),
        "screenshot": ("POST", "/v1/screenshot"),
        "structured": ("POST", "/v1/structured"),
        "chunk": ("POST", "/v1/chunk"),
        "batch": ("POST", "/v1/batch"),
        "site-structure": ("POST", "/v1/site-structure"),
        "search": ("POST", "/v1/search"),
        "job": ("GET", "/v1/jobs/{job_id}"),
        "artifact": ("GET", "/v1/jobs/{job_id}/artifacts/{name}"),
        "cancel": ("DELETE", "/v1/jobs/{job_id}"),
        "keys": ("POST", "/v1/admin/keys"),
        "keys-list": ("GET", "/v1/admin/keys"),
        "keys-revoke": ("DELETE", "/v1/admin/keys/{name}"),
    }


@pytest.mark.parametrize(("choice", "suffix"), [("text", ".txt"), ("markdown", ".md")])
def test_format_choice_text_and_markdown(client: TestClient, choice: str, suffix: str) -> None:
    assert build_body("extract", fields(format=choice))["format"] == choice

    html = run(client, "extract", **fields(format=choice)).text

    assert sent_body(html)["format"] == choice
    assert raw_json(html)["data"]["format"] == choice
    links = tree(html).xpath("//a[@class='download']")
    assert [link.get("download") for link in links] == [f"result{suffix}"]
    href = links[0].get("href")
    media = "text/plain" if choice == "text" else "text/markdown"
    assert href.startswith(f"data:{media};charset=utf-8;base64,")
    content = raw_json(html)["data"]["content"]
    assert base64.b64decode(href.split(",", 1)[1]).decode() == content


def test_extract_body_from_the_form_fields() -> None:
    body = build_body("extract", fields(mode="fast", metadata=""))

    assert body == {
        "url": PAGE,
        "format": "markdown",
        "mode": "fast",
        "metadata": False,
        "wait_seconds": 25,
    }
    assert build_body("extract", {"url": PAGE})["metadata"] is False  # an unchecked box


def test_extract_screenshot_box_sends_screenshot() -> None:
    body = build_body("extract", fields(mode="auto", screenshot="on"))

    assert body["screenshot"] is True
    assert "screenshot_options" not in body


def test_extract_screenshot_ignored_in_fast_mode() -> None:
    # The API answers 422 for screenshot with mode fast, so the form sends nothing.
    assert "screenshot" not in build_body("extract", fields(mode="fast", screenshot="on"))


def test_extract_without_box_sends_no_screenshot() -> None:
    assert "screenshot" not in build_body("extract", fields())


def test_extract_result_shows_screenshot_in_a_fold() -> None:
    uri = "data:image/png;base64," + base64.b64encode(PNG).decode()
    root = tree(rendered(result_data(), screenshot=uri))

    assert root.xpath("//div[@class='card shot']") == []
    (fold,) = root.xpath("//details[contains(@class, 'fold')][.//img[@class='screenshot']]")
    assert fold.get("open") is None
    assert texts(fold, ".//summary") == [translate("en", "result.screenshot_title")]
    assert fold.xpath(".//img[@class='screenshot']")[0].get("src") == uri
    assert fold.xpath("preceding::dl[@class='facts']")

    envelope = {"status": "success", "data": result_data(), "trace_id": "t"}
    top = render_result(op="screenshot", http_status=200, envelope=envelope, screenshot=uri)
    assert len(tree(top).xpath("//div[@class='card shot']/img[@class='screenshot']")) == 1
    assert tree(top).xpath("//details[.//img[@class='screenshot']]") == []


def test_extract_screenshot_box_disabled_without_browser() -> None:
    def box(**settings: Any) -> Any:
        with running(auth_mode="none", **settings) as client:
            html = client.get("/ui?lang=en").text
        (found,) = tree(html).xpath("//form[@id='extract-form']//input[@name='screenshot']")
        return found, tree(html)

    found, root = box(browser_enabled=False)
    assert found.get("disabled") is not None
    (hint,) = root.xpath("//*[@id='extract-screenshot-fast-hint']")
    assert hint.get("hidden") is None
    assert texts(hint, ".") == [translate("en", "hint.screenshot_needs_browser")]
    assert found.get("aria-describedby").split() == [
        "extract-screenshot-hint",
        "extract-screenshot-fast-hint",
    ]

    found, root = box(browser_enabled=True)
    assert found.get("disabled") is None
    assert root.xpath("//*[@id='extract-screenshot-fast-hint']")[0].get("hidden") is not None
    # A hidden hint is not read out: ui.js names it while the mode is "fast".
    assert found.get("aria-describedby").split() == ["extract-screenshot-hint"]


def test_metadata_structured_checkbox() -> None:
    body = build_body("extract", fields(metadata_structured="on"))

    assert body["structured"] == {"strategy": "metadata", "schema": UI_METADATA_SCHEMA}
    StructuredOptions(**body["structured"])  # the REST model takes it
    assert set(UI_METADATA_SCHEMA["properties"]) == {
        "name",
        "headline",
        "description",
        "author",
        "datePublished",
        "dateModified",
        "license",
        "inLanguage",
        "keywords",
        "publisher",
        "educationalLevel",
        "learningResourceType",
        "isAccessibleForFree",
    }
    assert "structured" not in build_body("extract", fields())

    with running(FakeFetcher({PAGE: fetched(body=JSON_LD_PAGE)})) as client:
        html = run(client, "extract", **fields(metadata_structured="on")).text

    root = tree(html)
    values = dict(
        zip(
            texts(root, "//table[@class='values']//th[@scope='row']"),
            texts(root, "//table[@class='values']//td[@class='value']"),
            strict=True,
        )
    )
    assert values == {"headline": "How leaves work", "datePublished": "2026-01-02"}
    assert texts(root, "//table[@class='values']//td[@class='source']") == ["metadata"] * 2
    missing = set(texts(root, "//ul[@class='missing']/li"))
    assert missing == set(UI_METADATA_SCHEMA["properties"]) - {"headline", "datePublished"}


def test_describe_images_checkbox(client: TestClient) -> None:
    assert build_body("extract", fields(describe_images="on"))["describe_images"] == {
        "max_images": 5
    }
    assert build_body("extract", fields(describe_images="on", max_images="7"))[
        "describe_images"
    ] == {"max_images": 7}
    assert "describe_images" not in build_body("extract", fields(max_images="7"))
    with pytest.raises(OptionsError, match="max_images must be a whole number"):
        build_body("extract", fields(describe_images="on", max_images="many"))

    html = run(client, "extract", **fields(describe_images="on")).text

    root = tree(html)
    assert texts(root, "//*[@class='http-status']") == ["HTTP 400"]
    assert texts(root, "//*[@class='error-code']") == ["invalid_request"]
    assert raw_json(html)["error"]["message"] in html


def test_options_json_merged_and_invalid_json_message(client: TestClient) -> None:
    merged = build_body("extract", fields(options='{"links": true, "pii": "mask"}'))
    assert (merged["links"], merged["pii"], merged["url"]) == (True, "mask", PAGE)
    # A field left at its default yields to Options (html only through Options).
    assert build_body("extract", fields(options='{"format": "html"}'))["format"] == "html"
    assert build_body("extract", fields(options="  "))["url"] == PAGE

    for options, message in (
        ("{not json", "Options is not valid JSON."),
        ("[1, 2]", "Options must be a JSON object."),
        ('{"url": "https://other.example/"}', "url is given twice."),
        ('{"format": "html"}', "format is given twice."),  # with Text chosen
    ):
        form = fields(options=options, format="text")
        with pytest.raises(OptionsError) as raised:
            build_body("extract", form)
        assert str(raised.value) == message

        with capture_logs() as logs:
            html = run(client, "extract", **form).text
        assert texts(tree(html), "//*[@role='alert']") == [message]
        paths = [log["path"] for log in logs if log["event"] == "request"]
        assert paths == ["/ui/run/extract"]  # nothing forwarded


def test_inner_status_shown(client: TestClient) -> None:
    html = run(client, "extract", auth=False, **fields()).text
    root = tree(html)
    assert texts(root, "//*[@class='http-status']") == ["HTTP 401"]
    assert texts(root, "//*[@class='error-code']") == ["unauthorized"]

    html = run(client, "extract", **fields(options='{"mode2": 1, "cache": "maybe"}')).text
    root = tree(html)
    assert texts(root, "//*[@class='http-status']") == ["HTTP 422"]
    assert texts(root, "//*[@class='error-code']") == ["invalid_request"]
    details = texts(root, "//ul[@class='details']/li")
    assert len(details) == 2
    assert any(line.startswith("body.mode2:") for line in details)
    assert any(line.startswith("body.cache:") for line in details)


def test_file_upload_forwarded(client: TestClient) -> None:
    html = run(
        client,
        "file",
        files={"file": ("lesson.html", ARTICLE.encode(), "text/html")},
        format="text",
        metadata="on",
        wait_seconds="25",
        options='{"ocr": "never"}',
    ).text

    root = tree(html)
    assert texts(root, "//*[@class='http-status']") == ["HTTP 200"]
    data = raw_json(html)["data"]
    assert (data["mode_used"], data["format"], data["title"]) == (
        "upload",
        "text",
        "Photosynthesis explained",
    )
    assert texts(root, "//*[@class='title']") == ["Photosynthesis explained"]
    curl = root.xpath("//pre[@class='curl']")[0].text_content()
    assert "-F 'file=@lesson.html'" in curl
    assert "-F 'format=text'" in curl
    assert "-F 'ocr=never'" in curl


def test_chunk_text(client: TestClient) -> None:
    html = run(
        client,
        "chunk",
        text=TEXT,
        text_type="markdown",
        format="markdown",
        chunking='{"strategy": "recursive", "size": 300}',
        wait_seconds="25",
    ).text

    chunks = raw_json(html)["data"]["chunks"]
    assert len(chunks) > 1
    root = tree(html)
    assert len(root.xpath("//ol[@class='chunks']/li")) == len(chunks)
    assert sent_body(html)["text"] == TEXT
    assert "url" not in sent_body(html)

    with pytest.raises(OptionsError, match="Chunking is not valid JSON"):
        build_body("chunk", {"text": TEXT, "chunking": "{"})


def test_structured(client: TestClient) -> None:
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    structured = json.dumps({"strategy": "metadata", "schema": schema})

    html = run(
        client, "structured", url=PAGE, format="markdown", mode="auto", structured=structured
    ).text

    root = tree(html)
    assert texts(root, "//table[@class='values']//th[@scope='row']") == ["title"]
    assert texts(root, "//table[@class='values']//td[@class='value']") == [
        "Photosynthesis explained"
    ]
    assert sent_body(html)["structured"] == {"strategy": "metadata", "schema": schema}


def test_info(client: TestClient) -> None:
    html = run(client, "info").text

    root = tree(html)
    assert texts(root, "//*[@class='http-status']") == ["HTTP 200"]
    info = pairs(root, "info")
    assert info["Principal"] == "alice"
    assert info["Role"] == "user"
    curl = root.xpath("//pre[@class='curl']")[0].text_content()
    assert curl.startswith("curl -X GET 'http://testserver/v1/info'")


def test_screenshot_embeds_png() -> None:
    case = BrowserCase(ui_enabled=True)
    with TestClient(case.app) as client, case.worker(artifact=PNG):
        html = run(client, "screenshot", url=PAGE, full_page="on", wait_seconds="25").text

    root = tree(html)
    images = root.xpath("//img[@class='screenshot']")
    assert len(images) == 1
    expected = "data:image/png;base64," + base64.b64encode(PNG).decode()
    assert images[0].get("src") == expected
    assert sent_body(html) == {"url": PAGE, "full_page": True, "wait_seconds": 25}


def test_curl_line_hides_key(client: TestClient) -> None:
    html = run(client, "extract", headers={"X-LLM-Api-Key": LLM_KEY}, **fields()).text

    curl = tree(html).xpath("//pre[@class='curl']")[0].text_content()
    assert curl.startswith("curl -X POST 'http://testserver/v1/extract'")
    assert '-H "Authorization: Bearer $API_KEY"' in curl
    assert '-H "X-LLM-Api-Key: $LLM_API_KEY"' in curl
    assert USER_KEY not in html
    assert LLM_KEY not in html


# --- the result view -----------------------------------------------------------------------------


def test_result_shows_the_fields() -> None:
    data = result_data(
        title="Leaves",
        language="de",
        word_count=1234,
        metadata={
            "description": "About leaves.",
            "authors": ["Ada", "Ben"],
            "published": "2026-01-02",
            "canonical_url": "https://example.org/leaves",
            "license": {
                "id": "CC-BY-4.0",
                "url": "https://creativecommons.org/licenses/by/4.0/",
                "label": None,
                "source": "rel-license",
                "confidence": "high",
            },
            "lrmi": {"educationalLevel": ["primary"]},
            "images": [
                {"url": "https://example.org/a.png", "alt": "A leaf", "description": "Green"}
            ],
        },
        image_descriptions={"asked": 1, "described": 1, "skipped": 0, "failed": 0},
    )
    root = tree(rendered(data))

    assert texts(root, "//*[@class='title']") == ["Leaves"]
    facts = pairs(root, "facts")
    assert (facts["Language"], facts["Words"]) == ("de", "1234")
    meta = pairs(root, "meta")
    assert meta["Description"] == "About leaves."
    assert meta["Authors"] == "Ada, Ben"
    assert meta["Published"] == "2026-01-02"
    assert meta["Licence"].startswith("CC-BY-4.0")
    assert "educationalLevel" in meta["LRMI"]
    assert texts(root, "//table[@class='images']//td[@class='alt']") == ["A leaf"]
    assert texts(root, "//table[@class='images']//td[@class='description']") == ["Green"]
    report = texts(root, "//*[@class='image-report']")
    assert report == ["Descriptions: asked 1, described 1, skipped 0, failed 0"]
    form = root.xpath("//form[@class='previews']")[0]
    assert form.get("hx-post") == "/ui/run/images"
    assert [i.get("value") for i in form.xpath(".//input[@name='url']")] == [
        "https://example.org/a.png"
    ]
    assert [i.get("value") for i in form.xpath(".//input[@name='compliance']")] == ["enforce"]


def test_result_escapes_every_field() -> None:
    payloads = (SCRIPT, BREAKOUT)
    for payload in payloads:
        data = result_data(
            title=f"T {payload}",
            content=f"Text {payload}\n\n[x]({payload})",
            metadata={
                "description": f"D {payload}",
                "authors": [payload],
                "images": [
                    {
                        "url": f"https://example.org/a.png?{payload}",
                        "alt": f"A {payload}",
                        "description": f"V {payload}",
                    },
                ],
                "lrmi": {payload: payload},
            },
            structured={
                "values": {"headline": payload},
                "sources": {"headline": "metadata"},
                "missing": [payload],
            },
            warnings=[payload],
            links=[{"url": f"https://example.org/?{payload}", "text": payload, "kind": "internal"}],
        )
        html = rendered(data)
        assert payload not in html
        root = tree(html)
        assert root.xpath("//script") == []
        assert root.xpath("//*[@onerror]") == []
        assert [img for img in root.xpath("//img") if img.get("src") == "x"] == []
        # The text is still there, escaped.
        assert f"V {payload}" in texts(root, "//table[@class='images']//td[@class='description']")
        assert f"A {payload}" in texts(root, "//table[@class='images']//td[@class='alt']")
        assert texts(root, "//table[@class='values']//td[@class='value']") == [payload]


def test_result_escapes_a_real_page() -> None:
    page = f"""<!doctype html><html lang="en"><head><title>T {SCRIPT}</title>
<meta name="description" content="D {BREAKOUT.replace('"', "&quot;")}">
<script type="application/ld+json">{json.dumps({"@type": "Article", "headline": BREAKOUT})}</script>
</head><body><article><h1>Heading</h1>
<p>{"Leaves turn light into sugar. " * 40} &lt;script&gt;alert(1)&lt;/script&gt;</p>
<p><img src="/a.png" alt="A {BREAKOUT.replace('"', "&quot;")}"></p>
</article></body></html>"""
    with running(FakeFetcher({PAGE: fetched(body=page)})) as client:
        html = run(client, "extract", **fields(metadata_structured="on")).text

    data = raw_json(html)["data"]
    assert SCRIPT in data["content"].replace("\\", "")  # Markdown escapes the "<"
    assert BREAKOUT in data["metadata"]["description"]
    assert SCRIPT not in html
    assert BREAKOUT not in html
    root = tree(html)
    assert root.xpath("//script") == []
    assert root.xpath("//*[@onerror]") == []


def test_rendered_markdown_is_safe() -> None:
    html = str(
        render_markdown(
            f"{SCRIPT}\n\n[x](javascript:alert(1))\n\n![a](http://img.example/a.png)\n\n"
            "[ok](https://example.org/ok) and [rel](/relative) <https://auto.example/>"
        )
    )

    root = tree(html)
    assert root.xpath("//script") == []
    assert "&lt;script&gt;" in html
    assert root.xpath("//img") == []
    assert "a" in texts(root, "//p")
    links = [(a.get("href"), a.get("rel"), a.text_content()) for a in root.xpath("//a")]
    assert links == [
        ("https://example.org/ok", "noopener noreferrer", "ok"),
        ("https://auto.example/", "noopener noreferrer", "https://auto.example/"),
    ]
    assert "javascript:" not in "".join(a.get("href") for a in root.xpath("//a"))


def test_render_markdown_renders_tables() -> None:
    html = str(render_markdown("| Größe | Link |\n|---|---|\n| Länge | [x](javascript:alert(1)) |"))

    assert "<table>" in html
    assert "<th>Größe</th>" in html
    assert "<td>Länge</td>" in html
    assert "<a" not in html


UI_CSS: Final = Path(markdown.__file__).parent / "static" / "ui.css"


def test_table_alignment_is_a_class_not_a_style() -> None:
    """The UI's CSP (``style-src 'self'``) blocks a ``style`` attribute: alignment is a class
    that ui.css styles."""
    html = str(render_markdown("| a | b | c | d |\n|:--|:-:|--:|---|\n| 1 | 2 | 3 | 4 |"))

    root = tree(html)
    assert "style" not in html
    classes = ["align-left", "align-center", "align-right", None]
    assert [cell.get("class") for cell in root.xpath("//th")] == classes
    assert [cell.get("class") for cell in root.xpath("//td")] == classes
    css = UI_CSS.read_text(encoding="utf-8")
    for side in ("left", "center", "right"):
        assert f".align-{side}" in css
        assert f"text-align: {side}" in css


def test_double_dollar_latex_becomes_mathml() -> None:
    html = str(render_markdown("Es gilt $$\\frac{a}{b}$$ hier."))

    assert "<math" in html
    assert "<mfrac>" in html
    assert "$$" not in html
    assert "\\frac" not in html
    assert 'display="inline"' in html


def test_an_equation_alone_in_its_paragraph_is_a_block() -> None:
    html = str(render_markdown("$$x^2$$"))

    assert 'display="block"' in html
    assert "<msup>" in html


def test_latex_inside_math_is_not_markdown() -> None:
    html = str(render_markdown("$$a_1 * b_2 * c$$"))

    assert "<math" in html
    assert "<em>" not in html


def test_broken_latex_stays_readable() -> None:
    html = str(render_markdown("Vorher $$x^$$ <b>nachher</b>"))

    assert "<math" not in html
    assert "<code>x^</code>" in html
    assert "&lt;b&gt;nachher&lt;/b&gt;" in html


def test_broken_latex_is_escaped() -> None:
    html = str(render_markdown("$$<script>alert(1)</script> {$$"))

    assert "<math" not in html
    assert tree(html).xpath("//script") == []
    assert "<code>&lt;script&gt;alert(1)&lt;/script&gt; {</code>" in html


def test_text_inside_math_is_escaped() -> None:
    html = str(render_markdown("$$\\text{<b>fett</b> & <img src=x onerror=alert(1)>}$$"))

    root = tree(html)
    assert root.xpath("//math")
    assert root.xpath("//b | //img") == []
    assert "&lt;b&gt;fett&lt;/b&gt;\xa0&amp;\xa0&lt;img" in html  # \text keeps its spaces


def test_mathml_carries_no_links_or_handlers() -> None:
    html = str(render_markdown("$$\\href{javascript:alert(1)}{x}$$"))

    root = tree(html)
    attributes = [name.lower() for element in root.iter() for name in element.attrib]
    assert "href" not in html
    assert not [name for name in attributes if name.startswith("on") or "href" in name]
    assert "javascript" not in html


# The MathML presentation attributes latex2mathml 3.81.1 emits; nothing else may reach the page.
MATHML_ATTRIBUTES: Final = frozenset(
    {
        "accent", "accentunder", "columnalign", "columnlines", "columnspacing", "depth", "display",
        "displaystyle", "fence", "form", "height", "largeop", "linebreak", "linethickness",
        "lspace", "mathbackground", "mathcolor", "mathsize", "mathvariant", "maxsize", "minsize",
        "movablelimits", "notation", "rowalign", "rowlines", "rowspacing", "rspace",
        "scriptlevel", "separator", "stretchy", "symmetric", "voffset", "width", "xmlns",
    }
)  # fmt: skip
FORMULAS: Final = (
    r"\frac{a}{b}",
    r"\sqrt[3]{x}",
    r"\begin{pmatrix}a&b\\c&d\end{pmatrix}",
    r"f(x)=\begin{cases}1&x>0\\0&\text{sonst}\end{cases}",
    r"\begin{align}a&=b\\c&=d\end{align}",
    r"\binom{n}{k}",
    r"\overbrace{a+b}^{n}",
    r"\mathbb{R}",
    r"\cancel{x}",
    r"\boxed{x}",
    r"\xrightarrow{f}",
    r"\begin{array}{|c|l|}\hline a&b\end{array}",
    r"\fcolorbox{red}{blue}{x}",
    r"\colorbox{#ff0}{x}",
    r"\color{red}{x}",
    r"\hspace{2em}\rule{1em}{2pt}\raisebox{1pt}{x}",
    r"\sum_{i=1}^n \int_0^1 \lim_{x\to0} \left(x\right) \Big(",
    r"\class{x}{y}",
    r"\style{color:red}{y}",
    r"\href{https://example.org/}{y}",
)


def attributes_of(html: str) -> list[tuple[str, str]]:
    return [(name, value) for element in tree(html).iter() for name, value in element.items()]


def test_mathml_has_no_class_or_style() -> None:
    for latex in (r"\class{x}{y}", r"\style{color:red}{y}", r"\style{background:url(http://e)}{x}"):
        html = str(render_markdown(f"$${latex}$$"))

        assert "<math" in html, latex
        assert not [name for name, _ in attributes_of(html) if name in {"class", "style"}], latex
        assert "url(" not in html


@pytest.mark.parametrize("latex", FORMULAS)
def test_mathml_attributes_are_presentation_only(latex: str) -> None:
    html = str(render_markdown(f"$${latex}$$"))

    assert "<math" in html
    assert {name for name, _ in attributes_of(html)} <= MATHML_ATTRIBUTES


@pytest.mark.parametrize(
    ("latex", "kept"),
    [
        (r"\color{red}{x}", ("mathcolor", "red")),
        (r"\color{#FF0000}{x}", ("mathcolor", "#FF0000")),
        (r"\colorbox{#ff0}{x}", ("mathbackground", "#ff0")),
        (r"\color{url(http://e)}{x}", None),
        (r"\colorbox{red;x:y}{x}", None),
        (r"\color{#12}{x}", None),
    ],
)
def test_mathml_colours_are_plain(latex: str, kept: tuple[str, str] | None) -> None:
    html = str(render_markdown(f"$${latex}$$"))

    colours = [(n, v) for n, v in attributes_of(html) if n in {"mathcolor", "mathbackground"}]
    assert colours == ([kept] if kept else [])


def test_namespaced_mathml_attributes_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    def converted(latex: str, display: str = "inline") -> Element:
        math = Element("math", {"display": display, "xlink:href": "javascript:alert(1)"})
        xlink = "{http://www.w3.org/1999/xlink}href"
        mi = SubElement(math, "mi", {xlink: "javascript:alert(1)", "{urn:x}mathvariant": "x"})
        mi.text = latex
        return math

    monkeypatch.setattr(markdown, "convert_to_element", converted)
    html = str(render_markdown("$$y$$"))

    assert attributes_of(html) == [("display", "block")]
    assert "javascript" not in html
    assert "<mi>y</mi>" in html


def test_entities_written_in_latex_stay_text() -> None:
    html = str(render_markdown(r"$$\text{&lt;b&gt;}\alpha$$"))

    assert tree(html).xpath("//mtext")[0].text == "&lt;b&gt;"
    assert "\u03b1" in html  # latex2mathml's character reference becomes the character


@pytest.mark.parametrize(
    "latex", [r"\hspace{-500em}x", r"\kern-500em x", r"\mspace{-200mu}x", r"\hspace{ -5em}x"]
)
def test_negative_mathml_spaces_are_dropped(latex: str) -> None:
    html = str(render_markdown(f"$${latex}$$"))

    assert "<mspace" in html
    spaces = [(n, v) for n, v in attributes_of(html) if n in {"width", "lspace", "rspace"}]
    assert spaces == []


@pytest.mark.parametrize(
    "latex",
    [
        r"\rule{1pt}{100000em}",
        r"\rule{1pt}{51ex}",
        r"\rule{1pt}{801px}",
        r"\rule{1pt}{900pt}",
        r"\rule{1pt}{100000}",
        r"\rule{1pt}{-100000em}",
    ],
)
def test_huge_mathml_heights_are_dropped(latex: str) -> None:
    html = str(render_markdown(f"$${latex}$$"))

    assert "<mspace" in html
    assert [(n, v) for n, v in attributes_of(html) if n in {"height", "depth"}] == []


@pytest.mark.parametrize(
    ("latex", "kept"), [(r"\rule{1pt}{50em}", "50em"), (r"\rule{1pt}{800pt}", "800pt")]
)
def test_sane_mathml_heights_stay(latex: str, kept: str) -> None:
    html = str(render_markdown(f"$${latex}$$"))

    assert ("height", kept) in attributes_of(html)


def test_a_formula_is_bounded_in_height_by_the_css() -> None:
    css = UI_CSS.read_text(encoding="utf-8")
    rule = css[css.index(".reading .markdown math {") :]
    rule = rule[: rule.index("}")]

    assert "max-height: 20em;" in rule
    assert "overflow: auto;" in rule


def test_positive_mathml_spaces_stay() -> None:
    html = str(render_markdown(r"$$a\hspace{1em}b$$"))

    assert ("width", "1em") in attributes_of(html)


@pytest.mark.parametrize(
    ("reference", "text"),
    [
        ("&#1;", "&#1;"),
        ("&#x1F;", "&#x1F;"),
        ("&#127;", "&#127;"),
        ("&#x85;", "&#x85;"),
        ("&#159;", "&#159;"),
        ("&#9;", "\t"),
        ("&#10;", "\n"),
        ("&#13;", "\r"),
        ("&#160;", "\u00a0"),
    ],
)
def test_control_character_references_stay_text(reference: str, text: str) -> None:
    element = Element("math")
    SubElement(element, "mtext").text = reference

    markdown._clean(element)

    assert element[0].text == text


def test_single_dollars_stay_text() -> None:
    assert str(render_markdown("5 $ und 10 $")) == "<p>5 $ und 10 $</p>\n"


def test_strikethrough_renders() -> None:
    assert "<s>alt</s>" in str(render_markdown("~~alt~~ neu"))


def test_markdown_shown_rendered_and_as_source(client: TestClient) -> None:
    html = run(client, "extract", **fields()).text
    root = tree(html)
    assert root.xpath("//pre[@class='content']")
    assert root.xpath("//div[@class='markdown']//h1")

    html = run(client, "extract", **fields(format="text")).text
    assert tree(html).xpath("//div[@class='markdown']") == []


def test_links_only_http() -> None:
    data = result_data(
        links=[
            {"url": "https://example.org/a", "text": "A", "kind": "internal"},
            {"url": "http://example.org/b", "text": "B", "kind": "internal"},
            {"url": "javascript:alert(1)", "text": "C", "kind": "external"},
            {"url": "ftp://example.org/d", "text": "D", "kind": "file"},
            {"url": "data:text/html,<b>x</b>", "text": "E", "kind": "external"},
        ]
    )
    root = tree(rendered(data))

    anchors = root.xpath("//ul[@class='links']//a")
    assert [(a.get("href"), a.get("rel")) for a in anchors] == [
        ("https://example.org/a", "noopener noreferrer"),
        ("http://example.org/b", "noopener noreferrer"),
    ]
    assert len(root.xpath("//ul[@class='links']/li")) == 5
    assert all(
        (a.get("href") or "").startswith(
            ("http://", "https://", "data:text/", "data:application/json;")
        )
        for a in root.xpath("//a")
    )


def test_job_answer_is_shown() -> None:
    envelope = {
        "status": "success",
        "data": {
            "id": "job1",
            "kind": "extract",
            "state": "running",
            "total": 1,
            "status_url": "/v1/jobs/job1",
        },
    }
    root = tree(render_result(op="extract", http_status=202, envelope=envelope))

    assert texts(root, "//*[@class='http-status']") == ["HTTP 202"]
    assert texts(root, "//*[@class='job']") == ["Continues as job job1 (extract): /v1/jobs/job1"]


def test_figures_have_page_type_and_time() -> None:
    data = result_data(page_type={"type": "content", "signals": ["word_count"]})
    data["timings"]["total_ms"] = 1530
    root = tree(rendered(data))
    figures = pairs(root, "facts")
    assert (figures["Page type"], figures["Time"]) == ("Content", "1.53 s")
    german = pairs(tree(rendered(data, language="de")), "facts")
    assert (german["Seitentyp"], german["Zeit"]) == ("Inhalt", "1,53 s")


def test_figures_without_page_type_or_timings() -> None:
    data = result_data()
    del data["timings"]
    figures = pairs(tree(rendered(data)), "facts")
    assert "Page type" not in figures
    assert "Time" not in figures


def test_markdown_in_the_reading_card_and_source_folded(client: TestClient) -> None:
    root = tree(run(client, "extract", **fields()).text)
    (card,) = root.xpath("//section[contains(@class, 'reading')]")
    assert card.xpath("./div[@class='markdown']//h1")
    (source,) = card.xpath("./details[@class='source']")
    assert source.get("open") is None
    assert source.xpath("./pre[@class='content']")


def test_text_in_the_reading_card() -> None:
    root = tree(rendered(result_data(format="text")))
    (card,) = root.xpath("//section[contains(@class, 'reading')]")
    assert card.xpath("./pre[@class='content']")
    assert not card.xpath(".//details")


def test_what_happened_is_open_only_with_warnings() -> None:
    def opened(data: dict[str, Any]) -> list[bool]:
        found = tree(rendered(data)).xpath("//details[contains(@class, 'timeline-view')]")
        return [section.get("open") is not None for section in found]

    assert opened(result_data()) == [False]
    assert opened(result_data(warnings=["content_too_short"])) == [True]


def test_error_without_data_keeps_the_status_line() -> None:
    envelope = {"status": "failed", "error": {"code": "forbidden", "message": "No."}}
    root = tree(render_result(op="extract", http_status=403, envelope=envelope))
    assert texts(root, "//header[@class='answer']/span[@class='http-status']") == ["HTTP 403"]
    assert root.xpath("//header[@class='answer']/span[@data-value='failed']")
    assert root.xpath("//dl[@class='facts']") == []


def test_job_answer_has_no_figures() -> None:
    job = {"id": "j1", "kind": "extract", "status_url": "/v1/jobs/j1"}
    root = tree(render_result(op="extract", http_status=202, envelope={"data": job}))
    assert texts(root, "//header[@class='answer']/span[@class='http-status']") == ["HTTP 202"]
    assert root.xpath("//button[contains(@class, 'progress-button')]")
    assert root.xpath("//dl[@class='facts']") == []
    assert root.xpath("//div[contains(@class, 'toolbar')]") == []
    assert root.xpath("//a[contains(@class, 'download-response')]") == []


@pytest.mark.parametrize(("language", "fmt"), [("en", "markdown"), ("de", "text")])
def test_toolbar_has_copy_save_and_save_response(language: Language, fmt: str) -> None:
    envelope = {"status": "success", "data": result_data(format=fmt), "trace_id": "t"}
    root = tree(render_result(op="extract", http_status=200, envelope=envelope, language=language))
    (toolbar,) = root.xpath("//div[@class='toolbar']")
    (copy,) = toolbar.xpath("./button[@data-action='copy']")
    assert copy.get("hidden") is not None
    assert copy.get("type") == "button"
    key = "result.copy_markdown" if fmt == "markdown" else "result.copy_text"
    assert copy.text_content().strip() == translate(language, key)
    assert toolbar.xpath("./a[@class='download']")
    (saved,) = toolbar.xpath("./a[@class='download-response']")
    assert saved.get("download") == "response.json"
    head, encoded = saved.get("href").split(",", 1)
    assert head == "data:application/json;charset=utf-8;base64"
    assert json.loads(base64.b64decode(encoded)) == envelope


def test_save_response_is_left_out_when_too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(results, "DOWNLOAD_MAX_CHARS", 100)
    root = tree(rendered(result_data(content="x" * 200)))
    assert root.xpath("//a[@class='download-response']") == []
    assert texts(root, "//div[@class='toolbar']/p[@class='hint']") == [
        translate("en", "result.response_too_large")
    ]


# --- the timeline --------------------------------------------------------------------------------


def labels(steps: list[TimelineStep]) -> list[str]:
    return [step.label.text("en") for step in steps]


def english(step: TimelineStep) -> tuple[str, str, int | None]:
    """A step's label and detail in English, and its milliseconds."""
    return step.label.text("en"), str(text_of(step.detail, "en")), step.ms


def test_timeline_from_fields() -> None:
    fast = ExtractResult.model_validate(
        result_data(attempts=2, final_url=f"{PAGE}#moved", cache="hit", upstream_status=200)
    )
    steps = timeline(None, fast, status="success")
    assert labels(steps) == ["Compliance", "Fetch", "Convert", "Outcome"]
    assert english(steps[0]) == ("Compliance", "allowed (mode enforce, robots allowed)", 3)
    assert steps[1].ms == 20
    for part in ("2 attempts", "HTTP 200", "cache hit", f"final URL {PAGE}#moved"):
        assert part in english(steps[1])[1]
    assert english(steps[2]) == ("Convert", "text/html", 10)
    assert english(steps[3]) == ("Outcome", "success", 40)

    browser = ExtractResult.model_validate(
        result_data(
            mode_used="browser",
            unblocked=True,
            timings={
                "total_ms": 90,
                "compliance_ms": 1,
                "fetch_ms": 5,
                "convert_ms": 4,
                "render_ms": 70,
                "pii_ms": 3,
                "llm_ms": 6,
            },
            pii={"mode": "mask", "language": "en", "entities": {"PERSON": 2, "EMAIL_ADDRESS": 1}},
            document={
                "kind": "pdf",
                "converter": "docling",
                "pages": 9,
                "pages_converted": 9,
                "ocr": True,
            },
        )
    )
    error = ErrorInfo(code=ErrorCode.TIMEOUT, message="Too slow.", retryable=True)
    steps = timeline(None, browser, status="partial", error=error, requested_mode="auto")
    assert labels(steps) == ["Compliance", "Fetch", "Render", "Convert", "PII", "LLM", "Outcome"]
    assert english(steps[2]) == ("Render", "escalated from fast, unblock mode", 70)
    assert english(steps[3]) == ("Convert", "text/html, docling, 9 pages, OCR", 4)
    assert english(steps[4]) == ("PII", "3 entities (mask)", 3)
    assert english(steps[5]) == ("LLM", "", 6)
    assert english(steps[6]) == ("Outcome", "partial, timeout, retryable", 90)
    assert english(timeline(None, browser, requested_mode="browser")[2])[1] == "unblock mode"

    run = ItemRun(
        pool="browser", attempts=2, claimed_at=datetime(2026, 10, 30, 12, 0, 5, tzinfo=UTC)
    )
    item = JobItem(index=0, url=PAGE, state="done", result=None, run=run)
    steps = timeline(item, fast, status="success")
    assert english(steps[0]) == ("Claim", "browser pool, claim 2, 2026-10-30 12:00:05 UTC", None)

    html = rendered(result_data(warnings=["browser_unavailable", "no_such_warning_x"]))
    root = tree(html)
    warnings = texts(root, "//ul[@class='warnings']/li")
    assert warnings == [
        f"browser_unavailable: {warning_text('browser_unavailable', 'en')}",
        "no_such_warning_x",
    ]
    assert "browser" in (warning_text("browser_unavailable", "en") or "")
    assert warning_text("action_3_failed", "en") == "Browser action 3 failed."
    steps_html = texts(root, "//ol[@class='timeline']/li")
    assert steps_html[0].startswith("Compliance")
    assert steps_html[-1].startswith("Outcome")


# --- review fixes ---------------------------------------------------------------------------


def test_html_download_is_plain_text() -> None:
    root = tree(rendered(result_data(format="html", content=f"<p>{SCRIPT}</p>")))

    links = root.xpath("//a[@class='download']")
    assert [link.get("download") for link in links] == ["result.html"]
    assert links[0].get("href").startswith("data:text/plain;charset=utf-8;base64,")
    assert "data:text/html" not in rendered(result_data(format="html", content="<p>x</p>"))


def test_large_content_copies_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(results, "SHOWN_MAX_CHARS", 1_000)
    monkeypatch.setattr(results, "DOWNLOAD_MAX_CHARS", 5_000)
    content = "".join(f"line {index:05d}\n" for index in range(400))  # 4,400 characters
    chunks = [
        {
            "index": i,
            "text": content[i * 400 : (i + 1) * 400],
            "start": i * 400,
            "end": (i + 1) * 400,
            "headings": [],
        }
        for i in range(11)
    ]
    html = rendered(result_data(content=content, chunks=chunks))
    root = tree(html)

    shown = root.xpath("//pre[@class='content']")[0].text_content()
    assert shown == content[:1_000]
    notes = texts(root, "//*[@class='cut-note']")
    assert "Showing the first 1000 of 4400 characters; the download has all of them." in notes
    raw = root.xpath("//details[@class='raw']/pre")[0].text_content()
    assert len(raw) <= 1_000
    assert any(note.startswith("The raw JSON is cut at 1000 of ") for note in notes)
    href = root.xpath("//a[@download]")[0].get("href")
    assert base64.b64decode(href.split(",", 1)[1]).decode() == content  # the full copy
    assert len(root.xpath("//ol[@class='chunks']/li")) == 2  # 800 of the 1,000 characters
    assert "9 more chunks not shown; see the download." in notes
    assert root.xpath("//div[@class='markdown']") == []  # not rendered over the cap

    big = "x" * 6_000
    root = tree(rendered(result_data(content=big)))
    href = root.xpath("//a[@download]")[0].get("href")
    assert base64.b64decode(href.split(",", 1)[1]).decode() == big[:5_000]
    assert (
        "The download is cut at 5000 of 6000 characters; the curl command reads all of it."
        in texts(root, "//*[@class='cut-note']")
    )


def test_a_screenshot_counts_one_hit() -> None:
    # M5: one call a minute is enough: the read of the artifact is part of the screenshot call.
    case = BrowserCase(ui_enabled=True, rate_limit_per_minute=1)
    with TestClient(case.app) as client, case.worker(artifact=PNG):
        html = run(client, "screenshot", url=PAGE, full_page="on", wait_seconds="25").text

    assert len(tree(html).xpath("//img[@class='screenshot']")) == 1


def test_screenshot_read_failure_is_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    async def gone(*_: object) -> bytes:
        raise ServiceError(ErrorCode.NOT_FOUND, "File not found.", 404)

    monkeypatch.setattr("text_extraction.ui.answers.read_artifact", gone)
    case = BrowserCase(ui_enabled=True)
    with TestClient(case.app) as client, case.worker(artifact=PNG):
        html = run(client, "screenshot", url=PAGE, full_page="on", wait_seconds="25").text

    root = tree(html)
    assert root.xpath("//img[@class='screenshot']") == []
    notes = texts(root, "//*[@class='screenshot-note']")
    assert notes == [
        "The screenshot could not be read: HTTP 404 " + translate("en", "error.not_found")
    ]
    # The API's own English message below it (P12-S5).
    details = texts(
        root,
        "//*[@class='screenshot-note']/following-sibling::div[@class='api-detail'][1]"
        "/p[@class='error-message']",
    )
    assert len(details) == 1
    assert details[0]


def test_screenshot_failure_names_the_status_once() -> None:
    """A known code: its text after the status; an unknown one: "The service answered HTTP
    <status>." once, never "HTTP 502 The service answered HTTP 502."."""
    known = {"error": {"code": "not_found", "message": "Job not found."}}
    unknown = {"error": {"code": "something_new", "message": "Bad gateway."}}

    note, detail = screenshot_failure(known, 404)
    assert text_of(note, "en") == (
        "The screenshot could not be read: HTTP 404 " + translate("en", "error.not_found")
    )
    assert detail == "Job not found."
    note, detail = screenshot_failure(unknown, 502)
    assert text_of(note, "en") == (
        "The screenshot could not be read: The service answered HTTP 502."
    )
    assert str(text_of(note, "de")).count("502") == 1
    assert detail == "Bad gateway."
    note, detail = screenshot_failure(None, 500)
    assert str(text_of(note, "en")).count("500") == 1
    assert detail is None


def test_refusal_shows_when_to_retry() -> None:
    with running(rate_limit_per_minute=1) as client:
        # A fixed clock: two calls on either side of a minute boundary fall into two windows.
        client.app.state.rate_limiter = RateLimiter(  # type: ignore[attr-defined]
            client.app.state.valkey,  # type: ignore[attr-defined]
            1,
            clock=lambda: 6_000_030.0,
        )
        run(client, "images", url=["https://example.org/a.png"], alt=["a"])
        html = run(client, "images", url=["https://example.org/a.png"], alt=["a"]).text

    root = tree(html)
    assert texts(root, "//*[@class='error-code']") == ["rate_limited"]
    assert texts(root, "//*[@class='retry-after']")[0].startswith("Retry after ")


# A Markdown text of about 1.5 MB: over Starlette's default field size of 1 MiB.
LONG_TEXT: Final = "\n\n".join(
    f"## Part {n}\n\n" + "Leaves turn light into sugar. " * 50 for n in range(1000)
)


@pytest.mark.parametrize("encoding", ["multipart", "urlencoded"])
def test_chunk_text_over_one_mib(client: TestClient, encoding: str) -> None:
    """A text up to the REST limit of ``POST /v1/chunk`` goes through the Chunk tab, posted as
    the tab posts it (multipart) and urlencoded (ruling R-P10-F2)."""
    assert len(LONG_TEXT.encode()) > 1_500_000
    form: dict[str, Any] = {"text_type": "markdown", "format": "markdown"}
    form["chunking"] = '{"strategy": "recursive", "size": 8000}'
    if encoding == "multipart":  # a field part without a file name, as the browser sends it
        answer = run(client, "chunk", files={"text": (None, LONG_TEXT.encode())}, **form)
    else:
        answer = run(client, "chunk", text=LONG_TEXT, **form)

    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("text/html")
    root = tree(answer.text)
    assert texts(root, "//*[@class='http-status']") == ["HTTP 200"]
    # 200 chunks of about 7,600 characters: the fragment shows the first ones.
    assert "174 more chunks not shown; see the download." in texts(root, "//p[@class='cut-note']")


def test_chunk_tab_posts_multipart() -> None:
    """The Chunk tab posts its text unencoded, so a text takes no more bytes than it has."""
    with running(auth_mode="none") as open_client:
        root = lxml.html.fromstring(open_client.get("/ui").text)
    (form,) = root.xpath("//form[@hx-post='/ui/run/chunk']")
    assert form.get("hx-encoding") == "multipart/form-data"


@pytest.mark.parametrize(
    ("op", "content_type", "body", "cause"),
    [
        ("chunk", "multipart/form-data", b"text=x", "Missing boundary in multipart."),
        (
            "file",
            "multipart/form-data; boundary=b",
            b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\nx\r\n'
            b'--b\r\nContent-Disposition: form-data; name="file"; filename="b.txt"\r\n\r\ny\r\n'
            b"--b--\r\n",
            "Too many files. Maximum number of files is 1.",
        ),
    ],
    ids=["malformed", "files"],
)
def test_a_form_that_cannot_be_read_is_a_fragment(
    client: TestClient, op: str, content_type: str, body: bytes, cause: str
) -> None:
    answer = client.post(
        f"/ui/run/{op}",
        content=body,
        headers={
            "HX-Request": "true",
            "Authorization": f"Bearer {USER_KEY}",
            "Content-Type": content_type,
        },
    )

    assert answer.status_code == 200
    assert texts(tree(answer.text), "//div[@class='error']/p") == [
        f"The form could not be read: {cause}"
    ]


def test_metadata_row_per_place() -> None:
    places = [
        {
            "kind": "Event",
            "name": "Stadtbibliothek",
            "street": "Domplatz 1",
            "postal_code": "99084",
            "locality": "Erfurt",
            "country": "DE",
            "latitude": 50.98,
            "longitude": 11.03,
        },
        {"kind": "meta", "region": "DE-TH"},
    ]
    data = result_data(metadata={"places": places})
    german = tree(rendered(data, language="de"))
    assert texts(german, "//dl[@class='meta']//dt") == ["Ort", "Ort"]
    assert texts(german, "//dl[@class='meta']//dd") == [
        "Stadtbibliothek, Domplatz 1, 99084 Erfurt, DE, 50.98, 11.03",
        "DE-TH",
    ]
    assert texts(tree(rendered(data)), "//dl[@class='meta']//dt") == ["Place", "Place"]
