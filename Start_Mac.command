#!/usr/bin/env zsh
set -euo pipefail
cd "${0:A:h}"

if [[ ! -x ".venv/bin/python" ]]; then
  echo "Окружение ещё не настроено — запускаю автоматический установщик..."
  exec ./Install_Mac.command
fi

if [[ ! -x "bin/ffmpeg" ]]; then
  echo "FFmpeg не найден в ./bin/ — докачиваю компоненты..."
  .venv/bin/python -m app.bootstrap || true
  xattr -cr bin 2>/dev/null || true
fi

PORT=8780
URL="http://127.0.0.1:${PORT}"
.venv/bin/python -m app.port_guard --port "${PORT}" || true
echo "Запускаю KadroPipeline на ${URL} ..."
(sleep 2; open "${URL}") &
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}"
