"""Categoria informada pelo banco (Pluggy) persistida na transação, dica para a categorização por IA."""

from alembic import op
import sqlalchemy as sa


revision = "e3a8c6f4b2d1"
down_revision = "d5f1b7c3e9a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotente: o create_all do lifespan (dev/hot-reload) pode ter criado a coluna antes da migration.
    colunas = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("transacoes")}
    if "categoria_banco" not in colunas:
        with op.batch_alter_table("transacoes") as batch_op:
            batch_op.add_column(sa.Column("categoria_banco", sa.String(length=100), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("transacoes") as batch_op:
        batch_op.drop_column("categoria_banco")
