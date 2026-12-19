"""Prepare an isolated synthetic dataset for a Telegram bot."""
import argparse
import json
import os
from pathlib import Path
from .demo import Demo, write_json


def parse_admin_ids(value):
    values = value if isinstance(value, (list, tuple, set)) else str(value).split(",")
    result = []
    for item in values:
        try:
            user_id = int(str(item).strip())
        except (TypeError, ValueError):
            raise ValueError("TELEGRAM_ADMIN_ID должен содержать числовые ID через запятую") from None
        if user_id <= 0:
            raise ValueError("Telegram ID должен быть положительным")
        if user_id not in result:
            result.append(user_id)
    if not result:
        raise ValueError("Нужен хотя бы один Telegram ID администратора")
    return result


def configure_runtime(cfg, admin_ids=None):
    if admin_ids:
        users = cfg.setdefault("users", {})
        for user_id in parse_admin_ids(admin_ids):
            users[str(user_id)] = "admin"
        schedule = cfg.setdefault("schedule", {})
        recipients = list(schedule.get("recipients", []))
        for user_id in parse_admin_ids(admin_ids):
            if user_id not in recipients:
                recipients.append(user_id)
        schedule["recipients"] = recipients

    if os.environ.get("BIDZAAR_FEED_URL", "").strip():
        sources = cfg.setdefault("sources", {})
        source = sources.setdefault("bidzaar", {})
        source.update({
            "kind": "bidzaar_supplier",
            "enabled": True,
            "url_env": "BIDZAAR_FEED_URL",
            "page_size": 100,
            "max_pages": 100,
            "interval_minutes": 60,
            "minimum_interval_minutes": 60,
        })
        company = cfg.setdefault("company", {})
        hosts = company.setdefault("attachment_hosts", [])
        if "bidzaar.com" not in hosts:
            hosts.append("bidzaar.com")
    return cfg


def prepare_directory(directory, user_id):
    root = Path(directory).resolve()
    user_ids = parse_admin_ids(user_id)
    demo = Demo(root)
    feeds = {}
    for row in demo.store.list_tenders(100):
        card = json.loads(row["data"])
        card.pop("source_records", None)
        feeds.setdefault(card["source"], []).append(card)
    sources = {}
    for i, (name, cards) in enumerate(feeds.items(), 1):
        path = root / "feeds" / f"{i}.json"
        write_json(path, cards)
        sources[name] = {"kind": "demo", "enabled": True, "file": str(path), "interval_minutes": 60}
    cfg = {"demo_mode": True, "users": {str(uid): "admin" for uid in user_ids},
           "schedule": {"mode": "daily", "hour": 9, "minute": 0, "weekdays": [1, 4],
                        "recipients": user_ids},
           "filters": {"keywords": [], "exclude": [], "min_hours": 0},
           "company": {"margin": 0.15, "regions": [], "work_types": [], "attachment_hosts": []},
           "sources": sources}
    configure_runtime(cfg, user_ids)
    write_json(root / "config.json", cfg)
    return root


def prepare_live_directory(directory, user_id):
    """Create a clean runtime config without seeding synthetic demo records."""
    root = Path(directory).resolve()
    user_ids = parse_admin_ids(user_id)
    root.mkdir(parents=True, exist_ok=True)
    marker = root / ".tenderbot-live"
    if any(root.iterdir()) and not marker.is_file():
        raise ValueError("Каталог данных не принадлежит live-режиму")
    marker.write_text("live feed only", encoding="utf-8")
    cfg = {
        "demo_mode": False,
        "users": {str(uid): "admin" for uid in user_ids},
        "schedule": {"mode": "daily", "hour": 9, "minute": 0,
                     "weekdays": [1, 4], "recipients": user_ids},
        "filters": {"keywords": [], "exclude": [], "min_hours": 0},
        "company": {"margin": 0.15, "regions": [], "work_types": [],
                    "attachment_hosts": []},
        "sources": {},
    }
    configure_runtime(cfg, user_ids)
    write_json(root / "config.json", cfg)
    return root


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True, help="Новый пустой каталог демо")
    parser.add_argument("--user-id", required=True, type=int, help="Telegram ID администратора")
    parser.add_argument("--seed-only", action="store_true")
    args = parser.parse_args()
    if args.user_id <= 0:
        parser.error("Нужен положительный Telegram ID")
    if not args.seed_only and not os.environ.get("TELEGRAM_BOT_TOKEN"):
        parser.error("Задайте TELEGRAM_BOT_TOKEN для отдельного тестового бота")
    root = prepare_directory(args.directory, args.user_id)
    if args.seed_only:
        print("Демо подготовлено в " + str(root))
        return
    os.environ["BOT_CONFIG"] = str(root / "config.json")
    os.environ["BOT_DB"] = str(root / "bot.sqlite")
    os.environ["BOT_VAULT"] = str(root / "vault")
    from .bot import main as run_bot
    run_bot()


if __name__ == "__main__":
    main()
