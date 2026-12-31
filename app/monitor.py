"""تیکت خودکار مانیتورینگ برای درخواست‌های کند یا ناموفق دانلود — کاملاً رایگان، بدون سرویس جانبی.

برای هر درخواست دانلود (بعد از نوبت گرفتن از صف FIFO):
- مدت زمان از لحظه شروع واقعی دانلود اندازه‌گیری می‌شود (انتظار در صف جداگانه ثبت می‌شود).
- سقف زمانی = MONITOR_BASE_SECONDS (پیش‌فرض ۱۸۰ ثانیه) + MONITOR_SECONDS_PER_MB × حجم فایل (وقتی حجم معلوم شد).
- اگر درخواست هنوز در حال اجراست و از سقف رد شد -> یک تیکت «کند» برای ادمین (دانلود لغو نمی‌شود).
- اگر درخواست با خطا شکست خورد -> یک تیکت «خطا» (مواردی که مشخصاً تقصیر کاربر است مثل لینک نامعتبر/پشتیبانی‌نشده
  رد می‌شوند؛ موارد مشکوک مثل محتوای خصوصی/در دسترس نبودن با محدودیت نرخ فرستاده می‌شوند).
- ضد اسپم: تکرار همان پلتفرم + همان نوع خطا در بازه MONITOR_DEDUPE_COOLDOWN_SECONDS (پیش‌فرض ۹۰۰) فرستاده نمی‌شود
  و حداکثر MONITOR_MAX_TICKETS_PER_HOUR (پیش‌فرض ۱۲) تیکت در ساعت؛ تعداد موارد سرکوب‌شده در تیکت بعدی ذکر می‌شود.
- ارسال تیکت در پس‌زمینه انجام می‌شود و هرگز دانلود کاربر را خراب یا کند نمی‌کند.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import sys
import time
from collections import deque
from typing import Optional

from app.config import ADMIN_CHAT_ID
from app.i18n import platform_key_for_url

logger = logging.getLogger("tg-downloader-bot.monitor")


def _env_float(name: str, default: float) -> float:
    try:
        raw = os.getenv(name, "").strip()
        return float(raw) if raw else float(default)
    except (TypeError, ValueError):
        return float(default)


def _env_int(name: str, default: int) -> int:
    try:
        raw = os.getenv(name, "").strip()
        return int(float(raw)) if raw else int(default)
    except (TypeError, ValueError):
        return int(default)


def _default_enabled() -> bool:
    # مجموعه‌تست‌های موجود نباید پیام اضافه به ادمین بفرستند؛ تست خود مانیتور صریحاً فعالش می‌کند.
    base = os.path.basename(sys.argv[0] or "")
    return not base.startswith("test_")


def settings() -> dict:
    enabled_raw = os.getenv("MONITOR_TICKETS_ENABLED", "").strip().lower()
    if enabled_raw in ("1", "true", "yes", "on"):
        enabled = True
    elif enabled_raw in ("0", "false", "no", "off"):
        enabled = False
    else:
        enabled = _default_enabled()
    return {
        "enabled": enabled,
        "base": max(1.0, _env_float("MONITOR_BASE_SECONDS", 180.0)),
        "per_mb": max(0.0, _env_float("MONITOR_SECONDS_PER_MB", 3.0)),
        "cooldown": max(0.0, _env_float("MONITOR_DEDUPE_COOLDOWN_SECONDS", 900.0)),
        "max_per_hour": max(0, _env_int("MONITOR_MAX_TICKETS_PER_HOUR", 12)),
    }


def budget_seconds(size_bytes: Optional[int], cfg: Optional[dict] = None) -> float:
    cfg = cfg or settings()
    extra = 0.0
    if size_bytes:
        extra = (float(size_bytes) / 1048576.0) * cfg["per_mb"]
    return cfg["base"] + extra


_PLATFORM_FA = {
    "spotify": "اسپاتیفای",
    "youtube": "یوتیوب",
    "instagram": "اینستاگرام",
    "twitter": "ایکس (توییتر)",
    "soundcloud": "ساندکلود",
    "tiktok": "تیک‌تاک",
    "threads": "تردز",
    "facebook": "فیسبوک",
    "pinterest": "پینترست",
}

_MEDIA_FA = {"video": "ویدیو", "audio": "صدا (MP3)", "voice": "ویس", "subtitle": "اضافه کردن زیرنویس فارسی به ویدیو", "cover": "کاور ویدیو", "cover_ai": "بهبود کاور با هوش مصنوعی", "cover_design": "ساخت تامنیل"}
_QUALITY_FA = {"360": "۳۶۰p", "480": "۴۸۰p", "720": "۷۲۰p", "1080": "۱۰۸۰p", "best": "بهترین کیفیت", "audio": "صدا"}
_STAGE_FA = {"download": "دانلود", "compress": "فشرده‌سازی", "upload": "آپلود به تلگرام", "extract_audio": "استخراج صدا", "transcribe": "تبدیل گفتار به متن", "translate": "ترجمه به فارسی", "burn_subtitles": "چسباندن زیرنویس فارسی"}


def platform_label(url: str) -> str:
    key = platform_key_for_url(url) or ""
    return _PLATFORM_FA.get(key, key or "نامشخص")


def format_label(media_type: str, quality: str) -> str:
    m = _MEDIA_FA.get(media_type, media_type or "?")
    if media_type == "video":
        return f"{m} / {_QUALITY_FA.get(quality, quality or '?')}"
    return m


def fmt_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "نامشخص"
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f} ثانیه"
    m, s = divmod(int(round(seconds)), 60)
    return f"{m} دقیقه و {s} ثانیه"


def fmt_size(size_bytes: Optional[int]) -> str:
    if not size_bytes:
        return "نامشخص"
    return f"{size_bytes / 1048576.0:.1f} مگابایت"


_SECRET_PATTERNS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),  # bot token
    re.compile(r"(?i)\b(cookie|cookies|authorization|set-cookie)\b\s*[:=][^\n]*"),
    re.compile(r"(?i)\b(token|api[_-]?key|api[_-]?hash|password|passwd|secret|session|sessdata)\b\s*[:=]\s*\S+"),
    re.compile(r"(?i)([?&](?:token|sig|signature|key|auth|access_token)=)[^&\s]+"),
    re.compile(r"(?i)\b(?:https?|socks5h?|socks4)://[^\s/@]+:[^\s/@]+@"),  # proxy credentials
    re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{48,}(?![A-Za-z0-9_-])"),  # long opaque secrets
]


def sanitize(text: str, limit: int = 300) -> str:
    """حذف هر چیزی شبیه توکن/کوکی/رمز از متن خطا و کوتاه کردن آن."""
    s = str(text or "")
    s = _SECRET_PATTERNS[0].sub("[حذف‌شده]", s)
    s = _SECRET_PATTERNS[1].sub(lambda m: m.group(1) + "=[حذف‌شده]", s)
    s = _SECRET_PATTERNS[2].sub(lambda m: m.group(1) + "=[حذف‌شده]", s)
    s = _SECRET_PATTERNS[3].sub(lambda m: m.group(1) + "[حذف‌شده]", s)
    s = _SECRET_PATTERNS[4].sub("[پروکسی]@", s)
    s = _SECRET_PATTERNS[5].sub("[حذف‌شده]", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s


def user_label(user) -> str:
    if user is None:
        return "نامشخص"
    uid = getattr(user, "id", None)
    username = getattr(user, "username", None)
    name = (getattr(user, "full_name", None) or " ".join(
        p for p in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if p
    )).strip()
    parts = []
    if username:
        parts.append("@" + str(username))
    if name:
        parts.append(name)
    parts.append(f"ID: {uid}" if uid is not None else "ID: نامشخص")
    return " | ".join(parts)


# ---------- طبقه‌بندی خطاها ----------
# user: مشخصاً ناشی از لینک/انتخاب کاربر -> بدون تیکت
# limited: احتمالاً مشکل محتوا/دسترسی -> تیکت با محدودیت نرخ (dedupe)
# error: خطای واقعی -> تیکت
_USER_CAUSED_NAMES = {"SpotifyUnsupportedError", "PhotoOnlyError"}
# استوری اینستاگرام: منقضی/حذف‌شده، پیج خصوصی، بدون استوری فعال، هایلایت پشتیبانی‌نشده -> ناشی از محتوا/کاربر
_STORY_USER_REASONS = {"expired", "private", "none", "highlight"}
_LIMITED_NAMES = {"SpotifyNotFoundError", "PostUnavailableError", "CobaltRateLimitError"}
_USER_CAUSED_TEXT = (
    "unsupported url",
    "is not a valid url",
    "invalid url",
    "no video could be found",
)
_LIMITED_TEXT = (
    "private",
    "login",
    "sign in",
    "not available",
    "unavailable",
    "removed",
    "deleted",
    "does not exist",
    "not found",
    "age-restricted",
    "confirm your age",
    "geo",
    "copyright",
    "file is larger than max-filesize",
)



def _user_cancelled_request() -> bool:
    try:
        from app import subtitle_cancel
        control = subtitle_cancel.current.get()
        if control is not None and getattr(control, "cancelled", False):
            return True
    except Exception:
        pass
    try:
        from app import jobstate
        job = jobstate.current_job() if hasattr(jobstate, "current_job") else None
        reason = (getattr(job, "abort_reason", "") or "").lower() if job is not None else ""
        if "cancel" in reason:
            return True
    except Exception:
        pass
    return False


def classify_failure(exc: Optional[BaseException], reason_key: str = "") -> tuple[str, str]:
    """Returns (category, error_key). category in {"user", "limited", "error"}."""
    if reason_key == "memory_full":
        return "limited", "memory_full"
    if reason_key == "still_too_large":
        return "limited", "still_too_large"
    if exc is None:
        return "error", reason_key or "unknown"
    name = type(exc).__name__
    if name == "DrmProtectedError" or "drm protected" in str(exc).lower():
        return "user", "drm_protected"
    if name == "SubtitleError":
        reason = getattr(exc, "reason", "subtitle_failed")
        if reason in {"no_audio", "no_speech"}:
            return "user", f"subtitle_{reason}"
        return "error", f"subtitle_{reason}"
    if name == "StoryUnavailableError":
        reason = getattr(exc, "reason", "failed")
        if reason in _STORY_USER_REASONS:
            return "user", f"story_{reason}"
        # "failed": هیچ‌کدام از منابع رایگان استوری پاسخ سالم ندادند -> خطای واقعی سرویس
        return "error", "story_sources_failed"
    name = type(exc).__name__
    if name in _USER_CAUSED_NAMES:
        return "user", name
    if name in _LIMITED_NAMES:
        return "limited", name
    text = str(exc).lower()
    if any(k in text for k in _USER_CAUSED_TEXT):
        return "user", "unsupported_or_invalid_link"
    if name == "TimeoutExpired":
        return "error", "ffmpeg_timeout"
    if any(k in text for k in _LIMITED_TEXT):
        return "limited", "content_unavailable"
    if "timed out" in text or "timeout" in text:
        return "error", "timeout"
    if "429" in text or "too many requests" in text:
        return "error", "rate_limited"
    if "502" in text or "503" in text or "500" in text:
        return "error", "upstream_5xx"
    return "error", name


# ---------- ضد اسپم ----------
class _Throttle:
    def __init__(self) -> None:
        self.last_sent: dict = {}
        self.sent_times: deque = deque()
        self.suppressed_by_key: dict = {}
        self.suppressed_total = 0

    def reset(self) -> None:
        self.last_sent.clear()
        self.sent_times.clear()
        self.suppressed_by_key.clear()
        self.suppressed_total = 0

    def decide(self, key: tuple, now: float, cfg: dict) -> tuple[bool, int, int]:
        """Returns (allowed, suppressed_same_key, suppressed_total_since_last_sent)."""
        while self.sent_times and now - self.sent_times[0] > 3600:
            self.sent_times.popleft()
        last = self.last_sent.get(key)
        blocked = last is not None and (now - last) < cfg["cooldown"]
        if not blocked and cfg["max_per_hour"] and len(self.sent_times) >= cfg["max_per_hour"]:
            blocked = True
        if blocked:
            self.suppressed_by_key[key] = self.suppressed_by_key.get(key, 0) + 1
            self.suppressed_total += 1
            return False, 0, 0
        same = self.suppressed_by_key.pop(key, 0)
        total = self.suppressed_total
        self.suppressed_total = 0
        self.last_sent[key] = now
        self.sent_times.append(now)
        return True, same, total


throttle = _Throttle()
_background_tasks: set = set()


def build_ticket_text(kind: str, info: dict, suppressed_same: int = 0, suppressed_total: int = 0) -> str:
    title = "🐢 تیکت خودکار: درخواست کند" if kind == "slow" else "❌ تیکت خودکار: خطای درخواست"
    e = html.escape
    lines = [
        f"<b>{title}</b>",
        f"🌐 پلتفرم: {e(info.get('platform', 'نامشخص'))}",
        f"🔗 لینک: {e(sanitize(info.get('url', ''), 500))}",
        f"🎚 فرمت/کیفیت: {e(info.get('format', 'نامشخص'))}",
        f"⏱ مدت از شروع دانلود: {fmt_duration(info.get('elapsed'))}",
        f"🕒 انتظار در صف: {fmt_duration(info.get('queue_wait') or 0.0)}",
        f"📦 حجم فایل: {fmt_size(info.get('size'))}",
        f"📍 مرحله: {_STAGE_FA.get(info.get('stage'), info.get('stage') or 'نامشخص')}",
        f"⏳ سقف زمانی مجاز: {fmt_duration(info.get('budget'))}",
    ]
    if kind == "slow":
        lines.append("📝 وضعیت: درخواست هنوز در حال اجراست و لغو نشده.")
    else:
        lines.append(f"📝 علت خطا: {e(sanitize(info.get('reason', '')) or 'نامشخص')}")
    lines.append(f"👤 کاربر: {e(info.get('user', 'نامشخص'))}")
    if suppressed_total:
        extra = f" ({suppressed_same} مورد مشابه همین پلتفرم/خطا)" if suppressed_same else ""
        lines.append(f"🔕 تیکت‌های سرکوب‌شده از آخرین تیکت: {suppressed_total}{extra}")
    return "\n".join(lines)


async def _send_ticket(bot, kind: str, key: tuple, info: dict) -> None:
    try:
        cfg = settings()
        allowed, same, total = throttle.decide(key, time.monotonic(), cfg)
        if not allowed:
            logger.info("Monitor ticket suppressed (anti-spam): kind=%s key=%s", kind, key)
            return
        text = build_ticket_text(kind, info, same, total)
        await bot.send_message(chat_id=ADMIN_CHAT_ID, text=text, parse_mode="HTML", disable_web_page_preview=True)
        logger.info("Monitor ticket sent to admin: kind=%s key=%s", kind, key)
    except Exception as exc:  # هرگز نباید روی دانلود کاربر اثر بگذارد
        logger.warning("Monitor ticket could not be sent: %s: %s", type(exc).__name__, sanitize(str(exc), 150))


def _spawn(coro) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


class RequestMonitor:
    """Per-request timer. All public methods are exception-safe."""

    def __init__(self, bot, url: str, media_type: str, quality: str, user=None) -> None:
        self.bot = bot
        self.url = url
        self.media_type = media_type
        self.quality = quality
        self.user = user
        self.platform = platform_label(url)
        self.queue_wait = 0.0
        self.started: Optional[float] = None
        self.size: Optional[int] = None
        self.duration: Optional[float] = None
        self.stage = "download"
        self.slow_reported = False
        self.failure_reported = False
        self.finished = False
        self.outcome = "unknown"
        self._watch_task: Optional[asyncio.Task] = None
        self._changed: Optional[asyncio.Event] = None
        self.cfg = settings()

    # ---- lifecycle ----
    def start(self, queue_wait: float = 0.0) -> None:
        try:
            self.queue_wait = max(0.0, float(queue_wait or 0.0))
            self.started = time.monotonic()
            self.cfg = settings()
            self._changed = asyncio.Event()
            self._watch_task = asyncio.get_running_loop().create_task(self._watch())
        except Exception as exc:
            logger.debug("monitor start failed: %s", exc)

    def set_stage(self, stage: str) -> None:
        self.stage = stage

    def set_size(self, size_bytes: Optional[int]) -> None:
        try:
            if size_bytes and (self.size is None or size_bytes > self.size):
                self.size = int(size_bytes)
                if self._changed is not None:
                    self._changed.set()
        except Exception:
            pass

    def elapsed(self) -> float:
        if self.started is None:
            return 0.0
        return time.monotonic() - self.started

    def set_duration(self, duration_seconds: Optional[float]) -> None:
        try:
            if duration_seconds and float(duration_seconds) > 0:
                self.duration = float(duration_seconds)
                if self._changed is not None:
                    self._changed.set()
        except Exception:
            pass

    def budget(self) -> float:
        base_b = budget_seconds(self.size, self.cfg)
        if self.media_type in {"cover_ai", "cover_design"}:
            return max(420.0, base_b)
        if self.media_type == "subtitle":
            dur_extra = 6.0 * (self.duration or 60.0)
            return max(300.0, base_b + dur_extra)
        return base_b

    def _info(self, reason: str = "") -> dict:
        return {
            "platform": self.platform,
            "url": self.url,
            "format": format_label(self.media_type, self.quality),
            "elapsed": self.elapsed(),
            "queue_wait": self.queue_wait,
            "size": self.size,
            "stage": self.stage,
            "budget": self.budget(),
            "reason": reason,
            "user": user_label(self.user),
        }

    async def _watch(self) -> None:
        try:
            while not self.finished:
                remaining = self.budget() - self.elapsed()
                if remaining <= 0:
                    if not self.finished and not self.slow_reported:
                        self.slow_reported = True
                        logger.warning(
                            "Slow request exceeded budget: platform=%s url=%s stage=%s elapsed=%.1fs budget=%.1fs size=%s",
                            self.platform, self.url, self.stage, self.elapsed(), self.budget(), self.size,
                        )
                        if self.cfg["enabled"] and self.bot is not None:
                            _spawn(_send_ticket(self.bot, "slow", (self.platform, "slow"), self._info()))
                    return
                assert self._changed is not None
                self._changed.clear()
                try:
                    await asyncio.wait_for(self._changed.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("monitor watch failed: %s", exc)

    def report_failure(self, exc: Optional[BaseException] = None, reason_key: str = "", reason_text: str = "") -> None:
        try:
            if self.failure_reported or self.started is None:
                return
            self.failure_reported = True
            self.outcome = "failed"
            category, error_key = classify_failure(exc, reason_key)
            reason = reason_text or (f"{type(exc).__name__}: {exc}" if exc is not None else reason_key)
            if category == "user":
                logger.info("Monitor: user-caused failure not ticketed (%s): %s", error_key, self.url)
                return
            if not self.cfg["enabled"] or self.bot is None:
                return
            _spawn(_send_ticket(self.bot, "failure", (self.platform, error_key), self._info(reason)))
        except Exception as exc2:
            logger.debug("monitor failure report failed: %s", exc2)

    def mark_rejected(self, reason_key: str = "rejected") -> None:
        """درخواست به‌درستی و با پیام روشن رد شد (مثلاً ویدیوی بلندتر از سقف زیرنویس).
        خطا نیست: outcome=rejected ثبت می‌شود و تیکت خطا فرستاده نمی‌شود."""
        try:
            self.outcome = "rejected"
            self.failure_reported = True
            self.reject_reason = reason_key
        except Exception:
            pass

    def finish(self, success: bool) -> None:
        try:
            if self.finished:
                return
            self.finished = True
            if self._watch_task is not None:
                self._watch_task.cancel()
            if self.started is None:
                return
            if self.outcome == "unknown":
                self.outcome = "ok" if success else "failed"
            if not success and not self.failure_reported:
                if _user_cancelled_request():
                    self.outcome = "cancelled"
                    self.failure_reported = True
                    logger.info("Monitor: user cancelled; no failure ticket")
                else:
                    # خروجی ناموفق بدون استثنا (نباید معمولاً رخ دهد)
                    self.report_failure(reason_key="unknown", reason_text="درخواست بدون ارسال فایل پایان یافت")
            logger.info(
                "Request timing: platform=%s url=%s format=%s/%s outcome=%s duration=%.1fs queue_wait=%.1fs "
                "size=%s budget=%.1fs slow=%s stage=%s",
                self.platform, self.url, self.media_type, self.quality, self.outcome, self.elapsed(),
                self.queue_wait, self.size, self.budget(), self.slow_reported, self.stage,
            )
        except Exception as exc:
            logger.debug("monitor finish failed: %s", exc)


def begin(bot, url: str, media_type: str, quality: str, user=None, queue_wait: float = 0.0) -> Optional[RequestMonitor]:
    """Create and start a monitor; never raises."""
    try:
        m = RequestMonitor(bot, url, media_type, quality, user)
        m.start(queue_wait)
        return m
    except Exception:
        return None


def safe(monitor: Optional[RequestMonitor], method: str, *args, **kwargs) -> None:
    if monitor is None:
        return
    try:
        getattr(monitor, method)(*args, **kwargs)
    except Exception:
        pass
