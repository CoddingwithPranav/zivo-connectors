# Zivo Connectors: design

Status: approved for build, 2026-12-20. Owner: Pranav (single user).

## Why

Claude (web, Desktop, mobile, Claude Code, scheduled tasks) is strong at thinking, writing, searching and
short-lived code, but it cannot: drive a browser that is signed into the owner's accounts, keep files between
chats, hand anyone a public link to a file, or run heavy media work (speech, transcription, video) that
outlasts one reply. Zivo fills exactly those gaps, as remote MCP connectors on the owner's server, and adds
nothing Claude already does.

## Goals

- Two remote MCP connectors, added in Claude under Settings → Connectors:
  - **Zivo Browser** `https://browser.zivochat.xyz/mcp`: a real, signed-in Firefox; a live view inside the chat
    that the owner clicks and types into in real time; a secrets vault; replayable recipes; profiles; and a
    job runner for voice, transcription, media and image work.
  - **Zivo Files** `https://files.zivochat.xyz/mcp`: lasting file storage plus public share links
    `https://files.zivochat.xyz/s/<id>`.
- Everything a tool produces (downloads, saved pages, job output) lands in Files, so it can be shared in one call.
- Unattended use (scheduled tasks) works: no tool blocks waiting for a person.
- Code to the standard of Anthropic's own reference connectors: typed, linted, tested, documented, small
  well-described tools with actionable errors.

## Non-goals

- No human web UI on the server (no console, no dashboard). The only human surfaces are the in-chat views
  (live view, vault form) and the public share links.
- No multi-user accounts. One owner, one password.
- No duplicates of what Claude has: web search, page fetch, summarising, memory, scheduling, email/calendar,
  small file edits (Claude's sandbox), public web pages (claude.ai artifacts), coding agents.
- Not in v1 (named so they are not forgotten): `record` (browser video), `generate_image|video|music` through
  signed-in Gemini/Flow/Qwen (terms-of-service risk; switchable when added), HTML → MP4 render, a Workspace
  connector (remote shell/git/`delegate`).

## Anti-goals (a failure even if it "works")

- A signed-in browser, a vault or private files reachable by anyone but the owner.
- A share link that leaks other files, lists the store, or lets uploaded HTML run as an active page.
- A long media job that freezes the browser or the live view.
- Secrets passing through the conversation.

## Approaches considered

1. **Grow `claude-browser-headless` into one big server.** Fastest, but one crash (Firefox or an ffmpeg job)
   takes files and links down too. Rejected.
2. **Separate services, connectors split by purpose (chosen).** Two connectors outside; four processes inside
   (browser, worker, files, nginx). Each restarts on its own; Files owns all storage.
3. **Add an MCP server to the Nova monorepo.** Most tools exist there, but it drags Postgres, Redis, the queue
   and ~25 packages for one user. Rejected.

The owner chose two connectors (Browser absorbs the "studio" jobs) in one new repo, `zivo-connectors`.

## Architecture

```
 Claude (cloud) ── HTTPS ──► nginx (host, Let's Encrypt)
                              ├─ browser.zivochat.xyz ─► browser   :8765  (MCP, OAuth, live-view WebSocket)
                              └─ files.zivochat.xyz   ─► files     :8766  (MCP, OAuth, public /s/<id>)
 docker network "zivo" (internal):
     browser ──HTTP──► worker :8767   (jobs; never published)
     browser ──HTTP──► files  :8766/internal/*   (bearer ZIVO_INTERNAL_TOKEN; blocked at nginx)
     worker  ──HTTP──► files  :8766/internal/*
```

- **browser** container: Python server + Firefox ESR, now *headed* on an Xvfb display, with x11vnc on
  127.0.0.1:5900 inside the container. The live view's noVNC client reaches it through a ticketed WebSocket
  route on the browser server (`/live/vnc?ticket=`). Headed-under-Xvfb also looks less like a bot than
  `--headless`.
- **worker** container: ffmpeg, Piper (TTS), faster-whisper (STT), rembg `u2netp`, tesseract, vtracer. One job at
  a time (the box has 2 cores; Firefox needs the other). Jobs persist in SQLite; a restart marks running jobs
  failed rather than losing them silently.
- **files** container: owns `/data/files` (blobs) and `/data/files.db` (SQLite, WAL). Serves MCP tools, the
  public share route, and an internal API the other two use.
- Repo: one uv workspace, three packages plus a shared core:
  `packages/zivo-core` (config, owner OAuth, internal-API client, logging, tool helpers),
  `packages/zivo-browser`, `packages/zivo-worker`, `packages/zivo-files`. One lock file, one CI.

### Auth

- Each public connector is its own OAuth 2.1 authorization server (dynamic client registration + PKCE),
  reusing the proven `OwnerAuthProvider`: the owner types `ZIVO_OWNER_PASSWORD` once per connector. State is
  per-service (`auth.json`, 0600, tokens stored as SHA-256). Scope per connector (`browser`, `files`).
- `ZIVO_ACCESS_TOKEN` (optional static bearer) for Claude Code and the end-to-end tests.
- Service-to-service: `ZIVO_INTERNAL_TOKEN`, only on the docker network; nginx returns 404 for `/internal/`.
- Live view WebSocket: a single-use ticket (random, 60 s TTL, bound to the tab) minted by the `live_view` tool and
  passed to the view in the tool result; no cookie, no long-lived credential in the iframe.

## Zivo Browser: tools

Carried over from claude-browser-headless unchanged (27): `browse, snapshot, click, fill, press, select_option,
hover, scroll, read_text, evaluate, screenshot, tabs, history, wait_for, dialog, upload, downloads, api_get,
api_send, network, console, site_knowledge, site_learn, status, live_view` (+ the app-only `live_frame`,
`live_input`).

Changed:
- `upload`: also accepts `file_id` from Zivo Files.
- `downloads`: completed downloads are also saved to Files under `/downloads/`; the reply gives the file id.
- `live_view`: real-time noVNC view when the host allows the WebSocket (declared via `_meta.ui.csp.connectDomains`);
  otherwise falls back to the existing screenshot stream automatically. The view has a masked field for
  passwords and codes, Back, URL bar, and Done.
- `site_learn`: recipes may carry structured `steps` (below) besides the prose.

New:
| Tool | Contract |
|---|---|
| `drag` | `source` target → `target` target (or x/y pairs); mouse down/move in steps/up. Returns the page after. |
| `run_recipe` | `site`, `name`, `inputs: {var: value}`. Replays structured steps: `goto url`, `click target`, `fill target value`, `press key`, `select target value`, `wait_for text`, `api_get url`, `api_send url body`, `extract js`. `{{var}}` is substituted. Stops at the first failing step and returns which step failed plus the page, so Claude can repair the recipe. |
| `profiles` | `list` / `use name` / `create name`: separate signed-in Firefox profiles; switching closes the current Firefox (sign-ins saved). |
| `save_page` | `format: pdf | png | html`, `folder`; full-page PNG via BiDi `origin=document`, PDF via `browsingContext.print`, HTML via page content. Saved to Files; returns file id. |
| `vault` | `list` / `remove name` / `add` (opens an in-chat masked form; the value never appears in the conversation). Values are encrypted at rest (AES-GCM, key `ZIVO_VAULT_KEY`). `list` shows names, never values. |
| `fill_secret` | `target`, `name`: types a vault value into a field. The reply never contains the value. |
| `speak` | `text`, `voice?`, `speed?` → job; output WAV/MP3 in Files `/audio/`. |
| `transcribe` | `file_id` (or `url`), `language?`, `format: text | srt | vtt | json` → job. |
| `media_convert` | `file_ids`, `operation: convert | trim | concat | compress | extract_audio | gif | resize | mute`, operation params → job. Structured operations only (no raw ffmpeg args). |
| `media_info` | `file_id` → duration, streams, size; `contact_sheet=true` adds a frame grid image (job). |
| `image_tools` | `file_id`, `operation: remove_background | ocr | vectorize` → job. |
| `job` | `status id` / `wait id timeout≤90s` / `cancel id` / `list`. One tool with an `action` keeps the list short. |
| `render` | HTML (string or Files id) → PNG or PDF, rendered by the browser in a private tab. Saved to Files. |

Job tools return immediately with a job id and an estimate; `job wait` blocks up to 90 s and returns the result
(file ids, text) when done. Scheduled tasks poll with `job wait`.

## Zivo Files: tools

| Tool | Contract |
|---|---|
| `file_save` | Exactly one of `text`, `base64`, `url` (server downloads, ≤ 2 GB, http(s) only, private/loopback/link-local addresses refused); `path` like `/notes/plan.md`, `tags`. Saving to an existing path replaces that file (same id, so its share links keep working); `overwrite=false` refuses instead. |
| `file_list` | `folder`, `recursive`; folders first, then files with size, type, modified, id. |
| `file_search` | `query` over name/path/tags, `type` filter. |
| `file_read` | `id` or `path`; text (paged with `offset`), images inline, PDFs as extracted text, other binaries as a summary. |
| `file_move` | rename or move (`id`/`path` → `new_path`). |
| `file_delete` | delete; also revokes its share links. Destructive hint. |
| `share` | `id`/`path`, `expires_in` (default 7 d, `never` allowed), `max_downloads`, `password`. Returns the URL. |
| `unshare` | revoke one link (or all links of a file). |
| `list_shares` | every live link with file, expiry, downloads used. |
| `zip` | `paths`/`folder` → a new zip in Files. |
| `unzip` | zip id → folder; zip-slip and size-bomb safe (limits on entries, total size, ratio). |
| `usage` | total, by folder, largest files. |

Public route `GET /s/<id>`:
- `<id>` is 22 chars of `secrets.token_urlsafe(16)` (128 bits), stored hashed, revocable.
- Expired/revoked/over-limit → 404 (no oracle). Password links show a tiny form; wrong password → slow 401.
- Served with `Content-Disposition` (inline only for safe media types: images, audio, video, PDF, plain text;
  everything else, including HTML and SVG, as attachment), `X-Content-Type-Options: nosniff`,
  `Content-Security-Policy: sandbox; default-src 'none'`, `Cache-Control: private`, range requests for media.
- nginx rate-limits `/s/` and `/login`.

Internal API (docker network only): `POST /internal/files` (multipart or streamed body + path), `GET
/internal/files/{id}` (stream), `GET /internal/files/{id}/meta`.

## Data and limits

- File store: blobs named by file id under `/data/blobs/ab/cd/<id>`; metadata in SQLite. Per-file limit 2 GB;
  MCP `base64` input limit 25 MB (larger files go by `url`).
- Browser: profiles, site knowledge, vault, auth in `/data` (browser volume). The existing
  `agentic-browser` data (sign-ins, learned sites) is migrated, so nothing has to be signed into again.
- Worker: models baked into the image (Piper `en_US-lessac-medium`, faster-whisper `base` int8, rembg
  `u2netp`); scratch dir per job, deleted after upload.

## Security summary

Owner password (≥ 16 chars) per connector; tokens hashed at rest; failed-login lockout; internal token never
leaves the docker network; worker and files have no access to the browser profile; containers non-root,
read-only root filesystems where possible, memory limits, existing `docker-egress` rules (no private networks,
no cloud metadata) apply; `url` fetches refuse private addresses (SSRF); share links capability-only, sandboxed;
vault encrypted at rest, values never echoed.

## Deployment

Oracle ARM box, `~/zivo` with `compose.yaml` (browser, worker, files on network `zivo`; browser and files
published on 127.0.0.1 only). nginx sites `browser.zivochat.xyz` (WebSocket upgrade on `/live/`, SSE-friendly on
`/mcp`) and `files.zivochat.xyz` (`/internal/` → 404), certbot webroot certificates. The old
`agentic-browser` container is stopped after data migration.

## Testing

- Unit + integration per package (pytest): auth flow, file store, share route headers/expiry/limits/password,
  unzip safety, SSRF guard, vault crypto, recipe engine, job lifecycle, real ffmpeg/Piper/whisper runs on a
  tiny fixture inside the worker image, real Firefox tests carried over.
- End-to-end against the deployed URLs with an MCP client: list tools on both, browse a page, save_page →
  share → fetch the public link with curl, speak → job wait → share, transcribe that audio back, vault add via
  app tool → fill_secret, live view ticket → WebSocket handshake to VNC.
- What cannot be tested from here: the in-chat render of the live view in claude.ai; the owner checks that
  once and the fallback covers a refusal.

## Left to the builder

Exact tool description wording; Piper voice list; whisper model size if `base` is too slow; noVNC version
(pinned, bundled into the view, MPL-2.0 notice included).
