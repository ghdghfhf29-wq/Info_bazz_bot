"""Local corporate storage, document extraction and application packages."""
from datetime import date
from pathlib import Path
import json
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from docx import Document
from openpyxl import load_workbook
from pypdf import PdfReader
from .core import safe_name, now, evaluate


def within(root, relative):
    root = Path(root).resolve()
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Путь выходит за пределы хранилища")
    return target


def extract(path, ocr=False):
    path = Path(path)
    ext = path.suffix.lower()
    if ext == ".pdf":
        pages = PdfReader(path).pages
        result = []
        for i, page in enumerate(pages, 1):
            result.append({"location": f"стр. {i}", "text": page.extract_text() or ""})
        if ocr and any(not p["text"].strip() for p in result):
            if not shutil.which("pdftoppm") or not shutil.which("tesseract"):
                raise ValueError("Для OCR нужны pdftoppm и tesseract")
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run(["pdftoppm", "-png", "-r", "150", str(path.resolve()), tmp+"/page"],
                               check=True, timeout=180, capture_output=True)
                images = sorted(Path(tmp).glob("page-*.png"))
                for idx, image in enumerate(images):
                    if idx < len(result) and not result[idx]["text"].strip():
                        out = subprocess.run(["tesseract", str(image), "stdout", "-l", "rus+eng"],
                                             check=True, timeout=90, capture_output=True)
                        result[idx]["text"] = out.stdout.decode("utf-8")
                        result[idx]["review"] = True
        return result
    if ext == ".docx":
        doc = Document(path)
        result = [{"location": f"абзац {i}", "text": p.text} for i,p in enumerate(doc.paragraphs, 1)]
        for ti, table in enumerate(doc.tables, 1):
            for ri, row in enumerate(table.rows, 1):
                for ci, cell in enumerate(row.cells, 1):
                    result.append({"location": f"таблица {ti}, строка {ri}, ячейка {ci}", "text": cell.text})
        return result
    if ext == ".xlsx":
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            return [{"location": f"{sheet.title}!{cell.coordinate}", "text": str(cell.value)}
                    for sheet in book for row in sheet for cell in row if cell.value is not None]
        finally:
            book.close()
    raise ValueError(f"Формат {ext} не поддерживается")


def requirement_candidates(path, ocr=False):
    # Candidate extraction requires human review before use in a decision.
    items = []
    for part in extract(path, ocr):
        if not part["text"].strip():
            items.append({"file": Path(path).name, "location": part["location"],
                          "error": "Нет извлечённого текста", "mandatory": None,
                          "status": "не подтверждено", "review": True})
        for line in part["text"].splitlines():
            if re.search(r"должен|обязан|необходимо|требован|обязател|наличи[ея]|допуск|аккредитац", line, re.I):
                items.append({"text": line.strip(), "location": part["location"], "file": Path(path).name,
                              "mandatory": None, "status": "не подтверждено", "review": True})
    return items


def replace_paragraph(paragraph, values):
    # Replace placeholders even when Word splits them across formatting runs.
    for key, value in values.items():
        token = "{{" + key + "}}"
        while True:
            runs = paragraph.runs
            text = "".join(r.text for r in runs)
            start = text.find(token)
            if start < 0:
                break
            if token in str(value):
                raise ValueError("Значение содержит исходный маркер")
            end = start + len(token)
            pos = 0
            inserted = False
            for run in runs:
                old = run.text
                a, b = pos, pos + len(old)
                if b > start and a < end:
                    left = old[:max(0, start-a)]
                    right = old[max(0, end-a):] if end < b else ""
                    run.text = left + (str(value) if not inserted else "") + right
                    inserted = True
                pos = b


def fill_form(src, dest, values, fields=None):
    src, dest = Path(src), Path(dest)
    missing = set()
    values = {key: value for key, value in values.items() if value is not None}
    fields = fields or {}
    if not isinstance(fields, dict):
        raise ValueError("Карта полей формы должна быть объектом")
    found = False
    pattern = re.compile(r"\{\{([^{}]+)\}\}")
    if src.suffix.lower() == ".docx":
        doc = Document(src)
        paragraphs = list(doc.paragraphs)
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    paragraphs.extend(cell.paragraphs)
        for section in doc.sections:
            paragraphs.extend(section.header.paragraphs)
            paragraphs.extend(section.footer.paragraphs)
        for p in paragraphs:
            found = found or bool(pattern.search(p.text))
            missing.update(k for k in pattern.findall(p.text) if k not in values)
            replace_paragraph(p, values)
        for locator, key in fields.items():
            if key not in values or values[key] is None:
                missing.add(str(key))
                continue
            try:
                parts = locator.split(":")
                if parts[0] == "paragraph" and len(parts) == 2:
                    index = int(parts[1])
                    if index < 1:
                        raise ValueError()
                    target = doc.paragraphs[index - 1]
                elif parts[0] == "table" and len(parts) == 4:
                    ti, ri, ci = (int(n) for n in parts[1:])
                    if min(ti, ri, ci) < 1:
                        raise ValueError()
                    target = doc.tables[ti - 1].rows[ri - 1].cells[ci - 1].paragraphs[0]
                else:
                    raise ValueError()
                # Preserve paragraph formatting and any remaining runs.
                if target.runs:
                    target.runs[0].text = str(values[key])
                    for run in target.runs[1:]:
                        run.text = ""
                else:
                    target.add_run(str(values[key]))
                found = True
            except (ValueError, IndexError, TypeError):
                missing.add(f"Проверьте поле {locator}")
        doc.save(dest)
    elif src.suffix.lower() == ".xlsx":
        book = load_workbook(src)
        for sheet in book:
            for row in sheet:
                for cell in row:
                    if cell.data_type == "f" or not isinstance(cell.value, str):
                        continue
                    found = found or bool(pattern.search(cell.value))
                    missing.update(k for k in pattern.findall(cell.value) if k not in values)
                    if pattern.fullmatch(cell.value) and (k := pattern.fullmatch(cell.value).group(1)) in values:
                        value = values[k]
                        cell.value = value if not (isinstance(value, str) and value.startswith("=")) else "'" + value
                    else:
                        text = pattern.sub(lambda m: str(values.get(m.group(1), m.group(0))), cell.value)
                        cell.value = "'" + text if text.startswith("=") else text
        for locator, key in fields.items():
            if key not in values or values[key] is None:
                missing.add(str(key))
                continue
            try:
                sheet, coordinate = locator.rsplit("!", 1)
                cell = book[sheet][coordinate]
                if not hasattr(cell, "value") or cell.data_type == "f":
                    raise ValueError()
                cell.value = values[key]
                if isinstance(values[key], str) and values[key].startswith("="):
                    cell.data_type = "s"
                found = True
            except (ValueError, KeyError, TypeError, AttributeError):
                missing.add(f"Проверьте поле {locator}")
        book.save(dest)
        book.close()
    else:
        shutil.copy2(src, dest)
        missing.add("Ручное заполнение неподдерживаемой формы")
    if not found:
        missing.add(f"Форма {src.name} требует ручной проверки")
    return sorted(missing)


class Vault:
    def __init__(self, store, root):
        self.store, self.root = store, Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def register(self, item):
        path = within(self.root, item["path"])
        if not path.is_file():
            raise ValueError("Файл отсутствует")
        for field in ("name", "kind", "entity", "version", "scope"):
            if not item.get(field):
                raise ValueError(f"Не заполнено {field}")
        for field in ("starts", "expires"):
            if item.get(field):
                date.fromisoformat(item[field])
        if item.get("starts") and item.get("expires") and item["starts"] > item["expires"]:
            raise ValueError("Некорректный период действия")
        roles = item.get("allowed_roles", ["admin"])
        users = item.get("allowed_users", [])
        if not isinstance(roles, list) or not isinstance(users, list):
            raise ValueError("Некорректные права доступа")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        archive = within(self.root, f".versions/{digest}{path.suffix.lower()}")
        archive.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not archive.exists():
            shutil.copyfile(path, archive)
            archive.chmod(0o600)
        fields = ("name", "kind", "entity", "expires", "version", "scope", "owner", "path", "starts", "role")
        with self.store.db() as db:
            cur = db.execute("INSERT INTO documents(name,kind,entity,expires,version,scope,owner,path,starts,role) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             tuple(item.get(k) for k in fields))
            ident = cur.lastrowid
            db.execute("INSERT INTO settings VALUES (?,?)", (f"doc_meta:{ident}", json.dumps({
                "sha256": digest, "snapshot": str(archive.relative_to(self.root)),
                "allowed_roles": roles, "allowed_users": [str(u) for u in users],
                "corporate_url": item.get("corporate_url"), "indefinite": item.get("indefinite") is True
            }, ensure_ascii=False)))
        return ident

    def can_access(self, docid, actor, role):
        meta = self.store.setting(f"doc_meta:{docid}", {})
        return bool(meta and (str(actor) in meta.get("allowed_users", []) or role in meta.get("allowed_roles", [])))

    def snapshot(self, docid):
        meta = self.store.setting(f"doc_meta:{docid}", {})
        if not meta.get("snapshot"):
            raise ValueError("Нет сохранённой версии документа")
        path = within(self.root, meta["snapshot"])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != meta["sha256"]:
            raise ValueError("Сохранённая версия повреждена")
        return path

    def documents(self):
        with self.store.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM documents ORDER BY id")]

    def valid(self, doc, on_date):
        day = date.fromisoformat(on_date)
        return (not doc.get("starts") or date.fromisoformat(doc["starts"]) <= day) and (
            not doc.get("expires") or date.fromisoformat(doc["expires"]) >= day)

    def input_path(self, relative, allowed):
        path = within(self.root, relative)
        parts = path.relative_to(self.root).parts
        if len(parts) < 2 or parts[0] not in allowed:
            raise ValueError("Недопустимая папка входного файла")
        return path

    def package(self, tid, actor, form_paths=(), values=None, doc_ids=(), requirements=(), source_files=(), actor_role=None, scope=None, request_spec=None, entity=None):
        tender = self.store.tender(tid)
        if not tender.get("price"):
            raise ValueError("Сначала согласуйте цену")
        values = dict(values or {})
        values["price"] = tender["price"]
        deadline = tender["data"].get("deadline")
        day = deadline[:10] if deadline else now().date().isoformat()
        base = within(self.root, f"packages/{tid}/v{tender['version']}")
        base.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="pack-", dir=base))
        missing, inventory = [], []
        if not source_files:
            missing.append("Исходные документы закупки не приложены")
        if doc_ids and (not scope or not entity):
            missing.append("Не указана область применения или юрлицо документов")
        if not form_paths:
            missing.append("Формы заказчика не указаны")
        for i, rel in enumerate(source_files):
            src = self.input_path(rel, ("originals", "incoming"))
            if not src.is_file():
                missing.append(f"Исходный файл {rel} недоступен")
                continue
            dest = folder / f"source-{i+1}-{safe_name(src.name)}"
            shutil.copy2(src, dest)
            inventory.append({"source": rel, "file": dest.name})
        form_inputs = []
        for i, form in enumerate(form_paths):
            rel = form["path"] if isinstance(form, dict) else form
            fields = form.get("fields", {}) if isinstance(form, dict) else {}
            form_inputs.append(rel)
            src = self.input_path(rel, ("forms", "incoming"))
            dest = folder / f"form-{i+1}-{safe_name(src.name)}"
            missing.extend(fill_form(src, dest, values, fields))
            inventory.append(dest.name)
        docs = {d["id"]: d for d in self.documents()}
        for docid in doc_ids:
            doc = docs.get(docid)
            if not doc or not self.valid(doc, day):
                missing.append(f"Документ {docid} отсутствует или не действует на {day}")
                continue
            meta = self.store.setting(f"doc_meta:{docid}", {})
            if not doc.get("expires") and not meta.get("indefinite"):
                missing.append(f"Срок действия документа {docid} не подтверждён")
                continue
            if not self.can_access(docid, actor, actor_role):
                missing.append(f"Документ {docid} недоступен")
                continue
            if not entity or doc.get("entity") != entity:
                missing.append(f"Юрлицо документа {docid} требует проверки")
                continue
            if not scope or doc.get("scope") not in (scope, "общее"):
                missing.append(f"Область действия документа {docid} требует проверки")
                continue
            try:
                src = self.snapshot(docid)
            except (ValueError, OSError):
                missing.append(f"Сохранённая версия документа {docid} недоступна")
                continue
            dest = folder / f"doc-{docid}-{safe_name(Path(doc['path']).name)}"
            shutil.copy2(src, dest)
            inventory.append({"file": dest.name, "document_id": docid, "version": doc["version"]})
        checks = evaluate(requirements)
        for req in checks["criteria"]:
            if req.get("mandatory") is None or (req.get("mandatory") and req["status"] not in ("подтверждено", "не применимо")):
                missing.append(req.get("text", "Не подтверждено требование"))
        if checks["pending"] or checks["blocked"]:
            missing.append("Реестр обязательных требований не подтверждён")
        manifest = {"tender_id": tid, "version": tender["version"], "price": tender["price"],
                    "source": tender["data"], "requirements": checks["criteria"],
                    "inventory": inventory, "missing": missing, "created": now().isoformat(),
                    "etp_fields": values, "prepared_by": actor}
        (folder / "inventory.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        archive = folder.with_suffix(".zip")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for path in folder.iterdir():
                z.write(path, path.name)
        archive.chmod(0o600)
        for path in folder.iterdir():
            path.chmod(0o600)
        archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
        from .core import canonical_hash
        inputs = {}
        for rel in form_inputs + list(source_files):
            path = within(self.root, rel)
            if path.is_file():
                inputs[str(rel)] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.store.set_setting(f"package_meta:{tid}", {
            "inputs": inputs, "path": str(archive.relative_to(self.root)), "sha256": archive_hash,
            "version": tender["version"], "price": tender["price"],
            "request_hash": canonical_hash(request_spec) if request_spec is not None else None
        })
        with self.store.db() as db:
            db.execute("INSERT INTO packages(tender_id,version,price,path,created,approved_by) VALUES (?,?,?,?,?,?)",
                       (tid, tender["version"], tender["price"], str(archive.relative_to(self.root)), now().isoformat(), None))
            db.execute("UPDATE tenders SET package_version=?,status=? WHERE id=?",
                       (tender["version"] if not missing else None, "Нужны данные" if missing else "На согласовании", tid))
        self.store.audit(actor, "package", {"id": tid, "missing": missing})
        return {"path": str(archive.relative_to(self.root)), "missing": missing}

    def approve_package(self, tid, actor, request_spec=None):
        from .core import canonical_hash
        tender = self.store.tender(tid)
        meta = self.store.setting(f"package_meta:{tid}", {})
        if not meta or meta.get("version") != tender["version"] or meta.get("price") != tender["price"]:
            raise ValueError("Комплект устарел")
        if meta.get("request_hash") is not None and canonical_hash(request_spec) != meta["request_hash"]:
            raise ValueError("Данные запроса изменились. Пересоберите комплект")
        for rel, digest in meta.get("inputs", {}).items():
            path = within(self.root, rel)
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("Исходные файлы изменились. Пересоберите комплект")
        archive = within(self.root, meta["path"])
        if not archive.is_file() or hashlib.sha256(archive.read_bytes()).hexdigest() != meta["sha256"]:
            raise ValueError("Архив комплекта изменён или недоступен")
        self.store.transition(tid, "Комплект готов", actor)
        with self.store.db() as db:
            db.execute("UPDATE packages SET approved_by=? WHERE tender_id=? AND path=?",
                       (actor, tid, meta["path"]))
        self.store.audit(actor, "approve_package", {"id": tid, "sha256": meta["sha256"]})
