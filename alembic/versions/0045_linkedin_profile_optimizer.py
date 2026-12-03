"""LinkedIn Profile Optimizer + extension feature flags

- FeatureFlag gains job_clipper and linkedin_optimizer (MySQL ENUM extended on
  user_features.feature and usage_events.feature; other dialects store a string).
- Grants, once: job_clipper to every existing user (the extension was open to
  all signed-in users until now, so nobody loses it), linkedin_optimizer to
  existing pro / enterprise users. Later admin revocations are respected —
  this is a one-time grant, not a startup backfill.
- user_profiles.linkedin_url: the user's own canonical /in/ URL.
- linkedin_profile_snapshots, linkedin_profile_audits (user_id FK ON DELETE
  CASCADE). Consumer-only; no rec_* tables, no cross-product FKs.

Revision ID: 0045_linkedin_profile_optimizer
Revises: 0044_usage_metering_quotas
Create Date: 2026-12-03
"""
from alembic import op
import sqlalchemy as sa

revision = "0045_linkedin_profile_optimizer"
down_revision = "0044_usage_metering_quotas"
branch_labels = None
depends_on = None

# Full ordered list of ENUM values (append only — never reorder)
_OLD_FLAGS = (
    "'jd_analyze','applications','kanban','resume','chat','multi_resume','job_crawler',"
    "'job_discovery','interview_practice','package_generation'"
)
_ALL_FLAGS = _OLD_FLAGS + ",'job_clipper','linkedin_optimizer'"


def _insp():
    return sa.inspect(op.get_bind())


def _grant(feature: str, plans: tuple[str, ...] | None) -> None:
    """Insert an enabled user_features row for every matching user that has none."""
    plan_filter = ""
    if plans:
        plan_filter = " AND u.plan IN (" + ",".join(f"'{p}'" for p in plans) + ")"
    op.execute(
        "INSERT INTO user_features (user_id, feature, enabled, created_at, updated_at) "
        f"SELECT u.id, '{feature}', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM users u "
        "WHERE NOT EXISTS (SELECT 1 FROM user_features f "
        f"WHERE f.user_id = u.id AND f.feature = '{feature}')" + plan_filter
    )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        op.execute(f"ALTER TABLE user_features MODIFY COLUMN feature ENUM({_ALL_FLAGS}) NOT NULL")
        op.execute(f"ALTER TABLE usage_events MODIFY COLUMN feature ENUM({_ALL_FLAGS}) NULL")

    insp = _insp()
    if insp.has_table("users") and insp.has_table("user_features"):
        _grant("job_clipper", None)
        _grant("linkedin_optimizer", ("pro", "enterprise"))

    if insp.has_table("user_profiles"):
        cols = {c["name"] for c in insp.get_columns("user_profiles")}
        if "linkedin_url" not in cols:
            with op.batch_alter_table("user_profiles") as b:
                b.add_column(sa.Column("linkedin_url", sa.String(255), nullable=True))

    if not insp.has_table("linkedin_profile_snapshots"):
        op.create_table(
            "linkedin_profile_snapshots",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("source", sa.String(20), nullable=False, server_default="extension"),
            sa.Column("linkedin_url", sa.String(255), nullable=True),
            sa.Column("profile_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_linkedin_profile_snapshots_user_id", "linkedin_profile_snapshots", ["user_id"])
        op.create_index("ix_li_snapshots_user_created", "linkedin_profile_snapshots", ["user_id", "created_at"])

    if not insp.has_table("linkedin_profile_audits"):
        op.create_table(
            "linkedin_profile_audits",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("snapshot_id", sa.Integer(),
                      sa.ForeignKey("linkedin_profile_snapshots.id", ondelete="CASCADE"), nullable=False),
            sa.Column("source_resume_id", sa.Integer(),
                      sa.ForeignKey("parsed_resume_data.id", ondelete="SET NULL"), nullable=True),
            sa.Column("score", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tier", sa.String(10), nullable=False, server_default="Low"),
            sa.Column("scorer_version", sa.String(40), nullable=False, server_default=""),
            sa.Column("jobs_considered", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("breakdown_json", sa.Text(), nullable=False),
            sa.Column("consistency_json", sa.Text(), nullable=False),
            sa.Column("gaps_json", sa.Text(), nullable=False),
            sa.Column("rewrites_status", sa.String(20), nullable=False, server_default="none"),
            sa.Column("rewrites_json", sa.Text(), nullable=True),
            sa.Column("rewrites_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_linkedin_profile_audits_user_id", "linkedin_profile_audits", ["user_id"])
        op.create_index("ix_linkedin_profile_audits_snapshot_id", "linkedin_profile_audits", ["snapshot_id"])
        op.create_index("ix_li_audits_user_created", "linkedin_profile_audits", ["user_id", "created_at"])


def downgrade() -> None:
    insp = _insp()
    if insp.has_table("linkedin_profile_audits"):
        op.drop_table("linkedin_profile_audits")
    if insp.has_table("linkedin_profile_snapshots"):
        op.drop_table("linkedin_profile_snapshots")
    if insp.has_table("user_profiles"):
        cols = {c["name"] for c in insp.get_columns("user_profiles")}
        if "linkedin_url" in cols:
            with op.batch_alter_table("user_profiles") as b:
                b.drop_column("linkedin_url")
    op.execute("DELETE FROM user_features WHERE feature IN ('job_clipper','linkedin_optimizer')")
    op.execute("UPDATE usage_events SET feature = NULL WHERE feature IN ('job_clipper','linkedin_optimizer')")
    if op.get_bind().dialect.name == "mysql":
        op.execute(f"ALTER TABLE usage_events MODIFY COLUMN feature ENUM({_OLD_FLAGS}) NULL")
        op.execute(f"ALTER TABLE user_features MODIFY COLUMN feature ENUM({_OLD_FLAGS}) NOT NULL")
