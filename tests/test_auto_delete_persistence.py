"""Tests: auto-delete queue persisted in a pinned state message in the private archive channel."""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ.pop("ARCHIVE_CHANNEL_ID", None)
os.environ.pop("AUTO_DELETE_SECONDS", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telegram.error import BadRequest, TelegramError  # noqa: E402

from app import handlers  # noqa: E402

ARCHIVE = -1005911960638
HEADER = "⏳ RadoSave Auto-Delete State (System — Do Not Unpin)"


class ArchiveBot:
    """Fake Bot API with a channel that can hold one pinned message."""

    def __init__(self):
        self.messages = {}  # message_id -> text
        self.pinned = None
        self.deleted = []
        self.sent = []
        self.edits = []
        self.pins = []
        self.get_chat_calls = 0
        self.get_chat_error = None
        self.edit_error = None
        self.send_error = None
        self._next = 100

    async def get_chat(self, chat_id):
        self.get_chat_calls += 1
        if self.get_chat_error:
            raise self.get_chat_error
        pinned = None
        if self.pinned is not None and self.pinned in self.messages:
            pinned = SimpleNamespace(message_id=self.pinned, text=self.messages[self.pinned])
        return SimpleNamespace(id=chat_id, pinned_message=pinned)

    async def send_message(self, chat_id, text, disable_notification=None, **kw):
        if self.send_error:
            raise self.send_error
        self._next += 1
        self.messages[self._next] = text
        self.sent.append(dict(chat_id=chat_id, text=text, silent=disable_notification, id=self._next))
        return SimpleNamespace(message_id=self._next)

    async def pin_chat_message(self, chat_id, message_id, disable_notification=None, **kw):
        self.pinned = message_id
        self.pins.append((chat_id, message_id, disable_notification))
        return True

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        if self.edit_error:
            raise self.edit_error
        if message_id not in self.messages:
            raise BadRequest("Message to edit not found")
        if self.messages[message_id] == text:
            raise BadRequest("Message is not modified")
        self.messages[message_id] = text
        self.edits.append((chat_id, message_id, text))
        return SimpleNamespace(message_id=message_id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    def state_entries(self):
        if self.pinned is None:
            return None
        text = self.messages[self.pinned]
        assert text.split("\n")[0] == HEADER, text
        # dict elements (members blob, in-flight records/metadata) are not auto-delete entries
        return [e for e in json.loads(text.split("\n", 1)[1]) if not isinstance(e, dict)]


def reset_state(archive=ARCHIVE):
    for tk in list(handlers._AUTO_DELETE_TASKS):
        tk.cancel()
    handlers._AUTO_DELETE_TASKS.clear()
    handlers._AUTO_DELETE_PENDING.clear()
    handlers._runtime_archive_channel_id = None
    handlers.ARCHIVE_CHANNEL_ID = archive
    handlers._auto_delete_state_message_id = None
    handlers._auto_delete_state_lock = None
    handlers._auto_delete_sync_task = None
    handlers._auto_delete_sync_dirty = False
    handlers._auto_delete_bot = None
    handlers._AUTO_DELETE_SYNC_DEBOUNCE = 0.05
    path = handlers._auto_delete_state_path()
    if path.exists():
        path.unlink()


def cold_restart():
    """Simulate a Render redeploy: memory lost AND ephemeral local disk wiped."""
    for tk in list(handlers._AUTO_DELETE_TASKS):
        tk.cancel()
    handlers._AUTO_DELETE_TASKS.clear()
    handlers._AUTO_DELETE_PENDING.clear()
    handlers._auto_delete_state_message_id = None
    handlers._auto_delete_state_lock = None
    handlers._auto_delete_sync_task = None
    handlers._auto_delete_sync_dirty = False
    path = handlers._auto_delete_state_path()
    if path.exists():
        path.unlink()


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        reset_state()
        self.bot = ArchiveBot()

    async def asyncTearDown(self):
        reset_state(None)

    async def test_first_write_creates_silent_pinned_message_then_edits(self):
        handlers._schedule_auto_delete(self.bot, 111, 42)
        self.assertIsNone(self.bot.pinned, "debounced: nothing written immediately")
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertTrue(self.bot.sent[0]["silent"])
        self.assertEqual(self.bot.sent[0]["chat_id"], ARCHIVE)
        self.assertEqual(self.bot.pins, [(ARCHIVE, self.bot.sent[0]["id"], True)])
        entries = self.bot.state_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][:2], [111, 42])
        self.assertIsInstance(entries[0][2], int)
        self.assertAlmostEqual(entries[0][2], time.time() + 300, delta=5)

        handlers._schedule_auto_delete(self.bot, 111, 43)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.bot.sent), 1, "no second state message")
        self.assertTrue(self.bot.edits)
        self.assertEqual(sorted(e[:2] for e in self.bot.state_entries()), [[111, 42], [111, 43]])

    async def test_album_burst_is_coalesced(self):
        handlers._AUTO_DELETE_SYNC_DEBOUNCE = 0.2
        for mid in range(10, 20):
            handlers._schedule_auto_delete(self.bot, 222, mid)
        await asyncio.sleep(0.5)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertEqual(len(self.bot.edits), 0)
        self.assertEqual(len(self.bot.state_entries()), 10)

    async def test_cold_restart_restores_from_pinned_message(self):
        handlers._schedule_auto_delete(self.bot, 333, 1)  # will be overdue after restart
        handlers._schedule_auto_delete(self.bot, 333, 2)  # future
        handlers._schedule_auto_delete(self.bot, 444, 3)  # future
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.bot.state_entries()), 3)
        # rewrite due times in the pinned message: one overdue, two in the future
        now = time.time()
        entries = [[333, 1, int(now - 30)], [333, 2, int(now + 300)], [444, 3, int(now + 400)]]
        self.bot.messages[self.bot.pinned] = HEADER + "\n" + json.dumps(entries, separators=(",", ":"))

        cold_restart()
        self.assertFalse(handlers._auto_delete_state_path().exists())
        restored = await handlers.restore_pending_auto_deletes(self.bot)
        self.assertEqual(restored, 3)
        self.assertIn((333, 1), self.bot.deleted, "overdue message deleted immediately")
        self.assertNotIn((333, 2), self.bot.deleted)
        self.assertNotIn((444, 3), self.bot.deleted)
        self.assertNotIn((333, 1), handlers._AUTO_DELETE_PENDING)
        self.assertIn((333, 2), handlers._AUTO_DELETE_PENDING)
        self.assertIn((444, 3), handlers._AUTO_DELETE_PENDING)
        self.assertEqual(handlers._AUTO_DELETE_PENDING[(333, 2)], float(int(now + 300)))
        # cleaned state synced back to the same pinned message
        self.assertEqual(sorted(e[:2] for e in self.bot.state_entries()), [[333, 2], [444, 3]])
        self.assertEqual(len(self.bot.sent), 1)

    async def test_pinned_state_cleared_after_deletions_complete(self):
        handlers._schedule_auto_delete(self.bot, 555, 7, 0.05)
        await asyncio.sleep(0.3)
        self.assertIn((555, 7), self.bot.deleted)
        self.assertEqual(self.bot.state_entries(), [])
        self.assertEqual(handlers._AUTO_DELETE_PENDING, {})

    async def test_merge_local_and_remote_dedup(self):
        now = time.time()
        handlers._auto_delete_state_path().parent.mkdir(parents=True, exist_ok=True)
        handlers._auto_delete_state_path().write_text(json.dumps([[10, 1, now + 100], [10, 2, now + 100]]))
        msg = await self.bot.send_message(ARCHIVE, HEADER + "\n" + json.dumps([[10, 2, int(now + 100)], [10, 3, int(now + 100)]]))
        await self.bot.pin_chat_message(ARCHIVE, msg.message_id, disable_notification=True)
        restored = await handlers.restore_pending_auto_deletes(self.bot)
        self.assertEqual(restored, 3)
        self.assertEqual(sorted(handlers._AUTO_DELETE_PENDING), [(10, 1), (10, 2), (10, 3)])
        self.assertEqual(len(self.bot.sent), 1, "existing pinned state reused, not recreated")

    async def test_other_pinned_message_is_not_reused(self):
        msg = await self.bot.send_message(ARCHIVE, "some archived post")
        await self.bot.pin_chat_message(ARCHIVE, msg.message_id)
        handlers._schedule_auto_delete(self.bot, 666, 8)
        await asyncio.sleep(0.2)
        self.assertNotEqual(self.bot.pinned, msg.message_id)
        self.assertEqual(self.bot.messages[msg.message_id], "some archived post")
        self.assertEqual(self.bot.state_entries()[0][:2], [666, 8])

    async def test_message_not_modified_ignored(self):
        handlers._schedule_auto_delete(self.bot, 777, 9)
        await asyncio.sleep(0.2)
        ok = await handlers._write_archive_auto_delete_state(self.bot)
        self.assertTrue(ok)

    async def test_api_errors_never_raise(self):
        self.bot.send_error = TelegramError("boom")
        handlers._schedule_auto_delete(self.bot, 888, 10, 0.05)
        await asyncio.sleep(0.3)
        self.assertIn((888, 10), self.bot.deleted)
        await handlers.flush_auto_delete_state(self.bot)
        self.bot.send_error = None
        self.bot.edit_error = TelegramError("edit boom")
        handlers._schedule_auto_delete(self.bot, 888, 11)
        await handlers.flush_auto_delete_state(self.bot)

    async def test_fallback_local_only_when_archive_unset(self):
        handlers.ARCHIVE_CHANNEL_ID = None
        handlers._schedule_auto_delete(self.bot, 999, 12)
        await asyncio.sleep(0.2)
        self.assertEqual(self.bot.get_chat_calls, 0)
        self.assertEqual(self.bot.sent, [])
        saved = json.loads(handlers._auto_delete_state_path().read_text())
        self.assertEqual(saved[0][:2], [999, 12])
        # restart keeping local disk
        for tk in list(handlers._AUTO_DELETE_TASKS):
            tk.cancel()
        handlers._AUTO_DELETE_PENDING.clear()
        restored = await handlers.restore_pending_auto_deletes(self.bot)
        self.assertEqual(restored, 1)
        self.assertIn((999, 12), handlers._AUTO_DELETE_PENDING)
        await handlers.flush_auto_delete_state(self.bot)
        self.assertEqual(self.bot.sent, [])

    async def test_fallback_local_when_get_chat_fails(self):
        self.bot.get_chat_error = TelegramError("chat not found")
        handlers._schedule_auto_delete(self.bot, 123, 13)
        await asyncio.sleep(0.2)
        self.assertEqual(self.bot.sent, [])
        self.assertTrue(handlers._auto_delete_state_path().exists())
        for tk in list(handlers._AUTO_DELETE_TASKS):
            tk.cancel()
        handlers._AUTO_DELETE_PENDING.clear()
        restored = await handlers.restore_pending_auto_deletes(self.bot)
        self.assertEqual(restored, 1)
        self.assertIn((123, 13), handlers._AUTO_DELETE_PENDING)

    async def test_shutdown_flush_writes_debounced_update(self):
        handlers._AUTO_DELETE_SYNC_DEBOUNCE = 5.0
        handlers._schedule_auto_delete(self.bot, 321, 14)
        self.assertIsNone(self.bot.pinned)
        await handlers.flush_auto_delete_state(self.bot)
        self.assertEqual(self.bot.state_entries()[0][:2], [321, 14])

    async def test_archive_channel_never_scheduled_or_persisted(self):
        self.assertIsNone(handlers._schedule_auto_delete(self.bot, ARCHIVE, 15))
        await handlers.flush_auto_delete_state(self.bot)
        self.assertEqual(self.bot.sent, [])
        msg = await self.bot.send_message(ARCHIVE, HEADER + "\n" + json.dumps([[ARCHIVE, 16, int(time.time() - 5)]]))
        await self.bot.pin_chat_message(ARCHIVE, msg.message_id)
        await handlers.restore_pending_auto_deletes(self.bot)
        await asyncio.sleep(0.05)
        self.assertNotIn((ARCHIVE, 16), self.bot.deleted)
        self.assertEqual(self.bot.state_entries(), [])

    async def test_state_text_under_limit(self):
        entries = [[123456789, i, 1798000000 + i] for i in range(1000)]
        text = handlers._build_auto_delete_state_text(entries)
        self.assertLessEqual(len(text), 3800)
        kept = json.loads(text.split("\n", 1)[1])
        self.assertEqual(kept[0], entries[0], "earliest entries kept")
        self.assertEqual([e for e in json.loads(handlers._build_auto_delete_state_text([]).split("\n", 1)[1]) if not isinstance(e, dict)], [])

    async def test_late_reconcile_picks_up_old_container_shutdown_flush(self):
        # Render starts the new container before stopping the old one: the old container's
        # shutdown flush lands after the new container's startup restore.
        handlers._AUTO_DELETE_LATE_RECONCILE_DELAYS = (0.1, 0.1, 0.1)
        restored = await handlers.restore_pending_auto_deletes(self.bot)
        self.assertEqual(restored, 0)
        now = time.time()
        msg = await self.bot.send_message(ARCHIVE, HEADER + "\n" + json.dumps([[4321, 77, int(now + 300)], [4321, 78, int(now - 10)]]))
        await self.bot.pin_chat_message(ARCHIVE, msg.message_id)
        await asyncio.sleep(0.6)
        self.assertIn((4321, 77), handlers._AUTO_DELETE_PENDING)
        self.assertIn((4321, 78), self.bot.deleted)
        self.assertEqual(sorted(e[:2] for e in self.bot.state_entries()), [[4321, 77]])

    async def test_bot_lifecycle_hooks_wired(self):
        src = Path(__file__).resolve().parent.parent.joinpath("bot.py").read_text()
        self.assertEqual(src.count("await restore_pending_auto_deletes(application.bot)"), 2)
        self.assertIn("await flush_auto_delete_state(application.bot)", src)
        self.assertIn("app.post_stop = _post_stop", src)


if __name__ == "__main__":
    unittest.main()
