import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
from docx import Document
from tenderbot.store import Store
from tenderbot.documents import Vault
from tenderbot.workflow import set_price, approve_price, save_requirements, historical_chance
from tenderbot.sources import fetch_mapped, check_source, mapped, read_eis_xml


class ExtendedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "db.sqlite")
        self.vault = Vault(self.store, self.root / "vault")
        self.card = {"procedure": "1", "title": "Обследование", "url": "https://example.org/1",
                     "price": "1000", "vat": "с НДС"}
        self.tid, _ = self.store.ingest("test", self.card)
        self.criteria = [{"text": "Опыт", "mandatory": True, "status": "подтверждено",
                          "source": "ТЗ п. 1", "evidence": "Договор 1"}]

    def tearDown(self):
        self.tmp.cleanup()

    def test_snapshot_and_permissions(self):
        file = self.vault.root / "license.txt"
        file.write_text("first")
        ident = self.vault.register({"name": "Допуск", "kind": "Допуск", "entity": "ООО",
            "scope": "общее", "version": "1", "path": "license.txt",
            "indefinite": True, "allowed_roles": ["specialist"], "allowed_users": [10]})
        file.write_text("second")
        self.assertEqual(self.vault.snapshot(ident).read_text(), "first")
        self.assertTrue(self.vault.can_access(ident, 10, "viewer"))
        self.assertFalse(self.vault.can_access(ident, 11, "viewer"))

    def test_package_change_detection(self):
        self.store.set_evaluation(self.tid, self.criteria, 1)
        save_requirements(self.store, self.tid, self.criteria, 1)
        costs = {"работы": 500, "логистика": 10, "финансирование": 0, "накладные": 40}
        set_price(self.store, self.tid, costs, .1, 800, 1, "с НДС", "с НДС")
        approve_price(self.store, self.tid, 2)
        d = Document()
        d.add_paragraph("Цена {{price}}")
        (self.vault.root / "forms").mkdir()
        (self.vault.root / "incoming").mkdir()
        d.save(self.vault.root / "forms/form.docx")
        (self.vault.root / "incoming/notice.txt").write_text("Исходник")
        spec = {"forms": ["form.docx"]}
        self.vault.package(self.tid, 1, ["forms/form.docx"], {}, [], self.criteria,
                           ["incoming/notice.txt"], request_spec=spec)
        with self.assertRaises(ValueError):
            self.vault.approve_package(self.tid, 2, {"forms": []})
        (self.vault.root / "incoming/notice.txt").write_text("Изменённый исходник")
        with self.assertRaises(ValueError):
            self.vault.approve_package(self.tid, 2, spec)

    def test_price_vat(self):
        costs = {"работы": 100, "логистика": 0, "финансирование": 0, "накладные": 0}
        result = set_price(self.store, self.tid, costs, 0, 200, 1, "без НДС", "с НДС")
        self.assertIsNone(result["discount"])
        with self.assertRaises(ValueError):
            approve_price(self.store, self.tid, 2)

    def test_history_rules(self):
        rows = [{"source": "eis", "procedure": str(i), "url": f"https://example.org/{i}",
                 "comparable_key": "test", "vat_basis": "с НДС", "winner_price": 100,
                 "outcome": "подано", "participants": 3, "admission": True} for i in range(3)]
        self.store.save_history(rows, 1)
        self.store.save_history(rows, 1)
        self.assertEqual(len(self.store.history()), 3)
        result = historical_chance(self.criteria, self.store.history(), "test", 105, "с НДС")
        self.assertEqual(result["level"], "средние")
        self.assertEqual(historical_chance(self.criteria, rows, "other", 100, "с НДС")["level"], "мало данных")

    def test_xml_and_mapping(self):
        (self.root / "sample.xml").write_text("<items><item><id>1</id><title>Тест</title></item></items>")
        with patch.dict(os.environ, {"XML_DIR": str(self.root)}):
            rows = read_eis_xml({"directory_env": "XML_DIR", "record_path": "./item",
                                 "field_map": {"procedure": "id", "title": "title"}})
        self.assertEqual(rows[0]["procedure"], "1")
        self.assertEqual(mapped({"a": [{"b": 4}]}, {"price": "a.0.b"}), {"price": 4})

    def test_mapped_pagination(self):
        def response(request):
            cursor = request.url.params.get("cursor")
            return httpx.Response(200, json={"items": [{"id": "2" if cursor else "1"}],
                                            "next": None if cursor else "page2"})
        client = httpx.AsyncClient
        def make_client(**kwargs):
            return client(transport=httpx.MockTransport(response), **kwargs)
        with patch.dict(os.environ, {"FEED": "https://example.org/feed"}), patch(
            "tenderbot.sources.httpx.AsyncClient", side_effect=make_client):
            rows = asyncio.run(fetch_mapped({"url_env": "FEED", "list_path": "items",
                                             "next_cursor_path": "next", "field_map": {"procedure": "id"}}))
        self.assertEqual([r["procedure"] for r in rows], ["1", "2"])

    def test_source_failure(self):
        async def fail(_):
            raise ValueError("secret should not be logged")
        with patch("tenderbot.sources.collect", side_effect=fail):
            ok = asyncio.run(check_source(self.store, "test", {"enabled": True}))
        self.assertFalse(ok)
        self.assertEqual(self.store.health_rows()[0]["error"], "ValueError")


if __name__ == "__main__":
    unittest.main()
