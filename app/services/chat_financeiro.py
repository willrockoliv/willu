"""
Chat financeiro com tools: o prompt de sistema traz só o essencial (data, nomes de contas e
categorias) e o modelo consulta os dados via function calling (ver `chat_tools`).
"""

import json
import logging
from datetime import date
from typing import AsyncIterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import database
from app.models.categoria import Categoria
from app.services import chat_tools, ollama
from app.services.contas import listar_contas

logger = logging.getLogger(__name__)

MAX_HISTORICO = 6
MAX_TAMANHO_MENSAGEM = 1000
MAX_ITERACOES = 5
DIAS_SEMANA = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]

SISTEMA = (
    "Você é o assistente financeiro do app Willu. Responda em português, de forma breve e objetiva.\n"
    "Hoje é {hoje} ({dia_semana}).\n\n"
    "Regras:\n"
    "- Use as ferramentas para obter os dados antes de responder; nunca invente valores. "
    "Não anuncie que vai consultar: chame a ferramenta diretamente. "
    "Se as ferramentas não trouxerem a informação, diga que não há dados.\n"
    "- Datas das ferramentas no formato AAAA-MM-DD. Converta períodos relativos (ex.: 'mês passado', "
    "'este ano') em datas a partir de hoje.\n"
    "- Para o que já aconteceu use status 'Executada'; para previsões/futuro use 'Projetada'.\n"
    "- Os totais das ferramentas já estão calculados: use-os em vez de somar valores você mesmo.\n"
    "- Valores negativos são despesas e positivos são receitas. Mostre valores como R$ 1.234,56 "
    "e datas como DD/MM/AAAA.\n"
    "- Se uma ferramenta devolver 'erro', corrija os argumentos e tente de novo.\n\n"
    "Contas: {contas}\n"
    "Categorias: {categorias}"
)


def montar_sistema_sync(hoje: date, contas: list[str], categorias: list[str]) -> str:
    return SISTEMA.format(
        hoje=hoje.isoformat(),
        dia_semana=DIAS_SEMANA[hoje.weekday()],
        contas=", ".join(contas) or "nenhuma cadastrada",
        categorias=", ".join(categorias) or "nenhuma cadastrada",
    )


def montar_mensagens_sync(
    sistema: str, historico: list[dict], pergunta: str
) -> list[dict]:
    """Monta as mensagens para o modelo, truncando o histórico às últimas mensagens."""
    validas = [
        {"role": m["role"], "content": str(m["content"])[:MAX_TAMANHO_MENSAGEM]}
        for m in historico
        if m.get("role") in ("user", "assistant") and m.get("content")
    ][-MAX_HISTORICO:]
    return (
        [{"role": "system", "content": sistema}]
        + validas
        + [{"role": "user", "content": pergunta[:MAX_TAMANHO_MENSAGEM]}]
    )


async def carregar_sistema(db: AsyncSession, hoje: date | None = None) -> str:
    contas = [c.nome_completo for c in await listar_contas(db)]
    categorias = list((await db.execute(select(Categoria.nome).order_by(Categoria.nome))).scalars().all())
    return montar_sistema_sync(hoje or date.today(), contas, categorias)


async def responder(
    mensagens: list[dict],
    hoje: date | None = None,
    sessao: async_sessionmaker | None = None,
) -> AsyncIterator[tuple[str, str]]:
    """
    Loop de tool calling. Gera ("texto", trecho) para a resposta e ("status", descrição)
    enquanto o modelo pensa ou consulta dados. Roda fora do request: abre sessão própria.
    """
    hoje = hoje or date.today()
    sessao = sessao or database.async_session
    mensagens = list(mensagens)
    for iteracao in range(MAX_ITERACOES):
        # Última rodada sem tools força uma resposta final
        tools = chat_tools.TOOLS if iteracao < MAX_ITERACOES - 1 else None
        texto = ""
        chamadas: list[dict] = []
        yield "status", "Pensando…"
        async for tipo, valor in ollama.chat_stream(mensagens, tools=tools):
            if tipo == "texto":
                texto += valor
                yield "texto", valor
            elif tipo == "tool_calls":
                chamadas.extend(valor)
        if not chamadas:
            return
        mensagens.append({"role": "assistant", "content": texto, "tool_calls": chamadas})
        async with sessao() as db:
            for chamada in chamadas:
                funcao = chamada.get("function") or {}
                nome, args = funcao.get("name", ""), funcao.get("arguments") or {}
                yield "status", chat_tools.descrever_sync(nome, args)
                resultado = await chat_tools.executar(db, nome, args, hoje)
                logger.debug("Tool %s(%s) -> %s", nome, json.dumps(args, ensure_ascii=False), resultado)
                mensagens.append({"role": "tool", "tool_name": nome, "content": resultado})
        if texto:
            yield "texto", "\n\n"
