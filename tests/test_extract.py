import re
from pathlib import Path

import pytest

from ldl.extract import Filters, Link, classify, extract_links, filter_links, links_from_text

FIX = Path(__file__).parent / "fixtures"
PAGE_URL = "https://site.example.com/listing/index.html"
MAGNET = (
    "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
    "&dn=Some+Show&tr=udp%3A%2F%2Ftracker.example%3A1337"
)


@pytest.fixture
def page_links():
    return extract_links((FIX / "page.html").read_text(), page_url=PAGE_URL)


def urls(links):
    return [l.url for l in links]


def test_extracts_resolves_dedupes_in_order(page_links):
    assert urls(page_links) == [
        "https://cdn.example.com/files/report.pdf",
        "https://cdn.example.com/abs/archive.tar.gz",
        "https://other.example.org/data.csv",
        MAGNET,
        "https://other.example.org/dl/linux.iso.torrent",
        "https://other.example.org/download?id=7",
        "https://cdn.example.com/files/about.html",
        "https://cdn.example.com/files/map-target.zip",
    ]


def test_keeps_first_link_text(page_links):
    assert page_links[0].text == "The report"
    assert page_links[-1].text == "Map area"  # <area> falls back to alt
    assert all(l.source == PAGE_URL for l in page_links)


def test_magnet_amp_decoded(page_links):
    magnet = [l for l in page_links if l.kind == "magnet"]
    assert [l.url for l in magnet] == [MAGNET]
    assert "&amp;" not in magnet[0].url


def test_classification(page_links):
    kinds = {l.url: l.kind for l in page_links}
    assert kinds["https://cdn.example.com/files/report.pdf"] == "file"
    assert kinds["https://cdn.example.com/abs/archive.tar.gz"] == "file"
    assert kinds["https://other.example.org/dl/linux.iso.torrent"] == "torrent"
    assert kinds["https://other.example.org/download?id=7"] == "page"
    assert kinds["https://cdn.example.com/files/about.html"] == "page"


@pytest.mark.parametrize(
    "url,kind",
    [
        ("magnet:?xt=urn:btih:abc", "magnet"),
        ("https://x.org/a.TORRENT", "torrent"),
        ("https://x.org/a.torrent?x=1", "torrent"),
        ("http://x.org/a.mkv", "file"),
        ("http://x.org/a%20b.mp3", "file"),
        ("https://x.org/", "page"),
        ("https://x.org", "page"),
        ("https://x.org/search.php?q=a.zip", "page"),
        ("https://x.org/user/john.smith-jr", "page"),
        ("https://x.org/dir.v2/", "page"),
        ("mailto:a@b.c", None),
        ("javascript:void(0)", None),
        ("ftp://x.org/a.zip", None),
    ],
)
def test_classify(url, kind):
    assert classify(url) == kind


def test_embedded_only_when_asked(page_links):
    html = (FIX / "page.html").read_text()
    with_embedded = extract_links(html, page_url=PAGE_URL, embedded=True)
    extra = [u for u in urls(with_embedded) if u not in urls(page_links)]
    assert sorted(extra) == sorted(
        f"https://cdn.example.com/files/{n}"
        for n in [
            "photo.jpg",
            "photo-2x.jpg",
            "photo-3x.jpg",
            "clip.mp4",
            "subs.vtt",
            "song.mp3",
            "movie.swf",
            "doc.svg",
        ]
    )


def test_base_option_then_page_url():
    html = (FIX / "nobase.html").read_text()
    by_page = extract_links(html, page_url="https://a.example/dir/page")
    assert urls(by_page)[:2] == ["https://a.example/dir/one.zip", "https://a.example/dir/sub/two.zip"]
    by_base = extract_links(html, page_url="https://a.example/dir/page", base="https://b.example/x/")
    assert urls(by_base)[:2] == ["https://b.example/x/one.zip", "https://b.example/x/sub/two.zip"]


def test_base_tag_beats_base_option():
    html = (FIX / "page.html").read_text()
    links = extract_links(html, base="https://ignored.example/")
    assert urls(links)[0] == "https://cdn.example.com/files/report.pdf"


def test_relative_links_without_any_base_are_dropped():
    links = extract_links((FIX / "nobase.html").read_text())
    assert urls(links) == ["https://example.net/three.zip"]


def test_links_from_text_list():
    links = links_from_text((FIX / "list.txt").read_text())
    assert [(l.url, l.kind) for l in links] == [
        ("https://example.com/a.zip", "file"),
        ("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=A", "magnet"),
        # listed links are acted on directly, so an extension-less one is a file
        ("https://example.com/download?id=3", "file"),
        ("https://example.com/b.pdf", "file"),
        ("https://example.com/c.torrent", "torrent"),
    ]
    assert all(l.source is None for l in links)


# --- filters ---


def test_default_kinds_skip_pages(page_links):
    kept = filter_links(page_links, Filters())
    assert {l.kind for l in kept} == {"file", "magnet", "torrent"}
    assert len(kept) == 6


def test_filter_kind(page_links):
    assert urls(filter_links(page_links, Filters(kinds=("magnet",)))) == [MAGNET]
    pages = filter_links(page_links, Filters(kinds=("page",)))
    assert len(pages) == 2


def test_filter_ext(page_links):
    kept = filter_links(page_links, Filters(exts=("pdf", "tar.gz")))
    assert urls(kept) == [
        "https://cdn.example.com/files/report.pdf",
        "https://cdn.example.com/abs/archive.tar.gz",
    ]


def test_filter_match_url_or_text(page_links):
    by_text = filter_links(page_links, Filters(match=re.compile("other host", re.I)))
    assert urls(by_text) == ["https://other.example.org/data.csv"]
    by_url = filter_links(page_links, Filters(match=re.compile(r"\.zip$")))
    assert urls(by_url) == ["https://cdn.example.com/files/map-target.zip"]


def test_filter_exclude(page_links):
    kept = filter_links(page_links, Filters(exclude=re.compile("other\\.example\\.org|magnet")))
    assert urls(kept) == [
        "https://cdn.example.com/files/report.pdf",
        "https://cdn.example.com/abs/archive.tar.gz",
        "https://cdn.example.com/files/map-target.zip",
    ]


def test_filter_same_host():
    links = [
        Link("https://a.example/x.zip", kind="file", source="https://A.example/page"),
        Link("https://b.example/y.zip", kind="file", source="https://a.example/page"),
        Link("magnet:?xt=urn:btih:abc", kind="magnet", source="https://a.example/page"),
        Link("https://c.example/z.zip", kind="file", source=None),
    ]
    kept = filter_links(links, Filters(same_host=True))
    assert urls(kept) == ["https://a.example/x.zip", "magnet:?xt=urn:btih:abc", "https://c.example/z.zip"]


def test_filter_limit_applies_after_other_filters(page_links):
    kept = filter_links(page_links, Filters(kinds=("file",), limit=2))
    assert urls(kept) == [
        "https://cdn.example.com/files/report.pdf",
        "https://cdn.example.com/abs/archive.tar.gz",
    ]
