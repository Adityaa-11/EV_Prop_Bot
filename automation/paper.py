"""Deterministic entry construction for paper trading."""

from __future__ import annotations

import hashlib
import itertools
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class PaperPolicy:
    starting_bankroll: float = 1000.0
    stake: float = 10.0
    daily_stake_cap: float = 1000.0
    daily_loss_stop: float = 200.0
    max_open_entries: int = 50
    max_far_open_entries: int = 50
    near_lock_hours: float = 48.0
    # 2-leg 3x break-even is ~57.735% independent. Require true +EV pairs.
    min_leg_win: float = 57.7
    # Floors for apps that do not pay 3x on two picks. Underdog pays 3.5x, so its
    # break-even is 53.45% per pick. Platforms not listed use min_leg_win.
    platform_min_leg_win: Mapping[str, float] = field(default_factory=dict, hash=False)
    min_leg_books: int = 3
    max_leg_dispersion: float = 4.0
    require_line_stability: bool = False
    # 57.7/57.7 @ 3x is slightly negative; ROI >= 0 keeps only +EV tickets.
    excellent_roi: float = 0.0
    strong_roi: float = 0.0
    strong_lock_minutes: int = 30
    # Same lock window = shared game environment; avoid spraying correlated slips.
    max_entries_per_lock_time: int = 2
    # One player on at most one open/new slip per slate (stops Geno x5).
    max_entries_per_player: int = 1

    def leg_floor(self, platform: str | None) -> float:
        """Minimum leg win probability for one platform."""
        key = str(platform or "").lower()
        return float(self.platform_min_leg_win.get(key, self.min_leg_win))

    def lowest_leg_floor(self) -> float:
        """Lowest floor of any platform, for a scan that feeds all of them."""
        floors = [float(value) for value in self.platform_min_leg_win.values()]
        return min([float(self.min_leg_win), *floors])


PAYOUTS = {
    "prizepicks": {2: 3.0},
    # Underdog pays 3.5x on two standard picks (each shows as 1.87x in the app).
    # Read in the app on 2026-12-09: 2 picks 3.5x, 3 picks 6.5x, 4 picks 12x,
    # 5 picks 20x. A shaded pick scales it by its payout_multiplier (3.5 x 0.91 = 3.18x).
    "underdog": {2: float(os.getenv("PAPER_UNDERDOG_2LEG_PAYOUT", "3.5"))},
    # Dabble GA All-In 2-pick live baseMultiplier is 3.0 (api.dabble.com/dfs-dividends/multipliers).
    "dabble": {2: float(os.getenv("PAPER_DABBLE_2LEG_PAYOUT", "3.0"))},
}


def _utc_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _entry_roi(probabilities: list[float], payout_multiplier: float) -> float:
    win_probability = 1.0
    for probability in probabilities:
        win_probability *= probability / 100
    return (win_probability * payout_multiplier - 1) * 100


def _side_payout_multiplier(play: dict[str, Any]) -> float:
    """Return Underdog-style per-side payout scale for the recommended leg."""
    prop = play.get("prop") or {}
    side = str(play.get("recommended_play") or "").upper()
    raw = (
        prop.get("over_payout_multiplier")
        if side == "OVER"
        else prop.get("under_payout_multiplier")
        if side == "UNDER"
        else 1.0
    )
    try:
        value = float(raw if raw is not None else 1.0)
    except (TypeError, ValueError):
        return 1.0
    return value if value > 0 else 1.0


def _entry_payout_multiplier(base_multiplier: float, legs: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> float:
    """Scale the platform base payout by each selected side's payout_multiplier.

    Standard sides use 1.0, so the entry pays the platform base (3x, or 3.5x on
    Underdog). Juiced chalk (<1) and plus-money sides (>1) adjust ROI honestly.
    """
    scaled = float(base_multiplier)
    for leg in legs:
        scaled *= _side_payout_multiplier(leg)
    return scaled


def _american_implied(odds: Any) -> float | None:
    try:
        value = float(odds)
    except (TypeError, ValueError):
        return None
    if value == 0:
        return None
    return 100 / (value + 100) if value > 0 else -value / (-value + 100)


def _platform_own_probability(play: dict[str, Any]) -> float | None:
    """The app's own no-vig chance for the chosen side, from its two-sided price.

    Underdog publishes a price for both sides of every line. This is recorded
    beside the pick as a second opinion. It never prices or gates a pick.
    """
    prop = play.get("prop") or {}
    over = _american_implied(prop.get("over_american_price"))
    under = _american_implied(prop.get("under_american_price"))
    side = str(play.get("recommended_play") or "").upper()
    if over is None or under is None or side not in {"OVER", "UNDER"}:
        return None
    chosen = over if side == "OVER" else under
    return round(chosen / (over + under) * 100, 2)


def _platform_own_gap(play: dict[str, Any]) -> float | None:
    """Sportsbook consensus minus the app's own number, in points."""
    own = _platform_own_probability(play)
    if own is None:
        return None
    return round(float(play.get("win_probability", 0)) - own, 2)


def _leg_tier(play: dict[str, Any], policy: PaperPolicy) -> str | None:
    consensus = play.get("consensus", {})
    probability = float(play.get("win_probability", 0))
    books = int(consensus.get("book_count", 0))
    dispersion = float(consensus.get("dispersion", 100))
    platform = (play.get("prop") or {}).get("platform")
    if (
        probability >= policy.leg_floor(platform)
        and books >= policy.min_leg_books
        and dispersion <= policy.max_leg_dispersion
    ):
        return "playable"
    return None


def _player_key(name: str | None) -> str:
    return " ".join((name or "").split()).lower()


def player_names_from_entries(entries: list[dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    for entry in entries:
        for leg in entry.get("legs") or []:
            key = _player_key(leg.get("player_name"))
            if key:
                names.add(key)
    return names


def _same_game_without_event_id(first_prop: dict[str, Any], second_prop: dict[str, Any]) -> bool:
    """Same start time plus the same matchup or team means the same game.

    Board props carry no event_id until they match a sportsbook event. Underdog
    reprices same-game pairs (3.28x instead of 3.5x on 2026-12-09), so the base
    payout only holds across different games.
    """
    first_time = first_prop.get("game_time")
    if not first_time or first_time != second_prop.get("game_time"):
        return False
    for key in ("opponent", "team"):
        first_value = str(first_prop.get(key) or "").strip().lower()
        second_value = str(second_prop.get(key) or "").strip().lower()
        if first_value and first_value == second_value:
            return True
    return False


def _compatible(first: dict[str, Any], second: dict[str, Any]) -> bool:
    first_prop = first.get("prop", {})
    second_prop = second.get("prop", {})
    if first.get("candidate_id") == second.get("candidate_id"):
        return False
    if first_prop.get("player_name") == second_prop.get("player_name"):
        return False
    first_event = first_prop.get("event_id")
    second_event = second_prop.get("event_id")
    if first_event and second_event and first_event == second_event:
        return False
    if not (first_event and second_event) and _same_game_without_event_id(first_prop, second_prop):
        return False
    return True


def _lock_minutes(entry: dict[str, Any], now: datetime) -> float:
    lock_time = _utc_datetime(entry.get("lock_time"))
    if lock_time is None:
        return 0.0
    return (lock_time - now).total_seconds() / 60


def _is_far_entry(entry: dict[str, Any], policy: PaperPolicy, now: datetime) -> bool:
    return _lock_minutes(entry, now) > policy.near_lock_hours * 60


def compute_paper_capacity(
    policy: PaperPolicy,
    *,
    daily_staked: float,
    daily_profit: float,
    open_near: int,
    open_far: int,
) -> dict[str, Any]:
    """Return stake and open-slot headroom for entry creation and scan gating."""
    if daily_profit <= -policy.daily_loss_stop:
        return {
            "can_create": False,
            "can_scan": False,
            "reason": "daily_loss_stop_reached",
            "stake_slots": 0,
            "near_slots": 0,
            "far_slots": 0,
            "open_near": open_near,
            "open_far": open_far,
        }

    stake_slots = max(0, int((policy.daily_stake_cap - daily_staked) // policy.stake))
    near_slots = max(0, policy.max_open_entries - open_near)
    far_slots = max(0, policy.max_far_open_entries - open_far)
    can_create = stake_slots > 0 and (near_slots > 0 or far_slots > 0)
    # Scheduler scans only games inside the 6h window, so near slots are what matter.
    can_scan = stake_slots > 0 and near_slots > 0

    if not can_create:
        if stake_slots == 0:
            reason = "daily_stake_cap_reached"
        elif near_slots == 0 and far_slots == 0:
            reason = "max_open_entries_reached"
        elif near_slots == 0:
            reason = "max_near_open_entries_reached"
        else:
            reason = "max_far_open_entries_reached"
    elif not can_scan:
        reason = "max_near_open_entries_reached"
    else:
        reason = None

    return {
        "can_create": can_create,
        "can_scan": can_scan,
        "reason": reason,
        "stake_slots": stake_slots,
        "near_slots": near_slots,
        "far_slots": far_slots,
        "open_near": open_near,
        "open_far": open_far,
    }


def build_paper_entries(
    plays: list[dict[str, Any]],
    *,
    stability_for: Callable[[str], dict[str, Any]],
    policy: PaperPolicy,
    daily_staked: float,
    daily_profit: float = 0,
    open_entries: int = 0,
    open_near: int | None = None,
    open_far: int | None = None,
    reserved_player_names: set[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the best non-overlapping slips while allowing complete abstention."""
    now = now or datetime.now(timezone.utc)
    if open_near is None:
        open_near = open_entries
    if open_far is None:
        open_far = 0

    capacity = compute_paper_capacity(
        policy,
        daily_staked=daily_staked,
        daily_profit=daily_profit,
        open_near=open_near,
        open_far=open_far,
    )
    if not capacity["can_create"]:
        return {
            "entries": [],
            "watch_count": len(plays),
            "reason": capacity["reason"],
            "capacity": capacity,
        }

    near_slots = capacity["near_slots"]
    far_slots = capacity["far_slots"]
    stake_slots = capacity["stake_slots"]

    eligible_plays = []
    for play in plays:
        candidate_id = play.get("candidate_id")
        if not candidate_id or _leg_tier(play, policy) is None:
            continue
        if policy.require_line_stability:
            stability = stability_for(candidate_id)
            if not stability.get("stable"):
                continue
        eligible_plays.append(play)

    combinations = []
    for platform, payout_table in PAYOUTS.items():
        platform_plays = [
            play
            for play in eligible_plays
            if play.get("prop", {}).get("platform") == platform
        ][:30]
        multiplier = payout_table[2]
        for legs in itertools.combinations(platform_plays, 2):
            if not _compatible(*legs):
                continue
            probabilities = [float(leg["win_probability"]) for leg in legs]
            payout_multiplier = _entry_payout_multiplier(multiplier, legs)
            expected_roi = _entry_roi(probabilities, payout_multiplier)
            lock_times = [
                parsed
                for parsed in (_utc_datetime(leg.get("prop", {}).get("game_time")) for leg in legs)
                if parsed is not None
            ]
            if not lock_times:
                continue
            lock_time = min(lock_times)
            minutes_to_lock = (lock_time - now).total_seconds() / 60
            if minutes_to_lock <= 5:
                continue

            all_playable = all(_leg_tier(leg, policy) == "playable" for leg in legs)
            if not all_playable:
                continue
            if expected_roi >= policy.excellent_roi:
                tier = "excellent"
            elif (
                expected_roi >= policy.strong_roi
                and minutes_to_lock <= policy.strong_lock_minutes
            ):
                tier = "strong"
            else:
                continue

            fingerprint_source = "|".join(
                [platform, *sorted(str(leg["candidate_id"]) for leg in legs)]
            )
            fingerprint = hashlib.sha256(fingerprint_source.encode()).hexdigest()
            entry_id = f"paper-{fingerprint[:16]}"
            combinations.append(
                {
                    "id": entry_id,
                    "fingerprint": fingerprint,
                    "platform": platform,
                    "sport": legs[0]["prop"]["sport"],
                    "tier": tier,
                    "stake": policy.stake,
                    "expected_roi": round(expected_roi, 2),
                    "potential_payout": round(policy.stake * payout_multiplier, 2),
                    "payout_multiplier": round(payout_multiplier, 4),
                    "lock_time": lock_time.isoformat(),
                    "created_at": now.isoformat(),
                    "legs": [
                        {
                            "candidate_id": leg["candidate_id"],
                            "player_name": leg["prop"]["player_name"],
                            "stat_type": leg["prop"]["stat_type"],
                            "event_id": leg["prop"].get("event_id"),
                            "market_key": leg["prop"].get("market_key"),
                            "side": leg["recommended_play"],
                            "line": leg["prop"]["line"],
                            "game_time": leg["prop"].get("game_time"),
                            "win_probability": leg["win_probability"],
                            "over_probability": leg.get("over_probability"),
                            "under_probability": leg.get("under_probability"),
                            "book_count": leg.get("consensus", {}).get("book_count", 0),
                            "payout_multiplier": round(_side_payout_multiplier(leg), 4),
                            "platform_own_probability": _platform_own_probability(leg),
                            "platform_own_gap": _platform_own_gap(leg),
                            "entry_line": leg["prop"]["line"],
                            "closing_line": None,
                            "line_clv": None,
                            "closing_probability": None,
                            "probability_clv": None,
                        }
                        for leg in legs
                    ],
                }
            )

    # Near lock first, then best edge. Ascending on ROI/excellent was inverted and
    # preferentially locked in the weakest qualifying slips.
    combinations.sort(
        key=lambda entry: (
            _is_far_entry(entry, policy, now),
            _lock_minutes(entry, now),
            entry["tier"] != "excellent",
            -float(entry["expected_roi"]),
        ),
    )
    selected = []
    used_candidates: set[str] = set()
    used_players: set[str] = {
        _player_key(name) for name in (reserved_player_names or set()) if _player_key(name)
    }
    lock_counts: dict[str, int] = {}
    remaining_stake = stake_slots
    remaining_near = near_slots
    remaining_far = far_slots
    for entry in combinations:
        candidate_ids = {leg["candidate_id"] for leg in entry["legs"]}
        if candidate_ids & used_candidates:
            continue
        player_keys = {_player_key(leg.get("player_name")) for leg in entry["legs"]}
        player_keys.discard("")
        if policy.max_entries_per_player <= 1 and player_keys & used_players:
            continue
        lock_key = str(entry.get("lock_time") or "")
        if lock_counts.get(lock_key, 0) >= policy.max_entries_per_lock_time:
            continue
        is_far = _is_far_entry(entry, policy, now)
        if is_far:
            if remaining_far <= 0 or remaining_stake <= 0:
                continue
            remaining_far -= 1
        else:
            if remaining_near <= 0 or remaining_stake <= 0:
                continue
            remaining_near -= 1
        remaining_stake -= 1
        selected.append(entry)
        used_candidates.update(candidate_ids)
        used_players.update(player_keys)
        lock_counts[lock_key] = lock_counts.get(lock_key, 0) + 1
        if remaining_stake <= 0 or (remaining_near <= 0 and remaining_far <= 0):
            break

    return {
        "entries": selected,
        "watch_count": max(0, len(plays) - len(selected) * 2),
        "reason": None if selected else "no_qualifying_entry",
        "capacity": capacity,
    }
