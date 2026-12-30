import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import downloader, handlers

YT = "https://youtu.be/VEQAq3W89dE"
DEFAULT = [240, 360, 480, 720, 1080]


def fail():
    raise RuntimeError("unavailable")


class QualityLookupTests(unittest.TestCase):
    def setUp(self):
        downloader._YT_QUALITY_CACHE.clear()

    def tearDown(self):
        downloader._YT_QUALITY_CACHE.clear()

    def test_all_failed_returns_standard_list_and_markup(self):
        tiers = [[("innertube", "a", fail)], [("ytdlp", "b", fail)], [("proxy", "c", fail)]]
        with patch.object(downloader, "_youtube_lookup_tiers", return_value=tiers),                 patch.object(handlers, "youtube_quality_keyboard", side_effect=lambda token, lang, heights: heights):
            info = downloader.youtube_available_qualities(YT)
            self.assertEqual(info["heights"], DEFAULT)
            self.assertEqual(info["source"], "default")
            self.assertEqual(asyncio.run(handlers._quality_markup("t", "fa", YT)), DEFAULT)

    def test_handler_timeout_returns_standard_list(self):
        with patch.object(handlers, "youtube_available_qualities", side_effect=TimeoutError),                 patch.object(handlers, "youtube_quality_keyboard", side_effect=lambda token, lang, heights: heights):
            self.assertEqual(asyncio.run(handlers._quality_markup("t", "fa", YT)), DEFAULT)

    def test_later_source_succeeds_and_is_cached(self):
        tiers = [[("innertube", "a", fail)], [("piped", "b", lambda: ([144, 240, 1440], {}))]]
        with patch.object(downloader, "_youtube_lookup_tiers", return_value=tiers):
            info = downloader.youtube_available_qualities(YT)
            self.assertEqual(info["heights"], [144, 240, 1440])
            self.assertEqual(info["source"], "piped")
            self.assertEqual(downloader.youtube_available_qualities(YT)["source"], "cache")

    def test_hung_source_does_not_hang_menu(self):
        release = threading.Event()
        def hung():
            release.wait(3)
            return [360], {}
        tiers = [[("innertube", "a", hung)]]
        try:
            with patch.object(downloader, "_youtube_lookup_tiers", return_value=tiers):
                t0 = time.monotonic()
                info = downloader.youtube_available_qualities(YT, timeout=0.5)
                self.assertLess(time.monotonic() - t0, 1.5)
                self.assertEqual(info["heights"], DEFAULT)
                release.set()
                state = downloader._YT_LOOKUP_RUNNING.get("VEQAq3W89dE")
                if state:
                    state["done"].wait(2)
        finally:
            release.set()

    def test_innertube_parses_real_quality_labels(self):
        data = {"videoDetails": {"lengthSeconds": "10"}, "streamingData": {"adaptiveFormats": [
            {"mimeType": "video/webm", "qualityLabel": "1440p60", "bitrate": 1000},
            {"mimeType": "video/mp4", "qualityLabel": "360p", "bitrate": 100},
            {"mimeType": "audio/mp4", "bitrate": 100},
        ]}}
        with patch.object(downloader, "_lookup_json", return_value=data) as call:
            heights, _ = downloader._qualities_from_innertube("VEQAq3W89dE", "android")
        self.assertEqual(heights, [360, 1440])
        self.assertTrue(call.call_args[0][0].startswith("https://www.youtube.com/youtubei/v1/player"))

    def test_piped_parser(self):
        with patch.object(downloader, "_lookup_json", return_value={"videoStreams": [{"quality": "720p"}, {"quality": "144p"}]}):
            self.assertEqual(downloader._qualities_from_piped("https://api.piped.private.coffee", "VEQAq3W89dE")[0], [144, 720])

    def test_lookup_hosts_are_public_and_user_allowlist_unchanged(self):
        from app.security import is_public_http_url
        hosts = ["https://www.youtube.com/youtubei/v1/player", "https://youtubei.googleapis.com/youtubei/v1/player"]
        hosts += list(downloader._INVIDIOUS_DEFAULTS) + list(downloader._YT_LOOKUP_PIPED)
        for u in hosts:
            downloader._check_lookup_url(u, {downloader.urllib.parse.urlsplit(u).hostname})
            self.assertTrue(is_public_http_url(u))
        for u in ["http://www.youtube.com/", "https://127.0.0.1/", "https://localhost/", "https://10.0.0.1/", "https://example.com/"]:
            with self.assertRaises(ValueError):
                downloader._check_lookup_url(u, {"www.youtube.com"})
        self.assertTrue(downloader.is_supported_platform_url(YT))
        for u in list(downloader._INVIDIOUS_DEFAULTS) + list(downloader._YT_LOOKUP_PIPED):
            self.assertFalse(downloader.is_supported_platform_url(u + "/watch?v=VEQAq3W89dE"))
        data = downloader.normalize_video_quality("720", youtube=True)
        self.assertEqual(data, "720")
        from app.security import valid_callback_data
        for h in DEFAULT:
            self.assertTrue(valid_callback_data(f"dl:video:{h}:abc"))

    def test_closest_lower_quality(self):
        downloader._yt_quality_ctx.youtube = True
        try:
            formats = [{"format_id": str(h), "width": h * 16 // 9, "height": h, "vcodec": "avc1", "acodec": "aac", "ext": "mp4"} for h in (144, 360, 1080)]
            for chosen, expected in [(144, 144), (240, 144), (360, 360), (720, 360), (1080, 1080)]:
                selected = list(downloader._build_video_format(str(chosen))({"formats": formats}))
                self.assertEqual(selected[0]["height"], expected)
            inv = {"adaptiveFormats": [
                {"type": 'video/mp4; codecs="avc1.4d401e"', "qualityLabel": f"{h}p", "url": f"https://inv/{h}"}
                for h in (144, 360, 1080)
            ]}
            self.assertEqual(downloader._inv_video_candidates(inv, "720")[0]["qualityLabel"], "360p")
            self.assertEqual(downloader._inv_video_candidates(inv, "240")[0]["qualityLabel"], "144p")
        finally:
            downloader._yt_quality_ctx.youtube = False


class EmptyCobaltTests(unittest.TestCase):
    def setUp(self):
        downloader._cobalt_host_cooldown_until.clear()
        downloader._cobalt_host_bad.clear()
        downloader._invidious_bad_until.clear()

    def test_empty_file_retries_alternate_codec_same_quality(self):
        payloads = []
        def fake(api, payload, dest, need_video, allow_picker):
            payloads.append(dict(payload))
            if len(payloads) == 1:
                raise RuntimeError("bridge returned an empty file")
            dest.write_bytes(b"x" * 4096)
            return "Title"
        with patch.object(downloader, "_ordered_cobalt_apis", return_value=("https://cobalt-a.example",)),                 patch.object(downloader, "_COBALT_BACKOFF", (0, 0)),                 patch.object(downloader, "_cobalt_try_one", side_effect=fake):
            path, _ = downloader._cobalt_fetch(YT, Path(tempfile.mkdtemp()), "video", "720")
        self.assertTrue(path.is_file())
        self.assertEqual([p["youtubeVideoCodec"] for p in payloads], ["h264", "vp9"])
        self.assertEqual([p["videoQuality"] for p in payloads], ["720", "720"])

    def test_empty_cobalt_continues_to_proxied_invidious(self):
        out = Path(tempfile.mkdtemp())
        success = downloader._single(out / "ok.mp4", "proxied")
        calls = []
        def inv(url, output_dir, quality):
            proxy = getattr(downloader._inv_proxy_tls, "proxy", None)
            calls.append((proxy, quality))
            return success if proxy else None
        def cobalt(*a, **k):
            raise RuntimeError("cobalt bridge failed: bridge returned an empty file")
        def private_fail(*a, **k):
            raise RuntimeError("proxy failed")
        with patch.object(downloader, "_yt_skip_direct", return_value=True),                 patch.object(downloader, "_cobalt_fetch", side_effect=cobalt),                 patch.object(downloader, "_configured_proxies", return_value=[]),                 patch.object(downloader, "_invidious_video", side_effect=inv),                 patch.object(downloader, "_candidate_free_proxies", return_value=["http://8.8.8.8:8080"]),                 patch.object(downloader, "_qualities_invidious_proxy_probe"),                 patch.object(downloader, "_remember_proxy"):
            res = downloader._youtube_offip_video(YT, out, "720", {}, private_fail)
        self.assertEqual(res.title, "proxied")
        self.assertEqual(calls[-1], ("http://8.8.8.8:8080", "720"))
        self.assertIsNone(downloader._inv_proxy_tls.proxy)

    def test_proxied_invidious_ignores_direct_cooldown(self):
        downloader._invidious_bad_until["yt.chocolatemoo53.com"] = time.time() + 100
        seen = []
        def get(api, vid):
            seen.append(api)
            raise RuntimeError("no")
        with patch.object(downloader, "_invidious_get_json", side_effect=get):
            downloader._invidious_video(YT, Path(tempfile.mkdtemp()), "360")
            self.assertNotIn("https://yt.chocolatemoo53.com", seen)
            self.assertIn("https://yt.omada.cafe", seen)
            seen.clear()
            downloader._inv_proxy_tls.proxy = "http://8.8.8.8:8080"
            try:
                downloader._invidious_video(YT, Path(tempfile.mkdtemp()), "360")
            finally:
                downloader._inv_proxy_tls.proxy = None
            self.assertIn("https://yt.chocolatemoo53.com", seen)
        downloader._invidious_bad_until.clear()


class CompactMenuTests(unittest.TestCase):
    def qualities(self, kb):
        for row in kb.inline_keyboard:
            self.assertLessEqual(len(row), 3)
        return [b.callback_data.split(":")[2] for row in kb.inline_keyboard for b in row
                if (b.callback_data or "").startswith("dl:video:")]

    def menu(self, heights):
        with patch.object(handlers, "youtube_available_qualities", return_value={"heights": heights, "sizes": {}, "source": "invidious"}):
            return asyncio.run(handlers._quality_markup("t", "fa", YT))

    def test_full_menu_has_six_buttons_in_two_rows(self):
        kb = self.menu([144, 240, 360, 480, 720, 1080, 1440, 2160])
        self.assertEqual(self.qualities(kb), ["best", "240", "360", "480", "720", "1080"])
        self.assertEqual([len(row) for row in kb.inline_keyboard[:2]], [3, 3])

    def test_menu_shows_only_available_allowed_qualities(self):
        self.assertEqual(self.qualities(self.menu([144, 240, 720, 2160])), ["best", "240", "720"])
        self.assertEqual(self.qualities(self.menu([144])), ["best"])

    def test_fallback_menu(self):
        with patch.object(handlers, "youtube_available_qualities", side_effect=TimeoutError):
            kb = asyncio.run(handlers._quality_markup("t", "fa", YT))
        self.assertEqual(self.qualities(kb), ["best", "240", "360", "480", "720", "1080"])

    def test_old_callbacks_are_mapped(self):
        from app.security import valid_callback_data
        for old, new in [("144", "240"), ("1440", "best"), ("2160", "best"), ("240", "240"), ("1080", "1080")]:
            self.assertTrue(valid_callback_data(f"dl:video:{old}:abc"))
            self.assertEqual(downloader.normalize_video_quality(old, youtube=True), new)


if __name__ == "__main__":
    unittest.main(verbosity=2)
