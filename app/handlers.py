import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import yt_dlp
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

from app.config import (
    ALLOWED_USER_IDS,
    MAX_CONCURRENT_DOWNLOADS,
    TELEGRAM_MAX_BYTES,
)
from app.downloader import (
    VIDEO_EXTS,
    compress_audio_to_limit,
    compress_video_to_limit,
    download_audio,
    download_video,
    probe_media,
)
from app.i18n import DEFAULT_LANG, SUPPORTED_LANGS, t
from app.keyboards import language_keyboard, media_type_keyboard, video_quality_keyboard
from app.storage import LinkStore, UserLangStore

logger = logging.getLogger("tg-downloader-bot.handlers")

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
link_store = LinkStore()
lang_store = UserLangStore(os.getenv("USER_LANGS_FILE", "/app/data/user_langs.json"))
download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)


def is_authorized(user_id: Optional[int]) -> bool:
    if not ALLOWED_USER_IDS:
        return True
    return user_id in ALLOWED_USER_IDS


def get_user_lang(user_id: Optional[int]) -> str:
    return lang_store.get(user_id, fallback=DEFAULT_LANG)


def extract_url(text: str) -> Optional[str]:
    match = URL_REGEX.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,)!?؟،»")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id if update.effective_user else None
    if not update.effective_message or not is_authorized(user_id):
        return

    lang = get_user_lang(user_id)
    await update.effective_message.reply_text(
        t(lang, "start"),
        parse_mode="Markdown",
        reply_markup=language_keyboard(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id if update.effective_user else None
    if not update.effective_message or not is_authorized(user_id):
        return

    lang = get_user_lang(user_id)
    await update.effective_message.reply_text(t(lang, "help"))


async def lang_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id if update.effective_user else None
    if not update.effective_message or not is_authorized(user_id):
        return

    lang = get_user_lang(user_id)
    await update.effective_message.reply_text(
        t(lang, "choose_lang"),
        reply_markup=language_keyboard(),
    )


async def handle_link_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.text:
        return

    user_id = update.effective_user.id if update.effective_user else None
    lang = get_user_lang(user_id)
    if not is_authorized(user_id):
        await message.reply_text(t(lang, "unauthorized"))
        return

    url = extract_url(message.text)
    if not url:
        await message.reply_text(t(lang, "invalid_url"))
        return

    token = link_store.put(url=url, user_id=user_id or 0)
    await message.reply_text(
        t(lang, "choose_type"),
        reply_markup=media_type_keyboard(token, lang),
        reply_to_message_id=message.message_id,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    user_id = update.effective_user.id if update.effective_user else 0
    lang = get_user_lang(user_id)
    if not is_authorized(user_id):
        await query.answer(t(lang, "unauthorized_alert"), show_alert=True)
        return

    parts = query.data.split(":")
    action = parts[0]

    # تغییر زبان (فارسی / انگلیسی)
    if action == "lang" and len(parts) == 2 and parts[1] in SUPPORTED_LANGS:
        new_lang = parts[1]
        lang_store.set(user_id, new_lang)
        await query.answer("✅")
        await query.edit_message_text(
            f"{t(new_lang, 'lang_updated')}\n\n{t(new_lang, 'start')}",
            parse_mode="Markdown",
            reply_markup=language_keyboard(),
        )
        return

    if action == "cancel" and len(parts) == 2:
        token = parts[1]
        item = link_store.get(token)
        if item and item.user_id != user_id:
            await query.answer(t(lang, "not_your_button"), show_alert=True)
            return
        link_store.pop(token)
        await query.answer(t(lang, "cancelled_alert"))
        await query.edit_message_text(t(lang, "cancelled_msg"))
        return

    if action == "back" and len(parts) == 2:
        token = parts[1]
        item = link_store.get(token)
        if not item:
            await query.answer(t(lang, "expired_alert"), show_alert=True)
            await query.edit_message_text(t(lang, "expired_msg"))
            return
        if item.user_id != user_id:
            await query.answer(t(lang, "not_your_button"), show_alert=True)
            return
        await query.answer()
        await query.edit_message_text(
            t(lang, "choose_type"),
            reply_markup=media_type_keyboard(token, lang),
        )
        return

    if action == "type" and len(parts) == 3:
        media_type, token = parts[1], parts[2]
        item = link_store.get(token)
        if not item:
            await query.answer(t(lang, "expired_alert"), show_alert=True)
            await query.edit_message_text(t(lang, "expired_msg"))
            return
        if item.user_id != user_id:
            await query.answer(t(lang, "not_your_button"), show_alert=True)
            return

        if media_type == "video":
            await query.answer()
            await query.edit_message_text(
                t(lang, "choose_quality"),
                reply_markup=video_quality_keyboard(token, lang),
            )
            return

        if media_type in {"voice", "audio"}:
            link_store.pop(token)
            await query.answer(t(lang, "starting_audio"))
            await _process_download(
                query=query,
                context=context,
                url=item.url,
                media_type=media_type,
                quality="audio",
                lang=lang,
            )
            return

    if action == "dl" and len(parts) == 4:
        _, media_type, quality, token = parts
        item = link_store.pop(token)
        if not item:
            await query.answer(t(lang, "expired_alert"), show_alert=True)
            await query.edit_message_text(t(lang, "expired_msg"))
            return
        if item.user_id != user_id:
            link_store._items[token] = item
            await query.answer(t(lang, "not_your_button"), show_alert=True)
            return

        await query.answer(t(lang, "starting_download"))
        await _process_download(
            query=query,
            context=context,
            url=item.url,
            media_type=media_type,
            quality=quality,
            lang=lang,
        )
        return

    await query.answer(t(lang, "invalid_option"))


async def _process_download(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    media_type: str,
    quality: str,
    lang: str,
) -> None:
    chat_id = query.message.chat_id
    quality_label = t(lang, f"q_label_{quality}")

    if media_type == "video":
        await query.edit_message_text(t(lang, "downloading_video", quality=quality_label))
    elif media_type == "voice":
        await query.edit_message_text(t(lang, "downloading_voice"))
    else:
        await query.edit_message_text(t(lang, "downloading_audio"))

    tmp_dir = Path(tempfile.mkdtemp(prefix="tgdl_"))

    try:
        async with download_semaphore:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

            if media_type == "video":
                file_path, title = await asyncio.to_thread(download_video, url, tmp_dir, quality)
            else:
                file_path, title = await asyncio.to_thread(
                    download_audio, url, tmp_dir, media_type == "voice"
                )

            file_size = file_path.stat().st_size
            ext = file_path.suffix.lower()

            if file_size > TELEGRAM_MAX_BYTES:
                if media_type == "video" and ext in VIDEO_EXTS:
                    await query.edit_message_text(t(lang, "compressing_video"))
                    max_h = int(quality) if quality.isdigit() else None
                    file_path = await asyncio.to_thread(
                        compress_video_to_limit, file_path, tmp_dir, max_h
                    )
                else:
                    await query.edit_message_text(t(lang, "compressing_audio"))
                    file_path = await asyncio.to_thread(
                        compress_audio_to_limit, file_path, tmp_dir, media_type == "voice"
                    )

                file_size = file_path.stat().st_size
                if file_size > TELEGRAM_MAX_BYTES:
                    await query.edit_message_text(t(lang, "still_too_large"))
                    return

            await query.edit_message_text(t(lang, "uploading"))
            caption = title[:1000] if title else None
            meta = await asyncio.to_thread(probe_media, file_path)

            if media_type == "video" and file_path.suffix.lower() in VIDEO_EXTS:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
                with file_path.open("rb") as f:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=f,
                        caption=caption,
                        supports_streaming=True,
                        duration=meta.get("duration"),
                        width=meta.get("width"),
                        height=meta.get("height"),
                        read_timeout=180,
                        write_timeout=180,
                        connect_timeout=60,
                    )
            elif media_type == "voice":
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
                with file_path.open("rb") as f:
                    await context.bot.send_voice(
                        chat_id=chat_id,
                        voice=f,
                        caption=caption,
                        duration=meta.get("duration"),
                        read_timeout=180,
                        write_timeout=180,
                    )
            elif media_type == "audio":
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
                with file_path.open("rb") as f:
                    await context.bot.send_audio(
                        chat_id=chat_id,
                        audio=f,
                        caption=caption,
                        title=title[:64] if title else None,
                        duration=meta.get("duration"),
                        read_timeout=180,
                        write_timeout=180,
                    )
            else:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
                with file_path.open("rb") as f:
                    await context.bot.send_document(
                        chat_id=chat_id,
                        document=f,
                        caption=caption,
                        read_timeout=180,
                        write_timeout=180,
                    )

            await query.message.delete()

    except yt_dlp.utils.DownloadError as exc:
        logger.warning("yt-dlp DownloadError for %s: %s", url, exc)
        err_text = str(exc).lower()
        if "private" in err_text or "login" in err_text or "sign in" in err_text:
            user_err = t(lang, "err_private")
        elif "file is larger than max-filesize" in err_text:
            user_err = t(lang, "err_max_size")
        else:
            user_err = t(lang, "err_download_failed")
        await query.edit_message_text(user_err)
    except subprocess.TimeoutExpired:
        logger.error("ffmpeg timeout for %s", url)
        await query.edit_message_text(t(lang, "err_timeout"))
    except Exception as exc:
        logger.exception("Unexpected error processing %s: %s", url, exc)
        await query.edit_message_text(t(lang, "err_unexpected"))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
