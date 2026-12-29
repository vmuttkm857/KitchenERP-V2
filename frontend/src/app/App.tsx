import { useEffect, useLayoutEffect, useState } from 'react'
import { ApiError, apiRequest } from '../api/client'
import { useAuth } from '../auth/AuthContext'
import { LoadingState } from '../components/ui/Page'
import { AuditLogsPage } from '../features/audit/AuditLogsPage'
import { LoginPage } from '../features/auth/LoginPage'
import { CategoriesPage } from '../features/categories/CategoriesPage'
import { Dish, DishesPage, DishListState, initialDishListState } from '../features/dishes/DishesPage'
import { IngredientsPage } from '../features/ingredients/IngredientsPage'
import { KitchenOperationsPage } from '../features/kitchen_operations/KitchenOperationsPage'
import { MenuEditor } from '../features/menus/MenuEditor'
import { MenusPage } from '../features/menus/MenusPage'
import { MenuImportReviewPage } from '../features/menus/MenuImportReviewPage'
import { Menu } from '../features/menus/types'
import { NutritionPage } from '../features/nutrition/NutritionPage'
import { OrderingAdjustmentsPage } from '../features/order_adjustments/OrderingAdjustmentsPage'
import type { OrderingAdjustmentDetail } from '../features/order_adjustments/types'
import { PurchasesPage } from '../features/purchases/PurchasesPage'
import { PostpartumCasesPage } from '../features/postpartum/PostpartumCasesPage'
import { RestrictionGroupsPage } from '../features/postpartum/RestrictionGroupsPage'
import { PostpartumMenuSourcePage } from '../features/postpartum/PostpartumMenuSourcePage'
import { PostpartumConflictPage } from '../features/postpartum/PostpartumConflictPage'
import { PostpartumChangeSheetPage } from '../features/postpartum/PostpartumChangeSheetPage'
import { PostpartumCateringOverviewPage } from '../features/postpartum/PostpartumCateringOverviewPage'
import { RecipeEditor } from '../features/recipes/RecipeEditor'
import { ProductionProfilePage } from '../features/production/ProductionProfilePage'
import { DataBackupsPage } from '../features/data_backups/DataBackupsPage'
import { PerformanceDiagnosticsPage } from '../features/diagnostics/PerformanceDiagnosticsPage'
import { RequirementsPage } from '../features/requirements/RequirementsPage'
import { SnapshotsPage } from '../features/snapshots/SnapshotsPage'
import { SuppliersPage } from '../features/suppliers/SuppliersPage'
import { ChangePasswordDialog, UsersPage } from '../features/users/UsersPage'
import { markPageMounted,setDiagnosticAdminAccess,startPageObservation } from '../monitoring/performanceMonitor'
import { NavigationBlockerProvider, useNavigationBlocker } from './NavigationBlocker'

type Page='categories'|'suppliers'|'ingredients'|'nutrition'|'dishes'|'recipe'|'production-profile'|'menus'|'menu-editor'|'menu-import-review'|'postpartum'|'postpartum-restrictions'|'postpartum-menu-source'|'postpartum-conflicts'|'postpartum-change-sheet'|'postpartum-catering-overview'|'requirements'|'order-adjustments'|'snapshots'|'purchases'|'kitchen'|'users'|'audit'|'diagnostics'|'data-backups'
const businessGroups=[
  {label:'主檔管理',items:[['categories','分類'],['suppliers','供應商'],['ingredients','食材'],['nutrition','營養資料'],['dishes','菜色／配方']]},
  {label:'菜單',items:[['menus','菜單管理'],['kitchen','廚房作業']]},
  {label:'月子餐',items:[['postpartum','個案管理'],['postpartum-restrictions','禁忌群組管理'],['postpartum-menu-source','菜單來源／週期'],['postpartum-conflicts','禁忌總覽'],['postpartum-change-sheet','每日異動單'],['postpartum-catering-overview','供餐總覽']]},
  {label:'需求／採購',items:[['order-adjustments','叫貨調整'],['requirements','食材需求'],['snapshots','固定需求快照'],['purchases','正式採購']]},
] as const
const systemGroup={label:'系統管理',items:[['users','使用者管理'],['audit','操作紀錄'],['diagnostics','效能診斷'],['data-backups','資料備份與還原']]} as const

type BusinessNavPage=(typeof businessGroups)[number]['items'][number][0]
type SystemNavPage=(typeof systemGroup)['items'][number][0]
type NavPage=BusinessNavPage|SystemNavPage
const sidebarPreferenceKey='kitchenerp.sidebar.collapsed'

function NavIcon({page}:{page:NavPage}){
  const paths:Record<NavPage,string>={
    categories:'M4 5h6v6H4V5Zm10 0h6v6h-6V5ZM4 15h6v4H4v-4Zm10 0h6v4h-6v-4Z',
    suppliers:'M3 7h12v10H3V7Zm12 3h3l3 3v4h-6v-7ZM6 4h6v3H6V4Zm1 15a2 2 0 1 0 0-4 2 2 0 0 0 0 4Zm11 0a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z',
    ingredients:'M12 3c4 2 7 5 7 9a7 7 0 0 1-14 0c0-4 3-7 7-9Zm0 4v10m-4-6h8',
    nutrition:'M12 2a7 7 0 0 0-7 7c0 5 7 13 7 13s7-8 7-13a7 7 0 0 0-7-7Zm-3 8h6m-3-3v6',
    dishes:'M4 12a8 8 0 0 1 16 0H4Zm-1 3h18M12 4V2',
    menus:'M5 3h14v18H5V3Zm4 0v4m6-4v4M8 11h8m-8 4h8',
    kitchen:'M5 3v7a3 3 0 0 0 3 3V3m-3 4h3m0 6v8m8-18v18m0-18c3 2 4 5 0 9',
    postpartum:'M12 21s-7-4.4-7-10a4 4 0 0 1 7-2.6A4 4 0 0 1 19 11c0 5.6-7 10-7 10Z',
    'postpartum-restrictions':'M12 3 4 6v6c0 4.8 3.4 7.8 8 9 4.6-1.2 8-4.2 8-9V6l-8-3Zm0 5v8m-4-4h8',
    'postpartum-menu-source':'M5 3h14v18H5V3Zm3 4h8m-8 4h8m-8 4h5',
    'postpartum-conflicts':'M12 3 3 20h18L12 3Zm0 6v5m0 3h.01',
    'postpartum-change-sheet':'M5 3h14v18H5V3Zm3 5h8m-8 4h8m-8 4h5M3 7h4',
    'postpartum-catering-overview':'M4 4h16v16H4V4Zm3 4h2m3 0h5M7 12h2m3 0h5M7 16h2m3 0h5',
    requirements:'M7 3h10v4H7V3ZM5 5H3v16h18V5h-2M7 11h10M7 15h7',
    'order-adjustments':'M5 4h14v16H5V4Zm3 4h8m-8 4h5m-5 4h7M17 11l2 2-4 4',
    snapshots:'M5 4h14v16H5V4Zm3-2h8v4H8V2Zm0 8h8m-8 4h8',
    purchases:'M3 5h2l2 10h10l3-7H6m3 11a1 1 0 1 0 0-2 1 1 0 0 0 0 2Zm8 0a1 1 0 1 0 0-2 1 1 0 0 0 0 2Z',
    users:'M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm7-1a3 3 0 1 0 0-6m-7 9c-4 0-7 2-7 5v2h14v-2c0-3-3-5-7-5Zm7-1c3 0 6 2 6 5v2h-4',
    audit:'M5 3h14v18H5V3Zm3 5h8m-8 4h8m-8 4h5',
    'data-backups':'M5 4h14v16H5V4Zm2 0v6h10V4M8 20v-6h8v6',
    diagnostics:'M4 19h16M6 16l3-4 3 2 4-7 2 3',
  }
  return <svg className="nav-icon" viewBox="0 0 24 24" aria-hidden="true"><path d={paths[page]}/></svg>
}

function Application(){
  const {user,isLoading,logout}=useAuth();const [page,setPage]=useState<Page>('categories');const [navOpen,setNavOpen]=useState(false)
  const {requestNavigation}=useNavigationBlocker()
  const [backupAvailable,setBackupAvailable]=useState(false)
  const [sidebarCollapsed,setSidebarCollapsed]=useState(()=>{
    try{const saved=localStorage.getItem(sidebarPreferenceKey);return saved===null?window.matchMedia('(max-width: 1100px)').matches:saved==='true'}catch{return false}
  })
  const [recipeDish,setRecipeDish]=useState<Dish|null>(null);const [productionDish,setProductionDish]=useState<Dish|null>(null);const [dishListState,setDishListState]=useState<DishListState>(initialDishListState);const [editingMenu,setEditingMenu]=useState<Menu|null>(null);const [menuImportBatchId,setMenuImportBatchId]=useState<string|null>(null);const [purchaseId,setPurchaseId]=useState<string|null>(null);const [snapshotId,setSnapshotId]=useState<string|null>(null);const [requirementAdjustment,setRequirementAdjustment]=useState<OrderingAdjustmentDetail|null>(null)
  const [passwordOpen,setPasswordOpen]=useState(false),[passwordBusy,setPasswordBusy]=useState(false),[passwordError,setPasswordError]=useState('')
  useEffect(()=>{try{localStorage.setItem(sidebarPreferenceKey,String(sidebarCollapsed))}catch{/* UI preference remains in memory. */}},[sidebarCollapsed])
  useEffect(()=>{if(isLoading)return;setDiagnosticAdminAccess(user?.role==='admin');return()=>setDiagnosticAdminAccess(false)},[isLoading,user?.role])
  useLayoutEffect(()=>{if(!isLoading&&user)startPageObservation(page)},[isLoading,page,user])
  useEffect(()=>{if(!isLoading&&user)markPageMounted(page)},[isLoading,page,user])
  useEffect(()=>{
    if(!navOpen)return
    const close=(event:KeyboardEvent)=>{if(event.key==='Escape')setNavOpen(false)}
    window.addEventListener('keydown',close);return()=>window.removeEventListener('keydown',close)
  },[navOpen])
  useEffect(()=>{
    if(user?.role!=='admin')return
    const controller=new AbortController()
    apiRequest<{enabled:boolean}>('/data-backups/status',{signal:controller.signal})
      .then(result=>setBackupAvailable(result.enabled)).catch(()=>{if(!controller.signal.aborted)setBackupAvailable(false)})
    return ()=>controller.abort()
  },[user])
  if(isLoading)return <main className="shell"><LoadingState label="系統載入中…"/></main>
  if(!user)return <LoginPage/>
  const groups=user.role==='admin'?[...businessGroups,{...systemGroup,items:systemGroup.items.filter(([id])=>id!=='data-backups'||backupAvailable)}]:businessGroups
  function navigate(next:Page){requestNavigation(()=>{if(next==='requirements'||next==='order-adjustments')setRequirementAdjustment(null);if(next==='snapshots')setSnapshotId(null);setPage(next);setNavOpen(false)})}
  function openAdjustmentRequirements(detail:OrderingAdjustmentDetail){requestNavigation(()=>{setRequirementAdjustment(detail);setPage('requirements');setNavOpen(false)})}
  function openRequirementSnapshot(id:string){requestNavigation(()=>{setSnapshotId(id);setPage('snapshots');setNavOpen(false)})}
  async function changePassword(current:string,next:string,confirm:string){setPasswordBusy(true);setPasswordError('');try{await apiRequest('/users/me/change-password',{method:'POST',body:JSON.stringify({current_password:current,new_password:next,confirm_password:confirm})});setPasswordOpen(false);await logout()}catch(cause){setPasswordError(cause instanceof ApiError&&cause.status<500?cause.message:'密碼修改失敗，請稍後再試。')}finally{setPasswordBusy(false)}}
  const isActive=(id:NavPage)=>page===id||(id==='dishes'&&(page==='recipe'||page==='production-profile'))||(id==='menus'&&(page==='menu-editor'||page==='menu-import-review'))
  return <div className={`app-layout ${sidebarCollapsed?'sidebar-collapsed':''}`}>
    <header className="topbar"><button className="nav-toggle secondary" aria-label={navOpen?'關閉導覽':'開啟導覽'} aria-expanded={navOpen} onClick={()=>setNavOpen(v=>!v)}><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button><div><span className="brand">KitchenERP</span><small>廚房營運管理</small></div><div className="account"><span>{user.display_name}</span><button className="secondary" onClick={()=>requestNavigation(()=>{setPasswordError('');setPasswordOpen(true)})}>修改密碼</button><button className="secondary" onClick={()=>requestNavigation(()=>void logout())}>登出</button></div></header>
    <aside className={`sidebar ${navOpen?'is-open':''}`} aria-label="主要導覽">
      <div className="sidebar-controls"><button className="sidebar-toggle" aria-label={sidebarCollapsed?'展開側邊導覽':'收合側邊導覽'} aria-expanded={!sidebarCollapsed} title={sidebarCollapsed?'展開側邊導覽':'收合側邊導覽'} onClick={()=>setSidebarCollapsed(value=>!value)}><svg viewBox="0 0 24 24" aria-hidden="true"><path d={sidebarCollapsed?'m9 5 7 7-7 7':'m15 5-7 7 7 7'}/></svg><span>收合</span></button></div>
      <nav>{groups.map(group=><section className="nav-group" key={group.label}><h2>{group.label}</h2>{group.items.map(([id,label])=><button key={id} className={isActive(id)?'active':''} aria-current={isActive(id)?'page':undefined} aria-label={sidebarCollapsed?label:undefined} title={sidebarCollapsed?label:undefined} onClick={()=>navigate(id)}><NavIcon page={id}/><span>{label}</span></button>)}</section>)}</nav>
    </aside>
    {navOpen&&<button className="nav-backdrop" aria-label="關閉導覽" onClick={()=>setNavOpen(false)}/>}
    <main className="workspace" id="main-content">
      {page==='categories'&&<CategoriesPage/>}{page==='suppliers'&&<SuppliersPage/>}{page==='ingredients'&&<IngredientsPage/>}{page==='nutrition'&&<NutritionPage isAdmin={user.role==='admin'}/>}
      {page==='dishes'&&<DishesPage listState={dishListState} onListStateChange={setDishListState} onEditRecipe={dish=>{setRecipeDish(dish);navigate('recipe')}} onEditProduction={dish=>{setProductionDish(dish);navigate('production-profile')}}/>}{page==='recipe'&&recipeDish&&<RecipeEditor dish={recipeDish} onClose={()=>navigate('dishes')}/>} {page==='production-profile'&&productionDish&&<ProductionProfilePage dish={productionDish} isAdmin={user.role==='admin'} onClose={()=>navigate('dishes')}/>}
      {page==='menus'&&<MenusPage onOpen={menu=>{setEditingMenu(menu);navigate('menu-editor')}} onOpenImportDraft={batchId=>{setMenuImportBatchId(batchId);navigate('menu-import-review')}}/>}{page==='menu-editor'&&editingMenu&&<MenuEditor menu={editingMenu} onClose={()=>navigate('menus')}/>} {page==='menu-import-review'&&menuImportBatchId&&<MenuImportReviewPage batchId={menuImportBatchId} onClose={()=>navigate('menus')} onOpenMenu={menu=>{setEditingMenu(menu);navigate('menu-editor')}}/>}
      {page==='postpartum'&&<PostpartumCasesPage/>}
      {page==='postpartum-restrictions'&&<RestrictionGroupsPage/>}
      {page==='postpartum-menu-source'&&<PostpartumMenuSourcePage/>}
      {page==='postpartum-conflicts'&&<PostpartumConflictPage/>}
      {page==='postpartum-change-sheet'&&<PostpartumChangeSheetPage onOpenConflicts={()=>navigate('postpartum-conflicts')}/>}
      {page==='postpartum-catering-overview'&&<PostpartumCateringOverviewPage/>}
      {page==='kitchen'&&<KitchenOperationsPage/>}{page==='requirements'&&<RequirementsPage adjustmentContext={requirementAdjustment} onOpenSnapshot={openRequirementSnapshot}/>} {page==='order-adjustments'&&<OrderingAdjustmentsPage initialSheetId={requirementAdjustment?.id} onReview={openAdjustmentRequirements}/>} {page==='snapshots'&&<SnapshotsPage initialId={snapshotId} onPurchase={id=>{setPurchaseId(id);navigate('purchases')}}/>}{page==='purchases'&&<PurchasesPage initialId={purchaseId}/>}
      {page==='users'&&user.role==='admin'&&<UsersPage/>}{page==='audit'&&user.role==='admin'&&<AuditLogsPage/>}{page==='diagnostics'&&user.role==='admin'&&<PerformanceDiagnosticsPage/>}{page==='data-backups'&&user.role==='admin'&&backupAvailable&&<DataBackupsPage/>}
    </main>
    {passwordOpen&&<ChangePasswordDialog busy={passwordBusy} error={passwordError} onClose={()=>setPasswordOpen(false)} onSubmit={changePassword}/>}
  </div>
}

export function App(){return <NavigationBlockerProvider><Application/></NavigationBlockerProvider>}
