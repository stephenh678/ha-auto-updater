"""Run history and digest state, and the failure counts derived from it."""

import logging
from datetime import datetime

from homeassistant.components.persistent_notification import async_create
from homeassistant.util import dt as dt_util

from .const import (
    MAX_HISTORY_ENTRIES,
    NO_UPDATES_NOTE,
)

_LOGGER = logging.getLogger(__name__)


class HistoryMixin:
    """Run history and digest state, and the failure counts derived from it."""

    @staticmethod
    def _build_history_entry(
        when: datetime,
        updated_items: list[dict],
        failed_items: list[dict],
        duration: int,
        triggered: list[dict] | None = None,
        deferred: list[dict] | None = None,
        note: str | None = None,
        advisories: list[dict] | None = None,
    ) -> dict:
        """Build a history entry. Titles are kept for display; entity ids are the key."""
        entry = {
            "timestamp": when.isoformat(),
            "updated": [
                "{} ({} → {})".format(u["title"], u.get("from", "?"), u.get("to", "?"))
                for u in updated_items
            ],
            "failed": [f["title"] for f in failed_items],
            "updated_entities": [
                {"entity_id": u["entity_id"], "title": u["title"], "from": u.get("from"), "to": u.get("to")}
                for u in updated_items
            ],
            "failed_entities": [
                {
                    "entity_id": f["entity_id"], "title": f["title"],
                    "from": f.get("from"), "to": f.get("to"), "error": f.get("error"),
                }
                for f in failed_items
            ],
            "total_updated": len(updated_items),
            "total_failed": len(failed_items),
            "duration_seconds": duration,
        }
        if triggered:
            entry["pending_verification"] = [
                "{} ({} → {})".format(t["title"], t.get("from", "?"), t.get("to", "?")) for t in triggered
            ]
        if deferred:
            entry["deferred"] = [d["title"] for d in deferred]
        if advisories:
            # A guard that could not be evaluated is part of the record of
            # what happened: without it, "the disk check passed" and "the disk
            # check could not run" read the same in history.
            entry["advisories"] = [
                {"reason": a.get("reason"), "detail": a.get("detail")}
                for a in advisories
            ]
        if note:
            entry["note"] = note
        return entry

    async def _load_history(self) -> None:
        raw = await self._history_store.load([])
        self.history = raw if isinstance(raw, list) else []
        _LOGGER.info("Auto Updater: loaded %d history entries.", len(self.history))
        if self.history:
            last = self.history[-1]
            restored = dt_util.parse_datetime(last.get("timestamp", ""))
            if restored is not None:
                self.last_run = restored
                self.last_run_count = last.get("total_updated", 0)
                self.last_run_failed = last.get("total_failed", 0)
                self.last_run_duration = last.get("duration_seconds", 0)
                # Restore failed_updates list so FailedUpdatesSensor is accurate
                failed_entities = last.get("failed_entities")
                if isinstance(failed_entities, list) and failed_entities:
                    self.failed_updates = [
                        {
                            "title": f.get("title", f.get("entity_id")),
                            "entity_id": f.get("entity_id"),
                            "error": f.get("error"),
                        }
                        for f in failed_entities if isinstance(f, dict)
                    ]
                else:
                    failed_names = last.get("failed", [])
                    self.failed_updates = [
                        {"title": n, "entity_id": n, "error": None} for n in failed_names
                    ]
                # Restore last_run_status
                self.last_run_status = self._derive_status(
                    self.last_run_count, self.last_run_failed
                )
                _LOGGER.info(
                    "Auto Updater: last run restored as %s (%d updated, %d failed, status=%s)",
                    self.last_run, self.last_run_count, self.last_run_failed, self.last_run_status,
                )
                # Re-post notifications if the last run was recent — OS/Supervisor
                # updates reboot HA, wiping persistent notifications before the
                # user can see the results.
                age = (dt_util.now() - restored).total_seconds()
                if age < 7200:  # within 2 hours
                    updated = last.get("updated", [])
                    failed = last.get("failed", [])
                    if updated:
                        rows = "\n".join(f"- {u}" for u in updated)
                        async_create(
                            self.hass,
                            f"**Successfully updated ({len(updated)}):**\n{rows}\n\n"
                            "*(Restored after restart)*",
                            title="Auto Updater — Updates installed",
                            notification_id="ha_auto_updater_success",
                        )
                    if failed:
                        rows = "\n".join(f"- {n}" for n in failed)
                        async_create(
                            self.hass,
                            f"**Failed to update ({len(failed)}):**\n{rows}\n\nCheck logs for details.\n\n"
                            "*(Restored after restart)*",
                            title="Auto Updater — Update failures",
                            notification_id="ha_auto_updater_failure",
                        )

    async def _load_digest_state(self) -> None:
        data = await self._digest_store.load({})
        ts = data.get("last_digest_sent") if isinstance(data, dict) else None
        if ts:
            sent = dt_util.parse_datetime(ts)
            # A stored value without an offset would make the digest check
            # subtract naive from aware and take the whole scan down with it.
            if sent is not None and sent.tzinfo is None:
                sent = dt_util.as_utc(sent)
            self._last_digest_sent = sent

    async def _save_digest_state(self) -> None:
        ts = self._last_digest_sent.isoformat() if self._last_digest_sent else None
        await self._digest_store.save({"last_digest_sent": ts}, indent=None)

    async def _save_history(self) -> None:
        await self._history_store.save(self.history)

    async def _append_no_update_entry(self, entry: dict) -> None:
        """Record a run that found nothing, folding it into a preceding one.

        Hourly runs would otherwise fill the capped history with identical
        entries and push out the runs that installed or failed something.
        """
        if self.history and self.history[-1].get("note") == NO_UPDATES_NOTE:
            self.history[-1] = entry
            await self._save_history()
            return
        await self._append_and_save_history(entry)

    async def _append_and_save_history(self, entry: dict) -> None:
        self.history.append(entry)
        if len(self.history) > MAX_HISTORY_ENTRIES:
            self.history = self.history[-MAX_HISTORY_ENTRIES:]
        await self._save_history()

    def _consecutive_failures(self, title: str, entity_id: str | None = None) -> int:
        """Count how many of the most recent runs failed this component in a row.

        Stops counting at the first run where the component updated successfully.
        Runs that did not involve the component at all are skipped.

        Newer entries carry entity ids, which are the reliable key (two devices
        can share a title, and a title can change between releases). Older
        entries only have titles, so fall back to those.
        """
        count = 0
        for entry in reversed(self.history):
            failed_entities = entry.get("failed_entities")
            updated_entities = entry.get("updated_entities")
            if entity_id and (failed_entities is not None or updated_entities is not None):
                failed_ids = {
                    f.get("entity_id") for f in (failed_entities or []) if isinstance(f, dict)
                }
                updated_ids = {
                    u.get("entity_id") for u in (updated_entities or []) if isinstance(u, dict)
                }
                if entity_id in failed_ids:
                    count += 1
                elif entity_id in updated_ids:
                    break
                continue
            if title in entry.get("failed", []):
                count += 1
            elif any(
                str(u) == title or str(u).startswith(title + " (")
                for u in entry.get("updated", [])
            ):
                break
        return count

    @staticmethod
    def _derive_status(updated: int, failed: int) -> str:
        """Return a human-readable status string for a completed run."""
        if updated == 0 and failed == 0:
            return "No updates"
        if failed == 0:
            return "Success"
        if updated == 0:
            return "All failed"
        return "Partial failure"
