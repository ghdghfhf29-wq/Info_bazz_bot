"""Adapters for company-authorized feeds and B2B notification mail."""
import asyncio
import email
from email import policy
import imaplib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit
import httpx
from .core import now, matches

log = logging.getLogger("tenderbot")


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


def parse_bidzaar_time(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_bidzaar_time(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "")


def bidzaar_rows(payload):
    """Read the documented array shape and known response wrappers only."""
    if isinstance(payload, list):
        rows = [row for row in payload if isinstance(row, dict)]
        if len(rows) != len(payload):
            log.warning("Bidzaar: пропущено записей с неверным типом: %d", len(payload) - len(rows))
        return rows
    if isinstance(payload, dict):
        preferred = ("items", "data", "results", "result", "procedures", "purchases", "value", "records", "content")
        for key in preferred:
            value = payload.get(key)
            if isinstance(value, (list, dict)):
                try:
                    return bidzaar_rows(value)
                except ValueError:
                    continue
        if not payload:
            return []
        raise ValueError("Ответ Bidzaar — JSON-объект, ключи: " + ",".join(map(str, payload.keys()))[:120])
    raise ValueError("Ответ Bidzaar должен быть массивом записей")


def bidzaar_record(row):
    link = https_url(str(row.get("link") or row.get("url") or ""), ["bidzaar.com", "www.bidzaar.com"])
    number = str(row.get("number") or "").strip()
    if not number:
        number = urlparse(link).path.rstrip("/").rsplit("/", 1)[-1]

    attachments = []
    files = row.get("files") or []
    if isinstance(files, list):
        candidates = files
    else:
        candidates = []
    if not candidates:
        file_urls = row.get("fileUrls") or []
        if isinstance(file_urls, str):
            file_urls = [file_urls]
        candidates = [{"url": item} for item in file_urls if item]
    for item in candidates:
        if isinstance(item, str):
            item = {"url": item}
        if not isinstance(item, dict) or not item.get("url"):
            continue
        try:
            file_url = https_url(str(item["url"]), ["bidzaar.com", "www.bidzaar.com"])
        except ValueError:
            continue
        attachments.append({"name": str(item.get("name") or "Документ Bidzaar"), "url": file_url})

    addresses = row.get("deliveryAddresses") or []
    if not isinstance(addresses, list):
        addresses = [addresses]
    tags = row.get("tags") or []
    if not isinstance(tags, list):
        tags = [tags]
    raw_goods = row.get("goods") or []
    goods = raw_goods if isinstance(raw_goods, list) else []
    goods_names = [str(item.get("name")) for item in goods
                   if isinstance(item, dict) and item.get("name")]
    goods_summary = "; ".join(goods_names[:5])
    if len(goods_names) > 5:
        goods_summary += f"; и ещё {len(goods_names) - 5} позиций"
    if len(goods_summary) > 500:
        goods_summary = goods_summary[:497].rstrip() + "…"
    title = str(row.get("name") or row.get("description") or f"Закупка Bidzaar {number}").strip()
    publisher = row.get("publisherName") or row.get("legalName")
    region = ", ".join(str(address) for address in addresses if address)
    work_type = ", ".join(str(tag) for tag in tags if tag)
    return {
        "procedure": number,
        "lot": "0",
        "title": title,
        "url": link,
        "description": row.get("description"),
        "customer": publisher,
        "organizer": row.get("legalName") or publisher,
        "region": region,
        "location": region,
        "work_type": work_type,
        "object": goods_summary or row.get("description"),
        "goods": goods,
        "procedure_type": "Коммерческая закупка",
        "deadline": row.get("acceptanceEndDate"),
        "price": row.get("price"),
        "currency": row.get("currency"),
        "publish_date": row.get("publishDate"),
        "last_modified": row.get("lastModified"),
        "source_status": row.get("status"),
        "vat": row.get("vat"),
        "payment": row.get("paymentTerms"),
        "security": row.get("security"),
        "work_period": row.get("workPeriod"),
        "status": "Отменён" if str(row.get("status") or "").casefold() in {"cancelled", "canceled"} else None,
        "type_of_change": row.get("typeOfChange"),
        "attachments": attachments,
    }


async def bidzaar_supplier(cfg):
    """Fetch the public Bidzaar supplier feed, following its lastModified cursor."""
    raw_url = https_url(secret(cfg["url_env"]), ["bidzaar.com", "www.bidzaar.com"])
    parsed = urlsplit(raw_url)
    if not re.fullmatch(r"/api/aggregator-integrator/supplier/[0-9a-fA-F-]{36}/procedures/(purchases|sales|registries)", parsed.path):
        raise ValueError("Неверный URL ленты Bidzaar")
    page_size = int(cfg.get("page_size", 100))
    max_pages = int(cfg.get("max_pages", 100))
    if not 1 <= page_size <= 1000 or max_pages < 1:
        raise ValueError("Проверьте page_size и max_pages Bidzaar")

    query = parse_qsl(parsed.query, keep_blank_values=True)
    raw_from_date = cfg.get("from_date") or next((value for key, value in query if key.casefold() == "fromdate"), None)
    if raw_from_date:
        cursor = parse_bidzaar_time(raw_from_date)
    else:
        cursor = now() - timedelta(days=14)
    # Bidzaar limits this endpoint to a rolling 14-day window.
    oldest_allowed = now() - timedelta(days=14)
    if cursor < oldest_allowed:
        cursor = oldest_allowed

    retained = [(key, value) for key, value in query
                if key.casefold() not in {"fromdate", "pagesize", "pagenumber"}]
    records, seen_cursors, seen_records = [], set(), set()
    async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
        for page_number in range(max_pages):
            params = retained + [("PageSize", str(page_size)), ("FromDate", format_bidzaar_time(cursor))]
            request_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                                     urlencode(params), parsed.fragment))
            response = await client.get(request_url)
            response.raise_for_status()
            rows = bidzaar_rows(response.json())
            if not rows:
                return records
            malformed = 0
            for row in rows:
                try:
                    record = bidzaar_record(row)
                    identity = (record["url"], str(record.get("last_modified") or ""))
                    if identity not in seen_records:
                        seen_records.add(identity)
                        records.append(record)
                except (ValueError, TypeError, AttributeError):
                    malformed += 1
            if malformed:
                log.warning("Bidzaar: пропущено некорректных карточек на странице: %d", malformed)
            if (page_number + 1) % 10 == 0:
                log.info("Bidzaar: загружено страниц %d, корректных записей %d", page_number + 1, len(records))
            if len(rows) < page_size:
                return records
            modified_dates = []
            for row in rows:
                try:
                    if row.get("lastModified"):
                        modified_dates.append(parse_bidzaar_time(row["lastModified"]))
                except (TypeError, ValueError):
                    continue
            if not modified_dates:
                raise ValueError("В ответе Bidzaar нет корректного lastModified для продолжения выдачи")
            # Overlap the last second so fractional timestamps at the page boundary
            # are not skipped by the seconds-only FromDate parameter.
            newest = max(modified_dates)
            next_cursor = newest.replace(microsecond=0)
            if newest.microsecond == 0:
                next_cursor -= timedelta(seconds=1)
            cursor_key = format_bidzaar_time(next_cursor)
            if next_cursor <= cursor or cursor_key in seen_cursors:
                raise ValueError("Bidzaar не продвигает курсор lastModified; страница слишком плотная")
            seen_cursors.add(cursor_key)
            cursor = next_cursor
    log.warning("Bidzaar: лимит страниц %d, в этой порции %d записей; продолжение будет при следующей синхронизации",
                max_pages, len(records))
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
    if cfg["kind"] == "bidzaar_supplier":
        return await bidzaar_supplier(cfg)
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


async def check_source(store, name, cfg, notify_admin=None, company=None, vault=None, filters=None):
    if not cfg.get("enabled"):
        return
    try:
        source_cfg = cfg
        cursor_key = f"source_cursor:{name}"
        if cfg.get("kind") == "bidzaar_supplier":
            cursor = store.setting(cursor_key)
            if cursor:
                source_cfg = dict(cfg, from_date=cursor)
        records = await collect(source_cfg)
        skipped = 0
        live_filtered = cfg.get("kind") == "bidzaar_supplier" and filters is not None
        known = store.source_identities(name) if live_filtered else set()
        for record in records:
            identity = (str(record.get("procedure") or "").strip(), str(record.get("lot") or "0"))
            # Existing cards must receive changes and cancellations even when
            # their new version no longer matches the discovery filters.
            if live_filtered and identity not in known and not matches(record, filters):
                skipped += 1
                continue
            tid, changed = store.ingest(name, record)
            known.add(identity)
            if changed and company is not None:
                from .workflow import assess_card
                assessment = assess_card(record, company)
                with store.db() as db:
                    from .store import dump
                    db.execute("UPDATE tenders SET evaluation=? WHERE id=?", (dump(assessment), tid))
            # Bidzaar can return many file URLs in one feed page. Keep those links
            # on the tender card; download files only when someone explicitly runs /fetch.
            if changed and vault and record.get("attachments") and cfg.get("kind") != "bidzaar_supplier":
                from .workflow import save_attachments
                hosts = (company or {}).get("attachment_hosts", [])
                if hosts:
                    files = await save_attachments(vault, tid, record, hosts)
                    store.set_setting(f"files:{tid}", files)
        if cfg.get("kind") == "bidzaar_supplier":
            modified = [parse_bidzaar_time(record["last_modified"]) for record in records
                        if record.get("last_modified")]
            if modified:
                newest = max(modified)
                overlap = newest.replace(microsecond=0)
                if newest.microsecond == 0:
                    overlap -= timedelta(seconds=1)
                store.set_setting(cursor_key, format_bidzaar_time(overlap))
            if filters is not None:
                cleanup = store.archive_irrelevant_tenders(name, filters)
                if cleanup["archived"] or cleanup["restored"]:
                    log.info("Лента %s: убрано из выдачи %d, возвращено %d карточек",
                             name, len(cleanup["archived"]), len(cleanup["restored"]))
        store.health(name)
        if cfg.get("kind") == "bidzaar_supplier" and filters is not None:
            log.info("Источник %s обновлён, записей: %d, пропущено фильтром: %d",
                     name, len(records), skipped)
        else:
            log.info("Источник %s обновлён, записей: %d", name, len(records))
        return True
    except Exception as exc:
        # Error types are safe to log. URLs and response bodies may contain secrets.
        error = type(exc).__name__
        log.warning("Источник %s не обновлён: %s", name, error)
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
