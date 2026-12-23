import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from .core import canonical_hash, now, STATUSES, evaluate, parse_time, matches


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS id_sequences(name TEXT PRIMARY KEY, value INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS tenders(id INTEGER PRIMARY KEY, common_id TEXT UNIQUE,
                data TEXT NOT NULL, digest TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'Новый', owner INTEGER, reason TEXT,
                evaluation TEXT, price TEXT, package_version INTEGER, approved_by INTEGER,
                archived INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS tenders_title_fold_idx
                ON tenders(casefold_text(json_extract(data, '$.title')));
            CREATE INDEX IF NOT EXISTS tenders_customer_fold_idx
                ON tenders(casefold_text(json_extract(data, '$.customer')));
            CREATE TABLE IF NOT EXISTS identities(source TEXT, procedure TEXT, lot TEXT,
                tender_id INTEGER REFERENCES tenders(id), PRIMARY KEY(source,procedure,lot));
            CREATE TABLE IF NOT EXISTS possible_duplicates(tender_id INTEGER, other_id INTEGER,
                reason TEXT, PRIMARY KEY(tender_id,other_id));
            CREATE TABLE IF NOT EXISTS revisions(tender_id INTEGER, version INTEGER, data TEXT,
                received TEXT, PRIMARY KEY(tender_id,version));
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, tender_id INTEGER,
                kind TEXT, version INTEGER, payload TEXT, created TEXT,
                UNIQUE(tender_id,kind,version));
            CREATE TABLE IF NOT EXISTS deliveries(event_id INTEGER, user_id INTEGER,
                sent TEXT, PRIMARY KEY(event_id,user_id));
            CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, name TEXT, kind TEXT,
                entity TEXT, expires TEXT, version TEXT, scope TEXT, owner TEXT, path TEXT,
                starts TEXT, role TEXT);
            CREATE TABLE IF NOT EXISTS requirements(id INTEGER PRIMARY KEY, tender_id INTEGER,
                version INTEGER, data TEXT);
            CREATE TABLE IF NOT EXISTS source_health(source TEXT PRIMARY KEY, success TEXT,
                error TEXT, failures INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, actor TEXT, action TEXT,
                details TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS packages(id INTEGER PRIMARY KEY, tender_id INTEGER,
                version INTEGER, price TEXT, path TEXT, created TEXT, approved_by INTEGER);
            CREATE TABLE IF NOT EXISTS scheduled(key TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS history(source TEXT, procedure TEXT, lot TEXT, data TEXT,
                PRIMARY KEY(source,procedure,lot));
            CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY, actor INTEGER, text TEXT, url TEXT,
                created TEXT, imported INTEGER DEFAULT 0);
            """)
            db.execute("INSERT INTO id_sequences(name,value) SELECT 'tenders',COALESCE(MAX(id),0) FROM tenders "
                       "WHERE true ON CONFLICT(name) DO UPDATE SET value=MAX(value,excluded.value)")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tenders)")}
            if "archived" not in columns:
                db.execute("ALTER TABLE tenders ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.create_function("casefold_text", 1,
                           lambda value: str(value or "").strip().casefold(), deterministic=True)
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def setting(self, key, default=None):
        with self.db() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, dump(value)))

    def audit(self, actor, action, details):
        with self.db() as db:
            db.execute("INSERT INTO audit(actor,action,details,created) VALUES (?,?,?,?)",
                       (str(actor), action, dump(details), now().isoformat()))

    def ingest(self, source, card):
        card = dict(card)
        procedure = str(card.get("procedure") or "").strip()
        if not procedure or not card.get("url") or not card.get("title"):
            raise ValueError("Нужны procedure, url и title")
        parse_time(card.get("deadline"))
        lot = str(card.get("lot") or "0")
        card["source"] = source
        card["procedure"], card["lot"] = procedure, lot
        # Only a verified cross-platform identifier may merge records.
        common = card.get("verified_common_id")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            ident = db.execute("SELECT tender_id FROM identities WHERE source=? AND procedure=? AND lot=?",
                               (source, procedure, lot)).fetchone()
            shared = db.execute("SELECT id FROM tenders WHERE common_id=?", (common,)).fetchone() if common else None
            tid = ident[0] if ident else shared[0] if shared else None
            if ident and shared and ident[0] != shared[0]:
                raise ValueError("Конфликт подтверждённых идентификаторов")
            if tid:
                old = db.execute("SELECT * FROM tenders WHERE id=?", (tid,)).fetchone()
                prior = json.loads(old["data"])
                sources = dict(prior.get("source_records", {}))
            else:
                prior, sources = {}, {}
            key = dump([source, procedure, lot])
            sources[key] = card
            # Retain source records and all links. The most recently imported record supplies display fields.
            if tid and prior.get("source_records", {}).get(key) == card:
                return tid, False
            merged = dict(card, source_records=sources)
            digest = canonical_hash(merged)
            if tid:
                version = old["version"] + 1
                db.execute("UPDATE tenders SET data=?,digest=?,version=?,evaluation=NULL,approved_by=NULL,price=NULL,package_version=NULL,"
                           "status=CASE WHEN status IN ('Комплект готов','На согласовании') THEN 'Нужны данные' ELSE status END WHERE id=?",
                           (dump(merged), digest, version, tid))
                changes = [field for field in sorted(set(prior) | set(card))
                           if field != "source_records" and prior.get(field) != card.get(field)]
                kind = "Отмена" if str(card.get("status", "")).casefold() in ("отменён", "отменен", "отменена", "cancelled") else "Изменение"
            else:
                tid = db.execute("UPDATE id_sequences SET value=value+1 WHERE name='tenders' RETURNING value").fetchone()[0]
                db.execute("INSERT INTO tenders(id,common_id,data,digest) VALUES (?,?,?,?)", (tid, common, dump(merged), digest))
                version, kind = 1, "Новый"
                title_key = str(card["title"]).strip().casefold()
                title_matches = db.execute(
                    "SELECT id FROM tenders WHERE id<>? AND casefold_text(json_extract(data, '$.title'))=?",
                    (tid, title_key)).fetchall()
                duplicate_ids = {row["id"]: "Название" for row in title_matches}
                customer_key = str(card.get("customer") or "").strip().casefold()
                if customer_key:
                    customer_matches = db.execute(
                        "SELECT id FROM tenders WHERE id<>? AND casefold_text(json_extract(data, '$.customer'))=?",
                        (tid, customer_key)).fetchall()
                    for row in customer_matches:
                        duplicate_ids.setdefault(row["id"], "Заказчик")
                for other_id, reason in duplicate_ids.items():
                    db.execute("INSERT OR IGNORE INTO possible_duplicates VALUES (?,?,?)",
                               (tid, other_id, reason))
            db.execute("INSERT OR IGNORE INTO identities VALUES (?,?,?,?)", (source, procedure, lot, tid))
            db.execute("INSERT INTO revisions VALUES (?,?,?,?)", (tid, version, dump(merged), now().isoformat()))
            db.execute("INSERT OR IGNORE INTO events(tender_id,kind,version,payload,created) VALUES (?,?,?,?,?)",
                       (tid, kind, version, dump({"source": source, "changed_fields": changes if tid and version > 1 else []}), now().isoformat()))
            return tid, True

    def source_identities(self, source):
        with self.db() as db:
            return {(row["procedure"], row["lot"]) for row in db.execute(
                "SELECT procedure,lot FROM identities WHERE source=?", (source,))}

    def tender(self, tid):
        with self.db() as db:
            row = db.execute("SELECT * FROM tenders WHERE id=?", (tid,)).fetchone()
        if not row:
            raise ValueError("Тендер не найден")
        out = dict(row)
        out["data"] = json.loads(out["data"])
        out["evaluation"] = json.loads(out["evaluation"]) if out["evaluation"] else None
        return out

    def list_tenders(self, limit=15):
        with self.db() as db:
            return [dict(r) for r in db.execute(
                "SELECT id,status,data,version FROM tenders WHERE archived=0 ORDER BY id DESC LIMIT ?", (limit,))]

    def clear_parsed_tenders(self):
        """Remove live parsed records while keeping demo cards and their data."""
        with self.db() as db:
            rows = db.execute("SELECT id,data FROM tenders").fetchall()
            tender_ids = []
            demo_count = 0
            for row in rows:
                try:
                    is_demo = bool(json.loads(row["data"]).get("demo"))
                except (TypeError, ValueError):
                    is_demo = False
                if is_demo:
                    demo_count += 1
                else:
                    tender_ids.append(row["id"])

            history_rows = db.execute("SELECT rowid,source,data FROM history").fetchall()
            history_ids = []
            for row in history_rows:
                try:
                    record = json.loads(row["data"])
                except (TypeError, ValueError):
                    record = {}
                source = str(row["source"] or "").casefold()
                if not record.get("demo") and not source.startswith(("демо", "demo")):
                    history_ids.append(row["rowid"])

            if tender_ids:
                db.execute("CREATE TEMP TABLE clear_tender_ids (id INTEGER PRIMARY KEY)")
                db.executemany("INSERT INTO clear_tender_ids VALUES (?)", ((tid,) for tid in tender_ids))
                db.execute("DELETE FROM deliveries WHERE event_id IN "
                           "(SELECT id FROM events WHERE tender_id IN (SELECT id FROM clear_tender_ids))")
                db.execute("DELETE FROM events WHERE tender_id IN (SELECT id FROM clear_tender_ids)")
                db.execute("DELETE FROM possible_duplicates WHERE tender_id IN (SELECT id FROM clear_tender_ids) "
                           "OR other_id IN (SELECT id FROM clear_tender_ids)")
                for table in ("identities", "revisions", "requirements", "packages"):
                    db.execute(f"DELETE FROM {table} WHERE tender_id IN (SELECT id FROM clear_tender_ids)")
                db.execute("DELETE FROM tenders WHERE id IN (SELECT id FROM clear_tender_ids)")
                db.execute("DELETE FROM settings WHERE key IN "
                           "(SELECT 'files:' || id FROM clear_tender_ids) OR key IN "
                           "(SELECT 'review_hash:' || id FROM clear_tender_ids)")

            if history_ids:
                marks = ",".join("?" for _ in history_ids)
                db.execute(f"DELETE FROM history WHERE rowid IN ({marks})", history_ids)

            return {"tenders": len(tender_ids), "demo": demo_count, "history": len(history_ids)}

    def archive_irrelevant_tenders(self, source, filters):
        """Hide unworked off-topic cards from one live source, keeping their data recoverable."""
        archived, restored = [], []
        with self.db() as db:
            rows = db.execute(
                "SELECT id,status,owner,archived,data FROM tenders WHERE json_extract(data, '$.source')=?",
                (source,)).fetchall()
            for row in rows:
                card = json.loads(row["data"])
                if card.get("demo"):
                    continue
                eligible = ((row["status"] == "Новый" and row["owner"] is None)
                            or row["status"] == "Пропущен")
                should_archive = eligible and not matches(card, filters)
                if should_archive and not row["archived"]:
                    db.execute("UPDATE tenders SET archived=1 WHERE id=?", (row["id"],))
                    archived.append(row["id"])
                elif not should_archive and row["archived"]:
                    db.execute("UPDATE tenders SET archived=0 WHERE id=?", (row["id"],))
                    restored.append(row["id"])
        return {"archived": archived, "restored": restored}

    def transition(self, tid, status, actor, reason=None, confirmed=False):
        if status not in STATUSES:
            raise ValueError("Неизвестный статус")
        if status in ("Подано", "Итог") and not confirmed:
            raise ValueError("Нужно подтверждение сотрудника")
        if status == "Пропущен" and not reason:
            raise ValueError("Укажите причину")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM tenders WHERE id=?", (tid,)).fetchone()
            if not row:
                raise ValueError("Тендер не найден")
            if status == "Подано" and row["status"] not in ("Комплект готов", "Подано"):
                raise ValueError("Сначала подтвердите комплект")
            if status == "Итог" and row["status"] not in ("Подано", "Итог"):
                raise ValueError("Сначала подтвердите подачу")
            if status == "Комплект готов" and (row["package_version"] != row["version"] or not row["approved_by"]
                or not row["evaluation"] or evaluate(json.loads(row["evaluation"])["criteria"])["blocked"]
                or evaluate(json.loads(row["evaluation"])["criteria"])["pending"]):
                raise ValueError("Комплект или обязательные требования не подтверждены")
            db.execute("UPDATE tenders SET status=?,owner=CASE WHEN ?='В работе' THEN ? ELSE COALESCE(owner,?) END,reason=? WHERE id=?",
                       (status, status, actor, actor, reason, tid))
            if status in ("В работе", "Нужны данные", "Пропущен"):
                db.execute("UPDATE tenders SET package_version=NULL WHERE id=?", (tid,))
        self.audit(actor, "status", {"id": tid, "status": status, "reason": reason})

    def set_evaluation(self, tid, criteria, actor):
        self.tender(tid)
        result = evaluate(criteria)
        with self.db() as db:
            db.execute("UPDATE tenders SET evaluation=?,package_version=NULL,status=CASE WHEN status IN ('Комплект готов','На согласовании') THEN 'Нужны данные' ELSE status END WHERE id=?", (dump(result), tid))
        self.audit(actor, "evaluation", {"id": tid, "result": result})
        return result

    def health(self, source, error=None):
        with self.db() as db:
            if error is None:
                db.execute("INSERT INTO source_health VALUES (?,?,NULL,0) ON CONFLICT(source) DO UPDATE SET success=excluded.success,error=NULL,failures=0",
                           (source, now().isoformat()))
            else:
                db.execute("INSERT INTO source_health VALUES (?,NULL,?,1) ON CONFLICT(source) DO UPDATE SET error=excluded.error,failures=failures+1",
                           (source, str(error)[:200]))

    def health_rows(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM source_health")]

    def events(self, user):
        with self.db() as db:
            return [dict(r) for r in db.execute("""SELECT e.*,t.status,t.data,t.owner FROM events e JOIN tenders t ON t.id=e.tender_id
               LEFT JOIN deliveries d ON d.event_id=e.id AND d.user_id=?
               WHERE d.sent IS NULL ORDER BY e.id""", (user,))]

    def delivered(self, event, user):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?,?)", (event, user, now().isoformat()))

    def event(self, tid, kind, version):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO events(tender_id,kind,version,payload,created) VALUES (?,?,?,?,?)",
                       (tid, kind, version, "{}", now().isoformat()))

    def once(self, key):
        with self.db() as db:
            return bool(db.execute("INSERT OR IGNORE INTO scheduled VALUES (?)", (key,)).rowcount)

    def save_history(self, rows, actor):
        if not isinstance(rows, list):
            raise ValueError("Нужен массив процедур")
        for row in rows:
            if not all(row.get(k) for k in ("source", "procedure", "url")):
                raise ValueError("Нужны источник, номер и ссылка")
        with self.db() as db:
            for row in rows:
                db.execute("INSERT OR REPLACE INTO history VALUES (?,?,?,?)",
                           (row["source"], str(row["procedure"]), str(row.get("lot") or "0"), dump(row)))
        self.audit(actor, "history_import", {"count": len(rows)})

    def history(self):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT data FROM history")]
