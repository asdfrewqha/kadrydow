#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Ensure Docker Desktop / OrbStack / Homebrew binaries are visible when launched from macOS Finder
export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.docker/bin:/Applications/Docker.app/Contents/Resources/bin:/Applications/OrbStack.app/Contents/MacOS/xbin:${PATH}"

ACTION="up"
CHECK_ONLY=0
NO_BROWSER=0
FORCE_REBUILD=0
for arg in "$@"; do
  case "${arg}" in
    --check) CHECK_ONLY=1 ;;
    --no-browser) NO_BROWSER=1 ;;
    --rebuild) FORCE_REBUILD=1 ;;
    stop|down) ACTION="down" ;;
  esac
done

if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  bash -n "${BASH_SOURCE[0]}"
  echo "CHECK_OK: start_docker_mac_linux.sh syntax valid"
  exit 0
fi

OS_NAME="$(uname -s)"
OVERRIDE_FILE="docker-compose.linux.yml"
if [[ "${OS_NAME}" == "Darwin" ]]; then
  OVERRIDE_FILE="docker-compose.mac.yml"
  if command -v xattr >/dev/null 2>&1; then
    xattr -cr Start_Mac.command start_docker_mac_linux.sh deploy_mac_linux.sh 2>/dev/null || true
  fi
fi

ensure_docker_running() {
  if ! command -v docker >/dev/null 2>&1; then
    if [[ "${OS_NAME}" == "Darwin" ]]; then
      echo "Ошибка: Docker не найден."
      echo "Установите Docker Desktop (https://www.docker.com/products/docker-desktop/) или OrbStack (https://orbstack.dev/)."
    else
      echo "Ошибка: Docker не найден. Установите Docker Engine / Docker Desktop."
    fi
    exit 1
  fi

  if docker info >/dev/null 2>&1; then
    return 0
  fi

  if [[ "${OS_NAME}" == "Darwin" ]]; then
    APP_NAME=""
    if [[ -d "/Applications/OrbStack.app" || -d "${HOME}/Applications/OrbStack.app" ]]; then
      APP_NAME="OrbStack"
    elif [[ -d "/Applications/Docker.app" || -d "${HOME}/Applications/Docker.app" ]]; then
      APP_NAME="Docker"
    fi

    if [[ -n "${APP_NAME}" ]]; then
      echo "${APP_NAME} не запущен — запускаю автоматически..."
      open -g -a "${APP_NAME}" || true
      echo -n "Ожидаю готовности Docker"
      for _ in $(seq 1 90); do
        if docker info >/dev/null 2>&1; then
          echo " — готово!"
          return 0
        fi
        echo -n "."
        sleep 1
      done
      echo ""
      echo "Ошибка: ${APP_NAME} не успел запуститься за 90 секунд. Дождитесь старта приложения и повторите запуск."
      exit 1
    fi
  fi

  echo "Ошибка: Docker установлен, но демон не запущен. Запустите Docker и повторите."
  exit 1
}

ensure_docker_running

if [[ "${ACTION}" == "down" ]]; then
  echo "Останавливаю KadroPipeline (${OVERRIDE_FILE})..."
  docker compose -f docker-compose.yml -f "${OVERRIDE_FILE}" down
  echo "Готово! Все 4 контейнера остановлены."
  exit 0
fi

# Create data dir under host user so Docker does not create it owned by root
mkdir -p data

if [[ ! -f ".env" && -f ".env.example" ]]; then
  cp .env.example .env
  echo "Создан файл .env из .env.example."
fi

PORT="8780"
if [[ -f ".env" ]]; then
  ENV_PORT="$(grep -E '^KADRO_PORT=' .env | tail -n1 | cut -d'=' -f2 | tr -d '\r ' || true)"
  if [[ -n "${ENV_PORT}" ]]; then
    PORT="${ENV_PORT}"
  fi
fi

# Warn cleanly if another process occupies the target port before web container starts
WEB_RUNNING="$(docker compose -f docker-compose.yml -f "${OVERRIDE_FILE}" ps --services --status running 2>/dev/null | grep -x "web" || true)"
if [[ -z "${WEB_RUNNING}" ]] && command -v lsof >/dev/null 2>&1; then
  if lsof -nP -iTCP:"${PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "Ошибка: порт ${PORT} уже занят другим приложением."
    echo "Освободите порт ${PORT} или измените KADRO_PORT в файле .env."
    exit 1
  fi
fi

if command -v git >/dev/null 2>&1 && [[ -d ".git" ]]; then
  export KADRO_GIT_BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo docker)"
  export KADRO_GIT_COMMIT="$(git rev-parse --short HEAD 2>/dev/null || echo local)"
  export KADRO_GIT_TAG="$(git describe --tags --abbrev=0 2>/dev/null || echo v3.1.0)"
fi

if [[ "${FORCE_REBUILD}" -eq 1 ]]; then
  echo "Выполняю чистую пересборку KadroPipeline (${OVERRIDE_FILE})..."
  docker builder prune -af
  docker compose -f docker-compose.yml -f "${OVERRIDE_FILE}" build --no-cache --pull
  docker compose -f docker-compose.yml -f "${OVERRIDE_FILE}" up -d --remove-orphans
else
  echo "Запускаю KadroPipeline в Docker Compose (${OVERRIDE_FILE}, порт ${PORT})..."
  if ! docker compose -f docker-compose.yml -f "${OVERRIDE_FILE}" up -d --build --remove-orphans; then
    echo "Первая сборка завершилась ошибкой. Очищаю кэш BuildKit и пробую чистую пересборку..."
    docker builder prune -af
    docker compose -f docker-compose.yml -f "${OVERRIDE_FILE}" build --no-cache --pull
    docker compose -f docker-compose.yml -f "${OVERRIDE_FILE}" up -d --remove-orphans
  fi
fi

URL="http://127.0.0.1:${PORT}"
echo "Ожидаю готовности Web GUI на ${URL} ..."
READY=0
for _ in $(seq 1 45); do
  if command -v curl >/dev/null 2>&1 && curl -fsS "${URL}/api/system/status" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 1
done
if [[ "${READY}" -eq 1 ]]; then
  echo "Готово! Web GUI доступен по адресу ${URL}"
else
  echo "Внимание: сервис ещё запускается. Проверьте статус: docker compose -f docker-compose.yml -f ${OVERRIDE_FILE} ps"
fi

if [[ "${NO_BROWSER}" -eq 0 ]]; then
  if command -v open >/dev/null 2>&1; then
    open "${URL}" || true
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "${URL}" || true
  fi
fi
