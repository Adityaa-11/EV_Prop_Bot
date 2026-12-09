"""PrizePicks and Underdog boards: parsing, direct fetch, feed health, and the relay poller.

The fixtures are a handful of rows cut from the real boards on 2026-12-02, so
the tests exercise the payload shape the apps serve now.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import api  # noqa: E402
import board_poller  # noqa: E402
from board_parsers import (  # noqa: E402
    PP_LEAGUE_IDS,
    PP_PROJECTION_HOSTS,
    UD_BOARD_URLS,
    parse_prizepicks_board,
    parse_underdog_board,
    prizepicks_projections_url,
    slim_prizepicks_board,
    slim_underdog_board,
)
from storage import PipelineStore  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PARTNER_NFL = prizepicks_projections_url(PP_PROJECTION_HOSTS[0], PP_LEAGUE_IDS["nfl"])
UNDERDOG_V1, UNDERDOG_BETA = UD_BOARD_URLS


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def by_player(rows: list[dict]) -> dict[str, dict]:
    return {row["player_name"]: row for row in rows}


class PrizePicksParserTests(unittest.TestCase):
    def setUp(self):
        self.board = load("prizepicks_nfl_board.json")
        self.rows = by_player(parse_prizepicks_board(self.board, "nfl"))

    def test_keeps_only_regular_single_player_lines(self):
        # The fixture also holds a goblin, a demon, a "taco" promo twin and a two-player combo.
        self.assertEqual(
            sorted(self.rows),
            ["Kenneth Walker III", "Stefon Diggs", "Tony Pollard", "Travis Kelce"],
        )
        self.assertEqual(self.rows["Travis Kelce"]["line"], 48.5)
        # The promo row advertises 61.5 discounted to 39.5; only the regular 61.5 is kept.
        self.assertEqual(self.rows["Kenneth Walker III"]["line"], 61.5)
        self.assertEqual(len(parse_prizepicks_board(self.board, "nfl")), 4)

    def test_row_carries_team_matchup_and_time(self):
        kelce = self.rows["Travis Kelce"]
        self.assertEqual(kelce["id"][:3], "pp_")
        self.assertEqual(kelce["team"], "KC")
        self.assertEqual(kelce["opponent"], "KC @ LA")
        self.assertEqual(kelce["stat_type"], "Receiving Yards")
        self.assertEqual(kelce["platform"], "prizepicks")
        self.assertEqual(kelce["sport"], "NFL")
        self.assertTrue(kelce["game_time"].startswith("2026-12-03T20:15"))

    def test_more_only_line_is_not_offered_as_less(self):
        diggs = self.rows["Stefon Diggs"]
        self.assertTrue(diggs["over_allowed"])
        self.assertFalse(diggs["under_allowed"])
        # Two-sided line, and a row where PrizePicks omits allowed_wager_types.
        for name in ("Travis Kelce", "Tony Pollard"):
            self.assertTrue(self.rows[name]["over_allowed"])
            self.assertTrue(self.rows[name]["under_allowed"])

    def test_included_records_are_matched_by_type_and_id(self):
        # A game that happens to share the player's id must not replace the player.
        board = {
            "data": [
                {
                    "id": "1",
                    "attributes": {"stat_type": "Receptions", "line_score": 4.5, "odds_type": "standard"},
                    "relationships": {
                        "new_player": {"data": {"type": "new_player", "id": "77"}},
                        "game": {"data": {"type": "game", "id": "77"}},
                    },
                }
            ],
            "included": [
                {"type": "new_player", "id": "77", "attributes": {"name": "Sample Receiver", "team": "ATL"}},
                {
                    "type": "game",
                    "id": "77",
                    "attributes": {
                        "metadata": {
                            "game_info": {
                                "teams": {"away": {"abbreviation": "ATL"}, "home": {"abbreviation": "CAR"}}
                            }
                        }
                    },
                },
            ],
        }
        rows = parse_prizepicks_board(board, "nfl")
        self.assertEqual(rows[0]["player_name"], "Sample Receiver")
        self.assertEqual(rows[0]["opponent"], "ATL @ CAR")

    def test_api_wrapper_returns_props_with_side_flags(self):
        props = {prop.player_name: prop for prop in api._parse_prizepicks_board(self.board, "nfl")}
        self.assertEqual(len(props), 4)
        self.assertFalse(props["Stefon Diggs"].under_allowed)
        self.assertTrue(props["Travis Kelce"].under_allowed)

    def test_tennis_league_id_matches_prizepicks(self):
        self.assertEqual(PP_LEAGUE_IDS["tennis"], 5)


class UnderdogParserTests(unittest.TestCase):
    def setUp(self):
        self.board = load("underdog_board.json")

    def test_keeps_two_sided_active_lines_for_the_sport(self):
        # The NFL part of the fixture also has a one-option alternate and a line
        # whose Under is suspended.
        rows = by_player(parse_underdog_board(self.board, "nfl"))
        self.assertEqual(sorted(rows), ["Kenneth Walker III", "Kyren Williams"])
        williams = rows["Kyren Williams"]
        self.assertEqual(williams["stat_type"], "Anytime TD")
        self.assertEqual(williams["line"], 0.5)
        self.assertEqual(williams["over_payout_multiplier"], 1.16)
        self.assertEqual(williams["under_payout_multiplier"], 0.8)
        self.assertEqual(williams["over_american_price"], 139)
        self.assertEqual(williams["under_american_price"], -170)
        self.assertEqual(williams["game_time"], "2026-12-04T01:15:00Z")

    def test_team_is_the_players_own_team(self):
        rows = by_player(parse_underdog_board(self.board, "nfl"))
        # "KC @ LAR": the old parser gave every player the away team.
        self.assertEqual(rows["Kyren Williams"]["team"], "LAR")
        self.assertEqual(rows["Kenneth Walker III"]["team"], "KC")
        self.assertEqual(rows["Kyren Williams"]["opponent"], "KC @ LAR")

    def test_tennis_is_read_from_solo_games(self):
        rows = parse_underdog_board(self.board, "tennis")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["player_name"], "Filip Misolic")
        self.assertEqual(rows[0]["sport"], "TENNIS")
        self.assertEqual(rows[0]["opponent"], "Naw vs Misolic")
        self.assertEqual(rows[0]["team"], "")

    def test_other_sports_are_filtered(self):
        self.assertEqual([row["player_name"] for row in parse_underdog_board(self.board, "nhl")], ["Connor McDavid"])
        self.assertEqual(parse_underdog_board(self.board, "mlb"), [])
        self.assertEqual(parse_underdog_board(self.board, "pga"), [])


class SlimPayloadTests(unittest.TestCase):
    def test_slim_prizepicks_parses_the_same_and_drops_the_rest(self):
        board = load("prizepicks_nfl_board.json")
        slim = slim_prizepicks_board(board)
        self.assertEqual(parse_prizepicks_board(slim, "nfl"), parse_prizepicks_board(board, "nfl"))
        self.assertEqual({row["attributes"]["odds_type"] for row in slim["data"]}, {"standard"})
        self.assertEqual(len(slim["data"]), 4)
        self.assertLess(len(json.dumps(slim)), len(json.dumps(board)) / 3)
        # Players come last so a parser that keys included by id alone still finds them.
        self.assertEqual(slim["included"][-1]["type"], "new_player")

    def test_slim_underdog_is_one_sport_and_parses_the_same(self):
        board = load("underdog_board.json")
        for sport in ("nfl", "nhl", "tennis", "mlb"):
            slim = slim_underdog_board(board, sport)
            self.assertEqual(parse_underdog_board(slim, sport), parse_underdog_board(board, sport))
        nfl = slim_underdog_board(board, "nfl")
        self.assertEqual({game["sport_id"] for game in nfl["games"]}, {"NFL"})
        self.assertEqual(nfl["solo_games"], [])
        self.assertTrue(all(len(line["options"]) == 2 for line in nfl["over_under_lines"]))
        self.assertLess(len(json.dumps(nfl)), len(json.dumps(board)) / 4)


class FakeResponse:
    def __init__(self, status: int, payload=None):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        return self._payload


class FakeBoardSession:
    """Answers by URL substring and remembers every URL asked for."""

    def __init__(self, routes: dict[str, tuple[int, object]]):
        self.routes = routes
        self.urls: list[str] = []

    def get(self, url, headers=None, timeout=None, params=None):
        self.urls.append(url)
        for fragment, (status, payload) in self.routes.items():
            if fragment in url:
                return FakeResponse(status, payload)
        return FakeResponse(404, None)


class SequenceSession(FakeBoardSession):
    """Each route answers from a list, one entry per call. The last entry repeats."""

    def get(self, url, headers=None, timeout=None, params=None):
        self.urls.append(url)
        for fragment, answers in self.routes.items():
            if fragment in url:
                status, payload = answers.pop(0) if len(answers) > 1 else answers[0]
                return FakeResponse(status, payload)
        return FakeResponse(404, None)


class StoreIsolatedCase(unittest.IsolatedAsyncioTestCase):
    """Feed health goes to a throwaway database, not the developer's."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.store = PipelineStore(str(Path(self._directory.name) / "feeds.db"))
        self._patches = [
            patch.object(api, "store", self.store),
            patch.object(api, "PAPER_SPORTS", ["nfl", "ncaaf"]),
        ]
        for item in self._patches:
            item.start()
        env = dict(os.environ)
        env.pop("PRIZEPICKS_ODDS_API_FALLBACK", None)
        env.pop("UNDERDOG_ODDS_API_FALLBACK", None)
        self._env = patch.dict(os.environ, env, clear=True)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        for item in self._patches:
            item.stop()
        self._directory.cleanup()

    def health(self, platform: str, sport: str) -> dict:
        return self.store.get_state(f"feed_health:{platform}:{sport}") or {}


class DirectFetchTests(StoreIsolatedCase):
    async def test_prizepicks_reads_partner_api_and_records_it(self):
        session = FakeBoardSession({"partner-api.prizepicks.com": (200, load("prizepicks_nfl_board.json"))})
        paid = AsyncMock(return_value=[])
        with patch("api.fetch_dfs_props_from_odds_api", new=paid):
            props = await api.fetch_prizepicks(session, "nfl")
        self.assertEqual(len(props), 4)
        self.assertEqual(session.urls, [PARTNER_NFL])
        paid.assert_not_called()
        record = self.health("prizepicks", "NFL")
        self.assertEqual((record["status"], record["source"], record["count"]), ("ok", "partner_api", 4))

    async def test_empty_league_is_not_an_outage(self):
        # What the tennis lane hit every five minutes: a board with nothing for the
        # league, then a 403 from the captcha host that was reported as "blocked".
        session = FakeBoardSession(
            {
                "partner-api.prizepicks.com": (200, {"data": [], "included": []}),
                "api.prizepicks.com": (403, {"url": "https://geo.captcha-delivery.com/x"}),
            }
        )
        paid = AsyncMock(return_value=[])
        with (
            patch.dict(os.environ, {"PRIZEPICKS_ODDS_API_FALLBACK": "true"}),
            patch("api.fetch_dfs_props_from_odds_api", new=paid),
        ):
            props = await api.fetch_prizepicks(session, "tennis")
        self.assertEqual(props, [])
        self.assertEqual(len(session.urls), 1)
        self.assertIn("partner-api.prizepicks.com", session.urls[0])
        self.assertIn("league_id=5", session.urls[0])
        paid.assert_not_called()
        record = self.health("prizepicks", "TENNIS")
        self.assertEqual((record["status"], record["source"]), ("empty", "partner_api"))

    async def test_blocked_board_returns_nothing_and_spends_nothing(self):
        session = FakeBoardSession({"prizepicks.com": (403, {"url": "https://geo.captcha-delivery.com/x"})})
        paid = AsyncMock(return_value=[])
        with patch("api.fetch_dfs_props_from_odds_api", new=paid):
            props = await api.fetch_prizepicks(session, "nfl")
        self.assertEqual(props, [])
        self.assertEqual(len(session.urls), 2)  # partner-api, then the second try
        paid.assert_not_called()
        record = self.health("prizepicks", "NFL")
        self.assertEqual((record["status"], record["source"]), ("blocked", "partner_api"))
        self.assertIn("partner_api: status 403", record["detail"])
        self.assertIn("api_prizepicks: status 403", record["detail"])

    async def test_paid_board_only_when_switched_on_and_unreachable(self):
        session = FakeBoardSession({"prizepicks.com": (403, None)})
        bought = api.Prop(
            id="odds-1",
            player_name="Bought Player",
            team="",
            sport="NFL",
            stat_type="Receptions",
            platform="prizepicks",
            line=4.5,
        )
        paid = AsyncMock(return_value=[bought])
        with (
            patch.dict(os.environ, {"PRIZEPICKS_ODDS_API_FALLBACK": "true"}),
            patch("api.fetch_dfs_props_from_odds_api", new=paid),
        ):
            props = await api.fetch_prizepicks(session, "nfl")
        self.assertEqual([prop.player_name for prop in props], ["Bought Player"])
        paid.assert_awaited_once()
        record = self.health("prizepicks", "NFL")
        self.assertEqual((record["status"], record["source"]), ("fallback", "odds_api_dfs"))

    async def test_underdog_reads_v1_and_records_it(self):
        session = FakeBoardSession({"/v1/over_under_lines": (200, load("underdog_board.json"))})
        props = await api.fetch_underdog(session, "nfl")
        self.assertEqual(sorted(prop.player_name for prop in props), ["Kenneth Walker III", "Kyren Williams"])
        self.assertEqual(session.urls, [UNDERDOG_V1])
        record = self.health("underdog", "NFL")
        self.assertEqual((record["status"], record["source"], record["count"]), ("ok", "direct_v1", 2))

    async def test_underdog_sport_missing_from_board_skips_the_retired_url(self):
        session = FakeBoardSession(
            {
                "/v1/over_under_lines": (200, load("underdog_board.json")),
                "/beta/v6/over_under_lines": (426, None),
            }
        )
        paid = AsyncMock(return_value=[])
        with (
            patch.dict(os.environ, {"UNDERDOG_ODDS_API_FALLBACK": "true"}),
            patch("api.fetch_dfs_props_from_odds_api", new=paid),
        ):
            props = await api.fetch_underdog(session, "mlb")
        self.assertEqual(props, [])
        self.assertEqual(session.urls, [UNDERDOG_V1])
        paid.assert_not_called()
        record = self.health("underdog", "MLB")
        self.assertEqual((record["status"], record["source"]), ("empty", "direct_v1"))

    async def test_underdog_second_url_is_only_a_second_try(self):
        session = FakeBoardSession(
            {"/v1/over_under_lines": (403, None), "/beta/v6/over_under_lines": (426, None)}
        )
        paid = AsyncMock(return_value=[])
        with patch("api.fetch_dfs_props_from_odds_api", new=paid):
            props = await api.fetch_underdog(session, "nfl")
        self.assertEqual(props, [])
        self.assertEqual(session.urls, [UNDERDOG_V1, UNDERDOG_BETA])
        paid.assert_not_called()
        record = self.health("underdog", "NFL")
        self.assertEqual((record["status"], record["source"]), ("blocked", "direct_v1"))
        self.assertIn("direct_beta_v6: status 426", record["detail"])


class RateLimitTests(StoreIsolatedCase):
    async def test_prizepicks_rate_limit_waits_and_retries_once(self):
        session = SequenceSession(
            {"partner-api.prizepicks.com": [(429, None), (200, load("prizepicks_nfl_board.json"))]}
        )
        waited = AsyncMock()
        with patch("api.asyncio.sleep", new=waited):
            props = await api.fetch_prizepicks(session, "nfl")
        self.assertEqual(len(props), 4)
        waited.assert_awaited_once_with(api.PRIZEPICKS_RATE_LIMIT_WAIT_SECONDS)
        self.assertEqual(session.urls, [PARTNER_NFL, PARTNER_NFL])
        self.assertEqual(self.health("prizepicks", "NFL")["status"], "ok")

    async def test_lasting_rate_limit_spends_nothing_and_skips_the_captcha_host(self):
        session = SequenceSession(
            {"partner-api.prizepicks.com": [(429, None)], "//api.prizepicks.com": [(403, None)]}
        )
        paid = AsyncMock(return_value=[])
        with (
            patch.dict(os.environ, {"PRIZEPICKS_ODDS_API_FALLBACK": "true"}),
            patch("api.fetch_dfs_props_from_odds_api", new=paid),
            patch("api.asyncio.sleep", new=AsyncMock()),
        ):
            props = await api.fetch_prizepicks(session, "nfl")
        self.assertEqual(props, [])
        self.assertEqual(session.urls, [PARTNER_NFL, PARTNER_NFL])
        paid.assert_not_called()
        record = self.health("prizepicks", "NFL")
        self.assertEqual((record["status"], record["source"]), ("rate_limited", "partner_api"))

    async def test_underdog_rate_limit_is_not_a_block(self):
        session = FakeBoardSession(
            {"/v1/over_under_lines": (429, None), "/beta/v6/over_under_lines": (426, None)}
        )
        paid = AsyncMock(return_value=[])
        with (
            patch.dict(os.environ, {"UNDERDOG_ODDS_API_FALLBACK": "true"}),
            patch("api.fetch_dfs_props_from_odds_api", new=paid),
        ):
            props = await api.fetch_underdog(session, "nfl")
        self.assertEqual(props, [])
        self.assertEqual(session.urls, [UNDERDOG_V1])
        paid.assert_not_called()
        self.assertEqual(self.health("underdog", "NFL")["status"], "rate_limited")


class FeedHealthTests(StoreIsolatedCase):
    async def test_tennis_lane_cannot_overwrite_a_scheduled_sport(self):
        api._record_feed_health("prizepicks", status="ok", source="partner_api", count=916, sport="NFL")
        api._record_feed_health("prizepicks", status="empty", source="partner_api", count=0, sport="TENNIS")
        headline = api._feed_health_snapshot()["prizepicks"]
        self.assertEqual((headline["sport"], headline["status"], headline["count"]), ("NFL", "ok", 916))
        by_sport = api._feed_health_by_sport()["prizepicks"]
        self.assertEqual(by_sport["NFL"]["status"], "ok")
        self.assertEqual(by_sport["TENNIS"]["status"], "empty")

    async def test_headline_is_the_newest_scheduled_sport(self):
        api._record_feed_health("underdog", status="ok", source="direct_v1", count=1930, sport="NFL")
        api._record_feed_health("underdog", status="blocked", source="direct_v1", count=0, sport="NCAAF")
        self.assertEqual(api._feed_health_snapshot()["underdog"]["sport"], "NCAAF")

    async def test_old_tennis_record_reads_as_unknown_not_down(self):
        # State left by the version that kept one record per platform.
        self.store.set_state(
            "feed_health:underdog",
            {
                "platform": "underdog",
                "status": "error",
                "source": "odds_api_dfs",
                "detail": "status 426 on https://api.underdogfantasy.com/beta/v6/over_under_lines",
                "sport": "TENNIS",
            },
        )
        snapshot = api._feed_health_snapshot()
        self.assertEqual(snapshot["underdog"]["status"], "unknown")
        self.assertEqual(snapshot["prizepicks"]["status"], "unknown")
        self.assertNotIn("426", json.dumps(snapshot))


class RelayTests(StoreIsolatedCase):
    async def test_relay_accepts_the_pollers_slim_payload(self):
        body, counts = board_poller.build_relay_body(
            "nfl",
            prizepicks=load("prizepicks_nfl_board.json"),
            underdog=load("underdog_board.json"),
            source="unit-test",
        )
        self.assertEqual(counts, {"prizepicks": 4, "underdog": 2})
        result = api.ingest_board_relay(api.BoardRelayIngest(**body))
        self.assertEqual((result["prizepicks"], result["underdog"], result["count"]), (4, 2, 6))
        props, captured_at = api._relay_props_for_sport("nfl")
        self.assertTrue(captured_at)
        relayed = {prop.player_name: prop for prop in props if prop.platform == "prizepicks"}
        self.assertFalse(relayed["Stefon Diggs"].under_allowed)
        self.assertEqual(self.health("underdog", "NFL")["source"], "georgia_relay")


class RelayGapTests(StoreIsolatedCase):
    async def test_relay_missing_one_app_reads_that_app_directly(self):
        body, counts = board_poller.build_relay_body(
            "nfl",
            prizepicks=None,
            underdog=load("underdog_board.json"),
            source="unit-test",
        )
        self.assertEqual(counts, {"prizepicks": 0, "underdog": 2})
        self.assertIsNone(body["prizepicks"])
        api.ingest_board_relay(api.BoardRelayIngest(**body))

        session = FakeBoardSession(
            {
                "partner-api.prizepicks.com": (200, load("prizepicks_nfl_board.json")),
                "/v1/over_under_lines": (500, None),
            }
        )
        props = await api._fetch_pp_ud_with_relay(session, "nfl")
        self.assertEqual(Counter(prop.platform for prop in props), {"underdog": 2, "prizepicks": 4})
        # Underdog came from the relay, so only PrizePicks was asked.
        self.assertEqual(session.urls, [PARTNER_NFL])
        self.assertEqual(self.health("underdog", "NFL")["source"], "georgia_relay")
        self.assertEqual(self.health("prizepicks", "NFL")["source"], "partner_api")


class OfferedSideTests(StoreIsolatedCase):
    async def _plays(self, under_allowed: bool) -> list[dict]:
        prop = api.Prop(
            id="pp_side",
            player_name="Stefon Diggs",
            team="WAS",
            sport="NFL",
            stat_type="Receiving Yards",
            platform="prizepicks",
            line=51.5,
            game_time="2026-12-06T18:00:00Z",
            market_key="player_reception_yds",
            under_allowed=under_allowed,
        )
        # Every book makes the Under a clear favourite.
        odds = [
            {
                "player": "Stefon Diggs",
                "line": 51.5,
                "over_odds": 135,
                "under_odds": -165,
                "bookmaker": book,
                "market": "player_reception_yds",
                "is_sharp": True,
                "event_id": "e1",
            }
            for book in ("draftkings", "fanduel", "betmgm")
        ]
        with (
            patch("api.require_refresh_authorization"),
            patch("api.collect_props", new=AsyncMock(return_value=([prop], True))),
            patch("api.fetch_sharp_odds", new=AsyncMock(return_value=odds)),
        ):
            response = await api.get_ev_plays(
                sport="nfl",
                platform=None,
                min_ev=0,
                min_win=50,
                min_books=1,
                refresh=True,
                x_admin_key=None,
                x_hermes_key=None,
            )
        return response["plays"]

    async def test_less_is_recommended_when_the_app_offers_it(self):
        plays = await self._plays(under_allowed=True)
        self.assertEqual([play["recommended_play"] for play in plays], ["UNDER"])

    async def test_more_only_line_is_skipped_when_books_favour_less(self):
        self.assertEqual(await self._plays(under_allowed=False), [])


class PollerTests(unittest.TestCase):
    def setUp(self):
        self.boards = {
            PARTNER_NFL: (200, load("prizepicks_nfl_board.json")),
            UNDERDOG_V1: (200, load("underdog_board.json")),
        }
        self.urls: list[str] = []
        self.posts: list[dict] = []

    def fetch(self, url: str):
        self.urls.append(url)
        return self.boards.get(url, (404, None))

    def post(self, backend: str, key: str, body: dict):
        self.posts.append(body)
        return 200, {"prizepicks": 4, "underdog": 2, "count": 6}

    def run_poller(self, sports, *, dry_run):
        return board_poller.poll_once(
            backend="https://backend.invalid",
            hermes_key="test-key",
            sports=sports,
            dry_run=dry_run,
            fetch=self.fetch,
            post=self.post,
            pause=0,
        )

    def test_dry_run_counts_both_boards_and_posts_nothing(self):
        with patch("builtins.print") as printed:
            code = self.run_poller(["nfl"], dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.posts, [])
        line = " ".join(str(arg) for arg in printed.call_args_list[-1].args)
        self.assertIn("prizepicks=4", line)
        self.assertIn("underdog=2", line)

    def test_only_the_two_apps_are_contacted(self):
        self.run_poller(["nfl", "ncaaf"], dry_run=True)
        self.assertTrue(self.urls)
        for url in self.urls:
            self.assertTrue("prizepicks.com" in url or "underdogfantasy.com" in url, url)
            self.assertNotIn("the-odds-api", url)
        # The Underdog board is every sport at once: one read covers all of them.
        self.assertEqual(sum("underdogfantasy.com" in url for url in self.urls), 1)

    def test_posts_one_small_snapshot_per_sport(self):
        code = self.run_poller(["nfl"], dry_run=False)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.posts), 1)
        body = self.posts[0]
        self.assertEqual((body["sport"], body["source"]), ("nfl", "georgia-mac"))
        self.assertEqual({row["attributes"]["odds_type"] for row in body["prizepicks"]["data"]}, {"standard"})
        self.assertEqual({game["sport_id"] for game in body["underdog"]["games"]}, {"NFL"})
        raw = len(json.dumps(self.boards[PARTNER_NFL][1])) + len(json.dumps(self.boards[UNDERDOG_V1][1]))
        self.assertLess(len(json.dumps(body)), raw / 3)

    def test_empty_sport_does_not_replace_a_good_snapshot(self):
        self.boards[prizepicks_projections_url(PP_PROJECTION_HOSTS[0], PP_LEAGUE_IDS["mlb"])] = (
            200,
            {"data": [], "included": []},
        )
        code = self.run_poller(["mlb"], dry_run=False)
        self.assertEqual(code, 0)
        self.assertEqual(self.posts, [])

    def test_prizepicks_reads_are_spaced_and_a_rate_limit_is_retried_once(self):
        ncaaf = prizepicks_projections_url(PP_PROJECTION_HOSTS[0], PP_LEAGUE_IDS["ncaaf"])
        answers = [(429, None), (200, {"data": [], "included": []})]

        def fetch(url: str):
            self.urls.append(url)
            if url == ncaaf:
                return answers.pop(0)
            return self.boards.get(url, (404, None))

        sleeps: list[float] = []
        code = board_poller.poll_once(
            backend="https://backend.invalid",
            hermes_key="test-key",
            sports=["nfl", "ncaaf"],
            dry_run=True,
            fetch=fetch,
            post=self.post,
            pause=31,
            retry_wait=60,
            sleep=sleeps.append,
        )
        self.assertEqual(code, 0)
        # 31s between the two league reads, then 60s before the one retry.
        self.assertEqual(sleeps, [31, 60])
        self.assertEqual(self.urls.count(ncaaf), 2)
        self.assertFalse(any("//api.prizepicks.com" in url for url in self.urls))

    def test_unreadable_board_is_reported(self):
        self.boards[PARTNER_NFL] = (403, None)
        self.boards[prizepicks_projections_url(PP_PROJECTION_HOSTS[1], PP_LEAGUE_IDS["nfl"])] = (403, None)
        self.assertEqual(self.run_poller(["nfl"], dry_run=True), 1)


if __name__ == "__main__":
    unittest.main()
