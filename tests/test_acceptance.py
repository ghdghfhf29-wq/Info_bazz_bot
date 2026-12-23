import asyncio
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from docx import Document
from openpyxl import Workbook, load_workbook

from tenderbot.backup import create_backup, daily_backup, verify_restore
from tenderbot.documents import fill_form
from tenderbot.store import Store
from tenderbot.bot import Service
from tenderbot.demo_telegram import prepare_directory


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_clear_does_not_reuse_tender_ids(self):
        store = Store(self.root / "bot.sqlite")
        card = {"procedure": "1", "title": "Закупка", "url": "https://example.org/1"}
        first, _ = store.ingest("live", card)
        store.clear_parsed_tenders()
        second, _ = Store(self.root / "bot.sqlite").ingest("live", {**card, "procedure": "2"})
        self.assertGreater(second, first)

    def test_backup_restoration_and_daily_rotation(self):
        store = Store(self.root / "bot.sqlite")
        store.ingest("live", {"procedure": "1", "title": "Закупка", "url": "https://example.org/1"})
        copy = daily_backup(store.path)
        self.assertEqual(copy, daily_backup(store.path))
        self.assertEqual(verify_restore(copy), 1)
        self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            create_backup(store.path, copy)

    def test_existing_card_changes_are_not_filtered_out(self):
        from tenderbot.sources import check_source
        store = Store(self.root / "bot.sqlite")
        card = {"procedure": "1", "title": "Геология", "url": "https://example.org/1",
                "last_modified": "2026-12-23T12:00:00Z"}
        tid, _ = store.ingest("bidzaar", card)
        changed = {**card, "title": "Отменённая процедура", "status": "Отменён",
                   "last_modified": "2026-12-23T12:01:00Z"}
        with patch("tenderbot.sources.collect", new=AsyncMock(return_value=[changed])):
            self.assertTrue(asyncio.run(check_source(store, "bidzaar",
                {"enabled": True, "kind": "bidzaar_supplier"}, filters={"keywords": ["геология"]})))
        self.assertEqual(store.tender(tid)["version"], 2)
        with store.db() as db:
            self.assertIsNotNone(db.execute("SELECT id FROM events WHERE kind='Отмена'").fetchone())

    def test_real_form_field_mapping(self):
        doc = Document()
        doc.add_paragraph("Наименование")
        doc.add_table(rows=1, cols=1)
        src = self.root / "form.docx"
        doc.save(src)
        dest = self.root / "filled.docx"
        missing = fill_form(src, dest, {"company": "ООО Пример", "inn": "123"},
                            {"paragraph:1": "company", "table:1:1:1": "inn"})
        self.assertEqual(missing, [])
        self.assertEqual(Document(dest).paragraphs[0].text, "ООО Пример")
        self.assertEqual(Document(dest).tables[0].cell(0, 0).text, "123")
        wb = Workbook()
        src = self.root / "form.xlsx"
        wb.save(src)
        dest = self.root / "filled.xlsx"
        self.assertEqual(fill_form(src, dest, {"price": "=1+1"}, {"Sheet!B2": "price"}), [])
        wb = load_workbook(dest)
        self.assertEqual(wb.active["B2"].data_type, "s")
        wb.close()

    def test_tz_control_subjects_are_discoverable(self):
        from tenderbot.bot import DEFAULT_LIVE_KEYWORDS
        from tenderbot.core import matches
        subjects = [
            "РМК — инженерно-геологических изысканий и реконструкция подкрановых путей",
            "Удоканская медь — обследование зданий и сооружений ГМК",
            "СибВАМИ — рамочный договор на испытания грунтов",
            "СибИАЦ — обследование энергетических объектов",
            "Балтийский Балкерный Терминал — лабораторные испытания, 223-ФЗ",
        ]
        for title in subjects:
            with self.subTest(title=title):
                self.assertTrue(matches({"title": title}, {"keywords": DEFAULT_LIVE_KEYWORDS}))
        self.assertFalse(matches({"title": "Поставка радиатора и ремня"},
                                 {"keywords": DEFAULT_LIVE_KEYWORDS}))

    def test_daily_and_twice_weekly_notifications_are_idempotent(self):
        from datetime import datetime, timedelta, timezone
        instant = datetime(2026, 12, 23, 6, 5, tzinfo=timezone.utc)
        for mode in ("daily", "twice_weekly"):
            with self.subTest(mode=mode):
                root = self.root / mode
                root.mkdir()
                cfg = {"users": {"123": "admin"}, "filters": {},
                       "schedule": {"mode": mode, "hour": 9, "minute": 0,
                                    "weekdays": [2, 4], "recipients": [123]}}
                (root / "config.json").write_text(json.dumps(cfg))
                with patch.dict(os.environ, {"BOT_CONFIG": str(root / "config.json"),
                        "BOT_DB": str(root / "bot.sqlite"), "BOT_VAULT": str(root / "vault"),
                        "BOT_OPEN_ACCESS": "false"}), patch("tenderbot.bot.now", return_value=instant):
                    service = Service()
                    for number, hours in (("urgent", 24), ("normal", 100)):
                        service.store.ingest("live", {"procedure": number, "title": number,
                            "url": "https://example.org/" + number,
                            "deadline": (instant + timedelta(hours=hours)).isoformat()})
                    bot = SimpleNamespace(send_message=AsyncMock())
                    ctx = SimpleNamespace(bot=bot)
                    asyncio.run(service.tick(ctx))
                    sent = bot.send_message.await_count
                    self.assertGreater(sent, 1)
                    asyncio.run(service.tick(ctx))
                    self.assertEqual(bot.send_message.await_count, sent)

    def test_live_workflow_creates_request_without_overwriting(self):
        root = prepare_directory(self.root / "seed", 123)
        with patch.dict(os.environ, {"BOT_CONFIG": str(root / "config.json"),
                "BOT_DB": str(root / "bot.sqlite"), "BOT_VAULT": str(root / "vault"),
                "BOT_OPEN_ACCESS": "false"}):
            service = Service()
            tid, _ = service.store.ingest("live", {"procedure": "L1", "title": "Проверка",
                                                  "url": "https://example.org/live"})
            q = SimpleNamespace(data=f"work:{tid}", answer=AsyncMock())
            update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=123),
                                     effective_chat=SimpleNamespace(type="private"))
            bot = SimpleNamespace(send_message=AsyncMock())
            asyncio.run(service.callback(update, SimpleNamespace(bot=bot)))
            path = root / "vault" / "requests" / f"{tid}.json"
            self.assertTrue(path.exists())
            self.assertEqual(service.store.tender(tid)["status"], "В работе")
            path.write_text('{"custom": true}')
            service.ensure_request(tid)
            self.assertEqual(json.loads(path.read_text()), {"custom": True})
            self.assertTrue(bot.send_message.await_args.kwargs["reply_markup"])


if __name__ == "__main__":
    unittest.main()
