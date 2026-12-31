"""Karaoke subtitles always have a fitted background."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw, ImageFont

from app import subtitle_karaoke_bg as K, subtitle_target, subtitles as S


class KaraokeBackgroundTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.w, cls.h = 720, 1280
        for name in ("plain", "caption"):
            im = Image.new("RGB", (cls.w, cls.h), (210, 205, 190))
            if name == "caption":
                d = ImageDraw.Draw(im)
                font = ImageFont.truetype(str(S.FONTS_DIR / "Montserrat-Bold.ttf"), 32)
                text = "ORIGINAL STATIC CAPTION"
                box = d.textbbox((360, int(1280 * .74)), text, font=font, anchor="mm")
                d.rectangle((box[0]-18, box[1]-15, box[2]+18, box[3]+15), fill="white")
                d.text((360, int(1280 * .74)), text, font=font, fill="black", anchor="mm")
            png = cls.root / (name + ".png")
            im.save(png)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-i", str(png), "-t", "1.5",
                            "-r", "10", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                            str(cls.root / (name + ".mp4"))], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def ass(self, style="karaoke", english=False):
        subtitle_target.current.set("en" if english else "fa")
        lay = S.styled_layout(S.compute_subtitle_layout(self.w, self.h), style,
                              "montserrat" if english else "sahel")
        path = self.root / f"{style}-{english}.ass"
        text = "People stand together for freedom" if english else "مردم ایران برای آزادی"
        S.write_ass_file([S.Segment(.2, 1.3, text)], path, self.w, self.h, layout=lay)
        return path, lay

    def frame(self, video, t=.7):
        png = self.root / "frame.png"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", str(video),
                        "-frames:v", "1", str(png)], check=True)
        return Image.open(png).convert("RGB")

    def test_persian_and_english_keep_size_and_position(self):
        for english in (False, True):
            with self.subTest(english=english):
                ass, lay = self.ass(english=english)
                self.assertTrue(K.is_karaoke(ass))
                self.assertAlmostEqual(lay.font_size / self.w, .0910, delta=.0005)
                before = ass.read_text()
                for source in ("plain", "caption"):
                    bg = self.root / "bg.ass"
                    self.assertTrue(K.build(self.root / (source + ".mp4"), ass, bg, 1.5, self.root))
                    content = bg.read_text()
                    if source == "plain":
                        self.assertIn("1a&H50&", content)
                        self.assertNotIn("1a&H05&", content)
                    else:
                        self.assertIn("1a&H05&", content)
                self.assertEqual(ass.read_text(), before)

    def test_rendered_video_hides_static_caption_only_during_cue(self):
        ass, lay = self.ass(english=True)
        out = self.root / "out.mp4"
        S.burn_subtitles(self.root / "caption.mp4", ass, out, 1.5, self.root,
                         hide_bands=[], out_dims=(self.w, self.h))
        during = self.frame(out, .7)
        # White original caption panel near its left edge must be covered.
        y = int(self.h * .74)
        self.assertLess(sum(during.getpixel((105, y))) / 3, 35)
        outside = self.frame(out, 1.4)
        self.assertGreater(sum(outside.getpixel((360, y - 25))) / 3, 100)
        self.assertFalse(list(self.root.glob("karaoke_background_*.ass")))

    def test_plain_video_gets_semi_transparent_background(self):
        ass, lay = self.ass()
        out = self.root / "plain-out.mp4"
        S.burn_subtitles(self.root / "plain.mp4", ass, out, 1.5, self.root,
                         hide_bands=[], out_dims=(self.w, self.h))
        im = self.frame(out, .7)
        y = lay.anchor_y + int(lay.font_size * .55)
        value = sum(im.getpixel((360, y))) / 3
        self.assertGreater(value, 10)
        self.assertLess(value, 130)
        self.assertGreater(sum(im.getpixel((20, y))) / 3, 180)

    def test_other_styles_are_unchanged(self):
        for style in ("default", "cue", "cue_dark"):
            ass, _ = self.ass(style=style)
            self.assertFalse(K.is_karaoke(ass))


if __name__ == "__main__":
    unittest.main()
