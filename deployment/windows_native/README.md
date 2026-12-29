# KitchenERP Windows 原生測試版

本機測試版以 debe6b440ca47912dc4d53ef7a752d382fe44682 為基線。正式前端資源由 FastAPI 同源提供。FastAPI 綁定 127.0.0.1:8176，專用 PostgreSQL 17 預設使用 127.0.0.1:55436。啟動與停止只控制本份實例。

## 在這台 Windows 使用已驗收的合成資料

桌面預覽需使用一般 Windows 帳號。首次可在隔離合成實例建立自己知道密碼的測試帳號。輸入的密碼不會顯示。

```powershell
$root = 'C:\Users\vmutt\KitchenERP-WindowsNative-Dev'
$env:KITCHENERP_WINDOWS_INSTANCE = Join-Path $root 'synthetic-instance-02'
$native = Join-Path $root 'source\deployment\windows_native'
& "$root\.venv\Scripts\python.exe" -B -X utf8 "$native\preview_admin.py"
& "$native\啟動 KitchenERP.cmd"
```

開啟 http://127.0.0.1:8176 。登入後可查看合成菜單、叫貨調整、圖片及採購。在叫貨調整選「合成四日瀏覽器驗收」可試整週、三日和單日。

使用完畢，在同一個 PowerShell 視窗執行 `& "$native\停止 KitchenERP.cmd"`。下次開啟新的 PowerShell 視窗時，先設定同一個 KITCHENERP_WINDOWS_INSTANCE，再執行啟動。建立帳號只需一次。

## 筆電安裝規劃

1. 在院方核准後安裝 Windows Python 3.12 和 PostgreSQL 17。若安裝工具要求管理員權限，交由有權限的人員操作。既有 PostgreSQL 服務維持原設定。
2. 從同一份確認的原始碼建立隔離的 Python .venv。在 source 目錄執行 python -m venv .venv，再用 .venv 的 Python 執行 pip install .\backend。先使用鎖定的 pnpm 依賴產出 frontend/dist。日常啟停只需要 Python、PostgreSQL 和已建置的 dist。
3. 用一般 Windows 帳號，在 source 目錄執行下列指令。程式會在 LOCALAPPDATA 下建立私人目錄、初始化全新 PostgreSQL、建立應用角色、執行 Alembic 並詢問新的 KitchenERP 管理員帳密。若路徑或連接埠已被使用，先核對原因再選擇新實例。

```powershell
& '.\.venv\Scripts\python.exe' -I -B '.\deployment\windows_native\manage.py' initialize
& '.\deployment\windows_native\啟動 KitchenERP.cmd'

```
4. 使用 停止 KitchenERP.cmd 安全排空並停止本機實例。保留 instance.json、postgresql、media 和 backups 於該使用者的私人目錄。筆電安裝尚需實機驗收。

## 網頁 ZIP 備份及覆蓋還原

初始化後，管理員可下載含資料庫、圖片及附件的完整 ZIP，並可上傳相容的舊 ZIP 重複還原。操作前先驗證內容與版本，還原前自動保留目前版本，再以經驗證的暫存資料庫及附件一起切換。只在操作期間暫時維護。請參閱工作區的 Windows-Backup-Preview.md 。

ZIP 是明文，請只從可信來源取得。系統內部校驗完整性，無須手動輸入雜湊或設定跨設備權限。兩個正式環境日後各自可編輯，匯入會覆蓋目的端資料，不合併兩端修改。舊 .zip.gpg 留在原處，現行自動備份排程維持原樣。
