"""Hold-back policies: snooze, skipped versions, release cooldown, blocking entities and quiet hours."""

import logging
from datetime import datetime, timedelta

from homeassistant.util import dt as dt_util

from .const import (
    CONF_BLOCKING_ENTITIES,
    CONF_MIN_DISK_SPACE_GB,
    CONF_MIN_RELEASE_AGE_DAYS,
    CONF_QUIET_END,
    CONF_QUIET_START,
    DEFAULT_BLOCKING_ENTITIES,
    DEFAULT_MIN_DISK_SPACE_GB,
    DEFAULT_MIN_RELEASE_AGE_DAYS,
    DEFAULT_SNOOZE_DAYS,
    ISSUE_QUARANTINED_PREFIX,
)
from .planning import Decision, in_quiet_hours, quiet_hours_text, quiet_window

_LOGGER = logging.getLogger(__name__)


class PoliciesMixin:
    """Hold-back policies: snooze, skipped versions, release cooldown, blocking entities and quiet hours."""

    def _min_release_age_days(self) -> int:
        try:
            return max(0, int(float(
                self.options.get(CONF_MIN_RELEASE_AGE_DAYS, DEFAULT_MIN_RELEASE_AGE_DAYS)
            )))
        except (TypeError, ValueError):
            return 0

    def _track_versions(self) -> bool:
        """Record when each pending version was first seen. Returns True if anything changed.

        Update entities don't expose release dates, so "first seen" stands in
        for release age. Tracking runs even while the cooldown is off, so
        turning it on later uses real first-seen dates. Entries are dropped
        only once an update is installed or skipped (state "off"); an entity
        that is unavailable during startup keeps its date.
        """
        now = dt_util.now().isoformat()
        changed = False
        for entity in self.hass.states.async_all("update"):
            eid = entity.entity_id
            if entity.state == "off":
                if self._seen_versions.pop(eid, None) is not None:
                    changed = True
                continue
            if entity.state != "on":
                continue
            latest = entity.attributes.get("latest_version")
            if not latest:
                continue
            record = self._seen_versions.get(eid)
            if isinstance(record, dict) and record.get("version") == str(latest):
                continue
            self._seen_versions[eid] = {"version": str(latest), "first_seen": now}
            changed = True
        return changed

    async def _async_track_versions(self) -> None:
        if self._track_versions():
            await self._save_seen_versions()

    def _cooldown_ready_at(self, entity_id: str, latest, days: int, now: datetime) -> datetime:
        """When this entity's pending version becomes old enough to install."""
        record = self._seen_versions.get(entity_id)
        first_seen = None
        if isinstance(record, dict) and record.get("version") == str(latest):
            first_seen = dt_util.parse_datetime(record.get("first_seen", "") or "")
        if first_seen is None:
            first_seen = now
        if first_seen.tzinfo is None:
            first_seen = dt_util.as_utc(first_seen)
        return first_seen + timedelta(days=days)

    async def _load_seen_versions(self) -> None:
        data = await self._seen_store.load({})
        if isinstance(data, dict):
            self._seen_versions = {
                k: v for k, v in data.items() if isinstance(v, dict) and "version" in v
            }

    async def _save_seen_versions(self) -> None:
        await self._seen_store.save(dict(self._seen_versions))

    def _active_blockers(self) -> list[dict]:
        """Configured blocking entities that are currently on."""
        blockers = []
        for eid in self.options.get(CONF_BLOCKING_ENTITIES, DEFAULT_BLOCKING_ENTITIES) or []:
            state = self.hass.states.get(eid)
            if state is not None and state.state == "on":
                blockers.append({
                    "entity_id": eid,
                    "name": state.attributes.get("friendly_name") or eid,
                })
        return blockers

    def _quiet_window(self):
        """The configured quiet hours as ((h, m), (h, m)), or None when off/invalid."""
        return quiet_window(
            self.options.get(CONF_QUIET_START), self.options.get(CONF_QUIET_END)
        )

    def _in_quiet_hours(self, now: datetime | None = None) -> bool:
        """True while the clock is inside the quiet window (may cross midnight)."""
        return in_quiet_hours(self._quiet_window(), now or dt_util.now())

    def _quiet_hours_text(self) -> str:
        return quiet_hours_text(self._quiet_window())

    def _run_blockers(self) -> list[tuple[Decision, bool]]:
        """Everything currently standing in a run's way, as data.

        Each entry is the blocking :class:`~.planning.Decision` and whether it
        applies only to automatic runs. Before 2.0.0 these reasons existed as
        bare booleans explained to the log, so "why didn't it run at 02:00?"
        was answerable from nowhere the user could see; the dry run and the
        last-run-status sensor both read this now.
        """
        out: list[tuple[Decision, bool]] = []

        if not self.enabled:
            out.append((
                Decision.block(
                    "disabled",
                    "Automatic updates are turned off, so no scheduled run will happen.",
                ),
                True,
            ))
        if getattr(self.hass.config, "safe_mode", False):
            out.append((
                Decision.block("safe_mode", "Home Assistant is running in Safe Mode."),
                False,
            ))

        min_disk_gb = float(
            self.options.get(CONF_MIN_DISK_SPACE_GB, DEFAULT_MIN_DISK_SPACE_GB)
        )
        space_ok, free_gb = self._check_disk_space(min_disk_gb)
        if not space_ok and free_gb is not None:
            out.append((
                Decision.block(
                    "low_disk_space",
                    f"Free disk space is {free_gb:.2f} GB, below the {min_disk_gb:.2f} GB minimum.",
                    free_gb=round(free_gb, 2),
                    minimum_gb=min_disk_gb,
                ),
                False,
            ))

        for b in self._active_blockers():
            out.append((
                Decision.block(
                    "blocking_entity",
                    "{} is on.".format(b["name"]),
                    entity_id=b["entity_id"],
                ),
                True,
            ))

        if self._in_quiet_hours():
            out.append((
                Decision.block(
                    "quiet_hours",
                    f"Quiet hours ({self._quiet_hours_text()}) are in effect.",
                ),
                True,
            ))
        return out

    def _blocker_dicts(self) -> list[dict]:
        """The blockers as plain dicts, the shape the sensor and dry run use."""
        return [
            d.as_dict() | {"automatic_runs_only": automatic_only}
            for d, automatic_only in self._run_blockers()
        ]

    def _refresh_decisions(self) -> None:
        """Recompute the cached blockers and advisories."""
        self.run_blockers = self._blocker_dicts()
        self.run_advisories = self._run_advisories()

    def _run_advisories(self) -> list[dict]:
        """Things worth telling the user that did not stop the run.

        The free-space guard fails open, so a broken probe must not be silent:
        without this it would read as "the guard passed".
        """
        min_disk_gb = float(
            self.options.get(CONF_MIN_DISK_SPACE_GB, DEFAULT_MIN_DISK_SPACE_GB)
        )
        if min_disk_gb <= 0:
            return []
        _ok, free_gb = self._check_disk_space(min_disk_gb)
        return self._disk_advisories(min_disk_gb, free_gb)

    @staticmethod
    def _disk_advisories(min_disk_gb: float, free_gb: float | None) -> list[dict]:
        """The advisory for a probe that has already run, so a caller holding
        its result does not have to measure the disk a second time."""
        if min_disk_gb <= 0 or free_gb is not None:
            return []
        return [{
            "reason": "disk_check_unavailable",
            "detail": (
                "Free disk space could not be measured, so the "
                f"{min_disk_gb:.2f} GB minimum was not enforced."
            ),
        }]

    def _skip_if_blocked(self) -> bool:
        """Skip an automatic run during quiet hours or while a blocking entity is on.

        Returns True if skipped.
        """
        blockers = self._active_blockers()
        quiet = self._in_quiet_hours()
        if not blockers and not quiet:
            # Dismiss unconditionally: the notification outlives a restart but
            # _blocked_notified does not, so trusting the flag leaves a stale
            # "Run Skipped" notice on the dashboard for good.
            self._dismiss_notification("ha_auto_updater_blocked")
            self._blocked_notified = False
            return False
        reasons: list[str] = []
        if blockers:
            names = ", ".join(b["name"] for b in blockers)
            reasons.append("**{}** {} on".format(names, "is" if len(blockers) == 1 else "are"))
        if quiet:
            reasons.append(f"quiet hours ({self._quiet_hours_text()}) are in effect")
        why = " and ".join(reasons)
        _LOGGER.info("Auto Updater: skipping automatic run — %s.", why.replace("**", ""))
        self._send_status_notification(
            "Run Skipped",
            f"The automatic update run was skipped because {why}. "
            "Updates will be tried again on the next run.",
            notification_id="ha_auto_updater_blocked",
        )
        self._blocked_notified = True
        self.last_run = dt_util.now()
        self.last_run_status = "Skipped (Blocked)" if blockers else "Skipped (Quiet hours)"
        # Keep the reason as data too, so the sensor can say why rather than
        # leaving the user to find it in the log.
        self.last_run_blockers = [
            d.as_dict() for d, _automatic_only in self._run_blockers() if not d
        ]
        self._notify_listeners()
        return True

    def _is_version_skipped(self, entity_id: str, latest) -> bool:
        skipped = self._skipped_versions.get(entity_id)
        if skipped is None:
            return False
        if skipped == str(latest):
            return True
        self._skipped_versions.pop(entity_id, None)  # a newer version arrived
        return False

    async def async_skip_version(self, entity_id: str) -> None:
        """Skip the version this update entity currently offers."""
        state = self.hass.states.get(entity_id)
        latest = state.attributes.get("latest_version") if state else None
        if not latest:
            raise ValueError(f"{entity_id} has no pending version to skip.")
        self._skipped_versions[entity_id] = str(latest)
        _LOGGER.info("Auto Updater: skipping version %s of %s.", latest, entity_id)
        await self._save_skipped_versions()
        await self._async_scan_pending(None)

    async def async_clear_skipped_version(self, entity_id: str | None = None) -> None:
        """Stop skipping one update's version, or every skipped version when None."""
        if entity_id:
            self._skipped_versions.pop(entity_id, None)
        else:
            self._skipped_versions.clear()
        await self._save_skipped_versions()
        await self._async_scan_pending(None)

    async def _load_skipped_versions(self) -> None:
        data = await self._skipped_store.load({})
        if isinstance(data, dict):
            self._skipped_versions = {k: v for k, v in data.items() if isinstance(v, str)}

    async def _save_skipped_versions(self) -> None:
        await self._skipped_store.save(dict(self._skipped_versions))

    def _is_snoozed(self, entity_id: str) -> bool:
        until = self._snoozed.get(entity_id)
        if not until:
            return False
        dt = dt_util.parse_datetime(until)
        if dt is None:
            self._snoozed.pop(entity_id, None)
            return False
        if dt.tzinfo is None:
            dt = dt_util.as_utc(dt)
        if dt <= dt_util.now():
            self._snoozed.pop(entity_id, None)  # expired — lazy cleanup
            self._clear_issue(f"{ISSUE_QUARANTINED_PREFIX}{entity_id}")
            return False
        return True

    def snoozed_summary(self) -> list:
        """Active snoozes for sensor display."""
        now = dt_util.now()
        out = []
        for eid, until in self._snoozed.items():
            dt = dt_util.parse_datetime(until)
            if dt is None:
                continue
            if dt.tzinfo is None:
                dt = dt_util.as_utc(dt)
            if dt > now:
                out.append({"entity_id": eid, "until": until})
        return out

    async def async_snooze_update(self, entity_id: str, days: int = DEFAULT_SNOOZE_DAYS) -> None:
        """Skip a specific update entity for the given number of days."""
        until = dt_util.now() + timedelta(days=days)
        self._snoozed[entity_id] = until.isoformat()
        _LOGGER.info("Auto Updater: snoozed %s for %d day(s) (until %s).", entity_id, days, until)
        await self._save_snooze()
        await self._async_scan_pending(None)

    async def async_clear_snooze(self, entity_id: str | None = None) -> None:
        """Clear a single snooze, or all snoozes when entity_id is None."""
        if entity_id:
            self._snoozed.pop(entity_id, None)
            self._clear_issue(f"{ISSUE_QUARANTINED_PREFIX}{entity_id}")
            _LOGGER.info("Auto Updater: cleared snooze for %s.", entity_id)
        else:
            self._snoozed.clear()
            for issue_id in self._quarantine_issue_ids():
                self._clear_issue(issue_id)
            _LOGGER.info("Auto Updater: cleared all snoozes.")
        await self._save_snooze()
        await self._async_scan_pending(None)

    async def _async_snooze_many(self, entity_ids: list[str], days: int) -> None:
        """Snooze several update entities at once (one save, one scan)."""
        until = (dt_util.now() + timedelta(days=days)).isoformat()
        for eid in entity_ids:
            self._snoozed[eid] = until
        _LOGGER.info("Auto Updater: snoozed %d update(s) for %d day(s).", len(entity_ids), days)
        await self._save_snooze()
        await self._async_scan_pending(None)

    async def _load_snooze(self) -> None:
        data = await self._snooze_store.load({})
        if isinstance(data, dict):
            self._snoozed = {k: v for k, v in data.items() if isinstance(v, str)}

    async def _save_snooze(self) -> None:
        await self._snooze_store.save(dict(self._snoozed))
