"""Run Freefall with the OpenCode Go key that DeepSeek Harness already stores.

The key is read from ~/.dsh/.credentials.yaml at every start and lives only in
this process's environment: it is never printed, copied to a file or saved as a
system variable. A new key set in the harness is picked up on the next start.
An OPENCODE_API_KEY that is already set wins.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

CREDENTIALS = Path.home() / ".dsh" / ".credentials.yaml"
REF = "OPENCODE_GO_API_KEY"


def harness_key(path: Path = CREDENTIALS) -> str:
    """The value of `refs: OPENCODE_GO_API_KEY`, or "" when it is not there."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    refs = re.search(r"^refs:[ \t]*\r?\n((?:[ \t]+.*(?:\r?\n|$)|[ \t]*\r?\n)*)", text, re.M)
    found = refs and re.search(rf"^[ \t]+{REF}:[ \t]*([\"']?)([^\s\"'#]+)\1[ \t]*\r?$", refs.group(1), re.M)
    return found.group(2) if found else ""


def use_harness_key() -> str:
    """Set the key for this process. Returns what is wrong, or ""."""
    if not os.environ.get("OPENCODE_API_KEY"):
        key = harness_key()
        if not key:
            return f"no {REF} in {CREDENTIALS}. Sign in to OpenCode Go in DeepSeek Harness."
        os.environ["OPENCODE_API_KEY"] = key
    return ""


def main() -> int:
    if problem := use_harness_key():
        print(f"error: {problem}", file=sys.stderr)
        return 2
    os.environ.setdefault("FREEFALL_INDICATOR", "1")
    from freefall.cli import main as freefall

    return freefall(sys.argv[1:]) or 0


if __name__ == "__main__":
    sys.exit(main())
