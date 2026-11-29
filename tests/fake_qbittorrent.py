#!/usr/bin/env python3
"""Stand-in for `qbittorrent` in tests. Never talks to a real client.

Appends its arguments as one JSON line to $LDL_FAKE_LOG, then, like qBittorrent, writes
`<hash>.fastresume` into $LDL_QBT_BACKUP_DIR for each magnet it was given, except hashes
listed (comma separated) in $LDL_FAKE_DROP. Exits with $LDL_FAKE_EXIT (default 0).
Parses hashes on its own so the tests do not check ldl against itself.
"""
import base64
import json
import os
import re
import sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("LDL_FAKE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"args": args, "display": os.environ.get("DISPLAY")}) + "\n")

backup = Path(os.environ["LDL_QBT_BACKUP_DIR"])
drop = {h.strip().lower() for h in os.environ.get("LDL_FAKE_DROP", "").split(",") if h.strip()}
for a in args:
    m = re.search(r"xt=urn:btih:([A-Za-z0-9]+)", a)
    if not m:
        continue
    h = m.group(1)
    h = base64.b32decode(h.upper()).hex() if len(h) == 32 else h.lower()
    if h not in drop:
        (backup / f"{h}.fastresume").write_bytes(b"fake")
sys.exit(int(os.environ.get("LDL_FAKE_EXIT", "0")))
