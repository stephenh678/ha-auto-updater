"""The real-Home-Assistant fixture is itself worth testing.

If these fail, every test built on ha_env is testing something other than what
it claims to, which is exactly the failure mode 2.0.0 set out to remove.
"""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import EventBus, HomeAssistant, StateMachine
from homeassistant.helpers import entity_registry as er

from tests.ha_env import (
    async_make_hass,
    make_entry,
    register_entry,
    register_update_entity,
    run,
    set_update_state,
)


class TestRealHomeAssistant(unittest.TestCase):
    def test_core_objects_are_the_real_classes(self):
        async def go():
            hass = await async_make_hass()
            self.assertIsInstance(hass, HomeAssistant)
            self.assertIsInstance(hass.bus, EventBus)
            self.assertIsInstance(hass.states, StateMachine)
            self.assertNotIsInstance(hass, MagicMock)
            return hass

        run(go())

    def test_config_path_takes_varargs_like_the_real_one(self):
        """The exact signature two helpers got wrong before 2.0.0."""

        async def go():
            hass = await async_make_hass()
            one = hass.config.path("x.json")
            two = hass.config.path(".storage", "core.entity_registry")
            self.assertTrue(one.endswith("x.json"))
            self.assertIn("core.entity_registry", two)

        run(go())

    def test_executor_jobs_run(self):
        """JsonStore does all its IO through async_add_executor_job."""

        async def go():
            hass = await async_make_hass()
            self.assertEqual(await hass.async_add_executor_job(lambda: 7), 7)

        run(go())

    def test_entity_registry_is_real_and_queryable(self):
        async def go():
            hass = await async_make_hass()
            register_update_entity(hass, "update.core", platform="hassio")
            registry = er.async_get(hass)
            self.assertIsInstance(registry, er.EntityRegistry)
            entry = registry.async_get("update.core")
            self.assertIsNotNone(entry)
            self.assertEqual(entry.platform, "hassio")

        run(go())

    def test_states_round_trip(self):
        async def go():
            hass = await async_make_hass()
            set_update_state(hass, "update.thing", installed="1.0.0", latest="2.0.0")
            state = hass.states.get("update.thing")
            self.assertEqual(state.state, "on")
            self.assertEqual(state.attributes["installed_version"], "1.0.0")
            self.assertEqual(state.attributes["latest_version"], "2.0.0")

        run(go())


class TestRealConfigEntry(unittest.TestCase):
    def test_entry_is_the_real_class(self):
        entry = make_entry(options={"enabled": True})
        self.assertIsInstance(entry, ConfigEntry)
        self.assertEqual(entry.version, 1)
        self.assertEqual(entry.options, {"enabled": True})

    def test_home_assistant_updates_options_and_version(self):
        """Migration tests depend on HA's own mutation path, not a shim."""

        async def go():
            hass = await async_make_hass()
            entry = register_entry(hass, make_entry(options={"enabled": True}))

            hass.config_entries.async_update_entry(entry, options={"enabled": False})
            self.assertEqual(entry.options, {"enabled": False})

            hass.config_entries.async_update_entry(entry, version=2)
            self.assertEqual(entry.version, 2)

        run(go())

    def test_registered_entry_is_discoverable_by_domain(self):
        async def go():
            hass = await async_make_hass()
            entry = register_entry(hass, make_entry())
            found = hass.config_entries.async_entries("ha_auto_updater")
            self.assertEqual([e.entry_id for e in found], [entry.entry_id])

        run(go())


if __name__ == "__main__":
    unittest.main()
