import base64
import logging
import os
from pathlib import Path

BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "3"))
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()
# اختیاری: پروکسی برای yt-dlp و دانلود مستقیم (مثلاً http://user:pass@host:port یا socks5://host:port)
PROXY_URL = os.getenv("PROXY_URL", "").strip()

# صاحب ربات (گیرنده تیکت‌های پشتیبانی): @daani1419
def _admin_chat_id() -> int:
    raw = os.getenv("ADMIN_CHAT_ID", "").strip()
    try:
        return int(raw) if raw else 2066398246
    except ValueError:
        return 2066398246


ADMIN_CHAT_ID = _admin_chat_id()


def is_subtitles_admin_only() -> bool:
    '''آیا ابزار زیرنویس فارسی فعلاً فقط برای ادمین فعال است؟ (پیش‌فرض: False)'''
    raw = os.getenv("SUBTITLES_ADMIN_ONLY", "false").strip().lower()
    return raw not in ("0", "false", "no", "off")


SUBTITLES_ADMIN_ONLY = is_subtitles_admin_only()


def can_use_subtitles(user_id) -> bool:
    '''بررسی دسترسی کاربر به گزینه «زیرنویس فارسی».'''
    if not is_subtitles_admin_only():
        return True
    try:
        return user_id is not None and int(user_id) == ADMIN_CHAT_ID
    except (TypeError, ValueError):
        return False

def is_cover_admin_only() -> bool:
    raw = os.getenv("COVER_ADMIN_ONLY", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def is_cover_tool_enabled() -> bool:
    return os.getenv("COVER_TOOL_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


def can_use_covers(user_id) -> bool:
    if not is_cover_tool_enabled():
        return False
    if not is_cover_admin_only():
        return True
    try:
        return user_id is not None and int(user_id) == ADMIN_CHAT_ID
    except (TypeError, ValueError):
        return False


# کانال خصوصی آرشیو (اختیاری): فایل‌های بزرگ‌تر از ۴۹ مگابایت یک بار آنجا ذخیره می‌شوند
# و برای درخواست‌های بعدی با copyMessage از همان کانال برای کاربر کپی می‌شوند.
def _archive_channel_id():
    raw = os.getenv("ARCHIVE_CHANNEL_ID", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


ARCHIVE_CHANNEL_ID = _archive_channel_id()

# حذف خودکار فایل‌های ارسال‌شده از چت کاربر (پیش‌فرض ۱۸۰ ثانیه = ۳ دقیقه). مقدار <= 0 یعنی غیرفعال.
def _auto_delete_seconds() -> int:
    try:
        return int(os.getenv("AUTO_DELETE_SECONDS", "180").strip() or "180")
    except ValueError:
        return 180


AUTO_DELETE_SECONDS = _auto_delete_seconds()

ALLOWED_USER_IDS_RAW = os.getenv("ALLOWED_USER_IDS", "").strip()
ALLOWED_USER_IDS = {
    int(uid.strip())
    for uid in ALLOWED_USER_IDS_RAW.split(",")
    if uid.strip().isdigit()
}

# محدودیت ۵۰ مگابایتی آپلود Bot API تلگرام
TELEGRAM_MAX_BYTES = 49 * 1024 * 1024  # 49 MB برای حاشیه امن
BOT_API_MAX_BYTES = TELEGRAM_MAX_BYTES  # سقف آپلود سریع Bot API (python-telegram-bot)
MTPROTO_MAX_BYTES = 1950 * 1024 * 1024  # سقف آپلود مستقیم MTProto (~2 GB با حاشیه امن)


def is_mtproto_enabled() -> bool:
    """آپلود بزرگ MTProto فقط وقتی TELEGRAM_API_ID و TELEGRAM_API_HASH هر دو تنظیم شده باشند."""
    return bool(os.getenv("TELEGRAM_API_ID", "").strip() and os.getenv("TELEGRAM_API_HASH", "").strip())


def effective_max_bytes() -> int:
    """سقف حجم فایل قابل ارسال: ~1.95 GB با MTProto، وگرنه 49 MB (Bot API)."""
    return MTPROTO_MAX_BYTES if is_mtproto_enabled() else BOT_API_MAX_BYTES


def effective_source_max_bytes() -> int:
    """سقف حجم فایل خام دانلودی: با MTProto حداقل به اندازه سقف ارسال (~1.95 GB)."""
    if is_mtproto_enabled():
        return max(MAX_SOURCE_BYTES, MTPROTO_MAX_BYTES)
    return MAX_SOURCE_BYTES
COMPRESS_TARGET_MB = 45.0              # هدف فشرده‌سازی ویدیو
MAX_SOURCE_BYTES = 500 * 1024 * 1024   # حداکثر حجم فایل خام دانلودی (500 MB)
LINK_TTL_SECONDS = 1800                # اعتبار دکمه‌های هر لینک (۳۰ دقیقه)

QUALITY_LABELS = {
    "480": "۴۸۰p",
    "720": "۷۲۰p (HD)",
    "1080": "۱۰۸۰p (Full HD)",
    "best": "کیفیت اصلی",
}


def _normalize_channel(raw: str) -> str | None:
    """کانال جوین اجباری: @username یا آیدی عددی -100..."""
    value = (raw or "").strip()
    if not value:
        return None
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):].strip("/")
            break
    if not value:
        return None
    if value.lstrip("-").isdigit():
        return value
    if not value.startswith("@"):
        value = "@" + value
    return value


# جوین اجباری: مثلاً REQUIRED_CHANNEL=@RadoClub (خالی = غیرفعال)
required_channel: str | None = _normalize_channel(os.getenv("REQUIRED_CHANNEL", ""))
_required_channel_url_env = os.getenv("REQUIRED_CHANNEL_URL", "").strip()
if _required_channel_url_env:
    required_channel_url: str | None = _required_channel_url_env
elif required_channel and required_channel.startswith("@"):
    required_channel_url = f"https://t.me/{required_channel[1:]}"
else:
    required_channel_url = None


# ---------- کوکی‌ها ----------
DATA_DIR = os.getenv("DATA_DIR", "/app/data").strip() or "/app/data"
cookies_dir = os.path.join(DATA_DIR, "cookies")  # کوکی شخصی هر کاربر: user_<id>.txt
GLOBAL_COOKIES_FROM_B64 = os.path.join(DATA_DIR, "global_cookies.txt")
COOKIES_MAX_BYTES = 512 * 1024

_cfg_logger = logging.getLogger("tg-downloader-bot.config")


def _prepare_global_cookies() -> str:
    """اگر COOKIES_FILE تنظیم نشده، COOKIES_TXT_B64 را در فایل سراسری می‌نویسد (ماندگار در ری‌استارت)."""
    if COOKIES_FILE and Path(COOKIES_FILE).is_file():
        return COOKIES_FILE
    b64 = os.getenv("COOKIES_TXT_B64", "").strip()
    if not b64:
        return COOKIES_FILE
    try:
        raw = base64.b64decode(b64, validate=False)
        dest = Path(GLOBAL_COOKIES_FROM_B64)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        os.chmod(dest, 0o600)
        _cfg_logger.info("Global cookies loaded from COOKIES_TXT_B64.")
        return str(dest)
    except Exception as exc:  # محتوای کوکی هرگز لاگ نمی‌شود
        _cfg_logger.warning("Could not decode COOKIES_TXT_B64: %s", type(exc).__name__)
        return COOKIES_FILE


global_cookies_file: str = _prepare_global_cookies()
