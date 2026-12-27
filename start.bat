@echo off
rem Pulse Planista + Ekstraktor PDF - start lokalny (fallback bez .exe)
rem Wymaga Pythona 3.12 z python.org (zaznacz "Add python.exe to PATH").
setlocal
cd /d %~dp0
if not exist .venv (
  py -3.12 -m venv .venv || python -m venv .venv
  .venv\Scripts\python -m pip install --upgrade pip
  .venv\Scripts\python -m pip install -r requirements-local.txt
)
.venv\Scripts\python local_app.py
endlocal
