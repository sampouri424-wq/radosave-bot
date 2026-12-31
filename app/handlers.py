import asyncio
import html
import threading
import time
from collections import OrderedDict
import logging
import os
import re
import shutil
import sys
import subprocess
import tempfile
import urllib.parse
from pathlib import Path
from typing import Optional

import yt_dlp
from telegram import InputMediaPhoto, InputMediaVideo, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut
from app.progress import ProgressReporter
from app import jobstate, subtitle_cancel, gallery_video
from app import inflight
from app import resume
from telegram.ext import ContextTypes

from app.config import (
    ADMIN_CHAT_ID,
    ALLOWED_USER_IDS,
    ARCHIVE_CHANNEL_ID,
    AUTO_DELETE_SECONDS,
    DATA_DIR,
    BOT_API_MAX_BYTES,
    MAX_CONCURRENT_DOWNLOADS,
    TELEGRAM_MAX_BYTES,
    can_use_subtitles,
    effective_max_bytes,
    is_mtproto_enabled,
    required_channel,
    required_channel_url,
)
from app.config import COOKIES_MAX_BYTES, cookies_dir
from app.downloader import (
    IMAGE_EXTS,
    VIDEO_EXTS,
    DownloadResult,
    PhotoOnlyError,
    DrmProtectedError,
    is_drm_error,
    CobaltRateLimitError,
    PostUnavailableError,
    user_cookies_path,
    compress_audio_to_limit,
    compress_video_to_limit,
    download_audio,
    download_video,
    normalize_video_quality,
    is_supported_platform_url,
    youtube_available_qualities,
    normalize_twitter_url,
    is_soundcloud_url,
    is_spotify_url,
    prepare_spotify_url,
    normalize_spotify_url,
    SpotifyUnsupportedError,
    SpotifyNotFoundError,
    probe_media,
    is_pinterest_url,
    is_youtube_url,
    _convert_audio,
    _media_ok,
)
from app.ig_story import StoryUnavailableError
from app.subtitles import SubtitleError, process_video_subtitles
from app.spotify import SPOTIFY_URI_SEARCH_RE, load_spotify_meta
from app.source_caption import audio_tags
from app.i18n import DEFAULT_LANG, SUPPORTED_LANGS, archive_caption, busy_message, t, user_delivery_caption
from app import mtproto_uploader
from app.youtube_queue import QueueFullError, download_queue, is_cobalt_backed_url
from app import monitor as request_monitor
from app.prefetch import is_prefetchable_url, prefetch_manager
from app.keyboards import (
    PLATFORM_CUSTOM_EMOJI,
    PLATFORM_CUSTOM_EMOJI_ALT,
    audio_only_keyboard,
    force_join_keyboard,
    back_to_menu_keyboard,
    language_keyboard,
    link_prompt_keyboard,
    subtitle_mode_keyboard,
    media_type_keyboard,
    platform_keyboard,
    video_quality_keyboard,
    youtube_quality_keyboard,
)
from app.storage import LinkStore, PendingDownload, UserFlowStore, UserLangStore

logger = logging.getLogger("tg-downloader-bot.handlers")

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
link_store = LinkStore()
lang_store = UserLangStore(os.getenv("USER_LANGS_FILE", "/app/data/user_langs.json"))
flow_store = UserFlowStore()
download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)


# ---------- کش file_id تلگرام برای لینک‌های پرتکرار ----------
# بعد از اولین ارسال موفق، file_id تلگرام برای (لینک نرمال‌شده، نوع، کیفیت) نگه داشته می‌شود.
# درخواست بعدی همان لینک با همان نوع/کیفیت، بدون دانلود دوباره و در کسری از ثانیه با file_id ارسال می‌شود.
# اگر تلگرام file_id را رد کند، ورودی کش حذف و دانلود عادی انجام می‌شود.
_FILE_ID_CACHE_MAX = 500
_FILE_ID_CACHE_TTL = 24 * 3600
_file_id_cache: "OrderedDict[tuple, tuple]" = OrderedDict()
_file_id_cache_lock = threading.Lock()

_YT_ID_RE = re.compile(r"(?:v=|/shorts/|/live/|/embed/|youtu\.be/)([A-Za-z0-9_-]{11})")


def _normalize_cache_url(url: str) -> str:
    url = (url or "").strip()
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    if host.endswith("youtube.com") or host == "youtu.be" or host.endswith(".youtube.com"):
        m = _YT_ID_RE.search(url)
        if m:
            return "youtube:" + m.group(1)
    if is_spotify_url(url):
        try:
            normalized = normalize_spotify_url(url, resolve_short=False)
            if normalized != url or "/track/" in normalized:
                return normalized
        except Exception:
            pass
    if normalize_twitter_url(url) != url or host in {"x.com", "twitter.com", "www.x.com", "www.twitter.com", "mobile.x.com", "mobile.twitter.com"}:
        return normalize_twitter_url(url)
    # حذف پارامترهای ردیابی رایج
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if not (k.lower().startswith("utm_") or k.lower() in {"igsh", "igshid", "s", "t", "si", "feature", "fbclid"})]
    path = parts.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit((parts.scheme.lower(), host, path, urllib.parse.urlencode(query), ""))


def _cache_key(url: str, media_type: str, quality: str) -> tuple:
    return (_normalize_cache_url(url), media_type, quality or "")


def file_id_cache_get(key: tuple) -> Optional[list]:
    now = time.time()
    with _file_id_cache_lock:
        entry = _file_id_cache.get(key)
        if not entry:
            return None
        stored_at, items = entry
        if now - stored_at > _FILE_ID_CACHE_TTL and not (items and _is_archive_copy_ref(items[0])):
            _file_id_cache.pop(key, None)
            return None
        _file_id_cache.move_to_end(key)
        return list(items)


# Replacement entries for legacy cached videos; original legacy entries stay untouched.
_gallery_cache_overlay: "OrderedDict[tuple, tuple]" = OrderedDict()
_large_photo_documents: "OrderedDict[str, bool]" = OrderedDict()


def _cached_document_video(key: tuple, items: Optional[list]) -> bool:
    if not key or len(key) < 2 or key[1] not in {"video", "subtitle"}:
        return False
    return any(
        item and item[0] == "document" and item[1] not in _large_photo_documents
        for item in (items or [])
    )


def _remember_large_photo(sent) -> Optional[tuple]:
    ref = _sent_file_ref(sent)
    if ref and ref[0] == "document":
        _large_photo_documents[ref[1]] = True
        while len(_large_photo_documents) > 1000:
            _large_photo_documents.popitem(last=False)
    return ref


def file_id_cache_put(key: tuple, items: list) -> None:
    if not items:
        return
    with _file_id_cache_lock:
        existing = _file_id_cache.get(key)
        if existing and _cached_document_video(key, existing[1]):
            _gallery_cache_overlay[key] = (time.time(), list(items))
            _gallery_cache_overlay.move_to_end(key)
            while len(_gallery_cache_overlay) > _FILE_ID_CACHE_MAX:
                _gallery_cache_overlay.popitem(last=False)
            return
        _file_id_cache[key] = (time.time(), list(items))
        _file_id_cache.move_to_end(key)
        while len(_file_id_cache) > _FILE_ID_CACHE_MAX:
            _file_id_cache.popitem(last=False)


# کپشن/عنوان منبع (پست یا آهنگ) برای هر کلید کش؛ همراه file_id نگه داشته می‌شود تا پاسخ از کش هم
# همان کپشن را نشان دهد. فقط در حافظه (مثل خود کش file_id).
_source_caption_cache: "OrderedDict[tuple, dict]" = OrderedDict()


def source_caption_cache_put(key: tuple, data: Optional[dict]) -> None:
    with _file_id_cache_lock:
        if data and (data.get("text") or data.get("title")):
            _source_caption_cache[key] = dict(data)
            _source_caption_cache.move_to_end(key)
        while len(_source_caption_cache) > _FILE_ID_CACHE_MAX:
            _source_caption_cache.popitem(last=False)


def source_caption_cache_get(key: tuple) -> dict:
    with _file_id_cache_lock:
        data = _source_caption_cache.get(key)
        return dict(data) if data else {}


def file_id_cache_drop(key: tuple) -> None:
    with _file_id_cache_lock:
        _file_id_cache.pop(key, None)


_cached_video_metadata: "OrderedDict[tuple, dict]" = OrderedDict()


def _remember_video_metadata(ref, width, height, duration, thumbnail=None) -> None:
    if not ref or not width or not height:
        return
    if hasattr(duration, "total_seconds"):
        duration = duration.total_seconds()
    data = {"width": int(width), "height": int(height), "duration": int(duration or 0)}
    if thumbnail:
        data["thumbnail"] = thumbnail
    _cached_video_metadata[tuple(ref)] = data
    _cached_video_metadata.move_to_end(tuple(ref))
    while len(_cached_video_metadata) > 1000:
        _cached_video_metadata.popitem(last=False)


def _cached_video_kwargs(ref) -> dict:
    data = dict(_cached_video_metadata.get(tuple(ref), {}))
    data["supports_streaming"] = True
    return data


def _sent_file_ref(msg) -> Optional[tuple]:
    """(نوع رسانه، file_id) از پیام ارسال‌شده."""
    if msg is None:
        return None
    if getattr(msg, "video", None):
        ref = ("video", msg.video.file_id)
        v = msg.video
        thumbs = getattr(v, "thumbnail", None)
        thumb_id = getattr(thumbs, "file_id", None)
        w, h = getattr(v, "width", None), getattr(v, "height", None)
        if isinstance(w, int) and isinstance(h, int):
            _remember_video_metadata(ref, w, h, getattr(v, "duration", 0),
                                     thumb_id if isinstance(thumb_id, str) else None)
        return ref
    if getattr(msg, "voice", None):
        return ("voice", msg.voice.file_id)
    if getattr(msg, "audio", None):
        return ("audio", msg.audio.file_id)
    if getattr(msg, "photo", None):
        return ("photo", msg.photo[-1].file_id)
    if getattr(msg, "document", None):
        return ("document", msg.document.file_id)
    return None


def _mtproto_copy_ref(sent, fallback_chat_id: int) -> Optional[tuple]:
    """("copy", from_chat_id, message_id) از پیام ارسال‌شده با MTProto (Telethon).

    فایل‌های بزرگ‌تر از سقف Bot API file_id قابل استفاده‌ی Bot API ندارند، ولی Bot API می‌تواند
    همان پیام را با copyMessage برای هر کاربری کپی کند (بدون دانلود و آپلود دوباره).
    """
    if isinstance(sent, (list, tuple)):
        sent = sent[0] if sent else None
    msg_id = getattr(sent, "id", None)
    if not isinstance(msg_id, int):
        return None
    src_chat = getattr(sent, "chat_id", None)
    if not isinstance(src_chat, int):
        src_chat = fallback_chat_id
    return ("copy", int(src_chat), int(msg_id))


# ---------- کپشن منبع (کپشن پست / نام آهنگ) همراه فایل تحویلی ----------
def _source_data_for_delivery(tmp_dir: Path, url: str) -> dict:
    """متادیتای منبع که هنگام دانلود ثبت شده (sidecar در پوشه موقت) یا متادیتای اسپاتیفای."""
    from app.source_caption import read_sidecar
    data = read_sidecar(tmp_dir)
    if is_spotify_url(url):
        sp = load_spotify_meta(tmp_dir)
        if sp and (sp.get("title") or sp.get("artist")):
            data = {"text": sp.get("title") or "", "title": sp.get("title") or "",
                    "artist": sp.get("artist") or "", "platform": "spotify"}
    return data or {}


def _plan_delivery_caption(lang: str, data: dict, media_type: str) -> tuple[str, list]:
    """(کپشن رسانه، پیام‌های اضافه برای کپشن کامل منبع اگر در ۱۰۲۴ کاراکتر جا نشود)."""
    from app.source_caption import compose, display_text
    promo = user_delivery_caption(lang)
    try:
        return compose(promo, display_text(data, media_type))
    except Exception as exc:
        logger.info("Source caption compose failed (%s); using promo caption only", type(exc).__name__)
        return promo, []


async def _send_source_followups(context, chat_id: int, parts: list, sent_ids: list) -> None:
    """ارسال کپشن کامل منبع به‌صورت پیام جدا بلافاصله بعد از رسانه؛ همراه رسانه بعد از ۳ دقیقه حذف می‌شود."""
    for part in parts or []:
        try:
            msg = await tg_retry(lambda part=part: context.bot.send_message(
                chat_id=chat_id, text=part, disable_web_page_preview=True), "send source caption")
            mid = _msg_id(msg)
            if mid is not None:
                sent_ids.append(mid)
                _schedule_auto_delete(context.bot, chat_id, mid)
        except Exception as exc:
            logger.info("Sending source caption message failed (%s: %s)", type(exc).__name__, str(exc)[:120])


class GalleryCacheMiss(RuntimeError):
    pass


def _delivery_cache_peek(key: tuple) -> Optional[list]:
    # Read-only lookup of legacy entries and their gallery-compatible replacements.
    with _file_id_cache_lock:
        overlay = _gallery_cache_overlay.get(key)
        if overlay:
            stored_at, items = overlay
            if time.time() - stored_at <= _FILE_ID_CACHE_TTL or (items and _is_archive_copy_ref(items[0])):
                return list(items)
    return None


def _delivery_cache_get(key: tuple) -> Optional[list]:
    replacement = _delivery_cache_peek(key)
    if replacement is not None:
        if _cached_document_video(key, replacement):
            return None
        return replacement
    with _file_id_cache_lock:
        entry = _file_id_cache.get(key)
        if entry and _cached_document_video(key, entry[1]):
            logger.info("Skipping cached document video without changing the cache: %s", key[0])
            return None
    return file_id_cache_get(key)


def _delivery_cache_drop(key: tuple) -> None:
    with _file_id_cache_lock:
        if key in _gallery_cache_overlay:
            _gallery_cache_overlay.pop(key, None)
            return
        entry = _file_id_cache.get(key)
        if entry and _cached_document_video(key, entry[1]):
            return
    file_id_cache_drop(key)


async def _send_cached(context, chat_id: int, items: list, caption: str, *, media_type: Optional[str] = None) -> list:
    """ارسال از روی file_id های کش‌شده یا کپی پیام MTProto.

    فهرست message_id پیام‌های ارسال‌شده را برمی‌گرداند (برای زمان‌بندی حذف خودکار)؛ خطا در صورت شکست.
    """
    if media_type in {"video", "subtitle"} and _cached_document_video(("", media_type), items):
        raise GalleryCacheMiss("Cached video is stored as a document")
    sent_ids: list = []

    def _note(m) -> None:
        mid = _delivery_msg_id(m)
        if mid is not None:
            sent_ids.append(mid)
        if len(items) == 1:
            from app import subtitle_resend
            subtitle_resend.note_cached(m, items[0])

    if len(items) == 1 and items[0] and items[0][0] == "copy":
        _, src_chat_id, src_message_id = items[0]
        _note(await context.bot.copy_message(
            chat_id=chat_id,
            from_chat_id=src_chat_id,
            message_id=src_message_id,
            caption=caption,
        ))
        return sent_ids
    if len(items) == 1:
        kind, fid = items[0]
        if kind == "video":
            sent = await context.bot.send_video(chat_id=chat_id, video=fid, caption=caption, **_cached_video_kwargs((kind, fid)))
        elif kind == "voice":
            sent = await context.bot.send_voice(chat_id=chat_id, voice=fid, caption=caption)
        elif kind == "audio":
            sent = await context.bot.send_audio(chat_id=chat_id, audio=fid, caption=caption)
        elif kind == "photo":
            sent = await context.bot.send_photo(chat_id=chat_id, photo=fid, caption=caption)
        else:
            sent = await context.bot.send_document(chat_id=chat_id, document=fid, caption=caption)
        _note(sent)
        return sent_ids
    for start in range(0, len(items), 10):
        chunk = items[start:start + 10]
        media = []
        docs = []
        for idx, (kind, fid) in enumerate(chunk):
            cap = caption if (start == 0 and idx == 0) else None
            if kind == "video":
                media.append(InputMediaVideo(media=fid, caption=cap, **_cached_video_kwargs((kind, fid))))
            elif kind == "photo":
                media.append(InputMediaPhoto(media=fid, caption=cap))
            else:
                docs.append((fid, cap))
        if media:
            if len(media) == 1:
                only = media[0]
                if isinstance(only, InputMediaVideo):
                    _note(await context.bot.send_video(chat_id=chat_id, video=only.media, caption=only.caption, supports_streaming=True))
                else:
                    _note(await context.bot.send_photo(chat_id=chat_id, photo=only.media, caption=only.caption))
            else:
                for m in (await context.bot.send_media_group(chat_id=chat_id, media=media)) or []:
                    _note(m)
        for fid, cap in docs:
            _note(await context.bot.send_document(chat_id=chat_id, document=fid, caption=cap))
    return sent_ids


# ---------- کانال خصوصی آرشیو: کش دائمی فایل‌های بزرگ‌تر از ۴۹ مگابایت ----------
# فایل بزرگ یک بار با MTProto در کانال خصوصی آرشیو آپلود می‌شود و سپس با copyMessage
# (بدون تگ فوروارد و بدون نام کانال) برای کاربر فرستاده می‌شود. درخواست‌های بعدی همان لینک
# مستقیم از کانال آرشیو کپی می‌شوند، حتی اگر کاربر پیام خودش را پاک کرده باشد.
_runtime_archive_channel_id: Optional[int] = None
_SETARCHIVE_RE = re.compile(r"^/setarchive(?:@\w+)?(?:\s|$)", re.IGNORECASE)


def get_archive_channel_id() -> Optional[int]:
    """کانال آرشیو فعال: اتصال زمان اجرا (setarchive / فوروارد ادمین) بر متغیر محیطی اولویت دارد."""
    if _runtime_archive_channel_id is not None:
        return _runtime_archive_channel_id
    return ARCHIVE_CHANNEL_ID


# ---------- حذف خودکار فایل‌های ارسالی از چت کاربر بعد از ۳ دقیقه ----------
# فایل‌های تحویلی به کاربر بعد از AUTO_DELETE_SECONDS (پیش‌فرض ۱۸۰ ثانیه) از چت خود کاربر پاک می‌شوند.
# کانال خصوصی آرشیو (Rado Archive) هرگز هدف حذف نیست و برای همیشه دست‌نخورده می‌ماند.
_AUTO_DELETE_TASKS: set = set()
_AUTO_DELETE_PENDING: dict = {}  # (chat_id, message_id) -> زمان حذف (unix)
_KNOWN_ARCHIVE_CHANNEL_ID = -1005911960638  # Rado Archive (محافظ اضافه، حتی اگر تنظیمات هنوز بار نشده باشد)
_auto_delete_bot = None


def _auto_delete_state_path() -> Path:
    return Path(DATA_DIR) / "auto_delete_pending.json"


def _save_auto_delete_state() -> None:
    """ذخیره فهرست حذف‌های در انتظار تا بعد از ری‌استارت/دیپلوی هم حذف انجام شود (بهترین تلاش)."""
    import json
    try:
        path = _auto_delete_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = [[c, m, due] for (c, m), due in _AUTO_DELETE_PENDING.items()]
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        logger.debug("Auto-delete state save skipped (%s)", type(exc).__name__)


def _is_archive_chat(chat_id: int) -> bool:
    if int(chat_id) == _KNOWN_ARCHIVE_CHANNEL_ID:
        return True
    archive_id = get_archive_channel_id()
    return archive_id is not None and int(chat_id) == int(archive_id)


async def _auto_delete_after(bot, chat_id: int, message_id: int, delay_seconds: float, due: float) -> None:
    finished = False
    removed = False
    gone = False
    try:
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        finished = True
        if _is_archive_chat(chat_id):
            return
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        removed = True
        logger.info("Auto-deleted message %s in chat %s after %ss", message_id, chat_id, AUTO_DELETE_SECONDS)
    except asyncio.CancelledError:
        # خاموش شدن سرور: در فایل وضعیت می‌ماند تا بعد از ری‌استارت دوباره زمان‌بندی شود.
        raise
    except Exception as exc:
        low = str(exc).lower()
        gone = "not found" in low or "message_id_invalid" in low
        logger.info(
            "Auto-delete skipped for message %s in chat %s (%s: %s)",
            message_id, chat_id, type(exc).__name__, str(exc)[:120],
        )
    finally:
        if finished:
            _AUTO_DELETE_PENDING.pop((int(chat_id), int(message_id)), None)
            _save_auto_delete_state()
            _request_auto_delete_remote_sync()
            if isinstance(chat_id, int) and chat_id > 0:
                try:
                    from app import subtitle_resend
                    await subtitle_resend.after_delete(bot, chat_id, message_id, deleted=removed or gone)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Subtitle resend notice skipped (%s)", type(exc).__name__)


def _schedule_auto_delete(bot, chat_id: int, message_id: int, delay_seconds: Optional[float] = None, _due: Optional[float] = None):
    """زمان‌بندی حذف پیام رسانه‌ای از چت کاربر بعد از delay_seconds (پیش‌فرض AUTO_DELETE_SECONDS = ۱۸۰).

    محافظ ایمنی: اگر chat_id همان کانال آرشیو خصوصی باشد هیچ حذفی زمان‌بندی نمی‌شود.
    """
    global _auto_delete_bot
    if delay_seconds is None:
        delay_seconds = AUTO_DELETE_SECONDS
    if AUTO_DELETE_SECONDS <= 0 or delay_seconds is None:
        return None
    if chat_id is None or not isinstance(message_id, int):
        return None
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return None
    if _is_archive_chat(chat_id):
        logger.debug("Auto-delete refused for archive channel chat %s (message %s)", chat_id, message_id)
        return None
    if delay_seconds <= 0 and _due is None:
        return None
    _auto_delete_bot = bot
    due = _due if _due is not None else time.time() + delay_seconds
    key = (chat_id, int(message_id))
    if key in _AUTO_DELETE_PENDING and _due is None:
        return None
    _AUTO_DELETE_PENDING[key] = due
    _save_auto_delete_state()
    _request_auto_delete_remote_sync()
    task = asyncio.create_task(_auto_delete_after(bot, chat_id, int(message_id), max(0.0, delay_seconds), due))
    _AUTO_DELETE_TASKS.add(task)
    task.add_done_callback(_AUTO_DELETE_TASKS.discard)
    return task


def _schedule_auto_delete_many(bot, chat_id: int, message_ids) -> None:
    for mid in message_ids or []:
        if isinstance(mid, int):
            _schedule_auto_delete(bot, chat_id, mid)


# ---------- ماندگاری صف حذف خودکار در پیام سنجاق‌شده کانال آرشیو ----------
# فایل‌سیستم پلن رایگان رندر موقتی است: با هر دیپلوی/ری‌استارت فایل محلی پاک می‌شود و
# تایمرهای حذف در انتظار از بین می‌رفتند. برای همین فهرست حذف‌های در انتظار در یک پیام
# بی‌صدا و سنجاق‌شده در کانال خصوصی Rado Archive هم ذخیره می‌شود (بدون دیتابیس خارجی).
AUTO_DELETE_STATE_HEADER = "⏳ RadoSave Auto-Delete State (System — Do Not Unpin)"
_AUTO_DELETE_STATE_PREFIX = "⏳ RadoSave Auto-Delete State"
_AUTO_DELETE_STATE_MAX_CHARS = 3800
_AUTO_DELETE_SYNC_DEBOUNCE = 1.5
_auto_delete_state_message_id: Optional[int] = None
_auto_delete_state_lock: Optional[asyncio.Lock] = None
_auto_delete_sync_task = None
_auto_delete_sync_dirty = False


def _auto_delete_archive_id() -> Optional[int]:
    try:
        archive_id = get_archive_channel_id()
        return int(archive_id) if archive_id is not None else None
    except (TypeError, ValueError):
        return None


def _auto_delete_entries_snapshot() -> list:
    entries = [[int(c), int(m), int(due)] for (c, m), due in _AUTO_DELETE_PENDING.items()]
    entries.sort(key=lambda e: e[2])
    return entries


def pinned_extra_entries_safe() -> list:
    try:
        from app import members as _members_mod
        extra = list(_members_mod.pinned_extra_entries())
    except Exception:
        extra = []
    try:
        from app import subtitle_prefs
        extra += subtitle_prefs.pinned_entries()
    except Exception:
        pass
    try:
        from app import moderation
        extra += moderation.pinned_entries()
    except Exception:
        pass
    try:
        extra += resume.pinned_entries()
    except Exception:
        pass
    try:
        from app import mtproto_uploader
        extra += mtproto_uploader.pinned_entries()
    except Exception:
        pass
    return extra


def _build_auto_delete_state_text(entries: list) -> str:
    """متن پیام وضعیت؛ همیشه زیر سقف ۴۰۹۶ کاراکتر تلگرام (حداکثر ۳۸۰۰)."""
    import json
    kept = [list(e) for e in entries]
    extra: list = []
    try:
        # شمارنده اعضا: فقط در حالت پشتیبان (وقتی توضیحات/MTProto در دسترس نیست) فهرست اعضا اینجا نگه داشته می‌شود.
        from app import members as _members_mod
        extra = _members_mod.pinned_extra_entries()
    except Exception:
        extra = []
    try:
        # دانلودهای در صف/در حال انجام (برای خبر دادن به کاربر بعد از ری‌استارت)
        from app import inflight as _inflight_mod
        extra = list(extra) + _inflight_mod.extra_entries()
    except Exception:
        pass
    try:
        from app import subtitle_prefs
        extra = list(extra) + subtitle_prefs.pinned_entries()
    except Exception:
        pass
    try:
        from app import moderation
        extra = list(extra) + moderation.pinned_entries()
    except Exception:
        pass
    try:
        # اشاره‌گر سند کارهای در حال انجام (ادامه‌ی خودکار بعد از ری‌استارت)
        extra = list(extra) + resume.pinned_entries()
    except Exception:
        pass
    try:
        from app import mtproto_uploader
        extra = list(extra) + mtproto_uploader.pinned_entries()
    except Exception:
        pass
    body = json.dumps(kept + extra, separators=(",", ":"))
    # اگر خیلی زیاد شد، زودترین حذف‌ها (مهم‌ترین‌ها) نگه داشته می‌شوند.
    while kept and len(AUTO_DELETE_STATE_HEADER) + 1 + len(body) > _AUTO_DELETE_STATE_MAX_CHARS:
        kept.pop()
        body = json.dumps(kept + extra, separators=(",", ":"))
    return f"{AUTO_DELETE_STATE_HEADER}\n{body}"


def _parse_auto_delete_state_text(text: Optional[str]) -> list:
    import json
    if not text:
        return []
    lines = text.split("\n", 1)
    if len(lines) < 2:
        return []
    try:
        data = json.loads(lines[1].strip() or "[]")
    except Exception:
        return []
    out = []
    for entry in data if isinstance(data, list) else []:
        try:
            out.append((int(entry[0]), int(entry[1]), float(entry[2])))
        except Exception:
            continue
    return out


def _pinned_is_state_message(pinned) -> bool:
    if pinned is None:
        return False
    text = getattr(pinned, "text", None) or getattr(pinned, "caption", None) or ""
    return isinstance(text, str) and text.startswith(_AUTO_DELETE_STATE_PREFIX)


def _get_auto_delete_state_lock() -> asyncio.Lock:
    global _auto_delete_state_lock
    if _auto_delete_state_lock is None:
        _auto_delete_state_lock = asyncio.Lock()
    return _auto_delete_state_lock


async def _read_archive_auto_delete_state(bot):
    """(available, entries): پیام سنجاق‌شده وضعیت را پیدا می‌کند. available=False یعنی آرشیو در دسترس نیست."""
    global _auto_delete_state_message_id
    archive_id = _auto_delete_archive_id()
    if archive_id is None or bot is None:
        return False, []
    try:
        chat = await bot.get_chat(archive_id)
    except Exception as exc:
        logger.warning("Auto-delete state: archive get_chat failed (%s); using local state only.", type(exc).__name__)
        return False, []
    pinned = getattr(chat, "pinned_message", None)
    if _pinned_is_state_message(pinned):
        _auto_delete_state_message_id = int(pinned.message_id)
        text = getattr(pinned, "text", None) or getattr(pinned, "caption", None)
        try:
            from app import members as _members_mod
            _members_mod.note_pinned_text(text)
        except Exception:
            pass
        try:
            from app import inflight as _inflight_mod
            _inflight_mod.note_pinned_text(text)
        except Exception:
            pass
        try:
            resume.note_pinned_text(text)
        except Exception:
            pass
        try:
            from app import mtproto_uploader
            mtproto_uploader.note_pinned_text(text)
        except Exception:
            pass
        try:
            from app import subtitle_prefs
            subtitle_prefs.note_pinned_text(text)
        except Exception:
            pass
        try:
            from app import moderation
            moderation.note_pinned_text(text)
        except Exception:
            pass
        return True, _parse_auto_delete_state_text(text)
    return True, []


async def _write_archive_auto_delete_state(bot) -> bool:
    """وضعیت فعلی را در پیام سنجاق‌شده آرشیو می‌نویسد (ساخت + سنجاق در اولین بار، ویرایش بعداً)."""
    global _auto_delete_state_message_id
    try:
        from app import inflight as _inflight_mod
        if _inflight_mod.writes_frozen():
            return True  # بعد از flush خاموش‌شدن دیگر چیزی نوشته نمی‌شود
    except Exception:
        pass
    archive_id = _auto_delete_archive_id()
    if archive_id is None or bot is None:
        return False
    async with _get_auto_delete_state_lock():
        try:
            # Preserve preferences from the archive before the first write in a new process.
            try:
                from app import subtitle_prefs
                if not subtitle_prefs._remote_seen:
                    previous_chat = await bot.get_chat(archive_id)
                    previous_pin = getattr(previous_chat, "pinned_message", None)
                    if _pinned_is_state_message(previous_pin):
                        subtitle_prefs.note_pinned_text(
                            getattr(previous_pin, "text", None) or getattr(previous_pin, "caption", None))
                    else:
                        subtitle_prefs._remote_seen = True
            except Exception as exc:
                logger.info("Subtitle preferences archive check skipped (%s)", type(exc).__name__)
            entries = _auto_delete_entries_snapshot()
            text = _build_auto_delete_state_text(entries)
            if _auto_delete_state_message_id is None:
                try:
                    chat = await bot.get_chat(archive_id)
                except Exception as exc:
                    logger.warning("Auto-delete state: archive get_chat failed (%s); kept local state only.", type(exc).__name__)
                    return False
                pinned = getattr(chat, "pinned_message", None)
                if _pinned_is_state_message(pinned):
                    _auto_delete_state_message_id = int(pinned.message_id)
                elif not entries and not pinned_extra_entries_safe():
                    # چیزی برای ذخیره نیست و پیام وضعیتی هم وجود ندارد: پیام خالی ساخته نمی‌شود.
                    return True
                else:
                    msg = await bot.send_message(archive_id, text, disable_notification=True)
                    _auto_delete_state_message_id = int(msg.message_id)
                    try:
                        await bot.pin_chat_message(archive_id, msg.message_id, disable_notification=True)
                    except Exception as exc:
                        logger.warning("Auto-delete state: pin failed (%s)", type(exc).__name__)
                    logger.info("Auto-delete state message created in archive channel (message %s).", msg.message_id)
                    return True
            try:
                await bot.edit_message_text(chat_id=archive_id, message_id=_auto_delete_state_message_id, text=text)
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return True
                if "not found" in str(exc).lower():
                    # پیام وضعیت پاک شده: دفعه بعد دوباره ساخته می‌شود.
                    _auto_delete_state_message_id = None
                logger.info("Auto-delete state edit skipped (%s)", str(exc)[:120])
                return False
            return True
        except Exception as exc:
            logger.warning("Auto-delete state sync failed (%s: %s)", type(exc).__name__, str(exc)[:120])
            return False


def _request_auto_delete_remote_sync() -> None:
    """همگام‌سازی با تأخیر کوتاه (debounce) تا آلبوم‌ها/دانلودهای پشت‌سرهم پیام وضعیت را اسپم نکنند."""
    global _auto_delete_sync_task, _auto_delete_sync_dirty
    if _auto_delete_archive_id() is None:
        return
    _auto_delete_sync_dirty = True
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if _auto_delete_sync_task is None or _auto_delete_sync_task.done():
        _auto_delete_sync_task = asyncio.create_task(_debounced_auto_delete_sync())
        _AUTO_DELETE_TASKS.add(_auto_delete_sync_task)
        _auto_delete_sync_task.add_done_callback(_AUTO_DELETE_TASKS.discard)


async def _debounced_auto_delete_sync() -> None:
    global _auto_delete_sync_dirty
    try:
        while _auto_delete_sync_dirty:
            await asyncio.sleep(_AUTO_DELETE_SYNC_DEBOUNCE)
            _auto_delete_sync_dirty = False
            await _write_archive_auto_delete_state(_auto_delete_bot)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Auto-delete state debounce failed (%s)", type(exc).__name__)


async def flush_auto_delete_state(bot=None) -> None:
    """هنگام خاموش شدن: هر به‌روزرسانی در انتظار را فوراً در پیام وضعیت آرشیو می‌نویسد."""
    global _auto_delete_sync_task, _auto_delete_sync_dirty
    task = _auto_delete_sync_task
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    _auto_delete_sync_task = None
    if _auto_delete_archive_id() is None:
        return
    _auto_delete_sync_dirty = False
    try:
        await asyncio.wait_for(_write_archive_auto_delete_state(bot or _auto_delete_bot), timeout=15)
        logger.info("Auto-delete state flushed to archive channel on shutdown (%d pending).", len(_AUTO_DELETE_PENDING))
    except Exception as exc:
        logger.warning("Auto-delete state flush on shutdown failed (%s)", type(exc).__name__)


def _load_local_auto_delete_state() -> list:
    import json
    try:
        path = _auto_delete_state_path()
        if not path.is_file():
            return []
        data = json.loads(path.read_text(encoding="utf-8") or "[]")
    except Exception as exc:
        logger.warning("Auto-delete local state restore skipped (%s)", type(exc).__name__)
        return []
    out = []
    for entry in data if isinstance(data, list) else []:
        try:
            out.append((int(entry[0]), int(entry[1]), float(entry[2])))
        except Exception:
            continue
    return out


async def restore_pending_auto_deletes(bot) -> int:
    """بعد از ری‌استارت/دیپلوی: حذف‌های در انتظار را از فایل محلی + پیام سنجاق‌شده آرشیو بازیابی می‌کند."""
    if AUTO_DELETE_SECONDS <= 0:
        return 0
    merged: dict = {}
    for chat_id, message_id, due in _load_local_auto_delete_state():
        key = (chat_id, message_id)
        merged[key] = min(due, merged[key]) if key in merged else due
    remote_available, remote_entries = await _read_archive_auto_delete_state(bot)
    for chat_id, message_id, due in remote_entries:
        key = (chat_id, message_id)
        merged[key] = min(due, merged[key]) if key in merged else due

    restored = 0
    overdue_tasks = []
    now = time.time()
    for (chat_id, message_id), due in sorted(merged.items(), key=lambda kv: kv[1]):
        if (chat_id, message_id) in _AUTO_DELETE_PENDING:
            continue
        task = _schedule_auto_delete(bot, chat_id, message_id, max(0.0, due - now), _due=due)
        if task is not None:
            restored += 1
            if due <= now:
                overdue_tasks.append(task)
    if overdue_tasks:
        # حذف‌های عقب‌افتاده فوراً انجام می‌شوند؛ بعد وضعیت تمیزشده ذخیره می‌شود.
        await asyncio.gather(*overdue_tasks, return_exceptions=True)
    logger.info(
        "Auto-delete restore completed: %d pending restored (%d overdue deleted now; archive state %s, %d remote entries).",
        restored, len(overdue_tasks), "available" if remote_available else "unavailable", len(remote_entries),
    )
    if remote_available:
        # وضعیت ادغام/تمیزشده را برگردان (debounce را هم لغو نمی‌کند؛ نوشتن مستقیم امن است).
        await _write_archive_auto_delete_state(bot)
        _start_auto_delete_late_reconcile(bot)
    return restored


# رندر هنگام دیپلوی کانتینر جدید را قبل از خاموش کردن کانتینر قبلی بالا می‌آورد؛
# پس بازیابی اولیه ممکن است قبل از flush خاموش‌شدن کانتینر قبلی انجام شود.
# چند بار دیگر پیام وضعیت را می‌خوانیم و فقط ورودی‌های جدید را زمان‌بندی می‌کنیم.
_AUTO_DELETE_LATE_RECONCILE_DELAYS = (8.0, 15.0, 30.0)
_auto_delete_late_reconcile_task = None


def _start_auto_delete_late_reconcile(bot) -> None:
    global _auto_delete_late_reconcile_task
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if _auto_delete_late_reconcile_task is not None and not _auto_delete_late_reconcile_task.done():
        return
    _auto_delete_late_reconcile_task = asyncio.create_task(_late_reconcile_auto_delete_state(bot))


async def _late_reconcile_auto_delete_state(bot) -> int:
    """ورودی‌هایی را که کانتینر قبلی هنگام خاموش شدن (بعد از بازیابی ما) نوشته، زمان‌بندی می‌کند."""
    added_total = 0
    try:
        for delay in _AUTO_DELETE_LATE_RECONCILE_DELAYS:
            await asyncio.sleep(delay)
            available, entries = await _read_archive_auto_delete_state(bot)
            if not available:
                continue
            now = time.time()
            added = 0
            overdue = []
            for chat_id, message_id, due in entries:
                if (chat_id, message_id) in _AUTO_DELETE_PENDING:
                    continue
                task = _schedule_auto_delete(bot, chat_id, message_id, max(0.0, due - now), _due=due)
                if task is not None:
                    added += 1
                    if due <= now:
                        overdue.append(task)
            if overdue:
                await asyncio.gather(*overdue, return_exceptions=True)
            if added:
                added_total += added
                logger.info("Auto-delete late reconcile: %d pending restored from archive state (old container flushed after startup).", added)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Auto-delete late reconcile failed (%s)", type(exc).__name__)
    return added_total


def _delivery_msg_id(sent) -> Optional[int]:
    """message_id پیام ارسال‌شده با Bot API (Message/MessageId) یا MTProto (Telethon .id)."""
    if isinstance(sent, (list, tuple)):
        sent = sent[0] if sent else None
    if sent is None:
        return None
    mid = getattr(sent, "message_id", None)
    if isinstance(mid, int):
        return mid
    mid = getattr(sent, "id", None)
    return mid if isinstance(mid, int) else None


def set_runtime_archive_channel(chat_id: int) -> None:
    global _runtime_archive_channel_id
    _runtime_archive_channel_id = int(chat_id)


def _is_archive_copy_ref(item) -> bool:
    archive_id = get_archive_channel_id()
    return bool(
        archive_id is not None and item and len(item) >= 3 and item[0] == "copy" and item[1] == archive_id
    )


async def _bot_is_channel_admin(context, chat_id: int) -> bool:
    try:
        bot_id = context.bot.id
    except Exception:
        bot_id = None
    if not bot_id:
        try:
            me = await context.bot.get_me()
            bot_id = me.id
        except Exception as exc:
            logger.warning("Archive bind: could not resolve bot id (%s)", type(exc).__name__)
            return False
    try:
        member = await context.bot.get_chat_member(chat_id=chat_id, user_id=bot_id)
    except Exception as exc:
        logger.info("Archive bind: getChatMember failed for chat %s (%s: %s)", chat_id, type(exc).__name__, str(exc)[:120])
        return False
    return getattr(member, "status", None) in {"administrator", "creator"}


def _is_required_channel_chat(chat) -> bool:
    if not required_channel or chat is None:
        return False
    rc = str(required_channel).strip()
    uname = (getattr(chat, "username", None) or "").lower()
    if rc.startswith("@"):
        return bool(uname) and uname == rc[1:].lower()
    return str(getattr(chat, "id", "")) == rc


def _archive_bound_text(title: str, chat_id: int) -> str:
    name = title or "بدون نام"
    return (
        "درود! ✅ کانال آرشیو خصوصی وصل شد.\n"
        f"کانال: {name}\n"
        f"آیدی عددی: {chat_id}\n\n"
        "از این به بعد فایل‌های بزرگ‌تر از ۴۹ مگابایت یک بار در این کانال ذخیره می‌شوند و "
        "درخواست‌های بعدی همان لینک در کمتر از یک ثانیه از همین کانال برای کاربر کپی می‌شود "
        "(بدون تگ فوروارد و بدون نام کانال).\n\n"
        "برای اینکه بعد از ری‌استارت یا دیپلوی هم وصل بماند، این آیدی را در تنظیمات Render "
        f"با نام ARCHIVE_CHANNEL_ID و مقدار {chat_id} ذخیره کن."
    )


async def _bind_archive_channel(context, chat_id: int, title: str) -> None:
    set_runtime_archive_channel(chat_id)
    logger.info("ARCHIVE_CHANNEL_BOUND: chat_id=%s title=%s", chat_id, title or "")
    try:
        await context.bot.send_message(chat_id=ADMIN_CHAT_ID, text=_archive_bound_text(title, chat_id))
    except TelegramError as exc:
        logger.warning("Archive bind: could not DM admin (%s)", type(exc).__name__)


async def handle_archive_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پست /setarchive داخل کانالی که ربات در آن ادمین است -> اتصال کانال آرشیو."""
    message = update.channel_post or update.effective_message
    if not message:
        return
    text = (message.text or message.caption or "").strip()
    if not _SETARCHIVE_RE.match(text):
        return
    chat = message.chat
    if not chat or getattr(chat, "type", None) != "channel":
        return
    if _is_required_channel_chat(chat):
        # کانال جوین اجباری (@RadoClub) هرگز آرشیو نمی‌شود و ربات در آن چیزی نمی‌فرستد/حذف نمی‌کند
        logger.info("Ignoring /setarchive in the required channel %s", chat.id)
        return
    if not await _bot_is_channel_admin(context, chat.id):
        logger.info("ARCHIVE_CHANNEL_REJECTED: bot is not admin of chat_id=%s title=%s", chat.id, chat.title or "")
        return
    await _bind_archive_channel(context, chat.id, chat.title or "")
    try:
        await message.delete()
    except Exception:
        pass


def _forwarded_channel_chat(message):
    """چت کانال مبدأ اگر پیام از یک کانال فوروارد شده باشد، وگرنه None."""
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        chat = getattr(origin, "chat", None)
        if chat is not None and (getattr(origin, "type", None) == "channel" or getattr(chat, "type", None) == "channel"):
            return chat
        return None
    # سازگاری با فیلد قدیمی forward_from_chat
    chat = getattr(message, "forward_from_chat", None)
    if chat is not None and getattr(chat, "type", None) == "channel":
        return chat
    return None


async def maybe_bind_archive_from_forward(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """اگر صاحب ربات پیامی از یک کانال را به ربات فوروارد کند، آن کانال (در صورت ادمین بودن ربات) آرشیو می‌شود."""
    message = update.effective_message
    if not message or getattr(update, "channel_post", None) is not None:
        return False
    user = update.effective_user
    chat_self = update.effective_chat
    sender_ids = {getattr(user, "id", None), getattr(chat_self, "id", None)}
    if ADMIN_CHAT_ID not in sender_ids:
        return False
    src = _forwarded_channel_chat(message)
    if src is None:
        return False
    if not await _bot_is_channel_admin(context, src.id):
        logger.info("ARCHIVE_CHANNEL_REJECTED: bot is not admin of chat_id=%s title=%s", src.id, getattr(src, "title", "") or "")
        try:
            await message.reply_text(
                f"⚠️ ربات در کانال «{getattr(src, 'title', '') or src.id}» ادمین نیست، پس کانال آرشیو وصل نشد.\n"
                "اول ربات را در آن کانال ادمین کن و دوباره یک پیام از کانال را فوروارد کن."
            )
        except TelegramError:
            pass
        return True
    await _bind_archive_channel(context, src.id, getattr(src, "title", "") or "")
    return True


def downloader_attribution_line(user) -> str:
    """خط شناسایی دانلودکننده فقط برای کانال خصوصی آرشیو.

    با یوزرنیم: «👤 @username | Full Name | ID: 123»
    بدون یوزرنیم: «👤 Full Name | ID: 123» یا «👤 ID: 123»
    """
    if user is None:
        return ""
    try:
        return _downloader_attribution_line(user)
    except Exception:
        return ""


def _downloader_attribution_line(user) -> str:
    def _s(value) -> str:
        return value.strip() if isinstance(value, str) else ""

    username = _s(getattr(user, "username", None)).lstrip("@")
    full_name = _s(getattr(user, "full_name", None))
    if not full_name:
        full_name = " ".join(
            x for x in (_s(getattr(user, "first_name", None)), _s(getattr(user, "last_name", None))) if x
        )
    uid = getattr(user, "id", None)
    if not isinstance(uid, int) or isinstance(uid, bool):
        uid = None
    parts = []
    if username:
        parts.append("@" + username)
    if full_name:
        parts.append(full_name)
    if uid is not None:
        parts.append(f"ID: {uid}")
    if not parts:
        return ""
    return "👤 " + " | ".join(parts)


def archive_caption_with_downloader(base_caption: str, user) -> str:
    """کپشن پست کانال آرشیو: کپشن تمیز ربات + خط دانلودکننده (حداکثر ۱۰۲۴ کاراکتر).

    این کپشن فقط در کانال خصوصی آرشیو استفاده می‌شود؛ هنگام تحویل به کاربر همیشه کپشن کاربر
    به‌صورت صریح جایگزین می‌شود تا اطلاعات دانلودکننده هرگز به کاربران نشان داده نشود.
    """
    base = base_caption or ""
    line = downloader_attribution_line(user)
    if not line:
        return base[:1024]
    combined = f"{base}\n\n{line}" if base else line
    if len(combined) <= 1024:
        return combined
    room = 1024 - len(line) - 2
    if room <= 0:
        return line[:1024]
    return f"{base[:room].rstrip()}\n\n{line}"


async def _archive_large_and_deliver(
    context, user_chat_id: int, file_path: Path, kind: str, caption: str, cache_key: tuple, url: str,
    user_caption: Optional[str] = None,
    source_extra: Optional[list] = None,
    audio_meta: Optional[tuple] = None,
) -> bool:
    """آپلود فایل بزرگ به کانال آرشیو و تحویل به کاربر با copyMessage.

    True اگر کاربر فایل را از طریق آرشیو گرفت. اگر آپلود آرشیو یا کپی شکست بخورد False
    برمی‌گرداند تا فراخواننده مستقیم برای کاربر آپلود کند.
    """
    archive_id = get_archive_channel_id()
    if archive_id is None:
        return False
    try:
        archived = await mtproto_uploader.send_large_file(
            chat_id=archive_id,
            file_path=file_path,
            kind=kind,
            caption=caption,
            parse_mode=None,
            title=(audio_meta[0] if audio_meta and audio_meta[0] else "@RadoSave_bot"),
            **({"performer": audio_meta[1]} if audio_meta and audio_meta[1] else {}),
        )
    except Exception as exc:
        logger.warning(
            "Archive upload failed for %s (%s: %s); falling back to direct upload to user.",
            url, type(exc).__name__, str(exc)[:200],
        )
        return False
    ref = _mtproto_copy_ref(archived, archive_id)
    if not ref:
        logger.warning("Archive upload for %s returned no message id; falling back to direct upload to user.", url)
        return False
    ref = ("copy", int(archive_id), int(ref[2]))
    file_id_cache_put(cache_key, [ref])
    logger.info("Stored large file in private archive channel %s (msg %s): %s", archive_id, ref[2], url)
    await resume.note_archived([{"m": int(ref[2]), "caption": user_caption if user_caption is not None else caption,
                                 **({"gallery_mp4": True} if kind == "video" else {})}], context.bot)
    resume.check_shutdown_before_delivery()
    try:
        copied = await context.bot.copy_message(
            chat_id=user_chat_id,
            from_chat_id=archive_id,
            message_id=ref[2],
            caption=user_caption if user_caption is not None else caption,
        )
        from app import subtitle_resend
        subtitle_resend.note_archive(user_chat_id, _delivery_msg_id(copied), archive_id, archive_mid=ref[2])
        subtitle_resend.note_large(copied)
        await resume.mark_delivered(context.bot)
        _schedule_auto_delete(context.bot, user_chat_id, _delivery_msg_id(copied))
        if source_extra:
            await _send_source_followups(context, user_chat_id, source_extra, [])
    except Exception as exc:
        logger.warning(
            "copy_message from archive failed for %s (%s: %s); falling back to direct upload to user.",
            url, type(exc).__name__, str(exc)[:200],
        )
        return False
    logger.info("Delivered large file to user via copy_message from archive: %s", url)
    return True


async def mirror_small_files_to_archive(context, user_chat_id: int, message_ids: list, archive_caption_text: Optional[str] = None) -> int:
    """کپی فایل‌های تازه‌ارسال‌شده (<= ۴۹ مگابایت) از چت کاربر به کانال آرشیو با copyMessage.

    بدون آپلود دوباره انجام می‌شود و رسانه و کپشن حفظ می‌شود. فقط بعد از ارسال یک دانلود تازه صدا زده
    می‌شود (نه روی پاسخ از کش)، تا کانال آرشیو با نسخه‌های تکراری پر نشود. هر خطای آرشیو فقط لاگ می‌شود
    و هرگز تحویل فایل به کاربر را خراب نمی‌کند. تعداد پیام‌های کپی‌شده را برمی‌گرداند.
    """
    archive_id = get_archive_channel_id()
    if archive_id is None or not message_ids or int(user_chat_id) == int(archive_id):
        return 0
    copied = 0
    first_mid = next((m for m in message_ids if isinstance(m, int)), None)
    for mid in message_ids:
        if not isinstance(mid, int):
            continue
        try:
            # کپشن تمیز آرشیو فقط روی اولین پیام (همان پیامی که کپشن دارد)؛ بقیه بدون تغییر کپی می‌شوند.
            if archive_caption_text is not None and copied == 0 and mid == first_mid:
                archived_copy = await context.bot.copy_message(
                    chat_id=archive_id,
                    from_chat_id=user_chat_id,
                    message_id=mid,
                    caption=archive_caption_text,
                )
            else:
                archived_copy = await context.bot.copy_message(
                    chat_id=archive_id,
                    from_chat_id=user_chat_id,
                    message_id=mid,
                )
            from app import subtitle_resend
            subtitle_resend.note_archive(user_chat_id, mid, archive_id, archived_copy)
            copied += 1
        except Exception as exc:
            logger.warning(
                "Archive mirror failed for message %s from chat %s (%s: %s); user delivery unaffected.",
                mid, user_chat_id, type(exc).__name__, str(exc)[:150],
            )
    if copied:
        logger.info("Mirrored %d newly downloaded file(s) to archive channel %s.", copied, archive_id)
    return copied


def _msg_id(msg) -> Optional[int]:
    mid = getattr(msg, "message_id", None)
    return mid if isinstance(mid, int) else None


_TG_RETRY_DELAYS = (0.5, 1.5)  # دو تلاش مجدد بعد از خطای شبکه‌ی گذرا


async def tg_retry(factory, what: str = "telegram call"):
    """فراخوانی تلگرام با ۲ تلاش مجدد (۰٫۵ و ۱٫۵ ثانیه) روی NetworkError/TimedOut گذرا
    (مثل httpx.ConnectError) تا لینک یا پاسخ کاربر به‌خاطر قطعی لحظه‌ای از دست نرود.
    factory باید یک تابع بدون آرگومان باشد که coroutine تازه برمی‌گرداند."""
    attempt = 0
    while True:
        try:
            return await factory()
        except (NetworkError, TimedOut) as exc:
            # در python-telegram-bot نسخه ۲۲، BadRequest زیرمجموعه‌ی NetworkError است؛
            # خطاهای منطقی مثل «Message is not modified» نباید دوباره تلاش شوند.
            if isinstance(exc, BadRequest):
                raise
            if attempt >= len(_TG_RETRY_DELAYS):
                logger.warning("%s failed after %d retries: %s: %s", what, attempt, type(exc).__name__, str(exc)[:150])
                raise
            delay = _TG_RETRY_DELAYS[attempt]
            attempt += 1
            logger.info("%s transient error (%s: %s); retry %d in %.1fs", what, type(exc).__name__, str(exc)[:100], attempt, delay)
            await asyncio.sleep(delay)


def platform_prompt_texts(lang: str, platform: str) -> tuple[str, Optional[str]]:
    """متن درخواست لینک بعد از انتخاب پلتفرم: (متن ساده، نسخه HTML با لوگوی custom emoji یا None).

    لوگوی custom emoji همان لوگوی دکمه همان پلتفرم در منو است (PLATFORM_CUSTOM_EMOJI) و جای ایموجی
    یونیکد اول متن (مثلاً 📌 پینترست) می‌نشیند. اگر تلگرام custom emoji را رد کند، متن ساده نمایش داده می‌شود.
    """
    if platform == "pinterest":
        plain = t(lang, "send_link_prompt_pinterest")
    else:
        plain = t(lang, "send_link_prompt", platform=t(lang, f"plat_{platform}"))
    emoji_id = PLATFORM_CUSTOM_EMOJI.get(platform)
    label = t(lang, f"plat_{platform}")
    if not emoji_id or " " not in label:
        return plain, None
    lead, name = label.split(" ", 1)
    if not plain.startswith(lead + " "):
        return plain, None
    rest = plain[len(lead):]
    alt = PLATFORM_CUSTOM_EMOJI_ALT.get(platform) or lead
    rich = f'<tg-emoji emoji-id="{html.escape(str(emoji_id), quote=True)}">{html.escape(alt)}</tg-emoji>' + html.escape(rest)
    return plain, rich


async def edit_platform_prompt(query, lang: str, platform: str, **kwargs) -> None:
    """نمایش «… انتخاب شد» با لوگوی custom emoji پلتفرم؛ در صورت رد شدن توسط تلگرام، متن ساده."""
    plain, rich = platform_prompt_texts(lang, platform)
    if rich is not None:
        try:
            await tg_retry(
                lambda: query.edit_message_text(rich, parse_mode="HTML", **kwargs), "edit_message_text"
            )
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.info("Platform prompt with custom emoji failed (%s); falling back to plain text", str(exc)[:150])
        except TelegramError as exc:
            logger.info("Platform prompt with custom emoji failed (%s); falling back to plain text", str(exc)[:150])
    await safe_edit_message_text(query, plain, **kwargs)


async def safe_edit_message_text(query, text: str, **kwargs) -> None:
    """edit_message_text که خطای بی‌خطر «Message is not modified» را نادیده می‌گیرد."""
    try:
        await tg_retry(lambda: query.edit_message_text(text, **kwargs), "edit_message_text")
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            logger.debug("Ignored BadRequest: message is not modified")
            return
        # اگر پیام قابل ویرایش نبود (مثلاً حذف شده یا پیام رسانه‌ای است)، پیام تازه فرستاده می‌شود
        logger.info("edit_message_text failed (%s); sending a new message instead", exc)
        msg = getattr(query, "message", None)
        if msg is not None:
            try:
                await msg.reply_text(text, **kwargs)
                return
            except TelegramError as exc2:
                logger.warning("Fallback reply_text failed: %s", exc2)
        raise


_EXPIRED_QUERY_MARKERS = ("query is too old", "query id is invalid", "response timeout expired")


_ANSWER_RETRY_DELAYS = (0.3, 0.7)  # دو تلاش کوتاه بعد از قطعی لحظه‌ای اتصال تلگرام


async def _safe_answer_query(query, *args, **kwargs) -> bool:
    """query.answer که خطای کلیک‌های منقضی‌شده (مثلاً کلیک هنگام خواب/بیدار شدن سرور رندر)
    را نادیده می‌گیرد تا handle_callback متوقف نشود و کار دکمه (ویرایش منو، دانلود و ...) انجام شود.
    قطعی لحظه‌ای شبکه (NetworkError/TimedOut، مثل httpx.ConnectError) دو بار کوتاه دوباره تلاش می‌شود؛
    اگر باز هم نشد فقط هشدار لاگ می‌شود و کار دکمه ادامه پیدا می‌کند.
    True اگر پاسخ با موفقیت ارسال شد."""
    attempt = 0
    while True:
        try:
            await query.answer(*args, **kwargs)
            return True
        except BadRequest as exc:
            # در python-telegram-bot نسخه ۲۲، BadRequest زیرمجموعه‌ی NetworkError است.
            msg = str(exc).lower()
            if any(marker in msg for marker in _EXPIRED_QUERY_MARKERS):
                logger.info("Ignored expired callback query answer: %s", exc)
                return False
            raise
        except (NetworkError, TimedOut) as exc:
            if attempt >= len(_ANSWER_RETRY_DELAYS):
                logger.warning(
                    "Callback answer failed after %d retries (%s: %s); continuing button action.",
                    attempt, type(exc).__name__, str(exc)[:150],
                )
                return False
            delay = _ANSWER_RETRY_DELAYS[attempt]
            attempt += 1
            logger.info(
                "Callback answer transient error (%s: %s); retry %d in %.1fs",
                type(exc).__name__, str(exc)[:100], attempt, delay,
            )
            await asyncio.sleep(delay)


def is_authorized(user_id: Optional[int]) -> bool:
    if not ALLOWED_USER_IDS:
        return True
    return user_id in ALLOWED_USER_IDS


def get_user_lang(user_id: Optional[int]) -> str:
    return lang_store.get(user_id, fallback=DEFAULT_LANG)


def extract_url(text: str) -> Optional[str]:
    uri = SPOTIFY_URI_SEARCH_RE.search(text or "")
    match = URL_REGEX.search(text or "")
    if uri and (not match or uri.start() < match.start()):
        return uri.group(0)
    if not match:
        return None
    return match.group(0).rstrip(".,)!?؟،»")


async def is_user_member(context: ContextTypes.DEFAULT_TYPE, user_id: int, channel: str) -> bool:
    """بررسی عضویت کاربر در کانال جوین اجباری."""
    try:
        member = await context.bot.get_chat_member(chat_id=channel, user_id=user_id)
    except TelegramError as exc:
        # مثلاً ربات هنوز ادمین کانال نیست یا کانال پیدا نشد؛ برای اینکه ربات از کار نیفته، اجازه می‌دیم.
        logger.warning(
            "Force-join check failed for channel %s (is @RadoSave_bot an admin of the channel?): %s. Allowing user through.",
            channel,
            exc,
        )
        return True
    if member.status in ("creator", "administrator", "member"):
        return True
    if member.status == "restricted" and getattr(member, "is_member", False):
        return True
    return False


async def must_join_channel(context: ContextTypes.DEFAULT_TYPE, user_id: Optional[int]) -> bool:
    if not required_channel or not user_id:
        return False
    return not await is_user_member(context, user_id, required_channel)


def _force_join_markup(lang: str):
    url = required_channel_url or (
        f"https://t.me/{required_channel[1:]}" if required_channel and required_channel.startswith("@") else None
    )
    if not url:
        return None
    return force_join_keyboard(lang, url)


async def send_force_join_prompt(message, lang: str) -> None:
    await message.reply_text(
        t(lang, "force_join_prompt", channel=required_channel or ""),
        reply_markup=_force_join_markup(lang),
    )


def language_selection_text() -> str:
    """پیام دوزبانه انتخاب زبان (فارسی بالا، انگلیسی پایین)."""
    return t("fa", "choose_lang")


async def show_platform_menu_message(message, lang: str) -> None:
    chat = getattr(message, "chat", None)
    uid = getattr(chat, "id", None) if getattr(chat, "type", None) == "private" else None
    await message.reply_text(t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, uid))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """گام ۱: انتخاب زبان — بدون جوین اجباری."""
    user_id = update.effective_user.id if update.effective_user else None
    clear_subtitle_mode(user_id)
    prefetch_manager.cancel_user(user_id)
    from app.support import clear_support_state
    clear_support_state(context)
    if not update.effective_message or not is_authorized(user_id):
        return
    await update.effective_message.reply_text(
        language_selection_text(),
        reply_markup=language_keyboard(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id if update.effective_user else None
    if not update.effective_message or not is_authorized(user_id):
        return

    lang = get_user_lang(user_id)
    await update.effective_message.reply_text(t(lang, "help"))


async def lang_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نمایش صفحه انتخاب زبان؛ بعد از انتخاب، منوی پلتفرم‌ها نشان داده می‌شود."""
    user_id = update.effective_user.id if update.effective_user else None
    if not update.effective_message or not is_authorized(user_id):
        return
    await update.effective_message.reply_text(
        language_selection_text(),
        reply_markup=language_keyboard(),
    )


def is_audio_only_url(url: str) -> bool:
    """سکوهای فقط‌صدا (ساندکلود و اسپاتیفای): منوی ویس / MP3 به‌جای ویدیو."""
    return is_soundcloud_url(url) or is_spotify_url(url)


def _audio_choice_text(lang: str, url: str) -> str:
    return t(lang, "choose_type_spotify" if is_spotify_url(url) else "choose_type_audio")


async def _prepare_spotify_link(message, url: str, lang: str) -> Optional[str]:
    """لینک اسپاتیفای را حل و نرمال می‌کند؛ اگر تک‌آهنگ نباشد پیام مؤدبانه می‌فرستد و None برمی‌گرداند."""
    try:
        return await asyncio.to_thread(prepare_spotify_url, url)
    except SpotifyUnsupportedError as exc:
        logger.info("Rejected non-track Spotify link (%s): %s", exc.kind, url)
        await tg_retry(lambda: message.reply_text(t(lang, "err_spotify_unsupported")))
    except Exception as exc:
        logger.info("Spotify link could not be prepared (%s): %s", type(exc).__name__, url)
        await tg_retry(lambda: message.reply_text(t(lang, "err_spotify_not_found")))
    return None


# کاربران منتظر ارسال لینک یا فایل در ابزار مستقل زیرنویس فارسی
_subtitle_mode_users: set[int] = set()
_subtitle_mode_target: dict[int, str] = {}
SUBTITLE_MODE_PROMPT_EN = """🎬 اضافه کردن زیرنویس انگلیسی به ویدیوی فارسی (ترجمه)
لینک ویدیو یا خود فایل ویدیو را بفرستید تا گفتار فارسی آن به انگلیسی ترجمه و زیرنویس شود.
"""

SUBTITLE_MODE_PROMPT = """🎬 اضافه کردن زیرنویس فارسی به ویدیو
لینک ویدیو یا خود فایل ویدیو را بفرستید تا برایش زیرنویس فارسی بسازم.

🎬 اضافه کردن زیرنویس فارسی به ویدیو
Send a video link or a video file and I'll add Persian subtitles."""


def in_subtitle_mode(user_id: Optional[int]) -> bool:
    return user_id is not None and user_id in _subtitle_mode_users


def clear_subtitle_mode(user_id: Optional[int]) -> None:
    if user_id is not None:
        _subtitle_mode_users.discard(user_id)
        _subtitle_mode_target.pop(user_id, None)
        from app import cover_handlers
        cover_handlers.clear_mode(user_id)
        from app import subtitle_edits
        subtitle_edits.clear_mode(user_id)


async def _subtitle_mode_reply(message, user_id: int, lang: str, prefix: str = "") -> None:
    text = (prefix + chr(10) * 2 if prefix else "") + SUBTITLE_MODE_PROMPT
    await tg_retry(lambda: message.reply_text(text, reply_markup=subtitle_mode_keyboard(lang)))


async def _start_subtitle_from_message(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, lang: str) -> None:
    message = update.effective_message
    user_id = update.effective_user.id
    # با پذیرش همین درخواست به حالت عادی برمی‌گردیم؛ لینک‌های بعدی دانلود معمولی هستند.
    target = _subtitle_mode_target.get(user_id, "fa")
    clear_subtitle_mode(user_id)
    prefetch_manager.cancel_user(user_id)
    status = await tg_retry(lambda: message.reply_text(
        t(lang, "downloading_subtitle"),
        reply_to_message_id=message.message_id,
    ))
    if status is None:
        raise RuntimeError("Could not send subtitle status message")
    await _gate_or_download(
        _MessageQuery(status, update.effective_user),
        context,
        user_id,
        lang,
        url,
        "subtitle",
        "en" if target == "en" else "fa",
    )

async def handle_direct_video_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """فایل ویدیوی مستقیم فقط در ابزار مستقل زیرنویس فارسی پردازش می‌شود."""
    message = update.effective_message
    if not message:
        return
    if getattr(update, "channel_post", None) is not None or getattr(update, "edited_channel_post", None) is not None or getattr(getattr(message, "chat", None), "type", None) == "channel":
        return
    user_id = update.effective_user.id if update.effective_user else None
    if not user_id or not in_subtitle_mode(user_id):
        return
    lang = get_user_lang(user_id)
    if not is_authorized(user_id) or not can_use_subtitles(user_id):
        clear_subtitle_mode(user_id)
        return
    video = getattr(message, "video", None) or getattr(message, "video_note", None) or getattr(message, "document", None)
    if not video:
        return
    from app import subtitle_edits
    subtitle_edits.clear(user_id)
    size = getattr(video, "file_size", None)
    if isinstance(size, int) and size > 20 * 1024 * 1024:
        # کاربر می‌تواند لینک یا فایل دیگری بفرستد.
        await _subtitle_mode_reply(message, user_id, lang, t(lang, "err_subtitle_too_big_direct"))
        return
    await _start_subtitle_from_message(update, context, f"tgvideo:{video.file_id}", lang)


async def handle_link_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """گام ۳: دریافت لینک (حتی بدون انتخاب پلتفرم) و نمایش منوی نوع/کیفیت — بدون جوین اجباری."""
    message = update.effective_message
    if not message or not message.text:
        return

    # پست‌های کانال (مثل @RadoClub): ربات هرگز در کانال چیزی نمی‌فرستد؛ فقط بررسی عضویت.
    if getattr(update, "channel_post", None) is not None or getattr(update, "edited_channel_post", None) is not None or getattr(getattr(message, "chat", None), "type", None) == "channel":
        return

    user_id = update.effective_user.id if update.effective_user else None
    lang = get_user_lang(user_id)
    if not is_authorized(user_id):
        await tg_retry(lambda: message.reply_text(t(lang, "unauthorized")))
        return

    if user_id and user_id in _awaiting_cookies:
        _awaiting_cookies.discard(user_id)
        await _save_user_cookies(message, user_id, lang, message.text)
        return

    from app.support import handle_support_message, is_awaiting_support
    if is_awaiting_support(context):
        # کاربر در حالت پشتیبانی است: متن (حتی لینک) به‌عنوان تیکت فرستاده می‌شود
        await handle_support_message(update, context)
        return

    first_line = message.text.splitlines()[0] if message.text else ""
    if looks_like_netscape_cookies(message.text) and not extract_url(first_line):
        await _save_user_cookies(message, user_id, lang, message.text)
        return

    url = extract_url(message.text)
    if user_id:
        from app import subtitle_edits
        if await subtitle_edits.handle_message(update, context, user_id, url):
            return
    if user_id:
        from app import cover_handlers
        if await cover_handlers.handle_message(update, context, user_id, url, lang):
            return

    if user_id and in_subtitle_mode(user_id):
        if not can_use_subtitles(user_id):
            clear_subtitle_mode(user_id)
            await tg_retry(lambda: message.reply_text(t(lang, "err_subtitle_admin_only")))
            return
        if not url:
            await _subtitle_mode_reply(message, user_id, lang, t(lang, "invalid_url"))
            return
        if not is_supported_platform_url(url):
            logger.info("Unsupported site link from user %s: %s", user_id, url[:120])
            await _subtitle_mode_reply(message, user_id, lang, t(lang, "unsupported_site"))
            return
        if is_audio_only_url(url):
            await _subtitle_mode_reply(message, user_id, lang, t(lang, "err_subtitle_audio_only"))
            return
        await _start_subtitle_from_message(update, context, url, lang)
        return

    if not url:
        await tg_retry(lambda: message.reply_text(t(lang, "invalid_url")))
        return

    if not is_supported_platform_url(url):
        logger.info("Unsupported site link from user %s: %s", user_id, url[:120])
        await tg_retry(lambda: message.reply_text(t(lang, "unsupported_site")))
        return

    from app import moderation
    if moderation.is_adult_url(url):
        logger.info("Adult/gore site refused for user %s", user_id)
        await tg_retry(lambda: message.reply_text(t(lang, "unsupported_site")))
        return
    if moderation.is_blocked_url(url):
        logger.info("Blocked URL refused for user %s", user_id)
        await tg_retry(lambda: message.reply_text("⛔️ این لینک به درخواست صاحب محتوا یا مدیر ربات مسدود شده و دانلود نمی‌شود."))
        return

    if is_spotify_url(url):
        prepared = await _prepare_spotify_link(message, url, lang)
        if not prepared:
            return
        url = prepared

    if user_id:
        prefetch_manager.cancel_user(user_id)

    from app.ig_story import is_instagram_story_url
    if is_instagram_story_url(url):
        # استوری اینستاگرام: مثل پینترست بدون منوی نوع فایل/کیفیت؛ مستقیم دانلود
        # (استوری عکس -> عکس، استوری ویدیو -> ویدیو، لینک بدون شناسه -> استوری‌های فعال به‌صورت آلبوم).
        status = await tg_retry(lambda: message.reply_text(
            t(lang, "story_starting"),
            reply_to_message_id=message.message_id,
        ))
        if status is None:
            status = message
        await _gate_or_download(
            _MessageQuery(status, update.effective_user),
            context,
            user_id or 0,
            lang,
            url,
            "video",
            "best",
        )
        return

    if is_pinterest_url(url):
        # پینترست: بدون منوی نوع فایل (ویدیو / ویس / MP3) و بدون منوی کیفیت؛ مستقیم دانلود
        # (عکس/آلبوم -> عکس اصلی، GIF -> ویدیوی MP4، ویدیو -> بهترین کیفیت MP4).
        # جوین اجباری مثل بقیه درست قبل از دانلود بررسی می‌شود.
        status = await tg_retry(lambda: message.reply_text(
            t(lang, "pinterest_starting"),
            reply_to_message_id=message.message_id,
        ))
        if status is None:
            status = message
        await _gate_or_download(
            _MessageQuery(status, update.effective_user),
            context,
            user_id or 0,
            lang,
            url,
            "video",
            "best",
        )
        return

    token = link_store.put(url=url, user_id=user_id or 0)
    if is_audio_only_url(url):
        await tg_retry(lambda: message.reply_text(
            _audio_choice_text(lang, url),
            reply_markup=audio_only_keyboard(token, lang, soundcloud=is_soundcloud_url(url)),
            reply_to_message_id=message.message_id,
        ))
        _schedule_prefetch(user_id, url, context)
        return
    await tg_retry(lambda: message.reply_text(
        t(lang, "choose_type"),
        reply_markup=media_type_keyboard(token, lang),
        reply_to_message_id=message.message_id,
    ))
    if is_youtube_url(url):
        from app.downloader import preload_youtube_qualities
        preload_youtube_qualities(url)
    _schedule_prefetch(user_id, url, context)


class _MessageQuery:
    """پیام معمولی ربات را مثل callback query قابل ویرایش می‌کند تا جریان دانلود مستقیم (بدون دکمه) ممکن شود."""

    def __init__(self, message, from_user) -> None:
        self.message = message
        self.from_user = from_user

    async def edit_message_text(self, text: str, **kwargs):
        return await self.message.edit_text(text, **kwargs)

    async def answer(self, *args, **kwargs):
        return True


async def _gate_or_download(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    lang: str,
    url: str,
    media_type: str,
    quality: str,
) -> None:
    """گام ۴: جوین اجباری درست قبل از دانلود. اگر عضو نیست، دانلود در انتظار ذخیره می‌شود."""
    if await must_join_channel(context, user_id):
        msg = query.message
        flow_store.set_pending(
            user_id,
            PendingDownload(
                url=url,
                media_type=media_type,
                quality=quality,
                user_id=user_id,
                chat_id=getattr(msg, "chat_id", None),
                message_id=getattr(msg, "message_id", None),
            ),
        )
        await safe_edit_message_text(
            query,
            t(lang, "force_join_prompt", channel=required_channel or ""),
            reply_markup=_force_join_markup(lang),
        )
        return
    await _process_download(
        query=query,
        context=context,
        url=url,
        media_type=media_type,
        quality=quality,
        lang=lang,
    )



def _default_youtube_heights() -> list:
    from app.downloader import YT_DEFAULT_HEIGHTS
    return list(YT_DEFAULT_HEIGHTS)


async def _quality_markup(token: str, lang: str, url: str):
    """منوی کیفیت: برای یوتیوب کیفیت‌های واقعی همان ویدیو، برای بقیه فقط کیفیت اصلی و ۳۶۰."""
    if not is_youtube_url(url):
        return video_quality_keyboard(token, lang)
    try:
        info = await asyncio.wait_for(asyncio.to_thread(youtube_available_qualities, url), timeout=5.0)
        available = list(info.get("heights") or [])
        heights = [h for h in available if h in (240, 360, 480, 720, 1080)]
        sizes = info.get("sizes") or {}
        limit = effective_max_bytes()
        kept = [h for h in heights if not (sizes.get(h) and sizes.get(h) > limit)]
        if not kept:
            kept = heights if available else list(_default_youtube_heights())
    except Exception as exc:
        logger.info("YouTube quality menu lookup failed (%s); showing default", type(exc).__name__)
        kept = list(_default_youtube_heights())
    return youtube_quality_keyboard(token, lang, kept)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    user_id = update.effective_user.id if update.effective_user else 0
    lang = get_user_lang(user_id)
    if not is_authorized(user_id):
        await _safe_answer_query(query, t(lang, "unauthorized_alert"), show_alert=True)
        return

    parts = query.data.split(":")
    action = parts[0]

    if action == "subpick":
        from app import subtitle_picker
        await subtitle_picker.handle_callback(update, context, user_id)
        return

    if action == "subrs":
        from app import subtitle_resend
        await subtitle_resend.handle_callback(update, context, user_id)
        return

    if action == "subedit":
        from app import subtitle_edits
        await subtitle_edits.handle_callback(update, context, user_id, lang)
        return

    if action == "cover":
        from app import cover_handlers
        await cover_handlers.handle_callback(update, context, user_id, lang)
        return

    if action == "submode":
        sub_act = parts[1] if len(parts) == 2 else ""
        if sub_act in {"open", "open_en"}:
            if not user_id or not can_use_subtitles(user_id):
                clear_subtitle_mode(user_id)
                await _safe_answer_query(query, t(lang, "err_subtitle_admin_only"), show_alert=True)
                return
            _awaiting_cookies.discard(user_id)
            clear_subtitle_mode(user_id)
            from app.support import clear_support_state
            clear_support_state(context)
            prefetch_manager.cancel_user(user_id)
            _subtitle_mode_users.add(user_id)
            _subtitle_mode_target[user_id] = "en" if sub_act == "open_en" else "fa"
            await _safe_answer_query(query)
            prompt = SUBTITLE_MODE_PROMPT_EN if sub_act == "open_en" else SUBTITLE_MODE_PROMPT
            await safe_edit_message_text(query, prompt, reply_markup=subtitle_mode_keyboard(lang))
            return
        if sub_act in {"back", "cancel"}:
            clear_subtitle_mode(user_id)
            pending = flow_store.get_pending(user_id) if user_id else None
            if pending is not None and pending.media_type == "subtitle":
                flow_store.pop_pending(user_id)
            if sub_act == "cancel":
                await _safe_answer_query(query, t(lang, "cancelled_alert"))
            else:
                await _safe_answer_query(query)
            await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
            return
        await _safe_answer_query(query, t(lang, "invalid_option"))
        return

    # خروج از ابزار زیرنویس هنگام رفتن به بخش دیگر منو
    if action in {"lang", "menu", "support", "plat", "nav", "cancel", "back", "type", "dl"}:
        clear_subtitle_mode(user_id)

    # گام ۵: بررسی عضویت -> اگر عضو شده و دانلود در انتظار دارد، خودکار دانلود و ارسال
    if query.data == "check_join":
        if await must_join_channel(context, user_id):
            await _safe_answer_query(query,
                t(lang, "force_join_not_yet", channel=required_channel or ""),
                show_alert=True,
            )
            return
        pending = flow_store.pop_pending(user_id)
        if pending is None:
            await _safe_answer_query(query, "✅")
            await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
            return
        await _safe_answer_query(query, t(lang, "pending_starting"))
        media_type, quality = pending.media_type, pending.quality
        if media_type == "video" and is_audio_only_url(pending.url):
            media_type, quality = "audio", "audio"
        await _process_download(
            query=query,
            context=context,
            url=pending.url,
            media_type=media_type,
            quality=quality,
            lang=lang,
        )
        return

    # گام ۱ -> گام ۲: انتخاب زبان، ذخیره، و نمایش منوی پلتفرم‌ها
    if action == "lang" and len(parts) == 2 and parts[1] in SUPPORTED_LANGS:
        new_lang = parts[1]
        lang_store.set(user_id, new_lang)
        await _safe_answer_query(query, "✅")
        await safe_edit_message_text(query, t(new_lang, "platform_menu"), reply_markup=platform_keyboard(new_lang, user_id))
        return

    if action == "menu" and len(parts) == 2:
        if parts[1] == "lang":
            await _safe_answer_query(query)
            # انتخاب زبان از داخل منوی پلتفرم‌ها باز شده: دکمه بازگشت به منوی پلتفرم‌ها دارد
            await safe_edit_message_text(
                query, language_selection_text(), reply_markup=language_keyboard(back_lang=lang)
            )
            return
        if parts[1] == "platforms":
            if user_id:
                _awaiting_cookies.discard(user_id)
                prefetch_manager.cancel_user(user_id)
            from app.support import clear_support_state
            clear_support_state(context)
            await _safe_answer_query(query)
            await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
            return

    # پشتیبانی: باز کردن صفحه پشتیبانی یا بازگشت/لغو از آن
    if action == "support" and len(parts) == 2:
        from app.support import support_cancel_callback, support_open_callback
        if parts[1] == "open":
            await support_open_callback(query, context, user_id, lang)
            return
        if parts[1] == "cancel":
            await support_cancel_callback(query, context, user_id, lang)
            return

    # گام ۲ -> گام ۳: انتخاب پلتفرم و درخواست لینک
    if action == "plat" and len(parts) == 2:
        platform = parts[1]
        from app.storage import PLATFORMS
        if platform not in PLATFORMS:
            await _safe_answer_query(query, t(lang, "invalid_option"))
            return
        if user_id:
            flow_store.set_platform(user_id, platform)
        await _safe_answer_query(query)
        await edit_platform_prompt(query, lang, platform, reply_markup=link_prompt_keyboard(lang))
        return

    # دکمه‌های «🔙 بازگشت»
    if action == "nav" and len(parts) >= 2:
        if parts[1] == "menu":
            # بازگشت از منوی انتخاب نوع فایل (ویدیو / ویس / MP3) به منوی اصلی پلتفرم‌ها
            from app.support import clear_support_state
            clear_support_state(context)
            if len(parts) == 3:
                item = link_store.get(parts[2])
                if item and item.user_id != user_id:
                    await _safe_answer_query(query, t(lang, "not_your_button"), show_alert=True)
                    return
                link_store.pop(parts[2])
            prefetch_manager.cancel_user(user_id)
            await _safe_answer_query(query)
            await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
            return
        if parts[1] == "joinback":
            # بازگشت از صفحه جوین اجباری به منوی قبلی (کیفیت یا نوع فایل) یا منوی اصلی
            await _safe_answer_query(query)
            pending = flow_store.pop_pending(user_id) if user_id else None
            if pending is None or (pending.user_id and pending.user_id != user_id):
                await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
                return
            if pending.media_type in {"cover", "cover_ai", "cover_design"}:
                clear_subtitle_mode(user_id)
                await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
                return
            if pending.media_type == "subtitle":
                # بازگشت / لغو از ابزار زیرنویس -> منوی اصلی و حالت عادی
                clear_subtitle_mode(user_id)
                await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
                return
            token = link_store.put(url=pending.url, user_id=user_id or 0)
            if is_pinterest_url(pending.url):
                # پینترست منوی نوع/کیفیت ندارد: بازگشت به منوی اصلی پلتفرم‌ها
                await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
            elif is_audio_only_url(pending.url):
                await safe_edit_message_text(
                    query, t(lang, "choose_type_spotify" if is_spotify_url(pending.url) else "choose_type_audio"), reply_markup=audio_only_keyboard(token, lang, soundcloud=is_soundcloud_url(pending.url))
                )
            elif pending.media_type == "video":
                # صفحه قبلی: انتخاب کیفیت ویدیو
                await safe_edit_message_text(
                    query, t(lang, "choose_quality"), reply_markup=await _quality_markup(token, lang, pending.url)
                )
            else:
                # صفحه قبلی: انتخاب نوع فایل
                await safe_edit_message_text(
                    query, t(lang, "choose_type"), reply_markup=media_type_keyboard(token, lang)
                )
            return

    if action == "cancel" and len(parts) == 2:
        token = parts[1]
        item = link_store.get(token)
        if item and item.user_id != user_id:
            await _safe_answer_query(query, t(lang, "not_your_button"), show_alert=True)
            return
        link_store.pop(token)
        prefetch_manager.cancel_user(user_id)
        await _safe_answer_query(query, t(lang, "cancelled_alert"))
        await safe_edit_message_text(query, t(lang, "cancelled_msg"))
        return

    if action == "back" and len(parts) == 2:
        token = parts[1]
        item = link_store.get(token)
        if not item:
            await _safe_answer_query(query, t(lang, "expired_alert"), show_alert=True)
            await safe_edit_message_text(query, t(lang, "expired_msg"))
            return
        if item.user_id != user_id:
            await _safe_answer_query(query, t(lang, "not_your_button"), show_alert=True)
            return
        await _safe_answer_query(query)
        if is_audio_only_url(item.url):
            await safe_edit_message_text(query,
                _audio_choice_text(lang, item.url),
                reply_markup=audio_only_keyboard(token, lang, soundcloud=is_soundcloud_url(item.url)),
            )
            return
        await safe_edit_message_text(query,
            t(lang, "choose_type"),
            reply_markup=media_type_keyboard(token, lang),
        )
        return

    if action == "type" and len(parts) == 3:
        media_type, token = parts[1], parts[2]
        if media_type not in {"video", "audio", "voice"}:
            await _safe_answer_query(query, t(lang, "invalid_option"))
            return
        item = link_store.get(token)
        if not item:
            await _safe_answer_query(query, t(lang, "expired_alert"), show_alert=True)
            await safe_edit_message_text(query, t(lang, "expired_msg"))
            return
        if item.user_id != user_id:
            await _safe_answer_query(query, t(lang, "not_your_button"), show_alert=True)
            return

        if media_type == "video" and is_audio_only_url(item.url):
            # ساندکلود ویدیو ندارد: به‌جای منوی کیفیت، فایل MP3 فرستاده می‌شود
            link_store.pop(token)
            await _safe_answer_query(query, t(lang, "starting_audio"))
            await _gate_or_download(query, context, user_id, lang, item.url, "audio", "audio")
            return

        if media_type == "video":
            # فقط منوی کیفیت؛ جوین اجباری بعد از انتخاب کیفیت بررسی می‌شود
            await _safe_answer_query(query)
            await safe_edit_message_text(query,
                t(lang, "choose_quality"),
                reply_markup=await _quality_markup(token, lang, item.url),
            )
            return

        if media_type in {"voice", "audio"}:
            link_store.pop(token)
            await _safe_answer_query(query, t(lang, "starting_audio"))
            await _gate_or_download(query, context, user_id, lang, item.url, media_type, "audio")
            return

    if action == "dl" and len(parts) == 4:
        _, media_type, quality, token = parts
        # داده دکمه قابل دستکاری است: فقط نوع/کیفیت‌های شناخته‌شده پذیرفته می‌شوند
        if media_type not in {"video", "audio", "voice"} or not re.fullmatch(r"[A-Za-z0-9]{1,8}", quality or ""):
            await _safe_answer_query(query, t(lang, "invalid_option"))
            return
        item = link_store.pop(token)
        if not item:
            await _safe_answer_query(query, t(lang, "expired_alert"), show_alert=True)
            await safe_edit_message_text(query, t(lang, "expired_msg"))
            return
        if item.user_id != user_id:
            link_store._items[token] = item
            await _safe_answer_query(query, t(lang, "not_your_button"), show_alert=True)
            return

        if media_type == "video":
            quality = normalize_video_quality(quality, youtube=is_youtube_url(item.url))
        await _safe_answer_query(query, t(lang, "starting_download"))
        if media_type == "video" and is_audio_only_url(item.url):
            media_type, quality = "audio", "audio"
        await _gate_or_download(query, context, user_id, lang, item.url, media_type, quality)
        return

    await _safe_answer_query(query, t(lang, "invalid_option"))




TELEGRAM_PHOTO_MAX_BYTES = 10 * 1024 * 1024  # سقف ارسال عکس در Bot API


async def _send_photo_items(context, chat_id: int, items: list, caption: str, sent_ids: Optional[list] = None) -> list:
    """ارسال یک عکس یا آلبوم (عکس/ویدیو). کپشن تبلیغاتی فقط روی اولین مورد.

    اگر sent_ids داده شود، message_id پیام‌های ارسال‌شده (برای کپی به کانال آرشیو) به آن اضافه می‌شود.
    """
    def _note(m) -> None:
        if sent_ids is not None and _msg_id(m) is not None:
            sent_ids.append(_msg_id(m))
    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
    refs: list = []

    if len(items) == 1:
        item = items[0]
        if item.kind == "video":
            prepared = await gallery_video.prepare_async(item.path)
            video_path = prepared.path if prepared else item.path
            kwargs = prepared.telegram_kwargs() if prepared else {}
            size = video_path.stat().st_size
            if size > BOT_API_MAX_BYTES and is_mtproto_enabled() and size <= effective_max_bytes():
                mt_sent = await mtproto_uploader.send_large_file(
                    chat_id=chat_id, file_path=video_path, kind="video", caption=caption, parse_mode=None)
                _note_mt = _delivery_msg_id(mt_sent)
                if sent_ids is not None and _note_mt is not None:
                    sent_ids.append(_note_mt)
                ref = _mtproto_copy_ref(mt_sent, chat_id)
                return [ref] if ref else []
            with video_path.open("rb") as f:
                sent = await context.bot.send_video(
                    chat_id=chat_id, video=f, caption=caption,
                    **({"supports_streaming": True} | kwargs),
                    read_timeout=180, write_timeout=180)
        else:
            with item.path.open("rb") as f:
                if item.path.stat().st_size > TELEGRAM_PHOTO_MAX_BYTES:
                    sent = await context.bot.send_document(chat_id=chat_id, document=f, caption=caption, read_timeout=180, write_timeout=180)
                else:
                    sent = await context.bot.send_photo(chat_id=chat_id, photo=f, caption=caption, read_timeout=180, write_timeout=180)
        _note(sent)
        ref = _remember_large_photo(sent) if item.kind != "video" else _sent_file_ref(sent)
        return [ref] if ref else []

    for start in range(0, len(items), 10):
        chunk = items[start:start + 10]
        handles = []
        try:
            media = []
            prepared_chunk = {}
            for idx, item in enumerate(chunk):
                if item.kind == "video":
                    prepared_chunk[idx] = await gallery_video.prepare_async(item.path)
            for idx, item in enumerate(chunk):
                prepared = prepared_chunk.get(idx)
                media_path = prepared.path if prepared else item.path
                fh = media_path.open("rb")
                handles.append(fh)
                cap = caption if (start == 0 and idx == 0) else None
                if item.kind == "video":
                    kwargs = prepared.telegram_kwargs() if prepared else {}
                    media.append(InputMediaVideo(media=fh, caption=cap, **({"supports_streaming": True} | kwargs)))
                elif item.path.stat().st_size > TELEGRAM_PHOTO_MAX_BYTES:
                    # عکس خیلی بزرگ: جدا به‌صورت فایل فرستاده می‌شود
                    media.append(None)
                else:
                    media.append(InputMediaPhoto(media=fh, caption=cap))
            group = [m for m in media if m is not None]
            if len(group) == 1 and len(chunk) == 1:
                pass
            if group:
                if len(group) == 1:
                    only = group[0]
                    if isinstance(only, InputMediaVideo):
                        video_kwargs = {"supports_streaming": True}
                        for idx, prepared in prepared_chunk.items():
                            if prepared is not None:
                                video_kwargs = prepared.telegram_kwargs()
                                break
                        sent = await context.bot.send_video(chat_id=chat_id, video=only.media, caption=only.caption, **video_kwargs, read_timeout=180, write_timeout=180)
                        _note(sent)
                        refs.append(_sent_file_ref(sent))
                    else:
                        sent = await context.bot.send_photo(chat_id=chat_id, photo=only.media, caption=only.caption, read_timeout=180, write_timeout=180)
                        _note(sent)
                        refs.append(_sent_file_ref(sent))
                else:
                    sent_group = await context.bot.send_media_group(chat_id=chat_id, media=group, read_timeout=180, write_timeout=180, connect_timeout=60)
                    for m in (sent_group or []):
                        _note(m)
                    refs.extend(_sent_file_ref(m) for m in (sent_group or []))
            for idx, m in enumerate(media):
                if m is None:
                    with chunk[idx].path.open("rb") as df:
                        sent = await context.bot.send_document(
                            chat_id=chat_id, document=df,
                            caption=caption if (start == 0 and idx == 0 and not group) else None,
                            read_timeout=180, write_timeout=180,
                        )
                        _note(sent)
                        refs.append(_remember_large_photo(sent))
        finally:
            for fh in handles:
                fh.close()
    return [r for r in refs if r]


def _mtproto_kind(media_type: str, file_path: Path) -> str:
    """نوع ارسال MTProto، هم‌راستا با شاخه‌های ارسال Bot API."""
    suffix = file_path.suffix.lower()
    if media_type in {"video", "subtitle"} and suffix in VIDEO_EXTS:
        return "video"
    if (media_type in {"video", "subtitle"} and suffix not in gallery_video.AUDIO_EXTS
            and suffix not in IMAGE_EXTS and gallery_video.is_video(file_path)):
        return "video"
    if media_type == "voice":
        return "voice"
    if media_type == "audio":
        return "audio"
    if media_type == "video" and suffix in {".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav"}:
        return "audio"
    return "document"



def _quality_label(lang: str, quality: str, url: str = "") -> str:
    """برچسب کیفیت برای پیام «در حال دانلود». کیفیت‌های واقعی یوتیوب با عدد خودشان نمایش داده می‌شوند."""
    q = (quality or "").strip().lower()
    if url and is_youtube_url(url) and q.isdigit() and q not in {"360"}:
        return f"{q}p"
    return t(lang, f"q_label_{quality}")


def _downloading_status_text(lang: str, media_type: str, quality: str, url: str = "") -> str:
    if media_type in {"cover", "cover_ai", "cover_design"}:
        from app import cover_handlers
        return cover_handlers._status(media_type)
    if media_type == "subtitle":
        return t(lang, "downloading_subtitle")
    if media_type == "video":
        return t(lang, "downloading_video", quality=_quality_label(lang, quality, url))
    if media_type == "voice":
        return t(lang, "downloading_voice")
    if url and is_soundcloud_url(url):
        return t(lang, "downloading_audio_soundcloud")
    return t(lang, "downloading_audio")


async def _queue_acquire_turn(query, context, lang: str, url: str, cache_key: tuple, cobalt_override: Optional[bool] = None):
    """Join the global FIFO download queue (all platforms) for an uncached request.

    Returns (ticket, served):
    - (ticket, False): this request holds the slot; caller must call ticket.release(...) when done.
    - (None, True): finished already — either a duplicate request served from the cache after the
      identical in-flight request completed, or the queue was full (polite message shown).
    - (None, False): duplicate whose leader failed / left no cache entry; caller downloads normally.
    """
    chat_id = query.message.chat_id

    async def on_queued(position: int) -> None:
        await safe_edit_message_text(query, t(lang, "queued", position=position))

    async def on_start() -> None:
        await safe_edit_message_text(query, _downloading_status_text(lang, cache_key[1], cache_key[2], url))

    async def on_duplicate() -> None:
        await safe_edit_message_text(query, t(lang, "queue_duplicate"))

    cobalt = is_cobalt_backed_url(url) if cobalt_override is None else bool(cobalt_override)
    for _attempt in range(3):
        try:
            ticket = await download_queue.acquire(
                cache_key,
                cobalt=cobalt,
                on_queued=on_queued,
                on_start=on_start,
                on_duplicate=on_duplicate,
            )
        except QueueFullError:
            logger.info("Download queue full; polite rejection for %s", url)
            await safe_edit_message_text(query, t(lang, "queue_full"))
            return None, True
        if not ticket.follower:
            try:
                await ticket.wait_turn()
            except BaseException:
                ticket.release(False)
                raise
            return ticket, False

        # Duplicate of a request already running/queued: wait for it, then serve from the cache.
        leader_ok = await ticket.wait_leader()
        cached = _delivery_cache_get(cache_key)
        if cache_key[1] == "subtitle":
            # Each subtitle user needs their own editable source state.
            cached = None
        if cached:
            try:
                cap, extra = _plan_delivery_caption(lang, source_caption_cache_get(cache_key), cache_key[1])
                sent_ids = await _send_cached(context, chat_id, cached, cap, media_type=cache_key[1])
                await _send_source_followups(context, chat_id, extra, sent_ids)
                _schedule_auto_delete_many(context.bot, chat_id, sent_ids)
                logger.info("Queue: duplicate request served from cache after in-flight download: %s", url)
                try:
                    await query.message.delete()
                except TelegramError:
                    pass
                return None, True
            except TelegramError as exc:
                logger.info("Queue: cached duplicate delivery failed for %s (%s)", url, str(exc)[:150])
                _delivery_cache_drop(cache_key)
        logger.info("Queue: duplicate leader finished (ok=%s) without usable cache for %s; downloading", leader_ok, url)
        break
    # Fall back to doing the download ourselves, still one at a time through the queue.
    try:
        ticket = await download_queue.acquire(cache_key, cobalt=cobalt, on_queued=on_queued, on_start=on_start, dedupe=False)
    except QueueFullError:
        logger.info("Download queue full; polite rejection for %s", url)
        await safe_edit_message_text(query, t(lang, "queue_full"))
        return None, True
    try:
        await ticket.wait_turn()
    except BaseException:
        ticket.release(False)
        raise
    return ticket, False

# ---------- محدودیت دانلود هر کاربر ----------
_active_user_downloads: set = set()
_user_slot_meta: dict = {}
# A slot whose owning task has finished, or that has been held longer than this, is stale.
USER_SLOT_MAX_AGE = 60 * 60


def _slot_is_stale(user_id) -> bool:
    info = _user_slot_meta.get(user_id)
    if not isinstance(info, dict):
        # Present in the set without metadata (for example restored by a test): treat as live.
        return False
    task = info.get("task")
    if task is not None and task.done():
        return True
    started = info.get("at")
    if isinstance(started, (int, float)) and (time.monotonic() - started) > USER_SLOT_MAX_AGE:
        return True
    return False


def _begin_user_download(user_id) -> bool:
    """True اگر اسلات گرفته شد؛ False اگر این کاربر همین حالا دانلودی در صف یا در حال انجام دارد."""
    if not user_id:
        return True
    if user_id in _active_user_downloads:
        if _slot_is_stale(user_id):
            logger.warning("Per-user slot for user %s was stale; releasing it.", user_id)
            _end_user_download(user_id)
        else:
            return False
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    _active_user_downloads.add(user_id)
    _user_slot_meta[user_id] = {"at": time.monotonic(), "task": task}
    return True


def _end_user_download(user_id) -> None:
    if user_id:
        _active_user_downloads.discard(user_id)
        _user_slot_meta.pop(user_id, None)


async def _tell_user_download_busy(query, lang: str) -> None:
    text = t(lang, "download_busy_user")
    if isinstance(query, _MessageQuery):
        # دانلود مستقیم (استوری اینستاگرام / پینترست): پیام وضعیت به متن انتظار تغییر می‌کند.
        await safe_edit_message_text(query, text)
        return
    # دکمه‌ها: هشدار روی صفحه تا پیام دانلود در حال انجام دست نخورد.
    try:
        await _safe_answer_query(query, text, show_alert=True)
    except TelegramError as exc:
        logger.info("Per-user limit alert failed (%s)", str(exc)[:120])


def _schedule_prefetch(user_id: Optional[int], url: str, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start a silent background prefetch of the original file (never blocks the menu)."""
    if not user_id or not is_prefetchable_url(url):
        return
    try:
        prefetch_manager.schedule(
            user_id=user_id,
            url=url,
            norm_url=_normalize_cache_url(url),
            audio_only=is_audio_only_url(url),
            check_must_join=lambda: must_join_channel(context, user_id),
            is_user_busy=lambda uid: uid in _active_user_downloads,
            is_cached=lambda u, mt, q: _delivery_cache_get(_cache_key(u, mt, q)) is not None,
            download_queue=download_queue,
            download_semaphore=download_semaphore,
            download_video_fn=download_video,
            download_audio_fn=download_audio,
        )
    except Exception as exc:
        logger.debug("Prefetch schedule skipped (%s): %s", type(exc).__name__, str(exc)[:120])


def _prefetch_too_large_for(quality: str, short) -> bool:
    """پیش‌دانلود کیفیت اصلی است؛ اگر کیفیت پایین‌تری خواسته شده و فایل اصلی از آن بزرگ‌تر است استفاده نشود."""
    q = (quality or "").strip().lower()
    if q.endswith("p") and q[:-1].isdigit():
        q = q[:-1]
    if q == "best" or not q.isdigit():
        return normalize_video_quality(quality) == "360" and (short is None or short > 360)
    cap = int(q)
    if q == "480" and normalize_video_quality(quality) == "360":
        cap = 360
    return short is None or short > cap


def _short_side(meta: dict):
    """ضلع کوتاه ویدیو (min(width, height)) یا None اگر ابعاد معلوم نباشد."""
    w, h = meta.get("width"), meta.get("height")
    dims = [int(v) for v in (w, h) if isinstance(v, (int, float)) and v]
    return min(dims) if dims else None


async def _materialize_prefetch_output(entry, tmp_dir: Path, media_type: str, quality: str) -> Optional[dict]:
    """Turn a completed prefetch into the exact payload _process_download_inner expects, or None to fall back."""
    try:
        if media_type == "video":
            if entry.audio_only or entry.result is None or not entry.result.items:
                return None
            if quality != "best":
                items = entry.result.items
                if len(items) == 1 and items[0].kind == "video":
                    meta = await asyncio.to_thread(probe_media, items[0].path)
                    short = _short_side(meta)
                    if _prefetch_too_large_for(quality, short):
                        return None
            return {"result": entry.result}

        # media_type is "audio" or "voice"
        if entry.audio_only:
            if not entry.audio_result:
                return None
            src_path, title = entry.audio_result
            if not src_path.is_file():
                return None
            if media_type == "audio":
                return {"audio_result": (src_path, title)}
            voice_path = await asyncio.to_thread(_convert_audio, src_path, tmp_dir, True)
            if not voice_path.is_file() or voice_path.stat().st_size == 0:
                return None
            return {"audio_result": (voice_path, title)}

        # Audio/voice extracted from a prefetched video
        if entry.result is None or not entry.result.items:
            return None
        items = entry.result.items
        if len(items) != 1 or items[0].kind != "video":
            return None
        src_path = items[0].path
        if not src_path.is_file():
            return None
        has_audio = await asyncio.to_thread(_media_ok, src_path, False)
        if not has_audio:
            return None
        out_path = await asyncio.to_thread(_convert_audio, src_path, tmp_dir, media_type == "voice")
        if not out_path.is_file() or out_path.stat().st_size == 0:
            return None
        return {"audio_result": (out_path, entry.result.title)}
    except Exception as exc:
        logger.info("Prefetch materialization failed (%s); falling back to normal download", type(exc).__name__)
        return None


async def _try_use_prefetch(
    *,
    query,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: Optional[int],
    url: str,
    media_type: str,
    quality: str,
    lang: str,
    cache_key: tuple,
    queue_wait_started: float,
) -> Optional[dict]:
    """Reuse or adopt the user's background prefetch when it matches their choice.

    Returns:
    - None: fall through to the normal queue + download path.
    - {"queue_served": True}: already handled by the queue (duplicate/full).
    - dict with tmp_dir, queue_ticket, job, monitor, and result/audio_result: ready to deliver.
    """
    entry = prefetch_manager.pop_for_user(user_id)
    if entry is None:
        await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
        return None

    if entry.norm_url != _normalize_cache_url(url):
        await prefetch_manager.cancel_entry_and_wait(entry)
        await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
        return None

    # Case 1: Prefetch hasn't even started downloading yet, or already failed/cancelled.
    if entry.state in {"checking", "failed", "cancelled"}:
        await prefetch_manager.cancel_entry_and_wait(entry)
        await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
        return None

    # Case 2: Prefetch is still downloading right now (holds queue ticket + job).
    if entry.state == "downloading":
        can_adopt = (
            (media_type == "video" and quality == "best" and not entry.audio_only)
            or (media_type in {"audio", "voice"} and entry.audio_only)
            or (media_type in {"audio", "voice"} and not entry.audio_only and not is_youtube_url(url))
        )
        if not can_adopt:
            await prefetch_manager.cancel_entry_and_wait(entry)
            await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
            return None

        entry.adopted = True
        if media_type == "video" and quality == "best" and entry.job is not None:
            # User explicitly chose original quality: lift the speculative prefetch size cap.
            entry.job.max_bytes = None

        monitor = request_monitor.begin(
            context.bot, url, media_type, quality, getattr(query, "from_user", None),
            queue_wait=0.0,
        )
        progress = ProgressReporter(query, lang, entry.tmp_dir, show_progress=is_youtube_url(url))
        progress.monitor = monitor
        progress.start()
        adopted_ticket = None
        adopted_job = None
        adopted_dir = None
        try:
            await entry.done_event.wait()
            adopted_ticket = entry.take_ticket()
            adopted_job = entry.take_job()
            adopted_dir = entry.take_tmp_dir()
        except BaseException:
            entry.adopted = False
            await prefetch_manager.cancel_entry_and_wait(entry, timeout=1.0)
            if adopted_ticket is not None:
                adopted_ticket.release(False)
            if adopted_job is not None:
                jobstate.end_job(adopted_job)
            if adopted_dir is not None:
                shutil.rmtree(adopted_dir, ignore_errors=True)
            request_monitor.safe(monitor, "finish", False)
            raise
        finally:
            await progress.close()

        if entry.state != "ready" or adopted_dir is None:
            # Prefetch failed/aborted silently: release everything and fall back to normal download.
            if adopted_ticket is not None:
                adopted_ticket.release(False)
            if adopted_job is not None:
                jobstate.end_job(adopted_job)
            if adopted_dir is not None:
                shutil.rmtree(adopted_dir, ignore_errors=True)
            request_monitor.safe(monitor, "finish", True)  # do not emit failure ticket for silent prefetch
            await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
            return None

        try:
            jobstate.stage(adopted_job, "processing")
            materialized = await _materialize_prefetch_output(entry, adopted_dir, media_type, quality)
        except BaseException:
            if adopted_ticket is not None:
                adopted_ticket.release(False)
            if adopted_job is not None:
                jobstate.end_job(adopted_job)
            shutil.rmtree(adopted_dir, ignore_errors=True)
            request_monitor.safe(monitor, "finish", False)
            raise
        if materialized is None:
            if adopted_ticket is not None:
                adopted_ticket.release(False)
            if adopted_job is not None:
                jobstate.end_job(adopted_job)
            shutil.rmtree(adopted_dir, ignore_errors=True)
            request_monitor.safe(monitor, "finish", True)
            await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
            return None

        logger.info("Prefetch adopted (in-flight) for user %s: %s (%s/%s)", user_id, url, media_type, quality)
        return {
            "tmp_dir": adopted_dir,
            "queue_ticket": adopted_ticket,
            "job": adopted_job,
            "monitor": monitor,
            **materialized,
        }

    # Case 3: Prefetch already finished ("ready") before the user clicked.
    adopted_dir = entry.take_tmp_dir()
    if adopted_dir is None or not adopted_dir.is_dir():
        await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
        return None

    # Check cheap eligibility before acquiring queue slot (resolution check for 480/720/1080, photo check for audio).
    if media_type == "video":
        if entry.audio_only or entry.result is None or not entry.result.items:
            shutil.rmtree(adopted_dir, ignore_errors=True)
            await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
            return None
        if quality != "best":
            items = entry.result.items
            if len(items) == 1 and items[0].kind == "video":
                meta = await asyncio.to_thread(probe_media, items[0].path)
                short = _short_side(meta)
                if _prefetch_too_large_for(quality, short):
                    logger.info(
                        "Prefetch resolution (short side %s) exceeds requested 360p for %s; downloading requested quality",
                        short, url,
                    )
                    shutil.rmtree(adopted_dir, ignore_errors=True)
                    await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
                    return None
    else:
        if not entry.audio_only:
            if entry.result is None or len(entry.result.items) != 1 or entry.result.items[0].kind != "video":
                shutil.rmtree(adopted_dir, ignore_errors=True)
                await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
                return None

    await prefetch_manager.cancel_unadopted_others(exclude_user_id=user_id)
    ticket = None
    try:
        ticket, queue_served = await _queue_acquire_turn(
            query, context, lang, url, cache_key, cobalt_override=False
        )
        if queue_served:
            shutil.rmtree(adopted_dir, ignore_errors=True)
            return {"queue_served": True}

        materialized = await _materialize_prefetch_output(entry, adopted_dir, media_type, quality)
        if materialized is None:
            if ticket is not None:
                ticket.release(False)
            shutil.rmtree(adopted_dir, ignore_errors=True)
            return None

        job = jobstate.start_job(adopted_dir, user_id, url)
        job.set_stage("processing")
        monitor = request_monitor.begin(
            context.bot, url, media_type, quality, getattr(query, "from_user", None),
            queue_wait=time.monotonic() - queue_wait_started,
        )
        logger.info("Prefetch reused (ready) for user %s: %s (%s/%s)", user_id, url, media_type, quality)
        return {
            "tmp_dir": adopted_dir,
            "queue_ticket": ticket,
            "job": job,
            "monitor": monitor,
            **materialized,
        }
    except BaseException:
        if ticket is not None:
            ticket.release(False)
        shutil.rmtree(adopted_dir, ignore_errors=True)
        raise


async def _process_download(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    media_type: str,
    quality: str,
    lang: str,
) -> None:
    try:
        from app import moderation
        if moderation.is_adult_url(url):
            logger.info("Adult/gore site refused: %s", url[:120])
            await safe_edit_message_text(query, t(lang, "unsupported_site"))
            return
        if moderation.is_blocked_url(url):
            logger.info("Blocked URL refused: %s", url[:120])
            await safe_edit_message_text(query, "⛔️ این لینک به درخواست صاحب محتوا یا مدیر ربات مسدود شده و دانلود نمی‌شود.")
            return
    except Exception as exc:
        logger.warning("Moderation check failed (%s)", type(exc).__name__)
    if media_type == "subtitle":
        sub_user = getattr(getattr(query, "from_user", None), "id", None)
        if not is_authorized(sub_user) or not can_use_subtitles(sub_user):
            clear_subtitle_mode(sub_user)
            await safe_edit_message_text(query, t(lang, "err_subtitle_admin_only"))
            return
        from app import subtitle_limits
        resumed = bool((resume.current_job() or {}).get("resumes"))
        if not resumed and subtitle_limits.daily_exceeded(sub_user):
            await safe_edit_message_text(query, subtitle_limits.DAILY_LIMIT)
            return
        if not resumed:
            subtitle_limits.note_started(sub_user)
    if media_type in {"cover", "cover_ai", "cover_design"}:
        from app.config import can_use_covers
        from app import cover_handlers
        cover_user = getattr(getattr(query, "from_user", None), "id", None)
        if not is_authorized(cover_user) or not can_use_covers(cover_user):
            cover_handlers.clear_mode(cover_user)
            from app.config import is_cover_tool_enabled
            notice = cover_handlers.ADMIN_ONLY if is_cover_tool_enabled() else cover_handlers.DISABLED
            await safe_edit_message_text(query, notice)
            return
    if media_type == "video":
        # دکمه‌های قدیمی 480/720/1080 از پیام‌های قبلی به ۳۶۰p یا کیفیت اصلی نگاشت می‌شوند
        # (برای یوتیوب ارتفاع عددی همان کیفیت واقعی است)
        quality = normalize_video_quality(quality, youtube=is_youtube_url(url))
    # محدودیت هر کاربر: فقط یک دانلود در صف یا در حال انجام. اسلات همین‌جا گرفته می‌شود
    # (بدون await بین بررسی و ثبت) و در finally همیشه آزاد می‌شود.
    inflight_token = None
    resume_job_id = None
    limit_user_id = getattr(getattr(query, "from_user", None), "id", None)
    if not resume.accepting_jobs() and resume.current_job() is None:
        # Shutting down (SIGTERM): save the job so the next process runs it, and do not start it here.
        logger.info("Shutdown in progress: job for user %s saved for automatic resume: %s", limit_user_id, url)
        await _save_job_for_resume(query, context, limit_user_id, url, media_type, quality, lang)
        return
    if not _begin_user_download(limit_user_id):
        logger.info("Per-user limit: user %s already has a download queued or running; rejected %s", limit_user_id, url)
        await _tell_user_download_busy(query, lang)
        return
    owner_control = []
    try:
        from app import subtitle_edits
        if media_type in {"video", "subtitle"} and limit_user_id:
            previous = subtitle_edits.get(limit_user_id)
            reuse = (
                media_type == "subtitle" and previous is not None
                and previous.get("url") == url and not previous.get("edited")
                and previous["user_id"] == limit_user_id
            )
            if not reuse:
                subtitle_edits.clear(limit_user_id)
        try:
            _msg = getattr(query, "message", None)
            inflight_token = inflight.start(
                limit_user_id,
                getattr(_msg, "chat_id", None) or getattr(getattr(_msg, "chat", None), "id", None),
                lang,
                getattr(_msg, "message_id", None),
                getattr(context, "bot", None),
            )
        except Exception:
            inflight_token = None
        try:
            _m = getattr(query, "message", None)
            resume_job_id = await resume.begin(
                getattr(context, "bot", None),
                limit_user_id,
                getattr(_m, "chat_id", None) or getattr(getattr(_m, "chat", None), "id", None),
                lang, url, media_type, quality,
                getattr(_m, "message_id", None),
                extra=await _resume_extra(media_type, quality),
            )
        except Exception:
            resume_job_id = None
        try:
            if media_type == "subtitle":
                control = subtitle_cancel.Control()

                def release_user():
                    if not control.user_released:
                        control.user_released = True
                        inflight.finish(inflight_token)
                        _end_user_download(limit_user_id)

                control.release = release_user
                def release_cancelled():
                    rec = resume._jobs.get(resume_job_id) if resume_job_id else None
                    if rec is not None and rec.get("status") in ("running", "resume"):
                        rec["status"] = "done"
                        rec.pop("prepared", None)
                        try:
                            resume._spawn(resume.save(getattr(context, "bot", None)))
                        except Exception:
                            pass
                    release_user()

                control.release_cancel = release_cancelled
                owner_control.append(control)

                async def run_subtitle():
                    subtitle_cancel.current.set(control)
                    try:
                        return await _process_download_inner(query, context, url, media_type, quality, lang)
                    finally:
                        if not control.cancelled:
                            control.finished = True

                child = asyncio.create_task(run_subtitle())
                control.task = child
                try:
                    await asyncio.wait([child])
                except asyncio.CancelledError:
                    child.cancel()
                    await asyncio.gather(child, return_exceptions=True)
                    raise
                if control.cancelled:
                    picker = control.picker
                    target = picker.status if picker is not None and picker.status is not None else query
                    underlying = getattr(target, "_current", target)
                    try:
                        await safe_edit_message_text(underlying, "ساخت زیرنویس لغو شد.")
                    except Exception as exc:
                        logger.info("Could not show subtitle cancellation: %s", type(exc).__name__)
                else:
                    child.result()
            else:
                await _process_download_inner(query, context, url, media_type, quality, lang)
        except resume.InterruptedByShutdown:
            logger.info("Job for user %s stopped before delivery because of shutdown; it will be resumed.", limit_user_id)
    finally:
        try:
            await resume.end(resume_job_id, getattr(context, "bot", None))
        finally:
            if owner_control:
                owner_control[0].release()
            else:
                inflight.finish(inflight_token)
                _end_user_download(limit_user_id)


async def _resume_extra(media_type: str, quality: str) -> Optional[dict]:
    """Extra durable data for a job: cover session record, subtitle font/style."""
    extra: dict = {}
    try:
        if media_type in {"cover", "cover_ai", "cover_design"}:
            from app import cover_handlers
            snap = cover_handlers.snapshot_record(quality)
            if snap:
                extra["cover_record"] = snap
        if media_type == "subtitle":
            job = resume.current_job()
            if job and job.get("appearance"):
                extra["appearance"] = job["appearance"]
    except Exception:
        pass
    return extra or None


async def _save_job_for_resume(query, context, user_id, url, media_type, quality, lang) -> None:
    try:
        _m = getattr(query, "message", None)
        jid = await resume.begin(
            getattr(context, "bot", None), user_id,
            getattr(_m, "chat_id", None) or getattr(getattr(_m, "chat", None), "id", None),
            lang, url, media_type, quality, getattr(_m, "message_id", None),
            extra=await _resume_extra(media_type, quality),
        )
        if jid and jid in resume._jobs:
            resume._jobs[jid]["status"] = "resume"
            await resume.save(getattr(context, "bot", None))
    except Exception as exc:
        logger.warning("Could not save job for resume during shutdown (%s)", type(exc).__name__)


def _subtitle_picker_lifecycle(fn):
    import functools

    @functools.wraps(fn)
    async def wrapped(*args, **kwargs):
        from app import subtitle_picker
        return await subtitle_picker.lifecycle(fn)(*args, **kwargs)
    return wrapped


@_subtitle_picker_lifecycle
async def _process_download_inner(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    media_type: str,
    quality: str,
    lang: str,
) -> None:
    if media_type in {"cover", "cover_ai", "cover_design"}:
        from app import cover_handlers
        await cover_handlers.process(query, context, url, media_type, quality, lang)
        return
    chat_id = query.message.chat_id
    req_user_id = getattr(getattr(query, "from_user", None), "id", None)
    quality_label = _quality_label(lang, quality, url)
    from app import subtitle_target
    subtitle_target.set_target(quality if media_type == "subtitle" else "fa")

    if media_type == "video":
        await safe_edit_message_text(query, t(lang, "downloading_video", quality=quality_label))
    elif media_type == "subtitle":
        await safe_edit_message_text(query, t(lang, "downloading_subtitle"))
    elif media_type == "voice":
        await safe_edit_message_text(query, t(lang, "downloading_voice"))
    else:
        await safe_edit_message_text(
            query,
            t(lang, "downloading_audio_soundcloud" if is_soundcloud_url(url) else "downloading_audio"),
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="tgdl_"))
    cache_key = _cache_key(url, media_type, quality)
    if media_type == "subtitle" and req_user_id:
        from app import subtitle_prefs
        preferred = subtitle_prefs.get(req_user_id)
        cache_key = tuple(cache_key) + (preferred["theme"], preferred["font"])
    picker = None
    if media_type == "subtitle" and req_user_id:
        from app import subtitle_picker
        _rj = resume.current_job() or {}
        if _rj.get("resumes") and _rj.get("appearance"):
            picker = None  # resumed job whose font/style was already chosen
        else:
            picker = subtitle_picker.open_picker(context, chat_id, req_user_id)
            query = subtitle_picker.StatusQuery(query)
            query._picker = picker
            picker.status = query

    cached = _delivery_cache_get(cache_key)
    if picker is not None:
        # A previously delivered version can be reused only after the user confirms.
        from app import subtitle_edits, subtitle_prefs
        previous = subtitle_edits.get(req_user_id)
        if previous and previous.get("url") == url and not previous.get("edited"):
            base_key = _cache_key(url, media_type, quality)
            from app import subtitle_fonts
            candidates = [
                tuple(base_key) + (theme, font)
                for theme in subtitle_fonts.STYLES
                for font in subtitle_fonts.FONTS
            ]
            if any(_delivery_cache_get(k) for k in candidates):
                try:
                    selected = await picker.wait()
                except subtitle_picker.PickerCancelled as exc:
                    await safe_edit_message_text(query, str(exc))
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return
                cache_key = tuple(base_key) + (selected["theme"], selected["font"])
                cached = _delivery_cache_get(cache_key)
                if subtitle_prefs.clean(previous["style"]) != selected:
                    cached = None

    if cached and media_type == "subtitle":
        # Serve a cached subtitled video only if its editable source is still available.
        from app import subtitle_edits, subtitle_prefs
        previous = subtitle_edits.get(req_user_id)
        if not previous or previous.get("url") != url or previous.get("edited"):
            cached = None
        elif subtitle_prefs.clean(previous["style"]) != subtitle_prefs.get(req_user_id):
            cached = None
    if cached:
        prefetch_manager.cancel_user(req_user_id)
        try:
            cap, extra = _plan_delivery_caption(lang, source_caption_cache_get(cache_key), media_type)
            resume.check_shutdown_before_delivery()
            from app import subtitle_resend
            resend_capture = []
            capture_token = subtitle_resend.capture.set(resend_capture if media_type == "subtitle" else None)
            try:
                sent_ids = await _send_cached(context, chat_id, cached, cap, media_type=cache_key[1])
            finally:
                subtitle_resend.capture.reset(capture_token)
            await resume.mark_delivered(context.bot)
            await _send_source_followups(context, chat_id, extra, sent_ids)
            _schedule_auto_delete_many(context.bot, chat_id, sent_ids)
            if media_type == "subtitle" and resend_capture:
                capture_token = subtitle_resend.capture.set(resend_capture)
                try:
                    await subtitle_resend.register(context, chat_id, req_user_id, None, cap, extra, cached=cached)
                finally:
                    subtitle_resend.capture.reset(capture_token)
            if media_type == "subtitle":
                from app import subtitle_edits
                previous = subtitle_edits.get(req_user_id)
                if previous:
                    await subtitle_edits.deliver_panel(context, chat_id, req_user_id, previous["token"])
            logger.info(
                "Served from Telegram %s cache: %s (%s/%s)",
                "copy_message" if cached[0] and cached[0][0] == "copy" else "file_id",
                url, media_type, quality,
            )
            try:
                await query.message.delete()
            except TelegramError:
                pass
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return
        except TelegramError as exc:
            logger.info("Cached file_id rejected for %s (%s); downloading again.", url, str(exc)[:150])
            _delivery_cache_drop(cache_key)

    queue_ticket = None
    queue_ok = False
    monitor = None
    job = None
    queue_wait_started = time.monotonic()
    try:
        pf_hit = None if media_type == "subtitle" else await _try_use_prefetch(
            query=query,
            context=context,
            user_id=req_user_id,
            url=url,
            media_type=media_type,
            quality=quality,
            lang=lang,
            cache_key=cache_key,
            queue_wait_started=queue_wait_started,
        )
        if pf_hit is not None and pf_hit.get("queue_served"):
            return

        if pf_hit is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            tmp_dir = pf_hit["tmp_dir"]
            queue_ticket = pf_hit["queue_ticket"]
            job = pf_hit["job"]
            monitor = pf_hit["monitor"]
        else:
            queue_ticket, queue_served = await _queue_acquire_turn(query, context, lang, url, cache_key)
            if queue_served:
                return

        picker_slot = subtitle_picker.Slot(download_semaphore, queue_ticket) if picker is not None else None
        control = subtitle_cancel.current.get()
        if control is not None and picker_slot is not None:
            control.slots.append(picker_slot)
        async with (picker_slot if picker_slot is not None else download_semaphore):
            # زمان‌سنجی از شروع واقعی دانلود (بعد از صف FIFO و سمافور)؛ انتظار صف جدا ثبت می‌شود.
            if monitor is None:
                monitor = request_monitor.begin(
                    context.bot, url, media_type, quality, getattr(query, "from_user", None),
                    queue_wait=time.monotonic() - queue_wait_started,
                )
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

            caption = user_delivery_caption(lang)  # کپشن کاربر + یادآوری حذف ۳ دقیقه‌ای
            source_extra: list = []
            source_data: dict = {}
            clean_caption = archive_caption(lang)  # کپشن تمیز برای کانال آرشیو
            # فقط در کانال خصوصی آرشیو: خط دانلودکننده (هرگز برای کاربران نمایش داده نمی‌شود)
            archive_post_caption = archive_caption_with_downloader(clean_caption, getattr(query, "from_user", None))

            if pf_hit is not None:
                if media_type == "video":
                    result = pf_hit["result"]
                else:
                    file_path, title = pf_hit["audio_result"]
                jobstate.stage(job, "processing")
            else:
                job = jobstate.start_job(tmp_dir, req_user_id, url)
                job.set_stage("downloading")
                progress = ProgressReporter(query, lang, tmp_dir, show_progress=is_youtube_url(url))
                progress.monitor = monitor
                progress.start()
                try:
                    if media_type == "video":
                        result = await asyncio.to_thread(
                            download_video, url, tmp_dir, quality, req_user_id
                        )
                    elif media_type == "subtitle":
                        if url.startswith("tgvideo:"):
                            tg_file_id = url.split(":", 1)[1]
                            try:
                                tg_file = await context.bot.get_file(tg_file_id)
                            except BadRequest as exc:
                                if "too big" in str(exc).lower():
                                    raise SubtitleError("Direct video exceeds Bot API 20 MB limit", reason="too_big_direct") from exc
                                raise SubtitleError(f"Could not fetch direct video: {exc}", reason="extract_failed") from exc
                            raw_video = tmp_dir / "direct_input.mp4"
                            await tg_file.download_to_drive(custom_path=str(raw_video))
                            file_path, title = raw_video, "video"
                        else:
                            from app import subtitle_limits
                            from app.downloader import subtitle_source_info
                            # مدت و کیفیت‌ها را قبل از دانلود از متادیتا می‌گیریم: ویدیوی بلند کاربر عادی
                            # همین‌جا رد می‌شود، نه بعد از چند دقیقه دانلود.
                            sub_info = {"duration": None, "heights": []}
                            try:
                                sub_info = await asyncio.wait_for(
                                    asyncio.to_thread(subtitle_source_info, url), timeout=25)
                            except Exception as exc:
                                logger.info("Subtitle pre-download metadata unavailable for %s: %s", url, type(exc).__name__)
                            pre_duration = sub_info.get("duration")
                            if pre_duration:
                                request_monitor.safe(monitor, "set_duration", pre_duration)
                            if subtitle_limits.too_long(req_user_id, pre_duration):
                                logger.info(
                                    "Subtitle job rejected before download: video is %.0fs (> %ds) for user %s: %s",
                                    float(pre_duration), subtitle_limits.MAX_DURATION_SECONDS, req_user_id, url,
                                )
                                if picker is not None and not picker.selected:
                                    # منوی انتخاب فونت هنگام بسته‌شدن پاک می‌شود؛ پیام رد جدا فرستاده می‌شود
                                    try:
                                        await context.bot.send_message(chat_id=chat_id, text=subtitle_limits.TOO_LONG)
                                    except TelegramError:
                                        await safe_edit_message_text(query, subtitle_limits.TOO_LONG)
                                else:
                                    await safe_edit_message_text(query, subtitle_limits.TOO_LONG)
                                subtitle_limits.refund_started(req_user_id)
                                request_monitor.safe(monitor, "mark_rejected", "too_long")
                                shutil.rmtree(tmp_dir, ignore_errors=True)
                                return
                            # کیفیت اصلی منبع حفظ می‌شود (بدون کاهش کیفیت)
                            result = await asyncio.to_thread(
                                download_video, url, tmp_dir, "best", req_user_id
                            )
                    else:
                        file_path, title = await asyncio.to_thread(
                            download_audio, url, tmp_dir, media_type == "voice",
                            req_user_id,
                        )
                finally:
                    # قبل از هر پیام بعدی (آپلود/خطا) به‌روزرسانی پیشرفت متوقف و منتظر ویرایش در جریان می‌ماند
                    await progress.close()
                jobstate.stage(job, "processing")

            # کپشن/عنوان منبع که هنگام همین دانلود به دست آمده (بدون درخواست اضافه)
            source_data = _source_data_for_delivery(tmp_dir, url)
            source_caption_cache_put(cache_key, source_data)
            caption, source_extra = _plan_delivery_caption(lang, source_data, media_type)

            if media_type == "video":
                items = result.items

                # پست عکس / آلبوم (اینستاگرام یا اسلایدشوی تیک‌تاک)
                if len(items) > 1 or items[0].kind == "photo":
                    request_monitor.safe(monitor, "set_stage", "upload")
                    jobstate.stage(locals().get("job"), "uploading")
                    resume.check_shutdown_before_delivery()
                    try:
                        request_monitor.safe(monitor, "set_size", sum(it.path.stat().st_size for it in items))
                    except OSError:
                        pass
                    await safe_edit_message_text(query, t(lang, "uploading"))
                    photo_msg_ids: list = []
                    refs = await _send_photo_items(context, chat_id, items, caption, sent_ids=photo_msg_ids)
                    if refs and len(refs) == len(items):
                        file_id_cache_put(cache_key, refs)
                    await resume.mark_delivered(context.bot)
                    await mirror_small_files_to_archive(context, chat_id, photo_msg_ids, archive_post_caption)
                    await _send_source_followups(context, chat_id, source_extra, photo_msg_ids)
                    _schedule_auto_delete_many(context.bot, chat_id, photo_msg_ids)
                    queue_ok = True
                    await query.message.delete()
                    return

                file_path, title = items[0].path, result.title

            if media_type == "subtitle":
                if not url.startswith("tgvideo:"):
                    items = result.items
                    if not items or items[0].kind == "photo":
                        raise SubtitleError("Post contains only photos, no video to subtitle", reason="no_audio")
                    file_path, title = items[0].path, result.title
                from app import subtitle_limits
                subtitle_limits.release_memory()
                src_meta = await asyncio.to_thread(probe_media, file_path)
                request_monitor.safe(monitor, "set_duration", src_meta.get("duration"))
                if subtitle_limits.too_long(req_user_id, src_meta.get("duration")):
                    logger.info(
                        "Subtitle job rejected after download: video is %ss (> %ds) for user %s: %s",
                        src_meta.get("duration"), subtitle_limits.MAX_DURATION_SECONDS, req_user_id, url,
                    )
                    await safe_edit_message_text(query, subtitle_limits.TOO_LONG)
                    subtitle_limits.refund_started(req_user_id)
                    request_monitor.safe(monitor, "mark_rejected", "too_long")
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return
                request_monitor.safe(monitor, "set_size", file_path.stat().st_size)
                jobstate.stage(locals().get("job"), "subtitling")

                loop = asyncio.get_running_loop()
                stage_keys = {
                    "extract": ("sub_stage_extract", "extract_audio"),
                    "transcribe": ("sub_stage_transcribe", "transcribe"),
                    "translate": ("sub_stage_translate", "translate"),
                    "burn": ("sub_stage_burn", "burn_subtitles"),
                }
                last_ui = {"text": "", "at": 0.0}
                pending_edits: list = []

                def _on_sub_progress(stage_name: str, pct: int) -> None:
                    i18n_key, mon_stage = stage_keys.get(stage_name, ("sub_stage_burn", "burn_subtitles"))
                    request_monitor.safe(monitor, "set_stage", mon_stage)
                    text = t(lang, i18n_key, pct=pct)
                    if picker is not None and picker.selected:
                        if stage_name != "burn":
                            return
                        text = subtitle_picker.progress_text(picker.choice["font"], pct)
                    now = time.monotonic()
                    if text == last_ui["text"]:
                        return
                    if pct not in (0, 100) and (now - last_ui["at"]) < 2.5:
                        return
                    last_ui["text"] = text
                    last_ui["at"] = now
                    def _schedule(stage_name=stage_name, pct=pct, text=text) -> None:
                        if picker is not None and isinstance(query, subtitle_picker.StatusQuery):
                            task = loop.create_task(query.update_progress(stage_name, pct, text))
                        else:
                            task = loop.create_task(safe_edit_message_text(query, text))
                        pending_edits.append(task)
                    try:
                        loop.call_soon_threadsafe(_schedule)
                    except RuntimeError:
                        pass

                try:
                    from app import subtitle_prefs
                    if picker is not None:
                        from app.subtitles import finish_video_subtitles
                        saved_prepared = (resume.current_job() or {}).get("prepared")
                        if saved_prepared:
                            async def _reuse_prepared():
                                return {"prepared": resume.restore_prepared(saved_prepared, file_path, tmp_dir)}
                            preparing = asyncio.ensure_future(_reuse_prepared())
                            logger.info("Subtitle resume: reusing saved transcript/translation.")
                        else:
                            preparing = asyncio.ensure_future(asyncio.to_thread(
                                process_video_subtitles, file_path, tmp_dir, _on_sub_progress,
                                prepare_only=True,
                            ))
                        try:
                            prepared_res = await asyncio.shield(preparing)
                        except asyncio.CancelledError:
                            if subtitle_cancel.current.get() is not None and subtitle_cancel.current.get().cancelled:
                                preparing.add_done_callback(subtitle_cancel.consume)
                            else:
                                await asyncio.gather(preparing, return_exceptions=True)
                            raise
                        if pending_edits:
                            await asyncio.gather(*pending_edits, return_exceptions=True)
                            pending_edits.clear()
                        try:
                            await resume.update(
                                context.bot, prepared=resume.dump_prepared(prepared_res["prepared"]),
                                stage="prepared",
                            )
                        except Exception:
                            logger.info("Could not save subtitle transcript for resume")
                        if not picker.event.is_set():
                            picker_slot.suspend()
                            jobstate.stage(locals().get("job"), "choosing_subtitle")
                            ready_text = "✅ متن ویدیو آماده‌ست. استایل رو انتخاب کن (اختیاری)، بعد روی فونت بزن تا شروع بشه"
                            if isinstance(query, subtitle_picker.StatusQuery):
                                async with query._lock:
                                    if not query._selected:
                                        await query._safe_locked(ready_text)
                            else:
                                await safe_edit_message_text(query, ready_text)
                        saved_appearance = (resume.current_job() or {}).get("appearance")
                        if saved_appearance and resume.current_job().get("resumes"):
                            # Resumed job: the user had already chosen this font/style.
                            appearance = dict(saved_appearance)
                            picker.event.set()
                        else:
                            appearance = await picker.wait()
                            await resume.update(context.bot, appearance=dict(appearance))
                        if not picker_slot.held:
                            await safe_edit_message_text(query, "⏳ در صف ساخت زیرنویس…")
                            await picker_slot.resume()
                            await safe_edit_message_text(query, subtitle_picker.progress_text(appearance["font"], 0))
                        jobstate.stage(locals().get("job"), "subtitling")
                        cache_key = tuple(_cache_key(url, media_type, quality)) + (
                            appearance["theme"], appearance["font"])
                        source_caption_cache_put(cache_key, source_data)
                        from app import subtitle_limits
                        async def _notify_queue(text):
                            await safe_edit_message_text(query, text)
                        burn_slot = subtitle_limits.BurnSlot(req_user_id, _notify_queue)
                        await burn_slot.__aenter__()
                        subtitle_limits.release_memory()
                        if not await subtitle_limits.wait_for_memory_room(_notify_queue):
                            await burn_slot.__aexit__(None, None, None)
                            await safe_edit_message_text(query, subtitle_limits.MEMORY_FULL_MESSAGE)
                            request_monitor.safe(monitor, "report_failure", None, "memory_full", "حافظه‌ی سرور برای ساخت زیرنویس کافی نبود")
                            shutil.rmtree(tmp_dir, ignore_errors=True)
                            return
                        finishing = asyncio.ensure_future(asyncio.to_thread(
                            finish_video_subtitles, prepared_res["prepared"],
                            on_progress=_on_sub_progress, appearance=appearance,
                        ))
                        try:
                            sub_res = await asyncio.shield(finishing)
                        except asyncio.CancelledError:
                            if subtitle_cancel.current.get() is not None and subtitle_cancel.current.get().cancelled:
                                finishing.add_done_callback(subtitle_cancel.consume)
                            else:
                                await asyncio.gather(finishing, return_exceptions=True)
                            raise
                        finally:
                            await burn_slot.__aexit__(None, None, None)
                    else:
                        appearance = None
                        _rj = resume.current_job() or {}
                        if media_type == "subtitle" and _rj.get("resumes") and _rj.get("appearance"):
                            appearance = dict(_rj["appearance"])
                        saved_prepared = (resume.current_job() or {}).get("prepared")
                        from app import subtitle_limits
                        async def _notify_queue_resume(text):
                            await safe_edit_message_text(query, text)
                        burn_slot = subtitle_limits.BurnSlot(req_user_id, _notify_queue_resume)
                        await burn_slot.__aenter__()
                        subtitle_limits.release_memory()
                        if not await subtitle_limits.wait_for_memory_room(_notify_queue_resume):
                            await burn_slot.__aexit__(None, None, None)
                            await safe_edit_message_text(query, subtitle_limits.MEMORY_FULL_MESSAGE)
                            request_monitor.safe(monitor, "report_failure", None, "memory_full", "حافظه‌ی سرور برای ساخت زیرنویس کافی نبود")
                            shutil.rmtree(tmp_dir, ignore_errors=True)
                            return
                        try:
                            if saved_prepared:
                                from app.subtitles import finish_video_subtitles
                                sub_res = await asyncio.to_thread(
                                    finish_video_subtitles,
                                    resume.restore_prepared(saved_prepared, file_path, tmp_dir),
                                    on_progress=_on_sub_progress, appearance=appearance,
                                )
                            else:
                                sub_res = await asyncio.to_thread(
                                    process_video_subtitles, file_path, tmp_dir, _on_sub_progress,
                                    appearance=appearance,
                                )
                        finally:
                            await burn_slot.__aexit__(None, None, None)
                finally:
                    if pending_edits:
                        control = subtitle_cancel.current.get()
                        if control is not None and control.cancelled:
                            for pending in pending_edits:
                                pending.cancel()
                        else:
                            await asyncio.gather(*pending_edits, return_exceptions=True)
                sub_edit_data = sub_res.get("edit_data")
                if sub_edit_data and req_user_id:
                    from app import subtitle_edits
                    try:
                        rec = await asyncio.to_thread(
                            subtitle_edits.save, req_user_id, Path(file_path), sub_edit_data, url)
                        sub_edit_token = rec["token"]
                    except Exception:
                        logger.exception("Could not cache video for subtitle editing")
                file_path = sub_res["path"]
                if sub_res.get("reduced_quality"):
                    from app import subtitles as _subtitles
                    try:
                        await context.bot.send_message(chat_id=chat_id, text=_subtitles.REDUCED_QUALITY_MESSAGE)
                    except TelegramError as exc:
                        logger.warning("Could not send reduced-quality notice: %s", type(exc).__name__)

            gallery_prepared = None
            if media_type in {"video", "subtitle"}:
                suffix = file_path.suffix.lower()
                if suffix in VIDEO_EXTS or (
                    suffix not in gallery_video.AUDIO_EXTS and suffix not in IMAGE_EXTS
                    and await asyncio.to_thread(gallery_video.is_video, file_path)
                ):
                    gallery_prepared = await gallery_video.prepare_async(file_path)
                    if gallery_prepared:
                        file_path = gallery_prepared.path
                        resume.check_shutdown_before_delivery()

            file_size = file_path.stat().st_size
            request_monitor.safe(monitor, "set_size", file_size)
            ext = file_path.suffix.lower()

            upload_limit = effective_max_bytes()
            mtproto_sent = False
            large_via_archive = False
            from app import subtitle_resend
            large_holder = []

            if file_size > BOT_API_MAX_BYTES and is_mtproto_enabled() and file_size <= upload_limit:
                # فایل بزرگ‌تر از سقف Bot API: بدون فشرده‌سازی و با همان کیفیت انتخابی، مستقیم با MTProto (تا ~۲ گیگابایت)
                sent_kind = _mtproto_kind(media_type, file_path)
                request_monitor.safe(monitor, "set_stage", "upload")
                jobstate.stage(locals().get("job"), "uploading")
                resume.check_shutdown_before_delivery()
                await safe_edit_message_text(query, t(lang, "uploading_large", size=f"{file_size / 1048576:.0f}"))
                if get_archive_channel_id() is not None:
                    # کانال آرشیو وصل است: یک بار در آرشیو ذخیره و با copyMessage برای کاربر ارسال می‌شود.
                    large_token = subtitle_resend.large_delivery.set(large_holder)
                    try:
                        mtproto_sent = await _archive_large_and_deliver(
                            context, chat_id, file_path, sent_kind, archive_post_caption, cache_key, url,
                            user_caption=caption,
                            source_extra=source_extra,
                            audio_meta=audio_tags(source_data) if media_type == "audio" else None,
                        )
                    finally:
                        subtitle_resend.large_delivery.reset(large_token)
                    large_via_archive = bool(mtproto_sent)
                try:
                  if not mtproto_sent:
                    mt_sent_msg = await mtproto_uploader.send_large_file(
                        chat_id=chat_id,
                        file_path=file_path,
                        kind=sent_kind,
                        caption=caption,
                        parse_mode=None,
                        title=(audio_tags(source_data)[0] or "@RadoSave_bot") if media_type == "audio" else "@RadoSave_bot",
                        **({"performer": audio_tags(source_data)[1]} if media_type == "audio" and audio_tags(source_data)[1] else {}),
                    )
                    mtproto_sent = True
                    await resume.mark_delivered(context.bot)
                    _schedule_auto_delete(context.bot, chat_id, _delivery_msg_id(mt_sent_msg))
                    await _send_source_followups(context, chat_id, source_extra, [])
                    logger.info("Sent large file via MTProto: %s (%s/%s, %.1f MB)", url, media_type, quality, file_size / 1048576)
                    copy_ref = _mtproto_copy_ref(mt_sent_msg, chat_id)
                    existing = _delivery_cache_get(cache_key)
                    if existing and _is_archive_copy_ref(existing[0]):
                        # آرشیو ذخیره شده ولی کپی به کاربر شکست خورده بود: مرجع آرشیو حفظ می‌شود.
                        pass
                    elif copy_ref:
                        file_id_cache_put(cache_key, [copy_ref])
                        logger.info(
                            "Stored MTProto message ref in cache for instant copy: %s (%s/%s, msg %s)",
                            url, media_type, quality, copy_ref[2],
                        )
                except Exception as exc:
                    logger.warning("MTProto large upload failed for %s: %s: %s; falling back to compression.", url, type(exc).__name__, str(exc)[:200])

            if mtproto_sent:
                queue_ok = True
                if media_type == "subtitle":
                    from app import subtitle_edits
                    large_token = subtitle_resend.large_delivery.set(large_holder)
                    try:
                        await subtitle_resend.register_large(
                            context, chat_id, req_user_id, caption, source_extra, large_via_archive,
                            locals().get("mt_sent_msg"), archive_post_caption)
                    finally:
                        subtitle_resend.large_delivery.reset(large_token)
                    await subtitle_edits.deliver_panel(
                        context, chat_id, req_user_id, locals().get("sub_edit_token"))
                try:
                    await query.message.delete()
                except TelegramError:
                    pass
                return

            if file_size > BOT_API_MAX_BYTES:
                request_monitor.safe(monitor, "set_stage", "compress")
                jobstate.stage(locals().get("job"), "processing")
                if media_type in {"video", "subtitle"} and ext in VIDEO_EXTS:
                    await safe_edit_message_text(query, t(lang, "compressing_video"))
                    max_h = 360 if normalize_video_quality(quality) == "360" else None
                    file_path = await asyncio.to_thread(
                        compress_video_to_limit, file_path, tmp_dir, max_h
                    )
                else:
                    await safe_edit_message_text(query, t(lang, "compressing_audio"))
                    file_path = await asyncio.to_thread(
                        compress_audio_to_limit, file_path, tmp_dir, media_type == "voice"
                    )

                if media_type in {"video", "subtitle"} and file_path.suffix.lower() in VIDEO_EXTS:
                    gallery_prepared = await gallery_video.prepare_async(file_path)
                    if gallery_prepared:
                        file_path = gallery_prepared.path

                file_size = file_path.stat().st_size
                if file_size > BOT_API_MAX_BYTES:
                    await safe_edit_message_text(query, t(lang, "still_too_large"))
                    request_monitor.safe(
                        monitor, "report_failure", None, "still_too_large",
                        f"فایل بعد از فشرده‌سازی هنوز بزرگ‌تر از سقف ارسال است ({file_size / 1048576:.1f} MB)",
                    )
                    return

            request_monitor.safe(monitor, "set_stage", "upload")
            jobstate.stage(locals().get("job"), "uploading")
            resume.check_shutdown_before_delivery()
            await safe_edit_message_text(query, t(lang, "uploading"))
            meta = await asyncio.to_thread(probe_media, file_path)

            if media_type in {"video", "subtitle"} and (file_path.suffix.lower() in VIDEO_EXTS or gallery_prepared):
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
                video_kwargs = gallery_prepared.telegram_kwargs() if gallery_prepared else dict(
                    supports_streaming=True,
                    duration=meta.get("duration"),
                    width=meta.get("width"),
                    height=meta.get("height"),
                )
                with file_path.open("rb") as f:
                    sent_msg = await context.bot.send_video(
                        chat_id=chat_id,
                        video=f,
                        caption=caption,
                        **video_kwargs,
                        read_timeout=180,
                        write_timeout=180,
                        connect_timeout=60,
                    )
            elif media_type == "voice":
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
                with file_path.open("rb") as f:
                    sent_msg = await context.bot.send_voice(
                        chat_id=chat_id,
                        voice=f,
                        caption=caption,
                        duration=meta.get("duration"),
                        read_timeout=180,
                        write_timeout=180,
                    )
            elif media_type == "audio":
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
                sp_meta = load_spotify_meta(tmp_dir) if is_spotify_url(url) else None
                audio_kwargs = {"title": "@RadoSave_bot"}
                thumb_fh = None
                src_title, src_artist = audio_tags(source_data)
                if src_title and media_type == "audio":
                    audio_kwargs = {"title": src_title}
                    if src_artist:
                        audio_kwargs["performer"] = src_artist
                if sp_meta:
                    # آهنگ اسپاتیفای: عنوان، نام خواننده و کاور خود اسپاتیفای در پلیر تلگرام
                    audio_kwargs = {"title": sp_meta.get("title") or "@RadoSave_bot"}
                    if sp_meta.get("artist"):
                        audio_kwargs["performer"] = sp_meta["artist"]
                    thumb_path = Path(sp_meta.get("thumb") or "")
                    if sp_meta.get("thumb") and thumb_path.is_file():
                        thumb_fh = thumb_path.open("rb")
                        audio_kwargs["thumbnail"] = thumb_fh
                try:
                    with file_path.open("rb") as f:
                        sent_msg = await context.bot.send_audio(
                            chat_id=chat_id,
                            audio=f,
                            caption=caption,
                            duration=meta.get("duration"),
                            read_timeout=180,
                            write_timeout=180,
                            **audio_kwargs,
                        )
                finally:
                    if thumb_fh:
                        thumb_fh.close()
            elif media_type == "video" and file_path.suffix.lower() in {".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav"}:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
                audio_kwargs2 = {"title": audio_tags(source_data)[0] or "@RadoSave_bot"}
                if audio_tags(source_data)[1]:
                    audio_kwargs2["performer"] = audio_tags(source_data)[1]
                with file_path.open("rb") as f:
                    sent_msg = await context.bot.send_audio(
                        chat_id=chat_id,
                        audio=f,
                        caption=caption,
                        **audio_kwargs2,
                        duration=meta.get("duration"),
                        read_timeout=180,
                        write_timeout=180,
                    )
            else:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
                with file_path.open("rb") as f:
                    sent_msg = await context.bot.send_document(
                        chat_id=chat_id,
                        document=f,
                        caption=caption,
                        read_timeout=180,
                        write_timeout=180,
                    )

            ref = _sent_file_ref(locals().get("sent_msg"))
            if ref:
                file_id_cache_put(cache_key, [ref])
                logger.info("Stored Telegram file_id in cache: %s (%s/%s, %s)", url, media_type, quality, ref[0])
            await resume.mark_delivered(context.bot)
            # فایل تازه دانلودشده (<= ۴۹ مگابایت): نسخه در کانال آرشیو هم ذخیره می‌شود (کش file_id دست‌نخورده می‌ماند)
            await mirror_small_files_to_archive(context, chat_id, [_msg_id(locals().get("sent_msg"))], archive_post_caption)
            follow_ids: list = []
            await _send_source_followups(context, chat_id, source_extra, follow_ids)
            _schedule_auto_delete(context.bot, chat_id, _msg_id(locals().get("sent_msg")))

            if media_type == "subtitle":
                delivered_video = locals().get("sent_msg")
                # Only real Telegram videos (or mocks in tests) are offered; never documents.
                if not getattr(delivered_video, "document", None) or getattr(delivered_video, "video", None):
                    await subtitle_resend.register(
                        context, chat_id, req_user_id, delivered_video, caption, source_extra,
                        archive_caption=archive_post_caption)
                from app import subtitle_edits
                await subtitle_edits.deliver_panel(
                    context, chat_id, req_user_id, locals().get("sub_edit_token"))

            queue_ok = True
            await query.message.delete()

    except SpotifyUnsupportedError:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", sys.exc_info()[1])
        logger.info("Rejected non-track Spotify link during download: %s", url)
        await safe_edit_message_text(query, t(lang, "err_spotify_unsupported"))
    except SpotifyNotFoundError:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", sys.exc_info()[1])
        logger.info("Spotify track not found / unresolved: %s", url)
        await safe_edit_message_text(query, t(lang, "err_spotify_not_found"))
    except CobaltRateLimitError:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", sys.exc_info()[1])
        logger.info("YouTube busy (Cobalt HTTP 429); showing polite retry message for %s", url)
        await safe_edit_message_text(query, busy_message(lang, url))
    except PhotoOnlyError:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", sys.exc_info()[1])
        logger.info("Photo-only post requested as audio: %s", url)
        await safe_edit_message_text(query, t(lang, "err_photo_no_audio"))
    except PostUnavailableError:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", sys.exc_info()[1])
        logger.info("Post not viewable anonymously: %s", url)
        await safe_edit_message_text(query, t(lang, "err_unavailable"))
    except StoryUnavailableError as exc:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", exc)
        logger.info("Instagram story unavailable (%s): %s", exc.reason, url)
        key = {
            "private": "err_story_private",
            "highlight": "err_story_highlight",
        }.get(exc.reason, "err_story_unavailable")
        await safe_edit_message_text(query, t(lang, key))
    except SubtitleError as exc:
        from app import subtitle_picker
        if isinstance(exc, subtitle_picker.PickerCancelled):
            await safe_edit_message_text(query, str(exc))
            request_monitor.safe(monitor, "mark_rejected", "cancelled")
            return
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", exc)
        logger.warning("SubtitleError (%s) for %s: %s", exc.reason, url, str(exc)[:200])
        err_key = {
            "no_audio": "err_subtitle_no_audio",
            "no_speech": "err_subtitle_no_speech",
            "too_big_direct": "err_subtitle_too_big_direct",
        }.get(exc.reason, "err_subtitle_failed")
        await safe_edit_message_text(query, t(lang, err_key))
    except DrmProtectedError as exc:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", exc)
        logger.info("DRM-protected content, not downloadable: %s (%s)", url, str(exc)[:160])
        await safe_edit_message_text(query, t(lang, "err_drm"))
    except yt_dlp.utils.DownloadError as exc:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", exc)
        logger.warning("yt-dlp DownloadError for %s: %s", url, exc)
        err_text = str(exc).lower()
        if "drm protected" in err_text:
            user_err = t(lang, "err_drm")
        elif "private" in err_text or "login" in err_text or "sign in" in err_text:
            user_err = t(lang, "err_private")
        elif "file is larger than max-filesize" in err_text:
            user_err = t(lang, "err_max_size")
        else:
            user_err = t(lang, "err_download_failed")
        await safe_edit_message_text(query, user_err)
    except jobstate.DownloadAborted:
        logger.warning("Download aborted by watchdog (stalled) for %s", url)
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", None, "stalled", "دانلود به دلیل توقف پیشرفت متوقف شد")
        await safe_edit_message_text(
            query,
            "⚠️ دانلود به دلیل توقف طولانی پیشرفت متوقف شد. لطفاً دوباره تلاش کن." if lang == "fa"
            else "⚠️ The download stopped because it made no progress for a long time. Please try again.",
        )
    except subprocess.TimeoutExpired:
        if not queue_ok:
            request_monitor.safe(monitor, "report_failure", sys.exc_info()[1])
        logger.error("ffmpeg timeout for %s", url)
        await safe_edit_message_text(query, t(lang, "err_timeout"))
    except resume.InterruptedByShutdown:
        raise
    except Exception as exc:
        if is_drm_error(exc):
            if not queue_ok:
                request_monitor.safe(monitor, "report_failure", exc)
            logger.info("DRM-protected content, not downloadable: %s (%s)", url, str(exc)[:160])
            await safe_edit_message_text(query, t(lang, "err_drm"))
        else:
            if not queue_ok:
                request_monitor.safe(monitor, "report_failure", exc)
            logger.exception("Unexpected error processing %s: %s", url, exc)
            await safe_edit_message_text(query, t(lang, "err_unexpected"))
    finally:
        request_monitor.safe(monitor, "finish", queue_ok)
        if queue_ticket is not None:
            queue_ticket.release(queue_ok)
        jobstate.end_job(locals().get("job"))
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------- /precache : پیش‌گرم‌کردن کش برای لینک‌های پرتکرار (فقط ادمین) ----------
_PRECACHE_OPTIONS = {"360", "480", "720", "1080", "best", "audio"}


def _is_admin(update: Update) -> bool:
    """فقط با آیدی عددی کاربر و فقط در چت خصوصی."""
    user = update.effective_user
    chat = update.effective_chat
    if chat is not None and getattr(chat, "type", "private") != "private":
        return False
    return getattr(user, "id", None) == ADMIN_CHAT_ID


async def _precache_send(context, chat_id: int, file_path: Path, media_type: str, caption: str, sent_ids: Optional[list] = None, archive_post_caption: Optional[str] = None) -> Optional[list]:
    """ارسال فایل دانلودشده به چت ادمین (Bot API تا ۴۹ مگابایت، MTProto برای بزرگ‌تر) و برگرداندن مرجع کش."""
    gallery_prepared = None
    if media_type in {"video", "subtitle"}:
        suffix = file_path.suffix.lower()
        if suffix in VIDEO_EXTS or (
            suffix not in gallery_video.AUDIO_EXTS and suffix not in IMAGE_EXTS
            and await asyncio.to_thread(gallery_video.is_video, file_path)
        ):
            gallery_prepared = await gallery_video.prepare_async(file_path)
            if gallery_prepared:
                file_path = gallery_prepared.path
    file_size = file_path.stat().st_size
    if file_size > BOT_API_MAX_BYTES:
        if not (is_mtproto_enabled() and file_size <= effective_max_bytes()):
            return None
        archive_id = get_archive_channel_id()
        if archive_id is not None:
            try:
                archived = await mtproto_uploader.send_large_file(
                    chat_id=archive_id,
                    file_path=file_path,
                    kind=_mtproto_kind(media_type, file_path),
                    caption=archive_post_caption if archive_post_caption is not None else caption,
                    parse_mode=None,
                    title="@RadoSave_bot",
                )
                ref = _mtproto_copy_ref(archived, archive_id)
                if ref:
                    ref = ("copy", int(archive_id), int(ref[2]))
                    try:
                        await context.bot.copy_message(
                            chat_id=chat_id, from_chat_id=archive_id, message_id=ref[2], caption=caption,
                        )
                    except Exception as exc:
                        logger.info("Precache: copy from archive to admin failed (%s)", type(exc).__name__)
                    logger.info("Precache stored large file in archive channel %s (msg %s)", archive_id, ref[2])
                    return [ref]
            except Exception as exc:
                logger.warning("Precache archive upload failed (%s: %s); sending to admin chat instead.", type(exc).__name__, str(exc)[:200])
        sent = await mtproto_uploader.send_large_file(
            chat_id=chat_id,
            file_path=file_path,
            kind=_mtproto_kind(media_type, file_path),
            caption=caption,
            parse_mode=None,
            title="@RadoSave_bot",
        )
        ref = _mtproto_copy_ref(sent, chat_id)
        return [ref] if ref else []

    meta = await asyncio.to_thread(probe_media, file_path)
    suffix = file_path.suffix.lower()
    with file_path.open("rb") as f:
        if media_type in {"video", "subtitle"} and (suffix in VIDEO_EXTS or gallery_prepared):
            video_kwargs = gallery_prepared.telegram_kwargs() if gallery_prepared else dict(
                supports_streaming=True,
                duration=meta.get("duration"), width=meta.get("width"), height=meta.get("height"),
            )
            msg = await context.bot.send_video(
                chat_id=chat_id, video=f, caption=caption, **video_kwargs,
                read_timeout=180, write_timeout=180, connect_timeout=60,
            )
        elif media_type == "audio" or suffix in {".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav"}:
            sp_meta = load_spotify_meta(file_path.parent)
            kwargs = {"title": "@RadoSave_bot"}
            thumb_fh = None
            if sp_meta:
                kwargs = {"title": sp_meta.get("title") or "@RadoSave_bot"}
                if sp_meta.get("artist"):
                    kwargs["performer"] = sp_meta["artist"]
                if sp_meta.get("thumb") and Path(sp_meta["thumb"]).is_file():
                    thumb_fh = Path(sp_meta["thumb"]).open("rb")
                    kwargs["thumbnail"] = thumb_fh
            try:
                msg = await context.bot.send_audio(
                    chat_id=chat_id, audio=f, caption=caption,
                    duration=meta.get("duration"), read_timeout=180, write_timeout=180, **kwargs,
                )
            finally:
                if thumb_fh:
                    thumb_fh.close()
        else:
            msg = await context.bot.send_document(
                chat_id=chat_id, document=f, caption=caption, read_timeout=180, write_timeout=180,
            )
    if sent_ids is not None and _msg_id(msg) is not None:
        sent_ids.append(_msg_id(msg))
    ref = _sent_file_ref(msg)
    return [ref] if ref else []


async def precache_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/precache <url> [480|720|1080|best|audio] — فقط برای ادمین: لینک را دانلود و در کش فوری ذخیره می‌کند."""
    message = update.effective_message
    if not message:
        return
    if not _is_admin(update):
        logger.info("Ignored /precache from non-admin user %s", getattr(update.effective_user, "id", None))
        return

    args = list(context.args or [])
    url = extract_url(" ".join(args)) if args else None
    option = "720"
    for a in args:
        a_norm = a.strip().lower().rstrip("p")
        if a_norm in _PRECACHE_OPTIONS:
            option = a_norm
    if not url:
        await tg_retry(lambda: message.reply_text(
            "استفاده: /precache <لینک> [480|720|1080|best|audio]\n"
            "اگر کیفیت نوشته نشود، ۷۲۰p در نظر گرفته می‌شود."
        ))
        return

    if option == "audio":
        media_type, quality = "audio", "audio"
    else:
        media_type, quality = "video", normalize_video_quality(option)
    if is_spotify_url(url):
        try:
            url = await asyncio.to_thread(prepare_spotify_url, url)
        except SpotifyUnsupportedError:
            await tg_retry(lambda: message.reply_text(t("fa", "err_spotify_unsupported")))
            return
        except Exception:
            await tg_retry(lambda: message.reply_text(t("fa", "err_spotify_not_found")))
            return
        media_type, quality = "audio", "audio"
    chat_id = message.chat_id
    cache_key = _cache_key(url, media_type, quality)
    label = "MP3" if media_type == "audio" else quality

    cached = _delivery_cache_get(cache_key)
    if cached:
        await tg_retry(lambda: message.reply_text(
            f"✅ این لینک ({label}) از قبل در کش فوری هست و برای همه‌ی کاربران در کمتر از یک ثانیه ارسال می‌شود."
        ))
        return

    status = await tg_retry(lambda: message.reply_text(f"⏳ در حال پیش‌ذخیره ({label})..."))
    tmp_dir = Path(tempfile.mkdtemp(prefix="tgprecache_"))
    queue_ticket = None
    queue_ok = False
    try:
        # Admin precache shares the same global FIFO queue so it never runs alongside a user download.
        try:
            queue_ticket = await download_queue.acquire(cache_key, cobalt=is_cobalt_backed_url(url))
            if queue_ticket.follower:
                await queue_ticket.wait_leader()
                queue_ticket = None
                if _delivery_cache_get(cache_key):
                    text = f"✅ این لینک ({label}) همین الان توسط درخواست دیگری در کش فوری ذخیره شد."
                    try:
                        await status.edit_text(text)
                    except TelegramError:
                        pass
                    return
                queue_ticket = await download_queue.acquire(cache_key, cobalt=is_cobalt_backed_url(url), dedupe=False)
            await queue_ticket.wait_turn()
        except QueueFullError:
            queue_ticket = None
            try:
                await status.edit_text(t("fa", "queue_full"))
            except TelegramError:
                pass
            return
        precache_msg_ids: list = []
        precache_archive_caption = archive_caption_with_downloader(
            t("fa", "promo_caption"), getattr(update, "effective_user", None),
        )
        async with download_semaphore:
            if media_type == "video":
                result = await asyncio.to_thread(download_video, url, tmp_dir, quality, ADMIN_CHAT_ID)
                items = result.items
                if len(items) > 1 or items[0].kind == "photo":
                    refs = await _send_photo_items(context, chat_id, items, t("fa", "promo_caption"), sent_ids=precache_msg_ids)
                else:
                    refs = await _precache_send(context, chat_id, items[0].path, media_type, t("fa", "promo_caption"), sent_ids=precache_msg_ids, archive_post_caption=precache_archive_caption)
            else:
                file_path, _title = await asyncio.to_thread(download_audio, url, tmp_dir, False, ADMIN_CHAT_ID)
                refs = await _precache_send(context, chat_id, file_path, media_type, t("fa", "promo_caption"), sent_ids=precache_msg_ids, archive_post_caption=precache_archive_caption)

        source_caption_cache_put(cache_key, _source_data_for_delivery(tmp_dir, url))
        if refs is None:
            text = "⚠️ فایل بزرگ‌تر از سقف ارسال است و پیش‌ذخیره نشد."
        elif refs and (media_type != "video" or len(refs) >= 1):
            file_id_cache_put(cache_key, refs)
            # فایل‌های کوچک پیش‌ذخیره‌شده هم در کانال آرشیو نگه داشته می‌شوند (فایل بزرگ قبلاً مستقیم در آرشیو رفته)
            if not (refs[0] and refs[0][0] == "copy"):
                await mirror_small_files_to_archive(context, chat_id, precache_msg_ids, precache_archive_caption)
            logger.info("Precached by admin: %s (%s/%s, %s)", url, media_type, quality, refs[0][0])
            queue_ok = True
            text = (
                f"✅ پیش‌ذخیره انجام شد ({label}).\n"
                "این لینک حالا برای همه‌ی کاربران در کش فوری است و درخواست بعدی بدون دانلود دوباره، در کمتر از یک ثانیه ارسال می‌شود."
            )
        else:
            text = "⚠️ فایل ارسال شد ولی مرجع کش به دست نیامد؛ پیش‌ذخیره انجام نشد."
    except Exception as exc:
        logger.warning("Precache failed for %s: %s: %s", url, type(exc).__name__, str(exc)[:200])
        if isinstance(exc, CobaltRateLimitError):
            text = busy_message("fa", url)
        else:
            text = "❌ پیش‌ذخیره ناموفق بود. لینک یا لاگ سرور را بررسی کنید."
    finally:
        if queue_ticket is not None:
            queue_ticket.release(queue_ok)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    try:
        await status.edit_text(text)
    except TelegramError:
        await tg_retry(lambda: message.reply_text(text))


# ---------- کوکی شخصی هر کاربر ----------
_awaiting_cookies: set[int] = set()


def looks_like_netscape_cookies(text: str) -> bool:
    """بررسی فرمت Netscape: هدر استاندارد یا خطوط ۷ ستونه جداشده با تب."""
    if not text:
        return False
    if "# Netscape HTTP Cookie File" in text or "# HTTP Cookie File" in text:
        return True
    for line in text.splitlines():
        line = line.rstrip("\r")
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[1].strip().upper() in {"TRUE", "FALSE"} and parts[3].strip().upper() in {"TRUE", "FALSE"}:
            return True
    return False


def _normalize_cookie_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "# Netscape HTTP Cookie File" not in text and "# HTTP Cookie File" not in text:
        text = "# Netscape HTTP Cookie File\n" + text
    if not text.endswith("\n"):
        text += "\n"
    return text


async def _delete_quietly(message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


async def _save_user_cookies(message, user_id: Optional[int], lang: str, text: str) -> None:
    if not user_id:
        return
    if len(text.encode("utf-8", errors="ignore")) > COOKIES_MAX_BYTES:
        await message.reply_text(t(lang, "cookies_too_large"))
        return
    if not looks_like_netscape_cookies(text):
        await message.reply_text(t(lang, "cookies_invalid"))
        return
    path = user_cookies_path(user_id)
    try:
        Path(cookies_dir).mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(cookies_dir, 0o700)
        except OSError:
            pass
        tmp = path.with_suffix(".tmp")
        tmp.write_text(_normalize_cookie_text(text), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    except Exception as exc:
        logger.warning("Could not save cookies for user %s: %s", user_id, type(exc).__name__)
        await message.reply_text(t(lang, "err_unexpected"))
        return
    # پیام حاوی کوکی را از چت پاک می‌کنیم تا در تاریخچه نماند
    await _delete_quietly(message)
    await message.reply_text(t(lang, "cookies_saved"))


def _has_personal_cookies(user_id: Optional[int]) -> bool:
    path = user_cookies_path(user_id)
    return bool(path and path.is_file() and path.stat().st_size > 0)


async def _cookie_command_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user_id = update.effective_user.id if update.effective_user else None
    if not message:
        return None
    lang = get_user_lang(user_id)
    if not is_authorized(user_id):
        await message.reply_text(t(lang, "unauthorized"))
        return None
    if await must_join_channel(context, user_id):
        await send_force_join_prompt(message, lang)
        return None
    return user_id, lang


async def cookies_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    guard = await _cookie_command_guard(update, context)
    if not guard:
        return
    user_id, lang = guard
    status = t(lang, "cookies_status_saved" if _has_personal_cookies(user_id) else "cookies_status_none")
    await update.effective_message.reply_text(
        t(lang, "cookies_help", status=status), reply_markup=back_to_menu_keyboard(lang)
    )


async def setcookies_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    guard = await _cookie_command_guard(update, context)
    if not guard:
        return
    user_id, lang = guard
    message = update.effective_message
    text = message.text or ""
    pieces = text.split(None, 1)
    rest = pieces[1] if len(pieces) == 2 else ""
    if rest.strip():
        await _save_user_cookies(message, user_id, lang, rest)
        return
    if user_id:
        clear_subtitle_mode(user_id)
        _awaiting_cookies.add(user_id)
    await message.reply_text(t(lang, "setcookies_prompt"), reply_markup=back_to_menu_keyboard(lang))


async def clearcookies_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    guard = await _cookie_command_guard(update, context)
    if not guard:
        return
    user_id, lang = guard
    _awaiting_cookies.discard(user_id)
    path = user_cookies_path(user_id)
    if path and path.is_file():
        try:
            path.unlink()
        except OSError as exc:
            logger.warning("Could not delete cookies for user %s: %s", user_id, type(exc).__name__)
        await update.effective_message.reply_text(t(lang, "cookies_cleared"))
    else:
        await update.effective_message.reply_text(t(lang, "cookies_none_to_clear"))


async def handle_cookie_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.document:
        return
    guard = await _cookie_command_guard(update, context)
    if not guard:
        return
    user_id, lang = guard
    doc = message.document
    name = (doc.file_name or "").lower()
    if not name.endswith(".txt"):
        await message.reply_text(t(lang, "cookies_invalid"))
        return
    if doc.file_size and doc.file_size > COOKIES_MAX_BYTES:
        await message.reply_text(t(lang, "cookies_too_large"))
        return
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        data = bytes(await tg_file.download_as_bytearray())
    except Exception as exc:
        logger.warning("Could not download cookies document: %s", type(exc).__name__)
        await message.reply_text(t(lang, "err_unexpected"))
        return
    if len(data) > COOKIES_MAX_BYTES:
        await message.reply_text(t(lang, "cookies_too_large"))
        return
    _awaiting_cookies.discard(user_id)
    await _save_user_cookies(message, user_id, lang, data.decode("utf-8", errors="replace"))
