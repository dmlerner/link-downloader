"""Render a page with headless Chrome and return its DOM after JavaScript has run.

The command is the one in docs/plan.md (pipeline step 2). Every run gets a fresh,
throwaway --user-data-dir; never one of Alex's profiles.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile

BROWSERS = ("google-chrome", "chromium-browser")
DEFAULT_WAIT_MS = 15000
GRACE_S = 45  # on top of the virtual time budget before Chrome is killed


class RenderError(Exception):
    """Headless Chrome is missing, failed, or ran too long."""


def find_browser() -> str:
    for name in BROWSERS:
        path = shutil.which(name)
        if path:
            return path
    raise RenderError(f"can't render JavaScript: none of {', '.join(BROWSERS)} is installed")


def command(browser: str, url: str, wait_ms: int, profile: str) -> list[str]:
    return [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        f"--user-data-dir={profile}",
        f"--virtual-time-budget={wait_ms}",
        "--dump-dom",
        url,
    ]


def render(url: str, wait_ms: int = DEFAULT_WAIT_MS) -> str:
    """The page's DOM as HTML after `wait_ms` of virtual time."""
    browser = find_browser()
    timeout = wait_ms / 1000 + GRACE_S
    with tempfile.TemporaryDirectory(prefix="ldl-chrome-", ignore_cleanup_errors=True) as profile:
        # Own process group, so a timeout kills Chrome's helper processes too.
        proc = subprocess.Popen(
            command(browser, url, wait_ms, profile),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            out, errout = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise RenderError(f"headless Chrome took more than {timeout:.0f} s on {url}; killed it")
    html = out.decode("utf-8", errors="replace")
    if proc.returncode != 0 or not html.strip():
        tail = errout.decode("utf-8", errors="replace").strip().splitlines()[-3:]
        raise RenderError(
            f"headless Chrome failed on {url} (exit {proc.returncode})" + (": " + " | ".join(tail) if tail else "")
        )
    return html
