"""Home Assistant 2026.11: HACS became the built-in Marketplace.

Migration re-platformed every update entity from `hacs` to `marketplace` and
kept the entity ids, so an install that used to be classified as HACS now
arrives under a name this integration had never heard of. It also put a risk
notice in front of every install, which automations trip over because they run
without a user.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.ha_auto_updater import classify as classify_mod
from custom_components.ha_auto_updater.const import (
    CONF_UPDATE_HACS,
    ISSUE_MARKETPLACE_WARNING,
)
from custom_components.ha_auto_updater.util import describe_error
from tests.test_run_bookkeeping import _make_coord, _state


class _TranslatedError(Exception):
    """Stands in for a HomeAssistantError raised with a translation key only."""

    def __init__(self, translation_key, placeholders=None):
        super().__init__()
        self.translation_key = translation_key
        self.translation_placeholders = placeholders


def _registry(platform):
    registry = MagicMock()
    reg_entry = MagicMock()
    reg_entry.platform = platform
    registry.async_get.return_value = reg_entry
    return registry


class TestSourceDetection(unittest.TestCase):

    def _source_for(self, platform):
        coord, hass = _make_coord()
        hass.states.get.return_value = _state("on", device_class=None)
        with patch.object(classify_mod.er, "async_get", return_value=_registry(platform)):
            return coord._get_update_source("update.alexa_media_player_update")

    def test_marketplace_is_its_own_source(self):
        self.assertEqual(self._source_for("marketplace"), "Marketplace")

    def test_hacs_still_recognised_below_2026_11(self):
        self.assertEqual(self._source_for("hacs"), "HACS")

    def test_marketplace_is_not_lumped_in_with_custom(self):
        # "Custom" is the bucket with no category switch, which is how a
        # re-platformed entity would have slipped past a disabled toggle.
        self.assertNotEqual(self._source_for("marketplace"), "Custom")


class TestOneSwitchCoversBoth(unittest.TestCase):

    def _classify(self, platform, hacs_enabled):
        coord, hass = _make_coord({CONF_UPDATE_HACS: hacs_enabled})
        entity = _state(
            "on", friendly_name="Alexa Media Player",
            installed_version="4.13.5", latest_version="4.14.0",
        )
        entity.entity_id = "update.alexa_media_player_update"
        hass.states.async_all.return_value = [entity]
        hass.states.get.return_value = entity
        with patch.object(classify_mod.er, "async_get", return_value=_registry(platform)):
            return coord._classify_updates()

    def test_marketplace_update_is_skipped_when_the_switch_is_off(self):
        available, skipped = self._classify("marketplace", False)
        self.assertEqual(available, [])
        self.assertEqual(skipped[0]["reason"], "category_disabled")

    def test_marketplace_update_installs_when_the_switch_is_on(self):
        available, skipped = self._classify("marketplace", True)
        self.assertEqual(len(available), 1)
        self.assertEqual(skipped, [])

    def test_hacs_update_is_skipped_by_the_same_switch(self):
        available, skipped = self._classify("hacs", False)
        self.assertEqual(available, [])
        self.assertEqual(skipped[0]["reason"], "category_disabled")

    def test_the_skip_names_the_source_the_user_sees(self):
        _, skipped = self._classify("marketplace", False)
        self.assertIn("Marketplace", skipped[0]["detail"])


class TestRestartDetection(unittest.TestCase):

    def _needs_restart(self, platform):
        coord, hass = _make_coord()
        hass.states.get.return_value = _state("on", device_class=None)
        with patch.object(classify_mod.er, "async_get", return_value=_registry(platform)):
            return coord._needs_restart("update.alexa_media_player_update", {})

    def test_marketplace_update_needs_a_restart(self):
        self.assertTrue(self._needs_restart("marketplace"))

    def test_hacs_update_still_needs_a_restart(self):
        self.assertTrue(self._needs_restart("hacs"))

    def test_addon_does_not(self):
        self.assertFalse(self._needs_restart("hassio"))


class TestAlreadyInstalled(unittest.TestCase):

    def test_version_match_counts_as_installed(self):
        coord, hass = _make_coord()
        hass.states.get.return_value = _state("off", installed_version="4.14.0")
        self.assertTrue(coord._already_installed("update.x", "4.14.0"))

    def test_entity_off_counts_as_installed(self):
        coord, hass = _make_coord()
        hass.states.get.return_value = _state("off", installed_version="?")
        self.assertTrue(coord._already_installed("update.x", "4.14.0"))

    def test_still_on_the_old_version_does_not(self):
        coord, hass = _make_coord()
        hass.states.get.return_value = _state("on", installed_version="4.13.5")
        self.assertFalse(coord._already_installed("update.x", "4.14.0"))

    def test_an_install_in_flight_is_not_a_finished_one(self):
        coord, hass = _make_coord()
        hass.states.get.return_value = _state(
            "on", installed_version="4.14.0", in_progress=True
        )
        self.assertFalse(coord._already_installed("update.x", "4.14.0"))

    def test_missing_entity_does_not(self):
        coord, hass = _make_coord()
        hass.states.get.return_value = None
        self.assertFalse(coord._already_installed("update.x", "4.14.0"))


class TestInstallOutcomes(unittest.TestCase):

    def test_version_already_installed_is_a_success_not_a_failure(self):
        # The Marketplace refuses to reinstall. Before this, a call that timed
        # out and then succeeded was reported as a failure on the retry.
        coord, hass = _make_coord()
        hass.services.async_call = AsyncMock(
            side_effect=_TranslatedError("version_already_installed")
        )
        hass.states.get.return_value = _state("off", installed_version="4.14.0")
        outcome, error = asyncio.run(
            coord._install_with_retry("update.x", "Alexa Media Player", "4.14.0", False, 0)
        )
        self.assertEqual(outcome, "success")
        self.assertIsNone(error)
        self.assertEqual(hass.services.async_call.await_count, 1)

    def test_unaccepted_warning_fails_without_retrying(self):
        coord, hass = _make_coord()
        hass.services.async_call = AsyncMock(
            side_effect=_TranslatedError("warning_not_accepted")
        )
        hass.states.get.return_value = _state("on", installed_version="4.13.5")
        coord._raise_issue = MagicMock()
        outcome, error = asyncio.run(
            coord._install_with_retry("update.x", "Alexa Media Player", "4.14.0", False, 0)
        )
        self.assertEqual(outcome, "failed")
        self.assertIn("Marketplace", error)
        # Retrying cannot help: nobody accepts a notice between two attempts.
        self.assertEqual(hass.services.async_call.await_count, 1)

    def test_unaccepted_warning_raises_a_repair(self):
        coord, hass = _make_coord()
        hass.services.async_call = AsyncMock(
            side_effect=_TranslatedError("warning_not_accepted")
        )
        hass.states.get.return_value = _state("on", installed_version="4.13.5")
        coord._raise_issue = MagicMock()
        asyncio.run(
            coord._install_with_retry("update.x", "Alexa Media Player", "4.14.0", False, 0)
        )
        coord._raise_issue.assert_called_once()
        self.assertEqual(coord._raise_issue.call_args.args[0], ISSUE_MARKETPLACE_WARNING)

    def test_a_successful_install_clears_the_repair(self):
        coord, hass = _make_coord()
        hass.services.async_call = AsyncMock()
        coord._clear_issue = MagicMock()
        outcome, _ = asyncio.run(
            coord._install_with_retry("update.x", "Alexa Media Player", "4.14.0", False, 0)
        )
        self.assertEqual(outcome, "success")
        coord._clear_issue.assert_called_once_with(ISSUE_MARKETPLACE_WARNING)

    def test_an_ordinary_failure_still_retries(self):
        coord, hass = _make_coord()
        hass.services.async_call = AsyncMock(side_effect=RuntimeError("Could not download"))
        hass.states.get.return_value = _state("on", in_progress=False, installed_version="4.13.5")
        outcome, error = asyncio.run(
            coord._install_with_retry("update.x", "Alexa Media Player", "4.14.0", False, 0)
        )
        self.assertEqual(outcome, "failed")
        self.assertEqual(error, "Could not download")
        self.assertEqual(hass.services.async_call.await_count, 2)


class TestDescribeTranslatedErrors(unittest.TestCase):

    def test_warning_not_accepted_tells_the_user_what_to_do(self):
        text = describe_error(_TranslatedError("warning_not_accepted"))
        self.assertIn("Marketplace", text)
        self.assertIn("accept", text)

    def test_rate_limit_is_named(self):
        self.assertIn("rate-limited", describe_error(_TranslatedError("github_rate_limited")))

    def test_install_failed_uses_the_underlying_error(self):
        text = describe_error(
            _TranslatedError("install_failed", {"error": "status code 504", "repository": "a/b"})
        )
        self.assertEqual(text, "status code 504")

    def test_unknown_key_is_still_readable(self):
        self.assertEqual(describe_error(_TranslatedError("some_new_key")), "some new key")

    def test_a_translated_error_never_renders_as_a_class_name(self):
        # HomeAssistantError raised with only a translation key has an empty
        # str(), which used to surface as the bare exception class.
        for key in ("warning_not_accepted", "version_already_installed", "some_new_key"):
            self.assertNotIn("Error", describe_error(_TranslatedError(key)))


if __name__ == "__main__":
    unittest.main()
