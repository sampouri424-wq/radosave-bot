"""Tests: persistent member counter (no network)."""
import asyncio
import json
import os
import sys
import tempfile
import time
import random as _rnd
_rnd.seed(7)
import unittest
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ.pop("ARCHIVE_CHANNEL_ID", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telegram.error import BadRequest  # noqa: E402
from app import handlers, members  # noqa: E402
from app.config import ADMIN_CHAT_ID  # noqa: E402

ARCHIVE = -1005911960638
HEADER = "⏳ RadoSave Auto-Delete State (System — Do Not Unpin)"


class Bot:
    def __init__(self):
        self.messages = {}
        self.pinned = None
        self.description = "Rado Archive"
        self.pins = []
        self.desc_writes = []
        self.sent = []
        self.deleted = []
        self.desc_error = None
        self._next = 100
        self.user_messages = []

    async def get_chat(self, chat_id):
        pinned = None
        if self.pinned is not None and self.pinned in self.messages:
            pinned = SimpleNamespace(message_id=self.pinned, text=self.messages[self.pinned])
        return SimpleNamespace(id=chat_id, pinned_message=pinned, description=self.description)

    async def send_message(self, chat_id, text, disable_notification=None, **kw):
        self._next += 1
        self.messages[self._next] = text
        self.sent.append((chat_id, text, self._next))
        return SimpleNamespace(message_id=self._next)

    async def pin_chat_message(self, chat_id, message_id, disable_notification=None, **kw):
        self.pinned = message_id
        self.pins.append(message_id)
        return True

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        if message_id not in self.messages:
            raise BadRequest("Message to edit not found")
        if self.messages[message_id] == text:
            raise BadRequest("Message is not modified")
        self.messages[message_id] = text
        return SimpleNamespace(message_id=message_id)

    async def set_chat_description(self, chat_id, description=None):
        if self.desc_error:
            raise self.desc_error
        assert description is None or len(description) <= 255
        self.description = description or ""
        self.desc_writes.append(self.description)
        return True

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)
        return True


async def fake_mt_get(archive_id, ids):
    return [SimpleNamespace(message=BOT.messages.get(i)) for i in ids]


BOT = None


def reset(archive=ARCHIVE):
    members.reset_for_tests()
    members._SAVE_DEBOUNCE = 0.05
    members._LATE_DELAYS = (0.05, 0.1)
    for tk in list(handlers._AUTO_DELETE_TASKS):
        tk.cancel()
    handlers._AUTO_DELETE_TASKS.clear()
    handlers._AUTO_DELETE_PENDING.clear()
    handlers._runtime_archive_channel_id = None
    handlers.ARCHIVE_CHANNEL_ID = archive
    handlers._auto_delete_state_message_id = None
    handlers._auto_delete_state_lock = None
    handlers._auto_delete_bot = None


def cold_restart_members():
    members._members.clear()
    members._chunk_ids = []
    members._loaded = False
    members._dirty = False
    members._last_remote_mode = "none"
    p = members._local_path()
    if p.exists():
        p.unlink()


class MemberTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        global BOT
        reset()
        BOT = Bot()
        members._mt_get_messages = fake_mt_get

    def test_codec_roundtrip_scales(self):
        data = {10**9 + i * 7919: 1798000000 + i for i in range(5000)}
        blob = members.encode_members(data)
        self.assertEqual(members.decode_members(blob), data)
        chunks = members.chunk_payloads(data)
        self.assertGreater(len(chunks), 1)
        parts = {}
        for c in chunks:
            i, total, body = members.parse_chunk(c)
            parts[i] = body
            self.assertEqual(total, len(chunks))
        self.assertEqual(members.decode_members("".join(parts[i] for i in sorted(parts))), data)
        self.assertEqual(members.decode_members("garbage"), {})

    def test_description_marker_preserves_text(self):
        base, ids = members.parse_description("Rado Archive")
        self.assertEqual((base, ids), ("Rado Archive", []))
        desc = members.build_description("Rado Archive", [12, 13])
        self.assertEqual(members.parse_description(desc), ("Rado Archive", [12, 13]))
        self.assertIsNone(members.build_description("x" * 250, [1]))

    async def test_persist_across_redeploy_without_touching_pin(self):
        # existing auto-delete pinned state
        BOT._next += 1
        pinned_id = BOT._next
        due = int(time.time() + 200)
        BOT.messages[pinned_id] = HEADER + "\n" + json.dumps([[555, 9, due]])
        BOT.pinned = pinned_id
        await handlers.restore_pending_auto_deletes(BOT)
        await members.restore_members(BOT, ARCHIVE)
        self.assertIn(ADMIN_CHAT_ID, members._members)  # owner seeded
        for uid in (111, 222, 333):
            members.note_user(uid)
        members.note_user(222)
        await members.flush_members(BOT)
        self.assertEqual(BOT.pinned, pinned_id, "no second pin")
        self.assertEqual(len(BOT.pins), 0)
        _, ids = members.parse_description(BOT.description)
        self.assertTrue(ids)
        self.assertTrue(BOT.description.startswith("Rado Archive"))
        self.assertEqual(BOT.deleted, [])
        # pinned auto-delete content unchanged (still the pending entry)
        pinned_text = BOT.messages[pinned_id]
        self.assertTrue(pinned_text.startswith(HEADER))
        self.assertIn([555, 9], [e[:2] for e in json.loads(pinned_text.split("\n", 1)[1]) if isinstance(e, list)])
        self.assertIsNotNone(members.pinned_members_blob(pinned_text))  # redundant copy in pinned state

        cold_restart_members()
        handlers._auto_delete_state_message_id = None
        handlers._AUTO_DELETE_PENDING.clear()
        await handlers.restore_pending_auto_deletes(BOT)
        await members.restore_members(BOT, ARCHIVE)
        for uid in (ADMIN_CHAT_ID, 111, 222, 333):
            self.assertIn(uid, members._members)
        self.assertEqual(members.stats()[0], 4)
        self.assertIn((555, 9), handlers._AUTO_DELETE_PENDING)
        self.assertEqual(BOT.pinned, pinned_id)

    async def test_overlap_union(self):
        await members.restore_members(BOT, ARCHIVE)
        members.note_user(111)
        await members.flush_members(BOT)
        # new container starts and loads
        cold_restart_members()
        members._LATE_DELAYS = (0.2, 0.3)
        await members.restore_members(BOT, ARCHIVE)
        # old container shuts down later and writes its own member (444) merged remotely
        stored = dict(members._members)
        stored[444] = int(time.time())
        _, ids = members.parse_description(BOT.description)
        BOT.messages[ids[0]] = members.chunk_payloads(stored)[0]
        members.note_user(777)  # new user on new container meanwhile
        await asyncio.sleep(0.5)
        for uid in (111, 444, 777, ADMIN_CHAT_ID):
            self.assertIn(uid, members._members)
        # remote has union too
        _, remote, mode = await members._read_remote(BOT)
        self.assertEqual(mode, "description")
        for uid in (111, 444, 777):
            self.assertIn(uid, remote)

    async def test_fallback_to_pinned_when_description_fails(self):
        BOT.desc_error = BadRequest("not enough rights")
        BOT._next += 1
        pinned_id = BOT._next
        due = int(time.time() + 200)
        BOT.messages[pinned_id] = HEADER + "\n" + json.dumps([[555, 9, due]])
        BOT.pinned = pinned_id
        handlers._auto_delete_bot = BOT
        await handlers.restore_pending_auto_deletes(BOT)
        await members.restore_members(BOT, ARCHIVE)
        members.note_user(111)
        await members.flush_members(BOT)
        text = BOT.messages[pinned_id]
        self.assertIn([555, 9], [e[:2] for e in json.loads(text.split("\n", 1)[1]) if isinstance(e, list)])
        self.assertIsNotNone(members.pinned_members_blob(text))
        # old auto-delete parser ignores the extra element
        self.assertEqual(handlers._parse_auto_delete_state_text(text), [(555, 9, float(due))])
        cold_restart_members()
        handlers._AUTO_DELETE_PENDING.clear()
        handlers._auto_delete_state_message_id = None
        await handlers.restore_pending_auto_deletes(BOT)
        await members.restore_members(BOT, ARCHIVE)
        self.assertIn(111, members._members)
        self.assertIn((555, 9), handlers._AUTO_DELETE_PENDING)
        # auto-delete rewrite by new code keeps fallback members
        await handlers._write_archive_auto_delete_state(BOT)
        self.assertIsNotNone(members.pinned_members_blob(BOT.messages[pinned_id]))
        self.assertEqual(BOT.pinned, pinned_id)

    async def test_stats_and_tracking(self):
        now = time.time()
        members.note_user(1, now - 90000)
        members.note_user(2, now - 100)
        total, recent = members.stats(now)
        self.assertEqual((total, recent), (2, 1))

        replies = []

        async def reply_text(text, **kw):
            replies.append(text)

        def upd(uid, chat_type="private"):
            return SimpleNamespace(
                effective_user=SimpleNamespace(id=uid, is_bot=False),
                effective_chat=SimpleNamespace(id=uid, type=chat_type),
                effective_message=SimpleNamespace(reply_text=reply_text),
            )

        await members.track_update(upd(333), None)
        await members.track_update(upd(-100, "channel"), None)
        self.assertIn(333, members._members)
        self.assertNotIn(-100, members._members)
        ctx = SimpleNamespace(bot=BOT)
        await members.stats_command(upd(444), ctx)
        self.assertEqual(replies, [], "non-admin ignored")
        await members.stats_command(upd(ADMIN_CHAT_ID), ctx)
        self.assertEqual(len(replies), 1)
        self.assertIn("کل اعضا", replies[0])
        self.assertIn("۲۴ ساعت", replies[0])
        self.assertNotIn("سلام", replies[0])
        self.assertNotIn("\U0001F1EE\U0001F1F7", replies[0])

    async def test_scales_beyond_hundreds(self):
        old_chunk = members._CHUNK_CHARS
        members._CHUNK_CHARS = 1500
        try:
            await self._scales(old_chunk)
        finally:
            members._CHUNK_CHARS = old_chunk

    async def _scales(self, old_chunk):
        await members.restore_members(BOT, ARCHIVE)
        members._CHUNK_CHARS = 1500  # force multiple chunk messages
        for i in range(3000):
            members.note_user(_rnd.randint(10**8, 8 * 10**9))
        await members.flush_members(BOT)
        _, ids = members.parse_description(BOT.description)
        self.assertGreaterEqual(len(ids), 2)
        cold_restart_members()
        await members.restore_members(BOT, ARCHIVE)
        self.assertEqual(members.stats()[0], 3001)


    async def test_deleted_chunk_is_recreated_from_pinned_redundancy(self):
        BOT._next += 1
        pinned_id = BOT._next
        due = int(time.time() + 200)
        BOT.messages[pinned_id] = HEADER + "\n" + json.dumps([[555, 9, due]])
        BOT.pinned = pinned_id
        handlers._auto_delete_bot = BOT
        await handlers.restore_pending_auto_deletes(BOT)
        await members.restore_members(BOT, ARCHIVE)
        for uid in (111, 222):
            members.note_user(uid)
        await members.flush_members(BOT)
        _, ids = members.parse_description(BOT.description)
        self.assertEqual(len(ids), 1)
        # redundant copy is inside the pinned auto-delete state, auto-delete entries intact
        pinned_text = BOT.messages[pinned_id]
        blob = members.pinned_members_blob(pinned_text)
        self.assertIsNotNone(blob)
        self.assertIn(222, members.decode_members(blob))
        self.assertIn([555, 9], [e[:2] for e in json.loads(pinned_text.split("\n", 1)[1]) if isinstance(e, list)])
        self.assertEqual(BOT.pinned, pinned_id)

        # owner deletes the members storage message
        del BOT.messages[ids[0]]

        async def mt_with_deleted(archive_id, mids):
            return [SimpleNamespace(message=BOT.messages.get(i)) if i in BOT.messages else None for i in mids]

        members._mt_get_messages = mt_with_deleted
        # fresh container after deploy: startup recreates storage without waiting for a new member
        cold_restart_members()
        handlers._AUTO_DELETE_PENDING.clear()
        handlers._auto_delete_state_message_id = None
        await handlers.restore_pending_auto_deletes(BOT)
        await members.restore_members(BOT, ARCHIVE)
        _, new_ids = members.parse_description(BOT.description)
        self.assertEqual(len(new_ids), 1)
        self.assertNotEqual(new_ids, ids)
        self.assertIn(new_ids[0], BOT.messages)
        self.assertTrue(BOT.messages[new_ids[0]].startswith(members.MEMBERS_HEADER))
        for uid in (ADMIN_CHAT_ID, 111, 222):
            self.assertIn(uid, members._members)
        _, remote, mode = await members._read_remote(BOT)
        self.assertEqual(mode, "description")
        for uid in (111, 222):
            self.assertIn(uid, remote)
        self.assertEqual(BOT.pinned, pinned_id)
        self.assertIn((555, 9), handlers._AUTO_DELETE_PENDING)
        self.assertIn([555, 9], [e[:2] for e in json.loads(BOT.messages[pinned_id].split("\n", 1)[1]) if isinstance(e, list)])

    async def test_transient_read_failure_still_skips_save(self):
        await members.restore_members(BOT, ARCHIVE)
        members.note_user(111)
        await members.flush_members(BOT)
        _, ids = members.parse_description(BOT.description)
        before = dict(BOT.messages)

        async def mt_fail(archive_id, mids):
            return None

        members._mt_get_messages = mt_fail
        members.note_user(333)
        ok = await members._write_remote(BOT)
        self.assertFalse(ok)
        self.assertEqual(BOT.messages, before)
        self.assertEqual(members.parse_description(BOT.description)[1], ids)


if __name__ == "__main__":
    unittest.main()
