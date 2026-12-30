@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

if /I "%~1"=="--check" goto check_ok
where docker >nul 2>nul
if errorlevel 1 goto no_docker
if not exist ".env" goto copy_env
goto run_compose

:check_ok
echo CHECK_OK: Start_Docker_Windows.bat syntax valid
exit /b 0

:no_docker
echo Ошибка: Docker Desktop не найден. Установите Docker Desktop и повторите запуск.
pause
exit /b 1

:copy_env
copy /Y ".env.example" ".env" >nul
echo Создан файл .env из .env.example.
goto run_compose

:run_compose
echo Запускаю KadroPipeline в Docker Compose (с доступом к дискам хоста)...
docker compose -f docker-compose.yml -f docker-compose.windows.yml up -d --build --remove-orphans
if errorlevel 1 goto compose_err
echo Готово! Открываю http://127.0.0.1:8780 ...
start "" "http://127.0.0.1:8780"
exit /b 0

:compose_err
echo Ошибка запуска Docker Compose. Проверьте, что Docker Desktop запущен.
pause
exit /b 1
