"""Parent accounts (grupos_conta), credit card subaccounts and transfer/pending flags."""

from alembic import op
import sqlalchemy as sa


revision = "d5f1b7c3e9a2"
down_revision = "c4e7a9d21f03"
branch_labels = None
depends_on = None

COLUNAS_CONTA = [
    ("grupo_id", sa.Integer()),
    ("tipo", sa.String(30)),
    ("final_cartao", sa.String(10)),
    ("limite", sa.Numeric(12, 2)),
    ("limite_disponivel", sa.Numeric(12, 2)),
    ("dia_fechamento", sa.Integer()),
    ("dia_vencimento", sa.Integer()),
    ("fatura_aberta", sa.Numeric(12, 2)),
    ("fatura_fechamento", sa.Date()),
    ("fatura_vencimento", sa.Date()),
]


def upgrade() -> None:
    # Idempotente: o create_all do lifespan (dev/hot-reload) pode ter criado tabelas/colunas antes.
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("grupos_conta"):
        op.create_table(
            "grupos_conta",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("nome", sa.String(100), nullable=False),
            sa.Column("pluggy_item_id", sa.String(100), nullable=True, unique=True),
        )

    colunas_contas = {c["name"] for c in inspector.get_columns("contas")}
    novas = [(nome, tipo) for nome, tipo in COLUNAS_CONTA if nome not in colunas_contas]
    if novas:
        with op.batch_alter_table("contas") as batch_op:
            for nome, tipo in novas:
                batch_op.add_column(sa.Column(nome, tipo, nullable=True))
            if "grupo_id" not in colunas_contas:
                batch_op.create_foreign_key("fk_contas_grupo_id", "grupos_conta", ["grupo_id"], ["id"])

    colunas_transacoes = {c["name"] for c in inspector.get_columns("transacoes")}
    with op.batch_alter_table("transacoes") as batch_op:
        for nome in ("transferencia", "pluggy_pendente"):
            if nome not in colunas_transacoes:
                batch_op.add_column(sa.Column(nome, sa.Boolean(), nullable=False, server_default=sa.false()))

    contas = sa.table(
        "contas",
        sa.column("id", sa.Integer()),
        sa.column("nome", sa.String()),
        sa.column("grupo_id", sa.Integer()),
        sa.column("tipo", sa.String()),
    )
    grupos = sa.table(
        "grupos_conta",
        sa.column("id", sa.Integer()),
        sa.column("nome", sa.String()),
    )
    bind.execute(sa.update(contas).where(contas.c.tipo.is_(None)).values(tipo="Conta corrente"))
    for conta_id, nome in bind.execute(
        sa.select(contas.c.id, contas.c.nome).where(contas.c.grupo_id.is_(None))
    ).all():
        grupo_id = bind.execute(sa.insert(grupos).values(nome=nome).returning(grupos.c.id)).scalar_one()
        bind.execute(sa.update(contas).where(contas.c.id == conta_id).values(grupo_id=grupo_id))

    with op.batch_alter_table("contas") as batch_op:
        batch_op.alter_column("tipo", existing_type=sa.String(30), nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("transacoes") as batch_op:
        batch_op.drop_column("pluggy_pendente")
        batch_op.drop_column("transferencia")
    with op.batch_alter_table("contas") as batch_op:
        batch_op.drop_constraint("fk_contas_grupo_id", type_="foreignkey")
        for nome, _ in reversed(COLUNAS_CONTA):
            batch_op.drop_column(nome)
    op.drop_table("grupos_conta")
