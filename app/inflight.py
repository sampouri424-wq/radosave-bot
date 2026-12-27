"""Remember downloads that are queued or running, so users can be told after a restart.

Render's disk is ephemeral, so the set of in-flight user downloads is kept inside the
existing pinned auto-delete state message in the private Rado Archive channel, as one
extra JSON element {"rsif": [[user_id, chat_id, lang, status_message_id, boot_id], ...]}.
Auto-delete and member readers ignore dict elements they don't know.

Writes are debounced and rate-limited and never block or break a download. Each record
carries the boot id of the process that started it, so after a restart only records from
an earlier process are treated as interrupted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Optional

logger = logging.getLogger("tg-downloader-bot.inflight")

BOOT_ID = uuid.uuid4().hex[:8]
KEY = "rsif"
DEBOUNCE_SECONDS = 3.0
MIN_WRITE_INTERVAL = 4.0
# Render starts the new container before stopping the old one; the old one flushes on shutdown.
CHECK_DELAYS = (30.0, 30.0, 45.0, 60.0)

MSG_FA = "⚠️ ربات وسط دانلودت دوباره راه‌اندازی شد و دانلود قطع شد. لطفاً لینک رو دوباره بفرست."
MSG_EN = "⚠️ The bot restarted during your download and it was interrupted. Please send the link again."

_records: dict = {}          # token -> record (this process only)
_next_token = 0
_bot = None
_dirty = False
_writer_task: Optional[asyncio.Task] = None
_last_write = 0.0
_notified: set = set()
_check_task: Optional[asyncio.Task] = None


def message_for(lang: str) -> str:
    return MSG_EN if lang == "en" else MSG_FA


def _archive_id() -> Optional[int]:
    try:
        from app.handlers import get_archive_channel_id
        aid = get_archive_channel_id()
        return int(aid) if aid is not None else None
    except Exception:
        return None


def extra_entries() -> list:
    """Element added by the auto-delete state writer so its rewrites keep our records."""
    try:
        recs = _serializable()
        return [{KEY: recs}] if recs else []
    except Exception:
        return []


def _serializable() -> list:
    return [[r["user_id"], r["chat_id"], r["lang"], r["message_id"], BOOT_ID] for r in list(_records.values())]


def parse_records(text: Optional[str]) -> list:
    if not text or "\n" not in text:
        return []
    try:
        data = json.loads(text.split("\n", 1)[1].strip() or "[]")
    except Exception:
        return []
    out = []
    for entry in data if isinstance(data, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get(KEY), list):
            for rec in entry[KEY]:
                try:
                    out.append({
                        "user_id": int(rec[0]),
                        "chat_id": int(rec[1]),
                        "lang": "en" if rec[2] == "en" else "fa",
                        "message_id": int(rec[3]) if rec[3] else None,
                        "boot": str(rec[4]),
                    })
                except Exception:
                    continue
    return out


# ---------- download lifecycle (called from handlers) ----------

def start(user_id, chat_id, lang: str, message_id=None, bot=None) -> Optional[int]:
    """Record a queued/running download. Never raises."""
    global _next_token, _bot
    try:
        if user_id is None or chat_id is None:
            return None
        if bot is not None:
            _bot = bot
        _next_token += 1
        _records[_next_token] = {
            "user_id": int(user_id),
            "chat_id": int(chat_id),
            "lang": "en" if lang == "en" else "fa",
            "message_id": int(message_id) if isinstance(message_id, int) else None,
        }
        _schedule_write()
        return _next_token
    except Exception:
        return None


def finish(token) -> None:
    """Remove the record when the download finished, failed or was aborted. Never raises."""
    try:
        if token is not None and token in _records:
            _records.pop(token, None)
            _schedule_write()
    except Exception:
        pass


def _schedule_write() -> None:
    global _dirty, _writer_task
    if _archive_id() is None:
        return
    _dirty = True
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if _writer_task is None or _writer_task.done():
        _writer_task = asyncio.create_task(_writer())


async def _writer() -> None:
    global _dirty
    try:
        while _dirty:
            await asyncio.sleep(DEBOUNCE_SECONDS)
            wait = MIN_WRITE_INTERVAL - (time.monotonic() - _last_write)
            if wait > 0:
                await asyncio.sleep(wait)
            _dirty = False
            await write_state(_bot)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("In-flight state writer failed (%s)", type(exc).__name__)


async def write_state(bot=None) -> bool:
    """Rewrite the pinned state message (auto-delete entries + members blob + in-flight records)."""
    global _last_write
    bot = bot or _bot
    archive_id = _archive_id()
    if archive_id is None or bot is None:
        return False
    try:
        from app import handlers as H
        async with H._get_auto_delete_state_lock():
            if H._auto_delete_state_message_id is None:
                chat = await bot.get_chat(archive_id)
                pinned = getattr(chat, "pinned_message", None)
                if H._pinned_is_state_message(pinned):
                    H._auto_delete_state_message_id = int(pinned.message_id)
                else:
                    msg = await bot.send_message(archive_id, H._build_auto_delete_state_text(H._auto_delete_entries_snapshot()), disable_notification=True)
                    H._auto_delete_state_message_id = int(msg.message_id)
                    try:
                        await bot.pin_chat_message(archive_id, msg.message_id, disable_notification=True)
                    except Exception:
                        pass
                    logger.info("In-flight state: created pinned state message %s in archive.", msg.message_id)
                    _last_write = time.monotonic()
                    return True
            text = H._build_auto_delete_state_text(H._auto_delete_entries_snapshot())
            try:
                await bot.edit_message_text(chat_id=archive_id, message_id=H._auto_delete_state_message_id, text=text)
            except Exception as exc:
                if "not modified" in str(exc).lower():
                    return True
                if "not found" in str(exc).lower():
                    H._auto_delete_state_message_id = None
                logger.info("In-flight state edit skipped (%s)", str(exc)[:120])
                return False
            finally:
                _last_write = time.monotonic()
            return True
    except Exception as exc:
        logger.warning("In-flight state write failed (%s: %s)", type(exc).__name__, str(exc)[:120])
        return False


async def flush(bot=None) -> None:
    """On shutdown: persist the current in-flight set immediately."""
    global _writer_task
    task = _writer_task
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    _writer_task = None
    if _archive_id() is None:
        return
    try:
        await asyncio.wait_for(write_state(bot), timeout=10)
        logger.info("In-flight downloads flushed on shutdown (%d).", len(_records))
    except Exception as exc:
        logger.warning("In-flight flush on shutdown failed (%s)", type(exc).__name__)


# ---------- startup notification ----------

async def _read_records(bot) -> Optional[list]:
    archive_id = _archive_id()
    if archive_id is None or bot is None:
        return None
    try:
        chat = await bot.get_chat(archive_id)
        pinned = getattr(chat, "pinned_message", None)
        text = getattr(pinned, "text", None) if pinned is not None else None
        from app import handlers as H
        if pinned is not None and H._pinned_is_state_message(pinned) and H._auto_delete_state_message_id is None:
            H._auto_delete_state_message_id = int(pinned.message_id)
        return parse_records(text)
    except Exception as exc:
        logger.warning("In-flight state read failed (%s)", type(exc).__name__)
        return None


async def _notify(bot, rec: dict) -> bool:
    """Tell one user. Returns True when done (sent, or impossible such as blocked)."""
    from telegram.error import Forbidden, BadRequest, RetryAfter
    text = message_for(rec["lang"])
    chat_id = rec["chat_id"]
    if rec.get("message_id"):
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=rec["message_id"], text=text)
            return True
        except Forbidden:
            return True
        except RetryAfter:
            return False
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return True
        except Exception:
            pass
    try:
        await bot.send_message(chat_id, text)
        return True
    except Forbidden:
        logger.info("In-flight notice: user %s blocked the bot; skipped.", rec["user_id"])
        return True
    except BadRequest as exc:
        logger.info("In-flight notice: cannot message chat %s (%s); skipped.", chat_id, str(exc)[:80])
        return True
    except Exception as exc:
        logger.warning("In-flight notice failed for %s (%s)", rec["user_id"], type(exc).__name__)
        return False


async def check_interrupted(bot) -> int:
    records = await _read_records(bot)
    if records is None:
        return 0
    old = [r for r in records if r["boot"] != BOOT_ID]
    notified = 0
    pending_retry = False
    done_keys = set()
    for rec in old:
        key = (rec["boot"], rec["user_id"], rec["chat_id"], rec["message_id"])
        if key in _notified or key in done_keys:
            done_keys.add(key)
            continue
        done_keys.add(key)
        if await _notify(bot, rec):
            _notified.add(key)
            notified += 1
        else:
            pending_retry = True
    if old and not pending_retry:
        # Drop the interrupted records; keep this process's own records.
        await write_state(bot)
    if notified:
        logger.info("Notified %d user(s) whose download was interrupted by a restart.", notified)
    return notified


def start_startup_check(bot) -> None:
    global _check_task, _bot
    _bot = bot or _bot
    if _archive_id() is None:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if _check_task is None or _check_task.done():
        _check_task = asyncio.create_task(_startup_checks(bot))


async def _startup_checks(bot) -> None:
    try:
        for delay in CHECK_DELAYS:
            await asyncio.sleep(delay)
            await check_interrupted(bot)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("In-flight startup check failed (%s)", type(exc).__name__)
