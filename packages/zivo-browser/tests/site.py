"""A tiny local website the tests drive: a search that calls a JSON API, a sign-in, a popup."""

from __future__ import annotations

import json
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

# Names that a cut at 60, 100 or 120 UTF-16 units would split in the middle of an emoji (a surrogate pair).
EMOJI = """<!doctype html><html><head><title>Emoji</title></head><body>
<button>{}</button><a href="/">{}</a><p>{}</p></body></html>""".format("a" * 99 + "\U0001F602" * 3, "b" * 59 + "\U0001F525" * 3, "c" * 119 + "\U0001F680" * 3)

PRODUCTS = [
    {"id": 101, "name": "Red kettle", "price": 30},
    {"id": 102, "name": "Blue kettle", "price": 35},
    {"id": 103, "name": "Green teapot", "price": 22},
]

HOME = """<!doctype html><html><head><title>Test Shop</title></head><body>
<h1>Test Shop</h1>
<nav><a href="/products/101">Red kettle page</a> <a href="/popup" target="_blank">Open help</a></nav>
<form id="search"><input aria-label="Search" name="q"><button type="submit">Go</button></form>
<select aria-label="Sort"><option value="price">Price</option><option value="name">Name</option></select>
<ul id="results"></ul>
<p id="long">%s</p>
<script>
document.getElementById('search').addEventListener('submit', async (e) => {
  e.preventDefault();
  const q = new FormData(e.target).get('q');
  const r = await fetch('/api/search?q=' + encodeURIComponent(q) + '&page=1');
  const data = await r.json();
  document.getElementById('results').innerHTML =
    data.results.map(p => '<li><a href="/products/' + p.id + '">' + p.name + '</a></li>').join('') +
    '<li>' + data.total + ' found</li>';
});
</script></body></html>""" % ("lorem ipsum " * 50)

PRODUCT = "<!doctype html><html><head><title>%s</title></head><body><h1>%s</h1><p>Price: %s</p></body></html>"
LOGIN = """<!doctype html><html><head><title>Sign in</title></head><body>
<form method="post" action="/login"><input aria-label="User" name="user"><input type="password" aria-label="Password" name="pw">
<button type="submit">Sign in</button></form></body></html>"""
ACCOUNT = "<!doctype html><html><head><title>Account</title></head><body><h1>Signed in as %s</h1></body></html>"
TOOLS = """<!doctype html><html><head><title>Tools</title></head><body>
<button onclick="document.getElementById('out').textContent = confirm('Delete it?') ? 'deleted' : 'kept'">Delete</button>
<button onclick="document.getElementById('out').textContent = 'name=' + prompt('Your name?', 'anon')">Name</button>
<button onclick="alert('Saved!'); document.getElementById('out').textContent = 'after alert'">Save</button>
<input type="file" aria-label="Attach" onchange="this.files[0].text().then(t => document.getElementById('out').textContent = this.files[0].name + ':' + t)">
<a href="/report.csv">Download report</a>
<p id="out">idle</p>
<script>console.error('tools page error marker'); fetch('/api/search?q=red');</script>
</body></html>"""
DRAG = """<!doctype html><html><head><title>Drag</title></head><body style="margin:40px">
<input type="range" aria-label="Volume" min="0" max="100" value="0" style="width:400px"
  oninput="document.getElementById('vol').textContent = this.value">
<p>Volume: <span id="vol">0</span></p>
<div id="card" style="width:80px;height:40px;background:#c33;position:absolute;left:40px;top:150px">Card</div>
<div id="zone" style="width:200px;height:120px;border:2px dashed #333;position:absolute;left:400px;top:130px">Drop here</div>
<p id="dropped" style="position:absolute;top:300px">not dropped</p>
<script>
const card = document.getElementById('card'); let dragging = false;
card.addEventListener('mousedown', () => { dragging = true; });
document.addEventListener('mousemove', (e) => { if (dragging) { card.style.left = (e.clientX - 40) + 'px'; card.style.top = (e.clientY - 20) + 'px'; } });
document.addEventListener('mouseup', (e) => {
  if (!dragging) return; dragging = false;
  const z = document.getElementById('zone').getBoundingClientRect();
  if (e.clientX > z.left && e.clientX < z.right && e.clientY > z.top && e.clientY < z.bottom)
    document.getElementById('dropped').textContent = 'dropped in zone';
});
</script></body></html>"""
POPUP = "<!doctype html><html><head><title>Help</title></head><body><h1>Help page</h1></body></html>"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_: object) -> None:  # quiet
        pass

    def _send(self, status: int, body: str, ctype: str = "text/html; charset=utf-8",
              headers: dict[str, str] | None = None) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/":
            self._send(200, HOME)
        elif url.path == "/api/search":
            q = parse_qs(url.query).get("q", [""])[0].lower()
            hits = [p for p in PRODUCTS if q in p["name"].lower()]
            self._send(200, json.dumps({"results": hits, "total": len(hits)}), "application/json")
        elif url.path.startswith("/products/"):
            pid = url.path.rsplit("/", 1)[-1]
            product = next((p for p in PRODUCTS if str(p["id"]) == pid), None)
            if product:
                self._send(200, PRODUCT % (product["name"], product["name"], product["price"]))
            else:
                self._send(404, PRODUCT % ("Not found", "Not found", "-"))
        elif url.path == "/login":
            self._send(200, LOGIN)
        elif url.path == "/account":
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            if "sid" in cookie:
                self._send(200, ACCOUNT % cookie["sid"].value)
            else:
                self._send(302, "", headers={"Location": "/login"})
        elif url.path == "/tools":
            self._send(200, TOOLS)
        elif url.path == "/report.csv":
            self._send(200, "id,name\n1,Red kettle\n", "text/csv", {"Content-Disposition": 'attachment; filename="report.csv"'})
        elif url.path == "/emoji":
            self._send(200, EMOJI)
        elif url.path == "/drag":
            self._send(200, DRAG)
        elif url.path == "/popup":
            self._send(200, POPUP)
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode()
        form = parse_qs(raw)
        if self.path == "/login":
            user = form.get("user", ["?"])[0]
            expires = "Wed, 01 Jan 2100 00:00:00 GMT"
            self._send(302, "", headers={"Location": "/account", "Set-Cookie": f"sid={user}; Path=/; Expires={expires}"})
        elif self.path == "/api/echo":
            self._send(200, json.dumps({"got": raw, "type": self.headers.get("Content-Type", "")}), "application/json")
        else:
            self._send(404, "not found", "text/plain")


class Site:
    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> Site:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.server.shutdown()
        self.server.server_close()
