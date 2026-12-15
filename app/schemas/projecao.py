from datetime import date
from typing import Literal

from pydantic import BaseModel, ValidationError, field_validator, model_validator

from app.models.projecao import FrequenciaProjecao


def _vazio_para_none(valor):
    return None if valor is None or str(valor).strip() == "" else valor


class ProjecaoManualForm(BaseModel):
    """Formulário de projeção manual: valor sempre positivo + tipo (entrada/saída) define o sinal."""

    conta_id: int
    categoria_id: int | None = None
    descricao: str
    tipo: Literal["saida", "entrada"] = "saida"
    valor: float
    data_inicio: date
    frequencia: FrequenciaProjecao = FrequenciaProjecao.UNICA
    termina: Literal["sem", "ate", "n"] = "sem"
    data_fim: date | None = None
    repeticoes: int | None = None
    substitui_chave: str | None = None
    sugestao_id: int | None = None

    @field_validator("categoria_id", "data_fim", "repeticoes", "substitui_chave", "sugestao_id", mode="before")
    @classmethod
    def _opcionais(cls, valor):
        return _vazio_para_none(valor)

    @field_validator("descricao")
    @classmethod
    def _descricao(cls, valor: str) -> str:
        valor = " ".join(valor.split())
        if not valor:
            raise ValueError("Informe uma descrição.")
        return valor[:255]

    @field_validator("valor", mode="before")
    @classmethod
    def _valor(cls, valor):
        texto = str(valor or "").strip().replace("R$", "").replace(" ", "")
        if "," in texto:
            texto = texto.replace(".", "").replace(",", ".")
        try:
            numero = abs(float(texto))
        except ValueError:
            raise ValueError("Informe um valor maior que zero.") from None
        if numero == 0:
            raise ValueError("Informe um valor maior que zero.")
        return round(numero, 2)

    @model_validator(mode="after")
    def _repeticao(self) -> "ProjecaoManualForm":
        if self.frequencia == FrequenciaProjecao.UNICA or self.termina == "sem":
            self.data_fim = self.repeticoes = None
        elif self.termina == "ate":
            self.repeticoes = None
            if self.data_fim is None or self.data_fim < self.data_inicio:
                raise ValueError("termina: A data final deve ser igual ou posterior à primeira data.")
        else:
            self.data_fim = None
            if not self.repeticoes or self.repeticoes < 1:
                raise ValueError("termina: Informe quantas vezes (mínimo 1).")
        return self

    @property
    def valor_assinado(self) -> float:
        return self.valor if self.tipo == "entrada" else -self.valor


MENSAGENS_TIPO = {
    "data_inicio": "Informe uma data válida.",
    "conta_id": "Escolha uma conta.",
    "repeticoes": "Informe um número inteiro.",
    "data_fim": "Informe uma data válida.",
}


def erros_form_sync(exc: ValidationError) -> dict[str, str]:
    """Erros por campo do formulário, com mensagens em português."""
    erros: dict[str, str] = {}
    for erro in exc.errors():
        campo = str(erro["loc"][0]) if erro["loc"] else ""
        mensagem = str(erro.get("ctx", {}).get("error") or erro["msg"]).removeprefix("Value error, ")
        if not campo and ": " in mensagem:
            campo, mensagem = mensagem.split(": ", 1)
        if erro["type"] not in ("value_error",) and campo in MENSAGENS_TIPO:
            mensagem = MENSAGENS_TIPO[campo]
        erros.setdefault(campo or "geral", mensagem)
    return erros
