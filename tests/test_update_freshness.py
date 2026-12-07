"""Event-driven update freshness, against a real Home Assistant core.

Until 2.0.0 the pending sensor was refreshed only by a 30-minute timer, so an
update that appeared just after a scan went unreported for up to half an hour.
These tests use a real EventBus, StateMachine and entity registry, so the
subscriptions are genuinely exercised rather than asserted against a mock.
"""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant

from custom_components.ha_auto_updater import coordinator as coord_mod
from custom_components.ha_auto_updater.coordinator import AutoUpdaterCoordinator
from tests import ha_env

# The real two seconds would add a quarter-minute to the suite for no extra
# coverage; the debounce is exercised, just over a shorter window.
DEBOUNCE = 0.05


async def _make(hass: HomeAssistant) -> AutoUpdaterCoordinator:
    _hass, entry = hass, ha_env.register_entry(hass, ha_env.make_entry())
    coord = AutoUpdaterCoordinator(_hass, entry)
    coord._unloaded = False
    coord._async_scan_pending = AsyncMock()
    return coord


_REAL_DEBOUNCE = coord_mod.UPDATE_SCAN_DEBOUNCE_SECONDS


def setUpModule() -> None:
    coord_mod.UPDATE_SCAN_DEBOUNCE_SECONDS = DEBOUNCE


def tearDownModule() -> None:
    coord_mod.UPDATE_SCAN_DEBOUNCE_SECONDS = _REAL_DEBOUNCE


async def _settle(hass: HomeAssistant) -> None:
    """Let the debounce timer fire, then drain the loop."""
    await asyncio.sleep(DEBOUNCE + 0.1)
    await hass.async_block_till_done()


class TestSubscriptionSet(unittest.TestCase):

    def test_subscribes_to_every_update_entity(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a")
                ha_env.set_update_state(hass, "update.b")
                coord._async_resubscribe_update_entities()
                self.assertEqual(
                    coord._tracked_update_entities, frozenset({"update.a", "update.b"})
                )
                self.assertIsNotNone(coord._unsub_states)
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_resubscribes_when_a_new_update_entity_appears(self):
        """The reason the set is recomputed: async_track_state_change_event
        takes a fixed list, so an integration added later is never watched."""
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a")
                coord._async_resubscribe_update_entities()
                first = coord._unsub_states

                ha_env.set_update_state(hass, "update.new_integration")
                coord._async_resubscribe_update_entities()

                self.assertIsNot(coord._unsub_states, first)
                self.assertIn("update.new_integration", coord._tracked_update_entities)
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_unchanged_set_keeps_the_same_subscription(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a")
                coord._async_resubscribe_update_entities()
                first = coord._unsub_states
                coord._async_resubscribe_update_entities()
                self.assertIs(coord._unsub_states, first)
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_no_update_entities_means_no_subscription(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                coord._async_resubscribe_update_entities()
                self.assertIsNone(coord._unsub_states)
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())


class TestScanOnChange(unittest.TestCase):

    def test_an_update_appearing_triggers_a_scan(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a", state="off", latest="1.0.0")
                coord._async_resubscribe_update_entities()
                await hass.async_block_till_done()

                ha_env.set_update_state(hass, "update.a", state="on", latest="1.1.0")
                await _settle(hass)

                coord._async_scan_pending.assert_awaited_once()
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_a_burst_of_changes_costs_one_scan(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                for i in range(6):
                    ha_env.set_update_state(hass, f"update.e{i}", state="off")
                coord._async_resubscribe_update_entities()
                await hass.async_block_till_done()

                for i in range(6):
                    ha_env.set_update_state(hass, f"update.e{i}", state="on")
                await _settle(hass)

                coord._async_scan_pending.assert_awaited_once()
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_an_unrelated_attribute_change_is_ignored(self):
        """HA writes a new state object for any attribute change; only the
        ones that change what is pending are worth a scan."""
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a", release_summary="old")
                coord._async_resubscribe_update_entities()
                await hass.async_block_till_done()

                ha_env.set_update_state(hass, "update.a", release_summary="new")
                await _settle(hass)

                coord._async_scan_pending.assert_not_awaited()
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_a_version_change_at_the_same_state_does_trigger(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a", latest="1.1.0")
                coord._async_resubscribe_update_entities()
                await hass.async_block_till_done()

                ha_env.set_update_state(hass, "update.a", latest="1.2.0")
                await _settle(hass)

                coord._async_scan_pending.assert_awaited_once()
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_no_scan_while_a_run_is_installing(self):
        """The installs themselves flip these states; the run recomputes
        everything when it finishes."""
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a", state="on")
                coord._async_resubscribe_update_entities()
                await hass.async_block_till_done()
                coord._is_running = True

                ha_env.set_update_state(hass, "update.a", state="off")
                await _settle(hass)

                coord._async_scan_pending.assert_not_awaited()
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_a_pending_scan_is_dropped_when_the_entry_unloads(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a", state="off")
                coord._async_resubscribe_update_entities()
                await hass.async_block_till_done()

                ha_env.set_update_state(hass, "update.a", state="on")
                coord._unloaded = True
                await _settle(hass)

                coord._async_scan_pending.assert_not_awaited()
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())


class TestRegistryListener(unittest.TestCase):

    def test_an_update_entity_registry_event_resubscribes(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a")
                coord._async_resubscribe_update_entities()
                first = coord._unsub_states

                ha_env.set_update_state(hass, "update.b")
                coord._handle_entity_registry_event(
                    _FakeEvent({"action": "create", "entity_id": "update.b"})
                )

                self.assertIsNot(coord._unsub_states, first)
                self.assertIn("update.b", coord._tracked_update_entities)
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())

    def test_a_non_update_entity_event_is_ignored(self):
        async def go():
            hass = await ha_env.async_make_hass()
            try:
                coord = await _make(hass)
                ha_env.set_update_state(hass, "update.a")
                coord._async_resubscribe_update_entities()
                first = coord._unsub_states

                ha_env.set_update_state(hass, "update.b")
                coord._handle_entity_registry_event(
                    _FakeEvent({"action": "create", "entity_id": "light.kitchen"})
                )

                self.assertIs(coord._unsub_states, first)
            finally:
                await ha_env.async_shutdown(hass)
        ha_env.run(go())


class _FakeEvent:
    """Only `.data` is read, and a real registry event is awkward to forge."""

    def __init__(self, data: dict) -> None:
        self.data = data


if __name__ == "__main__":
    unittest.main()
