import asyncio
import copy
import itertools
import os
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import handlers as h, subtitle_edits as e, subtitle_prefs as prefs, subtitles as S

USER = 12345
OTHER = 23456


class TestSubtitleFinish(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {
            "DATA_DIR": str(root), "SUBTITLES_ADMIN_ONLY": "false"}))
        self.stack.enter_context(patch.object(prefs, "_data", {}))
        self.stack.enter_context(patch.object(h, "is_authorized", return_value=True))
        self.stack.enter_context(patch.object(h, "_schedule_auto_delete"))
        self.stack.enter_context(patch.object(h, "get_user_lang", side_effect=lambda uid: self.lang))
        self.join = self.stack.enter_context(patch.object(h, "must_join_channel", new=AsyncMock(return_value=False)))
        self.lang = "fa"
        self.source = root / "source.mp4"
        self.source.write_bytes(b"video")
        self.data = dict(segments=[S.Segment(0, 1, "درود")], bands=[], duration=1,
                         width=360, height=640, scale_filter=None)
        ids = itertools.count(100)

        async def sent(**kwargs):
            mid = next(ids)
            return SimpleNamespace(message_id=mid, chat_id=kwargs.get("chat_id"),
                                   edit_text=AsyncMock(), delete=AsyncMock())

        self.events = []

        async def deleted(**kwargs):
            self.events.append(("delete", kwargs["message_id"]))
            return True

        async def send_and_log(**kwargs):
            self.events.append(("send", kwargs.get("text")))
            return await sent(**kwargs)

        self.bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=send_and_log),
            send_photo=AsyncMock(side_effect=sent),
            delete_message=AsyncMock(side_effect=deleted),
            edit_message_text=AsyncMock(),
            edit_message_caption=AsyncMock(),
        )
        self.context = SimpleNamespace(bot=self.bot, user_data={})
        for uid in (USER, OTHER):
            self.addCleanup(self.cleanup_user, uid)
        self.rec = e.save(USER, self.source, self.data)

    def cleanup_user(self, uid):
        e.clear(uid)
        h.clear_subtitle_mode(uid)
        h.flow_store.pop_pending(uid)
        h._awaiting_cookies.discard(uid)
        e._finished.pop(uid, None)

    def tap(self, data, mid=None, user=USER):
        if mid is None:
            mid = self.rec["message"][1]
        msg = SimpleNamespace(chat_id=user, message_id=mid)
        q = SimpleNamespace(data=data, message=msg, answer=AsyncMock())
        update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=user))
        asyncio.run(h.handle_callback(update, self.context))
        q.answer.assert_awaited_once()
        return q

    def action(self, action):
        return self.tap(f"subedit:{action}:{self.rec['token']}")

    def open_panel(self):
        asyncio.run(e.send_panel(self.context, USER, self.rec))
        return self.rec["message"][1]

    def finish_data(self):
        rows = e.keyboard(self.rec).inline_keyboard
        self.assertEqual(len(rows[-1]), 1)
        self.assertEqual(rows[-1][0].text, "✅ پایان")
        data = rows[-1][0].callback_data
        self.assertLess(len(data.encode("utf-8")), 64)
        return data

    def assert_dashboard(self):
        calls = self.bot.send_message.await_args_list
        self.assertEqual(len(calls), 1)
        kw = calls[0].kwargs
        self.assertEqual(kw["chat_id"], USER)
        self.assertEqual(kw["text"], h.t(self.lang, "platform_menu"))
        self.assertEqual(kw["reply_markup"].to_dict(), h.platform_keyboard(self.lang, USER).to_dict())
        self.join.assert_not_awaited()

    def deleted(self):
        return [c.kwargs["message_id"] for c in self.bot.delete_message.await_args_list]

    def test_finish_persian_and_english_with_pending_text_edit(self):
        for target in ("fa", "en"):
            for waiting in (False, True):
                with self.subTest(target=target, waiting=waiting):
                    self.lang = target
                    data = copy.deepcopy(self.data)
                    data["appearance"] = {"target": target,
                                          "font": "montserrat" if target == "en" else "sahel"}
                    self.rec = e.save(USER, self.source, data)
                    other = e.save(OTHER, self.source, data)
                    e._waiting[OTHER] = other["token"]
                    panel = self.open_panel()
                    prompt = None
                    if waiting:
                        self.action("edit")
                        self.assertEqual(e._waiting.get(USER), self.rec["token"])
                        prompt = self.rec["prompt_messages"][-1][1]
                    prefs.set(USER, {"theme": "default", "font": "sahel"})
                    saved_prefs = prefs.get(USER)
                    finish = self.finish_data()
                    self.bot.send_message.reset_mock()
                    self.bot.delete_message.reset_mock()
                    self.events.clear()

                    q = self.tap(finish, mid=panel)

                    self.assertEqual(q.answer.await_args.args[0], "✅ ویرایش تمام شد")
                    self.assertIsNone(e.get(USER))
                    self.assertNotIn(USER, e._waiting)
                    self.assertFalse(h.in_subtitle_mode(USER))
                    self.assertTrue(self.rec["discarded"])
                    self.assertFalse(self.rec["dir"].exists())
                    self.assertIn(panel, self.deleted())
                    if prompt:
                        self.assertIn(prompt, self.deleted())
                    self.assertEqual(self.events[-1][0], "send")
                    self.assertEqual([x[0] for x in self.events].count("send"), 1)
                    self.assert_dashboard()
                    self.assertIs(e.get(OTHER), other)
                    self.assertEqual(e._waiting.get(OTHER), other["token"])
                    self.assertEqual(prefs.get(USER), saved_prefs)
                    self.assertTrue(self.source.exists())

                    message = SimpleNamespace(text="متن بزرگ‌تر", chat_id=USER, reply_text=AsyncMock())
                    with patch.object(e, "rerender", new=AsyncMock()) as rerender:
                        handled = asyncio.run(e.handle_message(
                            SimpleNamespace(effective_message=message), self.context, USER, None))
                        self.assertFalse(handled)
                        rerender.assert_not_awaited()

    def test_deletion_failure_removes_buttons_and_shows_dashboard(self):
        panel = self.open_panel()
        self.bot.send_message.reset_mock()
        self.bot.delete_message.side_effect = RuntimeError("cannot delete")
        self.tap(self.finish_data(), mid=panel)
        self.bot.edit_message_text.assert_awaited_once_with(
            chat_id=USER, message_id=panel, reply_markup=None, text="✅")
        self.assertIsNone(e.get(USER))
        self.assert_dashboard()

    def test_duplicate_tap_does_not_repeat_dashboard(self):
        panel = self.open_panel()
        finish = self.finish_data()
        self.bot.send_message.reset_mock()
        self.tap(finish, mid=panel)
        self.tap(finish, mid=panel)
        self.assert_dashboard()

    def test_expired_editor_can_still_return_to_dashboard(self):
        panel = self.open_panel()
        finish = self.finish_data()
        self.rec["expires"] = time.time() - 1
        e._waiting[USER] = self.rec["token"]
        self.bot.send_message.reset_mock()
        self.tap(finish, mid=panel)
        self.assertNotIn(USER, e._sessions)
        self.assertNotIn(USER, e._waiting)
        self.assertIn(panel, self.deleted())
        self.assert_dashboard()

    def test_old_button_does_not_close_newer_session(self):
        panel = self.open_panel()
        finish = self.finish_data()
        newer = e.save(USER, self.source, self.data)
        e._waiting[USER] = newer["token"]
        self.tap(finish, mid=panel)
        self.assertIs(e.get(USER), newer)
        self.assertEqual(e._waiting.get(USER), newer["token"])

    def test_other_user_cannot_close_session(self):
        panel = self.open_panel()
        self.tap(self.finish_data(), mid=panel, user=OTHER)
        self.assertIs(e.get(USER), self.rec)


if __name__ == "__main__":
    unittest.main()
