"""Command-line entry point for running @RadoSave_bot's accurate subtitle pipeline on a local file or URL.

Usage:
    python -m app.subtitle_cli --input <file-or-URL> --out <path.mp4> [--lang auto|he|en|ar|...] [--font sahel|vazirmatn|...] [--style default|karaoke|...]

Environment variables:
    GROQ_API_KEY   Groq API key for accurate LLM translation + self-check (and Groq whisper-large-v3 STT).
                   If not set, falls back to Google Translate (and local/HF STT).
    HF_TOKEN       Optional Hugging Face token for HF Spaces STT fallback.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional

from app import subtitle_fonts, subtitles as S

logger = logging.getLogger("tg-downloader-bot.subtitle-cli")


def _fmt_srt_time(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    secs, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def write_sidecar_subtitles(segments: list[S.Segment], out_mp4: Path) -> tuple[Path, Path]:
    """Write cues_fa.json and <stem>.srt next to the output MP4."""
    cues_json = out_mp4.with_name(f"{out_mp4.stem}.cues_fa.json")
    srt_path = out_mp4.with_suffix(".srt")

    cues_data = [
        [round(float(seg.start), 3), round(float(seg.end), 3), seg.text]
        for seg in segments
    ]
    cues_json.write_text(json.dumps(cues_data, ensure_ascii=False, indent=2), encoding="utf-8")

    srt_lines = []
    for idx, seg in enumerate(segments, 1):
        srt_lines.append(f"{idx}\n{_fmt_srt_time(seg.start)} --> {_fmt_srt_time(seg.end)}\n{seg.text}\n")
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")
    return cues_json, srt_path


def _is_url(value: str) -> bool:
    low = (value or "").strip().lower()
    return low.startswith("http://") or low.startswith("https://")


def _download_input_url(url: str, work_dir: Path) -> Path:
    from app.downloader import download_media
    result = asyncio.run(download_media(url, work_dir, mode="video", quality="best"))
    path = result.get("path")
    if not path or not Path(path).is_file():
        raise RuntimeError(f"Failed to download video from URL: {url}")
    return Path(path)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.subtitle_cli",
        description="Run @RadoSave_bot's accurate Persian subtitle pipeline on a local video file or URL. "
                "Default subtitle size matches the bot: 9.10% of the frame's shorter side "
                "(10% larger than before), or 10% larger than the older size where that was larger.",
    )
    p.add_argument("--input", required=True, help="Input video file path or media URL")
    p.add_argument("--out", required=True, help="Output subtitled MP4 path")
    p.add_argument(
        "--lang",
        default="auto",
        help="Source speech language code (auto, he, en, ar, fa, ...). Default: auto",
    )
    p.add_argument(
        "--font",
        default=subtitle_fonts.DEFAULT_FONT,
        choices=sorted(subtitle_fonts.FONTS.keys()),
        help=f"Subtitle font (default: live bot default '{subtitle_fonts.DEFAULT_FONT}')",
    )
    p.add_argument(
        "--style",
        default="default",
        choices=sorted(subtitle_fonts.STYLES.keys()),
        help="Subtitle style (default: 'default')",
    )
    p.add_argument(
        "--stt",
        default="auto",
        choices=("auto", "groq", "ivrit", "local", "hf"),
        help="STT backend preference (default: auto; uses ivrit-ai on box for Hebrew when available, else Groq whisper-large-v3)",
    )
    p.add_argument(
        "--no-ocr",
        action="store_true",
        help="Disable burned-in caption OCR cross-checking",
    )
    p.add_argument(
        "--no-self-check",
        action="store_true",
        help="Disable the Groq translation self-check pass",
    )
    p.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose debug logging",
    )
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if not os.getenv("GROQ_API_KEY", "").strip():
        logger.warning(
            "GROQ_API_KEY is not set in environment. Translation will fall back to Google Translate "
            "(less accurate than Groq LLM + self-check). Set GROQ_API_KEY for full accuracy."
        )

    out_path = Path(args.out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lang = None if args.lang.strip().lower() == "auto" else args.lang.strip().lower()

    with tempfile.TemporaryDirectory(prefix="radosave-cli-") as td:
        work_dir = Path(td)
        if _is_url(args.input):
            logger.info("Downloading URL: %s", args.input)
            video_path = _download_input_url(args.input, work_dir)
        else:
            video_path = Path(args.input).expanduser().resolve()
            if not video_path.is_file():
                parser.error(f"Input file not found: {video_path}")

        appearance = {"theme": args.style, "font": args.font}
        if args.no_self_check:
            os.environ["SUBTITLE_SELF_CHECK"] = "0"

        def on_progress(stage: str, pct: int) -> None:
            if pct in (0, 50, 100):
                logger.info("Stage %-12s %3d%%", stage, pct)

        result = S.process_video_subtitles(
            video_path,
            work_dir,
            on_progress=on_progress,
            appearance=appearance,
            language=lang,
            stt_backend=args.stt,
            use_ocr=not args.no_ocr,
        )

        produced = Path(result["path"])
        shutil.move(str(produced), str(out_path))

        segments = (result.get("edit_data") or {}).get("segments") or []
        cues_json, srt_path = write_sidecar_subtitles(segments, out_path)

        summary = {
            "out_mp4": str(out_path),
            "cues_json": str(cues_json),
            "srt": str(srt_path),
            "stt_provider": result.get("stt_provider"),
            "translate_provider": result.get("translate_provider"),
            "segments_count": result.get("segments_count"),
            "hidden_text_bands": result.get("hidden_text_bands"),
            "font": args.font,
            "style": args.style,
            "width": result.get("width"),
            "height": result.get("height"),
            "duration": result.get("duration"),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
