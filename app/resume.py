"""Automatically resume jobs that a restart interrupted (deploy, Render restart, OOM).

Render's disk is ephemeral, so every in-flight user job is written durably to the private
archive channel:

* a JSON document "radosave-jobs.json" in the archive channel holds the full job records
  (chat, user, link or Telegram file_id, tool, format/quality, status message, stage,
  subtitle font/style, saved subtitle transcript, archive copies of finished outputs);
* a pointer to that document (message id + file id) is kept in the pinned auto-delete state
  message as one extra JSON element {"rsjb": [message_id, file_id, boot_id, shutdown_flag]}.

Each record carries the boot id of the process that owns it. On startup, records of an
earlier process that are unfinished, younger than MAX_AGE_SECONDS and resumed fewer than
MAX_RESUMES times are re-run automatically. The old "please send the link again" message is
only sent when a job cannot be resumed or finally fails.
"""
from __future__ import annotations

import asyncio
import contextvars
import io
import json
import logging
import time
import uuid
from typing import Optional

logger = logging.getLogger("tg-downloader-bot.resume")

BOOT_ID = uuid.uuid4().hex[:8]
KEY = "rsjb"
DOC_NAME = "radosave-jobs.json"
MAX_AGE_SECONDS = 30 * 60
MAX_RESUMES = 2
KEEP_DONE_SECONDS = 60 * 60
MAX_JOBS = 60
# Render starts the new container before stopping the old one. Wait for the old one's
# shutdown flush; if it never comes (crash / OOM) act after CRASH_WAIT seconds.
FIRST_CHECK_DELAY = 20.0
CRASH_WAIT = 150.0
RECHECK_INTERVAL = 15.0

MSG_RESUMED_FA = "🔄 ربات دوباره راه‌اندازی شد. دانلودت خودکار از سر گرفته شد…"
MSG_RESUMED_EN = "🔄 The bot restarted. Your download has been resumed automatically…"
MSG_RESUMED_SUB_FA = "🔄 ربات دوباره راه‌اندازی شد. ساخت زیرنویس فارسی خودکار از سر گرفته شد…"
MSG_RESUMED_SUB_EN = "🔄 The bot restarted. Adding Persian subtitles has been resumed automatically…"
MSG_FAILED_FA = "⚠️ ربات وسط دانلودت دوباره راه‌اندازی شد و دانلود قطع شد. لطفاً لینک رو دوباره بفرست."
MSG_FAILED_EN = "⚠️ The bot restarted during your download and it was interrupted. Please send the link again."

_jobs: dict = {}            # job_id -> record (all boots, as last loaded/written)
_current: contextvars.ContextVar = contextvars.ContextVar("resume_job", default=None)
_bot = None
_pointer: Optional[dict] = None     # {"m": msg id, "f": file id}
_loaded = False
_load_lock: Optional[asyncio.Lock] = None
_write_lock: Optional[asyncio.Lock] = None
_shutting_down = False
_prev_shutdown = False
_prev_writer: Optional[str] = None
_dirty_during_write = False
_startup_task: Optional[asyncio.Task] = None
_resumed_ids: set = set()
_legacy_pending: list = []



_background_tasks: set = set()


def _spawn(coro):
    """create_task that keeps a strong reference until the task finishes."""
    task = asyncio.get_running_loop().create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def message_resumed(lang: str, media_type: str = "") -> str:
    if media_type == "subtitle":
        return MSG_RESUMED_SUB_EN if lang == "en" else MSG_RESUMED_SUB_FA
    return MSG_RESUMED_EN if lang == "en" else MSG_RESUMED_FA


def _private_chat(chat_id) -> bool:
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return False
    aid = _archive_id()
    return cid > 0 and (aid is None or cid != int(aid))


def message_failed(lang: str) -> str:
    return MSG_FAILED_EN if lang == "en" else MSG_FAILED_FA


def _archive_id() -> Optional[int]:
    try:
        from app.handlers import get_archive_channel_id
        aid = get_archive_channel_id()
        return int(aid) if aid is not None else None
    except Exception:
        return None


def _locks():
    global _load_lock, _write_lock
    if _load_lock is None:
        _load_lock = asyncio.Lock()
    if _write_lock is None:
        _write_lock = asyncio.Lock()
    return _load_lock, _write_lock


# ---------------- pinned pointer ----------------

def pinned_entries() -> list:
    """Element added by the auto-delete state writer so rewrites keep the pointer."""
    try:
        if _pointer is None:
            return []
        flag = 1 if _shutting_down else 0
        return [{KEY: [int(_pointer["m"]), str(_pointer["f"]), BOOT_ID, flag]}]
    except Exception:
        return []


def note_pinned_text(text: Optional[str]) -> None:
    """Called whenever the pinned state message is read."""
    global _pointer, _prev_shutdown, _prev_writer
    try:
        if not text or "\n" not in text:
            return
        data = json.loads(text.split("\n", 1)[1].strip() or "[]")
        for entry in data if isinstance(data, list) else []:
            if isinstance(entry, dict) and isinstance(entry.get(KEY), list):
                rec = entry[KEY]
                m, f = int(rec[0]), str(rec[1])
                writer = str(rec[2]) if len(rec) > 2 else ""
                flag = bool(rec[3]) if len(rec) > 3 else False
                if _pointer is None or _pointer.get("m") != m or _pointer.get("f") != f:
                    if _pointer is None or writer != BOOT_ID:
                        _pointer = {"m": m, "f": f}
                        if writer != BOOT_ID:
                            _loaded_reset()
                if writer and writer != BOOT_ID:
                    _prev_writer = writer
                    if flag:
                        _prev_shutdown = True
    except Exception:
        pass


_resend_preserved = False


def _mark_resend_preserved() -> None:
    global _resend_preserved
    _resend_preserved = True


def _loaded_reset() -> None:
    global _loaded, _resend_preserved
    _loaded = False
    _resend_preserved = False


# ---------------- document storage ----------------

def _serialize() -> bytes:
    now = time.time()
    jobs = []
    for r in _jobs.values():
        if r.get("status") in ("done", "failed", "notified") and now - float(r.get("updated", 0)) > KEEP_DONE_SECONDS:
            continue
        jobs.append(r)
    jobs.sort(key=lambda r: float(r.get("created", 0)))
    jobs = jobs[-MAX_JOBS:]
    doc = {"v": 1, "jobs": jobs}
    from app import subtitle_resend
    resend = subtitle_resend.snapshot()
    if resend:
        doc["resend"] = resend
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def _download_doc(bot, pointer: dict) -> Optional[dict]:
    try:
        f = await bot.get_file(pointer["f"])
        data = await f.download_as_bytearray()
        doc = json.loads(bytes(data).decode("utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception as exc:
        logger.warning("Resume: could not read jobs document (%s: %s)", type(exc).__name__, str(exc)[:120])
        return None


def _merge_doc(doc: Optional[dict]) -> None:
    if not doc:
        return
    try:
        from app import subtitle_resend
        subtitle_resend.merge(doc.get("resend"))
    except Exception as exc:
        logger.warning("Resume: could not read resend records (%s)", type(exc).__name__)
    for r in doc.get("jobs") or []:
        if not isinstance(r, dict) or not r.get("id"):
            continue
        mine = _jobs.get(r["id"])
        if mine is None:
            _jobs[r["id"]] = r
            continue
        # A finished state always wins over an unfinished one.
        if r.get("status") in ("done", "failed", "notified") and mine.get("status") not in ("done", "failed", "notified"):
            mine["status"] = r["status"]
        if r.get("delivered") and not mine.get("delivered"):
            mine["delivered"] = r["delivered"]


async def _read_pointer_from_archive(bot) -> None:
    archive_id = _archive_id()
    if archive_id is None or bot is None:
        return
    try:
        from app import handlers as H
        chat = await bot.get_chat(archive_id)
        pinned = getattr(chat, "pinned_message", None)
        if pinned is not None and H._pinned_is_state_message(pinned):
            note_pinned_text(getattr(pinned, "text", None) or getattr(pinned, "caption", None))
    except Exception as exc:
        logger.info("Resume: pinned state read failed (%s)", type(exc).__name__)


async def load(bot, force: bool = False) -> bool:
    global _loaded, _bot
    _bot = bot or _bot
    if _loaded and not force:
        return True
    load_lock, _ = _locks()
    async with load_lock:
        if _loaded and not force:
            return True
        if _pointer is None:
            await _read_pointer_from_archive(bot)
        if _pointer is not None:
            doc = await _download_doc(bot, _pointer)
            if doc is None:
                return False
            _merge_doc(doc)
        _loaded = True
        return True


async def _write_pointer(bot) -> None:
    """Rewrite the pinned state message so it carries the current pointer."""
    try:
        from app import handlers as H
        await H._write_archive_auto_delete_state(bot)
    except Exception as exc:
        logger.warning("Resume: pointer write failed (%s)", type(exc).__name__)


async def save(bot=None) -> bool:
    """Write the jobs document durably. Never raises."""
    global _pointer
    bot = bot or _bot
    archive_id = _archive_id()
    if archive_id is None or bot is None:
        return False
    _, write_lock = _locks()
    async with write_lock:
        try:
            from telegram import InputFile, InputMediaDocument
            if not _loaded and not _resend_preserved:
                # Never overwrite resend records written by an earlier process.
                from app import subtitle_resend
                if _pointer is None:
                    await _read_pointer_from_archive(bot)
                if _pointer is not None:
                    previous = await _download_doc(bot, _pointer)
                    if previous is None:
                        logger.warning("Resume: save skipped because the stored jobs document could not be read.")
                        return False
                    subtitle_resend.merge(previous.get("resend"))
                    _mark_resend_preserved()
            payload = _serialize()
            if _pointer is not None:
                try:
                    msg = await bot.edit_message_media(
                        chat_id=archive_id,
                        message_id=int(_pointer["m"]),
                        media=InputMediaDocument(
                            media=InputFile(io.BytesIO(payload), filename=DOC_NAME, attach=True),
                        ),
                    )
                    fid = getattr(getattr(msg, "document", None), "file_id", None)
                    if fid:
                        changed = fid != _pointer.get("f")
                        _pointer = {"m": int(_pointer["m"]), "f": fid}
                        if changed:
                            await _write_pointer(bot)
                    return True
                except Exception as exc:
                    low = str(exc).lower()
                    if "not modified" in low:
                        return True
                    if not ("not found" in low or "message_id_invalid" in low or "can't be edited" in low):
                        logger.warning("Resume: jobs document edit failed (%s: %s)", type(exc).__name__, str(exc)[:120])
                        return False
                    _pointer = None
            msg = await bot.send_document(
                chat_id=archive_id,
                document=InputFile(io.BytesIO(payload), filename=DOC_NAME),
                disable_notification=True,
                disable_content_type_detection=True,
            )
            fid = getattr(getattr(msg, "document", None), "file_id", None)
            if not fid:
                return False
            _pointer = {"m": int(msg.message_id), "f": fid}
            await _write_pointer(bot)
            logger.info("Resume: created jobs document %s in archive.", msg.message_id)
            return True
        except Exception as exc:
            logger.warning("Resume: jobs save failed (%s: %s)", type(exc).__name__, str(exc)[:150])
            return False


# ---------------- job lifecycle ----------------

def current_job() -> Optional[dict]:
    jid = _current.get()
    return _jobs.get(jid) if jid else None


def is_shutting_down() -> bool:
    return _shutting_down


class InterruptedByShutdown(Exception):
    """Raised before delivering when the process is shutting down; the job is resumed later."""


async def begin(bot, user_id, chat_id, lang, url, media_type, quality, message_id, extra: Optional[dict] = None) -> Optional[str]:
    """Record a new job durably. Returns job id (also set as current job in this task)."""
    global _bot
    try:
        if user_id is None or chat_id is None or not url:
            return None
        _bot = bot or _bot
        existing = current_job()
        if existing is not None and existing.get("boot") == BOOT_ID and existing.get("status") == "running":
            # A resumed job re-entering the normal flow keeps its original record.
            if isinstance(message_id, int):
                existing["message_id"] = message_id
            return existing["id"]
        jid = uuid.uuid4().hex[:12]
        now = time.time()
        rec = {
            "id": jid,
            "user_id": int(user_id),
            "chat_id": int(chat_id),
            "lang": "en" if lang == "en" else "fa",
            "url": str(url),
            "media_type": str(media_type),
            "quality": str(quality),
            "message_id": int(message_id) if isinstance(message_id, int) else None,
            "stage": "started",
            "status": "running",
            "created": now,
            "updated": now,
            "resumes": 0,
            "boot": BOOT_ID,
        }
        if extra:
            rec.update(extra)
        _jobs[jid] = rec
        _current.set(jid)
        if _archive_id() is not None and bot is not None:
            await load(bot)
            await save(bot)
        return jid
    except Exception as exc:
        logger.warning("Resume: begin failed (%s)", type(exc).__name__)
        return None


def adopt(jid: str) -> None:
    """Make an existing record the current job of this task (used when resuming)."""
    _current.set(jid)


async def update(bot=None, durable: bool = True, **fields) -> None:
    """Update the current job. Never raises."""
    try:
        rec = current_job()
        if rec is None:
            return
        changed = False
        for k, v in fields.items():
            if rec.get(k) != v:
                rec[k] = v
                changed = True
        if not changed:
            return
        rec["updated"] = time.time()
        if durable:
            await save(bot)
    except Exception:
        pass


def note_stage(stage: str) -> None:
    """Called from jobstate when a job changes stage; persists in the background."""
    try:
        rec = current_job()
        if rec is None or rec.get("stage") == stage:
            return
        rec["stage"] = stage
        rec["updated"] = time.time()
        try:
            _spawn(save())
        except RuntimeError:
            pass
    except Exception:
        pass


async def note_archived(items: list, bot=None) -> None:
    """Remember archive-channel copies of a finished output that is not yet delivered."""
    try:
        rec = current_job()
        if rec is None or not items:
            return
        rec["archived"] = items
        rec["stage"] = "archived"
        rec["updated"] = time.time()
        await save(bot)
    except Exception:
        pass


async def mark_delivered(bot=None) -> None:
    """The result reached the user: never deliver it again."""
    rec = current_job()
    if rec is None:
        return
    rec["delivered"] = True
    rec["stage"] = "delivered"
    rec["status"] = "done"
    rec["updated"] = time.time()
    await save(bot)


async def end(jid: Optional[str], bot=None) -> None:
    """Job finished normally (success or a failure already reported to the user)."""
    try:
        if not jid or jid not in _jobs:
            return
        rec = _jobs[jid]
        if _shutting_down and rec.get("status") == "running" and not rec.get("delivered"):
            rec["status"] = "resume"
        else:
            rec["status"] = "done"
        rec["updated"] = time.time()
        rec.pop("prepared", None)
        await save(bot)
    except Exception:
        pass
    finally:
        if _current.get() == jid:
            _current.set(None)


def check_shutdown_before_delivery() -> None:
    """If this process is shutting down, stop before sending so the next process delivers once."""
    if _shutting_down and current_job() is not None:
        raise InterruptedByShutdown()


# ---------------- subtitle transcript ----------------

def dump_prepared(prepared: dict) -> dict:
    bands = []
    for b in prepared.get("bands") or []:
        bands.append({
            "y0": b.y0, "y1": b.y1, "x0": b.x0, "x1": b.x1, "presence": b.presence,
            "intervals": [list(iv) for iv in (b.intervals or [])],
            **({"regions": b.regions} if getattr(b, "regions", None) is not None else {}),
        })
    segs = [[s.start, s.end, s.text] + ([s.words] if getattr(s, "words", None) else [])
            for s in prepared.get("fa_segments") or []]
    return {
        "out_w": prepared.get("out_w"), "out_h": prepared.get("out_h"),
        "scale_filter": prepared.get("scale_filter"),
        "bands": bands, "fa_segments": segs,
        "duration": prepared.get("duration"),
        "timings": dict(prepared.get("timings") or {}),
        "stt_provider": prepared.get("stt_provider"),
        "trans_provider": prepared.get("trans_provider"),
        "was_translated": prepared.get("was_translated"),
    }


def restore_prepared(data: dict, video_path, work_dir) -> dict:
    from app.subtitles import Segment, TextBand
    bands = [
        TextBand(y0=b["y0"], y1=b["y1"], x0=b["x0"], x1=b["x1"], presence=b.get("presence", 1.0),
                 intervals=[tuple(iv) for iv in b.get("intervals") or []],
                 regions=b.get("regions"))
        for b in data.get("bands") or []
    ]
    segs = [Segment(start=s[0], end=s[1], text=s[2], words=s[3] if len(s) > 3 else None)
            for s in data.get("fa_segments") or []]
    return {
        "video_path": video_path, "work_dir": work_dir,
        "out_w": data["out_w"], "out_h": data["out_h"], "scale_filter": data.get("scale_filter"),
        "bands": bands, "fa_segments": segs, "duration": data.get("duration"),
        "pipeline_start": time.monotonic(), "timings": dict(data.get("timings") or {}),
        "stt_provider": data.get("stt_provider"), "trans_provider": data.get("trans_provider"),
        "was_translated": data.get("was_translated"),
    }


# ---------------- shutdown ----------------

async def on_shutdown(bot=None) -> None:
    """SIGTERM: stop accepting new jobs, mark in-flight jobs for resume, persist."""
    global _shutting_down
    _shutting_down = True
    n = 0
    for rec in _jobs.values():
        if rec.get("boot") == BOOT_ID and rec.get("status") == "running" and not rec.get("delivered"):
            rec["status"] = "resume"
            rec["updated"] = time.time()
            n += 1
    if _archive_id() is None:
        return
    try:
        await asyncio.wait_for(save(bot), timeout=12)
        await asyncio.wait_for(_write_pointer(bot), timeout=8)
    except Exception as exc:
        logger.warning("Resume: shutdown save failed (%s)", type(exc).__name__)
    logger.info("Resume: shutdown marked %d in-flight job(s) for resume.", n)


def accepting_jobs() -> bool:
    return not _shutting_down


# ---------------- startup resume ----------------

class _ResumeMessage:
    """A stand-in for the status message so the normal download flow can edit it."""

    def __init__(self, bot, chat_id: int, message_id: Optional[int]):
        self._bot = bot
        self.chat_id = chat_id
        self.chat = type("C", (), {"id": chat_id, "type": "private"})()
        self.message_id = message_id

    async def edit_text(self, text: str, **kwargs):
        if self.message_id is None:
            return await self._send(text, **kwargs)
        kwargs.pop("reply_to_message_id", None)
        try:
            return await self._bot.edit_message_text(
                chat_id=self.chat_id, message_id=self.message_id, text=text, **kwargs)
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return None
            return await self._send(text, **kwargs)

    async def _send(self, text, **kwargs):
        kwargs.pop("reply_to_message_id", None)
        msg = await self._bot.send_message(self.chat_id, text, **kwargs)
        self.message_id = getattr(msg, "message_id", None)
        return msg

    async def delete(self):
        if self.message_id is None:
            return True
        try:
            return await self._bot.delete_message(chat_id=self.chat_id, message_id=self.message_id)
        except Exception:
            return False

    async def reply_text(self, text: str, **kwargs):
        return await self._send(text, **kwargs)


class _ResumeQuery:
    def __init__(self, message, user):
        self.message = message
        self.from_user = user

    async def edit_message_text(self, text: str, **kwargs):
        return await self.message.edit_text(text, **kwargs)

    async def answer(self, *args, **kwargs):
        return True


async def _tell(bot, rec: dict, text: str) -> None:
    from telegram.error import RetryAfter
    chat_id = rec["chat_id"]
    mid = rec.get("message_id")
    if mid:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=mid, text=text)
            return
        except RetryAfter as exc:
            await asyncio.sleep(float(getattr(exc, "retry_after", 3) or 3) + 0.5)
            try:
                await bot.edit_message_text(chat_id=chat_id, message_id=mid, text=text)
                return
            except Exception:
                pass
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return
    try:
        msg = await bot.send_message(chat_id, text)
        rec["message_id"] = getattr(msg, "message_id", mid)
    except Exception as exc:
        logger.info("Resume: cannot message chat %s (%s)", chat_id, type(exc).__name__)


def _candidates(now: float) -> list:
    out = []
    for rec in _jobs.values():
        if rec.get("boot") == BOOT_ID:
            continue
        if rec.get("status") in ("done", "failed", "notified"):
            continue
        if rec.get("owner_boot") == BOOT_ID:
            continue
        out.append(rec)
    return out


async def _deliver_archived(bot, rec: dict) -> bool:
    """If the finished output was already stored in the archive, copy it to the user."""
    archived = rec.get("archived")
    archive_id = _archive_id()
    if not archived or archive_id is None:
        return False
    from app import handlers as H
    # Older archived videos may be documents or incompatible codecs.
    # Re-run those jobs through the current delivery pipeline.
    if rec.get("media_type") in {"video", "subtitle"} and any(
        not item.get("gallery_mp4") for item in archived
    ):
        logger.info("Resume: regenerating legacy archived video for job %s.", rec.get("id"))
        return False
    sent_ids = []
    try:
        for item in archived:
            copied = await bot.copy_message(
                chat_id=rec["chat_id"],
                from_chat_id=archive_id,
                message_id=int(item["m"]),
                caption=item.get("caption"),
            )
            mid = H._delivery_msg_id(copied)
            if isinstance(mid, int):
                sent_ids.append(mid)
    except Exception as exc:
        logger.info("Resume: archived copy failed for job %s (%s); re-running instead.", rec["id"], type(exc).__name__)
        return False
    H._schedule_auto_delete_many(bot, rec["chat_id"], sent_ids)
    if rec.get("media_type") == "subtitle" and len(sent_ids) == 1 and len(archived) == 1:
        from types import SimpleNamespace
        from app import subtitle_resend
        subtitle_resend.note_archive(rec["chat_id"], sent_ids[0], archive_id, archive_mid=int(archived[0]["m"]))
        await subtitle_resend.register(
            SimpleNamespace(bot=bot), rec["chat_id"], rec.get("user_id"),
            SimpleNamespace(message_id=sent_ids[0]), archived[0].get("caption") or "")
    if rec.get("message_id"):
        try:
            await bot.delete_message(chat_id=rec["chat_id"], message_id=rec["message_id"])
        except Exception:
            pass
    rec["delivered"] = True
    rec["status"] = "done"
    logger.info("Resume: job %s delivered from archive copy (%d message(s)).", rec["id"], len(sent_ids))
    return True


async def _run_resumed(bot, rec: dict) -> None:
    from types import SimpleNamespace
    from app import handlers as H
    user = SimpleNamespace(id=rec["user_id"], is_bot=False, first_name="", username=None, language_code=None)
    msg = _ResumeMessage(bot, rec["chat_id"], rec.get("message_id"))
    query = _ResumeQuery(msg, user)
    context = SimpleNamespace(bot=bot, application=None, user_data={}, chat_data={}, bot_data={})
    adopt(rec["id"])
    try:
        # Force-join is checked again, exactly as for a normal job.
        if await H.must_join_channel(context, rec["user_id"]):
            H.flow_store.set_pending(
                rec["user_id"],
                H.PendingDownload(
                    url=rec["url"], media_type=rec["media_type"], quality=rec["quality"],
                    user_id=rec["user_id"], chat_id=rec["chat_id"], message_id=msg.message_id,
                ),
            )
            await H.safe_edit_message_text(
                query, H.t(rec["lang"], "force_join_prompt", channel=H.required_channel or ""),
                reply_markup=H._force_join_markup(rec["lang"]),
            )
            rec["status"] = "done"
            await save(bot)
            return
        if rec.get("cover_record") and rec["media_type"] in {"cover", "cover_ai", "cover_design"}:
            from app import cover_handlers
            cover_handlers.restore_record(rec["quality"], rec["cover_record"])
        await H._process_download(query, context, rec["url"], rec["media_type"], rec["quality"], rec["lang"])
        if rec.get("message_id") != msg.message_id and msg.message_id:
            rec["message_id"] = msg.message_id
    except InterruptedByShutdown:
        rec["status"] = "resume"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Resume: resumed job %s failed (%s: %s)", rec["id"], type(exc).__name__, str(exc)[:150])
        if not rec.get("delivered") and rec.get("status") not in ("done",):
            rec["status"] = "failed"
            # This job was already resumed (the user got the "resumed" message), so the
            # interrupted notice is not sent again.
            rec["fail_notified"] = True
            rec["status"] = "notified"
    finally:
        if rec.get("status") == "running" and rec.get("boot") == BOOT_ID and not _shutting_down:
            rec["status"] = "done"
        elif _shutting_down and rec.get("status") == "running" and not rec.get("delivered"):
            rec["status"] = "resume"
        rec["updated"] = time.time()
        await save(bot)


async def resume_interrupted(bot, final: bool = False) -> int:
    """Resume unfinished jobs of earlier processes. Returns number of jobs handled."""
    global _bot
    _bot = bot or _bot
    if _archive_id() is None or bot is None:
        return 0
    await _read_pointer_from_archive(bot)
    if not await load(bot, force=True):
        return 0
    now = time.time()
    handled = 0
    for rec in _candidates(now):
        if rec["id"] in _resumed_ids:
            continue
        # Wait for the old container's shutdown flush unless it crashed.
        if not final and not _prev_shutdown and rec.get("status") != "resume":
            continue
        _resumed_ids.add(rec["id"])
        handled += 1
        if rec.get("delivered"):
            rec["status"] = "done"
            logger.info("Resume: job %s had already been delivered; not sending again.", rec["id"])
            continue
        age = now - float(rec.get("created", now))
        resumes = int(rec.get("resumes", 0))
        if age > MAX_AGE_SECONDS or resumes >= MAX_RESUMES:
            rec["status"] = "notified"
            rec["updated"] = now
            # Stale jobs (older than 30 minutes) and jobs that were already resumed are
            # dropped silently: the "interrupted" notice is sent at most once per job.
            if age > MAX_AGE_SECONDS or resumes >= 1 or rec.get("delivered") or rec.get("fail_notified"):
                logger.info("Resume: job %s dropped without notice (age %.0fs, resumes %d).", rec["id"], age, resumes)
                await save(bot)
                continue
            rec["fail_notified"] = True
            await save(bot)  # persist before sending so a restart cannot repeat it
            if _private_chat(rec.get("chat_id")):
                await _tell(bot, rec, message_failed(rec["lang"]))
            logger.info("Resume: job %s not resumed (age %.0fs, resumes %d); user told.", rec["id"], age, resumes)
            continue
        rec["resumes"] = resumes + 1
        rec["boot"] = BOOT_ID
        rec["status"] = "running"
        rec["updated"] = now
        await save(bot)
        await _tell(bot, rec, message_resumed(rec["lang"], rec.get("media_type", "")))
        if await _deliver_archived(bot, rec):
            await save(bot)
            continue
        _spawn(_run_resumed(bot, rec))
        logger.info("Resume: job %s (%s) resumed automatically (attempt %d).", rec["id"], rec.get("media_type"), rec["resumes"])
    if handled:
        await save(bot)
    return handled


async def _startup(bot) -> None:
    try:
        started = time.monotonic()
        await asyncio.sleep(FIRST_CHECK_DELAY)
        while True:
            final = (time.monotonic() - started) >= CRASH_WAIT
            try:
                await resume_interrupted(bot, final=final)
            except Exception as exc:
                logger.warning("Resume: startup check failed (%s: %s)", type(exc).__name__, str(exc)[:120])
            pending = [r for r in _candidates(time.time()) if r["id"] not in _resumed_ids]
            if final or not pending:
                break
            await asyncio.sleep(RECHECK_INTERVAL)
        await _notify_legacy(bot)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Resume: startup task failed (%s)", type(exc).__name__)


async def _notify_legacy(bot) -> None:
    """Old-format in-flight records (previous version) have no job details: tell those users."""
    try:
        from app import inflight
        prev = list(getattr(inflight, "_previous", {}).items())
        known = {(r.get("user_id"), r.get("chat_id"), r.get("message_id")) for r in _jobs.values()}
        send = []
        for key, rec in prev:
            if key in inflight._notified:
                inflight._previous.pop(key, None)
                continue
            inflight._notified.add(key)
            inflight._previous.pop(key, None)
            if (rec["user_id"], rec["chat_id"], rec.get("message_id")) in known:
                continue
            if inflight._nkey(rec) in inflight._notified_order:
                continue
            if inflight._is_stale(rec) or inflight._forbidden_chat(rec["chat_id"]) or inflight._resume_owns(rec):
                continue
            inflight._remember_notified(rec)
            send.append(rec)
        # Remove the entries from the stored state before sending (never re-sent later).
        await inflight.write_state(bot)
        for rec in send:
            await inflight._notify(bot, rec)
    except Exception as exc:
        logger.info("Resume: legacy notice skipped (%s)", type(exc).__name__)


def start_startup_check(bot) -> None:
    global _startup_task, _bot
    _bot = bot or _bot
    if _archive_id() is None:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if _startup_task is None or _startup_task.done():
        _startup_task = asyncio.create_task(_startup(bot))
