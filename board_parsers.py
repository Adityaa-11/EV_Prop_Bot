"""PrizePicks and Underdog board parsing, shared by the API and the board poller.

Standard library only. ``scripts/board_poller.py`` imports this on the Georgia
machine, which does not have the backend's dependencies installed.

The parsers return plain dicts whose keys are ``api.Prop`` field names. The
``slim_*`` helpers cut a raw board down to the fields the parsers read while
keeping the provider's own shape, so a relayed payload is small and any
deployed version of the parser can still read it.
"""

from __future__ import annotations

from typing import Any

# League ids from partner-api.prizepicks.com/leagues (checked 2026-12-02).
# Older docs had NFL=2 / MLB=3; those swapped (2=MLB, 3=WNBA, 9=NFL).
# First-half and first-quarter props live in their own leagues (NFL1H=35,
# NFL1Q=245, NBA1Q=192), so these boards are full-game lines.
PP_LEAGUE_IDS: dict[str, int] = {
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
    "tennis": 5,
}

# partner-api serves the board without a captcha. api.prizepicks.com sits behind
# PerimeterX and is only a second try when partner-api itself fails.
PP_PROJECTION_HOSTS: tuple[str, ...] = (
    "https://partner-api.prizepicks.com",
    "https://api.prizepicks.com",
)

# /v1 is the live board. /beta/v6 was retired with HTTP 426 and is only a second try.
UD_BOARD_URLS: tuple[str, ...] = (
    "https://api.underdogfantasy.com/v1/over_under_lines",
    "https://api.underdogfantasy.com/beta/v6/over_under_lines",
)

# Our sport key -> Underdog ``sport_id`` on games and solo_games.
UD_SPORTS: dict[str, str] = {
    "nba": "NBA",
    "nfl": "NFL",
    "mlb": "MLB",
    "nhl": "NHL",
    "wnba": "WNBA",
    "cfl": "CFL",
    "ncaab": "CBB",
    "ncaaf": "CFB",
    # Underdog buckets all soccer under FIFA
    "soccer": "FIFA",
    "mls": "FIFA",
    "epl": "FIFA",
    # Summer / misc basketball board
    "summer": "BASKETBALL",
    "nba_summer": "BASKETBALL",
    # Tennis matches are solo_games, not games
    "tennis": "TENNIS",
}


def prizepicks_projections_url(host: str, league_id: int) -> str:
    return f"{host}/projections?league_id={league_id}&per_page=250&single_stat=true"


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _by_id(items: Any) -> dict[Any, dict[str, Any]]:
    return {
        item["id"]: item
        for item in (items or [])
        if isinstance(item, dict) and "id" in item
    }


# ---------------------------------------------------------------------------
# PrizePicks
# ---------------------------------------------------------------------------

def _index_included(data: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """Index JSON:API ``included`` by (type, id). Ids repeat across types."""
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for item in data.get("included") or []:
        if isinstance(item, dict) and "id" in item:
            index[(str(item.get("type") or ""), str(item["id"]))] = item
    return index


def _related(
    included: dict[tuple[str, str], dict[str, Any]],
    relationships: dict[str, Any],
    name: str,
) -> dict[str, Any]:
    """Attributes of the record a projection points at, or {} when absent."""
    ref = (relationships.get(name) or {}).get("data") or {}
    if not isinstance(ref, dict) or ref.get("id") is None:
        return {}
    ref_id = str(ref["id"])
    item = included.get((str(ref.get("type") or name), ref_id)) or included.get(("", ref_id))
    return (item or {}).get("attributes") or {}


def _prizepicks_matchup(game: dict[str, Any]) -> str | None:
    teams = ((game.get("metadata") or {}).get("game_info") or {}).get("teams") or {}
    away = str((teams.get("away") or {}).get("abbreviation") or "").strip()
    home = str((teams.get("home") or {}).get("abbreviation") or "").strip()
    return f"{away} @ {home}" if away and home else None


def _prizepicks_row_kept(attrs: dict[str, Any]) -> bool:
    """True for a regular pre-game line. Shared by the parser and the slimmer."""
    # Goblin and demon lines pay differently and are mostly More-only.
    if str(attrs.get("odds_type") or "standard").lower() != "standard":
        return False
    if attrs.get("is_live"):
        return False
    # A promo row repeats a regular line next to a discounted flash_sale_line_score.
    if attrs.get("is_promo") or attrs.get("flash_sale_line_score") is not None:
        return False
    # Two players added together ("Pass Yards (Combo)") have no sportsbook market.
    return str(attrs.get("event_type") or "").lower() != "combo"


def parse_prizepicks_board(data: Any, sport: str) -> list[dict[str, Any]]:
    """Regular single-player PrizePicks lines from one league's projections payload."""
    if not isinstance(data, dict):
        return []
    included = _index_included(data)
    sport_u = sport.upper()
    rows: list[dict[str, Any]] = []
    for projection in data.get("data") or []:
        if not isinstance(projection, dict):
            continue
        attrs = projection.get("attributes") or {}
        if not _prizepicks_row_kept(attrs):
            continue
        relationships = projection.get("relationships") or {}
        player = _related(included, relationships, "new_player")
        if player.get("combo"):
            continue
        duration = str(_related(included, relationships, "duration").get("name") or "")
        if duration.strip() and duration.strip().lower() != "full":
            continue
        name = str(player.get("display_name") or player.get("name") or "").strip()
        line = _to_float(attrs.get("line_score"))
        if not name or line is None:
            continue
        # PrizePicks offers some regular lines as More only.
        allowed = str(attrs.get("allowed_wager_types") or "").lower()
        rows.append(
            {
                "id": f"pp_{projection.get('id', '')}",
                "player_name": name,
                "team": str(player.get("team") or ""),
                "opponent": _prizepicks_matchup(_related(included, relationships, "game")),
                "sport": sport_u,
                "stat_type": str(attrs.get("stat_type") or attrs.get("stat_display_name") or ""),
                "platform": "prizepicks",
                "line": line,
                "game_time": attrs.get("start_time") or "",
                "over_allowed": allowed != "under",
                "under_allowed": allowed != "over",
            }
        )
    return rows


_PP_ATTRIBUTES = (
    "odds_type",
    "is_live",
    "is_promo",
    "flash_sale_line_score",
    "event_type",
    "line_score",
    "stat_type",
    "stat_display_name",
    "start_time",
    "allowed_wager_types",
)
_PP_RELATIONSHIPS = ("new_player", "game", "duration")


def _slim_included_attributes(item_type: str, attrs: dict[str, Any]) -> dict[str, Any]:
    if item_type == "game":
        teams = ((attrs.get("metadata") or {}).get("game_info") or {}).get("teams") or {}
        return {"metadata": {"game_info": {"teams": teams}}}
    if item_type == "duration":
        return {"name": attrs.get("name")}
    return {
        key: attrs[key]
        for key in ("display_name", "name", "team", "combo")
        if key in attrs
    }


def slim_prizepicks_board(data: Any) -> dict[str, Any]:
    """Drop goblins, demons, promos and unused fields. Keeps PrizePicks' shape."""
    if not isinstance(data, dict):
        return {"data": [], "included": []}
    kept: list[dict[str, Any]] = []
    wanted: set[tuple[str, str]] = set()
    for projection in data.get("data") or []:
        if not isinstance(projection, dict):
            continue
        attrs = projection.get("attributes") or {}
        if not _prizepicks_row_kept(attrs):
            continue
        relationships: dict[str, Any] = {}
        for name in _PP_RELATIONSHIPS:
            ref = ((projection.get("relationships") or {}).get(name) or {}).get("data") or {}
            if not isinstance(ref, dict) or ref.get("id") is None:
                continue
            ref_type, ref_id = str(ref.get("type") or name), str(ref["id"])
            relationships[name] = {"data": {"type": ref_type, "id": ref_id}}
            wanted.add((ref_type, ref_id))
        kept.append(
            {
                "type": "projection",
                "id": projection.get("id"),
                "attributes": {key: attrs[key] for key in _PP_ATTRIBUTES if key in attrs},
                "relationships": relationships,
            }
        )
    wanted_ids = {ref_id for _type, ref_id in wanted}
    included: list[dict[str, Any]] = []
    for item in data.get("included") or []:
        if not isinstance(item, dict) or "id" not in item:
            continue
        item_type, item_id = str(item.get("type") or ""), str(item["id"])
        if (item_type, item_id) not in wanted and not (not item_type and item_id in wanted_ids):
            continue
        included.append(
            {
                "type": item_type,
                "id": item_id,
                "attributes": _slim_included_attributes(item_type, item.get("attributes") or {}),
            }
        )
    # Players last: parsers deployed before this module keyed ``included`` by id
    # alone, so on a cross-type id clash the last record wins.
    included.sort(key=lambda item: item["type"] in {"new_player", ""})
    return {"data": kept, "included": included}


# ---------------------------------------------------------------------------
# Underdog
# ---------------------------------------------------------------------------

def _underdog_match(
    appearance: dict[str, Any],
    app_stat: dict[str, Any],
    games: dict[Any, dict[str, Any]],
    solo_games: dict[Any, dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Return (table name, record). Team sports are ``games``; tennis, golf and MMA are ``solo_games``."""
    match_id = appearance.get("match_id", app_stat.get("match_id"))
    match_type = str(appearance.get("match_type") or app_stat.get("match_type") or "Game")
    if match_type == "SoloGame":
        return "solo_games", solo_games.get(match_id) or {}
    return "games", games.get(match_id) or {}


def _underdog_options(line: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    by_choice = {
        str(option.get("choice") or "").lower(): option
        for option in (line.get("options") or [])
        if isinstance(option, dict)
    }
    higher = by_choice.get("higher") or by_choice.get("over")
    lower = by_choice.get("lower") or by_choice.get("under")
    return higher, lower


def _active(record: dict[str, Any]) -> bool:
    return str(record.get("status") or "active").lower() == "active"


def _multiplier(option: dict[str, Any]) -> float:
    value = _to_float(option.get("payout_multiplier"))
    return value if value is not None and value > 0 else 1.0


def _american(option: dict[str, Any]) -> int | None:
    raw = option.get("american_price")
    if raw is None:
        return None
    value = _to_float(str(raw).replace("+", ""))
    return int(value) if value is not None else None


def _split_title(title: str) -> tuple[str, str]:
    """'KC @ LAR' -> ('KC', 'LAR'). Anything else -> ('', '')."""
    if " @ " not in title:
        return "", ""
    away, home = title.split(" @ ", 1)
    return away.strip(), home.strip()


def parse_underdog_board(data: Any, sport: str) -> list[dict[str, Any]]:
    """Two-sided Underdog lines for one sport from the full over_under_lines payload."""
    target = UD_SPORTS.get(sport.lower())
    if not target or not isinstance(data, dict):
        return []
    games = _by_id(data.get("games"))
    solo_games = _by_id(data.get("solo_games"))
    appearances = _by_id(data.get("appearances"))
    players = _by_id(data.get("players"))
    sport_u = sport.upper()
    rows: list[dict[str, Any]] = []
    for line in data.get("over_under_lines") or []:
        if not isinstance(line, dict) or not _active(line):
            continue
        app_stat = (line.get("over_under") or {}).get("appearance_stat") or {}
        appearance = appearances.get(app_stat.get("appearance_id")) or {}
        _table, game = _underdog_match(appearance, app_stat, games, solo_games)
        if game.get("sport_id") != target:
            continue
        player = players.get(appearance.get("player_id")) or {}
        name = f"{player.get('first_name') or ''} {player.get('last_name') or ''}".strip()
        stat_value = _to_float(line.get("stat_value"))
        if not name or stat_value is None:
            continue
        # One-sided alternates and lines with a suspended side cannot be priced both ways.
        higher, lower = _underdog_options(line)
        if not higher or not lower or not _active(higher) or not _active(lower):
            continue
        title = str(game.get("title") or game.get("abbreviated_title") or "")
        away, home = _split_title(title)
        team_id = appearance.get("team_id")
        team = ""
        if team_id and team_id == game.get("home_team_id"):
            team = home
        elif team_id and team_id == game.get("away_team_id"):
            team = away
        rows.append(
            {
                "id": f"ud_{line.get('id', '')}",
                "player_name": name,
                "team": team,
                "opponent": title or None,
                "sport": sport_u,
                "stat_type": str(app_stat.get("display_stat") or app_stat.get("stat") or "").strip(),
                "platform": "underdog",
                "line": stat_value,
                "game_time": game.get("scheduled_at") or "",
                "over_payout_multiplier": _multiplier(higher),
                "under_payout_multiplier": _multiplier(lower),
                "over_american_price": _american(higher),
                "under_american_price": _american(lower),
            }
        )
    return rows


_UD_GAME_FIELDS = (
    "id",
    "sport_id",
    "title",
    "abbreviated_title",
    "scheduled_at",
    "home_team_id",
    "away_team_id",
)
_UD_OPTION_FIELDS = ("choice", "payout_multiplier", "american_price", "status")


def slim_underdog_board(data: Any, sport: str) -> dict[str, Any]:
    """One sport's two-sided lines and only the records they point at.

    The full board is every sport at once (about 24 MB in December 2026).
    """
    slim: dict[str, Any] = {
        "games": [],
        "solo_games": [],
        "appearances": [],
        "players": [],
        "over_under_lines": [],
    }
    target = UD_SPORTS.get(sport.lower())
    if not target or not isinstance(data, dict):
        return slim
    games = _by_id(data.get("games"))
    solo_games = _by_id(data.get("solo_games"))
    appearances = _by_id(data.get("appearances"))
    players = _by_id(data.get("players"))
    seen: dict[str, set[Any]] = {"games": set(), "solo_games": set(), "appearances": set(), "players": set()}
    for line in data.get("over_under_lines") or []:
        if not isinstance(line, dict):
            continue
        app_stat = (line.get("over_under") or {}).get("appearance_stat") or {}
        appearance = appearances.get(app_stat.get("appearance_id")) or {}
        table, game = _underdog_match(appearance, app_stat, games, solo_games)
        if game.get("sport_id") != target:
            continue
        higher, lower = _underdog_options(line)
        if not higher or not lower:
            continue
        slim["over_under_lines"].append(
            {
                "id": line.get("id"),
                "stat_value": line.get("stat_value"),
                "status": line.get("status"),
                "options": [
                    {key: option[key] for key in _UD_OPTION_FIELDS if key in option}
                    for option in (higher, lower)
                ],
                "over_under": {
                    "appearance_stat": {
                        key: app_stat[key]
                        for key in ("appearance_id", "display_stat", "stat", "match_id", "match_type")
                        if key in app_stat
                    }
                },
            }
        )
        if game["id"] not in seen[table]:
            seen[table].add(game["id"])
            slim[table].append({key: game[key] for key in _UD_GAME_FIELDS if key in game})
        if appearance["id"] not in seen["appearances"]:
            seen["appearances"].add(appearance["id"])
            slim["appearances"].append(
                {
                    key: appearance[key]
                    for key in ("id", "match_id", "match_type", "player_id", "team_id")
                    if key in appearance
                }
            )
        player = players.get(appearance.get("player_id"))
        if player and player["id"] not in seen["players"]:
            seen["players"].add(player["id"])
            slim["players"].append(
                {key: player[key] for key in ("id", "first_name", "last_name") if key in player}
            )
    return slim
