"""SQLite backups and isolated restoration checks."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile


def connect(path, **kwargs):
    db = sqlite3.connect(path, **kwargs)
    db.create_function("casefold_text", 1, lambda value: str(value or "").strip().casefold(), deterministic=True)
    return db


def create_backup(source, destination):
    src, dest = Path(source).resolve(), Path(destination).resolve()
    if not src.is_file() or dest.exists() or src == dest:
        raise ValueError("Нужна существующая база и новый файл назначения")
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Reserve the destination with restricted permissions before SQLite opens it.
    import os
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        with closing(connect(src.as_uri() + "?mode=ro", uri=True)) as origin:
            with closing(connect(dest)) as target:
                origin.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Ошибка проверки копии")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return dest


def verify_restore(source):
    src = Path(source).resolve()
    if not src.is_file():
        raise ValueError("Копия не найдена")
    with tempfile.TemporaryDirectory() as tmp:
        restored = create_backup(src, Path(tmp) / "restored.sqlite")
        with closing(connect(restored)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"tenders", "settings", "documents", "events"}.issubset(tables):
                raise ValueError("В копии отсутствуют таблицы бота")
            return db.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]


def daily_backup(source, keep=7):
    src = Path(source).resolve()
    folder = src.parent / "backups"
    name = "bot-" + datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".sqlite"
    dest = folder / name
    if dest.exists():
        return dest
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        candidate = create_backup(src, Path(tmp) / "copy.sqlite")
        verify_restore(candidate)
        candidate.replace(dest)
    for old in sorted(folder.glob("bot-????-??-??.sqlite"), reverse=True)[max(1, keep):]:
        old.unlink(missing_ok=True)
    return dest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("destination", nargs="?")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if args.verify:
        print("Восстановление проверено. Карточек:", verify_restore(args.source))
    elif args.destination:
        create_backup(args.source, args.destination)
        print("Копия создана")
    else:
        parser.error("Укажите файл назначения или --verify")


if __name__ == "__main__":
    main()
