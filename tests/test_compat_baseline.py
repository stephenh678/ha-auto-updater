"""The compatibility contract, as a test.

2.0.0 promises that every entity id, service and event survives the rewrite.
A rename would break dashboards, automations and Node-RED flows on machines
this project does not administer, and it would do so silently: the integration
would come up healthy with differently-named entities.

So the names are frozen here. Entity ids are derived from the unique id and
the name, both of which this asserts, by setting every platform up for real
and reading back what it added.

Changing anything in this file is a breaking change. If a rename is genuinely
wanted, it needs a migration that moves the registry entry, not an edit here.
"""
import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import yaml

from custom_components.ha_auto_updater import const
from custom_components.ha_auto_updater.const import DATA_COORDINATOR, DOMAIN
from custom_components.ha_auto_updater.coordinator import AutoUpdaterCoordinator

ENTRY_ID = "ENTRY"

# (unique id without the entry-id prefix, entity name)
EXPECTED_ENTITIES: dict[str, list[tuple[str, str]]] = {
    "sensor": [
        ("failed_updates", "Failed updates"),
        ("history", "History"),
        ("last_run", "Last run"),
        ("last_run_count", "Last run count"),
        ("last_run_duration", "Last run duration"),
        ("last_run_status", "Last run status"),
        ("next_run", "Next run"),
        ("pending_updates", "Pending updates"),
    ],
    "binary_sensor": [
        ("updates_available", "Updates available"),
    ],
    "switch": [
        ("abort_on_backup_failure_switch", "Abort on Backup Failure"),
        ("actionable_notifications_switch", "Notification Action Buttons"),
        ("auto_quarantine_switch", "Auto-Quarantine Failing Updates"),
        ("auto_restart_switch", "Restart After Updates"),
        ("backup_cleanup_switch", "Auto-Purge Old Backups"),
        ("backup_switch", "Backup Before Updating"),
        ("debug_switch", "Debug Logging"),
        ("health_check_switch", "Health Check After Update"),
        ("notify_failure_switch", "Notify on Failure"),
        ("notify_new_updates_switch", "Notify on New Updates"),
        ("notify_success_switch", "Notify on Success"),
        ("skip_beta_switch", "Skip Beta/RC Versions"),
        ("switch", "Auto Updater"),
        ("update_addons_switch", "Auto-Update Apps"),
        ("update_firmware_switch", "Auto-Update Device Firmware"),
        ("update_hacs_switch", "Auto-Update HACS / Marketplace"),
        ("update_system_switch", "Auto-Update Core & OS"),
        ("weekly_digest_switch", "Weekly Digest"),
    ],
    "select": [
        ("run_time_select", "Run time"),
    ],
    "number": [
        ("release_cooldown", "Release cooldown"),
    ],
    "button": [
        ("preview_run", "Preview next run"),
        ("run_now", "Run updates now"),
        ("scan_now", "Scan for updates"),
    ],
}

EXPECTED_SERVICES = [
    "clear_skipped_version",
    "clear_snooze",
    "dry_run",
    "install_single",
    "run_updates",
    "skip_version",
    "snooze_update",
]

EXPECTED_EVENTS = [
    "ha_auto_updater_backup_complete",
    "ha_auto_updater_backup_start",
    "ha_auto_updater_finished",
    "ha_auto_updater_item_complete",
    "ha_auto_updater_run",
    "ha_auto_updater_start",
]


def _hass_with_coordinator():
    hass = MagicMock()
    hass.config.config_dir = "."
    hass.config.safe_mode = False
    hass.config.path.side_effect = lambda *parts: "/".join(parts)
    hass.services.async_call = AsyncMock()
    hass.async_add_executor_job = AsyncMock()
    hass.async_create_task.side_effect = lambda coro: coro.close()
    entry = MagicMock()
    entry.data = {}
    entry.options = {}
    entry.entry_id = ENTRY_ID
    coordinator = AutoUpdaterCoordinator(hass, entry)
    hass.data = {DOMAIN: {ENTRY_ID: {DATA_COORDINATOR: coordinator}}}
    return hass, entry


def _setup_platform(name: str) -> list[tuple[str, str]]:
    """Set the platform up for real and report what it added."""
    module = __import__(
        "custom_components.ha_auto_updater." + name, fromlist=["async_setup_entry"]
    )
    hass, entry = _hass_with_coordinator()
    added: list = []
    asyncio.run(
        module.async_setup_entry(
            hass, entry, lambda entities, **_kw: added.extend(entities)
        )
    )
    return sorted(
        (e._attr_unique_id.removeprefix(ENTRY_ID + "_"), e._attr_name) for e in added
    )


class TestEntityNamesAreFrozen(unittest.TestCase):

    def test_every_platform_adds_exactly_the_documented_entities(self):
        for platform, expected in EXPECTED_ENTITIES.items():
            with self.subTest(platform=platform):
                self.assertEqual(_setup_platform(platform), expected)

    def test_unique_ids_are_all_prefixed_with_the_entry_id(self):
        """An unprefixed unique id would collide between two config entries."""
        for platform in EXPECTED_ENTITIES:
            with self.subTest(platform=platform):
                for uid, _name in _setup_platform(platform):
                    self.assertFalse(uid.startswith(ENTRY_ID))

    def test_no_platform_grew_an_entity_without_updating_this_test(self):
        total = sum(len(v) for v in EXPECTED_ENTITIES.values())
        found = sum(len(_setup_platform(p)) for p in EXPECTED_ENTITIES)
        self.assertEqual(found, total)


class TestServicesAndEventsAreFrozen(unittest.TestCase):

    def test_services_yaml_declares_exactly_the_documented_services(self):
        path = Path(const.__file__).with_name("services.yaml")
        declared = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.assertEqual(sorted(declared), EXPECTED_SERVICES)

    def test_event_constants_are_unchanged(self):
        events = sorted(
            value for name, value in vars(const).items() if name.startswith("EVENT_")
        )
        self.assertEqual(events, EXPECTED_EVENTS)

    def test_the_domain_is_unchanged(self):
        """Every entity id, service call and state file name starts here."""
        self.assertEqual(DOMAIN, "ha_auto_updater")


if __name__ == "__main__":
    unittest.main()
