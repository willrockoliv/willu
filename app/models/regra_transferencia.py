from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class RegraTransferencia(Base):
    __tablename__ = "regras_transferencia"
    __table_args__ = (UniqueConstraint("origem_id", "descricao"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    descricao: Mapped[str] = mapped_column(String(255), nullable=False)
    origem_id: Mapped[int] = mapped_column(ForeignKey("contas.id"), nullable=False)
    destino_id: Mapped[int] = mapped_column(ForeignKey("contas.id"), nullable=False)


class TransferenciaAutomatica(Base):
    __tablename__ = "transferencias_automaticas"

    id: Mapped[int] = mapped_column(primary_key=True)
    origem_id: Mapped[int] = mapped_column(ForeignKey("transacoes.id"), nullable=False, unique=True)
    destino_id: Mapped[int] = mapped_column(ForeignKey("transacoes.id"), nullable=False, unique=True)