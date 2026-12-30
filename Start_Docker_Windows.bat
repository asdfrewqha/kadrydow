@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "ACTION=up"
set "NO_BROWSER=0"
set "FORCE_REBUILD=0"
:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--check" goto check_ok
if /I "%~1"=="--no-browser" set "NO_BROWSER=1"
if /I "%~1"=="--rebuild" set "FORCE_REBUILD=1"
if /I "%~1"=="stop" set "ACTION=down"
if /I "%~1"=="down" set "ACTION=down"
shift
goto parse_args
:args_done

where docker >nul 2>nul
if errorlevel 1 goto no_docker
docker info >nul 2>nul
if errorlevel 1 goto docker_not_running

if "%ACTION%"=="down" (
  echo Останавливаю KadroPipeline ^(4 контейнера^)...
  docker compose -f docker-compose.yml -f docker-compose.windows.yml down
  if errorlevel 1 goto compose_err
  echo Готово! Все 4 контейнера остановлены.
  exit /b 0
)

if not exist ".env" if exist ".env.example" (
  copy /Y ".env.example" ".env" >nul
  echo Создан файл .env из .env.example.
)

set "KADRO_PORT=8780"
if exist ".env" (
  for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if /I "%%A"=="KADRO_PORT" set "KADRO_PORT=%%B"
  )
)
set "KADRO_PORT=%KADRO_PORT: =%"
if "%KADRO_PORT%"=="" set "KADRO_PORT=8780"

where git >nul 2>nul
if not errorlevel 1 (
  for /f "delims=" %%G in ('git rev-parse --abbrev-ref HEAD 2^>nul') do set "KADRO_GIT_BRANCH=%%G"
  for /f "delims=" %%G in ('git rev-parse --short HEAD 2^>nul') do set "KADRO_GIT_COMMIT=%%G"
  for /f "delims=" %%G in ('git describe --tags --abbrev=0 2^>nul') do set "KADRO_GIT_TAG=%%G"
)

if "%FORCE_REBUILD%"=="1" goto do_clean_rebuild

echo Запускаю KadroPipeline в Docker Compose (4 контейнера, порт %KADRO_PORT%)...
docker compose -f docker-compose.yml -f docker-compose.windows.yml up -d --build --remove-orphans
if not errorlevel 1 goto wait_ready

echo.
echo Первая сборка завершилась ошибкой. Очищаю кэш BuildKit и пробую чистую пересборку...
:do_clean_rebuild
docker builder prune -af
docker compose -f docker-compose.yml -f docker-compose.windows.yml build --no-cache --pull
if errorlevel 1 goto compose_err
docker compose -f docker-compose.yml -f docker-compose.windows.yml up -d --remove-orphans
if errorlevel 1 goto compose_err

:wait_ready
echo Ожидаю готовности Web GUI на http://127.0.0.1:%KADRO_PORT% ...
powershell -NoProfile -Command "$url='http://127.0.0.1:%KADRO_PORT%/api/system/status'; $ok=$false; for ($i=0; $i -lt 45; $i++) { try { $r = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 2; if ($r.StatusCode -eq 200) { $ok=$true; break } } catch {}; Start-Sleep -Seconds 1 }; if (-not $ok) { exit 1 }" >nul 2>nul
if errorlevel 1 (
  echo Внимание: сервис ещё запускается. Проверьте статус: docker compose -f docker-compose.yml -f docker-compose.windows.yml ps
) else (
  echo Готово! KadroPipeline запущен: http://127.0.0.1:%KADRO_PORT%
)
if "%NO_BROWSER%"=="0" start "" "http://127.0.0.1:%KADRO_PORT%"
exit /b 0

:check_ok
echo CHECK_OK: Start_Docker_Windows.bat syntax valid
exit /b 0

:no_docker
echo Ошибка: Docker Desktop не найден. Установите Docker Desktop и повторите запуск.
pause
exit /b 1

:docker_not_running
echo Ошибка: Docker Desktop установлен, но не запущен. Запустите Docker Desktop и повторите.
pause
exit /b 1

:compose_err
echo Ошибка запуска Docker Compose. Проверьте вывод выше и состояние Docker Desktop.
pause
exit /b 1
