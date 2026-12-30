"""Strict detection of burned-in captions and exclusion of the upper frame."""
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import subtitles as S


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg required")
class TestSubtitleDetection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def video(self, name, scene="busy", lower_caption=False, top_caption=False):
        out = self.root / (name + ".mp4")
        raw = self.root / (name + ".raw")
        w, h = 480, 640
        with raw.open("wb") as f:
            for i in range(8):
                rng = random.Random(20 + i)
                base = 205 if scene == "sky" else 80
                frame = bytearray([base]) * (w * h)

                def rect(x0, y0, x1, y1, value):
                    x0, x1 = max(0, x0), min(w, x1)
                    if x1 > x0:
                        row = bytes([value]) * (x1 - x0)
                        for y in range(max(0, y0), min(h, y1)):
                            frame[y * w + x0:y * w + x1] = row

                if scene in ("sky", "busy", "bottom"):
                    ranges = [(15, 130), (150, 265)]
                    if scene == "bottom":
                        ranges.append((420, 590))
                    for top, bottom in ranges:
                        # Bright clouds/sun, windows and flickering lights.
                        rect(30, top, 190, bottom, 245 if scene == "sky" else 225)
                        for x in range(38 + i % 4, 185, 15):
                            for y in range(top + 5, bottom - 5, 18):
                                rect(x, y, x + 6, y + 9, 35 if rng.random() < .7 else 255)
                        for _ in range(30):
                            x = rng.randrange(200, 465)
                            y = rng.randrange(top, bottom)
                            size = rng.choice([2, 3, 5, 8])
                            rect(x, y, x + size, y + size, rng.choice([15, 255]))
                        y = rng.randrange(top, bottom)
                        rect(0, y, w, y + 2, 255)
                elif scene == "fence":
                    for x in range(10 + i % 5, w, 12):
                        rect(x, 300, x + 4, 620, 230)
                f.write(frame)

        filters = []
        font = str(S.VAZIR_FONT_PATH)
        texts = ["We need to talk about this", "The city was completely silent",
                 "Everyone came back home", "Look at the people outside"]
        for j, text in enumerate(texts):
            if lower_caption and j != 3:
                filters.append(
                    f"drawtext=fontfile='{font}':text='{text}':fontsize=30:"
                    f"fontcolor=white:borderw=3:bordercolor=black:x=(w-tw)/2:y=500:"
                    f"enable='gte(t,{j * 2})*lt(t,{j * 2 + 2})'")
            if top_caption:
                filters.append(
                    f"drawtext=fontfile='{font}':text='{text}':fontsize=30:"
                    f"fontcolor=white:borderw=3:bordercolor=black:x=(w-tw)/2:y=90:"
                    f"enable='gte(t,{j * 2})*lt(t,{j * 2 + 2})'")
        if scene == "flash":
            filters.append(
                f"drawtext=fontfile='{font}':text='{texts[0]}':fontsize=30:"
                "fontcolor=white:borderw=3:bordercolor=black:x=(w-tw)/2:y=500:"
                "enable='gte(t,3)*lt(t,4)'")
        filters.append("format=yuv420p")
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray",
            "-s", f"{w}x{h}", "-r", "1", "-i", str(raw), "-vf", ",".join(filters),
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", str(out)
        ], check=True, capture_output=True)
        raw.unlink()
        return out

    def assert_no_blur(self, path):
        bands = S.detect_text_bands(path, 8)
        self.assertEqual(bands, [])
        self.assertEqual(S.build_hide_filters(bands, 480, 640), [])
        layout = S.compute_subtitle_layout(480, 640, bands)
        self.assertEqual(layout.placement, "bottom")

    def test_bright_sky_without_captions(self):
        self.assert_no_blur(self.video("sky", "sky"))

    def test_busy_top_signs_and_lights_without_captions(self):
        self.assert_no_blur(self.video("top_signs", "busy", top_caption=True))

    def test_busy_lower_area_without_captions(self):
        self.assert_no_blur(self.video("bottom_busy", "bottom"))
        self.assert_no_blur(self.video("fence", "fence"))

    def test_single_frame_text_is_not_hidden(self):
        self.assert_no_blur(self.video("flash", "flash"))

    def test_real_lower_caption_is_detected_and_top_is_untouched(self):
        path = self.video("captions", "sky", lower_caption=True, top_caption=True)
        bands = S.detect_text_bands(path, 8)
        self.assertTrue(bands)
        for b in bands:
            self.assertGreaterEqual(b.y0, 0.45)
            self.assertGreater(b.cy, 0.70)
        self.assertTrue(S.build_hide_filters(bands, 480, 640))

    def test_renderer_discards_upper_bands_and_clamps_expansion(self):
        top = S.TextBand(.15, .26, .17, .82, 1., [(0., 8.)])
        self.assertIsNone(S.choose_subtitle_band([top]))
        self.assertEqual(S.build_hide_filters([top], 848, 544), [])

        middle = S.TextBand(.45, .55, .1, .9, 1., [(0., 8.)])
        joined = ",".join(S.build_hide_filters([top, middle], 720, 1280))
        ys = [int(part.split(",", 1)[0].split(":")[3]) for part in joined.split("crop=")[1:]]
        self.assertTrue(ys)
        self.assertTrue(all(y >= 1280 * .45 for y in ys))

    def test_detection_overlaps_transcription_and_translation(self):
        detection_started = threading.Event()
        transcription_started = threading.Event()
        video = self.root / "input.mp4"
        work = self.root / "parallel"
        work.mkdir(exist_ok=True)

        def detect(path, duration):
            detection_started.set()
            if not transcription_started.wait(5):
                raise RuntimeError("transcription did not overlap detection")
            return []

        def transcribe(*args, **kwargs):
            self.assertTrue(detection_started.wait(5))
            transcription_started.set()
            return [S.Segment(0, 2, "Hello")], "en", "test"

        with patch.object(S, "_display_dims", return_value=(720, 1280)),              patch.object(S, "extract_audio_mp3", return_value=2.0),              patch.object(S, "detect_text_bands", side_effect=detect),              patch.object(S, "transcribe_audio", side_effect=transcribe),              patch.object(S, "translate_segments_to_persian",
                          return_value=([S.Segment(0, 2, "درود")], True, "test")),              patch.object(S, "burn_subtitles") as burn,              patch.object(S, "probe_media", return_value={}):
            result = S.process_video_subtitles(video, work)
        burn.assert_called_once()
        self.assertEqual(result["hidden_text_bands"], 0)


if __name__ == "__main__":
    unittest.main()
