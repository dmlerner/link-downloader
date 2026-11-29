import functools
import http.server
import shutil
import threading
from pathlib import Path

import pytest

from ldl import cli, render as render_mod
from ldl.extract import extract_links
from ldl.inputs import Fetched, fetch
from ldl.render import RenderError, render

FIX = Path(__file__).parent / "fixtures"
SCRIPTED = (FIX / "scripted.html").read_text()
HAVE_CHROME = any(shutil.which(b) for b in render_mod.BROWSERS)
needs_chrome = pytest.mark.skipif(not HAVE_CHROME, reason="no google-chrome or chromium-browser")


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def server():
    handler = functools.partial(_Quiet, directory=str(FIX))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


# --- real Chrome against a local server ---


@needs_chrome
def test_static_finds_nothing_rendered_finds_links(server):
    url = f"{server}/scripted.html"
    static = fetch(url)
    assert extract_links(static.html, page_url=url) == []
    links = extract_links(render(url, wait_ms=3000), page_url=url)
    assert [l.url for l in links] == [
        "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=One",
        "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb&dn=Two",
        f"{server}/files/report.pdf",
    ]


@needs_chrome
def test_cli_falls_back_to_chrome(server, capsys):
    code, out, err = run(capsys, f"{server}/scripted.html", "--kind", "magnet", "--render-wait", "3000", "--dry-run")
    assert code == 0
    assert len(out.splitlines()) == 2 and all(l.startswith("magnet:?xt=urn:btih:") for l in out.splitlines())
    assert "no links in the static page, rendering with headless Chrome" in err


@needs_chrome
def test_cli_no_render_finds_nothing(server, capsys):
    code, out, err = run(capsys, f"{server}/scripted.html", "--no-render", "--dry-run")
    assert code == 0 and out == ""
    assert "rendering" not in err


@needs_chrome
def test_render_uses_a_fresh_profile(monkeypatch):
    seen = []
    real = render_mod.command
    monkeypatch.setattr(render_mod, "command", lambda *a: seen.append(a[3]) or real(*a))
    render("data:text/html,<a href='x.zip'>x</a>", wait_ms=500)
    render("data:text/html,<a href='x.zip'>x</a>", wait_ms=500)
    assert len(seen) == 2 and seen[0] != seen[1]
    assert all("ldl-chrome-" in p and not Path(p).exists() for p in seen)


def test_no_browser_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(render_mod.shutil, "which", lambda name: None)
    with pytest.raises(RenderError, match="google-chrome"):
        render("https://a.example/")


# --- the flags, with render() and fetch() faked ---

URL = "https://a.example/search"
EMPTY = "<html><body><p>loading...</p></body></html>"
RENDERED = '<html><body><a href="magnet:?xt=urn:btih:cccc">c</a><a href="/f.zip">f</a></body></html>'


@pytest.fixture
def fakes(monkeypatch):
    calls = {"fetch": 0, "render": []}

    def fake_fetch(url, session):
        calls["fetch"] += 1
        return Fetched(url, EMPTY, "text/html")

    def fake_render(url, wait_ms):
        calls["render"].append((url, wait_ms))
        return RENDERED

    monkeypatch.setattr(cli, "fetch", fake_fetch)
    monkeypatch.setattr(cli, "render", fake_render)
    return calls


def test_default_renders_when_static_is_empty(fakes, capsys):
    code, out, err = run(capsys, URL, "--dry-run")
    assert code == 0
    assert out.splitlines() == ["magnet:?xt=urn:btih:cccc", "https://a.example/f.zip"]
    assert fakes["fetch"] == 1 and fakes["render"] == [(URL, 15000)]
    assert "no links in the static page, rendering with headless Chrome" in err


def test_default_skips_render_when_static_has_links(fakes, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch", lambda url, session: Fetched(url, RENDERED, "text/html"))
    code, out, _ = run(capsys, URL, "--dry-run")
    assert code == 0 and len(out.splitlines()) == 2
    assert fakes["render"] == []


def test_fallback_judges_by_filtered_links(fakes, monkeypatch, capsys):
    # static page has a .zip but the user wants magnets: still render
    monkeypatch.setattr(cli, "fetch", lambda url, session: Fetched(url, '<a href="/g.zip">g</a>', "text/html"))
    _, out, _ = run(capsys, URL, "--kind", "magnet", "--dry-run")
    assert out.splitlines() == ["magnet:?xt=urn:btih:cccc"]
    assert len(fakes["render"]) == 1


def test_render_flag_skips_static_fetch(fakes, capsys):
    code, out, err = run(capsys, URL, "--render", "--render-wait", "4000", "--dry-run")
    assert code == 0 and len(out.splitlines()) == 2
    assert fakes["fetch"] == 0 and fakes["render"] == [(URL, 4000)]
    assert "no links in the static page" not in err


def test_no_render_flag_forbids_render(fakes, capsys):
    code, out, _ = run(capsys, URL, "--no-render", "--dry-run")
    assert code == 0 and out == ""
    assert fakes["fetch"] == 1 and fakes["render"] == []


def test_render_and_no_render_conflict():
    with pytest.raises(SystemExit) as e:
        cli.main([URL, "--render", "--no-render"])
    assert e.value.code == 2


def test_saved_source_and_stdin_are_never_rendered(fakes, monkeypatch, capsys, tmp_path):
    saved = tmp_path / "empty.html"
    saved.write_text(EMPTY)
    code, out, _ = run(capsys, str(saved), "--render", "--dry-run")
    assert code == 0 and out == ""
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(EMPTY))
    run(capsys, "-", "--dry-run")
    assert fakes["render"] == [] and fakes["fetch"] == 0


def test_render_failure_counts_as_failed_page(fakes, monkeypatch, capsys):
    def boom(url, wait_ms):
        raise RenderError("headless Chrome failed")

    monkeypatch.setattr(cli, "render", boom)
    code, out, err = run(capsys, URL, "--dry-run")
    assert code == 1 and out == ""
    assert "headless Chrome failed" in err
