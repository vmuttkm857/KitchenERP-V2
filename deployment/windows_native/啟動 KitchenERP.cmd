@echo off
setlocal
set "KE_PYTHON=%~dp0..\..\.venv\Scripts\python.exe"
if not exist "%KE_PYTHON%" set "KE_PYTHON=%~dp0..\..\..\.venv\Scripts\python.exe"
if not exist "%KE_PYTHON%" (
  echo KitchenERP Python environment is missing.
  exit /b 1
)
"%KE_PYTHON%" -I -B "%~dp0manage.py" start %*
exit /b %errorlevel%
