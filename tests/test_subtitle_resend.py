"""Subtitle resend: delivery, auto-delete, restart and rate limiting (no network)."""
import asyncio
import copy
import itertools
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telegram.error import BadRequest

from app import handlers as H, resume, subtitle_resend as R, subtitles as S
from app.security import valid_callback_data

USER = 12345
ARCHIVE = -1005911960638
CAPTION = "متن اصلی ویدیو\n\n@RadoSave_bot\n\nبعد از ۳ دقیقه پاک می‌شود."


class Bot:
    def __init__(self):
        self.ids = itertools.count(100)
        self.calls = []
        self.messages = {}
        self.fail_video = False
        self.fail_archive = False

    def add(self, method, kw, video=None):
        mid = next(self.ids)
        msg = SimpleNamespace(message_id=mid, caption=kw.get("caption"), caption_entities=(),
                              video=video, document=None, chat_id=kw.get("chat_id"))
        self.messages[mid] = msg
        self.calls.append((method, mid, kw))
        return msg

    async def send_video(self, **kw):
        if self.fail_video:
            raise BadRequest("wrong file identifier")
        return self.add("send_video", kw, SimpleNamespace(file_id="FILE-VIDEO", width=1080, height=1920, duration=12))

    async def send_message(self, **kw):
        return self.add("send_message", kw)

    async def copy_message(self, **kw):
        if self.fail_archive:
            raise BadRequest("message to copy not found")
        return self.add("copy_message", kw)

    async def edit_message_reply_markup(self, **kw):
        self.calls.append(("markup", kw["message_id"], kw))

    async def edit_message_text(self, **kw):
        self.calls.append(("edit", kw["message_id"], kw))

    async def delete_message(self, **kw):
        self.calls.append(("delete", kw["message_id"], kw))
        if kw["message_id"] not in self.messages:
            raise BadRequest("Message to delete not found")
        del self.messages[kw["message_id"]]

    async def get_chat(self, chat_id):
        return SimpleNamespace(pinned_message=None)


class ResendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.bot = Bot()
        self.ctx = SimpleNamespace(bot=self.bot)
        self.remote = None
        self.reset_memory()
        self.stack.enter_context(patch.object(H, "DATA_DIR", str(self.root)))
        self.stack.enter_context(patch.object(H, "get_archive_channel_id", return_value=ARCHIVE))
        self.stack.enter_context(patch.object(H, "_request_auto_delete_remote_sync", return_value=None))
        self.stack.enter_context(patch.object(H, "AUTO_DELETE_SECONDS", 180))
        self.stack.enter_context(patch.object(H, "is_authorized", return_value=True))

        async def save(bot=None):
            self.remote = json.loads(resume._serialize())
            return True

        async def load(bot, force=False):
            if not resume._loaded and self.remote:
                resume._merge_doc(copy.deepcopy(self.remote))
            resume._loaded = True
            return True

        self.old_loaded = resume._loaded
        resume._loaded = True
        self.stack.enter_context(patch.object(resume, "save", side_effect=save))
        self.stack.enter_context(patch.object(resume, "load", side_effect=load))
        self.scheduled = []
        self.real_schedule = H._schedule_auto_delete

        def schedule(bot, chat, mid, *a, **kw):
            self.scheduled.append((chat, mid))
        self.stack.enter_context(patch.object(H, "_schedule_auto_delete", side_effect=schedule))

    async def asyncTearDown(self):
        resume._loaded = self.old_loaded
        self.reset_memory()
        self.stack.close()

    def reset_memory(self):
        R._records.clear()
        R._videos.clear()
        R._archived.clear()
        R._last.clear()
        R._busy.clear()
        R._notice_locks.clear()
        R._refresh_at.clear()
        R._local_loaded_path = None

    async def deliver(self, extras=None):
        msg = await self.bot.send_video(chat_id=USER, video=b"x", caption=CAPTION)
        await H.mirror_small_files_to_archive(self.ctx, USER, [msg.message_id], "private archive caption")
        token = await R.register(self.ctx, USER, USER, msg, CAPTION, extras)
        self.assertIsNotNone(token)
        return msg, token

    async def tap(self, token, user=USER):
        q = SimpleNamespace(data=f"subrs:{token}", answer=AsyncMock(),
                            message=SimpleNamespace(chat_id=user, message_id=1))
        await H.handle_callback(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=user)), self.ctx)
        return q

    async def expire(self, mid):
        await H._auto_delete_after(self.bot, USER, mid, 0, 0)

    def notices(self):
        return [(mid, kw) for method, mid, kw in self.bot.calls
                if method == "send_message" and kw.get("reply_markup") is not None
                and kw["reply_markup"].inline_keyboard[0][0].callback_data.startswith("subrs:")]

    async def test_delete_restart_and_resend_same_video(self):
        msg, token = await self.deliver()
        attached = [kw for method, mid, kw in self.bot.calls if method == "markup" and mid == msg.message_id]
        button = attached[0]["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.text, "🔁 ارسال دوباره")
        self.assertTrue(valid_callback_data(button.callback_data))
        self.assertLessEqual(len(button.callback_data.encode()), 64)
        self.assertEqual(self.notices(), [])
        self.assertIn(token, self.remote["resend"])

        # Simulate a fresh Render container: no local disk and no memory.
        self.reset_memory()
        R._path().unlink()
        resume._loaded = False
        await self.expire(msg.message_id)
        self.assertNotIn(msg.message_id, self.bot.messages)
        notices = self.notices()
        self.assertEqual(len(notices), 1)
        first_notice, kw = notices[0]
        self.assertEqual(kw["text"], R.DELETED_TEXT)
        self.assertFalse(any(mid == first_notice for _, mid in self.scheduled))

        with patch.object(S, "transcribe_audio", side_effect=AssertionError("no transcription")), \
             patch.object(S, "burn_subtitles", side_effect=AssertionError("no burn")):
            await self.tap(token)
        sent = [c for c in self.bot.calls if c[0] == "send_video"][-1]
        self.assertEqual(sent[2]["video"], "FILE-VIDEO")
        self.assertEqual(sent[2]["caption"], CAPTION)
        self.assertTrue(sent[2]["supports_streaming"])
        self.assertIn((USER, sent[1]), self.scheduled)

        await self.expire(sent[1])
        live = [mid for mid, _ in self.notices() if mid in self.bot.messages]
        self.assertEqual(len(live), 1)

        R._last.clear()
        await self.tap(token)
        self.assertEqual(len([c for c in self.bot.calls if c[0] == "send_video"]), 3)

    async def test_rate_limit_and_concurrent_taps(self):
        msg, token = await self.deliver()
        await asyncio.gather(self.tap(token), self.tap(token))
        self.assertEqual(len([c for c in self.bot.calls if c[0] == "send_video"]), 2)
        q = await self.tap(token)
        self.assertEqual(q.answer.call_args.args[0], R.LIMIT_TEXT)
        R._last[USER] -= R.RATE_SECONDS + 0.1
        await self.tap(token)
        self.assertEqual(len([c for c in self.bot.calls if c[0] == "send_video"]), 3)

    async def test_invalid_file_falls_back_to_archive_with_user_caption(self):
        msg, token = await self.deliver(extras=["کپشن کامل"])
        self.bot.fail_video = True
        await self.tap(token)
        copies = [c for c in self.bot.calls if c[0] == "copy_message" and c[2]["chat_id"] == USER]
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0][2]["from_chat_id"], ARCHIVE)
        self.assertEqual(copies[0][2]["caption"], CAPTION)
        self.assertTrue(any(c[0] == "send_message" and c[2].get("text") == "کپشن کامل" for c in self.bot.calls))
        R._last.clear()
        self.bot.fail_archive = True
        q = await self.tap(token)
        self.assertEqual(q.answer.call_args.args[0], R.MISSING_TEXT)

    async def test_missing_and_other_user(self):
        msg, token = await self.deliver()
        q = await self.tap("unknown")
        self.assertEqual(q.answer.call_args.args[0], R.MISSING_TEXT)
        q = await self.tap(token, user=999)
        self.assertIn("حساب دیگه", q.answer.call_args.args[0])
        self.assertEqual(len([c for c in self.bot.calls if c[0] == "send_video"]), 1)

    async def test_large_archived_video_is_copied(self):
        copied = await self.bot.copy_message(chat_id=USER, from_chat_id=ARCHIVE, message_id=77, caption=CAPTION)
        R.note_archive(USER, copied.message_id, ARCHIVE, archive_mid=77)
        token = await R.register(self.ctx, USER, USER, copied, CAPTION)
        await self.tap(token)
        last = self.bot.calls[-1]
        self.assertEqual(last[0], "copy_message")
        self.assertEqual(last[2]["from_chat_id"], ARCHIVE)
        self.assertEqual(last[2]["message_id"], 77)
        self.assertEqual(last[2]["caption"], CAPTION)

    async def test_ordinary_video_deletion_leaves_no_notice(self):
        msg = await self.bot.send_video(chat_id=USER, video=b"x", caption="ordinary")
        await self.expire(msg.message_id)
        self.assertEqual(self.notices(), [])

    async def test_user_already_deleted_video_still_gets_notice(self):
        msg, token = await self.deliver()
        del self.bot.messages[msg.message_id]
        await self.expire(msg.message_id)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.notices()[0][1]["text"], R.DELETED_TEXT)


class DeliveryTests(unittest.TestCase):
    def test_fresh_persian_and_english_deliveries_register_resend(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_subtitle_picker as pt

        for quality in ("best", "en"):
            with self.subTest(quality=quality):
                f = pt.TestInitialSubtitlePicker("test_direct_video") if hasattr(pt.TestInitialSubtitlePicker, "test_direct_video") else None
                if f is None:
                    self.skipTest("picker fixture unavailable")
                f.setUp()
                try:
                    registered = []
                    original = R.register

                    async def capture(*args, **kwargs):
                        result = await original(*args, **kwargs)
                        registered.append((args, result, dict(R._records.get(result, {}))))
                        return result

                    async def run():
                        H.download_semaphore = asyncio.Semaphore(3)
                        pt.prefs._data = {}
                        task = asyncio.create_task(H._process_download(
                            f.query, f.context, "tgvideo:RESEND-" + quality, "subtitle", quality, "fa"))
                        await f.until(lambda: bool(pt.picker._active), task)
                        p = next(iter(pt.picker._active.values()))
                        if p.sender:
                            await p.sender
                        await f.click(p, "s_karaoke")
                        if not p.event.is_set():
                            p.choose(p.choice) if hasattr(p, "choose") else None
                        await asyncio.wait_for(task, 10)

                    with patch.object(R, "register", side_effect=capture), \
                         patch.object(H, "DATA_DIR", str(f.root)), \
                         patch.object(S, "translate_segments_to_english",
                                      return_value=([S.Segment(0, 1, "Hello Iran")], True, "test")):
                        R._local_loaded_path = None
                        asyncio.run(run())
                    self.assertEqual(len(registered), 1)
                    self.assertIsNotNone(registered[0][1])
                    self.assertEqual(registered[0][2]["file_id"], "video")
                finally:
                    f.tearDown()
                    R._records.clear()
                    R._videos.clear()
                    R._local_loaded_path = None


if __name__ == "__main__":
    unittest.main()
