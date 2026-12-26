import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from app.config import BOT_TOKEN
from app.handlers import (
    clearcookies_command,
    cookies_command,
    handle_callback,
    handle_cookie_document,
    handle_link_message,
    help_command,
    lang_command,
    setcookies_command,
    start_command,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("tg-downloader-bot")


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK - RadoSave_bot is running")

    def log_message(self, format: str, *args) -> None:
        return


def start_health_server_if_needed() -> None:
    """سرور سبک برای Hugging Face Spaces (پورت 7860) یا سرویس‌هایی که Health Check می‌خواهند."""
    if os.getenv("RENDER") or os.getenv("SPACE_ID") or os.getenv("PORT") or os.getenv("ENABLE_HEALTH_SERVER", "").lower() == "true":
        port = int(os.getenv("PORT", "7860"))
        server = HTTPServer(("0.0.0.0", port), _HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        logger.info("Health check server listening on port %d", port)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("خطا: متغیر محیطی TELEGRAM_BOT_TOKEN تنظیم نشده است.")

    start_health_server_if_needed()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler(["lang", "language"], lang_command))
    app.add_handler(CommandHandler("cookies", cookies_command))
    app.add_handler(CommandHandler("setcookies", setcookies_command))
    app.add_handler(CommandHandler("clearcookies", clearcookies_command))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_cookie_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link_message))
    app.add_handler(CallbackQueryHandler(handle_callback))

    logger.info("Bot started and polling...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
