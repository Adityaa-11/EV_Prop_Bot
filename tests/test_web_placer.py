"""The browser placer end to end, against a stand-in pick'em page.

No real app is touched. The page in tests/fixtures/pickem_slip.html is shaped
like the Underdog web board read on 2026-12-09. Skipped when Playwright or its
Chromium is not installed.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "hermes" / "skills" / "place-dfs-entry" / "scripts"
sys.path.insert(0, str(SCRIPTS))
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pickem_slip.html"

try:
    import dfs_common  # noqa: E402
    from playwright.sync_api import sync_playwright  # noqa: E402

    with sync_playwright() as _playwright:
        BROWSER_READY = Path(_playwright.chromium.executable_path).exists()
except Exception:  # noqa: BLE001
    dfs_common = None
    BROWSER_READY = False


def launch_kwargs(profile: Path) -> dict:
    # Full Chromium in its own headless mode: no window, no extra download.
    return {
        "user_data_dir": str(profile),
        "headless": False,
        "args": ["--headless=new"],
        "viewport": {"width": 1440, "height": 960},
    }


def entry(payout=3.5, legs=None):
    return {
        "id": "fixture-entry",
        "platform": "underdog",
        "stake": 1,
        "payout_multiplier": payout,
        "legs": legs
        or [
            {"player_name": "Luka Doncic", "stat_type": "Points", "side": "OVER", "line": 34.5},
            {"player_name": "Victor Wembanyama", "stat_type": "Points", "side": "OVER", "line": 29.5},
        ],
    }


@unittest.skipUnless(BROWSER_READY, "Playwright Chromium is not installed")
class WebPlacerTests(unittest.TestCase):
    def run_placer(self, entry_payload, *, shadow, query=""):
        with tempfile.TemporaryDirectory() as folder:
            env = {
                "ENTRY_JSON": json.dumps(entry_payload),
                "EXECUTION_SHADOW_MODE": "true" if shadow else "false",
                "EV_BOT_ARTIFACTS": folder,
            }
            output = io.StringIO()
            with patch.dict(os.environ, env), patch.object(
                dfs_common, "browser_launch_kwargs", launch_kwargs
            ), patch.object(dfs_common, "WAIT_SCALE", 0.05), contextlib.redirect_stdout(output):
                dfs_common.place_web_entry(
                    platform="underdog",
                    tag="ud",
                    board_url=FIXTURE.as_uri() + query,
                    profile=Path(folder) / "profile",
                )
        return json.loads(output.getvalue().strip().splitlines()[-1])

    def test_shadow_builds_the_slip_reads_it_and_never_submits(self):
        result = self.run_placer(entry(), shadow=True)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("shadow_mode slip_ok payout_shown=3.5 expected=3.5 picks=2", result["error"])

    def test_live_submits_when_picks_stake_and_payout_all_match(self):
        result = self.run_placer(entry(), shadow=False)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["external_ticket_id"], "FIXTURE12345")

    def test_live_stops_when_the_slip_pays_less_than_priced(self):
        result = self.run_placer(entry(), shadow=False, query="?payout=3.28")
        self.assertEqual(result["status"], "failed")
        self.assertIn("payout_below_expected:shown=3.28:expected=3.5", result["error"])

    def test_live_stops_when_the_amount_field_shows_another_stake(self):
        result = self.run_placer(entry(), shadow=False, query="?stakebug=1")
        self.assertEqual(result["status"], "failed")
        self.assertIn("stake_not_confirmed:shown=1000.0:expected=1", result["error"])

    def test_an_old_pick_is_cleared_before_building(self):
        result = self.run_placer(entry(), shadow=True, query="?leftover=1")
        self.assertEqual(result["status"], "skipped")
        self.assertIn("slip_ok", result["error"])
        self.assertIn("picks=2", result["error"])

    def test_live_stops_when_an_old_pick_cannot_be_cleared(self):
        result = self.run_placer(entry(), shadow=False, query="?leftover=1&noclear=1")
        self.assertEqual(result["status"], "failed")
        self.assertIn("slip_has_3_picks_expected_2", result["error"])

    def test_a_different_market_on_the_same_player_is_not_picked(self):
        # Only "Points + Rebounds" has a 42.5 line. A Points 42.5 leg must not take it.
        legs = [
            {"player_name": "Luka Doncic", "stat_type": "Points", "side": "OVER", "line": 42.5},
            {"player_name": "Victor Wembanyama", "stat_type": "Points", "side": "OVER", "line": 29.5},
        ]
        result = self.run_placer(entry(legs=legs), shadow=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("players_not_found:Luka Doncic", result["error"])

    def test_shaded_pick_and_stat_abbreviations(self):
        # The feed says "Pts + Rebs + Asts", the page says "Pts + Rbs + Asts".
        legs = [
            {"player_name": "Michael Porter Jr.", "stat_type": "Pts + Rebs + Asts", "side": "UNDER", "line": 22.5},
            {"player_name": "Victor Wembanyama", "stat_type": "Points", "side": "OVER", "line": 29.5},
        ]
        result = self.run_placer(entry(payout=3.185, legs=legs), shadow=True, query="?payout=3.18")
        self.assertEqual(result["status"], "skipped")
        self.assertIn("slip_ok payout_shown=3.18 expected=3.185", result["error"])


if __name__ == "__main__":
    unittest.main()
