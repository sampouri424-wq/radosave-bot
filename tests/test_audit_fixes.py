"""Audit fixes: Persian 'original quality' status text, and strong refs for resume background tasks."""
import asyncio
import gc
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import handlers as h, resume


class AuditFixes(unittest.TestCase):
    def test_persian_original_quality_status_is_not_doubled(self):
        text = h._downloading_status_text("fa", "video", "best", "https://www.instagram.com/reel/abc/")
        self.assertNotIn("کیفیت کیفیت", text)
        self.assertIn("کیفیت اصلی", text)

    def test_spawn_keeps_task_until_done(self):
        async def run():
            started = asyncio.Event()
            release = asyncio.Event()

            async def job():
                started.set()
                await release.wait()
                return 1

            task = resume._spawn(job())
            await started.wait()
            del task
            gc.collect()
            self.assertEqual(len(resume._background_tasks), 1)
            release.set()
            await asyncio.sleep(0.01)
            await asyncio.sleep(0)
            self.assertEqual(len(resume._background_tasks), 0)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
