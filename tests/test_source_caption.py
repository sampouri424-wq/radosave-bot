"""Tests for delivering the source post caption / song title with downloads."""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["TELEGRAM_API_ID"] = "12345"
os.environ["TELEGRAM_API_HASH"] = "dummyhash"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import source_caption as sc  # noqa: E402
from app import handlers  # noqa: E402
from app.i18n import user_delivery_caption  # noqa: E402

checks = []


def check(name, cond):
    checks.append((name, bool(cond)))


def u16(s):
    return len(s.encode("utf-16-le")) // 2


# platform choice
yt = sc.source_from_infos([{"title": "My Video", "description": "long " * 500}], "https://youtu.be/abc")
check("youtube uses title", yt["text"] == "My Video")
ig = sc.source_from_infos([{"title": "Video by someone", "description": "کپشن پست & <b>x</b>"}], "https://www.instagram.com/reel/abc/")
check("instagram uses description", ig["text"] == "کپشن پست & <b>x</b>")
ig2 = sc.source_from_infos([{"title": "Video by someone"}], "https://www.instagram.com/p/abc/")
check("instagram placeholder title ignored", not ig2.get("text"))
x = sc.source_from_infos([{"title": "user - tweet", "description": "tweet text"}], "https://x.com/u/status/1")
check("x uses description", x["text"] == "tweet text")
tt = sc.source_from_infos([{"title": "tiktok caption", "description": "tiktok caption"}], "https://www.tiktok.com/@a/video/1")
check("tiktok caption", tt["text"] == "tiktok caption")
fb = sc.source_from_infos([{"title": "1K views | 20 reactions", "description": "fb caption"}], "https://www.facebook.com/reel/1")
check("facebook uses description", fb["text"] == "fb caption")
pin = sc.source_from_infos([{"title": "Origami", "description": "| paper craft"}], "https://www.pinterest.com/pin/1/")
check("pinterest uses title", pin["text"] == "Origami")
snd = sc.source_from_infos([{"title": "Flickermood", "track": "Flickermood", "artist": "Forss"}], "https://soundcloud.com/forss/flickermood")
check("soundcloud track+artist", snd["text"] == "Flickermood" and snd["artist"] == "Forss")
th = sc.source_from_infos([{"title": "Post by a", "description": "threads caption"}], "https://www.threads.net/@a/post/xyz")
check("threads caption", th["text"] == "threads caption")
ent = sc.source_from_infos([{"description": "a &amp; b"}], "https://x.com/u/status/2")
check("html entities unescaped", ent["text"] == "a & b")

# display text
check("music display artist - title", sc.display_text(snd, "audio") == "Forss - Flickermood")
check("audio output shows title", sc.display_text({"text": "cap", "title": "Song", "artist": "A", "platform": "youtube"}, "audio") == "A - Song")
check("video shows caption", sc.display_text(ig, "video") == "کپشن پست & <b>x</b>")
check("artist already in title", sc.display_text({"title": "Forss - Flickermood", "artist": "Forss", "platform": "soundcloud"}, "audio") == "Forss - Flickermood")
check("audio tags", sc.audio_tags(snd) == ("Flickermood", "Forss"))

# compose
promo = user_delivery_caption("fa")
check("promo text", "دانلود شده توسط @RadoSave_bot" in promo)
cap, extra = sc.compose(promo, "hello caption")
check("source first, promo below", cap.startswith("hello caption\n\n") and cap.endswith(promo) and not extra)
cap, extra = sc.compose(promo, "")
check("no source -> unchanged promo", cap == promo and extra == [])
long_src = "\n".join(f"line {i} " + "x" * 40 for i in range(300))
cap, extra = sc.compose(promo, long_src)
check("overflow keeps promo on media", cap == promo)
check("overflow split <= 4096", extra and all(u16(p) <= 4096 for p in extra))
check("overflow preserves text", "".join(extra).replace("\n", "").replace(" ", "") == long_src.replace("\n", "").replace(" ", ""))
emoji_src = "😀" * 600
cap, extra = sc.compose(promo, emoji_src)
check("emoji counted as utf-16", cap == promo and extra and all(u16(p) <= 4096 for p in extra))
fit = "y" * (1024 - u16(promo) - 2)
cap, extra = sc.compose(promo, fit)
check("exact fit stays on media", cap.startswith(fit) and not extra and u16(cap) == 1024)

# sidecar
d = Path(tempfile.mkdtemp())
sc.record_source(d, "threads text", platform="threads")
check("sidecar record", sc.read_sidecar(d).get("text") == "threads text")
sc.record_source(d, "other", platform="threads")
check("sidecar not overwritten", sc.read_sidecar(d).get("text") == "threads text")
d2 = Path(tempfile.mkdtemp())
sc.finish_capture(d2, "https://www.instagram.com/p/x/", "Instagram x")
check("placeholder fallback not used", not sc.read_sidecar(d2))
sc.begin_capture()
sc.end_capture()
d3 = Path(tempfile.mkdtemp())
sc.install_ytdlp_capture()
import yt_dlp  # noqa: E402
sc.begin_capture()
orig = None
# simulate capture through wrapper by calling end after manual append
sc._tls.infos.append({"title": "T", "description": "captured desc"})
sc.finish_capture(d3, "https://x.com/a/status/3", "")
check("captured info written", sc.read_sidecar(d3).get("text") == "captured desc")
check("capture inactive after finish", not getattr(sc._tls, "active", False))

# handler planning + cache
promo_fa = user_delivery_caption("fa")
cap, extra = handlers._plan_delivery_caption("fa", {}, "video")
check("handler no source unchanged", cap == promo_fa and extra == [])
key = ("https://x.com/a/status/9", "video", "best")
handlers.source_caption_cache_put(key, {"text": "cached caption", "platform": "twitter"})
cap, extra = handlers._plan_delivery_caption("fa", handlers.source_caption_cache_get(key), "video")
check("cache remembers caption", cap.startswith("cached caption\n\n"))
d4 = Path(tempfile.mkdtemp())
sc.write_sidecar(d4, {"text": "side", "platform": "twitter"})
check("delivery reads sidecar", handlers._source_data_for_delivery(d4, "https://x.com/a/status/4").get("text") == "side")


class Bot:
    def __init__(self):
        self.sent = []
        self.deleted = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(text)
        return type("M", (), {"message_id": 100 + len(self.sent)})()

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)


async def followups():
    bot = Bot()
    ctx = type("C", (), {"bot": bot})()
    ids = []
    scheduled = []
    orig_sched = handlers._schedule_auto_delete
    handlers._schedule_auto_delete = lambda b, c, m: scheduled.append(m)
    try:
        await handlers._send_source_followups(ctx, 1, ["part1", "part2"], ids)
    finally:
        handlers._schedule_auto_delete = orig_sched
    check("followups sent", bot.sent == ["part1", "part2"])
    check("followups tracked", ids == [101, 102])
    check("followups auto-deleted", scheduled == [101, 102])

asyncio.run(followups())

from app.downloader import _instagram_embed_caption  # noqa: E402
page = '<div class="Caption"><a class="CaptionUsername" href="x">user</a><br /><br />line &amp; one<br />two<div class="CaptionComments">c</div>'
check("instagram embed caption parsed", _instagram_embed_caption(page) == "line & one\ntwo")
check("instagram embed without caption", _instagram_embed_caption("<html></html>") == "")

failed = [n for n, ok in checks if not ok]
for n, ok in checks:
    print(("PASS " if ok else "FAIL ") + n)
print(f"{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
