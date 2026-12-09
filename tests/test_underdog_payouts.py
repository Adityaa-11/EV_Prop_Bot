"""Underdog pays 3.5x on two standard picks, so it needs its own maths."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import api
from automation.paper import PAYOUTS, PaperPolicy, build_paper_entries

NOW = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
TIP_ONE = (NOW + timedelta(hours=3)).isoformat()
TIP_TWO = (NOW + timedelta(hours=4)).isoformat()
UNDERDOG_FLOOR = PaperPolicy(platform_min_leg_win={"underdog": 54.0})


def play(
    candidate_id,
    player,
    probability,
    *,
    platform="underdog",
    game_time=TIP_ONE,
    team="",
    opponent=None,
    event_id=None,
    side="OVER",
    over_multiplier=1.0,
    under_multiplier=1.0,
    over_price=None,
    under_price=None,
):
    return {
        "candidate_id": candidate_id,
        "prop": {
            "platform": platform,
            "sport": "NBA",
            "player_name": player,
            "stat_type": "Points",
            "market_key": "player_points",
            "event_id": event_id,
            "team": team,
            "opponent": opponent,
            "line": 20.5,
            "game_time": game_time,
            "over_payout_multiplier": over_multiplier,
            "under_payout_multiplier": under_multiplier,
            "over_american_price": over_price,
            "under_american_price": under_price,
        },
        "recommended_play": side,
        "win_probability": probability,
        "consensus": {"book_count": 4, "dispersion": 1.0},
    }


def build(plays, policy=UNDERDOG_FLOOR):
    return build_paper_entries(
        plays,
        stability_for=lambda _: {"stable": True},
        policy=policy,
        daily_staked=0,
        now=NOW,
    )


class UnderdogPayoutTests(unittest.TestCase):
    def test_two_standard_picks_pay_three_and_a_half(self):
        self.assertEqual(PAYOUTS["underdog"][2], 3.5)
        result = build(
            [
                play("a", "Player A", 55, team="LAL"),
                play("b", "Player B", 55, team="BOS", game_time=TIP_TWO),
            ]
        )
        self.assertEqual(len(result["entries"]), 1)
        entry = result["entries"][0]
        self.assertEqual(entry["platform"], "underdog")
        self.assertEqual(entry["payout_multiplier"], 3.5)
        # 0.55 * 0.55 * 3.5 - 1 = +5.875%. At 3x the same pair loses 9.25%.
        self.assertAlmostEqual(entry["expected_roi"], 5.875, delta=0.01)
        self.assertEqual(entry["potential_payout"], 35.0)

    def test_shaded_pick_scales_the_payout(self):
        result = build(
            [
                play("a", "Player A", 55, team="LAL"),
                play(
                    "b",
                    "Player B",
                    60,
                    team="BOS",
                    game_time=TIP_TWO,
                    side="UNDER",
                    under_multiplier=0.91,
                ),
            ]
        )
        self.assertEqual(len(result["entries"]), 1)
        # The app showed 3.18x for a standard pick with a 0.91 pick.
        self.assertAlmostEqual(result["entries"][0]["payout_multiplier"], 3.185, places=4)

    def test_pair_at_break_even_is_not_played(self):
        # 53.45% is break-even at 3.5x. A floor of 54 keeps a margin above it.
        result = build(
            [
                play("a", "Player A", 53.5, team="LAL"),
                play("b", "Player B", 53.5, team="BOS", game_time=TIP_TWO),
            ]
        )
        self.assertEqual(result["entries"], [])


class PlatformFloorTests(unittest.TestCase):
    def test_underdog_floor_does_not_lower_other_apps(self):
        result = build(
            [
                play("a", "Player A", 55, platform="prizepicks", team="LAL"),
                play("b", "Player B", 55, platform="prizepicks", team="BOS", game_time=TIP_TWO),
            ]
        )
        self.assertEqual(result["entries"], [])
        self.assertEqual(result["reason"], "no_qualifying_entry")

    def test_default_policy_keeps_one_floor_for_every_app(self):
        policy = PaperPolicy()
        self.assertEqual(policy.leg_floor("underdog"), 57.7)
        self.assertEqual(policy.lowest_leg_floor(), 57.7)
        result = build(
            [
                play("a", "Player A", 55, team="LAL"),
                play("b", "Player B", 55, team="BOS", game_time=TIP_TWO),
            ],
            policy=policy,
        )
        self.assertEqual(result["entries"], [])

    def test_scan_floor_is_the_lowest_platform_floor(self):
        self.assertEqual(UNDERDOG_FLOOR.leg_floor("Underdog"), 54.0)
        self.assertEqual(UNDERDOG_FLOOR.leg_floor("prizepicks"), 57.7)
        self.assertEqual(UNDERDOG_FLOOR.leg_floor(None), 57.7)
        self.assertEqual(UNDERDOG_FLOOR.lowest_leg_floor(), 54.0)

    def test_api_policies(self):
        self.assertEqual(api.PAPER_POLICY.leg_floor("underdog"), 54.0)
        self.assertEqual(api.PAPER_POLICY.leg_floor("prizepicks"), api.PAPER_POLICY.min_leg_win)
        # Live does not get easier on Underdog unless the override is set.
        self.assertEqual(
            api.LIVE_ENTRY_POLICY.leg_floor("underdog"), api.LIVE_ENTRY_POLICY.min_leg_win
        )
        self.assertEqual(api.BREAKEVEN["underdog"]["2_leg"], 53.45)
        self.assertEqual(api.BREAKEVEN["underdog"]["default"], 53.45)
        self.assertEqual(api.BREAKEVEN["prizepicks"]["3_power"], 55.03)


class SameGameTests(unittest.TestCase):
    def test_same_team_and_start_time_is_the_same_game(self):
        # Main's Underdog parser gives every player in a game the same team.
        result = build(
            [
                play("a", "Player A", 56, team="SA"),
                play("b", "Player B", 56, team="SA"),
            ]
        )
        self.assertEqual(result["entries"], [])

    def test_same_matchup_and_start_time_is_the_same_game(self):
        # The new board parser sets opponent to the matchup title.
        result = build(
            [
                play("a", "Player A", 56, team="SA", opponent="SA @ BOS"),
                play("b", "Player B", 56, team="BOS", opponent="SA @ BOS"),
            ]
        )
        self.assertEqual(result["entries"], [])

    def test_different_games_at_the_same_time_can_pair(self):
        result = build(
            [
                play("a", "Player A", 56, team="SA", opponent="SA @ BOS"),
                play("b", "Player B", 56, team="LAL", opponent="UTA @ LAL"),
            ]
        )
        self.assertEqual(len(result["entries"]), 1)

    def test_event_ids_still_decide_when_both_are_known(self):
        result = build(
            [
                play("a", "Player A", 56, team="SA", event_id="event-1"),
                play("b", "Player B", 56, team="SA", event_id="event-2"),
            ]
        )
        self.assertEqual(len(result["entries"]), 1)


class OwnPriceSignalTests(unittest.TestCase):
    def test_own_price_is_recorded_beside_the_pick(self):
        result = build(
            [
                play("a", "Player A", 55, team="LAL", over_price=-117, under_price=-106),
                play("b", "Player B", 55, team="BOS", game_time=TIP_TWO),
            ]
        )
        legs = {leg["candidate_id"]: leg for leg in result["entries"][0]["legs"]}
        # -117 / -106 is 53.92% and 51.46% with the margin, 51.17% without it.
        self.assertEqual(legs["a"]["platform_own_probability"], 51.17)
        self.assertEqual(legs["a"]["platform_own_gap"], 3.83)
        self.assertIsNone(legs["b"]["platform_own_probability"])
        self.assertIsNone(legs["b"]["platform_own_gap"])

    def test_own_price_never_blocks_a_pick(self):
        # Underdog's own number leans the other way. The pick is still built.
        result = build(
            [
                play("a", "Player A", 55, team="LAL", over_price=110, under_price=-140),
                play("b", "Player B", 55, team="BOS", game_time=TIP_TWO),
            ]
        )
        self.assertEqual(len(result["entries"]), 1)
        leg = next(leg for leg in result["entries"][0]["legs"] if leg["candidate_id"] == "a")
        self.assertLess(leg["platform_own_probability"], 50)
        self.assertGreater(leg["platform_own_gap"], 5)


class LivePayoutRecordTests(unittest.TestCase):
    def test_live_entry_records_the_real_payout(self):
        entry = {
            "id": "paper-1",
            "tier": "excellent",
            "payout_multiplier": 3.5,
            "created_at": NOW.isoformat(),
        }
        with patch.object(api, "EXECUTION_MODE", "live"), patch.object(
            api, "LIVE_EXECUTION_ENABLED", True
        ), patch.object(api, "LIVE_STAKE", 1.0), patch.object(api, "EXECUTION_SHADOW_MODE", True):
            prepared = api._prepare_created_entry(entry)
        self.assertEqual(prepared["execution_mode"], "live")
        self.assertTrue(prepared["execution_shadow"])
        self.assertEqual(prepared["potential_payout"], 3.5)

    def test_live_entry_without_a_multiplier_assumes_three(self):
        entry = {"id": "paper-2", "tier": "excellent", "created_at": NOW.isoformat()}
        with patch.object(api, "EXECUTION_MODE", "live"), patch.object(
            api, "LIVE_EXECUTION_ENABLED", True
        ), patch.object(api, "LIVE_STAKE", 1.0), patch.object(api, "EXECUTION_SHADOW_MODE", True):
            prepared = api._prepare_created_entry(entry)
        self.assertEqual(prepared["potential_payout"], 3.0)


if __name__ == "__main__":
    unittest.main()
