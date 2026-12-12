"""The slip check: right picks, right count, and a payout that is not below the priced one."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "hermes" / "skills" / "place-dfs-entry" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from slip_checks import (  # noqa: E402
    check_slip,
    describe,
    expected_multiplier,
    leg_on_slip,
    payout_tolerance,
    read_payout_multiplier,
    surname,
    visible_text_from_xml,
)

# Underdog's web slip as read on 2026-12-09, with the board text before it.
UNDERDOG_PAGE = """Home
Luka Doncic
LAL vs UTA - Thu 10:00PM EST
34.5
Points
Over
1.87x
Under
1.87x
Your picks
2
Utah Jazz @ Los Angeles Lakers · Thu, 10pm
Luka Doncic
Over 34.5 Points
San Antonio Spurs @ Boston Celtics · Fri, 8pm
Victor Wembanyama
Over 29.5 Points
Remove all
Entry amount
Rewards
20% Boost Builder
Enter amount
Max: $1,000
Max
3.5x
Flex
Play
"""

ENTRY = {
    "stake": 1,
    "payout_multiplier": 3.5,
    "legs": [
        {"player_name": "Luka Dončić", "side": "OVER", "line": 34.5},
        {"player_name": "Victor Wembanyama", "side": "over", "line": 29.5},
    ],
}


class UnderdogSlipTests(unittest.TestCase):
    def test_matching_slip_passes(self):
        check = check_slip(ENTRY, UNDERDOG_PAGE, "underdog")
        self.assertTrue(check["ok"])
        self.assertEqual(check["shown"], 3.5)
        self.assertEqual(check["picks"], 2)
        self.assertEqual(describe(check), "slip_ok payout_shown=3.5 expected=3.5 picks=2")

    def test_repriced_same_game_slip_is_blocked(self):
        # Two overs in one game showed 3.28x on 2026-12-09, not 3.5x.
        check = check_slip(ENTRY, UNDERDOG_PAGE.replace("3.5x", "3.28x"), "underdog")
        self.assertFalse(check["ok"])
        self.assertEqual(check["reason"], "payout_below_expected:shown=3.28:expected=3.5")

    def test_app_rounding_is_allowed(self):
        # A standard pick with a 0.91 pick is priced 3.185 and shows as 3.18x.
        entry = {**ENTRY, "payout_multiplier": 3.185}
        check = check_slip(entry, UNDERDOG_PAGE.replace("3.5x", "3.18x"), "underdog")
        self.assertTrue(check["ok"])

    def test_better_payout_than_expected_passes(self):
        check = check_slip({**ENTRY, "payout_multiplier": 3.0}, UNDERDOG_PAGE, "underdog")
        self.assertTrue(check["ok"])

    def test_extra_pick_on_the_slip_is_blocked(self):
        check = check_slip(ENTRY, UNDERDOG_PAGE.replace("Your picks\n2", "Your picks\n3"), "underdog")
        self.assertEqual(check["reason"], "slip_has_3_picks_expected_2")

    def test_wrong_side_is_blocked(self):
        page = UNDERDOG_PAGE.replace("Over 29.5 Points", "Under 29.5 Points")
        check = check_slip(ENTRY, page, "underdog")
        self.assertEqual(check["reason"], "legs_not_on_slip:Victor Wembanyama")

    def test_wrong_line_is_blocked(self):
        page = UNDERDOG_PAGE.replace("Over 29.5 Points", "Over 28.5 Points")
        check = check_slip(ENTRY, page, "underdog")
        self.assertEqual(check["reason"], "legs_not_on_slip:Victor Wembanyama")

    def test_board_text_does_not_count_as_the_slip(self):
        # Luka's card is on the board, but nothing is on a slip.
        check = check_slip(ENTRY, UNDERDOG_PAGE.split("Your picks")[0], "underdog")
        self.assertEqual(check["reason"], "slip_not_found")

    def test_unreadable_payout_is_blocked(self):
        check = check_slip(ENTRY, UNDERDOG_PAGE.replace("Max\n3.5x\n", ""), "underdog")
        self.assertEqual(check["reason"], "payout_unreadable")

    def test_entry_without_a_priced_payout_is_blocked(self):
        entry = {"legs": ENTRY["legs"]}
        check = check_slip(entry, UNDERDOG_PAGE, "underdog")
        self.assertEqual(check["reason"], "expected_payout_unknown")


class PayoutReadingTests(unittest.TestCase):
    def test_underdog_reads_max_and_ignores_flex_and_the_amount_cap(self):
        self.assertEqual(read_payout_multiplier("Max 10.92x Flex ~6.55x", "underdog"), 10.92)
        self.assertIsNone(read_payout_multiplier("Flex ~3.25x", "underdog"))
        self.assertIsNone(read_payout_multiplier("Enter amount Max: $1,000", "underdog"))
        self.assertEqual(read_payout_multiplier("2 picks at 3.5x", "underdog"), 3.5)

    def test_money_line_is_a_fallback_when_the_stake_is_known(self):
        self.assertEqual(read_payout_multiplier("To win $3.50", "dabble", stake=1), 3.5)
        self.assertIsNone(read_payout_multiplier("To win $3.50", "dabble"))

    def test_expected_multiplier_falls_back_to_payout_over_stake(self):
        self.assertEqual(expected_multiplier({"payout_multiplier": 3.5}), 3.5)
        self.assertEqual(expected_multiplier({"stake": 2, "potential_payout": 7}), 3.5)
        self.assertIsNone(expected_multiplier({"stake": 1}))

    def test_tolerance_default_and_cap(self):
        self.assertEqual(payout_tolerance({}), 0.02)
        self.assertEqual(payout_tolerance({"LIVE_PAYOUT_TOLERANCE": "0.05"}), 0.05)
        # A setting cannot open the gate wide enough to pass a repriced slip.
        self.assertEqual(payout_tolerance({"LIVE_PAYOUT_TOLERANCE": "0.9"}), 0.10)
        self.assertEqual(payout_tolerance({"LIVE_PAYOUT_TOLERANCE": "junk"}), 0.02)


class NameAndLegTests(unittest.TestCase):
    def test_surname_drops_suffixes_and_accents(self):
        self.assertEqual(surname("Michael Porter Jr."), "porter")
        self.assertEqual(surname("Luka Dončić"), "doncic")
        self.assertEqual(surname("Shai Gilgeous-Alexander"), "gilgeous-alexander")

    def test_leg_needs_player_side_and_line_together(self):
        slip = "Michael Porter Jr.\nUnder 22.5 Pts + Rebs + Asts\nLuka Doncic\nOver 34.5 Points"
        self.assertTrue(leg_on_slip(slip, {"player_name": "Michael Porter Jr.", "side": "UNDER", "line": 22.5}))
        self.assertTrue(leg_on_slip(slip, {"player_name": "Luka Doncic", "side": "higher", "line": 34.5}))
        self.assertFalse(leg_on_slip(slip, {"player_name": "Luka Doncic", "side": "under", "line": 34.5}))
        self.assertFalse(leg_on_slip(slip, {"player_name": "Jayson Tatum", "side": "over", "line": 34.5}))
        self.assertFalse(leg_on_slip(slip, {"player_name": "Luka Doncic", "side": "sideways", "line": 34.5}))

    def test_payout_number_is_not_mistaken_for_a_line(self):
        slip = "Luka Doncic\nOver 34.5 Points\nMax 3.5x"
        self.assertFalse(leg_on_slip(slip, {"player_name": "Luka Doncic", "side": "over", "line": 3.5}))


class PhoneTextTests(unittest.TestCase):
    def test_page_source_becomes_readable_text(self):
        source = (
            '<node text="Luka Doncic" class="android.widget.TextView" />'
            '<node text="" content-desc="More 34.5 Points" />'
            '<node text="Tom &amp; Jerry" />'
        )
        self.assertEqual(visible_text_from_xml(source), "Luka Doncic\nMore 34.5 Points\nTom & Jerry")

    def test_dabble_slip_with_unknown_wording_fails_closed(self):
        # Nobody has read Dabble's slip yet. Until its wording is known the
        # payout is unreadable, and that must block a live submit.
        entry = {"stake": 1, "payout_multiplier": 3.0, "legs": [
            {"player_name": "Luka Doncic", "side": "over", "line": 34.5},
            {"player_name": "Victor Wembanyama", "side": "over", "line": 29.5},
        ]}
        text = "Luka Doncic\nMore 34.5 Points\nVictor Wembanyama\nMore 29.5 Points\nAll-In\n$1"
        check = check_slip(entry, text, "dabble")
        self.assertFalse(check["ok"])
        self.assertEqual(check["reason"], "payout_unreadable")
        self.assertIn("slip_text=[", describe(check, with_sample=True))


if __name__ == "__main__":
    unittest.main()
