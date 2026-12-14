"""Regras de transferência e vínculos entre lançamentos."""

from alembic import op
import sqlalchemy as sa

revision = "f2b4a6c8d901"
down_revision = "e3a8c6f4b2d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tabelas = sa.inspect(op.get_bind()).get_table_names()
    if "regras_transferencia" not in tabelas:
        op.create_table(
            "regras_transferencia",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("descricao", sa.String(255), nullable=False),
            sa.Column("origem_id", sa.Integer, sa.ForeignKey("contas.id"), nullable=False),
            sa.Column("destino_id", sa.Integer, sa.ForeignKey("contas.id"), nullable=False),
            sa.UniqueConstraint("origem_id", "descricao"),
        )
    if "transferencias_automaticas" not in tabelas:
        op.create_table(
            "transferencias_automaticas",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("origem_id", sa.Integer, sa.ForeignKey("transacoes.id"), nullable=False, unique=True),
            sa.Column("destino_id", sa.Integer, sa.ForeignKey("transacoes.id"), nullable=False, unique=True),
        )


def downgrade() -> None:
    op.drop_table("transferencias_automaticas")
    op.drop_table("regras_transferencia")