"""Per-application resume edits

- application_resumes: the edited resume for one application (user_id FK and
  application_id FK ON DELETE CASCADE, unique per application; base_parse_id
  ON DELETE SET NULL). Consumer-only; no rec_* tables, no cross-product FKs.
- resume_edit_events.application_id (FK ON DELETE CASCADE); parsed_resume_id
  becomes nullable (an event belongs to a library resume OR an application).

Revision ID: 0047_application_resumes
Revises: 0046_resume_editor
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

revision = "0047_application_resumes"
down_revision = "0046_resume_editor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("application_resumes"):
        op.create_table(
            "application_resumes",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("application_id", sa.Integer(),
                      sa.ForeignKey("job_applications.id", ondelete="CASCADE"), nullable=False),
            sa.Column("base_parse_id", sa.Integer(),
                      sa.ForeignKey("parsed_resume_data.id", ondelete="SET NULL"), nullable=True),
            sa.Column("structured_json", sa.Text(), nullable=False),
            sa.Column("answers_text", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("application_id", name="uq_application_resume_app"),
        )
        op.create_index("ix_application_resumes_user_id", "application_resumes", ["user_id"])
        op.create_index("ix_application_resumes_application_id", "application_resumes", ["application_id"])

    cols = {c["name"] for c in insp.get_columns("resume_edit_events")}
    with op.batch_alter_table("resume_edit_events") as b:
        if "application_id" not in cols:
            b.add_column(sa.Column("application_id", sa.Integer(), nullable=True))
            b.create_foreign_key("fk_resume_edit_events_app", "job_applications", ["application_id"], ["id"],
                                 ondelete="CASCADE")
            b.create_index("ix_resume_edit_events_application_id", ["application_id"])
        b.alter_column("parsed_resume_id", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    op.execute("DELETE FROM resume_edit_events WHERE parsed_resume_id IS NULL")
    with op.batch_alter_table("resume_edit_events") as b:
        b.alter_column("parsed_resume_id", existing_type=sa.Integer(), nullable=False)
        b.drop_index("ix_resume_edit_events_application_id")
        b.drop_constraint("fk_resume_edit_events_app", type_="foreignkey")
        b.drop_column("application_id")
    op.drop_index("ix_application_resumes_application_id", table_name="application_resumes")
    op.drop_index("ix_application_resumes_user_id", table_name="application_resumes")
    op.drop_table("application_resumes")
