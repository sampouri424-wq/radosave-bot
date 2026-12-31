"""Runtime self-healing for @RadoSave_bot (no self-modifying code).

* Stuck-job watchdog: jobs report heartbeats (stage + %). A stage with no progress
  for its timeout is interrupted (its subprocesses are killed / its worker thread is
  abandoned) and retried with the next fallback, at most 2 auto-retries per job.
* Error classification: common failures map to automatic recovery actions.
* Health self-check every ~60 s: event-loop lag, stuck queue, memory near 512 MB.
* Smart admin report: concise Persian diagnosis (Groq summary when GROQ_API_KEY is set),
  at most one per error type per hour, sent only to the admin's private chat.

Installed from bot.py via install(); existing modules are wrapped at runtime so the
download, subtitle and resume code paths stay untouched.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import gc
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("tg-downloader-bot.selfheal")

RETRY_TEXT = "⚙️ یه مشکل پیش اومد، دارم خودکار دوباره امتحان می‌کنم…"
MAX_AUTO_RETRIES = 2

# Seconds without progress (heartbeat, bytes or output growth) before a stage is stuck.
STAGE_TIMEOUTS = {
    "downloading": 180.0,
    "extract": 180.0,
    "transcribe": 180.0,
    "translate": 180.0,
    "detect": 180.0,
    "burn": 300.0,
    "processing": 300.0,
    "compress": 300.0,
    "subtitling": 360.0,
    "uploading": 420.0,
}
# Stages where the job waits for the user or the queue: never treated as stuck.
IDLE_STAGES = {"queued", "choosing_subtitle", "waiting", "finished"}

HEALTH_INTERVAL = 60.0
LOOP_LAG_LIMIT = 45.0
QUEUE_STUCK_LIMIT = 15 * 60.0
MEMORY_LIMIT_BYTES = int(os.getenv("SELFHEAL_MEMORY_LIMIT_MB", "512")) * 1048576
MEMORY_HIGH_RATIO = 0.85
MEMORY_OK_RATIO = 0.72
MEMORY_PAUSE_MAX = 180.0

ADMIN_ID = 2066398246
REPORT_WINDOW = 600.0
REPORT_REPEAT_THRESHOLD = 3
REPORT_COOLDOWN = 3600.0

_installed = False
_lock = threading.RLock()


def _env_off() -> bool:
    return os.getenv("SELFHEAL_DISABLED", "").strip().lower() in ("1", "true", "yes")


# --------------------------------------------------------------------------- jobs
class HealJob:
    def __init__(self, key: str):
        self.key = key
        self.stage = "queued"
        self.pct: Optional[int] = None
        self.last = time.monotonic()
        self.retries = 0
        self.procs: set = set()
        self.dir_bytes = 0
        self.notifier: Optional[Callable[[], Any]] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.interrupts = 0
        self.history: list = []

    def touch(self, stage: Optional[str] = None, pct: Optional[int] = None) -> None:
        if stage and stage != self.stage:
            self.history.append((self.stage, stage))
            self.stage = stage
        if pct is not None:
            self.pct = pct
        self.last = time.monotonic()


_jobs: dict[str, HealJob] = {}
_current: contextvars.ContextVar[Optional[HealJob]] = contextvars.ContextVar("selfheal_job", default=None)
# Per-attempt fallback hints read by wrapped functions.
_mode: contextvars.ContextVar[dict] = contextvars.ContextVar("selfheal_mode", default={})


def _key(path) -> str:
    return os.path.realpath(str(path))


def job_for_path(path) -> Optional[HealJob]:
    if not path:
        return None
    try:
        p = Path(_key(path))
    except Exception:
        return None
    with _lock:
        for parent in (p, *p.parents):
            job = _jobs.get(str(parent))
            if job is not None:
                return job
    return None


def current_job() -> Optional[HealJob]:
    job = _current.get()
    if job is not None:
        return job
    return None


def register_job(directory, notifier=None, loop=None) -> HealJob:
    key = _key(directory)
    with _lock:
        job = _jobs.get(key)
        if job is None:
            job = HealJob(key)
            _jobs[key] = job
    if notifier is not None:
        job.notifier = notifier
    if loop is not None:
        job.loop = loop
    pending = _pending_notice.get()
    if pending and job.notifier is None:
        job.notifier, job.loop = pending
    return job


def unregister_job(directory) -> None:
    with _lock:
        _jobs.pop(_key(directory), None)


def heartbeat(path=None, stage: Optional[str] = None, pct: Optional[int] = None) -> None:
    try:
        job = job_for_path(path) if path else None
        if job is None:
            job = _current.get()
        if job is not None:
            job.touch(stage, pct)
    except Exception:
        pass


def active_heal_jobs() -> list:
    with _lock:
        return list(_jobs.values())


# ------------------------------------------------------------------- subprocesses
_OrigPopen = subprocess.Popen


class _TrackingPopen(_OrigPopen):
    def __init__(self, args, *a, **kw):
        job = _current.get()
        mode = _mode.get() or {}
        try:
            if job is not None and isinstance(args, (list, tuple)) and args and "ffmpeg" in str(args[0]):
                args = _rewrite_ffmpeg(list(args), mode)
        except Exception:
            pass
        if job is not None and "start_new_session" not in kw:
            kw["start_new_session"] = True
        super().__init__(args, *a, **kw)
        if job is not None:
            with _lock:
                job.procs.add(self)


def _rewrite_ffmpeg(args: list, mode: dict) -> list:
    if mode.get("managed_burn") is not None:
        return args
    preset = mode.get("preset")
    if preset:
        for i, v in enumerate(args[:-1]):
            if v == "-preset":
                args[i + 1] = preset
    max_h = mode.get("max_height")
    if max_h and "-vf" in args:
        i = args.index("-vf")
        args[i + 1] = f"scale=-2:'min({int(max_h)},ih)'," + str(args[i + 1])
    elif max_h:
        # no filter yet: insert before output file
        out = args[-1]
        args[-1:] = ["-vf", f"scale=-2:'min({int(max_h)},ih)'", out]
    return args


def kill_job_procs(job: Optional[HealJob]) -> int:
    if job is None:
        return 0
    killed = 0
    with _lock:
        procs = list(job.procs)
    for p in procs:
        try:
            if p.poll() is None:
                killed_group = False
                try:
                    pgid = os.getpgid(p.pid)
                    # Only kill the group if the child leads its own session; never our own group.
                    if pgid == p.pid and pgid != os.getpgid(0):
                        os.killpg(pgid, signal.SIGKILL)
                        killed_group = True
                except Exception:
                    pass
                if not killed_group:
                    p.kill()
                killed += 1
        except Exception:
            pass
        finally:
            with _lock:
                job.procs.discard(p)
    if killed:
        logger.warning("Self-heal: killed %d subprocess(es) of stuck job %s", killed, Path(job.key).name)
    return killed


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


def stage_timeout(stage: str) -> Optional[float]:
    if stage in IDLE_STAGES:
        return None
    return STAGE_TIMEOUTS.get(stage, 300.0)


def is_stuck(job: HealJob, now: Optional[float] = None) -> bool:
    now = time.monotonic() if now is None else now
    limit = stage_timeout(job.stage)
    if limit is None:
        return False
    size = _dir_bytes(job.key)
    if size != job.dir_bytes:
        job.dir_bytes = size
        job.last = now
        return False
    return (now - job.last) > limit


# --------------------------------------------------------------- classification
NON_RETRYABLE = (
    "drm", "private", "login", "sign in", "not available", "unavailable", "unsupported",
    "removed", "deleted", "no video", "photo", "members-only", "age",
)


def classify(exc: Optional[BaseException]) -> str:
    """Map an exception to a recovery action name."""
    if exc is None:
        return "unknown"
    name = type(exc).__name__
    text = str(exc).lower()
    if name == "RetryAfter" or "retry after" in text or "too many requests" in text or "429" in text:
        return "rate_limited"
    if "message is not modified" in text:
        return "ignore"
    if "query is too old" in text or "query id is invalid" in text or "response timeout expired" in text:
        return "ignore"
    if "message to edit not found" in text or "message can't be edited" in text:
        return "send_new"
    if "message is too long" in text or "caption is too long" in text or "media_caption_too_long" in text:
        return "truncate"
    if ("too big" in text or "too large" in text or "entity too large" in text or "413" in text) and (
        "file" in text or "request" in text or "entity" in text
    ):
        return "file_too_big"
    if isinstance(exc, MemoryError) or "cannot allocate memory" in text or "out of memory" in text or re.search(r"\boom\b", text):
        return "lower_resolution"
    if "403" in text or "forbidden" in text and "bot was blocked" not in text:
        return "alternate_source"
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or "timed out" in text or "timeout" in text:
        return "retry_network"
    if name in ("NetworkError", "ConnectError", "ReadError", "RemoteProtocolError", "URLError", "ConnectionError",
                "ConnectionResetError") or "connection" in text or "temporary failure in name resolution" in text:
        return "retry_network"
    if name in ("StuckError",):
        return "retry_fallback"
    return "unknown"


def is_non_retryable(exc: Optional[BaseException]) -> bool:
    if exc is None:
        return False
    name = type(exc).__name__
    if name in ("DrmProtectedError", "PostUnavailableError", "PhotoOnlyError", "StoryUnavailableError",
                "SpotifyUnsupportedError", "SpotifyNotFoundError", "UnsupportedURLError", "PickerCancelled"):
        return True
    text = str(exc).lower()
    if "size" in text and "exceeds" in text:
        return True
    return any(m in text for m in NON_RETRYABLE)


class StuckError(RuntimeError):
    """A stage made no progress for its timeout and was interrupted by the watchdog."""


# ----------------------------------------------------------------- user notice
def notify_retry(job: Optional[HealJob]) -> None:
    if job is None or job.notifier is None or job.loop is None:
        return
    try:
        res = job.notifier()
        if asyncio.iscoroutine(res):
            asyncio.run_coroutine_threadsafe(res, job.loop)
    except Exception as exc:
        logger.debug("Self-heal notice failed: %s", exc)


# --------------------------------------------------------------- attempt runner
def run_attempts(
    job: Optional[HealJob],
    attempts: list,
    *,
    stage: str,
    poll: float = 1.0,
    grace: float = 10.0,
    label: str = "",
) -> Any:
    """Run attempts[0] (normal path); on a stall or recoverable error run the next fallback.

    Each attempt is a callable taking the attempt directory. attempts[0] uses job dir.
    At most MAX_AUTO_RETRIES retries per job (shared across stages).
    """
    last_exc: Optional[BaseException] = None
    idx = 0
    while idx < len(attempts):
        fn, mode = attempts[idx]
        if job is not None:
            job.touch(stage)
        token_job = _current.set(job)
        token_mode = _mode.set(mode or {})
        ctx = contextvars.copy_context()
        _current.reset(token_job)
        _mode.reset(token_mode)
        box: dict = {}

        def _target():
            try:
                box["result"] = fn()
            except BaseException as exc:  # noqa: BLE001
                box["exc"] = exc

        th = threading.Thread(target=lambda: ctx.run(_target), name=f"selfheal-{stage}", daemon=True)
        th.start()
        stuck = False
        killed_at = None
        while th.is_alive():
            th.join(poll)
            if not th.is_alive():
                break
            if job is not None and is_stuck(job, time.monotonic()):
                if killed_at is None:
                    stuck = True
                    logger.warning("Self-heal: %s stuck in %s (no progress for %.0fs); interrupting",
                                   label or Path(job.key).name, job.stage, time.monotonic() - job.last)
                    kill_job_procs(job)
                    job.interrupts += 1
                    killed_at = time.monotonic()
                elif time.monotonic() - killed_at > grace:
                    break  # thread did not stop: abandon it (daemon) and move on
        if th.is_alive() or stuck:
            last_exc = StuckError(f"{stage} stuck")
            kill_job_procs(job)
        elif "exc" in box:
            last_exc = box["exc"]
            if isinstance(last_exc, (KeyboardInterrupt, SystemExit)):
                raise last_exc
        else:
            return box.get("result")

        # decide whether to retry
        if job is None:
            raise last_exc
        if not stuck and is_non_retryable(last_exc):
            raise last_exc
        if _user_cancelled(job, last_exc):
            raise last_exc
        if not stuck and isinstance(last_exc, BaseException) and type(last_exc).__name__ == "DownloadAborted":
            reason = ""
            try:
                from app import jobstate
                j = jobstate.job_for_path(job.key)
                reason = getattr(j, "abort_reason", "") or ""
                if "size" in reason:
                    raise last_exc
                if j is not None:
                    j.aborted = False
                    j.abort_reason = ""
            except ImportError:
                raise last_exc
        managed = (mode or {}).get("managed_burn")
        if managed is not None:
            if type(last_exc).__name__ == "BurnRetriesExhausted":
                raise last_exc
            # Continue with the next quality step, never repeating or skipping backwards.
            next_level = int(managed.get("level", 0)) + 1
            if next_level >= len(attempts):
                raise last_exc
            managed["next"] = next_level
            managed["level"] = next_level

        if job.retries >= MAX_AUTO_RETRIES or idx + 1 >= len(attempts):
            logger.warning("Self-heal: %s failed after %d auto-retries: %s", label, job.retries,
                           type(last_exc).__name__)
            raise last_exc
        action = classify(last_exc)
        job.retries += 1
        idx = int(managed["next"]) if managed is not None else idx + 1
        # rate limit: short pause before retrying
        if action == "rate_limited":
            time.sleep(min(20.0, 3.0 * job.retries))
        logger.info("Self-heal: retry %d/%d for %s (%s -> %s)", job.retries, MAX_AUTO_RETRIES, label,
                    action, (attempts[idx][1] or {}).get("name", "fallback"))
        notify_retry(job)
        _clear_partial(job)
    raise last_exc  # type: ignore[misc]


def _user_cancelled(job: Optional[HealJob], exc: Optional[BaseException]) -> bool:
    text = str(exc or "").lower()
    if "cancel" in text:
        return True
    try:
        from app import subtitle_cancel
        control = subtitle_cancel.current.get()
        if control is not None and getattr(control, "cancelled", False):
            return True
    except Exception:
        pass
    try:
        from app import jobstate
        j = jobstate.job_for_path(job.key) if job is not None else None
        if j is not None and "cancel" in (getattr(j, "abort_reason", "") or "").lower():
            return True
    except Exception:
        pass
    return False


def _clear_partial(job: HealJob) -> None:
    """Remove partial outputs of a failed attempt, keeping subtitle sources if present."""
    try:
        for name in os.listdir(job.key):
            if name.endswith((".part", ".ytdl", ".temp")):
                try:
                    os.remove(os.path.join(job.key, name))
                except OSError:
                    pass
    except Exception:
        pass


# ---------------------------------------------------------------- memory / health
_memory_paused = threading.Event()


def memory_usage() -> tuple[int, int]:
    usage = 0
    limit = MEMORY_LIMIT_BYTES
    for p in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            usage = int(Path(p).read_text().strip())
            break
        except Exception:
            continue
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(p).read_text().strip()
            if raw != "max":
                v = int(raw)
                if 0 < v < (1 << 60):
                    limit = min(limit, v) if limit else v
            break
        except Exception:
            continue
    if not usage:
        try:
            with open("/proc/self/status") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        usage = int(line.split()[1]) * 1024
                        break
        except Exception:
            pass
    return usage, limit


def wait_for_memory(job: Optional[HealJob] = None) -> None:
    usage, limit = memory_usage()
    if not limit or usage < limit * MEMORY_HIGH_RATIO:
        return
    logger.warning("Self-heal: memory %.0f MB of %.0f MB; pausing new heavy job", usage / 1048576, limit / 1048576)
    started = time.monotonic()
    while time.monotonic() - started < MEMORY_PAUSE_MAX:
        time.sleep(3.0)
        gc.collect()
        usage, limit = memory_usage()
        if usage < limit * MEMORY_OK_RATIO:
            break
    if job is not None:
        job.touch()
    logger.info("Self-heal: memory pause ended at %.0f MB", usage / 1048576)


_loop_beat = {"at": time.monotonic(), "scheduled": 0.0}
_health_state: dict = {"queue_sig": None, "queue_changed": time.monotonic(), "restarts": 0}


def _mark_jobs_for_resume() -> None:
    """Best effort: persist in-flight records so the restart resume logic continues them."""
    try:
        from app import resume
        loop = _health_state.get("loop")
        if loop is not None:
            fut = asyncio.run_coroutine_threadsafe(resume.on_shutdown(None), loop)
            try:
                fut.result(timeout=22)
                logger.info("Self-heal: in-flight jobs marked for resume")
            except Exception as exc:
                logger.warning("Self-heal: resume mark failed: %s", type(exc).__name__)
    except Exception as exc:
        logger.debug("resume module unavailable: %s", exc)
    try:
        from app import inflight
        bot = getattr(inflight, "_bot", None)
        loop = _health_state.get("loop")
        flush = getattr(inflight, "flush", None)
        if flush is not None and loop is not None and bot is not None:
            fut = asyncio.run_coroutine_threadsafe(flush(bot), loop)
            try:
                fut.result(timeout=8)
            except Exception:
                pass
    except Exception as exc:
        logger.debug("resume mark failed: %s", exc)
    try:
        Path("/tmp/radosave_selfheal_restart").write_text(json.dumps({"at": time.time(), "jobs": [
            {"stage": j.stage, "pct": j.pct} for j in active_heal_jobs()]}))
    except Exception:
        pass


def _restart_process(reason: str) -> None:
    logger.error("Self-heal: %s; marking jobs for resume and exiting so the host restarts the bot", reason)
    _mark_jobs_for_resume()
    try:
        logging.shutdown()
    finally:
        os._exit(3)


def health_check_once(now: Optional[float] = None) -> dict:
    """Run one health check. Returns a status dict (restart decisions are returned, not executed)."""
    now = time.monotonic() if now is None else now
    status: dict = {}
    # Lag = how long a scheduled callback waited to run. If it has not run yet, now - scheduled.
    if _loop_beat.get("pending"):
        lag = now - _loop_beat["scheduled"]
    else:
        lag = _loop_beat.get("lag", 0.0)
    status["loop_lag"] = lag
    if lag > LOOP_LAG_LIMIT:
        status["restart"] = f"event loop unresponsive for {lag:.0f}s"
    # queue: waiting jobs while nothing is active and no progress
    try:
        from app.youtube_queue import download_queue as q
        waiting = len(getattr(q, "_waiting", []) or [])
        active = getattr(q, "_active", None)
        sig = (waiting, id(active))
        if sig != _health_state["queue_sig"]:
            _health_state["queue_sig"] = sig
            _health_state["queue_changed"] = now
        status["queue_waiting"] = waiting
        if waiting > 0 and active is None and now - _health_state["queue_changed"] > 180.0:
            status["restart"] = f"download queue stuck with {waiting} waiting and no active job"
        if waiting > 0 and active is not None and now - _health_state["queue_changed"] > QUEUE_STUCK_LIMIT:
            jobs = active_heal_jobs()
            if not jobs or all(is_stuck(j, now) or (now - j.last) > QUEUE_STUCK_LIMIT for j in jobs):
                status["restart"] = "download queue made no progress"
    except Exception as exc:
        status["queue_error"] = type(exc).__name__
    usage, limit = memory_usage()
    status["memory_mb"] = round(usage / 1048576, 1)
    if limit and usage > limit * MEMORY_HIGH_RATIO:
        status["memory_high"] = True
        gc.collect()
    return status


def _loop_ping(loop) -> None:
    _loop_beat["lag"] = time.monotonic() - _loop_beat["scheduled"]
    _loop_beat["pending"] = False
    _loop_beat["at"] = time.monotonic()


def _health_thread(loop) -> None:
    while True:
        try:
            if not _loop_beat.get("pending"):
                _loop_beat["scheduled"] = time.monotonic()
                _loop_beat["pending"] = True
                loop.call_soon_threadsafe(_loop_ping, loop)
        except Exception:
            pass
        time.sleep(HEALTH_INTERVAL)
        try:
            status = health_check_once()
            if status.get("memory_high"):
                logger.warning("Self-heal health: memory high (%.0f MB)", status.get("memory_mb", 0))
            if status.get("restart"):
                _restart_process(status["restart"])
        except Exception as exc:
            logger.debug("health check error: %s", exc)


def start_health(loop) -> None:
    if _health_state.get("started"):
        return
    _health_state["started"] = True
    _health_state["loop"] = loop
    _loop_beat["at"] = time.monotonic()
    threading.Thread(target=_health_thread, args=(loop,), name="selfheal-health", daemon=True).start()
    logger.info("Self-heal: health self-check started (every %.0fs)", HEALTH_INTERVAL)


# ------------------------------------------------------------------ admin report
_errors: dict[str, deque] = {}
_reported: dict[str, float] = {}
_report_sender: Optional[Callable[[str], Any]] = None


def _scrub(text: str) -> str:
    import re
    text = re.sub(r"\d{6,}:[A-Za-z0-9_-]{30,}", "[token]", text)
    text = re.sub(r"(gsk_|ghp_|hf_)[A-Za-z0-9_]+", "[secret]", text)
    return text


def groq_summarise(tb: str, context: str = "") -> Optional[str]:
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        return None
    models: list = []
    try:
        from app.subtitles import groq_translation_model_order
        models = list(groq_translation_model_order(key) or [])
    except Exception:
        models = []
    for m in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
        if m not in models:
            models.append(m)
    prompt = (
        "You are helping the admin of a Persian Telegram downloader bot. Read this Python traceback and "
        "reply in Persian (Farsi) with at most 4 short lines: what failed, the likely cause, and a suggested fix. "
        "Do not use greetings.\n\nContext: " + context[:500] + "\n\nTraceback:\n" + tb[-3500:]
    )
    for model in models[:4]:
        body = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "max_tokens": 400,
        }).encode()
        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions", data=body, method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                     "User-Agent": "RadoSaveBot/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = (data["choices"][0]["message"]["content"] or "").strip()
            if text:
                return text
        except Exception as exc:
            logger.info("Self-heal: Groq diagnosis with %s failed: %s", model, type(exc).__name__)
    return None


def _fallback_diagnosis(kind: str, tb: str) -> str:
    lines = [l for l in tb.strip().splitlines() if l.strip()]
    last = lines[-1] if lines else kind
    where = ""
    for l in reversed(lines):
        if l.strip().startswith("File ") and "/app/" in l:
            where = l.strip()
            break
    action = classify_text(last)
    hints = {
        "rate_limited": "محدودیت نرخ درخواست؛ کمی بعد دوباره امتحان شود یا منبع جایگزین.",
        "retry_network": "خطای شبکه یا تایم‌اوت؛ معمولاً گذراست.",
        "alternate_source": "دسترسی ۴۰۳ از منبع؛ استخراج‌کننده‌ی جایگزین لازم است.",
        "file_too_big": "فایل بزرگ‌تر از سقف ارسال است.",
        "lower_resolution": "کمبود حافظه؛ پردازش با رزولوشن پایین‌تر.",
    }
    return f"خطا: {last[:200]}\nمحل: {where[:200] or 'نامشخص'}\nپیشنهاد: {hints.get(action, 'بررسی لاگ همین زمان.')}"


def classify_text(text: str) -> str:
    return classify(RuntimeError(text))


def build_report(kind: str, tb: str, context: str = "", count: int = 1, use_groq: bool = True) -> str:
    summary = groq_summarise(tb, context) if use_groq else None
    if not summary:
        summary = _fallback_diagnosis(kind, tb)
    summary = summary.replace("سلام", "").replace("🇮🇷", "🦁☀️")
    head = "🩺 گزارش خودکار سلامت ربات"
    parts = [head, f"نوع خطا: {kind}"]
    if count > 1:
        parts.append(f"تکرار: {count} بار در ۱۰ دقیقه‌ی اخیر")
    if context:
        parts.append(f"زمینه: {context[:300]}")
    parts.append("")
    parts.append(summary[:1500])
    return _scrub("\n".join(parts))


def report_to_admin(kind: str, exc: Optional[BaseException] = None, tb: str = "", context: str = "",
                    final_failure: bool = False, sender: Optional[Callable[[str], Any]] = None) -> bool:
    """Record an error; send one Persian diagnosis to the admin when warranted. Never raises."""
    try:
        now = time.monotonic()
        if not tb and exc is not None:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        bucket = _errors.setdefault(kind, deque())
        bucket.append(now)
        while bucket and now - bucket[0] > REPORT_WINDOW:
            bucket.popleft()
        count = len(bucket)
        if not final_failure and count < REPORT_REPEAT_THRESHOLD:
            return False
        last = _reported.get(kind)
        if last is not None and now - last < REPORT_COOLDOWN:
            return False
        _reported[kind] = now
        text = build_report(kind, tb or kind, context, count)
        send = sender or _report_sender
        if send is None:
            logger.info("Self-heal: admin report ready but no sender: %s", kind)
            return False
        res = send(text)
        if asyncio.iscoroutine(res):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(res)
            except RuntimeError:
                loop = _health_state.get("loop")
                if loop is not None:
                    asyncio.run_coroutine_threadsafe(res, loop)
                else:
                    res.close()
        logger.info("Self-heal: admin diagnosis sent for %s", kind)
        return True
    except Exception as exc2:
        logger.debug("admin report failed: %s", exc2)
        return False


def error_kind(exc: Optional[BaseException], where: str = "") -> str:
    name = type(exc).__name__ if exc is not None else "Unknown"
    frame = ""
    tb = getattr(exc, "__traceback__", None)
    while tb is not None:
        fn = tb.tb_frame.f_code
        if "/app/" in fn.co_filename or fn.co_filename.endswith("bot.py"):
            frame = f"{Path(fn.co_filename).name}:{fn.co_name}"
        tb = tb.tb_next
    return f"{name}@{frame or where or '?'}"


# ------------------------------------------------------------------- wrappers
def _lower_quality(quality: str) -> str:
    return "360"


def _download_fallbacks(dl, url: str, output_dir: Path, quality: str, user_id, audio: bool, as_voice: bool):
    """Ordered fallbacks: alternate extractor, cobalt, lower quality."""
    def alternate():
        if dl.is_youtube_url(url):
            if audio:
                return dl._pytubefix_audio(url, output_dir, as_voice)
            return dl._pytubefix_video(url, output_dir, quality)
        res = dl._platform_fallback(url, output_dir, quality)
        if res is None:
            raise RuntimeError("alternate extractor unavailable")
        return res

    def cobalt():
        res = dl._cobalt_only_audio(url, output_dir, as_voice) if audio else dl._cobalt_only_video(url, output_dir, quality)
        if res is None:
            raise RuntimeError("cobalt fallback failed")
        return res

    def lower():
        if audio:
            return _orig["download_audio"](url, output_dir, as_voice, user_id)
        return _orig["download_video"](url, output_dir, _lower_quality(quality), user_id)

    def cobalt_then_lower():
        try:
            return cobalt()
        except Exception as exc:
            if type(exc).__name__ == "DownloadAborted":
                raise
            logger.info("Self-heal: cobalt fallback failed (%s); trying lower quality", str(exc)[:120])
            return lower()

    return [(alternate, {"name": "alternate extractor"}), (cobalt_then_lower, {"name": "cobalt / lower quality"})]


_orig: dict = {}


def _wrap_download(kind: str):
    def wrapper(*args, **kwargs):
        fn = _orig[kind]
        if _env_off():
            return fn(*args, **kwargs)
        url = args[0] if args else kwargs.get("url")
        output_dir = args[1] if len(args) > 1 else kwargs.get("output_dir")
        if kind == "download_video":
            quality = args[2] if len(args) > 2 else kwargs.get("quality", "best")
            user_id = args[3] if len(args) > 3 else kwargs.get("user_id")
            as_voice = False
        else:
            as_voice = args[2] if len(args) > 2 else kwargs.get("as_voice", False)
            quality = "best"
            user_id = args[3] if len(args) > 3 else kwargs.get("user_id")
        job = job_for_path(output_dir) or register_job(output_dir)
        wait_for_memory(job)
        from app import downloader as dl
        normal = lambda: fn(*args, **kwargs)
        fallbacks = _download_fallbacks(dl, url, Path(output_dir), quality, user_id, kind == "download_audio", as_voice)
        attempts = [(normal, {"name": "normal"})] + fallbacks[:MAX_AUTO_RETRIES + 1]
        # attempts list length allows initial + fallbacks; retry cap enforced inside run_attempts
        return run_attempts(job, attempts, stage="downloading", label=str(url)[:80])
    wrapper._selfheal = True
    return wrapper


def _subtitle_progress_wrapper(on_progress, work_dir):
    def cb(stage_name, pct):
        heartbeat(work_dir, stage_name, pct)
        if on_progress:
            return on_progress(stage_name, pct)
    return cb


def _wrap_stage(name: str, stage: str, fallback: Optional[Callable] = None):
    def deco(fn):
        def wrapper(*args, **kwargs):
            if _env_off():
                return fn(*args, **kwargs)
            work_dir = None
            for a in list(args) + list(kwargs.values()):
                if isinstance(a, (str, Path)) and job_for_path(a) is not None:
                    work_dir = a
                    break
            if work_dir is None:
                for a in args:
                    if isinstance(a, Path) and a.is_dir():
                        work_dir = a
            job = job_for_path(work_dir) if work_dir else _current.get()
            if "on_progress" in kwargs or True:
                pass
            attempts = [(lambda: fn(*args, **kwargs), {"name": "normal"})]
            if fallback is not None:
                attempts.append((lambda: fallback(*args, **kwargs), {"name": "next provider"}))
                attempts.append((lambda: fallback(*args, **kwargs), {"name": "next provider retry"}))
            else:
                # burn: ultrafast, then ultrafast + lower resolution
                attempts.append((lambda: fn(*args, **kwargs), {"name": "ultrafast", "preset": "ultrafast"}))
                attempts.append((lambda: fn(*args, **kwargs), {"name": "ultrafast lowres", "preset": "ultrafast", "max_height": 720}))
            if job is not None:
                job.touch(stage)
            session_token = None
            if stage == "burn":
                from app import subtitles as S
                session = {"next": 0, "level": 0}
                session_token = S._burn_session.set(session)
                # The burn itself decides the preset and resolution for every retry.
                attempts = [(call, {**mode, "managed_burn": session}) for call, mode in attempts]
            try:
                return run_attempts(job, attempts, stage=stage, label=name)
            except StuckError as exc:
                from app.subtitles import SubtitleError
                raise SubtitleError(f"{stage} stuck after automatic retries", reason=f"{stage}_failed") from exc
            finally:
                if session_token is not None:
                    from app import subtitles as S
                    S._burn_session.reset(session_token)
        wrapper._selfheal = True
        return wrapper
    return deco


def _stt_fallback(audio_mp3, duration, work_dir, on_progress=None):
    from app import subtitles as S
    segs, lang = S._transcribe_with_hf_spaces(audio_mp3, duration, work_dir, on_progress=on_progress)
    return segs, lang, "hf-space-whisper"


def _translate_fallback(segments, detected_lang, work_dir, on_progress=None):
    from app import subtitles as S
    if not segments:
        return [], False, "none"
    try:
        if S.is_segments_persian(segments, detected_lang):
            return list(segments), False, "none"
    except Exception:
        pass
    out = []
    texts = [s.text for s in segments]
    translated = S._google_translate_batch(texts)
    for seg, fa in zip(segments, translated):
        out.append(S.Segment(start=seg.start, end=seg.end, text=S.normalize_persian_text(fa) or seg.text))
    return out, True, "google-translate"


def _patch_progress_arg(fn):
    """Ensure subtitle stage progress also feeds heartbeats."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return fn(*args, **kwargs)
    return wrapper


def install(application=None) -> None:
    """Install all runtime hooks. Safe to call more than once."""
    global _installed, _report_sender
    if _installed or _env_off():
        return
    _installed = True
    subprocess.Popen = _TrackingPopen

    from app import jobstate
    orig_start = jobstate.start_job
    orig_end = jobstate.end_job
    orig_stage = jobstate.Job.set_stage
    orig_touch = jobstate.Job.touch

    def start_job(directory, *a, **k):
        job = orig_start(directory, *a, **k)
        try:
            register_job(directory)
        except Exception:
            pass
        return job

    def end_job(job, *a, **k):
        try:
            if job is not None:
                unregister_job(job.directory)
        except Exception:
            pass
        return orig_end(job, *a, **k)

    def set_stage(self, stage):
        res = orig_stage(self, stage)
        try:
            hj = job_for_path(self.directory)
            if hj is not None:
                mapped = stage
                hj.touch(mapped)
        except Exception:
            pass
        return res

    def touch(self, done=None):
        before = self.last_progress
        res = orig_touch(self, done)
        try:
            if self.last_progress != before or done is None:
                hj = job_for_path(self.directory)
                if hj is not None:
                    hj.touch()
        except Exception:
            pass
        return res

    jobstate.start_job = start_job
    jobstate.end_job = end_job
    jobstate.Job.set_stage = set_stage
    jobstate.Job.touch = touch

    from app import downloader as dl
    _orig["download_video"] = dl.download_video
    _orig["download_audio"] = dl.download_audio
    dl.download_video = _wrap_download("download_video")
    dl.download_audio = _wrap_download("download_audio")
    try:
        from app import handlers
        if getattr(handlers, "download_video", None) is _orig["download_video"]:
            handlers.download_video = dl.download_video
        if getattr(handlers, "download_audio", None) is _orig["download_audio"]:
            handlers.download_audio = dl.download_audio
        _attach_notifier(handlers)
    except Exception as exc:
        logger.warning("Self-heal: handlers hook failed: %s", exc)

    try:
        from app import subtitles as S
        S.transcribe_audio = _wrap_stage("transcribe", "transcribe", _stt_fallback)(S.transcribe_audio)
        S.translate_segments_to_persian = _wrap_stage("translate", "translate", _translate_fallback)(S.translate_segments_to_persian)
        S.burn_subtitles = _wrap_stage("burn", "burn", None)(S.burn_subtitles)
        _wrap_subtitle_progress(S)
    except Exception as exc:
        logger.warning("Self-heal: subtitle hook failed: %s", exc)

    _install_telegram_recovery()
    _install_admin_reports(application)
    logger.info("Self-heal installed: watchdog, error recovery, health check, admin diagnosis")


def _wrap_subtitle_progress(S) -> None:
    for fname in ("process_video_subtitles", "finish_video_subtitles"):
        fn = getattr(S, fname, None)
        if fn is None or getattr(fn, "_selfheal_progress", False):
            continue

        @functools.wraps(fn)
        def wrapper(*args, __fn=fn, __name=fname, **kwargs):
            # locate work dir and progress callback
            work_dir = kwargs.get("work_dir")
            if work_dir is None:
                if __name == "process_video_subtitles" and len(args) > 1:
                    work_dir = args[1]
                elif args and isinstance(args[0], dict):
                    work_dir = args[0].get("work_dir")
            if work_dir is not None:
                register_job(work_dir)
                heartbeat(work_dir, "subtitling")
            cb = kwargs.get("on_progress")
            pos = 2 if __name == "process_video_subtitles" else 1
            if cb is None and len(args) > pos and callable(args[pos]):
                cb = args[pos]
                args = list(args)
                args[pos] = _progress_cb(cb, work_dir)
                args = tuple(args)
            else:
                kwargs["on_progress"] = _progress_cb(cb, work_dir)
            return __fn(*args, **kwargs)
        wrapper._selfheal_progress = True
        setattr(S, fname, wrapper)
    # handlers imported process_video_subtitles by name
    try:
        from app import handlers
        if not getattr(getattr(handlers, "process_video_subtitles", None), "_selfheal_progress", False):
            handlers.process_video_subtitles = S.process_video_subtitles
    except Exception:
        pass


def _progress_cb(cb, work_dir):
    def inner(stage_name, pct):
        heartbeat(work_dir, stage_name, pct)
        if cb:
            return cb(stage_name, pct)
    return inner


def _attach_notifier(handlers) -> None:
    orig = handlers._process_download

    @functools.wraps(orig)
    async def wrapped(query, context, *args, **kwargs):
        loop = asyncio.get_running_loop()
        holder: dict = {}

        async def notice():
            try:
                await handlers.safe_edit_message_text(query, RETRY_TEXT)
            except Exception:
                pass

        token = _pending_notice.set((notice, loop))
        try:
            return await orig(query, context, *args, **kwargs)
        finally:
            _pending_notice.reset(token)

    handlers._process_download = wrapped


_pending_notice: contextvars.ContextVar = contextvars.ContextVar("selfheal_notice", default=None)


def _install_telegram_recovery() -> None:
    try:
        from telegram import Bot
        from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
    except Exception as exc:
        logger.warning("Self-heal: telegram hook unavailable: %s", exc)
        return
    orig = Bot._do_post
    if getattr(orig, "_selfheal", False):
        return

    @functools.wraps(orig)
    async def _do_post(self, endpoint, data, *a, **kw):
        attempt = 0
        while True:
            try:
                return await orig(self, endpoint, data, *a, **kw)
            except RetryAfter as exc:
                if attempt >= 2:
                    raise
                delay = float(getattr(exc, "retry_after", 3) or 3)
                if hasattr(delay, "total_seconds"):
                    delay = delay.total_seconds()
                # Progress and archive document edits must not freeze the subtitle picker.
                if endpoint in {"editMessageMedia", "editMessageText", "editMessageCaption", "editMessageReplyMarkup"} and delay > 3:
                    logger.info("Self-heal: Telegram RetryAfter %.1fs on %s; skipping wait so the picker stays responsive", delay, endpoint)
                    raise
                if hasattr(delay, "total_seconds"):
                    delay = delay.total_seconds()
                attempt += 1
                logger.info("Self-heal: Telegram RetryAfter %.1fs on %s; waiting", delay, endpoint)
                await asyncio.sleep(min(delay, 30.0) + 0.5)
            except BadRequest as exc:
                action = classify(exc)
                if action == "ignore" and "too old" in str(exc).lower() or (
                    action == "ignore" and ("query id is invalid" in str(exc).lower() or "timeout expired" in str(exc).lower())
                ):
                    return True
                if action == "truncate" and isinstance(data, dict):
                    field = "text" if "text" in data else ("caption" if "caption" in data else None)
                    if field and attempt < 1:
                        limit = 4096 if field == "text" else 1024
                        data = dict(data)
                        data[field] = str(data[field])[: limit - 1]
                        attempt += 1
                        logger.info("Self-heal: truncated too-long %s on %s", field, endpoint)
                        continue
                raise
            except (TimedOut, NetworkError) as exc:
                if isinstance(exc, BadRequest) or attempt >= 2:
                    raise
                attempt += 1
                await asyncio.sleep(0.8 * attempt)

    _do_post._selfheal = True
    Bot._do_post = _do_post


def _install_admin_reports(application) -> None:
    global _report_sender
    bot = getattr(application, "bot", None)

    async def send(text: str):
        b = bot
        if b is None:
            return
        # Only the admin private chat. Never a channel.
        await b.send_message(chat_id=ADMIN_ID, text=text[:4000], disable_web_page_preview=True)

    if bot is not None:
        _report_sender = send

    try:
        from app import monitor
        orig = monitor.RequestMonitor.report_failure

        @functools.wraps(orig)
        def report_failure(self, exc=None, reason_key="", reason_text=""):
            res = orig(self, exc, reason_key, reason_text)
            try:
                blob = f"{type(exc).__name__ if exc is not None else ''} {exc or ''} {reason_key} {reason_text}".lower()
                if "cancel" in blob or "picker" in blob:
                    return res
                kind = error_kind(exc, reason_key or "request")
                ctx = f"{getattr(self, 'platform', '')} {getattr(self, 'media_type', '')}/{getattr(self, 'quality', '')} مرحله {getattr(self, 'stage', '')} {reason_text or ''}"
                report_to_admin(kind, exc, context=ctx.strip(), final_failure=True)
            except Exception:
                pass
            return res
        monitor.RequestMonitor.report_failure = report_failure
    except Exception as exc:
        logger.warning("Self-heal: monitor hook failed: %s", exc)

    if application is not None:
        try:
            orig_err = application.error_handlers and None
        except Exception:
            pass
        prev = getattr(application, "_selfheal_error_hook", False)
        if not prev:
            application._selfheal_error_hook = True
            # wrap existing handlers by adding an extra observer handler
            async def observer(update, context):
                err = getattr(context, "error", None)
                if isinstance(err, BaseException):
                    report_to_admin(error_kind(err, "handler"), err, context="خطای پردازش‌نشده", final_failure=False)
            try:
                application.add_error_handler(observer)
            except Exception:
                pass


async def start_health_async(application=None) -> None:
    start_health(asyncio.get_running_loop())
