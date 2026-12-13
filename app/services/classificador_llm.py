"""
Classificação de transações via modelo de decisão local (Ollama /v1/systemone, ex.: d1-omni:600m).
Usado como 4º fallback da conciliação manual e na sincronização automática com a Pluggy.
A categoria só é aceita se a probabilidade da opção escolhida atingir OLLAMA_CLASSIF_MIN_CONF.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.categoria import Categoria
from app.models.transacao import Transacao
from app.schemas.conciliacao import SugestaoConciliacao
from app.services import ollama

logger = logging.getLogger(__name__)

OPCAO_NENHUMA = "nenhuma"
# Perguntas "choice" aceitam 2–26 opções; 1 vaga é da opção "nenhuma".
MAX_CATEGORIAS_POR_PERGUNTA = 25
INSTRUCAO = (
    "Qual categoria de finanças pessoais melhor descreve esta transação de extrato "
    "bancário brasileiro? Escolha 'nenhuma' se nenhuma servir."
)


@dataclass
class Classificacao:
    categoria: dict
    confianca: float


def _tipo_esperado(valor: float) -> str:
    return "Receita" if valor >= 0 else "Despesa"


def categorias_do_tipo_sync(categorias: list[dict], valor: float) -> list[dict]:
    """categorias: [{id, nome, tipo}]. Mantém só as do tipo compatível com o sinal do valor."""
    tipo = _tipo_esperado(valor)
    return [c for c in categorias if c["tipo"] == tipo]


def montar_estado_sync(descricao: str, valor: float, categoria_banco: str | None = None) -> dict:
    estado = {
        "descricao": descricao.strip(),
        "valor": f"R$ {abs(valor):.2f}",
        "tipo": _tipo_esperado(valor),
    }
    if categoria_banco:
        estado["categoria_do_banco"] = categoria_banco
    return estado


def montar_pergunta_sync(categorias: list[dict]) -> dict:
    criterios = {f"c{c['id']}": c["nome"] for c in categorias}
    criterios[OPCAO_NENHUMA] = "Nenhuma das categorias listadas"
    return {"type": "choice", "instructions": INSTRUCAO, "criteria": criterios}


def montar_perguntas_sync(categorias: list[dict]) -> dict[str, dict]:
    """Uma pergunta por bloco de até 25 categorias (todas já do mesmo tipo)."""
    blocos = [
        categorias[i:i + MAX_CATEGORIAS_POR_PERGUNTA]
        for i in range(0, len(categorias), MAX_CATEGORIAS_POR_PERGUNTA)
    ]
    return {f"bloco_{n}": montar_pergunta_sync(bloco) for n, bloco in enumerate(blocos)}


def parse_decisao_sync(resposta, categorias: list[dict]) -> Classificacao | None:
    """
    Interpreta a resposta de uma pergunta "choice". Retorna None para "nenhuma",
    ids desconhecidos/incompatíveis ou formato inválido. Não aplica o limiar de confiança.
    """
    if not isinstance(resposta, dict):
        return None
    escolha = resposta.get("choice")
    if not isinstance(escolha, str) or not escolha.startswith("c"):
        return None
    try:
        cat_id = int(escolha[1:])
    except ValueError:
        return None
    categoria = next((c for c in categorias if c["id"] == cat_id), None)
    if categoria is None:
        return None
    probabilidades = resposta.get("probabilities")
    prob = probabilidades.get(escolha) if isinstance(probabilidades, dict) else None
    if prob is None:
        prob = resposta.get("confidence")
    try:
        confianca = float(prob)
    except (TypeError, ValueError):
        return None
    if not 0.0 <= confianca <= 1.0:
        return None
    return Classificacao(categoria=categoria, confianca=confianca)


class ClassificadorLLM:
    """Estado por lote: cache por descrição e circuit breaker após a primeira falha do Ollama."""

    def __init__(
        self,
        categorias: list[dict],
        transport: httpx.AsyncBaseTransport | None = None,
        confianca_minima: float | None = None,
    ):
        self.categorias = categorias
        self.transport = transport
        self.confianca_minima = (
            get_settings().OLLAMA_CLASSIF_MIN_CONF if confianca_minima is None else confianca_minima
        )
        self._cache: dict[tuple, Classificacao | None] = {}
        self.quebrado = False

    async def _decidir(self, estado: dict, categorias: list[dict]) -> Classificacao | None:
        perguntas = montar_perguntas_sync(categorias)
        respostas = await ollama.decidir(estado, perguntas, transport=self.transport)
        vencedores = []
        for nome in perguntas:
            resultado = parse_decisao_sync(respostas.get(nome), categorias)
            if resultado:
                vencedores.append(resultado)
        if len(vencedores) <= 1:
            return vencedores[0] if vencedores else None
        # Torneio: rodada final entre os vencedores de cada bloco
        finalistas = [v.categoria for v in vencedores][:MAX_CATEGORIAS_POR_PERGUNTA]
        respostas = await ollama.decidir(
            estado, {"final": montar_pergunta_sync(finalistas)}, transport=self.transport
        )
        return parse_decisao_sync(respostas.get("final"), finalistas)

    async def classificar(
        self, descricao: str, valor: float, categoria_banco: str | None = None
    ) -> Classificacao | None:
        if self.quebrado or not descricao.strip() or not ollama.habilitado():
            return None
        candidatas = categorias_do_tipo_sync(self.categorias, valor)
        if not candidatas:
            return None
        chave = (descricao.strip().lower(), _tipo_esperado(valor), (categoria_banco or "").lower())
        if chave in self._cache:
            return self._cache[chave]
        estado = montar_estado_sync(descricao, valor, categoria_banco)
        try:
            resultado = await self._decidir(estado, candidatas)
        except ollama.OllamaIndisponivel as exc:
            logger.warning("Classificação por IA indisponível: %s", exc)
            self.quebrado = True
            return None
        if resultado and resultado.confianca < self.confianca_minima:
            resultado = None
        self._cache[chave] = resultado
        return resultado

    async def aplicar(self, sugestao: SugestaoConciliacao) -> SugestaoConciliacao:
        """Preenche sugestões 'nova' (sem match) com a categoria sugerida pela IA."""
        if sugestao.origem != "nova":
            return sugestao
        linha = sugestao.linha_extrato
        resultado = await self.classificar(linha.descricao, linha.valor)
        if resultado:
            sugestao.categoria_id = resultado.categoria["id"]
            sugestao.categoria_nome = resultado.categoria["nome"]
            sugestao.score = round(resultado.confianca * 100, 1)
            sugestao.origem = "llm"
        return sugestao


async def carregar_categorias(db: AsyncSession) -> list[dict]:
    result = await db.execute(select(Categoria).order_by(Categoria.nome))
    return [{"id": c.id, "nome": c.nome, "tipo": c.tipo.value} for c in result.scalars().all()]


async def categorizar_transacoes(
    db: AsyncSession,
    itens: list[tuple[Transacao, str | None]],
    transport: httpx.AsyncBaseTransport | None = None,
    ao_processar: Callable[[bool], None] | None = None,
    deve_parar: Callable[[], bool] | None = None,
) -> dict:
    """
    Categoriza transações (sem categoria) via IA. itens: [(transacao, categoria_do_banco)].
    Grava categoria_id + categoria_confianca; abaixo do limiar a transação fica sem categoria.
    `ao_processar(categorizada)` é chamado após cada transação classificada (progresso);
    `deve_parar()` é checado antes de cada uma (cancelamento — o que já foi classificado é mantido).
    """
    resumo = {"categorizadas": 0, "sem_categoria": 0, "ia_indisponivel": False}
    if not itens:
        return resumo
    if not ollama.habilitado():
        resumo["sem_categoria"] = len(itens)
        resumo["ia_indisponivel"] = True
        return resumo
    classificador = ClassificadorLLM(await carregar_categorias(db), transport=transport)
    for transacao, categoria_banco in itens:
        if deve_parar and deve_parar():
            break
        if transacao.categoria_id is not None or transacao.transferencia:
            continue
        resultado = None
        if not classificador.quebrado:
            resultado = await classificador.classificar(
                transacao.descricao_banco or transacao.descricao,
                float(transacao.valor_efetivo),
                categoria_banco,
            )
        if resultado:
            transacao.categoria_id = resultado.categoria["id"]
            transacao.categoria_confianca = Decimal(f"{resultado.confianca:.3f}")
            resumo["categorizadas"] += 1
        else:
            resumo["sem_categoria"] += 1
        if ao_processar:
            ao_processar(bool(resultado))
    resumo["ia_indisponivel"] = classificador.quebrado
    await db.flush()
    return resumo
