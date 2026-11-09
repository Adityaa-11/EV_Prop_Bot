#!/usr/bin/env python3
"""Fetch PrizePicks + Underdog from a Georgia residential IP and POST to Railway.

Railway datacenter IPs get 403/426 on those boards. Run this on the Georgia Mac
or Mini — not on Railway.

  EV_BACKEND_URL=https://web-production-f7afc.up.railway.app
  HERMES_API_KEY=...   # Railway Variables → HERMES_API_KEY
  python3 scripts/board_poller.py
  python3 scripts/board_poller.py --dry-run
  python3 scripts/board_poller.py --loop --interval 300

Does not place bets. Does not talk to Grok Bot or Instinct.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:
    pass

PP_LEAGUE_IDS = {
    "nba": 7,
    "nfl": 9,
    "mlb": 2,
    "nhl": 8,
    "wnba": 3,
    "ncaab": 20,
    "ncaaf": 15,
    "cfl": 11,
    "soccer": 82,
    "mls": 6,
    "epl": 14,
    "tennis": 24,
}
PP_HOSTS = (
    "https://partner-api.prizepicks.com",
    "https://api.prizepicks.com",
)
UD_URLS = (
    "https://api.underdogfantasy.com/v1/over_under_lines",
    "https://api.underdogfantasy.com/beta/v6/over_under_lines",
)
DEFAULT_BACKEND = "https://web-production-f7afc.up.railway.app"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _get_json(url: str, headers: dict[str, str], timeout: int = 45) -> tuple[int, dict | None]:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read())
            return response.status, payload if isinstance(payload, dict) else None
    except urllib.error.HTTPError as error:
        return error.code, None
    except Exception as exc:  # noqa: BLE001
        print(f"[board_poller] GET {url} failed: {exc}", file=sys.stderr)
        return 0, None


def fetch_prizepicks(sport: str) -> tuple[int, dict | None]:
    league_id = PP_LEAGUE_IDS.get(sport)
    if league_id is None:
        return 0, None
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://app.prizepicks.com/",
        "Origin": "https://app.prizepicks.com",
    }
    last_status = 0
    for host in PP_HOSTS:
        url = f"{host}/projections?league_id={league_id}&per_page=250&single_stat=true"
        status, payload = _get_json(url, headers)
        last_status = status
        if status == 200 and isinstance(payload, dict) and payload.get("data") is not None:
            return status, payload
    return last_status, None


def fetch_underdog() -> tuple[int, dict | None]:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://app.underdogsports.com",
        "Referer": "https://app.underdogsports.com/",
    }
    last_status = 0
    for url in UD_URLS:
        status, payload = _get_json(url, headers)
        last_status = status
        if (
            status == 200
            and isinstance(payload, dict)
            and payload.get("over_under_lines") is not None
        ):
            return status, payload
    return last_status, None


def post_boards(
    backend: str,
    hermes_key: str,
    sport: str,
    *,
    prizepicks: dict | None,
    underdog: dict | None,
) -> tuple[int, dict]:
    body = json.dumps(
        {
            "sport": sport,
            "source": "georgia-mac",
            "prizepicks": prizepicks,
            "underdog": underdog,
        }
    ).encode()
    request = urllib.request.Request(
        f"{backend.rstrip('/')}/api/hermes/boards",
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Hermes-Key": hermes_key,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"detail": raw.decode(errors="replace")[:400]}
        return error.code, payload


def poll_once(*, backend: str, hermes_key: str | None, sports: list[str], dry_run: bool) -> int:
    ud_status, underdog = fetch_underdog()
    ud_lines = len((underdog or {}).get("over_under_lines") or [])
    print(f"[board_poller] underdog status={ud_status} lines={ud_lines}")

    worst = 0
    for sport in sports:
        pp_status, prizepicks = fetch_prizepicks(sport)
        pp_rows = len((prizepicks or {}).get("data") or [])
        print(f"[board_poller] prizepicks {sport} status={pp_status} rows={pp_rows}")
        if dry_run:
            if pp_status != 200 and ud_status != 200:
                worst = 1
            continue
        if not hermes_key:
            print("[board_poller] HERMES_API_KEY is missing", file=sys.stderr)
            return 2
        http, payload = post_boards(
            backend,
            hermes_key,
            sport,
            prizepicks=prizepicks,
            underdog=underdog,
        )
        print(
            json.dumps(
                {
                    "sport": sport,
                    "http": http,
                    "prizepicks": payload.get("prizepicks"),
                    "underdog": payload.get("underdog"),
                    "count": payload.get("count"),
                    "detail": payload.get("detail"),
                }
            )
        )
        if http != 200:
            worst = 1
    return worst


def main() -> int:
    parser = argparse.ArgumentParser(description="Relay Georgia PP/UD boards to Railway")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--sports",
        default=os.getenv("BOARD_SPORTS") or os.getenv("PAPER_SPORTS") or "mlb,nfl,ncaaf",
    )
    arguments = parser.parse_args()
    sports = [sport.strip().lower() for sport in arguments.sports.split(",") if sport.strip()]
    backend = os.getenv("EV_BACKEND_URL") or os.getenv("BACKEND_URL") or DEFAULT_BACKEND
    hermes_key = os.getenv("HERMES_API_KEY")
    if not arguments.dry_run and not hermes_key:
        print(
            "Set HERMES_API_KEY (Railway Variables) before posting boards.",
            file=sys.stderr,
        )
        return 2

    while True:
        code = poll_once(
            backend=backend,
            hermes_key=hermes_key,
            sports=sports,
            dry_run=arguments.dry_run,
        )
        if not arguments.loop:
            return code
        time.sleep(max(30, arguments.interval))


if __name__ == "__main__":
    raise SystemExit(main())
