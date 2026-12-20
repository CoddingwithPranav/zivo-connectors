# Zivo Connectors Implementation Plan

> Executed natively in one session (the owner asked for build + deploy). Steps use `- [ ]` for tracking.

**Goal:** Two remote MCP connectors (Zivo Browser, Zivo Files) plus an internal job worker, deployed on the Oracle
ARM box at `browser.zivochat.xyz` and `files.zivochat.xyz`.

**Architecture:** uv workspace, four packages (`zivo-core`, `zivo-files`, `zivo-browser`, `zivo-worker`); three
containers on a private docker network behind host nginx. Files owns storage; Browser and Worker reach it over
an internal API with a shared bearer token.

**Tech Stack:** Python 3.12, `mcp` 2.4 (MCPServer + Apps), Starlette/uvicorn, SQLite (WAL), httpx, cryptography
(AES-GCM), Firefox ESR over WebDriver BiDi (engine copied from claude-browser-headless), Xvfb + x11vnc + noVNC
(bundled), ffmpeg, piper-tts, faster-whisper, rembg (u2netp), tesseract, vtracer. pytest, ruff, pyright (basic).

**Spec:** `docs/design.md`

## Global Constraints

- Python ≥ 3.12; one `uv.lock`; ruff line length 140, same rule set as claude-browser-headless.
- Env prefix `ZIVO_`; owner password ≥ 16 chars; static token ≥ 24 chars; internal token required in containers.
- Public URLs exactly `https://browser.zivochat.xyz/mcp`, `https://files.zivochat.xyz/mcp`, share links `https://files.zivochat.xyz/s/<id>`.
- MCP base64 input ≤ 25 MB; file ≤ 2 GB; `job wait` ≤ 90 s; share default expiry 7 days.
- No tool reply ever contains a vault value; no share response serves HTML/SVG inline.
- Every tool: title, read-only/destructive annotations, description that says when to use it, `ToolError` with a next step on failure.

## Review Focus

1. Share link for a file later deleted or moved → 404, not a 500, not another file. (Task 2 test `test_share_after_delete_404`.)
2. `file_save(url=...)` to `http://169.254.169.254/` or `http://localhost` → refused before connecting, including via redirect. (Task 2 `test_url_fetch_refuses_private`, `test_redirect_to_private_refused`.)
3. Zip with `../` entries or a 1 GB-of-zeros entry → refused, nothing written outside the folder. (Task 2 `test_unzip_slip`, `test_unzip_bomb`.)
4. Worker restarts mid-job → job shows `failed: worker restarted`, `job wait` returns, does not hang. (Task 6 `test_restart_marks_running_failed`.)
5. Live view WebSocket with a reused or expired ticket → closed with 4401, no VNC bytes. (Task 5 `test_ticket_single_use`, `test_ticket_expired`.)

---

### Task 1: Workspace + zivo-core

**Files:** `pyproject.toml` (workspace root), `packages/zivo-core/src/zivo_core/{__init__,config,auth,internal,tooling,server}.py`, `packages/zivo-core/tests/test_auth.py`, `.github/workflows/ci.yml`, `.gitignore`, `LICENSE`, `README.md` (stub, finished in Task 7).

**Interfaces (produces):**
- `config.env(name, default=None) -> str | None`, `config.env_flag(name, default) -> bool`, `config.load_dotenv(path)`.
- `auth.OwnerAuthProvider(home: Path, public_url: str, password: str, static_token: str | None, scope: str, product: str)` (moved from claude-browser-headless; scope and the login page name are parameters).
- `auth.StaticTokenVerifier(token, scope)`.
- `server.ConnectorSettings` (dataclass: `home, host, port, public_url, password, token, internal_token, scope, name, title`), `.from_env(prefix_defaults)`, `.check()`.
- `server.build_mcp(settings, *, instructions, description, lifespan, extensions) -> MCPServer` (auth wiring, `/health`, `/login`), `server.run_http(server, settings)` with transport security (hosts + claude.ai origins).
- `tooling`: `READ_ONLY, ACTS, ACTS_RISKY, LOCAL` annotations; `friendly_errors(fn)` decorator converting unknown exceptions to `ToolError`.
- `internal.FilesClient(base_url, token)`: `async put(path: str, data: bytes | AsyncIterator[bytes], *, mime: str | None, tags: list[str] = []) -> FileMeta`, `async get(id) -> bytes`, `async stream_to(id, dest: Path)`, `async meta(id) -> FileMeta`; `FileMeta` pydantic model `{id, path, name, size, mime, sha256, tags, created, modified}`.
- `internal.require_internal(token)` Starlette dependency checking `Authorization: Bearer`.

- [ ] Port `test_auth.py` from claude-browser-headless, parameterised by scope; add `test_wrong_password_lockout` (10 failures → 429).
- [ ] Implement; `uv run pytest packages/zivo-core` passes; `ruff check` clean. Commit.

### Task 2: zivo-files

**Files:** `packages/zivo-files/src/zivo_files/{store,netguard,share,internal_api,tools,app}.py`, tests `test_store.py`, `test_share.py`, `test_netguard.py`, `test_zip.py`, `test_tools.py`.

**Interfaces (produces):**
- `store.Store(root: Path)`: `save(path, data|stream, *, mime=None, tags=(), overwrite=True) -> FileMeta`, `get(id_or_path) -> FileMeta`, `open(id) -> BinaryIO`, `list(folder, recursive) -> (folders, files)`, `search(query, type)`, `move(id, new_path)`, `delete(id)`, `usage()`. Paths normalised (`/a/b.txt`, no `..`, no empty segments); ids `f_` + 12 base32 chars.
- `store.Shares`: `create(file_id, *, expires_in: timedelta | None, max_downloads: int | None, password: str | None) -> (share_id, url)`, `resolve(share_id) -> Share | None` (checks expiry/limit/revoked), `revoke(share_id | file_id)`, `list()`. Share ids stored as SHA-256.
- `netguard.fetch(url, dest, max_bytes) -> (mime, size)`: resolves host, refuses non-global IPs at connect and on every redirect (max 5).
- `share.routes(store, shares)`: `GET /s/{id}`, `POST /s/{id}` (password). Headers per spec; Range support.
- `internal_api.routes(store, token)`: `POST /internal/files?path=&mime=&tags=` (raw streamed body), `GET /internal/files/{id}`, `GET /internal/files/{id}/meta`.
- `tools.register(server, store, shares, public_url)`: the 12 tools in the spec. `file_read` extracts PDF text with `pypdf`.
- Entry point `zivo-files serve`.

Tests (names = behaviour): `test_save_read_roundtrip`, `test_overwrite_keeps_id_and_links`, `test_path_traversal_rejected`, `test_share_expired_404`, `test_share_max_downloads`, `test_share_password`, `test_share_after_delete_404`, `test_share_html_is_attachment_and_sandboxed`, `test_range_request`, `test_url_fetch_refuses_private`, `test_redirect_to_private_refused`, `test_unzip_slip`, `test_unzip_bomb`, `test_internal_requires_token`, `test_tools_list_and_call` (in-memory MCP client).

- [ ] Tests first, then implementation; all pass; commit.

### Task 3: zivo-browser port + Files integration

**Files:** copy `engine/`, `knowledge.py`, `session.py`, `tools.py`, `devtools.py`, `files.py`→`transfer.py`, `live.py`, `live.html` into `packages/zivo-browser/src/zivo_browser/`; new `app.py` (server assembly), `render.py` (`save_page`, `render`). Tests: carry over `test_browser.py`, `test_knowledge.py`, `site.py`, `conftest.py`; add `test_files_integration.py` with a fake FilesClient.

**Interfaces:**
- Consumes `FilesClient`, `ConnectorSettings`, `build_mcp`.
- `Session(home, *, profile, headless, learn, idle_minutes, files: FilesClient | None, display: str | None)`; downloads saved to Files `/downloads/<name>` when `files` is set; `DownloadRecord.file_id`.
- `upload(..., file_id=None)`; `save_page(format, folder="/pages", tab)`, `render(html | file_id, format, width, height)`.

- [ ] Carried-over tests pass under the new package; new integration tests pass; commit.

### Task 4: Browser new tools — drag, profiles, recipes, vault

**Files:** `zivo_browser/{interact,profiles,recipes,vault}.py`, `vault.html` (app form), tests `test_recipes.py`, `test_vault.py`, plus browser tests for drag/profiles.

**Interfaces:**
- `recipes.Step` (pydantic discriminated union on `do`: goto|click|fill|press|select|wait_for|api_get|api_send|extract), `recipes.run(session, steps, inputs) -> RecipeResult{ok, failed_step, error, outputs, page_state}`; `Knowledge.set_recipe(site, name, prose, steps: list[dict] | None)`.
- `vault.Vault(path, key: bytes)`: `set(name, value)`, `get(name) -> str`, `names() -> list[str]`, `remove(name)`; AES-GCM, nonce per value, file 0600. Key from `ZIVO_VAULT_KEY` (base64 32 bytes); server refuses vault tools with a clear error if unset.
- Tools: `drag`, `profiles`, `run_recipe`, `vault` (+ app-only `vault_save`), `fill_secret`.

Tests: `test_recipe_substitutes_inputs`, `test_recipe_stops_at_failing_step`, `test_vault_roundtrip`, `test_vault_wrong_key_fails`, `test_vault_values_never_in_reply`, `test_drag_moves_slider` (test site page), `test_profiles_switch_isolated_cookies`.

- [ ] Tests first; implement; pass; commit.

### Task 5: Real-time live view

**Files:** `zivo_browser/{display,vnc_bridge}.py`, `live.html` (rewritten: noVNC first, polling fallback), `scripts/build-novnc.mjs` + `zivo_browser/vendor/novnc.js` (esbuild IIFE bundle of `@novnc/novnc` pinned), `vendor/NOTICE`.

**Interfaces:**
- `display.Display(width=1280, height=900)`: `start()` launches Xvfb `:99` + x11vnc `-localhost -shared -forever -nopw -rfbport 5900`; `env() -> {"DISPLAY": ":99"}`; enabled by `ZIVO_BROWSER_DISPLAY=xvfb`.
- `vnc_bridge.Tickets`: `mint(tab) -> str` (60 s, single use), `take(ticket) -> bool`. Route `WS /live/vnc?ticket=` relays bytes to `127.0.0.1:5900`; bad ticket → close 4401.
- `live_view` returns structured content `{tab, url, vnc: {url, ticket} | null}`; the HTML resource declares `csp.connect_domains=[wss://<public host>]`.

Tests: `test_ticket_single_use`, `test_ticket_expired`, `test_bridge_relays_bytes` (fake TCP echo server).

- [ ] Tests; implement; build bundle; commit.

### Task 6: zivo-worker + job tools on Browser

**Files:** `packages/zivo-worker/src/zivo_worker/{jobs,api,ops/{speak,transcribe,media,image}.py,app}.py`; `zivo_browser/jobs_client.py`, `zivo_browser/job_tools.py`. Tests: `test_jobs.py`, `test_ops.py` (skips per-op when its binary/model is missing; the worker image runs them all).

**Interfaces:**
- `jobs.JobStore(db)`: `create(op, params) -> Job`, `get(id)`, `list(limit)`, `set_running/succeeded/failed`, `cancel(id)`; on start, running → failed("worker restarted").
- `jobs.Runner(store, files, ops, concurrency=1)`; each op `async def run(params, workdir, files) -> JobResult{files: list[FileMeta], text: str | None, data: dict}`; cancellation kills the subprocess group.
- API: `POST /jobs {op, params}`, `GET /jobs/{id}`, `GET /jobs/{id}/wait?timeout=`, `POST /jobs/{id}/cancel`, `GET /jobs`.
- Ops: `speak{text, voice, speed}`, `transcribe{file_id|url, language, format}`, `media_convert{file_ids, operation, ...}`, `media_info{file_id, contact_sheet}`, `image_tools{file_id, operation}`.
- Browser tools `speak, transcribe, media_convert, media_info, image_tools, job` call `JobsClient(base_url, token)`.

Tests: `test_job_lifecycle`, `test_cancel_kills_process`, `test_restart_marks_running_failed`, `test_wait_timeout_returns_running`, `test_media_convert_rejects_unknown_operation`, op tests on generated fixtures (ffmpeg sine tone → transcribe round trip of a speak output).

- [ ] Tests; implement; commit.

### Task 7: Images, compose, nginx, docs, CI

**Files:** `docker/browser.Dockerfile`, `docker/worker.Dockerfile`, `docker/files.Dockerfile`, `deploy/compose.yaml`, `deploy/nginx/{browser,files}.zivochat.xyz.conf`, `deploy/.env.example`, `deploy/README.md`, `README.md`, `SECURITY.md`.

- [ ] Build all three images for arm64 on the server; run the worker op tests inside the worker image; commit.

### Task 8: Deploy, migrate, end-to-end

- [ ] Copy `~/agentic-browser/data/{profiles,sites}` into the browser volume; stop `agentic-browser`.
- [ ] certbot for both hosts; nginx sites; `docker compose up -d`; health checks green.
- [ ] `scripts/e2e.py` (MCP client over HTTPS with the static token): list tools on both; browse example.com; save_page pdf → share → curl link (200, attachment/inline headers right); speak → job wait → transcribe it back (text contains the spoken words); vault_save → fill_secret into a test page → value not in reply; live_view → ticket → WebSocket handshake gets `RFB 003.008`; OAuth discovery documents on both hosts.
- [ ] Create GitHub repo `zivo-connectors`, push.
