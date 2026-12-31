import asyncio
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image
from app import config, covers, cover_ai, cover_design, cover_handlers as ch, handlers as h
from app.keyboards import platform_keyboard

ADMIN = config.ADMIN_CHAT_ID
YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
IG = "https://www.instagram.com/p/C2VFqJMtui4/"


def make_image(path, size=(320, 180), color=(30, 120, 200)):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (size[0], size[1]), color).save(path, "JPEG")
    return covers.Cover(path, size[0], size[1])


class TestCoverAccess(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"COVER_TOOL_ENABLED": "true", "COVER_ADMIN_ONLY": "true", "SUBTITLES_ADMIN_ONLY": "true"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_default_admin_only(self):
        with patch.dict(os.environ):
            os.environ.pop("COVER_ADMIN_ONLY", None)
            self.assertTrue(config.is_cover_admin_only())
            self.assertTrue(config.can_use_covers(ADMIN))
            self.assertFalse(config.can_use_covers(123))
            self.assertFalse(config.can_use_covers(None))

    def test_menu_layout(self):
        from app.security import valid_callback_data
        for lang in ("fa", "en"):
            rows = platform_keyboard(lang, ADMIN).inline_keyboard
            data = [[b.callback_data for b in row] for row in rows]
            self.assertIn(["submode:open"], data)
            self.assertTrue(all(len(row) <= 2 for row in rows))
            i = data.index(["submode:open"])
            self.assertEqual(data[i + 1], ["submode:open_en"])
            self.assertEqual(data[i + 2], ["cover:open"])
            self.assertEqual(data[i + 3], ["support:open", "menu:lang"])
            self.assertEqual(rows[i + 1][0].icon_custom_emoji_id, "5886371069941523029")
            self.assertEqual(rows[i + 1][0].text, "اضافه کردن زیرنویس انگلیسی به ویدیوی فارسی (ترجمه)")
            self.assertEqual(rows[i + 2][0].icon_custom_emoji_id, "5883982922096058231")
            for uid in (None, 123):
                self.assertNotIn("cover:open", [b.callback_data for row in platform_keyboard(lang, uid).inline_keyboard for b in row])
        for row in ch.result_keyboard("abc").inline_keyboard:
            for b in row:
                self.assertTrue(valid_callback_data(b.callback_data))

    def test_public_flag(self):
        with patch.dict(os.environ, {"COVER_ADMIN_ONLY": "false"}):
            cbs = [b.callback_data for row in platform_keyboard("fa", 123).inline_keyboard for b in row]
            self.assertIn("cover:open", cbs)

    def test_texts(self):
        texts = [ch.ADMIN_ONLY, ch.AI_UNAVAILABLE, ch.EXPIRED]
        for x in texts:
            self.assertNotIn("سلام", x)
            self.assertNotIn("\U0001f1ee\U0001f1f7", x)
            self.assertTrue(any("a" <= c.lower() <= "z" for c in x))
        for x in [ch.PROMPT, ch.TITLE_PROMPT, ch.UPLOAD_HELP, ch.EDIT_PROMPT]:
            self.assertNotIn("سلام", x)
            self.assertNotIn("\U0001f1ee\U0001f1f7", x)


class TestCoverExtraction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_fetch(self, missing=(), sizes=None):
        sizes = sizes or {}
        def fetch(url, dest, referer=""):
            self.calls.append(url)
            for m in missing:
                if m in url:
                    raise covers.CoverError("missing")
            size = next((s for k, s in sizes.items() if k in url), (640, 480))
            return make_image(Path(dest).with_suffix(".jpg"), size)
        return fetch

    def test_youtube_maxres(self):
        with patch.object(covers, "fetch_image", side_effect=self.fake_fetch(sizes={"maxresdefault": (1280, 720)})):
            r = covers.download_covers(YT, self.out)
        self.assertEqual((r.items[0].width, r.items[0].height), (1280, 720))
        self.assertEqual(self.calls, [covers.youtube_candidates("dQw4w9WgXcQ")[0]])

    def test_youtube_fallback_and_placeholder(self):
        fetch = self.fake_fetch(sizes={"maxresdefault": (120, 90), "sddefault": (120, 90), "hqdefault": (480, 360)})
        with patch.object(covers, "fetch_image", side_effect=fetch):
            r = covers.download_covers(YT, self.out)
        self.assertEqual(r.items[0].width, 480)
        self.assertEqual([u.rsplit("/", 1)[1] for u in self.calls], ["maxresdefault.jpg", "sddefault.jpg", "hqdefault.jpg"])

    def test_instagram_all_slides_and_video_cover(self):
        import json
        sm = {"edge_sidecar_to_children": {"edges": [
            {"node": {"is_video": True, "video_url": "https://cdn.example/v.mp4", "display_url": "https://cdn.example/1.jpg"}},
            {"node": {"display_url": "https://cdn.example/2.jpg", "display_resources": [
                {"src": "https://cdn.example/2big.jpg", "config_width": 1440, "config_height": 1080}]}},
        ]}}
        page = '"contextJSON":' + json.dumps(json.dumps({"gql_data": {"shortcode_media": sm}}))
        fetch = self.fake_fetch(sizes={"2big": (1440, 1080)})
        with patch.object(covers.dl, "resolve_cookiefile", return_value=None), \
             patch.object(covers.dl, "_http_get", return_value=(IG, page.encode(), "text/html")), \
             patch.object(covers, "fetch_image", side_effect=fetch):
            r = covers.download_covers(IG, self.out)
        self.assertEqual(len(r.items), 2)
        self.assertEqual(r.items[1].width, 1440)
        self.assertNotIn("https://cdn.example/v.mp4", self.calls)

    def test_tiktok_x_threads_pinterest(self):
        fetch = self.fake_fetch()
        with patch.object(covers, "fetch_image", side_effect=fetch), \
             patch.object(covers.dl, "_tikwm_lookup", return_value={"images": ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"], "title": "tt"}):
            r = covers.download_covers("https://www.tiktok.com/@u/photo/123", self.out / "tt")
        self.assertEqual(len(r.items), 2)

        fx = {"tweet": {"text": "x", "media": {"all": [
            {"type": "photo", "url": "https://pbs.twimg.com/media/AAA.jpg?name=small"},
            {"type": "video", "url": "https://video.twimg.com/v.mp4", "thumbnail_url": "https://pbs.twimg.com/thumb/v.jpg"},
        ]}}}
        self.calls.clear()
        with patch.object(covers, "fetch_image", side_effect=fetch), patch.object(covers.dl, "_http_get_json", return_value=fx):
            r = covers.download_covers("https://x.com/u/status/123", self.out / "x")
        self.assertEqual(len(r.items), 2)
        self.assertIn("name=orig", self.calls[0])
        self.assertEqual(self.calls[1], "https://pbs.twimg.com/thumb/v.jpg")

        node = {"carousel_media": [
            {"image_versions2": {"candidates": [{"url": "https://cdn.example/s.jpg", "width": 10, "height": 10},
                                                {"url": "https://cdn.example/l.jpg", "width": 100, "height": 100}]}},
            {"image_versions2": {"candidates": [{"url": "https://cdn.example/c.jpg", "width": 100, "height": 100}]}},
        ]}
        self.assertEqual(covers._threads_nodes(node)[0][0], "https://cdn.example/l.jpg")
        self.assertEqual(len(covers._threads_nodes(node)), 2)

        with patch.object(covers, "fetch_image", side_effect=fetch), \
             patch("app.fb_pinterest._pinterest_media", return_value={"images": ["https://i.pinimg.com/originals/a.jpg", "https://i.pinimg.com/736x/a.jpg", "https://i.pinimg.com/originals/b.jpg"], "title": "pin"}):
            r = covers.download_covers("https://www.pinterest.com/pin/123456789/", self.out / "pin")
        self.assertEqual(len(r.items), 2)

    def test_facebook_and_music(self):
        fetch = self.fake_fetch(sizes={"original": (1200, 1200), "0000b273": (640, 640), "00001e02": (300, 300)})
        info = {"title": "fb", "thumbnail": "https://cdn.example/fb.jpg",
                "thumbnails": [{"url": "https://cdn.example/fb-small.jpg", "width": 100, "height": 100},
                               {"url": "https://cdn.example/fb.jpg", "width": 1000, "height": 1000}]}
        with patch.object(covers, "fetch_image", side_effect=fetch), patch.object(covers, "_ytdlp", return_value=info):
            r = covers.download_covers("https://www.facebook.com/watch/?v=123", self.out / "fb")
        self.assertEqual(len(r.items), 1)
        self.assertEqual(self.calls[-1], "https://cdn.example/fb.jpg")

        sc = {"title": "song", "thumbnail": "https://i1.sndcdn.com/artworks-abc-large.jpg"}
        with patch.object(covers, "fetch_image", side_effect=fetch), patch.object(covers, "_ytdlp", return_value=sc):
            r = covers.download_covers("https://soundcloud.com/a/b", self.out / "sc")
        self.assertEqual(r.items[0].width, 1200)

        from app import spotify
        track = spotify.SpotifyTrack("4cOdK2wGLETKBW3PvgPWqT", "Song", "Artist", "https://i.scdn.co/image/ab67616d00001e02abcd")
        with patch.object(covers, "fetch_image", side_effect=fetch), \
             patch.object(spotify, "fetch_spotify_metadata", return_value=track), \
             patch.object(spotify, "_get", side_effect=OSError("offline")):
            r = covers.download_covers("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT", self.out / "sp")
        self.assertEqual(r.items[0].width, 640)

    def test_fallback_after_source_failure(self):
        with patch.object(covers, "fetch_image", side_effect=self.fake_fetch()), \
             patch.object(covers.dl, "_tikwm_lookup", return_value=None), \
             patch.object(covers, "_ytdlp", return_value={"thumbnail": "https://cdn.example/t.jpg", "title": "t"}):
            r = covers.download_covers("https://www.tiktok.com/@u/video/1234567890", self.out)
        self.assertEqual(r.title, "t")

    def test_unsafe_url_rejected(self):
        with self.assertRaises(covers.dl.UnsupportedURLError):
            covers.download_covers("http://127.0.0.1/a", self.out)
        with self.assertRaises(covers.CoverError):
            covers.fetch_image("http://127.0.0.1/a.jpg", self.out / "a.img")


class TestCoverAI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.src = make_image(self.out / "src.jpg", (320, 180)).path
        cover_ai._gpu_cooldown_until = 0.0

    def tearDown(self):
        self.tmp.cleanup()

    def test_fallback_chain(self):
        calls = []
        def run(provider, image, scale, dest, deadline, auth):
            calls.append(provider["name"])
            if len(calls) == 1:
                raise RuntimeError("temporary service error")
            make_image(dest, (320 * scale, 180 * scale))
            # fetch result content determines format, suffix is irrelevant
            return dest
        with patch.object(cover_ai, "_run_provider", side_effect=run):
            path, w, ht, provider = cover_ai.upscale(self.src, self.out / "ai")
        self.assertEqual((w, ht), (1280, 720))
        self.assertEqual(provider, cover_ai.PROVIDERS[1]["name"])
        self.assertTrue(path.is_file())
        self.assertEqual(cover_ai.choose_scale(1280, 720), 2)

    def test_all_fail_and_invalid_result(self):
        def run(provider, image, scale, dest, deadline, auth):
            make_image(dest, (320, 180))
            return dest
        with patch.object(cover_ai, "_run_provider", side_effect=run) as m:
            with self.assertRaises(cover_ai.AIUnavailable):
                cover_ai.upscale(self.src, self.out / "ai")
        self.assertEqual(m.call_count, len(cover_ai.PROVIDERS))

    def test_quota_skips_other_gpu_services(self):
        calls = []
        def run(provider, image, scale, dest, deadline, auth):
            calls.append(provider["name"])
            if provider.get("gpu"):
                raise RuntimeError("You have exceeded your ZeroGPU quota")
            make_image(dest, (320 * scale, 180 * scale))
            return dest
        try:
            with patch.object(cover_ai, "_run_provider", side_effect=run):
                _, _, _, provider = cover_ai.upscale(self.src, self.out / "ai")
            self.assertEqual(provider, "bookbot/Image-Upscaling-Playground")
            self.assertEqual(len(calls), 2)
        finally:
            cover_ai._gpu_cooldown_until = 0.0

    def test_design_persian_and_no_title(self):
        for i, title in enumerate(["نور پیروز است", "", "Breaking news"]):
            p, w, ht = cover_design.make_thumbnail(self.src, self.out / f"d{i}.jpg", title)
            with Image.open(p) as im:
                self.assertEqual(im.size, (1280, 720))
        self.assertTrue(cover_design.is_rtl("نور پیروز است 2027"))
        self.assertFalse(cover_design.is_rtl("Breaking news"))
        self.assertLessEqual(len(cover_design.clean_title("کلمه " * 100)), 101)


class TestCoverFlow(unittest.TestCase):
    def setUp(self):
        from app import support
        self.env = patch.dict(os.environ, {"COVER_TOOL_ENABLED": "true", "COVER_ADMIN_ONLY": "true"})
        self.env.start()
        self.uid = ADMIN
        self.counter = 100
        self.files = {}
        self.events = []
        self.tmp = tempfile.TemporaryDirectory()

        async def send_document(**kw):
            self.counter += 1
            fid = f"file{self.counter}"
            self.files[fid] = kw["document"].read()
            self.events.append(("send", self.counter))
            return SimpleNamespace(message_id=self.counter, chat_id=kw["chat_id"],
                                   document=SimpleNamespace(file_id=fid), kwargs=kw)

        async def get_file(fid):
            data = self.files[fid]
            async def download_to_drive(custom_path):
                Path(custom_path).write_bytes(data)
            return SimpleNamespace(download_to_drive=download_to_drive)

        async def mirror(context, chat, ids, caption=None):
            self.events.append(("archive", list(ids)))
            return len(ids)

        self.bot = MagicMock()
        self.bot.send_document = AsyncMock(side_effect=send_document)
        self.bot.get_file = AsyncMock(side_effect=get_file)
        self.context = SimpleNamespace(bot=self.bot, user_data={})
        self.ticket = MagicMock()
        self.join = AsyncMock(return_value=False)
        self.monitor = MagicMock()

        def safe(mon, method, *a, **kw):
            if mon is not None:
                getattr(mon, method)(*a, **kw)

        def extract(url, out, user_id=None):
            items = [make_image(Path(out) / "cover_1.jpg"), make_image(Path(out) / "cover_2.jpg", (300, 300))]
            return covers.CoverResult(items, "title")

        self.extract = MagicMock(side_effect=extract)
        self.delete = MagicMock(side_effect=lambda bot, chat, ids: self.events.append(("delete", list(ids))))
        self.patches = [
            patch.object(h, "get_user_lang", lambda uid: "fa"),
            patch.object(h, "must_join_channel", self.join),
            patch.object(h.prefetch_manager, "cancel_user", MagicMock()),
            patch.object(h, "_queue_acquire_turn", AsyncMock(return_value=(self.ticket, False))),
            patch.object(h, "mirror_small_files_to_archive", AsyncMock(side_effect=mirror)),
            patch.object(h, "_schedule_auto_delete_many", self.delete),
            patch.object(h.request_monitor, "begin", MagicMock(return_value=self.monitor)),
            patch.object(h.request_monitor, "safe", side_effect=safe),
            patch.object(covers, "download_covers", self.extract),
            patch.object(support, "clear_support_state", MagicMock()),
        ]
        for p in self.patches:
            p.start()
        h._active_user_downloads.clear()
        ch._records.clear()
        h._subtitle_mode_users.clear()
        ch.clear_mode(ADMIN)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        h._active_user_downloads.clear()
        ch.clear_mode(ADMIN)
        h.flow_store.pop_pending(ADMIN)
        self.env.stop()
        self.tmp.cleanup()

    def update(self, text=None, uid=None, data=None):
        uid = self.uid if uid is None else uid
        status = SimpleNamespace(chat_id=uid, message_id=99, edit_text=AsyncMock(), delete=AsyncMock())
        m = SimpleNamespace(text=text, caption=None, message_id=10, chat_id=uid,
                            chat=SimpleNamespace(id=uid, type="private"),
                            reply_text=AsyncMock(return_value=status), delete=AsyncMock())
        u = SimpleNamespace(effective_message=m, message=m, callback_query=None, channel_post=None,
                            edited_channel_post=None,
                            effective_user=SimpleNamespace(id=uid, username="u", full_name="U", first_name="U", is_bot=False),
                            effective_chat=SimpleNamespace(id=uid, type="private"))
        if data is not None:
            u.callback_query = SimpleNamespace(data=data, from_user=u.effective_user, answer=AsyncMock(),
                                               edit_message_text=AsyncMock(), message=m)
        return u

    def cb(self, data, uid=None):
        u = self.update(uid=uid, data=data)
        asyncio.run(h.handle_callback(u, self.context))
        return u.callback_query

    def send(self, text, uid=None):
        u = self.update(text=text, uid=uid)
        asyncio.run(h.handle_link_message(u, self.context))
        return u

    def test_full_flow_documents_archive_delete_ai_design(self):
        q = self.cb("cover:open")
        self.assertIn("لینک ویدیو یا پست رو بفرست، یا خودت یه عکس بفرست.", q.edit_message_text.call_args.args[0])
        self.send(IG)
        self.assertEqual(self.bot.send_document.await_count, 2)
        first = self.bot.send_document.await_args_list[0].kwargs
        self.assertTrue(first["filename"].endswith(".jpg"))
        self.assertEqual([e[0] for e in self.events], ["send", "send", "archive", "delete"])
        self.assertNotIn(ADMIN, h._active_user_downloads)
        self.assertNotIn(ADMIN, ch._waiting_link)

        kb = first["reply_markup"].inline_keyboard
        ai_data = kb[0][0].callback_data
        design_data = kb[1][0].callback_data

        def fake_upscale(src, out):
            c = make_image(Path(out) / "ai.jpg", (640, 360))
            return c.path, c.width, c.height, "fake"
        with patch.object(cover_ai, "upscale", side_effect=fake_upscale):
            self.cb(ai_data)
        self.assertEqual(self.bot.send_document.await_count, 3)
        self.assertIn("cover_ai", self.bot.send_document.await_args.kwargs["filename"])

        self.cb(design_data)
        self.assertIn(ADMIN, ch._waiting_title)
        with patch.object(cover_design, "make_thumbnail", wraps=cover_design.make_thumbnail) as design:
            self.send("نور پیروز است")
            self.assertEqual(design.call_args.args[2], "نور پیروز است")
        self.assertEqual(self.bot.send_document.await_count, 4)
        self.assertIn("thumbnail", self.bot.send_document.await_args.kwargs["filename"])
        self.cb(design_data.replace("cover:design:", "cover:notitle:"))
        self.assertEqual(self.bot.send_document.await_count, 5)
        self.monitor.finish.assert_called_with(True)

    def test_non_admin_and_other_users_buttons(self):
        q = self.cb("cover:open", uid=123)
        self.assertNotIn(123, ch._waiting_link)
        self.cb("cover:open")
        self.send(YT)
        token = next(iter(ch._records))
        with patch.dict(os.environ, {"COVER_ADMIN_ONLY": "false"}):
            other = self.cb(f"cover:ai:{token}", uid=123)
        self.assertEqual(self.bot.send_document.await_count, 2)
        status = SimpleNamespace(chat_id=123, message_id=1, edit_text=AsyncMock())
        asyncio.run(h._process_download(h._MessageQuery(status, SimpleNamespace(id=123)), self.context, YT, "cover", "original", "fa"))
        self.assertIn("ادمین", status.edit_text.call_args.args[0])

    def test_force_join(self):
        self.join.return_value = True
        self.cb("cover:open")
        self.send(YT)
        self.bot.send_document.assert_not_awaited()
        pending = h.flow_store.get_pending(ADMIN)
        self.assertEqual(pending.media_type, "cover")

    def test_per_user_limit(self):
        self.cb("cover:open")
        h._active_user_downloads.add(ADMIN)
        self.send(YT)
        self.extract.assert_not_called()
        self.assertIn(ADMIN, h._active_user_downloads)

    def test_failures_create_tickets(self):
        self.cb("cover:open")
        self.extract.side_effect = covers.CoverError("No cover image found")
        self.send(YT)
        self.monitor.report_failure.assert_called_once()
        self.monitor.finish.assert_called_with(False)
        self.ticket.release.assert_called_with(False)
        self.assertNotIn(ADMIN, h._active_user_downloads)

        self.extract.side_effect = lambda url, out, user_id=None: covers.CoverResult([make_image(Path(out) / "cover_1.jpg")], "")
        self.cb("cover:open")
        self.send(YT)
        token = next(iter(ch._records))
        self.monitor.reset_mock()
        with patch.object(cover_ai, "upscale", side_effect=cover_ai.AIUnavailable("offline")):
            u = self.update(data=f"cover:ai:{token}")
            asyncio.run(h.handle_callback(u, self.context))
        self.monitor.report_failure.assert_called_once()
        status = u.message.reply_text.return_value
        texts = [c.args[0] for c in status.edit_text.call_args_list]
        self.assertIn(ch.AI_UNAVAILABLE, texts)

    def test_invalid_link_and_switch_modes(self):
        self.cb("cover:open")
        self.send("http://127.0.0.1/private")
        self.extract.assert_not_called()
        self.assertIn(ADMIN, ch._waiting_link)
        self.cb("submode:open")
        self.assertNotIn(ADMIN, ch._waiting_link)
        self.cb("cover:open")
        self.assertFalse(h.in_subtitle_mode(ADMIN))
        self.cb("menu:platforms")
        self.assertNotIn(ADMIN, ch._waiting_link)


if __name__ == "__main__":
    unittest.main()
