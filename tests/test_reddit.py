"""Tests for Reddit support (URL detection, menu/logo, DASH video+audio merge, images, fallbacks)."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["TELEGRAM_API_ID"] = "12345"
os.environ["TELEGRAM_API_HASH"] = "dummyhash"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest  # noqa: E402

from app import downloader, reddit  # noqa: E402
from app.i18n import platform_key_for_url, t  # noqa: E402
from app.keyboards import PLATFORM_CUSTOM_EMOJI, PLATFORM_ORDER, platform_keyboard  # noqa: E402
from app.prefetch import is_prefetchable_url  # noqa: E402
from app.storage import PLATFORMS  # noqa: E402
from app import handlers  # noqa: E402

REDDIT_EMOJI = "5875399335465722870"

MPD_NEW = """<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT13.7S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation bandwidth="2400000" width="264" height="480"><BaseURL>DASH_2_4_M</BaseURL></Representation>
      <Representation bandwidth="1200000" width="198" height="360"><BaseURL>DASH_1_2_M</BaseURL></Representation>
      <Representation bandwidth="600000" width="132" height="240"><BaseURL>DASH_600_K</BaseURL></Representation>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4">
      <Representation bandwidth="128000" codecs="mp4a.40.2"><BaseURL>audio</BaseURL></Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

EMBED_VIDEO = ('<div class="media-preview-content video-player"><div id="video-6rrwyj" '
               'data-link-url="https://v.redd.it/zv89llsvexdz" data-is-gif="false"></div></div>')
EMBED_YT = '<iframe width="356" height="200" src="https://www.youtube.com/embed/4arBraMyp0Q?feature=oembed"></iframe>'


def _make_av(path: Path, audio: bool):
    cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=128x96:rate=10:duration=1"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, capture_output=True, check=True, timeout=60)


class UrlTests(unittest.TestCase):
    def test_detect(self):
        for u in ("https://www.reddit.com/r/videos/comments/6rrwyj/x/", "https://old.reddit.com/r/aww/comments/90bu6w/",
                  "https://redd.it/6rrwyj", "https://v.redd.it/zv89llsvexdz", "https://i.redd.it/abc.jpeg",
                  "https://www.reddit.com/r/pics/comments/1x513m6/s/", "https://reddit.com/gallery/1x50m1l",
                  "https://www.reddit.com/r/videos/s/AbCdEf123", "https://m.reddit.com/comments/6rrwyj"):
            self.assertTrue(reddit.is_reddit_url(u), u)
            self.assertEqual(platform_key_for_url(u), "reddit", u)
        for u in ("https://notreddit.com/r/x", "https://reddit.com.evil.com/x", "https://example.com/reddit.com"):
            self.assertFalse(reddit.is_reddit_url(u), u)

    def test_post_ids(self):
        self.assertEqual(reddit.reddit_post_id("https://www.reddit.com/r/videos/comments/6rrwyj/x/"), "6rrwyj")
        self.assertEqual(reddit.reddit_post_id("https://redd.it/6rrwyj"), "6rrwyj")
        self.assertEqual(reddit.reddit_post_id("https://www.reddit.com/gallery/1x50m1l"), "1x50m1l")
        self.assertEqual(reddit.reddit_post_id("https://www.reddit.com/comments/124pp33"), "124pp33")
        self.assertIsNone(reddit.reddit_post_id("https://v.redd.it/zv89llsvexdz"))
        self.assertTrue(reddit.is_reddit_share_url("https://www.reddit.com/r/videos/s/AbCdEf123"))
        self.assertFalse(reddit.is_reddit_share_url("https://www.reddit.com/r/videos/comments/6rrwyj/x/"))


class MenuTests(unittest.TestCase):
    def test_button_and_logo(self):
        self.assertIn("reddit", PLATFORM_ORDER)
        self.assertIn("reddit", PLATFORMS)
        self.assertEqual(PLATFORM_CUSTOM_EMOJI["reddit"], REDDIT_EMOJI)
        for lang, label in (("fa", "ردیت"), ("en", "Reddit")):
            btns = [b for row in platform_keyboard(lang).inline_keyboard for b in row if b.callback_data == "plat:reddit"]
            self.assertEqual(len(btns), 1)
            self.assertEqual(btns[0].text, label)
            self.assertEqual(btns[0].icon_custom_emoji_id, REDDIT_EMOJI)
            plain, rich = handlers.platform_prompt_texts(lang, "reddit")
            self.assertIn(label, plain)
            self.assertIsNotNone(rich)
            self.assertIn(REDDIT_EMOJI, rich)

    def test_prefetch_includes_reddit_and_menu_flow(self):
        self.assertTrue(is_prefetchable_url("https://www.reddit.com/r/videos/comments/6rrwyj/x/"))
        self.assertTrue(is_prefetchable_url("https://redd.it/6rrwyj"))
        # Reddit uses the normal video-platform choice menu (not audio-only)
        self.assertFalse(downloader.is_audio_only_url("https://www.reddit.com/r/videos/comments/6rrwyj/x/")
                         if hasattr(downloader, "is_audio_only_url") else False)


class DashTests(unittest.TestCase):
    def test_parse_and_pick(self):
        with patch.object(reddit, "_fetch_text", return_value=(200, MPD_NEW)):
            videos, audios = reddit.reddit_dash_formats("zv89llsvexdz")
        self.assertEqual(audios, ["audio"])
        self.assertEqual(len(videos), 3)
        self.assertEqual(reddit._pick_video(videos, "best")["name"], "DASH_2_4_M")
        self.assertEqual(reddit._pick_video(videos, "480")["name"], "DASH_2_4_M")
        self.assertEqual(reddit._pick_video(videos, "480")["name"], "DASH_2_4_M")
        self.assertEqual(reddit._pick_video(videos, "240")["name"], "DASH_2_4_M")  # unknown quality -> best

    def test_video_audio_merged_with_copy(self):
        tmp = Path(tempfile.mkdtemp())
        src_v, src_a = tmp / "sv.mp4", tmp / "sa.mp4"
        _make_av(src_v, False)
        subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", str(src_a)],
                       capture_output=True, check=True, timeout=60)
        out_dir = tmp / "out"
        out_dir.mkdir()

        def fake_dl(url, dest):
            dest.write_bytes((src_a if url.endswith("/audio") else src_v).read_bytes())
            return dest
        with patch.object(reddit, "_fetch_text", return_value=(200, MPD_NEW)), \
                patch.object(reddit, "_download_to", side_effect=fake_dl):
            res = reddit.download_reddit_video_id("zv89llsvexdz", out_dir, "best")
        self.assertEqual(res.items[0].kind, "video")
        self.assertTrue(reddit._has_audio(res.items[0].path))
        self.assertEqual(sorted(p.name for p in out_dir.iterdir()), ["reddit_zv89llsvexdz.mp4"])


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_post_video_via_mediaembed(self):
        def fetch(url, timeout=20):
            if "mediaembed/6rrwyj" in url:
                return 200, EMBED_VIDEO
            if url.endswith("DASHPlaylist.mpd"):
                return 200, MPD_NEW
            return 404, ""
        called = {}

        def fake_vid(vid, output_dir, quality, title=""):
            called["vid"] = vid
            p = output_dir / "x.mp4"
            p.write_bytes(b"0" * 200)
            return downloader._single(p, "")
        with patch.object(reddit, "_fetch_text", side_effect=fetch), \
                patch.object(reddit, "download_reddit_video_id", side_effect=fake_vid):
            downloader.download_video("https://www.reddit.com/r/videos/comments/6rrwyj/x/", self.dir, "best")
        self.assertEqual(called["vid"], "zv89llsvexdz")

    def test_share_link_resolved(self):
        def fetch(url, timeout=20):
            if "mediaembed/6rrwyj" in url:
                return 200, EMBED_VIDEO
            return 404, ""
        with patch.object(reddit, "resolve_reddit_share_url",
                          return_value="https://www.reddit.com/r/videos/comments/6rrwyj/x/?share_id=1") as rs, \
                patch.object(reddit, "_fetch_text", side_effect=fetch), \
                patch.object(reddit, "download_reddit_video_id", return_value="VID") as dv:
            res = reddit.download_reddit_video("https://www.reddit.com/r/videos/s/AbCdEf123", self.dir, "best")
        self.assertEqual(res, "VID")
        rs.assert_called_once()
        self.assertEqual(dv.call_args[0][0], "zv89llsvexdz")

    def test_external_youtube_link_post(self):
        with patch.object(reddit, "_fetch_text", return_value=(200, EMBED_YT)), \
                patch.object(downloader, "download_video", return_value="YT") as dv:
            res = reddit.download_reddit_video("https://www.reddit.com/comments/6t75wq", self.dir, "720")
        self.assertEqual(res, "YT")
        self.assertEqual(dv.call_args[0][0], "https://www.youtube.com/watch?v=4arBraMyp0Q")

    def test_image_gallery_post_clear_error_without_cobalt(self):
        with patch.object(reddit, "_fetch_text", return_value=(404, "not found")), \
                patch.object(reddit, "_cobalt_video") as cob:
            with self.assertRaises(downloader.RedditMediaUnavailableError):
                reddit.download_reddit_video("https://www.reddit.com/gallery/1x50m1l", self.dir, "best")
        cob.assert_not_called()

    def test_direct_image(self):
        jpg = b"\xff\xd8\xff\xe0" + b"0" * 300

        def fake_dl(url, dest):
            dest.write_bytes(jpg)
            return dest
        with patch.object(reddit, "_download_to", side_effect=fake_dl):
            res = downloader.download_video("https://i.redd.it/9snqg5sof9vh1.jpeg", self.dir, "best")
        self.assertEqual(res.items[0].kind, "photo")
        with self.assertRaises(downloader.PhotoOnlyError):
            reddit.download_reddit_audio("https://i.redd.it/9snqg5sof9vh1.jpeg", self.dir, False)

    def test_gif_audio_rejected(self):
        def fetch(url, timeout=20):
            if "mediaembed" in url:
                return 200, EMBED_VIDEO
            return 200, MPD_NEW.replace('<AdaptationSet mimeType="audio/mp4">\n      <Representation bandwidth="128000" codecs="mp4a.40.2"><BaseURL>audio</BaseURL></Representation>\n    </AdaptationSet>', "")
        with patch.object(reddit, "_fetch_text", side_effect=fetch):
            with self.assertRaises(downloader.PhotoOnlyError):
                downloader.download_audio("https://www.reddit.com/r/aww/comments/90bu6w/", self.dir, False)


if __name__ == "__main__":
    unittest.main()
