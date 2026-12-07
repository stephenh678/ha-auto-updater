"""What a run would do, decided without Home Assistant.

This module is the integration's decision core and imports nothing from
``homeassistant``. Everything here is a pure function of values the caller
passes in: the update entities as plain snapshots, the settings, the clock, and
the three pieces of remembered state (snoozes, skipped versions, first-seen
dates).

That constraint is the point. Before 2.0.0 the same logic lived on a
coordinator that reached for ``self.hass`` in the middle of a classification
loop, so testing it meant constructing a MagicMock Home Assistant and guessing
which attributes the code would touch — which is how two test helpers came to
mock ``hass.config.path`` with the wrong arity and nobody noticed for months.
Here a test builds a few ``UpdateCandidate`` values and calls a function.

Two deliberate design notes:

* **Predicates do not mutate.** ``_is_snoozed`` used to drop expired snoozes as
  a side effect of being asked a question, and ``_is_version_skipped`` dropped
  stale entries the same way. ``plan_run`` instead *reports* what it found
  stale, in ``RunPlan.expired_snoozes`` and ``RunPlan.stale_skipped_versions``,
  and the caller persists the cleanup. Same end state, no hidden writes.

* **Timestamps arrive parsed.** The caller resolves stored ISO strings into
  aware ``datetime`` objects before calling in. Re-implementing Home
  Assistant's own ``dt_util.parse_datetime`` here would be a second parser to
  keep in step, and a quiet behaviour difference is exactly the class of bug
  this module exists to prevent.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from typing import Any

from awesomeversion import AwesomeVersion, AwesomeVersionStrategy

from .const import (
    CUSTOM_REPO_SOURCES,
    FIRMWARE_DEVICE_CLASS,
    FIRMWARE_PLATFORMS,
    HACS_PLATFORM,
    MARKETPLACE_PLATFORM,
    SOURCE_ADDON,
    SOURCE_CUSTOM,
    SOURCE_FIRMWARE,
    SOURCE_HACS,
    SOURCE_MARKETPLACE,
    SOURCE_SYSTEM,
)

# ---------------------------------------------------------------------------
# Version shapes
# ---------------------------------------------------------------------------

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
#
# This stays an explicit name list rather than "anything that does not parse as
# a version". Parse-failure would also catch ZHA's hex firmware ids
# ("0x1b000045") and git-hash builds, which are real installable versions, and
# silently stop installing device firmware. A short closed set is the safer
# shape even though it has to grow by hand.
_SPECIAL_VERSIONS = frozenset({"latest", "dev", "beta", "stable"})

_UNKNOWN_VERSIONS = frozenset({"", "?", "none", "unknown"})

# HA system update entities (Core, OS, Supervisor). They always install
# regardless of include_major: they use sequential or calendar versioning where
# a bump in the major number is a routine release, not a breaking API change.
#
# Known entity IDs are a fast path. Current HA names these entities
# "<device> Update", older installs keep IDs without the suffix, and users can
# rename them, so is_system_update also consults the registry facts.
_HA_SYSTEM_UPDATE_ENTITIES = frozenset({
    "update.home_assistant_supervisor",
    "update.home_assistant_supervisor_update",
    "update.home_assistant_operating_system",
    "update.home_assistant_operating_system_update",
    "update.home_assistant_core",
    "update.home_assistant_core_update",
})
# Unique ID prefixes the hassio integration gives its Core / OS / Supervisor
# update entities ("home_assistant_os_version_latest", ...). App update
# entities use "<app slug>_version_latest" instead.
_HA_SYSTEM_UNIQUE_ID_PREFIXES = (
    "home_assistant_core_",
    "home_assistant_os_",
    "home_assistant_supervisor_",
)

HASSIO_PLATFORM = "hassio"


@lru_cache(maxsize=512)
def parse_version(text: str) -> AwesomeVersion | None:
    """Parsed version, or None when it is not one. Cached: scans re-ask constantly."""
    try:
        return AwesomeVersion(text)
    except Exception:  # noqa: BLE001 - AwesomeVersion raises several types
        return None


def is_unknown_version(value: Any) -> bool:
    """True for the placeholders HA uses when it has no version to report."""
    return str(value or "").strip().lower() in _UNKNOWN_VERSIONS


def is_major_bump(installed: Any, latest: Any) -> bool:
    """True when the leading number grows, except under calendar versioning."""
    if is_unknown_version(installed) or is_unknown_version(latest):
        return False

    inst_ver = parse_version(str(installed))
    late_ver = parse_version(str(latest))
    if inst_ver is not None and late_ver is not None:
        try:
            # Calendar versioning (year >= 2000, e.g. 2026.3.0). Year-to-year
            # increments are routine HA releases, never a breaking bump.
            if late_ver.strategy == AwesomeVersionStrategy.CALVER or (
                late_ver.section(0) and late_ver.section(0) >= 2000
            ):
                return False
            if late_ver.section(0) is not None and inst_ver.section(0) is not None:
                return int(late_ver.section(0)) > int(inst_ver.section(0))
        except Exception:  # noqa: BLE001, S110 - odd shape: fall through
            pass  # an unparseable section means "use the string fallback below"

    # Fall back to a plain string split, stripping a leading "v".
    try:
        inst_major = str(installed).lstrip("vV").split(".")[0]
        late_major = str(latest).lstrip("vV").split(".")[0]
        if int(late_major) >= 2000:
            return False
        return int(late_major) > int(inst_major)
    except (ValueError, IndexError):
        return False


def is_prerelease(version: Any) -> bool:
    """True for beta/rc/dev/alpha versions, but not hex firmware ids."""
    if is_unknown_version(version):
        return False
    text = str(version).strip()
    if _HEX_VERSION_RE.match(text):
        return False  # hex firmware id (ZHA), not a release name
    text = _GIT_HASH_SUFFIX_RE.sub("", text)
    parsed = parse_version(text)
    if parsed is not None:
        try:
            if parsed.modifier is not None or parsed.modifier_type is not None:
                return True
        except Exception:  # noqa: BLE001, S110 - odd shape: fall through
            pass  # no usable modifier: fall back to the regex below
    return bool(_PRERELEASE_RE.search(text))


def is_floating_version(value: Any) -> bool:
    """True for latest/dev/beta/stable, the tags HA ranks above real versions."""
    return str(value or "").strip().lower() in _SPECIAL_VERSIONS


def is_floating_move(installed: Any, latest: Any) -> bool:
    """True when either side of the move is a floating tag."""
    return is_floating_version(installed) or is_floating_version(latest)


def is_system_update(entity_id: str, platform: str | None, unique_id: str | None) -> bool:
    """True for Core, OS and Supervisor, however the entity has been renamed."""
    if entity_id in _HA_SYSTEM_UPDATE_ENTITIES:
        return True
    if platform != HASSIO_PLATFORM:
        return False
    return isinstance(unique_id, str) and unique_id.startswith(_HA_SYSTEM_UNIQUE_ID_PREFIXES)


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UpdateCandidate:
    """One update entity, flattened to the facts a decision needs.

    Built once per scan by the Home Assistant layer, which is also the only
    place the entity registry is consulted — before 2.0.0 ``_is_system_update``
    re-fetched the registry for every candidate inside the loop.
    """

    entity_id: str
    title: str
    installed_version: str | None = None
    latest_version: str | None = None
    in_progress: bool = False
    platform: str | None = None
    unique_id: str | None = None
    device_class: str | None = None
    release_url: str | None = None
    release_summary: str | None = None
    # Only set when an integration actually publishes the attribute; None means
    # "decide from the source", which is what every real integration needs.
    restart_required: bool | None = None

    @property
    def is_system_update(self) -> bool:
        return is_system_update(self.entity_id, self.platform, self.unique_id)

    @property
    def source(self) -> str:
        """Where the update comes from, as the user sees it named."""
        if self.is_system_update:
            return SOURCE_SYSTEM
        if self.platform == HASSIO_PLATFORM:
            return SOURCE_ADDON
        if self.platform == HACS_PLATFORM:
            return SOURCE_HACS
        if self.platform == MARKETPLACE_PLATFORM:
            return SOURCE_MARKETPLACE
        # Firmware: trust the entity's own device_class first (any integration
        # that ships device firmware sets it — Shelly, Tasmota, WLED, UniFi,
        # Zigbee2MQTT via MQTT, …), then fall back to known device platforms
        # that don't always set it.
        if self.device_class == FIRMWARE_DEVICE_CLASS or self.platform in FIRMWARE_PLATFORMS:
            return SOURCE_FIRMWARE
        return SOURCE_CUSTOM

    @property
    def needs_restart(self) -> bool:
        """Whether installing this needs Home Assistant restarted to take effect.

        Update entities have no restart-required attribute, so this is decided
        by source: Marketplace and HACS updates replace integration code that
        only loads on restart, while apps, device firmware and system updates
        do not need HA restarted. An explicit attribute still wins.
        """
        if self.restart_required is not None:
            return bool(self.restart_required)
        return self.source in CUSTOM_REPO_SOURCES

    @property
    def from_version(self) -> str:
        return self.installed_version or "?"

    @property
    def to_version(self) -> str:
        return self.latest_version or "?"

    def as_pending_dict(self) -> dict:
        """The shape the sensors and notifications have always consumed."""
        return {
            "title": self.title,
            "installed_version": self.installed_version or "?",
            "latest_version": self.latest_version or "?",
            "entity_id": self.entity_id,
            "source": self.source,
            "release_url": self.release_url,
            "release_summary": self.release_summary,
        }


@dataclass(frozen=True, slots=True)
class FirstSeen:
    """When a particular offered version was first observed."""

    version: str
    at: datetime | None


@dataclass(frozen=True, slots=True)
class PlanningSettings:
    """Everything about the user's configuration that affects the plan."""

    excluded: frozenset[str] = frozenset()
    include_major: bool = True
    skip_beta: bool = True
    allow_addons: bool = True
    # HACS and the Marketplace are the same thing either side of HA 2026.11, so
    # one switch governs both rather than silently installing what a user
    # already turned off.
    allow_custom_repos: bool = True
    allow_firmware: bool = True
    allow_system: bool = True
    cooldown_days: int = 0
    max_updates: int = 0

    def allows(self, source: str) -> bool:
        return {
            SOURCE_ADDON: self.allow_addons,
            SOURCE_HACS: self.allow_custom_repos,
            SOURCE_MARKETPLACE: self.allow_custom_repos,
            SOURCE_FIRMWARE: self.allow_firmware,
            SOURCE_SYSTEM: self.allow_system,
        }.get(source, True)


@dataclass(frozen=True, slots=True)
class SkipRecord:
    """One update that will not be installed, and why."""

    entity_id: str
    title: str
    reason: str
    detail: str
    extra: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "entity_id": self.entity_id,
            "title": self.title,
            "reason": self.reason,
            "detail": self.detail,
            **dict(self.extra),
        }


@dataclass(frozen=True, slots=True)
class RunPlan:
    """The decided shape of a run."""

    install: tuple[UpdateCandidate, ...] = ()
    skipped: tuple[SkipRecord, ...] = ()
    # State the plan found stale while deciding. The caller persists these; the
    # plan itself writes nothing.
    expired_snoozes: tuple[str, ...] = ()
    stale_skipped_versions: tuple[str, ...] = ()

    @property
    def skipped_dicts(self) -> list[dict]:
        return [s.as_dict() for s in self.skipped]


class RunPhase(StrEnum):
    """Where a run has got to, persisted before the work each value names.

    The 1.x run marker recorded what had happened but never where the run was,
    so recovery after a restart had to infer the rest — and a Core update
    restarts Home Assistant by design, making the interrupted run the normal
    case rather than an edge one.
    """

    PLANNED = "planned"
    BACKING_UP = "backing_up"
    WAITING = "waiting"
    INSTALLING = "installing"
    VERIFYING = "verifying"
    RESTARTING = "restarting"
    DONE = "done"


class InstallOutcome(StrEnum):
    """Result of trying to install one update."""

    SUCCESS = "success"
    PENDING = "pending"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class Decision:
    """Whether something may proceed, and why not when it may not.

    Replaces guards that returned a bare bool and explained themselves only to
    the log, which left "why didn't it run at 02:00?" answerable from nowhere
    the user can see.
    """

    allowed: bool
    reason: str | None = None
    detail: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.allowed

    @classmethod
    def allow(cls) -> Decision:
        return cls(allowed=True)

    @classmethod
    def block(cls, reason: str, detail: str, **extra: Any) -> Decision:
        return cls(allowed=False, reason=reason, detail=detail, extra=extra)

    def as_dict(self) -> dict:
        out: dict[str, Any] = {"reason": self.reason, "detail": self.detail}
        out.update(self.extra)
        return out


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def cooldown_ready_at(
    candidate: UpdateCandidate,
    first_seen: FirstSeen | None,
    days: int,
    now: datetime,
) -> datetime:
    """When this candidate's offered version becomes old enough to install.

    Update entities expose no release date, so first-seen stands in for release
    age. A version never seen before is treated as seen now, which starts its
    clock rather than letting it install immediately.
    """
    at = None
    if first_seen is not None and first_seen.version == str(candidate.latest_version):
        at = first_seen.at
    return (at or now) + timedelta(days=days)


def plan_run(
    candidates: Sequence[UpdateCandidate],
    settings: PlanningSettings,
    *,
    now: datetime,
    snoozed_until: Mapping[str, datetime] | None = None,
    skipped_versions: Mapping[str, str] | None = None,
    first_seen: Mapping[str, FirstSeen] | None = None,
    apply_cap: bool = True,
) -> RunPlan:
    """Decide which candidates install, which are held back, and in what order.

    The hold-back checks run in the same order as before 2.0.0, because the
    order decides which single reason a user is shown for an update that two
    rules would both reject.

    ``apply_cap=False`` orders the queue but does not enforce
    ``max_updates``. Background scans want that: the pending-updates sensor
    reports everything that is installable, and capping there would hide
    updates that simply have not come up in the queue yet.
    """
    snoozed_until = snoozed_until or {}
    skipped_versions = skipped_versions or {}
    first_seen = first_seen or {}

    install: list[UpdateCandidate] = []
    skipped: list[SkipRecord] = []
    expired_snoozes: list[str] = []
    stale_skipped: list[str] = []

    def skip(c: UpdateCandidate, reason: str, detail: str, **extra: Any) -> None:
        skipped.append(SkipRecord(c.entity_id, c.title, reason, detail, extra))

    for c in candidates:
        eid = c.entity_id

        if eid in settings.excluded:
            skip(c, "excluded", "excluded in settings")
            continue

        until = snoozed_until.get(eid)
        if until is not None:
            if until > now:
                skip(c, "snoozed", f"snoozed until {until.isoformat()}",
                     until=until.isoformat())
                continue
            expired_snoozes.append(eid)  # lazily cleaned up by the caller

        held_version = skipped_versions.get(eid)
        if held_version is not None:
            if held_version == str(c.latest_version):
                skip(c, "version_skipped",
                     f"version {c.latest_version} was skipped")
                continue
            stale_skipped.append(eid)  # a newer version arrived

        if c.in_progress:
            skip(c, "in_progress",
                 "install already in progress (likely started elsewhere, "
                 "e.g. HA's Update All)")
            continue

        source = c.source
        if not settings.allows(source):
            skip(c, "category_disabled", f"{source} updates are turned off")
            continue

        if is_floating_move(c.installed_version, c.latest_version):
            skip(c, "floating_version",
                 f"moves between a floating version and a fixed one ({c.from_version} → {c.to_version})")
            continue

        if (
            not settings.include_major
            and not c.is_system_update
            and is_major_bump(c.installed_version, c.latest_version)
        ):
            skip(c, "major_version",
                 f"major version update ({c.from_version} → {c.to_version})")
            continue

        if settings.skip_beta and is_prerelease(c.latest_version):
            skip(c, "prerelease", f"pre-release version {c.latest_version}")
            continue

        if settings.cooldown_days > 0:
            ready_at = cooldown_ready_at(
                c, first_seen.get(eid), settings.cooldown_days, now
            )
            if ready_at > now:
                skip(c, "cooldown",
                     "version {} has been available for less than {} day(s); "
                     "installs after {}".format(
                         c.latest_version, settings.cooldown_days,
                         ready_at.isoformat(timespec="minutes")),
                     available_after=ready_at.isoformat())
                continue

        install.append(c)

    ordered, capped = shape_queue(install, settings, apply_cap=apply_cap)
    return RunPlan(
        install=ordered,
        skipped=tuple(skipped) + capped,
        expired_snoozes=tuple(expired_snoozes),
        stale_skipped_versions=tuple(stale_skipped),
    )


def shape_queue(
    candidates: Sequence[UpdateCandidate],
    settings: PlanningSettings,
    *,
    apply_cap: bool = True,
) -> tuple[tuple[UpdateCandidate, ...], tuple[SkipRecord, ...]]:
    """Order the queue and apply the per-run cap, reporting what the cap drops.

    System updates (Core, OS, Supervisor) go last so a restart they trigger
    cannot interrupt anything else. The rest keep entity-id order: the state
    machine lists entities in no particular order, so without this the cap
    would drop an arbitrary subset and could starve the same update run after
    run. The dry run shapes the queue through here too, so the preview and the
    run that follows it agree.
    """
    ordered = sorted(
        candidates, key=lambda c: (1 if c.is_system_update else 0, c.entity_id)
    )
    cap = int(settings.max_updates or 0) if apply_cap else 0
    if cap <= 0 or len(ordered) <= cap:
        return tuple(ordered), ()

    dropped = tuple(
        SkipRecord(
            c.entity_id, c.title, "run_cap",
            f"over the limit of {cap} update(s) per run",
        )
        for c in ordered[cap:]
    )
    return tuple(ordered[:cap]), dropped


def quiet_window(
    start: Any, end: Any
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """The configured quiet hours as ((h, m), (h, m)), or None when off/invalid."""

    def parse(value: Any) -> tuple[int, int] | None:
        try:
            parts = str(value).split(":")
            h, m = int(parts[0]), int(parts[1])
        except (ValueError, IndexError):
            return None
        return (h, m) if 0 <= h < 24 and 0 <= m < 60 else None

    s, e = parse(start), parse(end)
    if s is None or e is None or s == e:
        return None
    return s, e


def in_quiet_hours(window, now: datetime) -> bool:
    """True while the clock is inside the window, which may cross midnight."""
    if window is None:
        return False
    (sh, sm), (eh, em) = window
    minutes = now.hour * 60 + now.minute
    start, end = sh * 60 + sm, eh * 60 + em
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def quiet_hours_text(window) -> str:
    (sh, sm), (eh, em) = window
    return f"{sh:02d}:{sm:02d}–{eh:02d}:{em:02d}"
