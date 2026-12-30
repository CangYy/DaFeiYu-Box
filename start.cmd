@echo off
setlocal
set "BOX_ROOT=%~dp0"
if "%BOX_ROOT:~-1%"=="\" set "BOX_ROOT=%BOX_ROOT:~0,-1%"
set "DAFEIYU_BOX_ROOT=%BOX_ROOT%"
set "PYTHONPATH=%BOX_ROOT%"
set "PYTHONUTF8=1"

if exist "%BOX_ROOT%\runtime\python\Scripts\python.exe" (
    set "PY_EXE=%BOX_ROOT%\runtime\python\Scripts\python.exe"
    goto :run_launcher
)
if exist "%BOX_ROOT%\runtime\python\python.exe" (
    set "PY_EXE=%BOX_ROOT%\runtime\python\python.exe"
    goto :run_launcher
)

where python >nul 2>nul
if not errorlevel 1 (
    python -c "import fastapi, uvicorn, pydantic, yaml, httpx, psutil" >nul 2>nul
    if not errorlevel 1 (
        set "PY_EXE=python"
        goto :run_launcher
    )
)

echo [DaFeiYu-Box] First-time run detected (runtime\python not initialized).
echo [DaFeiYu-Box] Starting zero-preinstall uv installer (no system Python required)...
call "%BOX_ROOT%\install.cmd"
if errorlevel 1 exit /b %ERRORLEVEL%

if exist "%BOX_ROOT%\runtime\python\Scripts\python.exe" (
    set "PY_EXE=%BOX_ROOT%\runtime\python\Scripts\python.exe"
) else (
    echo [DaFeiYu-Box] Installation did not produce runtime\python. Please run install.cmd manually.
    pause
    exit /b 1
)

:run_launcher
"%PY_EXE%" -m engine.launcher.app_launcher %*
endlocal
