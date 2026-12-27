import sys, tempfile, io
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import jobstate, downloader as dl, progress as P

def check(c, m):
    if not c: raise AssertionError(m)
    print("ok:", m)

tmp = Path(tempfile.mkdtemp(prefix="tgdl_job_"))
job = jobstate.start_job(tmp, 1, "u")
job.set_stage("downloading")
check(jobstate.job_for_path(tmp / "sub" / "a.mp4") is job, "job found by path from download dir")
job.last_progress -= 60
check(not jobstate.check_stalls() and not job.aborted, "progressing/short idle download not aborted")
job.touch(5)
job.last_progress -= jobstate.STALL_LIMITS["downloading"] + 1
check(jobstate.check_stalls() == [job] and job.aborted, "stalled download aborted")
check(jobstate.is_aborted_for_path(tmp / "x.mp4"), "abort visible to download loop")
try:
    P.ydl_progress_hook({"status": "downloading", "filename": str(tmp / "x.mp4"), "downloaded_bytes": 10})
    check(False, "yt-dlp hook raises on abort")
except jobstate.DownloadAborted:
    check(True, "yt-dlp hook raises on abort")
jobstate.end_job(job)
check(jobstate.job_for_path(tmp / "x.mp4") is None, "job removed at end")

# uploading stage gets a longer limit
tmp2 = Path(tempfile.mkdtemp(prefix="tgdl_job_"))
j2 = jobstate.start_job(tmp2)
j2.set_stage("uploading")
j2.last_progress -= 6 * 60
jobstate.check_stalls()
check(not j2.aborted, "upload idle 6 min not aborted")
jobstate.end_job(j2)

class _Resp(io.BytesIO):
    def __init__(self, data, headers):
        super().__init__(data); self.headers = headers
    def __enter__(self): return self
    def __exit__(self, *a): return False
class _Opener:
    def __init__(self, r): self.r = r
    def open(self, req, timeout=None): return self.r

def run(data, headers):
    with patch.object(dl.urllib.request, "build_opener", lambda *a, **k: _Opener(_Resp(data, headers))):
        return dl._download_bridge_file("https://example/tunnel", Path(tempfile.mkdtemp()) / "f.mp4")

MB = 1024 * 1024
try:
    run(b"\x00" * (5 * MB), {"Estimated-Content-Length": str(20 * MB)})
    check(False, "clearly truncated tunnel rejected")
except RuntimeError as e:
    check("truncated" in str(e), "clearly truncated tunnel rejected")
check(run(b"\x00" * (19 * MB), {"Estimated-Content-Length": str(20 * MB)}).stat().st_size == 19 * MB, "small difference from estimate accepted")
check(run(b"\x00" * (12 * MB), {"Estimated-Content-Length": str(20 * MB)}).stat().st_size == 12 * MB, "rough estimate (60% received) accepted")
check(run(b"\x00" * (2 * MB), {"Estimated-Content-Length": "-1"}).stat().st_size == 2 * MB, "unknown estimate accepted")
try:
    run(b"\x00" * (2 * MB), {"Content-Length": str(3 * MB)})
    check(False, "short exact Content-Length rejected")
except RuntimeError as e:
    check("truncated" in str(e), "short exact Content-Length rejected")

fa = P.render_progress("fa", 150*MB, 640*MB, 2*MB, 300, long_video=True)
en = P.render_progress("en", 150*MB, 640*MB, 2*MB, 300, long_video=True)
check("این ویدیو طولانیه و ممکنه چند دقیقه طول بکشه" in fa and "سلام" not in fa and "🇮🇷" not in fa, "FA long-video note")
check("This is a long video" in en, "EN long-video note")
check("طولانیه" not in P.render_progress("fa", 5*MB, 10*MB, MB, 5), "no note for small files")
print("ALL PASSED")
