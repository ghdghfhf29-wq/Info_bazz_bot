import tempfile
import unittest
from pathlib import Path

from tenderbot.store import Store


class ClearParsedTendersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "bot.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_clear_removes_live_data_and_preserves_demo_and_settings(self):
        demo_id, _ = self.store.ingest("demo", {
            "procedure": "DEMO-1", "lot": "1", "title": "Демо-карточка",
            "url": "https://example.org/demo/1", "demo": True,
        })
        live_id, _ = self.store.ingest("bidzaar", {
            "procedure": "LIVE-1", "lot": "1", "title": "Настоящая закупка",
            "url": "https://example.org/live/1",
        })
        self.store.set_setting("source_cursor:bidzaar", "2026-12-22T17:00:00")
        self.store.set_setting("config:filters", {"keywords": ["геология"]})
        self.store.save_history([
            {"source": "Bidzaar", "procedure": "H-1", "url": "https://example.org/history/1"},
            {"source": "Демо-история", "procedure": "H-D1", "url": "https://example.org/demo/history/1"},
        ], 1)

        result = self.store.clear_parsed_tenders()

        self.assertEqual(result, {"tenders": 1, "demo": 1, "history": 1})
        self.assertEqual([row["id"] for row in self.store.list_tenders(20)], [demo_id])
        with self.assertRaises(ValueError):
            self.store.tender(live_id)
        self.assertTrue(self.store.tender(demo_id)["data"]["demo"])
        self.assertEqual(self.store.setting("source_cursor:bidzaar"), "2026-12-22T17:00:00")
        self.assertEqual(self.store.setting("config:filters"), {"keywords": ["геология"]})
        self.assertEqual(len(self.store.history()), 1)
        self.assertEqual(self.store.history()[0]["source"], "Демо-история")


if __name__ == "__main__":
    unittest.main()
