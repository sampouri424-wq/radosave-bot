FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates libfribidi0 tesseract-ocr tesseract-ocr-heb tesseract-ocr-eng tesseract-ocr-ara tesseract-ocr-fas \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Node برای حل چالش‌های JS یوتیوب در yt-dlp (حداقل نسخه ۲۲ لازم است؛ nodejs دبیان ۱۳ نسخه ۲۰ است).
# nodejs-wheel-binaries همراه yt-dlp[default] نصب می‌شود و Node 24 دارد؛ آن را روی PATH می‌گذاریم.
RUN NODE_BIN="$(python -c 'import pathlib, nodejs_wheel; print(pathlib.Path(nodejs_wheel.__file__).resolve().parent / "bin" / "node")')" \
    && ln -sf "$NODE_BIN" /usr/local/bin/node \
    && node --version

# سرور PO Token یوتیوب (bgutil-ytdlp-pot-provider 2.0.2، حالت HTTP روی 127.0.0.1:4416).
# فقط برای ساخت (npm ci + tsc) از npm رسمی Node 24 استفاده می‌شود و بعد پاک می‌شود؛
# در زمان اجرا همان Node 24 بسته‌ی nodejs-wheel روی PATH استفاده می‌شود.
COPY pot-provider /opt/bgutil-pot-provider
RUN python -c "import urllib.request; urllib.request.urlretrieve('https://nodejs.org/dist/v24.19.0/node-v24.19.0-linux-x64.tar.gz', '/tmp/node-build.tar.gz')"     && python -c "import tarfile; tarfile.open('/tmp/node-build.tar.gz').extractall('/tmp/node-build-x')"     && mv /tmp/node-build-x/node-v24.19.0-linux-x64 /tmp/node-build     && cd /opt/bgutil-pot-provider/server     && PATH="/tmp/node-build/bin:$PATH" npm ci --no-audit --no-fund     && PATH="/tmp/node-build/bin:$PATH" npx tsc     && PATH="/tmp/node-build/bin:$PATH" npm prune --omit=dev --no-audit --no-fund     && rm -rf src types tsconfig.json /tmp/node-build /tmp/node-build-x /tmp/node-build.tar.gz /root/.npm     && test -f build/main.js     && node --version     && du -sh /opt/bgutil-pot-provider/server

COPY bot.py .
COPY app ./app
COPY start.sh .
RUN chmod +x /app/start.sh && mkdir -p /app/data && chmod 777 /app/data

EXPOSE 7860

CMD ["/app/start.sh"]
