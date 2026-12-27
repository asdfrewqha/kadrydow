#!/usr/bin/env zsh
set -euo pipefail
cd "${0:A:h}"

echo "=== KadroPipeline: автоматический установщик для macOS ==="
mkdir -p bin

find_python() {
  for cand in python3.12 python3.11 python3.10 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      if [[ "$cand" == "python3" && "$(command -v "$cand")" == "/usr/bin/python3" ]]; then
        if ! xcode-select -p >/dev/null 2>&1; then
          continue
        fi
      fi
      if "$cand" -c "import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
        echo "$cand"
        return 0
      fi
    fi
  done
  return 1
}

if PY_BIN=$(find_python); then
  if [[ ! -d ".venv" ]]; then
    echo "Создаю виртуальное окружение .venv через $PY_BIN ..."
    "$PY_BIN" -m venv .venv
  fi
  echo "Устанавливаю Python-зависимости..."
  .venv/bin/python -m pip install --upgrade pip >/dev/null 2>&1 || true
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python -m pip install --only-binary=:all: libtorrent >/dev/null 2>&1 || true
else
  echo "Python 3.10+ с модулем venv не найден. Скачиваю портативный uv + Python 3.12 в ./bin/ ..."
  if [[ ! -x "bin/uv" ]]; then
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$(pwd)/bin" sh
  fi
  ./bin/uv venv .venv --python 3.12
  ./bin/uv pip install --python .venv/bin/python -r requirements.txt
  ./bin/uv pip install --python .venv/bin/python --only-binary=:all: libtorrent >/dev/null 2>&1 || true
fi

echo "Загружаю FFmpeg, FFprobe и проверяю торрент-движок..."
.venv/bin/python -m app.bootstrap
if [[ -d "bin" ]]; then
  xattr -cr bin 2>/dev/null || true
fi

echo ""
echo "Установка завершена! Запускаю KadroPipeline..."
exec ./Start_Mac.command
