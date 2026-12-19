"""Prepare an isolated synthetic dataset for a Telegram bot."""
import argparse
import json
import os
from pathlib import Path
from .demo import Demo, write_json


def prepare_directory(directory, user_id):
    root = Path(directory).resolve()
    if user_id <= 0:
        raise ValueError("Нужен положительный Telegram ID")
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
    cfg = {"demo_mode": True, "users": {str(user_id): "admin"},
           "schedule": {"mode": "daily", "hour": 9, "minute": 0, "weekdays": [1, 4],
                        "recipients": [user_id]},
           "filters": {"keywords": [], "exclude": [], "min_hours": 0},
           "company": {"margin": 0.15, "regions": [], "work_types": [], "attachment_hosts": []},
           "sources": sources}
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
