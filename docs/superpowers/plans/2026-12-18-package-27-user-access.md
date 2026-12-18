# Package 27: User Access in the Playground — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An admin creates, lists and revokes API keys in the playground (tab "Access" / "Zugänge") or through an admin REST API, without console, JSON or redeploy.

**Architecture:** Managed keys live in Valkey (hash `apikeys`, only SHA-256, never the key). Each API pod keeps an in-memory snapshot refreshed every `API_KEYS_REFRESH_SECONDS`; `principal_for` stays synchronous and checks configured keys (`API_KEYS`, `API_KEYS_FILE`) first, then the snapshot. A new admin API `/v1/admin/keys` does create/list/revoke; the UI tab forwards to it in-process like every other tab.

**Tech Stack:** Python 3.13, FastAPI, valkey-py (async client in `app.state.valkey`), pydantic-settings, Jinja2 + htmx UI, pytest.

**Spec:** Jan's rulings of 2026-12-18 (thread "Hostinger-Installation und Nutzerzugänge verbessern"): option A (a playground page "Access" to create, list and revoke keys, no console, no redeploy) plus a convenient one-time first-admin setup that closes once used and is protected (Task 5). The German summary is in the project files, package-27/plan-paket-27.md.

## Global Constraints

- English in code, comments, developer docs; user guide and UI texts in en **and** de in the same PR (`tests/test_docs_i18n.py`, `tests/ui/test_i18n.py`, `scripts/check_translation_pairs.py --base origin/main`).
- State only in Valkey; pods stay stateless. Every setting is an env var with a documented default (`.env.example`, `docs/configuration.md`, Helm `values.yaml` config map).
- Result envelope everywhere; 5xx only for own faults (Valkey down = 503 `internal_error`, `retryable: true`, as `ratelimit._unavailable`).
- The raw key is never stored, logged or echoed except once in the `POST` answer (and the UI fragment that shows it).
- New settings: `API_KEYS_MANAGED_ENABLED` (bool, default `true`), `API_KEYS_REFRESH_SECONDS` (float, default `5`, 1–60), `API_KEYS_MANAGED_MAX` (int, default `1000`, 1–100000).
- Key format: `secrets.token_hex(32)` (64 hex chars, same as `init_secrets.new_key_text`).
- Name rule: `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`; must not equal any configured key name (case-sensitive); `admin` is always reserved.
- No new dependency.

## Review Focus

1. A configured key added later with the name of a managed key: configured wins; refresh drops the managed one from the snapshot and logs `managed_key_shadowed` (one shared rate bucket must never happen).
2. Valkey unreachable: configured keys keep working, managed keys keep the last snapshot; create/list/revoke answer 503 retryable; the refresh loop never dies.
3. Two admins create the same name at once: exactly one 201, the other 409 `conflict` (HSETNX).
4. The raw key never appears in logs (access line, structlog events, exceptions) or in `GET` answers.
5. An admin revokes the key their own UI session uses: allowed; the next UI call shows the login box (existing 401 path).

---

### Task 1: Settings and the managed-key store

**Files:**
- Modify: `src/text_extraction/settings.py` (three fields next to `api_keys_file`)
- Create: `src/text_extraction/managed_keys.py`
- Modify: `src/text_extraction/envelope.py` (add `ErrorCode.CONFLICT = "conflict"`, docstring: `conflict` (409))
- Modify: `.env.example`, `docs/configuration.md`, `deploy/helm/text-extraction/values.yaml` (+ chart config map if it lists settings one by one)
- Test: `tests/test_managed_keys.py`, existing `tests/test_env_example.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class ManagedKey: name: str; role: Role; sha256: str; rate_limit_per_minute: int | None; created_at: str` (ISO-8601 UTC) `; created_by: str; last_used_at: str | None`
  - `class ManagedKeyStore(client: Valkey, settings: Settings, clock: Callable[[], datetime] = utc_now)`
    - `current() -> tuple[ApiKey, ...]` (sync, the snapshot, without shadowed names)
    - `async refresh() -> None` (HGETALL `apikeys` + `apikeys:used`; on Valkey error keeps the snapshot and logs `managed_keys_refresh_failed`)
    - `async run(stop: asyncio.Event) -> None` (refresh every `api_keys_refresh_seconds` until `stop`)
    - `async list() -> list[ManagedKey]`
    - `async create(name: str, role: Role, rate_limit_per_minute: int | None, created_by: str) -> tuple[ManagedKey, str]` (returns the raw key; refreshes the local snapshot)
    - `async revoke(name: str) -> bool`
    - `async touch(name: str) -> None` (HSET `apikeys:used` name → now, at most once per 60 s per name per pod, errors swallowed)
  - `class KeyNameError(ValueError)`, `class KeyExistsError(Exception)`, `class KeyLimitError(Exception)`
- Values in Valkey: hash `apikeys`, field = name, value = JSON `{"role","sha256","rate_limit_per_minute","created_at","created_by"}`; hash `apikeys:used`, field = name, value = ISO time. `revoke` deletes both fields.

- [ ] **Step 1: Write failing tests** in `tests/test_managed_keys.py` against the fake Valkey the suite already uses (see `tests/conftest.py`):
  - `test_create_returns_key_once_and_stores_only_hash`: `key, raw = await store.create("anna", "user", None, "jan")`; `len(raw) == 64`; `hashlib.sha256(raw.encode()).hexdigest() == key.sha256`; `raw not in str(await client.hgetall("apikeys"))`.
  - `test_create_refuses_reserved_and_configured_names`: `"admin"` and a name from `settings.api_keys` raise `KeyNameError`; `"bad name"`, `""`, 65 chars raise `KeyNameError`.
  - `test_create_same_name_twice_raises_exists` (sequential and via `asyncio.gather`: exactly one succeeds).
  - `test_create_over_max_raises_limit` with `api_keys_managed_max=1`.
  - `test_revoke_removes_key_and_last_used`; `revoke("nobody") is False`.
  - `test_snapshot_follows_refresh`: a key written by a second store instance appears in `current()` only after `refresh()`; after `revoke` on the other instance it is gone after `refresh()`.
  - `test_snapshot_drops_shadowed_names`: a managed `"anna"` plus a configured `"anna"` → not in `current()`.
  - `test_refresh_keeps_snapshot_when_valkey_fails` (client raising `ConnectionError`).
  - `test_touch_writes_at_most_once_per_minute` (injected clock).
- [ ] **Step 2:** `uv run pytest tests/test_managed_keys.py -q` → FAIL (module missing).
- [ ] **Step 3:** Implement settings fields (validators: refresh 1–60, max ≥ 1) and `managed_keys.py`. Names are checked with the regex above and against `{k.name for k in settings.api_keys} | {"admin"}`.
- [ ] **Step 4:** `uv run pytest tests/test_managed_keys.py tests/test_env_example.py -q` → PASS; `uv run mypy` clean.
- [ ] **Step 5:** Commit `Managed API keys in Valkey: store and settings`.

### Task 2: Authentication reads the snapshot

**Files:**
- Modify: `src/text_extraction/auth.py`, `src/text_extraction/mcp_server/gate.py`, `src/text_extraction/app.py` (create `app.state.managed_keys` when enabled, else `None`; start `run()` in `_lifespan`, stop it on shutdown)
- Test: `tests/test_auth.py` (extend), `tests/mcp/…` gate test file that exists for `principal_for`

**Interfaces:**
- Consumes: `ManagedKeyStore.current()`, `.touch()`.
- Produces: `principal_for(settings: Settings, authorization: str | None, managed: Sequence[ApiKey] = ()) -> Principal` — configured keys first, then `managed`; constant-time loop over both lists as today. `authenticate` passes `state.managed_keys.current()` when the store exists and, for a managed match, schedules `touch(name)` (no await on the hot path: `asyncio.create_task` kept in a set).

- [ ] **Step 1: Failing tests:** `test_managed_key_authenticates_with_its_role`, `test_configured_key_wins_on_same_hash`, `test_revoked_managed_key_is_refused_after_refresh` (401 via the app client), `test_mcp_gate_accepts_managed_key`, `test_disabled_store_ignores_valkey_keys` (`API_KEYS_MANAGED_ENABLED=false`).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `uv run pytest tests/test_auth.py tests/mcp -q` → PASS.
- [ ] **Step 5:** Commit `Authenticate managed keys from the per-pod snapshot`.

### Task 3: Admin REST API `/v1/admin/keys`

**Files:**
- Create: `src/text_extraction/keys_api.py` (router, models `KeyCreate`, `KeyInfo`, `KeyCreated`)
- Modify: `src/text_extraction/app.py` (include router only when the store exists), `src/text_extraction/openapi.py` if tags are listed there
- Test: `tests/test_keys_api.py`, OpenAPI snapshot test if one exists

**Interfaces:**
- Consumes: Task 1 store, `require_role("admin")`, `rate_limited`.
- Produces (all admin only; envelope `data`):
  - `GET /v1/admin/keys` → `data.keys: list[KeyInfo]`; `KeyInfo = {name, role, source: "config"|"managed", rate_limit_per_minute, created_at, created_by, last_used_at}` (config keys: only name, role, source, rate limit). Order: config first, then managed by name.
  - `POST /v1/admin/keys` body `KeyCreate = {name: str, role: "user"|"admin" = "user", rate_limit_per_minute: int | None (≥1)}` → 201, `data = KeyCreated = {**KeyInfo, key: str}`.
  - `DELETE /v1/admin/keys/{name}` → 200 `data = {name, revoked: true}`; unknown → 404 `not_found`; a config key → 409 `conflict` ("set in API_KEYS; remove it there").
  - Errors: bad name 422 `invalid_request`; existing 409 `conflict`; limit 409 `conflict`; Valkey down 503 `internal_error` retryable; user key 403 `forbidden`.

- [ ] **Step 1: Failing tests** for each line above, plus `test_post_answer_has_no_store_headers` (`Cache-Control: no-store`) and `test_created_key_not_logged` (capture structlog output; assert the raw key is absent).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `uv run pytest tests/test_keys_api.py tests/test_openapi*.py -q` → PASS (update the OpenAPI snapshot if the suite keeps one).
- [ ] **Step 5:** Commit `Admin API for managed keys`.

### Task 4: Playground tab "Access" / "Zugänge"

**Files:**
- Modify: `src/text_extraction/ui/routes.py` (tab after Info, only for role `admin` and when the store exists; routes `POST /ui/run/keys`, `POST /ui/run/keys/list`, `POST /ui/run/keys/revoke`), `src/text_extraction/ui/forms.py` if the tab needs a `FeatureOffer` flag `keys: bool`
- Create: `src/text_extraction/ui/templates/forms/keys.html`, `src/text_extraction/ui/templates/keys_list.html`, `src/text_extraction/ui/templates/key_created.html`
- Modify: `src/text_extraction/ui/locales/en.json`, `de.json`; `static/ui.js` only for the copy button if no copy helper exists
- Test: `tests/ui/test_keys_tab.py`, `tests/ui/test_i18n.py` (existing), one browser test in `tests/ui/test_keys_tab_browser.py`

**Interfaces:**
- Consumes: Task 3 routes through `forward(request, "GET"|"POST"|"DELETE", "/v1/admin/keys…")`.
- Produces: the tab shows a form (name, role select, optional limit), the list (name, role, source, created, last used, revoke button with `hx-confirm` for managed keys only) and, after create, a box with the key, a copy button and the hand-over text built from `request.base_url`: en "Open {base}ui and log in with this key: {key}" / de "Öffne {base}ui und melde dich mit diesem Schlüssel an: {key}", plus the warning "Shown only once." / "Wird nur einmal angezeigt.".

- [ ] **Step 1: Failing tests:** tab absent for a user key and when disabled; create shows the key once and the list without it; revoke removes the row; a config key has no revoke button; errors (409, 422) render the form error like other tabs; de/en texts exist (`test_i18n`).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement, reusing the existing form/error templates. **Step 4:** `uv run pytest tests/ui -q -k "keys or i18n or templates"` → PASS; browser test with `BROWSER_EXECUTABLE_PATH` as the suite does.
- [ ] **Step 5:** Screenshots de/en at 1440 and 390 into `/mnt/project-files/package-27/` for Jan. Commit `Playground tab for managed keys`.

### Task 5: First-admin setup page (Jan 2026-12-18 23:22: no required code, first visitor creates the admin; plus a time window and an optional code)

**Files:**
- Modify: `src/text_extraction/settings.py` (`setup_enabled: bool = True`; `setup_window_minutes: int = 60` (0 = no time limit, else 1–10080); `setup_code: SecretStr | None = None`, secret, empty value = unset, at least 12 characters when set), `src/text_extraction/managed_keys.py` (`async setup_state() -> SetupState`, `async complete_setup(name: str, code: str | None) -> tuple[ManagedKey, str]`, `async mark_started() -> None`), `src/text_extraction/app.py` (lifespan calls `mark_started()`), `src/text_extraction/ui/routes.py` (`GET /ui` shows the setup box instead of the login box while setup is open; `POST /ui/run/setup`)
- Create: `src/text_extraction/ui/templates/setup.html`
- Modify: `.env.example` (active `SETUP_CODE=` line, `SETUP_ENABLED=true`, `SETUP_WINDOW_MINUTES=60`), `docs/configuration.md`, Helm values config (not `SETUP_CODE`, ruling R4), locales en/de
- Test: `tests/test_setup.py`, `tests/ui/test_setup_box.py`

**Interfaces:**
- `SetupState = Literal["open", "closed", "expired"]`. Setup is `open` only while `SETUP_ENABLED`, AUTH_MODE=api_key, the store exists, Valkey has no `apikeys:setup-done`, **and** (window 0 or now < `apikeys:setup-started` + window). `mark_started()` sets `apikeys:setup-started` to now at every API start while setup is not done (a redeploy/restart reopens the window). `expired` = not done but the window passed (the page then says: "Setup time is over. Deploy or restart the service again to reopen it for 60 minutes, or log in with the admin key from the init log.").
- `complete_setup`: when `SETUP_CODE` is set, the code must match (`hmac.compare_digest`), else 403 `forbidden`; claims `apikeys:setup-done` with SET NX **before** creating (two parallel calls give one admin; the loser gets 404 `not_found`, setup closed); creates an admin managed key (`created_by: "setup"`); returns the raw key once. More than 10 failed attempts per hour in total (`apikeys:setup-fail:{hour}`): 429 `rate_limited`. Closed or expired: 404 `not_found`. Not in OpenAPI; the code and key are never logged.
- UI: setup box (name; the code field only when `SETUP_CODE` is set) → key box with copy button, "Shown only once." and a "Log in now" button that stores the key like the login box does. Texts en/de.

- [ ] Failing tests: open/closed/expired matrix (enabled flag, done flag, window passed, window 0); `mark_started` reopens after the window when not done and does nothing once done; right (or no required) code creates one admin key and closes; parallel `gather` gives exactly one key; wrong code 403 and the 11th failure 429; code shorter than 12 refused at startup (`ConfigError`), empty `SETUP_CODE=` means unset; nothing with the code or key in captured logs; `GET /ui` shows setup box only while open.
- [ ] Run → FAIL; implement; run → PASS; commit `One-time first-admin setup`.

### Task 6: Docs, packages, changelog

**Files:**
- Modify: `docs/user-guide/en/installation.md` + `de/installation.md` (Hostinger steps: set `DOMAIN` and `SETUP_CODE`, redeploy, open `/ui`, first-admin setup; section "API keys" leads with "Playground → Access"; console way stays for Helm/automation; Hostinger step 5 points to the tab), `docs/user-guide/*/usage.md` if it describes keys, `docs/configuration.md` (Task 1 settings if not done), `docs/architecture.md` (Valkey state list + `/v1/admin/keys`), `docs/packages.md` (row 27), `README.md` + `README.de.md` feature list, `CHANGELOG.md` `[Unreleased]` → Added.
- Test: `tests/test_docs_i18n.py`, `scripts/check_translation_pairs.py --base origin/main`

- [ ] **Step 1:** Edit; **Step 2:** run the two checks → pass; **Step 3:** full `uv run pytest -q`, `ruff check .`, `ruff format --check .`, `mypy`; **Step 4:** commit `Docs for managed keys (package 27)`.

Then: `requesting-code-review` on the branch, fixes, PR, PC check guide `/mnt/project-files/package-27/pc-pruefung-paket-27.md` for Jan, release v0.1.17 after his OK.
