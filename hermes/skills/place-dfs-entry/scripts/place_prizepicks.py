#!/usr/bin/env python3
"""Place or shadow-verify a PrizePicks slip from ENTRY_JSON env."""

from __future__ import annotations

import os
from pathlib import Path

from dfs_common import place_web_entry

BOARD_URL = os.getenv("PP_BOARD_URL", "https://app.prizepicks.com/board")


def main() -> int:
    profile = Path(os.getenv("PP_BROWSER_PROFILE", str(Path.home() / ".ev-bot" / "prizepicks-profile")))
    return place_web_entry(platform="prizepicks", tag="pp", board_url=BOARD_URL, profile=profile)


if __name__ == "__main__":
    raise SystemExit(main())
