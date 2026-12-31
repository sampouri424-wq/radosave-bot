"""Moderation and policy for @RadoSave_bot (reports/ban hardening).

- /privacy and /terms (short Persian policy texts).
- Admin-only /block_url, /unblock_url, /ban, /unban.
- Blocked URLs/domains and banned users persist in a local JSON file and in the
  pinned auto-delete state message of the private archive channel (survives redeploys).
- Built-in adult-site blocklist; such links get the normal "unsupported site" reply.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
import zlib
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from app import config

logger = logging.getLogger("tg-downloader-bot.moderation")
_lock = threading.RLock()
_state: Optional[dict] = None
_refused_banned: set = set()
_remote_seen = False

PRIVACY_TEXT = (
    "🔒 حریم خصوصی @RadoSave_bot\n\n"
    "درود! برای کار کردن ربات فقط این‌ها نگه داشته می‌شود:\n"
    "• شناسه عددی تلگرام شما (برای شمارش کاربران، محدودیت هر کاربر و زبان انتخابی).\n"
    "• لینک‌هایی که خودتان برای دانلود می‌فرستید، فقط تا پایان همان دانلود.\n"
    "• نسخه‌ای از فایل‌های دانلودشده و وضعیت کارهای نیمه‌کاره در کانال خصوصی آرشیو ربات، برای تحویل فایل و ادامه کار بعد از ری‌استارت.\n"
    "• کوکی‌هایی که خودتان با /cookies می‌فرستید (با /clearcookies پاک می‌شود).\n\n"
    "ربات به شماره تلفن، مخاطبین یا پیام‌های دیگر شما دسترسی ندارد و اطلاعات را به کسی نمی‌فروشد یا نمی‌دهد.\n"
    "برای حذف اطلاعات یا گزارش محتوا، از دکمه «پشتیبانی» در منو به مدیر ربات پیام بدهید."
)
TERMS_TEXT = (
    "📜 شرایط استفاده @RadoSave_bot\n\n"
    "درود! با استفاده از این ربات می‌پذیرید که:\n"
    "• ربات فقط لینکی را دانلود می‌کند که خودتان می‌فرستید و فقط محتوای عمومی را که بدون ورود به حساب قابل دیدن است.\n"
    "• مسئولیت استفاده از فایل‌های دانلودشده و رعایت حق نشر با خود شماست.\n"
    "• محتوای بزرگسالان، خشونت شدید و سایت‌های پشتیبانی‌نشده دانلود نمی‌شوند.\n"
    "• ارسال پشت‌سرهم و اسپم باعث محدودیت موقت می‌شود.\n"
    "• ربات وابسته به اینستاگرام، یوتیوب، تیک‌تاک یا هیچ پلتفرم دیگری نیست.\n\n"
    "برای درخواست حذف محتوا (takedown) از دکمه «پشتیبانی» در منو به مدیر ربات پیام بدهید."
)
BANNED_TEXT = "⛔️ دسترسی شما به این ربات مسدود شده است."

# Common adult sites (registrable domains). Subdomains are covered too.
ADULT_DOMAINS = frozenset({
    "pornhub.com", "pornhub.org", "xvideos.com", "xvideos.es", "xnxx.com", "xhamster.com", "xhamster.desi",
    "xhamster2.com", "redtube.com", "youporn.com", "tube8.com", "spankbang.com", "beeg.com", "tnaflix.com",
    "eporner.com", "hqporner.com", "txxx.com", "hclips.com", "upornia.com", "drtuber.com", "sunporno.com",
    "porntrex.com", "motherless.com", "chaturbate.com", "stripchat.com", "bongacams.com", "livejasmin.com",
    "onlyfans.com", "fansly.com", "rule34.xxx", "rule34video.com", "nhentai.net", "hentaihaven.xxx",
    "hanime.tv", "e-hentai.org", "fapello.com", "erome.com", "brazzers.com", "youjizz.com", "porn.com",
    "4tube.com", "slutload.com", "empflix.com", "pornone.com", "sex.com", "xhamsterlive.com", "cam4.com",
    "myfreecams.com", "manyvids.com", "faphouse.com", "noodlemagazine.com", "thisvid.com", "heavy-r.com",
    "bestgore.com", "liveleak.com", "theync.com", "kaotic.com",
})


def _path() -> Path:
    root = Path(os.getenv("DATA_DIR", config.DATA_DIR))
    if not root.exists() and str(root) == "/app/data":
        root = Path("/tmp/radosave-data")
    return root / "moderation.json"


def _empty() -> dict:
    return {"blocked": {}, "banned": {}, "unblocked": {}, "unbanned": {}}


def _load() -> dict:
    global _state
    with _lock:
        if _state is None:
            st = _empty()
            try:
                p = _path()
                if p.is_file():
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    for k in st:
                        if isinstance(raw.get(k), dict):
                            st[k] = {str(a): int(b) for a, b in raw[k].items()}
            except Exception as exc:
                logger.warning("Could not load moderation state: %s", type(exc).__name__)
            _state = st
        return _state


def _now_after(*values) -> int:
    """Timestamp strictly newer than the given ones (changes within one second stay ordered)."""
    return max([int(time.time())] + [int(v) + 1 for v in values])


def _write() -> None:
    try:
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(_load(), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception as exc:
        logger.warning("Could not save moderation state: %s", type(exc).__name__)


def _schedule_remote_sync() -> None:
    try:
        from app import handlers
        handlers._request_auto_delete_remote_sync()
    except Exception:
        pass


def normalize_target(value: str) -> Optional[str]:
    """Return 'domain' or 'domain/path' (lower-case host, no scheme/www). None if invalid."""
    raw = (value or "").strip().strip("<>")
    if not raw or len(raw) > 500:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not host or "." not in host or any(c in host for c in " /\\"):
        return None
    if host.startswith("www."):
        host = host[4:]
    path = (parts.path or "").rstrip("/")
    query = parts.query or ""
    target = host + path + (("?" + query) if query else "")
    return target


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def is_adult_url(url: str) -> bool:
    t = normalize_target(url)
    if not t:
        return False
    host = t.split("/", 1)[0].split("?", 1)[0]
    return any(_host_matches(host, d) for d in ADULT_DOMAINS)


def is_blocked_url(url: str) -> bool:
    t = normalize_target(url)
    if not t:
        return False
    host = t.split("/", 1)[0].split("?", 1)[0]
    with _lock:
        blocked = list(_load()["blocked"])
    for b in blocked:
        bhost = b.split("/", 1)[0].split("?", 1)[0]
        if "/" in b or "?" in b:
            if t == b or t.rstrip("/") == b.rstrip("/"):
                return True
        elif _host_matches(host, bhost):
            return True
    return False


def block(value: str) -> Optional[str]:
    t = normalize_target(value)
    if not t:
        return None
    with _lock:
        st = _load()
        st["blocked"][t] = _now_after(st["unblocked"].get(t, 0), st["blocked"].get(t, 0))
        st["unblocked"].pop(t, None)
        _write()
    _schedule_remote_sync()
    return t


def unblock(value: str) -> Optional[str]:
    t = normalize_target(value)
    if not t:
        return None
    with _lock:
        st = _load()
        existed = t in st["blocked"]
        st["unblocked"][t] = _now_after(st["blocked"].get(t, 0), st["unblocked"].get(t, 0))
        st["blocked"].pop(t, None)
        _write()
    _schedule_remote_sync()
    return t if existed else ""


def is_banned(user_id) -> bool:
    if not user_id:
        return False
    with _lock:
        return str(user_id) in _load()["banned"]


def ban(user_id: int) -> None:
    with _lock:
        st = _load()
        k = str(user_id)
        st["banned"][k] = _now_after(st["unbanned"].get(k, 0), st["banned"].get(k, 0))
        st["unbanned"].pop(k, None)
        _write()
    _schedule_remote_sync()


def unban(user_id: int) -> bool:
    with _lock:
        st = _load()
        k = str(user_id)
        existed = k in st["banned"]
        st["unbanned"][k] = _now_after(st["banned"].get(k, 0), st["unbanned"].get(k, 0))
        st["banned"].pop(k, None)
        _write()
    _refused_banned.discard(int(user_id))
    _schedule_remote_sync()
    return existed


def should_refuse_banned(user_id) -> bool:
    """True only the first time a banned user is refused (one polite refusal)."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    with _lock:
        if uid in _refused_banned:
            return False
        _refused_banned.add(uid)
        return True


def pinned_entries() -> list:
    with _lock:
        st = _load()
        if not any(st[k] for k in st):
            return []
        raw = json.dumps(st, separators=(",", ":")).encode("utf-8")
        blob = base64.b64encode(zlib.compress(raw, 9)).decode("ascii")
        if len(blob) > 1200:
            logger.warning("Moderation state too large for pinned state (%d chars); kept locally only.", len(blob))
            return []
        return [{"mod": blob}]


def note_pinned_text(text) -> None:
    """Merge moderation state saved in the archive channel's pinned state (newer timestamp wins)."""
    global _remote_seen
    if not text or "\n" not in text:
        return
    try:
        data = json.loads(text.split("\n", 1)[1].strip() or "[]")
        for entry in data if isinstance(data, list) else []:
            if isinstance(entry, dict) and "mod" in entry:
                remote = json.loads(zlib.decompress(base64.b64decode(entry["mod"])).decode("utf-8"))
                _merge(remote)
        _remote_seen = True
    except Exception as exc:
        logger.warning("Could not restore moderation state: %s", type(exc).__name__)


def _merge(remote: dict) -> None:
    with _lock:
        st = _load()
        changed = False
        for active, removed in (("blocked", "unblocked"), ("banned", "unbanned")):
            for src, dst in ((active, removed), (removed, active)):
                for k, ts in (remote.get(src) or {}).items():
                    k, ts = str(k), int(ts)
                    if ts > st[dst].get(k, 0) and ts > st[src].get(k, 0):
                        st[src][k] = ts
                        st[dst].pop(k, None)
                        changed = True
                    elif k not in st[src] and k not in st[dst]:
                        st[src][k] = ts
                        changed = True
        if changed:
            _write()


def reset_for_tests() -> None:
    global _state
    with _lock:
        _state = _empty()
        _refused_banned.clear()
        try:
            p = _path()
            if p.exists():
                p.unlink()
        except Exception:
            pass


# ---------------------------------------------------------------- commands
def _is_admin(update) -> bool:
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    return (getattr(user, "id", None) == config.ADMIN_CHAT_ID
            and getattr(chat, "type", "private") == "private")


async def privacy_command(update, context) -> None:
    if getattr(getattr(update, "effective_chat", None), "type", "private") != "private":
        return
    await update.effective_message.reply_text(PRIVACY_TEXT)


async def terms_command(update, context) -> None:
    if getattr(getattr(update, "effective_chat", None), "type", "private") != "private":
        return
    await update.effective_message.reply_text(TERMS_TEXT)


def _arg(context) -> str:
    args = getattr(context, "args", None) or []
    return args[0] if args else ""


async def block_url_command(update, context) -> None:
    if not _is_admin(update):
        return
    arg = _arg(context)
    if not arg:
        with _lock:
            items = sorted(_load()["blocked"])
        listing = "\n".join(f"• {x}" for x in items[:50]) or "(خالی)"
        await update.effective_message.reply_text(
            "استفاده: /block_url <لینک یا دامنه>\n\nلینک‌ها و دامنه‌های مسدود:\n" + listing)
        return
    t = block(arg)
    if not t:
        await update.effective_message.reply_text("لینک یا دامنه معتبر نیست.")
        return
    await update.effective_message.reply_text(f"⛔️ مسدود شد: {t}")


async def unblock_url_command(update, context) -> None:
    if not _is_admin(update):
        return
    arg = _arg(context)
    if not arg:
        await update.effective_message.reply_text("استفاده: /unblock_url <لینک یا دامنه>")
        return
    t = unblock(arg)
    if t is None:
        await update.effective_message.reply_text("لینک یا دامنه معتبر نیست.")
    elif t == "":
        await update.effective_message.reply_text("این مورد در فهرست مسدودها نبود. (همان‌طور که وارد کردی بنویس)")
    else:
        await update.effective_message.reply_text(f"✅ رفع مسدودی شد: {t}")


def _uid(context) -> Optional[int]:
    try:
        return int(_arg(context))
    except (TypeError, ValueError):
        return None


async def ban_command(update, context) -> None:
    if not _is_admin(update):
        return
    uid = _uid(context)
    if uid is None:
        with _lock:
            items = sorted(_load()["banned"])
        listing = "\n".join(f"• {x}" for x in items[:50]) or "(خالی)"
        await update.effective_message.reply_text("استفاده: /ban <user_id>\n\nکاربران مسدود:\n" + listing)
        return
    if uid == config.ADMIN_CHAT_ID:
        await update.effective_message.reply_text("مدیر ربات قابل مسدود کردن نیست.")
        return
    ban(uid)
    await update.effective_message.reply_text(f"⛔️ کاربر {uid} مسدود شد.")


async def unban_command(update, context) -> None:
    if not _is_admin(update):
        return
    uid = _uid(context)
    if uid is None:
        await update.effective_message.reply_text("استفاده: /unban <user_id>")
        return
    existed = unban(uid)
    await update.effective_message.reply_text(
        f"✅ مسدودی کاربر {uid} برداشته شد." if existed else f"کاربر {uid} مسدود نبود.")
