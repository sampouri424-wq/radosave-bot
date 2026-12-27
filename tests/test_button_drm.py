"""Button acknowledgement survives a brief Telegram network drop; DRM is explained and not ticketed."""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["MONITOR_TICKETS_ENABLED"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yt_dlp  # noqa: E402
from telegram.error import BadRequest, NetworkError, TimedOut  # noqa: E402
from app import downloader, handlers, monitor  # noqa: E402
from app.config import ADMIN_CHAT_ID  # noqa: E402
from app.downloader import DrmProtectedError, download_audio, is_drm_error  # noqa: E402
from app.i18n import t  # noqa: E402

checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


class AnswerQuery:
    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    async def answer(self, *args, **kwargs):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return True


class FakeBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, **kw):
        self.messages.append((chat_id, text))

    async def send_chat_action(self, **kw):
        return True

    async def delete_message(self, **kw):
        return True

    async def copy_message(self, **kw):
        return None


async def drain():
    for _ in range(20):
        await asyncio.sleep(0.02)


USER = SimpleNamespace(id=2066398246, username="owner", first_name="Danial", last_name=None)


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


async def main():
    # ---- callback acknowledgement ----
    q = AnswerQuery([NetworkError("httpx.ConnectError: ")])
    ok = await handlers._safe_answer_query(q)
    check("network drop then success returns True", ok is True and q.calls == 2)

    q = AnswerQuery([
        NetworkError("httpx.ConnectError: "),
        TimedOut("timed out"),
        NetworkError("httpx.ConnectError: "),
    ])
    ok = await handlers._safe_answer_query(q, "starting")
    check("persistent network drop continues button action", ok is False and q.calls == 3)

    q = AnswerQuery([BadRequest("Query is too old and response timeout expired or query id is invalid")])
    ok = await handlers._safe_answer_query(q)
    check("expired callback query still ignored", ok is False and q.calls == 1)

    q = AnswerQuery([BadRequest("Message is not modified")])
    raised = False
    try:
        await handlers._safe_answer_query(q)
    except BadRequest:
        raised = True
    check("other BadRequest still raised", raised and q.calls == 1)

    q = AnswerQuery([])
    ok = await handlers._safe_answer_query(q)
    check("successful answer unchanged", ok is True and q.calls == 1)

    # ---- DRM detection preserved through yt-dlp ----
    drm = yt_dlp.utils.DownloadError("ERROR: [soundcloud] 611148378: This video is DRM protected")
    check("drm text detected", is_drm_error(drm))
    check("ordinary error is not drm", not is_drm_error(RuntimeError("HTTP Error 502")))

    orig = downloader._orig_extract_info

    def boom(self, url, *a, **k):
        raise yt_dlp.utils.DownloadError("ERROR: [soundcloud] 611148378: This video is DRM protected")

    downloader._orig_extract_info = boom
    raised_drm = False
    try:
        yt_dlp.YoutubeDL({"quiet": True}).extract_info("https://soundcloud.com/stormzy1/vossi-bop", download=False)
    except DrmProtectedError as exc:
        raised_drm = "drm protected" in str(exc).lower()
    except Exception:
        raised_drm = False
    finally:
        downloader._orig_extract_info = orig
    check("extract_info converts DRM DownloadError to DrmProtectedError", raised_drm)

    # download_audio must surface DRM, not a generic wrapper
    def boom_audio(url, output_dir, as_voice, user_id=None):
        raise yt_dlp.utils.DownloadError("ERROR: [soundcloud] 1162702600: This video is DRM protected")

    orig_impl = downloader._download_audio_impl
    downloader._download_audio_impl = boom_audio
    surfaced = False
    try:
        download_audio("https://on.soundcloud.com/j2ile6m11OBzoAH97A", Path(tempfile.mkdtemp()), False)
    except DrmProtectedError:
        surfaced = True
    except BaseException as exc:
        surfaced = isinstance(exc, DrmProtectedError)
    finally:
        downloader._download_audio_impl = orig_impl
    check("download_audio preserves DRM reason", surfaced)

    # ---- classification: no ticket for DRM, ticket for real errors ----
    cat, key = monitor.classify_failure(DrmProtectedError("ERROR: [soundcloud] 1: This video is DRM protected"))
    check("DRM classified as user", cat == "user" and key == "drm_protected")
    cat, key = monitor.classify_failure(drm)
    check("DRM DownloadError classified as user", cat == "user" and key == "drm_protected")
    cat, key = monitor.classify_failure(yt_dlp.utils.DownloadError("ERROR: [youtube] abc: HTTP Error 502: Bad Gateway"))
    check("real 502 still an error", cat == "error")

    # ---- handler messages and tickets ----
    fa = t("fa", "err_drm")
    en = t("en", "err_drm")
    check("persian drm message", fa == "❌ این محتوا توسط خود پلتفرم با قفل کپی‌رایت محافظت شده و قابل دانلود نیست.")
    check("english drm message", en == "❌ This content is copyright-protected by the platform and cannot be downloaded.")
    check("no salam or IR flag", "سلام" not in fa and "🇮🇷" not in fa and "🇮🇷" not in en)

    monitor.throttle.reset()
    orig_da = handlers.download_audio

    def drm_download(url, output_dir, as_voice, user_id=None):
        raise DrmProtectedError("ERROR: [soundcloud] 611148378: This video is DRM protected")

    handlers.download_audio = drm_download
    bot = FakeBot()
    qh = Q()
    await handlers._process_download(qh, SimpleNamespace(bot=bot, bot_data={}), "https://on.soundcloud.com/GysZHRf3dw6UzM0F9A", "audio", "audio", "fa")
    await drain()
    check("handler shows persian DRM message", any(fa in (e or "") for e in qh.edits))
    check("handler DRM sends no ticket", len([m for m in bot.messages if m[0] == ADMIN_CHAT_ID]) == 0)

    bot_en = FakeBot()
    qe = Q()
    await handlers._process_download(qe, SimpleNamespace(bot=bot_en, bot_data={}), "https://on.soundcloud.com/j2ile6m11OBzoAH97A", "audio", "audio", "en")
    await drain()
    check("handler shows english DRM message", any(en in (e or "") for e in qe.edits))
    check("handler english DRM sends no ticket", len([m for m in bot_en.messages if m[0] == ADMIN_CHAT_ID]) == 0)
    handlers.download_audio = orig_da

    orig_dv = handlers.download_video

    def failing_download(url, output_dir, quality, user_id=None):
        raise yt_dlp.utils.DownloadError("ERROR: [youtube] abc: HTTP Error 502: Bad Gateway")

    handlers.download_video = failing_download
    bot_fail = FakeBot()
    await handlers._process_download(Q(), SimpleNamespace(bot=bot_fail, bot_data={}), "https://www.youtube.com/watch?v=abcdefghijk", "video", "720", "fa")
    await drain()
    check("real failure still tickets", len([m for m in bot_fail.messages if m[0] == ADMIN_CHAT_ID]) == 1)
    handlers.download_video = orig_dv

    failed = [n for n, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
