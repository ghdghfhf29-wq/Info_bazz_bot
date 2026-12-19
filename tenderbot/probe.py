"""Read-only source connection probe. Does not import or send notifications."""
import asyncio
import json
import os
from pathlib import Path
from .sources import collect
from .core import parse_time, now


async def main():
    cfg = json.loads(Path(os.environ.get("BOT_CONFIG", "config/local.json")).read_text(encoding="utf-8"))
    report = {}
    for name, source in cfg["sources"].items():
        if not source.get("enabled"):
            report[name] = {"state": "disabled"}
            continue
        try:
            rows = await collect(source)
            samples = []
            for row in rows[:5]:
                dt = parse_time(row.get("deadline"))
                samples.append({"procedure": row.get("procedure"), "lot": row.get("lot"),
                                "url_present": bool(row.get("url")),
                                "deadline": dt.isoformat() if dt else None,
                                "attachments": len(row.get("attachments") or [])})
            report[name] = {"state": "connected", "count": len(rows), "samples": samples,
                            "manual_check": ["тариф", "охват", "задержка", "вложения", "изменения", "итоги"]}
        except Exception as exc:
            report[name] = {"state": "error", "error_type": type(exc).__name__}
    print(json.dumps({"checked_at": now().isoformat(), "sources": report}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
