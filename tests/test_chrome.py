"""--logged-in, against a scripted fake of the DevTools socket and a local HTTP server.

No test talks to the real automation Chrome: LDL_CDP_URL points at the local server
(or at a closed port), and websocket.create_connection is replaced by FakeChrome.
"""

import http.server
import json
import threading
from collections import deque
from pathlib import Path

import pytest
import websocket

from ldl import chrome, cli
from ldl.chrome import ChromeError, is_amazon

SECRET = "s3cr3t-cookie-value"


# --- a local server: /json/version, /json/close/<id>, and files that record Cookie headers ---


class Server:
    def __init__(self):
        self.seen: list[tuple[str, str, str]] = []  # (method, path, Cookie header)
        self.closed: list[str] = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _answer(self, body: bool):
                outer.seen.append((self.command, self.path, self.headers.get("Cookie", "")))
                if self.path == "/json/version":
                    data, ctype = json.dumps({"webSocketDebuggerUrl": "ws://fake/devtools/browser/x"}).encode(), "application/json"
                elif self.path.startswith("/json/close/"):
                    outer.closed.append(self.path.rsplit("/", 1)[1])
                    data, ctype = b"Target is closing", "text/plain"
                elif self.path.startswith("/files/"):
                    data, ctype = b"x" * 100, "application/octet-stream"
                elif self.path == "/dl":
                    data, ctype = b"y" * 50, "application/octet-stream"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                if self.path == "/dl":
                    self.send_header("Content-Disposition", 'attachment; filename="report.bin"')
                self.end_headers()
                if body:
                    self.wfile.write(data)

            def do_GET(self):
                self._answer(True)

            def do_HEAD(self):
                self._answer(False)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, path, host="127.0.0.1"):
        return f"http://{host}:{self.port}{path}"

    def cookies_for(self, prefix):
        return [c for m, p, c in self.seen if p.startswith(prefix)]


@pytest.fixture
def srv(monkeypatch):
    s = Server()
    monkeypatch.setenv("LDL_CDP_URL", f"http://127.0.0.1:{s.port}")
    yield s
    s.httpd.shutdown()
    s.httpd.server_close()


# --- a fake browser behind the DevTools socket ---


class FakeChrome:
    """Answers the commands chrome.py sends. A page is `hops`: (url, status, headers)
    tuples, redirects first; each document hop is paused at request and response stage."""

    def __init__(self, pages: dict[str, dict], cookies=(), fail: dict | None = None):
        self.pages = pages  # start URL -> {"hops": [...], "html": str}
        self.cookies = list(cookies)
        self.fail = fail or {}  # method -> error message, or "socket" to drop the socket
        self.out: deque = deque()
        self.sent: list[dict] = []
        self.created: list[str] = []
        self.closed: list[str] = []
        self.cookie_urls: list[list[str]] = []
        self.ws_closed = False
        self.dead = False
        self.nav = None

    # websocket-client's interface
    def settimeout(self, t):
        pass

    def recv(self):
        if not self.out:
            raise websocket.WebSocketTimeoutException("nothing")
        msg = self.out.popleft()
        if msg == "drop":
            self.dead = True
            raise websocket.WebSocketConnectionClosedException("gone")
        return json.dumps(msg)

    def close(self):
        self.ws_closed = True

    def send(self, raw):
        if self.dead:
            raise websocket.WebSocketConnectionClosedException("gone")
        msg = json.loads(raw)
        self.sent.append(msg)
        m, p, mid = msg["method"], msg.get("params", {}), msg["id"]
        if m in self.fail:
            if self.fail[m] == "socket":
                self.out.append("drop")
            else:
                self.out.append({"id": mid, "error": {"message": self.fail[m]}})
            return
        reply = lambda result: self.out.append({"id": mid, "result": result})
        if m == "Target.createTarget":
            tid = f"T{len(self.created) + 1}"
            self.created.append(tid)
            reply({"targetId": tid})
        elif m == "Target.attachToTarget":
            self.target = p["targetId"]
            reply({"sessionId": "S-" + p["targetId"]})
        elif m == "Target.closeTarget":
            self.closed.append(p["targetId"])
            reply({"success": True})
        elif m == "Page.navigate":
            self.nav = {"id": mid, "page": self.pages[p["url"]], "hop": 0}
            self._pause("Request")
        elif m == "Fetch.continueRequest":
            self._continued()
        elif m == "Fetch.failRequest":
            self.out.append({"id": self.nav["id"], "result": {"frameId": self.target, "errorText": "net::ERR_BLOCKED_BY_CLIENT"}})
        elif m == "Runtime.evaluate":
            page = self.nav["page"]
            reply({"result": {"type": "object", "value": {"url": page["hops"][-1][0], "html": page["html"]}}})
        elif m == "Network.getCookies":
            self.cookie_urls.append(p["urls"])
            reply({"cookies": self.cookies})
        else:
            reply({})

    def _event(self, method, params):
        self.out.append({"method": method, "params": params, "sessionId": "S-" + self.target})

    def _pause(self, stage):
        url, status, headers = self.nav["page"]["hops"][self.nav["hop"]]
        params = {"requestId": f"r{self.nav['hop']}{stage}", "request": {"url": url}, "frameId": self.target, "resourceType": "Document"}
        if stage == "Response":
            params["responseStatusCode"] = status
            params["responseHeaders"] = [{"name": k, "value": v} for k, v in headers.items()]
        self.nav["stage"] = stage
        self._event("Fetch.requestPaused", params)

    def _continued(self):
        nav = self.nav
        if nav["stage"] == "Request":
            return self._pause("Response")
        status = nav["page"]["hops"][nav["hop"]][1]
        if 300 <= status < 400:
            nav["hop"] += 1
            return self._pause("Request")
        # another tab's event, which must be ignored
        self.out.append({"method": "Page.loadEventFired", "params": {}, "sessionId": "someone-else"})
        self._event("Network.requestWillBeSent", {"requestId": "doc"})
        self._event("Network.loadingFinished", {"requestId": "doc"})
        self.out.append({"id": nav["id"], "result": {"frameId": self.target, "loaderId": "L"}})
        self._event("Page.loadEventFired", {})


HTML = {"Content-Type": "text/html; charset=utf-8"}


def page(url, html):
    return {"hops": [(url, 200, HTML)], "html": html}


@pytest.fixture
def fake(monkeypatch):
    holder = {}

    def install(pages, **kw):
        f = FakeChrome(pages, **kw)
        holder["fake"] = f
        monkeypatch.setattr(chrome.websocket, "create_connection", lambda url, **k: f)
        return f

    monkeypatch.setattr(chrome, "QUIET_S", 0.01)
    return install


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def session_commands(f):
    return [m for m in f.sent if not m["method"].startswith("Target.")]


# --- chrome.load ---


def test_load_opens_own_window_and_closes_it(srv, fake):
    f = fake({"https://site.example/": {"hops": [("https://site.example/", 200, HTML)], "html": "<html><a href='/a.zip'>a</a></html>"}})
    with chrome.load("https://site.example/", 2000) as tab:
        assert tab.html.startswith("<html>") and tab.url == "https://site.example/"
        assert f.closed == []
    assert f.created == ["T1"] and f.closed == ["T1"] and f.ws_closed
    create = next(m for m in f.sent if m["method"] == "Target.createTarget")
    assert create["params"]["newWindow"] is True
    # everything but Target.* goes to our own tab's session, never the browser as a whole
    assert all(m.get("sessionId") == "S-T1" for m in session_commands(f))


def test_window_closed_when_the_page_fails(srv, fake):
    f = fake({"https://site.example/": page("https://site.example/", "<html></html>")}, fail={"Runtime.evaluate": "boom"})
    with pytest.raises(ChromeError, match="boom"):
        with chrome.load("https://site.example/", 2000):
            pass
    assert f.closed == ["T1"] and f.ws_closed


def test_window_closed_over_http_when_the_socket_dies(srv, fake):
    f = fake({"https://site.example/": page("https://site.example/", "<html></html>")}, fail={"Page.enable": "socket"})
    with pytest.raises(ChromeError, match="socket closed"):
        with chrome.load("https://site.example/", 2000):
            pass
    assert srv.closed == ["T1"]


def test_window_closed_on_ctrl_c(srv, fake, monkeypatch):
    f = fake({"https://site.example/": page("https://site.example/", "<html></html>")})

    def interrupt(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(chrome.Chrome, "_wait_quiet", interrupt)
    with pytest.raises(KeyboardInterrupt):
        with chrome.load("https://site.example/", 2000):
            pass
    assert f.closed == ["T1"]


def test_a_file_is_stopped_not_downloaded_by_chrome(srv, fake):
    pdf = {"Content-Type": "application/pdf"}
    f = fake({"https://site.example/r": {"hops": [("https://site.example/r", 200, pdf)], "html": ""}})
    with chrome.load("https://site.example/r", 2000) as tab:
        assert tab.html is None and tab.content_type == "application/pdf"
    assert any(m["method"] == "Fetch.failRequest" for m in f.sent)
    assert f.closed == ["T1"]


def test_http_error_fails_the_page(srv, fake):
    f = fake({"https://site.example/": {"hops": [("https://site.example/", 404, HTML)], "html": ""}})
    with pytest.raises(ChromeError, match="HTTP 404"):
        with chrome.load("https://site.example/", 2000):
            pass
    assert f.closed == ["T1"]


def test_redirect_to_amazon_is_blocked(srv, fake):
    f = fake({"https://short.example/x": {"hops": [("https://short.example/x", 302, {}), ("https://www.amazon.com/dp/1", 200, HTML)], "html": ""}})
    with pytest.raises(ChromeError, match="Amazon"):
        with chrome.load("https://short.example/x", 2000):
            pass
    fails = [m for m in f.sent if m["method"] == "Fetch.failRequest"]
    assert fails and fails[0]["params"]["requestId"] == "r1Request"  # before the request went out
    assert f.closed == ["T1"]


def test_is_amazon():
    for url in ["https://amazon.com/", "https://www.amazon.co.uk/x", "http://smile.amazon.de", "https://amzn.to/abc", "https://a.co/d/1"]:
        assert is_amazon(url), url
    for url in ["https://aws.amazonaws.com/", "https://notamazon.com/", "https://example.com/amazon", None]:
        assert not is_amazon(url), url


def test_to_jar_keeps_domain_path_secure():
    jar = chrome.to_jar(
        [
            {"name": "a", "value": "1", "domain": ".google.com", "path": "/", "secure": True, "expires": -1, "session": True},
            {"name": "b", "value": "2", "domain": "drive.google.com", "path": "/x", "secure": False, "expires": 4102444800.5},
        ]
    )
    a, b = sorted(jar, key=lambda c: c.name)
    assert (a.domain, a.path, a.secure, a.expires) == (".google.com", "/", True, None)
    assert (b.domain, b.path, b.secure, b.expires) == ("drive.google.com", "/x", False, 4102444800)


# --- the CLI ---


def test_amazon_input_refused_before_anything(srv, fake, capsys):
    f = fake({})
    code, out, err = run(capsys, "https://www.amazon.com/gp/your-orders", "--logged-in", "--dry-run")
    assert code == 2 and out == "" and "Amazon is off-limits" in err
    assert f.sent == [] and srv.seen == []


def test_chrome_down_is_a_clear_failure(monkeypatch, capsys):
    monkeypatch.setenv("LDL_CDP_URL", "http://127.0.0.1:9")  # discard port: nothing listens
    code, out, err = run(capsys, "https://site.example/", "--logged-in", "--dry-run")
    assert code == 1 and out == ""
    assert "not answering on http://127.0.0.1:9" in err and "launch_chrome.sh" in err
    assert "Traceback" not in err


def test_logged_in_conflicts_with_render():
    for flag in ("--render", "--no-render"):
        with pytest.raises(SystemExit) as e:
            cli.main(["https://site.example/", "--logged-in", flag])
        assert e.value.code == 2


def test_cookies_reach_downloads_and_probes_but_not_disk_or_stderr(srv, fake, capsys, tmp_path):
    start = "https://site.example/files"
    html = (
        f"<html><a href='{srv.url('/files/a.bin')}'>a</a>"
        f"<a href='{srv.url('/files/b.bin', host='localhost')}'>b on another host</a>"
        f"<a href='{srv.url('/dl')}'>download</a>"
        f"<a href='https://elsewhere.example/page'>about</a></html>"
    )
    f = fake(
        {start: {"hops": [(start, 200, HTML)], "html": html}},
        cookies=[{"name": "sid", "value": SECRET, "domain": "127.0.0.1", "path": "/", "secure": False, "expires": -1, "session": True}],
    )
    out_dir = tmp_path / "out"
    code, out, err = run(capsys, start, "--logged-in", "--probe", "--match", "files|/dl", "-o", str(out_dir))
    assert code == 0, err

    # cookies asked for the page and the links it keeps or probes, not the unrelated one
    asked = f.cookie_urls[0]
    assert asked[0] == start and srv.url("/dl") in asked and srv.url("/files/a.bin") in asked
    assert "https://elsewhere.example/page" not in asked

    # sent where the domain matches: the probe (HEAD) and both downloads on 127.0.0.1
    assert srv.cookies_for("/files/a.bin") == [f"sid={SECRET}"]
    assert all(SECRET in c for c in srv.cookies_for("/dl")) and len(srv.cookies_for("/dl")) == 2
    # ... and nowhere else
    assert [c for m, p, c in srv.seen if p == "/files/b.bin"] == [""]

    assert sorted(p.name for p in out_dir.iterdir()) == ["a.bin", "b.bin", "ldl-manifest.jsonl", "report.bin"]
    assert SECRET not in (out_dir / "ldl-manifest.jsonl").read_text()
    assert SECRET not in err and SECRET not in out
    assert f.closed == ["T1"]


def test_next_pages_load_in_chrome_too(srv, fake, capsys):
    p1, p2 = "https://site.example/1", "https://site.example/2"
    f = fake(
        {
            p1: {"hops": [(p1, 200, HTML)], "html": "<a href='/f/1.zip'>1</a><a rel='next' href='/2'>Next</a>"},
            p2: {"hops": [(p2, 200, HTML)], "html": "<a href='/f/2.zip'>2</a>"},
        }
    )
    code, out, err = run(capsys, p1, "--logged-in", "--pages", "2", "--dry-run")
    assert code == 0, err
    assert out.splitlines() == ["https://site.example/f/1.zip", "https://site.example/f/2.zip"]
    assert f.created == ["T1", "T2"] and f.closed == ["T1", "T2"]


def test_file_url_becomes_a_direct_link(srv, fake, capsys):
    url = "https://site.example/get?id=1"
    f = fake({url: {"hops": [(url, 200, {"Content-Type": "application/zip"})], "html": ""}})
    code, out, err = run(capsys, url, "--logged-in", "--dry-run")
    assert code == 0 and out.splitlines() == [url]
    assert "not HTML" in err and f.closed == ["T1"]
    assert f.cookie_urls == [[url]]  # cookies are still taken for a file


def test_file_url_downloads_with_cookies(srv, fake, capsys, tmp_path):
    # like a Drive uc?export=download link: a URL INPUT that is a file, behind a login
    url = srv.url("/dl")
    fake(
        {url: {"hops": [(url, 200, {"Content-Type": "application/octet-stream", "Content-Disposition": "attachment"})], "html": ""}},
        cookies=[{"name": "sid", "value": SECRET, "domain": "127.0.0.1", "path": "/", "secure": False, "expires": -1, "session": True}],
    )
    code, out, err = run(capsys, url, "--logged-in", "-o", str(tmp_path / "out"))
    assert code == 0, err
    assert srv.cookies_for("/dl") == [f"sid={SECRET}"]
    assert (tmp_path / "out" / "report.bin").stat().st_size == 50


def test_logged_in_scrapes_urls_yt_dlp_would_claim(srv, fake, capsys):
    # yt-dlp claims every drive.google.com link as a video; --logged-in loads it instead
    url = "https://drive.google.com/uc?export=download&id=abc"
    f = fake({url: {"hops": [(url, 200, {"Content-Type": "text/plain"})], "html": ""}})
    code, out, err = run(capsys, url, "--logged-in", "--dry-run")
    assert code == 0 and out.splitlines() == [url]
    assert "yt-dlp" not in err and f.created == ["T1"]
