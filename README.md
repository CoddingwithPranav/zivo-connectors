# Zivo connectors

Two personal [MCP](https://modelcontextprotocol.io) connectors for Claude that add what Claude does not already have.

| Connector | Address | What it adds |
|---|---|---|
| **Zivo Browser** | `https://browser.zivochat.xyz/mcp` | A real Firefox on the server, signed in to your accounts, that Claude drives and **you can take over**: the in-chat live view is the real screen in real time (click, type, scroll, drag), not screenshots. It also has an encrypted secrets vault, replayable site recipes, page-to-PDF rendering, and server-side jobs: text to speech, transcription, ffmpeg media editing, background removal, OCR and SVG tracing. |
| **Zivo Files** | `https://files.zivochat.xyz/mcp` | Storage that lasts between chats, plus **public links** to share any file: expiry, download limits, a password, and revocation. Everything Browser downloads, renders or produces is stored here. |

Claude can already search the web, fetch pages, run code in a sandbox and make documents, so none of that is duplicated here.

## Architecture

```
            Claude (claude.ai, apps, Claude Code)
                 │ HTTPS, OAuth 2.1 (owner password)
        ┌────────┴─────────┐
   nginx (TLS, rate limits, /internal/ blocked)
        │                  │
  ┌─────▼──────┐     ┌─────▼─────┐
  │  browser   │────▶│   files   │◀── public share links /s/…
  │ Firefox +  │     │  SQLite + │
  │ Xvfb + VNC │     │   blobs   │
  └─────┬──────┘     └─────▲─────┘
        │ jobs             │ inputs / outputs
  ┌─────▼──────┐           │
  │   worker   │───────────┘     (private network only)
  │ ffmpeg,    │
  │ models     │
  └────────────┘
```

- `packages/zivo-core`: shared OAuth provider, server builder, tool annotations, internal clients.
- `packages/zivo-files`: store, share links, SSRF-guarded URL fetch, zip, and the internal API.
- `packages/zivo-browser`: the browser connector, its WebDriver BiDi Firefox engine, the live view (noVNC) and the vault.
- `packages/zivo-worker`: job queue and operations; each model step runs in a child process.

The design is in [`docs/design.md`](docs/design.md) and the build plan in [`docs/plan.md`](docs/plan.md).

## Tools

**Browser:** `browse`, `snapshot`, `click`, `fill`, `press`, `select_option`, `hover`, `drag`, `scroll`, `wait_for`, `read_text`, `screenshot`, `evaluate`, `tabs`, `history`, `dialog`, `console`, `network`, `api_get`, `api_send`, `upload`, `downloads`, `save_page`, `render`, `live_view`, `site_knowledge`, `site_learn`, `run_recipe`, `profiles`, `vault`, `fill_secret`, `speak`, `transcribe`, `media_convert`, `media_info`, `image_tools`, `job`, `status`.

**Files:** `file_save`, `file_list`, `file_search`, `file_read`, `file_move`, `file_delete`, `share`, `unshare`, `list_shares`, `zip`, `unzip`, `usage`.

## Development

```sh
uv sync                     # Python 3.12, all packages
uv run pytest packages      # model tests skip unless the engines are installed (they run in the worker image)
uv run ruff check . && uv run ruff format --check packages/zivo-core packages/zivo-files packages/zivo-worker
uv run pyright
```

Run one connector on your machine (stdio, for Claude Code):

```sh
uv run zivo-browser serve --stdio
```

## Deploying

See [`deploy/README.md`](deploy/README.md). In short: Docker Compose runs three containers on a private network, and the host's nginx terminates TLS for the two public hosts.

## License

MIT. noVNC (bundled in the live view) is MPL-2.0; see `packages/zivo-browser/src/zivo_browser/vendor/NOVNC-LICENSE.txt`.
