@echo off
chcp 65001 >nul
cd /d "%~dp0"
if "%~1"=="" (
  echo Использование:
  echo   deploy_windows.bat status
  echo   deploy_windows.bat feature имя-фичи
  echo   deploy_windows.bat rollout [v1.0.1]
  echo   deploy_windows.bat pull
  echo   deploy_windows.bat rollback [v1.0.0] [--revert-main]
  echo.
  python scripts\git_deploy.py status
  pause
  exit /b 0
)
python scripts\git_deploy.py %*
if errorlevel 1 (
  echo.
  echo Команда завершилась с ошибкой.
  pause
  exit /b %errorlevel%
)
