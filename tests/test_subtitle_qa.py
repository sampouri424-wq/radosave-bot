import asyncio
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import config, jobstate, resume, subtitle_cancel, subtitle_covers as C
from app import subtitle_edits as E, subtitle_fonts as F, subtitle_picker as P
from app import subtitles as S

BS = chr(92)


def run(cmd):
    return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def events(path):
    return [l.split(",", 9) for l in Path(path).read_text(encoding="utf-8").splitlines()
            if l.startswith("Dialogue:")]


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def transcribe(self, payload):
        audio = self.root / "a.mp3"
        audio.write_bytes(b"audio")
        with patch.object(S.urllib.request, "urlopen",
                          side_effect=lambda *a, **k: io.BytesIO(json.dumps(payload).encode())):
            return S._groq_transcribe_chunk(audio, "key")


class TranslationQA(Temp):
    def test_numbers_survive_normalization(self):
        self.assertEqual(S.normalize_persian_text("قیمت 1,000 دلار و ۱۲,۵۰۰ تومان است, بله."),
                         "قیمت 1٬000 دلار و ۱۲٬۵۰۰ تومان است، بله.")
        self.assertEqual(S.normalize_persian_text("در سال 2026 ، مردم آمدند ?"),
                         "در سال 2026، مردم آمدند؟")
        self.assertEqual(S.normalize_persian_text("1,2,3"), "1، 2، 3")
        self.assertEqual(S.normalize_persian_text("https://example.com"), "https://example.com")

    def test_wrapped_translation_is_preserved(self):
        self.assertEqual(S._parse_numbered_lines("[1] جمله اول\nادامه جمله اول\n[2] جمله دوم", 2),
                         ["جمله اول ادامه جمله اول", "جمله دوم"])
        self.assertEqual(S._parse_numbered_lines("[۱] اول\n[۲] دوم", 2), ["اول", "دوم"])

    def test_missing_merged_or_extra_translations_are_rejected(self):
        for text in ["[1] فقط یک خط", "[1] اول\n[2] دوم\n[3] اضافه",
                     "[1] اول\n[2]", "[1] اول\n[1] متفاوت\n[2] دوم"]:
            with self.subTest(text=text):
                self.assertIsNone(S._parse_numbered_lines(text, 2))

    def test_other_languages_with_arabic_script_are_translated(self):
        cases = [("Arabic", "هذا هو الطريق إلى المدينة"), ("Urdu", "یہ ایک بہت اچھی کتاب ہے")]
        for lang, text in cases:
            with patch.object(S, "_groq_api_key", return_value=""), \
                 patch.object(S, "_google_translate_batch", return_value=["این ترجمه فارسی است"]) as tr:
                out, changed, _ = S.translate_segments_to_persian([S.Segment(0, 2, text)], lang, self.root)
                self.assertTrue(changed)
                self.assertEqual(out[0].text, "این ترجمه فارسی است")
                tr.assert_called_once()

    def test_native_persian_skips_translation(self):
        seg = S.Segment(1, 3, "مردم برای آزادی به خیابان آمدند", words=None)
        with patch.object(S, "_google_translate_batch") as g, patch.object(S, "_groq_translate_batch") as q:
            for lang in ("Persian", "fa", None):
                out, changed, provider = S.translate_segments_to_persian([seg], lang, self.root)
                self.assertEqual(out, [seg])
                self.assertFalse(changed)
                self.assertEqual(provider, "native-persian")
            g.assert_not_called()
            q.assert_not_called()

    def test_partial_english_is_retranslated_and_fallback_failure_keeps_result(self):
        segs = [S.Segment(2, 4, "Today we will go home together and see everyone")]
        first = "امروز با هم we will go home خواهیم رفت و همه را خواهیم دید"
        with patch.object(S, "_groq_api_key", return_value="key"), \
             patch.object(S, "_groq_translate_batch", side_effect=lambda *a, **k: [first]), \
             patch.object(S, "_google_translate_single", return_value="امروز همه با هم به خانه می‌رویم") as g:
            out, _, _ = S.translate_segments_to_persian(segs, "English", self.root)
            self.assertEqual(out[0].text, "امروز همه با هم به خانه می‌رویم")
            self.assertEqual((out[0].start, out[0].end), (2, 4))
            g.assert_called_once()
        with patch.object(S, "_groq_api_key", return_value="key"), \
             patch.object(S, "_groq_translate_batch", side_effect=lambda *a, **k: [first]), \
             patch.object(S, "_google_translate_single", side_effect=S.SubtitleError("down")):
            out, _, _ = S.translate_segments_to_persian(segs, "English", self.root)
            self.assertEqual(out[0].text, first)

    def test_usernames_do_not_trigger_repeated_translation(self):
        text = "برای اطلاعات بیشتر صفحه @hello_world را ببینید یا https://example.com/some-page را باز کنید"
        with patch.object(S, "_groq_api_key", return_value="key"), \
             patch.object(S, "_groq_translate_batch", side_effect=lambda *a, **k: [text]), \
             patch.object(S, "_google_translate_single") as g:
            out, _, _ = S.translate_segments_to_persian(
                [S.Segment(0, 3, "See the page for more information")], "English", self.root)
            g.assert_not_called()
            self.assertEqual(len(out), 1)

    def test_empty_translation_retries_instead_of_showing_english(self):
        seg = S.Segment(0, 2, "Where are you?")
        with patch.object(S, "_groq_api_key", return_value=""), \
             patch.object(S, "_google_translate_batch", return_value=[""]), \
             patch.object(S, "_google_translate_single", return_value="کجایی؟"):
            out, _, _ = S.translate_segments_to_persian([seg], "English", self.root)
            self.assertEqual(out[0].text, "کجایی؟")
        with patch.object(S, "_groq_api_key", return_value=""), \
             patch.object(S, "_google_translate_batch", return_value=[""]), \
             patch.object(S, "_google_translate_single", return_value=""):
            with self.assertRaises(S.SubtitleError):
                S.translate_segments_to_persian([seg], "English", self.root)

    def test_long_google_fallback_batches_preserve_every_line(self):
        texts = [f"This is sentence number {i}, and it continues into the next line." for i in range(95)]
        calls = []

        def fake(text):
            calls.append(text)
            return text.replace("This is sentence number", "این جمله شماره")

        with patch.object(S, "_google_translate_single", side_effect=fake):
            out = S._google_translate_batch(texts)
        self.assertEqual(len(out), len(texts))
        for i, line in enumerate(out):
            self.assertIn(f"شماره {i},", line)
        self.assertLessEqual(len(calls), 5)
        self.assertTrue(all(len(c) <= 1800 for c in calls))

    def test_google_empty_batch_line_uses_individual_fallback(self):
        with patch.object(S, "_google_translate_single",
                          side_effect=["[[0]] اول\n[[1]]", "اول", "دوم"]):
            self.assertEqual(S._google_translate_batch(["one", "two"]), ["اول", "دوم"])

    def test_very_long_translation_keeps_context_and_alignment(self):
        segs = [S.Segment(i * 3, i * 3 + 3, f"The people of Tehran number {i} " + "continued walking " * 3)
                for i in range(300)]
        captured = []

        def fake(texts, key, context=None, context_offset=0, model_used=None):
            captured.append((list(texts), list(context or [])))
            if model_used is not None:
                model_used.append("test")
            return ["مردم تهران به مسیر خود ادامه دادند" for _ in texts]

        with patch.object(S, "_groq_api_key", return_value="key"), \
             patch.object(S, "_groq_translate_batch", side_effect=fake):
            out, changed, _ = S.translate_segments_to_persian(segs, "English", self.root)
        self.assertEqual(len(out), 300)
        self.assertEqual([(s.start, s.end) for s in out], [(s.start, s.end) for s in segs])
        self.assertTrue(all(0 < len(ctx) <= 50 for _, ctx in captured))
        self.assertTrue(all(t in ctx for texts, ctx in captured for t in texts))

    def test_prompt_covers_numbers_names_and_profanity(self):
        p = S._TRANSLATE_SYSTEM_PROMPT
        self.assertIn("Preserve all numbers", p)
        self.assertIn("profanity", p)
        self.assertIn("Names of people", p)
        self.assertIn("Never merge, split, drop or add lines", p)

    def test_cancel_during_translation(self):
        control = subtitle_cancel.Control()
        token = subtitle_cancel.current.set(control)
        try:
            segs = [S.Segment(i, i + 1, "Hello there") for i in range(25)]
            def progress(stage, pct):
                control.cancelled = True
            with patch.object(S, "_groq_api_key", return_value=""), \
                 patch.object(S, "_google_translate_batch", side_effect=lambda ts: ["درود" for _ in ts]) as g:
                with self.assertRaises(jobstate.DownloadAborted):
                    S.translate_segments_to_persian(segs, "English", self.root, on_progress=progress)
                self.assertEqual(g.call_count, 1)
        finally:
            subtitle_cancel.current.reset(token)


class TranscriptionQA(Temp):
    def test_empty_invalid_duplicate_and_overlapping_segments(self):
        src = [
            S.Segment(4, 7, " second  line "),
            S.Segment(0, 1, "   "),
            S.Segment(0, 5, "first"),
            S.Segment(4, 7, "second line"),
            S.Segment(8, 8, "invalid"),
            S.Segment(float("nan"), 9, "nan"),
            S.Segment(9, 12, "last"),
            S.Segment(11, 12, "outside"),
        ]
        out = S._clean_transcript(src, 10)
        self.assertEqual([(s.start, s.end, s.text) for s in out],
                         [(0, 4, "first"), (4, 7, "second line"), (9, 10, "last")])

    def test_music_hallucinations_are_not_restored_from_full_text(self):
        payload = {"language": "English", "text": "Thanks for watching",
                   "segments": [{"start": 0, "end": 3, "text": "Thanks for watching",
                                 "no_speech_prob": .95, "avg_logprob": -1.4}]}
        self.assertEqual(self.transcribe(payload)[0], [])
        payload["segments"][0]["avg_logprob"] = -.2
        self.assertEqual(len(self.transcribe(payload)[0]), 1)
        self.assertEqual(self.transcribe({"language": "English", "text": "", "segments": []})[0], [])

    def test_word_timestamps_remove_surrounding_silence(self):
        payload = {"language": "English",
                   "segments": [{"start": 0, "end": 6, "text": "Hello world"}],
                   "words": [{"word": "Hello", "start": 2, "end": 2.5},
                             {"word": "world", "start": 2.6, "end": 3.2}]}
        seg = self.transcribe(payload)[0][0]
        self.assertAlmostEqual(seg.start, 1.85)
        self.assertAlmostEqual(seg.end, 3.45)
        payload["words"] = payload["words"][:1]
        payload["segments"][0]["text"] = "Hello world and everyone here"
        seg = self.transcribe(payload)[0][0]
        self.assertEqual((seg.start, seg.end), (0, 6))

    def test_long_chunk_boundary_uses_pause(self):
        err = "[silencedetect] silence_start: 10.0\n[silencedetect] silence_end: 11.0 | silence_duration: 1.0\n"
        with patch.object(S.subtitle_cancel, "run", return_value=SimpleNamespace(stderr=err)):
            self.assertAlmostEqual(S._quiet_chunk_boundary(self.root / "a", 600, 300), 595.5)
        with patch.object(S.subtitle_cancel, "run", return_value=SimpleNamespace(stderr="")):
            self.assertEqual(S._quiet_chunk_boundary(self.root / "a", 600, 300), 600)

    def test_groq_cancellation_does_not_retry_or_fallback(self):
        audio = self.root / "a.mp3"
        audio.write_bytes(b"a")
        with patch.object(S.urllib.request, "urlopen", side_effect=jobstate.DownloadAborted("cancel")) as op:
            with self.assertRaises(jobstate.DownloadAborted):
                S._groq_transcribe_chunk(audio, "key")
            self.assertEqual(op.call_count, 1)

    def test_detection_cancellation_propagates(self):
        with patch.object(S, "_sample_gray_frames", side_effect=jobstate.DownloadAborted("cancel")):
            for fn in (S.detect_text_bands, S._detect_text_bands):
                with self.assertRaises(jobstate.DownloadAborted):
                    fn(self.root / "v.mp4", 5)

    def hf(self, fn):
        def save(src, start, end, out, wav=False):
            Path(out).write_text(str(start))
        with patch.object(S, "detect_speech_chunks", return_value=[(0, 2), (3, 5), (6, 8), (9, 11)]), \
             patch.object(S, "_slice_audio", side_effect=save), \
             patch.object(S.time, "sleep"), \
             patch.object(S, "_hf_space_transcribe_wav", side_effect=fn):
            return S._transcribe_with_hf_spaces(self.root / "a", 11, self.root)

    def test_fallback_transcription_recovers_isolated_failure(self):
        counts = {}
        def fn(path, host, api):
            key = Path(path).read_text()
            counts[key] = counts.get(key, 0) + 1
            if key == "3" and counts[key] <= 4:
                raise RuntimeError("temporary")
            return "part " + key
        with patch.object(S, "HF_WHISPER_SPACES", (("a", "x"), ("b", "y"))):
            out, _ = self.hf(fn)
        self.assertEqual([s.text for s in out], ["part 0", "part 3", "part 6", "part 9"])

    def test_fallback_transcription_never_silently_drops_speech(self):
        def fn(path, host, api):
            if Path(path).read_text() == "3":
                raise RuntimeError("down")
            return "speech"
        with self.assertRaises(S.SubtitleError) as cm:
            self.hf(fn)
        self.assertEqual(cm.exception.reason, "stt_failed")

    def test_initial_silent_chunk_does_not_lock_language(self):
        audio = self.root / "a.mp3"
        audio.write_bytes(b"a")
        responses = [([], "English"), ([S.Segment(0, 1, "درود دوستان")], "Persian")]
        with patch.object(S, "GROQ_CHUNK_SECONDS", 3), patch.object(S, "_slice_audio"), \
             patch.object(S, "_groq_transcribe_chunk", side_effect=responses):
            segs, lang = S._transcribe_with_groq(audio, 6, self.root, "key")
        self.assertEqual(lang, "Persian")
        self.assertEqual(segs[0].start, 3)


class LayoutQA(Temp):
    def test_ass_rounding_carries_into_minutes_and_hours(self):
        self.assertEqual(S._fmt_ass_time(59.999), "0:01:00.00")
        self.assertEqual(S._fmt_ass_time(3599.999), "1:00:00.00")
        self.assertEqual(S._fmt_ass_time(3600.12), "1:00:00.12")
        self.assertEqual(S._fmt_ass_time(-1), "0:00:00.00")

    def test_long_words_are_split_without_squeezing(self):
        for w, h in [(720, 1280), (1280, 720), (360, 640)]:
            base = S.compute_subtitle_layout(w, h)
            for style in F.STYLES:
                for text in ["آ" * 150, "https://example.com/" + "abc123" * 20,
                             "این نشانی است " + "X" * 100 + " پایان"]:
                    with self.subTest(w=w, h=h, style=style, text=text[:12]):
                        lay = S.styled_layout(base, style, "sahel")
                        path = self.root / "s.ass"
                        S.write_ass_file([S.Segment(1, 6, text)], path, w, h, layout=lay)
                        ev = events(path)
                        self.assertTrue(ev)
                        for e in ev:
                            self.assertLessEqual(e[9].count(BS + "N") + 1, 2)
                            self.assertNotIn("fscx", e[9])
                            self.assertLess(C.parse_time(e[1]), C.parse_time(e[2]))
                        if style == "default":
                            joined = "".join(C.clean(e[9]).replace(BS + "N", "") for e in ev)
                            self.assertEqual("".join(joined.split()), "".join(text.split()))

    def test_empty_segments_and_rtl_punctuation(self):
        path = self.root / "s.ass"
        S.write_ass_file([S.Segment(0, 1, ""), S.Segment(1, 2, "  ")], path, 720, 1280)
        self.assertEqual(events(path), [])
        for style in F.STYLES:
            lay = S.styled_layout(S.compute_subtitle_layout(720, 1280), style, "sahel")
            text = "آیا در سال 2026، مردم به تهران رفتند؟ بله!"
            S.write_ass_file([S.Segment(0, 2, text)], path, 720, 1280, layout=lay)
            for e in events(path):
                if BS + "p1}" in e[9]:
                    continue
                visible = e[9].split("}", 1)[1]
                for line in visible.split(BS + "N"):
                    line = re.sub("[{][^}]*[}]", "", line)
                    self.assertTrue(line.startswith(chr(0x202B)))
                    self.assertTrue(line.endswith(chr(0x200F) + chr(0x202C)))
                self.assertNotRegex(e[9], r"[؟،]\s*[،؟]")

    def test_karaoke_long_video_and_resume(self):
        segs = [S.Segment(i * 5, i * 5 + 3, "مردم برای آزادی آمدند") for i in range(720)]
        band = S.TextBand(.7, .76, .2, .8, 1, [(0, 3600)], regions=[[0, 3600, .2, .7, .8, .76]])
        data = resume.dump_prepared(dict(out_w=720, out_h=1280, bands=[band], fa_segments=segs, duration=3600))
        restored = resume.restore_prepared(json.loads(json.dumps(data)), self.root / "v", self.root)
        self.assertEqual(restored["bands"], [band])
        self.assertEqual(restored["fa_segments"], segs)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class MediaQA(Temp):
    @classmethod
    def setUpClass(cls):
        cls.media = tempfile.TemporaryDirectory()
        root = Path(cls.media.name)
        cls.vertical = root / "vertical.mp4"
        cls.horizontal = root / "horizontal.mp4"
        cls.silent = root / "silent.mp4"
        cls.delayed = root / "delayed.mp4"
        for path, size in [(cls.vertical, "360x640"), (cls.horizontal, "640x360")]:
            run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=white:s={size}:d=3:r=10",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                 "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-shortest", str(path)])
        run(["ffmpeg", "-v", "error", "-y", "-i", str(cls.vertical), "-an", "-c:v", "copy", str(cls.silent)])
        run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=160x120:d=4",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
             "-filter_complex", "[1:a]asetpts=PTS+2/TB[a]", "-map", "0:v", "-map", "[a]",
             "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(cls.delayed)])

    @classmethod
    def tearDownClass(cls):
        cls.media.cleanup()

    def pixel(self, video, t, x, y):
        p = run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(video), "-frames:v", "1",
                 "-vf", f"crop=2:2:{x}:{y},format=gray", "-f", "rawvideo", "-"])
        return p.stdout[0]

    def test_no_audio_and_no_speech(self):
        with self.assertRaises(S.SubtitleError) as cm:
            S.process_video_subtitles(self.silent, self.root, prepare_only=True)
        self.assertEqual(cm.exception.reason, "no_audio")
        for transcript in [[], [S.Segment(0, 1, "   ")]]:
            with patch.object(S, "transcribe_audio", return_value=(transcript, "English", "mock")), \
                 patch.object(S, "detect_text_bands", return_value=[]):
                with self.assertRaises(S.SubtitleError) as cm:
                    S.process_video_subtitles(self.vertical, self.root, prepare_only=True)
                self.assertEqual(cm.exception.reason, "no_speech")

    def test_delayed_audio_remains_synchronized(self):
        audio = self.root / "a.mp3"
        duration = S.extract_audio_mp3(self.delayed, audio, self.root)
        self.assertGreater(duration, 3.7)
        p = subprocess.run(["ffmpeg", "-i", str(audio), "-af", "silencedetect=n=-35dB:d=0.2",
                            "-f", "null", "-"], capture_output=True, text=True)
        ends = re.findall(r"silence_end:\s*([0-9.]+)", p.stderr)
        self.assertTrue(ends)
        self.assertAlmostEqual(float(ends[0]), 2.0, delta=.15)

    def test_real_silence_detection(self):
        audio = self.root / "speech.wav"
        run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
             "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=4",
             "-f", "lavfi", "-i", "sine=frequency=550:duration=11",
             "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]", "-map", "[a]", str(audio)])
        chunks = S.detect_speech_chunks(audio, 20)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertLess(chunks[0][1], 5.5)
        self.assertGreater(chunks[1][0], 8.5)
        self.assertAlmostEqual(S._quiet_chunk_boundary(audio, 20, 1), 7, delta=.3)
        self.assertAlmostEqual(S._quiet_chunk_boundary(audio, 10, 1), 7, delta=.3)

    def test_opaque_cover_vertical_and_horizontal_all_styles(self):
        cases = [(self.vertical, 360, 640, "default"), (self.vertical, 360, 640, "karaoke"),
                 (self.horizontal, 640, 360, "default"), (self.horizontal, 640, 360, "cue_dark")]
        for i, (video, w, h, style) in enumerate(cases):
            with self.subTest(style=style, w=w):
                band = S.TextBand(.70, .75, .35, .65, .5, [(1, 2)],
                                  regions=[[1, 2, .35, .70, .65, .75]])
                lay = S.styled_layout(S.compute_subtitle_layout(w, h, [band]), style, "sahel")
                ass = self.root / f"s{i}.ass"
                S.write_ass_file([S.Segment(1, 2, "آری")], ass, w, h, layout=lay)
                out = self.root / f"o{i}.mp4"
                S.burn_subtitles(video, ass, out, 3, self.root, hide_bands=[band], out_dims=(w, h))
                # Every corner area of the original caption is fully hidden.
                for x in (int(w * .36), int(w * .63)):
                    for y in (int(h * .71), int(h * .74)):
                        self.assertLess(self.pixel(out, 1.5, x, y), 35)
                self.assertGreater(self.pixel(out, .5, w // 2, int(h * .72)), 210)
                self.assertGreater(self.pixel(out, 2.5, w // 2, int(h * .72)), 210)
                self.assertGreater(self.pixel(out, 1.5, 8, int(h * .72)), 210)
                self.assertEqual(list(self.root.glob("caption_*.ass")), [])

    def test_no_detected_caption_creates_no_cover(self):
        ass = self.root / "s.ass"
        S.write_ass_file([S.Segment(0, 2, "آری")], ass, 360, 640)
        out = self.root / "o.mp4"
        S.burn_subtitles(self.vertical, ass, out, 3, self.root, hide_bands=[], out_dims=(360, 640))
        self.assertGreater(self.pixel(out, 1, 40, 470), 210)
        top = S.TextBand(.1, .2, .2, .8, 1, [(0, 3)])
        self.assertFalse(C.prepare_ass(ass, [top], 360, 640, 3, self.root / "c.ass", self.root / "m.ass"))

    def test_persian_text_is_centered_and_cover_expands(self):
        band = S.TextBand(.70, .73, .55, .70, 1, [(0, 3)], regions=[[0, 3, .55, .70, .70, .73]])
        lay = S.compute_subtitle_layout(720, 1280, [band])
        ass, cov, moved = self.root / "s.ass", self.root / "c.ass", self.root / "m.ass"
        S.write_ass_file([S.Segment(0, 3, "این یک زیرنویس طولانی‌تر برای آزمایش پوشش است")], ass, 720, 1280, layout=lay)
        self.assertTrue(C.prepare_ass(ass, [band], 720, 1280, 3, cov, moved))
        cover = events(cov)[0][9]
        x, y = map(float, re.search(r"pos\(([-0-9.]+),([-0-9.]+)\)", cover).groups())
        drawing = cover.split(BS + "p1}", 1)[1]
        nums = list(map(float, re.findall(r"-?\d+(?:\.\d+)?", drawing)))
        cw, ch = max(nums[0::2]), max(nums[1::2])
        tx, ty = map(float, re.search(r"pos\(([-0-9.]+),([-0-9.]+)\)", events(moved)[0][9]).groups())
        self.assertAlmostEqual(tx, x + cw / 2, delta=1)
        self.assertAlmostEqual(ty, y + ch / 2, delta=1)
        self.assertLessEqual(x, .55 * 720)
        self.assertGreaterEqual(x + cw, .70 * 720)
        self.assertGreater(cw, .15 * 720)
        self.assertIn("1a&H00&", cover)

        manual = self.root / "manual.ass"
        self.assertTrue(C.prepare_ass(ass, [band], 720, 1280, 3, cov, manual, preserve_position=True))
        self.assertEqual(events(manual)[0][9], events(ass)[0][9])
        self.assertGreaterEqual(len(events(cov)), 2)

    def test_cover_cleanup_after_cancellation(self):
        band = S.TextBand(.7, .75, .3, .7, 1, [(0, 3)], regions=[[0, 3, .3, .7, .7, .75]])
        ass = self.root / "s.ass"
        S.write_ass_file([S.Segment(0, 2, "آری")], ass, 360, 640,
                         layout=S.compute_subtitle_layout(360, 640, [band]))
        with patch.object(S.subprocess, "Popen", side_effect=jobstate.DownloadAborted("cancel")):
            with self.assertRaises(jobstate.DownloadAborted):
                S.burn_subtitles(self.vertical, ass, self.root / "o.mp4", 3, self.root,
                                 hide_bands=[band], out_dims=(360, 640))
        self.assertEqual(list(self.root.glob("caption_*.ass")), [])

    def test_native_persian_pipeline_and_resumed_burn(self):
        segs = [S.Segment(.2, 2.5, "درود دوستان، امروز به تهران رفتیم؟",
                          words=[["درود", .2], ["دوستان،", .6], ["امروز", 1],
                                 ["به", 1.4], ["تهران", 1.6], ["رفتیم؟", 2]])]
        with patch.object(S, "transcribe_audio", return_value=(segs, "Persian", "mock")), \
             patch.object(S, "_google_translate_batch") as g, \
             patch.object(S, "_groq_translate_batch") as q:
            prepared = S.process_video_subtitles(self.horizontal, self.root, prepare_only=True)["prepared"]
            g.assert_not_called()
            q.assert_not_called()
        self.assertFalse(prepared["was_translated"])
        self.assertEqual(prepared["bands"], [])
        restored = resume.restore_prepared(json.loads(json.dumps(resume.dump_prepared(prepared))),
                                           self.horizontal, self.root)
        result = S.finish_video_subtitles(restored, appearance={"theme": "karaoke", "font": "sahel"})
        self.assertEqual((result["width"], result["height"]), (640, 360))
        self.assertTrue(Path(result["path"]).is_file())

    def test_cancel_pipeline_at_each_preparation_stage(self):
        for stage in ("extract", "transcribe", "translate"):
            with self.subTest(stage=stage):
                control = subtitle_cancel.Control()
                token = subtitle_cancel.current.set(control)
                def progress(name, pct, stage=stage):
                    if name == stage:
                        control.cancelled = True
                        control.check()
                try:
                    with patch.object(S, "transcribe_audio",
                                      return_value=([S.Segment(0, 1, "Hello world")], "English", "mock")), \
                         patch.object(S, "detect_text_bands", return_value=[]), \
                         patch.object(S, "burn_subtitles") as burn, \
                         patch.object(S, "_groq_api_key", return_value=""), \
                         patch.object(S, "_google_translate_single", return_value="درود دنیا"):
                        with self.assertRaises(jobstate.DownloadAborted):
                            S.process_video_subtitles(self.vertical, self.root, on_progress=progress)
                        burn.assert_not_called()
                finally:
                    subtitle_cancel.current.reset(token)


class CoverDetectionQA(Temp):
    def test_recovers_caption_between_original_intervals(self):
        frames = [bytes([i]) for i in range(6)]
        band = S.TextBand(.7, .8, .1, .9, .5, [(0, .1), (4, 4.1)])
        def box(frame, w, h, b):
            i = frame[0]
            if i == 5:
                return None
            return [.2 + (i % 2) * .1, .71, .7, .79]
        with patch.object(C, "frame_box", side_effect=box), \
             patch.object(S, "_caption_evidence", side_effect=lambda f, *a: f[0] < 5):
            C.refine_bands([band], frames, 192, 340, 1, 6)
        for t in (.5, 1.5, 2.5, 3.5, 4.2):
            self.assertTrue(any(r[0] <= t < r[1] for r in band.regions), t)
        self.assertFalse(any(r[0] <= 5.8 < r[1] for r in band.regions))


class ButtonsQA(Temp):
    def setUp(self):
        super().setUp()
        from app import handlers as h, subtitle_prefs as prefs
        self.h = h
        self.admin = config.ADMIN_CHAT_ID
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {"DATA_DIR": str(self.root), "SUBTITLES_ADMIN_ONLY": "true"}))
        self.stack.enter_context(patch.object(h, "is_authorized", return_value=True))
        self.stack.enter_context(patch.object(prefs, "get", side_effect=lambda uid: {"theme": "default", "font": "sahel"}))
        self.stack.enter_context(patch.object(prefs, "set"))
        for name in ("_schedule_auto_delete", "_request_auto_delete_remote_sync"):
            self.stack.enter_context(patch.object(h, name))
        self.source = self.root / "v.mp4"
        self.source.write_bytes(b"video")

    def update(self, data, user=None):
        user = self.admin if user is None else user
        msg = SimpleNamespace(chat_id=user, message_id=10, photo=[1], delete=AsyncMock(), edit_text=AsyncMock())
        q = SimpleNamespace(data=data, message=msg, answer=AsyncMock())
        return SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=user))

    def context(self):
        counter = iter(range(11, 1000))
        async def send(**kw):
            return SimpleNamespace(message_id=next(counter), photo=[1] if "photo" in kw else [],
                                   delete=AsyncMock(), edit_text=AsyncMock())
        bot = SimpleNamespace(**{n: AsyncMock(side_effect=send) for n in ("send_message", "send_photo")})
        for n in ("delete_message", "edit_message_reply_markup", "edit_message_caption", "edit_message_text"):
            setattr(bot, n, AsyncMock(return_value=True))
        return SimpleNamespace(bot=bot)

    def test_every_picker_button_responds(self):
        from app.security import valid_callback_data
        async def scenario(index, denied=False):
            ctx = self.context()
            preview = self.root / "p.png"
            preview.write_bytes(b"png")
            with patch.object(E, "font_preview", return_value=preview):
                picker = P.open_picker(ctx, self.admin, self.admin)
                try:
                    await picker.sender
                    buttons = [b for row in picker.keyboard().inline_keyboard for b in row]
                    if index < 0:
                        return len(buttons)
                    b = buttons[index]
                    self.assertTrue(valid_callback_data(b.callback_data))
                    uid = 12345 if denied else self.admin
                    u = self.update(b.callback_data, uid)
                    await P.handle_callback(u, ctx, uid)
                    u.callback_query.answer.assert_awaited_once()
                    action = b.callback_data.split(":")[1]
                    if denied:
                        self.assertFalse(picker.event.is_set())
                        self.assertEqual(picker.choice["theme"], "default")
                    elif action.startswith("s_"):
                        self.assertEqual(picker.choice["theme"], action[2:])
                    elif action.startswith("f_"):
                        self.assertEqual((await picker.wait())["font"], action[2:])
                    elif action == "cancel":
                        self.assertTrue(picker.cancelled)
                finally:
                    await picker.close()
        count = asyncio.run(scenario(-1))
        self.assertGreater(count, 5)
        for i in range(count):
            asyncio.run(scenario(i))
            asyncio.run(scenario(i, denied=True))

    def test_every_edit_button_responds_before_and_after_expiry(self):
        from app.security import valid_callback_data
        data = dict(segments=[S.Segment(0, 1, "درود")], bands=[], duration=1,
                    width=360, height=640, scale_filter=None)
        rec = E.save(self.admin, self.source, data)
        self.addCleanup(E.clear, self.admin)
        actions = [b.callback_data for row in E.keyboard(rec).inline_keyboard for b in row]
        actions += [f"subedit:theme_{k}:{rec['token']}" for k in F.STYLES]
        actions += [f"subedit:font_{k}:{rec['token']}" for k in F.FONTS if k != "classic"]
        actions += [f"subedit:back:{rec['token']}", f"subedit:cancel:{rec['token']}"]
        ctx = self.context()
        with patch.object(E, "rerender", new=AsyncMock()) as rr, patch.object(E, "show_menu", new=AsyncMock()):
            for data_ in actions:
                self.assertTrue(valid_callback_data(data_))
                u = self.update(data_)
                asyncio.run(E.handle_callback(u, ctx, self.admin, "fa"))
                u.callback_query.answer.assert_awaited_once()
            rr.reset_mock()
            for data_ in actions:
                u = self.update(data_, 12345)
                asyncio.run(E.handle_callback(u, ctx, 12345, "fa"))
                u.callback_query.answer.assert_awaited_once()
                self.assertEqual(u.callback_query.answer.call_args.args[0], E.DENIED)
            rr.assert_not_awaited()
            rec["expires"] = time.time() - 1
            for data_ in actions:
                u = self.update(data_)
                asyncio.run(E.handle_callback(u, ctx, self.admin, "fa"))
                u.callback_query.answer.assert_awaited_once()
                if data_.startswith("subedit:finish:"):
                    self.assertEqual(u.callback_query.answer.call_args.args[0], "✅ ویرایش تمام شد")
                else:
                    self.assertEqual(u.callback_query.answer.call_args.args[0], E.EXPIRED)
            rr.assert_not_awaited()

    def test_unrelated_edit_keeps_automatic_caption_centering(self):
        band = S.TextBand(.94, .99, .1, .9, 1, [(0, 1)], regions=[[0, 1, .1, .94, .9, .99]])
        data = dict(segments=[S.Segment(0, 1, "درود")], bands=[band], duration=1,
                    width=360, height=640, scale_filter=None)
        rec = E.save(self.admin, self.source, data)
        self.addCleanup(E.clear, self.admin)
        for changes in ({"font_scale": 1.5}, {"theme": "karaoke"}, {"halo": False},
                        {"lines": [{"line": 1, "text": "متن تازه"}]}):
            style, _ = E.apply(rec, changes)
            self.assertEqual(style["offset_y"], 0)
        style, _ = E.apply(rec, {"offset_y": -.03})
        self.assertLess(style["offset_y"], 0)


if __name__ == "__main__":
    unittest.main()
