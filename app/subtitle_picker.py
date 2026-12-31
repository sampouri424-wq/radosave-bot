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
from app import subtitle_cancel
from app.subtitles import SubtitleError

logger = logging.getLogger("tg-downloader-bot.subtitle-picker")
TIMEOUT = 30 * 60
_current: contextvars.ContextVar = contextvars.ContextVar("subtitle_picker", default=None)
_active: dict[str, "Picker"] = {}
# Latest picker opened for each user, so a tap on an older menu (left behind by a
# restart, a resume, or a replaced picker) can still reach the job that is waiting.
_by_user: dict[int, "Picker"] = {}
# Font/style taps that arrived while this user's subtitle job had not opened its picker yet
# (for example during the gap between a restart and the automatic resume).
_pending_font: dict[int, tuple[str, float]] = {}
_pending_style: dict[int, tuple[str, float]] = {}
PENDING_FONT_TTL = 15 * 60
_preview_ids: dict[str, str] = {}


class PickerCancelled(SubtitleError):
    pass


def progress_text(font: str, pct: int = 0) -> str:
    label = fonts.FONTS.get(font, fonts.FONTS["sahel"])["label"]
    digits = str(pct).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    return f"⏳ در حال ساخت زیرنویس با فونت {label}… {digits}٪"


async def dismiss_message(bot, chat_id, message_id, photo: bool = False) -> None:
    """Delete a menu, or leave a short confirmation without buttons if deletion fails."""
    if not message_id:
        return
    try:
        deleted = await bot.delete_message(chat_id=chat_id, message_id=message_id)
        if deleted is False:
            raise RuntimeError("Telegram did not delete the message")
        return
    except Exception as exc:
        if "not found" in str(exc).lower():
            return
        logger.info("Could not delete subtitle menu: %s", type(exc).__name__)
    empty = None
    methods = ["edit_message_caption", "edit_message_text"]
    if not photo:
        methods.reverse()
    for method in methods:
        try:
            field = "caption" if method == "edit_message_caption" else "text"
            await getattr(bot, method)(chat_id=chat_id, message_id=message_id,
                                       reply_markup=empty, **{field: "✅"})
            break
        except Exception as exc:
            if "not modified" in str(exc).lower():
                break


def cancel_keyboard(picker):
    return InlineKeyboardMarkup([[InlineKeyboardButton("✖️ لغو", callback_data=f"subpick:cancel:{picker.token}")]])


def is_photo(message) -> bool:
    return bool(getattr(message, "photo", None))


class ProgressMessage:
    def __init__(self, bot, chat_id, message_id):
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id

    async def edit_text(self, text: str, **kwargs):
        return await self.bot.edit_message_text(
            chat_id=self.chat_id, message_id=self.message_id, text=text, **kwargs)

    async def delete(self):
        return await self.bot.delete_message(chat_id=self.chat_id, message_id=self.message_id)

    async def reply_text(self, text: str, **kwargs):
        return await self.bot.send_message(chat_id=self.chat_id, text=text, **kwargs)


class StatusQuery:
    """Subtitle status message, replaced by a fresh progress message after font selection."""

    def __init__(self, original):
        self._original = original
        self._current = original
        self._picker = None
        self._lock = asyncio.Lock()
        self._selected = False

    def __getattr__(self, name):
        return getattr(self._original, name)

    @property
    def message(self):
        return self._current.message

    def with_cancel(self, kwargs):
        p = self._picker
        if self._selected and p is not None and "reply_markup" not in kwargs:
            kwargs = dict(kwargs)
            if not p.closed and not p.cancelled:
                kwargs["reply_markup"] = cancel_keyboard(p)
        return kwargs

    async def edit_message_text(self, text: str, **kwargs):
        async with self._lock:
            p = self._picker
            if p is not None and p.control is not None and p.control.cancelled:
                return None
            if self._selected and p is not None and p.downloading:
                return None
            return await self._current.edit_message_text(text, **self.with_cancel(kwargs))

    async def update_progress(self, stage: str, pct: int, text: str):
        from app import handlers as h
        p = self._picker
        if self._selected and p is not None:
            if stage != "burn":
                return
            text = progress_text(p.choice["font"], pct)
        async with self._lock:
            if self._selected and p is not None and stage != "burn":
                return
            await self._safe_locked(text)

    async def _safe_locked(self, text: str):
        from app import handlers as h
        p = self._picker
        if p is not None and p.control is not None and p.control.cancelled:
            return
        await h.safe_edit_message_text(self._current, text, **self.with_cancel({}))

    async def select(self, picker, text: str):
        from app import handlers as h, inflight
        async with self._lock:
            self._selected = True
            old = self._current.message
            try:
                new = await picker.context.bot.send_message(
                    chat_id=picker.chat_id, text=text, reply_markup=cancel_keyboard(picker))
                if not h._msg_id(new):
                    raise RuntimeError("Progress message id missing")
            except Exception as exc:
                logger.warning("Could not send new subtitle progress: %s", type(exc).__name__)
                try:
                    await self._safe_locked(text)
                except Exception as edit_exc:
                    logger.warning("Could not update subtitle progress: %s", type(edit_exc).__name__)
                return
            self._current = h._MessageQuery(ProgressMessage(picker.context.bot, picker.chat_id, h._msg_id(new)), self._original.from_user)
            old_id = h._msg_id(old)
            if old_id:
                try:
                    inflight.replace_message(picker.chat_id, old_id, h._msg_id(new))
                except Exception:
                    logger.exception("Could not update in-flight subtitle status")
                try:
                    from app import resume
                    job = resume.current_job()
                    if job is not None:
                        job["message_id"] = h._msg_id(new)
                        resume._spawn(resume.save())
                except Exception:
                    logger.exception("Could not update in-flight subtitle status")
                try:
                    await picker.context.bot.delete_message(chat_id=picker.chat_id, message_id=old_id)
                except Exception as exc:
                    logger.info("Could not delete previous subtitle status: %s", type(exc).__name__)



def _font_allowed(font: str) -> bool:
    from app import subtitle_target
    if font not in fonts.FONTS or font == "classic":
        return False
    if subtitle_target.is_english():
        return font in subtitle_target.EN_FONTS
    return font not in subtitle_target.EN_FONTS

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
        self.control = subtitle_cancel.current.get()
        if self.control is not None:
            self.control.picker = self
        self.selected = False
        self.downloading = False
        self.status = None
        self.deadline = asyncio.get_running_loop().time() + TIMEOUT
        self.sender = asyncio.create_task(self._send())
        _active[self.token] = self
        _by_user[user_id] = self
        pending_style = _pending_style.pop(user_id, None)
        if pending_style and pending_style[0] in fonts.STYLES:
            if asyncio.get_running_loop().time() - pending_style[1] <= PENDING_FONT_TTL:
                self.choice["theme"] = pending_style[0]
                logger.info("Subtitle picker applied earlier style tap: user=%s style=%s", user_id, pending_style[0])
        pending = _pending_font.pop(user_id, None)
        if pending and pending[0] in fonts.FONTS and pending[0] != "classic" and _font_allowed(pending[0]):
            if asyncio.get_running_loop().time() - pending[1] <= PENDING_FONT_TTL:
                self.choice["font"] = pending[0]
                self.selected = True
                self.event.set()
                logger.info("Subtitle picker applied earlier font tap: user=%s font=%s", user_id, pending[0])

    def keyboard(self):
        def b(label, action):
            return InlineKeyboardButton(label, callback_data=f"subpick:{action}:{self.token}")

        rows = []
        styles = [("default", "پیش‌فرض"), ("cue", "⬜ Cue card"), ("cue_dark", "⬛ Cue card")]
        rows.append([
            b(("✅ " if self.choice["theme"] == key else "") + label, "s_" + key)
            for key, label in styles
        ])
        rows.append([
            b(("✅ " if self.choice["theme"] == "karaoke" else "") + fonts.STYLES["karaoke"], "s_karaoke")
        ])
        from app import subtitle_target
        font_keys = list(subtitle_target.EN_FONTS) if subtitle_target.is_english() else [
            key for key in fonts.FONTS if key != "classic" and key not in subtitle_target.EN_FONTS
        ]
        for key in font_keys:
            f = fonts.FONTS[key]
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
        mid = h._msg_id(msg)
        if self.selected:
            await dismiss_message(self.context.bot, self.chat_id, mid, photo=is_photo(msg))
        else:
            self.message_id = mid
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
        if action == "cancel" and self.control is not None:
            control = self.control
            if self.cancelled or control.cancelled:
                await answer(q, "ساخت زیرنویس لغو شد.")
                return
            if self.closed or control.finished:
                await answer(q, "این پردازش قبلاً تمام شده.")
                return
            await answer(q, "ساخت زیرنویس لغو شد.")
            self.cancelled = True
            self.event.set()
            control.cancel()
            await self.remove_message()
            return

        if (self.selected or self.event.is_set()) and not self.cancelled and not self.closed:
            await answer(q, "⏳ در حال ساخته شدنه")
            return

        async with self.lock:
            if self.closed or self.event.is_set() or self.selected:
                if self.cancelled or self.closed:
                    await answer(q, "این انتخاب قبلاً ثبت شده یا منقضی شده.")
                else:
                    await answer(q, "⏳ در حال ساخته شدنه")
                return
            if action == "cancel":
                await answer(q, "ساخت زیرنویس لغو شد.")
                self.cancelled = True
                self.event.set()
                return

            is_font = action.startswith("f_") and action[2:] in fonts.FONTS and action[2:] != "classic" and (
                action[2:] in __import__("app.subtitle_target", fromlist=["EN_FONTS"]).EN_FONTS
                if __import__("app.subtitle_target", fromlist=["is_english"]).is_english()
                else action[2:] not in __import__("app.subtitle_target", fromlist=["EN_FONTS"]).EN_FONTS
            )
            is_style = action.startswith("s_") and action[2:] in fonts.STYLES
            mid = q.message.message_id if getattr(q, "message", None) is not None and isinstance(
                getattr(q.message, "message_id", None), int) else self.message_id
            if self.message_id is None and mid:
                self.message_id = mid
            mid = self.message_id or mid

            # The yellow karaoke style is a start button: tapping it begins the burn
            # with the current font, instead of only marking the style.
            if is_style and action == "s_karaoke":
                self.choice["theme"] = "karaoke"
                is_font = False
                action = "start"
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
                self.selected = True
                try:
                    self.message_id = None
                    targets = []
                    for target in (mid, q.message.message_id if getattr(
                            getattr(q, "message", None), "message_id", None) else None):
                        if isinstance(target, int) and target not in targets:
                            targets.append(target)
                    for target in targets:
                        await dismiss_message(self.context.bot, self.chat_id, target,
                                              photo=is_photo(getattr(q, "message", None)))
                    if self.status is not None:
                        await self.status.select(self, progress_text(self.choice["font"], 0))
                finally:
                    self.event.set()
                    logger.info("Subtitle picker confirmed: user=%s font=%s style=%s",
                                user_id, self.choice["font"], self.choice["theme"])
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
        mid = self.message_id
        self.message_id = None
        if mid:
            photo = False
            if self.sender.done() and not self.sender.cancelled() and self.sender.exception() is None:
                photo = is_photo(self.sender.result())
            await dismiss_message(self.context.bot, self.chat_id, mid, photo=photo)

    async def close(self):
        self.closed = True
        _active.pop(self.token, None)
        if _by_user.get(self.user_id) is self:
            _by_user.pop(self.user_id, None)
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
        if self.selected and self.status is not None and not self.cancelled:
            current_message = self.status.message
            if isinstance(current_message, ProgressMessage):
                try:
                    await self.context.bot.edit_message_reply_markup(
                        chat_id=self.chat_id, message_id=current_message.message_id, reply_markup=None)
                except Exception:
                    pass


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



def _live_picker_for(user_id):
    picker = _by_user.get(user_id)
    if picker is None or picker.closed or picker.cancelled:
        return None
    return picker


async def handle_callback(update, context, user_id):
    from app import subtitle_edits as e
    q = update.callback_query
    parts = (q.data or "").split(":")
    logger.info("Subtitle picker callback: user=%s action=%s", user_id, parts[1] if len(parts) > 1 else "")
    if not e.allowed(user_id):
        await answer(q, e.DENIED, show_alert=True)
        return
    action = parts[1] if len(parts) > 1 else ""
    picker = _active.get(parts[2]) if len(parts) == 3 else None
    if picker is not None and picker.user_id != user_id:
        picker = None
    if picker is None or picker.closed:
        live = _live_picker_for(user_id)
        if live is not None:
            logger.info(
                "Subtitle picker callback used an old menu; routed to the active picker: user=%s action=%s",
                user_id, action,
            )
            await live.click(update, user_id)
            return
        now = asyncio.get_running_loop().time()
        if action.startswith("f_") and action[2:] in fonts.FONTS and action[2:] != "classic":
            _pending_font[user_id] = (action[2:], now)
            label = fonts.FONTS[action[2:]]["label"]
            logger.info("Subtitle picker stored font tap until the job picker opens: user=%s font=%s", user_id, action[2:])
            await answer(q, f"✅ {label} انتخاب شد، در حال ساخت…")
            return
        if action == "s_karaoke":
            _pending_style[user_id] = ("karaoke", now)
            _pending_font[user_id] = (prefs.get(user_id).get("font", "sahel"), now)
            logger.info("Subtitle picker stored karaoke tap until the job picker opens: user=%s", user_id)
            await answer(q, "✅ کلمه کلمه انتخاب شد، در حال ساخت…")
            return
        if action.startswith("s_") and action[2:] in fonts.STYLES:
            _pending_style[user_id] = (action[2:], now)
            logger.info("Subtitle picker stored style tap until the job picker opens: user=%s style=%s", user_id, action[2:])
            await answer(q, f"✅ استایل {fonts.STYLES[action[2:]]} انتخاب شد")
            return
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
        self.cancelled_slot = False

    async def __aenter__(self):
        control = subtitle_cancel.current.get()
        if control is not None and self not in control.slots:
            control.slots.append(self)
        await self.semaphore.acquire()
        if self.cancelled_slot:
            self.semaphore.release()
            raise asyncio.CancelledError()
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

    def cancel_release(self):
        from app.youtube_queue import Ticket
        self.cancelled_slot = True
        if self.held:
            self.held = False
            self.semaphore.release()
        if isinstance(self.ticket, Ticket):
            self.ticket.release(False)

    async def resume(self):
        from app.youtube_queue import Ticket
        if self.cancelled_slot:
            raise asyncio.CancelledError()
        if isinstance(self.ticket, Ticket):
            await self.ticket.resume()
        if not self.held:
            await self.semaphore.acquire()
            if self.cancelled_slot:
                self.semaphore.release()
                raise asyncio.CancelledError()
            self.held = True
