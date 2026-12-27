"""Tests for background prefetching of original media across all supported platforms."""
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ.pop("ARCHIVE_CHANNEL_ID", None)
os.environ.pop("REQUIRED_CHANNEL", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import handlers, inflight, jobstate, progress  # noqa: E402
from app.downloader import DownloadResult, MediaItem  # noqa: E402
from app.prefetch import (  # noqa: E402
    YOUTUBE_PREFETCH_MAX_BYTES,
    PrefetchManager,
    is_prefetchable_url,
    prefetch_manager,
)
from app.spotify import META_FILE  # noqa: E402
from app.youtube_queue import DownloadQueue  # noqa: E402


class FakeMsg:
    def __init__(self, chat_id: int, message_id: int = 10, text: str = ""):
        self.chat_id = chat_id
        self.message_id = message_id
        self.text = text
        self.replies = []
        self.edits = []
        self.deleted = False

    async def reply_text(self, text, **kwargs):
        m = FakeMsg(self.chat_id, self.message_id + len(self.replies) + 1, text)
        self.replies.append((text, kwargs))
        return m

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))
        return self

    async def delete(self):
        self.deleted = True


class FakeQuery:
    def __init__(self, user_id: int, data: str = ""):
        self.from_user = SimpleNamespace(id=user_id, username=f"u{user_id}", full_name=f"User {user_id}")
        self.message = FakeMsg(chat_id=user_id, message_id=50)
        self.data = data
        self.edits = []
        self.answers = []

    async def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))
        return self.message

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))
        return True


class FakeBot:
    def __init__(self):
        self.videos = []
        self.audios = []
        self.voices = []
        self.docs = []
        self.actions = []
        self.member_status = "member"
        self.member_delay = 0.0
        self.member_calls = 0

    async def get_chat_member(self, chat_id, user_id):
        self.member_calls += 1
        if self.member_delay:
            await asyncio.sleep(self.member_delay)
        return SimpleNamespace(status=self.member_status)

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, action))

    async def send_video(self, chat_id, video, caption="", **kwargs):
        data = video.read()
        self.videos.append((chat_id, caption, len(data), kwargs))
        return SimpleNamespace(message_id=100 + len(self.videos), video=SimpleNamespace(file_id=f"V{len(self.videos)}"))

    async def send_audio(self, chat_id, audio, caption="", **kwargs):
        data = audio.read()
        thumb_bytes = kwargs["thumbnail"].read() if kwargs.get("thumbnail") else b""
        self.audios.append((chat_id, caption, len(data), kwargs.get("title"), kwargs.get("performer"), len(thumb_bytes)))
        return SimpleNamespace(message_id=200 + len(self.audios), audio=SimpleNamespace(file_id=f"A{len(self.audios)}"))

    async def send_voice(self, chat_id, voice, caption="", **kwargs):
        data = voice.read()
        self.voices.append((chat_id, caption, len(data)))
        return SimpleNamespace(message_id=300 + len(self.voices), voice=SimpleNamespace(file_id=f"O{len(self.voices)}"))

    async def send_document(self, chat_id, document, caption="", **kwargs):
        data = document.read()
        self.docs.append((chat_id, caption, len(data)))
        return SimpleNamespace(message_id=400 + len(self.docs), document=SimpleNamespace(file_id=f"D{len(self.docs)}"))


def _reset_globals():
    prefetch_manager.cancel_all()
    handlers._file_id_cache.clear()
    handlers._active_user_downloads.clear()
    handlers.link_store._items.clear()
    handlers.download_queue = DownloadQueue(min_interval=0.0)


class PrefetchTests(unittest.TestCase):
    def setUp(self):
        self._orig_dl_video = handlers.download_video
        self._orig_dl_audio = handlers.download_audio
        self._orig_probe = handlers.probe_media
        self._orig_convert = handlers._convert_audio
        self._orig_media_ok = handlers._media_ok
        self._orig_req_ch = handlers.required_channel
        self._orig_queue = handlers.download_queue
        self._orig_ttl = prefetch_manager.ttl_seconds
        _reset_globals()

    def tearDown(self):
        prefetch_manager.cancel_all()
        prefetch_manager.ttl_seconds = self._orig_ttl
        handlers.download_video = self._orig_dl_video
        handlers.download_audio = self._orig_dl_audio
        handlers.probe_media = self._orig_probe
        handlers._convert_audio = self._orig_convert
        handlers._media_ok = self._orig_media_ok
        handlers.required_channel = self._orig_req_ch
        handlers.download_queue = self._orig_queue
        handlers._file_id_cache.clear()
        handlers._active_user_downloads.clear()

    def test_platform_eligibility(self):
        eligible = [
            "https://www.instagram.com/reel/ABC123/",
            "https://www.tiktok.com/@user/video/1234567890",
            "https://x.com/user/status/1234567890",
            "https://twitter.com/user/status/1234567890",
            "https://www.threads.net/@user/post/ABC123",
            "https://www.facebook.com/reel/1234567890",
            "https://soundcloud.com/artist/track",
            "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT",
            "https://youtu.be/dQw4w9WgXcQ",
        ]
        for u in eligible:
            self.assertTrue(is_prefetchable_url(u), f"expected eligible: {u}")

        excluded = [
            "https://www.pinterest.com/pin/123456789/",
            "https://pin.it/abc123",
            "https://www.instagram.com/stories/user/1234567890/",
            "https://example.com/file.mp4",
        ]
        for u in excluded:
            self.assertFalse(is_prefetchable_url(u), f"expected excluded: {u}")

    def test_video_prefetch_ready_reused_for_best_and_cleaned_up(self):
        async def run():
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, user_data={})
            calls = []
            created_dirs = []

            def fake_dl_video(url, out_dir, quality, user_id=None):
                calls.append((url, quality))
                created_dirs.append(out_dir)
                p = out_dir / "orig.mp4"
                p.write_bytes(b"VIDEO_BYTES" * 100)
                return DownloadResult([MediaItem(p, "video")], "Test Video")

            handlers.download_video = fake_dl_video
            handlers.probe_media = lambda p: {"duration": 10, "width": 1280, "height": 720}

            url = "https://www.instagram.com/reel/PF_READY_1/"
            msg = FakeMsg(chat_id=101, text=url)
            upd = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=101))
            await handlers.handle_link_message(upd, ctx)

            entry = prefetch_manager.get(101)
            self.assertIsNotNone(entry)
            await asyncio.wait_for(entry.done_event.wait(), timeout=5.0)
            self.assertEqual(entry.state, "ready")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], "best")
            # Prefetch must not leave any inflight restart-notice records
            self.assertEqual([r for r in inflight.extra_entries() if isinstance(r, list)], [])

            # User clicks original quality ("best")
            q = FakeQuery(101)
            await handlers._process_download(q, ctx, url, "video", "best", "fa")
            self.assertEqual(len(calls), 1, "must reuse prefetched file without re-downloading")
            self.assertEqual(len(bot.videos), 1)
            self.assertFalse(created_dirs[0].exists(), "prefetch temp dir must be cleaned up after delivery")

        asyncio.run(run())

    def test_video_prefetch_inflight_adopted_without_deadlock(self):
        async def run():
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, user_data={})
            started = threading.Event()
            release = threading.Event()
            calls = []
            seen_reporter = []

            def fake_dl_video(url, out_dir, quality, user_id=None):
                calls.append((url, quality))
                started.set()
                release.wait(timeout=5.0)
                # Once user adopted, ProgressReporter must be registered on out_dir
                seen_reporter.append(progress.reporter_for_path(out_dir / "v.mp4") is not None)
                p = out_dir / "v.mp4"
                p.write_bytes(b"INFLIGHT_VIDEO" * 100)
                return DownloadResult([MediaItem(p, "video")], "Inflight")

            handlers.download_video = fake_dl_video
            handlers.probe_media = lambda p: {"duration": 12, "width": 1920, "height": 1080}

            url = "https://www.tiktok.com/@u/video/99887766"
            msg = FakeMsg(chat_id=102, text=url)
            upd = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=102))
            await handlers.handle_link_message(upd, ctx)

            # Wait until prefetch is actually inside download_video holding the queue slot
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(started.is_set())
            self.assertTrue(handlers.download_queue.busy)

            # User clicks "best" while prefetch is still running
            q = FakeQuery(102)
            dl_task = asyncio.create_task(handlers._process_download(q, ctx, url, "video", "best", "fa"))
            await asyncio.sleep(0.05)
            release.set()
            await asyncio.wait_for(dl_task, timeout=5.0)

            self.assertEqual(len(calls), 1, "must adopt in-flight prefetch without re-downloading")
            self.assertEqual(seen_reporter, [True], "ProgressReporter must attach to adopted prefetch dir")
            self.assertEqual(len(bot.videos), 1)
            self.assertFalse(handlers.download_queue.busy, "queue slot must be released after delivery")

        asyncio.run(run())

    def test_quality_reuse_and_fallback_no_reencode(self):
        async def run():
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, user_data={})
            calls = []
            dirs = []

            def fake_dl_video(url, out_dir, quality, user_id=None):
                calls.append((url, quality))
                dirs.append(out_dir)
                p = out_dir / f"v_{quality}.mp4"
                p.write_bytes(b"V" * 2048)
                return DownloadResult([MediaItem(p, "video")], "Q")

            handlers.download_video = fake_dl_video

            # 1) Original is 720p, user picks 720 -> REUSE
            handlers.probe_media = lambda p: {"duration": 5, "width": 1280, "height": 720}
            url1 = "https://x.com/user/status/111111"
            await handlers.handle_link_message(
                SimpleNamespace(effective_message=FakeMsg(103, text=url1), effective_user=SimpleNamespace(id=103)),
                ctx,
            )
            e1 = prefetch_manager.get(103)
            await asyncio.wait_for(e1.done_event.wait(), timeout=5.0)
            await handlers._process_download(FakeQuery(103), ctx, url1, "video", "720", "fa")
            self.assertEqual(calls, [(url1, "best")], "720p original should be reused for 720p request")
            self.assertFalse(dirs[0].exists())

            # 2) Original is 1080p, user picks 480 -> DISCARD prefetch & download 480 normally
            calls.clear()
            dirs.clear()
            handlers.probe_media = lambda p: {"duration": 5, "width": 1920, "height": 1080}
            url2 = "https://x.com/user/status/222222"
            await handlers.handle_link_message(
                SimpleNamespace(effective_message=FakeMsg(103, text=url2), effective_user=SimpleNamespace(id=103)),
                ctx,
            )
            e2 = prefetch_manager.get(103)
            await asyncio.wait_for(e2.done_event.wait(), timeout=5.0)
            pf_dir = dirs[0]
            await handlers._process_download(FakeQuery(103), ctx, url2, "video", "480", "fa")
            self.assertEqual(calls, [(url2, "best"), (url2, "480")], "1080p original must not be reused for 480p")
            self.assertFalse(pf_dir.exists(), "discarded prefetch dir must be deleted")

        asyncio.run(run())

    def test_video_prefetch_extracts_audio_and_voice(self):
        async def run():
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, user_data={})
            vid_calls = []
            aud_calls = []
            conv_calls = []

            def fake_dl_video(url, out_dir, quality, user_id=None):
                vid_calls.append((url, quality))
                p = out_dir / "clip.mp4"
                p.write_bytes(b"MP4DATA" * 100)
                return DownloadResult([MediaItem(p, "video")], "Clip")

            def fake_dl_audio(url, out_dir, as_voice, user_id=None):
                aud_calls.append((url, as_voice))
                p = out_dir / ("a.ogg" if as_voice else "a.mp3")
                p.write_bytes(b"AUD" * 100)
                return p, "Clip"

            def fake_convert(src, out_dir, as_voice):
                conv_calls.append((src.name, as_voice))
                out = out_dir / f"conv{'.ogg' if as_voice else '.mp3'}"
                out.write_bytes(b"CONVERTED" * 100)
                return out

            handlers.download_video = fake_dl_video
            handlers.download_audio = fake_dl_audio
            handlers._media_ok = lambda p, need_video: True
            handlers._convert_audio = fake_convert
            handlers.probe_media = lambda p: {"duration": 8}

            url = "https://www.threads.net/@u/post/THREAD123"
            await handlers.handle_link_message(
                SimpleNamespace(effective_message=FakeMsg(104, text=url), effective_user=SimpleNamespace(id=104)),
                ctx,
            )
            e = prefetch_manager.get(104)
            await asyncio.wait_for(e.done_event.wait(), timeout=5.0)
            await handlers._process_download(FakeQuery(104), ctx, url, "voice", "audio", "fa")

            self.assertEqual(len(vid_calls), 1)
            self.assertEqual(len(aud_calls), 0, "should extract voice from prefetched video instead of re-downloading")
            self.assertEqual(conv_calls, [("clip.mp4", True)])
            self.assertEqual(len(bot.voices), 1)

        asyncio.run(run())

    def test_spotify_prefetch_preserves_metadata_and_supports_voice(self):
        async def run():
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, user_data={})
            aud_calls = []

            def fake_dl_audio(url, out_dir, as_voice, user_id=None):
                aud_calls.append((url, as_voice))
                mp3 = out_dir / "track.mp3"
                mp3.write_bytes(b"MP3DATA" * 100)
                thumb = out_dir / "thumb.jpg"
                thumb.write_bytes(b"JPG" * 50)
                (out_dir / META_FILE).write_text(
                    json.dumps({"title": "My Song", "artist": "My Artist", "thumb": str(thumb)}),
                    encoding="utf-8",
                )
                return mp3, "My Artist - My Song"

            def fake_convert(src, out_dir, as_voice):
                out = out_dir / "voice.ogg"
                out.write_bytes(b"OGG" * 100)
                return out

            handlers.download_audio = fake_dl_audio
            handlers._convert_audio = fake_convert
            handlers.probe_media = lambda p: {"duration": 180}

            # 1) Spotify MP3: reuses prefetched MP3 + preserves Spotify title/performer/thumbnail
            url1 = "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
            handlers._schedule_prefetch(105, url1, ctx)
            e1 = prefetch_manager.get(105)
            await asyncio.wait_for(e1.done_event.wait(), timeout=5.0)
            self.assertEqual(e1.state, "ready")
            await handlers._process_download(FakeQuery(105), ctx, url1, "audio", "audio", "fa")
            self.assertEqual(len(aud_calls), 1)
            self.assertEqual(len(bot.audios), 1)
            self.assertEqual(bot.audios[0][3], "My Song")
            self.assertEqual(bot.audios[0][4], "My Artist")
            self.assertGreater(bot.audios[0][5], 0, "Spotify cover thumbnail must be preserved")

            # 2) SoundCloud voice: converts prefetched MP3 to voice without re-downloading
            aud_calls.clear()
            url2 = "https://soundcloud.com/artist/track-pf"
            handlers._schedule_prefetch(105, url2, ctx)
            e2 = prefetch_manager.get(105)
            await asyncio.wait_for(e2.done_event.wait(), timeout=5.0)
            await handlers._process_download(FakeQuery(105), ctx, url2, "voice", "audio", "fa")
            self.assertEqual(len(aud_calls), 1)
            self.assertEqual(aud_calls[0][1], False, "prefetch downloads MP3 once")
            self.assertEqual(len(bot.voices), 1)

        asyncio.run(run())

    def test_youtube_300mb_limit_aborts_silently_and_non_youtube_unlimited(self):
        async def run():
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, user_data={})
            seen_max_bytes = []

            def fake_dl_video(url, out_dir, quality, user_id=None):
                j = jobstate.job_for_path(out_dir)
                seen_max_bytes.append((url, j.max_bytes if j else None))
                # Simulate yt-dlp reporting estimated size 350 MB on YouTube
                if "youtu" in url and j and j.max_bytes:
                    progress.ydl_progress_hook({
                        "status": "downloading",
                        "filename": str(out_dir / "huge.mp4"),
                        "downloaded_bytes": 1024,
                        "total_bytes_estimate": 350 * 1024 * 1024,
                    })
                p = out_dir / "ok.mp4"
                p.write_bytes(b"OK" * 100)
                return DownloadResult([MediaItem(p, "video")], "OK")

            handlers.download_video = fake_dl_video
            handlers.probe_media = lambda p: {"duration": 60, "width": 1920, "height": 1080}

            yt_url = "https://youtu.be/hugevideo01"
            handlers._schedule_prefetch(106, yt_url, ctx)
            e_yt = prefetch_manager.get(106)
            await asyncio.wait_for(e_yt.done_event.wait(), timeout=5.0)
            self.assertEqual(e_yt.state, "failed", "YouTube > 300 MB prefetch must abort silently")
            self.assertEqual(seen_max_bytes[0][1], YOUTUBE_PREFETCH_MAX_BYTES)
            self.assertIsNone(e_yt.tmp_dir, "aborted prefetch dir must be cleaned up")

            # Normal download still works when user clicks (no 300 MB cap)
            await handlers._process_download(FakeQuery(106), ctx, yt_url, "video", "best", "fa")
            self.assertEqual(len(bot.videos), 1)
            self.assertIsNone(seen_max_bytes[1][1])

            # Non-YouTube platform has NO extra prefetch size limit
            ig_url = "https://www.instagram.com/reel/NO_CAP_1/"
            handlers._schedule_prefetch(106, ig_url, ctx)
            e_ig = prefetch_manager.get(106)
            await asyncio.wait_for(e_ig.done_event.wait(), timeout=5.0)
            self.assertEqual(e_ig.state, "ready")
            self.assertIsNone(seen_max_bytes[2][1], "non-YouTube prefetch must have no extra size cap")

        asyncio.run(run())

    def test_force_join_skips_prefetch_without_delaying_menu(self):
        async def run():
            bot = FakeBot()
            bot.member_status = "left"
            bot.member_delay = 0.25
            ctx = SimpleNamespace(bot=bot, user_data={})
            handlers.required_channel = "@RadoClub"
            dl_called = []
            handlers.download_video = lambda *a, **k: dl_called.append(a)

            url = "https://www.instagram.com/reel/NO_JOIN_1/"
            msg = FakeMsg(chat_id=107, text=url)
            t0 = time.monotonic()
            await handlers.handle_link_message(
                SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=107)),
                ctx,
            )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.15, "choice menu must not wait for background membership check")
            self.assertEqual(len(msg.replies), 1)

            e = prefetch_manager.get(107)
            if e is not None:
                await asyncio.wait_for(e.done_event.wait(), timeout=5.0)
            self.assertEqual(dl_called, [], "non-member must not trigger prefetch download")
            self.assertGreaterEqual(bot.member_calls, 1)

        asyncio.run(run())

    def test_skip_when_cached_or_busy_and_cancel_triggers_and_ttl(self):
        async def run():
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, user_data={})
            dl_calls = []
            dirs = []

            def fake_dl_video(url, out_dir, quality, user_id=None):
                dl_calls.append(url)
                dirs.append(out_dir)
                p = out_dir / "f.mp4"
                p.write_bytes(b"X" * 512)
                return DownloadResult([MediaItem(p, "video")], "X")

            handlers.download_video = fake_dl_video

            # 1) Already cached -> skip prefetch
            cached_url = "https://www.facebook.com/reel/999888777"
            handlers.file_id_cache_put(handlers._cache_key(cached_url, "video", "best"), [("video", "CACHED_ID")])
            handlers._schedule_prefetch(108, cached_url, ctx)
            e = prefetch_manager.get(108)
            if e is not None:
                await asyncio.wait_for(e.done_event.wait(), timeout=5.0)
            self.assertEqual(dl_calls, [], "cached original must skip prefetch")

            # 2) User already has a download in progress -> skip prefetch
            handlers._active_user_downloads.add(108)
            u_busy = "https://www.facebook.com/reel/111222333"
            handlers._schedule_prefetch(108, u_busy, ctx)
            e = prefetch_manager.get(108)
            if e is not None:
                await asyncio.wait_for(e.done_event.wait(), timeout=5.0)
            self.assertEqual(dl_calls, [], "busy user must skip prefetch")
            handlers._active_user_downloads.discard(108)

            # 3) Sending a new link cancels and deletes the previous prefetch (only 1 per user)
            u1 = "https://www.instagram.com/reel/FIRST_LINK/"
            u2 = "https://www.instagram.com/reel/SECOND_LINK/"
            await handlers.handle_link_message(
                SimpleNamespace(effective_message=FakeMsg(108, text=u1), effective_user=SimpleNamespace(id=108)),
                ctx,
            )
            e1 = prefetch_manager.get(108)
            await asyncio.wait_for(e1.done_event.wait(), timeout=5.0)
            first_dir = dirs[-1]
            self.assertTrue(first_dir.exists())

            await handlers.handle_link_message(
                SimpleNamespace(effective_message=FakeMsg(108, text=u2), effective_user=SimpleNamespace(id=108)),
                ctx,
            )
            self.assertFalse(first_dir.exists(), "new link must cancel and delete old prefetch dir")
            e2 = prefetch_manager.get(108)
            await asyncio.wait_for(e2.done_event.wait(), timeout=5.0)
            second_dir = dirs[-1]
            self.assertTrue(second_dir.exists())

            # 4) Cancel button cleans up prefetch
            token = next(iter(handlers.link_store._items.keys()))
            q_cancel = FakeQuery(108, data=f"cancel:{token}")
            await handlers.handle_callback(SimpleNamespace(callback_query=q_cancel, effective_user=q_cancel.from_user), ctx)
            self.assertFalse(second_dir.exists(), "cancel button must clean up prefetch dir")

            # 5) TTL expiry cleans up prefetch
            prefetch_manager.ttl_seconds = 0.15
            u3 = "https://www.instagram.com/reel/TTL_LINK/"
            handlers._schedule_prefetch(108, u3, ctx)
            e3 = prefetch_manager.get(108)
            await asyncio.wait_for(e3.done_event.wait(), timeout=5.0)
            ttl_dir = dirs[-1]
            self.assertTrue(ttl_dir.exists())
            await asyncio.sleep(0.25)
            self.assertFalse(ttl_dir.exists(), "TTL expiry must delete prefetch dir")
            self.assertIsNone(prefetch_manager.get(108))

        asyncio.run(run())

    def test_unadopted_prefetch_does_not_starve_other_user(self):
        async def run():
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, user_data={})
            pf_started = threading.Event()
            pf_aborted = []

            def fake_dl_video(url, out_dir, quality, user_id=None):
                if user_id == 201:
                    pf_started.set()
                    for _ in range(200):
                        if jobstate.is_aborted_for_path(out_dir):
                            pf_aborted.append(True)
                            raise jobstate.DownloadAborted("cancelled")
                        time.sleep(0.01)
                p = out_dir / "other.mp4"
                p.write_bytes(b"OTHER" * 100)
                return DownloadResult([MediaItem(p, "video")], "Other")

            handlers.download_video = fake_dl_video
            handlers.probe_media = lambda p: {"duration": 5, "width": 640, "height": 480}

            # User 201 sends a link -> unadopted prefetch starts holding the queue
            handlers._schedule_prefetch(201, "https://www.instagram.com/reel/USER_A/", ctx)
            for _ in range(100):
                if pf_started.is_set():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(pf_started.is_set())

            # User 202 clicks download -> User 201's unadopted prefetch is cancelled immediately
            t0 = time.monotonic()
            await handlers._process_download(
                FakeQuery(202), ctx, "https://www.instagram.com/reel/USER_B/", "video", "best", "fa"
            )
            self.assertLess(time.monotonic() - t0, 1.5, "other user must not be starved by unadopted prefetch")
            self.assertEqual(pf_aborted, [True])
            self.assertEqual(len(bot.videos), 1)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
