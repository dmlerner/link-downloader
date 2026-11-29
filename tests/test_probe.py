"""--probe against a local server (ldl/probe.py, the Cloudflare retry in ldl/inputs.py, and
the CLI wiring)."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ldl import cli, inputs
from ldl.extract import Filters, Link
from ldl.probe import Prober, probe_one


class Server:
    """Routes: path -> dict(status, head_status, headers, body, ctype, challenge_ua)."""

    def __init__(self):
        self.routes: dict[str, dict] = {}
        self.hits: list[tuple[str, str, dict]] = []  # (method, path, request headers)
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_HEAD(self):
                outer.serve(self, "HEAD")

            def do_GET(self):
                outer.serve(self, "GET")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()

    def url(self, path):
        return self.base + path

    def methods(self, path):
        return [m for m, p, _ in self.hits if p == path]

    def serve(self, h, method):
        with self.lock:
            self.hits.append((method, h.path, dict(h.headers)))
        route = self.routes.get(h.path, {"status": 404})
        status = route.get("status", 200)
        if method == "HEAD" and "head_status" in route:
            status = route["head_status"]
        headers = dict(route.get("headers", {}))
        body = route.get("body", b"")
        if route.get("challenge_ua") and route["challenge_ua"] in h.headers.get("User-Agent", ""):
            status, headers, body = 403, {"cf-mitigated": "challenge", "Content-Type": "text/html"}, b"Just a moment..."
        h.send_response(status)
        if "Content-Type" not in headers:
            h.send_header("Content-Type", route.get("ctype", "text/html; charset=utf-8"))
        h.send_header("Content-Length", str(len(body)))
        for k, v in headers.items():
            h.send_header(k, v)
        h.end_headers()
        if method == "GET":
            h.wfile.write(body)


@pytest.fixture
def srv():
    s = Server()
    yield s
    s.httpd.shutdown()


def probe(srv, path):
    import requests

    return probe_one(srv.url(path), requests.Session())


# --- one probe ---


def test_attachment_header_is_a_file(srv):
    srv.routes["/get?id=1"] = {
        "ctype": "application/octet-stream",
        "headers": {"Content-Disposition": 'attachment; filename="report.pdf"'},
    }
    a = probe(srv, "/get?id=1")
    assert (a.kind, a.url, a.name) == ("file", srv.url("/get?id=1"), "report.pdf")
    assert srv.methods("/get?id=1") == ["HEAD"]
    assert "Mozilla" in srv.hits[0][2]["User-Agent"]


def test_attachment_even_when_typed_html(srv):
    srv.routes["/export"] = {"headers": {"Content-Disposition": "attachment"}}
    assert probe(srv, "/export").kind == "file"


def test_non_html_type_is_a_file_named_after_final_url(srv):
    srv.routes["/files/tool.tar.gz/download"] = {"status": 302, "headers": {"Location": "/mirror/tool.tar.gz?x=1"}}
    srv.routes["/mirror/tool.tar.gz?x=1"] = {"ctype": "application/x-gzip"}
    a = probe(srv, "/files/tool.tar.gz/download")
    # The link keeps its own URL (stable across runs); the name comes from where it led.
    assert (a.kind, a.url, a.name) == ("file", srv.url("/files/tool.tar.gz/download"), "tool.tar.gz")


def test_bittorrent_type_is_a_torrent(srv):
    srv.routes["/dl?t=5"] = {"ctype": "application/x-bittorrent"}
    a = probe(srv, "/dl?t=5")
    assert (a.kind, a.url) == ("torrent", srv.url("/dl?t=5"))


def test_redirect_to_torrent_file_takes_final_url(srv):
    srv.routes["/get/5"] = {"status": 302, "headers": {"Location": "/t/thing.torrent"}}
    srv.routes["/t/thing.torrent"] = {"ctype": "application/octet-stream"}
    a = probe(srv, "/get/5")
    assert (a.kind, a.url) == ("torrent", srv.url("/t/thing.torrent"))


def test_redirect_to_magnet(srv):
    magnet = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=x"
    srv.routes["/magnet/9"] = {"status": 302, "headers": {"Location": magnet}}
    a = probe(srv, "/magnet/9")
    assert (a.kind, a.url) == ("magnet", magnet)


def test_html_page_stays_a_page(srv):
    srv.routes["/about"] = {}
    a = probe(srv, "/about")
    assert (a.kind, a.url) == ("page", srv.url("/about"))


def test_head_405_falls_back_to_get(srv):
    srv.routes["/download"] = {"head_status": 405, "ctype": "application/zip", "body": b"z" * 50_000}
    a = probe(srv, "/download")
    assert a.kind == "file"
    assert srv.methods("/download") == ["HEAD", "GET"]


def test_cloudflare_challenge_retries_with_plain_user_agent(srv):
    srv.routes["/cf/download"] = {"ctype": "application/zip", "challenge_ua": "Mozilla"}
    assert probe(srv, "/cf/download").kind == "file"
    uas = [h["User-Agent"] for _, p, h in srv.hits if p == "/cf/download"]
    assert "Mozilla" in uas[0] and uas[1] == inputs.PLAIN_USER_AGENT


def test_fetch_retries_cloudflare_challenge_too(srv):
    srv.routes["/cf-page"] = {"body": b"<a href='x.zip'>x</a>", "challenge_ua": "Mozilla"}
    got = inputs.fetch(srv.url("/cf-page"))
    assert got.html == "<a href='x.zip'>x</a>"


def test_plain_403_is_not_retried_with_another_user_agent(srv):
    srv.routes["/forbidden"] = {"status": 403}
    with pytest.raises(Exception):
        probe(srv, "/forbidden")
    assert len(srv.hits) == 2  # HEAD, then the GET fallback; no User-Agent retries


# --- the Prober: candidates, the cap, the rewrite ---


def page_links(srv, *paths, source="https://page.example/"):
    return [Link(url=srv.url(p), text=p, kind="page", source=source) for p in paths]


def test_prober_rewrites_only_probed_page_links(srv, capsys):
    srv.routes["/a"] = {"ctype": "application/pdf"}
    srv.routes["/b"] = {}
    out = Prober(Filters()).run(page_links(srv, "/a", "/b") + [Link("magnet:?xt=urn:btih:ab", kind="magnet")])
    assert [l.kind for l in out] == ["file", "page", "magnet"]
    assert out[0].name == "a" and out[0].source == "https://page.example/" and out[0].probed
    assert not any("Referer" in h for _, _, h in srv.hits)
    assert "probed 2 links: 1 file, 1 page" in capsys.readouterr().err


def test_prober_skips_links_that_fail_match_exclude(srv):
    srv.routes["/keep"] = {"ctype": "application/pdf"}
    srv.routes["/drop"] = {"ctype": "application/pdf"}
    import re

    f = Filters(match=re.compile("keep|drop"), exclude=re.compile("drop"))
    out = Prober(f).run(page_links(srv, "/keep", "/drop", "/other"))
    assert [l.kind for l in out] == ["file", "page", "page"]
    assert sorted(p for _, p, _ in srv.hits) == ["/keep"]


def test_probe_max_caps_probes_per_run(srv, capsys):
    for p in ("/1", "/2", "/3"):
        srv.routes[p] = {"ctype": "application/zip"}
    prober = Prober(Filters(), max_probes=2)
    out = prober.run(page_links(srv, "/1", "/2"))
    out += prober.run(page_links(srv, "/3", "/1"))  # a second page: /1 is not asked again
    prober.report()
    assert [l.kind for l in out] == ["file", "file", "page", "file"]
    assert len(srv.hits) == 2
    assert "1 page links not probed (--probe-max reached)" in capsys.readouterr().err


def test_unanswered_probe_stays_a_page(srv, capsys):
    out = Prober(Filters()).run(page_links(srv, "/nothing-here"))
    assert out[0].kind == "page"
    assert "1 unanswered" in capsys.readouterr().err


# --- the CLI ---


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def site(srv):
    srv.routes["/list"] = {
        "body": b"""<html><body>
            <a href="/about">About</a>
            <a href="/files/one.zip/download">one.zip</a>
            <a href="/files/two.pdf/download">two.pdf</a>
            <a href="/files/three.torrent/download">three</a>
        </body></html>"""
    }
    srv.routes["/about"] = {}
    srv.routes["/files/one.zip/download"] = {
        "ctype": "application/zip",
        "headers": {"Content-Disposition": "attachment; filename=one.zip"},
        "body": b"ONE",
    }
    srv.routes["/files/two.pdf/download"] = {"status": 302, "headers": {"Location": "/mirror/two.pdf"}}
    srv.routes["/mirror/two.pdf"] = {"ctype": "application/pdf", "body": b"TWO"}
    srv.routes["/files/three.torrent/download"] = {"ctype": "application/x-bittorrent"}
    return srv


def test_cli_without_probe_finds_no_files(site, capsys):
    code, out, err = run(capsys, site.url("/list"), "--no-render", "--dry-run")
    assert out == ""
    assert not any(m == "HEAD" for m, _, _ in site.hits)


def test_cli_probe_dry_run(site, capsys):
    code, out, err = run(capsys, site.url("/list"), "--probe", "--no-render", "--dry-run")
    assert code == 0
    assert out.splitlines() == [
        site.url("/files/one.zip/download"),
        site.url("/files/two.pdf/download"),
        site.url("/files/three.torrent/download"),
    ]
    assert "probed 4 links: 2 file, 1 torrent, 1 page" in err


def test_cli_ext_uses_probed_name(site, capsys):
    code, out, err = run(capsys, site.url("/list"), "--probe", "--ext", "pdf", "--no-render", "--dry-run")
    assert out.splitlines() == [site.url("/files/two.pdf/download")]


def test_cli_probe_then_download_then_skip(site, capsys, tmp_path):
    d = tmp_path / "out"
    argv = [site.url("/list"), "--probe", "--kind", "file", "--no-render", "-o", str(d)]
    code, out, err = run(capsys, *argv)
    assert code == 0, err
    assert (d / "one.zip").read_bytes() == b"ONE"
    assert (d / "two.pdf").read_bytes() == b"TWO"  # no Content-Disposition: named after the final URL
    # SourceForge answers a same-site Referer with an HTML interstitial: probed links send none.
    assert not any("Referer" in h for m, p, h in site.hits if p.startswith("/files/"))
    code, out, err = run(capsys, *argv)
    assert code == 0 and "saved" not in err


def test_cli_render_fallback_decided_after_probing(site, monkeypatch, capsys):
    rendered = []
    monkeypatch.setattr(cli, "render", lambda url, wait: rendered.append(url) or "<html></html>")
    code, out, err = run(capsys, site.url("/list"), "--probe", "--kind", "file", "--dry-run")
    assert rendered == [] and len(out.splitlines()) == 2
    # Without --probe the same page has no file links, so it falls back to rendering.
    code, out, err = run(capsys, site.url("/list"), "--kind", "file", "--dry-run")
    assert rendered == [site.url("/list")]


def test_cli_probe_max(site, capsys):
    code, out, err = run(capsys, site.url("/list"), "--probe", "--probe-max", "2", "--no-render", "--dry-run")
    assert out.splitlines() == [site.url("/files/one.zip/download")]
    assert "2 page links not probed (--probe-max reached)" in err
