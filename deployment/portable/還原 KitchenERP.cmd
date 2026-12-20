@echo off
setlocal
chcp 65001 >nul
"%~dp0runtime\python\python.exe" -I -B -X utf8 -u "%~dp0app\portable_backup.py" restore %*
set "result=%errorlevel%"
pause
exit /b %result%
