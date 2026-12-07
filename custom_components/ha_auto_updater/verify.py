"""What happens after the installer stops watching: verification, resume and health checks.

An install is not the end of a run. A Core, OS or Supervisor update is only
triggered, never observed to finish, so its outcome is confirmed by version on
a later scan. A restart part-way through a run leaves a marker on disk that has
to become history. Updates queued behind a system restart need a follow-up
pass. And an app or device that installed cleanly still has to come back.
"""

import asyncio
import logging
from datetime import timedelta

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .planning import RunPhase
from .const import (
    CONF_NOTIFY_SUCCESS,
    DEFAULT_NOTIFY_SUCCESS,
    HEALTH_CHECK_SECONDS,
    HEALTH_POLL_SECONDS,
    HEALTH_SETTLE_SECONDS,
    RESUME_RUN_DELAY_MINUTES,
)

_LOGGER = logging.getLogger(__name__)


class VerifyMixin:
    """Verification of triggered updates, run-marker recovery, resume and health checks."""

    async def _async_verify_pending(self, grace_seconds: int = 0) -> None:
        """Resolve system updates that were triggered but not yet confirmed.

        An update triggered less than grace_seconds ago that shows no progress
        yet stays pending instead of failing: the Supervisor may not have
        flagged it in progress so soon after the trigger.
        """
        if not self._pending_verification:
            return
        now = dt_util.now()
        still_pending: list[dict] = []
        verified_ok: list[dict] = []
        verified_failed: list[dict] = []
        for item in self._pending_verification:
            eid = item.get("entity_id")
            st = self.hass.states.get(eid) if eid else None
            triggered_at = dt_util.parse_datetime(item.get("triggered_at", "")) or now
            if triggered_at.tzinfo is None:
                triggered_at = dt_util.as_utc(triggered_at)
            age = (now - triggered_at).total_seconds()
            if st is None or st.state in ("unavailable", "unknown"):
                # Entity not (re)loaded yet — HA is probably still starting up.
                if age > 86400:
                    verified_failed.append(item)
                else:
                    still_pending.append(item)
                continue
            installed = str(st.attributes.get("installed_version"))
            if st.state == "off" or installed == str(item.get("to")):
                verified_ok.append(item)
            elif item.get("from") not in (None, "?") and installed != str(item.get("from")):
                # Moved off the version we started from (e.g. a newer release
                # landed in between) — the install we triggered did happen.
                verified_ok.append(item)
            elif (st.attributes.get("in_progress") and age < 86400) or age < grace_seconds:
                still_pending.append(item)
            else:
                # Still sitting on the original version with nothing in flight:
                # the Supervisor rejected or dropped the install.
                verified_failed.append({
                    **item,
                    "error": "install was not applied — still on {}".format(item.get("from", "?")),
                })

        self._pending_verification = still_pending
        if not verified_ok and not verified_failed:
            return
        await self._save_run_state(None)

        for u in verified_ok:
            _LOGGER.info("Auto Updater: ✓ verified %s  %s → %s", u["title"], u.get("from"), u.get("to"))
        for f in verified_failed:
            _LOGGER.error(
                "Auto Updater: ✗ %s did not install (%s still at %s).",
                f["title"], f["entity_id"], f.get("from"),
            )
        await self._append_and_save_history(
            self._build_history_entry(
                now, verified_ok, verified_failed, 0, note="Verified system update(s)"
            )
        )
        if verified_ok and self.options.get(CONF_NOTIFY_SUCCESS, DEFAULT_NOTIFY_SUCCESS):
            self._send_success_notification(verified_ok)
        if verified_failed:
            failed_ids = {v["entity_id"] for v in verified_failed}
            self.failed_updates = [
                {"title": f["title"], "entity_id": f["entity_id"], "error": f.get("error")}
                for f in verified_failed
            ] + [f for f in self.failed_updates if f.get("entity_id") not in failed_ids]
            await self._handle_failures(verified_failed)
        self._notify_listeners()

    def _schedule_resume_run(self, deferred: list[dict]) -> None:
        """Queue a follow-up run for updates deferred behind a system update."""
        if self._unsub_resume is not None:
            self._unsub_resume()
            self._unsub_resume = None
        if not self.enabled:
            return

        async def _resume(_now) -> None:
            self._unsub_resume = None
            if not self.enabled:
                _LOGGER.info("Auto Updater: disabled — skipping follow-up pass; deferred updates wait for the next run.")
                return
            if self._is_running:
                # A manual run is in flight; try again shortly rather than
                # dropping the deferred items on the floor.
                self._schedule_resume_run(deferred)
                return
            _LOGGER.info(
                "Auto Updater: running follow-up pass for %d deferred update(s).", len(deferred)
            )
            await self.async_run_updates(resume=True)

        _LOGGER.info(
            "Auto Updater: %d update(s) deferred — follow-up run in %d minutes.",
            len(deferred), RESUME_RUN_DELAY_MINUTES,
        )
        self._unsub_resume = async_call_later(
            self.hass, timedelta(minutes=RESUME_RUN_DELAY_MINUTES), _resume
        )

    # ------------------------------------------------------------------
    # The run record
    # ------------------------------------------------------------------

    def _new_run_record(self, run_start, resume: bool, items: list[dict]) -> dict:
        """A fresh run record, in its first phase.

        The 1.x marker recorded what had happened but never where the run was,
        so recovery had to infer the rest — and it could not tell a backup that
        completed from one killed mid-write, nor an install never started from
        one started and unverified. Since a Core update restarts Home Assistant
        by design, the interrupted run is the normal case here.
        """
        return {
            "phase": str(RunPhase.PLANNED),
            "phase_entered": dt_util.now().isoformat(),
            "started": run_start.isoformat(),
            "resume": resume,
            "items": items,
            "updated": [],
            "failed": [],
            "triggered": [],
            "deferred": [],
            "current": None,
        }

    async def _async_enter_phase(self, record: dict, phase: RunPhase) -> None:
        """Record that the run is about to do the thing this phase names.

        Written *before* the work, so the file always describes the step that
        may have been interrupted rather than the last one that finished.
        """
        record["phase"] = str(phase)
        record["phase_entered"] = dt_util.now().isoformat()
        await self._save_run_state(record)

    async def _async_discard_run_record(self) -> None:
        """End a run that installed nothing, without losing a queued follow-up.

        Clearing the file outright would drop a deferred queue persisted by an
        earlier run, so what is left behind is a record in its first phase
        carrying only that queue — which startup recovery discards, restoring
        the queue as it goes.
        """
        if self._deferred:
            record = self._new_run_record(dt_util.now(), False, [])
            record["deferred"] = list(self._deferred)
            await self._save_run_state(record)
            return
        await self._save_run_state(None)

    @staticmethod
    def _record_phase(record: dict) -> RunPhase:
        """The record's phase, including for a 1.x record that has none.

        A phaseless record is always treated as an interrupted install, which
        is exactly what 1.x did: it finalised any marker it found. Reading the
        phase from ``current`` instead would be wrong, because ``current`` is
        also None *between* installs — so a run that had installed three
        updates and then restarted would look like one that had installed
        nothing, and its history would be discarded.
        """
        raw = record.get("phase")
        if not raw:
            return RunPhase.INSTALLING
        try:
            return RunPhase(str(raw))
        except ValueError:
            _LOGGER.warning(
                "Auto Updater: run record has an unknown phase %r — treating "
                "it as an interrupted install, which never loses history.", raw,
            )
            return RunPhase.INSTALLING

    async def _async_reconcile_interrupted_run(self) -> None:
        """On startup, resume from where the run record says the run got to.

        A Core/OS update restarts HA part-way through a run, so the normal
        end-of-run bookkeeping never happens. 1.x reconstructed the whole run
        by inspecting the marker's outcome buckets; this dispatches on the
        phase instead, so nothing has to be inferred.
        """
        record = await self._load_run_state()
        if record is not None:
            phase = self._record_phase(record)

            if phase in (RunPhase.PLANNED, RunPhase.WAITING, RunPhase.BACKING_UP):
                # Nothing was installed in any of these phases. Reconstructing
                # a run that installed nothing would write a misleading
                # history entry and re-queue items the next scan will find
                # anyway, so drop the record and let the schedule run again.
                _LOGGER.info(
                    "Auto Updater: previous run was interrupted during '%s', "
                    "before anything was installed — discarding it.", phase,
                )
                record_deferred = [
                    d for d in record.get("deferred", []) if isinstance(d, dict)
                ]
                if record_deferred and not self._deferred:
                    self._deferred = record_deferred
                await self._save_run_state(None)
            else:
                _LOGGER.warning(
                    "Auto Updater: previous run was interrupted during '%s' — "
                    "recovering its result.", phase,
                )
                await self._async_finalize_run_marker(
                    note="Run interrupted by restart (recovered on startup)",
                    marker=record,
                )

        # Either the recovery above or a completed run that ended with a
        # system update left a follow-up queue behind; the restart killed the
        # in-process timer, so re-arm it here.
        if self._deferred:
            self._schedule_resume_run(list(self._deferred))

    async def _async_finalize_run_marker(
        self, note: str, marker: dict | None = None
    ) -> list[dict]:
        """Write history from a run marker and clear it. Returns items never attempted."""
        if marker is None:
            marker = await self._load_run_state()
        if marker is None:
            return []
        updated = [i for i in marker.get("updated", []) if isinstance(i, dict)]
        failed = [i for i in marker.get("failed", []) if isinstance(i, dict)]
        triggered = [i for i in marker.get("triggered", []) if isinstance(i, dict)]
        current = marker.get("current")
        if isinstance(current, dict):
            # Whatever was mid-install when we stopped — verify it by entity state
            # rather than guessing.
            triggered.append({**current, "triggered_at": dt_util.now().isoformat()})
        attempted = {i["entity_id"] for i in updated + failed + triggered if "entity_id" in i}
        remaining = [
            i for i in marker.get("items", [])
            if isinstance(i, dict) and i.get("entity_id") not in attempted
        ]
        remaining += [i for i in marker.get("deferred", []) if isinstance(i, dict)]

        started = dt_util.parse_datetime(marker.get("started", "")) or dt_util.now()
        if started.tzinfo is None:
            started = dt_util.as_utc(started)
        duration = max(0, int((dt_util.now() - started).total_seconds()))
        self._pending_verification.extend(triggered)
        self._deferred = list(remaining)
        await self._append_and_save_history(
            self._build_history_entry(
                dt_util.now(), updated, failed, duration,
                triggered=triggered, deferred=remaining, note=note,
            )
        )
        await self._save_run_state(None)
        self.last_run = dt_util.now()
        self.last_run_count = len(updated)
        self.last_run_failed = len(failed)
        self.last_run_duration = duration
        self.last_run_status = "Interrupted"
        self.failed_updates = [
            {"title": f["title"], "entity_id": f["entity_id"], "error": f.get("error")}
            for f in failed
        ]
        if failed:
            await self._handle_failures(failed)
        return remaining

    async def _load_run_state(self) -> dict | None:
        """Load the run marker (and pending verification list). Returns marker or None."""
        data = await self._run_store.load({})
        if not isinstance(data, dict):
            return None
        pending = data.get("pending_verification", [])
        if isinstance(pending, list):
            known = {p.get("entity_id") for p in self._pending_verification}
            self._pending_verification.extend(
                p for p in pending if isinstance(p, dict) and p.get("entity_id") not in known
            )
        deferred = data.get("deferred", [])
        if isinstance(deferred, list) and deferred and not self._deferred:
            self._deferred = [d for d in deferred if isinstance(d, dict)]
        run = data.get("run")
        return run if isinstance(run, dict) else None

    async def _save_run_state(self, marker: dict | None) -> None:
        """Persist the in-progress run marker, pending verification list and deferred queue."""
        data = {
            "run": marker,
            "pending_verification": list(self._pending_verification),
            "deferred": list(self._deferred),
        }
        if marker is None and not data["pending_verification"] and not data["deferred"]:
            # Nothing in flight: drop the file rather than leave an empty
            # marker that a later startup would have to reason about.
            await self._run_store.remove()
            return
        await self._run_store.save(data)

    def _health_snapshot(self, entity_id: str) -> dict[str, str]:
        """States of the other entities on this update's device that look healthy now."""
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        if entry is None or not entry.device_id:
            return {}
        snapshot: dict[str, str] = {}
        for other in er.async_entries_for_device(registry, entry.device_id):
            if other.domain == "update":
                continue
            state = self.hass.states.get(other.entity_id)
            if state is None or state.state in ("unavailable", "unknown"):
                continue
            snapshot[other.entity_id] = state.state
        return snapshot

    def _unhealthy_entities(self, snapshot: dict[str, str]) -> list[str]:
        """Entities fine before the install but unavailable now, or a 'running'
        sensor that went from on to off."""
        bad: list[str] = []
        for eid, before in snapshot.items():
            state = self.hass.states.get(eid)
            if state is None or state.state == "unavailable" or (
                eid.startswith("binary_sensor.")
                and state.attributes.get("device_class") == "running"
                and before == "on"
                and state.state == "off"
            ):
                bad.append(eid)
        return bad

    async def _async_health_check(self, snapshot: dict[str, str]) -> list[str]:
        """Wait for the device to settle; return what is still unhealthy (empty = fine)."""
        await asyncio.sleep(HEALTH_SETTLE_SECONDS)
        waited = 0
        bad = self._unhealthy_entities(snapshot)
        while bad and waited < HEALTH_CHECK_SECONDS and self.enabled:
            await asyncio.sleep(HEALTH_POLL_SECONDS)
            waited += HEALTH_POLL_SECONDS
            bad = self._unhealthy_entities(snapshot)
        return bad
