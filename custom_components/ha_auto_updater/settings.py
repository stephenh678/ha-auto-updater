"""Runtime settings, owned by the integration rather than the config entry.

Until 2.0.0 every switch, number and select persisted by rewriting the config
entry's options::

    new_options = {**self._entry.options, self._conf_key: value}
    self.hass.config_entries.async_update_entry(self._entry, options=new_options)

``async_update_entry`` fires the entry's update listener, and Home Assistant
runs that listener as its own task rather than awaiting it, so a toggle and the
listener interleaved. 1.5.2 patched the visible symptom — two concurrent setups
each arming a scan timer — with a lock, but the cause is that config entry
options are the wrong write target for runtime state. Options belong to the
options *flow*.

So settings live here instead, in one JSON file, written through
:class:`~.storage.JsonStore`. Reads resolve in three layers, lowest priority
first:

1. ``SETTING_DEFAULTS`` — every key this integration knows, with its default.
2. The config entry's ``data`` and ``options`` — what 1.x wrote. Kept as a
   read-only base so an entry that has not migrated still behaves, and so a
   rollback to 1.5.2 finds its settings exactly where it left them. 2.0.0
   never writes here.
3. The settings file — anything the user has changed since migrating.

Keeping layer 2 readable rather than deleting it on migration is deliberate:
this integration installs its own updates, so a rollback has to be possible
without the user retyping their configuration.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from .const import (
    CONF_ABORT_ON_BACKUP_FAILURE,
    CONF_ACTIONABLE_NOTIFICATIONS,
    CONF_AUTO_QUARANTINE,
    CONF_AUTO_RESTART,
    CONF_BACKUP_BEFORE_UPDATE,
    CONF_BACKUP_CLEANUP,
    CONF_BACKUP_KEEP_DAYS,
    CONF_BLOCKING_ENTITIES,
    CONF_DAY_OF_WEEK,
    CONF_DEBUG,
    CONF_ENABLED,
    CONF_EXCLUDED_ENTITIES,
    CONF_FREQUENCY,
    CONF_HEALTH_CHECK,
    CONF_INCLUDE_MAJOR,
    CONF_MAX_UPDATES_PER_RUN,
    CONF_MIN_DISK_SPACE_GB,
    CONF_MIN_RELEASE_AGE_DAYS,
    CONF_NOTIFY_FAILURE,
    CONF_NOTIFY_ON_NEW_UPDATES,
    CONF_NOTIFY_SERVICE,
    CONF_NOTIFY_SUCCESS,
    CONF_PRE_NOTIFY_DELAY,
    CONF_QUIET_END,
    CONF_QUIET_START,
    CONF_RETRY_DELAY,
    CONF_SKIP_BETA,
    CONF_STAGGER_DELAY,
    CONF_TIME_OF_DAY,
    CONF_UPDATE_ADDONS,
    CONF_UPDATE_FIRMWARE,
    CONF_UPDATE_HACS,
    CONF_UPDATE_SYSTEM,
    CONF_WEEKLY_DIGEST,
    DEFAULT_ABORT_ON_BACKUP_FAILURE,
    DEFAULT_ACTIONABLE_NOTIFICATIONS,
    DEFAULT_AUTO_QUARANTINE,
    DEFAULT_AUTO_RESTART,
    DEFAULT_BACKUP_BEFORE_UPDATE,
    DEFAULT_BACKUP_CLEANUP,
    DEFAULT_BACKUP_KEEP_DAYS,
    DEFAULT_BLOCKING_ENTITIES,
    DEFAULT_DAY_OF_WEEK,
    DEFAULT_DEBUG,
    DEFAULT_ENABLED,
    DEFAULT_EXCLUDED_ENTITIES,
    DEFAULT_FREQUENCY,
    DEFAULT_HEALTH_CHECK,
    DEFAULT_INCLUDE_MAJOR,
    DEFAULT_MAX_UPDATES_PER_RUN,
    DEFAULT_MIN_DISK_SPACE_GB,
    DEFAULT_MIN_RELEASE_AGE_DAYS,
    DEFAULT_NOTIFY_FAILURE,
    DEFAULT_NOTIFY_ON_NEW_UPDATES,
    DEFAULT_NOTIFY_SERVICE,
    DEFAULT_NOTIFY_SUCCESS,
    DEFAULT_PRE_NOTIFY_DELAY,
    DEFAULT_RETRY_DELAY,
    DEFAULT_SKIP_BETA,
    DEFAULT_STAGGER_DELAY,
    DEFAULT_TIME_OF_DAY,
    DEFAULT_UPDATE_ADDONS,
    DEFAULT_UPDATE_FIRMWARE,
    DEFAULT_UPDATE_HACS,
    DEFAULT_UPDATE_SYSTEM,
    DEFAULT_WEEKLY_DIGEST,
    SETTINGS_STATE_FILE,
)
from .storage import JsonStore

_LOGGER = logging.getLogger(__name__)

# Every setting this integration understands, with the value it takes when
# nothing has set it. Generated from the CONF_/DEFAULT_ pairs in const.py so
# the two cannot drift; a key with no DEFAULT_ constant is off when absent.
SETTING_DEFAULTS: dict[str, Any] = {
    CONF_ENABLED: DEFAULT_ENABLED,
    CONF_FREQUENCY: DEFAULT_FREQUENCY,
    CONF_TIME_OF_DAY: DEFAULT_TIME_OF_DAY,
    CONF_DAY_OF_WEEK: DEFAULT_DAY_OF_WEEK,
    CONF_PRE_NOTIFY_DELAY: DEFAULT_PRE_NOTIFY_DELAY,
    CONF_STAGGER_DELAY: DEFAULT_STAGGER_DELAY,
    CONF_RETRY_DELAY: DEFAULT_RETRY_DELAY,
    CONF_INCLUDE_MAJOR: DEFAULT_INCLUDE_MAJOR,
    CONF_SKIP_BETA: DEFAULT_SKIP_BETA,
    CONF_BACKUP_BEFORE_UPDATE: DEFAULT_BACKUP_BEFORE_UPDATE,
    CONF_ABORT_ON_BACKUP_FAILURE: DEFAULT_ABORT_ON_BACKUP_FAILURE,
    CONF_BACKUP_CLEANUP: DEFAULT_BACKUP_CLEANUP,
    CONF_BACKUP_KEEP_DAYS: DEFAULT_BACKUP_KEEP_DAYS,
    CONF_DEBUG: DEFAULT_DEBUG,
    CONF_AUTO_RESTART: DEFAULT_AUTO_RESTART,
    CONF_WEEKLY_DIGEST: DEFAULT_WEEKLY_DIGEST,
    CONF_AUTO_QUARANTINE: DEFAULT_AUTO_QUARANTINE,
    CONF_UPDATE_ADDONS: DEFAULT_UPDATE_ADDONS,
    CONF_UPDATE_HACS: DEFAULT_UPDATE_HACS,
    CONF_UPDATE_FIRMWARE: DEFAULT_UPDATE_FIRMWARE,
    CONF_UPDATE_SYSTEM: DEFAULT_UPDATE_SYSTEM,
    CONF_NOTIFY_SUCCESS: DEFAULT_NOTIFY_SUCCESS,
    CONF_NOTIFY_FAILURE: DEFAULT_NOTIFY_FAILURE,
    CONF_NOTIFY_SERVICE: DEFAULT_NOTIFY_SERVICE,
    CONF_NOTIFY_ON_NEW_UPDATES: DEFAULT_NOTIFY_ON_NEW_UPDATES,
    CONF_MAX_UPDATES_PER_RUN: DEFAULT_MAX_UPDATES_PER_RUN,
    CONF_MIN_DISK_SPACE_GB: DEFAULT_MIN_DISK_SPACE_GB,
    CONF_EXCLUDED_ENTITIES: DEFAULT_EXCLUDED_ENTITIES,
    CONF_MIN_RELEASE_AGE_DAYS: DEFAULT_MIN_RELEASE_AGE_DAYS,
    CONF_BLOCKING_ENTITIES: DEFAULT_BLOCKING_ENTITIES,
    CONF_ACTIONABLE_NOTIFICATIONS: DEFAULT_ACTIONABLE_NOTIFICATIONS,
    CONF_HEALTH_CHECK: DEFAULT_HEALTH_CHECK,
    CONF_QUIET_START: None,
    CONF_QUIET_END: None,}


class SettingsStore:
    """The integration's own settings, layered over the config entry."""

    def __init__(self, hass, base: Callable[[], dict] | None = None) -> None:
        self._store = JsonStore(hass, SETTINGS_STATE_FILE, "settings")
        # Callable, not a dict: the entry's options can change under us while
        # an options flow runs, and we always want the current view.
        self._base = base or (dict)
        self._values: dict[str, Any] = {}
        self._loaded = False

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def stored(self) -> dict:
        """Only what this store owns, without the defaults or the entry."""
        return dict(self._values)

    def as_dict(self) -> dict:
        """The effective settings: defaults, then the entry, then our own."""
        merged = {**SETTING_DEFAULTS, **self._base(), **self._values}
        # Two defaults are empty lists. Hand out copies so a caller that
        # mutates what it reads cannot poison the default for every other
        # install of this setting in the process.
        return {
            k: (list(v) if isinstance(v, list) else v) for k, v in merged.items()
        }

    def get(self, key: str, default: Any = None) -> Any:
        values = self.as_dict()
        return values.get(key, default)

    async def async_load(self) -> None:
        data = await self._store.load({})
        if isinstance(data, dict):
            # Ignore keys this version does not know: a downgrade must not be
            # able to resurrect a setting a later version removed.
            self._values = {k: v for k, v in data.items() if k in SETTING_DEFAULTS}
            unknown = set(data) - set(SETTING_DEFAULTS)
            if unknown:
                _LOGGER.debug(
                    "Auto Updater: ignoring %d unknown setting(s) in the settings "
                    "file: %s", len(unknown), ", ".join(sorted(unknown)),
                )
        self._loaded = True

    async def async_save(self) -> bool:
        return await self._store.save(dict(self._values))

    async def async_set(self, key: str, value: Any) -> bool:
        """Change one setting and persist it."""
        if key not in SETTING_DEFAULTS:
            raise KeyError(f"unknown setting: {key}")
        self._values[key] = value
        return await self.async_save()

    async def async_update(self, values: dict) -> bool:
        """Change several settings at once, with one write."""
        unknown = set(values) - set(SETTING_DEFAULTS)
        if unknown:
            raise KeyError("unknown setting(s): {}".format(", ".join(sorted(unknown))))
        self._values.update(values)
        return await self.async_save()

    async def async_seed(self, values: dict) -> bool:
        """Adopt these values wholesale. Used once, by the v1 migration."""
        self._values = {k: v for k, v in values.items() if k in SETTING_DEFAULTS}
        self._loaded = True
        return await self.async_save()

    async def async_remove(self) -> None:
        await self._store.remove()
        self._values = {}


def settings_from_entry(entry) -> dict:
    """The settings a 1.x entry holds, as the migration should adopt them.

    ``data`` then ``options``, matching how 1.x read them, filtered to keys
    this version knows. Anything absent is left absent rather than written at
    its default, so a later change to a default still reaches installs that
    never set it.
    """
    merged = {**dict(entry.data or {}), **dict(entry.options or {})}
    return {k: v for k, v in merged.items() if k in SETTING_DEFAULTS}
