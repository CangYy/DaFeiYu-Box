@echo off
setlocal
set "BOX_ROOT=%~dp0"
if "%BOX_ROOT:~-1%"=="\" set "BOX_ROOT=%BOX_ROOT:~0,-1%"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%BOX_ROOT%\install.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [DaFeiYu-Box] Installer exited with code %RC%. Please inspect the log above.
    pause
)
exit /b %RC%
