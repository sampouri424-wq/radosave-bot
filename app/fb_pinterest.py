"""Facebook (Reels / Watch / videos) and Pinterest (videos, GIFs, images) support.

Everything here is free and needs no API key:
- Facebook: yt-dlp first (quality selection 480p/720p/1080p/best), then the public Cobalt bridge.
  Short links (fb.watch, /share/r/, /share/v/, /share/p/) are resolved by following redirects.
- Pinterest: the public PinResource JSON (same endpoint the pin page itself uses) gives the
  video_list (MP4 variants) or the original image (images.orig, incl. GIF originals).
  Fallbacks: page HTML / ld+json / og:image, yt-dlp, then Cobalt (video pins).
  pin.it short links are resolved by following redirects.
"""
from __future__ import annotations

import html as html_lib
import json
import logging
import re
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

logger = logging.getLogger("tg-downloader-bot.fbpinterest")

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_FACEBOOK_DOMAINS = ("facebook.com", "fb.watch", "fb.com", "fb.me")
# pin.it plus every regional pinterest TLD (pinterest.com, pinterest.co.uk, pinterest.de, jp.pinterest.com, ...)
_PINTEREST_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*pinterest\.(?:[a-z]{2,3}|co\.[a-z]{2}|com\.[a-z]{2})$", re.IGNORECASE)
_PIN_ID_RE = re.compile(r"/pin/(?:[^/?#]*?--)?(\d+)(?:[/?#]|$)", re.IGNORECASE)


def _host(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    try:
        host = (urllib.parse.urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
    except ValueError:
        return ""
    return host.rstrip(".")


def _is_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def is_facebook_url(url: str) -> bool:
    host = _host(url)
    return any(_is_domain(host, d) for d in _FACEBOOK_DOMAINS)


def is_pinterest_url(url: str) -> bool:
    host = _host(url)
    return host == "pin.it" or bool(_PINTEREST_HOST_RE.match(host))


def is_pin_it_url(url: str) -> bool:
    return _host(url) == "pin.it"


def _follow_redirects(url: str, timeout: int = 20) -> str:
    """Follow HTTP redirects and return the final URL (GET, body ignored)."""
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "text/html,*/*"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
        return resp.geturl() or url


def _fetch(url: str, headers: Optional[dict] = None, timeout: int = 25) -> tuple[str, bytes]:
    h = {"User-Agent": _UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
        return resp.geturl() or url, resp.read()


# ---------------------------------------------------------------------------
# Facebook
# ---------------------------------------------------------------------------
_FB_PREVIEW_UA = "Twitterbot/1.0"  # Facebook serves link-preview crawlers the public og: metadata (incl. canonical og:url)
_OG_URL_RES = (
    re.compile(r'<meta[^>]+property=["\']og:url["\'][^>]*content=["\']([^"\']+)["\']', re.IGNORECASE),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*property=["\']og:url["\']', re.IGNORECASE),
)


def _facebook_unwrap_login(url: str) -> str:
    """If Facebook sent us to /login/?next=<real url>, return the real Facebook URL."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if parts.path.startswith("/login"):
        nxt = dict(urllib.parse.parse_qsl(parts.query)).get("next")
        if nxt and _is_domain(_host(nxt), "facebook.com"):
            return nxt
    return url


def facebook_canonical_from_preview(url: str) -> Optional[str]:
    """Read the public link-preview (og:url) of a Facebook share/story link to get the canonical post URL.

    Share links (/share/r/..., /share/v/..., /share/p/...) redirect normal clients to a login wall, and the
    story_fbid inside that redirect is not always the video id. The preview page exposes the canonical
    post URL (e.g. /<page>/posts/<slug>/<id>/) which yt-dlp can download.
    """
    try:
        _, body = _fetch(url, headers={"User-Agent": _FB_PREVIEW_UA, "Accept": "text/html"})
    except Exception as exc:
        logger.info("Facebook preview fetch failed (%s): %s", type(exc).__name__, url)
        return None
    page = body.decode("utf-8", "replace")
    for rx in _OG_URL_RES:
        m = rx.search(page)
        if not m:
            continue
        canon = html_lib.unescape(m.group(1)).strip()
        canon = _facebook_unwrap_login(canon)
        host = _host(canon)
        if not _is_domain(host, "facebook.com"):
            continue
        try:
            path = urllib.parse.urlsplit(canon).path.lower()
        except ValueError:
            continue
        if path.startswith("/login") or path.startswith("/share/"):
            continue
        return canon
    return None


def resolve_facebook_url(url: str) -> str:
    """Resolve fb.watch / fb.com / facebook.com/share/... short links to a downloadable Facebook URL."""
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    host = _host(url)
    try:
        path = urllib.parse.urlsplit(url).path or ""
    except ValueError:
        path = ""
    is_share = path.lower().startswith("/share/")
    needs = host in {"fb.watch", "www.fb.watch"} or _is_domain(host, "fb.com") or _is_domain(host, "fb.me") \
        or is_share
    if not needs:
        return url
    if is_share:
        canon = facebook_canonical_from_preview(url)
        if canon:
            logger.info("Facebook share link resolved via preview og:url: %s -> %s", url, canon)
            return canon
    final = url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "facebookexternalhit/1.1", "Accept": "text/html,*/*"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as resp:
            final = resp.geturl() or url
    except urllib.error.HTTPError as exc:
        # 3xx without follow / 4xx login wall: the Location or the error URL may still carry ?next=
        loc = exc.headers.get("Location") if exc.headers else None
        final = urllib.parse.urljoin(url, loc) if loc else (exc.geturl() or url)
    except Exception as exc:
        logger.info("Facebook short link could not be resolved (%s): %s", type(exc).__name__, url)
        return url
    final = _facebook_unwrap_login(final)
    fhost = _host(final)
    if (_is_domain(fhost, "facebook.com") or _is_domain(fhost, "fb.watch")) and final != url:
        try:
            fpath = urllib.parse.urlsplit(final).path.lower()
        except ValueError:
            fpath = ""
        if not fpath.startswith("/login"):
            logger.info("Facebook short link resolved: %s -> %s", url, final)
            return final
    # Last resort for share links: canonical URL from the preview of the unwrapped story URL
    if is_share and final != url and _is_domain(fhost, "facebook.com"):
        canon = facebook_canonical_from_preview(final)
        if canon:
            logger.info("Facebook share link resolved via story preview og:url: %s -> %s", url, canon)
            return canon
    return url


def _facebook_ydl_video(url: str, output_dir: Path, quality: str, user_id: Optional[int]):
    from app import downloader as dl
    opts = {
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "format": dl._build_video_format(quality),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "max_filesize": dl.effective_source_max_bytes(),
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
    }
    dl._apply_common_opts(opts, user_id)
    import yt_dlp
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            raise RuntimeError("no info")
        if info.get("entries"):
            info = next((e for e in info["entries"] if e), info)
        title = (info.get("title") or "").strip()
        items = dl._ydl_collect_files(info, ydl, output_dir)
    return dl.DownloadResult(items, title)


def download_facebook_video(url: str, output_dir: Path, quality: str, user_id: Optional[int] = None):
    from app import downloader as dl
    original = url
    url = resolve_facebook_url(url)
    candidates = [url]
    try:
        result = _facebook_ydl_video(url, output_dir, quality, user_id)
        if result.items:
            logger.info("Facebook download succeeded via yt-dlp for %s.", url)
            return result
    except Exception as exc:
        logger.warning("yt-dlp failed for Facebook %s (%s); trying Cobalt.", url, str(exc)[:200])
    # Second chance: canonical post URL from the public link preview (share/story links)
    for src in dict.fromkeys([original, url]):
        canon = facebook_canonical_from_preview(src)
        if canon and canon not in candidates:
            candidates.append(canon)
            dl._clear_dir_files(output_dir)
            try:
                result = _facebook_ydl_video(canon, output_dir, quality, user_id)
                if result.items:
                    logger.info("Facebook download succeeded via yt-dlp on canonical URL %s (from %s).", canon, src)
                    return result
            except Exception as exc:
                logger.info("yt-dlp failed for canonical Facebook URL %s (%s).", canon, str(exc)[:200])
    dl._clear_dir_files(output_dir)
    url = candidates[-1]
    try:
        path, title = dl._cobalt_video_with_stepdown(url, output_dir, quality)
        logger.info("Facebook download succeeded via Cobalt for %s.", url)
        return dl._single(path, title or "")
    except Exception as exc:
        logger.info("Cobalt fallback failed for Facebook %s: %s", url, str(exc)[:200])
        dl._reraise_if_cobalt_rate_limited(url, exc)
    raise RuntimeError("Facebook download failed via yt-dlp and Cobalt.")


def download_facebook_audio(url: str, output_dir: Path, as_voice: bool, user_id: Optional[int] = None) -> tuple[Path, str]:
    from app import downloader as dl
    url = resolve_facebook_url(url)
    codec = "opus" if as_voice else "mp3"
    ext = ".opus" if as_voice else ".mp3"
    opts = {
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "max_filesize": dl.effective_source_max_bytes(),
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": codec, "preferredquality": "64" if as_voice else "192"}],
    }
    dl._apply_common_opts(opts, user_id)
    import yt_dlp
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise RuntimeError("no info")
            if info.get("entries"):
                info = next((e for e in info["entries"] if e), info)
            title = (info.get("title") or "").strip()
            path = dl._find_downloaded_file(info, ydl, output_dir, preferred_ext=ext)
        if as_voice and path.suffix.lower() != ".ogg":
            ogg = output_dir / f"{path.stem}.ogg"
            subprocess.run(["ffmpeg", "-y", "-i", str(path), "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", str(ogg)],
                           capture_output=True, text=True, check=True, timeout=300)
            path = ogg
        return path, title
    except Exception as exc:
        logger.warning("yt-dlp failed for Facebook audio %s (%s); trying Cobalt.", url, str(exc)[:200])
    dl._clear_dir_files(output_dir)
    try:
        path, title = dl._cobalt_fetch(url, output_dir, "audio", "audio", rounds=2)
        return dl._convert_audio(path, output_dir, as_voice), title
    except Exception as exc:
        logger.info("Cobalt audio fallback failed for Facebook %s: %s", url, str(exc)[:200])
        dl._reraise_if_cobalt_rate_limited(url, exc)
    # last resort: download the video and extract its audio
    dl._clear_dir_files(output_dir)
    result = download_facebook_video(url, output_dir, "best", user_id)
    vids = [i for i in result.items if i.kind == "video"]
    if not vids:
        raise dl.PhotoOnlyError(url)
    return dl._convert_audio(vids[0].path, output_dir, as_voice), result.title


# ---------------------------------------------------------------------------
# Pinterest
# ---------------------------------------------------------------------------
def pinterest_pin_id(url: str) -> Optional[str]:
    try:
        path = urllib.parse.urlsplit(url if "://" in url else "https://" + url).path or ""
    except ValueError:
        return None
    m = _PIN_ID_RE.search(path)
    return m.group(1) if m else None


def resolve_pinterest_url(url: str) -> str:
    """Resolve pin.it short links and normalize regional Pinterest URLs to https://www.pinterest.com/pin/<id>/."""
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    if is_pin_it_url(url):
        try:
            final = _follow_redirects(url)
            logger.info("pin.it short link resolved: %s -> %s", url, final)
            url = final
        except Exception as exc:
            logger.info("pin.it short link could not be resolved (%s): %s", type(exc).__name__, url)
    pid = pinterest_pin_id(url)
    if pid:
        return f"https://www.pinterest.com/pin/{pid}/"
    return url


def _pin_api(pid: str) -> Optional[dict]:
    q = urllib.parse.urlencode({"data": json.dumps({"options": {"id": pid, "field_set_key": "unauth_react_main_pin"}})})
    try:
        _, body = _fetch(
            f"https://www.pinterest.com/resource/PinResource/get/?{q}",
            headers={"X-Pinterest-PWS-Handler": "www/[username].js", "Accept": "application/json"},
        )
        data = (json.loads(body.decode("utf-8", "replace")).get("resource_response") or {}).get("data")
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.info("Pinterest PinResource failed for %s: %s", pid, str(exc)[:150])
        return None


def _video_list_formats(video_list: dict) -> list:
    out = []
    for key, fmt in (video_list or {}).items():
        if not isinstance(fmt, dict):
            continue
        u = fmt.get("url")
        if not u or not isinstance(u, str):
            continue
        if u.split("?")[0].lower().endswith(".m3u8") or "hls" in str(key).lower():
            out.append({"url": u, "height": int(fmt.get("height") or 0), "width": int(fmt.get("width") or 0), "hls": True})
        elif u.split("?")[0].lower().endswith(".mp4"):
            out.append({"url": u, "height": int(fmt.get("height") or 0), "width": int(fmt.get("width") or 0), "hls": False})
    return out


def _pin_videos_from_api(data: dict) -> list:
    formats = _video_list_formats(((data.get("videos") or {}).get("video_list")) or {})
    story = data.get("story_pin_data") or {}
    for page in story.get("pages") or []:
        for block in (page or {}).get("blocks") or []:
            vid = (block or {}).get("video") or {}
            formats.extend(_video_list_formats(vid.get("video_list") or {}))
    return formats


def _pick_video(formats: list, quality: str) -> Optional[dict]:
    mp4 = [f for f in formats if not f["hls"]]
    pool = mp4 or [f for f in formats if f["hls"]]
    if not pool:
        return None
    if quality in {"360", "480", "720", "1080"}:
        limit = 360 if quality in {"360", "480"} else int(quality)
        # vertical videos: quality means the shorter side; compare against the smaller dimension when known
        def short(f):
            w, h = f.get("width") or 0, f.get("height") or 0
            return min(w, h) if w and h else (h or w)
        fits = [f for f in pool if short(f) and short(f) <= limit]
        if fits:
            return max(fits, key=short)
        known = [f for f in pool if short(f)]
        if known:
            return min(known, key=short)
    return max(pool, key=lambda f: f["height"])


def _pin_images_from_api(data: dict) -> list:
    urls = []
    carousel = data.get("carousel_data") or {}
    for slot in carousel.get("carousel_slots") or []:
        orig = ((slot or {}).get("images") or {}).get("orig") or {}
        if orig.get("url"):
            urls.append(orig["url"])
    if urls:
        return urls
    orig = (data.get("images") or {}).get("orig") or {}
    if orig.get("url"):
        return [orig["url"]]
    return []


_OG_IMAGE_RE = re.compile(r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']', re.IGNORECASE)
_OG_IMAGE_RE2 = re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']og:image["\']', re.IGNORECASE)
_OG_VIDEO_RE = re.compile(r'<meta[^>]+(?:property|name)=["\']og:video(?::url|:secure_url)?["\'][^>]*content=["\']([^"\']+)["\']', re.IGNORECASE)
_MP4_RE = re.compile(r'https://v\d?\.pinimg\.com/[^"\\\s]+?\.mp4')
_HLS_RE = re.compile(r'https://v\d?\.pinimg\.com/[^"\\\s]+?\.m3u8')
_TITLE_RE = re.compile(r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]*content=["\']([^"\']*)["\']', re.IGNORECASE)


def _pin_from_html(pid: str) -> dict:
    """Fallback parser of the public pin page: returns {'videos': [...], 'images': [...], 'title': str}."""
    out = {"videos": [], "images": [], "title": ""}
    try:
        _, body = _fetch(f"https://www.pinterest.com/pin/{pid}/", headers={"Accept": "text/html"})
    except Exception as exc:
        logger.info("Pinterest page fetch failed for %s: %s", pid, str(exc)[:150])
        return out
    page = body.decode("utf-8", "replace")
    text = page.replace("\\u002F", "/").replace("\\/", "/")
    for u in dict.fromkeys(_MP4_RE.findall(text)):
        m = re.search(r"/(\d{3,4})p/", u)
        out["videos"].append({"url": html_lib.unescape(u), "height": int(m.group(1)) if m else 0, "hls": False})
    for u in dict.fromkeys(_HLS_RE.findall(text)):
        out["videos"].append({"url": html_lib.unescape(u), "height": 0, "hls": True})
    for m in _OG_VIDEO_RE.finditer(page):
        u = html_lib.unescape(m.group(1))
        if u.split("?")[0].lower().endswith(".mp4"):
            out["videos"].append({"url": u, "height": 0, "hls": False})
    # ld+json "image" is the pin's own original image
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.DOTALL):
        try:
            ld = json.loads(m.group(1))
        except Exception:
            continue
        img = ld.get("image") if isinstance(ld, dict) else None
        if isinstance(img, dict):
            img = img.get("url")
        if isinstance(img, list) and img:
            img = img[0]
        if isinstance(img, str) and "pinimg.com" in img:
            out["images"].append(img)
            break
    if not out["images"]:
        m = _OG_IMAGE_RE.search(page) or _OG_IMAGE_RE2.search(page)
        if m:
            og = html_lib.unescape(m.group(1))
            # upgrade /736x/ to /originals/ when the original exists
            cand = re.sub(r"i\.pinimg\.com/\d+x/", "i.pinimg.com/originals/", og)
            out["images"].append(cand)
            if cand != og:
                out["images"].append(og)
    tm = _TITLE_RE.search(page)
    if tm:
        out["title"] = html_lib.unescape(tm.group(1)).strip()
    return out


def _download_to(url: str, dest: Path, referer: str = "https://www.pinterest.com/") -> Path:
    from app import downloader as dl
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Referer": referer, "Accept": "*/*"})
    total = 0
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=120) as resp, dest.open("wb") as fh:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > dl.effective_source_max_bytes():
                raise RuntimeError("Pinterest media exceeds max source size")
            fh.write(chunk)
    if total < 100:
        dest.unlink(missing_ok=True)
        raise RuntimeError("Pinterest media is empty")
    return dest


def _sniff_ext(path: Path) -> str:
    head = path.read_bytes()[:16]
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head.startswith(b"GIF8"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:8] == b"ftyp":
        return ".mp4"
    return path.suffix.lower()


def _gif_is_animated(path: Path) -> bool:
    try:
        res = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
                              "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=60)
        return int((res.stdout or "1").strip().split(",")[0] or 1) > 1
    except Exception:
        return True


def _gif_to_mp4(path: Path, output_dir: Path) -> Path:
    out = output_dir / f"{path.stem}_gif.mp4"
    subprocess.run(["ffmpeg", "-y", "-i", str(path), "-movflags", "+faststart", "-pix_fmt", "yuv420p",
                    "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-crf", "20", str(out)],
                   capture_output=True, text=True, check=True, timeout=300)
    return out


def _hls_to_mp4(url: str, output_dir: Path, pid: str) -> Path:
    out = output_dir / f"pinterest_{pid}.mp4"
    from app.security import is_public_http_url
    if not is_public_http_url(url):
        raise RuntimeError("unsafe HLS URL")
    pid = re.sub(r"[^A-Za-z0-9_-]", "", str(pid)) or "pin"
    subprocess.run(["ffmpeg", "-y", "-protocol_whitelist", "http,https,tcp,tls,crypto", "-user_agent", _UA, "-i", url, "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    "-movflags", "+faststart", str(out)], capture_output=True, text=True, check=True, timeout=600)
    return out


def _image_item(path: Path, output_dir: Path):
    """Return a MediaItem: photo for still images, video (mp4) for animated GIFs."""
    from app import downloader as dl
    ext = _sniff_ext(path)
    if path.suffix.lower() != ext:
        new = path.with_suffix(ext)
        path.replace(new)
        path = new
    if ext == ".gif" and _gif_is_animated(path):
        try:
            return dl.MediaItem(_gif_to_mp4(path, output_dir), "video")
        except Exception as exc:
            logger.info("GIF -> MP4 conversion failed (%s); sending GIF as document.", type(exc).__name__)
            return dl.MediaItem(path, "video")
    if ext == ".webp":
        jpg = dl._threads_webp_to_jpeg(path)
        if jpg:
            path = jpg
    return dl.MediaItem(path, "photo")


def _pinterest_media(url: str) -> dict:
    """Resolve and inspect a pin. Returns {'pid', 'url', 'videos', 'images', 'title'}."""
    resolved = resolve_pinterest_url(url)
    pid = pinterest_pin_id(resolved)
    info = {"pid": pid, "url": resolved, "videos": [], "images": [], "title": ""}
    if not pid:
        return info
    data = _pin_api(pid)
    if data:
        info["videos"] = _pin_videos_from_api(data)
        info["images"] = _pin_images_from_api(data)
        info["title"] = (data.get("title") or data.get("grid_title") or data.get("seo_title") or "").strip()
    if not info["videos"] and not info["images"]:
        html_info = _pin_from_html(pid)
        # HTML pages also list related pins' videos; only trust HTML videos if the pin is marked video
        info["videos"] = html_info["videos"]
        info["images"] = html_info["images"]
        info["title"] = info["title"] or html_info["title"]
    return info


def download_pinterest_video(url: str, output_dir: Path, quality: str, user_id: Optional[int] = None):
    """Video pin -> video; GIF pin -> MP4 video; image pin -> photo (same as Instagram photo posts)."""
    from app import downloader as dl
    info = _pinterest_media(url)
    pid = info["pid"] or "pin"
    chosen = _pick_video(info["videos"], quality)
    if chosen:
        try:
            if chosen["hls"]:
                path = _hls_to_mp4(chosen["url"], output_dir, pid)
            else:
                path = _download_to(chosen["url"], output_dir / f"pinterest_{pid}.mp4")
            logger.info("Pinterest video downloaded directly for pin %s.", pid)
            return dl._single(path, info["title"])
        except Exception as exc:
            logger.info("Pinterest direct video download failed for %s: %s", pid, str(exc)[:150])
    if info["videos"] or not info["images"]:
        # video pin whose direct download failed, or pin data unavailable: yt-dlp then Cobalt
        try:
            res = _facebook_ydl_video(info["url"], output_dir, quality, user_id)
            if res.items and not res.photos_only:
                logger.info("Pinterest video downloaded via yt-dlp for pin %s.", pid)
                return res
        except Exception as exc:
            logger.info("yt-dlp failed for Pinterest %s: %s", info["url"], str(exc)[:150])
        dl._clear_dir_files(output_dir)
        if info["videos"] or not info["images"]:
            try:
                path, title = dl._cobalt_video_with_stepdown(info["url"], output_dir, quality)
                logger.info("Pinterest video downloaded via Cobalt for pin %s.", pid)
                return dl._single(path, title or info["title"])
            except Exception as exc:
                logger.info("Cobalt failed for Pinterest %s: %s", info["url"], str(exc)[:150])
                if info["videos"]:
                    dl._reraise_if_cobalt_rate_limited(info["url"], exc)
            dl._clear_dir_files(output_dir)
    items = []
    for idx, img in enumerate(info["images"]):
        try:
            p = _download_to(img, output_dir / f"pinterest_{pid}_{idx + 1}.img")
        except Exception as exc:
            logger.info("Pinterest image download failed %s: %s", img, str(exc)[:120])
            continue
        items.append(_image_item(p, output_dir))
    if items:
        logger.info("Pinterest image/GIF pin %s delivered (%d item(s): %s).", pid, len(items), ",".join(i.kind for i in items))
        return dl.DownloadResult(items, info["title"])
    raise RuntimeError("Pinterest download failed.")


def download_pinterest_audio(url: str, output_dir: Path, as_voice: bool, user_id: Optional[int] = None) -> tuple[Path, str]:
    from app import downloader as dl
    result = download_pinterest_video(url, output_dir, "best", user_id)
    vids = [i for i in result.items if i.kind == "video"]
    if not vids:
        raise dl.PhotoOnlyError(url)
    try:
        return dl._convert_audio(vids[0].path, output_dir, as_voice), result.title
    except subprocess.CalledProcessError:
        raise dl.PhotoOnlyError(url)
