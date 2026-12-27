#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ ! -d ".venv" ]]; then
  echo "Создаю виртуальное окружение Python..."
  python3 -m venv .venv
fi

source .venv/bin/activate
echo "Проверяю зависимости..."
python -m pip install --upgrade pip >/dev/null 2>&1 || true
python -m pip install -r requirements.txt

PORT=8780
URL="http://127.0.0.1:${PORT}"
echo "Запускаю KadroPipeline на ${URL} ..."
if command -v xdg-open >/dev/null 2>&1; then
  (sleep 2; xdg-open "${URL}") &
fi
exec python -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}"
