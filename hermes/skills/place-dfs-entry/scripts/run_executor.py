#!/usr/bin/env python3
"""Poll Railway for pending live entries and drive Playwright/Appium placement."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

LIVE_VALUES = {"false", "0", "no"}


def request_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    key: str | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if key:
        headers["X-Hermes-Key"] = key
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        method=method,
        headers=headers,
        data=data,
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        payload = json.loads(error.read() or b"{}")
        return error.code, payload


def placer_script(platform: str) -> str:
    """Return the placer filename. Dabble must never fall through to Underdog."""
    name = (platform or "prizepicks").lower()
    if name == "prizepicks":
        return "place_prizepicks.py"
    if name == "underdog":
        return "place_underdog.py"
    if name == "dabble":
        return "place_dabble.py"
    raise ValueError(f"unsupported_platform:{platform}")


def shadow_requested(
    pending_payload: dict,
    claim_payload: dict,
    entry: dict,
    env: dict | None = None,
) -> bool:
    """Real submits need Railway, this machine and the entry itself to all say live.

    Railway's flag used to be the only input: the Mini's own
    EXECUTION_SHADOW_MODE was ignored and a response missing ``shadow_mode``
    read as live. Anything unset or unexpected now counts as shadow, and an
    entry that was queued while shadow was on stays a shadow entry.
    """
    env = os.environ if env is None else env
    if pending_payload.get("shadow_mode", True) is not False:
        return True
    if claim_payload.get("shadow_mode", True) is not False:
        return True
    if str(env.get("EXECUTION_SHADOW_MODE", "true")).strip().lower() not in LIVE_VALUES:
        return True
    return entry.get("execution_shadow", True) is not False


def entry_age_minutes(entry: dict, now: datetime | None = None) -> float | None:
    raw = entry.get("created_at")
    if not raw:
        return None
    try:
        created = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (now - created).total_seconds() / 60


def stale_for_live(entry: dict, now: datetime | None = None, env: dict | None = None) -> bool:
    """True when the scan that priced this entry is too old to bet on.

    The queue has no expiry, so an entry can wait hours for the Mini. Its
    probabilities are from scan time. Unknown age counts as stale.
    """
    env = os.environ if env is None else env
    try:
        max_age = float(env.get("LIVE_MAX_ENTRY_AGE_MINUTES", "20"))
    except (TypeError, ValueError):
        max_age = 20.0
    age = entry_age_minutes(entry, now)
    return age is None or age > max_age


def heartbeat(base_url: str, key: str) -> None:
    request_json(base_url, "/api/hermes/execution/heartbeat", method="POST", key=key)


def main() -> int:
    base_url = os.getenv("EV_BACKEND_URL")
    key = os.getenv("HERMES_API_KEY")
    if not base_url or not key:
        print("Missing EV_BACKEND_URL or HERMES_API_KEY")
        return 2

    heartbeat(base_url, key)
    status, payload = request_json(base_url, "/api/hermes/execution/pending", key=key)
    if status != 200:
        print(f"Pending fetch failed: HTTP {status} {payload}")
        return 1
    if not payload.get("enabled"):
        print("Live execution disabled on backend.")
        return 0

    entries = payload.get("entries") or []
    if not entries:
        print("No pending live entries.")
        return 0

    scripts_dir = Path(__file__).resolve().parent
    errors = 0
    for entry in entries:
        entry_id = entry["id"]
        claim_status, claim_payload = request_json(
            base_url,
            f"/api/hermes/execution/{urllib.parse.quote(entry_id)}/claim",
            method="POST",
            key=key,
        )
        if claim_status != 200:
            print(f"Claim failed for {entry_id}: {claim_payload}")
            errors += 1
            continue

        claimed = claim_payload.get("entry") or entry
        shadow = shadow_requested(payload, claim_payload, claimed)
        if not shadow and stale_for_live(claimed):
            age = entry_age_minutes(claimed)
            result_body = {
                "status": "skipped",
                "error": f"stale_entry:age_minutes={'unknown' if age is None else round(age)}",
            }
            request_json(
                base_url,
                f"/api/hermes/execution/{urllib.parse.quote(entry_id)}/result",
                method="POST",
                body=result_body,
                key=key,
            )
            print(f"{entry_id}: skipped (stale)")
            continue
        platform = (claimed.get("platform") or "prizepicks").lower()
        try:
            script = placer_script(platform)
        except ValueError as exc:
            result_body = {"status": "failed", "error": str(exc)[:500]}
            request_json(
                base_url,
                f"/api/hermes/execution/{urllib.parse.quote(entry_id)}/result",
                method="POST",
                body=result_body,
                key=key,
            )
            print(f"{entry_id}: {result_body['status']}")
            errors += 1
            continue
        env = os.environ.copy()
        env["ENTRY_JSON"] = json.dumps(claimed)
        env["EXECUTION_SHADOW_MODE"] = "true" if shadow else "false"
        proc = subprocess.run(
            [sys.executable, str(scripts_dir / script)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            result_body = {
                "status": "failed",
                "error": (proc.stderr or proc.stdout or "playwright_failed")[:500],
            }
        else:
            try:
                result_body = json.loads(proc.stdout.strip() or "{}")
            except json.JSONDecodeError:
                result_body = {"status": "failed", "error": "invalid_playwright_output"}

        result_status, result_payload = request_json(
            base_url,
            f"/api/hermes/execution/{urllib.parse.quote(entry_id)}/result",
            method="POST",
            body=result_body,
            key=key,
        )
        if result_status != 200:
            print(f"Result post failed for {entry_id}: {result_payload}")
            errors += 1
            continue
        print(f"{entry_id}: {result_body.get('status')}")

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
