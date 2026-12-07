"""Pre-update backups: creation, tracking, adoption, purge and failure bookkeeping."""

import asyncio
import logging
from datetime import timedelta

from homeassistant.util import dt as dt_util

from .const import (
    BACKUP_FAILURE_ISSUE_THRESHOLD,
    EVENT_BACKUP_COMPLETE,
    EVENT_BACKUP_START,
    ISSUE_BACKUP_FAILING,
    BACKUP_TIMEOUT_SECONDS,
    CONF_BACKUP_CLEANUP,
    CONF_BACKUP_KEEP_DAYS,
    DEFAULT_BACKUP_CLEANUP,
    DEFAULT_BACKUP_KEEP_DAYS,
    UNRECORDED_BACKUP_DAYS,
)

_LOGGER = logging.getLogger(__name__)


class BackupMixin:
    """Pre-update backups: creation, tracking, adoption, purge and failure bookkeeping."""

    async def _async_take_pre_update_backup(
        self, progress_message: str, event_data: dict
    ) -> str:
        """Create the pre-update backup. Returns "ok", "timed_out" or "failed".

        The mechanism only — start event, progress notice, create, record the
        result, complete event. Each caller words its own abort notifications,
        because a whole run and a single install have different things to say.
        """
        self.hass.bus.async_fire(EVENT_BACKUP_START, dict(event_data))
        self._send_status_notification(
            "Creating backup…",
            progress_message,
            notification_id="ha_auto_updater_backup_progress",
        )
        backup_ok = await self._create_backup()
        await self._async_note_backup_result(backup_ok)
        self._dismiss_notification("ha_auto_updater_backup_progress")
        self.hass.bus.async_fire(
            EVENT_BACKUP_COMPLETE, {"success": backup_ok, **event_data}
        )
        if backup_ok:
            return "ok"
        return "timed_out" if self._last_backup_timed_out else "failed"

    async def _create_backup(self) -> bool:
        self._last_backup_timed_out = False
        name = "pre_update_{}".format(dt_util.now().strftime("%Y%m%d_%H%M"))

        # HA 2025.1+ backup manager. The backup.create service returns no id and
        # there is no backup.delete service, so on modern installs the auto-purge
        # feature silently never had anything to delete. Going through the manager
        # lets us name the backup, find its id, and delete it later.
        manager = self._get_backup_manager()
        if manager is not None:
            try:
                await self._adopt_unrecorded_backups(manager)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("Auto Updater: could not look up earlier backups — %s", exc)
        # Purge before creating, so old backups still go when new ones keep failing.
        try:
            await self._purge_old_backups()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Auto Updater: could not purge old backups — %s", exc)
        if manager is not None:
            try:
                ref = await asyncio.wait_for(
                    self._create_backup_via_manager(manager, name),
                    timeout=BACKUP_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                self._last_backup_timed_out = True
                self._unrecorded_backups.append({"name": name, "created": dt_util.now().isoformat()})
                await self._save_backup_state()
                _LOGGER.error(
                    "Auto Updater: backup via backup manager did not finish within %d min — it may still be running.",
                    BACKUP_TIMEOUT_SECONDS // 60,
                )
                return False
            except NotImplementedError as exc:
                # Raised only before any backup was started (no local agent, or the
                # manager's API differs from what we expect): use the service instead.
                # An error after the start must not fall through to a second backup.
                _LOGGER.debug("Auto Updater: backup manager API unavailable (%s) — using service.", exc)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Auto Updater: backup via backup manager failed — %s", exc)
                return False
            else:
                if ref is None:
                    _LOGGER.debug("Auto Updater: backup created but its id could not be determined.")
                await self._record_backup("backup", name, ref)
                return True

        # Try modern backup domain first, then Supervisor (HA OS)
        for domain, service, data in [
            ("backup", "create", {}),
            ("hassio", "backup_full", {"name": name}),
        ]:
            if not self.hass.services.has_service(domain, service):
                continue
            # backup.create takes no name and returns no id, so note which backups
            # exist now and pick out the new one afterwards.
            before = await self._backup_ids(manager)
            try:
                ref = await self._call_backup_service(domain, service, data)
            except TimeoutError:
                self._last_backup_timed_out = True
                # Same bookkeeping as the manager path: a backup that finishes
                # after we stop waiting can still be adopted and auto-purged.
                self._unrecorded_backups.append(
                    {"name": name, "created": dt_util.now().isoformat()}
                )
                await self._save_backup_state()
                _LOGGER.error(
                    "Auto Updater: backup via %s.%s did not finish within %d min — it may still be running.",
                    domain, service, BACKUP_TIMEOUT_SECONDS // 60,
                )
                return False
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Auto Updater: backup via %s.%s failed — %s", domain, service, exc)
                return False
            if ref is None and before is not None:
                after = await self._backup_ids(manager)
                new = (after or set()) - before
                if len(new) == 1:
                    ref = next(iter(new))
            await self._record_backup(domain, name, ref)
            return True
        _LOGGER.warning("Auto Updater: no backup service found — skipping backup.")
        return False

    @staticmethod
    async def _backup_ids(manager) -> set | None:
        """Ids of the backups the manager lists now, or None if it can't say."""
        if manager is None:
            return None
        try:
            result = await manager.async_get_backups()
        except Exception:  # noqa: BLE001
            return None
        backups = result[0] if isinstance(result, tuple) else result
        if not isinstance(backups, dict):
            return None
        return {getattr(b, "backup_id", backup_id) for backup_id, b in backups.items()}

    def _get_backup_manager(self):
        """Return the HA backup manager (2025.1+) or None if unavailable."""
        try:
            from homeassistant.components.backup.const import DATA_MANAGER
        except Exception:  # noqa: BLE001
            DATA_MANAGER = "backup"  # HassKey is a str subclass, so this matches too
        try:
            data = self.hass.data
            manager = data.get(DATA_MANAGER) if hasattr(data, "get") else None
        except Exception:  # noqa: BLE001
            return None
        if manager is None or not hasattr(manager, "async_create_backup"):
            return None
        return manager

    @staticmethod
    def _local_backup_agent_ids(manager) -> list[str]:
        # Core / Container: the core local agent. On HA OS / Supervised that agent
        # isn't registered and the Supervisor's own "hassio.local" takes its place.
        local = getattr(manager, "local_backup_agents", None)
        if local:
            return [a for a in local if isinstance(a, str)]
        agents = getattr(manager, "backup_agents", None) or {}
        # Only the local one: the other hassio.* agents are network mounts, and HA's
        # own pre-update backups don't send every backup to every mount either.
        return [a for a in ("hassio.local",) if a in agents]

    @staticmethod
    def _manager_idle(manager) -> bool:
        state = getattr(manager, "state", None)
        return state is None or str(getattr(state, "value", state)).lower().endswith("idle")

    async def _wait_for_manager_idle(self, manager) -> None:
        """The manager runs one backup job at a time and refuses a second as busy."""
        if self._manager_idle(manager):
            return
        _LOGGER.info("Auto Updater: another backup is running — waiting for it to finish.")
        while not self._manager_idle(manager):
            await asyncio.sleep(5)

    async def _create_backup_via_manager(self, manager, name: str):
        """Create a named backup through the backup manager. Returns its id or None."""
        agent_ids = self._local_backup_agent_ids(manager)
        if not agent_ids:
            raise NotImplementedError("no local backup agent registered")
        # On HA OS / Supervised the whole point of the pre-update backup is to
        # cover the apps we are about to update, so include them there.
        include_addons = "hassio" in getattr(self.hass.config, "components", ())
        # An automatic backup or a restore may be running (same time of night, say).
        await self._wait_for_manager_idle(manager)
        _LOGGER.debug(
            "Auto Updater: creating backup '%s' via backup manager (agents=%s, addons=%s)",
            name, agent_ids, include_addons,
        )
        # Shielded: if our timeout fires, stop waiting but leave HA's own backup
        # job alone. Cancelling it mid-write would leave a broken backup.
        try:
            # Building the call is where a signature mismatch shows up, before
            # anything has started.
            job = manager.async_create_backup(
                agent_ids=agent_ids,
                include_addons=None,
                include_all_addons=include_addons,
                include_database=True,
                include_folders=None,
                include_homeassistant=True,
                name=name,
                password=None,
            )
        except (TypeError, AttributeError) as exc:
            raise NotImplementedError("backup manager API differs: {}".format(exc)) from exc
        await asyncio.shield(job)
        # async_create_backup awaits completion on current HA, but guard against
        # a version that only initiates: wait until the manager is idle or the
        # backup is listed under our name.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BACKUP_TIMEOUT_SECONDS
        # The name only resolves to the minute, so skip backups we already track.
        known = {b.get("ref") for b in self._tracked_backups}
        while True:
            ref = await self._find_backup_id_by_name(manager, name, known)
            if ref is not None or self._manager_idle(manager):
                return ref
            if loop.time() >= deadline:
                raise TimeoutError("backup did not finish in time")
            await asyncio.sleep(5)

    async def _adopt_unrecorded_backups(self, manager) -> None:
        """Track backups that finished after an earlier run stopped waiting for them."""
        if not self._unrecorded_backups:
            return
        known = {b.get("ref") for b in self._tracked_backups}
        cutoff = dt_util.now() - timedelta(days=UNRECORDED_BACKUP_DAYS)
        remaining: list[dict] = []
        for item in self._unrecorded_backups:
            ref = await self._find_backup_id_by_name(manager, item.get("name", ""), known)
            if ref:
                known.add(ref)
                self._tracked_backups.append({
                    "ref": ref,
                    "domain": "backup",
                    "name": item["name"],
                    "created": item.get("created") or dt_util.now().isoformat(),
                })
                continue
            created = dt_util.parse_datetime(item.get("created", "") or "")
            if created is not None and created.tzinfo is None:
                created = dt_util.as_utc(created)
            if created is not None and created > cutoff:
                remaining.append(item)  # may still be running; look again next time
        self._unrecorded_backups = remaining
        await self._save_backup_state()

    @staticmethod
    async def _find_backup_id_by_name(manager, name: str, exclude=frozenset()):
        try:
            result = await manager.async_get_backups()
        except Exception:  # noqa: BLE001
            return None
        backups = result[0] if isinstance(result, tuple) else result
        if not isinstance(backups, dict):
            return None
        for backup_id, b in backups.items():
            if getattr(b, "name", None) == name:
                found = getattr(b, "backup_id", backup_id)
                if found not in exclude:
                    return found
        return None

    async def _call_backup_service(self, domain: str, service: str, data: dict):
        """Create a backup. Return its slug/id if the service can report one."""
        # Shielded so a timeout stops our wait without cancelling the backup itself.
        if self._service_supports_response(domain, service):
            resp = await asyncio.wait_for(
                asyncio.shield(
                    self.hass.services.async_call(
                        domain, service, data, blocking=True, return_response=True
                    )
                ),
                timeout=BACKUP_TIMEOUT_SECONDS,
            )
            if isinstance(resp, dict):
                return (
                    resp.get("slug")
                    or resp.get("backup_id")
                    or (resp.get("backup") or {}).get("backup_id")
                )
            return None
        await asyncio.wait_for(
            asyncio.shield(self.hass.services.async_call(domain, service, data, blocking=True)),
            timeout=BACKUP_TIMEOUT_SECONDS,
        )
        return None

    def _service_supports_response(self, domain: str, service: str) -> bool:
        """Return True if the service can return response data (newer HA)."""
        from homeassistant.core import SupportsResponse

        svc = self.hass.services.async_services().get(domain, {}).get(service)
        if svc is None:
            return False
        return getattr(svc, "supports_response", SupportsResponse.NONE) in (
            SupportsResponse.OPTIONAL,
            SupportsResponse.ONLY,
        )

    async def _record_backup(self, domain: str, name: str, ref) -> None:
        """Track a backup we created so it can be auto-purged later."""
        self._tracked_backups.append({
            "ref": ref,
            "domain": domain,
            "name": name,
            "created": dt_util.now().isoformat(),
        })
        await self._save_backup_state()

    async def _purge_old_backups(self) -> None:
        """Delete pre-update backups older than the configured retention period."""
        if not self.options.get(CONF_BACKUP_CLEANUP, DEFAULT_BACKUP_CLEANUP):
            return
        keep_days = int(self.options.get(CONF_BACKUP_KEEP_DAYS, DEFAULT_BACKUP_KEEP_DAYS))
        cutoff = dt_util.now() - timedelta(days=keep_days)
        remaining: list[dict] = []
        purged = 0
        for b in self._tracked_backups:
            created = dt_util.parse_datetime(b.get("created", ""))
            ref = b.get("ref")
            if created is not None and created.tzinfo is None:
                created = dt_util.as_utc(created)
            if created is not None and created < cutoff:
                if not ref:
                    # Never learned an id for it — nothing we can delete, so stop
                    # carrying it around forever, but say so.
                    _LOGGER.info(
                        "Auto Updater: backup %s is past its retention but its id was never "
                        "known, so it was not deleted — remove it manually if you no longer need it.",
                        b.get("name", "?"),
                    )
                    continue
                if await self._delete_backup(b.get("domain", ""), ref):
                    purged += 1
                    continue  # drop from tracking
                # delete failed — keep tracking so we retry next time
            remaining.append(b)
        changed = len(remaining) != len(self._tracked_backups)
        self._tracked_backups = remaining
        if purged:
            _LOGGER.info("Auto Updater: purged %d old pre-update backup(s).", purged)
        if changed:
            await self._save_backup_state()

    async def _delete_backup(self, domain: str, ref) -> bool:
        """Best-effort delete of a single backup by slug/id."""
        manager = self._get_backup_manager()
        if manager is not None and hasattr(manager, "async_delete_backup"):
            try:
                errors = await asyncio.wait_for(manager.async_delete_backup(ref), timeout=120)
            except (TypeError, AttributeError):
                pass  # unexpected API shape — try the services below
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Auto Updater: failed to delete backup %s via backup manager — %s", ref, exc)
                return False
            else:
                if isinstance(errors, dict) and errors:
                    _LOGGER.warning(
                        "Auto Updater: backup %s could not be deleted from all agents — %s", ref, errors
                    )
                    return False
                return True
        for d, s, data in [
            ("backup", "delete", {"backup_id": ref}),
            ("hassio", "backup_remove", {"slug": ref}),
            ("hassio", "remove_backup", {"slug": ref}),
        ]:
            if self.hass.services.has_service(d, s):
                try:
                    await asyncio.wait_for(
                        self.hass.services.async_call(d, s, data, blocking=True),
                        timeout=120,
                    )
                    return True
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.warning(
                        "Auto Updater: failed to delete backup %s via %s.%s — %s", ref, d, s, exc
                    )
                    return False
        _LOGGER.debug("Auto Updater: no delete service available for backup %s.", ref)
        return False

    async def _load_backup_state(self) -> None:
        data = await self._backup_store.load({})
        if not isinstance(data, dict):
            return
        backups = data.get("backups", [])
        self._tracked_backups = [b for b in backups if isinstance(b, dict)]
        streak = data.get("consecutive_failures", 0)
        self._backup_failure_streak = streak if isinstance(streak, int) and streak > 0 else 0
        unrecorded = data.get("unrecorded", [])
        self._unrecorded_backups = [b for b in unrecorded if isinstance(b, dict)]

    async def _save_backup_state(self) -> None:
        await self._backup_store.save({
            "backups": list(self._tracked_backups),
            "consecutive_failures": self._backup_failure_streak,
            "unrecorded": list(self._unrecorded_backups),
        })

    async def _async_note_backup_result(self, ok: bool) -> None:
        """Track consecutive pre-update backup failures and raise or clear the Repairs issue."""
        if ok:
            if self._backup_failure_streak:
                self._backup_failure_streak = 0
                await self._save_backup_state()
                self._clear_issue(ISSUE_BACKUP_FAILING)
            return
        self._backup_failure_streak += 1
        await self._save_backup_state()
        if self._backup_failure_streak >= BACKUP_FAILURE_ISSUE_THRESHOLD:
            self._raise_issue(
                ISSUE_BACKUP_FAILING,
                "backup_failing",
                {"count": str(self._backup_failure_streak)},
            )
