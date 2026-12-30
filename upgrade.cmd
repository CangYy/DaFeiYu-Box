@echo off
setlocal
set "BOX_ROOT=%~dp0"
if "%BOX_ROOT:~-1%"=="\" set "BOX_ROOT=%BOX_ROOT:~0,-1%"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%BOX_ROOT%\upgrade.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [DaFeiYu-Box] Upgrade exited with code %RC%. Your userdata\ folder was NOT modified.
    pause
)
exit /b %RC%
