"""Periodic Pluggy sync config, AI categorization confidence and last sync marker."""

from alembic import op
import sqlalchemy as sa


revision = "c4e7a9d21f03"
down_revision = "b8d3f6a142ce"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("contas") as batch_op:
        batch_op.add_column(sa.Column("pluggy_ultima_sync", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("transacoes") as batch_op:
        batch_op.add_column(sa.Column("categoria_confianca", sa.Numeric(4, 3), nullable=True))
    config_sync = op.create_table(
        "config_sync",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("ativo", sa.Boolean(), nullable=False),
        sa.Column("modo", sa.String(20), nullable=False),
        sa.Column("horarios", sa.String(200), nullable=False),
        sa.Column("intervalo_horas", sa.Integer(), nullable=False),
        sa.Column("ultima_execucao", sa.DateTime(timezone=True), nullable=True),
        sa.Column("proxima_execucao", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ultimo_status", sa.String(20), nullable=True),
        sa.Column("ultimo_resumo", sa.Text(), nullable=True),
    )
    op.bulk_insert(config_sync, [
        {"id": 1, "ativo": True, "modo": "horarios", "horarios": "07:00", "intervalo_horas": 24},
    ])


def downgrade() -> None:
    op.drop_table("config_sync")
    with op.batch_alter_table("transacoes") as batch_op:
        batch_op.drop_column("categoria_confianca")
    with op.batch_alter_table("contas") as batch_op:
        batch_op.drop_column("pluggy_ultima_sync")
