"""Record the deployed commit of each snapshot; older snapshots keep an empty value."""

from alembic import op
import sqlalchemy as sa

revision = "0002_snapshot_commit"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    # Idempotent like 0001: a database that already has the column is adopted as is.
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("snapshots")}
    if "commit_hash" not in columns:
        op.add_column("snapshots", sa.Column("commit_hash", sa.String(length=80), nullable=True))


def downgrade():
    with op.batch_alter_table("snapshots") as batch:
        batch.drop_column("commit_hash")
