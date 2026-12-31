import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, cover_handlers as ch, handlers as h, support
from app.keyboards import platform_keyboard

ADMIN = config.ADMIN_CHAT_ID


class TestCoverDisabled(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"SUBTITLES_ADMIN_ONLY": "true", "COVER_ADMIN_ONLY": "false"})
        self.env.start()
        os.environ.pop("COVER_TOOL_ENABLED", None)
        ch.clear_mode(ADMIN)

    def tearDown(self):
        ch.clear_mode(ADMIN)
        self.env.stop()

    def update(self, data=None):
        chat = SimpleNamespace(id=ADMIN, type="private")
        photo = SimpleNamespace(file_id="photo", file_size=100)
        msg = SimpleNamespace(chat=chat, chat_id=ADMIN, message_id=10, photo=[photo],
                              document=None, video=None, video_note=None, animation=None,
                              reply_to_message=None, caption=None, text="hello",
                              reply_text=AsyncMock(), edit_text=AsyncMock())
        q = SimpleNamespace(data=data, answer=AsyncMock(), message=msg,
                            from_user=SimpleNamespace(id=ADMIN), edit_message_text=AsyncMock())
        return SimpleNamespace(effective_message=msg, effective_chat=chat,
                               effective_user=SimpleNamespace(id=ADMIN), callback_query=q,
                               channel_post=None, edited_channel_post=None)

    def test_default_menu_and_reenabling(self):
        self.assertFalse(config.is_cover_tool_enabled())
        self.assertFalse(config.can_use_covers(ADMIN))
        for lang in ("fa", "en"):
            rows = platform_keyboard(lang, ADMIN).inline_keyboard
            self.assertTrue(all(rows))
            flat = [b.callback_data for row in rows for b in row]
            self.assertNotIn("cover:open", flat)
            i = next(i for i, row in enumerate(rows) if any(b.callback_data == "plat:pinterest" for b in row))
            self.assertEqual([b.callback_data for b in rows[i]], ["plat:pinterest"])
            self.assertEqual([b.callback_data for b in rows[i + 1]], ["submode:open"])
        with patch.dict(os.environ, {"COVER_TOOL_ENABLED": "true"}):
            self.assertTrue(config.can_use_covers(ADMIN))
            flat = [b.callback_data for row in platform_keyboard("fa", ADMIN).inline_keyboard for b in row]
            self.assertIn("cover:open", flat)

    def test_disabled_entry_points(self):
        async def run():
            context = SimpleNamespace(bot=AsyncMock(), user_data={})
            with patch.object(h, "is_authorized", return_value=True), \
                 patch.object(h, "_gate_or_download", new=AsyncMock()) as start, \
                 patch("app.handlers.maybe_bind_archive_from_forward", new=AsyncMock(return_value=False)):
                u = self.update()
                await support.route_media_message(u, context)
                u.effective_message.reply_text.assert_not_awaited()
                self.assertFalse(await ch.handle_image_message(u, context))

                ch._waiting_link.add(ADMIN)
                self.assertFalse(await ch.handle_message(u, context, ADMIN, "https://youtu.be/x", "fa"))
                ch._waiting_title[ADMIN] = "old"
                self.assertFalse(await ch.handle_message(u, context, ADMIN, None, "fa"))
                self.assertNotIn(ADMIN, ch._waiting_title)

                for action in ("open", "ai", "design", "edit", "back", "cancel"):
                    u = self.update("cover:" + action)
                    await h.handle_callback(u, context)
                    self.assertEqual(u.callback_query.answer.await_count, 1, action)
                    u.callback_query.edit_message_text.assert_not_awaited()

                u = self.update("cover:open")
                await h._process_download(u.callback_query, context, "https://youtu.be/x", "cover", "original", "fa")
                u.callback_query.edit_message_text.assert_awaited_once_with(ch.DISABLED)
                start.assert_not_awaited()
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
