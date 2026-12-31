"""Always-on fitted backdrops for word-by-word karaoke subtitles."""
from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from statistics import median

logger = logging.getLogger("tg-downloader-bot.karaoke-background")
BS = chr(92)
POS = re.compile(re.escape(BS) + r"pos\(([-0-9.]+),([-0-9.]+)\)")


def is_karaoke(path) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("Style:"):
                    return line.rstrip("\r\n").rsplit(",", 1)[-1].strip() == "-1"
    except (OSError, UnicodeError):
        return False
    return False


def union(a, b):
    if a is None:
        return list(b)
    if b is None:
        return list(a)
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def overlap(a, b):
    return min(a[2], b[2]) - max(a[0], b[0]) > 0 and min(a[3], b[3]) - max(a[1], b[1]) > 0


def _clusters(indices, gap=2):
    out = []
    for i in indices:
        if out and i - out[-1][-1] <= gap:
            out[-1].append(i)
        else:
            out.append([i])
    return out


def _text_lines(img, dark=False):
    """Find horizontal lines of contrasting letters, including static text."""
    w, h = img.size
    data = img.tobytes()
    rows = []
    for y in range(h):
        row = data[y * w:(y + 1) * w]
        xs = []
        for x in range(3, w - 3):
            v = row[x]
            if dark:
                v = 255 - v
            if v < 145:
                continue
            left = row[x - 5:x] if x >= 5 else row[:x]
            right = row[x + 1:x + 6]
            if not left or not right:
                continue
            if dark:
                lv = 255 - max(left)
                rv = 255 - max(right)
            else:
                lv = min(left)
                rv = min(right)
            if v - lv >= 75 and v - rv >= 75:
                xs.append(x)
        rows.append(xs)

    active = [y for y, xs in enumerate(rows) if len(xs) >= 3]
    found = []
    for group in _clusters(active, gap=3):
        if len(group) < 4:
            continue
        # A tall group can contain textures; split only by actual gaps.
        y0, y1 = group[0], group[-1] + 1
        if y1 - y0 > max(32, w * 0.20):
            continue
        cols = [0] * w
        transitions = 0
        for y in group:
            prev = -10
            for x in rows[y]:
                cols[x] += 1
                if x > prev + 1:
                    transitions += 1
                prev = x
        xs = [x for x in range(w) if cols[x]]
        gap = max(6, int(w * 0.035))
        runs = _clusters(xs, gap=gap)
        for run in runs:
            x0, x1 = run[0], run[-1] + 1
            count = sum(cols[x0:x1])
            span = x1 - x0
            ys = [y for y in group if any(x0 <= x < x1 for x in rows[y])]
            if len(ys) < 4:
                continue
            top, bottom = ys[0], ys[-1] + 1
            height = bottom - top
            if span < max(14, w * 0.07) or span < height * 1.8:
                continue
            density = count / float(span * len(ys))
            if not 0.08 <= density <= 0.72:
                continue
            if count < max(18, w * 0.08):
                continue
            # Require several separate strokes.
            stroke_counts = []
            for y in ys:
                line = [x for x in rows[y] if x0 <= x < x1]
                stroke_counts.append(len(_clusters(line, gap=2)))
            if median(stroke_counts) < 3:
                continue
            found.append([x0, top, x1, bottom])
    return found


def _boxes(img):
    """Detect rectangular caption/lower-third boxes from paired horizontal edges."""
    w, h = img.size
    data = img.tobytes()
    edges = []
    min_len = max(24, int(w * 0.18))
    for y in range(1, h):
        a = data[(y - 1) * w:y * w]
        b = data[y * w:(y + 1) * w]
        for sign in (1, -1):
            start = None
            last = None
            hits = 0
            for x in range(w):
                d = (b[x] - a[x]) * sign
                if d >= 22:
                    if start is None:
                        start = x
                        hits = 0
                    last = x
                    hits += 1
                elif start is not None and x - last > 2:
                    if last - start + 1 >= min_len and hits >= (last - start + 1) * 0.80:
                        edges.append((y, start, last + 1, sign))
                    start = None
            if start is not None and last - start + 1 >= min_len and hits >= (last - start + 1) * 0.80:
                edges.append((y, start, last + 1, sign))

    found = []
    for i, (top, x0, x1, sign) in enumerate(edges):
        for bottom, u0, u1, sign2 in edges[i + 1:]:
            height = bottom - top
            if height > w * 0.45:
                break
            if sign2 == -sign and height >= max(10, w * 0.045):
                tol = max(10, w * 0.06)
                if abs(x0 - u0) <= tol and abs(x1 - u1) <= tol:
                    bx0, bx1 = min(x0, u0), max(x1, u1)
                    # The interior of an overlay box is relatively uniform around its edges.
                    samples = []
                    for y in (min(h - 1, top + 2), max(0, bottom - 3)):
                        samples.extend(data[y * w + x] for x in range(bx0 + 3, bx1 - 3, 3))
                    if not samples:
                        continue
                    m = median(samples)
                    uniform = sum(1 for v in samples if abs(v - m) <= 24) / len(samples)
                    if uniform >= 0.75:
                        found.append([bx0, top, bx1, bottom])
                        break
    return found


def frame_regions(img):
    """Return detected text and surrounding boxes in image pixels."""
    texts = _text_lines(img, False) + _text_lines(img, True)
    boxes = _boxes(img)
    return texts, boxes


def _expand_text_box(img, box):
    """Include the surrounding caption box when the text sits on a uniform panel."""
    w, h = img.size
    px = img.load()
    x0, y0, x1, y1 = box
    th = max(1, y1 - y0)
    # Estimate the panel colour from pixels immediately above and below the letters.
    samples = []
    for y in (y0 - 2, y0 - 1, y1, y1 + 1):
        if 0 <= y < h:
            samples.extend(px[x, y] for x in range(x0, x1, 2))
    if not samples:
        return list(box)
    m = median(samples)
    tol = 28
    if sum(abs(v - m) <= tol for v in samples) < len(samples) * 0.72:
        return list(box)

    def row_same(y):
        if not 0 <= y < h:
            return False
        vals = [px[x, y] for x in range(x0, x1, 2)]
        return bool(vals) and sum(abs(v - m) <= tol for v in vals) >= len(vals) * 0.80

    maxy = max(4, int(th * 0.9))
    top = y0
    while top > 0 and y0 - top < maxy and row_same(top - 1):
        top -= 1
    bottom = y1
    while bottom < h and bottom - y1 < maxy and row_same(bottom):
        bottom += 1

    # A real panel ends at a distinct boundary. If neither side ends, treat the
    # surrounding area as ordinary background and keep the text bounds.
    top_edge = top > 0 and y0 - top < maxy
    bottom_edge = bottom < h and bottom - y1 < maxy
    if not (top_edge or bottom_edge):
        return list(box)
    if not top_edge:
        top = y0
    if not bottom_edge:
        bottom = y1

    edge_rows = list(range(top, min(y0, h))) + list(range(min(y1, h), bottom))
    if not edge_rows:
        edge_rows = list(range(y0, y1))

    def col_same(x):
        vals = [px[x, y] for y in edge_rows]
        return bool(vals) and sum(abs(v - m) <= tol for v in vals) >= len(vals) * 0.75

    left, right = x0, x1
    while left > 0 and col_same(left - 1):
        left -= 1
    while right < w and col_same(right):
        right += 1
    return [left, top, right, bottom]


def _header(content):
    width = re.search(r"^PlayResX:\s*(\d+)", content, re.M)
    height = re.search(r"^PlayResY:\s*(\d+)", content, re.M)
    return (int(width.group(1)) if width else 0, int(height.group(1)) if height else 0)


def _groups(content):
    from app import subtitles as S, subtitle_fonts, subtitle_covers as C
    w, h = _header(content)
    style = next(l for l in content.splitlines() if l.startswith("Style:"))
    fields = style[len("Style:"):].strip().split(",")
    font_name = fields[1]
    font = float(fields[2])
    outline, shadow = float(fields[16]), float(fields[17])

    path = None
    for key in subtitle_fonts.FONTS:
        p, name, _ = subtitle_fonts.resolve(key, "karaoke")
        if name == font_name:
            path = p
            break

    groups = []
    token = S._font_context.set(path) if path is not None else None
    try:
        for line in content.splitlines():
            if not line.startswith("Dialogue:"):
                continue
            p = line.split(",", 9)
            if len(p) < 10 or (BS + "p1}") in p[9]:
                continue
            start, end = C.parse_time(p[1]), C.parse_time(p[2])
            if end <= start:
                continue
            text = p[9]
            m = POS.search(text)
            cx, cy = (float(m.group(1)), float(m.group(2))) if m else (w / 2, h * 0.74)
            scale = re.search(re.escape(BS) + r"fscx([0-9.]+)", text)
            ratio = float(scale.group(1)) / 100 if scale else 1.0
            plain = C.clean(text)
            if groups and abs(groups[-1]["end"] - start) < 0.005 and groups[-1]["plain"] == plain \
                    and groups[-1]["center"] == (cx, cy):
                groups[-1]["end"] = end
                continue
            lines = plain.split(BS + "N")
            tw = max(S._text_width_em(ln) for ln in lines) * font * ratio
            tw += 2 * (outline + shadow)
            th = font * (1.0 if len(lines) == 1 else 1.0 + 0.95 * (len(lines) - 1))
            th += 2 * (outline + shadow)
            px, py = font * 0.28, font * 0.16
            box = [max(0, cx - tw / 2 - px), max(0, cy - th / 2 - py),
                   min(w, cx + tw / 2 + px), min(h, cy + th / 2 + py)]
            groups.append({"start": start, "end": end, "plain": plain, "center": (cx, cy), "box": box})
    finally:
        if token is not None:
            S._font_context.reset(token)
    return groups, w, h, font


def scan(video_path, groups, w, h, duration, work_dir):
    """Scan around the karaoke text for captions, static text and existing boxes."""
    from PIL import Image
    from app import subtitles as S, subtitle_cancel
    if not groups:
        return []
    norm = [[g["box"][0] / w, g["box"][1] / h, g["box"][2] / w, g["box"][3] / h] for g in groups]
    margin = 0.025
    top_n = max(0.0, min(b[1] for b in norm) - margin)
    bottom_n = min(1.0, max(b[3] for b in norm) + margin)

    sw = 360 if h >= w else 480
    sh = max(2, int(round(sh_ratio(w, h) * sw / 2)) * 2)
    top = int(math.floor(top_n * sh / 2)) * 2
    bottom = min(sh, int(math.ceil(bottom_n * sh / 2)) * 2)
    ch = max(2, bottom - top)

    duration = float(duration or max(g["end"] for g in groups))
    count = min(160, max(3, int(math.ceil(duration * 2))))
    fps = count / duration if duration > 0 else 2.0
    step = 1.0 / fps

    cmd = [
        "ffmpeg", "-v", "error", "-threads", "2", "-skip_loop_filter", "all",
        "-i", str(video_path), "-an",
        "-vf", f"fps={fps:.6f},scale={sw}:{sh},format=gray,crop={sw}:{ch}:0:{top}:exact=1",
        "-frames:v", str(count + 2), "-f", "rawvideo", "-",
    ]
    S._check_abort(work_dir)
    size = sw * ch
    regions = []
    for i, frame in _stream_frames(cmd, size):
        if i % 10 == 0:
            S._check_abort(work_dir)
        t = i * step
        a = max(0.0, t - step * 0.5)
        z = min(duration + step, t + step * 0.5) if duration else t + step
        active = [k for k in range(len(groups)) if groups[k]["start"] < z and groups[k]["end"] > a]
        if not active:
            continue
        img = Image.frombytes("L", (sw, ch), frame)
        texts, boxes = frame_regions(img)
        detected = [list(b) for b in boxes]
        for text in texts:
            expanded = _expand_text_box(img, text)
            detected.append(expanded)
        for b in detected:
            full = [max(0, b[0] - 2) / sw * w, max(0, top + b[1] - 2) / sh * h,
                    min(sw, b[2] + 2) / sw * w, min(sh, top + b[3] + 2) / sh * h]
            if any(overlap(full, groups[k]["box"]) for k in active):
                regions.append((a, z, full))
    return regions


def _stream_frames(cmd, size):
    """Yield sampled frames one at a time to keep memory low on the small server."""
    import subprocess
    import threading
    from app import subtitle_cancel
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    control = subtitle_cancel.current.get()
    processes = getattr(control, "processes", None)
    if isinstance(processes, set):
        processes.add(proc)
    timer = threading.Timer(180, proc.kill)
    timer.daemon = True
    timer.start()
    try:
        i = 0
        while True:
            frame = proc.stdout.read(size)
            if len(frame) < size:
                break
            yield i, frame
            i += 1
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
        if proc.stdout:
            proc.stdout.close()
        proc.wait()
        if isinstance(processes, set):
            processes.discard(proc)


def sh_ratio(w, h):
    return float(h) / float(w)


def _existing_covers(cover_path, w, h):
    from app import subtitle_covers as C
    if not cover_path or not Path(cover_path).is_file():
        return []
    content = Path(cover_path).read_text(encoding="utf-8")
    cw, ch = _header(content)
    cw, ch = cw or w, ch or h
    out = []
    for line in content.splitlines():
        if not line.startswith("Dialogue:"):
            continue
        p = line.split(",", 9)
        if len(p) < 10:
            continue
        m = POS.search(p[9])
        if not m:
            continue
        nums = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", C.clean(p[9]))]
        if len(nums) < 4:
            continue
        xs, ys = nums[0::2], nums[1::2]
        x, y = float(m.group(1)), float(m.group(2))
        box = [(x + min(xs)) / cw * w, (y + min(ys)) / ch * h,
               (x + max(xs)) / cw * w, (y + max(ys)) / ch * h]
        out.append((C.parse_time(p[1]), C.parse_time(p[2]), box))
    return out


def _band_regions(bands, w, h, duration):
    out = []
    pad = min(w, h) * 0.012
    for b in bands or []:
        if getattr(b, "regions", None):
            rs = list(b.regions)
        else:
            rs = [[a, z, b.x0, b.y0, b.x1, b.y1] for a, z in (b.intervals or [(0.0, duration)])]
        for a, z, x0, y0, x1, y1 in rs:
            out.append((float(a), float(z),
                        [max(0, x0 * w - pad), max(0, y0 * h - pad),
                         min(w, x1 * w + pad), min(h, y1 * h + pad)]))
    return out


def build(video_path, ass_path, output_path, duration, work_dir, bands=None, cover_path=None):
    """Write karaoke backdrops without changing any text event, size or position."""
    from app import subtitles as S, jobstate
    content = Path(ass_path).read_text(encoding="utf-8")
    groups, w, h, font = _groups(content)
    if not groups or not w or not h:
        return False
    duration = float(duration or max(g["end"] for g in groups))
    existing = _existing_covers(cover_path, w, h)
    regions = list(existing)
    regions.extend(_band_regions(bands, w, h, duration))
    try:
        regions.extend(scan(video_path, groups, w, h, duration, work_dir))
    except jobstate.DownloadAborted:
        raise
    except Exception as exc:
        S._check_abort(work_dir)
        logger.info("Additional karaoke text scan skipped (%s)", type(exc).__name__)

    boundaries = set()
    for g in groups:
        boundaries.update((g["start"], g["end"]))
    for a, z, _ in regions:
        boundaries.update((float(a), float(z)))
    timeline = sorted(boundaries)

    # Build segments between changes, then merge neighbouring identical or very
    # similar backdrops within the same cue so the background does not flicker.
    events = []
    for g in groups:
        local = [r for r in regions if r[0] < g["end"] and r[1] > g["start"] and overlap(r[2], g["box"])]
        points = sorted(set([g["start"], g["end"]] + [
            float(t) for a, z, _ in local for t in (a, z) if g["start"] < t < g["end"]]))
        cue_events = []
        for a, z in zip(points, points[1:]):
            if z - a < 0.001:
                continue
            mid = (a + z) / 2
            hits = [box for ra, rz, box in local if ra <= mid < rz]
            box = list(g["box"])
            for hit in hits:
                box = union(box, hit)
            opaque = bool(hits)
            if cue_events and cue_events[-1]["opaque"] == opaque and abs(cue_events[-1]["end"] - a) < 0.005:
                prev = cue_events[-1]
                diff = max(abs(prev["box"][i] - box[i]) for i in range(4))
                if diff <= font * 0.30:
                    prev["box"] = union(prev["box"], box)
                    prev["end"] = z
                    continue
            cue_events.append({"start": a, "end": z, "box": box, "opaque": opaque})
        events.extend(cue_events)

    # Continue hiding original captions in gaps where no karaoke cue is displayed.
    # The existing cover filter already does this when it is present.
    if not cover_path and bands:
        band_regions = _band_regions(bands, w, h, duration)
        for a, z in zip(timeline, timeline[1:]):
            mid = (a + z) / 2
            if z - a < 0.001 or any(g["start"] <= mid < g["end"] for g in groups):
                continue
            for ra, rz, box in band_regions:
                if ra <= mid < rz:
                    events.append({"start": a, "end": z, "box": box, "opaque": True})

    out = [
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Sahel,20,&H00000000,&H00000000,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    ]

    def draw(e, box, alpha, blur, layer):
        x0, y0 = max(0.0, box[0]), max(0.0, box[1])
        x1, y1 = min(float(w), box[2]), min(float(h), box[3])
        bw, bh = x1 - x0, y1 - y0
        if bw < 1 or bh < 1:
            return
        tags = ("{" + BS + "an7" + BS + f"pos({S._ass_num(x0)},{S._ass_num(y0)})"
                + BS + "bord0" + BS + "shad0" + BS + "1c&H000000&"
                + BS + f"1a&H{alpha:02X}&" + BS + f"blur{S._ass_num(blur)}" + BS + "p1}")
        start, end = S._fmt_ass_time(e["start"]), S._fmt_ass_time(e["end"])
        if start == end:
            return
        out.append(f"Dialogue: {layer},{start},{end},Default,,0,0,0,," + tags
                   + S._rounded_card(bw, bh, min(font * 0.30, bw / 2, bh / 2))
                   + "{" + BS + "p0}\n")

    for e in events:
        box = e["box"]
        if e["opaque"]:
            f = 3.0
            draw(e, [box[0] - f, box[1] - f, box[2] + f, box[3] + f], 0x05, 1.5, 1)
        else:
            # A soft outer halo plus a semi-transparent rounded backdrop fitted to the text.
            f = font * 0.08
            draw(e, [box[0] - f, box[1] - f, box[2] + f, box[3] + f], 0xA0, max(2.0, font * 0.16), 0)
            draw(e, box, 0x50, max(1.0, font * 0.045), 1)
    Path(output_path).write_text("".join(out), encoding="utf-8")
    return True
