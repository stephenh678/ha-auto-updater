"""The run record's phases, and what startup recovery does with each one.

1.x recorded what a run had achieved but never where it had got to, so
recovery had to infer the rest from the outcome buckets. These tests pin the
phase the record is in at each point, and the recovery each phase gets.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from custom_components.ha_auto_updater.coordinator import AutoUpdaterCoordinator
from custom_components.ha_auto_updater.const import (
    CONF_BACKUP_BEFORE_UPDATE,
    CONF_PRE_NOTIFY_DELAY,
)
from custom_components.ha_auto_updater.planning import RunPhase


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
    entry.options = options or {}
    return AutoUpdaterCoordinator(hass, entry), hass


def _now():
    from homeassistant.util import dt as dt_util
    return dt_util.now()


class TestRecordPhase(unittest.TestCase):
    """Reading a phase back, including from records 1.x wrote."""

    def test_new_record_starts_planned(self):
        coord, _ = _make_coord()
        record = coord._new_run_record(_now(), False, [{"entity_id": "update.a"}])
        self.assertEqual(record["phase"], str(RunPhase.PLANNED))
        self.assertIn("phase_entered", record)
        self.assertEqual(coord._record_phase(record), RunPhase.PLANNED)

    def test_legacy_record_between_installs_is_not_treated_as_planned(self):
        """The regression this mapping exists to avoid.

        A 1.x marker has current=None both before the first install and
        *between* installs. Reading the phase off `current` would make a run
        that had already installed three updates look like one that had
        installed nothing, and recovery would discard its history.
        """
        coord, _ = _make_coord()
        legacy = {
            "started": "2026-01-01T00:00:00+00:00",
            "items": [{"entity_id": "update.a"}, {"entity_id": "update.b"}],
            "updated": [{"entity_id": "update.a", "title": "A"}],
            "failed": [], "triggered": [], "deferred": [],
            "current": None,
        }
        self.assertEqual(coord._record_phase(legacy), RunPhase.INSTALLING)

    def test_legacy_record_mid_install_is_installing(self):
        coord, _ = _make_coord()
        legacy = {"items": [], "current": {"entity_id": "update.a", "title": "A"}}
        self.assertEqual(coord._record_phase(legacy), RunPhase.INSTALLING)

    def test_unknown_phase_never_loses_history(self):
        """A record from a newer version: recover it rather than drop it."""
        coord, _ = _make_coord()
        self.assertEqual(
            coord._record_phase({"phase": "rolling_back", "items": []}),
            RunPhase.INSTALLING,
        )

    def test_every_phase_round_trips_through_the_record(self):
        coord, _ = _make_coord()
        for phase in RunPhase:
            self.assertEqual(coord._record_phase({"phase": str(phase)}), phase)


class TestEnterPhase(unittest.TestCase):

    def test_phase_is_written_before_the_work_it_names(self):
        coord, _ = _make_coord()
        saved: list[dict] = []
        coord._save_run_state = AsyncMock(side_effect=lambda m: saved.append(dict(m)))
        record = coord._new_run_record(_now(), False, [])
        asyncio.run(coord._async_enter_phase(record, RunPhase.BACKING_UP))
        self.assertEqual(saved[-1]["phase"], str(RunPhase.BACKING_UP))
        self.assertEqual(record["phase"], str(RunPhase.BACKING_UP))

    def test_phase_entered_is_refreshed(self):
        coord, _ = _make_coord()
        coord._save_run_state = AsyncMock()
        record = coord._new_run_record(_now(), False, [])
        record["phase_entered"] = "2020-01-01T00:00:00+00:00"
        asyncio.run(coord._async_enter_phase(record, RunPhase.WAITING))
        self.assertNotEqual(record["phase_entered"], "2020-01-01T00:00:00+00:00")


class TestPhaseRecovery(unittest.TestCase):
    """What startup does with a record in each phase."""

    def _reconcile(self, record):
        coord, _ = _make_coord()
        coord._load_run_state = AsyncMock(return_value=record)
        coord._async_finalize_run_marker = AsyncMock(return_value=[])
        coord._save_run_state = AsyncMock()
        coord._schedule_resume_run = MagicMock()
        asyncio.run(coord._async_reconcile_interrupted_run())
        return coord

    def test_phases_before_any_install_are_discarded(self):
        for phase in (RunPhase.PLANNED, RunPhase.WAITING, RunPhase.BACKING_UP):
            with self.subTest(phase=phase):
                coord = self._reconcile({"phase": str(phase), "items": [], "deferred": []})
                coord._async_finalize_run_marker.assert_not_awaited()
                coord._save_run_state.assert_awaited_with(None)

    def test_discarding_keeps_the_follow_up_queue(self):
        """A run interrupted before installing must not drop what an earlier
        run deferred — the record is the only place that queue is persisted."""
        coord = self._reconcile({
            "phase": str(RunPhase.BACKING_UP), "items": [],
            "deferred": [{"entity_id": "update.os", "title": "OS"}],
        })
        self.assertEqual([d["entity_id"] for d in coord._deferred], ["update.os"])
        coord._schedule_resume_run.assert_called_once_with(
            [{"entity_id": "update.os", "title": "OS"}]
        )

    def test_phases_after_an_install_began_are_recovered(self):
        for phase in (
            RunPhase.INSTALLING, RunPhase.VERIFYING,
            RunPhase.RESTARTING, RunPhase.DONE,
        ):
            with self.subTest(phase=phase):
                coord = self._reconcile({"phase": str(phase), "items": []})
                coord._async_finalize_run_marker.assert_awaited_once()

    def test_discard_helper_leaves_a_record_only_for_a_queue(self):
        coord, _ = _make_coord()
        coord._save_run_state = AsyncMock()
        asyncio.run(coord._async_discard_run_record())
        coord._save_run_state.assert_awaited_with(None)

        coord._deferred = [{"entity_id": "update.os", "title": "OS"}]
        asyncio.run(coord._async_discard_run_record())
        written = coord._save_run_state.await_args[0][0]
        self.assertEqual(written["phase"], str(RunPhase.PLANNED))
        self.assertEqual(written["deferred"], [{"entity_id": "update.os", "title": "OS"}])


class TestRunWritesTheRecordEarly(unittest.TestCase):
    """The gap S2 closes: 1.x wrote nothing until backup and wait were done."""

    def _coord_for_run(self, options):
        coord, hass = _make_coord(options)
        coord._enabled = True
        coord._async_track_versions = AsyncMock()
        coord._classify_updates = MagicMock(return_value=([MagicMock(title="A")], []))
        coord._shape_run_queue = MagicMock(side_effect=lambda a, s, **k: a)
        coord._build_pending_list = MagicMock(
            return_value=[{"entity_id": "update.a", "title": "A"}]
        )
        coord._check_disk_space = MagicMock(return_value=(True, 50.0))
        coord._skip_if_blocked = MagicMock(return_value=False)
        coord._install_queue_called = False
        return coord

    def test_record_exists_before_the_backup_runs(self):
        coord = self._coord_for_run({CONF_BACKUP_BEFORE_UPDATE: True,
                                     CONF_PRE_NOTIFY_DELAY: 0})
        saved: list = []
        coord._save_run_state = AsyncMock(side_effect=lambda m: saved.append(m and dict(m)))
        phases_at_backup: list = []

        async def _backup(*_args, **_kwargs):
            phases_at_backup.append(saved[-1]["phase"] if saved and saved[-1] else None)
            return "failed"  # strict mode off, so the run would continue

        coord._async_take_pre_update_backup = AsyncMock(side_effect=_backup)
        coord._async_install_queue = AsyncMock(return_value={
            "updated": [], "failed": [], "triggered": [], "deferred": [],
            "unhealthy": [], "restart_required": {}, "system_triggered": False,
        })
        coord._async_persist_run_results = AsyncMock()
        coord._async_send_run_notifications = AsyncMock()
        coord._async_restart_if_needed = AsyncMock()

        asyncio.run(coord._async_run_updates_inner())

        # A record was on disk, in the backing-up phase, when the backup began.
        self.assertEqual(phases_at_backup, [str(RunPhase.BACKING_UP)])

    def test_aborted_backup_leaves_no_record_behind(self):
        coord = self._coord_for_run({CONF_BACKUP_BEFORE_UPDATE: True,
                                     CONF_PRE_NOTIFY_DELAY: 0})
        coord._save_run_state = AsyncMock()
        coord._async_take_pre_update_backup = AsyncMock(return_value="timed_out")
        coord._async_install_queue = AsyncMock()

        asyncio.run(coord._async_run_updates_inner())

        coord._async_install_queue.assert_not_awaited()
        coord._save_run_state.assert_awaited_with(None)


if __name__ == "__main__":
    unittest.main()
