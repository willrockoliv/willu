"""Add identifiers and initial import marker for Pluggy transactions."""

from alembic import op
import sqlalchemy as sa


revision = "b8d3f6a142ce"
down_revision = "a6c80b25d501"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("contas") as batch_op:
        batch_op.add_column(sa.Column("pluggy_importacao_data", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("pluggy_historico_inicio", sa.Date(), nullable=True))
    with op.batch_alter_table("transacoes") as batch_op:
        batch_op.add_column(sa.Column("pluggy_transaction_id", sa.String(100), nullable=True))
        batch_op.create_unique_constraint("uq_transacoes_pluggy_transaction_id", ["pluggy_transaction_id"])


def downgrade() -> None:
    with op.batch_alter_table("transacoes") as batch_op:
        batch_op.drop_constraint("uq_transacoes_pluggy_transaction_id", type_="unique")
        batch_op.drop_column("pluggy_transaction_id")
    with op.batch_alter_table("contas") as batch_op:
        batch_op.drop_column("pluggy_historico_inicio")
        batch_op.drop_column("pluggy_importacao_data")