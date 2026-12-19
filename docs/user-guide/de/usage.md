# Nutzung

English: [Usage](../en/usage.md)

Diese Seite erklärt, was alle Anfragen gemeinsam haben: den API-Schlüssel, die Antwort (das
Ergebnis-Envelope), die Wahl zwischen dem Warten auf die Antwort und einem Job und den
Browser-Fallback. Danach geht es um Dateien, Audio und Video, personenbezogene Daten,
Bildbeschreibungen und die Spielwiese. [Parameter](parameters.md) listet jedes Feld jedes
Anfrage-Bodys. Die Beispiele verwenden `http://localhost:8080` (Docker Compose) und einen
Schlüssel in der Shell-Variable `KEY`.

## API-Schlüssel

Jede Anfrage sendet einen API-Schlüssel des Dienstes als `Authorization: Bearer <key>`. Ein Admin
erstellt Schlüssel im Reiter „Zugänge“ der Spielwiese (oder über `/v1/admin/keys`, unten); der
Betreiber kann sie auch in `API_KEYS` (oder `API_KEYS_FILE`) listen, jeden mit einem Namen, einer
Rolle und dem SHA-256 des Schlüssels, nie dem Schlüssel selbst. Dafür gibt ein Befehl einen neuen
Schlüssel mit seinem Eintrag zum Einfügen aus;
[API-Schlüssel: anzeigen, erzeugen, eintragen](installation.md#api-schlüssel-anzeigen-erzeugen-eintragen) zeigt, wohin der Eintrag
gehört:

```bash
docker compose run --rm -T init text-extraction-init --new-key anna --role user
```

Von Hand, mit `openssl` und `sha256sum` (Linux, macOS, Git Bash unter Windows):

```bash
KEY=$(openssl rand -hex 32)                       # the key you send
printf %s "$KEY" | sha256sum | cut -d' ' -f1      # the sha256 for API_KEYS
```

Ein Schlüssel hat die Rolle `user` oder `admin`. Admins dürfen außerdem `compliance: ignore` wählen
(und damit die maximale Extraktion), XPath-Selektoren und die Aktion `evaluate` verwenden und jeden
Job lesen; ein Nutzer liest nur seine eigenen Jobs. Bei einem fehlenden oder falschen Schlüssel
antwortet der Dienst mit 401 `unauthorized`, bei einer Anfrage, die die Rolle nicht stellen darf,
mit 403 `forbidden`. Ausnahme ist ein XPath-Selektor mit einem Nutzerschlüssel: Darauf antwortet
der Dienst wie bei jedem anderen ungültigen Feld mit 422 `invalid_request`. Ein Body, der nicht als
JSON gesendet wird (`Content-Type: application/json`), ergibt 415 `invalid_request`. Jeder
Schlüssel hat ein Ratenlimit (`RATE_LIMIT_PER_MINUTE`); darüber antwortet eine Anfrage mit 429
`rate_limited` und `Retry-After`. Ein 503, bei dem sich ein neuer Versuch lohnt (der Zustandsspeicher
des Dienstes ist kurz weg), trägt `Retry-After: 5`.

Mit `AUTH_MODE=none` braucht der Dienst keinen Schlüssel, und jeder Aufrufer ist Admin. Verwenden
Sie das nur auf Ihrem eigenen Rechner.

Ihre eigenen Schlüssel für einen LLM- oder Spracherkennungs-Endpunkt gehören in die Header
`X-LLM-Api-Key` und `X-ASR-Api-Key`. Diese Header haben Vorrang vor `LLM_API_KEY` und
`ASR_EXTERNAL_API_KEY` des Betreibers und werden nie mit einem Ergebnis gespeichert.

### Schlüssel über die API verwalten

Admins verwalten Schlüssel ohne Konsole (der Reiter „Zugänge“ der Spielwiese nutzt dieselben
Funktionen). Jede Antwort ist der Ergebnis-Umschlag mit `Cache-Control: no-store`; ein
User-Schlüssel bekommt 403 `forbidden`. Ein MCP-Tool dafür gibt es absichtlich nicht: Ein Agent
soll keine Schlüssel erstellen.

| Route | Was sie tut |
| --- | --- |
| `GET /v1/admin/keys` | Listet die Schlüssel: `name`, `role`, `source` (`config` für `API_KEYS`, `managed` für erstellte), `rate_limit_per_minute`, `created_at`, `created_by`, `last_used_at` und `shadowed` (ein verwalteter Schlüssel, dessen Name auch in `API_KEYS` steht und der deshalb nicht funktioniert). Nie ein Hash oder ein Schlüssel. |
| `POST /v1/admin/keys` | Erstellt einen Schlüssel aus `name` (Buchstaben, Ziffern, `.`, `_`, `-`, höchstens 64; nicht `admin`, kein Name aus `API_KEYS`), `role` (`user` als Standard, oder `admin`) und `rate_limit_per_minute` (wahlweise). Antwortet 201 mit den Feldern des Schlüssels und `key`: dem Klartext-Schlüssel, der nur in dieser Antwort steht. |
| `DELETE /v1/admin/keys/{name}` | Widerruft einen erstellten Schlüssel: `data` ist `{name, revoked: true}`. |

Ein neuer oder widerrufener Schlüssel gilt sofort auf der Instanz, die geantwortet hat, und
innerhalb von `API_KEYS_REFRESH_SECONDS` (Standard 5) auf den anderen. Fehler: 422
`invalid_request` bei einem falschen oder reservierten Namen oder beim Namen eines Schlüssels, der
vor weniger als `JOB_TTL_SECONDS` widerrufen wurde (sein Detail hat `type: name_revoked`: Jobs
gehören zum Namen des Schlüssels, darum wartet der Name, bis sie ablaufen), 409 `conflict` bei einem vergebenen
Namen, wenn schon `API_KEYS_MANAGED_MAX` Schlüssel existieren oder wenn Sie einen Schlüssel aus
`API_KEYS` widerrufen (entfernen Sie ihn dort), 404 `not_found` bei einem unbekannten Namen und
503 `internal_error` (wiederholbar), solange Valkey nicht erreichbar ist.
`API_KEYS_MANAGED_ENABLED=false` entfernt die Routen.

```bash
curl -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"name":"anna","role":"user"}' http://localhost:8080/v1/admin/keys
```

## Das Ergebnis-Envelope

Jede Antwort hat dieselbe Form, das Ergebnis-Envelope:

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

- `status` ist `success`, `partial` (der Inhalt ist da, aber etwas fehlt, etwa
  `content_too_short`) oder `failed`.
- `error` erklärt eine Antwort `partial` oder `failed`: `error.code` ist ein fester Code wie
  `target_http_error` oder `blocked_by_robots`, `error.message` ein englischer Text, und
  `error.retryable` sagt, ob dieselbe Anfrage später gelingen kann.
- `data.upstream_status` ist der HTTP-Status der Seite, `data.mode_used` ist `fast`, `browser` oder
  `upload`, und `data.timings` gibt die Zeit jedes Schritts in Millisekunden an. Ein Job-Eintrag,
  der durch einen Fehler des Dienstes scheiterte, bevor ein Schritt lief, hat `mode_used` und
  `upstream_status` null, keinen Inhalt und Zeiten von 0.
- `data.warnings` nennt, was nicht wie gewünscht lief, obwohl ein Ergebnis vorliegt, etwa
  `browser_unavailable`, oder `charset_mismatch` für eine als UTF-8 deklarierte Seite, deren
  Bytes es nicht sind (sie wird dann als Windows-1252 gelesen).

Wenn das Ziel scheitert (die Website antwortet mit 404, lehnt den Dienst ab oder ist nicht
erreichbar), antwortet die API trotzdem mit HTTP 200, mit `status: failed`. Ein 4xx ist ein Problem
Ihrer Anfrage (ein falsches Feld, der Schlüssel, das Ratenlimit); ein 5xx ist ein Fehler des
Dienstes.

## Synchron und Jobs

Standardmäßig antwortet eine Anfrage, wenn ihre Arbeit fertig ist. Arbeit, die länger dauert, wird
zu einem Job: Senden Sie `wait_seconds`, und läuft die Arbeit nach so vielen Sekunden noch, ist die
Antwort 202 mit der ID des Jobs und `status_url`.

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

Manche Arbeit ist immer ein Job: ein Batch, eine Website-Struktur, eine Transkription und eine
Anfrage, die länger als `PII_SYNC_WAIT_SECONDS` oder `LLM_SYNC_WAIT_SECONDS` auf den NLP- oder
LLM-Worker wartet. Ein Upload wartet standardmäßig 25 s. Der `state` eines Jobs geht von `queued`
über `running` zu `completed`, und `progress` zählt seine Einträge nach Status. Ein Job wird
`JOB_TTL_SECONDS` (24 h) aufbewahrt, und nur sein Eigentümer (oder ein Admin) kann ihn lesen. Mit
`JOBS_ENABLED=false` gibt es keine Jobs: `wait_seconds` wird ignoriert, und Batches,
Website-Strukturen und die Job-Routen antworten mit 400 `invalid_request`.

### Batch

`POST /v1/batch` reiht viele URLs als einen Job ein (höchstens `BATCH_MAX_URLS`, standardmäßig
1.000) und antwortet mit 202 und seiner ID. Die Extract-Worker bearbeiten die Einträge fair
zwischen API-Schlüsseln und zwischen Hosts, in den Grenzen pro Host. Lesen Sie die Ergebnisse Seite
für Seite (`offset`, `limit` bis 500):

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

Jede URL bekommt ihr eigenes Ergebnis-Envelope in `items`, auch eine fehlgeschlagene. Jeder Eintrag
zeigt außerdem `run`, seine letzte Zuteilung an einen Worker (`pool`, `attempts`, `claimed_at`;
null, solange er wartet): `attempts` über 1 heißt, dass der Eintrag nach einem verlorenen Lease oder
einer Zurückstellung erneut läuft.

`view=summary` (`/v1/jobs/<job id>?view=summary&limit=500`) zeigt jeden Eintrag ohne `content`,
`quality`, `metadata`, `links`, `fingerprint`, `structured`, `chunks`, `image_descriptions` und
`server_errors`, ohne die `signals` seines Seitentyps und die Fundstellen eines `pii`-Berichts,
und einen Website-Eintrag ohne seine `links` und die `entries` und `children` seiner Sitemap: Status, Titel, Wortzahl, Seitentyp, Warnungen sowie Rolle, Tiefe und Elternteil in
der Website bleiben. Das eignet sich für einen Überblick über einen großen Batch- oder
Website-Job; ohne `view` (oder mit `view=full`) sind die Einträge vollständig.

`GET /v1/info` nennt Dienst und Schlüssel und listet, was der Schlüssel nutzen kann (`features`:
`jobs`, `browser`, `screenshots`, `unblock`, `media`, `ocr`, `pii`, `transcribe`, `llm`,
`llm_needs_key`, `semantic_chunking`, `describe_images`, `site_structure`, `compliance_choice`,
`compliance_default`, `search`), sowie die Grenzen (`limits`: `batch_max_urls`, `site_max_depth`,
`site_max_pages`, `document_max_bytes`, `media_upload_max_bytes`, `request_max_body_bytes`,
`rate_limit_per_minute`, `search_max_results`).

### Einen Job abbrechen

`DELETE /v1/jobs/{id}` bricht einen Job ab (sein Eigentümer oder ein Admin). Es löscht den Job mit
seinen Ergebnissen und Dateien sofort und gibt seinen Platz in `BATCH_MAX_OPEN_PER_CLIENT` frei.
Einträge, die noch warten, entfallen; laufende Einträge werden fertig, aber nicht gespeichert.

## Browser-Fallback

Manche Seiten brauchen JavaScript. Mit eingeschaltetem Browser-Modus (`BROWSER_ENABLED=true`; Docker
Compose schaltet ihn ein) rendert der Browser-Worker sie in Chromium. `mode` wählt den
Browser-Fallback:

| `mode` | In der Spielwiese | Was passiert |
| --- | --- | --- |
| `auto` | wenn die Seite ihn braucht | Erst HTTP; der Browser, wenn die Seite ihn braucht (eine JavaScript-Hülle, eine Bot-Prüfung, ein Soft-404 oder eine Seite mit Skript, deren Text zu kurz ist). Der Standard. |
| `fast` | nie | Nur HTTP. |
| `browser` | immer | Immer der Browser. |

`data.mode_used` sagt, welcher Modus die Antwort erzeugt hat. Übernimmt kein Browser-Worker die
Seite innerhalb von `BROWSER_QUEUE_WAIT_SECONDS` (10 s), behält `auto` das HTTP-Ergebnis mit der
Warnung `browser_unavailable`, und `browser` schlägt mit `timeout` fehl (wiederholbar). Solange der
Browser-Modus aus ist, antworten `browser`, `POST /v1/screenshot` und `auto` mit `actions`,
`cookies`, `headers` oder `screenshot` mit 400, und `auto` ohne sie nutzt den Browser nie.

`actions` (höchstens 20), `cookies` und `headers` (nur an die angefragte Website gesendet)
funktionieren mit `auto` und `browser`, nicht mit `fast` und nicht in Batches; die OpenAPI-Spec
unter `/docs` listet die Aktionen.

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/app", "mode": "browser", "actions": [{"type": "accept_cookies"}, {"type": "click", "selector": "button.more"}]}
```

### Screenshots

Ein Screenshot ist ein Bild der Seite, wie der Browser sie zeigt. Standardmäßig ist er ein PNG der
ganzen Seite in einem Fenster von 1920×1080 (`full_page: false`: nur der erste Bildschirm).
`POST /v1/screenshot` antwortet mit den Daten der Seite und einem Verweis auf die Datei, die Sie
aus dem Job laden, der sie hält:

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

Vier Felder ändern das Bild. `viewport` ist das Browserfenster, `{"width": 320 bis 3840,
"height": 240 bis 2160}`; ein schmales Fenster zeigt die mobile Ansicht der Seite. `format` ist
`png`, `jpeg` oder `webp`, und `quality` (1 bis 100, Standard 80) gilt nur für `jpeg` und `webp`.
`width` verkleinert das Bild auf so viele Pixel und behält sein Seitenverhältnis; der Wert ist
höchstens die Fensterbreite, und ein Bild wird nie vergrößert. Ein Vorschaubild für soziale
Medien, 600 px breit:

<!-- request: POST /v1/screenshot -->
```json
{"url": "https://example.org/", "full_page": false, "viewport": {"width": 1200, "height": 630}, "format": "webp", "width": 600}
```

`data.screenshot` nennt die Datei (`screenshot.png`, `screenshot.jpg` oder `screenshot.webp`),
ihren `content_type`, ihre `width` und ihre `height`. Eine ganze Seite wird bei
`SCREENSHOT_MAX_HEIGHT_PX` (16.384 px) abgeschnitten, mit der Warnung `screenshot_clipped`. Ein
Fenster, das breiter als 1920 px ist, wird früher abgeschnitten, damit ein Bild nie mehr Pixel hat
als eines von 1920 px Breite. WebP fasst höchstens 16.383 px je Kante, darum verliert ein
`webp`-Bild, das (nach dem Verkleinern mit `width`) höher ist, seine unteren Zeilen, mit derselben
Warnung.

`POST /v1/extract` nimmt `"screenshot": true` ebenfalls, und dieselben vier Felder in
`screenshot_options`. Die Datei wird `ARTIFACT_TTL_SECONDS` (eine Stunde) aufbewahrt, und nur ihr
Eigentümer (oder ein Admin) kann sie abrufen.

Der Tab **Screenshot** der Spielwiese bietet unter „Aufnahme“ fertige Aufnahmen an: „Die ganze
Seite, 1920 px breit (PNG)“ (der Standard), „Erster Bildschirm, 1920 x 1080 (PNG)“,
„Social-Vorschau, 1200 x 630 (WebP)“, „Vorschaubild, 400 px breit (WebP)“ (ein erster Bildschirm
von 1280×800, verkleinert) und „Smartphone, 390 px breit, die ganze Seite (PNG)“. „Eigene Werte:
die Felder darunter setzen“ liest die Felder von „Eigene Aufnahme“: Fensterbreite und -höhe,
Bildformat, Qualität, Bildbreite und „Die ganze Seite“.

### Maximale Extraktion

Standardmäßig beachtet der Dienst die Regeln einer Website: robots.txt und der TDM-Nutzungsvorbehalt
der EU werden so geprüft, wie der Betreiber es eingerichtet hat (`COMPLIANCE_DEFAULT`). Die maximale
Extraktion ist für Websites, die die Extraktion vertraglich erlaubt haben. Ein Admin sendet
`"compliance": "ignore"`, und wo der Betreiber `BROWSER_UNBLOCK_ENABLED` eingeschaltet hat, wird die
Seite in einem getarnten Chrome geladen, der wartet, bis Bot-Prüfungen durchlaufen sind. Mit
`mode: auto` fällt die maximale Extraktion außerdem auf den Browser zurück, wenn die Seite ablehnt
(HTTP 403, 429 oder 503) oder zu wenig Text liefert, und `data.unblocked` ist true. Die maximale
Extraktion löst keine Bild-Captchas, nutzt keinen bezahlten Dienst und wechselt keine IP-Adressen;
die Grenzen pro Host und die Pause eines Hosts nach einem 429 oder 503 gelten weiter. Wo es geht,
bitten Sie den Inhaber der Website besser um eine Freigaberegel: einen geheimen Header, den Sie mit
`headers` senden, oder eine Ausnahme für die ausgehende IP des Dienstes. Die Einzelheiten stehen
unter [Website-Regeln](site-rules.md).

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/partner-page", "compliance": "ignore"}
```

## Dateien, Medien und personenbezogene Daten

### Dokumente und Uploads

PDFs, Word-, PowerPoint- und Excel-Dateien (DOCX, PPTX, XLSX, XLS), EPUBs, CSVs und SVG-Grafiken (ihre Textelemente) werden wie
Seiten umgewandelt: `POST /v1/extract` mit ihrer URL oder `POST /v1/batch`. Die Bytes entscheiden
vor dem `Content-Type`, was eine Datei ist (ein PDF, das als `application/octet-stream` oder, wie
oft bei einem `download.php`, als `text/html` ausgeliefert wird, bleibt ein PDF; als `text/html`
deklarierte Binärdaten ergeben `unsupported_content_type`). Um eine Datei umzuwandeln, die Sie haben, laden Sie sie als
`multipart/form-data` an `POST /v1/extract/file` hoch (höchstens `DOCUMENT_MAX_BYTES`, 20 MB):

```bash
curl -H "Authorization: Bearer $KEY" -F file=@report.pdf -F format=markdown \
  http://localhost:8080/v1/extract/file
# {"status": "success", "data": {"mode_used": "upload", "url": null, "content": "# ...",
#  "document": {"kind": "pdf", "converter": "markitdown", "pages": 12, "pages_converted": 12,
#  "ocr": false, "file_name": "report.pdf"}, ...}, ...}
```

Das Formular nimmt außerdem `metadata`, `ocr` (`auto`, `never` oder `always`) und `wait_seconds`
(standardmäßig 25: Ein Upload, der länger dauert, antwortet mit 202 und einem Job). PDFs behalten
ihre ersten `DOCUMENT_MAX_PAGES` (100) Seiten, mit der Warnung `pages_truncated`. Mit dem
Docling-Worker werden Scans und Bilder (PNG, JPEG, TIFF, WebP, BMP) mit OCR gelesen und
OpenDocument-Dateien (ODT, ODS, ODP) ebenfalls umgewandelt; ohne ihn liefert ein Scan nur seine
Textebene, mit der Warnung `ocr_unavailable`, und Bilder und OpenDocument-Dateien ergeben
`unsupported_content_type`.

Eine Seite mit wenig eigenem Text (weniger als `ATTACHMENTS_BELOW_WORDS`, 100 Wörter), etwa die
Übersicht eines Arbeitsblatts, bietet ihr Material oft als Download an. Der Dienst liest dann bis
zu `ATTACHMENTS_MAX` (2) der verlinkten Dokumente (PDF, Word, PowerPoint, Excel, EPUB, CSV, SVG) und
hängt ihren Text jeweils unter einer Überschrift mit ihrem Namen an, mit der Warnung
`attachment_read`. Ein Anhang, der sich nicht lesen lässt (durch robots.txt gesperrt, abgelehnt,
zu groß, keine Zeit mehr), ergibt die Warnung `attachment_failed` und lässt die Seite, wie sie
war. Die Anhänge werden mit denselben Prüfungen und Grenzen geholt wie die Seite. Mit
`"compliance": "report"` steht, was die Prüfungen bei einem angehängten Anhang (oder beim einen
Video einer Seite mit `"transcribe": true`) gefunden haben, im `compliance`-Block der Seite. Ein
Bild, das nur auf seine eigene Dateiseite verlinkt (eine Abbildung in einem Wiki-Artikel), ist
kein Anhang.

Eine Lösung, die eine Seite hinter einer Schaltfläche versteckt (der „Lösungsvorschlag“ von
serlo, ein `<details>`-Element oder ein Schalter, der sein Panel über `aria-controls` steuert),
gehört zum Text: Der Inhalt steht schon im HTML der Seite und bleibt erhalten, statt als versteckt
verworfen zu werden. Nur echte Schalter zählen; andere versteckte Elemente bleiben draußen.

Eine Seite des edu-sharing-Repositories (`/edu-sharing/components/render/<Knoten-ID>`) ist eine
Angular-Hülle ohne eigenen Text. Der Dienst liest den Knoten stattdessen über die öffentliche
REST-Metadaten-API des Repositories und folgt der Datei des Knotens auf demselben Host wie einem
Anhang (ein Dokument, eine SVG oder, mit `"transcribe": true`, eine Audio- oder Videodatei).
Lizenz, Beschreibung, Schlagwörter und der kanonische Link des Knotens kommen in die Metadaten. In
einer solchen Antwort ist `final_url` die URL der REST-Metadaten, während `url` und
`metadata.canonical_url` die gesendete Seite nennen. Antwortet das Repository nicht, wird die Seite
wie bisher gelesen.

### Audio und Video

Für eine Video-URL von YouTube, Vimeo oder den Mediatheken von ARD, ZDF, arte und 3sat enthält die
Antwort die Untertitel des Videos (zuerst manuelle, dann die automatischen der Plattform), seinen
Titel, seine Beschreibung, Dauer und Lizenz. Die Seite selbst wird nicht geholt:

<!-- request: POST /v1/extract -->
```json
{"url": "https://www.youtube.com/watch?v=<id>", "languages": ["de"]}
```

Für ein Video ohne Untertitel enthält die Antwort nur seine Angaben
(`"transcript_source": "metadata_only"`, `status: partial`, `error.code: no_transcript_available`);
ebenso ein Video, dessen Plattform den Dienst abgelehnt hat (Warnung `subtitles_blocked`: YouTube
sperrt viele IPs von Rechenzentren). Ist der Browser-Modus an, bekommt ein YouTube-Video, dessen
Untertitel der Dienst nicht lesen konnte (Warnung `subtitles_blocked` oder `subtitles_failed`),
im Modus `auto` ohne `transcribe` einen zweiten Versuch im Browser: Wo YouTube seine neue
Transkriptansicht anbietet, enthält die Antwort dieses Transkript
(`"transcript_source": "transcript_panel"`, `"mode_used": "browser"`); sonst enthält sie die
Angaben mit der Warnung `transcript_panel_unavailable`. Eine HTML-Seite, deren `<video>` oder
`<audio>` ein `<track>` hat, bekommt dessen Text nach ihrem eigenen, unter `## Transcript`, und
`data.media.embeds` listet die Player, die eine Seite einbettet, damit Sie sie einzeln extrahieren.

Ein Transkript (Untertitel, Transkriptansicht oder Transkription) ist alles, was die Medien sagen.
Darum ist auch ein kurzes ein `success`: `QUALITY_MIN_WORDS` gilt dafür nicht, und nur ein
Transkript ganz ohne Wort ist kein Ergebnis.

Mit dem ASR-Worker transkribiert `"transcribe": true` ein Video ohne Untertitel oder die URL einer
Audio- oder Videodatei. Für ein Video mit Untertiteln kommt die Antwort weiterhin sofort; eine
Transkription ist immer ein Job, die Antwort ist sofort 202. Eine hochgeladene Audio- oder
Videodatei wird immer transkribiert (die Bytes entscheiden), bis `MEDIA_UPLOAD_MAX_BYTES` (25 MB;
größere Medien per URL):

```bash
curl -H "Authorization: Bearer $KEY" -F file=@lecture.mp3 http://localhost:8080/v1/extract/file
# 202 {"status": "success", "data": {"id": "<job id>", "kind": "file", ...,
#  "status_url": "/v1/jobs/<job id>"}, ...}
```

Eine Seite mit wenig eigenem Text (weniger als `TRANSCRIBE_EMBED_BELOW_WORDS`, 300 Wörter), deren einziges
Medium ein Video- oder Audio-Player ist, bekommt mit `"transcribe": true` die Untertitel oder die
Transkription dieses Mediums hinter ihren eigenen Text, als hätten Sie die URL des Mediums gesendet.

Eine Transkription läuft auf 4 CPU-Threads etwa in Echtzeit (Medien bis 2 Stunden). Mit
`ASR_BACKEND=openai` sendet der Worker das Audio stattdessen an einen OpenAI-kompatiblen Endpunkt
(`ASR_EXTERNAL_BASE_URL`).

### Personenbezogene Daten (PII)

`pii` findet personenbezogene Daten im Ergebnis und behandelt sie, in deutschem und englischem Text:
den Inhalt und die Freitextfelder (Titel, Autoren, Beschreibung, Linktexte, ...). `pii` ist ein
Modus oder ein Objekt mit `entities`, `language` und `score_threshold`. Standardmäßig werden
Personen sowie Kontakt- und Zahlungsdaten gefunden (`PERSON`, `EMAIL_ADDRESS`, `PHONE_NUMBER`,
`IBAN_CODE`, `CREDIT_CARD`, `IP_ADDRESS`); `LOCATION`, `ORGANIZATION` und `URL` nur, wenn Sie sie
nennen.

| Modus | Ein Treffer wird zu |
| --- | --- |
| `mask` | `[PERSON]`, `[EMAIL_ADDRESS]`, ... |
| `redact` | `[REDACTED]` |
| `hash` | `[PERSON:3f9a1c7d02be]`: ein Hash mit Schlüssel, gleich für gleiche Werte |
| `annotate` | der Text bleibt; `data.pii.items` listet Typ, Feld, Positionen, Score und Text (nur Markdown und Text, nicht `format: html`) |

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/team", "pii": {"mode": "annotate", "entities": ["PERSON", "ORGANIZATION"]}}
```

Ein Batch und ein Upload nehmen `pii` genauso (ein Upload als Formularfeld `-F pii=redact`). Ein
Ergebnis wird nie unbearbeitet beantwortet: Kann die Behandlung nicht laufen, ist die Antwort
`failed` mit `error.code: pii_failed` (wiederholbar) und ohne den Text. `hash` verwendet den
Schlüssel `PII_HASH_KEY`: gesetzt, hat derselbe Wert in jedem Ergebnis denselben Hash; nicht
gesetzt, nur innerhalb eines Ergebnisses. `pii` lässt sich nicht mit `screenshot` kombinieren.
Namen findet ein statistisches Modell, daher werden einige übersehen und einige Wörter für Namen
gehalten.

### Bildbeschreibungen

`describe_images` bittet das LLM um eine kurze Beschreibung jedes Bildes der Seite, für einen
Suchindex und für Menschen, die es nicht sehen können. Es braucht `metadata` (standardmäßig an):
Die Beschreibungen stehen an den Einträgen von `metadata.images` (Titelbilder zuerst), höchstens
`max_images` davon (Standard 5, höchstens 20). `content` bleibt der Text der Seite. Ein
hochgeladenes PNG, JPEG oder WebP wird ebenfalls beschrieben, und seine Beschreibung wird an
`content` angehängt.

<!-- request: POST /v1/extract -->
```json
{"url": "https://example.org/natur/wasserkreislauf", "describe_images": {"max_images": 3}}
```

Die Bilder werden wie Seiten geholt: mit den Prüfungen und Grenzen pro Host des Dienstes, mit dem
User-Agent des Dienstes und nie mit Ihren Cookies oder Headern. Ein Bild, das nicht geholt wird, zu
groß ist (`LLM_VISION_MAX_IMAGE_BYTES`) oder nicht beschrieben wird, behält `description: null`, mit
der Warnung `image_not_described`. `describe_images` lässt sich nicht mit `pii` kombinieren (422):
Kein unmaskiertes Bild geht an das LLM.

## Die Spielwiese

Mit `UI_ENABLED=true` (Docker Compose schaltet es ein) bietet der Dienst unter `/ui` eine Spielwiese
(lokal: http://localhost:8080/ui). Melden Sie sich mit einem API-Schlüssel des Dienstes an, optional
auch mit Ihren LLM- und ASR-Schlüsseln. Die Seite hält die Schlüssel nur im Tab des Browsers
(`sessionStorage`, gelöscht, wenn der Tab geschlossen wird; „Abmelden“ löscht sie) und sendet sie
als Header der Anfragen, nie als Cookie. Unter `AUTH_MODE=none` öffnet sich die Spielwiese sofort,
unter einem Hinweisbanner: Wer den Dienst erreichen kann, kann ihn nutzen. Für eine gemeinsam
genutzte Installation lassen Sie `UI_ENABLED=false`, oder Sie setzen `AUTH_MODE=api_key`.

Die Spielwiese spricht Deutsch und Englisch. Der Sprachwechsel („Deutsch“, „English“) steht oben auf
jeder Seite; die Wahl bleibt im Browser gespeichert. Jeder Tab beginnt mit einer kurzen Einführung
und einem Link „Hilfe (Anleitung)“ zu dieser Anleitung, der sich in einem neuen Tab öffnet, und
jedes Feld hat einen Hinweis.

Die Seite hat oben eine weiße Kopfzeile mit dem Namen, dem Sprachwechsel und den Tabs. Darunter
stehen links die Einstellungen und rechts das Ergebnis; auf einem schmalen Bildschirm (einem
Smartphone) stehen sie untereinander, die Einstellungen zuerst. In den Einstellungen ist „Erweitert“
ein zugeklappter Abschnitt; er enthält „Optionen (JSON)“ und, wo das Formular es hat, „Sekunden warten, bevor daraus ein Job wird“. Ein
Formularfehler in einem Feld darin öffnet den Abschnitt und setzt den Cursor auf das Feld.

Jedes Formular führt einen REST-Aufruf aus, mit denselben Prüfungen und demselben Ratenlimit wie
jeder Client. Das Ergebnis beginnt mit einer Statuszeile (dem Status, „maximale Extraktion (entsperrt)“ für eine
Seite, die im Entsperrmodus geöffnet wurde, und dem HTTP-Status), darunter folgen eine Werkzeugleiste, eine
Karte mit Kennzahlen (URL, Sprache, Wörter, verwendeter Modus, Seitentyp, Zeit) und der Inhalt in
einer weißen Lesekarte. Ein Markdown-Ergebnis zeigt seine Tabellen, durchgestrichenen Text und
`$$…$$`-Formeln gerendert. Bis ein Ergebnis eintrifft, zeigt der Ergebnisbereich eine leere Karte.
Die Einstellungen sind eine eigene Karte. Der Tab „Screenshot“ zeigt sein Bild als Karte oben;
unter „Extrahieren“ ist der Screenshot (wenn einer aufgenommen wurde) ein zugeklappter Abschnitt.
Metadaten, Links, Bilder, entfernte Fehlermeldungen des Servers und „Ablauf“ sind zugeklappte
Abschnitte („Ablauf“ öffnet sich von selbst, wenn es Warnungen gibt); bei Markdown steht der Quelltext unter „Quelltext
anzeigen“. „Rohes JSON“ ist das ganze Envelope und „Als curl“ die Anfrage als `curl`-Befehl (mit
`$API_KEY` anstelle Ihres Schlüssels). Die Werkzeugleiste bietet „Markdown kopieren“ (bei Text als
Ausgabe „Text kopieren“), das den gezeigten Text kopiert und nur erscheint, wo der Browser den Zugriff
auf die Zwischenablage erlaubt (HTTPS oder localhost), einen Download des Inhalts und „Antwort
speichern (JSON)“, das das ganze Envelope speichert. Ist eine Antwort für den Download zu groß,
sagt die Seite das und verweist auf den `curl`-Befehl. Die Tabs:

- **Extrahieren**: eine URL als Markdown oder Text, mit Metadaten, strukturierten Metadaten
  (schema.org- und LRMI-Felder wie Lizenz, Autor und Bildungsstufe) und Bildbeschreibungen. Das
  Ergebnis zeigt den Inhalt, die Metadaten, die Bilder, die Links und eine Zeitleiste des Ablaufs.
- **Datei**, **Screenshot**, **Strukturiert**, **Chunks** und **Info**: die anderen einzelnen
  Aufrufe, mit derselben Ergebnisansicht; das Feld „Optionen (JSON)“ unter „Erweitert“ nimmt jedes
  weitere Feld des REST-Bodys. **Extrahieren**, **Datei** und **Batch** haben „Optionale
  Funktionen“ (OCR, personenbezogene Daten und bei Extrahieren und Batch „Transkribieren“);
  **Strukturiert** hat eine Auswahl „Strategie“ und **Chunks** eine Auswahl „Methode“, die die
  Strategie ihres JSON-Objekts setzen. Die LLM-Optionen (Strategie LLM, Methode semantisch,
  „Bilder beschreiben“) sind gesperrt, solange das LLM aus ist, und sagen, wenn der Dienst keinen
  eigenen LLM-Schlüssel hat, damit Sie Ihren eingeben.
- **Batch**: URLs, eine pro Zeile. **Batch-Datei**: eine CSV- oder JSON-Datei mit URLs, zuerst auf
  dem Server geprüft, mit einer Vorschau vor „Batch starten“.
- **Website-Struktur**: startet einen Crawl und zeigt seinen Baum sofort, nach Host und Pfad, der
  wächst, solange er läuft, mit dem Zustand des Jobs und „Abbrechen“ im Kopf des Baums und den
  einzelnen Abrufen in einem Bereich darunter zum Aufklappen; ein Kontrollkästchen pro Seite und
  pro Abschnitt, und „Auswahl extrahieren“ startet Batches der markierten URLs.

Jeder andere Job, der in der Spielwiese gestartet wurde, zeigt seinen Zustand, einen Fortschrittsbalken und
seine Einträge, aktualisiert sich alle 3 s, bis er abgeschlossen ist, und hat eine Schaltfläche
„Abbrechen“.

### Website-Regeln in der Spielwiese

Die Formulare für eine URL haben die Auswahl „Website-Regeln“ mit drei Stufen:

- „Regeln der Website einhalten“ sendet `compliance: enforce`.
- „Nur prüfen und melden“ sendet `compliance: report`: Die Prüfungen laufen und werden gemeldet.
- „Prüfung aus (Vertragspartner)“ sendet `compliance: ignore`. Das ist für Websites, die die
  Extraktion vertraglich erlaubt haben (siehe [Website-Regeln](site-rules.md)).

Der Standard des Betreibers (`COMPLIANCE_DEFAULT`) ist vorausgewählt, mit „(Standard)“
gekennzeichnet und sendet nichts. Admins sehen alle drei Stufen; andere Schlüssel sehen „Regeln
der Website einhalten“ und „Nur prüfen und melden“, solange `COMPLIANCE_ALLOW_OVERRIDE` an ist (und
„Prüfung aus“ nur, wenn es der Standard ist); ohne Überschreibung gibt es keine Auswahl. Mit
`AUTH_MODE=none` zählt jeder Besucher als Admin. „Prüfung aus“ funktioniert ohne Entsperrmodus;
mit eingeschaltetem Entsperrmodus (`BROWSER_ENABLED` und `BROWSER_UNBLOCK_ENABLED`) ist es die
maximale Extraktion. Das Feld „Browser-Fallback“ setzt `mode`: „wenn die Seite ihn braucht“
(`auto`), „nie“ (`fast`) oder „immer“ (`browser`). Bei maximaler Extraktion bleibt „nie“ bei HTTP:
Die Seite erreicht den Browser nie.
