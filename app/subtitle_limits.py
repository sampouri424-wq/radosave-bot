"""Limits for Persian subtitle jobs by non-admin users.

The admin is unlimited. Everyone else gets:
- one subtitle job at a time (the existing per-user download slot),
- at most one subtitle burn at a time, with later jobs queued,
- videos longer than 3 minutes rejected,
- at most 5 subtitle jobs per UTC day.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from app.config import ADMIN_CHAT_ID, DATA_DIR

logger = logging.getLogger("tg-downloader-bot.subtitle-limits")

MAX_DURATION_SECONDS = 3 * 60
DAILY_CAP = 5

TOO_LONG = (
    "⏱ این ویدیو بیشتر از ۳ دقیقه‌ست. برای زیرنویس فارسی، ویدیوی حداکثر ۳ دقیقه‌ای بفرست."
)
DAILY_LIMIT = (
    "⛔️ سهمیه امروزت برای زیرنویس فارسی تموم شده (۵ بار در روز). فردا دوباره امتحان کن."
)

_burn_lock: asyncio.Lock | None = None
_waiting: list[int] = []
_daily: dict[str, dict[str, int]] = {}
_loaded = False


def is_admin(user_id) -> bool:
    try:
        return int(user_id) == int(ADMIN_CHAT_ID)
    except (TypeError, ValueError):
        return False


def _path() -> Path:
    return Path(DATA_DIR) / "subtitle_daily.json"


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _load() -> None:
    global _loaded, _daily
    if _loaded:
        return
    _loaded = True
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _daily = {str(day): {str(uid): int(n) for uid, n in users.items()}
                      for day, users in data.items() if isinstance(users, dict)}
    except Exception:
        _daily = {}


def _save() -> None:
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        today = _today()
        kept = {day: users for day, users in _daily.items() if day >= today}
        path.write_text(json.dumps(kept, separators=(",", ":")), encoding="utf-8")
    except Exception as exc:
        logger.info("Could not save subtitle daily counts: %s", type(exc).__name__)


def daily_count(user_id) -> int:
    _load()
    return int(_daily.get(_today(), {}).get(str(user_id), 0))


def daily_exceeded(user_id) -> bool:
    if is_admin(user_id) or not user_id:
        return False
    return daily_count(user_id) >= DAILY_CAP


def note_started(user_id) -> None:
    if is_admin(user_id) or not user_id:
        return
    _load()
    day = _today()
    users = _daily.setdefault(day, {})
    users[str(user_id)] = int(users.get(str(user_id), 0)) + 1
    _save()


def too_long(user_id, duration) -> bool:
    if is_admin(user_id):
        return False
    try:
        return float(duration) > MAX_DURATION_SECONDS
    except (TypeError, ValueError):
        return False


def queue_text(position: int) -> str:
    digits = str(position).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    return f"⏳ در صف ساخت زیرنویس هستی. نفر {digits} در صف."


def _lock() -> asyncio.Lock:
    global _burn_lock
    if _burn_lock is None:
        _burn_lock = asyncio.Lock()
    return _burn_lock


class BurnSlot:
    """One concurrent subtitle burn for non-admin users."""

    def __init__(self, user_id, notify=None):
        self.user_id = user_id
        self.notify = notify
        self.acquired = False
        self.admin = is_admin(user_id)

    async def __aenter__(self):
        if self.admin:
            return self
        lock = _lock()
        if lock.locked():
            _waiting.append(id(self))
            position = len(_waiting)
            if self.notify is not None:
                try:
                    await self.notify(queue_text(position))
                except Exception:
                    pass
        try:
            await lock.acquire()
        finally:
            if id(self) in _waiting:
                _waiting.remove(id(self))
        self.acquired = True
        return self

    async def __aexit__(self, *args):
        if self.acquired:
            self.acquired = False
            _lock().release()
        return False
