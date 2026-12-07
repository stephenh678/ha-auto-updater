"""Setting the coordinator up and tearing it down, against a real HA core.

The mocked tests cover behaviour; this covers the lifecycle itself: that
async_setup loads with nothing configured, that it leaves exactly the
subscriptions it says it does, and that async_unload leaves none behind. A
subscription that outlives an unload keeps firing against a dead coordinator
after an integration reload, which is the failure mode that is invisible in
tests built on mocks.
"""
from __future__ import annotations

import unittest

from custom_components.ha_auto_updater.coordinator import AutoUpdaterCoordinator
from tests import ha_env


class TestSetupAndUnload(unittest.TestCase):

    def _run(self, body):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                entry = ha_env.register_entry(hass, ha_env.make_entry())
                coord = AutoUpdaterCoordinator(hass, entry)
                await body(hass, coord)
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_setup_loads_with_nothing_configured(self):
        async def body(hass, coord):
            ha_env.set_update_state(hass, "update.a")
            await coord.async_setup()
            try:
                self.assertEqual(coord.last_run_status, "Never run")
                self.assertIsNotNone(coord._unsub_scan)
                self.assertIsNotNone(coord._unsub_states)
                self.assertIsNotNone(coord._unsub_registry)
                self.assertIn("update.a", coord._tracked_update_entities)
            finally:
                await coord.async_unload()
        self._run(body)

    def test_unload_leaves_no_subscriptions(self):
        async def body(hass, coord):
            ha_env.set_update_state(hass, "update.a")
            await coord.async_setup()
            await coord.async_unload()
            for name in (
                "_unsub_scan", "_unsub_states", "_unsub_registry",
                "_unsub_debounce", "_unsub_timer", "_unsub_resume",
                "_unsub_action",
            ):
                with self.subTest(subscription=name):
                    self.assertIsNone(getattr(coord, name))
            self.assertEqual(coord._tracked_update_entities, frozenset())
        self._run(body)

    def test_setup_is_idempotent(self):
        """An integration reload calls setup again on the same object."""
        async def body(hass, coord):
            ha_env.set_update_state(hass, "update.a")
            await coord.async_setup()
            first_scan = coord._unsub_scan
            await coord.async_setup()
            try:
                self.assertIsNot(coord._unsub_scan, first_scan)
            finally:
                await coord.async_unload()
        self._run(body)

    def test_a_scan_finds_a_real_pending_update(self):
        async def body(hass, coord):
            ha_env.set_update_state(
                hass, "update.a", installed="1.0.0", latest="1.1.0", title="A"
            )
            await coord.async_setup()
            try:
                self.assertEqual(coord.pending_count, 1)
                self.assertEqual(coord.pending_updates[0]["entity_id"], "update.a")
                self.assertEqual(coord.pending_updates[0]["latest_version"], "1.1.0")
            finally:
                await coord.async_unload()
        self._run(body)

    def test_an_entity_with_no_update_is_not_pending(self):
        async def body(hass, coord):
            ha_env.set_update_state(
                hass, "update.a", installed="1.0.0", latest="1.0.0", state="off"
            )
            await coord.async_setup()
            try:
                self.assertEqual(coord.pending_count, 0)
            finally:
                await coord.async_unload()
        self._run(body)


if __name__ == "__main__":
    unittest.main()
