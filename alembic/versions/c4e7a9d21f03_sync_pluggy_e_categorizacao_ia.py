"""Periodic Pluggy sync config, AI categorization confidence and last sync marker."""

from alembic import op
import sqlalchemy as sa


revision = "c4e7a9d21f03"
down_revision = "b8d3f6a142ce"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotente: o create_all do lifespan (dev/hot-reload) pode ter criado a tabela antes da migration.
    inspector = sa.inspect(op.get_bind())
    colunas_contas = {c["name"] for c in inspector.get_columns("contas")}
    colunas_transacoes = {c["name"] for c in inspector.get_columns("transacoes")}

    if "pluggy_ultima_sync" not in colunas_contas:
        with op.batch_alter_table("contas") as batch_op:
            batch_op.add_column(sa.Column("pluggy_ultima_sync", sa.DateTime(timezone=True), nullable=True))
    if "categoria_confianca" not in colunas_transacoes:
        with op.batch_alter_table("transacoes") as batch_op:
            batch_op.add_column(sa.Column("categoria_confianca", sa.Numeric(4, 3), nullable=True))

    config_sync = sa.table(
        "config_sync",
        sa.column("id", sa.Integer()),
        sa.column("ativo", sa.Boolean()),
        sa.column("modo", sa.String()),
        sa.column("horarios", sa.String()),
        sa.column("intervalo_horas", sa.Integer()),
    )
    if not inspector.has_table("config_sync"):
        op.create_table(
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
    if op.get_bind().execute(sa.select(sa.func.count()).select_from(config_sync)).scalar() == 0:
        op.bulk_insert(config_sync, [
            {"id": 1, "ativo": True, "modo": "horarios", "horarios": "07:00", "intervalo_horas": 24},
        ])


def downgrade() -> None:
    op.drop_table("config_sync")
    with op.batch_alter_table("transacoes") as batch_op:
        batch_op.drop_column("categoria_confianca")
    with op.batch_alter_table("contas") as batch_op:
        batch_op.drop_column("pluggy_ultima_sync")
