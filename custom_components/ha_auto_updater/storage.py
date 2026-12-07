"""Atomic JSON state files.

Auto Updater keeps seven pieces of state beside the Home Assistant config as
plain JSON: run history, the in-progress run marker, tracked backups, snoozed
and skipped updates, release-cooldown first-seen times, and the weekly digest
timestamp.

Every one of them used to carry its own copy of the same dance — read it in an
executor job, tolerate a missing or corrupt file, write to a temp file and
replace the real one so a crash mid-write cannot truncate it. This module
holds that once and leaves the coordinator only the part that actually
differs, which is the shape of the data.
"""
from __future__ import annotations

import json
import logging
import os

_LOGGER = logging.getLogger(__name__)


class JsonStore:
    """One JSON state file, read and written atomically off the event loop."""

    def __init__(self, hass, filename: str, label: str) -> None:
        self._hass = hass
        self._filename = filename
        self._label = label

    @property
    def path(self) -> str:
        """Full path, resolved late so tests and HA can relocate the config dir."""
        return self._hass.config.path(self._filename)

    async def load(self, default):
        """Parsed contents, or ``default`` when missing, unreadable or corrupt.

        A damaged state file is a reason to carry on with defaults, never to
        stop the integration loading, so this logs and falls back rather than
        raising at every call site.
        """
        path = self.path

        def _read():
            if not os.path.exists(path):
                return default
            with open(path, encoding="utf-8") as f:
                return json.load(f)

        try:
            return await self._hass.async_add_executor_job(_read)
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            _LOGGER.warning("Auto Updater: could not load %s — %s", self._label, exc)
            return default

    async def save(self, data, *, indent: int | None = 2) -> bool:
        """Write ``data`` atomically. False when it could not be written.

        ``default=str`` keeps a stray datetime from costing the whole file.
        """
        path = self.path
        tmp = path + ".tmp"

        def _write():
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=indent, default=str)
            os.replace(tmp, path)

        try:
            await self._hass.async_add_executor_job(_write)
            return True
        except OSError as exc:
            _LOGGER.error("Auto Updater: could not save %s — %s", self._label, exc)
            return False

    async def remove(self) -> None:
        """Delete the file when there is no longer any state worth keeping."""
        path = self.path

        def _remove():
            if os.path.exists(path):
                os.remove(path)

        try:
            await self._hass.async_add_executor_job(_remove)
        except OSError as exc:
            _LOGGER.error("Auto Updater: could not remove %s — %s", self._label, exc)
