import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config
from app import subtitle_limits as limits


class SubtitleLimits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"DATA_DIR": self.tmp.name})
        self.env.start()
        limits._loaded = False
        limits._daily = {}
        limits._burn_lock = None
        limits._waiting.clear()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_default_opens_subtitles_to_everyone(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUBTITLES_ADMIN_ONLY", None)
            self.assertFalse(config.is_subtitles_admin_only())
            self.assertTrue(config.can_use_subtitles(12345))

    def test_duration_and_daily_cap_skip_admin(self):
        user = 424242
        self.assertEqual(limits.MAX_DURATION_SECONDS, 600)
        self.assertIn("۱۰ دقیقه", limits.TOO_LONG)
        self.assertNotIn("۳ دقیقه", limits.TOO_LONG)
        self.assertFalse(limits.too_long(user, 180))
        self.assertFalse(limits.too_long(user, 600))
        self.assertTrue(limits.too_long(user, 601))
        self.assertFalse(limits.too_long(config.ADMIN_CHAT_ID, 3600))
        for _ in range(limits.DAILY_CAP):
            self.assertFalse(limits.daily_exceeded(user))
            limits.note_started(user)
        self.assertTrue(limits.daily_exceeded(user))
        for _ in range(limits.DAILY_CAP + 2):
            limits.note_started(config.ADMIN_CHAT_ID)
        self.assertFalse(limits.daily_exceeded(config.ADMIN_CHAT_ID))

    def test_second_burn_waits_and_reports_position(self):
        async def run():
            seen = []
            async def notify(text):
                seen.append(text)
            first = limits.BurnSlot(11)
            await first.__aenter__()
            second = limits.BurnSlot(12, notify)
            task = asyncio.create_task(second.__aenter__())
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
            self.assertEqual(seen, ["⏳ در صف ساخت زیرنویس هستی. نفر ۱ در صف."])
            # Only one burn at a time in the whole bot, admin included (512 MB server).
            admin = limits.BurnSlot(config.ADMIN_CHAT_ID)
            admin_task = asyncio.create_task(admin.__aenter__())
            await asyncio.sleep(0.05)
            self.assertFalse(admin_task.done())
            await first.__aexit__(None, None, None)
            await asyncio.wait_for(task, 1)
            await second.__aexit__(None, None, None)
            await asyncio.wait_for(admin_task, 1)
            await admin.__aexit__(None, None, None)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
