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
              "reaction", "live", "tutorial", "1 hour", "10 hours", "loop", "version")


def _norm(s: str) -> str:
    return re.sub(r"[^\w\s]", " ", (s or "").lower())


def score_youtube_results(results: list[dict], title: str, artist: str, duration: Optional[int]) -> list[tuple[float, dict]]:
    """نتایج دارای مدت را امتیاز می‌دهد و از بهترین به بدترین مرتب برمی‌گرداند: [(score, result)]."""
    scored: list[tuple[float, dict]] = []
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
        scored.append((score, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


def pick_best_youtube(results: list[dict], title: str, artist: str, duration: Optional[int]) -> Optional[str]:
    scored = score_youtube_results(results, title, artist, duration)
    if scored:
        return scored[0][1]["id"]
    if results:
        # همه بدون مدت بودند؛ اولین نتیجه
        return results[0]["id"]
    return None


def _title_matches(candidate_title: str, title: str) -> bool:
    """آیا عنوان نتیجه، نام آهنگ اسپاتیفای را دارد؟ (برای اینکه کاندیدای دوم آهنگ دیگری نباشد)"""
    words = [w for w in _norm(title).split() if len(w) > 1]
    if not words:
        return True
    ct = _norm(candidate_title)
    ct_words = set(ct.split())
    hit = sum(1 for w in words if w in ct_words or w in ct)
    return hit / len(words) >= 0.6


def rank_youtube_candidates(results: list[dict], title: str, artist: str, duration: Optional[int],
                            limit: int = 2) -> list[str]:
    """بهترین کاندیداها به ترتیب امتیاز؛ فقط نتایجی که نام آهنگ را دارند (حداکثر limit مورد).
    نسخه‌های ریمیکس/اجرای زنده/اینسترومنتال کنار گذاشته می‌شوند مگر خود آهنگ چنین باشد."""
    out: list[str] = []
    norm_title = _norm(title)
    for score, r in score_youtube_results(results, title, artist, duration):
        vid_title = _norm(r.get("title", ""))
        if not _title_matches(r.get("title", ""), title):
            continue
        if any(bad in vid_title and bad not in norm_title for bad in _BAD_WORDS):
            continue
        if score < 2.0:
            continue
        if r["id"] not in out:
            out.append(r["id"])
        if len(out) >= limit:
            break
    return out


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


def find_youtube_candidates_for_track(meta: SpotifyTrack, limit: int = 2) -> list[str]:
    """تا limit شناسهٔ ویدیوی یوتیوب به ترتیب تناسب (بهترین اول)."""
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
        vids = rank_youtube_candidates(results, meta.title, artist, meta.duration, limit=limit)
        if vids:
            logger.info("Spotify %s -> YouTube %s (%d candidates)", meta.track_id, vids[0], len(results))
            return vids
    return []


def find_youtube_for_track(meta: SpotifyTrack) -> str:
    vids = find_youtube_candidates_for_track(meta, limit=1)
    if vids:
        return f"https://www.youtube.com/watch?v={vids[0]}"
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
    normalized = normalize_spotify_url(url, resolve_short=True)
    track_id = spotify_track_id(normalized)
    if not track_id:
        raise SpotifyNotFoundError(url)
    meta = fetch_spotify_metadata(track_id)
    logger.info("Spotify track %s: %s - %s", track_id, meta.artist, meta.title)
    src = fetch_spotify_source_audio(meta, output_dir)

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


# ---------------------------------------------------------------------------
# Audio sources: YouTube via Cobalt (max 2 candidates, 1 attempt each) -> SoundCloud
# ---------------------------------------------------------------------------
# روی رندر، Cobalt برای بعضی ویدیوها فایل خالی (content-length: 0) برمی‌گرداند و تکرار
# همان ویدیو فقط سهمیهٔ ۵ درخواست در ۱۸۰ ثانیه را مصرف می‌کند و به 429 می‌رسد.
# پس برای هر کاندیدای یوتیوب فقط یک تلاش Cobalt انجام می‌شود و بعد ساندکلود
# (مستقیم با yt-dlp، بدون Cobalt و بدون بررسی ربات یوتیوب) امتحان می‌شود.

_MAX_YT_CANDIDATES = 2
_SC_MIN_SECONDS = 35  # پیش‌نمایش‌های ۳۰ ثانیه‌ای Go+/DRM


def _probe_duration(path: Path) -> Optional[float]:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return float(res.stdout.strip())
    except Exception:
        return None


def _duration_plausible(path: Path, expected: Optional[int]) -> bool:
    dur = _probe_duration(path)
    if dur is None:
        return True
    if dur <= _SC_MIN_SECONDS:
        return False
    if expected and expected > 60 and abs(dur - expected) > max(45, expected * 0.35):
        return False
    return True


def _is_rate_limit_error(exc: BaseException) -> bool:
    return getattr(exc, "code", None) == 429 or "429" in str(exc) or "rate limited" in str(exc).lower()


def _fetch_youtube_candidate_audio(video_id: str, output_dir: Path) -> Path:
    """یک تلاش Cobalt (حالت صدا) برای یک ویدیو؛ بدون تکرار همان ویدیو."""
    from app.downloader import _cobalt_fetch

    sub = output_dir / f"yt_{video_id}"
    sub.mkdir(parents=True, exist_ok=True)
    src, _title = _cobalt_fetch(f"https://www.youtube.com/watch?v={video_id}", sub, "audio", "best", rounds=1)
    dest = output_dir / f"spotify_src_yt_{video_id}{src.suffix.lower() or '.mp3'}"
    src.replace(dest)
    return dest


def search_soundcloud(query: str, limit: int = 5) -> list[dict]:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True,
            "noplaylist": True, "socket_timeout": 15}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        if not e:
            continue
        link = e.get("webpage_url") or e.get("url") or ""
        if not link.startswith("http") or "api.soundcloud.com" in link:
            continue
        dur = e.get("duration")
        out.append({
            "id": str(e.get("id") or link),
            "title": e.get("title") or "",
            "channel": e.get("uploader") or e.get("channel") or "",
            "duration": int(dur) if dur else None,
            "url": link,
        })
    return out


def pick_soundcloud_matches(results: list[dict], title: str, artist: str, duration: Optional[int],
                            limit: int = 2) -> list[dict]:
    """نتایج ساندکلود را فیلتر (پیش‌نمایش <=۳۵ ثانیه، نام آهنگ، ریمیکس/اجرای زنده) و مرتب می‌کند."""
    usable = []
    norm_title = _norm(title)
    for r in results:
        d = r.get("duration")
        if d is not None and d <= _SC_MIN_SECONDS:
            continue
        if not _title_matches(r.get("title", ""), title):
            continue
        vt = _norm(r.get("title", ""))
        if any(bad in vt and bad not in norm_title for bad in _BAD_WORDS):
            continue
        usable.append(r)
    scored = score_youtube_results(usable, title, artist, duration)
    # امتیاز آپلودکنندهٔ خود هنرمند
    artists = [_norm(a).strip() for a in (artist or "").split(",") if a.strip()]
    ranked = []
    for score, r in scored:
        up = _norm(r.get("channel", ""))
        if any(a and a in up for a in artists):
            score += 2.0
        ranked.append((score, r))
    ranked.sort(key=lambda x: x[0], reverse=True)
    return [r for _s, r in ranked[:limit]]


def _download_soundcloud(link: str, output_dir: Path, tag: str) -> Path:
    import yt_dlp

    sub = output_dir / f"sc_{tag}"
    sub.mkdir(parents=True, exist_ok=True)
    opts = {
        "outtmpl": str(sub / "%(id)s.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 2,
        "fragment_retries": 2,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(link, download=True)
    files = [p for p in sub.iterdir() if p.is_file() and p.suffix.lower() in {".mp3", ".m4a", ".opus", ".ogg", ".aac"}]
    if not files:
        raise RuntimeError("soundcloud download produced no audio file")
    src = max(files, key=lambda p: p.stat().st_size)
    dest = output_dir / f"spotify_src_sc_{tag}{src.suffix.lower()}"
    src.replace(dest)
    return dest


def fetch_soundcloud_for_track(meta: SpotifyTrack, output_dir: Path) -> Optional[Path]:
    artist = meta.artist or ""
    query = f"{artist} {meta.title}".strip()
    try:
        results = search_soundcloud(query, 5)
    except Exception as exc:
        logger.info("SoundCloud search failed for Spotify %s: %s", meta.track_id, str(exc)[:150])
        return None
    matches = pick_soundcloud_matches(results, meta.title, artist, meta.duration)
    logger.info("Spotify %s: SoundCloud search returned %d results, %d usable", meta.track_id, len(results), len(matches))
    for i, m in enumerate(matches):
        try:
            path = _download_soundcloud(m["url"], output_dir, str(i))
        except Exception as exc:
            logger.info("SoundCloud download failed for %s: %s", m["url"], str(exc)[:150])
            continue
        if not _duration_plausible(path, meta.duration):
            logger.info("SoundCloud result %s rejected (preview or wrong duration) for Spotify %s", m["url"], meta.track_id)
            path.unlink(missing_ok=True)
            continue
        logger.info("Spotify %s: audio fetched from SoundCloud %s (%s - %s)", meta.track_id, m["url"], m.get("channel"), m.get("title"))
        return path
    return None


def fetch_spotify_source_audio(meta: SpotifyTrack, output_dir: Path) -> Path:
    """صدای آهنگ را پیدا می‌کند: حداکثر ۲ کاندیدای یوتیوب (هر کدام یک تلاش Cobalt)،
    و اگر Cobalt خطا/فایل خالی/429 داد، جستجو و دانلود مستقیم از ساندکلود."""
    from app.downloader import CobaltRateLimitError, _cobalt_rate_limited

    try:
        candidates = find_youtube_candidates_for_track(meta, limit=_MAX_YT_CANDIDATES)
    except Exception as exc:
        logger.info("YouTube candidate search failed for Spotify %s: %s", meta.track_id, str(exc)[:150])
        candidates = []
    rate_limited = False
    for idx, vid in enumerate(candidates[:_MAX_YT_CANDIDATES]):
        try:
            src = _fetch_youtube_candidate_audio(vid, output_dir)
            if not _duration_plausible(src, None):
                raise RuntimeError("youtube candidate audio too short")
            logger.info("Spotify %s: audio fetched from YouTube %s (candidate %d)", meta.track_id, vid, idx + 1)
            return src
        except Exception as exc:
            if _is_rate_limit_error(exc) or _cobalt_rate_limited():
                rate_limited = True
            logger.info(
                "Spotify %s: YouTube candidate %d (%s) failed via Cobalt: %s%s",
                meta.track_id, idx + 1, vid, str(exc)[:150],
                "; skipping remaining YouTube candidates" if rate_limited else "",
            )
            if rate_limited:
                break  # Cobalt محدود شده؛ کاندیدای بعدی هم 429 می‌گیرد -> مستقیم ساندکلود
    logger.info("Spotify %s: trying SoundCloud fallback", meta.track_id)
    sc = fetch_soundcloud_for_track(meta, output_dir)
    if sc:
        return sc
    if rate_limited:
        raise CobaltRateLimitError("cobalt rate limited (HTTP 429) and SoundCloud fallback failed")
    raise SpotifyNotFoundError(meta.track_id)
