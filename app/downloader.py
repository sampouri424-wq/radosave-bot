import html
import os
import random
import json
import logging
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path
from dataclasses import dataclass
from typing import Optional

import yt_dlp

from app.progress import bridge_progress, install_ydl_hook
from app import jobstate

install_ydl_hook()

from app.config import (COMPRESS_TARGET_MB, MAX_SOURCE_BYTES, PROXY_URL, cookies_dir, global_cookies_file,
                        effective_max_bytes, effective_source_max_bytes)

logger = logging.getLogger("tg-downloader-bot.downloader")


class DrmProtectedError(yt_dlp.utils.DownloadError):
    """محتوای قفل‌شده با DRM (پیام yt-dlp: This video is DRM protected).

    زیرمجموعه‌ی DownloadError است تا مسیرهای جایگزین موجود (`except Exception` /
    `except DownloadError`، مثل جایگزین ساندکلود اسپاتیفای) مثل قبل ادامه پیدا کنند.
    اگر در پایان خطا DRM باشد، download_video/download_audio آن را به همین نوع
    تبدیل می‌کنند تا هندلر پیام روشن نشان دهد و تیکت نفرستد.
    """


def is_drm_error(exc: BaseException | None) -> bool:
    """True اگر خود خطا یا علت زنجیره‌ای آن DRM باشد."""
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, DrmProtectedError) or "drm protected" in str(cur).lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _drm_from(exc: BaseException) -> DrmProtectedError:
    err = DrmProtectedError(str(exc) or "This video is DRM protected")
    err.__cause__ = exc
    return err


_orig_extract_info = yt_dlp.YoutubeDL.extract_info


def _extract_info_preserve_drm(self, *args, **kwargs):
    try:
        return _orig_extract_info(self, *args, **kwargs)
    except Exception as exc:
        if is_drm_error(exc):
            raise _drm_from(exc)
        raise


if getattr(yt_dlp.YoutubeDL.extract_info, "_radosave_drm", False) is not True:
    _extract_info_preserve_drm._radosave_drm = True
    yt_dlp.YoutubeDL.extract_info = _extract_info_preserve_drm

from app.fb_pinterest import (  # noqa: E402  (تشخیص لینک فیسبوک و پینترست)
    is_facebook_url,
    is_pinterest_url,
    resolve_facebook_url,
    resolve_pinterest_url,
)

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


def normalize_video_quality(quality: str, youtube: bool = False) -> str:
    """منوی کیفیت فقط «کیفیت اصلی» و «۳۶۰p» دارد. دکمه‌های قدیمی پیام‌های قبلی:
    480 -> 360 (هر دو کیفیت پایین بودند)، 720/1080 -> کیفیت اصلی.
    برای یوتیوب (youtube=True) هر ارتفاع عددی همان کیفیت واقعی انتخاب‌شده است و دست نمی‌خورد."""
    q = (quality or "").strip().lower()
    if q.endswith("p") and q[:-1].isdigit():
        q = q[:-1]
    if youtube and q.isdigit():
        # Buttons from older YouTube menus.
        if q == "144":
            return "240"
        if q in {"1440", "2160"}:
            return "best"
        return q
    if q in {"360", "480"}:
        return "360"
    if q in {"720", "1080"}:
        return "best"
    return quality


def _fmt_short_side(f: dict) -> Optional[int]:
    dims = [int(v) for v in (f.get("width"), f.get("height")) if isinstance(v, (int, float)) and v > 0]
    return min(dims) if dims else None


_fmt_compat_cache: dict = {}


def _fmt_compat(f: dict) -> int:
    """۱ اگر H.264 در mp4 باشد (پخش مطمئن در تلگرام)، وگرنه ۰. قبل از بیت‌ریت مقایسه می‌شود."""
    vc = str(f.get("vcodec") or "").lower()
    ext = str(f.get("ext") or "").lower()
    return 1 if vc.startswith(("avc", "h264")) and ext in {"mp4", "m4v", ""} else 0


def _fmt_rank(f: dict) -> tuple:
    """برای انتخاب بهترین فرمت <= ۳۶۰: ضلع کوتاه بزرگ‌تر، بعد H.264/mp4، بعد بیت‌ریت."""
    return (
        _fmt_short_side(f) or 0,
        _fmt_compat(f),
        float(f.get("tbr") or f.get("vbr") or 0),
        int(f.get("filesize") or f.get("filesize_approx") or 0),
    )


def _fmt_smallest_rank(f: dict) -> tuple:
    """برای وقتی هیچ فرمتی <= ۳۶۰ نیست: ضلع کوتاه کوچک‌تر، بعد H.264/mp4."""
    return (
        _fmt_short_side(f) or 0,
        -_fmt_compat(f),
        float(f.get("tbr") or f.get("vbr") or 0),
    )


def select_360_formats(ctx):
    """انتخاب‌گر فرمت yt-dlp برای ۳۶۰p بر اساس ضلع کوتاه min(width, height).

    بهترین فرمت ویدیویی (فقط-ویدیو یا ترکیبی با صدا) که ضلع کوتاهش <= ۳۶۰ است انتخاب می‌شود؛
    اگر هیچ‌کدام نبود، کوچک‌ترین فرمت ویدیویی موجود. بدون تبدیل مجدد.
    """
    formats = list(ctx.get("formats") or [])
    videos = [f for f in formats if f.get("vcodec") != "none" and not f.get("has_drm")]
    known = [f for f in videos if _fmt_short_side(f)]
    if not videos:
        return
    fitting = [f for f in known if _fmt_short_side(f) <= 360]
    if fitting:
        chosen = max(fitting, key=_fmt_rank)
    elif known:
        chosen = min(known, key=_fmt_smallest_rank)
    else:
        chosen = videos[-1]
    if chosen.get("acodec") != "none":
        yield chosen
        return
    audios = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and not f.get("has_drm")]
    if not audios:
        yield chosen
        return
    audio = max(audios, key=lambda a: (
        1 if a.get("ext") in {"m4a", "mp4"} else 0,
        float(a.get("abr") or a.get("tbr") or 0),
    ))
    # همان ساختار ادغام داخلی yt-dlp: acodec از صدای انتخابی و protocol ترکیبی (https+https).
    # اگر protocol فقط «https» بماند دانلود DASH اینستاگرام 403 می‌گیرد و به فال‌بک کیفیت اصلی می‌افتد.
    from yt_dlp.utils import determine_protocol
    merged = dict(chosen)
    merged.update({
        "requested_formats": [chosen, audio],
        "format_id": f"{chosen.get('format_id')}+{audio.get('format_id')}",
        "format": "+".join(str(x.get("format") or x.get("format_id")) for x in (chosen, audio)),
        "ext": "mp4" if chosen.get("ext") == "mp4" and audio.get("ext") in {"m4a", "mp4"} else chosen.get("ext"),
        "protocol": f"{determine_protocol(chosen)}+{determine_protocol(audio)}",
        "acodec": audio.get("acodec"),
        "abr": audio.get("abr"),
        "asr": audio.get("asr"),
        "audio_ext": audio.get("audio_ext") or audio.get("ext"),
        "vcodec": chosen.get("vcodec"),
        "video_ext": chosen.get("video_ext") or chosen.get("ext"),
    })
    yield merged


_yt_quality_ctx = threading.local()


def _yt_quality_tls_active() -> bool:
    return bool(getattr(_yt_quality_ctx, "youtube", False))


def _plain_quality(quality: str) -> str:
    q = (quality or "").strip().lower()
    if q.endswith("p") and q[:-1].isdigit():
        q = q[:-1]
    return q


def _height_quality(quality: str) -> Optional[int]:
    """ارتفاع درخواستی اگر کیفیت یک عدد باشد (کیفیت‌های واقعی یوتیوب)، وگرنه None."""
    q = (quality or "").strip().lower()
    if q.endswith("p") and q[:-1].isdigit():
        q = q[:-1]
    return int(q) if q.isdigit() and q not in {"360", "480"} else None


def select_height_formats(target: int):
    """انتخاب‌گر فرمت yt-dlp برای یک ارتفاع مشخص یوتیوب (بر اساس ضلع کوتاه).

    بهترین فرمت با ضلع کوتاه <= target؛ اگر نبود، کوچک‌ترین فرمت موجود. ترجیح H.264/mp4.
    """
    def selector(ctx):
        formats = list(ctx.get("formats") or [])
        videos = [f for f in formats if f.get("vcodec") != "none" and not f.get("has_drm")]
        known = [f for f in videos if _fmt_short_side(f)]
        if not videos:
            return
        fitting = [f for f in known if _fmt_short_side(f) <= target]
        chosen = max(fitting, key=_fmt_rank) if fitting else (min(known, key=_fmt_smallest_rank) if known else videos[-1])
        if chosen.get("acodec") != "none":
            yield chosen
            return
        audios = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and not f.get("has_drm")]
        if not audios:
            yield chosen
            return
        audio = max(audios, key=lambda a: (
            1 if a.get("ext") in {"m4a", "mp4"} else 0,
            float(a.get("abr") or a.get("tbr") or 0),
        ))
        from yt_dlp.utils import determine_protocol
        merged = dict(chosen)
        merged.update({
            "requested_formats": [chosen, audio],
            "format_id": f"{chosen.get('format_id')}+{audio.get('format_id')}",
            "format": "+".join(str(x.get("format") or x.get("format_id")) for x in (chosen, audio)),
            "ext": "mp4" if chosen.get("ext") == "mp4" and audio.get("ext") in {"m4a", "mp4"} else chosen.get("ext"),
            "protocol": f"{determine_protocol(chosen)}+{determine_protocol(audio)}",
            "acodec": audio.get("acodec"),
            "abr": audio.get("abr"),
            "asr": audio.get("asr"),
            "audio_ext": audio.get("audio_ext") or audio.get("ext"),
            "vcodec": chosen.get("vcodec"),
            "video_ext": chosen.get("video_ext") or chosen.get("ext"),
        })
        yield merged
    return selector


def _build_video_format(quality: str):
    target = _height_quality(quality) if _yt_quality_tls_active() else None
    if target is None and _yt_quality_tls_active() and _plain_quality(quality) == "480":
        target = 480
    if target:
        return select_height_formats(target)
    if normalize_video_quality(quality) == "360":
        return select_360_formats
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
# Media results
# ---------------------------------------------------------------------------
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


@dataclass
class MediaItem:
    path: Path
    kind: str  # "video" | "photo"


@dataclass
class DownloadResult:
    """نتیجه‌ی دانلود: یک یا چند فایل (ویدیو/عکس) به همراه عنوان."""
    items: list
    title: str = ""

    @property
    def path(self) -> Path:
        return self.items[0].path

    @property
    def photos_only(self) -> bool:
        return bool(self.items) and all(i.kind == "photo" for i in self.items)


class CobaltRateLimitError(RuntimeError):
    """یوتیوب دانلود نشد چون سرویس Cobalt محدودیت درخواست (HTTP 429) داده بود."""


class PhotoOnlyError(RuntimeError):
    """کاربر ویس/MP3 خواسته ولی پست فقط عکس است و صدایی ندارد."""


class PostUnavailableError(RuntimeError):
    """پست توسط خود اینستاگرام برای بازدید بدون ورود نمایش داده نمی‌شود (حذف/محدود)."""


def _kind_for_path(path: Path) -> str:
    return "photo" if path.suffix.lower() in IMAGE_EXTS else "video"


def _single(path: Path, title: str) -> DownloadResult:
    return DownloadResult([MediaItem(path, _kind_for_path(path))], title)


# ---------------------------------------------------------------------------
# Instagram cookie-free fallback
# ---------------------------------------------------------------------------
# روی آی‌پی سرورهای ابری (مثل Render) yt-dlp برای اینستاگرام اغلب خطای
# «redirected to the login page / rate-limit» می‌گیرد. صفحه‌ی عمومی embed
# اینستاگرام (وقتی با User-Agent خزنده‌ی پیش‌نمایش لینک درخواست شود) برای
# پست‌ها/ریلزهای عمومی، داده‌ی پست (contextJSON) شامل video_url و برای عکس‌ها
# و آلبوم‌ها (carousel) آدرس display_url هر اسلاید را داخل HTML دارد.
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
_CONTEXT_JSON_RE = re.compile(r'"contextJSON"\s*:\s*("(?:[^"\\]|\\.)*")')


def _url_host(url: str) -> str:
    """Host واقعی لینک (نه بخشی از مسیر/کوئری) برای تشخیص پلتفرم."""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return ""
    if parts.scheme and parts.scheme.lower() not in {"http", "https"}:
        return ""
    return (parts.hostname or "").lower().rstrip(".")


def _host_in(host: str, domains) -> bool:
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


def is_instagram_url(url: str) -> bool:
    return _host_in(_url_host(url), ("instagram.com", "instagr.am"))


def instagram_shortcode(url: str) -> Optional[str]:
    m = _IG_URL_RE.search(url or "")
    return m.group(1) if m else None


def is_tiktok_url(url: str) -> bool:
    return _host_in(_url_host(url), ("tiktok.com",))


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


def _sniff_kind(head: bytes, content_type: str) -> Optional[tuple[str, str]]:
    """نوع مدیا را از بایت‌های ابتدایی/Content-Type تشخیص می‌دهد: (kind, ext) یا None."""
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "video", ".mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):  # webm/mkv
        return "video", ".webm"
    if head.startswith(b"\xff\xd8\xff"):
        return "photo", ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "photo", ".png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "photo", ".webp"
    if content_type.startswith("video/"):
        return "video", ".mp4"
    if content_type.startswith("image/jpeg"):
        return "photo", ".jpg"
    if content_type.startswith("image/png"):
        return "photo", ".png"
    if content_type.startswith("image/webp"):
        return "photo", ".webp"
    return None


def _looks_like_video(head: bytes, content_type: str) -> bool:
    kind = _sniff_kind(head, content_type)
    return bool(kind and kind[0] == "video")


def _download_media_to(
    url: str,
    dest: Path,
    user_agent: str = _MEDIA_USER_AGENT,
    timeout: int = 60,
    allow_photo: bool = False,
    referer: str = "https://www.instagram.com/",
) -> Optional[Path]:
    """دانلود یک آدرس مستقیم مدیا. مسیر فایل ذخیره‌شده (با پسوند درست) یا None."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Referer": referer})
    tmp = dest.with_name(dest.name + ".part")
    total = 0
    detected: Optional[tuple[str, str]] = None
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
                        detected = _sniff_kind(chunk, ctype)
                        if not detected or (detected[0] == "photo" and not allow_photo):
                            logger.info("Fallback: URL is not an accepted media type (content-type %s).", ctype)
                            return None
                    total += len(chunk)
                    if total > effective_source_max_bytes():
                        logger.info("Fallback: media exceeds MAX_SOURCE_BYTES.")
                        return None
                    fh.write(chunk)
        if total <= 0 or not detected:
            return None
        final = dest.with_suffix(detected[1])
        tmp.replace(final)
        return final
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _best_image_url(node: dict) -> Optional[str]:
    """بزرگ‌ترین نسخه‌ی غیرمربعی عکس (display_resources) یا display_url."""
    best = None
    best_area = -1
    for res in node.get("display_resources") or []:
        src = res.get("src")
        w = int(res.get("config_width") or 0)
        h = int(res.get("config_height") or 0)
        if not src or not str(src).startswith("http"):
            continue
        if w == h and w <= 1080:
            # نسخه‌های مربعی برش‌خورده‌اند؛ فقط اگر چیز دیگری نبود
            area = w * h // 4
        else:
            area = w * h
        if area > best_area:
            best_area = area
            best = src
    return best or node.get("display_url")


def _node_media(node: dict) -> Optional[tuple[str, str]]:
    if node.get("is_video") and node.get("video_url"):
        return "video", node["video_url"]
    if node.get("video_url") and not node.get("display_url"):
        return "video", node["video_url"]
    img = _best_image_url(node)
    if img:
        return "photo", img
    if node.get("video_url"):
        return "video", node["video_url"]
    return None


def _parse_embed_media(page: str) -> tuple[list, bool]:
    """از صفحه‌ی embed لیست (kind, url) اسلایدها را استخراج می‌کند. خروجی دوم: پست حذف/غیرقابل نمایش است."""
    unavailable = "EmbedBrokenMedia" in page
    media: list = []
    m = _CONTEXT_JSON_RE.search(page)
    if m:
        try:
            ctx = json.loads(json.loads(m.group(1)))
            sm = ((ctx.get("gql_data") or {}).get("shortcode_media")) or {}
            edges = ((sm.get("edge_sidecar_to_children") or {}).get("edges")) or []
            if edges:
                for edge in edges:
                    item = _node_media(edge.get("node") or {})
                    if item:
                        media.append(item)
            elif sm:
                item = _node_media(sm)
                if item:
                    media.append(item)
        except Exception as exc:
            logger.info("Instagram embed contextJSON parse failed: %s", type(exc).__name__)
    if not media:
        video_url = _find_embedded_field(page, "video_url")
        if video_url:
            media.append(("video", video_url))
        else:
            img = _find_embedded_field(page, "display_url")
            if img:
                media.append(("photo", img))
    return media, unavailable


def _instagram_embed_caption(page: str) -> str:
    """کپشن پست از صفحه‌ی embed/captioned که همین حالا برای دانلود گرفته شده (بدون درخواست اضافه)."""
    try:
        m = re.search(r'<div class="Caption">(.*?)<div class="CaptionComments">', page, re.S)
        if not m:
            m = re.search(r'<div class="Caption">(.*?)</div>', page, re.S)
        if not m:
            return ""
        body = re.sub(r'<a class="CaptionUsername".*?</a>', '', m.group(1), count=1, flags=re.S)
        body = re.sub(r'<br\s*/?>', '\n', body)
        body = re.sub(r'<[^>]+>', '', body)
        return html.unescape(body).strip()
    except Exception:
        return ""


def _fallback_via_embed(shortcode: str, output_dir: Path) -> tuple[Optional[list], bool]:
    unavailable = False
    for path in ("captioned/", ""):
        for ua in _EMBED_USER_AGENTS:
            try:
                _, body, _ = _http_get(f"https://www.instagram.com/p/{shortcode}/embed/{path}", ua)
            except Exception as exc:
                logger.info("Instagram embed fetch failed (%s): %s", ua[:20], type(exc).__name__)
                continue
            page = body.decode("utf-8", "replace")
            media, broken = _parse_embed_media(page)
            unavailable = unavailable or broken
            if media and path == "captioned/":
                try:
                    from app.source_caption import record_source
                    record_source(output_dir, _instagram_embed_caption(page), platform="instagram")
                except Exception:
                    pass
            if not media:
                logger.info("Instagram embed page (%s) has no media for %s%s.", ua[:20], shortcode, " (broken/removed)" if broken else "")
                if broken:
                    return None, True
                continue
            items = []
            for idx, (kind, media_url) in enumerate(media):
                dest = output_dir / f"{shortcode}_{idx + 1}.bin"
                try:
                    saved = _download_media_to(media_url, dest, allow_photo=True)
                except Exception as exc:
                    logger.info("Instagram embed media download failed: %s", type(exc).__name__)
                    saved = None
                if saved:
                    items.append(MediaItem(saved, _kind_for_path(saved)))
            if items and len(items) == len(media):
                return items, unavailable
            if items:
                logger.info("Instagram embed: only %d/%d slides downloaded for %s.", len(items), len(media), shortcode)
                return items, unavailable
    return None, unavailable


def _fallback_via_kkinstagram(shortcode: str, output_dir: Path) -> Optional[list]:
    dest = output_dir / f"{shortcode}_kk.bin"
    try:
        saved = _download_media_to(
            f"https://kkinstagram.com/p/{shortcode}/", dest,
            user_agent="TelegramBot (like TwitterBot)", timeout=45, allow_photo=True,
        )
        if saved:
            return [MediaItem(saved, _kind_for_path(saved))]
    except Exception as exc:
        logger.info("kkinstagram fallback failed for %s: %s", shortcode, type(exc).__name__)
    return None


def instagram_cookie_free_fallback(url: str, output_dir: Path) -> Optional[DownloadResult]:
    """گرفتن ویدیو/عکس/آلبوم عمومی اینستاگرام بدون کوکی. در صورت شکست None (یا PostUnavailableError)."""
    shortcode = instagram_shortcode(url)
    if not shortcode:
        return None
    output_dir.mkdir(parents=True, exist_ok=True)
    unavailable = False
    # دو دور تلاش: دور دوم بعد از کمی تأخیر (خطاهای گذرای اینستاگرام)
    for attempt in range(2):
        if attempt:
            time.sleep(2)
        items, broken = _fallback_via_embed(shortcode, output_dir)
        unavailable = unavailable or broken
        source = "embed"
        if not items and not broken:
            items = _fallback_via_kkinstagram(shortcode, output_dir)
            source = "kkinstagram"
        if items:
            logger.info(
                "Instagram cookie-free fallback succeeded via %s for %s (%d item(s): %s, %d bytes).",
                source, shortcode, len(items), ",".join(i.kind for i in items),
                sum(i.path.stat().st_size for i in items),
            )
            return DownloadResult(items, f"Instagram {shortcode}")
        if broken:
            break
    if unavailable:
        logger.warning("Instagram post %s is not viewable anonymously (embed reports broken/removed).", shortcode)
        raise PostUnavailableError(shortcode)
    logger.warning("Instagram cookie-free fallback failed for %s.", shortcode)
    return None


# ---------------------------------------------------------------------------
# TikTok cookie-free fallback (tikwm public API)
# ---------------------------------------------------------------------------
def _tikwm_lookup(url: str) -> Optional[dict]:
    api = "https://www.tikwm.com/api/"
    data = urllib.parse.urlencode({"url": url, "hd": "1"}).encode()
    for method in ("POST", "GET"):
        try:
            if method == "POST":
                req = urllib.request.Request(api, data=data, headers={"User-Agent": _MEDIA_USER_AGENT})
            else:
                req = urllib.request.Request(api + "?" + data.decode(), headers={"User-Agent": _MEDIA_USER_AGENT})
            with _http_opener().open(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            if payload.get("code") == 0 and isinstance(payload.get("data"), dict):
                return payload["data"]
            logger.info("tikwm %s returned code %s: %s", method, payload.get("code"), str(payload.get("msg"))[:120])
        except Exception as exc:
            logger.info("tikwm %s failed: %s", method, type(exc).__name__)
    return None


def _abs_tikwm(u: Optional[str]) -> Optional[str]:
    if not u:
        return None
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return "https://www.tikwm.com" + u
    return u


def tiktok_fallback(url: str, output_dir: Path, quality: str = "best") -> Optional[DownloadResult]:
    """دانلود تیک‌تاک (ویدیو بدون واترمارک/HD یا اسلاید عکس) از طریق tikwm."""
    output_dir.mkdir(parents=True, exist_ok=True)
    data = _tikwm_lookup(url)
    if not data:
        return None
    vid = str(data.get("id") or "tiktok")
    title = (data.get("title") or "").strip()
    if title:
        try:
            from app.source_caption import record_source
            record_source(output_dir, title, platform="tiktok")
        except Exception:
            pass
    images = data.get("images") or []
    if images:
        items = []
        for idx, img in enumerate(images):
            img_url = _abs_tikwm(img if isinstance(img, str) else (img or {}).get("url"))
            if not img_url:
                continue
            try:
                saved = _download_media_to(img_url, output_dir / f"{vid}_{idx + 1}.bin", allow_photo=True, referer="https://www.tiktok.com/")
            except Exception as exc:
                logger.info("tikwm image download failed: %s", type(exc).__name__)
                saved = None
            if saved:
                items.append(MediaItem(saved, "photo"))
        if items:
            # صدای اسلایدشو را هم برای درخواست ویس/MP3 نگه می‌داریم
            music = _abs_tikwm(data.get("music") or (data.get("music_info") or {}).get("play"))
            if music:
                try:
                    _download_raw(music, output_dir / f"{vid}_music.mp3", referer="https://www.tiktok.com/")
                except Exception as exc:
                    logger.info("tikwm slideshow music download failed: %s", type(exc).__name__)
            logger.info("TikTok fallback via tikwm succeeded for %s (%d photos).", vid, len(items))
            return DownloadResult(items, title)
        return None
    # ۳۶۰p: «play» فقط وقتی حجمش (size) معلوم و از حجم hdplay (hd_size) کمتر باشد اول امتحان می‌شود؛
    # کاربر ۳۶۰p را با حجم فایل می‌سنجد. در غیر این صورت همان ترتیب کیفیت اصلی (hdplay اول).
    order = ("hdplay", "play", "wmplay")
    if normalize_video_quality(quality) == "360" and data.get("play"):
        try:
            play_size = int(data.get("size") or 0)
            hd_size = int(data.get("hd_size") or 0)
        except (TypeError, ValueError):
            play_size = hd_size = 0
        if play_size > 0 and (not data.get("hdplay") or (hd_size > 0 and play_size < hd_size)):
            order = ("play", "hdplay", "wmplay")
    for key in order:
        vurl = _abs_tikwm(data.get(key))
        if not vurl:
            continue
        try:
            saved = _download_media_to(vurl, output_dir / f"{vid}.bin", referer="https://www.tiktok.com/")
        except Exception as exc:
            logger.info("tikwm video download (%s) failed: %s", key, type(exc).__name__)
            saved = None
        if saved:
            logger.info("TikTok fallback via tikwm succeeded for %s (%s, %d bytes).", vid, key, saved.stat().st_size)
            return DownloadResult([MediaItem(saved, "video")], title)
    return None


def _download_raw(url: str, dest: Path, referer: str = "") -> Optional[Path]:
    headers = {"User-Agent": _MEDIA_USER_AGENT}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    limit = effective_source_max_bytes()
    total = 0
    # قطعه‌قطعه روی دیسک نوشته می‌شود تا فایل‌های بزرگ RAM رندر (۵۱۲ مگابایت) را پر نکنند.
    with _http_opener().open(req, timeout=60) as resp, dest.open("wb") as fh:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                fh.close()
                dest.unlink(missing_ok=True)
                return None
            fh.write(chunk)
    if total <= 0:
        dest.unlink(missing_ok=True)
        return None
    return dest


def _slideshow_music(output_dir: Path) -> Optional[Path]:
    for p in output_dir.glob("*_music.mp3"):
        if p.stat().st_size > 0:
            return p
    return None


def _node_js_runtime() -> dict:
    """Node برای حل چالش‌های JS یوتیوب. yt-dlp پیش‌فرض فقط deno را فعال می‌کند و Node کمتر از ۲۲ را نمی‌پذیرد.
    اگر node روی PATH نبود، باینری Node 24 بسته nodejs-wheel-binaries را مستقیم معرفی می‌کنیم."""
    import shutil
    if shutil.which("node"):
        return {"node": {}}
    try:
        import nodejs_wheel  # نصب‌شده همراه yt-dlp[default]
        cand = Path(nodejs_wheel.__file__).resolve().parent / "bin" / "node"
        if cand.is_file() and os.access(cand, os.X_OK):
            return {"node": {"path": str(cand)}}
    except Exception:
        pass
    return {"node": {}}


def js_runtime_status() -> str:
    """برای لاگ استارتاپ: آیا Node قابل استفاده برای yt-dlp پیدا می‌شود (بدون هیچ اطلاعات حساس)."""
    import shutil
    cfg = _node_js_runtime().get("node", {})
    path = cfg.get("path") or shutil.which("node")
    if not path:
        return "node JS runtime NOT found"
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception as exc:
        return f"node JS runtime at {path} failed: {type(exc).__name__}"
    return f"node JS runtime available: {out} ({path})"


BGUTIL_POT_BASE_URL = (os.getenv("BGUTIL_POT_BASE_URL") or "http://127.0.0.1:4416").strip().rstrip("/")


def pot_provider_status() -> str:
    """برای لاگ استارتاپ: آیا سرور PO Token (bgutil HTTP) در دسترس است و افزونه‌ی yt-dlp نصب شده؟"""
    try:
        import importlib.metadata as md
        plugin_version = md.version("bgutil-ytdlp-pot-provider")
    except Exception:
        plugin_version = None
    plugin = f"plugin bgutil-ytdlp-pot-provider {plugin_version}" if plugin_version else "plugin bgutil-ytdlp-pot-provider NOT installed"
    try:
        req = urllib.request.Request(BGUTIL_POT_BASE_URL + "/ping")
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return f"bgutil PO Token server reachable at {BGUTIL_POT_BASE_URL} (server {data.get('version')}); {plugin}"
    except Exception as exc:
        return f"bgutil PO Token server NOT reachable at {BGUTIL_POT_BASE_URL} ({type(exc).__name__}); {plugin}"


def _apply_common_opts(ydl_opts: dict, user_id: Optional[int]) -> None:
    cookiefile = resolve_cookiefile(user_id)
    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile
    if PROXY_URL:
        ydl_opts["proxy"] = PROXY_URL
    # حل چالش n/sig یوتیوب با Node (در غیر این صورت با کوکی: «The page needs to be reloaded»)
    ydl_opts.setdefault("js_runtimes", _node_js_runtime())
    # سرور PO Token محلی bgutil (اگر بالا باشد، yt-dlp برای کلاینت‌هایی مثل mweb توکن می‌گیرد)
    ea = dict(ydl_opts.get("extractor_args") or {})
    ea.setdefault("youtubepot-bgutilhttp", {"base_url": [BGUTIL_POT_BASE_URL]})
    ydl_opts["extractor_args"] = ea


# کلاینت‌های پلیر که با کوکی لاگین امتحان می‌شوند (به ترتیب)
_YT_COOKIE_CLIENTS = ("mweb", "tv", "web_embedded")


def _yt_cookie_client_opts(ydl_opts: dict, client: str) -> dict:
    """همان تنظیمات، با حفظ کوکی و کلاینت مشخص پلیر یوتیوب."""
    opts = dict(ydl_opts)
    ea = dict(opts.get("extractor_args") or {})
    yt = dict(ea.get("youtube") or {})
    yt["player_client"] = [client]
    ea["youtube"] = yt
    opts["extractor_args"] = ea
    return opts


def _convert_audio(src: Path, output_dir: Path, as_voice: bool) -> Path:
    out = output_dir / f"{src.stem}{'.ogg' if as_voice else '.mp3'}"
    if as_voice:
        cmd = ["ffmpeg", "-y", "-i", str(src), "-vn", "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", str(out)]
    else:
        cmd = ["ffmpeg", "-y", "-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(out)]
    subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=300)
    return out


def _ydl_collect_files(info: dict, ydl: yt_dlp.YoutubeDL, output_dir: Path) -> list:
    """فایل‌های دانلودشده توسط yt-dlp (شامل آلبوم‌های چنداسلایدی اینستاگرام)."""
    entries = info.get("entries")
    items = []
    if entries:
        for entry in entries:
            if not entry:
                continue
            try:
                fp = _find_downloaded_file(entry, ydl, output_dir)
            except Exception:
                continue
            if fp.suffix.lower() in IMAGE_EXTS or fp.suffix.lower() in VIDEO_EXTS:
                items.append(MediaItem(fp, _kind_for_path(fp)))
        if items:
            return items
    fp = _find_downloaded_file(info, ydl, output_dir, preferred_ext=".mp4")
    return [MediaItem(fp, _kind_for_path(fp))]



# ---------------------------------------------------------------------------
# Threads (threads.net / threads.com) cookie-free extraction
# ---------------------------------------------------------------------------
# yt-dlp (2026.12) هیچ استخراج‌کننده‌ی اختصاصی برای تردز ندارد و threads.net هم
# به threads.com ریدایرکت می‌شود، پس همیشه «Unsupported URL» می‌دهد.
# صفحه‌ی عمومی پست با User-Agent گوگل‌بات داده‌ی JSON پست (video_versions /
# image_versions2 / carousel_media) را دارد و صفحه‌ی embed (/t/<code>/embed)
# با UA خزنده‌ی پیش‌نمایش لینک، تگ‌های <video>/<img> مدیا را دارد.

_THREADS_HOST_RE = re.compile(r"(?:^|//|\.)threads\.(?:net|com)(?:[:/]|$)", re.IGNORECASE)
_THREADS_CODE_RES = (
    re.compile(r"threads\.(?:net|com)/(?:@[^/?#]+/)?(?:post|t)/([A-Za-z0-9_-]+)", re.IGNORECASE),
)
_THREADS_GOOGLEBOT_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
_THREADS_REFERER = "https://www.threads.com/"
_JSON_SCRIPT_RE = re.compile(r'<script[^>]*type="application/json"[^>]*>(.*?)<\/script>', re.DOTALL)


def is_threads_url(url: str) -> bool:
    try:
        host = urllib.parse.urlsplit(url or "").hostname or ""
    except ValueError:
        return False
    host = host.lower()
    return host in {"threads.net", "threads.com"} or host.endswith(".threads.net") or host.endswith(".threads.com")


def threads_post_code(url: str) -> Optional[str]:
    for rx in _THREADS_CODE_RES:
        m = rx.search(url or "")
        if m:
            return m.group(1)
    return None


def _threads_resolve_share(url: str) -> Optional[str]:
    """لینک‌های کوتاه /share/... را دنبال می‌کند تا کد پست پیدا شود."""
    try:
        final, body, _ = _http_get(url, "facebookexternalhit/1.1")
    except Exception as exc:
        logger.info("Threads share link resolve failed: %s", type(exc).__name__)
        return None
    code = threads_post_code(final)
    if code:
        return code
    page = body.decode("utf-8", "replace")
    m = re.search(r'(?:canonical|og:url)"[^>]*?(?:post|t)/([A-Za-z0-9_-]+)', page) or \
        re.search(r'content="[^"]*threads\.(?:net|com)/(?:&#064;|@)?[^"/]*/?(?:post|t)/([A-Za-z0-9_-]+)', page)
    return m.group(1) if m else None


def _threads_find_post(obj, code: str) -> Optional[dict]:
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if cur.get("code") == code and "media_type" in cur:
                return cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def _threads_best_video(node: dict) -> Optional[str]:
    best, best_area = None, -1
    for v in node.get("video_versions") or []:
        u = v.get("url")
        if not u:
            continue
        area = int(v.get("width") or 0) * int(v.get("height") or 0)
        if area >= best_area:
            best, best_area = u, area
    return best


def _threads_best_image(node: dict) -> Optional[str]:
    best, best_area = None, -1
    for c in ((node.get("image_versions2") or {}).get("candidates")) or []:
        u = c.get("url")
        if not u:
            continue
        area = int(c.get("width") or 0) * int(c.get("height") or 0)
        if area > best_area:
            best, best_area = u, area
    return best


def _threads_node_media(node: dict) -> list:
    """لیست (kind, url) برای یک پست/اسلاید تردز (با پشتیبانی از آلبوم و پست نقل‌قول‌شده)."""
    children = node.get("carousel_media") or []
    if children:
        media = []
        for child in children:
            media.extend(_threads_node_media(child))
        if media:
            return media
    video = _threads_best_video(node)
    if video:
        return [("video", video)]
    image = _threads_best_image(node)
    if image:
        return [("photo", image)]
    quoted = (((node.get("text_post_app_info") or {}).get("share_info") or {}).get("quoted_post"))
    if isinstance(quoted, dict) and quoted is not node:
        return _threads_node_media(quoted)
    return []


def _threads_via_json(code: str) -> tuple[Optional[list], str]:
    for ua in (_THREADS_GOOGLEBOT_UA, "facebookexternalhit/1.1"):
        try:
            _, body, _ = _http_get(f"https://www.threads.com/t/{code}", ua)
        except Exception as exc:
            logger.info("Threads post page fetch failed (%s): %s", ua[:20], type(exc).__name__)
            continue
        page = body.decode("utf-8", "replace")
        for m in _JSON_SCRIPT_RE.finditer(page):
            s = m.group(1)
            if code not in s:
                continue
            try:
                data = json.loads(s)
            except Exception:
                continue
            post = _threads_find_post(data, code)
            if not post:
                continue
            caption = ((post.get("caption") or {}).get("text") or "").strip()
            media = _threads_node_media(post)
            if media:
                return media, caption
            return None, caption
    return None, ""


_EMBED_MEDIA_TAG_RE = re.compile(
    r'<div class="(?:SingleInnerMediaContainer|MediaScrollImageContainer)[^"]*"[^>]*>(.*?)(?=<div class="(?:SingleInnerMediaContainer|MediaScrollImageContainer)|$)',
    re.DOTALL,
)


def _threads_via_embed(code: str) -> Optional[list]:
    for ua in ("facebookexternalhit/1.1", _THREADS_GOOGLEBOT_UA):
        try:
            _, body, _ = _http_get(f"https://www.threads.com/t/{code}/embed", ua)
        except Exception as exc:
            logger.info("Threads embed fetch failed (%s): %s", ua[:20], type(exc).__name__)
            continue
        page = body.decode("utf-8", "replace")
        media = []
        # فقط مدیای داخل کانتینرهای مدیا (نه آواتار و آیکن‌ها)
        for block in re.finditer(r'<div class="[^"]*(?:SingleInnerMediaContainer|MediaScrollImageContainer)[^"]*"', page):
            start = block.end()
            nxt = re.search(r'<div class="[^"]*(?:SingleInnerMediaContainer|MediaScrollImageContainer)[^"]*"', page[start:])
            chunk = page[start:start + (nxt.start() if nxt else 20000)]
            vm = re.search(r"<video\b.*?<source\b[^>]*\ssrc=\"([^\"]+)\"", chunk, re.DOTALL) or \
                re.search(r"<video\b[^>]*\ssrc=\"([^\"]+)\"", chunk, re.DOTALL)
            if vm:
                media.append(("video", html.unescape(vm.group(1))))
                continue
            im = re.search(r"<img\b[^>]*\ssrc=\"([^\"]+)\"", chunk)
            if im:
                media.append(("photo", html.unescape(im.group(1))))
        if media:
            return media
    return None


def _threads_webp_to_jpeg(path: Path) -> Optional[Path]:
    """تلگرام عکس webp را همیشه به‌صورت photo نمی‌پذیرد؛ تبدیل به JPEG."""
    out = path.with_suffix(".jpg")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(path), "-frames:v", "1", "-q:v", "2", str(out)],
            capture_output=True, text=True, check=True, timeout=60,
        )
    except Exception as exc:
        logger.info("Threads webp->jpeg conversion failed: %s", type(exc).__name__)
        return None
    if out.is_file() and out.stat().st_size > 0:
        path.unlink(missing_ok=True)
        return out
    return None


def threads_cookie_free_fallback(url: str, output_dir: Path) -> Optional[DownloadResult]:
    """گرفتن ویدیو/عکس/آلبوم عمومی تردز بدون کوکی."""
    code = threads_post_code(url)
    if not code and re.search(r"/share/", url or "", re.IGNORECASE):
        code = _threads_resolve_share(url)
    if not code:
        logger.info("Threads URL has no post code: %s", url)
        return None
    output_dir.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        if attempt:
            time.sleep(2)
        media, caption = _threads_via_json(code)
        source = "json"
        if not media:
            media = _threads_via_embed(code)
            source = "embed"
        if not media:
            continue
        items = []
        for idx, (kind, media_url) in enumerate(media):
            try:
                saved = _download_media_to(
                    media_url, output_dir / f"threads_{code}_{idx + 1}.bin",
                    allow_photo=True, referer=_THREADS_REFERER,
                )
            except Exception as exc:
                logger.info("Threads media download failed: %s", type(exc).__name__)
                saved = None
            if saved and saved.suffix.lower() == ".webp":
                saved = _threads_webp_to_jpeg(saved) or saved
            if saved:
                items.append(MediaItem(saved, _kind_for_path(saved)))
        if items:
            if len(items) != len(media):
                logger.info("Threads: only %d/%d items downloaded for %s.", len(items), len(media), code)
            logger.info(
                "Threads fallback succeeded via %s for %s (%d item(s): %s, %d bytes).",
                source, code, len(items), ",".join(i.kind for i in items),
                sum(i.path.stat().st_size for i in items),
            )
            if caption:
                try:
                    from app.source_caption import record_source
                    record_source(output_dir, caption, platform="threads")
                except Exception:
                    pass
            return DownloadResult(items, caption or f"Threads {code}")
    logger.warning("Threads fallback failed for %s.", code)
    return None


def _platform_fallback(url: str, output_dir: Path, quality: str = "best") -> Optional[DownloadResult]:
    if is_instagram_url(url):
        return instagram_cookie_free_fallback(url, output_dir)
    if is_tiktok_url(url):
        return tiktok_fallback(url, output_dir, quality)
    if is_threads_url(url):
        return threads_cookie_free_fallback(url, output_dir)
    return None


# ---------------------------------------------------------------------------
# YouTube cookie-free fallback
# ---------------------------------------------------------------------------
# روی آی‌پی دیتاسنتر (مثل Render فرانکفورت) کلاینت‌های پیش‌فرض yt-dlp برای یوتیوب
# خطای «Sign in to confirm you're not a bot» می‌دهند. اگر تلاش عادی (با کوکی، اگر
# کاربر/سرور کوکی داشته باشد) شکست بخورد، همان yt-dlp با کلاینت‌های دیگری از
# پلیر یوتیوب و بدون کوکی امتحان می‌شود (ios_producer روی همین سرور H.264/AAC
# تمیز داد و به JS runtime نیاز ندارد). اگر همه شکست خوردند، pytubefix (در صورت
# نصب بودن) به عنوان لایه‌ی آخر امتحان می‌شود.

_YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
}
# mweb اول: با PO Token از bgutil کار می‌کند و برای عبور از «Sign in to confirm you're not a bot» طراحی شده
_YT_FALLBACK_CLIENTS = ("mweb", "ios_producer", "tv_embedded", "visionos", "android_music", "android_creator")
_YT_PYTUBEFIX_CLIENTS = ("ANDROID_VR", "VISION_OS")


# ---------------------------------------------------------------------------
# YouTube bot-check circuit breaker
# ---------------------------------------------------------------------------
# وقتی یوتیوب روی آی‌پی سرور خطای «Sign in to confirm you're not a bot» می‌دهد،
# حداکثر دو تلاش مستقیم سریع (default و mweb با کوکی) انجام می‌شود و بلافاصله به
# Cobalt می‌رویم. بعد از آن، به مدت ۳۰ دقیقه تلاش‌های مستقیم یوتیوب کلاً رد
# می‌شوند و درخواست‌های بعدی مستقیم از Cobalt دانلود می‌شوند.
_YT_BREAKER_SECONDS = float(os.getenv("YT_DIRECT_BLOCK_SECONDS", "1800"))
_YT_DIRECT_BLOCKED_UNTIL = 0.0
_yt_breaker_lock = threading.Lock()


def _is_yt_bot_check(exc: BaseException) -> bool:
    text = str(exc).lower()
    return (
        "not a bot" in text
        or "detected as a bot" in text
        or "sign in to confirm" in text
    )


def yt_direct_blocked() -> bool:
    return time.monotonic() < _YT_DIRECT_BLOCKED_UNTIL


# روی Render آی‌پی دیتاسنتر همیشه خطای ربات می‌گیرد؛ از همان شروع پروسه تلاش مستقیم رد می‌شود
# و یوتیوب مستقیم از Cobalt دانلود می‌شود (صرفه‌جویی ۱۵ تا ۳۰ ثانیه در اولین درخواست بعد از هر ری‌استارت).
_YT_COBALT_FIRST = (os.getenv("YT_COBALT_FIRST") or ("1" if os.getenv("RENDER") else "0")).strip().lower() in {"1", "true", "yes"}


def _yt_skip_direct() -> bool:
    return _YT_COBALT_FIRST or yt_direct_blocked()


def _trip_yt_breaker(reason: str) -> None:
    global _YT_DIRECT_BLOCKED_UNTIL
    with _yt_breaker_lock:
        already = time.monotonic() < _YT_DIRECT_BLOCKED_UNTIL
        _YT_DIRECT_BLOCKED_UNTIL = time.monotonic() + _YT_BREAKER_SECONDS
    if not already:
        logger.warning(
            "YouTube direct yt-dlp blocked by bot-check (%s); skipping direct attempts for %d minutes and using Cobalt.",
            reason[:120], int(_YT_BREAKER_SECONDS // 60),
        )


def _yt_fast_second_attempt_opts(ydl_opts: dict) -> dict:
    """تلاش مستقیم دوم و سریع: کلاینت mweb (با کوکی اگر موجود باشد، PO Token از bgutil)."""
    if "cookiefile" in ydl_opts:
        return _yt_cookie_client_opts(ydl_opts, "mweb")
    return _yt_client_opts(ydl_opts, "mweb")


def is_youtube_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    return host in _YOUTUBE_HOSTS or host.endswith(".youtube.com")


def _clear_dir_files(output_dir: Path) -> None:
    for p in output_dir.iterdir():
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            pass


def _yt_client_opts(ydl_opts: dict, client: str) -> dict:
    """همان تنظیمات، ولی بدون کوکی و با کلاینت مشخص پلیر یوتیوب."""
    opts = dict(ydl_opts)
    opts.pop("cookiefile", None)
    ea = {k: v for k, v in (opts.get("extractor_args") or {}).items() if k != "youtube"}
    ea["youtube"] = {"player_client": [client]}
    opts["extractor_args"] = ea
    return opts


def _height_of(stream) -> int:
    res = getattr(stream, "resolution", None) or ""
    return int(res[:-1]) if res.endswith("p") and res[:-1].isdigit() else 0


def _pytubefix_objects(url: str):
    """هر کلاینت pytubefix که فهرست استریم بدهد (ANDROID_VR، بعد VISION_OS)."""
    from pytubefix import YouTube  # اختیاری
    found = []
    for client in _YT_PYTUBEFIX_CLIENTS:
        try:
            yt = YouTube(url, client=client, proxies={"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None)
            streams = yt.streams
            if len(streams):
                found.append((yt, streams, client))
        except Exception as exc:
            logger.info("pytubefix %s failed for %s: %s", client, url, str(exc)[:150])
    if not found:
        raise RuntimeError("pytubefix could not extract streams")
    return found


def _abr(stream) -> int:
    raw = (getattr(stream, "abr", None) or "0kbps").replace("kbps", "").strip()
    return int(raw) if raw.isdigit() else 0


def _pytubefix_video(url: str, output_dir: Path, quality: str) -> DownloadResult:
    max_h = _requested_height_cap(quality) or 10_000
    errors = []
    for yt, streams, client in _pytubefix_objects(url):
        vid = yt.video_id
        title = (getattr(yt, "title", "") or "").strip()
        # اول ترکیب ویدیو+صدا (کیفیت انتخابی)، اگر نشد فایل progressive
        all_videos = [s for s in streams.filter(only_video=True) if _height_of(s) > 0]
        videos = [s for s in all_videos if _height_of(s) <= max_h]
        if not videos and max_h == 360 and all_videos:
            # هیچ ۳۶۰p یا پایین‌تری نیست: کوچک‌ترین کیفیت موجود (بدون تبدیل مجدد)
            videos = [min(all_videos, key=_height_of)]
        videos.sort(key=lambda s: (_height_of(s), 1 if "avc" in (s.video_codec or "") else 0), reverse=True)
        audios = sorted(streams.filter(only_audio=True), key=lambda s: (1 if s.subtype in {"mp4", "m4a"} else 0, _abr(s)), reverse=True)
        if videos and audios:
            v, a = videos[0], audios[0]
            try:
                vp = Path(v.download(output_path=str(output_dir), filename=f"{vid}_ptb_v.{v.subtype}", skip_existing=False, timeout=60))
                ap = Path(a.download(output_path=str(output_dir), filename=f"{vid}_ptb_a.{a.subtype}", skip_existing=False, timeout=60))
                out = output_dir / f"{vid}_ptb.mp4"
                copy_v = v.subtype == "mp4" and "avc" in (v.video_codec or "")
                cmd = ["ffmpeg", "-y", "-i", str(vp), "-i", str(ap), "-map", "0:v:0", "-map", "1:a:0"]
                cmd += ["-c:v", "copy"] if copy_v else ["-c:v", "libx264", "-preset", "veryfast"]
                cmd += ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)]
                subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=900)
                vp.unlink(missing_ok=True)
                ap.unlink(missing_ok=True)
                logger.info("YouTube fallback succeeded via pytubefix/%s (merged %s) for %s.", client, v.resolution, url)
                return _single(out, title)
            except Exception as exc:
                errors.append(f"{client} merge: {str(exc)[:100]}")
                _clear_dir_files(output_dir)
        prog_all = list(streams.filter(progressive=True, file_extension="mp4"))
        progressive = [s for s in prog_all if _height_of(s) <= max_h]
        if not progressive and max_h == 360:
            known = [s for s in prog_all if _height_of(s) > 0]
            progressive = [min(known, key=_height_of)] if known else []
        progressive = progressive or prog_all
        if progressive:
            best = max(progressive, key=_height_of)
            try:
                path = Path(best.download(output_path=str(output_dir), filename=f"{vid}_ptb.mp4", skip_existing=False, timeout=60))
                logger.info("YouTube fallback succeeded via pytubefix/%s (progressive %s) for %s.", client, best.resolution, url)
                return _single(path, title)
            except Exception as exc:
                errors.append(f"{client} progressive: {str(exc)[:100]}")
                _clear_dir_files(output_dir)
    raise RuntimeError("pytubefix video failed: " + "; ".join(errors))


def _pytubefix_audio(url: str, output_dir: Path, as_voice: bool) -> tuple[Path, str]:
    errors = []
    for yt, streams, client in _pytubefix_objects(url):
        audios = list(streams.filter(only_audio=True)) or list(streams.filter(progressive=True))
        audios.sort(key=_abr, reverse=True)
        for a in audios[:3]:
            try:
                src = Path(a.download(output_path=str(output_dir), filename=f"{yt.video_id}_ptb_src.{a.subtype}", skip_existing=False, timeout=60))
                out = _convert_audio(src, output_dir, as_voice)
                src.unlink(missing_ok=True)
                logger.info("YouTube fallback succeeded via pytubefix/%s (audio) for %s.", client, url)
                return out, (getattr(yt, "title", "") or "").strip()
            except Exception as exc:
                errors.append(f"{client} {a.itag}: {str(exc)[:80]}")
                _clear_dir_files(output_dir)
    raise RuntimeError("pytubefix audio failed: " + "; ".join(errors))



# ---------------------------------------------------------------------------
# SoundCloud (سکوی فقط‌صدا)
# ---------------------------------------------------------------------------
# yt-dlp ترک‌های عمومی ساندکلود را بدون کوکی از استریم HLS (AAC) می‌گیرد.
# لینک‌های کوتاه اشتراک‌گذاری اپ (on.soundcloud.com/...) استخراج‌کننده‌ی مستقیم
# ندارند، پس اول ریدایرکت آن‌ها تا آدرس اصلی ترک دنبال می‌شود.

def is_soundcloud_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    return host == "soundcloud.com" or host.endswith(".soundcloud.com")


def resolve_soundcloud_url(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return url
    if host != "on.soundcloud.com":
        return url
    try:
        opener = _http_opener()
        req = urllib.request.Request(url, headers={"User-Agent": _MEDIA_USER_AGENT})
        with opener.open(req, timeout=20) as resp:
            final = resp.geturl()
        if final and is_soundcloud_url(final) and (urllib.parse.urlsplit(final).hostname or "").lower() != "on.soundcloud.com":
            logger.info("Resolved SoundCloud short link to %s", final.split("?")[0])
            return final
    except Exception as exc:
        logger.info("SoundCloud short link resolve failed: %s", type(exc).__name__)
    return url


# ---------------------------------------------------------------------------
# YouTube off-IP fallback (proxy / external bridge)
# ---------------------------------------------------------------------------
# آی‌پی سرور رندر (فرانکفورت) توسط یوتیوب بلاک شده و همه‌ی کلاینت‌های yt-dlp و
# pytubefix خطای «Sign in to confirm you're not a bot» می‌گیرند. بعد از شکست
# تلاش‌های مستقیم، دانلود از مسیر دیگری انجام می‌شود:
#   ۱) پروکسی‌های تنظیم‌شده در PROXY_URL / PROXY_URLS (با کاما جدا شوند)
#   ۲) سرویس واسط عمومی Cobalt (سرور Cobalt خودش از یوتیوب می‌گیرد)
#   ۳) استخر پروکسی رایگان عمومی با بررسی موازی سریع و کش پروکسی سالم در حافظه
# هیچ کوکی‌ای از طریق پروکسی‌های رایگان یا سرویس واسط فرستاده نمی‌شود.

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

_YT_OFFIP_CLIENTS = ("ios_producer", "default")
_COBALT_PRIMARY = "https://api.cobalt.liubquanti.click"
# نمونه‌های عمومی دیگری که در تست زنده (۲۶ دسامبر ۲۰۲۶) بدون JWT/Turnstile ویدیوی یوتیوب دادند: هیچ‌کدام.
_COBALT_EXTRA_DEFAULTS: tuple = ()


def _ordered_cobalt_apis() -> tuple:
    """نمونه‌های پیش‌فرض تأییدشده (فقط نمونه‌هایی که بدون احراز هویت/Turnstile برای یوتیوب جواب دادند)
    + نمونه‌های COBALT_API_URLS (با کاما جدا شوند) به عنوان پشتیبان."""
    raw = [u.strip().rstrip("/") for u in ",".join([os.getenv("COBALT_API_URLS") or "", os.getenv("COBALT_INSTANCES") or ""]).split(",") if u.strip()]
    out = [_COBALT_PRIMARY]
    for u in _COBALT_EXTRA_DEFAULTS:
        u = u.strip().rstrip("/")
        if u and u not in out:
            out.append(u)
    for u in raw:
        if u.startswith("http") and u not in out:
            out.append(u)
    return tuple(out)


_COBALT_APIS = _ordered_cobalt_apis()
_FREE_PROXY_SOURCES = (
    ("https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=protocolipport&format=text&timeout=5000", "http"),
    ("https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks5&proxy_format=protocolipport&format=text&timeout=5000", "socks5h"),
    ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt", "http"),
    ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt", "socks5h"),
    ("https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt", "http"),
    ("https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt", "socks5h"),
)
_PROXY_LIST_TTL = 1800          # فهرست پروکسی‌ها هر ۳۰ دقیقه تازه می‌شود
_PROXY_PROBE_BUDGET = 6.0       # حداکثر زمان بررسی پروکسی‌ها (ثانیه)
_PROXY_PROBE_SAMPLE = 60        # تعداد پروکسی در هر دور بررسی
_PROXY_YTDLP_TRIES = 2          # حداکثر تلاش yt-dlp با پروکسی‌های تأییدشده
_FREE_PROXY_STAGE_BUDGET = 18.0 # سقف کل مرحله‌ی پروکسی رایگان (بررسی + تلاش‌ها)، ثانیه
_FREE_PROXY_LIST_TIMEOUT = 4    # مهلت دریافت هر فهرست پروکسی (ثانیه)

_proxy_lock = threading.Lock()
_proxy_cache: dict = {"list": [], "fetched": 0.0, "good": [], "bad": {}}


def _configured_proxies() -> list:
    raw = ",".join([os.getenv("PROXY_URLS", ""), PROXY_URL or ""])
    out = []
    for p in raw.split(","):
        p = p.strip()
        if p and p not in out:
            out.append(p)
    return out


def _proxy_label(proxy: str) -> str:
    """آدرس پروکسی بدون نام کاربری/رمز برای لاگ."""
    try:
        parts = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
        return f"{parts.scheme}://{parts.hostname}:{parts.port}"
    except Exception:
        return "<proxy>"


def _fetch_text_direct(url: str, timeout: int = 10) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _load_free_proxy_list() -> list:
    now = time.time()
    with _proxy_lock:
        if _proxy_cache["list"] and now - _proxy_cache["fetched"] < _PROXY_LIST_TTL:
            return list(_proxy_cache["list"])
    found = []

    def fetch(src):
        url, scheme = src
        try:
            return scheme, _fetch_text_direct(url, timeout=_FREE_PROXY_LIST_TIMEOUT)
        except Exception as exc:
            logger.info("Proxy list fetch failed for %s: %s", urllib.parse.urlsplit(url).hostname, type(exc).__name__)
            return scheme, ""

    with ThreadPoolExecutor(max_workers=len(_FREE_PROXY_SOURCES)) as ex:
        for scheme, text in ex.map(fetch, _FREE_PROXY_SOURCES):
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "://" in line:
                    sch, rest = line.split("://", 1)
                    sch = "socks5h" if sch.startswith("socks5") else sch
                else:
                    sch, rest = scheme, line
                if sch not in {"http", "https", "socks5h", "socks4"}:
                    continue
                p = f"{sch}://{rest}"
                if p not in found:
                    found.append(p)
    if found:
        with _proxy_lock:
            _proxy_cache["list"] = found
            _proxy_cache["fetched"] = now
    logger.info("Loaded %d free proxies from public lists.", len(found))
    return found


def _probe_proxy_youtube(proxy: str, timeout: int = 3) -> bool:
    """بررسی سریع: آیا پروکسی به یوتیوب وصل می‌شود؟"""
    try:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        req = urllib.request.Request("https://www.youtube.com/generate_204", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.build_opener(handler).open(req, timeout=timeout) as resp:
            return resp.status in (200, 204)
    except Exception:
        return False


def _candidate_free_proxies() -> list:
    """پروکسی‌های سالم قبلی اول، بعد پروکسی‌های تازه‌بررسی‌شده."""
    with _proxy_lock:
        good = list(_proxy_cache["good"])
        bad = dict(_proxy_cache["bad"])
    now = time.time()
    pool = [p for p in _load_free_proxy_list() if p not in good and now - bad.get(p, 0) > 3600]
    random.shuffle(pool)
    sample = pool[:_PROXY_PROBE_SAMPLE]
    reachable = []
    deadline = time.time() + _PROXY_PROBE_BUDGET
    if sample:
        ex = ThreadPoolExecutor(max_workers=40)
        futures = {ex.submit(_probe_proxy_youtube, p): p for p in sample}
        try:
            for fut in as_completed(futures, timeout=_PROXY_PROBE_BUDGET):
                try:
                    if fut.result():
                        reachable.append(futures[fut])
                except Exception:
                    pass
                if len(reachable) >= 25 or time.time() > deadline:
                    break
        except Exception:
            pass
        ex.shutdown(wait=False, cancel_futures=True)
    logger.info("Free proxy probe: %d/%d reachable from YouTube.", len(reachable), len(sample))
    return good + reachable


def _remember_proxy(proxy: str, ok: bool) -> None:
    with _proxy_lock:
        good = _proxy_cache["good"]
        if proxy in good:
            good.remove(proxy)
        if ok:
            good.insert(0, proxy)
            del good[8:]
            _proxy_cache["bad"].pop(proxy, None)
        else:
            _proxy_cache["bad"][proxy] = time.time()


def _offip_opts(ydl_opts: dict, proxy: str, client: str) -> dict:
    opts = dict(ydl_opts)
    opts.pop("cookiefile", None)
    opts["proxy"] = proxy
    opts["socket_timeout"] = 6
    opts["retries"] = 0
    opts["extractor_retries"] = 0
    opts["fragment_retries"] = 1
    if client != "default":
        ea = {k: v for k, v in (opts.get("extractor_args") or {}).items() if k != "youtube"}
        ea["youtube"] = {"player_client": [client]}
        opts["extractor_args"] = ea
    return opts


_COBALT_API_TIMEOUT = float(os.getenv("COBALT_API_TIMEOUT", "22"))      # قبلاً ۸ ثانیه
_COBALT_FILE_TIMEOUT = float(os.getenv("COBALT_FILE_TIMEOUT", "120"))   # مهلت هر خواندن سوکت (بی‌حرکتی)، نه کل زمان دانلود
_BRIDGE_TRUNCATED_RATIO = 0.5   # اگر کمتر از ۵۰٪ حجم تخمینی برسد، فایل ناقص حساب می‌شود   # قبلاً ۶۰ ثانیه
_COBALT_ROUNDS = 5            # حداکثر دور تلاش (هر دور: مسابقه‌ی موازی بین حداکثر ۳ نمونه)؛ سرور واسط گاهی فایل خالی از clxxped-lime می‌دهد
_COBALT_RACE_WIDTH = 3        # حداکثر تعداد نمونه‌ی همزمان در هر مسابقه
_COBALT_BACKOFF = (0.8, 1.6)  # مکث کوتاه بین دورها (ثانیه)
_cobalt_host_latency: dict = {}   # host -> آخرین زمان پاسخ موفق (ثانیه)، برای مرتب‌سازی سریع‌ترین اول
_cobalt_host_bad: dict = {}       # host -> زمان آخرین خطای اتصال
_cobalt_latency_lock = threading.Lock()
_COBALT_HOST_COOLDOWN = float(os.getenv("COBALT_HOST_COOLDOWN", "240"))  # میزبان خطادار ۴ دقیقه کنار گذاشته می‌شود
_COBALT_QUICK_FAILURE_SECONDS = 30.0   # تلاش‌های اضافه فقط بعد از شکست سریع
_COBALT_MAX_ATTEMPTS_PER_HOST = 4   # حداکثر تلاش برای هر میزبان در یک درخواست (قبلاً تا ۵ دور روی همان میزبان)
_cobalt_host_cooldown_until: dict = {}   # host -> زمان پایان cooldown (time.time)


def _cobalt_host(api: str) -> str:
    return urllib.parse.urlsplit(api).hostname or api


def _cobalt_mark_failed(api: str, reason: str = "") -> None:
    host = _cobalt_host(api)
    with _cobalt_latency_lock:
        _cobalt_host_bad[host] = time.time()
        _cobalt_host_cooldown_until[host] = time.time() + _COBALT_HOST_COOLDOWN


def _cobalt_in_cooldown(api: str) -> bool:
    with _cobalt_latency_lock:
        return time.time() < _cobalt_host_cooldown_until.get(_cobalt_host(api), 0)


def _cobalt_clear_cooldown(api: str) -> None:
    with _cobalt_latency_lock:
        _cobalt_host_cooldown_until.pop(_cobalt_host(api), None)


def _cobalt_request(api: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        api + "/", data=data, method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=_COBALT_API_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _download_bridge_file(url: str, dest: Path, timeout: Optional[float] = None, proxy: Optional[str] = None) -> Path:
    timeout = _COBALT_FILE_TIMEOUT if timeout is None else timeout
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
    if proxy:
        _check_lookup_url(url, allowed=None)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}), _LookupRedirect())
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp, dest.open("wb") as f:
        total = 0
        expected = None
        exact_length = False
        try:
            cl = resp.headers.get("Content-Length")
            if cl and not resp.headers.get("Content-Encoding"):
                expected = int(cl)
                exact_length = bool(expected)
            if not expected:
                # تونل Cobalt معمولاً chunked است و حجم را فقط تقریبی در Estimated-Content-Length می‌فرستد
                est = resp.headers.get("Estimated-Content-Length")
                if est and int(est) > 0:
                    expected = int(est)
        except Exception:
            expected = None
        if expected and jobstate.check_size_limit(dest, expected):
            raise jobstate.DownloadAborted("download aborted: size limit exceeded")
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > effective_source_max_bytes():
                raise RuntimeError("bridge file exceeds max source size")
            f.write(chunk)
            bridge_progress(dest, total, expected)
            if jobstate.is_aborted_for_path(dest):
                raise jobstate.DownloadAborted("download aborted: stalled with no progress")
    if not dest.is_file() or dest.stat().st_size < 1024:
        raise RuntimeError("bridge returned an empty file")
    # اتصال وسط کار قطع شده: فایل ناقص تحویل داده نشود (تخمین Cobalt تقریبی است، پس فقط اختلاف واضح)
    if expected and exact_length and total < expected:
        raise RuntimeError(f"bridge file truncated: {total} of {expected} bytes")
    if expected and not exact_length and total < expected * _BRIDGE_TRUNCATED_RATIO:
        raise RuntimeError(f"bridge file truncated: {total} of ~{expected} bytes")
    return dest


def _media_ok(path: Path, need_video: bool) -> bool:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        kinds = set(res.stdout.split())
        return ("video" in kinds) if need_video else ("audio" in kinds)
    except Exception:
        return False


def _cobalt_ranked_apis() -> list:
    """نمونه‌ها را سریع‌ترین اول مرتب می‌کند (بر اساس آخرین زمان پاسخ موفق)؛ نمونه‌هایی که اخیراً
    خطای اتصال داده‌اند به انتها می‌روند. بدون نمونه‌ی اضافه، همان ترتیب پیش‌فرض می‌ماند."""
    apis = list(_ordered_cobalt_apis())
    if len(apis) < 2:
        return apis
    now = time.time()
    with _cobalt_latency_lock:
        lat = dict(_cobalt_host_latency)
        bad = dict(_cobalt_host_bad)
    order = {api: i for i, api in enumerate(apis)}

    def key(api: str):
        host = urllib.parse.urlsplit(api).hostname or api
        recently_bad = now - bad.get(host, 0) < 300
        return (1 if recently_bad else 0, lat.get(host, 5.0), order[api])

    return sorted(apis, key=key)


def _raise_if_job_aborted(path, exc=None) -> None:
    """Stop this download (no further fallbacks) if the watchdog aborted its job."""
    if isinstance(exc, jobstate.DownloadAborted) or jobstate.is_aborted_for_path(path):
        raise jobstate.DownloadAborted("download aborted: stalled with no progress")


_cobalt_alt_codec = True


def _cobalt_error_detail(exc) -> str:
    detail = getattr(exc, "cobalt_detail", "")
    return f" ({detail})" if detail else ""


def _cobalt_try_one(api: str, payload: dict, dest: Path, need_video: bool, allow_picker: bool) -> str:
    """یک تلاش کامل روی یک نمونه: درخواست API + دانلود فایل. عنوان را برمی‌گرداند یا خطا می‌دهد."""
    host = urllib.parse.urlsplit(api).hostname or api
    t0 = time.monotonic()
    try:
        data = _cobalt_request(api, payload)
    except Exception as exc:
        if isinstance(exc, urllib.error.HTTPError):
            try:
                body = json.loads(exc.read(4096).decode("utf-8", "replace"))
                codes = []
                def collect(x):
                    if isinstance(x, dict):
                        for k, v in x.items():
                            if k in ("code", "error") and isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", v):
                                codes.append(v)
                            else:
                                collect(v)
                    elif isinstance(x, list):
                        for v in x[:10]:
                            collect(v)
                collect(body)
                exc.cobalt_detail = ", ".join(dict.fromkeys(codes))[:200]
            except Exception:
                pass
        _raise_if_job_aborted(dest, exc)
        _cobalt_mark_failed(api, str(exc))
        raise
    status = data.get("status")
    media_url = None
    if status in {"tunnel", "redirect"} and data.get("url"):
        media_url = data["url"]
    elif status == "picker" and allow_picker:
        items = [i for i in data.get("picker") or [] if i.get("url") and i.get("type") in {"video", "gif"}]
        if items:
            media_url = items[0]["url"]
    if not media_url:
        _cobalt_mark_failed(api, f"status {status}")
        raise RuntimeError(f"cobalt status {status} {(data.get('error') or {}).get('code', '')}")
    try:
        _download_bridge_file(media_url, dest)
    except Exception as exc:
        _raise_if_job_aborted(dest, exc)
        dest.unlink(missing_ok=True)
        _cobalt_mark_failed(api, str(exc))
        raise
    if not _media_ok(dest, need_video=need_video):
        dest.unlink(missing_ok=True)
        _cobalt_mark_failed(api, "not playable")
        raise RuntimeError("bridge file is not playable")
    with _cobalt_latency_lock:
        _cobalt_host_latency[host] = time.monotonic() - t0
        _cobalt_host_bad.pop(host, None)
        _cobalt_host_cooldown_until.pop(host, None)
    return (data.get("filename") or "").rsplit(".", 1)[0]


def _remux_webm_to_mp4(path: Path) -> Path:
    """اگر فایل Cobalt در واقع WebM باشد (VP9 برای 1440p/2160p) بدون تبدیل به MP4 ریموکس می‌شود."""
    try:
        with path.open("rb") as f:
            head = f.read(4)
        if not head.startswith(bytes([0x1A, 0x45, 0xDF, 0xA3])):
            return path
        out = path.with_name(path.stem + "_mp4.mp4")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-c", "copy", "-movflags", "+faststart", str(out)],
            capture_output=True, text=True, check=True, timeout=300,
        )
        path.unlink(missing_ok=True)
        final = path.with_suffix(".mp4")
        out.replace(final)
        logger.info("Remuxed WebM bridge file to MP4: %s", final.name)
        return final
    except Exception as exc:
        logger.info("WebM remux skipped (%s): %s", type(exc).__name__, str(exc)[:120])
        return path


def _cobalt_fetch(url: str, output_dir: Path, mode: str, quality: str, rounds: Optional[int] = None) -> tuple[Path, str]:
    """mode: video | audio. خروجی: فایل خام دانلودشده از Cobalt و عنوان.
    چرخش سریع بین میزبان‌ها: در هر دور میزبان‌های سالم (خارج از cooldown) همزمان امتحان می‌شوند و
    اولین فایل معتبر برنده است. هر میزبان حداکثر ۲ بار در یک درخواست امتحان می‌شود؛ میزبانی که
    502/503/504/429/403/401/خطای احراز هویت/تایم‌اوت/فایل خالی بدهد بلافاصله کنار گذاشته می‌شود و
    برای چند دقیقه (cooldown) در درخواست‌های بعدی رد می‌شود تا روی یک میزبان مرده معطل نشویم."""
    q = quality if quality in {"144", "240", "360", "480", "720", "1080", "1440", "2160"} else "max"
    # H.264 یوتیوب فقط تا 1080p هست؛ برای 1440p/2160p از VP9 استفاده می‌شود (بعداً بدون تبدیل به mp4 ریموکس می‌شود)
    codec = "vp9" if q in {"1440", "2160"} else "h264"
    payload = {"url": url, "videoQuality": q, "youtubeVideoCodec": codec, "filenameStyle": "basic"}
    if mode == "audio":
        payload.update({"downloadMode": "audio", "audioFormat": "mp3"})
    ext = ".mp3" if mode == "audio" else ".mp4"
    ranked = _cobalt_ranked_apis()
    healthy = [a for a in ranked if not _cobalt_in_cooldown(a)]
    if ranked and not healthy:
        # همه‌ی میزبان‌ها در cooldown هستند. قبلاً Cobalt کلاً رد می‌شد و چون فقط یک نمونه تنظیم شده،
        # یک خطای گذرا (فایل خالی/۵۰۲) باعث می‌شد ۴ دقیقه همه‌ی درخواست‌های یوتیوب بدون Cobalt شکست بخورند.
        # حالا همان نمونه‌ها دوباره امتحان می‌شوند (خطاهای Cobalt معمولاً در چند ثانیه برمی‌گردند).
        logger.info("Cobalt: all %d instance(s) are in cooldown; retrying them anyway for %s.", len(ranked), url)
        healthy = list(ranked)
    if len(healthy) < len(ranked):
        skipped = [_cobalt_host(a) for a in ranked if a not in healthy]
        logger.info("Cobalt: skipping instance(s) in cooldown %s for %s.", ", ".join(skipped), url)
    cobalt_started = time.monotonic()
    errors: list = []
    attempts: dict = {}
    dropped: set = set()   # میزبان‌هایی که در همین درخواست کنار گذاشته شده‌اند
    quick_failure: dict = {}   # آخرین شکست هر میزبان سریع بود (زیر ۳۰ ثانیه)؟
    started_at: dict = {}
    empty_file = False
    max_passes = _COBALT_MAX_ATTEMPTS_PER_HOST if rounds is None else max(1, min(int(rounds), _COBALT_MAX_ATTEMPTS_PER_HOST))
    if rounds is not None and int(rounds) < _COBALT_MAX_ATTEMPTS_PER_HOST:
        max_passes = max(1, int(rounds))
    for rnd in range(max_passes):
        apis = [a for a in healthy if a not in dropped and attempts.get(a, 0) < _COBALT_MAX_ATTEMPTS_PER_HOST]
        if not apis:
            break
        group = apis[:max(_COBALT_RACE_WIDTH, 1)] if len(apis) <= _COBALT_RACE_WIDTH else apis[:_COBALT_RACE_WIDTH]
        # اگر میزبان‌های بیشتری از عرض مسابقه هست، بقیه در همین دور پشت سر هم؟ نه: همه را موازی امتحان می‌کنیم (سقف ۶)
        group = apis[:6]
        attempt_payload = payload
        if mode == "video" and empty_file and rnd >= 1 and is_youtube_url(payload.get("url") or "") and _cobalt_alt_codec:
            attempt_payload = dict(payload)
            if payload.get("youtubeVideoCodec") == "h264":
                attempt_payload["youtubeVideoCodec"] = "vp9" if rnd % 2 else "h264"
            else:
                attempt_payload["youtubeVideoCodec"] = "av1" if rnd % 2 else payload.get("youtubeVideoCodec")
            logger.info("Cobalt retry after empty file using %s at quality %s for %s.", attempt_payload["youtubeVideoCodec"], q, url)
        for a in group:
            attempts[a] = attempts.get(a, 0) + 1
        token = f"{int(time.time() * 1000) % 100000000}_{rnd}_{threading.get_ident() % 10000}"
        pool = ThreadPoolExecutor(max_workers=max(1, len(group)))
        futures = {}
        dests = {}
        for idx, api in enumerate(group):
            dest = output_dir / f"cobalt_{mode}_{q if mode == 'video' else 'audio'}_{token}_{idx}{ext}"
            dests[api] = dest
            started_at[api] = time.monotonic()
            futures[pool.submit(_cobalt_try_one, api, attempt_payload, dest, mode == "video", mode == "video")] = api
        winner = None
        try:
            for fut in as_completed(futures):
                api = futures[fut]
                host = _cobalt_host(api)
                try:
                    title = fut.result()
                    winner = (dests[api], title, host)
                    break
                except Exception as exc:
                    _raise_if_job_aborted(output_dir, exc)
                    detail = _cobalt_error_detail(exc)
                    if "bridge returned an empty file" in str(exc):
                        empty_file = True
                    errors.append(f"{host}: {str(exc)[:100]}")
                    logger.info("Cobalt %s attempt %d failed for %s: %s%s", host, attempts.get(api, 0), url, str(exc)[:150], detail)
                    dropped.add(api)  # خطای سخت یا فایل خالی: در همین درخواست دوباره روی همین میزبان نمی‌رویم
                    quick_failure[api] = (time.monotonic() - started_at.get(api, time.monotonic())) < _COBALT_QUICK_FAILURE_SECONDS
                    if getattr(exc, "code", None) == 429 or "429" in str(exc):
                        _note_cobalt_rate_limit()
                        logger.info("Cobalt %s returned HTTP 429; skipping it for the rest of this request for %s.", host, url)
                    else:
                        logger.info("Cobalt %s failed; rotating to the next instance (cooldown %ds) for %s.", host, int(_COBALT_HOST_COOLDOWN), url)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if winner:
            dest, title, host = winner
            final = output_dir / f"cobalt_{mode}_{q if mode == 'video' else 'audio'}{ext}"
            if final.exists() and final != dest:
                final.unlink(missing_ok=True)
            dest.replace(final)
            logger.info("YouTube bridge succeeded via Cobalt %s (%s, pass %d, raced %d) for %s.", host, mode, rnd + 1, len(group), url)
            if mode == "video":
                final = _remux_webm_to_mp4(final)
            return final, title
        # تلاش دوم فقط برای میزبان‌هایی که خطای گذرا داده‌اند — ولی بالا همه drop شدند.
        # برای فایل خالی گذرا یک بار دیگر امتحان می‌کنیم اگر هیچ میزبان دیگری نبود و خطا 429 نبود.
        transient = [a for a in group if a in dropped and attempts.get(a, 0) < _COBALT_MAX_ATTEMPTS_PER_HOST
                     and not any("429" in e for e in errors[-len(group):])]
        # تلاش‌های ۳ و ۴ فقط وقتی شکست قبلی سریع بوده (فایل خالی/5xx در چند ثانیه)؛
        # تایم‌اوت طولانی یا انتقال ناقص بزرگ چهار بار تکرار نمی‌شود.
        if rnd >= 1:
            transient = [a for a in transient if quick_failure.get(a, False)]
        if rnd >= 1 and is_youtube_url(url) and time.monotonic() - cobalt_started >= 25:
            logger.info("Cobalt has failed repeatedly for %s; moving to the next download source.", url)
            transient = []
        if transient and len(healthy) == 1 and max_passes > 1:
            for a in transient:
                dropped.discard(a)
            time.sleep(_COBALT_BACKOFF[0])
            continue
        break
    if ranked and all(a in dropped for a in healthy) and any("429" in e for e in errors):
        pass
    raise RuntimeError("cobalt bridge failed: " + "; ".join(errors[-3:]) if errors else "cobalt bridge failed: no instance available")


_COBALT_QUALITY_LADDER = ("max", "1080", "720", "480", "360")


def _cobalt_stepdown_qualities(quality: str) -> list:
    q = quality if quality in _COBALT_QUALITY_LADDER else "max"
    if q in {"max", "1080"}:
        return ["720", "480", "360"]
    idx = _COBALT_QUALITY_LADDER.index(q)
    return list(_COBALT_QUALITY_LADDER[idx + 1:])


def _cobalt_video_with_stepdown(url: str, output_dir: Path, quality: str) -> tuple[Path, str]:
    """دانلود ویدیو از Cobalt با کیفیت انتخابی کاربر؛ اگر فایل از سقف ۴۹ مگابایت
    تلگرام بزرگ‌تر بود، به‌جای فشرده‌سازی کند ffmpeg روی CPU ضعیف رندر، کیفیت را
    از طریق خود Cobalt پله‌پله پایین می‌آوریم (720 -> 480 -> 360) تا MP4 اصلی زیر
    ۴۹ مگابایت به دست بیاید. اگر حتی پایین‌ترین کیفیت هم بزرگ بود، کوچک‌ترین فایل
    برگردانده می‌شود تا هندلر در صورت نیاز با ffmpeg (ultrafast) فشرده کند."""
    path, title = _cobalt_fetch(url, output_dir, "video", quality)
    size = path.stat().st_size
    if size <= effective_max_bytes():
        return path, title
    logger.info("Cobalt video is %.1f MB (>%.0f MB limit) at quality %s for %s; stepping down quality via Cobalt.", size / 1048576, effective_max_bytes() / 1048576, quality, url)
    best_path, best_size = path, size
    for lower in _cobalt_stepdown_qualities(quality):
        try:
            cand, cand_title = _cobalt_fetch(url, output_dir, "video", lower)
        except Exception as exc:
            _raise_if_job_aborted(output_dir, exc)
            logger.info("Cobalt step-down to %s failed for %s: %s", lower, url, str(exc)[:150])
            continue
        cand_size = cand.stat().st_size
        logger.info("Cobalt step-down to %s gave %.1f MB for %s.", lower, cand_size / 1048576, url)
        if cand_size < best_size:
            if best_path != cand:
                best_path.unlink(missing_ok=True)
            best_path, best_size = cand, cand_size
            title = title or cand_title
        elif cand != best_path:
            cand.unlink(missing_ok=True)
        if best_size <= effective_max_bytes():
            logger.info("Cobalt step-down succeeded at %s (%.1f MB) for %s.", lower, best_size / 1048576, url)
            break
    return best_path, title


def _cobalt_only_video(url: str, output_dir: Path, quality: str) -> Optional[DownloadResult]:
    _clear_dir_files(output_dir)
    try:
        path, title = _cobalt_video_with_stepdown(url, output_dir, quality)
        return _single(path, title)
    except Exception as exc:
        _raise_if_job_aborted(output_dir, exc)
        logger.info("Cobalt video bridge failed for %s: %s", url, str(exc)[:200])
    return None


def _cobalt_only_audio(url: str, output_dir: Path, as_voice: bool) -> Optional[tuple[Path, str]]:
    _clear_dir_files(output_dir)
    try:
        src, title = _cobalt_fetch(url, output_dir, "audio", "best")
        if as_voice:
            return _convert_audio(src, output_dir, True), title
        if src.suffix.lower() != ".mp3":
            return _convert_audio(src, output_dir, False), title
        return src, title
    except Exception as exc:
        _raise_if_job_aborted(output_dir, exc)
        logger.info("Cobalt audio bridge failed for %s: %s", url, str(exc)[:200])
    return None


# ---------------------------------------------------------------------------
# لایه‌ی مستقل رایگان یوتیوب: Invidious (استریم‌های adaptive از طریق پراکسی local=true خود نمونه)
# تست زنده ۲۷ دسامبر ۲۰۲۶ روی https://youtu.be/zlwdwQhfTPk: ویدیوی 720p/1080p H.264 و صدای AAC کامل دانلود شد.
# ---------------------------------------------------------------------------
_INVIDIOUS_DEFAULTS = ("https://yt.chocolatemoo53.com", "https://yt.omada.cafe")
_INVIDIOUS_API_TIMEOUT = float(os.getenv("INVIDIOUS_API_TIMEOUT", "15"))
_INVIDIOUS_COOLDOWN = float(os.getenv("INVIDIOUS_COOLDOWN", "180"))
_invidious_bad_until: dict = {}
_YT_LAST_RESORT_TIMEOUT = float(os.getenv("YT_LAST_RESORT_TIMEOUT", "75"))


def _invidious_apis() -> list:
    raw = [u.strip().rstrip("/") for u in (os.getenv("INVIDIOUS_API_URLS") or "").split(",") if u.strip()]
    out = []
    for u in list(_INVIDIOUS_DEFAULTS) + raw:
        if u.startswith("http") and u not in out:
            out.append(u)
    return out


def _qualities_invidious_proxy_data(api: str, vid: str, proxy: str) -> dict:
    host = (urllib.parse.urlsplit(api).hostname or "").lower()
    return _lookup_json(f"{api}/api/v1/videos/{vid}?local=true", _INVIDIOUS_API_TIMEOUT, {host}, proxy=proxy)


def youtube_video_id(url: str) -> Optional[str]:
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    vid = None
    if host == "youtu.be" or host.endswith(".youtu.be"):
        vid = parts.path.strip("/").split("/")[0]
    else:
        qs = urllib.parse.parse_qs(parts.query)
        if qs.get("v"):
            vid = qs["v"][0]
        else:
            m = re.search(r"/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})", parts.path)
            if m:
                vid = m.group(1)
    if vid and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return vid
    return None


_inv_proxy_tls = threading.local()


def _invidious_get_json(api: str, vid: str) -> dict:
    proxy = getattr(_inv_proxy_tls, "proxy", None)
    if proxy:
        return _qualities_invidious_proxy_data(api, vid, proxy)
    req = urllib.request.Request(
        f"{api}/api/v1/videos/{vid}?local=true",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=_INVIDIOUS_API_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _requested_height_cap(quality: str) -> Optional[int]:
    """سقف ارتفاع برای کیفیت انتخابی؛ None یعنی کیفیت اصلی. 480 قدیمی -> 360، مگر برای یوتیوب."""
    q = _plain_quality(quality)
    if q == "360":
        return 360
    if q == "480":
        return 480
    if q.isdigit():
        return int(q)
    return None


_YT_QUALITY_CACHE: dict = {}
# مدت ویدیوهای یوتیوب (ثانیه) که هنگام جست‌وجوی کیفیت از متادیتا به دست آمده: vid -> (زمان، مدت)
_YT_DURATION_CACHE: dict = {}
_YT_DURATION_HINT = threading.local()   # vid در حال جست‌وجو در همین ترد


def _note_youtube_duration(vid, seconds) -> None:
    try:
        seconds = float(seconds or 0)
    except (TypeError, ValueError):
        return
    if not vid or seconds <= 0:
        return
    with _YT_LOOKUP_LOCK:
        if len(_YT_DURATION_CACHE) >= 500:
            _YT_DURATION_CACHE.clear()
        _YT_DURATION_CACHE[vid] = (time.time(), seconds)


def _hint_duration(seconds) -> None:
    vid = getattr(_YT_DURATION_HINT, "vid", None)
    if vid:
        _note_youtube_duration(vid, seconds)
_YT_QUALITY_CACHE_TTL = 1800.0
_YT_QUALITY_TIMEOUT = float(os.getenv("YT_QUALITY_TIMEOUT", "4"))
YT_DEFAULT_HEIGHTS = [240, 360, 480, 720, 1080]
_YT_LOOKUP_PIPED = ("https://api.piped.private.coffee", "https://pipedapi.kavin.rocks")


def _heights_from_invidious(data: dict) -> tuple[list, dict]:
    heights = set()
    sizes: dict = {}
    duration = 0
    try:
        duration = int(data.get("lengthSeconds") or 0)
    except (TypeError, ValueError):
        duration = 0
    _hint_duration(duration)
    streams = list(data.get("adaptiveFormats") or []) + list(data.get("formatStreams") or [])
    audio_br = 0
    for f in streams:
        if str(f.get("type") or "").startswith("audio/"):
            try:
                audio_br = max(audio_br, int(f.get("bitrate") or 0))
            except (TypeError, ValueError):
                pass
    for f in streams:
        h = _inv_height(f)
        if h <= 0:
            continue
        if not (str(f.get("type") or "").startswith("video/") or f.get("qualityLabel")):
            continue
        heights.add(h)
        try:
            br = int(f.get("bitrate") or 0)
        except (TypeError, ValueError):
            br = 0
        if br and duration:
            est = (br + audio_br) * duration / 8
            sizes[h] = min(sizes.get(h, est), est)
    return sorted(heights), sizes


def _qualities_from_watch_page(vid: str, timeout: float) -> list:
    """Available heights from the public YouTube watch page (used when Invidious returns 403 from the server)."""
    req = urllib.request.Request(
        f"https://www.youtube.com/watch?v={vid}&hl=en",
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
            "Cookie": "CONSENT=YES+1",
        },
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
        page = resp.read().decode("utf-8", "replace")
    m = re.search(r'"lengthSeconds"\s*:\s*"(\d+)"', page)
    if m:
        _hint_duration(m.group(1))
    heights = set()
    for label in re.findall(r'"qualityLabel"\s*:\s*"(\d+)p', page):
        heights.add(int(label))
    return sorted(heights)


class _LookupRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_lookup_url(newurl, allowed=None)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_lookup_url(url: str, allowed=()) -> None:
    from app.security import is_public_http_url
    parts = urllib.parse.urlsplit(url or "")
    if parts.scheme != "https" or not is_public_http_url(url):
        raise ValueError("unsafe quality lookup URL")
    if allowed is not None:
        host = (parts.hostname or "").lower()
        if host not in allowed:
            raise ValueError("quality lookup host is not allowed")


def _lookup_json(url: str, timeout: float, allowed, body: Optional[dict] = None, headers: Optional[dict] = None, proxy: Optional[str] = None) -> dict:
    _check_lookup_url(url, allowed)
    h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    if headers:
        h.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    proxies = {}
    if proxy:
        if not proxy.startswith("http://") and not proxy.startswith("https://"):
            raise ValueError("unsupported quality lookup proxy")
        p = urllib.parse.urlsplit(proxy)
        if not p.hostname:
            raise ValueError("invalid quality lookup proxy")
        proxies = {"http": proxy, "https": proxy}
    req = urllib.request.Request(url, data=data, headers=h)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _LookupRedirect())
    with opener.open(req, timeout=timeout) as resp:
        result = json.loads(resp.read(8 * 1024 * 1024).decode("utf-8", "replace"))
    if not isinstance(result, dict):
        raise RuntimeError("unexpected quality metadata")
    return result


def _qualities_from_innertube(vid: str, client: str, host: str = "www.youtube.com", timeout: float = 8, proxy: Optional[str] = None) -> tuple[list, dict]:
    """YouTube player metadata only (no media is downloaded)."""
    from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
    cfg = INNERTUBE_CLIENTS[client]
    context = json.loads(json.dumps(cfg["INNERTUBE_CONTEXT"]))
    cl = context.get("client") or {}
    headers = {"User-Agent": cl.get("userAgent") or "Mozilla/5.0"}
    if cfg.get("INNERTUBE_CONTEXT_CLIENT_NAME") is not None:
        headers["X-YouTube-Client-Name"] = str(cfg["INNERTUBE_CONTEXT_CLIENT_NAME"])
    if cl.get("clientVersion"):
        headers["X-YouTube-Client-Version"] = str(cl["clientVersion"])
    data = _lookup_json(
        f"https://{host}/youtubei/v1/player?prettyPrint=false", timeout,
        {"www.youtube.com", "youtubei.googleapis.com"},
        body={"context": context, "videoId": vid, "contentCheckOk": True, "racyCheckOk": True},
        headers=headers, proxy=proxy,
    )
    sd = data.get("streamingData") or {}
    formats = []
    for f in list(sd.get("adaptiveFormats") or []) + list(sd.get("formats") or []):
        if isinstance(f, dict) and not f.get("drmFamilies") and not f.get("drmTrackType"):
            formats.append({**f, "type": f.get("mimeType") or ""})
    details = data.get("videoDetails") or {}
    heights, sizes = _heights_from_invidious({"adaptiveFormats": formats, "lengthSeconds": details.get("lengthSeconds")})
    if not heights:
        status = (data.get("playabilityStatus") or {}).get("status") or "unknown"
        raise RuntimeError(f"no video formats (playability {status})")
    return heights, sizes


def _qualities_from_invidious(api: str, vid: str, timeout: float = 12, proxy: Optional[str] = None) -> tuple[list, dict]:
    host = (urllib.parse.urlsplit(api).hostname or "").lower()
    known = {(urllib.parse.urlsplit(a).hostname or "").lower() for a in _invidious_apis()}
    data = _lookup_json(f"{api}/api/v1/videos/{vid}?local=true", timeout, known & {host}, proxy=proxy)
    return _heights_from_invidious(data)


def _qualities_from_piped(api: str, vid: str, timeout: float = 8) -> tuple[list, dict]:
    host = (urllib.parse.urlsplit(api).hostname or "").lower()
    known = {(urllib.parse.urlsplit(a).hostname or "").lower() for a in _YT_LOOKUP_PIPED}
    data = _lookup_json(f"{api}/streams/{vid}", timeout, known & {host})
    _hint_duration(data.get("duration"))
    heights = set()
    for f in data.get("videoStreams") or []:
        if not isinstance(f, dict):
            continue
        m = re.match(r"(\d+)p", str(f.get("quality") or ""))
        if m and int(m.group(1)) > 0:
            heights.add(int(m.group(1)))
    return sorted(heights), {}


def _qualities_from_ytdlp(vid: str, client: str = "default") -> tuple[list, dict]:
    """Metadata through the bot's existing yt-dlp, global cookies and PO Token provider."""
    import shutil
    import tempfile
    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
        "socket_timeout": 5, "retries": 0, "extractor_retries": 0,
        "ignore_no_formats_error": True,
    }
    with tempfile.TemporaryDirectory(prefix="ytq_") as tmp:
        _apply_common_opts(opts, None)
        # Use a private copy so a metadata lookup cannot rewrite the shared cookie file.
        if opts.get("cookiefile"):
            src = opts["cookiefile"]
            dst = os.path.join(tmp, "cookies.txt")
            shutil.copyfile(src, dst)
            opts["cookiefile"] = dst
        if client != "default":
            opts = _yt_cookie_client_opts(opts, client)
        opts = _with_pot_logger(opts)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False)
    _hint_duration((info or {}).get("duration"))
    heights = set()
    for f in (info or {}).get("formats") or []:
        if not isinstance(f, dict) or f.get("has_drm") or f.get("vcodec") in (None, "none"):
            continue
        m = re.match(r"(\d+)p", str(f.get("format_note") or ""))
        h = int(m.group(1)) if m else _fmt_short_side(f)
        if h and h > 0:
            heights.add(int(h))
    return sorted(heights), {}


def _qualities_via_proxy(vid: str) -> tuple[list, dict]:
    """Last lookup resort: existing configured or free proxies, never with cookies."""
    proxies = list(_configured_proxies())
    if not proxies:
        proxies = _candidate_free_proxies()
    proxies = [p for p in proxies if p.startswith(("http://", "https://"))][:6]
    for proxy in proxies:
        for fn in (
            lambda: _qualities_from_innertube(vid, "android", "www.youtube.com", timeout=3, proxy=proxy),
            lambda: _qualities_from_invidious(_INVIDIOUS_DEFAULTS[0], vid, timeout=3, proxy=proxy),
        ):
            try:
                heights, sizes = fn()
                if heights:
                    return heights, sizes
            except Exception:
                continue
    return [], {}


def _youtube_lookup_tiers(vid: str) -> list:
    inv = [
        (f"invidious", f"Invidious {urllib.parse.urlsplit(api).hostname or api}",
         (lambda api=api: _qualities_from_invidious(api, vid)))
        for api in _invidious_apis()
    ]
    first = [
        ("innertube", "YouTube player android", lambda: _qualities_from_innertube(vid, "android")),
        ("innertube", "YouTube player ios", lambda: _qualities_from_innertube(vid, "ios")),
    ] + inv
    second = [
        ("ytdlp", "yt-dlp default (cookies/PO Token)", lambda: _qualities_from_ytdlp(vid)),
        ("innertube", "YouTube player android api", lambda: _qualities_from_innertube(vid, "android", "youtubei.googleapis.com")),
        ("innertube", "YouTube player ios api", lambda: _qualities_from_innertube(vid, "ios", "youtubei.googleapis.com")),
        ("watch", "watch page", lambda: (_qualities_from_watch_page(vid, 4), {})),
    ]
    for api in _YT_LOOKUP_PIPED:
        second.append(("piped", f"Piped {urllib.parse.urlsplit(api).hostname}", (lambda api=api: _qualities_from_piped(api, vid))))
    third = [
        ("ytdlp", "yt-dlp mweb (cookies/PO Token)", lambda: _qualities_from_ytdlp(vid, "mweb")),
        ("proxy", "proxy", lambda: _qualities_via_proxy(vid)),
    ]
    return [first, second, third]


_YT_LOOKUP_LOCK = threading.Lock()
_YT_LOOKUP_RUNNING: dict = {}


def _start_youtube_lookup(vid: str):
    """Start (or join) one lookup; successful late results are cached for the next menu."""
    with _YT_LOOKUP_LOCK:
        state = _YT_LOOKUP_RUNNING.get(vid)
        if state is not None:
            return state
        state = {"done": threading.Event(), "result": None}
        if len(_YT_LOOKUP_RUNNING) >= 12:
            return None
        _YT_LOOKUP_RUNNING[vid] = state

    def coordinate():
        import queue
        results = queue.Queue()
        started = time.monotonic()
        active = 0
        tier = 0
        tiers = []
        next_tier_at = [0.0, 0.6, 2.0]

        def run(source, label, fn):
            _YT_DURATION_HINT.vid = vid
            try:
                heights, sizes = fn()
                results.put((source, label, heights, sizes, None))
            except Exception as exc:
                results.put((source, label, [], {}, exc))

        try:
            tiers = _youtube_lookup_tiers(vid)
            while time.monotonic() - started < 15.0:
                elapsed = time.monotonic() - started
                while tier < len(tiers) and (elapsed >= next_tier_at[tier] or active == 0):
                    for source, label, fn in tiers[tier]:
                        active += 1
                        threading.Thread(target=run, args=(source, label, fn), daemon=True).start()
                    tier += 1
                if active == 0 and tier >= len(tiers):
                    break
                wait = 0.5
                if tier < len(tiers):
                    wait = max(0.01, min(wait, next_tier_at[tier] - (time.monotonic() - started)))
                try:
                    source, label, heights, sizes, exc = results.get(timeout=wait)
                except queue.Empty:
                    continue
                active -= 1
                if exc is not None:
                    from app.security import scrub_text
                    logger.info("YouTube quality lookup via %s failed for %s: %s", label, vid, scrub_text(str(exc))[:120])
                elif heights:
                    heights = sorted({int(h) for h in heights if int(h) > 0})
                    if heights:
                        with _YT_LOOKUP_LOCK:
                            now = time.time()
                            if len(_YT_QUALITY_CACHE) >= 500:
                                for k in [k for k, v in _YT_QUALITY_CACHE.items() if now - v[0] >= _YT_QUALITY_CACHE_TTL]:
                                    _YT_QUALITY_CACHE.pop(k, None)
                                if len(_YT_QUALITY_CACHE) >= 500:
                                    _YT_QUALITY_CACHE.pop(next(iter(_YT_QUALITY_CACHE)), None)
                            _YT_QUALITY_CACHE[vid] = (now, list(heights), dict(sizes))
                        state["result"] = {"heights": list(heights), "sizes": dict(sizes), "source": source}
                        logger.info("YouTube qualities for %s via %s: %s", vid, label, heights)
                        break
        except Exception as exc:
            logger.info("YouTube quality lookup error for %s: %s", vid, type(exc).__name__)
        finally:
            with _YT_LOOKUP_LOCK:
                _YT_LOOKUP_RUNNING.pop(vid, None)
            state["done"].set()

    threading.Thread(target=coordinate, daemon=True).start()
    return state


def preload_youtube_qualities(url: str) -> None:
    """Begin looking up qualities while the user is choosing video or audio."""
    try:
        if not is_youtube_url(url) or not is_supported_platform_url(url):
            return
        vid = youtube_video_id(url)
        if not vid:
            return
        cached = _YT_QUALITY_CACHE.get(vid)
        if cached and time.time() - cached[0] < _YT_QUALITY_CACHE_TTL:
            return
        _start_youtube_lookup(vid)
    except Exception as exc:
        logger.info("YouTube quality preload failed: %s", type(exc).__name__)


def youtube_available_qualities(url: str, timeout: Optional[float] = None) -> dict:
    """Actual YouTube resolutions from several free metadata sources.

    Returns the standard list (144 through 1080) if no source responds in time.
    1440 and 2160 are returned only when a source confirmed them.
    """
    timeout = _YT_QUALITY_TIMEOUT if timeout is None else timeout
    vid = youtube_video_id(url)
    if not vid:
        return {"heights": list(YT_DEFAULT_HEIGHTS), "sizes": {}, "source": "default"}
    with _YT_LOOKUP_LOCK:
        cached = _YT_QUALITY_CACHE.get(vid)
    if cached and time.time() - cached[0] < _YT_QUALITY_CACHE_TTL:
        return {"heights": list(cached[1]), "sizes": dict(cached[2]), "source": "cache"}
    state = _start_youtube_lookup(vid)
    if state is not None:
        state["done"].wait(max(0.5, timeout))
        if state["result"]:
            res = state["result"]
            return {"heights": list(res["heights"]), "sizes": dict(res["sizes"]), "source": res["source"]}
    logger.info("YouTube quality lookup unavailable for %s; using default menu.", vid)
    return {"heights": list(YT_DEFAULT_HEIGHTS), "sizes": {}, "source": "default"}


def start_youtube_quality_check() -> None:
    """One read-only startup check on Render: record which lookup sources work from the server."""
    if not os.getenv("RENDER"):
        return
    vid = "VEQAq3W89dE"

    def check(label, fn):
        t0 = time.monotonic()
        try:
            heights, _ = fn()
            logger.info("YouTube startup quality check %s: %s %s (%.2fs)", label, "OK" if heights else "empty", heights, time.monotonic() - t0)
        except Exception as exc:
            from app.security import scrub_text
            logger.info("YouTube startup quality check %s: failed: %s", label, scrub_text(str(exc))[:120])

    def run():
        try:
            info = youtube_available_qualities(f"https://youtu.be/{vid}")
            logger.info("YouTube startup quality menu for %s: source=%s heights=%s", vid, info["source"], info["heights"])
            for tier in _youtube_lookup_tiers(vid)[:2]:
                for source, label, fn in tier:
                    threading.Thread(target=check, args=(label, fn), daemon=True).start()
        except Exception as exc:
            logger.info("YouTube startup quality check failed: %s", type(exc).__name__)

    threading.Thread(target=run, daemon=True).start()


def is_supported_platform_url(url: str) -> bool:
    """فقط پلتفرم‌های پشتیبانی‌شده: اینستاگرام، تیک‌تاک، یوتیوب، تردز، ایکس، ساندکلود، اسپاتیفای، فیسبوک، پینترست."""
    from app.fb_pinterest import is_facebook_url, is_pinterest_url
    checks = (is_instagram_url, is_tiktok_url, is_youtube_url, is_threads_url, is_twitter_url,
              is_soundcloud_url, is_spotify_url, is_facebook_url, is_pinterest_url)
    raw = (url or "").strip()
    if raw.lower().startswith("spotify:"):
        return bool(is_spotify_url(raw))
    from app.security import is_public_http_url
    if not is_public_http_url(raw):
        return False
    for fn in checks:
        try:
            if fn(raw):
                return True
        except Exception:
            continue
    return False


def _inv_height(fmt: dict) -> int:
    label = str(fmt.get("qualityLabel") or fmt.get("resolution") or "")
    m = re.match(r"(\d+)p", label)
    return int(m.group(1)) if m else 0


def _inv_video_candidates(data: dict, quality: str) -> list:
    """استریم‌های ویدیویی H.264 (mp4) به ترتیب ترجیح: اول کیفیت‌های <= سقف انتخابی از بالا به پایین،
    بعد کیفیت‌های بالاتر از سقف (اگر پایین‌تری نبود)."""
    vids = [f for f in data.get("adaptiveFormats") or []
            if str(f.get("type") or "").startswith("video/mp4") and "avc1" in str(f.get("type") or "") and f.get("url")]
    all_vids = [f for f in data.get("adaptiveFormats") or []
                if str(f.get("type") or "").startswith("video/") and f.get("url")]
    if not vids:
        vids = all_vids
    cap = _requested_height_cap(quality) or 1080
    if _yt_quality_tls_active():
        best_h264 = max([_inv_height(f) for f in vids if 0 < _inv_height(f) <= cap] or [0])
        best_any = max([_inv_height(f) for f in all_vids if 0 < _inv_height(f) <= cap] or [0])
        if best_any > best_h264:
            # Higher available resolution exists only as VP9/AV1; prefer it over a lower H.264 one.
            vids = sorted([f for f in all_vids if _inv_height(f) == best_any],
                          key=lambda f: 0 if "vp9" in str(f.get("type") or "") or "vp09" in str(f.get("type") or "") else 1) + vids
    # مثل Cobalt فقط تا 360p پایین می‌رویم (240p/144p کیفیت قابل قبولی ندارند)
    under = sorted([f for f in vids if 360 <= _inv_height(f) <= cap], key=_inv_height, reverse=True)
    if not under:
        under = sorted([f for f in vids if _inv_height(f) <= cap], key=_inv_height, reverse=True)
    over = sorted([f for f in vids if _inv_height(f) > cap], key=_inv_height)
    # کیفیت‌های تکراری (مثلاً چند کدک با یک ارتفاع) را یکی نگه می‌داریم
    out, seen = [], set()
    # فقط کیفیت‌های زیر سقف انتخابی؛ کیفیت بالاتر فقط وقتی هیچ گزینه‌ی پایین‌تری نیست
    for f in (under if under else over):
        h = _inv_height(f)
        if h in seen:
            continue
        seen.add(h)
        out.append(f)
    return out


def _inv_audio_candidates(data: dict) -> list:
    auds = [f for f in data.get("adaptiveFormats") or [] if str(f.get("type") or "").startswith("audio/") and f.get("url")]
    def score(f):
        mp4 = 1 if str(f.get("type") or "").startswith("audio/mp4") else 0
        try:
            br = int(f.get("bitrate") or 0)
        except (TypeError, ValueError):
            br = 0
        return (mp4, br)
    return sorted(auds, key=score, reverse=True)


def _inv_download(media_url: str, dest: Path) -> Path:
    proxy = getattr(_inv_proxy_tls, "proxy", None)
    if proxy:
        return _download_bridge_file(media_url, dest, timeout=30, proxy=proxy)
    return _download_bridge_file(media_url, dest, timeout=_COBALT_FILE_TIMEOUT)


def _invidious_video(url: str, output_dir: Path, quality: str) -> Optional[DownloadResult]:
    vid = youtube_video_id(url)
    if not vid:
        return None
    for api in _invidious_apis():
        host = urllib.parse.urlsplit(api).hostname or api
        if not getattr(_inv_proxy_tls, "proxy", None) and time.time() < _invidious_bad_until.get(host, 0):
            logger.info("Invidious %s is in cooldown; skipping for %s.", host, url)
            continue
        try:
            data = _invidious_get_json(api, vid)
            title = (data.get("title") or "").strip()
            vcands = _inv_video_candidates(data, quality)
            acands = _inv_audio_candidates(data)
            progressive = [f for f in data.get("formatStreams") or [] if f.get("url")]
            if not vcands and not progressive:
                raise RuntimeError("no video streams")
            _clear_dir_files(output_dir)
            audio_path = None
            if vcands and acands:
                audio_path = output_dir / "invidious_audio.m4a"
                _inv_download(acands[0]["url"], audio_path)
            limit = effective_max_bytes()
            chosen = None
            first_ok = None  # بالاترین کیفیت درخواستی؛ اگر هیچ پله‌ای زیر سقف نبود همین برگردانده می‌شود
            ladder = vcands if audio_path else []
            for idx, vf in enumerate(ladder[:4]):
                vpath = output_dir / f"invidious_v{idx}.mp4"
                try:
                    _inv_download(vf["url"], vpath)
                except Exception as dl_exc:
                    _raise_if_job_aborted(output_dir, dl_exc)
                    vpath.unlink(missing_ok=True)
                    if first_ok is not None:
                        logger.info("Invidious %s step %sp failed (%s); keeping the requested quality for %s.", host, _inv_height(vf), str(dl_exc)[:100], url)
                        break
                    if idx + 1 < len(ladder[:4]) and not isinstance(dl_exc, TimeoutError):
                        logger.info("Invidious %s step %sp failed (%s); trying a lower quality for %s.", host, _inv_height(vf), str(dl_exc)[:100], url)
                        continue
                    raise
                out = output_dir / f"invidious_{_inv_height(vf)}p.mp4"
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-i", str(vpath), "-i", str(audio_path),
                     "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(out)],
                    capture_output=True, text=True, check=True, timeout=600,
                )
                vpath.unlink(missing_ok=True)
                if not _media_ok(out, need_video=True):
                    out.unlink(missing_ok=True)
                    continue
                size = out.stat().st_size
                if first_ok is None:
                    first_ok = out
                elif size <= limit:
                    first_ok.unlink(missing_ok=True)
                else:
                    out.unlink(missing_ok=True)
                if size <= limit:
                    chosen = out
                    break
                logger.info("Invidious %s gave %.1f MB at %sp (>%.0f MB) for %s; stepping down.", host, size / 1048576, _inv_height(vf), limit / 1048576, url)
            if chosen is None and progressive:
                # فرمت ترکیبی قدیمی (معمولاً 360p) اگر استریم جدا نبود
                pf = progressive[0]
                cap = _requested_height_cap(quality)
                if cap and _yt_quality_tls_active():
                    lower = [f for f in progressive if 0 < _inv_height(f) <= cap]
                    if lower:
                        pf = max(lower, key=_inv_height)
                out = output_dir / "invidious_prog.mp4"
                _inv_download(pf["url"], out)
                if _media_ok(out, need_video=True):
                    chosen = out
            if chosen is None and first_ok is not None:
                chosen = first_ok  # کیفیت درخواستی حفظ می‌شود؛ هندلر در صورت نیاز فشرده می‌کند
            if chosen is None:
                raise RuntimeError("no playable video produced")
            for p in output_dir.iterdir():
                if p.is_file() and p != chosen:
                    p.unlink(missing_ok=True)
            final = output_dir / "invidious_video.mp4"
            if chosen != final:
                chosen.replace(final)
            logger.info("YouTube fallback succeeded via Invidious %s (video, %.1f MB) for %s.", host, final.stat().st_size / 1048576, url)
            return _single(final, title)
        except Exception as exc:
            _raise_if_job_aborted(output_dir, exc)
            _invidious_bad_until[host] = time.time() + _INVIDIOUS_COOLDOWN
            logger.info("Invidious %s video fallback failed for %s: %s", host, url, str(exc)[:160])
            _clear_dir_files(output_dir)
    return None


def _invidious_audio(url: str, output_dir: Path, as_voice: bool) -> Optional[tuple[Path, str]]:
    vid = youtube_video_id(url)
    if not vid:
        return None
    for api in _invidious_apis():
        host = urllib.parse.urlsplit(api).hostname or api
        if not getattr(_inv_proxy_tls, "proxy", None) and time.time() < _invidious_bad_until.get(host, 0):
            logger.info("Invidious %s is in cooldown; skipping (audio) for %s.", host, url)
            continue
        try:
            data = _invidious_get_json(api, vid)
            title = (data.get("title") or "").strip()
            acands = _inv_audio_candidates(data)
            if not acands:
                acands = [f for f in data.get("formatStreams") or [] if f.get("url")]
            if not acands:
                raise RuntimeError("no audio streams")
            _clear_dir_files(output_dir)
            src = output_dir / "invidious_audio_src.bin"
            _inv_download(acands[0]["url"], src)
            if not _media_ok(src, need_video=False):
                raise RuntimeError("audio stream is not playable")
            out = _convert_audio(src, output_dir, as_voice)
            src.unlink(missing_ok=True)
            logger.info("YouTube fallback succeeded via Invidious %s (audio%s) for %s.", host, ", voice" if as_voice else ", mp3", url)
            return out, title
        except Exception as exc:
            _raise_if_job_aborted(output_dir, exc)
            _invidious_bad_until[host] = time.time() + _INVIDIOUS_COOLDOWN
            logger.info("Invidious %s audio fallback failed for %s: %s", host, url, str(exc)[:160])
            _clear_dir_files(output_dir)
    return None


def _run_with_deadline(fn, deadline_s: float):
    """اجرای fn در یک ترد جدا با سقف زمانی؛ اگر طول کشید None برمی‌گرداند (ترد در پس‌زمینه تمام می‌شود)."""
    box: dict = {}
    def runner():
        try:
            box["r"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["e"] = exc
    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(deadline_s)
    if t.is_alive():
        raise TimeoutError(f"direct yt-dlp last resort exceeded {int(deadline_s)}s")
    if "e" in box:
        raise box["e"]
    return box.get("r")


def _invidious_video_via_proxies(url: str, output_dir: Path, quality: str, proxies: list) -> Optional[DownloadResult]:
    """Try Invidious through a cookie-free proxy when direct access from the server is refused."""
    vid = youtube_video_id(url)
    if not vid:
        return None
    attempts = 0
    deadline = time.monotonic() + 12
    for proxy in proxies:
        if attempts >= 3 or time.monotonic() > deadline:
            break
        if not proxy.startswith(("http://", "https://")):
            continue
        attempts += 1
        reachable = None
        for api in _invidious_apis()[:2]:
            try:
                _qualities_invidious_proxy_probe(api, vid, proxy)
                reachable = api
                break
            except Exception as exc:
                logger.info("Invidious %s via proxy %s unavailable for %s: %s", urllib.parse.urlsplit(api).hostname, _proxy_label(proxy), url, type(exc).__name__)
            if time.monotonic() > deadline:
                break
        if not reachable:
            continue
        _inv_proxy_tls.proxy = proxy
        try:
            _clear_dir_files(output_dir)
            result = _invidious_video(url, output_dir, quality)
            if result:
                _remember_proxy(proxy, True)
                logger.info("YouTube fallback succeeded via Invidious through proxy %s for %s.", _proxy_label(proxy), url)
                return result
        finally:
            _inv_proxy_tls.proxy = None
        # Avoid downloading the same large file repeatedly through different bad proxies.
        break
    return None


def _qualities_invidious_proxy_probe(api: str, vid: str, proxy: str) -> None:
    heights, _ = _qualities_from_invidious(api, vid, timeout=4, proxy=proxy)
    if not heights:
        raise RuntimeError("no video formats")


def _youtube_offip_video(url: str, output_dir: Path, quality: str, ydl_opts: dict, attempt) -> Optional[DownloadResult]:
    if _yt_skip_direct():
        # مسیر مستقیم بلاک است: اول Cobalt (سریع)، بعد پروکسی‌ها
        fast = _cobalt_only_video(url, output_dir, quality)
        if fast:
            return fast
    for proxy in _configured_proxies():
        for client in _YT_OFFIP_CLIENTS:
            _clear_dir_files(output_dir)
            try:
                result = attempt(_offip_opts(ydl_opts, proxy, client))
                logger.info("YouTube off-IP fallback succeeded via configured proxy %s (%s) for %s.", _proxy_label(proxy), client, url)
                return result
            except Exception as exc:
                _raise_if_job_aborted(output_dir, exc)
                logger.info("Configured proxy %s (%s) failed for %s: %s", _proxy_label(proxy), client, url, str(exc)[:150])
    if not _yt_skip_direct():
        cobalt = _cobalt_only_video(url, output_dir, quality)
        if cobalt:
            return cobalt
    inv = _invidious_video(url, output_dir, quality)
    if inv:
        return inv
    tries = 0
    stage_deadline = time.time() + _FREE_PROXY_STAGE_BUDGET
    free_proxies = _candidate_free_proxies()
    for proxy in free_proxies:
        if tries >= _PROXY_YTDLP_TRIES or time.time() > stage_deadline:
            break
        tries += 1
        _clear_dir_files(output_dir)
        try:
            result = attempt(_offip_opts(ydl_opts, proxy, "ios_producer"))
            _remember_proxy(proxy, True)
            logger.info("YouTube off-IP fallback succeeded via free proxy %s for %s.", _proxy_label(proxy), url)
            return result
        except Exception as exc:
            _raise_if_job_aborted(output_dir, exc)
            _remember_proxy(proxy, False)
            logger.info("Free proxy %s failed for %s: %s", _proxy_label(proxy), url, str(exc)[:150])
    if free_proxies:
        proxied = _invidious_video_via_proxies(url, output_dir, quality, free_proxies)
        if proxied:
            return proxied
    _clear_dir_files(output_dir)
    return None


def _youtube_offip_audio(url: str, output_dir: Path, as_voice: bool, base_opts: dict, target_ext: str) -> Optional[tuple[Path, str]]:
    if _yt_skip_direct():
        fast = _cobalt_only_audio(url, output_dir, as_voice)
        if fast:
            return fast

    def run(proxy: str, client: str) -> tuple[Path, str]:
        with yt_dlp.YoutubeDL(_with_pot_logger(_offip_opts(base_opts, proxy, client))) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), info["entries"][0])
            return _find_downloaded_file(info, ydl, output_dir, preferred_ext=target_ext), (info.get("title") or "").strip()

    for proxy in _configured_proxies():
        for client in _YT_OFFIP_CLIENTS:
            _clear_dir_files(output_dir)
            try:
                path, title = run(proxy, client)
                logger.info("YouTube off-IP fallback succeeded via configured proxy %s (%s, audio) for %s.", _proxy_label(proxy), client, url)
                return path, title
            except Exception as exc:
                _raise_if_job_aborted(output_dir, exc)
                logger.info("Configured proxy %s (%s, audio) failed for %s: %s", _proxy_label(proxy), client, url, str(exc)[:150])
    if not _yt_skip_direct():
        cobalt = _cobalt_only_audio(url, output_dir, as_voice)
        if cobalt:
            return cobalt
    inv = _invidious_audio(url, output_dir, as_voice)
    if inv:
        return inv
    tries = 0
    stage_deadline = time.time() + _FREE_PROXY_STAGE_BUDGET
    for proxy in _candidate_free_proxies():
        if tries >= _PROXY_YTDLP_TRIES or time.time() > stage_deadline:
            break
        tries += 1
        _clear_dir_files(output_dir)
        try:
            path, title = run(proxy, "ios_producer")
            _remember_proxy(proxy, True)
            logger.info("YouTube off-IP fallback succeeded via free proxy %s (audio) for %s.", _proxy_label(proxy), url)
            return path, title
        except Exception as exc:
            _raise_if_job_aborted(output_dir, exc)
            _remember_proxy(proxy, False)
            logger.info("Free proxy %s failed for %s: %s", _proxy_label(proxy), url, str(exc)[:150])
    _clear_dir_files(output_dir)
    return None


class _PotLogForwarder:
    """پیام‌های yt-dlp درباره‌ی ساخت PO Token را در لاگ INFO ربات ثبت می‌کند (بدون هیچ مقدار حساس)."""

    def debug(self, msg):
        self._forward(msg)

    def info(self, msg):
        self._forward(msg)

    def warning(self, msg, only_once=False):
        self._forward(msg)

    def error(self, msg, *args, **kwargs):
        pass

    @staticmethod
    def _forward(msg) -> None:
        try:
            text = str(msg)
            if "PO Token" in text and ("Generating" in text or "Retrieved" in text):
                logger.info("yt-dlp %s", text.strip()[:200])
        except Exception:
            pass


def _with_pot_logger(opts: dict) -> dict:
    if "logger" not in opts:
        opts["logger"] = _PotLogForwarder()
    return opts



# ---------------------------------------------------------------------------
# X / Twitter
# ---------------------------------------------------------------------------
# لینک‌هایی مثل https://x.com/<user>/status/<id>/video/1?s=46 باعث خطای
# «Video #1 is unavailable» در yt-dlp می‌شوند. قبل از دانلود، پسوند /video/N یا
# /photo/N و پارامترهای ردیابی حذف می‌شوند. اگر yt-dlp باز هم شکست خورد،
# api.fxtwitter.com و api.vxtwitter.com (بالاترین بیت‌ریت MP4 یا عکس‌ها) و در آخر
# Cobalt امتحان می‌شوند.

_TWITTER_HOSTS = {
    "x.com", "www.x.com", "mobile.x.com", "m.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com",
    "fxtwitter.com", "www.fxtwitter.com", "fixupx.com", "vxtwitter.com", "www.vxtwitter.com", "fixvx.com",
}
_TWITTER_STATUS_RE = re.compile(r"/(?:i(?:/web)?/)?(?:([^/]+)/)?status(?:es)?/(\d+)", re.IGNORECASE)


def is_twitter_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    return host in _TWITTER_HOSTS


def _twitter_status_parts(url: str) -> tuple:
    try:
        path = urllib.parse.urlsplit(url or "").path or ""
    except ValueError:
        return "", ""
    m = _TWITTER_STATUS_RE.search(path)
    if not m:
        return "", ""
    user = m.group(1) or "i"
    if user.lower() in {"i", "web"}:
        user = "i"
    return user, m.group(2)


def normalize_twitter_url(url: str) -> str:
    """حذف /video/N یا /photo/N انتهایی و پارامترهای ردیابی (?s=46 و ...) از لینک توییت."""
    if not is_twitter_url(url):
        return url
    user, status_id = _twitter_status_parts(url)
    if not status_id:
        return url
    return f"https://x.com/{user}/status/{status_id}"


def _http_get_json(url: str, timeout: float = 12) -> Optional[dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "RadoSaveBot/1.0", "Accept": "application/json"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            return None
    except Exception:
        return None


def _download_direct_media(media_url: str, dest: Path, timeout: float = 90) -> Path:
    req = urllib.request.Request(media_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp, dest.open("wb") as f:
        total = 0
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > effective_source_max_bytes():
                raise RuntimeError("media exceeds max source size")
            f.write(chunk)
    if not dest.is_file() or dest.stat().st_size < 512:
        raise RuntimeError("empty media file")
    return dest


def _fxtwitter_media(user: str, status_id: str) -> tuple:
    """برمی‌گرداند: (لیست (kind, url), عنوان)."""
    data = _http_get_json(f"https://api.fxtwitter.com/{user}/status/{status_id}")
    tweet = (data or {}).get("tweet") or {}
    media = tweet.get("media") or {}
    out = []
    for item in media.get("all") or []:
        kind = item.get("type")
        if kind in {"video", "gif"}:
            best, best_br = None, -1
            for v in item.get("variants") or []:
                if (v.get("content_type") or "") == "video/mp4" and v.get("url"):
                    br = int(v.get("bitrate") or 0)
                    if br > best_br:
                        best, best_br = v["url"], br
            best = best or item.get("url")
            if best:
                out.append(("video", best))
        elif kind == "photo" and item.get("url"):
            out.append(("photo", item["url"]))
    if not out:
        for v in media.get("videos") or []:
            if v.get("url"):
                out.append(("video", v["url"]))
        for ph in media.get("photos") or []:
            if ph.get("url"):
                out.append(("photo", ph["url"]))
    title = (tweet.get("text") or "").strip()[:80]
    return out, title


def _vxtwitter_media(user: str, status_id: str) -> tuple:
    data = _http_get_json(f"https://api.vxtwitter.com/{user}/status/{status_id}")
    if not isinstance(data, dict):
        return [], ""
    out = []
    for item in data.get("media_extended") or []:
        kind = item.get("type")
        u = item.get("url")
        if not u:
            continue
        if kind in {"video", "gif"}:
            out.append(("video", u))
        elif kind == "image":
            out.append(("photo", u))
    if not out:
        for u in data.get("mediaURLs") or []:
            out.append(("video" if ".mp4" in u else "photo", u))
    return out, (data.get("text") or "").strip()[:80]


def _twitter_fallback(url: str, output_dir: Path) -> Optional[DownloadResult]:
    user, status_id = _twitter_status_parts(url)
    if not status_id:
        return None
    for name, getter in (("fxtwitter", _fxtwitter_media), ("vxtwitter", _vxtwitter_media)):
        try:
            media, title = getter(user, status_id)
        except Exception as exc:
            logger.info("X fallback %s error for %s: %s", name, url, str(exc)[:150])
            continue
        if not media:
            logger.info("X fallback %s returned no media for %s.", name, url)
            continue
        items = []
        try:
            for idx, (kind, media_url) in enumerate(media):
                ext = ".mp4" if kind == "video" else (Path(urllib.parse.urlsplit(media_url).path).suffix.lower() or ".jpg")
                if kind == "photo" and ext not in IMAGE_EXTS:
                    ext = ".jpg"
                dest = output_dir / f"x_{status_id}_{idx}{ext}"
                _download_direct_media(media_url, dest)
                items.append(MediaItem(dest, "video" if kind == "video" else "photo"))
        except Exception as exc:
            logger.info("X fallback %s download failed for %s: %s", name, url, str(exc)[:150])
            _clear_dir_files(output_dir)
            continue
        if items:
            logger.info("X fallback succeeded via %s for %s (%d item(s)).", name, url, len(items))
            return DownloadResult(items, title)
    # آخرین راه: Cobalt
    try:
        path, title = _cobalt_fetch(normalize_twitter_url(url), output_dir, "video", "max")
        logger.info("X fallback succeeded via Cobalt for %s.", url)
        return _single(path, title)
    except Exception as exc:
        logger.info("X fallback Cobalt failed for %s: %s", url, str(exc)[:150])
    return None



def _youtube_direct_last_resort_video(url: str, output_dir: Path, attempt, ydl_opts: dict) -> Optional[DownloadResult]:
    """آخرین شانس: وقتی مسیر مستقیم اول رد شده بود (Render/Cobalt-first) و Cobalt + Invidious + پروکسی‌ها
    همه شکست خوردند، یک تلاش مستقیم سریع yt-dlp (با کوکی سراسری و PO Token اگر موجود باشد)."""
    _clear_dir_files(output_dir)
    opts = dict(ydl_opts)
    opts["socket_timeout"] = min(float(opts.get("socket_timeout") or 30), 20)
    opts["retries"] = 1
    for label, o in (("default", opts), ("mweb", _yt_fast_second_attempt_opts(opts))):
        try:
            result = _run_with_deadline(lambda o=o: attempt(o), _YT_LAST_RESORT_TIMEOUT)
            if result:
                logger.info("YouTube direct yt-dlp last resort succeeded (%s) for %s.", label, url)
                return result
        except Exception as exc:
            _raise_if_job_aborted(output_dir, exc)
            logger.info("YouTube direct yt-dlp last resort (%s) failed for %s: %s", label, url, str(exc)[:180])
            _clear_dir_files(output_dir)
            if isinstance(exc, TimeoutError):
                break
    return None


def _youtube_direct_last_resort_audio(url: str, output_dir: Path, ydl_opts: dict, target_ext: str) -> Optional[tuple[Path, str]]:
    def run(opts):
        with yt_dlp.YoutubeDL(_with_pot_logger(opts)) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), info["entries"][0])
            return _find_downloaded_file(info, ydl, output_dir, preferred_ext=target_ext), (info.get("title") or "").strip()
    _clear_dir_files(output_dir)
    opts = dict(ydl_opts)
    opts["socket_timeout"] = min(float(opts.get("socket_timeout") or 30), 20)
    opts["retries"] = 1
    for label, o in (("default", opts), ("mweb", _yt_fast_second_attempt_opts(opts))):
        try:
            result = _run_with_deadline(lambda o=o: run(o), _YT_LAST_RESORT_TIMEOUT)
            if result:
                logger.info("YouTube direct yt-dlp last resort succeeded (audio, %s) for %s.", label, url)
                return result
        except Exception as exc:
            _raise_if_job_aborted(output_dir, exc)
            logger.info("YouTube direct yt-dlp last resort (audio, %s) failed for %s: %s", label, url, str(exc)[:180])
            _clear_dir_files(output_dir)
            if isinstance(exc, TimeoutError):
                break
    return None


_yt_last_resort_cobalt_retry = True


def _download_video_impl(url: str, output_dir: Path, quality: str, user_id: Optional[int] = None) -> DownloadResult:
    """دانلود ویدیو (یا عکس/آلبوم) با کیفیت انتخاب‌شده توسط کاربر."""
    url = normalize_twitter_url(url)
    from app.ig_story import is_instagram_story_url, download_instagram_story
    if is_instagram_story_url(url):
        # استوری عمومی اینستاگرام: بدون کوکی و بدون yt-dlp (که برای استوری ورود می‌خواهد)
        return download_instagram_story(url, output_dir)
    if is_facebook_url(url):
        from app.fb_pinterest import download_facebook_video
        return download_facebook_video(url, output_dir, quality, user_id)
    if is_pinterest_url(url):
        # پین ویدیویی -> ویدیو، پین GIF -> ویدیوی MP4، پین عکس -> عکس (مثل پست عکس اینستاگرام)
        from app.fb_pinterest import download_pinterest_video
        return download_pinterest_video(url, output_dir, quality, user_id)
    if is_soundcloud_url(url):
        # ساندکلود فقط صدا دارد: اگر حالت ویدیو خواسته شد، MP3 برمی‌گردانیم
        path, title = download_audio(url, output_dir, as_voice=False, user_id=user_id)
        return _single(path, title)
    if is_spotify_url(url):
        # اسپاتیفای فقط صدا دارد
        path, title = download_audio(url, output_dir, as_voice=False, user_id=user_id)
        return _single(path, title)
    _active_job = jobstate.job_for_path(output_dir)
    _max_fs = effective_source_max_bytes()
    if _active_job is not None and _active_job.max_bytes:
        _max_fs = min(_max_fs, _active_job.max_bytes)
    ydl_opts = {
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "format": _build_video_format(quality),
        "merge_output_format": "mp4",
        "noplaylist": not is_instagram_url(url),
        "max_filesize": _max_fs,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
    }
    _apply_common_opts(ydl_opts, user_id)

    def _attempt(opts: dict) -> DownloadResult:
        with yt_dlp.YoutubeDL(_with_pot_logger(opts)) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
            title = (info.get("title") or "").strip()
            if not title and info.get("entries"):
                first = next((e for e in info["entries"] if e), None)
                title = ((first or {}).get("title") or "").strip()
            items = _ydl_collect_files(info, ydl, output_dir)
            result = DownloadResult(items, title)
            # پست عکس تیک‌تاک: yt-dlp ممکن است فقط صدا/کاور بدهد
            if is_tiktok_url(url) and "/photo/" in url and result.items[0].kind != "photo":
                alt = tiktok_fallback(url, output_dir)
                if alt and alt.photos_only:
                    return alt
            return result

    if is_youtube_url(url) and _yt_skip_direct():
        logger.info("YouTube direct attempts skipped (Render/Cobalt-first or circuit breaker); going straight to Cobalt for %s.", url)
        offip = _youtube_offip_video(url, output_dir, quality, ydl_opts, _attempt)
        if offip:
            return offip
        direct = _youtube_direct_last_resort_video(url, output_dir, _attempt, ydl_opts)
        if direct:
            return direct
        if _yt_last_resort_cobalt_retry:
            _raise_if_job_aborted(output_dir)
            _clear_dir_files(output_dir)
            try:
                path, title = _cobalt_fetch(url, output_dir, "video", quality, rounds=1)
                logger.info("YouTube final Cobalt retry succeeded for %s.", url)
                return _single(path, title)
            except Exception as exc:
                _raise_if_job_aborted(output_dir, exc)
                logger.info("YouTube final Cobalt retry failed for %s: %s", url, str(exc)[:180])
        _clear_dir_files(output_dir)
        raise RuntimeError("YouTube download failed via Cobalt, Invidious, proxy fallbacks and direct yt-dlp.")

    try:
        return _attempt(ydl_opts)
    except PostUnavailableError:
        raise
    except Exception as exc:
        _raise_if_job_aborted(output_dir, exc)
        if is_youtube_url(url) and _is_yt_bot_check(exc):
            logger.warning("YouTube bot-check on direct yt-dlp for %s (%s); one fast mweb retry, then Cobalt.", url, str(exc)[:160])
            _clear_dir_files(output_dir)
            try:
                result = _attempt(_yt_fast_second_attempt_opts(ydl_opts))
                logger.info("YouTube fast mweb retry succeeded for %s.", url)
                return result
            except Exception as second_exc:
                _raise_if_job_aborted(output_dir, second_exc)
                logger.info("YouTube fast mweb retry failed for %s: %s", url, str(second_exc)[:200])
                if _is_yt_bot_check(second_exc):
                    _trip_yt_breaker(str(second_exc))
                else:
                    _trip_yt_breaker(str(exc))
            _clear_dir_files(output_dir)
            try:
                offip = _youtube_offip_video(url, output_dir, quality, ydl_opts, _attempt)
                if offip:
                    return offip
            except Exception as off_exc:
                _raise_if_job_aborted(output_dir, off_exc)
                logger.info("YouTube off-IP fallback error for %s: %s", url, str(off_exc)[:200])
            _clear_dir_files(output_dir)
            raise exc
        if is_youtube_url(url):
            logger.warning("yt-dlp failed for YouTube %s (%s); trying cookie-free clients.", url, str(exc)[:200])
            had_cookies = "cookiefile" in ydl_opts
            if had_cookies:
                for client in _YT_COOKIE_CLIENTS:
                    _clear_dir_files(output_dir)
                    try:
                        result = _attempt(_yt_cookie_client_opts(ydl_opts, client))
                        logger.info("YouTube fallback succeeded via client %s with cookies for %s.", client, url)
                        return result
                    except Exception as client_exc:
                        _raise_if_job_aborted(output_dir, client_exc)
                        logger.info("YouTube client %s with cookies failed for %s: %s", client, url, str(client_exc)[:200])
            clients = (["default"] if had_cookies else []) + list(_YT_FALLBACK_CLIENTS)
            for client in clients:
                _clear_dir_files(output_dir)
                try:
                    opts = dict(ydl_opts)
                    opts.pop("cookiefile", None)
                    if client != "default":
                        opts = _yt_client_opts(ydl_opts, client)
                    result = _attempt(opts)
                    logger.info("YouTube fallback succeeded via yt-dlp client %s for %s.", client, url)
                    return result
                except Exception as client_exc:
                    _raise_if_job_aborted(output_dir, client_exc)
                    logger.info("YouTube client %s failed for %s: %s", client, url, str(client_exc)[:200])
            _clear_dir_files(output_dir)
            try:
                return _pytubefix_video(url, output_dir, quality)
            except Exception as ptb_exc:
                _raise_if_job_aborted(output_dir, ptb_exc)
                logger.info("pytubefix video fallback failed for %s: %s", url, str(ptb_exc)[:200])
            _clear_dir_files(output_dir)
            try:
                offip = _youtube_offip_video(url, output_dir, quality, ydl_opts, _attempt)
                if offip:
                    return offip
            except Exception as off_exc:
                _raise_if_job_aborted(output_dir, off_exc)
                logger.info("YouTube off-IP fallback error for %s: %s", url, str(off_exc)[:200])
            _clear_dir_files(output_dir)
            raise exc
        if is_twitter_url(url):
            logger.warning("yt-dlp failed for X %s (%s); trying fxtwitter/vxtwitter/Cobalt.", url, str(exc)[:200])
            _clear_dir_files(output_dir)
            tw = _twitter_fallback(url, output_dir)
            if tw:
                return tw
            raise
        if not (is_instagram_url(url) or is_tiktok_url(url) or is_threads_url(url)):
            raise
        logger.warning("yt-dlp failed for %s (%s); trying cookie-free fallback.", url, str(exc)[:200])
        try:
            result = _platform_fallback(url, output_dir, quality)
        except PostUnavailableError:
            raise
        if result:
            return result
        raise


class _YtDirectSkipped(Exception):
    """نشانه‌ی داخلی: تلاش مستقیم یوتیوب به‌خاطر circuit breaker رد شد."""


def _probe_audio_codec(path: Path) -> tuple[str, str]:
    """(codec_name, format_name) of the first audio stream, or ('', '') if unknown."""
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name:format=format_name", "-of", "json", str(path)],
            capture_output=True, text=True, check=True, timeout=30,
        )
        data = json.loads(res.stdout)
        streams = data.get("streams") or []
        codec = (streams[0].get("codec_name") or "").lower() if streams else ""
        fmt = ((data.get("format") or {}).get("format_name") or "").lower()
        return codec, fmt
    except Exception as exc:
        logger.info("ffprobe audio codec check failed for %s: %s", path.name, type(exc).__name__)
        return "", ""


# SoundCloud HLS audio is split into ~10 s fragments fetched one by one by default.
# Fetching 8 at a time cut the download stage roughly in half in local tests; memory
# use grew by only a few MB, which is safe on the 512 MB Render plan.
SOUNDCLOUD_CONCURRENT_FRAGMENTS = 8


def _download_soundcloud_original(url: str, output_dir: Path, user_id: Optional[int] = None) -> tuple[Path, str]:
    """SoundCloud audio (not voice): deliver the best original stream without re-encoding.

    AAC is delivered as .m4a (stream-copy remux only if the container is not MP4/M4A);
    an MP3 source is kept as .mp3; anything else falls back to the MP3 conversion.
    """
    url = resolve_soundcloud_url(url)
    ydl_opts = {
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "max_filesize": effective_source_max_bytes(),
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": SOUNDCLOUD_CONCURRENT_FRAGMENTS,
    }
    _apply_common_opts(ydl_opts, user_id)
    try:
        with yt_dlp.YoutubeDL(_with_pot_logger(ydl_opts)) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), info["entries"][0])
            title = (info.get("title") or "").strip()
            src = _find_downloaded_file(info, ydl, output_dir)
    except Exception as exc:
        _raise_if_job_aborted(output_dir, exc)
        raise
    if src.suffix.lower() in IMAGE_EXTS:
        raise PhotoOnlyError(url)

    codec, fmt = _probe_audio_codec(src)
    suffix = src.suffix.lower()
    if codec == "mp3" or (not codec and suffix == ".mp3"):
        if suffix != ".mp3":
            dst = src.with_suffix(".mp3")
            src.replace(dst)
            src = dst
        logger.info("SoundCloud original MP3 delivered without conversion for %s.", url)
        return src, title
    if codec == "aac" or (not codec and suffix in {".m4a", ".mp4", ".aac"}):
        if suffix == ".m4a" and "mp4" in fmt:
            logger.info("SoundCloud original AAC/M4A delivered without conversion for %s.", url)
            return src, title
        out = output_dir / f"{src.stem}.m4a"
        if out == src:
            out = output_dir / f"{src.stem}_audio.m4a"
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(src), "-vn", "-c:a", "copy", "-movflags", "+faststart", str(out)],
                capture_output=True, text=True, check=True, timeout=120,
            )
            logger.info("SoundCloud AAC remuxed (stream copy) to M4A for %s.", url)
            return out, title
        except Exception as exc:
            _raise_if_job_aborted(output_dir, exc)
            logger.info("SoundCloud M4A remux failed (%s); converting to MP3 for %s.", type(exc).__name__, url)
    logger.info("SoundCloud source codec %s (%s) is not AAC/MP3; converting to MP3 for %s.", codec or "?", suffix, url)
    return _convert_audio(src, output_dir, False), title


def _download_audio_impl(url: str, output_dir: Path, as_voice: bool, user_id: Optional[int] = None) -> tuple[Path, str]:
    """دانلود صدا و تبدیل به ویس تلگرام (OGG Opus) یا فایل MP3."""
    if is_spotify_url(url):
        from app.spotify import download_spotify_track
        return download_spotify_track(url, output_dir, as_voice, user_id)
    url = normalize_twitter_url(url)
    from app.ig_story import is_instagram_story_url, download_instagram_story
    if is_instagram_story_url(url):
        result = download_instagram_story(url, output_dir)
        video_items = [i for i in result.items if i.kind == "video"]
        if not video_items:
            raise PhotoOnlyError(url)
        return _convert_audio(video_items[0].path, output_dir, as_voice), result.title
    if is_facebook_url(url):
        from app.fb_pinterest import download_facebook_audio
        return download_facebook_audio(url, output_dir, as_voice, user_id)
    if is_pinterest_url(url):
        from app.fb_pinterest import download_pinterest_audio
        return download_pinterest_audio(url, output_dir, as_voice, user_id)
    if is_soundcloud_url(url) and not as_voice:
        return _download_soundcloud_original(url, output_dir, user_id)
    if is_soundcloud_url(url):
        url = resolve_soundcloud_url(url)
    target_codec = "opus" if as_voice else "mp3"
    target_ext = ".opus" if as_voice else ".mp3"

    ydl_opts = {
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "max_filesize": effective_source_max_bytes(),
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
    if is_soundcloud_url(url):
        # SoundCloud voice: fetch HLS fragments in parallel (audio uses the same in _download_soundcloud_original).
        ydl_opts["concurrent_fragment_downloads"] = SOUNDCLOUD_CONCURRENT_FRAGMENTS

    skip_direct = is_youtube_url(url) and _yt_skip_direct()
    try:
        if skip_direct:
            raise _YtDirectSkipped()
        with yt_dlp.YoutubeDL(_with_pot_logger(ydl_opts)) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), info["entries"][0])
            title = (info.get("title") or "").strip()
            file_path = _find_downloaded_file(info, ydl, output_dir, preferred_ext=target_ext)
            if file_path.suffix.lower() in IMAGE_EXTS:
                raise PhotoOnlyError(url)
    except PhotoOnlyError:
        raise
    except Exception as exc:
        _raise_if_job_aborted(output_dir, exc)
        if skip_direct:
            logger.info("YouTube direct attempts skipped (Render/Cobalt-first or circuit breaker); going straight to Cobalt (audio) for %s.", url)
            offip = _youtube_offip_audio(url, output_dir, as_voice, ydl_opts, target_ext)
            if not offip:
                offip = _youtube_direct_last_resort_audio(url, output_dir, ydl_opts, target_ext)
            if not offip:
                _clear_dir_files(output_dir)
                raise RuntimeError("YouTube audio download failed via Cobalt, Invidious, proxy fallbacks and direct yt-dlp.")
            file_path, title = offip
        elif is_youtube_url(url) and _is_yt_bot_check(exc):
            logger.warning("YouTube bot-check on direct yt-dlp (audio) for %s (%s); one fast mweb retry, then Cobalt.", url, str(exc)[:160])
            _clear_dir_files(output_dir)
            fast = None
            try:
                with yt_dlp.YoutubeDL(_with_pot_logger(_yt_fast_second_attempt_opts(ydl_opts))) as ydl:
                    info = ydl.extract_info(url, download=True)
                    if not info:
                        raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
                    if "entries" in info and info["entries"]:
                        info = next((e for e in info["entries"] if e), info["entries"][0])
                    title = (info.get("title") or "").strip()
                    file_path = _find_downloaded_file(info, ydl, output_dir, preferred_ext=target_ext)
                logger.info("YouTube fast mweb retry succeeded (audio) for %s.", url)
                fast = True
            except Exception as second_exc:
                _raise_if_job_aborted(output_dir, second_exc)
                logger.info("YouTube fast mweb retry failed (audio) for %s: %s", url, str(second_exc)[:200])
                _trip_yt_breaker(str(second_exc) if _is_yt_bot_check(second_exc) else str(exc))
            if not fast:
                _clear_dir_files(output_dir)
                offip = None
                try:
                    offip = _youtube_offip_audio(url, output_dir, as_voice, ydl_opts, target_ext)
                except Exception as off_exc:
                    _raise_if_job_aborted(output_dir, off_exc)
                    logger.info("YouTube off-IP fallback error for %s: %s", url, str(off_exc)[:200])
                if not offip:
                    _clear_dir_files(output_dir)
                    raise exc
                file_path, title = offip
        elif is_youtube_url(url):
            logger.warning("yt-dlp failed for YouTube %s (%s); trying cookie-free clients.", url, str(exc)[:200])
            had_cookies = "cookiefile" in ydl_opts
            cookie_client_ok = False
            if had_cookies:
                for client in _YT_COOKIE_CLIENTS:
                    _clear_dir_files(output_dir)
                    try:
                        with yt_dlp.YoutubeDL(_with_pot_logger(_yt_cookie_client_opts(ydl_opts, client))) as ydl:
                            info = ydl.extract_info(url, download=True)
                            if not info:
                                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
                            if "entries" in info and info["entries"]:
                                info = next((e for e in info["entries"] if e), info["entries"][0])
                            title = (info.get("title") or "").strip()
                            file_path = _find_downloaded_file(info, ydl, output_dir, preferred_ext=target_ext)
                        logger.info("YouTube fallback succeeded via client %s with cookies (audio) for %s.", client, url)
                        cookie_client_ok = True
                        break
                    except Exception as client_exc:
                        _raise_if_job_aborted(output_dir, client_exc)
                        logger.info("YouTube client %s with cookies failed for %s: %s", client, url, str(client_exc)[:200])
            clients = [] if cookie_client_ok else ((["default"] if had_cookies else []) + list(_YT_FALLBACK_CLIENTS))
            if not cookie_client_ok:
                for client in clients:
                    _clear_dir_files(output_dir)
                    try:
                        opts = dict(ydl_opts)
                        opts.pop("cookiefile", None)
                        if client != "default":
                            opts = _yt_client_opts(ydl_opts, client)
                        with yt_dlp.YoutubeDL(_with_pot_logger(opts)) as ydl:
                            info = ydl.extract_info(url, download=True)
                            if not info:
                                raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")
                            if "entries" in info and info["entries"]:
                                info = next((e for e in info["entries"] if e), info["entries"][0])
                            title = (info.get("title") or "").strip()
                            file_path = _find_downloaded_file(info, ydl, output_dir, preferred_ext=target_ext)
                        logger.info("YouTube fallback succeeded via yt-dlp client %s (audio) for %s.", client, url)
                        break
                    except Exception as client_exc:
                        _raise_if_job_aborted(output_dir, client_exc)
                        logger.info("YouTube client %s failed for %s: %s", client, url, str(client_exc)[:200])
                else:
                    _clear_dir_files(output_dir)
                    try:
                        return _pytubefix_audio(url, output_dir, as_voice)
                    except Exception as ptb_exc:
                        _raise_if_job_aborted(output_dir, ptb_exc)
                        logger.info("pytubefix audio fallback failed for %s: %s", url, str(ptb_exc)[:200])
                    _clear_dir_files(output_dir)
                    offip = None
                    try:
                        offip = _youtube_offip_audio(url, output_dir, as_voice, ydl_opts, target_ext)
                    except Exception as off_exc:
                        _raise_if_job_aborted(output_dir, off_exc)
                        logger.info("YouTube off-IP fallback error for %s: %s", url, str(off_exc)[:200])
                    if not offip:
                        _clear_dir_files(output_dir)
                        raise exc
                    # ادامه در بخش تبدیل ویس به .ogg پایین‌تر
                    file_path, title = offip
        elif is_twitter_url(url):
            logger.warning("yt-dlp failed for X %s (%s); trying fxtwitter/vxtwitter/Cobalt.", url, str(exc)[:200])
            _clear_dir_files(output_dir)
            tw = _twitter_fallback(url, output_dir)
            if not tw:
                raise
            title = tw.title
            video_items = [i for i in tw.items if i.kind == "video"]
            if not video_items:
                raise PhotoOnlyError(url)
            return _convert_audio(video_items[0].path, output_dir, as_voice), title
        elif not (is_instagram_url(url) or is_tiktok_url(url) or is_threads_url(url)):
            raise
        else:
                logger.warning("yt-dlp failed for %s (%s); trying cookie-free fallback.", url, str(exc)[:200])
                # این تابع کیفیت ویدیو ندارد (صداست)؛ قبلاً «quality» تعریف‌نشده NameError می‌داد
                result = _platform_fallback(url, output_dir, "best")
                if not result:
                    raise
                title = result.title
                if result.photos_only:
                    music = _slideshow_music(output_dir)
                    if not music:
                        raise PhotoOnlyError(url)
                    return _convert_audio(music, output_dir, as_voice), title
                video_items = [i for i in result.items if i.kind == "video"]
                if not video_items:
                    raise PhotoOnlyError(url)
                return _convert_audio(video_items[0].path, output_dir, as_voice), title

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


_FFMPEG_COMPRESS_TIMEOUT = int(os.getenv("FFMPEG_COMPRESS_TIMEOUT", "240"))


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
        if max_height:
            # سقف بر اساس ضلع کوتاه تا ویدیوهای عمودی (مثلاً 360x640) کوچک نشوند
            vf_filter = (
                f"scale=w='if(gt(iw,ih),-2,min({cap_h},iw))':h='if(gt(iw,ih),min({cap_h},ih),-2)',"
                "pad=ceil(iw/2)*2:ceil(ih/2)*2"
            )
        else:
            vf_filter = f"scale=-2:'min({cap_h},ih)',pad=ceil(iw/2)*2:ceil(ih/2)*2"
    else:
        vf_filter = "pad=ceil(iw/2)*2:ceil(ih/2)*2"

    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-b:v", f"{video_kbps}k",
        "-maxrate", f"{int(video_kbps * 1.15)}k",
        "-bufsize", f"{int(video_kbps * 2)}k",
        "-vf", vf_filter,
        "-c:a", "aac",
        "-b:a", f"{audio_kbps}k",
        "-movflags", "+faststart",
        str(output_path),
    ]

    subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=_FFMPEG_COMPRESS_TIMEOUT)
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


# ---------- محدودیت درخواست Cobalt (HTTP 429) ----------
# اگر در یک دانلود یوتیوب، Cobalt خطای 429 داده باشد و همه‌ی راه‌ها شکست بخورند،
# به‌جای خطای عمومی CobaltRateLimitError داده می‌شود تا کاربر پیام مؤدبانه‌ی «سرور شلوغه» ببیند.
_cobalt_tls = threading.local()


def _note_cobalt_rate_limit() -> None:
    _cobalt_tls.rate_limited = True


def _cobalt_rate_limited() -> bool:
    return bool(getattr(_cobalt_tls, "rate_limited", False))


def _reraise_if_cobalt_rate_limited(url: str, exc: BaseException) -> None:
    if _cobalt_rate_limited() and is_youtube_url(url):
        logger.warning("YouTube download failed while Cobalt was rate-limiting (HTTP 429) for %s.", url)
        raise CobaltRateLimitError("cobalt rate limited (HTTP 429)") from exc


# ---------------------------------------------------------------------------
# Spotify (تک‌آهنگ؛ فقط‌صدا) — پیاده‌سازی در app/spotify.py
# ---------------------------------------------------------------------------
from app.spotify import (  # noqa: E402
    SpotifyNotFoundError,
    SpotifyUnsupportedError,
    is_spotify_url,
    normalize_spotify_url,
    prepare_spotify_url,
)


def _capture_begin() -> None:
    try:
        from app import source_caption
        source_caption.install_ytdlp_capture()
        source_caption.begin_capture()
    except Exception:
        pass


def _capture_finish(output_dir: Path, url: str, title: str = "") -> None:
    try:
        from app import source_caption
        source_caption.finish_capture(output_dir, url, title)
    except Exception:
        pass


class UnsupportedURLError(RuntimeError):
    """لینک خارج از پلتفرم‌های پشتیبانی‌شده یا آدرس ناامن (هرگز دانلود نمی‌شود)."""


def _reject_unsafe_url(url: str) -> None:
    if not is_supported_platform_url(url):
        raise UnsupportedURLError("unsupported or unsafe URL")


def download_video(url: str, output_dir: Path, quality: str, user_id: Optional[int] = None) -> DownloadResult:
    _reject_unsafe_url(url)
    _yt_quality_ctx.youtube = is_youtube_url(url)
    quality = normalize_video_quality(quality, youtube=_yt_quality_ctx.youtube)
    _cobalt_tls.rate_limited = False
    _capture_begin()
    try:
        result = _download_video_impl(url, output_dir, quality, user_id)
    except DrmProtectedError:
        _capture_finish(output_dir, url)
        raise
    except (CobaltRateLimitError, PhotoOnlyError, PostUnavailableError, SpotifyUnsupportedError, SpotifyNotFoundError):
        _capture_finish(output_dir, url)
        raise
    except Exception as exc:
        _capture_finish(output_dir, url)
        if is_drm_error(exc):
            raise _drm_from(exc)
        _reraise_if_cobalt_rate_limited(url, exc)
        raise
    _capture_finish(output_dir, url, getattr(result, "title", "") or "")
    return result


def download_audio(url: str, output_dir: Path, as_voice: bool, user_id: Optional[int] = None) -> tuple[Path, str]:
    _reject_unsafe_url(url)
    _cobalt_tls.rate_limited = False
    _capture_begin()
    try:
        result = _download_audio_impl(url, output_dir, as_voice, user_id)
    except DrmProtectedError:
        _capture_finish(output_dir, url)
        raise
    except (CobaltRateLimitError, PhotoOnlyError, PostUnavailableError, SpotifyUnsupportedError, SpotifyNotFoundError):
        _capture_finish(output_dir, url)
        raise
    except Exception as exc:
        _capture_finish(output_dir, url)
        if is_drm_error(exc):
            raise _drm_from(exc)
        _reraise_if_cobalt_rate_limited(url, exc)
        raise
    _capture_finish(output_dir, url, (result[1] if isinstance(result, tuple) and len(result) > 1 else "") or "")
    return result


def youtube_cached_duration(url: str) -> Optional[float]:
    vid = youtube_video_id(url) if is_youtube_url(url) else None
    if not vid:
        return None
    with _YT_LOOKUP_LOCK:
        item = _YT_DURATION_CACHE.get(vid)
    if item and time.time() - item[0] < _YT_QUALITY_CACHE_TTL:
        return float(item[1])
    return None


def _duration_via_cobalt(url: str) -> Optional[float]:
    """مدت ویدیو از پاسخ متادیتای Cobalt (بدون دانلود فایل)."""
    for api in _cobalt_ranked_apis()[:2]:
        try:
            data = _cobalt_request(api, {"url": url, "downloadMode": "auto"})
        except Exception:
            continue
        text = " ".join(str(data.get(k) or "") for k in ("filename", "title"))
        m = re.search(r"\((\d{1,2}):(\d{2})(?::(\d{2}))?\)", text)
        if m:
            a, b, c = m.groups()
            return int(a) * 3600 + int(b) * 60 + int(c) if c else int(a) * 60 + int(b)
    return None


def subtitle_source_info(url: str, timeout: float = 12.0) -> dict:
    """مدت (ثانیه) و کیفیت‌های موجود یک لینک، فقط از متادیتا و قبل از دانلود.
    خروجی: {"duration": float|None, "heights": list}. هرگز استثنا نمی‌دهد."""
    out: dict = {"duration": None, "heights": []}
    try:
        if is_youtube_url(url):
            res = youtube_available_qualities(url, timeout=timeout)
            if res.get("source") != "default":
                out["heights"] = list(res.get("heights") or [])
            dur = youtube_cached_duration(url)
            if not dur:
                vid = youtube_video_id(url)
                if vid:
                    _YT_DURATION_HINT.vid = vid
                    try:
                        _qualities_from_ytdlp(vid)
                    except Exception:
                        pass
                    finally:
                        _YT_DURATION_HINT.vid = None
                    dur = youtube_cached_duration(url)
            if not dur:
                dur = _duration_via_cobalt(url)
                if dur:
                    _note_youtube_duration(youtube_video_id(url), dur)
            out["duration"] = dur
            return out
        # سایت‌های دیگر: فقط متادیتای yt-dlp (بدون دانلود)
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
                "socket_timeout": 8, "retries": 0, "extractor_retries": 0, "ignore_no_formats_error": True}
        try:
            _apply_common_opts(opts, None)
        except Exception:
            pass
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False, process=False) or {}
        if info.get("entries"):
            info = next((e for e in info["entries"] if e), info)
        if info.get("duration"):
            out["duration"] = float(info["duration"])
        hs = set()
        for f in info.get("formats") or []:
            if isinstance(f, dict) and f.get("vcodec") not in (None, "none"):
                h = _fmt_short_side(f)
                if h:
                    hs.add(int(h))
        out["heights"] = sorted(hs)
    except Exception as exc:
        logger.info("Subtitle metadata lookup failed for %s: %s", url, type(exc).__name__)
    return out
