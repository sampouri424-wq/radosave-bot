"""Reddit support (videos with audio, GIFs, direct i.redd.it images, links to other supported sites).

Reddit blocks datacenter IPs on www.reddit.com / old.reddit.com / JSON endpoints (HTTP 403
"blocked by network security"), and yt-dlp's Reddit extractor needs the same JSON.
What still works from a server (checked 27 Dec 2026):
- https://www.redditmedia.com/mediaembed/<post id>: the public embed player page of a video/GIF
  post. It exposes the v.redd.it video id, the DASH manifest and (for link posts) the embedded
  external player (YouTube, Streamable, ...).
- https://v.redd.it/<video id>/DASHPlaylist.mpd and the progressive DASH_*.mp4 files
  (video-only) plus the separate audio file (DASH_AUDIO_128.mp4 or "audio").
- https://i.redd.it/<file>: original images.
- Cobalt (api.cobalt.liubquanti.click) as a fallback for video posts.
So: video posts are fetched as separate DASH video + audio files (in parallel) and merged with
ffmpeg "-c copy" (no re-encoding). Image/gallery post pages cannot be read from a server; direct
i.redd.it links are delivered as photos.
"""
from __future__ import annotations

import html as html_lib
import logging
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

logger = logging.getLogger("tg-downloader-bot.reddit")

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_REDDIT_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*reddit\.com$", re.IGNORECASE)
_MEDIA_HOSTS = {"redd.it", "v.redd.it", "i.redd.it", "preview.redd.it"}
_POST_ID_RE = re.compile(r"/(?:comments|gallery)/([a-z0-9]{4,10})(?:[/.?#]|$)", re.IGNORECASE)
_SHARE_RE = re.compile(r"/s/[A-Za-z0-9]+/?(?:[?#]|$)", re.IGNORECASE)
_VIDEO_ID_RE = re.compile(r"v\.redd\.it/([a-z0-9]+)", re.IGNORECASE)


from app.downloader import RedditMediaUnavailableError  # noqa: E402,F401


def _split(url: str):
    url = (url or "").strip()
    if not url:
        return "", ""
    try:
        parts = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    except ValueError:
        return "", ""
    return (parts.hostname or "").lower(), parts.path or "/"


def is_reddit_url(url: str) -> bool:
    host, _ = _split(url)
    if not host:
        return False
    if host in _MEDIA_HOSTS:
        return True
    if host == "redditmedia.com" or host.endswith(".redditmedia.com"):
        return True
    return bool(_REDDIT_HOST_RE.match(host))


def reddit_post_id(url: str) -> Optional[str]:
    host, path = _split(url)
    if host == "redd.it":
        seg = path.strip("/").split("/")[0]
        return seg.lower() if re.fullmatch(r"[a-z0-9]{4,10}", seg or "", re.IGNORECASE) else None
    m = _POST_ID_RE.search(path + "/")
    return m.group(1).lower() if m else None


def is_reddit_share_url(url: str) -> bool:
    host, path = _split(url)
    return bool(_REDDIT_HOST_RE.match(host)) and bool(_SHARE_RE.search(path))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(url: str, timeout: float = 20, method: str = "GET"):
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "*/*"}, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    return opener.open(req, timeout=timeout)


def resolve_reddit_share_url(url: str) -> str:
    """Follow redd.it / /r/<sub>/s/<code> share redirects (without loading the blocked post page)."""
    current = url
    for _ in range(5):
        try:
            with _open(current, timeout=15) as resp:
                return resp.geturl() or current
        except urllib.error.HTTPError as exc:
            loc = exc.headers.get("Location") if exc.headers else None
            if exc.code in (301, 302, 303, 307, 308) and loc:
                current = urllib.parse.urljoin(current, loc)
                if reddit_post_id(current) or not is_reddit_url(current):
                    return current
                continue
            return current
        except Exception as exc:
            logger.info("Reddit share link resolution failed (%s): %s", type(exc).__name__, url)
            return current
    return current


def _fetch_text(url: str, timeout: float = 20) -> tuple[int, str]:
    try:
        with _open(url, timeout=timeout) as resp:
            return resp.status, resp.read(3_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(3_000_000).decode("utf-8", "replace")
        except Exception:
            body = ""
        return exc.code, body


def _download_to(url: str, dest: Path) -> Path:
    from app import downloader as dl
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "*/*"})
    total = 0
    limit = dl.effective_source_max_bytes()
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=120) as resp, dest.open("wb") as fh:
        while True:
            dl._raise_if_job_aborted(dest.parent, None) if hasattr(dl, "_raise_if_job_aborted") else None
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise RuntimeError("Reddit media exceeds max source size")
            fh.write(chunk)
    if total < 100:
        dest.unlink(missing_ok=True)
        raise RuntimeError("Reddit media is empty")
    return dest


# ---------------------------------------------------------------- mediaembed
def reddit_mediaembed(post_id: str) -> dict:
    """Read the public embed page. Returns {'status', 'video_id', 'is_gif', 'external_url', 'title'}."""
    status, body = _fetch_text(f"https://www.redditmedia.com/mediaembed/{post_id}")
    info = {"status": status, "video_id": None, "is_gif": False, "external_url": None, "title": ""}
    if status != 200:
        return info
    m = re.search(r'data-link-url="https?://v\.redd\.it/([a-z0-9]+)', body, re.IGNORECASE)
    if not m:
        m = _VIDEO_ID_RE.search(html_lib.unescape(body))
    if m and "video-player" in body:
        info["video_id"] = m.group(1)
        info["is_gif"] = 'data-is-gif="true"' in body
        return info
    ext = _external_from_embed(body)
    if ext:
        info["external_url"] = ext
    return info


def _external_from_embed(body: str) -> Optional[str]:
    body_u = html_lib.unescape(body)
    m = re.search(r"youtube(?:-nocookie)?\.com/embed/([A-Za-z0-9_-]{6,})", body_u)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    m = re.search(r'<iframe[^>]+src="([^"]+)"', body_u, re.IGNORECASE)
    if not m:
        return None
    src = m.group(1)
    if src.startswith("//"):
        src = "https:" + src
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(src).query)
    cand = (q.get("url") or [None])[0]
    if cand and cand.startswith("http"):
        return cand
    m2 = re.search(r"streamable\.com/(?:o/)?([a-z0-9]+)", src)
    if m2:
        return f"https://streamable.com/{m2.group(1)}"
    return src if src.startswith("http") else None


# ---------------------------------------------------------------- DASH
def reddit_dash_formats(video_id: str) -> tuple[list, list]:
    """Return (video representations [{'height','name','bandwidth'}], audio names [best first])."""
    status, body = _fetch_text(f"https://v.redd.it/{video_id}/DASHPlaylist.mpd")
    videos, audios = [], []
    if status != 200 or "<MPD" not in body:
        return videos, audios
    try:
        root = ET.fromstring(body.encode("utf-8"))
    except ET.ParseError:
        return videos, audios
    ns = {"m": "urn:mpeg:dash:schema:mpd:2011"}
    for rep in root.iter("{urn:mpeg:dash:schema:mpd:2011}Representation"):
        base = rep.find("m:BaseURL", ns)
        if base is None or not (base.text or "").strip():
            continue
        name = base.text.strip()
        mime = rep.get("mimeType") or ""
        parent = None
        try:
            bw = int(rep.get("bandwidth") or 0)
        except ValueError:
            bw = 0
        if mime.startswith("audio") or "audio" in name.lower():
            audios.append((bw, name))
        else:
            try:
                h = int(rep.get("height") or 0)
                w = int(rep.get("width") or 0)
            except ValueError:
                h = w = 0
            videos.append({"height": h, "width": w, "short": min(h, w) if h and w else (h or w),
                           "name": name, "bandwidth": bw})
    audios.sort(reverse=True)
    return videos, [n for _, n in audios]


def _pick_video(videos: list, quality: str) -> Optional[dict]:
    if not videos:
        return None
    ordered = sorted(videos, key=lambda v: (v["short"], v["bandwidth"]))
    if quality in ("480", "720", "1080"):
        limit = int(quality)
        fit = [v for v in ordered if v["short"] and v["short"] <= limit]
        return fit[-1] if fit else ordered[0]
    return ordered[-1]


def _merge(video: Path, audio: Optional[Path], out: Path) -> Path:
    if audio is None:
        subprocess.run(["ffmpeg", "-y", "-i", str(video), "-c", "copy", "-movflags", "+faststart", str(out)],
                       capture_output=True, text=True, check=True, timeout=300)
        return out
    subprocess.run(["ffmpeg", "-y", "-i", str(video), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
                    "-c", "copy", "-movflags", "+faststart", str(out)],
                   capture_output=True, text=True, check=True, timeout=300)
    return out


def _has_audio(path: Path) -> bool:
    try:
        res = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type",
                              "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60)
        return "audio" in (res.stdout or "")
    except Exception:
        return False


def download_reddit_video_id(video_id: str, output_dir: Path, quality: str, title: str = ""):
    """Download a v.redd.it video: DASH video + audio in parallel, merged with stream copy."""
    from app import downloader as dl
    videos, audios = reddit_dash_formats(video_id)
    chosen = _pick_video(videos, quality)
    base = f"https://v.redd.it/{video_id}/"
    if chosen is None:
        raise RuntimeError(f"Reddit DASH manifest unavailable for {video_id}")
    vpath = output_dir / f"reddit_{video_id}_v.mp4"
    apath = output_dir / f"reddit_{video_id}_a.mp4"
    audio_ok = False
    with ThreadPoolExecutor(max_workers=2) as pool:
        fv = pool.submit(_download_to, base + chosen["name"], vpath)
        fa = pool.submit(_download_to, base + audios[0], apath) if audios else None
        fv.result()
        if fa is not None:
            try:
                fa.result()
                audio_ok = apath.stat().st_size > 100
            except Exception as exc:
                logger.info("Reddit audio track download failed for %s: %s", video_id, str(exc)[:120])
    out = output_dir / f"reddit_{video_id}.mp4"
    _merge(vpath, apath if audio_ok else None, out)
    vpath.unlink(missing_ok=True)
    apath.unlink(missing_ok=True)
    logger.info("Reddit video %s downloaded (%sp%s, %d bytes).", video_id, chosen["short"],
                " + audio" if audio_ok else ", no audio track", out.stat().st_size)
    return dl._single(out, title)


# ---------------------------------------------------------------- images
def _image_result(url: str, output_dir: Path):
    from app import downloader as dl
    from app.fb_pinterest import _image_item
    name = Path(urllib.parse.urlsplit(url).path).name or "image"
    p = _download_to(url, output_dir / f"reddit_{name}")
    return dl.DownloadResult([_image_item(p, output_dir)], "")


# ---------------------------------------------------------------- main
def _canonical(url: str) -> str:
    host, _ = _split(url)
    if host == "redd.it" or is_reddit_share_url(url):
        resolved = resolve_reddit_share_url(url)
        logger.info("Reddit short/share link resolved: %s -> %s", url, resolved)
        return resolved
    return url


def _external_supported(ext: str) -> bool:
    from app import downloader as dl
    checks = [getattr(dl, n, None) for n in ("is_youtube_url", "is_instagram_url", "is_tiktok_url",
                                             "is_twitter_url", "is_threads_url", "is_soundcloud_url")]
    if any(c and c(ext) for c in checks):
        return True
    from app.fb_pinterest import is_facebook_url, is_pinterest_url
    return is_facebook_url(ext) or is_pinterest_url(ext)


def _cobalt_video(url: str, output_dir: Path, quality: str):
    from app import downloader as dl
    path, title = dl._cobalt_video_with_stepdown(url, output_dir, quality)
    return dl._single(path, title)


def download_reddit_video(url: str, output_dir: Path, quality: str, user_id: Optional[int] = None):
    from app import downloader as dl
    host, path = _split(url)
    if host == "i.redd.it":
        return _image_result(url, output_dir)
    if host == "v.redd.it":
        vid = path.strip("/").split("/")[0]
        if vid:
            try:
                return download_reddit_video_id(vid, output_dir, quality)
            except Exception as exc:
                logger.info("Direct v.redd.it download failed for %s: %s", vid, str(exc)[:150])
                dl._clear_dir_files(output_dir)
    url = _canonical(url)
    host, path = _split(url)
    if host == "i.redd.it":
        return _image_result(url, output_dir)
    if not is_reddit_url(url):
        return dl.download_video(url, output_dir, quality, user_id)
    post_id = reddit_post_id(url)
    embed = None
    if post_id:
        try:
            embed = reddit_mediaembed(post_id)
        except Exception as exc:
            logger.info("Reddit mediaembed failed for %s: %s", post_id, str(exc)[:150])
    if embed and embed.get("video_id"):
        try:
            return download_reddit_video_id(embed["video_id"], output_dir, quality)
        except Exception as exc:
            logger.info("Reddit DASH download failed for %s (%s): %s", post_id, embed["video_id"], str(exc)[:150])
            dl._clear_dir_files(output_dir)
    if embed and embed.get("external_url"):
        ext = embed["external_url"]
        logger.info("Reddit post %s links to external media: %s", post_id, ext)
        if is_reddit_url(ext) and "v.redd.it" not in ext:
            raise RedditMediaUnavailableError(url)
        return dl.download_video(ext, output_dir, quality, user_id)
    # Fallback: Cobalt (video posts / links to supported sites). A 404 embed page means the post
    # has no embeddable video (image/gallery/text/removed), so don't spend time on Cobalt.
    if (post_id or host == "v.redd.it") and not (embed is not None and embed.get("status") == 404):
        try:
            res = _cobalt_video(url, output_dir, quality)
            if res.items:
                logger.info("Reddit download succeeded via Cobalt for %s.", url)
                return res
        except Exception as exc:
            logger.info("Cobalt fallback failed for Reddit %s: %s", url, str(exc)[:150])
        dl._clear_dir_files(output_dir)
    if embed is not None and embed.get("status") == 404:
        raise RedditMediaUnavailableError(url)
    raise RuntimeError("Reddit download failed.")


def download_reddit_audio(url: str, output_dir: Path, as_voice: bool, user_id: Optional[int] = None) -> tuple[Path, str]:
    from app import downloader as dl
    host, path = _split(url)
    if host == "i.redd.it":
        raise dl.PhotoOnlyError(url)
    canon = _canonical(url)
    post_id = reddit_post_id(canon)
    vid = None
    chost, cpath = _split(canon)
    if chost == "v.redd.it":
        vid = cpath.strip("/").split("/")[0]
    elif post_id:
        try:
            embed = reddit_mediaembed(post_id)
        except Exception:
            embed = None
        if embed and embed.get("video_id"):
            vid = embed["video_id"]
        elif embed and embed.get("external_url"):
            return dl.download_audio(embed["external_url"], output_dir, as_voice, user_id)
    if vid:
        videos, audios = reddit_dash_formats(vid)
        if not audios:
            # GIF or silent video: nothing to extract
            raise dl.PhotoOnlyError(canon)
        apath = output_dir / f"reddit_{vid}_a.mp4"
        try:
            _download_to(f"https://v.redd.it/{vid}/{audios[0]}", apath)
            return dl._convert_audio(apath, output_dir, as_voice), ""
        except dl.PhotoOnlyError:
            raise
        except Exception as exc:
            logger.info("Reddit direct audio download failed for %s: %s", vid, str(exc)[:150])
    result = download_reddit_video(canon, output_dir, "best", user_id)
    vids = [i for i in result.items if i.kind == "video"]
    if not vids or not _has_audio(vids[0].path):
        raise dl.PhotoOnlyError(canon)
    return dl._convert_audio(vids[0].path, output_dir, as_voice), result.title
