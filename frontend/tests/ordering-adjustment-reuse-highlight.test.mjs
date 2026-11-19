import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import ts from 'typescript'
import * as highlights from '../src/features/order_adjustments/reuseHighlight.ts'

const read=path=>readFileSync(new URL(path,import.meta.url),'utf8')
const page=read('../src/features/order_adjustments/OrderingAdjustmentsPage.tsx')
const {isNewOrChangedReuseLine,pendingReuseReviews,pendingReuseLineIds,recordableReuseLineIds}=highlights
function fixture(){
  const lines=Array.from({length:324},(_,i)=>({id:`line-${i}`,source_line_key:`key-${i}`,source_menu_id:i%2?'big':'small',requirement_date:i%3?'2026-11-18':'2026-11-19',source_meal_type_id:i%4?'lunch':'dinner',source_menu_meal_type_column_id:'column',source_menu_dish_id:`occurrence-${i}`,source_dish_id:`dish-${i}`,source_dish_ingredient_id:`recipe-${i}`,source_ingredient_id:`ingredient-${i}`,adjusted_quantity:null,review_required:false}))
  const before={id:'current',revision:1,lock_version:4,source_fingerprint:'original',stale:false,source_menus:[{menu_id:'small'},{menu_id:'big'}],lines}
  const preview={current_sheet_id:'current',previous_sheet_id:'previous',current_lock_version:4,previous_lock_version:2,summary:{safe_to_reuse:300,no_match:24,reference_only:0,ambiguous:0,no_reusable_adjustment:0},lines:lines.map((line,i)=>({current_line_id:line.id,current_menu_id:line.source_menu_id,requirement_date:line.requirement_date,status:i<300?'safe_to_reuse':'no_match',reason_codes:i<300?[]:['NO_MATCHING_OCCURRENCE']}))}
  const updated={...before,lock_version:5,last_reuse_source_sheet_id:'previous',reuse_applied_at:'2026-11-18T01:00:00Z',reuse_reviews:lines.slice(300).map(line=>({id:`review-${line.id}`,source_fingerprint:before.source_fingerprint,sheet_revision:1,reuse_lock_version:5,source_menu_id:line.source_menu_id,requirement_date:line.requirement_date,source_meal_type_id:line.source_meal_type_id,source_menu_dish_id:line.source_menu_dish_id,source_dish_id:line.source_dish_id,line_ids:[line.id],status:'pending',applicable:true}))}
  return {before,preview,updated}
}

test('300 safe lines stay unmarked and exactly 24 server-persisted new lines survive reopening',()=>{
  const {updated}=fixture(),original=structuredClone(updated)
  assert.deepEqual([...pendingReuseLineIds(updated)],updated.lines.slice(300).map(line=>line.id))
  assert.deepEqual([...pendingReuseLineIds(JSON.parse(JSON.stringify(updated)))],[...pendingReuseLineIds(updated)])
  assert.deepEqual(updated,original)
})
test('preview classification excludes unchanged items without prior manual quantities',()=>{
  for(const reason of ['NO_MATCHING_OCCURRENCE','INGREDIENT_CHANGED','UNIT_INCOMPATIBLE'])assert.equal(isNewOrChangedReuseLine({status:'no_match',reason_codes:[reason]}),true)
  for(const status of ['safe_to_reuse','reference_only','ambiguous'])assert.equal(isNewOrChangedReuseLine({status,reason_codes:['NO_MATCHING_OCCURRENCE']}),false)
  assert.equal(isNewOrChangedReuseLine({status:'no_match',reason_codes:['NO_REUSABLE_ADJUSTMENT']}),false)
})
test('quantity/unit saves do not check records; checked, invalidated and inapplicable records are not orange',()=>{
  const {updated}=fixture()
  const saved={...updated,lock_version:6,lines:updated.lines.map(line=>({...line,adjusted_quantity:'7',adjusted_unit:'kg',review_required:true}))}
  assert.equal(pendingReuseLineIds(saved).size,24)
  for(const change of [{status:'checked'},{status:'invalidated'},{applicable:false}])assert.equal(pendingReuseLineIds({...saved,reuse_reviews:saved.reuse_reviews.map(r=>({...r,...change}))}).size,0)
})
test('different revision/source/date/meal/menu/dish cannot inherit persisted records',()=>{
  const {updated}=fixture()
  for(const change of [{source_fingerprint:'other'},{revision:2},{stale:true},{lock_version:4}])assert.equal(pendingReuseLineIds({...updated,...change}).size,0)
  for(const field of ['source_menu_id','requirement_date','source_meal_type_id','source_menu_dish_id','source_dish_id']){
    const changed={...updated,lines:updated.lines.map(line=>line.id==='line-300'?{...line,[field]:'changed'}:line)}
    assert.equal(pendingReuseLineIds(changed).has('line-300'),false,field)
    assert.equal(pendingReuseLineIds(changed).size,23,field)
  }
})
test('legacy detail without review records remains compatible; review flag alone never produces orange',()=>{
  const {before}=fixture()
  assert.equal(pendingReuseLineIds({...before,lines:before.lines.map(line=>({...line,review_required:true}))}).size,0)
  assert.deepEqual(pendingReuseReviews(before),[])
})

// Run the actual reuse dialog hooks/handlers. API responses are synthetic; no
// server, database, browser session or hospital business data is accessed.
function dialog(transform=()=>{}){
  let index=0,hooks=[],tree,pending=[],unmounted=false,component
  const {before,preview,updated}=fixture()
  transform({before,preview,updated})
  const state={preview,updated,fail:false,pending:null,applied:[],calls:[],closed:0}
  const current={...before,source_menus:[{menu_id:'small',menu_name:'測試小廚'}]}
  const previous={id:'previous',status:'confirmed',lock_version:2,source_menus:[{menu_id:'old',menu_name:'上次菜單'}]}
  const jsx=(type,props,key)=>({type,props:props??{},key})
  const schedule=()=>queueMicrotask(render)
  const render=()=>{if(unmounted)return;index=0;pending=[];tree=component({current,onClose:()=>state.closed++,onApplied:(...args)=>state.applied.push(args)});pending.forEach(run=>run())}
  const react={
    useState:value=>{const i=index++;hooks[i]??={value};return [hooks[i].value,next=>{hooks[i].value=typeof next==='function'?next(hooks[i].value):next;schedule()}]},
    useRef:value=>{const i=index++;return hooks[i]??={current:value}},
    useEffect:(effect,deps)=>{const i=index++,old=hooks[i];if(!old||!deps.every((d,j)=>Object.is(d,old.deps[j])))pending.push(()=>{old?.cleanup?.();hooks[i]={deps,cleanup:effect()}})},
  }
  const exports={}
  vm.runInNewContext(ts.transpileModule(page+'\nexport {ReuseAdjustmentDialog}',{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX}}).outputText,{exports,require:path=>{
    if(path==='react')return react
    if(path==='react/jsx-runtime')return {jsx,jsxs:jsx,Fragment:'Fragment'}
    if(path==='./reuseHighlight')return highlights
    if(path==='./view')return {adjustmentDateRange:()=>'',adjustmentStatusLabels:{confirmed:'已確認'},formatAdjustmentQuantity:value=>value}
    if(path.includes('ui/Page'))return {Feedback:'Feedback',LoadingState:'Loading'}
    if(path==='./api')return {
      listOrderingAdjustments:async()=>({items:[previous]}),
      previewOrderingAdjustmentReuse:async(...args)=>{state.calls.push(['preview',...args]);return state.preview},
      applyOrderingAdjustmentReuse:async(...args)=>{state.calls.push(['apply',...args]);if(state.pending)await state.pending;if(state.fail)throw Error('synthetic failure');return state.updated},
      recordOrderingAdjustmentReuseReviews:async(...args)=>{state.calls.push(['record',...args]);if(state.pending)await state.pending;if(state.fail)throw Error('synthetic failure');return state.updated},
    }
    return {}
  }})
  component=exports.ReuseAdjustmentDialog
  const nodes=value=>Array.isArray(value)?value.flatMap(nodes):value&&typeof value==='object'?[value,...nodes(value.props.children)]:[]
  const text=value=>Array.isArray(value)?value.map(text).join(''):value&&typeof value==='object'?text(value.props.children):value==null?'':String(value)
  render()
  return {state,async settle(){await new Promise(resolve=>setTimeout(resolve,5))},nodes:()=>nodes(tree),text:()=>text(tree),button:label=>nodes(tree).find(n=>n.type==='button'&&text(n)===label),
    async compare(){await this.settle();nodes(tree).find(n=>n.type==='select').props.onChange({target:{value:'previous'}});await this.settle();await this.button('開始比對').props.onClick();await this.settle()},
    close(){unmounted=true;hooks.forEach(h=>h?.cleanup?.())},
  }
}
test('actual preview shows 300/24, orange only for 24 and retains safe selection/apply payload',async()=>{
  const ui=dialog()
  try{
    await ui.compare()
    const rows=ui.nodes().filter(n=>n.type==='label'&&n.props.className?.startsWith('ordering-reuse-line '))
    assert.equal(rows.length,324);assert.equal(rows.filter(n=>n.props.className.includes('is-reuse-new-or-changed')).length,24)
    const inputs=ui.nodes().filter(n=>n.type==='input')
    assert.equal(inputs.filter(n=>n.props.checked).length,300);assert.equal(inputs.filter(n=>n.props.disabled).length,24)
    assert.match(ui.text(),/300 可直接沿用/);assert.match(ui.text(),/24 新菜／已更換/)
    const click=ui.button('套用 300 項').props.onClick
    let release;ui.state.pending=new Promise(resolve=>{release=resolve})
    click();click();await ui.settle()
    assert.equal(ui.state.calls.filter(c=>c[0]==='apply').length,1)
    release();await ui.settle()
    assert.equal(ui.state.applied.length,1);assert.equal(ui.state.applied[0][1],ui.state.preview)
    const payload=ui.state.calls.find(c=>c[0]==='apply')[2]
    assert.deepEqual([...payload.selected_current_line_ids],Array.from({length:300},(_,i)=>`line-${i}`))
    assert.equal(payload.current_lock_version,4);assert.equal(payload.previous_lock_version,2)
  }finally{ui.close()}
})
test('failed apply, cancel and unmounted late response never publish highlight evidence',async()=>{
  for(const action of ['failure','cancel','unmount']){
    const ui=dialog()
    try{
      await ui.compare();assert.equal(ui.state.applied.length,0)
      if(action==='cancel'){ui.button('取消').props.onClick();assert.equal(ui.state.closed,1)}
      else if(action==='failure'){ui.state.fail=true;await ui.button('套用 300 項').props.onClick();await ui.settle();assert.match(ui.text(),/套用失敗/)}
      else{let release;ui.state.pending=new Promise(resolve=>{release=resolve});ui.button('套用 300 項').props.onClick();ui.close();release();await ui.settle()}
      assert.equal(ui.state.applied.length,0,action)
    }finally{ui.close()}
  }
})
test('whole card and preview use the same orange background, including review and dirty rows',()=>{
  const css=read('../src/styles/global.css')
  assert.match(css,/\.ordering-adjustment-cell-dish\.is-reuse-new-or-changed:not\(\.needs-review\),\.ordering-reuse-line\.is-reuse-new-or-changed\{background:#fff0cc/)
  assert.match(css,/\.is-reuse-new-or-changed:not\(\.needs-review\) \.ordering-adjustment-cell-line:not\(\.needs-review\)\{background:#fff0cc/)
  assert.match(css,/\.is-reuse-new-or-changed:not\(\.needs-review\) \.ordering-adjustment-cell-line:not\(\.needs-review\)\.is-dirty\{background:#ffe3a3/)
  assert.match(page,/dish\.lines\.some\(line=>newOrChangedLineIds\.has\(line\.id\)\)/)
})

function zeroReuse({before,preview,updated}){
  before.source_fingerprint='a'.repeat(64);updated.source_fingerprint=before.source_fingerprint
  preview.current_source_fingerprint=before.source_fingerprint;preview.comparison_fingerprint='b'.repeat(64)
  preview.lines=[preview.lines[300],preview.lines[302]]
  preview.summary={safe_to_reuse:0,reference_only:0,no_match:2,ambiguous:0,no_reusable_adjustment:0}
  updated.reuse_applied_at=null;updated.last_reuse_source_sheet_id=null
  updated.reuse_reviews=updated.reuse_reviews.filter(review=>preview.lines.some(line=>line.current_line_id===review.line_ids[0])).map(review=>({...review,source_fingerprint:before.source_fingerprint}))
}

test('zero safe and two eligible lines record reviews once without quantity selection or completion metadata',async()=>{
  const ui=dialog(zeroReuse)
  try{
    await ui.compare()
    const button=ui.button('記錄 2 項待檢查')
    assert.equal(button.props.disabled,false);assert.equal(ui.button('套用 0 項'),undefined)
    assert.equal(ui.nodes().filter(n=>n.type==='input'&&!n.props.disabled).length,0)
    let release;ui.state.pending=new Promise(resolve=>{release=resolve})
    button.props.onClick();button.props.onClick();await ui.settle()
    assert.equal(ui.state.calls.filter(c=>c[0]==='record').length,1)
    assert.equal(ui.state.calls.some(c=>c[0]==='apply'),false)
    release();await ui.settle()
    const payload=ui.state.calls.find(c=>c[0]==='record')[2]
    assert.equal(payload.expected_source_fingerprint,'a'.repeat(64));assert.equal(payload.expected_comparison_fingerprint,'b'.repeat(64))
    assert.equal('selected_current_line_ids' in payload,false);assert.equal('line_ids' in payload,false)
    assert.equal(ui.state.applied.length,1);assert.equal(ui.state.applied[0][2],'reviews')
    assert.equal(ui.state.applied[0][0].reuse_applied_at,null)
  }finally{ui.close()}
})

test('record count uses actual qualified identities rather than summary counts',async()=>{
  const ui=dialog(data=>{
    zeroReuse(data);data.preview.summary.no_match=99
    data.preview.lines.push({...data.preview.lines[0],current_line_id:'missing'},
      {...data.preview.lines[1],current_line_id:'line-301',reason_codes:['NO_REUSABLE_ADJUSTMENT']})
  })
  try{await ui.compare();assert.equal(ui.button('記錄 2 項待檢查').props.disabled,false);assert.equal(ui.button('記錄 99 項待檢查'),undefined)}finally{ui.close()}
})

test('zero qualified, absent binding or stale preview cannot record an empty or obsolete batch',async()=>{
  for(const change of [data=>{data.preview.lines.forEach(line=>line.reason_codes=['NO_REUSABLE_ADJUSTMENT'])},
    data=>{data.preview.comparison_fingerprint=null},data=>{data.preview.current_lock_version--},data=>{data.preview.current_source_fingerprint='wrong'}]){
    const ui=dialog(data=>{zeroReuse(data);change(data)})
    try{
      await ui.compare()
      const button=ui.nodes().find(n=>n.type==='button'&&String(n.props.children).startsWith('記錄 '))
      assert.equal(button.props.disabled,true);button.props.onClick();await ui.settle()
      assert.equal(ui.state.calls.some(c=>c[0]==='record'),false)
    }finally{ui.close()}
  }
})

test('record failure, cancellation and late unmounted response do not publish changes',async()=>{
  for(const action of ['failure','cancel','unmount']){
    const ui=dialog(zeroReuse)
    try{
      await ui.compare()
      if(action==='cancel')ui.button('取消').props.onClick()
      else if(action==='failure'){ui.state.fail=true;ui.button('記錄 2 項待檢查').props.onClick();await ui.settle();assert.match(ui.text(),/待檢查紀錄保存失敗/)}
      else{let release;ui.state.pending=new Promise(resolve=>{release=resolve});ui.button('記錄 2 項待檢查').props.onClick();ui.close();release();await ui.settle()}
      assert.equal(ui.state.applied.length,0)
    }finally{ui.close()}
  }
})

test('unchecking available safe quantities cannot switch into mark-only mode',async()=>{
  const ui=dialog(data=>{data.preview.lines=[data.preview.lines[0],data.preview.lines[300]];data.preview.summary.safe_to_reuse=1})
  try{
    await ui.compare();ui.nodes().find(n=>n.type==='input'&&!n.props.disabled).props.onChange();await ui.settle()
    assert.equal(ui.button('套用 0 項').props.disabled,true)
    assert.equal(ui.nodes().some(n=>n.type==='button'&&String(n.props.children).startsWith('記錄 ')),false)
  }finally{ui.close()}
})

test('recordable IDs reject wrong menu/date and deduplicate actual source rows',()=>{
  const data=fixture();zeroReuse(data)
  data.preview.lines.push({...data.preview.lines[0]},
    {...data.preview.lines[0],current_line_id:'line-301',current_menu_id:'wrong'},
    {...data.preview.lines[1],current_line_id:'line-303',requirement_date:'wrong'})
  assert.deepEqual([...recordableReuseLineIds(data.preview,data.before)],['line-300','line-302'])
})
