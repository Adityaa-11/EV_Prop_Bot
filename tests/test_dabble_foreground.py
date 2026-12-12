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
