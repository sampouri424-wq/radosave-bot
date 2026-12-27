"""Source caption / title capture for delivered downloads.

Metadata that yt-dlp already fetched during the download is recorded (no extra network
requests) in a thread-local slot, then written as a small sidecar file in the download's
temp directory. The sidecar travels with the temp directory, so prefetch-adopted downloads
keep it too. Fallbacks that already know the caption (Threads, TikTok via tikwm, Spotify)
write the sidecar themselves.
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger("tg-downloader-bot.caption")

SIDECAR = ".radosave_source.json"
_tls = threading.local()
_installed = False


def install_ytdlp_capture() -> None:
    """Record info dicts returned by yt-dlp extract_info in the calling thread."""
    global _installed
    if _installed:
        return
    try:
        import yt_dlp
    except Exception:
        return
    original = yt_dlp.YoutubeDL.extract_info

    def extract_info(self, *args, **kwargs):
        info = original(self, *args, **kwargs)
        try:
            if isinstance(info, dict) and getattr(_tls, "active", False):
                _tls.infos.append(info)
        except Exception:
            pass
        return info

    yt_dlp.YoutubeDL.extract_info = extract_info
    _installed = True


def begin_capture() -> None:
    _tls.active = True
    _tls.infos = []


def end_capture() -> list:
    infos = list(getattr(_tls, "infos", []) or [])
    _tls.active = False
    _tls.infos = []
    return infos


def _clean(text) -> str:
    if not isinstance(text, str):
        return ""
    text = html.unescape(text).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _first_entry(info: dict) -> dict:
    if info.get("_type") in {"playlist", "multi_video"} or info.get("entries"):
        for e in info.get("entries") or []:
            if isinstance(e, dict):
                return e
    return info


def source_from_infos(infos: list, url: str) -> dict:
    """Pick {'text', 'title', 'artist'} from captured yt-dlp info dicts."""
    from app.i18n import platform_key_for_url
    platform = platform_key_for_url(url)
    best: dict = {}
    for raw in reversed(infos):
        info = _first_entry(raw)
        title = _clean(info.get("title"))
        desc = _clean(info.get("description"))
        artist = _clean(info.get("artist") or info.get("creator"))
        track = _clean(info.get("track"))
        if platform == "youtube":
            text = title
        elif platform in {"soundcloud", "spotify"}:
            text = track or title
            if not artist:
                artist = _clean(info.get("uploader"))
        elif platform == "instagram":
            # yt-dlp title is "Video by <user>"; the caption is the description
            text = desc
        elif platform == "facebook":
            text = desc or title
        elif platform == "pinterest":
            text = title or desc.lstrip("| ").strip()
            if title and desc and desc.lstrip().startswith("|"):
                text = title
        else:
            text = desc or title
        if text or artist:
            best = {"text": text, "title": track or title, "artist": artist, "platform": platform}
            if text:
                break
    return best


def write_sidecar(output_dir: Path, data: dict) -> None:
    try:
        if not data or not (data.get("text") or data.get("title")):
            return
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / SIDECAR).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        logger.debug("Could not write source caption sidecar: %s", exc)


def read_sidecar(output_dir: Path) -> dict:
    try:
        p = Path(output_dir) / SIDECAR
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def record_source(output_dir: Path, text: str = "", title: str = "", artist: str = "", platform: str = "") -> None:
    """Store a caption learned by a fallback (does not overwrite an existing non-empty caption)."""
    text = _clean(text)
    if not text and not title:
        return
    existing = read_sidecar(output_dir)
    if existing.get("text"):
        return
    write_sidecar(output_dir, {"text": text or _clean(title), "title": _clean(title) or text,
                               "artist": _clean(artist), "platform": platform})


_PLACEHOLDER_RE = re.compile(r"^(Instagram( story)?[ @]|Threads )", re.IGNORECASE)


def finish_capture(output_dir: Path, url: str, fallback_title: str = "") -> None:
    infos = end_capture()
    data = source_from_infos(infos, url) if infos else {}
    if data.get("text"):
        existing = read_sidecar(output_dir)
        if not existing.get("text"):
            write_sidecar(output_dir, data)
        elif data.get("artist") and not existing.get("artist"):
            existing["artist"] = data["artist"]
            write_sidecar(output_dir, existing)
        return
    if read_sidecar(output_dir).get("text"):
        return
    ft = _clean(fallback_title)
    if ft and not _PLACEHOLDER_RE.match(ft):
        from app.i18n import platform_key_for_url
        write_sidecar(output_dir, {"text": ft, "title": ft, "artist": data.get("artist", ""),
                                   "platform": platform_key_for_url(url)})


# ---------------- delivery text ----------------
def _u16len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _u16cut(s: str, limit: int) -> str:
    out = []
    n = 0
    for ch in s:
        w = 2 if ord(ch) > 0xFFFF else 1
        if n + w > limit:
            break
        out.append(ch)
        n += w
    return "".join(out)


def display_text(data: dict, media_type: str) -> str:
    """Text shown to the user: posts -> caption; music/audio -> title (+ artist)."""
    if not data:
        return ""
    platform = data.get("platform") or ""
    text = _clean(data.get("text"))
    title = _clean(data.get("title")) or text
    artist = _clean(data.get("artist"))
    if platform in {"soundcloud", "spotify"} or media_type in {"audio", "voice"}:
        base = title or text
        if artist and artist.lower() not in base.lower():
            return f"{artist} - {base}" if base else artist
        return base
    return text


def compose(promo_caption: str, source: str) -> tuple[str, list]:
    """Return (caption for the media, extra messages with the full source text).

    Source first, promo below. If it doesn't fit in 1024 UTF-16 units, the media keeps the
    promo caption and the full source is sent afterwards (split into <=4096-unit messages).
    """
    source = (source or "").strip()
    if not source:
        return promo_caption, []
    combined = f"{source}\n\n{promo_caption}"
    if _u16len(combined) <= 1024:
        return combined, []
    parts = []
    rest = source
    while rest:
        chunk = _u16cut(rest, 4096)
        if len(chunk) < len(rest):
            cut = max(chunk.rfind("\n"), chunk.rfind(" "))
            if cut > len(chunk) // 2:
                chunk = chunk[:cut]
        parts.append(chunk.strip())
        rest = rest[len(chunk):].strip()
    return promo_caption, [p for p in parts if p]


def audio_tags(data: dict) -> tuple[str, str]:
    if not data:
        return "", ""
    title = _clean(data.get("title")) or _clean(data.get("text"))
    artist = _clean(data.get("artist"))
    return title, artist
