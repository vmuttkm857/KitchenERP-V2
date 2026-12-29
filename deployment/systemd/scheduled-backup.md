# Ubuntu 自動備份與網頁還原

排程仍由既有 systemd timer 呼叫現有腳本。保留時段、輸出目錄、Windows 拉檔規則與既有清理流程。腳本應保留原有 `--check`、互斥鎖 `.backup.lock`、失敗退出與歷史保護。完成預檢後，將同一把排程鎖內從建立時間戳到發布備份的區段，替換成以下呼叫。實際路徑及叢集 ID 必須由正式預檢取得。

```sh
cd /home/vmutt/KitchenERP-V2/backend
/home/vmutt/KitchenERP-V2/.venv/bin/python -B -m app.domains.data_backups.scheduled_backup \
  --output /home/vmutt/backups/postgresql \
  --state-root /var/lib/kitchenerp/backup-restore \
  --cluster-id '<已驗證的 PostgreSQL system identifier>'
```

正式腳本及其設定由 root 管理，由原有備份服務帳號執行。它利用原有服務環境中的 `DATABASE_URL`。應用角色需已獲允許執行 `pg_control_system()`，以及讀取全部應備份的資料。連線身分、叢集、資料庫擁有者、版本與必要資料表全部通過後才執行 pg_dump。完整解析封存後，以原定檔名原子發布。檔案內部的 TOC 保留實際來源資料庫名稱。

先暫停 timer 並等待既有備份結束，再初始化及切換程式。記錄原始腳本的路徑及校驗值。排程和新版 Backend 須使用同一個狀態目錄及 UNIX 使用者。`service.lock` 仍管理 Backend 的唯一程序。`restore-switch.lock` 是排程與還原共用的鎖，禁止更換正在使用的鎖檔。排程最多等待 30 秒。狀態檔異常或還原仍在復原中時，本次排程失敗並保留歷史。

明確指定 `--legacy` 只適用於尚未初始化且未啟用網頁還原的舊部署。切換回舊程式及固定資料庫腳本前，應在維護期間確認目前生效的資料庫及附件仍是原本的一對，並核對期間內的寫入。如果指標已改變，先保留並驗證現行資料庫及附件，再規劃相容的回復方式。
