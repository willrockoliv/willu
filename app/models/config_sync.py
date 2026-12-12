import enum
from datetime import datetime
from sqlalchemy import Boolean, DateTime, Enum, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class ModoSync(str, enum.Enum):
    HORARIOS = "horarios"
    INTERVALO = "intervalo"


class StatusSync(str, enum.Enum):
    SUCESSO = "sucesso"
    PARCIAL = "parcial"
    ERRO = "erro"
    IGNORADO = "ignorado"


class ConfigSync(Base):
    """Configuração (linha única) da sincronização periódica com a Pluggy."""

    __tablename__ = "config_sync"

    id: Mapped[int] = mapped_column(primary_key=True)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    modo: Mapped[ModoSync] = mapped_column(
        Enum(ModoSync, values_callable=lambda x: [e.value for e in x], native_enum=False, length=20),
        default=ModoSync.HORARIOS, nullable=False,
    )
    # Horários diários em BRT, "HH:MM" separados por vírgula
    horarios: Mapped[str] = mapped_column(String(200), default="07:00", nullable=False)
    intervalo_horas: Mapped[int] = mapped_column(Integer, default=24, nullable=False)
    ultima_execucao: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    proxima_execucao: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ultimo_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    ultimo_resumo: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"<ConfigSync(ativo={self.ativo}, modo={self.modo})>"
