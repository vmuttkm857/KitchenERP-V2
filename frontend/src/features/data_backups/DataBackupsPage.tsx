import './dataBackups.css'
import { useEffect, useState } from 'react'
import { apiDownload, apiRequest } from '../../api/client'
import { useAuth } from '../../auth/AuthContext'
import { PageHeader } from '../../components/ui/Page'

type Entry = { id: string; date: string; source: string; kind: string; size: number; verified: boolean; missing_media: number }
type BackupStatus = { history: Entry[]; missing_media: number }
type Preview = { id: string; source: string; created: string | null; revision: string; compatible: boolean; format: 'zip' | 'backup'; postgres_version?: string; locale_changed?: boolean; size: number; missing_media: number }
type Confirmation = { label: string; warning: string; path: string; download?: boolean; missing?: number }

const base = '/data-backups'
const kinds: Record<string, string> = { manual: '手動備份', handoff: '資料移交', pre_import: '匯入前', pre_restore: '還原前' }
const date = (value: string) => new Date(value).toLocaleString('zh-TW')

export function DataBackupsPage() {
  const { logout } = useAuth()
  const [status, setStatus] = useState<BackupStatus>()
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [file, setFile] = useState<File>()
  const [preview, setPreview] = useState<Preview>()
  const [confirmation, setConfirmation] = useState<Confirmation>()
  const [password, setPassword] = useState('')
  const [acknowledged, setAcknowledged] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    apiRequest<BackupStatus>(base + '/status', { signal: controller.signal }).then(setStatus)
      .catch(() => { if (!controller.signal.aborted) setError('目前無法讀取備份狀態。') })
    return () => controller.abort()
  }, [])

  async function perform(label: string, task: () => Promise<void>) {
    setBusy(label)
    setError('')
    setMessage('')
    try { await task() }
    catch (cause) { setError(cause instanceof Error ? cause.message : '備份作業失敗。') }
    finally { setBusy('') }
  }

  function select(next?: File) {
    setFile(next)
    setPreview(undefined)
  }

  function requestExport() {
    setConfirmation({ label: '下載完整備份', warning: '', path: base + '/export', download: true })
  }

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!confirmation || !password || busy || (confirmation.missing && !acknowledged)) return
    const intent = confirmation
    await perform(intent.label + '中…', async () => {
      const result = await apiRequest<{ id?: string; restart_login?: boolean }>(intent.path, {
        method: 'POST', body: JSON.stringify({ password, acknowledge_missing: acknowledged }),
      })
      setConfirmation(undefined)
      setAcknowledged(false)
      setPassword('')
      if (result.restart_login) {
        // The data switch invalidates the old server-side session and access key.
        await logout()
        return
      }
      setStatus(await apiRequest<BackupStatus>(base + '/status'))
      if (intent.download && result.id) await apiDownload(base + '/history/' + result.id + '/download')
      setPreview(undefined)
      setMessage('備份已驗證並保存。')
    })
    setPassword('')
  }

  return <section className="data-backups">
    <PageHeader title="資料備份與還原" description="下載完整 ZIP 備份、匯入資料及還原歷史版本。" />
    {busy && <p role="status">{busy}</p>}
    {message && <p role="status">{message}</p>}
    {error && <p role="alert" className="error">{error}</p>}
    {!!status?.missing_media && <p role="status">目前資料庫仍有 {status.missing_media} 項圖片或附件缺少，完整 ZIP 下載須等缺少項目補齊。</p>}

    <section className="backup-panel">
      <h2>下載完整備份</h2>
      <button disabled={!!busy || !status} onClick={requestExport}>下載完整備份</button>
    </section>

    <section className="backup-panel">
      <h2>上傳並匯入備份</h2>
      <div onDragOver={event => event.preventDefault()} onDrop={event => {
        event.preventDefault()
        if (!busy) select(event.dataTransfer.files[0])
      }}>
        <label>選擇或拖曳 ZIP 或 BACKUP <input type="file" accept=".zip,.backup,application/zip" disabled={!!busy}
          onChange={event => select(event.target.files?.[0])} /></label>
      </div>
      {file && <p>{file.name}</p>}
      <button disabled={!file || !!busy} onClick={() => {
        if (!file) return
        setPreview(undefined)
        void perform('正在驗證備份…', async () => setPreview(await apiRequest<Preview>(base + '/upload', {
          method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' },
        })))
      }}>驗證備份</button>
      {preview && <div>
        <p>格式：{preview.format === 'backup' ? 'PostgreSQL BACKUP' : '完整 ZIP'}，備份日期：{preview.created ? (preview.format === 'backup' ? preview.created + '（來源時間）' : date(preview.created)) : '未提供'}</p>
        <p>資料版本：{preview.revision}{preview.postgres_version && <>，PostgreSQL {preview.postgres_version}</>}，大小：{Math.ceil(preview.size / 1024)} KB</p>
        {preview.locale_changed && <p>來源與接收端的排序規則不同。還原會使用接收端規則並驗證索引及資料限制。</p>}
        {preview.format === 'backup' && <p>僅還原資料庫，接收端現有圖片及附件會保留。缺少的引用：{preview.missing_media} 項。</p>}
        <button disabled={!!busy} onClick={() => setConfirmation({
          label: '確認匯入',
          warning: preview.format === 'backup'
            ? '這份 BACKUP 會覆蓋資料庫，現有圖片及附件會保留。請只使用可信來源的備份。'
            : '這份 ZIP 會覆蓋目前資料及圖片。請只使用可信來源的備份。',
          missing: preview.missing_media,
          path: base + '/uploads/' + preview.id + '/import',
        })}>開始匯入</button>
      </div>}
    </section>

    <section className="backup-panel">
      <h2>歷史還原點</h2>
      {!status?.history.length && <p>目前沒有歷史備份。</p>}
      {status?.history.map(item => <div key={item.id} className="backup-history-row">
        <span>{date(item.date)} · {item.source} · {kinds[item.kind] ?? item.kind} · {Math.ceil(item.size / 1024)} KB · {item.verified ? '已驗證' : '未驗證'}{!!item.missing_media && <> · 缺少 {item.missing_media} 項附件</>}</span>
        <button className="secondary" disabled={!!busy} onClick={() => void perform('下載中…',
          () => apiDownload(base + '/history/' + item.id + '/download'))}>下載</button>
        <button className="secondary" disabled={!!busy}
          onClick={() => setConfirmation({ label: '還原此版本', warning: '還原將取代之後的修改。系統會先備份目前資料。',
            path: base + '/history/' + item.id + '/restore', missing: item.missing_media })}>還原</button>
      </div>)}
    </section>

    {confirmation && <div className="modal-backdrop">
      <section className="modal-panel" role="dialog" aria-modal="true" aria-labelledby="backup-confirm-title">
        <form onSubmit={submit}>
          <h2 id="backup-confirm-title">{confirmation.label}</h2>
          {confirmation.warning && <p>{confirmation.warning}</p>}
          <label>管理員密碼 <input type="password" value={password} autoComplete="current-password"
            disabled={!!busy} onChange={event => setPassword(event.target.value)} required /></label>
          {error && <p role="alert" className="error">{error}</p>}
          {busy && <p role="status">{busy}</p>}
          {!!confirmation.missing && <label>
            <input type="checkbox" checked={acknowledged} disabled={!!busy} onChange={event => setAcknowledged(event.target.checked)} />
            我了解還原後仍會缺少 {confirmation.missing} 項圖片或附件。
          </label>}
          <footer>
            <button className="secondary" type="button" disabled={!!busy} onClick={() => { setConfirmation(undefined); setPassword(''); setError(''); setAcknowledged(false) }}>取消</button>
            <button disabled={!!busy || !password || (!!confirmation.missing && !acknowledged)}>{confirmation.label}</button>
          </footer>
        </form>
      </section>
    </div>}
  </section>
}
