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
from .sources import check_source
from .workflow import (card_text, set_price, approve_price, save_requirements, requirements_for,
                       reminders, save_attachments, win_chance, assess_card, risk_report, market_range, historical_chance, check_price_spec, review_fingerprint)

log = logging.getLogger("tenderbot")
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

    def allowed(self, uid, permission):
        role = (self.config("users") or {}).get(str(uid))
        return permission in ROLES.get(role, set())

    def load_json(self, path):
        return json.loads(within(self.vault.root, path).read_text(encoding="utf-8"))

    def spec(self, tid):
        return self.load_json(f"requests/{tid}.json")

    async def authorize(self, update, permission):
        uid = update.effective_user.id if update.effective_user else None
        # Restrict all interactions to private chats.
        if not update.effective_chat or update.effective_chat.type != "private" or not self.allowed(uid, permission):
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

    def buttons(self, tid):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("Документы", callback_data=f"docs:{tid}"),
             InlineKeyboardButton("Готовим заявку", callback_data=f"work:{tid}")],
            [InlineKeyboardButton("Пропустить", callback_data=f"skip:{tid}"),
             InlineKeyboardButton("Открыть на площадке", callback_data=f"link:{tid}")]
        ])

    async def send_card(self, bot, uid, tid):
        await self.send_text(bot, uid, card_text(self.store.tender(tid)), self.buttons(tid))

    async def command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        cmd = update.effective_message.text.split()[0].split("@")[0].lstrip("/")
        permissions = {"start":"read", "list":"read", "card":"read", "docs":"read", "health":"read",
                       "skip":"work", "status":"work", "import":"admin", "set":"admin", "register":"admin",
                       "demo":"read", "sample":"read", "history":"review", "changes":"read", "duplicates":"review", "vault":"read", "doclink":"read", "inbox":"work", "accept":"review", "fetch":"review", "scan":"review", "review":"review", "price":"review", "approve":"approve",
                       "prepare":"review", "ready":"approve", "submitted":"sign", "result":"sign"}
        if not await self.authorize(update, permissions.get(cmd, "read")):
            return
        uid = update.effective_user.id
        args = context.args
        reply = update.effective_message.reply_text
        try:
            if cmd == "start":
                await reply("Тендеры\n/list — последние карточки\n/card ID — карточка\n/docs ID — документы\n"
                            "/skip ID причина — пропустить\n/status ID статус — изменить статус\n/health — источники\n"
                            "/fetch ID — скачать доступные вложения\n/scan ID — извлечь требования\n/review ID — загрузить проверку из хранилища\n"
                            "/price ID — рассчитать цену\n/prepare ID — собрать комплект\n"
                            "/approve ID — утвердить цену\n/ready ID — подтвердить комплект\n"
                            "/submitted ID — подтвердить подачу\n/result ID — подтвердить итог\n"
                            "/vault — доступные документы\n/doclink ID — защищённая ссылка\n/set раздел файл.json — настройки\n/register файл.json — документ\n/import файл.json — импорт")
                return
            if cmd == "list":
                rows = self.store.list_tenders()
                await reply("\n".join(f"#{r['id']} {json.loads(r['data'])['title']} · {r['status']}" for r in rows) or "Карточек нет")
                return
            if cmd == "health":
                await self.send_text(context.bot, uid, json.dumps(self.store.health_rows(), ensure_ascii=False, indent=2) or "Проверок ещё не было")
                return
            if cmd in ("demo", "sample"):
                if not self.cfg.get("demo_mode"):
                    await reply("Демо-режим выключен")
                    return
                if cmd == "demo":
                    await reply("Демо тендерного бота\n/list — вымышленные закупки\n/card 1 — карточка\n"
                                "/sample 1 — текст извещения\n/review 1 — проверка требований\n"
                                "/price 1 — расчёт цены\n/approve 1 — согласование\n"
                                "/prepare 1 — сборка\n/ready 1 — подтверждение")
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
            elif cmd == "skip":
                self.store.transition(tid, "Пропущен", uid, " ".join(args[1:]))
                await reply("Пропущен")
            elif cmd == "status":
                status = " ".join(args[1:])
                if status not in ("В работе", "Нужны данные", "На согласовании"):
                    raise ValueError("Доступны В работе, Нужны данные, На согласовании")
                self.store.transition(tid, status, uid)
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
                        candidates.extend(requirement_candidates(self.vault.input_path(file, ("originals", "incoming")), ocr=spec.get("ocr", False)))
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
                await reply(result["recommendation"])
            elif cmd == "price":
                spec = self.spec(tid)
                result = set_price(self.store, tid, spec["costs"], spec.get("margin", self.config("company")["margin"]), spec["offer"], uid,
                                   offer_vat=spec.get("offer_vat"), cost_vat=spec.get("cost_vat"))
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
                await reply("Цена утверждена " + result["offer"])
            elif cmd == "prepare":
                spec = self.spec(tid)
                check_price_spec(self.store, tid, spec, (self.config("company") or {}).get("margin"))
                if self.store.setting(f"review_hash:{tid}") != review_fingerprint(spec, t["version"]):
                    raise ValueError("Требования изменились. Повторите /review")
                downloaded = [f["path"] for f in self.store.setting(f"files:{tid}", []) if "path" in f]
                result = self.vault.package(tid, uid, spec.get("forms", []), spec.get("values", {}),
                                            spec.get("document_ids", []), requirements_for(self.store, tid), spec.get("source_files", downloaded),
                                            actor_role=(self.config("users") or {}).get(str(uid)), scope=spec.get("scope"), request_spec=spec, entity=spec.get("entity"))
                await reply("Комплект в хранилище\n" + result["path"] + "\nПробелы: " + (", ".join(result["missing"]) or "нет"))
            elif cmd == "ready":
                self.vault.approve_package(tid, uid, self.spec(tid))
                await reply("Комплект подтверждён")
            elif cmd in ("submitted", "result"):
                status = "Подано" if cmd == "submitted" else "Итог"
                self.store.transition(tid, status, uid, confirmed=True)
                await reply("Подтверждено " + status)
        except (ValueError, KeyError, IndexError, OSError, TypeError) as exc:
            await reply("Не удалось выполнить. " + str(exc)[:400])

    def documents_text(self, t):
        d = t["data"]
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

    async def callback(self, update, context):
        q = update.callback_query
        try:
            action, raw = q.data.split(":")
            tid = int(raw)
            if action not in {"docs", "work", "skip", "link", "view"}:
                return
            if not await self.authorize(update, "work" if action in ("work", "skip") else "read"):
                return
            await q.answer()
            uid = update.effective_user.id
            t = self.store.tender(tid)
            if action == "view":
                await self.send_card(context.bot, uid, tid)
            elif action == "work":
                self.store.transition(tid, "В работе", uid)
                await context.bot.send_message(uid, f"Тендер #{tid} в работе. Документы и требования подготовьте через /scan {tid}")
            elif action == "skip":
                await context.bot.send_message(uid, f"Укажите причину командой /skip {tid} причина")
            elif action == "docs":
                await self.send_text(context.bot, uid, self.documents_text(t))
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
                ok = await check_source(self.store, name, cfg, admins, self.config("company"), self.vault)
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
                            if not matches(card, self.config("filters") or {}):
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
    # Avoid HTTP debug logs containing Telegram bot tokens.
    logging.getLogger("httpx").setLevel(logging.CRITICAL)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Задайте TELEGRAM_BOT_TOKEN")
    service = Service()
    app = Application.builder().token(token).build()
    commands = "start demo sample list card changes duplicates history docs health skip status import set register vault doclink inbox accept fetch scan review price approve prepare ready submitted result".split()
    for cmd in commands:
        app.add_handler(CommandHandler(cmd, service.command))
    app.add_handler(CallbackQueryHandler(service.callback, pattern=r"^(docs|work|skip|link|view):\d+$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, service.incoming))
    app.job_queue.run_repeating(service.poll_sources, interval=60, first=2)
    app.job_queue.run_repeating(service.tick, interval=60, first=3)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
