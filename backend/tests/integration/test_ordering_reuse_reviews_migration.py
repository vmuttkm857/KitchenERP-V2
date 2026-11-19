"""Run only on the guarded, disposable PostgreSQL migration database."""
from datetime import date
import json
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.domains.order_adjustments.models import OrderingAdjustmentReuseReview, OrderingAdjustmentSheet
from app.domains.snapshots.models import RequirementSnapshot
from app.domains.users.models import User


def config():
    root=Path(__file__).resolve().parents[2]
    value=Config(str(root/"alembic.ini"));value.set_main_option("script_location",str(root/"migrations"))
    return value


def catalog(engine):
    inspector=inspect(engine)
    return json.dumps({table:(inspector.get_columns(table),inspector.get_indexes(table),inspector.get_foreign_keys(table))
            for table in inspector.get_table_names() if table not in {"alembic_version","ordering_adjustment_reuse_reviews"}},sort_keys=True,default=str)


def seed_review(connection):
    actor,snapshot,sheet=uuid4(),uuid4(),uuid4();fingerprint=uuid4().hex*2
    connection.execute(User.__table__.insert().values(id=actor,username="review-"+actor.hex,password_hash="synthetic-not-loginable",display_name="Migration actor",role="admin"))
    connection.execute(RequirementSnapshot.__table__.insert().values(id=snapshot,fingerprint=fingerprint,criteria_fingerprint=fingerprint,content_fingerprint=fingerprint,revision=1,snapshot_kind="ordering_adjustment",criteria={},source_menus=[],anomaly_snapshot=[],anomaly_summary={},known_estimated_cost=0,created_by=actor))
    connection.execute(OrderingAdjustmentSheet.__table__.insert().values(id=sheet,baseline_snapshot_id=snapshot,source_fingerprint=fingerprint,criteria_fingerprint=fingerprint,revision=1,lock_version=1,created_by=actor,updated_by=actor))
    return dict(id=uuid4(),sheet_id=sheet,batch_id=uuid4(),previous_sheet_id=uuid4(),source_fingerprint=fingerprint,sheet_revision=1,reuse_lock_version=1,source_menu_id=uuid4(),requirement_date=date(2026,11,18),source_meal_type_id=uuid4(),source_menu_dish_id=uuid4(),source_dish_id=uuid4(),line_identities=[{"line_id":str(uuid4()),"source_line_key":"synthetic","source_signature":"a"*64}],status="pending",created_by=actor,updated_by=actor)


def test_0030_upgrade_preserves_existing_schema_and_can_downgrade_empty_table(migrated_test_database):
    engine=migrated_test_database
    command.downgrade(config(),"20261103_0029");before=catalog(engine)
    command.upgrade(config(),"20261118_0030")
    assert catalog(engine)==before
    inspector=inspect(engine)
    assert "ordering_adjustment_reuse_reviews" in inspector.get_table_names()
    assert {item["name"] for item in inspector.get_check_constraints("ordering_adjustment_reuse_reviews")}=={
        "ck_ordering_reuse_review_status","ck_ordering_reuse_review_versions","ck_ordering_reuse_review_checked_pair","ck_ordering_reuse_review_lines"}
    command.upgrade(config(),"head")
    command.downgrade(config(),"20261103_0029")
    assert "ordering_adjustment_reuse_reviews" not in inspect(engine).get_table_names()
    command.upgrade(config(),"head")


def test_downgrade_refuses_even_completed_human_review_history(migrated_test_database):
    engine=migrated_test_database
    with engine.begin() as connection:
        values=seed_review(connection)
        connection.execute(OrderingAdjustmentReuseReview.__table__.insert().values(**values))
    with pytest.raises(DBAPIError,match="REUSE_REVIEW_HISTORY_PREVENTS_DOWNGRADE"):
        command.downgrade(config(),"20261103_0029")
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version"))=="20261118_0030"
        assert connection.scalar(text("SELECT count(*) FROM ordering_adjustment_reuse_reviews"))==1


def test_review_constraints_and_foreign_keys_are_enforced_by_postgresql(migrated_test_database):
    engine=migrated_test_database
    with engine.begin() as connection:
        values=seed_review(connection)
        connection.execute(OrderingAdjustmentReuseReview.__table__.insert().values(**values))
    for change in ({"status":"bogus"},{"status":"checked"},{"line_identities":[]},{"reuse_lock_version":0},{"sheet_id":uuid4()}):
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(OrderingAdjustmentReuseReview.__table__.insert().values(**{**values,"id":uuid4(),"batch_id":uuid4(),**change}))
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(OrderingAdjustmentReuseReview.__table__.insert().values(**{**values,"id":uuid4()}))
