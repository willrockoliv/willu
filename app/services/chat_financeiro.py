"""
Chat financeiro: monta um resumo compacto das finanças (calculado pelo app, não pelo LLM)
e o usa como contexto para o modelo local responder perguntas.
"""

from collections import defaultdict
from datetime import date

from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.services.contas import listar_contas
from app.services.dashboard import resumos_cartoes
from app.models.transacao import Transacao, StatusTransacao

MESES_RESUMO = 3
MAX_PROJETADAS = 10
MAX_TOP_GASTOS = 5
MAX_HISTORICO = 6
MAX_TAMANHO_MENSAGEM = 1000

SISTEMA = (
    "Você é o assistente financeiro do app Willu. Responda em português, de forma breve, "
    "usando APENAS os dados fornecidos abaixo. Não invente valores; se não souber, diga que "
    "não há dados. Valores em reais (R$).\n\nDADOS:\n{contexto}"
)


def _brl(v: float) -> str:
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def montar_contexto_sync(
    contas: list[dict], transacoes: list[dict], hoje: date
) -> str:
    """
    contas: [{id, nome, saldo_inicial, cartao?: bool, fatura?: float}] — cartões não têm saldo,
            só fatura em aberto.
    transacoes: [{conta_id, descricao, categoria, valor_previsto, valor_realizado,
                  data_vencimento, data_pagamento, status, transferencia?}] (status: 'Projetada'/'Executada')
    Transferências (ex: pagamento de fatura) ficam fora de receitas/despesas.
    """
    inicio = (hoje.replace(day=1) - relativedelta(months=MESES_RESUMO - 1))
    linhas = [f"Hoje: {hoje.strftime('%d/%m/%Y')}"]

    correntes = [c for c in contas if not c.get("cartao")]
    cartoes = [c for c in contas if c.get("cartao")]
    saldos = {c["id"]: float(c["saldo_inicial"] or 0) for c in correntes}
    for t in transacoes:
        if t["status"] == StatusTransacao.EXECUTADA.value and t["conta_id"] in saldos:
            saldos[t["conta_id"]] += float(t["valor_realizado"] or 0)
    linhas.append("Saldos atuais:")
    for c in correntes:
        linhas.append(f"- {c['nome']}: {_brl(saldos[c['id']])}")
    if cartoes:
        linhas.append("Cartões de crédito (fatura em aberto, sai do saldo no vencimento):")
        for c in cartoes:
            linhas.append(f"- {c['nome']}: {_brl(float(c.get('fatura') or 0))}")
    transacoes = [t for t in transacoes if not t.get("transferencia")]

    por_mes: dict[str, dict[str, float]] = defaultdict(lambda: {"receitas": 0.0, "despesas": 0.0})
    por_categoria: dict[str, float] = defaultdict(float)
    gastos: list[tuple[float, str, date]] = []
    for t in transacoes:
        if t["status"] != StatusTransacao.EXECUTADA.value:
            continue
        data = t["data_pagamento"] or t["data_vencimento"]
        if data < inicio:
            continue
        v = float(t["valor_realizado"] or 0)
        chave = data.strftime("%m/%Y")
        if v >= 0:
            por_mes[chave]["receitas"] += v
        else:
            por_mes[chave]["despesas"] += -v
            por_categoria[t["categoria"] or "Sem categoria"] += -v
            gastos.append((-v, t["descricao"], data))

    linhas.append(f"Resumo mensal (últimos {MESES_RESUMO} meses, executadas):")
    for chave in sorted(por_mes, key=lambda k: (k[3:], k[:2])):
        m = por_mes[chave]
        linhas.append(f"- {chave}: receitas {_brl(m['receitas'])}, despesas {_brl(m['despesas'])}")

    if por_categoria:
        linhas.append("Despesas por categoria no período:")
        for nome, total in sorted(por_categoria.items(), key=lambda x: -x[1])[:8]:
            linhas.append(f"- {nome}: {_brl(total)}")

    if gastos:
        linhas.append("Maiores gastos:")
        for v, desc, d in sorted(gastos, reverse=True)[:MAX_TOP_GASTOS]:
            linhas.append(f"- {d.strftime('%d/%m')} {desc[:40]}: {_brl(v)}")

    projetadas = sorted(
        (t for t in transacoes
         if t["status"] == StatusTransacao.PROJETADA.value and t["data_vencimento"] >= hoje),
        key=lambda t: t["data_vencimento"],
    )[:MAX_PROJETADAS]
    if projetadas:
        linhas.append("Próximas transações projetadas:")
        for t in projetadas:
            linhas.append(
                f"- {t['data_vencimento'].strftime('%d/%m/%Y')} {t['descricao'][:40]}: "
                f"{_brl(float(t['valor_previsto']))}"
            )

    return "\n".join(linhas)


def montar_mensagens_sync(
    contexto: str, historico: list[dict], pergunta: str
) -> list[dict]:
    """Monta as mensagens para o modelo, truncando o histórico às últimas mensagens."""
    validas = [
        {"role": m["role"], "content": str(m["content"])[:MAX_TAMANHO_MENSAGEM]}
        for m in historico
        if m.get("role") in ("user", "assistant") and m.get("content")
    ][-MAX_HISTORICO:]
    return (
        [{"role": "system", "content": SISTEMA.format(contexto=contexto)}]
        + validas
        + [{"role": "user", "content": pergunta[:MAX_TAMANHO_MENSAGEM]}]
    )


async def carregar_contexto(db: AsyncSession, hoje: date | None = None) -> str:
    hoje = hoje or date.today()
    contas = await listar_contas(db)
    faturas = {r["conta"].id: r["restante"] for r in await resumos_cartoes(db, contas, hoje)}
    transacoes = (await db.execute(select(Transacao).options(selectinload(Transacao.categoria)))).scalars().all()
    return montar_contexto_sync(
        [
            {"id": c.id, "nome": c.nome_completo, "saldo_inicial": c.saldo_inicial,
             "cartao": c.is_cartao, "fatura": faturas.get(c.id)}
            for c in contas
        ],
        [
            {
                "conta_id": t.conta_id,
                "descricao": t.descricao,
                "categoria": t.categoria.nome if t.categoria else None,
                "valor_previsto": t.valor_previsto,
                "valor_realizado": t.valor_realizado,
                "data_vencimento": t.data_vencimento,
                "data_pagamento": t.data_pagamento,
                "status": t.status.value,
                "transferencia": t.transferencia,
            }
            for t in transacoes
        ],
        hoje,
    )
