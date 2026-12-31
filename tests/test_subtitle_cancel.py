import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app import handlers as h, inflight, jobstate, subtitle_cancel, subtitle_picker as picker, subtitles as S
import test_subtitle_picker as fixture

REAL_POPEN = subprocess.Popen
REAL_BURN = S.burn_subtitles


class TestSubtitleBurnAndCancel(unittest.TestCase):
    def test_large_stderr_is_drained_and_progress_logged(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ass = root / "s.ass"
            ass.write_text("")
            out = root / "out.mp4"
            script = (
                "import sys, pathlib\n"
                "for i in range(11):\n"
                " sys.stderr.write('x'*20000 + chr(10)); sys.stderr.flush()\n"
                " print('out_time_us=N/A', flush=True)\n"
                " print('out_time_us=-100', flush=True)\n"
                " print('out_time_us=' + str(i*1000000), flush=True)\n"
                "pathlib.Path(sys.argv[1]).write_bytes(b'video')\n"
            )

            def popen(cmd, **kw):
                return REAL_POPEN([sys.executable, "-c", script, str(out)], **kw)

            result = []
            def work():
                try:
                    result.append(S.burn_subtitles(root/"in.mp4", ass, out, 10, root))
                except BaseException as exc:
                    result.append(exc)

            processes = []
            original = popen
            def tracked(cmd, **kw):
                p = original(cmd, **kw)
                processes.append(p)
                return p

            with patch.object(S.subprocess, "Popen", side_effect=tracked), \
                 self.assertLogs(S.logger, "INFO") as logs:
                thread = threading.Thread(target=work, daemon=True)
                thread.start()
                thread.join(10)
                hung = thread.is_alive()
                if hung:
                    for p in processes:
                        p.kill()
                    thread.join(2)
            self.assertFalse(hung, "ffmpeg stderr blocked the burn")
            self.assertEqual(result, [out])
            logged = [line for line in logs.output if "Subtitle burn progress:" in line]
            self.assertEqual(len(logged), 11, logged)

    def test_cancel_during_burn_kills_process_and_releases_new_job(self):
        f = fixture.TestInitialSubtitlePicker("test_direct_video")
        f.setUp()
        try:
            async def run():
                h.download_semaphore = asyncio.Semaphore(3)
                started = threading.Event()
                processes = []

                def popen(cmd, **kw):
                    if isinstance(cmd, list) and "-progress" in cmd:
                        script = "import time; print('out_time_us=690000', flush=True); time.sleep(60)"
                        p = REAL_POPEN([sys.executable, "-c", script], **kw)
                        processes.append(p)
                        started.set()
                        return p
                    return REAL_POPEN(cmd, **kw)

                with patch.object(S, "burn_subtitles", side_effect=REAL_BURN), \
                     patch.object(S.subprocess, "Popen", side_effect=popen):
                    task = asyncio.create_task(h._process_download(
                        f.query, f.context, "tgvideo:CANCEL_BURN", "subtitle", "best", "fa"))
                    try:
                        await f.until(lambda: bool(picker._active), task)
                        p = next(iter(picker._active.values()))
                        await p.sender
                        await f.click(p, "f_sahel")
                        await f.until(started.is_set, task)
                        progress = f.bot.send_message.call_args.kwargs
                        buttons = progress["reply_markup"].inline_keyboard[0]
                        self.assertEqual(buttons[0].callback_data, f"subpick:cancel:{p.token}")

                        q = SimpleNamespace(data=f"subpick:f_sahel:{p.token}", answer=AsyncMock(),
                                            message=SimpleNamespace(message_id=50, chat_id=fixture.ADMIN),
                                            from_user=SimpleNamespace(id=fixture.ADMIN))
                        await picker.handle_callback(SimpleNamespace(callback_query=q), f.context, fixture.ADMIN)
                        q.answer.assert_awaited_once_with("⏳ در حال ساخته شدنه", show_alert=False)

                        await f.click(p, "cancel")
                        processes[0].wait(timeout=3)
                        self.assertIsNotNone(processes[0].poll())
                        self.assertNotIn(fixture.ADMIN, h._active_user_downloads)
                        self.assertFalse(any(r["user_id"] == fixture.ADMIN for r in inflight._records.values()))
                        await asyncio.wait_for(task, 5)
                        self.assertFalse(h.download_queue.busy)
                        self.assertEqual(h.download_semaphore._value, 3)
                        self.assertFalse(jobstate.active_jobs())
                        f.bot.send_video.assert_not_awaited()
                    finally:
                        for proc in processes:
                            if proc.poll() is None:
                                proc.kill()
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)

                task = asyncio.create_task(h._process_download(
                    f.query, f.context, "tgvideo:AFTER_CANCEL", "subtitle", "best", "fa"))
                await f.until(lambda: bool(picker._active), task)
                p = next(iter(picker._active.values()))
                await p.sender
                await f.click(p, "f_sahel")
                await asyncio.wait_for(task, 10)
                self.assertEqual(f.bot.send_video.await_count, 1)
            asyncio.run(run())
        finally:
            f.tearDown()


if __name__ == "__main__":
    unittest.main()
