import asyncio
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, downloader, handlers as h, subtitle_edits as e
from app import subtitle_picker as picker, subtitle_prefs as prefs, subtitles as S
from app.security import valid_callback_data

ADMIN = config.ADMIN_CHAT_ID


class TestInitialSubtitlePicker(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        old = prefs._data
        prefs._data = {}
        self.stack.callback(lambda: setattr(prefs, "_data", old))
        self.stack.callback(e.clear, ADMIN)
        self.source = self.root / "source.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=gray:s=360x640:d=1:r=10", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", str(self.source)], check=True)
        ids = itertools.count(10)

        async def sent(*args, **kw):
            return SimpleNamespace(message_id=next(ids), photo=[SimpleNamespace(file_id="preview")],
                                   video=SimpleNamespace(file_id="video"), document=None)

        self.bot = AsyncMock()
        self.bot.send_photo.side_effect = sent
        self.bot.send_message.side_effect = sent
        self.bot.send_video.side_effect = sent
        self.context = SimpleNamespace(bot=self.bot, user_data={}, bot_data={})

        async def download(custom_path):
            shutil.copy2(self.source, custom_path)

        self.bot.get_file.return_value = SimpleNamespace(download_to_drive=AsyncMock(side_effect=download))
        self.query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN, username="admin", full_name="admin"),
            message=SimpleNamespace(chat_id=ADMIN, message_id=1, delete=AsyncMock(),
                                    edit_text=AsyncMock(), reply_text=AsyncMock()),
            edit_message_text=AsyncMock(), answer=AsyncMock())

        self.burned = []

        def burn(video, ass, out, *args, **kw):
            self.burned.append(Path(ass).read_text(encoding="utf-8"))
            shutil.copy2(video, out)

        segs = [S.Segment(0, 1, "درود به ایران")]
        def fake_download(url, output_dir, quality, user_id=None):
            dst = Path(output_dir) / "v.mp4"
            shutil.copy2(self.source, dst)
            return downloader.DownloadResult([downloader.MediaItem(dst, "video")], "video")

        for target, name, kw in [
            (h, "is_authorized", {"return_value": True}),
            (h, "_schedule_auto_delete", {}),
            (h, "_request_auto_delete_remote_sync", {}),
            (h, "get_archive_channel_id", {"return_value": None}),
            (h, "download_video", {"side_effect": fake_download}),
            (S, "extract_audio_mp3", {"return_value": 1}),
            (S, "detect_text_bands", {"return_value": []}),
            (S, "burn_subtitles", {"side_effect": burn}),
        ]:
            self.stack.enter_context(patch.object(target, name, **kw))
        self.transcribe = self.stack.enter_context(
            patch.object(S, "transcribe_audio", return_value=(segs, "fa", "test")))
        self.translate = self.stack.enter_context(
            patch.object(S, "translate_segments_to_persian", return_value=(segs, False, "test")))
        self.stack.enter_context(patch.dict(os.environ, {
            "DATA_DIR": str(self.root), "SUBTITLES_ADMIN_ONLY": "true"}))

    def tearDown(self):
        self.stack.close()

    async def until(self, condition, task=None):
        for _ in range(200):
            if condition():
                return
            if task is not None and task.done():
                await task
                self.fail("Processing ended before the expected state")
            await asyncio.sleep(.02)
        self.fail("Timed out waiting for subtitle processing")

    async def click(self, p, action, user=ADMIN):
        q = SimpleNamespace(data=f"subpick:{action}:{p.token}", answer=AsyncMock(),
                            message=SimpleNamespace(message_id=p.message_id, chat_id=user),
                            from_user=SimpleNamespace(id=user))
        await h.handle_callback(SimpleNamespace(
            callback_query=q, effective_user=SimpleNamespace(id=user)), self.context)

    def run_flow(self, url):
        asyncio.run(self.flow(url))

    async def flow(self, url):
        h.download_semaphore = asyncio.Semaphore(3)
        task = asyncio.create_task(h._process_download(
            self.query, self.context, url, "subtitle", "best", "fa"))
        await self.until(lambda: bool(picker._active) and any(
            j.stage == "choosing_subtitle" for j in h.jobstate.active_jobs()), task)
        p = next(iter(picker._active.values()))
        await p.sender
        self.assertEqual(self.transcribe.call_count, 1)
        self.assertEqual(self.translate.call_count, 1)
        self.assertEqual(self.burned, [])
        self.assertFalse(h.download_queue.busy)
        call = self.bot.send_photo.call_args.kwargs
        self.assertTrue(call["caption"].startswith("استایل رو انتخاب کن (اختیاری)، بعد روی فونت بزن تا شروع بشه"))
        rows = call["reply_markup"].inline_keyboard
        self.assertEqual(rows[1][0].text, "🎤 کلمه‌به‌کلمه (زرد)")
        self.assertTrue(rows[2][0].text.startswith("✅ ساحل"))
        self.assertEqual(len(rows[0]), 3)
        self.assertFalse(any(b.text == "▶️ شروع" for row in rows for b in row))
        for row in rows:
            for b in row:
                self.assertTrue(valid_callback_data(b.callback_data))

        await self.click(p, "f_estedad", user=12345)
        self.assertEqual(p.choice["font"], "sahel")
        await self.click(p, "s_cue")
        self.assertEqual(p.choice, {"font": "sahel", "theme": "cue"})
        self.assertEqual(prefs.get(ADMIN)["font"], "sahel")
        self.assertEqual(self.burned, [])

        await self.click(p, "f_estedad")
        self.assertEqual(p.choice, {"font": "estedad", "theme": "cue"})
        await asyncio.wait_for(task, 10)
        self.assertEqual(len(self.burned), 1)
        self.assertIn("Estedad Medium", self.burned[0])
        self.assertEqual(self.transcribe.call_count, 1)
        self.assertEqual(self.bot.send_video.await_count, 1)
        self.assertEqual(prefs.get(ADMIN), {"font": "estedad", "theme": "cue"})
        self.assertFalse(picker._active)
        self.assertIsNotNone(e.get(ADMIN))
        labels = [b.text for row in e.keyboard(e.get(ADMIN)).inline_keyboard for b in row]
        self.assertIn("🔤 فونت", labels)

        # A repeated video still asks first, marks the last choice, and only then uses cache.
        task = asyncio.create_task(h._process_download(
            self.query, self.context, url, "subtitle", "best", "fa"))
        await self.until(lambda: bool(picker._active), task)
        p = next(iter(picker._active.values()))
        await p.sender
        self.assertIn("✅", next(
            b.text for row in p.keyboard().inline_keyboard for b in row
            if ":f_estedad:" in b.callback_data))
        self.assertEqual(self.bot.send_video.await_count, 1)
        await self.click(p, "cancel")
        await asyncio.wait_for(task, 10)
        self.assertFalse(picker._active)
        self.assertNotIn(ADMIN, h._active_user_downloads)
        self.assertEqual(len(self.burned), 1)

    def test_direct_video(self):
        self.run_flow("tgvideo:TEST_DIRECT")

    def test_link(self):
        self.run_flow("https://www.pinterest.com/pin/123456789/")

    def test_cancel_before_render(self):
        async def run():
            h.download_semaphore = asyncio.Semaphore(3)
            task = asyncio.create_task(h._process_download(
                self.query, self.context, "tgvideo:CANCEL", "subtitle", "best", "fa"))
            await self.until(lambda: bool(picker._active), task)
            p = next(iter(picker._active.values()))
            await self.click(p, "cancel")
            await asyncio.wait_for(task, 10)
            self.assertEqual(self.burned, [])
            self.assertFalse(picker._active)
            self.assertFalse(h.download_queue.busy)
            self.assertNotIn(ADMIN, h._active_user_downloads)
        asyncio.run(run())


    def test_font_selected_during_transcription_waits_for_preparation(self):
        import threading

        async def run():
            h.download_semaphore = asyncio.Semaphore(3)
            release = threading.Event()
            entered = threading.Event()

            def transcribe(*args, **kwargs):
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("test transcription timed out")
                return [S.Segment(0, 1, "درود به ایران")], "fa", "test"

            self.transcribe.side_effect = transcribe
            task = asyncio.create_task(h._process_download(
                self.query, self.context, "tgvideo:EARLY", "subtitle", "best", "fa"))
            try:
                await self.until(lambda: entered.is_set() and bool(picker._active), task)
                p = next(iter(picker._active.values()))
                await p.sender
                await self.click(p, "s_cue_dark")
                await self.click(p, "f_lalezar")
                self.assertEqual(self.burned, [])
                self.assertTrue(p.event.is_set())
            finally:
                release.set()
            await asyncio.wait_for(task, 10)
            self.assertEqual(len(self.burned), 1)
            self.assertIn("Lalezar", self.burned[0])
            self.assertEqual(prefs.get(ADMIN), {"font": "lalezar", "theme": "cue_dark"})
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
