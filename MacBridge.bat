@echo off
cd /d "%~dp0"
if not exist .venv (
  py -3 -m venv .venv
  .venv\Scripts\python -m pip install -q -r requirements-pc.txt
)
.venv\Scripts\python -c "import av, numpy" 2>nul || .venv\Scripts\python -m pip install -q -r requirements-pc.txt
.venv\Scripts\python client.py %*
if errorlevel 1 pause
