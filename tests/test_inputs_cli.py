import io
from pathlib import Path

import pytest

from ldl import cli
from ldl.inputs import Fetched, UsageError, looks_like_html, read_inputs

FIX = Path(__file__).parent / "fixtures"


def test_sniff_html_vs_list():
    assert looks_like_html((FIX / "page.html").read_text())
    assert looks_like_html((FIX / "nobase.html").read_text())
    assert looks_like_html('<a href="x.zip">x</a>')
    assert not looks_like_html((FIX / "list.txt").read_text())
    assert not looks_like_html("https://a.example/x.zip\n")


def test_read_inputs_sorts_each_kind():
    got = read_inputs(
        [
            str(FIX / "page.html"),
            str(FIX / "list.txt"),
            "https://a.example/page",
            "magnet:?xt=urn:btih:bbbb",
        ],
        base="https://base.example/",
    )
    assert [(p.url, p.html is not None) for p in got.pages] == [
        ("https://base.example/", True),
        ("https://a.example/page", False),
    ]
    assert [l.url for l in got.direct][-1] == "magnet:?xt=urn:btih:bbbb"
    assert len(got.direct) == 6


def test_read_inputs_stdin_html_and_list():
    html = read_inputs(["-"], base="https://b.example/", stdin=io.StringIO((FIX / "nobase.html").read_text()))
    assert len(html.pages) == 1 and html.pages[0].url == "https://b.example/"
    lst = read_inputs(["-"], stdin=io.StringIO("https://a.example/x.zip\n\nmagnet:?xt=urn:btih:c\n"))
    assert [l.kind for l in lst.direct] == ["file", "magnet"]


def test_read_inputs_rejects_garbage():
    with pytest.raises(UsageError):
        read_inputs(["no/such/file.txt"])


# --- CLI ---


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_dry_run_prints_bare_urls_only(capsys):
    code, out, err = run(capsys, str(FIX / "page.html"), "--dry-run")
    assert code == 0
    assert out.splitlines() == [
        "https://cdn.example.com/files/report.pdf",
        "https://cdn.example.com/abs/archive.tar.gz",
        "https://other.example.org/data.csv",
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        "&dn=Some+Show&tr=udp%3A%2F%2Ftracker.example%3A1337",
        "https://other.example.org/dl/linux.iso.torrent",
        "https://cdn.example.com/files/map-target.zip",
    ]
    assert "6 of 8 links kept" in err


def test_dry_run_output_is_valid_list_input(capsys, tmp_path):
    _, out, _ = run(capsys, str(FIX / "page.html"), "--kind", "file,magnet", "--dry-run")
    saved = tmp_path / "links.txt"
    saved.write_text(out)
    _, again, _ = run(capsys, str(saved), "--dry-run")
    assert again == out


def test_filters_wired(capsys):
    _, out, _ = run(
        capsys, str(FIX / "page.html"), "--ext", ".PDF,zip", "--exclude", "map", "--limit", "5", "--dry-run"
    )
    assert out.splitlines() == ["https://cdn.example.com/files/report.pdf"]
    _, out, _ = run(capsys, str(FIX / "page.html"), "--embedded", "--ext", "mp4", "--dry-run")
    assert out.splitlines() == ["https://cdn.example.com/files/clip.mp4"]
    _, out, _ = run(capsys, str(FIX / "nobase.html"), "--base", "https://z.example/", "--same-host", "--dry-run")
    # saved source takes --base as its host, so the off-host link is dropped
    assert out.splitlines() == ["https://z.example/one.zip", "https://z.example/sub/two.zip"]


def test_stdin(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("https://a.example/x.zip\nmagnet:?xt=urn:btih:c\n"))
    code, out, _ = run(capsys, "-", "--kind", "magnet", "--dry-run")
    assert code == 0 and out == "magnet:?xt=urn:btih:c\n"


def test_without_dry_run_reports_missing_handlers(capsys, monkeypatch):
    # Every downloadable kind has a handler now; only "page" (with --kind page) has none.
    html = '<a href="/other">o</a>'
    monkeypatch.setattr(cli, "fetch", lambda url, session: Fetched(url, html, "text/html"))
    code, out, err = run(capsys, "https://a.example/x", "--kind", "page", "--no-render")
    assert code == 1 and out == ""
    assert "no handler yet for page: 1 links" in err


def test_usage_errors(capsys):
    assert cli.main(["does-not-exist.txt", "--dry-run"]) == 2
    with pytest.raises(SystemExit) as e:
        cli.main(["x", "--kind", "bogus"])
    assert e.value.code == 2


def test_url_page_fetched_and_non_html_is_direct(capsys, monkeypatch):
    html = (FIX / "nobase.html").read_text()
    responses = {
        "https://a.example/dir/page": Fetched("https://a.example/dir/page", html, "text/html"),
        "https://a.example/file": Fetched("https://cdn.a.example/file?sig=1", None, "application/zip"),
    }
    monkeypatch.setattr(cli, "fetch", lambda url, session: responses[url])
    code, out, err = run(capsys, "https://a.example/dir/page", "https://a.example/file", "--dry-run")
    assert code == 0
    assert out.splitlines() == [
        "https://a.example/dir/one.zip",
        "https://a.example/dir/sub/two.zip",
        "https://example.net/three.zip",
        "https://a.example/file",
    ]
    assert "not HTML" in err
