"""Free AI image upscaling through public Hugging Face Spaces, with a fallback chain."""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from app import jobstate

logger = logging.getLogger(__name__)


class AIUnavailable(RuntimeError):
    pass


# Ordered by benchmarked quality and speed. Free public Spaces; no paid APIs.
PROVIDERS = [
    {
        "name": "Nick088/Real-ESRGAN_Pytorch",
        "host": "https://nick088-real-esrgan-pytorch.hf.space",
        "api": "predict",
        "args": lambda scale: [scale],
        "timeout": 65,
        "gpu": True,
    },
    {
        "name": "Phips/Upscaler",
        "host": "https://phips-upscaler.hf.space",
        "api": "upscale_image",
        "args": lambda scale: ["4xBHI_dat2_real" if scale == 4 else "2xNomosUni_esrgan_multijpg"],
        "timeout": 60,
        "gpu": True,
    },
    {
        "name": "bookbot/Image-Upscaling-Playground",
        "host": "https://bookbot-image-upscaling-playground.hf.space",
        "api": "upscale",
        "args": lambda scale: ["modelx4" if scale == 4 else "modelx2"],
        "timeout": 45,
    },
    {
        "name": "anthienlong/Face-Real-ESRGAN",
        "host": "https://anthienlong-face-real-esrgan.hf.space",
        "api": "predict",
        "args": lambda scale: [f"{scale}x"],
        "timeout": 60,
    },
]

_gpu_cooldown_until = 0.0


def _is_quota_error(exc) -> bool:
    text = str(exc).lower()
    return "quota" in text or "zerogpu runs limit" in text


TOTAL_TIMEOUT = 210
MAX_RESULT_BYTES = 45 * 1024 * 1024


def choose_scale(width: int, height: int) -> int:
    return 4 if max(width, height) <= 640 else 2


def _find_file(x):
    if isinstance(x, dict):
        if isinstance(x.get("url"), str) or (isinstance(x.get("path"), str) and x.get("path")):
            return x
        for v in x.values():
            f = _find_file(v)
            if f:
                return f
    elif isinstance(x, list):
        # Upscaler galleries can return [before, after]; each provider here returns
        # the enhanced image as the first file, so take the first usable file.
        for v in x:
            f = _find_file(v)
            if f:
                return f
    return None


def _run_provider(provider: dict, image: Path, scale: int, dest: Path, deadline: float, auth: bool) -> Path:
    host = provider["host"]
    headers = {"User-Agent": "Mozilla/5.0"}
    token = os.getenv("HF_TOKEN", "").strip()
    if auth and token:
        headers["Authorization"] = "Bearer " + token
    end = min(deadline, time.monotonic() + provider["timeout"])

    def remaining(cap=30):
        job = jobstate.job_for_path(dest.parent)
        if job is not None:
            if job.aborted:
                raise jobstate.DownloadAborted("cover job aborted")
            job.touch()
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError("AI provider timed out")
        return max(1, min(cap, left))

    def request(url, data=None, extra=None, cap=30):
        req = urllib.request.Request(url, data=data, headers={**headers, **(extra or {})})
        return urllib.request.urlopen(req, timeout=remaining(cap))

    with request(host + "/config") as r:
        cfg = json.load(r)
    prefix = cfg.get("api_prefix")
    if prefix is None:
        try:
            major = int(str(cfg.get("version", "4")).split(".")[0])
        except ValueError:
            major = 4
        prefix = "/gradio_api" if major >= 5 else ""
    prefix = "/" + str(prefix).strip("/") if str(prefix).strip("/") else ""
    fn = next((i for i, d in enumerate(cfg.get("dependencies", [])) if d.get("api_name") == provider["api"]), None)
    if fn is None:
        raise RuntimeError("AI endpoint not found")

    data = image.read_bytes()
    boundary = uuid.uuid4().hex
    crlf = chr(13) + chr(10)
    q = chr(34)
    head = (f"--{boundary}{crlf}Content-Disposition: form-data; name={q}files{q}; filename={q}input.jpg{q}{crlf}"
            f"Content-Type: image/jpeg{crlf}{crlf}").encode()
    body = head + data + f"{crlf}--{boundary}--{crlf}".encode()
    with request(host + prefix + "/upload", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}) as r:
        uploaded = json.load(r)[0]
    del body, data

    session = uuid.uuid4().hex[:11]
    file_obj = {"path": uploaded, "orig_name": "input.jpg", "meta": {"_type": "gradio.FileData"}}
    payload = json.dumps({"data": [file_obj] + provider["args"](scale), "fn_index": fn, "session_hash": session}).encode()
    with request(host + prefix + "/queue/join", payload, {"Content-Type": "application/json"}) as r:
        r.read()

    output = None
    completed = False
    with request(host + prefix + "/queue/data?session_hash=" + session, cap=provider["timeout"]) as r:
        for raw in r:
            remaining()
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:])
            except ValueError:
                continue
            msg = ev.get("msg")
            if msg == "process_completed":
                if not ev.get("success"):
                    out = ev.get("output") or {}
                    err = out.get("error") if isinstance(out, dict) else out
                    raise RuntimeError(str(err or "AI processing failed")[:250])
                output = (ev.get("output") or {}).get("data")
                completed = True
                break
            if msg in ("unexpected_error", "close_stream"):
                raise RuntimeError("AI stream ended")
    if not completed:
        raise RuntimeError("AI stream ended without a result")

    f = _find_file(output)
    if not f:
        raise RuntimeError("AI returned no image")
    url = f.get("url") or (host + prefix + "/file=" + urllib.parse.quote(f["path"], safe="/"))
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != urllib.parse.urlsplit(host).hostname:
        raise RuntimeError("AI returned an unexpected download host")
    total = 0
    with request(url, cap=45) as r, dest.open("wb") as out:
        while True:
            chunk = r.read(128 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RESULT_BYTES:
                raise RuntimeError("AI result is too large")
            out.write(chunk)
    return dest


def upscale(src: Path, output_dir: Path) -> tuple:
    """Return (path, width, height, provider name). Never substitutes a non-AI resize."""
    from PIL import Image, ImageOps, ImageFilter

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as original:
        im = ImageOps.exif_transpose(original)
        orig_w, orig_h = im.size
        scale = choose_scale(orig_w, orig_h)
        rgb = im.convert("RGB")
    # Bound memory on the free 512 MB server for unusually large source images.
    max_out_pixels = 16_000_000
    if orig_w * orig_h * scale * scale > max_out_pixels:
        ratio = (max_out_pixels / float(orig_w * orig_h * scale * scale)) ** 0.5
        new = (max(1, int(orig_w * ratio)), max(1, int(orig_h * ratio)))
        rgb = rgb.resize(new, Image.Resampling.LANCZOS)
    prep = output_dir / "ai_input.jpg"
    rgb.save(prep, "JPEG", quality=96, subsampling=0)
    in_w, in_h = rgb.size
    rgb.close()

    global _gpu_cooldown_until
    started = time.monotonic()
    deadline = started + TOTAL_TIMEOUT
    errors = []
    has_token = bool(os.getenv("HF_TOKEN", "").strip())
    raw = output_dir / "ai_result.img"
    for provider in PROVIDERS:
        if time.monotonic() >= deadline - 3:
            break
        if provider.get("gpu") and time.monotonic() < _gpu_cooldown_until:
            errors.append(f"{provider['name']}: GPU quota cooldown")
            continue
        t0 = time.monotonic()
        attempts = [True, False] if has_token else [False]
        for auth in attempts:
            try:
                _run_provider(provider, prep, scale, raw, deadline, auth)
                with Image.open(raw) as result:
                    rw, rh = result.size
                    if rw * rh > 40_000_000:
                        raise RuntimeError("AI result dimensions are too large")
                    if rw < in_w * 1.8 or rh < in_h * 1.8:
                        raise RuntimeError(f"AI result is not upscaled: {rw}x{rh}")
                    if abs((rw / rh) / (in_w / in_h) - 1) > 0.05:
                        raise RuntimeError("AI result changed the aspect ratio")
                    target = (orig_w * scale, orig_h * scale)
                    if target[0] * target[1] > max_out_pixels:
                        target = (in_w * scale, in_h * scale)
                    out_im = result.convert("RGB")
                try:
                    if out_im.size != target:
                        resized = out_im.resize(target, Image.Resampling.LANCZOS)
                        out_im.close()
                        out_im = resized
                    final = output_dir / "cover_ai.jpg"
                    sharp = out_im.filter(ImageFilter.UnsharpMask(radius=1.2, percent=45, threshold=3))
                    try:
                        sharp.save(final, "JPEG", quality=94, subsampling=0, optimize=False)
                        size = sharp.size
                    finally:
                        sharp.close()
                finally:
                    out_im.close()
                if final.stat().st_size > 49 * 1024 * 1024:
                    raise RuntimeError("AI result exceeds Telegram limit")
                logger.info("Cover AI enhanced by %s: %dx%d -> %dx%d in %.1fs (total %.1fs)",
                            provider["name"], orig_w, orig_h, size[0], size[1],
                            time.monotonic() - t0, time.monotonic() - started)
                prep.unlink(missing_ok=True)
                raw.unlink(missing_ok=True)
                return final, size[0], size[1], provider["name"]
            except jobstate.DownloadAborted:
                raise
            except urllib.error.HTTPError as exc:
                errors.append(f"{provider['name']}: HTTP {exc.code}")
                logger.warning("Cover AI provider %s failed: HTTP %s", provider["name"], exc.code)
                if auth and exc.code in (401, 403):
                    continue
                break
            except Exception as exc:
                errors.append(f"{provider['name']}: {type(exc).__name__}")
                logger.warning("Cover AI provider %s failed after %.1fs: %s: %s",
                               provider["name"], time.monotonic() - t0, type(exc).__name__, str(exc)[:200])
                if provider.get("gpu") and _is_quota_error(exc):
                    _gpu_cooldown_until = time.monotonic() + 120
                break
            finally:
                raw.unlink(missing_ok=True)
    prep.unlink(missing_ok=True)
    raise AIUnavailable("All free AI upscaling services failed: " + "; ".join(errors))
