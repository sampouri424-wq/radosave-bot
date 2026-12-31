"""Persistent per-user subtitle style and font defaults."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import zlib
import base64
from pathlib import Path

from app import config
from app.subtitle_fonts import FONTS, STYLES

logger = logging.getLogger("tg-downloader-bot.subtitle-prefs")
_lock = threading.RLock()
_data = None


def _path() -> Path:
    root = Path(os.getenv("DATA_DIR", config.DATA_DIR))
    if not root.exists() and str(root) == "/app/data":
        root = Path("/tmp/radosave-data")
    return root / "subtitle_preferences.json"


def clean(value) -> dict:
    value = value if isinstance(value, dict) else {}
    theme = value.get("theme", "default")
    font = value.get("font", "sahel")
    return {
        "theme": theme if isinstance(theme, str) and theme in STYLES else "default",
        "font": font if isinstance(font, str) and font in FONTS else "sahel",
    }


def for_target(value) -> dict:
    """Adapt a stored choice to the current subtitle language without rewriting storage."""
    item = clean(value)
    from app import subtitle_target
    if subtitle_target.is_english():
        if item["font"] not in subtitle_target.EN_FONTS:
            item["font"] = subtitle_target.DEFAULT_EN_FONT
    elif item["font"] in subtitle_target.EN_FONTS:
        item["font"] = "sahel"
    return item


def _stored(value) -> dict:
    out = clean(value)
    if isinstance(value, dict):
        try:
            ts = int(value.get("ts", 0) or 0)
        except (TypeError, ValueError):
            ts = 0
        if ts:
            out["ts"] = ts
    return out


OWNER_ID = "2066398246"
VERSION = 2


def _persisted(user_id, value) -> dict:
    old = value if isinstance(value, dict) else {}
    current = old.get("v") == VERSION
    item_in = dict(old)
    if not current:
        # Preserve what other users had before Sahel became the default.
        font = old.get("font", "vazirmatn")
        if str(user_id) == OWNER_ID and (not old.get("font") or font == "vazirmatn"):
            font = "sahel"
        item_in["font"] = font
    item = _stored(item_in)
    item["v"] = VERSION
    if not current:
        item["ts"] = max(int(time.time() * 1000), int(item.get("ts", 0)) + 1)
    return item


def _load() -> dict:
    global _data
    with _lock:
        if _data is None:
            try:
                p = _path()
                raw = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
                _data = {str(k): _persisted(k, v) for k, v in raw.items()} if isinstance(raw, dict) else {}
                if isinstance(raw, dict) and any(not isinstance(v, dict) or v.get("v") != VERSION for v in raw.values()):
                    try:
                        _write()
                    except Exception as exc:
                        logger.warning("Could not save migrated subtitle preferences: %s", type(exc).__name__)
            except Exception as exc:
                logger.warning("Could not load subtitle preferences: %s", type(exc).__name__)
                if _data is None:
                    _data = {}
        return _data


def _key(user_id) -> str:
    from app import subtitle_target
    return f"{user_id}:en" if subtitle_target.is_english() else str(user_id)


def get(user_id) -> dict:
    with _lock:
        return for_target(_load().get(_key(user_id), {}))


def _write() -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(_load(), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def set(user_id, value: dict) -> None:
    with _lock:
        data = _load()
        item = clean(value)
        item["v"] = VERSION
        previous = int(data.get(_key(user_id), {}).get("ts", 0))
        item["ts"] = max(int(time.time() * 1000), previous + 1)
        data[_key(user_id)] = item
        try:
            _write()
        except Exception as exc:
            logger.warning("Could not save subtitle preferences: %s", type(exc).__name__)


def snapshot() -> dict:
    with _lock:
        return {k: clean(v) for k, v in _load().items()}


def restore(remote: dict) -> None:
    with _lock:
        data = _load()
        changed = False
        for k, v in (remote or {}).items():
            key = str(k)
            legacy = not isinstance(v, dict) or v.get("v") != VERSION
            if legacy and key in data:
                original = _stored(v).get("ts", 0)
                if original < data[key].get("ts", 0):
                    continue
            item = _persisted(key, v)
            if key not in data or item.get("ts", 0) > data[key].get("ts", 0):
                data[key] = item
                changed = True
        if changed:
            try:
                _write()
            except Exception:
                pass


def pinned_entries() -> list:
    with _lock:
        data = _load()
        if not data:
            return []
        items = sorted(data.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)
        while items:
            # Named values survive future reordering of the menus.
            compact = {k: [v["theme"], v["font"], v.get("ts", 0), v.get("v", VERSION)] for k, v in items}
            raw = json.dumps(compact, separators=(",", ":")).encode("utf-8")
            blob = base64.b64encode(zlib.compress(raw, 9)).decode("ascii")
            if len(blob) <= 900:
                return [{"sp": blob}]
            items = items[:max(0, len(items) - max(1, len(items) // 10))]
        return []


_remote_seen = False


def note_pinned_text(text) -> None:
    global _remote_seen
    if not text or chr(10) not in text:
        _remote_seen = bool(text) or _remote_seen
        return
    try:
        data = json.loads(text.split(chr(10), 1)[1].strip() or "[]")
        for entry in data if isinstance(data, list) else []:
            if isinstance(entry, dict) and "sp" in entry:
                decoded = json.loads(zlib.decompress(base64.b64decode(entry["sp"])).decode("utf-8"))
                restore({k: {"theme": v[0], "font": v[1], "ts": v[2],
                             "v": v[3] if len(v) > 3 else 1} for k, v in decoded.items()})
        _remote_seen = True
    except Exception as exc:
        logger.warning("Could not restore archived subtitle preferences: %s", type(exc).__name__)
