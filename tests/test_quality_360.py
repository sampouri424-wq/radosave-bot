"""Video quality menu: only Original and 360p (short side), old callbacks mapped."""
import os, sys, tempfile
os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import downloader, keyboards, handlers  # noqa
from app.fb_pinterest import _pick_video  # noqa
from app.i18n import t  # noqa
checks = []
def check(n, c): checks.append((n, bool(c)))

for lang in ("fa", "en"):
    kb = keyboards.video_quality_keyboard("tok", lang)
    cbs = [b.callback_data for row in kb.inline_keyboard for b in row if (b.callback_data or "").startswith("dl:video:")]
    check(f"{lang}: exactly original + 360", sorted(cbs) == sorted(["dl:video:360:tok", "dl:video:best:tok"]))
    labels = [b.text for row in kb.inline_keyboard for b in row if (b.callback_data or "").startswith("dl:video:")]
    check(f"{lang}: 360 label", any("360" in x or "۳۶۰" in x for x in labels))
    ids = [getattr(b, "icon_custom_emoji_id", None) for row in kb.inline_keyboard for b in row if b.callback_data == "dl:video:360:tok"]
    check(f"{lang}: 360 icon", ids == ["5875251824813942708"])
check("label fa", t("fa", "q_label_360") == "۳۶۰p")
check("label en", t("en", "q_label_360") == "360p")
n = downloader.normalize_video_quality
check("480 -> 360", n("480") == "360")
check("720 -> best", n("720") == "best")
check("1080 -> best", n("1080") == "best")
check("360 stays", n("360") == "360")
check("best stays", n("best") == "best")
check("audio stays", n("audio") == "audio")
fmt = downloader._build_video_format("360")
check("360 uses callable selector", callable(fmt) and fmt is downloader.select_360_formats)
vids = [{"url": "a", "height": 1280, "width": 720, "hls": False}, {"url": "b", "height": 640, "width": 360, "hls": False}]
check("pinterest/fb vertical 360 picks 360x640", _pick_video(vids, "360")["url"] == "b")
check("pinterest/fb vertical best picks 720x1280", _pick_video(vids, "best")["url"] == "a")
check("old 480 picks small", _pick_video(vids, "480")["url"] == "b")
big = [{"url": "a", "height": 1280, "width": 720, "hls": False}, {"url": "c", "height": 854, "width": 480, "hls": False}]
check("no <=360 -> smallest", _pick_video(big, "360")["url"] == "c")
inv = {"adaptiveFormats": [
    {"type": 'video/mp4; codecs="avc1.640028"', "qualityLabel": "1080p", "url": "1"},
    {"type": 'video/mp4; codecs="avc1.4D401E"', "qualityLabel": "360p", "url": "3"},
    {"type": 'video/mp4; codecs="avc1.4D400C"', "qualityLabel": "144p", "url": "4"}]}
check("invidious 360", downloader._inv_video_candidates(inv, "360")[0]["qualityLabel"] == "360p")
check("short side helper", handlers._short_side({"width": 720, "height": 1280}) == 720 and handlers._short_side({"width": 640, "height": 360}) == 360)
check("cobalt 360", "360" in downloader._COBALT_QUALITY_LADDER)
import yt_dlp  # noqa: E402

def _v(fid, w, h, acodec="none", tbr=100, vc="avc1", ext="mp4"):
    return {"format_id": fid, "width": w, "height": h, "vcodec": vc, "acodec": acodec, "ext": ext,
            "tbr": tbr, "url": "http://x/" + fid, "protocol": "https"}

_A = {"format_id": "a", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128, "url": "http://x/a", "protocol": "https"}

def _pick(fmts):
    with yt_dlp.YoutubeDL({"quiet": True, "format": downloader.select_360_formats}) as y:
        sel = list(y.format_selector({"formats": fmts, "has_merged_format": False, "incomplete_formats": False}))
    return sel[0] if sel else {}

sel = _pick([_v("144", 256, 144), _v("360", 640, 360), _v("720", 1280, 720), _A])
check("landscape picks 640x360", (sel.get("width"), sel.get("height")) == (640, 360))
check("merged dict has acodec+protocol", sel.get("acodec") == "mp4a" and sel.get("protocol") == "https+https")
sel = _pick([_v("144", 144, 256), _v("360", 360, 640), _v("720", 720, 1280), _A])
check("portrait picks 360x640", (sel.get("width"), sel.get("height")) == (360, 640))
sel = _pick([_v("180", 180, 320), _v("144", 144, 256), _v("c360", 360, 640, "aac"), _v("720", 720, 1280), _A])
check("portrait with tiny formats picks 360x640", (sel.get("width"), sel.get("height")) == (360, 640))
sel = _pick([_v("av1", 640, 360, tbr=900, vc="av01"), _v("h264", 640, 360, tbr=500), _A])
check("same short side prefers H.264", sel.get("format_id", "").startswith("h264"))
sel = _pick([_v("240", 426, 240), _v("c360", 640, 360, "aac"), _A])
check("combined 360 beats video-only 240", (sel.get("width"), sel.get("height")) == (640, 360))
sel = _pick([_v("480", 854, 480), _v("720", 1280, 720), _A])
check("landscape none<=360 -> smallest", (sel.get("width"), sel.get("height")) == (854, 480))
sel = _pick([_v("480", 480, 854), _v("720", 720, 1280), _A])
check("portrait none<=360 -> smallest", (sel.get("width"), sel.get("height")) == (480, 854))

from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

def _tiktok_key(quality, size, hd_size, hdplay="hd"):
    data = {"id": "1", "play": "p", "hdplay": hdplay, "size": size, "hd_size": hd_size}
    tried = []
    def fake_dl(u, dest, **kw):
        tried.append(u)
        Path(dest).write_bytes(b"x")
        return Path(dest)
    with mock.patch.object(downloader, "_tikwm_lookup", return_value=data), \
         mock.patch.object(downloader, "_download_media_to", side_effect=fake_dl), \
         mock.patch.object(downloader, "_abs_tikwm", side_effect=lambda u: u):
        downloader.tiktok_fallback("https://www.tiktok.com/@a/video/1", Path(tempfile.mkdtemp()), quality)
    return tried[0] if tried else None

check("tiktok 360: play smaller -> play", _tiktok_key("360", 100, 200) == "p")
check("tiktok 360: play larger -> hdplay", _tiktok_key("360", 21471142, 15191484) == "hd")
check("tiktok 360: unknown size -> hdplay", _tiktok_key("360", None, None) == "hd")
check("tiktok 360: unknown hd_size -> hdplay", _tiktok_key("360", 100, 0) == "hd")
check("tiktok best: hdplay first", _tiktok_key("best", 100, 200) == "hd")

failed = [n for n, ok in checks if not ok]
for n, ok in checks: print(("PASS " if ok else "FAIL ") + n)
print(f"{len(checks)-len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
