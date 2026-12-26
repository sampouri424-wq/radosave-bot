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
from pathlib import Path
from typing import Optional

from app.config import BOT_TOKEN, is_mtproto_enabled

logger = logging.getLogger("tg-downloader-bot.mtproto")

__all__ = ["is_mtproto_enabled", "send_large_file", "get_client", "disconnect"]

_client = None
_lock: Optional[asyncio.Lock] = None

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


async def get_client():
    """کلاینت MTProto یکتا؛ در اولین آپلود بزرگ وصل و با توکن ربات احراز هویت می‌شود."""
    global _client
    async with _get_lock():
        if _client is not None and _client.is_connected():
            if await _client.is_user_authorized():
                return _client
        if _client is None:
            from telethon import TelegramClient
            from telethon.sessions import MemorySession

            api_id, api_hash = _credentials()
            _client = TelegramClient(
                MemorySession(),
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
        await _client.start(bot_token=BOT_TOKEN)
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


def _prepare_media(file_path: Path, kind: str, title: Optional[str]):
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

    is_video = kind == "video" and (suffix in VIDEO_EXTS or meta.get("has_video"))
    if is_video:
        attributes.append(DocumentAttributeVideo(
            duration=duration,
            w=int(meta.get("width") or 0),
            h=int(meta.get("height") or 0),
            supports_streaming=True,
        ))
        streaming = True
        mime = "video/mp4" if suffix in {".mp4", ".m4v", ".mov"} else None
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
            performer=meta.get("performer"),
        ))
        mime = "audio/mpeg" if suffix == ".mp3" else None
    attributes.append(DocumentAttributeFilename(file_path.name))
    return attributes, thumb, mime, voice_note, streaming


async def send_large_file(
    chat_id: int,
    file_path: Path,
    kind: str,
    caption: str,
    parse_mode: Optional[str] = None,
    title: Optional[str] = None,
):
    """ارسال فایل از روی دیسک با MTProto (تا ~۲ گیگابایت). پیام ارسال‌شده را برمی‌گرداند.

    parse_mode پیش‌فرض None است (متن ساده)، دقیقاً مثل ارسال‌های عادی Bot API.
    """
    file_path = Path(file_path)
    if not file_path.is_file():
        raise FileNotFoundError(str(file_path))
    client = await get_client()
    attributes, thumb, mime, voice_note, streaming = await asyncio.to_thread(
        _prepare_media, file_path, kind, title
    )
    size = file_path.stat().st_size
    try:
        # مسیر فایل داده می‌شود تا Telethon آن را قطعه‌قطعه از دیسک بخواند (نه کل فایل در RAM).
        sent = await client.send_file(
            int(chat_id),
            str(file_path),
            caption=caption,
            parse_mode=parse_mode,
            attributes=attributes,
            thumb=str(thumb) if thumb else None,
            mime_type=mime,
            voice_note=voice_note,
            supports_streaming=streaming,
            file_size=size,
        )
        logger.info("MTProto upload done: %.1f MB (%s) to chat.", size / 1048576, kind)
        return sent
    finally:
        if thumb:
            try:
                Path(thumb).unlink(missing_ok=True)
            except Exception:
                pass
