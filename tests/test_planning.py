"""Tests for the pure planning core.

No mocks, no Home Assistant instance, no fixtures. If a test here needs one of
those, the logic under test has leaked out of the core and back into the shell.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from custom_components.ha_auto_updater.const import (
    SOURCE_ADDON,
    SOURCE_CUSTOM,
    SOURCE_FIRMWARE,
    SOURCE_HACS,
    SOURCE_MARKETPLACE,
    SOURCE_SYSTEM,
)
from custom_components.ha_auto_updater.planning import (
    Decision,
    FirstSeen,
    InstallOutcome,
    PlanningSettings,
    RunPhase,
    UpdateCandidate,
    cooldown_ready_at,
    in_quiet_hours,
    is_floating_move,
    is_major_bump,
    is_prerelease,
    is_system_update,
    plan_run,
    quiet_hours_text,
    quiet_window,
    shape_queue,
)

NOW = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)


def candidate(entity_id="update.thing", **kw) -> UpdateCandidate:
    base = {
        "title": kw.pop("title", entity_id.split(".", 1)[1].replace("_", " ").title()),
        "installed_version": "1.0.0",
        "latest_version": "1.1.0",
    }
    base.update(kw)
    return UpdateCandidate(entity_id=entity_id, **base)


class TestMajorBump(unittest.TestCase):
    def test_leading_number_growing_is_major(self):
        self.assertTrue(is_major_bump("1.9.9", "2.0.0"))

    def test_minor_and_patch_are_not(self):
        self.assertFalse(is_major_bump("1.0.0", "1.1.0"))
        self.assertFalse(is_major_bump("1.0.0", "1.0.1"))

    def test_calendar_versions_are_never_major(self):
        """HA's own 2026.11 -> 2026.12 and 2025.x -> 2026.x are routine."""
        self.assertFalse(is_major_bump("2025.12.0", "2026.1.0"))
        self.assertFalse(is_major_bump("2026.11.3", "2026.12.0"))

    def test_leading_v_is_tolerated(self):
        self.assertTrue(is_major_bump("v1.4.0", "v2.0.0"))

    def test_unknown_versions_are_not_major(self):
        for a, b in (("?", "2.0.0"), ("1.0.0", "?"), (None, "2.0.0"), ("", "")):
            self.assertFalse(is_major_bump(a, b), (a, b))

    def test_unparseable_versions_do_not_raise(self):
        self.assertFalse(is_major_bump("0x1b000045", "0x1b000046"))


class TestPrerelease(unittest.TestCase):
    def test_common_markers(self):
        for v in ("1.0b1", "2.0.0-rc1", "0.1.0.dev0", "1.2.3-alpha", "3.0.beta"):
            self.assertTrue(is_prerelease(v), v)

    def test_plain_releases_are_not(self):
        for v in ("1.0.0", "2026.12.0", "1.14.0"):
            self.assertFalse(is_prerelease(v), v)

    def test_hex_firmware_id_is_not_a_prerelease(self):
        """ZHA reports f"0x{version:08x}"; the b in 0x1b.. must not read as beta."""
        self.assertFalse(is_prerelease("0x1b000045"))

    def test_git_hash_suffix_is_stripped(self):
        self.assertFalse(is_prerelease("1.14.0-gcb84623"))

    def test_unknown_is_not_a_prerelease(self):
        self.assertFalse(is_prerelease("?"))
        self.assertFalse(is_prerelease(None))


class TestFloatingVersions(unittest.TestCase):
    def test_either_side_floating_counts(self):
        self.assertTrue(is_floating_move("latest", "1.2.3"))
        self.assertTrue(is_floating_move("1.2.3", "dev"))
        self.assertTrue(is_floating_move("STABLE", "1.0.0"))

    def test_real_versions_do_not(self):
        self.assertFalse(is_floating_move("1.0.0", "1.1.0"))

    def test_hex_firmware_is_not_floating(self):
        """The reason this stays a name list and not a parse check."""
        self.assertFalse(is_floating_move("0x1b000045", "0x1b000046"))


class TestSystemUpdateDetection(unittest.TestCase):
    def test_known_entity_ids(self):
        for eid in (
            "update.home_assistant_core",
            "update.home_assistant_operating_system_update",
            "update.home_assistant_supervisor",
        ):
            self.assertTrue(is_system_update(eid, None, None), eid)

    def test_renamed_entity_found_by_unique_id(self):
        self.assertTrue(
            is_system_update("update.my_renamed_core", "hassio", "home_assistant_core_version_latest")
        )

    def test_an_app_on_the_same_platform_is_not_a_system_update(self):
        self.assertFalse(is_system_update("update.addon_ssh", "hassio", "core_ssh_version_latest"))

    def test_other_platforms_are_not(self):
        self.assertFalse(is_system_update("update.thing", "marketplace", "abc"))


class TestSourceAndRestart(unittest.TestCase):
    def test_sources_by_platform(self):
        cases = [
            ("hassio", None, "update.addon_ssh", SOURCE_ADDON),
            ("hacs", None, "update.x", SOURCE_HACS),
            ("marketplace", None, "update.x", SOURCE_MARKETPLACE),
            (None, "firmware", "update.x", SOURCE_FIRMWARE),
            ("some_integration", None, "update.x", SOURCE_CUSTOM),
        ]
        for platform, device_class, eid, expected in cases:
            c = candidate(eid, platform=platform, device_class=device_class)
            self.assertEqual(c.source, expected, (platform, device_class))

    def test_core_is_a_system_source(self):
        self.assertEqual(candidate("update.home_assistant_core").source, SOURCE_SYSTEM)

    def test_only_custom_repo_sources_need_a_restart(self):
        self.assertTrue(candidate(platform="marketplace").needs_restart)
        self.assertTrue(candidate(platform="hacs").needs_restart)
        self.assertFalse(candidate("update.addon_ssh", platform="hassio").needs_restart)
        self.assertFalse(candidate("update.home_assistant_core").needs_restart)

    def test_explicit_attribute_wins(self):
        self.assertFalse(candidate(platform="marketplace", restart_required=False).needs_restart)
        self.assertTrue(candidate(platform="hassio", restart_required=True).needs_restart)


class TestPlanRun(unittest.TestCase):
    def test_a_clean_candidate_installs(self):
        plan = plan_run([candidate()], PlanningSettings(), now=NOW)
        self.assertEqual([c.entity_id for c in plan.install], ["update.thing"])
        self.assertEqual(plan.skipped, ())

    def test_excluded(self):
        plan = plan_run(
            [candidate()],
            PlanningSettings(excluded=frozenset({"update.thing"})),
            now=NOW,
        )
        self.assertEqual(plan.install, ())
        self.assertEqual([s.reason for s in plan.skipped], ["excluded"])

    def test_snoozed_in_the_future_is_held(self):
        plan = plan_run(
            [candidate()],
            PlanningSettings(),
            now=NOW,
            snoozed_until={"update.thing": NOW + timedelta(days=1)},
        )
        self.assertEqual([s.reason for s in plan.skipped], ["snoozed"])
        self.assertEqual(plan.expired_snoozes, ())

    def test_expired_snooze_is_reported_not_applied(self):
        """The planner must not mutate; the caller persists the cleanup."""
        snoozed = {"update.thing": NOW - timedelta(days=1)}
        plan = plan_run([candidate()], PlanningSettings(), now=NOW, snoozed_until=snoozed)
        self.assertEqual([c.entity_id for c in plan.install], ["update.thing"])
        self.assertEqual(plan.expired_snoozes, ("update.thing",))
        self.assertIn("update.thing", snoozed)  # untouched

    def test_skipped_version_is_held_only_while_it_matches(self):
        plan = plan_run(
            [candidate(latest_version="1.1.0")],
            PlanningSettings(),
            now=NOW,
            skipped_versions={"update.thing": "1.1.0"},
        )
        self.assertEqual([s.reason for s in plan.skipped], ["version_skipped"])

    def test_newer_version_makes_a_skip_stale(self):
        held = {"update.thing": "1.1.0"}
        plan = plan_run(
            [candidate(latest_version="1.2.0")],
            PlanningSettings(),
            now=NOW,
            skipped_versions=held,
        )
        self.assertEqual([c.entity_id for c in plan.install], ["update.thing"])
        self.assertEqual(plan.stale_skipped_versions, ("update.thing",))
        self.assertIn("update.thing", held)  # untouched

    def test_in_progress(self):
        plan = plan_run([candidate(in_progress=True)], PlanningSettings(), now=NOW)
        self.assertEqual([s.reason for s in plan.skipped], ["in_progress"])

    def test_one_switch_governs_hacs_and_marketplace(self):
        cands = [
            candidate("update.old_hacs", platform="hacs"),
            candidate("update.new_marketplace", platform="marketplace"),
        ]
        plan = plan_run(cands, PlanningSettings(allow_custom_repos=False), now=NOW)
        self.assertEqual(plan.install, ())
        self.assertEqual({s.reason for s in plan.skipped}, {"category_disabled"})

    def test_floating_move_is_skipped_whatever_the_other_settings_say(self):
        plan = plan_run(
            [candidate(installed_version="latest", latest_version="1.2.3")],
            PlanningSettings(include_major=True, skip_beta=False),
            now=NOW,
        )
        self.assertEqual([s.reason for s in plan.skipped], ["floating_version"])

    def test_major_bump_blocked_when_include_major_off(self):
        plan = plan_run(
            [candidate(installed_version="1.0.0", latest_version="2.0.0")],
            PlanningSettings(include_major=False),
            now=NOW,
        )
        self.assertEqual([s.reason for s in plan.skipped], ["major_version"])

    def test_system_updates_ignore_include_major(self):
        """Core 2025.x -> 2026.x must not be held back as a major bump."""
        plan = plan_run(
            [candidate("update.home_assistant_core",
                       installed_version="2025.12.0", latest_version="2026.1.0")],
            PlanningSettings(include_major=False),
            now=NOW,
        )
        self.assertEqual([c.entity_id for c in plan.install], ["update.home_assistant_core"])

    def test_prerelease_blocked_when_skip_beta_on(self):
        plan = plan_run(
            [candidate(latest_version="2.0.0-rc1")],
            PlanningSettings(skip_beta=True),
            now=NOW,
        )
        self.assertEqual([s.reason for s in plan.skipped], ["prerelease"])

    def test_cooldown_holds_a_version_first_seen_today(self):
        plan = plan_run(
            [candidate(latest_version="1.1.0")],
            PlanningSettings(cooldown_days=3),
            now=NOW,
            first_seen={"update.thing": FirstSeen("1.1.0", NOW - timedelta(days=1))},
        )
        self.assertEqual([s.reason for s in plan.skipped], ["cooldown"])
        self.assertIn("available_after", plan.skipped[0].as_dict())

    def test_cooldown_releases_an_old_enough_version(self):
        plan = plan_run(
            [candidate(latest_version="1.1.0")],
            PlanningSettings(cooldown_days=3),
            now=NOW,
            first_seen={"update.thing": FirstSeen("1.1.0", NOW - timedelta(days=4))},
        )
        self.assertEqual(len(plan.install), 1)

    def test_an_unseen_version_starts_its_clock_rather_than_installing(self):
        plan = plan_run(
            [candidate()], PlanningSettings(cooldown_days=1), now=NOW, first_seen={}
        )
        self.assertEqual([s.reason for s in plan.skipped], ["cooldown"])

    def test_first_seen_for_a_different_version_does_not_count(self):
        plan = plan_run(
            [candidate(latest_version="2.0.0")],
            PlanningSettings(cooldown_days=2),
            now=NOW,
            first_seen={"update.thing": FirstSeen("1.1.0", NOW - timedelta(days=10))},
        )
        self.assertEqual([s.reason for s in plan.skipped], ["cooldown"])

    def test_reason_precedence_is_stable(self):
        """Excluded wins over snoozed, which wins over in_progress."""
        c = candidate(in_progress=True)
        plan = plan_run(
            [c],
            PlanningSettings(excluded=frozenset({c.entity_id})),
            now=NOW,
            snoozed_until={c.entity_id: NOW + timedelta(days=1)},
        )
        self.assertEqual([s.reason for s in plan.skipped], ["excluded"])


class TestShapeQueue(unittest.TestCase):
    def test_system_updates_go_last_and_the_rest_sort_by_id(self):
        cands = [
            candidate("update.home_assistant_core"),
            candidate("update.zz_thing"),
            candidate("update.aa_thing"),
        ]
        ordered, dropped = shape_queue(cands, PlanningSettings())
        self.assertEqual(
            [c.entity_id for c in ordered],
            ["update.aa_thing", "update.zz_thing", "update.home_assistant_core"],
        )
        self.assertEqual(dropped, ())

    def test_cap_drops_the_tail_and_records_it(self):
        cands = [candidate("update.a"), candidate("update.b"), candidate("update.c")]
        ordered, dropped = shape_queue(cands, PlanningSettings(max_updates=2))
        self.assertEqual([c.entity_id for c in ordered], ["update.a", "update.b"])
        self.assertEqual([d.entity_id for d in dropped], ["update.c"])
        self.assertEqual(dropped[0].reason, "run_cap")

    def test_zero_means_no_cap(self):
        cands = [candidate("update.{}".format(i)) for i in range(5)]
        ordered, dropped = shape_queue(cands, PlanningSettings(max_updates=0))
        self.assertEqual(len(ordered), 5)
        self.assertEqual(dropped, ())

    def test_ordering_does_not_depend_on_input_order(self):
        a = [candidate("update.b"), candidate("update.a")]
        b = [candidate("update.a"), candidate("update.b")]
        self.assertEqual(
            [c.entity_id for c in shape_queue(a, PlanningSettings())[0]],
            [c.entity_id for c in shape_queue(b, PlanningSettings())[0]],
        )

    def test_the_cap_is_applied_through_plan_run_too(self):
        cands = [candidate("update.a"), candidate("update.b")]
        plan = plan_run(cands, PlanningSettings(max_updates=1), now=NOW)
        self.assertEqual([c.entity_id for c in plan.install], ["update.a"])
        self.assertEqual([s.reason for s in plan.skipped], ["run_cap"])


class TestQuietHours(unittest.TestCase):
    def test_invalid_or_equal_window_is_off(self):
        self.assertIsNone(quiet_window(None, None))
        self.assertIsNone(quiet_window("22:00", "22:00"))
        self.assertIsNone(quiet_window("nope", "08:00"))
        self.assertIsNone(quiet_window("25:00", "08:00"))

    def test_same_day_window(self):
        w = quiet_window("09:00", "17:00")
        self.assertTrue(in_quiet_hours(w, NOW.replace(hour=12)))
        self.assertFalse(in_quiet_hours(w, NOW.replace(hour=8)))
        self.assertFalse(in_quiet_hours(w, NOW.replace(hour=17)))  # end exclusive

    def test_window_crossing_midnight(self):
        w = quiet_window("22:00", "06:00")
        self.assertTrue(in_quiet_hours(w, NOW.replace(hour=23)))
        self.assertTrue(in_quiet_hours(w, NOW.replace(hour=2)))
        self.assertFalse(in_quiet_hours(w, NOW.replace(hour=12)))

    def test_no_window_is_never_quiet(self):
        self.assertFalse(in_quiet_hours(None, NOW))

    def test_text(self):
        self.assertEqual(quiet_hours_text(quiet_window("22:00", "6:30")), "22:00–06:30")


class TestDecision(unittest.TestCase):
    def test_allow_is_truthy_and_block_is_falsey(self):
        self.assertTrue(Decision.allow())
        self.assertFalse(Decision.block("quiet_hours", "Quiet hours are in effect."))

    def test_block_carries_its_reason_out_as_data(self):
        d = Decision.block("blocking_entity", "Someone is home.", entity_id="person.sam")
        self.assertEqual(d.as_dict()["reason"], "blocking_entity")
        self.assertEqual(d.as_dict()["entity_id"], "person.sam")


class TestEnums(unittest.TestCase):
    def test_phases_are_plain_strings_on_disk(self):
        self.assertEqual(RunPhase.VERIFYING, "verifying")
        self.assertEqual(str(RunPhase.DONE), "done")

    def test_outcomes_match_the_1_x_strings(self):
        self.assertEqual(InstallOutcome.SUCCESS, "success")
        self.assertEqual(InstallOutcome.PENDING, "pending")
        self.assertEqual(InstallOutcome.FAILED, "failed")
        self.assertEqual(InstallOutcome.SKIPPED, "skipped")


class TestCooldownReadyAt(unittest.TestCase):
    def test_uses_first_seen_when_the_version_matches(self):
        c = candidate(latest_version="1.1.0")
        seen = FirstSeen("1.1.0", NOW - timedelta(days=2))
        self.assertEqual(cooldown_ready_at(c, seen, 3, NOW), NOW + timedelta(days=1))

    def test_falls_back_to_now_when_unseen(self):
        c = candidate(latest_version="1.1.0")
        self.assertEqual(cooldown_ready_at(c, None, 2, NOW), NOW + timedelta(days=2))


if __name__ == "__main__":
    unittest.main()
