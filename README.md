---
title: RadoSave Telegram Downloader Bot
emoji: 📥
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# RadoSave Telegram Downloader Bot (`@RadoSave_bot`)

Bilingual (Persian / English) Telegram downloader bot powered by `python-telegram-bot`, `yt-dlp`, and `ffmpeg`.

## Environment Variables (Secrets)
- `TELEGRAM_BOT_TOKEN` (required): Bot token from `@BotFather`
- `MAX_CONCURRENT_DOWNLOADS` (optional, default `3`)
- `ALLOWED_USER_IDS` (optional): Comma-separated Telegram user IDs
- `COOKIES_FILE` (optional): Path to Netscape `cookies.txt`
- COOKIES_TXT_B64 (optional): base64-encoded Netscape cookies.txt, used when COOKIES_FILE is not set
- REQUIRED_CHANNEL (optional): e.g. @RadoClub for forced channel join

Users can also send their own private cookies.txt to the bot, or use /setcookies; /clearcookies deletes it.
