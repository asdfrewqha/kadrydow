@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

if /I "%~1"=="--check" goto check_ok
if not exist ".venv\Scripts\python.exe" goto need_install
if not exist "bin\ffmpeg.exe" goto need_ffmpeg
goto run_server

:check_ok
echo CHECK_OK: Start_Windows.bat syntax valid
exit /b 0

:need_install
echo Окружение ещё не настроено — запускаю автоматический установщик...
call "%~dp0Install_Windows.bat"
exit /b %errorlevel%

:need_ffmpeg
echo FFmpeg не найден в bin — докачиваю компоненты...
".venv\Scripts\python.exe" -m app.bootstrap
goto run_server

:run_server
call ".venv\Scripts\activate.bat"
set "PORT=8780"
set "URL=http://127.0.0.1:%PORT%"
python -m app.port_guard --port %PORT%
echo Запускаю KadroPipeline на %URL% ...
start "" cmd /c "timeout /t 2 >nul & start %URL%"
python -m uvicorn app.main:app --host 127.0.0.1 --port %PORT%
if errorlevel 1 pause
