"""
Chat financeiro com tools: o prompt de sistema traz só o essencial (data, nomes de contas e
categorias) e o modelo consulta os dados via function calling (ver `chat_tools`).
"""

import json
import logging
from datetime import date, timedelta
from typing import AsyncIterator

from dateutil.relativedelta import relativedelta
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
AVISO = "⚠️"
AVISO_CORTADA = (
    f"\n\n{AVISO} Resposta cortada pelo limite de tamanho (OLLAMA_CHAT_NUM_PREDICT). "
    "Peça uma resposta mais curta ou aumente o limite."
)
# Texto que começa assim pode ser uma chamada de tool escrita como texto: só é exibido ao final do turno
_INICIO_MARCACAO = ("<", "{", "[", "`")

SISTEMA = (
    "Você é o assistente financeiro do app Willu. Responda em português, de forma breve e objetiva.\n"
    "Hoje é {hoje} ({dia_semana}).\n"
    "Períodos prontos (AAAA-MM-DD): este mês {mes_ini} a {hoje}; mês passado {mp_ini} a {mp_fim}; "
    "últimos 3 meses completos {u3_ini} a {mp_fim}; este ano {ano_ini} a {hoje}.\n\n"
    "Regras:\n"
    "- Use as ferramentas para obter os dados antes de responder; nunca invente valores. "
    "Não anuncie que vai consultar: chame a ferramenta diretamente. "
    "Se as ferramentas não trouxerem a informação, diga que não há dados.\n"
    "- Se o usuário não disser o período, escolha o mais adequado (ex.: últimos 3 meses completos) "
    "sem perguntar, e informe qual usou.\n"
    "- Para análises, médias e custos fixos/recorrentes/variáveis use resumo_por_categoria e resumo_mensal. "
    "Use consultar_transacoes só para buscas específicas. Não liste transações se o usuário não pedir.\n"
    "- Para o que já aconteceu use status 'Executada'; para previsões/futuro use 'Projetada'.\n"
    "- Os totais e médias das ferramentas já estão calculados: use-os em vez de calcular você mesmo.\n"
    "- Valores negativos são despesas e positivos são receitas. Mostre valores como R$ 1.234,56 "
    "e datas como DD/MM/AAAA.\n"
    "- Se uma ferramenta devolver 'erro', corrija os argumentos e tente de novo.\n"
    "- Formate a resposta em Markdown; use tabelas para comparar valores. Se o usuário pedir um gráfico, "
    "responda com um bloco ```chart contendo JSON do Chart.js, ex.: "
    '{{"type":"bar","data":{{"labels":["Jan","Fev"],"datasets":[{{"label":"Gastos","data":[100,200]}}]}}}}. '
    "Para diagramas use um bloco ```mermaid.\n"
    "- Se o usuário pedir sugestões para a projeção (ou perguntar o que falta nela), use sugerir_projecoes e "
    "liste as novas sugestões com valor, frequência e justificativa; diga que elas só entram no saldo depois de "
    "aprovadas e inclua o link [Revisar sugestões](../?painel=projecoes). Para explicar por que algo não foi "
    "sugerido, use consultar_decisoes_projecao.\n\n"
    "Contas: {contas}\n"
    "Categorias: {categorias}"
)


def montar_sistema_sync(hoje: date, contas: list[str], categorias: list[str]) -> str:
    mes_ini = hoje.replace(day=1)
    mp_fim = mes_ini - timedelta(days=1)
    return SISTEMA.format(
        hoje=hoje.isoformat(),
        dia_semana=DIAS_SEMANA[hoje.weekday()],
        mes_ini=mes_ini.isoformat(),
        mp_ini=mp_fim.replace(day=1).isoformat(),
        mp_fim=mp_fim.isoformat(),
        u3_ini=(mes_ini - relativedelta(months=3)).isoformat(),
        ano_ini=hoje.replace(month=1, day=1).isoformat(),
        contas=", ".join(contas) or "nenhuma cadastrada",
        categorias=", ".join(categorias) or "nenhuma cadastrada",
    )


def _sem_avisos(texto: str) -> str:
    return "\n".join(linha for linha in texto.splitlines() if not linha.lstrip().startswith(AVISO)).strip()


def montar_mensagens_sync(
    sistema: str, historico: list[dict], pergunta: str
) -> list[dict]:
    """Monta as mensagens para o modelo, truncando o histórico às últimas mensagens."""
    validas = []
    for m in historico:
        if m.get("role") not in ("user", "assistant") or not m.get("content"):
            continue
        # Avisos do app (resposta cortada, erro) no histórico fazem o modelo repeti-los
        conteudo = _sem_avisos(str(m["content"])) if m["role"] == "assistant" else str(m["content"])
        if conteudo:
            validas.append({"role": m["role"], "content": conteudo[:MAX_TAMANHO_MENSAGEM]})
    return (
        [{"role": "system", "content": sistema}]
        + validas[-MAX_HISTORICO:]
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
        exibido = False
        cortada = False
        chamadas: list[dict] = []
        yield "status", "Pensando…"
        async for tipo, valor in ollama.chat_stream(mensagens, tools=tools):
            if tipo == "texto":
                texto += valor
                if exibido:
                    yield "texto", valor
                elif texto.strip() and not texto.lstrip().startswith(_INICIO_MARCACAO):
                    exibido = True
                    yield "texto", texto
            elif tipo == "tool_calls":
                chamadas.extend(valor)
            elif tipo == "cortado":
                cortada = True
        if not chamadas and not exibido and tools:
            chamadas = chat_tools.chamadas_no_texto_sync(texto)
            if chamadas:
                logger.debug("Tool calls extraídas do texto: %s", texto)
                texto = ""
        if not chamadas:
            if not exibido and texto.strip():
                yield "texto", texto
            if cortada:
                yield "texto", AVISO_CORTADA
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
        if exibido:
            yield "texto", "\n\n"
