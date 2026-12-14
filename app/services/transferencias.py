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


async def aplicar_regras_transferencia(db: AsyncSession, conta_id: int, transacao_id: int | None = None) -> int:
    from app.models.regra_transferencia import RegraTransferencia, TransferenciaAutomatica
    from app.models.transacao import StatusTransacao, Transacao

    regras = (await db.execute(select(RegraTransferencia).where(RegraTransferencia.origem_id == conta_id))).scalars().all()
    if not regras:
        return 0
    por_descricao = {regra.descricao.casefold(): regra for regra in regras}
    consulta = select(Transacao).where(
        Transacao.conta_id == conta_id,
        Transacao.pluggy_pendente.is_(False),
        Transacao.status == StatusTransacao.EXECUTADA,
        ~select(TransferenciaAutomatica.id).where(TransferenciaAutomatica.origem_id == Transacao.id).exists(),
        ~select(TransferenciaAutomatica.id).where(TransferenciaAutomatica.destino_id == Transacao.id).exists(),
    )
    if transacao_id is None:
        consulta = consulta.where(Transacao.pluggy_transaction_id.is_not(None))
    else:
        consulta = consulta.where(Transacao.id == transacao_id)
    transacoes = (await db.execute(consulta.with_for_update())).scalars().all()
    criadas = 0
    for origem in transacoes:
        regra = por_descricao.get((origem.descricao_banco or origem.descricao).strip().casefold())
        if not regra or not origem.valor_efetivo:
            continue
        definir_transferencia(origem, True)
        destino = Transacao(
            conta_id=regra.destino_id, descricao=origem.descricao,
            valor_previsto=-origem.valor_previsto,
            valor_realizado=-(origem.valor_realizado if origem.valor_realizado is not None else origem.valor_previsto),
            data_vencimento=origem.data_vencimento, data_pagamento=origem.data_pagamento,
            status=origem.status, transferencia=True,
        )
        db.add(destino)
        await db.flush()
        db.add(TransferenciaAutomatica(origem_id=origem.id, destino_id=destino.id))
        criadas += 1
    await db.flush()
    return criadas


async def criar_regra_transferencia(db: AsyncSession, descricao: str, origem_id: int, destino_id: int) -> None:
    from app.models.conta import Conta
    from app.models.regra_transferencia import RegraTransferencia

    descricao = descricao.strip()
    if not descricao or len(descricao) > 255:
        raise ValueError("Informe uma descrição de até 255 caracteres.")
    origem = await db.get(Conta, origem_id)
    destino = await db.get(Conta, destino_id)
    if not origem or not destino or origem_id == destino_id:
        raise ValueError("Escolha contas de origem e destino diferentes.")
    if destino.pluggy_account_id or destino.is_cartao:
        raise ValueError("A conta de destino deve ser uma conta corrente manual.")
    regras = (await db.execute(select(RegraTransferencia).where(RegraTransferencia.origem_id == origem_id))).scalars().all()
    if any(regra.descricao.casefold() == descricao.casefold() for regra in regras):
        raise ValueError("Já existe uma regra para esta descrição e conta de origem.")
    db.add(RegraTransferencia(descricao=descricao, origem_id=origem_id, destino_id=destino_id))
    await db.flush()
    await aplicar_regras_transferencia(db, origem_id)


async def atualizar_contrapartida(db: AsyncSession, origem) -> None:
    from app.models.regra_transferencia import TransferenciaAutomatica
    from app.models.transacao import Transacao

    vinculo = (await db.execute(select(TransferenciaAutomatica).where(TransferenciaAutomatica.origem_id == origem.id))).scalar_one_or_none()
    if vinculo:
        destino = await db.get(Transacao, vinculo.destino_id)
        definir_transferencia(origem, True)
        destino.descricao = origem.descricao
        destino.valor_previsto = -origem.valor_previsto
        destino.valor_realizado = -origem.valor_realizado if origem.valor_realizado is not None else None
        destino.data_vencimento = origem.data_vencimento
        destino.data_pagamento = origem.data_pagamento
        destino.status = origem.status


async def excluir_transacao_com_contrapartida(db: AsyncSession, transacao) -> None:
    from app.models.regra_transferencia import TransferenciaAutomatica
    from app.models.transacao import Transacao

    vinculo = (await db.execute(select(TransferenciaAutomatica).where(
        (TransferenciaAutomatica.origem_id == transacao.id) | (TransferenciaAutomatica.destino_id == transacao.id)
    ))).scalar_one_or_none()
    if vinculo and vinculo.destino_id == transacao.id:
        raise ValueError("Exclua a transação de origem para remover a contrapartida.")
    if vinculo:
        destino = await db.get(Transacao, vinculo.destino_id)
        await db.delete(vinculo)
        await db.flush()
        await db.delete(destino)
    await db.delete(transacao)
    await db.flush()
