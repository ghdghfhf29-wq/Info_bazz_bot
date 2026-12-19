"""Domain rules. All timestamps are timezone-aware."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from zoneinfo import ZoneInfo
import hashlib
import json
import re

MSK = ZoneInfo("Europe/Moscow")
UTC = timezone.utc
STATUSES = ("Новый", "В работе", "Нужны данные", "На согласовании", "Комплект готов", "Подано", "Итог", "Пропущен")
CRITERIA = ("подтверждено", "не подтверждено", "есть несоответствие", "не применимо")


def now():
    return datetime.now(UTC)


def parse_time(value):
    if not value:
        return None
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Для даты необходим часовой пояс")
    return dt


def display_time(value):
    dt = parse_time(value)
    return dt.astimezone(MSK).strftime("%d.%m.%Y %H:%M МСК") if dt else "не указано"


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def money(value):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n < 0:
            raise ValueError("Сумма должна быть неотрицательной")
        return n
    except InvalidOperation as exc:
        raise ValueError("Некорректная сумма") from exc


def price_floor(costs, margin):
    required = ("работы", "логистика", "финансирование", "накладные")
    missing = [k for k in required if costs.get(k) is None]
    if missing:
        return {"missing": missing}
    m = money(margin)
    if m >= 1:
        raise ValueError("Маржа должна быть меньше 1")
    total = sum((money(costs[k]) for k in required), Decimal(0))
    return {"cost": str(total), "floor": str((total / (1-m)).quantize(Decimal("0.01"), rounding=ROUND_CEILING))}


def discount(initial, offer):
    initial, offer = money(initial), money(offer)
    if initial == 0:
        raise ValueError("Начальная цена должна быть больше нуля")
    return str(((initial-offer)/initial*100).quantize(Decimal("0.01")))


def matches(card, filters, at=None):
    at = at or now()
    text = " ".join(str(card.get(k) or "") for k in ("title", "description", "work_type")).casefold()
    if filters.get("keywords") and not any(w.casefold() in text for w in filters["keywords"]):
        return False
    if any(w.casefold() in text for w in filters.get("exclude", [])):
        return False
    for key, field in (("work_types", "work_type"), ("regions", "region"), ("customers", "customer"), ("procedure_types", "procedure_type")):
        if filters.get(key) and str(card.get(field, "")).casefold() not in {str(x).casefold() for x in filters[key]}:
            return False
    if filters.get("locations") and not any(str(card.get("location") or card.get("object_location") or "").casefold() == str(x).casefold()
                                           for x in filters["locations"]):
        return False
    for key, compare in (("min_price", lambda a,b: a < b), ("max_price", lambda a,b: a > b)):
        if filters.get(key) is not None and (card.get("price") is None or compare(money(card["price"]), money(filters[key]))):
            return False
    deadline = parse_time(card.get("deadline"))
    if filters.get("min_hours", 0) and (not deadline or (deadline-at).total_seconds()/3600 < filters["min_hours"]):
        return False
    return True


def evaluate(criteria):
    """Criteria carry status, mandatory, evidence and source supplied by reviewers."""
    checked = []
    for raw in criteria:
        c = dict(raw)
        if c.get("status") not in CRITERIA:
            c["status"] = "не подтверждено"
        if not c.get("source") or not c.get("evidence"):
            if c["status"] != "не подтверждено":
                c["status"] = "не подтверждено"
        checked.append(c)
    blocked = any(c.get("mandatory") and c["status"] == "есть несоответствие" for c in checked)
    pending = (not checked or not any(c.get("mandatory") is True for c in checked)
               or any(type(c.get("mandatory")) is not bool for c in checked)
               or any(c.get("mandatory") and c["status"] == "не подтверждено" for c in checked))
    return {"recommendation": "Не рекомендуем" if blocked else "Нужна проверка" if pending else "Рекомендуем",
            "criteria": checked, "blocked": blocked, "pending": pending, "rules_version": "1"}


def safe_name(name):
    return re.sub(r"[^\w. -]+", "_", str(name), flags=re.UNICODE).strip(" .")[:140] or "file"
