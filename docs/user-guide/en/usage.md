# Usage

Deutsch: [Nutzung](../de/usage.md)

This page explains what every request has in common: the API key, the answer (the result
envelope), the choice between waiting for the answer and a job, and the browser fallback. Then it
covers files, audio and video, personal data and image descriptions, and the playground.
[Parameters](parameters.md) lists every field of each request body. The examples use
`http://localhost:8080` (Docker Compose) and a key in the shell variable `KEY`.

## API keys

Every request sends an API key of the service as `Authorization: Bearer <key>`. An admin creates
keys in the playground's "Access" tab (or through `/v1/admin/keys`, below); the operator can also
list them in `API_KEYS` (or `API_KEYS_FILE`), each with a name, a role and the SHA-256 of the
key, never the key itself. For that, one command prints a new key with its entry, ready to paste;
[API keys: show, create, enter](installation.md#api-keys-show-create-enter) shows where the entry
goes:

```bash
docker compose run --rm -T init text-extraction-init --new-key anna --role user
```

By hand, with `openssl` and `sha256sum` (Linux, macOS, Git Bash on Windows):

```bash
KEY=$(openssl rand -hex 32)                       # the key you send
printf %s "$KEY" | sha256sum | cut -d' ' -f1      # the sha256 for API_KEYS
```

A key has the role `user` or `admin`. Admins may also choose `compliance: ignore` (and with it
maximum extraction), use XPath selectors and the `evaluate` action, and read every job; a user reads
only their own jobs. A missing or wrong key answers 401 `unauthorized`, and a request that the role
may not make 403 `forbidden`. An XPath selector with a user key is the exception: like any other
invalid field it answers 422 `invalid_request`. A body that is not sent as JSON
(`Content-Type: application/json`) answers 415 `invalid_request`. Each key has a rate limit
(`RATE_LIMIT_PER_MINUTE`); over it a request answers 429 `rate_limited` with `Retry-After`. A
503 that is worth retrying (the service's state store is briefly away) carries `Retry-After: 5`.

With `AUTH_MODE=none` the service needs no key and every caller is an admin. Use it on your own
machine only.

Your own keys for an LLM or a speech recognition endpoint go into the headers `X-LLM-Api-Key` and
`X-ASR-Api-Key`. They win over the operator's `LLM_API_KEY` and `ASR_EXTERNAL_API_KEY` and are
never stored with a result.

### Manage keys through the API

Admins manage keys without a console (the playground's "Access" tab uses the same functions).
Every answer is the result envelope with `Cache-Control: no-store`; a user key gets 403 `forbidden`.
There is no MCP tool for it, on purpose: an agent should not create keys.

| Route | What it does |
| --- | --- |
| `GET /v1/admin/keys` | Lists the keys: `name`, `role`, `source` (`config` for `API_KEYS`, `managed` for created ones), `rate_limit_per_minute`, `created_at`, `created_by`, `last_used_at` and `shadowed` (a managed key whose name is also in `API_KEYS` and so does not work). Never a hash or a key. |
| `POST /v1/admin/keys` | Creates a key from `name` (letters, digits, `.`, `_`, `-`, at most 64; not `admin`, not a name from `API_KEYS`), `role` (`user` default, or `admin`) and `rate_limit_per_minute` (optional). Answers 201 with the key's fields and `key`: the raw key, shown only in this answer. |
| `DELETE /v1/admin/keys/{name}` | Revokes a created key: `data` is `{name, revoked: true}`. |

A new or revoked key applies at once on the instance that answered and within
`API_KEYS_REFRESH_SECONDS` (default 5) on the others. Errors: 422 `invalid_request` for a bad or
reserved name, or for the name of a key revoked less than `JOB_TTL_SECONDS` ago (its detail has
`type: name_revoked`: jobs belong to the key's name, so the name waits until they expire), 409 `conflict` for a taken name, when `API_KEYS_MANAGED_MAX` keys exist, or when you
revoke a key of `API_KEYS` (remove it there), 404 `not_found` for an unknown name, and 503
`internal_error` (retryable) while Valkey is unavailable. `API_KEYS_MANAGED_ENABLED=false` removes
the routes.

```bash
curl -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"name":"anna","role":"user"}' http://localhost:8080/v1/admin/keys
```

## The result envelope

Every answer has the same shape, the result envelope:

```json
{
  "status": "success",
  "data": {
    "url": "https://example.org/",
    "final_url": "https://example.org/",
    "upstream_status": 200,
    "mode_used": "fast",
    "title": "Example Domain",
    "content": "# Example Domain\n\nThis domain is for use in illustrative examples ...",
    "timings": {"total_ms": 412, "compliance_ms": 35, "fetch_ms": 210, "convert_ms": 18, "render_ms": 0},
    "warnings": []
  },
  "error": null,
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"
}
```

- `status` is `success`, `partial` (the content is there, but something is missing, such as
  `content_too_short`) or `failed`.
- `error` explains a `partial` or `failed` answer: `error.code` is a fixed code such as
  `target_http_error` or `blocked_by_robots`, `error.message` is an English text, and
  `error.retryable` says whether the same request may succeed later.
- `data.upstream_status` is the HTTP status of the page, `data.mode_used` is `fast`, `browser` or
  `upload`, and `data.timings` gives the time of each step in milliseconds. A job item that
  failed through a fault of the service before any step ran has `mode_used` and
  `upstream_status` null, no content and zero timings.
- `data.warnings` names what did not go as asked, although a result is returned, such as
  `browser_unavailable`, or `charset_mismatch` for a page declared UTF-8 whose bytes are not
  (it is read as Windows-1252 then).

When the target fails (the site answers 404, refuses the service or is down), the API still
answers HTTP 200, with `status: failed`. A 4xx is a problem of your request (a bad field, the key,
the rate limit); a 5xx is a fault of the service.

## Sync and jobs

By default a request answers when its work is done. Work that takes longer becomes a job: send
`wait_seconds`, and when the work still runs after that many seconds, the answer is 202 with the
job's id and `status_url`.

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/", "wait_seconds": 10}
```

```bash
curl -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://example.org/", "wait_seconds": 10}' http://localhost:8080/v1/extract
# 202 {"status": "success", "data": {"id": "<job id>", "kind": "extract", "state": "running",
#  "total": 1, "status_url": "/v1/jobs/<job id>"}, ...}
curl -H "Authorization: Bearer $KEY" http://localhost:8080/v1/jobs/<job id>
```

Some work is always a job: a batch, a site structure, a transcription, and a request that waits
longer for the NLP or LLM worker than `PII_SYNC_WAIT_SECONDS` or `LLM_SYNC_WAIT_SECONDS`. An
upload waits 25 s by default. A job's `state` goes from `queued` to `running` to `completed`, and
`progress` counts its items by status. A job is kept for `JOB_TTL_SECONDS` (24 h), and only its
owner (or an admin) can read it. With `JOBS_ENABLED=false` there are no jobs: `wait_seconds` is
ignored, and batches, site structures and the job routes answer 400 `invalid_request`.

### Batch

`POST /v1/batch` queues many URLs as one job (at most `BATCH_MAX_URLS`, 1,000 by default) and
answers 202 with its id. The extract workers process the items fairly between API keys and
between hosts, within the per-host outbound limits. Read the results page by page (`offset`,
`limit` up to 500):

<!-- request: POST /v1/batch -->
```json
{"urls": ["https://example.org/", "https://example.com/"], "format": "markdown"}
```

```bash
curl -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"urls": ["https://example.org/", "https://example.com/"], "format": "markdown"}' \
  http://localhost:8080/v1/batch
# {"status": "success", "data": {"id": "<job id>", "kind": "batch", "state": "queued", "total": 2,
#  "status_url": "/v1/jobs/<job id>"}, ...}
curl -H "Authorization: Bearer $KEY" "http://localhost:8080/v1/jobs/<job id>?offset=0&limit=100"
```

Every URL gets its own result envelope in `items`, a failed one too. Each item also shows `run`,
its last claim by a worker (`pool`, `attempts`, `claimed_at`; null while it waits): `attempts`
above 1 means that the item runs again after a lost lease or a deferral.

`view=summary` (`/v1/jobs/<job id>?view=summary&limit=500`) shows each item without `content`,
`quality`, `metadata`, `links`, `fingerprint`, `structured`, `chunks`, `image_descriptions` and
`server_errors`, without the `signals` of its page type and the entities of a `pii` report, and a
site item without its `links` and its sitemap's `entries` and `children`: status, title, word
count, page type, warnings and the site's role, depth and parent stay. It
suits an overview of a large batch or site job; without `view` (or with `view=full`) the items
are whole.

`GET /v1/info` names the service and the key, and lists what the key can use (`features`:
`jobs`, `browser`, `screenshots`, `unblock`, `media`, `ocr`, `pii`, `transcribe`, `llm`,
`llm_needs_key`, `semantic_chunking`, `describe_images`, `site_structure`, `compliance_choice`,
`compliance_default`, `search`) and the `limits` (`batch_max_urls`, `site_max_depth`,
`site_max_pages`, `document_max_bytes`, `media_upload_max_bytes`, `request_max_body_bytes`,
`rate_limit_per_minute`, `search_max_results`).

### Cancel a job

`DELETE /v1/jobs/{id}` cancels a job (its owner or an admin). It deletes the job with its
results and files at once and frees its place in `BATCH_MAX_OPEN_PER_CLIENT`. Items that still
wait are dropped; items in flight finish without being stored.

## Browser fallback

Some pages need JavaScript. With browser mode on (`BROWSER_ENABLED=true`; Docker Compose switches
it on), the browser worker renders them in Chromium. `mode` chooses the browser fallback:

| `mode` | In the playground | What happens |
| --- | --- | --- |
| `auto` | when the page needs it | HTTP first; the browser when the page needs it (a JavaScript shell, a challenge, a soft 404, or a page with a script whose text is too short). The default. |
| `fast` | never | HTTP only. |
| `browser` | always | Always the browser. |

`data.mode_used` says which mode produced the answer. When no browser worker takes the page
within `BROWSER_QUEUE_WAIT_SECONDS` (10 s), `auto` keeps the HTTP result with the warning
`browser_unavailable`, and `browser` fails with `timeout` (retryable). While browser mode is off,
`browser`, `POST /v1/screenshot` and `auto` with `actions`, `cookies`, `headers` or `screenshot`
answer 400, and `auto` without them never uses the browser.

`actions` (at most 20), `cookies` and `headers` (sent only to the requested site) work with `auto`
and `browser`, not with `fast` and not in batches; the OpenAPI spec at `/docs` lists the actions.

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/app", "mode": "browser", "actions": [{"type": "accept_cookies"}, {"type": "click", "selector": "button.more"}]}
```

### Screenshots

A screenshot is an image of the page as the browser shows it. By default it is a PNG of the whole
page in a window of 1920×1080 (`full_page: false`: the first screen only). `POST /v1/screenshot`
answers with the page's data and a reference to the file, which you download from the job that
holds it:

<!-- request: POST /v1/screenshot -->
```json
{"url": "https://example.org/", "full_page": true}
```

```bash
curl -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://example.org/"}' http://localhost:8080/v1/screenshot
# {"status": "success", "data": {"screenshot": {"url": "/v1/jobs/<job id>/artifacts/screenshot.png",
#  "content_type": "image/png", "width": 1920, "height": 2758, ...}, ...}, ...}
curl -H "Authorization: Bearer $KEY" -o page.png \
  http://localhost:8080/v1/jobs/<job id>/artifacts/screenshot.png
```

Four fields change the image. `viewport` is the browser window, `{"width": 320 to 3840,
"height": 240 to 2160}`; a narrow window gets the page's mobile layout. `format` is `png`, `jpeg`
or `webp`, and `quality` (1 to 100, default 80) is for `jpeg` and `webp` only. `width` scales the
image down to that many pixels and keeps its aspect ratio; it is at most the window's width, and
an image is never scaled up. A preview image for social media, 600 px wide:

<!-- request: POST /v1/screenshot -->
```json
{"url": "https://example.org/", "full_page": false, "viewport": {"width": 1200, "height": 630}, "format": "webp", "width": 600}
```

`data.screenshot` names the file (`screenshot.png`, `screenshot.jpg` or `screenshot.webp`), its
`content_type`, `width` and `height`. A whole page is cut at `SCREENSHOT_MAX_HEIGHT_PX` (16,384 px)
with the warning `screenshot_clipped`. A window wider than 1920 px is cut sooner, so that an image
never holds more pixels than a 1920 px wide one. WebP cannot hold more than 16,383 px a side, so a
`webp` image taller than that (after `width` has scaled it) loses its bottom rows, with the same
warning.

`POST /v1/extract` takes `"screenshot": true` as well, and the same four fields in
`screenshot_options`. The file is kept for `ARTIFACT_TTL_SECONDS` (one hour), and only its owner
(or an admin) can fetch it.

The **Screenshot** tab of the playground offers ready-made captures under "Capture": "The whole
page, 1920 px wide (PNG)" (the default), "First screen, 1920 x 1080 (PNG)", "Social preview,
1200 x 630 (WebP)", "Thumbnail, 400 px wide (WebP)" (a first screen of 1280×800, scaled down) and
"Phone, 390 px wide, the whole page (PNG)". "Custom: set the fields below" reads the fields of
"Custom capture": window width and height, image format, quality, image width and "The whole
page".

### Maximum extraction

By default the service respects a site's rules: robots.txt and the EU TDM opt-out are checked as
the operator set them up (`COMPLIANCE_DEFAULT`). Maximum extraction is for sites that allowed
extraction by contract. An admin sends `"compliance": "ignore"`, and where the operator switched
on `BROWSER_UNBLOCK_ENABLED`, the page loads in a stealth Chrome that waits for bot challenges to
clear. With `mode: auto` it also falls back to the browser when the page refuses (HTTP 403, 429
or 503) or gives too little text, and `data.unblocked` is true. It solves no image captchas, uses
no paid service and rotates no IP address; the per-host limits and a host's pause after a 429 or
503 still apply. Where you can, ask the site owner for an allowlist rule instead: a secret header
that you send with `headers`, or an exemption for the service's egress IP.
[Site rules](site-rules.md) has the details.

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/partner-page", "compliance": "ignore"}
```

## Files, media and personal data

### Documents and uploads

PDFs, Word, PowerPoint and Excel files (DOCX, PPTX, XLSX, XLS), EPUBs, CSVs and SVG graphics (their text elements) convert like pages:
`POST /v1/extract` with their URL, or `POST /v1/batch`. The bytes decide what a file is before its
`Content-Type` does (a PDF served as `application/octet-stream` or as `text/html`, as a
`download.php` often does, is still a PDF; binary data declared `text/html` answers
`unsupported_content_type`). To convert a file
you have, upload it to `POST /v1/extract/file` as `multipart/form-data` (at most
`DOCUMENT_MAX_BYTES`, 20 MB):

```bash
curl -H "Authorization: Bearer $KEY" -F file=@report.pdf -F format=markdown \
  http://localhost:8080/v1/extract/file
# {"status": "success", "data": {"mode_used": "upload", "url": null, "content": "# ...",
#  "document": {"kind": "pdf", "converter": "markitdown", "pages": 12, "pages_converted": 12,
#  "ocr": false, "file_name": "report.pdf"}, ...}, ...}
```

The form also takes `metadata`, `ocr` (`auto`, `never` or `always`) and `wait_seconds` (25 by
default: an upload that takes longer answers 202 with a job). PDFs keep their first
`DOCUMENT_MAX_PAGES` (100) pages, with the warning `pages_truncated`. With the Docling worker,
scans and images (PNG, JPEG, TIFF, WebP, BMP) are read with OCR and OpenDocument files (ODT, ODS,
ODP) are converted too; without it a scan answers its text layer with the warning
`ocr_unavailable`, and images and OpenDocument files answer `unsupported_content_type`.

A page with little text of its own (fewer than `ATTACHMENTS_BELOW_WORDS`, 100 words), such as a
worksheet overview, often offers its material as a download. The service then reads up to
`ATTACHMENTS_MAX` (2) of the documents it links to (PDF, Word, PowerPoint, Excel, EPUB, CSV, SVG) and
appends their text under a heading with each one's name, with the warning `attachment_read`. An
attachment that cannot be read (blocked by robots.txt, refused, too large, out of time) adds the
warning `attachment_failed` and leaves the page as it was. The attachments are fetched with the
same checks and limits as the page. With `"compliance": "report"`, what the checks found for an
appended attachment (or for the one video of a page with `"transcribe": true`) shows in the
page's `compliance` block. An image that only links to its own file page (a figure in a wiki
article) is no attachment.

A solution that a page hides behind a button (serlo's "Lösungsvorschlag", a `<details>` element or
a toggle that controls its panel through `aria-controls`) is part of the text: the content is
already in the page's HTML, so it is kept instead of dropped as hidden. Only real toggles count;
other hidden elements stay out.

A page of the edu-sharing repository (`/edu-sharing/components/render/<node id>`) is an Angular
shell without text of its own. The service reads the node through the repository's public REST
metadata API instead and follows the node's file on the same host like an attachment (a document,
an SVG, or, with `"transcribe": true`, an audio or video file). Licence, description, keywords and
the canonical link of the node go into the metadata. In such an answer `final_url` is the REST
metadata URL, while `url` and `metadata.canonical_url` name the page you sent. If the repository
does not answer, the page is read as before.

### Audio and video

A video URL of YouTube, Vimeo or the Mediatheken of ARD, ZDF, arte and 3sat answers with the
video's subtitles (manual ones first, then the platform's automatic captions), its title,
description, duration and licence. The page itself is not fetched:

<!-- request: POST /v1/extract -->
```json
{"url": "https://www.youtube.com/watch?v=<id>", "languages": ["de"]}
```

A video without subtitles answers its details only (`"transcript_source": "metadata_only"`,
`status: partial`, `error.code: no_transcript_available`); so does a video whose platform refused
the service (warning `subtitles_blocked`: YouTube blocks many data-centre IPs). With browser mode
on, a YouTube video whose subtitles the service could not read (warning `subtitles_blocked` or
`subtitles_failed`) gets a second try in the browser in `auto` mode without `transcribe`: where
YouTube offers its new transcript view, the answer is that transcript
(`"transcript_source": "transcript_panel"`, `"mode_used": "browser"`); otherwise it is the
details with the warning `transcript_panel_unavailable`. An HTML page whose `<video>` or `<audio>`
has a `<track>` gets that text after its own, under `## Transcript`, and `data.media.embeds` lists
the players a page embeds, for you to extract one by one.

A transcript (subtitles, the transcript view or a transcription) is all that the media says, so
a short one is a `success`: `QUALITY_MIN_WORDS` does not apply to it, and only a transcript
without any word is no result.

With the ASR worker, `"transcribe": true` transcribes a video without subtitles or an audio or
video file URL. A video with subtitles still answers at once; a transcription is always a job,
answered 202 at once. An uploaded audio or video file is always transcribed (the bytes decide), up
to `MEDIA_UPLOAD_MAX_BYTES` (25 MB; larger media by URL):

```bash
curl -H "Authorization: Bearer $KEY" -F file=@lecture.mp3 http://localhost:8080/v1/extract/file
# 202 {"status": "success", "data": {"id": "<job id>", "kind": "file", ...,
#  "status_url": "/v1/jobs/<job id>"}, ...}
```

A page with little text of its own (fewer than `TRANSCRIBE_EMBED_BELOW_WORDS`, 300 words) whose only
media is one video or audio player gets that media's subtitles or transcription after its own
text with `"transcribe": true`, as if you had sent the media's URL.

A transcription runs at about real time on 4 CPU threads (media up to 2 hours). With
`ASR_BACKEND=openai` the worker sends the audio to an OpenAI-compatible endpoint instead
(`ASR_EXTERNAL_BASE_URL`).

### Personal data (PII)

`pii` finds personal data in the result and handles it, in German and English text: the content
and the free-text fields (title, authors, description, link texts, ...). `pii` is a mode, or an
object with `entities`, `language` and `score_threshold`. By default persons and contact or
payment data are found (`PERSON`, `EMAIL_ADDRESS`, `PHONE_NUMBER`, `IBAN_CODE`, `CREDIT_CARD`,
`IP_ADDRESS`); `LOCATION`, `ORGANIZATION` and `URL` only when you name them.

| Mode | An entity becomes |
| --- | --- |
| `mask` | `[PERSON]`, `[EMAIL_ADDRESS]`, ... |
| `redact` | `[REDACTED]` |
| `hash` | `[PERSON:3f9a1c7d02be]`: a keyed hash, equal for equal values |
| `annotate` | the text stays; `data.pii.items` lists type, field, offsets, score and text (Markdown and text only, not `format: html`) |

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/team", "pii": {"mode": "annotate", "entities": ["PERSON", "ORGANIZATION"]}}
```

A batch and an upload take `pii` the same way (an upload as the form field `-F pii=redact`). A
result is never answered unprocessed: when PII handling cannot run, the answer is `failed` with
`error.code: pii_failed` (retryable) and none of the text. `hash` is keyed with `PII_HASH_KEY`:
set, the same value has the same hash in every result; unset, only within one result. `pii`
cannot be combined with `screenshot`. Names are found by a statistical model, so a few are missed
and a few words are taken for names.

### Image descriptions

`describe_images` asks the LLM for a short description of each image of the page, for a search
index and for people who cannot see it. It needs `metadata` (on by default): the descriptions go
on the entries of `metadata.images` (cover images first), at most `max_images` of them (default 5,
at most 20). `content` stays the page text. An uploaded PNG, JPEG or WebP is described too, and
its description is appended to `content`.

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/natur/wasserkreislauf", "describe_images": {"max_images": 3}}
```

The images are fetched the way pages are: through the service's checks and per-host limits, with
the service's user agent and never your cookies or headers. An image that is not fetched, too
large (`LLM_VISION_MAX_IMAGE_BYTES`) or not described keeps `description: null`, with the warning
`image_not_described`. `describe_images` cannot be combined with `pii` (422): no unmasked image
goes to the LLM.

## The playground

With `UI_ENABLED=true` (Docker Compose switches it on) the service serves a playground at
`/ui` (local: http://localhost:8080/ui). Log in with an API key of the service, and optionally
your LLM and ASR keys. The page keeps the keys in the browser tab only (`sessionStorage`, gone
when the tab closes; "Log out" clears them) and sends them as request headers, never as a cookie.
Under `AUTH_MODE=none` the playground opens at once, under a banner: anyone who can reach the
service can use it. For a shared deployment keep `UI_ENABLED=false` or `AUTH_MODE=api_key`.

The playground speaks English and German. The language switch ("Deutsch", "English") is at the
top of every page; the choice stays in the browser. Each tab starts with a short intro and a
"Help (user guide)" link to this guide, which opens in a new tab, and each field has a hint.

The page has a white header with the name, the language switch and the tabs. Below it the
settings are on the left and the result on the right; on a narrow screen (a phone) they stack,
settings first. In the settings, "Advanced" is a closed section; it holds "Options (JSON)" and, where
the form has it, "Wait seconds before it becomes a job". A form error in a field inside it opens the section and puts the cursor on the
field.

Every form runs one REST call, with the same checks and rate limit as any client. The result
starts with a status line (the status, "maximum extraction (unblocked)" for a page opened in unblock mode, and the HTTP
status), then a toolbar, a card of figures (URL, language, words, mode used, page type, time) and
the content in a white reading card. A Markdown result shows its tables, strikethrough and
`$$…$$` formulas rendered. Until a result arrives, the result area shows an empty card. The
settings are a card of their own. The "Screenshot" tab shows its picture as a card on top;
under "Extract" the screenshot (when one was taken) is a closed section. Metadata, links,
images, removed server error messages and "What happened" are closed sections ("What happened" opens by itself when there are warnings); for Markdown the source is
under "Show source". "Raw JSON" is the whole envelope and "As curl" the request as a `curl`
command (with `$API_KEY` in place of your key). The toolbar offers "Copy Markdown" (for text
output "Copy text"), which copies the shown text and appears only where the browser allows
clipboard access (HTTPS or localhost), a download of the content, and "Save response (JSON)",
which saves the whole envelope. An answer too large for the download says so and points to the
`curl` command. The tabs:

- **Extract**: a URL as Markdown or text, with metadata, structured metadata (schema.org and
  LRMI fields such as licence, author and educational level) and image descriptions. The result
  shows the content, the metadata, the images, the links and a timeline of what happened.
- **File**, **Screenshot**, **Structured**, **Chunk** and **Info**: the other single calls, with
  the same result view; the "Options (JSON)" box under "Advanced" takes any further field of the
  REST body. **Extract**, **File** and **Batch** have "Optional features" (OCR, personal data,
  and for Extract and Batch "Transcribe"); **Structured** has a "Strategy" select and **Chunk** a
  "Method" select, which set the strategy of their JSON object. The LLM choices (strategy LLM,
  method semantic, "Describe images") are disabled while the LLM is off, and say when the service
  has no LLM key of its own, so that you enter yours.
- **Batch**: URLs, one per line. **Batch file**: a CSV or JSON file of URLs, checked on the
  server first, with a preview before "Start batch".
- **Site structure**: starts a crawl and shows its tree at once, by host and path, growing while
  it runs, with the job's state and "Cancel" in the tree's head and the single fetches in a fold
  under it; a checkbox per page and per section, and "Extract selected" starts batches of the
  checked URLs.

Every other job started from the playground shows its state, a progress bar and its items,
refreshes every 3 s until it is completed, and has a "Cancel" button.

### Site rules in the playground

The forms of a URL have the choice "Site rules" with three steps:

- "Respect the site's rules" sends `compliance: enforce`.
- "Check and report only" sends `compliance: report`: the checks run and are reported.
- "Checks off (contract partners)" sends `compliance: ignore`. It is for sites that allowed
  extraction by contract (see [Site rules](site-rules.md)).

The operator's default (`COMPLIANCE_DEFAULT`) is preselected, marked "(default)" and sends nothing.
Admins see all three steps; other keys see "Respect the site's rules" and "Check and report only"
while `COMPLIANCE_ALLOW_OVERRIDE` is on (and "Checks off" only when it is the default), and
without override there is no choice. With `AUTH_MODE=none` every visitor counts as an admin.
"Checks off" works without unblock mode; with unblock mode on (`BROWSER_ENABLED` and
`BROWSER_UNBLOCK_ENABLED`) it is maximum extraction. The "Browser fallback" field sets `mode`:
"when the page needs it" (`auto`), "never" (`fast`) or "always" (`browser`). With maximum
extraction, "never" stays with HTTP: the page never reaches the browser.
