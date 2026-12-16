@echo off
rem One-time setup on the PC. Double-click it: it installs what the viewer
rem needs, puts MacBridge on the Desktop and in the Start menu, and opens it.
setlocal
title MacBridge setup
cd /d "%~dp0"
set PYGAME_HIDE_SUPPORT_PROMPT=1
echo.
echo   MacBridge setup
echo   ---------------
echo.

set PY=
py -3 -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1 && set PY=py -3
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1 && set PY=python
if not defined PY goto nopython

echo   [1/3] Preparing MacBridge's own Python environment...
if not exist .venv\Scripts\python.exe %PY% -m venv .venv
if not exist .venv\Scripts\python.exe goto failed
echo   [2/3] Installing what the viewer needs (this can take a minute)...
.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements-pc.txt
if errorlevel 1 goto failed
echo   [3/3] Adding MacBridge to the Desktop and the Start menu...
.venv\Scripts\python launcher.pyw --install
if errorlevel 1 goto failed
echo.
echo   Done. From now on, start MacBridge from the Desktop or the Start menu.
if defined MACBRIDGE_NO_START exit /b 0
echo   Opening it now: it will look for your Mac and ask for its pairing code.
start "" .venv\Scripts\pythonw.exe launcher.pyw
timeout /t 5 >nul
exit /b 0

:nopython
echo   MacBridge needs Python 3.9 or newer, and it was not found on this PC.
echo.
where winget >nul 2>&1
if errorlevel 1 goto manual
choice /c YN /m "  Install Python now (from Microsoft's winget catalogue)"
if errorlevel 2 goto manual
winget install -e --id Python.Python.3.13 --scope user
if errorlevel 1 goto manual
echo.
echo   Python is installed. Close this window and run install-windows.bat again.
pause
exit /b 0

:manual
echo   Install Python from https://www.python.org/downloads/ and tick
echo   "Add python.exe to PATH" in its installer, then run this file again.
pause
exit /b 1

:failed
echo.
echo   Setup could not finish. The lines above say what went wrong.
echo   Check your internet connection and run this file again.
pause
exit /b 1
