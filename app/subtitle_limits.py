"""Limits for Persian subtitle jobs by non-admin users.

The admin is unlimited. Everyone else gets:
- one subtitle job at a time (the existing per-user download slot),
- at most one subtitle burn at a time, with later jobs queued,
- videos longer than 10 minutes rejected,
- at most 6 subtitle jobs per UTC day.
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

MAX_DURATION_SECONDS = 10 * 60
DAILY_CAP = 6

TOO_LONG = (
    "⏱ این ویدیو بیشتر از ۱۰ دقیقه‌ست. برای زیرنویس، ویدیوی حداکثر ۱۰ دقیقه‌ای بفرست."
)
DAILY_LIMIT = (
    "⛔️ سهمیه امروزت برای زیرنویس تموم شده (۶ بار در روز). فردا دوباره امتحان کن."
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


def refund_started(user_id) -> None:
    """سهمیه‌ی روزانه‌ی کاری که به‌خاطر طول ویدیو رد شد برگردانده می‌شود."""
    if is_admin(user_id) or not user_id:
        return
    _load()
    users = _daily.get(_today(), {})
    key = str(user_id)
    if int(users.get(key, 0)) > 0:
        users[key] = int(users[key]) - 1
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
        # Only one burn at a time in the whole bot (admin included) to stay within 512 MB.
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


MEMORY_WAIT_MESSAGE = "⏳ حافظه‌ی سرور الان پره؛ کارت توی صف می‌مونه و به‌محض آزاد شدن حافظه خودکار شروع می‌شه."
MEMORY_FULL_MESSAGE = "⚠️ حافظه‌ی سرور الان برای ساخت این زیرنویس کافی نیست. لطفاً چند دقیقه‌ی دیگه دوباره امتحان کن."


def memory_ratio():
    """Share of the memory limit in use, not counting reclaimable file cache
    (a large downloaded video sitting in the page cache is not real pressure)."""
    try:
        from app import selfheal
        usage, limit = selfheal.memory_usage()
        inactive_file = 0
        for stat_path in ("/sys/fs/cgroup/memory.stat", "/sys/fs/cgroup/memory/memory.stat"):
            try:
                for line in Path(stat_path).read_text().splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[0] in ("inactive_file", "total_inactive_file"):
                        inactive_file = int(parts[1])
                        break
                break
            except Exception:
                continue
        if limit:
            return max(0, usage - inactive_file) / limit
    except Exception:
        pass
    return 0.0


async def wait_for_memory_room(notify=None, threshold: float = 0.80, max_wait: float = 180.0) -> bool:
    """If memory is close to the limit, wait for it to free up instead of crashing."""
    import gc
    ratio = memory_ratio()
    if ratio < threshold:
        return True
    gc.collect()
    if notify is not None:
        try:
            await notify(MEMORY_WAIT_MESSAGE)
        except Exception:
            pass
    waited = 0.0
    while waited < max_wait:
        await asyncio.sleep(3.0)
        waited += 3.0
        gc.collect()
        if memory_ratio() < threshold:
            logger.info("Subtitle memory wait ended after %.0fs", waited)
            return True
    logger.warning("Subtitle memory still high after %.0fs wait", waited)
    return False


def release_memory() -> None:
    import gc
    gc.collect()

