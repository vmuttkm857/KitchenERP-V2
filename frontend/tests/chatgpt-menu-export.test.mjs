import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import ts from 'typescript'
import { formatChatGptMenuText } from '../src/features/menus/chatGptMenuText.ts'
import { menuMonthRange } from '../src/features/menus/menuCandidateFilterUtils.ts'

function sample(id, { active = true, category = '小廚' } = {}) {
  return {
    menu: { id, name: `測試菜單 ${id}`, category_name: category, is_active: active,
      start_date: '2026-12-31', end_date: '2027-01-02', notes: 'SECRET-NOTE', created_by: 'SECRET-USER' },
    dates: ['2026-12-31', '2027-01-01', '2027-01-02'],
    meal_types: [
      { id: 'evening', sort_order: 3, name: '晚餐', is_active: true },
      { id: 'history', sort_order: 2, name: '點心', is_active: false },
      { id: 'lunch', sort_order: 1, name: '午餐', is_active: true },
      { id: 'unused', sort_order: 4, name: '停用無資料', is_active: false },
    ],
    meal_type_columns: [
      { id: 'side', menu_meal_type_id: 'lunch', sort_order: 2 },
      { id: 'main', menu_meal_type_id: 'lunch', sort_order: 1 },
    ],
    slots: [
      { menu_date: '2027-01-01', menu_meal_type_id: 'history', dishes: [
        { dish_id: 'SECRET-DISH', dish_name: '青菜', sort_order: 1, menu_meal_type_column_id: null },
      ] },
      { menu_date: '2026-12-31', menu_meal_type_id: 'lunch', notes: 'SECRET-SLOT', dishes: [
        { dish_id: 'SECRET-SIDE', menu_meal_type_column_id: 'side', dish_name: '青菜', sort_order: 1, diner_count: 9999, notes: 'SECRET-DISH-NOTE' },
        { dish_id: 'SECRET-OTHER', menu_meal_type_column_id: null, dish_name: '豆腐', sort_order: 2 },
        { dish_id: 'SECRET-MAIN', menu_meal_type_column_id: 'main', dish_name: '香菇\n雞', dish_category_name: '不匯出的主菜分類', sort_order: 3 },
      ] },
    ],
    editor_fingerprint: 'SECRET-FINGERPRINT',
  }
}

test('one saved menu preserves calendar, meal and grid order and exports only the approved display fields', () => {
  const menu = sample('a')
  const before = JSON.stringify(menu)
  const text = formatChatGptMenuText([menu], 'a')
  assert.match(text, /^【菜單 1｜本次修改目標】/)
  assert.match(text, /2026-12-31（四）｜第 1 天\n午餐：\n- 香菇 雞\n- 青菜\n- 豆腐\n點心（已停用）：尚未排菜\n晚餐：尚未排菜/)
  assert.match(text, /2027-01-01（五）｜第 2 天\n午餐：尚未排菜\n點心（已停用）：\n- 青菜/)
  assert.match(text, /2027-01-02（六）｜第 3 天\n午餐：尚未排菜\n點心（已停用）：尚未排菜\n晚餐：尚未排菜/)
  assert.doesNotMatch(text, /SECRET|9999|停用無資料|菜色分類|不匯出的主菜分類/)
  assert.equal((text.match(/^- 青菜$/gm) ?? []).length, 2)
  assert.match(text, /【分析任務】[\s\S]*請使用繁體中文回答。[\s\S]*不要自行當作已確認資訊。$/)
  assert.equal(JSON.stringify(menu), before)
})

test('four independent menus put exactly one target first and label inactive or uncategorized references', () => {
  const menus = [sample('甲', { active: false, category: null }), sample('乙'), sample('丙'), sample('丁')]
  const text = formatChatGptMenuText(menus, '丙')
  assert.match(text, /^【菜單 1｜本次修改目標】\n菜單名稱：測試菜單 丙/)
  assert.match(text, /【菜單 2｜僅供參考】\n菜單名稱：測試菜單 甲\n菜單類型：未分類[^【]+菜單狀態：已停用/)
  assert.equal((text.match(/^【菜單 \d+｜僅供參考】$/gm) ?? []).length, 3)
  assert.throws(() => formatChatGptMenuText(menus, 'missing'), /已選菜單/)
  assert.throws(() => formatChatGptMenuText([menus[0], menus[0]], '甲'), /已選菜單/)
})

const base = new URL('../src/', import.meta.url)
const jsx = (type, props) => ({ type, props })
const walk = value => Array.isArray(value) ? value.flatMap(walk)
  : value && typeof value === 'object' ? [value, ...walk(value.props?.children)] : []
const contents = value => Array.isArray(value) ? value.map(contents).join('')
  : value && typeof value === 'object' ? contents(value.props?.children)
    : ['string', 'number'].includes(typeof value) ? String(value) : ''
const settle = () => new Promise(resolve => setImmediate(resolve))

function load(path, modules, globals = {}) {
  const exports = {}
  const code = ts.transpileModule(readFileSync(new URL(path, base), 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
  } }).outputText
  vm.runInNewContext(code, { exports, AbortController, ...globals, require(name) {
    if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
    if (name in modules) return modules[name]
    if (name.endsWith('.css')) return {}
    throw new Error(`Missing test dependency: ${name}`)
  } })
  return exports
}

function harness({ initialMenu, pages = [], read, clipboard } = {}) {
  const hooks = []
  const cleanup = []
  const requests = []
  const copied = []
  let page = 1
  let cursor = 0
  let closed = false
  function MenuCandidateOption() {}
  function MenuCandidateFilters() {}
  function PaginationControls() {}
  class ApiError extends Error { constructor(status) { super('API failure'); this.status = status } }
  const { writeClipboard } = load('utils/clipboard.ts', {}, { navigator: { clipboard: {
    async writeText(value) { if (clipboard) await clipboard(value); copied.push(value) },
  } } })
  const { ChatGptMenuExportDialog } = load('features/menus/ChatGptMenuExportDialog.tsx', {
    react: {
      useId: () => 'test-id',
      useMemo: callback => callback(),
      useRef(initial) { return hooks[cursor++] ??= { current: initial } },
      useState(initial) {
        const index = cursor++
        hooks[index] ??= { value: typeof initial === 'function' ? initial() : initial }
        return [hooks[index].value, value => { hooks[index].value = value }]
      },
      useEffect(callback) {
        if (!hooks[cursor++]) { hooks[cursor - 1] = true; cleanup.push(callback()) }
      },
    },
    '../../api/client': { ApiError, apiRequest: async (path, init) => {
      const id = decodeURIComponent(path.split('/')[2])
      requests.push({ path, signal: init.signal })
      return read ? read(id, init.signal, ApiError) : sample(id)
    } },
    '../../components/ui/PaginationControls': { PaginationControls },
    '../../utils/clipboard': { writeClipboard },
    './chatGptMenuText': { formatChatGptMenuText },
    './MenuCandidateFilters': { MenuCandidateFilters, MenuCandidateOption, menuMonthRange },
    './useMenuCandidates': { useMenuCandidates: () => ({
      items: pages[page - 1] ?? [], page, pageSize: 2, total: pages.flat().length,
      setPage: value => { page = value },
    }) },
  })
  function render() {
    cursor = 0
    return walk(ChatGptMenuExportDialog({ initialMenu, onClose() {
      closed = true
      cleanup.splice(0).forEach(callback => callback())
    } }))
  }
  const button = label => render().find(node => node.type === 'button' && contents(node) === label)
  return {
    requests, copied, button, closed: () => closed,
    text: () => contents(render()[0]),
    preview: () => render().find(node => node.type === 'textarea')?.props,
    targetRadio: () => render().filter(node => node.type === 'input' && node.props.type === 'radio'),
    link: () => render().find(node => node.type === 'a').props,
    selectionHidden: () => render().find(node => node.props.className === 'chatgpt-menu-export-content').props.hidden,
    pagination: () => render().find(node => node.type === PaginationControls),
    next: value => render().find(node => node.type === PaginationControls).props.onPage(value),
    toggle: id => render().find(node => node.type === MenuCandidateOption && node.props.menu.id === id).props.onToggle(),
  }
}

test('editor starts with the current target and explicitly fetches saved data before using the clipboard', async () => {
  const ui = harness({ initialMenu: { ...sample('a').menu, name: '未儲存名稱' } })
  assert.match(ui.text(), /未儲存的修改不會包含在內/)
  assert.equal(ui.targetRadio()[0].props.checked, true)
  assert.equal(ui.requests.length, 0)
  assert.equal(ui.button('複製菜單資料'), undefined)
  assert.equal(ui.preview(), undefined)
  assert.equal(ui.pagination(), undefined)
  ui.button('下一步：產生菜單文字').props.onClick()
  await settle()
  assert.deepEqual(ui.requests.map(item => item.path), ['/menus/a/editor'])
  assert.match(ui.preview().value, /菜單名稱：測試菜單 a/)
  assert.doesNotMatch(ui.preview().value, /未儲存名稱/)
  assert.equal(ui.preview().readOnly, true)
  assert.equal(ui.selectionHidden(), true)
  const count = Array.from(ui.preview().value).length.toLocaleString('zh-TW')
  assert.ok(ui.text().includes(`${count} 字元`))
  assert.equal(ui.link().href, 'https://chatgpt.com/')
  assert.equal(ui.link().target, '_blank')
  assert.equal(ui.link().rel, 'noopener noreferrer')
  ui.button('複製菜單資料').props.onClick()
  await settle()
  assert.deepEqual(ui.copied, [ui.preview().value])
  assert.match(ui.text(), /已複製菜單資料/)
})

test('cross-page selections do not fetch details, and removing a target requires another valid target', async () => {
  const ui = harness({ pages: [['a', 'b'], ['c', 'd']].map(page => page.map(id => sample(id).menu)) })
  ui.toggle('a'); ui.toggle('b')
  ui.next(2); ui.toggle('c'); ui.toggle('d')
  assert.match(ui.text(), /已選 4 份菜單/)
  assert.equal(ui.requests.length, 0)
  assert.deepEqual(ui.targetRadio().map(node => node.props.checked), [true, false, false, false])
  ui.button('移除').props.onClick()
  assert.equal(ui.button('下一步：產生菜單文字').props.disabled, true)
  assert.equal(ui.targetRadio().some(node => node.props.checked), false)
  ui.targetRadio()[1].props.onChange()
  ui.button('下一步：產生菜單文字').props.onClick()
  await settle()
  assert.match(ui.preview().value, /^【菜單 1｜本次修改目標】\n菜單名稱：測試菜單 c/)
  assert.equal(ui.requests.length, 3)
})

test('four-menu loading runs at most two requests at a time and produces a complete preview', async () => {
  const resolvers = []
  const ui = harness({ pages: [['a', 'b', 'c', 'd'].map(id => sample(id).menu)],
    read: id => new Promise(resolve => resolvers.push(() => resolve(sample(id)))),
  })
  for (const id of ['a', 'b', 'c', 'd']) ui.toggle(id)
  ui.button('下一步：產生菜單文字').props.onClick()
  assert.equal(ui.requests.length, 2)
  assert.equal(ui.button('複製菜單資料'), undefined)
  assert.equal(ui.button('產生文字中…').props.disabled, true)
  resolvers[0](); await settle()
  assert.equal(ui.requests.length, 2)
  resolvers[1](); await settle()
  assert.equal(ui.requests.length, 4)
  resolvers[2](); resolvers[3](); await settle()
  assert.equal((ui.preview().value.match(/^【菜單 /gm) ?? []).length, 4)
})

test('a failed menu is named without exposing response details or allowing a partial copy', async () => {
  const ui = harness({ pages: [[sample('a').menu, sample('b').menu]],
    read: async (id, _signal, ApiError) => { if (id === 'b') throw new ApiError(404); return sample(id) },
  })
  ui.toggle('a'); ui.toggle('b')
  ui.button('下一步：產生菜單文字').props.onClick()
  await settle()
  assert.match(ui.text(), /測試菜單 b.*讀取失敗：菜單已不存在/)
  assert.equal(ui.preview(), undefined)
  assert.equal(ui.button('複製菜單資料'), undefined)
  assert.equal(ui.selectionHidden(), false)
})

test('an old request that ignores abort cannot replace a new selection or its preview', async () => {
  let finishOld
  const ui = harness({ pages: [[sample('a').menu, sample('b').menu]], read: id =>
    id === 'a' ? new Promise(resolve => { finishOld = resolve }) : Promise.resolve(sample(id)),
  })
  ui.toggle('a')
  ui.button('下一步：產生菜單文字').props.onClick()
  ui.toggle('a'); ui.toggle('b')
  assert.equal(ui.requests[0].signal.aborted, true)
  ui.button('下一步：產生菜單文字').props.onClick()
  await settle()
  const latest = ui.preview().value
  assert.match(latest, /菜單名稱：測試菜單 b/)
  finishOld(sample('a')); await settle()
  assert.equal(ui.preview().value, latest)
})

test('long previews remain complete and a rejected clipboard write leaves manual copy available', async () => {
  const menu = sample('long')
  menu.slots[1].dishes[0].dish_name = '菜'.repeat(10001)
  const ui = harness({ initialMenu: menu.menu, read: async () => menu,
    clipboard: async () => { throw new Error('Permission denied') },
  })
  ui.button('下一步：產生菜單文字').props.onClick(); await settle()
  assert.match(ui.text(), /超過 10,000 字元/)
  assert.ok(ui.preview().value.includes('菜'.repeat(10001)))
  ui.button('複製菜單資料').props.onClick(); await settle()
  assert.match(ui.text(), /手動選取並複製/)
  assert.ok(ui.preview().value.length > 10001)
})

test('returning retains selections and reuses the preview, while changing the target or selection requires fresh results', async () => {
  const ui = harness({ pages: [[sample('a').menu, sample('b').menu]] })
  ui.toggle('a'); ui.toggle('b')
  assert.equal(ui.pagination(), undefined)
  ui.button('下一步：產生菜單文字').props.onClick()
  await settle()
  const first = ui.preview().value
  ui.button('返回修改選取').props.onClick()
  assert.equal(ui.selectionHidden(), false)
  assert.deepEqual(ui.targetRadio().map(node => node.props.checked), [true, false])
  assert.equal(ui.button('複製菜單資料'), undefined)
  ui.button('下一步：查看預覽').props.onClick()
  assert.equal(ui.preview().value, first)
  assert.equal(ui.requests.length, 2)

  ui.button('返回修改選取').props.onClick()
  ui.targetRadio()[1].props.onChange()
  assert.equal(ui.button('下一步：查看預覽'), undefined)
  ui.button('下一步：產生菜單文字').props.onClick()
  await settle()
  assert.equal(ui.requests.length, 4)
  assert.notEqual(ui.preview().value, first)
  assert.match(ui.text(), /本次修改目標：測試菜單 b/)

  ui.button('返回修改選取').props.onClick()
  ui.toggle('a')
  assert.equal(ui.button('下一步：查看預覽'), undefined)
  ui.button('下一步：產生菜單文字').props.onClick()
  await settle()
  assert.equal(ui.requests.length, 5)
  assert.doesNotMatch(ui.preview().value, /菜單名稱：測試菜單 a/)
})
