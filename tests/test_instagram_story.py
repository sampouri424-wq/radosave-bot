"""Tests for free, cookie-free public Instagram Story downloads."""
import asyncio
import base64
import json
import os
import sys
import tempfile
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ["USER_LANGS_FILE"] = os.path.join(tempfile.mkdtemp(), "langs.json")
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["TELEGRAM_API_ID"] = "12345"
os.environ["TELEGRAM_API_HASH"] = "dummyhash"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest  # noqa: E402

from app import downloader, handlers, ig_story  # noqa: E402
from app.config import AUTO_DELETE_SECONDS  # noqa: E402
from app.i18n import t  # noqa: E402

LOGGED_URL = (
    "https://www.instagram.com/stories/arinaik4/4060821432429118537"
    "?utm_source=ig_story_item_share&knvt=NXR5dXpkdXA4YWU4"
)
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64


def _cache_key(story_id: str) -> str:
    return urllib.parse.quote(base64.b64encode(story_id.encode()).decode() + ".3-ccb7-5")


def _dg_token(filename: str, media_url: str, force: bool) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"filename": filename, "url": media_url, "force": force}).encode()).decode().rstrip("=")
    return "eyJhbGciOiJIUzI1NiJ9." + payload + ".sig"


def _dg_response(items) -> bytes:
    """items: list of (story_id, kind). Builds DownloadGram's JS-escaped HTML."""
    html = '<section class="section"><div class="row download-box">'
    for sid, kind in items:
        thumb = f"https://scontent.cdninstagram.com/v/t51/thumb_{sid}.jpg?stp=p640&ig_cache_key={_cache_key(sid)}&ccb=7"
        if kind == "video":
            media = "https://scontent.cdninstagram.com/o1/v/t2/f2/m78/VIDEO.mp4?_nc_cat=1"
            fname = "downloadgram.org_VIDEO.mp4"
        else:
            media = f"https://scontent.cdninstagram.com/v/t51/full_{sid}.jpg?ig_cache_key={_cache_key(sid)}"
            fname = f"downloadgram.org_full_{sid}.jpg"
        html += (
            f'<div class="download-items"><img src="https://cdn.downloadgram.org/?token={_dg_token(fname, thumb, False)}" alt="Thumb">'
            f'<a href="https://cdn.downloadgram.org/?token={_dg_token(fname, media, True)}" title="Download">Download</a></div>'
        )
    html += "</div></section>"
    escaped = html.replace(" ", "\\x20").replace('"', "\\x22")
    return ("loader['style']['display']='none',document['getElementById']('div_download')['innerHTML']='" + escaped + "';").encode()


def _b64(url: str) -> str:
    return base64.b64encode(url.encode()).decode()


class StoryUrlTests(unittest.TestCase):
    def test_logged_story_url_strips_tracking(self):
        ref = ig_story.parse_instagram_story_url(LOGGED_URL)
        self.assertIsNotNone(ref)
        self.assertEqual(ref.username, "arinaik4")
        self.assertEqual(ref.story_id, "4060821432429118537")
        self.assertEqual(
            ig_story.canonical_story_url(ref),
            "https://www.instagram.com/stories/arinaik4/4060821432429118537/",
        )

    def test_variants(self):
        for url in (
            "https://instagram.com/stories/NatGeo/4060921263668437794/",
            "http://m.instagram.com/stories/natgeo/4060921263668437794",
            "https://www.instagram.com/stories/natgeo/4060921263668437794/?igsh=abc",
        ):
            ref = ig_story.parse_instagram_story_url(url)
            self.assertEqual((ref.username, ref.story_id), ("natgeo", "4060921263668437794"), url)

    def test_username_only(self):
        ref = ig_story.parse_instagram_story_url("https://www.instagram.com/stories/nba/")
        self.assertEqual(ref.username, "nba")
        self.assertIsNone(ref.story_id)

    def test_highlight(self):
        ref = ig_story.parse_instagram_story_url("https://www.instagram.com/stories/highlights/18194432452421322/")
        self.assertTrue(ref.highlight)
        with self.assertRaises(ig_story.StoryUnavailableError) as cm:
            ig_story.download_instagram_story("https://www.instagram.com/stories/highlights/18194432452421322/", Path(tempfile.mkdtemp()))
        self.assertEqual(cm.exception.reason, "highlight")

    def test_non_story_instagram_links_untouched(self):
        for url in (
            "https://www.instagram.com/reel/DhYpDM9IDDH/",
            "https://www.instagram.com/p/DhYpDM9IDDH/",
            "https://www.instagram.com/natgeo/",
            "https://www.youtube.com/watch?v=abc",
            "https://example.com/stories/natgeo/123/",
        ):
            self.assertFalse(ig_story.is_instagram_story_url(url), url)


class DownloadGramParseTests(unittest.TestCase):
    def test_parses_items_and_ids(self):
        body = _dg_response([("4060491320094104803", "video"), ("4060498235427703262", "photo")])

        def fake_request(opener, url, data=None, headers=None, timeout=30):
            self.assertEqual(url, "https://api.downloadgram.org/story")
            self.assertIn(b"url=nba", data)
            return 200, body

        with patch.object(ig_story, "_request", fake_request):
            stories, status = ig_story._dg_stories("nba")
        self.assertIsNone(status)
        self.assertEqual([(s.story_id, s.kind) for s in stories],
                         [("4060491320094104803", "video"), ("4060498235427703262", "photo")])
        self.assertTrue(all(s.url.startswith("https://cdn.downloadgram.org/?token=") for s in stories))

    def test_404_means_no_stories(self):
        with patch.object(ig_story, "_request", lambda *a, **k: (404, b'{"error":"Not Found"}')):
            self.assertEqual(ig_story._dg_stories("nobody"), ([], "not_found"))


class StoryNavigationParseTests(unittest.TestCase):
    def _run(self, profile, stories_api=None, embedded=None):
        page = '<html><meta name="csrf-token" content="tok123">'
        if embedded is not None:
            page += '<profile-page last-stories-prop="' + json.dumps(embedded).replace('"', "&quot;") + '">'
        page += "</html>"
        calls = []

        def fake_request(opener, url, data=None, headers=None, timeout=30):
            calls.append(url)
            if url.endswith("/user/natgeo"):
                return 200, page.encode()
            if url.endswith("/get-user-profile"):
                self.assertEqual(headers["X-CSRF-TOKEN"], "tok123")
                return 200, json.dumps(profile).encode()
            if url.endswith("/get-user-last-stories"):
                return 200, json.dumps({"lastStories": stories_api or []}).encode()
            raise AssertionError(url)

        with patch.object(ig_story, "_request", fake_request):
            return ig_story._sn_stories("natgeo"), calls

    def test_embedded_stories(self):
        embedded = [
            {"id": "4060706414159684828_787132", "type": "image", "url": _b64("https://cdn/a.jpg")},
            {"id": "4061027228815613258_787132", "type": "video", "url": _b64("https://cdn/v.mp4"), "videoUrl": _b64("https://cdn/v.mp4")},
        ]
        (stories, status), _ = self._run({"found": True, "isPrivate": False, "accountInfo": {"id": 787132}}, embedded=embedded)
        self.assertIsNone(status)
        self.assertEqual([(s.story_id, s.kind, s.url) for s in stories], [
            ("4060706414159684828", "photo", "https://cdn/a.jpg"),
            ("4061027228815613258", "video", "https://cdn/v.mp4"),
        ])

    def test_api_stories_when_not_embedded(self):
        api = [{"id": "4060921263668437794_787132", "type": "image", "url": _b64("https://cdn/b.jpg")}]
        (stories, status), calls = self._run({"found": True, "isPrivate": False, "accountInfo": {"id": 787132}}, stories_api=api, embedded=[])
        self.assertEqual([s.story_id for s in stories], ["4060921263668437794"])
        self.assertTrue(any(c.endswith("/get-user-last-stories") for c in calls))

    def test_private_account(self):
        (stories, status), calls = self._run({"found": True, "isPrivate": True, "accountInfo": {"id": 1}})
        self.assertEqual(status, "private")
        self.assertFalse(any(c.endswith("/get-user-last-stories") for c in calls))


def _fake_download(url, dest, **kwargs):
    path = dest.with_suffix(".mp4" if "mp4" in url or "VIDEO" in url else ".jpg")
    path.write_bytes(MP4 if path.suffix == ".mp4" else JPG)
    return path


class StoryDownloadFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_specific_story_selected_and_fallback_to_second_source(self):
        sn = [_story("111", "photo"), _story("222", "video")]
        dg = [ig_story._Story("333", "photo", "https://cdn/333.jpg", "downloadgram")]
        sources = (("storynavigation", lambda u: (sn, None)), ("downloadgram", lambda u: (dg, None)))
        with patch.object(ig_story, "_SOURCES", sources), \
             patch.object(downloader, "_download_media_to", _fake_download):
            res = ig_story.download_instagram_story("https://www.instagram.com/stories/user/333/?utm_source=x", self.tmp)
            self.assertEqual([(i.kind, i.path.name) for i in res.items], [("photo", "story_333.jpg")])
            res = ig_story.download_instagram_story("https://www.instagram.com/stories/user/222/", self.tmp)
            self.assertEqual([(i.kind, i.path.name) for i in res.items], [("video", "story_222.mp4")])

    def test_username_only_returns_album_capped(self):
        sn = [_story(str(1000 + i), "photo" if i % 2 else "video") for i in range(14)]
        with patch.object(ig_story, "_SOURCES", (("storynavigation", lambda u: (sn, None)), ("downloadgram", lambda u: ([], "not_found")))), \
             patch.object(downloader, "_download_media_to", _fake_download):
            res = ig_story.download_instagram_story("https://www.instagram.com/stories/user/", self.tmp)
        self.assertEqual(len(res.items), ig_story.STORY_ALBUM_CAP)

    def test_missing_id_is_expired(self):
        sn = [_story("111", "photo")]
        with patch.object(ig_story, "_SOURCES", (("storynavigation", lambda u: (sn, None)), ("downloadgram", lambda u: ([], "not_found")))), \
             patch.object(ig_story, "_dg_stories", lambda u: ([], "not_found")):
            with self.assertRaises(ig_story.StoryUnavailableError) as cm:
                ig_story.download_instagram_story("https://www.instagram.com/stories/user/999/", self.tmp)
        self.assertEqual(cm.exception.reason, "expired")

    def test_private_account(self):
        with patch.object(ig_story, "_SOURCES", (("storynavigation", lambda u: (None, "private")), ("downloadgram", lambda u: ([], "not_found")))):
            with self.assertRaises(ig_story.StoryUnavailableError) as cm:
                ig_story.download_instagram_story(LOGGED_URL, self.tmp)
        self.assertEqual(cm.exception.reason, "private")

    def test_no_active_stories(self):
        with patch.object(ig_story, "_SOURCES", (("storynavigation", lambda u: ([], "not_found")), ("downloadgram", lambda u: ([], "not_found")))):
            with self.assertRaises(ig_story.StoryUnavailableError) as cm:
                ig_story.download_instagram_story("https://www.instagram.com/stories/user/", self.tmp)
        self.assertEqual(cm.exception.reason, "none")

    def test_downloader_routes_story_without_ytdlp(self):
        sn = [_story("222", "video")]
        with patch.object(ig_story, "_SOURCES", (("storynavigation", lambda u: (sn, None)), ("downloadgram", lambda u: ([], "not_found")))), \
             patch.object(downloader, "_download_media_to", _fake_download), \
             patch.object(downloader.yt_dlp, "YoutubeDL", side_effect=AssertionError("yt-dlp must not be used for stories")):
            res = downloader.download_video("https://www.instagram.com/stories/user/222/", self.tmp, "best")
        self.assertEqual(res.items[0].kind, "video")

    def test_audio_of_photo_story_raises_photo_only(self):
        sn = [_story("111", "photo")]
        with patch.object(ig_story, "_SOURCES", (("storynavigation", lambda u: (sn, None)), ("downloadgram", lambda u: ([], "not_found")))), \
             patch.object(downloader, "_download_media_to", _fake_download):
            with self.assertRaises(downloader.PhotoOnlyError):
                downloader.download_audio("https://www.instagram.com/stories/user/111/", self.tmp, False)


def _story(sid, kind):
    return ig_story._Story(sid, kind, f"https://cdn/{sid}." + ("mp4" if kind == "video" else "jpg"), "storynavigation")


class HandlerTests(unittest.TestCase):
    def test_story_link_skips_picker_and_goes_through_gate(self):
        replies = []

        async def reply_text(text, **kwargs):
            replies.append(text)
            return SimpleNamespace(message_id=5, edit_text=AsyncMock())

        message = SimpleNamespace(text=LOGGED_URL, message_id=4, reply_text=reply_text)
        update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=42))
        gate = AsyncMock()
        with patch.object(handlers, "is_authorized", lambda uid: True), \
             patch.object(handlers, "get_user_lang", lambda uid: "fa"), \
             patch.object(handlers, "_gate_or_download", gate), \
             patch.object(handlers, "tg_retry", lambda fn: fn()):
            asyncio.run(handlers.handle_link_message(update, SimpleNamespace(user_data={})))
        gate.assert_awaited_once()
        args = gate.await_args.args
        self.assertEqual(args[4], LOGGED_URL)
        self.assertEqual(args[5], "video")
        self.assertIn(t("fa", "story_starting"), replies)

    def test_regular_instagram_reel_still_shows_picker(self):
        replies = []
        markups = []

        async def reply_text(text, **kwargs):
            replies.append(text)
            markups.append(kwargs.get("reply_markup"))
            return SimpleNamespace(message_id=5)

        message = SimpleNamespace(text="https://www.instagram.com/reel/DhYpDM9IDDH/", message_id=4, reply_text=reply_text)
        update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=42))
        gate = AsyncMock()
        with patch.object(handlers, "is_authorized", lambda uid: True), \
             patch.object(handlers, "get_user_lang", lambda uid: "fa"), \
             patch.object(handlers, "_gate_or_download", gate), \
             patch.object(handlers, "tg_retry", lambda fn: fn()):
            asyncio.run(handlers.handle_link_message(update, SimpleNamespace(user_data={})))
        gate.assert_not_awaited()
        self.assertIn(t("fa", "choose_type"), replies)
        self.assertIsNotNone(markups[0])

    def test_messages_bilingual_and_rules(self):
        for lang in ("fa", "en"):
            for key in ("story_starting", "err_story_unavailable", "err_story_private", "err_story_highlight"):
                text = t(lang, key)
                self.assertNotEqual(text, key)
                self.assertNotIn("سلام", text)
                self.assertNotIn("\U0001F1EE\U0001F1F7", text)
        self.assertEqual(AUTO_DELETE_SECONDS, 300)


if __name__ == "__main__":
    unittest.main(verbosity=2)
