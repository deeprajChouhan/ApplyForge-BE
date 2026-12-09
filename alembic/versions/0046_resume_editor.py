"""Resume editor: edited resume versions + edit log

- parsed_resume_data.source_parse_id (self FK, ON DELETE SET NULL) and
  edited_at: an "Edited" version is a new row copied from the upload; the
  original parse is never modified.
- resume_edit_events: append-only log of manual / AI edits (user_id FK
  ON DELETE CASCADE, parsed_resume_id FK ON DELETE CASCADE). Consumer-only;
  no rec_* tables, no cross-product FKs.

Revision ID: 0046_resume_editor
Revises: 0045_linkedin_profile_optimizer
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

revision = "0046_resume_editor"
down_revision = "0045_linkedin_profile_optimizer"
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    cols = _cols("parsed_resume_data")
    with op.batch_alter_table("parsed_resume_data") as b:
        if "source_parse_id" not in cols:
            b.add_column(sa.Column("source_parse_id", sa.Integer(), nullable=True))
            b.create_foreign_key(
                "fk_parsed_resume_source", "parsed_resume_data", ["source_parse_id"], ["id"], ondelete="SET NULL"
            )
            b.create_index("ix_parsed_resume_data_source_parse_id", ["source_parse_id"])
        if "edited_at" not in cols:
            b.add_column(sa.Column("edited_at", sa.DateTime(), nullable=True))

    if not sa.inspect(op.get_bind()).has_table("resume_edit_events"):
        op.create_table(
            "resume_edit_events",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("parsed_resume_id", sa.Integer(),
                      sa.ForeignKey("parsed_resume_data.id", ondelete="CASCADE"), nullable=False),
            sa.Column("section", sa.String(30), nullable=False),
            sa.Column("item_index", sa.Integer(), nullable=True),
            sa.Column("action", sa.String(30), nullable=False),
            sa.Column("source", sa.String(10), nullable=False, server_default="manual"),
            sa.Column("instruction", sa.Text(), nullable=True),
            sa.Column("before_json", sa.Text(), nullable=True),
            sa.Column("after_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_resume_edit_events_user_id", "resume_edit_events", ["user_id"])
        op.create_index("ix_resume_edit_events_parsed_resume_id", "resume_edit_events", ["parsed_resume_id"])


def downgrade() -> None:
    op.drop_index("ix_resume_edit_events_parsed_resume_id", table_name="resume_edit_events")
    op.drop_index("ix_resume_edit_events_user_id", table_name="resume_edit_events")
    op.drop_table("resume_edit_events")
    with op.batch_alter_table("parsed_resume_data") as b:
        b.drop_index("ix_parsed_resume_data_source_parse_id")
        b.drop_constraint("fk_parsed_resume_source", type_="foreignkey")
        b.drop_column("edited_at")
        b.drop_column("source_parse_id")
