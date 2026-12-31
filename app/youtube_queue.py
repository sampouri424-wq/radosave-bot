"""Ordered FIFO download queue for ALL platforms (one heavy download/upload at a time).

Why: concurrent downloads of several users' videos can burst Cobalt into HTTP 429 and can
push Render's 512 MB RAM into an OOM crash. This queue runs exactly one download job at a
time, in arrival order, across YouTube, Spotify, Instagram, X/Twitter, TikTok, SoundCloud,
Threads and any other platform.

Rules implemented here:
- Strict FIFO, 1 active job at a time. The slot is held from the start of the download until
  the upload (and temp-file cleanup) is finished, so only one heavy file is in flight.
- Instant cache hits never call this module (handlers check the repeat cache first).
- In-flight deduplication: a request whose (normalized_url, mode, quality) key is already
  running or waiting becomes a *follower*. It does not take a queue slot and does not call
  the downloader; it waits for the leader to finish and then is served from the cache.
- Smart Cobalt pacing: a minimum gap (COBALT_MIN_INTERVAL_SECONDS, default 6) is enforced
  only when a Cobalt-backed job (YouTube / Spotify) starts and the previously finished job
  was also Cobalt-backed. Non-Cobalt platforms start immediately when they reach the front.
- Safety cap on waiting jobs (DOWNLOAD_QUEUE_MAX_PENDING, default 25) -> QueueFullError.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
import urllib.parse
from collections import deque
from typing import Awaitable, Callable, Hashable, Optional

logger = logging.getLogger("tg-downloader-bot.queue")

AsyncCallback = Optional[Callable[..., Awaitable[None]]]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _default_interval() -> float:
    # Existing test suites run real handler flows back-to-back; keep them fast unless the
    # interval is set explicitly. The queue's own tests set the interval explicitly.
    base = os.path.basename(sys.argv[0] or "")
    if base.startswith("test_") and "COBALT_MIN_INTERVAL_SECONDS" not in os.environ:
        return 0.0
    return 6.0


COBALT_MIN_INTERVAL_SECONDS = _env_float("COBALT_MIN_INTERVAL_SECONDS", _default_interval())
DOWNLOAD_QUEUE_MAX_PENDING = _env_int("DOWNLOAD_QUEUE_MAX_PENDING", 25)

_YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
}
_SPOTIFY_HOSTS = {"spotify.com", "open.spotify.com", "spotify.link", "www.spotify.link"}


class QueueFullError(Exception):
    """Raised when too many jobs are already waiting."""


def is_cobalt_backed_url(url: str) -> bool:
    """YouTube and Spotify downloads go through Cobalt (rate-limited); others do not."""
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    if host in _YOUTUBE_HOSTS or host.endswith(".youtube.com"):
        return True
    if host in _SPOTIFY_HOSTS or host.endswith(".spotify.com"):
        return True
    return False


class Ticket:
    """Handle returned by DownloadQueue.acquire()."""

    def __init__(self, queue: "DownloadQueue", key: Hashable, *, follower: bool, job: Optional["_Job"] = None):
        self._queue = queue
        self.key = key
        self.follower = follower
        self._job = job
        self.position = 0
        self.leader_succeeded: Optional[bool] = None
        self._released = False
        self._paused = False

    def pause(self) -> None:
        q, job = self._queue, self._job
        if self.follower or self._released or job is None or q._active is not job:
            return
        q._active = None
        q._active_count -= 1
        self._paused = True
        q._kick()

    async def resume(self) -> None:
        if not self._paused or self._released or self._job is None:
            return
        q, job = self._queue, self._job
        self._paused = False
        job.granted = asyncio.get_running_loop().create_future()
        job.cobalt = False  # The video is already downloaded.
        job.on_start = None
        q._waiting.append(job)
        q._kick()
        await job.granted

    async def wait_turn(self) -> None:
        """Leader: block until this job reaches the front (calls on_start). Follower: no-op."""
        if self.follower or self._job is None:
            return
        await self._job.granted

    async def wait_leader(self) -> bool:
        """Follower: wait until the leader with the same key has completely finished.

        Returns True if the leader finished successfully (cache should be populated).
        """
        if not self.follower:
            return True
        entry = getattr(self, "_entry", None)
        if entry is None:
            return bool(self.leader_succeeded)
        await entry["done"].wait()
        self.leader_succeeded = bool(entry["ok"])
        return self.leader_succeeded

    def release(self, success: bool) -> None:
        """Leader: free the slot and wake followers. Safe to call more than once."""
        if self.follower or self._released or self._job is None:
            return
        self._released = True
        self._queue._finish(self._job, success)


class _Job:
    __slots__ = ("key", "cobalt", "on_queued", "on_start", "granted", "last_pos")

    def __init__(self, key, cobalt, on_queued, on_start):
        self.key = key
        self.cobalt = cobalt
        self.on_queued = on_queued
        self.on_start = on_start
        self.granted: asyncio.Future = asyncio.get_running_loop().create_future()
        self.last_pos: Optional[int] = None


class DownloadQueue:
    def __init__(
        self,
        min_interval: Optional[float] = None,
        max_pending: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.min_interval = COBALT_MIN_INTERVAL_SECONDS if min_interval is None else float(min_interval)
        self.max_pending = DOWNLOAD_QUEUE_MAX_PENDING if max_pending is None else int(max_pending)
        self._clock = clock
        self._waiting: deque[_Job] = deque()
        self._active: Optional[_Job] = None
        self._inflight: dict = {}
        self._last_finish_at: Optional[float] = None
        self._last_finish_cobalt = False
        self._scheduler: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # stats (useful for logs/tests)
        self.max_active_seen = 0
        self._active_count = 0

    # ---------- public ----------
    @property
    def pending_count(self) -> int:
        return len(self._waiting)

    @property
    def busy(self) -> bool:
        return self._active is not None

    def is_inflight(self, key: Hashable) -> bool:
        return key in self._inflight

    async def acquire(
        self,
        key: Hashable,
        *,
        cobalt: bool = False,
        on_queued: AsyncCallback = None,
        on_start: AsyncCallback = None,
        on_duplicate: AsyncCallback = None,
        dedupe: bool = True,
    ) -> Ticket:
        """Join the queue (or attach to an identical in-flight job as a follower)."""
        self._ensure_loop()

        if dedupe and key in self._inflight:
            ticket = Ticket(self, key, follower=True)
            ticket._entry = self._inflight[key]
            logger.info("Queue: identical request already in flight, coalescing: %r", (key,))
            if on_duplicate is not None:
                await self._safe_call(on_duplicate)
            return ticket

        idle = self._active is None and not self._waiting
        if not idle and len(self._waiting) >= self.max_pending:
            raise QueueFullError(f"download queue full ({len(self._waiting)} waiting)")

        job = _Job(key, bool(cobalt), on_queued, on_start)
        self._waiting.append(job)
        if dedupe:
            self._inflight[key] = {"done": asyncio.Event(), "ok": False, "job": job}

        if not idle:
            position = len(self._waiting)  # 1-based: 1 = next in line
            job.last_pos = position
            logger.info("Queue: job queued at position %d (cobalt=%s): %r", position, cobalt, (key,))
            if on_queued is not None:
                await self._safe_call(on_queued, position)

        self._kick()
        ticket = Ticket(self, key, follower=False, job=job)
        ticket.position = 0 if idle else len(self._waiting)
        return ticket

    # ---------- internals ----------
    def _ensure_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            # New event loop (e.g. separate asyncio.run calls in tests): reset loop-bound state.
            self._loop = loop
            self._wake = asyncio.Event()
            self._scheduler = None
            self._waiting = deque()
            self._active = None
            self._inflight = {}
            self._last_finish_at = None
            self._last_finish_cobalt = False

    @staticmethod
    async def _safe_call(cb, *args) -> None:
        try:
            await cb(*args)
        except Exception as exc:  # status-message edits must never break the queue
            logger.info("Queue callback failed: %s: %s", type(exc).__name__, str(exc)[:150])

    def _kick(self) -> None:
        if self._wake is not None:
            self._wake.set()
        if self._scheduler is None or self._scheduler.done():
            self._scheduler = asyncio.get_running_loop().create_task(self._run())

    def _pacing_delay(self, job: _Job) -> float:
        if not job.cobalt or not self._last_finish_cobalt or self._last_finish_at is None:
            return 0.0
        if self.min_interval <= 0:
            return 0.0
        elapsed = self._clock() - self._last_finish_at
        return max(0.0, self.min_interval - elapsed)

    async def _run(self) -> None:
        assert self._wake is not None
        while True:
            self._wake.clear()
            if self._active is None and self._waiting:
                job = self._waiting[0]
                delay = self._pacing_delay(job)
                if delay > 0:
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                    continue
                self._waiting.popleft()
                self._active = job
                self._active_count += 1
                self.max_active_seen = max(self.max_active_seen, self._active_count)
                if job.on_start is not None:
                    await self._safe_call(job.on_start)
                if not job.granted.done():
                    job.granted.set_result(True)
                await self._notify_positions()
                continue
            if not self._waiting and self._active is None:
                return  # idle: scheduler exits, restarted by _kick
            await self._wake.wait()

    async def _notify_positions(self) -> None:
        for idx, job in enumerate(list(self._waiting)):
            pos = idx + 1
            if job.last_pos != pos and job.on_queued is not None:
                job.last_pos = pos
                await self._safe_call(job.on_queued, pos)

    def _finish(self, job: _Job, success: bool) -> None:
        if self._active is job:
            self._active = None
            self._active_count = max(0, self._active_count - 1)
            self._last_finish_at = self._clock()
            self._last_finish_cobalt = job.cobalt
        else:
            # Cancelled / errored before its turn: drop it from the waiting line.
            try:
                self._waiting.remove(job)
            except ValueError:
                pass
            if not job.granted.done():
                job.granted.cancel()
        entry = self._inflight.get(job.key)
        if entry is not None and entry.get("job") is job:
            entry["ok"] = bool(success)
            entry["done"].set()
            self._inflight.pop(job.key, None)
        self._kick()


download_queue = DownloadQueue()
