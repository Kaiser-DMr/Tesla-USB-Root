@echo off
setlocal
cd /d "%~dp0"

rem Tesla Car Tailscale - Windows launcher (starts the local UI and opens the Car Tailscale tab directly)

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 app.py --view car %*
  goto :done
)

where python >nul 2>nul
if %errorlevel%==0 (
  python app.py --view car %*
  goto :done
)

echo Python 3 was not found.
echo Please install Python 3.9+ from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during setup, then run this file again.
pause
exit /b 1

:done
if errorlevel 1 pause
