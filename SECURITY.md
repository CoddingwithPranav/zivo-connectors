# Security model

These connectors are for one owner. Anyone who can use them controls a browser signed in to that owner's accounts, so the boundaries below matter.

## Who can reach what

| Surface | Who | Protection |
|---|---|---|
| `/mcp` on both hosts | Claude, on the owner's behalf | OAuth 2.1 with PKCE and dynamic client registration, gated by the owner password (16+ characters). After 10 wrong passwords, sign-in locks; every failure costs 1 s; nginx limits `/login` to 5 a minute. An optional static bearer token (24+ characters) serves Claude Code and scripts. |
| `/s/<token>` on Files | Anyone with a link | 128-bit random tokens, stored only as SHA-256 hashes. Links can carry an expiry, a download limit or a password (scrypt), and can be revoked. Unknown, expired and revoked links get the same 404. Each response is sandboxed by CSP, sent with `nosniff`, `no-referrer`, `noindex` and `no-store`, and only media, PDF and plain text are shown inline. |
| `/live/vnc` on Browser | The live view in the owner's chat | A single-use ticket that expires after 60 s, issued only by an authenticated tool call. x11vnc listens on 127.0.0.1 inside the container. |
| `/internal/*` (Files), the worker | The other containers | Docker network only, plus a bearer `ZIVO_INTERNAL_TOKEN`. nginx answers 404 on `/internal/`, and the worker has no published port. |

## Secrets

- The owner never types a password into chat. `vault` opens a masked form inside the chat, and `fill_secret` types a stored value into a page without it entering the conversation. Values are encrypted with AES-256-GCM using `ZIVO_VAULT_KEY`, in a file with mode 0600.
- Limitation: once a secret is typed into a page, page-reading tools (`evaluate`, `read_text`) can see it, as with anything in the page.
- `.env` holds every server secret. It is mode 0600, ignored by git, and never logged.

## Fetching URLs for the owner

`file_save(url=…)` resolves every redirect hop and refuses any address that is not global unicast, so loopback, private, link-local, CGNAT and metadata ranges are rejected. A short DNS-rebinding window remains between the check and the connect. A second layer covers it: the host's `DOCKER-USER` firewall drops new connections from containers to private ranges and the cloud metadata address.

## Archives and media

Unzipping is all-or-nothing, with path-traversal checks, an entry limit (10,000), a total-size limit (2 GB) and a compression-ratio limit (200x). Media jobs run a fixed set of ffmpeg operations, so callers never pass raw arguments. Each step runs in its own process group with a time limit, and cancelling kills the group.

## Containers

The containers run as non-root (uid 1000) with `no-new-privileges` and all capabilities dropped. Files and the worker have read-only root filesystems. Each container has a memory cap, and only Browser and Files publish ports, on 127.0.0.1 only.

Each service receives only the secrets it uses; there is no shared env file. The worker runs ffmpeg and models on files from the web, so it holds only the internal token and sits on an internal-only Docker network with no route to the internet. Even a hostile media file that tricked ffmpeg could reach neither the vault key nor the outside world.

## Reporting

This is a personal project. Please report problems privately to the repository owner.
