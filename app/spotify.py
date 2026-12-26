"""Spotify single-track support (free, no API key).

Spotify audio is DRM-protected, so the bot never downloads from Spotify itself:
  1. the public link is recognised and normalised to https://open.spotify.com/track/<id>
     (spotify.link short links are followed; playlists/albums/artists/episodes are rejected politely);
  2. title, artist(s), cover art and duration are read from Spotify's public embed page
     (fallbacks: oEmbed + Open Graph tags of the public track page);
  3. the official upload is located with a YouTube search (results page ytInitialData, yt-dlp ytsearch fallback);
  4. the audio is fetched through the existing YouTube Cobalt audio bridge (download_audio);
  5. the Spotify cover + title/artist ID3 tags are embedded with ffmpeg, and a sidecar
     spotify_meta.json lets the sender attach title / performer / thumbnail in Telegram.
"""
from __future__ import annotations

import html
import json
import logging
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

logger = logging.getLogger("tg-downloader-bot.spotify")

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
_CRAWLER_UA = "facebookexternalhit/1.1"
_ID_RE = r"[A-Za-z0-9]{22}"
_SPOTIFY_HOSTS = {"open.spotify.com", "play.spotify.com", "spotify.com", "www.spotify.com"}
_SHORT_HOSTS = {"spotify.link", "spotify.app.link"}
_PATH_RE = re.compile(
    r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(?:embed/)?(track|playlist|album|artist|episode|show)/(" + _ID_RE + r")",
    re.IGNORECASE,
)
_URI_RE = re.compile(r"^spotify:(track|playlist|album|artist|episode|show):(" + _ID_RE + r")$", re.IGNORECASE)
SPOTIFY_URI_SEARCH_RE = re.compile(
    r"spotify:(?:track|playlist|album|artist|episode|show):" + _ID_RE, re.IGNORECASE
)
META_FILE = "spotify_meta.json"


class SpotifyUnsupportedError(RuntimeError):
    """لینک اسپاتیفای هست ولی تک‌آهنگ نیست (پلی‌لیست، آلبوم، هنرمند، اپیزود یا پادکست)."""

    def __init__(self, kind: str = "") -> None:
        super().__init__(f"unsupported spotify link type: {kind or 'unknown'}")
        self.kind = kind


class SpotifyNotFoundError(RuntimeError):
    """آهنگ پیدا نشد یا نسخهٔ قابل دانلودی در یوتیوب نبود."""


@dataclass
class SpotifyTrack:
    track_id: str
    title: str
    artist: str
    cover_url: str = ""
    duration: Optional[int] = None  # seconds


def _host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def is_spotify_url(url: str) -> bool:
    url = (url or "").strip()
    if _URI_RE.match(url):
        return True
    host = _host(url)
    return host in _SPOTIFY_HOSTS or host in _SHORT_HOSTS


def is_spotify_short_url(url: str) -> bool:
    return _host(url) in _SHORT_HOSTS


def _spotify_kind_and_id(url: str) -> tuple[Optional[str], Optional[str]]:
    url = (url or "").strip()
    m = _URI_RE.match(url)
    if m:
        return m.group(1).lower(), m.group(2)
    if _host(url) not in _SPOTIFY_HOSTS:
        return None, None
    try:
        path = urllib.parse.urlsplit(url).path or "/"
    except ValueError:
        return None, None
    m = _PATH_RE.match(path)
    if not m:
        return None, None
    return m.group(1).lower(), m.group(2)


def resolve_spotify_short_url(url: str, timeout: float = 15) -> str:
    """spotify.link/... -> آدرس نهایی open.spotify.com (با دنبال کردن ریدایرکت‌ها)."""
    if not is_spotify_short_url(url):
        return url
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
            final = resp.geturl()
    except urllib.error.HTTPError as exc:
        final = exc.geturl() if hasattr(exc, "geturl") else ""
    except Exception as exc:
        logger.info("Spotify short link resolve failed: %s", type(exc).__name__)
        return url
    if final and _host(final) in _SPOTIFY_HOSTS:
        logger.info("Resolved Spotify short link to %s", final.split("?")[0])
        return final
    return url


def spotify_track_id(url: str) -> Optional[str]:
    """شناسهٔ تک‌آهنگ؛ برای پلی‌لیست/آلبوم/... خطای SpotifyUnsupportedError می‌دهد."""
    kind, sid = _spotify_kind_and_id(url)
    if kind is None:
        return None
    if kind != "track":
        raise SpotifyUnsupportedError(kind)
    return sid


def normalize_spotify_url(url: str, resolve_short: bool = True) -> str:
    """هر شکل لینک تک‌آهنگ -> https://open.spotify.com/track/<id> (بدون ?si= و ...).

    لینک‌های غیر اسپاتیفای یا لینک کوتاهِ حل‌نشده بدون تغییر برمی‌گردند.
    برای پلی‌لیست/آلبوم/هنرمند/اپیزود SpotifyUnsupportedError پرتاب می‌شود.
    """
    work = (url or "").strip()
    if resolve_short and is_spotify_short_url(work):
        work = resolve_spotify_short_url(work)
    tid = spotify_track_id(work)
    if tid:
        return f"https://open.spotify.com/track/{tid}"
    return url


def prepare_spotify_url(url: str) -> str:
    """نسخهٔ همگام برای هندلر: لینک را حل و نرمال می‌کند؛ اگر تک‌آهنگ نبود خطا می‌دهد."""
    normalized = normalize_spotify_url(url, resolve_short=True)
    if spotify_track_id(normalized) is None:
        # لینک کوتاه حل نشد یا مسیر ناشناخته (مثلاً صفحهٔ اصلی)
        raise SpotifyNotFoundError(url)
    return normalized


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------

def _get(url: str, ua: str = _UA, timeout: float = 15) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9", "Accept": "*/*"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
        return resp.read()


_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)<\/script>', re.DOTALL)


def parse_spotify_embed(page: str, track_id: str = "") -> Optional[SpotifyTrack]:
    m = _NEXT_DATA_RE.search(page or "")
    if not m:
        return None
    try:
        data = json.loads(html.unescape(m.group(1)))
        entity = data["props"]["pageProps"]["state"]["data"]["entity"]
    except Exception:
        return None
    if not isinstance(entity, dict):
        return None
    if entity.get("type") and entity.get("type") != "track":
        return None
    title = (entity.get("title") or entity.get("name") or "").strip()
    artists = []
    for a in entity.get("artists") or []:
        name = (a.get("name") if isinstance(a, dict) else str(a)) or ""
        if name.strip():
            artists.append(name.strip())
    if not artists and entity.get("subtitle"):
        artists.append(str(entity["subtitle"]).strip())
    images = ((entity.get("visualIdentity") or {}).get("image")) or []
    if not images:
        images = ((entity.get("coverArt") or {}).get("sources")) or []
    cover = ""
    best = -1
    for img in images:
        if not isinstance(img, dict) or not img.get("url"):
            continue
        size = int(img.get("maxWidth") or img.get("width") or 0)
        if size >= best:
            best, cover = size, img["url"]
    duration = None
    if entity.get("duration"):
        try:
            duration = int(round(int(entity["duration"]) / 1000))
        except (TypeError, ValueError):
            duration = None
    if not title:
        return None
    return SpotifyTrack(track_id, title, ", ".join(artists), cover, duration)


def parse_spotify_oembed(payload: str) -> dict:
    try:
        data = json.loads(payload)
    except Exception:
        return {}
    return {
        "title": (data.get("title") or "").strip(),
        "cover_url": (data.get("thumbnail_url") or "").strip(),
    }


_META_TAG_RE = re.compile(r"<meta\s+[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r'([a-zA-Z:_-]+)\s*=\s*"([^"]*)"')


def parse_spotify_og(page: str) -> dict:
    tags: dict[str, str] = {}
    for tag in _META_TAG_RE.findall(page or ""):
        attrs = {k.lower(): v for k, v in _ATTR_RE.findall(tag)}
        key = attrs.get("property") or attrs.get("name")
        if key and "content" in attrs:
            tags.setdefault(key.lower(), html.unescape(attrs["content"]))
    title = tags.get("og:title", "").strip()
    desc = tags.get("og:description", "").strip()
    artist = ""
    if desc:
        # "Rick Astley · Whenever You Need Somebody · Song · 1987"
        artist = desc.split("·")[0].strip()
    duration = None
    if tags.get("music:duration"):
        try:
            duration = int(tags["music:duration"])
        except ValueError:
            duration = None
    return {"title": title, "artist": artist, "cover_url": tags.get("og:image", "").strip(), "duration": duration}


def fetch_spotify_metadata(track_id: str) -> SpotifyTrack:
    track_url = f"https://open.spotify.com/track/{track_id}"
    try:
        page = _get(f"https://open.spotify.com/embed/track/{track_id}").decode("utf-8", "replace")
        meta = parse_spotify_embed(page, track_id)
        if meta and meta.title and meta.artist:
            return meta
    except Exception as exc:
        logger.info("Spotify embed metadata failed for %s: %s", track_id, type(exc).__name__)

    title = artist = cover = ""
    duration = None
    try:
        oe = parse_spotify_oembed(
            _get("https://open.spotify.com/oembed?url=" + urllib.parse.quote(track_url, safe="")).decode("utf-8", "replace")
        )
        title, cover = oe.get("title", ""), oe.get("cover_url", "")
    except Exception as exc:
        logger.info("Spotify oEmbed failed for %s: %s", track_id, type(exc).__name__)
    try:
        og = parse_spotify_og(_get(track_url, ua=_CRAWLER_UA).decode("utf-8", "replace"))
        title = title or og.get("title", "")
        artist = og.get("artist", "")
        cover = cover or og.get("cover_url", "")
        duration = og.get("duration")
    except Exception as exc:
        logger.info("Spotify OG metadata failed for %s: %s", track_id, type(exc).__name__)
    if not title:
        raise SpotifyNotFoundError(track_id)
    return SpotifyTrack(track_id, title, artist, cover, duration)


# ---------------------------------------------------------------------------
# YouTube search
# ---------------------------------------------------------------------------

def _parse_length(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    parts = text.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    secs = 0
    for n in nums:
        secs = secs * 60 + n
    return secs


def _walk_video_renderers(obj):
    if isinstance(obj, dict):
        if "videoRenderer" in obj and isinstance(obj["videoRenderer"], dict):
            yield obj["videoRenderer"]
        for v in obj.values():
            yield from _walk_video_renderers(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_video_renderers(v)


def parse_youtube_search(page: str) -> list[dict]:
    """نتایج videoRenderer صفحهٔ جستجوی یوتیوب: [{id, title, channel, duration}]."""
    marker = "var ytInitialData = "
    i = (page or "").find(marker)
    if i < 0:
        marker = "ytInitialData = "
        i = (page or "").find(marker)
        if i < 0:
            return []
    try:
        data, _ = json.JSONDecoder().raw_decode(page[i + len(marker):])
    except ValueError:
        return []
    out = []
    seen = set()
    for v in _walk_video_renderers(data):
        vid = v.get("videoId")
        if not vid or vid in seen:
            continue
        seen.add(vid)
        title = "".join(r.get("text", "") for r in (v.get("title") or {}).get("runs", [])) or (v.get("title") or {}).get("simpleText", "")
        channel = "".join(r.get("text", "") for r in (v.get("ownerText") or {}).get("runs", []))
        length = _parse_length((v.get("lengthText") or {}).get("simpleText"))
        badges = " ".join(
            str((b.get("metadataBadgeRenderer") or {}).get("label", "")) for b in v.get("badges", []) or []
        )
        out.append({"id": vid, "title": title, "channel": channel, "duration": length, "badges": badges})
    return out


_BAD_WORDS = ("karaoke", "instrumental", "cover", "remix", "slowed", "sped up", "nightcore", "8d audio",
              "reaction", "live", "tutorial", "1 hour", "10 hours", "loop")


def _norm(s: str) -> str:
    return re.sub(r"[^\w\s]", " ", (s or "").lower())


def pick_best_youtube(results: list[dict], title: str, artist: str, duration: Optional[int]) -> Optional[str]:
    best_id, best_score = None, float("-inf")
    title_words = [w for w in _norm(title).split() if len(w) > 1]
    first_artist = _norm((artist or "").split(",")[0]).strip()
    for rank, r in enumerate(results):
        vid_title = _norm(r.get("title", ""))
        channel = (r.get("channel") or "").strip()
        length = r.get("duration")
        if length is None:
            continue  # live / upcoming / shorts shelf without length
        if length < 30 or length > 20 * 60:
            continue
        score = -rank * 0.5
        if title_words:
            hit = sum(1 for w in title_words if w in vid_title.split() or w in vid_title)
            score += 4.0 * hit / len(title_words)
        if first_artist and (first_artist in vid_title or first_artist in _norm(channel)):
            score += 3.0
        if channel.lower().endswith(" - topic"):
            score += 3.0
        if "official audio" in vid_title:
            score += 2.0
        elif "official" in vid_title:
            score += 0.8
        for bad in _BAD_WORDS:
            if bad in vid_title and bad not in _norm(title):
                score -= 3.0
        if duration:
            diff = abs(length - duration)
            if diff <= 5:
                score += 3.0
            elif diff <= 15:
                score += 1.5
            elif diff > 60:
                score -= 4.0
        if score > best_score:
            best_id, best_score = r["id"], score
    if best_id is None and results:
        # همه بدون مدت بودند؛ اولین نتیجه
        best_id = results[0]["id"]
    return best_id


def search_youtube_html(query: str) -> list[dict]:
    url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query) + "&hl=en"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9", "Cookie": "CONSENT=YES+1"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=12) as resp:
        page = resp.read().decode("utf-8", "replace")
    return parse_youtube_search(page)


def search_youtube_ytdlp(query: str, limit: int = 6) -> list[dict]:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True, "noplaylist": True,
            "socket_timeout": 15}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        if not e or not e.get("id"):
            continue
        dur = e.get("duration")
        out.append({
            "id": e["id"],
            "title": e.get("title") or "",
            "channel": e.get("channel") or e.get("uploader") or "",
            "duration": int(dur) if dur else None,
        })
    return out


def find_youtube_for_track(meta: SpotifyTrack) -> str:
    artist = meta.artist or ""
    queries = [f"{artist} - {meta.title} official audio".strip(" -"), f"{artist} {meta.title} audio".strip()]
    for query in queries:
        results: list[dict] = []
        try:
            results = search_youtube_html(query)
        except Exception as exc:
            logger.info("YouTube HTML search failed (%s): %s", query, type(exc).__name__)
        if not results:
            try:
                results = search_youtube_ytdlp(query)
            except Exception as exc:
                logger.info("yt-dlp search fallback failed (%s): %s", query, str(exc)[:150])
        vid = pick_best_youtube(results, meta.title, artist, meta.duration)
        if vid:
            logger.info("Spotify %s -> YouTube %s (%d candidates)", meta.track_id, vid, len(results))
            return f"https://www.youtube.com/watch?v={vid}"
    raise SpotifyNotFoundError(meta.track_id)


# ---------------------------------------------------------------------------
# Cover art + tagging
# ---------------------------------------------------------------------------

def _download_cover(cover_url: str, output_dir: Path) -> Optional[Path]:
    if not cover_url:
        return None
    try:
        data = _get(cover_url, timeout=20)
    except Exception as exc:
        logger.info("Spotify cover download failed: %s", type(exc).__name__)
        return None
    if len(data) < 500:
        return None
    raw = output_dir / "spotify_cover_raw"
    raw.write_bytes(data)
    cover = output_dir / "spotify_cover.jpg"
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(raw), "-frames:v", "1", "-q:v", "2", str(cover)],
            capture_output=True, check=True, timeout=60,
        )
    except Exception:
        if data[:3] == b"\xff\xd8\xff":
            cover.write_bytes(data)
        else:
            return None
    return cover if cover.is_file() and cover.stat().st_size > 0 else None


def _make_telegram_thumb(cover: Path, output_dir: Path) -> Optional[Path]:
    """تامبنیل تلگرام برای sendAudio: JPEG حداکثر ۳۲۰×۳۲۰ و کمتر از ۲۰۰ کیلوبایت."""
    thumb = output_dir / "spotify_thumb.jpg"
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(cover), "-frames:v", "1",
             "-vf", "scale=320:320:force_original_aspect_ratio=decrease", "-q:v", "4", str(thumb)],
            capture_output=True, check=True, timeout=60,
        )
    except Exception:
        return None
    if thumb.is_file() and 0 < thumb.stat().st_size < 200 * 1024:
        return thumb
    return None


def _ensure_mp3(src: Path, output_dir: Path) -> Path:
    if src.suffix.lower() == ".mp3":
        return src
    out = output_dir / "spotify_audio.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(out)],
        capture_output=True, check=True, timeout=300,
    )
    return out


def tag_mp3(src: Path, output_dir: Path, title: str, artist: str, cover: Optional[Path]) -> Path:
    out = output_dir / "spotify_tagged.mp3"
    base = ["ffmpeg", "-y", "-i", str(src)]
    meta = ["-metadata", f"title={title}", "-metadata", f"artist={artist}", "-id3v2_version", "3"]
    if cover:
        cmd = base + ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-c:a", "copy", "-c:v", "mjpeg",
                      "-disposition:v", "attached_pic"] + meta + [str(out)]
    else:
        cmd = base + ["-map", "0:a", "-c:a", "copy"] + meta + [str(out)]
    try:
        subprocess.run(cmd, capture_output=True, check=True, timeout=120)
        if out.is_file() and out.stat().st_size > 0:
            return out
    except Exception as exc:
        logger.info("Spotify tagging with cover failed (%s); retrying without cover.", type(exc).__name__)
    if cover:
        cmd = base + ["-map", "0:a", "-c:a", "copy"] + meta + [str(out)]
        try:
            subprocess.run(cmd, capture_output=True, check=True, timeout=120)
            if out.is_file() and out.stat().st_size > 0:
                return out
        except Exception:
            pass
    return src


def load_spotify_meta(directory: Path) -> Optional[dict]:
    p = Path(directory) / META_FILE
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def download_spotify_track(url: str, output_dir: Path, as_voice: bool, user_id: Optional[int] = None) -> tuple[Path, str]:
    from app.downloader import download_audio

    normalized = normalize_spotify_url(url, resolve_short=True)
    track_id = spotify_track_id(normalized)
    if not track_id:
        raise SpotifyNotFoundError(url)
    meta = fetch_spotify_metadata(track_id)
    logger.info("Spotify track %s: %s - %s", track_id, meta.artist, meta.title)
    yt_url = find_youtube_for_track(meta)
    src, _yt_title = download_audio(yt_url, output_dir, as_voice=False, user_id=user_id)

    cover = _download_cover(meta.cover_url, output_dir)
    display_title = meta.title
    if as_voice:
        from app.downloader import _convert_audio
        path = _convert_audio(src, output_dir, True)
        thumb = None
    else:
        mp3 = _ensure_mp3(src, output_dir)
        path = tag_mp3(mp3, output_dir, meta.title, meta.artist, cover)
        thumb = _make_telegram_thumb(cover, output_dir) if cover else None

    sidecar = {
        "title": display_title,
        "artist": meta.artist,
        "thumb": str(thumb) if thumb else "",
        "track_id": track_id,
    }
    (output_dir / META_FILE).write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
    label = f"{meta.artist} - {meta.title}" if meta.artist else meta.title
    return path, label
