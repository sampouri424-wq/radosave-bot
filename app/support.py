"""سیستم تیکت پشتیبانی دوزبانه (فارسی / انگلیسی) — کاملاً رایگان، بدون سرویس جانبی.

جریان کاربر:
  دکمه «پشتیبانی» در منوی اصلی یا دستور /support -> کاربر در حالت awaiting_support قرار می‌گیرد
  (در context.user_data) و پیام راهنما + دکمه بازگشت/لغو می‌بیند.
  پیام بعدی کاربر (متن، عکس، ویدیو، ویس، فایل و ...) به‌صورت تیکت برای ADMIN_CHAT_ID فرستاده می‌شود.

جریان ادمین:
  ادمین روی پیام تیکت (یا پیام محتوای آن) ریپلای می‌کند -> پاسخ برای کاربر فرستاده می‌شود.
  مقصد از نگاشت درون‌حافظه‌ای، یا بعد از ری‌استارت از برچسب [#UID:<user_id>] در متن/کپشن پیام
  ریپلای‌شده (یا هدر تیکتی که محتوای کاربر به آن ریپلای شده) پیدا می‌شود.
"""
from __future__ import annotations

import html
import logging
import re
import threading
from collections import OrderedDict
from typing import Optional

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import ADMIN_CHAT_ID
from app.i18n import DEFAULT_LANG, t
from app.keyboards import back_to_menu_keyboard, platform_keyboard, support_cancel_keyboard

logger = logging.getLogger("tg-downloader-bot.support")

AWAITING_KEY = "awaiting_support"
_UID_RE = re.compile(r"\[#UID:(-?\d+)\]")
_TICKET_MAP_MAX = 2000

# admin_message_id -> (user_chat_id, user_lang, header_message_id)
_ticket_map: "OrderedDict[int, tuple[int, str, int]]" = OrderedDict()
_ticket_lock = threading.Lock()

_CAPTION_MEDIA = ("photo", "video", "document", "audio", "voice", "animation")


def _map_put(admin_msg_id: int, user_chat_id: int, user_lang: str, header_id: int) -> None:
    with _ticket_lock:
        _ticket_map[admin_msg_id] = (user_chat_id, user_lang, header_id)
        _ticket_map.move_to_end(admin_msg_id)
        while len(_ticket_map) > _TICKET_MAP_MAX:
            _ticket_map.popitem(last=False)


def _map_get(admin_msg_id: int) -> Optional[tuple[int, str, int]]:
    with _ticket_lock:
        return _ticket_map.get(admin_msg_id)


def parse_uid_tag(*texts: Optional[str]) -> Optional[int]:
    """استخراج [#UID:<id>] از متن یا کپشن."""
    for text in texts:
        if not text:
            continue
        m = _UID_RE.search(text)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                continue
    return None


def _is_awaiting(context) -> bool:
    data = getattr(context, "user_data", None)
    return bool(data and data.get(AWAITING_KEY))


def _set_awaiting(context, value: bool) -> None:
    data = getattr(context, "user_data", None)
    if data is None:
        return
    if value:
        data[AWAITING_KEY] = True
    else:
        data.pop(AWAITING_KEY, None)


def clear_support_state(context) -> None:
    _set_awaiting(context, False)


def is_awaiting_support(context) -> bool:
    return _is_awaiting(context)


def _user_lang(user_id: Optional[int]) -> str:
    from app.handlers import get_user_lang
    return get_user_lang(user_id)


def _authorized(user_id: Optional[int]) -> bool:
    from app.handlers import is_authorized
    return is_authorized(user_id)


# ---------- ورود به حالت پشتیبانی ----------
async def _open_support(message, context, user_id: Optional[int], lang: str, edit: bool) -> None:
    _set_awaiting(context, True)
    text = t(lang, "support_prompt")
    markup = support_cancel_keyboard(lang)
    if edit:
        from app.handlers import safe_edit_message_text
        # message در این حالت خود query است
        await safe_edit_message_text(message, text, reply_markup=markup)
    else:
        await message.reply_text(text, reply_markup=markup)


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user_id = update.effective_user.id if update.effective_user else None
    if not message:
        return
    lang = _user_lang(user_id)
    if not _authorized(user_id):
        await message.reply_text(t(lang, "unauthorized"))
        return
    await _open_support(message, context, user_id, lang, edit=False)


async def support_open_callback(query, context, user_id: Optional[int], lang: str) -> None:
    from app.handlers import _safe_answer_query
    await _safe_answer_query(query)
    await _open_support(query, context, user_id, lang, edit=True)


async def support_cancel_callback(query, context, user_id: Optional[int], lang: str) -> None:
    """بازگشت / لغو از صفحه پشتیبانی: خروج از حالت awaiting_support و برگشت به منوی اصلی."""
    from app.handlers import _safe_answer_query, safe_edit_message_text
    clear_support_state(context)
    await _safe_answer_query(query)
    await safe_edit_message_text(query, t(lang, "platform_menu"), reply_markup=platform_keyboard(lang, user_id))


# ---------- ارسال تیکت به ادمین ----------
def _ticket_header(user, chat_id: int, lang: str) -> str:
    name = html.escape(getattr(user, "full_name", None) or getattr(user, "first_name", None) or "-")
    username = getattr(user, "username", None)
    uname = f"@{html.escape(username)}" if username else "—"
    uid = getattr(user, "id", None) or chat_id
    lang_label = "فارسی (fa)" if lang == "fa" else "English (en)"
    return (
        "🎫 <b>تیکت پشتیبانی جدید / New support ticket</b>\n"
        f"👤 نام / Name: {name}\n"
        f"🔗 یوزرنیم / Username: {uname}\n"
        f"🆔 User ID: <code>{uid}</code>\n"
        f"🌐 زبان / Language: {lang_label}\n\n"
        "↩️ برای پاسخ به کاربر، مستقیم روی همین پیام (یا پیام بعدیِ آن) ریپلای کنید.\n"
        "↩️ To answer the user, reply directly to this message (or the one right after it).\n"
        f"[#UID:{chat_id}]"
    )


def _has_caption_media(message) -> bool:
    return any(getattr(message, attr, None) for attr in _CAPTION_MEDIA)


def _support_video(message):
    from pathlib import Path
    from app.gallery_video import VIDEO_EXTS
    for name in ("video", "video_note", "animation"):
        media = getattr(message, name, None)
        if media is not None:
            return media
    doc = getattr(message, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", None) or ""
        filename = getattr(doc, "file_name", None) or ""
        if str(mime).startswith("video/") or Path(str(filename)).suffix.lower() in VIDEO_EXTS:
            return doc
    return None


async def _send_support_video(context, message, chat_id, **kwargs):
    import asyncio
    import tempfile
    from pathlib import Path
    from app import gallery_video, mtproto_uploader
    from app.config import BOT_API_MAX_BYTES, is_mtproto_enabled, effective_max_bytes

    media = _support_video(message)
    if media is None:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="tgsu_") as directory:
            suffix = Path(str(getattr(media, "file_name", None) or "")).suffix.lower() or ".mp4"
            if suffix not in gallery_video.VIDEO_EXTS:
                suffix = ".bin"
            source = Path(directory) / ("support" + suffix)
            size = getattr(media, "file_size", None) or 0
            if size <= 20 * 1024 * 1024:
                tg_file = await context.bot.get_file(media.file_id)
                await tg_file.download_to_drive(custom_path=str(source))
            elif is_mtproto_enabled():
                client = await mtproto_uploader.get_client()
                original = await client.get_messages(message.chat_id, ids=message.message_id)
                if original is None:
                    raise gallery_video.GalleryVideoError("Support video is no longer available")
                await client.download_media(original, file=str(source))
            else:
                raise gallery_video.GalleryVideoError("Support video exceeds the Telegram download limit")
            prepared = await gallery_video.prepare_async(source)
            if prepared is None:
                raise gallery_video.GalleryVideoError("Support video could not be converted")
            caption = kwargs.pop("caption", getattr(message, "caption", None))
            if prepared.path.stat().st_size > BOT_API_MAX_BYTES:
                if not is_mtproto_enabled() or prepared.path.stat().st_size > effective_max_bytes():
                    raise gallery_video.GalleryVideoError("Support video exceeds the Telegram upload limit")
                sent = await mtproto_uploader.send_large_file(
                    chat_id=chat_id, file_path=prepared.path, kind="video",
                    caption=caption or "", parse_mode=None)
                if isinstance(sent, (list, tuple)):
                    sent = sent[0]
                from types import SimpleNamespace
                return SimpleNamespace(message_id=getattr(sent, "id", None))
            with prepared.path.open("rb") as f:
                return await context.bot.send_video(
                    chat_id=chat_id, video=f, caption=caption,
                    **prepared.telegram_kwargs(), **kwargs,
                    read_timeout=180, write_timeout=180)
    except TelegramError:
        raise
    except Exception as exc:
        raise TelegramError(f"Could not deliver support video: {type(exc).__name__}") from exc


async def _copy_content(context, message, chat_id: int, header_id: int, kwargs: dict):
    sent = await _send_support_video(
        context, message, ADMIN_CHAT_ID,
        reply_to_message_id=header_id,
        allow_sending_without_reply=True,
        **kwargs,
    )
    if sent is not None:
        return sent
    return await context.bot.copy_message(
        chat_id=ADMIN_CHAT_ID,
        from_chat_id=chat_id,
        message_id=message.message_id,
        reply_to_message_id=header_id,
        allow_sending_without_reply=True,
        **kwargs,
    )


async def _deliver_ticket(message, context, user, lang: str) -> bool:
    chat_id = message.chat_id
    try:
        header = await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=_ticket_header(user, chat_id, lang),
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as exc:
        logger.warning("Could not send ticket header to admin: %s", exc)
        return False
    header_id = header.message_id
    _map_put(header_id, chat_id, lang, header_id)

    tag = f"[#UID:{chat_id}]"
    kwargs = {}
    if message.text:
        body = message.text
        if len(body) + len(tag) + 1 <= 4096:
            kwargs["text"] = f"{body}\n{tag}"
        # متن خیلی بلند: برچسب فقط در هدر است؛ ریپلای به محتوا از طریق reply_to_message هدر پیدا می‌شود
    elif _has_caption_media(message):
        cap = message.caption or ""
        if len(cap) + len(tag) + 1 <= 1024:
            kwargs["caption"] = f"{cap}\n{tag}" if cap else tag

    content_id = None
    try:
        if "text" in kwargs:
            # copy_message امکان جایگزینی متن ندارد؛ متن کاربر همراه برچسب UID دوباره فرستاده می‌شود
            copied = await context.bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=kwargs["text"],
                reply_to_message_id=header_id,
                allow_sending_without_reply=True,
            )
        else:
            copied = await _copy_content(context, message, chat_id, header_id, kwargs)
        content_id = copied.message_id
    except TelegramError as exc:
        logger.warning("Could not copy ticket content to admin: %s", exc)
        try:
            fallback = await context.bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=f"⚠️ محتوای پیام کاربر قابل کپی نبود.\n{tag}",
                reply_to_message_id=header_id,
                allow_sending_without_reply=True,
            )
            content_id = fallback.message_id
        except TelegramError:
            pass
    if content_id:
        _map_put(content_id, chat_id, lang, header_id)
        if "text" not in kwargs and "caption" not in kwargs:
            # استیکر، ویدیو مسیج و ... کپشن ندارند: یک پیام نشانگر با برچسب UID زیر آن فرستاده می‌شود
            try:
                marker = await context.bot.send_message(
                    chat_id=ADMIN_CHAT_ID,
                    text=f"⬆️ محتوای تیکت بالا / Ticket content above\n{tag}",
                    reply_to_message_id=content_id,
                    allow_sending_without_reply=True,
                )
                _map_put(marker.message_id, chat_id, lang, header_id)
            except TelegramError:
                pass
    return True


async def handle_support_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پیام کاربر در حالت awaiting_support -> تیکت برای ادمین."""
    message = update.effective_message
    if not message:
        return
    user = update.effective_user
    user_id = user.id if user else None
    lang = _user_lang(user_id)
    ok = await _deliver_ticket(message, context, user, lang)
    if not ok:
        await message.reply_text(t(lang, "support_failed"), reply_markup=support_cancel_keyboard(lang))
        return
    clear_support_state(context)
    await message.reply_text(t(lang, "support_sent"), reply_markup=back_to_menu_keyboard(lang))


# ---------- پاسخ ادمین ----------
def resolve_ticket_target(replied) -> Optional[tuple[int, str]]:
    """پیدا کردن (user_chat_id, user_lang) از پیام ریپلای‌شده ادمین."""
    if replied is None:
        return None
    entry = _map_get(replied.message_id)
    if entry:
        return entry[0], entry[1]
    uid = parse_uid_tag(getattr(replied, "text", None), getattr(replied, "caption", None))
    if uid is None:
        # محتوای تیکت (مثلاً استیکر) که به هدر ریپلای شده؛ خود هدر در reply_to_message آن است
        parent = getattr(replied, "reply_to_message", None)
        if parent is not None:
            entry = _map_get(parent.message_id)
            if entry:
                return entry[0], entry[1]
            uid = parse_uid_tag(getattr(parent, "text", None), getattr(parent, "caption", None))
    if uid is None:
        return None
    return uid, _user_lang(uid)


async def handle_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.reply_to_message:
        return
    target = resolve_ticket_target(message.reply_to_message)
    if target is None:
        # ریپلای به پیامی که تیکت نیست: مثل پیام عادی پردازش شود
        if message.text and not message.text.startswith("/"):
            from app.handlers import handle_link_message
            await handle_link_message(update, context)
        elif message.document and _is_awaiting(context):
            await handle_support_message(update, context)
        elif not _is_awaiting(context) and await _cover_image(update, context):
            return
        elif message.document:
            from app.handlers import handle_cookie_document
            await handle_cookie_document(update, context)
        elif _is_awaiting(context):
            await handle_support_message(update, context)
        return
    user_chat_id, user_lang = target
    prefix = t(user_lang if user_lang in ("fa", "en") else DEFAULT_LANG, "support_reply_prefix")
    try:
        if message.text:
            body = message.text
            if len(prefix) + len(body) + 1 <= 4096:
                await context.bot.send_message(chat_id=user_chat_id, text=f"{prefix}\n{body}")
            else:
                await context.bot.send_message(chat_id=user_chat_id, text=prefix)
                await context.bot.copy_message(
                    chat_id=user_chat_id, from_chat_id=message.chat_id, message_id=message.message_id
                )
        else:
            await context.bot.send_message(chat_id=user_chat_id, text=prefix)
            sent_video = await _send_support_video(context, message, user_chat_id)
            if sent_video is None:
                await context.bot.copy_message(
                    chat_id=user_chat_id, from_chat_id=message.chat_id, message_id=message.message_id
                )
    except TelegramError as exc:
        logger.warning("Could not deliver admin reply to %s: %s", user_chat_id, exc)
        await message.reply_text("❌ ارسال پاسخ به کاربر ناموفق بود. / Could not deliver your reply.")
        return
    await message.reply_text("✅ پاسخ شما برای کاربر ارسال شد.")


async def _cover_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    from app.config import can_use_covers
    uid = getattr(update.effective_user, "id", None)
    if not uid or not can_use_covers(uid):
        return False
    from app import cover_handlers
    return await cover_handlers.handle_image_message(update, context)


# ---------- روتر پیام‌ها ----------
def _chat_id(update: Update) -> Optional[int]:
    chat = update.effective_chat
    return chat.id if chat else None


async def route_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers import handle_link_message, maybe_bind_archive_from_forward
    if await maybe_bind_archive_from_forward(update, context):
        return
    message = update.effective_message
    if message and _chat_id(update) == ADMIN_CHAT_ID and message.reply_to_message:
        await handle_admin_reply(update, context)
        return
    if _is_awaiting(context) and _chat_id(update) != ADMIN_CHAT_ID:
        await handle_support_message(update, context)
        return
    if _is_awaiting(context) and _chat_id(update) == ADMIN_CHAT_ID:
        # خود ادمین در حالت پشتیبانی پیام داده (ریپلای نیست) -> تیکت برای خودش
        await handle_support_message(update, context)
        return
    await handle_link_message(update, context)


async def route_document_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers import handle_cookie_document, maybe_bind_archive_from_forward
    if await maybe_bind_archive_from_forward(update, context):
        return
    message = update.effective_message
    if message and _chat_id(update) == ADMIN_CHAT_ID and message.reply_to_message:
        await handle_admin_reply(update, context)
        return
    if _is_awaiting(context):
        await handle_support_message(update, context)
        return
    if message and await _cover_image(update, context):
        return
    from app.handlers import in_subtitle_mode, handle_direct_video_message
    if message and update.effective_user and in_subtitle_mode(update.effective_user.id):
        doc = getattr(message, "document", None)
        if doc is not None:
            from app.downloader import VIDEO_EXTS
            from pathlib import Path
            mime = (getattr(doc, "mime_type", None) or "").lower()
            suffix = Path(getattr(doc, "file_name", None) or "").suffix.lower()
            if mime.startswith("video/") or suffix in VIDEO_EXTS:
                await handle_direct_video_message(update, context)
                return
    await handle_cookie_document(update, context)


async def route_media_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """عکس، ویدیو، ویس، صدا، استیکر و ... (قبلاً هندلری نداشت)."""
    from app.handlers import maybe_bind_archive_from_forward
    if await maybe_bind_archive_from_forward(update, context):
        return
    message = update.effective_message
    if message and _chat_id(update) == ADMIN_CHAT_ID and message.reply_to_message:
        await handle_admin_reply(update, context)
        return
    if _is_awaiting(context):
        await handle_support_message(update, context)
        return
    if message:
        if await _cover_image(update, context):
            return
        from app.handlers import in_subtitle_mode, handle_direct_video_message
        uid = update.effective_user.id if update.effective_user else None
        if uid and (message.video or getattr(message, "video_note", None)):
            from app import subtitle_edits
            subtitle_edits.clear(uid)
        if in_subtitle_mode(uid):
            if message.video or (getattr(message, "video_note", None) and not getattr(message, "animation", None)):
                await handle_direct_video_message(update, context)
                return
            from app.handlers import _subtitle_mode_reply, get_user_lang
            await _subtitle_mode_reply(message, uid, get_user_lang(uid))
            return
