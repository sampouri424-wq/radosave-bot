"""In-flight download records and restart notification."""
import asyncio
import sys
import time
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telegram.error import BadRequest, Forbidden

from app import handlers as H
from app import inflight as F


class FakeMsg:
    def __init__(self, mid):
        self.message_id = mid


class FakeBot:
    def __init__(self, pinned_text=None):
        self.pinned_text = pinned_text
        self.pinned_id = 10
        self.edits = []
        self.sent = []
        self.fail_edit = None
        self.fail_send = None

    async def get_chat(self, chat_id):
        bot = self
        class Chat:
            pinned_message = None
        c = Chat()
        if bot.pinned_text is not None:
            class P:
                message_id = bot.pinned_id
                text = bot.pinned_text
            c.pinned_message = P()
        return c

    async def edit_message_text(self, chat_id, message_id, text, **kw):
        if chat_id == 555:  # archive
            self.pinned_text = text
            self.edits.append(("archive", text))
            return
        if self.fail_edit:
            raise self.fail_edit
        self.edits.append((chat_id, message_id, text))

    async def send_message(self, chat_id, text, **kw):
        if chat_id == 555:
            self.pinned_text = text
            return FakeMsg(11)
        if self.fail_send:
            raise self.fail_send
        self.sent.append((chat_id, text))
        return FakeMsg(99)

    async def pin_chat_message(self, *a, **k):
        return True


def recent_fixture_time():
    # The fixtures were recorded when this timestamp was recent.
    return SimpleNamespace(**{name: getattr(time, name) for name in ("monotonic", "sleep")},
                           time=lambda: 1798729527 + 60)


def reset():
    F._records.clear()
    F._notified.clear()
    F._notified_order.clear()
    F._previous.clear()
    F._prev_shutdown.clear()
    F._frozen = False
    F._dirty = False
    H._auto_delete_state_message_id = 10


class InflightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset()
        self.p = patch.object(F, "_archive_id", return_value=555)
        self.p.start()
        clock = patch.object(F, "time", recent_fixture_time())
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self):
        self.p.stop()

    def test_records_roundtrip_in_state_text(self):
        F.start(1, 100, "fa", 7)
        F.start(2, 200, "en", None)
        text = H._build_auto_delete_state_text([[100, 5, 123]])
        recs = F.parse_records(text)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["message_id"], 7)
        self.assertEqual(recs[1]["lang"], "en")
        # auto-delete entries still parse
        self.assertEqual(H._parse_auto_delete_state_text(text), [(100, 5, 123.0)])

    def test_finish_removes_record(self):
        tok = F.start(1, 100, "fa", 7)
        F.finish(tok)
        self.assertEqual([e for e in F.extra_entries() if "rsif" in e], [])

    def test_start_never_raises(self):
        self.assertIsNone(F.start("bad", object(), "fa"))

    async def test_notify_previous_boot_once_by_editing_status(self):
        old = H.AUTO_DELETE_STATE_HEADER + '\n[[100,5,123],{"rsif":[[1,100,"fa",7,"oldboot",1798729527],[2,200,"en",8,"oldboot",1798729527]]}]'
        bot = FakeBot(old)
        H._AUTO_DELETE_PENDING[(100, 5)] = 123
        n = await F.check_interrupted(bot, final=True)
        self.assertEqual(n, 2)
        self.assertIn((100, 7, F.MSG_FA), bot.edits)
        self.assertIn((200, 8, F.MSG_EN), bot.edits)
        # records cleared from archive, auto-delete entry kept
        self.assertEqual(F.parse_records(bot.pinned_text), [])
        self.assertEqual(H._parse_auto_delete_state_text(bot.pinned_text), [(100, 5, 123.0)])
        self.assertEqual(await F.check_interrupted(bot, final=True), 0)
        self.assertEqual(len([e for e in bot.edits if e[0] != "archive"]), 2)

    async def test_current_boot_records_not_notified(self):
        F.start(3, 300, "fa", 9)
        bot = FakeBot(H._build_auto_delete_state_text([]))
        self.assertEqual(await F.check_interrupted(bot, final=True), 0)
        self.assertEqual(bot.edits, [])

    async def test_edit_failure_falls_back_to_new_message(self):
        bot = FakeBot(H.AUTO_DELETE_STATE_HEADER + '\n[{"rsif":[[1,100,"fa",7,"oldboot",1798729527]]}]')
        bot.fail_edit = BadRequest("Message to edit not found")
        self.assertEqual(await F.check_interrupted(bot, final=True), 1)
        self.assertEqual(bot.sent, [(100, F.MSG_FA)])

    async def test_blocked_user_handled(self):
        bot = FakeBot(H.AUTO_DELETE_STATE_HEADER + '\n[{"rsif":[[1,100,"en",7,"oldboot",1798729527]]}]')
        bot.fail_edit = Forbidden("bot was blocked by the user")
        self.assertEqual(await F.check_interrupted(bot, final=True), 1)
        self.assertEqual(bot.sent, [])
        self.assertEqual(F.parse_records(bot.pinned_text), [])

    def test_messages_follow_rules(self):
        for m in (F.MSG_FA, F.MSG_EN):
            self.assertNotIn("\U0001F1EE\U0001F1F7", m)
            self.assertNotIn("سلام", m)


class RestoreRegressionTests(unittest.IsolatedAsyncioTestCase):
    """The real restore_pending_auto_deletes path must not erase previous-boot records."""

    def setUp(self):
        reset()
        clock = patch.object(F, "time", recent_fixture_time())
        clock.start()
        self.addCleanup(clock.stop)
        self.old_archive = H.ARCHIVE_CHANNEL_ID
        self.old_runtime = H._runtime_archive_channel_id
        H._runtime_archive_channel_id = None
        H.ARCHIVE_CHANNEL_ID = 555
        H._auto_delete_state_message_id = None

    def tearDown(self):
        H.ARCHIVE_CHANNEL_ID = self.old_archive
        H._runtime_archive_channel_id = self.old_runtime

    async def test_restore_rewrite_keeps_previous_record_and_user_is_notified(self):
        bot = FakeBot(H.AUTO_DELETE_STATE_HEADER + '\n[{"rsif":[[1,100,"fa",7,"oldboot",1798729527]]},{"rsifm":{"w":"oldboot","sd":"oldboot"}}]')
        await H.restore_pending_auto_deletes(bot)
        self.assertIn("oldboot", bot.pinned_text)
        tok = F.start(5, 500, "fa", 3)
        await F.write_state(bot)
        F.finish(tok)
        await F.write_state(bot)
        self.assertIn("oldboot", bot.pinned_text)
        n = await F.check_interrupted(bot)
        self.assertEqual(n, 1)
        self.assertIn((100, 7, F.MSG_FA), bot.edits)
        self.assertNotIn("oldboot", bot.pinned_text)

    async def test_overlap_uses_latest_old_list_and_waits_for_shutdown(self):
        bot = FakeBot(H.AUTO_DELETE_STATE_HEADER + '\n[{"rsif":[[1,100,"fa",7,"oldboot",1798729527]]},{"rsifm":{"w":"oldboot"}}]')
        await H.restore_pending_auto_deletes(bot)
        self.assertEqual(await F.check_interrupted(bot), 0)
        bot.pinned_text = H.AUTO_DELETE_STATE_HEADER + '\n[{"rsifm":{"w":"oldboot","sd":"oldboot"}}]'
        self.assertEqual(await F.check_interrupted(bot), 0)
        self.assertEqual([e for e in bot.edits if e[0] != "archive"], [])

    async def test_frozen_after_shutdown_flush(self):
        bot = FakeBot(H.AUTO_DELETE_STATE_HEADER + '\n[]')
        tok = F.start(1, 100, "fa", 7)
        await F.flush(bot)
        self.assertIn('"sd"', bot.pinned_text)
        F.finish(tok)
        before = bot.pinned_text
        self.assertTrue(await H._write_archive_auto_delete_state(bot))
        self.assertEqual(bot.pinned_text, before)

    def test_records_capped(self):
        for i in range(F.MAX_RECORDS + 10):
            F.start(i + 1, 1000 + i, "fa", i + 1)
        rows = [e for e in F.extra_entries() if "rsif" in e][0]["rsif"]
        self.assertLessEqual(len(rows), F.MAX_RECORDS)


if __name__ == "__main__":
    unittest.main()
