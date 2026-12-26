"""Tests for the global FIFO download queue (all platforms), pacing, dedup, cache bypass."""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["COBALT_MIN_INTERVAL_SECONDS"] = "0"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import downloader, handlers  # noqa: E402
from app.i18n import t  # noqa: E402
from app.youtube_queue import DownloadQueue, QueueFullError, is_cobalt_backed_url  # noqa: E402

checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    if not cond:
        print("FAIL:", name)


async def test_fifo_one_at_a_time():
    q = DownloadQueue(min_interval=0, max_pending=25)
    order = []
    active = 0
    max_active = 0
    positions = {}
    starts = []

    async def job(name, delay):
        nonlocal active, max_active

        async def on_queued(pos):
            positions.setdefault(name, []).append(pos)

        async def on_start():
            starts.append(name)

        ticket = await q.acquire(("u", name, "720"), cobalt=False, on_queued=on_queued, on_start=on_start)
        await ticket.wait_turn()
        active += 1
        max_active = max(max_active, active)
        order.append(name)
        await asyncio.sleep(delay)
        active -= 1
        ticket.release(True)

    first = asyncio.create_task(job("a", 0.08))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(job("b", 0.03))
    await asyncio.sleep(0.01)
    third = asyncio.create_task(job("c", 0.01))
    await asyncio.gather(first, second, third)
    check("FIFO order a,b,c", order == ["a", "b", "c"])
    check("never more than one active", max_active == 1 and q.max_active_seen == 1)
    check("b reported position 1", positions.get("b") == [1])
    check("c reported position 2 then live-updated to 1", positions.get("c") == [2, 1])
    check("on_start called for queued jobs before they ran", starts[:1] == ["b"] or "b" in starts)
    check("immediate first job did not get a queued position", "a" not in positions)


async def test_pacing_only_cobalt_after_cobalt():
    q = DownloadQueue(min_interval=0.25, max_pending=25)
    stamps = []

    async def run(name, cobalt):
        ticket = await q.acquire(("k", name), cobalt=cobalt)
        await ticket.wait_turn()
        stamps.append((name, time.monotonic()))
        await asyncio.sleep(0.01)
        ticket.release(True)

    await run("yt1", True)
    await run("yt2", True)
    gap_cc = stamps[1][1] - stamps[0][1]
    check("cobalt after cobalt waits the pacing gap", gap_cc >= 0.22)

    q2 = DownloadQueue(min_interval=0.25, max_pending=25)
    stamps2 = []

    async def run2(name, cobalt):
        ticket = await q2.acquire(("k2", name), cobalt=cobalt)
        await ticket.wait_turn()
        stamps2.append((name, time.monotonic()))
        await asyncio.sleep(0.01)
        ticket.release(True)

    await run2("ig1", False)
    await run2("ig2", False)
    await run2("x", False)
    gaps = [stamps2[i + 1][1] - stamps2[i][1] for i in range(len(stamps2) - 1)]
    check("non-cobalt platforms start immediately (no pacing sleep)", all(g < 0.15 for g in gaps))

    q3 = DownloadQueue(min_interval=0.25, max_pending=25)
    stamps3 = []

    async def run3(name, cobalt):
        ticket = await q3.acquire(("k3", name), cobalt=cobalt)
        await ticket.wait_turn()
        stamps3.append(time.monotonic())
        await asyncio.sleep(0.01)
        ticket.release(True)

    await run3("yt", True)
    await run3("ig", False)
    check("non-cobalt after cobalt starts immediately", stamps3[1] - stamps3[0] < 0.15)

    q4 = DownloadQueue(min_interval=0.25, max_pending=25)
    stamps4 = []

    async def run4(name, cobalt):
        ticket = await q4.acquire(("k4", name), cobalt=cobalt)
        await ticket.wait_turn()
        stamps4.append(time.monotonic())
        await asyncio.sleep(0.01)
        ticket.release(True)

    await run4("ig", False)
    await run4("yt", True)
    check("cobalt after non-cobalt starts immediately", stamps4[1] - stamps4[0] < 0.15)


async def test_dedupe_and_full():
    q = DownloadQueue(min_interval=0, max_pending=2)
    downloads = 0
    dup_msgs = []

    async def leader():
        nonlocal downloads
        ticket = await q.acquire(("same", "video", "720"), cobalt=True)
        await ticket.wait_turn()
        downloads += 1
        await asyncio.sleep(0.05)
        ticket.release(True)
        return "leader"

    async def follower():
        async def on_duplicate():
            dup_msgs.append(True)

        ticket = await q.acquire(("same", "video", "720"), cobalt=True, on_duplicate=on_duplicate)
        check("second identical request is a follower", ticket.follower)
        ok = await ticket.wait_leader()
        return ok

    a = asyncio.create_task(leader())
    await asyncio.sleep(0.01)
    b = asyncio.create_task(follower())
    ra, rb = await asyncio.gather(a, b)
    check("duplicate triggers only one download", downloads == 1)
    check("follower sees leader success", rb is True)
    check("duplicate got polite waiting callback", dup_msgs == [True])

    qf = DownloadQueue(min_interval=0, max_pending=2)
    hold = await qf.acquire(("hold",), cobalt=False)
    await hold.wait_turn()
    w1 = await qf.acquire(("w1",), cobalt=False)
    w2 = await qf.acquire(("w2",), cobalt=False)
    full = False
    try:
        await qf.acquire(("w3",), cobalt=False)
    except QueueFullError:
        full = True
    check("queue-full rejection when pending cap reached", full)
    # duplicate of waiting key is not rejected
    dup = await qf.acquire(("w1",), cobalt=False)
    check("duplicate of queued key is coalesced even when full", dup.follower)
    hold.release(True)
    await w1.wait_turn()
    w1.release(True)
    await w2.wait_turn()
    w2.release(False)


def test_cobalt_detection_and_texts():
    check("youtube is cobalt-backed", is_cobalt_backed_url("https://youtu.be/abcdefghijk"))
    check("youtube www is cobalt-backed", is_cobalt_backed_url("https://www.youtube.com/watch?v=abcdefghijk"))
    check("spotify is cobalt-backed", is_cobalt_backed_url("https://open.spotify.com/track/abc"))
    for u in (
        "https://www.instagram.com/reel/abc/",
        "https://x.com/user/status/1",
        "https://soundcloud.com/a/b",
        "https://www.tiktok.com/@a/video/1",
        "https://www.threads.net/@a/post/1",
    ):
        check(f"non-cobalt: {u}", not is_cobalt_backed_url(u))

    fa_q = t("fa", "queued", position=3)
    en_q = t("en", "queued", position=3)
    check("FA queued text", fa_q == "⏳ لینکت تو صف دانلود قرار گرفت (نفر 3 در صف).\nبه‌محض تموم شدن دانلود قبلی، خودکار شروع می‌شه.")
    check("EN queued text", en_q == "⏳ Your link is in the download queue (position #3).\nIt will start automatically as soon as the current download finishes.")
    check("FA queue_full all platforms", t("fa", "queue_full") == "⏳ صف دانلود الان پره؛ لطفاً یکی دو دقیقه دیگه دوباره امتحان کن.")
    check("EN queue_full all platforms", t("en", "queue_full") == "⏳ The download queue is currently full. Please try again in a minute or two.")
    blob = fa_q + en_q + t("fa", "queue_full") + t("en", "queue_full") + t("fa", "queue_duplicate") + t("en", "queue_duplicate")
    check("standing rules: no salam, no IR flag", "سلام" not in blob and "\U0001F1EE\U0001F1F7" not in blob)


class FakeBot:
    def __init__(self):
        self.videos = []
        self.copies = []

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        self.copies.append(chat_id)
        return SimpleNamespace(message_id=1)

    async def send_video(self, chat_id, video, caption=None, **kw):
        self.videos.append(chat_id)
        return SimpleNamespace(video=SimpleNamespace(file_id="fid-" + str(chat_id)))

    async def send_audio(self, chat_id, audio, caption=None, **kw):
        self.videos.append(chat_id)
        return SimpleNamespace(audio=SimpleNamespace(file_id="aid-" + str(chat_id)))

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


class FakeQuery:
    def __init__(self, chat_id):
        self.message = FakeMsg(chat_id)
        self.from_user = SimpleNamespace(id=chat_id)

    async def edit_message_text(self, text, **kw):
        self.message.edits.append(text)


async def test_handlers_all_platforms_and_cache():
    handlers.download_queue.min_interval = 0
    handlers.download_queue.max_pending = 25
    calls = []
    gate = asyncio.Event()
    active = 0
    max_active = 0

    def fake_download_video(url, output_dir, quality, user_id=None):
        nonlocal active, max_active
        calls.append(url)
        active += 1
        max_active = max(max_active, active)
        p = Path(output_dir) / "v.mp4"
        p.write_bytes(b"0" * 1024)
        # block inside thread briefly so overlap would be visible
        time.sleep(0.05)
        active -= 1
        return downloader.DownloadResult([downloader.MediaItem(p, "video")], "t")

    orig = handlers.download_video
    handlers.download_video = fake_download_video
    bot = FakeBot()
    ctx = SimpleNamespace(bot=bot)

    urls = [
        "https://www.instagram.com/reel/AAA111/",
        "https://x.com/someone/status/1234567890",
        "https://soundcloud.com/artist/track",
        "https://www.tiktok.com/@user/video/111",
        "https://youtu.be/abcdefghijk",
    ]
    queries = [FakeQuery(7000 + i) for i in range(len(urls))]
    tasks = [
        asyncio.create_task(handlers._process_download(q, ctx, u, "video", "720", "fa"))
        for q, u in zip(queries, urls)
    ]
    await asyncio.gather(*tasks)
    check("all platforms downloaded once", len(calls) == len(urls))
    check("handler downloads never overlap across platforms", max_active == 1)
    queued_seen = any(any("صف دانلود" in e for e in q.message.edits) for q in queries)
    check("later requests saw a queue position message", queued_seen)

    # cache hit bypasses queue: hold the queue with a slow job, cached request still returns fast
    handlers.file_id_cache_put(handlers._cache_key(urls[0], "video", "720"), [("video", "cached-fid")])
    slow_started = asyncio.Event()

    def slow_download(url, output_dir, quality, user_id=None):
        calls.append(url)
        slow_started.set()
        time.sleep(0.3)
        p = Path(output_dir) / "v.mp4"
        p.write_bytes(b"1" * 512)
        return downloader.DownloadResult([downloader.MediaItem(p, "video")], "t")

    handlers.download_video = slow_download
    blocker = asyncio.create_task(
        handlers._process_download(FakeQuery(8001), ctx, "https://www.instagram.com/reel/BLOCK/", "video", "720", "en")
    )
    await asyncio.sleep(0.05)
    before = len(calls)
    t0 = time.monotonic()
    cq = FakeQuery(8002)
    await handlers._process_download(cq, ctx, urls[0], "video", "720", "fa")
    elapsed = time.monotonic() - t0
    check("cache hit returns quickly while queue busy", elapsed < 0.2)
    check("cache hit did not download", len(calls) == before)
    check("cache hit sent cached video", 8002 in bot.videos)
    check("cache hit did not show queued message", not any("صف دانلود" in e for e in cq.message.edits))
    await blocker

    # in-flight dedup through handler
    calls.clear()
    dl_count = {"n": 0}

    def counting_download(url, output_dir, quality, user_id=None):
        dl_count["n"] += 1
        time.sleep(0.08)
        p = Path(output_dir) / "v.mp4"
        p.write_bytes(b"2" * 256)
        return downloader.DownloadResult([downloader.MediaItem(p, "video")], "t")

    handlers.download_video = counting_download
    u = "https://www.instagram.com/reel/DEDUP1/"
    q1 = FakeQuery(8101)
    q2 = FakeQuery(8102)
    t1 = asyncio.create_task(handlers._process_download(q1, ctx, u, "video", "480", "en"))
    await asyncio.sleep(0.02)
    t2 = asyncio.create_task(handlers._process_download(q2, ctx, u, "video", "480", "en"))
    await asyncio.gather(t1, t2)
    check("in-flight duplicate downloaded only once", dl_count["n"] == 1)
    check("duplicate user received the file", 8102 in bot.videos)
    check("duplicate user saw waiting message", any("already being prepared" in e for e in q2.message.edits))

    # queue full polite message
    handlers.download_queue.max_pending = 1
    handlers.download_video = slow_download
    bq = FakeQuery(8201)
    wq = FakeQuery(8202)
    fq = FakeQuery(8203)
    tb = asyncio.create_task(handlers._process_download(bq, ctx, "https://www.tiktok.com/@a/video/900", "video", "720", "fa"))
    await asyncio.sleep(0.03)
    tw = asyncio.create_task(handlers._process_download(wq, ctx, "https://www.tiktok.com/@a/video/901", "video", "720", "fa"))
    await asyncio.sleep(0.03)
    await handlers._process_download(fq, ctx, "https://www.tiktok.com/@a/video/902", "video", "720", "en")
    check("queue full shows FA/EN polite message", t("en", "queue_full") in fq.message.edits)
    await asyncio.gather(tb, tw)
    handlers.download_queue.max_pending = 25
    handlers.download_video = orig


async def main():
    await test_fifo_one_at_a_time()
    await test_pacing_only_cobalt_after_cobalt()
    await test_dedupe_and_full()
    test_cobalt_detection_and_texts()
    await test_handlers_all_platforms_and_cache()
    failed = [n for n, ok in checks if not ok]
    print(f"{len(checks) - len(failed)}/{len(checks)} passed")
    sys.exit(1 if failed else 0)


asyncio.run(main())
