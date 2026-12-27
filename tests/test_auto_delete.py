"""Tests for the 10-minute auto-delete of delivered media + Saved Messages notice."""
import asyncio
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["TELEGRAM_API_ID"] = "12345"
os.environ["TELEGRAM_API_HASH"] = "dummyhash"
os.environ.pop("ARCHIVE_CHANNEL_ID", None)
os.environ.pop("AUTO_DELETE_SECONDS", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telegram.error import BadRequest  # noqa: E402

from app import downloader, handlers, mtproto_uploader  # noqa: E402
from app.config import AUTO_DELETE_SECONDS  # noqa: E402
from app.i18n import archive_caption, t, user_delivery_caption  # noqa: E402

MB = 1024 * 1024
ARCHIVE = -1005911960638
FA_NOTICE = "⚠️ لطفاً این پست رو در Saved Messages ذخیره کنید؛ تا ۱۰ دقیقه دیگه حذف می‌شود."
EN_NOTICE = "⚠️ Please save this post to your Saved Messages because it will be automatically deleted in 10 minutes."
checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


cap = LogCapture()
handlers.logger.addHandler(cap)
handlers.logger.setLevel(logging.INFO)


class FakeBot:
    id = 777000111

    def __init__(self):
        self.copies = []
        self.videos = []
        self.audios = []
        self.photos = []
        self.deleted = []
        self.delete_error = None
        self._next = 5000

    def _new(self):
        self._next += 1
        return self._next

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        mid = self._new()
        self.copies.append(dict(chat_id=chat_id, from_chat_id=from_chat_id, message_id=message_id, caption=caption, new_id=mid))
        return SimpleNamespace(message_id=mid)

    async def send_video(self, chat_id, video, caption=None, **kw):
        mid = self._new()
        self.videos.append((chat_id, caption, mid))
        return SimpleNamespace(video=SimpleNamespace(file_id="VID_SMALL"), message_id=mid)

    async def send_audio(self, chat_id, audio, caption=None, **kw):
        mid = self._new()
        self.audios.append((chat_id, caption, mid))
        return SimpleNamespace(audio=SimpleNamespace(file_id="AUD_SMALL"), message_id=mid)

    async def send_voice(self, chat_id, voice, caption=None, **kw):
        return await self.send_audio(chat_id, voice, caption)

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        mid = self._new()
        self.photos.append((chat_id, caption, mid))
        return SimpleNamespace(photo=[SimpleNamespace(file_id="PHOTO_SMALL")], message_id=mid)

    async def send_media_group(self, chat_id, media, **kw):
        out = []
        for m in media:
            mid = self._new()
            self.photos.append((chat_id, getattr(m, "caption", None), mid))
            out.append(SimpleNamespace(photo=[SimpleNamespace(file_id=f"P{mid}")], message_id=mid))
        return out

    async def send_document(self, chat_id, document, caption=None, **kw):
        return SimpleNamespace(document=SimpleNamespace(file_id="DOC_SMALL"), message_id=self._new())

    async def send_chat_action(self, **kw):
        return True

    async def send_message(self, chat_id, text, **kw):
        return SimpleNamespace(message_id=self._new())

    async def delete_message(self, chat_id, message_id):
        if self.delete_error:
            raise self.delete_error
        self.deleted.append((chat_id, message_id))
        return True


class FakeMsg:
    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.deleted = False

    async def delete(self):
        self.deleted = True


class FakeQuery:
    def __init__(self, chat_id):
        self.message = FakeMsg(chat_id)
        self.from_user = SimpleNamespace(id=chat_id)

    async def edit_message_text(self, text, **kw):
        return None


state = {"size": 10 * MB, "photos": False}
mt_sends = []


def fake_download_video(url, output_dir, quality, user_id=None):
    if state["photos"]:
        items = []
        for i in range(3):
            p = Path(output_dir) / f"p{i}.jpg"
            p.write_bytes(b"x" * 1000)
            items.append(downloader.MediaItem(p, "photo"))
        return downloader.DownloadResult(items, "t")
    p = Path(output_dir) / "v.mp4"
    with p.open("wb") as fh:
        fh.truncate(state["size"])
    return downloader.DownloadResult([downloader.MediaItem(p, "video")], "t")


async def fake_send_large_file(chat_id, file_path, kind, caption, parse_mode=None, title=None):
    mt_sends.append(dict(chat_id=chat_id, caption=caption, id=700 + len(mt_sends)))
    return SimpleNamespace(id=mt_sends[-1]["id"], chat_id=chat_id)


handlers.download_video = fake_download_video
mtproto_uploader.send_large_file = fake_send_large_file
handlers.probe_media = lambda p: {}

bot = FakeBot()
ctx = SimpleNamespace(bot=bot)
handlers._runtime_archive_channel_id = ARCHIVE


def run(chat_id, url, lang="fa"):
    asyncio.run(handlers._process_download(FakeQuery(chat_id), ctx, url, "video", "720", lang))


async def drain(delay=0.15):
    await asyncio.sleep(delay)


# ---------- config + captions ----------
check("default AUTO_DELETE_SECONDS is 600 (fixed 10 minutes)", AUTO_DELETE_SECONDS == 600)
check("FA user caption keeps promo caption", user_delivery_caption("fa").startswith(t("fa", "promo_caption")))
check("FA user caption has exact Persian 10-minute notice", FA_NOTICE in user_delivery_caption("fa"))
check("EN user caption keeps promo caption", user_delivery_caption("en").startswith(t("en", "promo_caption")))
check("EN user caption has English 10-minute notice", EN_NOTICE in user_delivery_caption("en"))
check("user captions within 1024 chars", len(user_delivery_caption("fa")) <= 1024 and len(user_delivery_caption("en")) <= 1024)
check("archive caption FA is clean promo (no notice)", archive_caption("fa") == t("fa", "promo_caption") and "۱۰ دقیقه" not in archive_caption("fa"))
check("archive caption EN is clean promo (no notice)", archive_caption("en") == t("en", "promo_caption") and "10 minutes" not in archive_caption("en"))
check("no 30-minute wording left", "۳۰ دقیقه" not in user_delivery_caption("fa") and "30 minutes" not in user_delivery_caption("en"))

# ---------- scheduler unit behaviour ----------
async def unit():
    b = FakeBot()
    task = handlers._schedule_auto_delete(b, 111, 42, 0.05)
    check("schedule returns a task kept in _AUTO_DELETE_TASKS", task is not None and task in handlers._AUTO_DELETE_TASKS)
    await asyncio.sleep(0.01)
    check("not deleted before the delay", b.deleted == [])
    await asyncio.sleep(0.1)
    check("delete_message called after the delay", b.deleted == [(111, 42)])
    check("task removed from set after completion", task not in handlers._AUTO_DELETE_TASKS)

    n = len(b.deleted)
    r1 = handlers._schedule_auto_delete(b, ARCHIVE, 43, 0.01)
    handlers._runtime_archive_channel_id = None
    handlers.ARCHIVE_CHANNEL_ID = -100999
    r2 = handlers._schedule_auto_delete(b, -100999, 44, 0.01)
    handlers.ARCHIVE_CHANNEL_ID = None
    handlers._runtime_archive_channel_id = -100888
    r3 = handlers._schedule_auto_delete(b, -100888, 45, 0.01)
    handlers._runtime_archive_channel_id = ARCHIVE
    await asyncio.sleep(0.05)
    check("refuses to schedule deletion in Rado Archive (-1005911960638)", r1 is None)
    check("refuses archive chat from ARCHIVE_CHANNEL_ID env", r2 is None)
    check("refuses runtime-bound archive chat", r3 is None)
    check("nothing deleted from any archive channel", len(b.deleted) == n)

    b.delete_error = BadRequest("Message to delete not found")
    handlers._schedule_auto_delete(b, 222, 46, 0.01)
    try:
        await asyncio.sleep(0.05)
        ok = True
    except Exception:
        ok = False
    check("already-deleted / Telegram error swallowed cleanly", ok and len(b.deleted) == n)
    b.delete_error = None

    # persistence: pending entry saved, restored after simulated restart
    handlers._schedule_auto_delete(b, 333, 47, 0.2)
    import json
    saved = json.loads(handlers._auto_delete_state_path().read_text())
    check("pending auto-delete persisted to state file", any(e[0] == 333 and e[1] == 47 for e in saved))
    for tk in list(handlers._AUTO_DELETE_TASKS):
        tk.cancel()
    await asyncio.sleep(0.01)
    saved = json.loads(handlers._auto_delete_state_path().read_text())
    check("cancelled (shutdown) task stays persisted", any(e[0] == 333 and e[1] == 47 for e in saved))
    handlers._AUTO_DELETE_PENDING.clear()
    restored = await handlers.restore_pending_auto_deletes(b)
    await asyncio.sleep(0.3)
    check("restore reschedules and deletes after restart", restored >= 1 and (333, 47) in b.deleted)

asyncio.run(unit())

# ---------- fresh <= 49 MB ----------
state["size"] = 10 * MB
run(6006, "https://youtu.be/autodel0001")
user_mid = bot.videos[-1][2]
check("fresh <=49MB: user video caption has 10-min notice", bot.videos[-1][1] == user_delivery_caption("fa"))
mirror = [c for c in bot.copies if c["chat_id"] == ARCHIVE]
check("fresh <=49MB: mirrored to archive with clean caption", mirror and mirror[-1]["caption"].startswith(t("fa", "promo_caption")) and "👤" in mirror[-1]["caption"])
check("fresh <=49MB: user message scheduled for auto-delete", (6006, user_mid) in handlers._AUTO_DELETE_PENDING)
check("fresh <=49MB: archive mirror message NOT scheduled", not any(c == ARCHIVE for c, _ in handlers._AUTO_DELETE_PENDING))
due = handlers._AUTO_DELETE_PENDING.get((6006, user_mid), 0)
check("fresh <=49MB: scheduled ~600s ahead", 580 < due - time.time() <= 600)

# ---------- <= 49 MB cache hit ----------
run(7007, "https://youtu.be/autodel0001", "en")
check("cache hit file_id: user caption has EN notice", bot.videos[-1][0] == 7007 and bot.videos[-1][1] == user_delivery_caption("en"))
check("cache hit file_id: scheduled", (7007, bot.videos[-1][2]) in handlers._AUTO_DELETE_PENDING)

# ---------- photo album ----------
state["photos"] = True
run(8008, "https://www.instagram.com/p/autodelalbum/")
album_ids = [p[2] for p in bot.photos if p[0] == 8008]
check("album: 3 messages sent", len(album_ids) == 3)
check("album: first caption has notice", bot.photos[-3][1] == user_delivery_caption("fa"))
check("album: every message scheduled", all((8008, m) in handlers._AUTO_DELETE_PENDING for m in album_ids))
alb_mirror = [c for c in bot.copies if c["chat_id"] == ARCHIVE and c["from_chat_id"] == 8008]
check("album: archive copies clean (first gets clean caption, rest unchanged)",
      len(alb_mirror) == 3 and alb_mirror[0]["caption"].startswith(t("fa", "promo_caption")) and "👤" in alb_mirror[0]["caption"] and all(c["caption"] is None for c in alb_mirror[1:]))
state["photos"] = False

# ---------- fresh > 49 MB via archive + copy_message ----------
state["size"] = 60 * MB
run(9009, "https://youtu.be/autodel0002")
check(">49MB: archive upload uses clean caption", mt_sends and mt_sends[-1]["chat_id"] == ARCHIVE and mt_sends[-1]["caption"].startswith(t("fa", "promo_caption")) and "👤" in mt_sends[-1]["caption"])
uc = [c for c in bot.copies if c["chat_id"] == 9009]
check(">49MB: user copy from archive has notice", uc and uc[-1]["caption"] == user_delivery_caption("fa"))
check(">49MB: user copied message scheduled", uc and (9009, uc[-1]["new_id"]) in handlers._AUTO_DELETE_PENDING)
check(">49MB: archive message NOT scheduled", not any(c == ARCHIVE for c, _ in handlers._AUTO_DELETE_PENDING))

# archive copy cache hit by another user
run(9010, "https://youtu.be/autodel0002")
uc2 = [c for c in bot.copies if c["chat_id"] == 9010]
check("archive cache hit: user copy has notice", uc2 and uc2[-1]["caption"] == user_delivery_caption("fa"))
check("archive cache hit: scheduled", uc2 and (9010, uc2[-1]["new_id"]) in handlers._AUTO_DELETE_PENDING)

# ---------- > 49 MB direct MTProto fallback to user (no archive) ----------
handlers._runtime_archive_channel_id = None
handlers.ARCHIVE_CHANNEL_ID = None
mt_sends.clear()
run(9011, "https://youtu.be/autodel0003")
check("direct MTProto: sent to user with notice", mt_sends and mt_sends[-1]["chat_id"] == 9011 and mt_sends[-1]["caption"] == user_delivery_caption("fa"))
check("direct MTProto: user message scheduled", mt_sends and (9011, mt_sends[-1]["id"]) in handlers._AUTO_DELETE_PENDING)
handlers._runtime_archive_channel_id = ARCHIVE

# ---------- real async deletion of scheduled deliveries with tiny delay ----------
async def fire():
    b = bot
    before = len(b.deleted)
    # reschedule all pending user deliveries with tiny delay (simulating the 600s timer elapsing)
    pending = list(handlers._AUTO_DELETE_PENDING.items())
    for tk in list(handlers._AUTO_DELETE_TASKS):
        tk.cancel()
    await asyncio.sleep(0)
    handlers._AUTO_DELETE_PENDING.clear()
    for (c, m), _due in pending:
        handlers._schedule_auto_delete(b, c, m, 0.02)
    # an archive message must never be deletable even if someone tried
    handlers._schedule_auto_delete(b, ARCHIVE, 12345, 0.02)
    await asyncio.sleep(0.1)
    deleted = b.deleted[before:]
    return pending, deleted

pending, deleted = asyncio.run(fire())
user_pending = [(c, m) for (c, m), _ in pending if c != ARCHIVE]
check("timer fired: every scheduled user message deleted via delete_message", user_pending and all(k in deleted for k in user_pending))
check("timer fired: nothing deleted in Rado Archive", not any(c == ARCHIVE for c, _ in deleted))
check("success log line written", any(msg.startswith("Auto-deleted message ") and " in chat " in msg and msg.endswith("after 600s") for msg in cap.records))
check("pending state empty after deletions", not handlers._AUTO_DELETE_PENDING)

src = Path("app/handlers.py").read_text() + Path("app/i18n.py").read_text()
check("standing rules: no salam, no IR flag emoji", "سلام" not in src and "\U0001F1EE\U0001F1F7" not in src)

failed = [n for n, ok in checks if not ok]
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
