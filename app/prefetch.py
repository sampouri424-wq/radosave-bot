"""Silent background prefetch of the original media right after a link is sent.

When a user sends a link and the bot displays the type/quality menu, we start
downloading the original file in the background:
- Video platforms (Instagram, TikTok, X/Twitter, Threads, Facebook, YouTube):
  download_video(url, tmp_dir, "best", user_id).
  YouTube prefetches are capped at YOUTUBE_PREFETCH_MAX_BYTES (300 MB); if the
  estimated or actual size exceeds 300 MB the prefetch is abandoned silently.
- Audio-only platforms (SoundCloud, Spotify):
  download_audio(url, tmp_dir, as_voice=False, user_id=user_id), preserving
  Spotify metadata (spotify_meta.json + thumbnail) in tmp_dir.

Safety guarantees:
- Respects the global FIFO download_queue (dedupe=False so real requests never
  coalesce onto a silent prefetch) and download_semaphore.
- Skipped if the queue is busy/non-empty, if the user already has a real download
  running, if the original is already cached, or if the user has not joined the
  required channel (checked quietly in the background without delaying the menu).
- At most one prefetch per user; starting a new one cancels and cleans up the old one.
- Active unadopted prefetches are cancelled when any real download needs the queue
  (preventing starvation), on cancel/back-to-menu/new link, or after ~2 minutes.
- Temp directories are always deleted (after the worker thread exits if running,
  immediately if already finished, or by the adopter after delivery).
- Completely silent: no user messages, no archive posts, no restart-notice records,
  no monitor failure tickets.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Awaitable, Callable, Optional

from app import jobstate
from app.downloader import (
    is_instagram_url,
    is_soundcloud_url,
    is_threads_url,
    is_tiktok_url,
    is_twitter_url,
    is_youtube_url,
)
from app.fb_pinterest import is_facebook_url, is_pinterest_url
from app.reddit import is_reddit_url
from app.ig_story import is_instagram_story_url
from app.spotify import is_spotify_url
from app.youtube_queue import is_cobalt_backed_url

logger = logging.getLogger("tg-downloader-bot.prefetch")

YOUTUBE_PREFETCH_MAX_BYTES = 300 * 1024 * 1024  # 300 MB cap for YouTube prefetch only
PREFETCH_TTL_SECONDS = 120.0                    # ~2 minutes without a user choice


def is_prefetchable_url(url: str) -> bool:
    """True for platforms that show a type/quality menu and support background prefetch."""
    if not url:
        return False
    if is_pinterest_url(url) or is_instagram_story_url(url):
        return False
    return (
        is_instagram_url(url)
        or is_tiktok_url(url)
        or is_twitter_url(url)
        or is_threads_url(url)
        or is_facebook_url(url)
        or is_reddit_url(url)
        or is_soundcloud_url(url)
        or is_spotify_url(url)
        or is_youtube_url(url)
    )


def _result_total_bytes(result) -> int:
    total = 0
    for item in getattr(result, "items", ()) or ():
        try:
            total += item.path.stat().st_size
        except OSError:
            pass
    return total


class PrefetchEntry:
    """Tracks one background prefetch belonging to a single user."""

    def __init__(self, user_id: int, url: str, norm_url: str, audio_only: bool) -> None:
        self.user_id = user_id
        self.url = url
        self.norm_url = norm_url
        self.audio_only = audio_only
        self.media_type = "audio" if audio_only else "video"
        self.quality = "audio" if audio_only else "best"
        self.state = "checking"  # checking | downloading | ready | failed | cancelled
        self.adopted = False
        self.cancelled = False
        self.in_thread = False
        self.tmp_dir: Optional[Path] = None
        self.result = None
        self.audio_result: Optional[tuple[Path, str]] = None
        self.job: Optional[jobstate.Job] = None
        self.ticket = None
        self.done_event = asyncio.Event()
        self.task: Optional[asyncio.Task] = None
        self.ttl_handle: Optional[asyncio.TimerHandle] = None

    def cancel_ttl(self) -> None:
        h = self.ttl_handle
        self.ttl_handle = None
        if h is not None:
            try:
                h.cancel()
            except Exception:
                pass

    def take_ticket(self):
        t = self.ticket
        self.ticket = None
        return t

    def release_ticket(self, ok: bool = False) -> None:
        t = self.take_ticket()
        if t is not None:
            try:
                t.release(ok)
            except Exception:
                pass

    def take_job(self) -> Optional[jobstate.Job]:
        j = self.job
        self.job = None
        return j

    def end_job(self) -> None:
        j = self.take_job()
        if j is not None:
            jobstate.end_job(j)

    def take_tmp_dir(self) -> Optional[Path]:
        d = self.tmp_dir
        self.tmp_dir = None
        return d

    def cleanup_dir(self) -> None:
        d = self.take_tmp_dir()
        if d is not None:
            shutil.rmtree(d, ignore_errors=True)


class PrefetchManager:
    """Per-user background prefetch coordinator (at most one entry per user)."""

    def __init__(self, ttl_seconds: float = PREFETCH_TTL_SECONDS) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self._by_user: dict[int, PrefetchEntry] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            # New event loop (e.g. separate asyncio.run calls in tests): clean up old entries.
            for entry in list(self._by_user.values()):
                entry.cancel_ttl()
                if entry.job is not None:
                    jobstate.abort_job(entry.job, "loop reset")
                    entry.end_job()
                entry.cleanup_dir()
            self._by_user.clear()
            self._loop = loop
        return loop

    def _drop_if_same(self, entry: PrefetchEntry) -> None:
        if self._by_user.get(entry.user_id) is entry:
            self._by_user.pop(entry.user_id, None)

    def get(self, user_id: Optional[int]) -> Optional[PrefetchEntry]:
        if not user_id:
            return None
        return self._by_user.get(user_id)

    def pop_for_user(self, user_id: Optional[int]) -> Optional[PrefetchEntry]:
        if not user_id:
            return None
        entry = self._by_user.pop(user_id, None)
        if entry is not None:
            entry.cancel_ttl()
        return entry

    def cancel_entry(self, entry: Optional[PrefetchEntry]) -> None:
        if entry is None:
            return
        entry.cancelled = True
        entry.cancel_ttl()
        self._drop_if_same(entry)
        if entry.job is not None:
            jobstate.abort_job(entry.job, "prefetch cancelled")
        if entry.done_event.is_set():
            if not entry.adopted:
                entry.release_ticket(False)
                entry.end_job()
                entry.cleanup_dir()
        elif not entry.in_thread and entry.task is not None and not entry.task.done():
            # Safe to cancel while still checking membership / waiting before to_thread.
            entry.task.cancel()

    def cancel_user(self, user_id: Optional[int]) -> Optional[PrefetchEntry]:
        if not user_id:
            return None
        entry = self._by_user.pop(user_id, None)
        if entry is not None:
            self.cancel_entry(entry)
        return entry

    async def cancel_user_and_wait(self, user_id: Optional[int], timeout: float = 3.0) -> None:
        entry = self.cancel_user(user_id)
        if entry is not None and not entry.done_event.is_set():
            try:
                await asyncio.wait_for(entry.done_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    async def cancel_entry_and_wait(self, entry: Optional[PrefetchEntry], timeout: float = 3.0) -> None:
        if entry is None:
            return
        self.cancel_entry(entry)
        if not entry.done_event.is_set():
            try:
                await asyncio.wait_for(entry.done_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    async def cancel_unadopted_others(
        self,
        exclude_user_id: Optional[int] = None,
        wait_timeout: float = 2.0,
    ) -> None:
        """Cancel any active (checking/downloading) unadopted prefetches belonging to other users
        so a real user request is never starved by someone else's speculative prefetch."""
        to_wait: list[PrefetchEntry] = []
        for uid, entry in list(self._by_user.items()):
            if uid == exclude_user_id or entry.adopted:
                continue
            if entry.state in {"checking", "downloading"}:
                self.cancel_entry(entry)
                if not entry.done_event.is_set():
                    to_wait.append(entry)
        if to_wait:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(e.done_event.wait() for e in to_wait), return_exceptions=True),
                    timeout=wait_timeout,
                )
            except asyncio.TimeoutError:
                pass

    def cancel_all(self) -> None:
        for entry in list(self._by_user.values()):
            self.cancel_entry(entry)
        self._by_user.clear()

    def _on_ttl(self, entry: PrefetchEntry) -> None:
        entry.ttl_handle = None
        if entry.adopted:
            return
        logger.info("Prefetch expired after %.0fs for user %s: %s", self.ttl_seconds, entry.user_id, entry.url)
        self.cancel_entry(entry)

    def schedule(
        self,
        *,
        user_id: int,
        url: str,
        norm_url: str,
        audio_only: bool,
        check_must_join: Callable[[], Awaitable[bool]],
        is_user_busy: Callable[[int], bool],
        is_cached: Callable[[str, str, str], bool],
        download_queue,
        download_semaphore,
        download_video_fn,
        download_audio_fn,
    ) -> Optional[PrefetchEntry]:
        """Start a silent background prefetch (non-blocking). Cancels any previous prefetch for user_id."""
        if not user_id or not is_prefetchable_url(url):
            return None
        loop = self._ensure_loop()
        # Only one prefetch per user: cancel and clean up any prior one.
        self.cancel_user(user_id)

        entry = PrefetchEntry(user_id=user_id, url=url, norm_url=norm_url, audio_only=audio_only)
        self._by_user[user_id] = entry
        entry.ttl_handle = loop.call_later(self.ttl_seconds, self._on_ttl, entry)
        entry.task = loop.create_task(
            self._run_entry(
                entry,
                check_must_join=check_must_join,
                is_user_busy=is_user_busy,
                is_cached=is_cached,
                download_queue=download_queue,
                download_semaphore=download_semaphore,
                download_video_fn=download_video_fn,
                download_audio_fn=download_audio_fn,
            )
        )
        return entry

    async def _run_entry(
        self,
        entry: PrefetchEntry,
        *,
        check_must_join: Callable[[], Awaitable[bool]],
        is_user_busy: Callable[[int], bool],
        is_cached: Callable[[str, str, str], bool],
        download_queue,
        download_semaphore,
        download_video_fn,
        download_audio_fn,
    ) -> None:
        try:
            # 1. Fast pre-checks before any network call
            if entry.cancelled or is_user_busy(entry.user_id):
                entry.state = "cancelled"
                return
            if is_cached(entry.url, entry.media_type, entry.quality):
                logger.info("Prefetch skipped (already cached) for user %s: %s", entry.user_id, entry.url)
                entry.state = "cancelled"
                return
            if download_queue.busy or download_queue.pending_count > 0:
                logger.info("Prefetch skipped (queue busy) for user %s: %s", entry.user_id, entry.url)
                entry.state = "cancelled"
                return

            # 2. Quiet background membership check (never delays the choice menu)
            try:
                must_join = await check_must_join()
            except Exception as exc:
                logger.info("Prefetch membership check failed (%s); skipping for %s", type(exc).__name__, entry.url)
                entry.state = "failed"
                return
            if must_join:
                logger.info("Prefetch skipped (not a member) for user %s: %s", entry.user_id, entry.url)
                entry.state = "cancelled"
                return

            # 3. Re-check after await (no await between here and acquire)
            if entry.cancelled or is_user_busy(entry.user_id):
                entry.state = "cancelled"
                return
            if is_cached(entry.url, entry.media_type, entry.quality):
                entry.state = "cancelled"
                return
            if download_queue.busy or download_queue.pending_count > 0:
                logger.info("Prefetch skipped (queue became busy) for user %s: %s", entry.user_id, entry.url)
                entry.state = "cancelled"
                return

            # 4. Acquire global FIFO queue slot (dedupe=False: prefetch never populates Telegram cache)
            cobalt = is_cobalt_backed_url(entry.url)
            try:
                ticket = await download_queue.acquire(
                    ("prefetch", entry.user_id, entry.norm_url),
                    cobalt=cobalt,
                    dedupe=False,
                )
            except Exception:
                entry.state = "failed"
                return
            entry.ticket = ticket

            try:
                await ticket.wait_turn()
            except BaseException:
                entry.release_ticket(False)
                entry.state = "cancelled"
                return

            if entry.cancelled or is_user_busy(entry.user_id):
                entry.release_ticket(False)
                entry.state = "cancelled"
                return

            # 5. Run the download in its own temp directory
            entry.tmp_dir = Path(tempfile.mkdtemp(prefix="tgdl_pf_"))
            max_bytes = YOUTUBE_PREFETCH_MAX_BYTES if is_youtube_url(entry.url) else None
            entry.job = jobstate.start_job(
                entry.tmp_dir,
                entry.user_id,
                f"prefetch:{entry.url}",
                max_bytes=max_bytes,
            )
            entry.job.set_stage("downloading")
            entry.state = "downloading"
            logger.info("Prefetch started for user %s: %s (%s/%s)", entry.user_id, entry.url, entry.media_type, entry.quality)

            async with download_semaphore:
                if entry.cancelled:
                    entry.state = "cancelled"
                    return
                entry.in_thread = True
                try:
                    if entry.audio_only:
                        path, title = await asyncio.to_thread(
                            download_audio_fn, entry.url, entry.tmp_dir, False, entry.user_id
                        )
                        entry.audio_result = (path, title)
                    else:
                        res = await asyncio.to_thread(
                            download_video_fn, entry.url, entry.tmp_dir, "best", entry.user_id
                        )
                        entry.result = res
                finally:
                    entry.in_thread = False

            # 6. Validate result (and enforce YouTube 300 MB cap if still speculative)
            if entry.cancelled:
                entry.state = "cancelled"
                return

            if not entry.adopted and is_youtube_url(entry.url) and entry.result is not None:
                total_size = _result_total_bytes(entry.result)
                if total_size > YOUTUBE_PREFETCH_MAX_BYTES:
                    logger.info(
                        "Prefetch discarded: YouTube file %.1f MB > %.0f MB limit (%s)",
                        total_size / 1048576, YOUTUBE_PREFETCH_MAX_BYTES / 1048576, entry.url,
                    )
                    entry.state = "failed"
                    return

            if entry.audio_only:
                if not entry.audio_result or not entry.audio_result[0].is_file():
                    entry.state = "failed"
                    return
            else:
                if not entry.result or not entry.result.items or not all(it.path.is_file() for it in entry.result.items):
                    entry.state = "failed"
                    return

            entry.state = "ready"
            logger.info("Prefetch ready for user %s: %s (%s/%s)", entry.user_id, entry.url, entry.media_type, entry.quality)

        except asyncio.CancelledError:
            entry.state = "cancelled"
        except jobstate.DownloadAborted as exc:
            logger.info("Prefetch aborted for user %s (%s): %s", entry.user_id, entry.url, exc)
            entry.state = "cancelled" if entry.cancelled else "failed"
        except Exception as exc:
            logger.info(
                "Prefetch failed silently for user %s (%s): %s: %s",
                entry.user_id, entry.url, type(exc).__name__, str(exc)[:160],
            )
            entry.state = "failed"
        finally:
            if entry.state == "ready":
                if entry.adopted:
                    # Adopter takes ownership of ticket, job, and tmp_dir immediately on wake.
                    pass
                else:
                    # Finished before user clicked: free the queue slot & watchdog, keep tmp_dir until TTL or choice.
                    entry.release_ticket(False)
                    entry.end_job()
            else:
                entry.cancel_ttl()
                entry.release_ticket(False)
                entry.end_job()
                entry.cleanup_dir()
                self._drop_if_same(entry)
            entry.done_event.set()


prefetch_manager = PrefetchManager()
