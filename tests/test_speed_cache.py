"""Tests for parallel MTProto upload, instant large-file copy cache, /precache, Cobalt 429 handling."""
import asyncio
import os
import sys
import tempfile
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["TELEGRAM_API_ID"] = "12345"
os.environ["TELEGRAM_API_HASH"] = "dummyhash"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telegram.error import BadRequest  # noqa: E402
from telethon.tl.functions.upload import SaveBigFilePartRequest  # noqa: E402
from telethon.tl.types import InputFileBig  # noqa: E402

from app import downloader, handlers, mtproto_uploader  # noqa: E402
from app.config import ADMIN_CHAT_ID  # noqa: E402
from app.i18n import busy_message, t  # noqa: E402

MB = 1024 * 1024
checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


# ===================== parallel MTProto upload =====================
class PartClient:
    def __init__(self, fail=False, delay=0.01):
        self.fail = fail
        self.delay = delay
        self.parts = {}
        self.reqs = []
        self.inflight = 0
        self.max_inflight = 0
        self.upload_file_calls = []
        self.send_calls = []

    async def __call__(self, request):
        assert isinstance(request, SaveBigFilePartRequest)
        if self.fail:
            raise RuntimeError("simulated part failure")
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await asyncio.sleep(self.delay)
            self.parts[request.file_part] = bytes(request.bytes)
            self.reqs.append((request.file_id, request.file_part, request.file_total_parts, len(request.bytes)))
        finally:
            self.inflight -= 1
        return True

    async def upload_file(self, file, **kw):
        self.upload_file_calls.append((file, kw))
        return InputFileBig(id=1, parts=1, name="fallback")

    async def send_file(self, entity, file, **kw):
        self.send_calls.append((entity, file, kw))
        return SimpleNamespace(id=777, chat_id=entity)


work = Path(tempfile.mkdtemp())
big = work / "big.mp4"
size = 11 * MB + 12345  # > 10 MB, last part partial
with big.open("wb") as fh:
    fh.write(os.urandom(size))
original = big.read_bytes()

pc = PartClient()
res = asyncio.run(mtproto_uploader.upload_file_parallel(pc, big))
expected_parts = (size + 512 * 1024 - 1) // (512 * 1024)
check("parallel: returns InputFileBig", isinstance(res, InputFileBig))
check("parallel: parts count matches 512 KB chunks", res.parts == expected_parts and len(pc.parts) == expected_parts)
check("parallel: every request declares same total parts", all(r[2] == expected_parts for r in pc.reqs))
check("parallel: all requests share one file_id equal to result id", {r[0] for r in pc.reqs} == {res.id})
check("parallel: non-final chunks are exactly 512 KB", all(r[3] == 512 * 1024 for r in pc.reqs if r[1] < expected_parts - 1))
check("parallel: name preserved", res.name == "big.mp4")
rebuilt = b"".join(pc.parts[i] for i in range(expected_parts))
check("parallel: reassembled bytes identical to file on disk", rebuilt == original)
check("parallel: up to 4 chunks uploaded concurrently", 2 <= pc.max_inflight <= 4)
check("parallel: concurrency reached 4", pc.max_inflight == 4)

pc1 = PartClient()
asyncio.run(mtproto_uploader.upload_file_parallel(pc1, big, workers=1))
check("parallel: workers=1 is sequential", pc1.max_inflight == 1)

# fallback
pf = PartClient(fail=True)
fb = asyncio.run(mtproto_uploader.upload_large_file(pf, big))
check("fallback: parallel failure falls back to upload_file", len(pf.upload_file_calls) == 1 and fb.name == "fallback")
check("fallback: upload_file uses 512 KB parts and streams path", pf.upload_file_calls[0][0] == str(big) and pf.upload_file_calls[0][1].get("part_size_kb") == 512)

pok = PartClient()
ok = asyncio.run(mtproto_uploader.upload_large_file(pok, big))
check("no fallback when parallel succeeds", isinstance(ok, InputFileBig) and not pok.upload_file_calls and ok.parts == expected_parts)

# send_large_file uses parallel upload result
sc = PartClient()


async def fake_get_client():
    return sc


mtproto_uploader.get_client = fake_get_client
sent = asyncio.run(mtproto_uploader.send_large_file(555, big, "document", "cap"))
check("send_large_file: sends InputFileBig from parallel upload", sc.send_calls and isinstance(sc.send_calls[-1][1], InputFileBig))
check("send_large_file: returns sent message with id/chat_id", sent.id == 777 and sent.chat_id == 555)

# ===================== large-file copy cache =====================
ref = handlers._mtproto_copy_ref(SimpleNamespace(id=42, chat_id=999), 111)
check("copy ref from Telethon message", ref == ("copy", 999, 42))
check("copy ref falls back to target chat", handlers._mtproto_copy_ref(SimpleNamespace(id=42), 111) == ("copy", 111, 42))
check("copy ref None when no message", handlers._mtproto_copy_ref(None, 111) is None)


class FakeBot:
    def __init__(self):
        self.copies = []
        self.videos = []
        self.fail_copy = False

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        if self.fail_copy:
            raise BadRequest("Message to copy not found")
        self.copies.append((chat_id, from_chat_id, message_id, caption))
        return SimpleNamespace(message_id=1)

    async def send_video(self, chat_id, video, caption=None, **kw):
        self.videos.append((chat_id, video))
        return SimpleNamespace(video=SimpleNamespace(file_id=video))

    async def send_chat_action(self, **kw):
        return True


class FakeMsg:
    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.deleted = False
        self.edits = []

    async def delete(self):
        self.deleted = True

    async def edit_text(self, text, **kw):
        self.edits.append(text)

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
state = {"download_exc": None, "mt_fail": False}


def fake_download_video(url, output_dir, quality, user_id=None):
    downloads.append((url, quality))
    if state["download_exc"]:
        raise state["download_exc"]
    p = Path(output_dir) / "v.mp4"
    with p.open("wb") as fh:
        fh.truncate(60 * MB)
    return downloader.DownloadResult([downloader.MediaItem(p, "video")], "t")


async def fake_send_large_file(chat_id, file_path, kind, caption, parse_mode=None, title=None):
    mt_sends.append((chat_id, kind))
    if state["mt_fail"]:
        raise RuntimeError("mtproto down")
    return SimpleNamespace(id=900 + len(mt_sends), chat_id=chat_id)


handlers.download_video = fake_download_video
mtproto_uploader.send_large_file = fake_send_large_file

bot = FakeBot()
ctx = SimpleNamespace(bot=bot)
URL = "https://youtu.be/pHiAhsvKjCE?is=abc"

# first request by user A: downloads + MTProto upload, stores copy ref
q1 = FakeQuery(1001)
asyncio.run(handlers._process_download(q1, ctx, URL, "video", "best", "fa"))
key = handlers._cache_key(URL, "video", "best")
check("first large request downloaded once", len(downloads) == 1)
check("first large request uploaded via MTProto", len(mt_sends) == 1 and mt_sends[0][0] == 1001)
cached = handlers.file_id_cache_get(key)
check("MTProto upload stored copy ref in cache", cached == [("copy", 1001, 901)])

# repeat request by user B (different URL form, same video id): instant copy_message
q2 = FakeQuery(2002)
t0 = time.monotonic()
asyncio.run(handlers._process_download(q2, ctx, "https://www.youtube.com/watch?v=pHiAhsvKjCE", "video", "best", "en"))
elapsed = time.monotonic() - t0
check("repeat large request: no new download", len(downloads) == 1)
check("repeat large request: no new MTProto upload", len(mt_sends) == 1)
check("repeat large request: delivered via copy_message from cached message",
      bot.copies == [(2002, 1001, 901, __import__("app.i18n", fromlist=["x"]).user_delivery_caption("en"))])
check("repeat large request: fast (<1s in test)", elapsed < 1.0)
check("repeat large request: status message deleted", q2.message.deleted)

# stale cache: original message deleted -> evict and download again
bot.fail_copy = True
q3 = FakeQuery(3003)
asyncio.run(handlers._process_download(q3, ctx, URL, "video", "best", "fa"))
check("stale copy: fell back to a fresh download", len(downloads) == 2 and len(mt_sends) == 2)
check("stale copy: cache re-populated with new message ref", handlers.file_id_cache_get(key) == [("copy", 3003, 902)])
bot.fail_copy = False

# Bot API file_id cache still works as before
k2 = handlers._cache_key("https://youtu.be/aaaaaaaaaaa", "video", "720")
handlers.file_id_cache_put(k2, [("video", "FILEID123")])
asyncio.run(handlers._send_cached(ctx, 5, handlers.file_id_cache_get(k2), "c"))
check("Bot API file_id cache still uses send_video", bot.videos == [(5, "FILEID123")])

# ===================== /precache =====================
class FakeReplyMsg(FakeMsg):
    def __init__(self, chat_id):
        super().__init__(chat_id)
        self.replies = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)
        return FakeMsg(self.chat_id)


def run_precache(user_id, args):
    msg = FakeReplyMsg(user_id)
    upd = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=user_id), effective_chat=SimpleNamespace(id=user_id))
    asyncio.run(handlers.precache_command(upd, SimpleNamespace(bot=bot, args=args)))
    return msg


before = len(downloads)
m = run_precache(123456, ["https://youtu.be/bbbbbbbbbbb"])
check("/precache: non-admin ignored (no reply, no download)", not m.replies and len(downloads) == before)

m = run_precache(ADMIN_CHAT_ID, [])
check("/precache: admin without URL gets usage hint", m.replies and "/precache" in m.replies[0])

m = run_precache(ADMIN_CHAT_ID, ["https://youtu.be/bbbbbbbbbbb"])
k3 = handlers._cache_key("https://youtu.be/bbbbbbbbbbb", "video", "best")
check("/precache: default quality is original (old 720 maps to best)", downloads[-1] == ("https://youtu.be/bbbbbbbbbbb", "best"))
check("/precache: admin precache stored in cache", handlers.file_id_cache_get(k3) and handlers.file_id_cache_get(k3)[0][0] == "copy")
check("/precache: admin got Persian confirmation", m.replies and "پیش‌ذخیره" in m.replies[0])

# user request for precached link is served instantly
n_dl = len(downloads)
q4 = FakeQuery(4004)
asyncio.run(handlers._process_download(q4, ctx, "https://www.youtube.com/watch?v=bbbbbbbbbbb", "video", "best", "fa"))
check("/precache: later user request served from cache without download", len(downloads) == n_dl and bot.copies[-1][0] == 4004)

m = run_precache(ADMIN_CHAT_ID, ["https://youtu.be/bbbbbbbbbbb", "720p"])
check("/precache: already cached link reported without re-download", len(downloads) == n_dl and "از قبل" in m.replies[0])

m = run_precache(ADMIN_CHAT_ID, ["https://youtu.be/ccccccccccc", "1080"])
check("/precache: explicit 1080 quality", downloads[-1][1] == "best" and handlers.file_id_cache_get(handlers._cache_key("https://youtu.be/ccccccccccc", "video", "best")))

# ===================== Cobalt 429 =====================
calls = []


def fake_request_429(api, payload):
    calls.append(api)
    raise urllib.error.HTTPError(api, 429, "Too Many Requests", {}, None)


orig_req = downloader._cobalt_request
downloader._cobalt_request = fake_request_429
try:
    try:
        downloader._cobalt_fetch("https://youtu.be/pHiAhsvKjCE", Path(tempfile.mkdtemp()), "video", "480")
        check("cobalt 429: raises", False)
    except Exception as exc:
        check("cobalt 429: raises", "429" in str(exc))
    check("cobalt 429: same host called only once per request (no hammering)", len(calls) == 1)
finally:
    downloader._cobalt_request = orig_req

calls.clear()
rounds = {"n": 0}


def fake_request_empty_then_ok(api, payload):
    calls.append(api)
    raise RuntimeError("bridge returned an empty file")


downloader._cobalt_request = fake_request_empty_then_ok
downloader._cobalt_host_cooldown_until.clear()  # the previous 429 test put the host in cooldown
orig_backoff = downloader._COBALT_BACKOFF
downloader._COBALT_BACKOFF = (0, 0)
try:
    try:
        downloader._cobalt_fetch("https://youtu.be/pHiAhsvKjCE", Path(tempfile.mkdtemp()), "video", "480")
    except Exception:
        pass
    check("cobalt non-429 errors: a single dead host is tried at most twice (fast failover, no 5 slow rounds)",
          len(calls) == downloader._COBALT_MAX_ATTEMPTS_PER_HOST)
    downloader._cobalt_host_cooldown_until.clear()
finally:
    downloader._cobalt_request = orig_req
    downloader._COBALT_BACKOFF = orig_backoff

# wrapper converts final YouTube failure into CobaltRateLimitError when 429 happened
orig_impl = downloader._download_video_impl


def impl_429(url, output_dir, quality, user_id=None):
    downloader._note_cobalt_rate_limit()
    raise RuntimeError("YouTube download failed via Cobalt and proxy fallbacks.")


def impl_other(url, output_dir, quality, user_id=None):
    raise RuntimeError("YouTube download failed via Cobalt and proxy fallbacks.")


downloader._download_video_impl = impl_429
try:
    downloader.download_video("https://youtu.be/pHiAhsvKjCE", Path(tempfile.mkdtemp()), "480")
    check("429 failure raises CobaltRateLimitError", False)
except downloader.CobaltRateLimitError:
    check("429 failure raises CobaltRateLimitError", True)
downloader._download_video_impl = impl_other
try:
    downloader.download_video("https://youtu.be/pHiAhsvKjCE", Path(tempfile.mkdtemp()), "480")
    check("non-429 failure unchanged", False)
except downloader.CobaltRateLimitError:
    check("non-429 failure unchanged", False)
except RuntimeError:
    check("non-429 failure unchanged", True)
downloader._download_video_impl = orig_impl

check("FA busy message exact", busy_message("fa", "https://youtu.be/pHiAhsvKjCE") == "⏳ الان سرور دانلود یوتیوب کمی شلوغه؛ لطفاً ۲ تا ۳ دقیقه دیگه دوباره امتحان کن.")
check("EN busy message exact", busy_message("en", "https://youtu.be/pHiAhsvKjCE") == "⏳ The YouTube download server is a bit busy right now. Please try again in 2–3 minutes.")

# handler shows polite message instead of unexpected error
handlers.download_video = lambda *a, **k: (_ for _ in ()).throw(downloader.CobaltRateLimitError("429"))
for lang in ("fa", "en"):
    q = FakeQuery(5005)
    asyncio.run(handlers._process_download(q, ctx, "https://youtu.be/ddddddddddd", "video", "480", lang))
    edits = q.message.edits
    check(f"handler shows polite {lang} busy message", busy_message(lang, "https://youtu.be/ddddddddddd") in edits and t(lang, "err_unexpected") not in edits)

all_txt = busy_message("fa", "https://youtu.be/x") + busy_message("en", "https://youtu.be/x")
check("standing rules: no salam, no IR flag emoji", "سلام" not in all_txt and "\U0001F1EE\U0001F1F7" not in all_txt)

failed = [n for n, ok in checks if not ok]
print(f"{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
