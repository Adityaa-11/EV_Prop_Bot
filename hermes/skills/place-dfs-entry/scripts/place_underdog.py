#!/usr/bin/env python3
"""Place or shadow-verify an Underdog slip from ENTRY_JSON env."""

from __future__ import annotations

import os
from pathlib import Path

from dfs_common import place_web_entry

# The pick'em board moved to this host. Read there on 2026-12-09.
BOARD_URL = os.getenv("UD_BOARD_URL", "https://app.underdogsports.com/pick-em/higher-lower/all")


def main() -> int:
    profile = Path(os.getenv("UD_BROWSER_PROFILE", str(Path.home() / ".ev-bot" / "underdog-profile")))
    return place_web_entry(platform="underdog", tag="ud", board_url=BOARD_URL, profile=profile)


if __name__ == "__main__":
    raise SystemExit(main())
