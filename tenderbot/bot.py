import asyncio
import json
import logging
import os
from pathlib import Path
from datetime import timedelta
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters, ContextTypes
from .core import now, MSK, parse_time, matches
from .store import Store
from .documents import Vault, within, requirement_candidates
from .sources import check_source, format_bidzaar_time
from .workflow import (card_text, set_price, approve_price, save_requirements, requirements_for,
                       reminders, save_attachments, win_chance, assess_card, risk_report, market_range, historical_chance, check_price_spec, review_fingerprint)

log = logging.getLogger("tenderbot")
PUBLIC_READ_COMMANDS = {"start", "help", "list", "card", "docs", "goods", "link", "view", "demo", "sample"}
DEFAULT_LIVE_KEYWORDS = [
    "инженерно-геологическ",
    "инженерно геологическ",
    "геодезических изысканий",
    "геодезические изыскания",
    "инженерные изыскания",
    "инженерных изысканий",
    "обследование зданий",
    "обследования зданий",
    "обследование сооружений",
    "обследования сооружений",
    "обследование конструкций",
    "обследования конструкций",
    "обследование энергетических объектов",
    "обследования энергетических объектов",
    "техническое обследование",
    "испытания грунтов",
    "испытаний грунтов",
    "лабораторные испытания",
    "лабораторных испытаний",
    "неразрушающий контроль",
    "неразрушающего контроля",
]


def public_read_enabled():
    return os.environ.get("BOT_PUBLIC_READ_ONLY", "").strip().casefold() in {"1", "true", "yes", "on"}


def open_access_enabled():
    return os.environ.get("BOT_OPEN_ACCESS", "").strip().casefold() in {"1", "true", "yes", "on"}


ROLES = {
    "admin": {"read", "work", "review", "approve", "sign", "admin"},
    "specialist": {"read", "work", "review"},
    "approver": {"read", "approve"},
    "signer": {"read", "sign"},
    "viewer": {"read"}
}


class Service:
    def __init__(self):
        cfg_path = Path(os.environ.get("BOT_CONFIG", "config/local.json"))
        self.cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.store = Store(os.environ.get("BOT_DB", "data/bot.sqlite"))
        self.vault = Vault(self.store, os.environ.get("BOT_VAULT", "data/vault"))
        self.source_lock = asyncio.Lock()
        self.lock = asyncio.Lock()

    def config(self, key):
        return self.store.setting("config:" + key, self.cfg.get(key))

    def tender_filters(self):
        filters_config = self.config("filters") or {}
        if filters_config.get("keywords"):
            return filters_config
        sources = self.config("sources") or {}
        bidzaar = sources.get("bidzaar") or {}
        if bidzaar.get("enabled") and bidzaar.get("kind") == "bidzaar_supplier":
            return {**filters_config, "keywords": DEFAULT_LIVE_KEYWORDS}
        return filters_config

    def allowed(self, uid, permission):
        if uid is None:
            return False
        if open_access_enabled():
            return True
        role = (self.config("users") or {}).get(str(uid))
        return permission in ROLES.get(role, set())

    def load_json(self, path):
        return json.loads(within(self.vault.root, path).read_text(encoding="utf-8"))

    def spec(self, tid):
        return self.load_json(f"requests/{tid}.json")

    async def authorize(self, update, permission, action=None):
        uid = update.effective_user.id if update.effective_user else None
        allowed = self.allowed(uid, permission)
        if (not allowed and public_read_enabled() and permission == "read"
                and action in PUBLIC_READ_COMMANDS):
            allowed = True
        # Restrict all interactions to private chats.
        if not update.effective_chat or update.effective_chat.type != "private" or not allowed:
            if update.callback_query:
                await update.callback_query.answer("Нет доступа", show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text("Нет доступа")
            return False
        return True

    async def send_text(self, bot, uid, text, markup=None):
        chunks = [text[i:i+3500] for i in range(0, len(text), 3500)] or ["Пусто"]
        for i, chunk in enumerate(chunks):
            await bot.send_message(uid, chunk, reply_markup=markup if i == len(chunks)-1 else None,
                                   disable_web_page_preview=True)

    def buttons(self, tid, demo=False, read_only=False, has_goods=False):
        if read_only:
            first_row = [InlineKeyboardButton("Документы", callback_data=f"docs:{tid}")]
            if has_goods:
                first_row.append(InlineKeyboardButton("Позиции", callback_data=f"goods:{tid}"))
            else:
                first_row.append(InlineKeyboardButton("Открыть источник", callback_data=f"link:{tid}"))
            return InlineKeyboardMarkup([
                first_row,
                *([[InlineKeyboardButton("Открыть источник", callback_data=f"link:{tid}")]] if has_goods else [])
            ])
        rows = [
            [InlineKeyboardButton("Документы", callback_data=f"docs:{tid}"),
             InlineKeyboardButton("Готовим заявку", callback_data=f"work:{tid}")],
            [InlineKeyboardButton("Пропустить", callback_data=f"skip:{tid}"),
             InlineKeyboardButton("Открыть на площадке", callback_data=f"link:{tid}")]
        ]
        if has_goods:
            rows.append([InlineKeyboardButton("Все позиции закупки", callback_data=f"goods:{tid}")])
        if demo:
            rows.append([InlineKeyboardButton("Шаги заявки", callback_data=f"demo:flow:{tid}")])
        return InlineKeyboardMarkup(rows)

    def ensure_request(self, tid):
        """Create a working request without replacing an existing company file."""
        path = within(self.vault.root, f"requests/{tid}.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        template = {"criteria": [], "requirements": [], "costs": {
            "работы": None, "логистика": None, "финансирование": None, "накладные": None},
            "offer": None, "offer_vat": None, "cost_vat": None, "forms": [],
            "values": {}, "document_ids": [], "risk_facts": [], "scope": None, "entity": None}
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(template, f, ensure_ascii=False, indent=2)
        except FileExistsError:
            pass
        return path

    async def request_steps(self, bot, uid, tid):
        rows = [[InlineKeyboardButton(label, callback_data=f"flow:{cmd}:{tid}")]
                for cmd, label in (("fetch", "1 · Скачать доступные документы"),
                                   ("scan", "2 · Извлечь требования"),
                                   ("review", "3 · Проверить требования"),
                                   ("price", "4 · Рассчитать цену"),
                                   ("approve", "5 · Утвердить цену"),
                                   ("prepare", "6 · Собрать комплект"),
                                   ("ready", "7 · Подтвердить комплект"))]
        await bot.send_message(uid, f"Заявка #{tid}\nДанные для проверки и расчёта находятся в requests/{tid}.json корпоративного хранилища. "
                               "Заполните их перед соответствующим шагом.", reply_markup=InlineKeyboardMarkup(rows))

    async def flow_callback(self, update, context):
        q = update.callback_query
        try:
            _, cmd, raw = q.data.split(":")
            tid = int(raw)
            permissions = {"fetch": "review", "scan": "review", "review": "review", "price": "review",
                           "approve": "approve", "prepare": "review", "ready": "approve"}
            if cmd not in permissions or not await self.authorize(update, permissions[cmd], cmd):
                return
            await q.answer()
            if self.store.tender(tid)["data"].get("demo"):
                raise ValueError("Для демо используйте меню демо")
            await self.command(update, context, command_override=cmd, args_override=[str(tid)])
        except (ValueError, KeyError, TypeError) as exc:
            if update.effective_user:
                await context.bot.send_message(update.effective_user.id, "Не удалось выполнить шаг. " + str(exc)[:250])

    def demo_cards(self):
        return [r for r in self.store.list_tenders(1000) if json.loads(r["data"]).get("demo")]

    async def send_card(self, bot, uid, tid):
        t = self.store.tender(tid)
        text = card_text(t)
        if t["data"].get("demo"):
            text = "⚠️ ДЕМО-КАРТОЧКА · данные вымышлены\n\n" + text
            for label, icon in (("Статус:", "📌"), ("Источник:", "📡"), ("Заказчик:", "🏢"),
                                ("Дедлайн:", "⏰"), ("Цена:", "💰"), ("Рекомендация:", "✅")):
                text = text.replace("\n" + label, "\n" + icon + " " + label)
        await self.send_text(bot, uid, text, self.buttons(
            tid, t["data"].get("demo", False), read_only=not self.allowed(uid, "work"),
            has_goods=bool(t["data"].get("goods"))))

    async def demo_menu(self, bot, uid):
        cards = self.demo_cards()
        if not cards:
            await bot.send_message(uid, "Демонстрационных закупок пока нет.")
            return
        if public_read_enabled() and not self.allowed(uid, "work"):
            rows = [[InlineKeyboardButton(f"ДЕМО · #{row['id']} · {json.loads(row['data'])['title'][:38]}",
                                          callback_data=f"view:{row['id']}")]
                    for row in sorted(cards, key=lambda item: item["id"])[:30]]
            await bot.send_message(uid, "ДЕМО-КАРТОЧКИ\nВсе закупки в этом списке вымышлены.",
                                   reply_markup=InlineKeyboardMarkup(rows))
            return
        rows = [[InlineKeyboardButton("Выбрать закупку", callback_data="demo:list")],
                [InlineKeyboardButton("Импорт примера", callback_data="demo:import"),
                 InlineKeyboardButton("Регистрация документа", callback_data="demo:register")],
                [InlineKeyboardButton("Сценарий заявки", callback_data="demo:flowmenu")],
                [InlineKeyboardButton("Команды", callback_data="demo:help")]]
        await bot.send_message(uid, f"Демо тендерного бота\nВымышленных закупок: {len(cards)}\n"
                               "Выберите действие ниже.", reply_markup=InlineKeyboardMarkup(rows))

    async def demo_flow(self, bot, uid, tid):
        t = self.store.tender(tid)
        if not t["data"].get("demo"):
            raise ValueError("Карточка не относится к демо")
        rows = [[InlineKeyboardButton("1 · Карточка", callback_data=f"demo:run:card:{tid}"),
                 InlineKeyboardButton("Извещение", callback_data=f"demo:run:sample:{tid}")],
                [InlineKeyboardButton("2 · Проверить требования", callback_data=f"demo:run:review:{tid}")],
                [InlineKeyboardButton("3 · Рассчитать цену", callback_data=f"demo:run:price:{tid}")],
                [InlineKeyboardButton("4 · Утвердить цену", callback_data=f"demo:run:approve:{tid}")],
                [InlineKeyboardButton("5 · Собрать комплект", callback_data=f"demo:run:prepare:{tid}")],
                [InlineKeyboardButton("6 · Подтвердить комплект", callback_data=f"demo:run:ready:{tid}")],
                [InlineKeyboardButton("К меню", callback_data="demo:menu")]]
        await bot.send_message(uid, f"Демо-заявка #{tid}\nСтатус: {t['status']}\n"
                               "Выполняйте шаги по порядку.", reply_markup=InlineKeyboardMarkup(rows))

    async def command(self, update: Update, context: ContextTypes.DEFAULT_TYPE, command_override=None, args_override=None):
        cmd = command_override or update.effective_message.text.split()[0].split("@")[0].lstrip("/")
        permissions = {"start":"read", "list":"read", "card":"read", "docs":"read", "goods":"read", "health":"read",
                       "skip":"work", "status":"work", "import":"admin", "set":"admin", "register":"admin", "clear":"admin",
                       "help":"read", "demo":"read", "sample":"read", "demopack":"read", "history":"review", "changes":"read", "duplicates":"review", "vault":"read", "doclink":"read", "inbox":"work", "accept":"review", "fetch":"review", "scan":"review", "review":"review", "price":"review", "approve":"approve",
                       "prepare":"review", "ready":"approve", "submitted":"sign", "result":"sign"}
        if not await self.authorize(update, permissions.get(cmd, "read"), cmd):
            return
        uid = update.effective_user.id
        args = context.args if args_override is None else args_override
        reply = update.effective_message.reply_text
        try:
            if cmd == "clear":
                keyboard = InlineKeyboardMarkup([
                    [InlineKeyboardButton("Очистить старые закупки", callback_data="clear:confirm")],
                    [InlineKeyboardButton("Отмена", callback_data="clear:cancel")],
                ])
                await reply("Удалю все распарсенные закупки и связанную историю.\n"
                            "Демо-карточки и настройки сохранятся. Новые закупки начнутся с момента очистки.",
                            reply_markup=keyboard)
                return
            if cmd in ("import", "register") and not args:
                usage = ("/import файл.json — импорт карточек из хранилища" if cmd == "import"
                         else "/register файл.json — регистрация документа из хранилища")
                rows = [[InlineKeyboardButton("Создать демо-пример", callback_data=f"demo:{cmd}")]] if self.demo_cards() else []
                await reply(usage + ("\nИли запустите пример кнопкой." if rows else ""),
                            reply_markup=InlineKeyboardMarkup(rows) if rows else None)
                return
            minimum = {"sample":1, "history":1, "doclink":1, "goods":1, "accept":2, "set":2,
                       "changes":1, "duplicates":1, "card":1, "docs":1, "skip":2, "status":2,
                       "fetch":1, "scan":1, "review":1, "price":1, "approve":1,
                       "prepare":1, "ready":1, "submitted":1, "result":1, "demopack":1}
            if len(args) < minimum.get(cmd, 0):
                await reply(f"Укажите параметры команды /{cmd}. Список команд /start")
                return
            if cmd == "start" and self.demo_cards() and not public_read_enabled() and not open_access_enabled():
                await self.demo_menu(context.bot, uid)
                return
            if cmd in ("start", "help") and public_read_enabled() and not self.allowed(uid, "work"):
                await reply("Открытая лента закупок Bidzaar\n/list — закупки по теме\n"
                            "/list all — последние закупки без фильтра\n"
                            "/card ID — карточка закупки\n/goods ID — все позиции закупки\n/docs ID — документы и ссылки\n"
                            "/demo — демонстрационные карточки, они помечены ДЕМО")
                return
            if cmd in ("start", "help"):
                notice = ("⚠️ Открытый режим: все пользователи личного чата могут просматривать и менять данные и настройки.\n\n"
                          if open_access_enabled() else "")
                await reply(notice + "Тендеры\n/list — подходящие закупки\n/list all — последние закупки без фильтра\n"
                            "/card ID — карточка\n/goods ID — все позиции закупки\n/docs ID — документы\n"
                            "/skip ID причина — пропустить\n/status ID статус — изменить статус\n/health — источники\n"
                            "/fetch ID — скачать доступные вложения\n/scan ID — извлечь требования\n/review ID — загрузить проверку из хранилища\n"
                            "/price ID — рассчитать цену\n/prepare ID — собрать комплект\n"
                            "/approve ID — утвердить цену\n/ready ID — подтвердить комплект\n"
                            "/submitted ID — подтвердить подачу\n/result ID — подтвердить итог\n"
                            "/clear — очистить старые распарсенные закупки\n"
                            "/vault — доступные документы\n/doclink ID — защищённая ссылка\n/set раздел файл.json — настройки\n/register файл.json — документ\n/import файл.json — импорт",
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Открыть меню", callback_data="demo:menu")]]) if self.demo_cards() else None)
                return
            if cmd == "list":
                show_all = bool(args and args[0].casefold() in {"all", "все"})
                pool = self.store.list_tenders(15 if show_all else 10000)
                filters_config = self.tender_filters()
                rows = pool if show_all else [
                    r for r in pool if matches(json.loads(r["data"]), filters_config)
                ][:15]
                keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
                    f"{'ДЕМО · ' if json.loads(r['data']).get('demo') else ''}#{r['id']} · {json.loads(r['data'])['title'][:38]}",
                    callback_data=f"view:{r['id']}")] for r in rows]) if rows else None
                has_filter = bool(filters_config.get("keywords")) and not show_all
                heading = ("Все закупки без фильтра · последние 15\n" if show_all else
                           "Подходящие закупки · до 15\n/list all — показать закупки без фильтра\n\n"
                           if has_filter else "Последние карточки\n")
                body = "\n".join(
                    f"{'ДЕМО · ' if json.loads(r['data']).get('demo') else ''}#{r['id']} "
                    f"{json.loads(r['data'])['title']} · {r['status']}" for r in rows)
                if not body:
                    body = "По фильтрам закупок пока нет" if has_filter else "Карточек пока нет"
                await self.send_text(context.bot, uid, heading + body, keyboard)
                return
            if cmd == "health":
                await self.send_text(context.bot, uid, json.dumps(self.store.health_rows(), ensure_ascii=False, indent=2) or "Проверок ещё не было")
                return
            if cmd in ("demo", "sample"):
                if not self.demo_cards():
                    await reply("Демонстрационных закупок нет")
                    return
                if cmd == "demo":
                    await self.demo_menu(context.bot, uid)
                    return
                tid = int(args[0])
                tender = self.store.tender(tid)
                if not tender["data"].get("demo"):
                    raise ValueError("Карточка не относится к демо")
                from .documents import extract
                spec = self.spec(tid)
                parts = []
                for rel in spec.get("source_files", []):
                    path = self.vault.input_path(rel, ("incoming",))
                    parts.extend(p["text"] for p in extract(path))
                await self.send_text(context.bot, uid, "Демо-извещение\n" + "\n".join(parts)[:6000])
                return
            if cmd == "demopack":
                await self.send_demo_package(context.bot, uid, int(args[0]))
                return
            if cmd == "history":
                rows = self.load_json(args[0])
                self.store.save_history(rows, uid)
                await reply(f"История обновлена, записей {len(rows)}")
                return
            if cmd == "vault":
                role = (self.config("users") or {}).get(str(uid))
                docs = [d for d in self.vault.documents() if self.vault.can_access(d["id"], uid, role)]
                await self.send_text(context.bot, uid, "\n".join(
                    f"#{d['id']} {d['name']} · версия {d['version']} · до {d['expires'] or 'не указано'}"
                    for d in docs) or "Нет доступных документов")
                return
            if cmd == "doclink":
                docid = int(args[0])
                role = (self.config("users") or {}).get(str(uid))
                if not self.vault.can_access(docid, uid, role):
                    raise ValueError("Нет доступа")
                from .sources import https_url
                url = self.store.setting(f"doc_meta:{docid}", {}).get("corporate_url")
                if not url:
                    raise ValueError("Защищённая ссылка не настроена")
                await reply(https_url(url))
                self.store.audit(uid, "document_link", {"id": docid})
                return
            if cmd == "inbox":
                with self.store.db() as db:
                    rows = db.execute("SELECT id,url FROM inbox WHERE imported=0 ORDER BY id DESC LIMIT 20").fetchall()
                await self.send_text(context.bot, uid, "\n".join(f"#{r['id']} {r['url']}" for r in rows) or "Пусто")
                return
            if cmd == "accept":
                inbox_id, procedure = int(args[0]), args[1]
                with self.store.db() as db:
                    row = db.execute("SELECT * FROM inbox WHERE id=? AND imported=0", (inbox_id,)).fetchone()
                if not row:
                    raise ValueError("Запись не найдена")
                tid, _ = self.store.ingest("forwarded", {"procedure": procedure, "title": row["text"][:200],
                                                           "url": row["url"], "description": row["text"]})
                with self.store.db() as db:
                    db.execute("UPDATE inbox SET imported=1 WHERE id=?", (inbox_id,))
                self.store.audit(uid, "accept", {"inbox": inbox_id, "tender": tid})
                await reply(f"Карточка #{tid}")
                return
            if cmd == "set":
                key, file = args
                if key not in {"users", "schedule", "filters", "company", "sources"}:
                    raise ValueError("Неизвестный раздел")
                value = self.load_json(file)
                validate_setting(key, value, uid)
                self.store.set_setting("config:"+key, value)
                self.store.audit(uid, "settings", {"key": key})
                await reply("Настройки сохранены")
                return
            if cmd == "register":
                docid = self.vault.register(self.load_json(args[0]))
                self.store.audit(uid, "register", {"id": docid})
                await reply(f"Документ #{docid}")
                return
            if cmd == "import":
                data = self.load_json(args[0])
                records = data if isinstance(data, list) else [data]
                results = [self.store.ingest("manual", item) for item in records]
                await reply(f"Импортировано записей {len(results)}")
                return
            tid = int(args[0])
            t = self.store.tender(tid)
            if cmd == "changes":
                with self.store.db() as db:
                    revisions = db.execute("SELECT version,data FROM revisions WHERE tender_id=? ORDER BY version DESC LIMIT 2", (tid,)).fetchall()
                if len(revisions) < 2:
                    await reply("Предыдущей версии нет")
                else:
                    old, new = json.loads(revisions[1]["data"]), json.loads(revisions[0]["data"])
                    keys = sorted(k for k in set(old) | set(new) if k != "source_records" and old.get(k) != new.get(k))
                    await self.send_text(context.bot, uid, "\n".join(f"{k}: {old.get(k, 'не указано')} → {new.get(k, 'не указано')}" for k in keys) or "Изменились ссылки источников")
            elif cmd == "duplicates":
                with self.store.db() as db:
                    rows = db.execute("SELECT * FROM possible_duplicates WHERE tender_id=? OR other_id=?", (tid, tid)).fetchall()
                await reply("\n".join(f"#{r['tender_id']} и #{r['other_id']} · {r['reason']}" for r in rows) or "Кандидатов нет")
            elif cmd == "card":
                await self.send_card(context.bot, uid, tid)
            elif cmd == "docs":
                await self.send_text(context.bot, uid, self.documents_text(t))
            elif cmd == "goods":
                await self.send_text(context.bot, uid, self.goods_text(t))
            elif cmd == "skip":
                self.store.transition(tid, "Пропущен", uid, " ".join(args[1:]))
                await reply("Пропущен")
            elif cmd == "status":
                status = " ".join(args[1:])
                if status not in ("В работе", "Нужны данные", "На согласовании"):
                    raise ValueError("Доступны В работе, Нужны данные, На согласовании")
                self.store.transition(tid, status, uid)
                if status == "В работе" and not t["data"].get("demo"):
                    self.ensure_request(tid)
                await reply(status)
            elif cmd == "fetch":
                hosts = (self.config("company") or {}).get("attachment_hosts", [])
                result = await save_attachments(self.vault, tid, t["data"], hosts)
                target = within(self.vault.root, f"requests/{tid}-files.json")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                self.store.set_setting(f"files:{tid}", result)
                await reply(f"Результат в requests/{tid}-files.json. Проверьте ошибки доступа.")
            elif cmd == "scan":
                spec = self.spec(tid)
                candidates = []
                downloaded = [f["path"] for f in self.store.setting(f"files:{tid}", []) if "path" in f]
                for file in spec.get("source_files", downloaded):
                    try:
                        candidates.extend(requirement_candidates(self.vault.input_path(file, ("originals", "incoming")), ocr=spec.get("ocr", True)))
                    except Exception as exc:
                        candidates.append({"file": file, "error": type(exc).__name__, "review": True})
                target = within(self.vault.root, f"requests/{tid}-candidates.json")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(candidates, ensure_ascii=False, indent=2), encoding="utf-8")
                await reply(f"Кандидатов {len(candidates)}. Проверьте requests/{tid}-candidates.json в хранилище")
            elif cmd == "review":
                spec = self.spec(tid)
                criteria = spec.get("criteria", [])
                if not criteria:
                    criteria = assess_card(t["data"], self.config("company") or {})["criteria"]
                result = self.store.set_evaluation(tid, criteria, uid)
                result["risks"] = risk_report(spec.get("risk_facts", []))
                history = self.store.history()
                result["chance"] = historical_chance(criteria, history, spec.get("comparable_key"),
                                                       t.get("price"), spec.get("offer_vat"))
                comparable = [dict(r, price=r.get("winner_price"), source=r.get("url")) for r in history]
                result["market"] = market_range(comparable, spec.get("comparable_key"))
                from .store import dump
                with self.store.db() as db:
                    db.execute("UPDATE tenders SET evaluation=? WHERE id=?", (dump(result), tid))
                save_requirements(self.store, tid, spec.get("requirements", []), uid)
                self.store.set_setting(f"review_hash:{tid}", review_fingerprint(spec, t["version"]))
                if t["data"].get("demo"):
                    lines = ["Проверка требований #" + str(tid), result["recommendation"]]
                    lines.extend(f"• {c['text']} · {c['status']}" for c in result["criteria"])
                    await reply("\n".join(lines), reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("Рассчитать цену", callback_data=f"demo:run:price:{tid}")],
                        [InlineKeyboardButton("Шаги заявки", callback_data=f"demo:flow:{tid}")]]))
                else:
                    lines = [result["recommendation"]]
                    lines.extend(f"• {c.get('text', 'Требование')} · {c['status']} · "
                                 f"{c.get('source') or 'источник не указан'} · {c.get('evidence') or 'нужна проверка'}"
                                 for c in result["criteria"])
                    lines.append("Шансы · " + result["chance"]["level"])
                    lines.extend(result["chance"]["reasons"])
                    await self.send_text(context.bot, uid, "\n".join(lines))
            elif cmd == "price":
                spec = self.spec(tid)
                result = set_price(self.store, tid, spec["costs"], spec.get("margin", self.config("company")["margin"]), spec["offer"], uid,
                                   offer_vat=spec.get("offer_vat"), cost_vat=spec.get("cost_vat"))
                if t["data"].get("demo"):
                    await reply(f"Расчёт цены #{tid}\nСебестоимость · {result['cost']} ₽\n"
                                f"Минимальная цена · {result['floor']} ₽\nПредложение · {result['offer']} ₽\n"
                                f"Снижение · {result.get('discount') or 'не указано'}%",
                                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                    "Утвердить цену", callback_data=f"demo:run:approve:{tid}")]]))
                else:
                    await reply(json.dumps(result, ensure_ascii=False, indent=2))
            elif cmd == "approve":
                spec = self.spec(tid)
                result = approve_price(self.store, tid, uid, spec, (self.config("company") or {}).get("margin"))
                t = self.store.tender(tid)
                if t["evaluation"]:
                    from .store import dump
                    ev = t["evaluation"]
                    ev["chance"] = historical_chance(ev["criteria"], self.store.history(),
                                                       spec.get("comparable_key"), t["price"], result.get("offer_vat"))
                    with self.store.db() as db:
                        db.execute("UPDATE tenders SET evaluation=? WHERE id=?", (dump(ev), tid))
                await reply("Цена утверждена " + result["offer"], reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Собрать комплект", callback_data=f"demo:run:prepare:{tid}")]])
                    if t["data"].get("demo") else None)
            elif cmd == "prepare":
                spec = self.spec(tid)
                check_price_spec(self.store, tid, spec, (self.config("company") or {}).get("margin"))
                if self.store.setting(f"review_hash:{tid}") != review_fingerprint(spec, t["version"]):
                    raise ValueError("Требования изменились. Повторите /review")
                downloaded = [f["path"] for f in self.store.setting(f"files:{tid}", []) if "path" in f]
                result = self.vault.package(tid, uid, spec.get("forms", []), spec.get("values", {}),
                                            spec.get("document_ids", []), requirements_for(self.store, tid), spec.get("source_files", downloaded),
                                            actor_role=(self.config("users") or {}).get(str(uid)), scope=spec.get("scope"), request_spec=spec, entity=spec.get("entity"))
                await reply("Комплект в хранилище\n" + result["path"] + "\nПробелы: " + (", ".join(result["missing"]) or "нет"),
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                        "Подтвердить комплект", callback_data=f"demo:run:ready:{tid}")]])
                    if t["data"].get("demo") and not result["missing"] else None)
            elif cmd == "ready":
                self.vault.approve_package(tid, uid, self.spec(tid))
                await reply("Комплект подтверждён")
            elif cmd in ("submitted", "result"):
                status = "Подано" if cmd == "submitted" else "Итог"
                self.store.transition(tid, status, uid, confirmed=True)
                await reply("Подтверждено " + status)
        except (ValueError, KeyError, IndexError, OSError, TypeError) as exc:
            await reply("Не удалось выполнить. " + str(exc)[:400])

    def import_demo(self, uid):
        from .demo import make_doc, write_json
        cards = self.demo_cards()
        if not cards:
            raise ValueError("Демо недоступно")
        with self.store.db() as db:
            existing = db.execute("SELECT tender_id FROM identities WHERE source='demo_import' AND procedure='DEMO-IMPORT-001' AND lot='1'").fetchone()
        if existing:
            return existing[0]
        template = min(cards, key=lambda r: r["id"])
        card = json.loads(template["data"])
        card.pop("source_records", None)
        card.update(procedure="DEMO-IMPORT-001", lot="1", title="Демо · Обследование производственного корпуса",
                    url="https://example.org/demo/import-001", demo=True)
        rel = "incoming/demo-import/notice.docx"
        make_doc(self.vault.root / rel, card["title"], ["Пункт 1. Требуется опыт аналогичных работ.",
                 "Пункт 2. Срок обследования 60 дней."])
        spec = self.spec(template["id"])
        spec["source_files"] = [rel]
        spec["values"]["subject"] = card["title"]
        tid, _ = self.store.ingest("demo_import", card)
        from .demo import write_json
        write_json(within(self.vault.root, f"requests/{tid}.json"), spec)
        self.store.audit(uid, "demo_import", {"id": tid})
        return tid

    def register_demo(self, uid):
        from .demo import make_doc, ENTITY, SCOPE
        if not self.demo_cards():
            raise ValueError("Демо недоступно")
        rel = "company/demo-training.docx"
        for doc in self.vault.documents():
            if doc.get("path") == rel and doc.get("entity") == ENTITY:
                return doc["id"]
        make_doc(self.vault.root / rel, "Подтверждение обучения",
                 ["Специалист прошёл обучение по обследованию конструкций."])
        docid = self.vault.register({"name": "Демо · Обучение специалиста", "kind": "Обучение",
                  "entity": ENTITY, "scope": SCOPE, "version": "1", "path": rel,
                  "indefinite": True, "allowed_roles": ["admin"]})
        self.store.audit(uid, "demo_register", {"id": docid})
        return docid

    async def send_demo_package(self, bot, uid, tid):
        import hashlib
        from .core import canonical_hash
        t = self.store.tender(tid)
        if not t["data"].get("demo") or t["status"] not in ("Комплект готов", "Подано"):
            raise ValueError("Сначала подтвердите демо-комплект")
        spec = self.spec(tid)
        if spec.get("entity") != "ООО «ГеоЛаб» (демо)":
            raise ValueError("Разрешены только вымышленные документы")
        meta = self.store.setting(f"package_meta:{tid}", {})
        if not meta or meta.get("version") != t["version"] or meta.get("price") != t["price"]:
            raise ValueError("Комплект устарел")
        if meta.get("request_hash") != canonical_hash(spec):
            raise ValueError("Запрос изменился. Пересоберите комплект")
        role = (self.config("users") or {}).get(str(uid))
        docs = {d["id"]: d for d in self.vault.documents()}
        if any(docid not in docs or docs[docid].get("entity") != spec["entity"]
               or not self.vault.can_access(docid, uid, role) for docid in spec.get("document_ids", [])):
            raise ValueError("Нет доступа к документам комплекта")
        if set(spec.get("forms", [])) - {"forms/application.docx", "forms/price.xlsx"}:
            raise ValueError("Разрешены только стандартные демо-формы")
        path = within(self.vault.root, meta["path"])
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != meta["sha256"]:
            raise ValueError("Архив изменён")
        import io
        await bot.send_document(uid, document=io.BytesIO(data), filename=f"demo-package-{tid}.zip",
                                caption="Вымышленный комплект заявки")

    async def demo_callback(self, update, context):
        q = update.callback_query
        parts = q.data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        permission = {"import":"admin", "register":"admin"}.get(action, "read")
        if action == "run" and len(parts) == 4:
            permission = {"review":"review", "price":"review", "approve":"approve",
                          "prepare":"review", "ready":"approve"}.get(parts[2], "read")
        if not await self.authorize(update, permission, "demo"):
            return
        await q.answer()
        uid = update.effective_user.id
        try:
            if not self.demo_cards():
                raise ValueError("Демо недоступно")
            if action == "help":
                await self.command(update, context, command_override="help", args_override=[])
            elif action == "menu":
                await self.demo_menu(context.bot, uid)
            elif action in ("list", "flowmenu"):
                rows = [[InlineKeyboardButton(f"#{r['id']} · {json.loads(r['data'])['title'][:45]}",
                        callback_data=(f"demo:run:card:{r['id']}" if action == "list" else f"demo:flow:{r['id']}"))]
                        for r in sorted(self.demo_cards(), key=lambda r: r["id"])[:30]]
                await context.bot.send_message(uid, "Выберите демо-закупку", reply_markup=InlineKeyboardMarkup(rows))
            elif action == "flow" and len(parts) == 3:
                await self.demo_flow(context.bot, uid, int(parts[2]))
            elif action == "import":
                tid = self.import_demo(uid)
                await self.send_card(context.bot, uid, tid)
            elif action == "register":
                ident = self.register_demo(uid)
                await context.bot.send_message(uid, f"Демо-документ зарегистрирован · #{ident}")
            elif action == "run" and len(parts) == 4:
                cmd, tid = parts[2], int(parts[3])
                if cmd not in {"card", "sample", "review", "price", "approve", "prepare", "ready", "demopack"}:
                    raise ValueError("Неизвестный шаг")
                if not self.store.tender(tid)["data"].get("demo"):
                    raise ValueError("Карточка не относится к демо")
                await self.command(update, context, command_override=cmd, args_override=[str(tid)])
                if cmd == "ready" and self.store.tender(tid)["status"] == "Комплект готов":
                    await context.bot.send_message(uid, "Комплект готов", reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("Скачать демо ZIP", callback_data=f"demo:run:demopack:{tid}")],
                        [InlineKeyboardButton("Шаги заявки", callback_data=f"demo:flow:{tid}")]]))
        except (ValueError, KeyError, OSError, TypeError) as exc:
            await context.bot.send_message(uid, "Не удалось выполнить шаг. " + str(exc)[:250])

    def documents_text(self, t):
        d = t["data"]
        if d.get("demo"):
            lines = [f"📄 Демо-документы #{t['id']}", f"/sample {t['id']} — текст извещения"]
            if t["status"] in ("Комплект готов", "Подано"):
                lines.append(f"/demopack {t['id']} — скачать демо-комплект")
            return "\n".join(lines)
        lines = [f"Документы #{t['id']}"]
        for file in d.get("attachments", []):
            if isinstance(file, dict):
                lines.append(f"{file.get('name', 'Файл')} · {file.get('url', 'требуется доступ')}")
            else:
                lines.append(str(file))
        if len(lines) == 1:
            lines.append("требуется доступ")
        lines.extend(str(r["url"]) for r in d.get("source_records", {}).values())
        return "\n".join(lines)

    def goods_text(self, t):
        goods = t["data"].get("goods") or []
        if not goods:
            return "В карточке нет отдельного списка позиций"
        lines = [f"Позиции закупки #{t['id']} · {len(goods)}"]
        for index, item in enumerate(goods, 1):
            if not isinstance(item, dict):
                lines.append(f"{index}. {item}")
                continue
            name = str(item.get("name") or item.get("description") or "Позиция без названия")
            raw_count = item.get("count")
            count = "" if raw_count is None or raw_count == "" else str(raw_count)
            if "." in count:
                count = count.rstrip("0").rstrip(".")
            quantity = " ".join(part for part in (count, str(item.get("measure") or "")) if part)
            price = " ".join(str(part) for part in (item.get("price"), t["data"].get("currency"))
                             if part is not None and part != "")
            details = " · ".join(part for part in (quantity, price) if part)
            lines.append(f"{index}. {name}" + (f" · {details}" if details else ""))
        return "\n".join(lines)

    async def incoming(self, update, context):
        import re
        if not await self.authorize(update, "work"):
            return
        text = update.effective_message.text or ""
        urls = list(dict.fromkeys(re.findall(r"https://[^\s<>]+", text)))
        for url in urls:
            from .sources import https_url
            try:
                https_url(url)
            except ValueError:
                continue
            with self.store.db() as db:
                cur = db.execute("INSERT INTO inbox(actor,text,url,created) VALUES (?,?,?,?)",
                                 (update.effective_user.id, text[:12000], url, now().isoformat()))
                ident = cur.lastrowid
            await update.effective_message.reply_text(f"На проверке #{ident}. Импорт /accept {ident} номер_процедуры")

    async def clear_callback(self, update, context):
        q = update.callback_query
        if not await self.authorize(update, "admin", "clear"):
            return
        await q.answer()
        if q.data == "clear:cancel":
            await q.edit_message_text("Очистка отменена. Карточки не изменены.")
            return
        if q.data != "clear:confirm":
            return

        await q.edit_message_text("Очищаю старые карточки и запускаю свежую проверку ленты…")
        async with self.source_lock:
            counts = self.store.clear_parsed_tenders()
            self.store.audit(update.effective_user.id, "clear_parsed_tenders", counts)
            bidzaar_names = set()
            for name, source in (self.config("sources") or {}).items():
                if source.get("kind") == "bidzaar_supplier":
                    bidzaar_names.add(name)
                    self.store.set_setting(f"source_cursor:{name}", format_bidzaar_time(now()))
                    self.store.set_setting(f"source_next:{name}", None)

        await self.poll_sources(context)
        health = self.store.health_rows()
        source_errors = [row for row in health
                         if row.get("source") in bidzaar_names and row.get("error")]
        result = (f"Готово. Удалено закупок: {counts.get('tenders', 0)}, "
                  f"записей истории: {counts.get('history', 0)}. "
                  f"Демо-карточки сохранены: {counts.get('demo', 0)}.\n")
        if not bidzaar_names:
            result += "Источник Bidzaar не настроен. Проверьте /health."
        elif source_errors:
            result += "Свежая проверка не прошла. Проверьте /health."
        else:
            result += "Лента Bidzaar проверена, дальше бот будет обновлять её автоматически."
        await q.edit_message_text(result)

    async def callback(self, update, context):
        q = update.callback_query
        try:
            action, raw = q.data.split(":")
            tid = int(raw)
            if action not in {"docs", "goods", "work", "skip", "link", "view"}:
                return
            if not await self.authorize(update, "work" if action in ("work", "skip") else "read", action):
                return
            await q.answer()
            uid = update.effective_user.id
            t = self.store.tender(tid)
            if action == "view":
                await self.send_card(context.bot, uid, tid)
            elif action == "work":
                self.store.transition(tid, "В работе", uid)
                if t["data"].get("demo"):
                    await self.demo_flow(context.bot, uid, tid)
                else:
                    self.ensure_request(tid)
                    await self.request_steps(context.bot, uid, tid)
            elif action == "skip":
                await context.bot.send_message(uid, f"Укажите причину командой /skip {tid} причина")
            elif action == "docs":
                await self.send_text(context.bot, uid, self.documents_text(t))
            elif action == "goods":
                await self.send_text(context.bot, uid, self.goods_text(t))
            elif t["data"].get("demo"):
                await context.bot.send_message(uid, f"Это вымышленная процедура. Извещение /sample {tid}")
            else:
                await self.send_text(context.bot, uid, "\n".join(r["url"] for r in t["data"]["source_records"].values()))
        except (ValueError, KeyError):
            return

    async def poll_sources(self, context):
        if self.source_lock.locked():
            return
        async with self.source_lock:
            async def admins(message):
                for uid, role in (self.config("users") or {}).items():
                    if role == "admin":
                        try:
                            await context.bot.send_message(int(uid), message)
                        except Exception:
                            log.warning("Не удалось уведомить администратора")

            async def poll(name, cfg):
                key = f"source_next:{name}"
                due = self.store.setting(key)
                if due and now() < parse_time(due):
                    return
                interval = max(1, int(cfg.get("interval_minutes", 60)),
                               int(cfg.get("minimum_interval_minutes", 1)))
                # Persist before calling the source so a restart respects the interval.
                self.store.set_setting(key, (now() + timedelta(minutes=interval)).isoformat())
                source_filters = self.tender_filters() if cfg.get("kind") == "bidzaar_supplier" else None
                ok = await check_source(self.store, name, cfg, admins, self.config("company"), self.vault,
                                        filters=source_filters)
                delay = interval
                if not ok:
                    row = next((r for r in self.store.health_rows() if r["source"] == name), {})
                    delay = max(int(cfg.get("minimum_interval_minutes", 1)),
                                min(interval, 2 ** min(row.get("failures", 1), 10)))
                self.store.set_setting(key, (now() + timedelta(minutes=delay)).isoformat())

            await asyncio.gather(*(poll(name, cfg) for name, cfg in (self.config("sources") or {}).items()
                                   if cfg.get("enabled")), return_exceptions=False)

    async def tick(self, context):
        if self.lock.locked():
            return
        async with self.lock:
            from .backup import daily_backup
            try:
                await asyncio.to_thread(daily_backup, self.store.path)
            except Exception as exc:
                log.warning("Ошибка резервной копии: %s", type(exc).__name__)
            bot = context.bot
            async def admins(message):
                for uid, role in (self.config("users") or {}).items():
                    if role == "admin":
                        try:
                            await bot.send_message(int(uid), message)
                        except Exception:
                            log.warning("Не удалось уведомить администратора")
            reminders(self.store)
            from datetime import date
            today = now().astimezone(MSK).date()
            for doc in self.vault.documents():
                if not doc.get("expires"):
                    continue
                days = (date.fromisoformat(doc["expires"]) - today).days
                if days > 30:
                    continue
                for uid, role in (self.config("users") or {}).items():
                    if role != "admin" or not self.vault.can_access(doc["id"], uid, role):
                        continue
                    key = f"doc-expiry:{doc['id']}:{uid}:{today.isoformat()}"
                    with self.store.db() as db:
                        sent = db.execute("SELECT 1 FROM scheduled WHERE key=?", (key,)).fetchone()
                    if not sent:
                        try:
                            await bot.send_message(int(uid), f"Документ #{doc['id']}: срок до {doc['expires']}")
                            self.store.once(key)
                        except Exception:
                            log.warning("Ошибка уведомления о сроке документа")
            schedule = self.config("schedule") or {}
            local = now().astimezone(MSK)
            daily = schedule.get("mode", "daily") == "daily"
            eligible = daily or local.weekday() in schedule.get("weekdays", [1, 4])
            due = eligible and (local.hour, local.minute) >= (schedule.get("hour", 9), schedule.get("minute", 0))
            period = local.date().isoformat()
            recipients = set(schedule.get("recipients", []))
            with self.store.db() as db:
                owners = {r[0] for r in db.execute("SELECT DISTINCT owner FROM tenders WHERE owner IS NOT NULL AND status IN ('В работе','Нужны данные','На согласовании','Комплект готов')")}
            for uid in recipients | owners:
                if not self.allowed(uid, "read"):
                    continue
                try:
                    events = self.store.events(uid)
                    summary = []
                    for e in events:
                        card = json.loads(e["data"])
                        urgent = False
                        deadline = parse_time(card.get("deadline"))
                        if deadline:
                            urgent = 0 < (deadline-now()).total_seconds() < 48*3600
                        if e["kind"] == "Новый":
                            if uid not in recipients:
                                continue
                            if not matches(card, self.tender_filters()):
                                self.store.delivered(e["id"], uid)
                            elif urgent:
                                await self.send_card(bot, uid, e["tender_id"])
                                self.store.delivered(e["id"], uid)
                            elif due:
                                summary.append(e)
                        elif e["status"] in ("В работе", "Нужны данные", "На согласовании", "Комплект готов"):
                            if uid not in recipients and e["owner"] != uid:
                                continue
                            fields = json.loads(e["payload"]).get("changed_fields", [])
                            detail = ", ".join(fields) or ""
                            await self.send_text(bot, uid, f"{e['kind']} · #{e['tender_id']}\n{card['title']}\n{detail}\n/changes {e['tender_id']}")
                            self.store.delivered(e["id"], uid)
                        else:
                            self.store.delivered(e["id"], uid)
                    key = f"digest:{uid}:{period}"
                    with self.store.db() as db:
                        sent = db.execute("SELECT 1 FROM scheduled WHERE key=?", (key,)).fetchone()
                    if uid in recipients and due and not sent:
                        stale = [r["source"] for r in self.store.health_rows() if r["error"]]
                        text = "Подборка тендеров\n" + ("\n".join(f"#{e['tender_id']} {json.loads(e['data'])['title']}" for e in summary) or "Новых подходящих тендеров нет")
                        if stale:
                            text += "\nНе обновляются: " + ", ".join(stale)
                        await self.send_text(bot, uid, text)
                        for start in range(0, len(summary), 30):
                            group = summary[start:start+30]
                            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
                                f"Карточка #{e['tender_id']}", callback_data=f"view:{e['tender_id']}")] for e in group])
                            await bot.send_message(uid, "Открыть карточки", reply_markup=keyboard)
                        for e in summary:
                            self.store.delivered(e["id"], uid)
                        self.store.once(key)
                except Exception:
                    log.warning("Ошибка доставки уведомлений")


def validate_setting(key, value, actor):
    if not isinstance(value, dict):
        raise ValueError("Нужен JSON объект")
    if key == "users":
        if value.get(str(actor)) != "admin" or any(r not in ROLES for r in value.values()):
            raise ValueError("Сохраните роль admin для текущего пользователя")
        for uid in value:
            if int(uid) <= 0:
                raise ValueError("Неверный Telegram ID")
    if key == "schedule":
        if value.get("mode") not in ("daily", "twice_weekly") or not 0 <= value.get("hour", 9) <= 23 or not 0 <= value.get("minute", 0) <= 59:
            raise ValueError("Неверное расписание")
        if any(d not in range(7) for d in value.get("weekdays", [])):
            raise ValueError("Дни недели от 0 до 6")


def main():
    logging.basicConfig(level=logging.WARNING)
    log.setLevel(logging.INFO)
    # Avoid HTTP debug logs containing Telegram bot tokens.
    logging.getLogger("httpx").setLevel(logging.CRITICAL)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Задайте TELEGRAM_BOT_TOKEN")
    service = Service()
    async def initial_sync(application):
        for name, source in (service.config("sources") or {}).items():
            if source.get("kind") == "bidzaar_supplier":
                service.store.set_setting("source_next:" + name, None)
        # The repeating job starts after the bot begins polling, so a long initial
        # feed scan cannot block /start and /list during startup.

    async def on_error(update, context):
        # Exception messages can contain Telegram tokens or source URLs.
        log.warning("Ошибка обработки Telegram: %s", type(context.error).__name__)

    app = Application.builder().token(token).post_init(initial_sync).build()
    app.add_error_handler(on_error)
    commands = "start demo sample demopack list card changes duplicates history docs goods health skip status import set register vault doclink inbox accept fetch scan review price approve prepare ready submitted result clear".split()
    for cmd in commands:
        app.add_handler(CommandHandler(cmd, service.command))
    app.add_handler(CallbackQueryHandler(service.demo_callback, pattern=r"^demo:"))
    app.add_handler(CallbackQueryHandler(service.clear_callback, pattern=r"^clear:"))
    app.add_handler(CallbackQueryHandler(service.flow_callback, pattern=r"^flow:(fetch|scan|review|price|approve|prepare|ready):\d+$"))
    app.add_handler(CallbackQueryHandler(service.callback, pattern=r"^(docs|goods|work|skip|link|view):\d+$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, service.incoming))
    app.job_queue.run_repeating(service.poll_sources, interval=60, first=2)
    app.job_queue.run_repeating(service.tick, interval=60, first=3)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
