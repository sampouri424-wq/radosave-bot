"""Free Tesseract OCR for burned-in video captions and STT cross-checking."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from PIL import Image, ImageOps

if TYPE_CHECKING:
    from app.subtitles import Segment, TextBand

logger = logging.getLogger("tg-downloader-bot.subtitle-ocr")

_INSTALLED_LANGS_CACHE: Optional[set[str]] = None

# Use single-script pack for Hebrew/Arabic/Persian so studio background noise is not misread as Latin junk.
_LANG_MAP = {
    "he": ("heb",),
    "iw": ("heb",),
    "hebrew": ("heb",),
    "ar": ("ara",),
    "arabic": ("ara",),
    "fa": ("fas",),
    "persian": ("fas",),
    "farsi": ("fas",),
    "en": ("eng",),
    "english": ("eng",),
}

_BIDI_MARKS_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


@dataclass(frozen=True)
class OcrCue:
    start: float
    end: float
    text: str


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def installed_ocr_langs() -> set[str]:
    global _INSTALLED_LANGS_CACHE
    if _INSTALLED_LANGS_CACHE is not None:
        return _INSTALLED_LANGS_CACHE
    if not tesseract_available():
        _INSTALLED_LANGS_CACHE = set()
        return _INSTALLED_LANGS_CACHE
    try:
        proc = subprocess.run(
            ["tesseract", "--list-langs"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
        langs = set()
        for line in (proc.stdout or "").splitlines():
            tok = line.strip()
            if tok and not tok.startswith("List of") and " " not in tok:
                langs.add(tok)
        _INSTALLED_LANGS_CACHE = langs
    except Exception as exc:
        logger.warning("Could not list tesseract languages: %s", exc)
        _INSTALLED_LANGS_CACHE = set()
    return _INSTALLED_LANGS_CACHE


def ocr_lang_for(detected_lang: Optional[str]) -> Optional[str]:
    avail = installed_ocr_langs()
    if not avail:
        return None
    key = (detected_lang or "").strip().lower()
    preferred = _LANG_MAP.get(key, ("heb", "ara", "eng"))
    chosen = [code for code in preferred if code in avail]
    if not chosen:
        if "eng" in avail:
            chosen = ["eng"]
        else:
            chosen = [sorted(avail)[0]]
    return "+".join(chosen)


def should_run_ocr(duration: float, *, force: Optional[bool] = None) -> bool:
    if force is not None:
        return bool(force) and tesseract_available()
    if os.getenv("SUBTITLE_OCR_ENABLED", "").strip().lower() in ("0", "false", "no", "off"):
        return False
    if not tesseract_available():
        return False
    if os.getenv("RENDER"):
        max_dur = float(os.getenv("SUBTITLE_OCR_MAX_DURATION", "150") or "150")
        return duration <= max_dur
    return True


def _script_ratio(text: str, lang: Optional[str]) -> float:
    key = (lang or "").strip().lower()
    letters = re.findall(r"[A-Za-z\u0590-\u05FF\u0600-\u06FF]", text)
    if not letters:
        return 0.0
    if key in ("he", "iw", "hebrew"):
        target = sum(1 for c in letters if "\u0590" <= c <= "\u05FF")
        return target / len(letters)
    if key in ("ar", "arabic", "fa", "persian", "farsi"):
        target = sum(1 for c in letters if "\u0600" <= c <= "\u06FF")
        return target / len(letters)
    if key in ("en", "english"):
        target = sum(1 for c in letters if "A" <= c <= "Z" or "a" <= c <= "z")
        return target / len(letters)
    return 1.0


def _clean_ocr_text(raw: str, lang: Optional[str] = None) -> str:
    if not raw:
        return ""
    raw = _BIDI_MARKS_RE.sub("", raw)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw.splitlines()]
    lines = [ln for ln in lines if ln]
    text = " ".join(lines).strip()
    # Remove common OCR edge artifacts (currency symbols, pipes, stray punctuation)
    text = re.sub(r"[₪|\\/_~\x60^=*<>\[\]{}@#]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -.,:;!?\"'()")
    if not text:
        return ""
    # Trim isolated 1-character non-word/garbage tokens at edges
    tokens = text.split()
    while tokens and len(re.findall(r"[A-Za-z\u0590-\u05FF\u0600-\u06FF0-9]", tokens[0])) == 0:
        tokens.pop(0)
    while tokens and len(re.findall(r"[A-Za-z\u0590-\u05FF\u0600-\u06FF0-9]", tokens[-1])) == 0:
        tokens.pop()
    text = " ".join(tokens).strip()
    letters = re.findall(r"[A-Za-z\u0590-\u05FF\u0600-\u06FF0-9]", text)
    if len(letters) < 2:
        return ""
    if lang and _script_ratio(text, lang) < 0.65:
        return ""
    return text


def _normalize_for_compare(text: str) -> str:
    t = _BIDI_MARKS_RE.sub("", text or "")
    t = re.sub(r"[^\w\u0590-\u05FF\u0600-\u06FF\s]", " ", t.lower())
    return re.sub(r"\s+", " ", t).strip()


def _text_similarity(a: str, b: str) -> float:
    na, nb = _normalize_for_compare(a), _normalize_for_compare(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def _mask_diff(a: bytes, b: bytes) -> float:
    if len(a) != len(b) or not a:
        return 255.0
    step = max(1, len(a) // 1600)
    diffs = 0
    count = 0
    for i in range(0, len(a), step):
        if a[i] != b[i]:
            diffs += 1
        count += 1
    return (diffs * 255.0) / max(1, count)


def _preprocess_caption_crop(gray_bytes: bytes, w: int, h: int) -> tuple[Optional[Image.Image], bytes]:
    """Prepare a cropped grayscale caption band for Tesseract (dark text on white background)."""
    img = Image.frombytes("L", (w, h), gray_bytes)
    hist = img.histogram()
    total = w * h
    if total == 0:
        return None, b""
    acc = 0
    p10 = p50 = p94 = 0
    for val, cnt in enumerate(hist):
        acc += cnt
        if p10 == 0 and acc >= total * 0.10:
            p10 = val
        if p50 == 0 and acc >= total * 0.50:
            p50 = val
        if p94 == 0 and acc >= total * 0.94:
            p94 = val
            break
    if p94 - p10 < 40:
        return None, b""

    # Bright text on darker background (most common for burned-in social/news captions)
    if p94 >= 185 and p50 < 165:
        thresh = max(180, int(p94 - 28))
        bw = img.point(lambda p, t=thresh: 0 if p >= t else 255, mode="L")
    else:
        bw = ImageOps.autocontrast(img, cutoff=2)

    mask_bytes = bw.tobytes()
    if h < 90:
        bw = bw.resize((w * 2, h * 2), Image.Resampling.BICUBIC)
    bw = ImageOps.expand(bw, border=14, fill=255)
    return bw, mask_bytes


def _run_tesseract(img: Image.Image, tmp_png: Path, tess_lang: str, lang: Optional[str]) -> str:
    img.save(tmp_png, format="PNG")
    try:
        proc = subprocess.run(
            [
                "tesseract",
                str(tmp_png),
                "stdout",
                "-l",
                tess_lang,
                "--psm",
                "6",
                "--oem",
                "1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            return ""
        return _clean_ocr_text(proc.stdout or "", lang=lang)
    except Exception as exc:
        logger.debug("tesseract failed on frame: %s", exc)
        return ""


def ocr_caption_band(
    video_path: Path,
    band: "TextBand",
    duration: float,
    work_dir: Path,
    *,
    lang: Optional[str] = None,
    interval_sec: float = 0.4,
    max_duration: Optional[float] = None,
) -> list[OcrCue]:
    """Sample only the detected caption band every ~0.4s, dedupe frames, and OCR with Tesseract."""
    if max_duration is not None and duration > max_duration:
        logger.info("Skipping caption OCR: duration %.1fs > limit %.1fs", duration, max_duration)
        return []
    tess_lang = ocr_lang_for(lang)
    if not tess_lang:
        return []

    from app.subtitles import _display_dims
    vid_w, vid_h = _display_dims(video_path)
    if vid_w <= 0 or vid_h <= 0:
        return []

    pad_x = 0.0
    pad_y = 0.008
    x0 = max(0.0, band.x0 - pad_x)
    x1 = min(1.0, band.x1 + pad_x)
    y0 = max(0.0, band.y0 - pad_y)
    y1 = min(1.0, band.y1 + pad_y)

    cx = int(round(x0 * vid_w))
    cy = int(round(y0 * vid_h))
    cw = max(32, int(round((x1 - x0) * vid_w)))
    ch = max(20, int(round((y1 - y0) * vid_h)))
    if cx + cw > vid_w:
        cw = vid_w - cx
    if cy + ch > vid_h:
        ch = vid_h - cy

    out_w = min(cw, 640)
    out_w = max(32, out_w - (out_w % 2))
    out_h = max(16, int(round(ch * (out_w / float(cw)))))
    out_h = out_h - (out_h % 2) or 16
    fps = 1.0 / max(0.2, float(interval_sec))

    vf = f"fps={fps:.4f},crop={cw}:{ch}:{cx}:{cy},scale={out_w}:{out_h}:flags=bilinear,format=gray"
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vf",
        vf,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    except Exception as exc:
        logger.warning("Caption OCR frame extraction failed: %s", exc)
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []

    raw = proc.stdout
    frame_size = out_w * out_h
    n_frames = len(raw) // frame_size
    if n_frames == 0:
        return []

    tmp_png = work_dir / "_ocr_band.png"
    prev_mask: Optional[bytes] = None
    prev_text: str = ""
    raw_cues: list[OcrCue] = []
    ocr_calls = 0

    try:
        for idx in range(n_frames):
            t0 = idx * interval_sec
            t1 = min(duration, t0 + interval_sec)
            frame = raw[idx * frame_size : (idx + 1) * frame_size]
            img, mask = _preprocess_caption_crop(frame, out_w, out_h)
            if img is None:
                text = ""
                prev_mask = None
                prev_text = ""
            elif prev_mask is not None and _mask_diff(prev_mask, mask) < 6.0:
                text = prev_text
            else:
                text = _run_tesseract(img, tmp_png, tess_lang, lang)
                ocr_calls += 1
                prev_mask = mask
                prev_text = text

            if not text:
                continue
            if raw_cues and (t0 - raw_cues[-1].end) <= interval_sec * 1.6 and _text_similarity(raw_cues[-1].text, text) >= 0.78:
                best_txt = raw_cues[-1].text if len(raw_cues[-1].text) >= len(text) else text
                raw_cues[-1] = OcrCue(start=raw_cues[-1].start, end=t1, text=best_txt)
            else:
                raw_cues.append(OcrCue(start=t0, end=t1, text=text))
    finally:
        tmp_png.unlink(missing_ok=True)

    logger.info(
        "Caption OCR (%s): %d sampled frames, %d tesseract calls -> %d deduped cues",
        tess_lang, n_frames, ocr_calls, len(raw_cues),
    )
    return raw_cues


def _words(text: str) -> list[str]:
    return [w for w in _normalize_for_compare(text).split() if len(w) >= 2]


def _word_overlap_ratio(needle_words: list[str], haystack_words: list[str]) -> float:
    if not needle_words:
        return 1.0
    if not haystack_words:
        return 0.0
    matched = 0
    for nw in needle_words:
        if any(nw == hw or SequenceMatcher(None, nw, hw).ratio() >= 0.78 for hw in haystack_words):
            matched += 1
    return matched / len(needle_words)


def _is_clean_ocr_cue(text: str, lang: Optional[str]) -> bool:
    if not text or len(text) < 3:
        return False
    if lang and _script_ratio(text, lang) < 0.75:
        return False
    w = _words(text)
    return len(w) >= 1


def merge_stt_with_ocr(
    segments: list["Segment"],
    ocr_cues: list[OcrCue],
    *,
    lang: Optional[str] = None,
) -> list["Segment"]:
    """Cross-check STT segments against burned-in caption OCR cues.

    - Recovers short cues that STT completely missed (sitting in gaps or absent from overlapping STT).
    - Prefers clean OCR text when STT is clearly missing words or garbled compared to OCR.
    """
    if not ocr_cues:
        return list(segments)

    from app.subtitles import Segment

    segs = [Segment(start=s.start, end=s.end, text=s.text, words=s.words) for s in segments]
    clean_cues = [c for c in ocr_cues if _is_clean_ocr_cue(c.text, lang)]
    if not clean_cues:
        return segs
    if not segs:
        return [Segment(start=c.start, end=c.end, text=c.text) for c in clean_cues]

    added: list[Segment] = []

    for cue in clean_cues:
        cue_words = _words(cue.text)
        if not cue_words:
            continue

        overlapping_idx = [
            i for i, s in enumerate(segs)
            if min(s.end, cue.end) - max(s.start, cue.start) >= 0.12
        ]
        nearby_words: list[str] = []
        for s in segs:
            if s.end >= cue.start - 1.5 and s.start <= cue.end + 1.5:
                nearby_words.extend(_words(s.text))

        if not overlapping_idx:
            cue_dur = cue.end - cue.start
            # Require either >=0.45s or >=2 words so 1-frame fade-out artifacts are not injected
            if (cue_dur >= 0.45 or len(cue_words) >= 2) and _word_overlap_ratio(cue_words, nearby_words) < 0.45:
                added.append(Segment(start=cue.start, end=cue.end, text=cue.text))
            continue

        coverage = _word_overlap_ratio(cue_words, nearby_words)
        if coverage >= 0.65:
            continue

        best_i = max(
            overlapping_idx,
            key=lambda i: min(segs[i].end, cue.end) - max(segs[i].start, cue.start),
        )
        stt_seg = segs[best_i]
        stt_words = _words(stt_seg.text)

        # Prefer OCR when STT is clearly missing words over the same span
        overlap_dur = min(stt_seg.end, cue.end) - max(stt_seg.start, cue.start)
        stt_dur = max(0.1, stt_seg.end - stt_seg.start)
        if len(cue_words) >= max(2, len(stt_words)) and coverage < 0.45 and (overlap_dur / stt_dur) >= 0.65:
            segs[best_i] = Segment(start=stt_seg.start, end=stt_seg.end, text=cue.text)
            continue

        # Recover missing words when OCR cue extends past STT boundary
        missing_tokens = [
            w for w in cue.text.split()
            if len(_words(w)) > 0 and _word_overlap_ratio(_words(w), nearby_words) < 0.75
        ]
        if missing_tokens:
            if cue.end > stt_seg.end + 0.15:
                added.append(Segment(start=max(stt_seg.end, cue.start), end=cue.end, text=" ".join(missing_tokens)))
            elif cue.start < stt_seg.start - 0.15:
                added.append(Segment(start=cue.start, end=min(stt_seg.start, cue.end), text=" ".join(missing_tokens)))

    if added:
        logger.info("OCR cross-check recovered %d missed cue(s) from burned-in captions", len(added))
        segs.extend(added)
        segs.sort(key=lambda s: (s.start, s.end))
        cleaned: list[Segment] = []
        for s in segs:
            if s.end <= s.start + 0.05:
                continue
            if cleaned and s.start < cleaned[-1].end:
                if s.end <= cleaned[-1].end + 0.05:
                    continue
                s = Segment(start=cleaned[-1].end, end=s.end, text=s.text, words=s.words)
            cleaned.append(s)
        segs = cleaned

    return segs
