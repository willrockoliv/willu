"""
Serviço de projeção de saldo dia-a-dia.
Calcula saldo passado (real) e futuro (projetado) para o gráfico principal.
Considera:
- Fixas: repetição mensal indefinida no mesmo dia.
- Recorrentes: parcelas com data de início e total.
- Variáveis: projeção baseada na média mensal histórica da categoria.
- Esporádicas: não entram na projeção.
- Cartões de crédito: as compras não mexem no caixa; as faturas saem no vencimento.
"""

from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from sqlalchemy import select, and_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.conta import Conta
from app.models.transacao import Transacao, StatusTransacao
from app.services.fatura import CartaoInfo, ItemCartao, projetar_faturas_sync


def _add_months(data_base: date, n: int) -> date:
    """Adiciona n meses a uma data, ajustando o dia para meses mais curtos."""
    month = data_base.month - 1 + n
    year = data_base.year + month // 12
    month = month % 12 + 1
    day = min(data_base.day, monthrange(year, month)[1])
    return date(year, month, day)


def _gerar_virtuais(
    transacoes: list[dict],
    data_fim: date,
    hoje: date | None = None,
) -> list[dict]:
    """
    Gera transações virtuais futuras com base na natureza da categoria.

    Cada dict em transacoes deve ter: data, valor, descricao
    Campos opcionais: categoria_id, natureza ("Fixa"/"Recorrente"/"Variável"/"Esporádica"),
                      parcela_atual, total_parcelas

    Regras:
    - Fixa: repete mensalmente no mesmo dia, indefinidamente até data_fim.
    - Recorrente: repete com base em parcela_atual/total_parcelas.
    - Variável: projeta usando a média mensal da categoria, distribuída no dia 15.
    - Esporádica: não repete.

    Retorna lista de dicts: {data, valor, descricao, virtual: True}
    """
    if hoje is None:
        hoje = date.today()

    virtuais = []

    # Rastrear meses com transação real por chave (categoria_id, descricao)
    meses_existentes: dict[tuple, set[tuple[int, int]]] = {}
    for t in transacoes:
        cat_id = t.get("categoria_id")
        if cat_id:
            key = (cat_id, t["descricao"])
            d = t["data"]
            meses_existentes.setdefault(key, set()).add((d.year, d.month))

    # Agrupar por chave → template é a transação mais recente
    templates: dict[tuple, dict] = {}
    for t in transacoes:
        cat_id = t.get("categoria_id")
        if not cat_id:
            continue
        key = (cat_id, t["descricao"])
        if key not in templates or t["data"] > templates[key]["data"]:
            templates[key] = t

    # Para variáveis: agrupar por categoria_id todos os valores históricos
    cat_hist: dict[int, list[dict]] = defaultdict(list)
    for t in transacoes:
        cat_id = t.get("categoria_id")
        natureza = t.get("natureza")
        if natureza and hasattr(natureza, "value"):
            natureza = natureza.value
        if cat_id and natureza == "Variável":
            cat_hist[cat_id].append(t)

    for key, template in templates.items():
        natureza = template.get("natureza")
        if not natureza:
            continue

        # Normalizar: se for enum, pegar o value
        if hasattr(natureza, "value"):
            natureza = natureza.value

        if natureza == "Fixa":
            data_base = template["data"]
            valor = template["valor"]
            desc = template["descricao"]
            existentes = meses_existentes.get(key, set())

            for i in range(1, 121):  # Max 10 anos
                nova_data = _add_months(data_base, i)
                if nova_data > data_fim:
                    break
                if nova_data <= hoje:
                    continue
                if (nova_data.year, nova_data.month) in existentes:
                    continue

                virtuais.append({
                    "data": nova_data,
                    "valor": valor,
                    "descricao": f"{desc} (projeção)",
                    "virtual": True,
                })

        elif natureza == "Recorrente":
            parcela_atual = template.get("parcela_atual")
            total_parcelas = template.get("total_parcelas")

            if (
                parcela_atual is not None
                and total_parcelas is not None
                and parcela_atual < total_parcelas
            ):
                data_base = template["data"]
                valor = template["valor"]
                desc = template["descricao"]
                existentes = meses_existentes.get(key, set())

                restantes = total_parcelas - parcela_atual
                for i in range(1, restantes + 1):
                    nova_data = _add_months(data_base, i)
                    if nova_data > data_fim:
                        break
                    if nova_data <= hoje:
                        continue
                    if (nova_data.year, nova_data.month) in existentes:
                        continue

                    virtuais.append({
                        "data": nova_data,
                        "valor": valor,
                        "descricao": f"{desc} ({parcela_atual + i}/{total_parcelas})",
                        "virtual": True,
                    })

        # Esporádica: não projeta (skip)

    # Variáveis: projetar média mensal por categoria (não por descricao individual)
    categorias_variaveis_processadas: set[int] = set()
    for key, template in templates.items():
        cat_id = key[0]
        natureza = template.get("natureza")
        if natureza and hasattr(natureza, "value"):
            natureza = natureza.value
        if natureza != "Variável" or cat_id in categorias_variaveis_processadas:
            continue
        categorias_variaveis_processadas.add(cat_id)

        historico = cat_hist.get(cat_id, [])
        if not historico:
            continue

        media_mensal = _calcular_media_mensal(historico, hoje)
        if media_mensal == 0:
            continue

        # Pegar o nome da categoria a partir de qualquer transação do grupo
        # Usar a descrição mais comum ou simplesmente a primeira
        desc_cat = historico[0].get("descricao", "Variável")

        # Coletar meses que já têm transação real nessa categoria
        meses_cat: set[tuple[int, int]] = set()
        for t in historico:
            d = t["data"]
            meses_cat.add((d.year, d.month))

        # Projetar para meses futuros, no dia 15
        mes_ref = hoje
        for i in range(1, 121):
            nova_data = _add_months(date(mes_ref.year, mes_ref.month, 15), i)
            if nova_data > data_fim:
                break
            if nova_data <= hoje:
                continue
            if (nova_data.year, nova_data.month) in meses_cat:
                continue

            virtuais.append({
                "data": nova_data,
                "valor": round(media_mensal, 2),
                "descricao": f"{desc_cat} (média)",
                "virtual": True,
            })

    return virtuais


def _calcular_media_mensal(transacoes: list[dict], hoje: date) -> float:
    """
    Calcula a média mensal a partir das transações históricas.
    Agrupa os valores por mês e retorna a média dos totais mensais.
    Considera apenas meses completos (exclui o mês atual se incompleto).
    """
    totais_por_mes: dict[tuple[int, int], float] = defaultdict(float)
    for t in transacoes:
        d = t["data"]
        totais_por_mes[(d.year, d.month)] += t["valor"]

    # Remover o mês atual (pode estar incompleto)
    totais_por_mes.pop((hoje.year, hoje.month), None)

    if not totais_por_mes:
        # Se só tem dados do mês atual, usar esse
        totais_todos = defaultdict(float)
        for t in transacoes:
            d = t["data"]
            totais_todos[(d.year, d.month)] += t["valor"]
        if totais_todos:
            return sum(totais_todos.values()) / len(totais_todos)
        return 0.0

    valores = list(totais_por_mes.values())
    return sum(valores) / len(valores)


def _transacao_para_dict(t: Transacao) -> dict:
    d = (
        t.data_pagamento
        if t.data_pagamento and t.status == StatusTransacao.EXECUTADA
        else t.data_vencimento
    )
    return {
        "data": d,
        "valor": float(t.valor_efetivo),
        "descricao": t.descricao,
        "id": t.id,
        "status": t.status.value,
        "categoria_id": t.categoria_id,
        "natureza": t.categoria.natureza.value if t.categoria else None,
        "parcela_atual": t.parcela_atual,
        "total_parcelas": t.total_parcelas,
        "transferencia": bool(t.transferencia),
        "virtual": False,
    }


def _serie_diaria(saldo_inicial: float, todas: list[dict], data_inicio: date, data_fim: date, hoje: date) -> list[dict]:
    """Série {data, saldo, tipo, movimentacao, detalhes} acumulando o saldo dia a dia."""
    transacoes_por_dia: dict[date, list[dict]] = {}
    for t in todas:
        transacoes_por_dia.setdefault(t["data"], []).append(t)

    saldo = saldo_inicial + sum(t["valor"] for t in todas if t["data"] < data_inicio)

    projecao = []
    dia_atual = data_inicio
    while dia_atual <= data_fim:
        movimentacao = 0.0
        detalhes = []
        for t in transacoes_por_dia.get(dia_atual, []):
            movimentacao += t["valor"]
            detalhes.append({
                "id": t.get("id"),
                "descricao": t["descricao"],
                "valor": t["valor"],
                "status": t.get("status", "Projetada"),
                "virtual": t.get("virtual", False),
                "conta": t.get("conta"),
                "fatura": t.get("fatura", False),
            })
        saldo += movimentacao
        projecao.append({
            "data": dia_atual.isoformat(),
            "saldo": round(saldo, 2),
            "tipo": "real" if dia_atual <= hoje else "projetado",
            "movimentacao": round(movimentacao, 2),
            "detalhes": detalhes,
        })
        dia_atual += timedelta(days=1)
    return projecao


def movimentos_de_caixa_sync(
    correntes: list[dict],
    cartoes: list[tuple[CartaoInfo, list[dict], str]],
    data_fim: date,
    hoje: date,
) -> list[dict]:
    """
    Movimentos que afetam o caixa no modelo consolidado:
    - Conta corrente: transações reais + virtuais (fixas, recorrentes, variáveis), como sempre.
    - Cartão: compras não mexem no caixa; o que sai é a fatura no vencimento. A fatura aberta
      (ou a soma do ciclo, em cartões manuais) e os itens futuros (parcelas e virtuais) viram
      saídas projetadas nos vencimentos.
    correntes: dicts de transação (com `conta` opcional para exibição).
    cartoes: [(info do cartão, dicts de transação do cartão, nome para exibição)].
    """
    movimentos = list(correntes)
    for virtual in _gerar_virtuais(correntes, data_fim, hoje=hoje):
        virtual.setdefault("id", None)
        virtual.setdefault("status", "Projetada")
        movimentos.append(virtual)

    for info, transacoes, nome in cartoes:
        virtuais = _gerar_virtuais([t for t in transacoes if not t.get("transferencia")], data_fim, hoje=hoje)
        itens = [
            ItemCartao(t["data"], t["valor"], bool(t.get("transferencia")), bool(t.get("virtual")))
            for t in transacoes + virtuais
            if t["data"] <= data_fim
        ]
        for saida in projetar_faturas_sync(info, itens, hoje):
            if saida["data"] > data_fim:
                continue
            movimentos.append({
                "data": saida["data"], "valor": saida["valor"], "descricao": f"Fatura {nome}",
                "id": None, "status": "Projetada", "virtual": True, "fatura": True, "conta": nome,
            })
    return movimentos


def _normalizar_ids(conta_ids) -> list[int] | None:
    if conta_ids is None:
        return None
    if isinstance(conta_ids, int):
        return [conta_ids]
    return [int(c) for c in conta_ids]


async def carregar_contas(db: AsyncSession, conta_ids=None) -> list[Conta]:
    """Subcontas selecionadas (todas quando conta_ids é None/vazio), com o grupo carregado."""
    ids = _normalizar_ids(conta_ids)
    stmt = select(Conta).options(selectinload(Conta.grupo)).order_by(Conta.grupo_id, Conta.id)
    if ids:
        stmt = stmt.where(Conta.id.in_(ids))
    return list((await db.execute(stmt)).scalars().all())


async def calcular_projecao(
    db: AsyncSession,
    conta_ids,
    data_inicio: date,
    data_fim: date,
    hoje: date | None = None,
) -> list[dict]:
    """
    Retorna lista de dicts {data, saldo, tipo, movimentacao, detalhes}
    para cada dia no intervalo [data_inicio, data_fim], consolidando as contas selecionadas.
    `conta_ids` aceita um id, uma lista de ids ou None (todas as contas).
    Saldo = caixa das contas correntes; cartões entram pelas faturas (ver movimentos_de_caixa_sync).
    """
    hoje = hoje or date.today()
    if conta_ids is not None and not _normalizar_ids(conta_ids):
        return []
    contas = await carregar_contas(db, conta_ids)
    if not contas:
        return []

    result = await db.execute(
        select(Transacao)
        .options(selectinload(Transacao.categoria))
        .where(
            and_(
                Transacao.conta_id.in_([c.id for c in contas]),
                Transacao.data_vencimento <= data_fim,
            )
        )
        .order_by(Transacao.data_vencimento)
    )
    por_conta: dict[int, list[dict]] = defaultdict(list)
    for t in result.scalars().all():
        por_conta[t.conta_id].append(_transacao_para_dict(t))

    saldo_inicial = 0.0
    movimentos: list[dict] = []
    for conta in contas:
        if conta.is_cartao:
            movimentos += movimentos_de_caixa_sync(
                [], [(CartaoInfo.from_conta(conta), por_conta[conta.id], conta.nome_completo)], data_fim, hoje
            )
            continue
        saldo_inicial += float(conta.saldo_inicial or 0)
        correntes = por_conta[conta.id]
        for t in correntes:
            t["conta"] = conta.nome_completo
        movimentos += movimentos_de_caixa_sync(correntes, [], data_fim, hoje)

    return _serie_diaria(saldo_inicial, movimentos, data_inicio, data_fim, hoje)


def calcular_projecao_sync(
    saldo_inicial: float,
    transacoes: list[dict],
    data_inicio: date,
    data_fim: date,
    hoje: date | None = None,
) -> list[dict]:
    """
    Versão síncrona para uso em testes.
    transacoes: lista de dicts com {data, valor, status, descricao}
                campos opcionais: categoria_id, natureza, parcela_atual, total_parcelas
    """
    if hoje is None:
        hoje = date.today()

    # Gerar transações virtuais (fixas + recorrentes)
    virtuais = _gerar_virtuais(transacoes, data_fim, hoje=hoje)

    # Combinar reais + virtuais
    todas = list(transacoes) + virtuais

    transacoes_por_dia: dict[date, list[dict]] = {}
    for t in todas:
        transacoes_por_dia.setdefault(t["data"], []).append(t)

    saldo = saldo_inicial
    # Acumular antes do período
    for t in todas:
        if t["data"] < data_inicio:
            saldo += t["valor"]

    projecao = []
    dia_atual = data_inicio
    while dia_atual <= data_fim:
        movimentacao = 0.0
        for t in transacoes_por_dia.get(dia_atual, []):
            movimentacao += t["valor"]

        saldo += movimentacao
        tipo = "real" if dia_atual <= hoje else "projetado"

        projecao.append({
            "data": dia_atual.isoformat(),
            "saldo": round(saldo, 2),
            "tipo": tipo,
            "movimentacao": round(movimentacao, 2),
        })
        dia_atual += timedelta(days=1)

    return projecao
