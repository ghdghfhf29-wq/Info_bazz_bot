"""Isolated synthetic demonstration. No external network calls."""
import argparse
import json
import secrets
import tempfile
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from zipfile import ZipFile
from docx import Document
from openpyxl import Workbook
from .core import now, MSK
from .store import Store, dump
from .documents import Vault, within
from .workflow import (set_price, approve_price, save_requirements, requirements_for,
                       check_price_spec, review_fingerprint, historical_chance, market_range,
                       risk_report)

ACTOR = 1001
SCOPE = "Инженерные изыскания"
ENTITY = "ООО «ГеоЛаб» (демо)"
SCENARIOS = [
    ("Инженерно-геологические изыскания для реконструкции цеха", "АО «Северная металлургия»",
     "Bidzaar", "Екатеринбург", 4850000, 36, "Изыскания", "Новый", "high"),
    ("Обследование зданий обогатительной фабрики", "ООО «Медный карьер»",
     "B2B-Center", "Чита", 3250000, 78, "Обследование", "В работе", "medium"),
    ("Лабораторные испытания грунтов, рамочный договор", "АО «ГеоСырьё»",
     "Tender.Pro", "Иркутск", 2100000, 130, "Испытания", "Нужны данные", "low"),
    ("Обследование энергетических объектов", "АО «ЭнергоКонтроль»",
     "РТС-Тендер / ЕИС", "Тюмень", 5780000, 96, "Обследование", "На согласовании", "medium"),
    ("Лабораторные испытания строительных материалов", "ООО «Балтийский терминал»",
     "РТС-Тендер / ЕИС", "Санкт-Петербург", 1650000, 170, "Испытания", "Комплект готов", "high"),
    ("Неразрушающий контроль подкрановых путей", "АО «Промышленный узел»",
     "Bidzaar", "Челябинск", 2980000, 210, "Контроль", "Пропущен", "low"),
]


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def make_doc(path, title, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    doc.add_heading(title, 0)
    doc.add_paragraph("ДЕМО. Вымышленный документ для демонстрации работы бота.")
    for line in lines:
        doc.add_paragraph(line)
    doc.save(path)


class Demo:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        if any(self.root.iterdir()):
            raise ValueError("Для демо нужен новый пустой каталог")
        (self.root / ".tenderbot-demo").write_text("synthetic data only", encoding="utf-8")
        self.store = Store(self.root / "bot.sqlite")
        self.vault = Vault(self.store, self.root / "vault")
        self.lock = threading.RLock()
        self.seed()

    def seed(self):
        root = self.vault.root
        make_doc(root / "forms/application.docx", "Заявка на участие",
                 ["Участник: {{company}}", "Предмет: {{subject}}", "Цена: {{price}} руб.",
                  "Ответственный: {{contact}}"])
        wb = Workbook()
        ws = wb.active
        ws.title = "Расчёт"
        ws.append(["Поле", "Значение"])
        ws.append(["Организация", "{{company}}"])
        ws.append(["Цена", "{{price}}"])
        wb.save(root / "forms/price.xlsx")
        wb.close()
        make_doc(root / "company/experience.docx", "Подтверждение опыта",
                 ["Организация: " + ENTITY, "Договор ДЕМО-001, обследование конструкций, 2025."])
        make_doc(root / "company/license.docx", "Сведения о допуске",
                 ["Организация: " + ENTITY, "Область: " + SCOPE, "Срок: бессрочно."])
        ids = []
        for filename, kind in (("experience.docx", "Опыт"), ("license.docx", "Допуск")):
            ids.append(self.vault.register({"name": kind + " · " + filename, "kind": kind,
                "entity": ENTITY, "scope": SCOPE, "version": "1", "path": "company/" + filename,
                "indefinite": True, "allowed_roles": ["admin"]}))
        history = [{"source": "Демо-история", "procedure": f"H-{i}", "lot": "1",
                    "url": f"https://example.org/demo/history/{i}", "comparable_key": "engineering",
                    "vat_basis": "с НДС", "winner_price": 2800000+i*170000,
                    "submitted_price": 2900000+i*150000, "outcome": "Подписан",
                    "admission": True, "participants": 3+i%4, "rejection_reason": None}
                   for i in range(1, 7)]
        self.store.save_history(history, ACTOR)
        base = now()
        for i, (title, customer, source, region, price, hours, kind, status, quality) in enumerate(SCENARIOS, 1):
            rel = f"incoming/{i}/notice.docx"
            make_doc(root / rel, title, ["Пункт 1. Требуется опыт аналогичных работ.",
                "Пункт 2. Исполнитель предоставляет сведения об оборудовании.",
                "Пункт 3. Оплата после приёмки, обеспечение 2%."])
            card = {"procedure": f"DEMO-{i:04}", "lot": "1", "title": title, "customer": customer,
                    "organizer": "Организатор закупки · демо", "url": f"https://example.org/demo/{i}",
                    "region": region, "work_type": kind, "object": "Промышленный объект",
                    "procedure_type": "Запрос предложений" if i != 5 else "223-ФЗ",
                    "work_period": "60 календарных дней", "price": str(price), "vat": "с НДС",
                    "deadline": (base + timedelta(hours=hours)).astimezone(MSK).isoformat(),
                    "payment": "30 дней после приёмки", "security": "2% от цены",
                    "attachments": [], "demo": True}
            tid, _ = self.store.ingest(source, card)
            criteria = [
                {"text": "Вид работ", "mandatory": True, "status": "подтверждено",
                 "source": "Извещение, п. 1", "evidence": "Профиль компании"},
                {"text": "Опыт аналогичных работ", "mandatory": True,
                 "status": "не подтверждено" if quality == "low" else "подтверждено",
                 "source": "ТЗ, п. 1", "evidence": "Документ опыта № 1" if quality != "low" else ""},
                {"text": "Оборудование", "mandatory": True, "status": "подтверждено",
                 "source": "ТЗ, п. 2", "evidence": "Демо-реестр оборудования"}]
            spec = {"source_files": [rel], "forms": ["forms/application.docx", "forms/price.xlsx"],
                    "values": {"company": ENTITY, "subject": title, "contact": "Демо-специалист"},
                    "document_ids": ids, "entity": ENTITY, "scope": SCOPE, "criteria": criteria,
                    "requirements": criteria, "costs": {"работы": int(price*.55), "логистика": int(price*.05),
                    "финансирование": int(price*.02), "накладные": int(price*.08)},
                    "margin": .15, "offer": int(price*.92), "offer_vat": "с НДС", "cost_vat": "с НДС",
                    "comparable_key": "engineering", "risk_facts": [{"party": "customer",
                    "fact": "Отсрочка оплаты 30 дней", "source": "Договор, п. 3",
                    "checked_at": base.date().isoformat(), "impact": "Учесть финансирование"}]}
            write_json(root / f"requests/{tid}.json", spec)
            self.review(tid, spec)
            if status in ("В работе", "Нужны данные", "Пропущен"):
                self.store.transition(tid, status, ACTOR, "Не подходит профиль" if status == "Пропущен" else None)
            if status in ("На согласовании", "Комплект готов"):
                self.price(tid, spec)
                approve_price(self.store, tid, ACTOR, spec, .15)
                self.prepare(tid, spec)
                if status == "Комплект готов":
                    self.vault.approve_package(tid, ACTOR, spec)
        self.store.set_setting("demo_settings", {"mode": "daily", "time": "09:00", "urgent": True})
        self.store.set_setting("demo_messages", [
            {"type": "system", "text": "Демо-сессия запущена. Все данные вымышлены."},
            {"type": "card", "tid": 1, "text": "Новая срочная закупка"},
            {"type": "digest", "text": "Подборка готова. Откройте карточку для проверки."}])

    def spec(self, tid):
        self.store.tender(tid)
        return json.loads(within(self.vault.root, f"requests/{tid}.json").read_text(encoding="utf-8"))

    def review(self, tid, spec):
        t = self.store.tender(tid)
        ev = self.store.set_evaluation(tid, spec["criteria"], ACTOR)
        ev["risks"] = risk_report(spec.get("risk_facts", []))
        ev["chance"] = historical_chance(spec["criteria"], self.store.history(), spec["comparable_key"],
                                         spec["offer"], spec["offer_vat"])
        with self.store.db() as db:
            db.execute("UPDATE tenders SET evaluation=? WHERE id=?", (dump(ev), tid))
        save_requirements(self.store, tid, spec["requirements"], ACTOR)
        self.store.set_setting(f"review_hash:{tid}", review_fingerprint(spec, t["version"]))

    def price(self, tid, spec):
        return set_price(self.store, tid, spec["costs"], spec["margin"], spec["offer"], ACTOR,
                         spec["offer_vat"], spec["cost_vat"])

    def prepare(self, tid, spec):
        check_price_spec(self.store, tid, spec, .15)
        if self.store.setting(f"review_hash:{tid}") != review_fingerprint(spec, self.store.tender(tid)["version"]):
            raise ValueError("Сначала обновите проверку требований")
        return self.vault.package(tid, ACTOR, spec["forms"], spec["values"], spec["document_ids"],
            requirements_for(self.store, tid), spec["source_files"], actor_role="admin",
            scope=spec["scope"], request_spec=spec, entity=spec["entity"])

    def action(self, tid, action):
        with self.lock:
            spec = self.spec(tid)
            if action == "work":
                self.store.transition(tid, "В работе", ACTOR)
            elif action == "skip":
                self.store.transition(tid, "Пропущен", ACTOR, "Пропущено в демо")
            elif action == "review":
                self.review(tid, spec)
            elif action == "price":
                self.price(tid, spec)
            elif action == "approve":
                approve_price(self.store, tid, ACTOR, spec, .15)
            elif action == "prepare":
                result = self.prepare(tid, spec)
                if result["missing"]:
                    self.message("system", "Пробелы: " + ", ".join(result["missing"]), tid)
            elif action == "ready":
                self.vault.approve_package(tid, ACTOR, spec)
            elif action == "submitted":
                self.store.transition(tid, "Подано", ACTOR, confirmed=True)
            else:
                raise ValueError("Неизвестное действие")
            self.message("action", {"work": "Взято в работу", "skip": "Пропущено", "review": "Требования проверены",
                "price": "Расчёт цены обновлён", "approve": "Цена утверждена", "prepare": "Комплект сформирован",
                "ready": "Комплект подтверждён", "submitted": "Подача подтверждена вручную"}[action], tid)

    def message(self, kind, text, tid=None):
        items = self.store.setting("demo_messages", [])
        items.append({"type": kind, "text": text, "tid": tid, "time": now().astimezone(MSK).strftime("%H:%M")})
        self.store.set_setting("demo_messages", items[-100:])

    def state(self):
        with self.lock:
            rows = self.store.list_tenders(100)
            tenders = []
            for r in rows:
                t = self.store.tender(r["id"])
                spec = self.spec(r["id"])
                meta = self.store.setting(f"package_meta:{r['id']}", {})
                t["demo"] = {"costs": spec["costs"], "margin": spec["margin"], "offer": spec["offer"],
                    "requirements": requirements_for(self.store, r["id"]),
                    "package": bool(meta and t["package_version"] == t["version"]),
                    "files": [Path(p).name for p in spec["source_files"]],
                    "draft": self.store.setting(f"price_draft:{r['id']}")}
                tenders.append(t)
            with self.store.db() as db:
                audit = [dict(r) for r in db.execute("SELECT action,details,created FROM audit ORDER BY id DESC LIMIT 60")]
            return {"tenders": tenders, "documents": self.vault.documents(), "audit": audit,
                    "messages": self.store.setting("demo_messages", []),
                    "settings": self.store.setting("demo_settings"), "time": now().astimezone(MSK).isoformat()}

    def package_bytes(self, tid):
        with self.lock:
            t = self.store.tender(tid)
            meta = self.store.setting(f"package_meta:{tid}", {})
            if not meta or t["status"] not in ("Комплект готов", "Подано") or t["package_version"] != t["version"]:
                raise ValueError("Комплект ещё не подтверждён")
            import hashlib
            data = within(self.vault.root, meta["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != meta["sha256"]:
                raise ValueError("Архив изменён")
            return data

    def update(self, tid):
        with self.lock:
            t = self.store.tender(tid)
            card = {k: v for k, v in t["data"].items() if k != "source_records"}
            from .core import parse_time
            card["deadline"] = (parse_time(card["deadline"]) + timedelta(hours=12)).isoformat()
            rel = f"incoming/{tid}/revision-{t['version']+1}.docx"
            make_doc(self.vault.root / rel, "Изменение извещения", ["Срок подачи продлён на 12 часов."])
            spec = self.spec(tid)
            spec["source_files"].append(rel)
            write_json(self.vault.root / f"requests/{tid}.json", spec)
            self.store.ingest(card["source"], card)
            self.message("system", "Получена новая редакция. Требуется повторная проверка.", tid)

    def change_offer(self, tid, offer):
        from .core import money
        with self.lock:
            spec = self.spec(tid)
            spec["offer"] = str(money(offer))
            write_json(self.vault.root / f"requests/{tid}.json", spec)
            self.message("system", "Предложенная цена изменена. Повторите согласование.", tid)

    def digest(self):
        with self.lock:
            ids = [t["id"] for t in self.store.list_tenders(100) if t["status"] == "Новый"]
            self.message("digest", f"Подборка закупок · новых карточек: {len(ids)}")
            return ids

    def urgent(self):
        from .core import parse_time
        with self.lock:
            if not self.store.setting("demo_settings")["urgent"]:
                raise ValueError("Срочные уведомления выключены")
            ids = []
            for row in self.store.list_tenders(100):
                card = json.loads(row["data"])
                deadline = parse_time(card.get("deadline"))
                if row["status"] == "Новый" and deadline and 0 < (deadline-now()).total_seconds() < 48*3600:
                    ids.append(row["id"])
                    self.message("card", "Срочная закупка", row["id"])
            if not ids:
                self.message("system", "Новых срочных закупок нет")

    def settings(self, data):
        if data.get("mode") not in ("daily", "twice_weekly"):
            raise ValueError("Неизвестный режим")
        from datetime import time
        time.fromisoformat(data["time"])
        with self.lock:
            value = {"mode": data["mode"], "time": data["time"][:5], "urgent": bool(data.get("urgent"))}
            self.store.set_setting("demo_settings", value)
            return value


class DemoServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, directory):
        self.directory = Path(directory)
        self.token = secrets.token_urlsafe(32)
        self.demo = Demo(self.directory / secrets.token_hex(8))
        self.guard = threading.RLock()
        super().__init__(address, Handler)

    def reset(self):
        with self.guard:
            self.demo = Demo(self.directory / secrets.token_hex(8))


class Handler(BaseHTTPRequestHandler):
    server_version = "TenderDemo/1"

    def log_message(self, *_):
        pass

    def trusted_host(self):
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def respond(self, code, body, mime="application/json; charset=utf-8", extra=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        for k,v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.trusted_host():
            return self.respond(403, {"error": "Доступ запрещён"})
        path = urlparse(self.path).path
        with self.server.guard:
            if path == "/api/state":
                return self.respond(200, {**self.server.demo.state(), "token": self.server.token})
            static = {"/": ("index.html", "text/html; charset=utf-8"),
                      "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                      "/style.css": ("style.css", "text/css; charset=utf-8")}
            if path in static:
                name, mime = static[path]
                return self.respond(200, (Path(__file__).parent / "web" / name).read_bytes(), mime)
            if path.startswith("/api/package/"):
                try:
                    tid = int(path.rsplit("/", 1)[1])
                    data = self.server.demo.package_bytes(tid)
                    return self.respond(200, data, "application/zip",
                                        {"Content-Disposition": f'attachment; filename="demo-package-{tid}.zip"'})
                except (ValueError, OSError):
                    return self.respond(400, {"error": "Комплект недоступен"})
            if path.startswith("/api/original/"):
                try:
                    tid = int(path.rsplit("/", 1)[1])
                    spec = self.server.demo.spec(tid)
                    path = self.server.demo.vault.input_path(spec["source_files"][0], ("incoming",))
                    return self.respond(200, path.read_bytes(), "application/octet-stream",
                        {"Content-Disposition": f'attachment; filename="demo-notice-{tid}.docx"'})
                except (ValueError, KeyError, IndexError, OSError):
                    return self.respond(400, {"error": "Извещение недоступно"})
            if path.startswith("/api/document/"):
                try:
                    ident = int(path.rsplit("/", 1)[1])
                    vault = self.server.demo.vault
                    if not vault.can_access(ident, ACTOR, "admin"):
                        raise ValueError()
                    return self.respond(200, vault.snapshot(ident).read_bytes(),
                         "application/octet-stream", {"Content-Disposition": f'attachment; filename="demo-document-{ident}.docx"'})
                except (ValueError, OSError):
                    return self.respond(400, {"error": "Документ недоступен"})
        return self.respond(404, {"error": "Страница не найдена"})

    def do_POST(self):
        import hmac
        if not self.trusted_host() or not hmac.compare_digest(self.headers.get("X-Demo-Token", ""), self.server.token):
            return self.respond(403, {"error": "Доступ запрещён"})
        origin = self.headers.get("Origin")
        if origin and origin != "http://" + self.headers["Host"]:
            return self.respond(403, {"error": "Недопустимый источник"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                raise ValueError("Некорректный размер запроса")
            data = json.loads(self.rfile.read(size))
            path = urlparse(self.path).path
            with self.server.guard:
                if path == "/api/action":
                    self.server.demo.action(int(data["id"]), data["action"])
                elif path == "/api/update":
                    self.server.demo.update(int(data["id"]))
                elif path == "/api/offer":
                    self.server.demo.change_offer(int(data["id"]), data["offer"])
                elif path == "/api/settings":
                    self.server.demo.settings(data)
                elif path == "/api/reset":
                    self.server.reset()
                elif path == "/api/digest":
                    demo = self.server.demo
                    demo.digest()
                elif path == "/api/urgent":
                    self.server.demo.urgent()
                else:
                    return self.respond(404, {"error": "Неизвестная команда"})
                return self.respond(200, {"ok": True})
        except (ValueError, KeyError, TypeError, OSError) as exc:
            return self.respond(400, {"error": str(exc)[:300]})


def main():
    parser = argparse.ArgumentParser(description="Локальное демо тендерного бота")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--seed-dir", help="Создать демоданные в новом пустом каталоге и выйти")
    args = parser.parse_args()
    if args.seed_dir:
        Demo(args.seed_dir)
        print("Демоданные созданы")
        return
    with tempfile.TemporaryDirectory(prefix="tenderbot-demo-") as tmp:
        with DemoServer(("127.0.0.1", args.port), tmp) as server:
            print(f"Демо открыто на http://127.0.0.1:{server.server_address[1]}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
