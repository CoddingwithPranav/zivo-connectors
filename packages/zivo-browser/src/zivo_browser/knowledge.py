"""What the browser has learned about each site, kept between sessions.

One JSON file per host under `<home>/sites/`. Three kinds of knowledge:

- **endpoints** - learned automatically. Every JSON reply a site's own pages
  fetch (XHR / fetch) is reduced to a signature: method, path with ids folded
  to `:id`, the query keys, and the reply's *shape* (keys and value types,
  never values). Next time, Claude can call the API with `fetch` instead of
  clicking through the UI.
- **notes** - free text Claude writes: "search box is the second textbox",
  "results paginate with ?page=".
- **recipes** - named step lists Claude writes after finishing a task, so the
  same task next time is a replay, not an exploration.

No cookies, tokens, header values or response values are ever stored.
"""

from __future__ import annotations

import ipaddress
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .engine.network_log import shape

MAX_ENDPOINTS = 300
MAX_NOTES = 100
_ID_SEGMENT = re.compile(
    r"^(\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,}|[A-Za-z0-9_-]{24,})$",
    re.IGNORECASE,
)
_NOISE_HOSTS = re.compile(
    r"(google-analytics|googletagmanager|doubleclick|facebook\.net|hotjar|segment\.(io|com)|sentry\.io|"
    r"datadoghq|newrelic|clarity\.ms|mixpanel|amplitude|intercom|optimizely|branch\.io|adservice)",
    re.IGNORECASE,
)


def host_of(url_or_host: str) -> str:
    """`https://www.example.com/x` and `www.example.com` both -> `example.com`."""
    text = url_or_host.strip()
    host = urlsplit(text if "//" in text else f"//{text}").hostname or text
    return host.lower().removeprefix("www.")


def site_of(host: str) -> str:
    """The registrable-ish site a host belongs to: `api.github.com` -> `github.com`.

    A heuristic (last two labels, three for `co.uk`-style suffixes) - good
    enough to file an API host's endpoints under the site that called it.
    """
    host = host_of(host)
    if host == "localhost" or host.endswith(".localhost") or _is_ip(host):
        return host
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "gov", "ac", "edu"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def fold_path(path: str) -> str:
    return "/".join(":id" if _ID_SEGMENT.match(seg) else seg for seg in path.split("/")) or "/"


class Knowledge:
    def __init__(self, root: Path) -> None:
        self.root = root / "sites"
        self.root.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, dict[str, Any]] = {}
        self._dirty: set[str] = set()

    # -- storage -------------------------------------------------------------

    def _path(self, site: str) -> Path:
        return self.root / f"{re.sub(r'[^a-z0-9.-]', '_', site)}.json"

    def load(self, site: str) -> dict[str, Any]:
        site = site_of(site)
        if site not in self._cache:
            path = self._path(site)
            data: dict[str, Any] = {}
            if path.exists():
                try:
                    data = json.loads(path.read_text())
                except (OSError, json.JSONDecodeError):
                    data = {}
            data.setdefault("site", site)
            data.setdefault("notes", [])
            data.setdefault("recipes", {})
            data.setdefault("endpoints", {})
            self._cache[site] = data
        return self._cache[site]

    def save(self, site: str) -> None:
        site = site_of(site)
        data = self.load(site)
        path = self._path(site)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        tmp.replace(path)
        self._dirty.discard(site)

    def flush(self) -> None:
        for site in list(self._dirty):
            self.save(site)

    def sites(self) -> list[str]:
        return sorted(p.stem for p in self.root.glob("*.json"))

    # -- learning from traffic ---------------------------------------------------

    def observe(self, page_url: str, method: str, url: str, status: int, content_type: str, body: Any) -> None:
        """Record one JSON reply a page received. Called from the response listener."""
        parts = urlsplit(url)
        if not parts.hostname or _NOISE_HOSTS.search(parts.hostname):
            return
        page_site = site_of(page_url) if page_url.startswith("http") else site_of(parts.hostname)
        # Only the page's own site and its API subdomains: third parties are noise.
        if site_of(parts.hostname) != page_site:
            return
        data = self.load(page_site)
        endpoints: dict[str, Any] = data["endpoints"]
        sig = f"{method.upper()} {host_of(parts.hostname)}{fold_path(parts.path)}"
        entry = endpoints.get(sig)
        now = int(time.time())
        if entry is None:
            if len(endpoints) >= MAX_ENDPOINTS:
                oldest = min(endpoints, key=lambda k: endpoints[k].get("last_seen", 0))
                endpoints.pop(oldest)
            entry = endpoints[sig] = {"first_seen": now, "hits": 0, "query": [], "example_url": url[:300]}
        entry["hits"] += 1
        entry["last_seen"] = now
        entry["status"] = status
        entry["content_type"] = content_type.split(";")[0]
        entry["query"] = sorted(set(entry["query"]) | {k for k, _ in parse_qsl(parts.query)})[:30]
        if body is not None:
            text = json.dumps(shape(body), separators=(",", ":"))
            entry["shape"] = text if len(text) <= 1500 else text[:1500] + "…"
        self._dirty.add(page_site)

    # -- what Claude writes ----------------------------------------------------

    def add_note(self, site: str, note: str) -> None:
        data = self.load(site)
        note = note.strip()
        if note and note not in data["notes"]:
            data["notes"].append(note)
            data["notes"] = data["notes"][-MAX_NOTES:]
        self.save(site)

    def set_recipe(self, site: str, name: str, steps: str, script: list[dict[str, Any]] | None = None) -> None:
        entry: dict[str, Any] = {"steps": steps.strip(), "saved": int(time.time())}
        if script:
            entry["script"] = script
        self.load(site)["recipes"][name.strip()] = entry
        self.save(site)

    def recipe(self, site: str, name: str) -> dict[str, Any] | None:
        return self.load(site)["recipes"].get(name.strip())

    def forget(self, site: str, what: str) -> bool:
        data = self.load(site)
        hit = False
        if what in data["recipes"]:
            data["recipes"].pop(what)
            hit = True
        if what in data["notes"]:
            data["notes"].remove(what)
            hit = True
        if what in data["endpoints"]:
            data["endpoints"].pop(what)
            hit = True
        if what == "*":
            data.update(notes=[], recipes={}, endpoints={})
            hit = True
        self.save(site)
        return hit

    # -- reading -----------------------------------------------------------------

    def brief(self, site: str) -> str:
        """A few lines shown on every visit: what is known, without the bulk."""
        data = self.load(site)
        if not (data["notes"] or data["recipes"] or data["endpoints"]):
            return ""
        lines = [f"Known about {data['site']}:"]
        for note in data["notes"][-8:]:
            lines.append(f"  note: {note}")
        if data["recipes"]:
            lines.append("  recipes: " + ", ".join(sorted(data["recipes"])))
        if data["endpoints"]:
            lines.append(f"  {len(data['endpoints'])} JSON endpoints learned (site_knowledge for details; call them with fetch)")
        return "\n".join(lines)

    def full(self, site: str, filter_text: str = "") -> str:
        data = self.load(site)
        out = [f"# {data['site']}"]
        if data["notes"]:
            out.append("\n## Notes")
            out += [f"- {n}" for n in data["notes"]]
        if data["recipes"]:
            out.append("\n## Recipes")
            for name, recipe in sorted(data["recipes"].items()):
                out.append(f"### {name}\n{recipe['steps']}")
        endpoints = data["endpoints"]
        if filter_text:
            endpoints = {k: v for k, v in endpoints.items() if filter_text.lower() in k.lower()}
        if endpoints:
            out.append("\n## JSON endpoints (learned from traffic; shapes only, no values)")
            for sig, e in sorted(endpoints.items(), key=lambda kv: -kv[1].get("hits", 0)):
                query = f" ?{'&'.join(e['query'])}" if e.get("query") else ""
                out.append(f"- `{sig}`{query} -> {e.get('status')} ({e.get('hits')}x)")
                if e.get("shape"):
                    out.append(f"  shape: {e['shape']}")
        if len(out) == 1:
            out.append("Nothing learned yet. Browse the site; endpoints are recorded automatically.")
        return "\n".join(out)
