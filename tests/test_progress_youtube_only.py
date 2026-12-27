"""Progress chart is displayed only for YouTube links; other platforms keep the plain status."""
import asyncio
import inspect
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import handlers  # noqa: E402
from app import progress as P  # noqa: E402
from app.downloader import is_youtube_url  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeQuery:
    def __init__(self):
        self.edits = []

    async def edit_message_text(self, text, parse_mode=None, **kw):
        self.edits.append((text, parse_mode))
        return True


class FakeMonitor:
    def __init__(self):
        self.sizes = []

    def set_size(self, n):
        self.sizes.append(n)


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok:", msg)


async def run_hidden(url, tmp):
    clk = FakeClock()
    q = FakeQuery()
    rep = P.ProgressReporter(q, "fa", tmp, clock=clk, show_progress=is_youtube_url(url))
    mon = FakeMonitor()
    rep.monitor = mon
    rep.start()
    rep.on_bridge(tmp / "x.mp3", 30 * P.MB, 30 * P.MB)
    rep.note_size(30 * P.MB)
    clk.t += 30
    await asyncio.sleep(1.3)  # let the background loop tick
    edited = await rep.maybe_edit()
    await rep.close()
    return q, mon, edited, rep


async def main():
    check(P.ProgressReporter(FakeQuery(), "en", tempfile.mkdtemp()).show_progress is True,
          "default keeps showing progress")

    hidden_urls = [
        "https://soundcloud.com/artist/track",
        "https://open.spotify.com/track/abc",
        "https://www.instagram.com/reel/abc/",
        "https://www.tiktok.com/@u/video/1",
        "https://x.com/u/status/1",
        "https://www.facebook.com/watch/?v=1",
        "https://pin.it/abc",
        "https://www.threads.net/@u/post/abc",
    ]
    for i, url in enumerate(hidden_urls):
        tmp = Path(tempfile.mkdtemp(prefix=f"tgdl_hidden_{i}_"))
        q, mon, edited, rep = await run_hidden(url, tmp)
        check(not edited and not q.edits, f"no progress chart for {url}")
        check(mon.sizes == [30 * P.MB], f"monitor still gets the size for {url}")
        check(rep.directory not in P._registry, f"reporter unregistered after close for {url}")

    # YouTube still shows the chart
    tmp = Path(tempfile.mkdtemp(prefix="tgdl_yt_"))
    clk = FakeClock()
    q = FakeQuery()
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    rep = P.ProgressReporter(q, "en", tmp, clock=clk, show_progress=is_youtube_url(url))
    rep.on_bridge(tmp / "v.mp4", 30 * P.MB, 60 * P.MB)
    clk.t += 30
    check(await rep.maybe_edit() and len(q.edits) == 1, "YouTube still shows the progress chart")
    await rep.close()
    tmp = Path(tempfile.mkdtemp(prefix="tgdl_yt2_"))
    check(is_youtube_url("https://youtu.be/dQw4w9WgXcQ"), "youtu.be counts as YouTube")

    # Both handler call sites enable the display only for YouTube
    src = inspect.getsource(handlers)
    calls = re.findall(r"ProgressReporter\([^)]*\)", src)
    check(len(calls) == 2, "exactly two ProgressReporter call sites in handlers")
    check(all("show_progress=is_youtube_url(url)" in c for c in calls),
          "both call sites show progress only for YouTube")

    print("ALL PASSED")


asyncio.run(main())
