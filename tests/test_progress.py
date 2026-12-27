import asyncio
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telegram.error import BadRequest, RetryAfter  # noqa: E402
from app import progress as P  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeQuery:
    def __init__(self, fail_rich=False, retry_after=None):
        self.edits = []
        self.fail_rich = fail_rich
        self.retry_after = retry_after

    async def edit_message_text(self, text, parse_mode=None, **kw):
        if self.retry_after is not None:
            ra, self.retry_after = self.retry_after, None
            raise RetryAfter(ra)
        if self.fail_rich and parse_mode == "HTML":
            raise BadRequest("Bad Request: can't parse entities: invalid custom emoji")
        self.edits.append((text, parse_mode))
        return True


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok:", msg)


async def main():
    # ---- layout ----
    fa = P.render_progress("fa", 302 * P.MB, 1000 * P.MB, 7.6 * P.MB, 91, rich=True)
    print(fa)
    check(P.CE_DOWNLOAD[0] in fa and P.CE_SIZE[0] in fa and P.CE_SPEED[0] in fa and P.CE_TIME[0] in fa, "FA uses custom emoji ids")
    check(fa.count(P.CE_BAR_FULL[0]) == 3 and fa.count(P.CE_BAR_EMPTY[0]) == 7, "FA bar 3/10")
    check("۳۰٪" in fa and "۳۰۲٫۰" in fa and "۷٫۶" in fa, "FA Persian digits")
    check("۱ دقیقه و ۳۱ ثانیه" in fa, "FA remaining time")
    check("🦁☀️" in fa and "🇮🇷" not in fa and "سلام" not in fa, "FA lion/sun, no IR flag, no salam")
    check("[█" not in fa, "not a copy of the reference bar")
    en = P.render_progress("en", 302 * P.MB, 1000 * P.MB, 7.6 * P.MB, 91, rich=True)
    print(en)
    check("30%" in en and "302.0 MB of 1000.0 MB" in en and "7.6 MB/s" in en and "1 min 31 sec" in en, "EN layout")
    unk = P.render_progress("fa", 50 * P.MB, None, 2 * P.MB, None, rich=True)
    check("٪" not in unk and P.CE_BAR_FULL[0] not in unk and P.CE_BAR_EMPTY[0] not in unk, "unknown total: no fake percentage/bar")
    check("۵۰٫۰ مگابایت" in unk, "unknown total shows downloaded size")
    plain = P.render_progress("fa", 302 * P.MB, 1000 * P.MB, 7.6 * P.MB, 91, rich=False)
    check("<tg-emoji" not in plain and "<b>" not in plain and "🟨🟨🟨⬜⬜⬜⬜⬜⬜⬜" in plain, "plain fallback")

    tmp = Path(tempfile.mkdtemp(prefix="tgdl_test_"))

    # ---- timing: short download never shows ----
    clk = FakeClock()
    q = FakeQuery()
    rep = P.ProgressReporter(q, "fa", tmp, clock=clk)
    rep.started = clk()
    P._registry[rep.directory] = rep
    f = tmp / "v.mp4"
    P.ydl_progress_hook({"status": "downloading", "filename": str(f), "downloaded_bytes": 5 * P.MB,
                         "total_bytes": 10 * P.MB, "speed": P.MB, "info_dict": {"vcodec": "h264", "acodec": "aac"}})
    clk.t += 5
    check(not await rep.maybe_edit() and not q.edits, "no progress message before ~9s for small files")
    clk.t += 5
    check(await rep.maybe_edit() and len(q.edits) == 1, "progress shown after ~9s")
    check(q.edits[-1][1] == "HTML", "progress sent as HTML")
    clk.t += 2
    P.ydl_progress_hook({"status": "downloading", "filename": str(f), "downloaded_bytes": 7 * P.MB,
                         "total_bytes": 10 * P.MB, "speed": P.MB, "info_dict": {}})
    check(not await rep.maybe_edit() and len(q.edits) == 1, "edits at least 4s apart")
    clk.t += 2.5
    check(await rep.maybe_edit() and len(q.edits) == 2, "edit after interval")

    # ---- flood control ----
    q.retry_after = 12
    clk.t += 5
    P.ydl_progress_hook({"status": "downloading", "filename": str(f), "downloaded_bytes": 8 * P.MB,
                         "total_bytes": 10 * P.MB, "speed": P.MB, "info_dict": {}})
    check(not await rep.maybe_edit(), "RetryAfter handled without raising")
    clk.t += 6
    n = len(q.edits)
    check(not await rep.maybe_edit() and len(q.edits) == n, "no edit during flood backoff")
    clk.t += 7
    P.ydl_progress_hook({"status": "downloading", "filename": str(f), "downloaded_bytes": 9 * P.MB,
                         "total_bytes": 10 * P.MB, "speed": P.MB, "info_dict": {}})
    check(await rep.maybe_edit(), "edits resume after backoff")

    # ---- close prevents late overwrite ----
    await rep.close()
    clk.t += 10
    check(not await rep.maybe_edit(), "no progress edit after close")
    check(rep.directory not in P._registry, "unregistered after close")

    # ---- large file shows early ----
    clk = FakeClock()
    q = FakeQuery()
    rep = P.ProgressReporter(q, "en", tmp, clock=clk)
    rep.started = clk()
    P._registry[rep.directory] = rep
    P.bridge_progress(tmp / "cobalt_video_720_x_0.mp4", 3 * P.MB, 120 * P.MB)
    clk.t += 2
    check(await rep.maybe_edit() and len(q.edits) == 1, "large file (>=20MB) shows before 9s")
    check("120.0 MB" in q.edits[-1][0], "bridge total from Content-Length")
    await rep.close()

    # ---- custom emoji rejected -> plain ----
    clk = FakeClock()
    q = FakeQuery(fail_rich=True)
    rep = P.ProgressReporter(q, "fa", tmp, clock=clk)
    rep.started = clk()
    P._registry[rep.directory] = rep
    P.bridge_progress(tmp / "cobalt_video_720_y_0.mp4", 30 * P.MB, None)
    clk.t += 1
    check(await rep.maybe_edit() and q.edits and q.edits[-1][1] is None, "falls back to plain text if custom emoji rejected")
    check("٪" not in q.edits[-1][0], "bridge unknown total: no percentage")
    await rep.close()

    # ---- separate video + audio streams ----
    clk = FakeClock()
    rep = P.ProgressReporter(FakeQuery(), "en", tmp, clock=clk)
    v = str(tmp / "id.f137.mp4")
    a = str(tmp / "id.f140.m4a")
    rep.on_ydl({"status": "downloading", "filename": v, "downloaded_bytes": 40 * P.MB, "total_bytes": 80 * P.MB,
                "speed": P.MB, "info_dict": {"vcodec": "avc1", "acodec": "none"}})
    s = rep.snapshot()
    check(s["downloaded"] == 40 * P.MB and s["total"] is None, "video-only stream: no misleading percentage")
    rep.on_ydl({"status": "finished", "filename": v, "downloaded_bytes": 80 * P.MB, "total_bytes": 80 * P.MB,
                "info_dict": {"vcodec": "avc1", "acodec": "none"}})
    rep.on_ydl({"status": "downloading", "filename": a, "downloaded_bytes": 5 * P.MB, "total_bytes": 20 * P.MB,
                "speed": P.MB, "info_dict": {"vcodec": "none", "acodec": "mp4a"}})
    s = rep.snapshot()
    check(s["downloaded"] == 85 * P.MB and s["total"] == 100 * P.MB, "audio stream adds to finished video (cumulative)")

    # ---- racing bridge transfers: follow furthest ----
    rep.bridge.clear()
    rep.on_bridge(tmp / "c_0.mp4", 10 * P.MB, 100 * P.MB)
    rep.on_bridge(tmp / "c_1.mp4", 25 * P.MB, 100 * P.MB)
    s = rep.snapshot()
    check(s["downloaded"] == 25 * P.MB, "raced Cobalt hosts: shows furthest transfer")

    # ---- lookup from a thread (Cobalt pool) by directory ----
    P._registry[rep.directory] = rep
    import threading
    found = []
    th = threading.Thread(target=lambda: found.append(P.reporter_for_path(tmp / "sub" / "x.mp3")))
    th.start(); th.join()
    check(found == [rep], "reporter found from another thread via download directory")
    other = Path(tempfile.mkdtemp(prefix="tgdl_other_"))
    check(P.reporter_for_path(other / "x.mp4") is None, "other downloads not mixed")
    P._registry.pop(rep.directory, None)

    # hook installed
    import yt_dlp
    import app.downloader  # noqa: F401  (installs the hook)
    check(getattr(yt_dlp.YoutubeDL.__init__, "_radosave_progress", False), "yt-dlp progress hook installed")
    # ---- Cobalt Estimated-Content-Length feeds the percentage ----
    import io as _io
    from app import downloader as _dl
    class _Resp(_io.BytesIO):
        headers = {"Transfer-Encoding": "chunked", "Estimated-Content-Length": str(10 * P.MB)}
        def __enter__(self): return self
        def __exit__(self, *a): return False
    class _Opener:
        def open(self, req, timeout=None): return _Resp(b"\x00" * (10 * P.MB))
    seen_totals = []
    with __import__("unittest.mock", fromlist=["patch"]).patch.object(_dl.urllib.request, "build_opener", lambda *a, **k: _Opener()), \
         __import__("unittest.mock", fromlist=["patch"]).patch.object(_dl, "bridge_progress", lambda dest, done, total: seen_totals.append(total)):
        _dl._download_bridge_file("https://example/tunnel", tmp / "est.mp4")
    check(seen_totals and all(x == 10 * P.MB for x in seen_totals), "Estimated-Content-Length used as total when Content-Length missing")

    print("ALL PASSED")


asyncio.run(main())
