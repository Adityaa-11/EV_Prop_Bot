#!/usr/bin/env python3
"""Drive the official Dabble Android app from ENTRY_JSON. Hermes does not change EV."""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dfs_common import (
    artifacts_dir,
    fail,
    format_line,
    is_shadow_mode,
    last_name,
    line_in_text,
    load_entry,
    normalize_side,
    skip_shadow,
    stake_amount,
    submit_ok,
)

from slip_checks import check_slip, describe, visible_text_from_xml

from dabble_android import (
    APPIUM_SERVER_URL,
    MARKET_INFO_ID,
    MARKET_LESS_ID,
    MARKET_MORE_ID,
    PLAY_TAB_DESCRIPTION,
    SEARCH_BAR_LABELS,
    SEARCH_INPUT_ID,
    SEARCH_NAV_ID,
    DABBLE_PACKAGE,
    DISMISS_DESCRIPTIONS,
    DISMISS_LABELS,
    LOGIN_MARKERS,
    OVER_LABELS,
    OVERLAY_ONLY_DISMISS_LABELS,
    SEARCH_DESCRIPTIONS,
    SEARCH_LABELS,
    SUBMIT_LABELS,
    UNDER_LABELS,
    appium_options,
    dabble_side_label,
    hardware_report,
    overlay_detected,
)


RUN_TIMEOUT_SECONDS = float(os.getenv("DABBLE_RUN_TIMEOUT_SECONDS", "120"))
_run_deadline: float | None = None


def start_run_clock(seconds: float = RUN_TIMEOUT_SECONDS) -> None:
    """Fail the whole run after `seconds` instead of hanging on a stuck screen."""
    global _run_deadline
    _run_deadline = time.time() + seconds


def check_run_clock() -> None:
    if _run_deadline is not None and time.time() > _run_deadline:
        raise RuntimeError("dabble_run_timeout")


def current_package(driver: Any) -> str:
    try:
        return str(driver.current_package or "")
    except Exception:
        return ""


def dabble_in_front(driver: Any) -> bool:
    return current_package(driver) == DABBLE_PACKAGE


def ensure_dabble_front(driver: Any) -> None:
    """Bring Dabble back if the phone switched apps (ColorOS battery screen, a
    system dialog). Raise rather than tap anything outside Dabble."""
    check_run_clock()
    if dabble_in_front(driver):
        return
    _press_back(driver)
    if dabble_in_front(driver):
        return
    try:
        driver.activate_app(DABBLE_PACKAGE)
        time.sleep(2.0)
    except Exception:
        pass
    if not dabble_in_front(driver):
        raise RuntimeError(f"dabble_not_in_foreground:{current_package(driver) or 'unknown'}")


def screenshot_driver(driver: Any, entry_id: str, suffix: str) -> Path:
    path = artifacts_dir() / f"{entry_id}-dabble-{suffix}.png"
    driver.get_screenshot_as_file(str(path))
    return path


def _escape_ui(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace('"', '\\"')


def _click_ui_selector(driver: Any, selector: str) -> bool:
    from appium.webdriver.common.appiumby import AppiumBy

    try:
        el = driver.find_element(AppiumBy.ANDROID_UIAUTOMATOR, selector)
        el.click()
        time.sleep(0.5)
        return True
    except Exception:
        return False


def _click_label(driver: Any, label: str) -> bool:
    escaped = _escape_ui(label)
    selectors = (
        f'new UiSelector().clickable(true).text("{escaped}")',
        f'new UiSelector().text("{escaped}")',
        f'new UiSelector().clickable(true).textContains("{escaped}")',
        f'new UiSelector().textContains("{escaped}")',
        # Dabble names most controls by content-desc, e.g. "More, 1.1x".
        f'new UiSelector().clickable(true).description("{escaped}")',
        f'new UiSelector().clickable(true).descriptionStartsWith("{escaped},")',
    )
    return any(_click_ui_selector(driver, selector) for selector in selectors)


def _click_description(driver: Any, description: str) -> bool:
    escaped = _escape_ui(description)
    selectors = (
        f'new UiSelector().clickable(true).descriptionContains("{escaped}")',
        f'new UiSelector().descriptionContains("{escaped}")',
    )
    return any(_click_ui_selector(driver, selector) for selector in selectors)


def label_on_page(page: str, label: str) -> bool:
    """True when a text or content-desc value holds `label` as whole words."""
    pattern = r'(?:text|content-desc)="[^"]*(?<![A-Za-z])%s(?![A-Za-z])' % re.escape(label)
    return re.search(pattern, page or "", flags=re.IGNORECASE) is not None


def wait_click_text(driver: Any, labels: tuple[str, ...] | list[str], timeout: float = 4.0) -> bool:
    """Tap the first label that is on screen. One page read per round.

    Reading Dabble's page takes about 5 s, so labels that are not on the page
    are skipped without asking the phone again.
    """
    deadline = time.time() + timeout
    while True:
        page = _page_text(driver)
        for label in labels:
            if label_on_page(page, label) and _click_label(driver, label):
                return True
        if time.time() >= deadline:
            return False
        time.sleep(0.3)


def _has_text(driver: Any, label: str) -> bool:
    from appium.webdriver.common.appiumby import AppiumBy

    try:
        driver.find_element(
            AppiumBy.ANDROID_UIAUTOMATOR,
            f'new UiSelector().textContains("{label}")',
        )
        return True
    except Exception:
        return False


def _page_text(driver: Any) -> str:
    try:
        return driver.page_source or ""
    except Exception:
        return ""


def _press_back(driver: Any) -> bool:
    try:
        driver.back()
        time.sleep(0.6)
        return True
    except Exception:
        return False


def dismiss_noise(driver: Any) -> None:
    """Clear referral, rating, permission, and what's-new sheets. Never taps Submit.

    One page read per pass (about 5 s on Dabble). Only labels that are on that
    page are tapped, so a clean screen costs one read and nothing else.
    """
    backed = False
    for _ in range(4):
        # Never let "Allow" or "Close" land on a system dialog or another app.
        ensure_dabble_front(driver)
        page = _page_text(driver)
        # On Dabble's search screen "Close" and "dismiss" belong to the search
        # bar itself. Tapping them closed our own search (search_unavailable).
        on_search = SEARCH_INPUT_ID in page
        clicked = False
        for label in DISMISS_LABELS:
            if on_search and label in SEARCH_BAR_LABELS:
                continue
            if label_on_page(page, label) and _click_label(driver, label):
                clicked = True
                break
        if not clicked and not on_search:
            for description in DISMISS_DESCRIPTIONS:
                if label_on_page(page, description) and _click_description(driver, description):
                    clicked = True
                    break
        if not clicked and overlay_detected(page):
            for label in OVERLAY_ONLY_DISMISS_LABELS:
                if label_on_page(page, label) and _click_label(driver, label):
                    clicked = True
                    break
            if not clicked and not backed:
                text = page.lower()
                if not any(marker in text for marker in LOGIN_MARKERS):
                    clicked = _press_back(driver)
                    backed = True
        if not clicked:
            break


def ensure_logged_in(driver: Any) -> str | None:
    text = _page_text(driver).lower()
    if any(marker in text for marker in LOGIN_MARKERS):
        if "all-in" not in text and "more" not in text:
            return "login_required"
    return None


def _click_accessibility_id(driver: Any, value: str) -> bool:
    from appium.webdriver.common.appiumby import AppiumBy

    try:
        driver.find_element(AppiumBy.ACCESSIBILITY_ID, value).click()
        time.sleep(0.5)
        return True
    except Exception:
        return False


def _click_resource_id(driver: Any, resource_id: str) -> bool:
    return _click_ui_selector(driver, f'new UiSelector().resourceId("{_escape_ui(resource_id)}")')


def open_search(driver: Any) -> None:
    """Dabble's player search lives on the Play tab, behind search-navItem."""
    from appium.webdriver.common.appiumby import AppiumBy

    dismiss_noise(driver)
    ensure_dabble_front(driver)
    if SEARCH_INPUT_ID in _page_text(driver):
        return
    _click_accessibility_id(driver, PLAY_TAB_DESCRIPTION)
    time.sleep(1.5)
    ensure_dabble_front(driver)
    if not _click_resource_id(driver, SEARCH_NAV_ID):
        if not wait_click_text(driver, SEARCH_LABELS, timeout=3):
            for description in SEARCH_DESCRIPTIONS:
                if _click_description(driver, description):
                    break
    time.sleep(1.0)
    try:
        field = driver.find_element(AppiumBy.CLASS_NAME, "android.widget.EditText")
        field.click()
    except Exception:
        pass


def open_player(driver: Any, player: str) -> bool:
    """Search results list players only. Tap the player to see lines and sides.

    A result works like a toggle: tapping an already open player closes its
    lines. So check for market rows after the tap, and tap once more if none.
    """
    ensure_dabble_front(driver)
    escaped = _escape_ui(player.strip())
    selectors = (
        f'new UiSelector().clickable(true).descriptionStartsWith("{escaped},")',
        f'new UiSelector().clickable(true).descriptionStartsWith("{escaped}")',
    )
    for _attempt in range(2):
        if not any(_click_ui_selector(driver, selector) for selector in selectors):
            return False
        time.sleep(2.0)
        if MARKET_INFO_ID in _page_text(driver):
            return True
    return False


def type_search(driver: Any, query: str) -> None:
    from appium.webdriver.common.appiumby import AppiumBy

    try:
        field = driver.find_element(AppiumBy.CLASS_NAME, "android.widget.EditText")
        field.clear()
        field.send_keys(query)
        time.sleep(1.2)
    except Exception as exc:
        raise RuntimeError(f"search_unavailable:{query}") from exc


def find_player_source(driver: Any, player: str, line: float, stat_hint: str | None) -> str | None:
    names = [player.strip(), last_name(player)]
    source = _page_text(driver)
    lowered = source.lower()
    stat_ok = True
    if stat_hint:
        tokens = [token for token in stat_hint.lower().split() if len(token) > 3]
        if tokens:
            stat_ok = any(token in lowered for token in tokens[:2])
    for name in names:
        if name and name.lower() in lowered and line_in_text(source, line) and stat_ok:
            return source
    return None


def _bounds(element: Any) -> tuple[int, int, int, int] | None:
    try:
        raw = element.get_attribute("bounds") or ""
    except Exception:
        return None
    nums = [int(n) for n in re.findall(r"-?\d+", raw)]
    return (nums[0], nums[1], nums[2], nums[3]) if len(nums) == 4 else None


def market_row_matches(description: str, line: float, stat_hint: str | None) -> bool:
    """`283.5 Passing Yds. Show alternate lines` matches line 283.5, 'Passing Yds'."""
    text = description or ""
    if not line_in_text(text, line):
        return False
    tokens = [token for token in (stat_hint or "").lower().split() if len(token) > 3]
    return not tokens or any(token in text.lower() for token in tokens[:2])


def pick_side_button(rows: list[tuple[str, tuple[int, int, int, int] | None]],
                     buttons: list[tuple[Any, tuple[int, int, int, int] | None]],
                     line: float, stat_hint: str | None) -> Any | None:
    """Return the side button on the same row as the one matching market.

    None when no market matches or more than one does, so we never guess.
    """
    matches = [box for desc, box in rows if box and market_row_matches(desc, line, stat_hint)]
    if len(matches) != 1:
        return None
    top, bottom = matches[0][1], matches[0][3]
    for button, box in buttons:
        if box and top <= (box[1] + box[3]) / 2 <= bottom:
            return button
    return None


def tap_side(driver: Any, side: str, line: float, stat_hint: str | None) -> bool:
    from appium.webdriver.common.appiumby import AppiumBy

    ensure_dabble_front(driver)
    side_id = MARKET_MORE_ID if side == "over" else MARKET_LESS_ID
    try:
        infos = driver.find_elements(
            AppiumBy.ANDROID_UIAUTOMATOR, f'new UiSelector().resourceId("{MARKET_INFO_ID}")'
        )
        sides = driver.find_elements(
            AppiumBy.ANDROID_UIAUTOMATOR, f'new UiSelector().resourceId("{side_id}")'
        )
    except Exception:
        return False
    rows = [(el.get_attribute("content-desc") or "", _bounds(el)) for el in infos]
    buttons = [(el, _bounds(el)) for el in sides]
    button = pick_side_button(rows, buttons, line, stat_hint)
    if button is None:
        return False
    button.click()
    time.sleep(0.8)
    return True


def set_stake(driver: Any, amount: float) -> None:
    from appium.webdriver.common.appiumby import AppiumBy

    stake_text = format_line(amount) if amount == int(amount) else f"{amount:g}"
    ensure_dabble_front(driver)
    try:
        fields = driver.find_elements(AppiumBy.CLASS_NAME, "android.widget.EditText")
        for field in fields:
            try:
                if (field.get_attribute("resource-id") or "").endswith(SEARCH_INPUT_ID):
                    continue
                field.clear()
                field.send_keys(stake_text)
                time.sleep(0.4)
                return
            except Exception:
                continue
    except Exception:
        pass
    wait_click_text(driver, (f"${stake_text}", stake_text), timeout=2)


def click_submit(driver: Any) -> None:
    ensure_dabble_front(driver)
    if not wait_click_text(driver, SUBMIT_LABELS, timeout=6):
        raise RuntimeError("submit_button_not_found")


def select_legs(driver: Any, legs: list[dict[str, Any]], *, verify_only: bool) -> list[str]:
    errors: list[str] = []
    for index, leg in enumerate(legs):
        player = str(leg.get("player_name") or "")
        if not player:
            errors.append("blank_player")
            continue
        try:
            side = normalize_side(str(leg.get("side", "")))
            line = float(leg.get("line"))
        except (TypeError, ValueError):
            errors.append(f"invalid_leg:{player}")
            continue
        open_search(driver)
        ensure_dabble_front(driver)
        type_search(driver, player)
        if not open_player(driver, player):
            errors.append(player)
            continue
        source = find_player_source(driver, player, line, leg.get("stat_type"))
        if source is None:
            errors.append(player)
            continue
        if verify_only:
            continue
        if not tap_side(driver, side, line, leg.get("stat_type")):
            errors.append(f"{player}:{dabble_side_label(leg.get('side', ''))}")
    return errors


CLEAR_LABELS = ("Clear all", "Remove all", "Clear")
LEG_FAILURES = ("legs_not_on_slip", "slip_has_", "slip_not_found")


def slip_check(driver: Any, entry: dict[str, Any]) -> dict[str, Any]:
    """Read the screen and compare it with the entry. See slip_checks.check_slip."""
    return check_slip(entry, visible_text_from_xml(_page_text(driver)), "dabble")


def shadow_builds_slip() -> bool:
    """Opt in to tapping the picks in shadow, so the slip text can be read.

    Off by default: the plain shadow pass only searches for the players.
    """
    return os.getenv("DABBLE_SHADOW_BUILD_SLIP", "false").lower() in {"1", "true", "yes"}


VIEW_SLIP_PATTERN = re.compile(r"^View \d+ Picks?$")


def open_slip(driver: Any) -> bool:
    """Hide the keyboard and open the slip ("View 2 Picks" in the bottom bar).

    Seen on the OPPO 2026-12-12: after tapping picks the slip stays closed and
    the keyboard covers the bar, so reading the page found no slip at all.
    Taps only an element whose whole label is "View N Picks".
    """
    from appium.webdriver.common.appiumby import AppiumBy

    ensure_dabble_front(driver)
    try:
        driver.hide_keyboard()
        time.sleep(0.8)
    except Exception:
        pass
    for attribute in ("description", "text"):
        try:
            element = driver.find_element(
                AppiumBy.ANDROID_UIAUTOMATOR, f'new UiSelector().{attribute}StartsWith("View ")'
            )
        except Exception:
            continue
        label = (element.get_attribute("content-desc") or element.text or "").strip()
        if VIEW_SLIP_PATTERN.match(label):
            element.click()
            time.sleep(2.0)
            dismiss_noise(driver)
            return True
    return False


def clear_slip(driver: Any) -> bool:
    ensure_dabble_front(driver)
    return wait_click_text(driver, CLEAR_LABELS, timeout=2)


def connect_driver() -> Any:
    try:
        from appium import webdriver
        from appium.options.android import UiAutomator2Options
    except ImportError as exc:
        raise RuntimeError(
            "appium_not_installed; pip install Appium-Python-Client"
        ) from exc

    options = UiAutomator2Options()
    for key, value in appium_options().items():
        options.set_capability(key, value)
    return webdriver.Remote(APPIUM_SERVER_URL, options=options)


def main() -> int:
    entry = load_entry()
    shadow = is_shadow_mode()
    entry_id = str(entry.get("id") or "entry")
    legs = entry.get("legs") or []
    if len(legs) < 2:
        return fail("entry requires 2 legs")

    gate = hardware_report()
    if not gate.get("ok"):
        return fail("android_hardware_gate:" + ",".join(gate.get("errors") or ["unknown"]))

    driver = None
    try:
        driver = connect_driver()
        # Session start on the OPPO takes 20-30 s. Time the run, not the setup.
        start_run_clock()
        driver.activate_app(DABBLE_PACKAGE)
        time.sleep(2.5)
        dismiss_noise(driver)

        auth_error = ensure_logged_in(driver)
        if auth_error:
            shot = screenshot_driver(driver, entry_id, "auth")
            return fail(auth_error, screenshot=shot)

        missing = select_legs(driver, legs, verify_only=True)
        shot = screenshot_driver(driver, entry_id, "preflight")
        if missing:
            extra = ":overlay_still_present" if overlay_detected(_page_text(driver)) else ""
            return fail(f"players_not_found{extra}:{','.join(missing)}", screenshot=shot)

        if shadow and not shadow_builds_slip():
            return skip_shadow(shot)

        missing = select_legs(driver, legs, verify_only=False)
        if missing:
            shot = screenshot_driver(driver, entry_id, "missing")
            return fail(f"players_not_found:{','.join(missing)}", screenshot=shot)
        if not open_slip(driver):
            shot = screenshot_driver(driver, entry_id, "slip-closed")
            clear_slip(driver)
            return fail("slip_not_opened", screenshot=shot)

        check = slip_check(driver, entry)
        if shadow:
            # Picks are tapped so the slip can be read. No stake, no Submit.
            shot = screenshot_driver(driver, entry_id, "slip")
            cleared = clear_slip(driver)
            note = describe(check, with_sample=True)
            return skip_shadow(shot, note if cleared else f"slip_not_cleared {note}")
        if check["reason"].startswith(LEG_FAILURES):
            shot = screenshot_driver(driver, entry_id, "slip-check")
            clear_slip(driver)
            return fail(describe(check, with_sample=True), screenshot=shot)

        set_stake(driver, stake_amount(entry))
        check = slip_check(driver, entry)
        pre_shot = screenshot_driver(driver, entry_id, "pre-submit")
        if not check["ok"]:
            # Wrong picks, an unreadable payout or a payout below the priced one.
            clear_slip(driver)
            return fail(describe(check, with_sample=True), screenshot=pre_shot)
        click_submit(driver)
        post_shot = screenshot_driver(driver, entry_id, "post-submit")
        return submit_ok(
            ticket_id=f"dabble-{entry_id}-{int(time.time())}",
            screenshot=post_shot,
        )
    except Exception as exc:  # noqa: BLE001
        shot = None
        if driver is not None:
            try:
                shot = screenshot_driver(driver, entry_id, "error")
            except Exception:
                shot = None
        return fail(str(exc), screenshot=shot)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
