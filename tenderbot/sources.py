"""Adapters for company-authorized feeds and B2B notification mail."""
import asyncio
import email
from email import policy
import imaplib
import json
import os
import re
from urllib.parse import urlparse
import httpx


def secret(name, required=True):
    value = os.environ.get(name, "") if name else ""
    if required and not value:
        raise ValueError("Не задана переменная окружения для подключения")
    return value


def https_url(url, hosts=None):
    p = urlparse(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise ValueError("Требуется HTTPS URL без учётных данных")
    if hosts is not None and p.hostname.lower() not in {h.lower() for h in hosts}:
        raise ValueError("Хост отсутствует в списке разрешённых")
    return url


async def fetch_json(cfg):
    url = https_url(secret(cfg["url_env"]))
    token = secret(cfg.get("token_env"), required=False)
    headers = {"Authorization": "Bearer " + token} if token else {}
    async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        payload = response.json()
    records = payload if isinstance(payload, list) else payload.get("items")
    if not isinstance(records, list):
        raise ValueError("Лента должна содержать массив items")
    return records


def read_mail(cfg):
    host, user, password = (secret(cfg[k]) for k in ("host_env", "user_env", "password_env"))
    with imaplib.IMAP4_SSL(host, timeout=30) as mailbox:
        mailbox.login(user, password)
        status, _ = mailbox.select(cfg.get("folder", "INBOX"), readonly=True)
        if status != "OK":
            raise ValueError("Недоступна папка IMAP")
        status, ids = mailbox.uid("search", None, "ALL")
        if status != "OK":
            raise ValueError("Ошибка поиска IMAP")
        records = []
        for uid in ids[0].split()[-int(cfg.get("max_messages", 200)):]:
            status, data = mailbox.uid("fetch", uid, "(BODY.PEEK[])")
            if status != "OK":
                raise ValueError("Ошибка чтения IMAP")
            raw = next((part[1] for part in data if isinstance(part, tuple)), None)
            if not raw:
                continue
            msg = email.message_from_bytes(raw, policy=policy.default)
            body = msg.get_body(preferencelist=("plain", "html")) if msg.is_multipart() else msg
            text = body.get_content() if body else ""
            for url in dict.fromkeys(re.findall(r'https://[^\s<>"\']+', str(text))):
                url = url.rstrip(".,);")
                hostpart = urlparse(url).hostname or ""
                allowed = cfg.get("link_hosts", ["b2b-center.ru", "www.b2b-center.ru"])
                if hostpart.lower() not in allowed:
                    continue
                # Mail often lacks procedure numbers. Require a configured extraction pattern.
                match = re.search(cfg.get("procedure_pattern", r"(?:id|tender)=(\d+)"), url)
                if not match:
                    continue
                records.append({"procedure": match.group(1), "title": str(msg.get("Subject", "")),
                                "url": url, "description": str(text)[:12000]})
        return records


async def collect(cfg):
    if cfg["kind"] == "demo":
        from pathlib import Path
        rows = json.loads(Path(cfg["file"]).read_text(encoding="utf-8"))
        if not isinstance(rows, list) or any(not r.get("demo") for r in rows):
            raise ValueError("Демо-лента должна содержать только демоданные")
        return rows
    if cfg["kind"] == "tenderpro":
        return await tenderpro(cfg)
    if cfg["kind"] == "mapped":
        return await fetch_mapped(cfg)
    if cfg["kind"] == "eis_xml":
        return await asyncio.to_thread(read_eis_xml, cfg)
    if cfg["kind"] == "json":
        return await fetch_json(cfg)
    if cfg["kind"] == "imap":
        rows = await asyncio.to_thread(read_mail, cfg)
        return await enrich(rows, cfg) if cfg.get("detail_url_env") else rows
    raise ValueError("Неизвестный тип источника")


async def check_source(store, name, cfg, notify_admin=None, company=None, vault=None):
    if not cfg.get("enabled"):
        return
    try:
        records = await collect(cfg)
        for record in records:
            tid, changed = store.ingest(name, record)
            if changed and company is not None:
                from .workflow import assess_card
                assessment = assess_card(record, company)
                with store.db() as db:
                    from .store import dump
                    db.execute("UPDATE tenders SET evaluation=? WHERE id=?", (dump(assessment), tid))
            if changed and vault and record.get("attachments"):
                from .workflow import save_attachments
                hosts = (company or {}).get("attachment_hosts", [])
                if hosts:
                    files = await save_attachments(vault, tid, record, hosts)
                    store.set_setting(f"files:{tid}", files)
        store.health(name)
        return True
    except Exception as exc:
        # Error types are safe to log. URLs and response bodies may contain secrets.
        error = type(exc).__name__
        store.health(name, error)
        row = next(r for r in store.health_rows() if r["source"] == name)
        if row["failures"] == 3 and notify_admin:
            await notify_admin(f"Источник {name} недоступен. Последняя успешная проверка: {row['success'] or 'нет'}. Ошибка: {error}")
        return False


def select(value, path):
    """Read a dotted JSON path, including array indexes."""
    if not path:
        return value
    for part in path.split("."):
        if isinstance(value, list):
            value = value[int(part)]
        else:
            value = value[part]
    return value


def mapped(record, mapping):
    out = {}
    for key, path in mapping.items():
        try:
            out[key] = select(record, path)
        except (KeyError, IndexError, TypeError, ValueError):
            out[key] = None
    return out


async def tenderpro(cfg):
    """Tender.Pro documented list and detail methods. Map response fields per account."""
    key = secret(cfg["api_key_env"])
    params = {"_key": key, "set_type_id": cfg.get("set_type_id", 2),
              "set_id": cfg.get("set_id", 0), "max_rows": cfg.get("max_rows", 100),
              "open_only": "t" if cfg.get("open_only", False) else "f"}
    async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
        response = await client.get("https://www.tender.pro/api/_info.tenderlist_by_set.json", params=params)
        response.raise_for_status()
        rows = select(response.json(), cfg["list_path"])
        if not isinstance(rows, list):
            raise ValueError("Проверьте list_path Tender.Pro")
        records = []
        for row in rows:
            identifier = select(row, cfg["id_path"])
            response = await client.get("https://www.tender.pro/api/_tender.info.json",
                                        params={"_key": key, "company_id": cfg["company_id"], "id": identifier})
            response.raise_for_status()
            records.append(mapped(response.json(), cfg["field_map"]))
        return records


async def fetch_mapped(cfg):
    """Configurable authorized JSON API with optional cursor pagination."""
    url = https_url(secret(cfg["url_env"]))
    token = secret(cfg.get("token_env"), required=bool(cfg.get("token_required", False)))
    headers = {cfg.get("auth_header", "Authorization"): cfg.get("auth_prefix", "Bearer ") + token} if token else {}
    records, cursor, seen = [], None, set()
    async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
        for _ in range(int(cfg.get("max_pages", 100))):
            params = dict(cfg.get("params", {}))
            if cursor is not None:
                params[cfg.get("cursor_param", "cursor")] = cursor
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()
            payload = response.json()
            rows = select(payload, cfg.get("list_path", ""))
            if not isinstance(rows, list):
                raise ValueError("Ожидается массив записей")
            records.extend(mapped(row, cfg["field_map"]) for row in rows)
            if not cfg.get("next_cursor_path"):
                break
            cursor = select(payload, cfg["next_cursor_path"])
            if cursor is None or cursor == "":
                break
            if str(cursor) in seen:
                raise ValueError("Повтор курсора")
            seen.add(str(cursor))
        else:
            raise ValueError("Превышен лимит страниц")
    return await enrich(records, cfg) if cfg.get("detail_url_env") else records


async def enrich(records, cfg):
    """Optional detail endpoint configured from the company's API documentation."""
    from urllib.parse import quote
    template = secret(cfg["detail_url_env"])
    token = secret(cfg.get("token_env"), required=bool(cfg.get("token_required", False)))
    headers = {cfg.get("auth_header", "Authorization"): cfg.get("auth_prefix", "Bearer ") + token} if token else {}
    result = []
    async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
        for row in records:
            identifier = row.get("procedure")
            if not identifier:
                raise ValueError("Нет номера для запроса карточки")
            url = https_url(template.replace("{procedure}", quote(str(identifier), safe="")))
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            detail = mapped(response.json(), cfg["detail_field_map"])
            result.append({**row, **{k: v for k, v in detail.items() if v is not None}})
    return result


def read_eis_xml(cfg):
    """Read authorized 223-ФЗ XML exports from a company-controlled inbox."""
    from pathlib import Path
    from xml.etree import ElementTree as ET
    root = Path(secret(cfg["directory_env"])).resolve()
    records = []
    for path in sorted(root.glob("*.xml")):
        if path.stat().st_size > 30 * 1024 * 1024:
            raise ValueError("XML превышает допустимый размер")
        raw = path.read_bytes()
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            raise ValueError("DTD и сущности запрещены")
        doc = ET.fromstring(raw)
        for node in doc.findall(cfg["record_path"], cfg.get("namespaces", {})):
            card = {}
            for key, xpath in cfg["field_map"].items():
                element = node.find(xpath, cfg.get("namespaces", {}))
                card[key] = element.text if element is not None else None
            records.append(card)
    return records
