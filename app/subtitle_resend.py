"""Reusable resend buttons for finished subtitled videos.

Records are durable in the existing private archive jobs document (app.resume).
Resending only reuses Telegram's stored video or archive copy.
"""
from __future__ import annotations

import asyncio
import contextvars
import datetime
import json
import logging
import secrets
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden

logger = logging.getLogger("tg-downloader-bot.subtitle-resend")

PREFIX = "subrs"
BUTTON = "🔁 ارسال دوباره"
DELETED_TEXT = "ویدیو بعد از ۳ دقیقه پاک شد. برای دریافت دوباره بزن 👇"
MISSING_TEXT = "متأسفم، این ویدیو دیگه در دسترس نیست. لطفاً لینک یا ویدیو رو دوباره بفرست."
RETRY_TEXT = "متأسفم، ارسال دوباره الان انجام نشد. لطفاً کمی بعد دوباره امتحان کن."
LIMIT_TEXT = "لطفاً چند ثانیه صبر کن و دوباره بزن."
RATE_SECONDS = 10.0
MAX_RECORDS = 3000
MAX_BYTES = 4 * 1024 * 1024

_records: dict[str, dict] = {}
_videos: dict[tuple[int, int], str] = {}
_archived: "OrderedDict[tuple[int, int], list]" = OrderedDict()
_last: dict[int, float] = {}
_busy: set[int] = set()
_notice_locks: dict[str, asyncio.Lock] = {}
_local_loaded_path: Optional[str] = None
_dirty = False
capture: contextvars.ContextVar = contextvars.ContextVar("subtitle_resend_capture", default=None)


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _path() -> Path:
    from app import handlers as H
    return Path(H.DATA_DIR) / "subtitle_resend.json"


def _private(chat_id) -> bool:
    if not _int(chat_id):
        return False
    from app import handlers as H
    return not H._is_archive_chat(chat_id)


def _index(token: str, rec: dict) -> None:
    for mid in rec.get("videos", []):
        _videos[(int(rec["chat"]), int(mid))] = token


def _merge_record(token: str, rec: dict) -> None:
    if not isinstance(token, str) or not isinstance(rec, dict):
        return
    if not _int(rec.get("chat")) or not _int(rec.get("user")):
        return
    old = _records.get(token)
    if old is None:
        _records[token] = dict(rec)
    else:
        newer, older = (rec, old) if float(rec.get("updated", 0)) > float(old.get("updated", 0)) else (old, rec)
        merged = dict(newer)
        merged["videos"] = list(dict.fromkeys(list(older.get("videos", [])) + list(newer.get("videos", []))))
        merged["expired"] = list(dict.fromkeys(list(older.get("expired", [])) + list(newer.get("expired", []))))
        if not merged.get("file_id") and older.get("file_id"):
            merged["file_id"] = older["file_id"]
        if not merged.get("archive") and older.get("archive"):
            merged["archive"] = older["archive"]
        _records[token] = merged
    _index(token, _records[token])


def _load_local() -> None:
    global _local_loaded_path
    path = _path()
    if _local_loaded_path == str(path):
        return
    _local_loaded_path = str(path)
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for token, rec in data.items():
                    _merge_record(token, rec)
    except Exception as exc:
        logger.info("Subtitle resend local state unavailable (%s)", type(exc).__name__)


def merge(data) -> None:
    if not isinstance(data, dict):
        return
    for token, rec in data.items():
        try:
            _merge_record(token, rec)
        except Exception:
            continue


def snapshot() -> dict:
    _load_local()
    items = sorted(_records.items(), key=lambda kv: float(kv[1].get("updated", 0)), reverse=True)
    out = {}
    size = 0
    for token, rec in items:
        if len(out) >= MAX_RECORDS:
            break
        n = len(json.dumps(rec, ensure_ascii=False).encode("utf-8"))
        if size + n > MAX_BYTES:
            break
        size += n
        out[token] = rec
    return out


def _save_local() -> None:
    global _dirty
    _dirty = True
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(snapshot(), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        logger.debug("Subtitle resend local save skipped (%s)", type(exc).__name__)


def _touch(rec: dict) -> None:
    rec["updated"] = max(time.time(), float(rec.get("updated", 0)) + 0.000001)


async def _load_remote(bot, force: bool = False) -> bool:
    from app import resume
    _load_local()
    if resume._archive_id() is None or bot is None:
        return True
    try:
        if force:
            # Read the current pointer: the previous container may have flushed it on shutdown.
            try:
                from app import handlers as H
                chat = await bot.get_chat(resume._archive_id())
                pinned = getattr(chat, "pinned_message", None)
                if pinned is not None and H._pinned_is_state_message(pinned):
                    text = getattr(pinned, "text", None) or getattr(pinned, "caption", None) or ""
                    if isinstance(text, str) and "\n" in text:
                        for entry in json.loads(text.split("\n", 1)[1] or "[]"):
                            if isinstance(entry, dict) and isinstance(entry.get(resume.KEY), list):
                                p = entry[resume.KEY]
                                doc = await resume._download_doc(bot, {"m": int(p[0]), "f": str(p[1])})
                                if doc is not None:
                                    merge(doc.get("resend"))
                                    return True
            except Exception as exc:
                logger.info("Subtitle resend refresh failed (%s)", type(exc).__name__)
        return bool(await asyncio.wait_for(resume.load(bot), timeout=12))
    except Exception as exc:
        logger.info("Subtitle resend state load failed (%s)", type(exc).__name__)
        return False


async def _persist(bot) -> None:
    global _dirty
    from app import resume
    try:
        _save_local()
        if resume._archive_id() is None or bot is None:
            return
        if not await _load_remote(bot):
            return
        ok = await asyncio.wait_for(resume.save(bot), timeout=15)
        if ok:
            _dirty = False
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Subtitle resend state save failed (%s)", type(exc).__name__)


def keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(BUTTON, callback_data=f"{PREFIX}:{token}")]])


def note_archive(user_chat, user_mid, archive_chat, archived=None, archive_mid=None) -> None:
    """Remember which archive copy belongs to a delivered message."""
    try:
        from app import handlers as H
        if not _int(user_chat) or not _int(user_mid) or not isinstance(archive_chat, int):
            return
        mid = archive_mid if _int(archive_mid) else H._delivery_msg_id(archived)
        if not _int(mid):
            return
        _archived[(user_chat, user_mid)] = [int(archive_chat), int(mid)]
        _archived.move_to_end((user_chat, user_mid))
        while len(_archived) > 500:
            _archived.popitem(last=False)
    except Exception:
        pass


def note_cached(msg, item) -> None:
    holder = capture.get()
    if holder is not None:
        holder.append((msg, item))


def _number(v):
    if isinstance(v, datetime.timedelta):
        return int(v.total_seconds())
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v)
    return None


def _video_data(msg) -> tuple[Optional[str], dict]:
    video = getattr(msg, "video", None)
    fid = getattr(video, "file_id", None)
    meta = {}
    if isinstance(fid, str) and fid:
        for key in ("width", "height", "duration"):
            value = _number(getattr(video, key, None))
            if value:
                meta[key] = value
        return fid, meta
    return None, {}


def _cached_values(items) -> dict:
    from app import handlers as H
    out = {}
    try:
        if not items or len(items) != 1:
            return out
        item = items[0]
        if item[0] == "video" and isinstance(item[1], str):
            out["file_id"] = item[1]
            meta = H._cached_video_metadata.get(tuple(item), {})
            out["meta"] = {k: int(meta[k]) for k in ("width", "height", "duration") if _number(meta.get(k))}
        elif item[0] == "copy":
            src, mid = int(item[1]), int(item[2])
            if H._is_archive_chat(src):
                out["archive"] = [src, mid]
            else:
                token = _videos.get((src, mid))
                if token:
                    old = _records[token]
                    for k in ("file_id", "archive", "meta"):
                        if old.get(k):
                            out[k] = old[k]
    except Exception:
        pass
    return out


async def register(context, chat_id, user_id, sent, caption, extras=None, *,
                   cached=None, archive_caption=None) -> Optional[str]:
    """Attach a resend button to a delivered subtitled video. Never breaks delivery."""
    try:
        from app import handlers as H
        if not _private(chat_id):
            return None
        bot = context.bot
        holder = capture.get()
        if holder:
            captured, item = holder[-1]
            sent = captured
        mid = H._delivery_msg_id(sent)
        if not _int(mid):
            return None
        user_id = user_id if _int(user_id) else chat_id
        await _load_remote(bot)
        fid, meta = _video_data(sent)
        previous = _cached_values(cached)
        fid = fid or previous.get("file_id")
        meta = meta or previous.get("meta") or {}
        archive = _archived.pop((int(chat_id), int(mid)), None) or previous.get("archive")

        # A large file sent directly through MTProto is otherwise lost when the user's
        # message is deleted. Keep an archive copy without uploading it again.
        archive_id = H.get_archive_channel_id()
        if not fid and not archive and isinstance(archive_id, int):
            try:
                kwargs = {}
                if archive_caption is not None:
                    kwargs["caption"] = archive_caption
                copied = await bot.copy_message(
                    chat_id=archive_id, from_chat_id=chat_id, message_id=mid, **kwargs)
                copied_id = H._delivery_msg_id(copied)
                if _int(copied_id):
                    archive = [int(archive_id), int(copied_id)]
            except Exception as exc:
                logger.warning("Could not archive subtitled video for resend (%s)", type(exc).__name__)

        if not fid and not archive:
            logger.info("No reusable video reference for subtitled message %s", mid)
            return None

        token = secrets.token_urlsafe(9)
        while token in _records:
            token = secrets.token_urlsafe(9)
        now = time.time()
        # Final text as actually delivered, including source and promotional caption.
        actual = getattr(sent, "caption", None)
        final_caption = actual if isinstance(actual, str) else (caption if isinstance(caption, str) else "")
        entities = []
        raw_entities = getattr(sent, "caption_entities", None)
        if isinstance(raw_entities, (list, tuple)):
            for entity in raw_entities:
                try:
                    entities.append(entity.to_dict())
                except Exception:
                    entities = []
                    break
        rec = {
            "chat": int(chat_id),
            "user": int(user_id),
            "file_id": fid,
            "archive": archive,
            "meta": meta,
            "caption": final_caption,
            "entities": entities,
            "extras": [p for p in (extras or []) if isinstance(p, str)],
            "videos": [int(mid)],
            "expired": [],
            "notice": None,
            "created": now,
            "updated": now,
        }
        _records[token] = rec
        _index(token, rec)
        try:
            await bot.edit_message_reply_markup(chat_id=chat_id, message_id=mid, reply_markup=keyboard(token))
        except Exception as exc:
            logger.info("Could not attach resend button to video (%s)", type(exc).__name__)
        await _persist(bot)
        return token
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Could not register subtitle resend (%s: %s)", type(exc).__name__, str(exc)[:120])
        return None


def deleted_text() -> str:
    from app import handlers as H
    seconds = getattr(H, "AUTO_DELETE_SECONDS", 180)
    if seconds == 180:
        return DELETED_TEXT
    if seconds >= 60 and seconds % 60 == 0:
        amount = str(seconds // 60).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
        return f"ویدیو بعد از {amount} دقیقه پاک شد. برای دریافت دوباره بزن 👇"
    return "ویدیو پاک شد. برای دریافت دوباره بزن 👇"


async def after_delete(bot, chat_id, message_id, deleted: bool = True) -> None:
    """Leave one persistent resend message when a subtitled video expires."""
    try:
        if not _private(chat_id) or not _int(message_id):
            return
        _load_local()
        key = (int(chat_id), int(message_id))
        token = _videos.get(key)
        from app import resume
        if token is None and resume._archive_id() is not None and not resume._loaded:
            await _load_remote(bot)
            token = _videos.get(key)
        if token is None:
            return
        lock = _notice_locks.get(token)
        loop = asyncio.get_running_loop()
        if lock is None or getattr(lock, "_loop", None) not in (None, loop):
            lock = asyncio.Lock()
            _notice_locks[token] = lock
        async with lock:
            rec = _records.get(token)
            if rec is None:
                return
            if message_id in rec.get("expired", []):
                return
            rec.setdefault("expired", []).append(message_id)
            rec["expired"] = [m for m in rec["expired"] if m in rec.get("videos", [])]
            text = deleted_text() if deleted else "با زدن دکمه، ویدیو رو دوباره دریافت کن 👇"
            notice = rec.get("notice")

            if _int(notice):
                # Keep a single notice per video and move it below the expired copy.
                new_notice = await _send_notice(bot, chat_id, token, text)
                if _int(new_notice):
                    rec["notice"] = new_notice
                    try:
                        await bot.delete_message(chat_id=chat_id, message_id=notice)
                    except Exception:
                        pass
                else:
                    try:
                        await bot.edit_message_text(
                            chat_id=chat_id, message_id=notice, text=text, reply_markup=keyboard(token))
                    except Exception as exc:
                        logger.info("Could not update resend notice (%s)", type(exc).__name__)
            else:
                new_notice = await _send_notice(bot, chat_id, token, text)
                if _int(new_notice):
                    rec["notice"] = new_notice
            if not _int(rec.get("notice")):
                # Allow a later expiry to try again.
                rec["expired"] = [m for m in rec["expired"] if m != message_id]
            else:
                # Bound the history of videos that have already expired.
                old = [m for m in rec["videos"] if m in rec["expired"]]
                if len(old) > 3:
                    drop = set(old[:-3])
                    rec["videos"] = [m for m in rec["videos"] if m not in drop]
                    rec["expired"] = [m for m in rec["expired"] if m not in drop]
                    for m in drop:
                        _videos.pop((int(chat_id), int(m)), None)
            _touch(rec)
            await _persist(bot)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Could not leave subtitle resend notice (%s: %s)", type(exc).__name__, str(exc)[:120])


async def _send_notice(bot, chat_id: int, token: str, text: str) -> Optional[int]:
    from app import handlers as H
    for attempt in range(2):
        try:
            msg = await bot.send_message(
                chat_id=chat_id, text=text, reply_markup=keyboard(token), disable_notification=True)
            mid = H._msg_id(msg)
            return mid if _int(mid) else None
        except Forbidden:
            return None
        except Exception as exc:
            logger.info("Could not send resend notice (%s)", type(exc).__name__)
            if attempt == 0:
                await asyncio.sleep(0.5)
    return None


_refresh_at: dict[int, float] = {}


async def _answer(query, text: Optional[str] = None, alert: bool = False) -> None:
    try:
        if text:
            await query.answer(text, show_alert=alert)
        else:
            await query.answer()
    except Exception:
        pass


async def handle_callback(update, context, user_id) -> None:
    from app import handlers as H
    from telegram import MessageEntity

    query = update.callback_query
    bot = context.bot
    parts = (query.data or "").split(":")
    if len(parts) != 2 or parts[0] != PREFIX:
        await _answer(query, MISSING_TEXT, True)
        return
    token = parts[1]
    message = getattr(query, "message", None)
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        chat_id = getattr(getattr(message, "chat", None), "id", None)
    if not _private(chat_id):
        await _answer(query, MISSING_TEXT, True)
        return

    # Reserve the user's turn before any network await, so simultaneous taps cannot duplicate a video.
    now = time.monotonic()
    last = _last.get(user_id)
    if user_id in _busy or (last is not None and now - last < RATE_SECONDS):
        await _answer(query, LIMIT_TEXT)
        return
    _busy.add(user_id)
    _last[user_id] = now
    if len(_last) > 2000:
        for uid, t in list(_last.items()):
            if uid not in _busy and now - t >= RATE_SECONDS:
                _last.pop(uid, None)
    try:
        _load_local()
        rec = _records.get(token)
        from app import resume
        if rec is None:
            await _load_remote(bot)
            rec = _records.get(token)
        if rec is None and resume._archive_id() is not None:
            previous = _refresh_at.get(user_id, -1000.0)
            if now - previous >= RATE_SECONDS:
                _refresh_at[user_id] = now
                await _load_remote(bot, force=True)
                rec = _records.get(token)
        if rec is None:
            await _answer(query, MISSING_TEXT, True)
            return
        if int(rec["chat"]) != int(chat_id) or int(rec["user"]) != int(user_id):
            await _answer(query, "این دکمه برای ویدیوی حساب دیگه‌ایه.", True)
            return

        caption = rec.get("caption") or ""
        common = dict(chat_id=chat_id, caption=caption, reply_markup=keyboard(token))
        entities = []
        for e in rec.get("entities") or []:
            try:
                entities.append(MessageEntity.de_json(e, bot))
            except Exception:
                entities = []
                break
        sent = None
        error = None
        attempted = False
        forbidden = False
        if rec.get("file_id"):
            attempted = True
            kwargs = dict(common)
            if entities:
                kwargs["caption_entities"] = entities
            for k in ("width", "height", "duration"):
                if (rec.get("meta") or {}).get(k):
                    kwargs[k] = rec["meta"][k]
            try:
                sent = await bot.send_video(video=rec["file_id"], supports_streaming=True, **kwargs)
            except BadRequest as exc:
                error = exc
                logger.info("Resend file_id rejected (%s)", str(exc)[:120])
            except Forbidden as exc:
                error = exc
                forbidden = True
            except Exception as exc:
                error = exc
                logger.warning("Subtitle resend failed (%s)", type(exc).__name__)

        archive = rec.get("archive")
        can_fallback = not attempted or isinstance(error, BadRequest)
        if sent is None and archive and can_fallback and not forbidden:
            try:
                kwargs = dict(common)
                if entities:
                    kwargs["caption_entities"] = entities
                sent = await bot.copy_message(
                    from_chat_id=int(archive[0]), message_id=int(archive[1]), **kwargs)
                error = None
            except Exception as exc:
                error = exc
                logger.warning("Subtitle resend from archive failed (%s)", type(exc).__name__)

        mid = H._delivery_msg_id(sent)
        if sent is None or not _int(mid):
            if error is None or isinstance(error, BadRequest):
                await _answer(query, MISSING_TEXT, True)
            else:
                await _answer(query, RETRY_TEXT, True)
            return

        H._schedule_auto_delete(bot, chat_id, mid)
        rec.setdefault("videos", []).append(int(mid))
        _videos[(int(chat_id), int(mid))] = token
        fid, meta = _video_data(sent)
        if not rec.get("file_id") and fid:
            rec["file_id"] = fid
            rec["meta"] = meta
        _touch(rec)
        await _answer(query, "ویدیو دوباره ارسال شد ✅")
        if rec.get("extras"):
            await H._send_source_followups(context or SimpleNamespace(bot=bot), chat_id, rec["extras"], [])
        await _persist(bot)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Subtitle resend callback failed (%s: %s)", type(exc).__name__, str(exc)[:120])
        await _answer(query, RETRY_TEXT, True)
    finally:
        _busy.discard(user_id)


large_delivery: contextvars.ContextVar = contextvars.ContextVar("subtitle_large_delivery", default=None)


def note_large(msg) -> None:
    holder = large_delivery.get()
    if holder is not None:
        holder.append(msg)


async def register_large(context, chat_id, user_id, caption, extras, via_archive, direct, archive_caption=None):
    holder = large_delivery.get() or []
    sent = (holder[-1] if holder else None) if via_archive else direct
    if sent is None:
        return None
    return await register(context, chat_id, user_id, sent, caption, extras, archive_caption=archive_caption)
