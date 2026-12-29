# 共用核心發布及本機驗收

前端頁面、FastAPI 管理員 API、ZIP／BACKUP 驗證、匯入前備份、暫存還原、資料庫／附件切換及復原位於同一套核心。Windows 與 Ubuntu 只各自提供本機連線、PostgreSQL 資料庫配置及啟動方式。沒有新的 Alembic revision。備份內容為明文，只接受經操作者核對來源的備份。管理員重新確認密碼後才執行覆蓋。

## Ubuntu 更新次序（尚未執行）

1. 取得授權後核對線上 Backend、前端資源、Alembic、PostgreSQL 主版本、資料庫編碼、locale、現有附件路徑及 Caddy 上傳限制。正式切換前，最終備份現行程式、設定、資料庫和附件，驗證完整性並保存回復路徑。維護時間內排空寫入。
2. 用同一 Commit 建置前後端。保留既有 systemd 程序及同源 Caddy 入口。新增功能採單 worker，跨程序以本機檔案鎖限制單一服務。除非已完成獨立暫存驗收，維持預設備份路由未啟用。
3. 在既有 PostgreSQL 建立專用的合成暫存資料庫與私有附件／狀態目錄，以另一個已確認空閒的 loopback HTTP 埠驗收兩種備份。核對版本、排序規則、圖片、約束及資料，並試驗還原失敗時的回復。測試建立與清除均須限定到此組暫存資料，禁止使用正式資料注入故障。
4. 準備 PostgreSQL 17 客戶端，設定既有應用 DSN 使用明確的 127.0.0.1 且無 libpq 覆蓋；應用角色維持非特權。另建單獨的 provisioner，僅給需要的 CREATEDB、應用角色 SET 及繼承權、pg_read_all_stats，並給 pg_control_system() 所需的 EXECUTE，禁止 superuser、CREATEROLE、replication 和 BYPASSRLS。獨立測試需確認該角色能建立、限制連線及清理專用暫存資料庫。保存讀到的叢集 system identifier，任何不符即停止。
5. 測試及授權後，以服務身分建立屬於該使用者、mode 0700 的備份狀態根目錄。在同樣的應用環境中執行 python -m app.domains.data_backups.initialize。初始化會確認主庫身分、Alembic、管理員及附件。採用 deployment/systemd/backup-restore.override.conf.example 與 backup-restore.env.example，將範例路徑替換為實際服務路徑。保持狀態與備份目錄獨立於前端及附件靜態存放區。
6. 核對代理送入的 Host、HTTPS scheme 與 CORS_ORIGINS 一致，只為備份上傳端點調整必要的 Caddy 大小限制。另以實際 Cloudflare 方案驗證入口大小限制及長操作。確認 Health／Ready、管理員路由、資源與既有備份排程後才解除維護。
7. 正式還原一旦成功切換，新資料庫與附件指標存於私有 state.json。回退時須把資料庫和附件作為一組，保留現有指標及兩份資料。使用原備份回復前先確認時間點後的變更，維護期間直接切回舊程式有可能連回初始資料庫。

現有資料庫自動備份排程仍使用原設定。正式發布前須另外核對：主動資料庫經網頁還原改名後，既有排程是否仍備份其實際資料。在未驗證排程可追蹤或未取得調整授權前，正式環境不宜啟用覆蓋還原。Caddy 及 Cloudflare 上傳限制參考各自的官方文件。

## 跨平台還原

支援的 PostgreSQL 17 組合為 UTF-8、libc、C 與 en_US.UTF-8（含 en_US.utf8 表示法）。接收端依原生 locale 建立空白暫存資料庫。ZIP 與 BACKUP 均比對結構，並以接收端可信結構和索引載入資料。完整 ZIP 同時核對原始資料指紋與附件。預覽會提示排序規則差異。

若接收端的排序規則版本過期、欄位或索引有不支援的指定 collation、重建索引或約束失敗，還原會被拒絕。跨 locale 時也會保守檢查使用預設 collation 的文字欄位，避免非 ASCII 大小寫比對規則改變搜尋或唯一性。兩端的顯示排序可以不同。BACKUP 的來源版本以 PostgreSQL 封存內可取得的資料為準。

## Windows 筆電

從同一份核准 Commit 建置 frontend/dist。Windows 初次安裝使用安裝版 Python 3.12、PostgreSQL 17 與獨立 Python .venv。可事先準備鎖定依賴及離線安裝來源。部署及使用方式見 deployment/windows_native/README.md。初始化只會使用新建私有資料目錄和專用 loopback 埠，日常以「啟動 KitchenERP.cmd」與「停止 KitchenERP.cmd」操作。實機與正式資料驗收另行授權。

## 工作區

整合工作樹是後續核心開發位置。保留 main 的既有修改、叫貨 UI 工作樹、Portable 分支及 Windows 原生試作副本。UI 與 Windows 原生試作工作區可停止新增核心功能，歷史成果、資料、腳本與回復檔案保留。
