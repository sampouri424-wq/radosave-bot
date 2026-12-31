import asyncio
import os, sys, time, tempfile, threading, subprocess
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import selfheal as H

def check(c, m):
    if not c:
        raise AssertionError(m)
    print("ok:", m)

H.STAGE_TIMEOUTS["downloading"] = 1.0
H.STAGE_TIMEOUTS["burn"] = 1.0
H.RETRY_TEXT_SEEN = []

# ---- simulated hung download: first attempt hangs, fallback succeeds
d = Path(tempfile.mkdtemp(prefix="tgdl_heal_"))
job = H.register_job(d)
job.stage = "downloading"
notices = []
job.notifier = lambda: notices.append(H.RETRY_TEXT)
calls = []

def hung():
    calls.append("hung")
    # simulate a hung child process
    proc = subprocess.Popen(["sleep", "60"])
    proc.wait()
    return "never"

def fallback():
    calls.append("fallback")
    return "ok"

# register proc tracking manually via current context
def hung_tracked():
    calls.append("hung")
    proc = subprocess.Popen(["sleep", "60"])
    job.procs.add(proc)
    proc.wait()
    return "never"

t0 = time.monotonic()
res = H.run_attempts(job, [(hung_tracked, {"name": "normal"}), (fallback, {"name": "alternate extractor"})],
                     stage="downloading", poll=0.2, grace=2)
check(res == "ok", "hung download retried with fallback and succeeded")
check(calls == ["hung", "fallback"], "fallback ran after the hung attempt")
check(job.retries == 1, "one auto-retry counted")
check(time.monotonic() - t0 < 15, "hung attempt interrupted quickly")

# ---- hung ffmpeg-like burn: subprocess produces no progress, killed, retried ultrafast
d2 = Path(tempfile.mkdtemp(prefix="tgdl_heal_"))
job2 = H.register_job(d2)
modes = []
def burn(mode):
    def run():
        modes.append(mode.get("name"))
        if mode.get("name") == "normal":
            p = subprocess.Popen(["sleep", "60"])
            job2.procs.add(p)
            p.wait()
        return mode.get("name")
    return run
job2.stage = "burn"
res2 = H.run_attempts(job2, [(burn({"name": "normal"}), {}), (burn({"name": "ultrafast", "preset": "ultrafast"}), {"name": "ultrafast", "preset": "ultrafast"})],
                      stage="burn", poll=0.2, grace=2)
check(res2 == "ultrafast", "hung burn retried with ultrafast preset")

# ---- retries capped at 2
d3 = Path(tempfile.mkdtemp(prefix="tgdl_heal_"))
job3 = H.register_job(d3)
n = {"c": 0}
def always_fail():
    n["c"] += 1
    raise TimeoutError("timed out")
try:
    H.run_attempts(job3, [(always_fail, {})] * 5, stage="downloading", poll=0.1)
    check(False, "should fail")
except TimeoutError:
    check(n["c"] == 3, "at most 2 auto-retries (3 attempts total)")

# ---- non-retryable errors are not retried
d4 = Path(tempfile.mkdtemp(prefix="tgdl_heal_"))
job4 = H.register_job(d4)
n4 = {"c": 0}
class DrmProtectedError(Exception):
    pass
def drm():
    n4["c"] += 1
    raise DrmProtectedError("drm protected")
try:
    H.run_attempts(job4, [(drm, {}), (fallback, {})], stage="downloading")
except DrmProtectedError:
    pass
check(n4["c"] == 1 and job4.retries == 0, "DRM error is not retried")

# ---- classification
check(H.classify(TimeoutError("The read operation timed out")) == "retry_network", "timeout classified")
check(H.classify(RuntimeError("HTTP Error 429: Too Many Requests")) == "rate_limited", "429 classified")
check(H.classify(RuntimeError("HTTP Error 403: Forbidden")) == "alternate_source", "403 classified")
check(H.classify(RuntimeError("Bad Request: message is not modified")) == "ignore", "not modified ignored")
check(H.classify(RuntimeError("Bad Request: query is too old")) == "ignore", "expired callback ignored")
check(H.classify(RuntimeError("Bad Request: message is too long")) == "truncate", "too long truncated")
check(H.classify(RuntimeError("Request Entity Too Large: file too big")) == "file_too_big", "file too big")
check(H.classify(MemoryError()) == "lower_resolution", "OOM lowers resolution")

# ---- repeated exception -> one admin report per hour
sent = []
kind = "ValueError@test:boom"
for i in range(3):
    H.report_to_admin(kind, ValueError("boom"), tb="Traceback...\nValueError: boom", sender=lambda text: sent.append(text), use_groq=False) if False else None
sent.clear()
results = [H.report_to_admin(kind, ValueError("boom"), tb="Traceback\nValueError: boom", sender=sent.append) for _ in range(4)]
check(results[:2] == [False, False] and results[2] is True, "report sent when unknown exception repeats 3 times")
check(results[3] is False and len(sent) == 1, "same error type reported at most once per hour")
check("گزارش خودکار" in sent[0] and "سلام" not in sent[0].split() and "🇮🇷" not in sent[0], "report is Persian without سلام or IR flag")

sent2 = []
check(H.report_to_admin("FinalFail@x", RuntimeError("x"), tb="RuntimeError: x", final_failure=True, sender=sent2.append), "final failure reported")

# ---- ffmpeg rewrite
args = H._rewrite_ffmpeg(["ffmpeg", "-i", "a", "-vf", "ass=x", "-preset", "veryfast", "out.mp4"], {"preset": "ultrafast", "max_height": 720})
check("ultrafast" in args and args[args.index("-vf") + 1].startswith("scale=-2:'min(720,ih)'"), "burn fallback uses ultrafast and lower resolution")

# ---- health check returns status
st = H.health_check_once()
check("memory_mb" in st, "health check reports memory")
print("all selfheal tests passed")

# ---- loop lag: a healthy loop must not look wedged one interval later
async def _lag_probe():
    loop = asyncio.get_running_loop()
    H._loop_beat["pending"] = True
    H._loop_beat["scheduled"] = time.monotonic()
    loop.call_soon(H._loop_ping, loop)
    await asyncio.sleep(0.3)
    return H.health_check_once(time.monotonic() + 60)
st = asyncio.run(_lag_probe())
check("restart" not in st and st["loop_lag"] < 5, "healthy event loop is not reported as wedged after 60 s")
H._loop_beat["pending"] = True
H._loop_beat["scheduled"] = time.monotonic() - 60
check("restart" in H.health_check_once(), "callback that never ran is reported as wedged")
H._loop_beat["pending"] = False
print("all selfheal tests passed")
