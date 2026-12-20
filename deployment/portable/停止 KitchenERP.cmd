@echo off
setlocal
chcp 65001 >nul
if not exist "%~dp0runtime\python\python.exe" (
  echo 找不到內附執行檔，無法確認已停止。請保持裝置連接。
  pause
  exit /b 1
)
"%~dp0runtime\python\python.exe" -I -B -X utf8 -u "%~dp0app\portable_launcher.py" stop
set "portable_exit=%errorlevel%"
if not "%portable_exit%"=="0" echo 尚未確認安全停止。請保持裝置連接並查看上方訊息。
if not "%~1"=="--no-pause" pause
exit /b %portable_exit%
