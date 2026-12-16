@echo off
rem Controls the MacBridge agent on the Mac over SSH.
rem   restart-agent.bat            restart the agent
rem   restart-agent.bat status     also: start, stop, log, code
rem The Mac's address, user name and folder come from MacBridge's Settings
rem (open MacBridge and choose Settings); nothing needs editing here.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Run install-windows.bat first.
  pause
  exit /b 1
)
set PYGAME_HIDE_SUPPORT_PROMPT=1
set CMD=%1
if "%CMD%"=="" set CMD=restart
.venv\Scripts\python launcher.pyw --service %CMD%
pause
