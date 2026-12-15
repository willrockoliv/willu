"""
Ajustes do usuário sobre a projeção de saldo:
- ProjecaoOculta: série automática (fixa, parcelada ou média) que não deve mais ser projetada.
- ProjecaoManual: projeção incluída pelo usuário (única, mensal ou anual).
- SugestaoProjecao: sugestão da IA e a decisão do usuário (é a memória usada nas próximas sugestões).
"""

import enum
from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Enum, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, false, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _enum(cls):
    return Enum(cls, values_callable=lambda x: [e.value for e in x], native_enum=False, length=20)


class FrequenciaProjecao(str, enum.Enum):
    UNICA = "Única"
    MENSAL = "Mensal"
    ANUAL = "Anual"


class StatusSugestao(str, enum.Enum):
    PENDENTE = "Pendente"
    APROVADA = "Aprovada"
    REPROVADA = "Reprovada"


class MotivoReprovacao(str, enum.Enum):
    NAO_REPETE = "nao_repete"
    JA_PROJETADO = "ja_projetado"
    VALOR_ERRADO = "valor_errado"
    CANCELADO = "cancelado"

    @property
    def rotulo(self) -> str:
        return ROTULOS_MOTIVO[self]


ROTULOS_MOTIVO = {
    MotivoReprovacao.NAO_REPETE: "Não se repete",
    MotivoReprovacao.JA_PROJETADO: "Já está projetado",
    MotivoReprovacao.VALOR_ERRADO: "Valor errado",
    MotivoReprovacao.CANCELADO: "Cancelei / encerrou",
}


class ProjecaoOculta(Base):
    __tablename__ = "projecoes_ocultas"
    __table_args__ = (UniqueConstraint("conta_id", "chave"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conta_id: Mapped[int] = mapped_column(ForeignKey("contas.id", ondelete="CASCADE"), nullable=False)
    chave: Mapped[str] = mapped_column(String(300), nullable=False)
    rotulo: Mapped[str] = mapped_column(String(255), nullable=False)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SugestaoProjecao(Base):
    __tablename__ = "sugestoes_projecao"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    chave: Mapped[str] = mapped_column(String(300), nullable=False, index=True)
    tipo: Mapped[str] = mapped_column(String(20), nullable=False)
    conta_id: Mapped[int] = mapped_column(ForeignKey("contas.id", ondelete="CASCADE"), nullable=False)
    categoria_id: Mapped[int | None] = mapped_column(ForeignKey("categorias.id", ondelete="SET NULL"), nullable=True)
    descricao: Mapped[str] = mapped_column(String(255), nullable=False)
    titulo: Mapped[str] = mapped_column(String(120), nullable=False)
    justificativa: Mapped[str] = mapped_column(Text, nullable=False, default="")
    valor: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    frequencia: Mapped[FrequenciaProjecao] = mapped_column(_enum(FrequenciaProjecao), nullable=False)
    data_inicio: Mapped[date] = mapped_column(Date, nullable=False)
    repeticoes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evidencias: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[StatusSugestao] = mapped_column(_enum(StatusSugestao), nullable=False, default=StatusSugestao.PENDENTE)
    motivo_codigo: Mapped[str | None] = mapped_column(String(30), nullable=True)
    motivo_texto: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Decisão "esquecida" pelo usuário: some da memória e deixa de bloquear novas sugestões
    esquecida: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    decidido_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    conta: Mapped["Conta"] = relationship()  # noqa: F821

    @property
    def motivo_rotulo(self) -> str:
        try:
            return MotivoReprovacao(self.motivo_codigo).rotulo
        except ValueError:
            return ""


class ProjecaoManual(Base):
    __tablename__ = "projecoes_manuais"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conta_id: Mapped[int] = mapped_column(ForeignKey("contas.id", ondelete="CASCADE"), nullable=False)
    categoria_id: Mapped[int | None] = mapped_column(ForeignKey("categorias.id", ondelete="SET NULL"), nullable=True)
    descricao: Mapped[str] = mapped_column(String(255), nullable=False)
    # Negativo = saída, positivo = entrada (mesma convenção das transações)
    valor: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    data_inicio: Mapped[date] = mapped_column(Date, nullable=False)
    frequencia: Mapped[FrequenciaProjecao] = mapped_column(_enum(FrequenciaProjecao), nullable=False)
    repeticoes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    data_fim: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Chave da série automática substituída via "Ajustar valor" (volta a valer se esta for excluída)
    substitui_chave: Mapped[str | None] = mapped_column(String(300), nullable=True)
    sugestao_id: Mapped[int | None] = mapped_column(
        ForeignKey("sugestoes_projecao.id", ondelete="SET NULL"), nullable=True
    )
    criado_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    conta: Mapped["Conta"] = relationship()  # noqa: F821
