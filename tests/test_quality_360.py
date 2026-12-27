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
check("height before width", fmt.index("height<=360") < fmt.index("width<=360"))
check("no re-encode selector", "worstvideo" in fmt)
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
failed = [n for n, ok in checks if not ok]
for n, ok in checks: print(("PASS " if ok else "FAIL ") + n)
print(f"{len(checks)-len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
