"""Projeções ocultas, projeções manuais e sugestões da IA."""

from alembic import op
import sqlalchemy as sa

revision = "a1c3e5f7b9d2"
down_revision = "f2b4a6c8d901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tabelas = sa.inspect(op.get_bind()).get_table_names()
    if "projecoes_ocultas" not in tabelas:
        op.create_table(
            "projecoes_ocultas",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("conta_id", sa.Integer, sa.ForeignKey("contas.id", ondelete="CASCADE"), nullable=False),
            sa.Column("chave", sa.String(300), nullable=False),
            sa.Column("rotulo", sa.String(255), nullable=False),
            sa.Column("criado_em", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("conta_id", "chave"),
        )
    if "sugestoes_projecao" not in tabelas:
        op.create_table(
            "sugestoes_projecao",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("chave", sa.String(300), nullable=False, index=True),
            sa.Column("tipo", sa.String(20), nullable=False),
            sa.Column("conta_id", sa.Integer, sa.ForeignKey("contas.id", ondelete="CASCADE"), nullable=False),
            sa.Column("categoria_id", sa.Integer, sa.ForeignKey("categorias.id", ondelete="SET NULL"), nullable=True),
            sa.Column("descricao", sa.String(255), nullable=False),
            sa.Column("titulo", sa.String(120), nullable=False),
            sa.Column("justificativa", sa.Text, nullable=False),
            sa.Column("valor", sa.Numeric(12, 2), nullable=False),
            sa.Column("frequencia", sa.String(20), nullable=False),
            sa.Column("data_inicio", sa.Date, nullable=False),
            sa.Column("repeticoes", sa.Integer, nullable=True),
            sa.Column("evidencias", sa.JSON, nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("motivo_codigo", sa.String(30), nullable=True),
            sa.Column("motivo_texto", sa.String(300), nullable=True),
            sa.Column("esquecida", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("criado_em", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("decidido_em", sa.DateTime(timezone=True), nullable=True),
        )
    if "projecoes_manuais" not in tabelas:
        op.create_table(
            "projecoes_manuais",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("conta_id", sa.Integer, sa.ForeignKey("contas.id", ondelete="CASCADE"), nullable=False),
            sa.Column("categoria_id", sa.Integer, sa.ForeignKey("categorias.id", ondelete="SET NULL"), nullable=True),
            sa.Column("descricao", sa.String(255), nullable=False),
            sa.Column("valor", sa.Numeric(12, 2), nullable=False),
            sa.Column("data_inicio", sa.Date, nullable=False),
            sa.Column("frequencia", sa.String(20), nullable=False),
            sa.Column("repeticoes", sa.Integer, nullable=True),
            sa.Column("data_fim", sa.Date, nullable=True),
            sa.Column("substitui_chave", sa.String(300), nullable=True),
            sa.Column(
                "sugestao_id", sa.Integer, sa.ForeignKey("sugestoes_projecao.id", ondelete="SET NULL"), nullable=True
            ),
            sa.Column("criado_em", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )


def downgrade() -> None:
    op.drop_table("projecoes_manuais")
    op.drop_table("sugestoes_projecao")
    op.drop_table("projecoes_ocultas")
