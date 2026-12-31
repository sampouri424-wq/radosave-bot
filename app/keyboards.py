from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.i18n import t

PLATFORM_ORDER = ["instagram", "tiktok", "youtube", "threads", "x", "soundcloud", "spotify", "facebook",
                  "pinterest"]

# ایموجی‌های پریمیوم (custom emoji) لوگوی هر پلتفرم از پک عمومی «Application Emoji»
# (t.me/addemoji/ApplicationEmoji، sticker_type=custom_emoji). هر کدام با getCustomEmojiStickers
# و با دیدن تصویر بندانگشتی تأیید شده است.
PLATFORM_CUSTOM_EMOJI = {
    "instagram": "5319160079465857105",
    "tiktok": "5327982530702359565",
    "youtube": "5334681713316479679",
    "threads": "5334592721594105691",
    "x": "5330337435500951363",
    "soundcloud": "5345844509412444249",
    # لوگوی اسپاتیفای ساخته‌شده و اضافه‌شده به پک اختصاصی «RadoSave UI Icons»
    "spotify": "5872751350688785368",
    # لوگوهای فیسبوک و پینترست ساخته‌شده و اضافه‌شده به پک اختصاصی «RadoSave UI Icons»
    "facebook": "5873157521451000810",
    "pinterest": "5875500997341617723",
}

# آیکون‌های پریمیوم اختصاصی رابط کاربری از پک «RadoSave UI Icons»
# (t.me/addemoji/radosave_ui_by_RadoSave_bot، ساخته‌شده توسط @RadoSave_bot، sticker_type=custom_emoji).
# ترتیب و شناسه‌ها با getStickerSet و دیدن تصویر هر استیکر تأیید شده است.
UI_CUSTOM_EMOJI = {
    "back": "5873134259908125637",
    "lang": "5873144142627872580",
    "fa_lion_sun": "5870953915465345443",
    "en_lang": "5872744178093400103",
    "video": "5872941999992086482",
    "voice": "5873012879837372509",
    "mp3": "5873196940660842781",
    "q360": "5875251824813942708",
    "q480": "5870777551223267668",
    "q720": "5873114962620065045",
    "q1080": "5873148184192097704",
    "qorig": "5873032885795038570",
    # آیکون‌های کیفیت واقعی یوتیوب، هم‌سبک آیکون نارنجی ۳۶۰ (پک radosave_ui_by_RadoSave_bot)
    "q144": "5883953063483419864",
    "q240": "5884406023619357311",
    "q480y": "5884218243354206556",
    "q720y": "5886738452854087606",
    "q1080y": "5886240228057818594",
    "q1440": "5884292499043788650",
    "q2160": "5886427686200418367",
    "channel": "5872895073179410655",
    "check": "5873208318029210958",
    "subtitle": "5886371069941523029",
    "cover": "5883982922096058231",
    "cancel": "5873141887770043052",
}


# ایموجی جایگزین داخل تگ <tg-emoji> در متن پیام: همان مقدار فیلد emoji خود استیکر custom emoji
# (با getCustomEmojiStickers خوانده شد). طبق Bot API محتوای تگ باید یک ایموجی معتبر باشد.
PLATFORM_CUSTOM_EMOJI_ALT = {
    "instagram": "📱",
    "tiktok": "📱",
    "youtube": "📱",
    "threads": "📱",
    "x": "📱",
    "soundcloud": "📱",
    "spotify": "🎵",
    "facebook": "📘",
    "pinterest": "📌",
}

def _platform_button(lang: str, platform: str) -> InlineKeyboardButton:
    """دکمه پلتفرم با لوگوی پریمیوم کنار اسم؛ ایموجی یونیکد اول متن حذف می‌شود تا دو ایموجی کنار هم نیفتد."""
    label = t(lang, f"plat_{platform}")
    icon = PLATFORM_CUSTOM_EMOJI.get(platform)
    if icon and " " in label:
        label = label.split(" ", 1)[1]
    return InlineKeyboardButton(label, callback_data=f"plat:{platform}", icon_custom_emoji_id=icon)


def _ui_button(lang: str, key: str, icon: str, **kwargs) -> InlineKeyboardButton:
    """دکمه رابط کاربری با آیکون پریمیوم اختصاصی؛ ایموجی یونیکد اول متن حذف می‌شود."""
    label = t(lang, key)
    if " " in label:
        label = label.split(" ", 1)[1]
    return InlineKeyboardButton(label, icon_custom_emoji_id=UI_CUSTOM_EMOJI[icon], **kwargs)


def _back_button(lang: str, callback_data: str) -> InlineKeyboardButton:
    """دکمه دوزبانه «بازگشت» / «Back» با آیکون پریمیوم فلش بازگشت."""
    return _ui_button(lang, "btn_back", "back", callback_data=callback_data)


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
            InlineKeyboardButton("فارسی", callback_data="lang:fa", icon_custom_emoji_id=UI_CUSTOM_EMOJI["fa_lion_sun"]),
            InlineKeyboardButton("English", callback_data="lang:en", icon_custom_emoji_id=UI_CUSTOM_EMOJI["en_lang"]),
        ]
    ]
    if back_lang:
        rows.append([_back_button(back_lang, "menu:platforms")])
    return InlineKeyboardMarkup(rows)


def platform_keyboard(lang: str, user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    """منوی انتخاب پلتفرم: ۹ پلتفرم (دو دکمه در هر ردیف) + پشتیبانی و تغییر زبان (کنار هم) + بازگشت به انتخاب زبان."""
    rows = []
    for i in range(0, len(PLATFORM_ORDER), 2):
        rows.append(
            [
                _platform_button(lang, p)
                for p in PLATFORM_ORDER[i:i + 2]
            ]
        )
        if "pinterest" in PLATFORM_ORDER[i:i + 2]:
            from app.config import can_use_subtitles, can_use_covers
            tools = []
            if user_id is not None and can_use_subtitles(user_id):
                tools.append(_ui_button(lang, "btn_subtitle", "subtitle", callback_data="submode:open"))
            if user_id is not None and can_use_covers(user_id):
                tools.append(_ui_button(lang, "btn_cover", "cover", callback_data="cover:open"))
            if tools and tools[0].callback_data == "submode:open":
                # نام طولانی ابزار زیرنویس به یک ردیف تمام‌عرض نیاز دارد.
                rows.append([tools[0]])
                rows.append([_ui_button(lang, "btn_subtitle_en", "subtitle", callback_data="submode:open_en")])
                if len(tools) > 1:
                    rows.append(tools[1:])
            elif tools:
                if len(rows[-1]) < 2:
                    rows[-1].append(tools[0])
                else:
                    rows.append([tools[0]])
    rows.append([
        InlineKeyboardButton(t(lang, "btn_support"), callback_data="support:open"),
        _ui_button(lang, "btn_change_lang", "lang", callback_data="menu:lang"),
    ])
    rows.append([_back_button(lang, "menu:lang")])
    return InlineKeyboardMarkup(rows)


def support_cancel_keyboard(lang: str) -> InlineKeyboardMarkup:
    """صفحه پشتیبانی: دکمه لغو + بازگشت به منوی اصلی (خروج از حالت انتظار پیام پشتیبانی)."""
    return InlineKeyboardMarkup(
        [
            [
                _ui_button(lang, "btn_cancel", "cancel", callback_data="support:cancel"),
                _back_button(lang, "support:cancel"),
            ],
        ]
    )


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
                _ui_button(lang, "btn_video", "video", callback_data=f"type:video:{token}"),
                _ui_button(lang, "btn_voice", "voice", callback_data=f"type:voice:{token}"),
            ],
            [
                _ui_button(lang, "btn_audio", "mp3", callback_data=f"type:audio:{token}"),
                _ui_button(lang, "btn_cancel", "cancel", callback_data=f"cancel:{token}"),
            ],
            [_back_button(lang, f"nav:menu:{token}")],
        ]
    )


def subtitle_mode_keyboard(lang: str) -> InlineKeyboardMarkup:
    """دکمه‌های لغو و بازگشت در حالت ابزار زیرنویس فارسی."""
    return InlineKeyboardMarkup(
        [[
            _ui_button(lang, "btn_cancel", "cancel", callback_data="submode:cancel"),
            _back_button(lang, "submode:back"),
        ]]
    )


def cover_mode_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            _ui_button(lang, "btn_cancel", "cancel", callback_data="cover:cancel"),
            _back_button(lang, "cover:back"),
        ]]
    )


YT_QUALITY_ICONS = {
    144: "q144",
    240: "q240",
    360: "q360",
    480: "q480y",
    720: "q720y",
    1080: "q1080y",
    1440: "q1440",
    2160: "q2160",
}


def youtube_quality_keyboard(token: str, lang: str, heights) -> InlineKeyboardMarkup:
    """منوی کیفیت یوتیوب: «کیفیت اصلی» + دقیقاً کیفیت‌های موجود همان ویدیو (عدد ساده روی دکمه).

    هر کیفیت آیکون اختصاصی خودش را دارد. سه دکمه در هر ردیف.
    """
    buttons = [_ui_button(lang, "btn_q_best", "qorig", callback_data=f"dl:video:best:{token}")]
    for h in sorted({int(x) for x in heights if int(x) in (240, 360, 480, 720, 1080)}):
        icon = YT_QUALITY_ICONS.get(h)
        if icon:
            buttons.append(InlineKeyboardButton(str(h), callback_data=f"dl:video:{h}:{token}",
                                                icon_custom_emoji_id=UI_CUSTOM_EMOJI[icon]))
        else:
            buttons.append(InlineKeyboardButton(str(h), callback_data=f"dl:video:{h}:{token}"))
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([
        _back_button(lang, f"back:{token}"),
        _ui_button(lang, "btn_cancel", "cancel", callback_data=f"cancel:{token}"),
    ])
    return InlineKeyboardMarkup(rows)


def video_quality_keyboard(token: str, lang: str) -> InlineKeyboardMarkup:
    """دکمه‌های انتخاب کیفیت ویدیو + بازگشت به انتخاب نوع فایل."""
    return InlineKeyboardMarkup(
        [
            [
                _ui_button(lang, "btn_q_360", "q360", callback_data=f"dl:video:360:{token}"),
                _ui_button(lang, "btn_q_best", "qorig", callback_data=f"dl:video:best:{token}"),
            ],
            [
                _back_button(lang, f"back:{token}"),
                _ui_button(lang, "btn_cancel", "cancel", callback_data=f"cancel:{token}"),
            ],
        ]
    )


def force_join_keyboard(lang: str, channel_url: str) -> InlineKeyboardMarkup:
    """دکمه‌های جوین اجباری: عضویت در کانال + بررسی عضویت + بازگشت."""
    return InlineKeyboardMarkup(
        [
            [_ui_button(lang, "btn_join_channel", "channel", url=channel_url)],
            [_ui_button(lang, "btn_check_join", "check", callback_data="check_join")],
            [_back_button(lang, "nav:joinback")],
        ]
    )


def audio_only_keyboard(token: str, lang: str, soundcloud: bool = False) -> InlineKeyboardMarkup:
    """برای سکوهای فقط‌صدا مثل ساندکلود: فقط ویس تلگرام و فایل MP3 + بازگشت به منوی پلتفرم‌ها."""
    return InlineKeyboardMarkup(
        [
            [
                _ui_button(lang, "btn_voice", "voice", callback_data=f"type:voice:{token}"),
                _ui_button(lang, "btn_audio_soundcloud" if soundcloud else "btn_audio", "mp3", callback_data=f"type:audio:{token}"),
            ],
            [
                _ui_button(lang, "btn_cancel", "cancel", callback_data=f"cancel:{token}"),
            ],
            [_back_button(lang, f"nav:menu:{token}")],
        ]
    )
