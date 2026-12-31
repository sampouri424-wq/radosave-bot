"""Live download progress message for long downloads.

Download code runs in worker threads (asyncio.to_thread), and some of it in
ThreadPoolExecutor / deadline threads (Cobalt race, yt-dlp last resort). Those
threads do not inherit contextvars, so the reporter is registered per temporary
download directory and looked up from the file path reported by yt-dlp or the
bridge downloader.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import threading
import time

from app import jobstate
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Custom emoji from the pack radosave_ui_by_RadoSave_bot (fallback = the sticker's own emoji)
CE_DOWNLOAD = ("5875226351362908603", "⬇️")
CE_SIZE = ("5875070701748101884", "📦")
CE_SPEED = ("5875112702233287952", "⚡")
CE_TIME = ("5875007926506103501", "⏳")
CE_BAR_FULL = ("5875414582599622234", "🟨")
CE_BAR_EMPTY = ("5874945945833056315", "⬜")

SHOW_AFTER_SECONDS = 9.0
LARGE_FILE_BYTES = 20 * 1024 * 1024
MIN_EDIT_INTERVAL = 4.0
BAR_SEGMENTS = 10
LONG_VIDEO_BYTES = 100 * 1024 * 1024
MB = 1024 * 1024

_FA_DIGITS = str.maketrans("0123456789.", "۰۱۲۳۴۵۶۷۸۹٫")

_registry: dict[str, "ProgressReporter"] = {}
_registry_lock = threading.Lock()


def _key(path) -> str:
    return os.path.realpath(str(path))


def reporter_for_path(path) -> Optional["ProgressReporter"]:
    if not path:
        return None
    try:
        p = Path(_key(path))
    except Exception:
        return None
    with _registry_lock:
        if not _registry:
            return None
        for parent in (p, *p.parents):
            rep = _registry.get(str(parent))
            if rep is not None:
                return rep
    return None


def _num(value, lang: str, decimals: int = 1) -> str:
    s = f"{value:.{decimals}f}"
    return s.translate(_FA_DIGITS) if lang == "fa" else s


def _int(value, lang: str) -> str:
    s = str(int(value))
    return s.translate(_FA_DIGITS) if lang == "fa" else s


def _size(num_bytes: float, lang: str) -> str:
    if num_bytes < MB:
        kb = num_bytes / 1024
        return f"{_num(kb, lang, 0)} کیلوبایت" if lang == "fa" else f"{kb:.0f} KB"
    mb = num_bytes / MB
    if mb >= 1024:
        gb = mb / 1024
        return f"{_num(gb, lang, 2)} گیگابایت" if lang == "fa" else f"{gb:.2f} GB"
    return f"{_num(mb, lang)} مگابایت" if lang == "fa" else f"{mb:.1f} MB"


def _speed(bps: float, lang: str) -> str:
    if bps < MB:
        kb = bps / 1024
        return f"{_num(kb, lang, 0)} کیلوبایت بر ثانیه" if lang == "fa" else f"{kb:.0f} KB/s"
    mb = bps / MB
    return f"{_num(mb, lang)} مگابایت بر ثانیه" if lang == "fa" else f"{mb:.1f} MB/s"


def _duration(seconds: float, lang: str) -> str:
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if lang == "fa":
        parts = []
        if h:
            parts.append(f"{_int(h, lang)} ساعت")
        if m:
            parts.append(f"{_int(m, lang)} دقیقه")
        if s or not parts:
            parts.append(f"{_int(s, lang)} ثانیه")
        return " و ".join(parts)
    parts = []
    if h:
        parts.append(f"{h} hr")
    if m:
        parts.append(f"{m} min")
    if s or not parts:
        parts.append(f"{s} sec")
    return " ".join(parts)


def _emoji(ce: tuple[str, str], rich: bool) -> str:
    cid, alt = ce
    if not rich:
        return alt
    return f'<tg-emoji emoji-id="{cid}">{alt}</tg-emoji>'


def render_progress(lang: str, downloaded: float, total: Optional[float], speed: Optional[float],
                    eta: Optional[float], rich: bool = True, long_video: bool = False) -> str:
    """Build the progress message. rich=True uses <tg-emoji> (send with parse_mode HTML)."""
    lang = "fa" if lang == "fa" else "en"
    pct = None
    if total and total > 0:
        pct = max(0.0, min(100.0, downloaded * 100.0 / total))
    lines = []
    if lang == "fa":
        lines.append(f"{_emoji(CE_DOWNLOAD, rich)} <b>دارم فایلت رو آماده می‌کنم</b>" if rich
                     else f"{_emoji(CE_DOWNLOAD, rich)} دارم فایلت رو آماده می‌کنم")
    else:
        lines.append(f"{_emoji(CE_DOWNLOAD, rich)} <b>Preparing your file</b>" if rich
                     else f"{_emoji(CE_DOWNLOAD, rich)} Preparing your file")
    lines.append("")
    if pct is not None:
        filled = int(round(pct / 100.0 * BAR_SEGMENTS))
        if pct < 100 and filled == BAR_SEGMENTS:
            filled = BAR_SEGMENTS - 1
        if pct > 0 and filled == 0:
            filled = 1
        bar = _emoji(CE_BAR_FULL, rich) * filled + _emoji(CE_BAR_EMPTY, rich) * (BAR_SEGMENTS - filled)
        pct_txt = f"{_int(round(pct), lang)}٪" if lang == "fa" else f"{int(round(pct))}%"
        lines.append(f"{bar}  <b>{pct_txt}</b>" if rich else f"{bar}  {pct_txt}")
        lines.append("")
        if lang == "fa":
            lines.append(f"{_emoji(CE_SIZE, rich)} {_size(downloaded, lang)} از {_size(total, lang)}")
        else:
            lines.append(f"{_emoji(CE_SIZE, rich)} {_size(downloaded, lang)} of {_size(total, lang)}")
    else:
        if lang == "fa":
            lines.append(f"{_emoji(CE_SIZE, rich)} تا الان {_size(downloaded, lang)} دریافت شده")
        else:
            lines.append(f"{_emoji(CE_SIZE, rich)} {_size(downloaded, lang)} received so far")
    if speed and speed > 0:
        lines.append(f"{_emoji(CE_SPEED, rich)} {_speed(speed, lang)}")
    if eta is not None and eta >= 0 and pct is not None:
        d = _duration(eta, lang)
        lines.append(f"{_emoji(CE_TIME, rich)} حدود {d} دیگه" if lang == "fa" else f"{_emoji(CE_TIME, rich)} About {d} left")
    lines.append("")
    if long_video:
        lines.append(
            "این ویدیو طولانیه و ممکنه چند دقیقه طول بکشه. نگران نباش، دارم برات آماده‌اش می‌کنم. 🦁☀️"
            if lang == "fa" else
            "This is a long video and may take a few minutes. Don't worry, I'm preparing it for you. 🦁☀️"
        )
    else:
        lines.append("کمی صبر کن، به‌زودی می‌رسه 🦁☀️" if lang == "fa" else "Hang tight, it'll be ready soon 🦁☀️")
    text = "\n".join(lines)
    if not rich:
        text = text.replace("<b>", "").replace("</b>", "")
    return text


class ProgressReporter:
    """Collects progress from download threads and edits the status message in place."""

    def __init__(self, query, lang: str, directory, loop: Optional[asyncio.AbstractEventLoop] = None,
                 clock=time.monotonic, show_progress: bool = True):
        self.query = query
        # show_progress=False keeps collecting progress (monitor size, watchdog/size
        # checks) but never edits the status message. Used for every platform except YouTube.
        self.show_progress = show_progress
        self.lang = lang
        self.directory = _key(directory)
        self.loop = loop
        self.clock = clock
        self.started = clock()
        self.lock = asyncio.Lock()
        self.data_lock = threading.Lock()
        self.closed = False
        self.shown = False
        self.rich = True
        self.last_edit_at: Optional[float] = None
        self.blocked_until = 0.0
        self.last_text: Optional[str] = None
        self.task: Optional[asyncio.Task] = None
        # yt-dlp streams: key -> dict(done, total, finished, video_only, updated)
        self.streams: dict[str, dict] = {}
        self.stream_order: list[str] = []
        # bridge (Cobalt/Invidious) transfers: dest -> dict(done, total, updated)
        self.bridge: dict[str, dict] = {}
        self.speed: Optional[float] = None
        self.eta_hint: Optional[float] = None
        self.last_update = 0.0
        self.monitor = None
        self.long_video = False
        self.pending_monitor_size: Optional[int] = None
        self.applied_monitor_size: Optional[int] = None

    def note_size(self, size) -> None:
        """Called from download worker threads: only record plain numbers here.
        The monitor (which touches an asyncio.Event) is updated from the event loop."""
        try:
            if not size:
                return
            n = int(float(size))
            if n >= LONG_VIDEO_BYTES:
                self.long_video = True
            if self.pending_monitor_size is None or n > self.pending_monitor_size:
                self.pending_monitor_size = n
        except Exception:
            pass

    def apply_pending_size(self) -> None:
        """Event-loop side: hand the recorded size to the monitor."""
        try:
            n = self.pending_monitor_size
            if n and self.monitor is not None and n != self.applied_monitor_size:
                self.applied_monitor_size = n
                self.monitor.set_size(n)
        except Exception:
            pass

    # ---------- lifecycle ----------
    def start(self) -> None:
        self.loop = self.loop or asyncio.get_running_loop()
        with _registry_lock:
            _registry[self.directory] = self
        self.task = asyncio.create_task(self._run())

    async def close(self) -> None:
        """Stop updates. Waits for an in-flight edit so a late progress edit can never
        overwrite the uploading/done/error message written afterwards."""
        self.apply_pending_size()
        async with self.lock:
            self.closed = True
        with _registry_lock:
            if _registry.get(self.directory) is self:
                _registry.pop(self.directory, None)
        if self.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), timeout=20)
            except Exception:
                self.task.cancel()

    async def _run(self) -> None:
        try:
            while not self.closed:
                await asyncio.sleep(1.0)
                self.apply_pending_size()
                try:
                    await self.maybe_edit()
                except Exception as exc:  # never break anything
                    logger.info("Progress update skipped: %s: %s", type(exc).__name__, str(exc)[:120])
        except asyncio.CancelledError:
            pass

    # ---------- inputs from download threads ----------
    def on_ydl(self, d: dict) -> None:
        try:
            status = d.get("status")
            if status not in {"downloading", "finished", "error"}:
                return
            info = d.get("info_dict") or {}
            key = str(d.get("filename") or d.get("tmpfilename") or info.get("format_id") or "file")
            done = float(d.get("downloaded_bytes") or 0)
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            total = float(total) if total else None
            vcodec = info.get("vcodec")
            acodec = info.get("acodec")
            video_only = bool(vcodec and vcodec != "none" and acodec == "none")
            now = self.clock()
            with self.data_lock:
                st = self.streams.get(key)
                if st is None:
                    st = {"done": 0.0, "total": None, "finished": False, "video_only": video_only, "updated": now}
                    self.streams[key] = st
                    self.stream_order.append(key)
                elif st["finished"] and status == "downloading" and done < st["done"]:
                    # same file downloaded again (retry): forget earlier streams of the failed attempt
                    self.streams = {key: st}
                    self.stream_order = [key]
                    st["finished"] = False
                st["done"] = max(done, st["done"]) if status != "downloading" else done
                if total:
                    st["total"] = total
                st["video_only"] = video_only
                st["updated"] = now
                if status == "finished":
                    st["finished"] = True
                    if not st["total"]:
                        st["total"] = st["done"]
                elif status == "error":
                    self.streams.pop(key, None)
                    if key in self.stream_order:
                        self.stream_order.remove(key)
                sp = d.get("speed")
                if sp:
                    self.speed = float(sp)
                self.eta_hint = d.get("eta")
                self.bridge.clear()
                self.last_update = now
        except Exception as exc:
            logger.debug("progress hook error ignored: %s", exc)

    def on_bridge(self, dest, done: int, total: Optional[int]) -> None:
        try:
            now = self.clock()
            k = str(dest)
            with self.data_lock:
                b = self.bridge.get(k)
                if b is None:
                    b = {"done": 0, "total": None, "t0": now, "d0": 0, "speed": None, "updated": now}
                    self.bridge[k] = b
                if done < b["done"]:
                    b.update(done=0, t0=now, d0=0)
                b["done"] = done
                if total:
                    b["total"] = int(total)
                dt = now - b["t0"]
                if dt >= 1.0:
                    inst = (done - b["d0"]) / dt
                    b["speed"] = inst if b["speed"] is None else 0.6 * b["speed"] + 0.4 * inst
                    b["t0"], b["d0"] = now, done
                b["updated"] = now
                self.last_update = now
        except Exception as exc:
            logger.debug("bridge progress error ignored: %s", exc)

    # ---------- snapshot ----------
    def snapshot(self) -> Optional[dict]:
        with self.data_lock:
            if self.bridge:
                # Cobalt races several hosts at once: follow the transfer that is furthest along.
                b = max(self.bridge.values(), key=lambda x: x["done"])
                done = float(b["done"])
                total = float(b["total"]) if b.get("total") else None
                speed = b.get("speed")
                eta = (total - done) / speed if total and speed and speed > 0 else None
                return {"downloaded": done, "total": total, "speed": speed, "eta": eta}
            if not self.streams:
                return None
            done = sum(s["done"] for s in self.streams.values())
            current = self.streams[self.stream_order[-1]] if self.stream_order else None
            total = None
            if current is not None and not current["video_only"]:
                if all(s.get("total") for s in self.streams.values()):
                    total = sum(float(s["total"]) for s in self.streams.values())
                    if total < done:
                        total = None
            speed = self.speed
            eta = None
            if total and speed and speed > 0:
                eta = max(0.0, (total - done) / speed)
            return {"downloaded": done, "total": total, "speed": speed, "eta": eta}

    # ---------- output ----------
    async def maybe_edit(self) -> bool:
        if not self.show_progress:
            return False
        async with self.lock:
            if self.closed:
                return False
            snap = self.snapshot()
            if not snap or snap["downloaded"] <= 0:
                return False
            if snap["downloaded"] >= LONG_VIDEO_BYTES:
                self.long_video = True
            now = self.clock()
            if not self.shown:
                large = (snap["total"] or 0) >= LARGE_FILE_BYTES or snap["downloaded"] >= LARGE_FILE_BYTES
                if (now - self.started) < SHOW_AFTER_SECONDS and not large:
                    return False
            if now < self.blocked_until:
                return False
            if self.last_edit_at is not None and (now - self.last_edit_at) < MIN_EDIT_INTERVAL:
                return False
            rich_text = render_progress(self.lang, snap["downloaded"], snap["total"], snap["speed"], snap["eta"], rich=True, long_video=self.long_video)
            plain_text = render_progress(self.lang, snap["downloaded"], snap["total"], snap["speed"], snap["eta"], rich=False, long_video=self.long_video)
            text = rich_text if self.rich else plain_text
            if text == self.last_text:
                return False
            ok = await self._edit(text, plain_text)
            self.last_edit_at = self.clock()
            if ok:
                self.shown = True
                self.last_text = text if self.rich else plain_text
            return ok

    async def _edit(self, text: str, plain_text: str) -> bool:
        from telegram.error import BadRequest, RetryAfter, TelegramError

        async def do(t: str, rich: bool):
            lock = getattr(self.query, "_lock", None) if hasattr(self.query, "_selected") else None
            if lock is not None:
                async with lock:
                    if getattr(self.query, "_selected", False):
                        return None
                    if rich:
                        return await self.query._current.edit_message_text(t, parse_mode="HTML")
                    return await self.query._current.edit_message_text(t)
            if rich:
                return await self.query.edit_message_text(t, parse_mode="HTML")
            return await self.query.edit_message_text(t)

        try:
            await do(text, self.rich)
            return True
        except RetryAfter as exc:
            self._backoff(exc)
            return False
        except BadRequest as exc:
            msg = str(exc).lower()
            if "not modified" in msg:
                return True
            if self.rich:
                logger.info("Progress message with custom emoji rejected (%s); using plain text", str(exc)[:120])
                self.rich = False
                try:
                    await do(plain_text, False)
                    return True
                except RetryAfter as exc2:
                    self._backoff(exc2)
                    return False
                except TelegramError as exc2:
                    logger.info("Plain progress edit failed: %s", str(exc2)[:120])
                    return False
            logger.info("Progress edit failed: %s", str(exc)[:120])
            return False
        except TelegramError as exc:
            logger.info("Progress edit failed: %s: %s", type(exc).__name__, str(exc)[:120])
            return False
        except Exception as exc:
            logger.info("Progress edit failed: %s: %s", type(exc).__name__, str(exc)[:120])
            return False

    def _backoff(self, exc) -> None:
        ra = getattr(exc, "retry_after", 5)
        try:
            if hasattr(ra, "total_seconds"):
                ra = ra.total_seconds()
            ra = float(ra)
        except Exception:
            ra = 5.0
        self.blocked_until = self.clock() + max(ra, MIN_EDIT_INTERVAL) + 0.5
        logger.info("Progress edit hit flood control; pausing progress updates for %.1fs", ra)


def ydl_progress_hook(d: dict) -> None:
    info = d.get("info_dict") or {}
    path = d.get("filename") or d.get("tmpfilename") or info.get("_filename") or info.get("filepath")
    if jobstate.is_aborted_for_path(path):
        raise jobstate.DownloadAborted("download aborted: stalled with no progress")
    if (
        jobstate.check_size_limit(path, d.get("total_bytes"))
        or jobstate.check_size_limit(path, d.get("total_bytes_estimate"))
        or jobstate.check_size_limit(path, d.get("downloaded_bytes"))
    ):
        raise jobstate.DownloadAborted("download aborted: size limit exceeded")
    try:
        jobstate.note_progress(path, d.get("downloaded_bytes"))
        rep = reporter_for_path(path)
        if rep is not None:
            rep.on_ydl(d)
            rep.note_size(d.get("total_bytes") or d.get("total_bytes_estimate"))
    except Exception:
        pass


def bridge_progress(dest, done: int, total: Optional[int]) -> None:
    try:
        jobstate.check_size_limit(dest, total)
        jobstate.check_size_limit(dest, done)
        jobstate.note_progress(dest, done)
        rep = reporter_for_path(dest)
        if rep is not None:
            rep.on_bridge(dest, done, total)
            rep.note_size(total or done)
    except Exception:
        pass


_installed = False


def install_ydl_hook() -> None:
    """Attach the progress hook to every yt_dlp.YoutubeDL instance (all platforms/fallbacks)."""
    global _installed
    if _installed:
        return
    import yt_dlp

    orig_init = yt_dlp.YoutubeDL.__init__

    def _init(self, params=None, *args, **kwargs):
        orig_init(self, params, *args, **kwargs)
        try:
            self.add_progress_hook(ydl_progress_hook)
        except Exception:
            pass

    _init._radosave_progress = True  # type: ignore[attr-defined]
    yt_dlp.YoutubeDL.__init__ = _init
    _installed = True
