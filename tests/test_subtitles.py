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
from app.keyboards import UI_CUSTOM_EMOJI, platform_keyboard, subtitle_mode_keyboard, media_type_keyboard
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
        with patch.dict(os.environ, {"SUBTITLES_ADMIN_ONLY": "true"}):
            for lang in ("fa", "en"):
                fmt = [b.callback_data for row in media_type_keyboard("tok1", lang).inline_keyboard for b in row]
                self.assertFalse(any("sub" in (c or "") for c in fmt))
                for uid in (None, 999999999):
                    cbs = [b.callback_data for row in platform_keyboard(lang, uid).inline_keyboard for b in row]
                    self.assertNotIn("submode:open", cbs)
                rows = platform_keyboard(lang, config.ADMIN_CHAT_ID).inline_keyboard
                row = next(r for r in rows if any(b.callback_data == "submode:open" for b in r))
                self.assertEqual(row[0].callback_data, "submode:open")
                self.assertEqual(row[0].icon_custom_emoji_id, "5886371069941523029")
                self.assertIn("cover:open", [b.callback_data for b in row])
                back = [b.callback_data for r in subtitle_mode_keyboard(lang).inline_keyboard for b in r]
                self.assertIn("submode:back", back)
        with patch.dict(os.environ, {"SUBTITLES_ADMIN_ONLY": "false"}):
            cbs = [b.callback_data for r in platform_keyboard("fa", 999999999).inline_keyboard for b in r]
            self.assertIn("submode:open", cbs)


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
        query.data = "submode:open"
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


class TestSubtitleMode(unittest.TestCase):
    def setUp(self):
        from app import handlers, support, security
        self.h, self.support, self.security = handlers, support, security
        self.uid = config.ADMIN_CHAT_ID
        self.context = SimpleNamespace(bot=MagicMock(), user_data={})
        self.gate = AsyncMock()
        self.patches = [
            patch.dict(os.environ, {"SUBTITLES_ADMIN_ONLY": "true"}),
            patch.object(handlers, "_gate_or_download", self.gate),
            patch.object(handlers.prefetch_manager, "cancel_user", MagicMock()),
            patch.object(handlers, "_schedule_prefetch", MagicMock()),
            patch.object(handlers, "get_user_lang", lambda uid: "fa"),
            patch.object(support, "maybe_bind_archive_from_forward", AsyncMock(return_value=False), create=True),
            patch.object(handlers, "maybe_bind_archive_from_forward", AsyncMock(return_value=False)),
        ]
        for x in self.patches:
            x.start()
        self.h._subtitle_mode_users.clear()

    def tearDown(self):
        self.h._subtitle_mode_users.clear()
        for x in reversed(self.patches):
            x.stop()

    def msg(self, text=None, video=None, document=None, uid=None):
        uid = self.uid if uid is None else uid
        status = SimpleNamespace(chat_id=uid, message_id=99, edit_text=AsyncMock())
        m = SimpleNamespace(
            text=text, caption=None, video=video, video_note=None, animation=None, document=document,
            message_id=10, chat_id=uid, chat=SimpleNamespace(id=uid, type="private"),
            reply_to_message=None, reply_text=AsyncMock(return_value=status), delete=AsyncMock(),
        )
        return SimpleNamespace(
            effective_message=m, message=m, callback_query=None, channel_post=None, edited_channel_post=None,
            effective_user=SimpleNamespace(id=uid, username="u", full_name="U", is_bot=False),
            effective_chat=SimpleNamespace(id=uid, type="private"), my_chat_member=None,
        )

    def cb(self, data, uid=None):
        u = self.msg(uid=uid)
        q = SimpleNamespace(data=data, from_user=u.effective_user, answer=AsyncMock(),
                            edit_message_text=AsyncMock(), message=u.message)
        u.callback_query = q
        asyncio.run(self.h.handle_callback(u, self.context))
        return q

    def test_next_link_is_subtitled_then_normal(self):
        main = self.cb("menu:platforms")
        cbs = [b.callback_data for row in main.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("submode:open", cbs)

        q = self.cb("submode:open")
        prompt = q.edit_message_text.call_args.args[0]
        self.assertIn("لینک ویدیو", prompt)
        self.assertIn("Send a video link", prompt)
        self.assertTrue(self.h.in_subtitle_mode(self.uid))

        url = "https://www.pinterest.com/pin/123456789/"
        asyncio.run(self.h.handle_link_message(self.msg(text=url), self.context))
        self.gate.assert_awaited_once()
        self.assertEqual(self.gate.call_args.args[-3:], (url, "subtitle", "fa"))
        self.assertFalse(self.h.in_subtitle_mode(self.uid))

        self.gate.reset_mock()
        nxt = self.msg(text="https://youtu.be/jNQXAC9IVRw")
        with patch("app.downloader.preload_youtube_qualities", MagicMock(), create=True):
            asyncio.run(self.h.handle_link_message(nxt, self.context))
        self.gate.assert_not_awaited()
        kb = nxt.message.reply_text.call_args.kwargs["reply_markup"]
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertTrue(any(c.startswith("type:video:") for c in cbs))
        self.assertFalse(any("sub" in c for c in cbs))

    def test_direct_video_and_document(self):
        video = SimpleNamespace(file_id="VID123", file_size=1000)
        outside = self.msg(video=video)
        asyncio.run(self.support.route_media_message(outside, self.context))
        outside.message.reply_text.assert_not_awaited()
        self.gate.assert_not_awaited()

        self.cb("submode:open")
        u = self.msg(video=video)
        asyncio.run(self.security.private_only_gate(u, self.context))
        asyncio.run(self.security.abuse_gate(u, self.context))
        asyncio.run(self.support.route_media_message(u, self.context))
        self.assertEqual(self.gate.call_args.args[-3:], ("tgvideo:VID123", "subtitle", "fa"))
        self.assertFalse(self.h.in_subtitle_mode(self.uid))

        self.gate.reset_mock()
        self.cb("submode:open")
        doc = SimpleNamespace(file_id="DOC123", file_size=1000, mime_type="video/mp4", file_name="a.mp4")
        asyncio.run(self.support.route_document_message(self.msg(document=doc), self.context))
        self.assertEqual(self.gate.call_args.args[-3:], ("tgvideo:DOC123", "subtitle", "fa"))
        self.assertFalse(self.h.in_subtitle_mode(self.uid))

    def test_back_cancel_and_invalid_input(self):
        for action in ("submode:back", "submode:cancel"):
            self.cb("submode:open")
            bad = self.msg(text="hello")
            asyncio.run(self.h.handle_link_message(bad, self.context))
            self.assertTrue(self.h.in_subtitle_mode(self.uid))
            q = self.cb(action)
            self.assertFalse(self.h.in_subtitle_mode(self.uid))
            cbs = [b.callback_data for row in q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
            self.assertIn("plat:pinterest", cbs)

        self.cb("submode:open")
        asyncio.run(self.h.start_command(self.msg(text="/start"), self.context))
        self.assertFalse(self.h.in_subtitle_mode(self.uid))

    def test_old_per_link_button_and_non_admin(self):
        token = self.h.link_store.put(url="https://youtu.be/jNQXAC9IVRw", user_id=self.uid)
        self.cb(f"type:subtitle:{token}")
        self.gate.assert_not_awaited()
        self.cb("submode:open", uid=999999)
        self.assertFalse(self.h.in_subtitle_mode(999999))
        q = self.msg().message
        q.edit_text = AsyncMock()
        asyncio.run(self.h._process_download(
            self.h._MessageQuery(q, SimpleNamespace(id=999999)), self.context,
            "https://youtu.be/jNQXAC9IVRw", "subtitle", "fa", "fa"))
        q.edit_text.assert_awaited()
        self.assertIn("ادمین", q.edit_text.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
