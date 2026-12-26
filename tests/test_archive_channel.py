"""Tests for the private Telegram archive channel (permanent cache for files > 49 MB)."""
import asyncio
import datetime
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["TELEGRAM_API_ID"] = "12345"
os.environ["TELEGRAM_API_HASH"] = "dummyhash"
os.environ.pop("ARCHIVE_CHANNEL_ID", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telegram import Update  # noqa: E402
from telegram.error import BadRequest  # noqa: E402
from telegram.ext import CommandHandler, MessageHandler, filters  # noqa: E402

from app import downloader, handlers, mtproto_uploader, support  # noqa: E402
from app.config import ADMIN_CHAT_ID  # noqa: E402
from app.i18n import t  # noqa: E402
import bot as bot_module  # noqa: E402

MB = 1024 * 1024
ARCHIVE = -1001234567890
checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


class FakeBot:
    id = 777000111

    def __init__(self):
        self.copies = []
        self.forwards = []
        self.videos = []
        self.audios = []
        self.sent = []
        self.fail_copy_from = set()
        self.admin_of = set()
        self.deleted = []

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        if from_chat_id in self.fail_copy_from:
            raise BadRequest("Message to copy not found")
        self.copies.append(dict(chat_id=chat_id, from_chat_id=from_chat_id, message_id=message_id, caption=caption))
        return SimpleNamespace(message_id=5000 + len(self.copies))

    async def forward_message(self, *a, **kw):
        self.forwards.append((a, kw))
        raise AssertionError("forward_message must not be used")

    async def forward_messages(self, *a, **kw):
        self.forwards.append((a, kw))
        raise AssertionError("forward_messages must not be used")

    async def send_video(self, chat_id, video, caption=None, **kw):
        self.videos.append((chat_id, caption))
        return SimpleNamespace(video=SimpleNamespace(file_id="VID_SMALL"), message_id=11)

    async def send_audio(self, chat_id, audio, caption=None, **kw):
        self.audios.append((chat_id, caption))
        return SimpleNamespace(audio=SimpleNamespace(file_id="AUD_SMALL"), message_id=12)

    async def send_document(self, chat_id, document, caption=None, **kw):
        return SimpleNamespace(document=SimpleNamespace(file_id="DOC_SMALL"), message_id=13)

    async def send_chat_action(self, **kw):
        return True

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=99)

    async def get_chat_member(self, chat_id, user_id):
        assert user_id == self.id
        return SimpleNamespace(status="administrator" if chat_id in self.admin_of else "member")


class FakeMsg:
    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.deleted = False
        self.edits = []

    async def delete(self):
        self.deleted = True

    async def edit_text(self, text, **kw):
        self.edits.append(text)


class FakeQuery:
    def __init__(self, chat_id):
        self.message = FakeMsg(chat_id)
        self.from_user = SimpleNamespace(id=chat_id)

    async def edit_message_text(self, text, **kw):
        self.message.edits.append(text)


downloads = []
mt_sends = []
state = {"size": 60 * MB, "archive_fail": False, "small": False}


def fake_download_video(url, output_dir, quality, user_id=None):
    downloads.append((url, quality))
    p = Path(output_dir) / "v.mp4"
    with p.open("wb") as fh:
        fh.truncate(state["size"])
    return downloader.DownloadResult([downloader.MediaItem(p, "video")], "t")


async def fake_send_large_file(chat_id, file_path, kind, caption, parse_mode=None, title=None):
    mt_sends.append(dict(chat_id=chat_id, kind=kind, caption=caption))
    if state["archive_fail"] and chat_id == ARCHIVE:
        raise RuntimeError("CHAT_ADMIN_REQUIRED")
    # Telethon returns marked ids: -100... for channels
    return SimpleNamespace(id=700 + len(mt_sends), chat_id=chat_id)


handlers.download_video = fake_download_video
mtproto_uploader.send_large_file = fake_send_large_file
handlers.probe_media = lambda p: {}

bot = FakeBot()
ctx = SimpleNamespace(bot=bot)


def reset_archive(value=None):
    handlers._runtime_archive_channel_id = value


def run(chat_id, url, quality="720"):
    q = FakeQuery(chat_id)
    asyncio.run(handlers._process_download(q, ctx, url, "video", quality, "fa"))
    return q


PROMO = t("fa", "promo_caption")

# ===================== >49 MB with archive configured =====================
reset_archive(ARCHIVE)
URL = "https://youtu.be/arch0000001"
key = handlers._cache_key(URL, "video", "720")
handlers.file_id_cache_drop(key)
run(1001, URL)
check(">49MB: uploaded once via MTProto to archive channel", len(mt_sends) == 1 and mt_sends[0]["chat_id"] == ARCHIVE)
check(">49MB: delivered to user via copy_message from archive",
      len(bot.copies) == 1 and bot.copies[0]["chat_id"] == 1001 and bot.copies[0]["from_chat_id"] == ARCHIVE)
check(">49MB: copy_message carries promo caption", bot.copies and bot.copies[0]["caption"] == PROMO)
check(">49MB: no forward API used", not bot.forwards)
archived_msg = bot.copies[0]["message_id"] if bot.copies else None
check(">49MB: cache stores (archive_channel_id, archive_msg_id)",
      handlers.file_id_cache_get(key) == [("copy", ARCHIVE, archived_msg)])

# subsequent request by another user: cache hit, no download, no MTProto upload
n_dl, n_mt, n_cp = len(downloads), len(mt_sends), len(bot.copies)
run(2002, "https://www.youtube.com/watch?v=arch0000001&feature=share")
check("repeat: zero downloads", len(downloads) == n_dl)
check("repeat: zero MTProto uploads", len(mt_sends) == n_mt)
check("repeat: copy_message from archive channel to new user",
      len(bot.copies) == n_cp + 1 and bot.copies[-1]["chat_id"] == 2002
      and bot.copies[-1]["from_chat_id"] == ARCHIVE and bot.copies[-1]["message_id"] == archived_msg)

# archive refs survive the 24h TTL
with handlers._file_id_cache_lock:
    stored_at, items = handlers._file_id_cache[key]
    handlers._file_id_cache[key] = (stored_at - 3 * handlers._FILE_ID_CACHE_TTL, items)
check("archive cache entry does not expire after TTL", handlers.file_id_cache_get(key) == [("copy", ARCHIVE, archived_msg)])

# ===================== fallback: archive upload fails =====================
state["archive_fail"] = True
URL2 = "https://youtu.be/arch0000002"
key2 = handlers._cache_key(URL2, "video", "720")
mt_sends.clear(); bot.copies.clear()
run(3003, URL2)
check("archive upload failure: tried archive first", mt_sends and mt_sends[0]["chat_id"] == ARCHIVE)
check("archive upload failure: fell back to direct MTProto upload to user",
      len(mt_sends) == 2 and mt_sends[1]["chat_id"] == 3003)
check("archive upload failure: no copy attempted", not bot.copies)
check("archive upload failure: cache uses user-chat message ref",
      (handlers.file_id_cache_get(key2) or [[None, None]])[0][1] == 3003)
state["archive_fail"] = False

# ===================== fallback: copy from archive fails =====================
bot.fail_copy_from.add(ARCHIVE)
URL3 = "https://youtu.be/arch0000003"
key3 = handlers._cache_key(URL3, "video", "720")
mt_sends.clear()
run(4004, URL3)
check("archive copy failure: user still gets file via direct MTProto upload",
      [s["chat_id"] for s in mt_sends] == [ARCHIVE, 4004])
check("archive copy failure: archive ref kept for later requests",
      (handlers.file_id_cache_get(key3) or [[None, None]])[0][1] == ARCHIVE)
bot.fail_copy_from.clear()

# ===================== no archive configured: unchanged behaviour =====================
reset_archive(None)
URL4 = "https://youtu.be/arch0000004"
key4 = handlers._cache_key(URL4, "video", "720")
mt_sends.clear(); bot.copies.clear()
run(5005, URL4)
check("no archive: large file uploaded directly to user as before",
      len(mt_sends) == 1 and mt_sends[0]["chat_id"] == 5005 and not bot.copies)
check("no archive: cache stores user-chat copy ref", (handlers.file_id_cache_get(key4) or [[None, None]])[0][1] == 5005)

# ===================== <=49 MB unchanged =====================
reset_archive(ARCHIVE)
state["size"] = 10 * MB
URL5 = "https://youtu.be/arch0000005"
key5 = handlers._cache_key(URL5, "video", "720")
mt_sends.clear(); bot.copies.clear(); bot.videos.clear()
run(6006, URL5)
check("<=49MB: sent with Bot API, no MTProto, no archive",
      len(bot.videos) == 1 and bot.videos[0][0] == 6006 and not mt_sends and not bot.copies)
check("<=49MB: file_id cached", handlers.file_id_cache_get(key5) == [("video", "VID_SMALL")])
n_dl = len(downloads)
run(7007, URL5)
check("<=49MB repeat: served by file_id without download", len(downloads) == n_dl and len(bot.videos) == 2 and bot.videos[-1][0] == 7007)
state["size"] = 60 * MB

# ===================== /setarchive channel post =====================
reset_archive(None)


def channel_post_update(chat_id, text, title="RadoSave Archive"):
    payload = {"update_id": 1, "channel_post": {
        "message_id": 5, "date": int(datetime.datetime.now().timestamp()),
        "chat": {"id": chat_id, "title": title, "type": "channel"},
        "text": text, "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
    }}
    return Update.de_json(payload, bot)

u = channel_post_update(ARCHIVE, "/setarchive")
check("/setarchive channel post is not swallowed by command/text handlers",
      not MessageHandler(filters.TEXT & ~filters.COMMAND, lambda *a: None).check_update(u))
check("/setarchive channel post matches the channel-post handler",
      bool(MessageHandler(filters.UpdateType.CHANNEL_POST, lambda *a: None).check_update(u)))

bot.admin_of.add(ARCHIVE)
bot.sent.clear()
deleted = []
orig_delete = None
asyncio.run(handlers.handle_archive_channel_post(u, ctx))
check("/setarchive: archive bound to channel id", handlers.get_archive_channel_id() == ARCHIVE)
check("/setarchive: admin DM confirmation in Persian with id",
      bot.sent and bot.sent[-1][0] == ADMIN_CHAT_ID and str(ARCHIVE) in bot.sent[-1][1]
      and "RadoSave Archive" in bot.sent[-1][1] and "درود" in bot.sent[-1][1])

reset_archive(None)
OTHER = -1009999999999
u = channel_post_update(OTHER, "/setarchive@RadoSave_bot")
asyncio.run(handlers.handle_archive_channel_post(u, ctx))
check("/setarchive: rejected when bot is not admin of the channel", handlers.get_archive_channel_id() is None)

u = channel_post_update(ARCHIVE, "hello everyone")
asyncio.run(handlers.handle_archive_channel_post(u, ctx))
check("channel post without /setarchive ignored", handlers.get_archive_channel_id() is None)

# ===================== owner forwards a channel message =====================


def fwd_update(sender_id, src_chat_id, title="RadoSave Archive", text="post"):
    payload = {"update_id": 2, "message": {
        "message_id": 9, "date": int(datetime.datetime.now().timestamp()),
        "chat": {"id": sender_id, "type": "private", "first_name": "x"},
        "from": {"id": sender_id, "is_bot": False, "first_name": "x"},
        "text": text,
        "forward_origin": {"type": "channel", "date": int(datetime.datetime.now().timestamp()),
                            "chat": {"id": src_chat_id, "title": title, "type": "channel"}, "message_id": 3},
    }}
    return Update.de_json(payload, bot)


class ReplyMsg:
    def __init__(self, base):
        self._b = base
        self.replies = []

    def __getattr__(self, name):
        return getattr(self._b, name)

    async def reply_text(self, text, **kw):
        self.replies.append(text)


reset_archive(None)
bot.sent.clear()
u = fwd_update(ADMIN_CHAT_ID, ARCHIVE)
handled = asyncio.run(support.route_text_message(u, SimpleNamespace(bot=bot, user_data={})) or asyncio.sleep(0))
check("owner forward from channel: bound", handlers.get_archive_channel_id() == ARCHIVE)
check("owner forward from channel: admin DM confirmation", bot.sent and str(ARCHIVE) in bot.sent[-1][1])

reset_archive(None)
bot.sent.clear()
u = fwd_update(ADMIN_CHAT_ID, OTHER)
asyncio.run(support.route_text_message(u, SimpleNamespace(bot=bot, user_data={})))
check("owner forward from channel where bot is not admin: rejected", handlers.get_archive_channel_id() is None)
check("owner forward rejected: admin informed", bool(bot.sent) and bot.sent[-1][0] == ADMIN_CHAT_ID and "ادمین نیست" in bot.sent[-1][1])

reset_archive(None)
bot.sent.clear()
u = fwd_update(555555, ARCHIVE)
try:
    asyncio.run(support.route_text_message(u, SimpleNamespace(bot=bot, user_data={})))
except Exception:
    pass
check("non-owner forward from channel: not bound", handlers.get_archive_channel_id() is None)

# media forward (e.g. a video post) from owner
reset_archive(None)
payload = {"update_id": 3, "message": {
    "message_id": 10, "date": int(datetime.datetime.now().timestamp()),
    "chat": {"id": ADMIN_CHAT_ID, "type": "private", "first_name": "x"},
    "from": {"id": ADMIN_CHAT_ID, "is_bot": False, "first_name": "x"},
    "video": {"file_id": "v", "file_unique_id": "vu", "width": 1, "height": 1, "duration": 1},
    "forward_origin": {"type": "channel", "date": int(datetime.datetime.now().timestamp()),
                        "chat": {"id": ARCHIVE, "title": "RadoSave Archive", "type": "channel"}, "message_id": 4},
}}
u = Update.de_json(payload, bot)
asyncio.run(support.route_media_message(u, SimpleNamespace(bot=bot, user_data={})))
check("owner forward of channel video post: bound", handlers.get_archive_channel_id() == ARCHIVE)

# env var config
reset_archive(None)
handlers.ARCHIVE_CHANNEL_ID = ARCHIVE
check("ARCHIVE_CHANNEL_ID env used when no runtime binding", handlers.get_archive_channel_id() == ARCHIVE)
handlers.ARCHIVE_CHANNEL_ID = None

# standing rules
src = Path("app/handlers.py").read_text() + Path("app/support.py").read_text()
check("standing rules: no salam, no IR flag emoji", "سلام" not in src and "\U0001F1EE\U0001F1F7" not in src)

failed = [n for n, ok in checks if not ok]
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
