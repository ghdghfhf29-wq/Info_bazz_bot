"""Export a portable, self-contained demo preview with synthetic downloads."""
import argparse
import base64
import json
import tempfile
from pathlib import Path
from .demo import Demo, ACTOR
from .workflow import approve_price


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    args = parser.parse_args()
    web = Path(__file__).parent / "web"
    with tempfile.TemporaryDirectory() as tmp:
        demo = Demo(Path(tmp) / "seed")
        state = demo.state()
        files = {}
        for d in state["documents"]:
            files[f"document-{d['id']}"] = base64.b64encode(demo.vault.snapshot(d["id"]).read_bytes()).decode()
        for t in state["tenders"]:
            tid = t["id"]
            notice = demo.vault.input_path(demo.spec(tid)["source_files"][0], ("incoming",))
            files[f"original-{tid}"] = base64.b64encode(notice.read_bytes()).decode()
            if t["status"] == "Нужны данные" or t["status"] == "Пропущен":
                continue
            spec = demo.spec(tid)
            demo.price(tid, spec)
            approve_price(demo.store, tid, ACTOR, spec, .15)
            demo.prepare(tid, spec)
            demo.vault.approve_package(tid, ACTOR, spec)
            files[f"package-{tid}"] = base64.b64encode(demo.package_bytes(tid)).decode()
        payload = json.dumps({"state": state, "files": files}, ensure_ascii=False).replace("<", "\\u003c")
        html = (web / "index.html").read_text(encoding="utf-8")
        css = (web / "style.css").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        offline = (web / "offline.js").read_text(encoding="utf-8")
        html = html.replace('<link rel="stylesheet" href="/style.css">', "<style>" + css + "</style>")
        html = html.replace('<script src="/app.js" defer></script>', "")
        html = html.replace("</body>", '<script id="seed-data" type="application/json">' + payload +
                            "</script><script>" + offline + "</script><script>" + js + "</script></body>")
        Path(args.output).write_text(html, encoding="utf-8")


if __name__ == "__main__":
    main()
