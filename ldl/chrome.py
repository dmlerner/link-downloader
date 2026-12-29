"""--logged-in: load a page in Alex's logged-in automation Chrome over CDP.

See docs/plan.md, extra 4. That Chrome (CDP http://127.0.0.1:9333, profile
~/.config/chrome-automation) is shared with his cron jobs and other agents, so this module:

- opens its own window (`Target.createTarget`, `newWindow`) and always closes it, and never
  touches another tab;
- never starts, stops, restarts or reconfigures that Chrome: everything it switches on
  (Page, Network, Fetch) is scoped to its own tab's session;
- refuses amazon hosts, and blocks any document load in its tab that goes to one;
- stops the main document when it is a file rather than a page (Chrome would otherwise save
  it into that profile's download folder) and reports it as one instead;
- hands back cookies only in memory, as a `requests` cookie jar.

`LDL_CDP_URL` overrides the address (tests).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests
import websocket
from requests.cookies import RequestsCookieJar, create_cookie

from .inputs import HTML_TYPES

DEFAULT_CDP_URL = "http://127.0.0.1:9333"
LAUNCHER = "~/Drive/life/devtools/automation-chrome/bin/launch_chrome.sh"
QUIET_S = 0.5  # the network must be idle this long after the load event
NAV_TIMEOUT_S = 60  # Page.navigate (redirects, a slow server) before giving up
COMMAND_TIMEOUT_S = 15


class ChromeError(Exception):
    """The automation Chrome is not answering, or the page failed to load in it."""


def cdp_url() -> str:
    return os.environ.get("LDL_CDP_URL", DEFAULT_CDP_URL).rstrip("/")


def is_amazon(url: str | None) -> bool:
    """Amazon is off-limits to all automation: amazon.<tld>, its subdomains, amzn.*, a.co."""
    host = (urlsplit(url or "").hostname or "").lower().rstrip(".")
    labels = host.split(".")
    return host == "a.co" or any(l in ("amazon", "amzn") for l in labels[:-1])


def to_jar(cookies: list[dict]) -> RequestsCookieJar:
    """CDP cookies as a requests jar, keeping domain, path and secure so requests sends
    each one only where Chrome would."""
    jar = RequestsCookieJar()
    for c in cookies:
        expires = None if c.get("session") or c.get("expires", -1) < 0 else int(c["expires"])
        jar.set_cookie(
            create_cookie(
                c["name"],
                c["value"],
                domain=c["domain"],
                path=c.get("path") or "/",
                secure=bool(c.get("secure")),
                expires=expires,
                rest={"HttpOnly": None} if c.get("httpOnly") else {},
            )
        )
    return jar


def _header(headers: list[dict] | None, name: str) -> str:
    for h in headers or []:
        if h.get("name", "").lower() == name:
            return h.get("value", "")
    return ""


class _Timeout(Exception):
    pass


@dataclass
class Tab:
    """One page loaded in its own window. `html` is None when the URL is a file; then
    `content_type` says what it is."""

    url: str  # final URL after redirects
    html: str | None
    content_type: str = ""
    _chrome: "Chrome | None" = field(default=None, repr=False)

    def cookies(self, urls: list[str]) -> RequestsCookieJar:
        """Chrome's cookies for these URLs (and only these)."""
        urls = list(dict.fromkeys(u for u in urls if urlsplit(u).scheme.lower() in ("http", "https")))
        if not urls or self._chrome is None:
            return RequestsCookieJar()
        got = self._chrome.command("Network.getCookies", {"urls": urls})
        return to_jar(got.get("cookies", []))


class Chrome:
    """`with Chrome(url, wait_ms) as tab:` loads url in a new window of the automation
    Chrome, and closes that window on the way out, whatever happened."""

    def __init__(self, url: str, wait_ms: int):
        self.url = url
        self.wait_s = wait_ms / 1000
        self.base = cdp_url()
        self.ws = None
        self.target = None  # targetId of our window; also its main frame's id
        self.session = None
        self.next_id = 0
        # what our tab's events have told us
        self.loaded = False
        self.inflight: set[str] = set()
        self.last_activity = 0.0
        self.status = 0
        self.content_type = ""
        self.file_type: str | None = None  # set when the main document turned out to be a file
        self.blocked: str | None = None  # an amazon URL the main frame tried to load

    # --- plumbing ---

    def _connect(self) -> None:
        try:
            with requests.Session() as s:
                s.trust_env = False  # never through a proxy to localhost
                info = s.get(f"{self.base}/json/version", timeout=5).json()
            ws_url = info["webSocketDebuggerUrl"]
        except (requests.RequestException, ValueError, KeyError) as e:
            raise ChromeError(
                f"the logged-in automation Chrome is not answering on {self.base} "
                f"({e.__class__.__name__}); start it with {LAUNCHER}"
            ) from e
        try:
            self.ws = websocket.create_connection(ws_url, timeout=COMMAND_TIMEOUT_S, suppress_origin=True)
        except (OSError, websocket.WebSocketException) as e:
            raise ChromeError(f"cannot open the DevTools socket at {ws_url}: {e}") from e

    def _send(self, method: str, params: dict | None = None, session: bool = True) -> int:
        self.next_id += 1
        msg = {"id": self.next_id, "method": method, "params": params or {}}
        if session and self.session:
            msg["sessionId"] = self.session
        try:
            self.ws.send(json.dumps(msg))
        except (OSError, websocket.WebSocketException) as e:
            raise ChromeError(f"DevTools socket closed during {method}: {e}") from e
        return self.next_id

    def _recv(self, deadline: float) -> dict:
        left = deadline - time.monotonic()
        if left <= 0:
            raise _Timeout
        self.ws.settimeout(left)
        try:
            raw = self.ws.recv()
        except websocket.WebSocketTimeoutException:
            raise _Timeout
        except (OSError, websocket.WebSocketException) as e:
            raise ChromeError(f"DevTools socket closed: {e}") from e
        return json.loads(raw)

    def command(self, method: str, params: dict | None = None, session: bool = True, timeout: float = COMMAND_TIMEOUT_S) -> dict:
        """Send a command and wait for its answer, handling events that arrive meanwhile."""
        mid = self._send(method, params, session)
        deadline = time.monotonic() + timeout
        while True:
            try:
                msg = self._recv(deadline)
            except _Timeout:
                raise ChromeError(f"{method}: no answer in {timeout:.0f} s")
            if msg.get("id") == mid:
                if "error" in msg:
                    raise ChromeError(f"{method}: {msg['error'].get('message', msg['error'])}")
                return msg.get("result", {})
            if "method" in msg:
                self._event(msg)

    def _pump(self, until) -> None:
        """Handle events until `until()` is true. Raises _Timeout at its own deadline."""
        while not until():
            msg = self._recv(self.deadline)
            if "method" in msg:
                self._event(msg)

    # --- events from our tab ---

    def _event(self, msg: dict) -> None:
        if msg.get("sessionId") != self.session:
            return  # never act on another tab's events
        method, p = msg["method"], msg.get("params", {})
        now = time.monotonic()
        if method == "Fetch.requestPaused":
            self._paused(p)
        elif method == "Network.requestWillBeSent":
            self.inflight.add(p["requestId"])
            self.last_activity = now
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            self.inflight.discard(p["requestId"])
            self.last_activity = now
        elif method == "Page.loadEventFired":
            self.loaded = True
            self.last_activity = now

    def _paused(self, p: dict) -> None:
        """A document request in our tab, paused before it is sent and again once its
        headers are in. Amazon is blocked; a main document that is a file is stopped."""
        rid, url = p["requestId"], p["request"]["url"]
        main = p.get("frameId") == self.target
        at_response = "responseStatusCode" in p or "responseErrorReason" in p
        if is_amazon(url):
            if main:
                self.blocked = url
            self._send("Fetch.failRequest", {"requestId": rid, "errorReason": "BlockedByClient"})
            return
        if at_response and "responseStatusCode" in p:
            status = p["responseStatusCode"]
            headers = p.get("responseHeaders")
            ctype = _header(headers, "content-type").split(";")[0].strip().lower()
            attachment = "attachment" in _header(headers, "content-disposition").lower()
            if 300 <= status < 400:
                pass  # a redirect; the next hop is paused in its turn
            elif attachment or (status < 400 and ctype and ctype not in HTML_TYPES):
                if main:
                    self.file_type = ctype or "application/octet-stream"
                    self.url = url
                self._send("Fetch.failRequest", {"requestId": rid, "errorReason": "BlockedByClient"})
                return
            elif main:
                self.status, self.content_type, self.url = status, ctype, url
        self._send("Fetch.continueRequest", {"requestId": rid})

    # --- the window ---

    def __enter__(self) -> Tab:
        if is_amazon(self.url):
            raise ChromeError(f"refusing {self.url}: Amazon is off-limits to automation")
        self._connect()
        try:
            return self._load()
        except BaseException:
            self._close()
            raise

    def __exit__(self, *exc) -> None:
        self._close()

    def _load(self) -> Tab:
        got = self.command(
            "Target.createTarget", {"url": "about:blank", "newWindow": True, "background": True}, session=False
        )
        self.target = got["targetId"]
        got = self.command("Target.attachToTarget", {"targetId": self.target, "flatten": True}, session=False)
        self.session = got["sessionId"]
        self.command("Page.enable")
        self.command("Network.enable")
        self.command(
            "Fetch.enable",
            {
                "patterns": [
                    {"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"},
                    {"urlPattern": "*", "resourceType": "Document", "requestStage": "Response"},
                ]
            },
        )
        start = self.url
        nav = self.command("Page.navigate", {"url": start}, timeout=NAV_TIMEOUT_S)
        if self.blocked:
            raise ChromeError(f"{start} went to {self.blocked}: Amazon is off-limits to automation")
        if self.file_type:
            return Tab(self.url, None, self.file_type, self)
        if nav.get("errorText"):
            raise ChromeError(f"{nav['errorText']} loading {start}")
        if self.status >= 400:
            raise ChromeError(f"HTTP {self.status} for {self.url}")

        # The load event, then a quiet network, all within --render-wait.
        self.deadline = time.monotonic() + self.wait_s
        self.last_activity = time.monotonic()
        try:
            self._pump(lambda: self.loaded)
            self._wait_quiet()
        except _Timeout:
            pass  # take the DOM as it is
        if self.blocked:
            raise ChromeError(f"{start} went to {self.blocked}: Amazon is off-limits to automation")
        got = self.command(
            "Runtime.evaluate",
            {"expression": "({url: location.href, html: document.documentElement.outerHTML})", "returnByValue": True},
        )
        value = got.get("result", {}).get("value") or {}
        if not value.get("html"):
            raise ChromeError(f"no DOM from {start}")
        return Tab(value.get("url") or self.url, value["html"], self.content_type or "text/html", self)

    def _wait_quiet(self) -> None:
        """Handle events until nothing has been in flight for QUIET_S. Raises _Timeout at
        the deadline."""
        while True:
            idle = time.monotonic() - self.last_activity
            if not self.inflight and idle >= QUIET_S:
                return
            wake = time.monotonic() + (QUIET_S if self.inflight else QUIET_S - idle)
            try:
                msg = self._recv(min(self.deadline, wake))
            except _Timeout:
                if time.monotonic() >= self.deadline:
                    raise
                continue
            if "method" in msg:
                self._event(msg)

    def _close(self) -> None:
        """Close our window: over the socket, else over HTTP. Never any other target."""
        if self.target is not None:
            closed = False
            if self.ws is not None:
                try:
                    self.session = None  # Target.closeTarget is a browser command
                    self.command("Target.closeTarget", {"targetId": self.target}, session=False, timeout=5)
                    closed = True
                except ChromeError:
                    pass
            if not closed:
                try:
                    with requests.Session() as s:
                        s.trust_env = False
                        s.get(f"{self.base}/json/close/{self.target}", timeout=5)
                except requests.RequestException:
                    pass
            self.target = None
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None


def load(url: str, wait_ms: int) -> Chrome:
    """`with chrome.load(url, wait_ms) as tab:` -- see Chrome."""
    return Chrome(url, wait_ms)
