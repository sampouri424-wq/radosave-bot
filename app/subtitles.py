"""ابزار رایگان زیرنویس فارسی برای ویدیوها (رونویسی، ترجمه، چسباندن با فونت وزیرمتن).

معماری موتورها (کاملاً رایگان):
1. تبدیل گفتار به متن (STT):
   - موتور اول (سریع‌ترین و دقیق‌ترین، در صورت تنظیم GROQ_API_KEY):
     Groq Whisper API (whisper-large-v3-turbo با پشتیبان whisper-large-v3) با زمان‌بندی دقیق سگمنت‌ها.
     فایل صوتی برای ویدیوهای طولانی به قطعات ۱۰ دقیقه‌ای (حدود ۲.۴ مگابایت) تقسیم می‌شود.
   - موتور پشتیبان بدون کلید (فعال به‌صورت پیش‌فرض):
     بخش‌بندی خودکار گفتار روی مکث‌ها با ffmpeg silencedetect + رونویسی با HF Spaces
     (openai-whisper.hf.space و پشتیبان hf-audio-whisper-large-v3.hf.space، با پشتیبانی اختیاری از HF_TOKEN).

2. ترجمه به فارسی:
   - اگر زبان گفتار فارسی باشد، ترجمه انجام نمی‌شود و متن فارسی مستقیماً زیرنویس می‌شود.
   - موتور اول (در صورت تنظیم GROQ_API_KEY):
     مدل رایگان Groq LLM (llama-3.3-70b-versatile با پشتیبان openai/gpt-oss-120b) برای ترجمه طبیعی و روان.
   - موتور پشتیبان بدون کلید:
     Google Translate (translate.googleapis.com) با حفظ دقیق زمان‌بندی سگمنت‌ها.

3. چسباندن زیرنویس:
   - خروجی ASS با فونت Vazirmatn-Bold و شکل‌دهی صحیح راست‌به‌چپ (libass + HarfBuzz).
   - رمزگذاری سبک با libx264 -preset ultrafast و سقف وضوح 720p (ضلع کوتاه) برای مصرف کم CPU و رم ۵۱۲ مگابایتی.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from app import jobstate
from app.downloader import probe_media

logger = logging.getLogger("tg-downloader-bot.subtitles")

FONTS_DIR = Path(__file__).resolve().parent / "fonts"
VAZIR_FONT_PATH = FONTS_DIR / "Vazirmatn-Bold.ttf"
VAZIR_FONT_NAME = "Vazirmatn"

# سقف ضلع کوتاه هنگام چسباندن زیرنویس برای حفظ سرعت و رم روی سرور رایگان (512 MB / 0.15 CPU)
MAX_BURN_SHORT_SIDE = 720
# طول هر قطعه صوتی برای Groq (ثانیه): ۱۰ دقیقه ≈ ۲.۴ مگابایت MP3 مونو 32kbps
GROQ_CHUNK_SECONDS = 600.0
# بازه طول هر قطعه گفتار در حالت بدون کلید (silencedetect)
KEYLESS_MIN_CHUNK_SEC = 2.5
KEYLESS_TARGET_CHUNK_SEC = 9.0
KEYLESS_MAX_CHUNK_SEC = 14.0

GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_STT_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")
GROQ_TRANSLATE_MODELS = ("llama-3.3-70b-versatile", "openai/gpt-oss-120b")

HF_WHISPER_SPACES = (
    ("https://openai-whisper.hf.space", "predict"),
    ("https://hf-audio-whisper-large-v3.hf.space", "transcribe_1"),
)


class SubtitleError(Exception):
    """خطای پردازش زیرنویس فارسی."""

    def __init__(self, message: str, *, reason: str = "subtitle_failed") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass
class Segment:
    start: float
    end: float
    text: str


ProgressCallback = Optional[Callable[[str, int], None]]


def _groq_api_key() -> str:
    return os.getenv("GROQ_API_KEY", "").strip()


def _hf_token() -> str:
    return os.getenv("HF_TOKEN", "").strip()


def _check_abort(work_dir: Path) -> None:
    if jobstate.is_aborted_for_path(work_dir):
        raise jobstate.DownloadAborted("subtitle job aborted by watchdog")


def _touch(work_dir: Path) -> None:
    jobstate.note_progress(work_dir)


# ---------- تشخیص زبان فارسی ----------

_PERSIAN_CHAR_RE = re.compile(r"[؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿]")
_ALPHA_CHAR_RE = re.compile(r"[A-Za-z؀-ۿЀ-ӿͰ-Ͽ一-鿿぀-ヿ가-힯]")


def is_persian_language(lang_code: Optional[str]) -> bool:
    if not lang_code:
        return False
    low = lang_code.strip().lower()
    return low in {"fa", "fas", "per", "persian", "farsi"}


def is_mostly_persian_text(text: str) -> bool:
    if not text:
        return False
    alpha = _ALPHA_CHAR_RE.findall(text)
    if not alpha:
        return False
    persian = _PERSIAN_CHAR_RE.findall(text)
    return (len(persian) / len(alpha)) >= 0.55


def is_segments_persian(segments: list[Segment], detected_lang: Optional[str] = None) -> bool:
    if is_persian_language(detected_lang):
        return True
    combined = " ".join(s.text for s in segments if s.text)
    return is_mostly_persian_text(combined)


# ---------- استخراج صدا و تشخیص مکث ----------

def extract_audio_mp3(video_path: Path, out_mp3: Path, work_dir: Path) -> float:
    """استخراج صدای مونو 16kHz 32kbps روی دیسک و برگرداندن مدت‌زمان به ثانیه."""
    _check_abort(work_dir)
    cmd = [
        "ffmpeg", "-y", "-i", str(video_path),
        "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "libmp3lame", "-b:a", "32k",
        str(out_mp3),
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=300)
    if res.returncode != 0 or not out_mp3.is_file() or out_mp3.stat().st_size == 0:
        err = (res.stderr or "")[-300:]
        if "does not contain any stream" in err.lower() or "output file does not contain" in err.lower():
            raise SubtitleError("Video has no audio track", reason="no_audio")
        raise SubtitleError(f"Audio extraction failed: {err}", reason="extract_failed")
    _touch(work_dir)
    meta = probe_media(out_mp3)
    dur = float(meta.get("duration") or 0.0)
    if dur <= 0:
        vmeta = probe_media(video_path)
        dur = float(vmeta.get("duration") or 0.0)
    return dur


def detect_speech_chunks(audio_path: Path, duration: float) -> list[tuple[float, float]]:
    """پیدا کردن بازه‌های گفتار با ffmpeg silencedetect برای بخش‌بندی دقیق زیرنویس."""
    if duration <= 0:
        return []
    if duration <= KEYLESS_MAX_CHUNK_SEC:
        return [(0.0, duration)]

    cmd = [
        "ffmpeg", "-i", str(audio_path),
        "-af", "silencedetect=noise=-32dB:d=0.35",
        "-f", "null", "-",
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=180)
    stderr = res.stderr or ""

    silences: list[tuple[float, float]] = []
    cur_start: Optional[float] = None
    for line in stderr.splitlines():
        m_start = re.search(r"silence_start:s*([0-9.]+)", line)
        if m_start:
            cur_start = float(m_start.group(1))
            continue
        m_end = re.search(r"silence_end:s*([0-9.]+)", line)
        if m_end:
            end_t = float(m_end.group(1))
            st = cur_start if cur_start is not None else max(0.0, end_t - 0.35)
            silences.append((st, end_t))
            cur_start = None
    if cur_start is not None:
        silences.append((cur_start, duration))

    # تبدیل سکوت‌ها به بازه‌های گفتار
    speech: list[tuple[float, float]] = []
    cursor = 0.0
    for s_start, s_end in silences:
        if s_start - cursor >= 0.25:
            speech.append((cursor, s_start))
        cursor = max(cursor, s_end)
    if duration - cursor >= 0.25:
        speech.append((cursor, duration))

    if not speech:
        speech = [(0.0, duration)]

    # ادغام بازه‌های خیلی کوتاه و شکستن بازه‌های خیلی بلند
    merged: list[tuple[float, float]] = []
    for st, en in speech:
        if merged and (en - merged[-1][0]) <= KEYLESS_TARGET_CHUNK_SEC and (st - merged[-1][1]) <= 1.2:
            merged[-1] = (merged[-1][0], en)
        else:
            merged.append((st, en))

    final_chunks: list[tuple[float, float]] = []
    for st, en in merged:
        span = en - st
        if span <= KEYLESS_MAX_CHUNK_SEC:
            if final_chunks and (en - st) < KEYLESS_MIN_CHUNK_SEC and (en - final_chunks[-1][0]) <= KEYLESS_MAX_CHUNK_SEC:
                final_chunks[-1] = (final_chunks[-1][0], en)
            else:
                final_chunks.append((st, en))
        else:
            # تقسیم یکنواخت گفتار پیوسته به قطعات ~8 ثانیه‌ای
            n_parts = max(2, int(round(span / 8.0)))
            step = span / n_parts
            for i in range(n_parts):
                c_st = st + i * step
                c_en = en if i == n_parts - 1 else st + (i + 1) * step
                final_chunks.append((c_st, c_en))

    return [(round(a, 3), round(b, 3)) for a, b in final_chunks if b - a >= 0.2]


def _slice_audio(src_audio: Path, start: float, end: float, out_path: Path, *, wav: bool = False) -> None:
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{start:.3f}",
        "-to", f"{end:.3f}",
        "-i", str(src_audio),
        "-ac", "1", "-ar", "16000",
    ]
    if wav:
        cmd += ["-c:a", "pcm_s16le", str(out_path)]
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", "32k", str(out_path)]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=120)
    if res.returncode != 0 or not out_path.is_file():
        raise SubtitleError(f"Audio slice failed: {(res.stderr or '')[-200:]}", reason="extract_failed")


# ---------- موتور ۱ STT: Groq Whisper ----------

def _multipart_body(fields: dict[str, str], file_field: str, filename: str, mime: str, data: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        + data
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _groq_transcribe_chunk(chunk_path: Path, api_key: str) -> tuple[list[Segment], Optional[str]]:
    audio_bytes = chunk_path.read_bytes()
    last_err: Optional[Exception] = None
    for model in GROQ_STT_MODELS:
        for attempt in range(3):
            fields = {
                "model": model,
                "response_format": "verbose_json",
                "timestamp_granularities[]": "segment",
                "temperature": "0",
            }
            body, ctype = _multipart_body(fields, "file", chunk_path.name, "audio/mpeg", audio_bytes)
            req = urllib.request.Request(
                GROQ_STT_URL,
                data=body,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": ctype,
                    "User-Agent": "RadoSaveBot/1.0",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                lang = payload.get("language")
                raw_segs = payload.get("segments") or []
                segs: list[Segment] = []
                for s in raw_segs:
                    txt = (s.get("text") or "").strip()
                    if not txt:
                        continue
                    st = float(s.get("start") or 0.0)
                    en = float(s.get("end") or (st + 2.0))
                    if en <= st:
                        en = st + 1.0
                    segs.append(Segment(start=st, end=en, text=txt))
                if not segs and (payload.get("text") or "").strip():
                    dur = float(payload.get("duration") or 5.0)
                    segs.append(Segment(start=0.0, end=dur, text=payload["text"].strip()))
                return segs, lang
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace")[:250]
                except Exception:
                    pass
                last_err = SubtitleError(f"Groq STT HTTP {e.code}: {err_body}", reason="stt_failed")
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                break
            except Exception as e:
                last_err = SubtitleError(f"Groq STT error: {e}", reason="stt_failed")
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
    raise last_err or SubtitleError("Groq STT failed", reason="stt_failed")


def _transcribe_with_groq(
    audio_mp3: Path,
    duration: float,
    work_dir: Path,
    api_key: str,
    on_progress: ProgressCallback = None,
) -> tuple[list[Segment], Optional[str]]:
    chunks: list[tuple[float, float]] = []
    pos = 0.0
    while pos < duration:
        end = min(duration, pos + GROQ_CHUNK_SECONDS)
        if end - pos >= 0.2:
            chunks.append((pos, end))
        pos = end
    if not chunks:
        chunks = [(0.0, max(1.0, duration))]

    all_segs: list[Segment] = []
    detected_lang: Optional[str] = None
    total = len(chunks)
    for idx, (st, en) in enumerate(chunks):
        _check_abort(work_dir)
        chunk_file = work_dir / f"stt_chunk_{idx}.mp3"
        try:
            if total == 1 and audio_mp3.stat().st_size < 20 * 1024 * 1024:
                use_file = audio_mp3
            else:
                _slice_audio(audio_mp3, st, en, chunk_file, wav=False)
                use_file = chunk_file
            segs, lang = _groq_transcribe_chunk(use_file, api_key)
            if lang and not detected_lang:
                detected_lang = lang
            for s in segs:
                all_segs.append(Segment(start=s.start + st, end=min(duration, s.end + st), text=s.text))
        finally:
            if chunk_file.exists():
                chunk_file.unlink(missing_ok=True)
        _touch(work_dir)
        if on_progress:
            on_progress("transcribe", int(((idx + 1) / total) * 100))

    return all_segs, detected_lang


# ---------- موتور ۲ STT: HF Spaces Whisper (بدون کلید / اختیاری HF_TOKEN) ----------

_space_fn_cache: dict[tuple[str, str], int] = {}


def _gradio_fn_index(host: str, api_name: str, headers: dict[str, str]) -> int:
    key = (host, api_name)
    if key in _space_fn_cache:
        return _space_fn_cache[key]
    req = urllib.request.Request(f"{host}/config", headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        cfg = json.loads(resp.read().decode("utf-8"))
    for i, dep in enumerate(cfg.get("dependencies", [])):
        if dep.get("api_name") == api_name:
            _space_fn_cache[key] = i
            return i
    raise SubtitleError(f"Gradio endpoint {api_name} not found on {host}", reason="stt_failed")


def _hf_space_transcribe_wav(wav_path: Path, host: str, api_name: str) -> str:
    headers = {"User-Agent": "Mozilla/5.0"}
    tok = _hf_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    fn_idx = _gradio_fn_index(host, api_name, headers)
    wav_bytes = wav_path.read_bytes()
    body, ctype = _multipart_body({}, "files", wav_path.name, "audio/wav", wav_bytes)
    req = urllib.request.Request(
        f"{host}/gradio_api/upload",
        data=body,
        headers={**headers, "Content-Type": ctype},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        uploaded = json.loads(resp.read().decode("utf-8"))
    fpath = uploaded[0]

    shash = uuid.uuid4().hex[:11]
    file_obj = {
        "path": fpath,
        "url": f"{host}/gradio_api/file={fpath}",
        "orig_name": wav_path.name,
        "size": len(wav_bytes),
        "mime_type": "audio/wav",
        "meta": {"_type": "gradio.FileData"},
    }
    join_payload = json.dumps({
        "data": [file_obj, "transcribe"],
        "fn_index": fn_idx,
        "session_hash": shash,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{host}/gradio_api/queue/join",
        data=join_payload,
        headers={**headers, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()

    req = urllib.request.Request(f"{host}/gradio_api/queue/data?session_hash={shash}", headers=headers)
    with urllib.request.urlopen(req, timeout=90) as resp:
        while True:
            raw = resp.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except ValueError:
                continue
            msg = ev.get("msg")
            if msg == "process_completed":
                if not ev.get("success"):
                    err = (ev.get("output") or {}).get("error") or ev.get("title") or "space error"
                    raise SubtitleError(f"HF Space {host} error: {err}", reason="stt_failed")
                data_out = (ev.get("output") or {}).get("data") or []
                return str(data_out[0] if data_out else "").strip()
            if msg == "unexpected_error":
                raise SubtitleError(f"HF Space {host} unexpected error", reason="stt_failed")
    raise SubtitleError(f"HF Space {host} stream ended without result", reason="stt_failed")


def _transcribe_with_hf_spaces(
    audio_mp3: Path,
    duration: float,
    work_dir: Path,
    on_progress: ProgressCallback = None,
) -> tuple[list[Segment], Optional[str]]:
    chunks = detect_speech_chunks(audio_mp3, duration)
    if not chunks:
        return [], None

    segments: list[Segment] = []
    total = len(chunks)
    consecutive_failures = 0

    for idx, (st, en) in enumerate(chunks):
        _check_abort(work_dir)
        wav_file = work_dir / f"stt_u_{idx}.wav"
        text = ""
        last_err: Optional[Exception] = None
        try:
            _slice_audio(audio_mp3, st, en, wav_file, wav=True)
            for host, api_name in HF_WHISPER_SPACES:
                for attempt in range(2):
                    try:
                        text = _hf_space_transcribe_wav(wav_file, host, api_name)
                        last_err = None
                        break
                    except Exception as e:
                        last_err = e
                        logger.warning("HF Space STT failed (%s, attempt %d): %s", host, attempt + 1, e)
                        if attempt == 0:
                            time.sleep(1.5)
                if last_err is None:
                    break
        finally:
            if wav_file.exists():
                wav_file.unlink(missing_ok=True)

        if last_err is not None:
            consecutive_failures += 1
            if consecutive_failures >= 3 or (total <= 3 and consecutive_failures >= total):
                raise SubtitleError(f"Speech-to-text failed: {last_err}", reason="stt_failed")
        else:
            consecutive_failures = 0
            if text:
                segments.append(Segment(start=st, end=en, text=text))

        _touch(work_dir)
        if on_progress:
            on_progress("transcribe", int(((idx + 1) / total) * 100))

    return segments, None


def transcribe_audio(
    audio_mp3: Path,
    duration: float,
    work_dir: Path,
    on_progress: ProgressCallback = None,
) -> tuple[list[Segment], Optional[str], str]:
    """تبدیل صدا به سگمنت‌های زمان‌دار. خروجی: (segments, detected_lang, provider_name)."""
    groq_key = _groq_api_key()
    if groq_key:
        try:
            segs, lang = _transcribe_with_groq(audio_mp3, duration, work_dir, groq_key, on_progress=on_progress)
            return segs, lang, "groq-whisper"
        except jobstate.DownloadAborted:
            raise
        except Exception as exc:
            logger.warning("Groq STT failed, falling back to HF Spaces Whisper: %s", exc)

    segs, lang = _transcribe_with_hf_spaces(audio_mp3, duration, work_dir, on_progress=on_progress)
    return segs, lang, "hf-space-whisper"


# ---------- ترجمه به فارسی با حفظ دقیق زمان‌بندی ----------

def _groq_translate_batch(texts: list[str], api_key: str) -> Optional[list[str]]:
    if not texts:
        return []
    numbered = "\n".join(f"[{i + 1}] {t.replace(chr(10), ' ').strip()}" for i, t in enumerate(texts))
    system_prompt = (
        "You are a professional Persian (Farsi) subtitle translator. "
        "Translate each numbered subtitle line into natural, fluent, conversational Persian suitable for video subtitles. "
        "Keep translations concise and faithful to the speaker's tone. "
        "Preserve the exact numbering [1], [2], ... with ONE translated line per number. "
        "Output ONLY the numbered Persian lines, with no explanations or extra text."
    )
    for model in GROQ_TRANSLATE_MODELS:
        payload = json.dumps({
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": numbered},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            GROQ_CHAT_URL,
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "RadoSaveBot/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            content = (data["choices"][0]["message"]["content"] or "").strip()
            parsed: dict[int, str] = {}
            for line in content.splitlines():
                m = re.match(r"^\s*\[(\d+)\]\s*(.+?)\s*$", line)
                if m:
                    parsed[int(m.group(1))] = m.group(2).strip()
            if len(parsed) == len(texts) and all((i + 1) in parsed for i in range(len(texts))):
                return [parsed[i + 1] for i in range(len(texts))]
            logger.warning("Groq translation line count mismatch (%d vs %d) on %s", len(parsed), len(texts), model)
        except Exception as e:
            logger.warning("Groq translation failed on %s: %s", model, e)
    return None


def _google_translate_single(text: str) -> str:
    clean = text.strip()
    if not clean:
        return ""
    url = (
        "https://translate.googleapis.com/translate_a/single"
        "?client=gtx&sl=auto&tl=fa&dt=t&q=" + urllib.parse.quote(clean)
    )
    last_err: Optional[Exception] = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return "".join(part[0] for part in (data[0] or []) if part and part[0]).strip()
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
    raise SubtitleError(f"Google Translate failed: {last_err}", reason="translate_failed")


def _google_translate_batch(texts: list[str]) -> list[str]:
    if not texts:
        return []
    if len(texts) == 1:
        return [_google_translate_single(texts[0])]
    # جداسازی خطوط با نشانه عددی برای حفظ زمینه جمله و هم‌ترازی دقیق سگمنت‌ها
    joined = "\n".join(f"[[{i}]] {t.replace(chr(10), ' ').strip()}" for i, t in enumerate(texts))
    if len(joined) <= 1800:
        try:
            out = _google_translate_single(joined)
            parsed: dict[int, str] = {}
            for line in out.splitlines():
                m = re.match(r"^\s*\[\[\s*(\d+)\s*\]\]\s*(.*?)\s*$", line)
                if m:
                    parsed[int(m.group(1))] = m.group(2).strip()
            if len(parsed) == len(texts) and all(i in parsed for i in range(len(texts))):
                return [parsed[i] for i in range(len(texts))]
        except Exception:
            pass
    # پشتیبان تک‌تک با تضمین حفظ کامل زمان‌بندی
    return [_google_translate_single(t) for t in texts]


def translate_segments_to_persian(
    segments: list[Segment],
    detected_lang: Optional[str],
    work_dir: Path,
    on_progress: ProgressCallback = None,
) -> tuple[list[Segment], bool, str]:
    """ترجمه سگمنت‌ها به فارسی (اگر گفتار خودش فارسی باشد، بدون ترجمه برمی‌گرداند).

    خروجی: (segments_fa, was_translated, provider_name)
    """
    if not segments:
        return [], False, "none"
    if is_segments_persian(segments, detected_lang):
        if on_progress:
            on_progress("translate", 100)
        return segments, False, "native-persian"

    groq_key = _groq_api_key()
    batch_size = 25 if groq_key else 10
    result: list[Segment] = []
    used_provider = "google-translate"
    total = len(segments)

    for start_idx in range(0, total, batch_size):
        _check_abort(work_dir)
        batch = segments[start_idx:start_idx + batch_size]
        texts = [s.text for s in batch]
        translated: Optional[list[str]] = None
        if groq_key:
            translated = _groq_translate_batch(texts, groq_key)
            if translated is not None:
                used_provider = "groq-llm"
        if translated is None:
            translated = _google_translate_batch(texts)
        for seg, fa_text in zip(batch, translated):
            result.append(Segment(start=seg.start, end=seg.end, text=fa_text or seg.text))
        _touch(work_dir)
        if on_progress:
            on_progress("translate", int((min(start_idx + batch_size, total) / total) * 100))

    return result, True, used_provider


# ---------- ساخت زیرنویس ASS با فونت وزیرمتن و شکل‌دهی RTL ----------

def _split_long_segments(segments: list[Segment], max_chars: int = 84, max_dur: float = 6.5) -> list[Segment]:
    """تقسیم سگمنت‌های طولانی به زیرنویس‌های خوانا و متناسب با زمان."""
    out: list[Segment] = []
    for seg in segments:
        txt = re.sub(r"\s+", " ", (seg.text or "")).strip()
        if not txt:
            continue
        dur = max(0.4, seg.end - seg.start)
        if len(txt) <= max_chars and dur <= max_dur:
            out.append(Segment(start=seg.start, end=seg.end, text=txt))
            continue

        words = txt.split(" ")
        n_parts = max(2, int((len(txt) + max_chars - 1) // max_chars), int(dur // max_dur) + 1)
        n_parts = min(n_parts, len(words))
        if n_parts <= 1:
            out.append(Segment(start=seg.start, end=seg.end, text=txt))
            continue

        # تقسیم کلمات با وزن طول کاراکترها
        target_len = len(txt) / n_parts
        chunks: list[str] = []
        cur: list[str] = []
        cur_len = 0
        for w in words:
            if cur and (cur_len + len(w) + 1) > target_len and len(chunks) < n_parts - 1:
                chunks.append(" ".join(cur))
                cur = [w]
                cur_len = len(w)
            else:
                cur.append(w)
                cur_len += len(w) + (1 if cur_len else 0)
        if cur:
            chunks.append(" ".join(cur))

        total_chars = max(1, sum(len(c) for c in chunks))
        t_cursor = seg.start
        for i, c in enumerate(chunks):
            frac = len(c) / total_chars
            t_next = seg.end if i == len(chunks) - 1 else t_cursor + dur * frac
            out.append(Segment(start=t_cursor, end=max(t_cursor + 0.35, t_next), text=c))
            t_cursor = t_next
    return out


def _wrap_persian_lines(text: str, max_line_chars: int = 42) -> str:
    """خط‌شکنی تمیز فارسی (حداکثر ۲ خط) با افزودن نشانه راست‌به‌چپ RLM."""
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return ""
    if len(clean) <= max_line_chars:
        return "\u200f" + clean
    words = clean.split(" ")
    mid = len(clean) / 2.0
    best_idx = 1
    best_diff = 1e9
    acc = 0
    for i in range(1, len(words)):
        acc += len(words[i - 1]) + (1 if i > 1 else 0)
        diff = abs(acc - mid)
        if diff < best_diff:
            best_diff = diff
            best_idx = i
    line1 = " ".join(words[:best_idx]).strip()
    line2 = " ".join(words[best_idx:]).strip()
    if not line2:
        return "\u200f" + line1
    return "\u200f" + line1 + "\\N\u200f" + line2


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        cs = 0
        s += 1
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass(text: str) -> str:
    return text.replace("{", "(").replace("}", ")")


def write_ass_file(segments: list[Segment], ass_path: Path, width: int, height: int) -> None:
    """نوشتن فایل زیرنویس ASS با فونت Vazirmatn، کادر خوانا و ترازبندی پایین صفحه."""
    w = max(320, int(width or 1280))
    h = max(240, int(height or 720))
    is_vertical = h > w
    # اندازه فونت متناسب با ارتفاع تصویر (خوانا روی گوشی و دسکتاپ)
    font_size = max(16, int(round(h * (0.044 if is_vertical else 0.058))))
    outline = max(2, int(round(font_size * 0.085)))
    shadow = max(1, int(round(font_size * 0.04)))
    margin_v = max(22, int(round(h * (0.08 if is_vertical else 0.06))))
    margin_lr = max(20, int(round(w * 0.05)))
    max_line_chars = 30 if is_vertical else 44

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {w}\n"
        f"PlayResY: {h}\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{VAZIR_FONT_NAME},{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,{outline},{shadow},2,{margin_lr},{margin_lr},{margin_v},1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    cues = _split_long_segments(segments, max_chars=max_line_chars * 2)
    lines = [header]
    for cue in cues:
        wrapped = _wrap_persian_lines(_escape_ass(cue.text), max_line_chars=max_line_chars)
        if not wrapped:
            continue
        lines.append(
            f"Dialogue: 0,{_fmt_ass_time(cue.start)},{_fmt_ass_time(cue.end)},Default,,0,0,0,,{wrapped}\n"
        )
    ass_path.write_text("".join(lines), encoding="utf-8")


# ---------- چسباندن زیرنویس روی ویدیو با ffmpeg و گزارش درصد پیشرفت ----------

def _escape_ffmpeg_filter_path(path: Path) -> str:
    s = str(path).replace("\\", "/")
    s = s.replace(":", "\\:").replace("'", "\\'")
    return s


def _compute_output_dims(width: int, height: int) -> tuple[int, int, Optional[str]]:
    """اگر ضلع کوتاه ویدیو از 720 بزرگ‌تر باشد، به 720p محدود می‌کند تا سرعت و رم بهینه بماند."""
    if not width or not height:
        return 1280, 720, None
    short = min(width, height)
    if short <= MAX_BURN_SHORT_SIDE:
        # تضمین زوج بودن ابعاد برای yuv420p
        ow = width - (width % 2)
        oh = height - (height % 2)
        return ow, oh, None
    scale = MAX_BURN_SHORT_SIDE / float(short)
    ow = max(2, int(round(width * scale)) & ~1)
    oh = max(2, int(round(height * scale)) & ~1)
    return ow, oh, f"scale={ow}:{oh}"


def burn_subtitles(
    video_path: Path,
    ass_path: Path,
    out_path: Path,
    duration: float,
    work_dir: Path,
    scale_filter: Optional[str] = None,
    on_progress: ProgressCallback = None,
) -> Path:
    """چسباندن زیرنویس ASS روی ویدیو با مصرف کم CPU و گزارش درصد پیشرفت."""
    _check_abort(work_dir)
    ass_esc = _escape_ffmpeg_filter_path(ass_path)
    fonts_esc = _escape_ffmpeg_filter_path(FONTS_DIR)
    sub_filter = f"ass='{ass_esc}':fontsdir='{fonts_esc}'"
    vf = f"{scale_filter},{sub_filter}" if scale_filter else sub_filter

    def _run(audio_args: list[str]) -> tuple[int, str]:
        cmd = [
            "ffmpeg", "-y",
            "-i", str(video_path),
            "-vf", vf,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "25",
            "-pix_fmt", "yuv420p",
            "-threads", "2",
            *audio_args,
            "-movflags", "+faststart",
            "-progress", "pipe:1", "-nostats",
            str(out_path),
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        last_pct = -1
        last_touch = time.monotonic()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if jobstate.is_aborted_for_path(work_dir):
                    proc.kill()
                    raise jobstate.DownloadAborted("subtitle burn aborted by watchdog")
                line = line.strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit() and duration > 0:
                        cur_sec = int(val) / 1_000_000.0
                        pct = max(0, min(99, int((cur_sec / duration) * 100)))
                        now = time.monotonic()
                        if now - last_touch >= 2.0:
                            _touch(work_dir)
                            last_touch = now
                        if on_progress and pct >= last_pct + 5:
                            last_pct = pct
                            on_progress("burn", pct)
            stderr_tail = proc.stderr.read()[-400:] if proc.stderr else ""
            rc = proc.wait()
            return rc, stderr_tail
        except BaseException:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
            raise

    # اول با کپی صدا بدون کدگذاری مجدد (سریع‌تر و کم‌مصرف‌تر)
    rc, err = _run(["-c:a", "copy"])
    if rc != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        logger.info("Audio copy failed during subtitle burn, retrying with AAC: %s", err[-150:])
        rc, err = _run(["-c:a", "aac", "-b:a", "128k"])
    if rc != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        raise SubtitleError(f"FFmpeg subtitle burn failed: {err}", reason="burn_failed")

    _touch(work_dir)
    if on_progress:
        on_progress("burn", 100)
    return out_path


# ---------- پایپ‌لاین کامل ----------

def process_video_subtitles(
    video_path: Path,
    work_dir: Path,
    on_progress: ProgressCallback = None,
) -> dict:
    """پایپ‌لاین کامل: استخراج صدا -> رونویسی -> ترجمه فارسی -> ساخت ASS -> چسباندن روی ویدیو.

    خروجی dict شامل: path, duration, width, height, stt_provider, translate_provider, translated, segments_count
    """
    _check_abort(work_dir)
    vmeta = probe_media(video_path)
    orig_w = int(vmeta.get("width") or 0)
    orig_h = int(vmeta.get("height") or 0)
    out_w, out_h, scale_filter = _compute_output_dims(orig_w, orig_h)

    if on_progress:
        on_progress("extract", 0)
    audio_mp3 = work_dir / "sub_audio.mp3"
    duration = extract_audio_mp3(video_path, audio_mp3, work_dir)
    if on_progress:
        on_progress("extract", 100)

    if on_progress:
        on_progress("transcribe", 0)
    try:
        segments, detected_lang, stt_provider = transcribe_audio(
            audio_mp3, duration, work_dir, on_progress=on_progress
        )
    finally:
        audio_mp3.unlink(missing_ok=True)

    logger.info("Subtitle transcription provider: %s (segments=%d, language=%s)", stt_provider, len(segments), detected_lang)
    if not segments:
        raise SubtitleError("No speech detected in video", reason="no_speech")

    if on_progress:
        on_progress("translate", 0)
    fa_segments, was_translated, trans_provider = translate_segments_to_persian(
        segments, detected_lang, work_dir, on_progress=on_progress
    )

    logger.info("Subtitle translation provider: %s", trans_provider)
    ass_path = work_dir / "subtitles.ass"
    write_ass_file(fa_segments, ass_path, out_w, out_h)

    if on_progress:
        on_progress("burn", 0)
    out_video = work_dir / f"{video_path.stem}_fa_sub.mp4"
    burn_subtitles(
        video_path,
        ass_path,
        out_video,
        duration,
        work_dir,
        scale_filter=scale_filter,
        on_progress=on_progress,
    )
    ass_path.unlink(missing_ok=True)

    final_meta = probe_media(out_video)
    return {
        "path": out_video,
        "duration": final_meta.get("duration") or int(round(duration)),
        "width": final_meta.get("width") or out_w,
        "height": final_meta.get("height") or out_h,
        "stt_provider": stt_provider,
        "translate_provider": trans_provider,
        "translated": was_translated,
        "segments_count": len(fa_segments),
    }
