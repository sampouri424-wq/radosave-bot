from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.i18n import t


def language_keyboard() -> InlineKeyboardMarkup:
    """دکمه‌های انتخاب زبان فارسی / انگلیسی."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🦁☀️ فارسی", callback_data="lang:fa"),
                InlineKeyboardButton("🇬🇧 English", callback_data="lang:en"),
            ]
        ]
    )


def media_type_keyboard(token: str, lang: str) -> InlineKeyboardMarkup:
    """دکمه‌های انتخاب نوع فایل: ویدیو، ویس یا فایل صوتی."""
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
        ]
    )


def video_quality_keyboard(token: str, lang: str) -> InlineKeyboardMarkup:
    """دکمه‌های انتخاب کیفیت ویدیو."""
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
    """دکمه‌های جوین اجباری: عضویت در کانال + بررسی عضویت."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t(lang, "btn_join_channel"), url=channel_url)],
            [InlineKeyboardButton(t(lang, "btn_check_join"), callback_data="check_join")],
        ]
    )


def audio_only_keyboard(token: str, lang: str) -> InlineKeyboardMarkup:
    """برای سکوهای فقط‌صدا مثل ساندکلود: فقط ویس تلگرام و فایل MP3 (بدون دکمه‌های کیفیت ویدیو)."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(t(lang, "btn_voice"), callback_data=f"type:voice:{token}"),
                InlineKeyboardButton(t(lang, "btn_audio"), callback_data=f"type:audio:{token}"),
            ],
            [
                InlineKeyboardButton(t(lang, "btn_cancel"), callback_data=f"cancel:{token}"),
            ],
        ]
    )
