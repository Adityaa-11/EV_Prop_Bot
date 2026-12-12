"""Dabble placer stays inside the Dabble app and fails fast instead of hanging."""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "hermes" / "skills" / "place-dfs-entry" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import place_dabble  # noqa: E402
from dabble_android import DABBLE_PACKAGE  # noqa: E402

BATTERY = "com.oplus.battery"


class FakeDriver:
    """Records calls. `packages` is what current_package returns, in order."""

    def __init__(self, packages, *, back_restores=False, activate_restores=True):
        self._packages = list(packages)
        self.back_restores = back_restores
        self.activate_restores = activate_restores
        self.backs = 0
        self.activations = 0
        self.clicks = 0

    @property
    def current_package(self):
        if len(self._packages) > 1:
            return self._packages.pop(0)
        return self._packages[0]

    def back(self):
        self.backs += 1
        if self.back_restores:
            self._packages = [DABBLE_PACKAGE]

    def activate_app(self, package):
        self.activations += 1
        if self.activate_restores and package == DABBLE_PACKAGE:
            self._packages = [DABBLE_PACKAGE]


class ForegroundGuardTests(unittest.TestCase):
    def setUp(self):
        place_dabble._run_deadline = None
        patcher = mock.patch.object(place_dabble.time, "sleep", lambda _s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dabble_already_in_front_does_nothing(self):
        driver = FakeDriver([DABBLE_PACKAGE])
        place_dabble.ensure_dabble_front(driver)
        self.assertEqual((driver.backs, driver.activations), (0, 0))

    def test_battery_screen_is_closed_with_back(self):
        driver = FakeDriver([BATTERY], back_restores=True)
        place_dabble.ensure_dabble_front(driver)
        self.assertEqual((driver.backs, driver.activations), (1, 0))

    def test_dabble_is_reopened_when_back_is_not_enough(self):
        driver = FakeDriver([BATTERY], back_restores=False, activate_restores=True)
        place_dabble.ensure_dabble_front(driver)
        self.assertEqual((driver.backs, driver.activations), (1, 1))

    def test_raises_when_dabble_cannot_be_brought_back(self):
        driver = FakeDriver([BATTERY], back_restores=False, activate_restores=False)
        with self.assertRaisesRegex(RuntimeError, "dabble_not_in_foreground:com.oplus.battery"):
            place_dabble.ensure_dabble_front(driver)

    def test_dismiss_noise_never_taps_outside_dabble(self):
        driver = FakeDriver([BATTERY], back_restores=False, activate_restores=False)
        with mock.patch.object(place_dabble, "wait_click_text") as clicker, \
                mock.patch.object(place_dabble, "_click_description") as describer:
            with self.assertRaises(RuntimeError):
                place_dabble.dismiss_noise(driver)
        clicker.assert_not_called()
        describer.assert_not_called()

    def test_submit_is_not_tapped_outside_dabble(self):
        driver = FakeDriver([BATTERY], back_restores=False, activate_restores=False)
        with mock.patch.object(place_dabble, "wait_click_text") as clicker:
            with self.assertRaises(RuntimeError):
                place_dabble.click_submit(driver)
        clicker.assert_not_called()

    def test_run_clock_stops_a_stuck_run(self):
        place_dabble._run_deadline = time.time() - 1
        driver = FakeDriver([DABBLE_PACKAGE])
        with self.assertRaisesRegex(RuntimeError, "dabble_run_timeout"):
            place_dabble.ensure_dabble_front(driver)

    def test_default_time_limit_is_two_minutes(self):
        self.assertEqual(place_dabble.RUN_TIMEOUT_SECONDS, 120.0)


if __name__ == "__main__":
    unittest.main()


class MarketRowTests(unittest.TestCase):
    """Rows as read from Goff's Dabble page on the OPPO, 2026-12-12."""

    ROWS = [
        ("283.5 Passing Yds. Show alternate lines", (56, 665, 368, 745)),
        ("2.5 Rushing Yds. Show alternate lines", (56, 779, 300, 859)),
    ]
    MORE = [("more-pass", (528, 669, 664, 741)), ("more-rush", (528, 783, 664, 855))]

    def test_taps_the_button_on_the_matching_row(self):
        button = place_dabble.pick_side_button(self.ROWS, self.MORE, 283.5, "Passing Yds")
        self.assertEqual(button, "more-pass")

    def test_second_row(self):
        button = place_dabble.pick_side_button(self.ROWS, self.MORE, 2.5, "Rushing Yds")
        self.assertEqual(button, "more-rush")

    def test_wrong_line_taps_nothing(self):
        self.assertIsNone(place_dabble.pick_side_button(self.ROWS, self.MORE, 280.5, "Passing Yds"))

    def test_wrong_stat_taps_nothing(self):
        self.assertIsNone(place_dabble.pick_side_button(self.ROWS, self.MORE, 283.5, "Rushing Yds"))

    def test_two_matching_rows_tap_nothing(self):
        rows = self.ROWS + [("283.5 Passing Yds. Show alternate lines", (56, 900, 368, 980))]
        self.assertIsNone(place_dabble.pick_side_button(rows, self.MORE, 283.5, "Passing Yds"))


class SearchScreenDismissTests(unittest.TestCase):
    def setUp(self):
        place_dabble._run_deadline = None
        patcher = mock.patch.object(place_dabble.time, "sleep", lambda _s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dismiss_does_not_close_our_own_search_bar(self):
        driver = FakeDriver([DABBLE_PACKAGE])
        page = ('<node resource-id="searchInput" text="Search player or team"/>'
                '<node content-desc="Close"/><node content-desc="dismiss"/>')
        with mock.patch.object(place_dabble, "_page_text", return_value=page), \
                mock.patch.object(place_dabble, "_click_label", return_value=True) as clicker, \
                mock.patch.object(place_dabble, "_click_description", return_value=True) as describer:
            place_dabble.dismiss_noise(driver)
        clicker.assert_not_called()
        describer.assert_not_called()

    def test_real_popup_label_is_tapped_once_per_pass(self):
        driver = FakeDriver([DABBLE_PACKAGE])
        pages = iter(['<node text="Maybe later"/>', '<node text="Feed"/>'])
        with mock.patch.object(place_dabble, "_page_text", side_effect=lambda _d: next(pages)), \
                mock.patch.object(place_dabble, "_click_label", return_value=True) as clicker:
            place_dabble.dismiss_noise(driver)
        clicker.assert_called_once_with(driver, "Maybe later")


class PermanentBannerTests(unittest.TestCase):
    HOME = (
        '<hierarchy><node resource-id="priority-banner" content-desc="Score $10 to Play">'
        '<node text="Refer a friend"/></node>'
        '<node resource-id="refer-a-friend-button" content-desc="Refer a Friend"/>'
        '<node content-desc="Play"/></hierarchy>'
    )

    def test_home_banner_is_not_an_overlay(self):
        from dabble_android import overlay_detected
        self.assertFalse(overlay_detected(self.HOME))

    def test_real_referral_popup_is_still_an_overlay(self):
        from dabble_android import overlay_detected
        popup = self.HOME.replace("</hierarchy>", '<node text="Invite a friend and earn a bonus"/></hierarchy>')
        self.assertTrue(overlay_detected(popup))

    def test_appium_does_not_wait_for_an_idle_screen(self):
        from dabble_android import appium_options
        self.assertEqual(appium_options().get("waitForIdleTimeout"), 0)


class LabelOnPageTests(unittest.TestCase):
    def test_matches_text_and_content_desc_whole_words(self):
        page = '<a text="Maybe later"/><b content-desc="More, 1.1x"/>'
        self.assertTrue(place_dabble.label_on_page(page, "Maybe later"))
        self.assertTrue(place_dabble.label_on_page(page, "More"))

    def test_ok_does_not_match_inside_words(self):
        page = '<a text="Book your picks"/><b content-desc="Look"/>'
        self.assertFalse(place_dabble.label_on_page(page, "OK"))

    def test_absent_label_costs_no_phone_lookup(self):
        driver = FakeDriver([DABBLE_PACKAGE])
        with mock.patch.object(place_dabble, "_page_text", return_value='<a text="Feed"/>'), \
                mock.patch.object(place_dabble, "_click_label") as clicker, \
                mock.patch.object(place_dabble.time, "sleep", lambda _s: None):
            self.assertFalse(place_dabble.wait_click_text(driver, ("Skip", "Allow"), timeout=0))
        clicker.assert_not_called()


class OpenSlipLabelTests(unittest.TestCase):
    def test_only_the_view_picks_bar_matches(self):
        pattern = place_dabble.VIEW_SLIP_PATTERN
        self.assertTrue(pattern.match("View 2 Picks"))
        self.assertTrue(pattern.match("View 1 Pick"))
        self.assertFalse(pattern.match("View Fixture"))
        self.assertFalse(pattern.match("View 2 Picks and Place Entry"))


class DabbleSlipPayoutTests(unittest.TestCase):
    """Text of the real Dabble slip read on the OPPO, 2026-12-12."""

    SLIP = (
        "$35.00\nDeposit Funds\nPicks\nPending\nResulted\n"
        "TENNESSEE TITANS @ DETROIT LIONS\nJared Goff (DET-QB)\n283.5 Passing Yds\nLess\nMore\n"
        "KANSAS CITY CHIEFS @ CINCINNATI BENGALS\nJoe Burrow (CIN-QB)\n274.5 Passing Yds\nLess\nMore\n"
        "Payout\nAll-In\nHit 2 of 2 picks\n2 wins\n3x\n$ 0.00\nPayout\nTBC\nClear\nPlace Entry"
    )
    ENTRY = {
        "stake": 1.0,
        "payout_multiplier": 3.0,
        "legs": [
            {"player_name": "Jared Goff", "side": "OVER", "line": 283.5, "stat_type": "Passing Yds"},
            {"player_name": "Joe Burrow", "side": "OVER", "line": 274.5, "stat_type": "Passing Yds"},
        ],
    }

    def test_reads_three_x_from_the_all_in_row(self):
        from slip_checks import read_payout_multiplier
        self.assertEqual(read_payout_multiplier(self.SLIP, "dabble"), 3.0)

    def test_partial_hit_row_is_not_the_payout(self):
        from slip_checks import read_payout_multiplier
        self.assertIsNone(read_payout_multiplier("All-In\nHit 2 of 3 picks\n2 wins\n1.5x", "dabble"))

    def test_real_slip_passes_the_full_check(self):
        from slip_checks import check_slip
        result = check_slip(self.ENTRY, self.SLIP, "dabble")
        self.assertTrue(result["ok"], result)
