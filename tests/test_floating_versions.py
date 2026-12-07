"""Updates to or from latest/dev/beta/stable are left for the user (core 2026.11+)."""
import unittest
from unittest.mock import MagicMock

from custom_components.ha_auto_updater.const import CONF_INCLUDE_MAJOR, CONF_SKIP_BETA
from custom_components.ha_auto_updater.coordinator import AutoUpdaterCoordinator

from tests.test_features_140 import _entity, _make_coord


class TestFloatingVersions(unittest.TestCase):
    def _classify(self, installed, latest, options=None):
        coord, hass = _make_coord(options)
        e = _entity("update.a", title="A", installed_version=installed, latest_version=latest)
        hass.states.async_all.return_value = [e]
        coord._get_update_source = MagicMock(return_value="App")
        return coord._classify_updates()

    def test_floating_installed_to_pinned_is_skipped_even_with_major_allowed(self):
        # core#189613: installed "latest" -> "1.1.0" is now reported as an update.
        for installed in ("latest", "dev", "beta", "stable"):
            available, skipped = self._classify(installed, "1.1.0", {CONF_INCLUDE_MAJOR: True})
            self.assertEqual(available, [], installed)
            self.assertEqual(skipped[0]["reason"], "floating_version", installed)

    def test_pinned_to_floating_is_skipped_even_with_skip_beta_off(self):
        for latest in ("latest", "dev", "beta", "stable"):
            available, skipped = self._classify("1.1.0", latest, {CONF_SKIP_BETA: False})
            self.assertEqual(available, [], latest)
            self.assertEqual(skipped[0]["reason"], "floating_version", latest)

    def test_case_and_whitespace_are_ignored(self):
        self.assertTrue(AutoUpdaterCoordinator._is_floating_move(
            {"installed_version": " Latest ", "latest_version": "1.0"}))

    def test_normal_versions_still_install(self):
        available, skipped = self._classify("1.0.0", "1.1.0")
        self.assertEqual(len(available), 1)
        self.assertEqual(skipped, [])

    def test_missing_versions_are_not_floating(self):
        self.assertFalse(AutoUpdaterCoordinator._is_floating_move({}))
        self.assertFalse(AutoUpdaterCoordinator._is_floating_move(
            {"installed_version": None, "latest_version": "?"}))
