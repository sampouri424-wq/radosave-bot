"""Render an eye-catching thumbnail from a cover, with correctly shaped Persian text."""
from __future__ import annotations

import re
from pathlib import Path

FONT = Path(__file__).resolve().parent / "fonts" / "Vazirmatn-Bold.ttf"
_RTL = re.compile("[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufeff]")


def clean_title(text: str, limit: int = 100) -> str:
    text = "".join(ch for ch in (text or "") if ch in ("\u200c", "\u200d") or ch.isprintable() or ch.isspace())
    text = " ".join(text.split())
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0] or text[:limit]
        text = cut.rstrip(" ،,.-") + "…"
    return text


def is_rtl(text: str) -> bool:
    for ch in text or "":
        if _RTL.match(ch):
            return True
        if ch.isalpha():
            return False
    return False


def _font(size: int):
    from PIL import ImageFont, features
    if features.check("raqm"):
        return ImageFont.truetype(str(FONT), size, layout_engine=ImageFont.Layout.RAQM)
    return ImageFont.truetype(str(FONT), size)


def _opts(line: str) -> dict:
    from PIL import features
    if features.check("raqm"):
        rtl = is_rtl(line)
        return {"direction": "rtl" if rtl else "ltr", "language": "fa" if rtl else "en"}
    return {}


def _libass_text(draw_img, lines, font_size, positions, colors, stroke):
    """Fallback for environments where Pillow lacks libraqm."""
    import subprocess
    import tempfile

    w, h = draw_img.size
    nl = chr(10)
    events = []
    for line, (x, y, anchor), color in zip(lines, positions, colors):
        # anchor: 6 = top-right, 7 = top-left
        clean = line.replace("{", "(").replace("}", ")").replace(chr(92), "/")
        r, g, b = color
        ass_color = f"&H00{b:02X}{g:02X}{r:02X}"
        tag = "{" + chr(92) + f"an{anchor}" + chr(92) + f"pos({int(x)},{int(y)})" + chr(92) + "1c" + ass_color[:0] + "&" + f"H{b:02X}{g:02X}{r:02X}&" + "}"
        events.append(f"Dialogue: 0,0:00:00.00,0:00:10.00,Default,,0,0,0,,{tag}{clean}")
    header = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}", "WrapStyle: 2", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,Vazirmatn,{font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{stroke},2,7,0,0,0,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    from PIL import Image
    with tempfile.TemporaryDirectory(prefix="thumbtext_") as td:
        base = Path(td) / "base.png"
        ass = Path(td) / "title.ass"
        out = Path(td) / "out.png"
        draw_img.save(base)
        ass.write_text(nl.join(header + events) + nl, encoding="utf-8")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(base), "-vf",
                        f"ass=filename={ass}:fontsdir={FONT.parent}", "-frames:v", "1", str(out)],
                       check=True, capture_output=True, timeout=60)
        with Image.open(out) as im:
            return im.convert("RGB")


def make_thumbnail(src: Path, dest: Path, title: str = "") -> tuple:
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps, features

    W, H = 1280, 720
    title = clean_title(title)
    with Image.open(src) as opened:
        im = ImageOps.exif_transpose(opened).convert("RGB")

    bg = ImageOps.fit(im, (W, H), method=Image.Resampling.LANCZOS)
    small = bg.resize((W // 4, H // 4), Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(9))
    bg = small.resize((W, H), Image.Resampling.BILINEAR)
    bg = ImageEnhance.Brightness(bg).enhance(0.42)
    bg = ImageEnhance.Color(bg).enhance(1.25)

    rtl = is_rtl(title) if title else True
    accent = (255, 204, 51)
    pink = (255, 64, 112)

    # Diagonal-free gradient tint: deep purple/navy on the text side.
    tint = Image.new("RGB", (W, H), (18, 12, 45))
    gradient = Image.new("L", (W, 1))
    gradient.putdata([int(65 + 125 * ((x / (W - 1)) if rtl else (1 - x / (W - 1)))) for x in range(W)])
    canvas = Image.composite(tint, bg, gradient.resize((W, H))).convert("RGBA")

    full_frame = not title

    def paste_card(box):
        x, y, w, h = box
        ratio = im.width / im.height
        # Fit the complete image inside the available area, preserving its composition.
        if ratio >= w / h:
            cw = w
            ch = max(1, round(w / ratio))
        else:
            ch = h
            cw = max(1, round(h * ratio))
        cx = x + (w - cw) // 2
        cy = y + (h - ch) // 2
        card = im.resize((cw, ch), Image.Resampling.LANCZOS)
        card = ImageEnhance.Color(card).enhance(1.12)
        card = ImageEnhance.Contrast(card).enhance(1.06)

        # Tilt the framed image slightly for a dynamic look.
        border = 7
        framed = Image.new("RGBA", (cw + border * 2, ch + border * 2), (0, 0, 0, 0))
        fd = ImageDraw.Draw(framed)
        fd.rounded_rectangle([0, 0, framed.width - 1, framed.height - 1], radius=30, fill=accent + (255,))
        mask = Image.new("L", (cw, ch), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, cw - 1, ch - 1], radius=24, fill=255)
        framed.paste(card, (border, border), mask)
        angle = 0 if full_frame else (3 if rtl else -3)
        if angle:
            framed = framed.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
        px = cx + cw // 2 - framed.width // 2
        py = cy + ch // 2 - framed.height // 2

        shadow_alpha = framed.getchannel("A").filter(ImageFilter.GaussianBlur(18))
        shadow = Image.new("RGBA", framed.size, (0, 0, 0, 0))
        shadow.putalpha(shadow_alpha.point(lambda a: int(a * 0.75)))
        canvas.alpha_composite(shadow, (px + 8, py + 18))
        canvas.alpha_composite(framed, (px, py))

    deco = ImageDraw.Draw(canvas)
    # Decorative corner accents.
    deco.polygon([(0, 0), (210, 0), (0, 150)], fill=pink + (210,))
    deco.polygon([(W, H), (W - 210, H), (W, H - 150)], fill=pink + (210,))

    lines = []
    positions = []
    colors = []
    font_size = 0
    stroke = 3

    if full_frame:
        paste_card((70, 42, W - 140, H - 84))
    else:
        if rtl:
            paste_card((42, 90, 670, 540))
            tx1, tx2 = 778, 1230
        else:
            paste_card((568, 90, 670, 540))
            tx1, tx2 = 50, 502

        max_width = tx2 - tx1
        max_height = 470
        draw = ImageDraw.Draw(canvas)
        words = title.split()

        def width(s, f):
            return draw.textlength(s, font=f, **_opts(s))

        for size in range(100, 25, -4):
            f = _font(size)
            wrapped = []
            cur = ""
            ok = True
            for word in words:
                candidate = (cur + " " + word) if cur else word
                if width(candidate, f) <= max_width:
                    cur = candidate
                else:
                    if cur:
                        wrapped.append(cur)
                    cur = word
                    if width(word, f) > max_width:
                        ok = False
                        # Break an unusually long word.
                        while len(cur) > 1 and width(cur, f) > max_width:
                            n = len(cur) - 1
                            while n > 1 and width(cur[:n], f) > max_width:
                                n -= 1
                            wrapped.append(cur[:n])
                            cur = cur[n:]
            if cur:
                wrapped.append(cur)
            lines = wrapped
            font_size = size
            if ok and len(lines) <= 5 and len(lines) * size * 1.28 <= max_height:
                break

        f = _font(font_size)
        line_h = int(font_size * 1.28)
        total_h = line_h * len(lines)
        top = (H - total_h) // 2 - 4

        # Accent bars above and below the headline.
        bar_w = 118
        if rtl:
            bx = tx2 - bar_w
        else:
            bx = tx1
        draw.rounded_rectangle([bx, top - 42, bx + bar_w, top - 28], radius=7, fill=pink + (255,))
        draw.rounded_rectangle([bx if not rtl else tx2 - 62, top + total_h + 26,
                                bx + 62 if not rtl else tx2, top + total_h + 38], radius=6, fill=accent + (255,))

        for i, line in enumerate(lines):
            color = accent if (len(lines) > 1 and i == len(lines) - 1) else (255, 255, 255)
            y = top + i * line_h
            colors.append(color)
            if rtl:
                positions.append((tx2, y, 6))
            else:
                positions.append((tx1, y, 7))

    out = canvas.convert("RGB")
    if lines:
        if features.check("raqm"):
            text_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            td = ImageDraw.Draw(text_layer)
            shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            sd = ImageDraw.Draw(shadow)
            f = _font(font_size)
            for line, (x, y, anchor), color in zip(lines, positions, colors):
                a = "rt" if anchor == 6 else "lt"
                sd.text((x + 3, y + 5), line, font=f, fill=(0, 0, 0, 220), anchor=a,
                        stroke_width=stroke + 1, stroke_fill=(0, 0, 0, 220), **_opts(line))
                td.text((x, y), line, font=f, fill=color + (255,), anchor=a,
                        stroke_width=stroke, stroke_fill=(15, 10, 25, 255), **_opts(line))
            shadow = shadow.filter(ImageFilter.GaussianBlur(4))
            comp = Image.alpha_composite(out.convert("RGBA"), shadow)
            out = Image.alpha_composite(comp, text_layer).convert("RGB")
        else:
            out = _libass_text(out, lines, font_size, positions, colors, stroke)

    dest = Path(dest)
    out.save(dest, "JPEG", quality=94, subsampling=0)
    im.close()
    return dest, W, H
