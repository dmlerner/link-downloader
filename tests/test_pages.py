import re
from pathlib import Path

import pytest

from ldl import cli
from ldl.inputs import Fetched
from ldl.pages import find_next

FIX = Path(__file__).parent / "fixtures"


def fix(name):
    return (FIX / name).read_text()


# --- find_next ---


def test_rel_next_on_link_wins_over_text():
    assert find_next(fix("next-rel-link.html"), "https://a.example/list?page=1") == "https://a.example/list?page=2"


def test_rel_next_on_a_among_other_rels():
    got = find_next(fix("next-rel-a.html"), "https://news.example/news?p=2")
    assert got == "https://news.example/news?p=3"


def test_next_text_link_with_base_and_nbsp():
    # skips the fragment-only and javascript: "Next" links; resolves against <base href>
    assert find_next(fix("next-text.html"), "https://blog.example/") == "https://blog.example/archive/2021/"


@pytest.mark.parametrize(
    "a",
    [
        '<a href="/p2">  NEXT  PAGE </a>',
        '<a href="/p2">›</a>',
        '<a href="/p2">&gt;&gt;</a>',
        '<a href="/p2" aria-label="Next"><svg></svg></a>',
        '<a href="/p2" title="Older"><img src="arrow.png"></a>',
    ],
)
def test_next_texts(a):
    assert find_next(f"<a href='/p0'>prev</a>{a}", "https://a.example/p1") == "https://a.example/p2"


def test_no_next():
    assert find_next('<a href="/x">Nextdoor</a><a href="/y">next to nothing</a>', "https://a.example/") is None


def test_next_regex_replaces_the_rule():
    html = fix("next-rel-link.html")
    assert find_next(html, "https://a.example/list?page=1", re.compile(r"page=9")) == "https://a.example/list?page=9"
    # text matches too
    assert find_next(html, "https://a.example/", re.compile(r"^a1$")) == "https://a.example/files/a1.zip"
    # the regex replaces the default rule entirely: <link rel=next> is not an <a>
    assert find_next(html, "https://a.example/", re.compile(r"page=2")) is None


def test_next_regex_skips_visited_and_self():
    html = '<a href="?page=1">1</a><a href="?page=2">2</a><a href="?page=3">3</a>'
    pat = re.compile(r"page=\d")
    assert find_next(html, "https://a.example/s?page=1", pat) == "https://a.example/s?page=2"
    got = find_next(html, "https://a.example/s?page=2", pat, visited={"https://a.example/s?page=1"})
    assert got == "https://a.example/s?page=3"


# --- the paging loop in cli.gather ---


def site(pages):
    """Fake fetch over {url: html}; records the URLs fetched."""
    calls = []

    def fetch(url, session):
        calls.append(url)
        return Fetched(url, pages[url], "text/html")

    return fetch, calls


def page(n, nxt=None, files=1, rel=True):
    links = "".join(f'<a href="/f/p{n}-{i}.zip">f</a>' for i in range(files))
    if nxt:
        links += f'<a href="{nxt}" rel="next">More</a>' if rel else f'<a href="{nxt}">Next »</a>'
    return f"<html><body>{links}</body></html>"


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(cli, "PAGE_DELAY_S", 0)


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_pages_follows_up_to_n(capsys, monkeypatch):
    fetch, calls = site(
        {
            "https://a.example/1": page(1, "/2"),
            "https://a.example/2": page(2, "/3", rel=False),
            "https://a.example/3": page(3, "/4"),
        }
    )
    monkeypatch.setattr(cli, "fetch", fetch)
    code, out, err = run(capsys, "https://a.example/1", "--pages", "3", "--dry-run")
    assert code == 0
    assert out.splitlines() == [f"https://a.example/f/p{n}-0.zip" for n in (1, 2, 3)]
    assert calls == ["https://a.example/1", "https://a.example/2", "https://a.example/3"]
    assert "page 1/3: https://a.example/1: 2 links" in err
    assert "page 3/3: https://a.example/3: 2 links" in err


def test_default_is_one_page(capsys, monkeypatch):
    fetch, calls = site({"https://a.example/1": page(1, "/2")})
    monkeypatch.setattr(cli, "fetch", fetch)
    _, out, err = run(capsys, "https://a.example/1", "--dry-run")
    assert calls == ["https://a.example/1"] and "page 1/" not in err


def test_stops_on_loop_back(capsys, monkeypatch):
    fetch, calls = site({"https://a.example/1": page(1, "/2"), "https://a.example/2": page(2, "/1")})
    monkeypatch.setattr(cli, "fetch", fetch)
    code, out, err = run(capsys, "https://a.example/1", "--pages", "5", "--dry-run")
    assert code == 0 and len(out.splitlines()) == 2
    assert calls == ["https://a.example/1", "https://a.example/2"]
    assert "already visited" in err


def test_stops_at_other_host(capsys, monkeypatch):
    fetch, calls = site({"https://a.example/1": page(1, "https://b.example/2")})
    monkeypatch.setattr(cli, "fetch", fetch)
    code, _, err = run(capsys, "https://a.example/1", "--pages", "5", "--dry-run")
    assert code == 0 and calls == ["https://a.example/1"]
    assert "another host" in err


def test_stops_when_no_next(capsys, monkeypatch):
    fetch, calls = site({"https://a.example/1": page(1)})
    monkeypatch.setattr(cli, "fetch", fetch)
    _, _, err = run(capsys, "https://a.example/1", "--pages", "5", "--dry-run")
    assert calls == ["https://a.example/1"] and "no next page after page 1" in err


def test_next_regex_option(capsys, monkeypatch):
    html1 = '<a href="/f/1.zip">f</a><a href="/2" rel="next">More</a><a href="/list?pg=2">2</a>'
    fetch, calls = site({"https://a.example/1": html1, "https://a.example/list?pg=2": page(2)})
    monkeypatch.setattr(cli, "fetch", fetch)
    _, out, _ = run(capsys, "https://a.example/1", "--pages", "2", "--next", r"pg=\d", "--dry-run")
    assert calls == ["https://a.example/1", "https://a.example/list?pg=2"]
    assert out.splitlines() == ["https://a.example/f/1.zip", "https://a.example/f/p2-0.zip"]


def test_stops_at_limit(capsys, monkeypatch):
    fetch, calls = site(
        {
            "https://a.example/1": page(1, "/2", files=2),
            "https://a.example/2": page(2, "/3", files=2),
            "https://a.example/3": page(3, "/4", files=2),
        }
    )
    monkeypatch.setattr(cli, "fetch", fetch)
    _, out, err = run(capsys, "https://a.example/1", "--pages", "9", "--limit", "3", "--dry-run")
    assert calls == ["https://a.example/1", "https://a.example/2"]
    assert len(out.splitlines()) == 3
    assert "--limit 3 reached" in err


def test_failed_next_page_counts_but_keeps_links(capsys, monkeypatch):
    import requests

    def fetch(url, session):
        if url.endswith("/2"):
            raise requests.ConnectionError("boom")
        return Fetched(url, page(1, "/2"), "text/html")

    monkeypatch.setattr(cli, "fetch", fetch)
    code, out, err = run(capsys, "https://a.example/1", "--pages", "3", "--dry-run")
    assert code == 1
    assert out.splitlines() == ["https://a.example/f/p1-0.zip"]
    assert "page 2/3: https://a.example/2: boom" in err


def test_rendered_first_page_renders_the_rest(capsys, monkeypatch):
    rendered = []

    def fake_render(url, wait):
        rendered.append(url)
        n = int(url[-1])
        return page(n, f"/{n + 1}")

    monkeypatch.setattr(cli, "render", fake_render)
    monkeypatch.setattr(cli, "fetch", lambda url, s: Fetched(url, "<html>nothing</html>", "text/html"))
    code, out, err = run(capsys, "https://a.example/1", "--pages", "3", "--dry-run")
    assert code == 0
    assert rendered == ["https://a.example/1", "https://a.example/2", "https://a.example/3"]
    assert len(out.splitlines()) == 3


def test_saved_source_is_one_page(capsys, monkeypatch):
    monkeypatch.setattr(cli, "fetch", lambda *a: pytest.fail("fetched"))
    code, out, _ = run(capsys, str(FIX / "next-rel-a.html"), "--base", "https://news.example/", "--pages", "3",
                       "--kind", "page", "--dry-run")
    assert code == 0 and "https://news.example/news?p=3" in out.splitlines()
