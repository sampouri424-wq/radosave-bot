"""Security helpers for @RadoSave_bot.

- private_only_gate: ignore groups/supergroups silently, leave groups the bot is added to,
  never answer channel posts (except the archive /setarchive binding, which never replies).
- Rate limiting / temporary block for floods, message length cap, callback_data validation.
- Network guard: outgoing connections to loopback/private/link-local/metadata addresses are refused
  (except the local bgutil PO-Token server on 127.0.0.1:4416), including after redirects.
- Log scrubbing: tokens/secrets are removed from every log record.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import threading
import time
from collections import defaultdict, deque

from telegram.ext import ApplicationHandlerStop

from app.config import ADMIN_CHAT_ID

logger = logging.getLogger("tg-downloader-bot.security")

# ---------------------------------------------------------------- private chats only
_SETARCHIVE_RE = re.compile(r"^/setarchive(?:@\w+)?\s*$", re.IGNORECASE)


# Channels the bot is allowed to stay in: the private Rado Archive and @RadoClub (never posts there).
ARCHIVE_CHAT_ID = -1005911960638


def _is_allowed_channel(chat) -> bool:
    try:
        cid = getattr(chat, "id", None)
        uname = (getattr(chat, "username", None) or "").lower()
        if cid == ARCHIVE_CHAT_ID or uname == "radoclub":
            return True
        from app.handlers import get_archive_channel_id
        archive = get_archive_channel_id()
        return archive is not None and cid == archive
    except Exception:
        return True  # if unsure, do not leave (never risk leaving the archive)


def _chat_type(update) -> str | None:
    chat = getattr(update, "effective_chat", None)
    return getattr(chat, "type", None) if chat is not None else None


async def private_only_gate(update, context) -> None:
    """Group -3 handler: only private chats with users are processed."""
    try:
        mcm = getattr(update, "my_chat_member", None)
        if mcm is not None:
            chat = getattr(mcm, "chat", None)
            ctype = getattr(chat, "type", None)
            status = getattr(getattr(mcm, "new_chat_member", None), "status", None)
            if ctype in {"group", "supergroup", "channel"} and status in {"member", "administrator", "restricted"}:
                if ctype == "channel" and _is_allowed_channel(chat):
                    raise ApplicationHandlerStop
                try:
                    await context.bot.leave_chat(chat.id)
                    logger.info("Left a group the bot was added to (chat type %s).", ctype)
                except Exception as exc:
                    logger.info("Could not leave group (%s).", type(exc).__name__)
            raise ApplicationHandlerStop
        if getattr(update, "channel_post", None) is not None or getattr(update, "edited_channel_post", None) is not None:
            post = getattr(update, "channel_post", None)
            text = (getattr(post, "text", None) or "").strip() if post is not None else ""
            if post is not None and _SETARCHIVE_RE.match(text):
                return  # archive binding: handled silently, never replies in the channel
            raise ApplicationHandlerStop
        ctype = _chat_type(update)
        if ctype is not None and ctype != "private":
            raise ApplicationHandlerStop
        user = getattr(update, "effective_user", None)
        if user is not None and getattr(user, "is_bot", False):
            raise ApplicationHandlerStop
    except ApplicationHandlerStop:
        raise
    except Exception as exc:  # never break processing because of the gate itself
        logger.warning("private_only_gate error: %s", type(exc).__name__)


# ---------------------------------------------------------------- rate limiting
MSG_LIMIT = int(os.getenv("RATE_MSG_PER_10S", "10"))
CB_LIMIT = int(os.getenv("RATE_CB_PER_10S", "20"))
WINDOW = 10.0
BLOCK_SECONDS = float(os.getenv("RATE_BLOCK_SECONDS", "60"))
MAX_TEXT_LEN = 4096          # Telegram's own message limit
MAX_CALLBACK_LEN = 64       # Telegram's own callback_data limit (bytes)
_CALLBACK_RE = re.compile(r"^[A-Za-z0-9_:\-]{1,64}$")

_hits: dict[tuple[int, str], deque] = defaultdict(deque)
_blocked_until: dict[int, float] = {}
_lock = threading.Lock()
_last_cleanup = 0.0


def _cleanup(now: float) -> None:
    global _last_cleanup
    if now - _last_cleanup < 60:
        return
    _last_cleanup = now
    for key in [k for k, dq in _hits.items() if not dq or now - dq[-1] > WINDOW]:
        _hits.pop(key, None)
    for uid in [u for u, t in _blocked_until.items() if t <= now]:
        _blocked_until.pop(uid, None)


def check_rate(user_id: int, kind: str, now: float | None = None) -> bool:
    """True if allowed. Flooding users get a short temporary block (silently ignored meanwhile)."""
    now = time.monotonic() if now is None else now
    limit = CB_LIMIT if kind == "cb" else MSG_LIMIT
    with _lock:
        _cleanup(now)
        until = _blocked_until.get(user_id)
        if until and until > now:
            return False
        dq = _hits[(user_id, kind)]
        while dq and now - dq[0] > WINDOW:
            dq.popleft()
        dq.append(now)
        if len(dq) > limit:
            _blocked_until[user_id] = now + BLOCK_SECONDS
            dq.clear()
            logger.warning("Rate limit: user %s temporarily blocked for %.0fs (%s flood).", user_id, BLOCK_SECONDS, kind)
            return False
    return True


def valid_callback_data(data) -> bool:
    return isinstance(data, str) and bool(_CALLBACK_RE.match(data)) and len(data.encode("utf-8")) <= MAX_CALLBACK_LEN


async def abuse_gate(update, context) -> None:
    """Group -2 handler: length caps, callback_data validation, per-user flood protection."""
    try:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not isinstance(uid, int):
            return
        query = getattr(update, "callback_query", None)
        if query is not None and not valid_callback_data(getattr(query, "data", None)):
            try:
                await query.answer()
            except Exception:
                pass
            raise ApplicationHandlerStop
        msg = getattr(update, "effective_message", None)
        if msg is not None and query is None:
            text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
            if isinstance(text, str) and len(text) > MAX_TEXT_LEN:
                raise ApplicationHandlerStop
        if uid == ADMIN_CHAT_ID:
            return  # owner is never rate limited
        from app import moderation
        if moderation.is_banned(uid):
            if moderation.should_refuse_banned(uid):
                try:
                    if query is not None:
                        await query.answer(moderation.BANNED_TEXT, show_alert=True)
                    elif msg is not None and _chat_type(update) == "private":
                        await msg.reply_text(moderation.BANNED_TEXT)
                except Exception:
                    pass
            raise ApplicationHandlerStop
        if not check_rate(uid, "cb" if query is not None else "msg"):
            raise ApplicationHandlerStop
    except ApplicationHandlerStop:
        raise
    except Exception as exc:
        logger.warning("abuse_gate error: %s", type(exc).__name__)


# ---------------------------------------------------------------- network guard (SSRF)
_ALLOWED_LOCAL = {("127.0.0.1", 4416), ("::1", 4416)}
_guard_installed = False


def ip_is_blocked(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.split("%")[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified)


def _check_address(sock, address) -> None:
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    if not isinstance(address, tuple) or len(address) < 2:
        return
    host, port = str(address[0]), address[1]
    if (host, port) in _ALLOWED_LOCAL:
        return
    if ip_is_blocked(host):
        logger.warning("Network guard blocked an outgoing connection to a non-public address.")
        raise OSError("connection to non-public address blocked")


def install_network_guard() -> None:
    """Refuse TCP connections to internal addresses for every library (urllib, requests, aiohttp, yt-dlp, ffmpeg is separate)."""
    global _guard_installed
    if _guard_installed or os.getenv("DISABLE_NETWORK_GUARD") == "1":
        return
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def connect(self, address):
        _check_address(self, address)
        return orig_connect(self, address)

    def connect_ex(self, address):
        _check_address(self, address)
        return orig_connect_ex(self, address)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    _guard_installed = True


def is_public_http_url(url: str) -> bool:
    """http(s) only, no credentials games, host must not be an internal IP literal or localhost."""
    import urllib.parse
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"}:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost") or host.endswith(".internal") or host.endswith(".local"):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return not ip_is_blocked(host)


# ---------------------------------------------------------------- log scrubbing
_SCRUB = [
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"), "[redacted-token]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[redacted-pat]"),
    (re.compile(r"(?i)\b(api[_-]?hash|secret[_-]?token|webhook[_-]?secret)\b\s*[=:]\s*\S+"), r"\1=[redacted]"),
    (re.compile(r"(?i)\b(?:https?|socks5h?|socks4)://[^\s/@:]+:[^\s/@]+@"), "[proxy-auth]@"),
]


def _env_secret_values() -> list[str]:
    vals = []
    for name, value in os.environ.items():
        up = name.upper()
        if any(k in up for k in ("TOKEN", "HASH", "SECRET", "COOKIE", "PASSWORD", "PAT")) and value and len(value) >= 12:
            vals.append(value)
    return vals


def scrub_text(text: str) -> str:
    s = str(text)
    for value in _env_secret_values():
        if value in s:
            s = s.replace(value, "[redacted]")
    for rx, repl in _SCRUB:
        s = rx.sub(repl, s)
    return s


class ScrubFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            clean = scrub_text(msg)
            if clean != msg:
                record.msg = clean
                record.args = None
            if record.exc_info and record.exc_info[1] is not None:
                import traceback
                tb = "".join(traceback.format_exception(*record.exc_info))
                record.exc_text = scrub_text(tb)
                record.exc_info = None
            elif record.exc_text:
                record.exc_text = scrub_text(record.exc_text)
        except Exception:
            pass
        return True


def install_log_scrubber() -> None:
    root = logging.getLogger()
    flt = ScrubFilter()
    for h in root.handlers:
        if not any(isinstance(f, ScrubFilter) for f in h.filters):
            h.addFilter(flt)
    if not root.handlers:
        root.addFilter(flt)
