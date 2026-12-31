"""English subtitles for Persian videos."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import subtitle_fonts as fonts
from app import subtitle_prefs as prefs
from app import subtitle_target
from app import subtitles as S
from app.keyboards import platform_keyboard

ADMIN = 2066398246
USER = 424242


class EnglishSubtitles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"DATA_DIR": self.tmp.name})
        self.env.start()
        prefs._data = None
        self.token = subtitle_target.current.set("fa")

    def tearDown(self):
        subtitle_target.current.reset(self.token)
        self.env.stop()
        self.tmp.cleanup()
        prefs._data = None

    def test_button_is_full_width_under_persian_row(self):
        for lang in ("fa", "en"):
            for uid in (USER, ADMIN):
                rows = platform_keyboard(lang, uid).inline_keyboard
                data = [[b.callback_data for b in row] for row in rows]
                i = data.index(["submode:open"])
                self.assertEqual(data[i + 1], ["submode:open_en"])
                self.assertEqual(len(rows[i + 1]), 1)
                button = rows[i + 1][0]
                self.assertEqual(button.text, "اضافه کردن زیرنویس انگلیسی به ویدیوی فارسی (ترجمه)")
                self.assertEqual(button.icon_custom_emoji_id, rows[i][0].icon_custom_emoji_id)
                self.assertEqual(button.icon_custom_emoji_id, "5886371069941523029")
                self.assertNotIn("سلام", button.text)
                self.assertNotIn("\U0001F1EE\U0001F1F7", button.text)

    def test_english_picker_lists_latin_fonts(self):
        from app import subtitle_picker as picker
        subtitle_target.set_target("en")
        p = picker.Picker.__new__(picker.Picker)
        p.token = "tok"
        p.choice = {"theme": "default", "font": "montserrat"}
        labels = [b.text for row in p.keyboard().inline_keyboard for b in row]
        joined = " ".join(labels)
        for name in ("Montserrat", "Inter", "Roboto", "Poppins"):
            self.assertIn(name, joined)
        self.assertIn("🎤 کلمه کلمه", joined)
        self.assertNotIn("ساحل", joined)
        self.assertNotIn("Arabic", joined)

    def test_persian_picker_hides_latin_fonts(self):
        from app import subtitle_picker as picker
        p = picker.Picker.__new__(picker.Picker)
        p.token = "tok"
        p.choice = {"theme": "default", "font": "sahel"}
        joined = " ".join(b.text for row in p.keyboard().inline_keyboard for b in row)
        self.assertIn("ساحل", joined)
        self.assertNotIn("Montserrat", joined)

    def test_preferences_are_separate_and_default_to_montserrat(self):
        prefs.set(USER, {"theme": "karaoke", "font": "vazirmatn"})
        subtitle_target.set_target("en")
        self.assertEqual(prefs.get(USER), {"theme": "default", "font": "montserrat"})
        prefs.set(USER, {"theme": "cue", "font": "poppins"})
        self.assertEqual(prefs.get(USER)["font"], "poppins")
        subtitle_target.set_target("fa")
        self.assertEqual(prefs.get(USER), {"theme": "karaoke", "font": "vazirmatn"})

    def test_persian_speech_is_translated_even_if_detected_as_english(self):
        segs = [S.Segment(0, 1, "رضاشاه در تهران بود")]
        self.assertFalse(S._looks_english(segs, "en"))
        self.assertTrue(S._looks_english([S.Segment(0, 1, "Reza Shah was in Tehran")], "en"))

    def test_translation_uses_groq_then_keeps_line_count(self):
        segs = [S.Segment(0, 1.5, "شاهزاده رضا پهلوی"), S.Segment(1.5, 3, "در سال ۱۳۵۷")]
        with patch.object(S, "_groq_api_key", return_value="k"), \
             patch.object(S, "_groq_translate_batch_english", return_value=["Prince Reza Pahlavi", "in 1979"]) as groq:
            out, translated, provider = S.translate_segments_to_english(segs, "fa", Path(self.tmp.name))
        self.assertTrue(translated)
        self.assertEqual(provider, "groq")
        self.assertEqual([s.text for s in out], ["Prince Reza Pahlavi", "in 1979"])
        self.assertEqual(groq.call_count, 1)
        self.assertIn("Reza Pahlavi", S._EN_TRANSLATE_SYSTEM_PROMPT)

    def test_english_lines_are_not_wrapped_in_rtl_marks(self):
        subtitle_target.set_target("en")
        lay = S.SubtitleLayout(1280, 720, 40, 2, 1, 40, 500, "bottom")
        lay = S.styled_layout(lay, "default", "montserrat")
        self.assertEqual(S._directional("Hello, world!", lay), "Hello, world!")
        subtitle_target.set_target("fa")
        fa = S.styled_layout(S.SubtitleLayout(1280, 720, 40, 2, 1, 40, 500, "bottom"), "default", "sahel")
        self.assertTrue(S._directional("سلام دنیا", fa).startswith("\u202b"))

    def test_english_default_font_and_size_match_persian_rules(self):
        base = S.compute_subtitle_layout(1280, 720, [])
        self.assertEqual(base.anchor_y, int(round(720 * 0.74)))
        subtitle_target.set_target("en")
        prepared = {
            "video_path": Path("x.mp4"), "work_dir": Path(self.tmp.name),
            "out_w": 1280, "out_h": 720, "scale_filter": None, "bands": [],
            "fa_segments": [S.Segment(0, 1, "Hello")], "duration": 1,
            "pipeline_start": 0, "timings": {}, "stt_provider": "t",
            "trans_provider": "t", "was_translated": True,
        }
        captured = {}

        def fake_write(segments, path, w, h, layout=None):
            captured["font"] = layout.font
            captured["size"] = layout.font_size
            captured["anchor"] = layout.anchor_y
            path.write_text("", encoding="utf-8")

        with patch.object(S, "write_ass_file", side_effect=fake_write), \
             patch.object(S, "burn_subtitles"), \
             patch.object(S, "probe_media", return_value={"duration": 1, "width": 1280, "height": 720}):
            result = S.finish_video_subtitles(prepared, appearance={"theme": "default", "font": "sahel"})
        self.assertEqual(captured["font"], "montserrat")
        self.assertEqual(captured["size"], base.font_size)
        self.assertEqual(captured["anchor"], base.anchor_y)
        self.assertEqual(result["edit_data"]["appearance"]["target"], "en")

    def test_limits_are_shared_because_both_tools_use_subtitle_jobs(self):
        from app import subtitle_limits as limits
        self.assertEqual(limits.MAX_DURATION_SECONDS, 600)
        self.assertEqual(limits.DAILY_CAP, 6)
        self.assertNotIn("فارسی", limits.TOO_LONG)
        self.assertNotIn("فارسی", limits.DAILY_LIMIT)
        src = Path("app/handlers.py").read_text(encoding="utf-8")
        self.assertIn('subtitle_target.set_target(quality if media_type == "subtitle" else "fa")', src)
        self.assertIn('"en" if target == "en" else "fa"', src)


if __name__ == "__main__":
    unittest.main()
