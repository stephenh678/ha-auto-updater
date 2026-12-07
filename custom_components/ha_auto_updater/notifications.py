"""Persistent and mobile push notifications, the weekly digest and notification actions."""

import logging
from datetime import timedelta

from homeassistant.components.persistent_notification import async_create
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_INSTALL_NOW,
    ACTION_PREFIX,
    ACTION_SKIP_RUN,
    ACTION_SNOOZE,
    CONF_ACTIONABLE_NOTIFICATIONS,
    DEFAULT_ACTIONABLE_NOTIFICATIONS,
    PRE_UPDATE_NOTIFICATION_TAG,
    CONF_NOTIFY_SERVICE,
    CONF_WEEKLY_DIGEST,
    DEFAULT_NOTIFY_SERVICE,
    DEFAULT_SNOOZE_DAYS,
    DEFAULT_WEEKLY_DIGEST,
    FAILURE_ESCALATION_THRESHOLD,
)

_LOGGER = logging.getLogger(__name__)


class NotificationsMixin:
    """Persistent and mobile push notifications, the weekly digest and notification actions."""

    def _send_success_notification(self, updated_items: list[dict]) -> None:
        rows = "\n".join(self._format_updated_row(u) for u in updated_items)
        async_create(
            self.hass,
            "**Successfully updated ({}):**\n{}".format(len(updated_items), rows),
            title="Auto Updater — Updates installed",
            notification_id="ha_auto_updater_success",
        )

    @staticmethod
    def _format_updated_row(u: dict) -> str:
        """Format one updated item, linking to release notes when available."""
        base = "- {} ({} → {})".format(u["title"], u["from"], u["to"])
        url = u.get("release_url")
        if url:
            base += " — [release notes]({})".format(url)
        return base

    def _send_failure_notification(
        self, failed_items: list[dict], escalated: list[str] | None = None
    ) -> None:
        escalated = escalated or []
        rows = "\n".join(self._format_failed_row(f, escalated) for f in failed_items)
        message = "**Failed to update ({}):**\n{}".format(len(failed_items), rows)
        if not any(f.get("error") for f in failed_items):
            message += "\n\nCheck logs for details."
        if escalated:
            message += (
                "\n\n⚠️ **{} component(s) have failed {}+ runs in a row** and may need "
                "manual attention or exclusion: {}".format(
                    len(escalated), FAILURE_ESCALATION_THRESHOLD, ", ".join(escalated)
                )
            )
        async_create(
            self.hass,
            message,
            title="Auto Updater — Update failures",
            notification_id="ha_auto_updater_failure",
        )

    @staticmethod
    def _format_failed_row(f: dict, escalated: list[str]) -> str:
        """Format one failed item: name, versions, and why it failed."""
        row = "- {}".format(f["title"])
        old, new = f.get("from"), f.get("to")
        if old and new and "?" not in (old, new):
            row += " ({} → {})".format(old, new)
        if f.get("error"):
            row += " — {}".format(f["error"])
        if f["title"] in escalated:
            row += "  ⚠️ repeatedly failing"
        return row

    def _send_unhealthy_notification(self, items: list[dict]) -> None:
        lines = [
            "- **{}** ({} → {}): {} not working after the update".format(
                i["title"], i["from"], i["to"], ", ".join(i["unhealthy"])
            )
            for i in items
        ]
        self._send_status_notification(
            "Update Installed, But Not Healthy",
            "These updates installed, but something on the same device did not come back:\n\n"
            + "\n".join(lines)
            + "\n\nCheck the app or device logs. The pre-update backup can be restored from "
            "**Settings → System → Backups**.",
            notification_id="ha_auto_updater_unhealthy",
        )
        self._send_push_notification(
            "Update Not Healthy",
            "{} did not recover after updating.".format(", ".join(i["title"] for i in items)),
        )

    def _send_pre_update_notification(self, titles: list[str], delay_minutes: int) -> None:
        rows = "\n".join("- {}".format(t) for t in titles)
        async_create(
            self.hass,
            "The following updates will install in **{} minute{}**:\n{}".format(
                delay_minutes, "s" if delay_minutes != 1 else "", rows
            ),
            title="Auto Updater — Updates starting soon",
            notification_id="ha_auto_updater_pre_update",
        )

    def _send_status_notification(
        self, title: str, message: str, notification_id: str = "ha_auto_updater_status"
    ) -> None:
        async_create(
            self.hass,
            message,
            title="Auto Updater — {}".format(title),
            notification_id=notification_id,
        )

    def _dismiss_notification(self, notification_id: str) -> None:
        self.hass.async_create_task(
            self.hass.services.async_call(
                "persistent_notification",
                "dismiss",
                {"notification_id": notification_id},
            )
        )

    async def _async_weekly_digest(self, _now) -> None:
        """Send a weekly summary of update activity over the past 7 days."""
        if not self.options.get(CONF_WEEKLY_DIGEST, DEFAULT_WEEKLY_DIGEST):
            return
        week_ago = dt_util.now() - timedelta(days=7)
        recent = []
        for e in self.history:
            ts = dt_util.parse_datetime(e.get("timestamp", ""))
            if ts is None or ts < week_ago:
                continue
            if e.get("total_updated", 0) > 0 or e.get("total_failed", 0) > 0:
                recent.append(e)
        total_updated = sum(e.get("total_updated", 0) for e in recent)
        total_failed = sum(e.get("total_failed", 0) for e in recent)

        if total_updated == 0 and total_failed == 0:
            message = "No updates were installed in the past week."
        else:
            all_updated = [item for e in recent for item in e.get("updated", [])]
            all_failed = [item for e in recent for item in e.get("failed", [])]
            run_count = len(recent)
            avg_duration = (
                sum(e.get("duration_seconds", 0) for e in recent) // run_count
                if run_count else 0
            )
            rows_updated = "\n".join("- {}".format(u) for u in all_updated) if all_updated else ""
            rows_failed = "\n".join("- {}".format(f) for f in all_failed) if all_failed else ""
            message = (
                "**Runs this week:** {runs}  |  **Updated:** {updated}  |  **Failed:** {failed}"
                "  |  **Avg duration:** {avg}s"
                "{updated_items}"
                "{failed_items}"
            ).format(
                runs=run_count,
                updated=total_updated,
                failed=total_failed,
                avg=avg_duration,
                updated_items="\n\n**Updated:**\n" + rows_updated if rows_updated else "",
                failed_items="\n\n**Failed:**\n" + rows_failed if rows_failed else "",
            )

        async_create(
            self.hass,
            message,
            title="Auto Updater — Weekly Digest",
            notification_id="ha_auto_updater_weekly_digest",
        )
        self._send_push_notification("Weekly Digest", message.replace("**", ""))
        self._last_digest_sent = dt_util.now()
        await self._save_digest_state()
        _LOGGER.info("Auto Updater: weekly digest sent (%d updated, %d failed).", total_updated, total_failed)

    def _send_push_notification(self, title: str, message: str, data: dict | None = None) -> None:
        """Forward a notification to a user-configured notify service (e.g. mobile app)."""
        payload: dict = {"title": "Auto Updater — {}".format(title), "message": message}
        if data:
            payload["data"] = data
        self._call_notify_service(payload)

    def _call_notify_service(self, payload: dict) -> None:
        notify_service: str = self.options.get(CONF_NOTIFY_SERVICE, DEFAULT_NOTIFY_SERVICE)
        if not notify_service or "." not in notify_service:
            return
        domain, service = notify_service.split(".", 1)
        self.hass.async_create_task(
            self.hass.services.async_call(domain, service, payload)
        )

    def _actionable_push_available(self) -> bool:
        """Buttons only work on the companion app's notify.mobile_app_* services."""
        if not self.options.get(CONF_ACTIONABLE_NOTIFICATIONS, DEFAULT_ACTIONABLE_NOTIFICATIONS):
            return False
        service = str(self.options.get(CONF_NOTIFY_SERVICE, DEFAULT_NOTIFY_SERVICE) or "")
        return service.startswith("notify.mobile_app_")

    def _send_pre_update_push(self, titles: list[str], delay_minutes: int, token: str) -> None:
        """Pre-update heads-up on the phone, with Install now / Skip / Snooze buttons."""
        self._send_push_notification(
            "Updates starting soon",
            "{} update(s) will install in {} min: {}".format(
                len(titles), delay_minutes, ", ".join(titles)
            ),
            data={
                "tag": PRE_UPDATE_NOTIFICATION_TAG,
                "actions": [
                    {"action": f"{ACTION_PREFIX}_{ACTION_INSTALL_NOW}_{token}", "title": "Install now"},
                    {"action": f"{ACTION_PREFIX}_{ACTION_SKIP_RUN}_{token}", "title": "Skip this run"},
                    {
                        "action": f"{ACTION_PREFIX}_{ACTION_SNOOZE}_{token}",
                        "title": "Snooze {} days".format(DEFAULT_SNOOZE_DAYS),
                    },
                ],
            },
        )

    def _clear_pre_update_push(self) -> None:
        """Remove the heads-up from the phone once its buttons no longer do anything."""
        self._call_notify_service(
            {"message": "clear_notification", "data": {"tag": PRE_UPDATE_NOTIFICATION_TAG}}
        )

    async def _async_handle_notification_action(self, event) -> None:
        """React to a button pressed on the pre-update mobile notification."""
        action = str((event.data or {}).get("action") or "")
        prefix = f"{ACTION_PREFIX}_"
        if not action.startswith(prefix):
            return
        kind, _, token = action[len(prefix):].rpartition("_")
        if kind not in (ACTION_INSTALL_NOW, ACTION_SKIP_RUN, ACTION_SNOOZE):
            return
        if not token or token != self._action_token:
            _LOGGER.info(
                "Auto Updater: ignoring '%s' from a notification whose run is no longer waiting.", kind
            )
            return
        self._requested_action = kind
        if self._action_event is not None:
            self._action_event.set()

    def send_dry_run_notification(self, report: dict) -> None:
        """Show a dry-run report as a persistent notification."""
        lines: list[str] = []
        for b in report["blockers"]:
            lines.append("⛔ {}{}".format(
                b["detail"], " *(automatic runs only)*" if b.get("automatic_runs_only") else ""
            ))
        if lines:
            lines.append("")

        items = report["would_install"]
        if items:
            lines.append("**Would install ({}):**".format(len(items)))
            for w in items:
                notes = []
                if w["follow_up_pass"]:
                    notes.append("in the follow-up pass")
                if w["needs_restart"]:
                    notes.append("needs a restart")
                lines.append("- {} ({} → {}) [{}]{}".format(
                    w["title"], w["from"], w["to"], w["source"],
                    " — " + ", ".join(notes) if notes else "",
                ))
        else:
            lines.append("**Nothing would be installed.**")

        if report["skipped"]:
            lines.append("")
            lines.append("**Skipped ({}):**".format(len(report["skipped"])))
            lines.extend("- {} — {}".format(s["title"], s["detail"]) for s in report["skipped"])

        extras = []
        if report["backup_before_update"]:
            extras.append("a backup is taken first")
        if items and report["pre_update_delay_minutes"]:
            extras.append("installs start {} min after the heads-up notification".format(
                report["pre_update_delay_minutes"]
            ))
        if report["restart_after"]:
            extras.append("Home Assistant restarts afterwards")
        if extras:
            lines.extend(["", "When it runs, {}.".format("; ".join(extras))])

        async_create(
            self.hass,
            "\n".join(lines),
            title="Auto Updater — Preview of next run",
            notification_id="ha_auto_updater_dry_run",
        )
