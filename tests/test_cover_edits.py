import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import cover_edits as e, cover_handlers as ch, handlers as h, config
import test_cover_uploads as uploads

ADMIN = config.ADMIN_CHAT_ID


class TestThumbnailEdits(unittest.TestCase):
    def setUp(self):
        self.u = uploads.TestUploadedPhotos("test_direct_photo_ai_and_typed_thumbnail")
        self.u.setUp()
        self.f = self.u.f
        ch._last_thumbnails.clear()
        self.env = patch.dict(os.environ, {"GROQ_API_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.u.tearDown()
        ch._last_thumbnails.clear()

    def make(self, caption="اعتراضات لندن"):
        self.u.route(self.u.photo(caption=caption))
        _, design = self.u.buttons()
        self.f.cb(design)
        return self.actions()

    def actions(self):
        kw = self.u.last()
        self.assertIn("thumbnail", kw["filename"])
        row = kw["reply_markup"].inline_keyboard[0]
        self.assertEqual([b.text for b in row], ["🔄 نسخه دیگه", "✏️ تغییر یا ویرایش"])
        from app.security import valid_callback_data
        self.assertTrue(all(valid_callback_data(b.callback_data) for b in row))
        return row[0].callback_data, row[1].callback_data

    def params(self):
        return dict(ch._last_thumbnails[ADMIN]["params"])

    def edit(self, data, instruction):
        click = self.f.update(data=data)
        asyncio.run(h.handle_callback(click, self.f.context))
        call = click.message.reply_text.call_args
        self.assertEqual(call.args[0], ch.EDIT_PROMPT)
        self.assertEqual(call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "cover:cancel")
        return self.f.send(instruction)

    def test_variations_and_cumulative_fallback_edits(self):
        old_again, old_edit = self.make()
        previous = self.u.last_file()
        again, edit = old_again, old_edit
        for _ in range(8):
            self.f.cb(again)
            self.actions()
            current = self.u.last_file()
            self.assertNotEqual(previous, current)
            previous = current
            self.assertEqual(self.params()["headline"], "اعتراضات لندن")
            again, edit = self.actions()

        # An older button for the same thumbnail still edits the latest version.
        latest = self.params()
        self.edit(old_edit, "تیتر رو بکن آزادی ایران، رنگ قرمز")
        p = self.params()
        self.assertEqual(p["headline"], "آزادی ایران")
        self.assertEqual(p["accent"], "#E5232B")
        self.assertEqual(p["style"], latest["style"])

        _, edit = self.actions()
        self.edit(edit, "متن سمت چپ")
        p = self.params()
        self.assertEqual(p["text_side"], "left")
        self.assertEqual(p["headline"], "آزادی ایران")
        self.assertEqual(p["accent"], "#E5232B")

        _, edit = self.actions()
        self.edit(edit, "متن رو حذف کن، عکس بزرگ‌تر")
        p = self.params()
        self.assertTrue(p["hide_text"])
        again, _ = self.actions()
        self.f.cb(again)
        self.assertTrue(self.params()["hide_text"])
        self.assertIn("تغییر یا ویرایش", self.u.last()["caption"])
        self.f.extract.assert_not_called()
        kinds = [x[0] for x in self.f.events]
        self.assertEqual(kinds.count("send"), kinds.count("archive"))

    def test_groq_discovers_models_and_parses_json(self):
        _, edit = self.make()
        calls = []

        def request(path, key, body=None, timeout=12):
            calls.append((path, body))
            if path == "models":
                return {"data": [
                    {"id": "whisper-large-v3"},
                    {"id": "qwen/qwen3.8-27b"},
                    {"id": "openai/gpt-oss-120b"},
                ]}
            return {"choices": [{"message": {"content": json.dumps({
                "headline": "آزادی ایران", "subtitle": "لندن",
                "accent": "#E5232B", "text_side": "left", "image_scale": 1.2,
                "style": "split", "unknown": "ignored",
            }, ensure_ascii=False)}}]}

        e._cache.update(at=0, ids=[])
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}), patch.object(e, "_request", side_effect=request):
            self.edit(edit, "تیتر رو بکن آزادی ایران، رنگ قرمز")
        self.assertEqual(calls[0][0], "models")
        self.assertEqual(calls[1][1]["model"], "openai/gpt-oss-120b")
        p = self.params()
        self.assertEqual((p["headline"], p["subtitle"], p["text_side"]), ("آزادی ایران", "لندن", "left"))
        self.actions()

        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}), patch.object(e, "_request", side_effect=OSError("offline")):
            e._cache.update(at=0, ids=[])
            changes, provider = e.parse("رنگ آبی", p)
        self.assertEqual(provider, "rules")
        self.assertEqual(changes, {"accent": "#2383E8"})

    def test_unknown_cancel_permissions_and_separate_images(self):
        again, edit = self.make()
        before = self.f.bot.send_document.await_count
        other = self.f.cb(again, uid=123)
        self.assertEqual(self.f.bot.send_document.await_count, before)

        sent = self.edit(edit, "چیز نامفهوم")
        self.assertEqual(self.f.bot.send_document.await_count, before)
        self.assertIn(ADMIN, ch._waiting_title)
        self.assertIn(ch.EDIT_PROMPT, sent.message.reply_text.call_args.args[0])
        self.f.cb("cover:cancel")
        self.assertNotIn(ADMIN, ch._waiting_title)

        self.make(caption="عکس دوم")
        self.f.cb(again)
        self.assertEqual(self.params()["headline"], "اعتراضات لندن")


if __name__ == "__main__":
    unittest.main()
