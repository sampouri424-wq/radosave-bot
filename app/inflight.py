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
MAX_RECORDS = 40          # cap so the pinned state message stays far below 4096 chars
META_KEY = "rsifm"        # {"w": writer boot id, "sd": boot id whose shutdown flush wrote this}

MSG_FA = "⚠️ ربات وسط دانلودت دوباره راه‌اندازی شد و دانلود قطع شد. لطفاً لینک رو دوباره بفرست."
MSG_EN = "⚠️ The bot restarted during your download and it was interrupted. Please send the link again."

_records: dict = {}          # token -> record (this process only)
_next_token = 0
_bot = None
_dirty = False
_writer_task: Optional[asyncio.Task] = None
_last_write = 0.0
_notified: set = set()
_notified_order: list = []   # persisted "already told" keys, so a restart never tells again
NOTIFIED_KEY = "rsifn"
STALE_SECONDS = 30 * 60
MAX_NOTIFIED_KEYS = 60
_check_task: Optional[asyncio.Task] = None
_previous: dict = {}         # key -> record from an earlier process, not yet notified
_prev_shutdown: set = set()  # earlier boot ids whose shutdown flush has been seen
_frozen = False              # set after this process's shutdown flush: no more writes


def message_for(lang: str) -> str:
    return MSG_EN if lang == "en" else MSG_FA


def _archive_id() -> Optional[int]:
    try:
        from app.handlers import get_archive_channel_id
        aid = get_archive_channel_id()
        return int(aid) if aid is not None else None
    except Exception:
        return None


def _row(r: dict, boot: str) -> list:
    return [r["user_id"], r["chat_id"], r["lang"], r["message_id"], boot, float(r.get("ts") or 0.0)]


def _nkey(r: dict) -> str:
    return f"{r['user_id']}:{r['chat_id']}:{r.get('message_id') or 0}"


def _remember_notified(r: dict) -> None:
    k = _nkey(r)
    if k in _notified_order:
        return
    _notified_order.append(k)
    del _notified_order[:-MAX_NOTIFIED_KEYS]


def _is_stale(r: dict, now: Optional[float] = None) -> bool:
    """No timestamp (old format) or older than 30 minutes: never notify."""
    ts = float(r.get("ts") or 0.0)
    if ts <= 0:
        return True
    return ((now or time.time()) - ts) > STALE_SECONDS


def _forbidden_chat(chat_id) -> bool:
    """Only private user chats (positive ids). Never the archive or any channel/group."""
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return True
    if cid <= 0:
        return True
    aid = _archive_id()
    return aid is not None and cid == int(aid)


def _resume_owns(r: dict) -> bool:
    """True when the auto-resume module knows this download: it resumes it, already
    resumed it, or it finished. Those users must not get the interrupted notice."""
    try:
        from app import resume
        for job in list(getattr(resume, "_jobs", {}).values()):
            if job.get("user_id") == r["user_id"] and job.get("chat_id") == r["chat_id"]:
                return True
    except Exception:
        pass
    return False


def writes_frozen() -> bool:
    return _frozen


def extra_entries() -> list:
    """Element added by the auto-delete state writer so its rewrites keep our records.

    Previous-process records that have not been notified yet are kept too, so the
    startup rewrite in restore_pending_auto_deletes (or any later rewrite) cannot erase them.
    """
    try:
        own = [_row(r, BOOT_ID) for r in list(_records.values())]
        prev = [_row(r, r["boot"]) for r in list(_previous.values())]
        recs = (own + prev)[:MAX_RECORDS]
        meta = {"w": BOOT_ID}
        if _frozen:
            meta["sd"] = BOOT_ID
        out = []
        if recs:
            out.append({KEY: recs})
        out.append({META_KEY: meta})
        if _notified_order:
            out.append({NOTIFIED_KEY: list(_notified_order[-MAX_NOTIFIED_KEYS:])})
        return out
    except Exception:
        return []


def _key(r: dict) -> tuple:
    return (r["boot"], r["user_id"], r["chat_id"], r["message_id"])


def note_pinned_text(text: Optional[str]) -> None:
    """Called whenever the pinned state message is read. Remembers earlier-process records.

    If the text was written by an earlier process, its list is authoritative for that
    process (a download that finished there during the deploy overlap disappears from it).
    """
    try:
        recs, meta = parse_state(text)
        writer = meta.get("w")
        sd = meta.get("sd")
        if sd and sd != BOOT_ID:
            _prev_shutdown.add(str(sd))
        old = [r for r in recs if r["boot"] != BOOT_ID]
        if writer and writer != BOOT_ID:
            boots = {writer} | {r["boot"] for r in old}
            for k in [k for k, r in _previous.items() if r["boot"] in boots]:
                if k not in _notified:
                    _previous.pop(k, None)
        for r in old:
            k = _key(r)
            if k not in _notified:
                _previous[k] = r
    except Exception:
        pass


def parse_state(text: Optional[str]) -> tuple:
    if not text or "\n" not in text:
        return [], {}
    try:
        data = json.loads(text.split("\n", 1)[1].strip() or "[]")
    except Exception:
        return [], {}
    out = []
    meta: dict = {}
    for entry in data if isinstance(data, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get(META_KEY), dict):
            meta = entry[META_KEY]
        if isinstance(entry, dict) and isinstance(entry.get(NOTIFIED_KEY), list):
            for k in entry[NOTIFIED_KEY]:
                if isinstance(k, str) and k not in _notified_order:
                    _notified_order.append(k)
            del _notified_order[:-MAX_NOTIFIED_KEYS]
        if isinstance(entry, dict) and isinstance(entry.get(KEY), list):
            for rec in entry[KEY]:
                try:
                    out.append({
                        "user_id": int(rec[0]),
                        "chat_id": int(rec[1]),
                        "lang": "en" if rec[2] == "en" else "fa",
                        "message_id": int(rec[3]) if rec[3] else None,
                        "boot": str(rec[4]),
                        "ts": float(rec[5]) if len(rec) > 5 and rec[5] else 0.0,
                    })
                except Exception:
                    continue
    return out, meta


def parse_records(text: Optional[str]) -> list:
    return parse_state(text)[0]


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
            "ts": time.time(),
        }
        _schedule_write()
        return _next_token
    except Exception:
        return None


def replace_message(chat_id, old_id, new_id) -> None:
    try:
        changed = False
        for rec in _records.values():
            if rec.get("chat_id") == int(chat_id) and rec.get("message_id") == old_id:
                rec["message_id"] = int(new_id)
                changed = True
        if changed:
            _schedule_write()
    except Exception:
        pass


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
    if _archive_id() is None or _frozen:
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
                    note_pinned_text(getattr(pinned, "text", None))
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
    global _writer_task, _frozen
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
        _frozen = True  # mark this write as the shutdown flush; later writes are refused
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
        note_pinned_text(text)
        return parse_records(text)
    except Exception as exc:
        logger.warning("In-flight state read failed (%s)", type(exc).__name__)
        return None


async def _notify(bot, rec: dict) -> bool:
    """Tell one user. Returns True when done (sent, or impossible such as blocked)."""
    from telegram.error import Forbidden, BadRequest, RetryAfter
    text = message_for(rec["lang"])
    chat_id = rec["chat_id"]
    if _forbidden_chat(chat_id):
        logger.info("In-flight notice skipped: chat %s is not a private user chat.", chat_id)
        return True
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


async def check_interrupted(bot, final: bool = False) -> int:
    records = await _read_records(bot)
    if records is None and not _previous:
        return 0
    notified = 0
    changed = False
    to_send = []
    now = time.time()
    for key, rec in list(_previous.items()):
        if key in _notified:
            _previous.pop(key, None)
            changed = True
            continue
        # Wait for the old container's shutdown flush, unless this is the final check (crash).
        if not final and rec["boot"] not in _prev_shutdown:
            continue
        _notified.add(key)
        _previous.pop(key, None)
        changed = True
        if _nkey(rec) in _notified_order:
            logger.info("In-flight notice skipped: user %s was already told about this download.", rec["user_id"])
            continue
        if _is_stale(rec, now):
            logger.info("In-flight notice skipped: stale record for user %s.", rec["user_id"])
            continue
        if _forbidden_chat(rec["chat_id"]) or _resume_owns(rec):
            logger.info("In-flight notice skipped for user %s (channel/archive chat or handled by auto-resume).", rec["user_id"])
            continue
        _remember_notified(rec)
        to_send.append(rec)
    if changed:
        # Persist the removal and the "already told" marker BEFORE sending, so a crash,
        # restart or re-read of the stored state can never send the notice again.
        await write_state(bot)
    for rec in to_send:
        if await _notify(bot, rec):
            notified += 1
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


async def capture_previous(bot) -> None:
    """Read the pinned state once at startup (covers AUTO_DELETE_SECONDS <= 0, when restore skips it)."""
    await _read_records(bot)


async def _startup_checks(bot) -> None:
    try:
        await capture_previous(bot)
        last = len(CHECK_DELAYS) - 1
        for i, delay in enumerate(CHECK_DELAYS):
            await asyncio.sleep(delay)
            await check_interrupted(bot, final=(i == last))
        if _previous:
            logger.info("In-flight startup checks done; %d earlier-process record(s) still un-notified.", len(_previous))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("In-flight startup check failed (%s)", type(exc).__name__)
