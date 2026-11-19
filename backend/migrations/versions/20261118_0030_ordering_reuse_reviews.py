"""Persist source-bound dish checks after a successful quantity reuse.

Revision ID: 20261118_0030
Revises: 20261103_0029
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261118_0030"
down_revision = "20261103_0029"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ordering_adjustment_reuse_reviews",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("sheet_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("ordering_adjustment_sheets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("previous_sheet_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("sheet_revision", sa.Integer(), nullable=False),
        sa.Column("reuse_lock_version", sa.Integer(), nullable=False),
        sa.Column("source_menu_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("requirement_date", sa.Date(), nullable=False),
        sa.Column("source_meal_type_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_menu_dish_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_dish_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("line_identities", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("invalidation_reason", sa.String(40)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("checked_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT")),
        sa.UniqueConstraint("sheet_id", "batch_id", "source_menu_dish_id", name="uq_ordering_reuse_review_occurrence"),
        sa.CheckConstraint("status IN ('pending','checked','superseded','invalidated')", name="ck_ordering_reuse_review_status"),
        sa.CheckConstraint("sheet_revision >= 1 AND reuse_lock_version >= 1", name="ck_ordering_reuse_review_versions"),
        sa.CheckConstraint("(checked_at IS NULL) = (checked_by IS NULL) AND (status <> 'checked' OR checked_at IS NOT NULL) AND (status <> 'pending' OR checked_at IS NULL)", name="ck_ordering_reuse_review_checked_pair"),
        sa.CheckConstraint("jsonb_typeof(line_identities) = 'array' AND jsonb_array_length(line_identities) > 0", name="ck_ordering_reuse_review_lines"),
    )
    op.create_index("ix_ordering_reuse_review_sheet_status", "ordering_adjustment_reuse_reviews", ["sheet_id", "status"])


def downgrade():
    # Even completed/superseded records are human review history. Never discard
    # them silently merely to make an older Backend pass its readiness check.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM ordering_adjustment_reuse_reviews) THEN
            RAISE EXCEPTION 'REUSE_REVIEW_HISTORY_PREVENTS_DOWNGRADE';
        END IF;
    END $$""")
    op.drop_index("ix_ordering_reuse_review_sheet_status", table_name="ordering_adjustment_reuse_reviews")
    op.drop_table("ordering_adjustment_reuse_reviews")
