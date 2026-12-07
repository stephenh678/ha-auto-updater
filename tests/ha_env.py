"""A real Home Assistant core for tests, without pytest-homeassistant-custom-component.

That plugin is unusable here: it pins Home Assistant to an older release than
the one this integration targets, and its time patching imports
``homeassistant.runner``, which imports ``fcntl`` and so cannot load on
Windows at all.

Everything the migration and run-recovery tests need turns out to be
constructible directly: a real ``HomeAssistant`` with a real ``EventBus``,
``StateMachine`` and executor, a real ``EntityRegistry``, and real
``ConfigEntry`` objects whose version and options Home Assistant's own
``ConfigEntries.async_update_entry`` mutates. No mocks, so a change in any of
those APIs fails the suite instead of passing against a stub that agrees with
whatever we assumed.
"""
from __future__ import annotations

import asyncio
import tempfile
from typing import Any

from homeassistant import loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

DOMAIN = "ha_auto_updater"


async def async_make_hass() -> HomeAssistant:
    """A real HomeAssistant rooted in a throwaway config directory.

    ``loader.async_setup`` is what seeds ``hass.data["integrations"]``; without
    it any config-entry operation raises KeyError. It is deliberately not a
    coroutine in current Home Assistant, so it is called, not awaited.
    """
    hass = HomeAssistant(tempfile.mkdtemp(prefix="ha_auto_updater_test_"))
    loader.async_setup(hass)

    # Order matters and is not obvious: the entity registry's load waits on
    # hass.config_entries, and its _async_load reaches into the device
    # registry, which async_get refuses to create implicitly. So config
    # entries first, then both registries created, then both loaded.
    # load_empty keeps them off a .storage file that does not exist.
    entries = ConfigEntries(hass, {})
    await entries.async_initialize()
    hass.config_entries = entries

    dr.async_setup(hass)
    if hasattr(er, "async_setup"):
        er.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    return hass


def make_entry(
    *,
    version: int = 1,
    minor_version: int = 1,
    data: dict | None = None,
    options: dict | None = None,
    title: str = "HA Auto Updater",
) -> ConfigEntry:
    """A real ConfigEntry, not a MagicMock standing in for one."""
    return ConfigEntry(
        version=version,
        minor_version=minor_version,
        domain=DOMAIN,
        title=title,
        data=data or {},
        options=options or {},
        source="user",
        unique_id=None,
        discovery_keys={},
        subentries_data=(),
    )


def register_entry(hass: HomeAssistant, entry: ConfigEntry) -> ConfigEntry:
    """Make an entry visible to hass.config_entries without setting it up.

    Setting it up would try to import and load the integration; these tests
    want the entry's identity and Home Assistant's own update/version plumbing,
    not a live component.
    """
    hass.config_entries._entries[entry.entry_id] = entry
    return entry


async def async_hass_with_entry(
    *, data: dict | None = None, options: dict | None = None, version: int = 1
) -> tuple[HomeAssistant, ConfigEntry]:
    """The usual pairing: a real core plus a registered real entry."""
    hass = await async_make_hass()
    entry = register_entry(hass, make_entry(version=version, data=data, options=options))
    return hass, entry


def set_update_state(
    hass: HomeAssistant,
    entity_id: str,
    *,
    installed: str | None = "1.0.0",
    latest: str | None = "1.1.0",
    title: str | None = None,
    state: str = "on",
    **attrs: Any,
) -> None:
    """Put a real update.* state into the real StateMachine."""
    attributes = {
        "installed_version": installed,
        "latest_version": latest,
        "friendly_name": title or entity_id.split(".", 1)[1].replace("_", " ").title(),
        **attrs,
    }
    hass.states.async_set(entity_id, state, attributes)


def register_update_entity(
    hass: HomeAssistant, entity_id: str, *, platform: str, unique_id: str | None = None
) -> None:
    """Register an update entity so platform-based classification can see it.

    _is_system_update reads the entity registry rather than the entity id, so a
    test that cares about system updates has to register, not just set state.
    """
    registry = er.async_get(hass)
    domain, object_id = entity_id.split(".", 1)
    registry.async_get_or_create(
        domain=domain,
        platform=platform,
        unique_id=unique_id or object_id,
        suggested_object_id=object_id,
    )


def run(coro):
    """Run one coroutine to completion, for the unittest-style suites."""
    return asyncio.run(coro)


async def async_shutdown(hass: HomeAssistant) -> None:
    """Drain pending work so a test does not leak tasks into the next one."""
    await hass.async_block_till_done()
