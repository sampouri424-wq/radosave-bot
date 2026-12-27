import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import unittest
from unittest.mock import patch

from app import spotify
from app.downloader import is_spotify_url, normalize_spotify_url, SpotifyUnsupportedError
from app.handlers import extract_url, _normalize_cache_url, is_audio_only_url
from app.i18n import t
from app.keyboards import PLATFORM_ORDER, platform_keyboard

TRACK = "4cOdK2wGLETKBW3PvgPWqT"
CANON = f"https://open.spotify.com/track/{TRACK}"
SPOTIFY_EMOJI_ID = "5872751350688785368"


class SpotifyUrlTests(unittest.TestCase):
    def test_detects_spotify_links(self):
        for url in (
            CANON,
            f"https://open.spotify.com/intl-fa/track/{TRACK}?si=abc",
            f"https://open.spotify.com/embed/track/{TRACK}",
            f"spotify:track:{TRACK}",
            "https://spotify.link/AbCdEf123",
            "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        ):
            self.assertTrue(is_spotify_url(url), url)
        for url in ("https://soundcloud.com/a/b", "https://youtu.be/dQw4w9WgXcQ", "https://example.com/spotify"):
            self.assertFalse(is_spotify_url(url), url)

    def test_normalizes_track_links(self):
        for url in (
            CANON + "?si=7d8f9a&utm_source=copy-link",
            f"https://open.spotify.com/intl-fa/track/{TRACK}",
            f"https://open.spotify.com/intl-de/track/{TRACK}?si=x",
            f"spotify:track:{TRACK}",
            f"https://open.spotify.com/embed/track/{TRACK}",
        ):
            self.assertEqual(normalize_spotify_url(url), CANON, url)

    def test_short_link_redirect_is_resolved(self):
        with patch.object(spotify, "resolve_spotify_short_url", return_value=f"https://open.spotify.com/intl-fa/track/{TRACK}?si=zz") as r:
            self.assertEqual(normalize_spotify_url("https://spotify.link/AbCdEf123"), CANON)
            r.assert_called_once()

    def test_extract_spotify_uri_from_message(self):
        self.assertEqual(extract_url(f"گوش کن spotify:track:{TRACK}"), f"spotify:track:{TRACK}")
        self.assertEqual(extract_url("ببین https://youtu.be/dQw4w9WgXcQ"), "https://youtu.be/dQw4w9WgXcQ")

    def test_cache_key_dedupes_tracking_params(self):
        a = _normalize_cache_url(CANON + "?si=111")
        b = _normalize_cache_url(f"https://open.spotify.com/intl-fa/track/{TRACK}?si=222")
        c = _normalize_cache_url(f"spotify:track:{TRACK}")
        self.assertEqual(a, CANON)
        self.assertEqual(a, b)
        self.assertEqual(a, c)

    def test_audio_only(self):
        self.assertTrue(is_audio_only_url(CANON))
        self.assertTrue(is_audio_only_url("https://soundcloud.com/artist/track"))


class SpotifyUnsupportedTests(unittest.TestCase):
    def test_non_track_links_raise(self):
        cases = {
            "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M": "playlist",
            f"https://open.spotify.com/intl-fa/album/{TRACK}": "album",
            f"https://open.spotify.com/artist/{TRACK}": "artist",
            f"https://open.spotify.com/episode/{TRACK}": "episode",
            f"https://open.spotify.com/show/{TRACK}": "show",
            f"spotify:playlist:{TRACK}": "playlist",
        }
        for url, kind in cases.items():
            with self.assertRaises(SpotifyUnsupportedError, msg=url) as ctx:
                normalize_spotify_url(url)
            self.assertEqual(ctx.exception.kind, kind)

    def test_short_link_to_playlist_rejected(self):
        with patch.object(spotify, "resolve_spotify_short_url", return_value="https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"):
            with self.assertRaises(SpotifyUnsupportedError):
                spotify.prepare_spotify_url("https://spotify.link/Playlist1")

    def test_polite_messages(self):
        self.assertEqual(
            t("fa", "err_spotify_unsupported"),
            "🎧 در حال حاضر فقط دانلود تک‌آهنگ‌های اسپاتیفای پشتیبانی می‌شه؛ لطفاً لینک مستقیم خودِ آهنگ (track) رو بفرست.",
        )
        self.assertEqual(
            t("en", "err_spotify_unsupported"),
            "🎧 Currently only single Spotify tracks are supported. Please send a direct track link.",
        )


EMBED_HTML = """<html><script id="__NEXT_DATA__" type="application/json">%s</script></html>""" % json.dumps({
    "props": {"pageProps": {"state": {"data": {"entity": {
        "type": "track",
        "name": "Never Gonna Give You Up",
        "title": "Never Gonna Give You Up",
        "artists": [{"name": "Rick Astley", "uri": "spotify:artist:0gxyHStUsqpMadRV0Di1Qt"}],
        "duration": 213560,
        "visualIdentity": {"image": [
            {"url": "https://image.example/300.jpg", "maxHeight": 300, "maxWidth": 300},
            {"url": "https://image.example/64.jpg", "maxHeight": 64, "maxWidth": 64},
            {"url": "https://image.example/640.jpg", "maxHeight": 640, "maxWidth": 640},
        ]},
    }}}}}
})


class SpotifyMetadataTests(unittest.TestCase):
    def test_embed_parsing(self):
        meta = spotify.parse_spotify_embed(EMBED_HTML, TRACK)
        self.assertIsNotNone(meta)
        self.assertEqual(meta.title, "Never Gonna Give You Up")
        self.assertEqual(meta.artist, "Rick Astley")
        self.assertEqual(meta.cover_url, "https://image.example/640.jpg")
        self.assertEqual(meta.duration, 214)

    def test_oembed_parsing(self):
        payload = json.dumps({"title": "Never Gonna Give You Up", "thumbnail_url": "https://image.example/300.jpg"})
        self.assertEqual(
            spotify.parse_spotify_oembed(payload),
            {"title": "Never Gonna Give You Up", "cover_url": "https://image.example/300.jpg"},
        )

    def test_og_parsing(self):
        page = (
            '<meta property="og:title" content="Never Gonna Give You Up"/>'
            '<meta property="og:description" content="Rick Astley · Whenever You Need Somebody · Song · 1987"/>'
            '<meta property="og:image" content="https://i.scdn.co/image/abc"/>'
        )
        og = spotify.parse_spotify_og(page)
        self.assertEqual(og["title"], "Never Gonna Give You Up")
        self.assertEqual(og["artist"], "Rick Astley")
        self.assertEqual(og["cover_url"], "https://i.scdn.co/image/abc")

    def test_fetch_falls_back_to_og_when_embed_fails(self):
        def fake_get(url, ua=spotify._UA, timeout=15):
            if "/embed/" in url:
                raise OSError("embed down")
            if "/oembed" in url:
                return json.dumps({"title": "Never Gonna Give You Up", "thumbnail_url": "https://image.example/300.jpg"}).encode()
            return (
                '<meta property="og:title" content="Never Gonna Give You Up"/>'
                '<meta property="og:description" content="Rick Astley · Album · Song · 1987"/>'
                '<meta property="og:image" content="https://i.scdn.co/image/abc"/>'
            ).encode()

        with patch.object(spotify, "_get", side_effect=fake_get):
            meta = spotify.fetch_spotify_metadata(TRACK)
        self.assertEqual((meta.title, meta.artist), ("Never Gonna Give You Up", "Rick Astley"))
        self.assertEqual(meta.cover_url, "https://image.example/300.jpg")


def _renderer(vid, title, channel, length):
    r = {"videoId": vid, "title": {"runs": [{"text": title}]}, "ownerText": {"runs": [{"text": channel}]}}
    if length:
        r["lengthText"] = {"simpleText": length}
    return r


SEARCH_DATA = {"contents": {"items": [
    {"videoRenderer": _renderer("aaaaaaaaaaa", "Rick Astley - Never Gonna Give You Up (Lyrics)", "Lyrics Channel", "3:40")},
    {"videoRenderer": _renderer("bbbbbbbbbbb", "Never Gonna Give You Up (Karaoke)", "Karaoke", "3:33")},
    {"videoRenderer": _renderer("ccccccccccc", "Never Gonna Give You Up 10 hours", "Loops", "10:00:01")},
    {"videoRenderer": _renderer("shortshort1", "Never Gonna Give You Up live stream", "Someone", None)},
    {"videoRenderer": _renderer("dQw4w9WgXcQ", "Rick Astley - Never Gonna Give You Up (Official Video)", "Rick Astley", "3:34")},
    {"videoRenderer": _renderer("eeeeeeeeeee", "Never Gonna Give You Up", "Rick Astley - Topic", "3:33")},
]}}
SEARCH_HTML = '<script nonce="x">var ytInitialData = ' + json.dumps(SEARCH_DATA) + ';</script><script>var x=1;</script>'


class YoutubeSearchTests(unittest.TestCase):
    def test_parse_results(self):
        results = spotify.parse_youtube_search(SEARCH_HTML)
        self.assertEqual(len(results), 6)
        self.assertEqual(results[4]["id"], "dQw4w9WgXcQ")
        self.assertEqual(results[4]["duration"], 214)
        self.assertEqual(results[2]["duration"], 36001)
        self.assertIsNone(results[3]["duration"])

    def test_picks_official_match_and_skips_loops_and_karaoke(self):
        results = spotify.parse_youtube_search(SEARCH_HTML)
        picked = spotify.pick_best_youtube(results, "Never Gonna Give You Up", "Rick Astley", 214)
        self.assertIn(picked, {"dQw4w9WgXcQ", "eeeeeeeeeee"})

    def test_no_initial_data(self):
        self.assertEqual(spotify.parse_youtube_search("<html></html>"), [])


class SpotifyKeyboardTests(unittest.TestCase):
    def _buttons(self, lang):
        kb = platform_keyboard(lang)
        return [b for row in kb.inline_keyboard for b in row]

    def test_spotify_button_fa_en(self):
        self.assertIn("spotify", PLATFORM_ORDER)
        self.assertEqual(len(PLATFORM_ORDER), 10)
        for lang, label in (("fa", "اسپاتیفای"), ("en", "Spotify")):
            buttons = self._buttons(lang)
            match = [b for b in buttons if b.callback_data == "plat:spotify"]
            self.assertEqual(len(match), 1, lang)
            self.assertEqual(match[0].text, label)
            self.assertEqual(match[0].icon_custom_emoji_id, SPOTIFY_EMOJI_ID)
            platforms = [b for b in buttons if (b.callback_data or "").startswith("plat:")]
            self.assertEqual(len(platforms), 10)

    def test_rows_are_pairs(self):
        rows = platform_keyboard("fa").inline_keyboard
        self.assertEqual([b.callback_data for b in rows[3]], ["plat:spotify", "plat:facebook"])


PARANOIA = "https://open.spotify.com/track/5FaDR2VkVrZDH56mN4KQgT"


class BusyMessagePlatformTests(unittest.TestCase):
    CASES = {
        PARANOIA: ("اسپاتیفای", "Spotify"),
        "spotify:track:5FaDR2VkVrZDH56mN4KQgT": ("اسپاتیفای", "Spotify"),
        "https://spotify.link/abc": ("اسپاتیفای", "Spotify"),
        "https://youtu.be/A7tjY_9a1Jc": ("یوتیوب", "YouTube"),
        "https://www.youtube.com/watch?v=A7tjY_9a1Jc": ("یوتیوب", "YouTube"),
        "https://www.instagram.com/reel/abc/": ("اینستاگرام", "Instagram"),
        "https://x.com/a/status/1": ("ایکس (توییتر)", "X (Twitter)"),
        "https://twitter.com/a/status/1": ("ایکس (توییتر)", "X (Twitter)"),
        "https://soundcloud.com/a/b": ("ساندکلود", "SoundCloud"),
        "https://vt.tiktok.com/abc/": ("تیک‌تاک", "TikTok"),
        "https://www.threads.net/@a/post/abc": ("تردز", "Threads"),
    }

    def test_platform_name_is_dynamic(self):
        from app.i18n import busy_message
        for url, (fa, en) in self.CASES.items():
            self.assertEqual(busy_message("fa", url),
                             f"⏳ الان سرور دانلود {fa} کمی شلوغه؛ لطفاً ۲ تا ۳ دقیقه دیگه دوباره امتحان کن.", url)
            self.assertEqual(busy_message("en", url),
                             f"⏳ The {en} download server is a bit busy right now. Please try again in 2–3 minutes.", url)

    def test_spotify_never_says_youtube(self):
        from app.i18n import busy_message
        for lang in ("fa", "en"):
            msg = busy_message(lang, PARANOIA)
            self.assertNotIn("یوتیوب", msg)
            self.assertNotIn("YouTube", msg)
            self.assertNotIn("{platform}", msg)

    def test_unknown_platform_is_generic(self):
        from app.i18n import busy_message
        self.assertEqual(busy_message("fa", "https://example.com/x"), "⏳ الان سرور دانلود کمی شلوغه؛ لطفاً ۲ تا ۳ دقیقه دیگه دوباره امتحان کن.")
        self.assertEqual(busy_message("en", ""), "⏳ The download server is a bit busy right now. Please try again in 2–3 minutes.")

    def test_standing_rules(self):
        from app.i18n import busy_message
        for url in list(self.CASES) + [""]:
            for lang in ("fa", "en"):
                msg = busy_message(lang, url)
                self.assertNotIn("سلام", msg)
                self.assertNotIn("\U0001F1EE\U0001F1F7", msg)

    def test_handler_shows_spotify_busy_message(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from app import handlers
        from app.downloader import CobaltRateLimitError
        from app.i18n import busy_message

        shown = []

        async def fake_edit(query, text, *a, **k):
            shown.append(text)

        query = MagicMock()
        query.message.chat_id = 1
        query.message.delete = AsyncMock()
        query.message.edit_text = AsyncMock()
        context = MagicMock()
        context.bot.send_chat_action = AsyncMock()

        def boom(*a, **k):
            raise CobaltRateLimitError("429")

        with patch.object(handlers, "safe_edit_message_text", side_effect=fake_edit), \
                patch.object(handlers, "download_audio", side_effect=boom), \
                patch.object(handlers, "file_id_cache_get", return_value=None):
            try:
                asyncio.run(handlers._process_download(query, context, PARANOIA, "audio", "audio", "fa"))
            except Exception:
                pass
        self.assertTrue(any(busy_message("fa", PARANOIA) == s for s in shown), shown)
        self.assertFalse(any("یوتیوب" in s for s in shown), shown)


class SpotifyFallbackTests(unittest.TestCase):
    def _meta(self):
        return spotify.SpotifyTrack("5FaDR2VkVrZDH56mN4KQgT", "Paranoia",
                                    "Arman Miladi, Hoomaan, Koorosh, Arown", "", 220)

    def _run(self, candidates, cobalt, soundcloud):
        import tempfile
        from pathlib import Path
        d = Path(tempfile.mkdtemp())
        with patch.object(spotify, "find_youtube_candidates_for_track", return_value=candidates), \
                patch.object(spotify, "_fetch_youtube_candidate_audio", side_effect=cobalt) as yt, \
                patch.object(spotify, "fetch_soundcloud_for_track", side_effect=soundcloud) as sc, \
                patch.object(spotify, "_duration_plausible", return_value=True):
            try:
                res = spotify.fetch_spotify_source_audio(self._meta(), d)
                err = None
            except Exception as exc:
                res, err = None, exc
        return res, err, yt, sc

    def test_empty_file_moves_to_next_candidate_once(self):
        from pathlib import Path
        calls = []

        def cobalt(vid, d):
            calls.append(vid)
            if vid == "A7tjY_9a1Jc":
                raise RuntimeError("cobalt bridge failed: api.cobalt.liubquanti.click: bridge returned an empty file")
            return Path("/tmp/second.mp3")

        res, err, yt, sc = self._run(["A7tjY_9a1Jc", "SECOND", "THIRD"], cobalt, lambda m, d: None)
        self.assertIsNone(err)
        self.assertEqual(str(res), "/tmp/second.mp3")
        self.assertEqual(calls, ["A7tjY_9a1Jc", "SECOND"])  # never retries the same broken video, max 2 candidates
        sc.assert_not_called()

    def test_falls_back_to_soundcloud_when_candidates_empty(self):
        from pathlib import Path

        def cobalt(vid, d):
            raise RuntimeError("bridge returned an empty file")

        res, err, yt, sc = self._run(["A7tjY_9a1Jc", "SECOND"], cobalt, lambda m, d: Path("/tmp/sc.mp3"))
        self.assertIsNone(err)
        self.assertEqual(str(res), "/tmp/sc.mp3")
        self.assertEqual(yt.call_count, 2)

    def test_429_skips_remaining_youtube_and_uses_soundcloud(self):
        import urllib.error
        from pathlib import Path

        def cobalt(vid, d):
            raise urllib.error.HTTPError("https://api.cobalt.liubquanti.click/", 429, "Too Many Requests", {}, None)

        res, err, yt, sc = self._run(["A7tjY_9a1Jc", "SECOND"], cobalt, lambda m, d: Path("/tmp/sc.mp3"))
        self.assertIsNone(err)
        self.assertEqual(str(res), "/tmp/sc.mp3")
        self.assertEqual(yt.call_count, 1)

    def test_429_and_no_soundcloud_raises_rate_limit(self):
        from app.downloader import CobaltRateLimitError

        def cobalt(vid, d):
            raise RuntimeError("cobalt bridge failed: HTTP Error 429: Too Many Requests")

        res, err, yt, sc = self._run(["A7tjY_9a1Jc"], cobalt, lambda m, d: None)
        self.assertIsInstance(err, CobaltRateLimitError)

    def test_no_youtube_candidates_uses_soundcloud(self):
        from pathlib import Path
        res, err, yt, sc = self._run([], lambda v, d: None, lambda m, d: Path("/tmp/sc.mp3"))
        self.assertIsNone(err)
        self.assertEqual(str(res), "/tmp/sc.mp3")
        yt.assert_not_called()

    def test_soundcloud_matching_filters_previews_and_other_songs(self):
        results = [
            {"id": "1", "title": "Paranoia (feat. Koorosh, Arown, Hoomaan)", "channel": "Arman Miladi", "duration": 219,
             "url": "https://soundcloud.com/arman-miladi/paranoia"},
            {"id": "2", "title": "Freakam (feat. Koorosh, Hoomaan, Arown)", "channel": "Arman Miladi", "duration": 154,
             "url": "https://soundcloud.com/arman-miladi/freakam"},
            {"id": "3", "title": "Paranoia - Koorosh, Arown, Hoomaan (khashah Remix)", "channel": "Khashah", "duration": 98,
             "url": "https://soundcloud.com/khashah/x"},
            {"id": "4", "title": "Paranoia preview", "channel": "Someone", "duration": 30,
             "url": "https://soundcloud.com/someone/p"},
        ]
        m = self._meta()
        picked = spotify.pick_soundcloud_matches(results, m.title, m.artist, m.duration)
        self.assertEqual([p["id"] for p in picked], ["1"])

    def test_youtube_second_candidate_must_be_same_song(self):
        results = [
            {"id": "A7tjY_9a1Jc", "title": "Arman Miladi - Paranoia ft. Koorosh | OFFICIAL MUSIC VIDEO", "channel": "Koorosh", "duration": 277},
            {"id": "other", "title": "Arman Miladi - 24/7 ft. Arta x Arown | OFFICIAL VISUALIZER", "channel": "Koorosh", "duration": 180},
            {"id": "mwon", "title": "Koorosh, Arman Miladi - Paranoia (Mwon Version)", "channel": "Mahdi", "duration": 195},
            {"id": "alt", "title": "Arman Miladi - Paranoia (Official Audio)", "channel": "Arman Miladi - Topic", "duration": 220},
        ]
        m = self._meta()
        self.assertEqual(spotify.rank_youtube_candidates(results, m.title, m.artist, m.duration), ["alt", "A7tjY_9a1Jc"])

    def test_cobalt_fetch_accepts_single_round(self):
        import inspect
        from app import downloader
        self.assertIn("rounds", inspect.signature(downloader._cobalt_fetch).parameters)


if __name__ == "__main__":
    unittest.main()
