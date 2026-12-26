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
