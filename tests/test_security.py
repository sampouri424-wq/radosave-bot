import asyncio, os, sys, socket, logging, io
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:AAFakeFakeFakeFakeFakeFakeFakeFakeFake")
from app.downloader import is_supported_platform_url, download_video, UnsupportedURLError
from app import security
security.install_network_guard()
from pathlib import Path

fails = 0
def check(name, cond):
    global fails
    print(("OK   " if cond else "FAIL ") + name)
    if not cond:
        fails += 1

for u in ["https://www.instagram.com/reel/abc/", "https://instagr.am/p/abc", "https://vm.tiktok.com/xyz/",
          "https://youtu.be/abc", "https://www.youtube.com/watch?v=abc", "https://m.youtube.com/shorts/abc",
          "https://www.threads.net/@a/post/abc", "https://x.com/a/status/1", "https://twitter.com/a/status/1",
          "https://soundcloud.com/a/b", "https://on.soundcloud.com/abc", "https://open.spotify.com/track/abc",
          "spotify:track:4cOdK2wGLETKBW3PvgPWqT", "https://spotify.link/abc", "https://fb.watch/abc/", "https://www.facebook.com/watch/?v=1",
          "https://pin.it/abc", "https://www.pinterest.com/pin/1/", "https://pinterest.co.uk/pin/1/"]:
    check("supported " + u, is_supported_platform_url(u))
for u in ["https://evil.com/?x=//instagram.com/reel/abc", "https://evil.com/instagram.com/", "https://beeg.com/x",
          "http://127.0.0.1/instagram.com/", "http://localhost/", "file:///etc/passwd", "http://169.254.169.254/latest",
          "https://instagram.com@127.0.0.1/", "ftp://youtube.com/x", "http://[::1]/", "http://10.0.0.1/youtube.com/"]:
    check("rejected " + u, not is_supported_platform_url(u))
try:
    download_video("http://127.0.0.1:8080/x", Path("/tmp"), "best")
    check("download_video rejects internal", False)
except UnsupportedURLError:
    check("download_video rejects internal", True)

# network guard
for ip in ["127.0.0.1", "10.1.2.3", "192.168.1.1", "169.254.169.254", "::1", "0.0.0.0", "172.16.0.1"]:
    check("blocked ip " + ip, security.ip_is_blocked(ip))
for ip in ["8.8.8.8", "1.1.1.1"]:
    check("public ip " + ip, not security.ip_is_blocked(ip))
s = socket.socket(); s.settimeout(2)
try:
    s.connect(("127.0.0.1", 9)); check("connect loopback refused", False)
except OSError as e:
    check("connect loopback refused", "non-public" in str(e))
s.close()

# rate limit
security._hits.clear(); security._blocked_until.clear()
ok = all(security.check_rate(555, "msg", now=100.0 + i * 0.1) for i in range(security.MSG_LIMIT))
check("normal rate allowed", ok)
check("flood blocked", not security.check_rate(555, "msg", now=101.5))
check("still blocked within block window", not security.check_rate(555, "msg", now=120.0))
check("unblocked after block", security.check_rate(555, "msg", now=100.0 + security.BLOCK_SECONDS + 5))
check("other user unaffected", security.check_rate(556, "msg", now=101.5))

check("callback ok", security.valid_callback_data("dl:video:360:abcd1234"))
for d in ["", None, "a" * 65, "dl:video:../../x", "x y", "<script>"]:
    check(f"callback rejected {d!r}", not security.valid_callback_data(d))

# scrub
tok = "123456789:AAFakeFakeFakeFakeFakeFakeFakeFakeFake"
check("scrub token", tok not in security.scrub_text("err " + tok))
check("scrub pat", "ghp_" not in security.scrub_text("x ghp_" + "a" * 36))
buf = io.StringIO(); h = logging.StreamHandler(buf); h.addFilter(security.ScrubFilter())
lg = logging.getLogger("scrubtest"); lg.addHandler(h); lg.propagate = False
try:
    raise RuntimeError("boom " + tok)
except RuntimeError:
    lg.error("failed", exc_info=True)
check("scrub traceback", tok not in buf.getvalue())

# webhook secrets
import bot
check("missing header rejected", not bot.webhook_secret_matches(""))
os.environ["WEBHOOK_SECRET"] = "NewSecret_123"
os.environ.pop("WEBHOOK_SECRET_TRANSITION", None)
check("new secret accepted", bot.webhook_secret_matches("NewSecret_123"))
check("old derived rejected when enforced", not bot.webhook_secret_matches(bot._derived_webhook_secret()))
os.environ["WEBHOOK_SECRET_TRANSITION"] = "1"
check("old derived accepted in transition", bot.webhook_secret_matches(bot._derived_webhook_secret()))
check("wrong rejected in transition", not bot.webhook_secret_matches("nope"))

# private gate
from telegram import Update, Bot
from telegram.ext import ApplicationHandlerStop
b = Bot(os.environ["TELEGRAM_BOT_TOKEN"])
def upd(chat_type, **extra):
    d = {"update_id": 1, "message": {"message_id": 1, "date": 0, "chat": {"id": -5 if chat_type != "private" else 5, "type": chat_type}, "from": {"id": 5, "is_bot": False, "first_name": "a"}, "text": "hi"}}
    d.update(extra)
    return Update.de_json(d, b)
async def stopped(u):
    try:
        await security.private_only_gate(u, None); return False
    except ApplicationHandlerStop:
        return True
check("private passes", not asyncio.run(stopped(upd("private"))))
check("group stopped", asyncio.run(stopped(upd("group"))))
check("supergroup stopped", asyncio.run(stopped(upd("supergroup"))))
cp = Update.de_json({"update_id": 2, "channel_post": {"message_id": 1, "date": 0, "chat": {"id": -100123, "type": "channel", "title": "c"}, "text": "hello"}}, b)
check("channel post stopped", asyncio.run(stopped(cp)))
sa = Update.de_json({"update_id": 3, "channel_post": {"message_id": 1, "date": 0, "chat": {"id": -100123, "type": "channel", "title": "c"}, "text": "/setarchive"}}, b)
check("/setarchive channel post still handled", not asyncio.run(stopped(sa)))
print("FAILURES:", fails)
sys.exit(1 if fails else 0)
