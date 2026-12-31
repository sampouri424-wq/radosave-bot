import asyncio
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, handlers as h, subtitle_edits as e, subtitle_fonts as fonts
from app import subtitle_prefs as prefs, subtitles as S

ADMIN = config.ADMIN_CHAT_ID


class TestSubtitleEdits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_prefs = prefs._data
        prefs._data = None
        self.patches = [
            patch.dict(os.environ, {"DATA_DIR": str(self.root), "SUBTITLES_ADMIN_ONLY": "true"}),
            patch.object(h, "is_authorized", return_value=True),
            patch.object(h, "_schedule_auto_delete"),
            patch.object(h, "_request_auto_delete_remote_sync"),
            patch.object(S, "_groq_api_key", return_value=""),
        ]
        for p in self.patches:
            p.start()
        self.source = self.root / "source.mp4"
        if shutil.which("ffmpeg"):
            subprocess.run([
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "color=c=gray:s=360x640:d=1:r=10", "-c:v", "libx264",
                "-pix_fmt", "yuv420p", str(self.source)], check=True)
        self.band = S.TextBand(.72, .78, .1, .9, 1.0, [(0, 1)])
        self.data = dict(segments=[S.Segment(0, .5, "درود به ایران"), S.Segment(.5, 1, "این یک آزمایش است")],
                         bands=[self.band], duration=1, width=360, height=640, scale_filter=None)
        self.rec = e.save(ADMIN, self.source, self.data, "https://example.com/video")
        ids = itertools.count(1)

        async def sent(**kwargs):
            return SimpleNamespace(message_id=next(ids), edit_text=AsyncMock(), delete=AsyncMock())

        self.bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=sent), send_photo=AsyncMock(side_effect=sent),
            send_video=AsyncMock(side_effect=sent), delete_message=AsyncMock())
        self.context = SimpleNamespace(bot=self.bot)

    def tearDown(self):
        e.clear(ADMIN)
        e.clear(12345)
        prefs._data = self.old_prefs
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def click(self, action, user=ADMIN, token=None):
        msg = SimpleNamespace(chat_id=user, message_id=999, delete=AsyncMock(), edit_text=AsyncMock())
        q = SimpleNamespace(data=f"subedit:{action}:{token or self.rec['token']}", message=msg, answer=AsyncMock())
        asyncio.run(e.handle_callback(SimpleNamespace(callback_query=q), self.context, user, "fa"))
        return q

    def test_cache_expiry_and_replacement(self):
        first = self.rec
        self.assertTrue(first["source"].is_file())
        self.source.unlink()
        self.assertTrue(first["source"].is_file())
        self.assertIsNone(e.get(12345, first["token"]))
        self.assertIsNone(e.get(ADMIN, "wrong"))
        first["expires"] = time.time() - 1
        self.assertIsNone(e.get(ADMIN))
        self.assertFalse(first["dir"].exists())

        self.source.write_bytes(b"video")
        a = e.save(ADMIN, self.source, self.data)
        b = e.save(ADMIN, self.source, self.data)
        self.assertFalse(a["dir"].exists())
        self.assertTrue(b["dir"].exists())
        b["busy"] = True
        e.clear(ADMIN)
        self.assertTrue(b["dir"].exists())
        b["busy"] = False
        e._dispose(b)
        self.assertFalse(b["dir"].exists())

    def test_quick_buttons_and_permissions(self):
        rendered = []

        def fake(rec, work, style, segments, progress=None):
            rendered.append((dict(style), [s.text for s in segments]))
            out = work / "out.mp4"
            shutil.copy2(rec["source"], out)
            return out

        with patch.object(e, "render", side_effect=fake):
            self.click("bigger", user=12345)
            self.click("bigger", token="invalid")
            self.assertEqual(rendered, [])
            for action in ("bigger", "up", "down", "down", "halo"):
                self.click(action)
        self.assertAlmostEqual(self.rec["style"]["font_scale"], 1.05)
        self.assertAlmostEqual(self.rec["style"]["offset_y"], .03, delta=1 / 640)
        self.assertFalse(self.rec["style"]["halo"])
        self.assertEqual(self.bot.send_video.await_count, 5)
        self.assertNotIn(ADMIN, h._active_user_downloads)

    def test_failed_render_preserves_previous_state(self):
        with patch.object(e, "render", side_effect=RuntimeError("fail")), self.assertLogs(e.logger, "ERROR"):
            self.click("theme_cue")
        self.assertEqual(self.rec["style"]["theme"], "default")
        self.assertEqual(prefs.get(ADMIN)["theme"], "default")
        self.assertFalse(self.rec["busy"])

    def test_text_editing(self):
        msg = SimpleNamespace(text='خط دوم رو بنویس "متن جدید"', chat_id=ADMIN, reply_text=AsyncMock())
        e._waiting[ADMIN] = self.rec["token"]

        def fake(rec, work, style, segments, progress=None):
            out = work / "out.mp4"
            shutil.copy2(rec["source"], out)
            return out

        with patch.object(e, "render", side_effect=fake):
            self.assertTrue(asyncio.run(e.handle_message(SimpleNamespace(effective_message=msg), self.context, ADMIN, None)))
        self.assertEqual(self.rec["data"]["segments"][1].text, "متن جدید")
        ch = e.fallback("متن بزرگ‌تر، بیار بالاتر، هاله رو بردار", self.data["segments"])
        self.assertEqual(ch, {"font_scale": 1.05, "offset_y": -.03, "halo": False})
        style, segs = e.apply(self.rec, {"lines": [{"match": "ایران", "text": "آزادی"}]})
        self.assertEqual(segs[0].text, "درود به آزادی")
        with self.assertRaises(e.EditError):
            e.apply(self.rec, {"lines": [{"line": 9, "text": "x"}]})
        st, _ = e.apply(self.rec, {"font_scale": 4})
        self.assertEqual(st["font_scale"], 2)
        self.assertEqual(e.sanitize({"font_scale": float("nan"), "theme": "bad", "font": ["x"]}), {})

    def test_groq_model_fallback(self):
        calls = []

        def chat(model, *args, **kwargs):
            calls.append(model)
            if model == "one":
                raise RuntimeError("unavailable")
            return '{"theme":"cue","font":"sahel","lines":[{"line":1,"text":"متن تازه"}]}'

        with patch.object(S, "_groq_api_key", return_value="key"),              patch.object(S, "groq_translation_model_order", return_value=["one", "two"]),              patch.object(S, "_groq_chat", side_effect=chat):
            changes, provider = e.parse("تغییر", self.data["segments"])
        self.assertEqual(calls, ["one", "two"])
        self.assertEqual(provider, "groq:two")
        self.assertEqual(changes["theme"], "cue")
        self.assertEqual(changes["font"], "sahel")
        with patch.object(S, "_groq_api_key", return_value="key"),              patch.object(S, "groq_translation_model_order", return_value=["one"]),              patch.object(S, "_groq_chat", side_effect=RuntimeError("down")):
            changes, provider = e.parse("هاله رو بردار", self.data["segments"])
        self.assertEqual((changes, provider), ({"halo": False}, "rules"))

    def test_styles_and_fonts(self):
        base = S.compute_subtitle_layout(720, 1280)
        segs = [S.Segment(0, 5, "همین رژیم برای جریمه زنان بدحجاب و توقیف خودروهای آنها دوربین‌هایی نصب کرد.")]
        ass = self.root / "a.ass"
        for style in fonts.STYLES:
            for font in fonts.FONTS:
                path, name, _ = fonts.resolve(font, style)
                self.assertTrue(path.is_file(), path)
                lay = S.styled_layout(base, style, font)
                S.write_ass_file(segs, ass, 720, 1280, layout=lay)
                text = ass.read_text(encoding="utf-8")
                self.assertIn(f"Style: Default,{name},", text)
                self.assertEqual(chr(92) + "p1}" in text, style in ("cue", "cue_dark"))
        self.assertEqual(fonts.resolve("vazirmatn", "cue")[1], "Vazirmatn Medium")
        self.assertAlmostEqual(base.font_size, 1.10 * max(1280 * .04515, 720 * 89.32 / 1080), places=1)
        long = [S.Segment(0, 9, " ".join(["این یک جمله برای آزمایش پهنای زیرنویس فارسی است"] * 8))]
        for font in fonts.FONTS:
            S.write_ass_file(long, ass, 720, 1280, layout=S.styled_layout(base, "cue", font))

    def test_style_font_menus_real_render_and_persistence(self):
        self.click("style")
        markup = self.bot.send_message.call_args.kwargs["reply_markup"]
        buttons = [b for row in markup.inline_keyboard for b in row]
        self.assertTrue(any("theme_cue:" in b.callback_data for b in buttons))
        self.click("theme_cue")
        self.assertEqual(self.rec["style"]["theme"], "cue")
        self.assertEqual(self.bot.send_video.await_count, 1)

        self.click("font")
        self.assertEqual(self.bot.send_photo.await_count, 1)
        markup = self.bot.send_photo.call_args.kwargs["reply_markup"]
        for row in list(markup.inline_keyboard) + list(e.keyboard(self.rec).inline_keyboard):
            for b in row:
                self.assertRegex(b.callback_data, "^[A-Za-z0-9_:-]{1,64}$")
        self.click("font_lalezar")
        self.assertEqual(self.rec["style"]["font"], "lalezar")
        self.assertEqual(self.bot.send_video.await_count, 2)

        prefs._data = None
        self.assertEqual(prefs.get(ADMIN), {"theme": "cue", "font": "lalezar"})
        self.assertEqual(prefs.get(12345), {"theme": "default", "font": "sahel"})
        archived = h._build_auto_delete_state_text([])
        e.clear(ADMIN)
        prefs._data = {}
        prefs.note_pinned_text(archived)
        self.assertEqual(prefs.get(ADMIN), {"theme": "cue", "font": "lalezar"})
        self.assertEqual(h._parse_auto_delete_state_text(archived), [])
        data = dict(self.data, appearance=prefs.get(ADMIN))
        nxt = e.save(ADMIN, self.source, data)
        self.assertEqual(nxt["style"]["theme"], "cue")
        self.assertEqual(nxt["style"]["font"], "lalezar")

    def test_halo_toggle_uses_cached_video(self):
        work = self.root / "work"
        work.mkdir()
        with patch.object(S, "burn_subtitles") as burn:
            style = dict(self.rec["style"], halo=False)
            e.render(self.rec, work, style, self.data["segments"])
            self.assertEqual(burn.call_args.args[0], self.rec["source"])
            self.assertEqual(burn.call_args.kwargs["hide_bands"], [])
            style["halo"] = True
            e.render(self.rec, work, style, self.data["segments"])
            self.assertEqual(burn.call_args.kwargs["hide_bands"], [self.band])


    def test_initial_processing_applies_appearance(self):
        work = self.root / "initial"
        work.mkdir()
        captured = {}

        def burn(video, ass, out, *args, **kwargs):
            captured["ass"] = Path(ass).read_text(encoding="utf-8")
            shutil.copy2(video, out)

        with patch.object(S, "extract_audio_mp3", return_value=1),              patch.object(S, "detect_text_bands", return_value=[]),              patch.object(S, "transcribe_audio", return_value=(self.data["segments"], "fa", "test")),              patch.object(S, "translate_segments_to_persian", return_value=(self.data["segments"], False, "test")),              patch.object(S, "burn_subtitles", side_effect=burn):
            result = S.process_video_subtitles(self.source, work, appearance={"theme": "cue", "font": "estedad", "target": "fa"})
        self.assertEqual(result["edit_data"]["appearance"], {"theme": "cue", "font": "estedad", "target": "fa"})
        self.assertIn("Estedad Medium", captured["ass"])

    def test_sahel_default_and_one_time_owner_migration(self):
        import json
        self.assertEqual(next(iter(fonts.FONTS)), "sahel")
        self.assertEqual(fonts.resolve(S.compute_subtitle_layout(720, 1280).font, "default"),
                         (fonts.DIR / "Sahel-Bold.ttf", "Sahel", -1))
        self.assertEqual(prefs.get(2066398246), {"theme": "default", "font": "sahel"})

        def restore(values):
            prefs._data = {}
            blob = json.dumps(values, separators=(",", ":")).encode()
            import base64, zlib
            encoded = base64.b64encode(zlib.compress(blob)).decode()
            prefs.note_pinned_text("state" + chr(10) + json.dumps([{"sp": encoded}]))

        restore({
            "2066398246": ["cue", "vazirmatn", 1],
            "12345": ["default", "vazirmatn", 1],
            "12346": ["default", "estedad", 1],
        })
        self.assertEqual(prefs.get(2066398246), {"theme": "cue", "font": "sahel"})
        self.assertEqual(prefs.get(12345)["font"], "vazirmatn")
        self.assertEqual(prefs.get(12346)["font"], "estedad")

        restore({"2066398246": ["default", "lalezar", 1]})
        self.assertEqual(prefs.get(2066398246)["font"], "lalezar")

        prefs.set(2066398246, {"theme": "default", "font": "vazirmatn"})
        archived = h._build_auto_delete_state_text([])
        prefs._data = None
        self.assertEqual(prefs.get(2066398246)["font"], "vazirmatn")
        prefs._data = {}
        prefs.note_pinned_text(archived)
        self.assertEqual(prefs.get(2066398246)["font"], "vazirmatn")
        prefs.restore({"2066398246": {"theme": "default", "font": "vazirmatn", "ts": 1}})
        self.assertEqual(prefs.get(2066398246)["font"], "vazirmatn")

        prefs._path().write_text(json.dumps({"2066398246": {"theme": "cue_dark", "ts": 1}}))
        prefs._data = None
        self.assertEqual(prefs.get(2066398246), {"theme": "cue_dark", "font": "sahel"})

    def test_prepare_before_selecting_font(self):
        work = self.root / "prepare"
        work.mkdir()
        captured = {}

        def burn(video, ass, out, *args, **kwargs):
            captured["ass"] = Path(ass).read_text(encoding="utf-8")
            shutil.copy2(video, out)

        with patch.object(S, "extract_audio_mp3", return_value=1),              patch.object(S, "detect_text_bands", return_value=[]),              patch.object(S, "transcribe_audio", return_value=(self.data["segments"], "fa", "test")) as transcribe,              patch.object(S, "translate_segments_to_persian", return_value=(self.data["segments"], False, "test")),              patch.object(S, "burn_subtitles", side_effect=burn) as burner:
            result = S.process_video_subtitles(self.source, work, prepare_only=True)
            burner.assert_not_called()
            final = S.finish_video_subtitles(result["prepared"], appearance={"theme": "default", "font": "sahel", "target": "fa"})
            self.assertEqual(transcribe.call_count, 1)
        self.assertIn("Style: Default,Sahel,", captured["ass"])
        self.assertEqual(final["edit_data"]["appearance"], {"theme": "default", "font": "sahel", "target": "fa"})

if __name__ == "__main__":
    unittest.main()
