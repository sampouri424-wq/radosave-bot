FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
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

COPY bot.py .
COPY app ./app

RUN mkdir -p /app/data && chmod 777 /app/data

EXPOSE 7860

CMD ["python", "bot.py"]
