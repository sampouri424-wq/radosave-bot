"""Tests: platform selection prompt shows the platform's custom emoji logo (no network)."""
import asyncio
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telegram.error import BadRequest  # noqa: E402
from app import handlers  # noqa: E402
from app.i18n import t  # noqa: E402
from app.keyboards import PLATFORM_CUSTOM_EMOJI, PLATFORM_CUSTOM_EMOJI_ALT, PLATFORM_ORDER  # noqa: E402
from app.storage import PLATFORMS  # noqa: E402


class Q:
    def __init__(self, data, reject_html=False):
        self.data = data
        self.reject_html = reject_html
        self.calls = []
        self.answers = []
        self.message = SimpleNamespace(chat_id=1, message_id=2)

    async def answer(self, *a, **kw):
        self.answers.append(a)
        return True

    async def edit_message_text(self, text, **kw):
        self.calls.append((text, kw))
        if self.reject_html and kw.get("parse_mode") == "HTML":
            raise BadRequest("Bad Request: ENTITY_TEXT_INVALID")
        return True


def click(platform, uid, reject_html=False):
    q = Q(f"plat:{platform}", reject_html)
    user = SimpleNamespace(id=uid, username="u", full_name="U")
    update = SimpleNamespace(callback_query=q, effective_user=user, effective_message=q.message,
                             effective_chat=SimpleNamespace(id=uid))
    asyncio.run(handlers.handle_callback(update, SimpleNamespace(bot=SimpleNamespace(), bot_data={}, user_data={})))
    return q


class PromptEmojiTests(unittest.TestCase):
    def test_every_platform_both_languages(self):
        self.assertEqual(set(PLATFORM_ORDER), set(PLATFORMS))
        for lang in ("fa", "en"):
            for p in PLATFORM_ORDER:
                plain, rich = handlers.platform_prompt_texts(lang, p)
                lead = t(lang, f"plat_{p}").split(" ", 1)[0]
                self.assertIsNotNone(rich, (lang, p))
                self.assertIn(f'<tg-emoji emoji-id="{PLATFORM_CUSTOM_EMOJI[p]}">{PLATFORM_CUSTOM_EMOJI_ALT[p]}</tg-emoji>', rich, (lang, p))
                self.assertEqual(rich.count("<tg-emoji"), 1)
                self.assertTrue(plain.startswith(lead + " "))
                self.assertFalse(rich.startswith(lead + " "), (lang, p))  # plain emoji replaced by the logo
                self.assertIn("selected" if lang == "en" else "انتخاب شد", rich)
                for bad in ("سلام", "\U0001F1EE\U0001F1F7"):
                    self.assertNotIn(bad, rich)

    def test_pinterest_pin_replaced(self):
        for lang in ("fa", "en"):
            plain, rich = handlers.platform_prompt_texts(lang, "pinterest")
            self.assertTrue(plain.startswith("📌 "))
            self.assertTrue(rich.startswith('<tg-emoji emoji-id="5875500997341617723">📌</tg-emoji> '))
            self.assertIn("GIF", rich)

    def test_callback_sends_html_prompt(self):
        uid = 9100
        for lang in ("fa", "en"):
            for p in PLATFORM_ORDER:
                uid += 1
                handlers.lang_store.set(uid, lang)
                q = click(p, uid)
                self.assertEqual(len(q.calls), 1, (lang, p))
                text, kw = q.calls[0]
                self.assertEqual(kw.get("parse_mode"), "HTML")
                self.assertEqual(text, handlers.platform_prompt_texts(lang, p)[1])
                self.assertIsNotNone(kw.get("reply_markup"))
                self.assertEqual(handlers.flow_store.get_platform(uid), p)

    def test_fallback_to_plain_when_rejected(self):
        uid = 9300
        for lang in ("fa", "en"):
            for p in ("instagram", "pinterest", "x"):
                uid += 1
                handlers.lang_store.set(uid, lang)
                q = click(p, uid, reject_html=True)
                self.assertEqual(len(q.calls), 2, (lang, p))
                self.assertEqual(q.calls[0][1].get("parse_mode"), "HTML")
                text, kw = q.calls[1]
                self.assertIsNone(kw.get("parse_mode"))
                self.assertEqual(text, handlers.platform_prompt_texts(lang, p)[0])
                self.assertIsNotNone(kw.get("reply_markup"))

    def test_html_escaping(self):
        plain, rich = handlers.platform_prompt_texts("fa", "youtube")
        self.assertNotIn("<", rich.replace("<tg-emoji", "").replace("</tg-emoji>", ""))


if __name__ == "__main__":
    unittest.main()
