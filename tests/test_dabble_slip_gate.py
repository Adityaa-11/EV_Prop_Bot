"""The Dabble phone placer: no Submit unless the screen shows the right picks and payout.

The phone is faked. These tests cover the order of the steps, not Dabble's
real screen, which nobody has read yet.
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

try:
    import place_dabble  # noqa: E402
except Exception:  # noqa: BLE001  (Playwright missing: dfs_common cannot import)
    place_dabble = None

ENTRY = {
    "id": "dabble-entry",
    "platform": "dabble",
    "stake": 1,
    "payout_multiplier": 3.0,
    "legs": [
        {"player_name": "Luka Doncic", "stat_type": "Points", "side": "OVER", "line": 34.5},
        {"player_name": "Victor Wembanyama", "stat_type": "Points", "side": "OVER", "line": 29.5},
    ],
}


def screen(*lines: str) -> str:
    return "".join(f'<node text="{line}" class="android.widget.TextView" />' for line in lines)


GOOD_SLIP = screen(
    "Luka Doncic", "More 34.5 Points", "Victor Wembanyama", "More 29.5 Points", "All-In 3x", "$1"
)


class FakeDriver:
    def __init__(self, source: str):
        self.page_source = source

    def activate_app(self, package):
        return None

    def get_screenshot_as_file(self, path):
        Path(path).write_bytes(b"")
        return True

    def quit(self):
        return None


@unittest.skipUnless(place_dabble is not None, "Playwright is not installed")
class DabbleSlipGateTests(unittest.TestCase):
    def run_placer(self, source, *, shadow, extra_env=None):
        calls = {"select": [], "stake": 0, "submit": 0, "clear": 0, "open": 0}

        def fake_select(driver, legs, *, verify_only):
            calls["select"].append(verify_only)
            return []

        def count(name):
            def record(*args, **kwargs):
                calls[name] += 1
                return True

            return record

        with tempfile.TemporaryDirectory() as folder:
            env = {
                "ENTRY_JSON": json.dumps(ENTRY),
                "EXECUTION_SHADOW_MODE": "true" if shadow else "false",
                "EV_BOT_ARTIFACTS": folder,
                "DABBLE_SHADOW_BUILD_SLIP": "false",
                **(extra_env or {}),
            }
            output = io.StringIO()
            with patch.dict(os.environ, env), patch.object(
                place_dabble, "hardware_report", return_value={"ok": True}
            ), patch.object(place_dabble, "connect_driver", return_value=FakeDriver(source)), patch.object(
                place_dabble, "dismiss_noise"
            ), patch.object(place_dabble, "ensure_logged_in", return_value=None), patch.object(
                place_dabble, "select_legs", fake_select
            ), patch.object(place_dabble, "set_stake", count("stake")), patch.object(
                place_dabble, "click_submit", count("submit")
            ), patch.object(place_dabble, "clear_slip", count("clear")), patch.object(
                place_dabble, "open_slip", count("open")
            ), patch.object(
                place_dabble.time, "sleep"
            ), contextlib.redirect_stdout(output):
                place_dabble.main()
        return json.loads(output.getvalue().strip().splitlines()[-1]), calls

    def test_live_submits_when_picks_and_payout_match(self):
        result, calls = self.run_placer(GOOD_SLIP, shadow=False)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(calls["submit"], 1)
        self.assertEqual(calls["stake"], 1)

    def test_live_never_submits_when_the_payout_cannot_be_read(self):
        source = screen("Luka Doncic", "More 34.5 Points", "Victor Wembanyama", "More 29.5 Points", "$1")
        result, calls = self.run_placer(source, shadow=False)
        self.assertEqual(result["status"], "failed")
        self.assertIn("payout_unreadable", result["error"])
        self.assertIn("slip_text=[", result["error"])
        self.assertEqual(calls["submit"], 0)

    def test_live_never_submits_when_the_slip_pays_less_than_priced(self):
        result, calls = self.run_placer(GOOD_SLIP.replace("All-In 3x", "All-In 2.4x"), shadow=False)
        self.assertEqual(result["status"], "failed")
        self.assertIn("payout_below_expected:shown=2.4:expected=3", result["error"])
        self.assertEqual(calls["submit"], 0)

    def test_live_stops_before_the_stake_when_a_pick_is_wrong(self):
        source = GOOD_SLIP.replace("More 29.5 Points", "Less 29.5 Points")
        result, calls = self.run_placer(source, shadow=False)
        self.assertEqual(result["status"], "failed")
        self.assertIn("legs_not_on_slip:Victor Wembanyama", result["error"])
        self.assertEqual(calls["stake"], 0)
        self.assertEqual(calls["submit"], 0)

    def test_plain_shadow_only_looks_for_the_players(self):
        result, calls = self.run_placer(GOOD_SLIP, shadow=True)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(calls["select"], [True])
        self.assertEqual((calls["stake"], calls["submit"]), (0, 0))

    def test_shadow_can_build_the_slip_to_read_it_and_still_never_submits(self):
        result, calls = self.run_placer(
            GOOD_SLIP, shadow=True, extra_env={"DABBLE_SHADOW_BUILD_SLIP": "true"}
        )
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(calls["select"], [True, False])
        self.assertIn("slip_ok payout_shown=3 expected=3", result["error"])
        self.assertIn("slip_text=[", result["error"])
        self.assertEqual((calls["stake"], calls["submit"]), (0, 0))
        self.assertEqual(calls["clear"], 1)


if __name__ == "__main__":
    unittest.main()
