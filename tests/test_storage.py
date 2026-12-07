"""JsonStore: the one place state files are read and written.

Seven pieces of state go through this, so a bug here is a bug in all of them.
These tests use a real temp directory and run the executor jobs for real —
mocking the filesystem would skip exactly the behaviour worth checking.
"""
import asyncio
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

from custom_components.ha_auto_updater.storage import JsonStore


class _Config:
    def __init__(self, root):
        self._root = root

    def path(self, name):
        return os.path.join(self._root, name)


class _Hass:
    """Enough of HomeAssistant for JsonStore: a config dir and a real executor."""

    def __init__(self, root):
        self.config = _Config(root)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class StoreTestCase(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.store = JsonStore(_Hass(self.root), "state.json", "test state")

    @property
    def path(self):
        return os.path.join(self.root, "state.json")

    def write_raw(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)


class TestLoad(StoreTestCase):

    def test_missing_file_gives_the_default(self):
        self.assertEqual(asyncio.run(self.store.load({"a": 1})), {"a": 1})

    def test_reads_what_was_written(self):
        asyncio.run(self.store.save({"entity": "update.x", "n": 3}))
        self.assertEqual(asyncio.run(self.store.load({})), {"entity": "update.x", "n": 3})

    def test_corrupt_file_gives_the_default_instead_of_raising(self):
        # A half-written file must not stop the integration loading.
        self.write_raw("{not json")
        self.assertEqual(asyncio.run(self.store.load([])), [])

    def test_empty_file_gives_the_default(self):
        self.write_raw("")
        self.assertEqual(asyncio.run(self.store.load({})), {})

    def test_unreadable_path_gives_the_default(self):
        os.mkdir(os.path.join(self.root, "dir.json"))
        store = JsonStore(_Hass(self.root), "dir.json", "test state")
        self.assertEqual(asyncio.run(store.load({"fallback": True})), {"fallback": True})


class TestSave(StoreTestCase):

    def test_round_trips_a_list(self):
        entries = [{"timestamp": "2026-11-09T02:00:00+00:00", "total_failed": 1}]
        self.assertTrue(asyncio.run(self.store.save(entries)))
        self.assertEqual(asyncio.run(self.store.load([])), entries)

    def test_leaves_no_temp_file_behind(self):
        asyncio.run(self.store.save({"a": 1}))
        self.assertEqual(os.listdir(self.root), ["state.json"])

    def test_replaces_rather_than_appends(self):
        asyncio.run(self.store.save({"first": True}))
        asyncio.run(self.store.save({"second": True}))
        self.assertEqual(asyncio.run(self.store.load({})), {"second": True})

    def test_a_stray_datetime_does_not_cost_the_file(self):
        when = datetime(2026, 11, 9, 2, 0, tzinfo=timezone.utc)
        self.assertTrue(asyncio.run(self.store.save({"when": when})))
        self.assertEqual(asyncio.run(self.store.load({}))["when"], str(when))

    def test_indent_none_writes_compact_json(self):
        asyncio.run(self.store.save({"a": 1, "b": 2}, indent=None))
        with open(self.path, encoding="utf-8") as f:
            self.assertNotIn("\n", f.read())

    def test_default_output_is_indented(self):
        asyncio.run(self.store.save({"a": 1}))
        with open(self.path, encoding="utf-8") as f:
            self.assertIn("\n", f.read())

    def test_reports_failure_when_the_directory_is_gone(self):
        store = JsonStore(_Hass(os.path.join(self.root, "nope")), "state.json", "test state")
        self.assertFalse(asyncio.run(store.save({"a": 1})))


class TestRemove(StoreTestCase):

    def test_deletes_the_file(self):
        asyncio.run(self.store.save({"a": 1}))
        asyncio.run(self.store.remove())
        self.assertFalse(os.path.exists(self.path))

    def test_is_quiet_when_there_is_nothing_to_delete(self):
        asyncio.run(self.store.remove())
        self.assertFalse(os.path.exists(self.path))

    def test_load_after_remove_gives_the_default(self):
        asyncio.run(self.store.save({"a": 1}))
        asyncio.run(self.store.remove())
        self.assertEqual(asyncio.run(self.store.load({"fresh": True})), {"fresh": True})


class TestPath(StoreTestCase):

    def test_path_is_resolved_late(self):
        # The coordinator builds its stores in __init__, before HA has
        # necessarily settled on a config dir.
        hass = _Hass(self.root)
        store = JsonStore(hass, "state.json", "test state")
        hass.config = _Config(os.path.join(self.root, "moved"))
        self.assertTrue(store.path.endswith(os.path.join("moved", "state.json")))

    def test_writes_valid_json_on_disk(self):
        asyncio.run(self.store.save({"a": [1, 2]}))
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"a": [1, 2]})


if __name__ == "__main__":
    unittest.main()
