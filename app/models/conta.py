import enum
from datetime import date, datetime
from sqlalchemy import String, Numeric, Date, DateTime, Enum, ForeignKey, Integer, event
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship
from app.database import Base


class TipoConta(str, enum.Enum):
    CORRENTE = "Conta corrente"
    CARTAO = "Cartão de crédito"


class GrupoConta(Base):
    """Conta "pai" (ex: Nubank) que agrupa subcontas: conta corrente e cartão de crédito."""

    __tablename__ = "grupos_conta"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    nome: Mapped[str] = mapped_column(String(100), nullable=False)
    pluggy_item_id: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)

    contas: Mapped[list["Conta"]] = relationship(back_populates="grupo", order_by="Conta.id")

    def __repr__(self) -> str:
        return f"<GrupoConta(id={self.id}, nome='{self.nome}')>"


class Conta(Base):
    """Subconta (conta corrente ou cartão de crédito) pertencente a um GrupoConta."""

    __tablename__ = "contas"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # Nullable no banco por compatibilidade; o listener abaixo garante um grupo para toda conta nova.
    grupo_id: Mapped[int | None] = mapped_column(ForeignKey("grupos_conta.id"), nullable=True)
    nome: Mapped[str] = mapped_column(String(100), nullable=False)
    tipo: Mapped[TipoConta] = mapped_column(
        Enum(TipoConta, values_callable=lambda x: [e.value for e in x], native_enum=False, length=30),
        default=TipoConta.CORRENTE, nullable=False,
    )
    saldo_inicial: Mapped[float] = mapped_column(Numeric(12, 2), default=0.0)
    pluggy_account_id: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    pluggy_importacao_data: Mapped[date | None] = mapped_column(Date, nullable=True)
    pluggy_historico_inicio: Mapped[date | None] = mapped_column(Date, nullable=True)
    pluggy_ultima_sync: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Cartão de crédito
    final_cartao: Mapped[str | None] = mapped_column(String(10), nullable=True)
    limite: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    limite_disponivel: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    dia_fechamento: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dia_vencimento: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Fatura em aberto (já abatida de pagamentos antecipados), como informada pela Pluggy
    fatura_aberta: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    fatura_fechamento: Mapped[date | None] = mapped_column(Date, nullable=True)
    fatura_vencimento: Mapped[date | None] = mapped_column(Date, nullable=True)

    grupo: Mapped["GrupoConta | None"] = relationship(back_populates="contas")
    transacoes: Mapped[list["Transacao"]] = relationship(  # noqa: F821
        back_populates="conta", cascade="all, delete-orphan"
    )

    @property
    def is_cartao(self) -> bool:
        return self.tipo == TipoConta.CARTAO

    @property
    def nome_completo(self) -> str:
        """'Pai › Subconta' (ou só o nome quando a subconta tem o mesmo nome do pai)."""
        grupo = self.__dict__.get("grupo")
        if grupo is None or grupo.nome == self.nome:
            return self.nome
        return f"{grupo.nome} › {self.nome}"

    def __repr__(self) -> str:
        return f"<Conta(id={self.id}, nome='{self.nome}', tipo={self.tipo})>"


@event.listens_for(Session, "before_flush")
def _garantir_grupo(session: Session, flush_context, instances) -> None:
    """Toda subconta nova sem pai ganha um GrupoConta com o mesmo nome."""
    for obj in list(session.new):
        if isinstance(obj, Conta) and obj.grupo_id is None and obj.__dict__.get("grupo") is None:
            obj.grupo = GrupoConta(nome=obj.nome)
            session.add(obj.grupo)
