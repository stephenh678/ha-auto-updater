"""Auto Updater coordinator — setup, scheduling and the entity-facing API.

Behaviour lives in the mixins: runner, verify, backup, notifications, history,
classify, policies.
"""

import asyncio
import logging
import shutil
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .backup import BackupMixin
from .classify import ClassifyMixin
from .const import (
    BACKUP_STATE_FILE,
    CONF_DAY_OF_WEEK,
    CONF_DEBUG,
    CONF_ENABLED,
    CONF_FREQUENCY,
    CONF_TIME_OF_DAY,
    DAYS_OF_WEEK,
    DEFAULT_DAY_OF_WEEK,
    DEFAULT_DEBUG,
    DEFAULT_ENABLED,
    DEFAULT_FREQUENCY,
    DEFAULT_TIME_OF_DAY,
    DIGEST_STATE_FILE,
    DOMAIN,
    FREQ_HOURLY,
    FREQ_WEEKLY,
    HISTORY_FILE,
    ISSUE_QUARANTINED_PREFIX,
    MOBILE_ACTION_EVENT,
    RUN_STATE_FILE,
    SEEN_STATE_FILE,
    SKIPPED_STATE_FILE,
    SNOOZE_STATE_FILE,
    UPDATE_DOMAIN,
    UPDATE_SCAN_DEBOUNCE_SECONDS,
)
from .history import HistoryMixin
from .notifications import NotificationsMixin
from .planning import _HA_SYSTEM_UPDATE_ENTITIES  # noqa: F401  (re-exported for tests)
from .policies import PoliciesMixin
from .runner import RunnerMixin
from .settings import SettingsStore
from .storage import JsonStore
from .verify import VerifyMixin

_LOGGER = logging.getLogger(__name__)

class AutoUpdaterCoordinator(
    RunnerMixin,
    VerifyMixin,
    BackupMixin,
    NotificationsMixin,
    HistoryMixin,
    ClassifyMixin,
    PoliciesMixin,
):
    """Manages scheduling, update execution, history, and debug logging."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._unsub_timer = None
        self._unsub_scan = None
        self._unsub_resume = None
        self._unsub_states = None
        self._unsub_registry = None
        self._unsub_debounce = None
        self._tracked_update_entities: frozenset[str] = frozenset()
        self._is_running = False
        self._scan_in_progress = False
        # Set by _create_backup when the backup didn't finish in time and may
        # still be running; installs must not start on top of it.
        self._last_backup_timed_out = False
        self._run_task: asyncio.Task | None = None
        self._listeners: list = []
        # System updates (Core/OS/Supervisor) that were triggered but whose
        # outcome could not be observed yet — verified on later scans.
        self._pending_verification: list[dict] = []
        # Updates queued behind a system-update restart, waiting for the
        # follow-up pass. Persisted so the pass survives the restart itself.
        self._deferred: list[dict] = []
        # Installed integration version (from manifest.json), set during entry setup
        self.version: str | None = None
        # Release cooldown: entity_id -> {"version": latest_version, "first_seen": iso}
        self._seen_versions: dict[str, dict] = {}
        # Pending updates held back by the release cooldown (for the sensor)
        self.cooldown_updates: list[dict] = []
        # Actionable pre-update notification: the token the waiting run accepts,
        # the action a user picked, and the event that ends the wait early
        self._action_token: str | None = None
        self._requested_action: str | None = None
        self._action_event: asyncio.Event | None = None
        self._unsub_action = None
        # A "run skipped" notification is showing because of a blocking entity
        self._blocked_notified = False
        # True between async_unload and the next async_setup, so a run that ends
        # after the unload can't re-arm the schedule of a coordinator that is gone
        self._unloaded = False
        # Consecutive failed pre-update backups, for the Repairs issue
        self._backup_failure_streak: int = 0
        # The master switch and the config-entry update listener can both ask
        # for a setup at the same moment, since the listener runs as its own
        # task. Serialised here so two of them can't each arm a scan timer.
        self._setup_lock = asyncio.Lock()

        # State exposed to sensor entities
        self.pending_count: int = 0
        self.pending_updates: list[dict] = []
        self.failed_updates: list[dict] = []
        self.last_run: datetime | None = None
        self.last_run_count: int = 0
        self.last_run_failed: int = 0
        self.last_run_status: str = "Never run"
        # Why the last run was held back, as data. The status string alone
        # could only say "Skipped (Blocked)"; the reasons lived in the log.
        self.last_run_blockers: list[dict] = []
        # Recomputed on every scan rather than read from the sensor, because
        # the disk-space guard behind it does a filesystem call and attribute
        # reads happen on every state write.
        self.run_blockers: list[dict] = []
        self.run_advisories: list[dict] = []
        self.last_run_duration: int = 0   # seconds
        self.next_run: datetime | None = None
        self.history: list[dict] = []
        self._previous_pending_count: int = -1   # -1 = first scan, never triggers notification
        self._last_digest_sent: datetime | None = None
        self._snoozed: dict[str, str] = {}       # entity_id -> ISO expiry timestamp
        self._skipped_versions: dict[str, str] = {}  # entity_id -> version to leave alone
        self._tracked_backups: list[dict] = []   # pre-update backups we created
        # Backups whose wait timed out: {"name", "created"}. Looked up by name on
        # a later run so they can still be tracked and auto-purged.
        self._unrecorded_backups: list[dict] = []

        # Persisted state. Each store owns one JSON file; the labels are what
        # the user sees in the log if a file can't be read or written.
        self._history_store = JsonStore(hass, HISTORY_FILE, "history")
        self._run_store = JsonStore(hass, RUN_STATE_FILE, "run state")
        self._backup_store = JsonStore(hass, BACKUP_STATE_FILE, "backup state")
        self._snooze_store = JsonStore(hass, SNOOZE_STATE_FILE, "snooze state")
        self._skipped_store = JsonStore(hass, SKIPPED_STATE_FILE, "skipped versions")
        self._seen_store = JsonStore(hass, SEEN_STATE_FILE, "version first-seen state")
        self._digest_store = JsonStore(hass, DIGEST_STATE_FILE, "digest state")
        # Settings live in their own file from 2.0.0. The config entry stays
        # readable underneath as the 1.x base, so an entry that has not
        # migrated still behaves and a rollback finds its configuration.
        self._settings = SettingsStore(
            hass, base=lambda: {**dict(self.entry.data or {}), **dict(self.entry.options or {})}
        )

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def options(self) -> dict:
        """The effective settings.

        One read path for all 34 of them, which is what made moving the write
        target a contained change rather than a rewrite of every call site.
        """
        return self._settings.as_dict()

    @property
    def settings(self) -> SettingsStore:
        return self._settings

    @property
    def enabled(self) -> bool:
        return self.options.get(CONF_ENABLED, DEFAULT_ENABLED)

    @property
    def debug(self) -> bool:
        return self.options.get(CONF_DEBUG, DEFAULT_DEBUG)

    @property
    def unloaded(self) -> bool:
        return self._unloaded

    @property
    def device_info(self) -> dict:
        """Device registry info shared by every entity of this config entry."""
        info = {
            "identifiers": {(DOMAIN, self.entry.entry_id)},
            "name": "HA Auto Updater",
            "manufacturer": "stephenh678",
            "entry_type": "service",
            "configuration_url": "https://github.com/stephenh678/ha-auto-updater",
        }
        if self.version:
            info["sw_version"] = self.version
        return info

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_setup(self) -> None:
        async with self._setup_lock:
            await self._async_setup_locked()

    async def _async_setup_locked(self) -> None:
        self._unloaded = False
        # First, because _apply_log_level and every guard below reads options.
        await self._settings.async_load()
        if self._unsub_scan is not None:
            self._unsub_scan()
            self._unsub_scan = None
        self._apply_log_level()
        await self._load_history()
        await self._load_digest_state()
        await self._load_snooze()
        await self._load_skipped_versions()
        await self._load_backup_state()
        await self._load_seen_versions()
        await self._async_reconcile_interrupted_run()
        await self._async_reschedule()
        # Scan for pending updates immediately, then every 30 minutes so the
        # sensor stays current between scheduled install runs.
        await self._async_scan_pending(None)
        # The interval is now a net under the state subscriptions below, not
        # the only way the sensor learns anything: until 2.0.0 an update that
        # appeared just after a scan sat unseen for up to 30 minutes.
        self._unsub_scan = async_track_time_interval(
            self.hass, self._async_scan_pending, timedelta(minutes=30)
        )
        self._async_resubscribe_update_entities()
        if self._unsub_registry is None:
            self._unsub_registry = self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED,
                self._handle_entity_registry_event,
            )
        # Buttons on the pre-update mobile notification
        if self._unsub_action is None:
            self._unsub_action = self.hass.bus.async_listen(
                MOBILE_ACTION_EVENT, self._async_handle_notification_action
            )

    async def async_unload(self) -> None:
        async with self._setup_lock:
            await self._async_unload_locked()

    async def _async_unload_locked(self) -> None:
        self._unloaded = True
        self._cancel_timer()
        if self._unsub_scan is not None:
            self._unsub_scan()
            self._unsub_scan = None
        if self._unsub_action is not None:
            self._unsub_action()
            self._unsub_action = None
        if self._unsub_resume is not None:
            self._unsub_resume()
            self._unsub_resume = None
        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None
        self._tracked_update_entities = frozenset()
        if self._unsub_registry is not None:
            self._unsub_registry()
            self._unsub_registry = None
        if self._unsub_debounce is not None:
            self._unsub_debounce()
            self._unsub_debounce = None
        # Stop a run that is sleeping in a pre-notify / stagger / retry wait so
        # an integration reload or HA shutdown doesn't leave it running detached.
        task = self._run_task
        if task is not None and not task.done():
            _LOGGER.info("Auto Updater: unloading — cancelling update run in progress.")
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110
                # We asked for the cancellation, and we are unloading: whatever
                # the run was in the middle of, there is nothing left to do
                # about it and nothing useful to log.
                pass
        self._run_task = None

    # ------------------------------------------------------------------
    # Debug logging
    # ------------------------------------------------------------------

    def _apply_log_level(self) -> None:
        level = logging.DEBUG if self.debug else logging.INFO
        logging.getLogger("custom_components.ha_auto_updater").setLevel(level)
        _LOGGER.debug("Auto Updater: debug logging %s.", "enabled" if self.debug else "disabled")

    # ------------------------------------------------------------------
    # Update freshness
    # ------------------------------------------------------------------

    @callback
    def _async_resubscribe_update_entities(self) -> None:
        """Watch every update entity, re-subscribing when the set changes.

        async_track_state_change_event takes a fixed list, so an integration
        added after setup would never be watched. The entity set is recomputed
        here, and this is called from setup, from the registry listener and
        after every scan, so a new update entity is picked up at the first of
        those — with the 30-minute interval behind it as a net.
        """
        if self._unloaded:
            return
        entity_ids = frozenset(
            state.entity_id for state in self.hass.states.async_all(UPDATE_DOMAIN)
        )
        if entity_ids == self._tracked_update_entities and self._unsub_states is not None:
            return
        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None
        self._tracked_update_entities = entity_ids
        if not entity_ids:
            return
        self._unsub_states = async_track_state_change_event(
            self.hass, sorted(entity_ids), self._handle_update_state_event
        )
        _LOGGER.debug(
            "Auto Updater: watching %d update entity/entities for changes.",
            len(entity_ids),
        )

    @callback
    def _handle_entity_registry_event(self, event) -> None:
        """An entity was added, removed or renamed: the watched set may differ."""
        if str(event.data.get("entity_id", "")).startswith(f"{UPDATE_DOMAIN}."):
            self._async_resubscribe_update_entities()

    @callback
    def _handle_update_state_event(self, event) -> None:
        """An update entity changed. Scan, once, shortly.

        Only a change that could alter what is pending counts: HA writes a
        state object for every attribute change, and an entity becoming
        unavailable and back again must not be mistaken for an update.
        """
        if self._unloaded or self._is_running:
            # During a run the installs themselves flip these states; the run
            # recomputes everything when it finishes.
            return
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if old_state is not None and new_state is not None and not self._update_state_differs(
            old_state, new_state
        ):
            return
        self._schedule_debounced_scan()

    @staticmethod
    def _update_state_differs(old_state, new_state) -> bool:
        """Whether two states of one update entity mean different work."""
        if old_state.state != new_state.state:
            return True
        return any(
            old_state.attributes.get(key) != new_state.attributes.get(key)
            for key in ("installed_version", "latest_version", "skipped_version")
        )

    @callback
    def _schedule_debounced_scan(self) -> None:
        """Collapse a burst of update-entity changes into one scan.

        A restart or an integration reload writes dozens of these within a
        second or two; one scan after the burst is both cheaper and more
        accurate than one per entity.
        """
        if self._unsub_debounce is not None:
            self._unsub_debounce()
            self._unsub_debounce = None

        async def _scan(_now) -> None:
            self._unsub_debounce = None
            if self._unloaded or self._is_running:
                return
            await self._async_scan_pending(None)

        self._unsub_debounce = async_call_later(
            self.hass, UPDATE_SCAN_DEBOUNCE_SECONDS, _scan
        )

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------

    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    async def _async_reschedule(self) -> None:
        self._cancel_timer()
        if self._unloaded:
            return
        if not self.enabled:
            self.next_run = None
            _LOGGER.debug("Auto Updater: disabled, not scheduling.")
            self._notify_listeners()
            return
        self.next_run = self._next_run_time()
        _LOGGER.info("Auto Updater: next run scheduled for %s", self.next_run)
        self._unsub_timer = async_track_point_in_time(
            self.hass, self._async_fire, self.next_run
        )
        self._notify_listeners()

    def _next_run_time(self) -> datetime:
        frequency = self.options.get(CONF_FREQUENCY, DEFAULT_FREQUENCY)
        time_str = self.options.get(CONF_TIME_OF_DAY, DEFAULT_TIME_OF_DAY)
        try:
            parts = str(time_str).split(":")
            hour, minute = int(parts[0]), int(parts[1])
        except (ValueError, AttributeError, IndexError):
            hour, minute = 2, 0

        now = dt_util.now()

        if frequency == FREQ_HOURLY:
            # Honour the configured minute: hourly at :30 means :30, not :00.
            candidate = now.replace(minute=minute, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(hours=1)
            return candidate

        if frequency == FREQ_WEEKLY:
            day_name = self.options.get(CONF_DAY_OF_WEEK, DEFAULT_DAY_OF_WEEK)
            target_weekday = DAYS_OF_WEEK.get(day_name, 0)
            days_ahead = (target_weekday - now.weekday()) % 7
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            candidate += timedelta(days=days_ahead)
            if candidate <= now:
                candidate += timedelta(weeks=1)
            return candidate

        # Daily (default for any non-weekly/hourly value, including legacy configs)
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    async def _async_fire(self, _now: datetime) -> None:
        try:
            await self.async_run_updates()
        except Exception:
            _LOGGER.exception("Auto Updater: scheduled run failed unexpectedly.")
        finally:
            # The timer is one-shot: without this, a failed run ends the schedule.
            await self._async_reschedule()

    # ------------------------------------------------------------------
    # Shared update filter & safety guards
    # ------------------------------------------------------------------

    async def async_set_setting(self, key: str, value) -> None:
        """Change one setting, persist it, and react to it.

        The single write path, replacing ``async_update_entry`` on the config
        entry. Nothing here runs as a detached task, so a toggle can no longer
        interleave with a listener reacting to the same toggle.
        """
        await self._settings.async_set(key, value)
        if key == CONF_DEBUG:
            self._apply_log_level()
        self._notify_listeners()

    async def async_set_settings(self, values: dict) -> None:
        """Change several settings at once — the options flow's write path."""
        await self._settings.async_update(values)
        self._apply_log_level()
        self._notify_listeners()

    async def async_apply_schedule_change(self) -> None:
        """Re-arm the timer and rescan after a schedule setting changed.

        The config-entry update listener used to do this, from its own task.
        Callers now await it, in order, on the same loop.
        """
        if self.enabled and self.unloaded:
            await self.async_setup()
            return
        await self._async_reschedule()
        await self._async_scan_pending(None)

    def _check_disk_space(self, min_gb: float) -> tuple[bool, float | None]:
        """Free space in the config dir. Returns (is_ok, free_gb).

        A failed measurement returns ``(True, None)``: it fails **open**. On an
        unattended install, blocking every update because the free-space probe
        broke would stop updates silently and indefinitely, which is a worse
        outcome than installing without the guard. ``None`` says the number is
        unknown rather than inventing a reassuring one — 1.x returned 999.0
        here, which read downstream as "plenty of room".
        """
        try:
            free = shutil.disk_usage(self.hass.config.config_dir).free
            free_gb = round(free / (1024 ** 3), 2)
            return free_gb >= min_gb, free_gb
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Auto Updater: could not measure free disk space (%s) — "
                "continuing without the minimum-space guard.", exc
            )
            return True, None

    # ------------------------------------------------------------------
    # Repairs issues
    # ------------------------------------------------------------------

    def _raise_issue(
        self,
        issue_id: str,
        translation_key: str,
        placeholders: dict[str, str],
        *,
        fixable: bool = False,
        data: dict | None = None,
    ) -> None:
        try:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=fixable,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=translation_key,
                translation_placeholders=placeholders,
                data=data,
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Auto Updater: could not raise repair issue %s — %s", issue_id, exc)

    def _clear_issue(self, issue_id: str) -> None:
        try:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Auto Updater: could not clear repair issue %s — %s", issue_id, exc)

    def _quarantine_issue_ids(self) -> list[str]:
        try:
            issues = list(ir.async_get(self.hass).issues)
        except Exception:  # noqa: BLE001
            return []
        return [
            issue_id
            for key in issues
            if isinstance(key, tuple) and len(key) == 2
            for domain, issue_id in [key]
            if domain == DOMAIN and isinstance(issue_id, str) and issue_id.startswith(ISSUE_QUARANTINED_PREFIX)
        ]

    def _reconcile_quarantine_issues(self) -> None:
        """Drop quarantine issues whose snooze ended or whose update got installed."""
        for issue_id in self._quarantine_issue_ids():
            entity_id = issue_id[len(ISSUE_QUARANTINED_PREFIX):]
            state = self.hass.states.get(entity_id)
            if not self._is_snoozed(entity_id) or (state is not None and state.state == "off"):
                self._clear_issue(issue_id)

    # ------------------------------------------------------------------
    # Listener pattern
    # ------------------------------------------------------------------

    def async_add_listener(self, callback) -> callable:
        self._listeners.append(callback)

        def _remove():
            self._listeners.remove(callback)

        return _remove

    def _notify_listeners(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Auto Updater: listener error — %s", exc)
