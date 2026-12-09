"""
EV Dashboard - FastAPI Backend
Aggregates player props from multiple DFS pick'em platforms and calculates +EV opportunities.

Supported Platforms:
- PrizePicks (working)
- Underdog Fantasy (working)
- Sleeper Picks (needs research - separate API from fantasy)
- Betr Picks (needs research)
- ParlayPlay (needs research)

Run with: uvicorn api:app --reload
"""

from __future__ import annotations

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Any, Optional
import aiohttp
import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from fuzzywuzzy import fuzz
import os
import hashlib
import hmac
import time
import json
from dotenv import load_dotenv
from storage import PipelineStore
from automation import (
    PaperPolicy,
    PaperScheduler,
    TennisBothOversPolicy,
    build_paper_entries,
    build_tennis_both_overs_entries,
    compute_paper_capacity,
    deliver_paper_entry,
    deliver_live_status,
    deliver_ops_alert,
    dry_spell_should_alert,
    platform_play_counts,
    player_names_from_entries,
    settle_open_entries,
    should_send_alert,
    void_stale_open_entries,
    TIMEOUT_VOID_PROVENANCES,
)

load_dotenv()

# =============================================================================
# CACHING SYSTEM - Saves API quota by caching data
# =============================================================================

class DataCache:
    """Simple in-memory cache with TTL (time-to-live)."""
    
    def __init__(self, default_ttl: int = 300):  # 5 minutes default
        self.cache = {}
        self.default_ttl = default_ttl
    
    def get(self, key: str, allow_stale: bool = False) -> tuple[Any, bool]:
        """Get cached data without serving expired betting data by default."""
        if key not in self.cache:
            return None, False
        
        data, timestamp, ttl = self.cache[key]
        age = time.time() - timestamp
        
        if age > ttl:
            return (data, False) if allow_stale else (None, False)
        
        return data, True
    
    def set(self, key: str, data: Any, ttl: int = None):
        """Cache data with optional custom TTL."""
        self.cache[key] = (data, time.time(), ttl or self.default_ttl)
    
    def invalidate(self, key: str = None):
        """Clear specific key or all cache."""
        if key:
            self.cache.pop(key, None)
        else:
            self.cache.clear()
    
    def get_stats(self) -> dict:
        """Get cache statistics."""
        now = time.time()
        stats = {
            "total_keys": len(self.cache),
            "keys": {}
        }
        for key, (data, timestamp, ttl) in self.cache.items():
            age = now - timestamp
            stats["keys"][key] = {
                "age_seconds": round(age, 1),
                "ttl_seconds": ttl,
                "is_fresh": age <= ttl,
                "expires_in": max(0, round(ttl - age, 1)),
            }
        return stats

# Initialize cache (5 minute default TTL)
cache = DataCache(default_ttl=300)
refresh_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
store = PipelineStore()

# =============================================================================
# CONFIGURATION
# =============================================================================

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY")
HERMES_API_KEY = os.getenv("HERMES_API_KEY")
PAPER_POLICY = PaperPolicy(
    starting_bankroll=float(os.getenv("PAPER_STARTING_BANKROLL", "1000")),
    stake=float(os.getenv("PAPER_STAKE", "10")),
    daily_stake_cap=float(os.getenv("PAPER_DAILY_STAKE_CAP", "1000")),
    daily_loss_stop=float(os.getenv("PAPER_DAILY_LOSS_STOP", "200")),
    max_open_entries=int(os.getenv("PAPER_MAX_OPEN_ENTRIES", "50")),
    max_far_open_entries=int(os.getenv("PAPER_MAX_FAR_OPEN_ENTRIES", "50")),
    near_lock_hours=float(os.getenv("PAPER_NEAR_LOCK_HOURS", "48")),
    min_leg_win=float(os.getenv("PAPER_MIN_LEG_WIN", "57.7")),
    # Underdog pays 3.5x on two standard picks: break-even 53.45% per pick.
    platform_min_leg_win={
        "underdog": float(os.getenv("PAPER_MIN_LEG_WIN_UNDERDOG", "54")),
    },
    min_leg_books=int(os.getenv("PAPER_MIN_LEG_BOOKS", "3")),
    max_leg_dispersion=float(os.getenv("PAPER_MAX_LEG_DISPERSION", "4")),
    require_line_stability=os.getenv("PAPER_REQUIRE_LINE_STABILITY", "false").lower()
    in {"1", "true", "yes"},
    excellent_roi=float(os.getenv("PAPER_EXCELLENT_ROI", "0")),
    strong_roi=float(os.getenv("PAPER_STRONG_ROI", "0")),
    max_entries_per_lock_time=int(os.getenv("PAPER_MAX_ENTRIES_PER_LOCK", "2")),
    max_entries_per_player=int(os.getenv("PAPER_MAX_ENTRIES_PER_PLAYER", "1")),
)
LIVE_ENTRY_POLICY = PaperPolicy(
    starting_bankroll=PAPER_POLICY.starting_bankroll,
    stake=float(os.getenv("LIVE_STAKE", "1")),
    daily_stake_cap=PAPER_POLICY.daily_stake_cap,
    daily_loss_stop=PAPER_POLICY.daily_loss_stop,
    max_open_entries=int(os.getenv("LIVE_MAX_OPEN_ENTRIES", "1")),
    min_leg_win=float(os.getenv("LIVE_MIN_LEG_WIN", "57")),
    # Live keeps one floor for every app unless LIVE_MIN_LEG_WIN_UNDERDOG is set.
    platform_min_leg_win={
        "underdog": float(
            os.getenv("LIVE_MIN_LEG_WIN_UNDERDOG", os.getenv("LIVE_MIN_LEG_WIN", "57"))
        ),
    },
    min_leg_books=int(os.getenv("LIVE_MIN_LEG_BOOKS", "3")),
    max_leg_dispersion=float(os.getenv("LIVE_MAX_LEG_DISPERSION", "3")),
    require_line_stability=os.getenv("LIVE_REQUIRE_LINE_STABILITY", "true").lower()
    in {"1", "true", "yes"},
    excellent_roi=float(os.getenv("LIVE_EXCELLENT_ROI", "10")),
    strong_roi=float(os.getenv("LIVE_STRONG_ROI", "5")),
    max_entries_per_player=int(os.getenv("LIVE_MAX_ENTRIES_PER_PLAYER", "1")),
)
# Free Odds API keys are 500 credits/month. Cost is markets × regions per
# event. 100 scans/day × 12 events × 6 markets × 3 regions dumps 8 keys in
# a couple of days after the monthly reset. Keep these tight.
PAPER_DAILY_SCAN_CAP = int(os.getenv("PAPER_DAILY_SCAN_CAP", "8"))
# Keep headroom so far-out NFL/CFB scans cannot exhaust the whole day.
PAPER_NEAR_LOCK_SCAN_RESERVE = int(os.getenv("PAPER_NEAR_LOCK_SCAN_RESERVE", "2"))
PAPER_SPORT_DAILY_SCAN_CAP = int(os.getenv("PAPER_SPORT_DAILY_SCAN_CAP", "3"))
# One-shot boot reset token. Change this to force another budget clear on deploy.
PAPER_SCAN_BUDGET_RESET_TOKEN = os.getenv(
    "PAPER_SCAN_BUDGET_RESET_TOKEN",
    "v32-577-dabble-android-20261006",
)
PAPER_DRY_SPELL_HOURS = float(os.getenv("PAPER_DRY_SPELL_HOURS", "36"))
# PrizePicks/Underdog boards posted from a Georgia machine. Railway IPs are blocked.
BOARD_RELAY_MAX_AGE_MINUTES = int(os.getenv("BOARD_RELAY_MAX_AGE_MINUTES", "20"))
# How far ahead the scheduler may spend Odds API quota. Align with near-lock
# capacity so Sunday NFL / Saturday CFB can be scanned before the final 6h.
PAPER_SCAN_HORIZON_HOURS = float(
    os.getenv("PAPER_SCAN_HORIZON_HOURS", str(PAPER_POLICY.near_lock_hours))
)
OPS_ALERT_COOLDOWN_HOURS = float(os.getenv("OPS_ALERT_COOLDOWN_HOURS", "6"))
PAPER_DRY_SPELL_ALERT_COOLDOWN_HOURS = float(
    os.getenv("PAPER_DRY_SPELL_ALERT_COOLDOWN_HOURS", "12")
)
PAPER_V2_START = os.getenv("PAPER_V2_START", "2026-09-04")
# V3 = post-ranking-fix era (higher floor, best-ROI first, lock-window caps)
PAPER_V3_START = os.getenv("PAPER_V3_START", "2026-09-11")
PAPER_SCHEDULER_ENABLED = os.getenv("PAPER_SCHEDULER_ENABLED", "false").lower() in {
    "1",
    "true",
    "yes",
}
# Keep paper sports narrow — scanning soccer/CFL/etc. burns the daily scan cap.
# MLB/NFL/NCAAF auto-settle from free box-score APIs.
PAPER_SPORTS = [
    sport.strip().lower()
    for sport in os.getenv(
        "PAPER_SPORTS",
        "mlb,nfl,ncaaf",
    ).split(",")
    if sport.strip()
]
EXECUTION_MODE = os.getenv("EXECUTION_MODE", "paper").lower()

# Tennis both-overs correlation lane (DFS-board-only, separate from V3 EV)
PAPER_TENNIS_BOTH_OVERS_ENABLED = os.getenv(
    "PAPER_TENNIS_BOTH_OVERS_ENABLED", "true"
).lower() in {"1", "true", "yes"}
TENNIS_BOTH_OVERS_POLICY = TennisBothOversPolicy()
LIVE_EXECUTION_ENABLED = os.getenv("LIVE_EXECUTION_ENABLED", "false").lower() in {
    "1",
    "true",
    "yes",
}
EXECUTION_SHADOW_MODE = os.getenv("EXECUTION_SHADOW_MODE", "true").lower() in {
    "1",
    "true",
    "yes",
}
LIVE_EXCELLENT_ONLY = os.getenv("LIVE_EXCELLENT_ONLY", "true").lower() in {
    "1",
    "true",
    "yes",
}
LIVE_STAKE = float(os.getenv("LIVE_STAKE", "1"))
EXECUTION_WORKER_ID = os.getenv("EXECUTION_WORKER_ID", "hermes-mac-mini")
EXECUTION_CLAIM_TTL_SECONDS = int(os.getenv("EXECUTION_CLAIM_TTL_SECONDS", "900"))
paper_scheduler: PaperScheduler | None = None


def _require_secret(configured: str | None, provided: str | None, name: str) -> None:
    if not configured:
        raise HTTPException(status_code=503, detail=f"{name} is not configured")
    if not provided or not hmac.compare_digest(configured, provided):
        raise HTTPException(status_code=401, detail="Invalid API key")


async def require_admin_key(x_admin_key: Optional[str] = Header(None)) -> None:
    _require_secret(ADMIN_API_KEY, x_admin_key, "ADMIN_API_KEY")


async def require_hermes_key(x_hermes_key: Optional[str] = Header(None)) -> None:
    _require_secret(HERMES_API_KEY, x_hermes_key, "HERMES_API_KEY")


def require_refresh_authorization(
    refresh: bool,
    admin_key: str | None,
    hermes_key: str | None,
) -> None:
    if not refresh:
        return
    admin_valid = bool(
        ADMIN_API_KEY
        and admin_key
        and hmac.compare_digest(ADMIN_API_KEY, admin_key)
    )
    hermes_valid = bool(
        HERMES_API_KEY
        and hermes_key
        and hmac.compare_digest(HERMES_API_KEY, hermes_key)
    )
    if not admin_valid and not hermes_valid:
        raise HTTPException(
            status_code=401,
            detail="A protected key is required for quota-consuming refreshes",
        )

# =============================================================================
# API KEY MANAGER - Automatic rotation when quota runs out
# =============================================================================

class OddsAPIKeyManager:
    """Manages multiple Odds API keys with automatic rotation."""
    
    def __init__(self):
        self.keys = []
        self.current_index = 0
        self.key_usage = {}  # Track usage per key
        self.disabled_indices: set[int] = set()
        self._last_reprobe_at = 0.0
        self.reprobe_seconds = int(os.getenv("ODDS_API_REPROBE_SECONDS", "3600"))
        
        # Load keys from environment
        # Supports: ODDS_API_KEY, ODDS_API_KEY_1, ODDS_API_KEY_2, etc.
        primary_key = os.getenv("ODDS_API_KEY")
        if primary_key:
            self.keys.append(primary_key.strip())
        
        # Load numbered backup keys
        for i in range(1, 10):  # Support up to 9 backup keys
            key = os.getenv(f"ODDS_API_KEY_{i}")
            if key:
                key = key.strip()  # Remove any whitespace/newlines
                if key not in self.keys:
                    self.keys.append(key)
        
        print(f"[API Keys] Loaded {len(self.keys)} Odds API key(s)")
    
    @property
    def current_key(self) -> str | None:
        """Get the current active API key."""
        if not self.keys:
            return None
        return self.keys[self.current_index]
    
    def rotate_key(self) -> bool:
        """Rotate to the next available key. Returns True if successful."""
        if len(self.keys) <= 1:
            return False
        
        old_index = self.current_index
        # Monthly quotas reset, but re-probing every request hammers all 8 keys
        # and burns a freshly-reset key in one scan. Re-probe at most hourly.
        if len(self.disabled_indices) >= len(self.keys):
            now = time.monotonic()
            if now - self._last_reprobe_at < self.reprobe_seconds:
                return False
            print("[API Keys] All keys were marked exhausted; clearing disabled set to re-probe")
            self.disabled_indices.clear()
            self._last_reprobe_at = now

        for offset in range(1, len(self.keys) + 1):
            candidate = (old_index + offset) % len(self.keys)
            if candidate not in self.disabled_indices:
                self.current_index = candidate
                print(f"[API Keys] Rotated from key {old_index + 1} to key {self.current_index + 1}")
                return self.current_index != old_index
        
        return False

    def quota_exhausted(self) -> bool:
        """True when every loaded key is known empty and re-probe is not due."""
        if not self.keys:
            return True
        if len(self.disabled_indices) >= len(self.keys):
            return True
        preview = (self.current_key or "")[:8]
        remaining = self.key_usage.get(preview, {}).get("remaining")
        if remaining is None or remaining > 0:
            return False
        enabled = [i for i in range(len(self.keys)) if i not in self.disabled_indices]
        return not enabled or enabled == [self.current_index]

    def reprobe_due(self) -> bool:
        """True when every key is flagged empty and the re-probe cooldown has passed."""
        if not self.keys or len(self.disabled_indices) < len(self.keys):
            return False
        if not self._last_reprobe_at:
            return True
        return time.monotonic() - self._last_reprobe_at >= self.reprobe_seconds

    def record_probe(self, index: int, remaining: int, used: int) -> bool:
        """Store a free usage reading for one key. Returns True if it re-enabled the key."""
        if not 0 <= index < len(self.keys):
            return False
        self.key_usage[self.keys[index][:8]] = {"remaining": remaining, "used": used}
        if remaining <= 5 or index not in self.disabled_indices:
            return False
        self.disabled_indices.discard(index)
        if self.current_index in self.disabled_indices:
            self.current_index = index
        print(f"[API Keys] Key {index + 1} has {remaining} credits again; re-enabled")
        return True

    def update_usage(self, remaining: int, used: int):
        """Update usage tracking for current key."""
        if self.current_key:
            self.key_usage[self.current_key[:8]] = {
                "remaining": remaining,
                "used": used,
            }
            
            if remaining > 5:
                self.disabled_indices.discard(self.current_index)
            elif remaining <= 5 and len(self.keys) > 1:
                # Auto-rotate if depleted or running low (less than 5 requests)
                self.disabled_indices.add(self.current_index)
                print(f"[API Keys] Key {self.current_index + 1} running low ({remaining} remaining), rotating...")
                self.rotate_key()
    
    def mark_key_exhausted(self):
        """Mark current key as exhausted and rotate."""
        if self.current_key:
            exhausted_index = self.current_index
            self.key_usage[self.current_key[:8]] = {
                "remaining": 0,
                "used": 500,
                "exhausted": True,
            }
            self.disabled_indices.add(exhausted_index)
            print(f"[API Keys] Key {exhausted_index + 1} exhausted, rotating...")
            self.rotate_key()
    
    def get_status(self) -> dict:
        """Get status of all keys."""
        return {
            "total_keys": len(self.keys),
            "current_key_index": self.current_index + 1,
            "current_key_preview": f"{self.current_key[:8]}..." if self.current_key else None,
            "disabled_keys": sorted(i + 1 for i in self.disabled_indices),
            "quota_exhausted": self.quota_exhausted(),
            "usage": self.key_usage,
        }
    
    def reload_keys(self):
        """Reload keys from environment (useful after adding new keys)."""
        self.keys = []
        self.current_index = 0
        self.disabled_indices = set()
        self._last_reprobe_at = 0.0
        
        primary_key = os.getenv("ODDS_API_KEY")
        if primary_key:
            self.keys.append(primary_key.strip())
        
        for i in range(1, 10):
            key = os.getenv(f"ODDS_API_KEY_{i}")
            if key:
                key = key.strip()  # Remove whitespace
                if key not in self.keys:
                    self.keys.append(key)
        
        print(f"[API Keys] Reloaded {len(self.keys)} Odds API key(s)")
        return len(self.keys)

# Initialize the key manager
api_key_manager = OddsAPIKeyManager()

# Helper function to get current key (always fresh)
def get_odds_api_key() -> str | None:
    return api_key_manager.current_key

app = FastAPI(
    title="EV Dashboard API",
    description="Find +EV plays across DFS pick'em platforms",
    version="1.0.0"
)

# Allow frontend to access API.
# FRONTEND_URL can be a single origin or a comma-separated list.
# Also allow any *.vercel.app host so preview/production deploys work
# even if FRONTEND_URL is stale on Railway.
_frontend_origins = [
    origin.strip().rstrip("/")
    for origin in str(FRONTEND_URL).split(",")
    if origin.strip()
]
allowed_origins = list(
    dict.fromkeys(
        [
            *_frontend_origins,
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "https://ev-prop-bot.vercel.app",
        ]
    )
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =============================================================================
# CONSTANTS
# =============================================================================

# PrizePicks league IDs from partner-api.prizepicks.com/leagues (Sep 2026).
# Note: older docs had NFL=2 / MLB=3 — those IDs swapped (2=MLB, 3=WNBA, 9=NFL).
PP_LEAGUE_IDS = {
    "nba": 7,
    "nfl": 9,
    "mlb": 2,
    "nhl": 8,
    "wnba": 3,
    "ncaab": 20,  # CBB board
    "ncaaf": 15,  # CFB board
    "cfl": 11,
    "soccer": 82,
    "mls": 6,
    "epl": 14,
    "tennis": 24,  # ATP/WTA — verify at partner-api.prizepicks.com/leagues
}

# Prefer partner-api (no PerimeterX). Main api.prizepicks.com still returns captcha.
PP_PROJECTION_HOSTS = (
    "https://partner-api.prizepicks.com",
    "https://api.prizepicks.com",
)
_pp_direct_sem = asyncio.Semaphore(2)

# Underdog sport_id values observed on /beta/v6/over_under_lines
UD_SPORTS = {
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
    # Tennis boards (ATP/WTA)
    "tennis": "TENNIS",
}

# Sports included when callers pass sport=all (each scanned separately)
MAIN_SPORTS = [
    "mlb",
    "nba",
    "nfl",
    "nhl",
    "wnba",
    "ncaab",
    "ncaaf",
    "cfl",
    "mls",
    "epl",
    "summer",
]

# The Odds API sport keys used for DFS props + sharp books
ODDS_API_SPORTS = {
    "nba": "basketball_nba",
    "nfl": "americanfootball_nfl",
    "mlb": "baseball_mlb",
    "nhl": "icehockey_nhl",
    "wnba": "basketball_wnba",
    "ncaab": "basketball_ncaab",
    "ncaaf": "americanfootball_ncaaf",
    "cfl": "americanfootball_cfl",
    "mls": "soccer_usa_mls",
    "soccer": "soccer_epl",
    "epl": "soccer_epl",
    "summer": "basketball_nba_summer_league",
    "nba_summer": "basketball_nba_summer_league",
}

# Prop type mappings (platform stat -> Odds API market)
# More comprehensive mappings for better coverage
PROP_MAPPINGS = {
    # NBA - Standard
    "Points": "player_points",
    "Rebounds": "player_rebounds",
    "Assists": "player_assists",
    "3-Point Made": "player_threes",
    "3-Pointers Made": "player_threes",
    "Three Pointers Made": "player_threes",
    "Pts+Rebs+Asts": "player_points_rebounds_assists",
    "Pts + Reb + Ast": "player_points_rebounds_assists",
    "Points + Rebounds + Assists": "player_points_rebounds_assists",
    "Steals": "player_steals",
    "Blocks": "player_blocks",
    "Turnovers": "player_turnovers",
    "Pts+Rebs": "player_points_rebounds",
    "Points + Rebounds": "player_points_rebounds",
    "Pts+Asts": "player_points_assists",
    "Points + Assists": "player_points_assists",
    "Rebs+Asts": "player_rebounds_assists",
    "Rebounds + Assists": "player_rebounds_assists",
    "Blks+Stls": "player_blocks_steals",
    "Blocks + Steals": "player_blocks_steals",
    "Fantasy Score": "player_fantasy_points",  # Prefer fantasy when market exists
    "Fantasy Points": "player_fantasy_points",
    "Double Doubles": "player_double_double",
    "Double Double": "player_double_double",
    "Rush + Rec TDs": "player_rush_reception_tds",
    "INTs Thrown": "player_pass_interceptions",
    "Shots Attempted": "player_shots",
    "Shots on Target": "player_shots_on_target",
    "Goals + Assists": "player_goals_assists",
    
    # Underdog stat names (lowercase variations)
    "Pass Yards": "player_pass_yds",
    "Passing Yards": "player_pass_yds",
    "Rush Yards": "player_rush_yds",
    "Rushing Yards": "player_rush_yds",
    "Receiving Yards": "player_reception_yds",
    "Rec Yards": "player_reception_yds",
    "Receptions": "player_receptions",
    "Pass TDs": "player_pass_tds",
    "Passing Touchdowns": "player_pass_tds",
    "Rush+Rec Yards": "player_rush_reception_yds",
    "Rushing + Receiving Yards": "player_rush_reception_yds",
    "Interceptions": "player_interceptions",
    "Completions": "player_completions",
    "Pass Attempts": "player_pass_attempts",
    "Longest Reception": "player_longest_reception",
    "Longest Rush": "player_longest_rush",
    
    # MLB
    "Strikeouts": "pitcher_strikeouts",
    "Pitcher Strikeouts": "pitcher_strikeouts",
    "Pitcher Total Outs": "pitcher_outs",
    "Hits Allowed": "pitcher_hits_allowed",
    "Earned Runs": "pitcher_earned_runs",
    "Walks Allowed": "pitcher_walks",
    "Total Bases": "batter_total_bases",
    "Hits": "batter_hits",
    "RBIs": "batter_rbis",
    "Runs": "batter_runs",
    "Home Runs": "batter_home_runs",
    "Stolen Bases": "batter_stolen_bases",
    "Hits + Runs + RBIs": "batter_hits_runs_rbis",
    "Hits + Runs + RBI": "batter_hits_runs_rbis",  # Dabble singular
    "Hits+Runs+RBIs": "batter_hits_runs_rbis",
    "H+R+RBI": "batter_hits_runs_rbis",
    "Singles": "batter_singles",
    "Batter Walks": "batter_walks",
    "Pitcher Earned Runs": "pitcher_earned_runs",
    # Dabble / tennis DFS labels
    "Match Total Games": "tennis_games_won",
    "Games Won": "tennis_games_won",
    "Total Games Won": "tennis_games_won",
    "Aces": "player_aces",
    "Break Points Won": "player_break_points_won",
    
    # NHL
    "Shots On Goal": "player_shots_on_goal",
    "Shots": "player_shots_on_goal",
    "Goals": "player_goals",
    "Points": "player_points",  # NHL points = goals + assists
    "Assists": "player_assists",
    "Saves": "goalie_saves",
    "Goals Against": "goalie_goals_against",
    "Power Play Points": "player_power_play_points",
    
    # Soccer
    "Shots": "player_shots",
    "Shots On Target": "player_shots_on_target",
    "Goals": "player_goals_scored",
    "Assists": "player_assists",
    "Tackles": "player_tackles",
    "Passes": "player_passes",
    
    # Underdog stat names (lowercase variations)
    "points": "player_points",
    "rebounds": "player_rebounds",
    "assists": "player_assists",
    "pts_rebs_asts": "player_points_rebounds_assists",
    "three_pointers_made": "player_threes",
    "threes": "player_threes",
    "steals": "player_steals",
    "blocks": "player_blocks",
    "turnovers": "player_turnovers",
    "passing_yards": "player_pass_yds",
    "rushing_yards": "player_rush_yds",
    "receiving_yards": "player_reception_yds",
    "receptions": "player_receptions",
    "shots_on_goal": "player_shots_on_goal",
}

# Ambiguous labels such as Points, Assists, Goals, and Shots must be resolved
# in the context of a sport rather than by one global dictionary.
_BASKETBALL_MARKET_MAP = {
    "Points": "player_points",
    "Rebounds": "player_rebounds",
    "Assists": "player_assists",
    "Shots": "player_shots",
    "Fantasy Points": "player_fantasy_points",
    "Fantasy Score": "player_fantasy_points",
    "Double Doubles": "player_double_double",
    "Double Double": "player_double_double",
}
_SOCCER_MARKET_MAP = {
    "Goals": "player_goals_scored",
    "Assists": "player_assists",
    "Shots": "player_shots",
    "Shots Attempted": "player_shots",
    "Shots On Target": "player_shots_on_target",
    "Shots on Target": "player_shots_on_target",
    "Goals + Assists": "player_goals_assists",
}
_FOOTBALL_MARKET_MAP = {
    "Pass Yards": "player_pass_yds",
    "Passing Yards": "player_pass_yds",
    "Rush Yards": "player_rush_yds",
    "Rushing Yards": "player_rush_yds",
    "Receiving Yards": "player_reception_yds",
    "Rec Yards": "player_reception_yds",
    "Pass TDs": "player_pass_tds",
    "INTs Thrown": "player_pass_interceptions",
    "Interceptions": "player_pass_interceptions",
    "Rush + Rec TDs": "player_rush_reception_tds",
}

SPORT_MARKET_MAPPINGS: dict[str, dict[str, str]] = {
    "nba": _BASKETBALL_MARKET_MAP,
    "wnba": _BASKETBALL_MARKET_MAP,
    "ncaab": _BASKETBALL_MARKET_MAP,
    "summer": _BASKETBALL_MARKET_MAP,
    "nba_summer": _BASKETBALL_MARKET_MAP,
    "nhl": {
        "Points": "player_points",
        "Assists": "player_assists",
        "Goals": "player_goals",
        "Shots": "player_shots_on_goal",
        "Shots On Goal": "player_shots_on_goal",
    },
    "soccer": _SOCCER_MARKET_MAP,
    "mls": _SOCCER_MARKET_MAP,
    "epl": _SOCCER_MARKET_MAP,
    "nfl": _FOOTBALL_MARKET_MAP,
    "ncaaf": _FOOTBALL_MARKET_MAP,
    "cfl": _FOOTBALL_MARKET_MAP,
}


def market_for_stat(stat_type: str, sport: str) -> str | None:
    sport_map = SPORT_MARKET_MAPPINGS.get(sport.lower(), {})
    return sport_map.get(stat_type) or PROP_MAPPINGS.get(stat_type)


def canonical_market_key(market_key: str) -> str:
    return market_key.removesuffix("_alternate")


def _is_odds_api_event_id(event_id: str | None) -> bool:
    """True for The Odds API 32-char hex event ids (not Dabble/PP fixture ids)."""
    if not event_id:
        return False
    eid = str(event_id).lower()
    return len(eid) == 32 and all(ch in "0123456789abcdef" for ch in eid)

# Break-even percentages by platform and slip type
BREAKEVEN = {
    "prizepicks": {
        "5_flex": 54.34,
        "6_flex": 54.34,
        "4_power": 56.23,
        "3_power": 55.03,
        "2_power": 57.74,
        "default": 54.34,
    },
    "underdog": {
        # Standard picks, all must hit, read in the app 2026-12-09:
        # 2 picks 3.5x, 3 picks 6.5x, 4 picks 12x, 5 picks 20x.
        "2_leg": 53.45,
        "3_leg": 53.58,
        "4_leg": 53.73,
        "5_leg": 54.93,
        "default": 53.45,
    },
    "dabble": {
        # Live All-In 2-leg baseMultiplier is 3.0 → per-leg BE ≈ 57.74%.
        "2_power": 57.74,
        "default": 57.74,
    },
    "sleeper": {
        "default": 54.00,  # Approximate, needs verification
    },
    "betr": {
        "default": 54.00,  # Approximate, needs verification
    },
}

# =============================================================================
# DATA MODELS
# =============================================================================

class Prop(BaseModel):
    id: str
    player_name: str
    team: str
    opponent: Optional[str] = None
    sport: str
    stat_type: str
    platform: str
    line: float
    game_time: Optional[str] = None
    event_id: Optional[str] = None
    market_key: Optional[str] = None
    is_alternate: bool = False
    # Underdog (and similar) can juice a side; payout is scaled by these.
    over_payout_multiplier: float = 1.0
    under_payout_multiplier: float = 1.0
    over_american_price: Optional[int] = None
    under_american_price: Optional[int] = None
    captured_at: str = ""

class SharpOdds(BaseModel):
    bookmaker: str
    line: float
    over_odds: int
    under_odds: int
    over_probability: float
    under_probability: float

class EVPlay(BaseModel):
    prop: Prop
    sharp_odds: Optional[SharpOdds] = None
    recommended_play: str  # "OVER" or "UNDER"
    win_probability: float
    ev_percentage: float
    best_for: list[str]  # ["5_flex", "4_power", etc.]


class OutcomeUpdate(BaseModel):
    status: str
    result: Optional[str] = None
    stake: Optional[float] = None
    payout: Optional[float] = None
    closing_line: Optional[float] = None
    notes: Optional[str] = None


class BoardRelayIngest(BaseModel):
    sport: str
    source: str = "georgia-mac"
    props: list[dict[str, Any]] = Field(default_factory=list)
    prizepicks: Optional[dict[str, Any]] = None
    underdog: Optional[dict[str, Any]] = None


class EntryEVRequest(BaseModel):
    probabilities: list[float]
    payouts: dict[int, float]


class PaperSettlement(BaseModel):
    result: str
    payout: float


class ExecutionResult(BaseModel):
    status: str
    external_ticket_id: Optional[str] = None
    error: Optional[str] = None


class MiddleOpportunity(BaseModel):
    player_name: str
    stat_type: str
    sport: str
    platform_a: dict
    platform_b: dict
    spread: float
    middle_zone: list[float]

class GameSummary(BaseModel):
    id: str
    sport: str
    home_team: str
    away_team: str
    start_time: str
    prop_count: int
    ev_play_count: int
    top_ev_play: Optional[dict] = None

# =============================================================================
# PLATFORM FETCHERS
# =============================================================================

def _parse_prizepicks_board(data: dict[str, Any], sport: str) -> list[Prop]:
    """Parse PrizePicks JSON:API projections into Prop rows (standard More/Less only)."""
    included = {i["id"]: i for i in data.get("included", []) if isinstance(i, dict) and "id" in i}
    props: list[Prop] = []
    sport_u = sport.upper()

    for proj in data.get("data", []) or []:
        try:
            attrs = proj.get("attributes") or {}
            odds_type = (attrs.get("odds_type") or "standard").lower()
            # Goblin/demon have different payouts / often one-sided; skip for EV matching.
            if odds_type != "standard":
                continue
            if attrs.get("is_live"):
                continue

            player_id = (
                ((proj.get("relationships") or {}).get("new_player") or {})
                .get("data") or {}
            ).get("id")
            player_data = (included.get(player_id) or {}).get("attributes") or {}
            name = (
                player_data.get("display_name")
                or player_data.get("name")
                or "Unknown"
            )
            line_score = attrs.get("line_score")
            if line_score is None:
                continue

            props.append(
                Prop(
                    id=f"pp_{proj.get('id', '')}",
                    player_name=str(name).strip(),
                    team=player_data.get("team", "") or "",
                    sport=sport_u,
                    stat_type=attrs.get("stat_type") or attrs.get("stat_display_name") or "",
                    platform="prizepicks",
                    line=float(line_score),
                    game_time=attrs.get("start_time") or "",
                )
            )
        except Exception:
            continue
    return props


def _prizepicks_payload_blocked(data: Any) -> bool:
    """True when api.prizepicks.com returns a PerimeterX / captcha interstitial JSON."""
    if not isinstance(data, dict):
        return True
    if "data" in data:
        return False
    url = str(data.get("url") or "")
    return "captcha" in url.lower() or "perimeter" in url.lower()


async def fetch_prizepicks_direct(
    session: aiohttp.ClientSession,
    sport: str,
) -> tuple[list[Prop], str | None]:
    """Fetch props from PrizePicks public board hosts (partner-api first).

    Returns ``(props, source_or_failure_reason)``. ``source`` is a host label on
    success; on total failure props is empty and the second value is a reason.
    """
    league_id = PP_LEAGUE_IDS.get(sport.lower())
    if not league_id:
        print(f"[PrizePicks Direct] Unknown sport: {sport}")
        return [], f"unknown sport {sport}"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://app.prizepicks.com/",
        "Origin": "https://app.prizepicks.com",
        "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
    }

    last_reason = "no_direct_hosts"
    query = f"/projections?league_id={league_id}&per_page=250&single_stat=true"

    async with _pp_direct_sem:
        for host in PP_PROJECTION_HOSTS:
            url = f"{host}{query}"
            source = "partner_api" if "partner-api" in host else "api_prizepicks"
            try:
                async with session.get(url, headers=headers, timeout=45) as resp:
                    print(
                        f"[PrizePicks Direct] {source} status={resp.status} "
                        f"for {sport.upper()} league_id={league_id}"
                    )
                    if resp.status == 429:
                        last_reason = f"429 on {source}"
                        continue
                    if resp.status != 200:
                        last_reason = f"status {resp.status} on {source}"
                        continue

                    data = await resp.json(content_type=None)
                    if _prizepicks_payload_blocked(data):
                        last_reason = f"captcha/blocked on {source}"
                        print(f"[PrizePicks Direct] Blocked by anti-bot on {source}")
                        continue
                    if not isinstance(data, dict):
                        last_reason = f"invalid payload on {source}"
                        continue

                    props = _parse_prizepicks_board(data, sport)
                    if props:
                        print(
                            f"[PrizePicks Direct] Got {len(props)} standard props "
                            f"for {sport.upper()} via {source}"
                        )
                        return props, source
                    last_reason = f"empty board on {source}"
            except Exception as exc:  # noqa: BLE001
                last_reason = f"{type(exc).__name__} on {source}: {exc}"
                print(f"[PrizePicks Direct] Error on {source}: {exc}")

    return [], last_reason



# -------------------------------
# DFS via The Odds API (us_dfs)
# -------------------------------

DFS_BOOKMAKER_KEYS = {
    "prizepicks": "prizepicks",
    "underdog": "underdog",
    "dabble": "dabble_us_dfs",
    "betr": "betr_us_dfs",
}

_BASKETBALL_DFS_MARKETS = [
    "player_points",
    "player_rebounds",
    "player_assists",
    "player_threes",
    "player_points_rebounds_assists",
    "player_points_rebounds",
    "player_points_assists",
    "player_rebounds_assists",
    "player_steals",
    "player_blocks",
    "player_blocks_steals",
    "player_turnovers",
    "player_double_double",
    "player_fantasy_points",
    "player_first_basket",
]
_FOOTBALL_DFS_MARKETS = [
    "player_receptions",
    "player_reception_yds",
    "player_rush_yds",
    "player_pass_yds",
    "player_rush_reception_yds",
    "player_pass_tds",
    "player_rush_tds",
    "player_reception_tds",
    "player_rush_reception_tds",
    "player_pass_interceptions",
    "player_interceptions",
    "player_completions",
    "player_pass_attempts",
    "player_anytime_td",
    "player_sacks",
]
_SOCCER_DFS_MARKETS = [
    "player_shots",
    "player_shots_on_target",
    "player_goals_scored",
    "player_goals",
    "player_assists",
]

DFS_MARKETS_BY_SPORT: dict[str, list[str]] = {
    "nba": _BASKETBALL_DFS_MARKETS,
    "wnba": _BASKETBALL_DFS_MARKETS,
    "ncaab": _BASKETBALL_DFS_MARKETS,
    "summer": _BASKETBALL_DFS_MARKETS,
    "nba_summer": _BASKETBALL_DFS_MARKETS,
    "nfl": _FOOTBALL_DFS_MARKETS,
    "ncaaf": _FOOTBALL_DFS_MARKETS,
    "cfl": [
        "player_pass_yds",
        "player_rush_yds",
        "player_reception_yds",
        "player_pass_tds",
        "player_anytime_td",
    ],
    "mlb": [
        # DFS volume is mostly batter props; keep these ahead of the market-fetch cap.
        "batter_total_bases",
        "batter_hits",
        "batter_runs",
        "batter_rbis",
        "batter_hits_runs_rbis",
        "pitcher_strikeouts",
        "pitcher_hits_allowed",
        "pitcher_walks",
        "pitcher_earned_runs",
        "batter_home_runs",
        "batter_stolen_bases",
        "batter_singles",
    ],
    "nhl": [
        "player_shots_on_goal",
        "player_goals",
        "player_assists",
        "player_points",
        "player_power_play_points",
        "goalie_saves",
    ],
    "soccer": _SOCCER_DFS_MARKETS,
    "mls": _SOCCER_DFS_MARKETS,
    "epl": _SOCCER_DFS_MARKETS,
}

def market_to_stat(market_key: str, sport: str) -> str:
    """Return a stable display label for standard and alternate markets."""
    canonical = canonical_market_key(market_key)
    sport_map = SPORT_MARKET_MAPPINGS.get(sport.lower(), {})
    for stat_label, mapped_market in sport_map.items():
        if mapped_market == canonical:
            return stat_label
    for stat_label, mapped_market in PROP_MAPPINGS.items():
        if (
            isinstance(stat_label, str)
            and stat_label
            and stat_label[0].isupper()
            and mapped_market == canonical
        ):
            return stat_label
    return canonical

def _safe_id(*parts: str) -> str:
    raw = "|".join([p or "" for p in parts])
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


# /v4/sports does not count against the usage quota but still returns the
# x-requests-remaining header, so it is a free way to read a key's balance.
ODDS_API_USAGE_URL = "https://api.the-odds-api.com/v4/sports"


async def reprobe_exhausted_odds_keys(session: aiohttp.ClientSession) -> int:
    """Re-check flagged keys for free and re-enable any that have credits again.

    Once every key was flagged empty nothing ever looked again: paper ticks and
    ``_odds_api_get`` both return before sending a request, so the monthly reset
    went unnoticed until the next redeploy. Runs at most once per
    ``ODDS_API_REPROBE_SECONDS`` and costs no credits.
    """
    if not api_key_manager.reprobe_due():
        return 0
    api_key_manager._last_reprobe_at = time.monotonic()
    restored = 0
    for index, key in enumerate(list(api_key_manager.keys)):
        try:
            async with session.get(
                ODDS_API_USAGE_URL,
                params={"apiKey": key},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                status = response.status
                remaining = response.headers.get("x-requests-remaining")
                used = response.headers.get("x-requests-used")
        except (aiohttp.ClientError, asyncio.TimeoutError):
            continue
        if status != 200 or not remaining or not remaining.isdigit():
            continue
        if api_key_manager.record_probe(
            index,
            int(remaining),
            int(used) if used and used.isdigit() else 0,
        ):
            restored += 1
    if restored:
        print(f"[API Keys] Free re-probe re-enabled {restored} key(s)")
    return restored


def odds_api_enabled() -> bool:
    """Paid Odds API calls stay off until this is explicitly true."""
    return os.getenv("ODDS_API_ENABLED", "false").lower() in {"1", "true", "yes"}


async def _odds_api_get(
    session: aiohttp.ClientSession,
    url: str,
    params: dict[str, Any] | None = None,
    timeout: int = 20,
) -> tuple[int, Any]:
    """GET The Odds API with quota tracking and bounded key rotation."""
    if not odds_api_enabled():
        return 403, {"message": "odds_api_disabled"}
    if api_key_manager.quota_exhausted():
        return 429, {"message": "No Odds API key with remaining quota"}

    request_params = dict(params or {})
    attempts = max(1, len(api_key_manager.keys))

    for _ in range(attempts):
        request_params["apiKey"] = get_odds_api_key()
        try:
            async with session.get(url, params=request_params, timeout=timeout) as response:
                remaining = response.headers.get("x-requests-remaining")
                used = response.headers.get("x-requests-used")
                if (
                    response.status not in {401, 403, 429}
                    and remaining
                    and used
                    and remaining.isdigit()
                    and used.isdigit()
                ):
                    api_key_manager.update_usage(int(remaining), int(used))

                try:
                    payload = await response.json(content_type=None)
                except Exception:
                    payload = {"message": (await response.text())[:500]}

                if response.status not in {401, 403, 429}:
                    return response.status, payload

                api_key_manager.mark_key_exhausted()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return 599, {"message": str(exc)}

    return 429, {"message": "No Odds API key with remaining quota"}


async def fetch_dfs_props_from_odds_api(
    session: aiohttp.ClientSession,
    sport: str,
    platform_key: str,
) -> list[Prop]:
    """Fetch DFS props using only markets advertised for each event.

    The event-markets discovery call prevents a single unsupported market from
    invalidating the entire request with HTTP 422.
    """
    if not get_odds_api_key():
        return []

    sport_l = sport.lower()
    sport_key = ODDS_API_SPORTS.get(sport_l)
    if not sport_key:
        return []

    bookmaker_key = DFS_BOOKMAKER_KEYS.get(platform_key.lower())
    if not bookmaker_key:
        return []

    markets = DFS_MARKETS_BY_SPORT.get(sport_l, [])
    if not markets:
        return []

    events_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events"
    event_status, events = await _odds_api_get(
        session,
        events_url,
        {"dateFormat": "iso"},
        timeout=15,
    )
    if event_status != 200 or not isinstance(events, list):
        print(f"[DFS Props] Events fetch failed ({platform_key}): {event_status} {events}")
        return []

    now = datetime.now(timezone.utc)
    lookahead = now + timedelta(hours=int(os.getenv("DFS_LOOKAHEAD_HOURS", "36")))
    upcoming_events = []
    for event in events:
        try:
            commence = datetime.fromisoformat(event.get("commence_time", "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if now - timedelta(hours=2) <= commence <= lookahead:
            upcoming_events.append(event)

    event_limit = max(1, int(os.getenv("DFS_EVENT_LIMIT", "8")))
    market_limit = max(1, int(os.getenv("DFS_MARKET_LIMIT", "4")))
    sem = asyncio.Semaphore(4)

    async def _fetch_event_odds(event: dict) -> list[dict]:
        event_id = event.get("id")
        if not event_id:
            return []

        base_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events/{event_id}"
        discovery_params = {
            "regions": "us_dfs",
            "bookmakers": bookmaker_key,
            "dateFormat": "iso",
        }
        async with sem:
            discovery_status, discovery = await _odds_api_get(
                session,
                f"{base_url}/markets",
                discovery_params,
            )
        if discovery_status != 200 or not isinstance(discovery, dict):
            print(f"[DFS Props] Market discovery failed for {event_id}: {discovery_status}")
            return []

        desired_bases = set(markets)
        available = {
            market.get("key")
            for bookmaker in discovery.get("bookmakers", [])
            if bookmaker.get("key") == bookmaker_key
            for market in bookmaker.get("markets", [])
            if market.get("key")
        }
        selected = []
        for desired_market in markets:
            if desired_market not in desired_bases:
                continue
            if desired_market in available:
                selected.append(desired_market)
            alternate = f"{desired_market}_alternate"
            if alternate in available:
                selected.append(alternate)
            if len(selected) >= market_limit:
                break
        selected = selected[:market_limit]
        if not selected:
            return []

        odds_params = {
            "regions": "us_dfs",
            "markets": ",".join(selected),
            "bookmakers": bookmaker_key,
            "oddsFormat": "american",
            "dateFormat": "iso",
        }
        async with sem:
            odds_status, odds_payload = await _odds_api_get(
                session,
                f"{base_url}/odds",
                odds_params,
            )
        if odds_status == 200 and isinstance(odds_payload, dict):
            return [odds_payload]

        # Defensive fallback: isolate a provider-side market failure.
        if odds_status == 422:
            payloads = []
            for selected_market in selected:
                single_params = dict(odds_params, markets=selected_market)
                async with sem:
                    single_status, single_payload = await _odds_api_get(
                        session,
                        f"{base_url}/odds",
                        single_params,
                    )
                if single_status == 200 and isinstance(single_payload, dict):
                    payloads.append(single_payload)
            return payloads

        print(f"[DFS Props] Odds fetch failed for {event_id}: {odds_status}")
        return []

    payload_groups = await asyncio.gather(
        *[_fetch_event_odds(event) for event in upcoming_events[:event_limit]]
    )
    odds_payloads = [payload for group in payload_groups for payload in group]

    props: list[Prop] = []
    platform_norm = platform_key.lower()
    sport_norm = sport_l.upper()
    captured_at = datetime.now(timezone.utc).isoformat()
    seen_props: set[tuple[str, str, float, str]] = set()

    for payload in odds_payloads:
        commence_time = payload.get("commence_time") or payload.get("commenceTime")
        event_id = payload.get("id") or ""
        home = payload.get("home_team") or ""
        away = payload.get("away_team") or ""
        opponent_label = f"{away} @ {home}" if home and away else None

        for bookmaker in payload.get("bookmakers", []) or []:
            for mkt in bookmaker.get("markets", []) or []:
                market_key = mkt.get("key") or ""
                stat_type = market_to_stat(market_key, sport_l)
                for outcome in mkt.get("outcomes", []) or []:
                    player = outcome.get("description") or outcome.get("participant") or ""
                    point = outcome.get("point")
                    if not player or point is None:
                        continue

                    dedupe_key = (player, market_key, float(point), str(event_id))
                    if dedupe_key in seen_props:
                        continue
                    seen_props.add(dedupe_key)

                    prop_id = _safe_id(platform_norm, sport_norm, market_key, player, str(point), str(event_id))
                    props.append(Prop(
                        id=prop_id,
                        player_name=player,
                        team="",
                        opponent=opponent_label,
                        sport=sport_norm,
                        stat_type=stat_type,
                        platform=platform_norm,
                        line=float(point),
                        game_time=commence_time,
                        event_id=str(event_id),
                        market_key=canonical_market_key(market_key),
                        is_alternate=market_key.endswith("_alternate"),
                        captured_at=captured_at,
                    ))

    return props

async def fetch_prizepicks(session: aiohttp.ClientSession, sport: str) -> list[Prop]:
    """Fetch PrizePicks props from partner-api first; Odds API us_dfs is fallback.

    ``api.prizepicks.com`` remains PerimeterX-gated on server IPs. The undocumented
    ``partner-api.prizepicks.com`` board feed currently returns JSON without captcha
    (same shape as the app projections API).
    """
    prop_sport = sport.upper()

    async def _odds_api_fallback(reason: str) -> list[Prop]:
        print(f"[PrizePicks] Direct unavailable ({reason}); falling back to Odds API DFS")
        try:
            props = await fetch_dfs_props_from_odds_api(session, sport, "prizepicks")
        except Exception as exc:  # noqa: BLE001
            _record_feed_health(
                "prizepicks",
                status="error",
                source="odds_api_dfs",
                count=0,
                detail=f"{reason}; odds_api={exc}"[:240],
                sport=prop_sport,
            )
            print(f"[PrizePicks] Odds API DFS error for {prop_sport}: {exc}")
            return []

        if props:
            print(f"[PrizePicks] Got {len(props)} props from Odds API for {prop_sport}")
            _record_feed_health(
                "prizepicks",
                status="fallback",
                source="odds_api_dfs",
                count=len(props),
                detail=reason,
                sport=prop_sport,
            )
        else:
            print(f"[PrizePicks] Odds API DFS also returned 0 props for {prop_sport}")
            _record_feed_health(
                "prizepicks",
                status="error",
                source="odds_api_dfs",
                count=0,
                detail=reason,
                sport=prop_sport,
            )
        return props

    props, source_or_reason = await fetch_prizepicks_direct(session, sport)
    if props and source_or_reason:
        _record_feed_health(
            "prizepicks",
            status="ok",
            source=source_or_reason,
            count=len(props),
            sport=prop_sport,
        )
        return props

    return await _odds_api_fallback(source_or_reason or "direct empty")


def _parse_underdog_board(data: dict[str, Any], sport: str) -> list[Prop]:
    """Parse Underdog /v1 over_under_lines JSON into Prop rows."""
    sport_l = sport.lower()
    target_sport = UD_SPORTS.get(sport_l)
    if not target_sport or not isinstance(data, dict):
        return []
    prop_sport = sport_l.upper()
    games = {g["id"]: g for g in data.get("games", []) if isinstance(g, dict) and "id" in g}
    appearances = {
        a["id"]: a for a in data.get("appearances", []) if isinstance(a, dict) and "id" in a
    }
    players = {p["id"]: p for p in data.get("players", []) if isinstance(p, dict) and "id" in p}
    print(
        f"[Underdog] Found {len(games)} games, {len(appearances)} appearances, {len(players)} players"
    )
    lines = data.get("over_under_lines", [])
    print(f"[Underdog] Found {len(lines)} over_under_lines")

    props: list[Prop] = []
    skipped_incomplete = 0
    for line in lines:
        try:
            ou = line.get("over_under", {})
            app_stat = ou.get("appearance_stat", {})
            app_id = app_stat.get("appearance_id")
            app = appearances.get(app_id, {})
            match_id = app.get("match_id")
            game = games.get(match_id, {})
            game_sport = game.get("sport_id", "")
            if game_sport != target_sport:
                continue

            player_id = app.get("player_id")
            player = players.get(player_id, {})
            stat_type = (app_stat.get("display_stat") or app_stat.get("stat") or "").strip()
            stat_value = line.get("stat_value")
            if stat_value is None or not player:
                continue

            options_by_choice = {
                str(option.get("choice") or "").lower(): option
                for option in (line.get("options") or [])
            }
            higher = options_by_choice.get("higher") or options_by_choice.get("over")
            lower = options_by_choice.get("lower") or options_by_choice.get("under")
            if not higher or not lower:
                skipped_incomplete += 1
                continue
            try:
                higher_mult = float(higher.get("payout_multiplier") or 1.0)
                lower_mult = float(lower.get("payout_multiplier") or 1.0)
            except (TypeError, ValueError):
                higher_mult, lower_mult = 1.0, 1.0
            if higher_mult <= 0:
                higher_mult = 1.0
            if lower_mult <= 0:
                lower_mult = 1.0

            def _american(option: dict[str, Any]) -> int | None:
                raw = option.get("american_price")
                if raw is None:
                    return None
                try:
                    return int(float(str(raw).replace("+", "")))
                except (TypeError, ValueError):
                    return None

            name = f"{player.get('first_name', '')} {player.get('last_name', '')}".strip()
            if not name:
                continue

            game_title = game.get("title", "") or game.get("abbreviated_title", "")
            team = game_title.split(" @ ")[0] if " @ " in game_title else ""
            props.append(
                Prop(
                    id=f"ud_{line.get('id', '')}",
                    player_name=name,
                    team=team,
                    sport=prop_sport,
                    stat_type=stat_type,
                    platform="underdog",
                    line=float(stat_value),
                    game_time=game.get("scheduled_at", ""),
                    over_payout_multiplier=higher_mult,
                    under_payout_multiplier=lower_mult,
                    over_american_price=_american(higher),
                    under_american_price=_american(lower),
                )
            )
        except Exception:
            continue
    if skipped_incomplete:
        print(f"[Underdog] Skipped incomplete option pairs: {skipped_incomplete}")
    return props


async def fetch_underdog(session: aiohttp.ClientSession, sport: str) -> list[Prop]:
    """Fetch Underdog props from their public board API (no Odds API credits).

    Underdog retired ``/beta/v6/over_under_lines`` with HTTP 426; the live board is
    now ``/v1/over_under_lines``. Odds API DFS remains a last-resort fallback only.
    """
    sport_l = sport.lower()
    target_sport = UD_SPORTS.get(sport_l)
    if not target_sport:
        print(f"[Underdog] No sport mapping for {sport}")
        return []
    # Keep the caller's sport key on props so Odds API matching stays consistent
    # (e.g. mls maps to Underdog FIFA but still tags props as MLS).
    prop_sport = sport_l.upper()

    urls = [
        "https://api.underdogfantasy.com/v1/over_under_lines",
        "https://api.underdogfantasy.com/beta/v6/over_under_lines",
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://app.underdogsports.com",
        "Referer": "https://app.underdogsports.com/",
    }

    async def _odds_api_fallback(reason: str) -> list[Prop]:
        print(f"[Underdog] Direct API unavailable ({reason}); falling back to Odds API DFS")
        props = await fetch_dfs_props_from_odds_api(session, sport, "underdog")
        if props:
            print(f"[Underdog] Got {len(props)} props from Odds API for {prop_sport}")
            _record_feed_health(
                "underdog",
                status="fallback",
                source="odds_api_dfs",
                count=len(props),
                detail=reason,
                sport=prop_sport,
            )
        else:
            print(f"[Underdog] Odds API DFS also returned 0 props for {prop_sport}")
            _record_feed_health(
                "underdog",
                status="error",
                source="odds_api_dfs",
                count=0,
                detail=reason,
                sport=prop_sport,
            )
        return props

    last_reason = "no_direct_endpoints"
    try:
        for url in urls:
            async with session.get(url, headers=headers, timeout=45) as resp:
                print(f"[Underdog] API response status: {resp.status} ({url})")
                if resp.status != 200:
                    last_reason = f"status {resp.status} on {url}"
                    continue
                data = await resp.json()
                if not isinstance(data, dict):
                    last_reason = f"invalid payload on {url}"
                    continue
                props = _parse_underdog_board(data, sport)
                if props:
                    print(f"[Underdog] Returning {len(props)} props for {prop_sport} (ud={target_sport})")
                    _record_feed_health(
                        "underdog",
                        status="ok",
                        source="direct_v1" if "/v1/" in url else "direct_beta_v6",
                        count=len(props),
                        sport=prop_sport,
                    )
                    return props
                last_reason = f"empty board on {url}"
        return await _odds_api_fallback(last_reason)
    except Exception as e:
        print(f"[Underdog] Error: {e}")
        import traceback
        traceback.print_exc()
        return await _odds_api_fallback(str(e))


async def fetch_sleeper_picks(session: aiohttp.ClientSession, sport: str) -> list[Prop]:
    """
    Fetch props from Sleeper Picks.
    
    NOTE: Sleeper Picks (the pick'em product) uses a DIFFERENT API than the 
    fantasy football API documented at docs.sleeper.com. The pick'em API 
    endpoints need to be discovered through browser network inspection.
    
    Known info:
    - Sleeper Picks is at sleeper.com/picks
    - May use api.sleeper.com or a different subdomain
    - Requires further research to find endpoints
    """
    # TODO: Research Sleeper Picks API
    # The documented Sleeper API (api.sleeper.app) is for fantasy leagues,
    # not their pick'em product. Need to inspect network traffic on sleeper.com/picks
    return []



async def fetch_betr_picks(session: aiohttp.ClientSession, sport: str) -> list[Prop]:
    """Fetch Betr Picks props via The Odds API `us_dfs`."""
    # Temporarily disabled to save API calls
    return []
    # return await fetch_dfs_props_from_odds_api(session, sport, "betr")


# Dabble US mobile board (same JSON the app uses). Public, no auth for board reads.
DABBLE_API_BASE = os.getenv("DABBLE_API_BASE", "https://api.dabble.com").rstrip("/")
# sport query key -> competition displayName / name matchers (case-insensitive).
DABBLE_SPORT_COMPETITIONS: dict[str, tuple[str, ...]] = {
    "mlb": ("mlb", "us major league baseball"),
    "nfl": ("nfl",),
    "nba": ("nba",),
    "wnba": ("wnba",),
    "ncaaf": ("cfb", "ncaaf", "college football"),
    "cfb": ("cfb", "ncaaf", "college football"),
    "nhl": ("nhl",),
    "tennis": ("tennis", "tennis w", "tennis m", "atp", "wta"),
    "pga": ("pga", "golf"),
    "epl": ("epl", "premier league"),
    "soccer": ("epl", "premier league", "laliga", "bundesliga", "serie a", "ligue 1"),
}


def _dabble_decimal_to_american(price: float) -> int | None:
    if price <= 1.0:
        return None
    if price >= 2.0:
        return int(round((price - 1.0) * 100))
    return int(round(-100.0 / (price - 1.0)))


def _dabble_headers() -> dict[str, str]:
    return {
        "User-Agent": "Dabble/4.25.2 (com.dabblesports.us_fantasy; Android 14)",
        "Accept": "application/json",
        "x-app-version": "4.25.2",
        "x-platform": "android",
        "x-region": "US",
        "x-country": "US",
    }


async def _dabble_get_json(
    session: aiohttp.ClientSession,
    path: str,
    params: dict[str, Any] | None = None,
) -> Any:
    url = f"{DABBLE_API_BASE}{path}"
    timeout = aiohttp.ClientTimeout(total=25)
    async with session.get(
        url,
        params=params,
        headers=_dabble_headers(),
        timeout=timeout,
    ) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"HTTP {resp.status} on {path}: {body[:160]}")
        return await resp.json(content_type=None)


async def fetch_dabble_direct(session: aiohttp.ClientSession, sport: str) -> list[Prop]:
    """Fetch Dabble US DFS pick'em props from api.dabble.com (app board API)."""
    sport_l = sport.lower().strip()
    matchers = DABBLE_SPORT_COMPETITIONS.get(sport_l)
    if not matchers:
        return []

    active_payload = await _dabble_get_json(session, "/competitions/active")
    active = (
        (active_payload.get("data") or {}).get("activeCompetitions")
        if isinstance(active_payload, dict)
        else None
    )
    if not isinstance(active, list):
        return []

    competitions: list[dict[str, Any]] = []
    for comp in active:
        label = str(comp.get("displayName") or comp.get("name") or "").strip().lower()
        if any(m in label for m in matchers):
            competitions.append(comp)
    if not competitions:
        return []

    prop_sport = sport_l.upper()
    captured_at = datetime.now(timezone.utc).isoformat()
    props: list[Prop] = []
    seen: set[str] = set()
    max_pages = max(1, int(os.getenv("DABBLE_PROP_MAX_PAGES", "40")))

    for comp in competitions:
        comp_id = str(comp.get("id") or "")
        if not comp_id:
            continue
        try:
            groups_payload = await _dabble_get_json(
                session,
                f"/search/dfs/competitions/{comp_id}/market-groups",
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[Dabble Direct] market-groups failed for {comp_id}: {exc}")
            continue
        groups = groups_payload.get("data") if isinstance(groups_payload, dict) else None
        if not isinstance(groups, list):
            continue

        for group in groups:
            market_name = str(group.get("marketGroupName") or "").strip()
            if not market_name:
                continue
            cursor: str | None = None
            for _ in range(max_pages):
                params: dict[str, Any] = {"marketGroupName": market_name}
                if cursor:
                    params["next"] = cursor
                try:
                    page = await _dabble_get_json(
                        session,
                        f"/search/dfs/competitions/{comp_id}/props",
                        params=params,
                    )
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"[Dabble Direct] props failed {comp_id}/{market_name}: {exc}"
                    )
                    break
                rows = page.get("data") if isinstance(page, dict) else None
                if not isinstance(rows, list) or not rows:
                    break
                for row in rows:
                    if not isinstance(row, dict) or not row.get("isDisplayed", True):
                        continue
                    if str(row.get("marketStatus") or "").lower() not in {"", "open"}:
                        continue
                    player = str(row.get("playerName") or "").strip()
                    line_raw = row.get("propValue")
                    if not player or line_raw is None:
                        continue
                    try:
                        line = float(line_raw)
                    except (TypeError, ValueError):
                        continue
                    prop_id = str(row.get("id") or "").strip()
                    if not prop_id:
                        prop_id = _safe_id(
                            "dabble",
                            prop_sport,
                            market_name,
                            player,
                            str(line),
                            str(row.get("fixtureId") or ""),
                        )
                    if prop_id in seen:
                        continue
                    seen.add(prop_id)

                    options = {
                        str(opt.get("type") or "").lower(): opt
                        for opt in (row.get("selectionOptions") or [])
                        if isinstance(opt, dict)
                    }
                    over_opt = options.get("more") or options.get("over") or options.get("higher")
                    under_opt = options.get("less") or options.get("under") or options.get("lower")
                    over_american = under_american = None
                    try:
                        if over_opt and over_opt.get("price") is not None:
                            over_american = _dabble_decimal_to_american(float(over_opt["price"]))
                        if under_opt and under_opt.get("price") is not None:
                            under_american = _dabble_decimal_to_american(float(under_opt["price"]))
                    except (TypeError, ValueError):
                        pass

                    team = str(row.get("teamAbbreviation") or row.get("teamName") or "").strip()
                    fixture_name = str(
                        row.get("fixtureDisplayName") or row.get("fixtureName") or ""
                    ).strip()
                    # Do NOT set event_id to Dabble fixture UUIDs. EV matching joins
                    # against The Odds API event ids; a foreign id zeros out
                    # relevant_odds and Dabble never becomes a paper candidate.
                    # Same pattern as PrizePicks / Underdog direct board parses.
                    props.append(
                        Prop(
                            id=prop_id,
                            player_name=player,
                            team=team,
                            opponent=fixture_name or None,
                            sport=prop_sport,
                            stat_type=market_name,
                            platform="dabble",
                            line=line,
                            game_time=row.get("fixtureDate"),
                            event_id=None,
                            market_key=market_for_stat(market_name, sport_l),
                            over_american_price=over_american,
                            under_american_price=under_american,
                            captured_at=captured_at,
                        )
                    )
                cursor = page.get("next") if isinstance(page, dict) else None
                if not cursor:
                    break

    return props


async def fetch_dabble(session: aiohttp.ClientSession, sport: str) -> list[Prop]:
    """Fetch Dabble US pick'em props from the public app board API.

    Prefer ``api.dabble.com`` (same feed the US Android/iOS app uses). Odds API
    ``dabble_us_dfs`` remains an optional fallback only.
    """
    enabled = os.getenv("DABBLE_ENABLED", "true").lower() in {"1", "true", "yes"}
    if not enabled:
        _record_feed_health(
            "dabble",
            status="disabled",
            source="direct",
            count=0,
            detail="DABBLE_ENABLED=false",
            sport=sport.upper(),
        )
        return []

    prop_sport = sport.upper()
    direct_error: str | None = None
    try:
        props = await fetch_dabble_direct(session, sport)
        if props:
            print(f"[Dabble] Got {len(props)} props from api.dabble.com for {prop_sport}")
            _record_feed_health(
                "dabble",
                status="ok",
                source="api.dabble.com",
                count=len(props),
                detail=None,
                sport=prop_sport,
            )
            return props
        direct_error = "empty_board"
        print(f"[Dabble] Direct board returned 0 props for {prop_sport}")
    except Exception as exc:  # noqa: BLE001
        direct_error = f"{type(exc).__name__}: {exc}"[:200]
        print(f"[Dabble] Direct board failed for {prop_sport}: {exc}")

    allow_odds_fallback = os.getenv("DABBLE_ODDS_API_FALLBACK", "false").lower() in {
        "1",
        "true",
        "yes",
    }
    if not allow_odds_fallback or not get_odds_api_key():
        _record_feed_health(
            "dabble",
            status="empty" if direct_error == "empty_board" else "error",
            source="api.dabble.com",
            count=0,
            detail=direct_error,
            sport=prop_sport,
        )
        return []

    try:
        props = await fetch_dfs_props_from_odds_api(session, sport, "dabble")
    except Exception as exc:  # noqa: BLE001
        print(f"[Dabble] Odds API DFS fallback failed for {prop_sport}: {exc}")
        _record_feed_health(
            "dabble",
            status="error",
            source="odds_api_dfs",
            count=0,
            detail=f"direct={direct_error}; odds={exc}"[:200],
            sport=prop_sport,
        )
        return []

    if props:
        print(f"[Dabble] Got {len(props)} props from Odds API fallback for {prop_sport}")
        _record_feed_health(
            "dabble",
            status="fallback",
            source="odds_api_dfs",
            count=len(props),
            detail=direct_error,
            sport=prop_sport,
        )
    else:
        _record_feed_health(
            "dabble",
            status="empty",
            source="odds_api_dfs",
            count=0,
            detail=f"direct={direct_error}; odds_empty",
            sport=prop_sport,
        )
    return props


async def fetch_chalkboard(session: aiohttp.ClientSession, sport: str) -> list[Prop]:
    """
    Fetch props from Chalkboard.
    
    Since you mentioned you already have Chalkboard working, you can add
    your implementation here. The structure should be similar to PrizePicks/Underdog.
    """
    # TODO: Add your Chalkboard implementation here
    # Return format should match other fetch functions:
    # return [Prop(id=..., player_name=..., team=..., sport=..., stat_type=..., platform="chalkboard", line=...)]
    return []


def _relay_props_for_sport(sport: str) -> tuple[list[Prop], str | None]:
    """Return a fresh Georgia-Mac PrizePicks/Underdog snapshot, if one exists."""
    run = store.latest_run("props_relay", sport.lower())
    if run is None:
        return [], None
    captured_at = datetime.fromisoformat(run["captured_at"])
    age = (datetime.now(timezone.utc) - captured_at).total_seconds()
    if age > BOARD_RELAY_MAX_AGE_MINUTES * 60:
        return [], run["captured_at"]
    props: list[Prop] = []
    for payload in run["payload"].get("props", []):
        try:
            props.append(Prop(**payload))
        except Exception:
            continue
    return props, run["captured_at"]


def _normalize_relay_props(raw_props: list[dict[str, Any]], sport: str) -> list[Prop]:
    allowed = {"prizepicks", "underdog"}
    sport_u = sport.upper()
    props: list[Prop] = []
    captured_at = datetime.now(timezone.utc).isoformat()
    for payload in raw_props[:5000]:
        try:
            prop = Prop(**payload)
        except Exception:
            continue
        if prop.platform not in allowed:
            continue
        if prop.sport.upper() != sport_u:
            prop.sport = sport_u
        if not prop.market_key:
            prop.market_key = market_for_stat(prop.stat_type, prop.sport)
        if not prop.captured_at:
            prop.captured_at = captured_at
        props.append(prop)
    return props


def ingest_board_relay(body: BoardRelayIngest) -> dict[str, Any]:
    """Store a Georgia-Mac PrizePicks/Underdog snapshot for the next paper scan."""
    sport = body.sport.strip().lower()
    allowed = set(PAPER_SPORTS) | set(ODDS_API_SPORTS) | set(MAIN_SPORTS)
    if sport not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"sport must be one of {sorted(allowed)}",
        )

    props: list[Prop] = []
    if body.prizepicks:
        props.extend(_parse_prizepicks_board(body.prizepicks, sport))
    if body.underdog:
        props.extend(_parse_underdog_board(body.underdog, sport))
    if body.props:
        props.extend(_normalize_relay_props(body.props, sport))

    by_id: dict[str, Prop] = {}
    for prop in props:
        by_id[prop.id] = prop
    props = list(by_id.values())
    captured_at = datetime.now(timezone.utc).isoformat()
    for prop in props:
        if not prop.market_key:
            prop.market_key = market_for_stat(prop.stat_type, prop.sport)
        if not prop.captured_at:
            prop.captured_at = captured_at

    metrics = {
        "prizepicks": sum(1 for prop in props if prop.platform == "prizepicks"),
        "underdog": sum(1 for prop in props if prop.platform == "underdog"),
        "count": len(props),
    }
    run_id = store.save_run(
        "props_relay",
        sport,
        "ok" if props else "empty",
        {
            "source": body.source,
            "props": [prop.model_dump() for prop in props],
        },
        metrics,
    )
    store.set_state(
        "board_relay:heartbeat",
        {
            "source": body.source,
            "sport": sport,
            "checked_at": captured_at,
            **metrics,
        },
    )
    for platform in ("prizepicks", "underdog"):
        count = int(metrics[platform])
        if not count:
            continue
        _record_feed_health(
            platform,
            status="ok",
            source="georgia_relay",
            count=count,
            sport=sport.upper(),
        )
    return {
        "success": True,
        "run_id": run_id,
        "sport": sport.upper(),
        "source": body.source,
        "captured_at": captured_at,
        **metrics,
    }


async def _fetch_pp_ud_with_relay(
    session: aiohttp.ClientSession,
    sport: str,
) -> list[Prop]:
    relay, captured_at = _relay_props_for_sport(sport)
    if relay:
        counts = {
            platform: sum(1 for prop in relay if prop.platform == platform)
            for platform in ("prizepicks", "underdog")
        }
        for platform, count in counts.items():
            if not count:
                continue
            _record_feed_health(
                platform,
                status="ok",
                source="georgia_relay",
                count=count,
                detail=f"relay_captured_at={captured_at}",
                sport=sport.upper(),
            )
        return relay
    pp, ud = await asyncio.gather(
        fetch_prizepicks(session, sport),
        fetch_underdog(session, sport),
    )
    return [*pp, *ud]


async def collect_props(
    session: aiohttp.ClientSession,
    sport: str,
    *,
    refresh: bool = False,
) -> tuple[list[Prop], bool]:
    """Canonical, single-flight prop collection used by every client."""
    cache_key = f"props_{sport.lower()}"
    if not refresh:
        cached, fresh = cache.get(cache_key)
        if cached is not None:
            return cached, fresh
        latest = store.latest_run("props", sport)
        if latest is not None:
            captured_at = datetime.fromisoformat(latest["captured_at"])
            max_age = int(os.getenv("PUBLIC_PROP_MAX_AGE_MINUTES", "60")) * 60
            if (datetime.now(timezone.utc) - captured_at).total_seconds() <= max_age:
                restored = [
                    Prop(**payload)
                    for payload in latest["payload"].get("props", [])
                ]
                cache.set(cache_key, restored)
                return restored, False
        return [], False

    async with refresh_locks[cache_key]:
        sports_to_fetch = MAIN_SPORTS if sport.lower() == "all" else [sport.lower()]
        tasks = []
        for current_sport in sports_to_fetch:
            tasks.extend(
                [
                    _fetch_pp_ud_with_relay(session, current_sport),
                    fetch_dabble(session, current_sport),
                    fetch_betr_picks(session, current_sport),
                    fetch_chalkboard(session, current_sport),
                ]
            )
        results = await asyncio.gather(*tasks)
        props = [prop for result in results for prop in result]
        captured_at = datetime.now(timezone.utc).isoformat()
        for prop in props:
            if not prop.market_key:
                prop.market_key = market_for_stat(prop.stat_type, prop.sport)
            if not prop.captured_at:
                prop.captured_at = captured_at
        cache.set(cache_key, props)
        store.save_run(
            "props",
            sport,
            "ok" if props else "empty",
            {"props": [prop.model_dump() for prop in props]},
            {
                "count": len(props),
                "platforms": {
                    platform: sum(1 for prop in props if prop.platform == platform)
                    for platform in sorted({prop.platform for prop in props})
                },
            },
        )
        return props, True

# =============================================================================
# SHARP ODDS FETCHER
# =============================================================================

# Preferred sharp books in order of priority
# Pinnacle is the sharpest (from EU region), then major US books
SHARP_BOOKS = [
    "pinnacle",      # Sharpest book in the world (EU region)
    "draftkings",    # Sharp US book
    "fanduel",       # Sharp US book
    "betmgm",        # Major US book
    "bovada",        # Good for player props
    "betonlineag",   # BetOnline - good prop coverage
    "caesars",       # Major US book
    "betrivers",     # US regional
    "lowvig",        # Low vig book
    "mybookieag",    # MyBookie
    "espnbet",       # ESPN Bet
    "hardrockbet",   # Hard Rock
    "betparx",       # betPARX
    "betus",         # BetUS
    "fliff",         # Fliff
]

# Market priority for EV (fetch these first to maximize matches)
MARKET_PRIORITY_BY_SPORT = {
    sport: markets for sport, markets in DFS_MARKETS_BY_SPORT.items()
}

# Reduce calls to keep EV endpoint responsive, but keep enough room for
# the high-volume DFS markets (MLB batters + a couple pitcher markets).
# Default regions=us (1 credit). us,us2,eu is 3 credits per event-market.
SHARP_EVENT_LIMIT = int(os.getenv("SHARP_EVENT_LIMIT", "6"))
SHARP_MARKET_LIMIT = int(os.getenv("SHARP_MARKET_LIMIT", "3"))
SHARP_ODDS_REGIONS = os.getenv("SHARP_ODDS_REGIONS", "us").strip() or "us"

async def fetch_sharp_odds(
    session: aiohttp.ClientSession,
    sport: str,
    market: str,
    event_ids: set[str] | None = None,
    commence_times: set[str] | None = None,
) -> list[dict]:
    """Fetch sportsbook prices for a market and relevant event IDs."""
    if not get_odds_api_key():
        return []
    
    sport_key = ODDS_API_SPORTS.get(sport.lower())
    if not sport_key:
        return []
    
    try:
        events: list[dict] = [
            {"id": event_id}
            for event_id in sorted(event_ids or set())
        ]
        events_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events"
        if commence_times or not events:
            status, payload = await _odds_api_get(session, events_url, timeout=15)
            if status != 200 or not isinstance(payload, list):
                return []
            if commence_times:
                target_times = []
                for value in commence_times:
                    try:
                        target_times.append(
                            datetime.fromisoformat(value.replace("Z", "+00:00"))
                        )
                    except ValueError:
                        continue
                matching_events = []
                for event in payload:
                    try:
                        event_time = datetime.fromisoformat(
                            event.get("commence_time", "").replace("Z", "+00:00")
                        )
                    except ValueError:
                        continue
                    if any(
                        abs((event_time - target).total_seconds()) <= 15 * 60
                        for target in target_times
                    ):
                        matching_events.append(event)
                known_ids = {event["id"] for event in events}
                events.extend(
                    event
                    for event in matching_events
                    if event.get("id") not in known_ids
                )
            elif not events:
                events = payload
        
        all_odds = []
        
        sem = asyncio.Semaphore(4)

        async def _fetch_event(event: dict) -> list[dict]:
            odds_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events/{event['id']}/odds"
            params = {
                "regions": SHARP_ODDS_REGIONS,
                "markets": market,
                "oddsFormat": "american",
                # Request sharp books - Pinnacle is sharpest, then US books
                "bookmakers": "pinnacle,draftkings,fanduel,betmgm,bovada,betonlineag,caesars,betrivers,lowvig,mybookieag",
            }

            async with sem:
                if api_key_manager.quota_exhausted():
                    return []
                status, data = await _odds_api_get(session, odds_url, params)
            if status in {401, 403, 429}:
                print(f"[Sharp Odds] Quota exhausted mid-scan ({status}); stopping event fetches")
                return []
            if status != 200 or not isinstance(data, dict):
                print(f"[Sharp Odds] Event {event['id']} returned status {status}")
                return []

            # Sort bookmakers by our preference order (Pinnacle first = sharpest)
            bookmakers = data.get("bookmakers", [])
            bookmakers.sort(key=lambda b: SHARP_BOOKS.index(b["key"]) if b["key"] in SHARP_BOOKS else 999)

            event_odds: list[dict] = []
            for bookmaker in bookmakers:
                for mkt in bookmaker.get("markets", []):
                    if mkt["key"] != market:
                        continue

                    # Group outcomes by player
                    player_outcomes = {}
                    for outcome in mkt.get("outcomes", []):
                        player = outcome.get("description", "")
                        if player not in player_outcomes:
                            player_outcomes[player] = {}

                        name = outcome.get("name", "").lower()
                        if "over" in name:
                            player_outcomes[player]["over"] = outcome
                        elif "under" in name:
                            player_outcomes[player]["under"] = outcome

                    for player, outcomes in player_outcomes.items():
                        if "over" in outcomes and "under" in outcomes:
                            # Determine if this is a sharp book
                            # Pinnacle is sharpest, then DK/FD
                            is_sharp = bookmaker["key"] in ["pinnacle", "draftkings", "fanduel", "lowvig"]

                            event_odds.append({
                                "player": player,
                                "line": outcomes["over"].get("point", 0),
                                "over_odds": outcomes["over"].get("price", -110),
                                "under_odds": outcomes["under"].get("price", -110),
                                "bookmaker": bookmaker["key"],
                                "market": market,
                                "is_sharp": is_sharp,
                                "event_id": str(event["id"]),
                                "commence_time": data.get("commence_time"),
                                "home_team": data.get("home_team"),
                                "away_team": data.get("away_team"),
                                "last_update": mkt.get("last_update"),
                            })

            return event_odds

        def _commence_sort_key(event: dict) -> datetime:
            raw = event.get("commence_time")
            if not raw:
                return datetime.max.replace(tzinfo=timezone.utc)
            try:
                parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                return datetime.max.replace(tzinfo=timezone.utc)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

        # Prefer soonest games when we have to truncate quota usage.
        events = sorted(events, key=_commence_sort_key)[:SHARP_EVENT_LIMIT]
        results = await asyncio.gather(*[_fetch_event(e) for e in events])
        for event_odds in results:
            all_odds.extend(event_odds)
        
        print(f"[Sharp Odds] Found {len(all_odds)} odds entries for {market} in {sport}")
        return all_odds
    except Exception as e:
        print(f"Odds API error: {e}")
        import traceback
        traceback.print_exc()
        return []

# =============================================================================
# CALCULATIONS
# =============================================================================

def calculate_no_vig(over_odds: int, under_odds: int) -> tuple[float, float]:
    """Calculate true probabilities by removing the vig."""
    def implied_prob(odds: int) -> float:
        if odds > 0:
            return 100 / (odds + 100)
        else:
            return abs(odds) / (abs(odds) + 100)
    
    over_implied = implied_prob(over_odds)
    under_implied = implied_prob(under_odds)
    total = over_implied + under_implied
    
    over_true = (over_implied / total) * 100
    under_true = (under_implied / total) * 100
    
    return over_true, under_true


BOOK_WEIGHTS = {
    "pinnacle": 3.0,
    "lowvig": 2.5,
    "draftkings": 2.0,
    "fanduel": 2.0,
    "betonlineag": 1.5,
    "bovada": 1.5,
}


def probability_to_american(probability: float) -> int:
    probability = min(max(probability / 100, 0.0001), 0.9999)
    if probability >= 0.5:
        return round(-100 * probability / (1 - probability))
    return round(100 * (1 - probability) / probability)


def calculate_entry_ev(
    probabilities: list[float],
    payouts: dict[int, float],
) -> dict[str, Any]:
    """Calculate payout-aware entry EV under an independence assumption.

    ``payouts`` maps the number of winning legs to total return multiplier,
    including returned stake. This supports power and flex payout tables
    without hardcoding platform offers that can change.
    """
    if not 2 <= len(probabilities) <= 8:
        raise ValueError("Entry must contain between 2 and 8 legs")
    if any(probability <= 0 or probability >= 100 for probability in probabilities):
        raise ValueError("Probabilities must be percentages strictly between 0 and 100")

    distribution = [1.0]
    for percentage in probabilities:
        probability = percentage / 100
        next_distribution = [0.0] * (len(distribution) + 1)
        for wins, current_probability in enumerate(distribution):
            next_distribution[wins] += current_probability * (1 - probability)
            next_distribution[wins + 1] += current_probability * probability
        distribution = next_distribution

    expected_return = sum(
        distribution[wins] * float(payouts.get(wins, 0))
        for wins in range(len(distribution))
    )
    return {
        "legs": len(probabilities),
        "expected_return_multiplier": round(expected_return, 4),
        "expected_roi_percentage": round((expected_return - 1) * 100, 2),
        "outcome_probabilities": {
            wins: round(probability * 100, 4)
            for wins, probability in enumerate(distribution)
        },
        "assumption": "independent_legs",
    }


def build_consensus(prop: Prop, odds_rows: list[dict]) -> dict[str, Any] | None:
    """Build a weighted exact-line consensus for one prop.

    Different sportsbook lines remain visible for comparison but are never
    used to infer the probability at the PrizePicks line.
    """
    player_rows = []
    for row in odds_rows:
        if (
            _is_odds_api_event_id(prop.event_id)
            and row.get("event_id")
            and row["event_id"] != prop.event_id
        ):
            continue
        if abs(float(row["line"]) - prop.line) > 0.001:
            continue
        player_rows.append(row)

    if not player_rows:
        return None

    weighted_over = 0.0
    weighted_under = 0.0
    total_weight = 0.0
    probabilities = []
    for row in player_rows:
        over_probability, under_probability = calculate_no_vig(
            row["over_odds"],
            row["under_odds"],
        )
        weight = BOOK_WEIGHTS.get(row["bookmaker"], 1.0)
        weighted_over += over_probability * weight
        weighted_under += under_probability * weight
        total_weight += weight
        probabilities.append(
            {
                "bookmaker": row["bookmaker"],
                "over_probability": round(over_probability, 2),
                "under_probability": round(under_probability, 2),
                "weight": weight,
            }
        )

    consensus_over = weighted_over / total_weight
    consensus_under = weighted_under / total_weight
    recommended = "OVER" if consensus_over > consensus_under else "UNDER"
    win_probability = max(consensus_over, consensus_under)
    supporting_probabilities = [
        item["over_probability"] if recommended == "OVER" else item["under_probability"]
        for item in probabilities
    ]
    dispersion = (
        max(supporting_probabilities) - min(supporting_probabilities)
        if len(supporting_probabilities) > 1
        else 0.0
    )
    confidence = "high" if len(player_rows) >= 3 and dispersion <= 3 else "medium" if len(player_rows) >= 2 else "low"

    return {
        "recommended_play": recommended,
        "win_probability": win_probability,
        "over_probability": consensus_over,
        "under_probability": consensus_under,
        "fair_odds": probability_to_american(win_probability),
        "book_count": len(player_rows),
        "dispersion": round(dispersion, 2),
        "confidence": confidence,
        "book_probabilities": probabilities,
        "exact_line_odds": player_rows,
    }


def match_player(name: str, candidates: list[str], threshold: int = 80) -> Optional[str]:
    """Fuzzy match a player name to a list of candidates."""
    def normalize(n: str) -> str:
        n = n.lower().strip()
        for suffix in [" jr.", " sr.", " iii", " ii", " iv"]:
            n = n.replace(suffix, "")
        return n
    
    name_norm = normalize(name)
    best_match = None
    best_score = 0
    
    for candidate in candidates:
        cand_norm = normalize(candidate)
        score = max(
            fuzz.ratio(name_norm, cand_norm),
            fuzz.partial_ratio(name_norm, cand_norm),
            fuzz.token_sort_ratio(name_norm, cand_norm),
        )
        if score > best_score and score >= threshold:
            best_score = score
            best_match = candidate
    
    return best_match


def get_best_slip_types(win_prob: float, platform: str) -> list[str]:
    """Get which slip types are +EV for a given win probability."""
    breakevens = BREAKEVEN.get(platform, BREAKEVEN["prizepicks"])
    result = []
    
    for slip_type, be in breakevens.items():
        if slip_type != "default" and win_prob >= be:
            result.append(slip_type)
    
    return result

# =============================================================================
# API ENDPOINTS
# =============================================================================

@app.get("/")
async def root():
    return {"message": "EV Dashboard API", "version": "1.0.0"}


@app.get("/api/sports")
async def list_sports():
    """Return sports supported for DFS + sharp matching."""
    return {
        "sports": [
            {
                "code": sport,
                "odds_api": ODDS_API_SPORTS.get(sport),
                "underdog": UD_SPORTS.get(sport),
                "dfs_markets": len(DFS_MARKETS_BY_SPORT.get(sport, [])),
                "in_all": sport in MAIN_SPORTS,
            }
            for sport in sorted(set(MAIN_SPORTS) | set(ODDS_API_SPORTS) | set(UD_SPORTS))
        ],
        "main": MAIN_SPORTS,
        "paper_default": PAPER_SPORTS,
    }


@app.get("/api/hermes/candidates", dependencies=[Depends(require_hermes_key)])
async def hermes_candidates(
    sport: str = Query("mlb"),
    platform: str = Query("all"),
    max_age_minutes: int = Query(15, ge=1, le=1440),
):
    """Return the latest durable candidate snapshot without spending API quota."""
    run = store.latest_run("ev", sport)
    if run is None:
        raise HTTPException(status_code=404, detail="No candidate snapshot available")

    captured_at = datetime.fromisoformat(run["captured_at"])
    age_seconds = (datetime.now(timezone.utc) - captured_at).total_seconds()
    if age_seconds > max_age_minutes * 60:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Candidate snapshot is stale",
                "captured_at": run["captured_at"],
                "age_seconds": round(age_seconds),
            },
        )

    payload = run["payload"]
    plays = payload.get("plays", [])
    if platform.lower() != "all":
        plays = [
            play
            for play in plays
            if play.get("prop", {}).get("platform") == platform.lower()
        ]
    return {
        "run_id": run["id"],
        "captured_at": run["captured_at"],
        "age_seconds": round(age_seconds, 1),
        "sport": sport.upper(),
        "count": len(plays),
        "plays": plays,
        "metrics": run["metrics"],
    }


@app.get("/api/hermes/runs", dependencies=[Depends(require_hermes_key)])
async def hermes_runs(limit: int = Query(25, ge=1, le=100)):
    """Return pipeline health history for Hermes monitoring."""
    return {"runs": store.recent_runs(limit)}


@app.post("/api/hermes/scan", dependencies=[Depends(require_hermes_key)])
async def hermes_scan(
    sport: str = Query("mlb"),
    platform: str = Query("all"),
    min_ev: float = Query(0),
    min_win: float = Query(54),
    min_books: int = Query(2, ge=1, le=5),
):
    """Run one explicit, quota-consuming scan for Hermes."""
    normalized_sport = sport.lower()
    if normalized_sport not in ODDS_API_SPORTS:
        raise HTTPException(
            status_code=422,
            detail=f"sport must be one of {sorted(ODDS_API_SPORTS)}; scan sports separately",
        )
    normalized_platform = platform.lower()
    if normalized_platform not in {"all", "prizepicks", "underdog", "dabble"}:
        raise HTTPException(
            status_code=422,
            detail="platform must be all, prizepicks, underdog, or dabble",
        )
    return await get_ev_plays(
        sport=normalized_sport,
        platform=None if normalized_platform == "all" else normalized_platform,
        min_ev=min_ev,
        min_win=min_win,
        min_books=min_books,
        refresh=True,
        x_admin_key=None,
        x_hermes_key=HERMES_API_KEY,
    )


@app.post("/api/hermes/boards", dependencies=[Depends(require_hermes_key)])
async def hermes_ingest_boards(body: BoardRelayIngest):
    """Accept PrizePicks/Underdog boards fetched from a Georgia residential IP."""
    return ingest_board_relay(body)


@app.post("/api/hermes/outcomes/{candidate_id}", dependencies=[Depends(require_hermes_key)])
async def hermes_record_outcome(candidate_id: str, update: OutcomeUpdate):
    """Record settlement and closing-line data for the learning loop."""
    allowed_statuses = {"open", "submitted", "settled", "void", "rejected"}
    if update.status not in allowed_statuses:
        raise HTTPException(status_code=422, detail=f"status must be one of {sorted(allowed_statuses)}")
    store.record_outcome(
        candidate_id,
        status=update.status,
        result=update.result,
        stake=update.stake,
        payout=update.payout,
        closing_line=update.closing_line,
        notes=update.notes,
    )
    return {"success": True, "candidate_id": candidate_id, "status": update.status}


async def _paper_slate_gate(
    session: aiohttp.ClientSession,
    sport: str,
) -> dict[str, Any]:
    sport_key = ODDS_API_SPORTS.get(sport)
    if not sport_key:
        raise HTTPException(status_code=422, detail=f"Unsupported sport: {sport}")
    events_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events"
    status, payload = await _odds_api_get(session, events_url, timeout=15)
    if status != 200 or not isinstance(payload, list):
        return {"due": False, "reason": "schedule_unavailable", "events": []}

    now = datetime.now(timezone.utc)
    horizon_minutes = max(60.0, PAPER_SCAN_HORIZON_HOURS * 60.0)
    eligible = []
    for event in payload:
        try:
            commence_time = datetime.fromisoformat(
                event.get("commence_time", "").replace("Z", "+00:00")
            )
        except ValueError:
            continue
        minutes_to_start = (commence_time - now).total_seconds() / 60
        if 5 < minutes_to_start <= horizon_minutes:
            eligible.append(
                {
                    "id": event.get("id"),
                    "commence_time": event.get("commence_time"),
                    "home_team": event.get("home_team"),
                    "away_team": event.get("away_team"),
                    "minutes_to_start": round(minutes_to_start, 1),
                }
            )
    if not eligible:
        return {
            "due": False,
            "reason": "no_events_within_scan_horizon",
            "events": [],
            "horizon_hours": PAPER_SCAN_HORIZON_HOURS,
        }

    nearest_minutes = min(event["minutes_to_start"] for event in eligible)
    # Same-day boards (MLB evening / MNF) must scan often enough to place.
    # The old >6h => 3h cadence left afternoon windows idle for hours.
    if nearest_minutes <= 30:
        interval_seconds = 300
    elif nearest_minutes <= 120:
        interval_seconds = 900
    elif nearest_minutes <= 360:
        interval_seconds = 1800
    elif nearest_minutes <= 720:
        interval_seconds = 1800
    else:
        interval_seconds = 10800
    state = store.get_state(f"paper_scan:{sport}") or {}
    last_scan_value = state.get("last_scan_at")
    seconds_since_scan = None
    if last_scan_value:
        try:
            last_scan = datetime.fromisoformat(last_scan_value)
            seconds_since_scan = (now - last_scan).total_seconds()
        except ValueError:
            pass
    due = seconds_since_scan is None or seconds_since_scan >= interval_seconds
    return {
        "due": due,
        "reason": None if due else "cadence_not_due",
        "events": eligible,
        "interval_seconds": interval_seconds,
        "seconds_since_scan": round(seconds_since_scan, 1) if seconds_since_scan is not None else None,
        "nearest_minutes": nearest_minutes,
        "horizon_hours": PAPER_SCAN_HORIZON_HOURS,
    }


def _paper_scheduler_status() -> dict[str, Any]:
    if paper_scheduler is None:
        return {
            "enabled": PAPER_SCHEDULER_ENABLED,
            "running": False,
            "message": "scheduler_not_started",
        }
    return paper_scheduler.status()


async def _maybe_ops_alert(
    message_key: str,
    title: str,
    body: str,
    *,
    cooldown_hours: float | None = None,
    color: int = 0xF59E0B,
) -> bool:
    """Send an ops Discord alert at most once per cooldown window."""
    hours = OPS_ALERT_COOLDOWN_HOURS if cooldown_hours is None else cooldown_hours
    state_key = f"ops_alert:{message_key}"
    prior = store.get_state(state_key) or {}
    now = datetime.now(timezone.utc)
    if not should_send_alert(prior, now=now, cooldown_hours=hours):
        return False
    async with aiohttp.ClientSession() as session:
        await deliver_ops_alert(session, title, body, color=color)
    store.set_state(
        state_key,
        {
            "date": now.date().isoformat(),
            "sent_at": now.isoformat(),
            "title": title,
            "cooldown_hours": hours,
        },
    )
    return True


def _record_feed_health(
    platform: str,
    *,
    status: str,
    source: str,
    count: int = 0,
    detail: str | None = None,
    sport: str | None = None,
) -> dict[str, Any]:
    payload = {
        "platform": platform,
        "status": status,
        "source": source,
        "count": count,
        "detail": detail,
        "sport": sport,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    store.set_state(f"feed_health:{platform}", payload)
    return payload


def _feed_health_snapshot() -> dict[str, Any]:
    return {
        platform: store.get_state(f"feed_health:{platform}") or {"status": "unknown"}
        for platform in ("underdog", "prizepicks", "dabble")
    }


def _board_relay_snapshot() -> dict[str, Any]:
    sports = PAPER_SPORTS or ["mlb", "nfl", "ncaaf"]
    snapshot: dict[str, Any] = {
        "max_age_minutes": BOARD_RELAY_MAX_AGE_MINUTES,
        "heartbeat": store.get_state("board_relay:heartbeat"),
        "sports": {},
    }
    now = datetime.now(timezone.utc)
    for sport in sports:
        run = store.latest_run("props_relay", sport)
        if run is None:
            snapshot["sports"][sport] = {"status": "missing"}
            continue
        captured_at = datetime.fromisoformat(run["captured_at"])
        age = (now - captured_at).total_seconds()
        metrics = run.get("metrics") or {}
        snapshot["sports"][sport] = {
            "status": "fresh" if age <= BOARD_RELAY_MAX_AGE_MINUTES * 60 else "stale",
            "captured_at": run["captured_at"],
            "age_seconds": round(age),
            "prizepicks": metrics.get("prizepicks", 0),
            "underdog": metrics.get("underdog", 0),
            "source": (run.get("payload") or {}).get("source"),
        }
    return snapshot


def _newest_paper_created_at() -> str | None:
    entries = store.list_paper_entries(1)
    if not entries:
        return None
    return entries[0].get("created_at")


async def _alert_paper_dry_spell() -> None:
    newest = _newest_paper_created_at()
    prior = store.get_state("ops_alert:paper_dry_spell") or {}
    should_alert, elapsed = dry_spell_should_alert(
        last_entry_created_at=newest,
        dry_spell_hours=PAPER_DRY_SPELL_HOURS,
        prior_alert=prior,
        cooldown_hours=PAPER_DRY_SPELL_ALERT_COOLDOWN_HOURS,
    )
    if not should_alert:
        return
    if elapsed is None:
        body = (
            "No paper slips exist in the ledger yet, or created_at is missing. "
            "Check feed health and filters."
        )
    else:
        body = (
            f"No new paper slips for **{elapsed:.1f}h** "
            f"(threshold {PAPER_DRY_SPELL_HOURS:.0f}h).\n"
            f"Last slip created_at: `{newest}`\n"
            f"Feeds: `{json.dumps(_feed_health_snapshot(), default=str)[:700]}`"
        )
    await _maybe_ops_alert(
        "paper_dry_spell",
        "Paper dry spell — no new slips",
        body,
        cooldown_hours=PAPER_DRY_SPELL_ALERT_COOLDOWN_HOURS,
        color=0xEF4444,
    )


async def _alert_scheduler_cycle(result: dict[str, Any]) -> None:
    """Post-cycle health alerts so feed/outage issues can't stay silent."""
    for tick in result.get("ticks") or []:
        if tick.get("status") != "error":
            continue
        sport = str(tick.get("sport") or "unknown").upper()
        await _maybe_ops_alert(
            f"scheduler_tick_error:{sport.lower()}",
            f"Paper scheduler error · {sport}",
            str(tick.get("message") or "unknown error")[:500],
            color=0xEF4444,
        )

    feed = _feed_health_snapshot()
    underdog = feed.get("underdog") or {}
    if underdog.get("status") in {"fallback", "error", "empty"}:
        await _maybe_ops_alert(
            "feed_underdog_degraded",
            "Underdog feed degraded",
            (
                f"status=`{underdog.get('status')}` source=`{underdog.get('source')}` "
                f"count={underdog.get('count')} detail=`{underdog.get('detail')}` "
                f"sport=`{underdog.get('sport')}` checked=`{underdog.get('checked_at')}`"
            ),
            color=0xEF4444,
        )
    prizepicks = feed.get("prizepicks") or {}
    if prizepicks.get("status") in {"error", "empty"}:
        await _maybe_ops_alert(
            "feed_prizepicks_empty",
            "PrizePicks feed empty/error",
            (
                f"status=`{prizepicks.get('status')}` source=`{prizepicks.get('source')}` "
                f"count={prizepicks.get('count')} detail=`{prizepicks.get('detail')}` "
                f"checked=`{prizepicks.get('checked_at')}`"
            ),
        )

    await _alert_paper_dry_spell()

    # Run the tennis both-overs correlation lane (DFS-board-only, no Odds API cost)
    if PAPER_TENNIS_BOTH_OVERS_ENABLED:
        try:
            tennis_result = await run_tennis_both_overs_tick()
            result["tennis_both_overs"] = tennis_result
        except Exception as exc:  # noqa: BLE001
            print(f"[TennisBothOvers] scheduler cycle error: {exc}")


async def _alert_scan_board_health(
    *,
    sport: str,
    plays: list[dict[str, Any]],
    scan_error: str | None,
) -> None:
    if scan_error:
        await _maybe_ops_alert(
            f"scan_error:{sport}",
            f"Paper scan error · {sport.upper()}",
            scan_error[:500],
            color=0xEF4444,
        )
        return

    counts = platform_play_counts(plays)
    underdog_count = int(counts.get("underdog") or 0)
    prizepicks_count = int(counts.get("prizepicks") or 0)
    if underdog_count == 0 and prizepicks_count == 0:
        await _maybe_ops_alert(
            f"empty_board:{sport}",
            f"Empty DFS board during scan · {sport.upper()}",
            (
                "Paid scan ran with games in the 6h window but returned **0** "
                "Underdog and PrizePicks candidates. Likely a feed outage or matching failure.\n"
                f"Feed health: `{json.dumps(_feed_health_snapshot(), default=str)[:700]}`"
            ),
            color=0xEF4444,
        )
    elif underdog_count == 0:
        await _maybe_ops_alert(
            f"empty_underdog:{sport}",
            f"No Underdog candidates · {sport.upper()}",
            (
                f"Scan produced {prizepicks_count} PrizePicks play(s) but **0** Underdog. "
                "Check Underdog direct/v1 feed health."
            ),
        )
    elif prizepicks_count == 0:
        await _maybe_ops_alert(
            f"empty_prizepicks:{sport}",
            f"No PrizePicks candidates · {sport.upper()}",
            (
                f"Scan produced {underdog_count} Underdog play(s) but **0** PrizePicks. "
                "Check PrizePicks partner-api / Odds API fallback feed health."
            ),
        )


def _paper_open_horizon() -> dict[str, int]:
    return store.count_open_entries_by_horizon(PAPER_POLICY.near_lock_hours)


def _paper_scan_budget() -> dict[str, Any]:
    today = datetime.now(timezone.utc).date().isoformat()
    budget = store.get_state("paper_scan_budget") or {}
    scans_today = int(budget.get("count", 0)) if budget.get("date") == today else 0
    remaining = max(0, PAPER_DAILY_SCAN_CAP - scans_today)
    return {
        "date": today,
        "scans_today": scans_today,
        "scan_cap": PAPER_DAILY_SCAN_CAP,
        "remaining_scans": remaining,
        "cap_reached": scans_today >= PAPER_DAILY_SCAN_CAP,
        "near_lock_reserve": PAPER_NEAR_LOCK_SCAN_RESERVE,
        "sport_daily_cap": PAPER_SPORT_DAILY_SCAN_CAP,
    }


def _sport_scan_count(sport: str, today: str) -> int:
    state = store.get_state(f"paper_scan_budget:{sport.lower()}") or {}
    return int(state.get("count", 0)) if state.get("date") == today else 0


def _increment_scan_budget(sport: str, *, today: str, scans_today: int) -> int:
    next_count = scans_today + 1
    store.set_state(
        "paper_scan_budget",
        {"date": today, "count": next_count},
    )
    sport_key = sport.lower()
    sport_count = _sport_scan_count(sport_key, today)
    store.set_state(
        f"paper_scan_budget:{sport_key}",
        {"date": today, "count": sport_count + 1},
    )
    return next_count


def reset_paper_scan_budget(*, reason: str) -> dict[str, Any]:
    """Clear today's paper scan counters so EV scans can resume."""
    today = datetime.now(timezone.utc).date().isoformat()
    previous = store.get_state("paper_scan_budget") or {}
    store.set_state(
        "paper_scan_budget",
        {
            "date": today,
            "count": 0,
            "reset_reason": reason,
            "reset_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    for sport in PAPER_SPORTS:
        store.set_state(
            f"paper_scan_budget:{sport}",
            {"date": today, "count": 0, "reset_reason": reason},
        )
    return {
        "reset": True,
        "reason": reason,
        "previous": previous,
        "budget": _paper_scan_budget(),
    }


def _maybe_reset_scan_budget_on_boot() -> dict[str, Any] | None:
    applied = store.get_state("paper_scan_budget_reset_applied") or {}
    token = PAPER_SCAN_BUDGET_RESET_TOKEN
    if not token or applied.get("token") == token:
        return None
    result = reset_paper_scan_budget(reason=f"boot_token:{token}")
    # Force sports due immediately after deploy so same-day boards are not stuck
    # behind an old 3h cadence timestamp.
    for sport in PAPER_SPORTS:
        store.set_state(
            f"paper_scan:{sport}",
            {
                "last_scan_at": None,
                "candidate_count": 0,
                "reset_reason": f"boot_token:{token}",
            },
        )
    store.set_state(
        "paper_scan_budget_reset_applied",
        {
            "token": token,
            "applied_at": datetime.now(timezone.utc).isoformat(),
            "previous_count": (result.get("previous") or {}).get("count"),
            "cleared_sport_cadence": list(PAPER_SPORTS),
        },
    )
    print(
        f"[PaperScheduler] reset scan budget+cadence via token={token} "
        f"previous_count={(result.get('previous') or {}).get('count')}"
    )
    return result


def _paper_capacity_payload() -> dict[str, Any]:
    summary = store.paper_summary(PAPER_POLICY.starting_bankroll)
    horizon = _paper_open_horizon()
    capacity = compute_paper_capacity(
        PAPER_POLICY,
        daily_staked=summary["daily_staked"],
        daily_profit=summary["daily_profit"],
        open_near=horizon["near"],
        open_far=horizon["far"],
    )
    scan_budget = _paper_scan_budget()
    scan_blocked = (not capacity["can_scan"]) or scan_budget["cap_reached"]
    block_reason = (
        "daily_scan_cap_reached"
        if scan_budget["cap_reached"]
        else capacity["reason"]
    )
    return {
        "open_entries": summary["open_entries"],
        "open_near": horizon["near"],
        "open_far": horizon["far"],
        "max_open_entries": PAPER_POLICY.max_open_entries,
        "max_far_open_entries": PAPER_POLICY.max_far_open_entries,
        "near_lock_hours": PAPER_POLICY.near_lock_hours,
        "blocked": not capacity["can_create"],
        "scan_blocked": scan_blocked,
        "block_reason": block_reason if scan_blocked or not capacity["can_create"] else None,
        "daily_staked": summary["daily_staked"],
        "daily_stake_cap": PAPER_POLICY.daily_stake_cap,
        "daily_cap_blocked": summary["daily_staked"] >= PAPER_POLICY.daily_stake_cap,
        "daily_scan_cap_blocked": scan_budget["cap_reached"],
        "stake_slots_remaining": capacity["stake_slots"],
        "near_slots_remaining": capacity["near_slots"],
        "far_slots_remaining": capacity["far_slots"],
    }


def _effective_execution_mode() -> str:
    if EXECUTION_MODE == "live" and LIVE_EXECUTION_ENABLED:
        return "live"
    return "paper"


def _entry_policy_for_mode(execution_mode: str) -> PaperPolicy:
    return LIVE_ENTRY_POLICY if execution_mode == "live" else PAPER_POLICY


def _prepare_created_entry(entry: dict[str, Any]) -> dict[str, Any]:
    prepared = dict(entry)
    if _effective_execution_mode() == "live":
        if LIVE_EXCELLENT_ONLY and prepared.get("tier") != "excellent":
            return prepared
        prepared["stake"] = LIVE_STAKE
        prepared["potential_payout"] = round(
            LIVE_STAKE * float(prepared.get("payout_multiplier") or 3), 2
        )
        prepared["execution_shadow"] = EXECUTION_SHADOW_MODE
        prepared["execution_mode"] = "live"
    else:
        prepared["execution_mode"] = "paper"
    prepared["paper_version"] = _paper_version_for_created_at(prepared.get("created_at"))
    return prepared


def _paper_version_for_created_at(created_at: str | None) -> str:
    created = str(created_at or "")[:10]
    if created and created >= PAPER_V3_START[:10]:
        return "v3"
    if created and created >= PAPER_V2_START[:10]:
        return "v2"
    return "v1"


async def run_paper_delivery() -> dict[str, Any]:
    pending = store.list_pending_delivery()
    sent = 0
    failed = 0
    async with aiohttp.ClientSession() as session:
        for entry in pending:
            result = await deliver_paper_entry(session, entry)
            store.mark_delivery(
                entry["id"],
                status=result["status"],
                error=result.get("error"),
            )
            if result["success"]:
                sent += 1
            else:
                failed += 1
    return {"pending": len(pending), "sent": sent, "failed": failed}


async def run_paper_settlement() -> dict[str, Any]:
    store.freeze_closing_lines_past_lock()
    settled = 0
    voided = 0
    pending = 0
    async with aiohttp.ClientSession() as session:
        actions = await settle_open_entries(session, store.list_open_paper_entries())
    for action in actions:
        if action.get("status") == "settled":
            if store.apply_settlement(
                action["entry_id"],
                result=action["result"],
                payout=action["payout"],
                legs=action.get("legs"),
                provenance=action.get("provenance"),
            ):
                settled += 1
        else:
            pending += 1

    void_actions = void_stale_open_entries(store.list_open_paper_entries())
    for action in void_actions:
        if store.apply_settlement(
            action["entry_id"],
            result=action["result"],
            payout=action["payout"],
            provenance=action.get("provenance"),
        ):
            voided += 1
            settled += 1

    regraded = 0
    timeout_voids = [
        {**entry, "status": "open"}
        for entry in store.list_paper_entries(200)
        if entry.get("status") == "settled"
        and entry.get("result") == "void"
        and entry.get("settlement_provenance") in TIMEOUT_VOID_PROVENANCES
    ]
    if timeout_voids:
        async with aiohttp.ClientSession() as session:
            regrade_actions = await settle_open_entries(session, timeout_voids)
        for action in regrade_actions:
            if action.get("status") != "settled" or action.get("result") == "void":
                continue
            if store.apply_settlement(
                action["entry_id"],
                result=action["result"],
                payout=action["payout"],
                legs=action.get("legs"),
                provenance=action.get("provenance"),
                overwrite=True,
            ):
                regraded += 1
                settled += 1
    return {
        "settled": settled,
        "voided": voided,
        "regraded": regraded,
        "pending": pending,
        "actions": len(void_actions) + len(actions) + (len(timeout_voids) if timeout_voids else 0),
    }


async def run_paper_tick(sport: str) -> dict[str, Any]:
    """Quota-gated paper scan used by Hermes and the Railway scheduler."""
    normalized_sport = sport.lower()
    if normalized_sport not in ODDS_API_SPORTS:
        raise HTTPException(
            status_code=422,
            detail=f"sport must be one of {sorted(ODDS_API_SPORTS)}",
        )
    if not odds_api_enabled():
        latest = {
            "status": "waiting",
            "sport": normalized_sport.upper(),
            "message": "odds_api_disabled",
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
        store.set_state("paper_latest", latest)
        return {**latest, "created_entries": [], "created_count": 0}

    async with refresh_locks[f"paper_tick:{normalized_sport}"]:
        if api_key_manager.reprobe_due():
            async with aiohttp.ClientSession() as session:
                await reprobe_exhausted_odds_keys(session)
        if api_key_manager.quota_exhausted():
            latest = {
                "status": "waiting",
                "sport": normalized_sport.upper(),
                "message": "odds_quota_exhausted",
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "odds_quota": api_key_manager.get_status(),
            }
            store.set_state("paper_latest", latest)
            await _maybe_ops_alert(
                "odds_quota_exhausted",
                "Odds API quota exhausted",
                (
                    "All loaded Odds API keys are empty. Paper scans are paused so a "
                    "freshly-reset key is not burned in one heartbeat. "
                    f"disabled=`{api_key_manager.get_status().get('disabled_keys')}`"
                ),
            )
            return {**latest, "created_entries": [], "created_count": 0}

        async with aiohttp.ClientSession() as session:
            gate = await _paper_slate_gate(session, normalized_sport)
        if not gate["due"]:
            latest = {
                "status": "waiting",
                "sport": normalized_sport.upper(),
                "message": gate["reason"],
                "gate": gate,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            store.set_state("paper_latest", latest)
            return {**latest, "created_entries": [], "created_count": 0}

        today = datetime.now(timezone.utc).date().isoformat()
        budget_state = store.get_state("paper_scan_budget") or {}
        scans_today = (
            int(budget_state.get("count", 0))
            if budget_state.get("date") == today
            else 0
        )
        if scans_today >= PAPER_DAILY_SCAN_CAP:
            latest = {
                "status": "waiting",
                "sport": normalized_sport.upper(),
                "message": "daily_scan_cap_reached",
                "scan_cap": PAPER_DAILY_SCAN_CAP,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            store.set_state("paper_latest", latest)
            await _maybe_ops_alert(
                "daily_scan_cap",
                "Daily scan cap reached",
                f"Used {scans_today}/{PAPER_DAILY_SCAN_CAP} paid scans today. "
                "No further quota-consuming scans until UTC midnight.",
            )
            return {**latest, "created_entries": [], "created_count": 0}

        sport_scans_today = _sport_scan_count(normalized_sport, today)
        if sport_scans_today >= PAPER_SPORT_DAILY_SCAN_CAP:
            latest = {
                "status": "waiting",
                "sport": normalized_sport.upper(),
                "message": "sport_daily_scan_cap_reached",
                "sport_scans_today": sport_scans_today,
                "sport_scan_cap": PAPER_SPORT_DAILY_SCAN_CAP,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            store.set_state("paper_latest", latest)
            return {**latest, "created_entries": [], "created_count": 0}

        remaining_scans = PAPER_DAILY_SCAN_CAP - scans_today
        nearest_minutes = float(gate.get("nearest_minutes") or 0)
        if (
            remaining_scans <= PAPER_NEAR_LOCK_SCAN_RESERVE
            and nearest_minutes > 120
        ):
            latest = {
                "status": "waiting",
                "sport": normalized_sport.upper(),
                "message": "scan_reserve_for_near_lock",
                "remaining_scans": remaining_scans,
                "near_lock_reserve": PAPER_NEAR_LOCK_SCAN_RESERVE,
                "gate": gate,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            store.set_state("paper_latest", latest)
            return {**latest, "created_entries": [], "created_count": 0}

        summary = store.paper_summary(PAPER_POLICY.starting_bankroll)
        horizon = _paper_open_horizon()
        capacity = compute_paper_capacity(
            PAPER_POLICY,
            daily_staked=summary["daily_staked"],
            daily_profit=summary["daily_profit"],
            open_near=horizon["near"],
            open_far=horizon["far"],
        )
        if not capacity["can_scan"]:
            latest = {
                "status": "waiting",
                "sport": normalized_sport.upper(),
                "message": capacity["reason"],
                "capacity": capacity,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            store.set_state("paper_latest", latest)
            if capacity["reason"] == "daily_stake_cap_reached":
                await _maybe_ops_alert(
                    "daily_stake_cap",
                    "Paper daily stake cap reached",
                    f"${summary['daily_staked']:.0f}/${PAPER_POLICY.daily_stake_cap:.0f} staked today. "
                    "Skipping paid scans until UTC midnight.",
                )
            elif capacity["reason"] in {
                "max_near_open_entries_reached",
                "max_open_entries_reached",
            }:
                await _maybe_ops_alert(
                    "max_near_open_entries",
                    "Paper near-term slots full",
                    f"{horizon['near']}/{PAPER_POLICY.max_open_entries} near locks (≤{PAPER_POLICY.near_lock_hours:.0f}h). "
                    f"{horizon['far']}/{PAPER_POLICY.max_far_open_entries} far slots used. "
                    "Skipping paid scans to save Odds API quota.",
                )
            return {**latest, "created_entries": [], "created_count": 0}

        if api_key_manager.quota_exhausted():
            latest = {
                "status": "waiting",
                "sport": normalized_sport.upper(),
                "message": "odds_quota_exhausted",
                "gate": gate,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "odds_quota": api_key_manager.get_status(),
            }
            store.set_state("paper_latest", latest)
            return {**latest, "created_entries": [], "created_count": 0}

        scan = await hermes_scan(
            sport=normalized_sport,
            platform="all",
            min_ev=0,
            min_win=_entry_policy_for_mode(_effective_execution_mode()).lowest_leg_floor(),
            min_books=_entry_policy_for_mode(_effective_execution_mode()).min_leg_books,
        )
        plays = scan.get("plays", [])
        scan_error = None
        if isinstance(scan.get("error"), str):
            scan_error = scan["error"]
        elif scan.get("detail"):
            scan_error = str(scan.get("detail"))[:500]
        if not plays:
            await _maybe_ops_alert(
                f"zero_candidates:{normalized_sport}",
                f"Scan priced 0 candidates · {normalized_sport.upper()}",
                (
                    "DFS boards are open but EV matching returned **0** plays. "
                    "Usually Odds API quota/429 or no exact-line sharp matches.\n"
                    f"error=`{scan_error or 'none'}`\n"
                    f"Feed health: `{json.dumps(_feed_health_snapshot(), default=str)[:700]}`"
                ),
                color=0xEF4444,
            )
        await _alert_scan_board_health(
            sport=normalized_sport,
            plays=plays,
            scan_error=scan_error,
        )
        store.record_candidate_observations(plays)
        updated_closing_lines = store.update_open_entry_closing_lines(plays)
        store.freeze_closing_lines_past_lock()
        horizon = _paper_open_horizon()
        execution_mode = _effective_execution_mode()
        entry_policy = _entry_policy_for_mode(execution_mode)
        build = build_paper_entries(
            plays,
            stability_for=store.candidate_stability,
            policy=entry_policy,
            daily_staked=summary["daily_staked"],
            daily_profit=summary["daily_profit"],
            open_near=horizon["near"],
            open_far=horizon["far"],
            reserved_player_names=player_names_from_entries(store.list_open_paper_entries()),
        )
        created_entries = []
        for entry in build["entries"]:
            prepared = _prepare_created_entry(entry)
            if execution_mode == "live" and LIVE_EXCELLENT_ONLY and prepared.get("tier") != "excellent":
                continue
            if store.create_paper_entry(
                prepared,
                execution_mode=execution_mode,
                execution_status="pending" if execution_mode == "live" else "skipped",
            ):
                created_entries.append(prepared)

        reason = build.get("reason")
        if reason == "max_open_entries_reached":
            await _maybe_ops_alert(
                "max_open_entries",
                "Paper open-entry cap reached",
                f"{horizon['near']}/{PAPER_POLICY.max_open_entries} near · "
                f"{horizon['far']}/{PAPER_POLICY.max_far_open_entries} far open slips.",
            )
        elif reason == "max_near_open_entries_reached":
            await _maybe_ops_alert(
                "max_near_open_entries",
                "Paper near-term slots full",
                f"{horizon['near']}/{PAPER_POLICY.max_open_entries} near locks filled.",
            )
        elif reason == "daily_stake_cap_reached":
            await _maybe_ops_alert(
                "daily_stake_cap",
                "Paper daily stake cap reached",
                f"${summary['daily_staked']:.0f}/${PAPER_POLICY.daily_stake_cap:.0f} staked today. "
                "New slips resume after UTC midnight or raise PAPER_DAILY_STAKE_CAP.",
            )
        elif reason == "risk_capacity_reached":
            await _maybe_ops_alert(
                "risk_capacity",
                "Paper risk capacity reached",
                f"{summary['open_entries']}/{PAPER_POLICY.max_open_entries} open · "
                f"${summary['daily_staked']:.0f}/${PAPER_POLICY.daily_stake_cap:.0f} staked today.",
            )

        if created_entries:
            if execution_mode == "live":
                async with aiohttp.ClientSession() as session:
                    for entry in created_entries:
                        await deliver_live_status(
                            session,
                            entry,
                            status_label="LIVE — SUBMITTING",
                            extra="Queued for Hermes Playwright executor.",
                        )
            else:
                await run_paper_delivery()

        checked_at = datetime.now(timezone.utc).isoformat()
        next_scans_today = _increment_scan_budget(
            normalized_sport,
            today=today,
            scans_today=scans_today,
        )
        store.set_state(
            f"paper_scan:{normalized_sport}",
            {
                "last_scan_at": checked_at,
                "candidate_count": len(plays),
                "next_interval_seconds": gate.get("interval_seconds"),
            },
        )
        latest = {
            "status": "created" if created_entries else "watching",
            "sport": normalized_sport.upper(),
            "message": build["reason"],
            "candidate_count": len(plays),
            "watch_count": build["watch_count"],
            "created_count": len(created_entries),
            "updated_closing_lines": updated_closing_lines,
            "gate": gate,
            "checked_at": checked_at,
            "scans_today": next_scans_today,
            "scan_cap": PAPER_DAILY_SCAN_CAP,
        }
        store.set_state("paper_latest", latest)
        return {**latest, "created_entries": created_entries}


# ---------------------------------------------------------------------------
# Tennis both-overs correlation lane (DFS-board-only, no Odds API cost)
# ---------------------------------------------------------------------------

async def run_tennis_both_overs_tick() -> dict[str, Any]:
    """Fetch tennis Games Won props from DFS boards and build correlation slips.

    This is a separate strategy lane from V3 EV — no Odds API quota consumed,
    no min_leg_win / consensus gate.  Tagged strategy=tennis_both_overs_games.
    """
    if not PAPER_TENNIS_BOTH_OVERS_ENABLED:
        return {
            "status": "disabled",
            "message": "PAPER_TENNIS_BOTH_OVERS_ENABLED is false",
            "created_count": 0,
        }

    now = datetime.now(timezone.utc)
    today = now.date().isoformat()

    state = store.get_state("tennis_both_overs_latest") or {}
    last_scan = state.get("last_scan_at")
    if last_scan:
        try:
            elapsed = (now - datetime.fromisoformat(last_scan)).total_seconds()
            if elapsed < 300:
                return {
                    "status": "waiting",
                    "message": "cadence_not_due",
                    "seconds_since_scan": round(elapsed, 1),
                    "created_count": 0,
                }
        except ValueError:
            pass

    props_raw: list[Any] = []
    async with aiohttp.ClientSession() as session:
        for fetcher, sport_arg in [
            (fetch_prizepicks, "tennis"),
            (fetch_underdog, "tennis"),
            (fetch_dabble, "tennis"),
        ]:
            try:
                result = await fetcher(session, sport_arg)
                props_raw.extend(result)
            except Exception as exc:  # noqa: BLE001
                print(f"[TennisBothOvers] {fetcher.__name__} error: {exc}")

    prop_dicts = [p.model_dump() if hasattr(p, "model_dump") else dict(p) for p in props_raw]

    daily_state = store.get_state("tennis_both_overs_daily") or {}
    daily_placed = int(daily_state.get("count", 0)) if daily_state.get("date") == today else 0

    build = build_tennis_both_overs_entries(
        prop_dicts,
        policy=TENNIS_BOTH_OVERS_POLICY,
        daily_placed=daily_placed,
        now=now,
    )

    created_entries = []
    for entry in build["entries"]:
        if store.create_paper_entry(entry, execution_mode="paper"):
            created_entries.append(entry)

    new_daily = daily_placed + len(created_entries)
    store.set_state("tennis_both_overs_daily", {"date": today, "count": new_daily})

    checked_at = now.isoformat()
    store.set_state(
        "tennis_both_overs_latest",
        {
            "status": "created" if created_entries else "watching",
            "last_scan_at": checked_at,
            "board_props": len(prop_dicts),
            "games_won_props": build["games_won_props"],
            "match_groups": build["match_groups"],
            "created_count": len(created_entries),
            "skipped_reasons": build["skipped_reasons"],
            "daily_placed": new_daily,
            "checked_at": checked_at,
        },
    )
    return {
        "status": "created" if created_entries else "watching",
        "created_count": len(created_entries),
        "created_entries": created_entries,
        "board_props": len(prop_dicts),
        "games_won_props": build["games_won_props"],
        "match_groups": build["match_groups"],
        "skipped_reasons": build["skipped_reasons"],
    }


@app.get("/api/paper")
async def paper_dashboard(limit: int = Query(100, ge=1, le=500)):
    """Public, read-only paper portfolio used by the live dashboard."""
    store.backfill_closing_lines_from_observations()
    scan_budget = _paper_scan_budget()
    v2_since = PAPER_V2_START[:10]
    v3_since = PAPER_V3_START[:10]
    entries = []
    for entry in store.list_paper_entries(limit):
        tagged = dict(entry)
        tagged["paper_version"] = (
            entry.get("paper_version")
            or _paper_version_for_created_at(entry.get("created_at"))
        )
        entries.append(tagged)
    return {
        "mode": "paper",
        "summary": store.paper_summary(PAPER_POLICY.starting_bankroll),
        "v2_summary": store.paper_summary_since(
            PAPER_POLICY.starting_bankroll,
            since=PAPER_V2_START,
        ),
        "v2_start": v2_since,
        "v3_summary": store.paper_summary_since(
            PAPER_POLICY.starting_bankroll,
            since=PAPER_V3_START,
        ),
        "v3_start": v3_since,
        "entries": entries,
        "automation": store.get_state("paper_latest") or {
            "status": "waiting",
            "message": "Paper automation has not run yet",
        },
        "scheduler": _paper_scheduler_status(),
        "quota": {
            "scans_today": scan_budget["scans_today"],
            "scan_cap": scan_budget["scan_cap"],
            "remaining_scans": scan_budget["remaining_scans"],
        },
        "delivery_failures": store.delivery_failure_count(),
        "settlement_backlog": store.settlement_backlog_count(),
        "capacity": _paper_capacity_payload(),
        "feed_health": _feed_health_snapshot(),
        "board_relay": _board_relay_snapshot(),
        "dry_spell": {
            "last_entry_created_at": _newest_paper_created_at(),
            "threshold_hours": PAPER_DRY_SPELL_HOURS,
        },
        "execution": {
            "mode": EXECUTION_MODE,
            "live_enabled": LIVE_EXECUTION_ENABLED,
            "shadow_mode": EXECUTION_SHADOW_MODE,
            "live_stake": LIVE_STAKE,
        },
        "tennis_both_overs": {
            "enabled": PAPER_TENNIS_BOTH_OVERS_ENABLED,
            **(store.get_state("tennis_both_overs_latest") or {}),
        },
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/paper/line-history")
async def paper_line_history(
    limit: int = Query(100, ge=1, le=500),
    sport: Optional[str] = Query(None),
    platform: Optional[str] = Query(None),
    player: Optional[str] = Query(None),
):
    """Persisted candidate observation history for the line-movement page."""
    observations = store.observation_history(
        limit=limit,
        sport=sport,
        platform=platform,
        player=player,
    )
    return {
        "count": len(observations),
        "observations": observations,
    }


@app.post("/api/hermes/paper/tick", dependencies=[Depends(require_hermes_key)])
async def hermes_paper_tick(sport: str = Query("mlb")):
    """Run a quota-gated paper scan and create only deterministic slips."""
    return await run_paper_tick(sport)


@app.post("/api/hermes/paper/tennis-both-overs", dependencies=[Depends(require_hermes_key)])
async def hermes_tennis_both_overs_tick():
    """Manually trigger one tennis both-overs scan (DFS-board-only)."""
    return await run_tennis_both_overs_tick()


@app.post("/api/hermes/paper/deliver", dependencies=[Depends(require_hermes_key)])
async def hermes_paper_deliver():
    return await run_paper_delivery()


@app.post("/api/hermes/paper/settle", dependencies=[Depends(require_hermes_key)])
async def hermes_paper_settle():
    return await run_paper_settlement()


@app.post("/api/admin/paper/settle", dependencies=[Depends(require_admin_key)])
async def admin_paper_settle():
    return await run_paper_settlement()


@app.post(
    "/api/hermes/paper/entries/{entry_id}/settle",
    dependencies=[Depends(require_hermes_key)],
)
async def hermes_settle_paper_entry(entry_id: str, settlement: PaperSettlement):
    allowed_results = {"win", "loss", "push", "void"}
    result = settlement.result.lower()
    if result not in allowed_results:
        raise HTTPException(status_code=422, detail=f"result must be one of {sorted(allowed_results)}")
    if settlement.payout < 0:
        raise HTTPException(status_code=422, detail="payout cannot be negative")
    if not store.apply_settlement(entry_id, result=result, payout=settlement.payout):
        raise HTTPException(status_code=404, detail="Open paper entry not found")
    return {"success": True, "entry_id": entry_id, "result": result}


@app.post(
    "/api/admin/paper/entries/{entry_id}/settle",
    dependencies=[Depends(require_admin_key)],
)
async def admin_settle_paper_entry(entry_id: str, settlement: PaperSettlement):
    allowed_results = {"win", "loss", "push", "void"}
    result = settlement.result.lower()
    if result not in allowed_results:
        raise HTTPException(status_code=422, detail=f"result must be one of {sorted(allowed_results)}")
    if settlement.payout < 0:
        raise HTTPException(status_code=422, detail="payout cannot be negative")
    if not store.apply_settlement(entry_id, result=result, payout=settlement.payout):
        raise HTTPException(status_code=404, detail="Open paper entry not found")
    return {"success": True, "entry_id": entry_id, "result": result}


@app.get("/api/live")
async def live_dashboard(limit: int = Query(100, ge=1, le=500)):
    """Public read-only live execution portfolio."""
    live_entries = store.list_entries_by_mode("live", limit)
    open_live = [entry for entry in live_entries if entry.get("status") == "open"]
    pending_exec = store.list_pending_execution_entries(limit, claim_ttl_seconds=EXECUTION_CLAIM_TTL_SECONDS)
    return {
        "mode": "live",
        "enabled": LIVE_EXECUTION_ENABLED,
        "shadow_mode": EXECUTION_SHADOW_MODE,
        "stake": LIVE_STAKE,
        "summary": store.paper_summary(PAPER_POLICY.starting_bankroll),
        "entries": live_entries,
        "open_live_entries": len(open_live),
        "pending_execution": len(pending_exec),
        "executor_heartbeat": store.get_state("hermes_executor_heartbeat"),
        "settlement_backlog": store.settlement_backlog_count(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/hermes/execution/pending", dependencies=[Depends(require_hermes_key)])
async def hermes_execution_pending(limit: int = Query(10, ge=1, le=20)):
    if not LIVE_EXECUTION_ENABLED:
        return {"enabled": False, "shadow_mode": EXECUTION_SHADOW_MODE, "entries": []}
    entries = store.list_pending_execution_entries(limit, claim_ttl_seconds=EXECUTION_CLAIM_TTL_SECONDS)
    return {
        "enabled": True,
        "shadow_mode": EXECUTION_SHADOW_MODE,
        "worker_id": EXECUTION_WORKER_ID,
        "entries": entries,
    }


@app.post("/api/hermes/execution/{entry_id}/claim", dependencies=[Depends(require_hermes_key)])
async def hermes_execution_claim(entry_id: str):
    if not LIVE_EXECUTION_ENABLED:
        raise HTTPException(status_code=403, detail="Live execution is disabled")
    payload = store.claim_execution_entry(
        entry_id,
        worker_id=EXECUTION_WORKER_ID,
        claim_ttl_seconds=EXECUTION_CLAIM_TTL_SECONDS,
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="Pending live entry not found")
    store.set_state(
        "hermes_executor_heartbeat",
        {
            "worker_id": EXECUTION_WORKER_ID,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "last_action": "claim",
            "entry_id": entry_id,
        },
    )
    return {
        "entry": payload,
        "shadow_mode": EXECUTION_SHADOW_MODE,
        "worker_id": EXECUTION_WORKER_ID,
    }


@app.post("/api/hermes/execution/{entry_id}/result", dependencies=[Depends(require_hermes_key)])
async def hermes_execution_result(entry_id: str, result: ExecutionResult):
    if not LIVE_EXECUTION_ENABLED:
        raise HTTPException(status_code=403, detail="Live execution is disabled")
    allowed = {"submitted", "failed", "skipped"}
    status = result.status.lower()
    if status not in allowed:
        raise HTTPException(status_code=422, detail=f"status must be one of {sorted(allowed)}")
    if not store.complete_execution_entry(
        entry_id,
        status=status,
        external_ticket_id=result.external_ticket_id,
        error=result.error,
    ):
        raise HTTPException(status_code=404, detail="Claimed live entry not found")
    entry = next(
        (item for item in store.list_paper_entries(200) if item.get("id") == entry_id),
        {"id": entry_id},
    )
    label = "LIVE — PLACED" if status == "submitted" else "LIVE — FAILED"
    extra = ""
    if result.external_ticket_id:
        extra = f"Ticket: `{result.external_ticket_id}`"
    if result.error:
        extra = f"{extra}\nError: {result.error[:300]}".strip()
    async with aiohttp.ClientSession() as session:
        await deliver_live_status(session, entry, status_label=label, extra=extra)
    store.set_state(
        "hermes_executor_heartbeat",
        {
            "worker_id": EXECUTION_WORKER_ID,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "last_action": status,
            "entry_id": entry_id,
        },
    )
    return {"success": True, "entry_id": entry_id, "status": status}


@app.post("/api/hermes/execution/heartbeat", dependencies=[Depends(require_hermes_key)])
async def hermes_execution_heartbeat(worker_id: str = Query(None)):
    store.set_state(
        "hermes_executor_heartbeat",
        {
            "worker_id": worker_id or EXECUTION_WORKER_ID,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "last_action": "heartbeat",
        },
    )
    return {"success": True}


@app.post("/api/admin/storage/prune", dependencies=[Depends(require_admin_key)])
async def admin_prune_scan_history(compact: bool = Query(True)):
    """Drop old pipeline_runs / candidate_observations. Leaves paper slips alone."""
    return {"success": True, **store.prune_scan_history(compact=compact)}


@app.on_event("startup")
async def start_paper_scheduler() -> None:
    global paper_scheduler
    _maybe_reset_scan_budget_on_boot()
    try:
        pruned = store.prune_scan_history(compact=True)
        print(
            f"[Storage] pruned scans obs-{pruned['observations_deleted']} "
            f"runs-{pruned['runs_deleted']} "
            f"{pruned['bytes_before']}→{pruned['bytes_after']}B "
            f"compacted={pruned['compacted']}"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[Storage] prune failed: {exc}")
    paper_scheduler = PaperScheduler(
        store=store,
        tick_sport=run_paper_tick,
        settle_open=run_paper_settlement,
        deliver_pending=run_paper_delivery,
        sports=PAPER_SPORTS,
        enabled=PAPER_SCHEDULER_ENABLED,
        after_cycle=_alert_scheduler_cycle,
    )
    await paper_scheduler.start()
    budget = _paper_scan_budget()
    print(
        f"[PaperScheduler] enabled={PAPER_SCHEDULER_ENABLED} sports={PAPER_SPORTS} "
        f"scans_today={budget['scans_today']}/{budget['scan_cap']}"
    )


@app.post("/api/hermes/paper/scan-budget/reset", dependencies=[Depends(require_hermes_key)])
async def hermes_reset_paper_scan_budget(reason: str = Query("manual_reset")):
    """Clear today's paper scan budget so V3 data collection can continue."""
    return reset_paper_scan_budget(reason=reason)


@app.on_event("shutdown")
async def stop_paper_scheduler() -> None:
    if paper_scheduler is not None:
        await paper_scheduler.stop()


@app.get("/api/debug/sharp-odds", dependencies=[Depends(require_admin_key)])
async def debug_sharp_odds(
    sport: str = Query("nba"),
    market: str = Query("player_points"),
):
    """Debug endpoint to test sharp odds fetching directly."""
    async with aiohttp.ClientSession() as session:
        try:
            sport_key = ODDS_API_SPORTS.get(sport.lower())
            if not sport_key:
                return {"error": f"Unknown sport: {sport}", "available": list(ODDS_API_SPORTS.keys())}
            
            api_key = get_odds_api_key()
            if not api_key:
                return {"error": "No API key configured"}
            
            # Get events
            events_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events"
            async with session.get(events_url, params={"apiKey": api_key}, timeout=15) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    return {"error": f"Events fetch failed: {resp.status}", "detail": text[:500]}
                events = await resp.json()
            
            if not events:
                return {"error": "No events found", "sport_key": sport_key}
            
            # Get odds for first event
            event = events[0]
            odds_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events/{event['id']}/odds"
            params = {
                "apiKey": api_key,
                "regions": SHARP_ODDS_REGIONS,
                "markets": market,
                "oddsFormat": "american",
                "bookmakers": "pinnacle,draftkings,fanduel,betmgm,bovada",
            }
            
            async with session.get(odds_url, params=params, timeout=15) as resp:
                remaining = resp.headers.get("x-requests-remaining", "unknown")
                used = resp.headers.get("x-requests-used", "unknown")
                
                if resp.status != 200:
                    text = await resp.text()
                    return {
                        "error": f"Odds fetch failed: {resp.status}",
                        "detail": text[:500],
                        "url": str(resp.url),
                        "remaining": remaining,
                        "used": used,
                    }
                
                data = await resp.json()
            
            return {
                "success": True,
                "event": event,
                "bookmakers_count": len(data.get("bookmakers", [])),
                "bookmakers": [b["key"] for b in data.get("bookmakers", [])],
                "sample_data": data,
                "api_remaining": remaining,
                "api_used": used,
            }
        except Exception as e:
            import traceback
            return {"error": str(e), "traceback": traceback.format_exc()}


@app.get("/api/debug/ev-calc", dependencies=[Depends(require_admin_key)])
async def debug_ev_calc(sport: str = Query("nba")):
    """Debug endpoint to show EV calculations for all matched props."""
    async with aiohttp.ClientSession() as session:
        try:
            # Get props
            pp_props = await fetch_prizepicks(session, sport)
            all_props = pp_props
            
            if not all_props:
                return {"error": "No props found"}
            
            # Get first market
            markets_needed = set()
            for prop in all_props:
                market = prop.market_key or market_for_stat(prop.stat_type, prop.sport)
                if market:
                    markets_needed.add(market)
            
            if not markets_needed:
                return {"error": "No mappable markets"}
            
            # Get sharp odds for prioritized markets
            all_odds = []
            priority = MARKET_PRIORITY_BY_SPORT.get(sport.lower(), [])
            ordered_markets = [m for m in priority if m in markets_needed]
            ordered_markets.extend([m for m in markets_needed if m not in ordered_markets])
            for market in ordered_markets[:4]:
                odds = await fetch_sharp_odds(session, sport, market)
                all_odds.extend(odds)
            
            if not all_odds:
                return {"error": "No sharp odds found"}
            
            # Calculate EV for each matched prop
            results = []
            for prop in all_props[:50]:  # Limit to first 50
                market = prop.market_key or market_for_stat(prop.stat_type, prop.sport)
                if not market:
                    continue
                
                relevant_odds = [o for o in all_odds if o["market"] == market]
                matched_name = match_player(prop.player_name, [o["player"] for o in relevant_odds])
                
                if not matched_name:
                    continue
                
                for odds in relevant_odds:
                    if odds["player"] != matched_name:
                        continue
                    if abs(odds["line"] - prop.line) > 0.5:
                        continue
                    
                    over_prob, under_prob = calculate_no_vig(odds["over_odds"], odds["under_odds"])
                    win_prob = max(over_prob, under_prob)
                    recommended = "OVER" if over_prob > under_prob else "UNDER"
                    
                    default_be = BREAKEVEN.get(prop.platform, {}).get("default", 54.34)
                    ev_pct = win_prob - default_be
                    
                    results.append({
                        "player": prop.player_name,
                        "stat": prop.stat_type,
                        "prop_line": prop.line,
                        "book_line": odds["line"],
                        "over_odds": odds["over_odds"],
                        "under_odds": odds["under_odds"],
                        "over_prob": round(over_prob, 2),
                        "under_prob": round(under_prob, 2),
                        "win_prob": round(win_prob, 2),
                        "ev_pct": round(ev_pct, 2),
                        "recommended": recommended,
                        "would_pass_54": win_prob >= 54,
                        "would_pass_52": win_prob >= 52,
                    })
                    break
            
            # Sort by EV descending
            results.sort(key=lambda x: x["ev_pct"], reverse=True)
            
            return {
                "total_props": len(all_props),
                "total_calculated": len(results),
                "passing_54": len([r for r in results if r["would_pass_54"]]),
                "passing_52": len([r for r in results if r["would_pass_52"]]),
                "best_plays": results[:15],
            }
        except Exception as e:
            import traceback
            return {"error": str(e), "traceback": traceback.format_exc()}


@app.get("/api/debug/ev-matching", dependencies=[Depends(require_admin_key)])
async def debug_ev_matching(sport: str = Query("nba")):
    """Debug endpoint to test EV matching logic."""
    async with aiohttp.ClientSession() as session:
        try:
            # Get props
            pp_props = await fetch_prizepicks(session, sport)
            ud_props = await fetch_underdog(session, sport)
            all_props = pp_props + ud_props
            
            if not all_props:
                return {"error": "No props found", "prizepicks": len(pp_props), "underdog": len(ud_props)}
            
            # Get markets needed
            markets_needed = {}
            for prop in all_props:
                market = prop.market_key or market_for_stat(prop.stat_type, prop.sport)
                if market:
                    if market not in markets_needed:
                        markets_needed[market] = []
                    markets_needed[market].append({
                        "player": prop.player_name,
                        "line": prop.line,
                        "stat": prop.stat_type,
                        "platform": prop.platform,
                    })
            
            # Get sharp odds for first market
            first_market = list(markets_needed.keys())[0] if markets_needed else None
            if not first_market:
                return {"error": "No mappable markets found", "stat_types": [p.stat_type for p in all_props[:10]]}
            
            all_odds = await fetch_sharp_odds(session, sport, first_market)
            
            # Try to match
            matches = []
            no_matches = []
            
            for prop in all_props:
                market = prop.market_key or market_for_stat(prop.stat_type, prop.sport)
                if market != first_market:
                    continue
                
                relevant_odds = [o for o in all_odds if o["market"] == market]
                odds_players = [o["player"] for o in relevant_odds]
                matched_name = match_player(prop.player_name, odds_players)
                
                if matched_name:
                    # Find the matching odds
                    for odds in relevant_odds:
                        if odds["player"] == matched_name:
                            line_diff = abs(odds["line"] - prop.line)
                            matches.append({
                                "prop_player": prop.player_name,
                                "prop_line": prop.line,
                                "odds_player": matched_name,
                                "odds_line": odds["line"],
                                "line_diff": line_diff,
                                "would_match": line_diff <= 0.5,
                            })
                            break
                else:
                    no_matches.append({
                        "prop_player": prop.player_name,
                        "prop_line": prop.line,
                        "available_odds_players": odds_players[:10],
                    })
            
            return {
                "total_props": len(all_props),
                "market_tested": first_market,
                "sharp_odds_count": len(all_odds),
                "matches": matches[:15],
                "no_matches": no_matches[:10],
                "markets_needed": {k: len(v) for k, v in markets_needed.items()},
            }
        except Exception as e:
            import traceback
            return {"error": str(e), "traceback": traceback.format_exc()}


@app.get("/api/cache")
async def get_cache_status():
    """Get cache statistics."""
    return cache.get_stats()


@app.post("/api/cache/clear", dependencies=[Depends(require_admin_key)])
async def clear_cache():
    """Clear all cached data."""
    cache.invalidate()
    return {"success": True, "message": "Cache cleared"}


@app.post("/api/reload-keys", dependencies=[Depends(require_admin_key)])
async def reload_api_keys():
    """Reload API keys from environment variables."""
    count = api_key_manager.reload_keys()
    return {
        "success": True,
        "keys_loaded": count,
        "message": f"Reloaded {count} API key(s) from environment"
    }


@app.get("/api/health")
async def health():
    """Check API health and platform connectivity."""
    budget = store.get_state("paper_scan_budget") or {}
    today = datetime.now(timezone.utc).date().isoformat()
    scans_today = int(budget.get("count", 0)) if budget.get("date") == today else 0
    return {
        "status": "ok",
        "odds_api_configured": bool(get_odds_api_key()),
        "api_keys_loaded": api_key_manager.get_status()["total_keys"],
        "odds_quota_exhausted": api_key_manager.quota_exhausted(),
        "sharp_books": SHARP_BOOKS,
        "admin_api_configured": bool(ADMIN_API_KEY),
        "hermes_api_configured": bool(HERMES_API_KEY),
        "storage": "sqlite",
        "paper_scheduler": _paper_scheduler_status(),
        "paper_quota": {
            "scans_today": scans_today,
            "scan_cap": PAPER_DAILY_SCAN_CAP,
        },
        "feed_health": _feed_health_snapshot(),
        "board_relay": _board_relay_snapshot(),
        "dry_spell": {
            "last_entry_created_at": _newest_paper_created_at(),
            "threshold_hours": PAPER_DRY_SPELL_HOURS,
        },
        "delivery_failures": store.delivery_failure_count(),
        "settlement_backlog": store.settlement_backlog_count(),
        "platforms": {
            "prizepicks": bool(get_odds_api_key()),
            "underdog": True,
            "dabble": os.getenv("DABBLE_ENABLED", "true").lower() in {"1", "true", "yes"},
            "chalkboard": False,
            "betr": False,
        }
    }


@app.post("/api/rotate-key", dependencies=[Depends(require_admin_key)])
async def force_rotate_key():
    """Force rotation to the next API key."""
    old_index = api_key_manager.current_index
    success = api_key_manager.rotate_key()
    new_index = api_key_manager.current_index
    
    return {
        "success": success,
        "previous_key": old_index + 1,
        "current_key": new_index + 1,
        "total_keys": len(api_key_manager.keys),
        "message": f"Rotated from key {old_index + 1} to key {new_index + 1}" if success else "No backup keys available"
    }


@app.post("/api/set-key/{key_index}", dependencies=[Depends(require_admin_key)])
async def set_specific_key(key_index: int):
    """Switch to a specific API key by index (1-based)."""
    if key_index < 1 or key_index > len(api_key_manager.keys):
        return {"success": False, "error": f"Invalid key index. Must be 1-{len(api_key_manager.keys)}"}
    
    api_key_manager.current_index = key_index - 1
    # Manual selection should re-enable probing this key (e.g. after monthly reset).
    api_key_manager.disabled_indices.discard(key_index - 1)
    return {
        "success": True,
        "current_key": key_index,
        "total_keys": len(api_key_manager.keys),
    }


@app.get("/api/all-keys-usage", dependencies=[Depends(require_admin_key)])
async def get_all_keys_usage():
    """Check usage for ALL API keys."""
    results = []
    
    async with aiohttp.ClientSession() as session:
        for i, key in enumerate(api_key_manager.keys):
            try:
                url = "https://api.the-odds-api.com/v4/sports"
                async with session.get(url, params={"apiKey": key}, timeout=10) as resp:
                    if resp.status == 401:
                        results.append({
                            "key_number": i + 1,
                            "key_preview": f"{key[:6]}...{key[-4:]}",
                            "status": "invalid",
                            "requests_used": 0,
                            "requests_remaining": 0,
                        })
                    else:
                        remaining = resp.headers.get("x-requests-remaining", "0")
                        used = resp.headers.get("x-requests-used", "0")
                        results.append({
                            "key_number": i + 1,
                            "key_preview": f"{key[:6]}...{key[-4:]}",
                            "status": "active" if int(remaining) > 0 else "depleted",
                            "requests_used": int(used) if str(used).isdigit() else 0,
                            "requests_remaining": int(remaining) if str(remaining).isdigit() else 0,
                        })
            except Exception as e:
                results.append({
                    "key_number": i + 1,
                    "key_preview": f"{key[:6]}...{key[-4:]}",
                    "status": "error",
                    "error": str(e),
                    "requests_used": 0,
                    "requests_remaining": 0,
                })
    
    return {
        "current_key": api_key_manager.current_index + 1,
        "total_keys": len(api_key_manager.keys),
        "keys": results,
        "total_remaining": sum(k.get("requests_remaining", 0) for k in results),
    }


@app.get("/api/odds-usage")
async def get_odds_api_usage():
    """Check The Odds API usage/remaining requests."""
    if not get_odds_api_key():
        return {"error": "ODDS_API_KEY not configured", "configured": False}
    
    # Make a lightweight request to check usage (sports list is free and returns headers)
    async with aiohttp.ClientSession() as session:
        try:
            url = "https://api.the-odds-api.com/v4/sports"
            async with session.get(url, params={"apiKey": get_odds_api_key()}) as resp:
                if resp.status == 401:
                    # Try rotating to next key
                    if api_key_manager.rotate_key():
                        return {"error": "Invalid API key, rotated to next key. Refresh to check.", "configured": True}
                    return {"error": "Invalid API key", "configured": True}
                
                # Extract usage from headers
                requests_remaining = resp.headers.get("x-requests-remaining", "unknown")
                requests_used = resp.headers.get("x-requests-used", "unknown")
                
                remaining = int(requests_remaining) if str(requests_remaining).isdigit() else 0
                used = int(requests_used) if str(requests_used).isdigit() else 0
                
                # Update the key manager with usage info (triggers auto-rotation if low)
                api_key_manager.update_usage(remaining, used)
                
                key_status = api_key_manager.get_status()
                
                return {
                    "configured": True,
                    "requests_used": used,
                    "requests_remaining": remaining,
                    "requests_total": 500,  # Free tier limit per key
                    "auto_rotation": {
                        "enabled": key_status["total_keys"] > 1,
                        "total_keys": key_status["total_keys"],
                        "current_key": key_status["current_key_index"],
                        "disabled_keys": key_status.get("disabled_keys", []),
                        "quota_exhausted": key_status.get("quota_exhausted", False),
                    },
                    "message": (
                        None
                        if remaining > 0
                        else "Current key is depleted. Open Settings → API Key Manager with your ADMIN_API_KEY to inspect all keys."
                    ),
                }
        except Exception as e:
            return {"error": str(e), "configured": True}


@app.get("/api/props")
async def get_props(
    sport: str = Query("nba", description="Sport to fetch (nba, nfl, mlb, nhl, all)"),
    platform: Optional[str] = Query(None, description="Filter by platform"),
    stat: Optional[str] = Query(None, description="Filter by stat type"),
    min_ev: Optional[float] = Query(None, description="Minimum EV percentage"),
    player: Optional[str] = Query(None, description="Search by player name"),
    refresh: bool = Query(False, description="Force refresh (bypass cache)"),
    x_admin_key: Optional[str] = Header(None),
    x_hermes_key: Optional[str] = Header(None),
):
    """Get all props across platforms with optional filters."""
    require_refresh_authorization(refresh, x_admin_key, x_hermes_key)
    async with aiohttp.ClientSession() as session:
        all_props, cache_fresh = await collect_props(session, sport, refresh=refresh)

    if platform:
        all_props = [prop for prop in all_props if prop.platform == platform.lower()]
    if stat:
        all_props = [prop for prop in all_props if stat.lower() in prop.stat_type.lower()]
    if player:
        all_props = [
            prop
            for prop in all_props
            if fuzz.partial_ratio(player.lower(), prop.player_name.lower()) >= 70
        ]

    return {
        "count": len(all_props),
        "sport": sport.upper(),
        "cached": not refresh,
        "cache_fresh": cache_fresh,
        "props": [prop.model_dump() for prop in all_props],
    }


@app.get("/api/ev")
async def get_ev_plays(
    sport: str = Query("nba", description="Sport to analyze (nba, nfl, mlb, nhl, all)"),
    platform: Optional[str] = Query(None, description="Filter by platform"),
    min_ev: float = Query(0, description="Minimum EV percentage"),
    min_win: float = Query(54, description="Minimum win probability"),
    min_books: int = Query(1, ge=1, le=5, description="Minimum exact-line sportsbook quotes"),
    refresh: bool = Query(False, description="Force refresh (bypass cache)"),
    x_admin_key: Optional[str] = Header(None),
    x_hermes_key: Optional[str] = Header(None),
):
    """Get +EV plays with sharp odds analysis. Prioritizes DraftKings/FanDuel lines."""
    require_refresh_authorization(refresh, x_admin_key, x_hermes_key)
    cache_key = f"ev_{sport.lower()}"
    
    # Check cache first (unless refresh requested)
    if not refresh:
        cached_data, is_fresh = cache.get(cache_key)
        if cached_data is not None:
            # Apply filters to cached data
            ev_plays = cached_data
            if platform:
                ev_plays = [p for p in ev_plays if p["prop"]["platform"] == platform.lower()]
            ev_plays = [
                p
                for p in ev_plays
                if p["ev_percentage"] >= min_ev
                and p["win_probability"] >= min_win
                and p.get("consensus", {}).get("book_count", 1) >= min_books
            ]
            
            return {
                "count": len(ev_plays),
                "sport": "ALL" if sport.lower() == "all" else sport.upper(),
                "sharp_books_used": list(set(p["sharp_odds"]["bookmaker"] for p in ev_plays)) if ev_plays else [],
                "plays": ev_plays,
                "cached": True,
                "cache_fresh": is_fresh,
            }

        latest = store.latest_run("ev", sport)
        if latest is not None:
            captured_at = datetime.fromisoformat(latest["captured_at"])
            max_age = int(os.getenv("PUBLIC_EV_MAX_AGE_MINUTES", "15")) * 60
            if (datetime.now(timezone.utc) - captured_at).total_seconds() <= max_age:
                ev_plays = latest["payload"].get("plays", [])
                cache.set(cache_key, ev_plays)
                if platform:
                    ev_plays = [p for p in ev_plays if p["prop"]["platform"] == platform.lower()]
                ev_plays = [
                    p
                    for p in ev_plays
                    if p["ev_percentage"] >= min_ev
                    and p["win_probability"] >= min_win
                    and p.get("consensus", {}).get("book_count", 1) >= min_books
                ]
                return {
                    "count": len(ev_plays),
                    "sport": "ALL" if sport.lower() == "all" else sport.upper(),
                    "sharp_books_used": sorted(
                        {p["sharp_odds"]["bookmaker"] for p in ev_plays}
                    ),
                    "plays": ev_plays,
                    "cached": True,
                    "cache_fresh": False,
                    "captured_at": latest["captured_at"],
                }

        return {
            "count": 0,
            "sport": "ALL" if sport.lower() == "all" else sport.upper(),
            "sharp_books_used": [],
            "plays": [],
            "cached": True,
            "cache_fresh": False,
            "message": "No scan snapshot is available yet",
        }
    
    async with aiohttp.ClientSession() as session:
        # Determine which sports to fetch
        sports_to_fetch = MAIN_SPORTS if sport.lower() == "all" else [sport.lower()]
        
        # Reuse the canonical prop snapshot. A forced EV refresh also refreshes props.
        all_props, _ = await collect_props(session, sport, refresh=refresh)
        
        if platform:
            all_props = [p for p in all_props if p.platform == platform.lower()]
        
        if not all_props:
            return {"count": 0, "plays": [], "sharp_books_used": []}
        
        # Get exact market/event pairs needed by the fetched props.
        markets_by_sport: dict[str, set[str]] = {}
        events_by_sport_market: dict[tuple[str, str], set[str]] = defaultdict(set)
        times_by_sport_market: dict[tuple[str, str], set[str]] = defaultdict(set)
        for prop in all_props:
            market = prop.market_key or market_for_stat(prop.stat_type, prop.sport)
            if market:
                if prop.sport not in markets_by_sport:
                    markets_by_sport[prop.sport] = set()
                markets_by_sport[prop.sport].add(market)
                if prop.event_id:
                    events_by_sport_market[(prop.sport, market)].add(prop.event_id)
                elif prop.game_time:
                    times_by_sport_market[(prop.sport, market)].add(prop.game_time)
        
        # Fetch only markets and events represented by platform props.
        all_odds = []
        for s in sports_to_fetch:
            sport_markets = markets_by_sport.get(s.upper(), set())
            priority = MARKET_PRIORITY_BY_SPORT.get(s.lower(), [])
            ordered_markets = [m for m in priority if m in sport_markets]
            ordered_markets.extend([m for m in sport_markets if m not in ordered_markets])
            tasks = [
                fetch_sharp_odds(
                    session,
                    s,
                    market,
                    events_by_sport_market.get((s.upper(), market)) or None,
                    times_by_sport_market.get((s.upper(), market)) or None,
                )
                for market in ordered_markets[:SHARP_MARKET_LIMIT]
            ]
            for odds in await asyncio.gather(*tasks):
                all_odds.extend(odds)
        
        if not all_odds:
            response = {
                "count": 0,
                "sport": "ALL" if sport.lower() == "all" else sport.upper(),
                "plays": [],
                "sharp_books_used": [],
                "error": "Could not fetch sportsbook odds",
            }
            store.save_run(
                "ev",
                sport,
                "error",
                response,
                {"props": len(all_props), "odds": 0},
                response["error"],
            )
            return response
        
        # Analyze each prop
        ev_plays = []
        
        for prop in all_props:
            market = prop.market_key or market_for_stat(prop.stat_type, prop.sport)
            if not market:
                continue
            
            relevant_odds = [
                row
                for row in all_odds
                if row["market"] == market
                # Only join on event_id when the DFS prop carries an Odds API id.
                # Dabble fixture UUIDs must match via player + market + exact line.
                and (
                    not _is_odds_api_event_id(prop.event_id)
                    or not row.get("event_id")
                    or row.get("event_id") == prop.event_id
                )
            ]
            relevant_odds.sort(key=lambda x: 0 if x.get("is_sharp") else 1)
            
            matched_name = match_player(prop.player_name, [o["player"] for o in relevant_odds])
            
            if not matched_name:
                continue
            
            player_odds = [row for row in relevant_odds if row["player"] == matched_name]
            consensus = build_consensus(prop, player_odds)
            if consensus is None:
                continue

            exact_line_odds = consensus["exact_line_odds"]
            representative = exact_line_odds[0]
            recommended = consensus["recommended_play"]
            win_prob = consensus["win_probability"]
            
            default_be = BREAKEVEN.get(prop.platform, {}).get("default", 54.34)
            ev_pct = win_prob - default_be
            
            candidate_id = _safe_id(
                prop.id,
                recommended,
                f"{prop.line:.3f}",
                market,
            )
            ev_plays.append({
                "candidate_id": candidate_id,
                "prop": prop.model_dump(),
                "sharp_odds": {
                    "bookmaker": representative["bookmaker"],
                    "line": representative["line"],
                    "over_odds": representative["over_odds"],
                    "under_odds": representative["under_odds"],
                    "over_probability": round(consensus["over_probability"], 2),
                    "under_probability": round(consensus["under_probability"], 2),
                    "is_sharp": representative.get("is_sharp", False),
                },
                "all_book_odds": [
                    {
                        "bookmaker": row["bookmaker"],
                        "line": row["line"],
                        "over_odds": row["over_odds"],
                        "under_odds": row["under_odds"],
                        "used_in_consensus": abs(float(row["line"]) - prop.line) <= 0.001,
                    }
                    for row in player_odds
                ],
                "consensus": {
                    "method": "weighted_exact_line_no_vig",
                    "book_count": consensus["book_count"],
                    "dispersion": consensus["dispersion"],
                    "confidence": consensus["confidence"],
                    "fair_odds": consensus["fair_odds"],
                    "book_probabilities": consensus["book_probabilities"],
                },
                "recommended_play": recommended,
                "win_probability": round(win_prob, 2),
                "ev_percentage": round(ev_pct, 2),
                "probability_edge": round(ev_pct, 2),
                "ev_method": "probability_edge_vs_platform_breakeven",
                "best_for": get_best_slip_types(win_prob, prop.platform),
            })
        
        # Sort by EV
        ev_plays.sort(key=lambda x: x["ev_percentage"], reverse=True)
        
        # Cache the unfiltered results
        cache.set(cache_key, ev_plays)
        
        # Apply filters for response
        filtered_plays = ev_plays
        if platform:
            filtered_plays = [p for p in filtered_plays if p["prop"]["platform"] == platform.lower()]
        filtered_plays = [
            p
            for p in filtered_plays
            if p["ev_percentage"] >= min_ev
            and p["win_probability"] >= min_win
            and p.get("consensus", {}).get("book_count", 1) >= min_books
        ]
        
        response = {
            "count": len(filtered_plays),
            "sport": "ALL" if sport.lower() == "all" else sport.upper(),
            "sharp_books_used": list(set(p["sharp_odds"]["bookmaker"] for p in filtered_plays)) if filtered_plays else [],
            "plays": filtered_plays,
            "cached": False,
        }
        store.save_run(
            "ev",
            sport,
            "ok",
            response,
            {
                "props": len(all_props),
                "sportsbook_quotes": len(all_odds),
                "candidates_scored": len(ev_plays),
                "candidates_returned": len(filtered_plays),
            },
        )
        return response


@app.get("/api/middles")
async def get_middles(
    sport: str = Query("nba", description="Sport to analyze (nba, nfl, mlb, nhl, all)"),
    min_spread: float = Query(0.5, description="Minimum spread between lines"),
    refresh: bool = Query(False, description="Force refresh (bypass cache)"),
    x_admin_key: Optional[str] = Header(None),
    x_hermes_key: Optional[str] = Header(None),
):
    """Find middle/arbitrage opportunities across platforms."""
    require_refresh_authorization(refresh, x_admin_key, x_hermes_key)
    cache_key = f"middles_{sport.lower()}"
    
    # Check cache first (unless refresh requested)
    if not refresh:
        cached_data, is_fresh = cache.get(cache_key)
        if cached_data is not None:
            # Apply min_spread filter to cached data
            middles = [m for m in cached_data if m["spread"] >= min_spread]
            return {
                "count": len(middles),
                "sport": "ALL" if sport.lower() == "all" else sport.upper(),
                "middles": middles,
                "cached": True,
                "cache_fresh": is_fresh,
            }
    
    async with aiohttp.ClientSession() as session:
        all_props, _ = await collect_props(session, sport, refresh=refresh)
        platforms = ("prizepicks", "underdog", "dabble")
        by_platform = {
            name: [prop for prop in all_props if prop.platform == name]
            for name in platforms
        }
        middles = []
        seen_pairs: set[tuple[str, str, str, str]] = set()

        # Pairwise cross-platform line gaps (PP/UD/Dabble).
        for left_name, right_name in (
            ("prizepicks", "underdog"),
            ("prizepicks", "dabble"),
            ("underdog", "dabble"),
        ):
            left_props = by_platform[left_name]
            right_props = by_platform[right_name]
            for left_prop in left_props:
                left_market = left_prop.market_key or market_for_stat(left_prop.stat_type, left_prop.sport)
                candidates = [
                    prop
                    for prop in right_props
                    if prop.sport == left_prop.sport
                    and (prop.market_key or market_for_stat(prop.stat_type, prop.sport)) == left_market
                ]
                matched_name = match_player(
                    left_prop.player_name,
                    [prop.player_name for prop in candidates],
                )
                if not matched_name:
                    continue
                right_prop = next(prop for prop in candidates if prop.player_name == matched_name)
                spread = abs(left_prop.line - right_prop.line)
                if spread <= 0:
                    continue
                pair_key = (
                    left_prop.sport,
                    str(left_market),
                    matched_name.lower(),
                    "|".join(sorted([left_name, right_name])),
                )
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)

                if left_prop.line > right_prop.line:
                    high_platform, high_line = left_name, left_prop.line
                    low_platform, low_line = right_name, right_prop.line
                else:
                    high_platform, high_line = right_name, right_prop.line
                    low_platform, low_line = left_name, left_prop.line

                middle_zone = []
                current = low_line + 0.5
                while current < high_line:
                    middle_zone.append(round(current, 2))
                    current += 0.5

                middles.append({
                    "player_name": left_prop.player_name,
                    "stat_type": left_prop.stat_type,
                    "sport": left_prop.sport,
                    "platform_a": {
                        "name": high_platform,
                        "line": high_line,
                        "recommended": "UNDER",
                    },
                    "platform_b": {
                        "name": low_platform,
                        "line": low_line,
                        "recommended": "OVER",
                    },
                    "spread": spread,
                    "middle_zone": middle_zone,
                })
        
        middles.sort(key=lambda x: x["spread"], reverse=True)
        
        # Cache the unfiltered results (with min_spread=0)
        cache.set(cache_key, middles)
        
        # Apply min_spread filter for response
        filtered_middles = [m for m in middles if m["spread"] >= min_spread]
        
        return {
            "count": len(filtered_middles),
            "sport": "ALL" if sport.lower() == "all" else sport.upper(),
            "middles": filtered_middles,
            "cached": False,
        }


@app.get("/api/compare/{player_name}")
async def compare_player(
    player_name: str,
    sport: str = Query("nba", description="Sport"),
):
    """Compare a player's lines across all platforms."""
    async with aiohttp.ClientSession() as session:
        all_props, _ = await collect_props(session, sport)
        
        # Find matching player
        matches = [p for p in all_props if fuzz.partial_ratio(player_name.lower(), p.player_name.lower()) >= 80]
        
        if not matches:
            return {"found": False, "player": player_name, "props": []}
        
        # Group by stat type
        by_stat = {}
        for p in matches:
            if p.stat_type not in by_stat:
                by_stat[p.stat_type] = {}
            by_stat[p.stat_type][p.platform] = p.line
        
        return {
            "found": True,
            "player": matches[0].player_name,
            "team": matches[0].team,
            "sport": sport.upper(),
            "by_stat": by_stat,
            "props": [p.model_dump() for p in matches]
        }


@app.get("/api/games")
async def get_games(
    sport: Optional[str] = Query(None, description="Sport (nba, nfl, mlb, nhl) or omit for all"),
    refresh: bool = Query(False, description="Force refresh (bypass cache)"),
    x_admin_key: Optional[str] = Header(None),
    x_hermes_key: Optional[str] = Header(None),
):
    """Get today's games with prop counts (simplified for now)."""
    require_refresh_authorization(refresh, x_admin_key, x_hermes_key)
    cache_key = f"games_{sport.lower() if sport else 'all'}"
    
    # Check cache first (unless refresh requested)
    if not refresh:
        cached_data, is_fresh = cache.get(cache_key)
        if cached_data is not None:
            cached_data["cached"] = True
            cached_data["cache_fresh"] = is_fresh
            return cached_data
    
    async with aiohttp.ClientSession() as session:
        normalized_sport = sport or "all"
        all_props, _ = await collect_props(session, normalized_sport, refresh=refresh)
        teams = set()
        games_by_key: dict[str, dict[str, Any]] = {}
        for prop in all_props:
            if prop.team:
                teams.add(prop.team)
            game_key = prop.event_id or f"{prop.sport}|{prop.opponent}|{prop.game_time}"
            game = games_by_key.setdefault(
                game_key,
                {
                    "id": game_key,
                    "sport": prop.sport,
                    "matchup": prop.opponent,
                    "start_time": prop.game_time,
                    "prop_count": 0,
                    "platforms": {},
                },
            )
            game["prop_count"] += 1
            game["platforms"][prop.platform] = game["platforms"].get(prop.platform, 0) + 1
        
        result = {
            "sport": normalized_sport.upper(),
            "teams_with_props": sorted(list(teams)),
            "total_props": len(all_props),
            "platforms": {
                "prizepicks": sum(1 for prop in all_props if prop.platform == "prizepicks"),
                "underdog": sum(1 for prop in all_props if prop.platform == "underdog"),
                "dabble": sum(1 for prop in all_props if prop.platform == "dabble"),
            },
            "games": sorted(
                games_by_key.values(),
                key=lambda game: game.get("start_time") or "",
            ),
            "cached": False,
        }
        
        # Cache the result
        cache.set(cache_key, result)
        
        return result


@app.post("/api/calc")
async def calculate_ev(over_odds: int, under_odds: int):
    """Calculate no-vig probabilities from odds."""
    over_prob, under_prob = calculate_no_vig(over_odds, under_odds)
    
    return {
        "over_odds": over_odds,
        "under_odds": under_odds,
        "over_probability": round(over_prob, 2),
        "under_probability": round(under_prob, 2),
        "vig_percentage": round((over_prob + under_prob - 100) * -1, 2),
        "ev_analysis": {
            "prizepicks": {
                "5_flex": over_prob >= 54.34 or under_prob >= 54.34,
                "4_power": over_prob >= 56.23 or under_prob >= 56.23,
                "2_power": over_prob >= 57.74 or under_prob >= 57.74,
            },
            "underdog": {
                "5_leg": over_prob >= 52.38 or under_prob >= 52.38,
                "4_leg": over_prob >= 53.57 or under_prob >= 53.57,
                "3_leg": over_prob >= 55.56 or under_prob >= 55.56,
            }
        }
    }


@app.post("/api/calc-entry-ev")
async def calculate_entry_expected_value(request: EntryEVRequest):
    """Calculate true expected ROI for a caller-supplied payout table."""
    try:
        return calculate_entry_ev(request.probabilities, request.payouts)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# =============================================================================
# MAIN
# =============================================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
