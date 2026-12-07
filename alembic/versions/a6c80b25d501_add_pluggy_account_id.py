"""Add Pluggy account identifier."""

from alembic import op
import sqlalchemy as sa


revision = "a6c80b25d501"
down_revision = "929353c776fe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("contas") as batch_op:
        batch_op.add_column(sa.Column("pluggy_account_id", sa.String(100), nullable=True))
        batch_op.create_unique_constraint("uq_contas_pluggy_account_id", ["pluggy_account_id"])


def downgrade() -> None:
    with op.batch_alter_table("contas") as batch_op:
        batch_op.drop_constraint("uq_contas_pluggy_account_id", type_="unique")
        batch_op.drop_column("pluggy_account_id")