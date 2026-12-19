import asyncio
import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from tenderbot.demo_telegram import prepare_directory
from tenderbot.bot import Service


class TelegramUiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = prepare_directory(Path(self.tmp.name) / "seed", 123)
        self.env = patch.dict(os.environ, {"BOT_CONFIG": str(root / "config.json"),
            "BOT_DB": str(root / "bot.sqlite"), "BOT_VAULT": str(root / "vault")})
        self.env.start()
        self.service = Service()
        self.msg = SimpleNamespace(text="/start", reply_text=AsyncMock())
        self.user = SimpleNamespace(id=123)
        self.chat = SimpleNamespace(type="private")
        self.bot = SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
        self.context = SimpleNamespace(args=[], bot=self.bot)
        self.update = SimpleNamespace(effective_message=self.msg, effective_user=self.user,
                                      effective_chat=self.chat, callback_query=None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_async(self, coro):
        return asyncio.run(coro)

    def command(self, cmd, args=()):
        return self.run_async(self.service.command(self.update, self.context, cmd, list(args)))

    def callback(self, data):
        q = SimpleNamespace(data=data, answer=AsyncMock())
        self.update.callback_query = q
        self.run_async(self.service.demo_callback(self.update, self.context))
        q.answer.assert_awaited()

    def test_help_and_empty_arguments(self):
        for cmd in ("import", "register"):
            self.command(cmd)
            args, kwargs = self.msg.reply_text.await_args
            self.assertNotIn("list index", args[0])
            self.assertIsNotNone(kwargs["reply_markup"])
        self.command("card")
        self.assertIn("параметры", self.msg.reply_text.await_args.args[0])
        self.command("demo")
        self.bot.send_message.assert_awaited()

    def test_idempotent_demo_import_and_register(self):
        self.callback("demo:import")
        count = len(self.service.demo_cards())
        self.callback("demo:import")
        self.assertEqual(len(self.service.demo_cards()), count)
        self.callback("demo:register")
        count = len(self.service.vault.documents())
        self.callback("demo:register")
        self.assertEqual(len(self.service.vault.documents()), count)

    def test_guided_package(self):
        for step in ("review", "price", "approve", "prepare", "ready", "demopack"):
            self.callback(f"demo:run:{step}:1")
        self.assertEqual(self.service.store.tender(1)["status"], "Комплект готов")
        self.bot.send_document.assert_awaited_once()
        data = self.bot.send_document.await_args.kwargs["document"].getvalue()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertIn("inventory.json", z.namelist())
            self.assertIsNone(z.testzip())

    def test_unauthorized(self):
        self.user.id = 999
        self.command("import")
        self.assertEqual(self.msg.reply_text.await_args.args[0], "Нет доступа")
        self.assertEqual(len(self.service.demo_cards()), 6)


if __name__ == "__main__":
    unittest.main()
