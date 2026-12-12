"""Shared helpers for PrizePicks / Underdog Playwright executors."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeout

from slip_checks import check_slip, describe

# Button words per app. Underdog's web board shows Over / Under with the
# pick's multiplier under it (read 2026-12-09). The older words stay as
# fallbacks.
SIDE_LABELS = {
    "underdog": {"over": ("Over", "Higher", "More"), "under": ("Under", "Lower", "Less")},
    "prizepicks": {"over": ("More", "Higher", "Over"), "under": ("Less", "Lower", "Under")},
}
# Waits are tuned for the real sites. Tests shrink them.
WAIT_SCALE = float(os.getenv("EV_PLACER_WAIT_SCALE", "1"))


def pause(page: Page, milliseconds: float) -> None:
    page.wait_for_timeout(max(0.0, milliseconds * WAIT_SCALE))


# One pick card is short. A block longer than this holds several cards.
CARD_TEXT_LIMIT = 700
CARD_CLIMB_LEVELS = 8
STAT_WORDS = {
    "pts": "points",
    "pt": "points",
    "rebs": "rebounds",
    "rbs": "rebounds",
    "reb": "rebounds",
    "asts": "assists",
    "ast": "assists",
    "stls": "steals",
    "blks": "blocks",
    "yds": "yards",
    "tds": "touchdowns",
    "td": "touchdowns",
}


def load_entry() -> dict[str, Any]:
    return json.loads(os.environ.get("ENTRY_JSON", "{}"))


def is_shadow_mode() -> bool:
    return os.getenv("EXECUTION_SHADOW_MODE", "true").lower() in {"1", "true", "yes"}


def stake_amount(entry: dict[str, Any]) -> float:
    return float(entry.get("stake") or os.getenv("LIVE_STAKE", "1"))


def artifacts_dir() -> Path:
    path = Path(os.getenv("EV_BOT_ARTIFACTS", "/tmp/ev-bot-artifacts"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, separators=(",", ":")))


def fail(error: str, *, screenshot: Path | None = None) -> int:
    message = error[:500]
    if screenshot:
        message = f"{message} screenshot={screenshot}"
    emit({"status": "failed", "error": message})
    return 1


def skip_shadow(screenshot: Path, detail: str = "") -> int:
    note = f"shadow_mode {detail}".strip()
    emit({"status": "skipped", "error": f"{note} screenshot={screenshot}"[:500]})
    return 0


def submit_ok(*, ticket_id: str | None, screenshot: Path | None = None) -> int:
    body: dict[str, Any] = {"status": "submitted"}
    if ticket_id:
        body["external_ticket_id"] = ticket_id[:120]
    if screenshot:
        body["confirmation_screenshot"] = str(screenshot)
    emit(body)
    return 0


def normalize_side(side: str) -> str:
    value = (side or "").strip().upper()
    if value in {"OVER", "MORE", "HIGHER"}:
        return "over"
    if value in {"UNDER", "LESS", "LOWER"}:
        return "under"
    raise ValueError(f"unsupported_side:{side}")


def format_line(line: float) -> str:
    if abs(line - round(line)) < 1e-9:
        return str(int(round(line)))
    text = f"{line:.1f}".rstrip("0").rstrip(".")
    return text if "." in text else f"{text}.0"


def line_in_text(text: str, line: float) -> bool:
    target = format_line(line)
    compact = text.replace(",", "")
    patterns = [
        rf"\b{re.escape(target)}\b",
        rf"\b{re.escape(target.replace('.0', ''))}\b",
    ]
    if "." in target:
        whole, frac = target.split(".", 1)
        patterns.append(rf"\b{re.escape(whole)}\.{re.escape(frac)}0+\b")
    return any(re.search(pattern, compact) for pattern in patterns)


def last_name(player_name: str) -> str:
    parts = [part for part in player_name.replace(".", " ").split() if part]
    return parts[-1] if parts else player_name


def browser_launch_kwargs(profile: Path) -> dict[str, Any]:
    headless = os.getenv("PP_HEADLESS", os.getenv("UD_HEADLESS", "false")).lower() in {
        "1",
        "true",
        "yes",
    }
    return {
        "user_data_dir": str(profile),
        "headless": headless,
        "viewport": {"width": 1440, "height": 960},
        "args": ["--disable-blink-features=AutomationControlled"],
    }


def screenshot(page: Page, entry_id: str, platform: str, suffix: str) -> Path:
    path = artifacts_dir() / f"{entry_id}-{platform}-{suffix}.png"
    page.screenshot(path=str(path), full_page=True)
    return path


def ensure_logged_in(page: Page, platform: str) -> str | None:
    url = page.url.lower()
    if any(token in url for token in ("login", "sign-in", "signin", "auth")):
        return "login_required"

    login_patterns = [
        r"log in",
        r"sign in",
        r"create account",
    ]
    for pattern in login_patterns:
        if page.get_by_role("button", name=re.compile(pattern, re.I)).count() > 0:
            # PrizePicks shows Log In even when browsing as guest; only fail if board empty.
            if platform == "prizepicks":
                continue
            return "login_required"

    captcha_markers = ["captcha", "verify you are human", "recaptcha"]
    body = page.locator("body").inner_text(timeout=5000).lower()
    if any(marker in body for marker in captcha_markers):
        return "captcha_required"
    return None


def clear_existing_slip(page: Page) -> bool:
    """Empty the slip. Underdog asks \"Remove all your picks?\" first, so answer that too."""
    for label in ("Remove all", "Clear all", "Clear", "Reset"):
        button = page.get_by_role("button", name=re.compile(rf"^{label}$", re.I))
        if button.count() == 0:
            continue
        try:
            button.first.click(timeout=2000)
            pause(page, 700)
        except PlaywrightTimeout:
            continue
        dialog = page.get_by_role("dialog")
        scope = dialog.last if dialog.count() > 0 else page
        answers = ["Yes, remove all", "Yes, clear all"]
        if dialog.count() > 0:
            answers += ["Remove all", "Clear all", "Confirm", "Yes"]
        for answer in answers:
            confirm = scope.get_by_role("button", name=re.compile(rf"^{re.escape(answer)}$", re.I))
            if confirm.count() == 0:
                continue
            try:
                confirm.last.click(timeout=2000)
                pause(page, 700)
            except PlaywrightTimeout:
                pass
            break
        return True
    return False


STAKE_SELECTORS = [
    "input[name*='amount' i]",
    "input[name*='stake' i]",
    "input[name*='entry' i]",
    "input[placeholder*='amount' i]",
    "input[type='number']",
    "input[inputmode='decimal']",
]


def read_entry_stake(page: Page) -> float | None:
    """The amount now in the entry field, or None when it cannot be read."""
    for selector in STAKE_SELECTORS:
        field = page.locator(selector).first
        if field.count() == 0:
            continue
        try:
            raw = field.input_value(timeout=1500)
        except Exception:  # noqa: BLE001
            continue
        cleaned = re.sub(r"[^0-9.]", "", raw or "")
        if not cleaned:
            continue
        try:
            return float(cleaned)
        except ValueError:
            continue
    return None


def set_entry_stake(page: Page, amount: float) -> None:
    stake_text = format_line(amount) if amount == int(amount) else f"{amount:g}"
    selectors = STAKE_SELECTORS
    for selector in selectors:
        field = page.locator(selector).first
        if field.count() == 0:
            continue
        try:
            field.click(timeout=1500)
            field.fill("")
            field.type(stake_text, delay=40)
            pause(page, 400)
            return
        except PlaywrightTimeout:
            continue

    for label in (f"${stake_text}", stake_text, f"${amount:g}"):
        chip = page.get_by_role("button", name=re.compile(rf"^{re.escape(label)}$", re.I))
        if chip.count() > 0:
            chip.first.click(timeout=2000)
            pause(page, 400)
            return


# Underdog's submit button is just "Play" (read 2026-12-09). It is matched
# as the whole name so "Play again" or a promo does not count.
SUBMIT_FIRST = {"underdog": [r"^\s*play\s*$"]}


def click_submit(page: Page, platform: str = "") -> None:
    patterns = SUBMIT_FIRST.get(platform, []) + [
        r"place entry",
        r"submit entry",
        r"submit pick",
        r"enter entry",
        r"place pick",
        r"submit",
    ]
    for pattern in patterns:
        button = page.get_by_role("button", name=re.compile(pattern, re.I))
        if button.count() == 0:
            continue
        candidate = button.filter(has_not=page.locator("[disabled]")).first
        if candidate.count() == 0:
            candidate = button.first
        candidate.click(timeout=5000)
        pause(page, 2500)
        return
    raise RuntimeError("submit_button_not_found")


def extract_ticket_id(page: Page, entry_id: str, platform: str) -> str:
    text = page.locator("body").inner_text(timeout=5000)
    for pattern in (
        # The id marker is required. Without it "Entry amount" read as ticket "amount".
        r"(?:entry|ticket|slip|confirmation)\s*(?:id|#|no\.?|number)\s*[:#]?\s*([A-Za-z0-9-]{6,})",
        r"#(\d{5,})",
    ):
        match = re.search(pattern, text, re.I)
        if match:
            return match.group(1)[:120]
    return f"{platform}-{entry_id}-{int(time.time())}"


def verify_submission(page: Page) -> str | None:
    text = page.locator("body").inner_text(timeout=5000).lower()
    success_markers = (
        "entry submitted",
        "pick submitted",
        "entry placed",
        "good luck",
        "confirmed",
        "receipt",
    )
    failure_markers = (
        "insufficient",
        "not enough funds",
        "deposit",
        "unable to place",
        "something went wrong",
        "error",
    )
    if any(marker in text for marker in success_markers):
        return None
    if any(marker in text for marker in failure_markers):
        if "insufficient" in text or "not enough funds" in text:
            return "insufficient_balance"
        return "submission_rejected"
    # Some platforms stay on board after submit; treat absence of hard failure as ok.
    return None


def stat_key(text: str) -> frozenset[str]:
    """The stat as a set of words, so "Pts + Rbs + Asts" equals "Pts + Rebs + Asts"."""
    words = re.split(r"[^a-z0-9]+", (text or "").lower())
    return frozenset(STAT_WORDS.get(word, word) for word in words if word)


def stat_matches(block_text: str, stat_hint: str | None) -> bool:
    """True when one line of the card is exactly this stat.

    "Points" must not match a "Points + Rebounds" card: that is a different
    market on the same player.
    """
    if not stat_hint or not stat_hint.strip():
        return True
    target = stat_key(stat_hint)
    for raw in block_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if stat_key(line) == target:
            return True
        without_number = re.sub(r"^[\d.,]+\s*|\s*[\d.,]+$", "", line)
        if without_number != line and stat_key(without_number) == target:
            return True
    return False


def _side_counts(text: str, platform: str) -> tuple[int, int]:
    """How many over buttons and under buttons a block of text holds."""
    labels = SIDE_LABELS.get(platform, SIDE_LABELS["underdog"])

    def count(words: tuple[str, ...]) -> int:
        joined = "|".join(re.escape(word) for word in words)
        pattern = re.compile(rf"^\s*(?:{joined})(?:\s+[\d.]+x)?\s*$", re.I)
        return sum(1 for line in text.splitlines() if pattern.match(line))

    return count(labels["over"]), count(labels["under"])


def _card_from_anchor(
    anchor: Locator,
    line: float,
    stat_hint: str | None,
    platform: str,
) -> Locator | None:
    """Climb from the player's name to the smallest block that is the whole pick card.

    A block with two over buttons holds more than one pick, so the climb
    stops there instead of clicking the first button it finds.
    """
    for depth in range(1, CARD_CLIMB_LEVELS + 1):
        block = anchor.locator(f"xpath=ancestor::*[{depth}]")
        if block.count() == 0:
            return None
        try:
            text = block.first.inner_text(timeout=1500)
        except PlaywrightTimeout:
            return None
        if len(text) > CARD_TEXT_LIMIT:
            return None
        overs, unders = _side_counts(text, platform)
        if overs > 1 or unders > 1:
            return None
        if overs + unders == 0:
            continue
        if not line_in_text(text, line) or not stat_matches(text, stat_hint):
            return None
        return block.first
    return None


def find_player_card(
    page: Page,
    player_name: str,
    line: float,
    stat_hint: str | None,
    platform: str = "underdog",
) -> Locator | None:
    names = [player_name.strip()]
    if "." in player_name:
        names.append(player_name.replace(".", ""))
    names.append(last_name(player_name))

    seen: set[str] = set()
    for name in names:
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        hits = page.get_by_text(name, exact=False)
        for index in range(min(hits.count(), 12)):
            card = _card_from_anchor(hits.nth(index), line, stat_hint, platform)
            if card is not None:
                return card
    return None


def search_player(page: Page, player_name: str) -> bool:
    """Type the player into the board's search box. False when there is no box."""
    boxes = (
        page.get_by_placeholder(re.compile(r"find .*player|search", re.I)),
        page.get_by_role("searchbox"),
        page.locator("input[type='search']"),
    )
    for box in boxes:
        if box.count() == 0:
            continue
        try:
            box.first.click(timeout=2000)
            box.first.fill(player_name)
            pause(page, 1500)
            return True
        except PlaywrightTimeout:
            continue
    return False


def select_legs(
    page: Page,
    legs: list[dict[str, Any]],
    *,
    platform: str,
    verify_only: bool = False,
) -> list[str]:
    errors: list[str] = []

    for leg in legs:
        player = leg.get("player_name", "")
        if not player:
            errors.append("blank_player")
            continue
        try:
            side = normalize_side(str(leg.get("side", "")))
            line = float(leg.get("line"))
        except (TypeError, ValueError):
            errors.append(f"invalid_leg:{player}")
            continue

        card = find_player_card(page, player, line, leg.get("stat_type"), platform)
        if card is None and search_player(page, player):
            card = find_player_card(page, player, line, leg.get("stat_type"), platform)
        if card is None:
            errors.append(player)
            continue
        if verify_only:
            continue
        try:
            click_side_button(card, side, platform)
            pause(page, 900)
        except RuntimeError:
            errors.append(f"{player}:{side}")

    return errors


def click_side_button(container: Locator, side: str, platform: str = "underdog") -> None:
    labels = SIDE_LABELS.get(platform, SIDE_LABELS["underdog"])[side]
    for label in labels:
        with_price = re.compile(rf"^\s*{re.escape(label)}(\s+[\d.]+x)?\s*$", re.I)
        button = container.get_by_role("button", name=with_price)
        if button.count() > 0:
            button.first.click(timeout=4000)
            return
        word = container.get_by_text(re.compile(rf"^\s*{re.escape(label)}\s*$", re.I))
        if word.count() > 0:
            word.first.click(timeout=4000)
            return
    joined = "|".join(labels)
    raise RuntimeError(f"side_button_not_found:{side}:{joined}")


def select_standard_payout(page: Page, platform: str) -> None:
    """Pick the all-must-hit payout. The entry was priced on it.

    Only a button that shows a multiplier is clicked ("Max 3.5x"). A bare
    "Max" could be a max-stake button on some app, so it is left alone.
    """
    if platform != "underdog":
        return
    choice = page.get_by_role("button", name=re.compile(r"^\s*Max\s*~?[\d.,]+x\s*$", re.I))
    if choice.count() == 0:
        return
    try:
        choice.first.click(timeout=2000)
        pause(page, 400)
    except PlaywrightTimeout:
        pass


def slip_text(page: Page) -> str:
    return page.locator("body").inner_text(timeout=5000)


def place_web_entry(*, platform: str, tag: str, board_url: str, profile: Path) -> int:
    """Build the slip, check it, and submit only when every check passes.

    Shadow builds the same slip, reports what the check saw, clears the slip
    and stops. It never types a stake and never reaches Submit.
    """
    entry = load_entry()
    shadow = is_shadow_mode()
    entry_id = str(entry.get("id") or "entry")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return fail("playwright not installed; run: pip install playwright && playwright install chromium")

    legs = entry.get("legs") or []
    if len(legs) < 2:
        return fail("entry requires 2 legs")

    profile.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(**browser_launch_kwargs(profile))
        page = context.new_page()
        try:
            page.goto(board_url, wait_until="domcontentloaded", timeout=90000)
            pause(page, 3500)

            auth_error = ensure_logged_in(page, platform)
            if auth_error:
                shot = screenshot(page, entry_id, tag, "auth")
                return fail(auth_error, screenshot=shot)

            clear_existing_slip(page)
            missing = select_legs(page, legs, platform=platform, verify_only=False)
            if missing:
                shot = screenshot(page, entry_id, tag, "preflight")
                clear_existing_slip(page)
                return fail(f"players_not_found:{','.join(missing)}", screenshot=shot)

            select_standard_payout(page, platform)
            check = check_slip(entry, slip_text(page), platform)
            shot = screenshot(page, entry_id, tag, "preflight")

            if shadow:
                clear_existing_slip(page)
                return skip_shadow(shot, describe(check, with_sample=not check["ok"]))

            if check["reason"] not in {"slip_ok", "payout_unreadable"}:
                clear_existing_slip(page)
                return fail(describe(check, with_sample=True), screenshot=shot)

            stake = stake_amount(entry)
            set_entry_stake(page, stake)
            shown_stake = read_entry_stake(page)
            check = check_slip(entry, slip_text(page), platform)
            pre_shot = screenshot(page, entry_id, tag, "pre-submit")
            if shown_stake is None or abs(shown_stake - stake) > 0.005:
                clear_existing_slip(page)
                return fail(f"stake_not_confirmed:shown={shown_stake}:expected={stake:g}", screenshot=pre_shot)
            if not check["ok"]:
                clear_existing_slip(page)
                return fail(describe(check, with_sample=True), screenshot=pre_shot)

            click_submit(page, platform)
            post_shot = screenshot(page, entry_id, tag, "post-submit")

            submit_error = verify_submission(page)
            if submit_error:
                return fail(submit_error, screenshot=post_shot)

            ticket_id = extract_ticket_id(page, entry_id, tag)
            return submit_ok(ticket_id=ticket_id, screenshot=post_shot)
        except Exception as exc:  # noqa: BLE001
            shot = screenshot(page, entry_id, tag, "error")
            return fail(str(exc), screenshot=shot)
        finally:
            context.close()
