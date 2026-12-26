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
        self.assertEqual(len(PLATFORM_ORDER), 7)
        for lang, label in (("fa", "اسپاتیفای"), ("en", "Spotify")):
            buttons = self._buttons(lang)
            match = [b for b in buttons if b.callback_data == "plat:spotify"]
            self.assertEqual(len(match), 1, lang)
            self.assertEqual(match[0].text, label)
            self.assertEqual(match[0].icon_custom_emoji_id, SPOTIFY_EMOJI_ID)
            platforms = [b for b in buttons if (b.callback_data or "").startswith("plat:")]
            self.assertEqual(len(platforms), 7)

    def test_rows_are_pairs(self):
        rows = platform_keyboard("fa").inline_keyboard
        self.assertEqual([b.callback_data for b in rows[3]], ["plat:spotify"])


if __name__ == "__main__":
    unittest.main()
