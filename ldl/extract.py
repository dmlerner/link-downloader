"""HTML to links; classify each link; filter. See docs/plan.md, pipeline steps 3-5."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

KINDS = ("file", "magnet", "torrent", "video", "gallery", "page")
DEFAULT_KINDS = ("file", "magnet", "torrent")
# Kinds media.py gives links yt-dlp or gallery-dl claims. Not in the default --kind, but a
# link the user gave directly (an INPUT URL, a list entry) of these kinds passes it.
MEDIA_KINDS = ("video", "gallery")

# Path extensions that mean "a web page", not a downloadable file.
PAGE_EXTS = {".html", ".htm", ".php", ".asp", ".aspx", ".jsp", ".cgi"}
# An extension is a dot then 1-10 letters/digits, so "/user/john.smith-jr" is not a file.
_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,10}$")

# (tag, attribute) pairs read only with --embedded.
EMBEDDED_ATTRS = [
    ("img", "src"),
    ("video", "src"),
    ("audio", "src"),
    ("source", "src"),
    ("track", "src"),
    ("embed", "src"),
    ("object", "data"),
]
SRCSET_TAGS = ("img", "source")


@dataclass(frozen=True)
class Link:
    url: str
    text: str = ""
    kind: str | None = None  # file / magnet / torrent / video / gallery / page; None = dropped scheme
    source: str | None = None  # page URL it came from, or None for direct links
    name: str | None = None  # file name the server gave when --probe asked; --ext tests it
    probed: bool = False  # kind came from --probe; fetched without a Referer, as it was probed


def path_ext(url: str) -> str:
    """Lower-case extension of the URL's last path segment, with the dot, or ''."""
    path = unquote(urlsplit(url).path)
    m = _EXT_RE.search(posixpath.basename(path))
    return m.group(0).lower() if m else ""


def classify(url: str) -> str | None:
    """magnet / torrent / file / page, or None for schemes we drop (mailto:, javascript:, ...)."""
    scheme = urlsplit(url).scheme.lower()
    if scheme == "magnet":
        return "magnet"
    if scheme not in ("http", "https"):
        return None
    ext = path_ext(url)
    if ext == ".torrent":
        return "torrent"
    if ext and ext not in PAGE_EXTS:
        return "file"
    return "page"


def classify_direct(url: str) -> str | None:
    """Kind of a link the user gave directly (a list entry, a non-HTML URL).

    It is acted on, not scraped, so an http(s) link that is not a .torrent is a file
    even without an extension.
    """
    kind = classify(url)
    return "file" if kind == "page" else kind


def _clean(url: str) -> str:
    """Strip whitespace; drop the fragment of http(s) URLs (never touch magnets)."""
    url = url.strip()
    if urlsplit(url).scheme.lower() in ("http", "https"):
        url = urldefrag(url).url
    return url


def _srcset_urls(value: str) -> list[str]:
    out = []
    for part in value.split(","):
        tokens = part.split()
        if tokens:
            out.append(tokens[0])
    return out


def extract_links(
    html: str,
    page_url: str | None = None,
    base: str | None = None,
    embedded: bool = False,
) -> list[Link]:
    """All links in the page, resolved, de-duplicated, in page order, classified.

    Resolution order: the page's own <base href>, then `base` (--base), then `page_url`.
    Links with dropped schemes and fragment-only links are left out. A relative link with
    nothing to resolve it against is left out too.
    """
    soup = BeautifulSoup(html, "html.parser")
    fallback = base or page_url
    resolve_against = fallback
    base_tag = soup.find("base", href=True)
    if base_tag is not None:
        href = base_tag["href"].strip()
        resolve_against = urljoin(fallback, href) if fallback else href

    raw: list[tuple[str, str]] = []  # (href, text)
    for tag in soup.find_all(["a", "area"], href=True):
        raw.append((tag["href"], tag.get_text(" ", strip=True) or tag.get("alt", "")))
    if embedded:
        for tag in soup.find_all(True):
            for name, attr in EMBEDDED_ATTRS:
                if tag.name == name and tag.get(attr):
                    raw.append((tag[attr], tag.get("alt", "") or tag.get("title", "")))
            if tag.name in SRCSET_TAGS and tag.get("srcset"):
                for u in _srcset_urls(tag["srcset"]):
                    raw.append((u, tag.get("alt", "")))

    seen: set[str] = set()
    links: list[Link] = []
    for href, text in raw:
        href = href.strip()
        if not href or href.startswith("#"):
            continue
        if not urlsplit(href).scheme:
            if not resolve_against:
                continue
            href = urljoin(resolve_against, href)
        url = _clean(href)
        kind = classify(url)
        if kind is None or url in seen:
            continue
        seen.add(url)
        links.append(Link(url=url, text=" ".join(text.split()), kind=kind, source=page_url))
    return links


_LIST_LINK_RE = re.compile(r"""(?:https?://|magnet:\?)[^\s<>"'`]+""", re.IGNORECASE)


def links_from_text(text: str) -> list[Link]:
    """Every http(s):// and magnet: link in a plain-text list, in order, de-duplicated."""
    seen: set[str] = set()
    out: list[Link] = []
    for m in _LIST_LINK_RE.finditer(text):
        url = _clean(m.group(0).rstrip(".,;:)]}"))
        if url in seen:
            continue
        kind = classify_direct(url)
        if kind is None:
            continue
        seen.add(url)
        out.append(Link(url=url, kind=kind))
    return out


@dataclass
class Filters:
    kinds: tuple[str, ...] = DEFAULT_KINDS
    direct_kinds: tuple[str, ...] = ()  # also kept when the link has no source page
    exts: tuple[str, ...] = ()  # lower-case, no leading dot; may be multi-part ("tar.gz")
    match: re.Pattern | None = None
    exclude: re.Pattern | None = None
    same_host: bool = False
    limit: int | None = None


def _host(url: str | None) -> str:
    return (urlsplit(url).hostname or "").lower() if url else ""


def filter_links(links: list[Link], f: Filters) -> list[Link]:
    out = []
    for link in links:
        if link.kind not in f.kinds and not (link.source is None and link.kind in f.direct_kinds):
            continue
        if f.exts:
            path = (link.name or unquote(urlsplit(link.url).path)).lower()
            if not any(path.endswith("." + e) for e in f.exts):
                continue
        if f.match and not (f.match.search(link.url) or f.match.search(link.text)):
            continue
        if f.exclude and (f.exclude.search(link.url) or f.exclude.search(link.text)):
            continue
        # Magnets have no host, and direct links have no source page: both pass.
        if f.same_host and link.source and link.kind != "magnet":
            if _host(link.url) != _host(link.source):
                continue
        out.append(link)
        if f.limit is not None and len(out) >= f.limit:
            break
    return out
