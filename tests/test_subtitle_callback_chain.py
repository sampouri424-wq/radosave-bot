"""Exercise subtitle callbacks through the handlers registered by bot.build_application."""
import asyncio
import itertools
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telegram import Update
from telegram.request import HTTPXRequest

from app import config, handlers as h, members, subtitle_edits as e
from app import subtitle_fonts as fonts, subtitle_picker as picker, subtitle_prefs as prefs, subtitles as S

ADMIN = config.ADMIN_CHAT_ID


class TestSubtitleCallbackChain(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Importing bot.py starts a background startup diagnostic thread.
        with patch.object(threading.Thread, "start", lambda self: None),              patch("app.security.install_network_guard"),              patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:TEST"}):
            import bot
        cls.bot_module = bot

    def setUp(self):
        self.stack = ExitStack()
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        old = prefs._data
        prefs._data = {}
        self.stack.callback(setattr, prefs, "_data", old)
        self.stack.enter_context(patch.dict(os.environ, {
            "DATA_DIR": str(self.root), "SUBTITLES_ADMIN_ONLY": "true"}))
        self.stack.enter_context(patch.object(members, "note_user"))
        self.stack.enter_context(patch.object(h, "_schedule_auto_delete"))
        self.stack.enter_context(patch.object(h, "_request_auto_delete_remote_sync"))
        self.stack.callback(e.clear, ADMIN)
        self.calls = []
        self.errors = []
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
            elif endpoint in {"sendMessage", "sendPhoto", "sendVideo", "editMessageReplyMarkup",
                              "editMessageText", "editMessageCaption", "editMessageMedia"}:
                mid = int(params.get("message_id") or next(self.ids))
                result = {"message_id": mid, "date": 1700000000,
                          "chat": {"id": ADMIN, "type": "private", "first_name": "owner"},
                          "text": params.get("text") or "message"}
            else:
                raise AssertionError(f"Unexpected Telegram endpoint: {endpoint}")
            return 200, json.dumps({"ok": True, "result": result}).encode()

        self.stack.enter_context(patch.object(HTTPXRequest, "do_request", request))

    def tearDown(self):
        self.stack.close()

    def run_chain(self, scenario):
        async def run():
            with patch.object(self.bot_module, "BOT_TOKEN", "123456:TEST"):
                app = self.bot_module.build_application()

            async def on_error(update, context):
                self.errors.append(context.error)
            app.add_error_handler(on_error)
            await app.initialize()
            try:
                self.app = app
                self.context = SimpleNamespace(bot=app.bot, user_data={}, bot_data={})
                await scenario()
            finally:
                for p in list(picker._active.values()):
                    await p.close()
                await app.shutdown()
            self.assertEqual(self.errors, [])
        asyncio.run(run())

    async def tap(self, data, user=ADMIN, mid=None):
        update = Update.de_json({
            "update_id": next(self.update_ids),
            "callback_query": {
                "id": str(next(self.update_ids)),
                "from": {"id": user, "is_bot": False, "first_name": "user"},
                "chat_instance": "chat",
                "data": data,
                "message": {
                    "message_id": mid or 50, "date": 1700000000,
                    "chat": {"id": user, "type": "private", "first_name": "user"},
                    "photo": [{"file_id": "p", "file_unique_id": "u", "width": 10, "height": 10}],
                },
            },
        }, self.app.bot)
        before = len(self.calls)
        self.assertLessEqual(len(data.encode()), 64)
        await self.app.process_update(update)
        recent = self.calls[before:]
        answers = [p for name, p in recent if name == "answerCallbackQuery"]
        self.assertEqual(len(answers), 1, (data, recent, self.errors))
        return recent

    def markup_button(self, markup, action):
        return next(b.callback_data for row in markup.inline_keyboard for b in row
                    if b.callback_data.split(":")[1] == action)

    def test_each_initial_style_and_font(self):
        async def scenario():
            for style in fonts.STYLES:
                for font in [k for k in fonts.FONTS if k != "classic" and k not in ("montserrat", "inter", "roboto", "poppins")]:
                    p = picker.open_picker(self.context, ADMIN, ADMIN)
                    await p.sender
                    kb = p.keyboard()
                    self.assertTrue(all(b.callback_data.split(":")[1].startswith("s_") for b in kb.inline_keyboard[0]))
                    self.assertFalse(any(":start:" in b.callback_data for row in kb.inline_keyboard for b in row))

                    recent = await self.tap(self.markup_button(kb, "s_" + style), mid=p.message_id)
                    self.assertEqual(p.choice["theme"], style)
                    if style == "karaoke":
                        self.assertTrue(p.event.is_set())
                        self.assertTrue(p.selected)
                        await p.close()
                        continue
                    self.assertFalse(p.event.is_set())
                    updated = [v for n, v in recent if n == "editMessageReplyMarkup"]
                    self.assertTrue(updated, recent)
                    raw = updated[-1]["reply_markup"]
                    if isinstance(raw, str):
                        raw = json.loads(raw)
                    marked = [b["callback_data"] for row in raw["inline_keyboard"] for b in row if b["text"].startswith("✅") and ":s_" in b["callback_data"]]
                    self.assertEqual(marked, [f"subpick:s_{style}:{p.token}"])

                    # Tapping the already marked style must still be answered.
                    await self.tap(self.markup_button(p.keyboard(), "s_" + style), mid=p.message_id)

                    recent = await self.tap(self.markup_button(p.keyboard(), "f_" + font), mid=p.message_id)
                    answer = next(v for n, v in recent if n == "answerCallbackQuery")
                    self.assertEqual(answer["text"], f"✅ {fonts.FONTS[font]['label']} انتخاب شد، در حال ساخت…")
                    self.assertEqual(await p.wait(), {"theme": style, "font": font})
                    self.assertEqual(prefs.get(ADMIN), {"theme": style, "font": font})
                    await p.close()

            p = picker.open_picker(self.context, ADMIN, ADMIN)
            await p.sender
            await self.tap(self.markup_button(p.keyboard(), "f_sahel"), user=12345, mid=p.message_id)
            self.assertFalse(p.event.is_set())
            await self.tap(self.markup_button(p.keyboard(), "cancel"), mid=p.message_id)
            self.assertTrue(p.cancelled)
            await p.close()
        self.run_chain(scenario)

    def test_each_post_delivery_edit_button(self):
        async def scenario():
            source = self.root / "source.mp4"
            source.write_bytes(b"video")
            data = dict(segments=[S.Segment(0, 1, "درود")], bands=[], duration=1,
                        width=360, height=640, scale_filter=None)
            rec = e.save(ADMIN, source, data)
            rerender = self.stack.enter_context(patch.object(e, "rerender", new=AsyncMock()))
            await e.send_panel(self.context, ADMIN, rec)

            quick = ["bigger", "smaller", "up", "down", "halo"]
            for action in quick + [f"theme_{s}" for s in fonts.STYLES] + [
                    f"font_{k}" for k in fonts.FONTS if k != "classic"]:
                rerender.reset_mock()
                # Make every selection a change so each tap reaches re-rendering.
                rec["style"]["theme"] = "none"
                rec["style"]["font"] = "none"
                await self.tap(f"subedit:{action}:{rec['token']}")
                self.assertEqual(rerender.await_count, 1, action)

            rec["style"].update(theme="default", font="sahel")
            for action in ["style", "font", "back", "edit", "cancel", "invalid"]:
                await self.tap(f"subedit:{action}:{rec['token']}")
        self.run_chain(scenario)


    def test_menu_disappears_only_when_work_starts(self):
        async def scenario():
            p = picker.open_picker(self.context, ADMIN, ADMIN)
            await p.sender
            original = SimpleNamespace(
                from_user=SimpleNamespace(id=ADMIN),
                message=picker.ProgressMessage(self.app.bot, ADMIN, 40),
            )
            original.edit_message_text = lambda text, **kw: self.app.bot.edit_message_text(
                chat_id=ADMIN, message_id=40, text=text, **kw)
            status = picker.StatusQuery(original)
            status._picker = p
            p.status = status
            mid = p.message_id

            recent = await self.tap(self.markup_button(p.keyboard(), "s_cue"), mid=mid)
            self.assertFalse(any(n == "deleteMessage" for n, _ in recent))

            recent = await self.tap(self.markup_button(p.keyboard(), "f_sahel"), mid=mid)
            self.assertEqual(recent[0][0], "answerCallbackQuery")
            self.assertEqual(recent[1][0], "deleteMessage")
            self.assertEqual(int(recent[1][1]["message_id"]), mid)
            sent = [v for n, v in recent if n == "sendMessage"]
            self.assertEqual([v["text"] for v in sent], ["⏳ در حال ساخت زیرنویس با فونت ساحل… ۰٪"])
            self.assertIn(40, [int(v["message_id"]) for n, v in recent if n == "deleteMessage"])
            progress_id = status.message.message_id

            self.calls.clear()
            await status.update_progress("transcribe", 50, "transcribing")
            self.assertEqual(self.calls, [])
            await status.update_progress("burn", 25, "burning")
            self.assertEqual(int(self.calls[-1][1]["message_id"]), progress_id)
            self.assertEqual(self.calls[-1][1]["text"], "⏳ در حال ساخت زیرنویس با فونت ساحل… ۲۵٪")

            # Deletion fails for messages older than 48 hours.
            from telegram.error import BadRequest
            self.calls.clear()
            with patch.object(type(self.app.bot), "delete_message",
                              new=AsyncMock(side_effect=BadRequest("Message can't be deleted"))):
                await picker.dismiss_message(self.app.bot, ADMIN, 77, photo=True)
                await picker.dismiss_message(self.app.bot, ADMIN, 78, photo=False)
            captions = [v for n, v in self.calls if n == "editMessageCaption"]
            texts = [v for n, v in self.calls if n == "editMessageText"]
            self.assertEqual(captions[-1]["caption"], "✅")
            self.assertEqual(texts[-1]["text"], "✅")
            for v in captions + texts:
                markup = v.get("reply_markup")
                if isinstance(markup, str):
                    markup = json.loads(markup)
                self.assertIn(markup, (None, {"inline_keyboard": []}))
            await p.close()

        self.run_chain(scenario)

    def test_post_delivery_work_removes_menu_and_restores_controls(self):
        async def scenario():
            import shutil
            source = self.root / "source.mp4"
            source.write_bytes(b"video")
            data = dict(segments=[S.Segment(0, 1, "درود")], bands=[], duration=1,
                        width=360, height=640, scale_filter=None)
            rec = e.save(ADMIN, source, data)

            def render(rec, work, style, segments, progress=None):
                out = work / "out.mp4"
                shutil.copy2(source, out)
                return out

            with patch.object(e, "render", side_effect=render), \
                 patch.object(S, "probe_media", return_value={"duration": 1, "width": 360, "height": 640}):
                h.download_semaphore = asyncio.Semaphore(1)
                for action in ["bigger", "theme_cue", "font_lalezar"]:
                    await e.send_panel(self.context, ADMIN, rec)
                    mid = rec["message"][1]
                    recent = await self.tap(f"subedit:{action}:{rec['token']}", mid=mid)
                    names = [n for n, _ in recent]
                    self.assertEqual(names[0], "answerCallbackQuery", recent)
                    self.assertEqual(names[1], "deleteMessage", recent)
                    self.assertEqual(int(recent[1][1]["message_id"]), mid)
                    self.assertEqual(names[2], "sendMessage", recent)
                    self.assertTrue(recent[2][1]["text"].startswith("⏳ در حال ساخت زیرنویس با فونت"), recent)
                    self.assertIn("sendVideo", names, recent)
                    self.assertIsNotNone(rec["message"])
                    deleted = [int(v["message_id"]) for n, v in recent if n == "deleteMessage"]
                    self.assertNotIn(rec["message"][1], deleted)

        self.run_chain(scenario)

if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    unittest.main()
