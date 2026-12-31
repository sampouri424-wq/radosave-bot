"""Telegram flow for the cover / thumbnail tool."""
from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import can_use_covers, is_cover_tool_enabled

logger = logging.getLogger("tg-downloader-bot.handlers")

MEDIA_TYPES = {"cover", "cover_ai", "cover_design"}
NL = chr(10)


def bi(fa: str, en: str) -> str:
    return fa + NL + NL + en


PROMPT = "🖼️ کاور ویدیو" + NL + "لینک ویدیو یا پست رو بفرست، یا خودت یه عکس بفرست. اگه می‌خوای تامنیل بسازی، تیتر یا موضوعش رو توی کپشن عکس بنویس."
UPLOAD_HELP = "✨ بهبود با هوش مصنوعی: همین عکس رو باکیفیت‌تر می‌کنه." + NL + "🎨 ساخت تامنیل: یه طرح به سبک یوتیوب می‌سازه."
UPLOAD_TITLE_PROMPT = "تیتر یا موضوع تامنیل رو بنویس (مثلاً: اعتراضات لندن)"
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024
UPLOAD_PREFIX = "tgphoto:"
EDIT_PROMPT = "بنویس چی رو عوض کنم (مثلاً: تیتر رو بکن «…»، رنگ قرمز، متن سمت چپ، متن رو حذف کن، عکس بزرگ‌تر)"
_last_thumbnails: "OrderedDict[int, dict]" = OrderedDict()
ADMIN_ONLY = bi(
    "⛔️ ابزار کاور ویدیو فعلاً فقط برای ادمین فعال است.",
    "⛔️ The video cover tool is currently admin-only.",
)
DISABLED = "ابزار کاور ویدیو فعلاً غیرفعال است. / The video cover tool is currently disabled."
AI_UNAVAILABLE = bi(
    "⚠️ بهبود با هوش مصنوعی فعلاً در دسترس نیست. لطفاً کمی بعد دوباره تلاش کنید.",
    "⚠️ AI enhancement is currently unavailable. Please try again a little later.",
)
EXPIRED = bi(
    "⌛ این دکمه منقضی شده است. لطفاً دوباره از ابزار «کاور ویدیو» استفاده کنید.",
    "⌛ This button has expired. Please use the video cover tool again.",
)
TITLE_PROMPT = UPLOAD_TITLE_PROMPT

_waiting_link: set = set()
_waiting_title: dict = {}
_records: "OrderedDict[str, dict]" = OrderedDict()
_MAX_RECORDS = 200
_RECORD_TTL = 24 * 3600


def clear_mode(user_id: Optional[int]) -> None:
    if user_id is not None:
        _waiting_link.discard(user_id)
        _waiting_title.pop(user_id, None)


def _record_new(**data) -> str:
    now = time.time()
    for k in [k for k, v in _records.items() if now - v["created"] > _RECORD_TTL]:
        _records.pop(k, None)
    while len(_records) >= _MAX_RECORDS:
        _records.popitem(last=False)
    token = secrets.token_urlsafe(9)
    _records[token] = {"created": now, "title": "", **data}
    return token


def snapshot_record(token: str) -> Optional[dict]:
    """JSON-safe copy of a cover session record, for resuming the job after a restart."""
    rec = _record_get(token) if token else None
    if not rec:
        return None
    import json
    try:
        return json.loads(json.dumps(rec, default=str))
    except Exception:
        return None


def restore_record(token: str, rec: dict) -> None:
    """Put a saved cover session record back after a restart."""
    if token and isinstance(rec, dict):
        restored = dict(rec)
        restored["created"] = time.time()
        _records[token] = restored


def _record_get(token: str) -> Optional[dict]:
    rec = _records.get(token)
    if rec and time.time() - rec["created"] > _RECORD_TTL:
        _records.pop(token, None)
        return None
    return rec


def result_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✨ بهبود با هوش مصنوعی | AI Enhance", callback_data=f"cover:ai:{token}")],
        [InlineKeyboardButton("🎨 ساخت تامنیل جذاب | Make Thumbnail", callback_data=f"cover:design:{token}")],
    ])


def upload_title_keyboard(token: str) -> InlineKeyboardMarkup:
    from app.keyboards import _ui_button
    return InlineKeyboardMarkup([[_ui_button("fa", "btn_cancel", "cancel", callback_data="cover:cancel")]])


def title_keyboard(token: str) -> InlineKeyboardMarkup:
    return upload_title_keyboard(token)


def thumbnail_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 نسخه دیگه", callback_data=f"cover:again:{token}"),
        InlineKeyboardButton("✏️ تغییر یا ویرایش", callback_data=f"cover:edit:{token}"),
    ]])


def _latest_thumbnail(rec: dict, user_id) -> dict:
    last = _last_thumbnails.get(user_id)
    if last and last.get("lineage") == rec.get("lineage"):
        return dict(last["params"])
    return dict(rec["params"])


def _edit_operation(rec: dict, user_id, operation: str, **data) -> str:
    fields = {k: v for k, v in rec.items() if k not in ("created", "revision_op", "edit_changes")}
    fields.update(revision_op=operation, **data)
    # Freeze the base later, when processing actually starts.
    return _record_new(**fields)


def _status(media_type: str) -> str:
    if media_type == "cover_ai":
        return "✨ در حال بهبود کیفیت عکس با هوش مصنوعی…"
    if media_type == "cover_design":
        return "🎨 در حال ساخت تامنیل…"
    return "🖼️ در حال دریافت کاور با بالاترین کیفیت…"


def _image_from_message(message):
    doc = getattr(message, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", None)
        if isinstance(mime, str) and mime.lower().startswith("image/"):
            return doc
        return None
    photos = getattr(message, "photo", None)
    if photos and isinstance(photos, (list, tuple)):
        return max(photos, key=lambda ph: (
            (getattr(ph, "width", 0) or 0) * (getattr(ph, "height", 0) or 0),
            getattr(ph, "file_size", 0) or 0,
        ))
    if photos:
        return None
    live = getattr(message, "live_photo", None)
    live_photos = getattr(live, "photo", None) if live is not None else None
    if live_photos and isinstance(live_photos, (list, tuple)):
        return max(live_photos, key=lambda ph: (ph.width or 0) * (ph.height or 0))
    return None


async def handle_image_message(update, context) -> bool:
    """Accept an uploaded photo or image document for users allowed to use the cover tool."""
    from app import handlers as h

    message = update.effective_message
    user = update.effective_user
    user_id = getattr(user, "id", None)
    if message is None or not user_id:
        return False
    if getattr(update, "channel_post", None) is not None or getattr(update, "edited_channel_post", None) is not None:
        return False
    chat_type = getattr(getattr(message, "chat", None), "type", None)
    if chat_type not in (None, "private"):
        return False
    if not can_use_covers(user_id) or not h.is_authorized(user_id):
        return False
    media = _image_from_message(message)
    if media is None or not isinstance(getattr(media, "file_id", None), str):
        return False

    lang = h.get_user_lang(user_id)
    size = getattr(media, "file_size", None) or 0
    if size > TELEGRAM_DOWNLOAD_LIMIT:
        await h.tg_retry(lambda: message.reply_text(
            "⚠️ حجم این عکس بیشتر از ۲۰ مگابایت است. لطفاً عکس کوچک‌تری بفرستید."
        ))
        return True

    from app.cover_design import clean_title
    caption = getattr(message, "caption", None)
    upload_title = clean_title(caption) if isinstance(caption, str) else ""

    h.clear_subtitle_mode(user_id)
    clear_mode(user_id)
    h._awaiting_cookies.discard(user_id)
    h.prefetch_manager.cancel_user(user_id)

    token = _record_new(
        user_id=user_id, url="", title=upload_title, upload_title=upload_title,
        uploaded=True, original_file_id=media.file_id, original_size=size,
        file_id=media.file_id, size=size, suffix=".jpg", index=0,
    )
    url = UPLOAD_PREFIX + token
    _records[token]["url"] = url
    status = await h.tg_retry(lambda: message.reply_text(
        "🖼️ در حال دریافت عکس...", reply_to_message_id=message.message_id
    ))
    if status is None:
        _records.pop(token, None)
        raise RuntimeError("Could not send cover status message")
    await h._gate_or_download(
        h._MessageQuery(status, user), context, user_id, lang, url, "cover", token
    )
    return True


async def handle_message(update, context, user_id: int, url: Optional[str], lang: str) -> bool:
    """Handle a text message when the user is in the cover tool. Return True if consumed."""
    from app import handlers as h

    if not is_cover_tool_enabled():
        clear_mode(user_id)
        return False

    title_token = _waiting_title.get(user_id)
    if user_id not in _waiting_link and not title_token:
        return False
    message = update.effective_message
    if not can_use_covers(user_id):
        clear_mode(user_id)
        await h.tg_retry(lambda: message.reply_text(ADMIN_ONLY))
        return True

    if title_token:
        rec = _record_get(title_token)
        _waiting_title.pop(user_id, None)
        if not rec or rec["user_id"] != user_id:
            await h.tg_retry(lambda: message.reply_text(EXPIRED))
            return True
        if rec.get("is_thumbnail"):
            from app import cover_edits
            instruction = (message.text or "").strip()
            if user_id in h._active_user_downloads:
                _waiting_title[user_id] = title_token
                await h.tg_retry(lambda: message.reply_text(
                    "⏳ یه پردازش دیگه در حال انجامه. چند لحظه دیگه دوباره تغییراتت رو بفرست، یا لغو کن.",
                    reply_markup=upload_title_keyboard(title_token)))
                return True
            current = _latest_thumbnail(rec, user_id)
            notice = await h.tg_retry(lambda: message.reply_text("✏️ در حال بررسی تغییرات درخواستی…"))
            changes, _provider = await asyncio.to_thread(cover_edits.parse, instruction, current)
            if notice is not None:
                try:
                    await notice.delete()
                except Exception:
                    h._schedule_auto_delete_many(context.bot, notice.chat_id, [notice.message_id])
            if not changes:
                _waiting_title[user_id] = title_token
                await h.tg_retry(lambda: message.reply_text(
                    "متوجه تغییر درخواستی نشدم. " + EDIT_PROMPT,
                    reply_markup=upload_title_keyboard(title_token)))
                return True
            op = _edit_operation(rec, user_id, "edit", edit_changes=changes)
            await _start_derived(message, update.effective_user, context, user_id, lang, op, "cover_design")
            return True

        from app.cover_design import clean_title
        title = clean_title(message.text or "")
        if rec.get("uploaded") and not title:
            _waiting_title[user_id] = title_token
            await h.tg_retry(lambda: message.reply_text(
                UPLOAD_TITLE_PROMPT, reply_markup=upload_title_keyboard(title_token)
            ))
            return True
        rec["design_title"] = title
        await _start_derived(message, update.effective_user, context, user_id, lang, title_token, "cover_design")
        return True

    from app.keyboards import cover_mode_keyboard

    async def again(prefix: str):
        await h.tg_retry(lambda: message.reply_text(prefix + NL + NL + PROMPT, reply_markup=cover_mode_keyboard(lang)))

    if not url:
        await again(h.t(lang, "invalid_url"))
        return True
    if not h.is_supported_platform_url(url):
        logger.info("Unsupported site link from user %s in cover tool", user_id)
        await again(h.t(lang, "unsupported_site"))
        return True

    clear_mode(user_id)
    h.prefetch_manager.cancel_user(user_id)
    status = await h.tg_retry(lambda: message.reply_text(_status("cover"), reply_to_message_id=message.message_id))
    if status is None:
        raise RuntimeError("Could not send cover status message")
    await h._gate_or_download(h._MessageQuery(status, update.effective_user), context, user_id, lang, url, "cover", "original")
    return True


async def _start_derived(message, user, context, user_id, lang, token, media_type) -> None:
    from app import handlers as h
    if not is_cover_tool_enabled():
        clear_mode(user_id)
        return
    rec = _record_get(token)
    if not rec:
        await h.tg_retry(lambda: message.reply_text(EXPIRED))
        return
    status = await h.tg_retry(lambda: message.reply_text(_status(media_type)))
    if status is None:
        raise RuntimeError("Could not send cover status message")
    await h._gate_or_download(h._MessageQuery(status, user), context, user_id, lang, rec["url"], media_type, token)


async def handle_callback(update, context, user_id, lang) -> None:
    from app import handlers as h
    from app.keyboards import cover_mode_keyboard, platform_keyboard

    query = update.callback_query
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) >= 2 else ""

    if not is_cover_tool_enabled():
        clear_mode(user_id)
        await h._safe_answer_query(query, "ابزار کاور ویدیو فعلاً غیرفعال است.", show_alert=True)
        return

    if act in {"back", "cancel"} and len(parts) == 2:
        clear_mode(user_id)
        pending = h.flow_store.get_pending(user_id) if user_id else None
        if pending is not None and pending.media_type in MEDIA_TYPES:
            h.flow_store.pop_pending(user_id)
        if act == "cancel":
            await h._safe_answer_query(query, h.t(lang, "cancelled_alert"))
        else:
            await h._safe_answer_query(query)
        await h.safe_edit_message_text(query, h.t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))
        return

    if not user_id or not h.is_authorized(user_id) or not can_use_covers(user_id):
        clear_mode(user_id)
        await h._safe_answer_query(query, ADMIN_ONLY, show_alert=True)
        return

    if act == "open" and len(parts) == 2:
        h.clear_subtitle_mode(user_id)
        clear_mode(user_id)
        h._awaiting_cookies.discard(user_id)
        from app.support import clear_support_state
        clear_support_state(context)
        h.prefetch_manager.cancel_user(user_id)
        _waiting_link.add(user_id)
        await h._safe_answer_query(query)
        await h.safe_edit_message_text(query, PROMPT, reply_markup=cover_mode_keyboard(lang))
        return

    if act in {"ai", "design", "notitle", "again", "edit"} and len(parts) == 3:
        token = parts[2]
        rec = _record_get(token)
        if rec is None:
            await h._safe_answer_query(query, EXPIRED, show_alert=True)
            return
        if rec["user_id"] != user_id:
            await h._safe_answer_query(query, h.t(lang, "not_your_button"), show_alert=True)
            return
        message = query.message
        if message is None:
            await h._safe_answer_query(query, EXPIRED, show_alert=True)
            return
        if act in {"again", "edit"}:
            if not rec.get("is_thumbnail"):
                await h._safe_answer_query(query, h.t(lang, "invalid_option"), show_alert=True)
                return
            if user_id in h._active_user_downloads:
                await h._safe_answer_query(query, h.t(lang, "download_busy_user"), show_alert=True)
                return
            h.clear_subtitle_mode(user_id)
            clear_mode(user_id)
            from app.support import clear_support_state
            clear_support_state(context)
            await h._safe_answer_query(query)
            if act == "again":
                op = _edit_operation(rec, user_id, "again")
                await _start_derived(message, update.effective_user, context, user_id, lang, op, "cover_design")
            else:
                _waiting_title[user_id] = token
                prompt = await h.tg_retry(lambda: message.reply_text(
                    EDIT_PROMPT, reply_markup=upload_title_keyboard(token)))
                if prompt is not None:
                    h._schedule_auto_delete_many(context.bot, prompt.chat_id, [prompt.message_id])
            return
        if rec.get("is_thumbnail"):
            await h._safe_answer_query(query, h.t(lang, "invalid_option"), show_alert=True)
            return
        if act == "design" and rec.get("uploaded"):
            upload_title = rec.get("upload_title") or ""
            if upload_title:
                if user_id in h._active_user_downloads:
                    await h._safe_answer_query(query, h.t(lang, "download_busy_user"), show_alert=True)
                    return
                h.clear_subtitle_mode(user_id)
                clear_mode(user_id)
                from app.support import clear_support_state
                clear_support_state(context)
                rec["design_title"] = upload_title
                await h._safe_answer_query(query)
                await _start_derived(message, update.effective_user, context, user_id, lang, token, "cover_design")
                return
            h.clear_subtitle_mode(user_id)
            clear_mode(user_id)
            from app.support import clear_support_state
            clear_support_state(context)
            _waiting_title[user_id] = token
            await h._safe_answer_query(query)
            prompt = await h.tg_retry(lambda: message.reply_text(
                UPLOAD_TITLE_PROMPT, reply_markup=upload_title_keyboard(token)
            ))
            if prompt is not None:
                h._schedule_auto_delete_many(context.bot, prompt.chat_id, [prompt.message_id])
            return
        if act == "design":
            h.clear_subtitle_mode(user_id)
            clear_mode(user_id)
            from app.support import clear_support_state
            clear_support_state(context)
            _waiting_title[user_id] = token
            await h._safe_answer_query(query)
            prompt = await h.tg_retry(lambda: message.reply_text(TITLE_PROMPT, reply_markup=title_keyboard(token)))
            if prompt is not None:
                h._schedule_auto_delete_many(context.bot, prompt.chat_id, [prompt.message_id])
            return
        if user_id in h._active_user_downloads:
            await h._safe_answer_query(query, h.t(lang, "download_busy_user"), show_alert=True)
            return
        await h._safe_answer_query(query)
        if act == "ai":
            clear_mode(user_id)
            await _start_derived(message, update.effective_user, context, user_id, lang, token, "cover_ai")
        else:
            clear_mode(user_id)
            rec["design_title"] = ""
            await _start_derived(message, update.effective_user, context, user_id, lang, token, "cover_design")
        return

    await h._safe_answer_query(query, h.t(lang, "invalid_option"))


def _prepare_upload(path: Path):
    from app.covers import Cover, CoverError, image_info, MAX_PIXELS
    from PIL import Image

    if not path.is_file() or path.stat().st_size <= 0:
        raise CoverError("Empty image")
    if path.stat().st_size > TELEGRAM_DOWNLOAD_LIMIT:
        raise CoverError("Image exceeds size limit")
    w, hgt, fmt = image_info(path)
    if w * hgt > MAX_PIXELS:
        raise CoverError("Image is too large")
    exts = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}
    if fmt not in exts:
        out = path.with_name("upload_converted.png")
        with Image.open(path) as im:
            im.convert("RGB").save(out, "PNG")
        out.replace(path)
        fmt = "PNG"
    else:
        # Fully decode once to reject truncated or corrupt uploads.
        with Image.open(path) as im:
            im.load()
    final = path.with_suffix(exts[fmt])
    path.replace(final)
    return Cover(final, w, hgt)


async def _load_source(context, rec: dict, tmp: Path, user_id) -> Path:
    dest = tmp / ("source" + (rec.get("suffix") or ".jpg"))
    size = rec.get("size") or 0
    if rec.get("file_id") and size <= 20 * 1024 * 1024:
        try:
            f = await context.bot.get_file(rec["file_id"])
            await f.download_to_drive(custom_path=str(dest))
            if dest.is_file() and dest.stat().st_size > 0:
                return dest
        except Exception as exc:
            logger.info("Could not reload cover from Telegram: %s", type(exc).__name__)
    from app.covers import download_covers, CoverError
    if rec.get("uploaded"):
        original = rec.get("original_file_id")
        if original and original != rec.get("file_id") and (rec.get("original_size") or 0) <= TELEGRAM_DOWNLOAD_LIMIT:
            try:
                fallback = tmp / "original_upload.img"
                f = await context.bot.get_file(original)
                await f.download_to_drive(custom_path=str(fallback))
                return (await asyncio.to_thread(_prepare_upload, fallback)).path
            except Exception as exc:
                logger.info("Could not reload uploaded image from Telegram: %s", type(exc).__name__)
        raise CoverError("Could not download the uploaded image")
    result = await asyncio.to_thread(download_covers, rec["url"], tmp / "refetch", user_id)
    idx = rec.get("index", 0)
    if idx >= len(result.items):
        raise CoverError("Original cover is no longer available")
    return result.items[idx].path


def _caption(lang: str, media_type: str, c, index: int, total: int) -> str:
    from app.i18n import user_delivery_caption
    dims = f"{c.width}×{c.height}"
    if media_type == "cover_ai":
        head = f"✨ تصویر بهبودیافته با هوش مصنوعی | AI enhanced — {dims}"
    elif media_type == "cover_design":
        head = f"🎨 تامنیل ساخته‌شده | Designed thumbnail — {dims}"
    else:
        counter = f" ({index}/{total})" if total > 1 else ""
        head = f"🖼️ کاور اصلی | Original cover{counter} — {dims}"
    text = head + NL + NL + user_delivery_caption(lang)
    if len(text.encode("utf-16-le")) // 2 > 1024:
        text = head + NL + NL + user_delivery_caption(lang).encode("utf-16-le")[:1800].decode("utf-16-le", "ignore")
    return text


def _with_hint(caption: str, hint: str) -> str:
    head, sep, rest = caption.partition(NL + NL)
    text = head + NL + NL + hint + sep + rest
    if len(text.encode("utf-16-le")) // 2 <= 1024:
        return text
    # Keep the instructions above the buttons even if an older caption is long.
    return (head + NL + NL + hint).encode("utf-16-le")[:2048].decode("utf-16-le", "ignore")


async def process(query, context, url: str, media_type: str, quality: str, lang: str) -> None:
    from app import handlers as h
    from app.covers import Cover, download_covers, CoverError
    from app.cover_ai import AIUnavailable, upscale

    if not is_cover_tool_enabled():
        await h.safe_edit_message_text(query, DISABLED)
        return

    chat_id = query.message.chat_id
    user = getattr(query, "from_user", None)
    user_id = getattr(user, "id", None)
    tmp = Path(tempfile.mkdtemp(prefix="tgcover_"))
    ticket = None
    monitor = None
    job = None
    ok = False
    sent_ids = []
    archived = False
    archive_text = h.archive_caption_with_downloader(h.archive_caption(lang), user)
    queued_at = time.monotonic()
    try:
        initial_status = "🖼️ در حال دریافت عکس…" if media_type == "cover" and (url or "").startswith(UPLOAD_PREFIX) else _status(media_type)
        await h.safe_edit_message_text(query, initial_status)
        # Unique key: covers are not served from the generic file cache.
        key = (h._normalize_cache_url(url), media_type, secrets.token_hex(6))
        ticket, served = await h._queue_acquire_turn(query, context, lang, url, key, cobalt_override=False)
        if served:
            return
        async with h.download_semaphore:
            monitor = h.request_monitor.begin(context.bot, url, media_type, "original" if media_type == "cover" else "best",
                                              user, queue_wait=time.monotonic() - queued_at)
            job = h.jobstate.start_job(tmp, user_id, url)
            job.set_stage("downloading")
            title = ""
            uploaded = (url or "").startswith(UPLOAD_PREFIX)
            if media_type == "cover" and uploaded:
                rec = _record_get(quality)
                if not rec or rec["user_id"] != user_id or not rec.get("uploaded"):
                    raise CoverError("Cover session expired")
                title = rec.get("title") or ""
                src = await _load_source(context, rec, tmp, user_id)
                items = [await asyncio.to_thread(_prepare_upload, src)]
            elif media_type == "cover":
                result = await asyncio.to_thread(download_covers, url, tmp, user_id)
                items = result.items
                title = result.title
            else:
                rec = _record_get(quality)
                if not rec or rec["user_id"] != user_id:
                    raise CoverError("Cover session expired")
                title = rec.get("title") or ""
                src = await _load_source(context, rec, tmp, user_id)
                job.set_stage("processing")
                h.request_monitor.safe(monitor, "set_stage", "processing")
                if media_type == "cover_ai":
                    path, w, ht, _provider = await asyncio.to_thread(upscale, src, tmp / "enhanced")
                else:
                    from app.cover_design import make_thumbnail
                    from app import cover_edits
                    revision = rec.get("revision_op")
                    if revision:
                        previous = _latest_thumbnail(rec, user_id)
                        if revision == "again":
                            params = cover_edits.another(previous)
                        else:
                            params = cover_edits.apply(previous, rec.get("edit_changes") or {})
                        path, w, ht = await asyncio.to_thread(cover_edits.render, src, tmp / "thumbnail.jpg", params)
                        lineage = rec["lineage"]
                    else:
                        design_title = rec.get("design_title", "")
                        params = cover_edits.initial(design_title)
                        lineage = secrets.token_urlsafe(9)
                        path, w, ht = await asyncio.to_thread(make_thumbnail, src, tmp / "thumbnail.jpg", design_title)
                items = [Cover(path, w, ht)]
            if not items:
                raise CoverError("No cover image found")
            if h.jobstate.is_aborted_for_path(tmp):
                raise h.jobstate.DownloadAborted("cover job aborted")

            h.jobstate.stage(job, "uploading")
            h.request_monitor.safe(monitor, "set_stage", "upload")
            h.request_monitor.safe(monitor, "set_size", sum(c.path.stat().st_size for c in items))
            h.resume.check_shutdown_before_delivery()
            for i, c in enumerate(items, 1):
                token = None
                markup = None
                if media_type != "cover_design":
                    extra = {}
                    if uploaded:
                        extra = dict(uploaded=True, upload_title=rec.get("upload_title", ""),
                                     original_file_id=rec.get("original_file_id"), original_size=rec.get("original_size", 0))
                    token = _record_new(user_id=user_id, url=url, title=title, index=i - 1 if media_type == "cover" else rec.get("index", 0),
                                        suffix=c.path.suffix.lower(), size=c.path.stat().st_size, file_id=None, **extra)
                    markup = result_keyboard(token)
                else:
                    source_fields = {
                        k: rec[k] for k in (
                            "user_id", "url", "title", "index", "suffix", "size", "file_id",
                            "uploaded", "upload_title", "original_file_id", "original_size"
                        ) if k in rec
                    }
                    source_fields.setdefault("url", url)
                    thumb_token = _record_new(**source_fields, is_thumbnail=True,
                                              lineage=lineage, params=dict(params))
                    markup = thumbnail_keyboard(thumb_token)
                prefix = {"cover": "cover", "cover_ai": "cover_ai", "cover_design": "thumbnail"}[media_type]
                filename = f"RadoSave_{prefix}_{i}{c.path.suffix.lower()}"
                caption = _caption(lang, media_type, c, i, len(items))
                headline = rec.get("upload_title", "") if uploaded else ""
                title_hint = f"تیتر تامنیل: «{headline}»" if headline else "برای تامنیل بعد از زدن دکمه، تیترش رو ازت می‌پرسم."
                if media_type == "cover":
                    if uploaded:
                        caption = caption.replace("🖼️ کاور اصلی | Original cover", "🖼️ عکس ارسالی | Uploaded image", 1)
                    hint = UPLOAD_HELP + NL + title_hint
                elif media_type == "cover_ai":
                    hint = "برای ساخت تامنیل از این عکس، دکمه «🎨 ساخت تامنیل» رو بزن، یا یه عکس یا لینک دیگه بفرست."
                    if headline:
                        hint += NL + title_hint
                else:
                    hint = "برای طرح متفاوت «🔄 نسخه دیگه» و برای عوض کردن تیتر، رنگ یا چیدمان «✏️ تغییر یا ویرایش» رو بزن."
                caption = _with_hint(caption, hint)

                async def send(c=c, filename=filename, caption=caption, markup=markup):
                    with c.path.open("rb") as fh:
                        return await context.bot.send_document(
                            chat_id=chat_id, document=fh, filename=filename, caption=caption,
                            reply_markup=markup, parse_mode=None, read_timeout=180, write_timeout=180,
                        )
                sent = await h.tg_retry(send, what="send cover document")
                mid = h._msg_id(sent)
                if isinstance(mid, int):
                    sent_ids.append(mid)
                    await h.resume.mark_delivered(context.bot)
                if media_type == "cover_design":
                    _last_thumbnails[user_id] = {"lineage": lineage, "params": dict(params)}
                    _last_thumbnails.move_to_end(user_id)
                    while len(_last_thumbnails) > _MAX_RECORDS:
                        _last_thumbnails.popitem(last=False)
                if token:
                    doc = getattr(sent, "document", None)
                    _records[token]["file_id"] = getattr(doc, "file_id", None)

            await h.mirror_small_files_to_archive(context, chat_id, sent_ids, archive_text)
            archived = True
            h._schedule_auto_delete_many(context.bot, chat_id, sent_ids)
            ok = True
            try:
                await query.message.delete()
            except Exception:
                h._schedule_auto_delete_many(context.bot, chat_id, [h._msg_id(query.message)])
    except asyncio.CancelledError:
        raise
    except h.resume.InterruptedByShutdown:
        raise
    except Exception as exc:
        logger.warning("Cover request failed (%s): %s", media_type, type(exc).__name__)
        if not ok:
            h.request_monitor.safe(monitor, "report_failure", exc)
        if isinstance(exc, AIUnavailable):
            text = AI_UNAVAILABLE
        elif isinstance(exc, CoverError) and "expired" in str(exc).lower():
            text = EXPIRED
        elif (url or "").startswith(UPLOAD_PREFIX) and media_type == "cover":
            text = "⚠️ نتونستم این عکس رو پردازش کنم. لطفاً یه عکس سالم با فرمت JPG، PNG یا WEBP بفرستید."
        elif media_type == "cover_design":
            text = bi("⚠️ ساخت تامنیل ناموفق بود. لطفاً دوباره تلاش کنید.", "⚠️ Could not create the thumbnail. Please try again.")
        else:
            text = bi(
                "⚠️ دریافت کاور ناموفق بود. ممکن است پست خصوصی، حذف‌شده یا بدون تصویر باشد.",
                "⚠️ Could not get the cover. The post may be private, deleted, or have no image.",
            )
        try:
            await h.safe_edit_message_text(query, text)
            h._schedule_auto_delete_many(context.bot, chat_id, [h._msg_id(query.message)])
        except Exception:
            pass
    finally:
        if sent_ids and not archived:
            try:
                await h.mirror_small_files_to_archive(context, chat_id, sent_ids, archive_text)
            except Exception:
                pass
            h._schedule_auto_delete_many(context.bot, chat_id, sent_ids)
        h.request_monitor.safe(monitor, "finish", ok)
        if ticket is not None:
            ticket.release(ok)
        h.jobstate.end_job(job)
        shutil.rmtree(tmp, ignore_errors=True)
