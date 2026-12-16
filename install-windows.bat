@echo off
rem One-time setup on the PC: installs what the viewer needs and puts a
rem MacBridge shortcut on the Desktop and in the Start menu.
cd /d "%~dp0"
if not exist .venv py -3 -m venv .venv
.venv\Scripts\python -m pip install -q -r requirements-pc.txt
.venv\Scripts\python launcher.pyw --install
echo MacBridge is installed. Start it from the Desktop or the Start menu.
pause
