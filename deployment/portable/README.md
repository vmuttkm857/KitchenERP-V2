# KitchenERP Windows Portable

Windows x64。使用可讀寫的 NTFS 與 ASCII 資料夾路徑。首次雙擊「啟動 KitchenERP.cmd」，在本機視窗完成管理員設定。使用完畢雙擊「停止 KitchenERP.cmd」，待資料庫確認停止再退出裝置。請妥善保管本機帳密。

程式使用獨立的迴路資料庫及本機 HTTP。資料庫、圖片與實例設定分別保存在 `data/postgresql`、`data/media` 及 `data/private`。只有在確認正常停止後才執行「備份 KitchenERP.cmd」。以同一程式包執行「還原 KitchenERP.cmd」會建立獨立還原副本。備份及相容版本須一併保留。

## 建置與校驗

`build.py build` 使用完整 Commit SHA、原始 Git Repository、經校驗的 Runtime 目錄和全新輸出路徑。正式模式從 Commit 匯出程式與封裝工具，使用鎖定版本的 pnpm CLI 與 frozen lockfile。預設離線，可指定 `--store-dir`；明確加上 `--online` 才允許套件下載。須提供 `--pnpm-entry` 指向 pnpm 的 JavaScript CLI 入口。

開發模式另用 `--development-source` 指向從同一基線匯出的隔離工作副本。可選 `--offline-modules` 讀取與鎖檔和套件清單一致的既有依賴，不會寫入該來源。開發模式一律標為非正式發布。執行 `build.py verify <package>` 核對未啟動的原始發布包。首次啟動後產生的資料不屬於發布檔校驗範圍。

Runtime 須符合 `runtime-lock.json` 中的版本與完整檔案樹校驗值。Phase 2 使用先前由本機 Windows 安裝檔擷取的 PostgreSQL 來源。Runtime 來源及授權紀錄見 `config`。對外發布前應另外確認再散布授權與可取得的上游校驗。

封裝時排除 CPython 的 `Lib/test` 測試套件及其憑證樣本。桌面驗收可用封裝內的 Python 執行來源目錄中的 `acceptance.py run <package>`，測試程式會建立一份獨立副本及合成帳號。首次互動式管理員提示與預設瀏覽器開啟另行人工驗收。
