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
        self.fail_copy_to = set()
        self.photos = []
        self.admin_of = set()
        self.deleted = []

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        if from_chat_id in self.fail_copy_from or chat_id in self.fail_copy_to:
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

    async def send_voice(self, chat_id, voice, caption=None, **kw):
        self.audios.append((chat_id, caption))
        return SimpleNamespace(voice=SimpleNamespace(file_id="VOICE_SMALL"), message_id=14)

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        self.photos.append((chat_id, caption))
        return SimpleNamespace(photo=[SimpleNamespace(file_id="PHOTO_SMALL")], message_id=15)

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


USERS = {}  # chat_id -> dict(username=..., full_name=...)


class FakeQuery:
    def __init__(self, chat_id):
        self.message = FakeMsg(chat_id)
        info = USERS.get(chat_id, {})
        self.from_user = SimpleNamespace(id=chat_id, username=info.get("username"), full_name=info.get("full_name", ""))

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


def run(chat_id, url, quality="best"):
    q = FakeQuery(chat_id)
    asyncio.run(handlers._process_download(q, ctx, url, "video", quality, "fa"))
    return q


PROMO = t("fa", "promo_caption")
from app.i18n import user_delivery_caption  # noqa: E402
USER_CAP = user_delivery_caption("fa")

# ===================== >49 MB with archive configured =====================
reset_archive(ARCHIVE)
URL = "https://youtu.be/arch0000001"
key = handlers._cache_key(URL, "video", "best")
handlers.file_id_cache_drop(key)
run(1001, URL)
check(">49MB: uploaded once via MTProto to archive channel", len(mt_sends) == 1 and mt_sends[0]["chat_id"] == ARCHIVE)
check(">49MB: delivered to user via copy_message from archive",
      len(bot.copies) == 1 and bot.copies[0]["chat_id"] == 1001 and bot.copies[0]["from_chat_id"] == ARCHIVE)
check(">49MB: copy_message to user carries promo caption + 3-min Saved Messages notice", bot.copies and bot.copies[0]["caption"] == USER_CAP and "۳ دقیقه" in USER_CAP)
check(">49MB: archive upload caption has downloader line (no username -> ID)",
      mt_sends and mt_sends[0]["caption"] == PROMO + "\n\n👤 ID: 1001")
check(">49MB: user delivery caption never contains downloader line/ID", bot.copies and "👤" not in bot.copies[0]["caption"] and "1001" not in bot.copies[0]["caption"])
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
key2 = handlers._cache_key(URL2, "video", "best")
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
key3 = handlers._cache_key(URL3, "video", "best")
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
key4 = handlers._cache_key(URL4, "video", "best")
mt_sends.clear(); bot.copies.clear()
run(5005, URL4)
check("no archive: large file uploaded directly to user as before",
      len(mt_sends) == 1 and mt_sends[0]["chat_id"] == 5005 and not bot.copies)
check("no archive: cache stores user-chat copy ref", (handlers.file_id_cache_get(key4) or [[None, None]])[0][1] == 5005)

# ===================== <=49 MB unchanged =====================
reset_archive(ARCHIVE)
state["size"] = 10 * MB
URL5 = "https://youtu.be/arch0000005"
key5 = handlers._cache_key(URL5, "video", "best")
mt_sends.clear(); bot.copies.clear(); bot.videos.clear()
run(6006, URL5)
check("<=49MB: sent with Bot API to user, no MTProto",
      len(bot.videos) == 1 and bot.videos[0][0] == 6006 and not mt_sends)
check("<=49MB: newly downloaded file mirrored to archive via copy_message (no re-upload)",
      len(bot.copies) == 1 and bot.copies[0]["chat_id"] == ARCHIVE and bot.copies[0]["from_chat_id"] == 6006
      and bot.copies[0]["message_id"] == 11)
check("<=49MB: archive mirror caption = clean promo + downloader line (no 3-min notice)",
      bot.copies and bot.copies[0]["caption"] == PROMO + "\n\n👤 ID: 6006" and "۳ دقیقه" not in bot.copies[0]["caption"])
check("<=49MB: no forward API used for archive mirror", not bot.forwards)
check("<=49MB: file_id cached", handlers.file_id_cache_get(key5) == [("video", "VID_SMALL")])
n_dl = len(downloads)
run(7007, URL5)
check("<=49MB repeat: served by file_id without download", len(downloads) == n_dl and len(bot.videos) == 2 and bot.videos[-1][0] == 7007)
check("<=49MB repeat (cache hit): NOT mirrored to archive again (no duplicates)", len(bot.copies) == 1)

# audio / voice / Spotify small files
def fake_download_audio(url, output_dir, as_voice, user_id=None):
    downloads.append((url, "voice" if as_voice else "audio"))
    p = Path(output_dir) / ("a.ogg" if as_voice else "a.mp3")
    with p.open("wb") as fh:
        fh.truncate(3 * MB)
    return p, "t"


handlers.download_audio = fake_download_audio


def run_audio(chat_id, url, media_type):
    q = FakeQuery(chat_id)
    asyncio.run(handlers._process_download(q, ctx, url, media_type, "audio", "fa"))
    return q


for label, aurl, mtype in [
    ("audio", "https://soundcloud.com/artist/track-archive", "audio"),
    ("voice", "https://soundcloud.com/artist/voice-archive", "voice"),
    ("Spotify", "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT", "audio"),
]:
    bot.copies.clear(); bot.audios.clear()
    run_audio(8100, aurl, mtype)
    akey = handlers._cache_key(aurl, mtype, "audio")
    check(f"<=49MB {label}: delivered to user via Bot API", len(bot.audios) == 1 and bot.audios[0][0] == 8100)
    check(f"<=49MB {label}: mirrored to archive channel via copy_message",
          len(bot.copies) == 1 and bot.copies[0]["chat_id"] == ARCHIVE and bot.copies[0]["from_chat_id"] == 8100)
    check(f"<=49MB {label}: file_id cache stored", bool(handlers.file_id_cache_get(akey)))
    run_audio(8200, aurl, mtype)
    check(f"<=49MB {label} repeat: served from file_id cache, archive not duplicated",
          len(bot.audios) == 2 and len(bot.copies) == 1)

# photo post
photo_dir_marker = {}


def fake_download_photo(url, output_dir, quality, user_id=None):
    downloads.append((url, quality))
    p = Path(output_dir) / "p.jpg"
    p.write_bytes(b"\xff\xd8" + b"0" * 1000)
    return downloader.DownloadResult([downloader.MediaItem(p, "photo")], "t")


_saved_dl = handlers.download_video
handlers.download_video = fake_download_photo
bot.copies.clear(); bot.photos.clear()
PURL = "https://www.instagram.com/p/ARCHIVEPHOTO/"
run(8300, PURL, "best")
check("<=49MB photo: delivered to user", len(bot.photos) == 1 and bot.photos[0][0] == 8300)
check("<=49MB photo: mirrored to archive channel",
      len(bot.copies) == 1 and bot.copies[0]["chat_id"] == ARCHIVE and bot.copies[0]["from_chat_id"] == 8300
      and bot.copies[0]["message_id"] == 15)
handlers.download_video = _saved_dl

# archive mirror failure must not break user delivery or file_id cache
bot.fail_copy_to.add(ARCHIVE)
state["size"] = 10 * MB
URL6 = "https://youtu.be/arch0000006"
key6 = handlers._cache_key(URL6, "video", "best")
bot.videos.clear(); bot.copies.clear()
q = run(8400, URL6)
check("mirror failure: user still received the small file", len(bot.videos) == 1 and bot.videos[0][0] == 8400)
check("mirror failure: file_id cache still stored", handlers.file_id_cache_get(key6) == [("video", "VID_SMALL")])
n_dl = len(downloads)
run(8500, URL6)
check("mirror failure: repeat still served from file_id cache", len(downloads) == n_dl and len(bot.videos) == 2)
bot.fail_copy_to.clear()

# no archive configured: small files are not mirrored anywhere
reset_archive(None)
bot.copies.clear(); bot.videos.clear()
run(8600, "https://youtu.be/arch0000007")
check("no archive: small file delivered, nothing copied", len(bot.videos) == 1 and not bot.copies)
reset_archive(ARCHIVE)

# /precache of a small file mirrors to archive too
pc_args = ["https://youtu.be/arch0000008", "720"]
pc_msg = FakeMsg(ADMIN_CHAT_ID)
pc_msg.replies = []


async def _reply(text, **kw):
    pc_msg.replies.append(text)
    return pc_msg


pc_msg.reply_text = _reply
pc_upd = SimpleNamespace(effective_message=pc_msg, effective_user=SimpleNamespace(id=ADMIN_CHAT_ID),
                         effective_chat=SimpleNamespace(id=ADMIN_CHAT_ID))
bot.copies.clear()
asyncio.run(handlers.precache_command(pc_upd, SimpleNamespace(bot=bot, args=pc_args)))
check("/precache <=49MB: mirrored to archive channel",
      any(c["chat_id"] == ARCHIVE and c["from_chat_id"] == ADMIN_CHAT_ID for c in bot.copies))
state["size"] = 60 * MB

# large-file archive upload stays anonymous (standard promo caption only)
mt_sends.clear()
run(8700, "https://youtu.be/arch0000009")
check(">49MB: archive upload caption is clean promo + downloader line",
      mt_sends and mt_sends[0]["chat_id"] == ARCHIVE and mt_sends[0]["caption"] == PROMO + "\n\n👤 ID: 8700")

# ===================== downloader attribution =====================
L = handlers.downloader_attribution_line
check("attribution: username + full name + ID",
      L(SimpleNamespace(id=42, username="daani1419", full_name="Danial B")) == "👤 @daani1419 | Danial B | ID: 42")
check("attribution: no username -> full name + ID",
      L(SimpleNamespace(id=42, username=None, full_name="Danial B")) == "👤 Danial B | ID: 42")
check("attribution: no username, no name -> ID only",
      L(SimpleNamespace(id=42, username=None, full_name="")) == "👤 ID: 42")
check("attribution: first/last name fallback",
      L(SimpleNamespace(id=7, username=None, first_name="Ali", last_name="R")) == "👤 Ali R | ID: 7")
check("attribution: None user -> empty", L(None) == "")
long_cap = handlers.archive_caption_with_downloader("x" * 2000, SimpleNamespace(id=1, username="u", full_name="N"))
check("attribution: caption capped at 1024 and keeps downloader line", len(long_cap) <= 1024 and long_cap.endswith("👤 @u | N | ID: 1"))

USERS[8801] = {"username": "rado_fan", "full_name": "Rado Fan"}
USERS[8802] = {"username": None, "full_name": "No User"}
state["size"] = 10 * MB
bot.copies.clear(); bot.videos.clear()
run(8801, "https://youtu.be/attrib00001")
check("<=49MB with username: archive caption has @username | name | ID",
      bot.copies and bot.copies[0]["chat_id"] == ARCHIVE and bot.copies[0]["caption"] == PROMO + "\n\n👤 @rado_fan | Rado Fan | ID: 8801")
check("<=49MB: user received file with user caption (no attribution)",
      bot.videos and bot.videos[0][0] == 8801 and "👤" not in (bot.videos[0][1] or ""))
bot.copies.clear()
run(8802, "https://youtu.be/attrib00002")
check("<=49MB without username: archive caption has name | ID",
      bot.copies and bot.copies[0]["caption"] == PROMO + "\n\n👤 No User | ID: 8802")

# audio/Spotify attribution
bot.copies.clear()
run_audio(8801, "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT", "audio")  # repeat? may be cached

state["size"] = 60 * MB
mt_sends.clear(); bot.copies.clear()
run(8801, "https://youtu.be/attrib00003")
check(">49MB with username: MTProto archive caption has @username | name | ID",
      mt_sends and mt_sends[0]["chat_id"] == ARCHIVE and mt_sends[0]["caption"] == PROMO + "\n\n👤 @rado_fan | Rado Fan | ID: 8801")
user_copies = [c for c in bot.copies if c["chat_id"] == 8801]
check(">49MB: delivery from archive overrides caption with user caption (no username/ID leak)",
      user_copies and user_copies[0]["from_chat_id"] == ARCHIVE and user_copies[0]["caption"] == USER_CAP
      and "rado_fan" not in user_copies[0]["caption"] and "8801" not in user_copies[0]["caption"])
# another user requests same large link: cached copy from archive
bot.copies.clear()
USERS[8803] = {"username": "other_user", "full_name": "Other"}
run(8803, "https://youtu.be/attrib00003")
replay = [c for c in bot.copies if c["chat_id"] == 8803]
check("cached replay from archive: caption overridden with user caption, original downloader not leaked",
      replay and replay[0]["from_chat_id"] == ARCHIVE and replay[0]["caption"] == USER_CAP
      and "rado_fan" not in replay[0]["caption"] and "8801" not in replay[0]["caption"])
check("cached replay: not mirrored again into archive", not any(c["chat_id"] == ARCHIVE for c in bot.copies))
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
