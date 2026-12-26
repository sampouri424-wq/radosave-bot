import os

BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "3"))
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()

ALLOWED_USER_IDS_RAW = os.getenv("ALLOWED_USER_IDS", "").strip()
ALLOWED_USER_IDS = {
    int(uid.strip())
    for uid in ALLOWED_USER_IDS_RAW.split(",")
    if uid.strip().isdigit()
}

# محدودیت ۵۰ مگابایتی آپلود Bot API تلگرام
TELEGRAM_MAX_BYTES = 49 * 1024 * 1024  # 49 MB برای حاشیه امن
COMPRESS_TARGET_MB = 45.0              # هدف فشرده‌سازی ویدیو
MAX_SOURCE_BYTES = 500 * 1024 * 1024   # حداکثر حجم فایل خام دانلودی (500 MB)
LINK_TTL_SECONDS = 1800                # اعتبار دکمه‌های هر لینک (۳۰ دقیقه)

QUALITY_LABELS = {
    "480": "۴۸۰p",
    "720": "۷۲۰p (HD)",
    "1080": "۱۰۸۰p (Full HD)",
    "best": "کیفیت اصلی",
}
