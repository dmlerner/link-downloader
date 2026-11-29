"""Find a page's "next page" link, for --pages N. See docs/plan.md, extra 1."""

from __future__ import annotations

import re
from collections.abc import Collection
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .extract import _clean

# Link texts (or aria-label / title) that mean "next page", compared after collapsing
# whitespace and lower-casing.
NEXT_TEXTS = frozenset(
    ["next", "next page", "next ›", "next »", "›", "»", ">", ">>", "older", "older posts"]
)


def _norm(text: str | None) -> str:
    return " ".join((text or "").split()).lower()


def _labels(tag) -> list[str]:
    """The texts a link is known by: its text, aria-label and title."""
    return [t for t in (_norm(tag.get_text(" ", strip=True)), _norm(tag.get("aria-label")), _norm(tag.get("title"))) if t]


def _resolver(soup: BeautifulSoup, page_url: str | None):
    base = page_url
    tag = soup.find("base", href=True)
    if tag is not None:
        base = urljoin(page_url, tag["href"].strip()) if page_url else tag["href"].strip()

    def resolve(href: str) -> str | None:
        href = href.strip()
        if not href or href.startswith("#"):
            return None
        if not urlsplit(href).scheme:
            if not base:
                return None
            href = urljoin(base, href)
        url = _clean(href)
        return url if urlsplit(url).scheme.lower() in ("http", "https") else None

    return resolve


def find_next(
    html: str,
    page_url: str | None,
    next_re: re.Pattern | None = None,
    visited: Collection[str] = (),
) -> str | None:
    """The absolute URL of the page after this one, or None.

    Default rule: the first <link> or <a> whose rel contains "next"; else the first <a>
    whose text, aria-label or title is one of NEXT_TEXTS. With `next_re`, only that: the
    first <a> whose URL, text, aria-label or title matches, skipping the page itself and
    the URLs in `visited` (so a pattern like 'page=\\d+' walks a numbered pager).
    Only http(s) links count.
    """
    soup = BeautifulSoup(html, "html.parser")
    resolve = _resolver(soup, page_url)
    here = _clean(page_url) if page_url else None

    if next_re is not None:
        skip = set(visited) | {here}
        for a in soup.find_all("a", href=True):
            url = resolve(a["href"])
            if url is None or url in skip:
                continue
            if next_re.search(url) or any(next_re.search(t) for t in _labels(a)):
                return url
        return None

    for tag in soup.find_all(["link", "a"], href=True):
        rel = tag.get("rel") or []
        if isinstance(rel, str):
            rel = rel.split()
        if "next" in (r.lower() for r in rel):
            url = resolve(tag["href"])
            if url:
                return url
    for a in soup.find_all("a", href=True):
        if any(t in NEXT_TEXTS for t in _labels(a)):
            url = resolve(a["href"])
            if url:
                return url
    return None
