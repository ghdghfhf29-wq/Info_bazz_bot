import json
from pathlib import Path
import shutil
import httpx
from .core import now, parse_time, display_time, price_floor, discount, evaluate, canonical_hash
from .documents import within, requirement_candidates
from .sources import https_url


async def save_attachments(vault, tid, card, allowed_hosts):
    """Download only explicitly approved HTTPS hosts. Redirects are rejected."""
    folder = within(vault.root, f"originals/{tid}")
    folder.mkdir(parents=True, exist_ok=True)
    result = []
    async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
        for i, item in enumerate(card.get("attachments", [])):
            url = item.get("url") if isinstance(item, dict) else item
            try:
                https_url(url, allowed_hosts)
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > 30 * 1024 * 1024:
                            raise ValueError("Файл больше 30 МБ")
                import hashlib
                from .core import safe_name
                from urllib.parse import urlparse, unquote
                from pathlib import Path
                name = item.get("name") if isinstance(item, dict) else None
                name = name or Path(unquote(urlparse(url).path)).name or "file"
                if not Path(name).suffix:
                    ext = {"application/pdf": ".pdf",
                           "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx"}.get(
                               response.headers.get("content-type", "").split(";")[0].lower(), "")
                    name += ext
                if response.headers.get("content-type", "").lower().startswith("text/html"):
                    raise ValueError("Вместо файла получена HTML страница")
                path = folder / f"{hashlib.sha256(data).hexdigest()[:16]}-{safe_name(name)}"
                path.write_bytes(data)
                result.append({"url": url, "path": str(path.relative_to(vault.root))})
            except Exception as exc:
                result.append({"url": url, "error": type(exc).__name__})
    return result


def card_text(t):
    d = t["data"]
    val = lambda k: str(d.get(k) if d.get(k) is not None and d.get(k) != "" else "не указано")
    from .core import display_time
    ev = t.get("evaluation") or {}
    object_text = d.get("object")
    goods = d.get("goods")
    if isinstance(goods, list) and len(goods) > 5:
        names = [str(item.get("name")) for item in goods
                 if isinstance(item, dict) and item.get("name")]
        shown_names = names[:5]
        object_text = "; ".join(shown_names)
        remaining = len(goods) - len(shown_names)
        if remaining:
            object_text = "; ".join(part for part in (object_text, f"и ещё {remaining} позиций") if part)
    object_text = str(object_text if object_text not in (None, "") else "не указано")
    if len(object_text) > 500:
        object_text = object_text[:497].rstrip() + "…"
    lines = [("ДЕМО · " if d.get("demo") else "") + f"#{t['id']} {val('title')}", f"Статус: {t['status']} · версия {t['version']}",
             f"Источник: {val('source')} · {val('procedure')} / {val('lot')}",
             f"Заказчик: {val('customer')}", f"Организатор: {val('organizer')}",
             f"Процедура: {val('procedure_type')}", f"Регион: {val('region')}",
             f"Объект: {object_text}", f"Срок работ: {val('work_period')}",
             f"Дедлайн: {display_time(d.get('deadline'))}", f"Цена: {val('price')} · НДС: {val('vat')}",
             f"Оплата: {val('payment')}", f"Обеспечение: {val('security')}",
             f"Рекомендация: {ev.get('recommendation', 'Нужна проверка')}"]
    for c in ev.get("criteria", []):
        lines.append(f"• {c.get('text', '')}: {c['status']} · {c.get('source', 'не указано')}")
    if ev.get("chance"):
        lines.append("Шансы: " + ev["chance"]["level"])
        lines.extend("• " + reason for reason in ev["chance"].get("reasons", []))
    for term in ev.get("terms", []):
        lines.append(f"Условия · {term['field']}: {term['value']} · {term.get('source') or 'не указано'} · нужна проверка")
    if ev.get("risks"):
        for party, label in (("customer", "Заказчик"), ("organizer", "Организатор")):
            facts = ev["risks"].get(party, [])
            lines.append(f"Риски · {label}")
            if not facts:
                lines.append("Сведения отсутствуют, нужна проверка")
            for fact in facts:
                lines.append(" · ".join(str(fact.get(k) or "не указано")
                                        for k in ("fact", "source", "checked_at", "impact")))
    if ev.get("market"):
        market = ev["market"]
        lines.append("Рыночный диапазон: " + (f"{market['min']} – {market['max']}" if "min" in market else "мало данных"))
        lines.append("Сопоставимых процедур: " + str(len(market.get("sample", []))))
    if d.get("assessment"):
        lines.append("Оценка рисков и шансов: " + json.dumps(d["assessment"], ensure_ascii=False))
    for record in d.get("source_records", {}).values():
        lines.append(str(record["url"]))
    for attachment in d.get("attachments", []):
        lines.append("Файл: " + (attachment.get("name", attachment.get("url", "")) if isinstance(attachment, dict) else attachment))
    return "\n".join(lines)


def set_price(store, tid, costs, margin, offer, actor, offer_vat=None, cost_vat=None):
    t = store.tender(tid)
    result = price_floor(costs, margin)
    if "missing" in result:
        raise ValueError("Не хватает: " + ", ".join(result["missing"]))
    from .core import money
    if money(offer) < money(result["floor"]):
        raise ValueError("Цена ниже минимальной")
    initial = t["data"].get("price")
    vat = t["data"].get("vat")
    comparable = bool(initial and vat and offer_vat and str(vat).casefold() == str(offer_vat).casefold())
    result.update(version=t["version"], offer=str(money(offer)), discount=discount(initial, offer) if comparable else None,
                  costs=costs, margin=margin, actor=actor, offer_vat=offer_vat, cost_vat=cost_vat,
                  initial_vat=vat, discount_note=None if comparable else "База НДС не подтверждена")
    result["input_hash"] = pricing_hash(costs, margin, offer, offer_vat, cost_vat)
    store.set_setting(f"price_draft:{tid}", result)
    store.audit(actor, "price_draft", {"id": tid, "result": result})
    return result


def pricing_hash(costs, margin, offer, offer_vat, cost_vat):
    return canonical_hash({"costs": costs, "margin": str(margin), "offer": str(offer),
                           "offer_vat": offer_vat, "cost_vat": cost_vat})


def check_price_spec(store, tid, spec, default_margin):
    expected = pricing_hash(spec.get("costs"), spec.get("margin", default_margin), spec.get("offer"),
                            spec.get("offer_vat"), spec.get("cost_vat"))
    approved = store.setting(f"approved_price:{tid}", {})
    if approved.get("input_hash") != expected or approved.get("version") != store.tender(tid)["version"]:
        raise ValueError("Расчёт изменился. Повторите согласование цены")


def approve_price(store, tid, actor, spec=None, default_margin=None):
    draft = store.setting(f"price_draft:{tid}")
    if not draft or draft["version"] != store.tender(tid)["version"]:
        raise ValueError("Нет актуального расчёта цены")
    if spec is not None:
        expected = pricing_hash(spec.get("costs"), spec.get("margin", default_margin), spec.get("offer"),
                                spec.get("offer_vat"), spec.get("cost_vat"))
        if draft.get("input_hash") != expected:
            raise ValueError("Расчёт изменился. Повторите /price")
    if not draft.get("offer_vat") or not draft.get("cost_vat") or str(draft["offer_vat"]).casefold() != str(draft["cost_vat"]).casefold():
        raise ValueError("Подтвердите одинаковую базу НДС для себестоимости и предложения")
    with store.db() as db:
        db.execute("UPDATE tenders SET price=?,approved_by=?,package_version=NULL,"
                   "status=CASE WHEN status IN ('Комплект готов','На согласовании') THEN 'Нужны данные' ELSE status END WHERE id=?",
                   (draft["offer"], actor, tid))
    store.set_setting(f"approved_price:{tid}", draft)
    store.audit(actor, "approve_price", {"id": tid, "price": draft["offer"]})
    return draft


def save_requirements(store, tid, items, actor):
    t = store.tender(tid)
    if not isinstance(items, list):
        raise ValueError("Нужен массив требований")
    with store.db() as db:
        db.execute("DELETE FROM requirements WHERE tender_id=? AND version=?", (tid, t["version"]))
        for item in items:
            db.execute("INSERT INTO requirements(tender_id,version,data) VALUES (?,?,?)", (tid, t["version"], json.dumps(item, ensure_ascii=False)))
        db.execute("UPDATE tenders SET package_version=NULL,status=CASE WHEN status IN ('Комплект готов','На согласовании') THEN 'Нужны данные' ELSE status END WHERE id=?", (tid,))
    store.audit(actor, "requirements", {"id": tid, "count": len(items)})


def requirements_for(store, tid):
    t = store.tender(tid)
    with store.db() as db:
        return [json.loads(r[0]) for r in db.execute("SELECT data FROM requirements WHERE tender_id=? AND version=? ORDER BY id", (tid, t["version"]))]


def reminders(store):
    with store.db() as db:
        rows = list(db.execute("SELECT id,data,status,version FROM tenders WHERE status IN ('В работе','Нужны данные','На согласовании','Комплект готов')"))
    for row in rows:
        deadline = parse_time(json.loads(row["data"]).get("deadline"))
        if not deadline:
            continue
        hours = (deadline-now()).total_seconds()/3600
        for threshold in (48, 24):
            if 0 < hours <= threshold and (threshold == 24 or hours > 24):
                store.event(row["id"], f"Напоминание {threshold} ч", row["version"])


def win_chance(criteria, history_count=0, price_position=None):
    result = evaluate(criteria)
    if result["blocked"]:
        label = "низкие"
    elif result["pending"] or history_count < 3 or price_position is None:
        label = "мало данных"
    elif price_position == "competitive":
        label = "высокие"
    elif price_position == "above":
        label = "низкие"
    else:
        label = "средние"
    return {"level": label, "rules_version": "1", "history_count": history_count,
            "price_position": price_position, "criteria": result["criteria"]}


def assess_card(card, company):
    """Conservative initial screening. Detailed requirements need reviewer confirmation."""
    criteria = []
    for field, label, allowed in (
        ("work_type", "Вид работ", company.get("work_types", [])),
        ("region", "Регион", company.get("regions", []))
    ):
        value = card.get(field)
        if not allowed or not value:
            status = "не подтверждено"
        else:
            status = "подтверждено" if str(value).casefold() in {str(x).casefold() for x in allowed} else "есть несоответствие"
        criteria.append({"text": label, "mandatory": True, "status": status,
                         "source": card.get("url"), "evidence": f"{field}: {value}; настройки компании: {allowed}"})
    deadline = parse_time(card.get("deadline"))
    criteria.append({"text": "Срок подачи", "mandatory": True,
                     "status": ("подтверждено" if deadline > now() else "есть несоответствие")
                               if deadline else "не подтверждено",
                     "source": card.get("url"), "evidence": str(card.get("deadline") or "")})
    for label in ("Допуски и аккредитации", "Оборудование", "Персонал", "Опыт",
                  "Срок выполнения работ"):
        criteria.append({"text": label, "mandatory": True, "status": "не подтверждено",
                         "source": card.get("url"), "evidence": ""})
    result = evaluate(criteria)
    result["risks"] = risk_report(card.get("risk_facts") or [])
    result["chance"] = historical_chance(criteria, [], None, None, None)
    result["terms"] = [{"field": key, "value": card[key], "source": card.get("url"), "review": True}
                       for key in ("payment", "security", "penalties", "acceptance", "logistics")
                       if card.get(key)]
    return result


def risk_report(facts):
    """Facts are separately sourced for customer and organizer."""
    out = {"customer": [], "organizer": []}
    for fact in facts:
        item = dict(fact)
        if not item.get("source") or not item.get("checked_at"):
            item["review"] = True
        group = item.get("party")
        if group in out:
            out[group].append(item)
    return out


def market_range(records, comparable_key):
    values = []
    from .core import money
    for row in records:
        if (row.get("comparable_key") == comparable_key and row.get("vat_basis") is not None
            and row.get("price") is not None and row.get("source")):
            values.append(row)
    # A caller must supply one key per comparable VAT basis and scope.
    if not comparable_key or len(values) < 3 or len({r["vat_basis"] for r in values}) != 1:
        return {"label": "мало данных", "sample": values}
    prices = [money(r["price"]) for r in values]
    return {"min": str(min(prices)), "max": str(max(prices)), "sample": values}

def historical_chance(criteria, rows, key, offer, vat):
    """Transparent heuristic using only sourced comparable outcomes."""
    from decimal import Decimal
    from .core import money
    result = evaluate(criteria)
    sample = [r for r in rows if key and vat and r.get("comparable_key") == key
              and r.get("vat_basis") == vat and r.get("url") and r.get("outcome")
              and r.get("winner_price") is not None]
    reasons = []
    position = None
    if result["blocked"]:
        level = "низкие"
        reasons.append("Есть несоответствие обязательному требованию")
    elif result["pending"] or len(sample) < 3 or offer is None:
        level = "мало данных"
        reasons.append("Нужно подтвердить требования, цену и сопоставимую историю")
    else:
        prices = sorted(money(r["winner_price"]) for r in sample)
        n = len(prices)
        median = prices[n//2] if n % 2 else (prices[n//2-1]+prices[n//2])/2
        price = money(offer)
        if median == 0:
            level = "мало данных"
            reasons.append("Нет пригодной цены сравнения")
        elif price <= median:
            level, position = "высокие", "не выше медианы"
        elif price > median * Decimal("1.10"):
            level, position = "низкие", "выше медианы более чем на 10%"
        else:
            level, position = "средние", "выше медианы до 10%"
        reasons.append("Сравнение предложения с ценами победителей")
    return {"level": level, "reasons": reasons, "rules_version": "2",
            "sample": sample, "price_position": position, "offer": offer, "vat_basis": vat,
            "criteria": result["criteria"]}

def review_fingerprint(spec, version):
    return canonical_hash({"version": version, **{k: spec.get(k) for k in
        ("criteria", "requirements", "risk_facts", "scope", "entity", "comparable_key")}})
