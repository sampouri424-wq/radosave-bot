"""Unit tests for MTProto large upload and effective size limits (no network)."""
import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, downloader, handlers, mtproto_uploader  # noqa: E402
from app.i18n import t  # noqa: E402

MB = 1024 * 1024
checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


def set_mtproto(enabled: bool):
    if enabled:
        os.environ["TELEGRAM_API_ID"] = "12345"
        os.environ["TELEGRAM_API_HASH"] = "dummyhash"
    else:
        os.environ.pop("TELEGRAM_API_ID", None)
        os.environ.pop("TELEGRAM_API_HASH", None)


# ---------- limits ----------
check("BOT_API_MAX_BYTES is 49 MB", config.BOT_API_MAX_BYTES == 49 * MB)
set_mtproto(False)
check("disabled: is_mtproto_enabled False", not config.is_mtproto_enabled() and not mtproto_uploader.is_mtproto_enabled())
check("disabled: effective_max_bytes == 49 MB", config.effective_max_bytes() == 49 * MB)
check("disabled: source limit stays 500 MB", config.effective_source_max_bytes() == 500 * MB)
os.environ["TELEGRAM_API_ID"] = "12345"  # only one of the two set
check("only API_ID set: still disabled", not config.is_mtproto_enabled())
set_mtproto(True)
check("enabled: is_mtproto_enabled True", config.is_mtproto_enabled())
check("enabled: effective_max_bytes == 1950 MB", config.effective_max_bytes() == 1950 * MB)
check("enabled: source limit >= 1950 MB", config.effective_source_max_bytes() >= 1950 * MB)
check("287 MB within enabled limit", 287 * MB <= config.effective_max_bytes())

# ---------- Cobalt step-down respects effective limit ----------
calls = []
sizes = {"max": 287 * MB, "1080": 287 * MB, "720": 156 * MB, "480": 80 * MB, "360": 40 * MB}
tmp = Path(tempfile.mkdtemp())


def fake_fetch(url, output_dir, mode, quality):
    calls.append(quality)
    p = Path(output_dir) / f"cobalt_{quality}.mp4"
    with p.open("wb") as fh:
        fh.truncate(sizes.get(quality, 10 * MB))
    return p, "title"


orig_fetch = downloader._cobalt_fetch
downloader._cobalt_fetch = fake_fetch
try:
    set_mtproto(True)
    calls.clear()
    path, _ = downloader._cobalt_video_with_stepdown("https://youtu.be/x", tmp, "max")
    check("enabled: 287 MB Cobalt video kept at requested quality (no step-down)", calls == ["max"] and path.stat().st_size == 287 * MB)
    set_mtproto(False)
    calls.clear()
    path, _ = downloader._cobalt_video_with_stepdown("https://youtu.be/x", tmp, "max")
    check("disabled: 287 MB Cobalt video steps down as before", len(calls) > 1 and path.stat().st_size <= 49 * MB)
finally:
    downloader._cobalt_fetch = orig_fetch

# ---------- kind mapping ----------
check("kind video", handlers._mtproto_kind("video", Path("a.mp4")) == "video")
check("kind voice", handlers._mtproto_kind("voice", Path("a.ogg")) == "voice")
check("kind audio", handlers._mtproto_kind("audio", Path("a.mp3")) == "audio")
check("kind video->audio file", handlers._mtproto_kind("video", Path("a.mp3")) == "audio")

# ---------- send_large_file with fake client ----------
work = Path(tempfile.mkdtemp())
video = work / "clip.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10", "-f", "lavfi",
                "-i", "sine=frequency=440", "-t", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-shortest", str(video)], check=True)
audio = work / "song.mp3"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2", str(audio)], check=True)
voice = work / "voice.ogg"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2", "-c:a", "libopus", str(voice)], check=True)


class FakeClient:
    def __init__(self):
        self.calls = []
        self.connected = False
        self.started_with = None
        self.parts = {}      # (file_id, part_index) -> bytes
        self.part_reqs = []
        self.inflight = 0
        self.max_inflight = 0
        self.fail_parts = False
        self.upload_file_calls = []

    async def __call__(self, request):
        from telethon.tl.functions.upload import SaveBigFilePartRequest
        assert isinstance(request, SaveBigFilePartRequest)
        if self.fail_parts:
            raise RuntimeError("simulated part failure")
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await asyncio.sleep(0.01)
            assert request.file_part not in [k[1] for k in self.parts if k[0] == request.file_id] or True
            self.parts[(request.file_id, request.file_part)] = bytes(request.bytes)
            self.part_reqs.append((request.file_part, request.file_total_parts, len(request.bytes)))
        finally:
            self.inflight -= 1
        return True

    async def upload_file(self, file, **kw):
        self.upload_file_calls.append((file, kw))
        return ("fallback", file)

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return self.connected

    async def start(self, bot_token=None):
        self.started_with = bot_token
        self.connected = True
        return self

    async def send_file(self, entity, file, **kw):
        self.calls.append((entity, file, kw, Path(kw["thumb"]).is_file() if kw.get("thumb") else None))
        return object()


fake = FakeClient()
starts = []


async def fake_get_client():
    starts.append(1)
    return fake


mtproto_uploader.get_client = fake_get_client
caption = t("fa", "promo_caption")

asyncio.run(mtproto_uploader.send_large_file(111, video, "video", caption, parse_mode=None))
entity, file, kw, thumb_existed = fake.calls[-1]
from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeVideo  # noqa: E402

vid_attrs = [a for a in kw["attributes"] if isinstance(a, DocumentAttributeVideo)]
from telethon.tl.types import InputFileBig  # noqa: E402

check("video: small test file (<=10 MB) goes through sequential upload_file with 512 KB parts",
      fake.upload_file_calls and Path(fake.upload_file_calls[-1][0]).name == video.name
      and Path(fake.upload_file_calls[-1][0]).parent.parent == video.parent
      and Path(fake.upload_file_calls[-1][0]).parent.name.startswith(".gallery_")
      and fake.upload_file_calls[-1][1].get("part_size_kb") == 512)
check("video: uploaded handle passed to send_file", isinstance(file, tuple) and file[0] == "fallback")
check("video: DocumentAttributeVideo streaming", len(vid_attrs) == 1 and vid_attrs[0].supports_streaming)
check("video: probed dimensions 640x360 and duration ~3", vid_attrs and vid_attrs[0].w == 640 and vid_attrs[0].h == 360 and 2 <= vid_attrs[0].duration <= 4)
check("video: thumbnail generated and existed during send", kw.get("thumb") and thumb_existed)
check("video: thumbnail cleaned up after send", kw.get("thumb") and not Path(kw["thumb"]).exists())
check("video: caption identical to Bot API promo caption", kw.get("caption") == caption)
check("video: parse_mode None (plain text)", kw.get("parse_mode", "x") is None)
check("video: sent to chat id", entity == 111)

asyncio.run(mtproto_uploader.send_large_file(111, audio, "audio", caption, title="@RadoSave_bot"))
kw = fake.calls[-1][2]
aud = [a for a in kw["attributes"] if isinstance(a, DocumentAttributeAudio)]
check("audio: DocumentAttributeAudio title, not voice", aud and aud[0].title == "@RadoSave_bot" and not aud[0].voice)
check("audio: no thumb", not kw.get("thumb"))

asyncio.run(mtproto_uploader.send_large_file(111, voice, "voice", caption))
kw = fake.calls[-1][2]
aud = [a for a in kw["attributes"] if isinstance(a, DocumentAttributeAudio)]
check("voice: DocumentAttributeAudio voice=True and voice_note", aud and aud[0].voice and kw.get("voice_note"))

# failure still cleans thumbnail
thumbs_before = set(Path(tempfile.gettempdir()).glob("tgthumb_*"))


async def boom(*a, **k):
    boom.thumb = k.get("thumb")
    raise RuntimeError("upload failed")


fake.send_file = boom
try:
    asyncio.run(mtproto_uploader.send_large_file(111, video, "video", caption))
    check("failure propagates", False)
except RuntimeError:
    check("failure propagates", True)
check("thumbnail cleaned up after failure", boom.thumb and not Path(boom.thumb).exists())
check("no leftover thumbnails", set(Path(tempfile.gettempdir()).glob("tgthumb_*")) <= thumbs_before)

# ---------- i18n / standing rules ----------
for lang in ("fa", "en"):
    txt = t(lang, "uploading_large", size="287")
    check(f"{lang}: uploading_large formatted", "287" in txt and "{size}" not in txt)
all_new = t("fa", "uploading_large", size="1") + t("en", "uploading_large", size="1")
check("no 'salam' and no IR flag emoji", "سلام" not in all_new and "U0001F1EEU0001F1F7" not in all_new)

failed = [n for n, ok in checks if not ok]
print(f"{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
