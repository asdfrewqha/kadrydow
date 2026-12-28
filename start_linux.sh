#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ ! -x ".venv/bin/python" ]]; then
  echo "Окружение ещё не настроено — запускаю автоматический установщик..."
  exec ./install_linux.sh
fi

if [[ ! -x "bin/ffmpeg" ]]; then
  echo "FFmpeg не найден в ./bin/ — докачиваю компоненты..."
  .venv/bin/python -m app.bootstrap || true
fi

PORT=8780
URL="http://127.0.0.1:${PORT}"
.venv/bin/python -m app.port_guard --port "${PORT}" || true
echo "Запускаю KadroPipeline на ${URL} ..."
if command -v xdg-open >/dev/null 2>&1; then
  (sleep 2; xdg-open "${URL}") &
fi
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}"
