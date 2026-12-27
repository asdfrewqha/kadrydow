@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Окружение ещё не настроено — запускаю автоматический установщик...
  call "%~dp0Install_Windows.bat"
  exit /b %errorlevel%
)

if not exist "bin\ffmpeg.exe" (
  echo FFmpeg не найден в .\bin\ — докачиваю компоненты...
  ".venv\Scripts\python.exe" -m app.bootstrap
)

call ".venv\Scripts\activate.bat"
set PORT=8780
set URL=http://127.0.0.1:%PORT%
echo Запускаю KadroPipeline на %URL% ...
start "" cmd /c "timeout /t 2 >nul & start %URL%"
python -m uvicorn app.main:app --host 127.0.0.1 --port %PORT%
pause
