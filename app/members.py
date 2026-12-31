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

ذخیره اصلی (فایل): فهرست به‌صورت یک فایل فشرده (gzip روی همان کدگذاری base85) در دو پیام «سندی»
سیستمی در Rado Archive نگه داشته می‌شود (نسخه اصلی + نسخه پشتیبان). به‌روزرسانی با editMessageMedia
روی همان پیام انجام می‌شود. اشاره‌گر کوچک و ثابت [RSMF:اصلی,پشتیبان] در توضیحات کانال است و
[RSML:...] شناسه پیام‌های متنی قدیمی را برای خواندن نوشته‌های کانتینر قبلی نگه می‌دارد.
اگر یک فایل پاک شود، از نسخه دیگر (یا پیام متنی قدیمی / پشتیبان سنجاق‌شده) بازیابی و دوباره ساخته می‌شود.
فایل‌ها با MTProto دانلود می‌شوند و سقف ۲۰ مگابایت Bot API رعایت می‌شود.

هم‌پوشانی کانتینرهای رندر: ادغام همیشه اجتماع (union) است و اولین زمان دیده‌شدنِ زودتر نگه داشته می‌شود.
بعد از بالا آمدن، فهرست چند بار دیگر (۸/۱۵/۳۰/۶۰ ثانیه) دوباره خوانده و ادغام می‌شود و هنگام خاموشی flush می‌شود.
ثبت عضو فقط در حافظه انجام می‌شود و هیچ درخواست شبکه‌ای مسیر کاربر را کند نمی‌کند.
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import io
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

MEMBERS_FILE_NAME = "radosave-members.txt.gz"
MEMBERS_FILE_MAGIC = b"RSMF1\n"
_FILE_MARKER_RE = re.compile(r"\s*\[RSMF:([0-9,]*)\]")
_LEGACY_MARKER_RE = re.compile(r"\s*\[RSML:([0-9,]*)\]")
_BOT_API_DOWNLOAD_LIMIT = 20 * 1024 * 1024
_FILE_COPIES = 2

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
_file_ids: list[int] = []  # پیام‌های فایل اعضا (اصلی، پشتیبان)
_legacy_ids: list[int] = []  # پیام‌های متنی قدیمی (RSM1) که هنوز برای هم‌پوشانی خوانده می‌شوند
_file_payload_written: dict[int, bytes] = {}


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


# ---------- فایل اعضا ----------
def encode_members_file(data: dict) -> bytes:
    """محتوای فایل: سرآیند + gzip همان blob فشرده base85 (متن، قابل بازبینی)."""
    return MEMBERS_FILE_MAGIC + gzip.compress(encode_members(data).encode("ascii"), 9, mtime=0)


def decode_members_file(raw: Optional[bytes]) -> Optional[dict]:
    """فهرست داخل فایل؛ None اگر محتوا فایل اعضا نباشد یا خراب باشد."""
    try:
        if not raw:
            return None
        raw = bytes(raw)
        if raw.startswith(MEMBERS_FILE_MAGIC):
            blob = gzip.decompress(raw[len(MEMBERS_FILE_MAGIC):]).decode("ascii")
        elif raw[:2] == b"\x1f\x8b":
            blob = gzip.decompress(raw).decode("ascii")
        else:
            blob = raw.decode("ascii").strip()
        if not blob:
            return {}
        decoded = decode_members(blob)
        return decoded if decoded else None
    except Exception:
        return None


def _ids_from(match) -> list[int]:
    if not match:
        return []
    return [int(x) for x in match.group(1).split(",") if x.strip().isdigit()]


def parse_storage_pointers(desc: Optional[str]) -> tuple[str, list[int], list[int], list[int]]:
    """(متن پایه، شناسه فایل‌ها RSMF، شناسه متنی قدیمی RSM1، شناسه متنی نگه‌داشته‌شده RSML)."""
    desc = desc or ""
    file_ids = _ids_from(_FILE_MARKER_RE.search(desc))
    legacy_keep = _ids_from(_LEGACY_MARKER_RE.search(desc))
    desc_wo = _LEGACY_MARKER_RE.sub(" ", _FILE_MARKER_RE.sub(" ", desc))
    base, legacy_ids = parse_description(desc_wo)
    return base.strip(), file_ids, legacy_ids, legacy_keep


def build_storage_description(base: str, file_ids: list[int], legacy_ids: list[int]) -> Optional[str]:
    parts = [base.strip()] if base and base.strip() else []
    parts.append("[RSMF:" + ",".join(str(i) for i in file_ids) + "]")
    if legacy_ids:
        parts.append("[RSML:" + ",".join(str(i) for i in legacy_ids) + "]")
    text = "\n".join(parts[:1]) + (" " if parts[:1] else "") + "".join(parts[1:]) if parts[:1] else "".join(parts)
    if len(text) > _DESC_LIMIT:
        return None
    return text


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


async def _mt_download_document(msg) -> Optional[bytes]:
    """دانلود سند پیام با MTProto (سقف ۲۰ مگابایت Bot API رعایت می‌شود)."""
    try:
        doc = getattr(msg, "document", None)
        size = getattr(doc, "size", None)
        if isinstance(size, int) and size > _BOT_API_DOWNLOAD_LIMIT:
            logger.warning("Members: members file too large to download (%d bytes).", size)
            return None
        from app import mtproto_uploader
        client = await mtproto_uploader.get_client()
        data = await client.download_media(msg, file=bytes)
        if isinstance(data, (bytes, bytearray)) and len(data) <= _BOT_API_DOWNLOAD_LIMIT:
            return bytes(data)
        return None
    except Exception as exc:
        logger.warning("Members: file download failed (%s: %s)", type(exc).__name__, str(exc)[:120])
        return None


def _is_members_document(msg) -> bool:
    doc = getattr(msg, "document", None)
    if doc is None:
        return False
    for attr in getattr(doc, "attributes", None) or []:
        name = getattr(attr, "file_name", None)
        if name and str(name).startswith("radosave-members"):
            return True
    return False


async def _read_legacy_chunks(ids: list[int]) -> tuple[str, dict]:
    """پیام‌های متنی قدیمی. وضعیت: ok | missing | unreadable | none"""
    if not ids:
        return "none", {}
    msgs = await _mt_get_messages(_archive_id, ids)
    if msgs is None:
        return "unreadable", {}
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
            return "ok", decoded
    if any(_message_gone(msg) for msg in msgs) or len(msgs) < len(ids):
        return "missing", {}
    return "unreadable", {}


async def _read_member_files(ids: list[int]) -> tuple[dict, dict]:
    """برای هر شناسه فایل: وضعیت ok | missing | unreadable، به‌همراه فهرست."""
    statuses: dict[int, str] = {}
    found: dict[int, dict] = {}
    if not ids:
        return statuses, found
    msgs = await _mt_get_messages(_archive_id, ids)
    if msgs is None:
        for i in ids:
            statuses[i] = "unreadable"
        return statuses, found
    by_id = {}
    for idx, mid in enumerate(ids):
        by_id[mid] = msgs[idx] if idx < len(msgs) else None
    for mid in ids:
        msg = by_id.get(mid)
        if _message_gone(msg):
            statuses[mid] = "missing"
            continue
        if not _is_members_document(msg) and getattr(msg, "document", None) is None:
            statuses[mid] = "unreadable"
            continue
        raw = await _mt_download_document(msg)
        decoded = decode_members_file(raw) if raw is not None else None
        if decoded is None:
            statuses[mid] = "unreadable"
            continue
        statuses[mid] = "ok"
        found[mid] = decoded
    return statuses, found


def _union(*dicts: dict) -> dict:
    out: dict[int, int] = {}
    for d in dicts:
        for uid, ts in (d or {}).items():
            uid, ts = int(uid), int(ts)
            cur = out.get(uid)
            if cur is None or (ts and (not cur or ts < cur)):
                out[uid] = ts
    return out


async def _read_remote(bot) -> tuple[bool, dict, str]:
    """(available, members, mode). mode: file | description | pinned | missing | none"""
    global _chunk_ids, _file_ids, _legacy_ids, _chunks_unreadable, _chunks_missing, _pinned_blob_seen
    if _archive_id is None or bot is None:
        return False, {}, "none"
    try:
        chat = await bot.get_chat(_archive_id)
    except Exception as exc:
        logger.warning("Members: get_chat failed (%s)", type(exc).__name__)
        return False, {}, "none"
    _chunks_unreadable = False
    _chunks_missing = False
    _, file_ids, legacy_marker_ids, legacy_keep = parse_storage_pointers(getattr(chat, "description", None))
    legacy_ids = list(dict.fromkeys(list(legacy_marker_ids) + list(legacy_keep)))
    if legacy_ids:
        _legacy_ids = legacy_ids
    if file_ids:
        _file_ids = list(file_ids)

    pinned_blob = _pinned_blob_from_chat(chat)
    if pinned_blob:
        _pinned_blob_seen = pinned_blob
    pinned_members = decode_members(pinned_blob) if pinned_blob else {}

    legacy_status, legacy_members = await _read_legacy_chunks(legacy_ids)

    if file_ids:
        statuses, found = await _read_member_files(file_ids)
        ok_lists = [found[i] for i in file_ids if statuses.get(i) == "ok"]
        if ok_lists:
            merged = _union(*ok_lists, legacy_members, pinned_members)
            if any(statuses.get(i) != "ok" for i in file_ids) or len(file_ids) < _FILE_COPIES:
                _chunks_missing = any(statuses.get(i) == "missing" for i in file_ids)
                if _chunks_missing:
                    logger.warning("Members: a members file is deleted (ids %s); will recreate it.", file_ids)
            return True, merged, "file"
        if any(st == "unreadable" for st in statuses.values()):
            # خواندن فایل ممکن نشد (خطای گذرا): چیزی را بازنویسی نکن مگر نسخه دیگری سالم باشد.
            fallback = _union(legacy_members, pinned_members)
            _chunks_unreadable = True
            if legacy_status == "ok" or pinned_members:
                return True, fallback, "file-unreadable"
            return True, fallback, "file-unreadable"
        # همه فایل‌ها پاک شده‌اند: از پیام متنی قدیمی / پشتیبان سنجاق‌شده / حافظه بازیابی کن.
        _chunks_missing = True
        logger.warning("Members: members file message(s) deleted (ids %s); will recreate storage.", file_ids)
        return True, _union(legacy_members, pinned_members), "missing"

    # هنوز فایلی ساخته نشده: مهاجرت از پیام‌های متنی قدیمی
    if legacy_ids:
        _chunk_ids = list(legacy_ids)
        if legacy_status == "ok":
            return True, _union(legacy_members, pinned_members), "description"
        if legacy_status == "unreadable":
            _chunks_unreadable = True
            if pinned_members:
                return True, pinned_members, "pinned"
            return True, {}, "none"
        _chunks_missing = True
        logger.warning("Members: legacy storage message(s) deleted (ids %s); will recreate as file.", legacy_ids)
        return True, pinned_members, "missing"

    if pinned_members:
        return True, pinned_members, "pinned"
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


def _members_document(payload: bytes):
    from telegram import InputFile
    return InputFile(io.BytesIO(payload), filename=MEMBERS_FILE_NAME)


async def _send_members_file(bot, payload: bytes) -> int:
    msg = await bot.send_document(
        chat_id=_archive_id,
        document=_members_document(payload),
        caption=MEMBERS_HEADER,
        disable_notification=True,
        disable_content_type_detection=True,
    )
    mid = int(msg.message_id)
    _file_payload_written[mid] = payload
    return mid


async def _edit_members_file(bot, mid: int, payload: bytes) -> str:
    """ویرایش فایل در جای خودش. نتیجه: ok | missing | failed"""
    if _file_payload_written.get(mid) == payload:
        return "ok"
    from telegram import InputFile, InputMediaDocument
    try:
        await bot.edit_message_media(
            chat_id=_archive_id,
            message_id=mid,
            # attach=True لازم است؛ InputFile ساده در editMessageMedia خطای «media not found» می‌دهد
            media=InputMediaDocument(
                media=InputFile(io.BytesIO(payload), filename=MEMBERS_FILE_NAME, attach=True), caption=MEMBERS_HEADER
            ),
        )
        _file_payload_written[mid] = payload
        return "ok"
    except Exception as exc:
        low = str(exc).lower()
        if "not modified" in low:
            _file_payload_written[mid] = payload
            return "ok"
        if "message to edit not found" in low or "message_id_invalid" in low:
            return "missing"
        logger.warning("Members: editing members file %s failed (%s: %s)", mid, type(exc).__name__, str(exc)[:150])
        return "failed"


async def _write_remote(bot) -> bool:
    global _file_ids, _legacy_ids, _dirty, _last_remote_mode, _chunks_missing, _chunks_unreadable
    if _archive_id is None or bot is None:
        return False
    async with _get_lock():
        # قبل از نوشتن، نسخه راه دور را ادغام کن تا چیزی از کانتینر دیگر پاک نشود.
        available, remote, mode = await _read_remote(bot)
        if available and remote:
            merge(remote)
        if not available:
            return False
        if _chunks_unreadable and not _chunks_missing and mode == "file-unreadable" and not remote:
            logger.warning("Members: stored file unreadable; skipping save to avoid overwriting it.")
            _save_local()
            return False
        if _chunks_unreadable and mode == "file-unreadable" and remote:
            # فایل با MTProto خوانده نشد، ولی نسخه آرشیو/سنجاق‌شده اعضا را دارد.
            # همان فهرست ادغام‌شده را با Bot API روی فایل می‌نویسیم تا فایل خراب ترمیم شود.
            logger.info("Members: repairing unreadable members file from the archive copy (%d members).", len(_members))
            _chunks_unreadable = False
        elif _chunks_unreadable and mode == "file-unreadable":
            logger.warning("Members: stored file unreadable; skipping save to avoid overwriting it.")
            _save_local()
            return False
        if _chunks_unreadable and not _file_ids and _legacy_ids and mode != "pinned":
            logger.warning("Members: stored list unreadable; skipping save to avoid overwriting it.")
            _save_local()
            return False

        wrote = False
        try:
            chat = await bot.get_chat(_archive_id)
            desc = getattr(chat, "description", None)
            base, file_ids, legacy_marker_ids, legacy_keep = parse_storage_pointers(desc)
            legacy_ids = list(dict.fromkeys(list(legacy_marker_ids) + list(legacy_keep) + list(_legacy_ids)))
            ids = list(file_ids or _file_ids)
            statuses = {}
            if ids:
                statuses, _found = await _read_member_files(ids)
                if any(st == "unreadable" for st in statuses.values()) and not any(st == "ok" for st in statuses.values()):
                    if _members and mode == "file-unreadable" and remote:
                        logger.info("Members: rewriting unreadable members file from the archive copy.")
                    else:
                        logger.warning("Members: stored file unreadable; skipping save to avoid overwriting it.")
                        _save_local()
                        return False
            payload = encode_members_file(_members)
            if len(payload) > _BOT_API_DOWNLOAD_LIMIT:
                raise RuntimeError("members file exceeds Bot API download limit")
            new_ids: list[int] = []
            for slot in range(_FILE_COPIES):
                mid = ids[slot] if slot < len(ids) else None
                if mid is not None and statuses.get(mid) != "missing":
                    result = await _edit_members_file(bot, mid, payload)
                    if result == "ok":
                        new_ids.append(mid)
                        continue
                    if result == "failed":
                        raise RuntimeError(f"members file {mid} could not be updated")
                new_mid = await _send_members_file(bot, payload)
                if mid is not None:
                    logger.info("Members: file message %s was deleted; recreated as %s.", mid, new_mid)
                new_ids.append(new_mid)
            if not file_ids:
                logger.info("Members: file storage created in archive (messages %s), migrated from legacy %s.", new_ids, legacy_ids)
            wanted = build_storage_description(base, new_ids, legacy_ids)
            if wanted is None:
                raise RuntimeError("archive description too long for member file pointer")
            if (desc or "").strip() != wanted.strip():
                await bot.set_chat_description(_archive_id, wanted)
            _file_ids = new_ids
            _legacy_ids = legacy_ids
            _last_remote_mode = "file"
            _chunks_missing = False
            wrote = True
        except Exception as exc:
            logger.warning("Members: file save failed (%s: %s); using pinned fallback.", type(exc).__name__, str(exc)[:150])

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
        if wrote and _last_remote_mode == "file":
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
            if _dirty or _chunks_missing or (mode == "pinned" and _last_remote_mode not in ("description", "file") and remote.keys() != _members.keys()):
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
        if uid != ADMIN_CHAT_ID:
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
    global _file_ids, _legacy_ids
    _file_ids = []
    _legacy_ids = []
    _file_payload_written.clear()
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
