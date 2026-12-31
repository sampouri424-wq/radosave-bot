import re
import urllib.parse
from typing import Any

DEFAULT_LANG = "fa"
SUPPORTED_LANGS = {"fa", "en"}

STRINGS: dict[str, dict[str, str]] = {
    "fa": {
        'start': 'درود! 👋\nلینک پست یا ویدیو از اینستاگرام، تردز، توییتر (X)، یوتیوب، تیک\u200cتاک، ساندکلود (SoundCloud)، اسپاتیفای یا هر سایت دیگه رو بفرست.\n\nبعدش خودم ازت می\u200cپرسم:\n• به صورت *ویدیو* می\u200cخوایش یا *ویس / فایل صوتی*؟\n• اگر ویدیو بود، با چه کیفیتی (۳۶۰p یا کیفیت اصلی)؟\n\n💡 اگر حجم فایل بالای ۵۰ مگابایت باشه، خودکار فشرده\u200cش می\u200cکنم تا تو تلگرام ارسال بشه.\n🌐 برای تغییر زبان از دکمه\u200cهای زیر یا دستور /lang استفاده کن.',
        'help': '📌 راهنمای سریع:\n۱. لینک پست یا ویدیو رو بفرست.\n۲. از دکمه\u200cهای زیر پیام انتخاب کن که ویدیو می\u200cخوای، ویس تلگرام یا فایل MP3 (برای ساندکلود فقط ویس یا MP3).\n۳. برای ویدیو، کیفیت دلخواهت (۳۶۰p یا کیفیت اصلی) رو بزن.\n۴. با دستور /lang می\u200cتونی هر وقت خواستی زبان ربات رو بین فارسی و انگلیسی عوض کنی.\n۵. فایل\u200cهای موقت بلافاصله بعد از ارسال از سرور پاک می\u200cشن.\n۶. اگر پستی خصوصی بود یا ورود به حساب لازم داشت، با /cookies کوکی خودت رو اضافه کن؛ با /clearcookies پاکش کن. 🦁☀️',
        'choose_lang': 'درود! لطفاً زبان خود را انتخاب کنید:\n\nWelcome! Please select your language:',
        'lang_updated': '✅ زبان ربات روی **فارسی** تنظیم شد.',
        'unauthorized': '⛔️ دسترسی شما به این ربات فعال نیست.',
        'unauthorized_alert': '⛔️ دسترسی ندارید.',
        'unsupported_site': '⛔️ این سایت جزو پلتفرم‌های پشتیبانی‌شده نیست و پشتیبانی نمی‌شود.\nپلتفرم‌های پشتیبانی‌شده: اینستاگرام، تیک‌تاک، یوتیوب، تردز، ایکس (توییتر)، ساندکلود، اسپاتیفای، فیسبوک و پینترست.',
        'invalid_url': 'لطفاً یک لینک معتبر (شروع\u200cشده با http یا https) بفرست.',
        'choose_type': 'این لینک رو چطوری برات دانلود کنم؟',
        'choose_type_audio': '🎧 این لینک ساندکلوده. به صورت ویس تلگرام می\u200cخوایش یا فایل صوتی؟',
        'choose_quality': '🎬 ویدیو با چه کیفیتی دانلود بشه؟',
        'btn_video': '🎬 ویدیو',
        'btn_voice': '🎙️ ویس تلگرام',
        'btn_audio': '🎵 فایل صوتی (MP3)',
        'btn_subtitle': '🎬 اضافه کردن زیرنویس فارسی به ویدیو',
        'btn_subtitle_en': '🎬 اضافه کردن زیرنویس انگلیسی به ویدیوی فارسی (ترجمه)',
        'btn_cover': '🖼️ کاور ویدیو',
        'err_subtitle_audio_only': '❌ این لینک فقط فایل صوتی است. لطفاً لینک یا فایل ویدیو بفرستید.',
        'starting_subtitle': 'شروع ساخت زیرنویس فارسی...',
        'downloading_subtitle': '⏳ در حال دانلود ویدیو برای ساخت زیرنویس فارسی...',
        'sub_direct_prompt': '🎬 می‌خواهید برای این ویدیو زیرنویس فارسی بسازم؟',
        'sub_stage_extract': '🎧 در حال استخراج صدا از ویدیو...',
        'sub_stage_transcribe': '🎙️ در حال تبدیل گفتار به متن... ({pct}%)',
        'sub_stage_translate': '🌐 در حال ترجمه به فارسی... ({pct}%)',
        'sub_stage_burn': '🎬 در حال چسباندن زیرنویس فارسی روی ویدیو... ({pct}%)',
        'err_subtitle_admin_only': '⛔️ ابزار «اضافه کردن زیرنویس فارسی به ویدیو» فعلاً فقط برای ادمین فعال است.',
        'err_subtitle_no_audio': '❌ این فایل صدای قابل استخراج ندارد یا ویدیو نیست.',
        'err_subtitle_no_speech': '❌ گفتاری در این ویدیو تشخیص داده نشد تا زیرنویس شود.',
        'err_subtitle_too_big_direct': '❌ فایل ویدیوی ارسالی مستقیم بزرگ‌تر از ۲۰ مگابایت است. لطفاً لینک ویدیو را بفرستید.',
        'err_subtitle_failed': '❌ ساخت زیرنویس فارسی با خطا مواجه شد. لطفاً کمی بعد دوباره تلاش کنید.',
        'btn_cancel': '❌ لغو',
        'btn_back': '🔙 بازگشت',
        'btn_q_360': '📱 ۳۶۰p',
        'btn_q_720': '📺 ۷۲۰p',
        'btn_q_1080': '🎬 ۱۰۸۰p',
        'btn_q_best': '✨ کیفیت اصلی',
        'q_label_360': '۳۶۰p',
        'q_label_480': '۳۶۰p',
        'q_label_720': '۷۲۰p (HD)',
        'q_label_1080': '۱۰۸۰p (Full HD)',
        'q_label_best': 'اصلی',
        'q_label_144': '144p',
        'q_label_240': '240p',
        'q_label_1440': '1440p',
        'q_label_2160': '2160p',
        'not_your_button': 'این دکمه\u200cها برای پیام کاربر دیگه\u200cایه.',
        'cancelled_alert': 'لغو شد.',
        'cancelled_msg': '❌ درخواست لغو شد.',
        'expired_alert': 'مهلت این لینک تموم شده؛ دوباره بفرست.',
        'expired_msg': '⌛️ مهلت انتخاب تموم شد. لطفاً لینک رو دوباره بفرست.',
        'invalid_option': 'گزینه نامعتبر است.',
        'starting_download': 'شروع دانلود...',
        'starting_audio': 'شروع دانلود صدا...',
        'downloading_video': '⏳ در حال دانلود ویدیو با کیفیت {quality}... لطفاً کمی صبر کن.',
        'downloading_voice': '⏳ در حال استخراج صدا و تبدیل به ویس تلگرام...',
        'downloading_audio': '⏳ در حال استخراج فایل صوتی (MP3)...',
        'downloading_audio_soundcloud': '⏳ در حال دریافت فایل صوتی...',
        'btn_audio_soundcloud': '🎵 فایل صوتی',
        'compressing_video': '⚙️ حجم ویدیو بالای ۵۰ مگابایته؛ در حال فشرده\u200cسازی برای ارسال در تلگرام...',
        'compressing_audio': '⚙️ حجم صدا بالای ۵۰ مگابایته؛ در حال فشرده\u200cسازی برای ارسال در تلگرام...',
        'still_too_large': '❌ حتی بعد از فشرده\u200cسازی هم حجم فایل بیشتر از سقف ۵۰ مگابایتی تلگرام شد.',
        'uploading': '📤 دانلود تموم شد! در حال ارسال فایل...',
        'uploading_large': '📤 دانلود تموم شد! فایل حجیم است ({size} مگابایت)؛ در حال ارسال مستقیم با کیفیت اصلی...',
        'err_private': '❌ این پست خصوصی یا نیازمند ورود به حساب کاربریه و بدون کوکی قابل دانلود نیست.',
        'err_max_size': '❌ حجم فایل اصلی خیلی زیاده (بیشتر از ۵۰۰ مگابایت) و دانلودش متوقف شد.',
        'err_download_failed': '❌ متأسفانه دانلود این لینک ناموفق بود. مطمئن شو لینک درسته و پست عمومیه.',
        'err_drm': '❌ این محتوا توسط خود پلتفرم با قفل کپی‌رایت محافظت شده و قابل دانلود نیست.',
        'err_timeout': '❌ پردازش یا فشرده\u200cسازی فایل بیش از حد طول کشید و متوقف شد.',
        'err_unexpected': '❌ خطای غیرمنتظره\u200cای رخ داد. لطفاً دوباره امتحان کن.',
        'err_youtube_busy': '⏳ الان سرور دانلود {platform} کمی شلوغه؛ لطفاً ۲ تا ۳ دقیقه دیگه دوباره امتحان کن.',
        'err_download_busy': '⏳ الان سرور دانلود کمی شلوغه؛ لطفاً ۲ تا ۳ دقیقه دیگه دوباره امتحان کن.',
        'queued': '⏳ لینکت تو صف دانلود قرار گرفت (نفر {position} در صف).\nبه‌محض تموم شدن دانلود قبلی، خودکار شروع می‌شه.',
        'queue_full': '⏳ صف دانلود الان پره؛ لطفاً یکی دو دقیقه دیگه دوباره امتحان کن.',
        'download_busy_user': '⏳ دانلود قبلی‌ات هنوز تموم نشده. لطفاً صبر کن تا تموم بشه، بعد دوباره امتحان کن.',
        'queue_duplicate': '⏳ همین لینک با همین کیفیت الان در حال آماده‌شدنه؛ به‌محض آماده شدن، خودکار برات ارسال می‌شه.',
        'promo_caption': 'دانلود شده توسط @RadoSave_bot\nما اینجاییم تا دانلودتو از هر پلتفرمی راحت کنیم. هرچی بخوای سریع دانلود کن، همین\u200cجا.',
        'auto_delete_notice': '⚠️ لطفاً این پست رو در Saved Messages ذخیره کنید؛ تا ۳ دقیقه دیگه حذف می‌شود.',
        'err_photo_no_audio': '🖼 این پست فقط عکس است و صدایی ندارد، بنابراین ویس یا MP3 برایش ساخته نمی\u200cشود. لطفاً گزینه\u200cی 🎬 ویدیو را بزن تا عکس\u200cها برایت فرستاده شوند.',
        'err_unavailable': '❌ این پست در اینستاگرام برای بازدید بدون ورود به حساب نمایش داده نمی\u200cشود (حذف شده، خصوصی یا محدود است).',
        'force_join_prompt': '📢 برای دریافت فایل، اول باید عضو کانال {channel} بشی.\n\nبعد از عضویت، دکمه «✅ بررسی عضویت» رو بزن تا دانلودت خودکار شروع بشه.',
        'btn_join_channel': '📢 عضویت در کانال',
        'btn_check_join': '✅ بررسی عضویت',
        'force_join_not_yet': 'هنوز عضو کانال {channel} نشدی. اول عضو کانال شو، بعد دوباره «✅ بررسی عضویت» رو بزن.',
        'force_join_verified': '✅ عضویتت تأیید شد! ممنون که همراه ما هستی. 🦁☀️',
        'cookies_help': '🍪 کوکی برای پست\u200cهای خصوصی یا نیازمند ورود 🦁☀️\n\nوضعیت فعلی: {status}\n\nروش ۱: فایل cookies.txt (فرمت Netscape، حداکثر ۵۱۲ کیلوبایت) رو مستقیم همین\u200cجا برای ربات بفرست.\nروش ۲: دستور /setcookies رو بفرست و بعد متن کوکی رو پیست کن.\n\nکوکی تو فقط برای دانلودهای خودت استفاده می\u200cشه و هیچ کاربر دیگه\u200cای بهش دسترسی نداره.\nبرای پاک کردن کوکی ذخیره\u200cشده: /clearcookies',
        'cookies_status_saved': '✅ کوکی شخصی تو ذخیره شده.',
        'cookies_status_none': 'ℹ️ هنوز کوکی شخصی ذخیره نکردی.',
        'setcookies_prompt': '🍪 حالا متن کوکی (فرمت Netscape cookies.txt) رو همین\u200cجا پیست کن و بفرست، یا فایل cookies.txt رو ارسال کن.',
        'cookies_saved': '✅ کوکی تو ذخیره شد و فقط برای دانلودهای خودت استفاده می\u200cشه. حالا لینک رو دوباره بفرست.',
        'cookies_invalid': '❌ این محتوا فرمت معتبر Netscape cookies.txt نداره. لطفاً فایل یا متن خروجی افزونه\u200cهایی مثل «Get cookies.txt» رو بفرست.',
        'cookies_too_large': '❌ حجم فایل کوکی بیشتر از ۵۱۲ کیلوبایته.',
        'cookies_cleared': '🗑 کوکی شخصی تو پاک شد.',
        'cookies_none_to_clear': 'ℹ️ کوکی شخصی ذخیره\u200cشده\u200cای نداشتی.',
        'btn_support': '🎫 پشتیبانی',
        'support_prompt': '🎫 پشتیبانی\n\nپیامت رو همین‌جا بنویس و بفرست. می‌تونی اسکرین‌شات، عکس، ویدیو یا ویس هم بفرستی.\nپیامت مستقیم برای پشتیبانی فرستاده می‌شه و جواب همین‌جا به دستت می‌رسه.\n\nبرای خروج، دکمه بازگشت یا لغو رو بزن.',
        'support_sent': '✅ پیام پشتیبانی شما ارسال شد.\nبه‌زودی پاسخ همین‌جا برات فرستاده می‌شه. 🦁☀️',
        'support_failed': '❌ ارسال پیام پشتیبانی ناموفق بود. لطفاً کمی بعد دوباره تلاش کن.',
        'support_reply_prefix': '📩 پاسخ پشتیبانی:',
        'platform_menu': 'درود! برای دانلود کدوم پلتفرم رو می\u200cخوای؟',
        'btn_change_lang': '🌐 تغییر زبان',
        'btn_back_menu': '⬅️ بازگشت',
        'send_link_prompt': '{platform} انتخاب شد.\nلطفاً لینک پست یا موزیک رو بفرست:',
        'pending_starting': '✅ عضویتت تأیید شد! دانلودت شروع شد...',
        'plat_instagram': '📸 اینستاگرام',
        'plat_tiktok': '🎵 تیک\u200cتاک',
        'plat_youtube': '▶️ یوتیوب',
        'plat_threads': '🧵 تردز',
        'plat_x': '𝕏 ایکس (توییتر)',
        'plat_soundcloud': '☁️ ساندکلود',
        'plat_spotify': '🎧 اسپاتیفای',
        'plat_facebook': '📘 فیسبوک',
        'plat_pinterest': '📌 پینترست',
        'send_link_prompt_pinterest': '📌 پینترست انتخاب شد.\nلطفاً لینک پین پینترست (عکس، GIF یا ویدیو) رو بفرست تا مستقیم برات دانلودش کنم:',
        'pinterest_starting': '📌 در حال دانلود از پینترست... لطفاً کمی صبر کن.',
        'story_starting': '📸 در حال دانلود استوری اینستاگرام... لطفاً کمی صبر کن.',
        'err_story_unavailable': '❌ این استوری در دسترس نیست. استوری‌ها بعد از ۲۴ ساعت منقضی می‌شوند یا ممکن است حذف شده باشند. فقط استوری حساب‌های عمومی قابل دانلود است.',
        'err_story_private': '🔒 این حساب خصوصی است. فقط استوری حساب‌های عمومی قابل دانلود است.',
        'err_story_highlight': '❌ دانلود هایلایت اینستاگرام فعلاً پشتیبانی نمی‌شود. لطفاً لینک خود استوری را بفرست.',
        'choose_type_spotify': '🎧 این لینک اسپاتیفایه. به صورت ویس تلگرام می‌خوایش یا فایل MP3؟',
        'err_spotify_unsupported': '🎧 در حال حاضر فقط دانلود تک‌آهنگ‌های اسپاتیفای پشتیبانی می‌شه؛ لطفاً لینک مستقیم خودِ آهنگ (track) رو بفرست.',
        'err_spotify_not_found': '❌ این آهنگ اسپاتیفای پیدا نشد یا نسخهٔ قابل دانلودی ازش در دسترس نیست. لطفاً لینک مستقیم خودِ آهنگ رو بررسی کن و دوباره بفرست.',
    },
    "en": {
        'start': "Hi! 👋\nSend me a post or video link from Instagram, Threads, X (Twitter), YouTube, TikTok, SoundCloud, Spotify, or any other supported site.\n\nI'll ask you:\n• Whether you want it as a *Video*, *Voice Note*, or *MP3 Audio*\n• For videos, which quality you prefer (360p or Original)\n\n💡 Files over Telegram's 50 MB limit are automatically compressed before sending.\n🌐 Switch language anytime using the buttons below or /lang.",
        'help': '📌 Quick Guide:\n1. Send any video or post link.\n2. Choose Video, Telegram Voice Note, or MP3 Audio from the buttons (SoundCloud: Voice Note or MP3).\n3. For videos, pick your preferred quality (360p or Original).\n4. Use /lang anytime to switch between Persian and English.\n5. Temporary files are deleted automatically right after sending.\n6. If a post is private or requires login, add your own cookies with /cookies; remove them with /clearcookies. 🦁☀️',
        'choose_lang': 'درود! لطفاً زبان خود را انتخاب کنید:\n\nWelcome! Please select your language:',
        'lang_updated': '✅ Language set to **English**.',
        'unauthorized': "⛔️ You don't have access to this bot.",
        'unauthorized_alert': '⛔️ Access denied.',
        'unsupported_site': "⛔️ This site isn't one of the supported platforms and isn't supported.\nSupported platforms: Instagram, TikTok, YouTube, Threads, X (Twitter), SoundCloud, Spotify, Facebook and Pinterest.",
        'invalid_url': 'Please send a valid link starting with http or https.',
        'choose_type': 'How would you like to download this link?',
        'choose_type_audio': '🎧 This is a SoundCloud link. Do you want it as a Voice Note or an audio file?',
        'choose_quality': '🎬 Which video quality would you like?',
        'btn_video': '🎬 Video',
        'btn_voice': '🎙️ Voice Note',
        'btn_audio': '🎵 Audio (MP3)',
        'btn_subtitle': '🎬 اضافه کردن زیرنویس فارسی به ویدیو',
        'btn_subtitle_en': '🎬 اضافه کردن زیرنویس انگلیسی به ویدیوی فارسی (ترجمه)',
        'btn_cover': '🖼️ Video Cover',
        'err_subtitle_audio_only': '❌ This link is audio only. Please send a video link or a video file.',
        'starting_subtitle': 'Starting Persian subtitles...',
        'downloading_subtitle': '⏳ Downloading video for Persian subtitles...',
        'sub_direct_prompt': '🎬 Would you like Persian subtitles added to this video?',
        'sub_stage_extract': '🎧 Extracting audio from video...',
        'sub_stage_transcribe': '🎙️ Transcribing speech... ({pct}%)',
        'sub_stage_translate': '🌐 Translating to Persian... ({pct}%)',
        'sub_stage_burn': '🎬 Burning Persian subtitles into video... ({pct}%)',
        'err_subtitle_admin_only': '⛔️ The Persian subtitles tool is currently admin-only.',
        'err_subtitle_no_audio': '❌ This file has no audio track or is not a video.',
        'err_subtitle_no_speech': '❌ No speech was detected in this video.',
        'err_subtitle_too_big_direct': '❌ Direct video files over 20 MB cannot be downloaded via Bot API. Please send a link instead.',
        'err_subtitle_failed': '❌ Failed to generate Persian subtitles. Please try again shortly.',
        'btn_cancel': '❌ Cancel',
        'btn_back': '🔙 Back',
        'btn_q_360': '📱 360p',
        'btn_q_720': '📺 720p',
        'btn_q_1080': '🎬 1080p',
        'btn_q_best': '✨ Original',
        'q_label_360': '360p',
        'q_label_480': '360p',
        'q_label_720': '720p (HD)',
        'q_label_1080': '1080p (Full HD)',
        'q_label_best': 'Original Quality',
        'q_label_144': '144p',
        'q_label_240': '240p',
        'q_label_1440': '1440p',
        'q_label_2160': '2160p',
        'not_your_button': "These buttons belong to another user's request.",
        'cancelled_alert': 'Cancelled.',
        'cancelled_msg': '❌ Request cancelled.',
        'expired_alert': 'This link has expired. Please send it again.',
        'expired_msg': '⌛️ Selection expired. Please send the link again.',
        'invalid_option': 'Invalid option.',
        'starting_download': 'Starting download...',
        'starting_audio': 'Extracting audio...',
        'downloading_video': '⏳ Downloading video in {quality}... Please wait.',
        'downloading_voice': '⏳ Extracting audio and converting to a Telegram voice note...',
        'downloading_audio': '⏳ Extracting MP3 audio...',
        'downloading_audio_soundcloud': '⏳ Fetching audio...',
        'btn_audio_soundcloud': '🎵 Audio file',
        'compressing_video': "⚙️ Video is over 50 MB; compressing to fit Telegram's limit...",
        'compressing_audio': "⚙️ Audio is over 50 MB; compressing to fit Telegram's limit...",
        'still_too_large': "❌ Even after compression, the file still exceeds Telegram's 50 MB limit.",
        'uploading': '📤 Download complete! Uploading file...',
        'uploading_large': '📤 Download complete! Large file ({size} MB); uploading directly in original quality...',
        'err_private': '❌ This post is private or requires login and cannot be downloaded without cookies.',
        'err_max_size': '❌ The source file is too large (over 500 MB) and was skipped.',
        'err_download_failed': '❌ Failed to download this link. Make sure the URL is valid and public.',
        'err_drm': '❌ This content is copyright-protected by the platform and cannot be downloaded.',
        'err_timeout': '❌ Processing or compression took too long and timed out.',
        'err_unexpected': '❌ An unexpected error occurred. Please try again.',
        'err_youtube_busy': '⏳ The {platform} download server is a bit busy right now. Please try again in 2–3 minutes.',
        'err_download_busy': '⏳ The download server is a bit busy right now. Please try again in 2–3 minutes.',
        'queued': '⏳ Your link is in the download queue (position #{position}).\nIt will start automatically as soon as the current download finishes.',
        'queue_full': '⏳ The download queue is currently full. Please try again in a minute or two.',
        'download_busy_user': "⏳ Your previous download isn't finished yet. Please wait until it finishes, then try again.",
        'queue_duplicate': '⏳ This same link and quality is already being prepared; it will be sent to you automatically as soon as it is ready.',
        'promo_caption': "Downloaded by @RadoSave_bot\nWe're here to make downloading from any platform effortless. Fast downloads, right here.",
        'auto_delete_notice': "⚠️ Please save this post to your Saved Messages because it will be automatically deleted in 3 minutes.",
        'err_photo_no_audio': "🖼 This post contains only photos and has no audio, so a voice message or MP3 can't be made. Please choose 🎬 Video to receive the photos.",
        'err_unavailable': "❌ Instagram does not show this post to visitors who aren't logged in (it was removed, is private, or is restricted).",
        'force_join_prompt': '📢 To receive your file, please join our channel {channel} first.\n\nAfter joining, tap «✅ Check Membership» and your download will start automatically.',
        'btn_join_channel': '📢 Join Channel',
        'btn_check_join': '✅ Check Membership',
        'force_join_not_yet': "You haven't joined {channel} yet. Please join first, then tap «✅ Check Membership» again.",
        'force_join_verified': '✅ Your membership is confirmed! Thanks for joining. 🦁☀️',
        'cookies_help': '🍪 Cookies for private posts or posts that require login 🦁☀️\n\nCurrent status: {status}\n\nOption 1: Send your cookies.txt file (Netscape format, max 512 KB) directly here in the chat.\nOption 2: Send /setcookies, then paste the cookie text.\n\nYour cookies are used only for your own downloads and are never shared with other users.\nTo delete your saved cookies: /clearcookies',
        'cookies_status_saved': '✅ Your personal cookies are saved.',
        'cookies_status_none': "ℹ️ You haven't saved personal cookies yet.",
        'setcookies_prompt': '🍪 Now paste the cookie text (Netscape cookies.txt format) here, or send the cookies.txt file.',
        'cookies_saved': '✅ Your cookies are saved and will be used only for your own downloads. Now send the link again.',
        'cookies_invalid': '❌ This content is not a valid Netscape cookies.txt file. Please send the file or text exported by an extension such as "Get cookies.txt".',
        'cookies_too_large': '❌ The cookies file is larger than 512 KB.',
        'cookies_cleared': '🗑 Your personal cookies have been deleted.',
        'cookies_none_to_clear': 'ℹ️ You had no saved personal cookies.',
        'btn_support': '🎫 Support',
        'support_prompt': '🎫 Support\n\nWrite your message here and send it. You can also send a screenshot, photo, video or voice message.\nYour message goes straight to support, and the reply will arrive here.\n\nTo exit, tap Back or Cancel.',
        'support_sent': '✅ Your support ticket has been sent.\nWe will reply here as soon as possible.',
        'support_failed': '❌ Could not send your support message. Please try again a little later.',
        'support_reply_prefix': '📩 Support reply:',
        'platform_menu': 'Which platform would you like to download from?',
        'btn_change_lang': '🌐 Change Language',
        'btn_back_menu': '⬅️ Back',
        'send_link_prompt': '{platform} selected.\nPlease send the link:',
        'pending_starting': '✅ Membership confirmed! Your download has started...',
        'plat_instagram': '📸 Instagram',
        'plat_tiktok': '🎵 TikTok',
        'plat_youtube': '▶️ YouTube',
        'plat_threads': '🧵 Threads',
        'plat_x': '𝕏 X (Twitter)',
        'plat_soundcloud': '☁️ SoundCloud',
        'plat_spotify': '🎧 Spotify',
        'plat_facebook': '📘 Facebook',
        'plat_pinterest': '📌 Pinterest',
        'send_link_prompt_pinterest': '📌 Pinterest selected.\nPlease send the Pinterest pin link (photo, GIF or video) and I will download it for you directly:',
        'pinterest_starting': '📌 Downloading from Pinterest... Please wait.',
        'story_starting': '📸 Downloading the Instagram story... Please wait.',
        'err_story_unavailable': "❌ This story isn't available. Stories expire after 24 hours or may have been deleted. Only stories from public accounts can be downloaded.",
        'err_story_private': '🔒 This account is private. Only stories from public accounts can be downloaded.',
        'err_story_highlight': '❌ Downloading Instagram highlights is not supported yet. Please send the link of the story itself.',
        'choose_type_spotify': '🎧 This is a Spotify link. Do you want it as a Voice Note or an MP3 file?',
        'err_spotify_unsupported': '🎧 Currently only single Spotify tracks are supported. Please send a direct track link.',
        'err_spotify_not_found': '❌ This Spotify track could not be found or no downloadable version is available. Please check the direct track link and try again.',
    },
}


def t(lang: str, key: str, **kwargs: Any) -> str:
    table = STRINGS.get(lang, STRINGS[DEFAULT_LANG])
    text = table.get(key) or STRINGS[DEFAULT_LANG].get(key, key)
    return text.format(**kwargs) if kwargs else text


# ---------- پیام «سرور شلوغ» با نام پلتفرم اصلی لینک کاربر ----------
_BUSY_PLATFORM_NAMES = {
    "spotify": {"fa": "اسپاتیفای", "en": "Spotify"},
    "youtube": {"fa": "یوتیوب", "en": "YouTube"},
    "instagram": {"fa": "اینستاگرام", "en": "Instagram"},
    "twitter": {"fa": "ایکس (توییتر)", "en": "X (Twitter)"},
    "soundcloud": {"fa": "ساندکلود", "en": "SoundCloud"},
    "tiktok": {"fa": "تیک‌تاک", "en": "TikTok"},
    "threads": {"fa": "تردز", "en": "Threads"},
    "facebook": {"fa": "فیسبوک", "en": "Facebook"},
    "pinterest": {"fa": "پینترست", "en": "Pinterest"},
}


def platform_key_for_url(url: str) -> str:
    """پلتفرم لینکی که خود کاربر فرستاده (نه لینک واسط داخلی مثل یوتیوب برای اسپاتیفای)."""
    url = (url or "").strip()
    if not url:
        return ""
    if url.lower().startswith("spotify:"):
        return "spotify"
    try:
        host = (urllib.parse.urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
    except ValueError:
        return ""
    host = host[4:] if host.startswith("www.") else host

    def is_(domain: str) -> bool:
        return host == domain or host.endswith("." + domain)

    if is_("spotify.com") or is_("spotify.link") or is_("spotify.app.link"):
        return "spotify"
    if is_("youtube.com") or is_("youtu.be") or is_("youtube-nocookie.com"):
        return "youtube"
    if is_("instagram.com") or is_("instagr.am") or is_("ddinstagram.com") or is_("kkinstagram.com"):
        return "instagram"
    if is_("x.com") or is_("twitter.com") or is_("t.co") or is_("fxtwitter.com") or is_("vxtwitter.com") or is_("fixvx.com"):
        return "twitter"
    if is_("soundcloud.com"):
        return "soundcloud"
    if is_("tiktok.com"):
        return "tiktok"
    if is_("threads.net") or is_("threads.com"):
        return "threads"
    if is_("facebook.com") or is_("fb.watch") or is_("fb.com") or is_("fb.me"):
        return "facebook"
    if host == "pin.it" or re.search(r"(?:^|\.)pinterest\.(?:[a-z]{2,3}|co\.[a-z]{2}|com\.[a-z]{2})$", host):
        return "pinterest"
    return ""


def busy_message(lang: str, url: str = "") -> str:
    """پیام مؤدبانهٔ «سرور شلوغ» با نام پلتفرم لینک اصلی کاربر؛ اگر پلتفرم نامشخص بود، پیام عمومی."""
    lang = lang if lang in STRINGS else DEFAULT_LANG
    key = platform_key_for_url(url)
    if not key:
        return t(lang, "err_download_busy")
    name = _BUSY_PLATFORM_NAMES[key].get(lang) or _BUSY_PLATFORM_NAMES[key]["en"]
    return t(lang, "err_youtube_busy", platform=name)


# ---------- کپشن فایل‌های تحویلی به کاربر: کپشن تبلیغاتی + یادآوری حذف خودکار ۳ دقیقه‌ای ----------
TELEGRAM_CAPTION_LIMIT = 1024  # سقف طول کپشن رسانه در تلگرام


def archive_caption(lang: str) -> str:
    """کپشن تمیز کانال آرشیو خصوصی (بدون یادآوری حذف خودکار)."""
    return t(lang, "promo_caption")


def user_delivery_caption(lang: str) -> str:
    """کپشن فایل‌هایی که به چت کاربر فرستاده می‌شوند: کپشن تبلیغاتی + یادآوری ذخیره در Saved Messages.

    همیشه زیر سقف ۱۰۲۴ کاراکتری کپشن تلگرام می‌ماند (در صورت نیاز فقط بخش تبلیغاتی کوتاه می‌شود).
    """
    base = t(lang, "promo_caption")
    notice = t(lang, "auto_delete_notice")
    combined = f"{base}\n\n{notice}"
    if len(combined) <= TELEGRAM_CAPTION_LIMIT:
        return combined
    room = TELEGRAM_CAPTION_LIMIT - len(notice) - 2
    if room <= 0:
        return notice[:TELEGRAM_CAPTION_LIMIT]
    return f"{base[:room].rstrip()}\n\n{notice}"
