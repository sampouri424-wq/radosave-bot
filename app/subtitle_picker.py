"""Choose the subtitle font and style before burning a new video."""
from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import secrets
import tempfile
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import subtitle_fonts as fonts, subtitle_prefs as prefs
from app.subtitles import SubtitleError

logger = logging.getLogger("tg-downloader-bot.subtitle-picker")
TIMEOUT = 30 * 60
_current: contextvars.ContextVar = contextvars.ContextVar("subtitle_picker", default=None)
_active: dict[str, "Picker"] = {}
_preview_ids: dict[str, str] = {}


class PickerCancelled(SubtitleError):
    pass


class Picker:
    def __init__(self, context, chat_id, user_id):
        self.context = context
        self.chat_id = chat_id
        self.user_id = user_id
        self.token = secrets.token_urlsafe(9)
        self.choice = prefs.get(user_id)
        self.event = asyncio.Event()
        self.cancelled = False
        self.message_id = None
        self.closed = False
        self.lock = asyncio.Lock()
        self.deadline = asyncio.get_running_loop().time() + TIMEOUT
        self.sender = asyncio.create_task(self._send())
        _active[self.token] = self

    def keyboard(self):
        def b(label, action):
            return InlineKeyboardButton(label, callback_data=f"subpick:{action}:{self.token}")

        rows = []
        styles = [("default", "پیش‌فرض"), ("cue", "⬜ Cue card"), ("cue_dark", "⬛ Cue card")]
        rows.append([
            b(("✅ " if self.choice["theme"] == key else "") + label, "s_" + key)
            for key, label in styles
        ])
        for key, f in fonts.FONTS.items():
            if key == "classic":
                continue
            mark = "✅ " if self.choice["font"] == key else ""
            rows.append([b(mark + f["label"] + " | " + f["en"], "f_" + key)])
        rows.append([b("✖️ لغو", "cancel")])
        return InlineKeyboardMarkup(rows)

    async def _send(self):
        from app import handlers as h, subtitle_edits as e
        text = (
            "استایل رو انتخاب کن (اختیاری)، بعد روی فونت بزن تا شروع بشه" + chr(10)
            + "⬜ کارت سفید | ⬛ کارت مشکی" + chr(10)
            + "در همین فاصله، آماده‌سازی ویدیو در پس‌زمینه انجام می‌شه."
        )
        font = self.choice["font"]
        bot = self.context.bot
        msg = None
        try:
            cached = _preview_ids.get(font)
            if cached:
                try:
                    msg = await bot.send_photo(chat_id=self.chat_id, photo=cached, caption=text,
                                               reply_markup=self.keyboard())
                except Exception as exc:
                    _preview_ids.pop(font, None)
                    logger.info("Cached font preview failed: %s", type(exc).__name__)
            if msg is None:
                with tempfile.TemporaryDirectory(prefix="tgsubpreview_") as td:
                    path = await asyncio.to_thread(e.font_preview, Path(td) / "preview.png", font)
                    with path.open("rb") as f:
                        msg = await bot.send_photo(chat_id=self.chat_id, photo=f, caption=text,
                                                   reply_markup=self.keyboard())
                photos = getattr(msg, "photo", None)
                if isinstance(photos, (tuple, list)) and photos:
                    fid = getattr(photos[-1], "file_id", None)
                    if isinstance(fid, str):
                        _preview_ids[font] = fid
        except Exception as exc:
            logger.warning("Initial font preview failed: %s", type(exc).__name__)
        if msg is None:
            msg = await bot.send_message(chat_id=self.chat_id, text=text, reply_markup=self.keyboard())
        self.message_id = h._msg_id(msg)
        return msg

    async def wait(self) -> dict:
        await asyncio.shield(self.sender)
        remaining = max(0, self.deadline - asyncio.get_running_loop().time())
        try:
            await asyncio.wait_for(self.event.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            self.cancelled = True
            raise PickerCancelled("زمان انتخاب فونت تمام شد. لطفاً ویدیو رو دوباره بفرست.", reason="picker_cancelled")
        if self.cancelled:
            raise PickerCancelled("ساخت زیرنویس لغو شد.", reason="picker_cancelled")
        from app import subtitle_edits
        if not subtitle_edits.allowed(self.user_id):
            raise PickerCancelled(subtitle_edits.DENIED, reason="picker_cancelled")
        return dict(self.choice)

    async def click(self, update, user_id):
        from app import handlers as h
        q = update.callback_query
        parts = (q.data or "").split(":")
        action = parts[1] if len(parts) == 3 else ""
        async with self.lock:
            if self.closed or self.event.is_set():
                await answer(q, "این انتخاب قبلاً ثبت شده یا منقضی شده.")
                return
            if action == "cancel":
                self.cancelled = True
                self.event.set()
                await answer(q, "ساخت زیرنویس لغو شد.")
                return

            is_font = action.startswith("f_") and action[2:] in fonts.FONTS and action[2:] != "classic"
            is_style = action.startswith("s_") and action[2:] in fonts.STYLES
            mid = q.message.message_id if getattr(q, "message", None) is not None and isinstance(
                getattr(q.message, "message_id", None), int) else self.message_id
            if self.message_id is None and mid:
                self.message_id = mid
            mid = self.message_id or mid

            if is_font or action == "start":
                if is_font:
                    self.choice["font"] = action[2:]
                label = fonts.FONTS[self.choice["font"]]["label"]
                await answer(q, f"✅ {label} انتخاب شد، در حال ساخت…")
                try:
                    prefs.set(user_id, self.choice)
                    if h._auto_delete_bot is None:
                        h._auto_delete_bot = self.context.bot
                    h._request_auto_delete_remote_sync()
                except Exception:
                    logger.exception("Could not save subtitle picker preference")
                self.event.set()
                logger.info("Subtitle picker confirmed: user=%s font=%s style=%s",
                            user_id, self.choice["font"], self.choice["theme"])
                if mid:
                    try:
                        await self.context.bot.edit_message_reply_markup(
                            chat_id=self.chat_id, message_id=mid, reply_markup=self.keyboard())
                    except Exception as exc:
                        if "not modified" not in str(exc).lower():
                            logger.warning("Could not mark selected subtitle font: %s", type(exc).__name__)
                # Lifecycle cleanup removes this message after the video finishes.
                return

            if is_style:
                key = action[2:]
                self.choice["theme"] = key
                await answer(q, f"✅ استایل {fonts.STYLES[key]} انتخاب شد")
            else:
                await answer(q, "این دکمه معتبر نیست.")
                return

            try:
                if not mid:
                    raise RuntimeError("picker message id missing")
                await self.context.bot.edit_message_reply_markup(
                    chat_id=self.chat_id, message_id=mid, reply_markup=self.keyboard())
            except Exception as exc:
                if "not modified" not in str(exc).lower():
                    logger.warning("Could not update subtitle picker; retrying: %s", type(exc).__name__)
                    try:
                        await self.context.bot.edit_message_caption(
                            chat_id=self.chat_id, message_id=mid,
                            caption="استایل رو انتخاب کن (اختیاری)، بعد روی فونت بزن تا شروع بشه",
                            reply_markup=self.keyboard())
                    except Exception as retry_exc:
                        logger.warning("Could not refresh subtitle picker: %s", type(retry_exc).__name__)
                        if getattr(q, "message", None) is not None:
                            try:
                                await self.context.bot.edit_message_text(
                                    chat_id=self.chat_id, message_id=mid,
                                    text="استایل رو انتخاب کن (اختیاری)، بعد روی فونت بزن تا شروع بشه",
                                    reply_markup=self.keyboard())
                            except Exception:
                                pass

    async def remove_message(self):
        from app import handlers as h
        mid = self.message_id
        self.message_id = None
        if mid:
            try:
                await self.context.bot.delete_message(chat_id=self.chat_id, message_id=mid)
            except Exception:
                try:
                    await self.context.bot.edit_message_reply_markup(
                        chat_id=self.chat_id, message_id=mid, reply_markup=None)
                except Exception:
                    h._schedule_auto_delete(self.context.bot, self.chat_id, mid)

    async def close(self):
        self.closed = True
        _active.pop(self.token, None)
        if not self.sender.done():
            try:
                await asyncio.wait_for(asyncio.shield(self.sender), timeout=5)
            except Exception:
                self.sender.cancel()
                await asyncio.gather(self.sender, return_exceptions=True)
        else:
            # Retrieve a sending exception if processing failed before waiting.
            await asyncio.gather(self.sender, return_exceptions=True)
        await self.remove_message()


def open_picker(context, chat_id, user_id) -> Picker:
    picker = Picker(context, chat_id, user_id)
    holder = _current.get()
    if holder is not None:
        holder["picker"] = picker
    return picker


def lifecycle(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        holder = {"picker": None}
        token = _current.set(holder)
        try:
            return await fn(*args, **kwargs)
        finally:
            picker = holder.get("picker")
            try:
                if picker is not None:
                    await picker.close()
            finally:
                _current.reset(token)
    return wrapper


async def answer(q, text: str, show_alert: bool = False) -> None:
    try:
        await q.answer(text[:200], show_alert=show_alert)
    except Exception as exc:
        logger.warning("Could not answer subtitle picker callback: %s", type(exc).__name__)


async def handle_callback(update, context, user_id):
    from app import subtitle_edits as e
    q = update.callback_query
    parts = (q.data or "").split(":")
    logger.info("Subtitle picker callback: user=%s action=%s", user_id, parts[1] if len(parts) > 1 else "")
    if not e.allowed(user_id):
        await answer(q, e.DENIED, show_alert=True)
        return
    picker = _active.get(parts[2]) if len(parts) == 3 else None
    if picker is None or picker.user_id != user_id:
        logger.warning("Subtitle picker callback expired or belongs to another user: user=%s", user_id)
        await answer(q, "این منو منقضی شده. لطفاً ویدیو رو دوباره بفرست.", show_alert=True)
        return
    await picker.click(update, user_id)


async def telegram_callback(update, context):
    user_id = update.effective_user.id if update.effective_user else 0
    await handle_callback(update, context, user_id)


class Slot:
    """A download slot that can be released while waiting for the user's choice."""

    def __init__(self, semaphore, ticket):
        self.semaphore = semaphore
        self.ticket = ticket
        self.held = False

    async def __aenter__(self):
        await self.semaphore.acquire()
        self.held = True
        return self

    async def __aexit__(self, *args):
        if self.held:
            self.held = False
            self.semaphore.release()

    def suspend(self):
        from app.youtube_queue import Ticket
        if self.held:
            self.held = False
            self.semaphore.release()
        if isinstance(self.ticket, Ticket):
            self.ticket.pause()

    async def resume(self):
        from app.youtube_queue import Ticket
        if isinstance(self.ticket, Ticket):
            await self.ticket.resume()
        if not self.held:
            await self.semaphore.acquire()
            self.held = True
