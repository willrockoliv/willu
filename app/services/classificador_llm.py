"""
Classificação de transações sem match via LLM local (Ollama).
Funciona como 4º fallback do motor de conciliação; a saída é apenas uma sugestão.
"""

import json
import logging

import httpx

from app.schemas.conciliacao import LinhaExtrato, SugestaoConciliacao
from app.services import ollama

logger = logging.getLogger(__name__)

SCORE_LLM = 40.0


def _tipo_esperado(valor: float) -> str:
    return "Receita" if valor >= 0 else "Despesa"


def montar_prompt_sync(linha: LinhaExtrato, categorias: list[dict]) -> list[dict]:
    """categorias: [{id, nome, tipo}]. Só inclui categorias do tipo compatível com o sinal."""
    tipo = _tipo_esperado(linha.valor)
    lista = "\n".join(f"{c['id']}|{c['nome']}" for c in categorias if c["tipo"] == tipo)
    sistema = (
        "Você classifica transações de extrato bancário brasileiro em categorias. "
        "Responda somente JSON no formato {\"categoria_id\": N}. "
        "Use 0 se nenhuma categoria servir."
    )
    usuario = (
        f"Categorias de {tipo} (id|nome):\n{lista}\n\n"
        f"Transação: \"{linha.descricao}\" valor R$ {abs(linha.valor):.2f} ({tipo})\n"
        "Qual o id da categoria?"
    )
    return [
        {"role": "system", "content": sistema},
        {"role": "user", "content": usuario},
    ]


def schema_resposta_sync(categorias: list[dict], valor: float) -> dict:
    ids = [c["id"] for c in categorias if c["tipo"] == _tipo_esperado(valor)] + [0]
    return {
        "type": "object",
        "properties": {"categoria_id": {"type": "integer", "enum": ids}},
        "required": ["categoria_id"],
    }


def parse_resposta_sync(texto: str, categorias: list[dict], valor: float) -> dict | None:
    """Retorna a categoria escolhida (dict) ou None se inválida/incompatível."""
    try:
        cat_id = int(json.loads(texto)["categoria_id"])
    except (ValueError, KeyError, TypeError):
        return None
    tipo = _tipo_esperado(valor)
    for c in categorias:
        if c["id"] == cat_id and c["tipo"] == tipo:
            return c
    return None


class ClassificadorLLM:
    """Estado por upload: cache por descrição e circuit breaker após a primeira falha."""

    def __init__(self, categorias: list[dict], transport: httpx.AsyncBaseTransport | None = None):
        self.categorias = categorias
        self.transport = transport
        self._cache: dict[tuple[str, str], dict | None] = {}
        self.quebrado = False

    async def classificar(self, linha: LinhaExtrato) -> dict | None:
        if self.quebrado or not self.categorias or not ollama.habilitado():
            return None
        chave = (linha.descricao.strip().lower(), _tipo_esperado(linha.valor))
        if chave in self._cache:
            return self._cache[chave]
        try:
            texto = await ollama.chat_json(
                montar_prompt_sync(linha, self.categorias),
                schema_resposta_sync(self.categorias, linha.valor),
                transport=self.transport,
            )
        except ollama.OllamaIndisponivel as exc:
            logger.warning("Classificação LLM indisponível: %s", exc)
            self.quebrado = True
            return None
        cat = parse_resposta_sync(texto, self.categorias, linha.valor)
        self._cache[chave] = cat
        return cat

    async def aplicar(self, sugestao: SugestaoConciliacao) -> SugestaoConciliacao:
        """Preenche sugestões 'nova' (sem match) com a categoria sugerida pelo LLM."""
        if sugestao.origem != "nova":
            return sugestao
        cat = await self.classificar(sugestao.linha_extrato)
        if cat:
            sugestao.categoria_id = cat["id"]
            sugestao.categoria_nome = cat["nome"]
            sugestao.score = SCORE_LLM
            sugestao.origem = "llm"
        return sugestao
