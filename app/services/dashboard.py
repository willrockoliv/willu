"""
Dados do dashboard consolidado: filtro de contas, gastos por categoria/natureza e lista de transações.

Gastos usam a visão de competência (data da compra), somando conta corrente e cartão e
excluindo transferências (pagamentos de fatura), para não contar o mesmo consumo duas vezes.
"""

from collections import defaultdict
from datetime import date
from urllib.parse import urlencode

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.categoria import Categoria, NaturezaCategoria, TipoCategoria
from app.models.conta import Conta, GrupoConta
from app.models.transacao import Transacao
from app.services.fatura import resumo_cartao

POR_PAGINA = 20
SEM_CATEGORIA = "Sem categoria"


def resolver_selecao_sync(ids_existentes: list[int], conta_ids: list[int] | None, conta_id: int | None = None) -> list[int]:
    """Ids selecionados válidos; vazio/ausente = todas as contas. `conta_id` mantém links antigos."""
    pedidos = list(conta_ids or [])
    if conta_id is not None:
        pedidos.append(conta_id)
    validos = [i for i in dict.fromkeys(pedidos) if i in ids_existentes]
    return validos or list(ids_existentes)


def query_filtro(conta_ids: list[int], todas: bool, **extras) -> str:
    """Query string dos filtros para os partials (conta_ids repetido; omitido quando todas)."""
    pares = [] if todas else [("conta_ids", i) for i in conta_ids]
    pares += [(k, v) for k, v in extras.items() if v not in (None, "")]
    return urlencode(pares)


def ranking_categorias_sync(linhas: list[tuple[int | None, str | None, float]]) -> list[dict]:
    """
    Agrega (categoria_id, nome, valor) — só despesas (valor < 0) — em ranking decrescente com %.
    Sem categoria vira o item "Sem categoria".
    """
    totais: dict[int | None, float] = defaultdict(float)
    nomes: dict[int | None, str] = {}
    for categoria_id, nome, valor in linhas:
        if valor >= 0:
            continue
        totais[categoria_id] += -valor
        nomes[categoria_id] = nome or SEM_CATEGORIA
    total_geral = sum(totais.values())
    ranking = [
        {
            "categoria_id": cid,
            "nome": nomes[cid],
            "total": round(total, 2),
            "pct": round(total / total_geral * 100, 1) if total_geral else 0.0,
        }
        for cid, total in totais.items()
        if round(total, 2) > 0
    ]
    ranking.sort(key=lambda r: (-r["total"], r["nome"]))
    maior = ranking[0]["total"] if ranking else 0
    for item in ranking:
        item["largura"] = round(item["total"] / maior * 100, 1) if maior else 0
    return ranking


def saldo_livre_sync(projecao: list[dict], hoje: date, faturas_abertas: float) -> float:
    """
    Saldo de hoje sem o que já está comprometido com faturas em aberto. Faturas que vencem hoje já saíram
    do saldo projetado do dia, então são devolvidas antes de descontar o total em aberto.
    """
    dia = next((p for p in projecao if p["data"] == hoje.isoformat()), None)
    if dia is None:
        return round(-faturas_abertas, 2)
    faturas_hoje = sum(d["valor"] for d in dia["detalhes"] if d.get("fatura"))
    return round(dia["saldo"] - faturas_hoje - faturas_abertas, 2)


def _data_competencia():
    return func.coalesce(Transacao.data_pagamento, Transacao.data_vencimento)


def _valor_efetivo():
    return func.coalesce(Transacao.valor_realizado, Transacao.valor_previsto)


async def listar_grupos(db: AsyncSession) -> list[GrupoConta]:
    """Contas pai que têm subcontas, com as subcontas carregadas (para filtros e selects)."""
    grupos = list((await db.execute(
        select(GrupoConta).options(selectinload(GrupoConta.contas)).order_by(GrupoConta.nome)
    )).scalars().all())
    return [g for g in grupos if g.contas]


async def gastos_por_categoria(db: AsyncSession, conta_ids: list[int], inicio: date, fim: date) -> list[dict]:
    linhas = (await db.execute(
        select(Transacao.categoria_id, Categoria.nome, func.sum(_valor_efetivo()))
        .outerjoin(Categoria, Transacao.categoria_id == Categoria.id)
        .where(
            Transacao.conta_id.in_(conta_ids),
            Transacao.transferencia.is_(False),
            _data_competencia() >= inicio,
            _data_competencia() <= fim,
            _valor_efetivo() < 0,
            (Categoria.id.is_(None)) | (Categoria.tipo == TipoCategoria.DESPESA),
        )
        .group_by(Transacao.categoria_id, Categoria.nome)
    )).all()
    return ranking_categorias_sync([(cid, nome, float(total or 0)) for cid, nome, total in linhas])


async def despesas_por_natureza(db: AsyncSession, conta_ids: list[int], inicio: date, fim: date) -> dict[str, float]:
    despesas = {n.value: 0.0 for n in NaturezaCategoria}
    linhas = (await db.execute(
        select(Categoria.natureza, func.sum(Transacao.valor_previsto))
        .join(Categoria, Transacao.categoria_id == Categoria.id)
        .where(
            and_(
                Transacao.conta_id.in_(conta_ids),
                Transacao.transferencia.is_(False),
                Categoria.tipo == TipoCategoria.DESPESA,
                Transacao.data_vencimento >= inicio,
                Transacao.data_vencimento <= fim,
            )
        )
        .group_by(Categoria.natureza)
    )).all()
    for natureza, total in linhas:
        despesas[natureza.value if hasattr(natureza, "value") else natureza] = abs(float(total or 0))
    return despesas


async def listar_transacoes(
    db: AsyncSession,
    conta_ids: list[int],
    inicio: date,
    fim: date,
    categoria: str | None = None,
    pagina: int = 1,
) -> dict:
    """Página de transações (mais recentes primeiro). categoria: id, "sem" (sem categoria) ou None."""
    filtros = [
        Transacao.conta_id.in_(conta_ids),
        _data_competencia() >= inicio,
        _data_competencia() <= fim,
    ]
    if categoria == "sem":
        filtros += [Transacao.categoria_id.is_(None), Transacao.transferencia.is_(False)]
    elif categoria:
        filtros.append(Transacao.categoria_id == int(categoria))
    total = (await db.execute(select(func.count(Transacao.id)).where(*filtros))).scalar_one()
    paginas = max((total + POR_PAGINA - 1) // POR_PAGINA, 1)
    pagina = min(max(pagina, 1), paginas)
    transacoes = (await db.execute(
        select(Transacao)
        .options(selectinload(Transacao.categoria), selectinload(Transacao.conta).selectinload(Conta.grupo))
        .where(*filtros)
        .order_by(_data_competencia().desc(), Transacao.id.desc())
        .offset((pagina - 1) * POR_PAGINA)
        .limit(POR_PAGINA)
    )).scalars().all()
    return {"transacoes": transacoes, "pagina": pagina, "paginas": paginas, "total": total}


async def resumos_cartoes(db: AsyncSession, contas: list[Conta], hoje: date) -> list[dict]:
    return [await resumo_cartao(db, c, hoje) for c in contas if c.is_cartao]
