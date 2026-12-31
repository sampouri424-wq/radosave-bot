"""Interrupted-download notice: at most once per job, never stale, never to channels."""
import asyncio
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import handlers as H
from app import inflight as F
from app import resume as R
from test_inflight import FakeBot, reset


def state(rows, notified=None):
    import json
    data = [{"rsif": rows}, {"rsifm": {"w": "oldboot", "sd": "oldboot"}}]
    if notified:
        data.append({"rsifn": notified})
    return H.AUTO_DELETE_STATE_HEADER + "\n" + json.dumps(data)


class OnceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset()
        self.p = __import__("unittest.mock").mock.patch.object(F, "_archive_id", return_value=555)
        self.p.start()
        self.saved_jobs = dict(R._jobs)
        R._jobs.clear()

    def tearDown(self):
        self.p.stop()
        R._jobs.clear()
        R._jobs.update(self.saved_jobs)

    def user_sends(self, bot):
        return [e for e in bot.edits if e[0] != "archive"] + list(bot.sent)

    async def test_stale_or_untimestamped_records_are_purged_silently(self):
        now = int(time.time())
        bot = FakeBot(state([[1, 100, "fa", 7, "oldboot", now - 3600], [2, 200, "fa", 8, "oldboot"]]))
        self.assertEqual(await F.check_interrupted(bot, final=True), 0)
        self.assertEqual(self.user_sends(bot), [])
        self.assertEqual(F.parse_records(bot.pinned_text), [])

    async def test_notice_sent_once_even_if_record_comes_back_after_restart(self):
        now = int(time.time())
        bot = FakeBot(state([[1, 100, "fa", 7, "oldboot", now]]))
        self.assertEqual(await F.check_interrupted(bot, final=True), 1)
        self.assertEqual(len(self.user_sends(bot)), 1)
        self.assertIn("rsifn", bot.pinned_text)
        stored = bot.pinned_text
        # restart: memory reset, old record reappears in storage together with the marker
        reset()
        import json
        data = json.loads(stored.split("\n", 1)[1])
        data.insert(0, {"rsif": [[1, 100, "fa", 7, "oldboot", now]]})
        bot2 = FakeBot(H.AUTO_DELETE_STATE_HEADER + "\n" + json.dumps(data))
        self.assertEqual(await F.check_interrupted(bot2, final=True), 0)
        self.assertEqual(self.user_sends(bot2), [])
        self.assertEqual(F.parse_records(bot2.pinned_text), [])

    async def test_never_sent_to_channel_or_archive(self):
        now = int(time.time())
        bot = FakeBot(state([[1, -1005911960638, "fa", 7, "oldboot", now], [2, -100123, "fa", 8, "oldboot", now]]))
        self.assertEqual(await F.check_interrupted(bot, final=True), 0)
        self.assertEqual(self.user_sends(bot), [])

    async def test_not_sent_when_auto_resume_knows_the_job(self):
        now = int(time.time())
        R._jobs["j1"] = {"id": "j1", "user_id": 1, "chat_id": 100, "status": "running"}
        bot = FakeBot(state([[1, 100, "fa", 7, "oldboot", now]]))
        self.assertEqual(await F.check_interrupted(bot, final=True), 0)
        self.assertEqual(self.user_sends(bot), [])


if __name__ == "__main__":
    unittest.main()
