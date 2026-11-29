"""Hand magnet and .torrent links to the running qBittorrent. See docs/plan.md.

qBittorrent keeps one ``<infohash>.fastresume`` per torrent in BT_backup. We read that
directory (never write it) to skip magnets the client already has and to confirm that
the ones we hand over arrived. Handing over is a second ``qbittorrent`` invocation, which
forwards its arguments to the running instance and exits.
"""

from __future__ import annotations

import base64
import binascii
import os
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .extract import Link

DEFAULT_CMD = "qbittorrent"
DEFAULT_BACKUP_DIR = Path.home() / ".local/share/qBittorrent/BT_backup"
QBT_CONFIG_DIR = Path.home() / ".config/qBittorrent"
BATCH_SIZE = 10
BATCH_PAUSE = 2.0  # seconds between batches
CONFIRM_TIMEOUT = 30.0  # seconds to wait for .fastresume files after the last batch
CMD_TIMEOUT = 60.0  # one hand-off invocation
LAUNCH_TIMEOUT = 60.0  # starting qBittorrent when it is not running
POLL = 0.25


def err(msg: str) -> None:
    print(f"ldl: {msg}", file=sys.stderr)


def info_hash(magnet: str) -> str | None:
    """Lower-case hex v1 info-hash of a magnet link, or None if it has none we can read.

    Accepts 40 hex characters in either case, or the 32-character base32 form.
    """
    if urlsplit(magnet).scheme.lower() != "magnet":
        return None
    for key, value in parse_qsl(urlsplit(magnet).query, keep_blank_values=True):
        if key.lower() != "xt" or not value.lower().startswith("urn:btih:"):
            continue
        h = value[len("urn:btih:") :].strip()
        if len(h) == 40:
            try:
                bytes.fromhex(h)
            except ValueError:
                continue
            return h.lower()
        if len(h) == 32:
            try:
                return base64.b32decode(h.upper()).hex()
            except (binascii.Error, ValueError):
                continue
    return None


def backup_dir() -> Path:
    return Path(os.environ.get("LDL_QBT_BACKUP_DIR") or DEFAULT_BACKUP_DIR).expanduser()


def known_hashes(directory: Path) -> set[str]:
    """Hashes qBittorrent already has: the stems of BT_backup's .fastresume files."""
    try:
        return {p.stem.lower() for p in directory.glob("*.fastresume")}
    except OSError:
        return set()


def client_cmd(args) -> list[str]:
    cmd = getattr(args, "torrent_cmd", None) or os.environ.get("LDL_TORRENT_CMD") or DEFAULT_CMD
    return shlex.split(cmd)


def client_env() -> dict[str, str]:
    env = dict(os.environ)
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":0"
    return env


def client_flags(args) -> list[str]:
    flags = ["--skip-dialog=true", f"--add-paused={'true' if args.paused else 'false'}"]
    if args.save_path:
        flags.append(f"--save-path={args.save_path}")
    if args.category:
        flags.append(f"--category={args.category}")
    return flags


# --- making sure the real client is running ---


def is_real_client(cmd: list[str]) -> bool:
    """Only the real qbittorrent gets the is-it-running check; a substitute handles itself."""
    return os.path.basename(cmd[0]) == "qbittorrent"


def client_running() -> bool:
    """True if this user has a qbittorrent process."""
    if not shutil.which("pgrep"):
        return False
    r = subprocess.run(["pgrep", "-x", "-u", str(os.getuid()), "qbittorrent"], capture_output=True)
    return r.returncode == 0


def _ipc_socket_since(t0: float) -> bool:
    """qBittorrent is ready for hand-offs once it listens on ~/.config/qBittorrent/.*/s."""
    for sock in QBT_CONFIG_DIR.glob(".*/s"):
        try:
            if sock.is_socket() and sock.stat().st_mtime >= t0 - 1:
                return True
        except OSError:
            pass
    return False


def ensure_running(cmd: list[str]) -> bool:
    """Start qBittorrent detached if it is not running. Returns False if it never came up."""
    if not is_real_client(cmd) or client_running():
        return True
    err("qBittorrent is not running, starting it")
    t0 = time.time()
    subprocess.Popen(
        ["setsid", *cmd],
        env=client_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + LAUNCH_TIMEOUT
    while time.monotonic() < deadline:
        if client_running() and _ipc_socket_since(t0):
            time.sleep(2)  # let it finish loading its torrents before we talk to it
            return True
        time.sleep(0.5)
    err(f"qBittorrent did not come up within {LAUNCH_TIMEOUT:.0f} s")
    return False


# --- the hand-off ---


@dataclass
class Result:
    done: list[str] = field(default_factory=list)
    known: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)


def _batches(items: list, n: int):
    for i in range(0, len(items), n):
        yield items[i : i + n]


def hand_off(links: list[Link], args) -> Result:
    res = Result()
    bdir = backup_dir()
    have = known_hashes(bdir)

    todo: list[tuple[str, str | None]] = []  # (url, hash or None)
    seen: set[str] = set()
    for link in links:
        h = info_hash(link.url) if link.kind == "magnet" else None
        if h is not None:
            if h in have:
                res.known.append(link.url)
                continue
            if h in seen:
                continue  # same torrent, different trackers or name
            seen.add(h)
        todo.append((link.url, h))
    if not todo:
        return res

    if args.dry_run:
        return res

    cmd = client_cmd(args)
    if not ensure_running(cmd):
        res.failed.extend((url, "qBittorrent not running") for url, _ in todo)
        return res

    flags = client_flags(args)
    env = client_env()
    waiting: dict[str, str] = {}  # hash -> url
    unrunnable = None  # once the command cannot even be started, skip the other batches
    for i, batch in enumerate(_batches(todo, BATCH_SIZE)):
        if unrunnable:
            res.failed.extend((url, unrunnable) for url, _ in batch)
            continue
        if i:
            time.sleep(BATCH_PAUSE)
        urls = [url for url, _ in batch]
        try:
            r = subprocess.run(
                [*cmd, *flags, *urls],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=CMD_TIMEOUT,
            )
            problem = None if r.returncode == 0 else f"client exited {r.returncode}: {r.stderr.strip()[:200]}"
        except OSError as e:
            problem = unrunnable = f"cannot run {shlex.join(cmd)}: {e.strerror or e}"
        except subprocess.TimeoutExpired:
            problem = f"client did not exit within {CMD_TIMEOUT:.0f} s"
        for url, h in batch:
            if problem:
                res.failed.append((url, problem))
            elif h is None:
                res.done.append(url)  # .torrent URL or unreadable hash: nothing to check
            else:
                waiting[h] = url

    deadline = time.monotonic() + CONFIRM_TIMEOUT
    while waiting:
        for h in [h for h in waiting if (bdir / f"{h}.fastresume").exists()]:
            res.done.append(waiting.pop(h))
        if not waiting or time.monotonic() >= deadline:
            break
        time.sleep(POLL)
    for h, url in waiting.items():
        res.failed.append((url, f"not in qBittorrent after {CONFIRM_TIMEOUT:.0f} s ({h})"))
    return res


def handle(links: list[Link], args) -> int:
    """cli handler for the magnet and torrent kinds. Returns the number of failures."""
    res = hand_off(links, args)
    if res.known:
        err(f"torrents: {len(res.known)} already in qBittorrent")
    if res.done:
        verb = "added paused" if args.paused else "added and started"
        err(f"torrents: {len(res.done)} handed to qBittorrent and {verb}")
    for url, reason in res.failed:
        err(f"torrent failed: {reason}: {url[:120]}")
    return len(res.failed)
