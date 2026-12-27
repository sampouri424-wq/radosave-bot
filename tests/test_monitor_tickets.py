"""Unit tests for automatic slow/failure monitoring tickets (no network)."""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["MONITOR_TICKETS_ENABLED"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yt_dlp  # noqa: E402
from app import handlers, monitor  # noqa: E402
from app.config import ADMIN_CHAT_ID  # noqa: E402
from app.downloader import DownloadResult, MediaItem, PhotoOnlyError  # noqa: E402

checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


class FakeBot:
    def __init__(self, fail_send=False, delay=0.0):
        self.messages = []
        self.fail_send = fail_send
        self.delay = delay
        self.videos = []

    async def send_message(self, chat_id, text, **kw):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail_send:
            raise RuntimeError("telegram down")
        self.messages.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.messages))

    async def send_video(self, chat_id, video, caption=None, **kw):
        self.videos.append(chat_id)
        return SimpleNamespace(message_id=50, video=SimpleNamespace(file_id="fid"))

    async def send_chat_action(self, **kw):
        return True

    async def delete_message(self, **kw):
        return True

    async def copy_message(self, **kw):
        return SimpleNamespace(message_id=60)


USER = SimpleNamespace(id=555, username="tester", full_name="Test User")


async def drain():
    for _ in range(5):
        await asyncio.sleep(0.01)
    pending = [t for t in monitor._background_tasks if not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def main():
    MB = 1024 * 1024
    # ---- budget ----
    cfg = monitor.settings()
    check("base budget ~3 min", abs(cfg["base"] - 180) < 1e-6)
    check("unknown size -> base budget", monitor.budget_seconds(None) == 180)
    b141 = monitor.budget_seconds(int(141.7 * MB))
    check("141 MB budget above observed ~7 min (got %.0fs)" % b141, b141 > 7 * 60)
    os.environ["MONITOR_BASE_SECONDS"] = "60"
    os.environ["MONITOR_SECONDS_PER_MB"] = "1"
    check("env overrides budget", monitor.budget_seconds(10 * MB) == 70)
    del os.environ["MONITOR_BASE_SECONDS"]
    del os.environ["MONITOR_SECONDS_PER_MB"]

    # ---- sanitize ----
    dirty = "boom 123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx cookie: SID=abc; HSID=zzz token=qwerty https://user:pw@proxy:8080 x?access_token=SECRET"
    clean = monitor.sanitize(dirty)
    check("sanitize removes bot token", "AAHxxx" not in clean)
    check("sanitize removes cookie", "HSID=zzz" not in clean)
    check("sanitize removes token value", "qwerty" not in clean)
    check("sanitize removes proxy creds", "user:pw" not in clean)
    check("sanitize removes access_token", "SECRET" not in clean)

    # ---- classification ----
    check("unsupported spotify is user-caused", monitor.classify_failure(type("SpotifyUnsupportedError", (Exception,), {})())[0] == "user")
    check("photo-only audio is user-caused", monitor.classify_failure(PhotoOnlyError("x"))[0] == "user")
    check("invalid url text is user-caused", monitor.classify_failure(Exception("Unsupported URL: abc"))[0] == "user")
    check("private content is rate-limited", monitor.classify_failure(Exception("This video is private"))[0] == "limited")
    check("502 is an error", monitor.classify_failure(Exception("HTTP Error 502: Bad Gateway"))[0] == "error")
    check("'message' does not look like age restriction", monitor.classify_failure(Exception("network message failed"))[0] == "error")

    # ---- slow ticket while running, once, no cancel ----
    monitor.throttle.reset()
    os.environ["MONITOR_BASE_SECONDS"] = "1"
    bot = FakeBot()
    m = monitor.begin(bot, "https://youtu.be/abcdefghijk", "video", "720", USER, queue_wait=12.5)
    work_done = False

    async def work():
        nonlocal work_done
        await asyncio.sleep(1.4)
        work_done = True

    await work()
    await drain()
    check("slow ticket sent while running", len(bot.messages) == 1)
    check("download work not cancelled", work_done)
    if bot.messages:
        chat, text = bot.messages[0]
        check("ticket goes to admin chat", chat == ADMIN_CHAT_ID)
        for needle in ["کند", "یوتیوب", "https://youtu.be/abcdefghijk", "۷۲۰p", "انتظار در صف: 12.5 ثانیه", "@tester", "ID: 555", "دانلود"]:
            check("slow ticket contains %r" % needle, needle in text)
        check("no salam / no IR flag", "سلام" not in text and "\U0001F1EE\U0001F1F7" not in text)
    await asyncio.sleep(0.3)
    await drain()
    check("slow ticket not repeated", len(bot.messages) == 1)
    # later failure reported once
    m.report_failure(RuntimeError("HTTP Error 502"))
    m.report_failure(RuntimeError("HTTP Error 502"))
    m.finish(False)
    await drain()
    check("later failure reported once", len(bot.messages) == 2 and "خطای درخواست" in bot.messages[1][1])

    # ---- size extends budget ----
    monitor.throttle.reset()
    bot2 = FakeBot()
    m2 = monitor.begin(bot2, "https://youtu.be/big", "video", "best", USER)
    m2.set_size(100 * MB)  # budget 1 + 300s
    await asyncio.sleep(0.4)
    await drain()
    check("large file extends budget: no slow ticket", len(bot2.messages) == 0)
    m2.set_stage("upload")
    m2.finish(True)
    await asyncio.sleep(0.01)
    check("watch task cancelled on finish", m2._watch_task.cancelled() or m2._watch_task.done())

    # ---- fast success: no ticket ----
    bot3 = FakeBot()
    m3 = monitor.begin(bot3, "https://www.instagram.com/reel/x/", "video", "720", USER)
    m3.finish(True)
    await drain()
    check("fast success sends no ticket", len(bot3.messages) == 0)

    # ---- user-caused failure skipped ----
    bot4 = FakeBot()
    m4 = monitor.begin(bot4, "https://open.spotify.com/album/x", "audio", "audio", USER)
    m4.report_failure(type("SpotifyUnsupportedError", (Exception,), {})("album"))
    m4.finish(False)
    await drain()
    check("user-caused failure not ticketed", len(bot4.messages) == 0)

    # ---- dedupe same platform+error within cooldown ----
    monitor.throttle.reset()
    os.environ["MONITOR_BASE_SECONDS"] = "180"
    bot5 = FakeBot()
    for i in range(3):
        mm = monitor.begin(bot5, f"https://www.tiktok.com/@a/video/{i}", "video", "720", USER)
        mm.report_failure(RuntimeError("HTTP Error 502"))
        mm.finish(False)
        await drain()
    check("same platform+error deduped in cooldown", len(bot5.messages) == 1)
    mm = monitor.begin(bot5, "https://www.tiktok.com/@a/video/9", "video", "720", USER)
    mm.report_failure(TimeoutError("timed out"))
    mm.finish(False)
    await drain()
    check("different error on same platform not deduped", len(bot5.messages) == 2)
    mm = monitor.begin(bot5, "https://www.instagram.com/reel/z/", "video", "720", USER)
    mm.report_failure(RuntimeError("HTTP Error 502"))
    mm.finish(False)
    await drain()
    check("same error on different platform not deduped", len(bot5.messages) == 3)
    check("suppressed count mentioned", "سرکوب‌شده" in bot5.messages[1][1] and "2" in bot5.messages[1][1])

    # cooldown expiry
    os.environ["MONITOR_DEDUPE_COOLDOWN_SECONDS"] = "0"
    mm = monitor.begin(bot5, "https://www.tiktok.com/@a/video/10", "video", "720", USER)
    mm.report_failure(RuntimeError("HTTP Error 502"))
    mm.finish(False)
    await drain()
    check("after cooldown same error ticketed again", len(bot5.messages) == 4)
    del os.environ["MONITOR_DEDUPE_COOLDOWN_SECONDS"]

    # ---- hourly cap ----
    monitor.throttle.reset()
    os.environ["MONITOR_MAX_TICKETS_PER_HOUR"] = "2"
    bot6 = FakeBot()
    for i in range(4):
        mm = monitor.begin(bot6, f"https://x.com/a/status/{i}", "video", "720", USER)
        mm.report_failure([RuntimeError("HTTP Error 502"), TimeoutError("timed out"), RuntimeError("HTTP 429 too many requests"), RuntimeError("weird")][i])
        mm.finish(False)
        await drain()
    check("hourly cap limits tickets (got %d)" % len(bot6.messages), len(bot6.messages) == 2)
    del os.environ["MONITOR_MAX_TICKETS_PER_HOUR"]
    monitor.throttle.sent_times.clear()
    mm = monitor.begin(bot6, "https://x.com/a/status/99", "video", "720", USER)
    mm.report_failure(RuntimeError("another"))
    mm.finish(False)
    await drain()
    check("after cap window, suppressed count included", len(bot6.messages) == 3 and "سرکوب‌شده" in bot6.messages[-1][1])

    # ---- sending failure never raises / delays ----
    monitor.throttle.reset()
    bad = FakeBot(fail_send=True)
    mm = monitor.begin(bad, "https://youtu.be/q", "video", "720", USER)
    mm.report_failure(RuntimeError("x"))
    mm.finish(False)
    await drain()
    check("ticket send failure swallowed", True)
    nobot = SimpleNamespace()
    mm = monitor.begin(nobot, "https://youtu.be/q", "video", "720", USER)
    mm.report_failure(RuntimeError("x"))
    mm.finish(False)
    await drain()
    check("bot without send_message swallowed", True)

    slowbot = FakeBot(delay=1.0)
    mm = monitor.begin(slowbot, "https://youtu.be/q", "video", "720", USER)
    t0 = time.monotonic()
    mm.report_failure(RuntimeError("x"))
    mm.finish(False)
    check("ticket sending does not block caller", time.monotonic() - t0 < 0.2)
    await asyncio.sleep(1.2)
    await drain()

    # disabled
    os.environ["MONITOR_TICKETS_ENABLED"] = "0"
    monitor.throttle.reset()
    bot7 = FakeBot()
    mm = monitor.begin(bot7, "https://youtu.be/q", "video", "720", USER)
    mm.report_failure(RuntimeError("x"))
    mm.finish(False)
    await drain()
    check("disabled monitor sends nothing", len(bot7.messages) == 0)
    os.environ["MONITOR_TICKETS_ENABLED"] = "1"

    # ---- handler integration ----
    monitor.throttle.reset()
    tmp = Path(tempfile.mkdtemp())

    class Q:
        def __init__(self):
            self.message = SimpleNamespace(chat_id=777, message_id=5, delete=self._delete)
            self.from_user = USER
            self.edits = []

        async def _delete(self):
            return True

        async def edit_message_text(self, text, **kw):
            self.edits.append(text)
            return True

    orig_dv = handlers.download_video

    def failing_download(url, output_dir, quality, user_id=None):
        raise yt_dlp.utils.DownloadError("ERROR: [youtube] abc: HTTP Error 502: Bad Gateway")

    handlers.download_video = failing_download
    bot8 = FakeBot()
    ctx = SimpleNamespace(bot=bot8, bot_data={})
    await handlers._process_download(Q(), ctx, "https://www.youtube.com/watch?v=abcdefghijk", "video", "720", "fa")
    await drain()
    check("handler failure sends one ticket", len(bot8.messages) == 1 and bot8.messages[0][0] == ADMIN_CHAT_ID)
    if bot8.messages:
        check("handler ticket has reason", "502" in bot8.messages[0][1])

    def ok_download(url, output_dir, quality, user_id=None):
        p = Path(output_dir) / "v.mp4"
        p.write_bytes(b"0" * 2048)
        return DownloadResult(items=[MediaItem(path=p, kind="video")], title="t")

    handlers.download_video = ok_download
    handlers.file_id_cache_drop(handlers._cache_key("https://www.youtube.com/watch?v=oksuccess1", "video", "720"))
    bot9 = FakeBot()
    ctx = SimpleNamespace(bot=bot9, bot_data={})
    q = Q()
    await handlers._process_download(q, ctx, "https://www.youtube.com/watch?v=oksuccess1", "video", "720", "fa")
    await drain()
    check("handler success delivered video", len(bot9.videos) == 1)
    check("handler success sends no ticket", len([m for m in bot9.messages if m[0] == ADMIN_CHAT_ID]) == 0)
    handlers.download_video = orig_dv

    # ---- Instagram stories ----
    from app.ig_story import StoryUnavailableError
    for reason in ("expired", "private", "none", "highlight"):
        check(f"story {reason} classified user-caused", monitor.classify_failure(StoryUnavailableError(reason, "x"))[0] == "user")
    check("story sources failed classified error", monitor.classify_failure(StoryUnavailableError("failed", "x"))[0] == "error")
    orig_dv2 = handlers.download_video
    for reason, expect in (("expired", 0), ("private", 0), ("highlight", 0), ("none", 0), ("failed", 1)):
        monitor.throttle.reset()

        def story_fail(url, output_dir, quality, user_id=None, _r=reason):
            raise StoryUnavailableError(_r, "someone")

        handlers.download_video = story_fail
        bot_s = FakeBot()
        await handlers._process_download(Q(), SimpleNamespace(bot=bot_s, bot_data={}),
                                         f"https://www.instagram.com/stories/someone/123456789{len(reason)}/", "video", "best", "fa")
        await drain()
        got = len([m for m in bot_s.messages if m[0] == ADMIN_CHAT_ID])
        check(f"handler story {reason}: {expect} ticket(s) (got {got})", got == expect)
    handlers.download_video = orig_dv2

    failed = [n for n, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
    if failed:
        sys.exit(1)


asyncio.run(main())
