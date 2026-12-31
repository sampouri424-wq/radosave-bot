"""Cancellation state shared by a subtitle job and its worker threads."""
from __future__ import annotations

import contextvars
import logging
import subprocess
import threading
from pathlib import Path

logger = logging.getLogger("tg-downloader-bot.subtitle-cancel")
current: contextvars.ContextVar = contextvars.ContextVar("subtitle_cancel_control", default=None)


class Control:
    def __init__(self):
        self.cancelled = False
        self.user_released = False
        self.finished = False
        self.lock = threading.RLock()
        self.processes = set()
        self.jobs = []
        self.slots = []
        self.task = None
        self.release = None
        self.picker = None

    def check(self):
        if self.cancelled:
            from app import jobstate
            raise jobstate.DownloadAborted("subtitle job cancelled by user")

    def register(self, proc):
        with self.lock:
            self.processes.add(proc)
            if self.cancelled:
                kill(proc)

    def unregister(self, proc):
        with self.lock:
            self.processes.discard(proc)

    def cancel(self):
        from app import jobstate
        with self.lock:
            if self.cancelled or self.finished:
                return False
            self.cancelled = True
            processes = list(self.processes)
        for proc in processes:
            kill(proc)
        for job in list(self.jobs):
            jobstate.abort_job(job, "cancelled by user")
            jobstate.end_job(job)
        release = getattr(self, "release_cancel", None) or self.release
        if release is not None:
            release()
        for slot in list(self.slots):
            slot.cancel_release()
        if self.task is not None and not self.task.done():
            self.task.cancel()
        logger.info("Subtitle job cancelled; killed %d subtitle subprocess(es)", len(processes))
        return True


def kill(proc):
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception as exc:
        logger.warning("Could not kill subtitle subprocess: %s", type(exc).__name__)


def run(cmd, *args, **kwargs):
    """subprocess.run replacement whose process can be cancelled with its subtitle job."""
    control = current.get()
    if control is None:
        return subprocess.run(cmd, *args, **kwargs)
    control.check()
    timeout = kwargs.pop("timeout", None)
    check = kwargs.pop("check", False)
    input_data = kwargs.pop("input", None)
    if kwargs.pop("capture_output", False):
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    if input_data is not None:
        kwargs["stdin"] = subprocess.PIPE
    with control.lock:
        control.check()
        proc = subprocess.Popen(cmd, *args, **kwargs)
        control.register(proc)
    try:
        try:
            stdout, stderr = proc.communicate(input=input_data, timeout=timeout)
        except subprocess.TimeoutExpired:
            kill(proc)
            proc.communicate()
            raise
        control.check()
        if check and proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    finally:
        control.unregister(proc)


def consume(task):
    try:
        if not task.cancelled():
            task.exception()
    except Exception:
        pass
