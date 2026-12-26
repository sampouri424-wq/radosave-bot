"""Unit test for the RadoSave support ticket system (no network)."""
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import handlers, support  # noqa: E402
from app.config import ADMIN_CHAT_ID  # noqa: E402
from app.keyboards import platform_keyboard, support_cancel_keyboard  # noqa: E402

ADMIN = ADMIN_CHAT_ID
USER = 555000111
checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


class FakeBot:
    def __init__(self):
        self.sent = []
        self.copied = []
        self.next_id = 1000

    def _id(self):
        self.next_id += 1
        return self.next_id

    async def send_message(self, chat_id, text, **kw):
        mid = self._id()
        self.sent.append(SimpleNamespace(chat_id=chat_id, text=text, message_id=mid, kw=kw))
        return SimpleNamespace(message_id=mid)

    async def copy_message(self, chat_id, from_chat_id, message_id, **kw):
        mid = self._id()
        self.copied.append(SimpleNamespace(chat_id=chat_id, from_chat_id=from_chat_id,
                                           message_id=message_id, new_id=mid, kw=kw))
        return SimpleNamespace(message_id=mid)


class FakeMsg:
    def __init__(self, chat_id, text=None, reply_to=None, **media):
        self.chat_id = chat_id
        self.message_id = 7
        self.text = text
        self.caption = media.pop("caption", None)
        self.reply_to_message = reply_to
        self.replies = []
        for k in ("photo", "video", "document", "audio", "voice", "animation", "sticker", "video_note"):
            setattr(self, k, media.get(k))

    async def reply_text(self, text, **kw):
        self.replies.append((text, kw))
        return SimpleNamespace(message_id=1)


def make_update(msg, user_id, username="someone", full_name="Test User"):
    user = SimpleNamespace(id=user_id, username=username, full_name=full_name, first_name=full_name)
    return SimpleNamespace(effective_message=msg, effective_user=user,
                           effective_chat=SimpleNamespace(id=msg.chat_id), callback_query=None)


def ctx(bot, data=None):
    return SimpleNamespace(bot=bot, user_data={} if data is None else data)


async def main():
    check("ADMIN_CHAT_ID default is 2066398246", ADMIN == 2066398246)

    # main menu has Support button
    kb = platform_keyboard("fa")
    cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
    labels = [b.text for row in kb.inline_keyboard for b in row]
    check("main menu has support:open button", "support:open" in cbs)
    check("support button label FA", any("پشتیبانی" in l for l in labels))
    kb_en = platform_keyboard("en")
    check("support button label EN", any("Support" in b.text for row in kb_en.inline_keyboard for b in row))
    sk = support_cancel_keyboard("fa")
    check("support screen has Back button", any(b.callback_data == "support:cancel" for row in sk.inline_keyboard for b in row)
          and len([b for row in sk.inline_keyboard for b in row]) >= 2)

    handlers.lang_store.set(USER, "fa")

    # /support -> awaiting state + prompt with back
    bot = FakeBot()
    c = ctx(bot)
    m = FakeMsg(USER, text="/support")
    await support.support_command(make_update(m, USER), c)
    check("/support sets awaiting_support", c.user_data.get("awaiting_support") is True)
    check("/support prompt shows back/cancel", m.replies and any(
        b.callback_data == "support:cancel" for row in m.replies[0][1]["reply_markup"].inline_keyboard for b in row))

    # user sends ticket text
    m2 = FakeMsg(USER, text="دانلود یوتیوب کار نمی‌کنه")
    await support.route_text_message(make_update(m2, USER), c)
    admin_msgs = [s for s in bot.sent if s.chat_id == ADMIN]
    check("ticket header sent to admin", len(admin_msgs) >= 1 and "New support ticket" in admin_msgs[0].text)
    header = admin_msgs[0].text if admin_msgs else ""
    check("header has name, username, id, lang, UID tag",
          "Test User" in header and "@someone" in header and str(USER) in header and "fa" in header
          and f"[#UID:{USER}]" in header and "ریپلای" in header)
    check("ticket content with UID tag sent to admin",
          any(s.chat_id == ADMIN and "دانلود یوتیوب" in s.text and f"[#UID:{USER}]" in s.text for s in bot.sent))
    check("user got confirmation", m2.replies and "ارسال شد" in m2.replies[0][0])
    check("awaiting_support cleared after send", not c.user_data.get("awaiting_support"))
    check("confirmation has Back to menu", m2.replies and any(
        b.callback_data == "menu:platforms" for row in m2.replies[0][1]["reply_markup"].inline_keyboard for b in row))

    header_id = admin_msgs[0].message_id
    content_id = [s for s in bot.sent if s.chat_id == ADMIN and "دانلود یوتیوب" in s.text][0].message_id

    # admin replies to header (in-memory map)
    handlers.lang_store.set(USER, "fa")
    reply = FakeMsg(ADMIN, text="درود، درست شد", reply_to=SimpleNamespace(message_id=header_id, text=header, caption=None, reply_to_message=None))
    await support.route_text_message(make_update(reply, ADMIN), ctx(bot))
    to_user = [s for s in bot.sent if s.chat_id == USER]
    check("admin reply delivered to user with prefix", to_user and to_user[-1].text.startswith("📩 پاسخ پشتیبانی:") and "درست شد" in to_user[-1].text)
    check("admin got confirmation", reply.replies and reply.replies[-1][0] == "✅ پاسخ شما برای کاربر ارسال شد.")

    # admin replies to content message
    reply2 = FakeMsg(ADMIN, text="ok2", reply_to=SimpleNamespace(message_id=content_id, text="x", caption=None, reply_to_message=None))
    await support.route_text_message(make_update(reply2, ADMIN), ctx(bot))
    check("reply to ticket content routed", [s for s in bot.sent if s.chat_id == USER][-1].text.endswith("ok2"))

    # simulate Render restart: clear map, reply to old header -> parse [#UID]
    support._ticket_map.clear()
    reply3 = FakeMsg(ADMIN, text="after restart", reply_to=SimpleNamespace(message_id=header_id, text=header, caption=None, reply_to_message=None))
    await support.route_text_message(make_update(reply3, ADMIN), ctx(bot))
    last = [s for s in bot.sent if s.chat_id == USER][-1]
    check("[#UID] fallback after restart (header text)", last.text.endswith("after restart"))

    # fallback from caption
    reply4 = FakeMsg(ADMIN, text="cap reply", reply_to=SimpleNamespace(message_id=99999, text=None, caption=f"screenshot\n[#UID:{USER}]", reply_to_message=None))
    await support.route_text_message(make_update(reply4, ADMIN), ctx(bot))
    check("[#UID] fallback from caption", [s for s in bot.sent if s.chat_id == USER][-1].text.endswith("cap reply"))

    # photo ticket
    bot2 = FakeBot()
    c2 = ctx(bot2, {"awaiting_support": True})
    pm = FakeMsg(USER, photo=[object()], caption="این خطا")
    await support.route_media_message(make_update(pm, USER), c2)
    check("photo ticket copied to admin with UID caption",
          bot2.copied and bot2.copied[0].chat_id == ADMIN and f"[#UID:{USER}]" in bot2.copied[0].kw.get("caption", ""))
    check("photo ticket exits awaiting", not c2.user_data.get("awaiting_support"))

    # sticker ticket -> marker with UID
    bot3 = FakeBot()
    sm = FakeMsg(USER, sticker=object())
    await support.route_media_message(make_update(sm, USER), ctx(bot3, {"awaiting_support": True}))
    check("sticker ticket gets UID marker", any(f"[#UID:{USER}]" in s.text for s in bot3.sent if s.chat_id == ADMIN and "بالا" in s.text))

    # media outside support mode ignored
    bot4 = FakeBot()
    nm = FakeMsg(USER, photo=[object()])
    await support.route_media_message(make_update(nm, USER), ctx(bot4))
    check("media outside support mode ignored", not bot4.sent and not bot4.copied and not nm.replies)

    # admin sends link without reply -> normal link flow
    called = []
    orig = handlers.handle_link_message

    async def fake_link(update, context):
        called.append(update.effective_message.text)
    handlers.handle_link_message = fake_link
    try:
        lm = FakeMsg(ADMIN, text="https://www.instagram.com/p/abc/")
        await support.route_text_message(make_update(lm, ADMIN), ctx(bot))
        check("admin link without reply goes to normal download flow", called == ["https://www.instagram.com/p/abc/"])

        # admin replies to a non-ticket message with a link -> normal flow
        lm2 = FakeMsg(ADMIN, text="https://youtu.be/xyz", reply_to=SimpleNamespace(message_id=424242, text="hello", caption=None, reply_to_message=None))
        await support.route_text_message(make_update(lm2, ADMIN), ctx(bot))
        check("admin reply to non-ticket falls through to link flow", called[-1] == "https://youtu.be/xyz")

        # normal user link (not awaiting) -> link flow
        lm3 = FakeMsg(USER, text="https://youtu.be/xyz")
        await support.route_text_message(make_update(lm3, USER), ctx(bot))
        check("normal user link unaffected", len(called) == 3)

        # user awaiting support sends a link -> ticket, not download
        bot5 = FakeBot()
        c5 = ctx(bot5, {"awaiting_support": True})
        lm4 = FakeMsg(USER, text="https://youtu.be/problem")
        await support.route_text_message(make_update(lm4, USER), c5)
        check("link sent in support mode becomes a ticket", len(called) == 3 and any(s.chat_id == ADMIN for s in bot5.sent))
    finally:
        handlers.handle_link_message = orig

    # admin replies with a photo
    bot6 = FakeBot()
    support._map_put(777, USER, "en", 777)
    pr = FakeMsg(ADMIN, photo=[object()], reply_to=SimpleNamespace(message_id=777, text=None, caption=None, reply_to_message=None))
    pr.message_id = 55
    await support.route_media_message(make_update(pr, ADMIN), ctx(bot6))
    check("admin photo reply: prefix in user lang + copied photo",
          bot6.sent and bot6.sent[0].chat_id == USER and bot6.sent[0].text == "📩 Support reply:"
          and bot6.copied and bot6.copied[0].chat_id == USER)

    # callback: open and cancel
    edits = []
    orig_edit = handlers.safe_edit_message_text

    async def fake_edit(query, text, **kw):
        edits.append((text, kw))
    handlers.safe_edit_message_text = fake_edit
    try:
        class Q:
            def __init__(self, data):
                self.data = data
                self.message = SimpleNamespace(chat_id=USER)
            async def answer(self, *a, **k):
                return True
        cc = ctx(FakeBot())
        u = SimpleNamespace(callback_query=Q("support:open"), effective_user=SimpleNamespace(id=USER), effective_chat=SimpleNamespace(id=USER))
        await handlers.handle_callback(u, cc)
        check("support:open callback sets awaiting", cc.user_data.get("awaiting_support") is True and "پشتیبانی" in edits[-1][0])
        u2 = SimpleNamespace(callback_query=Q("support:cancel"), effective_user=SimpleNamespace(id=USER), effective_chat=SimpleNamespace(id=USER))
        await handlers.handle_callback(u2, cc)
        check("support:cancel clears awaiting and shows menu", not cc.user_data.get("awaiting_support")
              and any(b.callback_data == "support:open" for row in edits[-1][1]["reply_markup"].inline_keyboard for b in row))
    finally:
        handlers.safe_edit_message_text = orig_edit

    # bounded map
    support._ticket_map.clear()
    for i in range(support._TICKET_MAP_MAX + 10):
        support._map_put(i, USER, "fa", i)
    check("ticket map bounded to 2000", len(support._ticket_map) == 2000)

    # rules
    from app import i18n
    all_text = " ".join(v for d in i18n.STRINGS.values() for v in d.values()) + open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "support.py"), encoding="utf-8").read()
    check("no 'سلام' and no IR flag emoji", "سلام" not in all_text and "\U0001F1EE\U0001F1F7" not in all_text)

    failed = [n for n, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
    sys.exit(1 if failed else 0)


asyncio.run(main())
