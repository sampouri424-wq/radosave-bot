import asyncio
import io
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from PIL import Image
from telegram import Update, Bot
from app import config, covers, cover_ai, cover_design, cover_handlers as ch, handlers as h, support
import test_covers

ADMIN = config.ADMIN_CHAT_ID


def image_bytes(fmt="JPEG", size=(320, 180)):
    out = io.BytesIO()
    Image.new("RGB", size, (30, 120, 200)).save(out, fmt)
    return out.getvalue()


class TestUploadedPhotos(unittest.TestCase):
    def setUp(self):
        self.f = test_covers.TestCoverFlow("test_force_join")
        self.f.setUp()
        self.f.files["small"] = image_bytes(size=(90, 50))
        self.f.files["large"] = image_bytes()
        self.f.files["doc"] = image_bytes("PNG", (400, 300))
        self.bind = patch.object(h, "maybe_bind_archive_from_forward", AsyncMock(return_value=False))
        self.bind.start()

    def tearDown(self):
        self.bind.stop()
        self.f.tearDown()

    def photo(self, caption=None, uid=ADMIN, document=False):
        u = self.f.update(uid=uid)
        m = u.message
        m.caption = caption
        m.reply_to_message = None
        m.photo = ()
        m.document = None
        m.video = None
        if document:
            m.document = SimpleNamespace(file_id="doc", file_size=len(self.f.files["doc"]),
                                         mime_type="image/png", file_name="photo.png")
        else:
            # Intentionally unordered: the largest image must be selected by resolution.
            m.photo = (
                SimpleNamespace(file_id="large", width=320, height=180, file_size=len(self.f.files["large"])),
                SimpleNamespace(file_id="small", width=90, height=50, file_size=len(self.f.files["small"])),
            )
        return u

    def route(self, u):
        fn = support.route_document_message if u.message.document else support.route_media_message
        asyncio.run(fn(u, self.f.context))

    def last(self):
        return self.f.bot.send_document.await_args.kwargs

    def buttons(self, kw=None):
        kw = kw or self.last()
        rows = kw["reply_markup"].inline_keyboard
        return rows[0][0].callback_data, rows[1][0].callback_data

    def last_file(self):
        fid = list(self.f.files)[-1]
        return self.f.files[fid]

    def assert_clean(self, text):
        self.assertNotIn("سلام", text)
        self.assertNotIn("\U0001f1ee\U0001f1f7", text)

    def test_direct_photo_ai_and_typed_thumbnail(self):
        self.route(self.photo())
        self.f.bot.get_file.assert_awaited_once_with("large")
        self.assertEqual(self.last_file(), self.f.files["large"])
        first = self.last()
        caption = first["caption"]
        self.assertIn("✨ بهبود با هوش مصنوعی: همین عکس رو باکیفیت‌تر می‌کنه.", caption)
        self.assertIn("🎨 ساخت تامنیل: یه طرح به سبک یوتیوب می‌سازه.", caption)
        self.assertIn("برای تامنیل بعد از زدن دکمه، تیترش رو ازت می‌پرسم.", caption)
        ai, design = self.buttons(first)
        self.assertEqual([e[0] for e in self.f.events], ["send", "archive", "delete"])

        def fake_upscale(src, out):
            with Image.open(src) as im:
                self.assertEqual(im.size, (320, 180))
            c = test_covers.make_image(Path(out) / "ai.jpg", (640, 360))
            return c.path, c.width, c.height, "fake"

        with patch.object(cover_ai, "upscale", side_effect=fake_upscale):
            self.f.cb(ai)
        self.assertIn("cover_ai", self.last()["filename"])
        self.assertIn("ساخت تامنیل", self.last()["caption"])

        u = self.f.update(data=design)
        asyncio.run(h.handle_callback(u, self.f.context))
        call = u.message.reply_text.call_args
        self.assertEqual(call.args[0], "تیتر یا موضوع تامنیل رو بنویس (مثلاً: اعتراضات لندن)")
        cancel = call.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(cancel.callback_data, "cover:cancel")
        self.assertEqual(cancel.icon_custom_emoji_id, "5873141887770043052")

        with patch.object(cover_design, "make_thumbnail", wraps=cover_design.make_thumbnail) as make:
            self.f.send("اعتراضات لندن")
            self.assertEqual(make.call_args.args[2], "اعتراضات لندن")
        self.assertIn("thumbnail", self.last()["filename"])
        self.assertIn("🔄 نسخه دیگه", self.last()["caption"])
        self.assertLessEqual(len(self.last()["caption"].encode("utf-16-le")) // 2, 1024)
        self.f.extract.assert_not_called()
        for c in self.f.bot.send_document.await_args_list:
            self.assert_clean(c.kwargs["caption"])

        # Pressing the same button again lets the user type another headline.
        self.f.cb(design)
        self.assertIn(ADMIN, ch._waiting_title)
        self.f.cb("cover:cancel")
        self.assertNotIn(ADMIN, ch._waiting_title)

    def test_captioned_document_in_cover_mode(self):
        q = self.f.cb("cover:open")
        text = q.edit_message_text.call_args.args[0]
        self.assertIn("لینک ویدیو یا پست رو بفرست، یا خودت یه عکس بفرست. اگه می‌خوای تامنیل بسازی، تیتر یا موضوعش رو توی کپشن عکس بنویس.", text)
        rows = q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([b.callback_data for row in rows for b in row], ["cover:cancel", "cover:back"])
        self.assertTrue(all(b.icon_custom_emoji_id for row in rows for b in row))

        self.route(self.photo(caption="اعتراضات لندن", document=True))
        self.f.bot.get_file.assert_awaited_once_with("doc")
        self.assertTrue(self.last()["filename"].endswith(".png"))
        self.assertEqual(self.last_file(), self.f.files["doc"])
        self.assertIn("تیتر تامنیل: «اعتراضات لندن»", self.last()["caption"])
        self.assertNotIn(ADMIN, ch._waiting_link)

        _, design = self.buttons()
        with patch.object(cover_design, "make_thumbnail", wraps=cover_design.make_thumbnail) as make:
            self.f.cb(design)
            self.assertEqual(make.call_args.args[2], "اعتراضات لندن")
        self.assertNotIn(ADMIN, ch._waiting_title)
        self.assertIn("thumbnail", self.last()["filename"])
        self.f.extract.assert_not_called()

    def test_non_admin_unchanged_and_public_flag(self):
        with patch.object(h, "handle_cookie_document", AsyncMock()) as cookie:
            photo = self.photo(uid=123)
            self.route(photo)
            photo.message.reply_text.assert_not_awaited()
            doc = self.photo(uid=123, document=True)
            self.route(doc)
            cookie.assert_awaited_once()
        self.f.bot.send_document.assert_not_awaited()
        self.f.bot.get_file.assert_not_awaited()

        with patch.dict(os.environ, {"COVER_ADMIN_ONLY": "false"}):
            self.route(self.photo(uid=123))
        self.assertEqual(self.f.bot.send_document.await_count, 1)
        ai, _ = self.buttons()
        self.f.cb(ai, uid=123)
        self.assertEqual(self.f.bot.send_document.await_count, 1)

    def test_support_and_replies_preserved(self):
        self.f.context.user_data[support.AWAITING_KEY] = True
        with patch.object(support, "handle_support_message", AsyncMock()) as ticket:
            self.route(self.photo())
            self.route(self.photo(document=True))
            self.assertEqual(ticket.await_count, 2)
        self.f.context.user_data.clear()

        replied = SimpleNamespace(message_id=777, text=None, caption=None, reply_to_message=None)
        self.f.bot.copy_message = AsyncMock()
        self.f.bot.send_message = AsyncMock()
        support._map_put(777, 123, "fa", 777)
        try:
            u = self.photo()
            u.message.reply_to_message = replied
            self.route(u)
            self.f.bot.copy_message.assert_awaited_once()
        finally:
            support._ticket_map.pop(777, None) if hasattr(support, "_ticket_map") else None
        self.f.bot.send_document.assert_not_awaited()

        replied.message_id = 888
        u = self.photo(document=True)
        u.message.reply_to_message = replied
        self.route(u)
        self.assertEqual(self.f.bot.send_document.await_count, 1)

    def test_errors_force_join_and_fallback(self):
        u = self.photo(document=True)
        u.message.document.file_size = 21 * 1024 * 1024
        self.route(u)
        self.assertIn("۲۰ مگابایت", u.message.reply_text.call_args.args[0])

        self.f.files["doc"] = b"not an image"
        u = self.photo(document=True)
        self.route(u)
        self.f.bot.send_document.assert_not_awaited()
        status = u.message.reply_text.return_value
        self.assertIn("نتونستم این عکس", status.edit_text.call_args.args[0])

        self.f.join.return_value = True
        self.route(self.photo())
        self.f.bot.send_document.assert_not_awaited()
        pending = h.flow_store.pop_pending(ADMIN)
        self.assertEqual(pending.media_type, "cover")
        self.f.join.return_value = False
        status = SimpleNamespace(chat_id=ADMIN, message_id=99, edit_text=AsyncMock(), delete=AsyncMock())
        user = SimpleNamespace(id=ADMIN, username="u", full_name="U", first_name="U", is_bot=False)
        asyncio.run(h._process_download(h._MessageQuery(status, user), self.f.context,
                                        pending.url, pending.media_type, pending.quality, "fa"))
        _, design = self.buttons()

        del self.f.files[list(self.f.files)[-1]]
        with patch.object(cover_design, "make_thumbnail", wraps=cover_design.make_thumbnail) as make:
            self.f.cb(design)
            self.f.send("تیتر جدید")
            self.assertEqual(make.call_args.args[2], "تیتر جدید")
        self.assertIn("thumbnail", self.last()["filename"])
        self.f.extract.assert_not_called()

    def test_fetched_cover_explains_buttons(self):
        self.f.cb("cover:open")
        self.f.send(test_covers.YT)
        self.assertIn(ch.UPLOAD_HELP, self.last()["caption"])
        self.assertIn("برای تامنیل بعد از زدن دکمه", self.last()["caption"])
        _, design = self.buttons()
        u = self.f.update(data=design)
        asyncio.run(h.handle_callback(u, self.f.context))
        self.assertEqual(u.message.reply_text.call_args.args[0], ch.UPLOAD_TITLE_PROMPT)

    def test_real_telegram_update(self):
        bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
        data = {
            "update_id": 1,
            "message": {
                "message_id": 5, "date": 1700000000,
                "chat": {"id": ADMIN, "type": "private"},
                "from": {"id": ADMIN, "is_bot": False, "first_name": "Admin"},
                "caption": "خبر فوری",
                "photo": [
                    {"file_id": "small", "file_unique_id": "s", "width": 90, "height": 50},
                    {"file_id": "large", "file_unique_id": "l", "width": 320, "height": 180},
                ],
            },
        }
        u = Update.de_json(data, bot)
        status = SimpleNamespace(chat_id=ADMIN, message_id=99, edit_text=AsyncMock(), delete=AsyncMock())
        with patch.object(type(u.message), "reply_text", AsyncMock(return_value=status)):
            self.route(u)
        self.f.bot.get_file.assert_awaited_once_with("large")
        self.assertIn("تیتر تامنیل: «خبر فوری»", self.last()["caption"])


if __name__ == "__main__":
    unittest.main()
