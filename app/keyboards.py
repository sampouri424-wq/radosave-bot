from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.i18n import t

PLATFORM_ORDER = ["instagram", "tiktok", "youtube", "threads", "x", "soundcloud"]


def _back_button(lang: str, callback_data: str) -> InlineKeyboardButton:
    """دکمه دوزبانه «🔙 بازگشت» / «🔙 Back»."""
    return InlineKeyboardButton(t(lang, "btn_back"), callback_data=callback_data)


def back_to_menu_keyboard(lang: str) -> InlineKeyboardMarkup:
    """فقط دکمه بازگشت به منوی اصلی پلتفرم‌ها (برای پیام‌های راهنمای کوکی و ...)."""
    return InlineKeyboardMarkup([[_back_button(lang, "menu:platforms")]])


def language_keyboard(back_lang: Optional[str] = None) -> InlineKeyboardMarkup:
    """دکمه‌های انتخاب زبان فارسی / انگلیسی.

    اگر از منوی پلتفرم‌ها («تغییر زبان») باز شده باشد، back_lang زبان فعلی کاربر است و
    دکمه بازگشت به منوی پلتفرم‌ها اضافه می‌شود. در /start (صفحه اول) دکمه بازگشت ندارد.
    """
    rows = [
        [
            InlineKeyboardButton("🦁☀️ فارسی", callback_data="lang:fa"),
            InlineKeyboardButton("🇬🇧 English", callback_data="lang:en"),
        ]
    ]
    if back_lang:
        rows.append([_back_button(back_lang, "menu:platforms")])
    return InlineKeyboardMarkup(rows)


def platform_keyboard(lang: str) -> InlineKeyboardMarkup:
    """منوی انتخاب پلتفرم: ۶ پلتفرم (دو دکمه در هر ردیف) + تغییر زبان + بازگشت به انتخاب زبان."""
    rows = []
    for i in range(0, len(PLATFORM_ORDER), 2):
        rows.append(
            [
                InlineKeyboardButton(t(lang, f"plat_{p}"), callback_data=f"plat:{p}")
                for p in PLATFORM_ORDER[i:i + 2]
            ]
        )
    rows.append([InlineKeyboardButton(t(lang, "btn_change_lang"), callback_data="menu:lang")])
    rows.append([_back_button(lang, "menu:lang")])
    return InlineKeyboardMarkup(rows)


def link_prompt_keyboard(lang: str) -> InlineKeyboardMarkup:
    """دکمه بازگشت به منوی پلتفرم‌ها زیر پیام «لینک رو بفرست»."""
    return InlineKeyboardMarkup(
        [[_back_button(lang, "menu:platforms")]]
    )


def media_type_keyboard(token: str, lang: str) -> InlineKeyboardMarkup:
    """دکمه‌های انتخاب نوع فایل: ویدیو، ویس یا فایل صوتی + بازگشت به منوی پلتفرم‌ها."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(t(lang, "btn_video"), callback_data=f"type:video:{token}"),
                InlineKeyboardButton(t(lang, "btn_voice"), callback_data=f"type:voice:{token}"),
            ],
            [
                InlineKeyboardButton(t(lang, "btn_audio"), callback_data=f"type:audio:{token}"),
                InlineKeyboardButton(t(lang, "btn_cancel"), callback_data=f"cancel:{token}"),
            ],
            [_back_button(lang, f"nav:menu:{token}")],
        ]
    )


def video_quality_keyboard(token: str, lang: str) -> InlineKeyboardMarkup:
    """دکمه‌های انتخاب کیفیت ویدیو + بازگشت به انتخاب نوع فایل."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(t(lang, "btn_q_480"), callback_data=f"dl:video:480:{token}"),
                InlineKeyboardButton(t(lang, "btn_q_720"), callback_data=f"dl:video:720:{token}"),
            ],
            [
                InlineKeyboardButton(t(lang, "btn_q_1080"), callback_data=f"dl:video:1080:{token}"),
                InlineKeyboardButton(t(lang, "btn_q_best"), callback_data=f"dl:video:best:{token}"),
            ],
            [
                InlineKeyboardButton(t(lang, "btn_back"), callback_data=f"back:{token}"),
                InlineKeyboardButton(t(lang, "btn_cancel"), callback_data=f"cancel:{token}"),
            ],
        ]
    )


def force_join_keyboard(lang: str, channel_url: str) -> InlineKeyboardMarkup:
    """دکمه‌های جوین اجباری: عضویت در کانال + بررسی عضویت + بازگشت."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t(lang, "btn_join_channel"), url=channel_url)],
            [InlineKeyboardButton(t(lang, "btn_check_join"), callback_data="check_join")],
            [_back_button(lang, "nav:joinback")],
        ]
    )


def audio_only_keyboard(token: str, lang: str) -> InlineKeyboardMarkup:
    """برای سکوهای فقط‌صدا مثل ساندکلود: فقط ویس تلگرام و فایل MP3 + بازگشت به منوی پلتفرم‌ها."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(t(lang, "btn_voice"), callback_data=f"type:voice:{token}"),
                InlineKeyboardButton(t(lang, "btn_audio"), callback_data=f"type:audio:{token}"),
            ],
            [
                InlineKeyboardButton(t(lang, "btn_cancel"), callback_data=f"cancel:{token}"),
            ],
            [_back_button(lang, f"nav:menu:{token}")],
        ]
    )
