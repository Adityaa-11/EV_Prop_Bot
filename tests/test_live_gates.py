"""Who may place: the server's app allowlist and the Mini's own shadow lock."""

from __future__ import annotations

import asyncio
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "hermes" / "skills" / "place-dfs-entry" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import api  # noqa: E402
from run_executor import entry_age_minutes, shadow_requested, stale_for_live  # noqa: E402


class LiveAllowlistTests(unittest.TestCase):
    def test_only_dabble_is_in_the_live_queue_by_default(self):
        self.assertEqual(api.LIVE_PLATFORMS, frozenset({"dabble"}))
        self.assertTrue(api.live_platform_allowed("dabble"))
        self.assertTrue(api.live_platform_allowed("Dabble"))
        self.assertFalse(api.live_platform_allowed("prizepicks"))
        self.assertFalse(api.live_platform_allowed("underdog"))
        self.assertFalse(api.live_platform_allowed(None))

    def test_pending_queue_only_hands_out_allowed_apps(self):
        queued = [
            {"id": "a", "platform": "underdog"},
            {"id": "b", "platform": "dabble"},
            {"id": "c", "platform": "prizepicks"},
        ]
        with patch.object(api, "LIVE_EXECUTION_ENABLED", True), patch.object(
            api.store, "list_pending_execution_entries", return_value=queued
        ):
            payload = asyncio.run(api.hermes_execution_pending(limit=10))
        self.assertEqual([entry["id"] for entry in payload["entries"]], ["b"])
        self.assertEqual(payload["live_platforms"], ["dabble"])

    def test_allowlist_can_be_widened(self):
        queued = [{"id": "a", "platform": "underdog"}, {"id": "b", "platform": "dabble"}]
        with patch.object(api, "LIVE_EXECUTION_ENABLED", True), patch.object(
            api, "LIVE_PLATFORMS", frozenset({"dabble", "underdog"})
        ), patch.object(api.store, "list_pending_execution_entries", return_value=queued):
            payload = asyncio.run(api.hermes_execution_pending(limit=10))
        self.assertEqual([entry["id"] for entry in payload["entries"]], ["a", "b"])

    def test_live_dashboard_shows_the_allowlist(self):
        payload = asyncio.run(api.live_dashboard(limit=1))
        self.assertEqual(payload["live_platforms"], ["dabble"])


LIVE = {"shadow_mode": False}


class MiniShadowLockTests(unittest.TestCase):
    def test_real_submit_needs_backend_machine_and_entry_to_agree(self):
        entry = {"execution_shadow": False}
        self.assertFalse(shadow_requested(LIVE, LIVE, entry, env={"EXECUTION_SHADOW_MODE": "false"}))

    def test_railway_alone_cannot_take_the_mini_live(self):
        # Before this lock, Railway's flag was the only input.
        entry = {"execution_shadow": False}
        self.assertTrue(shadow_requested(LIVE, LIVE, entry, env={"EXECUTION_SHADOW_MODE": "true"}))
        self.assertTrue(shadow_requested(LIVE, LIVE, entry, env={}))
        self.assertTrue(shadow_requested(LIVE, LIVE, entry, env={"EXECUTION_SHADOW_MODE": "maybe"}))

    def test_missing_or_true_backend_flag_is_shadow(self):
        entry = {"execution_shadow": False}
        env = {"EXECUTION_SHADOW_MODE": "false"}
        self.assertTrue(shadow_requested({}, LIVE, entry, env=env))
        self.assertTrue(shadow_requested(LIVE, {}, entry, env=env))
        self.assertTrue(shadow_requested({"shadow_mode": True}, LIVE, entry, env=env))
        self.assertTrue(shadow_requested({"shadow_mode": None}, LIVE, entry, env=env))

    def test_entry_queued_in_shadow_stays_shadow(self):
        env = {"EXECUTION_SHADOW_MODE": "false"}
        self.assertTrue(shadow_requested(LIVE, LIVE, {"execution_shadow": True}, env=env))
        self.assertTrue(shadow_requested(LIVE, LIVE, {}, env=env))

    def test_old_queue_entries_are_not_submitted(self):
        now = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
        fresh = {"created_at": (now - timedelta(minutes=5)).isoformat()}
        old = {"created_at": (now - timedelta(hours=3)).isoformat()}
        self.assertFalse(stale_for_live(fresh, now, env={}))
        self.assertTrue(stale_for_live(old, now, env={}))
        self.assertTrue(stale_for_live({}, now, env={}))
        self.assertTrue(stale_for_live({"created_at": "not-a-date"}, now, env={}))
        self.assertFalse(stale_for_live(old, now, env={"LIVE_MAX_ENTRY_AGE_MINUTES": "600"}))
        self.assertAlmostEqual(entry_age_minutes(fresh, now), 5.0)


if __name__ == "__main__":
    unittest.main()
