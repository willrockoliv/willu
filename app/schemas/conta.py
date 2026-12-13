from pydantic import BaseModel

from app.models.conta import TipoConta


class ContaCreate(BaseModel):
    nome: str
    saldo_inicial: float = 0.0
    grupo_id: int | None = None
    tipo: TipoConta = TipoConta.CORRENTE
    limite: float | None = None
    dia_fechamento: int | None = None
    dia_vencimento: int | None = None


class ContaUpdate(BaseModel):
    nome: str | None = None
    saldo_inicial: float | None = None
    grupo_id: int | None = None
    limite: float | None = None
    dia_fechamento: int | None = None
    dia_vencimento: int | None = None


class ContaRead(BaseModel):
    id: int
    nome: str
    saldo_inicial: float
    grupo_id: int | None = None
    tipo: TipoConta = TipoConta.CORRENTE

    model_config = {"from_attributes": True}


class GrupoContaCreate(BaseModel):
    nome: str
