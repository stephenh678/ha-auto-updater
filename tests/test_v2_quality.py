"""2.0.0 behaviour changes in the shell: the health check on the single-install
path, the disk guard that fails open without lying, and blockers as data."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.ha_auto_updater.const import (
    CONF_BACKUP_BEFORE_UPDATE,
    CONF_BLOCKING_ENTITIES,
    CONF_HEALTH_CHECK,
    CONF_MIN_DISK_SPACE_GB,
    CONF_QUIET_END,
    CONF_QUIET_START,
)
from custom_components.ha_auto_updater.planning import Decision, InstallOutcome
from tests.test_run_bookkeeping import _make_coord, _state


class TestSingleInstallHealthCheck(unittest.TestCase):
    """Finding #13: only the run loop used to health-check an install."""

    def _coord(self, **options):
        opts = {CONF_HEALTH_CHECK: True, CONF_BACKUP_BEFORE_UPDATE: False}
        opts.update(options)
        coord, hass = _make_coord(opts)
        # Both are MagicMocks by default, and a truthy safe_mode aborts the
        # install before it reaches anything worth testing.
        hass.config.safe_mode = False
        coord._check_disk_space = MagicMock(return_value=(True, 50.0))
        # _state()'s first argument is the state value, not the entity id.
        state = _state("on", installed_version="1.0", latest_version="1.1",
                       friendly_name="Thing")
        state.entity_id = "update.thing"
        hass.states.get.return_value = state
        hass.states.async_all.return_value = [state]
        coord._get_update_source = MagicMock(return_value="App")
        coord._is_system_update = MagicMock(return_value=False)
        coord._needs_restart = MagicMock(return_value=False)
        coord._install_with_retry = AsyncMock(return_value=(InstallOutcome.SUCCESS, None))
        coord._append_and_save_history = AsyncMock()
        coord._save_run_state = AsyncMock()
        coord._async_scan_pending = AsyncMock()
        coord._health_snapshot = MagicMock(return_value={"sensor.x": "on"})
        return coord, hass

    def test_manual_install_takes_a_snapshot_and_checks_health(self):
        coord, _ = self._coord()
        coord._async_health_check = AsyncMock(return_value=[])
        asyncio.run(coord.async_install_single("update.thing"))
        coord._health_snapshot.assert_called_once_with("update.thing")
        coord._async_health_check.assert_awaited_once()

    def test_unhealthy_entities_are_recorded_on_the_history_item(self):
        coord, _ = self._coord()
        coord._async_health_check = AsyncMock(return_value=["sensor.x"])
        captured = {}

        real_build = coord._build_history_entry

        def spy(run_time, updated, failed, duration, **kw):
            captured["updated"] = updated
            return real_build(run_time, updated, failed, duration, **kw)

        coord._build_history_entry = spy
        asyncio.run(coord.async_install_single("update.thing"))
        self.assertEqual(captured["updated"][0]["unhealthy"], ["sensor.x"])

    def test_health_check_skipped_when_a_restart_is_required(self):
        """HA restarting makes a health check meaningless."""
        coord, _ = self._coord()
        coord._needs_restart = MagicMock(return_value=True)
        coord._async_health_check = AsyncMock(return_value=[])
        asyncio.run(coord.async_install_single("update.thing"))
        coord._health_snapshot.assert_not_called()
        coord._async_health_check.assert_not_awaited()

    def test_health_check_skipped_for_a_system_update(self):
        coord, _ = self._coord()
        coord._is_system_update = MagicMock(return_value=True)
        coord._async_health_check = AsyncMock(return_value=[])
        asyncio.run(coord.async_install_single("update.thing"))
        coord._health_snapshot.assert_not_called()

    def test_health_check_off_means_no_snapshot(self):
        coord, _ = self._coord(**{CONF_HEALTH_CHECK: False})
        coord._async_health_check = AsyncMock(return_value=[])
        asyncio.run(coord.async_install_single("update.thing"))
        coord._health_snapshot.assert_not_called()


class TestDiskGuardFailsOpenHonestly(unittest.TestCase):
    """Finding #15: the guard fails open, but 1.x reported a fake 999 GB."""

    def test_unmeasurable_space_returns_none_not_a_reassuring_number(self):
        coord, hass = _make_coord()
        with patch(
            "custom_components.ha_auto_updater.coordinator.shutil.disk_usage",
            side_effect=OSError("no such device"),
        ):
            ok, free_gb = coord._check_disk_space(5.0)
        self.assertTrue(ok, "must fail open: an unattended install must keep updating")
        self.assertIsNone(free_gb)

    def test_a_broken_probe_does_not_block_the_run(self):
        coord, hass = _make_coord({CONF_MIN_DISK_SPACE_GB: 5.0})
        coord._check_disk_space = MagicMock(return_value=(True, None))
        reasons = [d.reason for d, _only in coord._run_blockers()]
        self.assertNotIn("low_disk_space", reasons)

    def test_a_broken_probe_is_surfaced_as_an_advisory(self):
        coord, hass = _make_coord({CONF_MIN_DISK_SPACE_GB: 5.0})
        coord._check_disk_space = MagicMock(return_value=(True, None))
        self.assertEqual(
            [a["reason"] for a in coord._run_advisories()], ["disk_check_unavailable"]
        )

    def test_genuinely_low_space_still_blocks(self):
        coord, hass = _make_coord({CONF_MIN_DISK_SPACE_GB: 5.0})
        coord._check_disk_space = MagicMock(return_value=(False, 1.25))
        blocker = next(d for d, _ in coord._run_blockers() if d.reason == "low_disk_space")
        self.assertIn("1.25", blocker.detail)
        self.assertEqual(blocker.extra["free_gb"], 1.25)

    def test_measurable_space_reports_no_advisory(self):
        coord, hass = _make_coord({CONF_MIN_DISK_SPACE_GB: 5.0})
        coord._check_disk_space = MagicMock(return_value=(True, 40.0))
        self.assertEqual(coord._run_advisories(), [])


class TestBlockersAsData(unittest.TestCase):
    """S4: guards return Decisions the UI can show, not bare booleans."""

    def test_quiet_hours_blocks_automatic_runs_only(self):
        coord, hass = _make_coord({CONF_QUIET_START: "00:00", CONF_QUIET_END: "23:59"})
        coord._check_disk_space = MagicMock(return_value=(True, 50.0))
        found = {d.reason: only for d, only in coord._run_blockers()}
        self.assertIn("quiet_hours", found)
        self.assertTrue(found["quiet_hours"], "quiet hours must not block a manual run")

    def test_blocking_entity_names_itself(self):
        coord, hass = _make_coord({CONF_BLOCKING_ENTITIES: ["person.sam"]})
        coord._check_disk_space = MagicMock(return_value=(True, 50.0))
        hass.states.get.return_value = MagicMock(
            state="on", attributes={"friendly_name": "Sam"}
        )
        blocker = next(d for d, _ in coord._run_blockers() if d.reason == "blocking_entity")
        self.assertEqual(blocker.extra["entity_id"], "person.sam")
        self.assertIn("Sam", blocker.detail)

    def test_nothing_in_the_way_means_no_blockers(self):
        coord, hass = _make_coord()
        coord._check_disk_space = MagicMock(return_value=(True, 50.0))
        hass.states.get.return_value = None
        hass.config.safe_mode = False
        self.assertEqual(coord._run_blockers(), [])

    def test_a_blocked_run_records_its_reasons_on_the_coordinator(self):
        coord, hass = _make_coord({CONF_BLOCKING_ENTITIES: ["person.sam"]})
        coord._check_disk_space = MagicMock(return_value=(True, 50.0))
        hass.states.get.return_value = MagicMock(
            state="on", attributes={"friendly_name": "Sam"}
        )
        coord._send_status_notification = MagicMock()
        coord._dismiss_notification = MagicMock()
        self.assertTrue(coord._skip_if_blocked())
        self.assertEqual(
            [b["reason"] for b in coord.last_run_blockers], ["blocking_entity"]
        )

    def test_decisions_are_truthy_only_when_allowed(self):
        self.assertTrue(Decision.allow())
        self.assertFalse(Decision.block("x", "y"))


if __name__ == "__main__":
    unittest.main()
