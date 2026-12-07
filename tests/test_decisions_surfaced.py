"""Blockers and advisories reach the sensor and the history, not just the log.

Before 2.0.0 the reasons a run did not happen existed as bare booleans
explained to the log, so "it says Aborted, but why?" and "why didn't it run at
02:00?" were answerable from nowhere a dashboard or an automation could reach.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from custom_components.ha_auto_updater.const import (
    CONF_BLOCKING_ENTITIES,
    CONF_ENABLED,
    CONF_MIN_DISK_SPACE_GB,
    CONF_QUIET_END,
    CONF_QUIET_START,
)
from custom_components.ha_auto_updater.coordinator import AutoUpdaterCoordinator
from custom_components.ha_auto_updater.sensor import LastRunStatusSensor


def _make_coord(options=None):
    hass = MagicMock()
    hass.config.config_dir = "."
    hass.config.safe_mode = False
    hass.config.path.side_effect = lambda *parts: "/".join(parts)
    hass.services.async_call = AsyncMock()
    hass.async_add_executor_job = AsyncMock()
    hass.async_create_task.side_effect = lambda coro: coro.close()
    entry = MagicMock()
    entry.data = {}
    entry.entry_id = "abc123"
    entry.options = options or {}
    return AutoUpdaterCoordinator(hass, entry), hass, entry


class TestBlockerDicts(unittest.TestCase):

    def test_a_blocking_entity_names_itself(self):
        coord, hass, _ = _make_coord({CONF_BLOCKING_ENTITIES: ["input_boolean.guests"]})
        state = MagicMock()
        state.state = "on"
        state.attributes = {"friendly_name": "Guests home"}
        hass.states.get.return_value = state

        blockers = coord._blocker_dicts()
        entity = [b for b in blockers if b["reason"] == "blocking_entity"]
        self.assertEqual(len(entity), 1)
        self.assertEqual(entity[0]["entity_id"], "input_boolean.guests")
        self.assertIn("Guests home", entity[0]["detail"])
        # It holds back scheduled runs only — a manual run still goes ahead.
        self.assertTrue(entity[0]["automatic_runs_only"])

    def test_safe_mode_blocks_manual_runs_too(self):
        coord, hass, _ = _make_coord()
        hass.config.safe_mode = True
        hass.states.get.return_value = None
        safe = [b for b in coord._blocker_dicts() if b["reason"] == "safe_mode"]
        self.assertEqual(len(safe), 1)
        self.assertFalse(safe[0]["automatic_runs_only"])

    def test_disabled_is_a_blocker_with_a_reason(self):
        coord, hass, _ = _make_coord({CONF_ENABLED: False})
        hass.states.get.return_value = None
        reasons = [b["reason"] for b in coord._blocker_dicts()]
        self.assertIn("disabled", reasons)

    def test_low_disk_space_carries_the_numbers(self):
        coord, hass, _ = _make_coord({CONF_MIN_DISK_SPACE_GB: 10.0})
        hass.states.get.return_value = None
        coord._check_disk_space = MagicMock(return_value=(False, 1.25))
        low = [b for b in coord._blocker_dicts() if b["reason"] == "low_disk_space"]
        self.assertEqual(low[0]["free_gb"], 1.25)
        self.assertEqual(low[0]["minimum_gb"], 10.0)

    def test_nothing_in_the_way_means_no_blockers(self):
        coord, hass, _ = _make_coord()
        hass.states.get.return_value = None
        coord._check_disk_space = MagicMock(return_value=(True, 100.0))
        self.assertEqual(coord._blocker_dicts(), [])


class TestAdvisories(unittest.TestCase):

    def test_an_unmeasurable_disk_is_reported_not_silent(self):
        """The guard fails open, so without this it reads as 'the check passed'."""
        coord, _hass, _ = _make_coord({CONF_MIN_DISK_SPACE_GB: 5.0})
        coord._check_disk_space = MagicMock(return_value=(True, None))
        advisories = coord._run_advisories()
        self.assertEqual([a["reason"] for a in advisories], ["disk_check_unavailable"])
        self.assertIn("5.00 GB", advisories[0]["detail"])

    def test_a_measurable_disk_produces_nothing(self):
        coord, _hass, _ = _make_coord({CONF_MIN_DISK_SPACE_GB: 5.0})
        coord._check_disk_space = MagicMock(return_value=(True, 40.0))
        self.assertEqual(coord._run_advisories(), [])

    def test_the_guard_turned_off_produces_nothing(self):
        coord, _hass, _ = _make_coord({CONF_MIN_DISK_SPACE_GB: 0})
        coord._check_disk_space = MagicMock(return_value=(True, None))
        self.assertEqual(coord._run_advisories(), [])

    def test_the_precomputed_form_agrees_with_the_measuring_one(self):
        coord, _hass, _ = _make_coord({CONF_MIN_DISK_SPACE_GB: 5.0})
        coord._check_disk_space = MagicMock(return_value=(True, None))
        self.assertEqual(coord._run_advisories(), coord._disk_advisories(5.0, None))


class TestStatusSensorAttributes(unittest.TestCase):

    def test_the_sensor_reports_the_cached_decisions(self):
        coord, _hass, entry = _make_coord()
        coord.run_blockers = [{"reason": "quiet_hours", "detail": "x",
                               "automatic_runs_only": True}]
        coord.run_advisories = [{"reason": "disk_check_unavailable", "detail": "y"}]
        coord.last_run_blockers = [{"reason": "blocking_entity", "detail": "z"}]

        attrs = LastRunStatusSensor(coord, entry).extra_state_attributes
        self.assertTrue(attrs["blocked"])
        self.assertEqual(attrs["blocked_reasons"], ["quiet_hours"])
        self.assertEqual(attrs["advisories"], coord.run_advisories)
        self.assertEqual(attrs["last_run_blockers"], coord.last_run_blockers)

    def test_the_sensor_does_not_measure_the_disk_on_every_read(self):
        """Attribute reads happen on every state write, so the blockers are
        cached by the scan rather than recomputed here."""
        coord, _hass, entry = _make_coord()
        coord._check_disk_space = MagicMock(return_value=(True, 50.0))
        LastRunStatusSensor(coord, entry).extra_state_attributes
        coord._check_disk_space.assert_not_called()

    def test_clear_of_everything_reads_as_not_blocked(self):
        coord, _hass, entry = _make_coord()
        attrs = LastRunStatusSensor(coord, entry).extra_state_attributes
        self.assertFalse(attrs["blocked"])
        self.assertEqual(attrs["blockers"], [])


class TestHistoryRecordsAdvisories(unittest.TestCase):

    def test_an_unenforced_guard_lands_in_history(self):
        coord, _hass, _ = _make_coord()
        from homeassistant.util import dt as dt_util
        entry = coord._build_history_entry(
            dt_util.now(), [{"entity_id": "update.a", "title": "A"}], [], 12,
            advisories=[{"reason": "disk_check_unavailable", "detail": "could not measure"}],
        )
        self.assertEqual(
            entry["advisories"],
            [{"reason": "disk_check_unavailable", "detail": "could not measure"}],
        )

    def test_no_advisories_adds_no_key(self):
        coord, _hass, _ = _make_coord()
        from homeassistant.util import dt as dt_util
        entry = coord._build_history_entry(dt_util.now(), [], [], 0)
        self.assertNotIn("advisories", entry)


class TestSkippedRunRecordsWhy(unittest.TestCase):

    def test_a_skipped_automatic_run_records_its_blockers(self):
        coord, hass, _ = _make_coord({
            CONF_QUIET_START: "00:00", CONF_QUIET_END: "23:59",
        })
        hass.states.get.return_value = None
        coord._check_disk_space = MagicMock(return_value=(True, 50.0))

        self.assertTrue(coord._skip_if_blocked())
        self.assertIn("quiet_hours", [b["reason"] for b in coord.last_run_blockers])


class TestScanRefreshesDecisions(unittest.TestCase):

    def test_a_scan_recomputes_them(self):
        coord, hass, _ = _make_coord()
        hass.states.get.return_value = None
        hass.states.async_all.return_value = []
        coord._async_verify_pending = AsyncMock()
        coord._async_track_versions = AsyncMock()
        coord._classify_updates = MagicMock(return_value=([], []))
        coord._reconcile_quarantine_issues = MagicMock()
        coord._async_resubscribe_update_entities = MagicMock()
        coord._check_disk_space = MagicMock(return_value=(True, None))
        coord._save_digest_state = AsyncMock()

        asyncio.run(coord._async_scan_pending(None))

        self.assertEqual(
            [a["reason"] for a in coord.run_advisories], ["disk_check_unavailable"]
        )


if __name__ == "__main__":
    unittest.main()
