"""Word timing and alignment for active-word subtitle highlighting."""
from __future__ import annotations

import difflib
import math
import unicodedata

LEAD_SECONDS = 0.08
YELLOW = "&H00D4FF&"  # #FFD400, ASS stores BGR


def normalize(word: str) -> str:
    word = (word or "").replace("ي", "ی").replace("ك", "ک")
    return "".join(ch for ch in word.casefold() if ch.isalnum())


def proportional(start: float, end: float, words: list[str], lead: bool = True) -> list[float]:
    if not words:
        return []
    duration = max(0.0, end - start)
    weights = [max(1, sum(1 for ch in w if not unicodedata.category(ch).startswith(("P", "S", "C")) and not ch.isspace()))
               for w in words]
    total = sum(weights)
    out = []
    acc = 0
    for i, weight in enumerate(weights):
        t = start + duration * acc / total
        if i and lead:
            t = max(start, t - LEAD_SECONDS)
        out.append(t)
        acc += weight
    return out


def timings_for(seg, words: list[str] | None = None) -> list[float]:
    words = words if words is not None else (seg.text or "").split()
    saved = getattr(seg, "words", None)
    if saved and len(saved) == len(words):
        try:
            if all(normalize(str(item[0])) == normalize(w) for item, w in zip(saved, words)):
                out = []
                prev = float(seg.start)
                for item in saved:
                    t = float(item[1])
                    if not math.isfinite(t):
                        raise ValueError("invalid word time")
                    t = min(max(t, prev), max(float(seg.start), float(seg.end)))
                    out.append(t)
                    prev = t
                return out
        except (TypeError, ValueError, IndexError):
            pass
    return proportional(float(seg.start), float(seg.end), words)


def attach_groq_words(segments: list, raw_words) -> None:
    """Attach Groq word timestamps to original-language transcript segments."""
    if not segments or not isinstance(raw_words, list):
        return
    spoken = []
    for item in raw_words:
        if not isinstance(item, dict):
            continue
        try:
            st = float(item["start"])
            en = float(item.get("end", st))
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(st) or not math.isfinite(en):
            continue
        parts = str(item.get("word") or "").split()
        for j, part in enumerate(parts):
            a = st + (max(st, en) - st) * j / len(parts)
            spoken.append((normalize(part), a))
    if not spoken:
        return
    spoken.sort(key=lambda x: x[1])

    flat = []
    for si, seg in enumerate(segments):
        for wi, word in enumerate(seg.text.split()):
            flat.append((si, wi, word, normalize(word)))
    if not flat:
        return

    assigned = [None] * len(flat)
    matcher = difflib.SequenceMatcher(None, [x[3] for x in flat], [x[0] for x in spoken], autojunk=False)
    for block in matcher.get_matching_blocks():
        for k in range(block.size):
            if flat[block.a + k][3]:
                assigned[block.a + k] = spoken[block.b + k][1]

    offset = 0
    for si, seg in enumerate(segments):
        words = seg.text.split()
        times = assigned[offset:offset + len(words)]
        offset += len(words)
        if not words:
            continue
        fallback = proportional(seg.start, seg.end, words, lead=False)
        known = []
        for i, t in enumerate(times):
            if t is not None and seg.start - 0.5 <= t <= seg.end + 0.5:
                known.append((i, min(max(t, seg.start), seg.end)))
        if not known:
            continue
        values = list(fallback)
        for i, t in known:
            values[i] = t
        # Interpolate words that Whisper merged, omitted, or spelled differently.
        anchors = list(known)
        if anchors[0][0] != 0:
            anchors.insert(0, (0, seg.start))
        # Use the segment end as a virtual final anchor.
        end_anchor = (len(words), seg.end)
        points = anchors + [end_anchor]
        for (a, ta), (b, tb) in zip(points, points[1:]):
            for i in range(a + 1, b):
                values[i] = ta + (max(ta, tb) - ta) * (i - a) / (b - a)
        if known[0][0] != 0:
            values[0] = seg.start
        prev = seg.start
        for i in range(len(values)):
            values[i] = min(max(values[i], prev), seg.end)
            prev = values[i]
        seg.words = [[w, round(t, 3)] for w, t in zip(words, values)]
