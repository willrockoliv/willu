"""
Faturas de cartão de crédito: ciclos (fechamento/vencimento), saídas de caixa projetadas e resumo do ciclo.

Convenções:
- Valores dos itens seguem o app: negativo = gasto, positivo = crédito (estorno ou pagamento de fatura).
- Compra feita no dia do fechamento (ou depois) entra na fatura seguinte.
- `fatura_aberta` (Pluggy `balance`) é positiva e já vem abatida de pagamentos antecipados.
"""

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

DIA_VENCIMENTO_PADRAO = 10
DIAS_ENTRE_FECHAMENTO_E_VENCIMENTO = 7


@dataclass
class CartaoInfo:
    dia_fechamento: int | None = None
    dia_vencimento: int | None = None
    fatura_aberta: float | None = None
    fatura_fechamento: date | None = None
    fatura_vencimento: date | None = None
    limite: float | None = None
    limite_disponivel: float | None = None

    @classmethod
    def from_conta(cls, conta) -> "CartaoInfo":
        def _f(v):
            return float(v) if v is not None else None

        return cls(
            dia_fechamento=conta.dia_fechamento,
            dia_vencimento=conta.dia_vencimento,
            fatura_aberta=_f(conta.fatura_aberta),
            fatura_fechamento=conta.fatura_fechamento,
            fatura_vencimento=conta.fatura_vencimento,
            limite=_f(conta.limite),
            limite_disponivel=_f(conta.limite_disponivel),
        )


@dataclass
class ItemCartao:
    data: date
    valor: float
    transferencia: bool = False
    projetado: bool = False  # gerado pela projeção (fixa/variável/recorrente); nunca está na fatura da Pluggy


def _dia(ano: int, mes: int, dia: int) -> date:
    return date(ano, mes, min(dia, calendar.monthrange(ano, mes)[1]))


def _mais_meses(ano: int, mes: int, n: int) -> tuple[int, int]:
    total = ano * 12 + (mes - 1) + n
    return total // 12, total % 12 + 1


def dias_do_cartao(cartao: CartaoInfo) -> tuple[int, int]:
    """(dia_fechamento, dia_vencimento), com fallback nas datas da Pluggy e em um padrão."""
    venc = cartao.dia_vencimento or (cartao.fatura_vencimento.day if cartao.fatura_vencimento else None)
    fech = cartao.dia_fechamento or (cartao.fatura_fechamento.day if cartao.fatura_fechamento else None)
    venc = venc or DIA_VENCIMENTO_PADRAO
    if fech is None:
        fech = (venc - DIAS_ENTRE_FECHAMENTO_E_VENCIMENTO - 1) % 31 + 1
    return fech, venc


def ciclo_da_fatura(data: date, dia_fechamento: int, dia_vencimento: int) -> tuple[date, date]:
    """(fechamento, vencimento) da fatura em que uma compra feita em `data` é cobrada."""
    ano, mes = data.year, data.month
    fechamento = _dia(ano, mes, dia_fechamento)
    if data >= fechamento:
        ano, mes = _mais_meses(ano, mes, 1)
        fechamento = _dia(ano, mes, dia_fechamento)
    if dia_vencimento <= dia_fechamento:
        ano, mes = _mais_meses(ano, mes, 1)
    return fechamento, _dia(ano, mes, dia_vencimento)


def _fechamento_anterior(fechamento: date, dia_fechamento: int) -> date:
    ano, mes = _mais_meses(fechamento.year, fechamento.month, -1)
    return _dia(ano, mes, dia_fechamento)


def _ciclo_anterior(fechamento: date, vencimento: date, dia_fechamento: int, dia_vencimento: int) -> tuple[date, date]:
    ano, mes = _mais_meses(vencimento.year, vencimento.month, -1)
    return _fechamento_anterior(fechamento, dia_fechamento), _dia(ano, mes, dia_vencimento)


def _faturas_manuais(itens: list[ItemCartao], dia_fechamento: int, dia_vencimento: int) -> dict:
    """
    {(fechamento, vencimento): {"compras": soma negativa, "pago": soma positiva}} de um cartão sem Pluggy.
    Pagamentos abatem, em ordem, as faturas ainda não vencidas na data do pagamento (a fechada primeiro);
    o excedente fica como crédito na fatura do ciclo do pagamento.
    """
    totais: dict[tuple[date, date], dict] = defaultdict(lambda: {"compras": 0.0, "pago": 0.0})
    pagamentos = []
    for item in itens:
        if item.transferencia:
            if item.valor > 0:
                pagamentos.append(item)
            continue
        totais[ciclo_da_fatura(item.data, dia_fechamento, dia_vencimento)]["compras"] += item.valor

    for pagamento in sorted(pagamentos, key=lambda i: i.data):
        resto = pagamento.valor
        for ciclo in sorted(c for c in totais if c[1] >= pagamento.data):
            devido = -(totais[ciclo]["compras"] + totais[ciclo]["pago"])
            if devido <= 0:
                continue
            parte = min(devido, resto)
            totais[ciclo]["pago"] += parte
            resto -= parte
            if resto <= 0:
                break
        if resto > 0:
            totais[ciclo_da_fatura(pagamento.data, dia_fechamento, dia_vencimento)]["pago"] += resto
    return totais


def ciclo_atual(cartao: CartaoInfo, hoje: date) -> tuple[date, date]:
    """
    Fatura corrente: a informada pela Pluggy (se ainda não venceu) ou a calculada pelos dias do cartão.
    Cartão manual entre o fechamento e o vencimento: a fatura fechada (ainda a pagar) é a corrente.
    """
    if cartao.fatura_fechamento and cartao.fatura_vencimento and cartao.fatura_vencimento >= hoje:
        return cartao.fatura_fechamento, cartao.fatura_vencimento
    dia_fech, dia_venc = dias_do_cartao(cartao)
    fechamento, vencimento = ciclo_da_fatura(hoje, dia_fech, dia_venc)
    if cartao.fatura_aberta is None:
        anterior = _ciclo_anterior(fechamento, vencimento, dia_fech, dia_venc)
        if anterior[1] >= hoje:
            return anterior
    return fechamento, vencimento


def projetar_faturas_sync(cartao: CartaoInfo, itens: list[ItemCartao], hoje: date) -> list[dict]:
    """
    Saídas de caixa (negativas) por vencimento de fatura, a partir de hoje.

    - Com `fatura_aberta` (Pluggy): ela sai no vencimento da fatura atual e cobre os itens reais anteriores
      ao fechamento; itens a partir do fechamento (parcelas, virtuais) vão para as faturas seguintes.
      Itens projetados ainda por vir (fixas/variáveis) somam-se à fatura em que caem, inclusive a atual.
    - Sem `fatura_aberta` (cartão manual): soma os itens por ciclo (pagamentos via `_faturas_manuais`);
      ciclos já vencidos são considerados pagos.
    """
    dia_fech, dia_venc = dias_do_cartao(cartao)
    saidas: dict[date, dict] = {}

    if cartao.fatura_aberta is not None:
        fechamento, vencimento = ciclo_atual(cartao, hoje)
        if cartao.fatura_vencimento and cartao.fatura_vencimento < hoje and cartao.fatura_fechamento:
            # Fatura antiga ainda não baixada: considera vencendo hoje
            fechamento, vencimento = cartao.fatura_fechamento, hoje
        if cartao.fatura_aberta > 0:
            saidas[vencimento] = {"data": vencimento, "valor": -round(cartao.fatura_aberta, 2), "fechamento": fechamento}
        por_ciclo: dict[tuple[date, date], float] = defaultdict(float)
        for item in itens:
            if item.data < fechamento and not (item.projetado and item.data >= hoje):
                continue
            por_ciclo[ciclo_da_fatura(item.data, dia_fech, dia_venc)] += item.valor
    else:
        por_ciclo = {c: t["compras"] + t["pago"] for c, t in _faturas_manuais(itens, dia_fech, dia_venc).items()}

    for (fechamento, vencimento), total in por_ciclo.items():
        if vencimento < hoje or round(total, 2) >= 0:
            continue
        atual = saidas.setdefault(vencimento, {"data": vencimento, "valor": 0.0, "fechamento": fechamento})
        atual["valor"] = round(atual["valor"] + total, 2)

    return sorted(saidas.values(), key=lambda s: s["data"])


def resumo_cartao_sync(cartao: CartaoInfo, itens: list[ItemCartao], hoje: date) -> dict:
    """Gasto no ciclo atual, pagamentos antecipados, restante a pagar e uso do limite."""
    dia_fech, dia_venc = dias_do_cartao(cartao)
    fechamento, vencimento = ciclo_atual(cartao, hoje)
    inicio = _fechamento_anterior(fechamento, dia_fech)

    if cartao.fatura_aberta is None:
        faturas = _faturas_manuais(itens, dia_fech, dia_venc)
        vazia = {"compras": 0.0, "pago": 0.0}
        fatura = faturas.get((fechamento, vencimento), vazia)
        aberta = ciclo_da_fatura(hoje, dia_fech, dia_venc)
        if (fechamento, vencimento) != aberta and fatura["compras"] + fatura["pago"] >= 0:
            # Fatura fechada já quitada: o painel passa para o ciclo em aberto
            fechamento, vencimento = aberta
            inicio = _fechamento_anterior(fechamento, dia_fech)
            fatura = faturas.get(aberta, vazia)
        gasto, pago = -fatura["compras"], fatura["pago"]
    else:
        gasto = pago = 0.0
        for item in itens:
            if not inicio <= item.data < fechamento:
                continue
            if item.transferencia:
                if item.valor > 0:
                    pago += item.valor
            else:
                gasto -= item.valor
    gasto = max(round(gasto, 2), 0.0)
    pago = round(pago, 2)
    futuro = sum(-i.valor for i in itens if not i.transferencia and i.data >= fechamento)

    restante = cartao.fatura_aberta if cartao.fatura_aberta is not None else max(round(gasto - pago, 2), 0.0)
    disponivel = cartao.limite_disponivel
    if disponivel is None and cartao.limite is not None:
        disponivel = round(cartao.limite - restante - max(futuro, 0.0), 2)
    uso_pct = None
    if cartao.limite and disponivel is not None:
        uso_pct = round(max(min((cartao.limite - disponivel) / cartao.limite * 100, 100.0), 0.0), 1)

    return {
        "inicio": inicio,
        "fechamento": fechamento,
        "vencimento": vencimento,
        "gasto_ciclo": gasto,
        "pago_antecipado": pago,
        "restante": round(restante, 2),
        "limite": cartao.limite,
        "limite_disponivel": disponivel,
        "limite_uso_pct": uso_pct,
    }


async def carregar_itens_cartao(db: AsyncSession, conta_id: int) -> list[ItemCartao]:
    from app.models.transacao import Transacao

    resultado = await db.execute(select(Transacao).where(Transacao.conta_id == conta_id))
    return [
        ItemCartao(t.data_pagamento or t.data_vencimento, t.valor_efetivo, bool(t.transferencia))
        for t in resultado.scalars().all()
    ]


async def resumo_cartao(db: AsyncSession, conta, hoje: date | None = None) -> dict:
    itens = await carregar_itens_cartao(db, conta.id)
    resumo = resumo_cartao_sync(CartaoInfo.from_conta(conta), itens, hoje or date.today())
    resumo["conta"] = conta
    return resumo
