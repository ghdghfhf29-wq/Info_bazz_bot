import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from docx import Document
from openpyxl import Workbook, load_workbook
from tenderbot.core import now, price_floor, discount, evaluate, matches, parse_time
from tenderbot.store import Store
from tenderbot.documents import Vault, fill_form, within, extract
from tenderbot.workflow import set_price, approve_price, save_requirements, requirements_for, win_chance, market_range


class TestCore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "db.sqlite")
        self.vault = Vault(self.store, self.root / "vault")
        self.card = {"procedure": "123", "lot": "1", "title": "Обследование зданий",
                     "url": "https://example.org/123", "price": "1000", "vat": "с НДС",
                     "deadline": (now() + timedelta(days=5)).isoformat()}

    def tearDown(self):
        self.tmp.cleanup()

    def test_price(self):
        costs = {"работы": 700, "логистика": 50, "финансирование": 20, "накладные": 80}
        self.assertEqual(price_floor(costs, ".15")["floor"], "1000.00")
        self.assertEqual(discount(1200, 1000), "16.67")
        self.assertIn("missing", price_floor({}, ".2"))
        with self.assertRaises(ValueError):
            price_floor(costs, 1)

    def test_versions_and_duplicates(self):
        tid, changed = self.store.ingest("eis", self.card)
        self.assertTrue(changed)
        self.assertFalse(self.store.ingest("eis", self.card)[1])
        self.store.ingest("eis", dict(self.card, deadline=(now()+timedelta(days=6)).isoformat()))
        self.assertEqual(self.store.tender(tid)["version"], 2)
        self.assertEqual(len(self.store.events(1)), 2)

    def test_cross_source(self):
        a, _ = self.store.ingest("eis", dict(self.card, verified_common_id="123:1"))
        b, _ = self.store.ingest("rts", dict(self.card, verified_common_id="123:1"))
        self.assertEqual(a, b)
        self.assertEqual(len(self.store.tender(a)["data"]["source_records"]), 2)
        c, _ = self.store.ingest("other", self.card)
        self.assertNotEqual(a, c)

    def test_rules(self):
        self.assertTrue(matches(self.card, {"keywords": ["зданий"]}))
        self.assertFalse(matches(self.card, {"regions": ["Москва"]}))
        self.assertTrue(evaluate([{"mandatory": True, "status": "есть несоответствие",
                                   "source": "ТЗ п.1", "evidence": "Документ"}])["blocked"])
        self.assertEqual(win_chance([], 0)["level"], "мало данных")
        self.assertEqual(market_range([], "test")["label"], "мало данных")
        with self.assertRaises(ValueError):
            parse_time("2026-12-01T12:00")

    def test_forms(self):
        src = self.vault.root / "form.docx"
        doc = Document()
        p = doc.add_paragraph()
        p.add_run("Компания {{na")
        p.add_run("me}} и {{missing}}")
        doc.save(src)
        out = self.root / "out.docx"
        self.assertEqual(fill_form(src, out, {"name": "ООО Тест"}), ["missing"])
        self.assertIn("Компания ООО Тест", Document(out).paragraphs[0].text)
        self.assertTrue(extract(out))
        wb = Workbook()
        wb.active["A1"] = "{{price}}"
        wb.save(self.vault.root / "form.xlsx")
        self.assertEqual(fill_form(self.vault.root / "form.xlsx", self.root / "out.xlsx", {"price": "100"}), [])
        wb = load_workbook(self.root / "out.xlsx")
        self.assertEqual(wb.active["A1"].value, "100")
        wb.close()

    def test_package_and_invalidation(self):
        tid, _ = self.store.ingest("eis", self.card)
        criteria = [{"text": "Опыт", "mandatory": True, "status": "подтверждено",
                     "source": "ТЗ п. 1", "evidence": "Договор 1"}]
        self.store.set_evaluation(tid, criteria, 1)
        save_requirements(self.store, tid, criteria, 1)
        costs = {"работы": 600, "логистика": 50, "финансирование": 0, "накладные": 50}
        set_price(self.store, tid, costs, .1, 900, 1, "с НДС", "с НДС")
        approve_price(self.store, tid, 2)
        doc = Document()
        doc.add_paragraph("Цена {{price}}")
        (self.vault.root / "forms").mkdir()
        (self.vault.root / "incoming").mkdir()
        doc.save(self.vault.root / "forms/form.docx")
        (self.vault.root / "incoming/notice.txt").write_text("Извещение", encoding="utf-8")
        pack = self.vault.package(tid, 1, ["forms/form.docx"], {}, [], requirements_for(self.store, tid), ["incoming/notice.txt"])
        self.assertFalse(pack["missing"])
        self.store.transition(tid, "Комплект готов", 2)
        self.store.ingest("eis", dict(self.card, title="Новая редакция"))
        self.assertIsNone(self.store.tender(tid)["price"])
        with self.assertRaises(ValueError):
            self.store.transition(tid, "Комплект готов", 2)
        with self.assertRaises(ValueError):
            approve_price(self.store, tid, 2)

    def test_expired_and_missing(self):
        tid, _ = self.store.ingest("eis", self.card)
        set_price(self.store, tid, {"работы": 10, "логистика": 0, "финансирование": 0, "накладные": 0}, 0, 20, 1, "с НДС", "с НДС")
        approve_price(self.store, tid, 1)
        (self.vault.root / "license.txt").write_text("test")
        docid = self.vault.register({"name": "Лицензия", "kind": "Допуск", "entity": "ООО", "scope": "общее", "path": "license.txt", "expires": "2000-01-01", "version": "1"})
        result = self.vault.package(tid, 1, [], {}, [docid], [])
        self.assertTrue(result["missing"])
        with self.assertRaises(ValueError):
            within(self.vault.root, "../../outside")

    def test_access_state(self):
        tid, _ = self.store.ingest("eis", self.card)
        with self.assertRaises(ValueError):
            self.store.transition(tid, "Подано", 1)
        with self.assertRaises(ValueError):
            self.store.transition(tid, "Пропущен", 1)
        event = self.store.events(1)[0]
        self.store.delivered(event["id"], 1)
        self.assertFalse(self.store.events(1))
        self.assertTrue(self.store.events(2))


if __name__ == "__main__":
    unittest.main()
