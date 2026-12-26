#!/bin/sh
# سرور PO Token یوتیوب (bgutil) را فقط روی localhost بالا می‌آورد، بعد ربات را اجرا می‌کند.
# اگر سرور PO Token از کار بیفتد، ربات بدون آن به کار ادامه می‌دهد.
POT_DIR="${BGUTIL_POT_DIR:-/opt/bgutil-pot-provider/server}"
POT_PORT="${BGUTIL_POT_PORT:-4416}"

if [ "${BGUTIL_POT_DISABLED:-}" != "1" ] && [ -f "$POT_DIR/build/main.js" ]; then
  (
    cd "$POT_DIR" || exit 0
    while true; do
      node --max-old-space-size=192 build/main.js --host 127.0.0.1 --port "$POT_PORT"
      echo "bgutil PO Token server exited; restarting in 5s" >&2
      sleep 5
    done
  ) &
  echo "bgutil PO Token server starting on 127.0.0.1:$POT_PORT"
else
  echo "bgutil PO Token server not started (disabled or build missing)"
fi

exec python bot.py
