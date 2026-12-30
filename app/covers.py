"""Extract the highest-resolution cover images without downloading the video."""
from __future__ import annotations

import html
import io
import json
import logging
import re
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional

from app import downloader as dl
from app import jobstate

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_SLIDES = 20
MAX_PIXELS = 50_000_000


class CoverError(RuntimeError):
    pass


@dataclass
class Cover:
    path: Path
    width: int
    height: int


@dataclass
class CoverResult:
    items: list = field(default_factory=list)
    title: str = ""


def _num(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _uniq(urls) -> list:
    out = []
    for u in urls:
        if isinstance(u, str):
            u = html.unescape(u.strip())
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith(("http://", "https://")) and u not in out:
                out.append(u)
    return out


def image_info(path: Path) -> tuple:
    from PIL import Image
    try:
        with Image.open(path) as im:
            w, h = im.size
            fmt = im.format
            if w * h > MAX_PIXELS:
                raise CoverError("Image is too large")
            im.verify()
        return w, h, fmt
    except CoverError:
        raise
    except Exception:
        pass
    # formats Pillow cannot read (for example some AVIF files): decode with ffmpeg
    with path.open("rb") as f:
        head = f.read(16)
    if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis", b"heic", b"heix", b"mif1"):
        out = path.with_name(path.stem + "_conv.png")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-frames:v", "1", str(out)],
                       capture_output=True, check=True, timeout=60)
        out.replace(path)
        with Image.open(path) as im:
            return im.size[0], im.size[1], im.format
    raise CoverError("Not a valid image")


def fetch_image(url: str, dest: Path, referer: str = "") -> Cover:
    from app.security import is_public_http_url
    if not is_public_http_url(url):
        raise CoverError("Unsafe image URL")
    headers = {"User-Agent": dl._MEDIA_USER_AGENT, "Accept": "image/jpeg,image/png,image/webp,image/*;q=0.8,*/*;q=0.5"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        total = 0
        with dl._http_opener().open(req, timeout=25) as resp, dest.open("wb") as fh:
            while True:
                chunk = resp.read(128 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise CoverError("Image exceeds size limit")
                fh.write(chunk)
        if total <= 0:
            raise CoverError("Empty image")
        w, h, fmt = image_info(dest)
        exts = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}
        if fmt not in exts:
            from PIL import Image
            out = dest.with_name(dest.stem + "_conv.png")
            with Image.open(dest) as im:
                im.convert("RGB").save(out, "PNG")
            out.replace(dest)
            fmt = "PNG"
        final = dest.with_suffix(exts[fmt])
        dest.replace(final)
        jobstate.note_progress(final.parent)
        job = jobstate.job_for_path(final.parent)
        if job is not None:
            job.touch()
        return Cover(final, w, h)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def _first_image(candidates: list, dest: Path, referer: str = "", compare: bool = False) -> Optional[Cover]:
    best = None
    for idx, u in enumerate(candidates[:5 if compare else 6]):
        dl._raise_if_job_aborted(dest.parent)
        tmp = dest.with_name(f"{dest.stem}_c{idx}.img")
        try:
            c = fetch_image(u, tmp, referer)
        except jobstate.DownloadAborted:
            raise
        except Exception as exc:
            logger.info("Cover candidate failed (%s): %s", urllib.parse.urlsplit(u).hostname, type(exc).__name__)
            continue
        if best is None:
            best = c
        elif c.width * c.height > best.width * best.height:
            best.path.unlink(missing_ok=True)
            best = c
        else:
            c.path.unlink(missing_ok=True)
        if not compare:
            break
    if best is not None:
        final = dest.with_suffix(best.path.suffix)
        if final != best.path:
            best.path.replace(final)
            best.path = final
    return best


def _ranked(items, key="url", wk="width", hk="height") -> list:
    valid = [x for x in (items or []) if isinstance(x, dict) and isinstance(x.get(key), str)]
    indexed = list(enumerate(valid))
    indexed.sort(key=lambda p: (_num(p[1].get(wk)) * _num(p[1].get(hk)), _num(p[1].get("preference")), p[0]), reverse=True)
    return _uniq(x.get(key) for _, x in indexed)


def _entry_thumbs(e: dict) -> list:
    thumbs = list(e.get("thumbnails") or [])
    ranked = _ranked(thumbs)
    # yt-dlp orders thumbnails from worst to best. If dimensions are unknown,
    # prefer the last entries while keeping the main thumbnail near the top.
    if thumbs and not any(_num(t.get("width")) * _num(t.get("height")) for t in thumbs if isinstance(t, dict)):
        ranked = _uniq([e.get("thumbnail")] + [t.get("url") for t in reversed(thumbs) if isinstance(t, dict)])
    return _uniq(ranked + [e.get("thumbnail")])


def _ytdlp(url: str, user_id=None) -> dict:
    import yt_dlp
    opts = {
        "skip_download": True,
        "ignore_no_formats_error": True,
        "noplaylist": not dl.is_instagram_url(url),
        "playlistend": MAX_SLIDES if not dl.is_soundcloud_url(url) else 1,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 25,
        "retries": 1,
        "extract_flat": "in_playlist" if dl.is_soundcloud_url(url) else False,
    }
    dl._apply_common_opts(opts, user_id)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise CoverError("No metadata")
    return info


def _from_info(info: dict) -> tuple:
    title = (info.get("title") or info.get("description") or "").strip()
    entries = info.get("entries")
    if entries is not None:
        slides = []
        for e in entries:
            if not e:
                continue
            sub, _ = _from_info(e)
            slides.extend(sub)
            if len(slides) >= MAX_SLIDES:
                break
        if slides:
            return slides[:MAX_SLIDES], title
    thumbs = _entry_thumbs(info)
    return ([thumbs] if thumbs else []), title


# ---------- YouTube ----------
def youtube_candidates(vid: str) -> list:
    return [f"https://i.ytimg.com/vi/{vid}/{name}.jpg" for name in ("maxresdefault", "sddefault", "hqdefault")]


def _youtube(url: str, out: Path) -> Optional[CoverResult]:
    vid = dl.youtube_video_id(url)
    if not vid:
        return None
    for idx, u in enumerate(youtube_candidates(vid)):
        dl._raise_if_job_aborted(out)
        try:
            c = fetch_image(u, out / "cover_1.img")
        except jobstate.DownloadAborted:
            raise
        except Exception as exc:
            logger.info("YouTube cover %s unavailable: %s", u.rsplit("/", 1)[-1], type(exc).__name__)
            continue
        # YouTube sometimes serves a tiny grey placeholder with HTTP 200.
        if c.width <= 120 and c.height <= 90:
            c.path.unlink(missing_ok=True)
            continue
        return CoverResult([c], "")
    return None


# ---------- Instagram ----------
def _ig_node(node: dict) -> list:
    cands = ((node.get("image_versions2") or {}).get("candidates")) or []
    modern = _ranked(cands)
    legacy = []
    for r in node.get("display_resources") or []:
        if isinstance(r, dict) and r.get("src"):
            legacy.append({"url": r["src"], "width": r.get("config_width"), "height": r.get("config_height")})
    original = node.get("display_url")
    dims = node.get("dimensions") or {}
    # display_url is usually the uncropped image. Include the largest resource too.
    old = _ranked(legacy)
    usable = []
    for r in sorted(legacy, key=lambda x: _num(x["width"]) * _num(x["height"]), reverse=True):
        w, h = _num(r["width"]), _num(r["height"])
        dw, dh = _num(dims.get("width")), _num(dims.get("height"))
        if dw and dh and dw != dh and w == h:
            continue
        usable.append(r["url"])
    if modern:
        return _uniq(modern[:2] + [original, node.get("thumbnail_src")] + usable[:1])
    return _uniq([original] + usable[:2] + old[:1] + [node.get("thumbnail_src")])


def _instagram_embed(url: str) -> tuple:
    code = dl.instagram_shortcode(url)
    if not code:
        return [], "", False
    for path in ("captioned/", ""):
        for ua in dl._EMBED_USER_AGENTS:
            try:
                _, body, _ = dl._http_get(f"https://www.instagram.com/p/{code}/embed/{path}", ua)
            except Exception as exc:
                logger.info("Instagram cover embed failed: %s", type(exc).__name__)
                continue
            page = body.decode("utf-8", "replace")
            m = dl._CONTEXT_JSON_RE.search(page)
            if m:
                try:
                    ctx = json.loads(json.loads(m.group(1)))
                    sm = ((ctx.get("gql_data") or {}).get("shortcode_media")) or {}
                    edges = ((sm.get("edge_sidecar_to_children") or {}).get("edges")) or []
                    nodes = [e.get("node") or {} for e in edges] if edges else ([sm] if sm else [])
                    slides = [_ig_node(n) for n in nodes if n]
                    slides = [s for s in slides if s]
                    if slides:
                        return slides, dl._instagram_embed_caption(page), True
                except Exception as exc:
                    logger.info("Instagram cover context parse failed: %s", type(exc).__name__)
            img = dl._find_embedded_field(page, "display_url")
            if img:
                return [[img]], dl._instagram_embed_caption(page), False
            if "EmbedBrokenMedia" in page:
                return [], "", False
    return [], "", False


def _instagram_story(url: str, out: Path) -> Optional[CoverResult]:
    from app.ig_story import download_instagram_story
    sub = out / "story"
    sub.mkdir(exist_ok=True)
    res = download_instagram_story(url, sub)
    return _from_downloaded(res, out)


def _from_downloaded(res, out: Path) -> Optional[CoverResult]:
    if not res or not getattr(res, "items", None):
        return None
    items = []
    for i, it in enumerate(res.items[:MAX_SLIDES], 1):
        dest = out / f"cover_{i}.jpg"
        try:
            if it.kind == "photo":
                w, h, fmt = image_info(it.path)
                ext = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}.get(fmt)
                if not ext:
                    raise CoverError("Unsupported image")
                dest = dest.with_suffix(ext)
                it.path.replace(dest)
                items.append(Cover(dest, w, h))
            elif it.kind == "video":
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(it.path), "-frames:v", "1",
                                "-q:v", "1", str(dest)], capture_output=True, check=True, timeout=60)
                w, h, _ = image_info(dest)
                items.append(Cover(dest, w, h))
        finally:
            try:
                if it.path not in [c.path for c in items]:
                    it.path.unlink(missing_ok=True)
            except OSError:
                pass
    return CoverResult(items, getattr(res, "title", "") or "") if items else None


# ---------- Other platforms ----------
def _tiktok(url: str) -> tuple:
    data = dl._tikwm_lookup(url)
    if not data:
        return [], ""
    title = (data.get("title") or "").strip()
    images = data.get("images") or []
    if images:
        slides = []
        for img in images:
            u = dl._abs_tikwm(img if isinstance(img, str) else (img or {}).get("url"))
            if u:
                slides.append([u])
        return slides, title
    covers = _uniq(dl._abs_tikwm(data.get(k)) for k in ("origin_cover", "cover", "ai_dynamic_cover"))
    # Prefer a static origin cover; dynamic covers may be animated.
    if len(covers) > 1 and data.get("ai_dynamic_cover"):
        dynamic = dl._abs_tikwm(data.get("ai_dynamic_cover"))
        if dynamic in covers and dynamic not in (dl._abs_tikwm(data.get("origin_cover")), dl._abs_tikwm(data.get("cover"))):
            covers.remove(dynamic)
            covers.append(dynamic)
    return ([covers] if covers else []), title


def _x_original(u: str) -> list:
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return [u]
    if (p.hostname or "").lower() == "pbs.twimg.com" and p.path.startswith("/media/"):
        name = p.path.rsplit("/", 1)[-1]
        q = dict(urllib.parse.parse_qsl(p.query))
        fmt = q.get("format")
        base = p.path
        if "." in name:
            base, ext = p.path.rsplit(".", 1)
            fmt = fmt or ext
        base = base.split(":")[0]
        if fmt in ("jpg", "jpeg", "png", "webp"):
            orig = urllib.parse.urlunsplit(("https", "pbs.twimg.com", base, urllib.parse.urlencode({"format": fmt, "name": "orig"}), ""))
            return _uniq([orig, u])
    return [u]


def _fxtwitter(url: str) -> tuple:
    user, sid = dl._twitter_status_parts(url)
    if not sid:
        return [], ""
    data = dl._http_get_json(f"https://api.fxtwitter.com/{user}/status/{sid}") or {}
    tweet = data.get("tweet") or {}
    media = tweet.get("media") or {}
    all_media = media.get("all") or ((media.get("photos") or []) + (media.get("videos") or []))
    slides = []
    for item in all_media:
        kind = item.get("type")
        if kind in {"video", "gif"}:
            c = _uniq([item.get("thumbnail_url")])
        elif item.get("url"):
            c = _x_original(item["url"])
        else:
            c = []
        if c:
            slides.append(c)
    return slides, (tweet.get("text") or "").strip()


def _vxtwitter(url: str) -> tuple:
    user, sid = dl._twitter_status_parts(url)
    if not sid:
        return [], ""
    data = dl._http_get_json(f"https://api.vxtwitter.com/{user}/status/{sid}") or {}
    slides = []
    for item in data.get("media_extended") or []:
        if item.get("type") in {"video", "gif"}:
            c = _uniq([item.get("thumbnail_url")])
        elif item.get("url"):
            c = _x_original(item["url"])
        else:
            c = []
        if c:
            slides.append(c)
    return slides, (data.get("text") or "").strip()


def _threads_nodes(node: dict, depth: int = 0) -> list:
    if depth > 5 or not isinstance(node, dict):
        return []
    children = node.get("carousel_media") or []
    if children:
        out = []
        for ch in children:
            out.extend(_threads_nodes(ch, depth + 1))
        if out:
            return out
    imgs = _ranked(((node.get("image_versions2") or {}).get("candidates")) or [])
    if imgs:
        return [imgs]
    quoted = (((node.get("text_post_app_info") or {}).get("share_info") or {}).get("quoted_post"))
    if isinstance(quoted, dict) and quoted is not node:
        return _threads_nodes(quoted, depth + 1)
    return []


def _threads(url: str) -> tuple:
    code = dl.threads_post_code(url) or dl._threads_resolve_share(url)
    if not code:
        return [], ""
    for ua in (dl._THREADS_GOOGLEBOT_UA, "facebookexternalhit/1.1"):
        try:
            _, body, _ = dl._http_get(f"https://www.threads.com/t/{code}", ua)
        except Exception as exc:
            logger.info("Threads cover page failed: %s", type(exc).__name__)
            continue
        page = body.decode("utf-8", "replace")
        for m in dl._JSON_SCRIPT_RE.finditer(page):
            if code not in m.group(1):
                continue
            try:
                post = dl._threads_find_post(json.loads(m.group(1)), code)
            except Exception:
                continue
            if post:
                slides = _threads_nodes(post)
                if slides:
                    return slides, ((post.get("caption") or {}).get("text") or "").strip()
    return [], ""


class _MetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = {}

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "meta":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        key = (a.get("property") or a.get("name") or "").lower()
        if key and a.get("content"):
            self.tags.setdefault(key, a["content"])


def _og(url: str) -> tuple:
    if not url.startswith(("http://", "https://")):
        return [], ""
    for ua in ("facebookexternalhit/1.1", dl._MEDIA_USER_AGENT):
        try:
            _, body, _ = dl._http_get(url, ua, timeout=15)
        except Exception as exc:
            logger.info("Cover page metadata failed: %s", type(exc).__name__)
            continue
        p = _MetaParser()
        try:
            p.feed(body.decode("utf-8", "replace"))
        except Exception:
            continue
        t = p.tags
        imgs = _uniq([t.get("og:image:secure_url"), t.get("og:image"), t.get("og:image:url"), t.get("twitter:image")])
        # Don't deliver generic login-page logos as a post cover.
        imgs = [u for u in imgs if not any(x in u.lower() for x in ("static.xx.fbcdn.net/rsrc.php", "facebook.com/images/fb_icon", "/static/images/"))]
        if imgs:
            return [imgs], html.unescape(t.get("og:title") or t.get("twitter:title") or "")
    return [], ""


def _pinterest(url: str) -> tuple:
    from app import fb_pinterest as fp
    info = fp._pinterest_media(url)
    slides = []
    for u in info.get("images") or []:
        orig = re.sub(r"i[.]pinimg[.]com/[0-9]+x/", "i.pinimg.com/originals/", u)
        slides.append(_uniq([orig, u]))
    # The HTML fallback lists an original and its smaller alternative as two images.
    cleaned = []
    for s in slides:
        if any(set(s) & set(prev) for prev in cleaned):
            continue
        cleaned.append(s)
    return cleaned, info.get("title") or ""


def _facebook(url: str) -> tuple:
    from app import fb_pinterest as fp
    resolved = url
    try:
        r = fp.resolve_facebook_url(url)
        if isinstance(r, str) and r:
            resolved = r
    except Exception as exc:
        logger.info("Facebook cover URL resolve failed: %s", type(exc).__name__)
    return _og(resolved)


def _soundcloud_upgrade(u: str) -> list:
    if "sndcdn.com" not in u:
        return [u]
    pat = r"-(large|t500x500|t300x300|t200x200|t120x120|t67x67|t50x50|crop|small|tiny|mini|badge|original)[.](jpg|jpeg|png|webp)"
    m = re.search(pat, u)
    if not m:
        return [u]
    orig = re.sub(pat, "-original." + m.group(2), u)
    big = re.sub(pat, "-t500x500.jpg", u)
    return _uniq([orig, big, u])


def _soundcloud(url: str, user_id=None) -> tuple:
    resolved = url
    try:
        resolved = dl.resolve_soundcloud_url(url) or url
    except Exception:
        pass
    title = ""
    covers = []
    try:
        info = _ytdlp(resolved, user_id)
        title = (info.get("title") or "").strip()
        covers = _entry_thumbs(info)
        if not covers and info.get("entries"):
            first = next((e for e in info["entries"] if e), None)
            if first:
                covers = _entry_thumbs(first)
    except Exception as exc:
        logger.info("SoundCloud cover metadata failed: %s", type(exc).__name__)
    if not covers:
        oe = dl._http_get_json("https://soundcloud.com/oembed?format=json&url=" + urllib.parse.quote(resolved, safe="")) or {}
        covers = _uniq([oe.get("thumbnail_url")])
        title = title or (oe.get("title") or "")
    if not covers:
        slides, ttl = _og(resolved)
        if slides:
            covers = slides[0]
            title = title or ttl
    upgraded = []
    for c in covers:
        for x in _soundcloud_upgrade(c):
            if x not in upgraded:
                upgraded.append(x)
    return ([upgraded[:4]] if upgraded else []), title


def _spotify(url: str) -> tuple:
    from app import spotify as sp
    if sp.is_spotify_short_url(url):
        url = sp.resolve_spotify_short_url(url)
    kind, sid = sp._spotify_kind_and_id(url)
    if not kind or not sid:
        return [], ""
    canonical = f"https://open.spotify.com/{kind}/{sid}"
    candidates = []
    title = ""
    if kind == "track":
        try:
            tr = sp.fetch_spotify_metadata(sid)
            candidates.append(tr.cover_url)
            title = tr.title
        except Exception as exc:
            logger.info("Spotify cover metadata failed: %s", type(exc).__name__)
    try:
        og = sp.parse_spotify_og(sp._get(canonical, ua=sp._CRAWLER_UA).decode("utf-8", "replace"))
        candidates.insert(0, og.get("cover_url") or "")
        title = title or og.get("title") or ""
    except Exception as exc:
        logger.info("Spotify cover OG failed: %s", type(exc).__name__)
    if not any(candidates):
        try:
            oe = sp.parse_spotify_oembed(sp._get("https://open.spotify.com/oembed?url=" + urllib.parse.quote(canonical, safe="")).decode("utf-8", "replace"))
            candidates.append(oe.get("cover_url") or "")
            title = title or oe.get("title") or ""
        except Exception as exc:
            logger.info("Spotify cover oEmbed failed: %s", type(exc).__name__)
    upgraded = []
    for c in _uniq(candidates):
        # Spotify image IDs encode the size; 82c1 is the 640 px version.
        if "i.scdn.co/image/" in c:
            big = c.replace("ab67616d00001e02", "ab67616d0000b273").replace("ab67616d00004851", "ab67616d0000b273")
            upgraded.append(big)
        upgraded.append(c)
    upgraded = _uniq(upgraded)
    return ([upgraded] if upgraded else []), title


def download_covers(url: str, output_dir: Path, user_id: Optional[int] = None) -> CoverResult:
    dl._reject_unsafe_url(url)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    from app import fb_pinterest as fp

    sources = []
    referer = ""

    def add(name, fn, compare=False):
        sources.append((name, fn, compare))

    def ytdlp():
        return _from_info(_ytdlp(url, user_id))

    if dl.is_youtube_url(url):
        try:
            yt = _youtube(url, output_dir)
            if yt:
                return yt
        except jobstate.DownloadAborted:
            raise
        add("oembed", lambda: _youtube_oembed(url))
    elif dl.is_instagram_url(url):
        from app.ig_story import is_instagram_story_url
        if is_instagram_story_url(url):
            res = _instagram_story(url, output_dir)
            if res:
                return res
            raise CoverError("No story cover found")
        # Metadata from yt-dlp can contain larger originals; embed is the fast public source.
        cached_embed = {}

        def embed():
            slides, title, full = _instagram_embed(url)
            cached_embed["full"] = full
            return slides, title

        def ig_ytdlp():
            return _from_info(_ytdlp(url, user_id))

        # Use yt-dlp first only when cookies are configured; otherwise start with the public embed.
        if dl.resolve_cookiefile(user_id):
            add("yt-dlp", ig_ytdlp, True)
            add("instagram-embed", embed, True)
        else:
            add("instagram-embed", embed, True)
            add("yt-dlp", ig_ytdlp, True)
        add("og", lambda: _og(url))
    elif dl.is_tiktok_url(url):
        referer = "https://www.tiktok.com/"
        add("tikwm", lambda: _tiktok(url))
        add("yt-dlp", ytdlp)
        add("og", lambda: _og(url))
    elif dl.is_twitter_url(url):
        add("fxtwitter", lambda: _fxtwitter(url))
        add("vxtwitter", lambda: _vxtwitter(url))
        add("yt-dlp", ytdlp)
        add("og", lambda: _og(url))
    elif dl.is_threads_url(url):
        add("threads", lambda: _threads(url))
        add("yt-dlp", ytdlp)
        add("og", lambda: _og(url))
    elif fp.is_pinterest_url(url):
        add("pinterest", lambda: _pinterest(url))
        add("yt-dlp", ytdlp)
    elif fp.is_facebook_url(url):
        add("yt-dlp", ytdlp)
        add("facebook", lambda: _facebook(url))
    elif dl.is_soundcloud_url(url):
        add("soundcloud", lambda: _soundcloud(url, user_id), True)
    else:
        from app.spotify import is_spotify_url
        if is_spotify_url(url):
            add("spotify", lambda: _spotify(url), True)
        else:
            add("yt-dlp", ytdlp)
            add("og", lambda: _og(url))

    best_partial = None
    for si, (name, fn, compare) in enumerate(sources):
        dl._raise_if_job_aborted(output_dir)
        sub = output_dir / f"src{si}"
        sub.mkdir(exist_ok=True)
        items = []
        try:
            slides, title = fn()
            slides = [s for s in (slides or []) if s][:MAX_SLIDES]
            for i, candidates in enumerate(slides, 1):
                use = candidates
                do_compare = compare and len(candidates) > 1
                if do_compare:
                    use = candidates[:2]
                c = _first_image(use, sub / f"cover_{i}.img", referer, compare=do_compare)
                if c is None and do_compare and len(candidates) > 2:
                    c = _first_image(candidates[2:], sub / f"cover_{i}.img", referer)
                if c is not None:
                    items.append(c)
            if items:
                logger.info("Cover extracted via %s: %d/%d image(s)", name, len(items), len(slides))
                result = CoverResult(items, title or "")
                if len(items) == len(slides):
                    return _finalize(result, output_dir)
                if best_partial is None or len(items) > len(best_partial.items):
                    best_partial = result
        except jobstate.DownloadAborted:
            raise
        except Exception as exc:
            dl._raise_if_job_aborted(output_dir, exc)
            logger.info("Cover source %s failed: %s: %s", name, type(exc).__name__, str(exc)[:150])

    if best_partial is not None:
        # Never silently present an incomplete carousel as complete unless all fallbacks failed.
        logger.warning("Only a partial cover set could be retrieved")
        raise CoverError("Some images of the post could not be downloaded")

    # Last resort for platforms whose existing downloader has additional fallbacks.
    if not dl.is_youtube_url(url) and not dl.is_soundcloud_url(url):
        try:
            sub = output_dir / "last"
            sub.mkdir(exist_ok=True)
            res = None
            if dl.is_instagram_url(url) or dl.is_tiktok_url(url) or dl.is_threads_url(url):
                res = dl._platform_fallback(url, sub, "360")
            elif fp.is_facebook_url(url):
                res = fp.download_facebook_video(url, sub, "360", user_id)
            elif fp.is_pinterest_url(url):
                res = fp.download_pinterest_video(url, sub, "360", user_id)
            elif dl.is_twitter_url(url):
                res = dl._twitter_fallback(url, sub)
            converted = _from_downloaded(res, output_dir)
            if converted:
                return converted
        except jobstate.DownloadAborted:
            raise
        except Exception as exc:
            dl._raise_if_job_aborted(output_dir, exc)
            logger.info("Last cover fallback failed: %s", type(exc).__name__)
    raise CoverError("No cover image found")


def _finalize(result: CoverResult, output_dir: Path) -> CoverResult:
    for i, c in enumerate(result.items, 1):
        final = output_dir / f"cover_{i}{c.path.suffix}"
        if c.path != final:
            c.path.replace(final)
            c.path = final
    return result


def _youtube_oembed(url: str) -> tuple:
    data = dl._http_get_json("https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe="")) or {}
    u = data.get("thumbnail_url")
    return ([[u]] if u else []), data.get("title") or ""
