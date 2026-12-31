import io
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import selfheal
from app import subtitles as S
from app import subtitle_target as target


class FailedProc:
    def __init__(self, error):
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO(error)
        self.returncode = -9 if error == "killed" else 1

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        pass


class OriginalResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.src = {}
        for name, size in (("land", "1280x800"), ("port", "800x1280")):
            p = cls.root / f"{name}.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=5:duration=1",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(p),
            ], check=True)
            cls.src[name] = p

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def finish(self, name, language, failures=(), wrapped=False):
        work = Path(tempfile.mkdtemp(dir=self.root))
        src = self.src[name]
        w, h = S._display_dims(src)
        ow, oh, sf = S._compute_output_dims(w, h)
        prepared = {
            "video_path": src, "work_dir": work, "out_w": ow, "out_h": oh,
            "scale_filter": sf, "bands": [], "fa_segments": [S.Segment(0, 1, "Test" if language == "en" else "آزمایش")],
            "duration": 1.0, "pipeline_start": time.monotonic(), "timings": {},
            "stt_provider": "test", "trans_provider": "test", "was_translated": False,
        }
        calls = []
        remaining = list(failures)
        real = subprocess.Popen

        def popen(args, *a, **kw):
            if isinstance(args, (list, tuple)) and args and args[0] == "ffmpeg" and "-progress" in args:
                calls.append(list(args))
                if remaining:
                    f = remaining.pop(0)
                    if f:
                        return FailedProc(f)
            return real(args, *a, **kw)

        token = target.current.set(language)
        original_burn = S.burn_subtitles
        try:
            if wrapped:
                selfheal.register_job(work)
                S.burn_subtitles = selfheal._wrap_stage("burn", "burn", None)(original_burn)
            with patch.object(subprocess, "Popen", side_effect=popen):
                result = S.finish_video_subtitles(prepared)
        finally:
            S.burn_subtitles = original_burn
            target.current.reset(token)
        return result, calls

    def assert_encoding(self, calls):
        for c in calls:
            self.assertEqual(c[c.index("-crf") + 1], "20")
            self.assertEqual([c[i + 1] for i, v in enumerate(c) if v == "-threads"], ["2", "2"])

    def test_original_resolution_both_languages_and_orientations(self):
        for name, lang, dims in (("land", "fa", (1280, 800)), ("port", "fa", (800, 1280)),
                                 ("land", "en", (1280, 800)), ("port", "en", (800, 1280))):
            with self.subTest(name=name, lang=lang):
                res, calls = self.finish(name, lang)
                self.assertEqual(S._display_dims(res["path"]), dims)
                self.assertFalse(res["reduced_quality"])
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][calls[0].index("-preset") + 1], "superfast")
                self.assert_encoding(calls)

    def test_memory_failure_retries_ultrafast_at_original_resolution(self):
        res, calls = self.finish("land", "fa", ["Cannot allocate memory"], wrapped=True)
        self.assertEqual(S._display_dims(res["path"]), (1280, 800))
        self.assertFalse(res["reduced_quality"])
        self.assertEqual([c[c.index("-preset") + 1] for c in calls], ["superfast", "ultrafast"])
        self.assertTrue(all("scale=" not in c[c.index("-vf") + 1] for c in calls))
        self.assert_encoding(calls)

    def test_downscale_only_after_two_original_resolution_failures(self):
        res, calls = self.finish("port", "en", ["killed", "out of memory"], wrapped=True)
        self.assertEqual([c[c.index("-preset") + 1] for c in calls], ["superfast", "ultrafast", "ultrafast"])
        self.assertEqual(S._display_dims(res["path"]), (720, 1152))
        self.assertTrue(res["reduced_quality"])
        self.assert_encoding(calls)

    def test_exhausted_burn_does_not_repeat(self):
        with self.assertRaises(S.BurnRetriesExhausted):
            self.finish("land", "fa", ["killed"] * 10, wrapped=True)

    def test_audio_error_still_retries_with_aac_at_original_settings(self):
        res, calls = self.finish("land", "fa", ["Could not find tag for codec"], wrapped=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][calls[1].index("-c:a") + 1], "aac")
        self.assertEqual(calls[1][calls[1].index("-preset") + 1], "superfast")
        self.assertEqual(S._display_dims(res["path"]), (1280, 800))

    def test_legacy_downscale_helper(self):
        self.assertEqual(S._fallback_downscale(1920, 1080), "scale=1280:720:flags=lanczos")
        self.assertEqual(S._fallback_downscale(1080, 1920), "scale=720:1280:flags=lanczos")


if __name__ == "__main__":
    unittest.main()
