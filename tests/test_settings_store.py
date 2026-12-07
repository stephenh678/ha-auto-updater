"""The settings store's own behaviour: layering, filtering and the write path."""
from __future__ import annotations

import unittest

from custom_components.ha_auto_updater.const import (
    CONF_ENABLED,
    CONF_EXCLUDED_ENTITIES,
    CONF_FREQUENCY,
    CONF_TIME_OF_DAY,
    DEFAULT_FREQUENCY,
    DEFAULT_TIME_OF_DAY,
)
from custom_components.ha_auto_updater.settings import SettingsStore
from tests.ha_env import async_make_hass, run


class TestLayering(unittest.TestCase):
    """defaults < config entry < settings file."""

    def test_defaults_show_through_when_nothing_is_set(self):
        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass)
            await store.async_load()
            return store.as_dict()

        values = run(go())
        self.assertEqual(values[CONF_FREQUENCY], DEFAULT_FREQUENCY)
        self.assertEqual(values[CONF_TIME_OF_DAY], DEFAULT_TIME_OF_DAY)

    def test_the_entry_base_overrides_defaults(self):
        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass, base=lambda: {CONF_FREQUENCY: "weekly"})
            await store.async_load()
            return store.as_dict()[CONF_FREQUENCY]

        self.assertEqual(run(go()), "weekly")

    def test_stored_values_override_the_entry_base(self):
        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass, base=lambda: {CONF_FREQUENCY: "weekly"})
            await store.async_load()
            await store.async_set(CONF_FREQUENCY, "daily")
            return store.as_dict()[CONF_FREQUENCY], store.stored

        value, stored = run(go())
        self.assertEqual(value, "daily")
        self.assertEqual(stored, {CONF_FREQUENCY: "daily"})

    def test_the_base_is_re_read_each_time_not_snapshotted(self):
        """An options flow can change the entry while the store is alive."""

        async def go():
            hass = await async_make_hass()
            live = {CONF_FREQUENCY: "weekly"}
            store = SettingsStore(hass, base=lambda: live)
            await store.async_load()
            before = store.as_dict()[CONF_FREQUENCY]
            live[CONF_FREQUENCY] = "monthly"
            return before, store.as_dict()[CONF_FREQUENCY]

        self.assertEqual(run(go()), ("weekly", "monthly"))

    def test_list_defaults_are_handed_out_as_copies(self):
        """Otherwise a caller mutating what it read poisons the default."""

        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass)
            await store.async_load()
            first = store.as_dict()[CONF_EXCLUDED_ENTITIES]
            first.append("update.poison")
            return store.as_dict()[CONF_EXCLUDED_ENTITIES]

        self.assertEqual(run(go()), [])


class TestPersistence(unittest.TestCase):
    def test_a_setting_survives_a_reload(self):
        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass)
            await store.async_load()
            await store.async_set(CONF_TIME_OF_DAY, "04:30")

            fresh = SettingsStore(hass)
            await fresh.async_load()
            return fresh.stored

        self.assertEqual(run(go()), {CONF_TIME_OF_DAY: "04:30"})

    def test_several_settings_write_once(self):
        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass)
            await store.async_load()
            await store.async_update({CONF_ENABLED: False, CONF_FREQUENCY: "weekly"})
            fresh = SettingsStore(hass)
            await fresh.async_load()
            return fresh.stored

        self.assertEqual(
            run(go()), {CONF_ENABLED: False, CONF_FREQUENCY: "weekly"}
        )

    def test_a_missing_file_loads_as_empty(self):
        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass)
            await store.async_load()
            return store.stored, store.loaded

        self.assertEqual(run(go()), ({}, True))


class TestUnknownKeys(unittest.TestCase):
    def test_setting_an_unknown_key_is_refused(self):
        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass)
            await store.async_load()
            try:
                await store.async_set("not_a_setting", 1)
            except KeyError as exc:
                return str(exc)
            return None

        self.assertIn("not_a_setting", run(go()))

    def test_an_unknown_key_in_the_file_is_ignored_on_load(self):
        """A downgrade must not resurrect a setting a later version removed."""

        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass)
            await store.async_load()
            await store.async_set(CONF_FREQUENCY, "weekly")
            # Write a key this version does not know, the way a newer one would.
            await store._store.save({CONF_FREQUENCY: "weekly", "from_the_future": 1})

            fresh = SettingsStore(hass)
            await fresh.async_load()
            return fresh.stored

        self.assertEqual(run(go()), {CONF_FREQUENCY: "weekly"})

    def test_updating_several_rejects_the_whole_batch(self):
        async def go():
            hass = await async_make_hass()
            store = SettingsStore(hass)
            await store.async_load()
            try:
                await store.async_update({CONF_FREQUENCY: "weekly", "bogus": 1})
            except KeyError:
                pass
            return store.stored

        self.assertEqual(run(go()), {}, "a rejected batch must write nothing")


if __name__ == "__main__":
    unittest.main()
