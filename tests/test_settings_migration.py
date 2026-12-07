"""The v1 -> v2 settings migration, against a real Home Assistant.

Every test here uses a real HomeAssistant, a real ConfigEntry and Home
Assistant's own ConfigEntries.async_update_entry. A MagicMock cannot verify a
migration, because the config entry lifecycle is the thing under test.

The rules being verified come from one fact: this integration installs its own
updates, so a failed migration that refuses setup takes down the component
that would perform the rollback, on a machine nobody is watching.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from custom_components.ha_auto_updater import async_migrate_entry
from custom_components.ha_auto_updater.const import (
    CONF_BACKUP_KEEP_DAYS,
    CONF_ENABLED,
    CONF_FREQUENCY,
    CONF_HEALTH_CHECK,
    CONF_INCLUDE_MAJOR,
    CONF_QUIET_START,
    CONF_TIME_OF_DAY,
    DEFAULT_HEALTH_CHECK,
)
from custom_components.ha_auto_updater.settings import (
    SETTING_DEFAULTS,
    SettingsStore,
    settings_from_entry,
)
from tests.ha_env import async_hass_with_entry, run

# What a 1.5.0 install actually had in its entry options, taken from a live
# instance: the newer keys simply are not there.
OPTIONS_1_5_0 = {
    "time_of_day": "02:00",
    "frequency": "daily",
    "pre_notify_delay": 5.0,
    "stagger_delay": 30.0,
    "retry_delay": 60.0,
    "max_updates_per_run": 0.0,
    "backup_cleanup": True,
    "backup_keep_days": 7.0,
    "auto_restart": True,
    "weekly_digest": True,
    "include_major": True,
}


def migrate(options=None, data=None, version=1):
    """Run the migration against a real entry, and read the result back.

    Everything happens inside one event loop: ``hass``'s executor belongs to
    the loop, so reading the settings file after ``asyncio.run`` returned
    would fail on a closed loop rather than on anything meaningful.
    """

    async def go():
        hass, entry = await async_hass_with_entry(
            data=data, options=options, version=version
        )
        with patch("custom_components.ha_auto_updater.ir.async_create_issue") as issue:
            result = await async_migrate_entry(hass, entry)
        store = SettingsStore(hass)
        await store.async_load()
        return entry, result, issue, store

    return run(go())


class TestSuccessfulMigration(unittest.TestCase):
    def test_a_1_5_0_entry_migrates_and_bumps_the_version(self):
        entry, result, _issue, _store = migrate(OPTIONS_1_5_0)
        self.assertTrue(result)
        self.assertEqual(entry.version, 2)

    def test_every_stored_value_lands_in_the_settings_file(self):
        _entry, _result, _issue, store = migrate(OPTIONS_1_5_0)
        for key, value in OPTIONS_1_5_0.items():
            self.assertEqual(store.stored[key], value, key)

    def test_the_config_entry_is_left_exactly_as_found(self):
        """Rule 2: the old data is not deleted, so a rollback still works."""
        entry, _result, _issue, _store = migrate(OPTIONS_1_5_0)
        self.assertEqual(entry.options, OPTIONS_1_5_0)

    def test_data_is_read_as_well_as_options(self):
        """1.x read {**entry.data, **entry.options}; so must the migration."""
        _entry, _result, _issue, store = migrate(
            options={CONF_TIME_OF_DAY: "03:00"}, data={CONF_FREQUENCY: "weekly"}
        )
        self.assertEqual(store.stored[CONF_FREQUENCY], "weekly")
        self.assertEqual(store.stored[CONF_TIME_OF_DAY], "03:00")

    def test_options_win_over_data_as_they_did_in_1_x(self):
        _entry, _result, _issue, store = migrate(
            options={CONF_FREQUENCY: "daily"}, data={CONF_FREQUENCY: "weekly"}
        )
        self.assertEqual(store.stored[CONF_FREQUENCY], "daily")

    def test_absent_keys_are_not_written_so_defaults_can_still_change(self):
        """A 1.5.0 entry has no health_check key; it must not be frozen in."""
        self.assertNotIn(CONF_HEALTH_CHECK, OPTIONS_1_5_0)
        _entry, _result, _issue, store = migrate(OPTIONS_1_5_0)
        self.assertNotIn(CONF_HEALTH_CHECK, store.stored)
        # It still reads as the documented default.
        self.assertEqual(store.get(CONF_HEALTH_CHECK), DEFAULT_HEALTH_CHECK)

    def test_an_empty_entry_migrates_cleanly(self):
        entry, result, _issue, _store = migrate({})
        self.assertTrue(result)
        self.assertEqual(entry.version, 2)

    def test_unknown_keys_in_the_entry_are_not_adopted(self):
        _entry, _result, _issue, store = migrate(
            {CONF_FREQUENCY: "daily", "something_removed_long_ago": 1}
        )
        self.assertNotIn("something_removed_long_ago", store.stored)

    def test_migration_is_idempotent(self):
        async def go():
            hass, entry = await async_hass_with_entry(options=OPTIONS_1_5_0)
            with patch("custom_components.ha_auto_updater.ir.async_create_issue"):
                await async_migrate_entry(hass, entry)
                first = entry.version
                # Already at 2: the second call must change nothing.
                await async_migrate_entry(hass, entry)
            store = SettingsStore(hass)
            await store.async_load()
            return first, entry.version, store.stored

        first, second, stored = run(go())
        self.assertEqual((first, second), (2, 2))
        self.assertEqual(stored[CONF_TIME_OF_DAY], "02:00")


class TestFailedMigrationStillLoads(unittest.TestCase):
    """Rule 1: never refuse setup. Silence on an unattended install is worse."""

    def test_a_write_failure_still_returns_true(self):
        async def go():
            hass, entry = await async_hass_with_entry(options=OPTIONS_1_5_0)
            with patch.object(
                SettingsStore, "async_seed", side_effect=OSError("read-only fs")
            ), patch("custom_components.ha_auto_updater.ir.async_create_issue") as issue:
                result = await async_migrate_entry(hass, entry)
            return result, entry, issue

        result, entry, issue = run(go())
        self.assertTrue(result, "a failed migration must not stop the entry loading")
        self.assertEqual(entry.version, 1, "version must not advance past a failure")
        issue.assert_called_once()

    def test_a_failure_leaves_the_entry_options_readable(self):
        async def go():
            hass, entry = await async_hass_with_entry(options=OPTIONS_1_5_0)
            with patch.object(
                SettingsStore, "async_seed", side_effect=OSError("boom")
            ), patch("custom_components.ha_auto_updater.ir.async_create_issue"):
                await async_migrate_entry(hass, entry)
            return entry

        entry = run(go())
        self.assertEqual(entry.options, OPTIONS_1_5_0)

    def test_a_read_back_mismatch_counts_as_a_failure(self):
        """Rule 3: the write is verified, not trusted."""

        async def go():
            hass, entry = await async_hass_with_entry(options=OPTIONS_1_5_0)
            # Seed succeeds but the file comes back empty.
            with patch.object(SettingsStore, "async_load", return_value=None), patch(
                "custom_components.ha_auto_updater.ir.async_create_issue"
            ) as issue:
                result = await async_migrate_entry(hass, entry)
            return result, entry, issue

        result, entry, issue = run(go())
        self.assertTrue(result)
        self.assertEqual(entry.version, 1)
        issue.assert_called_once()

    def test_the_repair_issue_names_the_migration(self):
        async def go():
            hass, entry = await async_hass_with_entry(options=OPTIONS_1_5_0)
            with patch.object(
                SettingsStore, "async_seed", side_effect=OSError("boom")
            ), patch("custom_components.ha_auto_updater.ir.async_create_issue") as issue:
                await async_migrate_entry(hass, entry)
            return issue

        issue = run(go())
        self.assertEqual(issue.call_args.args[2], "settings_migration_failed")


class TestVersionHandling(unittest.TestCase):
    def test_an_already_migrated_entry_is_left_alone(self):
        entry, result, _issue, _store = migrate(OPTIONS_1_5_0, version=2)
        self.assertTrue(result)
        self.assertEqual(entry.version, 2)
        self.assertEqual(entry.options, OPTIONS_1_5_0)

    def test_a_future_version_loads_rather_than_refusing(self):
        """Downgrading must not brick the thing that performs rollbacks."""
        entry, result, _issue, _store = migrate(OPTIONS_1_5_0, version=99)
        self.assertTrue(result)
        self.assertEqual(entry.version, 99)


class TestSettingsFromEntry(unittest.TestCase):
    def test_filters_to_known_keys_only(self):
        class FakeEntry:
            data = {CONF_ENABLED: True}
            options = {CONF_INCLUDE_MAJOR: False, "bogus": 1}

        got = settings_from_entry(FakeEntry())
        self.assertEqual(got, {CONF_ENABLED: True, CONF_INCLUDE_MAJOR: False})

    def test_every_conf_key_has_a_default_entry(self):
        """The defaults map is generated from const.py; prove it stayed whole."""
        self.assertEqual(len(SETTING_DEFAULTS), 34)
        self.assertIn(CONF_QUIET_START, SETTING_DEFAULTS)
        self.assertIsNone(SETTING_DEFAULTS[CONF_QUIET_START])
        self.assertIn(CONF_BACKUP_KEEP_DAYS, SETTING_DEFAULTS)


if __name__ == "__main__":
    unittest.main()
