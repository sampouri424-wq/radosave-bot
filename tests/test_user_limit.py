"""Per-user download limit: one queued/running download per user; slot always released."""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["MONITOR_TICKETS_ENABLED"] = "0"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import handlers  # noqa: E402
from app.i18n import t  # noqa: E402

checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


class FakeBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, **kw):
        self.messages.append((chat_id, text))
        return SimpleNamespace(message_id=1)

    async def send_chat_action(self, **kw):
        return True

    async def delete_message(self, **kw):
        return True


class Q:
    def __init__(self, uid):
        self.message = SimpleNamespace(chat_id=uid, message_id=5, delete=self._delete)
        self.from_user = SimpleNamespace(id=uid, username="u", first_name="U", last_name=None)
        self.edits = []
        self.alerts = []

    async def _delete(self):
        return True

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)
        return True

    async def answer(self, text=None, show_alert=False, **kw):
        self.alerts.append((text, show_alert))
        return True


gate = None
started = []


def slow_audio(url, output_dir, as_voice, user_id=None):
    started.append(url)
    # block inside the worker thread until the test releases the gate
    import time
    while not gate_flag["open"]:
        time.sleep(0.01)
    raise RuntimeError("simulated failure after running")


gate_flag = {"open": False}

FA = t("fa", "download_busy_user")
EN = t("en", "download_busy_user")


async def main():
    handlers.download_audio = slow_audio
    handlers.download_video = lambda url, output_dir, quality, user_id=None: slow_audio(url, output_dir, False)
    ctx = SimpleNamespace(bot=FakeBot(), bot_data={})

    check("persian message", FA == "⏳ دانلود قبلی‌ات هنوز تموم نشده. لطفاً صبر کن تا تموم بشه، بعد دوباره امتحان کن.")
    check("english message", EN == "⏳ Your previous download isn't finished yet. Please wait until it finishes, then try again.")
    check("no salam or IR flag", all(x not in FA + EN for x in ("سلام", "\U0001F1EE\U0001F1F7")))

    # user 1 starts a SoundCloud audio download (button callback)
    q1 = Q(1001)
    task1 = asyncio.create_task(handlers._process_download(q1, ctx, "https://soundcloud.com/a/one", "audio", "audio", "fa"))
    for _ in range(100):
        if started:
            break
        await asyncio.sleep(0.02)
    check("first download running", len(started) == 1 and 1001 in handlers._active_user_downloads)

    # same user: another button download -> alert, not queued
    q2 = Q(1001)
    await handlers._process_download(q2, ctx, "https://www.youtube.com/watch?v=abcdefghijk", "video", "720", "fa")
    check("second download same user rejected with persian alert", q2.alerts == [(FA, True)])
    check("rejected download not started", len(started) == 1)

    # same user: direct Pinterest / Instagram story path (_MessageQuery) -> status edited
    status = SimpleNamespace(chat_id=1001, message_id=9, edits=[])

    async def edit_text(text, **kw):
        status.edits.append(text)
        return True
    status.edit_text = edit_text
    mq = handlers._MessageQuery(status, SimpleNamespace(id=1001))
    await handlers._gate_or_download(mq, ctx, 1001, "en", "https://pin.it/abc", "video", "best")
    check("direct download same user rejected with english text", status.edits == [EN])
    check("direct rejected download not started", len(started) == 1)

    # another user is not blocked
    q3 = Q(2002)
    task3 = asyncio.create_task(handlers._process_download(q3, ctx, "https://soundcloud.com/b/two", "audio", "audio", "en"))
    for _ in range(100):
        if len(started) >= 2:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)
    check("other user can download meanwhile (queued, not rejected)", 2002 in handlers._active_user_downloads and not q3.alerts)

    # finish (fail) both -> slots released
    gate_flag["open"] = True
    await asyncio.gather(task1, task3)
    check("slot released after failure", 1001 not in handlers._active_user_downloads and 2002 not in handlers._active_user_downloads)

    # cancellation releases the slot
    gate_flag["open"] = False
    before = len(started)
    task4 = asyncio.create_task(handlers._process_download(Q(3003), ctx, "https://soundcloud.com/c/three", "audio", "audio", "fa"))
    for _ in range(100):
        if len(started) > before:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)
    task4.cancel()
    try:
        await task4
    except (asyncio.CancelledError, Exception):
        pass
    check("slot released after cancellation", 3003 not in handlers._active_user_downloads)
    gate_flag["open"] = True

    # user 1 can download again after the previous one ended
    q5 = Q(1001)
    await handlers._process_download(q5, ctx, "https://soundcloud.com/a/four", "audio", "audio", "fa")
    check("user can download again after previous finished", not q5.alerts and 1001 not in handlers._active_user_downloads)

    # invalid link / early error path also releases
    def boom(*a, **k):
        raise ValueError("boom")
    handlers.download_audio = boom
    await handlers._process_download(Q(4004), ctx, "https://soundcloud.com/d/x", "audio", "audio", "fa")
    check("slot released after unexpected error", 4004 not in handlers._active_user_downloads)

    failed = [n for n, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
