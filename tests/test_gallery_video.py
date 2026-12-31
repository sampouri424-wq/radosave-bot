
"""Gallery compatibility across conversion, downloads, albums, caches and uploads."""
import asyncio
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT_TMP = tempfile.mkdtemp(prefix="gallery-tests-")
os.environ["USER_LANGS_FILE"] = os.path.join(ROOT_TMP, "langs.json")
os.environ.setdefault("DATA_DIR", ROOT_TMP)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image
from telegram import InputMediaVideo
from app import config, downloader, gallery_video as G, handlers as H
from app import mtproto_uploader as MT, resume, support
from app import subtitle_edits as E, subtitle_picker, subtitles as S

ADMIN = config.ADMIN_CHAT_ID
ARCHIVE = -1001234567890
FIXTURES = {}
SEQ = itertools.count(1)


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *map(str, args)], check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def make(name, video, audio="aac", size="160x240", extra=()):
    p = Path(ROOT_TMP) / name
    cmd = ["-f", "lavfi", "-i", f"testsrc=size={size}:rate=10:duration=0.6"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=0.6"]
    cmd += ["-c:v", video, "-threads", "2"]
    if video == "libx264":
        cmd += ["-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", audio]
    cmd += list(extra)
    ffmpeg(*cmd, p)
    FIXTURES[name] = p
    return p


def setUpModule():
    make("h264.mp4", "libx264")
    make("mov.mov", "libx264")
    make("silent.mp4", "libx264", audio=None)
    make("vp9.webm", "libvpx-vp9", audio="libopus", extra=("-deadline", "realtime", "-cpu-used", "8"))
    make("hevc.mp4", "libx265", extra=("-preset", "ultrafast", "-x265-params", "log-level=error"))
    make("av1.mkv", "libsvtav1", extra=("-preset", "12"))
    make("opus.mp4", "libx264", audio="libopus")
    Image.new("RGB", (80, 80), "red").save(Path(ROOT_TMP) / "photo.jpg")
    FIXTURES["photo.jpg"] = Path(ROOT_TMP) / "photo.jpg"
    a = Path(ROOT_TMP) / "audio.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=0.6", a)
    FIXTURES["audio.mp3"] = a


def tearDownModule():
    shutil.rmtree(ROOT_TMP, ignore_errors=True)


class Bot:
    id = 777000111

    def __init__(self):
        self.calls = []

    def record(self, kind, args, kw):
        content = None
        field = kind
        obj = kw.get(field)
        if obj is not None and hasattr(obj, "input_file_content"):
            content = obj.input_file_content
        elif obj is not None and hasattr(obj, "read"):
            content = obj.read()
        rec = dict(kind=kind, args=args, kw=dict(kw), content=content)
        if kind == "media_group":
            rec["album"] = []
            for m in kw["media"]:
                data = getattr(m.media, "input_file_content", None)
                rec["album"].append((m, data))
        self.calls.append(rec)
        mid = 1000 + next(SEQ)
        if kind == "video":
            return SimpleNamespace(message_id=mid, video=SimpleNamespace(
                file_id="VIDEO", width=kw.get("width"), height=kw.get("height"),
                duration=kw.get("duration"), thumbnail=None))
        if kind == "photo":
            return SimpleNamespace(message_id=mid, photo=[SimpleNamespace(file_id="PHOTO")])
        if kind == "document":
            return SimpleNamespace(message_id=mid, document=SimpleNamespace(file_id="DOC"))
        if kind == "audio":
            return SimpleNamespace(message_id=mid, audio=SimpleNamespace(file_id="AUDIO"))
        if kind == "media_group":
            result = []
            for m in kw["media"]:
                if isinstance(m, InputMediaVideo):
                    result.append(SimpleNamespace(message_id=1000 + next(SEQ), video=SimpleNamespace(
                        file_id="VIDEO", width=m.width, height=m.height, duration=m.duration)))
                else:
                    result.append(SimpleNamespace(message_id=1000 + next(SEQ),
                                                  photo=[SimpleNamespace(file_id="PHOTO")]))
            return result
        return SimpleNamespace(message_id=mid)

    def __getattr__(self, name):
        mapping = {
            "send_video": "video", "send_document": "document", "send_photo": "photo",
            "send_audio": "audio", "send_voice": "voice", "send_media_group": "media_group",
            "copy_message": "copy", "send_message": "message", "send_chat_action": "action",
            "delete_message": "delete",
        }
        if name in mapping:
            async def call(*args, **kw):
                return self.record(mapping[name], args, kw)
            return call
        raise AttributeError(name)

    def of(self, kind):
        result = [c for c in self.calls if c["kind"] == kind]
        if kind == "document":
            # Exclude internal job-state documents stored in the private archive.
            from app import resume
            result = [c for c in result
                      if getattr(c["kw"].get("document"), "filename", None) != resume.DOC_NAME]
        return result


class GalleryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bot = Bot()
        self.ctx = SimpleNamespace(bot=self.bot)
        self.deleted = []
        self.patches = [
            patch.object(H, "_runtime_archive_channel_id", ARCHIVE),
            patch.object(H, "_schedule_auto_delete", side_effect=lambda bot, chat, mid, *a, **k: self.deleted.append((chat, mid))),
            patch.object(H, "_schedule_auto_delete_many", side_effect=lambda bot, chat, ids, *a, **k: self.deleted.extend((chat, mid) for mid in ids)),
        ]
        for p in self.patches:
            p.start()
        H._file_id_cache.clear()
        H._gallery_cache_overlay.clear()
        H._cached_video_metadata.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        H._file_id_cache.clear()
        H._gallery_cache_overlay.clear()
        self.tmp.cleanup()

    def fixture(self, name="h264.mp4", directory=None):
        target = Path(directory or self.dir) / f"item{next(SEQ)}{Path(name).suffix}"
        shutil.copyfile(FIXTURES[name], target)
        return target

    def assert_compatible(self, value, width=160, height=240, audio=True):
        if isinstance(value, (bytes, bytearray)):
            p = self.dir / f"check{next(SEQ)}.mp4"
            p.write_bytes(value)
        else:
            p = Path(value)
        data = G.probe(p)
        streams = data.get("streams", [])
        videos = [s for s in streams if s["codec_type"] == "video"]
        audios = [s for s in streams if s["codec_type"] == "audio"]
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["codec_name"], "h264")
        self.assertEqual(videos[0]["pix_fmt"], "yuv420p")
        self.assertEqual((videos[0]["width"], videos[0]["height"]), (width, height))
        self.assertIn("mp4", data["format"]["format_name"])
        self.assertEqual([s["codec_name"] for s in audios], ["aac"] if audio else [])
        self.assertTrue(G.is_faststart(p))

    def assert_video_call(self, call, audio=True):
        video = call["kw"]["video"]
        name = getattr(video, "name", None) or getattr(video, "filename", "")
        self.assertEqual(Path(name).suffix, ".mp4")
        self.assertIs(call["kw"]["supports_streaming"], True)
        self.assertEqual(call["kw"]["width"], 160)
        self.assertEqual(call["kw"]["height"], 240)
        self.assertIn("duration", call["kw"])
        self.assertTrue(call["kw"]["thumbnail"].startswith(b"\xff\xd8"))
        self.assert_compatible(call["content"], audio=audio)

    async def run_download(self, url, name="vp9.webm", media_type="video", quality="best"):
        downloads = []

        def download(u, output_dir, q, user_id=None):
            downloads.append(u)
            return downloader.DownloadResult([downloader.MediaItem(self.fixture(name, output_dir), "video")], "title")

        message = SimpleNamespace(chat_id=ADMIN, delete=AsyncMock(), edit_text=AsyncMock())
        query = SimpleNamespace(message=message, from_user=SimpleNamespace(id=ADMIN, username="admin", full_name="Admin"),
                                edit_message_text=AsyncMock(), answer=AsyncMock())
        with patch.object(H, "download_video", side_effect=download), \
             patch.object(H, "is_authorized", return_value=True):
            await H._process_download(query, self.ctx, url, media_type, quality, "fa")
        return downloads

    def test_compatible_files_are_remuxed_without_reencoding(self):
        for name in ("h264.mp4", "mov.mov", "silent.mp4"):
            with self.subTest(name=name):
                src = self.fixture(name)
                commands = []
                original = G._run

                def capture(cmd, *args, **kw):
                    commands.append(cmd)
                    return original(cmd, *args, **kw)

                with patch.object(G, "_run", side_effect=capture):
                    out = G.prepare(src)
                    again = G.prepare(out.path)
                self.assertEqual(out.action, "remux")
                self.assertEqual(commands[0][commands[0].index("-c:v") + 1], "copy")
                self.assertEqual(len(commands), 1)
                self.assertEqual(again.path, out.path)
                self.assertEqual(out.path.suffix, ".mp4")
                self.assert_compatible(out.path, audio=name != "silent.mp4")

    def test_incompatible_codecs_transcode_at_original_resolution(self):
        for name in ("vp9.webm", "hevc.mp4", "av1.mkv"):
            with self.subTest(name=name):
                commands = []
                original = G._run

                def capture(cmd, *args, **kw):
                    commands.append(cmd)
                    return original(cmd, *args, **kw)

                with patch.object(G, "_run", side_effect=capture):
                    out = G.prepare(self.fixture(name))
                cmd = commands[0]
                self.assertEqual(out.action, "transcode")
                self.assertEqual(cmd[cmd.index("-crf") + 1], "20")
                self.assertIn(cmd[cmd.index("-preset") + 1], ("ultrafast", "superfast"))
                self.assertEqual(cmd[cmd.index("-threads") + 1], "2")
                self.assert_compatible(out.path)

    def test_incompatible_audio_only_reencodes_audio(self):
        out = G.prepare(self.fixture("opus.mp4"))
        self.assert_compatible(out.path)

    def test_odd_dimensions_are_padded_not_shrunk(self):
        src = Path(ROOT_TMP) / "odd.mkv"
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=161x241:rate=10:duration=0.3",
               "-c:v", "ffv1", "-pix_fmt", "yuv444p", src)
        out = G.prepare(src)
        self.assert_compatible(out.path, width=162, height=242, audio=False)

    def test_conversion_failure_does_not_return_incompatible_video(self):
        src = self.fixture("vp9.webm")
        with patch.object(G, "_run", side_effect=G.GalleryVideoError("failed")):
            with self.assertRaises(G.GalleryVideoError):
                G.prepare(src)
        self.assertEqual(list(self.dir.glob(".gallery_*")), [])

    async def test_all_platform_downloads_archive_caption_and_auto_delete(self):
        urls = [
            "https://www.instagram.com/reel/AbCdEfGhI12/",
            "https://www.tiktok.com/@user/video/1234567890123456789",
            "https://youtu.be/gallery0001",
            "https://x.com/user/status/1234567890123456789",
            "https://www.pinterest.com/pin/123456789/",
            "https://www.facebook.com/watch/?v=123456789",
            "https://soundcloud.com/user/track",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.bot.calls.clear()
                self.deleted.clear()
                await self.run_download(url)
                videos = self.bot.of("video")
                self.assertEqual(len(videos), 1, self.bot.calls)
                self.assert_video_call(videos[0])
                for doc in self.bot.of("document"):
                    obj = doc["kw"]["document"]
                    self.assertEqual(doc["kw"]["chat_id"], ARCHIVE)
                    self.assertEqual(getattr(obj, "filename", None), resume.DOC_NAME)
                self.assertEqual(videos[0]["kw"]["caption"], H._plan_delivery_caption("fa", {}, "video")[0])
                copies = self.bot.of("copy")
                self.assertTrue(any(c["kw"].get("chat_id") == ARCHIVE for c in copies))
                self.assertTrue(self.deleted)
        self.assertEqual(config.AUTO_DELETE_SECONDS, 180)

    async def test_unknown_extension_is_detected_as_video(self):
        src = self.fixture("h264.mp4")
        unknown = src.with_suffix(".bin")
        src.rename(unknown)
        self.assertEqual(H._mtproto_kind("video", unknown), "video")
        refs = await H._precache_send(self.ctx, ADMIN, unknown, "video", "caption")
        self.assertEqual(refs[0][0], "video")
        self.assert_video_call(self.bot.of("video")[0])

        downloads = []
        url = "https://youtu.be/gallery0002"

        def download(u, output_dir, q, user_id=None):
            p = Path(output_dir) / "download.bin"
            shutil.copyfile(FIXTURES["hevc.mp4"], p)
            downloads.append(u)
            return downloader.DownloadResult([downloader.MediaItem(p, "video")], "t")

        self.bot.calls.clear()
        query = SimpleNamespace(
            message=SimpleNamespace(chat_id=ADMIN, delete=AsyncMock(), edit_text=AsyncMock()),
            from_user=SimpleNamespace(id=ADMIN, username="a", full_name="A"),
            edit_message_text=AsyncMock(), answer=AsyncMock())
        with patch.object(H, "download_video", side_effect=download):
            await H._process_download(query, self.ctx, url, "video", "best", "fa")
        self.assertEqual(len(downloads), 1)
        self.assert_video_call(self.bot.of("video")[0])
        self.assertFalse(self.bot.of("document"))

    async def test_albums_and_single_video_items(self):
        items = [
            downloader.MediaItem(self.fixture("photo.jpg"), "photo"),
            downloader.MediaItem(self.fixture("vp9.webm"), "video"),
            downloader.MediaItem(self.fixture("hevc.mp4"), "video"),
        ]
        refs = await H._send_photo_items(self.ctx, ADMIN, items, "album caption")
        self.assertEqual([r[0] for r in refs], ["photo", "video", "video"])
        album = self.bot.of("media_group")[0]["album"]
        self.assertEqual(album[0][0].caption, "album caption")
        for media, content in album[1:]:
            self.assertIsInstance(media, InputMediaVideo)
            self.assertTrue(media.supports_streaming)
            self.assertEqual((media.width, media.height), (160, 240))
            self.assertIsNotNone(media.thumbnail)
            self.assert_compatible(content)

        self.bot.calls.clear()
        await H._send_photo_items(self.ctx, ADMIN, [items[1]], "single")
        self.assert_video_call(self.bot.of("video")[0])

        self.bot.calls.clear()
        with patch.object(H, "TELEGRAM_PHOTO_MAX_BYTES", 1):
            await H._send_photo_items(self.ctx, ADMIN, items[:2], "mixed")
        self.assert_video_call(self.bot.of("video")[0])
        self.assertEqual(len(self.bot.of("document")), 1)  # oversized photo remains a document

    async def test_photos_and_audio_are_unchanged(self):
        photo = self.fixture("photo.jpg")
        audio = self.fixture("audio.mp3")
        await H._send_photo_items(self.ctx, ADMIN, [downloader.MediaItem(photo, "photo")], "p")
        self.assertEqual(self.bot.of("photo")[0]["content"], photo.read_bytes())
        await H._precache_send(self.ctx, ADMIN, audio, "audio", "a")
        self.assertEqual(self.bot.of("audio")[0]["content"], audio.read_bytes())
        await H._send_cached(self.ctx, ADMIN, [("photo", "P"), ("document", "D")], "c", media_type="audio")
        self.assertEqual(self.bot.of("document")[-1]["kw"]["document"], "D")

        standalone = self.fixture("photo.jpg")
        with patch.object(H, "TELEGRAM_PHOTO_MAX_BYTES", 1):
            await H._precache_send(self.ctx, ADMIN, standalone, "video", "p")
        self.assertEqual(self.bot.of("document")[-1]["content"], photo.read_bytes())

        attrs, thumb, mime, _, _ = MT._prepare_media(audio, "audio", "song")
        self.assertEqual(mime, "audio/mpeg")
        self.assertIsNone(thumb)

    async def test_legacy_document_cache_falls_through_and_is_preserved(self):
        url = "https://youtu.be/gallery0003"
        key = H._cache_key(url, "video", "best")
        legacy = [("document", "OLD_DOCUMENT")]
        H.file_id_cache_put(key, legacy)
        original_entry = H._file_id_cache[key]

        downloads = await self.run_download(url)
        self.assertEqual(downloads, [url])
        self.assertEqual(H._file_id_cache[key], original_entry)
        self.assertEqual(len(self.bot.of("video")), 1)
        self.assertFalse(self.bot.of("document"))

        # Subsequent requests use the newly compatible video without changing the old entry.
        downloads = await self.run_download(url)
        self.assertEqual(downloads, [])
        self.assertEqual(H._file_id_cache[key], original_entry)
        cached = self.bot.of("video")[-1]["kw"]
        self.assertEqual(cached["video"], "VIDEO")
        self.assertEqual((cached["width"], cached["height"]), (160, 240))
        self.assertTrue(cached["supports_streaming"])

    async def test_cached_document_album_is_not_sent(self):
        items = [("photo", "P"), ("document", "OLD")]
        with self.assertRaises(H.GalleryCacheMiss):
            await H._send_cached(self.ctx, ADMIN, items, "caption", media_type="video")
        self.assertEqual(self.bot.calls, [])

    async def test_cached_album_metadata_and_photo_documents(self):
        items = [
            downloader.MediaItem(self.fixture("photo.jpg"), "photo"),
            downloader.MediaItem(self.fixture("h264.mp4"), "video"),
        ]
        refs = await H._send_photo_items(self.ctx, ADMIN, items, "c")
        self.bot.calls.clear()
        await H._send_cached(self.ctx, ADMIN, refs, "cached", media_type="video")
        media = self.bot.of("media_group")[0]["album"][1][0]
        self.assertEqual((media.width, media.height), (160, 240))

        with patch.object(H, "TELEGRAM_PHOTO_MAX_BYTES", 1):
            ref = (await H._send_photo_items(self.ctx, ADMIN, items[:1], "c"))[0]
        key = H._cache_key("https://example.com/photos", "video", "best")
        H.file_id_cache_put(key, [ref])
        self.assertEqual(H._delivery_cache_get(key), [ref])

    async def test_persian_and_english_subtitle_outputs(self):
        from app import subtitle_target
        for target in ("fa", "en"):
            with self.subTest(target=target):
                self.bot.calls.clear()
                seen = []
                choice = {"theme": "default", "font": "montserrat" if target == "en" else "sahel"}
                event = asyncio.Event()
                event.set()
                picker = SimpleNamespace(
                    status=None, selected=True, choice=choice, event=event,
                    closed=False, cancelled=False, control=None,
                    wait=AsyncMock(return_value=choice), suspend=lambda: None,
                    resume=AsyncMock(), held=True,
                )

                def prepare(path, work, *args, **kw):
                    seen.append(subtitle_target.current.get())
                    return {"prepared": {"work": work}}

                def finish(prepared, **kw):
                    return {"path": self.fixture("vp9.webm", prepared["work"])}

                url = f"https://youtu.be/gallerysub{target}"
                with patch.object(H, "process_video_subtitles", side_effect=prepare), \
                     patch.object(subtitle_picker, "open_picker", return_value=picker), \
                     patch.object(subtitle_picker, "Slot") as slot, \
                     patch("app.subtitles.finish_video_subtitles", side_effect=finish):
                    # Use the real download semaphore for the slot.
                    class TestSlot:
                        held = True
                        def __init__(self, semaphore, ticket):
                            self.semaphore = semaphore
                        async def __aenter__(self):
                            await self.semaphore.acquire()
                            return self
                        async def __aexit__(self, *args):
                            self.semaphore.release()
                        def suspend(self):
                            pass
                        async def resume(self):
                            pass
                        def cancel_release(self):
                            pass
                    slot.side_effect = TestSlot
                    await asyncio.wait_for(
                        self.run_download(url, media_type="subtitle", quality=target), timeout=15)
                self.assertEqual(seen, [target], self.bot.calls)
                self.assert_video_call(self.bot.of("video")[0])
                self.assertFalse(self.bot.of("document"))

    async def test_subtitle_edit_rerender(self):
        source = self.fixture("h264.mp4")
        data = dict(segments=[S.Segment(0, .5, "درود")], bands=[], duration=1,
                    width=160, height=240, scale_filter=None)
        rec = E.save(ADMIN, source, data, "https://example.com/edit")

        def render(rec, work, style, segments, progress=None):
            return self.fixture("hevc.mp4", work)

        message = SimpleNamespace(chat_id=ADMIN, message_id=999, delete=AsyncMock(), edit_text=AsyncMock())
        query = SimpleNamespace(data=f"subedit:bigger:{rec['token']}", message=message, answer=AsyncMock())

        async def status(*args, **kw):
            self.bot.record("message", args, kw)
            return SimpleNamespace(message_id=55, edit_text=AsyncMock(), delete=AsyncMock())

        self.bot.send_message = status
        try:
            with patch.object(E, "render", side_effect=render), patch.object(H, "is_authorized", return_value=True):
                await E.handle_callback(SimpleNamespace(callback_query=query), self.ctx, ADMIN, "fa")
            self.assertEqual(len(self.bot.of("video")), 1, self.bot.calls)
            self.assert_video_call(self.bot.of("video")[0])
            self.assertEqual(self.bot.of("video")[0]["kw"]["caption"], "🎬 زیرنویس ویرایش‌شده")
        finally:
            E.clear(ADMIN)

    async def test_mtproto_uploads_large_archive_and_document_inputs(self):
        from telethon.tl.types import DocumentAttributeVideo, DocumentAttributeFilename
        uploaded = []
        sent = []

        async def upload(client, path):
            p = Path(path)
            snapshot = self.dir / f"upload{next(SEQ)}.mp4"
            shutil.copyfile(p, snapshot)
            uploaded.append((p, snapshot))
            return "uploaded"

        async def send_file(entity, file, **kw):
            sent.append(dict(entity=entity, **kw))
            return SimpleNamespace(id=700 + next(SEQ), chat_id=entity)

        client = SimpleNamespace(send_file=send_file)
        with patch.object(MT, "get_client", AsyncMock(return_value=client)), \
             patch.object(MT, "upload_large_file", side_effect=upload):
            for kind in ("video", "document", "subtitle"):
                await MT.send_large_file(ADMIN, self.fixture("vp9.webm"), kind, "large caption")
                path, snapshot = uploaded[-1]
                self.assertEqual(path.suffix, ".mp4")
                self.assert_compatible(snapshot)
                call = sent[-1]
                self.assertEqual(call["mime_type"], "video/mp4")
                self.assertIs(call["force_document"], False)
                self.assertTrue(call["supports_streaming"])
                self.assertEqual(call["caption"], "large caption")
                attr = next(a for a in call["attributes"] if isinstance(a, DocumentAttributeVideo))
                self.assertEqual((attr.w, attr.h, attr.supports_streaming), (160, 240, True))
                filename = next(a for a in call["attributes"] if isinstance(a, DocumentAttributeFilename))
                self.assertTrue(filename.file_name.endswith(".mp4"))

            with patch.object(H, "BOT_API_MAX_BYTES", 1), \
                 patch.object(H, "is_mtproto_enabled", return_value=True):
                await self.run_download("https://youtu.be/gallery0004", name="hevc.mp4")
            self.assertEqual(sent[-1]["entity"], ARCHIVE)
            self.assertTrue(any(c["kw"].get("from_chat_id") == ARCHIVE for c in self.bot.of("copy")))
            self.assertFalse(self.bot.of("document"))

    async def test_resumed_archive_delivery(self):
        legacy = dict(id="legacy", chat_id=ADMIN, media_type="video",
                      archived=[{"m": 10, "caption": "original caption"}])
        current = dict(id="current", chat_id=ADMIN, media_type="video",
                       archived=[{"m": 11, "caption": "original caption", "gallery_mp4": True}])
        audio = dict(id="audio", chat_id=ADMIN, media_type="audio",
                     archived=[{"m": 12, "caption": "audio"}])
        with patch.object(resume, "_archive_id", return_value=ARCHIVE):
            self.assertFalse(await resume._deliver_archived(self.bot, legacy))
            self.assertEqual(self.bot.calls, [])
            self.assertTrue(await resume._deliver_archived(self.bot, current))
            self.assertEqual(self.bot.of("copy")[-1]["kw"]["caption"], "original caption")
            self.assertTrue(await resume._deliver_archived(self.bot, audio))

        recorded = []

        async def note(items, bot=None):
            recorded.extend(items)

        async def upload(**kw):
            return SimpleNamespace(id=900, chat_id=ARCHIVE)

        with patch.object(MT, "send_large_file", side_effect=upload), \
             patch.object(resume, "note_archived", side_effect=note):
            ok = await H._archive_large_and_deliver(
                self.ctx, ADMIN, self.fixture(), "video", "archive", 
                H._cache_key("https://youtu.be/gallery0005", "video", "best"),
                "https://youtu.be/gallery0005", user_caption="user caption")
        self.assertTrue(ok)
        self.assertTrue(recorded[0]["gallery_mp4"])

    async def test_support_videos_both_directions(self):
        async def download(custom_path):
            shutil.copyfile(FIXTURES["vp9.webm"], custom_path)

        self.bot.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=download))
        doc = SimpleNamespace(file_id="D", file_name="clip.webm", mime_type="video/webm", file_size=1000)
        message = SimpleNamespace(chat_id=123, message_id=5, document=doc, caption="caption")
        await support._copy_content(self.ctx, message, 123, 8, {"caption": "caption [#UID:123]"})
        call = self.bot.of("video")[0]
        self.assert_video_call(call)
        self.assertEqual(call["kw"]["caption"], "caption [#UID:123]")
        self.assertEqual(call["kw"]["chat_id"], ADMIN)

        await support._send_support_video(self.ctx, message, 123)
        self.assert_video_call(self.bot.of("video")[1])
        self.assertFalse(self.bot.of("document"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
