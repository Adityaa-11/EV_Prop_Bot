"""Dabble Android placer routing and hardware helpers."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "hermes" / "skills" / "place-dfs-entry" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from dabble_android import (  # noqa: E402
    DISMISS_LABELS,
    OVERLAY_ONLY_DISMISS_LABELS,
    appium_options,
    build_shadow_entry,
    dabble_side_label,
    overlay_detected,
    parse_android_release,
)
from run_executor import placer_script  # noqa: E402


class AppiumOptionsTests(unittest.TestCase):
    def test_session_starts_when_the_phone_blocks_hidden_api_policy(self):
        # OPPO ColorOS refuses the hidden API policy write that UiAutomator2
        # does at startup. Without this flag the Appium session never opens.
        options = appium_options()
        self.assertIs(options["ignoreHiddenApiPolicyError"], True)
        self.assertEqual(options["automationName"], "UiAutomator2")
        self.assertIs(options["noReset"], True)


class PlacerRoutingTests(unittest.TestCase):
    def test_dabble_does_not_fall_through_to_underdog(self):
        self.assertEqual(placer_script("dabble"), "place_dabble.py")
        self.assertEqual(placer_script("prizepicks"), "place_prizepicks.py")
        self.assertEqual(placer_script("underdog"), "place_underdog.py")
        with self.assertRaises(ValueError):
            placer_script("chalkboard")


class DabbleAndroidHelperTests(unittest.TestCase):
    def test_side_labels_match_the_app(self):
        self.assertEqual(dabble_side_label("OVER"), "More")
        self.assertEqual(dabble_side_label("UNDER"), "Less")

    def test_android_version_floor(self):
        self.assertEqual(parse_android_release("9"), 9.0)
        self.assertEqual(parse_android_release("14"), 14.0)
        self.assertIsNone(parse_android_release(""))
        self.assertLess(parse_android_release("6.0.1") or 0, 7.0)

    def test_referral_overlay_is_detected(self):
        self.assertTrue(
            overlay_detected("Invite friends Give $10 Get $10 Refer a friend Share invite")
        )
        self.assertTrue(overlay_detected("Turn on notifications to get pick reminders"))
        self.assertFalse(overlay_detected("LeBron James More 24.5 All-In $35.00 Feed"))

    def test_dismiss_labels_never_submit_or_share(self):
        labels = {item.lower() for item in DISMISS_LABELS + OVERLAY_ONLY_DISMISS_LABELS}
        for forbidden in (
            "submit",
            "place entry",
            "invite friends",
            "share",
            "share invite",
            "deposit",
            "claim",
        ):
            self.assertNotIn(forbidden, labels)
        for required in ("maybe later", "not now", "no thanks", "skip", "close"):
            self.assertIn(required, labels)

    def test_shadow_entry_picks_two_different_players(self):
        entry = build_shadow_entry(
            [
                {"platform": "dabble", "player_name": "Jordan Love", "line": 270.5, "stat_type": "Passing Yards", "sport": "NFL"},
                {"platform": "dabble", "player_name": "Jordan Love", "line": 1.5, "stat_type": "Passing TDs", "sport": "NFL"},
                {"platform": "prizepicks", "player_name": "Skip Me", "line": 10.5, "sport": "NFL"},
                {"platform": "dabble", "player_name": "Patrick Mahomes", "line": 250.5, "stat_type": "Passing Yards", "sport": "NFL"},
            ]
        )
        self.assertEqual(entry["platform"], "dabble")
        names = [leg["player_name"] for leg in entry["legs"]]
        self.assertEqual(names, ["Jordan Love", "Patrick Mahomes"])
        self.assertEqual(entry["legs"][0]["side"], "over")
        with self.assertRaises(ValueError):
            build_shadow_entry([{"platform": "dabble", "player_name": "Only One", "line": 1.5}])
