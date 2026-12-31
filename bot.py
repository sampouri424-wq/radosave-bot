import asyncio
import hashlib
import hmac
import logging
import os
from pathlib import Path
import signal
import time
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import Update
from telegram.error import BadRequest
from telegram.request import HTTPXRequest
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from app.config import BOT_TOKEN
from app.handlers import (
    clearcookies_command,
    cookies_command,
    handle_callback,
    handle_cookie_document,
    handle_archive_channel_post,
    handle_link_message,
    help_command,
    lang_command,
    precache_command,
    flush_auto_delete_state,
    restore_pending_auto_deletes,
    get_archive_channel_id,
    setcookies_command,
    start_command,
)
from app import members
from app import inflight
from app import resume
from telegram.ext import TypeHandler
from app.support import (
    route_document_message,
    route_media_message,
    route_text_message,
    support_command,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
from app.security import install_log_scrubber, install_network_guard
install_log_scrubber()
install_network_guard()
logger = logging.getLogger("tg-downloader-bot")


def _log_startup_diagnostics() -> None:
    """بعد از basicConfig: وضعیت کوکی سراسری (فقط وجود و حجم، هرگز محتوا) و Node برای yt-dlp."""
    try:
        from app.config import COOKIES_FILE, global_cookies_file
        gf = Path(global_cookies_file) if global_cookies_file else None
        if gf and gf.is_file() and gf.stat().st_size > 0:
            source = "COOKIES_FILE" if COOKIES_FILE and str(gf) == COOKIES_FILE else "COOKIES_TXT_B64"
            logger.info("Global cookies loaded from %s: file present, %d bytes.", source, gf.stat().st_size)
        elif os.getenv("COOKIES_TXT_B64", "").strip():
            logger.warning("COOKIES_TXT_B64 is set but no global cookies file was written (decode failed?).")
        else:
            logger.info("No global cookies configured.")
    except Exception as exc:
        logger.warning("Cookie startup check failed: %s", type(exc).__name__)
    try:
        from app.downloader import js_runtime_status
        logger.info("YouTube JS runtime: %s", js_runtime_status())
    except Exception as exc:
        logger.warning("JS runtime startup check failed: %s", type(exc).__name__)
    try:
        from app.downloader import pot_provider_status
        # سرور bgutil کمی بعد از ربات بالا می‌آید؛ چند ثانیه برای آماده‌شدنش صبر می‌کنیم.
        status = ""
        for _ in range(10):
            status = pot_provider_status()
            if "reachable at" in status and "NOT reachable" not in status:
                break
            time.sleep(1)
        logger.info("YouTube PO Token provider: %s", status)
    except Exception as exc:
        logger.warning("PO Token provider startup check failed: %s", type(exc).__name__)


threading.Thread(target=_log_startup_diagnostics, name="startup-diagnostics", daemon=True).start()


def _log_mtproto_status() -> None:
    """وضعیت آپلود بزرگ MTProto (فقط فعال/غیرفعال و سقف حجم؛ هیچ مقدار محرمانه‌ای لاگ نمی‌شود)."""
    try:
        from app.config import effective_max_bytes, is_mtproto_enabled
        if is_mtproto_enabled():
            import telethon
            logger.info(
                "MTProto large upload: enabled (Telethon %s, upload limit %.0f MB, Bot API upload up to %.0f MB).",
                telethon.__version__, effective_max_bytes() / 1048576, 49,
            )
        else:
            logger.info("MTProto large upload: disabled (TELEGRAM_API_ID/TELEGRAM_API_HASH not set); upload limit %.0f MB.", effective_max_bytes() / 1048576)
    except Exception as exc:
        logger.warning("MTProto startup check failed: %s", type(exc).__name__)


_log_mtproto_status()


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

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


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هندلر سراسری خطا: خطاهای پردازش‌نشده را تمیز لاگ می‌کند (بدون پیام «No error handlers are registered»)."""
    err = context.error
    if isinstance(err, BadRequest) and "administrator rights" in str(err).lower():
        # ربات اجازه‌ی ارسال در یک کانال را ندارد (مثلاً @RadoClub). چیزی برای کاربر خراب نشده؛ فقط ثبت کوتاه.
        logger.warning("Skipped a channel action without posting rights: %s", err)
        return
    logger.error("Unhandled error while processing update: %s: %s", type(err).__name__, err, exc_info=err)


def build_application() -> Application:
    # تایم‌اوت‌های محکم برای ارتباط با Bot API تا خطای گذرای اتصال (httpx.ConnectError) کمتر رخ دهد
    request = HTTPXRequest(
        connection_pool_size=16,
        connect_timeout=15.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=10.0,
    )
    updates_request = HTTPXRequest(
        connection_pool_size=4,
        connect_timeout=15.0,
        read_timeout=45.0,
        write_timeout=30.0,
        pool_timeout=10.0,
    )
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .request(request)
        .get_updates_request(updates_request)
        .build()
    )
    # شمارنده اعضا: قبل از همه هندلرها، فقط در حافظه ثبت می‌کند
    # امنیت: فقط چت خصوصی با کاربر؛ گروه‌ها/کانال‌ها بی‌صدا نادیده گرفته می‌شوند
    from app.security import abuse_gate, private_only_gate
    app.add_handler(TypeHandler(Update, private_only_gate), group=-3)
    # امنیت: سقف طول پیام، اعتبارسنجی callback_data و محدودیت نرخ/مسدودسازی موقت اسپم
    app.add_handler(TypeHandler(Update, abuse_gate), group=-2)
    app.add_handler(TypeHandler(Update, members.track_update), group=-1)
    app.add_handler(CommandHandler("stats", members.stats_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler("start", start_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler("help", help_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler(["lang", "language"], lang_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler("cookies", cookies_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler("setcookies", setcookies_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler("clearcookies", clearcookies_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler("support", support_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler("precache", precache_command, filters=~filters.UpdateType.CHANNEL_POSTS))
    from app import moderation
    _private_cmds = ~filters.UpdateType.CHANNEL_POSTS
    app.add_handler(CommandHandler("privacy", moderation.privacy_command, filters=_private_cmds))
    app.add_handler(CommandHandler("terms", moderation.terms_command, filters=_private_cmds))
    app.add_handler(CommandHandler("block_url", moderation.block_url_command, filters=_private_cmds))
    app.add_handler(CommandHandler("unblock_url", moderation.unblock_url_command, filters=_private_cmds))
    app.add_handler(CommandHandler("ban", moderation.ban_command, filters=_private_cmds))
    app.add_handler(CommandHandler("unban", moderation.unban_command, filters=_private_cmds))
    # روترها ابتدا پاسخ ادمین به تیکت و پیام کاربر در حالت پشتیبانی را بررسی می‌کنند
    app.add_handler(MessageHandler(filters.Document.ALL & ~filters.UpdateType.CHANNEL_POSTS, route_document_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.UpdateType.CHANNEL_POSTS, route_text_message))
    app.add_handler(MessageHandler(
        (filters.PHOTO | filters.VIDEO | filters.VOICE | filters.AUDIO | filters.ANIMATION
         | filters.Sticker.ALL | filters.VIDEO_NOTE | filters.LOCATION | filters.CONTACT)
        & ~filters.COMMAND
        & ~filters.UpdateType.CHANNEL_POSTS,
        route_media_message,
    ))
    # پست‌های کانال: فقط دستور /setarchive برای اتصال کانال خصوصی آرشیو
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_archive_channel_post))
    from app import subtitle_picker
    app.add_handler(CallbackQueryHandler(subtitle_picker.telegram_callback, pattern=r"^subpick:"))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_error_handler(on_error)
    try:
        from app import selfheal
        selfheal.install(app)
    except Exception as exc:
        logger.warning("Self-heal could not be installed: %s", type(exc).__name__)
    return app


def webhook_base_url() -> str:
    """WEBHOOK_URL اولویت دارد؛ در غیر این صورت آدرس عمومی رندر؛ اگر هیچ‌کدام نبود -> polling."""
    return (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")


def _derived_webhook_secret() -> str:
    return hashlib.sha256(f"radosave-wh:{BOT_TOKEN}".encode()).hexdigest()[:48]


def webhook_secret_token() -> str:
    """رمزی که در setWebhook ثبت می‌شود: WEBHOOK_SECRET تصادفی اگر تنظیم شده باشد."""
    explicit = os.getenv("WEBHOOK_SECRET", "").strip()
    if explicit:
        return explicit
    return _derived_webhook_secret()


def accepted_webhook_secrets() -> list[str]:
    """در حالت گذار (WEBHOOK_SECRET_TRANSITION=1) هم رمز جدید و هم رمز قبلی پذیرفته می‌شود تا قطعی پیش نیاید."""
    current = webhook_secret_token()
    secrets_ok = [current]
    if os.getenv("WEBHOOK_SECRET_TRANSITION", "").strip() == "1":
        derived = _derived_webhook_secret()
        if derived != current:
            secrets_ok.append(derived)
    return secrets_ok


def webhook_secret_matches(received: str) -> bool:
    got = (received or "").encode("utf-8")
    ok = False
    for candidate in accepted_webhook_secrets():
        if hmac.compare_digest(got, candidate.encode("utf-8")):
            ok = True
    return ok



# ---------- جلوگیری از پردازش دوباره‌ی یک آپدیت ----------
# اگر تلگرام یک آپدیت را دوباره بفرستد (مثلاً وقتی پاسخ webhook دیر برسد)، همان پاسخ
# دوباره برای کاربر فرستاده می‌شد. آپدیت‌های دیده‌شده تا ۱۰ دقیقه نگه داشته می‌شوند.
_SEEN_UPDATES: dict = {}
_SEEN_TTL = 600.0
_SEEN_MAX = 5000


def _seen_update(update_id: int) -> bool:
    now = time.monotonic()
    if len(_SEEN_UPDATES) > _SEEN_MAX:
        for k, t in list(_SEEN_UPDATES.items()):
            if now - t > _SEEN_TTL:
                _SEEN_UPDATES.pop(k, None)
    t = _SEEN_UPDATES.get(update_id)
    if t is not None and now - t <= _SEEN_TTL:
        return True
    _SEEN_UPDATES[update_id] = now
    return False


def _update_kind(update) -> str:
    for name in ("message", "edited_message", "callback_query", "channel_post", "edited_channel_post",
                 "my_chat_member", "chat_member", "inline_query"):
        if getattr(update, name, None) is not None:
            return name
    return "other"


_SEND_ENDPOINTS = {
    "sendMessage", "sendVideo", "sendDocument", "sendPhoto", "sendAudio", "sendVoice",
    "sendAnimation", "sendMediaGroup", "copyMessage", "copyMessages", "forwardMessage",
}
# chat_id -> list[(time, text)] for identical sendMessage suppression
_RECENT_TEXTS: dict = {}
_IDENTICAL_WINDOW = 60.0
_IDENTICAL_LIMIT = 4


def _chat_is_channel_like(chat_id) -> bool:
    try:
        return int(chat_id) < 0
    except (TypeError, ValueError):
        return str(chat_id).startswith("@")


def install_outgoing_guard() -> None:
    """Log every outgoing message and drop identical text sent to the same private chat
    more than _IDENTICAL_LIMIT times within a minute. Never posts anywhere itself."""
    from telegram import Bot
    orig = Bot._do_post
    if getattr(orig, "_outgoing_guard", False):
        return

    async def _do_post(self, endpoint, data, *a, **kw):
        if endpoint in _SEND_ENDPOINTS and isinstance(data, dict):
            chat_id = data.get("chat_id")
            text = data.get("text") if endpoint == "sendMessage" else None
            logger.info("Outgoing %s to chat %s", endpoint, chat_id)
            # Each subtitled video needs its own resend notice; never drop these.
            resend_notice = False
            markup = data.get("reply_markup")
            if endpoint == "sendMessage" and markup is not None:
                try:
                    rows = getattr(markup, "inline_keyboard", None)
                    if rows is None and isinstance(markup, dict):
                        rows = markup.get("inline_keyboard")
                    for row in rows or []:
                        for button in row:
                            cb = button.get("callback_data") if isinstance(button, dict) else getattr(button, "callback_data", None)
                            if isinstance(cb, str) and cb.startswith("subrs:"):
                                resend_notice = True
                except Exception:
                    pass
            if endpoint == "sendMessage" and isinstance(text, str) and not _chat_is_channel_like(chat_id) and not resend_notice:
                now = time.monotonic()
                key = str(chat_id)
                items = [(t, x) for (t, x) in _RECENT_TEXTS.get(key, []) if now - t <= _IDENTICAL_WINDOW]
                same = sum(1 for _, x in items if x == text)
                if same >= _IDENTICAL_LIMIT:
                    _RECENT_TEXTS[key] = items
                    logger.warning(
                        "Suppressed repeated identical message to chat %s (%d repeats in %.0fs)",
                        chat_id, same, _IDENTICAL_WINDOW,
                    )
                    return {
                        "message_id": 0,
                        "date": int(time.time()),
                        "chat": {"id": int(chat_id), "type": "private"},
                        "text": text,
                    }
                _RECENT_TEXTS[key] = items
                result = await orig(self, endpoint, data, *a, **kw)
                # Only successful sends count toward the repeat limit.
                items = _RECENT_TEXTS.get(key, items)
                items.append((time.monotonic(), text))
                _RECENT_TEXTS[key] = items[-40:]
                if len(_RECENT_TEXTS) > 2000:
                    for k in list(_RECENT_TEXTS)[:500]:
                        _RECENT_TEXTS.pop(k, None)
                return result
        return await orig(self, endpoint, data, *a, **kw)

    _do_post._outgoing_guard = True
    Bot._do_post = _do_post


async def run_webhook(base_url: str) -> None:
    from aiohttp import web

    secret_token = webhook_secret_token()
    application = build_application()
    install_outgoing_guard()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="OK", status=200)

    async def telegram_webhook(request: web.Request) -> web.Response:
        received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not webhook_secret_matches(received):
            logger.warning("Webhook request rejected: invalid secret token")
            return web.Response(status=403, text="forbidden")
        try:
            payload = await request.json()
        except Exception:
            return web.Response(status=400, text="bad request")
        if not isinstance(payload, dict):
            return web.Response(status=400, text="bad request")
        update = Update.de_json(payload, application.bot)
        if update is not None:
            uid = getattr(update, "update_id", None)
            if isinstance(uid, int) and _seen_update(uid):
                logger.warning("Duplicate webhook update ignored: update_id=%s", uid)
                return web.Response(status=200, text="OK")
            logger.info("Webhook update received: update_id=%s kind=%s", uid, _update_kind(update))
            await application.update_queue.put(update)
        return web.Response(status=200, text="OK")

    web_app = web.Application(client_max_size=2 * 1024 * 1024)
    web_app.router.add_get("/", health, allow_head=True)
    web_app.router.add_post("/webhook", telegram_webhook)

    runner = web.AppRunner(web_app, access_log=None)
    # بدون نمایش نسخه سرور
    await runner.setup()
    port = int(os.getenv("PORT", "7860"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("HTTP server (health + webhook) listening on port %d", port)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    started = False
    initialized = False
    try:
        await application.initialize()
        initialized = True
        # initialize() خودش post_init را صدا می‌زند؛ در این پروژه post_init تعریف نشده است.
        await application.start()
        started = True
        try:
            from app import selfheal
            selfheal.start_health(asyncio.get_running_loop())
        except Exception as exc:
            logger.warning("Self-heal health check failed to start: %s", type(exc).__name__)
        try:
            await restore_pending_auto_deletes(application.bot)
        except Exception as exc:
            logger.warning("Auto-delete restore failed: %s", type(exc).__name__)
        try:
            await members.restore_members(application.bot, get_archive_channel_id())
        except Exception as exc:
            logger.warning("Members restore failed: %s", type(exc).__name__)
        try:
            resume.start_startup_check(application.bot)
        except Exception as exc:
            logger.warning("In-flight restart check failed to start: %s", type(exc).__name__)

        webhook_url = f"{base_url}/webhook"
        await application.bot.set_webhook(
            url=webhook_url,
            secret_token=secret_token,
            drop_pending_updates=False,
            allowed_updates=Update.ALL_TYPES,
        )
        logger.info("Bot started in webhook mode at %s", webhook_url)
        try:
            from app.downloader import start_youtube_quality_check
            start_youtube_quality_check()
        except Exception as exc:
            logger.warning("YouTube startup quality check failed to start: %s", type(exc).__name__)

        await stop_event.wait()
        logger.info("Shutdown signal received; stopping (webhook stays registered).")
        resume._shutting_down = True
    finally:
        # نکته مهم: هرگز delete_webhook صدا زده نمی‌شود تا پیام بعدی کاربر سرویس رندر را بیدار کند.
        try:
            await runner.cleanup()
        except Exception as exc:
            logger.warning("HTTP server cleanup error: %s", type(exc).__name__)
        if initialized:
            try:
                # قبل از توقف کانتینر، وضعیت حذف خودکار در پیام سنجاق‌شده آرشیو نوشته شود.
                await flush_auto_delete_state(application.bot)
            except Exception as exc:
                logger.warning("Auto-delete state flush failed: %s", type(exc).__name__)
            try:
                await members.flush_members(application.bot)
            except Exception as exc:
                logger.warning("Members flush failed: %s", type(exc).__name__)
            try:
                from app.prefetch import prefetch_manager
                prefetch_manager.cancel_all()
            except Exception as exc:
                logger.warning("Prefetch cleanup failed: %s", type(exc).__name__)
            try:
                await resume.on_shutdown(application.bot)
            except Exception as exc:
                logger.warning("Resume shutdown save failed: %s", type(exc).__name__)
            try:
                await inflight.flush(application.bot)
            except Exception as exc:
                logger.warning("In-flight flush failed: %s", type(exc).__name__)
        if started:
            try:
                await application.stop()
            except Exception as exc:
                logger.warning("application.stop error: %s", type(exc).__name__)
        if initialized:
            try:
                await application.shutdown()
            except Exception as exc:
                logger.warning("application.shutdown error: %s", type(exc).__name__)
        logger.info("Bot stopped cleanly.")


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("خطا: متغیر محیطی TELEGRAM_BOT_TOKEN تنظیم نشده است.")

    base_url = webhook_base_url()
    if base_url:
        asyncio.run(run_webhook(base_url))
        return

    start_health_server_if_needed()
    app = build_application()
    logger.info("Bot started and polling...")
    async def _post_init(application):
        try:
            from app import selfheal
            selfheal.start_health(asyncio.get_running_loop())
        except Exception as exc:
            logger.warning("Self-heal health check failed to start: %s", type(exc).__name__)
        try:
            await restore_pending_auto_deletes(application.bot)
        except Exception as exc:
            logger.warning("Auto-delete restore failed: %s", type(exc).__name__)
        try:
            await members.restore_members(application.bot, get_archive_channel_id())
        except Exception as exc:
            logger.warning("Members restore failed: %s", type(exc).__name__)
        try:
            resume.start_startup_check(application.bot)
        except Exception as exc:
            logger.warning("In-flight restart check failed to start: %s", type(exc).__name__)

    async def _post_stop(application):
        resume._shutting_down = True
        try:
            # post_stop قبل از shutdown اجرا می‌شود، پس bot هنوز می‌تواند درخواست بفرستد.
            await flush_auto_delete_state(application.bot)
        except Exception as exc:
            logger.warning("Auto-delete state flush failed: %s", type(exc).__name__)
        try:
            await members.flush_members(application.bot)
        except Exception as exc:
            logger.warning("Members flush failed: %s", type(exc).__name__)
        try:
            from app.prefetch import prefetch_manager
            prefetch_manager.cancel_all()
        except Exception as exc:
            logger.warning("Prefetch cleanup failed: %s", type(exc).__name__)
        try:
            await resume.on_shutdown(application.bot)
        except Exception as exc:
            logger.warning("Resume shutdown save failed: %s", type(exc).__name__)
        try:
            await inflight.flush(application.bot)
        except Exception as exc:
            logger.warning("In-flight flush failed: %s", type(exc).__name__)

    app.post_init = _post_init
    app.post_stop = _post_stop
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
