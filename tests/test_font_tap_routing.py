"""A font tap on an old subtitle picker menu must still start the waiting job."""
import asyncio
import itertools
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telegram import Update
from telegram.request import HTTPXRequest

from app import config, handlers as h, members, subtitle_fonts as fonts
from app import subtitle_picker as picker, subtitle_prefs as prefs

ADMIN = config.ADMIN_CHAT_ID


class FontTapRouting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(threading.Thread, "start", lambda self: None), \
                patch("app.security.install_network_guard"), \
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:TEST"}):
            import bot
        cls.bot_module = bot

    def setUp(self):
        self.stack = ExitStack()
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        old = prefs._data
        prefs._data = {}
        self.stack.callback(setattr, prefs, "_data", old)
        self.stack.enter_context(patch.dict(os.environ, {"DATA_DIR": str(self.root), "SUBTITLES_ADMIN_ONLY": "true"}))
        self.stack.enter_context(patch.object(members, "note_user"))
        self.stack.enter_context(patch.object(h, "_schedule_auto_delete"))
        self.stack.enter_context(patch.object(h, "_request_auto_delete_remote_sync"))
        self.calls = []
        self.ids = itertools.count(100)
        self.update_ids = itertools.count(1)

        async def request(_self, url, method, request_data=None, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            params = dict(request_data.parameters) if request_data is not None else {}
            self.calls.append((endpoint, params))
            if endpoint == "getMe":
                result = {"id": 123456, "is_bot": True, "first_name": "bot", "username": "test_bot"}
            elif endpoint in {"answerCallbackQuery", "deleteMessage", "sendChatAction"}:
                result = True
            elif endpoint in {"sendMessage", "sendPhoto", "editMessageReplyMarkup", "editMessageText", "editMessageCaption"}:
                mid = int(params.get("message_id") or next(self.ids))
                result = {"message_id": mid, "date": 1700000000,
                          "chat": {"id": ADMIN, "type": "private", "first_name": "owner"},
                          "text": params.get("text") or "message"}
            else:
                result = True
            return 200, json.dumps({"ok": True, "result": result}).encode()

        self.stack.enter_context(patch.object(HTTPXRequest, "do_request", request))
        h._active_user_downloads.clear()
        h._user_slot_meta.clear()
        picker._active.clear()
        picker._by_user.clear()
        picker._pending_font.clear()

    def tearDown(self):
        h._active_user_downloads.clear()
        h._user_slot_meta.clear()
        self.stack.close()

    def run_chain(self, scenario):
        async def run():
            with patch.object(self.bot_module, "BOT_TOKEN", "123456:TEST"):
                app = self.bot_module.build_application()
            await app.initialize()
            try:
                self.app = app
                self.context = SimpleNamespace(bot=app.bot, user_data={}, bot_data={})
                await scenario()
            finally:
                for p in list(picker._active.values()):
                    await p.close()
                await app.shutdown()
        asyncio.run(run())

    async def tap(self, data, mid=50):
        update = Update.de_json({
            "update_id": next(self.update_ids),
            "callback_query": {
                "id": str(next(self.update_ids)),
                "from": {"id": ADMIN, "is_bot": False, "first_name": "user"},
                "chat_instance": "chat",
                "data": data,
                "message": {
                    "message_id": mid, "date": 1700000000,
                    "chat": {"id": ADMIN, "type": "private", "first_name": "user"},
                    "photo": [{"file_id": "p", "file_unique_id": "u", "width": 10, "height": 10}],
                },
            },
        }, self.app.bot)
        before = len(self.calls)
        await self.app.process_update(update)
        return [p.get("text") for n, p in self.calls[before:] if n == "answerCallbackQuery"]

    def font_button(self, p, font="sahel"):
        return next(b.callback_data for row in p.keyboard().inline_keyboard for b in row
                    if b.callback_data.split(":")[1] == "f_" + font)

    def test_font_tap_on_old_menu_starts_current_picker(self):
        async def scenario():
            old = picker.open_picker(self.context, ADMIN, ADMIN)
            await old.sender
            old_font = self.font_button(old)
            # Restart/resume drops in-memory tokens but the old keyboard stays in the chat.
            await old.close()
            new = picker.open_picker(self.context, ADMIN, ADMIN)
            await new.sender
            answers = await self.tap(old_font, mid=old.message_id or 50)
            self.assertEqual(answers, ["✅ ساحل انتخاب شد، در حال ساخت…"])
            self.assertTrue(new.event.is_set())
            self.assertTrue(new.selected)
            self.assertEqual((await new.wait())["font"], "sahel")
        self.run_chain(scenario)

    def test_font_tap_before_picker_opens_is_applied_when_it_opens(self):
        async def scenario():
            old = picker.open_picker(self.context, ADMIN, ADMIN)
            await old.sender
            old_font = self.font_button(old, "lalezar")
            await old.close()
            h._begin_user_download(ADMIN)
            answers = await self.tap(old_font)
            self.assertEqual(answers, ["✅ لاله‌زار انتخاب شد، در حال ساخت…"])
            new = picker.open_picker(self.context, ADMIN, ADMIN)
            self.assertTrue(new.event.is_set())
            self.assertEqual(new.choice["font"], "lalezar")
            h._end_user_download(ADMIN)
        self.run_chain(scenario)

    def test_font_tap_before_resume_is_kept_for_the_next_picker(self):
        async def scenario():
            answers = await self.tap("subpick:f_sahel:missingtoken")
            self.assertEqual(answers, ["✅ ساحل انتخاب شد، در حال ساخت…"])
            self.assertEqual(picker._pending_font[ADMIN][0], "sahel")
            new = picker.open_picker(self.context, ADMIN, ADMIN)
            self.assertTrue(new.selected)
            self.assertEqual(new.choice["font"], "sahel")
        self.run_chain(scenario)

    def test_stale_user_slot_expires(self):
        async def scenario():
            self.assertTrue(h._begin_user_download(ADMIN))
            self.assertFalse(h._begin_user_download(ADMIN))
            h._user_slot_meta[ADMIN]["at"] = time.monotonic() - h.USER_SLOT_MAX_AGE - 1
            self.assertTrue(h._begin_user_download(ADMIN))
            h._end_user_download(ADMIN)
            self.assertNotIn(ADMIN, h._active_user_downloads)

            async def finished():
                return None
            task = asyncio.create_task(finished())
            await task
            h._active_user_downloads.add(ADMIN)
            h._user_slot_meta[ADMIN] = {"at": time.monotonic(), "task": task}
            self.assertTrue(h._begin_user_download(ADMIN))
            h._end_user_download(ADMIN)
        asyncio.run(scenario())

    def test_karaoke_tap_starts_job(self):
        async def scenario():
            p = picker.open_picker(self.context, ADMIN, ADMIN)
            await p.sender
            button = next(b.callback_data for row in p.keyboard().inline_keyboard for b in row
                          if b.callback_data.split(":")[1] == "s_karaoke")
            answers = await self.tap(button, mid=p.message_id)
            self.assertTrue(answers and "انتخاب شد" in answers[0], answers)
            self.assertTrue(p.event.is_set())
            self.assertEqual((await p.wait())["theme"], "karaoke")
        self.run_chain(scenario)

    def test_visible_font_and_style_labels(self):
        self.assertEqual(fonts.FONTS["naskh"]["label"], "نسخ کلاسیک")
        self.assertEqual(fonts.STYLES["karaoke"], "🎤 کلمه کلمه")
        for key, font in fonts.FONTS.items():
            self.assertNotIn("Arabic", font["label"])
            self.assertNotIn("Arabic", font["en"])
        self.assertIn("naskh", fonts.FONTS)


if __name__ == "__main__":
    unittest.main()
