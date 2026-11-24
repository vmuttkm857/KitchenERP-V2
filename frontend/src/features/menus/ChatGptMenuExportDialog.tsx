import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { ApiError, apiRequest } from '../../api/client'
import { PaginationControls } from '../../components/ui/PaginationControls'
import { writeClipboard } from '../../utils/clipboard'
import { formatChatGptMenuText } from './chatGptMenuText'
import { MenuCandidateFilters, MenuCandidateOption, menuMonthRange } from './MenuCandidateFilters'
import type { Menu, MenuAggregate } from './types'
import { useMenuCandidates } from './useMenuCandidates'
import './chatGptMenuExport.css'

async function readSavedMenu(menu: Menu, signal: AbortSignal) {
  try {
    const aggregate = await apiRequest<MenuAggregate>(`/menus/${encodeURIComponent(menu.id)}/editor`, { signal })
    if (aggregate.menu.id !== menu.id) throw new Error()
    return aggregate
  } catch (cause) {
    const reason = cause instanceof ApiError
      ? cause.status === 404 ? '菜單已不存在' : `HTTP ${cause.status}`
      : '無法取得菜單內容'
    throw new Error(`「${menu.name}」(${menu.start_date} ～ ${menu.end_date}) 讀取失敗：${reason}。請重試或取消勾選該菜單。`)
  }
}

export function ChatGptMenuExportDialog({ initialMenu, onClose }: {
  initialMenu?: Menu
  onClose: () => void
}) {
  const id = useId()
  const dialog = useRef<HTMLDialogElement>(null)
  const previewTitle = useRef<HTMLHeadingElement>(null)
  const nextButton = useRef<HTMLButtonElement>(null)
  const pending = useRef<AbortController | null>(null)
  const generation = useRef(0)
  const [month, setMonth] = useState('')
  const [categoryId, setCategoryId] = useState('')
  const [selected, setSelected] = useState(() => new Map<string, Menu>(initialMenu ? [[initialMenu.id, initialMenu]] : []))
  const [targetId, setTargetId] = useState(initialMenu?.id ?? '')
  const [step, setStep] = useState<'select' | 'preview'>('select')
  const [loading, setLoading] = useState(false)
  const [preview, setPreview] = useState<{ text: string; targetName: string } | null>(null)
  const [error, setError] = useState('')
  const [copyStatus, setCopyStatus] = useState('')
  const candidates = useMenuCandidates({ ...menuMonthRange(month), categoryId: categoryId || undefined })
  const characterCount = useMemo(() => preview ? Array.from(preview.text).length : 0, [preview])

  useEffect(() => {
    const element = dialog.current
    element?.showModal()
    return () => {
      generation.current += 1
      pending.current?.abort()
      element?.close()
    }
  }, [])

  useEffect(() => {
    if (step === 'preview') previewTitle.current?.focus()
    else if (preview) nextButton.current?.focus()
  }, [step, preview])

  function clearPreview() {
    generation.current += 1
    pending.current?.abort()
    pending.current = null
    setPreview(null)
    setError('')
    setCopyStatus('')
    setLoading(false)
  }

  function toggle(menu: Menu) {
    const next = new Map(selected)
    if (next.has(menu.id)) next.delete(menu.id)
    else next.set(menu.id, menu)
    clearPreview()
    setSelected(next)
    if (!next.has(targetId)) {
      setTargetId(next.size === 1 ? next.keys().next().value ?? '' : '')
    }
  }

  async function generate() {
    if (!selected.has(targetId) || pending.current) return
    if (preview) {
      setStep('preview')
      return
    }
    clearPreview()
    const ticket = generation.current
    const request = new AbortController()
    pending.current = request
    setLoading(true)
    const menus = Array.from(selected.values())
    try {
      const results: MenuAggregate[] = []
      for (let index = 0; index < menus.length; index += 2) {
        const batch = await Promise.all(menus.slice(index, index + 2).map(menu => readSavedMenu(menu, request.signal)))
        if (ticket !== generation.current) return
        results.push(...batch)
      }
      const text = formatChatGptMenuText(results, targetId)
      const target = results.find(item => item.menu.id === targetId)
      setPreview({ text, targetName: target?.menu.name ?? '' })
      setStep('preview')
    } catch (cause) {
      if (ticket === generation.current) {
        setError(cause instanceof Error ? cause.message : '菜單文字產生失敗，請重試。')
      }
    } finally {
      request.abort()
      if (pending.current === request) {
        pending.current = null
        setLoading(false)
      }
    }
  }

  async function copy() {
    if (!preview) return
    const ticket = generation.current
    try {
      await writeClipboard(preview.text)
      if (ticket === generation.current) setCopyStatus('已複製菜單資料。')
    } catch {
      if (ticket === generation.current) setCopyStatus('無法複製，請在預覽框手動選取並複製。')
    }
  }

  return (
    <dialog ref={dialog} className="modal-panel wide chatgpt-menu-export" data-step={step}
      aria-labelledby={`${id}-title`} onCancel={event => { event.preventDefault(); onClose() }}>
      <header>
        <div>
          <h2 id={`${id}-title`}>匯出給 ChatGPT</h2>
          <ol className="chatgpt-menu-export-steps" aria-label="匯出步驟">
            <li aria-current={step === 'select' ? 'step' : undefined}>1. 選擇菜單</li>
            <li aria-current={step === 'preview' ? 'step' : undefined}>2. 預覽與複製</li>
          </ol>
        </div>
        <button type="button" className="secondary" onClick={onClose}>關閉</button>
      </header>
      <div className="chatgpt-menu-export-content" hidden={step !== 'select'} aria-busy={loading}>
        {initialMenu && <p className="chatgpt-menu-export-hint">匯出以伺服器已儲存的菜單為準，未儲存的修改不會包含在內。</p>}
        <MenuCandidateFilters month={month} onMonth={setMonth} categoryId={categoryId}
          onCategoryId={setCategoryId} search={candidates.search} onSearch={candidates.setSearch} />
        <div className="chatgpt-menu-export-selection">
          <section aria-label="搜尋結果">
            <h3>搜尋結果</h3>
            {candidates.loading ? <p role="status">菜單載入中…</p> : candidates.error ? (
              <p className="error" role="alert">{candidates.error}</p>
            ) : candidates.items.length ? (
              <div className="chatgpt-menu-export-candidates">
                {candidates.items.map(menu => (
                  <MenuCandidateOption key={menu.id} menu={menu} checked={selected.has(menu.id)}
                    onToggle={() => toggle(menu)} />
                ))}
              </div>
            ) : <p>目前沒有符合的菜單。</p>}
            {candidates.total > candidates.pageSize && (
              <PaginationControls page={candidates.page} pageSize={candidates.pageSize} total={candidates.total}
                onPage={candidates.setPage} disabled={candidates.loading} />
            )}
          </section>
          <fieldset className="chatgpt-menu-export-selected">
            <legend>已選 {selected.size} 份菜單</legend>
            {selected.size > 0 && !selected.has(targetId) && <p>請指定一份本次修改目標。</p>}
            <div className="chatgpt-menu-export-picked">
              {selected.size === 0 && <p className="chatgpt-menu-export-hint">請從搜尋結果勾選菜單。</p>}
              {Array.from(selected.values(), menu => (
                <div className="chatgpt-menu-export-choice" key={menu.id}>
                  <label className="menu-candidate-option">
                    <input type="radio" name={`${id}-target`} checked={targetId === menu.id}
                      onChange={() => { if (targetId !== menu.id) { clearPreview(); setTargetId(menu.id) } }} />
                    <span className="menu-candidate-copy">
                      <strong className="menu-candidate-name">{menu.name}</strong>
                      <small className="menu-candidate-meta">
                        <span>{menu.category_name ?? '未分類'}{menu.is_active ? '' : '（停用）'}</span>
                        <span>{menu.start_date}～{menu.end_date}</span>
                      </small>
                      <small>{menu.id === targetId ? '本次修改目標' : selected.has(targetId) ? '僅供參考' : '尚未指定'}</small>
                    </span>
                  </label>
                  <button type="button" className="secondary compact" aria-label={`移除 ${menu.name}`}
                    onClick={() => toggle(menu)}>移除</button>
                </div>
              ))}
            </div>
          </fieldset>
        </div>
        {error && <p className="error" role="alert">{error}</p>}
      </div>
      {step === 'preview' && preview && <section className="chatgpt-menu-export-content chatgpt-menu-export-preview">
        <h3 ref={previewTitle} tabIndex={-1}>菜單文字預覽</h3>
        <p className="chatgpt-menu-export-hint">已選 {selected.size} 份菜單 · {characterCount.toLocaleString('zh-TW')} 字元</p>
        <p className="chatgpt-menu-export-target">本次修改目標：<strong>{preview.targetName}</strong></p>
        <textarea aria-label="菜單文字預覽" value={preview.text} readOnly />
        {characterCount > 10000 && <p>超過 10,000 字元，ChatGPT 可能將長文字轉為附件。也可以減少菜單份數再產生。</p>}
        <p className="chatgpt-menu-export-copy-status" role="status">{copyStatus}</p>
      </section>}
      <footer>
        {step === 'select' ? <>
          {loading && <span className="chatgpt-menu-export-hint" role="status">正在讀取已選菜單並產生文字…</span>}
          <button ref={nextButton} type="button" disabled={loading || !selected.has(targetId)} onClick={() => void generate()}>
            {loading ? '產生文字中…' : preview ? '下一步：查看預覽' : '下一步：產生菜單文字'}
          </button>
        </> : <>
          <button type="button" className="secondary chatgpt-menu-export-back" onClick={() => { setCopyStatus(''); setStep('select') }}>返回修改選取</button>
          <button type="button" onClick={() => void copy()}>複製菜單資料</button>
          <a className="chatgpt-menu-export-link" href="https://chatgpt.com/" target="_blank" rel="noopener noreferrer">開啟 ChatGPT</a>
        </>}
      </footer>
    </dialog>
  )
}
