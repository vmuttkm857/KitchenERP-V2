"""Real PostgreSQL persistence/transaction checks, with synthetic menus only."""
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import func, select

from app.domains.audit.models import AuditLog
from app.domains.audit.service import AuditLogService
from app.domains.menus.models import MenuDish
from app.domains.order_adjustments.models import OrderingAdjustmentReuseReview
from app.domains.users.schemas import CreateUserCommand
from app.domains.users.service import UserService
from tests.api.order_adjustments.test_order_adjustments_api import create_sheet
from tests.api.requirements.test_requirements_api import PASSWORD, auth, fixture
from tests.menu_editor import save_editor


def setup_reuse(client,session):
    headers=auth(client,session);menu,_,dishes,ingredients,_=fixture(client,headers)
    previous=create_sheet(client,headers,menu).json()
    response=client.patch(f"/api/v1/order-adjustments/{previous['id']}/lines",headers=headers,json={"lock_version":previous["lock_version"],"lines":[{"id":line["id"],"adjusted_quantity":"2"} for line in previous["lines"]]})
    assert response.status_code==200;previous=response.json()
    previous=client.post(f"/api/v1/order-adjustments/{previous['id']}/confirm",headers=headers,json={"lock_version":previous["lock_version"]}).json()
    category=client.get("/api/v1/categories/dish",headers=headers).json()["items"][0]["id"]
    dish=client.post("/api/v1/dishes",headers=headers,json={"code":"NEW-REVIEW","name":"合成新菜","category_id":category}).json()
    response=client.put(f"/api/v1/dishes/{dish['id']}/recipe",headers=headers,json={"items":[{"ingredient_id":item["id"],"quantity":"100","unit":"g","sort_order":i} for i,item in enumerate(ingredients[:2],1)]})
    assert response.status_code==200
    current_menu=client.post("/api/v1/menus",headers=headers,json={"name":"合成沿用檢查菜單","start_date":"2026-09-08","end_date":"2026-09-08"}).json()
    meal=client.post(f"/api/v1/menus/{current_menu['id']}/meal-types",headers=headers,json={"name":"早餐","sort_order":1}).json()
    assert save_editor(client,f"/api/v1/menus/{current_menu['id']}/editor",headers=headers,json={"slots":[{"menu_date":"2026-09-08","menu_meal_type_id":meal["id"],"dishes":[{"dish_id":dishes[0]["id"],"diner_count":10,"sort_order":1},{"dish_id":dish["id"],"diner_count":10,"sort_order":2}]}]}).status_code==200
    current=client.post("/api/v1/order-adjustments",headers=headers,json={"criteria":{"menu_ids":[current_menu["id"]]}}).json()
    payload={"previous_sheet_id":previous["id"],"current_lock_version":current["lock_version"],"previous_lock_version":previous["lock_version"],"menu_pairs":[{"previous_menu_id":menu["id"],"current_menu_id":current_menu["id"]}]}
    url=f"/api/v1/order-adjustments/{current['id']}"
    response=client.post(url+"/reuse-preview",headers=headers,json=payload);assert response.status_code==200
    preview=response.json()
    payload["selected_current_line_ids"]=[line["current_line_id"] for line in preview["lines"] if line["status"]=="safe_to_reuse"]
    assert len(payload["selected_current_line_ids"])==2 and preview["summary"]["no_match"]==2
    return headers,current,url,payload


def apply(client,headers,url,payload):
    response=client.post(url+"/reuse",headers=headers,json=payload)
    assert response.status_code==200,response.text
    result=response.json();assert len(result["reuse_reviews"])==1
    return result


def quantities(detail):
    return [(line["id"],line["adjusted_quantity"],line["adjusted_unit"],line["review_required"]) for line in detail["lines"]]


def test_preview_has_no_side_effect_and_apply_is_visible_to_another_user(client,db_session):
    headers,current,url,payload=setup_reuse(client,db_session)
    assert current["reuse_reviews"]==[]
    assert db_session.scalar(select(func.count()).select_from(OrderingAdjustmentReuseReview))==0
    result=apply(client,headers,url,payload);review=result["reuse_reviews"][0]
    assert review["status"]=="pending" and review["applicable"] and len(review["line_ids"])==2
    assert {line["source_menu_dish_id"] for line in result["lines"] if line["id"] in review["line_ids"]}=={review["source_menu_dish_id"]}
    assert all(line["adjusted_quantity"] is None for line in result["lines"] if line["id"] in review["line_ids"])
    UserService(db_session).create_user(CreateUserCommand(username="review_reader",password=PASSWORD,display_name="Synthetic reader",role="user"))
    token=client.post("/api/v1/auth/login",json={"username":"review_reader","password":PASSWORD}).json()["access_token"]
    assert client.get(url,headers={"Authorization":f"Bearer {token}"}).json()["reuse_reviews"]==result["reuse_reviews"]


def test_save_does_not_check_but_explicit_check_persists_without_changing_quantities(client,db_session):
    headers,_,url,payload=setup_reuse(client,db_session);result=apply(client,headers,url,payload);review=result["reuse_reviews"][0]
    response=client.patch(url+"/lines",headers=headers,json={"lock_version":result["lock_version"],"lines":[{"id":review["line_ids"][0],"adjusted_quantity":"7"}]})
    assert response.status_code==200;result=response.json();assert result["reuse_reviews"][0]["status"]=="pending"
    before=quantities(result);check_url=url+f"/reuse-reviews/{review['id']}/check"
    assert client.post(check_url,json={"lock_version":result["lock_version"]}).status_code==401
    checked=client.post(check_url,headers=headers,json={"lock_version":result["lock_version"]})
    assert checked.status_code==200;checked=checked.json()
    assert checked["status"]=="draft" and quantities(checked)==before
    item=checked["reuse_reviews"][0];assert item["status"]=="checked" and item["checked_by"] and item["checked_at"]
    assert client.get(url,headers=headers).json()["reuse_reviews"]==checked["reuse_reviews"]
    retry=client.post(check_url,headers=headers,json={"lock_version":checked["lock_version"]})
    assert retry.status_code==200 and retry.json()["lock_version"]==checked["lock_version"]
    assert client.post(check_url,headers=headers,json={"lock_version":result["lock_version"]}).status_code==409
    assert db_session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=="ordering_adjustment_reuse_review_checked"))==1


def test_failed_apply_rolls_back_quantities_and_new_review_records(client,db_session,monkeypatch):
    headers,current,url,payload=setup_reuse(client,db_session)
    original=AuditLogService.record
    def fail(self,**kwargs):
        if kwargs["action"]=="ordering_adjustment_reuse":
            self.session.flush()  # prove both writes have reached PG before rollback
            raise RuntimeError("synthetic transaction failure")
        return original(self,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(AuditLogService,"record",fail)
        assert client.post(url+"/reuse",headers=headers,json=payload).status_code>=400
    saved=client.get(url,headers=headers).json()
    assert saved["reuse_reviews"]==[] and quantities(saved)==quantities(current) and saved["lock_version"]==current["lock_version"]


def test_reapply_replaces_batch_and_old_lock_or_unknown_line_cannot_add_records(client,db_session):
    headers,_,url,payload=setup_reuse(client,db_session);result=apply(client,headers,url,payload);old=result["reuse_reviews"][0]
    assert client.post(url+"/reuse",headers=headers,json=payload).status_code==409
    bad={**payload,"current_lock_version":result["lock_version"],"selected_current_line_ids":[str(uuid.uuid4())]}
    assert client.post(url+"/reuse",headers=headers,json=bad).status_code==409
    # Remove a reused manual adjustment via the ordinary save so the original
    # matching rules offer it again; no classifications are forged by the client.
    result=client.patch(url+"/lines",headers=headers,json={"lock_version":result["lock_version"],"lines":[{"id":payload["selected_current_line_ids"][0],"adjusted_quantity":None}]}).json()
    checked=client.post(url+f"/reuse-reviews/{old['id']}/check",headers=headers,json={"lock_version":result["lock_version"]}).json()
    payload.update(current_lock_version=checked["lock_version"],selected_current_line_ids=[payload["selected_current_line_ids"][0]])
    fresh=apply(client,headers,url,payload);assert fresh["reuse_reviews"][0]["status"]=="pending"
    assert fresh["reuse_reviews"][0]["batch_id"]!=old["batch_id"]
    db_session.expire_all();prior=db_session.get(OrderingAdjustmentReuseReview,old["id"])
    assert prior.status=="superseded" and prior.checked_at is not None


def test_source_sync_invalidates_without_name_matching_and_manual_save_keeps_red_review(client,db_session):
    headers,_,url,payload=setup_reuse(client,db_session);result=apply(client,headers,url,payload);review=result["reuse_reviews"][0]
    source=db_session.get(MenuDish,review["source_menu_dish_id"]);source.diner_count+=1;db_session.commit()
    stale=client.get(url,headers=headers).json();assert not stale["reuse_reviews"][0]["applicable"] and stale["reuse_review_recompare_required"]
    assert client.post(url+f"/reuse-reviews/{review['id']}/check",headers=headers,json={"lock_version":result["lock_version"]}).status_code==409
    preview=client.post(url+"/sync-preview",headers=headers,json={"lock_version":result["lock_version"]}).json()
    response=client.post(url+"/sync",headers=headers,json={"lock_version":result["lock_version"],"expected_source_fingerprint":preview["preview_source_fingerprint"]})
    assert response.status_code==200;result=response.json()
    assert result["reuse_reviews"][0]["status"]=="invalidated" and result["reuse_review_recompare_required"]
    assert client.post(url+f"/reuse-reviews/{review['id']}/check",headers=headers,json={"lock_version":result["lock_version"]}).status_code==409


def test_check_does_not_clear_red_review_or_modify_confirmed_sheet(client,db_session):
    headers,_,url,payload=setup_reuse(client,db_session);result=apply(client,headers,url,payload);review=result["reuse_reviews"][0]
    from app.domains.order_adjustments.models import OrderingAdjustmentLine
    row=db_session.get(OrderingAdjustmentLine,review["line_ids"][0]);row.review_required=True;db_session.commit()
    checked=client.post(url+f"/reuse-reviews/{review['id']}/check",headers=headers,json={"lock_version":result["lock_version"]})
    assert checked.status_code==200;result=checked.json()
    assert next(line for line in result["lines"] if line["id"]==review["line_ids"][0])["review_required"]
    result=client.post(url+"/confirm",headers=headers,json={"lock_version":result["lock_version"]}).json()
    response=client.post(url+f"/reuse-reviews/{review['id']}/check",headers=headers,json={"lock_version":result["lock_version"]})
    assert response.status_code==409 and response.json()["detail"]["code"]=="INVALID_ADJUSTMENT_STATUS"


def test_two_simultaneous_checks_serialize_with_one_version_winner(client,db_session):
    headers,_,url,payload=setup_reuse(client,db_session);result=apply(client,headers,url,payload);review=result["reuse_reviews"][0]
    endpoint=url+f"/reuse-reviews/{review['id']}/check"
    from fastapi.testclient import TestClient
    from app.main import app
    def check(_):
        with TestClient(app) as peer:
            return peer.post(endpoint,headers=headers,json={"lock_version":result["lock_version"]}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses=list(pool.map(check,range(2)))
    assert sorted(statuses)==[200,409]
    assert client.get(url,headers=headers).json()["reuse_reviews"][0]["status"]=="checked"
