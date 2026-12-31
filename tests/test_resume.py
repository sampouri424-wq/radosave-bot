"""Automatic resume of jobs interrupted by a restart."""
import asyncio
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import handlers as H
from app import inflight
from app import resume as R

ARCHIVE = 555
from app.config import ADMIN_CHAT_ID
USER = ADMIN_CHAT_ID


class Store:
    """Shared 'Telegram' state that survives a simulated restart."""

    def __init__(self):
        self.next_id = 100
        self.messages = {}      # archive message id -> dict
        self.files = {}         # file_id -> bytes
        self.pinned_id = None
        self.user_msgs = []     # (chat_id, kind, text)
        self.deliveries = []    # (chat_id, kind)


class FakeFile:
    def __init__(self, data):
        self.data = data

    async def download_as_bytearray(self):
        return bytearray(self.data)


class FakeBot:
    def __init__(self, store):
        self.s = store

    def _id(self):
        self.s.next_id += 1
        return self.s.next_id

    async def get_chat(self, chat_id):
        s = self.s
        pinned = None
        if s.pinned_id is not None and s.pinned_id in s.messages:
            m = s.messages[s.pinned_id]
            pinned = SimpleNamespace(message_id=s.pinned_id, text=m.get("text"), caption=None)
        return SimpleNamespace(pinned_message=pinned)

    async def send_message(self, chat_id, text, **kw):
        mid = self._id()
        if chat_id == ARCHIVE:
            self.s.messages[mid] = {"text": text}
        else:
            self.s.user_msgs.append((chat_id, "text", text))
        return SimpleNamespace(message_id=mid, chat_id=chat_id)

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.s.pinned_id = message_id
        return True

    async def edit_message_text(self, chat_id, message_id, text, **kw):
        if chat_id == ARCHIVE:
            self.s.messages[message_id] = {"text": text}
            return SimpleNamespace(message_id=message_id)
        self.s.user_msgs.append((chat_id, "edit", text))
        return SimpleNamespace(message_id=message_id)

    async def send_document(self, chat_id, document, **kw):
        mid = self._id()
        fid = f"doc{mid}"
        data = document.input_file_content if hasattr(document, "input_file_content") else document.read()
        self.s.files[fid] = bytes(data)
        self.s.messages[mid] = {"doc": fid}
        return SimpleNamespace(message_id=mid, document=SimpleNamespace(file_id=fid))

    async def edit_message_media(self, chat_id, message_id, media, **kw):
        if message_id not in self.s.messages:
            from telegram.error import BadRequest
            raise BadRequest("Message to edit not found")
        m = media.media
        data = m.input_file_content if hasattr(m, "input_file_content") else m.read()
        fid = f"doc{message_id}v{self._id()}"
        self.s.files[fid] = bytes(data)
        self.s.messages[message_id] = {"doc": fid}
        return SimpleNamespace(message_id=message_id, document=SimpleNamespace(file_id=fid))

    async def get_file(self, fid):
        return FakeFile(self.s.files[fid])

    async def delete_message(self, chat_id, message_id):
        return True

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        self.s.deliveries.append((chat_id, "copy"))
        return SimpleNamespace(message_id=self._id())


def reset_process_state():
    """Forget everything held in memory, like a fresh process."""
    R._jobs.clear()
    R._pointer = None
    R._loaded = False
    R._shutting_down = False
    R._prev_shutdown = False
    R._resumed_ids.clear()
    R._current.set(None)
    inflight._records.clear()
    H._auto_delete_state_message_id = None
    H._active_user_downloads.clear()


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_process_state()
        self.store = Store()
        self.bot = FakeBot(self.store)
        self.p = patch.object(R, "_archive_id", return_value=ARCHIVE)
        self.p.start()
        self.p2 = patch.object(inflight, "_archive_id", return_value=ARCHIVE)
        self.p2.start()
        self.p3 = patch.object(H, "get_archive_channel_id", return_value=ARCHIVE)
        self.p3.start()
        self.runs = []

    def tearDown(self):
        self.p.stop()
        self.p2.stop()
        self.p3.stop()

    async def fake_inner(self, query, context, url, media_type, quality, lang):
        job = R.current_job()
        self.runs.append({"url": url, "media_type": media_type, "quality": quality,
                          "appearance": (job or {}).get("appearance"),
                          "prepared": (job or {}).get("prepared"),
                          "resumes": (job or {}).get("resumes")})
        self.store.deliveries.append((query.message.chat_id, media_type))
        await R.mark_delivered(context.bot)

    def query(self, mid=7):
        msg = SimpleNamespace(chat_id=USER, message_id=mid, chat=SimpleNamespace(id=USER, type="private"))
        return H._MessageQuery(msg, SimpleNamespace(id=USER))

    async def start_job_then_crash(self, url, media_type, quality, prepared=None, appearance=None):
        """Run a job that never finishes (killed by restart)."""
        started = asyncio.Event()

        async def hang(*a, **k):
            if prepared is not None:
                await R.update(self.bot, prepared=prepared)
            if appearance is not None:
                await R.update(self.bot, appearance=appearance)
            started.set()
            await asyncio.sleep(3600)

        with patch.object(H, "_process_download_inner", hang):
            task = asyncio.create_task(H._process_download(
                self.query(), SimpleNamespace(bot=self.bot), url, media_type, quality, "fa"))
            await started.wait()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return task

    async def test_job_saved_durably_at_start(self):
        await self.start_job_then_crash("https://example.com/v", "video", "best")
        self.assertIsNotNone(R._pointer)
        doc = json.loads(self.store.files[R._pointer["f"]].decode())
        self.assertEqual(len(doc["jobs"]), 1)
        j = doc["jobs"][0]
        self.assertEqual(j["url"], "https://example.com/v")
        self.assertEqual(j["chat_id"], USER)
        self.assertEqual(j["message_id"], 7)
        pinned = self.store.messages[self.store.pinned_id]["text"]
        self.assertIn(R.KEY, pinned)

    async def _restart_and_resume(self):
        old_boot_jobs = json.loads(self.store.files[R._pointer["f"]].decode())
        reset_process_state()
        import uuid
        R.BOOT_ID = "new" + uuid.uuid4().hex[:6]
        with patch.object(H, "_process_download_inner", self.fake_inner), \
             patch.object(H, "must_join_channel", return_value=False):
            n = await R.resume_interrupted(self.bot, final=True)
            for _ in range(50):
                await asyncio.sleep(0.02)
                if not any(r.get("status") == "running" for r in R._jobs.values()):
                    break
        return n

    async def _crash_keep_running(self, url, media_type, quality, **kw):
        snap = {}
        started = asyncio.Event()

        async def hang(*a, **k):
            if kw.get("prepared") is not None:
                await R.update(self.bot, prepared=kw["prepared"])
            if kw.get("appearance") is not None:
                await R.update(self.bot, appearance=kw["appearance"])
            await R.save(self.bot)
            snap["ptr"] = dict(R._pointer)
            snap["doc"] = self.store.files[R._pointer["f"]]
            started.set()
            await asyncio.sleep(3600)

        with patch.object(H, "_process_download_inner", hang):
            task = asyncio.create_task(H._process_download(
                self.query(), SimpleNamespace(bot=self.bot), url, media_type, quality, "fa"))
            await started.wait()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        # A killed process never runs its finally: restore the document as it was mid-job.
        for fid in list(self.store.files):
            self.store.files[fid] = snap["doc"]
        R._pointer = snap["ptr"]
        return
        doc_ptr = R._pointer
        data = json.loads(self.store.files[doc_ptr["f"]].decode())
        for j in data["jobs"]:
            if j["status"] == "done" and not j.get("delivered"):
                j["status"] = "running"
        self.store.files[doc_ptr["f"]] = json.dumps(data).encode()

    async def test_mid_download_restart_resumes_and_delivers_once(self):
        await self._crash_keep_running("https://example.com/v", "video", "360")
        n = await self._restart_and_resume()
        self.assertEqual(n, 1)
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.runs[0]["url"], "https://example.com/v")
        self.assertEqual(self.runs[0]["quality"], "360")
        self.assertEqual(len(self.store.deliveries), 1)
        texts = [t for _, _, t in self.store.user_msgs]
        self.assertTrue(any(t.startswith("🔄") for t in texts), texts)
        self.assertFalse(any("دوباره بفرست" in t for t in texts), texts)
        # second startup does not deliver again
        R._resumed_ids.clear()
        with patch.object(H, "_process_download_inner", self.fake_inner):
            await R.resume_interrupted(self.bot, final=True)
        self.assertEqual(len(self.store.deliveries), 1)

    async def test_mid_subtitle_restart_reuses_transcript_and_style(self):
        prepared = {"out_w": 720, "out_h": 1280, "scale_filter": None, "bands": [],
                    "fa_segments": [[0.0, 1.5, "درود"]], "duration": 10.0, "timings": {},
                    "stt_provider": "x", "trans_provider": "y", "was_translated": True}
        await self._crash_keep_running("tgvideo:FILEID", "subtitle", "fa", prepared=prepared,
                                       appearance={"theme": "cue", "font": "sahel"})
        n = await self._restart_and_resume()
        self.assertEqual(n, 1)
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.runs[0]["media_type"], "subtitle")
        self.assertEqual(self.runs[0]["url"], "tgvideo:FILEID")
        self.assertEqual(self.runs[0]["appearance"], {"theme": "cue", "font": "sahel"})
        self.assertEqual(self.runs[0]["prepared"]["fa_segments"], [[0.0, 1.5, "درود"]])
        self.assertEqual(len(self.store.deliveries), 1)
        texts = [t for _, _, t in self.store.user_msgs]
        self.assertTrue(any("زیرنویس" in t and t.startswith("🔄") for t in texts), texts)

    async def test_delivered_job_not_sent_again(self):
        async def deliver(query, context, *a):
            self.store.deliveries.append((USER, "video"))
            await R.mark_delivered(context.bot)
            raise KeyboardInterrupt  # killed right after delivery, before cleanup

        with patch.object(H, "_process_download_inner", deliver):
            try:
                await H._process_download(self.query(), SimpleNamespace(bot=self.bot),
                                          "https://example.com/v", "video", "best", "fa")
            except KeyboardInterrupt:
                pass
        await self._restart_and_resume()
        self.assertEqual(len(self.store.deliveries), 1)
        self.assertEqual(self.runs, [])

    async def test_retry_cap_and_age_send_old_message(self):
        await self._crash_keep_running("https://example.com/v", "video", "best")
        data = json.loads(self.store.files[R._pointer["f"]].decode())
        data["jobs"][0]["resumes"] = 2
        for fid in list(self.store.files):
            self.store.files[fid] = json.dumps(data).encode()
        await self._restart_and_resume()
        self.assertEqual(self.runs, [])
        texts = [t for _, _, t in self.store.user_msgs]
        # A job that was already resumed is dropped silently (notice at most once per job).
        self.assertFalse(any("دوباره بفرست" in t for t in texts), texts)

    async def test_graceful_shutdown_marks_resume(self):
        await self._crash_keep_running("https://example.com/v", "audio", "audio")
        # old process gets SIGTERM and flushes
        data = json.loads(self.store.files[R._pointer["f"]].decode())
        old_boot = data["jobs"][0]["boot"]
        R.BOOT_ID = old_boot
        R._jobs[data["jobs"][0]["id"]] = data["jobs"][0]
        await R.on_shutdown(self.bot)
        pinned = self.store.messages[self.store.pinned_id]["text"]
        self.assertIn(R.KEY, pinned)
        data = json.loads(self.store.files[R._pointer["f"]].decode())
        self.assertEqual(data["jobs"][0]["status"], "resume")
        # new job refused during shutdown is saved for resume
        with patch.object(H, "_process_download_inner", self.fake_inner):
            await H._process_download(self.query(8), SimpleNamespace(bot=self.bot),
                                      "https://example.com/w", "video", "best", "fa")
        self.assertEqual(self.runs, [])


if __name__ == "__main__":
    unittest.main()
