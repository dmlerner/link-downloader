"""HTTP file downloads into one flat folder, with a manifest. See docs/plan.md, step 6.

Each file streams to ``NAME.part`` and is renamed when complete. A ``.part`` left by an
earlier run is resumed with a Range request when the server honours it. Every attempt is
appended to ``DIR/ldl-manifest.jsonl``; a URL whose last record is ``done`` and whose
file is still there at the recorded size is skipped without a request.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests

from .extract import Link
from .inputs import HTML_TYPES, is_url, request

MANIFEST = "ldl-manifest.jsonl"
DEFAULT_JOBS = 4
TRIES = 3
BACKOFF = 2.0  # seconds before the 2nd try; doubled for the 3rd. Tests set it to 0.
CHUNK = 1 << 16
MAX_NAME_BYTES = 200
FALLBACK_NAME = "download"

_RETRY_ERRORS = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)
_CD_STAR_RE = re.compile(r"filename\*\s*=\s*([\w!#$%&+^`{}~.-]+)'[^']*'([^;]+)", re.I)
_CD_RE = re.compile(r'filename\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;]+))', re.I)
_BAD_CHARS_RE = re.compile(r'[\x00-\x1f\x7f/\\]')
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-\d+/(\d+|\*)", re.I)


def err(msg: str) -> None:
    print(f"ldl: {msg}", file=sys.stderr)


# --- names ---


def sanitize(name: str) -> str:
    """A safe flat file name: no path separators or control characters, no leading dot,
    at most MAX_NAME_BYTES bytes of UTF-8 (the extension is kept when cutting)."""
    name = _BAD_CHARS_RE.sub("_", name).strip().lstrip(".").strip()
    if not name or name in (".", ".."):
        return FALLBACK_NAME
    if len(name.encode()) > MAX_NAME_BYTES:
        stem, ext = _split_ext(name)
        if len(ext.encode()) > 20:
            stem, ext = name, ""
        room = MAX_NAME_BYTES - len(ext.encode())
        stem = stem.encode()[:room].decode(errors="ignore")
        name = stem + ext
    return name


def _split_ext(name: str) -> tuple[str, str]:
    """('hello-2.12', '.tar.gz') for 'hello-2.12.tar.gz'; ('notes', '.txt'); ('README', '')."""
    m = re.search(r"(\.tar)?\.[A-Za-z0-9]{1,10}$", name)
    if not m or m.start() == 0:
        return name, ""
    return name[: m.start()], name[m.start() :]


def numbered(name: str, n: int) -> str:
    """name-N.ext, the N-th alternative for a clashing name."""
    stem, ext = _split_ext(name)
    return f"{stem}-{n}{ext}"


def name_from_disposition(header: str | None) -> str | None:
    """File name from a Content-Disposition header (filename* wins over filename)."""
    if not header:
        return None
    m = _CD_STAR_RE.search(header)
    if m:
        charset, value = m.group(1), m.group(2).strip().strip('"')
        try:
            return unquote(value, encoding=charset, errors="replace")
        except LookupError:
            return unquote(value)
    m = _CD_RE.search(header)
    if m:
        value = m.group(1) if m.group(1) is not None else m.group(2).strip()
        return re.sub(r"\\(.)", r"\1", value) or None
    return None


def name_from_url(url: str) -> str:
    segment = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    return segment or FALLBACK_NAME


def default_dir(first_input: str) -> str:
    """Folder name when -o is not given: <host>-<last path segment or index> for a URL,
    the file's stem for a list or saved page, 'ldl-download' for stdin or a magnet."""
    if is_url(first_input):
        parts = urlsplit(first_input)
        segment = unquote(parts.path.rstrip("/").rsplit("/", 1)[-1]) or "index"
        raw = f"{parts.hostname or 'download'}-{segment}"
    elif first_input == "-" or first_input.lower().startswith("magnet:"):
        raw = "ldl-download"
    else:
        raw = Path(first_input).stem
    return sanitize(raw)


# --- manifest ---


@dataclass
class Record:
    url: str
    file: str
    bytes: int
    status: str  # done / failed
    source: str | None
    time: str
    error: str | None = None


def read_manifest(directory: Path) -> dict[str, dict]:
    """Last manifest record per URL. Unreadable lines are ignored."""
    last: dict[str, dict] = {}
    path = directory / MANIFEST
    if not path.exists():
        return last
    for line in path.read_text(errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("url"), str):
            last[rec["url"]] = rec
    return last


def append_manifest(directory: Path, rec: dict) -> None:
    """One JSON line onto DIR/ldl-manifest.jsonl. media.py writes its own records here too
    (url, tool, status, exit); they have no `file`, so they never count as complete."""
    with (directory / MANIFEST).open("a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _is_complete(directory: Path, rec: dict | None) -> bool:
    if not rec or rec.get("status") != "done" or not rec.get("file"):
        return False
    path = directory / rec["file"]
    return path.is_file() and path.stat().st_size == rec.get("bytes")


# --- one run ---


class Failure(Exception):
    """A download that should not be retried (or ran out of tries)."""


class _Retry(Exception):
    pass


@dataclass
class Result:
    done: list[tuple[str, str, int]] = field(default_factory=list)  # (url, file, bytes)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (url, file)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)


class Downloader:
    def __init__(self, directory: Path, jobs: int = DEFAULT_JOBS, cookies=None):
        self.dir = directory
        self.jobs = jobs
        self.cookies = cookies  # --logged-in's jar: sent where it matches, never recorded
        self.lock = threading.Lock()
        self.local = threading.local()
        self.manifest = read_manifest(directory)
        # name -> url that owns it: done files from the manifest, plus claims this run
        self.owners: dict[str, str] = {}
        for url, rec in self.manifest.items():
            if rec.get("file") and rec.get("status") == "done":
                self.owners.setdefault(rec["file"], url)

    def session(self) -> requests.Session:
        s = getattr(self.local, "session", None)
        if s is None:
            s = self.local.session = requests.Session()
        return s

    def claim(self, url: str, wanted: str) -> str:
        """Reserve a file name for url: wanted, or wanted-1, wanted-2... if another URL
        has it, or a file not ours is already there."""
        with self.lock:
            for n in range(0, 10_000):
                name = wanted if n == 0 else numbered(wanted, n)
                owner = self.owners.get(name)
                if owner == url:
                    return name
                if owner is None and not (self.dir / name).exists():
                    self.owners[name] = url
                    return name
            raise Failure(f"no free name for {wanted}")

    def record(self, rec: Record) -> None:
        with self.lock:
            append_manifest(self.dir, rec.__dict__)

    def run(self, links: list[Link]) -> Result:
        res = Result()
        todo = []
        for link in links:
            rec = self.manifest.get(link.url)
            if _is_complete(self.dir, rec):
                res.skipped.append((link.url, rec["file"]))
            else:
                todo.append(link)
        with ThreadPoolExecutor(max_workers=self.jobs) as pool:
            for link, outcome in zip(todo, pool.map(self._one, todo)):
                if isinstance(outcome, tuple):
                    res.done.append(outcome)
                else:
                    res.failed.append((link.url, outcome))
        return res

    def _one(self, link: Link):
        """Download one link with retries. Returns (url, file, bytes) or a failure reason."""
        name = None
        for attempt in range(TRIES):
            if attempt:
                time.sleep(BACKOFF * 2 ** (attempt - 1))
            try:
                name, size = self._attempt(link)
            except _Retry as e:
                reason = str(e)
                continue
            except Failure as e:
                reason = str(e)
                break
            self.record(Record(link.url, name, size, "done", link.source, now()))
            err(f"saved {name} ({size:,} bytes)")
            return (link.url, name, size)
        self.record(Record(link.url, name or "", 0, "failed", link.source, now(), reason))
        return reason

    def _attempt(self, link: Link) -> tuple[str, int]:
        """One GET. Resumes NAME.part with a Range request when one is there. The name is
        only known for sure from the response, so a guess (the manifest's, else the URL's)
        decides what to resume, and a wrong guess costs one more request."""
        headers = {}
        if link.source and not link.probed:  # see probe.py on Referer
            headers["Referer"] = link.source
        rec = self.manifest.get(link.url)
        guess = (rec or {}).get("file") or sanitize(name_from_url(link.url))
        resume = True
        for _ in range(3):
            offset = _part_size(self.dir / (guess + ".part")) if resume else 0
            h = dict(headers)
            if offset:
                h["Range"] = f"bytes={offset}-"
            try:
                r = request(self.session(), link.url, headers=h, stream=True, cookies=self.cookies)
            except _RETRY_ERRORS as e:
                raise _Retry(f"network error: {e.__class__.__name__}")
            except requests.RequestException as e:
                raise Failure(str(e))
            with r:
                if r.status_code >= 500:
                    raise _Retry(f"HTTP {r.status_code}")
                if r.status_code == 416 and offset:  # the .part is no use to this server
                    _move_aside(self.dir / (guess + ".part"))
                    continue
                if r.status_code >= 400:
                    raise Failure(f"HTTP {r.status_code}")
                ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if ctype in HTML_TYPES:
                    raise Failure(f"got an HTML page ({ctype}), not a file")
                wanted = name_from_disposition(r.headers.get("Content-Disposition")) or name_from_url(r.url)
                name = self.claim(link.url, sanitize(wanted))
                part = self.dir / (name + ".part")
                if r.status_code == 206:
                    if offset and name == guess and _range_start(r) == offset:
                        return name, self._save(r, part, offset)
                    if name == guess:
                        resume = False  # a partial answer we cannot use: ask for all of it
                    guess = name
                    continue
                if name != guess and resume and _part_size(part):
                    guess = name  # the real name has a .part: ask again, resuming it
                    continue
                return name, self._save(r, part, 0)  # a 200 (a Range ignored means start over)
        raise Failure("server kept answering with partial content we could not use")

    def _save(self, r: requests.Response, part: Path, start: int) -> int:
        expected = r.headers.get("Content-Length")
        expected = int(expected) + start if expected and expected.isdigit() else None
        written = start
        try:
            with part.open("ab" if start else "wb") as f:
                for chunk in r.iter_content(CHUNK):
                    f.write(chunk)
                    written += len(chunk)
        except _RETRY_ERRORS as e:
            raise _Retry(f"network error mid-file: {e.__class__.__name__}")
        except OSError as e:
            raise Failure(f"cannot write {part.name}: {e.strerror or e}")
        if expected is not None and written != expected:
            raise _Retry(f"short read: {written:,} of {expected:,} bytes")
        final = part.with_name(part.name[: -len(".part")])
        os.replace(part, final)
        return final.stat().st_size


def _part_size(part: Path) -> int:
    try:
        return part.stat().st_size
    except OSError:
        return 0


def _range_start(r: requests.Response) -> int | None:
    m = _CONTENT_RANGE_RE.match(r.headers.get("Content-Range", ""))
    return int(m.group(1)) if m else None


def _move_aside(part: Path) -> None:
    """An unusable .part is kept, renamed, rather than deleted."""
    if part.exists():
        part.rename(part.with_name(f"{part.name}.bad-{int(time.time())}"))


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# --- cli handler ---


def handle(links: list[Link], args) -> int:
    """cli handler for the file kind. Returns the number of failures."""
    directory = Path(args.output or default_dir(args.inputs[0]))
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        err(f"cannot create {directory}: {e.strerror or e}")
        return len(links)
    err(f"files: {len(links)} into {directory}/")
    res = Downloader(directory, args.jobs, getattr(args, "cookies", None)).run(links)
    if res.skipped and not res.done and not res.failed:
        err(f"files: all {len(res.skipped)} already done, nothing downloaded")
    else:
        err(
            f"files: {len(res.done)} downloaded, {len(res.skipped)} already done, "
            f"{len(res.failed)} failed"
        )
    for url, reason in res.failed:
        err(f"file failed: {reason}: {url[:160]}")
    return len(res.failed)
