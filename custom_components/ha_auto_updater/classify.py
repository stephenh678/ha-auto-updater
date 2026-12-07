"""Deciding which update entities are eligible: source, category, version rules, preview."""

import logging
import re

from awesomeversion import AwesomeVersion, AwesomeVersionStrategy
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import (
    CUSTOM_REPO_SOURCES,
    HACS_PLATFORM,
    MARKETPLACE_PLATFORM,
    SOURCE_ADDON,
    SOURCE_CUSTOM,
    SOURCE_FIRMWARE,
    SOURCE_HACS,
    SOURCE_MARKETPLACE,
    SOURCE_SYSTEM,
    CONF_AUTO_RESTART,
    CONF_BACKUP_BEFORE_UPDATE,
    CONF_EXCLUDED_ENTITIES,
    CONF_INCLUDE_MAJOR,
    CONF_MAX_UPDATES_PER_RUN,
    CONF_MIN_DISK_SPACE_GB,
    CONF_PRE_NOTIFY_DELAY,
    CONF_SKIP_BETA,
    CONF_UPDATE_ADDONS,
    CONF_UPDATE_FIRMWARE,
    CONF_UPDATE_HACS,
    CONF_UPDATE_SYSTEM,
    DEFAULT_AUTO_RESTART,
    DEFAULT_BACKUP_BEFORE_UPDATE,
    DEFAULT_EXCLUDED_ENTITIES,
    DEFAULT_INCLUDE_MAJOR,
    DEFAULT_MAX_UPDATES_PER_RUN,
    DEFAULT_MIN_DISK_SPACE_GB,
    DEFAULT_PRE_NOTIFY_DELAY,
    DEFAULT_SKIP_BETA,
    DEFAULT_UPDATE_ADDONS,
    DEFAULT_UPDATE_FIRMWARE,
    DEFAULT_UPDATE_HACS,
    DEFAULT_UPDATE_SYSTEM,
    FIRMWARE_DEVICE_CLASS,
    FIRMWARE_PLATFORMS,
)
from .util import entity_title

_LOGGER = logging.getLogger(__name__)

# Pre-release markers: 1.0b1, 2.0.0-rc1, 0.1.0.dev0, 1.2.3-alpha, 3.0.beta.
# "b<digits>" only counts directly after a version digit and "rc" only when it
# isn't inside a word, so hex firmware ids and build hashes don't read as betas.
_PRERELEASE_RE = re.compile(r"((?<=\d)b\d+|\.beta|(?<![a-z])rc\d*|\.dev|alpha)", re.IGNORECASE)
# Hex firmware versions, e.g. ZHA reports f"0x{version:08x}" -> "0x1b000045"
_HEX_VERSION_RE = re.compile(r"^0x[0-9a-f]+$", re.IGNORECASE)
# Trailing git build hash, e.g. "1.14.0-gcb84623"
_GIT_HASH_SUFFIX_RE = re.compile(r"-g[0-9a-f]{7,}$", re.IGNORECASE)

# Floating version names HA's update entity treats specially (AwesomeVersion
# ranks them above every real version). Since core 2026.11 an update from one of
# them to a real version is reported, where before it was silently ignored.
# Moving between a floating tag and a pinned release isn't a routine upgrade, so
# it is left for the user to do on purpose.
_SPECIAL_VERSIONS = frozenset({"latest", "dev", "beta", "stable"})

# HA system update entities (Core, OS, Supervisor). They always install
# regardless of include_major: they use sequential or calendar versioning where
# a bump in the major number is a routine release, not a breaking API change.
#
# Known entity IDs are a fast path. Current HA names these entities
# "<device> Update", older installs keep IDs without the suffix, and users can
# rename them, so _is_system_update also checks the entity registry.
_HA_SYSTEM_UPDATE_ENTITIES = {
    "update.home_assistant_supervisor",
    "update.home_assistant_supervisor_update",
    "update.home_assistant_operating_system",
    "update.home_assistant_operating_system_update",
    "update.home_assistant_core",
    "update.home_assistant_core_update",
}
# Unique ID prefixes the hassio integration gives its Core / OS / Supervisor
# update entities ("home_assistant_os_version_latest", ...). App update
# entities use "<app slug>_version_latest" instead.
_HA_SYSTEM_UNIQUE_ID_PREFIXES = (
    "home_assistant_core_",
    "home_assistant_os_",
    "home_assistant_supervisor_",
)


class ClassifyMixin:
    """Deciding which update entities are eligible: source, category, version rules, preview."""

    def _classify_updates(self, log_skips: bool = False) -> tuple[list, list[dict]]:
        """Split pending update entities into installable ones and skipped ones.

        Returns (available, skipped). Every skipped entry records a reason code
        and a readable detail, so a dry run can explain it.

        Args:
            log_skips: When True, logs each skip at INFO (used during install
                       runs). Keep False for background scans to avoid log noise.
        """
        excluded: list[str] = self.options.get(CONF_EXCLUDED_ENTITIES, DEFAULT_EXCLUDED_ENTITIES)
        include_major: bool = self.options.get(CONF_INCLUDE_MAJOR, DEFAULT_INCLUDE_MAJOR)
        skip_beta: bool = self.options.get(CONF_SKIP_BETA, DEFAULT_SKIP_BETA)
        # HACS and Marketplace are the same thing either side of HA 2026.11,
        # so one switch governs both rather than silently installing what a
        # user already turned off.
        custom_repos_enabled = self.options.get(CONF_UPDATE_HACS, DEFAULT_UPDATE_HACS)
        category_enabled = {
            SOURCE_ADDON: self.options.get(CONF_UPDATE_ADDONS, DEFAULT_UPDATE_ADDONS),
            SOURCE_HACS: custom_repos_enabled,
            SOURCE_MARKETPLACE: custom_repos_enabled,
            SOURCE_FIRMWARE: self.options.get(CONF_UPDATE_FIRMWARE, DEFAULT_UPDATE_FIRMWARE),
            SOURCE_SYSTEM: self.options.get(CONF_UPDATE_SYSTEM, DEFAULT_UPDATE_SYSTEM),
        }
        cooldown_days = self._min_release_age_days()
        now = dt_util.now()

        available: list = []
        skipped: list[dict] = []

        def skip(entity, reason: str, detail: str, **extra) -> None:
            skipped.append({
                "entity_id": entity.entity_id,
                "title": entity_title(entity),
                "reason": reason,
                "detail": detail,
                **extra,
            })
            if log_skips:
                _LOGGER.info("Auto Updater: skipping %s — %s", entity.entity_id, detail)

        for entity in self.hass.states.async_all("update"):
            if entity.state != "on":
                continue
            eid = entity.entity_id
            attrs = entity.attributes
            latest = attrs.get("latest_version", "")

            if eid in excluded:
                skip(entity, "excluded", "excluded in settings")
                continue
            if self._is_snoozed(eid):
                until = self._snoozed.get(eid)
                skip(entity, "snoozed", "snoozed until {}".format(until), until=until)
                continue
            if self._is_version_skipped(eid, latest):
                skip(entity, "version_skipped", "version {} was skipped".format(latest))
                continue
            if attrs.get("in_progress", False):
                skip(
                    entity, "in_progress",
                    "install already in progress (likely started elsewhere, e.g. HA's Update All)",
                )
                continue
            source = self._get_update_source(eid)
            if not category_enabled.get(source, True):
                skip(entity, "category_disabled", "{} updates are turned off".format(source))
                continue
            if self._is_floating_move(attrs):
                skip(
                    entity, "floating_version",
                    "moves between a floating version and a fixed one ({} → {})".format(
                        attrs.get("installed_version", "?"), latest
                    ),
                )
                continue
            if not include_major and not self._is_system_update(eid) and self._is_major_bump(attrs):
                skip(
                    entity, "major_version",
                    "major version update ({} → {})".format(attrs.get("installed_version", "?"), latest),
                )
                continue
            if skip_beta and self._is_prerelease(latest):
                skip(entity, "prerelease", "pre-release version {}".format(latest))
                continue
            if cooldown_days > 0:
                ready_at = self._cooldown_ready_at(eid, latest, cooldown_days, now)
                if ready_at > now:
                    skip(
                        entity, "cooldown",
                        "version {} has been available for less than {} day(s); installs after {}".format(
                            latest, cooldown_days, ready_at.isoformat(timespec="minutes")
                        ),
                        available_after=ready_at.isoformat(),
                    )
                    continue
            available.append(entity)
        return available, skipped

    def _shape_run_queue(
        self, available: list, skipped: list[dict], *, log_cap: bool = False
    ) -> list:
        """Order the queue and apply the per-run cap, recording what the cap drops.

        System updates (Core, OS, Supervisor) go last so a restart they trigger
        can't interrupt anything else. The rest keep entity-id order: the state
        machine lists entities in no particular order, so without this the cap
        would drop an arbitrary subset and could starve the same update run
        after run. Shared with the dry run, so the preview and the run that
        follows it shape the queue the same way.
        """
        available.sort(
            key=lambda e: (1 if self._is_system_update(e.entity_id) else 0, e.entity_id)
        )
        max_updates = int(self.options.get(CONF_MAX_UPDATES_PER_RUN, DEFAULT_MAX_UPDATES_PER_RUN))
        if max_updates > 0 and len(available) > max_updates:
            if log_cap:
                _LOGGER.info(
                    "Auto Updater: capping run to %d of %d available update(s).",
                    max_updates, len(available),
                )
            for e in available[max_updates:]:
                skipped.append({
                    "entity_id": e.entity_id,
                    "title": entity_title(e),
                    "reason": "run_cap",
                    "detail": "over the limit of {} update(s) per run".format(max_updates),
                })
            available = available[:max_updates]
        return available

    def _build_pending_list(self, available: list) -> list[dict]:
        """Build the pending_updates list-of-dicts shared by scan and run."""
        return [
            {
                "title": entity_title(e),
                "installed_version": e.attributes.get("installed_version") or "?",
                "latest_version": e.attributes.get("latest_version") or "?",
                "entity_id": e.entity_id,
                "source": self._get_update_source(e.entity_id),
                "release_url": e.attributes.get("release_url"),
                "release_summary": e.attributes.get("release_summary"),
            }
            for e in available
        ]

    def _get_update_source(self, entity_id: str) -> str:
        """Categorise an update entity by where it comes from.

        HA 2026.11 moved HACS into core as the Marketplace and re-platformed
        every entity from "hacs" to "marketplace", keeping the entity ids. Both
        are reported as their own source so the dry run names what the user
        actually sees, and both answer to the same category switch.
        """
        if self._is_system_update(entity_id):
            return SOURCE_SYSTEM
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        platform = entry.platform if entry is not None else None
        if platform == "hassio":
            return SOURCE_ADDON
        if platform == HACS_PLATFORM:
            return SOURCE_HACS
        if platform == MARKETPLACE_PLATFORM:
            return SOURCE_MARKETPLACE
        # Firmware: trust the entity's own device_class first (any integration
        # that ships device firmware sets it — Shelly, Tasmota, WLED, UniFi,
        # Zigbee2MQTT via MQTT, …), then fall back to known device platforms
        # that don't always set it.
        state = self.hass.states.get(entity_id)
        device_class = state.attributes.get("device_class") if state is not None else None
        if device_class == FIRMWARE_DEVICE_CLASS or platform in FIRMWARE_PLATFORMS:
            return SOURCE_FIRMWARE
        return SOURCE_CUSTOM

    def _is_system_update(self, entity_id: str) -> bool:
        """True for the Core, OS and Supervisor update entities, however they are named."""
        if entity_id in _HA_SYSTEM_UPDATE_ENTITIES:
            return True
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None or entry.platform != "hassio":
            return False
        unique_id = entry.unique_id
        return isinstance(unique_id, str) and unique_id.startswith(_HA_SYSTEM_UNIQUE_ID_PREFIXES)

    def _needs_restart(self, entity_id: str, attrs) -> bool:
        """Whether installing this update needs Home Assistant restarted to take effect.

        Update entities have no restart-required attribute, so this is decided by
        source: HACS and Marketplace updates replace integration code that only
        loads on restart, while apps, device firmware and system updates
        don't need HA restarted. An explicit restart_required attribute still
        wins if an integration ever sets one.
        """
        if "restart_required" in attrs:
            return bool(attrs.get("restart_required"))
        return self._get_update_source(entity_id) in CUSTOM_REPO_SOURCES

    @staticmethod
    def _is_major_bump(attrs: dict) -> bool:
        inst_str = attrs.get("installed_version")
        late_str = attrs.get("latest_version")
        if not inst_str or not late_str or str(inst_str) in ("?", "") or str(late_str) in ("?", ""):
            return False
        try:
            inst_ver = AwesomeVersion(str(inst_str))
            late_ver = AwesomeVersion(str(late_str))
            # Calendar versioning (year >= 2000, e.g. 2026.3.0).
            # Year-to-year increments are routine HA releases — never treat as major bump.
            if late_ver.strategy == AwesomeVersionStrategy.CALVER or (late_ver.section(0) and late_ver.section(0) >= 2000):
                return False
            if late_ver.section(0) is not None and inst_ver.section(0) is not None:
                return int(late_ver.section(0)) > int(inst_ver.section(0))
        except Exception:
            pass

        # Fallback to string split logic stripping leading 'v'
        try:
            installed = str(inst_str).lstrip("vV").split(".")[0]
            latest = str(late_str).lstrip("vV").split(".")[0]
            if int(latest) >= 2000:
                return False
            return int(latest) > int(installed)
        except (ValueError, IndexError):
            return False

    @staticmethod
    def _is_floating_move(attrs: dict) -> bool:
        """True when the installed or the offered version is latest/dev/beta/stable."""
        return any(
            str(attrs.get(key) or "").strip().lower() in _SPECIAL_VERSIONS
            for key in ("installed_version", "latest_version")
        )

    @staticmethod
    def _is_prerelease(version: str) -> bool:
        if not version or str(version) in ("?", ""):
            return False
        text = str(version).strip()
        if _HEX_VERSION_RE.match(text):
            return False  # hex firmware id (ZHA), not a release name
        text = _GIT_HASH_SUFFIX_RE.sub("", text)
        try:
            ver = AwesomeVersion(text)
            if ver.modifier is not None or ver.modifier_type is not None:
                return True
        except Exception:
            pass
        return bool(_PRERELEASE_RE.search(text))

    async def async_dry_run(self) -> dict:
        """Report what a run would do right now, without backing up or installing."""
        await self._async_track_versions()
        available, skipped = self._classify_updates(log_skips=False)
        available = self._shape_run_queue(available, skipped)

        would_install: list[dict] = []
        after_system_update = False
        for e in available:
            is_system = self._is_system_update(e.entity_id)
            would_install.append({
                "entity_id": e.entity_id,
                "title": entity_title(e),
                "source": self._get_update_source(e.entity_id),
                "from": e.attributes.get("installed_version") or "?",
                "to": e.attributes.get("latest_version") or "?",
                "system_update": is_system,
                "needs_restart": (not is_system) and self._needs_restart(e.entity_id, e.attributes),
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

        blockers: list[dict] = []
        if not self.enabled:
            blockers.append({
                "reason": "disabled",
                "detail": "Automatic updates are turned off, so no scheduled run will happen.",
                "automatic_runs_only": True,
            })
        if getattr(self.hass.config, "safe_mode", False):
            blockers.append({
                "reason": "safe_mode",
                "detail": "Home Assistant is running in Safe Mode.",
                "automatic_runs_only": False,
            })
        min_disk_gb = float(self.options.get(CONF_MIN_DISK_SPACE_GB, DEFAULT_MIN_DISK_SPACE_GB))
        space_ok, free_gb = self._check_disk_space(min_disk_gb)
        if not space_ok:
            blockers.append({
                "reason": "low_disk_space",
                "detail": "Free disk space is {:.2f} GB, below the {:.2f} GB minimum.".format(free_gb, min_disk_gb),
                "automatic_runs_only": False,
            })
        for b in self._active_blockers():
            blockers.append({
                "reason": "blocking_entity",
                "entity_id": b["entity_id"],
                "detail": "{} is on.".format(b["name"]),
                "automatic_runs_only": True,
            })

        if self._in_quiet_hours():
            blockers.append({
                "reason": "quiet_hours",
                "detail": "Quiet hours ({}) are in effect.".format(self._quiet_hours_text()),
                "automatic_runs_only": True,
            })

        return {
            "generated_at": dt_util.now().isoformat(),
            "would_install": would_install,
            "skipped": skipped,
            "blockers": blockers,
            "backup_before_update": bool(
                would_install
                and self.options.get(CONF_BACKUP_BEFORE_UPDATE, DEFAULT_BACKUP_BEFORE_UPDATE)
            ),
            "pre_update_delay_minutes": int(self.options.get(CONF_PRE_NOTIFY_DELAY, DEFAULT_PRE_NOTIFY_DELAY)),
            "restart_after": restart_after,
        }
