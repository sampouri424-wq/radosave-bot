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

from app.config import can_use_covers

logger = logging.getLogger("tg-downloader-bot.handlers")

MEDIA_TYPES = {"cover", "cover_ai", "cover_design"}
NL = chr(10)


def bi(fa: str, en: str) -> str:
    return fa + NL + NL + en


PROMPT = bi(
    "🖼️ کاور ویدیو" + NL + "لینک پست یا ویدیو را از هر پلتفرم پشتیبانی‌شده بفرستید تا کاور یا عکس آن را با بالاترین کیفیت، به‌صورت فایل بدون فشرده‌سازی بفرستم.",
    "🖼️ Video Cover / Thumbnail" + NL + "Send a post or video link from any supported platform. I'll send its cover or images at the highest available resolution as an uncompressed document.",
)
ADMIN_ONLY = bi(
    "⛔️ ابزار کاور ویدیو فعلاً فقط برای ادمین فعال است.",
    "⛔️ The video cover tool is currently admin-only.",
)
AI_UNAVAILABLE = bi(
    "⚠️ بهبود با هوش مصنوعی فعلاً در دسترس نیست. لطفاً کمی بعد دوباره تلاش کنید.",
    "⚠️ AI enhancement is currently unavailable. Please try again a little later.",
)
EXPIRED = bi(
    "⌛ این دکمه منقضی شده است. لطفاً دوباره از ابزار «کاور ویدیو» استفاده کنید.",
    "⌛ This button has expired. Please use the video cover tool again.",
)
TITLE_PROMPT = bi(
    "🎨 عنوانی را که می‌خواهید روی تامنیل نوشته شود بفرستید (حداکثر ۱۰۰ کاراکتر)، یا دکمه «بدون عنوان» را بزنید.",
    "🎨 Send the title you want on the thumbnail (up to 100 characters), or tap «No title».",
)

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


def title_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("بدون عنوان | No title", callback_data=f"cover:notitle:{token}"),
        InlineKeyboardButton("لغو | Cancel", callback_data="cover:cancel"),
    ]])


def _status(media_type: str) -> str:
    if media_type == "cover_ai":
        return bi("✨ در حال بهبود تصویر با هوش مصنوعی...", "✨ Enhancing the image with AI...")
    if media_type == "cover_design":
        return bi("🎨 در حال ساخت تامنیل...", "🎨 Creating the thumbnail...")
    return bi("🖼️ در حال دریافت کاور با بالاترین کیفیت...", "🖼️ Fetching the highest-resolution cover...")


async def handle_message(update, context, user_id: int, url: Optional[str], lang: str) -> bool:
    """Handle a text message when the user is in the cover tool. Return True if consumed."""
    from app import handlers as h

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
        from app.cover_design import clean_title
        title = clean_title(message.text or "")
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

    if act in {"ai", "design", "notitle"} and len(parts) == 3:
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


async def process(query, context, url: str, media_type: str, quality: str, lang: str) -> None:
    from app import handlers as h
    from app.covers import Cover, download_covers, CoverError
    from app.cover_ai import AIUnavailable, upscale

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
        await h.safe_edit_message_text(query, _status(media_type))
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
            if media_type == "cover":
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
                    design_title = rec.get("design_title", "")
                    path, w, ht = await asyncio.to_thread(make_thumbnail, src, tmp / "thumbnail.jpg", design_title)
                items = [Cover(path, w, ht)]
            if not items:
                raise CoverError("No cover image found")
            if h.jobstate.is_aborted_for_path(tmp):
                raise h.jobstate.DownloadAborted("cover job aborted")

            h.jobstate.stage(job, "uploading")
            h.request_monitor.safe(monitor, "set_stage", "upload")
            h.request_monitor.safe(monitor, "set_size", sum(c.path.stat().st_size for c in items))
            for i, c in enumerate(items, 1):
                token = None
                markup = None
                if media_type != "cover_design":
                    token = _record_new(user_id=user_id, url=url, title=title, index=i - 1 if media_type == "cover" else rec.get("index", 0),
                                        suffix=c.path.suffix.lower(), size=c.path.stat().st_size, file_id=None)
                    markup = result_keyboard(token)
                prefix = {"cover": "cover", "cover_ai": "cover_ai", "cover_design": "thumbnail"}[media_type]
                filename = f"RadoSave_{prefix}_{i}{c.path.suffix.lower()}"
                caption = _caption(lang, media_type, c, i, len(items))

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
    except Exception as exc:
        logger.warning("Cover request failed (%s): %s", media_type, type(exc).__name__)
        if not ok:
            h.request_monitor.safe(monitor, "report_failure", exc)
        if isinstance(exc, AIUnavailable):
            text = AI_UNAVAILABLE
        elif isinstance(exc, CoverError) and "expired" in str(exc).lower():
            text = EXPIRED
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
