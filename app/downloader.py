import html
import json
import logging
import re
import subprocess
import urllib.request
from pathlib import Path
from typing import Optional

import yt_dlp

from app.config import COMPRESS_TARGET_MB, MAX_SOURCE_BYTES, PROXY_URL, cookies_dir, global_cookies_file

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


# ---------------------------------------------------------------------------
# Instagram cookie-free fallback
# ---------------------------------------------------------------------------
# روی آی‌پی سرورهای ابری (مثل Render) yt-dlp برای اینستاگرام اغلب خطای
# «redirected to the login page / rate-limit» می‌گیرد. صفحه‌ی عمومی embed
# اینستاگرام (وقتی با User-Agent خزنده‌ی پیش‌نمایش لینک درخواست شود) برای
# پست‌ها/ریلزهای عمومی، آدرس مستقیم ویدیو (video_url) را داخل HTML دارد.
# اگر آن هم نشد، آینه‌ی عمومی kkinstagram.com امتحان می‌شود.

_IG_URL_RE = re.compile(
    r"(?:instagram\.com|instagr\.am)/(?:[^/?#]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_EMBED_USER_AGENTS = (
    "facebookexternalhit/1.1",
    "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
)
_MEDIA_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def is_instagram_url(url: str) -> bool:
    return bool(re.search(r"(?:^|//|\.)(?:instagram\.com|instagr\.am)/", url or "", re.IGNORECASE))


def instagram_shortcode(url: str) -> Optional[str]:
    m = _IG_URL_RE.search(url or "")
    return m.group(1) if m else None


def _http_opener() -> urllib.request.OpenerDirector:
    if PROXY_URL:
        handler = urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL})
    else:
        handler = urllib.request.ProxyHandler({})  # بدون پروکسی (نادیده گرفتن متغیرهای محیطی)
    return urllib.request.build_opener(handler)


def _http_get(url: str, user_agent: str, timeout: int = 25) -> tuple[str, bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with _http_opener().open(req, timeout=timeout) as resp:
        return resp.geturl(), resp.read(), (resp.headers.get("Content-Type") or "").lower()


def _decode_embedded_url(raw: str) -> str:
    value = raw
    for _ in range(4):
        if "\\/" not in value:
            break
        value = value.replace("\\/", "/")
    value = value.replace("\\u0026", "&").replace("\\u0025", "%")
    return html.unescape(value)


def _find_embedded_field(page: str, key: str) -> Optional[str]:
    m = re.search(r'\\*"' + re.escape(key) + r'\\*"\s*:\s*\\*"(.*?)\\*"', page)
    if not m:
        return None
    value = _decode_embedded_url(m.group(1))
    return value if value.startswith("http") else None


def _looks_like_video(head: bytes, content_type: str) -> bool:
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return True
    if head.startswith(b"\x1a\x45\xdf\xa3"):  # webm/mkv
        return True
    return content_type.startswith("video/")


def _download_media_to(url: str, dest: Path, user_agent: str = _MEDIA_USER_AGENT, timeout: int = 60) -> bool:
    """دانلود یک آدرس مستقیم مدیا؛ فقط اگر واقعاً ویدیو باشد True برمی‌گرداند."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Referer": "https://www.instagram.com/"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    total = 0
    try:
        with _http_opener().open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            first = True
            with tmp.open("wb") as fh:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    if first:
                        first = False
                        if not _looks_like_video(chunk, ctype):
                            logger.info("Instagram fallback: URL is not a video (content-type %s).", ctype)
                            return False
                    total += len(chunk)
                    if total > MAX_SOURCE_BYTES:
                        logger.info("Instagram fallback: media exceeds MAX_SOURCE_BYTES.")
                        return False
                    fh.write(chunk)
        if total <= 0:
            return False
        tmp.replace(dest)
        return True
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _fallback_via_embed(shortcode: str, dest: Path) -> Optional[str]:
    for ua in _EMBED_USER_AGENTS:
        try:
            _, body, _ = _http_get(f"https://www.instagram.com/p/{shortcode}/embed/captioned/", ua)
        except Exception as exc:
            logger.info("Instagram embed fetch failed (%s): %s", ua[:20], type(exc).__name__)
            continue
        page = body.decode("utf-8", "replace")
        video_url = _find_embedded_field(page, "video_url")
        if not video_url:
            logger.info("Instagram embed page (%s) has no video_url for %s.", ua[:20], shortcode)
            continue
        try:
            if _download_media_to(video_url, dest):
                return "embed"
        except Exception as exc:
            logger.info("Instagram embed video download failed: %s", type(exc).__name__)
    return None


def _fallback_via_kkinstagram(shortcode: str, dest: Path) -> Optional[str]:
    try:
        if _download_media_to(
            f"https://kkinstagram.com/reel/{shortcode}/", dest, user_agent="TelegramBot (like TwitterBot)", timeout=45
        ):
            return "kkinstagram"
    except Exception as exc:
        logger.info("kkinstagram fallback failed for %s: %s", shortcode, type(exc).__name__)
    return None


def instagram_cookie_free_fallback(url: str, output_dir: Path) -> Optional[tuple[Path, str]]:
    """تلاش برای گرفتن ویدیوی عمومی اینستاگرام بدون کوکی. در صورت شکست None."""
    shortcode = instagram_shortcode(url)
    if not shortcode:
        return None
    output_dir.mkdir(parents=True, exist_ok=True)
    dest = output_dir / f"{shortcode}.mp4"
    for method in (_fallback_via_embed, _fallback_via_kkinstagram):
        source = method(shortcode, dest)
        if source and dest.is_file() and dest.stat().st_size > 0:
            logger.info("Instagram cookie-free fallback succeeded via %s for %s (%d bytes).", source, shortcode, dest.stat().st_size)
            return dest, f"Instagram {shortcode}"
    logger.warning("Instagram cookie-free fallback failed for %s.", shortcode)
    return None


def _apply_common_opts(ydl_opts: dict, user_id: Optional[int]) -> None:
    cookiefile = resolve_cookiefile(user_id)
    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile
    if PROXY_URL:
        ydl_opts["proxy"] = PROXY_URL


def _convert_audio(src: Path, output_dir: Path, as_voice: bool) -> Path:
    out = output_dir / f"{src.stem}{'.ogg' if as_voice else '.mp3'}"
    if as_voice:
        cmd = ["ffmpeg", "-y", "-i", str(src), "-vn", "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", str(out)]
    else:
        cmd = ["ffmpeg", "-y", "-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(out)]
    subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=300)
    return out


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
    _apply_common_opts(ydl_opts, user_id)


    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), info["entries"][0])
            title = (info.get("title") or "").strip()
            file_path = _find_downloaded_file(info, ydl, output_dir, preferred_ext=".mp4")
            return file_path, title
    except Exception as exc:
        if not is_instagram_url(url):
            raise
        logger.warning("yt-dlp failed for Instagram URL %s (%s); trying cookie-free fallback.", url, str(exc)[:200])
        result = instagram_cookie_free_fallback(url, output_dir)
        if result:
            return result
        raise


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
    _apply_common_opts(ydl_opts, user_id)


    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), info["entries"][0])
            title = (info.get("title") or "").strip()
            file_path = _find_downloaded_file(info, ydl, output_dir, preferred_ext=target_ext)
    except Exception as exc:
        if not is_instagram_url(url):
            raise
        logger.warning("yt-dlp failed for Instagram URL %s (%s); trying cookie-free fallback.", url, str(exc)[:200])
        result = instagram_cookie_free_fallback(url, output_dir)
        if not result:
            raise
        media_path, title = result
        return _convert_audio(media_path, output_dir, as_voice), title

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
