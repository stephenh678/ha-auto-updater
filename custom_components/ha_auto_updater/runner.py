"""Update run execution: scanning, installing, retry, verification, resume and health checks."""

import asyncio
import logging
import uuid
from datetime import datetime

from homeassistant.util import dt as dt_util

from .const import (
    ACTION_INSTALL_NOW,
    ACTION_SKIP_RUN,
    ACTION_SNOOZE,
    BACKUP_TIMEOUT_SECONDS,
    CONF_ABORT_ON_BACKUP_FAILURE,
    CONF_AUTO_QUARANTINE,
    CONF_AUTO_RESTART,
    CONF_BACKUP_BEFORE_UPDATE,
    CONF_HEALTH_CHECK,
    CONF_MIN_DISK_SPACE_GB,
    CONF_NOTIFY_FAILURE,
    CONF_NOTIFY_ON_NEW_UPDATES,
    CONF_NOTIFY_SUCCESS,
    CONF_PRE_NOTIFY_DELAY,
    CONF_RETRY_DELAY,
    CONF_STAGGER_DELAY,
    CONF_WEEKLY_DIGEST,
    DEFAULT_ABORT_ON_BACKUP_FAILURE,
    DEFAULT_AUTO_QUARANTINE,
    DEFAULT_AUTO_RESTART,
    DEFAULT_BACKUP_BEFORE_UPDATE,
    DEFAULT_HEALTH_CHECK,
    DEFAULT_MIN_DISK_SPACE_GB,
    DEFAULT_NOTIFY_FAILURE,
    DEFAULT_NOTIFY_ON_NEW_UPDATES,
    DEFAULT_NOTIFY_SUCCESS,
    DEFAULT_PRE_NOTIFY_DELAY,
    DEFAULT_RETRY_DELAY,
    DEFAULT_SNOOZE_DAYS,
    DEFAULT_STAGGER_DELAY,
    DEFAULT_WEEKLY_DIGEST,
    EVENT_ITEM_COMPLETE,
    EVENT_RUN_COMPLETE,
    EVENT_RUN_FINISHED,
    EVENT_UPDATE_START,
    FAILURE_ESCALATION_THRESHOLD,
    INSTALL_SETTLE_SECONDS,
    ISSUE_MARKETPLACE_WARNING,
    ISSUE_QUARANTINED_PREFIX,
    MARKETPLACE_WARNING_KEY,
    NO_UPDATES_NOTE,
    SYSTEM_UPDATE_POLL_SECONDS,
    SYSTEM_UPDATE_WATCH_SECONDS,
    VERIFY_GRACE_SECONDS,
)
from .planning import InstallOutcome, RunPhase
from .util import describe_error, entity_title

_LOGGER = logging.getLogger(__name__)


class RunnerMixin:
    """Update run execution: scanning, installing, retry, verification, resume and health checks."""

    async def _async_scan_pending(self, _now, verify_grace_seconds: int = 0) -> None:
        """Refresh pending_count and pending_updates without installing anything.

        Runs on startup and every 30 minutes so the sensor reflects the real-time
        state of update entities between scheduled install runs.

        verify_grace_seconds: a system update triggered less than this long ago
        is not called failed yet (see _async_verify_pending).
        """
        # Verification below can quarantine (snooze) an entity, and snoozing
        # triggers a scan of its own. The outer scan is about to recompute
        # everything anyway, so a nested scan is pure duplicate work.
        if self._scan_in_progress:
            return
        self._scan_in_progress = True
        try:
            await self._async_scan_pending_inner(verify_grace_seconds)
        finally:
            self._scan_in_progress = False

    async def _async_scan_pending_inner(self, verify_grace_seconds: int = 0) -> None:
        # Resolve any Core/OS/Supervisor installs whose result is still unknown
        try:
            await self._async_verify_pending(verify_grace_seconds)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Auto Updater: pending-update verification error — %s", exc)

        await self._async_track_versions()
        available, skipped = self._classify_updates(log_skips=False)
        self.cooldown_updates = [
            {"entity_id": s["entity_id"], "title": s["title"], "available_after": s.get("available_after")}
            for s in skipped
            if s["reason"] == "cooldown"
        ]
        self._reconcile_quarantine_issues()

        # A new integration may have added an update entity since the last
        # scan; pick it up for event-driven refresh while we are here.
        self._async_resubscribe_update_entities()
        self._refresh_decisions()

        self.pending_count = len(available)
        self.pending_updates = self._build_pending_list(available)

        # Prune items from failed_updates if they have been updated outside Auto Updater
        if self.failed_updates:
            still_failed = []
            for f in self.failed_updates:
                eid = f.get("entity_id")
                if eid:
                    st = self.hass.states.get(eid)
                    if st is not None and st.state != "on":
                        continue
                still_failed.append(f)
            self.failed_updates = still_failed

        _LOGGER.debug("Auto Updater: scan found %d pending update(s).", self.pending_count)
        self._notify_listeners()

        # Notify if new updates appeared since last scan
        if (
            self._previous_pending_count >= 0
            and self.pending_count > self._previous_pending_count
            and self.options.get(CONF_NOTIFY_ON_NEW_UPDATES, DEFAULT_NOTIFY_ON_NEW_UPDATES)
        ):
            new_count = self.pending_count - self._previous_pending_count
            _LOGGER.info("Auto Updater: %d new update(s) detected.", new_count)
            self._send_push_notification(
                "New Updates Available",
                f"{new_count} new update(s) available — {self.pending_count} total pending.",
            )
        self._previous_pending_count = self.pending_count

        # Weekly digest check — fires when 7+ days have elapsed since last digest
        if self.options.get(CONF_WEEKLY_DIGEST, DEFAULT_WEEKLY_DIGEST):
            now = dt_util.now()
            if self._last_digest_sent is None:
                # First time with digest enabled — start the 7-day clock from now
                # without firing immediately (there's no history worth summarising yet)
                self._last_digest_sent = now
                await self._save_digest_state()
            elif (now - self._last_digest_sent).total_seconds() >= 7 * 86400:
                await self._async_weekly_digest(now)

    async def async_scan_pending(self) -> None:
        """Public wrapper — refresh pending updates count without installing."""
        await self._async_scan_pending(None)

    async def async_run_updates(self, resume: bool = False, manual: bool = False) -> None:
        """Run a full update pass.

        resume=True is used for the follow-up pass after a system update
        (Core/OS/Supervisor) restart: the pre-update backup and notice were
        already done minutes earlier, so they are skipped.

        manual=True marks a run someone asked for (the Run updates now button
        or the run_updates service). Manual runs ignore blocking entities,
        which only hold back automatic runs.
        """
        if self._is_running:
            _LOGGER.warning("Auto Updater: run already in progress — skipping.")
            return
        self._is_running = True
        self.last_run_status = "Running"
        self._notify_listeners()
        await self._run_in_own_task(self._async_run_updates_task(resume, manual))

    async def _async_run_updates_task(self, resume: bool, manual: bool = False) -> None:
        try:
            await self._async_run_updates_inner(resume=resume, manual=manual)
        except asyncio.CancelledError:
            _LOGGER.warning("Auto Updater: update run cancelled.")
            # Persist whatever the run had achieved so far so failure counts and
            # the history sensor don't silently lose the partial run.
            await self._async_finalize_run_marker(note="Run cancelled (integration unloaded)")
            self.last_run_status = "Aborted (Cancelled)"
            raise
        finally:
            self._is_running = False
            self._run_task = None
            self._notify_listeners()

    async def _run_in_own_task(self, coro, cancelled_result=None):
        """Run update work in a task the coordinator owns, and wait for it.

        Unloading the integration cancels only that task. The caller (an
        automation, script, button press or service call) waits through a
        shield, so it isn't cancelled along with the run, and cancelling the
        caller doesn't abort a run that is part-way through installing.
        """
        task = asyncio.get_running_loop().create_task(coro)
        if not task.done():
            self._run_task = task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # the caller itself was cancelled; the run carries on
            return cancelled_result  # the run was cancelled (unload), not the caller

    async def async_install_single(self, entity_id: str) -> bool:
        """Manually install an update for a single entity with safety guards & backup."""
        if self._is_running:
            _LOGGER.warning("Auto Updater: run already in progress — skipping single install of %s.", entity_id)
            return False

        self._is_running = True
        self._notify_listeners()
        return await self._run_in_own_task(
            self._async_install_single_task(entity_id), cancelled_result=False
        )

    async def _async_install_single_task(self, entity_id: str) -> bool:
        try:
            # --- Safe Mode Guard ---
            if getattr(self.hass.config, "safe_mode", False):
                _LOGGER.warning("Auto Updater: Home Assistant is running in Safe Mode — aborting manual update for %s.", entity_id)
                return False

            # --- Disk Space Guard ---
            min_disk_gb = float(self.options.get(CONF_MIN_DISK_SPACE_GB, DEFAULT_MIN_DISK_SPACE_GB))
            space_ok, free_gb = self._check_disk_space(min_disk_gb)
            if not space_ok:
                _LOGGER.error(
                    "Auto Updater: insufficient disk space (%.2f GB available, %.2f GB required) — aborting manual update for %s.",
                    free_gb, min_disk_gb, entity_id,
                )
                self._send_status_notification(
                    "Storage Warning — Update Aborted",
                    f"Available disk space ({free_gb:.2f} GB) is below the configured minimum ({min_disk_gb:.2f} GB). Update for {entity_id} aborted.",
                    notification_id="ha_auto_updater_low_storage",
                )
                return False

            # --- Entity State Check ---
            current_state = self.hass.states.get(entity_id)
            if current_state is None or current_state.state != "on":
                _LOGGER.info("Auto Updater: %s is not available for update or already up to date.", entity_id)
                return False

            attrs = current_state.attributes
            title = entity_title(current_state)
            installed = attrs.get("installed_version", "?")
            latest = attrs.get("latest_version", "?")
            release_url = attrs.get("release_url")
            restart_required = self._needs_restart(entity_id, attrs)
            is_system_update = self._is_system_update(entity_id)

            # --- Backup ---
            backup_enabled: bool = self.options.get(CONF_BACKUP_BEFORE_UPDATE, DEFAULT_BACKUP_BEFORE_UPDATE)
            abort_on_backup_failure: bool = self.options.get(
                CONF_ABORT_ON_BACKUP_FAILURE, DEFAULT_ABORT_ON_BACKUP_FAILURE
            )
            if backup_enabled:
                _LOGGER.info("Auto Updater: creating backup before manual update of %s…", entity_id)
                outcome = await self._async_take_pre_update_backup(
                    f"A backup is being created before installing update for {title}.",
                    {"entity_id": entity_id},
                )
                if outcome == "ok":
                    _LOGGER.info("Auto Updater: backup completed successfully.")
                    self._send_status_notification(
                        "Backup complete",
                        f"Backup created successfully. Installing update for {title} now.",
                        notification_id="ha_auto_updater_backup_done",
                    )
                else:
                    if outcome == "timed_out":
                        _LOGGER.error(
                            "Auto Updater: pre-update backup still running after %d min — aborting update for %s "
                            "so it doesn't install while the backup is being written.",
                            BACKUP_TIMEOUT_SECONDS // 60, entity_id,
                        )
                        self._send_status_notification(
                            "Backup Timed Out — Update Aborted",
                            f"The pre-update backup did not finish within {BACKUP_TIMEOUT_SECONDS // 60} minutes and may still be running. "
                            f"Update of {title} aborted; try again once the backup completes.",
                            notification_id="ha_auto_updater_backup_failed",
                        )
                        return False
                    if abort_on_backup_failure:
                        _LOGGER.error(
                            "Auto Updater: pre-update backup failed and strict backup mode is enabled — aborting update for %s.",
                            entity_id,
                        )
                        self._send_status_notification(
                            "Backup Failed — Update Aborted",
                            f"Pre-update backup failed. Update of {title} aborted due to strict backup requirement.",
                            notification_id="ha_auto_updater_backup_failed",
                        )
                        return False
                    _LOGGER.warning("Auto Updater: backup failed or unavailable, proceeding anyway.")

            self._dismiss_notification("ha_auto_updater_backup_done")
            retry_delay = int(self.options.get(CONF_RETRY_DELAY, DEFAULT_RETRY_DELAY))

            # A health check only makes sense where the thing is expected to
            # come back on its own: not for a system update, not where HA
            # itself restarts. Before 2.0.0 only the run loop did this, so a
            # manual install of exactly the same update went unchecked.
            health_snapshot: dict[str, str] = {}
            if (
                self.options.get(CONF_HEALTH_CHECK, DEFAULT_HEALTH_CHECK)
                and not is_system_update
                and not restart_required
            ):
                health_snapshot = self._health_snapshot(entity_id)

            # --- Install with retry ---
            if is_system_update:
                # Same run marker a full run writes: a Core/OS restart part-way
                # through the install must not lose the record of it.
                single_marker = self._new_run_record(dt_util.now(), False, [])
                single_marker["deferred"] = list(self._deferred)
                single_marker["current"] = {
                    "entity_id": entity_id, "title": title,
                    "from": installed, "to": latest, "release_url": release_url,
                }
                await self._async_enter_phase(single_marker, RunPhase.INSTALLING)
            outcome, error = await self._install_with_retry(
                entity_id, title, latest, is_system_update, retry_delay
            )
            if is_system_update and outcome != InstallOutcome.PENDING:
                # A pending outcome clears the marker once it is on the verification list.
                await self._save_run_state(None)
            success = outcome != InstallOutcome.FAILED
            pending = outcome == InstallOutcome.PENDING
            self.hass.bus.async_fire(
                EVENT_ITEM_COMPLETE,
                {
                    "entity_id": entity_id, "title": title, "success": success,
                    "pending_verification": pending, "from": installed, "to": latest,
                    "error": error,
                },
            )
            if pending:
                _LOGGER.info(
                    "Auto Updater: %s install triggered (%s → %s, manual) — outcome "
                    "will be verified on the next scan.", title, installed, latest,
                )
                self._send_status_notification(
                    "Update triggered",
                    f"{title} {installed} → {latest} has been handed to the Supervisor. Home Assistant may restart; "
                    "the result is confirmed on the next scan.",
                    notification_id="ha_auto_updater_pending_verification",
                )
            elif success:
                _LOGGER.info("Auto Updater: ✓ %s  %s → %s (manual update)", title, installed, latest)

            run_time = dt_util.now()
            scan_grace = 0
            notify_success: bool = self.options.get(CONF_NOTIFY_SUCCESS, DEFAULT_NOTIFY_SUCCESS)
            item = {
                "entity_id": entity_id, "title": title,
                "from": installed, "to": latest, "release_url": release_url,
            }
            if error:
                item["error"] = error

            if success and not pending and health_snapshot:
                unhealthy = await self._async_health_check(health_snapshot)
                if unhealthy:
                    item["unhealthy"] = unhealthy
                    _LOGGER.warning(
                        "Auto Updater: %s installed, but these did not recover: %s",
                        title, ", ".join(unhealthy),
                    )

            if success and pending:
                triggered = {**item, "triggered_at": run_time.isoformat()}
                self._pending_verification.append(triggered)
                await self._save_run_state(None)
                await self._append_and_save_history(
                    self._build_history_entry(
                        run_time, [], [], 0, triggered=[triggered],
                        note=f"Manual update of {title} triggered",
                    )
                )
                scan_grace = VERIFY_GRACE_SECONDS
            elif success:
                await self._append_and_save_history(
                    self._build_history_entry(
                        run_time, [item], [], 0, note=f"Manual update of {title}"
                    )
                )
                if notify_success:
                    self._send_success_notification([item])
                    self._send_push_notification("Updates Installed", f"{title} updated successfully to {latest}.")
            else:
                await self._append_and_save_history(
                    self._build_history_entry(
                        run_time, [], [item], 0, note=f"Manual update failed for {title}"
                    )
                )
                await self._handle_failures([item])

            await self._async_scan_pending(None, verify_grace_seconds=scan_grace)

            # Auto-restart if needed
            auto_restart: bool = self.options.get(CONF_AUTO_RESTART, DEFAULT_AUTO_RESTART)
            if success and not is_system_update and auto_restart and restart_required:
                _LOGGER.info("Auto Updater: restarting HA — %s update requires restart.", title)
                self._send_status_notification(
                    "Restarting…",
                    f"HA is restarting to apply update for {title}.",
                )
                await asyncio.sleep(3)
                await self.hass.services.async_call("homeassistant", "restart")

            return success
        finally:
            self._is_running = False
            self._run_task = None
            self._notify_listeners()

    async def _async_run_updates_inner(self, resume: bool = False, manual: bool = False) -> None:
        """Run one update pass, phase by phase.

        Each phase below is its own coroutine. The guards, the backup and the
        pre-update wait can each end the run before anything is installed, and
        say so by returning False.
        """
        _LOGGER.info(
            "Auto Updater: checking for available updates%s…",
            " (follow-up pass)" if resume else "",
        )

        if not self._check_run_guards(manual):
            return

        run_start = dt_util.now()

        available = await self._async_build_run_queue()
        if not available:
            await self._async_record_no_updates(run_start)
            return

        titles = [c.title for c in available]
        _LOGGER.info("Auto Updater: %d update(s) available — %s", len(available), titles)
        self.hass.bus.async_fire(
            EVENT_UPDATE_START,
            {"available_count": len(available), "titles": titles},
        )

        # The record exists before the first thing that can be interrupted.
        # 1.x only wrote it once the backup and the pre-update wait were both
        # behind it, so a restart during either left no trace of the run at
        # all — and took any persisted follow-up queue with it.
        record = self._new_run_record(run_start, resume, list(self.pending_updates))
        record["deferred"] = list(self._deferred)
        await self._save_run_state(record)

        if not await self._async_run_pre_update_backup(resume, record=record):
            await self._async_discard_run_record()
            return

        if not await self._async_await_pre_update_delay(
            available, titles, resume, manual, record=record
        ):
            await self._async_discard_run_record()
            return

        results = await self._async_install_queue(
            available, resume, run_start, record=record
        )
        await self._async_persist_run_results(results, run_start, resume)
        await self._async_send_run_notifications(results)
        await self._async_restart_if_needed(results)

    # ------------------------------------------------------------------
    # Run phases
    # ------------------------------------------------------------------

    def _check_run_guards(self, manual: bool) -> bool:
        """Safe Mode, blocking entities and disk space. False ends the run."""
        if getattr(self.hass.config, "safe_mode", False):
            _LOGGER.warning("Auto Updater: Home Assistant is running in Safe Mode — aborting update run.")
            self.last_run_status = "Aborted (Safe Mode)"
            self._notify_listeners()
            return False

        # Blocking entities hold back automatic runs only.
        if not manual and self._skip_if_blocked():
            return False

        min_disk_gb = float(self.options.get(CONF_MIN_DISK_SPACE_GB, DEFAULT_MIN_DISK_SPACE_GB))
        space_ok, free_gb = self._check_disk_space(min_disk_gb)
        # From the probe just made, so history records what this run could not
        # enforce without measuring the disk again.
        self.run_advisories = self._disk_advisories(min_disk_gb, free_gb)
        if not space_ok:
            _LOGGER.error(
                "Auto Updater: insufficient disk space (%.2f GB available, %.2f GB required) — aborting update run.",
                free_gb, min_disk_gb,
            )
            self._send_status_notification(
                "Storage Warning — Run Aborted",
                f"Available disk space ({free_gb:.2f} GB) is below the configured minimum ({min_disk_gb:.2f} GB). Update run aborted.",
                notification_id="ha_auto_updater_low_storage",
            )
            self.last_run_status = "Aborted (Low Storage)"
            self._notify_listeners()
            return False

        return True

    async def _async_build_run_queue(self) -> list:
        """The update entities this run will install, in the order it will install them.

        System updates (Core, OS, Supervisor) sort last so a restart they
        trigger can't interrupt anything else, and the per-run cap applies
        after that ordering.
        """
        _LOGGER.debug(
            "Auto Updater: %d total update entities found.",
            len(self.hass.states.async_all("update")),
        )
        await self._async_track_versions()
        available, skipped = self._classify_updates(log_skips=True)
        available = self._shape_run_queue(available, skipped, log_cap=True)

        self.pending_count = len(available)
        self.pending_updates = self._build_pending_list(available)
        self._notify_listeners()
        return available

    async def _async_record_no_updates(self, run_start: datetime) -> None:
        """Nothing to install: record the run and drop any queued follow-up pass."""
        _LOGGER.info("Auto Updater: no updates available.")
        self.last_run = run_start
        self.last_run_count = 0
        self.last_run_failed = 0
        self.last_run_duration = 0
        self.last_run_status = "No updates"
        self.failed_updates = []
        if self._deferred:
            # Nothing is left to install, so the queued follow-up pass is moot.
            # Left in place it would be re-armed after every restart.
            self._deferred = []
            await self._save_run_state(None)
        await self._append_no_update_entry({
            "timestamp": run_start.isoformat(),
            "updated": [],
            "failed": [],
            "total_updated": 0,
            "total_failed": 0,
            "duration_seconds": 0,
            "note": NO_UPDATES_NOTE,
        })
        self.hass.bus.async_fire(EVENT_RUN_COMPLETE, {"total_updated": 0, "total_failed": 0})
        self.hass.bus.async_fire(EVENT_RUN_FINISHED, {"total_updated": 0, "total_failed": 0, "duration_seconds": 0})
        self._notify_listeners()

    async def _async_run_pre_update_backup(
        self, resume: bool, *, record: dict | None = None
    ) -> bool:
        """Take the pre-update backup. False ends the run.

        A backup that timed out ends the run whatever strict mode says: it may
        still be writing, and installing on top of that is the one case
        "proceed anyway" was never meant to cover.
        """
        if not self.options.get(CONF_BACKUP_BEFORE_UPDATE, DEFAULT_BACKUP_BEFORE_UPDATE):
            return True
        if resume:
            _LOGGER.info("Auto Updater: follow-up pass — reusing the backup taken before the interrupted run.")
            return True

        if record is not None:
            await self._async_enter_phase(record, RunPhase.BACKING_UP)

        _LOGGER.info("Auto Updater: creating backup before updates…")
        outcome = await self._async_take_pre_update_backup(
            "A backup is being created before installing updates.", {}
        )

        if outcome == "ok":
            _LOGGER.info("Auto Updater: backup completed successfully.")
            self._send_status_notification(
                "Backup complete",
                "Backup created successfully. Installing updates now.",
                notification_id="ha_auto_updater_backup_done",
            )
            return True

        if outcome == "timed_out":
            _LOGGER.error(
                "Auto Updater: pre-update backup still running after %d min — aborting update run.",
                BACKUP_TIMEOUT_SECONDS // 60,
            )
            self._send_status_notification(
                "Backup Timed Out — Run Aborted",
                f"The pre-update backup did not finish within {BACKUP_TIMEOUT_SECONDS // 60} minutes and may still be running. "
                "Update run aborted; updates will be retried on the next run.",
                notification_id="ha_auto_updater_backup_failed",
            )
            self.last_run = dt_util.now()
            self.last_run_status = "Aborted (Backup Timeout)"
            self._notify_listeners()
            return False

        if self.options.get(CONF_ABORT_ON_BACKUP_FAILURE, DEFAULT_ABORT_ON_BACKUP_FAILURE):
            _LOGGER.error(
                "Auto Updater: pre-update backup failed and strict backup mode is enabled — aborting update run."
            )
            self._send_status_notification(
                "Backup Failed — Run Aborted",
                "Pre-update backup failed. Update run aborted due to strict backup requirement.",
                notification_id="ha_auto_updater_backup_failed",
            )
            self.last_run = dt_util.now()
            self.last_run_status = "Aborted (Backup Failed)"
            self._notify_listeners()
            return False

        _LOGGER.warning("Auto Updater: backup failed or unavailable, proceeding anyway.")
        return True

    async def _async_await_pre_update_delay(
        self, available: list, titles: list[str], resume: bool, manual: bool,
        *, record: dict | None = None,
    ) -> bool:
        """Give notice, then wait out the pre-update delay. False ends the run.

        The wait ends early if a notification button is pressed or the Enabled
        switch goes off, and the buttons can skip the run or snooze everything
        in it.
        """
        pre_notify_delay = int(self.options.get(CONF_PRE_NOTIFY_DELAY, DEFAULT_PRE_NOTIFY_DELAY))
        if pre_notify_delay <= 0 or resume:
            return True

        if record is not None:
            await self._async_enter_phase(record, RunPhase.WAITING)

        _LOGGER.info(
            "Auto Updater: sending pre-update notice, waiting %d min before installing…",
            pre_notify_delay,
        )
        # Only a notification sent for THIS wait can act on it: stale buttons
        # on older notifications carry a different token and are ignored.
        token = uuid.uuid4().hex[:12] if self._actionable_push_available() else None
        self._action_event = asyncio.Event()
        self._requested_action = None
        self._action_token = token
        self._send_pre_update_notification(titles, pre_notify_delay)
        if token:
            self._send_pre_update_push(titles, pre_notify_delay, token)
        try:
            # Wait in short slices so flipping the Enabled switch aborts
            # promptly; a notification button ends the wait immediately.
            remaining = pre_notify_delay * 60
            while remaining > 0 and self.enabled and self._requested_action is None:
                step = min(15, remaining)
                try:
                    await asyncio.wait_for(self._action_event.wait(), timeout=step)
                except TimeoutError:
                    pass
                remaining -= step
        finally:
            self._action_token = None
            self._action_event = None
        action = self._requested_action
        self._requested_action = None
        if token:
            self._clear_pre_update_push()

        # Abort if disabled during the wait
        if not self.enabled:
            _LOGGER.info("Auto Updater: disabled during pre-update wait — aborting.")
            self.last_run = dt_util.now()
            self.last_run_status = "Aborted"
            self._notify_listeners()
            return False

        if action == ACTION_SKIP_RUN:
            _LOGGER.info("Auto Updater: run skipped from the pre-update notification.")
            self._dismiss_notification("ha_auto_updater_pre_update")
            self.last_run = dt_util.now()
            self.last_run_status = "Skipped (from notification)"
            self._notify_listeners()
            return False
        if action == ACTION_SNOOZE:
            _LOGGER.info(
                "Auto Updater: snoozing %d update(s) for %d days from the pre-update notification.",
                len(available), DEFAULT_SNOOZE_DAYS,
            )
            self._dismiss_notification("ha_auto_updater_pre_update")
            await self._async_snooze_many([e.entity_id for e in available], DEFAULT_SNOOZE_DAYS)
            self.last_run = dt_util.now()
            self.last_run_status = "Snoozed (from notification)"
            self._notify_listeners()
            return False
        if action == ACTION_INSTALL_NOW:
            _LOGGER.info("Auto Updater: installing now, as requested from the pre-update notification.")

        # Someone may have turned a blocking entity on after seeing the notice.
        if not manual and self._skip_if_blocked():
            self._dismiss_notification("ha_auto_updater_pre_update")
            return False

        return True

    async def _async_install_queue(
        self, available: list, resume: bool, run_start: datetime,
        *, record: dict | None = None,
    ) -> dict:
        """Install each queued update in turn and report what happened.

        A run marker is persisted before and after every item, so a restart
        part-way through (a Core/OS update, a crash, a reload) can be
        reconstructed into history on the next startup. Triggering a system
        update ends the loop: what is left becomes the follow-up pass.
        """
        stagger_delay = int(self.options.get(CONF_STAGGER_DELAY, DEFAULT_STAGGER_DELAY))
        retry_delay = int(self.options.get(CONF_RETRY_DELAY, DEFAULT_RETRY_DELAY))

        updated_items: list[dict] = []
        failed_items: list[dict] = []
        triggered_items: list[dict] = []   # system updates awaiting verification
        deferred_items: list[dict] = []    # queued behind a system update restart
        unhealthy_items: list[dict] = []   # installed, but the app or device did not come back
        restart_required_map: dict[str, bool] = {}  # entity_id -> requires restart
        system_updates_triggered = False

        # Dismiss pre-update and backup notifications — installs are starting now
        self._dismiss_notification("ha_auto_updater_pre_update")
        self._dismiss_notification("ha_auto_updater_backup_done")

        # The caller's record, carried through from before the backup. A
        # direct call (a test, a resumed partial run) gets a fresh one. Items
        # were already built by _async_build_run_queue for the same entities.
        run_marker = record if record is not None else self._new_run_record(
            run_start, resume, list(self.pending_updates)
        )
        self._deferred = []  # this run supersedes any queued follow-up
        run_marker["deferred"] = []
        await self._async_enter_phase(run_marker, RunPhase.INSTALLING)

        for i, candidate in enumerate(available):
            entity_id = candidate.entity_id
            needs_restart = self._needs_restart(entity_id, None)
            restart_required_map[entity_id] = needs_restart

            # Stagger delay before each update (except the first)
            if i > 0 and stagger_delay > 0:
                _LOGGER.debug("Auto Updater: stagger — waiting %ds before next update…", stagger_delay)
                await asyncio.sleep(stagger_delay)

            outcome, item, is_system_update = await self._async_install_one(
                candidate, needs_restart, retry_delay, run_marker
            )

            if outcome == InstallOutcome.SKIPPED:
                continue
            if outcome == InstallOutcome.SUCCESS:
                updated_items.append(item)
                run_marker["updated"].append(item)
                if item.get("unhealthy"):
                    unhealthy_items.append(item)
            elif outcome == InstallOutcome.PENDING:
                triggered_items.append(item)
                run_marker["triggered"].append(item)
            else:
                failed_items.append(item)
                run_marker["failed"].append(item)

            if is_system_update and outcome != InstallOutcome.FAILED:
                system_updates_triggered = True
                _LOGGER.info(
                    "Auto Updater: %s is a system-level update — HA or the Supervisor "
                    "may restart. Remaining updates are deferred to a follow-up run.",
                    item["title"],
                )
                deferred_items = self._build_pending_list(available[i + 1:])
                run_marker["deferred"] = deferred_items
                # Handed to the Supervisor: the outcome is not known yet, and
                # the restart it triggers is expected to land here.
                await self._async_enter_phase(run_marker, RunPhase.VERIFYING)
                break

            await self._save_run_state(run_marker)

        return {
            "updated": updated_items,
            "failed": failed_items,
            "triggered": triggered_items,
            "deferred": deferred_items,
            "unhealthy": unhealthy_items,
            "restart_required": restart_required_map,
            "system_triggered": system_updates_triggered,
        }

    async def _async_install_one(
        self, candidate, needs_restart: bool, retry_delay: int, run_marker: dict
    ) -> tuple[str, dict, bool]:
        """Install one queued update.

        Returns the outcome — "success", "pending", "failed", or "skipped" when
        the entity turns out to be up to date already — the record of what
        happened, and whether this was a system update. The caller files the
        record; this keeps the run marker's "current" field pointed at the
        install in flight, so a restart part-way through names what it cut off.
        """
        entity_id = candidate.entity_id
        title = candidate.title
        installed = candidate.from_version
        latest = candidate.to_version
        item = {
            "entity_id": entity_id, "title": title,
            "from": installed, "to": latest,
            "release_url": candidate.release_url,
        }

        # Re-check state — entity may have been updated since the initial scan
        current_state = self.hass.states.get(entity_id)
        if current_state is None or current_state.state != "on":
            _LOGGER.info("Auto Updater: skipping %s — already up to date.", title)
            return InstallOutcome.SKIPPED, item, False

        is_system_update = self._is_system_update(entity_id)

        run_marker["current"] = item
        await self._save_run_state(run_marker)

        # A health check only makes sense where the thing is expected to come
        # back on its own: not for a system update, not where HA itself restarts.
        health_snapshot: dict[str, str] = {}
        if (
            self.options.get(CONF_HEALTH_CHECK, DEFAULT_HEALTH_CHECK)
            and not is_system_update
            and not needs_restart
        ):
            health_snapshot = self._health_snapshot(entity_id)

        outcome, error = await self._install_with_retry(
            entity_id, title, latest, is_system_update, retry_delay
        )
        run_marker["current"] = None

        if outcome == InstallOutcome.SUCCESS:
            self._fire_item_complete(item, success=True)
            _LOGGER.info("Auto Updater: ✓ %s  %s → %s", title, installed, latest)
            if health_snapshot:
                unhealthy = await self._async_health_check(health_snapshot)
                if unhealthy:
                    item["unhealthy"] = unhealthy
                    _LOGGER.warning(
                        "Auto Updater: %s installed, but these did not recover: %s",
                        title, ", ".join(unhealthy),
                    )
        elif outcome == InstallOutcome.PENDING:
            item["triggered_at"] = dt_util.now().isoformat()
            self._fire_item_complete(item, success=True, pending_verification=True)
            _LOGGER.info(
                "Auto Updater: %s install triggered (%s → %s) — outcome will be "
                "verified on the next scan.", title, installed, latest,
            )
        else:
            if error:
                item["error"] = error
            self._fire_item_complete(item, success=False, error=error)

        return outcome, item, is_system_update

    def _fire_item_complete(self, item: dict, *, success: bool, **extra) -> None:
        """Announce one item's outcome on the event bus."""
        self.hass.bus.async_fire(
            EVENT_ITEM_COMPLETE,
            {
                "entity_id": item["entity_id"],
                "title": item["title"],
                "success": success,
                "from": item["from"],
                "to": item["to"],
                **extra,
            },
        )

    async def _async_persist_run_results(
        self, results: dict, run_start: datetime, resume: bool
    ) -> None:
        """Write the run's outcome to sensors, history and the event bus."""
        updated_items = results["updated"]
        failed_items = results["failed"]
        triggered_items = results["triggered"]
        deferred_items = results["deferred"]

        run_end = dt_util.now()
        duration = int((run_end - run_start).total_seconds())
        failed_names = [f["title"] for f in failed_items]
        self.last_run_duration = duration
        self.last_run = run_end
        self.last_run_count = len(updated_items)
        self.last_run_failed = len(failed_items)
        self.last_run_status = self._derive_status(len(updated_items), len(failed_items))
        if deferred_items and self.last_run_status in ("Success", "No updates"):
            self.last_run_status = "Success (deferred)"
        self.pending_count = len(failed_items) + len(deferred_items)
        keep_ids = {f["entity_id"] for f in failed_items} | {d["entity_id"] for d in deferred_items}
        self.pending_updates = [u for u in self.pending_updates if u["entity_id"] in keep_ids]
        self.failed_updates = [
            {"title": f["title"], "entity_id": f["entity_id"], "error": f.get("error")}
            for f in failed_items
        ]
        if triggered_items:
            self._pending_verification.extend(triggered_items)
        # Persisted with the run state so the follow-up pass still happens if
        # the system update restarts HA before the in-process timer fires.
        self._deferred = list(deferred_items)

        await self._append_and_save_history(
            self._build_history_entry(
                run_end, updated_items, failed_items, duration,
                triggered=triggered_items, deferred=deferred_items,
                note="Resumed run" if resume else None,
                advisories=self.run_advisories,
            )
        )
        await self._save_run_state(None)

        self.hass.bus.async_fire(
            EVENT_RUN_COMPLETE,
            {
                "updated": [u["title"] for u in updated_items],
                "failed": failed_names,
                "pending_verification": [t["title"] for t in triggered_items],
                "deferred": [d["title"] for d in deferred_items],
                "total_updated": len(updated_items),
                "total_failed": len(failed_items),
                "duration_seconds": duration,
            },
        )
        self.hass.bus.async_fire(
            EVENT_RUN_FINISHED,
            {
                "total_updated": len(updated_items),
                "total_failed": len(failed_items),
                "total_pending_verification": len(triggered_items),
                "total_deferred": len(deferred_items),
                "duration_seconds": duration,
            },
        )
        self._notify_listeners()

    async def _async_send_run_notifications(self, results: dict) -> None:
        """Report the run, and quarantine anything that keeps failing."""
        updated_items = results["updated"]
        if updated_items and self.options.get(CONF_NOTIFY_SUCCESS, DEFAULT_NOTIFY_SUCCESS):
            self._send_success_notification(updated_items)
            self._send_push_notification(
                "Updates Installed",
                f"{len(updated_items)} update(s) installed successfully.",
            )

        if results["unhealthy"]:
            self._send_unhealthy_notification(results["unhealthy"])

        if results["failed"]:
            await self._handle_failures(results["failed"])

    async def _async_restart_if_needed(self, results: dict) -> None:
        """Restart HA for updates that only take effect on restart.

        A system update restarts things itself, so this stands aside and arms
        the follow-up pass for whatever was queued behind it instead.
        """
        updated_items = results["updated"]
        restart_required_map = results["restart_required"]
        non_system_updates = [
            u for u in updated_items if not self._is_system_update(u["entity_id"])
        ]
        needs_restart = any(restart_required_map.get(u["entity_id"], False) for u in non_system_updates)

        if results["system_triggered"]:
            _LOGGER.info(
                "Auto Updater: system-level update (OS/Supervisor/Core) was triggered in this run. "
                "Skipping explicit HA restart call so the system update process completes natively."
            )
            if results["deferred"]:
                self._schedule_resume_run(results["deferred"])
            return

        if self.options.get(CONF_AUTO_RESTART, DEFAULT_AUTO_RESTART) and non_system_updates and needs_restart:
            _LOGGER.info(
                "Auto Updater: restarting HA — %d non-system update(s) require a restart.",
                len(non_system_updates),
            )
            self._send_status_notification(
                "Restarting…",
                "HA is restarting to apply {} update(s): {}".format(
                    len(non_system_updates),
                    ", ".join(u["title"] for u in non_system_updates),
                ),
            )
            await asyncio.sleep(3)  # brief pause so notifications are saved first
            await self.hass.services.async_call("homeassistant", "restart")

    async def _handle_failures(self, failed_items: list[dict]) -> None:
        """Notify about failed items and auto-quarantine repeat offenders."""
        notify_failure: bool = self.options.get(CONF_NOTIFY_FAILURE, DEFAULT_NOTIFY_FAILURE)
        auto_quarantine: bool = self.options.get(CONF_AUTO_QUARANTINE, DEFAULT_AUTO_QUARANTINE)
        failed_names = [f["title"] for f in failed_items]
        escalated_items = [
            f for f in failed_items
            if self._consecutive_failures(f["title"], f["entity_id"]) >= FAILURE_ESCALATION_THRESHOLD
        ]
        escalated = [f["title"] for f in escalated_items]

        if notify_failure:
            self._send_failure_notification(failed_items, escalated)
            push_msg = "{} update(s) failed: {}".format(len(failed_names), ", ".join(failed_names))
            if escalated:
                push_msg += "\n⚠️ Repeatedly failing ({}+ runs): {}".format(
                    FAILURE_ESCALATION_THRESHOLD, ", ".join(escalated)
                )
            self._send_push_notification("Update Failures", push_msg)

        if auto_quarantine and escalated_items:
            for f in escalated_items:
                _LOGGER.warning(
                    "Auto Updater: auto-quarantining %s (%s) after %d consecutive failures — snoozing for %d days.",
                    f["title"], f["entity_id"], FAILURE_ESCALATION_THRESHOLD, DEFAULT_SNOOZE_DAYS,
                )
                details = {
                    "title": str(f["title"]),
                    "entity_id": str(f["entity_id"]),
                    "failures": str(FAILURE_ESCALATION_THRESHOLD),
                    "days": str(DEFAULT_SNOOZE_DAYS),
                }
                self._raise_issue(
                    f"{ISSUE_QUARANTINED_PREFIX}{f['entity_id']}",
                    "update_quarantined",
                    details,
                    fixable=True,
                    data=details,
                )
            # One store write and one rescan for the whole batch.
            await self._async_snooze_many(
                [f["entity_id"] for f in escalated_items], DEFAULT_SNOOZE_DAYS
            )

    async def _install_with_retry(
        self, entity_id: str, title: str, latest: str, is_system_update: bool, retry_delay: int
    ) -> tuple[str, str | None]:
        """Call update.install with one retry.

        Returns the outcome — "success", "pending" (system update triggered,
        result verified on a later scan) or "failed" — paired with the reason
        it failed, or None. The reason is kept rather than only logged so the
        failure notification, history and diagnostics can say what went wrong.
        """
        for attempt in range(2):
            try:
                _LOGGER.debug(
                    "Auto Updater: calling update.install for %s (attempt %d, blocking=%s)",
                    title, attempt + 1, not is_system_update,
                )
                # Supervisor and OS updates restart their own process during
                # install, so blocking=True would time out — use non-blocking.
                await asyncio.wait_for(
                    self.hass.services.async_call(
                        "update",
                        "install",
                        {"entity_id": entity_id},
                        blocking=not is_system_update,
                    ),
                    timeout=300,  # 5-minute per-update timeout
                )
            except Exception as exc:  # noqa: BLE001
                # The Marketplace refuses an install that is already in place,
                # and a call that timed out may well have finished anyway. Ask
                # the entity before believing the exception.
                if self._already_installed(entity_id, latest):
                    _LOGGER.info(
                        "Auto Updater: %s is already at %s — counting the install as done.",
                        title, latest,
                    )
                    return InstallOutcome.SUCCESS, None
                if self._is_marketplace_warning(exc):
                    self._raise_marketplace_warning_issue()
                    _LOGGER.error(
                        "Auto Updater: ✗ %s needs the Marketplace risk notice accepted "
                        "before anything can install. Open Settings → Marketplace once.",
                        title,
                    )
                    return InstallOutcome.FAILED, describe_error(exc)
                if attempt == 0:
                    _LOGGER.warning(
                        "Auto Updater: attempt 1 failed for %s — %s  Retrying in %ds…",
                        title, exc, retry_delay,
                    )
                    # A timed-out call can leave the install running. Calling
                    # install again would be refused as a second job and read
                    # as a failure, so wait for the first one to finish.
                    if await self._wait_for_running_install(entity_id, latest):
                        _LOGGER.info(
                            "Auto Updater: %s finished installing after the call timed out.", title
                        )
                        return InstallOutcome.SUCCESS, None
                    await asyncio.sleep(retry_delay)
                    continue
                _LOGGER.error("Auto Updater: ✗ %s failed after retry — %s", title, exc)
                return InstallOutcome.FAILED, describe_error(exc)
            if is_system_update:
                # Non-blocking call reports nothing — watch the entity to see
                # whether the install actually started.
                return await self._watch_system_update(entity_id, latest), None
            self._clear_issue(ISSUE_MARKETPLACE_WARNING)
            return InstallOutcome.SUCCESS, None
        return InstallOutcome.FAILED, None

    def _already_installed(self, entity_id: str, latest: str) -> bool:
        """True when the entity already reports the version we were installing.

        A blocking install.install that outlives its timeout, and a Marketplace
        install refused as already in place, both surface as an exception over a
        job that actually succeeded. The entity state is the honest answer.
        """
        st = self.hass.states.get(entity_id)
        if st is None or st.attributes.get("in_progress"):
            return False
        if latest and str(st.attributes.get("installed_version")) == str(latest):
            return True
        return st.state == "off"

    @staticmethod
    def _is_marketplace_warning(exc: BaseException) -> bool:
        """Whether the install was refused for want of the Marketplace notice."""
        return getattr(exc, "translation_key", None) == MARKETPLACE_WARNING_KEY

    def _raise_marketplace_warning_issue(self) -> None:
        """Tell the user, once, that nothing can install until someone accepts."""
        self._raise_issue(ISSUE_MARKETPLACE_WARNING, "marketplace_warning_not_accepted", {})

    async def _wait_for_running_install(self, entity_id: str, latest: str) -> bool:
        """Wait out an install that is still running after its service call gave up.

        Returns True when it finished and the entity now reports the new version.
        """
        st = self.hass.states.get(entity_id)
        if st is None or not st.attributes.get("in_progress"):
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + INSTALL_SETTLE_SECONDS
        while loop.time() < deadline:
            await asyncio.sleep(SYSTEM_UPDATE_POLL_SECONDS)
            st = self.hass.states.get(entity_id)
            if st is None:
                return False
            if not st.attributes.get("in_progress"):
                return st.state == "off" or str(st.attributes.get("installed_version")) == str(latest)
        return False

    async def _watch_system_update(self, entity_id: str, latest: str) -> str:
        """Observe a non-blocking Core/OS/Supervisor install.

        Returns "success" once the entity reports the new version installed, or
        "pending" when the outcome can't be confirmed yet (install underway, or
        HA/Supervisor restarting). Pending items are verified by later scans and
        turned into a success or failure history entry there — so a rejected
        system update is no longer reported as a success.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SYSTEM_UPDATE_WATCH_SECONDS
        while True:
            st = self.hass.states.get(entity_id)
            if st is None or st.state in ("unavailable", "unknown"):
                return "pending"
            if st.state == "off" or str(st.attributes.get("installed_version")) == str(latest):
                return "success"
            if loop.time() >= deadline:
                if not st.attributes.get("in_progress"):
                    _LOGGER.warning(
                        "Auto Updater: %s shows no install progress after %ds — will verify later.",
                        entity_id, SYSTEM_UPDATE_WATCH_SECONDS,
                    )
                return "pending"
            await asyncio.sleep(SYSTEM_UPDATE_POLL_SECONDS)
