import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import subtitle_cli, subtitle_covers, subtitle_edits, subtitle_fonts, subtitle_target
from app import subtitles as S

SIZES = [(1920, 1080), (1080, 1920), (1280, 720), (720, 1280), (720, 1290),
         (1080, 1080), (1080, 1350), (1080, 2400), (2560, 1080), (3840, 2160),
         (360, 640), (160, 90), (100, 300)]
TEXT = {
    "fa": "ما امروز درباره آینده کشور و آزادی مردم صحبت می‌کنیم و همه باید صدای خود را به گوش دیگران برسانند",
    "en": "Today we are talking about the future of our country and the freedom of its people, and everyone should make their voice heard",
}


def previous(w, h):
    if h > w:
        return 1.10 * float(max(12.0, round(h * 0.04515, 1)))
    return 1.10 * float(max(16, int(round(h * (0.058 * 1.20))))) * 1.05


def style_of(path):
    return next(l for l in Path(path).read_text(encoding="utf-8").splitlines()
                if l.startswith("Style:")).split(",")


class SubtitleSize(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {"DATA_DIR": self.tmp.name})
        self.env.start()
        self.token = subtitle_target.current.set("fa")

    def tearDown(self):
        subtitle_target.current.reset(self.token)
        self.env.stop()
        self.tmp.cleanup()

    def test_all_sizes_languages_and_styles(self):
        for w, h in SIZES:
            base = S.compute_subtitle_layout(w, h)
            expected = max(previous(w, h), min(w, h) * 89.32 * 1.10 / 1080)
            self.assertGreaterEqual(base.font_size + 1e-6, previous(w, h))
            self.assertAlmostEqual(base.font_size, expected, places=2)
            anchor = min(round(h * .74), h - int(base.font_size * 1.4))
            self.assertAlmostEqual(base.anchor_y, anchor, delta=1) if h < 2 * w else None
            for lang, font in (("fa", "sahel"), ("en", "montserrat")):
                subtitle_target.current.set(lang)
                for style in subtitle_fonts.STYLES:
                    with self.subTest(w=w, h=h, lang=lang, style=style):
                        lay = S.styled_layout(base, style, font)
                        self.assertAlmostEqual(lay.font_size, expected, places=2)
                        path = self.root / "s.ass"
                        S.write_ass_file([S.Segment(0, 20, TEXT[lang])], path, w, h, layout=lay)
                        fields = style_of(path)
                        self.assertAlmostEqual(float(fields[2]), expected, delta=.011)
                        if style in ("default", "karaoke"):
                            self.assertAlmostEqual(float(fields[16]) / expected, 6.71 / 89.32, delta=.003)
                            self.assertGreaterEqual(float(fields[17]) + .011,
                                                    min(w, h) * 3.3 * 1.10 / 1080)
                        else:
                            self.assertEqual((float(fields[16]), float(fields[17])), (0, 0))
                        token = S._font_context.set(subtitle_fonts.resolve(font, style)[0])
                        try:
                            cues = S._layout_cues([S.Segment(0, 20, TEXT[lang])], lay)
                            for _, lines in cues:
                                self.assertLessEqual(len(lines), 2)
                            self.assertEqual(" ".join(" ".join(lines) for _, lines in cues), TEXT[lang])
                        finally:
                            S._font_context.reset(token)

    def test_reference_and_relative_edits(self):
        for w, h in ((1920, 1080), (1080, 1920)):
            base = S.compute_subtitle_layout(w, h)
            self.assertAlmostEqual(base.font_size, 89.32 * 1.10)
            self.assertAlmostEqual(base.outline, 6.71 * 1.10)
            self.assertAlmostEqual(base.shadow, 3.3 * 1.10)
            for style in subtitle_fonts.STYLES:
                for scale in (.95, 1, 1.05):
                    rec = {"base_layout": base}
                    lay = subtitle_edits.layout_for(rec, {
                        "font_scale": scale, "offset_y": 0, "theme": style, "font": "sahel"})
                    self.assertAlmostEqual(lay.font_size, 89.32 * 1.10 * scale, delta=.06)
                    self.assertEqual(lay.anchor_y, round(h * .74))
                    if style in ("default", "karaoke"):
                        self.assertAlmostEqual(lay.outline, 6.71 * 1.10 * scale, delta=.01)
                        self.assertAlmostEqual(lay.shadow, 3.3 * 1.10 * scale, delta=.01)

    def test_cover_grows_with_two_lines(self):
        for w, h in ((1920, 1080), (1080, 1920)):
            for lang, font in (("fa", "sahel"), ("en", "montserrat")):
                subtitle_target.current.set(lang)
                for style in subtitle_fonts.STYLES:
                    band = S.TextBand(.73, .75, .45, .55, 1, [(0, 5)],
                                      regions=[[0, 5, .45, .73, .55, .75]])
                    base = S.compute_subtitle_layout(w, h, [band])
                    lay = S.styled_layout(base, style, font)
                    ass, cover, moved = self.root/"a.ass", self.root/"c.ass", self.root/"m.ass"
                    token = S._font_context.set(subtitle_fonts.resolve(font, style)[0])
                    try:
                        words = TEXT[lang].split()
                        selected = None
                        for n in range(2, len(words) + 1):
                            text = " ".join(words[:n])
                            fit = S._fit_two_lines(text, S._available_text_em(lay))
                            if fit and len(fit) == 2:
                                selected = text
                        self.assertIsNotNone(selected)
                    finally:
                        S._font_context.reset(token)
                    S.write_ass_file([S.Segment(0, 5, selected)], ass, w, h, layout=lay)
                    self.assertTrue(subtitle_covers.prepare_ass(ass, [band], w, h, 5, cover, moved))
                    import re
                    line = next(l for l in cover.read_text().splitlines() if l.startswith("Dialogue:"))
                    pos = re.search(r"pos\(([-0-9.]+),([-0-9.]+)\)", line)
                    drawing = line.split(r"\p1}", 1)[1]
                    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", drawing)]
                    x, y = float(pos.group(1)), float(pos.group(2))
                    cw, ch = max(nums[::2]), max(nums[1::2])
                    self.assertGreater(ch, lay.font_size * 1.85)
                    self.assertGreaterEqual(x, 0)
                    self.assertLessEqual(x + cw, w + .1)
                    self.assertLessEqual(y + ch, h + .1)
                    for l in moved.read_text().splitlines():
                        if l.startswith("Dialogue:") and r"\p1}" not in l:
                            m = re.search(r"pos\(([-0-9.]+),([-0-9.]+)\)", l)
                            self.assertTrue(y < float(m.group(2)) < y + ch)

    def test_long_cues_wrap_then_split_without_shrinking(self):
        for w, h in ((1920, 1080), (1080, 1920)):
            for lang, font in (("fa", "sahel"), ("en", "montserrat")):
                subtitle_target.current.set(lang)
                for style in subtitle_fonts.STYLES:
                    with self.subTest(w=w, h=h, lang=lang, style=style):
                        base = S.compute_subtitle_layout(w, h)
                        for scale in (.5, .95, 1, 1.05, 1.5, 2):
                            lay = subtitle_edits.layout_for({"base_layout": base}, {
                                "font_scale": scale, "offset_y": 0, "theme": style, "font": font})
                            self.assertAlmostEqual(lay.font_size, 98.252 * scale, delta=.06)
                            text = " ".join([TEXT[lang]] * 3)
                            path = self.root / "long.ass"
                            S.write_ass_file([S.Segment(0, 6, text)], path, w, h, layout=lay)
                            self.assertNotIn("fscx", path.read_text(encoding="utf-8"))
                            self.assertNotIn("fscy", path.read_text(encoding="utf-8"))
                            token = S._font_context.set(subtitle_fonts.resolve(font, style)[0])
                            try:
                                build = S._karaoke_cues if style == "karaoke" else S._layout_cues
                                cues = build([S.Segment(0, 6, text)], lay)
                                self.assertGreater(len(cues), 1)
                                self.assertTrue(any(len(lines) == 2 for _, lines in cues))
                                self.assertEqual(" ".join(" ".join(lines) for _, lines in cues), text)
                                self.assertAlmostEqual(cues[0][0].start, 0)
                                self.assertAlmostEqual(cues[-1][0].end, 6)
                                for i, (cue, lines) in enumerate(cues):
                                    self.assertLessEqual(len(lines), 2)
                                    if i:
                                        self.assertAlmostEqual(cues[i - 1][0].end, cue.start)
                                    for line in lines:
                                        self.assertLessEqual(S._text_width_em(line) * lay.font_size, w * .88)
                            finally:
                                S._font_context.reset(token)

    def test_cli_uses_shared_pipeline_and_keeps_default_font(self):
        args = subtitle_cli.build_parser().parse_args(["--input", "in.mp4", "--out", str(self.root/"out.mp4")])
        self.assertEqual(args.font, subtitle_fonts.DEFAULT_FONT)
        video = self.root/"in.mp4"
        video.write_bytes(b"video")
        produced = self.root/"produced.mp4"
        produced.write_bytes(b"video")
        with patch.object(S, "process_video_subtitles", return_value={
                "path": produced, "edit_data": {}}) as process, patch("builtins.print"):
            self.assertEqual(subtitle_cli.main(["--input", str(video), "--out", str(self.root/"out.mp4")]), 0)
        self.assertEqual(process.call_args.kwargs["appearance"],
                         {"theme": "default", "font": subtitle_fonts.DEFAULT_FONT})


if __name__ == "__main__":
    unittest.main()
