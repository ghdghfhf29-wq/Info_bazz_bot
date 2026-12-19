"""Railway entry point. Serve the synthetic preview until Telegram is configured."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


def mode():
    if os.environ.get("BOT_CONFIG") and os.environ.get("TELEGRAM_BOT_TOKEN"):
        return "configured"
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_ADMIN_ID"):
        if os.environ.get("BIDZAAR_FEED_URL", "").strip():
            return "telegram-live"
        return "telegram-demo"
    return "preview"


class PublicHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            body = json.dumps({"ok": True, "mode": mode()}).encode()
            mime = "application/json"
        elif path in ("/", "/index.html"):
            preview = Path(os.environ.get("DEMO_HTML", "/app/demo.html"))
            if not preview.is_file():
                self.send_error(404)
                return
            body = preview.read_bytes()
            mime = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)


def serve():
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), PublicHandler)
    server.serve_forever()


def main():
    selected = mode()
    print("Runtime mode: " + selected, flush=True)
    if selected == "preview":
        # The public page contains only bundled synthetic data.
        serve()
        return
    if selected in ("telegram-demo", "telegram-live"):
        from .demo_telegram import configure_runtime, parse_admin_ids, prepare_directory, prepare_live_directory, write_json
        admin_ids = parse_admin_ids(os.environ["TELEGRAM_ADMIN_ID"])
        base = Path(os.environ.get("BOT_DATA_DIR", "/app/data")).resolve()
        if selected == "telegram-live":
            root = base / "telegram-live"
            if not root.exists() or not any(root.iterdir()):
                prepare_live_directory(root, admin_ids)
            elif not (root / ".tenderbot-live").is_file():
                raise SystemExit("Каталог данных не принадлежит live-режиму")
        else:
            root = base / "telegram-demo"
            if not root.exists() or not any(root.iterdir()):
                prepare_directory(root, admin_ids)
            elif not (root / ".tenderbot-demo").is_file():
                raise SystemExit("Каталог данных не принадлежит демо")
        cfg = json.loads((root / "config.json").read_text(encoding="utf-8"))
        configure_runtime(cfg, admin_ids)
        write_json(root / "config.json", cfg)
        os.environ["BOT_CONFIG"] = str(root / "config.json")
        os.environ["BOT_DB"] = str(root / "bot.sqlite")
        os.environ["BOT_VAULT"] = str(root / "vault")
        if selected == "telegram-live":
            from .store import Store
            runtime_store = Store(os.environ["BOT_DB"])
            stored_sources = runtime_store.setting("config:sources", {})
            merged_sources = dict(stored_sources) if isinstance(stored_sources, dict) else {}
            merged_sources.update(cfg.get("sources", {}))
            runtime_store.set_setting("config:sources", merged_sources)
            active = [f"{name}:{source.get('kind')}" for name, source in merged_sources.items()
                      if source.get("enabled")]
            print("Active sources: " + ", ".join(active), flush=True)
    if os.environ.get("PORT"):
        threading.Thread(target=serve, daemon=True).start()
    from .bot import main as run_bot
    run_bot()


if __name__ == "__main__":
    main()
