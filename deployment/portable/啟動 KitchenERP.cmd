@echo off
setlocal
chcp 65001 >nul
if not exist "%~dp0runtime\python\python.exe" (
  echo 找不到內附執行檔。請重新複製完整的 KitchenERP 資料夾。
  pause
  exit /b 1
)
"%~dp0runtime\python\python.exe" -I -B -X utf8 -u "%~dp0app\portable_launcher.py" start %*
set "portable_exit=%errorlevel%"
if not "%portable_exit%"=="0" (
  echo KitchenERP 未完成啟動或執行。請查看上方訊息及 logs 資料夾。
  if not "%~1"=="--no-browser" if not "%~1"=="--no-pause" pause
)
exit /b %portable_exit%
