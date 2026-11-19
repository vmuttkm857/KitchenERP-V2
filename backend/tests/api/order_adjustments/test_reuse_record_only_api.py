"""Reviews-only persistence uses real PostgreSQL and synthetic menus."""
from concurrent.futures import ThreadPoolExecutor
import uuid

import pytest
from sqlalchemy import func, select

from app.domains.audit.models import AuditLog
from app.domains.audit.service import AuditLogService
from app.domains.menus.models import MenuDish
from app.domains.order_adjustments.models import OrderingAdjustmentReuseReview
from tests.api.order_adjustments.test_order_adjustments_api import create_sheet
from tests.api.requirements.test_requirements_api import auth, fixture, PASSWORD
from tests.menu_editor import save_editor


def setup(client,session,mode="new"):
    headers=auth(client,session);previous_menu,_,dishes,ingredients,_=fixture(client,headers)
    previous=create_sheet(client,headers,previous_menu).json()
    if mode not in {"empty","partial"}:
        response=client.patch(f"/api/v1/order-adjustments/{previous['id']}/lines",headers=headers,json={"lock_version":previous["lock_version"],"lines":[{"id":line["id"],"adjusted_quantity":"2"} for line in previous["lines"]]})
        assert response.status_code==200;previous=response.json()
    response=client.post(f"/api/v1/order-adjustments/{previous['id']}/confirm",headers=headers,json={"lock_version":previous["lock_version"]})
    assert response.status_code==200;previous=response.json()
    new=[]
    for i in range(2):
        dish=client.post("/api/v1/dishes",headers=headers,json={"code":"RECORD-NEW-"+str(i),"name":"合成待檢查菜色"+str(i)}).json()
        assert client.put(f"/api/v1/dishes/{dish['id']}/recipe",headers=headers,json={"items":[{"ingredient_id":ingredients[i]["id"],"quantity":"100","unit":"g","sort_order":1}]}).status_code==200
        new.append(dish)
    menu=client.post("/api/v1/menus",headers=headers,json={"name":"合成僅記錄待檢查菜單","start_date":"2026-09-08","end_date":"2026-09-08"}).json()
    meal=client.post(f"/api/v1/menus/{menu['id']}/meal-types",headers=headers,json={"name":"早餐","sort_order":1}).json()
    chosen=dishes[:1] if mode=="empty" else dishes[:1]+new if mode in {"mixed","partial"} else new
    assert save_editor(client,f"/api/v1/menus/{menu['id']}/editor",headers=headers,json={"slots":[{"menu_date":"2026-09-08","menu_meal_type_id":meal["id"],"dishes":[{"dish_id":dish["id"],"diner_count":10,"sort_order":i+1} for i,dish in enumerate(chosen)]}]}).status_code==200
    response=client.post("/api/v1/order-adjustments",headers=headers,json={"criteria":{"menu_ids":[menu["id"]]}})
    assert response.status_code==201;current=response.json();url=f"/api/v1/order-adjustments/{current['id']}"
    request={"previous_sheet_id":previous["id"],"current_lock_version":current["lock_version"],"previous_lock_version":previous["lock_version"],"menu_pairs":[{"previous_menu_id":previous_menu["id"],"current_menu_id":menu["id"]}]}
    preview=client.post(url+"/reuse-preview",headers=headers,json=request).json()
    return headers,current,url,request,preview


def record_payload(request,preview):
    return {**request,"expected_source_fingerprint":preview["current_source_fingerprint"],"expected_comparison_fingerprint":preview["comparison_fingerprint"]}


def test_zero_reusable_two_dishes_persist_without_applying_any_quantity(client,db_session):
    headers,current,url,request,preview=setup(client,db_session)
    assert preview["summary"]["safe_to_reuse"]==0 and preview["summary"]["no_match"]==2
    payload=record_payload(request,preview)
    assert client.post(url+"/reuse-reviews/record",json=payload).status_code==401
    recorded=client.post(url+"/reuse-reviews/record",headers=headers,json=payload)
    assert recorded.status_code==200,recorded.text;recorded=recorded.json()
    assert recorded["lines"]==current["lines"]
    assert recorded["status"]=="draft" and recorded["reuse_applied_at"] is None and recorded["last_reuse_source_sheet_id"] is None and recorded["reuse_applied_by"] is None
    assert len(recorded["reuse_reviews"])==2 and all(r["status"]=="pending" and r["applicable"] for r in recorded["reuse_reviews"])
    assert len({r["batch_id"] for r in recorded["reuse_reviews"]})==1
    assert {r["source_menu_dish_id"] for r in recorded["reuse_reviews"]}=={line["source_menu_dish_id"] for line in recorded["lines"]}
    assert client.get(url,headers=headers).json()["reuse_reviews"]==recorded["reuse_reviews"]
    token=client.post("/api/v1/auth/login",json={"username":"requirements_admin","password":PASSWORD}).json()["access_token"]
    reloaded=client.get(url,headers={"Authorization":"Bearer "+token}).json()
    assert reloaded["reuse_reviews"]==recorded["reuse_reviews"]
    review=recorded["reuse_reviews"][0]
    checked=client.post(url+f"/reuse-reviews/{review['id']}/check",headers=headers,json={"lock_version":recorded["lock_version"]})
    assert checked.status_code==200;checked=checked.json()
    assert checked["lines"]==current["lines"] and sum(r["status"]=="checked" for r in checked["reuse_reviews"])==1
    assert client.get(url,headers=headers).json()["reuse_reviews"]==checked["reuse_reviews"]
    # A new preview of the exact same set is idempotent and cannot reset checked.
    request["current_lock_version"]=checked["lock_version"]
    fresh=client.post(url+"/reuse-preview",headers=headers,json=request).json()
    repeated=client.post(url+"/reuse-reviews/record",headers=headers,json=record_payload(request,fresh))
    assert repeated.status_code==200 and repeated.json()["lock_version"]==checked["lock_version"]
    assert repeated.json()["reuse_reviews"]==checked["reuse_reviews"]
    assert db_session.scalar(select(func.count()).select_from(OrderingAdjustmentReuseReview))==2
    assert db_session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=="ordering_adjustment_reuse_reviews_record"))==1
    assert db_session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=="ordering_adjustment_reuse"))==0


@pytest.mark.parametrize("mode,count",[("empty",0),("partial",2)])
def test_only_true_eligible_items_can_be_recorded_without_empty_batches(client,db_session,mode,count):
    headers,current,url,request,preview=setup(client,db_session,mode)
    assert preview["summary"]["safe_to_reuse"]==0
    qualified=[row for row in preview["lines"] if row["status"]=="no_match" and "NO_REUSABLE_ADJUSTMENT" not in row["reason_codes"]]
    assert len(qualified)==count
    response=client.post(url+"/reuse-reviews/record",headers=headers,json=record_payload(request,preview))
    if not count:
        assert response.status_code==409 and response.json()["detail"]["code"]=="REUSE_REVIEW_EMPTY"
        assert db_session.scalar(select(func.count()).select_from(OrderingAdjustmentReuseReview))==0
        assert client.get(url,headers=headers).json()["lock_version"]==current["lock_version"]
    else:
        assert response.status_code==200;body=response.json()
        assert body["lines"]==current["lines"]
        assert {key for review in body["reuse_reviews"] for key in review["line_ids"]}=={row["current_line_id"] for row in qualified}


def test_available_quantities_keep_the_single_combined_apply_path(client,db_session):
    headers,current,url,request,preview=setup(client,db_session,"mixed")
    response=client.post(url+"/reuse-reviews/record",headers=headers,json=record_payload(request,preview))
    assert response.status_code==409 and response.json()["detail"]["code"]=="REUSE_QUANTITY_APPLY_REQUIRED"
    selected=[line["current_line_id"] for line in preview["lines"] if line["status"]=="safe_to_reuse"]
    assert selected
    response=client.post(url+"/reuse",headers=headers,json={**request,"selected_current_line_ids":selected})
    assert response.status_code==200;result=response.json()
    assert all(line["adjusted_quantity"]=="2.000000" for line in result["lines"] if line["id"] in selected)
    assert len(result["reuse_reviews"])==2 and len({r["batch_id"] for r in result["reuse_reviews"]})==1
    assert result["reuse_applied_at"] is not None


def test_stale_binding_version_and_arbitrary_line_ids_do_not_write_records(client,db_session):
    headers,current,url,request,preview=setup(client,db_session);payload=record_payload(request,preview)
    for change,expected in [({"expected_comparison_fingerprint":"0"*64},409),({"expected_source_fingerprint":"0"*64},409),({"current_lock_version":current["lock_version"]+1},409),({"previous_lock_version":request["previous_lock_version"]+1},409),({"line_ids":[str(uuid.uuid4())]},422)]:
        assert client.post(url+"/reuse-reviews/record",headers=headers,json={**payload,**change}).status_code==expected
    source=db_session.get(MenuDish,current["lines"][0]["source_menu_dish_id"]);source.diner_count+=1;db_session.commit()
    response=client.post(url+"/reuse-reviews/record",headers=headers,json=payload)
    assert response.status_code==409 and response.json()["detail"]["code"]=="ADJUSTMENT_STALE"
    assert db_session.scalar(select(func.count()).select_from(OrderingAdjustmentReuseReview))==0


def test_record_failure_rolls_back_entire_batch_and_version(client,db_session,monkeypatch):
    headers,current,url,request,preview=setup(client,db_session)
    original=AuditLogService.record
    def fail(self,**kwargs):
        if kwargs["action"]=="ordering_adjustment_reuse_reviews_record":
            self.session.flush()
            raise RuntimeError("synthetic rollback")
        return original(self,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(AuditLogService,"record",fail)
        assert client.post(url+"/reuse-reviews/record",headers=headers,json=record_payload(request,preview)).status_code>=400
    saved=client.get(url,headers=headers).json()
    assert saved["lines"]==current["lines"] and saved["lock_version"]==current["lock_version"] and saved["reuse_reviews"]==[]


def test_confirmed_or_wrong_menu_cannot_record_reviews(client,db_session):
    headers,current,url,request,preview=setup(client,db_session);payload=record_payload(request,preview)
    wrong={**payload,"menu_pairs":[{"current_menu_id":str(uuid.uuid4()),"previous_menu_id":request["menu_pairs"][0]["previous_menu_id"]}]}
    assert client.post(url+"/reuse-reviews/record",headers=headers,json=wrong).status_code==409
    confirmed=client.post(url+"/confirm",headers=headers,json={"lock_version":current["lock_version"]})
    assert confirmed.status_code==200;confirmed=confirmed.json()
    response=client.post(url+"/reuse-reviews/record",headers=headers,json={**payload,"current_lock_version":confirmed["lock_version"]})
    assert response.status_code==409 and response.json()["detail"]["code"]=="INVALID_ADJUSTMENT_STATUS"
    assert db_session.scalar(select(func.count()).select_from(OrderingAdjustmentReuseReview))==0


def test_concurrent_duplicate_recording_has_one_version_winner(client,db_session):
    headers,current,url,request,preview=setup(client,db_session);payload=record_payload(request,preview)
    def record(unused):return client.post(url+"/reuse-reviews/record",headers=headers,json=payload).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:statuses=list(pool.map(record,range(2)))
    assert sorted(statuses)==[200,409]
    assert db_session.scalar(select(func.count()).select_from(OrderingAdjustmentReuseReview))==2
    assert len({r.batch_id for r in db_session.scalars(select(OrderingAdjustmentReuseReview))})==1
