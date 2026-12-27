@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Создаю виртуальное окружение Python...
  python -m venv .venv
  if errorlevel 1 (
    echo Не найден Python 3.11+. Установите Python с python.org и повторите запуск.
    pause
    exit /b 1
  )
)

call ".venv\Scripts\activate.bat"
echo Проверяю зависимости...
python -m pip install -r requirements.txt

set PORT=8780
set URL=http://127.0.0.1:%PORT%
echo Запускаю KadroPipeline на %URL% ...
start "" cmd /c "timeout /t 2 >nul & start %URL%"
python -m uvicorn app.main:app --host 127.0.0.1 --port %PORT%
pause
