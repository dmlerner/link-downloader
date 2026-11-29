"""Video and gallery sites: claim links for yt-dlp and gallery-dl, and hand them over.

See docs/plan.md, extra 3. A link is a `gallery` if one of gallery-dl's site extractors
claims it, else a `video` if one of yt-dlp's does. Only links that would otherwise be a
`page` are asked, so a ``.mp4`` stays a `file`. Many sites are claimed by both (imgur,
twitter, reddit, instagram, tiktok, ...); gallery-dl wins those because it fetches a
post's images as well as its videos, where yt-dlp fetches only videos.

Both tools run with the venv's own Python (``python -m yt_dlp``), one URL at a time, into
the files folder, each with a download archive there so a re-run skips what is done.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from .download import append_manifest, default_dir, now
from .extract import Link, classify

TOOLS = {"video": "yt-dlp", "gallery": "gallery-dl"}
YTDLP_ARCHIVE = "ldl-yt-dlp-archive.txt"
GALLERYDL_ARCHIVE = "ldl-gallery-dl-archive.sqlite3"
# Extractors that never make a link a video or gallery:
# - ones that claim any URL, or only with a prefix like "ytdl:" (not a site);
# - yt-dlp's "unsupported" ones (KnownPiracy, KnownDRM, ...), which exist to raise an error,
#   and the ones yt-dlp marks as not working;
# - sites whose pages are lists of files ldl scrapes better itself: every Wikimedia wiki
#   (gallery-dl takes an article's pictures, not the files it links), archive.org item
#   pages and Dropbox shares (yt-dlp takes only their audio and video).
GALLERYDL_SKIP = {"directlink", "generic", "ytdl", "recursive", "noop", "wikimedia"}  # category or basecategory
YTDLP_SKIP = {"Generic", "CommonMistakes", "UnicodeBOM", "ArchiveOrg", "Dropbox"}


def err(msg: str) -> None:
    print(f"ldl: {msg}", file=sys.stderr)


# --- claiming ---


@lru_cache(maxsize=1)
def _ytdlp_classes() -> tuple:
    from yt_dlp.extractor import gen_extractor_classes

    return tuple(
        c
        for c in gen_extractor_classes()
        if c.ie_key() not in YTDLP_SKIP
        and c.working()
        and not any(b.__name__ == "UnsupportedInfoExtractor" for b in c.__mro__)
    )


def claimed_by_ytdlp(url: str) -> bool:
    return any(c.suitable(url) for c in _ytdlp_classes())


def claimed_by_gallerydl(url: str) -> bool:
    from gallery_dl import extractor

    try:
        ex = extractor.find(url)
    except Exception:  # an extractor that chokes on a URL is not claiming it
        return False
    if ex is None:
        return False
    return not {ex.category, getattr(ex, "basecategory", "")} & GALLERYDL_SKIP


@lru_cache(maxsize=4096)
def claim(url: str) -> str | None:
    """'gallery', 'video', or None. Only for http(s) URLs that classify as a page."""
    if urlsplit(url).scheme.lower() not in ("http", "https") or classify(url) != "page":
        return None
    if claimed_by_gallerydl(url):
        return "gallery"
    if claimed_by_ytdlp(url):
        return "video"
    return None


def claim_links(links: list[Link], direct: bool = False) -> list[Link]:
    """`links` with page links the tools claim turned into video or gallery links.

    direct=True is for links the user listed: those are `file` even without an extension
    (extract.classify_direct), so they are asked when their URL alone says page."""
    out = []
    for link in links:
        if link.kind == "page" or (direct and link.kind == "file"):
            kind = claim(link.url)
            if kind:
                link = replace(link, kind=kind)
        out.append(link)
    return out


# --- the hand-off ---


def tool_cmd(kind: str) -> list[str]:
    if kind == "video":
        env, module = "LDL_YTDLP_CMD", "yt_dlp"
    else:
        env, module = "LDL_GALLERYDL_CMD", "gallery_dl"
    cmd = os.environ.get(env)
    return shlex.split(cmd) if cmd else [sys.executable, "-m", module]


def tool_args(kind: str, directory: Path, extra: str | None) -> list[str]:
    if kind == "video":
        args = ["-P", str(directory), "--download-archive", str(directory / YTDLP_ARCHIVE)]
    else:
        args = ["-d", str(directory), "--download-archive", str(directory / GALLERYDL_ARCHIVE)]
    return args + shlex.split(extra or "")


def handle(links: list[Link], args) -> int:
    """cli handler for the video and gallery kinds. Returns the number of failures.

    The tool's own output goes to stderr, so stdout stays clean."""
    kind = links[0].kind
    tool = TOOLS[kind]
    directory = Path(args.output or default_dir(args.inputs[0]))
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        err(f"cannot create {directory}: {e.strerror or e}")
        return len(links)
    extra = args.yt_dlp_args if kind == "video" else args.gallery_dl_args
    base = tool_cmd(kind)
    cmd = [*base, *tool_args(kind, directory, extra)]
    err(f"{kind}: {len(links)} to {tool}, into {directory}/")
    failed: list[tuple[str, str]] = []
    unrunnable = None
    for link in links:
        if unrunnable:
            code, problem = None, unrunnable
        else:
            try:
                code = subprocess.run([*cmd, link.url], stdin=subprocess.DEVNULL, stdout=2).returncode
                problem = None if code == 0 else f"{tool} exited {code}"
            except OSError as e:
                unrunnable = f"cannot run {shlex.join(base)}: {e.strerror or e}"
                code, problem = None, unrunnable
        rec = {"url": link.url, "tool": tool, "status": "failed" if problem else "done", "exit": code}
        rec.update(source=link.source, time=now())
        if problem:
            rec["error"] = problem
            failed.append((link.url, problem))
        append_manifest(directory, rec)
    err(f"{kind}: {len(links) - len(failed)} done by {tool}, {len(failed)} failed")
    for url, reason in failed:
        err(f"{kind} failed: {reason}: {url[:160]}")
    return len(failed)
