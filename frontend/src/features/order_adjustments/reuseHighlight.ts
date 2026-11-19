import type {OrderingAdjustmentDetail,OrderingAdjustmentReuseLine,OrderingAdjustmentReusePreview} from './types'

// Use the authoritative preview classification, never a name or missing quantity.
export function isNewOrChangedReuseLine(line:OrderingAdjustmentReuseLine){
  return line.status==='no_match'&&!line.reason_codes.includes('NO_REUSABLE_ADJUSTMENT')
}

export function recordableReuseLineIds(preview:OrderingAdjustmentReusePreview,current:OrderingAdjustmentDetail){
  if(preview.current_sheet_id!==current.id||preview.current_lock_version!==current.lock_version||preview.current_source_fingerprint!==current.source_fingerprint)return new Set<string>()
  const byId=new Map(current.lines.map(line=>[line.id,line]))
  return new Set(preview.lines.filter(item=>{
    const line=byId.get(item.current_line_id)
    return isNewOrChangedReuseLine(item)&&line&&line.source_menu_id===item.current_menu_id&&line.requirement_date===item.requirement_date
  }).map(item=>item.current_line_id))
}

export function pendingReuseReviews(detail:OrderingAdjustmentDetail){
  if(detail.stale)return []
  const byId=new Map(detail.lines.map(line=>[line.id,line]))
  return (detail.reuse_reviews??[]).filter(review=>review.status==='pending'&&review.applicable
    &&review.source_fingerprint===detail.source_fingerprint&&review.sheet_revision===detail.revision
    &&review.reuse_lock_version<=detail.lock_version&&review.line_ids.length>0&&review.line_ids.every(id=>{
      const line=byId.get(id)
      return line&&line.source_menu_id===review.source_menu_id&&line.requirement_date===review.requirement_date
        &&line.source_meal_type_id===review.source_meal_type_id&&line.source_menu_dish_id===review.source_menu_dish_id&&line.source_dish_id===review.source_dish_id
    }))
}

export function pendingReuseLineIds(detail:OrderingAdjustmentDetail):Set<string>{
  return new Set(pendingReuseReviews(detail).flatMap(review=>review.line_ids))
}
