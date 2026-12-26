import json
import logging
import subprocess
from pathlib import Path
from typing import Optional

import yt_dlp

from app.config import COMPRESS_TARGET_MB, MAX_SOURCE_BYTES, cookies_dir, global_cookies_file

logger = logging.getLogger("tg-downloader-bot.downloader")

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}


def user_cookies_path(user_id: Optional[int]) -> Optional[Path]:
    """مسیر فایل کوکی شخصی کاربر (فقط خودش)."""
    if not user_id:
        return None
    return Path(cookies_dir) / f"user_{int(user_id)}.txt"


def resolve_cookiefile(user_id: Optional[int] = None) -> Optional[str]:
    """اول کوکی شخصی کاربر، بعد کوکی سراسری (COOKIES_FILE یا COOKIES_TXT_B64)."""
    personal = user_cookies_path(user_id)
    if personal and personal.is_file() and personal.stat().st_size > 0:
        return str(personal)
    if global_cookies_file and Path(global_cookies_file).is_file():
        return global_cookies_file
    return None


def probe_media(file_path: Path) -> dict:
    """استخراج مدت‌زمان و ابعاد ویدیو/صدا با ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        data = json.loads(res.stdout)
    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", file_path, exc)
        return {}

    info = {}
    fmt = data.get("format", {})
    if fmt.get("duration"):
        try:
            info["duration"] = int(float(fmt["duration"]))
        except ValueError:
            pass

    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            if stream.get("width"):
                info["width"] = int(stream["width"])
            if stream.get("height"):
                info["height"] = int(stream["height"])
            break
    return info


def _build_video_format(quality: str) -> str:
    if quality in {"480", "720", "1080"}:
        h = quality
        return (
            f"bestvideo[ext=mp4][height<={h}]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={h}]+bestaudio/"
            f"best[ext=mp4][height<={h}]/"
            f"best[height<={h}]/"
            f"best[ext=mp4]/best"
        )
    # کیفیت اصلی (بهترین کیفیت موجود)
    return (
        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
        "bestvideo+bestaudio/"
        "best[ext=mp4]/best"
    )


def _find_downloaded_file(info: dict, ydl: yt_dlp.YoutubeDL, output_dir: Path, preferred_ext: Optional[str] = None) -> Path:
    requested = info.get("requested_downloads") or []
    for item in requested:
        fp = item.get("filepath")
        if fp and Path(fp).is_file():
            return Path(fp)

    prepared = Path(ydl.prepare_filename(info))
    if preferred_ext:
        candidate = prepared.with_suffix(preferred_ext)
        if candidate.is_file():
            return candidate
    if prepared.is_file():
        return prepared

    files = [p for p in output_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        raise RuntimeError("فایلی پس از دانلود یافت نشد.")
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    return files[0]


def download_video(url: str, output_dir: Path, quality: str, user_id: Optional[int] = None) -> tuple[Path, str]:
    """دانلود ویدیو با کیفیت انتخاب‌شده توسط کاربر."""
    ydl_opts = {
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "format": _build_video_format(quality),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "max_filesize": MAX_SOURCE_BYTES,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
    }
    cookiefile = resolve_cookiefile(user_id)
    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
        if "entries" in info and info["entries"]:
            info = next((e for e in info["entries"] if e), info["entries"][0])
        title = (info.get("title") or "").strip()
        file_path = _find_downloaded_file(info, ydl, output_dir, preferred_ext=".mp4")
        return file_path, title


def download_audio(url: str, output_dir: Path, as_voice: bool, user_id: Optional[int] = None) -> tuple[Path, str]:
    """دانلود صدا و تبدیل به ویس تلگرام (OGG Opus) یا فایل MP3."""
    target_codec = "opus" if as_voice else "mp3"
    target_ext = ".opus" if as_voice else ".mp3"

    ydl_opts = {
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "max_filesize": MAX_SOURCE_BYTES,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": target_codec,
                "preferredquality": "64" if as_voice else "192",
            }
        ],
    }
    cookiefile = resolve_cookiefile(user_id)
    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
        if "entries" in info and info["entries"]:
            info = next((e for e in info["entries"] if e), info["entries"][0])
        title = (info.get("title") or "").strip()
        file_path = _find_downloaded_file(info, ydl, output_dir, preferred_ext=target_ext)

    # برای نمایش صحیح موج صدا در تلگرام، ویس را در کانتینر .ogg با کدک libopus می‌گذاریم
    if as_voice and file_path.suffix.lower() != ".ogg":
        ogg_path = output_dir / f"{file_path.stem}.ogg"
        cmd = [
            "ffmpeg", "-y", "-i", str(file_path),
            "-c:a", "libopus", "-b:a", "48k", "-vbr", "on",
            str(ogg_path),
        ]
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=300)
        return ogg_path, title

    return file_path, title


def compress_video_to_limit(input_path: Path, output_dir: Path, max_height: Optional[int] = None) -> Path:
    """فشرده‌سازی ویدیو با ffmpeg برای رسیدن به حجم زیر ۵۰ مگابایت."""
    meta = probe_media(input_path)
    duration = max(meta.get("duration", 0), 1)

    total_kbps = int((COMPRESS_TARGET_MB * 8192) / duration)
    audio_kbps = 96 if total_kbps > 400 else 64
    video_kbps = max(180, total_kbps - audio_kbps)

    output_path = output_dir / f"{input_path.stem}_compressed.mp4"

    cap_h = max_height if max_height else (720 if video_kbps < 1200 else None)
    if cap_h:
        vf_filter = f"scale=-2:'min({cap_h},ih)',pad=ceil(iw/2)*2:ceil(ih/2)*2"
    else:
        vf_filter = "pad=ceil(iw/2)*2:ceil(ih/2)*2"

    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-b:v", f"{video_kbps}k",
        "-maxrate", f"{int(video_kbps * 1.15)}k",
        "-bufsize", f"{int(video_kbps * 2)}k",
        "-vf", vf_filter,
        "-c:a", "aac",
        "-b:a", f"{audio_kbps}k",
        "-movflags", "+faststart",
        str(output_path),
    ]

    subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=600)
    if not output_path.is_file():
        raise RuntimeError("خروجی فشرده‌سازی ساخته نشد.")
    return output_path


def compress_audio_to_limit(input_path: Path, output_dir: Path, as_voice: bool) -> Path:
    """فشرده‌سازی صدا برای فایل‌های صوتی طولانی‌تر از ۵۰ مگابایت."""
    meta = probe_media(input_path)
    duration = max(meta.get("duration", 0), 1)
    target_kbps = max(24, min(96, int((COMPRESS_TARGET_MB * 8192) / duration)))

    ext = ".ogg" if as_voice else ".mp3"
    codec = "libopus" if as_voice else "libmp3lame"
    output_path = output_dir / f"{input_path.stem}_compressed{ext}"

    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-c:a", codec, "-b:a", f"{target_kbps}k",
        str(output_path),
    ]
    subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=300)
    return output_path
