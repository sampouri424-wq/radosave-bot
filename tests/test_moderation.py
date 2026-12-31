"""Policy hardening: privacy/terms, URL blocks, bans, adult blocklist, channel leave rule."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
_tmp = tempfile.mkdtemp()
os.environ["DATA_DIR"] = _tmp

from app import config, moderation as m
from app import security

ADMIN = config.ADMIN_CHAT_ID


def upd(uid, text="/x", chat_type="private"):
    msg = SimpleNamespace(reply_text=AsyncMock(), text=text)
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid), effective_chat=SimpleNamespace(type=chat_type, id=uid),
                           effective_message=msg), msg


class ModerationTests(unittest.TestCase):
    def setUp(self):
        m.reset_for_tests()

    def test_texts(self):
        for t in (m.PRIVACY_TEXT, m.TERMS_TEXT):
            self.assertIn("درود", t)
            self.assertNotIn("سلام", t)
            self.assertNotIn("🇮🇷", t)

    def test_block_domain_and_url(self):
        self.assertEqual(m.block("https://www.Example.com/"), "example.com")
        self.assertTrue(m.is_blocked_url("https://example.com/a"))
        self.assertTrue(m.is_blocked_url("https://sub.example.com/a"))
        self.assertFalse(m.is_blocked_url("https://notexample.com/a"))
        m.block("https://site.org/video/1")
        self.assertTrue(m.is_blocked_url("https://site.org/video/1"))
        self.assertFalse(m.is_blocked_url("https://site.org/video/2"))
        self.assertEqual(m.unblock("example.com"), "example.com")
        self.assertFalse(m.is_blocked_url("https://example.com/a"))
        self.assertIsNone(m.block("not a url"))

    def test_persistence_roundtrip_via_pinned(self):
        m.block("bad.example")
        m.ban(42)
        entries = m.pinned_entries()
        self.assertTrue(entries and "mod" in entries[0])
        import json
        m.reset_for_tests()
        self.assertFalse(m.is_banned(42))
        m.note_pinned_text("header\n" + json.dumps(entries))
        self.assertTrue(m.is_banned(42))
        self.assertTrue(m.is_blocked_url("https://bad.example/x"))
        m.unban(42)
        entries2 = m.pinned_entries()
        m.reset_for_tests()
        m.note_pinned_text("header\n" + json.dumps(entries + entries2))
        self.assertFalse(m.is_banned(42))

    def test_adult(self):
        self.assertTrue(m.is_adult_url("https://www.pornhub.com/view_video.php?viewkey=1"))
        self.assertTrue(m.is_adult_url("https://beeg.com/-123"))
        self.assertFalse(m.is_adult_url("https://www.youtube.com/watch?v=1"))

    def test_ban_commands_admin_only(self):
        async def run():
            u, msg = upd(123)
            await m.ban_command(u, SimpleNamespace(args=["777"]))
            self.assertFalse(m.is_banned(777))
            msg.reply_text.assert_not_called()
            u, msg = upd(ADMIN)
            await m.ban_command(u, SimpleNamespace(args=["777"]))
            self.assertTrue(m.is_banned(777))
            await m.unban_command(u, SimpleNamespace(args=["777"]))
            self.assertFalse(m.is_banned(777))
        asyncio.run(run())

    def test_banned_user_gets_one_refusal(self):
        m.ban(555)
        async def run():
            from telegram.ext import ApplicationHandlerStop
            for i in range(3):
                msg = SimpleNamespace(reply_text=AsyncMock(), text="hi", caption=None)
                u = SimpleNamespace(effective_user=SimpleNamespace(id=555, is_bot=False),
                                    effective_chat=SimpleNamespace(type="private", id=555),
                                    effective_message=msg, callback_query=None, channel_post=None,
                                    edited_channel_post=None, my_chat_member=None)
                with self.assertRaises(ApplicationHandlerStop):
                    await security.abuse_gate(u, SimpleNamespace())
                self.assertEqual(msg.reply_text.await_count, 1 if i == 0 else 0)
        asyncio.run(run())

    def test_channel_leave_rule(self):
        async def run():
            from telegram.ext import ApplicationHandlerStop
            for cid, uname, should_leave in [(-1001111111111, "other", True),
                                             (-1005911960638, None, False),
                                             (-1002222222222, "RadoClub", False)]:
                bot = SimpleNamespace(leave_chat=AsyncMock())
                mcm = SimpleNamespace(chat=SimpleNamespace(id=cid, type="channel", username=uname),
                                      new_chat_member=SimpleNamespace(status="administrator"))
                u = SimpleNamespace(my_chat_member=mcm, channel_post=None, edited_channel_post=None,
                                    effective_chat=mcm.chat, effective_user=None)
                with self.assertRaises(ApplicationHandlerStop):
                    await security.private_only_gate(u, SimpleNamespace(bot=bot))
                self.assertEqual(bot.leave_chat.await_count, 1 if should_leave else 0, (cid, uname))
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
