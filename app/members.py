"""شمارنده دائمی اعضای ربات — رایگان، بدون سرویس جانبی.

هر کاربر متمایز تلگرام که در چت خصوصی ربات را استارت کند یا از آن استفاده کند ثبت می‌شود
(شناسه + زمان اولین دیده‌شدن).

محل ذخیره دائمی (دیسک رایگان رندر موقتی است):
- خود فهرست در پیام‌های «سیستمی» سنجاق‌نشده در کانال خصوصی Rado Archive نگه داشته می‌شود
  (هر پیام تا ~۳۵۰۰ کاراکتر داده فشرده base85؛ با زیاد شدن اعضا پیام‌های بیشتری اضافه می‌شود).
- شناسه آن پیام‌ها در توضیحات (description) همان کانال با نشانه «RSM1:» ثبت می‌شود، چون
  getChat فقط آخرین پیام سنجاق‌شده را برمی‌گرداند و پیام سنجاق‌شده فعلی مال وضعیت حذف خودکار است.
  سنجاق دوم ساخته نمی‌شود و پیام وضعیت حذف خودکار دست نمی‌خورد.
- خواندن پیام‌ها با شناسه از طریق کلاینت MTProto (Telethon) انجام می‌شود؛ Bot API چنین امکانی ندارد.
- اگر MTProto یا توضیحات در دسترس نباشد، فهرست کوچک به‌صورت فشرده داخل همان پیام سنجاق‌شده وضعیت
  حذف خودکار (به‌صورت یک عنصر اضافه در آرایه JSON که کد قبلی نادیده‌اش می‌گیرد) نگه داشته می‌شود.

هم‌پوشانی کانتینرهای رندر: ادغام همیشه اجتماع (union) است و اولین زمان دیده‌شدنِ زودتر نگه داشته می‌شود.
بعد از بالا آمدن، فهرست چند بار دیگر (۸/۱۵/۳۰/۶۰ ثانیه) دوباره خوانده و ادغام می‌شود و هنگام خاموشی flush می‌شود.
ثبت عضو فقط در حافظه انجام می‌شود و هیچ درخواست شبکه‌ای مسیر کاربر را کند نمی‌کند.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import zlib
from pathlib import Path
from typing import Optional

from app.config import ADMIN_CHAT_ID, DATA_DIR

logger = logging.getLogger("tg-downloader-bot.members")

MEMBERS_HEADER = "🗂 RadoSave Members (System — Do Not Delete)"
_DESC_MARKER_RE = re.compile(r"\s*\[?RSM1:([0-9,]*)\]?\s*")
_DESC_LIMIT = 255
_CHUNK_CHARS = 3500
_SAVE_DEBOUNCE = 8.0
_LATE_DELAYS = (8.0, 15.0, 30.0, 60.0)
_PINNED_FALLBACK_MAX = 3000  # حداکثر کاراکتر برای نسخه پشتیبان داخل پیام سنجاق‌شده

_members: dict[int, int] = {}  # user_id -> first_seen unix
_chunk_ids: list[int] = []
_archive_id: Optional[int] = None
_bot = None
_loaded = False
_dirty = False
_save_task: Optional[asyncio.Task] = None
_late_task: Optional[asyncio.Task] = None
_lock: Optional[asyncio.Lock] = None
_desc_supported = True
_last_remote_mode = "none"
_chunks_unreadable = False
_chunks_missing = False  # read ok but storage message(s) deleted
_pinned_blob_seen: Optional[str] = None  # آخرین blob اعضا که در پیام سنجاق‌شده دیده شد


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _local_path() -> Path:
    return Path(DATA_DIR) / "members.json"


# ---------- کدگذاری ----------
def _varint(out: bytearray, x: int) -> None:
    while True:
        b = x & 0x7F
        x >>= 7
        out.append(b | (0x80 if x else 0))
        if not x:
            return


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    shift = 0
    result = 0
    while True:
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def encode_members(members: dict) -> str:
    out = bytearray()
    items = sorted((int(u), int(ts)) for u, ts in members.items())
    _varint(out, len(items))
    prev = 0
    for uid, _ in items:
        _varint(out, uid - prev)
        prev = uid
    for _, ts in items:
        _varint(out, max(0, ts))
    return base64.b85encode(zlib.compress(bytes(out), 9)).decode("ascii")


def decode_members(blob: str) -> dict:
    try:
        data = zlib.decompress(base64.b85decode(blob.strip().encode("ascii")))
        count, pos = _read_varint(data, 0)
        ids = []
        prev = 0
        for _ in range(count):
            delta, pos = _read_varint(data, pos)
            prev += delta
            ids.append(prev)
        out = {}
        for uid in ids:
            ts, pos = _read_varint(data, pos)
            out[int(uid)] = int(ts)
        return out
    except Exception:
        return {}


def chunk_payloads(members: dict) -> list[str]:
    blob = encode_members(members)
    parts = [blob[i:i + _CHUNK_CHARS] for i in range(0, len(blob), _CHUNK_CHARS)] or [""]
    total = len(parts)
    return [f"{MEMBERS_HEADER}\npart {i + 1}/{total}\n{part}" for i, part in enumerate(parts)]


def parse_chunk(text: Optional[str]) -> Optional[tuple[int, int, str]]:
    if not text or not text.startswith(MEMBERS_HEADER):
        return None
    lines = text.split("\n", 3)
    if len(lines) < 3:
        return None
    m = re.match(r"part (\d+)/(\d+)", lines[1].strip())
    if not m:
        return None
    body = lines[2].strip() if len(lines) >= 3 else ""
    return int(m.group(1)), int(m.group(2)), body


# ---------- توضیحات کانال ----------
def parse_description(desc: Optional[str]) -> tuple[str, list[int]]:
    desc = desc or ""
    m = _DESC_MARKER_RE.search(desc)
    if not m:
        return desc, []
    ids = [int(x) for x in m.group(1).split(",") if x.strip().isdigit()]
    base = (desc[:m.start()] + desc[m.end():]).strip()
    return base, ids


def build_description(base: str, ids: list[int]) -> Optional[str]:
    marker = "[RSM1:" + ",".join(str(i) for i in ids) + "]"
    text = (base + "\n" + marker) if base else marker
    if len(text) > _DESC_LIMIT:
        return None
    return text


# ---------- وضعیت در حافظه ----------
def merge(other: dict) -> int:
    """اجتماع: عضو جدید اضافه و زمان اولین دیده‌شدنِ زودتر نگه داشته می‌شود. تعداد اضافه‌شده را برمی‌گرداند."""
    global _dirty
    added = 0
    for uid, ts in other.items():
        uid, ts = int(uid), int(ts)
        cur = _members.get(uid)
        if cur is None:
            _members[uid] = ts
            added += 1
            _dirty = True
        elif ts and (not cur or ts < cur):
            _members[uid] = ts
            _dirty = True
    return added


def note_user(user_id: Optional[int], now: Optional[float] = None) -> None:
    """ثبت عضو در حافظه (بدون شبکه). هرگز استثنا پرتاب نمی‌کند."""
    global _dirty
    try:
        if not user_id:
            return
        uid = int(user_id)
        if uid in _members:
            return
        _members[uid] = int(now if now is not None else time.time())
        _dirty = True
        _schedule_save()
    except Exception:
        pass


def stats(now: Optional[float] = None) -> tuple[int, int]:
    now = now if now is not None else time.time()
    recent = sum(1 for ts in _members.values() if ts and now - ts <= 86400)
    return len(_members), recent


def _save_local() -> None:
    try:
        path = _local_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps([[u, t] for u, t in _members.items()]), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _load_local() -> dict:
    try:
        path = _local_path()
        if path.is_file():
            return {int(u): int(t) for u, t in json.loads(path.read_text(encoding="utf-8") or "[]")}
    except Exception:
        pass
    return {}


# ---------- خواندن/نوشتن از راه دور ----------
async def _mt_get_messages(archive_id: int, ids: list[int]) -> Optional[list]:
    try:
        from app import mtproto_uploader
        from app.config import is_mtproto_enabled
        if not is_mtproto_enabled():
            return None
        client = await mtproto_uploader.get_client()
        msgs = await client.get_messages(archive_id, ids=ids)
        return list(msgs) if msgs is not None else []
    except Exception as exc:
        logger.warning("Members: MTProto read failed (%s: %s)", type(exc).__name__, str(exc)[:120])
        return None


async def _read_remote(bot) -> tuple[bool, dict, str]:
    """(available, members, mode). mode: description | pinned | none"""
    global _chunk_ids
    if _archive_id is None or bot is None:
        return False, {}, "none"
    try:
        chat = await bot.get_chat(_archive_id)
    except Exception as exc:
        logger.warning("Members: get_chat failed (%s)", type(exc).__name__)
        return False, {}, "none"
    global _chunks_unreadable, _chunks_missing
    _chunks_unreadable = False
    _chunks_missing = False
    _, ids = parse_description(getattr(chat, "description", None))
    if ids:
        msgs = await _mt_get_messages(_archive_id, ids)
        if msgs is not None:
            parts: dict[int, str] = {}
            total = None
            for msg in msgs:
                parsed = parse_chunk(getattr(msg, "message", None) or getattr(msg, "text", None)) if msg else None
                if parsed:
                    parts[parsed[0]] = parsed[2]
                    total = parsed[1]
            if total and len(parts) >= total and all(i in parts for i in range(1, total + 1)):
                blob = "".join(parts[i] for i in range(1, total + 1))
                decoded = decode_members(blob) if blob else {}
                if decoded or not blob:
                    _chunk_ids = list(ids)
                    return True, decoded, "description"
            gone = sum(1 for msg in msgs if _message_gone(msg))
            if gone or len(msgs) < len(ids):
                # Read succeeded but storage message(s) were deleted: recreate from memory + pinned redundancy.
                _chunks_missing = True
                logger.warning("Members: %d storage message(s) deleted (ids %s); will recreate storage.", gone, ids)
                _chunk_ids = list(ids)
                pinned_blob = _pinned_blob_from_chat(chat)
                return True, (decode_members(pinned_blob) if pinned_blob else {}), "missing"
            logger.warning("Members: chunk messages incomplete (%d ids); trying pinned fallback.", len(ids))
            _chunks_unreadable = True
        else:
            _chunks_unreadable = True
        _chunk_ids = list(ids)
    # نسخه پشتیبان: داخل پیام سنجاق‌شده وضعیت حذف خودکار
    pinned = getattr(chat, "pinned_message", None)
    text = getattr(pinned, "text", None) if pinned is not None else None
    blob = pinned_members_blob(text)
    if blob:
        global _pinned_blob_seen
        _pinned_blob_seen = blob
        return True, decode_members(blob), "pinned"
    return True, {}, "none"


def _message_gone(msg) -> bool:
    """Deleted message: None or MessageEmpty."""
    if msg is None:
        return True
    return type(msg).__name__ == "MessageEmpty"


def _pinned_blob_from_chat(chat) -> Optional[str]:
    pinned = getattr(chat, "pinned_message", None)
    text = getattr(pinned, "text", None) if pinned is not None else None
    return pinned_members_blob(text)


def pinned_members_blob(text: Optional[str]) -> Optional[str]:
    if not text or "\n" not in text:
        return None
    try:
        data = json.loads(text.split("\n", 1)[1].strip() or "[]")
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    for entry in data:
        if isinstance(entry, dict) and "rsm" in entry:
            return str(entry.get("rsm") or "")
    return None


def note_pinned_text(text: Optional[str]) -> None:
    """هنگام خواندن پیام سنجاق‌شده توسط حذف خودکار، blob اعضا را به خاطر بسپار."""
    global _pinned_blob_seen
    try:
        blob = pinned_members_blob(text)
        if blob:
            _pinned_blob_seen = blob
            decoded = decode_members(blob)
            if decoded and _loaded:
                merge(decoded)
    except Exception:
        pass


def pinned_extra_entries() -> list:
    """عنصری که نویسنده وضعیت حذف خودکار به آرایه JSON اضافه می‌کند (فقط در حالت پشتیبان)."""
    # Redundant copy: kept in the pinned auto-delete state even when the description storage is healthy,
    # so deleting one members message does not lose the list. The dict element is ignored by auto-delete readers.
    if not _loaded:
        # هنوز فهرست بارگذاری نشده (مثلاً بازیابی حذف خودکار در شروع): blob موجود حفظ می‌شود.
        return [{"rsm": _pinned_blob_seen}] if _pinned_blob_seen else []
    if not _members:
        return []
    blob = encode_members(_members)
    if len(blob) > _PINNED_FALLBACK_MAX:
        return []
    return [{"rsm": blob}]


async def _write_remote(bot) -> bool:
    global _chunk_ids, _dirty, _last_remote_mode, _desc_supported, _chunks_missing
    if _archive_id is None or bot is None:
        return False
    async with _get_lock():
        # قبل از نوشتن، نسخه راه دور را ادغام کن تا چیزی از کانتینر دیگر پاک نشود.
        available, remote, mode = await _read_remote(bot)
        if available and remote:
            merge(remote)
        if not available:
            return False
        wrote = False
        if _desc_supported and _chunks_unreadable and not _chunks_missing and _chunk_ids:
            # فهرست ذخیره‌شده خوانده نشد: چیزی نمی‌نویسیم تا فهرست قبلی از دست نرود.
            logger.warning("Members: stored list unreadable; skipping save to avoid overwriting it.")
            _save_local()
            return False
        if _desc_supported:
            try:
                chat = await bot.get_chat(_archive_id)
                base, ids = parse_description(getattr(chat, "description", None))
                ids = ids or list(_chunk_ids)
                recreate = _chunks_missing
                payloads = chunk_payloads(_members)
                new_ids = [] if recreate else list(ids)
                for idx, payload in enumerate(payloads):
                    if idx < len(new_ids):
                        try:
                            await bot.edit_message_text(chat_id=_archive_id, message_id=new_ids[idx], text=payload)
                        except Exception as exc:
                            low = str(exc).lower()
                            if "not modified" in low:
                                pass
                            elif "not found" in low or "message_id_invalid" in low or "message to edit" in low:
                                msg = await bot.send_message(_archive_id, payload, disable_notification=True)
                                new_ids[idx] = int(msg.message_id)
                            else:
                                raise
                    else:
                        msg = await bot.send_message(_archive_id, payload, disable_notification=True)
                        new_ids.append(int(msg.message_id))
                # پیام‌های اضافه قبلی (اگر فهرست کوچک‌تر شد) فقط خالی نمی‌شوند؛ دست نمی‌خورند مگر برای علامت پایان.
                used = new_ids[:len(payloads)]
                if recreate:
                    logger.info("Members: storage recreated in archive (messages %s, replaced deleted %s).", used, ids)
                if used != ids:
                    desc = build_description(base, used)
                    if desc is None:
                        raise RuntimeError("archive description too long for member pointer")
                    await bot.set_chat_description(_archive_id, desc)
                _chunk_ids = used
                _last_remote_mode = "description"
                wrote = True
                if recreate:
                    _chunks_missing = False
            except Exception as exc:
                logger.warning("Members: description/chunk save failed (%s: %s); using pinned fallback.",
                               type(exc).__name__, str(exc)[:150])
        if not wrote:
            _last_remote_mode = "pinned"
            try:
                from app import handlers
                wrote = await handlers._write_archive_auto_delete_state(bot)
                if wrote and not handlers._auto_delete_state_message_id:
                    wrote = False
            except Exception as exc:
                logger.warning("Members: pinned fallback save failed (%s)", type(exc).__name__)
                wrote = False
        if wrote and _last_remote_mode == "description":
            await _sync_pinned_redundancy(bot)
        if wrote:
            _dirty = False
        _save_local()
        return wrote


async def _sync_pinned_redundancy(bot) -> None:
    """Keep a redundant copy of the member list inside the pinned auto-delete state (only if changed)."""
    try:
        extra = pinned_extra_entries()
        if not extra:
            return
        chat = await bot.get_chat(_archive_id)
        current = _pinned_blob_from_chat(chat)
        if current == extra[0]["rsm"]:
            return
        from app import handlers
        await handlers._write_archive_auto_delete_state(bot)
    except Exception as exc:
        logger.info("Members: pinned redundancy sync skipped (%s)", type(exc).__name__)


def _schedule_save() -> None:
    global _save_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _save_task is None or _save_task.done():
        _save_task = loop.create_task(_debounced_save())


async def _debounced_save() -> None:
    try:
        while _dirty:
            await asyncio.sleep(_SAVE_DEBOUNCE)
            if _dirty:
                await _write_remote(_bot)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Members: debounced save failed (%s)", type(exc).__name__)


async def restore_members(bot, archive_id: Optional[int]) -> int:
    """در شروع: ادغام فایل محلی + نسخه راه دور + مالک ربات."""
    global _bot, _archive_id, _loaded, _last_remote_mode
    _bot = bot
    try:
        _archive_id = int(archive_id) if archive_id is not None else None
    except (TypeError, ValueError):
        _archive_id = None
    merge(_load_local())
    available, remote, mode = await _read_remote(bot)
    if remote:
        merge(remote)
    if mode != "none":
        _last_remote_mode = mode
    note_user(ADMIN_CHAT_ID)
    _loaded = True
    if available:
        await _write_remote(bot)
        _start_late_reconcile(bot)
    total, recent = stats()
    logger.info("Members restore completed: %d members (%d in last 24h; storage %s, archive %s).",
                total, recent, _last_remote_mode, "available" if available else "unavailable")
    return total


def _start_late_reconcile(bot) -> None:
    global _late_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _late_task is None or _late_task.done():
        _late_task = loop.create_task(_late_reconcile(bot))


async def _late_reconcile(bot) -> None:
    """کانتینر قبلی هنگام خاموشی (بعد از بازیابی ما) فهرست را flush می‌کند؛ دوباره می‌خوانیم و اجتماع می‌گیریم."""
    try:
        for delay in _LATE_DELAYS:
            await asyncio.sleep(delay)
            available, remote, mode = await _read_remote(bot)
            if not available:
                continue
            added = merge(remote) if remote else 0
            if added:
                logger.info("Members late reconcile: %d member(s) merged from remote.", added)
            # اگر کانتینر قبلی نسخه پشتیبان سنجاق‌شده را پاک کرده یا فهرست ما ذخیره نشده، دوباره بنویس.
            if _dirty or (mode == "pinned" and _last_remote_mode != "description" and remote.keys() != _members.keys()):
                await _write_remote(bot)
            elif mode != "description" and _last_remote_mode == "description" and _chunk_ids:
                pass
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Members late reconcile failed (%s)", type(exc).__name__)


async def flush_members(bot=None) -> None:
    global _save_task
    task = _save_task
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    _save_task = None
    _save_local()
    if _archive_id is None:
        return
    try:
        await asyncio.wait_for(_write_remote(bot or _bot), timeout=20)
        logger.info("Members flushed on shutdown (%d members, storage %s).", len(_members), _last_remote_mode)
    except Exception as exc:
        logger.warning("Members flush on shutdown failed (%s)", type(exc).__name__)


async def track_update(update, context) -> None:
    """هندلر گروه -۱: هر کاربر چت خصوصی را ثبت می‌کند. هرگز جلوی پردازش را نمی‌گیرد."""
    try:
        chat = getattr(update, "effective_chat", None)
        user = getattr(update, "effective_user", None)
        if chat is None or user is None:
            return
        if getattr(chat, "type", None) != "private":
            return
        if getattr(user, "is_bot", False):
            return
        note_user(getattr(user, "id", None))
    except Exception:
        pass


def _fa_num(n: int) -> str:
    return str(n).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


async def stats_command(update, context) -> None:
    """/stats فقط برای مالک ربات؛ برای بقیه نادیده گرفته می‌شود."""
    try:
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        uid = getattr(user, "id", None)
        cid = getattr(chat, "id", None)
        if uid != ADMIN_CHAT_ID and cid != ADMIN_CHAT_ID:
            return
        if chat is not None and getattr(chat, "type", "private") != "private":
            return
        # قبل از پاسخ، نسخه راه دور را ادغام کن (بهترین تلاش)
        try:
            available, remote, _mode = await asyncio.wait_for(_read_remote(context.bot), timeout=10)
            if remote:
                merge(remote)
        except Exception:
            pass
        total, recent = stats()
        text = (
            "📊 آمار اعضای @RadoSave_bot\n\n"
            f"👥 کل اعضا: {_fa_num(total)}\n"
            f"🆕 عضو جدید در ۲۴ ساعت گذشته: {_fa_num(recent)}"
        )
        await update.effective_message.reply_text(text)
    except Exception as exc:
        logger.warning("/stats failed (%s)", type(exc).__name__)


def reset_for_tests() -> None:
    global _dirty, _loaded, _chunk_ids, _archive_id, _bot, _lock, _last_remote_mode, _desc_supported, _pinned_blob_seen
    _pinned_blob_seen = None
    _members.clear()
    _chunk_ids = []
    _archive_id = None
    _bot = None
    _loaded = False
    _dirty = False
    _lock = None
    _last_remote_mode = "none"
    _desc_supported = True
    try:
        p = _local_path()
        if p.exists():
            p.unlink()
    except Exception:
        pass
