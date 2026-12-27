@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "CHECK_ONLY=0"
set "NO_START=0"
if /I "%~1"=="--check" set "CHECK_ONLY=1"
if /I "%~1"=="--no-start" set "NO_START=1"

echo === KadroPipeline: автоматический установщик для Windows ===
echo.

set "PY_CMD="

:try_py312
where py >nul 2>nul
if errorlevel 1 goto try_python
py -3.12 -c "import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if not errorlevel 1 set "PY_CMD=py -3.12"
if defined PY_CMD goto python_found

:try_py311
py -3.11 -c "import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if not errorlevel 1 set "PY_CMD=py -3.11"
if defined PY_CMD goto python_found

:try_python
where python >nul 2>nul
if errorlevel 1 goto try_py3_generic
python -c "import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if not errorlevel 1 set "PY_CMD=python"
if defined PY_CMD goto python_found

:try_py3_generic
where py >nul 2>nul
if errorlevel 1 goto python_check_done
py -3 -c "import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if not errorlevel 1 set "PY_CMD=py -3"

:python_found
:python_check_done
if "%CHECK_ONLY%"=="1" goto do_check_only
if defined PY_CMD goto use_system_python
goto use_uv

:do_check_only
if defined PY_CMD echo CHECK_OK: PY_CMD=%PY_CMD%
if not defined PY_CMD echo CHECK_OK: UV_NEEDED
exit /b 0

:use_uv
echo Python 3.10+ с модулем venv не найден. Скачиваю портативный uv + Python 3.12 в bin...
if not exist "bin" mkdir "bin"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; Invoke-WebRequest -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile 'bin\uv.zip'; Expand-Archive -Path 'bin\uv.zip' -DestinationPath 'bin\uv_tmp' -Force; Get-ChildItem -Path 'bin\uv_tmp' -Filter 'uv.exe' -Recurse | Copy-Item -Destination 'bin\uv.exe' -Force; Remove-Item -Recurse -Force 'bin\uv_tmp','bin\uv.zip'"
if not exist "bin\uv.exe" goto fail_uv
if not exist ".venv\Scripts\python.exe" echo Создаю изолированное окружение .venv на Python 3.12...
if not exist ".venv\Scripts\python.exe" "bin\uv.exe" venv .venv --python 3.12
if errorlevel 1 goto fail_venv
echo Устанавливаю Python-зависимости...
"bin\uv.exe" pip install --python ".venv\Scripts\python.exe" -r requirements.txt
if errorlevel 1 goto fail_deps
"bin\uv.exe" pip install --python ".venv\Scripts\python.exe" --only-binary=:all: libtorrent >nul 2>nul
goto bootstrap_bins

:use_system_python
echo Найден системный Python: %PY_CMD%
if not exist ".venv\Scripts\python.exe" echo Создаю виртуальное окружение .venv...
if not exist ".venv\Scripts\python.exe" %PY_CMD% -m venv .venv
if errorlevel 1 goto fail_venv
echo Устанавливаю Python-зависимости...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto fail_deps
".venv\Scripts\python.exe" -m pip install --only-binary=:all: libtorrent >nul 2>nul
goto bootstrap_bins

:bootstrap_bins
echo.
echo Загружаю/проверяю FFmpeg, FFprobe и aria2c в bin...
".venv\Scripts\python.exe" -m app.bootstrap
if errorlevel 1 goto fail_bootstrap
goto finish

:finish
echo.
echo Установка полностью завершена!
if "%NO_START%"=="1" exit /b 0
echo Запускаю KadroPipeline...
call "%~dp0Start_Windows.bat"
exit /b %errorlevel%

:fail_uv
echo ОШИБКА: не удалось скачать uv. Установите Python 3.11+ с python.org и повторите.
if "%NO_START%"=="0" pause
exit /b 1

:fail_venv
echo ОШИБКА: не удалось создать виртуальное окружение .venv.
if "%NO_START%"=="0" pause
exit /b 1

:fail_deps
echo ОШИБКА: не удалось установить зависимости из requirements.txt.
if "%NO_START%"=="0" pause
exit /b 1

:fail_bootstrap
echo.
echo ВНИМАНИЕ: часть компонентов не удалось скачать автоматически. Проверьте интернет/VPN.
if "%NO_START%"=="0" pause
exit /b 1
