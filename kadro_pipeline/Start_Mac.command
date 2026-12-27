#!/usr/bin/env zsh
set -euo pipefail
cd "${0:A:h}"

if [[ ! -d ".venv" ]]; then
  echo "Создаю виртуальное окружение Python..."
  python3 -m venv .venv
fi

source .venv/bin/activate
echo "Проверяю зависимости..."
python -m pip install --upgrade pip >/dev/null 2>&1 || true
python -m pip install -r requirements.txt

# On Apple Silicon Macs, reuse sibling Kadroteka bundled FFmpeg if present
if [[ "$(uname -m)" == "arm64" && -d "../Kadroteka/Runtime/media" ]]; then
  export PATH="$(pwd)/../Kadroteka/Runtime/media:$PATH"
  export DYLD_LIBRARY_PATH="$(pwd)/../Kadroteka/Runtime/media:${DYLD_LIBRARY_PATH:-}"
fi

PORT=8780
URL="http://127.0.0.1:${PORT}"
echo "Запускаю KadroPipeline на ${URL} ..."
(sleep 2; open "${URL}") &
exec python -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}"
