"""HTTP downloads against a local server (ldl/download.py, and the CLI wiring)."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ldl import cli, download
from ldl.download import default_dir, name_from_disposition, numbered, sanitize
from ldl.extract import Link


class Server:
    """Routes: path -> dict(body, ctype, headers, status, fail_first, delay, range)."""

    def __init__(self):
        self.routes: dict[str, dict] = {}
        self.hits: list[tuple[str, dict]] = []  # (path, request headers)
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                with outer.lock:
                    outer.hits.append((self.path, dict(self.headers)))
                    outer.active += 1
                    outer.max_active = max(outer.max_active, outer.active)
                try:
                    outer.serve(self)
                finally:
                    with outer.lock:
                        outer.active -= 1

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()

    def url(self, path):
        return self.base + path

    def serve(self, h):
        route = self.routes.get(h.path)
        if route is None:
            h.send_response(404)
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        time.sleep(route.get("delay", 0))
        if route.get("fail_first", 0) > 0:
            route["fail_first"] -= 1
            h.send_response(500)
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        if "redirect" in route:
            h.send_response(302)
            h.send_header("Location", route["redirect"])
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        body = route["body"]
        status, start = 200, 0
        rng = h.headers.get("Range")
        if rng and route.get("range", True):
            start = int(rng.split("=")[1].split("-")[0])
            status = 206
        h.send_response(status)
        h.send_header("Content-Type", route.get("ctype", "application/octet-stream"))
        h.send_header("Content-Length", str(len(body) - start))
        if status == 206:
            h.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
        for k, v in route.get("headers", {}).items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(body[start:])


@pytest.fixture
def srv():
    s = Server()
    yield s
    s.httpd.shutdown()


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(download, "BACKOFF", 0)


def links(srv, *paths, source=None):
    return [Link(url=srv.url(p), kind="file", source=source) for p in paths]


def manifest(d):
    return [json.loads(l) for l in (d / download.MANIFEST).read_text().splitlines()]


def run(d, ls, jobs=4):
    return download.Downloader(d, jobs).run(ls)


# --- names ---


def test_sanitize():
    assert sanitize("a/b\\c.txt") == "a_b_c.txt"
    assert sanitize("..hidden") == "hidden"
    assert sanitize("") == sanitize("..") == "download"
    long = "é" * 150 + ".tar.gz"
    out = sanitize(long)
    assert len(out.encode()) <= 200 and out.endswith(".tar.gz")


def test_disposition():
    assert name_from_disposition('attachment; filename="r e.pdf"') == "r e.pdf"
    assert name_from_disposition("attachment; filename=plain.zip") == "plain.zip"
    assert (
        name_from_disposition("attachment; filename=\"fallback.txt\"; filename*=UTF-8''na%C3%AFve%20x.txt")
        == "naïve x.txt"
    )
    assert name_from_disposition("inline") is None


def test_numbered_and_default_dir():
    assert numbered("hello-2.12.tar.gz", 1) == "hello-2.12-1.tar.gz"
    assert numbered("README", 2) == "README-2"
    assert default_dir("https://ftp.gnu.org/gnu/hello/") == "ftp.gnu.org-hello"
    assert default_dir("https://example.com/") == "example.com-index"
    assert default_dir("/some/where/links.txt") == "links"
    assert default_dir("-") == "ldl-download"


# --- downloads ---


def test_plain_file_referer_and_manifest(srv, tmp_path):
    srv.routes["/f/data.bin"] = {"body": b"x" * 100_000}
    res = run(tmp_path, links(srv, "/f/data.bin", source="https://page.example/p"))
    assert [(f, n) for _, f, n in res.done] == [("data.bin", 100_000)]
    assert (tmp_path / "data.bin").read_bytes() == b"x" * 100_000
    assert not list(tmp_path.glob("*.part"))
    assert srv.hits[0][1]["Referer"] == "https://page.example/p"
    assert "Mozilla" in srv.hits[0][1]["User-Agent"]
    (rec,) = manifest(tmp_path)
    assert rec["status"] == "done" and rec["file"] == "data.bin" and rec["bytes"] == 100_000
    assert rec["source"] == "https://page.example/p" and rec["time"]


def test_content_disposition_name(srv, tmp_path):
    srv.routes["/get?id=7"] = {
        "body": b"pdf",
        "headers": {"Content-Disposition": "attachment; filename*=UTF-8''R%C3%A9sum%C3%A9.pdf"},
    }
    res = run(tmp_path, links(srv, "/get?id=7"))
    assert res.done[0][1] == "Résumé.pdf"
    assert (tmp_path / "Résumé.pdf").read_bytes() == b"pdf"


def test_redirect_named_after_final_url(srv, tmp_path):
    srv.routes["/download/latest"] = {"redirect": "/files/tool-1.2.zip"}
    srv.routes["/files/tool-1.2.zip"] = {"body": b"zip"}
    res = run(tmp_path, links(srv, "/download/latest"))
    assert res.done[0][1] == "tool-1.2.zip"


def test_404_fails_without_retry(srv, tmp_path):
    res = run(tmp_path, links(srv, "/missing.zip"))
    assert res.failed and "HTTP 404" in res.failed[0][1]
    assert len(srv.hits) == 1
    assert manifest(tmp_path)[0]["status"] == "failed"
    assert not (tmp_path / "missing.zip").exists()


def test_500_then_success(srv, tmp_path):
    srv.routes["/flaky.bin"] = {"body": b"ok", "fail_first": 2}
    res = run(tmp_path, links(srv, "/flaky.bin"))
    assert res.done and len(srv.hits) == 3


def test_500_three_times_fails(srv, tmp_path):
    srv.routes["/down.bin"] = {"body": b"ok", "fail_first": 5}
    res = run(tmp_path, links(srv, "/down.bin"))
    assert res.failed and "HTTP 500" in res.failed[0][1] and len(srv.hits) == 3


def test_resume_from_part(srv, tmp_path):
    body = bytes(range(256)) * 400
    srv.routes["/big.bin"] = {"body": body}
    (tmp_path / "big.bin.part").write_bytes(body[:30_000])
    res = run(tmp_path, links(srv, "/big.bin"))
    assert res.done and (tmp_path / "big.bin").read_bytes() == body
    assert srv.hits[0][1]["Range"] == "bytes=30000-"
    assert len(srv.hits) == 1


def test_resume_ignored_by_server_starts_over(srv, tmp_path):
    body = b"0123456789" * 1000
    srv.routes["/norange.bin"] = {"body": body, "range": False}
    (tmp_path / "norange.bin.part").write_bytes(b"garbage")
    res = run(tmp_path, links(srv, "/norange.bin"))
    assert res.done and (tmp_path / "norange.bin").read_bytes() == body


def test_resume_part_named_by_content_disposition(srv, tmp_path):
    body = b"abcdef" * 1000
    srv.routes["/dl?id=1"] = {"body": body, "headers": {"Content-Disposition": 'attachment; filename="real.dat"'}}
    (tmp_path / "real.dat.part").write_bytes(body[:1000])
    res = run(tmp_path, links(srv, "/dl?id=1"))
    assert res.done and (tmp_path / "real.dat").read_bytes() == body
    assert "Range" not in srv.hits[0][1] and srv.hits[1][1]["Range"] == "bytes=1000-"


def test_name_clash_gets_suffix(srv, tmp_path):
    srv.routes["/a/same.txt"] = {"body": b"first"}
    srv.routes["/b/same.txt"] = {"body": b"second"}
    res = run(tmp_path, links(srv, "/a/same.txt", "/b/same.txt"), jobs=1)
    assert sorted(f for _, f, _ in res.done) == ["same-1.txt", "same.txt"]
    assert (tmp_path / "same.txt").read_bytes() == b"first"
    assert (tmp_path / "same-1.txt").read_bytes() == b"second"


def test_existing_unrelated_file_not_overwritten(srv, tmp_path):
    (tmp_path / "keep.txt").write_bytes(b"mine")
    srv.routes["/keep.txt"] = {"body": b"theirs"}
    res = run(tmp_path, links(srv, "/keep.txt"))
    assert (tmp_path / "keep.txt").read_bytes() == b"mine"
    assert res.done[0][1] == "keep-1.txt"


def test_html_instead_of_file_fails(srv, tmp_path):
    srv.routes["/report.pdf"] = {"body": b"<html>log in</html>", "ctype": "text/html; charset=utf-8"}
    res = run(tmp_path, links(srv, "/report.pdf"))
    assert res.failed and "HTML" in res.failed[0][1]
    assert not (tmp_path / "report.pdf").exists() and not (tmp_path / "report.pdf.part").exists()


def test_second_run_downloads_nothing(srv, tmp_path):
    srv.routes["/one.bin"] = {"body": b"1"}
    srv.routes["/two.bin"] = {"body": b"22"}
    ls = links(srv, "/one.bin", "/two.bin")
    assert len(run(tmp_path, ls).done) == 2
    srv.hits.clear()
    again = run(tmp_path, ls)
    assert not again.done and len(again.skipped) == 2 and srv.hits == []
    # a file that went missing (or changed size) is fetched again, into the same name
    (tmp_path / "two.bin").write_bytes(b"2")
    third = run(tmp_path, ls)
    assert [f for _, f, _ in third.done] == ["two.bin"]
    assert (tmp_path / "two.bin").read_bytes() == b"22"


def test_parallel(srv, tmp_path):
    for i in range(6):
        srv.routes[f"/p{i}.bin"] = {"body": b"x", "delay": 0.3}
    res = run(tmp_path, links(srv, *[f"/p{i}.bin" for i in range(6)]), jobs=3)
    assert len(res.done) == 6
    assert srv.max_active == 3


# --- CLI ---


def test_cli_list_to_folder_and_exit_codes(srv, tmp_path, capsys):
    srv.routes["/x/a.zip"] = {"body": b"a"}
    srv.routes["/x/b.zip"] = {"body": b"b"}
    lst = tmp_path / "mylinks.txt"
    lst.write_text(f"{srv.url('/x/a.zip')}\n{srv.url('/x/b.zip')}\n")
    out = tmp_path / "out"
    assert cli.main([str(lst), "-o", str(out), "-j", "2"]) == 0
    assert (out / "a.zip").exists() and (out / "b.zip").exists()
    assert "2 downloaded" in capsys.readouterr().err
    assert cli.main([str(lst), "-o", str(out)]) == 0
    assert "all 2 already done" in capsys.readouterr().err

    lst.write_text(f"{srv.url('/x/a.zip')}\n{srv.url('/x/gone.zip')}\n")
    assert cli.main([str(lst), "-o", str(out)]) == 1
    e = capsys.readouterr().err
    assert "1 failed" in e and "gone.zip" in e


def test_cli_page_and_default_dir(srv, tmp_path, capsys, monkeypatch):
    srv.routes["/dir/"] = {"body": b'<html><a href="f.txt">f</a><a href="other.html">o</a></html>', "ctype": "text/html"}
    srv.routes["/dir/f.txt"] = {"body": b"hello"}
    monkeypatch.chdir(tmp_path)
    assert cli.main([srv.url("/dir/"), "--no-render"]) == 0
    saved = tmp_path / "127.0.0.1-dir" / "f.txt"
    assert saved.read_bytes() == b"hello"
    assert srv.hits[-1][1]["Referer"] == srv.url("/dir/")


def test_cli_direct_file_url(srv, tmp_path, capsys):
    srv.routes["/pkg/thing.tar.gz.sig"] = {"body": b"sig", "ctype": "application/pgp-signature"}
    out = tmp_path / "one"
    assert cli.main([srv.url("/pkg/thing.tar.gz.sig"), "-o", str(out)]) == 0
    assert (out / "thing.tar.gz.sig").read_bytes() == b"sig"
