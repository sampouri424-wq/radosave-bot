"""تست‌های جامع ابزار زیرنویس فارسی (دسترسی ادمین، رونویسی، ترجمه، ASS، بودجه مانیتور و هندلر)."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, jobstate, monitor
from app.keyboards import UI_CUSTOM_EMOJI, direct_subtitle_keyboard, media_type_keyboard
from app.subtitles import (
    Segment,
    SubtitleError,
    _compute_output_dims,
    _split_long_segments,
    _wrap_persian_lines,
    is_segments_persian,
    translate_segments_to_persian,
    write_ass_file,
)


class TestSubtitleConfigAndKeyboard(unittest.TestCase):
    def test_admin_only_default_and_toggle(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUBTITLES_ADMIN_ONLY", None)
            self.assertTrue(config.is_subtitles_admin_only())
            self.assertTrue(config.can_use_subtitles(config.ADMIN_CHAT_ID))
            self.assertFalse(config.can_use_subtitles(999999999))
            self.assertFalse(config.can_use_subtitles(None))

        with patch.dict(os.environ, {"SUBTITLES_ADMIN_ONLY": "false"}):
            self.assertFalse(config.is_subtitles_admin_only())
            self.assertTrue(config.can_use_subtitles(999999999))
            self.assertTrue(config.can_use_subtitles(config.ADMIN_CHAT_ID))

    def test_keyboard_visibility_and_custom_emoji(self):
        kb_hidden = media_type_keyboard("tok1", "fa", show_subtitle=False)
        cbs_hidden = [b.callback_data for row in kb_hidden.inline_keyboard for b in row]
        self.assertNotIn("type:subtitle:tok1", cbs_hidden)

        kb_shown = media_type_keyboard("tok1", "fa", show_subtitle=True)
        btns = [b for row in kb_shown.inline_keyboard for b in row]
        sub_btns = [b for b in btns if b.callback_data == "type:subtitle:tok1"]
        self.assertEqual(len(sub_btns), 1)
        self.assertEqual(sub_btns[0].icon_custom_emoji_id, UI_CUSTOM_EMOJI["subtitle"])
        self.assertEqual(sub_btns[0].icon_custom_emoji_id, "5886371069941523029")

        kb_direct = direct_subtitle_keyboard("tok2", "fa")
        cbs_direct = [b.callback_data for row in kb_direct.inline_keyboard for b in row]
        self.assertIn("sub:direct:tok2", cbs_direct)
        self.assertIn("sub:cancel:tok2", cbs_direct)


class TestSubtitleCore(unittest.TestCase):
    def test_persian_detection_skips_translation(self):
        segs = [Segment(0.0, 3.0, "درود بر شما، امروز درباره آزادی ایران صحبت می‌کنیم.")]
        self.assertTrue(is_segments_persian(segs, None))
        self.assertTrue(is_segments_persian([Segment(0.0, 2.0, "test")], "fa"))
        self.assertFalse(is_segments_persian([Segment(0.0, 2.0, "Hello world, this is English.")], "en"))

        with tempfile.TemporaryDirectory() as td:
            out, translated, prov = translate_segments_to_persian(segs, "fa", Path(td))
            self.assertFalse(translated)
            self.assertEqual(prov, "native-persian")
            self.assertEqual(out[0].text, segs[0].text)

    def test_translation_preserves_timing_and_fallback(self):
        segs = [
            Segment(1.0, 3.5, "Hello world."),
            Segment(4.0, 7.2, "This is a test."),
        ]
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"GROQ_API_KEY": "fake-key"}),                  patch("app.subtitles._groq_translate_batch", return_value=["درود دنیا.", "این یک آزمایش است."]):
                out, translated, prov = translate_segments_to_persian(segs, "en", Path(td))
                self.assertTrue(translated)
                self.assertEqual(prov, "groq-llm")
                self.assertEqual([(s.start, s.end, s.text) for s in out], [
                    (1.0, 3.5, "درود دنیا."),
                    (4.0, 7.2, "این یک آزمایش است."),
                ])

            # Fallback to Google Translate if Groq returns None
            with patch.dict(os.environ, {"GROQ_API_KEY": "fake-key"}),                  patch("app.subtitles._groq_translate_batch", return_value=None),                  patch("app.subtitles._google_translate_batch", return_value=["سلام دنیا.", "آزمایش."]):
                out, translated, prov = translate_segments_to_persian(segs, "en", Path(td))
                self.assertTrue(translated)
                self.assertEqual(prov, "google-translate")
                self.assertEqual(out[1].end, 7.2)

    def test_ass_generation_and_rtl(self):
        segs = [
            Segment(0.5, 4.2, "این یک زیرنویس آزمایشی فارسی با فونت وزیرمتن است که باید تمیز نمایش داده شود."),
        ]
        with tempfile.TemporaryDirectory() as td:
            ass_path = Path(td) / "out.ass"
            write_ass_file(segs, ass_path, 1280, 720)
            content = ass_path.read_text(encoding="utf-8")
            self.assertIn("Fontname", content)
            self.assertIn("Vazirmatn", content)
            self.assertIn("PlayResX: 1280", content)
            self.assertIn("\u200f", content)
            self.assertIn("Dialogue: 0,0:00:00.50,0:00:04.20", content)

        wrapped = _wrap_persian_lines("یک متن نسبتاً طولانی فارسی برای تست شکستن خط در دو سطر خوانا", max_line_chars=30)
        self.assertIn("\\N", wrapped)
        self.assertTrue(wrapped.startswith("\u200f"))

        long_seg = [Segment(0.0, 12.0, " ".join(["کلمه"] * 30))]
        split = _split_long_segments(long_seg, max_chars=40, max_dur=6.0)
        self.assertGreaterEqual(len(split), 3)
        self.assertAlmostEqual(split[0].start, 0.0, places=2)
        self.assertAlmostEqual(split[-1].end, 12.0, places=2)

    def test_output_dims_cap_720p(self):
        self.assertEqual(_compute_output_dims(1920, 1080), (1280, 720, "scale=1280:720"))
        self.assertEqual(_compute_output_dims(1080, 1920), (720, 1280, "scale=720:1280"))
        self.assertEqual(_compute_output_dims(640, 360), (640, 360, None))


class TestSubtitleMonitorAndWatchdog(unittest.TestCase):
    def test_watchdog_has_subtitling_stage(self):
        self.assertIn("subtitling", jobstate.STALL_LIMITS)
        self.assertGreaterEqual(jobstate.STALL_LIMITS["subtitling"], 15 * 60)

    def test_monitor_budget_scales_with_duration_and_classifies_errors(self):
        bot = MagicMock()
        m = monitor.RequestMonitor(bot, "https://example.com/v", "subtitle", "fa")
        b_default = m.budget()
        self.assertGreaterEqual(b_default, 300.0)
        m.set_duration(600.0)  # 10-minute video
        self.assertGreaterEqual(m.budget(), 3600.0)

        self.assertEqual(monitor.classify_failure(SubtitleError("no audio", reason="no_audio")), ("user", "subtitle_no_audio"))
        self.assertEqual(monitor.classify_failure(SubtitleError("no speech", reason="no_speech")), ("user", "subtitle_no_speech"))
        self.assertEqual(monitor.classify_failure(SubtitleError("stt down", reason="stt_failed")), ("error", "subtitle_stt_failed"))


class TestSubtitleHandlerPermissions(unittest.TestCase):
    def test_non_admin_rejected_on_subtitle_callback(self):
        from app import handlers

        token = handlers.link_store.put(url="https://www.youtube.com/watch?v=jNQXAC9IVRw", user_id=999999)
        query = MagicMock()
        query.data = f"type:subtitle:{token}"
        query.from_user = SimpleNamespace(id=999999, username="member", full_name="Member")
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.message = SimpleNamespace(chat_id=999999, message_id=10, delete=AsyncMock())

        update = SimpleNamespace(
            callback_query=query,
            effective_user=query.from_user,
            effective_chat=SimpleNamespace(id=999999, type="private"),
        )
        context = SimpleNamespace(bot=MagicMock(), user_data={})

        with patch.dict(os.environ, {"SUBTITLES_ADMIN_ONLY": "true"}):
            asyncio.run(handlers.handle_callback(update, context))

        query.answer.assert_called()
        args = query.answer.call_args
        self.assertTrue(args.kwargs.get("show_alert"))
        self.assertIn("ادمین", args.args[0])


if __name__ == "__main__":
    unittest.main()
