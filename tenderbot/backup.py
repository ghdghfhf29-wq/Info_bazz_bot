"""Consistent SQLite backup. Restore only while the bot is stopped."""
import argparse
import sqlite3
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("destination")
    args = parser.parse_args()
    src, dest = Path(args.source).resolve(), Path(args.destination).resolve()
    if not src.is_file() or dest.exists() or src == dest:
        raise SystemExit("Нужна существующая база и новый файл назначения")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(src.as_uri() + "?mode=ro", uri=True) as source:
        with sqlite3.connect(dest) as target:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise SystemExit("Ошибка проверки копии")
    print("Копия создана")


if __name__ == "__main__":
    main()
