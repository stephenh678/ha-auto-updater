"""The Home Assistant side of deciding what to install.

All the judgement lives in :mod:`planning`, which knows nothing about Home
Assistant. This module does only the things that need ``hass``: read the update
entities, ask the entity registry what platform each one belongs to, turn the
user's options into a :class:`~.planning.PlanningSettings`, and apply the
cleanups the plan reports.

The registry is fetched once per classification here. Before 2.0.0
``_is_system_update`` re-fetched it for every candidate inside the loop, and
the same call inside a pure-looking predicate is what made the planning logic
untestable without a mock Home Assistant.
"""

import logging

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AUTO_RESTART,
    CONF_BACKUP_BEFORE_UPDATE,
    CONF_EXCLUDED_ENTITIES,
    CONF_INCLUDE_MAJOR,
    CONF_MAX_UPDATES_PER_RUN,
    CONF_PRE_NOTIFY_DELAY,
    CONF_SKIP_BETA,
    CONF_UPDATE_ADDONS,
    CONF_UPDATE_FIRMWARE,
    CONF_UPDATE_HACS,
    CONF_UPDATE_SYSTEM,
    CUSTOM_REPO_SOURCES,
    DEFAULT_AUTO_RESTART,
    DEFAULT_BACKUP_BEFORE_UPDATE,
    DEFAULT_EXCLUDED_ENTITIES,
    DEFAULT_INCLUDE_MAJOR,
    DEFAULT_MAX_UPDATES_PER_RUN,
    DEFAULT_PRE_NOTIFY_DELAY,
    DEFAULT_SKIP_BETA,
    DEFAULT_UPDATE_ADDONS,
    DEFAULT_UPDATE_FIRMWARE,
    DEFAULT_UPDATE_HACS,
    DEFAULT_UPDATE_SYSTEM,
    ISSUE_QUARANTINED_PREFIX,
)
from .planning import (
    FirstSeen,
    PlanningSettings,
    UpdateCandidate,
    is_floating_move,
    is_major_bump,
    is_prerelease,
    is_system_update,
    plan_run,
    shape_queue,
)
from .util import entity_title

_LOGGER = logging.getLogger(__name__)


class ClassifyMixin:
    """Reads Home Assistant, delegates every decision to :mod:`planning`."""

    # ------------------------------------------------------------------
    # Building the planner's inputs
    # ------------------------------------------------------------------

    def _build_candidates(self) -> list[UpdateCandidate]:
        """Flatten every pending update entity into a plain snapshot."""
        registry = er.async_get(self.hass)
        candidates: list[UpdateCandidate] = []
        for state in self.hass.states.async_all("update"):
            if state.state != "on":
                continue
            attrs = state.attributes
            entry = registry.async_get(state.entity_id)
            candidates.append(
                UpdateCandidate(
                    entity_id=state.entity_id,
                    title=entity_title(state),
                    installed_version=attrs.get("installed_version"),
                    latest_version=attrs.get("latest_version"),
                    in_progress=bool(attrs.get("in_progress", False)),
                    platform=entry.platform if entry is not None else None,
                    unique_id=entry.unique_id if entry is not None else None,
                    device_class=attrs.get("device_class"),
                    release_url=attrs.get("release_url"),
                    release_summary=attrs.get("release_summary"),
                    restart_required=(
                        bool(attrs["restart_required"])
                        if "restart_required" in attrs
                        else None
                    ),
                )
            )
        return candidates

    def _planning_settings(self) -> PlanningSettings:
        """The user's configuration, as the planner wants it."""
        # HACS and Marketplace are the same thing either side of HA 2026.11, so
        # one switch governs both rather than silently installing what a user
        # already turned off.
        custom_repos = bool(self.options.get(CONF_UPDATE_HACS, DEFAULT_UPDATE_HACS))
        try:
            max_updates = int(
                self.options.get(CONF_MAX_UPDATES_PER_RUN, DEFAULT_MAX_UPDATES_PER_RUN)
            )
        except (TypeError, ValueError):
            max_updates = 0
        return PlanningSettings(
            excluded=frozenset(
                self.options.get(CONF_EXCLUDED_ENTITIES, DEFAULT_EXCLUDED_ENTITIES) or []
            ),
            include_major=bool(self.options.get(CONF_INCLUDE_MAJOR, DEFAULT_INCLUDE_MAJOR)),
            skip_beta=bool(self.options.get(CONF_SKIP_BETA, DEFAULT_SKIP_BETA)),
            allow_addons=bool(self.options.get(CONF_UPDATE_ADDONS, DEFAULT_UPDATE_ADDONS)),
            allow_custom_repos=custom_repos,
            allow_firmware=bool(self.options.get(CONF_UPDATE_FIRMWARE, DEFAULT_UPDATE_FIRMWARE)),
            allow_system=bool(self.options.get(CONF_UPDATE_SYSTEM, DEFAULT_UPDATE_SYSTEM)),
            cooldown_days=self._min_release_age_days(),
            max_updates=max_updates,
        )

    def _parsed_snoozes(self) -> dict:
        """Stored snooze timestamps, resolved to aware datetimes for the planner."""
        out = {}
        for eid, until in self._snoozed.items():
            parsed = dt_util.parse_datetime(until or "")
            if parsed is None:
                continue
            if parsed.tzinfo is None:
                parsed = dt_util.as_utc(parsed)
            out[eid] = parsed
        return out

    def _parsed_first_seen(self) -> dict:
        """Stored first-seen records, resolved for the cooldown check."""
        out = {}
        for eid, record in self._seen_versions.items():
            if not isinstance(record, dict) or "version" not in record:
                continue
            at = dt_util.parse_datetime(record.get("first_seen", "") or "")
            if at is not None and at.tzinfo is None:
                at = dt_util.as_utc(at)
            out[eid] = FirstSeen(version=str(record["version"]), at=at)
        return out

    # ------------------------------------------------------------------
    # Classification
    # ------------------------------------------------------------------

    def _classify_updates(self, log_skips: bool = False) -> tuple[list, list[dict]]:
        """Split pending updates into installable candidates and skipped ones.

        Returns ``(available, skipped)`` where available is a list of
        :class:`~.planning.UpdateCandidate` and every skipped entry records a
        reason code and a readable detail, so a dry run can explain it.

        The per-run cap is **not** applied here — only ordering is. Scans use
        this directly for the pending-updates sensor, which should report
        everything installable; :meth:`_shape_run_queue` adds the cap for an
        actual run.

        Args:
            log_skips: When True, logs each skip at INFO (used during install
                       runs). Keep False for background scans to avoid noise.
        """
        plan = plan_run(
            self._build_candidates(),
            self._planning_settings(),
            now=dt_util.now(),
            snoozed_until=self._parsed_snoozes(),
            skipped_versions=self._skipped_versions,
            first_seen=self._parsed_first_seen(),
            apply_cap=False,
        )

        self._apply_plan_cleanups(plan)

        if log_skips:
            for record in plan.skipped:
                _LOGGER.info(
                    "Auto Updater: skipping %s — %s", record.entity_id, record.detail
                )

        return list(plan.install), plan.skipped_dicts

    def _apply_plan_cleanups(self, plan) -> None:
        """Drop the state the plan found stale.

        The planner reports rather than mutates, so this is where an expired
        snooze and a superseded skipped-version actually go. Neither is written
        to disk here, matching 1.x: the next deliberate save carries them.
        """
        for entity_id in plan.expired_snoozes:
            self._snoozed.pop(entity_id, None)
            self._clear_issue(f"{ISSUE_QUARANTINED_PREFIX}{entity_id}")
        for entity_id in plan.stale_skipped_versions:
            self._skipped_versions.pop(entity_id, None)

    def _shape_run_queue(
        self, available: list, skipped: list[dict], *, log_cap: bool = False
    ) -> list:
        """Apply the per-run cap, recording what it drops.

        Ordering already happened in :meth:`_classify_updates`; this adds only
        the cap, so a run and the dry run that previews it agree.
        """
        settings = self._planning_settings()
        ordered, dropped = shape_queue(available, settings, apply_cap=True)
        if dropped and log_cap:
            _LOGGER.info(
                "Auto Updater: capping run to %d of %d available update(s).",
                settings.max_updates, len(available),
            )
        skipped.extend(d.as_dict() for d in dropped)
        return list(ordered)

    def _build_pending_list(self, available: list) -> list[dict]:
        """The pending_updates list-of-dicts shared by scan and run."""
        return [c.as_pending_dict() for c in available]

    # ------------------------------------------------------------------
    # Single-entity questions the rest of the integration still asks
    # ------------------------------------------------------------------

    def _candidate_for(self, entity_id: str) -> UpdateCandidate | None:
        """One candidate built from current state, for the single-install path."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        entry = er.async_get(self.hass).async_get(entity_id)
        attrs = state.attributes
        return UpdateCandidate(
            entity_id=entity_id,
            title=entity_title(state),
            installed_version=attrs.get("installed_version"),
            latest_version=attrs.get("latest_version"),
            in_progress=bool(attrs.get("in_progress", False)),
            platform=entry.platform if entry is not None else None,
            unique_id=entry.unique_id if entry is not None else None,
            device_class=attrs.get("device_class"),
            release_url=attrs.get("release_url"),
            release_summary=attrs.get("release_summary"),
            restart_required=(
                bool(attrs["restart_required"]) if "restart_required" in attrs else None
            ),
        )

    def _get_update_source(self, entity_id: str) -> str:
        """Categorise an update entity by where it comes from."""
        candidate = self._candidate_for(entity_id)
        if candidate is None:
            # No state to read: fall back to the registry alone, which is all
            # is_system_update needs and is enough to tell Core from the rest.
            entry = er.async_get(self.hass).async_get(entity_id)
            return UpdateCandidate(
                entity_id=entity_id,
                title=entity_id,
                platform=entry.platform if entry is not None else None,
                unique_id=entry.unique_id if entry is not None else None,
            ).source
        return candidate.source

    def _is_system_update(self, entity_id: str) -> bool:
        """True for the Core, OS and Supervisor update entities, however named."""
        entry = er.async_get(self.hass).async_get(entity_id)
        return is_system_update(
            entity_id,
            entry.platform if entry is not None else None,
            entry.unique_id if entry is not None else None,
        )

    def _needs_restart(self, entity_id: str, attrs) -> bool:
        """Whether installing this update needs Home Assistant restarted.

        An explicit ``restart_required`` attribute wins; otherwise it is decided
        by source, because update entities carry no such attribute in practice.
        """
        if attrs is not None and "restart_required" in attrs:
            return bool(attrs.get("restart_required"))
        return self._get_update_source(entity_id) in CUSTOM_REPO_SOURCES

    @staticmethod
    def _is_major_bump(attrs: dict) -> bool:
        return is_major_bump(attrs.get("installed_version"), attrs.get("latest_version"))

    @staticmethod
    def _is_floating_move(attrs: dict) -> bool:
        return is_floating_move(
            attrs.get("installed_version"), attrs.get("latest_version")
        )

    @staticmethod
    def _is_prerelease(version: str) -> bool:
        return is_prerelease(version)

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------

    async def async_dry_run(self) -> dict:
        """Report what a run would do right now, without backing up or installing."""
        await self._async_track_versions()
        available, skipped = self._classify_updates(log_skips=False)
        available = self._shape_run_queue(available, skipped)

        would_install: list[dict] = []
        after_system_update = False
        for c in available:
            is_system = self._is_system_update(c.entity_id)
            would_install.append({
                "entity_id": c.entity_id,
                "title": c.title,
                "source": self._get_update_source(c.entity_id),
                "from": c.from_version,
                "to": c.to_version,
                "system_update": is_system,
                "needs_restart": (not is_system)
                and self._needs_restart(c.entity_id, None),
                # Anything queued behind a Core/OS/Supervisor update waits for
                # the follow-up pass that runs after it restarts.
                "follow_up_pass": after_system_update,
            })
            if is_system:
                after_system_update = True

        first_pass = [w for w in would_install if not w["follow_up_pass"]]
        restart_after = bool(
            self.options.get(CONF_AUTO_RESTART, DEFAULT_AUTO_RESTART)
            and not any(w["system_update"] for w in first_pass)
            and any(w["needs_restart"] for w in first_pass)
        )

        return {
            "generated_at": dt_util.now().isoformat(),
            "would_install": would_install,
            "skipped": skipped,
            "blockers": [d.as_dict() | {"automatic_runs_only": only}
                         for d, only in self._run_blockers()],
            # Things that did not stop the run but the user should know about.
            "advisories": self._run_advisories(),
            "backup_before_update": bool(
                would_install
                and self.options.get(CONF_BACKUP_BEFORE_UPDATE, DEFAULT_BACKUP_BEFORE_UPDATE)
            ),
            "pre_update_delay_minutes": int(
                self.options.get(CONF_PRE_NOTIFY_DELAY, DEFAULT_PRE_NOTIFY_DELAY)
            ),
            "restart_after": restart_after,
        }
