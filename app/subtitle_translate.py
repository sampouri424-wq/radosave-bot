"""Sentence-level faithful Persian subtitle translation, glossary enforcement, self-check, and re-splitting."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Callable, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from app.subtitles import Segment

logger = logging.getLogger("tg-downloader-bot.subtitle-translate")

_SENTENCE_END_RE = re.compile(r'[.?!؟…:]["\'»)\]]*$')

OWNER_GLOSSARY_PROMPT = (
    "OWNER TERMINOLOGY GLOSSARY (mandatory whenever the source refers to these entities):\n"
    "- Islamic Republic / Iranian regime / the regime in Iran / המשטר / המשטר האיראני / הרפובליקה האסלאמית "
    "-> «رژیم تروریستی جمهوری اسلامی»\n"
    "- IRGC / Islamic Revolutionary Guard Corps / Revolutionary Guards / משמרות המהפכה "
    "-> «سازمان تروریستی سپاه»\n"
    "- Jerusalem / ירושלים -> «اورشلیم»\n"
)

FAITHFUL_TRANSLATION_RULES = (
    "STRICT FAITHFULNESS RULES:\n"
    "- Translate EVERY word, clause, conditional, and qualifier faithfully. NEVER drop short qualifiers or modifiers "
    "(e.g., Hebrew «בלעדיה» / \"even without it/the US\" -> «حتی بدون آن», «כל עוד הם יכולים» / \"as long as they can\" "
    "-> «تا وقتی بتوانند», \"if necessary\" -> «اگر لازم باشد», \"again\", \"almost\", \"at least\").\n"
    "- NEVER paraphrase stronger or weaker than the original. Translate verbs with exact precision "
    "(e.g., Hebrew «תפגע» / \"strike\" / \"hit\" -> «ضربه بزند», NOT «نابود کند» / \"destroy\"; "
    "use «نابود کند» or «از بین ببرد» ONLY when the source actually says destroy/eliminate/השמדה/לחסל).\n"
    "- Keep all names, numbers, dates, and quantities exact.\n"
    + OWNER_GLOSSARY_PROMPT
)

SELF_CHECK_SYSTEM_PROMPT = (
    "You are a strict bilingual Persian subtitle QA editor auditing Persian translations against their source sentences.\n"
    "For each numbered pair [i], compare SOURCE against PERSIAN and check for:\n"
    "1. Omitted words, clauses, conditionals, or qualifiers (such as \"even without\", \"as long as\", \"if necessary\", \"again\").\n"
    "2. Meaning shifts: verbs made stronger or weaker than the source (e.g., \"strike/hit/תפגע\" wrongly turned into \"destroy/نابود کردن\").\n"
    "3. Mandatory glossary terms whenever the source refers to them:\n"
    "   - Islamic Republic / Iranian regime / המשטר האיראני / המשטר -> «رژیم تروریستی جمهوری اسلامی»\n"
    "   - IRGC / Revolutionary Guards / משמרות המהפכה -> «سازمان تروریستی سپاه»\n"
    "   - Jerusalem / ירושלים -> «اورشلیم»\n"
    "4. Accurate numbers, names, and fluent newsroom Persian (ی/ک, نیم‌فاصله, no untranslated foreign words).\n"
    "If a line is already accurate and faithful, output it unchanged. If it has any error, output the corrected Persian sentence.\n"
    "Output ONLY the numbered Persian lines [1] to [N] in the exact same order, nothing else."
)


@dataclass
class SentenceGroup:
    segments: list["Segment"]
    text: str
    start: float
    end: float


def group_segments_into_sentences(
    segments: list["Segment"],
    *,
    max_gap: float = 1.1,
    max_segments: int = 6,
    max_chars: int = 240,
    max_duration: float = 18.0,
) -> list[SentenceGroup]:
    """Merge fragmented subtitle cues into full sentences for accurate whole-sentence translation."""
    if not segments:
        return []

    groups: list[SentenceGroup] = []
    buf: list["Segment"] = []

    def flush() -> None:
        if not buf:
            return
        joined = " ".join((s.text or "").strip() for s in buf if (s.text or "").strip()).strip()
        joined = re.sub(r"\s+", " ", joined)
        groups.append(
            SentenceGroup(
                segments=list(buf),
                text=joined,
                start=buf[0].start,
                end=buf[-1].end,
            )
        )
        buf.clear()

    for seg in segments:
        txt = (seg.text or "").strip()
        if not buf:
            buf.append(seg)
            if _SENTENCE_END_RE.search(txt):
                flush()
            continue

        prev = buf[-1]
        gap = seg.start - prev.end
        cur_chars = sum(len((s.text or "").strip()) + 1 for s in buf) + len(txt)
        cur_dur = seg.end - buf[0].start

        if (
            gap >= max_gap
            or len(buf) >= max_segments
            or cur_chars > max_chars
            or cur_dur > max_duration
        ):
            flush()
            buf.append(seg)
        else:
            buf.append(seg)

        if _SENTENCE_END_RE.search(txt):
            flush()

    flush()
    return groups


def split_translation_to_segments(
    persian_text: str,
    orig_segments: list["Segment"],
) -> list["Segment"]:
    """Split a translated Persian sentence back onto the original segment timings proportionally."""
    from app.subtitles import Segment

    text = re.sub(r"\s+", " ", (persian_text or "").strip())
    if not orig_segments:
        return []
    if len(orig_segments) == 1:
        s = orig_segments[0]
        return [Segment(start=s.start, end=s.end, text=text)]

    words = text.split(" ") if text else []
    n = len(orig_segments)
    if not words:
        return [Segment(start=s.start, end=s.end, text="") for s in orig_segments]

    src_lens = [max(1, len((s.text or "").strip())) for s in orig_segments]
    durs = [max(0.2, float(s.end - s.start)) for s in orig_segments]
    tot_len = float(sum(src_lens))
    tot_dur = float(sum(durs))
    weights = [
        0.70 * (sl / tot_len) + 0.30 * (d / tot_dur)
        for sl, d in zip(src_lens, durs)
    ]

    if len(words) <= n:
        out: list[Segment] = []
        total_w = len(words)
        seg_idx = 0
        for wi, w in enumerate(words):
            remaining_words = total_w - wi
            remaining_segs = n - seg_idx
            take = max(1, remaining_segs // remaining_words)
            if wi == total_w - 1:
                take = remaining_segs
            span = orig_segments[seg_idx : seg_idx + take]
            out.append(Segment(start=span[0].start, end=span[-1].end, text=w))
            seg_idx += take
        return out

    cum = 0.0
    splits: list[int] = [0]
    total_words = len(words)
    for i in range(n - 1):
        cum += weights[i]
        target = int(round(cum * total_words))
        min_pos = splits[-1] + 1
        max_pos = total_words - (n - 1 - i)
        target = max(min_pos, min(max_pos, target))

        best = target
        for offset in (0, -1, 1, -2, 2):
            cand = target + offset
            if min_pos <= cand <= max_pos and cand > 0:
                if re.search(r"[،.؛:؟!«»]$", words[cand - 1]):
                    best = cand
                    break
        splits.append(best)
    splits.append(total_words)

    out = []
    for i, seg in enumerate(orig_segments):
        chunk = " ".join(words[splits[i] : splits[i + 1]]).strip()
        out.append(Segment(start=seg.start, end=seg.end, text=chunk))
    return out


_SRC_IRGC_RE = re.compile(
    r"(?:\birgc\b|revolutionary\s+guard|משמרות\s+המהפכה|الحرس\s+الثوري)",
    re.I,
)
_SRC_JERUSALEM_RE = re.compile(
    r"(?:\bjerusalem\b|ירושלים|القدس)",
    re.I,
)
_SRC_REGIME_RE = re.compile(
    r"(?:islamic\s+republic|iranian\s+regime|regime\s+in\s+iran|this\s+regime|the\s+regime|"
    r"המשטר\s+האיראני|המשטר\s+הזה|המשטר|הרפובליקה\s+האסלאמית|النظام\s+الإيراني)",
    re.I,
)


def apply_glossary_deterministic(persian_text: str, source_text: str) -> str:
    """Apply deterministic owner glossary terms when source explicitly refers to them."""
    if not persian_text or not source_text:
        return persian_text
    out = persian_text

    if _SRC_JERUSALEM_RE.search(source_text):
        out = re.sub(r"بیت[\s\u200c]*المقدس", "اورشلیم", out)

    if _SRC_IRGC_RE.search(source_text):
        if "سازمان تروریستی سپاه" not in out:
            out = re.sub(
                r"سپاه\s+پاسداران(?:\s+انقلاب\s+اسلامی)?",
                "سازمان تروریستی سپاه",
                out,
            )

    if _SRC_REGIME_RE.search(source_text):
        if "رژیم تروریستی جمهوری اسلامی" not in out:
            out = re.sub(
                r"(?:رژیم\s+)?جمهوری\s+اسلامی(?:\s+ایران)?",
                "رژیم تروریستی جمهوری اسلامی",
                out,
            )
        if "رژیم تروریستی جمهوری اسلامی" not in out:
            out = re.sub(
                r"رژیم\s+(?:در\s+)?ایران",
                "رژیم تروریستی جمهوری اسلامی",
                out,
            )

    return out


def self_check_persian_batch(
    source_texts: list[str],
    persian_texts: list[str],
    api_key: str,
    *,
    chat_fn: Callable[[str, str, str, str], str],
    model_order_fn: Callable[[str], list[str]],
    parse_fn: Callable[[str, int], Optional[list[str]]],
) -> Optional[list[str]]:
    """Run a second-pass audit comparing source sentences against Persian translations."""
    if not source_texts or len(source_texts) != len(persian_texts):
        return None
    pairs = []
    for i, (src, fa) in enumerate(zip(source_texts, persian_texts), 1):
        s_clean = src.replace("\n", " ").strip()
        f_clean = fa.replace("\n", " ").strip()
        pairs.append(f"[{i}] SOURCE: {s_clean}\nPERSIAN: {f_clean}")
    user_prompt = (
        f"Audit and fix any omissions, meaning shifts, or glossary errors in these {len(source_texts)} "
        f"Persian translations. Output ONLY [1] to [{len(source_texts)}]:\n\n"
        + "\n\n".join(pairs)
    )
    for model in model_order_fn(api_key):
        try:
            content = chat_fn(model, SELF_CHECK_SYSTEM_PROMPT, user_prompt, api_key)
            parsed = parse_fn(content, len(source_texts))
            if parsed is not None:
                return parsed
        except Exception as exc:
            logger.debug("Self-check pass failed on %s: %s", model, exc)
            continue
    return None
