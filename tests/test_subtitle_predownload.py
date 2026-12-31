import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import downloader as d
from app import subtitle_limits as limits
from app.config import ADMIN_CHAT_ID


class SubtitlePredownload(unittest.TestCase):
    def test_subtitle_download_keeps_original_quality(self):
        src = Path("app/handlers.py").read_text(encoding="utf-8")
        self.assertIn('download_video, url, tmp_dir, "best", req_user_id', src)

    def test_duration_recorded_from_lookup_metadata(self):
        d._YT_DURATION_HINT.vid = "abc12345678"
        try:
            d._heights_from_invidious({"lengthSeconds": "764", "adaptiveFormats": [
                {"type": "video/mp4", "qualityLabel": "480p", "resolution": "854x480"}]})
        finally:
            d._YT_DURATION_HINT.vid = None
        self.assertEqual(d.youtube_cached_duration("https://youtu.be/abc12345678"), 764.0)

    def test_ten_minute_limit(self):
        user = 555
        self.assertFalse(limits.too_long(user, 590))
        self.assertTrue(limits.too_long(user, 764))
        self.assertFalse(limits.too_long(ADMIN_CHAT_ID, 764))

    def test_refund(self):
        user = 556
        limits.note_started(user)
        before = limits.daily_count(user)
        limits.refund_started(user)
        self.assertEqual(limits.daily_count(user), before - 1)

    def test_handler_checks_before_download(self):
        src = Path("app/handlers.py").read_text(encoding="utf-8")
        i_check = src.index("Subtitle job rejected before download")
        i_dl = src.index('download_video, url, tmp_dir, "best", req_user_id')
        self.assertLess(i_check, i_dl)
        self.assertIn('mark_rejected", "too_long"', src)

    def test_monitor_rejected_is_not_unknown_failure(self):
        from app import monitor
        m = monitor.RequestMonitor.__new__(monitor.RequestMonitor)
        m.outcome = "unknown"
        m.failure_reported = False
        m.mark_rejected("too_long")
        self.assertEqual(m.outcome, "rejected")
        self.assertTrue(m.failure_reported)


if __name__ == "__main__":
    unittest.main()
