@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

if "%~1"=="" goto show_help
goto run_cmd

:show_help
echo Использование:
echo   deploy_windows.bat status
echo   deploy_windows.bat feature имя-фичи
echo   deploy_windows.bat rollout [v2.1.1]
echo   deploy_windows.bat pull
echo   deploy_windows.bat rollback [v2.1.0] [--revert-main]
echo.
python scripts\git_deploy.py status
pause
exit /b 0

:run_cmd
python scripts\git_deploy.py %*
if errorlevel 1 goto cmd_failed
exit /b 0

:cmd_failed
echo.
echo Команда завершилась с ошибкой.
pause
exit /b 1
