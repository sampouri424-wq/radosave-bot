"""Prepare every delivered video as a mobile-gallery-compatible MP4."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import struct
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("tg-downloader-bot.gallery")

VIDEO_EXTS = {
    ".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".3gp", ".3g2",
    ".flv", ".ts", ".mts", ".m2ts", ".mpg", ".mpeg", ".wmv", ".ogv",
    ".f4v", ".asf", ".divx", ".vob",
}
AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav", ".flac", ".oga", ".wma", ".amr"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".heif", ".tif", ".tiff", ".svg"}
INTERNAL_EXTS = {".json", ".txt", ".cookies", ".srt", ".ass", ".vtt", ".csv", ".zip"}

_lock = threading.RLock()
_registry_lock = threading.Lock()
_prepared: "OrderedDict[str, tuple]" = OrderedDict()
_cancelled: ContextVar[Optional[threading.Event]] = ContextVar("gallery_cancelled", default=None)


class GalleryVideoError(RuntimeError):
    pass


@dataclass
class PreparedVideo:
    path: Path
    width: int
    height: int
    duration: int
    thumbnail: Optional[bytes] = None
    action: str = "remux"

    def telegram_kwargs(self) -> dict:
        data = dict(
            width=self.width,
            height=self.height,
            duration=self.duration,
            supports_streaming=True,
        )
        if self.thumbnail:
            data["thumbnail"] = self.thumbnail
        return data


def probe(path: Path) -> dict:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, check=True, timeout=30,
        )
        return json.loads(res.stdout)
    except Exception as exc:
        logger.info("Gallery probe failed for %s (%s)", Path(path).name, type(exc).__name__)
        return {}


def _video_stream(data: dict) -> Optional[dict]:
    for s in data.get("streams", []) or []:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            return s
    return None


def is_video(path: Path) -> bool:
    """Recognize video containers, including unusual or missing extensions."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in VIDEO_EXTS:
        # Some sites label audio-only files as .webm.
        if suffix == ".webm":
            data = probe(path)
            if data and not _video_stream(data):
                return False
        return True
    if suffix in AUDIO_EXTS or suffix in IMAGE_EXTS or suffix in INTERNAL_EXTS:
        return False
    if not path.is_file():
        return False
    if suffix == ".gif":
        return False
    data = probe(path)
    fmt = (data.get("format") or {}).get("format_name", "")
    if not data or "image2" in fmt or fmt.endswith("_pipe"):
        return False
    return _video_stream(data) is not None


def _number(value, default=0.0) -> float:
    try:
        n = float(value)
        return n if math.isfinite(n) else default
    except (TypeError, ValueError):
        return default


def _duration(data: dict, video: dict) -> float:
    return _number((data.get("format") or {}).get("duration"), _number(video.get("duration"))) or _number(video.get("duration"))


def _dimensions(video: dict) -> tuple[int, int]:
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    rotation = _number((video.get("tags") or {}).get("rotate"))
    for sd in video.get("side_data_list") or []:
        if "rotation" in sd:
            rotation = _number(sd["rotation"])
    if abs(int(rotation)) % 180 == 90:
        w, h = h, w
    return w, h


def is_faststart(path: Path) -> bool:
    """Return True when the MP4 moov atom precedes mdat."""
    try:
        size = Path(path).stat().st_size
        with Path(path).open("rb") as f:
            pos = 0
            while pos + 8 <= size:
                f.seek(pos)
                header = f.read(8)
                length, kind = struct.unpack(">I4s", header)
                header_len = 8
                if length == 1:
                    ext = f.read(8)
                    if len(ext) != 8:
                        return False
                    length = struct.unpack(">Q", ext)[0]
                    header_len = 16
                elif length == 0:
                    length = size - pos
                if kind == b"moov":
                    return True
                if kind == b"mdat" or length < header_len:
                    return False
                pos += length
    except (OSError, struct.error):
        pass
    return False


def _signature(path: Path):
    try:
        st = path.stat()
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def _remember(path: Path, prepared: PreparedVideo) -> None:
    with _registry_lock:
        key = os.path.realpath(path)
        _prepared[key] = (_signature(path), prepared, _signature(prepared.path))
        _prepared.move_to_end(key)
        while len(_prepared) > 64:
            _prepared.popitem(last=False)


def _existing(path: Path) -> Optional[PreparedVideo]:
    with _registry_lock:
        entry = _prepared.get(os.path.realpath(path))
        if not entry:
            return None
        sig, prepared, out_sig = entry
        if sig is not None and sig == _signature(path) and out_sig is not None and out_sig == _signature(prepared.path):
            return prepared
    return None


def _check_cancel(path: Path) -> None:
    from app import jobstate, subtitle_cancel
    control = subtitle_cancel.current.get()
    if control is not None:
        control.check()
    event = _cancelled.get()
    if event is not None and event.is_set():
        raise jobstate.DownloadAborted("video conversion cancelled")
    if jobstate.is_aborted_for_path(path):
        raise jobstate.DownloadAborted("video conversion aborted")


def _heartbeat(path: Path) -> None:
    try:
        from app import jobstate, selfheal
        job = jobstate.job_for_path(path)
        if job is not None:
            job.touch()
        selfheal.heartbeat(path, stage="processing")
    except Exception:
        pass


def _run(cmd: list[str], path: Path, work: Path, timeout: float) -> None:
    from app import subtitle_cancel, selfheal
    _check_cancel(path)
    control = subtitle_cancel.current.get()
    stop = threading.Event()
    with tempfile.TemporaryFile() as errors:
        # Delivery conversion must preserve the resolution produced by the preceding step.
        token = selfheal._mode.set({})
        try:
            proc = subprocess.Popen(
                cmd[:-1] + ["-progress", "pipe:1", "-nostats", cmd[-1]],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
            )
        finally:
            selfheal._mode.reset(token)
        if control is not None:
            control.register(proc)
        last: dict[bytes, bytes] = {}

        def reader():
            try:
                for line in proc.stdout:
                    key, _, value = line.strip().partition(b"=")
                    if key in (b"out_time_us", b"total_size", b"frame"):
                        if last.get(key) != value:
                            last[key] = value
                            _heartbeat(path)
            except Exception:
                pass

        worker = threading.Thread(target=reader, daemon=True)
        worker.start()
        started = time.monotonic()
        _heartbeat(path)
        try:
            while True:
                _check_cancel(path)
                code = proc.poll()
                if code is not None:
                    break
                if time.monotonic() - started > timeout:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                stop.wait(0.5)
            if code != 0:
                _check_cancel(path)
                errors.seek(0)
                detail = errors.read().decode("utf-8", "replace")[-500:]
                raise GalleryVideoError(f"FFmpeg video conversion failed ({code}): {detail}")
        finally:
            stop.set()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            worker.join(timeout=2)
            if proc.stdout:
                proc.stdout.close()
            if control is not None:
                control.unregister(proc)


def _thumbnail(path: Path, duration: float) -> Optional[bytes]:
    for seek in ([1.0, 0.0] if duration > 2 else [0.0]):
        try:
            from app import selfheal
            token = selfheal._mode.set({})
            try:
                res = subprocess.run(
                    ["ffmpeg", "-v", "error", "-threads", "2", "-ss", f"{seek:.2f}", "-i", str(path),
                     "-frames:v", "1", "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
                     "-threads", "2", "-q:v", "5", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
                    capture_output=True, check=True, timeout=30,
                )
            finally:
                selfheal._mode.reset(token)
            if 0 < len(res.stdout) <= 200 * 1024:
                return res.stdout
        except Exception as exc:
            logger.info("Gallery thumbnail failed for %s (%s)", path.name, type(exc).__name__)
    return None


def prepare(path: Path) -> Optional[PreparedVideo]:
    """Remux compatible video or transcode it at the original resolution.

    Returns None only when ffprobe cannot read the input, preserving the previous
    handling of unreadable files. A failed conversion of readable media raises.
    """
    import shutil
    path = Path(path)
    ready = _existing(path)
    if ready is not None:
        return ready
    while not _lock.acquire(timeout=0.5):
        _check_cancel(path)
        _heartbeat(path)
    try:
        ready = _existing(path)
        if ready is not None:
            return ready
        _check_cancel(path)
        data = probe(path)
        if not data:
            return None
        video = _video_stream(data)
        if video is None:
            return None
        audio = next((s for s in data.get("streams", [])
                      if s.get("codec_type") == "audio"), None)
        duration = _duration(data, video)
        w, h = int(video.get("width") or 0), int(video.get("height") or 0)
        fmt = (data.get("format") or {}).get("format_name", "")
        container_ok = path.suffix.lower() in {".mp4", ".mov"} and "mp4" in fmt.split(",")
        profile = str(video.get("profile") or "")
        video_ok = (
            video.get("codec_name") == "h264"
            and video.get("pix_fmt") == "yuv420p"
            and profile in {"High", "Main", "Baseline", "Constrained Baseline", ""}
            and not (w % 2 or h % 2)
        )
        audio_ok = audio is None or (
            audio.get("codec_name") == "aac"
            and int(audio.get("channels") or 2) <= 2
        )
        copy_video = container_ok and video_ok

        work = Path(tempfile.mkdtemp(prefix=".gallery_", dir=str(path.parent)))
        out = work / (path.stem + ".mp4")
        previous = None
        try:
            from app import jobstate
            job = jobstate.job_for_path(path)
            if job is not None:
                previous = job.stage
                jobstate.stage(job, "processing")
        except Exception:
            job = None

        cmd = ["ffmpeg", "-y", "-v", "error", "-threads", "2", "-i", str(path),
               "-map", f"0:{video['index']}"]
        if audio is not None:
            cmd += ["-map", f"0:{audio['index']}"]
        if copy_video:
            cmd += ["-c:v", "copy"]
        else:
            filters = []
            if w % 2 or h % 2:
                # H.264 4:2:0 requires even dimensions; pad rather than shrink.
                filters.append("pad=ceil(iw/2)*2:ceil(ih/2)*2")
            if filters:
                cmd += ["-vf", ",".join(filters)]
            cmd += [
                "-c:v", "libx264", "-preset", "superfast", "-crf", "20",
                "-profile:v", "high", "-pix_fmt", "yuv420p",
                "-x264-params", "rc-lookahead=5:ref=1:sync-lookahead=0",
                "-filter_threads", "2", "-threads", "2",
            ]
        cmd += ["-tag:v", "avc1"]
        if audio is not None:
            if audio_ok:
                cmd += ["-c:a", "copy"]
            else:
                cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
        cmd += ["-map_metadata", "0", "-sn", "-dn", "-movflags", "+faststart", "-f", "mp4", str(out)]
        try:
            action = "remux" if copy_video and audio_ok else "transcode"
            logger.info("Preparing gallery video %s: %s (%s/%s)", path.name, action,
                        video.get("codec_name"), audio.get("codec_name") if audio else "no audio")
            _run(cmd, path, work, timeout=max(1800.0, duration * 120.0))
            result = probe(out)
            final_video = _video_stream(result)
            if not final_video or not out.is_file() or not is_faststart(out):
                raise GalleryVideoError("Converted video is not a valid faststart MP4")
            fw, fh = _dimensions(final_video)
            fd = _duration(result, final_video) or duration
            prepared = PreparedVideo(out, fw, fh, int(round(fd)), _thumbnail(out, fd), action)
            _remember(path, prepared)
            _remember(out, prepared)
            return prepared
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        finally:
            if job is not None and previous:
                jobstate.stage(job, previous)
    finally:
        _lock.release()


async def prepare_async(path: Path) -> Optional[PreparedVideo]:
    event = threading.Event()

    def run():
        token = _cancelled.set(event)
        try:
            return prepare(Path(path))
        finally:
            _cancelled.reset(token)

    task = asyncio.create_task(asyncio.to_thread(run))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        event.set()
        try:
            await asyncio.shield(task)
        except BaseException:
            pass
        raise
