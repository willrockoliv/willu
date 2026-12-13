"""
Detecção de pagamentos de fatura de cartão (transferências entre contas próprias).

Pagamentos de fatura — inclusive os antecipados, para liberar limite — aparecem duas vezes:
débito na conta corrente e crédito no cartão. Os dois lados são marcados como `transferencia`
e ficam fora de gastos/categorias; o consumo é contado uma única vez, pelas compras do cartão.
"""

import re
import unicodedata
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

TOLERANCIA_DIAS = 3

_PADROES_CORRENTE = [
    re.compile(p)
    for p in (
        r"\b(pagamento|pagto|pgto|pag)\b.{0,20}\bfatura\b",
        r"\bfatura\b.{0,20}\bcartao\b",
        r"\b(pagamento|pagto|pgto|pag)\b.{0,10}\bcartao( de credito)?\b",
    )
]


def _normalizar(texto: str | None) -> str:
    texto = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", texto.lower()).strip()


def eh_pagamento_fatura_cartao(descricao: str | None, valor: float, operation_type: str | None = None) -> bool:
    """Lado do cartão: crédito que é pagamento da fatura (não estorno)."""
    if operation_type == "PAGAMENTO_FATURA":
        return True
    return valor > 0 and "pagamento" in _normalizar(descricao)


def eh_pagamento_fatura_corrente(descricao: str | None, valor: float) -> bool:
    """Lado da conta corrente: débito com descrição de pagamento de fatura."""
    if valor >= 0:
        return False
    texto = _normalizar(descricao)
    return any(p.search(texto) for p in _PADROES_CORRENTE)


def _parear(pagamentos, debitos, elegivel=None, tolerancia_dias: int = TOLERANCIA_DIAS) -> list[tuple[int, int]]:
    """Pares (pagamento, débito): mesmo valor absoluto, até `tolerancia_dias`, débito mais próximo ainda livre."""
    pares, usados = [], set()
    for id_p, data_p, valor_p in sorted(pagamentos, key=lambda p: p[1]):
        melhor = None
        for id_d, data_d, valor_d in debitos:
            if id_d in usados or round(abs(valor_d), 2) != round(abs(valor_p), 2):
                continue
            distancia = abs((data_d - data_p).days)
            if distancia > tolerancia_dias or (elegivel and not elegivel(id_p, id_d)):
                continue
            if melhor is None or distancia < melhor[0]:
                melhor = (distancia, id_d)
        if melhor:
            usados.add(melhor[1])
            pares.append((id_p, melhor[1]))
    return pares


def parear_pagamentos_sync(
    pagamentos_cartao: list[tuple[int, date, float]],
    debitos_corrente: list[tuple[int, date, float]],
    tolerancia_dias: int = TOLERANCIA_DIAS,
) -> set[int]:
    """
    Pareia cada pagamento no cartão com um débito da corrente de mesmo valor absoluto em até
    `tolerancia_dias`, escolhendo o mais próximo. Retorna os ids dos débitos pareados.
    """
    return {d for _, d in _parear(pagamentos_cartao, debitos_corrente, tolerancia_dias=tolerancia_dias)}


async def marcar_transferencias(db: AsyncSession, novas_ids: set[int] | None = None) -> int:
    """
    Marca pagamentos de fatura nas contas correntes: por palavras-chave ou pareando com pagamentos
    já marcados nos cartões (mesmo grupo, ou grupo do cartão citado na descrição do débito).
    Só considera pares com ao menos um lado novo (`novas_ids`; None = todas), para respeitar
    ajustes manuais. Retorna quantas transações foram marcadas.
    """
    from app.models.conta import Conta, GrupoConta, TipoConta
    from app.models.transacao import Transacao

    contas = {c.id: c for c in (await db.execute(select(Conta))).scalars().all()}
    grupos = {g.id: g for g in (await db.execute(select(GrupoConta))).scalars().all()}
    ids_cartao = [cid for cid, c in contas.items() if c.tipo == TipoConta.CARTAO]
    ids_corrente = [cid for cid, c in contas.items() if c.tipo != TipoConta.CARTAO]
    if not ids_corrente:
        return 0

    def _nova(t_id: int) -> bool:
        return novas_ids is None or t_id in novas_ids

    def _tupla(t):
        return (t.id, t.data_pagamento or t.data_vencimento, t.valor_efetivo)

    def _marcar(t):
        t.transferencia = True
        t.categoria_id = None
        t.categoria_confianca = None

    debitos = [
        t for t in (await db.execute(select(Transacao).where(Transacao.conta_id.in_(ids_corrente)))).scalars().all()
        if t.valor_efetivo < 0
    ]
    marcadas = 0
    for t in debitos:
        if not t.transferencia and _nova(t.id) and eh_pagamento_fatura_corrente(t.descricao_banco or t.descricao, t.valor_efetivo):
            _marcar(t)
            marcadas += 1

    if ids_cartao:
        pagamentos = [
            t for t in (
                await db.execute(
                    select(Transacao).where(Transacao.conta_id.in_(ids_cartao), Transacao.transferencia.is_(True))
                )
            ).scalars().all()
            if t.valor_efetivo > 0
        ]
        # Pagamentos que já têm um débito marcado correspondente não pareiam de novo
        ja_pareados = {p for p, _ in _parear([_tupla(p) for p in pagamentos], [_tupla(d) for d in debitos if d.transferencia])}
        livres = {d.id: d for d in debitos if not d.transferencia}
        pagamentos_por_id = {p.id: p for p in pagamentos if p.id not in ja_pareados}

        def _elegivel(id_p: int, id_d: int) -> bool:
            if not (_nova(id_p) or _nova(id_d)):
                return False
            grupo_cartao = contas[pagamentos_por_id[id_p].conta_id].grupo_id
            debito = livres[id_d]
            if contas[debito.conta_id].grupo_id == grupo_cartao:
                return True
            nome = _normalizar(grupos[grupo_cartao].nome) if grupo_cartao in grupos else ""
            return bool(nome) and nome in _normalizar(debito.descricao_banco or debito.descricao)

        for _, id_d in _parear(
            [_tupla(p) for p in pagamentos_por_id.values()], [_tupla(d) for d in livres.values()], _elegivel
        ):
            _marcar(livres[id_d])
            marcadas += 1

    if marcadas:
        await db.flush()
    return marcadas


def definir_transferencia(transacao, marcada: bool) -> None:
    """Marca/desmarca manualmente como transferência; transferências não têm categoria."""
    transacao.transferencia = marcada
    if marcada:
        transacao.categoria_id = None
        transacao.categoria_confianca = None
