import json
import logging
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.config import LINK_TTL_SECONDS
from app.i18n import DEFAULT_LANG, SUPPORTED_LANGS

logger = logging.getLogger("tg-downloader-bot.storage")


@dataclass
class PendingLink:
    url: str
    user_id: int
    created_at: float


class LinkStore:
    """نگهداری موقت لینک‌ها با شناسه کوتاه برای رعایت محدودیت ۶۴ بایتی callback_data تلگرام."""

    def __init__(self, ttl_seconds: int = LINK_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._items: dict[str, PendingLink] = {}

    def _cleanup(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._items.items() if now - v.created_at > self._ttl]
        for key in expired:
            self._items.pop(key, None)

    def put(self, url: str, user_id: int) -> str:
        self._cleanup()
        token = secrets.token_hex(4)
        self._items[token] = PendingLink(url=url, user_id=user_id, created_at=time.monotonic())
        return token

    def get(self, token: str) -> Optional[PendingLink]:
        self._cleanup()
        return self._items.get(token)

    def pop(self, token: str) -> Optional[PendingLink]:
        self._cleanup()
        return self._items.pop(token, None)


class UserLangStore:
    """ذخیره زبان انتخابی هر کاربر (فارسی یا انگلیسی) با پایداری روی فایل JSON."""

    def __init__(self, path: str = "/app/data/user_langs.json") -> None:
        self._path = Path(path)
        self._langs: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self._path.is_file():
                data = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._langs = {str(k): v for k, v in data.items() if v in SUPPORTED_LANGS}
        except Exception as exc:
            logger.warning("Could not load user languages: %s", exc)

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(self._langs, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Could not persist user languages: %s", exc)

    def get(self, user_id: Optional[int], fallback: str = DEFAULT_LANG) -> str:
        if user_id is None:
            return fallback
        return self._langs.get(str(user_id), fallback)

    def set(self, user_id: int, lang: str) -> None:
        if lang not in SUPPORTED_LANGS:
            return
        self._langs[str(user_id)] = lang
        self._save()



PLATFORMS = {"instagram", "tiktok", "youtube", "threads", "x", "soundcloud", "spotify", "facebook", "pinterest", "reddit"}


@dataclass
class PendingDownload:
    """دانلودی که کاربر انتخاب کرده ولی هنوز عضو کانال نشده است."""
    url: str
    media_type: str
    quality: str
    user_id: int
    chat_id: Optional[int] = None
    message_id: Optional[int] = None


class UserFlowStore:
    """وضعیت جریان کاربر: پلتفرم انتخاب‌شده و دانلود در انتظار عضویت (در حافظه)."""

    def __init__(self) -> None:
        self._platforms: dict[int, str] = {}
        self._pending: dict[int, PendingDownload] = {}

    def set_platform(self, user_id: int, platform: str) -> None:
        if platform in PLATFORMS:
            self._platforms[user_id] = platform

    def get_platform(self, user_id: Optional[int]) -> Optional[str]:
        if user_id is None:
            return None
        return self._platforms.get(user_id)

    def set_pending(self, user_id: int, pending: PendingDownload) -> None:
        self._pending[user_id] = pending

    def get_pending(self, user_id: int) -> Optional[PendingDownload]:
        return self._pending.get(user_id)

    def pop_pending(self, user_id: int) -> Optional[PendingDownload]:
        return self._pending.pop(user_id, None)
