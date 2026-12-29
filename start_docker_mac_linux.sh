#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v docker >/dev/null 2>&1; then
  echo "Ошибка: Docker не найден. Установите Docker Desktop / Docker Engine."
  exit 1
fi

if [[ ! -f ".env" && -f ".env.example" ]]; then
  cp .env.example .env
  echo "Создан файл .env из .env.example (при необходимости отредактируйте пути к дискам)."
fi

echo "Запускаю KadroPipeline в Docker Compose..."
docker compose up -d --build

PORT="8780"
if [[ -f ".env" ]]; then
  ENV_PORT="$(grep -E '^KADRO_PORT=' .env | tail -n1 | cut -d'=' -f2 | tr -d '\r ' || true)"
  if [[ -n "${ENV_PORT}" ]]; then
    PORT="${ENV_PORT}"
  fi
fi

URL="http://127.0.0.1:${PORT}"
echo "Готово! Web GUI доступен по адресу ${URL}"
if command -v open >/dev/null 2>&1; then
  open "${URL}" || true
elif command -v xdg-open >/dev/null 2>&1; then
  xdg-open "${URL}" || true
fi
