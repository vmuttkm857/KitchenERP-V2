from copy import deepcopy
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from app.domains.order_adjustments.reuse_review import is_new_or_changed, line_identity, matches_review, review_groups, same_review_set
from app.domains.order_adjustments.schemas import OrderingAdjustmentReuseReviewPublic, OrderingAdjustmentReuseReviewRequest


def evidence():
    line=NS(id=uuid4(),source_line_key="occurrence:recipe",source_signature="a"*64,
            source_menu_id=uuid4(),requirement_date=date(2026,11,18),source_meal_type_id=uuid4(),source_menu_dish_id=uuid4(),source_dish_id=uuid4())
    sheet=NS(id=uuid4(),source_fingerprint="b"*64,revision=2,lock_version=7)
    review=NS(sheet_id=sheet.id,source_fingerprint=sheet.source_fingerprint,sheet_revision=sheet.revision,reuse_lock_version=5,
              line_identities=[line_identity(line)],**{key:getattr(line,key) for key in ("source_menu_id","requirement_date","source_meal_type_id","source_menu_dish_id","source_dish_id")})
    return line,sheet,review


def test_saved_identity_survives_quantity_saves_but_never_uses_names():
    line,sheet,review=evidence()
    line.adjusted_quantity="900";line.dish_name_snapshot="renamed";sheet.lock_version+=1
    assert matches_review(review,sheet,{str(line.id):line})


@pytest.mark.parametrize("field",["source_menu_id","requirement_date","source_meal_type_id","source_menu_dish_id","source_dish_id","id","source_line_key","source_signature"])
def test_moved_rebuilt_or_replaced_source_is_not_matched(field):
    line,sheet,review=evidence();setattr(line,field,uuid4())
    assert not matches_review(review,sheet,{str(line.id):line})


@pytest.mark.parametrize("field,value",[("id",None),("source_fingerprint","different"),("revision",9),("lock_version",1)])
def test_sheet_and_source_versions_are_authoritative(field,value):
    line,sheet,review=evidence();setattr(sheet,field,value)
    assert not matches_review(review,sheet,{str(line.id):line})


def test_only_authoritative_new_changed_group_is_saved_once_per_dish():
    line,_,_=evidence();second=deepcopy(line);second.id=uuid4()
    lines=[line,second];before=deepcopy(lines)
    preview={"lines":[{"status":"no_match","reason_codes":["NO_MATCHING_OCCURRENCE"],"current_line_id":v.id} for v in lines]}
    assert review_groups(preview,lines)==[lines]
    for status,reasons in [("safe_to_reuse",[]),("reference_only",[]),("ambiguous",[]),("no_match",["NO_REUSABLE_ADJUSTMENT"])]:
        assert not is_new_or_changed({"status":status,"reason_codes":reasons})
    assert [v.__dict__ for v in lines]==[v.__dict__ for v in before]


def test_check_response_and_reloaded_database_timestamps_serialize_identically():
    moment=datetime(2026,11,18,1,2,3,tzinfo=UTC)
    # SQLAlchemy does not expire on commit: a just-set UTC check timestamp and
    # the reloaded PG session-zone value must represent the same API evidence.
    serialize=OrderingAdjustmentReuseReviewPublic.review_timestamp
    assert serialize(None,moment)==serialize(None,moment.astimezone(timezone(timedelta(hours=8))))
    assert serialize(None,None) is None


def test_repeated_mark_only_preserves_checked_records_and_rejects_different_sources():
    line,sheet,review=evidence();previous=uuid4()
    review.previous_sheet_id=previous;review.status="checked"
    assert same_review_set([review],[[line]],sheet,previous)
    assert not same_review_set([review],[[line]],sheet,uuid4())
    assert not same_review_set([],[],sheet,previous)
    review.status="invalidated"
    assert not same_review_set([review],[[line]],sheet,previous)


def test_duplicate_records_cannot_hide_a_missing_dish_in_idempotence_check():
    first,sheet,review=evidence();second=deepcopy(first);second.id=uuid4();second.source_menu_dish_id=uuid4()
    previous=uuid4();review.previous_sheet_id=previous;review.status="pending"
    assert not same_review_set([review,review],[[first],[second]],sheet,previous)


def test_mark_only_request_binds_comparison_and_source_without_accepting_arbitrary_lines():
    from pydantic import ValidationError
    current,previous=uuid4(),uuid4()
    body={"previous_sheet_id":previous,"current_lock_version":1,"previous_lock_version":2,
          "menu_pairs":[{"current_menu_id":current,"previous_menu_id":previous}],
          "expected_source_fingerprint":"a"*64,"expected_comparison_fingerprint":"b"*64}
    assert OrderingAdjustmentReuseReviewRequest.model_validate(body).current_lock_version==1
    for change in ({"selected_current_line_ids":[uuid4()]},{"line_ids":[uuid4()]},{"expected_comparison_fingerprint":"bad"},{"current_lock_version":0}):
        with pytest.raises(ValidationError):OrderingAdjustmentReuseReviewRequest.model_validate({**body,**change})
