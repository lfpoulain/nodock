"""Initial schema; adopts existing NoDock databases without data loss."""

from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "apps" not in existing:
        op.create_table(
            "apps",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("name", sa.String(length=80), nullable=False),
            sa.Column("display_name", sa.String(length=120), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("runtime_type", sa.String(length=24), nullable=False),
            sa.Column("runtime_version", sa.String(length=40), nullable=True),
            sa.Column("package_manager", sa.String(length=40), nullable=True),
            sa.Column("source_type", sa.String(length=32), nullable=False),
            sa.Column("source_url", sa.Text(), nullable=True),
            sa.Column("source_branch", sa.String(length=120), nullable=False),
            sa.Column("install_command", sa.Text(), nullable=True),
            sa.Column("start_command", sa.Text(), nullable=True),
            sa.Column("port", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("pm2_name", sa.String(length=120), nullable=True),
            sa.Column("last_deployed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("port"),
        )
    if "ix_apps_name" not in {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("apps")}:
        op.create_index(op.f("ix_apps_name"), "apps", ["name"], unique=True)
    if "node_versions" not in existing:
        op.create_table(
            "node_versions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("version", sa.String(length=40), nullable=False),
            sa.Column("binary_path", sa.Text(), nullable=False),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("is_default", sa.Boolean(), nullable=False),
            sa.Column("installed", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("version"),
        )
    if "python_versions" not in existing:
        op.create_table(
            "python_versions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("version", sa.String(length=40), nullable=False),
            sa.Column("binary_path", sa.Text(), nullable=False),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("is_default", sa.Boolean(), nullable=False),
            sa.Column("installed", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("version"),
        )
    if "secrets" not in existing:
        op.create_table(
            "secrets",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("key", sa.String(length=160), nullable=False),
            sa.Column("value", sa.Text(), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("key"),
        )
    if "settings" not in existing:
        op.create_table(
            "settings",
            sa.Column("key", sa.String(length=160), nullable=False),
            sa.Column("value", sa.Text(), nullable=False),
            sa.PrimaryKeyConstraint("key"),
        )
    if "deployments" not in existing:
        op.create_table(
            "deployments",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("app_id", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("trigger", sa.String(length=40), nullable=True),
            sa.Column("commit_hash", sa.String(length=80), nullable=True),
            sa.Column("log_path", sa.Text(), nullable=True),
            sa.Column("started_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["app_id"], ["apps.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
    if "jobs" not in existing:
        op.create_table(
            "jobs",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("kind", sa.String(length=80), nullable=False),
            sa.Column("title", sa.String(length=180), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("log_path", sa.Text(), nullable=True),
            sa.Column("related_app_id", sa.Integer(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["related_app_id"], ["apps.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
    if "snapshots" not in existing:
        op.create_table(
            "snapshots",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("app_id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=180), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("archive_path", sa.Text(), nullable=False),
            sa.Column("size_bytes", sa.Integer(), nullable=True),
            sa.Column("runtime_type", sa.String(length=24), nullable=True),
            sa.Column("runtime_version", sa.String(length=40), nullable=True),
            sa.Column("trigger", sa.String(length=40), nullable=True),
            sa.Column("pinned", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.ForeignKeyConstraint(["app_id"], ["apps.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )


def downgrade():
    raise RuntimeError(
        "La migration initiale ne supprime pas les donnees NoDock. Restaurer une sauvegarde pour revenir en arriere."
    )
