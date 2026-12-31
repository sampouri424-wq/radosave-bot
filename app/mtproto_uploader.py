"""آپلود مستقیم فایل‌های بزرگ (تا ~۲ گیگابایت) به تلگرام از طریق MTProto با Telethon.

فقط وقتی TELEGRAM_API_ID و TELEGRAM_API_HASH تنظیم شده باشند فعال است.
فایل همیشه از روی دیسک به‌صورت قطعه‌قطعه خوانده می‌شود (مناسب ۵۱۲ مگابایت RAM رندر).
مقادیر api_id / api_hash هرگز لاگ نمی‌شوند.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

from app.config import BOT_TOKEN, is_mtproto_enabled
from app import jobstate

logger = logging.getLogger("tg-downloader-bot.mtproto")

__all__ = ["is_mtproto_enabled", "send_large_file", "get_client", "disconnect", "upload_file_parallel", "upload_large_file"]

_client = None
_lock: Optional[asyncio.Lock] = None
_flood_until = 0.0
_saved_session = ""

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".3gp"}
_PROBE_TIMEOUT = 30
_THUMB_TIMEOUT = 30


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _credentials() -> tuple[int, str]:
    raw_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    try:
        api_id = int(raw_id)
    except ValueError:
        raise RuntimeError("TELEGRAM_API_ID is not a valid integer") from None
    if not api_id or not api_hash:
        raise RuntimeError("MTProto is not configured")
    return api_id, api_hash


def _session_path() -> Path:
    from app.config import DATA_DIR
    return Path(DATA_DIR) / "mtproto.session.txt"


def saved_session_string() -> str:
    if _saved_session:
        return _saved_session
    try:
        path = _session_path()
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    return ""


def remember_session_string(value: str) -> None:
    """Keep a previously authorized MTProto session so restarts do not re-import the bot."""
    global _saved_session
    value = (value or "").strip()
    if not value or value == _saved_session:
        return
    _saved_session = value
    try:
        path = _session_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    except Exception:
        pass


def pinned_entries() -> list:
    value = saved_session_string()
    if not value or len(value) > 700:
        return []
    return [{"mts": value}]


def note_pinned_text(text) -> None:
    if not text or chr(10) not in str(text):
        return
    try:
        import json
        data = json.loads(str(text).split(chr(10), 1)[1].strip() or "[]")
        for entry in data if isinstance(data, list) else []:
            if isinstance(entry, dict) and isinstance(entry.get("mts"), str) and entry["mts"]:
                remember_session_string(entry["mts"])
    except Exception:
        pass


async def get_client():
    """کلاینت MTProto یکتا؛ نشست ذخیره‌شده دوباره استفاده می‌شود تا هر ری‌استارت احراز هویت تازه نکند."""
    global _client, _flood_until
    async with _get_lock():
        if time.monotonic() < _flood_until:
            raise RuntimeError("MTProto authorization is waiting out a flood limit")
        if _client is not None and _client.is_connected():
            if await _client.is_user_authorized():
                return _client
        if _client is None:
            from telethon import TelegramClient
            from telethon.sessions import StringSession

            api_id, api_hash = _credentials()
            session = StringSession(saved_session_string() or None)
            _client = TelegramClient(
                session,
                api_id,
                api_hash,
                device_model="RadoSave",
                app_version="1.0",
                connection_retries=5,
                retry_delay=2,
                auto_reconnect=True,
            )
        if not BOT_TOKEN:
            raise RuntimeError("Bot token is not configured")
        # start() خودش connect می‌کند و اگر قبلاً احراز شده باشد دوباره لاگین نمی‌کند.
        try:
            await _client.start(bot_token=BOT_TOKEN)
        except Exception as exc:
            wait = getattr(exc, "seconds", None)
            if type(exc).__name__ == "FloodWaitError" and isinstance(wait, (int, float)) and wait > 0:
                _flood_until = time.monotonic() + float(wait)
                logger.warning("MTProto authorization flood wait %.0fs; not retrying until it ends.", float(wait))
            raise
        try:
            remember_session_string(_client.session.save())
        except Exception:
            pass
        logger.info("MTProto client connected and authorized as bot.")
        return _client


async def disconnect() -> None:
    global _client
    if _client is not None:
        try:
            await _client.disconnect()
        except Exception:
            pass


def _probe(file_path: Path) -> dict:
    import json

    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(file_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=_PROBE_TIMEOUT)
        data = json.loads(res.stdout)
    except Exception as exc:
        logger.warning("ffprobe failed for large upload %s: %s", file_path.name, type(exc).__name__)
        return {}
    info: dict = {}
    fmt = data.get("format", {}) or {}
    try:
        if fmt.get("duration"):
            info["duration"] = float(fmt["duration"])
    except (TypeError, ValueError):
        pass
    for stream in data.get("streams", []) or []:
        if stream.get("codec_type") == "video" and stream.get("disposition", {}).get("attached_pic") != 1:
            try:
                if stream.get("width"):
                    info["width"] = int(stream["width"])
                if stream.get("height"):
                    info["height"] = int(stream["height"])
            except (TypeError, ValueError):
                pass
            # ویدیوهای چرخیده (موبایل): ابعاد نمایشی را جابه‌جا کن
            rotation = 0
            try:
                rotation = int(float((stream.get("tags") or {}).get("rotate", 0)))
            except (TypeError, ValueError):
                rotation = 0
            for sd in stream.get("side_data_list") or []:
                if "rotation" in sd:
                    try:
                        rotation = int(float(sd["rotation"]))
                    except (TypeError, ValueError):
                        pass
            if abs(rotation) % 180 == 90 and info.get("width") and info.get("height"):
                info["width"], info["height"] = info["height"], info["width"]
            info["has_video"] = True
            break
    tags = fmt.get("tags") or {}
    if tags.get("title"):
        info["title"] = str(tags["title"])
    if tags.get("artist"):
        info["performer"] = str(tags["artist"])
    return info


def _make_thumbnail(file_path: Path, duration: float) -> Optional[Path]:
    """یک تصویر بندانگشتی JPEG کوچک (حداکثر ۳۲۰ پیکسل) برای پیش‌نمایش ویدیو."""
    fd, thumb_name = tempfile.mkstemp(prefix="tgthumb_", suffix=".jpg")
    os.close(fd)
    thumb = Path(thumb_name)
    seek = 1.0 if duration and duration > 2 else 0.0
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-ss", f"{seek:.2f}", "-i", str(file_path),
        "-frames:v", "1", "-vf", "scale='min(320,iw)':-2", "-q:v", "5", str(thumb),
    ]
    try:
        subprocess.run(cmd, capture_output=True, check=True, timeout=_THUMB_TIMEOUT)
        if thumb.is_file() and 0 < thumb.stat().st_size <= 200 * 1024:
            return thumb
    except Exception as exc:
        logger.info("Thumbnail generation failed for %s: %s", file_path.name, type(exc).__name__)
    thumb.unlink(missing_ok=True)
    return None


def _prepare_media(file_path: Path, kind: str, title: Optional[str], performer: Optional[str] = None):
    """(attributes, thumb_path, mime_type, voice_note, supports_streaming) — در ترد جدا اجرا می‌شود."""
    from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename, DocumentAttributeVideo

    kind = (kind or "").lower()
    suffix = file_path.suffix.lower()
    meta = _probe(file_path)
    duration = float(meta.get("duration") or 0)
    attributes: list = []
    thumb: Optional[Path] = None
    mime: Optional[str] = None
    voice_note = False
    streaming = False

    is_video = kind in {"video", "subtitle"} or (
        kind == "document" and bool(meta.get("has_video"))
        and suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav"}
    )
    if is_video:
        from app import gallery_video
        prepared = gallery_video._existing(file_path)
        attributes.append(DocumentAttributeVideo(
            duration=prepared.duration if prepared else duration,
            w=prepared.width if prepared else int(meta.get("width") or 0),
            h=prepared.height if prepared else int(meta.get("height") or 0),
            supports_streaming=True,
        ))
        streaming = True
        mime = "video/mp4"
        if prepared and prepared.thumbnail:
            fd, thumb_name = tempfile.mkstemp(prefix="tgthumb_", suffix=".jpg")
            with os.fdopen(fd, "wb") as thumb_file:
                thumb_file.write(prepared.thumbnail)
            thumb = Path(thumb_name)
        else:
            thumb = _make_thumbnail(file_path, duration)
    elif kind == "voice":
        attributes.append(DocumentAttributeAudio(duration=int(duration), voice=True))
        voice_note = True
        mime = "audio/ogg" if suffix in {".ogg", ".opus"} else None
    elif kind == "audio" or suffix in {".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav"}:
        attributes.append(DocumentAttributeAudio(
            duration=int(duration),
            voice=False,
            title=title or "@RadoSave_bot",
            performer=performer or meta.get("performer"),
        ))
        mime = "audio/mpeg" if suffix == ".mp3" else None
    attributes.append(DocumentAttributeFilename(
        file_path.with_suffix(".mp4").name if is_video else file_path.name
    ))
    return attributes, thumb, mime, voice_note, streaming



# ---------- آپلود موازی قطعه‌ها (سریع‌تر از آپلود ترتیبی Telethon) ----------
# Telethon برای فایل‌های ۱۰۰ تا ۷۵۰ مگابایت قطعه‌های ۲۵۶ کیلوبایتی را یکی‌یکی و پشت‌سرهم می‌فرستد.
# اینجا از بزرگ‌ترین قطعه‌ی مجاز تلگرام (۵۱۲ کیلوبایت) استفاده می‌کنیم و چند قطعه را هم‌زمان
# با SaveBigFilePartRequest می‌فرستیم. فایل همیشه قطعه‌قطعه از دیسک خوانده می‌شود و فقط
# تعداد محدودی قطعه هم‌زمان در حافظه است (امن برای ۵۱۲ مگابایت RAM رندر).
PART_SIZE = 512 * 1024
PARALLEL_WORKERS = 4
_BIG_FILE_THRESHOLD = 10 * 1024 * 1024
_MAX_PARTS = 4000  # سقف تعداد قطعه‌های تلگرام برای یک فایل
_PART_RETRIES = 3


def _parallel_workers() -> int:
    try:
        n = int(os.getenv("MTPROTO_UPLOAD_WORKERS", str(PARALLEL_WORKERS)))
    except ValueError:
        n = PARALLEL_WORKERS
    return max(1, min(8, n))


async def _send_part(client, request) -> None:
    last_exc: Optional[BaseException] = None
    for attempt in range(_PART_RETRIES):
        try:
            ok = await client(request)
            if not ok:
                raise RuntimeError("Telegram rejected a file part")
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_exc = exc
            wait = getattr(exc, "seconds", None)
            if type(exc).__name__ == "FloodWaitError" and isinstance(wait, (int, float)) and wait <= 30:
                await asyncio.sleep(float(wait) + 0.5)
            elif attempt < _PART_RETRIES - 1:
                await asyncio.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"file part failed after {_PART_RETRIES} attempts: {type(last_exc).__name__}") from last_exc


async def upload_file_parallel(client, file_path: Path, workers: Optional[int] = None):
    """آپلود موازی فایل بزرگ (>۱۰ مگابایت) با قطعه‌های ۵۱۲ کیلوبایتی؛ InputFileBig برمی‌گرداند."""
    from telethon.tl.functions.upload import SaveBigFilePartRequest
    from telethon.tl.types import InputFileBig

    file_path = Path(file_path)
    size = file_path.stat().st_size
    if size <= _BIG_FILE_THRESHOLD:
        raise ValueError("parallel upload is only for files larger than 10 MB")
    part_size = PART_SIZE
    total_parts = (size + part_size - 1) // part_size
    if total_parts > _MAX_PARTS:
        raise ValueError("file needs too many parts")
    file_id = int.from_bytes(os.urandom(8), "little", signed=True)
    workers = workers or _parallel_workers()
    sem = asyncio.Semaphore(workers)
    started = time.monotonic()
    abort = asyncio.Event()  # با اولین خطای قطعی، خواندن قطعه‌های بعدی متوقف می‌شود
    first_error: list = []

    async def _one(index: int, data: bytes) -> None:
        async with sem:
            if abort.is_set():
                return
            try:
                await _send_part(client, SaveBigFilePartRequest(file_id, index, total_parts, data))
            except Exception as exc:
                if not first_error:
                    first_error.append(exc)
                abort.set()

    loop = asyncio.get_running_loop()
    fh = await asyncio.to_thread(file_path.open, "rb")
    tasks: list = []
    try:
        for index in range(total_parts):
            if abort.is_set():
                break
            # حداکثر workers*2 قطعه‌ی در جریان/صف تا حافظه محدود بماند
            if len(tasks) >= workers * 2:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                tasks = [tk for tk in tasks if not tk.done()]
            data = await loop.run_in_executor(None, fh.read, part_size)
            if not data or (len(data) != part_size and index < total_parts - 1):
                raise IOError("short read while uploading")
            tasks.append(asyncio.create_task(_one(index, data)))
            jobstate.note_progress(file_path, index + 1)
            # به حلقه‌ی اصلی فرصت بده پیام‌ها و دکمه‌های کاربران دیگر را پردازش کند
            await asyncio.sleep(0)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if first_error:
            raise first_error[0]
        if abort.is_set():
            raise RuntimeError("parallel upload aborted")
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.to_thread(fh.close)

    elapsed = max(time.monotonic() - started, 0.001)
    logger.info(
        "Parallel MTProto upload: %.1f MB in %d chunks of %d KB, %d workers, %.1fs (%.1f MB/s).",
        size / 1048576, total_parts, part_size // 1024, workers, elapsed, size / 1048576 / elapsed,
    )
    return InputFileBig(id=file_id, parts=total_parts, name=file_path.name)


async def upload_large_file(client, file_path: Path):
    """آپلود موازی؛ اگر خطای غیرمنتظره‌ای داد، آپلود معمولی Telethon با قطعه‌های ۵۱۲ کیلوبایتی."""
    file_path = Path(file_path)
    size = file_path.stat().st_size
    if size <= _BIG_FILE_THRESHOLD:
        # فایل‌های کوچک (SaveFilePartRequest) عملاً از مسیر MTProto نمی‌آیند؛ آپلود معمولی Telethon
        return await client.upload_file(str(file_path), part_size_kb=512, file_size=size, file_name=file_path.name)
    try:
        return await upload_file_parallel(client, file_path)
    except Exception as exc:
        logger.warning(
            "Parallel MTProto upload failed (%s: %s); falling back to sequential upload_file (512 KB parts).",
            type(exc).__name__, str(exc)[:200],
        )
        return await client.upload_file(str(file_path), part_size_kb=512, file_size=size, file_name=file_path.name)


async def send_large_file(
    chat_id: int,
    file_path: Path,
    kind: str,
    caption: str,
    parse_mode: Optional[str] = None,
    title: Optional[str] = None,
    performer: Optional[str] = None,
):
    """ارسال فایل از روی دیسک با MTProto (تا ~۲ گیگابایت). پیام ارسال‌شده را برمی‌گرداند.

    parse_mode پیش‌فرض None است (متن ساده)، دقیقاً مثل ارسال‌های عادی Bot API.
    """
    file_path = Path(file_path)
    if not file_path.is_file():
        raise FileNotFoundError(str(file_path))
    from app import gallery_video
    normalized_kind = (kind or "").lower()
    gallery_is_video = normalized_kind in {"video", "subtitle"}
    if normalized_kind == "document":
        gallery_is_video = await asyncio.to_thread(gallery_video.is_video, file_path)
    if gallery_is_video:
        prepared = await gallery_video.prepare_async(file_path)
        if prepared:
            file_path = prepared.path
        kind = "video"
    client = await get_client()
    attributes, thumb, mime, voice_note, streaming = await asyncio.to_thread(
        _prepare_media, file_path, kind, title, performer
    )
    size = file_path.stat().st_size
    try:
        # آپلود موازی قطعه‌های ۵۱۲ کیلوبایتی از روی دیسک (با fallback به آپلود ترتیبی Telethon).
        uploaded = await upload_large_file(client, file_path)
        sent = await client.send_file(
            int(chat_id),
            uploaded,
            caption=caption,
            parse_mode=parse_mode,
            attributes=attributes,
            thumb=str(thumb) if thumb else None,
            mime_type=mime,
            voice_note=voice_note,
            supports_streaming=streaming,
            file_size=size,
            **({"force_document": False}
               if gallery_is_video else {}),
        )
        logger.info("MTProto upload done: %.1f MB (%s) to chat.", size / 1048576, kind)
        return sent
    finally:
        if thumb:
            try:
                Path(thumb).unlink(missing_ok=True)
            except Exception:
                pass
