"""Tests for Facebook (Reels/videos) and Pinterest (videos/GIFs/images) support."""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["TELEGRAM_API_ID"] = "12345"
os.environ["TELEGRAM_API_HASH"] = "dummyhash"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest  # noqa: E402
import urllib.request  # noqa: E402

from app import downloader, fb_pinterest as fp, handlers  # noqa: E402
from app.config import AUTO_DELETE_SECONDS  # noqa: E402
from app.i18n import busy_message, platform_key_for_url, t, user_delivery_caption  # noqa: E402
from app.keyboards import PLATFORM_CUSTOM_EMOJI, PLATFORM_ORDER, platform_keyboard  # noqa: E402
from app.storage import PLATFORMS  # noqa: E402

FB_EMOJI = "5873157521451000810"
PIN_EMOJI = "5875500997341617723"
ARCHIVE = -1005911960638


class UrlDetectionTests(unittest.TestCase):
    def test_facebook_urls(self):
        for url in (
            "https://www.facebook.com/reel/1195289147628387",
            "https://m.facebook.com/watch/?v=647537299265662",
            "https://web.facebook.com/someone/videos/123/",
            "https://facebook.com/share/r/1AbCdEf/",
            "https://www.facebook.com/share/v/1AbCdEf/",
            "https://fb.watch/abcDEF123/",
            "https://fb.com/watch/?v=1",
            "https://www.facebook.com/watch/?v=647537299265662",
        ):
            self.assertTrue(fp.is_facebook_url(url), url)
        for url in ("https://notfacebook.com/reel/1", "https://www.youtube.com/watch?v=x",
                    "https://www.instagram.com/reel/abc/", "https://facebook.com.evil.org/x"):
            self.assertFalse(fp.is_facebook_url(url), url)

    def test_pinterest_urls_and_regional_domains(self):
        for url in (
            "https://www.pinterest.com/pin/664281013778109217/",
            "https://pin.it/7CJqZtV",
            "https://pinterest.co.uk/pin/123/",
            "https://pinterest.de/pin/abc--123/",
            "https://pinterest.fr/pin/123/",
            "https://jp.pinterest.com/pin/123/",
            "https://www.pinterest.ca/pin/123/",
            "https://br.pinterest.com/pin/123/",
            "https://pinterest.com.au/pin/123/",
            "https://pinterest.com.mx/pin/123/",
        ):
            self.assertTrue(fp.is_pinterest_url(url), url)
        for url in ("https://notpinterest.com/pin/1", "https://pinterest.com.evil.com/pin/1",
                    "https://www.pinterest.example.org/pin/1", "https://pin.it.evil.com/x"):
            self.assertFalse(fp.is_pinterest_url(url), url)

    def test_pin_id_extraction(self):
        self.assertEqual(fp.pinterest_pin_id("https://www.pinterest.com/pin/664281013778109217/"), "664281013778109217")
        self.assertEqual(fp.pinterest_pin_id("https://pinterest.de/pin/origami-ideas--664281013778109217/"), "664281013778109217")
        self.assertEqual(fp.pinterest_pin_id("https://www.pinterest.com/pin/419960734012266388/sent/?invite_code=x"), "419960734012266388")
        self.assertIsNone(fp.pinterest_pin_id("https://www.pinterest.com/nasa/"))

    def test_pin_it_redirect_resolution(self):
        final = "https://www.pinterest.com/pin/419960734012266388/sent/?invite_code=abc&sender=1"
        with patch.object(fp, "_follow_redirects", return_value=final) as fr:
            self.assertEqual(fp.resolve_pinterest_url("https://pin.it/7CJqZtV"),
                             "https://www.pinterest.com/pin/419960734012266388/")
            fr.assert_called_once()

    def test_pin_it_redirect_failure_keeps_url(self):
        with patch.object(fp, "_follow_redirects", side_effect=OSError("offline")):
            self.assertEqual(fp.resolve_pinterest_url("https://pin.it/7CJqZtV"), "https://pin.it/7CJqZtV")

    def test_regional_normalization(self):
        self.assertEqual(fp.resolve_pinterest_url("https://pinterest.co.uk/pin/slug--664281013778109217/?utm_source=x"),
                         "https://www.pinterest.com/pin/664281013778109217/")
        self.assertEqual(fp.resolve_pinterest_url("https://jp.pinterest.com/pin/123/"),
                         "https://www.pinterest.com/pin/123/")

    def test_facebook_short_link_resolution(self):
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def geturl(self):
                return "https://www.facebook.com/reel/1195289147628387"
        with patch.object(urllib.request.OpenerDirector, "open", return_value=_Resp()):
            self.assertEqual(fp.resolve_facebook_url("https://fb.watch/abcDEF/"),
                             "https://www.facebook.com/reel/1195289147628387")
        with patch.object(fp, "_follow_redirects") as fr:
            self.assertEqual(fp.resolve_facebook_url("https://www.facebook.com/reel/1195289147628387"),
                             "https://www.facebook.com/reel/1195289147628387")
            fr.assert_not_called()

    def test_extract_url_from_message(self):
        self.assertEqual(handlers.extract_url("ببین https://fb.watch/abcDEF/ عالیه"), "https://fb.watch/abcDEF/")
        self.assertEqual(handlers.extract_url("https://pin.it/7CJqZtV"), "https://pin.it/7CJqZtV")


class BusyMessageTests(unittest.TestCase):
    def test_facebook_busy(self):
        for url in ("https://www.facebook.com/reel/1", "https://fb.watch/x/", "https://m.facebook.com/watch/?v=1"):
            self.assertEqual(platform_key_for_url(url), "facebook", url)
            self.assertIn("فیسبوک", busy_message("fa", url))
            self.assertIn("Facebook", busy_message("en", url))
            self.assertNotIn("یوتیوب", busy_message("fa", url))

    def test_pinterest_busy(self):
        for url in ("https://pin.it/x", "https://www.pinterest.com/pin/1/", "https://pinterest.co.uk/pin/1/",
                    "https://jp.pinterest.com/pin/1/"):
            self.assertEqual(platform_key_for_url(url), "pinterest", url)
            self.assertIn("پینترست", busy_message("fa", url))
            self.assertIn("Pinterest", busy_message("en", url))

    def test_existing_platforms_unchanged(self):
        self.assertEqual(platform_key_for_url("https://youtu.be/x"), "youtube")
        self.assertEqual(platform_key_for_url("https://open.spotify.com/track/x"), "spotify")


class MenuTests(unittest.TestCase):
    def _buttons(self, lang):
        return [b for row in platform_keyboard(lang).inline_keyboard for b in row]

    def test_buttons_fa_en(self):
        self.assertIn("facebook", PLATFORM_ORDER)
        self.assertIn("pinterest", PLATFORM_ORDER)
        self.assertIn("facebook", PLATFORMS)
        self.assertIn("pinterest", PLATFORMS)
        for lang, fb, pin in (("fa", "فیسبوک", "پینترست"), ("en", "Facebook", "Pinterest")):
            buttons = self._buttons(lang)
            f = [b for b in buttons if b.callback_data == "plat:facebook"]
            p = [b for b in buttons if b.callback_data == "plat:pinterest"]
            self.assertEqual(len(f), 1, lang)
            self.assertEqual(len(p), 1, lang)
            self.assertEqual(f[0].text, fb)
            self.assertEqual(p[0].text, pin)
            self.assertEqual(f[0].icon_custom_emoji_id, FB_EMOJI)
            self.assertEqual(p[0].icon_custom_emoji_id, PIN_EMOJI)
            self.assertEqual(PLATFORM_CUSTOM_EMOJI["facebook"], FB_EMOJI)
            self.assertEqual(PLATFORM_CUSTOM_EMOJI["pinterest"], PIN_EMOJI)

    def test_two_column_grid(self):
        rows = platform_keyboard("fa").inline_keyboard
        platform_rows = [r for r in rows if any((b.callback_data or "").startswith("plat:") for b in r)]
        self.assertEqual(len(PLATFORM_ORDER), 9)
        self.assertTrue(all(len(r) <= 2 for r in platform_rows))
        # Spotify paired with Facebook, Pinterest on the last platform row
        pair = [b.callback_data for b in platform_rows[3]]
        self.assertEqual(pair, ["plat:spotify", "plat:facebook"])
        self.assertEqual([b.callback_data for b in platform_rows[4]], ["plat:pinterest"])
        tail = [[b.callback_data for b in r] for r in rows[len(platform_rows):]]
        self.assertEqual(tail, [["support:open", "menu:lang"], ["menu:lang"]])

    def test_support_and_language_share_one_row(self):
        for lang, support, change, back in (
            ("fa", "پشتیبانی", "تغییر زبان", "بازگشت"),
            ("en", "Support", "Change Language", "Back"),
        ):
            rows = platform_keyboard(lang).inline_keyboard
            shared = [r for r in rows if any(b.callback_data == "support:open" for b in r)]
            self.assertEqual(len(shared), 1, lang)
            self.assertEqual([b.callback_data for b in shared[0]], ["support:open", "menu:lang"], lang)
            self.assertIn(support, shared[0][0].text, lang)
            self.assertEqual(shared[0][1].text, change, lang)
            # Change Language appears once, next to Support, not on its own row
            self.assertEqual(sum(b.text == change for r in rows for b in r), 1, lang)
            self.assertEqual(len(rows[-1]), 1, lang)
            self.assertEqual(rows[-1][0].callback_data, "menu:lang", lang)
            self.assertEqual(rows[-1][0].text, back, lang)

    def test_prompts_exist(self):
        for lang in ("fa", "en"):
            for p in ("facebook", "pinterest"):
                self.assertIn(t(lang, f"plat_{p}"), t(lang, "send_link_prompt", platform=t(lang, f"plat_{p}")))


IMAGE_PIN = {
    "id": "111", "title": "Image pin", "is_video": False,
    "images": {"orig": {"url": "https://i.pinimg.com/originals/aa/bb/cc/aabbcc.jpg", "width": 1000, "height": 1500}},
    "videos": None,
}
GIF_PIN = {
    "id": "222", "title": "GIF pin",
    "images": {"orig": {"url": "https://i.pinimg.com/originals/dd/ee/ff/ddeeff.gif"}},
}
VIDEO_PIN = {
    "id": "333", "title": "Video pin",
    "images": {"orig": {"url": "https://i.pinimg.com/originals/11/22/33/112233.jpg"}},
    "videos": {"video_list": {
        "V_720P": {"url": "https://v1.pinimg.com/videos/mc/720p/11/22/33/112233.mp4", "width": 720, "height": 1280},
        "V_480P": {"url": "https://v1.pinimg.com/videos/mc/480p/11/22/33/112233.mp4", "width": 480, "height": 854},
        "V_HLSV4": {"url": "https://v1.pinimg.com/videos/mc/hls/11/22/33/112233.m3u8", "width": 720, "height": 1280},
    }},
}
STORY_PIN = {
    "id": "444", "title": "Story pin",
    "images": {"orig": {"url": "https://i.pinimg.com/originals/44/44/44/444444.jpg"}},
    "story_pin_data": {"pages": [{"blocks": [{"video": {"video_list": {
        "V_EXP7": {"url": "https://v1.pinimg.com/videos/mc/720p/44/44/44/444444.mp4", "height": 1138},
    }}}]}]},
}
CAROUSEL_PIN = {
    "id": "555", "title": "Carousel",
    "images": {"orig": {"url": "https://i.pinimg.com/originals/55/55/55/555555.jpg"}},
    "carousel_data": {"carousel_slots": [
        {"images": {"orig": {"url": "https://i.pinimg.com/originals/a1/a1/a1/a1.jpg"}}},
        {"images": {"orig": {"url": "https://i.pinimg.com/originals/b2/b2/b2/b2.jpg"}}},
    ]},
}


def _fake_download_to(payload_by_ext):
    def fake(url, dest, referer=""):
        ext = url.rsplit(".", 1)[-1].lower()
        dest.write_bytes(payload_by_ext.get(ext, b"\x00" * 200))
        return dest
    return fake


JPG = b"\xff\xd8\xff\xe0" + b"j" * 500
GIF_BYTES = None  # filled in setUpModule
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"m" * 500


def setUpModule():
    global GIF_BYTES
    import subprocess
    d = Path(tempfile.mkdtemp())
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=5",
                    "-t", "1", str(d / "a.gif")], check=True)
    GIF_BYTES = (d / "a.gif").read_bytes()


class PinterestExtractionTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_image_pin_high_res_original(self):
        calls = []
        fake = _fake_download_to({"jpg": JPG})

        def dl(url, dest, referer=""):
            calls.append(url)
            return fake(url, dest)
        with patch.object(fp, "_pin_api", return_value=IMAGE_PIN), patch.object(fp, "_download_to", side_effect=dl):
            res = fp.download_pinterest_video("https://pinterest.de/pin/111/", self.dir, "best")
        self.assertTrue(res.photos_only)
        self.assertEqual(res.items[0].path.suffix, ".jpg")
        self.assertEqual(calls, ["https://i.pinimg.com/originals/aa/bb/cc/aabbcc.jpg"])
        self.assertEqual(res.title, "Image pin")

    def test_gif_pin_becomes_mp4_video(self):
        with patch.object(fp, "_pin_api", return_value=GIF_PIN), \
                patch.object(fp, "_download_to", side_effect=_fake_download_to({"gif": GIF_BYTES})):
            res = fp.download_pinterest_video("https://www.pinterest.com/pin/222/", self.dir, "best")
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0].kind, "video")
        self.assertEqual(res.items[0].path.suffix, ".mp4")
        self.assertIn(res.items[0].path.suffix, downloader.VIDEO_EXTS)

    def test_video_pin_quality_selection(self):
        calls = []

        def dl(url, dest, referer=""):
            calls.append(url)
            dest.write_bytes(MP4)
            return dest
        with patch.object(fp, "_pin_api", return_value=VIDEO_PIN), patch.object(fp, "_download_to", side_effect=dl):
            res = fp.download_pinterest_video("https://www.pinterest.com/pin/333/", self.dir, "480")
            self.assertEqual(res.items[0].kind, "video")
            res2 = fp.download_pinterest_video("https://jp.pinterest.com/pin/333/", self.dir, "best")
        self.assertIn("/480p/", calls[0])
        self.assertIn("/720p/", calls[1])
        self.assertEqual(res2.items[0].kind, "video")

    def test_story_pin_video(self):
        with patch.object(fp, "_pin_api", return_value=STORY_PIN), \
                patch.object(fp, "_download_to", side_effect=_fake_download_to({"mp4": MP4})):
            res = fp.download_pinterest_video("https://www.pinterest.com/pin/444/", self.dir, "1080")
        self.assertEqual(res.items[0].kind, "video")

    def test_carousel_pin_album(self):
        with patch.object(fp, "_pin_api", return_value=CAROUSEL_PIN), \
                patch.object(fp, "_download_to", side_effect=_fake_download_to({"jpg": JPG})):
            res = fp.download_pinterest_video("https://www.pinterest.com/pin/555/", self.dir, "best")
        self.assertEqual(len(res.items), 2)
        self.assertTrue(res.photos_only)

    def test_html_fallback_when_api_fails(self):
        page = ('<html><head><meta content="https://i.pinimg.com/736x/aa/bb/cc/aabbcc.jpg" property="og:image"/>'
                '<script type="application/ld+json">{"image":"https://i.pinimg.com/originals/aa/bb/cc/aabbcc.jpg"}</script>'
                '</head></html>')
        with patch.object(fp, "_pin_api", return_value=None), \
                patch.object(fp, "_fetch", return_value=("u", page.encode())):
            info = fp._pinterest_media("https://www.pinterest.com/pin/111/")
        self.assertEqual(info["images"][0], "https://i.pinimg.com/originals/aa/bb/cc/aabbcc.jpg")
        self.assertEqual(info["videos"], [])

    def test_video_pin_falls_back_to_cobalt(self):
        cobalt_file = self.dir / "cobalt.mp4"
        cobalt_file.write_bytes(MP4)
        with patch.object(fp, "_pin_api", return_value=VIDEO_PIN), \
                patch.object(fp, "_download_to", side_effect=OSError("cdn down")), \
                patch.object(fp, "_facebook_ydl_video", side_effect=RuntimeError("yt-dlp failed")), \
                patch.object(downloader, "_cobalt_video_with_stepdown", return_value=(cobalt_file, "Cobalt title")) as cb:
            res = downloader.download_video("https://www.pinterest.com/pin/333/", self.dir, "720")
        self.assertEqual(res.items[0].kind, "video")
        cb.assert_called_once()

    def test_image_pin_audio_request_is_photo_only(self):
        with patch.object(fp, "_pin_api", return_value=IMAGE_PIN), \
                patch.object(fp, "_download_to", side_effect=_fake_download_to({"jpg": JPG})):
            with self.assertRaises(downloader.PhotoOnlyError):
                downloader.download_audio("https://www.pinterest.com/pin/111/", self.dir, False)

    def test_dispatch_routes_pinterest(self):
        with patch.object(fp, "download_pinterest_video", return_value="PIN") as m:
            self.assertEqual(downloader._download_video_impl("https://pin.it/abc", self.dir, "best"), "PIN")
            m.assert_called_once()


class FacebookDownloadTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_dispatch_routes_facebook(self):
        with patch.object(fp, "download_facebook_video", return_value="FB") as m:
            self.assertEqual(downloader._download_video_impl("https://fb.watch/abc/", self.dir, "720"), "FB")
            m.assert_called_once()
        with patch.object(fp, "download_facebook_audio", return_value=("a.mp3", "t")) as m:
            self.assertEqual(downloader._download_audio_impl("https://www.facebook.com/reel/1", self.dir, False), ("a.mp3", "t"))
            m.assert_called_once()

    def test_ytdlp_success(self):
        result = downloader.DownloadResult([downloader.MediaItem(self.dir / "v.mp4", "video")], "FB title")
        with patch.object(fp, "resolve_facebook_url", side_effect=lambda u: u), \
                patch.object(fp, "_facebook_ydl_video", return_value=result) as y, \
                patch.object(downloader, "_cobalt_video_with_stepdown") as cb:
            res = fp.download_facebook_video("https://www.facebook.com/reel/1", self.dir, "1080")
        self.assertIs(res, result)
        self.assertEqual(y.call_args[0][2], "1080")
        cb.assert_not_called()

    def test_cobalt_fallback_when_ytdlp_fails(self):
        cobalt_file = self.dir / "c.mp4"
        cobalt_file.write_bytes(MP4)
        with patch.object(fp, "resolve_facebook_url", side_effect=lambda u: u), \
                patch.object(fp, "_facebook_ydl_video", side_effect=RuntimeError("Cannot parse data")), \
                patch.object(downloader, "_cobalt_video_with_stepdown", return_value=(cobalt_file, "t")) as cb:
            res = fp.download_facebook_video("https://www.facebook.com/reel/1", self.dir, "720")
        self.assertEqual(res.items[0].kind, "video")
        cb.assert_called_once()

    def test_quality_format_strings(self):
        # منوی جدید: فقط ۳۶۰p و کیفیت اصلی؛ 480 قدیمی به ۳۶۰ و 720/1080 به کیفیت اصلی نگاشت می‌شوند
        for q in ("360", "480"):
            fmt = downloader._build_video_format(q)
            self.assertIn("height<=360", fmt)
            self.assertIn("width<=360", fmt)
            self.assertIn("worstvideo", fmt)
        for q in ("best", "720", "1080"):
            self.assertNotIn("<=360", downloader._build_video_format(q))
            self.assertIn("bestvideo", downloader._build_video_format(q))


# ---------------- integration: queue, archive mirroring, auto-delete ----------------
class FakeBot:
    id = 777000111

    def __init__(self):
        self.copies, self.videos, self.photos, self.deleted = [], [], [], []
        self._next = 9000

    def _new(self):
        self._next += 1
        return self._next

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        mid = self._new()
        self.copies.append(dict(chat_id=chat_id, from_chat_id=from_chat_id, caption=caption, new_id=mid))
        return SimpleNamespace(message_id=mid)

    async def send_video(self, chat_id, video, caption=None, **kw):
        mid = self._new()
        self.videos.append((chat_id, caption, mid))
        return SimpleNamespace(video=SimpleNamespace(file_id=f"VID{mid}"), message_id=mid)

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        mid = self._new()
        self.photos.append((chat_id, caption, mid))
        return SimpleNamespace(photo=[SimpleNamespace(file_id=f"PH{mid}")], message_id=mid)

    async def send_document(self, chat_id, document, caption=None, **kw):
        return SimpleNamespace(document=SimpleNamespace(file_id="DOC"), message_id=self._new())

    async def send_chat_action(self, **kw):
        return True

    async def send_message(self, chat_id, text, **kw):
        return SimpleNamespace(message_id=self._new())

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True


class FakeQuery:
    def __init__(self, chat_id):
        self.message = SimpleNamespace(chat_id=chat_id, delete=self._delete)
        self.from_user = SimpleNamespace(id=chat_id, username="tester", full_name="Test User")
        self.edits = []

    async def _delete(self):
        return None

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)


class IntegrationTests(unittest.TestCase):
    def test_facebook_and_pinterest_flow(self):
        bot = FakeBot()
        ctx = SimpleNamespace(bot=bot)
        handlers._runtime_archive_channel_id = ARCHIVE
        queue_urls = []
        real_acquire = handlers._queue_acquire_turn

        async def spy_acquire(query, context, lang, url, cache_key):
            queue_urls.append(url)
            return await real_acquire(query, context, lang, url, cache_key)
        handlers._queue_acquire_turn = spy_acquire
        handlers.probe_media = lambda p: {}

        def fake_dl(url, output_dir, quality, user_id=None):
            if "pin/111" in url:
                p = Path(output_dir) / "p.jpg"
                p.write_bytes(JPG)
                return downloader.DownloadResult([downloader.MediaItem(p, "photo")], "img")
            p = Path(output_dir) / "v.mp4"
            p.write_bytes(MP4)
            return downloader.DownloadResult([downloader.MediaItem(p, "video")], "vid")
        handlers.download_video = fake_dl

        try:
            fb = "https://www.facebook.com/reel/999000111"
            q1 = FakeQuery(6101)
            asyncio.run(handlers._process_download(q1, ctx, fb, "video", "720", "fa"))
            self.assertTrue(bot.videos and bot.videos[-1][0] == 6101)
            self.assertEqual(bot.videos[-1][1], user_delivery_caption("fa"))
            self.assertIn("Saved Messages", bot.videos[-1][1])
            fb_mid = bot.videos[-1][2]
            self.assertIn((6101, fb_mid), handlers._AUTO_DELETE_PENDING)
            due = handlers._AUTO_DELETE_PENDING[(6101, fb_mid)]
            self.assertEqual(AUTO_DELETE_SECONDS, 180)
            self.assertTrue(150 < due - time.time() <= 180, due - time.time())
            mirrors = [c for c in bot.copies if c["chat_id"] == ARCHIVE and c["from_chat_id"] == 6101]
            self.assertEqual(len(mirrors), 1)
            self.assertIn("@tester", mirrors[0]["caption"])
            self.assertNotIn("@tester", bot.videos[-1][1])

            pin_img = "https://www.pinterest.com/pin/111/"
            asyncio.run(handlers._process_download(FakeQuery(6102), ctx, pin_img, "video", "best", "en"))
            self.assertTrue(bot.photos and bot.photos[-1][0] == 6102)
            self.assertEqual(bot.photos[-1][1], user_delivery_caption("en"))
            self.assertIn((6102, bot.photos[-1][2]), handlers._AUTO_DELETE_PENDING)
            pm = [c for c in bot.copies if c["chat_id"] == ARCHIVE and c["from_chat_id"] == 6102]
            self.assertEqual(len(pm), 1)
            self.assertIn("ID: 6102", pm[0]["caption"])

            pin_vid = "https://pin.it/vidcase"
            asyncio.run(handlers._process_download(FakeQuery(6103), ctx, pin_vid, "video", "480", "fa"))
            self.assertEqual(bot.videos[-1][0], 6103)
            self.assertIn((6103, bot.videos[-1][2]), handlers._AUTO_DELETE_PENDING)

            self.assertEqual(queue_urls, [fb, pin_img, pin_vid])
            self.assertFalse(any(c == ARCHIVE for c, _ in handlers._AUTO_DELETE_PENDING))
        finally:
            handlers._queue_acquire_turn = real_acquire


# ---------------- Pinterest skips the format/quality picker and downloads directly ----------------
class LinkMsg:
    def __init__(self, chat_id, text):
        self.chat_id = chat_id
        self.message_id = 11
        self.text = text
        self.replies = []

    async def reply_text(self, text, **kw):
        status = StatusMsg(self.chat_id, text)
        self.replies.append((text, kw, status))
        return status


class StatusMsg:
    _next = 300

    def __init__(self, chat_id, text):
        StatusMsg._next += 1
        self.chat_id = chat_id
        self.message_id = StatusMsg._next
        self.text = text
        self.edits = []
        self.markups = []
        self.deleted = False

    async def edit_text(self, text, **kw):
        self.text = text
        self.edits.append(text)
        self.markups.append(kw.get("reply_markup"))
        return self

    async def edit_message_text(self, text, **kw):
        return await self.edit_text(text, **kw)

    async def reply_text(self, text, **kw):
        return StatusMsg(self.chat_id, text)

    async def delete(self):
        self.deleted = True


class CallbackQuery:
    def __init__(self, data, message, user):
        self.data = data
        self.message = message
        self.from_user = user
        self.answers = []

    async def answer(self, *a, **kw):
        self.answers.append(a)
        return True

    async def edit_message_text(self, text, **kw):
        return await self.message.edit_text(text, **kw)


def _markup_callbacks(markup):
    if markup is None:
        return []
    return [b.callback_data or "" for row in markup.inline_keyboard for b in row]


class PinterestDirectFlowTests(unittest.TestCase):
    def setUp(self):
        self.bot = FakeBot()
        self.ctx = SimpleNamespace(bot=self.bot, user_data={})
        handlers._runtime_archive_channel_id = ARCHIVE
        handlers.probe_media = lambda p: {}
        self.downloads = []

        def fake_dl(url, output_dir, quality, user_id=None):
            self.downloads.append((url, quality))
            if "pin/111222" in url:
                p = Path(output_dir) / "p.jpg"
                p.write_bytes(JPG)
                return downloader.DownloadResult([downloader.MediaItem(p, "photo")], "img")
            p = Path(output_dir) / "v.mp4"
            p.write_bytes(MP4)
            return downloader.DownloadResult([downloader.MediaItem(p, "video")], "vid")
        handlers.download_video = fake_dl
        self._orig_member = handlers.must_join_channel

    def tearDown(self):
        handlers.must_join_channel = self._orig_member

    def _send(self, uid, text):
        msg = LinkMsg(uid, text)
        user = SimpleNamespace(id=uid, username="pinner", full_name="Pin User")
        update = SimpleNamespace(effective_message=msg, effective_user=user,
                                 effective_chat=SimpleNamespace(id=uid), callback_query=None)
        asyncio.run(handlers.handle_link_message(update, self.ctx))
        return msg

    def _assert_no_picker(self, msg):
        for _, kw, status in msg.replies:
            cbs = _markup_callbacks(kw.get("reply_markup"))
            self.assertFalse(any(c.startswith(("type:", "dl:")) for c in cbs), cbs)
            for m in status.markups:
                cbs = _markup_callbacks(m)
                self.assertFalse(any(c.startswith(("type:", "dl:")) for c in cbs), cbs)
        texts = [r[0] for r in msg.replies]
        self.assertNotIn(t("fa", "choose_type"), texts)
        self.assertNotIn(t("en", "choose_type"), texts)

    def test_pinterest_links_download_directly(self):
        async def member(context, user_id):
            return False
        handlers.must_join_channel = member
        for i, url in enumerate((
            "https://www.pinterest.com/pin/111222/",
            "https://pin.it/abc123",
            "https://pinterest.co.uk/pin/333/",
            "https://jp.pinterest.com/pin/333/",
        )):
            uid = 7100 + i
            msg = self._send(uid, url)
            self._assert_no_picker(msg)
            self.assertEqual(msg.replies[0][0], t("fa", "pinterest_starting"), url)
        self.assertEqual(len(self.downloads), 4)
        self.assertTrue(all(q == "best" for _, q in self.downloads), self.downloads)
        # image pin delivered as photo, others as video
        self.assertTrue(any(p[0] == 7100 for p in self.bot.photos), self.bot.photos)
        self.assertTrue(any(v[0] == 7101 for v in self.bot.videos))
        # auto-delete scheduled + archived
        photo_mid = [p[2] for p in self.bot.photos if p[0] == 7100][-1]
        self.assertIn((7100, photo_mid), handlers._AUTO_DELETE_PENDING)
        self.assertTrue(any(c["chat_id"] == ARCHIVE and c["from_chat_id"] == 7100 for c in self.bot.copies))

    def test_other_platforms_still_show_picker(self):
        msg = self._send(7200, "https://www.instagram.com/reel/abc/")
        self.assertEqual(msg.replies[0][0], t("fa", "choose_type"))
        cbs = _markup_callbacks(msg.replies[0][1].get("reply_markup"))
        self.assertTrue(any(c.startswith("type:video:") for c in cbs))
        msg = self._send(7201, "https://www.facebook.com/reel/123")
        self.assertEqual(msg.replies[0][0], t("fa", "choose_type"))
        msg = self._send(7202, "https://soundcloud.com/a/b")
        cbs = _markup_callbacks(msg.replies[0][1].get("reply_markup"))
        self.assertTrue(any(c.startswith("type:audio:") for c in cbs))
        self.assertEqual(self.downloads, [])

    def test_force_join_then_check_membership_downloads(self):
        state = {"must": True}

        async def member(context, user_id):
            return state["must"]
        handlers.must_join_channel = member
        uid = 7300
        url = "https://pin.it/joincheck"
        msg = self._send(uid, url)
        self._assert_no_picker(msg)
        status = msg.replies[0][2]
        self.assertEqual(status.text, t("fa", "force_join_prompt", channel=handlers.required_channel or ""))
        self.assertEqual(self.downloads, [])
        pending = handlers.flow_store.pop_pending(uid)
        self.assertIsNotNone(pending)
        self.assertEqual((pending.media_type, pending.quality), ("video", "best"))
        handlers.flow_store.set_pending(uid, pending)

        state["must"] = False
        user = SimpleNamespace(id=uid, username="pinner", full_name="Pin User")
        q = CallbackQuery("check_join", status, user)
        update = SimpleNamespace(callback_query=q, effective_user=user, effective_message=status,
                                 effective_chat=SimpleNamespace(id=uid))
        asyncio.run(handlers.handle_callback(update, self.ctx))
        self.assertEqual(self.downloads, [(url, "best")])
        self.assertTrue(any(v[0] == uid for v in self.bot.videos))

    def test_pinterest_button_prompt(self):
        for lang in ("fa", "en"):
            uid = 7400 if lang == "fa" else 7401
            handlers.lang_store.set(uid, lang)
            user = SimpleNamespace(id=uid, username="pinner", full_name="Pin User")
            status = StatusMsg(uid, "menu")
            q = CallbackQuery("plat:pinterest", status, user)
            update = SimpleNamespace(callback_query=q, effective_user=user, effective_message=status,
                                     effective_chat=SimpleNamespace(id=uid))
            asyncio.run(handlers.handle_callback(update, self.ctx))
            prompt = status.edits[-1]
            self.assertEqual(prompt, handlers.platform_prompt_texts(lang, "pinterest")[1])  # لوگوی custom emoji پینترست
            self.assertIn("Pinterest" if lang == "en" else "پینترست", prompt)
            self.assertIn("GIF", prompt)
            for bad in ("MP3", "mp3", "ویس", "Voice", "موزیک"):
                self.assertNotIn(bad, prompt, (lang, bad))
            cbs = _markup_callbacks(status.markups[-1])
            self.assertFalse(any(c.startswith(("type:", "dl:")) for c in cbs))
        # other platforms keep the generic prompt
        uid = 7402
        handlers.lang_store.set(uid, "fa")
        user = SimpleNamespace(id=uid)
        status = StatusMsg(uid, "menu")
        q = CallbackQuery("plat:facebook", status, user)
        asyncio.run(handlers.handle_callback(
            SimpleNamespace(callback_query=q, effective_user=user, effective_message=status,
                            effective_chat=SimpleNamespace(id=uid)), self.ctx))
        self.assertEqual(status.edits[-1], handlers.platform_prompt_texts("fa", "facebook")[1])  # لوگوی custom emoji فیسبوک


# ---------------- Facebook share links that hit the login wall ----------------
USER_FB_SHARE = "https://www.facebook.com/share/r/1D1eZgzFLF/?mibextid=wwXIfr"
CANON_POST = ("https://www.facebook.com/VisegradGroup24/posts/-finnish-president-alexander-stubb-says-that-"
              "the-object-shot-down-by-the-finnish/1646683774143779/")
PREVIEW_HTML = (
    '<html><head><meta property="og:type" content="video.other" />'
    '<meta property="og:url" content="https://www.facebook.com/VisegradGroup24/posts/-finnish-president-alexander-stubb-says-that-'
    'the-object-shot-down-by-the-finnish/1646683774143779/" /></head></html>'
).encode()


class FacebookShareLoginWallTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_share_link_resolves_via_preview_og_url(self):
        seen = []

        def fake_fetch(url, headers=None, timeout=25):
            seen.append((url, (headers or {}).get("User-Agent")))
            return url, PREVIEW_HTML
        with patch.object(fp, "_fetch", side_effect=fake_fetch):
            self.assertEqual(fp.resolve_facebook_url(USER_FB_SHARE), CANON_POST)
        self.assertEqual(seen[0][1], "Twitterbot/1.0")

    def test_preview_ignores_login_or_share_canonical(self):
        for bad in ("https://www.facebook.com/login/?next=x", "https://www.facebook.com/share/r/zzz/", "https://example.com/x"):
            page = f'<meta property="og:url" content="{bad}" />'.encode()
            with patch.object(fp, "_fetch", return_value=(bad, page)):
                self.assertIsNone(fp.facebook_canonical_from_preview(USER_FB_SHARE), bad)

    def test_login_wall_unwrap(self):
        login = ("https://www.facebook.com/login/?next=https%3A%2F%2Fwww.facebook.com%2Fstory.php%3Fstory_fbid%3D"
                 "1646683774143779%26id%3D100064065156890")
        self.assertEqual(fp._facebook_unwrap_login(login),
                         "https://www.facebook.com/story.php?story_fbid=1646683774143779&id=100064065156890")

    def test_share_link_falls_back_when_preview_unavailable(self):
        import urllib.error
        err = urllib.error.HTTPError(USER_FB_SHARE, 400, "Bad Request", {}, None)
        with patch.object(fp, "facebook_canonical_from_preview", return_value=None), \
                patch.object(urllib.request.OpenerDirector, "open", side_effect=err):
            self.assertEqual(fp.resolve_facebook_url(USER_FB_SHARE), USER_FB_SHARE)

    def test_download_uses_canonical_url(self):
        result = downloader.DownloadResult([downloader.MediaItem(self.dir / "v.mp4", "video")], "t")
        calls = []

        def fake_ydl(url, output_dir, quality, user_id):
            calls.append(url)
            return result
        with patch.object(fp, "resolve_facebook_url", return_value=CANON_POST), \
                patch.object(fp, "_facebook_ydl_video", side_effect=fake_ydl):
            fp.download_facebook_video(USER_FB_SHARE, self.dir, "best")
        self.assertEqual(calls, [CANON_POST])

    def test_second_chance_canonical_when_first_attempt_fails(self):
        result = downloader.DownloadResult([downloader.MediaItem(self.dir / "v.mp4", "video")], "t")
        calls = []

        def fake_ydl(url, output_dir, quality, user_id):
            calls.append(url)
            if url != CANON_POST:
                raise RuntimeError("Unsupported URL: login")
            return result
        story = "https://www.facebook.com/story.php?story_fbid=1646683774143779&id=100064065156890"
        with patch.object(fp, "resolve_facebook_url", return_value=story), \
                patch.object(fp, "facebook_canonical_from_preview", side_effect=lambda u: CANON_POST if u == USER_FB_SHARE else None), \
                patch.object(fp, "_facebook_ydl_video", side_effect=fake_ydl), \
                patch.object(downloader, "_cobalt_video_with_stepdown") as cb:
            res = fp.download_facebook_video(USER_FB_SHARE, self.dir, "720")
        self.assertIs(res, result)
        self.assertEqual(calls, [story, CANON_POST])
        cb.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
