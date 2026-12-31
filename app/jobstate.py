"""Lightweight per-download state tracker and stall watchdog.

Each active download job records its stage (queued, downloading, processing,
uploading) and the time of its last progress. A watchdog thread checks jobs
periodically; a job whose stage made no progress for a sensible period is marked
aborted, and the download loop stops that one job cleanly. Jobs that keep
receiving bytes are never touched.
"""
from __future__ import annotations


import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class DownloadAborted(Exception):
    """Raised to stop one download that the watchdog marked stalled (not retried by fallbacks)."""

# Seconds without any progress before a stage counts as stalled.
STALL_LIMITS = {
    "queued": 30 * 60,
    "downloading": 5 * 60,   # socket read timeout is 120 s, so 5 min means truly stuck
    "processing": 15 * 60,   # ffmpeg merge/compress of a big file can be slow on free CPU
    "subtitling": 20 * 60,   # STT chunks + Persian translation + subtitle burn (touched per chunk/progress)
    "uploading": 10 * 60,
}
CHECK_INTERVAL = 15.0

_jobs: dict[str, "Job"] = {}
_lock = threading.Lock()
_watchdog_started = False


def _key(path) -> str:
    return os.path.realpath(str(path))


class Job:
    def __init__(self, directory, user_id=None, label: str = "", max_bytes: Optional[int] = None):
        self.directory = _key(directory)
        self.user_id = user_id
        self.label = label
        self.max_bytes = max_bytes
        self.stage = "queued"
        self.stage_started = time.monotonic()
        self.last_progress = time.monotonic()
        self.last_bytes = 0
        self.aborted = False
        self.abort_reason = ""
        self.dir_bytes = 0
        self.thread_done = False

    def set_stage(self, stage: str) -> None:
        if stage != self.stage:
            logger.info("Job %s: %s -> %s", Path(self.directory).name, self.stage, stage)
            self.stage = stage
            self.stage_started = time.monotonic()
        self.last_progress = time.monotonic()
        try:
            from app import resume
            resume.note_stage(stage)
        except Exception:
            pass

    def touch(self, done: Optional[int] = None) -> None:
        if done is not None:
            if done == self.last_bytes:
                return
            self.last_bytes = done
        self.last_progress = time.monotonic()


def start_job(directory, user_id=None, label: str = "", max_bytes: Optional[int] = None) -> Job:
    job = Job(directory, user_id, label, max_bytes=max_bytes)
    from app import subtitle_cancel
    control = subtitle_cancel.current.get()
    if control is not None:
        control.jobs.append(job)
        if control.cancelled:
            job.aborted = True
            job.abort_reason = "cancelled by user"
    with _lock:
        _jobs[job.directory] = job
    _ensure_watchdog()
    logger.info("Job %s: started (queued)", Path(job.directory).name)
    return job


def end_job(job: Optional[Job]) -> None:
    if job is None:
        return
    with _lock:
        if getattr(job, "ended", False):
            return
        job.ended = True
        if _jobs.get(job.directory) is job:
            _jobs.pop(job.directory, None)
    logger.info("Job %s: finished (last stage %s%s)", Path(job.directory).name, job.stage,
                ", aborted: " + job.abort_reason if job.aborted else "")


def job_for_path(path) -> Optional[Job]:
    if not path:
        return None
    try:
        p = Path(_key(path))
    except Exception:
        return None
    with _lock:
        if not _jobs:
            return None
        for parent in (p, *p.parents):
            job = _jobs.get(str(parent))
            if job is not None:
                return job
    return None


def note_progress(path, done: Optional[int] = None) -> None:
    job = job_for_path(path)
    if job is not None:
        job.touch(done)


def is_aborted_for_path(path) -> bool:
    job = job_for_path(path)
    return bool(job is not None and job.aborted)


def abort_job(job: Optional[Job], reason: str = "cancelled") -> None:
    if job is None or job.aborted:
        return
    job.aborted = True
    job.abort_reason = reason
    logger.info("Job %s aborted: %s", Path(job.directory).name, reason)


def check_size_limit(path, size: Optional[float]) -> bool:
    """Return True and abort the job if size exceeds job.max_bytes."""
    if not size:
        return False
    job = job_for_path(path)
    if job is None or not job.max_bytes:
        return False
    try:
        n = int(float(size))
    except Exception:
        return False
    if n > job.max_bytes:
        if not job.aborted:
            job.aborted = True
            job.abort_reason = f"size {n} exceeds limit {job.max_bytes}"
            logger.info(
                "Job %s aborted: size %.1f MB exceeds limit %.1f MB",
                Path(job.directory).name, n / 1048576, job.max_bytes / 1048576,
            )
        return True
    return False


def active_jobs() -> list:
    with _lock:
        return list(_jobs.values())


def _dir_bytes(directory: str) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(directory):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
    except Exception:
        pass
    return total


def check_stalls(now: Optional[float] = None) -> list:
    now = time.monotonic() if now is None else now
    stalled = []
    for job in active_jobs():
        if job.aborted:
            continue
        # Paths without progress callbacks (pytubefix, direct HTTP, ffmpeg merge/convert)
        # still write to the job directory: growth counts as progress.
        size = _dir_bytes(job.directory)
        if size != job.dir_bytes:
            job.dir_bytes = size
            job.last_progress = now
        if job.max_bytes and size > job.max_bytes:
            job.aborted = True
            job.abort_reason = f"size {size} exceeds limit {job.max_bytes}"
            logger.info(
                "Job %s aborted by watchdog: dir size %.1f MB exceeds limit %.1f MB",
                Path(job.directory).name, size / 1048576, job.max_bytes / 1048576,
            )
            stalled.append(job)
            continue
        limit = STALL_LIMITS.get(job.stage)
        if limit is None:
            continue
        # ffmpeg merge/convert runs inside the download call and may not grow the
        # file for a while; once bytes exist, allow the longer processing limit.
        if job.stage == "downloading" and job.dir_bytes > 0:
            limit = max(limit, STALL_LIMITS["processing"])
        # Uploading/processing have no byte callbacks here; measure from stage start unless touched.
        idle = now - job.last_progress
        if idle > limit:
            job.aborted = True
            job.abort_reason = f"no progress in {job.stage} for {int(idle)}s"
            logger.warning("Job %s stalled: %s; aborting this job only", Path(job.directory).name, job.abort_reason)
            stalled.append(job)
    return stalled


def _watchdog_loop() -> None:
    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            check_stalls()
        except Exception as exc:  # never die
            logger.debug("watchdog error: %s", exc)


def _ensure_watchdog() -> None:
    global _watchdog_started
    with _lock:
        if _watchdog_started:
            return
        _watchdog_started = True
    threading.Thread(target=_watchdog_loop, name="job-watchdog", daemon=True).start()


def stage(job, name: str) -> None:
    try:
        if job is not None:
            job.set_stage(name)
    except Exception:
        pass
