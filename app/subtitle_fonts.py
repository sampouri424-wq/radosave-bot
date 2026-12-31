"""Bundled free OFL fonts for Persian subtitles."""
from pathlib import Path

DIR = Path(__file__).resolve().parent / "fonts"

# family name as stored in the font's name table
DEFAULT_FONT = 'sahel'
FONTS = {
    'sahel': {
        'label': 'ساحل',
        'en': 'Sahel',
        'bold': ('Sahel-Bold.ttf', 'Sahel', -1),
        'medium': ('Sahel.ttf', 'Sahel', 0),
    },
    'vazirmatn': {
        'label': 'وزیرمتن',
        'en': 'Vazirmatn',
        'bold': ('Vazirmatn-Bold.ttf', 'Vazirmatn', -1),
        'medium': ('Vazirmatn-Medium.ttf', 'Vazirmatn Medium', 0),
    },
    'classic': {
        'label': 'کلاسیک (نوتو سنس)',
        'en': 'Noto Sans Medium',
        'bold': ('NotoSansArabic-Medium.ttf', 'Noto Sans Arabic Medium', 0),
        'medium': ('NotoSansArabic-Medium.ttf', 'Noto Sans Arabic Medium', 0),
    },
    'estedad': {
        'label': 'استعداد',
        'en': 'Estedad',
        'bold': ('Estedad-Bold.ttf', 'Estedad Bold', 0),
        'medium': ('Estedad-Medium.ttf', 'Estedad Medium', 0),
    },
    'lalezar': {
        'label': 'لاله\u200cزار',
        'en': 'Lalezar',
        'bold': ('Lalezar-Regular.ttf', 'Lalezar', 0),
        'medium': ('Lalezar-Regular.ttf', 'Lalezar', 0),
    },
    'montserrat': {
        'label': 'Montserrat',
        'en': 'Montserrat Bold',
        'bold': ('Montserrat-Bold.ttf', 'Montserrat', -1),
        'medium': ('Montserrat-Medium.ttf', 'Montserrat Medium', 0),
    },
    'inter': {
        'label': 'Inter',
        'en': 'Inter',
        'bold': ('Inter-Bold.ttf', 'Inter', -1),
        'medium': ('Inter-Medium.ttf', 'Inter Medium', 0),
    },
    'roboto': {
        'label': 'Roboto',
        'en': 'Roboto',
        'bold': ('Roboto-Bold.ttf', 'Roboto', -1),
        'medium': ('Roboto-Medium.ttf', 'Roboto', 0),
    },
    'poppins': {
        'label': 'Poppins',
        'en': 'Poppins',
        'bold': ('Poppins-Bold.ttf', 'Poppins', -1),
        'medium': ('Poppins-Medium.ttf', 'Poppins Medium', 0),
    },
    'naskh': {
        'label': 'نسخ کلاسیک',
        'en': 'Noto Naskh',
        'bold': ('NotoNaskhArabic-Bold.ttf', 'Noto Naskh Arabic Bold', 0),
        'medium': ('NotoNaskhArabic-Medium.ttf', 'Noto Naskh Arabic Medium', 0),
    },
}

STYLES = {
    "default": "پیش‌فرض",
    "cue": "Cue card سفید",
    "cue_dark": "Cue card مشکی",
    "karaoke": "🎤 کلمه کلمه",
}


def resolve(font: str, style: str) -> tuple[Path, str, int]:
    f = FONTS.get(font, FONTS[DEFAULT_FONT])
    if style in ("cue", "cue_dark") and font == "auto":
        f = FONTS["vazirmatn"]
    medium = style in ("cue", "cue_dark")
    filename, name, bold = f["medium" if medium else "bold"]
    return DIR / filename, name, bold
