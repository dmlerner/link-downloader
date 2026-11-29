"""--probe: ask the server what an extension-less `page` link really is.

See docs/plan.md, extra 2. Download buttons such as ``/download?id=123`` or SourceForge's
``.../file.tar.gz/download`` classify as `page` from their URL alone. A HEAD request
(or, when HEAD is refused, a GET closed after the headers) tells them apart:

- a redirect to ``magnet:`` -> magnet (the link becomes that magnet)
- ``application/x-bittorrent``, or a final URL or file name ending ``.torrent`` -> torrent
  (the link becomes the final URL)
- ``Content-Disposition: attachment`` or a file name in it, or any non-HTML
  Content-Type -> file (the link keeps its URL, so the download manifest stays stable)
- anything else, or no answer -> still a page

Probes send no Referer, and links they reclassify are downloaded without one: given its own
page as Referer, SourceForge answers ``/download`` with an HTML "your download will start"
page instead of the redirect to a mirror.
"""

from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from urllib.parse import urljoin, urlsplit

import requests

from .download import name_from_disposition, name_from_url
from .extract import Filters, Link, filter_links, path_ext
from .inputs import HTML_TYPES, request

DEFAULT_MAX = 100
MAX_REDIRECTS = 10


def err(msg: str) -> None:
    print(f"ldl: {msg}", file=sys.stderr)


@dataclass(frozen=True)
class Answer:
    kind: str  # file / magnet / torrent / page
    url: str  # what to act on: the magnet, the final .torrent URL, or the link's own URL
    name: str | None = None  # the server's file name, for --ext


class ProbeError(Exception):
    pass


def _follow(
    session: requests.Session, method: str, url: str, headers: dict, cookies=None
) -> tuple[requests.Response | None, str]:
    """`method` with redirects followed by hand, so a redirect to magnet: can be seen
    (requests would refuse it). Returns (final response, final URL), or (None, magnet URI)."""
    for _ in range(MAX_REDIRECTS + 1):
        r = request(session, url, method=method, headers=headers, allow_redirects=False, stream=True, cookies=cookies)
        location = r.headers.get("Location")
        if not (r.is_redirect and location):
            return r, url
        r.close()
        nxt = urljoin(url, location.strip())
        scheme = urlsplit(nxt).scheme.lower()
        if scheme == "magnet":
            return None, nxt
        if scheme not in ("http", "https"):
            raise ProbeError(f"redirect to {scheme}:")
        url = nxt
    raise ProbeError("too many redirects")


def answer_from(r: requests.Response, url: str, final: str) -> Answer:
    """Classify a response's headers. `url` is the link probed, `final` where it ended up."""
    ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
    disposition = r.headers.get("Content-Disposition") or ""
    given = name_from_disposition(disposition)
    name = given or name_from_url(final)
    if ctype == "application/x-bittorrent" or path_ext(final) == ".torrent" or name.lower().endswith(".torrent"):
        return Answer("torrent", final, name)
    if given or "attachment" in disposition.lower() or (ctype and ctype not in HTML_TYPES):
        return Answer("file", url, name)
    return Answer("page", url)


def probe_one(url: str, session: requests.Session, cookies=None) -> Answer:
    """HEAD the link; if HEAD gives 4xx/5xx, GET it and close after the headers.
    `cookies` (a jar, from --logged-in) go only where their domain and path match."""
    headers: dict = {}
    try:
        for method in ("HEAD", "GET"):
            r, final = _follow(session, method, url, headers, cookies)
            if r is None:
                return Answer("magnet", final)
            with r:
                if r.status_code < 400:
                    return answer_from(r, url, final)
                status = r.status_code
        raise ProbeError(f"HTTP {status}")
    except requests.RequestException as e:
        raise ProbeError(e.__class__.__name__) from e


class Prober:
    """Probes `page` links that pass --match, --exclude and --same-host, at most `max_probes`
    per run, `jobs` at a time. Each URL is asked once per run."""

    def __init__(self, filters: Filters, jobs: int = 4, max_probes: int = DEFAULT_MAX, cookies=None):
        self.candidates = Filters(
            kinds=("page",), match=filters.match, exclude=filters.exclude, same_host=filters.same_host
        )
        self.jobs = jobs
        self.cookies = cookies  # shared jar; --logged-in pages add to it before their probes
        self.left = max_probes
        self.answers: dict[str, Answer | None] = {}  # None: the probe failed
        self.not_probed: set[str] = set()
        self.local = threading.local()

    def _session(self) -> requests.Session:
        s = getattr(self.local, "session", None)
        if s is None:
            s = self.local.session = requests.Session()
        return s

    def _probe(self, link: Link) -> Answer | None:
        try:
            return probe_one(link.url, self._session(), self.cookies)
        except ProbeError as e:
            err(f"probe {link.url}: {e}")
            return None

    def run(self, links: list[Link]) -> list[Link]:
        """`links` with each probed page link replaced by what the server said it is."""
        todo: dict[str, Link] = {}
        for link in filter_links(links, self.candidates):
            if link.url in self.answers or link.url in todo:
                continue
            if self.left <= 0:
                self.not_probed.add(link.url)
                continue
            todo[link.url] = link
            self.left -= 1
        if todo:
            with ThreadPoolExecutor(max_workers=self.jobs) as pool:
                for url, answer in zip(todo, pool.map(self._probe, todo.values())):
                    self.answers[url] = answer
            got = [self.answers[u] for u in todo]
            counts = {k: sum(1 for a in got if a and a.kind == k) for k in ("file", "torrent", "magnet", "page")}
            detail = ", ".join(f"{n} {k}" for k, n in counts.items() if n)
            failed = sum(1 for a in got if a is None)
            err(f"probed {len(todo)} links: {detail or 'none'}" + (f", {failed} unanswered" if failed else ""))
        out = []
        for link in links:
            answer = self.answers.get(link.url) if link.kind == "page" else None
            if answer is None or answer.kind == "page":
                out.append(link)
            else:
                out.append(replace(link, kind=answer.kind, url=answer.url, name=answer.name, probed=True))
        return out

    def report(self) -> None:
        if self.not_probed:
            err(f"{len(self.not_probed)} page links not probed (--probe-max reached); they stay pages")
