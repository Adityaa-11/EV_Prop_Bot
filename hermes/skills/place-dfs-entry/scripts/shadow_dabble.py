#!/usr/bin/env python3
"""Force EXECUTION_SHADOW_MODE and run place_dabble.py. Never taps Submit."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

os.environ["EXECUTION_SHADOW_MODE"] = "true"
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dabble_android import build_shadow_entry
from place_dabble import main


def _fetch_dabble_props(base_url: str, sport: str) -> list[dict]:
    url = f"{base_url.rstrip('/')}/api/props?sport={sport}&platform=dabble"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode())
    return list(payload.get("props") or [])


def ensure_entry_json() -> None:
    if os.environ.get("ENTRY_JSON"):
        return
    base_url = os.getenv("EV_BACKEND_URL", "https://web-production-f7afc.up.railway.app")
    sports = [part.strip() for part in os.getenv("SHADOW_TEST_SPORTS", "nfl,ncaaf,tennis").split(",") if part.strip()]
    props: list[dict] = []
    errors: list[str] = []
    for sport in sports:
        try:
            props = _fetch_dabble_props(base_url, sport)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            errors.append(f"{sport}:{exc}")
            continue
        if len(props) >= 2:
            break
    try:
        entry = build_shadow_entry(props)
    except ValueError as exc:
        detail = "; ".join(errors) if errors else "board_empty"
        print(f"Could not build a 2-leg Dabble shadow entry ({exc}: {detail})")
        raise SystemExit(2) from exc
    os.environ["ENTRY_JSON"] = json.dumps(entry)
    print("Shadow test legs (will not submit):")
    for leg in entry["legs"]:
        print(f"  {leg['player_name']} OVER {leg['line']} {leg.get('stat_type') or ''}".rstrip())


if __name__ == "__main__":
    ensure_entry_json()
    raise SystemExit(main())
