"""Turn each INPUT argument into pages to scrape or links to act on directly.

See the INPUT table in docs/plan.md.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

import requests

from .extract import Link, classify_direct, links_from_text

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)
# Sent instead when Cloudflare answers the browser User-Agent with a challenge (SourceForge
# does: a Chrome User-Agent without Chrome's TLS fingerprint looks like a bot).
PLAIN_USER_AGENT = requests.utils.default_user_agent()
TIMEOUT = 30
HTML_TYPES = ("text/html", "application/xhtml+xml")

_HTML_SNIFF_RE = re.compile(r"<(?:!doctype\s+html|html[\s>]|head[\s>]|body[\s>]|a\s)", re.I)


class UsageError(Exception):
    """A bad INPUT argument. The CLI exits 2."""


@dataclass
class Page:
    """A page to scrape. `html` is None until it is fetched (URL inputs)."""

    url: str | None  # the page's URL, used to resolve relative links (None for local source)
    html: str | None = None
    label: str = ""  # how to name it in messages


@dataclass
class Inputs:
    pages: list[Page] = field(default_factory=list)
    direct: list[Link] = field(default_factory=list)


def looks_like_html(text: str) -> bool:
    return bool(_HTML_SNIFF_RE.search(text[:65536]))


def is_url(arg: str) -> bool:
    return arg.lower().startswith(("http://", "https://"))


def _from_text(text: str, label: str, base: str | None, out: Inputs) -> None:
    if looks_like_html(text):
        out.pages.append(Page(url=base, html=text, label=label))
    else:
        out.direct.extend(links_from_text(text))


def read_inputs(args: list[str], base: str | None = None, stdin: TextIO | None = None) -> Inputs:
    """Sort INPUT arguments into pages and direct links. URL pages are not fetched here."""
    out = Inputs()
    for arg in args:
        if arg == "-":
            _from_text((stdin or sys.stdin).read(), "stdin", base, out)
        elif arg.lower().startswith("magnet:"):
            out.direct.append(Link(url=arg.strip(), kind="magnet"))
        elif is_url(arg):
            out.pages.append(Page(url=arg, label=arg))
        else:
            path = Path(arg)
            if not path.is_file():
                raise UsageError(f"not a URL, magnet link or readable file: {arg}")
            _from_text(path.read_text(errors="replace"), arg, base, out)
    return out


@dataclass
class Fetched:
    url: str  # final URL after redirects
    html: str | None  # None when the response is not HTML
    content_type: str


def is_challenge(r: requests.Response) -> bool:
    """A Cloudflare bot challenge ("Just a moment..."), not a real answer."""
    return r.status_code in (403, 503) and r.headers.get("cf-mitigated", "").lower() == "challenge"


def request(
    session: requests.Session, url: str, method: str = "GET", headers: dict | None = None, **kw
) -> requests.Response:
    """One request with the browser User-Agent (plus `headers`). If Cloudflare answers it
    with a challenge, ask once more with requests' own User-Agent, which it lets through."""
    h = {"User-Agent": USER_AGENT, **(headers or {})}
    r = session.request(method, url, headers=h, timeout=TIMEOUT, **kw)
    if is_challenge(r):
        r.close()
        r = session.request(method, url, headers={**h, "User-Agent": PLAIN_USER_AGENT}, timeout=TIMEOUT, **kw)
    return r


def fetch(url: str, session: requests.Session | None = None) -> Fetched:
    """GET a page. A non-HTML response is not read (it is a file to download)."""
    s = session or requests.Session()
    with request(s, url, stream=True) as r:
        r.raise_for_status()
        ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype and ctype not in HTML_TYPES:
            return Fetched(url=r.url, html=None, content_type=ctype)
        r.encoding = r.encoding or r.apparent_encoding
        return Fetched(url=r.url, html=r.text, content_type=ctype)


def direct_link(url: str, content_type: str = "") -> Link:
    """A URL that answered with something other than HTML: act on it as is."""
    if content_type == "application/x-bittorrent":
        return Link(url=url, kind="torrent")
    return Link(url=url, kind=classify_direct(url))
