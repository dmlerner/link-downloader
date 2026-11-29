"""Argument parsing and pipeline wiring. The work lives in the other modules.

Pipeline (docs/plan.md): inputs -> (media URL? hand to yt-dlp/gallery-dl) -> fetch, render
or logged-in Chrome -> extract -> next pages -> classify (+ video, gallery) -> probe -> filter -> act.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from collections import Counter
from dataclasses import replace
from urllib.parse import urlsplit

import requests
from requests.cookies import RequestsCookieJar

from . import __version__
from .extract import DEFAULT_KINDS, KINDS, MEDIA_KINDS, Filters, Link, extract_links, filter_links
from .inputs import Inputs, Page, UsageError, direct_link, fetch, is_url, read_inputs
from .pages import find_next
from .probe import DEFAULT_MAX as DEFAULT_PROBE_MAX, Prober
from .render import DEFAULT_WAIT_MS, RenderError, render
from . import chrome, download, media, torrents
from .chrome import ChromeError

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
PAGE_DELAY_S = 1.0  # between pages of the same INPUT (--pages)


def err(msg: str) -> None:
    print(f"ldl: {msg}", file=sys.stderr)


def _csv(value: str) -> tuple[str, ...]:
    return tuple(v.strip().lower().lstrip(".") for v in value.split(",") if v.strip())


def _kinds(value: str) -> tuple[str, ...]:
    kinds = _csv(value)
    bad = [k for k in kinds if k not in KINDS]
    if bad or not kinds:
        raise argparse.ArgumentTypeError(f"kinds are {','.join(KINDS)}; got {value!r}")
    return kinds


def _regex(value: str) -> re.Pattern:
    try:
        return re.compile(value, re.IGNORECASE)
    except re.error as e:
        raise argparse.ArgumentTypeError(f"bad regex {value!r}: {e}")


def _positive(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    """Options are grouped in pipeline order (docs/plan.md): fetch, extract, filter, act."""
    p = argparse.ArgumentParser(
        prog="ldl",
        description="Download every file a page or a list of links points to. "
        "Magnet and .torrent links go to qBittorrent, videos to yt-dlp, galleries to gallery-dl.",
        formatter_class=lambda prog: argparse.HelpFormatter(prog, max_help_position=26),
    )
    p.add_argument(
        "inputs",
        nargs="+",
        metavar="INPUT",
        help="page URL, saved HTML file, text file of links, '-' for stdin, or a magnet: link",
    )
    p.add_argument("--version", action="version", version=f"ldl {__version__}")

    g = p.add_argument_group("fetch")
    g.add_argument(
        "--scrape",
        action="store_true",
        help="scrape URL INPUTs that yt-dlp or gallery-dl claim (default: hand them to that tool, "
        "except with --logged-in)",
    )
    g.add_argument("--base", metavar="URL", help="resolve relative links in saved HTML or stdin against URL")
    r = g.add_mutually_exclusive_group()
    r.add_argument("--render", action="store_true", help="render URL pages with headless Chrome right away")
    r.add_argument("--no-render", action="store_true", help="never render (default: render only if nothing matched)")
    r.add_argument(
        "--logged-in",
        action="store_true",
        help="load URL pages in your logged-in automation Chrome (CDP :9333, $LDL_CDP_URL) "
        "and send its cookies with probes and downloads",
    )
    g.add_argument(
        "--render-wait",
        type=_positive,
        default=DEFAULT_WAIT_MS,
        metavar="MS",
        help=f"time Chrome gives a page's JavaScript (default {DEFAULT_WAIT_MS}); "
        "with --logged-in, the most it waits for a quiet network",
    )

    g = p.add_argument_group("extract")
    g.add_argument("--embedded", action="store_true", help="also take img, video, audio, source, embed, object links")

    g = p.add_argument_group("next pages (URL inputs only)")
    g.add_argument(
        "--pages",
        type=_positive,
        default=1,
        metavar="N",
        help="scrape up to N pages per URL, following each page's next link (default 1)",
    )
    g.add_argument(
        "--next",
        type=_regex,
        metavar="REGEX",
        help="the next link is the first <a> whose URL or text matches (default: rel=next, then 'Next', '»', ...)",
    )

    g = p.add_argument_group("probe (extension-less links)")
    g.add_argument(
        "--probe",
        action="store_true",
        help="ask the server (HEAD) what each page link passing --match/--exclude/--same-host is",
    )
    g.add_argument(
        "--probe-max",
        type=_positive,
        default=DEFAULT_PROBE_MAX,
        metavar="N",
        help=f"probe at most N links per run (default {DEFAULT_PROBE_MAX})",
    )

    g = p.add_argument_group("filter")
    g.add_argument(
        "--kind",
        type=_kinds,
        default=None,
        metavar="KINDS",
        help=f"comma list of {','.join(KINDS)} (default: {','.join(DEFAULT_KINDS)}, "
        "plus video and gallery INPUTs)",
    )
    g.add_argument("--ext", type=_csv, default=(), metavar="EXTS", help="only these extensions, e.g. pdf,zip,tar.gz")
    g.add_argument("--match", type=_regex, metavar="REGEX", help="keep links whose URL or text matches (ignores case)")
    g.add_argument("--exclude", type=_regex, metavar="REGEX", help="drop links whose URL or text matches (ignores case)")
    g.add_argument("--same-host", action="store_true", help="only links on their page's host (magnets always pass)")
    g.add_argument("--limit", type=_positive, metavar="N", help="only the first N links left after the other filters")

    g = p.add_argument_group("act")
    g.add_argument("--dry-run", action="store_true", help="print the links, one URL per line, and do nothing else")

    g = p.add_argument_group("files (downloaded over HTTP)")
    g.add_argument(
        "-o",
        "--output",
        metavar="DIR",
        help="folder for files (default: <host>-<last path part> of the first INPUT)",
    )
    g.add_argument(
        "-j",
        "--jobs",
        type=_positive,
        default=download.DEFAULT_JOBS,
        metavar="N",
        help=f"parallel downloads and probes (default {download.DEFAULT_JOBS})",
    )

    g = p.add_argument_group("torrents (magnet and .torrent links go to qBittorrent)")
    g.add_argument("--save-path", metavar="DIR", help="qBittorrent save path (default: the client's own)")
    g.add_argument("--category", metavar="NAME", help="qBittorrent category")
    g.add_argument("--paused", action="store_true", help="add torrents without starting them")
    g.add_argument("--torrent-cmd", metavar="CMD", help="client command (default: $LDL_TORRENT_CMD or qbittorrent)")

    g = p.add_argument_group("video and gallery sites (yt-dlp, gallery-dl; into the files folder)")
    g.add_argument("--yt-dlp-args", metavar="ARGS", help="extra yt-dlp arguments, e.g. '-f best[height<=720]'")
    g.add_argument("--gallery-dl-args", metavar="ARGS", help="extra gallery-dl arguments, e.g. '--range 1-3'")
    return p


def load_page(page: Page, session: requests.Session) -> tuple[str | None, Link | None]:
    """Get a URL page's static HTML. Returns (html, None), or (None, link) when the URL is a file."""
    if page.html is not None:
        return page.html, None
    got = fetch(page.url, session)
    if got.html is None:
        return None, direct_link(page.url, got.content_type)
    page.url = got.url
    return got.html, None


# How a URL page was loaded; its next pages are loaded the same way.
STATIC, RENDERED, LOGGED_IN = "static", "rendered", "logged-in"


def scrape(
    page: Page, args, filters: Filters, session: requests.Session, prober: Prober | None = None
) -> tuple[list[Link], str | None, str]:
    """Links on one page, probed (--probe) but not filtered. Non-HTML URLs come back as one
    direct link.

    Returns (links, the HTML they came from or None for a direct link, how it was loaded).
    URL pages are fetched statically first and rendered with headless Chrome only if no
    link survives the filters once probed (--render skips the static fetch, --no-render
    forbids rendering). --logged-in loads them in the automation Chrome instead.
    Saved source and stdin are never rendered.
    """
    is_url = page.html is None
    if is_url and args.logged_in:
        links, html = load_logged_in(page, args, filters, prober)
        return links, html, LOGGED_IN
    if is_url and args.render:
        html = render(page.url, args.render_wait)
        return _extract(html, page, args, prober), html, RENDERED
    html, direct = load_page(page, session)
    if direct is not None:
        err(f"{page.label}: not HTML ({direct.kind}), taking it as a direct link")
        return [direct], None, STATIC
    links = _extract(html, page, args, prober)
    if is_url and not args.no_render and not filter_links(links, filters):
        err(f"{page.label}: no links in the static page, rendering with headless Chrome")
        html = render(page.url, args.render_wait)
        return _extract(html, page, args, prober), html, RENDERED
    return links, html, STATIC


def load_logged_in(page: Page, args, filters: Filters, prober: Prober | None) -> tuple[list[Link], str | None]:
    """Load a URL page in the automation Chrome and add that Chrome's cookies for the page
    and its wanted links to args.cookies. Returns (links, html), or ([direct link], None)
    when the URL is a file. The window is closed before probing starts."""
    with chrome.load(page.url, args.render_wait) as tab:
        if tab.html is None:
            args.cookies.update(tab.cookies([page.url, tab.url]))
            direct = direct_link(page.url, tab.content_type)
            err(f"{page.label}: not HTML ({direct.kind}), taking it as a direct link")
            return [direct], None
        page.url = tab.url
        links = _links(tab.html, page, args)
        args.cookies.update(tab.cookies(_cookie_urls(page.url, links, filters, prober)))
        html = tab.html
    return (prober.run(links) if prober else links), html


def _cookie_urls(page_url: str, links: list[Link], filters: Filters, prober: Prober | None) -> list[str]:
    """The page, plus every link that passes the filters (ignoring --limit) or would be
    probed. Cookies for anything else stay in Chrome."""
    wanted = filter_links(links, replace(filters, limit=None))
    if prober:
        wanted += filter_links(links, prober.candidates)
    return [page_url] + [l.url for l in wanted]


def _links(html: str, page: Page, args) -> list[Link]:
    return media.claim_links(extract_links(html, page_url=page.url, base=args.base, embedded=args.embedded))


def _extract(html: str, page: Page, args, prober: Prober | None = None) -> list[Link]:
    links = _links(html, page, args)
    return prober.run(links) if prober else links


def _dedupe(links: list[Link]) -> list[Link]:
    seen: set[str] = set()
    unique = []
    for link in links:
        if link.url not in seen:
            seen.add(link.url)
            unique.append(link)
    return unique


def _report(label: str, found: list[Link]) -> None:
    counts = Counter(l.kind for l in found)
    detail = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "none"
    err(f"{label}: {len(found)} links ({detail})")


def _host(url: str | None) -> str:
    return (urlsplit(url).hostname or "").lower() if url else ""


def follow_next(
    first: Page,
    html: str,
    how: str,
    links: list[Link],
    args,
    filters: Filters,
    session: requests.Session,
    prober: Prober | None = None,
) -> int:
    """Pages 2..--pages of one URL INPUT, appended to `links`. Returns 1 if a page failed.

    Each next page is loaded the way the first one ended up loaded (static, rendered or
    logged-in), with no render fallback. Paging stops at --pages, when there is no next link, when it
    was already visited or is on another host, when a page fails, or once --limit links
    survive the filters.
    """
    url = first.url
    visited = {url, first.label}
    for n in range(2, args.pages + 1):
        if args.limit and len(filter_links(_dedupe(links), filters)) >= args.limit:
            err(f"{first.label}: --limit {args.limit} reached, not following next pages")
            return 0
        nxt = find_next(html, url, args.next, visited)
        if nxt is None:
            err(f"{first.label}: no next page after page {n - 1}")
            return 0
        if nxt in visited:
            err(f"{first.label}: next page {nxt} was already visited, stopping")
            return 0
        if _host(nxt) != _host(url):
            err(f"{first.label}: next page {nxt} is on another host, stopping")
            return 0
        visited.add(nxt)
        label = f"page {n}/{args.pages}: {nxt}"
        time.sleep(PAGE_DELAY_S)
        page = Page(url=nxt, label=label)
        try:
            if how == LOGGED_IN:
                found, html = load_logged_in(page, args, filters, prober)
                if html is None:
                    err(f"{label}: not HTML ({found[0].kind}), stopping")
                    return 0
            elif how == RENDERED:
                html = render(nxt, args.render_wait)
            else:
                html, direct = load_page(page, session)
                if direct is not None:
                    err(f"{label}: not HTML ({direct.kind}), stopping")
                    return 0
        except (requests.RequestException, RenderError, ChromeError) as e:
            err(f"{label}: {e}")
            return 1
        url = page.url  # after redirects
        visited.add(url)
        if how != LOGGED_IN:
            found = _extract(html, page, args, prober)
        _report(label, found)
        links.extend(found)
    return 0


def gather(
    inputs: Inputs, args, filters: Filters, session: requests.Session, prober: Prober | None = None
) -> tuple[list[Link], int]:
    """All links from all inputs, de-duplicated in order. Returns (links, failed page count)."""
    links: list[Link] = list(inputs.direct)
    failed = 0
    for page in inputs.pages:
        paged = page.html is None and args.pages > 1
        label = f"page 1/{args.pages}: {page.label}" if paged else page.label
        try:
            found, html, how = scrape(page, args, filters, session, prober)
        except (requests.RequestException, RenderError, ChromeError) as e:
            err(f"{label}: {e}")
            failed += 1
            continue
        _report(label, found)
        links.extend(found)
        if paged and html is not None:
            failed += follow_next(page, html, how, links, args, filters, session, prober)
    return _dedupe(links), failed


# Where each kind gets acted on. A handler takes (links, args) and returns the number
# of failures.
HANDLERS: dict = {
    "file": download.handle,
    "magnet": torrents.handle,
    "torrent": torrents.handle,
    "video": media.handle,
    "gallery": media.handle,
}


def act(links: list[Link], args) -> int:
    """Run each kind's handler. Returns the number of failures."""
    failed = 0
    by_kind: dict[str, list[Link]] = {}
    for link in links:
        by_kind.setdefault(link.kind, []).append(link)
    for kind, group in by_kind.items():
        handler = HANDLERS.get(kind)
        if handler is None:
            err(f"no handler yet for {kind}: {len(group)} links")
            failed += len(group)
            continue
        failed += handler(group, args)
    return failed


def hand_media_inputs(inputs: Inputs, scrape: bool) -> None:
    """Move URL INPUTs that yt-dlp or gallery-dl claim from pages to direct links (unless
    --scrape), and claim extension-less list entries. In place."""
    inputs.direct = media.claim_links(inputs.direct, direct=True)
    if scrape:
        return
    pages = []
    for page in inputs.pages:
        kind = media.claim(page.url) if page.html is None else None
        if kind:
            err(f"{page.label}: a {kind} for {media.TOOLS[kind]}, not scraped (--scrape scrapes it)")
            inputs.direct.append(Link(url=page.url, kind=kind))
        else:
            pages.append(page)
    inputs.pages = pages


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    filters = Filters(
        kinds=args.kind or DEFAULT_KINDS,
        direct_kinds=() if args.kind else MEDIA_KINDS,
        exts=args.ext,
        match=args.match,
        exclude=args.exclude,
        same_host=args.same_host,
        limit=args.limit,
    )
    try:
        inputs = read_inputs(args.inputs, base=args.base)
    except UsageError as e:
        err(str(e))
        return EXIT_USAGE
    if args.logged_in:
        amazon = [a for a in args.inputs if is_url(a) and chrome.is_amazon(a)]
        if amazon:
            err(f"refusing {amazon[0]}: Amazon is off-limits to automation, --logged-in included")
            return EXIT_USAGE
    # --logged-in means "load these in my Chrome": yt-dlp would get none of its cookies
    # (it claims every Google Drive link as a video, and gets a 403).
    hand_media_inputs(inputs, args.scrape or args.logged_in)

    # Cookies from --logged-in pages, for probes and downloads. Memory only.
    args.cookies = RequestsCookieJar()
    prober = (
        Prober(filters, jobs=args.jobs, max_probes=args.probe_max, cookies=args.cookies) if args.probe else None
    )
    with requests.Session() as session:
        links, failed_pages = gather(inputs, args, filters, session, prober)
    if prober:
        prober.report()
    kept = filter_links(links, filters)
    err(f"{len(kept)} of {len(links)} links kept after filters")

    if args.dry_run:
        for link in kept:
            print(link.url)
        return EXIT_FAILED if failed_pages else EXIT_OK

    failed = act(kept, args) + failed_pages
    return EXIT_FAILED if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
