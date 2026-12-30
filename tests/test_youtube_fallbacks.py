"""YouTube hardening: fast Cobalt failover, host cooldown, Invidious fallback layer, direct yt-dlp last resort."""
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import downloader  # noqa: E402

YT = "https://youtu.be/zlwdwQhfTPk"
A = "https://cobalt-a.example"
B = "https://cobalt-b.example"


def _reset():
    downloader._cobalt_host_cooldown_until.clear()
    downloader._cobalt_host_bad.clear()
    downloader._invidious_bad_until.clear()


class CobaltFailoverTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.calls = []
        self.p_apis = patch.object(downloader, "_ordered_cobalt_apis", return_value=(A, B))
        self.p_apis.start()
        self.p_backoff = patch.object(downloader, "_COBALT_BACKOFF", (0, 0))
        self.p_backoff.start()

    def tearDown(self):
        self.p_apis.stop()
        self.p_backoff.stop()
        _reset()

    def _fake_try(self, fail_hosts, exc_factory):
        def fake(api, payload, dest, need_video, allow_picker):
            self.calls.append(api)
            if api in fail_hosts:
                downloader._cobalt_mark_failed(api, "fake")
                raise exc_factory(api)
            dest.write_bytes(b"\x00" * 4096)
            return "Title"
        return fake

    def test_502_on_primary_rotates_to_second_immediately(self):
        fake = self._fake_try({A}, lambda api: urllib.error.HTTPError(api, 502, "Bad Gateway", {}, None))
        with patch.object(downloader, "_cobalt_try_one", side_effect=fake):
            path, title = downloader._cobalt_fetch(YT, Path(tempfile.mkdtemp()), "video", "720")
        self.assertTrue(path.is_file())
        self.assertEqual(title, "Title")
        self.assertEqual(self.calls.count(A), 1, "dead primary must not be hammered")
        self.assertIn(B, self.calls)

    def test_timeout_on_primary_rotates_to_second(self):
        fake = self._fake_try({A}, lambda api: TimeoutError("The read operation timed out"))
        with patch.object(downloader, "_cobalt_try_one", side_effect=fake):
            path, _ = downloader._cobalt_fetch(YT, Path(tempfile.mkdtemp()), "audio", "best")
        self.assertTrue(path.name.endswith(".mp3"))
        self.assertEqual(self.calls.count(A), 1)
        self.assertIn(B, self.calls)

    def test_single_dead_host_tried_at_most_four_times(self):
        self.p_apis.stop()
        with patch.object(downloader, "_ordered_cobalt_apis", return_value=(A,)):
            fake = self._fake_try({A}, lambda api: RuntimeError("bridge returned an empty file"))
            with patch.object(downloader, "_cobalt_try_one", side_effect=fake):
                with self.assertRaises(RuntimeError):
                    downloader._cobalt_fetch(YT, Path(tempfile.mkdtemp()), "video", "480")
        self.p_apis.start()
        self.assertLessEqual(len(self.calls), 4)
        self.assertGreaterEqual(len(self.calls), 3, "transient failures on the only host are retried")

    def test_cooldown_skips_recently_failed_host(self):
        fake = self._fake_try({A}, lambda api: urllib.error.HTTPError(api, 502, "Bad Gateway", {}, None))
        with patch.object(downloader, "_cobalt_try_one", side_effect=fake):
            downloader._cobalt_fetch(YT, Path(tempfile.mkdtemp()), "video", "720")
            self.assertTrue(downloader._cobalt_in_cooldown(A))
            self.calls.clear()
            downloader._cobalt_fetch(YT, Path(tempfile.mkdtemp()), "video", "720")
        self.assertNotIn(A, self.calls, "host that just returned 502 must be skipped")
        self.assertEqual(self.calls, [B])

    def test_all_hosts_in_cooldown_are_retried_anyway(self):
        # یک خطای گذرا نباید Cobalt را برای درخواست‌های بعدی (تا پایان cooldown) کاملاً کنار بگذارد
        for api in (A, B):
            downloader._cobalt_mark_failed(api)
        fake = self._fake_try(set(), lambda api: None)
        with patch.object(downloader, "_cobalt_try_one", side_effect=fake):
            path, _ = downloader._cobalt_fetch(YT, Path(tempfile.mkdtemp()), "video", "720")
        self.assertTrue(path.exists())
        self.assertTrue(self.calls, "cooling hosts must still be tried when all are in cooldown")

    def test_single_host_in_cooldown_is_retried(self):
        self.p_apis.stop()
        try:
            with patch.object(downloader, "_ordered_cobalt_apis", return_value=(A,)):
                downloader._cobalt_mark_failed(A)
                fake = self._fake_try(set(), lambda api: None)
                with patch.object(downloader, "_cobalt_try_one", side_effect=fake):
                    path, _ = downloader._cobalt_fetch(YT, Path(tempfile.mkdtemp()), "video", "720")
                self.assertTrue(path.exists())
                self.assertIn(A, self.calls)
        finally:
            self.p_apis.start()

    def test_cooldown_expires(self):
        downloader._cobalt_mark_failed(A)
        self.assertTrue(downloader._cobalt_in_cooldown(A))
        downloader._cobalt_host_cooldown_until["cobalt-a.example"] = time.time() - 1
        self.assertFalse(downloader._cobalt_in_cooldown(A))

    def test_env_override_cobalt_instances(self):
        self.p_apis.stop()
        try:
            with patch.dict(os.environ, {"COBALT_INSTANCES": "https://c1.example/, https://c2.example"}):
                apis = downloader._ordered_cobalt_apis()
            self.assertIn("https://c1.example", apis)
            self.assertIn("https://c2.example", apis)
            self.assertEqual(apis[0], downloader._COBALT_PRIMARY)
        finally:
            self.p_apis.start()


INV_DATA = {
    "title": "Inv title",
    "formatStreams": [],
    "adaptiveFormats": [
        {"type": 'video/mp4; codecs="avc1.640028"', "qualityLabel": "1080p", "url": "https://inv/1080"},
        {"type": 'video/mp4; codecs="avc1.4D401F"', "qualityLabel": "720p", "url": "https://inv/720"},
        {"type": 'video/mp4; codecs="avc1.4D401E"', "qualityLabel": "480p", "url": "https://inv/480"},
        {"type": 'video/mp4; codecs="avc1.4D401E"', "qualityLabel": "360p", "url": "https://inv/360"},
        {"type": 'audio/mp4; codecs="mp4a.40.2"', "bitrate": "132658", "url": "https://inv/a140"},
        {"type": 'audio/webm; codecs="opus"', "bitrate": "152968", "url": "https://inv/a251"},
    ],
}


class InvidiousLayerTests(unittest.TestCase):
    def setUp(self):
        _reset()

    def tearDown(self):
        _reset()

    def test_video_id_parsing(self):
        for u in (YT, "https://www.youtube.com/watch?v=zlwdwQhfTPk&t=3", "https://youtube.com/shorts/zlwdwQhfTPk",
                  "https://m.youtube.com/watch?v=zlwdwQhfTPk"):
            self.assertEqual(downloader.youtube_video_id(u), "zlwdwQhfTPk", u)
        self.assertIsNone(downloader.youtube_video_id("https://example.com/x"))

    def test_quality_selection(self):
        self.assertEqual(downloader._inv_video_candidates(INV_DATA, "480")[0]["qualityLabel"], "480p")
        self.assertEqual(downloader._inv_video_candidates(INV_DATA, "720")[0]["qualityLabel"], "720p")
        self.assertEqual(downloader._inv_video_candidates(INV_DATA, "1080")[0]["qualityLabel"], "1080p")
        self.assertEqual(downloader._inv_video_candidates(INV_DATA, "best")[0]["qualityLabel"], "1080p")
        self.assertTrue(downloader._inv_audio_candidates(INV_DATA)[0]["type"].startswith("audio/mp4"))

    def test_video_falls_back_to_invidious_when_all_cobalt_fail(self):
        order = []
        out = Path(tempfile.mkdtemp())

        def cobalt_fail(*a, **k):
            order.append("cobalt")
            return None

        def inv_ok(url, output_dir, quality):
            order.append("invidious")
            f = output_dir / "invidious_video.mp4"
            f.write_bytes(b"x" * 2048)
            return downloader._single(f, "Inv title")

        def proxies():
            order.append("proxies")
            return []

        with patch.object(downloader, "_yt_skip_direct", return_value=True), \
                patch.object(downloader, "_cobalt_only_video", side_effect=cobalt_fail), \
                patch.object(downloader, "_invidious_video", side_effect=inv_ok), \
                patch.object(downloader, "_configured_proxies", return_value=[]), \
                patch.object(downloader, "_candidate_free_proxies", side_effect=proxies):
            res = downloader._youtube_offip_video(YT, out, "720", {}, lambda o: None)
        self.assertIsNotNone(res)
        self.assertEqual(res.title, "Inv title")
        self.assertEqual(order, ["cobalt", "invidious"])

    def test_audio_falls_back_to_invidious_when_all_cobalt_fail(self):
        order = []
        out = Path(tempfile.mkdtemp())

        def inv_ok(url, output_dir, as_voice):
            order.append("invidious")
            f = output_dir / "a.mp3"
            f.write_bytes(b"x" * 2048)
            return f, "Inv title"

        with patch.object(downloader, "_yt_skip_direct", return_value=True), \
                patch.object(downloader, "_cobalt_only_audio", side_effect=lambda *a: order.append("cobalt")), \
                patch.object(downloader, "_invidious_audio", side_effect=inv_ok), \
                patch.object(downloader, "_configured_proxies", return_value=[]), \
                patch.object(downloader, "_candidate_free_proxies", side_effect=lambda: order.append("proxies") or []):
            res = downloader._youtube_offip_audio(YT, out, False, {}, ".mp3")
        self.assertIsNotNone(res)
        self.assertEqual(order, ["cobalt", "invidious"])

    def test_invidious_video_mux_and_audio_convert(self):
        fetched = []

        def fake_dl(u, dest):
            fetched.append(u)
            dest.write_bytes(b"\x00" * 4096)
            return dest

        def fake_run(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"\x00" * 4096)
            class R: returncode = 0; stdout = ""; stderr = ""
            return R()

        with patch.object(downloader, "_invidious_get_json", return_value=INV_DATA), \
                patch.object(downloader, "_inv_download", side_effect=fake_dl), \
                patch.object(downloader, "_media_ok", return_value=True), \
                patch.object(downloader.subprocess, "run", side_effect=fake_run):
            res = downloader._invidious_video(YT, Path(tempfile.mkdtemp()), "720")
            self.assertIsNotNone(res)
            self.assertEqual(res.title, "Inv title")
            self.assertIn("https://inv/720", fetched)
            self.assertNotIn("https://inv/1080", fetched)
            self.assertIn("https://inv/a140", fetched)

            def conv(src, output_dir, as_voice):
                o = output_dir / ("v.ogg" if as_voice else "v.mp3")
                o.write_bytes(b"\x00" * 2048)
                return o
            with patch.object(downloader, "_convert_audio", side_effect=conv):
                p, title = downloader._invidious_audio(YT, Path(tempfile.mkdtemp()), False)
                self.assertEqual(p.suffix, ".mp3")
                p, title = downloader._invidious_audio(YT, Path(tempfile.mkdtemp()), True)
                self.assertEqual(p.suffix, ".ogg")


class LastResortTests(unittest.TestCase):
    def setUp(self):
        _reset()

    def _run_video(self, skip_direct):
        out = Path(tempfile.mkdtemp())
        calls = {"direct": 0}

        class FakeYDL:
            def __init__(self, opts): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def extract_info(self, url, download=True):
                calls["direct"] += 1
                raise RuntimeError("Sign in to confirm you're not a bot")

        with patch.object(downloader, "_yt_skip_direct", return_value=skip_direct), \
                patch.object(downloader, "_youtube_offip_video", return_value=None), \
                patch.object(downloader.yt_dlp, "YoutubeDL", FakeYDL),                 patch.object(downloader, "_cobalt_fetch", side_effect=RuntimeError("cobalt unavailable")), \
                patch.object(downloader, "_youtube_direct_last_resort_video", wraps=downloader._youtube_direct_last_resort_video) as lr:
            with self.assertRaises(Exception):
                downloader._download_video_impl(YT, out, "720")
        return lr.call_count, calls["direct"]

    def test_last_resort_direct_when_direct_was_skipped(self):
        lr_calls, direct = self._run_video(True)
        self.assertEqual(lr_calls, 1)
        self.assertGreaterEqual(direct, 1)

    def test_last_resort_success_returns_result(self):
        out = Path(tempfile.mkdtemp())
        f = out / "ok.mp4"
        f.write_bytes(b"x" * 100)
        good = downloader._single(f, "ok")
        with patch.object(downloader, "_yt_skip_direct", return_value=True), \
                patch.object(downloader, "_youtube_offip_video", return_value=None), \
                patch.object(downloader, "_youtube_direct_last_resort_video", return_value=good):
            res = downloader._download_video_impl(YT, out, "720")
        self.assertEqual(res.title, "ok")

    def test_audio_last_resort_used_when_direct_skipped(self):
        out = Path(tempfile.mkdtemp())
        f = out / "ok.mp3"
        f.write_bytes(b"x" * 100)
        with patch.object(downloader, "_yt_skip_direct", return_value=True), \
                patch.object(downloader, "_youtube_offip_audio", return_value=None), \
                patch.object(downloader, "_youtube_direct_last_resort_audio", return_value=(f, "ok")) as lr:
            res = downloader._download_audio_impl(YT, out, False)
        self.assertEqual(lr.call_count, 1)
        self.assertEqual(res[1], "ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
