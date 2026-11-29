#!/usr/bin/env python3
"""Stand-in for yt-dlp and gallery-dl in tests. Never downloads anything.

Appends its arguments as one JSON line to $LDL_FAKE_LOG and exits with $LDL_FAKE_EXIT
(default 0), or 1 when the URL (the last argument) contains $LDL_FAKE_FAIL.
"""
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["LDL_FAKE_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
fail = os.environ.get("LDL_FAKE_FAIL")
if fail and args and fail in args[-1]:
    sys.exit(1)
sys.exit(int(os.environ.get("LDL_FAKE_EXIT", "0")))
