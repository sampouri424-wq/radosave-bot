"""دانلود رایگان و بدون کوکی استوری‌های عمومی اینستاگرام.

اینستاگرام استوری‌ها را فقط به کاربر واردشده نشان می‌دهد؛ yt-dlp بدون کوکی
خطای «This content is unreachable / You need to log in» می‌دهد. دو سرویس
عمومی رایگان (بدون لاگین و بدون کپچا) فهرست استوری‌های فعال حساب‌های عمومی را
برمی‌گردانند و شناسه‌ی هر استوری را هم دارند:

1. StoryNavigation: صفحه‌ی /user/<name> (توکن CSRF) -> /get-user-profile ->
   استوری‌های داخل صفحه یا POST /get-user-last-stories. هر مورد id به شکل
   "<story_id>_<user_id>" و آدرس مستقیم CDN (base64) دارد.
2. DownloadGram: POST https://api.downloadgram.org/story با نام کاربری.
   پاسخ HTML داخل رشته‌ی جاوااسکریپت است؛ هر مورد یک تصویر بندانگشتی و یک لینک
   دانلود دارد. ig_cache_key تصویر بندانگشتی، base64 شناسه‌ی استوری است.

فقط حساب‌های عمومی؛ هیچ تلاشی برای حساب خصوصی انجام نمی‌شود.
"""
from __future__ import annotations

import base64
import html
import http.cookiejar
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app import downloader as dl

logger = logging.getLogger("tg-downloader-bot.ig_story")

_UA = dl._MEDIA_USER_AGENT
STORY_ALBUM_CAP = 10  # سقف آلبوم تلگرام در یک گروه مدیا

_STORY_RE = re.compile(
    r"(?:^|//|\.)(?:instagram\.com|instagr\.am)/stories/"
    r"(?P<user>[A-Za-z0-9._]+|highlights)"
    r"(?:/(?P<id>\d+))?",
    re.IGNORECASE,
)


class StoryUnavailableError(RuntimeError):
    """استوری پیدا نشد: منقضی/حذف شده، حساب خصوصی، یا فعلاً قابل دریافت نیست.

    reason: "expired" | "private" | "none" | "highlight" | "failed"
    """

    def __init__(self, reason: str = "failed", detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass
class StoryRef:
    username: str
    story_id: Optional[str]
    highlight: bool = False


@dataclass
class _Story:
    story_id: Optional[str]
    kind: str  # "video" | "photo"
    url: str
    source: str


def parse_instagram_story_url(url: str) -> Optional[StoryRef]:
    """لینک استوری اینستاگرام را تشخیص می‌دهد (پارامترهای ردیابی نادیده گرفته می‌شوند)."""
    if not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url if "://" in url else "https://" + url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not (host == "instagram.com" or host.endswith(".instagram.com") or host == "instagr.am" or host.endswith(".instagr.am")):
        return None
    m = _STORY_RE.search(host + parsed.path)
    if not m:
        return None
    user = m.group("user")
    if user.lower() == "highlights":
        if not m.group("id"):
            return None
        return StoryRef("highlights", m.group("id"), highlight=True)
    if user.lower() in {"", "."}:
        return None
    return StoryRef(user.lower(), m.group("id"))


def is_instagram_story_url(url: str) -> bool:
    return parse_instagram_story_url(url) is not None


def canonical_story_url(ref: StoryRef) -> str:
    base = f"https://www.instagram.com/stories/{ref.username}/"
    return base + (f"{ref.story_id}/" if ref.story_id else "")


# ---------------------------------------------------------------------------
# HTTP helpers (کوکی‌جار جدا برای هر سرویس، بدون پروکسی پولی)
# ---------------------------------------------------------------------------
def _opener():
    jar = http.cookiejar.CookieJar()
    handlers = [urllib.request.HTTPCookieProcessor(jar)]
    if dl.PROXY_URL:
        handlers.append(urllib.request.ProxyHandler({"http": dl.PROXY_URL, "https": dl.PROXY_URL}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _request(opener, url: str, data: Optional[bytes] = None, headers: Optional[dict] = None, timeout: int = 30) -> tuple[int, bytes]:
    h = {"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return exc.code, body


def _b64_text(value: str) -> str:
    if not isinstance(value, str):
        return ""
    if value.startswith("http"):
        return value
    try:
        return base64.b64decode(value + "=" * ((4 - len(value) % 4) % 4)).decode("utf-8", "replace")
    except Exception:
        return ""


def _story_id_from_cache_key(media_url: str) -> Optional[str]:
    """ig_cache_key در آدرس CDN اینستاگرام = base64 شناسه‌ی مدیا (استوری)."""
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(media_url).query)
    except ValueError:
        return None
    key = (q.get("ig_cache_key") or [""])[0]
    if not key:
        return None
    decoded = _b64_text(key.split(".")[0])
    m = re.match(r"(\d+)", decoded or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Source 1: StoryNavigation
# ---------------------------------------------------------------------------
_SN = "https://storynavigation.com"


def _sn_stories(username: str) -> tuple[Optional[list], Optional[str]]:
    """(stories, status) که status می‌تواند "private" یا "not_found" باشد."""
    op = _opener()
    status, page_b = _request(op, f"{_SN}/user/{urllib.parse.quote(username)}", headers={"Accept": "text/html"})
    if status != 200:
        logger.info("StoryNavigation page HTTP %s for %s", status, username)
        return None, None
    page = page_b.decode("utf-8", "replace")
    m = re.search(r'name="csrf-token"\s+content="([^"]+)"', page)
    if not m:
        logger.info("StoryNavigation page has no CSRF token for %s", username)
        return None, None
    tok = m.group(1)
    hdr = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "X-CSRF-TOKEN": tok,
        "Referer": f"{_SN}/user/{username}",
        "Origin": _SN,
    }

    def post(path: str, payload: dict) -> Optional[dict]:
        st, body = _request(op, _SN + path, json.dumps(payload).encode(), hdr)
        if st != 200:
            logger.info("StoryNavigation %s HTTP %s for %s", path, st, username)
            return None
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    prof = post("/get-user-profile", {"userName": username})
    if prof is None:
        return None, None
    if prof.get("isPrivate"):
        return None, "private"
    raw: list = []
    emb = re.search(r'last-stories-prop="([^"]*)"', page)
    if emb:
        try:
            parsed = json.loads(html.unescape(emb.group(1)))
            if isinstance(parsed, list):
                raw = parsed
        except ValueError:
            raw = []
    if not raw and prof.get("found"):
        info = prof.get("accountInfo") if isinstance(prof.get("accountInfo"), dict) else {}
        uid = info.get("id")
        if uid:
            data = post("/get-user-last-stories", {"userName": username, "isPrivate": False, "instagramUserId": uid})
            raw = (data or {}).get("lastStories") or []
    stories = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "").split("_")[0] or None
        kind = "video" if str(it.get("type") or "").lower() == "video" else "photo"
        media = _b64_text(it.get("videoUrl") or "") if kind == "video" else ""
        media = media or _b64_text(it.get("url") or "")
        if not media.startswith("http"):
            continue
        if not sid:
            sid = _story_id_from_cache_key(_b64_text(it.get("thumbnailUrl") or ""))
        stories.append(_Story(sid, kind, media, "storynavigation"))
    if not stories and not prof.get("found"):
        return [], "not_found"
    return stories, None


# ---------------------------------------------------------------------------
# Source 2: DownloadGram
# ---------------------------------------------------------------------------
_DG = "https://api.downloadgram.org/story"
_DG_TOKEN_RE = re.compile(r'(src|href)="https://cdn\.downloadgram\.org/\?token=([A-Za-z0-9_.\-]+)"')


def _dg_token_payload(token: str) -> Optional[dict]:
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * ((4 - len(part) % 4) % 4)))
    except Exception:
        return None


def _dg_stories(username: str) -> tuple[Optional[list], Optional[str]]:
    op = _opener()
    body = urllib.parse.urlencode({"url": username}).encode()
    st, resp = _request(
        op, _DG, body,
        {"Content-Type": "application/x-www-form-urlencoded", "Referer": "https://downloadgram.org/", "Origin": "https://downloadgram.org"},
        timeout=40,
    )
    text = resp.decode("utf-8", "replace")
    if st != 200:
        logger.info("DownloadGram story HTTP %s for %s: %s", st, username, text[:120])
        return ([], "not_found") if st == 404 else (None, None)
    text = text.replace("\\x20", " ").replace("\\x22", '"').replace("\\/", "/").replace("\\x3D", "=")
    items: list = []
    pending_thumb: Optional[str] = None
    for attr, token in _DG_TOKEN_RE.findall(text):
        payload = _dg_token_payload(token) or {}
        media_url = str(payload.get("url") or "")
        if attr == "src":
            pending_thumb = media_url
            continue
        if not payload.get("force", True):
            continue
        sid = _story_id_from_cache_key(pending_thumb or "") or _story_id_from_cache_key(media_url)
        fname = str(payload.get("filename") or "").lower()
        kind = "video" if fname.endswith(".mp4") or "/o1/v/" in media_url else "photo"
        pending_thumb = None
        items.append(_Story(sid, kind, "https://cdn.downloadgram.org/?token=" + token, "downloadgram"))
    return items, None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
_SOURCES = (("storynavigation", _sn_stories), ("downloadgram", _dg_stories))


def _select(stories: list, story_id: Optional[str]) -> tuple[list, bool]:
    """(انتخاب‌شده‌ها, شناسه پیدا شد؟)."""
    if not story_id:
        return stories[:STORY_ALBUM_CAP], True
    match = [s for s in stories if s.story_id and str(s.story_id) == str(story_id)]
    return match, bool(match)


def download_instagram_story(url: str, output_dir: Path) -> dl.DownloadResult:
    """استوری عمومی اینستاگرام را بدون کوکی می‌گیرد. در شکست StoryUnavailableError."""
    ref = parse_instagram_story_url(url)
    if ref is None:
        raise StoryUnavailableError("failed", "not a story url")
    if ref.highlight:
        # هیچ‌کدام از منابع رایگان تأییدشده هایلایت را برنگرداندند.
        raise StoryUnavailableError("highlight", ref.story_id or "")
    output_dir.mkdir(parents=True, exist_ok=True)
    saw_private = False
    saw_list = False          # منبعی فهرست استوری داد ولی شناسه‌ی خواسته‌شده در آن نبود
    saw_empty = False         # منبعی پاسخ داد ولی استوری فعالی نبود
    source_errors = 0
    for name, fn in _SOURCES:
        try:
            stories, status = fn(ref.username)
        except Exception as exc:
            logger.info("Instagram story source %s error for %s: %s", name, ref.username, type(exc).__name__)
            stories, status = None, None
        if status == "private":
            saw_private = True
            continue
        if stories is None:
            source_errors += 1
            continue
        if not stories:
            saw_empty = True
            continue
        chosen, found = _select(stories, ref.story_id)
        if not found:
            saw_list = True
            logger.info("Instagram story %s not among %d active stories of %s via %s.", ref.story_id, len(stories), ref.username, name)
            continue
        items = []
        for idx, s in enumerate(chosen):
            dest = output_dir / f"story_{s.story_id or idx + 1}.bin"
            try:
                saved = dl._download_media_to(s.url, dest, allow_photo=True, referer="https://www.instagram.com/")
            except Exception as exc:
                logger.info("Instagram story media download failed (%s): %s", name, type(exc).__name__)
                saved = None
            if saved:
                items.append(dl.MediaItem(saved, dl._kind_for_path(saved)))
        if items and len(items) == len(chosen):
            logger.info(
                "Instagram story download succeeded via %s for %s/%s (%d item(s): %s, %d bytes).",
                name, ref.username, ref.story_id or "*", len(items), ",".join(i.kind for i in items),
                sum(i.path.stat().st_size for i in items),
            )
            return dl.DownloadResult(items, f"Instagram story @{ref.username}")
        logger.info("Instagram story source %s listed %d item(s) but media download failed for %s.", name, len(chosen), ref.username)
        source_errors += 1
    if saw_private:
        raise StoryUnavailableError("private", ref.username)
    if ref.story_id and saw_list:
        raise StoryUnavailableError("expired", ref.story_id)
    if saw_empty and not source_errors:
        raise StoryUnavailableError("none", ref.username)
    if saw_empty or saw_list:
        raise StoryUnavailableError("none", ref.username)
    raise StoryUnavailableError("failed", ref.username)
