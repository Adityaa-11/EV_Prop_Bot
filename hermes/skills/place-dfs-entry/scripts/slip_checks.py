"""Checks on a built slip before any Submit. Text only: no browser or phone imports.

A placer hands this module the text of the screen after it picked the legs. The
checks answer three questions, and a real submit needs all three:

1. Are the right picks on the slip (player, side and line), and nothing else?
2. Can the payout be read?
3. Is the payout at least what the backend priced the entry at?

Anything unreadable counts as a failure. The apps change their payouts and
reprice same-game picks, so a slip that pays less than expected must not go in.
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Mapping

DEFAULT_PAYOUT_TOLERANCE = 0.02
MAX_PAYOUT_TOLERANCE = 0.10
LEG_WINDOW_CHARS = 160
SAMPLE_CHARS = 240

OVER_WORDS = ("over", "higher", "more")
UNDER_WORDS = ("under", "lower", "less")
NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}

# Where the slip starts and ends in the page text, per app. Underdog's web slip
# was read on 2026-12-09: "Your picks 2", the legs, "Entry amount", then
# "Max 3.5x", "Flex" and the Play button. The other apps are not confirmed yet,
# so they fall back to the whole page.
SLIP_START_MARKERS = {
    "underdog": ("your picks",),
    "prizepicks": ("current lineup", "your lineup"),
    "dabble": ("your picks", "pick slip", "bet slip"),
}
SLIP_REQUIRED = {"underdog"}
LEGS_END_MARKERS = {
    "underdog": ("entry amount",),
}

PAYOUT_PATTERNS = {
    "underdog": (
        r"\bMax\s*~?\s*([\d,]+(?:\.\d+)?)\s*x\b",
        r"\b\d+\s+picks?\s+at\s+([\d,]+(?:\.\d+)?)\s*x\b",
    ),
    "prizepicks": (
        r"\bPower\s*Play\b[^\n]{0,40}?([\d,]+(?:\.\d+)?)\s*x\b",
        r"\b([\d,]+(?:\.\d+)?)\s*x\s*\n?\s*Power\s*Play\b",
    ),
    "dabble": (
        # Seen on the OPPO 2026-12-12: "Payout / All-In / Hit 2 of 2 picks /
        # 2 wins / 3x". Only an all-must-hit row (N of N, N wins) counts.
        r"\bAll[- ]?In\s+Hit\s+(?P<n>\d+)\s+of\s+(?P=n)\s+picks?\s+(?P=n)\s+wins?\s+"
        r"(?P<mult>[\d,]+(?:\.\d+)?)\s*x\b",
        r"\bAll[- ]?In\b[^\n]{0,40}?([\d,]+(?:\.\d+)?)\s*x\b",
        r"\b([\d,]+(?:\.\d+)?)\s*x\s*(?:payout|multiplier)\b",
        r"\b(?:payout|multiplier)\b[^\d\n]{0,20}([\d,]+(?:\.\d+)?)\s*x\b",
    ),
}
MONEY_PATTERN = r"\b(?:to\s+win|payout|pays|returns?)\b\s*:?\s*\$\s*([\d,]+(?:\.\d+)?)"


def _number(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _plain(text: str) -> str:
    """Lowercase with accents removed, so Doncic matches Dončić."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def surname(player_name: str) -> str:
    """Last name without Jr, III and the like."""
    parts = [part for part in _plain(player_name).replace(".", " ").split() if part]
    while len(parts) > 1 and parts[-1] in NAME_SUFFIXES:
        parts.pop()
    return parts[-1] if parts else ""


def visible_text_from_xml(source: str) -> str:
    """Turn an Android page source into the text a person would see."""
    values = re.findall(r'(?:text|content-desc)="([^"]*)"', source or "")
    cleaned = []
    for value in values:
        value = (
            value.replace("&amp;", "&")
            .replace("&quot;", '"')
            .replace("&apos;", "'")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&#10;", "\n")
            .strip()
        )
        if value:
            cleaned.append(value)
    return "\n".join(cleaned)


def expected_multiplier(entry: Mapping[str, Any]) -> float | None:
    """The payout the backend priced this entry at."""
    value = _number(entry.get("payout_multiplier"))
    if value is not None and value > 1:
        return value
    stake = _number(entry.get("stake"))
    payout = _number(entry.get("potential_payout"))
    if stake and payout and payout > stake:
        return payout / stake
    return None


def payout_tolerance(env: Mapping[str, str] | None = None) -> float:
    """How far below the expected payout still counts as the same payout.

    The apps round what they show (3.185 shows as 3.18x), so a small allowance
    is needed. It is capped so a setting cannot wave a repriced slip through.
    """
    env = os.environ if env is None else env
    value = _number(env.get("LIVE_PAYOUT_TOLERANCE"))
    if value is None or value < 0:
        return DEFAULT_PAYOUT_TOLERANCE
    return min(value, MAX_PAYOUT_TOLERANCE)


def slip_region(text: str, platform: str) -> tuple[str, bool]:
    """The slip part of the page text, and whether its start marker was found."""
    text = text or ""
    lowered = text.lower()
    for marker in SLIP_START_MARKERS.get(platform, ()):
        index = lowered.rfind(marker)
        if index >= 0:
            return text[index:], True
    return text, False


def _legs_section(region: str, platform: str) -> str:
    lowered = region.lower()
    for marker in LEGS_END_MARKERS.get(platform, ()):
        index = lowered.find(marker)
        if index > 0:
            return region[:index]
    return region


PICK_COUNT_PATTERNS = {
    "underdog": (r"\byour picks\b\s*\(?\s*(\d{1,2})\b",),
    "prizepicks": (r"\b(\d{1,2})\s*-\s*pick\b",),
}


def picks_on_slip(region: str, platform: str) -> int | None:
    """How many picks the slip says it holds, when it says so."""
    for pattern in PICK_COUNT_PATTERNS.get(platform, ()):
        match = re.search(pattern, region, re.I)
        if match:
            return int(match.group(1))
    return None


def _line_in(text: str, line: float) -> bool:
    if abs(line - round(line)) < 1e-9:
        targets = {str(int(round(line))), f"{line:.1f}"}
    else:
        targets = {f"{line:g}"}
    compact = text.replace(",", "")
    return any(re.search(rf"(?<![\d.]){re.escape(target)}(?![\d.]|x)", compact) for target in targets)


def leg_on_slip(region: str, leg: Mapping[str, Any]) -> bool:
    """True when the slip shows this player with this side and this line."""
    name = surname(str(leg.get("player_name") or ""))
    line = _number(leg.get("line"))
    side = _plain(str(leg.get("side") or ""))
    if side in OVER_WORDS:
        words = OVER_WORDS
    elif side in UNDER_WORDS:
        words = UNDER_WORDS
    else:
        return False
    if not name or line is None:
        return False
    plain = _plain(region)
    start = 0
    while True:
        index = plain.find(name, start)
        if index < 0:
            return False
        window = plain[index : index + LEG_WINDOW_CHARS]
        if _line_in(window, line) and any(re.search(rf"\b{word}\b", window) for word in words):
            return True
        start = index + len(name)


def read_payout_multiplier(region: str, platform: str, stake: float | None = None) -> float | None:
    """The all-must-hit payout the slip shows, as a multiplier."""
    for pattern in PAYOUT_PATTERNS.get(platform, ()):
        match = re.search(pattern, region, re.I)
        if match:
            value = _number(match.groupdict().get("mult") or match.group(1))
            if value is not None and value > 1:
                return value
    if stake and stake > 0:
        match = re.search(MONEY_PATTERN, region, re.I)
        if match:
            amount = _number(match.group(1))
            if amount is not None and amount > stake:
                return amount / stake
    return None


def check_slip(
    entry: Mapping[str, Any],
    text: str,
    platform: str,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compare what is on screen with the entry. ``ok`` is the only go-ahead."""
    legs = list(entry.get("legs") or [])
    region, found = slip_region(text, platform)
    expected = expected_multiplier(entry)
    result: dict[str, Any] = {
        "ok": False,
        "reason": "",
        "expected": expected,
        "shown": None,
        "picks": None,
        "legs_missing": [],
        "slip_found": found,
        "sample": " ".join(region.split())[:SAMPLE_CHARS],
    }
    if platform in SLIP_REQUIRED and not found:
        result["reason"] = "slip_not_found"
        return result

    result["picks"] = picks_on_slip(region, platform)
    if result["picks"] is not None and result["picks"] != len(legs):
        result["reason"] = f"slip_has_{result['picks']}_picks_expected_{len(legs)}"
        return result

    legs_text = _legs_section(region, platform)
    result["legs_missing"] = [
        str(leg.get("player_name") or "?") for leg in legs if not leg_on_slip(legs_text, leg)
    ]
    if result["legs_missing"]:
        result["reason"] = "legs_not_on_slip:" + ",".join(result["legs_missing"])
        return result

    result["shown"] = read_payout_multiplier(region, platform, _number(entry.get("stake")))
    if result["shown"] is None:
        result["reason"] = "payout_unreadable"
        return result
    if expected is None:
        result["reason"] = "expected_payout_unknown"
        return result
    if result["shown"] < expected * (1 - payout_tolerance(env)):
        result["reason"] = f"payout_below_expected:shown={result['shown']:g}:expected={expected:g}"
        return result

    result["ok"] = True
    result["reason"] = "slip_ok"
    return result


def describe(check: Mapping[str, Any], *, with_sample: bool = False) -> str:
    """One short line for the result the Mini posts back."""
    parts = [str(check.get("reason") or "unknown")]
    if check.get("shown") is not None:
        parts.append(f"payout_shown={check['shown']:g}")
    if check.get("expected") is not None:
        parts.append(f"expected={check['expected']:g}")
    if check.get("picks") is not None:
        parts.append(f"picks={check['picks']}")
    if with_sample and check.get("sample"):
        parts.append(f"slip_text=[{check['sample']}]")
    return " ".join(parts)
