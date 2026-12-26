from typing import Any

DEFAULT_LANG = "fa"
SUPPORTED_LANGS = {"fa", "en"}

STRINGS: dict[str, dict[str, str]] = {
    "fa": {
        "start": (
            "درود! 👋\n"
            "لینک پست یا ویدیو از اینستاگرام، تردز، توییتر (X)، یوتیوب، تیک‌تاک، ساندکلود (SoundCloud) یا هر سایت دیگه رو بفرست.\n\n"
            "بعدش خودم ازت می‌پرسم:\n"
            "• به صورت *ویدیو* می‌خوایش یا *ویس / فایل صوتی*؟\n"
            "• اگر ویدیو بود، با چه کیفیتی (۴۸۰، ۷۲۰، ۱۰۸۰ یا کیفیت اصلی)؟\n\n"
            "💡 اگر حجم فایل بالای ۵۰ مگابایت باشه، خودکار فشرده‌ش می‌کنم تا تو تلگرام ارسال بشه.\n"
            "🌐 برای تغییر زبان از دکمه‌های زیر یا دستور /lang استفاده کن."
        ),
        "help": (
            "📌 راهنمای سریع:\n"
            "۱. لینک پست یا ویدیو رو بفرست.\n"
            "۲. از دکمه‌های زیر پیام انتخاب کن که ویدیو می‌خوای، ویس تلگرام یا فایل MP3 (برای ساندکلود فقط ویس یا MP3).\n"
            "۳. برای ویدیو، کیفیت دلخواهت (۴۸۰p، ۷۲۰p، ۱۰۸۰p یا کیفیت اصلی) رو بزن.\n"
            "۴. با دستور /lang می‌تونی هر وقت خواستی زبان ربات رو بین فارسی و انگلیسی عوض کنی.\n"
            "۵. فایل‌های موقت بلافاصله بعد از ارسال از سرور پاک می‌شن.\n"
            "۶. اگر پستی خصوصی بود یا ورود به حساب لازم داشت، با /cookies کوکی خودت رو اضافه کن؛ با /clearcookies پاکش کن. 🦁☀️"
        ),
        "choose_lang": "🌐 لطفاً زبان ربات را انتخاب کن:",
        "lang_updated": "✅ زبان ربات روی **فارسی** تنظیم شد.",
        "unauthorized": "⛔️ دسترسی شما به این ربات فعال نیست.",
        "unauthorized_alert": "⛔️ دسترسی ندارید.",
        "invalid_url": "لطفاً یک لینک معتبر (شروع‌شده با http یا https) بفرست.",
        "choose_type": "این لینک رو چطوری برات دانلود کنم؟",
        "choose_type_audio": "🎧 این لینک ساندکلوده. به صورت ویس تلگرام می‌خوایش یا فایل MP3؟",
        "choose_quality": "🎬 ویدیو با چه کیفیتی دانلود بشه؟",
        "btn_video": "🎬 ویدیو",
        "btn_voice": "🎙️ ویس تلگرام",
        "btn_audio": "🎵 فایل صوتی (MP3)",
        "btn_cancel": "❌ لغو",
        "btn_back": "🔙 بازگشت",
        "btn_q_480": "📱 ۴۸۰p",
        "btn_q_720": "📺 ۷۲۰p",
        "btn_q_1080": "🎬 ۱۰۸۰p",
        "btn_q_best": "✨ کیفیت اصلی",
        "q_label_480": "۴۸۰p",
        "q_label_720": "۷۲۰p (HD)",
        "q_label_1080": "۱۰۸۰p (Full HD)",
        "q_label_best": "کیفیت اصلی",
        "not_your_button": "این دکمه‌ها برای پیام کاربر دیگه‌ایه.",
        "cancelled_alert": "لغو شد.",
        "cancelled_msg": "❌ درخواست لغو شد.",
        "expired_alert": "مهلت این لینک تموم شده؛ دوباره بفرست.",
        "expired_msg": "⌛️ مهلت انتخاب تموم شد. لطفاً لینک رو دوباره بفرست.",
        "invalid_option": "گزینه نامعتبر است.",
        "starting_download": "شروع دانلود...",
        "starting_audio": "شروع دانلود صدا...",
        "downloading_video": "⏳ در حال دانلود ویدیو با کیفیت {quality}... لطفاً کمی صبر کن.",
        "downloading_voice": "⏳ در حال استخراج صدا و تبدیل به ویس تلگرام...",
        "downloading_audio": "⏳ در حال استخراج فایل صوتی (MP3)...",
        "compressing_video": "⚙️ حجم ویدیو بالای ۵۰ مگابایته؛ در حال فشرده‌سازی برای ارسال در تلگرام...",
        "compressing_audio": "⚙️ حجم صدا بالای ۵۰ مگابایته؛ در حال فشرده‌سازی برای ارسال در تلگرام...",
        "still_too_large": "❌ حتی بعد از فشرده‌سازی هم حجم فایل بیشتر از سقف ۵۰ مگابایتی تلگرام شد.",
        "uploading": "📤 دانلود تموم شد! در حال ارسال فایل...",
        "err_private": "❌ این پست خصوصی یا نیازمند ورود به حساب کاربریه و بدون کوکی قابل دانلود نیست.",
        "err_max_size": "❌ حجم فایل اصلی خیلی زیاده (بیشتر از ۵۰۰ مگابایت) و دانلودش متوقف شد.",
        "err_download_failed": "❌ متأسفانه دانلود این لینک ناموفق بود. مطمئن شو لینک درسته و پست عمومیه.",
        "err_timeout": "❌ پردازش یا فشرده‌سازی فایل بیش از حد طول کشید و متوقف شد.",
        "err_unexpected": "❌ خطای غیرمنتظره‌ای رخ داد. لطفاً دوباره امتحان کن.",
        "promo_caption": "دانلود شده توسط @RadoSave_bot\nما اینجاییم تا دانلودتو از هر پلتفرمی راحت کنیم. هرچی بخوای سریع دانلود کن، همین‌جا.",
        "err_photo_no_audio": "🖼 این پست فقط عکس است و صدایی ندارد، بنابراین ویس یا MP3 برایش ساخته نمی‌شود. لطفاً گزینه‌ی 🎬 ویدیو را بزن تا عکس‌ها برایت فرستاده شوند.",
        "err_unavailable": "❌ این پست در اینستاگرام برای بازدید بدون ورود به حساب نمایش داده نمی‌شود (حذف شده، خصوصی یا محدود است).",
        "force_join_prompt": (
            "📢 برای استفاده از ربات، اول باید عضو کانال {channel} بشی.\n\n"
            "بعد از عضویت، دکمه «✅ عضو شدم» رو بزن."
        ),
        "btn_join_channel": "📢 عضویت در کانال",
        "btn_check_join": "✅ عضو شدم",
        "force_join_not_yet": "هنوز عضو کانال نشدی. اول عضو کانال شو، بعد دوباره «عضو شدم» رو بزن.",
        "force_join_verified": "✅ عضویتت تأیید شد! ممنون که همراه ما هستی. 🦁☀️\n\nحالا لینک مورد نظرت رو بفرست تا برات دانلود کنم.",
        "cookies_help": (
            "🍪 کوکی برای پست‌های خصوصی یا نیازمند ورود 🦁☀️\n\n"
            "وضعیت فعلی: {status}\n\n"
            "روش ۱: فایل cookies.txt (فرمت Netscape، حداکثر ۵۱۲ کیلوبایت) رو مستقیم همین‌جا برای ربات بفرست.\n"
            "روش ۲: دستور /setcookies رو بفرست و بعد متن کوکی رو پیست کن.\n\n"
            "کوکی تو فقط برای دانلودهای خودت استفاده می‌شه و هیچ کاربر دیگه‌ای بهش دسترسی نداره.\n"
            "برای پاک کردن کوکی ذخیره‌شده: /clearcookies"
        ),
        "cookies_status_saved": "✅ کوکی شخصی تو ذخیره شده.",
        "cookies_status_none": "ℹ️ هنوز کوکی شخصی ذخیره نکردی.",
        "setcookies_prompt": "🍪 حالا متن کوکی (فرمت Netscape cookies.txt) رو همین‌جا پیست کن و بفرست، یا فایل cookies.txt رو ارسال کن.",
        "cookies_saved": "✅ کوکی تو ذخیره شد و فقط برای دانلودهای خودت استفاده می‌شه. حالا لینک رو دوباره بفرست.",
        "cookies_invalid": "❌ این محتوا فرمت معتبر Netscape cookies.txt نداره. لطفاً فایل یا متن خروجی افزونه‌هایی مثل «Get cookies.txt» رو بفرست.",
        "cookies_too_large": "❌ حجم فایل کوکی بیشتر از ۵۱۲ کیلوبایته.",
        "cookies_cleared": "🗑 کوکی شخصی تو پاک شد.",
        "cookies_none_to_clear": "ℹ️ کوکی شخصی ذخیره‌شده‌ای نداشتی.",
    },
    "en": {
        "start": (
            "Hi! 👋\n"
            "Send me a post or video link from Instagram, Threads, X (Twitter), YouTube, TikTok, SoundCloud, or any other supported site.\n\n"
            "I'll ask you:\n"
            "• Whether you want it as a *Video*, *Voice Note*, or *MP3 Audio*\n"
            "• For videos, which quality you prefer (480p, 720p, 1080p, or Original)\n\n"
            "💡 Files over Telegram's 50 MB limit are automatically compressed before sending.\n"
            "🌐 Switch language anytime using the buttons below or /lang."
        ),
        "help": (
            "📌 Quick Guide:\n"
            "1. Send any video or post link.\n"
            "2. Choose Video, Telegram Voice Note, or MP3 Audio from the buttons (SoundCloud: Voice Note or MP3).\n"
            "3. For videos, pick your preferred quality (480p, 720p, 1080p, or Original).\n"
            "4. Use /lang anytime to switch between Persian and English.\n"
            "5. Temporary files are deleted automatically right after sending.\n"
            "6. If a post is private or requires login, add your own cookies with /cookies; remove them with /clearcookies. 🦁☀️"
        ),
        "choose_lang": "🌐 Please choose your language:",
        "lang_updated": "✅ Language set to **English**.",
        "unauthorized": "⛔️ You don't have access to this bot.",
        "unauthorized_alert": "⛔️ Access denied.",
        "invalid_url": "Please send a valid link starting with http or https.",
        "choose_type": "How would you like to download this link?",
        "choose_type_audio": "🎧 This is a SoundCloud link. Do you want it as a Voice Note or an MP3 file?",
        "choose_quality": "🎬 Which video quality would you like?",
        "btn_video": "🎬 Video",
        "btn_voice": "🎙️ Voice Note",
        "btn_audio": "🎵 Audio (MP3)",
        "btn_cancel": "❌ Cancel",
        "btn_back": "🔙 Back",
        "btn_q_480": "📱 480p",
        "btn_q_720": "📺 720p",
        "btn_q_1080": "🎬 1080p",
        "btn_q_best": "✨ Original",
        "q_label_480": "480p",
        "q_label_720": "720p (HD)",
        "q_label_1080": "1080p (Full HD)",
        "q_label_best": "Original Quality",
        "not_your_button": "These buttons belong to another user's request.",
        "cancelled_alert": "Cancelled.",
        "cancelled_msg": "❌ Request cancelled.",
        "expired_alert": "This link has expired. Please send it again.",
        "expired_msg": "⌛️ Selection expired. Please send the link again.",
        "invalid_option": "Invalid option.",
        "starting_download": "Starting download...",
        "starting_audio": "Extracting audio...",
        "downloading_video": "⏳ Downloading video in {quality}... Please wait.",
        "downloading_voice": "⏳ Extracting audio and converting to a Telegram voice note...",
        "downloading_audio": "⏳ Extracting MP3 audio...",
        "compressing_video": "⚙️ Video is over 50 MB; compressing to fit Telegram's limit...",
        "compressing_audio": "⚙️ Audio is over 50 MB; compressing to fit Telegram's limit...",
        "still_too_large": "❌ Even after compression, the file still exceeds Telegram's 50 MB limit.",
        "uploading": "📤 Download complete! Uploading file...",
        "err_private": "❌ This post is private or requires login and cannot be downloaded without cookies.",
        "err_max_size": "❌ The source file is too large (over 500 MB) and was skipped.",
        "err_download_failed": "❌ Failed to download this link. Make sure the URL is valid and public.",
        "err_timeout": "❌ Processing or compression took too long and timed out.",
        "err_unexpected": "❌ An unexpected error occurred. Please try again.",
        "promo_caption": "Downloaded by @RadoSave_bot\nWe're here to make downloading from any platform effortless. Fast downloads, right here.",
        "err_photo_no_audio": "🖼 This post contains only photos and has no audio, so a voice message or MP3 can't be made. Please choose 🎬 Video to receive the photos.",
        "err_unavailable": "❌ Instagram does not show this post to visitors who aren't logged in (it was removed, is private, or is restricted).",
        "force_join_prompt": (
            "📢 To use this bot, you first need to join our channel {channel}.\n\n"
            "After joining, tap the '✅ I Joined' button."
        ),
        "btn_join_channel": "📢 Join Channel",
        "btn_check_join": "✅ I Joined",
        "force_join_not_yet": "You haven't joined the channel yet. Please join first, then tap 'I Joined' again.",
        "force_join_verified": "✅ Your membership is confirmed! Thanks for joining. 🦁☀️\n\nNow send me the link you want to download.",
        "cookies_help": (
            "🍪 Cookies for private posts or posts that require login 🦁☀️\n\n"
            "Current status: {status}\n\n"
            "Option 1: Send your cookies.txt file (Netscape format, max 512 KB) directly here in the chat.\n"
            "Option 2: Send /setcookies, then paste the cookie text.\n\n"
            "Your cookies are used only for your own downloads and are never shared with other users.\n"
            "To delete your saved cookies: /clearcookies"
        ),
        "cookies_status_saved": "✅ Your personal cookies are saved.",
        "cookies_status_none": "ℹ️ You haven't saved personal cookies yet.",
        "setcookies_prompt": "🍪 Now paste the cookie text (Netscape cookies.txt format) here, or send the cookies.txt file.",
        "cookies_saved": "✅ Your cookies are saved and will be used only for your own downloads. Now send the link again.",
        "cookies_invalid": "❌ This content is not a valid Netscape cookies.txt file. Please send the file or text exported by an extension such as \"Get cookies.txt\".",
        "cookies_too_large": "❌ The cookies file is larger than 512 KB.",
        "cookies_cleared": "🗑 Your personal cookies have been deleted.",
        "cookies_none_to_clear": "ℹ️ You had no saved personal cookies.",
    },
}


def t(lang: str, key: str, **kwargs: Any) -> str:
    table = STRINGS.get(lang, STRINGS[DEFAULT_LANG])
    text = table.get(key) or STRINGS[DEFAULT_LANG].get(key, key)
    return text.format(**kwargs) if kwargs else text
