from datetime import date, datetime
from sqlalchemy import String, Numeric, Date, DateTime
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base


class Conta(Base):
    __tablename__ = "contas"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    nome: Mapped[str] = mapped_column(String(100), nullable=False)
    saldo_inicial: Mapped[float] = mapped_column(Numeric(12, 2), default=0.0)
    pluggy_account_id: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    pluggy_importacao_data: Mapped[date | None] = mapped_column(Date, nullable=True)
    pluggy_historico_inicio: Mapped[date | None] = mapped_column(Date, nullable=True)
    pluggy_ultima_sync: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    transacoes: Mapped[list["Transacao"]] = relationship(  # noqa: F821
        back_populates="conta", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Conta(id={self.id}, nome='{self.nome}')>"
