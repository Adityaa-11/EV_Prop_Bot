#!/usr/bin/env python3
"""Read the PrizePicks and Underdog boards and relay them to Railway.

Railway reads both boards itself whenever the apps let its IP in. This is the
backup for when they do not: run it on a Georgia machine (the Mac or the Mini).

  python3 scripts/board_poller.py --dry-run --sports nfl   # print counts, post nothing
  python3 scripts/board_poller.py                           # post once
  python3 scripts/board_poller.py --loop --interval 300

  EV_BACKEND_URL=https://web-production-f7afc.up.railway.app
  HERMES_API_KEY=...   # Railway Variables -> HERMES_API_KEY (not needed for --dry-run)

Talks only to PrizePicks, Underdog and the backend. Never calls The Odds API.
Does not place bets. Does not talk to Grok Bot or Instinct.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:
    pass

from board_parsers import (  # noqa: E402
    PP_LEAGUE_IDS,
    PP_PROJECTION_HOSTS,
    UD_BOARD_URLS,
    UD_SPORTS,
    parse_prizepicks_board,
    parse_underdog_board,
    prizepicks_projections_url,
    slim_prizepicks_board,
    slim_underdog_board,
)

DEFAULT_BACKEND = "https://web-production-f7afc.up.railway.app"
# Both boards answer a plain client. No browser headers are needed or sent.
HEADERS = {
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
    "User-Agent": "ev-board-poller/1.0",
}
# PrizePicks allows about two board reads a minute per IP and answers 429 past
# that. Space the league reads out, and on a 429 wait a minute and try once more.
PRIZEPICKS_PAUSE_SECONDS = float(os.getenv("BOARD_PRIZEPICKS_PAUSE_SECONDS", "31"))
PRIZEPICKS_RETRY_SECONDS = float(os.getenv("BOARD_PRIZEPICKS_RETRY_SECONDS", "60"))

GetJson = Callable[[str], "tuple[int, Any]"]


def get_json(url: str, timeout: int = 60) -> tuple[int, Any]:
    """GET a JSON document. Returns (HTTP status, payload); status 0 means no answer."""
    request = urllib.request.Request(url, headers=HEADERS, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            return response.status, json.loads(raw)
    except urllib.error.HTTPError as error:
        return error.code, None
    except Exception as exc:  # noqa: BLE001
        print(f"[board_poller] GET {url} failed: {exc}", file=sys.stderr)
        return 0, None


def fetch_prizepicks(
    sport: str,
    fetch: GetJson = get_json,
    *,
    retry_wait: float = PRIZEPICKS_RETRY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, dict | None]:
    """One league's projections.

    The second host is only tried when the first fails outright. A 429 means
    wait: it is retried once on the same host and never sent to the second one,
    which is behind a captcha.
    """
    league_id = PP_LEAGUE_IDS.get(sport)
    if league_id is None:
        return 0, None
    last_status = 0
    for host in PP_PROJECTION_HOSTS:
        url = prizepicks_projections_url(host, league_id)
        status, payload = fetch(url)
        if status == 429 and retry_wait > 0:
            print(f"[board_poller] prizepicks {sport} rate limited; one retry in {retry_wait:.0f}s")
            sleep(retry_wait)
            status, payload = fetch(url)
        last_status = status
        if status == 200 and isinstance(payload, dict) and isinstance(payload.get("data"), list):
            return status, payload
        if status == 429:
            break
    return last_status, None


def fetch_underdog(fetch: GetJson = get_json) -> tuple[int, dict | None]:
    """The whole Underdog board (every sport in one payload)."""
    last_status = 0
    for url in UD_BOARD_URLS:
        status, payload = fetch(url)
        last_status = status
        if (
            status == 200
            and isinstance(payload, dict)
            and isinstance(payload.get("over_under_lines"), list)
        ):
            return status, payload
    return last_status, None


def build_relay_body(
    sport: str,
    *,
    prizepicks: dict | None,
    underdog: dict | None,
    source: str,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Cut both boards down to this sport and count what Railway will parse.

    The payloads keep each app's own shape, so the /api/hermes/boards parser
    reads them as it reads a raw board, at about a twentieth of the size.
    """
    slim_pp = slim_prizepicks_board(prizepicks) if prizepicks else None
    slim_ud = slim_underdog_board(underdog, sport) if underdog and sport in UD_SPORTS else None
    counts = {
        "prizepicks": len(parse_prizepicks_board(slim_pp, sport)) if slim_pp else 0,
        "underdog": len(parse_underdog_board(slim_ud, sport)) if slim_ud else 0,
    }
    body = {
        "sport": sport,
        "source": source,
        "prizepicks": slim_pp if counts["prizepicks"] else None,
        "underdog": slim_ud if counts["underdog"] else None,
    }
    return body, counts


def post_boards(backend: str, hermes_key: str, body: dict[str, Any]) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"{backend.rstrip('/')}/api/hermes/boards",
        data=json.dumps(body, separators=(",", ":")).encode(),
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
    except Exception as exc:  # noqa: BLE001
        return 0, {"detail": str(exc)[:400]}


def poll_once(
    *,
    backend: str,
    hermes_key: str | None,
    sports: list[str],
    dry_run: bool,
    source: str = "georgia-mac",
    fetch: GetJson = get_json,
    post: Callable[[str, str, dict[str, Any]], "tuple[int, dict]"] = post_boards,
    pause: float = PRIZEPICKS_PAUSE_SECONDS,
    retry_wait: float = PRIZEPICKS_RETRY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Read both boards once. Returns 0 when every board answered and every post landed."""
    ud_status, underdog = fetch_underdog(fetch)
    if ud_status != 200:
        print(f"[board_poller] underdog status={ud_status}: board not readable", file=sys.stderr)

    worst = 0 if ud_status == 200 else 1
    prizepicks_reads = 0
    for sport in sports:
        pp_supported = sport in PP_LEAGUE_IDS
        if pp_supported and prizepicks_reads and pause:
            sleep(pause)
        prizepicks_reads += int(pp_supported)
        pp_status, prizepicks = fetch_prizepicks(sport, fetch, retry_wait=retry_wait, sleep=sleep)
        if pp_supported and pp_status != 200:
            worst = 1
        body, counts = build_relay_body(
            sport,
            prizepicks=prizepicks,
            underdog=underdog,
            source=source,
        )
        size_kb = len(json.dumps(body, separators=(",", ":"))) / 1024
        print(
            f"[board_poller] {sport}: prizepicks={counts['prizepicks']} "
            f"(http {pp_status if pp_supported else 'n/a'}) "
            f"underdog={counts['underdog']} (http {ud_status}) "
            f"payload={size_kb:.0f}KB"
        )
        if dry_run:
            continue
        if not hermes_key:
            print("[board_poller] HERMES_API_KEY is missing", file=sys.stderr)
            return 2
        if not counts["prizepicks"] and not counts["underdog"]:
            # Posting nothing would replace a good snapshot with an empty one.
            print(f"[board_poller] {sport}: nothing to post")
            continue
        http, payload = post(backend, hermes_key, body)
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
    parser.add_argument("--dry-run", action="store_true", help="print counts, post nothing")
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
        try:
            code = poll_once(
                backend=backend,
                hermes_key=hermes_key,
                sports=sports,
                dry_run=arguments.dry_run,
                source=os.getenv("BOARD_RELAY_SOURCE", "georgia-mac"),
            )
        except Exception as exc:  # noqa: BLE001 - a bad cycle must not end the loop
            print(f"[board_poller] cycle failed: {exc}", file=sys.stderr)
            code = 1
        if not arguments.loop:
            return code
        time.sleep(max(30, arguments.interval))


if __name__ == "__main__":
    raise SystemExit(main())
