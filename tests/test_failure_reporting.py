"""How a failed update is named and explained.

Covers the two defects behind a notification that read
"Failed to update (1): update.alexa_media_player_update — Check logs for
details.": the entity id standing in for a name, and the install error being
logged but never kept.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.ha_auto_updater import coordinator as coord_mod
from custom_components.ha_auto_updater import notifications as notifications_mod
from custom_components.ha_auto_updater.config_flow import _update_entity_map
from custom_components.ha_auto_updater.util import describe_error, entity_title
from tests.test_run_bookkeeping import _make_coord, _state


def _entity(entity_id, **attrs):
    st = MagicMock()
    st.entity_id = entity_id
    st.state = "on"
    st.attributes = attrs
    return st


class TestEntityTitle(unittest.TestCase):

    def test_title_attribute_wins(self):
        st = _entity("update.ssh", title="Terminal & SSH", friendly_name="SSH Update")
        self.assertEqual(entity_title(st), "Terminal & SSH")

    def test_falls_back_to_friendly_name(self):
        # HACS update entities never set `title` — before this, every HACS
        # update showed up as a raw entity id.
        st = _entity("update.alexa_media_player_update", friendly_name="Alexa Media Player")
        self.assertEqual(entity_title(st), "Alexa Media Player")

    def test_falls_back_to_entity_id_when_unnamed(self):
        self.assertEqual(entity_title(_entity("update.mystery")), "update.mystery")

    def test_blank_title_does_not_win(self):
        st = _entity("update.thing", title="", friendly_name="Thing")
        self.assertEqual(entity_title(st), "Thing")

    def test_exclusion_picker_uses_the_same_name(self):
        hass = MagicMock()
        hass.states.async_all.return_value = [
            _entity("update.alexa_media_player_update", friendly_name="Alexa Media Player"),
        ]
        self.assertEqual(
            _update_entity_map(hass),
            {"update.alexa_media_player_update": "Alexa Media Player"},
        )


class TestDescribeError(unittest.TestCase):

    def test_uses_the_message(self):
        self.assertEqual(describe_error(RuntimeError("Could not download repository")),
                         "Could not download repository")

    def test_names_the_class_when_there_is_no_message(self):
        self.assertEqual(describe_error(ValueError()), "ValueError")

    def test_timeout_reads_as_a_timeout(self):
        self.assertEqual(describe_error(TimeoutError()), "timed out")

    def test_collapses_whitespace_and_trims(self):
        self.assertEqual(describe_error(RuntimeError("a\n  b")), "a b")
        self.assertEqual(len(describe_error(RuntimeError("x" * 500))), 200)


class TestInstallErrorIsKept(unittest.TestCase):

    def test_retry_returns_the_reason(self):
        coord, hass = _make_coord()
        hass.services.async_call = AsyncMock(side_effect=RuntimeError("Could not download"))
        hass.states.get.return_value = _state("on", in_progress=False, installed_version="1.0")
        outcome, error = asyncio.run(
            coord._install_with_retry("update.hacs_thing", "Thing", "1.1", False, 0)
        )
        self.assertEqual(outcome, "failed")
        self.assertEqual(error, "Could not download")

    def test_reason_reaches_history(self):
        coord, _ = _make_coord()
        entry = coord._build_history_entry(
            coord_mod.dt_util.now(),
            [],
            [{"entity_id": "update.hacs_thing", "title": "Thing",
              "from": "1.0", "to": "1.1", "error": "Could not download"}],
            0,
        )
        self.assertEqual(entry["failed_entities"][0]["error"], "Could not download")


class TestFailureNotification(unittest.TestCase):

    def _message(self, coord):
        with patch.object(notifications_mod, "async_create") as create:
            coord._send_failure_notification(self.items, self.escalated)
        return create.call_args.args[1]

    def setUp(self):
        self.escalated = []
        self.items = [{
            "entity_id": "update.alexa_media_player_update", "title": "Alexa Media Player",
            "from": "4.13.5", "to": "4.14.0", "error": "Could not download repository",
        }]

    def test_shows_name_versions_and_reason(self):
        coord, _ = _make_coord()
        message = self._message(coord)
        self.assertIn("Alexa Media Player (4.13.5 → 4.14.0)", message)
        self.assertIn("Could not download repository", message)

    def test_drops_check_the_logs_once_it_can_explain_itself(self):
        coord, _ = _make_coord()
        self.assertNotIn("Check logs", self._message(coord))

    def test_still_points_at_the_logs_when_there_is_no_reason(self):
        coord, _ = _make_coord()
        self.items[0].pop("error")
        self.assertIn("Check logs for details.", self._message(coord))

    def test_versions_omitted_when_unknown(self):
        coord, _ = _make_coord()
        self.items[0].update({"from": "?", "to": "?"})
        self.assertIn("- Alexa Media Player — Could not download repository", self._message(coord))

    def test_repeat_offender_is_still_flagged(self):
        coord, _ = _make_coord()
        self.escalated = ["Alexa Media Player"]
        message = self._message(coord)
        self.assertIn("repeatedly failing", message)
        self.assertIn("Could not download repository", message)


if __name__ == "__main__":
    unittest.main()
