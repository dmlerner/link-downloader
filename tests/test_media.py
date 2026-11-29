import json
import shlex
import sys
from pathlib import Path

import pytest

from ldl import cli, media
from ldl.extract import Link, extract_links

FIX = Path(__file__).parent / "fixtures"
FAKE = Path(__file__).parent / "fake_media.py"

YOUTUBE = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
IMGUR = "https://imgur.com/a/abc123"
FLICKR = "https://www.flickr.com/photos/user/albums/123"


# --- claiming (real yt-dlp and gallery-dl extractors; no network) ---


@pytest.mark.parametrize(
    "url, kind",
    [
        (YOUTUBE, "video"),
        ("https://vimeo.com/123456", "video"),
        (IMGUR, "gallery"),  # both claim it: gallery-dl wins
        ("https://x.com/u/status/123", "gallery"),
        (FLICKR, "gallery"),
        ("https://ftp.gnu.org/gnu/hello/", None),
        ("https://thepiratebay.org/search.php?q=ubuntu", None),
        ("https://example.com/foo/bar", None),
        ("https://en.wikipedia.org/wiki/Kitten", None),  # scraped: ldl does better there
        ("https://archive.org/details/foo", None),
        ("https://www.dropbox.com/sh/abc/def", None),
        ("https://gofile.io/d/abc", "gallery"),  # yt-dlp's KnownPiracy never claims
        ("https://www.fandom.com/x", None),  # gallery-dl's find() raises on it
        ("https://example.com/clip.mp4", None),  # a file, never asked
        ("magnet:?xt=urn:btih:" + "a" * 40, None),
    ],
)
def test_claim(url, kind):
    assert media.claim(url) == kind


def test_page_links_claimed_files_untouched():
    html = f"""<a href="{YOUTUBE}">v</a><a href="{IMGUR}">g</a>
    <a href="https://example.com/clip.mp4">f</a><a href="https://ftp.gnu.org/gnu/">p</a>"""
    links = media.claim_links(extract_links(html, page_url="https://example.com/"))
    assert [l.kind for l in links] == ["video", "gallery", "file", "page"]


def test_direct_links_claimed_only_when_extension_less():
    links = [Link(YOUTUBE, kind="file"), Link("https://example.com/download?id=3", kind="file")]
    assert [l.kind for l in media.claim_links(links, direct=True)] == ["video", "file"]
    assert [l.kind for l in media.claim_links(links)] == ["file", "file"]


# --- the CLI against the fake tools ---


@pytest.fixture
def fake(tmp_path, monkeypatch):
    log = tmp_path / "fake.log"
    cmd = shlex.join([sys.executable, str(FAKE)])
    monkeypatch.setenv("LDL_YTDLP_CMD", cmd + " ytdlp")
    monkeypatch.setenv("LDL_GALLERYDL_CMD", cmd + " gallerydl")
    monkeypatch.setenv("LDL_FAKE_LOG", str(log))
    monkeypatch.delenv("LDL_FAKE_EXIT", raising=False)
    monkeypatch.delenv("LDL_FAKE_FAIL", raising=False)

    class F:
        out = tmp_path / "out"

        @staticmethod
        def calls():
            return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []

        @staticmethod
        def manifest():
            path = F.out / "ldl-manifest.jsonl"
            return [json.loads(l) for l in path.read_text().splitlines()]

    return F


def run(capsys, fake, *argv):
    code = cli.main([*argv, "-o", str(fake.out)])
    out, err = capsys.readouterr()
    return code, out, err


def test_video_input_goes_to_ytdlp(fake, capsys):
    code, out, err = run(capsys, fake, YOUTUBE)
    assert code == 0 and out == ""
    d = str(fake.out)
    assert fake.calls() == [["ytdlp", "-P", d, "--download-archive", f"{d}/ldl-yt-dlp-archive.txt", YOUTUBE]]
    assert "not scraped" in err
    (rec,) = fake.manifest()
    assert rec["url"] == YOUTUBE and rec["tool"] == "yt-dlp" and rec["status"] == "done" and rec["exit"] == 0


def test_gallery_input_goes_to_gallerydl_with_args(fake, capsys):
    code, _, _ = run(capsys, fake, FLICKR, "--gallery-dl-args", "--range 1-3")
    assert code == 0
    d = str(fake.out)
    assert fake.calls() == [
        ["gallerydl", "-d", d, "--download-archive", f"{d}/ldl-gallery-dl-archive.sqlite3", "--range", "1-3", FLICKR]
    ]


def test_ytdlp_args_split(fake, capsys):
    run(capsys, fake, YOUTUBE, "--yt-dlp-args", "-f 'best[height<=360]' --no-mtime")
    assert fake.calls()[0][-4:] == ["-f", "best[height<=360]", "--no-mtime", YOUTUBE]


def test_scrape_fetches_the_page_instead(fake, capsys, monkeypatch):
    seen = []

    def fake_scrape(page, args, filters, session, prober=None):
        seen.append(page.url)
        return [], "<html></html>", False

    monkeypatch.setattr(cli, "scrape", fake_scrape)
    code, _, _ = run(capsys, fake, YOUTUBE, "--scrape", "--no-render")
    assert seen == [YOUTUBE] and fake.calls() == [] and code == 0


def test_dry_run_prints_input_hands_nothing(fake, capsys):
    code, out, _ = run(capsys, fake, YOUTUBE, "--dry-run")
    assert code == 0 and out == YOUTUBE + "\n" and fake.calls() == []


def test_explicit_kind_applies_to_inputs(fake, capsys):
    code, out, _ = run(capsys, fake, YOUTUBE, "--kind", "magnet", "--dry-run")
    assert out == ""


def test_page_videos_need_kind(fake, capsys, tmp_path):
    page = tmp_path / "p.html"
    page.write_text(f'<a href="{YOUTUBE}">v</a><a href="{IMGUR}">g</a><a href="x.zip">z</a>')
    _, out, _ = run(capsys, fake, str(page), "--base", "https://example.com/", "--dry-run")
    assert out.split() == ["https://example.com/x.zip"]
    _, out, _ = run(capsys, fake, str(page), "--base", "https://example.com/", "--dry-run", "--kind", "video")
    assert out.split() == [YOUTUBE]
    _, out, _ = run(capsys, fake, str(page), "--base", "https://example.com/", "--dry-run", "--kind", "gallery,video")
    assert out.split() == [YOUTUBE, IMGUR]


def test_list_entries_claimed(fake, capsys, tmp_path):
    lst = tmp_path / "links.txt"
    lst.write_text(f"{YOUTUBE}\n{IMGUR}\n")
    code, _, _ = run(capsys, fake, str(lst))
    assert code == 0
    assert [c[0] for c in fake.calls()] == ["ytdlp", "gallerydl"]


def test_failure_exits_1_and_is_recorded(fake, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("LDL_FAKE_FAIL", "vimeo")
    lst = tmp_path / "links.txt"
    lst.write_text(f"https://vimeo.com/1\n{YOUTUBE}\n")
    code, _, err = run(capsys, fake, str(lst))
    assert code == 1
    assert len(fake.calls()) == 2  # one failure does not stop the rest
    assert [(r["status"], r["exit"]) for r in fake.manifest()] == [("failed", 1), ("done", 0)]
    assert "yt-dlp exited 1" in err


def test_missing_tool_tried_once(fake, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("LDL_YTDLP_CMD", "/nonexistent/yt-dlp")
    lst = tmp_path / "links.txt"
    lst.write_text(f"https://vimeo.com/1\n{YOUTUBE}\n")
    code, _, err = run(capsys, fake, str(lst))
    assert code == 1
    assert err.count("cannot run /nonexistent/yt-dlp:") == 2  # named for each failed link
    assert [r["status"] for r in fake.manifest()] == ["failed", "failed"]


def test_default_tools_are_the_venvs(monkeypatch):
    monkeypatch.delenv("LDL_YTDLP_CMD")
    monkeypatch.delenv("LDL_GALLERYDL_CMD")
    assert media.tool_cmd("video") == [sys.executable, "-m", "yt_dlp"]
    assert media.tool_cmd("gallery") == [sys.executable, "-m", "gallery_dl"]


def test_media_records_never_count_as_downloaded_files(fake, capsys, tmp_path):
    from ldl.download import Downloader

    run(capsys, fake, YOUTUBE)
    d = Downloader(fake.out)
    assert d.owners == {}
