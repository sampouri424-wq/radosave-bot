"""Tests for accurate subtitle pipeline: Groq whisper-large-v3 primary, OCR cross-check,
whole-sentence translation + self-check, owner glossary, and CLI entry point."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import subtitle_cli, subtitle_fonts, subtitle_ocr, subtitle_translate
from app import subtitles as S


class TestAccurateSTT(unittest.TestCase):
    def test_groq_stt_primary_is_whisper_large_v3(self):
        self.assertEqual(S.GROQ_STT_MODELS[0], "whisper-large-v3")
        self.assertIn("whisper-large-v3-turbo", S.GROQ_STT_MODELS)

    def test_groq_transcribe_passes_explicit_language(self):
        with tempfile.TemporaryDirectory() as td:
            audio = Path(td) / "a.mp3"
            audio.write_bytes(b"audio-bytes")
            captured_bodies = []

            def fake_urlopen(req, timeout=120):
                captured_bodies.append(req.data)
                payload = {
                    "language": "he",
                    "segments": [{"start": 0.0, "end": 2.0, "text": "שלום עולם"}],
                }
                return io.BytesIO(json.dumps(payload).encode("utf-8"))

            with patch.object(S.urllib.request, "urlopen", side_effect=fake_urlopen):
                segs, lang = S._groq_transcribe_chunk(audio, "fake-key", language="he")
            self.assertEqual(lang, "he")
            self.assertEqual(len(segs), 1)
            self.assertIn(b'name="model"\r\n\r\nwhisper-large-v3', captured_bodies[0])
            self.assertIn(b'name="language"\r\n\r\nhe', captured_bodies[0])

    def test_local_whisper_blocked_on_render(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"RENDER": "true"}):
            self.assertFalse(S._ivrit_hebrew_available())
            with self.assertRaises(S.SubtitleError):
                S._transcribe_with_local_whisper(Path(td) / "a.mp3", Path(td), language="he")


class TestOCRCrossCheck(unittest.TestCase):
    def test_recovers_missed_short_cues_and_drops_noise(self):
        stt = [
            S.Segment(0.0, 4.5, "הכנו תוכנית לפעולה עוצמתית באיראן"),
            S.Segment(4.6, 9.2, "יחד עם ארצות הברית, אם צריך"),
        ]
        ocr = [
            subtitle_ocr.OcrCue(9.3, 10.1, "גם בלעדיה"),
            subtitle_ocr.OcrCue(10.5, 10.8, "דג"),  # short 0.3s 1-word artifact should be ignored
        ]
        merged = subtitle_ocr.merge_stt_with_ocr(stt, ocr, lang="he")
        texts = [s.text for s in merged]
        self.assertTrue(any("בלעדיה" in t for t in texts))
        self.assertFalse(any(t == "דג" for t in texts))

    def test_prefers_clean_ocr_when_stt_drops_words(self):
        stt = [S.Segment(103.5, 105.0, "אבל")]
        ocr = [subtitle_ocr.OcrCue(103.5, 105.0, "אבל כל עוד הם יכולים")]
        merged = subtitle_ocr.merge_stt_with_ocr(stt, ocr, lang="he")
        self.assertEqual(len(merged), 1)
        self.assertIn("כל עוד הם יכולים", merged[0].text)

    def test_render_ocr_limit(self):
        with patch.object(subtitle_ocr, "tesseract_available", return_value=True), \
             patch.dict(os.environ, {"RENDER": "true", "SUBTITLE_OCR_MAX_DURATION": "150"}, clear=False):
            self.assertTrue(subtitle_ocr.should_run_ocr(120.0))
            self.assertFalse(subtitle_ocr.should_run_ocr(300.0))


class TestSentenceTranslationAndGlossary(unittest.TestCase):
    def test_group_and_proportional_split_preserves_timings(self):
        segs = [
            S.Segment(0.0, 2.0, "We prepared a plan"),
            S.Segment(2.0, 4.5, "together with the US,"),
            S.Segment(4.5, 5.5, "even without it."),
        ]
        groups = subtitle_translate.group_segments_into_sentences(segs)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].text, "We prepared a plan together with the US, even without it.")

        fa = "ما برنامه‌ای همراه با ایالات متحده آماده کردیم، حتی بدون آن."
        split = subtitle_translate.split_translation_to_segments(fa, segs)
        self.assertEqual(len(split), 3)
        self.assertEqual([(s.start, s.end) for s in split], [(s.start, s.end) for s in segs])
        self.assertTrue(all(s.text.strip() for s in split))

    def test_glossary_deterministic(self):
        self.assertEqual(
            subtitle_translate.apply_glossary_deterministic(
                "سپاه پاسداران به زیر زمین می‌رود", "משמרות המהפכה נכנסים מתחת לקרקע"
            ),
            "سازمان تروریستی سپاه به زیر زمین می‌رود",
        )
        self.assertEqual(
            subtitle_translate.apply_glossary_deterministic(
                "پایتخت ما بیت‌المقدس است", "Our capital is Jerusalem"
            ),
            "پایتخت ما اورشلیم است",
        )
        self.assertEqual(
            subtitle_translate.apply_glossary_deterministic(
                "باید رژیم در ایران را سرنگون کرد", "להפיל את המשטר באיראן"
            ),
            "باید رژیم تروریستی جمهوری اسلامی را سرنگون کرد",
        )
        # No double-prefixing
        already = "رژیم تروریستی جمهوری اسلامی"
        self.assertEqual(
            subtitle_translate.apply_glossary_deterministic(already, "המשטר האיראני"),
            already,
        )

    def test_prompt_has_faithfulness_and_glossary(self):
        p = S._TRANSLATE_SYSTEM_PROMPT
        self.assertIn("رژیم تروریستی جمهوری اسلامی", p)
        self.assertIn("سازمان تروریستی سپاه", p)
        self.assertIn("اورشلیم", p)
        self.assertIn("תפגע", p)
        self.assertIn("בלעדיה", p)

    def test_groq_translate_batch_runs_self_check(self):
        calls = []

        def fake_chat(model, sys_prompt, user_prompt, api_key, timeout=90.0):
            calls.append((sys_prompt, user_prompt))
            if len(calls) == 1:
                return "[1] این طرح رژیم را نابود خواهد کرد."
            return "[1] این طرح به رژیم تروریستی جمهوری اسلامی ضربه خواهد زد."

        with patch.object(S, "groq_translation_model_order", return_value=["openai/gpt-oss-120b"]), \
             patch.object(S, "_groq_chat", side_effect=fake_chat):
            out = S._groq_translate_batch(["תוכנית שתפגע במשטר הזה"], "fake-key")
        self.assertEqual(len(calls), 2)
        self.assertEqual(out, ["این طرح به رژیم تروریستی جمهوری اسلامی ضربه خواهد زد."])


class TestSubtitleCLI(unittest.TestCase):
    def test_parser_defaults_to_live_font(self):
        args = subtitle_cli.build_parser().parse_args(["--input", "in.mp4", "--out", "out.mp4"])
        self.assertEqual(args.font, subtitle_fonts.DEFAULT_FONT)
        self.assertEqual(args.style, "default")
        self.assertEqual(args.lang, "auto")

    def test_write_sidecar_subtitles(self):
        with tempfile.TemporaryDirectory() as td:
            out_mp4 = Path(td) / "demo.mp4"
            segs = [S.Segment(0.0, 2.5, "درود بر ایران"), S.Segment(2.5, 5.0, "پاینده باد آزادی")]
            cues_json, srt = subtitle_cli.write_sidecar_subtitles(segs, out_mp4)
            self.assertTrue(cues_json.is_file())
            self.assertTrue(srt.is_file())
            data = json.loads(cues_json.read_text(encoding="utf-8"))
            self.assertEqual(data, [[0.0, 2.5, "درود بر ایران"], [2.5, 5.0, "پاینده باد آزادی"]])
            self.assertIn("00:00:00,000 --> 00:00:02,500", srt.read_text(encoding="utf-8"))

    def test_standing_rules_in_new_modules(self):
        root = Path(__file__).resolve().parent.parent / "app"
        for name in ("subtitle_ocr.py", "subtitle_translate.py", "subtitle_cli.py"):
            txt = (root / name).read_text(encoding="utf-8")
            self.assertNotIn("🇮🇷", txt, name)
            import re
            self.assertIsNone(re.search(r"(?<![\u0600-\u06FF])سلام(?![\u0600-\u06FF])", txt), name)


if __name__ == "__main__":
    unittest.main()
