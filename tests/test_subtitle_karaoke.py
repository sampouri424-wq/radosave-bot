import asyncio
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import resume, subtitle_edits as e, subtitle_fonts as fonts
from app import subtitle_karaoke as k, subtitle_prefs as prefs, subtitles as S
from app.security import valid_callback_data
import test_subtitle_picker as picker_tests

BS = chr(92)
LABEL = "🎤 کلمه‌به‌کلمه (زرد)"


def seconds(t):
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class TestKaraoke(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.base = S.compute_subtitle_layout(720, 1280)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, segments, style="karaoke", font="sahel"):
        path = self.root / (style + ".ass")
        lay = S.styled_layout(self.base, style, font)
        S.write_ass_file(segments, path, 720, 1280, layout=lay)
        return path.read_text(encoding="utf-8")

    def events(self, content):
        return [line.split(",", 9) for line in content.splitlines() if line.startswith("Dialogue:")]

    def groq(self, language, payload_override=None):
        audio = self.root / "audio.mp3"
        audio.write_bytes(b"audio")
        text = "درود به ایران" if language == "Persian" else "Hello to Iran"
        payload = {
            "language": language,
            "segments": [{"start": 0.0, "end": 3.0, "text": text}],
            "words": [
                {"word": w, "start": st, "end": en}
                for w, st, en in zip(text.split(), [0.0, 0.9, 1.6], [0.9, 1.6, 3.0])
            ],
        }
        requests = []

        def open_url(req, timeout=None):
            requests.append(req.data)
            return Response(json.dumps(payload_override or payload, ensure_ascii=False).encode())

        return audio, requests, open_url

    def test_proportional_timing_with_small_lead(self):
        words = ["به", "ایران", "آزادگان"]
        times = k.timings_for(S.Segment(1, 5, " ".join(words)))
        total = sum(len(w) for w in words)
        self.assertEqual(times[0], 1)
        self.assertAlmostEqual(times[1], 1 + 4 * 2 / total - k.LEAD_SECONDS)
        self.assertAlmostEqual(times[2], 1 + 4 * 7 / total - k.LEAD_SECONDS)
        self.assertTrue(0 < k.LEAD_SECONDS <= .15)

    def test_events_keep_default_style_and_highlight_one_word(self):
        segs = [S.Segment(0, 4, "مردم ایران برای آزادی و ساختن آینده‌ای بهتر کنار هم ایستاده‌اند")]
        for font in ("sahel", "vazirmatn", "estedad", "lalezar", "naskh"):
            default = self.write(segs, "default", font)
            karaoke = self.write(segs, "karaoke", font)
            ds = next(l for l in default.splitlines() if l.startswith("Style:"))
            ks = next(l for l in karaoke.splitlines() if l.startswith("Style:"))
            self.assertEqual(ds.split(",")[:-1], ks.split(",")[:-1])
            # Unicode/bidi processing across separate runs in libass.
            self.assertTrue(ks.endswith(",-1"))
            events = self.events(karaoke)
            words = segs[0].text.split()
            self.assertEqual(len(events), len(words))
            base_event = self.events(default)[0][9]
            self.assertNotIn(k.YELLOW, default)
            for i, ev in enumerate(events):
                text = ev[9]
                highlighted = re.findall("1c" + re.escape(k.YELLOW) + r"\}(.*?)" + r"\{", text)
                self.assertEqual(highlighted, [words[i]])
                plain = re.sub(r"\{[^}]*\}", "", text)
                self.assertEqual(plain, re.sub(r"\{[^}]*\}", "", base_event))
                self.assertEqual(text.split("}")[0], base_event.split("}")[0])
                self.assertLessEqual(text.count(BS + "N") + 1, 2)
                if i:
                    self.assertEqual(events[i - 1][2], ev[1])

    def test_long_segments_split_into_two_line_cues(self):
        text = " ".join(["مردم", "ایران", "برای", "آزادی", "کنار", "هم", "ایستاده‌اند"] * 5)
        seg = S.Segment(0, 20, text)
        content = self.write([seg])
        highlighted = []
        prev = None
        for ev in self.events(content):
            self.assertLessEqual(ev[9].count(BS + "N") + 1, 2)
            self.assertLess(seconds(ev[1]), seconds(ev[2]))
            if prev is not None:
                self.assertEqual(prev, ev[1])
            prev = ev[2]
            highlighted += re.findall("1c" + re.escape(k.YELLOW) + r"\}(.*?)" + r"\{", ev[9])
        self.assertEqual(highlighted, text.split())
        self.assertEqual(prev, "0:00:20.00")
        expected = k.proportional(0, 20, text.split())
        self.assertEqual([ev[1] for ev in self.events(content)], [S._fmt_ass_time(t) for t in expected])

    def test_native_persian_uses_groq_word_timestamps(self):
        audio, requests, opener = self.groq("Persian")
        with patch.object(S.urllib.request, "urlopen", side_effect=opener):
            segs, lang, = S._transcribe_with_groq(audio, 3, self.root, "key")
        body = requests[0].decode()
        self.assertEqual(re.findall(r'name="timestamp_granularities\[\]"\r\n\r\n(\w+)', body), ["segment", "word"])
        translated, was_translated, _ = S.translate_segments_to_persian(segs, lang, self.root)
        self.assertFalse(was_translated)
        events = self.events(self.write(translated))
        self.assertEqual([ev[1] for ev in events], ["0:00:00.00", "0:00:00.90", "0:00:01.60"])
        self.assertEqual(events[-1][2], "0:00:03.00")

    def test_chunk_offsets_and_resume(self):
        audio, requests, opener = self.groq("Persian")
        with patch.object(S.urllib.request, "urlopen", side_effect=opener), \
             patch.object(S, "GROQ_CHUNK_SECONDS", 3.0), \
             patch.object(S, "_slice_audio", create=True, return_value=None):
            # Each chunk reads the same mocked audio file.
            with patch.object(Path, "read_bytes", return_value=b"audio"), \
                 patch.object(S, "_groq_transcribe_chunk", wraps=S._groq_transcribe_chunk):
                segs, _ = S._transcribe_with_groq(audio, 6, self.root, "key")
        self.assertEqual([t for _, t in segs[1].words], [3.0, 3.9, 4.6])
        restored = resume.restore_prepared(json.loads(json.dumps(
            resume.dump_prepared({"fa_segments": segs, "out_w": 720, "out_h": 1280}))), None, self.root)
        self.assertEqual(restored["fa_segments"], segs)
        old = resume.dump_prepared({"fa_segments": [], "out_w": 720, "out_h": 1280})
        old["fa_segments"] = [[0, 1, "ایران"]]
        self.assertIsNone(resume.restore_prepared(old, None, self.root)["fa_segments"][0].words)

    def test_translated_text_does_not_use_english_word_times(self):
        audio, _, opener = self.groq("English")
        with patch.object(S.urllib.request, "urlopen", side_effect=opener):
            segs, lang = S._groq_transcribe_chunk(audio, "key")
        self.assertIsNone(segs[0].words)
        with patch.object(S, "_groq_api_key", return_value=None), \
             patch.object(S, "_google_translate_batch", return_value=["درود به ایران"]):
            translated, was_translated, _ = S.translate_segments_to_persian(segs, lang, self.root)
        self.assertTrue(was_translated)
        self.assertIsNone(translated[0].words)
        self.assertEqual(k.timings_for(translated[0]), k.proportional(0, 3, ["درود", "به", "ایران"]))

    def test_missing_and_mismatched_word_timestamps(self):
        seg = S.Segment(0, 4, "درود به مردم ایران")
        k.attach_groq_words([seg], [
            {"word": "درود", "start": 0, "end": .5},
            {"word": "مردم", "start": 2, "end": 2.8},
            {"word": "ایران", "start": 3, "end": 4},
        ])
        self.assertEqual(k.timings_for(seg), [0, 1, 2, 3])
        fallback = S.Segment(0, 2, "درود ایران")
        k.attach_groq_words([fallback], None)
        self.assertIsNone(fallback.words)
        self.assertEqual(len(self.events(self.write([fallback]))), 2)

    def test_native_timing_survives_multiple_cues_and_edits_fall_back(self):
        words = ("مردم ایران برای آزادی کنار هم ایستاده‌اند و آینده کشور خود را می‌سازند").split()
        starts = [i * .3 + (1 if i > 5 else 0) for i in range(len(words))]
        seg = S.Segment(0, 9, " ".join(words))
        k.attach_groq_words([seg], [{"word": w, "start": t, "end": t + .2} for w, t in zip(words, starts)])
        events = self.events(self.write([seg]))
        self.assertEqual([e_[1] for e_ in events], [S._fmt_ass_time(t) for t in starts])

        rec = {"style": {"font_scale": 1, "offset_y": 0, "halo": False, "theme": "default", "font": "sahel"},
               "data": {"segments": [seg]}, "base_layout": self.base}
        style, changed = e.apply(rec, {"theme": "karaoke"})
        self.assertEqual(style["theme"], "karaoke")
        self.assertEqual(changed[0].words, seg.words)
        _, edited = e.apply(rec, {"lines": [{"line": 1, "text": "متن تازه زیرنویس"}]})
        self.assertEqual(k.timings_for(edited[0]), k.proportional(0, 9, "متن تازه زیرنویس".split()))
        self.assertEqual(e.fallback("کلمه‌به‌کلمه (زرد)", [seg]), {"theme": "karaoke"})


class TestKaraokeMenus(unittest.TestCase):
    def setUp(self):
        self.fixture = picker_tests.TestInitialSubtitlePicker("test_direct_video")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def test_picker_and_post_delivery_menu(self):
        f = self.fixture

        async def run():
            f_h = picker_tests.h
            f_h.download_semaphore = asyncio.Semaphore(3)
            task = asyncio.create_task(f_h._process_download(
                f.query, f.context, "tgvideo:KARAOKE", "subtitle", "best", "fa"))
            await f.until(lambda: bool(picker_tests.picker._active), task)
            p = next(iter(picker_tests.picker._active.values()))
            await p.sender
            buttons = [b for row in p.keyboard().inline_keyboard for b in row]
            button = next(b for b in buttons if b.text == LABEL)
            self.assertTrue(valid_callback_data(button.callback_data))
            await f.click(p, "s_karaoke")
            self.assertFalse(p.event.is_set())
            self.assertEqual(p.choice["theme"], "karaoke")
            self.assertIn("✅ " + LABEL, [b.text for row in p.keyboard().inline_keyboard for b in row])
            await f.click(p, "f_sahel")
            await asyncio.wait_for(task, 10)
            self.assertIn(k.YELLOW, f.burned[-1])
            self.assertEqual(prefs.get(picker_tests.ADMIN), {"font": "sahel", "theme": "karaoke"})

            rec = e.get(picker_tests.ADMIN)
            rec["style"]["theme"] = "default"
            await e.show_menu(f.context, picker_tests.ADMIN, rec, "style")
            markup = f.bot.send_message.call_args.kwargs["reply_markup"]
            choice = next(b for row in markup.inline_keyboard for b in row if b.text == LABEL)
            self.assertTrue(valid_callback_data(choice.callback_data))
            q = SimpleNamespace(data=choice.callback_data, answer=AsyncMock(),
                                message=SimpleNamespace(chat_id=picker_tests.ADMIN, message_id=99),
                                from_user=SimpleNamespace(id=picker_tests.ADMIN))
            with patch.object(e, "rerender", new=AsyncMock()) as rerender:
                await e.handle_callback(SimpleNamespace(callback_query=q), f.context, picker_tests.ADMIN, "fa")
                rerender.assert_awaited_once()
                self.assertEqual(rerender.call_args.args[3], {"theme": "karaoke"})

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
