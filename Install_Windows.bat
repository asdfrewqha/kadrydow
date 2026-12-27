@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === KadroPipeline: автоматический установщик для Windows ===
echo.

set "PY_CMD="
where py >nul 2>nul
if not errorlevel 1 (
  py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
  if not errorlevel 1 set "PY_CMD=py -3"
)

if "%PY_CMD%"=="" (
  where python >nul 2>nul
  if not errorlevel 1 (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY_CMD=python"
  )
)

if "%PY_CMD%"=="" (
  echo Python 3.10+ не найден. Скачиваю портативный uv + Python 3.12 в .\bin\ ...
  if not exist "bin" mkdir "bin"
  powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$ProgressPreference='SilentlyContinue'; Invoke-WebRequest -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile 'bin\uv.zip'; Expand-Archive -Path 'bin\uv.zip' -DestinationPath 'bin\uv_tmp' -Force; Get-ChildItem -Path 'bin\uv_tmp' -Filter 'uv.exe' -Recurse | Copy-Item -Destination 'bin\uv.exe' -Force; Remove-Item -Recurse -Force 'bin\uv_tmp','bin\uv.zip'"
  if not exist "bin\uv.exe" (
    echo ОШИБКА: не удалось скачать uv. Установите Python 3.11+ с https://www.python.org/ и повторите.
    pause
    exit /b 1
  )
  echo Создаю изолированное окружение .venv (Python 3.12)...
  "bin\uv.exe" venv .venv --python 3.12
  if errorlevel 1 (
    echo ОШИБКА создания .venv.
    pause
    exit /b 1
  )
  echo Устанавливаю Python-зависимости...
  "bin\uv.exe" pip install --python ".venv\Scripts\python.exe" -r requirements.txt
  "bin\uv.exe" pip install --python ".venv\Scripts\python.exe" --only-binary=:all: libtorrent >nul 2>nul
) else (
  if not exist ".venv\Scripts\python.exe" (
    echo Создаю виртуальное окружение .venv ...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
      echo ОШИБКА создания .venv.
      pause
      exit /b 1
    )
  )
  echo Устанавливаю Python-зависимости...
  ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 (
    echo ОШИБКА установки зависимостей из requirements.txt.
    pause
    exit /b 1
  )
  ".venv\Scripts\python.exe" -m pip install --only-binary=:all: libtorrent >nul 2>nul
)

echo.
echo Загружаю портативные FFmpeg, FFprobe и aria2c в .\bin\ ...
".venv\Scripts\python.exe" -m app.bootstrap
if errorlevel 1 (
  echo.
  echo ВНИМАНИЕ: часть компонентов не удалось скачать автоматически. Проверьте интернет/VPN.
  pause
  exit /b 1
)

echo.
echo Установка полностью завершена! Запускаю KadroPipeline...
call "%~dp0Start_Windows.bat"
